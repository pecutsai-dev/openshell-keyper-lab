"""Acceptance and regression tests for the MOCK research assistant example (Issue #7)."""

from __future__ import annotations

import ast
import asyncio
from collections import deque
from contextlib import asynccontextmanager
from datetime import timedelta
import gc
import inspect
import json
from pathlib import Path
import shutil
import subprocess
import sys
import types

_REPO_ROOT = str(Path(__file__).resolve().parents[1])
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.shared.memory import create_connected_server_and_client_session

from approval_lab.approval_service import ApprovalService
from approval_lab.approval_store import ApprovalStore
from approval_lab.mcp_server import create_server
from approval_lab.mock_identity import MockIdentity
from approval_lab.models import ApprovalError
from examples.research_assistant import assistant as assistant_module, fetch_adapter as fetch_adapter_module
from examples.research_assistant.assistant import GatewayClient, MCPAgentClient, ResearchAssistant
from examples.research_assistant.fetch_adapter import (
    FIXTURES_DIR, FetchResult, LocalFixtureFetchAdapter, SOURCE_A, SOURCE_B, SOURCE_C, SourceDestination, read_call_log,
)
from examples.research_assistant.gateway import PolicyGatedFetcher
from examples.research_assistant.run_demo import main as run_demo_main, run_operator_cli

SANDBOX_ID = "sandbox-research-test"
FORBIDDEN_TYPES = (ApprovalService, ApprovalStore, MockIdentity)
SUBPROCESS_TIMEOUT = 30.0
MCP_READ_TIMEOUT = timedelta(seconds=15)


def _find_forbidden_objects(root: object, *, max_depth: int = 12) -> list[tuple[str, str]]:
    """Bounded BFS via vars(), closures, and gc.get_referents() stopping at module/type boundaries."""
    hits: list[tuple[str, str]] = []
    seen: set[int] = set()
    queue: deque[tuple[object, int, str]] = deque([(root, 0, "root")])
    while queue:
        obj, depth, path = queue.popleft()
        if id(obj) in seen:
            continue
        seen.add(id(obj))
        if isinstance(obj, FORBIDDEN_TYPES):
            hits.append((path, f"instance:{type(obj).__name__}"))
        elif isinstance(obj, type) and obj in FORBIDDEN_TYPES:
            hits.append((path, f"class:{obj.__name__}"))
        elif inspect.ismethod(obj) and isinstance(getattr(obj, "__self__", None), FORBIDDEN_TYPES):
            hits.append((path, f"bound_method:{type(obj.__self__).__name__}.{obj.__name__}"))
        if depth >= max_depth or isinstance(obj, (type, types.ModuleType, str, bytes, int, float, bool, type(None))):
            continue

        children: list[tuple[str, object]] = []
        try:
            obj_vars = vars(obj)
            if isinstance(obj_vars, dict):
                children.extend((f"{path}.{k}", v) for k, v in obj_vars.items())
        except TypeError:
            pass
        if inspect.ismethod(obj):
            children.extend([(f"{path}.__self__", obj.__self__), (f"{path}.__func__", obj.__func__)])
        if inspect.isfunction(obj) and obj.__closure__:
            for i, cell in enumerate(obj.__closure__):
                try:
                    children.append((f"{path}.__closure__[{i}]", cell.cell_contents))
                except ValueError:
                    pass
        children.extend((f"{path}->ref[{i}]", r) for i, r in enumerate(gc.get_referents(obj)) if not isinstance(r, (type, types.ModuleType)))
        queue.extend((c, depth + 1, cp) for cp, c in children if id(c) not in seen)
    return hits


