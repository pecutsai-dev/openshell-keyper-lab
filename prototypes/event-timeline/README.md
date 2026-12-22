# Approval and execution event timeline (issue #8)

A read-only timeline that answers three questions for one request: what did the
agent ask for, who decided, and what actually happened afterwards. Approval
evidence and execution evidence are kept in separate stages.

**Result type: mock / synthetic / recorded evidence, labelled per request.**
This is not a protocol test or a new OpenShell runtime test. No core module
(`src/`) is changed, and no live database is read or written.

## Verified with

Base commit `153a665`, Windows 11 (10.0.26200), Python 3.12.10, uv 0.13.5,
Microsoft Edge. `uv run --locked --extra openshell pytest -q`: 88 passed
(73 existing + 15 in `tests/test_event_timeline_fixtures.py`; four of those run
the page's JavaScript with Node.js and are skipped if Node is not installed).

## Run it

Browsers block `fetch()` from `file://` pages, so serve the folder:

```bash
cd prototypes/event-timeline
python -m http.server 8000
```

Then open <http://localhost:8000>. If the page is opened directly from disk it
shows an error explaining this, instead of an empty screen.

To regenerate the fixtures from the real approval code (repository root):

```bash
uv run --locked python prototypes/event-timeline/generate_fixtures.py
uv run --locked pytest -q tests/test_event_timeline_fixtures.py
```

## Files

| File | Contents |
| --- | --- |
| `index.html` | Page structure, plus a three-line script that sets light or dark mode before the page is drawn |
| `style.css` | Custom styles on top of Bootstrap |
| `app.js` | All page logic: loading and checking fixtures, stage interpretation, import, charts |
| `generate_fixtures.py` | Builds the fixtures by running the real approval code |
| `fixtures/` | Example requests, the 100-request dataset and a sample import |

No build step and no new dependencies.

## What the page shows

The page is built to stay readable with many requests:

- **Overview:** outcome counts (select one to filter) and, per stage, how many
  requests have success, only refusals/errors, or no evidence.
- **Request table:** one row per request with six stage dots, outcome, event
  count, created time and mode. Sort by column; filter by outcome, mode or a
  search over ID, title, destination and result codes; 10/25/50/100 rows per page.
- **Chart view** (`?view=chart`): every matching request at once. A histogram of
  requests per hour stacked by outcome (select a bar to filter to that hour), with
  a Day / Week / All scale and arrows to move one calendar day or week at a time in
  the selected time zone, and
  a swimlane chart where each row is aligned to its own creation time, so decision
  latency, consumption, replays and late attempts after expiry line up across
  requests.
- **Created-time range:** from/to fields typed as `YYYY-MM-DD HH:MM` (24-hour, the
  same in every browser language; a calendar button picks the date only, and the time is typed, 24-hour),
  interpreted in the selected time zone,
  plus quick ranges relative to the latest request in the dataset.
- **Request detail** (`#req=<id>`, linkable): stage summary, a true-scale time
  axis with the approval window and expiry, derived metrics (time to decision,
  time to consumption, refused attempts), and the ordered events. Previous/next
  move through the current filtered list.
- **Event detail sheet:** relative times (after request, before/after expiry,
  after previous event), a plain-language meaning of the result code, and the raw
  audit row.
- **Datasets:** *Examples* (8 hand-picked cases) or *Generated* (100 requests,
  `fixtures/bulk-100.json`, also produced by the real store with a seeded random
  scenario mix). Open `?dataset=generated-100` to start with it.
- **Import** (collapsed by default; open it from the nav or `#import`): paste or drop the JSON printed by `approval-lab audit <id>` (and
  optionally `approval-lab status <id>`). It is interpreted in the browser with
  the same rules as the generator and is never uploaded or saved. An expiry is
  derived only from evidence in the pasted JSON (status reported `expired`, or an
  audit row at or after `expires_at`), never from the browser's clock.

Details of each element:

- **Six stages per request:** request, human decision, approval consumption,
  gateway response, runtime activation, action outcome. Each stage shows a summary
  state; the ordered event list below shows every event with its evidence source.
- **Correlation by request ID.** Each fixture holds exactly one request; the
  filter matches request ID or title.
- **Timestamps with time zone.** Fixtures store ISO 8601 with an explicit offset
  (`Z`). The page renders in UTC, browser local, Asia/Taipei or
  America/Los_Angeles, always printing the offset.
- **Outcome filter:** executed (per evidence), blocked, pending, unknown.
- **Empty and error states:** no matches, fixtures not loadable, or a fixture that
  fails schema validation (reported per file; other fixtures still render).
- **Agent reason** in a separate dashed box labelled as untrusted text.

## Examples included

| File | Mode | Shows |
| --- | --- | --- |
| `01-mock-req-tl-01` | mock | approval, wrong port refused without burning the approval, applied once, **replay** refused |
| `02-mock-req-tl-02` | mock | unauthorized and unverified decision attempts, then a **denial** |
| `03-mock-req-tl-03` | mock | **expiry** with no decision; late approval and late apply refused |
| `04-synthetic-req-tl-04` | synthetic | approval consumed, then a **gateway failure after consumption** |
| `05-real-runtime-req-tl-05` | real-runtime | the committed OpenShell v0.1.6 validation report rendered as a timeline |
| `06-mock-req-tl-06` | mock | **pending**: exported before expiry with no decision; an early apply refused |
| `07-mock-req-tl-07` | mock | denied, then a later approval attempt refused (`already_decided`) |
| `08-mock-req-tl-08` | mock | two concurrent applies: exactly one `consumed`, one `already_consumed` |

Fixtures 01 to 04 are produced by running `ApprovalService` / `ApprovalStore`
with a fixed fake clock and exporting the audit rows (request IDs renamed for
readability). Only the gateway failure in 04 is synthetic, and that event says so.
Fixture 05 copies fields from `docs/evidence/openshell-v0.1.6-live.json`.

## Design choices

- **Outcome comes only from outcome evidence.** A request is "executed" only if an
  action-outcome event succeeded. Approved, consumed or gateway-accepted never
  upgrades the outcome on its own.
- **Three kinds of missing.** A stage with no events is shown as one of:
  *not applied* (no approval was consumed, so later stages could not apply it),
  *not recorded by this source* (for example, the mock store has no gateway), or
  *unknown: no evidence*. All three use a dashed outline and never a success colour.
- **Interpretation is done in the generator, not hidden in the page.** Each event
  keeps its raw audit row (`event`, `actor`, `detail`) behind a "Raw audit row"
  toggle, so a reviewer can check the normalised wording against the source.
- **Tradeoff:** the stage summary is quick to scan but compresses several events
  into one cell (for example, three decision attempts). The ordered list below it
  is always visible, and the summary shows an event count when more than one event
  falls in a stage.

## Evidence gaps found

These are properties of the current implementation, reported rather than worked
around by inventing events:

1. **Expiry has no audit event.** A request that simply times out writes nothing.
   The timeline derives an `expired` event from `approvals.expires_at` and marks it
   `derived`.
2. **Some refused decision attempts reuse the event name `decision`.** Attempts on
   an expired, already-decided or unknown request are stored as `event=decision`
   with that result in `detail` (for example a late approval:
   `actor=demo-approver`, `detail=expired`), see
   `src/approval_lab/approval_store.py:89-100`. Identity rejections use a separate
   event, `decision_rejected` (`approval_store.py:103-105`). A consumer that reads
   only the event name would show an approval that never happened, so the
   generator keys on `detail`.
3. **The mock audit store records only request, decision and consumption.**
   Gateway response, runtime activation and network outcome do not exist there.
4. **Gateway accepted is not runtime active.** In the v0.1.6 report the gateway
   response has `runtime_policy_loaded=false`; activation is a separate check
   (`runtime_policy_active_version=2`).
5. **The live report has no per-step timestamps**, no request or decision
   rows, and no consumption-success field (only `mcp_replay_rejected`). The
   original consumption is implied by the accepted submission but not recorded,
   so the consumption stage shows only the refused replay. Fixture 05 shows "time not recorded", keeps report order, and leaves
   those stages as not recorded.
6. **Audit timestamps are epoch seconds without a zone.** They are UTC by
   construction (`time.time()`); the generator writes them as ISO 8601 with `Z`.

7. **Approval window is not access duration.** The window (300 s by default;
   `ApprovalService` accepts 1 to 3600 s, `approval_service.py:10-12`; the
   OpenShell policy path fixes 300 s, `openshell_policy.py:85`) only
   limits when an approval can be decided and consumed. Once consumed, the
   `addRule` stays in the sandbox policy; nothing in `src/` removes or expires
   it, and no event records how long access lasted. The timeline therefore
   cannot show an access end time.

A possible follow-up, only with maintainer agreement: a distinct audit event for
refused decision attempts (gap 2) and an explicit expiry record (gap 1). Neither is
part of this prototype.

## What's mocked

All identities are mock (`demo-approver`, `demo-viewer`, `unknown-person`). The
recorded OpenShell run also used a local mock Keyper (`real_keyper=false`). No
credentials or personal data appear in the fixtures.

The audit store is a lab record (a local SQLite file written by the approval
service), not tamper-proof evidence: anyone with access to the file could change
it, and the timeline does not verify integrity. The page says the same in its
header note.

## Styling

Bootstrap 5.3.3 is loaded from jsDelivr with a Subresource Integrity hash, plus a
small custom layer (system font, grouped cards, segmented controls, light and
dark colour modes that follow the OS). The page logic does not depend on Bootstrap
JavaScript; without network access it still loads the fixtures, only less styled.

## Accessibility

Native inputs, selects and buttons with visible labels and focus outlines;
everything clickable also reacts to hover and keyboard focus (hint text, chevrons,
highlighted rows, a tooltip on histogram bars), while static elements such as
legends and stage summaries are styled so they do not look like buttons; hover
motion is turned off under `prefers-reduced-motion`;
status is conveyed by text as well as colour; the result count is announced with
`aria-live`; layout reflows to two stage columns on narrow screens.

## Known limitations

- The browser import (`importAudit` in `app.js`) re-implements the
  generator's normalisation rules in JavaScript. `tests/test_event_timeline_fixtures.py`
  runs it with Node.js against the sample export when Node is available, and is
  skipped otherwise.
- `fixtures/bulk-100.json` (generated, compact JSON) exists only to exercise the
  table, pagination and chart with many requests; it can be regenerated at any time.
- The swimlane chart scrolls inside a box of at most 70% of the window height;
  the request-ID column and time axis stay in place while it scrolls.
- An imported request whose status was printed before expiry, with no later audit
  row, stays *pending* even if it has since expired: the pasted JSON has no
  evidence of the expiry. Run `approval-lab status <id>` again to refresh it.
- The calendar popup is the browser's native date picker, so its month and weekday
  labels follow the browser language. It picks the date only: the browser's time picker
  can show AM/PM, so the time is typed in the field. The fields and every time on the
  page are always English, 24-hour.
- Bootstrap CSS is loaded from a CDN with an integrity hash; offline, the page still
  works with browser default styling.
