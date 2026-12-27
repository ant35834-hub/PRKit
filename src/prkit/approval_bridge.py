"""Provision a non-renewing model mandate only at explicit owner submission."""
from pathlib import Path
import secrets
import time

from prkit.authority import ActionRequest, PolicyEngine
from prkit.errors import PolicyError
from prkit.spending import digest

ENDPOINT = "https://openrouter.ai/api/v1/chat/completions"
CEILING = 10_000_000
ROLES = ("developer","alignment","review")


def provision(root: Path, project: str, attempts: int, cents: int):
    owner = secrets.token_urlsafe(48)
    engine = PolicyEngine(root/"policy"/(project+".db"), owner_secret=owner, working_tree=Path.cwd())
    amount = cents*CEILING
    count = 3*attempts
    expiry = time.time()+1800
    limits = dict(lifetime_amount=amount,lifetime_count=count,rolling_window_s=1800,
                  rolling_amount=amount,rolling_count=count)
    engine.set_lifetime_cap(owner,amount)
    engine.set_payer_limits(owner,"default",**limits)
    for role in ROLES:
        scope = dict(project=project,role=role,actions=["inference"],
                     destinations=[ENDPOINT],expires_at=expiry)
        engine.create_grant(owner,**scope,allow_external=True,allow_spend=True)
        engine.create_spend_rule(owner,**scope,**limits,max_single_nanodollars=count*CEILING+1,
                                 max_fan_out=count,max_near_count=count)


def authorize(store,action,generation,role,payload):
    with store.transaction() as db:
        row = store.get(db,action,generation)
        import json
        spec = json.loads(row["spec"])
        if not row["approved"] or role not in ROLES or spec["route"]!="deepseek":
            raise PolicyError("No current inference grant")
        project = spec["project"]
        path = store.path.parent/"policy"/(project+".db")
        if not path.is_file():
            raise PolicyError("Missing policy. Re-submit with explicit consent.")
        engine = PolicyEngine(path)
        count = 3*spec["attempts"]
        request = ActionRequest(role,"inference",project,destination=ENDPOINT,
                                external=True,adapter_kind="real",cost_nanodollars=CEILING,
                                provider="openrouter",obligation_id=action,
                                planned_group_nanodollars=count*CEILING,
                                planned_group_count=count,content_digest=digest(payload))
        reservation = engine.reserve(request)
        engine.mark_dispatched(reservation.operation_id)
        return engine,reservation.operation_id
