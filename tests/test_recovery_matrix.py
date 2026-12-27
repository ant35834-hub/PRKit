import json
import os
from concurrent.futures import ThreadPoolExecutor

import pytest

from prkit.cli import run_cli
from prkit.develop import REFERENCE
from prkit.errors import PolicyError
from prkit.monitor import view
from prkit.spending import Store
from prkit.verification import cases, equal, verify


def test_holds_survive_reopen_and_replay(tmp_path):
    store = Store(tmp_path)
    spec = dict(route="deepseek",attempts=2,goal="synthetic")
    action = store.create(spec,80,True)
    generation = store.transition(action,"running")
    def claim(i):
        try:
            return Store(tmp_path).reserve(action,generation,"developer",{"i":i},500_000_000)
        except PolicyError:
            return None
    with ThreadPoolExecutor(2) as pool:
        calls = list(filter(None,pool.map(claim,range(2))))
    assert len(calls)==1
    store.transition(action,"paused")
    with pytest.raises(PolicyError):
        store.transition(action,"running")
    assert "Held or unknown $0.500000000" in view(store.status(action))
    for _ in range(2):
        Store(tmp_path).settle(calls[0],"receipt",150_000_000,{})
    assert store.status(action)["available"]==650_000_000
    with pytest.raises(PolicyError):
        store.settle(calls[0],"different",1,{})
    new = store.transition(action,"running")
    assert new > generation and claim(9) is None
    store.transition(action,"cancelled")
    with pytest.raises(PolicyError):
        store.reserve(action,new,"developer",{},1)


def test_no_authority_from_cap(tmp_path):
    store = Store(tmp_path)
    for cap in (-1,None,True,float("inf")):
        with pytest.raises(PolicyError):
            store.create({},cap,True)
    action = store.create(dict(route="deepseek",attempts=1),1,False)
    generation = store.transition(action,"running")
    with pytest.raises(PolicyError):
        store.reserve(action,generation,"developer",{},1)
    assert not store.status(action)["calls"]


def test_custom_consent_and_plan(tmp_path):
    def new(*args):
        return run_cli(["--data-dir",str(tmp_path),"develop","new","--cap-cents","6",
                        "--image","python@sha256:"+"1"*64,*args])
    spec = tmp_path/"owner.json"
    spec.write_text(json.dumps({"goal":"count","cases":[{"stdin":"a","expected":1}]}))
    with pytest.raises(PolicyError):
        new("--spec",str(spec),"--approve-deepseek-readings")
    assert new("--plan-only","--spec",str(spec))[1]["goal"]=="count"
    with pytest.raises(PolicyError):
        new("--approve-deepseek-readings","--test-file",str(spec))
    assert not equal(True,1) and not equal([True],[1])
    assert len(list(cases()))==21


@pytest.mark.skipif(not os.getenv("PRKIT_TEST_PYTHON_IMAGE"), reason="requires a pinned image")
def test_clean_export_and_negative_control(tmp_path):
    image = os.environ["PRKIT_TEST_PYTHON_IMAGE"]
    def cli(*args):
        return run_cli(["--data-dir",str(tmp_path),"develop",*args])[1]
    action = cli("new","--image",image,"--cap-cents","0")["id"]
    cli("pause",action)
    assert cli("run",action)["state"]=="accepted"
    dest = tmp_path/"app"
    dest.mkdir()
    (dest/"app.py").write_text("human")
    with pytest.raises(PolicyError):
        cli("export",action,str(dest))
    assert (dest/"app.py").read_text()=="human"
    out = tmp_path/"clean"
    assert cli("export",action,str(out))["state"]=="delivered"
    assert verify((out/"app.py").read_text(),image,[next(cases())])["passed"]
    broken = REFERENCE.replace("rows.append(row)","if row[1]: rows.append(row)")
    result = verify(broken,image,[next(cases())])
    assert not result["passed"] and json.loads(result["checks"][0]["output"])["mean"]==6


def test_scoped_dispatch_before_transport(tmp_path):
    from prkit.approval_bridge import authorize, provision
    store = Store(tmp_path)
    provision(tmp_path,"demo",1,3)
    action = store.create(dict(route="deepseek",project="demo",attempts=1),3,True)
    generation = store.transition(action,"running")
    for i,role in enumerate(("developer","review","alignment")):
        engine,op = authorize(store,action,generation,role,{"message":role})
        engine.record_receipt(op,"synthetic-"+str(i),150000)
    assert engine.inspect_budget()["total_liability_nanodollars"]==450000
    from prkit.authority import PolicyDeniedError
    with pytest.raises(PolicyDeniedError):
        authorize(store,action,generation,"developer",{})


def test_two_projects_stop_and_stale_generation(tmp_path):
    store = Store(tmp_path)
    actions = [store.create(dict(route="deepseek",attempts=1),3,True) for _ in range(2)]
    generations = [store.transition(a,"running") for a in actions]
    assert run_cli(["--data-dir",str(tmp_path),"develop","stop"])[1]["stopped"]
    for action,gen in zip(actions,generations):
        with pytest.raises(PolicyError):
            Store(tmp_path).transition(action,"running")
        with pytest.raises(PolicyError):
            store.reserve(action,gen,"review",{},1)
    store.suspend(False)
    assert all(store.status(a)["state"]=="paused" for a in actions)
    store.transition(actions[0],"running")
    with pytest.raises(PolicyError):
        store.transition(actions[0],"accepted")
    assert store.status(actions[1])["state"]=="paused"