@asynccontextmanager
async def _in_memory_harness(tmp_path: Path, *, fixtures_dir: Path = FIXTURES_DIR):
    """In-memory ClientSession + injected clock (test convenience ONLY, NOT a trust boundary)."""
    now = [1000.0]
    service = ApprovalService(ApprovalStore(tmp_path / "approvals.sqlite3"), MockIdentity(), ttl_seconds=300, clock=lambda: now[0])
    adapter = LocalFixtureFetchAdapter(fixtures_dir=fixtures_dir)
    fetcher = PolicyGatedFetcher(adapter, service, sandbox_id=SANDBOX_ID)
    async with create_connected_server_and_client_session(create_server(service), read_timeout_seconds=MCP_READ_TIMEOUT) as session:
        assistant = ResearchAssistant(sandbox_id=SANDBOX_ID, agent_client=MCPAgentClient(session), fetcher=fetcher)
        yield {"now": now, "service": service, "adapter": adapter, "fetcher": fetcher, "assistant": assistant}


def test_agent_cannot_reach_approval_interface(tmp_path: Path):
    """stdio+gateway assistant exposes only request/status tools and reaches no approval internals."""
    async def check_inmem():
        async with _in_memory_harness(tmp_path / "inmem") as env:
            return {tag for _, tag in _find_forbidden_objects(env["assistant"])}

    assert {"instance:ApprovalService", "instance:ApprovalStore", "instance:MockIdentity"} <= asyncio.run(asyncio.wait_for(check_inmem(), timeout=15))

    db_path = tmp_path / "boundary.sqlite3"
    gw = GatewayClient(db_path=db_path, sandbox_id=SANDBOX_ID, timeout_seconds=SUBPROCESS_TIMEOUT)

    async def inspect_stdio():
        params = StdioServerParameters(command=sys.executable, args=["-m", "approval_lab.mcp_server", "--db", str(db_path)])
        async with stdio_client(params) as (r, w), ClientSession(r, w, read_timeout_seconds=MCP_READ_TIMEOUT) as session:
            await session.initialize()
            assistant = ResearchAssistant(sandbox_id=SANDBOX_ID, agent_client=MCPAgentClient(session), fetcher=gw)
            return await assistant.available_tools(), _find_forbidden_objects(assistant)

    tools, hits = asyncio.run(asyncio.wait_for(inspect_stdio(), timeout=30))
    assert len(tools) == 2 and set(tools) == {"request_network_access", "get_approval_status"}
    assert hits == [], f"Forbidden objects reachable: {hits}"

    forbidden = {
        "operator", "examples.research_assistant.operator", "gateway", "examples.research_assistant.gateway",
        "ApprovalService", "approval_lab.approval_service", "ApprovalStore", "approval_lab.approval_store",
        "MockIdentity", "approval_lab.mock_identity",
    }
    for mod in (assistant_module, fetch_adapter_module):
        imported: set[str] = set()
        for node in ast.walk(ast.parse(inspect.getsource(mod))):
            if isinstance(node, ast.Import):
                imported.update(a.name for a in node.names)
            elif isinstance(node, ast.ImportFrom):
                if node.module:
                    imported.add(node.module)
                imported.update(a.name for a in node.names)
        assert not (forbidden & imported), f"{mod.__name__} imported {forbidden & imported}"


def test_no_fetch_before_approval(tmp_path: Path):
    """start_research reads A only; pending/missing-id fetches of B stay blocked with empty call log."""
    async def scenario():
        async with _in_memory_harness(tmp_path) as env:
            state = await env["assistant"].start_research()
            assert state.initial_status == "pending" and state.needed_source == SOURCE_B
            assert len(env["adapter"].succeeded_calls_for(SOURCE_A)) == 1
            assert env["adapter"].calls_for(SOURCE_B) == () and env["adapter"].calls_for(SOURCE_C) == ()

            no_id = env["fetcher"].fetch(SOURCE_B)
            pending = env["fetcher"].fetch(SOURCE_B, request_id=state.request_id)
            assert not no_id.allowed and no_id.reason == "approval_required" and no_id.content is None
            assert not pending.allowed and pending.reason == "not_approved" and pending.content is None
            assert env["adapter"].calls_for(SOURCE_B) == ()

            report = await env["assistant"].complete_research(state)
            assert report.approval_status == "pending" and env["adapter"].calls_for(SOURCE_B) == ()
            assert [s.source_id for s in report.sources_consulted] == ["source-a"]
            assert [s.source_id for s in report.sources_not_consulted] == ["source-b"]
            assert "READY_FOR_MOCK_RELEASE" not in report.answer

    asyncio.run(asyncio.wait_for(scenario(), timeout=15))


