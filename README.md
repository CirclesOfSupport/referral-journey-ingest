# referral-journey-ingest

Cloud Run service that populates the **`Flow`** tab in the External Referral Log
workbook — the subscriber journey through the outreach flow
**`Request Call for Support (Yellow)`** (the "yellow", non-crisis referral offer) —
**self-heals** missing `Referrals` rows, and fills the **`outreach occured?`** column on
the `Referrals` tab from the separate **YES follow-up flow**.

It reads the TextIt **runs API** for four flows (the outreach flow, the two partner flows,
and the YES follow-up flow) and writes to Google Sheets via `sheet-service`. It does NOT
write from inside any TextIt flow — reading runs means a late reply that TextIt still
associates with the run is captured on the next pull, which in-flow sheet writes would
miss.

The outreach flow now carries its own nudges internally, and the YES follow-up answer is
tracked here — so this service is the single logger for the whole referral funnel. Two
former hand-run one-off back-fills (a disposable nudge-flow back-fill and a YES-flow
outreach back-fill) are retired: the nudges are read natively from the outreach flow's
runs, and the YES answer is an ongoing source below.

## What it writes

**`Flow` tab** — one row per veteran who reached the referral offer, keyed on `uuid`:

| Column | Source |
|---|---|
| `uuid` | outreach flow run `contact.uuid` |
| `entry_timestamp` | outreach flow run `created_on` |
| `provider` | outreach flow run `values.provider.value` (`ACMF` / `Vets4Warriors`) |
| `response` | outreach flow run yes/no, coalesced across `values.result_1.category` (in-window / first-nudge wait) and `values.result.category` (post-second-nudge terminal wait); `Yes`/`No`/`Other`; **blank = no response** |
| `referral_timestamp` | latest partner run `values.acmf_submission.time` / `values.v4w_submission.time` |
| `referral_fired` | `yes` if the partner submission `category=Success`; `no` if response was Yes but no successful partner submission; blank otherwise |
| `last_modified` | outreach flow run `modified_on` — **this column is the watermark source** |
| `nudge` | consolidated outreach flow `values.nudgecount.value`, written **only** when it is `1` or `2`; any other value (0/blank/old-flow runs without the result) leaves the cell untouched, preserving manually-entered values |

**Scope:** only outreach flow runs where `provider` is set. `provider` is saved on the
AZ/Other state branches, reachable only down the Veteran path of the usertype split, so
provider-present == a veteran who reached the offer. `runs.json` does NOT expose
`contact.fields`, so `usertype` can't be read directly — provider-presence is the proxy.
The only miss is veterans who exited between the usertype split and the offer (never
actually offered a referral).

**`Referrals` tab (self-heal only):** if a partner run shows the referral fired
(`acmf_submission`/`v4w_submission` `category=Success`) but its `sheet_log` result did
NOT succeed, the in-flow sheet-log write failed at runtime. If no `Referrals` row exists
for that uuid, this service writes the missing row (`uuid`, submission `time`,
`provider`, `source="self-heal (referral-journey-ingest)"`). The partner run reveals the
failure directly via its own `sheet_log` result — no sheet-diffing required.

**`Referrals` tab (`outreach occured?` column):** the YES follow-up flow asks referred
subscribers "did they reach out to you?" a few days later. This service reads that flow's
runs and writes the `Yes`/`No` answer into the `outreach occured?` column (exact header
text, lowercase, "occured", trailing "?"), update-in-place keyed on `uuid`, one column
only. The answer is coalesced across `values.result_2.category` (initial wait) and
`values.result_3.category` (post-second-nudge terminal wait) — a subscriber who replies
only after the second nudge has the earlier key blank. `result_1` on the YES flow is a
different question (a re-offer) and is deliberately NOT read. A `uuid` with no `Referrals`
row is counted as `outreach_404` and skipped, never appended — a responder should already
have a row from the partner referral.

## Testimonial log (separate program, separate workbook)

This service also carries a **self-contained testimonial-log module**: a distinct program
(video testimonials collected via Senja) that reuses the same runs-API-not-in-flow-writes
plumbing but is otherwise independent — its own flow, its own workbook, its own read and
write. It is written as a lift-out module and is expected to graduate to its own
`testimonial-log` service as the testimonial ask scales; nothing in the referral funnel
depends on it, and it is a no-op unless configured.

