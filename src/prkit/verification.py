"""Owner-side oracles. Expected values never enter the container."""
import json
import math
from concurrent.futures import ThreadPoolExecutor

from prkit.errors import PolicyError
from prkit.sandbox import find_docker_binary, run_command_in_container
from prkit.spending import digest

GOAL = ("Write a Python standard library CLI reading CSV day,reading from stdin. "
        "Print one JSON object with keys rows (array of two-string arrays, no header, "
        "preserving each day and reading exactly including blanks) and mean (numeric average "
        "of finite readings counting zeros but skipping empty strings, null if none). "
        "Reject wrong headers, missing/extra fields, empty days, non-numeric and nonfinite "
        "readings with exit 2 and empty stdout. Support quoted fields. Accept ASCII decimal "
        "numbers with optional sign and exponent, no spaces or underscores. Use float conversion "
        "and statistics.mean to avoid intermediate overflow. Use strict CSV parsing, "
        "fullmatch with [0-9] for ASCII digits, single pass over stdin. No other effects.")
SAMPLE = "day,reading\n2026-01-01,0\n2026-01-02,\n2026-01-03,12\n"


def cases():
    def valid(rows, mean):
        return {"rows":rows, "mean":mean}
    header = "day,reading\n"
    expected = valid([["2026-01-01","0"],["2026-01-02",""],["2026-01-03","12"]],6)
    yield SAMPLE, expected
    yield header, valid([], None)
    yield header+"a,\nb,\n", valid([["a",""],["b",""]],None)
    yield header+'"a,b",-2.5\r\nc,1.5\r\n', valid([["a,b","-2.5"],["c","1.5"]],-.5)
    yield header+"a,0\na,0\n",valid([["a","0"],["a","0"]],0)
    yield header+"a,1e308\nb,1e308\n",valid([["a","1e308"],["b","1e308"]],1e308)
    for invalid in ("1_0"," 1","1e9999","۱۲",'"12\n"','"12'):
        yield header+"a,"+invalid+"\n",None
    for tail in ["a,NaN","a,inf","a,abc","a","a,1,2",",9","a,1\nb,bad"]:
        yield header+tail+"\n", None
    yield "bad,header\na,1\n", None
    yield SAMPLE, expected


def equal(actual, expected):
    if type(expected) in (int,float):
        return type(actual) in (int,float) and math.isclose(actual,expected,rel_tol=1e-12)
    if isinstance(expected,dict):
        return (isinstance(actual,dict) and actual.keys()==expected.keys() and
                all(equal(actual[k],v) for k,v in expected.items()))
    if isinstance(expected,list):
        return isinstance(actual,list) and len(actual)==len(expected) and all(
            equal(a,b) for a,b in zip(actual,expected))
    return type(actual) is type(expected) and actual==expected


def verify(source, image, suite, guard=lambda: None):
    runtime = find_docker_binary()
    if not runtime:
        raise PolicyError("Docker or Podman required. No host execution.")
    def run(pair):
        data, expected = pair
        guard()
        # Limit both streams before they reach the host. App never sees the oracle.
        cmd = ["sh","-c", "ulimit -f 64; python -IB app.py < sample.txt > /tmp/out 2>/tmp/err; "
               "rc=$?; cat /tmp/out; cat /tmp/err >&2; exit $rc"]
        result = run_command_in_container(runtime, {"app.py":source,"sample.txt":data},cmd,image,
                                          timeout_s=20, memory="128m",cpus="1",pids_limit=32)
        raw = result["stdout"]
        try:
            observed = json.loads(raw)
        except (ValueError,RecursionError):
            observed = None
        rc = result["exit_code"]
        ok = (rc==2 and raw=="" if expected is None else
              rc==0 and observed is not None and equal(observed,expected))
        return dict(input=digest(data), passed=ok, exit=rc, output=raw[:1024],
                    error=result["stderr"][:512] if not ok else "")
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(run,suite))
    return {"source":digest(source),"image":image,"checks":results,
            "passed":bool(results) and all(r["passed"] for r in results)}
