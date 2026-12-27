"""Opt-in CLI for the local, single-file Python pilot."""
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path

from prkit.config import SAFE_IMAGE_RE
from prkit.errors import PolicyError
from prkit.harness import invoke
from prkit.projects import Projects
from prkit.redact import redact_text
from prkit.spending import Store, digest, encode
from prkit.verification import GOAL, SAMPLE, cases, verify

REFERENCE = '''import csv
import json
import math
import re
import statistics
import sys


def main():
    reader = csv.reader(sys.stdin, strict=True)
    if next(reader, None) != ["day", "reading"]:
        return 2
    rows, values = [], []
    for row in reader:
        if len(row) != 2 or not row[0]:
            return 2
        rows.append(row)
        if row[1]:
            if not re.fullmatch(r"[+-]?(?:[0-9]+(?:[.][0-9]*)?|[.][0-9]+)(?:[eE][+-]?[0-9]+)?",row[1]):
                return 2
            value = float(row[1])
            if not math.isfinite(value):
                return 2
            values.append(value)
    mean = statistics.mean(values) if values else None
    print(json.dumps(dict(rows=rows, mean=mean), allow_nan=False))
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (ValueError, OverflowError, csv.Error):
        sys.exit(2)
'''


def register(sub):
    parser = sub.add_parser("develop", help="Local Python CLI development pilot")
    commands = parser.add_subparsers(dest="operation", required=True)
    new = commands.add_parser("new")
    new.add_argument("--deliver",type=Path,help="Run immediately and export to this new directory on acceptance")
    new.add_argument("--image", required=True)
    new.add_argument("--cap-cents", type=int, required=True)
    new.add_argument("--attempts", type=int, choices=range(1,5), default=2)
    new.add_argument("--approve-deepseek-readings", action="store_true",
                     help="Send synthetic readings assignment, candidate and diagnostics to OpenRouter. "
                          "Authorize up to three calls per attempt at up to one cent each.")
    new.add_argument("--spec", type=Path, help="Owner JSON with goal and stdin/expected cases")
    new.add_argument("--approve-deepseek-spec", action="store_true",
                     help="Authorize OpenRouter access to goal, first case, generated code and diagnostics")
    new.add_argument("--test-file", type=Path)
    new.add_argument("--plan-only", action="store_true")
    commands.add_parser("list")
    commands.add_parser("stop",help="Pause all Develop workers for this data directory")
    commands.add_parser("clear-stop",help="Allow manual starts again without restarting workers")
    for op in ("status","run","pause","cancel","export","monitor"):
        cmd = commands.add_parser(op)
        cmd.add_argument("action")
        if op=="export":
            cmd.add_argument("directory",type=Path)