def test_denied_source_stays_blocked_and_is_reported(tmp_path: Path):
    """denied request leaves B unfetched and report explicitly states denial."""
    async def scenario():
        async with _in_memory_harness(tmp_path) as env:
            state = await env["assistant"].start_research()
            denied = env["service"].decide(state.request_id, "demo-approver", approve=False)
            assert denied["status"] == "denied" and denied["approver_id"] == "demo-approver"

            report = await env["assistant"].complete_research(state)
            assert report.approval_status == "denied" and env["adapter"].calls_for(SOURCE_B) == ()
            assert [s.source_id for s in report.sources_consulted] == ["source-a"]
            blocked = report.sources_not_consulted[0]
            assert (blocked.source_id, blocked.approval_status, blocked.gate_reason) == ("source-b", "denied", "not_approved")
            formatted = report.format_report()
            assert "DENIED" in report.answer and "NOT read" in report.answer
            assert "READY_FOR_MOCK_RELEASE" not in formatted and "median_latency_ms" not in formatted

    asyncio.run(asyncio.wait_for(scenario(), timeout=15))


@pytest.mark.parametrize("approve_before_expiry", [False, True])
def test_expired_request_stays_blocked(tmp_path: Path, approve_before_expiry: bool):
    """expiry enforced at exact expires_at boundary using injected clock (no sleep)."""
    async def scenario():
        async with _in_memory_harness(tmp_path) as env:
            state = await env["assistant"].start_research()
            record = env["service"].status(state.request_id)
            if approve_before_expiry:
                assert env["service"].decide(state.request_id, "demo-approver", approve=True)["status"] == "approved"
            env["now"][0] = record["expires_at"]
            if not approve_before_expiry:
                with pytest.raises(ApprovalError, match="expired"):
                    env["service"].decide(state.request_id, "demo-approver", approve=True)

            report = await env["assistant"].complete_research(state)
            assert report.approval_status == "expired" and env["adapter"].calls_for(SOURCE_B) == ()
            assert [s.source_id for s in report.sources_consulted] == ["source-a"]
            assert report.sources_not_consulted[0].gate_reason == "expired"
            assert "EXPIRED" in report.answer and "READY_FOR_MOCK_RELEASE" not in report.answer

    asyncio.run(asyncio.wait_for(scenario(), timeout=15))


def test_approved_source_read_once_unapproved_blocked_replay_rejected(tmp_path: Path):
    """approved request reads B once, keeps C unfetched, and rejects single-use replay."""
    async def scenario():
        async with _in_memory_harness(tmp_path) as env:
            state = await env["assistant"].start_research()
            assert env["service"].decide(state.request_id, "demo-approver", approve=True)["status"] == "approved"

            c_with_b = env["fetcher"].fetch(SOURCE_C, request_id=state.request_id)
            c_no_id = env["fetcher"].fetch(SOURCE_C)
            assert not c_with_b.allowed and c_with_b.reason == "change_mismatch" and c_with_b.content is None
            assert not c_no_id.allowed and c_no_id.reason == "approval_required" and c_no_id.content is None
            assert env["adapter"].calls_for(SOURCE_C) == ()

            report = await env["assistant"].complete_research(state)
            assert report.approval_status == "approved" and report.sources_not_consulted == ()
            assert len(env["adapter"].succeeded_calls_for(SOURCE_B)) == 1 and env["adapter"].calls_for(SOURCE_C) == ()
            assert [s.source_id for s in report.sources_consulted] == ["source-a", "source-b"]
            assert "READY_FOR_MOCK_RELEASE" in report.answer and "median_latency_ms=42" in report.answer

            replay = env["fetcher"].fetch(SOURCE_B, request_id=state.request_id)
            assert not replay.allowed and replay.reason == "already_consumed" and replay.content is None
            replay_report = await env["assistant"].complete_research(state)
            assert replay_report.sources_not_consulted[0].gate_reason == "already_consumed"
            assert len(env["adapter"].succeeded_calls_for(SOURCE_B)) == 1
            assert not env["fetcher"].fetch(SOURCE_C, request_id=state.request_id).allowed
            assert env["adapter"].calls_for(SOURCE_C) == ()

    asyncio.run(asyncio.wait_for(scenario(), timeout=15))


