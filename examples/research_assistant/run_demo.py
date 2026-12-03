"""Runnable MOCK demo for the approval-gated research assistant.

Usage:
    uv run --locked python examples/research_assistant/run_demo.py --decision approve|deny|expire

``approve``/``deny`` use real MCP stdio + separate ``gateway.py`` subprocess +
upstream ``approval_lab.cli`` subprocess. ``expire`` uses an in-memory MCP
``ClientSession`` + injectable clock (test convenience ONLY, NOT a trust boundary).
"""

from __future__ import annotations

import argparse
import asyncio
from datetime import timedelta
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from typing import Any, Iterable

if __package__ in {None, ""}:
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.shared.memory import create_connected_server_and_client_session

from examples.research_assistant.assistant import GatewayClient, MCPAgentClient, ResearchAssistant, ResearchReport
from examples.research_assistant.fetch_adapter import FetchCall, SOURCE_B, SOURCE_C, SourceDestination, read_call_log

SANDBOX_ID = "sandbox-research-demo"
EXPECTED_TOOLS = {"request_network_access", "get_approval_status"}
DEFAULT_TIMEOUT_SECONDS = 30.0


class DemoCheckError(RuntimeError):
    """Raised when a demo invariant check fails (never stripped under -O)."""


def _check(condition: bool, message: str) -> None:
    if not condition:
        raise DemoCheckError(message)


def run_operator_cli(
    db_path: str | Path, action: str, request_id: str, *, identity: str, timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS
) -> dict[str, Any]:
    """Run upstream ``approval_lab.cli`` with explicit identity and fail clearly on error."""
    if action not in {"approve", "deny"}:
        raise ValueError(f"Unsupported operator action: {action}")
    completed = subprocess.run(
        [sys.executable, "-m", "approval_lab.cli", "--db", str(db_path), action, request_id, "--identity", identity],
        capture_output=True, text=True, check=False, timeout=timeout_seconds,
    )
    payload: Any = None
    if completed.stdout.strip():
        try:
            payload = json.loads(completed.stdout)
        except json.JSONDecodeError:
            payload = None

    if completed.returncode != 0:
        detail = (
            payload["error"] if isinstance(payload, dict) and "error" in payload
            else (completed.stderr.strip() or completed.stdout.strip() or f"exit {completed.returncode}")
        )
        raise RuntimeError(f"operator CLI '{action}' failed (exit {completed.returncode}): {detail}")
    if not isinstance(payload, dict) or "status" not in payload:
        raise RuntimeError(f"operator CLI '{action}' returned unexpected output: {completed.stdout!r}")
    return payload


def _calls_for(calls: Iterable[FetchCall], dest: SourceDestination) -> tuple[int, int]:
    matching = [c for c in calls if (c.domain, c.port, c.path) == dest.key]
    return len(matching), sum(1 for c in matching if c.succeeded)


def _print_call_log(calls: Iterable[FetchCall]) -> None:
    call_list = list(calls)
    print("Fetch adapter call log:")
    if not call_list:
        print("  (empty)")
        return
    for c in call_list:
        outcome = "succeeded" if c.succeeded else f"FAILED: {c.error}"
        print(f"  #{c.sequence}: {c.source_id} -> {c.domain}:{c.port}{c.path} ({c.fixture_file}) [{outcome}]")


