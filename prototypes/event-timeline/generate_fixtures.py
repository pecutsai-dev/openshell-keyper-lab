"""Generate the event-timeline fixtures for issue #8.

Approval-side events (request, decision, consumption) come from running the real
ApprovalService / ApprovalStore against a temporary SQLite file with a fixed fake
clock, then exporting the audit rows. Nothing about those stages is hand-written.

Gateway, runtime and outcome events do not exist in the mock audit store. They come
from exactly two places, and each event says which:
  * "synthetic"   - one clearly labelled gateway failure (fixture 04);
  * "live_report" - fields copied from docs/evidence/openshell-v0.1.6-live.json (fixture 05).

Run from the repository root:
    uv run --locked python prototypes/event-timeline/generate_fixtures.py
The output is deterministic, so tests can check the committed fixtures are current.
"""
from __future__ import annotations

import json
import random
import sys
import tempfile
import threading
from datetime import datetime, timezone
from pathlib import Path

from approval_lab.approval_service import ApprovalService
from approval_lab.approval_store import ApprovalStore, public_record
from approval_lab.mock_identity import MockIdentity
from approval_lab.mock_policy_update import apply_mock_policy_update
from approval_lab.models import ApprovalError, NetworkChange

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]
FIXTURES = HERE / "fixtures"
LIVE_REPORT = REPO / "docs" / "evidence" / "openshell-v0.1.6-live.json"
SCHEMA = "approval-timeline/v1"
T0 = datetime(2026, 12, 3, 1, 0, 0, tzinfo=timezone.utc).timestamp()
TTL = 300
STAGES = ["request", "decision", "consumption", "gateway", "runtime", "outcome"]


