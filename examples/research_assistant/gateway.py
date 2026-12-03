"""Trusted-process MOCK fetch gateway and single approval gate implementation.

Usage:
    python -m examples.research_assistant.gateway fetch --db <path> --request-id <id> --source <key>

Enforces path-level binding against ``SOURCE_REGISTRY`` before consuming
single-use approvals via ``apply_mock_policy_update``, then reads local
fixtures and fails closed if a read fails after consumption.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sqlite3
from typing import Any, Iterable, Mapping

from approval_lab.approval_service import ApprovalService
from approval_lab.approval_store import ApprovalStore
from approval_lab.mock_identity import MockIdentity
from approval_lab.mock_policy_update import ApprovalChecker, apply_mock_policy_update
from examples.research_assistant.fetch_adapter import (
    FIXTURES_DIR,
    FetchResult,
    LocalFixtureFetchAdapter,
    SOURCE_A,
    SOURCE_REGISTRY,
    SourceDestination,
    append_call_log,
)

DEFAULT_SANDBOX_ID = "sandbox-research-demo"


class PolicyGatedFetcher:
    """Single approval-gated MOCK fetcher in front of ``LocalFixtureFetchAdapter``."""

    def __init__(
        self,
        adapter: LocalFixtureFetchAdapter,
        checker: ApprovalChecker,
        *,
        sandbox_id: str,
        pre_allowed: Iterable[SourceDestination] = (SOURCE_A,),
        source_registry: Mapping[str, SourceDestination] = SOURCE_REGISTRY,
    ) -> None:
        self._adapter = adapter
        self._checker = checker
        self.sandbox_id = sandbox_id
        self._pre_allowed = frozenset(dest.key for dest in pre_allowed)
        self._registry = dict(source_registry)

    def fetch(self, destination: SourceDestination, *, request_id: str | None = None) -> FetchResult:
        registered = self._registry.get(destination.source_id)
        if registered is None or destination.key != registered.key:
            return FetchResult(destination, False, "destination_mismatch")

        if registered.key in self._pre_allowed:
            try:
                return FetchResult(destination, True, "pre_allowed", self._adapter.fetch(registered))
            except Exception:
                return FetchResult(destination, False, "fetch_failed")

        if not request_id:
            return FetchResult(destination, False, "approval_required")

        try:
            change = registered.network_change(self.sandbox_id)
        except ValueError:
            return FetchResult(destination, False, "invalid_destination")

        outcome = apply_mock_policy_update(self._checker, request_id, change)
        if not outcome.get("applied"):
            return FetchResult(destination, False, str(outcome.get("reason", "not_approved")))

        try:
            return FetchResult(destination, True, "approved_and_consumed", self._adapter.fetch(registered))
        except Exception:
            return FetchResult(destination, False, "fetch_failed_after_consume")


def execute_gateway_fetch(
    *,
    db_path: str | Path,
    source_key: str,
    request_id: str | None = None,
    sandbox_id: str = DEFAULT_SANDBOX_ID,
    domain: str | None = None,
    port: int | None = None,
    path: str | None = None,
    fixtures_dir: Path = FIXTURES_DIR,
    call_log_path: Path | None = None,
) -> dict[str, Any]:
    """Run one gated fetch in the trusted gateway process."""
    reg = SOURCE_REGISTRY.get(source_key)
    requested = SourceDestination(
        source_id=source_key,
        domain=domain if domain is not None else (reg.domain if reg else ""),
        port=port if port is not None else (reg.port if reg else 0),
        path=path if path is not None else (reg.path if reg else ""),
    )
    try:
        service = ApprovalService(ApprovalStore(db_path), MockIdentity())
    except (OSError, sqlite3.Error, ValueError):
        return {"allowed": False, "reason": "approval_service_unavailable"}

    adapter = LocalFixtureFetchAdapter(fixtures_dir=fixtures_dir)
    result = PolicyGatedFetcher(adapter, service, sandbox_id=sandbox_id).fetch(requested, request_id=request_id or None)
    if call_log_path is not None and adapter.calls:
        append_call_log(call_log_path, adapter.calls)

    payload: dict[str, Any] = {"allowed": result.allowed, "reason": result.reason}
    if result.allowed and result.content is not None:
        payload["content"] = result.content
    return payload


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Trusted-process MOCK fetch gateway.")
    fetch_p = parser.add_subparsers(dest="command", required=True).add_parser("fetch")
    fetch_p.add_argument("--db", required=True)
    fetch_p.add_argument("--source", required=True)
    fetch_p.add_argument("--request-id", default=None)
    fetch_p.add_argument("--sandbox-id", default=DEFAULT_SANDBOX_ID)
    fetch_p.add_argument("--domain", default=None)
    fetch_p.add_argument("--port", type=int, default=None)
    fetch_p.add_argument("--path", default=None)
    fetch_p.add_argument("--fixtures-dir", default=str(FIXTURES_DIR))
    fetch_p.add_argument("--call-log", default=None)
    args = parser.parse_args(argv)

    payload = execute_gateway_fetch(
        db_path=args.db,
        source_key=args.source,
        request_id=args.request_id,
        sandbox_id=args.sandbox_id,
        domain=args.domain,
        port=args.port,
        path=args.path,
        fixtures_dir=Path(args.fixtures_dir),
        call_log_path=Path(args.call_log) if args.call_log else None,
    )
    print(json.dumps(payload, separators=(",", ":"), ensure_ascii=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