async def run_stdio_scenario(decision: str, *, timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS) -> ResearchReport:
    _check(decision in {"approve", "deny"}, f"Unexpected stdio scenario decision: {decision}")
    with TemporaryDirectory(prefix="research-assistant-mock-") as tmp_dir:
        db_path = Path(tmp_dir) / "approvals.sqlite3"
        call_log = Path(tmp_dir) / "gateway-calls.jsonl"
        fetcher = GatewayClient(db_path=db_path, sandbox_id=SANDBOX_ID, timeout_seconds=timeout_seconds, call_log_path=call_log)
        params = StdioServerParameters(command=sys.executable, args=["-m", "approval_lab.mcp_server", "--db", str(db_path)])

        async def _execute() -> ResearchReport:
            async with stdio_client(params) as (reader, writer):
                async with ClientSession(reader, writer, read_timeout_seconds=timedelta(seconds=timeout_seconds)) as session:
                    await session.initialize()
                    assistant = ResearchAssistant(sandbox_id=SANDBOX_ID, agent_client=MCPAgentClient(session), fetcher=fetcher)

                    print(f"=== Research Assistant Demo [MODE: MOCK | scenario={decision}] ===")
                    print("Transport: real MCP stdio agent server + separate gateway CLI + upstream approval_lab.cli")
                    print("Isolation: NONE (MOCK local fixtures; no OpenShell sandbox, no Keyper)\n")

                    tools = await assistant.available_tools()
                    print(f"1. Agent MCP tools: {', '.join(tools)}")
                    _check(len(tools) == 2 and set(tools) == EXPECTED_TOOLS, f"Unexpected agent MCP tools: {tools}")

                    state = await assistant.start_research()
                    _check(state.initial_status == "pending" and state.needed_source == SOURCE_B, f"Bad initial state: {state}")
                    print(f"2. Read pre-allowed {state.source_a.source_id} ({state.source_a.label})")
                    print(f"   Discovered need for {state.needed_source.source_id} ({state.needed_source.label})")
                    print(f"   Created pending request via Agent MCP: request_id={state.request_id} status={state.initial_status}")

                    pre = fetcher.fetch(state.needed_source, request_id=state.request_id)
                    b_att, b_ok = _calls_for(read_call_log(call_log), SOURCE_B)
                    print(f"3. Pre-approval fetch for {SOURCE_B.source_id}: allowed={pre.allowed} reason={pre.reason} (calls={b_ok}, attempted={b_att})")
                    _check(not pre.allowed and pre.reason == "not_approved", f"Pre-approval fetch not blocked: {pre}")
                    _check(b_att == 0 and b_ok == 0, f"Adapter called before approval: {b_att}/{b_ok}")

                    op_res = run_operator_cli(db_path, decision, state.request_id, identity="demo-approver", timeout_seconds=timeout_seconds)
                    expected = "approved" if decision == "approve" else "denied"
                    _check(op_res["status"] == expected, f"Expected operator status {expected}, got {op_res}")
                    print(f"4. Upstream operator CLI ({decision}): status={op_res['status']} approver={op_res.get('approver_id')}")

                    if decision == "approve":
                        c_res = fetcher.fetch(SOURCE_C, request_id=state.request_id)
                        c_att, c_ok = _calls_for(read_call_log(call_log), SOURCE_C)
                        print(f"5. Unapproved {SOURCE_C.source_id} with B's approval: allowed={c_res.allowed} reason={c_res.reason} (calls={c_ok}, attempted={c_att})")
                        _check(not c_res.allowed and c_res.reason == "change_mismatch" and c_att == 0 and c_ok == 0, f"Source C check failed: {c_res}")

                        wrong_path = SourceDestination(SOURCE_B.source_id, SOURCE_B.domain, SOURCE_B.port, "/reports/other-unapproved.json")
                        p_res = fetcher.fetch(wrong_path, request_id=state.request_id)
                        print(f"6. Wrong path on B's host ({wrong_path.label}): allowed={p_res.allowed} reason={p_res.reason}")
                        _check(not p_res.allowed and p_res.reason == "destination_mismatch", f"Path check failed: {p_res}")

                    report = await assistant.complete_research(state)
                    consulted = [s.source_id for s in report.sources_consulted]
                    blocked = [s.source_id for s in report.sources_not_consulted]
                    print(f"{7 if decision == 'approve' else 5}. Assistant completed research: approval_status={report.approval_status} sources_consulted={consulted}")

                    calls = read_call_log(call_log)
                    b_att, b_ok = _calls_for(calls, SOURCE_B)
                    if decision == "approve":
                        _check(report.approval_status == "approved" and consulted == ["source-a", "source-b"] and not blocked, f"Approve report mismatch: {report}")
                        replay = fetcher.fetch(SOURCE_B, request_id=state.request_id)
                        calls = read_call_log(call_log)
                        b_att, b_ok = _calls_for(calls, SOURCE_B)
                        print(f"8. Replay {SOURCE_B.source_id} with consumed request_id: allowed={replay.allowed} reason={replay.reason} (calls={b_ok}, attempted={b_att})")
                        _check(not replay.allowed and replay.reason == "already_consumed" and b_att == 1 and b_ok == 1, f"Replay check failed: {replay}")
                    else:
                        _check(report.approval_status == "denied" and consulted == ["source-a"] and blocked == ["source-b"] and b_att == 0 and b_ok == 0, f"Deny check failed: {report}")

                    print("\n--- Final Research Report ---")
                    print(report.format_report())
                    print()
                    _print_call_log(calls)
                    print(f"\nPASS (MOCK, scenario={decision}): no real network call, OpenShell policy, or Keyper auth occurred.")
                    return report

        return await asyncio.wait_for(_execute(), timeout=timeout_seconds * 2)


