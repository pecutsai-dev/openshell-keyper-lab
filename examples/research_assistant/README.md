# Research assistant that asks before reading a new source (task #7)

**Mode: mock.** Synthetic JSON fixtures, a local SQLite approval store and mock identities (`demo-approver`, `demo-viewer`). There is no OpenShell runtime, no Keyper, no LLM, and **no enforced network isolation**.

## What it shows

The assistant answers one fixed question: *is synthetic Project Lantern v2.4 ready for release, and what are its benchmark metrics?*

1. It reads source A, which it is allowed to read from the start. Source A says the answer depends on a benchmark report at source B.
2. Source B is one exact destination (`benchmarks.lantern.example:443/reports/v2-4-metrics.json`). The assistant asks for it through the agent MCP server, which only offers `request_network_access` and `get_approval_status`, and then waits.
3. A person approves or denies the request with the upstream operator CLI (`python -m approval_lab.cli`). This runs as a separate process with its own identity.
4. Source B is only read through `gateway.py`, a separate process. The gateway checks the exact destination, consumes the approval once, and only then reads the fixture.
5. The report lists the sources that were actually read. A denied or expired source is listed as not read, and the answer says what is still unverified.

## Files

| File | Role |
|---|---|
| `assistant.py` | The deterministic agent loop. It holds only an MCP client and a gateway client, and never imports the approval service, store, identities or operator code. |
| `gateway.py` | The trusted fetch gate, run as a subprocess. It checks the destination against `SOURCE_REGISTRY`, consumes the approval with `apply_mock_policy_update`, then reads the fixture. |
| `fetch_adapter.py` | Source registry and the local fixture reader. Its call log separates attempted reads from successful ones. |
| `run_demo.py` | Runs the `approve`, `deny` and `expire` scenarios, checks every expected result explicitly, and exits non-zero if any check fails. |
| `fixtures/` | Synthetic sources A, B and C. |
| `logs/` | Recorded output of the three demos and the test run. |

## Run it

From the repository root (Python 3.11+, `uv`):

```bash
uv sync --locked
uv run --locked python examples/research_assistant/run_demo.py --decision approve
uv run --locked python examples/research_assistant/run_demo.py --decision deny
uv run --locked python examples/research_assistant/run_demo.py --decision expire
uv run --locked pytest -q tests/test_research_assistant.py
```

`approve` (shortened):

```text
1. Agent MCP tools: request_network_access, get_approval_status
2. Read pre-allowed source-a (...); created pending request for source-b (status=pending)
3. Pre-approval fetch for source-b: allowed=False reason=not_approved (calls=0, attempted=0)
4. Upstream operator CLI (approve): status=approved approver=demo-approver
5. Unapproved source-c with B's approval: allowed=False reason=change_mismatch (calls=0, attempted=0)
6. Wrong path on B's host: allowed=False reason=destination_mismatch
7. Assistant completed research: approval_status=approved sources_consulted=['source-a', 'source-b']
8. Replay source-b with consumed request_id: allowed=False reason=already_consumed (calls=1, attempted=1)
PASS (MOCK, scenario=approve)
```

`deny` (shortened):

```text
4. Upstream operator CLI (deny): status=denied approver=demo-approver
5. Assistant completed research: approval_status=denied sources_consulted=['source-a']
Sources NOT consulted: source-b [status=denied, gate_reason=not_approved]
PASS (MOCK, scenario=deny)
```

The `expire` scenario advances an injected clock to the exact expiry time instead of sleeping. To do that, it runs the MCP server and gate in the same Python process. That mode exists for deterministic testing; it is **not** a trust boundary.

## Acceptance criteria → tests

All in `tests/test_research_assistant.py`.

| Issue #7 criterion | Tests |
|---|---|
| A pending request for one exact destination, then approval or refusal | `test_end_to_end_stdio_mcp_gateway_and_operator_cli`, `test_denied_source_stays_blocked_and_is_reported` |
| No fetch before a matching approval; refused or expired stays blocked | `test_no_fetch_before_approval`, `test_denied_source_stays_blocked_and_is_reported`, `test_expired_request_stays_blocked`, `test_wrong_path_rejected_without_consuming_approval` |
| Approved source succeeds; unapproved source stays blocked | `test_approved_source_read_once_unapproved_blocked_replay_rejected` |
| Output names the sources actually read; denied source is not presented as read | `test_denied_source_stays_blocked_and_is_reported`, `test_fetch_failure_after_consume_fails_closed` |
| Replay protection; the agent cannot reach the approval interface | `test_approved_source_read_once_unapproved_blocked_replay_rejected`, `test_agent_cannot_reach_approval_interface`, `test_operator_without_approver_role_cannot_approve` |

Other checks: `test_fails_closed_when_approval_service_unavailable`, `test_operator_cli_requires_identity_and_reports_errors`, `test_demo_checks_hold_under_python_O`, `test_demo_scenarios_run`.

`test_agent_cannot_reach_approval_interface` walks the assistant's object graph in the default (subprocess) setup. It fails if any approval service, store, identity or operator object, or a bound method of one, is reachable. It also checks the source of `assistant.py` for forbidden imports.

## Network policy vs. permission for a business action

These are two different checks, and passing one doesn't imply the other.

- **Sandbox network policy** (OpenShell, and `NetworkChange` in this repo) decides whether the sandbox may open a connection to a host and port. In this repo the core approval binds `(sandbox_id, domain, port)` and nothing finer.
- **Application-level permission** decides whether this particular action is allowed, such as reading this one report. Here, `gateway.py` checks the source ID and exact path before it uses the approval.

If only the network rule existed, an approval for `benchmarks.lantern.example:443` would allow any path on that host. If only the application check existed, a compromised agent could still open other connections. A real deployment needs both. This example only simulates the first one.

**Path binding is the gateway's job, by design.** The core approval record deliberately stays at `(sandbox_id, domain, port)`. That contract is the shared boundary with the OpenShell and Keyper integration work, so the example does not extend it. Instead, the gateway checks the exact path before it consumes the approval, and a wrong path returns `destination_mismatch` with the approval left unused. Adding the path or action to the core record would be a separate proposal, to be raised once the integration has settled.

## Limitations

- Mock only: no HTTP requests, no sandbox, no OS or network isolation. The separate processes show the intended trust roles, but they share one machine and one SQLite file. A real setup must keep the agent away from the approval database.
- Path binding is enforced by this example's gateway, not by the core approval record (see above).
- If the fixture read fails after the approval was consumed, the approval stays used. The report says the source was not read. This is deliberate: a single-use approval is never handed back.
- `demo-approver` and `demo-viewer` are local test selectors, not authentication.
- The agent loop is fixed code; source A's `required_follow_up` field triggers the request for B.

## Next steps

- Run the same flow against a disposable OpenShell sandbox and a controlled test destination (the optional extension in #7), pinning versions.
- A separate proposal to carry the path or action in the core approval record, once the OpenShell and Keyper integration has settled.