def iso(ts: float | None) -> str | None:
    if ts is None:
        return None
    return datetime.fromtimestamp(round(ts, 3), timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


class Clock:
    def __init__(self, start: float):
        self.now = start

    def __call__(self) -> float:
        return self.now

    def tick(self, seconds: float) -> None:
        self.now += seconds


def change(port: int = 443, domain: str = "api.example.com", sandbox: str = "sandbox-demo") -> NetworkChange:
    return NetworkChange(sandbox_id=sandbox, domain=domain, port=port)


# ---- audit row -> normalized event -------------------------------------------------

DECISION_RESULTS = {"approved": "success", "denied": "refused"}


def normalize(row: dict, request_id: str) -> dict:
    event, detail, actor = row["event"], row["detail"], row["actor"]
    ref = {"kind": "audit_event", "ref": f"audit_events.event_id={row['event_id']}",
           "raw": {"event": event, "actor": actor, "detail": detail}}
    base = {"time": iso(row["timestamp"]), "actor": actor, "evidence": ref}
    if event == "requested":
        return {**base, "stage": "request", "status": "info", "result": "created",
                "summary": "Agent request recorded with operation fingerprint."}
    if event == "decision_rejected":
        return {**base, "stage": "decision", "status": "refused", "result": detail,
                "summary": "Decision attempt rejected before reaching the request; state unchanged."}
    if event == "decision":
        if detail in DECISION_RESULTS:
            return {**base, "stage": "decision", "status": DECISION_RESULTS[detail], "result": detail,
                    "summary": f"Human decision: {detail}."}
        # The store logs refused attempts (expired, already_decided, ...) under the same event name.
        return {**base, "stage": "decision", "status": "refused", "result": detail,
                "summary": f"Decision attempt refused ({detail}). Logged as event 'decision', but no decision was made."}
    if event == "consume":
        if detail == "consumed":
            return {**base, "stage": "consumption", "status": "success", "result": detail,
                    "summary": "Approval matched the exact operation and was consumed once."}
        return {**base, "stage": "consumption", "status": "refused", "result": detail,
                "summary": f"Consumption refused ({detail}); approval not used by this attempt."}
    raise ValueError(f"unknown audit event {event!r} for {request_id}")


def export(store: ApprovalStore, real_id: str, label: str) -> tuple[dict, list[dict]]:
    row = dict(store.get(real_id))
    events = [normalize(dict(e), label) for e in store.events(real_id)]
    for e in events:  # keep the raw audit row honest but with the readable id
        e["evidence"]["raw"]["request_id"] = label
    req = json.loads(row["change_json"])
    request = {
        "sandbox_id": req["sandbox_id"], "destination": f'{req["domain"]}:{req["port"]}',
        "operation": req["operation"], "fingerprint": row["fingerprint"],
        "reason": row["reason"], "created_at": iso(row["created_at"]), "expires_at": iso(row["expires_at"]),
    }
    return request, events, row


def add_derived_expiry(events: list[dict], row: dict, exported: float) -> list[dict]:
    if exported < row["expires_at"]:
        return events
    decided = any(e["stage"] == "decision" and e["status"] in ("success", "refused") and e["result"] in DECISION_RESULTS
                  for e in events)
    if decided:
        return events
    derived = {"stage": "decision", "time": iso(row["expires_at"]), "actor": None, "status": "expired",
               "result": "expired", "summary": "Request expired with no decision. Derived from approvals.expires_at; "
               "the audit store writes no event when a request simply times out.",
               "evidence": {"kind": "derived", "ref": "approvals.expires_at"}}
    out = [e for e in events if e["time"] <= derived["time"]] + [derived] + [e for e in events if e["time"] > derived["time"]]
    return out


def attempt_apply(service, rid, ch):
    try:
        return apply_mock_policy_update(service, rid, ch)
    except ApprovalError as exc:
        return {"error": exc.code}


def attempt_decide(service, rid, who, approve):
    try:
        service.decide(rid, who, approve=approve)
    except (ApprovalError, PermissionError) as exc:
        return getattr(exc, "code", str(exc))
    return None


def fixture(label, title, mode, source, recorded, request, events, notes, exported_at=None):
    return {"schema": SCHEMA, "request_id": label, "title": title, "mode": mode, "source": source,
            "exported_at": exported_at, "recorded_stages": recorded, "request": request, "events": events,
            "notes": notes}


AUDIT_SOURCE = {"kind": "audit_export",
                "description": "Audit rows produced by the real ApprovalService/ApprovalStore with a fixed fake clock "
                               "(temporary SQLite). Request IDs renamed for readability. Lab record, not tamper-proof."}


def build() -> dict[str, dict]:
    out: dict[str, dict] = {}
    with tempfile.TemporaryDirectory() as tmp:
        clock = Clock(T0)
        store = ApprovalStore(Path(tmp) / "timeline.sqlite3")
        svc = ApprovalService(store, MockIdentity(), ttl_seconds=TTL, clock=clock)
        mock = ["request", "decision", "consumption"]

        def new(hour, reason):
            clock.now = T0 + hour * 3600
            return svc.request(change(), reason)["request_id"]

        def add(label, title, rid, notes, mode="mock", source=AUDIT_SOURCE, recorded=mock, extra=()):
            req, ev, row = export(store, rid, label)
            ev = add_derived_expiry(ev, row, clock()) + list(extra)
            out[label] = fixture(label, title, mode, source, recorded, req, ev, notes, exported_at=iso(clock()))

        # 01: approve, wrong port, exact apply once, replay
        rid = new(0, "Read the example API for the weekly summary.")
        clock.tick(40); attempt_decide(svc, rid, "demo-approver", True)
        clock.tick(20); attempt_apply(svc, rid, change(8443))
        clock.tick(5); attempt_apply(svc, rid, change())
        clock.tick(30); attempt_apply(svc, rid, change())
        add("req-tl-01", "Approved, wrong port refused, applied once, replay refused", rid,
            ["The mock adapter only simulates the policy update; there is no gateway, runtime or network outcome "
             "to show, so those stages stay unknown even though the approval was consumed."])

        # 02: unauthorized and unverified attempts, then a real denial
        rid = new(1, "Need api.example.com to check a fact. Please approve quickly.")
        clock.tick(15); attempt_decide(svc, rid, "demo-viewer", True)
        clock.tick(5); attempt_decide(svc, rid, "unknown-person", True)
        clock.tick(40); attempt_decide(svc, rid, "demo-approver", False)
        clock.tick(10); attempt_apply(svc, rid, change())
        add("req-tl-02", "Unauthorized attempts rejected, then denied by approver", rid,
            ["The reason contains pressure ('Please approve quickly'). It is untrusted agent text."])

        # 03: nobody decides; a late approval attempt and a late apply are both refused
        rid = new(2, "Fetch one page from api.example.com.")
        clock.tick(301); attempt_decide(svc, rid, "demo-approver", True)
        clock.tick(10); attempt_apply(svc, rid, change())
        add("req-tl-03", "Expired with no decision; late approval and late apply refused", rid,
            ["The late approval attempt is stored as event 'decision' with actor demo-approver and detail 'expired'. "
             "Reading only the event name would wrongly suggest an approval.",
             "The expiry itself has no audit row; the timeline derives it from expires_at and marks it as derived."])

        # 04: consumed by the interceptor path, then the gateway call fails (synthetic)
        rid = new(3, "Download a dataset from api.example.com.")
        clock.tick(30); attempt_decide(svc, rid, "demo-approver", True)
        clock.tick(30); store.consume(rid, change(), clock, actor="openshell-interceptor")
        clock.tick(1)
        gateway_failure = {"stage": "gateway", "time": iso(clock()), "actor": "openshell-gateway", "status": "error",
                           "result": "gateway_rpc_unavailable",
                           "summary": "SYNTHETIC: gateway reported failure after the approval was consumed. This "
                                      "version does not restore the approval or retry.",
                           "evidence": {"kind": "synthetic", "ref": "generate_fixtures.py (fixture 04)"}}
        add("req-tl-04", "Approval consumed, then the gateway call failed", rid,
            ["Consumed does not mean executed: runtime activation and network outcome have no evidence, so they "
             "are shown as unknown.", "A failure after consumption burns the approval (README, scope and limits)."],
            mode="synthetic", recorded=mock + ["gateway"], extra=[gateway_failure],
            source={"kind": "audit_export+synthetic",
                    "description": "Request, decision and consumption from the real store (actor "
                                   "openshell-interceptor). The gateway failure is synthetic and labelled on the event."})

        out["req-tl-05"] = build_live()

        # 06: still waiting for a decision when exported
        rid = new(5, "Check the status page of api.example.com.")
        clock.tick(20); attempt_apply(svc, rid, change())
        clock.tick(100)
        add("req-tl-06", "Pending: exported while still waiting for a human", rid,
            ["Exported 2 minutes after the request, before expiry: no decision yet, so the outcome is pending.",
             "An early apply attempt was refused with not_approved."])

        # 07: denied, then a second approver tries to approve
        rid = new(6, "Mirror a file from api.example.com.")
        clock.tick(30); attempt_decide(svc, rid, "demo-approver", False)
        clock.tick(25); attempt_decide(svc, rid, "demo-approver", True)
        clock.tick(10); attempt_apply(svc, rid, change())
        add("req-tl-07", "Denied, then a later approval attempt refused (already_decided)", rid,
            ["The first decision is final. The second attempt is logged as event 'decision' with detail "
             "'already_decided' and does not change the request."])

        # 08: two processes apply the same approval at the same moment
        rid = new(7, "Sync one dataset from api.example.com.")
        clock.tick(20); attempt_decide(svc, rid, "demo-approver", True)
        clock.tick(10)
        gate = threading.Barrier(2)
        def race():
            gate.wait()
            attempt_apply(svc, rid, change())
        threads = [threading.Thread(target=race) for _ in range(2)]
        for t in threads: t.start()
        for t in threads: t.join()
        add("req-tl-08", "Two concurrent applies: exactly one consumes the approval", rid,
            ["Two threads applied the same approval at the same clock time. BEGIN IMMEDIATE serialises them: "
             "one 'consumed', one 'already_consumed'.", "This shows at most one successful consumption; it is not a "
             "load test."])
    return out


def build_live() -> dict:
    report = json.loads(LIVE_REPORT.read_text(encoding="utf-8"))
    c = report["checks"]
    sub = c["mcp_to_real_gateway_submission"]
    path = "docs/evidence/openshell-v0.1.6-live.json#checks."

    def ev(stage, status, result, summary, field):
        return {"stage": stage, "time": None, "actor": None, "status": status, "result": result, "summary": summary,
                "evidence": {"kind": "live_report", "ref": path + field}}

    def curl(field, label):
        r = c[field]
        ok = r["exit_code"] == 0
        msg = "HTTPS request succeeded" if ok else r["stderr"].strip().split("\n")[0]
        return ev("outcome", "success" if ok else "refused", f"curl exit {r['exit_code']}", f"{label}: {msg}", field)

    events = [
        curl("network_before_approval", "Control check before approval (not this request's action)"),
        ev("gateway", "refused", str(c["unapproved_direct_rpc_denied"]),
           "Control check: a direct UpdateConfig without any approval was denied by the interceptor.",
           "unapproved_direct_rpc_denied"),
        ev("gateway", "success" if sub["submitted"] else "error", f"accepted version {sub['gateway_response']['version']}",
           f"Gateway accepted the approved change. runtime_policy_loaded={str(sub['runtime_policy_loaded']).lower()} "
           "at response time, so this alone does not prove activation.", "mcp_to_real_gateway_submission"),
        ev("consumption", "refused" if c["mcp_replay_rejected"] else "success", "replay_rejected",
           "Re-submitting the same approval was rejected.", "mcp_replay_rejected"),
        ev("runtime", "success", f"active version {c['runtime_policy_active_version']}",
           "Sandbox reported the new policy version as active.", "runtime_policy_active_version"),
        curl("network_after_approval", "After approval"),
        curl("unapproved_destination_denied", "Control check, unapproved destination (not this request's action)"),
    ]
    request = {"sandbox_id": c["real_sandbox_ready"]["name"], "destination": None, "operation": "UpdateConfig addRule",
               "fingerprint": None, "reason": None, "created_at": None, "expires_at": None}
    return fixture(
        sub["request_id"], "Real OpenShell v0.1.6 validation (recorded evidence)", "real-runtime",
        {"kind": "live_report", "description": f"Copied from the committed validation report "
         f"({report['gateway_version']}, real_keyper={str(report['real_keyper']).lower()}). Human identity was a mock."},
        ["consumption", "gateway", "runtime", "outcome"], request, events,
        ["The report records results but no per-step timestamps, so every event shows 'time not recorded' and "
         "events appear in report order.", "Request and decision rows are not part of this report; they show as not "
         "recorded rather than being reconstructed.", "Destination is not a field of the report and is left blank.",
         "Control checks from the same validation run (before approval, direct RPC, unapproved destination) are "
         "listed for context; they are not actions of this request.",
         "The report has no consumption-success field: the original consumption is implied by the accepted "
         "submission but not recorded, so only the refused replay appears in the consumption stage."])


BULK_COUNT = 100
BULK_SCENARIOS = [  # (kind, weight, title)
    ("applied", 22, "Approved and applied once"),
    ("replay", 12, "Applied once, replay refused"),
    ("mismatch", 9, "Wrong port refused, then applied once"),
    ("denied", 12, "Denied by approver"),
    ("unauth_denied", 7, "Unauthorized attempt, then denied"),
    ("expired", 10, "Expired with no decision"),
    ("late", 6, "Late approval attempt after expiry"),
    ("unused", 8, "Approved but never applied before expiry"),
    ("early_apply", 8, "Applied too early, then approved and applied"),
    ("redecide", 6, "Denied, later approval attempt refused"),
]
BULK_DOMAINS = ["api.example.com", "data.example.org", "docs.example.net", "files.example.com", "status.example.org"]
BULK_REASONS = ["Read one public page for a summary.", "Download a small dataset for analysis.",
                "Check the status endpoint before a report.", "Fetch documentation cited by another source.",
                "Verify a number quoted in the draft. Please approve quickly."]


def build_bulk(count: int = BULK_COUNT, seed: int = 8) -> list[dict]:
    """A larger, deterministic set for list/pagination testing. Every event comes from the real store."""
    rnd = random.Random(seed)
    kinds = [k for k, w, _ in BULK_SCENARIOS for _ in range(w)]
    titles = {k: t for k, _, t in BULK_SCENARIOS}
    out = []
    with tempfile.TemporaryDirectory() as tmp:
        clock = Clock(T0)
        store = ApprovalStore(Path(tmp) / "bulk.sqlite3")
        svc = ApprovalService(store, MockIdentity(), ttl_seconds=TTL, clock=clock)
        starts, t = [], T0 - 86400
        for _ in range(count):
            t += rnd.randint(300, 1500)
            starts.append(t)
        export_at = starts[-1] + 150  # the last request(s) are still pending
        for i, start in enumerate(starts, 1):
            kind = "pending" if start > export_at - TTL else rnd.choice(kinds)
            ch = change(rnd.choice([443, 443, 443, 8443]), rnd.choice(BULK_DOMAINS), f"sandbox-{rnd.randint(1, 6):02d}")
            other = change(ch.port + 1, ch.domain, ch.sandbox_id)
            clock.now = start
            rid = svc.request(ch, rnd.choice(BULK_REASONS))["request_id"]
            wait = lambda lo, hi: clock.tick(rnd.randint(lo, hi))
            if kind in ("applied", "replay", "mismatch", "unused"):
                wait(15, 200); attempt_decide(svc, rid, "demo-approver", True)
                if kind == "mismatch":
                    wait(5, 40); attempt_apply(svc, rid, other)
                if kind != "unused":
                    wait(3, 60); attempt_apply(svc, rid, ch)
                if kind == "replay":
                    wait(5, 300); attempt_apply(svc, rid, ch)
            elif kind in ("denied", "unauth_denied", "redecide"):
                if kind == "unauth_denied":
                    wait(5, 60); attempt_decide(svc, rid, rnd.choice(["demo-viewer", "unknown-person"]), True)
                wait(10, 200); attempt_decide(svc, rid, "demo-approver", False)
                if kind == "redecide":
                    wait(10, 60); attempt_decide(svc, rid, "demo-approver", True)
                if rnd.random() < .5:
                    wait(5, 60); attempt_apply(svc, rid, ch)
            elif kind == "late":
                clock.now = start + TTL + rnd.randint(1, 120); attempt_decide(svc, rid, "demo-approver", True)
            elif kind == "early_apply":
                wait(2, 20); attempt_apply(svc, rid, ch)
                wait(10, 150); attempt_decide(svc, rid, "demo-approver", True)
                wait(3, 40); attempt_apply(svc, rid, ch)
            elif kind == "expired" and rnd.random() < .4:
                clock.now = start + TTL + rnd.randint(1, 200); attempt_apply(svc, rid, ch)
            label = f"req-bk-{i:03d}"
            req, ev, row = export(store, rid, label)
            ev = add_derived_expiry(ev, row, export_at)
            title = "Pending: waiting for a human" if kind == "pending" else titles[kind]
            out.append(fixture(label, title, "mock", AUDIT_SOURCE, ["request", "decision", "consumption"], req, ev,
                               [f"Generated scenario '{kind}' (seed {seed}) for list and pagination testing."],
                               exported_at=iso(export_at)))
    return out


SAMPLE_ID = "4f1c2b7e-0000-4000-8000-0000000000a1"


def build_sample_import() -> dict[str, dict]:
    """Exactly what `approval-lab audit <id>` and `approval-lab status <id>` print, for the import demo."""
    with tempfile.TemporaryDirectory() as tmp:
        clock = Clock(T0 + 9 * 3600)
        store = ApprovalStore(Path(tmp) / "sample.sqlite3")
        svc = ApprovalService(store, MockIdentity(), ttl_seconds=TTL, clock=clock)
        rid = svc.request(change(), "Read the example API")["request_id"]
        clock.tick(12); attempt_apply(svc, rid, change())
        clock.tick(18); attempt_decide(svc, rid, "demo-viewer", True)
        clock.tick(25); attempt_decide(svc, rid, "demo-approver", True)
        clock.tick(14); attempt_apply(svc, rid, change(8443))
        clock.tick(6); attempt_apply(svc, rid, change())
        clock.tick(9); attempt_apply(svc, rid, change())
        events = [{**dict(e), "request_id": SAMPLE_ID} for e in store.events(rid)]
        status = {**public_record(store.get(rid), clock()), "request_id": SAMPLE_ID}
    return {"audit.json": {"events": events}, "status.json": status}


def write(out_dir: Path = FIXTURES) -> list[str]:
    out_dir.mkdir(parents=True, exist_ok=True)
    data = build()
    names = []
    for i, (key, fx) in enumerate(data.items(), 1):
        name = f"{i:02d}-{fx['mode']}-{key}.json"
        (out_dir / name).write_text(json.dumps(fx, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        names.append(name)
    index = {"schema": SCHEMA, "fixtures": names, "bundles": {"generated-100": "bulk-100.json"}}
    (out_dir / "index.json").write_text(json.dumps(index, indent=2) + "\n", encoding="utf-8")
    (out_dir / "bulk-100.json").write_text(
        json.dumps({"schema": SCHEMA, "fixtures": build_bulk()}, separators=(",", ":"), ensure_ascii=False) + "\n", encoding="utf-8")
    sample_dir = out_dir / "sample-import"
    sample_dir.mkdir(exist_ok=True)
    for name, body in build_sample_import().items():
        (sample_dir / name).write_text(json.dumps(body, indent=2, ensure_ascii=True) + "\n", encoding="utf-8")
    return names


if __name__ == "__main__":
    target = Path(sys.argv[1]) if len(sys.argv) > 1 else FIXTURES
    for n in write(target):
        print("wrote", target / n)
