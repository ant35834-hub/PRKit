"""Offline scheduling measurement. No model or candidate execution."""
from pathlib import Path
from statistics import median
from tempfile import TemporaryDirectory
from time import perf_counter
import json
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]/"src"))
from prkit.scheduler import Scheduler, TaskSpec


def measure(slots, shape):
    with TemporaryDirectory() as tmp, Scheduler(Path(tmp)/"queue.db",max_model_slots=slots,
                                                max_review_queue=1) as scheduler:
        for i in range(slots):
            scheduler.register_owner(f"dev{i}")
        scheduler.register_owner("review",role="reviewer")
        count = 4 if shape=="small" else 24
        for i in range(count):
            parent = [str(i-1)] if shape=="chain" and i else []
            scheduler.add_task(TaskSpec(str(i),f"Task {i}",depends_on=parent))
        start = perf_counter()
        batches = []
        while scheduler.counts()["accepted"] < count:
            batch = scheduler.dispatch_ready().dispatched
            if not batch:
                raise RuntimeError("Unexpected stall")
            batches.append(len(batch))
            for decision in batch:
                scheduler.complete_task(decision.task_id,ref_uri="fixture://"+decision.task_id)
                scheduler.finish_review(decision.task_id,reviewer="review",accepted=True)
        return dict(ms=round((perf_counter()-start)*1000,2),peak=max(batches),
                    batches=len(batches),accepted=count,reports=len(scheduler.list_reports()))


if __name__=="__main__":
    for shape in ("small","independent","chain"):
        for slots in (1,2,8,24):
            runs = [measure(slots,shape) for _ in range(3)]
            times = [r["ms"] for r in runs]
            print(json.dumps(dict(shape=shape,slots=slots,median_ms=median(times),
                                  range_ms=[min(times),max(times)],**runs[0])))