def test_operator_without_approver_role_cannot_approve(tmp_path: Path):
    """demo-viewer cannot approve; request stays pending and B stays unfetched."""
    async def scenario():
        async with _in_memory_harness(tmp_path) as env:
            state = await env["assistant"].start_research()
            with pytest.raises(ApprovalError, match="approver_not_authorized"):
                env["service"].decide(state.request_id, "demo-viewer", approve=True)
            report = await env["assistant"].complete_research(state)
            assert report.approval_status == "pending" and env["adapter"].calls_for(SOURCE_B) == ()

    asyncio.run(asyncio.wait_for(scenario(), timeout=15))


def test_fails_closed_when_approval_service_unavailable():
    """storage/service error fails closed without touching the fixture adapter."""
    class BrokenChecker:
        def consume(self, request_id, change):
            raise OSError("approval store offline")

    adapter = LocalFixtureFetchAdapter()
    result = PolicyGatedFetcher(adapter, BrokenChecker(), sandbox_id=SANDBOX_ID).fetch(SOURCE_B, request_id="any")
    assert not result.allowed and result.reason == "approval_service_unavailable" and adapter.calls == ()


def test_fetch_failure_after_consume_fails_closed(tmp_path: Path):
    """fixture read error after consume fails closed, keeps approval consumed, and logs failed attempt."""
    broken_dir = tmp_path / "broken"
    broken_dir.mkdir()
    shutil.copy2(FIXTURES_DIR / "source_a.json", broken_dir / "source_a.json")
    (broken_dir / "source_b.json").write_text("{invalid json", encoding="utf-8")

    async def in_memory_check():
        async with _in_memory_harness(tmp_path / "inmem", fixtures_dir=broken_dir) as env:
            state = await env["assistant"].start_research()
            env["service"].decide(state.request_id, "demo-approver", approve=True)
            report = await env["assistant"].complete_research(state)
            assert [s.source_id for s in report.sources_consulted] == ["source-a"]
            assert report.sources_not_consulted[0].gate_reason == "fetch_failed_after_consume"
            assert "NOT read" in report.answer and "consumed" in report.answer.lower()
            assert env["service"].status(state.request_id)["consumed"] is True
            assert env["fetcher"].fetch(SOURCE_B, request_id=state.request_id).reason == "already_consumed"
            b_calls = env["adapter"].calls_for(SOURCE_B)
            assert len(b_calls) == 1 and not b_calls[0].succeeded and b_calls[0].error is not None
            assert env["adapter"].succeeded_calls_for(SOURCE_B) == ()

    asyncio.run(asyncio.wait_for(in_memory_check(), timeout=15))

    (broken_dir / "source_b.json").unlink()
    gw_db, call_log = tmp_path / "gw.sqlite3", tmp_path / "gw-calls.jsonl"
    svc = ApprovalService(ApprovalStore(gw_db), MockIdentity())
    req_id = svc.request(SOURCE_B.network_change(SANDBOX_ID), "Need Source B")["request_id"]
    svc.decide(req_id, "demo-approver", approve=True)

    gw_res = GatewayClient(
        db_path=gw_db, sandbox_id=SANDBOX_ID, timeout_seconds=SUBPROCESS_TIMEOUT, fixtures_dir=broken_dir, call_log_path=call_log
    ).fetch(SOURCE_B, request_id=req_id)
    assert not gw_res.allowed and gw_res.reason == "fetch_failed_after_consume" and gw_res.content is None
    assert svc.status(req_id)["consumed"] is True
    logged = read_call_log(call_log)
    assert len(logged) == 1 and not logged[0].succeeded and logged[0].error is not None