def execute(store, action):
    spec = store.status(action)["spec"]
    if "project" not in spec or len(Projects(store.path.parent/"projects.sqlite").history(spec["project"])) != 1:
        raise PolicyError("Goal changed, submit a new Action")
    from prkit.sandbox import find_docker_binary
    import subprocess
    runtime = find_docker_binary()
    if not runtime or subprocess.run([runtime,"image","inspect",spec["image"]],capture_output=True,timeout=15).returncode:
        raise PolicyError("Docker or Podman with the selected local image required")
    generation = store.transition(action,"running")
    def guard():
        with store.transaction() as db:
            store.get(db, action, generation)
    try:
        status = store.status(action)
        spec = status["spec"]
        live = spec["route"]=="deepseek"
        previous = [json.loads(e["payload"]) for e in status["events"] if e["kind"]=="rejected"]
        feedback = previous[-1] if previous else {}
        for attempt in range(len(previous),spec["attempts"]):
            guard()
            with store.transaction() as db:
                row = store.get(db,action,generation)
                source = row["candidate"]
                if live:
                    used = db.execute("SELECT count(*) FROM calls WHERE action=?", (action,)).fetchone()[0]
                    if used + (3 if source is None else 2) > spec["attempts"] * 3:
                        raise PolicyError("Insufficient calls for a complete review round")
            if source is None:
                if live:
                    result = invoke(store,action,generation,"developer",
                        'Implement app.py with Python 3.12 stdlib, stdin to JSON stdout. Invalid input exits 2 with empty stdout. Return {"source":"complete Python source",'
                        '"rationale":"brief design"}. No fences.',{"goal":spec["goal"],"example":spec["cases"][0],"repair":feedback})
                    source = result["source"]
                else:
                    source = spec.get("test_source",REFERENCE)
                if not isinstance(source,str) or not source.strip() or len(source)>12000 or redact_text(source)!=source:
                    raise PolicyError("Invalid source")
                with store.transaction() as db:
                    store.get(db,action,generation)
                    db.execute("UPDATE actions SET candidate=? WHERE id=?",(source,action))
                    store.event(db,action,"candidate",[attempt+1,digest(source)])
            suite = [(c["stdin"],c["expected"]) for c in spec["cases"]]
            smoke = suite.pop(0)
            baseline = verify(source,spec["image"],[smoke],guard)
            def judge(role):
                task = ("Check complete compliance with the exact owner goal." if role=="alignment"
                        else "Independently review the CLI for concrete correctness and safety defects.")
                return invoke(store,action,generation,role,task+
                    ' Return {"reason":"up to 40 words of evidence","passed":boolean}. Give a specific '
                    'failing input only if rejecting. Only block on reproducible violations of the goal.',
                    {"goal":spec["goal"],"source":source,
                     "observed_python312":{"stdin":smoke[0],"execution":baseline["checks"][0]}})
            with ThreadPoolExecutor(max_workers=2) as pool:
                futures = {role:pool.submit(judge,role) for role in ("alignment","review")} if live and baseline["passed"] else {}
                report = verify(source,spec["image"],suite,guard) if suite and baseline["passed"] else dict(baseline,checks=[])
                report["checks"].extend(baseline["checks"])
                report["passed"] &= baseline["passed"]
                report["judgments"] = {k:f.result() for k,f in futures.items()}
            report["goal_digest"] = digest(spec)
            report["route"] = spec["route"]
            if len(Projects(store.path.parent/"projects.sqlite").history(spec["project"]))!=1:
                raise PolicyError("Goal changed during verification")
            accepted = report["passed"] and (not live or set(report["judgments"])=={"alignment","review"}) and all(
                j.get("passed") is True and isinstance(j.get("reason"),str) and j["reason"].strip()
                for j in report["judgments"].values())
            with store.transaction() as db:
                store.get(db,action,generation)
                db.execute("UPDATE actions SET report=? WHERE id=?",(encode(report),action))
                if accepted:
                    if row["candidate"] and row["candidate"]!=source:
                        raise PolicyError("Candidate changed")
                    if store.get(db,action,generation)["candidate"]!=source:
                        raise PolicyError("Verification stale")
                    db.execute("UPDATE actions SET state='accepted' WHERE id=?",(action,))
                    store.event(db,action,"accepted",report)
                    return
                feedback = {"source":source,"judgments":report["judgments"],
                            "failures":[c for c in report["checks"] if not c["passed"]][:3]}
                store.event(db,action,"rejected",feedback)
                db.execute("UPDATE actions SET candidate=NULL WHERE id=?",(action,))
        store.transition(action,"failed",generation)
    except BaseException:
        with store.transaction() as db:
            row = store.get(db,action)
            if row["generation"]==generation and row["state"]=="running":
                db.execute("UPDATE actions SET state='paused' WHERE id=?",(action,))
                store.event(db,action,"interrupted")
        raise