It reads the **Video Testimonial Request** flow's runs and upserts a 4-column tab in its
own workbook, keyed on `uuid`:

| Column | Source |
|---|---|
| `uuid` | run `contact.uuid` (every run == a testimonial ask was sent) |
| `timestamp` | run `created_on` (when the ask went out) |
| `Response` | `values.result.category` — `Yes`/`No`/`Other`; **blank = never answered** |
| `Response timestamp` | `values.result.time` — when that answer was set (the reply moment); blank if unanswered |

The flow has a single wait node (result name `Result`, runs key `result`). Its "Other"
branch reprompts and loops back into the **same** wait node, so a subscriber who first
sends something unparseable and then replies Yes/No overwrites the result in place;
`runs.json` reports only the final state, so the last answer is what lands — no special
handling needed.

**No watermark:** the pilot cohort is tiny, so every run is a full pull each time. This is
what guarantees a late answer (Other→loop, or a delayed reply) lands. Idempotent
uuid-keyed upsert, so re-stamping an unchanged row is inert.

**Endpoints:** the testimonial pass runs at the end of `/run` (stats merge in under
`testimonial_*` keys), and also has its own `POST /run-testimonial` for running it alone.
When `TESTIMONIAL_FLOW`/`TESTIMONIAL_SHEET_ID` are unset, both are no-ops (the dedicated
endpoint returns 400).

**One-time setup:** create the testimonial tab with exactly these headers in row 1:
`uuid | timestamp | Response | Response timestamp`.

## Follow-up survey log (columns F and G)

Fills two further columns on the **same tab** the testimonial log owns A-D of, from two
follow-up survey flows sent to that cohort and split by their original Yes/No answer.
Sibling module to the testimonial log — own reads, own write, lifts out with it.

| Column | Header (exact) | Source |
|---|---|---|
| F | `Survey Response (Survey Field)` | the option router's final `category` — the label TEXT ("Busy", not "2"), since the numbers map to different content in each flow |
| G | `Open-Ended Response (Concat: Other + Free Text)` | "other plus free text" — the contact's unparseable `Other` replies plus the `Something Else` elaboration, chronological, joined ` \| ` |

**Targets resolve by HEADER NAME, never by column letter.** A hand-maintained
`Test #2 Sent? ` column sits at E (note the trailing space in that header). Writing by
letter would overwrite it.

**This module never touches A-D or E.** Every write names only `uuid`, F and G, and is
**update-only** (`newrow: "no"`): a survey run whose uuid is not already on the tab is
counted as `survey_unmatched` and logged, never appended as a partial row.

**Result names are per-flow, not shared** — reading a single `result` key would silently
miss the second flow:

| Flow | Option result | Free-text result |
|---|---|---|
| `SURVEY_YES_FLOW` (…Request - YES) | `result` | `result_3` |
| `SURVEY_NONR_FLOW` (…Request - NO and NR) | `result_4` | `result_5` |

**Why G comes from `messages.json`, not runs:** the `Other` (unparseable) branch reprompts
and loops back into the same option router, so TextIt overwrites the result in place. That
overwrite IS the desired override behaviour — the final valid choice ends up in F with no
logic needed here — but it also destroys the original unparseable text inside `values`, and
runs.json carries no message text (`path` is node + time only). That original text is what
the log is meant to keep, so G is built from the messages endpoint. Note the endpoint has no
`flow` query param: it is filtered by `contact` and scoped to the flow client-side.

**G holds ONLY unstructured content — never menu digits.** A contact who picked a valid
option on the first try has nothing unstructured to record, so G is correctly BLANK; their
answer is fully represented by F's label. Echoing the digit into G would duplicate F and, since
the two flows map the same digit to different labels, would be actively misleading.

Scoping is by TIME, not by inspecting text. Every failed `Other` attempt arrives strictly
BEFORE the moment the final option result was set, so messages at/after that instant (the valid
selection) are excluded. When the final category is itself `Other` the contact never landed a
valid selection, so nothing parsed and every incoming message qualifies — including the last,
whose timestamp equals the result time.

An `Other` is detected from the run's `path`: the loop-back overwrites the result, so `values`
cannot reveal that it happened, but the reprompt node's presence in the path is definitive.
The messages endpoint is therefore consulted ONLY for runs that actually hit `Other` — the
common first-try-clean case costs no request at all.