def test_wrong_path_rejected_without_consuming_approval(tmp_path: Path):
    """wrong path or unknown source on B's host fails with destination_mismatch before consume; exact B succeeds."""
    db_path, call_log = tmp_path / "f3.sqlite3", tmp_path / "f3-calls.jsonl"
    svc = ApprovalService(ApprovalStore(db_path), MockIdentity())
    req_id = svc.request(SOURCE_B.network_change(SANDBOX_ID), "Need Source B")["request_id"]
    svc.decide(req_id, "demo-approver", approve=True)

    client = GatewayClient(db_path=db_path, sandbox_id=SANDBOX_ID, timeout_seconds=SUBPROCESS_TIMEOUT, call_log_path=call_log)
    for bad in (
        SourceDestination(SOURCE_B.source_id, SOURCE_B.domain, SOURCE_B.port, "/other"),
        SourceDestination("x", SOURCE_B.domain, SOURCE_B.port, "/other"),
    ):
        res = client.fetch(bad, request_id=req_id)
        assert not res.allowed and res.reason == "destination_mismatch" and res.content is None

    gw_cmd = [sys.executable, "-m", "examples.research_assistant.gateway", "fetch", "--db", str(db_path), "--sandbox-id", SANDBOX_ID, "--request-id", req_id, "--source", "source-b"]
    cli_bad = subprocess.run([*gw_cmd, "--path", "/wrong.json"], capture_output=True, text=True, check=False, timeout=SUBPROCESS_TIMEOUT)
    assert cli_bad.returncode == 0 and json.loads(cli_bad.stdout.strip()) == {"allowed": False, "reason": "destination_mismatch"}
    assert svc.status(req_id)["consumed"] is False and read_call_log(call_log) == ()

    cli_ok = subprocess.run([*gw_cmd, "--call-log", str(call_log)], capture_output=True, text=True, check=False, timeout=SUBPROCESS_TIMEOUT)
    lines = [ln for ln in cli_ok.stdout.splitlines() if ln.strip()]
    assert cli_ok.returncode == 0 and len(lines) == 1
    payload = json.loads(lines[0])
    assert payload["allowed"] is True and payload["reason"] == "approved_and_consumed"
    assert payload["content"]["readiness_verdict"] == "READY_FOR_MOCK_RELEASE" and svc.status(req_id)["consumed"] is True
    assert len(read_call_log(call_log)) == 1 and read_call_log(call_log)[0].succeeded is True


def test_demo_checks_hold_under_python_O(monkeypatch, capsys):
    """demo checks hold under python -O and exit non-zero without printing PASS if an invariant fails."""
    script = Path(__file__).resolve().parents[1] / "examples/research_assistant/run_demo.py"
    ok = subprocess.run([sys.executable, "-O", str(script), "--decision", "expire"], capture_output=True, text=True, check=False, timeout=SUBPROCESS_TIMEOUT)
    assert ok.returncode == 0 and "PASS (MOCK, scenario=expire)" in ok.stdout

    orig_fetch = GatewayClient.fetch

    def broken_fetch(self, destination, *, request_id=None):
        if destination == SOURCE_B and request_id is not None:
            return FetchResult(destination, True, "broken_bypass", {"metrics": {}, "readiness_verdict": "BAD"})
        return orig_fetch(self, destination, request_id=request_id)

    monkeypatch.setattr(GatewayClient, "fetch", broken_fetch)
    rc = run_demo_main(["--decision", "deny"])
    captured = capsys.readouterr()
    assert rc == 1 and "PASS (" not in captured.out and "FAIL (" in captured.err


