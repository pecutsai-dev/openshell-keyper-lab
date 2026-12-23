"""Checks for the issue #8 timeline fixtures (prototype only; no src/ changes)."""
import importlib.util
import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PROTO = ROOT / "prototypes" / "event-timeline"
STAGES = {"request", "decision", "consumption", "gateway", "runtime", "outcome"}
STATUSES = {"success", "refused", "error", "expired", "info"}


def _generator():
    spec = importlib.util.spec_from_file_location("timeline_generator", PROTO / "generate_fixtures.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _committed():
    index = json.loads((PROTO / "fixtures" / "index.json").read_text(encoding="utf-8"))
    return {name: json.loads((PROTO / "fixtures" / name).read_text(encoding="utf-8")) for name in index["fixtures"]}


def test_committed_fixtures_match_generator(tmp_path):
    names = _generator().write(tmp_path)
    committed = _committed()
    assert sorted(names) == sorted(committed)
    for name in names:
        assert json.loads((tmp_path / name).read_text(encoding="utf-8")) == committed[name], name
    for name in ("audit.json", "status.json"):
        fresh = json.loads((tmp_path / "sample-import" / name).read_text(encoding="utf-8"))
        assert fresh == json.loads((PROTO / "fixtures" / "sample-import" / name).read_text(encoding="utf-8")), name


def test_fixture_schema_and_timezones():
    for name, fx in _committed().items():
        assert fx["schema"] == "approval-timeline/v1", name
        assert fx["mode"] in {"mock", "synthetic", "real-runtime"}, name
        assert set(fx["recorded_stages"]) <= STAGES, name
        for e in fx["events"]:
            assert e["stage"] in STAGES and e["status"] in STATUSES, (name, e)
            assert e["time"] is None or re.search(r"(Z|[+-]\d\d:\d\d)$", e["time"]), (name, e["time"])
            assert e["evidence"]["kind"] in {"audit_event", "derived", "synthetic", "live_report"}, (name, e)


def test_required_scenarios_are_present():
    results = {(e["stage"], e["result"]) for fx in _committed().values() for e in fx["events"]}
    assert ("decision", "denied") in results  # rejection
    assert ("decision", "expired") in results  # expiry
    assert ("consumption", "already_consumed") in results  # replay
    failure = [fx for fx in _committed().values()
               if any(e["stage"] == "consumption" and e["status"] == "success" for e in fx["events"])
               and any(e["stage"] == "gateway" and e["status"] == "error" for e in fx["events"])]
    assert failure, "need a failure after approval consumption"


def test_execution_success_never_comes_from_approval_evidence():
    for name, fx in _committed().items():
        for e in fx["events"]:
            if e["stage"] in {"gateway", "runtime", "outcome"}:
                assert e["evidence"]["kind"] in {"synthetic", "live_report"}, (name, e)
            if fx["mode"] == "mock":
                assert e["stage"] in {"request", "decision", "consumption"}, (name, e)


def test_late_decision_attempt_is_not_shown_as_approval():
    fx = next(f for f in _committed().values() if f["request_id"] == "req-tl-03")
    late = [e for e in fx["events"] if e["evidence"].get("raw", {}).get("event") == "decision"]
    assert late and all(e["status"] == "refused" and e["result"] == "expired" for e in late)
    assert any(e["evidence"]["kind"] == "derived" and e["status"] == "expired" for e in fx["events"])


def test_fixtures_contain_no_credentials_or_personal_data():
    text = "\n".join(p.read_text(encoding="utf-8") for p in (PROTO / "fixtures").rglob("*.json"))
    for pattern in (r"[\w.+-]+@[\w-]+\.[\w.]+", r"BEGIN [A-Z ]*PRIVATE KEY", r"(?i)bearer\s+[a-z0-9]", r"(?i)password"):
        assert not re.search(pattern, text), pattern


def _by_id(request_id):
    return next(f for f in _committed().values() if f["request_id"] == request_id)


def test_pending_request_has_no_final_decision_and_no_derived_expiry():
    fx = _by_id("req-tl-06")
    assert fx["exported_at"] < fx["request"]["expires_at"]
    assert not [e for e in fx["events"] if e["stage"] == "decision"]
    assert [e["result"] for e in fx["events"] if e["stage"] == "consumption"] == ["not_approved"]


def test_second_decision_cannot_change_a_denial():
    results = [e["result"] for e in _by_id("req-tl-07")["events"] if e["stage"] == "decision"]
    assert results == ["denied", "already_decided"]


def test_concurrent_applies_consume_at_most_once():
    results = sorted(e["result"] for e in _by_id("req-tl-08")["events"] if e["stage"] == "consumption")
    assert results == ["already_consumed", "consumed"]


def test_sample_import_matches_cli_output_shape():
    audit = json.loads((PROTO / "fixtures" / "sample-import" / "audit.json").read_text(encoding="utf-8"))
    status = json.loads((PROTO / "fixtures" / "sample-import" / "status.json").read_text(encoding="utf-8"))
    keys = {"event_id", "request_id", "event", "actor", "timestamp", "detail"}
    assert audit["events"] and all(set(e) == keys for e in audit["events"])
    assert {"request_id", "status", "change", "fingerprint", "reason", "expires_at"} <= set(status)
    assert {e["request_id"] for e in audit["events"]} == {status["request_id"]}


def test_generated_bundle_has_100_unique_requests_from_the_real_store():
    bundle = json.loads((PROTO / "fixtures" / "bulk-100.json").read_text(encoding="utf-8"))
    fixtures = bundle["fixtures"]
    assert len(fixtures) == 100 and len({f["request_id"] for f in fixtures}) == 100
    for fx in fixtures:
        assert fx["mode"] == "mock" and fx["schema"] == "approval-timeline/v1"
        assert all(e["evidence"]["kind"] in {"audit_event", "derived"} for e in fx["events"])
        assert sum(e["result"] == "consumed" for e in fx["events"]) <= 1, fx["request_id"]
    fresh = _generator().build_bulk()
    assert fresh == fixtures


def _js_import_snippet():
    js = (PROTO / "app.js").read_text(encoding="utf-8")
    pieces = []
    for prefix in ("const STAGES=", "const STAGE_NAME=", "const STATUS=", "const MOCK_STAGES=", "const ts="):
        start = js.index(prefix)
        pieces.append(js[start:js.index("\n", start)])
    for begin, end in (("function validate(", "\n// ---- interpretation"),
                       ("const iso=", "function parseJSON("),
                       ("function importAudit(", "function msg(")):
        start = js.index(begin)
        pieces.append(js[start:js.index(end, start)])
    return "\n".join(pieces)


def test_browser_import_matches_python_normalisation(tmp_path):
    import shutil
    import subprocess

    node = shutil.which("node")
    if not node:
        import pytest
        pytest.skip("Node.js not available")
    sample = PROTO / "fixtures" / "sample-import"
    script = tmp_path / "parity.js"
    script.write_text(_js_import_snippet() + """
const fs = require("fs");
const audit = JSON.parse(fs.readFileSync(process.argv[2], "utf8"));
const status = JSON.parse(fs.readFileSync(process.argv[3], "utf8"));
process.stdout.write(JSON.stringify(importAudit(audit, [status])));
""", encoding="utf-8")
    out = subprocess.run([node, str(script), str(sample / "audit.json"), str(sample / "status.json")],
                         capture_output=True, text=True, check=True, timeout=60)
    js = json.loads(out.stdout)
    assert len(js) == 1
    gen = _generator()
    audit = json.loads((sample / "audit.json").read_text(encoding="utf-8"))
    py_events = [gen.normalize(row, row["request_id"]) for row in sorted(audit["events"], key=lambda r: r["event_id"])]
    pick = lambda e: (e["stage"], e["status"], e["result"], e["time"], e["actor"])
    assert [pick(e) for e in js[0]["events"]] == [pick(e) for e in py_events]
    assert js[0]["request"]["destination"] == "api.example.com:443"


def _run_node(tmp_path, body, *args):
    import shutil
    import subprocess

    node = shutil.which("node")
    if not node:
        import pytest
        pytest.skip("Node.js not available")
    js = (PROTO / "app.js").read_text(encoding="utf-8")
    start = js.index("// ---- interpretation")
    logic = js[start:js.index("\n// ---- formatting", start)]
    script = tmp_path / "run.js"
    script.write_text(_js_import_snippet() + "\n" + logic + "\nconst fs=require('fs');\n" + body, encoding="utf-8")
    out = subprocess.run([node, str(script), *map(str, args)], capture_output=True, text=True, check=True, timeout=60)
    return json.loads(out.stdout)


def test_browser_import_derives_expiry_like_python(tmp_path):
    rid = "00000000-0000-4000-8000-0000000000e1"
    t0 = 1796263200.4567  # fractional seconds, like time.time()
    audit = {"events": [
        {"event_id": 1, "request_id": rid, "event": "requested", "actor": "mcp-requester", "timestamp": t0, "detail": "f" * 64},
        {"event_id": 2, "request_id": rid, "event": "decision_rejected", "actor": "unverified-or-unauthorized",
         "timestamp": t0 + 20.9996, "detail": "approver_not_authorized"},
        {"event_id": 3, "request_id": rid, "event": "consume", "actor": "mock-policy-adapter",
         "timestamp": t0 + 400.2, "detail": "expired"},
    ]}
    status = {"request_id": rid, "status": "expired", "change": {"sandbox_id": "sandbox-demo", "domain": "api.example.com",
              "port": 443, "operation": "network.allow", "protocol": "tcp"}, "fingerprint": "f" * 64, "reason": "x",
              "expires_at": t0 + 300, "approver_id": None, "consumed": False, "consumed_at": None}
    (tmp_path / "a.json").write_text(json.dumps(audit), encoding="utf-8")
    (tmp_path / "s.json").write_text(json.dumps(status), encoding="utf-8")
    js = _run_node(tmp_path, """
const a=JSON.parse(fs.readFileSync(process.argv[2],'utf8')),s=JSON.parse(fs.readFileSync(process.argv[3],'utf8'));
const m=importAudit(a,[s])[0];process.stdout.write(JSON.stringify({events:m.events,outcome:outcomeOf(m)}));
""", tmp_path / "a.json", tmp_path / "s.json")
    gen = _generator()
    py = [gen.normalize(r, rid) for r in audit["events"]]
    py = gen.add_derived_expiry(py, {"expires_at": status["expires_at"]}, exported=t0 + 10_000)
    pick = lambda e: (e["stage"], e["status"], e["result"], e["time"], e["actor"], e["evidence"]["kind"])
    assert [pick(e) for e in js["events"]] == [pick(e) for e in py]
    non_derived = lambda evs: [e["summary"] for e in evs if e["evidence"]["kind"] != "derived"]
    assert non_derived(js["events"]) == non_derived(py)
    assert js["outcome"] == "blocked"


def test_browser_import_expiry_uses_evidence_not_clock(tmp_path):
    """Expiry is derived only from the status verdict or a later audit row, never from the browser clock."""
    rid = "00000000-0000-4000-8000-0000000000e2"
    t0 = 1000.0  # long past: a clock-based rule would always call this expired
    audit = {"events": [{"event_id": 1, "request_id": rid, "event": "requested", "actor": "mcp-requester",
                         "timestamp": t0, "detail": "f" * 64}]}
    late = dict(audit["events"][0], event_id=2, event="consume", actor="mock-policy-adapter",
                timestamp=t0 + 301, detail="expired")
    base = {"request_id": rid, "change": {"sandbox_id": "s", "domain": "api.example.com", "port": 443,
            "operation": "network.allow", "protocol": "tcp"}, "fingerprint": "f" * 64, "reason": "x",
            "expires_at": t0 + 300, "approver_id": None, "consumed": False, "consumed_at": None}
    cases = {
        "pending": (audit, dict(base, status="pending")),
        "status_expired": (audit, dict(base, status="expired")),
        "late_row": ({"events": audit["events"] + [late]}, dict(base, status="pending")),
    }
    for name, (a, st) in cases.items():
        (tmp_path / f"{name}-a.json").write_text(json.dumps(a), encoding="utf-8")
        (tmp_path / f"{name}-s.json").write_text(json.dumps(st), encoding="utf-8")
    got = _run_node(tmp_path, """
const out={};for(const n of ["pending","status_expired","late_row"]){
  const a=JSON.parse(fs.readFileSync(process.argv[2]+"/"+n+"-a.json",'utf8')),s=JSON.parse(fs.readFileSync(process.argv[2]+"/"+n+"-s.json",'utf8'));
  const m=importAudit(a,[s])[0];out[n]={derived:m.events.some(e=>e.evidence.kind==="derived"),outcome:outcomeOf(m)}}
process.stdout.write(JSON.stringify(out));
""", tmp_path)
    assert got["pending"] == {"derived": False, "outcome": "pending"}
    assert got["status_expired"]["derived"] is True and got["status_expired"]["outcome"] != "pending"
    assert got["late_row"]["derived"] is True and got["late_row"]["outcome"] == "blocked"


def test_browser_outcome_rules_on_examples(tmp_path):
    expected = {"req-tl-01": "unknown", "req-tl-02": "blocked", "req-tl-03": "blocked", "req-tl-04": "unknown",
                "req-tl-06": "pending", "req-tl-07": "blocked", "req-tl-08": "unknown"}
    files = [str(PROTO / "fixtures" / n) for n in json.loads((PROTO / "fixtures" / "index.json").read_text())["fixtures"]]
    got = _run_node(tmp_path, """
const out={};for(const p of process.argv.slice(2)){const f=JSON.parse(fs.readFileSync(p,'utf8'));out[f.request_id]=outcomeOf(f)}
process.stdout.write(JSON.stringify(out));
""", *files)
    assert {k: v for k, v in got.items() if k in expected} == expected
    executed = [k for k, v in got.items() if v == "executed"]
    assert len(executed) == 1 and executed[0] not in expected  # only the recorded v0.1.6 run