The override applies to `Other` only. `Something Else` (the last numbered option) routes to
the free-text catcher and terminates, with no path back to the router.

**Endpoints:** runs at the end of `/run` (stats merge under `survey_rows` / `survey_updated`
/ `survey_unmatched`), and standalone `POST /run-survey`. No-op when unconfigured.

**Accepted risk:** the option routers use `has_number_eq`, so a free-text reply containing a
digit can misroute (a complaint containing "2" lands in the option-2 bucket). Kept
deliberately for a small run; revisit for larger campaigns.

## V2 testimonial log (its own tab, written whole)

The second round of video-testimonial requests is logged on its own tab of the testimonial
workbook, one row per person the request went to, by a module beside the first round's (it
does not change the first round's log). Every pass reads everything again and writes the tab
whole, so a late answer, a reminder or a new tap shows up at the next pass.

Columns, fixed in the code in this order (nothing in the data adds, removes or moves one):

| Column | Source |
|---|---|
| `UUID` | the request run's contact |
| `User type`, `Org code` | the contact's `usertype` and `orgcode`, as stored (users table first, the TextIt contact record for anyone it lacks) |
| `Request sent (ET)` | the request run's `created_on`; for a person sent the request twice, the earliest |
| `Answer` | the run's `result` category: `Yes`, `No`, `Later` or `Other`; `No answer` when none. Two runs: the latest answer |
| `Answered (ET)` | that answer's own `time`; blank when `No answer` |
| `Other replies` | the person's other incoming messages handled by the request flow, oldest first, joined with ` \| ` |
| `Reminder sent (ET)` | the reminder flow's run that sent a message |
| `Link taps`, `First tap (ET)`, `Last tap (ET)` | known taps on the video link (`source = video-testimonials`): count, first, last |

- A run counts as a request once it reached the answer wait (the question went out). Test
  accounts (`testaccount` = yes) are left out.
- The request flow's Other branch asks again and loops back into the same wait, so a run keeps
  only its last answer; the earlier replies come from the contact's messages. The message that
  set each Yes / No / Later answer is the last incoming one at or before that answer's time, and
  is left out of `Other replies`. Messages are read only for people whose run went through the
  re-ask. Replies to the reminder are not read: the reminder asks nothing.
- A row once written stays. TextIt moves runs and messages older than 90 days out of its API
  into archives, so each pass reads the tab first: a person TextIt still returns is rebuilt from
  live data in their row; a person it no longer returns keeps their row exactly as it stands (only
  `Link taps`, `First tap` and `Last tap` are refreshed, from the taps table, which keeps
  everything). New people are added after the last person on the tab, in the order their requests
  went out; rows never move. If rows typed by hand sit where the new people would go, that many rows
  are inserted first, so the typed rows move down unchanged. Times are Eastern date-time cells
  (`m/d/yyyy h:mm AM/PM`).
- Each pass writes the heading row and the people's rows only, and sets the formats of `A:K` over
  the heading and the people: the heading row bold, wrapped and frozen; `Other replies` wrapped;
  every cell at the top; one width per column. The only row it clears is the template's
  `SAMPLE ROW`. Nothing to the right of `K`, no row typed by hand and no other tab is touched. The
  tab is created if it is missing.
- Writes go through the Sheets API as the service's own account, which must be an editor of the
  workbook (a refusal returns 403 naming that). BigQuery is read the same way.

`POST /run-testimonial-v2` runs this pass alone (an hourly schedule calls it); `{"dry_run": true}`
returns the rows as they would read, with no sheet call. It also runs at the end of `/run`.
Returns `testimonial_v2_rows` (people TextIt still returns), `_answered`, `_reminded`, `_tapped`,
`_test_left_out`, `_no_type_or_org` (and `_notes` when the users table could not be read or not
everyone was looked up), and after a write `_people` (on the tab), `_kept`, `_rebuilt`, `_new`,
`_taps_refreshed`, `_rows_inserted`; or 400 when its settings are unset.

## ACMF follow-up survey answer log (its own tab)

Two follow-up survey flows ask veterans referred to ACMF what happened next: a
"Declined" survey (they turned the services down) and a "No Response" survey (they never
connected). `run_acmf_survey()` writes **one row per contact** to its own tab of the
referral-log workbook (`ACMF_SURVEY_TAB`, workbook `SHEET_ID`), keyed on `uuid`: a new
contact is appended, a changed row is updated in place, an unchanged row is not written.
The row is the contact's latest survey run; any earlier run is named in `details`. Full
pull of both flows on every call (small cohort, no watermark), so late replies land on
the next run. It writes no other tab.