async def run_expire_scenario(*, timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS) -> ResearchReport:
    from approval_lab.approval_service import ApprovalService
    from approval_lab.approval_store import ApprovalStore
    from approval_lab.mcp_server import create_server
    from approval_lab.mock_identity import MockIdentity
    from examples.research_assistant.fetch_adapter import LocalFixtureFetchAdapter
    from examples.research_assistant.gateway import PolicyGatedFetcher

    with TemporaryDirectory(prefix="research-assistant-expire-") as tmp_dir:
        now = [1000.0]
        service = ApprovalService(ApprovalStore(Path(tmp_dir) / "approvals.sqlite3"), MockIdentity(), ttl_seconds=300, clock=lambda: now[0])
        adapter = LocalFixtureFetchAdapter()
        fetcher = PolicyGatedFetcher(adapter, service, sandbox_id=SANDBOX_ID)

        async def _execute() -> ResearchReport:
            async with create_connected_server_and_client_session(
                create_server(service), read_timeout_seconds=timedelta(seconds=timeout_seconds)
            ) as session:
                assistant = ResearchAssistant(sandbox_id=SANDBOX_ID, agent_client=MCPAgentClient(session), fetcher=fetcher)
                print("=== Research Assistant Demo [MODE: MOCK | scenario=expire] ===")
                print("Transport: in-memory MCP ClientSession + in-process PolicyGatedFetcher with injectable clock (test convenience ONLY, NOT a trust boundary)")
                print("Isolation: NONE (MOCK local fixtures; no OpenShell sandbox, no Keyper)\n")

                tools = await assistant.available_tools()
                print(f"1. Agent MCP tools: {', '.join(tools)}")
                _check(len(tools) == 2 and set(tools) == EXPECTED_TOOLS, f"Unexpected tools: {tools}")

                state = await assistant.start_research()
                _check(state.initial_status == "pending", f"Expected pending, got {state.initial_status}")
                print(f"2. Read pre-allowed {state.source_a.source_id} ({state.source_a.label}); requested {state.needed_source.source_id} -> request_id={state.request_id}")

                reviewed = service.status(state.request_id)
                approved = service.decide(state.request_id, "demo-approver", approve=True)
                _check(approved["status"] == "approved", f"Expected approved, got {approved}")
                print(f"3. Human operator approved at t={now[0]:.0f} (expires_at={reviewed['expires_at']:.0f}, status={approved['status']})")

                now[0] = reviewed["expires_at"]
                print(f"4. Injectable clock advanced to exact expiry boundary t={now[0]:.0f} (no sleep)")

                report = await assistant.complete_research(state)
                b_att, b_ok = len(adapter.calls_for(SOURCE_B)), len(adapter.succeeded_calls_for(SOURCE_B))
                print(f"5. Assistant completed research after expiry: approval_status={report.approval_status} (calls={b_ok}, attempted={b_att})")

                _check(
                    report.approval_status == "expired"
                    and [s.source_id for s in report.sources_consulted] == ["source-a"]
                    and len(report.sources_not_consulted) == 1
                    and report.sources_not_consulted[0].gate_reason == "expired"
                    and b_att == 0 and b_ok == 0,
                    f"Expiry check failed: {report}",
                )
                print("\n--- Final Research Report ---")
                print(report.format_report())
                print()
                _print_call_log(adapter.calls)
                print("\nPASS (MOCK, scenario=expire): expired approval stayed blocked without any sleep or real network call.")
                return report

        return await asyncio.wait_for(_execute(), timeout=timeout_seconds)


def _leaf_messages(exc: BaseException) -> list[str]:
    if isinstance(exc, BaseExceptionGroup):
        return [msg for sub in exc.exceptions for msg in _leaf_messages(sub)]
    return [str(exc)]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="MOCK research assistant demo with separate human approval.")
    parser.add_argument("--decision", choices=["approve", "deny", "expire"], required=True)
    args = parser.parse_args(argv)
    failed = False
    try:
        asyncio.run(run_expire_scenario() if args.decision == "expire" else run_stdio_scenario(args.decision))
    except* (DemoCheckError, RuntimeError, TimeoutError) as exc:
        print(f"FAIL (MOCK, scenario={args.decision}): {'; '.join(_leaf_messages(exc))}", file=sys.stderr)
        failed = True
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