def test_operator_cli_requires_identity_and_reports_errors(tmp_path: Path):
    """upstream approval_lab.cli requires --identity; non-zero exit raises clear RuntimeError, never KeyError."""
    db_path = tmp_path / "op.sqlite3"
    svc = ApprovalService(ApprovalStore(db_path), MockIdentity())
    req_id = svc.request(SOURCE_B.network_change(SANDBOX_ID), "Need Source B")["request_id"]

    missing_id = subprocess.run(
        [sys.executable, "-m", "approval_lab.cli", "--db", str(db_path), "approve", req_id],
        capture_output=True, text=True, check=False, timeout=SUBPROCESS_TIMEOUT,
    )
    assert missing_id.returncode != 0 and "--identity" in missing_id.stderr

    with pytest.raises(RuntimeError, match="approver_not_authorized"):
        run_operator_cli(db_path, "approve", req_id, identity="demo-viewer", timeout_seconds=SUBPROCESS_TIMEOUT)

    approved = run_operator_cli(db_path, "approve", req_id, identity="demo-approver", timeout_seconds=SUBPROCESS_TIMEOUT)
    assert approved["status"] == "approved" and approved["approver_id"] == "demo-approver"


@pytest.mark.parametrize("decision", ["approve", "deny"])
def test_end_to_end_stdio_mcp_gateway_and_operator_cli(tmp_path: Path, decision: str):
    """E2E: real stdio MCP server + unified MCPAgentClient + GatewayClient + upstream operator CLI."""
    db_path, call_log = tmp_path / f"e2e-{decision}.sqlite3", tmp_path / f"e2e-{decision}.jsonl"
    fetcher = GatewayClient(db_path=db_path, sandbox_id=SANDBOX_ID, timeout_seconds=SUBPROCESS_TIMEOUT, call_log_path=call_log)

    async def scenario():
        params = StdioServerParameters(command=sys.executable, args=["-m", "approval_lab.mcp_server", "--db", str(db_path)])
        async with stdio_client(params) as (r, w), ClientSession(r, w, read_timeout_seconds=MCP_READ_TIMEOUT) as session:
            await session.initialize()
            assistant = ResearchAssistant(sandbox_id=SANDBOX_ID, agent_client=MCPAgentClient(session), fetcher=fetcher)
            assert set(await assistant.available_tools()) == {"request_network_access", "get_approval_status"}
            state = await assistant.start_research()
            assert [c for c in read_call_log(call_log) if c.source_id == "source-b"] == []
            decided = run_operator_cli(db_path, decision, state.request_id, identity="demo-approver", timeout_seconds=SUBPROCESS_TIMEOUT)
            assert decided["status"] == ("approved" if decision == "approve" else "denied")
            return await assistant.complete_research(state)

    report = asyncio.run(asyncio.wait_for(scenario(), timeout=30))
    b_calls = [c for c in read_call_log(call_log) if c.source_id == "source-b"]
    if decision == "approve":
        assert [s.source_id for s in report.sources_consulted] == ["source-a", "source-b"]
        assert len(b_calls) == 1 and b_calls[0].succeeded is True
    else:
        assert [s.source_id for s in report.sources_consulted] == ["source-a"]
        assert [s.source_id for s in report.sources_not_consulted] == ["source-b"] and b_calls == []


@pytest.mark.parametrize("decision", ["approve", "deny", "expire"])
def test_demo_scenarios_run(decision: str, capsys):
    """E2E: run_demo.py exits 0 and prints PASS with verified scenario markers."""
    assert run_demo_main(["--decision", decision]) == 0
    out = capsys.readouterr().out
    assert f"scenario={decision}" in out and "MODE: MOCK" in out and "PASS (MOCK" in out
    if decision == "approve":
        assert "sources_consulted=['source-a', 'source-b']" in out
        assert all(r in out for r in ("reason=already_consumed", "reason=change_mismatch", "reason=destination_mismatch"))
    elif decision == "deny":
        assert "DENIED by the human operator" in out and "sources_consulted=['source-a']" in out
    else:
        assert "EXPIRED before consumption" in out and "calls=0, attempted=0" in out and "NOT a trust boundary" in out
