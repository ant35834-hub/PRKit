from __future__ import annotations

from pathlib import Path

import pytest

from prkit.scheduler import (
    CouplingViolationError,
    CycleError,
    PolicyViolationError,
    ResourceClaim,
    Scheduler,
    TaskSpec,
)


class FakeClock:
    def __init__(self, start: float = 1000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def test_25_independent_tasks_respect_model_and_review_limits_and_no_starvation(tmp_path: Path) -> None:
    clock = FakeClock()
    with Scheduler(
        tmp_path / "sched.db",
        max_model_slots=2,
        max_review_queue=1,
        default_owner_limit=2,
        aging_interval_s=5.0,
        aging_boost_per_interval=20.0,
        time_fn=clock,
    ) as sched:
        sched.register_owner("dev_a", role="developer", max_concurrent=2)
        sched.register_owner("dev_b", role="developer", max_concurrent=2)
        sched.register_owner("rev_1", role="reviewer", max_concurrent=1)

        # Offer one low-priority task first, then 24 higher-priority tasks.
        sched.add_task(TaskSpec(task_id="t_low", title="Low priority early task", priority=-10))
        for i in range(1, 25):
            sched.add_task(TaskSpec(task_id=f"t_{i:02d}", title=f"Task {i}", priority=10))

        completion_order: list[str] = []
        max_seen_running = 0
        max_seen_in_review = 0

        for _ in range(200):
            res = sched.dispatch_ready()
            counts = sched.counts()
            max_seen_running = max(max_seen_running, counts["running"])
            max_seen_in_review = max(max_seen_in_review, counts["in_review"])
            assert counts["running"] <= 2
            assert counts["in_review"] <= 1

            # When review queue is full, scheduler MUST stop producing candidates.
            if counts["in_review"] >= 1:
                assert res.dispatched == []
                assert res.wait_reason == "review_queue_full"
                in_rev = [
                    f"t_{i:02d}" for i in range(1, 25) if sched.get_task(f"t_{i:02d}")["status"] == "in_review"
                ]
                if sched.get_task("t_low")["status"] == "in_review":
                    in_rev.append("t_low")
                assert len(in_rev) == 1
                sched.finish_review(in_rev[0], reviewer="rev_1", accepted=True)
                completion_order.append(in_rev[0])
                clock.advance(2.0)
                continue

            if counts["running"] > 0:
                running_ids = [
                    tid
                    for tid in ["t_low"] + [f"t_{i:02d}" for i in range(1, 25)]
                    if sched.get_task(tid)["status"] == "running"
                ]
                sched.complete_task(
                    running_ids[0],
                    ref_uri=f"artifact://{running_ids[0]}",
                    summary=f"Done {running_ids[0]}",
                )
                clock.advance(2.0)
                continue

            if counts["accepted"] == 25:
                break

        assert sched.counts()["accepted"] == 25
        assert max_seen_running == 2
        assert max_seen_in_review == 1
        # Aging guarantees the early low-priority task completes well before the end (no starvation).
        assert "t_low" in completion_order
        assert completion_order.index("t_low") < 20
        # All reports route directly to orchestrator by reference.
        reports = sched.list_reports()
        assert len(reports) == 25
        assert all(r["recipient"] == "orchestrator" for r in reports)
        assert all(r["ref_uri"].startswith("artifact://") for r in reports)


def test_coupled_pair_stays_with_one_developer(tmp_path: Path) -> None:
    with Scheduler(tmp_path / "coupled.db", max_model_slots=2, max_review_queue=2, default_owner_limit=1) as sched:
        sched.register_owner("alice", role="developer", max_concurrent=1)
        sched.register_owner("bob", role="developer", max_concurrent=1)
        sched.register_owner("rev", role="reviewer", max_concurrent=1)

        sched.add_task(TaskSpec(task_id="c1", title="Schema change", coupled_group="cg_export"))
        sched.add_task(TaskSpec(task_id="c2", title="Migration", coupled_group="cg_export"))
        sched.add_task(TaskSpec(task_id="ind", title="Unrelated doc"))

        first = sched.dispatch_ready()
        assert {d.task_id for d in first.dispatched} == {"c1", "ind"}
        c1_owner = sched.get_task("c1")["owner"]
        # c2 must NOT be dispatched to the other developer while c1's owner is busy.
        assert sched.get_task("c2")["status"] == "pending"
        assert sched.get_task("ind")["owner"] != c1_owner

        # Even explicit attempt to split the coupled group raises CouplingViolationError.
        other_owner = "bob" if c1_owner == "alice" else "alice"
        with pytest.raises(CouplingViolationError):
            sched.add_task(TaskSpec(task_id="c3", title="Bad split", coupled_group="cg_export", owner=other_owner))

        sched.complete_task("c1")
        sched.finish_review("c1", reviewer="rev", accepted=True)
        second = sched.dispatch_ready()
        assert any(d.task_id == "c2" and d.owner == c1_owner for d in second.dispatched)


def test_missing_answer_stops_only_dependents_and_groups_duplicates(tmp_path: Path) -> None:
    with Scheduler(tmp_path / "block.db", max_model_slots=3, max_review_queue=3) as sched:
        sched.register_owner("alice", role="developer", max_concurrent=3)
        sched.add_task(TaskSpec(task_id="root_blocked", title="Needs CSV dialect", missing_answers=["csv_dialect"]))
        sched.add_task(TaskSpec(task_id="child_blocked", title="Depends on root", depends_on=["root_blocked"]))
        sched.add_task(TaskSpec(task_id="free_1", title="Independent A"))
        sched.add_task(TaskSpec(task_id="free_2", title="Independent B"))

        # Reporting the same blocker multiple times groups into one blocker entry.
        sched.report_blocker(
            "missing_answer:csv_dialect",
            category="missing_answer",
            reason="Need quoting rule",
            task_ids=["root_blocked", "child_blocked"],
        )
        sched.report_blocker(
            "missing_answer:csv_dialect",
            category="missing_answer",
            reason="Need quoting rule",
            task_ids=["root_blocked"],
        )

        res = sched.dispatch_ready()
        assert {d.task_id for d in res.dispatched} == {"free_1", "free_2"}
        assert sched.get_task("root_blocked")["status"] == "pending"
        assert sched.get_task("child_blocked")["status"] == "pending"

        grouped = sched.grouped_blockers()
        assert "missing_answer:csv_dialect" in grouped
        assert grouped["missing_answer:csv_dialect"]["occurrence_count"] == 3
        assert sorted(grouped["missing_answer:csv_dialect"]["affected_tasks"]) == ["child_blocked", "root_blocked"]

        sched.resolve_blocker("missing_answer:csv_dialect")
        res2 = sched.dispatch_ready()
        assert [d.task_id for d in res2.dispatched] == ["root_blocked"]


def test_unsettled_interface_serialized_and_accepted_contract_allows_parallel_consumers(tmp_path: Path) -> None:
    with Scheduler(tmp_path / "iface.db", max_model_slots=3, max_review_queue=3) as sched:
        sched.register_owner("dev", role="developer", max_concurrent=3)
        sched.register_interface("export_contract", status="unsettled")
        sched.add_task(TaskSpec(task_id="p1", title="Draft contract A", produces_interface="export_contract"))
        sched.add_task(TaskSpec(task_id="p2", title="Draft contract B", produces_interface="export_contract"))
        sched.add_task(TaskSpec(task_id="cons1", title="Consumer 1", consumes_interfaces=["export_contract"]))
        sched.add_task(TaskSpec(task_id="cons2", title="Consumer 2", consumes_interfaces=["export_contract"]))

        r1 = sched.dispatch_ready()
        # Only one producer runs while unsettled; neither consumer runs.
        assert [d.task_id for d in r1.dispatched] == ["p1"]

        sched.accept_interface("export_contract", version=1, spec={"columns": ["id", "name"]})
        r2 = sched.dispatch_ready()
        assert {d.task_id for d in r2.dispatched} == {"cons1", "cons2"}


def test_resource_claims_and_input_versions(tmp_path: Path) -> None:
    with Scheduler(tmp_path / "claims.db", max_model_slots=3, max_review_queue=3) as sched:
        sched.register_owner("dev", role="developer", max_concurrent=3)
        sched.set_input_version("schema", "v1")

        sched.add_task(
            TaskSpec(
                task_id="w1",
                title="Write parser",
                claims=[ResourceClaim("parser.py", "exclusive")],
                input_versions={"schema": "v1"},
            )
        )
        sched.add_task(
            TaskSpec(
                task_id="r1",
                title="Read parser",
                claims=[ResourceClaim("parser.py", "shared")],
            )
        )
        sched.add_task(
            TaskSpec(
                task_id="stale",
                title="Needs v2",
                input_versions={"schema": "v2"},
            )
        )
        res = sched.dispatch_ready()
        assert [d.task_id for d in res.dispatched] == ["w1"]

        sched.set_input_version("schema", "v2")
        res2 = sched.dispatch_ready()
        assert [d.task_id for d in res2.dispatched] == ["stale"]


def test_cycle_detection_and_forbidden_management_or_private_discussions(tmp_path: Path) -> None:
    with Scheduler(tmp_path / "policy.db") as sched:
        sched.register_owner("dev", role="developer")
        sched.add_task(TaskSpec(task_id="a", title="A"))
        sched.add_task(TaskSpec(task_id="b", title="B", depends_on=["a"]))
        with pytest.raises(CycleError) as exc:
            sched.add_dependency("a", "b")
        assert "a" in exc.value.cycle and "b" in exc.value.cycle

        with pytest.raises(PolicyViolationError):
            sched.register_owner("middle_manager", role="manager")
        with pytest.raises(PolicyViolationError):
            sched.register_owner("team_manager", role="developer")
        with pytest.raises(PolicyViolationError):
            sched.record_report(producer="dev", recipient="peer_dev", ref_uri="ref://1", summary="hi")
        with pytest.raises(PolicyViolationError):
            sched.record_report(producer="dev", recipient="orchestrator", ref_uri="ref://2", summary="secret", private=True)
        assert sched.list_reports() == []
        assert all(a["role"] in {"orchestrator", "developer", "reviewer"} for a in sched.list_agents())
