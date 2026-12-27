from __future__ import annotations

import io
import json
from pathlib import Path

import pytest

from prkit.controller_api import (
    API_VERSION,
    CODEX_LIVE_VERIFIED,
    ControllerAPI,
    ExampleControllerClient,
    IsolationError,
    LocalTransportServer,
    MCPStdioBridge,
    OwnerOnlyError,
)


def _setup_csv_project(db_path: Path) -> ControllerAPI:
    api = ControllerAPI(db_path)
    api.create_project(
        project_id="csv_proj",
        name="CSV Export Project",
        owner_token="owner-secret",
        isolation_profile="sandbox-v1",
        budget_limit_cents=100,
        token_limit=1000,
        initial_state={"stage": "parser_done"},
    )
    api.enroll_controller(
        project_id="csv_proj",
        owner_token="owner-secret",
        controller_id="builtin",
        controller_token="builtin-tok",
        kind="builtin",
        max_spend_cents=60,
        max_tokens=600,
        isolation_profile="sandbox-v1",
        owner_approved=True,
    )
    api.enroll_controller(
        project_id="csv_proj",
        owner_token="owner-secret",
        controller_id="ext_test",
        controller_token="ext-tok",
        kind="external",
        max_spend_cents=50,
        max_tokens=500,
        isolation_profile="sandbox-v1",
        owner_approved=True,
    )
    api.enroll_controller(
        project_id="csv_proj",
        owner_token="owner-secret",
        controller_id="advisory_ui",
        controller_token="adv-tok",
        kind="advisory",
        capabilities=["project:read", "decisions:read", "handoff:advisory"],
        owner_approved=True,
        supports_mcp=False,
    )
    return api


def test_switch_from_builtin_to_external_client_and_security_rejections(tmp_path: Path) -> None:
    with _setup_csv_project(tmp_path / "ctrl.db") as api:
        server = LocalTransportServer(api)
        acq = api.acquire_control(
            project_id="csv_proj",
            controller_id="builtin",
            controller_token="builtin-tok",
        )
        builtin_gen = acq["generation"]

        # Built-in makes initial decisions halfway through the CSV project.
        builtin_client = ExampleControllerClient(
            project_id="csv_proj",
            controller_id="builtin",
            token="builtin-tok",
            send_line=server.handle_line,
        )
        r_dec = builtin_client.record_decision(
            generation=builtin_gen,
            decision_type="interface_frozen",
            summary="Frozen CSV header contract",
            ref_uri="doc://csv/header-v1",
        )
        assert r_dec["ok"] is True

        # Reject concurrent control while built-in holds active lease.
        with pytest.raises(Exception, match="already controlled"):
            api.acquire_control(project_id="csv_proj", controller_id="ext_test", controller_token="ext-tok")

        # Require equivalent isolation and metering for external autonomous control.
        with pytest.raises(IsolationError):
            api.enroll_controller(
                project_id="csv_proj",
                owner_token="owner-secret",
                controller_id="unsafe_ext",
                controller_token="tok",
                kind="external",
                isolation_profile="",
                max_spend_cents=10,
                max_tokens=100,
            )

        # Reject granting owner-only capabilities to controllers.
        with pytest.raises(OwnerOnlyError):
            api.enroll_controller(
                project_id="csv_proj",
                owner_token="owner-secret",
                controller_id="bad_cap",
                controller_token="tok",
                capabilities=["owner:raise_budget"],
                isolation_profile="sandbox-v1",
                max_spend_cents=10,
                max_tokens=100,
            )

        # Hand off to external test client halfway through the CSV project.
        handoff = api.handoff_control(
            project_id="csv_proj",
            owner_token="owner-secret",
            to_controller_id="ext_test",
            reason="mid_project_switch",
        )
        ext_gen = handoff["generation"]
        assert ext_gen == builtin_gen + 1

        ext_client = ExampleControllerClient(
            project_id="csv_proj",
            controller_id="ext_test",
            token="ext-tok",
            send_line=server.handle_line,
        )
        # Retrieve missed decisions via cursor.
        missed = ext_client.retrieve_missed_decisions(since_seq=0)
        assert missed["ok"] is True
        types = [d["decision_type"] for d in missed["result"]["decisions"]]
        assert "interface_frozen" in types
        assert "control_handoff" in types

        # Delegate through Swarm and return result.
        deleg = ext_client.delegate(
            generation=ext_gen,
            worker="dev_csv",
            task_ref="task://csv/writer",
            estimated_cost_cents=20,
            estimated_tokens=150,
        )
        assert deleg["ok"] is True
        assert deleg["result"]["status"] == "completed"
        assert deleg["result"]["result_ref"].startswith("swarm://csv_proj/")

        # Reject stale generation from previous built-in controller.
        stale = builtin_client.record_decision(
            generation=builtin_gen,
            decision_type="late",
            summary="stale write",
            ref_uri="doc://late",
        )
        assert stale["ok"] is False
        assert stale["error"]["code"] == "STALE_GENERATION"

        # Reject unauthorized spend exceeding controller ceiling.
        over = ext_client.delegate(
            generation=ext_gen,
            worker="dev_csv",
            task_ref="task://csv/expensive",
            estimated_cost_cents=45,  # 20 already spent + 45 > 50 cap
            estimated_tokens=100,
        )
        assert over["ok"] is False
        assert over["error"]["code"] == "UNAUTHORIZED_SPEND"

        # Reject owner-only calls over local RPC.
        owner_call = ext_client.raw_call("owner.raise_budget", {"new_limit_cents": 99999})
        assert owner_call["ok"] is False
        assert owner_call["error"]["code"] == "OWNER_ONLY"

        # Reject unsupported API version.
        bad_ver = ExampleControllerClient(
            project_id="csv_proj",
            controller_id="ext_test",
            token="ext-tok",
            api_version="9.9",
            send_line=server.handle_line,
        ).read_project()
        assert bad_ver["ok"] is False
        assert bad_ver["error"]["code"] == "UNSUPPORTED_VERSION"

        # Advisory handoff is strictly read-only for unsupported clients.
        adv_client = ExampleControllerClient(
            project_id="csv_proj",
            controller_id="advisory_ui",
            token="adv-tok",
            send_line=server.handle_line,
        )
        adv = adv_client.advisory_handoff()
        assert adv["ok"] is True
        assert adv["result"]["can_mutate"] is False
        assert adv["result"]["codex_live_verified"] is False
        assert adv_client.record_decision(
            generation=ext_gen,
            decision_type="x",
            summary="blocked",
            ref_uri="ref://x",
        )["ok"] is False


