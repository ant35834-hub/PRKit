"""Develop owner state. Amounts are integer nanodollars. Unknown calls retain their hold."""
import hashlib
import json
import sqlite3
import time
import uuid
from contextlib import contextmanager

from prkit.errors import PolicyError, BudgetExceededError


def encode(value):
    return json.dumps(value, sort_keys=True, allow_nan=False, separators=(",", ":"))


def digest(value):
    return hashlib.sha256(encode(value).encode()).hexdigest()


class Store:
    def __init__(self, directory):
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.path = directory / "develop.sqlite"
        with self.transaction() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS suspension(id INTEGER PRIMARY KEY);
                CREATE TABLE IF NOT EXISTS actions(
                    id TEXT PRIMARY KEY, spec TEXT NOT NULL, state TEXT NOT NULL,
                    generation INTEGER NOT NULL, expires REAL, cap INTEGER NOT NULL,
                    approved INTEGER NOT NULL, candidate TEXT, report TEXT);
                CREATE TABLE IF NOT EXISTS events(
                    seq INTEGER PRIMARY KEY, action TEXT, at REAL, kind TEXT, payload TEXT);
                CREATE TABLE IF NOT EXISTS calls(
                    id TEXT PRIMARY KEY, action TEXT, role TEXT, request TEXT, at REAL,
                    held INTEGER, cost INTEGER, receipt TEXT UNIQUE, details TEXT);
            """)

    @contextmanager
    def transaction(self):
        db = sqlite3.connect(self.path, isolation_level=None, timeout=15)
        db.row_factory = sqlite3.Row
        try:
            db.execute("BEGIN IMMEDIATE")
            yield db
            db.commit()
        finally:
            db.close()

    @staticmethod
    def event(db, action, kind, payload=None):
        db.execute("INSERT INTO events(action,at,kind,payload) VALUES(?,?,?,?)",
                   (action, time.time(), kind, encode(payload)))

    def suspend(self, stopped=True):
        with self.transaction() as db:
            if stopped:
                db.execute("INSERT OR IGNORE INTO suspension VALUES (1)")
                active = list(db.execute("SELECT id FROM actions WHERE state IN ('running','ready')"))
                for row in active:
                    self.event(db,row["id"],"emergency_stop")
                db.execute("UPDATE actions SET state='paused',generation=generation+1 WHERE state IN ('running','ready')")
            else:
                db.execute("DELETE FROM suspension")
        return {"stopped":stopped}

    def create(self, spec, cents, approved, ttl=1800):
        if type(cents) is not int or not 0 <= cents <= 100000:
            raise PolicyError("Set a finite nonnegative USD cap in cents")
        action = uuid.uuid4().hex
        with self.transaction() as db:
            db.execute("INSERT INTO actions VALUES(?,?,'ready',0,?,?,?,NULL,NULL)",
                       (action, encode(spec), time.time()+ttl, cents*10_000_000, int(approved)))
            self.event(db, action, "submitted", {"scope": digest(spec), "cents": cents})
        return action

    @staticmethod
    def get(db, action, generation=None):
        row = db.execute("SELECT * FROM actions WHERE id=?", (action,)).fetchone()
        if not row:
            raise PolicyError("Unknown Action")
        if generation is not None and (row["generation"] != generation or
                                       row["state"] != "running" or time.time() >= row["expires"]):
            raise PolicyError("Stopped, expired or stale Action")
        return row

    def status(self, action):
        with self.transaction() as db:
            row = dict(self.get(db, action))
            row.pop("candidate")
            row["spec"] = json.loads(row["spec"])
            row["report"] = json.loads(row["report"] or "null")
            row["calls"] = [dict(c) for c in db.execute("SELECT * FROM calls WHERE action=?", (action,))]
            row["available"] = row["cap"] - sum(c["held"] if c["cost"] is None else c["cost"]
                                                 for c in row["calls"])
            row["events"] = [dict(e) for e in db.execute(
                "SELECT * FROM events WHERE action=? ORDER BY seq", (action,))]
            return row

    def transition(self, action, state, generation=None):
        valid = {"running": {"ready", "paused"}, "paused": {"ready", "running"},
                 "cancelled": {"ready","running","paused","accepted"},
                 "failed": {"running"}, "accepted": {"running"}, "delivered": {"accepted"}}
        with self.transaction() as db:
            row = self.get(db, action, generation)
            if state in ("accepted","delivered"):
                raise PolicyError("Only verification and export can advance this state")
            if row["state"] not in valid[state]:
                raise PolicyError("Invalid transition from " + row["state"])
            if state == "running":
                if db.execute("SELECT 1 FROM suspension").fetchone():
                    raise PolicyError("Develop is stopped. Owner must clear-stop before starting work")
                if time.time() >= row["expires"] or db.execute(
                    "SELECT 1 FROM calls WHERE action=? AND cost IS NULL", (action,)
                ).fetchone():
                    raise PolicyError("Expired or unresolved charge")
            db.execute("UPDATE actions SET state=?,generation=generation+1 WHERE id=?", (state, action))
            self.event(db, action, state)
            return row["generation"] + 1

    def reserve(self, action, generation, role, request, ceiling):
        if type(ceiling) is not int or ceiling <= 0:
            raise PolicyError("Invalid bound")
        with self.transaction() as db:
            row = self.get(db, action, generation)
            scope = json.loads(row["spec"])
            if not row["approved"] or role not in ("developer","alignment","review") or scope["route"] != "deepseek":
                raise PolicyError("No model grant")
            count, spent = db.execute(
                "SELECT count(*),coalesce(sum(coalesce(cost,held)),0) FROM calls WHERE action=?",
                (action,)).fetchone()
            if spent + ceiling > row["cap"] or count >= scope["attempts"] * 3:
                raise BudgetExceededError("Action allowance exhausted")
            call = uuid.uuid4().hex
            db.execute("INSERT INTO calls VALUES(?,?,?,?,?,?,NULL,NULL,NULL)",
                       (call, action, role, digest(request), time.time(), ceiling))
            self.event(db, action, "dispatch", [role,call])
            return call

    def settle(self, call, receipt, cost, details):
        if type(cost) is not int or cost < 0 or not receipt:
            raise PolicyError("Invalid receipt")
        with self.transaction() as db:
            row = db.execute("SELECT * FROM calls WHERE id=?", (call,)).fetchone()
            if not row or (row["receipt"] and (row["receipt"],row["cost"]) != (receipt,cost)):
                raise PolicyError("Unknown or conflicting receipt")
            if row["receipt"]:
                return
            db.execute("UPDATE calls SET cost=?,receipt=?,details=? WHERE id=?",
                       (cost,receipt,encode(details),call))
            self.event(db,row["action"],"settled",[call,cost])
            if cost > row["held"]:
                db.execute("UPDATE actions SET state='paused',generation=generation+1 WHERE id=?",
                           (row["action"],))
                self.event(db,row["action"],"overrun")