**Header check first.** Before any write the tab's row 1 is read (sheet-service
`/coordinates` on row `_1`, which matches header text the same way `/write` does). If any
of the 14 columns below is missing the pass stops and names every missing column —
`/run-acmf-survey` answers 409, and inside `/run` the step fails.

**Node roles are read from the live flow definitions** (`definitions.json`,
`dependencies=none`) on every call, not hard-coded: waits by result name, the humble
re-prompt (the message on a wait's `Other` branch that loops back to it), the daytime
window check (a router on `format_datetime`; its exit to a message is the reminder, its
exit to a wait is a hold), and the re-referral (the Enter-a-Flow node on the yes/no
wait's "yes" branch). Result keys per flow: number question `result_2` in both; yes/no
`result_6` (Declined) / `result_5` (No Response); free text `result_3`–`result_5` /
`result_3`–`result_4`; Declined's random split saves `message_variant`.

**Sources.** A run's `values` keep only the last answer per wait (a re-prompt overwrites
the rejected reply) and runs carry no text, so the contact's messages and other runs are
read too (`messages.json` and `runs.json` with `contact` and `after`, scoped client-side —
`messages.json` has no `flow` filter).

| Column | Content |
|---|---|
| `name`, `uuid` | the contact |
| `survey` | `Declined` / `No Response` |
| `sent` | when the survey started (run `created_on`) |
| `status` | `Waiting`; `Cut short by <next flow>`; `Expired`; `No reply, reminder sent` (the 6-hour reminder went out); otherwise `Answered` |
| `option chosen` | the number chosen and its wording (`4 – …`, read from the question's own message); `No reply` once the question timed out |
| `message shown` | Declined option 2 only: the random message variant shown |
| `their words` | the free-text answer |
| `triage` | the counselor determination and its time, from the triage review the inbound catch-all started for that answer |
| `wants follow-up` | the yes/no answer (`Yes` / `No` / `no response`); blank if not asked |
| `re-referred` | `sent to ACMF` when the request-call step completed with a 2xx form result; `failed (<result>)` when it ran and did not |
| `reminder` | `after the number / free-text / yes/no question` when the reminder went out |
| `replied after survey` | incoming messages up to 3 days after the run ended, joined ` \| ` |
| `details` | everything else, one `label: value` per line, empty ones left out: run uuid, started, first reply at, ended, minutes to first reply, how it ended, interrupted by, messages sent, q1 reply, q1 answered at, q1 rejected replies, free-text question, free-text answered at, catch-all category, humble line sent, crisis numbers sent, triage started, yes/no question, yes/no reply, yes/no rejected replies, yes/no answered at, re-referral step, ACMF form result, Referrals sheet result, reminder sent at, window holds, closing message, other survey runs, step trail (every node with its time). Kept under 45,000 characters; the step trail is cut first and the cell says so |

Times are Eastern, `YYYY-MM-DD HH:MM`. Writes go in as USER_ENTERED, so a value starting
with `=`, `+`, `-` or `@` is written with a leading apostrophe to stay text.

**Endpoints:** runs at the end of `/run` (stats `acmf_survey_rows` / `_inserted` /
`_updated` / `_unchanged`), and standalone `POST /run-acmf-survey`; body
`{"dry_run": true}` returns the built rows with no sheet call. 400 when unconfigured.

**Tests:** `python -m unittest discover -s tests` (synthetic flow, no network).

## One-time setup

1. **`Flow` tab header row** — create the tab with exactly these headers in row 1:
   `uuid | entry_timestamp | provider | response | referral_timestamp | referral_fired | last_modified | nudge`
   (sheet-service `newrow:yes` scans the `uuid` key column for the first empty row; the
   header must exist or column mapping fails.)

2. **No watermark table needed.** The watermark is derived from the sheet itself:
   `max(last_modified)` across the `Flow` tab, read via sheet-service
   `/read` `mode:"all"` with `columns:["last_modified"]`. An empty tab => no
   watermark => full pull, which is correct on first run.

## Endpoints

```
GET  /health -> {"status":"ok"}
POST /run     -> incremental (default). Body {} .
POST /run     -> full rebuild:  body {"rebuild": true}   (ignores watermarks, re-reads all runs)
```

`/run` response: `{"status","mode","flow_rows","inserted","updated","self_heals","skipped_no_provider","outreach_updated","outreach_404","outreach_blank"}`, plus `testimonial_rows`/`testimonial_inserted`/`testimonial_updated` when the testimonial module is configured (see below).

`POST /run-acmf-survey` — the ACMF survey answer log only; `{"dry_run": true}` returns rows without writing.

`POST /run-testimonial-v2` — the V2 testimonial log only; `{"dry_run": true}` returns rows without writing.

`POST /run-event-starts` — the event reminder and day-after starts only; `{"dry_run": true}` lists without starting.

`POST /run-testimonial` — the testimonial log only (referral funnel untouched); returns `{"status","testimonial_rows","testimonial_inserted","testimonial_updated"}`, or 400 if the testimonial vars are unset.

## Config — Cloud Run CONSOLE env vars (NOT cloudbuild.yaml)

The continuous-deploy trigger does not read env, memory, or timeout flags from
`cloudbuild.yaml`. Set them in the console (Edit & deploy revision):

- `TEXTIT_TOKEN` — TextIt API token
- `SHEET_PASSWORD` — the `gappscriptapi` value sheet-service checks
- `SHEET_ID` — the External Referral Log workbook id
- `SHEET_SERVICE` — sheet-service base URL
- `FLOW_TAB=Flow` — **must be set**; the tab is `Flow` (capital F) and the code default is lowercase `flow`
- `YELLOW_FLOW`, `ACMF_FLOW`, `V4W_FLOW`, `YES_FLOW` — flow UUIDs. `YELLOW_FLOW` is the
  CONSOLIDATED outreach flow (yellow + nudges in one); `YES_FLOW` is the separate YES
  follow-up flow.
- `OUTREACH_COL` — optional; the Referrals-tab column header for the outreach answer
  (default `outreach occured?`, matching the tab's exact spelling). Only set to override.
- `PAGE_CEILING=500` — runtime seatbelt on pagination
- **Request timeout = 3600** (Container tab) — a rebuild pages many runs; 300s default 504s mid-crawl.

Testimonial-log module (all optional — unset = the testimonial pass is skipped, referral
funnel unaffected):

- `TESTIMONIAL_FLOW` — Video Testimonial Request flow UUID
- `TESTIMONIAL_SHEET_ID` — the testimonial workbook id (a DIFFERENT workbook from `SHEET_ID`)
- `TESTIMONIAL_TAB` — the testimonial tab name (default `Sheet1`; set to the actual tab)

Follow-up survey module (optional — unset = survey pass skipped):

- `SURVEY_YES_FLOW` — "…Video Testimonial Request - YES" flow UUID
- `SURVEY_NONR_FLOW` — "…Video Testimonial Request - NO and NR" flow UUID

V2 testimonial log (optional — unset = the pass is skipped). It uses `TESTIMONIAL_SHEET_ID`
for the workbook, and the service's account must be an editor of that workbook:

- `TESTIMONIAL_V2_FLOW` — the V2 request flow UUID
- `TESTIMONIAL_V2_REMINDER_FLOW` — the V2 reminder flow UUID (unset = the reminder column stays blank)
- `TESTIMONIAL_V2_TAB` — the tab name
- `TESTIMONIAL_V2_CLICKS_TABLE` — the link taps table, `project.dataset.table`
- `TESTIMONIAL_V2_USERS_TABLE` — the users table, `project.dataset.table` (unset = TextIt contact
  records only, up to 30 a pass)

ACMF survey answer log (optional — unset = the pass is skipped). Create the tab with its
14 headers in row 1 before setting these:

- `ACMF_DECLINED_FLOW` — the Declined follow-up survey flow UUID
- `ACMF_NR_FLOW` — the No Response follow-up survey flow UUID
- `ACMF_SURVEY_TAB` — the tab name in the `SHEET_ID` workbook

## Rate limit

Every TextIt call goes through `_textit_get()`, which on HTTP 429 parses the
`"available in N seconds"` body and sleeps N+3 before retrying. TextIt's REST limit is
2,500 requests/hour per token. Incremental pulls are small (only runs modified since the
last watermark), but a rebuild can be large, so run rebuilds off-hours. The budget is per
token, so it is shared with any other job using the same one — schedule accordingly.

## Deploy

Cloud Build continuous-deploy trigger on push to `main`; Cloud Run service deployed with
`--no-allow-unauthenticated`. A Cloud Scheduler job calls `/run` with an OIDC token on the
chosen cadence (hourly suggested; stagger it off the top of the hour if other scheduled
jobs share the TextIt token).

## ACMF offer queue (`POST /run-acmf-queue`)

An always-on replacement for hand-picking the ACMF Direct-Connect offer. Each run (scheduled
hourly on `ACMF_WEEKDAYS` inside `ACMF_RUN_HOURS`, Arizona time):

1. Counts today's ACMF offers (offer-flow runs created since local midnight) against
   `ACMF_DAILY_CAP` (12) and takes this run's share of what is left, so the day's offers are
   spread across the runs and a High found later in the day still gets a slot.
2. Finds candidates among the contacts of `ACMF_QUEUE_GROUP` (a saved group of subscribed
   Arizona veterans), re-checked in code: triage High, then triage Moderate (from
   `ACMF_TRIAGE_FLOW` runs), then the check-in rules read from the contact's own fields —
   latest check-in 0; last three add to 9 or less; last two add to 4 or less; latest 3 or less —
   counting only a latest check-in inside `ACMF_LOOKBACK_DAYS` (30; `0` = all time). Oldest first
   within a rank. Triage determinations are read from the runs TextIt still returns.
3. Holds back by the person's ACMF offers, read from the queue's own offer record (below):
   a Yes is not offered again for `ACMF_YES_EXCLUDE_DAYS` (183), a No for `ACMF_NO_EXCLUDE_DAYS`
   (60); and the same event is never offered twice — the qualifying check-in or determination must
   be newer than the last ACMF offer, so someone who did not reply is offered again when they
   qualify again, not every time the offer expires. Who was held back and why is in the response.
4. Starts a pick only at a safe moment: no check-in or referral follow-up due within
   `ACMF_GUARD_HOURS`; no active run in a flow missing from `ACMF_INTERRUPT_RULES`; and for a
   listed flow, at least its hours since the contact's last message.
5. Starts the offer flow (`YELLOW_FLOW`) for the picks, and the YES follow-up flow (`YES_FLOW`)
   for an ACMF Yes that has no follow-up yet, on `ACMF_FOLLOWUP_WEEKDAYS` only (Mon–Fri by
   default; a weekend day waits for Monday). The follow-up asks whether ACMF reached them, so I
   start it only once the referral actually reached ACMF, and I count the days from the Yes:
   - **The clock starts at the Yes** — the time TextIt saved on the Yes result itself (the run's
     `modified_on`, then `created_on`, only if that result has no time; the log says so). An
     offer stays open for days, so counting from when the offer started would follow up a late
     Yes too soon.
   - **The referral must have reached ACMF.** Among the contact's runs since the offer, I look
     for a run of the ACMF referral flow (`ACMF_FLOW`) started at or after the Yes whose
     `acmf_submission` result is `Success` (the form answered 2xx). A run that ended `Failure`,
     or ended before the form post (the county lookup failed), does not count. With none, there
     is no follow-up and the decision line says "referral not confirmed".
   - **A re-send moves the clock.** When a failed referral is fixed and sent again, the first
     successful run counts, and the follow-up waits `ACMF_YES_AFTER_DAYS` (5) from whichever is
     later: the Yes or that success.
   Each Yes the run considers gets a decision line: wait (with the earliest due time), none
   (referral not confirmed), skip (not a safe moment), or start.

Every decision (who, rank, rule, action, reason) is in the response and the service log. Nothing
is started unless `ACMF_QUEUE_LIVE=yes`; `{"dry_run": true}` always lists only. No-op unless
`ACMF_QUEUE_GROUP` is set. Settings: `ACMF_QUEUE_GROUP`, `ACMF_QUEUE_LIVE`, `ACMF_TRIAGE_FLOW`,
`ACMF_INTERRUPT_RULES` (`flow-uuid:hours,…`), and optional `ACMF_QUEUE_TZ` (America/Phoenix),
`ACMF_DAILY_CAP`, `ACMF_LOOKBACK_DAYS`, `ACMF_RUN_HOURS` (`9-16`), `ACMF_WEEKDAYS` (`0,1,2,3,4`),
`ACMF_FOLLOWUP_WEEKDAYS` (`0,1,2,3,4`), `ACMF_YES_EXCLUDE_DAYS` (183), `ACMF_NO_EXCLUDE_DAYS` (60),
`ACMF_GUARD_HOURS` (2), `ACMF_YES_AFTER_DAYS` (5), `ACMF_CHECKIN_EVERY_DAYS` (7),
`ACMF_OFFER_TABLE` (`early-alert-responses.OPS.acmf_offers`), `ACMF_OFFER_FLOOR` (56).

### The queue's offer record (`POST /seed-acmf-offers`)

The holds in step 3 need every ACMF offer and its answer back to the July pilot. TextIt keeps
runs for about three months, and the referral log is a sheet people edit (a renamed or cleared
column reads back blank, with no error) whose `Flow` tab keeps only each person's latest offer.
So the queue keeps its own record: a BigQuery table (`ACMF_OFFER_TABLE`), one row per offer,
keyed on contact and offer time to the second, with the answer, the TextIt run, where the row was
first learned, and when it last changed. Each run first writes the offer-flow runs of the last
`ACMF_YES_AFTER_DAYS` + 10 days into it (a new offer is added; a known one takes a newer non-blank
answer, never a blank), then reads the whole record. A run whose record holds fewer than
`ACMF_OFFER_FLOOR` offers offers nobody and answers 500: the record only grows, so fewer means it
was never seeded or was emptied. The run writes the record even on a dry run (it records what
TextIt already shows; it starts nothing).

`POST /seed-acmf-offers` creates the table if it is missing, carries in the `Flow` tab's ACMF rows
(the July pilot, which TextIt no longer returns), then the recent offer-flow runs. It is the only
code path that reads the referral log for the queue, and it is safe to repeat. The service writes
BigQuery through its REST API as the service's own account (no client library).

## Event reminder and day-after starts (`POST /run-event-starts`)

For the holiday community-event pilot. A veteran who answers Yes or Maybe/Unsure to "Do you
think you will attend?" in the pilot's main flow gets the reminder flow at their event's reminder
time and the day-after flow at its day-after time. Nothing is stored in contact fields, campaigns
or groups: each run (hourly, at five past the hour) works it out from TextIt.

1. Reads every run of `EVENT_MAIN_FLOW`. A person's latest run with an `attend` answer decides;
   `Yes` and `Maybe/Unsure` are in, with that run's `event_row` (`_2` … `_7`). `No`, `Other` and
   no answer are out (counted in `event_not_in`).
2. For each person, each start (reminder, day-after) is:
   - **not yet due** before its time (no TextIt read);
   - **due** from its time until its window closes — the reminder until the event starts, the
     day-after until `EVENT_DAYAFTER_HOURS` (10) after its time;
   - **missed** if, in the first hour after the window closes, the person was never started;
   - **closed** after that (no read).
3. A due start is made once. The contact's own runs are read first: any run of the flow to start
   means already started. Then the contact itself, at that moment: in no flow → start (TextIt is
   also told to skip anyone who has entered a flow since that read); in a flow → the same
   interrupt table as the ACMF queue (`ACMF_INTERRUPT_RULES`): a listed flow with no message
   either way for its hours may be interrupted, anything else is "not now" and is tried again
   next hour while the window is open. Stopped or blocked contacts are skipped; test accounts
   are marked in the decision line.
4. Starts go per event row, at most 100 contacts a call, with `params {"event_row": "_N"}`
   (the reminder and day-after flows read `@trigger.params.event_row`).

Every person gets one decision line per start (contact, row, start, due time, decision, reason)
in the response and the service log. Nothing is started unless `EVENT_STARTS_LIVE=yes`;
`{"dry_run": true}` always lists only. No-op while `EVENT_MAIN_FLOW` is unset.

Settings: `EVENT_MAIN_FLOW`, `EVENT_REMINDER_FLOW`, `EVENT_DAYAFTER_FLOW`, `EVENT_STARTS_LIVE`, and
`EVENT_SCHEDULE` — per event row its reminder time, event start and day-after time in UTC,
rows separated by `;`:
`_2=2026-12-17T17:00Z/2026-12-18T16:30Z/2026-12-19T19:00Z;_3=…`. A schedule that cannot be read
fails the run (500). Optional: `EVENT_DAYAFTER_HOURS` (10), `EVENT_PACE_SEC` (1.5, between
per-contact TextIt reads).