def export(store, action, directory):
    with store.transaction() as db:
        row = store.get(db,action)
        if db.execute("SELECT 1 FROM suspension").fetchone():
            raise PolicyError("Develop is stopped")
        if row["state"]!="accepted" or json.loads(row["spec"])["route"]=="test":
            raise PolicyError("Only an accepted development result can be exported")
        report = json.loads(row["report"])
        if digest(row["candidate"])!=report["source"] or not report["passed"]:
            raise PolicyError("Candidate mismatch")
        if directory.exists():
            raise PolicyError("Choose a new directory")
        spec = json.loads(row["spec"])
        if report.get("goal_digest")!=digest(spec) or len(Projects(store.path.parent/"projects.sqlite").history(spec["project"])) != 1:
            raise PolicyError("Stale goal or assignment")
        readings = spec["goal"]==GOAL
        sample = "sample.csv" if readings else "sample.txt"
        example = next((c for c in spec["cases"] if c["stdin"]==SAMPLE), spec["cases"][0])
        instructions = ("# Python CLI\n\n"+spec["goal"]+"\n\nPython 3.12, standard library. "
                        "Review the code before running outside isolation. In PowerShell run "
                        f"`Get-Content {sample} | python -IB app.py`.\n\nExpected JSON\n\n"
                        +encode(example["expected"])+"\n")
        directory.mkdir(parents=True)
        for name, content in {"app.py":row["candidate"],sample:example["stdin"],
                              "verification.json":encode(report),"README.md":instructions}.items():
            with (directory/name).open("x",encoding="utf8",newline="") as out:
                out.write(content)
        db.execute("UPDATE actions SET state='delivered' WHERE id=?",(action,))
        store.event(db,action,"delivered",report["source"])


def read_spec(path):
    try:
        data = json.loads(path.read_text(encoding="utf8"))
        goal, checks = data["goal"], data["cases"]
        if (not isinstance(goal,str) or not goal.strip() or len(goal)>4000
                or not isinstance(checks,list) or not 1<=len(checks)<=64
                or checks[0]["expected"] is None
                or any(set(c)!={"stdin","expected"} or not isinstance(c["stdin"],str)
                       or len(encode(c))>6000 for c in checks)
                or redact_text(encode(data)) != encode(data)):
            raise ValueError
        return goal,checks
    except (ValueError,TypeError,KeyError,IndexError) as exc:
        raise PolicyError("Invalid or sensitive owner specification") from exc


def command(args, directory):
    store = Store(directory)
    op = args.operation
    if op in ("stop","clear-stop"):
        return 0,store.suspend(op=="stop")
    if op=="list":
        with store.transaction() as db:
            return 0,[dict(r) for r in db.execute("SELECT id,state,expires,cap FROM actions ORDER BY rowid DESC")]
    if op=="new":
        if not SAFE_IMAGE_RE.fullmatch(args.image):
            raise PolicyError("Select a pinned local Python image")
        if args.approve_deepseek_spec and not args.spec or args.spec and args.approve_deepseek_readings:
            raise PolicyError("Model consent must match the selected assignment")
        live = args.approve_deepseek_readings or args.approve_deepseek_spec
        if live and (args.test_file or args.cap_cents < 3*args.attempts):
            raise PolicyError("Live development needs one cent per possible call and no input files")
        if args.spec:
            if not live and not args.test_file and not args.plan_only:
                raise PolicyError("Custom goals require a test file or explicit model access")
            goal, checks = read_spec(args.spec)
        else:
            goal = GOAL
            checks = [{"stdin":data,"expected":expected} for data,expected in cases()]
            checks.sort(key=lambda c:"1e308" not in c["stdin"])
        spec = {"goal":goal,"cases":checks,"image":args.image,
                "route":"deepseek" if live else "reference",
                "attempts":args.attempts if live else 1}
        if args.test_file:
            spec.update(route="test",test_source=args.test_file.read_text(encoding="utf8"))
        if args.plan_only:
            return 0,spec
        if args.deliver and (args.test_file or args.deliver.exists()):
            raise PolicyError("Delivery requires development and a new destination")
        if args.cap_cents < 0 or args.cap_cents > 100000:
            raise PolicyError("Invalid cap")
        spec["project"] = Projects(directory/"projects.sqlite").create(
            goal, examples=[encode(c) for c in checks], stopping_point="test" if args.test_file else "local")
        if live:
            from prkit.approval_bridge import provision
            provision(directory,spec["project"],spec["attempts"],args.cap_cents)
        action = store.create(spec,args.cap_cents,live)
        if args.deliver:
            execute(store,action)
            if store.status(action)["state"]=="accepted":
                export(store,action,args.deliver)
    else:
        action = args.action
        if op=="monitor":
            from prkit.monitor import monitor
            monitor(store,action)
        elif op=="run":
            execute(store,action)
        elif op=="export":
            export(store,action,args.directory)
        elif op!="status":
            store.transition(action,{"pause":"paused","cancel":"cancelled"}[op])
    result = store.status(action)
    return (3 if result["state"]=="failed" else 0),result
