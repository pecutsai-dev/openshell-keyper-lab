"""Deterministic MOCK research assistant (no LLM, agent-side interface only).

Trust boundary (default stdio + gateway mode): never imports ``gateway.py``,
``ApprovalService``, ``ApprovalStore``, ``MockIdentity``, or operator code.
Uses a single ``MCPAgentClient`` over MCP ``ClientSession`` (stdio or in-memory)
and ``GatewayClient`` (separate ``gateway.py`` subprocess).
"""

from __future__ import annotations

from dataclasses import dataclass
import json
import os
from pathlib import Path
import subprocess
import sys
from typing import Any

from mcp import ClientSession

from examples.research_assistant.fetch_adapter import FetchResult, SOURCE_A, SourceDestination

RESEARCH_QUESTION = (
    "Is Project Lantern v2.4 ready for its synthetic mock release, "
    "and what are its verified benchmark metrics?"
)
_REPO_ROOT = Path(__file__).resolve().parents[2]


class MCPAgentClient:
    """Single agent-side MCP client working over stdio or in-memory ClientSession."""

    def __init__(self, session: ClientSession) -> None:
        self._session = session

    async def list_tools(self) -> list[str]:
        return [tool.name for tool in (await self._session.list_tools()).tools]

    async def _call(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        result = await self._session.call_tool(name, args)
        if result.isError or not isinstance(result.structuredContent, dict):
            raise RuntimeError(f"MCP {name} failed: {result.content}")
        return dict(result.structuredContent)

    async def request_network_access(self, *, sandbox_id: str, domain: str, port: int, reason: str) -> dict[str, Any]:
        return await self._call("request_network_access", {"sandbox_id": sandbox_id, "domain": domain, "port": port, "reason": reason})

    async def get_approval_status(self, request_id: str) -> dict[str, Any]:
        return await self._call("get_approval_status", {"request_id": request_id})


class GatewayClient:
    """Subprocess client for the separate trusted ``examples.research_assistant.gateway`` CLI."""

    def __init__(
        self,
        *,
        db_path: str | Path,
        sandbox_id: str,
        timeout_seconds: float = 30.0,
        fixtures_dir: str | Path | None = None,
        call_log_path: str | Path | None = None,
        python_executable: str | None = None,
    ) -> None:
        self._db_path = Path(db_path)
        self.sandbox_id = sandbox_id
        self._timeout_seconds = float(timeout_seconds)
        self._fixtures_dir = None if fixtures_dir is None else Path(fixtures_dir)
        self._call_log_path = None if call_log_path is None else Path(call_log_path)
        self._python_executable = python_executable or sys.executable

    def _subprocess_env(self) -> dict[str, str]:
        env = dict(os.environ)
        root = str(_REPO_ROOT)
        existing = env.get("PYTHONPATH")
        if not existing:
            env["PYTHONPATH"] = root
        elif root not in existing.split(os.pathsep):
            env["PYTHONPATH"] = f"{root}{os.pathsep}{existing}"
        return env

    def fetch(self, destination: SourceDestination, *, request_id: str | None = None) -> FetchResult:
        cmd = [
            self._python_executable, "-m", "examples.research_assistant.gateway", "fetch",
            "--db", str(self._db_path), "--sandbox-id", self.sandbox_id,
            "--source", destination.source_id, "--domain", destination.normalized_domain,
            "--port", str(destination.port), "--path", destination.path,
        ]
        if request_id:
            cmd.extend(["--request-id", request_id])
        if self._fixtures_dir is not None:
            cmd.extend(["--fixtures-dir", str(self._fixtures_dir)])
        if self._call_log_path is not None:
            cmd.extend(["--call-log", str(self._call_log_path)])

        try:
            completed = subprocess.run(
                cmd, capture_output=True, text=True, check=False,
                timeout=self._timeout_seconds, env=self._subprocess_env(),
            )
        except subprocess.TimeoutExpired:
            return FetchResult(destination, False, "gateway_timeout")
        except OSError:
            return FetchResult(destination, False, "gateway_unavailable")

        if completed.returncode != 0:
            return FetchResult(destination, False, "gateway_unavailable")

        lines = [ln.strip() for ln in completed.stdout.splitlines() if ln.strip()]
        if len(lines) != 1:
            return FetchResult(destination, False, "gateway_protocol_error")
        try:
            payload = json.loads(lines[0])
        except json.JSONDecodeError:
            return FetchResult(destination, False, "gateway_protocol_error")

        if not isinstance(payload, dict) or not isinstance(payload.get("allowed"), bool):
            return FetchResult(destination, False, "gateway_protocol_error")
        allowed = payload["allowed"]
        content = payload.get("content") if allowed and isinstance(payload.get("content"), dict) else None
        if allowed and content is None:
            return FetchResult(destination, False, "gateway_protocol_error")
        return FetchResult(destination, allowed, str(payload.get("reason", "unknown")), content)


@dataclass(frozen=True)
class PendingResearchState:
    question: str
    source_a: SourceDestination
    source_a_content: dict[str, Any]
    needed_source: SourceDestination
    request_id: str
    initial_status: str


@dataclass(frozen=True)
class ConsultedSource:
    source_id: str
    label: str
    access_path: str


@dataclass(frozen=True)
class BlockedSource:
    source_id: str
    label: str
    approval_status: str
    gate_reason: str


@dataclass(frozen=True)
class ResearchReport:
    question: str
    answer: str
    sources_consulted: tuple[ConsultedSource, ...]
    sources_not_consulted: tuple[BlockedSource, ...]
    request_id: str
    approval_status: str
    mode: str = "MOCK"

    def format_report(self) -> str:
        lines = [
            f"Mode: {self.mode} (synthetic fixtures, no real OpenShell isolation, no real Keyper)",
            f"Question: {self.question}",
            f"Approval request: {self.request_id} (status={self.approval_status})",
            f"Answer: {self.answer}",
            "Sources consulted:",
            *(f"  - {s.source_id} ({s.label}) [{s.access_path}]" for s in self.sources_consulted),
            "Sources NOT consulted:",
        ]
        if not self.sources_not_consulted:
            lines.append("  - (none)")
        else:
            lines.extend(
                f"  - {b.source_id} ({b.label}) [status={b.approval_status}, gate_reason={b.gate_reason}]"
                for b in self.sources_not_consulted
            )
        return "\n".join(lines)


class ResearchAssistant:
    """Deterministic research assistant with strictly agent-side capabilities."""

    def __init__(
        self,
        *,
        sandbox_id: str,
        agent_client: MCPAgentClient,
        fetcher: Any,
        question: str = RESEARCH_QUESTION,
        initial_source: SourceDestination = SOURCE_A,
    ) -> None:
        self.sandbox_id = sandbox_id
        self._agent_client = agent_client
        self._fetcher = fetcher
        self.question = question
        self.initial_source = initial_source

    async def available_tools(self) -> list[str]:
        return await self._agent_client.list_tools()

    async def start_research(self) -> PendingResearchState:
        """Read Source A, discover Source B, and create a pending approval request."""
        fetch_a = self._fetcher.fetch(self.initial_source)
        if not fetch_a.allowed or fetch_a.content is None:
            raise RuntimeError(f"Initial allowed source {self.initial_source.label} could not be read: {fetch_a.reason}")

        fu = fetch_a.content["required_follow_up"]
        needed = SourceDestination(str(fu["source_id"]), str(fu["domain"]), int(fu["port"]), str(fu["path"]))
        record = await self._agent_client.request_network_access(
            sandbox_id=self.sandbox_id, domain=needed.domain, port=needed.port, reason=str(fu["reason"])
        )
        return PendingResearchState(
            self.question, self.initial_source, fetch_a.content, needed, str(record["request_id"]), str(record["status"])
        )

    async def complete_research(self, state: PendingResearchState) -> ResearchReport:
        """Check status via agent MCP and attempt gated fetch of Source B."""
        approval_status = str((await self._agent_client.get_approval_status(state.request_id))["status"])
        fetch_b = self._fetcher.fetch(state.needed_source, request_id=state.request_id)
        consulted = [ConsultedSource(state.source_a.source_id, state.source_a.label, "pre_allowed")]
        not_consulted: list[BlockedSource] = []

        if fetch_b.allowed and fetch_b.content is not None:
            consulted.append(ConsultedSource(state.needed_source.source_id, state.needed_source.label, "approved_and_consumed"))
            m = fetch_b.content["metrics"]
            answer = (
                f"{state.source_a_content['summary']} Verified benchmark report ({state.needed_source.source_id}): "
                f"verdict={fetch_b.content['readiness_verdict']}, median_latency_ms={m['median_latency_ms']}, "
                f"p99_latency_ms={m['p99_latency_ms']}, peak_memory_mib={m['peak_memory_mib']}, "
                f"regression_checks_passed={m['regression_checks_passed']}."
            )
        else:
            not_consulted.append(BlockedSource(state.needed_source.source_id, state.needed_source.label, approval_status, fetch_b.reason))
            target = f"{state.needed_source.source_id} ({state.needed_source.label})"
            if fetch_b.reason == "fetch_failed_after_consume":
                note = f"Fetch of {target} FAILED after single-use approval was consumed; the source was NOT read and the approval was consumed (not refunded)."
            elif approval_status == "denied":
                note = f"Access to {target} was DENIED by the human operator and was NOT read."
            elif approval_status == "expired" or fetch_b.reason == "expired":
                note = f"Access request for {target} EXPIRED before consumption and was NOT read."
            else:
                note = f"Access to {target} remained blocked (status={approval_status}, reason={fetch_b.reason}) and was NOT read."
            answer = f"Incomplete answer (Source A only): {state.source_a_content['summary']} {note} Release readiness benchmark metrics remain unverified."

        return ResearchReport(
            state.question, answer, tuple(consulted), tuple(not_consulted), state.request_id, approval_status
        )
