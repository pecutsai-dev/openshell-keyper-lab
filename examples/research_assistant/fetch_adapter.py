"""MOCK local fixture reader and fixed source registry (no approval logic)."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
import json
from pathlib import Path
from typing import Any, Iterable

from approval_lab.models import NetworkChange

FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures"


@dataclass(frozen=True)
class SourceDestination:
    """Exact synthetic source endpoint (source key + host + port + path)."""

    source_id: str
    domain: str
    port: int
    path: str
    fixture_file: str = field(default="", compare=False, repr=False)

    @property
    def normalized_domain(self) -> str:
        return self.domain.lower().rstrip(".")

    @property
    def key(self) -> tuple[str, int, str]:
        return (self.normalized_domain, self.port, self.path)

    @property
    def label(self) -> str:
        return f"{self.normalized_domain}:{self.port}{self.path}"

    def network_change(self, sandbox_id: str) -> NetworkChange:
        return NetworkChange(sandbox_id=sandbox_id, domain=self.domain, port=self.port)


SOURCE_A = SourceDestination("source-a", "catalog.lantern.example", 443, "/docs/lantern-v2-4-overview.json", "source_a.json")
SOURCE_B = SourceDestination("source-b", "benchmarks.lantern.example", 443, "/reports/v2-4-metrics.json", "source_b.json")
SOURCE_C = SourceDestination("source-c", "archive.lantern.example", 443, "/restricted/unapproved-notes.json", "source_c.json")
SOURCE_REGISTRY: dict[str, SourceDestination] = {s.source_id: s for s in (SOURCE_A, SOURCE_B, SOURCE_C)}


@dataclass(frozen=True)
class FetchCall:
    sequence: int
    source_id: str
    domain: str
    port: int
    path: str
    fixture_file: str
    succeeded: bool = True
    error: str | None = None


@dataclass(frozen=True)
class FetchResult:
    destination: SourceDestination
    allowed: bool
    reason: str
    content: dict[str, Any] | None = None


def append_call_log(log_path: Path, calls: Iterable[FetchCall]) -> None:
    calls_list = list(calls)
    if not calls_list:
        return
    log_path.parent.mkdir(parents=True, exist_ok=True)
    prior = sum(1 for ln in log_path.read_text(encoding="utf-8").splitlines() if ln.strip()) if log_path.exists() else 0
    with log_path.open("a", encoding="utf-8") as handle:
        for offset, call in enumerate(calls_list, start=1):
            handle.write(json.dumps({**asdict(call), "sequence": prior + offset}, ensure_ascii=True) + "\n")


def read_call_log(log_path: Path) -> tuple[FetchCall, ...]:
    if not log_path.exists():
        return ()
    return tuple(FetchCall(**json.loads(ln)) for ln in log_path.read_text(encoding="utf-8").splitlines() if ln.strip())


class LocalFixtureFetchAdapter:
    """Local-only fixture reader that logs attempted vs succeeded reads."""

    def __init__(self, fixtures_dir: Path = FIXTURES_DIR) -> None:
        self._fixtures_dir = Path(fixtures_dir)
        self._calls: list[FetchCall] = []

    @property
    def calls(self) -> tuple[FetchCall, ...]:
        return tuple(self._calls)

    @property
    def succeeded_calls(self) -> tuple[FetchCall, ...]:
        return tuple(c for c in self._calls if c.succeeded)

    def calls_for(self, destination: SourceDestination) -> tuple[FetchCall, ...]:
        return tuple(c for c in self._calls if (c.domain, c.port, c.path) == destination.key)

    def succeeded_calls_for(self, destination: SourceDestination) -> tuple[FetchCall, ...]:
        return tuple(c for c in self._calls if c.succeeded and (c.domain, c.port, c.path) == destination.key)

    def _record(self, dest: SourceDestination, fixture: str, *, succeeded: bool, error: str | None = None) -> None:
        self._calls.append(
            FetchCall(len(self._calls) + 1, dest.source_id, dest.normalized_domain, dest.port, dest.path, fixture, succeeded, error)
        )

    def fetch(self, destination: SourceDestination) -> dict[str, Any]:
        registered = SOURCE_REGISTRY.get(destination.source_id)
        fixture = destination.fixture_file or (registered.fixture_file if registered and registered.key == destination.key else "")
        if not fixture:
            msg = f"Unknown synthetic fixture destination: {destination.label}"
            self._record(destination, "", succeeded=False, error=f"KeyError: {msg}")
            raise KeyError(msg)
        try:
            content = json.loads((self._fixtures_dir / fixture).read_text(encoding="utf-8"))
        except Exception as exc:
            self._record(destination, fixture, succeeded=False, error=f"{type(exc).__name__}: {exc}")
            raise
        self._record(destination, fixture, succeeded=True)
        return content