def test_loopback_transport_and_mcp_stdio_bridge_close_preserves_project(tmp_path: Path) -> None:
    with _setup_csv_project(tmp_path / "mcp.db") as api:
        server = LocalTransportServer(api)
        addr = server.start_loopback()
        try:
            acq = api.acquire_control(
                project_id="csv_proj",
                controller_id="ext_test",
                controller_token="ext-tok",
                transport="mcp-stdio",
            )
            gen = acq["generation"]

            tcp_client = ExampleControllerClient(
                project_id="csv_proj",
                controller_id="ext_test",
                token="ext-tok",
                tcp_address=addr,
            )
            proj = tcp_client.read_project()
            assert proj["ok"] is True
            assert proj["result"]["generation"] == gen

            # Drive optional MCP bridge over stdin/stdout; note Codex live verification flag is False.
            messages = [
                {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
                {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
                {
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "tools/call",
                    "params": {
                        "name": "prkit_delegate_swarm",
                        "arguments": {
                            "project_id": "csv_proj",
                            "generation": gen,
                            "worker": "dev_mcp",
                            "task_ref": "task://csv/escape",
                            "estimated_cost_cents": 15,
                            "estimated_tokens": 80,
                        },
                    },
                },
            ]
            inp = io.StringIO("\n".join(json.dumps(m) for m in messages) + "\n")
            out = io.StringIO()
            bridge = MCPStdioBridge(
                api,
                project_id="csv_proj",
                controller_id="ext_test",
                token="ext-tok",
                generation=gen,
            )
            close_info = bridge.serve(inp, out)
            responses = [json.loads(line) for line in out.getvalue().splitlines() if line.strip()]
            assert responses[0]["result"]["_meta"]["codex_live_verified"] is False
            assert CODEX_LIVE_VERIFIED is False
            assert len(responses[1]["result"]["tools"]) == 5
            assert responses[2]["result"]["isError"] is False

            # Closing the bridge preserves the project and waits without a permitted successor.
            assert close_info["status"] == "waiting"
            assert "no_permitted_successor" in close_info["waiting_reason"]
            after = tcp_client.read_project()
            assert after["ok"] is True
            assert after["result"]["status"] == "waiting"
            assert after["result"]["delegation_count"] == 1
        finally:
            server.stop()
