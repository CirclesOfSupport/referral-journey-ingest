"""
referral-journey-ingest — Cloud Run service.

Populates the `Flow` tab (subscriber journey through the yellow outreach flow)
and self-heals missing `Referrals` rows, by reading the TextIt runs API for the
outreach flow "Request Call for Support (Yellow)" (entry/response/provider) and
the two partner flows (ACMF / V4W) for the actual referral timestamp +
fired/logged status.

It ALSO fills the `outreach occured?` column on the `Referrals` tab from the
separate YES follow-up flow "Request Call for Support (Yellow) YES" — the
"did they reach out to you?" answer collected a few days after a referral. This
folds in two former hand-run one-off back-fills: a disposable nudge-flow
back-fill (now obsolete — the nudges live INSIDE the outreach flow and are read
natively from its runs) and a YES-flow outreach back-fill (now an ongoing
tracked source here).

Design notes:
- The runs API reports each run's FINAL recorded result state, so a late reply
  that TextIt still associates with the run is captured on the next pull. This
  is why the ingest reads runs instead of writing to the sheet from inside the
  flow (in-flow writes would miss late responses).
- Incremental by run `modified_on`, watermarked off the `Flow` tab's
  `last_modified` column (no state table). Full-rebuild via {"rebuild": true}.
- A yes/no answer collected across multiple nudge stages lands under DIFFERENT
  run-result keys (the initial wait vs. the post-second-nudge terminal wait).
  runs.json reports each run's final state, so both keys can be present; the
  extractor coalesces them, preferring the final concrete answer. See
  _coalesce_yesno.
- TextIt REST limit is 2,500 req/hr; every call goes through _textit_get(),
  which parses the 429 "available in N seconds" body and backs off.

Endpoints:
  GET  /health -> {"status":"ok"}
  POST /run    -> incremental (default) or {"rebuild": true}
  POST /run-testimonial, /run-survey, /run-acmf-survey, /run-testimonial-v2 -> one module only
  POST /run-acmf-queue -> the ACMF offer queue (ITDO-556); {"dry_run": true} lists only
  POST /run-event-starts -> event reminder and day-after starts (ITDO-586); {"dry_run": true} lists only
"""
import json
import os
import re
import time
import logging
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import requests
from flask import Flask, request, jsonify

_ET = ZoneInfo("America/New_York")


def _to_et(iso_utc):
    """UTC ISO ('...Z' or '+00:00') -> ET display string 'YYYY-MM-DD HH:MM'
    (America/New_York, DST-correct). Blank stays blank. Used only for the
    human-facing referral_timestamp / Referrals `timestamp` columns — NOT for
    last_modified/modified_on/created_on, which stay raw UTC for the watermark."""
    if not iso_utc:
        return ""
    try:
        dt = datetime.fromisoformat(str(iso_utc).replace("Z", "+00:00"))
    except ValueError:
        return iso_utc
    return dt.astimezone(_ET).strftime("%Y-%m-%d %H:%M")

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("referral-journey-ingest")

app = Flask(__name__)

# ---- config (console env vars, NOT cloudbuild.yaml) ----

# TextIt
TEXTIT_BASE = "https://textit.com/api/v2"
TEXTIT_TOKEN = os.environ.get("TEXTIT_TOKEN")  # set in console

# Flow UUIDs
YELLOW_FLOW = os.environ["YELLOW_FLOW"]  # consolidated outreach flow (yellow + nudges)
ACMF_FLOW = os.environ["ACMF_FLOW"]      # partner referral flow UUID
V4W_FLOW = os.environ["V4W_FLOW"]        # partner referral flow UUID
YES_FLOW = os.environ["YES_FLOW"]        # YES follow-up flow ("did they reach out to you?")

# sheet-service
SHEET_SERVICE = os.environ["SHEET_SERVICE"].rstrip("/")  # tolerate a trailing slash
SHEET_ID = os.environ["SHEET_ID"]
FLOW_TAB = os.environ.get("FLOW_TAB", "flow")
REFERRALS_TAB = os.environ.get("REFERRALS_TAB", "Referrals")
# EXACT header text on the Referrals tab (lowercase, "occured", trailing "?").
# sheet-service maps columns by literal header string, so this must match the
# tab verbatim; overridable in case the header is ever corrected.
OUTREACH_COL = os.environ.get("OUTREACH_COL", "outreach occured?")
SHEET_PASSWORD = os.environ.get("SHEET_PASSWORD")  # gappscriptapi value sheet-service checks

# ---- testimonial log (SEPARATE concern, SEPARATE workbook) ----
# The video-testimonial yes/no log is a distinct program (Senja video testimonials,
# Dina's 2026-08-11 ask) that happens to reuse the same runs-API plumbing. It lives
# in a DIFFERENT workbook from the referral log and is written as a self-contained
# module so it lifts out into its own `testimonial-log` service later without a
# rewrite (the testimonial log is a distinct program tracked to graduate to its
# own service). All three vars are optional so the referral service
# runs unchanged if the testimonial log is not configured; when TESTIMONIAL_FLOW
# is unset, the testimonial pass is skipped entirely.
TESTIMONIAL_FLOW = os.environ.get("TESTIMONIAL_FLOW")        # Video Testimonial Request flow UUID
TESTIMONIAL_SHEET_ID = os.environ.get("TESTIMONIAL_SHEET_ID")  # its own workbook (NOT SHEET_ID)
TESTIMONIAL_TAB = os.environ.get("TESTIMONIAL_TAB", "Sheet1")  # tab name; set to the actual tab

# ---- follow-up survey logging (columns F and G of the SAME testimonial tab) ----
# Two survey flows sent 2026-08-25 to the testimonial cohort, split by their
# original Yes/No answer. They write F/G on the tab the testimonial module already
# owns A-D of, so they reuse TESTIMONIAL_SHEET_ID / TESTIMONIAL_TAB. Optional:
# unset = the survey pass is skipped and nothing else changes.
#
# Result names are NOT shared between the two flows (verified against the live
# definitions 2026-09-14) — reading a single `result` key would silently miss the
# NO/NR flow entirely, so each flow carries its own option/free-text key pair.
SURVEY_YES_FLOW = os.environ.get("SURVEY_YES_FLOW")    # "...Request - YES"
SURVEY_NONR_FLOW = os.environ.get("SURVEY_NONR_FLOW")  # "...Request - NO and NR"

# (flow_uuid_env_value, option_result_key, freetext_result_key, other_node_uuid)
# option key   -> the numbered-choice router; its `category` is the label for F.
# freetext key -> the "Something Else" elaboration catcher (All Responses).
# other_node   -> the "humble chatbot" reprompt node on the `Other` branch. Its
#                 presence in a run's `path` is the ONLY reliable evidence that an
#                 unparseable reply happened, because the loop-back overwrites the
#                 result and erases it from `values`.
SURVEY_FLOWS = [
    (SURVEY_YES_FLOW, "result", "result_3",
     "59fe4410-41f1-4a73-95e5-6afa3f08ccce"),
    (SURVEY_NONR_FLOW, "result_4", "result_5",
     "2414fb1c-9823-4bb3-86fb-6d79f45578df"),
]

SURVEY_RESPONSE_COL = "Survey Response (Survey Field)"
SURVEY_FREETEXT_COL = "Open-Ended Response (Concat: Other + Free Text)"
SURVEY_CONCAT_SEP = " | "

# runtime seatbelt
PAGE_CEILING = int(os.environ.get("PAGE_CEILING", "500"))
# Google Sheets API allows 60 read requests/min/user, and sheet-service reads the
# header row on every /write. Pace writes so a large rebuild cannot exceed it.
# 1.1s => ~54 writes/min, just under the limit. Incremental runs are far smaller
# and unaffected in practice.
WRITE_PACE_SEC = float(os.environ.get("WRITE_PACE_SEC", "1.1"))

# TextIt transient-error retry (5xx + connection/read timeouts). Bounded, unlike
# the 429 rate-limit loop: a persistent 5xx is a real outage to surface, not spin
# on. Backoff is exponential: base, 2*base, 4*base, ... 5 retries at base=5s
# spans ~5+10+20+40+80 = 155s of retrying before giving up.
TEXTIT_MAX_RETRIES = int(os.environ.get("TEXTIT_MAX_RETRIES", "5"))
TEXTIT_BACKOFF_BASE = float(os.environ.get("TEXTIT_BACKOFF_BASE", "5"))


# ---------------------------------------------------------------- TextIt reads
def _textit_get(url, params=None):
    """GET with TextIt's transient failures handled:
      - 429 (rate limit): parse the 'available in N seconds' body and sleep N+3,
        retry indefinitely. A throttle is not an error — never dies on it.
      - 5xx (transient TextIt-side error) and connection/read timeouts: retry a
        BOUNDED number of times with exponential backoff, then give up and raise.
        A single upstream 500 on one runs.json page previously killed the whole
        nightly ingest (2026-08-25: the V4W flow's runs endpoint 500'd, the
        pipeline HALTed the chain). 5xx retries are bounded (unlike 429) because
        a persistent 5xx is a real outage we should surface, not spin on.

    Rate-limit sleeps do NOT count against the 5xx retry budget."""
    headers = {"Authorization": f"Token {TEXTIT_TOKEN}"}
    attempt = 0          # total loop iterations (for logging)
    err_retries = 0      # bounded 5xx / connection-error retries consumed
    while True:
        attempt += 1
        try:
            r = requests.get(url, headers=headers, params=params, timeout=60)
        except (requests.ConnectionError, requests.Timeout) as e:
            if err_retries >= TEXTIT_MAX_RETRIES:
                log.error("textit connection error, retries exhausted (%s): %s",
                          err_retries, e)
                raise
            err_retries += 1
            wait = TEXTIT_BACKOFF_BASE * (2 ** (err_retries - 1))
            log.warning("textit connection error; sleeping %ss (retry %s/%s): %s",
                        wait, err_retries, TEXTIT_MAX_RETRIES, e)
            time.sleep(wait)
            continue

        if r.status_code == 429:
            wait = 60
            m = re.search(r"available in (\d+)", r.text)
            if m:
                wait = int(m.group(1)) + 3
            log.warning("textit 429; sleeping %ss (attempt %s)", wait, attempt)
            time.sleep(wait)
            continue

        if r.status_code >= 500:
            if err_retries >= TEXTIT_MAX_RETRIES:
                log.error("textit %s, retries exhausted (%s) for %s",
                          r.status_code, err_retries, r.url)
                r.raise_for_status()
            err_retries += 1
            wait = TEXTIT_BACKOFF_BASE * (2 ** (err_retries - 1))
            log.warning("textit %s; sleeping %ss (retry %s/%s) for %s",
                        r.status_code, wait, err_retries, TEXTIT_MAX_RETRIES, r.url)
            time.sleep(wait)
            continue

        r.raise_for_status()
        return r.json()


def iter_runs(flow_uuid, after=None):
    """Yield runs for a flow, paginated, oldest-first not guaranteed by the API
    so callers must track their own max(modified_on). `after` uses the runs API
    ?after= filter (modified_on) to keep incremental pulls small."""
    params = {"flow": flow_uuid}
    if after:
        params["after"] = after
    url = f"{TEXTIT_BASE}/runs.json"
    pages = 0
    while url:
        pages += 1
        if pages > PAGE_CEILING:
            log.warning("page ceiling %s hit for flow %s", PAGE_CEILING, flow_uuid)
            break
        data = _textit_get(url, params=params)
        for run in data.get("results", []):
            yield run
        url = data.get("next")
        params = None  # next already encodes params


# ---------------------------------------------------------------- result helpers
def _cat(values, key):
    """`values[key].category` or '' — the Yes/No/Other bucket of a wait result.

    The consolidated outreach flow and the YES flow both name their wait-timeout
    branch with the literal category "No Response". That is a non-answer (the
    old separate flow left the category blank on timeout), so it is normalized to
    '' here — the Flow-tab `response` column is Yes / No / Other / blank, and a
    timeout must read as blank, never the text "No Response"."""
    c = (values.get(key) or {}).get("category", "") or ""
    return "" if c == "No Response" else c


def _coalesce_yesno(values, keys):
    """Coalesce a yes/no answer that may be recorded under any of several result
    keys, one per nudge stage. runs.json reports each run's FINAL state, so a
    subscriber who replied only after the second nudge has the EARLIER key blank
    and the answer under the LATER (terminal) key.

    `keys` is ordered EARLIEST-first (e.g. ["result_1", "result"] for the
    consolidated outreach flow, ["result_2", "result_3"] for the YES flow). We
    take a concrete Yes/No from the LATEST stage that has one — that is the
    subscriber's final recorded answer; if no stage has a Yes/No we keep any
    non-blank category (e.g. "Other"); blank across all stages = no response.
    Returns "" for no response.
    """
    answer = ""
    for k in keys:  # earliest -> latest; a later concrete Yes/No wins
        c = _cat(values, k)
        if c in ("Yes", "No"):
            answer = c
        elif c and answer not in ("Yes", "No"):
            answer = c  # hold an "Other"/etc. only until a real Yes/No appears
    return answer


# ---------------------------------------------------------------- watermark
def sheet_watermark():
    """Watermark derived from the sheet itself — max(last_modified) in the Flow tab.

    No state table: the Flow tab's `last_modified` column stores each run's
    TextIt `modified_on`. Using modified_on (not entry_timestamp) is what makes
    late responses work: a subscriber who entered Monday and replies Wednesday
    has an old entry time but a fresh modified_on, so they are still picked up.

    Returns None when the tab is empty (=> full pull, which is correct on first run).
    The same value is used as the `after` filter for the partner flows AND the YES
    flow. That can over-pull them slightly (their runs may have been modified before
    this point) but never under-pulls, so nothing is missed; every write is an
    idempotent update-in-place keyed on uuid, so a redundant write just re-stamps
    the same value.
    """
    r = requests.post(f"{SHEET_SERVICE}/read", json={
        "password": SHEET_PASSWORD,
        "sheetid": SHEET_ID,
        "tab": FLOW_TAB,
        "mode": "all",
        "columns": ["last_modified"],
    }, timeout=60)
    r.raise_for_status()
    rows = r.json().get("rows") or []
    vals = [str(x.get("last_modified") or "").strip() for x in rows]
    vals = [v for v in vals if v]
    return max(vals) if vals else None


def _max_iso(a, b):
    if not a:
        return b
    if not b:
        return a
    return a if a >= b else b


# ---------------------------------------------------------------- sheet writes
def _sheet_write(body, allow_404=False):
    """POST to sheet-service /write.

    `allow_404` is for update mode (`newrow:"no"`): sheet-service returns
    HTTP 404 {"message":"No row found where '<key>' = '<value>'"} when the key
    is not present — that is a normal 'nothing to update' answer, not an error.
    Callers use it to decide to append instead (or to skip).
    """
    body = dict(body)
    body["password"] = SHEET_PASSWORD
    body["sheetid"] = SHEET_ID
    r = requests.post(f"{SHEET_SERVICE}/write", json=body, timeout=60)
    if allow_404 and r.status_code == 404:
        return None
    r.raise_for_status()
    return r.json()


def existing_flow_uuids():
    """One read of the Flow tab -> {uuid: True}.

    Google's Sheets API allows 60 READ requests per minute per user, and
    sheet-service reads the header row on EVERY /write call. Probing each row
    with an update-then-insert pattern therefore burned the quota almost
    immediately (HttpError 429 ReadRequestsPerMinutePerUser, limit 60).

    Reading the tab once up front and deciding insert-vs-update locally removes
    the probe entirely: one read total, then exactly one write per row.
    """
    r = requests.post(f"{SHEET_SERVICE}/read", json={
        "password": SHEET_PASSWORD,
        "sheetid": SHEET_ID,
        "tab": FLOW_TAB,
        "mode": "all",
        "columns": ["uuid"],
    }, timeout=60)
    r.raise_for_status()
    rows = r.json().get("rows") or []
    return {str(x.get("uuid") or "").strip(): True
            for x in rows if str(x.get("uuid") or "").strip()}


def write_flow_row(row, exists):
    """Write one row: update in place when `exists`, else append. Exactly one
    sheet-service call — the caller already knows which, from existing_flow_uuids().

    `nudge` is included ONLY when it is "1"/"2". sheet-service writes each field
    present in the payload, so including an empty `nudge` would blank a cell that
    may hold a manually-entered value — omitting the key leaves column H exactly
    as-is for runs with no recorded nudge (old-flow runs, or no nudge sent)."""
    data = {
        "tab": FLOW_TAB,
        "key": "uuid",
        "uuid": row["uuid"],
        "entry_timestamp": row.get("entry_timestamp", ""),
        "provider": row.get("provider", ""),
        "response": row.get("response", ""),
        "referral_timestamp": row.get("referral_timestamp", ""),
        "referral_fired": row.get("referral_fired", ""),
        "last_modified": row.get("modified_on", ""),
    }
    if row.get("nudge"):  # "1"/"2" only; blank => key omitted, cell untouched
        data["nudge"] = row["nudge"]
    if exists:
        # 404 here would mean the row vanished between the read and now; treat as
        # append rather than failing the whole run.
        res = _sheet_write({**data, "newrow": "no"}, allow_404=True)
        if res is not None and res.get("matched", 0) > 0:
            return "updated"
        _sheet_write({**data, "newrow": "yes"})
        return "inserted"
    _sheet_write({**data, "newrow": "yes"})
    return "inserted"


def heal_referral_row(uuid, referral_ts, provider):
    """Write a missing Referrals row for a referral that fired but never logged.
    Only called when the partner run shows submission=Success & sheet_log!=Success
    AND no Referrals row exists for this uuid."""
    _sheet_write({
        "tab": REFERRALS_TAB,
        "newrow": "yes",
        "key": "uuid",
        "uuid": uuid,
        "timestamp": referral_ts,
        "provider": provider,
        "source": "self-heal (referral-journey-ingest)",
    })


def existing_referral_uuids():
    """One read of the Referrals tab -> {uuid: True}.

    Same reason as existing_flow_uuids(): checking each uuid individually would
    issue one read per candidate and blow the 60/min Sheets read quota.
    """
    r = requests.post(f"{SHEET_SERVICE}/read", json={
        "password": SHEET_PASSWORD,
        "sheetid": SHEET_ID,
        "tab": REFERRALS_TAB,
        "mode": "all",
        "columns": ["uuid"],
    }, timeout=60)
    r.raise_for_status()
    rows = r.json().get("rows") or []
    return {str(x.get("uuid") or "").strip(): True
            for x in rows if str(x.get("uuid") or "").strip()}


# ---------------------------------------------------------------- extraction
def yellow_flow_row(run):
    """Journey fields from a yellow-flow run, or None if out of scope.

    Scope: a run is logged if it reached the referral offer, established by
    `provider` OR (for runs predating that result node) `providerdescription`.
    Both are saved on the AZ/Other state branches, reachable ONLY down the
    Veteran path of the usertype split — so their presence means a veteran who
    reached the offer. runs.json does not expose contact.fields, so usertype
    cannot be read directly. The only population this misses is veterans who
    exited between the usertype split and the offer, who were never offered a
    referral.
    """
    values = run.get("values") or {}
    provider = (values.get("provider") or {}).get("value", "")
    if not provider:
        # Runs that predate the `provider` result node (added 2026-07-23) have no
        # provider value, but they DO carry providerdescription, whose text is
        # partner-specific. Derive from it rather than dropping the run — this is
        # recorded data, not an assumption, and it keeps the pilot cohort visible.
        desc = (values.get("providerdescription") or {}).get("value", "") or ""
        if "Vets4Warriors" in desc:
            provider = "Vets4Warriors"
        elif "Arizona" in desc:
            provider = "ACMF"
    if not provider:
        return None  # never reached the offer (no provider AND no description)
    # runs.json normalizes result names into snake_case keys — the flow's
    # "Result 1" is exposed as `result_1`. The consolidated flow records the
    # yes/no answer under `result_1` on the in-window / first-nudge path and
    # under `result` on the post-second-nudge terminal wait; a subscriber who
    # replies only after nudge 2 has result_1 blank and the answer in `result`.
    # Coalesce both so late-after-nudge-2 responders are not logged as silent.
    # nudge count: the consolidated flow increments `nudgecount` each nudge
    # (result value is a stringified int). Per Logan, surface only an actual
    # nudge count of 1 or 2 — anything else (0, blank, old-flow runs that never
    # had the result) leaves the `nudge` cell untouched, matching the column's
    # prior manual pattern so a rebuild never stamps 0s over blank cells.
    nudge_raw = (values.get("nudgecount") or {}).get("value", "")
    nudge = str(nudge_raw).strip() if str(nudge_raw).strip() in ("1", "2") else ""
    resp = _coalesce_yesno(values, ["result_1", "result"])
    return {
        "uuid": (run.get("contact") or {}).get("uuid"),
        "entry_timestamp": run.get("created_on", ""),
        "provider": provider,
        "response": resp,  # "" (blank cell) = no response
        "nudge": nudge,    # "1"/"2" only; "" leaves the manual cell untouched
        "modified_on": run.get("modified_on", ""),
    }


def partner_referral(run, submission_key):
    """From a partner run, return (referral_ts, fired_bool, sheet_logged_bool)."""
    values = run.get("values") or {}
    sub = values.get(submission_key) or {}
    slog = values.get("sheet_log") or {}
    fired = sub.get("category") == "Success"
    logged = slog.get("category") == "Success"
    ts = _to_et(sub.get("time", "")) if fired else ""
    return ts, fired, logged


def collect_partner(flow_uuid, submission_key, after):
    """Read a partner flow's runs; return {uuid: {ts, fired, logged, created_on}}
    keeping the LATEST run per uuid (max created_on). `after` is the shared
    sheet-derived watermark (None => full pull)."""
    latest = {}
    for run in iter_runs(flow_uuid, after=after):
        uuid = (run.get("contact") or {}).get("uuid")
        if not uuid:
            continue
        ts, fired, logged = partner_referral(run, submission_key)
        prev = latest.get(uuid)
        created = run.get("created_on", "")
        if prev is None or created >= prev["created_on"]:
            latest[uuid] = {"ts": ts, "fired": fired, "logged": logged, "created_on": created,
                            "provider": ("ACMF" if submission_key == "acmf_submission" else "Vets4Warriors")}
    return latest


def collect_yes_outreach(after):
    """Read the YES follow-up flow's runs; return {uuid: "Yes"|"No"|"Other"|""} —
    the "did they reach out to you?" answer, latest run per uuid (max modified_on).

    The YES flow asks the same yes/no across nudge stages, so the answer lands
    under `result_2` (initial wait) or `result_3` (post-second-nudge terminal
    wait). `result_1` on this flow is a DIFFERENT question (a re-offer that
    routes elsewhere) and is NOT the outreach answer — do not read it here.
    The caller writes only concrete Yes/No; blank/Other is counted and skipped.
    """
    latest = {}  # uuid -> (answer, modified_on)
    for run in iter_runs(YES_FLOW, after=after):
        uuid = (run.get("contact") or {}).get("uuid")
        if not uuid:
            continue
        values = run.get("values") or {}
        answer = _coalesce_yesno(values, ["result_2", "result_3"])
        mod = run.get("modified_on", "")
        prev = latest.get(uuid)
        if prev is None or mod >= prev[1]:
            latest[uuid] = (answer, mod)
    return {u: a for u, (a, _) in latest.items()}


def write_outreach_occured(uuid, answer):
    """Update the `outreach occured?` column on the Referrals tab in place, keyed
    on uuid. Only this one column is written (partial update). Returns "updated",
    "skipped_404" (no Referrals row for this uuid — a YES-flow responder should
    already have one from the partner POST, so a 404 is a signal, not an append),
    or "noop"."""
    res = _sheet_write({
        "tab": REFERRALS_TAB,
        "newrow": "no",
        "key": "uuid",
        "uuid": uuid,
        OUTREACH_COL: answer,
    }, allow_404=True)
    if res is None:
        return "skipped_404"
    return "updated" if res.get("matched", 0) > 0 else "noop"


# ================================================================ TESTIMONIAL LOG
# Self-contained module — its own workbook (TESTIMONIAL_SHEET_ID), its own read,
# its own row builder, its own write. Deliberately does NOT reuse the referral
# sheet helpers above, because those are hardwired to SHEET_ID (the referral
# workbook). Keeping this block credential-and-workbook-isolated is what lets it
# be moved to a standalone `testimonial-log` service by copying this section plus
# the TESTIMONIAL_* env vars — nothing else in the file depends on it.
#
# Flow shape (verified against the flow JSON 2026-08-24): a single Wait for
# Response node, result name "Result" (runs.json key `result`). The "Other" branch
# reprompts and loops BACK INTO THE SAME wait node, so a subscriber who first says
# something unparseable and then replies Yes/No overwrites `result` in place.
# runs.json reports only the run's FINAL result state, so the last answer is the
# one read — the "Other gets overtaken by a later Yes/No" requirement needs no
# special handling; there is exactly one result key, not the yellow flow's
# result_1/result split.
#
# `TESTIMONIAL_TESTIMONIAL_*` columns written (4-col tab):
#   uuid                -> run contact.uuid           (every run == a message was sent)
#   timestamp           -> _to_et(run created_on)     (ET display 'YYYY-MM-DD HH:MM'; when the ask went out)
#   Response            -> values.result.category     (Yes/No/Other; blank = never answered)
#   Response timestamp  -> _to_et(values.result.time) (ET display; when that result was set == the reply moment; blank if unanswered)

def _testimonial_write(body, allow_404=False):
    """POST to sheet-service /write against the TESTIMONIAL workbook. Mirror of
    _sheet_write but bound to TESTIMONIAL_SHEET_ID — kept separate so the
    testimonial module has no dependency on the referral SHEET_ID."""
    body = dict(body)
    body["password"] = SHEET_PASSWORD
    body["sheetid"] = TESTIMONIAL_SHEET_ID
    r = requests.post(f"{SHEET_SERVICE}/write", json=body, timeout=60)
    if allow_404 and r.status_code == 404:
        return None
    r.raise_for_status()
    return r.json()


def existing_testimonial_uuids():
    """One read of the testimonial tab -> {uuid: True}. Same 60-read/min-quota
    reasoning as existing_flow_uuids(): read once, decide insert-vs-update locally,
    one write per row."""
    r = requests.post(f"{SHEET_SERVICE}/read", json={
        "password": SHEET_PASSWORD,
        "sheetid": TESTIMONIAL_SHEET_ID,
        "tab": TESTIMONIAL_TAB,
        "mode": "all",
        "columns": ["uuid"],
    }, timeout=60)
    r.raise_for_status()
    rows = r.json().get("rows") or []
    return {str(x.get("uuid") or "").strip(): True
            for x in rows if str(x.get("uuid") or "").strip()}


def testimonial_row(run):
    """Build the 4-column testimonial row from a run. Every run of the flow is a
    sent message, so every run produces a row (no scope filter like the yellow
    flow's provider-presence). `result` is the single wait-node result; its
    `category` is the final Yes/No/Other and its `time` is when that answer was
    set. Blank category/time = the subscriber never replied."""
    values = run.get("values") or {}
    result = values.get("result") or {}
    category = result.get("category", "") or ""
    # "No Response" is TextIt's wait-timeout category on some flows; normalize any
    # such non-answer to blank so the Response column reads Yes/No/Other/blank.
    if category == "No Response":
        category = ""
    # This flow's category names are uppercase (YES/NO/Other); title-case so the
    # column matches the referral log's Yes/No convention. "" stays "".
    if category:
        category = category.title()
    resp_time = result.get("time", "") or "" if category else ""
    return {
        "uuid": (run.get("contact") or {}).get("uuid"),
        "timestamp": _to_et(run.get("created_on", "")),
        "Response": category,
        "Response timestamp": _to_et(resp_time),
    }


def write_testimonial_row(row, exists):
    """Write one testimonial row: update in place when `exists`, else append.
    Exactly one sheet-service call (the caller knows which from
    existing_testimonial_uuids()). All four columns are always written — unlike
    the Flow tab's conditional `nudge`, none of these columns is ever
    hand-maintained, so a blank is authoritative (means 'no response yet')."""
    data = {
        "tab": TESTIMONIAL_TAB,
        "key": "uuid",
        "uuid": row["uuid"],
        "timestamp": row.get("timestamp", ""),
        "Response": row.get("Response", ""),
        "Response timestamp": row.get("Response timestamp", ""),
    }
    if exists:
        res = _testimonial_write({**data, "newrow": "no"}, allow_404=True)
        if res is not None and res.get("matched", 0) > 0:
            return "updated"
        _testimonial_write({**data, "newrow": "yes"})
        return "inserted"
    _testimonial_write({**data, "newrow": "yes"})
    return "inserted"


def run_testimonial():
    """Read the testimonial flow's runs and upsert the 4-column log.

    No watermark: the testimonial tab has no last_modified column and the pilot
    cohort is tiny (n≈35), so every run is a full pull keyed on uuid. Because a
    subscriber's answer can arrive late (Other→loop, or a delayed reply), a full
    pull each time is what guarantees the final answer lands — the same
    late-response property the referral service gets from its watermark, achieved
    here by simply re-reading all runs. Idempotent uuid-keyed upsert, so
    re-stamping an unchanged row is inert.

    Returns {} (a no-op) when TESTIMONIAL_FLOW is unconfigured, so the referral
    service is unaffected if the testimonial log is not deployed here.
    """
    if not (TESTIMONIAL_FLOW and TESTIMONIAL_SHEET_ID):
        return {}
    existing = existing_testimonial_uuids()
    stats = {"testimonial_rows": 0, "testimonial_inserted": 0, "testimonial_updated": 0}
    for run in iter_runs(TESTIMONIAL_FLOW):  # no `after` — full pull, tiny cohort
        row = testimonial_row(run)
        if not row["uuid"]:
            continue
        result = write_testimonial_row(row, row["uuid"] in existing)
        time.sleep(WRITE_PACE_SEC)
        stats["testimonial_rows"] += 1
        stats["testimonial_" + result] += 1
    return stats


# ================================================================================


# ============================================================== SURVEY LOG (F/G)
# Fills columns F and G of the SAME tab the testimonial module owns A-D of. It is
# a sibling module, not an extension: own reads, own row builder, own write, so it
# lifts out alongside run_testimonial() when the testimonial log graduates to its
# own service.
#
# COLUMN TARGETS ARE RESOLVED BY HEADER NAME, NEVER BY LETTER. The 2026-08-25 call
# specified "E = survey response, F = open-ended", but a hand-maintained
# `Test #2 Sent? ` column was inserted at E afterwards, shifting both targets one
# right to F and G (verified live 2026-09-14). Writing by letter would have
# overwritten the DM's send-tracking column. sheet-service matches headers exactly
# — note the live E header carries a TRAILING SPACE.
#
# WHAT THIS MODULE MUST NOT TOUCH: columns A-D (owned by run_testimonial) and
# column E (hand-maintained). Every write here names ONLY uuid + F + G, and is
# UPDATE-ONLY (`newrow: "no"`) — a survey run whose uuid is not already on the tab
# is counted and reported, never inserted as a partial row.
#
# F  <- the option router's final `category` (the label TEXT, e.g. "Busy", not "2";
#       the numbers map to DIFFERENT content between the two flows, which is why
#       the label rather than the number is stored).
# G  <- concatenation of the contact's incoming messages in that flow, chronological.
#
# WHY G COMES FROM messages.json AND NOT runs.json:
# The `Other` (unparseable) branch reprompts and loops BACK into the same option
# router, so TextIt OVERWRITES the result in place — which is exactly the override
# the DM asked for ("if they get routed back and give a valid response, E gets
# overwritten... keep their original full response in F"), and it needs no logic
# here because runs.json reports only final state. But that same overwrite DESTROYS
# the original unparseable text inside `values`, and runs.json carries no message
# text at all (`path` holds node + time only). The original text is precisely what
# the DM asked to keep. So G is built from the messages endpoint instead.
#
# NOTE the override applies to the `Other` branch ONLY. `Something Else` (the last
# numbered option) routes to the free-text catcher and TERMINATES — there is no path
# back to the option router, so a "Something Else then a valid number" override is
# not possible in the flow as built and is not attempted here.


def iter_contact_messages(contact_uuid):
    """Yield a contact's messages, paginated. Reuses _textit_get so this inherits
    the 429 and bounded-5xx handling. messages.json is filterable by `contact`
    (NOT by flow — there is no flow query param), so flow scoping is done
    client-side by the caller on `.flow.uuid`."""
    params = {"contact": contact_uuid}
    url = f"{TEXTIT_BASE}/messages.json"
    pages = 0
    while url:
        pages += 1
        if pages > PAGE_CEILING:
            log.warning("page ceiling %s hit for messages of %s",
                        PAGE_CEILING, contact_uuid)
            break
        data = _textit_get(url, params=params)
        for msg in data.get("results", []):
            yield msg
        url = data.get("next")
        params = None  # next already encodes params


def survey_other_texts(contact_uuid, flow_uuid, before_iso, selection_text=""):
    """The contact's UNPARSEABLE (`Other`) replies on one flow, oldest-first.

    Two filters, because either alone leaks:

    1. TIME. The `Other` branch reprompts and loops back into the same option
       router, so every failed attempt arrives before the moment the final option
       result was set.

    2. THE SELECTION TEXT ITSELF. A message's `created_on` is stamped when TextIt
       RECEIVES it, while the result's `time` is stamped when the flow PROCESSES
       it — a fraction of a second later. So the valid selection is genuinely
       "before" the result time and slips past filter 1. Dropping messages whose
       text equals the raw value that set the result removes it deterministically.
       Observed live: a contact sent "4,3" (unparseable -> Other), then "4"; the
       time filter alone left G as "4,3 | 4" instead of "4,3".

    `before_iso` empty means the final category was itself `Other` — nothing the
    contact sent ever parsed, so every incoming message qualifies."""
    sel = (selection_text or "").strip()
    texts = []
    for msg in iter_contact_messages(contact_uuid):
        if (msg.get("direction") or "").lower() not in ("incoming", "in"):
            continue
        if ((msg.get("flow") or {}).get("uuid")) != flow_uuid:
            continue
        created = msg.get("created_on") or ""
        if before_iso and created >= before_iso:
            continue
        t = (msg.get("text") or "").strip()
        if not t:
            continue
        if sel and t == sel:
            continue  # the valid selection — already represented in column F
        texts.append((created, t))
    texts.sort(key=lambda x: x[0])  # oldest-first; API returns newest-first
    out = []
    for _, t in texts:
        if not out or out[-1] != t:
            out.append(t)
    return out


def survey_row(run, option_key, freetext_key, flow_uuid, other_node):
    """Build {uuid, F, G} for one survey run.

    F: the option router's final category. A wait-timeout ("No Response") is
    normalized to blank by _cat, so F reads as a real label or blank.

    G: "other plus free text" — the two UNSTRUCTURED sources the DM asked for, and
    nothing else:
      1. the contact's unparseable `Other` replies, and
      2. the `Something Else` elaboration captured by the free-text catcher.
    A contact who picked a valid option first try has NO unstructured content, so
    G is correctly blank — their answer is fully represented by F's label. Menu
    digits are never carried into G; F already encodes that choice, and the two
    flows map the same digit to different labels anyway.

    An `Other` is detected from the run's `path`: the loop-back overwrites the
    result, so `values` cannot show that it happened, but the reprompt node's
    presence in the path is definitive. Messages are fetched only in that case."""
    values = run.get("values") or {}
    contact_uuid = (run.get("contact") or {}).get("uuid")
    category = _cat(values, option_key)

    parts = []
    hit_other = any((step or {}).get("node") == other_node
                    for step in (run.get("path") or []))
    if contact_uuid and hit_other and run.get("responded") is not False:
        # When the FINAL category is itself `Other`, the contact never landed a
        # valid selection, so nothing they sent parsed and every incoming message
        # is unstructured — including the last one, whose timestamp IS the result
        # time. Cutting strictly before that time would drop it. Otherwise the
        # final result was set by a valid selection, which is excluded.
        result_time = ("" if category == "Other"
                       else (values.get(option_key) or {}).get("time", "") or "")
        selection = ("" if category == "Other"
                     else (values.get(option_key) or {}).get("value", "") or "")
        parts.extend(survey_other_texts(contact_uuid, flow_uuid,
                                        result_time, selection))

    elaboration = ((values.get(freetext_key) or {}).get("value", "") or "").strip()
    if elaboration and (not parts or parts[-1] != elaboration):
        parts.append(elaboration)

    return {
        "uuid": contact_uuid,
        SURVEY_RESPONSE_COL: category,
        SURVEY_FREETEXT_COL: SURVEY_CONCAT_SEP.join(parts),
    }


def write_survey_row(row):
    """UPDATE-ONLY write of F and G, keyed on uuid.

    `newrow: "no"` so a uuid absent from the tab is NEVER appended — this module
    does not own row creation and must not emit a row with blank A-D. Only uuid,
    F and G are sent, so A-D (testimonial module) and E (hand-maintained) are
    untouched by construction. Returns 'updated', or 'unmatched' when the uuid is
    not on the tab (a 404 from sheet-service, or a zero-match response)."""
    data = {
        "tab": TESTIMONIAL_TAB,
        "key": "uuid",
        "uuid": row["uuid"],
        SURVEY_RESPONSE_COL: row.get(SURVEY_RESPONSE_COL, ""),
        SURVEY_FREETEXT_COL: row.get(SURVEY_FREETEXT_COL, ""),
        "newrow": "no",
    }
    res = _testimonial_write(data, allow_404=True)
    if res is not None and res.get("matched", 0) > 0:
        return "updated"
    return "unmatched"


def run_survey():
    """Read both survey flows' runs and fill F/G on the testimonial tab.

    No watermark: tiny cohort (~34), full pull each time, idempotent uuid-keyed
    update. A late reply therefore lands on the next run, same property the
    testimonial pass relies on.

    Returns {} when neither survey flow is configured, so the rest of the service
    is unaffected if this is not deployed.
    """
    configured = [(f, o, x, n) for (f, o, x, n) in SURVEY_FLOWS if f]
    if not configured or not TESTIMONIAL_SHEET_ID:
        return {}
    stats = {"survey_rows": 0, "survey_updated": 0, "survey_unmatched": 0}
    for flow_uuid, option_key, freetext_key, other_node in configured:
        for run in iter_runs(flow_uuid):  # no `after` — full pull, tiny cohort
            row = survey_row(run, option_key, freetext_key, flow_uuid, other_node)
            if not row["uuid"]:
                continue
            outcome = write_survey_row(row)
            time.sleep(WRITE_PACE_SEC)
            stats["survey_rows"] += 1
            stats["survey_" + outcome] += 1
    if stats["survey_unmatched"]:
        log.warning("survey: %s run(s) had no matching uuid on the tab",
                    stats["survey_unmatched"])
    return stats


# ================================================================================


# ========================================================= V2 TESTIMONIAL LOG
# One row per person the V2 video-testimonial request went to, on its own tab of
# the testimonial workbook (TESTIMONIAL_SHEET_ID): who they are, when the request
# went, their answer, any other replies they typed, when the reminder went, and
# their taps on the video link. A sibling of the V1 module above, not a change to
# it: own settings, own reads, own writer, own endpoint (/run-testimonial-v2).
# Optional: with its settings unset the pass is skipped and nothing else changes.
#
# THE COLUMNS ARE FIXED HERE (V2_HEADERS), in conversation order. Nothing in the
# data adds, removes or moves a column. Only columns A-K are ever written or
# formatted; anything typed to the right of K is left alone.
#
# ROWS ONCE WRITTEN STAY. TextIt moves runs and messages older than 90 days into
# archives, out of its API. Every pass reads the tab first (the Sheets API, as the
# service's own account, which must be an editor of the workbook): a person TextIt
# still returns is rebuilt in their row; a person it no longer returns keeps the row
# exactly as it stands, only the taps refreshed. New people go after the last person,
# in the order their requests went out, so no row ever moves; rows typed by hand where
# they would go are pushed down by inserted rows, unchanged. Only the template's
# sample row is ever cleared. Times are written as date-time cells (Eastern), not
# text. Formats are set at every write over the heading and the people: heading row
# bold, wrapped and frozen; `Other replies` wraps; every cell sits at the top; one
# width per column.
#
# SOURCES
#   request runs   runs.json of TESTIMONIAL_V2_FLOW. A run counts as a request
#                  only once it reached the answer wait (the ask went out); a
#                  run that ended before it (no message sent) is not a row.
#   answer         the wait's result `result`, category YES / NO / LATER / Other,
#                  written Yes / No / Later / Other; `No answer` when none.
#   other replies  the flow's Other branch re-asks and loops back into the same
#                  wait, so the run keeps only the LAST answer. Earlier replies
#                  exist only as messages: the contact's incoming messages handled
#                  by this flow, minus the one that set each Yes / No / Later
#                  answer. Messages are read only for people whose run passed the
#                  re-ask (or still sits on an Other answer).
#   reminder       runs.json of TESTIMONIAL_V2_REMINDER_FLOW that sent a message.
#                  Replies to the reminder are not read: the reminder asks nothing.
#   who            user type, org code and the test-account flag, from
#                  TESTIMONIAL_V2_USERS_TABLE (one query) and, for anyone the
#                  table lacks, TextIt's contact record. Test accounts are left out.
#   taps           TESTIMONIAL_V2_CLICKS_TABLE rows with source
#                  `video-testimonials` and known = TRUE, per uuid: count, first,
#                  last (one query).

TESTIMONIAL_V2_FLOW = os.environ.get("TESTIMONIAL_V2_FLOW")
TESTIMONIAL_V2_REMINDER_FLOW = os.environ.get("TESTIMONIAL_V2_REMINDER_FLOW")
TESTIMONIAL_V2_TAB = os.environ.get("TESTIMONIAL_V2_TAB")
TESTIMONIAL_V2_CLICKS_TABLE = os.environ.get("TESTIMONIAL_V2_CLICKS_TABLE")  # project.dataset.table
TESTIMONIAL_V2_USERS_TABLE = os.environ.get("TESTIMONIAL_V2_USERS_TABLE")    # optional
V2_LINK_SOURCE = "video-testimonials"
V2_RESULT_KEY = "result"
V2_CONTACT_CAP = 30        # TextIt contact reads per pass for people the users table lacks
V2_CONTACT_PACE_SEC = 1.5  # TextIt's 2,500 requests an hour

V2_HEADERS = [
    "UUID",
    "User type",
    "Org code",
    "Request sent (ET)",
    "Answer",
    "Answered (ET)",
    "Other replies",
    "Reminder sent (ET)",
    "Link taps",
    "First tap (ET)",
    "Last tap (ET)",
]
V2_TIME_COLS = (3, 5, 7, 9, 10)  # 0-based: the (ET) columns
V2_WRAP_COL = 6                  # Other replies
V2_WIDTHS = [270, 140, 140, 150, 100, 150, 260, 150, 100, 150, 150]
V2_TIME_PATTERN = "m/d/yyyy h:mm AM/PM"
V2_ANSWERS = {"yes": "Yes", "no": "No", "later": "Later", "other": "Other"}
V2_NO_ANSWER = "No answer"
V2_JOIN = " | "

_SHEETS = "https://sheets.googleapis.com/v4/spreadsheets"
_SHEETS_SCOPE = "https://www.googleapis.com/auth/spreadsheets"


class V2SheetError(RuntimeError):
    """The Sheets API refused the write; the message says what to check."""


def _v2_configured():
    return bool(TESTIMONIAL_V2_FLOW and TESTIMONIAL_V2_TAB and TESTIMONIAL_SHEET_ID
                and TESTIMONIAL_V2_CLICKS_TABLE)


# ---------------------------------------------------------------- flow shape
def v2_flow_shape(definition, result_key=V2_RESULT_KEY):
    """Node roles read from the live definition (no node uuid in code):
      waits   - routers that wait for a message and save `result_key`
      reasks  - message nodes on a wait's Other branch that lead back into it
      sends   - every node that sends a message"""
    nodes = {n["uuid"]: n for n in definition.get("nodes", [])}
    waits, reasks, sends = set(), set(), set()
    for uid, n in nodes.items():
        if any(a.get("type") == "send_msg" for a in n.get("actions", [])):
            sends.add(uid)
        r = n.get("router") or {}
        if r.get("wait") and _result_key(r.get("result_name")) == result_key:
            waits.add(uid)
    for w in waits:
        r = nodes[w]["router"]
        exits = {e["uuid"]: e.get("destination_uuid") for e in nodes[w].get("exits", [])}
        for c in r.get("categories", []):
            if (c.get("name") or "").strip().lower() != "other":
                continue
            dest = exits.get(c.get("exit_uuid"))
            if dest in sends and any(e.get("destination_uuid") == w
                                     for e in nodes[dest].get("exits", [])):
                reasks.add(dest)
    return {"waits": waits, "reasks": reasks, "sends": sends}


def _path_nodes(run):
    return {(step or {}).get("node") for step in (run.get("path") or [])}


def v2_answer(run):
    """(answer, time, value) of a run's result; ('', '', '') when it has none."""
    res = (run.get("values") or {}).get(V2_RESULT_KEY) or {}
    cat = (res.get("category") or "").strip()
    if not cat or cat.lower() == "no response":
        return "", "", ""
    return V2_ANSWERS.get(cat.lower(), cat), res.get("time") or "", res.get("value") or ""


# ---------------------------------------------------------------- the rows
def _earliest(isos):
    got = [(d, s) for s in isos for d in [_parse_iso(s)] if d]
    return min(got)[1] if got else ""


def v2_other_replies(runs, messages, request_flow):
    """The person's incoming messages handled by the request flow, oldest first,
    without the message that set each Yes / No / Later answer (the last incoming
    message at or before that answer's time, inside that run). Repeats in a row
    are written once."""
    incoming = []
    for m in messages:
        if (m.get("direction") or "").lower() not in ("in", "incoming"):
            continue
        if ((m.get("flow") or {}).get("uuid")) != request_flow:
            continue
        t = (m.get("text") or "").strip()
        d = _parse_iso(m.get("created_on"))
        if t and d:
            incoming.append((d, m.get("uuid") or id(m), t))
    incoming.sort(key=lambda x: (x[0], str(x[1])))
    drop = set()
    for run in runs:
        answer, when, _ = v2_answer(run)
        if not answer or answer == "Other":
            continue
        start, at = _parse_iso(run.get("created_on")), _parse_iso(when)
        if not (start and at):
            continue
        setter = [i for i in incoming if start <= i[0] <= at]
        if setter:
            drop.add(setter[-1][1])
    out = []
    for _, mid, t in incoming:
        if mid in drop:
            continue
        if not out or out[-1] != t:
            out.append(t)
    return V2_JOIN.join(out)


def v2_needs_messages(runs, shape):
    """Only a person whose run passed the re-ask, or still sits on an Other
    answer, has replies other than the answer."""
    for run in runs:
        if _path_nodes(run) & shape["reasks"]:
            return True
        if v2_answer(run)[0] == "Other":
            return True
    return False


def v2_row(uuid, runs, reminder_runs, who, taps, messages, request_flow):
    """One person's row, as the dict the tab is written from. `runs` are the
    person's request runs (already filtered to ones that asked); `who` is
    (user type, org code); `taps` is (count, first iso, last iso) or None."""
    answered = [(d, run) for run in runs
                for ans, when, _ in [v2_answer(run)] if ans
                for d in [_parse_iso(when)] if d]
    if answered:
        _, best = max(answered, key=lambda x: (x[0], x[1].get("created_on") or ""))
        answer, answered_at, _ = v2_answer(best)
    else:
        answer, answered_at = V2_NO_ANSWER, ""
    count, first, last = taps or (0, "", "")
    return {
        "UUID": uuid,
        "User type": (who or ("", ""))[0],
        "Org code": (who or ("", ""))[1],
        "Request sent (ET)": _earliest([r.get("created_on") for r in runs]),
        "Answer": answer,
        "Answered (ET)": answered_at,
        "Other replies": v2_other_replies(runs, messages or [], request_flow),
        "Reminder sent (ET)": _earliest([r.get("created_on") for r in reminder_runs]),
        "Link taps": int(count or 0),
        "First tap (ET)": first or "",
        "Last tap (ET)": last or "",
    }


def v2_group(runs, shape):
    """{uuid: [request runs that reached the answer wait]}."""
    out = {}
    for run in runs:
        uuid = (run.get("contact") or {}).get("uuid")
        if not uuid or not (_path_nodes(run) & shape["waits"]):
            continue
        out.setdefault(uuid, []).append(run)
    return out


def v2_reminders(runs, shape):
    """{uuid: [reminder runs that sent a message]}."""
    out = {}
    for run in runs:
        uuid = (run.get("contact") or {}).get("uuid")
        if uuid and _path_nodes(run) & shape["sends"]:
            out.setdefault(uuid, []).append(run)
    return out


def v2_order(rows):
    """First request time, then uuid: a row never moves when later sends add rows."""
    return sorted(rows, key=lambda r: (_parse_iso(r["Request sent (ET)"])
                                       or datetime.max.replace(tzinfo=timezone.utc),
                                       r["UUID"]))


# ---------------------------------------------------------------- who and taps
def _bq_project(table):
    return (table or "").split(".")[0]


def v2_who_from_table(uuids):
    """{uuid: (user type, org code, testaccount)} from the users table, one query.
    The table can hold a uuid twice; the first non-empty value of each is kept."""
    if not (TESTIMONIAL_V2_USERS_TABLE and uuids):
        return {}
    sql = (f"SELECT uuid,"
           f" ARRAY_AGG(NULLIF(TRIM(CAST(userType AS STRING)), '') IGNORE NULLS LIMIT 1)[SAFE_OFFSET(0)],"
           f" ARRAY_AGG(NULLIF(TRIM(CAST(orgCode AS STRING)), '') IGNORE NULLS LIMIT 1)[SAFE_OFFSET(0)],"
           f" ARRAY_AGG(NULLIF(TRIM(CAST(testaccount AS STRING)), '') IGNORE NULLS LIMIT 1)[SAFE_OFFSET(0)]"
           f" FROM `{TESTIMONIAL_V2_USERS_TABLE}`"
           f" WHERE uuid IN UNNEST(SPLIT(@uuids, ',')) GROUP BY uuid")
    res = _bq(sql, {"uuids": ",".join(sorted(uuids))},
              project=_bq_project(TESTIMONIAL_V2_USERS_TABLE))
    return {r[0]: (r[1] or "", r[2] or "", r[3] or "") for r in res["rows"] if r and r[0]}


def v2_who_from_textit(uuid):
    data = _textit_get(f"{TEXTIT_BASE}/contacts.json", params={"uuid": uuid})
    for c in data.get("results", []):
        if c.get("uuid") == uuid:
            f = c.get("fields") or {}
            return (str(f.get("usertype") or "").strip(), str(f.get("orgcode") or "").strip(),
                    str(f.get("testaccount") or "").strip())
    return None


def v2_who(uuids, sleep=time.sleep):
    """Users table first; TextIt's contact record for anyone it lacks (capped).
    Returns ({uuid: (type, org, testaccount)}, notes)."""
    notes = []
    people = {}
    try:
        people = v2_who_from_table(uuids)
    except Exception as e:  # the table is a shortcut, TextIt still answers
        log.warning("v2 testimonial: users table read failed: %s", e)
        notes.append("users table not read")
    missing = [u for u in sorted(uuids) if u not in people]
    for i, u in enumerate(missing[:V2_CONTACT_CAP]):
        if i:
            sleep(V2_CONTACT_PACE_SEC)
        got = v2_who_from_textit(u)
        if got:
            people[u] = got
    if len(missing) > V2_CONTACT_CAP:
        notes.append(f"{len(missing) - V2_CONTACT_CAP} people not looked up in TextIt this pass")
    return people, notes


def v2_taps():
    """{uuid: (count, first iso, last iso)} of known taps on the video link."""
    sql = (f"SELECT uuid, COUNT(*),"
           f" FORMAT_TIMESTAMP('%Y-%m-%dT%H:%M:%E6SZ', MIN(clicked_at), 'UTC'),"
           f" FORMAT_TIMESTAMP('%Y-%m-%dT%H:%M:%E6SZ', MAX(clicked_at), 'UTC')"
           f" FROM `{TESTIMONIAL_V2_CLICKS_TABLE}`"
           f" WHERE source = @source AND known = TRUE AND uuid IS NOT NULL GROUP BY uuid")
    res = _bq(sql, {"source": V2_LINK_SOURCE}, project=_bq_project(TESTIMONIAL_V2_CLICKS_TABLE))
    return {r[0]: (int(r[1] or 0), r[2] or "", r[3] or "") for r in res["rows"] if r and r[0]}


def _is_test(flag):
    return str(flag or "").strip().lower() == "yes"


# ---------------------------------------------------------------- build
def build_v2_rows(sleep=time.sleep):
    """Every row TextIt still returns, in order, and the pass's counts."""
    rows, stats, _ = build_v2(sleep=sleep)
    return rows, stats


def build_v2(sleep=time.sleep):
    """(rows TextIt still returns, in order; the pass's counts; every known tap by uuid)."""
    shape = v2_flow_shape(fetch_flow_definition(TESTIMONIAL_V2_FLOW))
    if not shape["waits"]:
        raise RuntimeError(f"no wait saving `{V2_RESULT_KEY}` in flow {TESTIMONIAL_V2_FLOW}")
    people_runs = v2_group(list(iter_runs(TESTIMONIAL_V2_FLOW)), shape)
    reminders = {}
    if TESTIMONIAL_V2_REMINDER_FLOW:
        rshape = v2_flow_shape(fetch_flow_definition(TESTIMONIAL_V2_REMINDER_FLOW))
        reminders = v2_reminders(list(iter_runs(TESTIMONIAL_V2_REMINDER_FLOW)), rshape)
    who, notes = v2_who(set(people_runs), sleep=sleep)
    taps = v2_taps()
    rows, tests, no_who = [], 0, 0
    for uuid, runs in people_runs.items():
        w = who.get(uuid)
        if w and _is_test(w[2]):
            tests += 1
            continue
        if not w or not (w[0] and w[1]):
            no_who += 1
        msgs = []
        if v2_needs_messages(runs, shape):
            start = _parse_iso(_earliest([r.get("created_on") for r in runs]))
            after = (start - timedelta(minutes=1)).isoformat() if start else None
            params = {"contact": uuid}
            if after:
                params["after"] = after
            msgs = list(_iter_pages("messages.json", params))
        rows.append(v2_row(uuid, runs, reminders.get(uuid, []), w[:2] if w else None,
                           taps.get(uuid), msgs, TESTIMONIAL_V2_FLOW))
    rows = v2_order(rows)
    stats = {
        "testimonial_v2_rows": len(rows),
        "testimonial_v2_answered": sum(1 for r in rows if r["Answer"] != V2_NO_ANSWER),
        "testimonial_v2_reminded": sum(1 for r in rows if r["Reminder sent (ET)"]),
        "testimonial_v2_tapped": sum(1 for r in rows if r["Link taps"]),
        "testimonial_v2_test_left_out": tests,
        "testimonial_v2_no_type_or_org": no_who,
    }
    if notes:
        stats["testimonial_v2_notes"] = "; ".join(notes)
    return rows, stats, taps


# ---------------------------------------------------------------- cells
_SERIAL_EPOCH = datetime(1899, 12, 30)


def v2_serial(iso_utc):
    """UTC ISO -> a Sheets date-time number in Eastern wall time ('' stays '')."""
    dt = _parse_iso(iso_utc)
    if not dt:
        return ""
    local = dt.astimezone(_ET).replace(tzinfo=None)
    return round((local - _SERIAL_EPOCH).total_seconds() / 86400.0, 8)


def v2_cells(row):
    out = []
    for i, h in enumerate(V2_HEADERS):
        v = row.get(h, "")
        out.append(v2_serial(v) if i in V2_TIME_COLS else v)
    return out


def v2_display(row):
    """The row as a reader sees it (dry runs and logs)."""
    out = {}
    for i, h in enumerate(V2_HEADERS):
        v = row.get(h, "")
        if i in V2_TIME_COLS and v:
            dt = _parse_iso(v).astimezone(_ET)
            v = f"{dt.month}/{dt.day}/{dt.year} {dt.strftime('%I:%M %p').lstrip('0')}"
        out[h] = v
    return out


# ---------------------------------------------------------------- the writer
def _sheets_token():
    tok = requests.get(_METADATA_TOKEN, params={"scopes": _SHEETS_SCOPE},
                       headers={"Metadata-Flavor": "Google"}, timeout=10)
    tok.raise_for_status()
    return tok.json()["access_token"]


def _a1_tab(title):
    return "'" + title.replace("'", "''") + "'"


def v2_format_requests(sheet_id, rows_end):
    """Formats of columns A-K only, rows 1 to `rows_end` (the heading row and the
    people; nothing below the last person), set at every write."""
    n = len(V2_HEADERS)
    rows_end = max(rows_end, 1)

    def cells(c1, c2, r1=0, r2=None):
        return {"sheetId": sheet_id, "startRowIndex": r1,
                "endRowIndex": rows_end if r2 is None else r2,
                "startColumnIndex": c1, "endColumnIndex": c2}

    def fmt(rng, field, value):
        return {"repeatCell": {"range": rng, "cell": {"userEnteredFormat": value},
                               "fields": f"userEnteredFormat.{field}"}}

    body = rows_end > 1
    out = [
        {"updateSheetProperties": {"properties": {"sheetId": sheet_id,
                                                  "gridProperties": {"frozenRowCount": 1}},
                                   "fields": "gridProperties.frozenRowCount"}},
    ]
    if body:
        out += [fmt(cells(0, n, 1), "wrapStrategy", {"wrapStrategy": "CLIP"}),
                fmt(cells(V2_WRAP_COL, V2_WRAP_COL + 1, 1), "wrapStrategy", {"wrapStrategy": "WRAP"})]
    out += [
        fmt(cells(0, n, 0, 1), "wrapStrategy", {"wrapStrategy": "WRAP"}),
        fmt(cells(0, n, 0, 1), "textFormat.bold", {"textFormat": {"bold": True}}),
        fmt(cells(0, n), "verticalAlignment", {"verticalAlignment": "TOP"}),
    ]
    for c in (V2_TIME_COLS if body else ()):
        out.append(fmt(cells(c, c + 1, 1), "numberFormat",
                       {"numberFormat": {"type": "DATE_TIME", "pattern": V2_TIME_PATTERN}}))
    for c, px in enumerate(V2_WIDTHS):
        out.append({"updateDimensionProperties": {
            "range": {"sheetId": sheet_id, "dimension": "COLUMNS",
                      "startIndex": c, "endIndex": c + 1},
            "properties": {"pixelSize": px}, "fields": "pixelSize"}})
    return out


class V2Sheet:
    """The Sheets API calls of one whole-tab write (one workbook, the service's account)."""

    def __init__(self, spreadsheet_id, token=None, session=requests):
        self.sid = spreadsheet_id
        self.http = session
        self.token = token

    def _call(self, method, url, **kw):
        if self.token is None:
            self.token = _sheets_token()
        r = self.http.request(method, url, headers={"Authorization": f"Bearer {self.token}"},
                              timeout=90, **kw)
        if r.status_code in (401, 403, 404):
            raise V2SheetError(
                f"Sheets API {r.status_code} on the testimonial workbook: the service's "
                f"account must be an editor of it ({r.text[:300]})")
        r.raise_for_status()
        return r.json() if r.content else {}

    def tabs(self):
        meta = self._call("GET", f"{_SHEETS}/{self.sid}",
                          params={"fields": "sheets(properties(sheetId,title,gridProperties))"})
        return {s["properties"]["title"]: s["properties"] for s in meta.get("sheets", [])}

    def batch(self, reqs):
        return self._call("POST", f"{_SHEETS}/{self.sid}:batchUpdate", json={"requests": reqs})

    def put(self, rng, values):
        return self._call("PUT", f"{_SHEETS}/{self.sid}/values/{requests.utils.quote(rng)}",
                          params={"valueInputOption": "RAW"},
                          json={"range": rng, "majorDimension": "ROWS", "values": values})

    def clear(self, rng):
        return self._call("POST", f"{_SHEETS}/{self.sid}/values/{requests.utils.quote(rng)}:clear",
                          json={})

    def get(self, rng):
        """Cell values as stored: numbers as numbers, date-times as serial numbers."""
        res = self._call("GET", f"{_SHEETS}/{self.sid}/values/{requests.utils.quote(rng)}",
                         params={"valueRenderOption": "UNFORMATTED_VALUE",
                                 "dateTimeRenderOption": "SERIAL_NUMBER",
                                 "majorDimension": "ROWS"})
        return res.get("values") or []

    def put_many(self, data):
        """[(range, values)] in one call, RAW."""
        return self._call("POST", f"{_SHEETS}/{self.sid}/values:batchUpdate",
                          json={"valueInputOption": "RAW",
                                "data": [{"range": r, "majorDimension": "ROWS", "values": v}
                                         for r, v in data]})


_UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.I)
V2_SAMPLE_PREFIX = "SAMPLE ROW"
V2_TAP_COLS = (8, 9, 10)  # Link taps, First tap, Last tap


def _v2_kind(cells):
    """person / sample / blank / other (a row typed by hand) of one tab row."""
    first = str(cells[0]).strip() if cells else ""
    if _UUID_RE.match(first):
        return "person"
    if first.upper().startswith(V2_SAMPLE_PREFIX):
        return "sample"
    if not any(str(c).strip() for c in (cells or [])):
        return "blank"
    return "other"


def v2_plan(existing, rows, taps):
    """What one pass writes, given the tab's rows 2 onward as they stand (`existing`,
    A:K), the people TextIt still returns (`rows`, in order) and every known tap.

    A row once written stays: a person on the tab is rebuilt from live data when
    TextIt still returns them, and otherwise keeps the row exactly as it stands
    (only its taps refreshed, when the taps table has them). Rows are never moved:
    new people go after the last person on the tab; when rows typed by hand sit
    where they would go, that many rows are inserted first so the typed rows move
    down untouched. The framework's sample row is cleared. Nothing else is cleared.

    Returns {"insert": (row, count) or None, "writes": [(row, first col, cells)],
    "clears": [row], "people_end": last person row, counts}."""
    live = {r["UUID"]: r for r in rows}
    kinds = [_v2_kind(c) for c in existing]
    person_rows = [i + 2 for i, k in enumerate(kinds) if k == "person"]
    on_tab = {str(existing[r - 2][0]).strip() for r in person_rows}
    last = max(person_rows) if person_rows else 1
    new = [r for r in rows if r["UUID"] not in on_tab]
    start, k = last + 1, len(new)

    def kind_at(row):
        i = row - 2
        return kinds[i] if 0 <= i < len(kinds) else "blank"

    insert = None
    if k and any(kind_at(r) == "other" for r in range(start, start + k)):
        insert = (start, k)

    writes, kept, rebuilt, taps_refreshed = [], 0, 0, 0
    for r in person_rows:
        uuid = str(existing[r - 2][0]).strip()
        if uuid in live:
            writes.append((r, 0, v2_cells(live[uuid])))
            rebuilt += 1
        else:
            kept += 1
            if uuid in taps:
                count, first, latest = taps[uuid]
                writes.append((r, V2_TAP_COLS[0], [int(count or 0), v2_serial(first), v2_serial(latest)]))
                taps_refreshed += 1
    for j, row in enumerate(new):
        writes.append((start + j, 0, v2_cells(row)))
    shift = insert[1] if insert else 0
    written_new = set(range(start, start + k))
    clears = []
    for i, kind in enumerate(kinds):
        if kind != "sample":
            continue
        r = i + 2
        r2 = r + shift if r >= start else r
        if r2 not in written_new:
            clears.append(r2)
    people_end = start + k - 1 if k else last
    if kept + rebuilt != len(person_rows):  # every person on the tab is written or kept
        raise RuntimeError("v2 log: a pass would write fewer people than the tab holds")
    return {"insert": insert, "writes": writes, "clears": clears, "people_end": people_end,
            "kept": kept, "rebuilt": rebuilt, "new": k, "taps_refreshed": taps_refreshed,
            "people": len(person_rows) + k}


def _v2_ranges(tab, writes):
    """Writes as A1 ranges, consecutive whole rows joined into one range."""
    out = []
    for row, col, cells in sorted(writes, key=lambda w: (w[1], w[0])):
        if out and out[-1][0] == (col, len(cells)) and out[-1][2] == row - 1:
            out[-1][3].append(cells)
            out[-1][2] = row
        else:
            out.append([(col, len(cells)), row, row, [cells]])
    return [(f"{tab}!{_col_letter(c + 1)}{r1}:{_col_letter(c + n)}{r2}", vals)
            for (c, n), r1, r2, vals in out]


def _col_letter(n):
    s = ""
    while n:
        n, rem = divmod(n - 1, 26)
        s = chr(65 + rem) + s
    return s


def write_v2_tab(sheet, title, rows, taps=None):
    """Write one pass: the heading row, every person (rebuilt, kept or new) and the
    formats of A-K over the heading and the people. Creates the tab when it does not
    exist; never touches another tab, a column past K, or a row that is not a person,
    the heading or the framework's sample row."""
    n_cols = len(V2_HEADERS)
    tabs = sheet.tabs()
    tab = _a1_tab(title)
    if title not in tabs:
        reply = sheet.batch([{"addSheet": {"properties": {
            "title": title,
            "gridProperties": {"rowCount": len(rows) + 101, "columnCount": n_cols,
                               "frozenRowCount": 1}}}}])
        sheet_id = reply["replies"][0]["addSheet"]["properties"]["sheetId"]
        have_rows, have_cols, existing, created = len(rows) + 101, n_cols, [], True
    else:
        props = tabs[title]
        sheet_id = props["sheetId"]
        grid = props.get("gridProperties", {})
        have_rows, have_cols = grid.get("rowCount", 0), grid.get("columnCount", 0)
        existing = [list(r) + [""] * (n_cols - len(r)) for r in sheet.get(f"{tab}!A2:K")]
        created = False
    plan = v2_plan(existing, rows, taps or {})
    reqs = []
    if plan["insert"]:
        at, count = plan["insert"]
        reqs.append({"insertDimension": {"range": {"sheetId": sheet_id, "dimension": "ROWS",
                                                   "startIndex": at - 1, "endIndex": at - 1 + count},
                                         "inheritFromBefore": True}})
        have_rows += count
    need_rows = max(plan["people_end"], len(existing) + 1 + (plan["insert"] or (0, 0))[1]) + 100
    grid_rows, grid_cols = max(have_rows, need_rows), max(have_cols, n_cols)
    if (grid_rows, grid_cols) != (have_rows, have_cols):
        reqs.append({"updateSheetProperties": {
            "properties": {"sheetId": sheet_id,
                           "gridProperties": {"rowCount": grid_rows, "columnCount": grid_cols}},
            "fields": "gridProperties.rowCount,gridProperties.columnCount"}})
    reqs += v2_format_requests(sheet_id, plan["people_end"])
    sheet.batch(reqs)
    data = [(f"{tab}!A1:K1", [list(V2_HEADERS)])] + _v2_ranges(tab, plan["writes"])
    sheet.put_many(data)
    for r in plan["clears"]:
        sheet.clear(f"{tab}!A{r}:K{r}")
    return {"created": created, **{k: plan[k] for k in ("kept", "rebuilt", "new", "taps_refreshed",
                                                       "people")},
            "rows_inserted": plan["insert"][1] if plan["insert"] else 0}


def run_testimonial_v2(dry_run=False, sheet=None, sleep=time.sleep):
    """Build the V2 log and write it. {} when not configured, so /run is unchanged
    where this is not deployed. dry_run: rows TextIt still returns, no sheet call."""
    if not _v2_configured():
        return {}
    rows, stats, taps = build_v2(sleep=sleep)
    if dry_run:
        stats["testimonial_v2_preview"] = [v2_display(r) for r in rows]
        return stats
    sheet = sheet or V2Sheet(TESTIMONIAL_SHEET_ID)
    res = write_v2_tab(sheet, TESTIMONIAL_V2_TAB, rows, taps)
    stats["testimonial_v2_tab_created"] = res["created"]
    for k in ("people", "kept", "rebuilt", "new", "taps_refreshed", "rows_inserted"):
        stats[f"testimonial_v2_{k}"] = res[k]
    return stats


# ================================================================================


# ======================================================= ACMF SURVEY ANSWER LOG
# Self-contained module: one row per contact who received either ACMF follow-up
# survey flow ("Declined" and "No Response"), written to its own tab of the referral-log
# workbook (SHEET_ID). Own reads, own row builder, own writes; it touches no
# other tab. Optional: when its three env vars are unset the pass is skipped.
#
# Every answer and every path is captured ("too much info rather than not enough");
# the tab shows 14 readable columns and the rest of the run sits in `details`:
# timing, the number
# question (with any rejected replies), the random message variant, the
# free-text answer and what the inbound catch-all did with it (classifier
# bucket, humble line, crisis numbers, triage review, counselor determination),
# the yes/no question (with the re-referral it starts), the 6-hour reminder,
# the closing message, replies after the run ended, and the full step trail.
#
# HOW NODES ARE IDENTIFIED. No node uuid is hard-coded. Both flow definitions
# are read live (definitions.json, dependencies=none) on every call and each
# node's role is derived from its shape:
#   - waits:          routers with a message wait, named by their result key
#   - humble re-prompt: the message on a wait's "Other" branch that loops back
#                     into the same wait
#   - window check:   a router whose operand calls format_datetime; its exit to
#                     a message node is the reminder, its exit to a wait is a
#                     hold (out of the daytime window, back to waiting)
#   - re-referral:    the Enter-a-Flow node on the yes/no wait's "yes" branch
# so editing message text or moving nodes in TextIt does not break the log.
#
# Result keys (runs.json snake_cases the flow's result names) are per flow and
# were verified against the live definitions; the number question is
# `result_2` in both flows.
#
# WHY messages.json AS WELL AS runs.json. A run's `values` keep only the LAST
# answer per wait (a humble re-prompt overwrites the rejected reply), and runs
# carry no message text. Rejected replies, the first-reply time, the messages
# the flow sent, what the catch-all sent and replies after the run ended come
# from the contact's messages, scoped client-side (messages.json has no `flow`
# filter). The catch-all, crisis-numbers, triage and request-call activity come
# from the contact's other runs in the same window.
#
# WRITES. The tab is read once; rows are upserted keyed on `uuid` (the contact) — a
# new contact is appended, a changed row is updated in place, an unchanged row is
# not written. A contact's latest survey run is the row; earlier runs are named in
# `details`. One write per row, paced WRITE_PACE_SEC. Before any write the header
# row is checked: a missing column stops the pass and names every missing one.

ACMF_DECLINED_FLOW = os.environ.get("ACMF_DECLINED_FLOW")
ACMF_NR_FLOW = os.environ.get("ACMF_NR_FLOW")
ACMF_SURVEY_TAB = os.environ.get("ACMF_SURVEY_TAB")

ACMF_RUN_FIELDS = [
    "run uuid", "uuid", "name", "survey", "started", "first reply at", "ended",
    "minutes to first reply", "how it ended", "interrupted by", "messages sent",
    "q1 reply", "q1 choice", "q1 choice meaning", "q1 answered at",
    "q1 rejected replies", "message variant", "free-text question",
    "free-text answer", "free-text answered at", "catch-all category",
    "humble line sent", "crisis numbers sent", "triage started",
    "counselor determination", "determination at", "yes/no question",
    "yes/no reply", "yes/no answer", "yes/no rejected replies",
    "yes/no answered at", "re-referral step", "ACMF form result",
    "Referrals sheet result", "reminder sent", "reminder after",
    "reminder sent at", "window holds", "closing message", "replies after end",
    "step trail",
]
# The tab's 14 columns, A to N (Logan, 2026-10-14: the 41-field row was too much for
# the program lead to read). Every other field of ACMF_RUN_FIELDS goes into
# `details`, one "label: value" per line.
ACMF_SURVEY_COLUMNS = [
    "name", "uuid", "survey", "sent", "status", "option chosen", "message shown",
    "their words", "triage", "wants follow-up", "re-referred", "reminder",
    "replied after survey", "details",
]
ACMF_DETAIL_FIELDS = [
    "run uuid", "started", "first reply at", "ended", "minutes to first reply",
    "how it ended", "interrupted by", "messages sent", "q1 reply", "q1 answered at",
    "q1 rejected replies", "free-text question", "free-text answered at",
    "catch-all category", "humble line sent", "crisis numbers sent", "triage started",
    "yes/no question", "yes/no reply", "yes/no rejected replies", "yes/no answered at",
    "re-referral step", "ACMF form result", "Referrals sheet result",
    "reminder sent at", "window holds", "closing message", "step trail",
]
ACMF_DETAILS_MAX = 45000
# One row per contact: the tab has no run column, so rows are keyed on `uuid` and a
# contact's latest survey run is the row; any earlier run is named in `details`.
ACMF_KEY_COL = "uuid"
ACMF_REPLIES_AFTER_DAYS = 3
ACMF_JOIN = " | "


def _acmf_flow_configs():
    """(flow uuid, survey label, q1 key, yes/no key, free-text keys, variant key)
    for each configured flow. Free-text keys are in the order of the q1 options
    that lead to them."""
    out = []
    if ACMF_DECLINED_FLOW:
        out.append((ACMF_DECLINED_FLOW, "Declined", "result_2", "result_6",
                    ["result_3", "result_4", "result_5"], "message_variant"))
    if ACMF_NR_FLOW:
        out.append((ACMF_NR_FLOW, "No Response", "result_2", "result_5",
                    ["result_3", "result_4"], None))
    return out


def _acmf_configured():
    return bool(ACMF_SURVEY_TAB and (ACMF_DECLINED_FLOW or ACMF_NR_FLOW))


# ---------------------------------------------------------------- time helpers
def _parse_iso(s):
    """TextIt ISO timestamp -> aware datetime, or None. Comparisons go through
    datetimes, never strings: TextIt mixes precisions ('...58Z', '...58.123Z')."""
    if not s:
        return None
    try:
        return datetime.fromisoformat(str(s).replace("Z", "+00:00"))
    except ValueError:
        return None


def _et_short(iso_utc):
    """'MM-DD HH:MM' Eastern, for the step trail."""
    dt = _parse_iso(iso_utc)
    return dt.astimezone(_ET).strftime("%m-%d %H:%M") if dt else ""


def _result_key(name):
    """A flow's result name as runs.json keys it ('Result 2' -> 'result_2')."""
    return re.sub(r"[^a-z0-9]+", "_", (name or "").strip().lower()).strip("_")


def _first_words(text, n=8):
    words = (text or "").split()
    return " ".join(words[:n]) + ("…" if len(words) > n else "")


# ---------------------------------------------------------------- reads
def fetch_flow_definition(flow_uuid):
    """The live definition of exactly this flow (dependencies=none, matched on
    uuid — never flows[0], which can be a dependency)."""
    data = _textit_get(f"{TEXTIT_BASE}/definitions.json",
                       params={"flow": flow_uuid, "dependencies": "none"})
    for fl in data.get("flows", []):
        if fl.get("uuid") == flow_uuid:
            return fl
    raise RuntimeError(f"definition for flow {flow_uuid} not returned")


def _iter_pages(path, params):
    url = f"{TEXTIT_BASE}/{path}"
    pages = 0
    while url:
        pages += 1
        if pages > PAGE_CEILING:
            log.warning("page ceiling %s hit for %s %s", PAGE_CEILING, path, params)
            break
        data = _textit_get(url, params=params)
        for item in data.get("results", []):
            yield item
        url = data.get("next")
        params = None


def contact_activity(contact_uuid, since_iso):
    """A contact's messages and runs from `since_iso` on (both endpoints filter
    `after`), oldest-first."""
    msgs = list(_iter_pages("messages.json",
                            {"contact": contact_uuid, "after": since_iso}))
    runs = list(_iter_pages("runs.json",
                            {"contact": contact_uuid, "after": since_iso}))
    epoch = datetime.min.replace(tzinfo=timezone.utc)
    msgs.sort(key=lambda m: _parse_iso(m.get("created_on")) or epoch)
    runs.sort(key=lambda r: _parse_iso(r.get("created_on")) or epoch)
    return msgs, runs


# ---------------------------------------------------------------- flow shape
def flow_shape(definition):
    """Derive every node role the row builder needs from a live definition."""
    nodes = {n["uuid"]: n for n in definition.get("nodes", [])}
    shape = {
        "nodes": nodes,
        "msg_text": {},       # node -> message text
        "waits": {},          # node -> result key
        "wait_by_key": {},    # result key -> node
        "humble": {},         # humble node -> the wait it loops back to
        "window": set(),      # window-check router nodes
        "reminder": set(),    # message nodes reached from a window check
        "enter": {},          # node -> (flow uuid, flow name)
        "rereferral": None,   # enter node on the yes/no "yes" branch
        "kind": {},           # node -> short label for the step trail
    }
    for uid, n in nodes.items():
        for a in n.get("actions", []):
            t = a.get("type")
            if t == "send_msg":
                shape["msg_text"][uid] = a.get("text", "")
            elif t == "enter_flow":
                fl = a.get("flow") or {}
                shape["enter"][uid] = (fl.get("uuid"), fl.get("name", ""))
        r = n.get("router") or {}
        if r.get("wait") and r.get("result_name"):
            key = _result_key(r["result_name"])
            shape["waits"][uid] = key
            shape["wait_by_key"][key] = uid
        if "format_datetime" in (r.get("operand") or "") and not r.get("wait"):
            shape["window"].add(uid)

    def dest(node, exit_uuid):
        for e in node.get("exits", []):
            if e.get("uuid") == exit_uuid:
                return e.get("destination_uuid")
        return None

    for uid in shape["waits"]:
        r = nodes[uid]["router"]
        for c in r.get("categories", []):
            d = dest(nodes[uid], c.get("exit_uuid"))
            if c.get("name") == "Other" and d in shape["msg_text"]:
                back = [e.get("destination_uuid") for e in nodes[d].get("exits", [])]
                if uid in back:
                    shape["humble"][d] = uid
    for uid in shape["window"]:
        for e in nodes[uid].get("exits", []):
            d = e.get("destination_uuid")
            if d in shape["msg_text"]:
                shape["reminder"].add(d)
    return shape


def _yesno_branch_enter(shape, yesno_key):
    """The Enter-a-Flow node on the yes/no wait's 'yes' branch (the re-referral)."""
    wnode = shape["wait_by_key"].get(yesno_key)
    if not wnode:
        return None
    n = shape["nodes"][wnode]
    for c in n["router"].get("categories", []):
        if (c.get("name") or "").strip().lower() == "yes":
            for e in n.get("exits", []):
                if e.get("uuid") == c.get("exit_uuid"):
                    d = e.get("destination_uuid")
                    return d if d in shape["enter"] else None
    return None


def _node_label(shape, uid, cfg):
    _, _, q1_key, yesno_key, ft_keys, _ = cfg
    n = shape["nodes"].get(uid) or {}
    if uid in shape["waits"]:
        k = shape["waits"][uid]
        if k == q1_key:
            return "q1 wait"
        if k == yesno_key:
            return "yes/no wait"
        if k in ft_keys:
            return f"free-text wait ({k})"
        return f"wait ({k})"
    if uid in shape["humble"]:
        return "humble re-prompt"
    if uid in shape["reminder"]:
        return "reminder"
    if uid in shape["window"]:
        return "window check"
    if uid in shape["enter"]:
        return "enter " + shape["enter"][uid][1]
    if uid in shape["msg_text"]:
        return 'msg "' + _first_words(shape["msg_text"][uid], 6) + '"'
    r = n.get("router") or {}
    if r.get("type") == "random":
        return "random split"
    for a in n.get("actions", []):
        if a.get("type") == "set_contact_field":
            key = (a.get("field") or {}).get("key", "")
            val = a.get("value")
            return f"{key}={val}" if val else f"{key} cleared"
    return uid[:8]


def choice_meanings(text):
    """{'1': 'I found other support', ...} from the number question's message."""
    out = {}
    for line in (text or "").splitlines():
        m = re.match(r"\s*(\d+)\)\s*(.+?)\s*$", line)
        if m:
            out[m.group(1)] = m.group(2)
    return out


# ---------------------------------------------------------------- row builder
def _value(values, key, field="value"):
    return ((values.get(key) or {}).get(field) or "")


def _answered(values, key):
    """A wait's result only counts as an answer when its category is a real one
    (not the timeout's 'No Response', not a still-pending 'Other')."""
    cat = _value(values, key, "category")
    return bool(cat) and cat not in ("No Response", "Other")


def _rejected(flow_msgs, after_dt, before_dt, selection):
    """Incoming replies to this flow in (after_dt, before_dt) that are not the
    accepted selection — the replies a humble re-prompt turned away. The
    selection text is dropped explicitly because a message is stamped on
    receipt, a fraction before the result time that bounds the window."""
    sel = (selection or "").strip()
    out = []
    for m in flow_msgs:
        if m["_dir"] != "in":
            continue
        dt = m["_dt"]
        if after_dt and dt and dt <= after_dt:
            continue
        if before_dt and dt and dt >= before_dt:
            continue
        t = (m.get("text") or "").strip()
        if not t or (sel and t == sel):
            continue
        if not out or out[-1] != t:
            out.append(t)
    return ACMF_JOIN.join(out)


def _dir(m):
    d = (m.get("direction") or "").lower()
    return "in" if d in ("in", "incoming") else "out"


def acmf_survey_row(run, cfg, shape, msgs, other_runs, now=None):
    """Build the full row for one survey run. `msgs` / `other_runs` are the
    contact's messages and runs since shortly before the run started."""
    flow_uuid, label, q1_key, yesno_key, ft_keys, variant_key = cfg
    now = now or datetime.now(timezone.utc)
    values = run.get("values") or {}
    contact = run.get("contact") or {}
    path = run.get("path") or []
    path_nodes = [p.get("node") for p in path]
    created_dt = _parse_iso(run.get("created_on"))
    exited_dt = _parse_iso(run.get("exited_on"))
    end_dt = exited_dt or now

    for m in msgs:
        m["_dt"] = _parse_iso(m.get("created_on"))
        m["_dir"] = _dir(m)
    flow_msgs = [m for m in msgs
                 if ((m.get("flow") or {}).get("uuid")) == flow_uuid
                 and m["_dt"] and created_dt and m["_dt"] >= created_dt
                 and m["_dt"] <= end_dt]
    first_in = next((m for m in flow_msgs if m["_dir"] == "in"), None)

    row = {c: "" for c in ACMF_RUN_FIELDS}
    row["_q1 timed out"] = False
    row["_reminder after kind"] = ""
    row["_started utc"] = run.get("created_on") or ""
    row["run uuid"] = run.get("uuid", "")
    row["uuid"] = contact.get("uuid", "")
    row["name"] = contact.get("name") or ""
    row["survey"] = label
    row["started"] = _to_et(run.get("created_on"))
    row["ended"] = _to_et(run.get("exited_on")) if run.get("exited_on") else ""
    row["how it ended"] = run.get("exit_type") or "waiting"
    row["messages sent"] = str(sum(1 for m in flow_msgs if m["_dir"] == "out"))
    if first_in:
        row["first reply at"] = _to_et(first_in.get("created_on"))
        if created_dt:
            row["minutes to first reply"] = (
                f"{(first_in['_dt'] - created_dt).total_seconds() / 60:.1f}")

    if row["how it ended"] == "interrupted" and exited_dt:
        nxt = [r for r in other_runs
               if ((r.get("flow") or {}).get("uuid")) != flow_uuid
               and _parse_iso(r.get("created_on"))
               and _parse_iso(r.get("created_on")) >= exited_dt - timedelta(seconds=5)]
        if nxt:
            row["interrupted by"] = (nxt[0].get("flow") or {}).get("name", "")

    # --- q1, the number question
    meanings = choice_meanings(shape["msg_text"].get(path_nodes[0], "")) if path_nodes else {}
    q1_cat = _value(values, q1_key, "category")
    q1_dt = _parse_iso(_value(values, q1_key, "time"))
    if _answered(values, q1_key):
        row["q1 reply"] = _value(values, q1_key)
        row["q1 choice"] = q1_cat
        row["q1 choice meaning"] = meanings.get(q1_cat, "")
        row["q1 answered at"] = _to_et(_value(values, q1_key, "time"))
    elif q1_cat == "Other":
        row["q1 reply"] = _value(values, q1_key)
    q1_wait = shape["wait_by_key"].get(q1_key)
    if not _answered(values, q1_key):
        row["_q1 timed out"] = q1_cat == "No Response" or any(
            n == q1_wait and i + 1 < len(path_nodes) and path_nodes[i + 1] in shape["window"]
            for i, n in enumerate(path_nodes))
    q1_humble = [h for h, w in shape["humble"].items() if w == q1_wait]
    if any(h in path_nodes for h in q1_humble):
        before = q1_dt if _answered(values, q1_key) else None
        row["q1 rejected replies"] = _rejected(
            flow_msgs, None, before,
            _value(values, q1_key) if _answered(values, q1_key) else "")

    if variant_key:
        row["message variant"] = _value(values, variant_key, "category")

    # --- free text (at most one per run: one per q1 option)
    for k in ft_keys:
        wnode = shape["wait_by_key"].get(k)
        if wnode not in path_nodes:
            continue
        idx = path_nodes.index(wnode)
        q = next((path_nodes[i] for i in range(idx - 1, -1, -1)
                  if path_nodes[i] in shape["msg_text"]
                  and path_nodes[i] not in shape["humble"]), None)
        row["free-text question"] = shape["msg_text"].get(q, "") if q else ""
        if _value(values, k):
            row["free-text answer"] = _value(values, k)
            row["free-text answered at"] = _to_et(_value(values, k, "time"))
            _catch_all(row, run, values, k, shape, path, msgs, other_runs, flow_uuid)
        break

    # --- yes/no
    yn_wait = shape["wait_by_key"].get(yesno_key)
    if yn_wait in path_nodes:
        idx = path_nodes.index(yn_wait)
        q = next((path_nodes[i] for i in range(idx - 1, -1, -1)
                  if path_nodes[i] in shape["msg_text"]
                  and path_nodes[i] not in shape["humble"]), None)
        row["yes/no question"] = shape["msg_text"].get(q, "") if q else ""
        yn_cat = _value(values, yesno_key, "category")
        if _answered(values, yesno_key):
            row["yes/no reply"] = _value(values, yesno_key)
            row["yes/no answer"] = yn_cat.strip().capitalize()
            row["yes/no answered at"] = _to_et(_value(values, yesno_key, "time"))
        else:
            row["yes/no reply"] = _value(values, yesno_key) if yn_cat == "Other" else ""
            row["yes/no answer"] = "no response"
        yn_humble = [h for h, w in shape["humble"].items() if w == yn_wait]
        if any(h in path_nodes for h in yn_humble):
            yn_dt = _parse_iso(_value(values, yesno_key, "time"))
            row["yes/no rejected replies"] = _rejected(
                flow_msgs, q1_dt if _answered(values, q1_key) else None,
                yn_dt if _answered(values, yesno_key) else None,
                _value(values, yesno_key) if _answered(values, yesno_key) else "")

    # --- re-referral (the request-call step on "yes")
    rr = _yesno_branch_enter(shape, yesno_key)
    if rr and rr in path_nodes:
        t = _parse_iso(path[path_nodes.index(rr)].get("time"))
        child_flow = shape["enter"][rr][0]
        child = next((r for r in other_runs
                      if ((r.get("flow") or {}).get("uuid")) == child_flow
                      and t and _parse_iso(r.get("created_on"))
                      and abs((_parse_iso(r.get("created_on")) - t).total_seconds()) <= 120),
                     None)
        if child:
            row["re-referral step"] = child.get("exit_type") or "running"
            cv = child.get("values") or {}
            for col, key in (("ACMF form result", "acmf_submission"),
                             ("Referrals sheet result", "sheet_log")):
                if cv.get(key):
                    cat = cv[key].get("category") or ""
                    val = cv[key].get("value") or ""
                    row[col] = f"{cat} ({val})" if val else cat
        else:
            row["re-referral step"] = "entered (child run not found)"

    # --- reminder and window holds
    holds = 0
    for i, n in enumerate(path_nodes):
        if n in shape["window"]:
            nxt = path_nodes[i + 1] if i + 1 < len(path_nodes) else None
            if nxt in shape["waits"]:
                holds += 1
        if n in shape["reminder"]:
            row["reminder sent"] = "yes"
            row["reminder sent at"] = _to_et(path[i].get("time"))
            w = next((path_nodes[j] for j in range(i - 1, -1, -1)
                      if path_nodes[j] in shape["waits"]), None)
            row["reminder after"] = _node_label(shape, w, cfg) if w else ""
            wk = shape["waits"].get(w, "")
            row["_reminder after kind"] = (
                "the number question" if wk == q1_key else
                "the yes/no question" if wk == yesno_key else
                "the free-text question" if wk in ft_keys else "")
    if not row["reminder sent"]:
        row["reminder sent"] = "no"
    row["window holds"] = str(holds)

    # --- ending
    last_msg = next((n for n in reversed(path_nodes) if n in shape["msg_text"]), None)
    if run.get("exit_type") and last_msg:
        row["closing message"] = _first_words(shape["msg_text"][last_msg])
    if exited_dt:
        horizon = exited_dt + timedelta(days=ACMF_REPLIES_AFTER_DAYS)
        after = [(m.get("text") or "").strip() for m in msgs
                 if m["_dir"] == "in" and m["_dt"]
                 and exited_dt < m["_dt"] <= horizon and (m.get("text") or "").strip()]
        row["replies after end"] = ACMF_JOIN.join(after)
    row["step trail"] = " › ".join(
        f"{_et_short(p.get('time'))} {_node_label(shape, p.get('node'), cfg)}"
        for p in path)
    return row


def _catch_all(row, run, values, key, shape, path, msgs, other_runs, flow_uuid):
    """What the inbound catch-all did with a free-text answer. The survey enters
    it as a subflow right after the answer; its runs and messages fall between
    the answer and the survey's next step after the Enter-a-Flow node."""
    path_nodes = [p.get("node") for p in path]
    wnode = shape["wait_by_key"].get(key)
    i = path_nodes.index(wnode)
    enter_i = next((j for j in range(i + 1, len(path_nodes))
                    if path_nodes[j] in shape["enter"]), None)
    start = _parse_iso(_value(values, key, "time"))
    if enter_i is None or not start:
        row["catch-all category"] = "not entered"
        return
    end_i = enter_i + 1
    end = _parse_iso(path[end_i].get("time")) if end_i < len(path) else None
    lo = start - timedelta(seconds=2)
    hi = (end or datetime.now(timezone.utc)) + timedelta(seconds=2)

    window_runs = [r for r in other_runs
                   if _parse_iso(r.get("created_on"))
                   and lo <= _parse_iso(r.get("created_on")) <= hi]
    umf = next((r for r in window_runs if "bucket" in (r.get("values") or {})
                or ((r.get("values") or {}).get("referring_flow_id") or {}).get("value")
                == flow_uuid and "message_id" in (r.get("values") or {})), None)
    umf_flow = ((umf or {}).get("flow") or {}).get("uuid")
    uv = (umf or {}).get("values") or {}
    row["catch-all category"] = (uv.get("bucket") or {}).get("value") or (
        "not classified" if umf else "catch-all run not found")

    window_out = [m for m in msgs if m["_dir"] == "out" and m["_dt"]
                  and lo <= m["_dt"] <= hi
                  and ((m.get("flow") or {}).get("uuid")) != flow_uuid]
    row["humble line sent"] = "yes" if any(
        ((m.get("flow") or {}).get("uuid")) == umf_flow
        and "humble chatbot" in (m.get("text") or "").lower()
        for m in window_out) else "no"
    row["crisis numbers sent"] = "yes" if any(
        ((m.get("flow") or {}).get("uuid")) != umf_flow
        and "988" in (m.get("text") or "")
        for m in window_out) else "no"
    row["triage started"] = "yes" if any(
        "triagerequestid" in (r.get("values") or {}) for r in window_runs) else "no"

    msg_id = (uv.get("message_id") or {}).get("value")
    if msg_id:
        det = [r for r in other_runs
               if ((r.get("values") or {}).get("message_id") or {}).get("value") == msg_id
               and "determination" in (r.get("values") or {})]
        if det:
            d = det[-1]
            row["counselor determination"] = d["values"]["determination"].get("value", "")
            row["determination at"] = _to_et(d.get("created_on"))


# ---------------------------------------------------------------- the tab's row
def _form_ok(result):
    """'Success (200)' -> True when the code in brackets is 2xx."""
    m = re.search(r"\((\d{3})\)\s*$", result or "")
    return bool(m) and m.group(1).startswith("2")


def acmf_details(full, other_runs=()):
    """Every field not given its own column, one 'label: value' per line, empty
    ones omitted, under ACMF_DETAILS_MAX characters — the step trail is cut
    first, and the cell says so."""
    lines = [f"{f}: {full.get(f)}" for f in ACMF_DETAIL_FIELDS
             if f != "step trail" and str(full.get(f, "") or "").strip()]
    if other_runs:
        lines.append("other survey runs: " + "; ".join(other_runs))
    trail = str(full.get("step trail", "") or "")
    head = "\n".join(lines)
    if not trail:
        return head
    line = f"step trail: {trail}"
    room = ACMF_DETAILS_MAX - len(head) - 1
    if len(line) > room:
        steps = trail.split(" › ")
        kept = []
        for st in steps:
            note = (f"step trail (cut to fit the cell: first {len(kept) + 1} of "
                    f"{len(steps)} steps): ")
            if len(note) + len(" › ".join(kept + [st])) > room:
                break
            kept.append(st)
        line = (f"step trail (cut to fit the cell: first {len(kept)} of {len(steps)} "
                f"steps): " + " › ".join(kept))
    return (head + "\n" + line) if head else line


def acmf_sheet_row(full, other_runs=()):
    """The 14-column row from the full field set acmf_survey_row() builds."""
    ended = full.get("how it ended")
    if ended == "waiting":
        status = "Waiting"
    elif ended == "interrupted":
        status = ("Cut short by " + full["interrupted by"]) if full.get("interrupted by") \
            else "Cut short"
    elif ended == "expired":
        status = "Expired"
    elif full.get("reminder sent") == "yes":
        status = "No reply, reminder sent"
    else:
        status = "Answered"
    if full.get("q1 choice"):
        option = full["q1 choice"] + " – " + (full.get("q1 choice meaning") or "")
    elif full.get("_q1 timed out"):
        option = "No reply"
    else:
        option = ""
    triage = ""
    if full.get("counselor determination"):
        triage = full["counselor determination"] + (
            ", " + full["determination at"] if full.get("determination at") else "")
    rr = ""
    if full.get("re-referral step"):
        form = full.get("ACMF form result", "")
        if full["re-referral step"] == "completed" and _form_ok(form):
            rr = "sent to ACMF"
        else:
            rr = f"failed ({form or 'no form result'})"
    reminder = ""
    if full.get("reminder sent") == "yes":
        reminder = "after " + (full.get("_reminder after kind") or full.get("reminder after") or "")
    return {
        "name": full.get("name", ""),
        "uuid": full.get("uuid", ""),
        "survey": full.get("survey", ""),
        "sent": full.get("started", ""),
        "status": status,
        "option chosen": option,
        "message shown": full.get("message variant", ""),
        "their words": full.get("free-text answer", ""),
        "triage": triage,
        "wants follow-up": full.get("yes/no answer", ""),
        "re-referred": rr,
        "reminder": reminder,
        "replied after survey": full.get("replies after end", ""),
        "details": acmf_details(full, other_runs),
    }


def acmf_rows_by_contact(full_rows):
    """One tab row per contact: the latest run (by start), earlier runs named."""
    by = {}
    for r in full_rows:
        if r.get("uuid"):
            by.setdefault(r["uuid"], []).append(r)
    out = []
    for runs in by.values():
        runs.sort(key=lambda r: _parse_iso(r.get("_started utc")) or
                  datetime.min.replace(tzinfo=timezone.utc))
        latest = runs[-1]
        others = [f"{r['survey']} run {r['run uuid']} started {r['started']}"
                  for r in runs[:-1]]
        out.append(acmf_sheet_row(latest, others))
    return out


# ---------------------------------------------------------------- sheet side
def _acmf_sheet_post(route, body, allow_404=False):
    body = dict(body)
    body["password"] = SHEET_PASSWORD
    body["sheetid"] = SHEET_ID
    r = requests.post(f"{SHEET_SERVICE}/{route}", json=body, timeout=60)
    if allow_404 and r.status_code == 404:
        return None
    r.raise_for_status()
    return r.json()


def acmf_missing_headers():
    """Every expected column the tab's header row lacks. Read with /coordinates
    on row 1 (a fresh grid read, nocache), which matches header text the same
    way /write does (case-insensitive, trimmed) — so a column this reports as
    present is one /write will fill. /read cannot answer this on an empty tab."""
    coords = [{"sheet": ACMF_SURVEY_TAB, "column": c, "row": "_1",
               "result_name": f"h{i}"} for i, c in enumerate(ACMF_SURVEY_COLUMNS)]
    res = _acmf_sheet_post("coordinates", {"coordinates": coords, "nocache": True})
    return [c for i, c in enumerate(ACMF_SURVEY_COLUMNS) if f"h{i}" not in res]


def acmf_existing_rows():
    """One read of the tab -> {run uuid: {column: displayed value}}."""
    res = _acmf_sheet_post("read", {"tab": ACMF_SURVEY_TAB, "mode": "all"})
    out = {}
    for r in res.get("rows") or []:
        low = {str(k).strip().lower(): v for k, v in r.items()}
        key = str(low.get(ACMF_KEY_COL) or "").strip()
        if key:
            out[key] = {c: str(low.get(c.lower(), "") or "") for c in ACMF_SURVEY_COLUMNS}
    return out


def _sheet_safe(v):
    """Writes go in as USER_ENTERED, so a reply beginning with = + - @ would be
    taken as a formula. A leading apostrophe keeps it literal text."""
    v = "" if v is None else str(v)
    return "'" + v if v[:1] in ("=", "+", "-", "@") else v


_SHEET_DT_FORMATS = ("%Y-%m-%d %H:%M", "%Y-%m-%d %H:%M:%S",
                     "%m/%d/%Y %H:%M:%S", "%m/%d/%Y %H:%M")


def _norm_cell(v):
    """Compare what we would write with what the sheet displays: dates and
    numbers are re-rendered by Sheets, so compare them by value."""
    s = str(v or "").strip()
    if s.startswith("'"):
        s = s[1:]
    for f in _SHEET_DT_FORMATS:
        try:
            return datetime.strptime(s, f).strftime("%Y-%m-%d %H:%M")
        except ValueError:
            pass
    try:
        return repr(float(s))
    except ValueError:
        return s


def acmf_row_changed(row, existing):
    return any(_norm_cell(row.get(c, "")) != _norm_cell(existing.get(c, ""))
               for c in ACMF_SURVEY_COLUMNS)


def write_acmf_row(row, exists):
    data = {"tab": ACMF_SURVEY_TAB, "key": ACMF_KEY_COL}
    for c in ACMF_SURVEY_COLUMNS:
        data[c] = _sheet_safe(row.get(c, ""))
    if exists:
        res = _acmf_sheet_post("write", {**data, "newrow": "no"}, allow_404=True)
        if res is not None and res.get("matched", 0) > 0:
            return "updated"
    _acmf_sheet_post("write", {**data, "newrow": "yes"})
    return "inserted"


class AcmfHeaderError(RuntimeError):
    pass


def build_acmf_rows():
    """Read both flows and build the tab's rows (one per contact). Reads only —
    no sheet call."""
    full = []
    for cfg in _acmf_flow_configs():
        flow_uuid = cfg[0]
        shape = flow_shape(fetch_flow_definition(flow_uuid))
        for run in iter_runs(flow_uuid):  # no `after` — full pull, tiny cohort
            contact_uuid = (run.get("contact") or {}).get("uuid")
            created = _parse_iso(run.get("created_on"))
            if not contact_uuid or not created:
                continue
            since = (created - timedelta(minutes=1)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
            msgs, others = contact_activity(contact_uuid, since)
            full.append(acmf_survey_row(run, cfg, shape, msgs, others))
    return acmf_rows_by_contact(full)


def run_acmf_survey(dry_run=False):
    """Upsert one row per contact (latest survey run) into ACMF_SURVEY_TAB. Returns {} when not
    configured. dry_run builds the rows and returns them without any sheet call."""
    if not _acmf_configured():
        return {}
    if not dry_run:
        missing = acmf_missing_headers()
        if missing:
            raise AcmfHeaderError(
                f"tab '{ACMF_SURVEY_TAB}' is missing column(s): " + ", ".join(missing))
    rows = build_acmf_rows()
    if dry_run:
        return {"acmf_survey_rows": len(rows), "rows": rows}
    existing = acmf_existing_rows()
    stats = {"acmf_survey_rows": len(rows), "acmf_survey_inserted": 0,
             "acmf_survey_updated": 0, "acmf_survey_unchanged": 0}
    for row in rows:
        key = row[ACMF_KEY_COL]
        if key in existing and not acmf_row_changed(row, existing[key]):
            stats["acmf_survey_unchanged"] += 1
            continue
        outcome = write_acmf_row(row, key in existing)
        time.sleep(WRITE_PACE_SEC)
        stats["acmf_survey_" + outcome] += 1
    return stats



# ================================================================ ACMF queue (ITDO-556)
# Always-on ACMF Direct-Connect offer queue: finds eligible Arizona veterans, ranks
# them (High triage > Moderate triage > check-in rules, oldest first), holds to a
# daily total, and starts the offer flow (YELLOW_FLOW, the consolidated CONSOL
# flow) only at a moment that does not cut into another conversation. Also starts
# the YES follow-up flow N days after a Yes, once that referral reached ACMF.
# Self-contained and a no-op unless ACMF_QUEUE_GROUP is set; it starts nobody
# unless ACMF_QUEUE_LIVE=yes (otherwise every run is list-only and returns who it
# would start and why).
#
# Interrupt rules (ITDO-576's table, applied here before 576 exists as a field):
# a contact with an active run in a flow listed in ACMF_INTERRUPT_RULES may be
# started once that run has had no activity for the listed hours; an active run in
# any flow NOT listed means "not now" (576's default: not interruptible).
ACMF_QUEUE_GROUP = os.environ.get("ACMF_QUEUE_GROUP")      # smart group: subscribed AZ veterans
ACMF_QUEUE_LIVE = os.environ.get("ACMF_QUEUE_LIVE", "").strip().lower() == "yes"
ACMF_QUEUE_TZ = ZoneInfo(os.environ.get("ACMF_QUEUE_TZ", "America/Phoenix"))
ACMF_DAILY_CAP = int(os.environ.get("ACMF_DAILY_CAP", "12"))
ACMF_LOOKBACK_DAYS = int(os.environ.get("ACMF_LOOKBACK_DAYS", "30"))  # 0 = all time
ACMF_RUN_HOURS = os.environ.get("ACMF_RUN_HOURS", "9-16")  # local hours a run may start offers
ACMF_WEEKDAYS = os.environ.get("ACMF_WEEKDAYS", "0,1,2,3,4")  # Mon=0; days offers may start
ACMF_FOLLOWUP_WEEKDAYS = os.environ.get("ACMF_FOLLOWUP_WEEKDAYS", "0,1,2,3,4")  # days a YES follow-up may start
ACMF_YES_EXCLUDE_DAYS = int(os.environ.get("ACMF_YES_EXCLUDE_DAYS", "183"))  # a Yes is not offered again for 6 months
ACMF_NO_EXCLUDE_DAYS = int(os.environ.get("ACMF_NO_EXCLUDE_DAYS", "60"))     # a No is not offered again for 2 months
# YES follow-ups cover only offers the queue started: its first live run was 2026-12-01 17:00Z.
# Offers started by hand before that (e.g. 2026-11-24) are not followed up by the queue.
ACMF_FOLLOWUP_SINCE = os.environ.get("ACMF_FOLLOWUP_SINCE", "2026-12-01T17:00:00+00:00")
ACMF_TRIAGE_FLOW = os.environ.get("ACMF_TRIAGE_FLOW")      # Triage Determination flow (optional)
ACMF_INTERRUPT_RULES = os.environ.get("ACMF_INTERRUPT_RULES", "")  # "uuid:hours,uuid:hours"
ACMF_GUARD_HOURS = float(os.environ.get("ACMF_GUARD_HOURS", "2"))
ACMF_YES_AFTER_DAYS = int(os.environ.get("ACMF_YES_AFTER_DAYS", "5"))
ACMF_CHECKIN_EVERY_DAYS = int(os.environ.get("ACMF_CHECKIN_EVERY_DAYS", "7"))  # cycledate + N = next check-in
ACMF_PROVIDER = "ACMF"
# The queue's own record of ACMF offers and their answers: a BigQuery table that every run reads
# and brings up to date from TextIt's recent offer runs. People read the referral log; the queue
# does not (the sheet is read once, by POST /seed-acmf-offers, to carry in the July pilot, which
# TextIt no longer keeps).
ACMF_OFFER_TABLE = os.environ.get("ACMF_OFFER_TABLE", "early-alert-responses.OPS.acmf_offers")
# A run offers nobody if the record holds fewer offers than this. The record only grows, so
# fewer means it was never seeded or was emptied; offering then could re-offer people it holds back.
ACMF_OFFER_FLOOR = int(os.environ.get("ACMF_OFFER_FLOOR", "56"))

RANK_HIGH, RANK_MODERATE, RANK_CHECKIN = 1, 2, 3
_TRIAGE_RANK = {"high concern": RANK_HIGH, "highconcern": RANK_HIGH,
                "moderate concern": RANK_MODERATE, "moderateconcern": RANK_MODERATE}


def _acmf_hours():
    a, _, b = ACMF_RUN_HOURS.partition("-")
    return int(a), int(b or a)


def _acmf_weekdays(spec=None):
    spec = ACMF_WEEKDAYS if spec is None else spec
    return {int(x) for x in spec.split(",") if x.strip() != ""}


def _acmf_since(now):
    """Start of the lookback window, or None for all time (ACMF_LOOKBACK_DAYS <= 0)."""
    return None if ACMF_LOOKBACK_DAYS <= 0 else now - timedelta(days=ACMF_LOOKBACK_DAYS)


def acmf_interrupt_rules():
    """{flow_uuid: hours of no activity after which a run in it may be interrupted}."""
    rules = {}
    for part in ACMF_INTERRUPT_RULES.split(","):
        uid, _, hrs = part.strip().partition(":")
        if uid and hrs:
            rules[uid.strip()] = float(hrs)
    return rules


def _num(v):
    try:
        if v is None or str(v).strip() == "":
            return None
        return float(v)
    except (TypeError, ValueError):
        return None


def acmf_checkin_rule(fields, now):
    """The check-in route (the doc's "same as usual" rules), read from the contact's
    own fields: latest check-in 0; last three add to 9 or less; last two add to 4 or
    less; latest 3 or less. Only a latest check-in inside the lookback counts.
    Returns the rule name or None."""
    v = [_num(fields.get(f"recent_checkin_response_{i}")) for i in range(3)]
    t0 = _parse_iso(fields.get("recent_checkin_date_0"))
    if v[0] is None or t0 is None:
        return None
    since = _acmf_since(now)
    if since is not None and t0 < since:
        return None
    if v[0] == 0:
        return "checkin 0"
    if all(x is not None for x in v) and sum(v) <= 9:
        return "last 3 add to 9 or less"
    if v[1] is not None and v[0] + v[1] <= 4:
        return "last 2 add to 4 or less"
    if v[0] <= 3:
        return "checkin 3 or less"
    return None


def acmf_base_ok(fields):
    """Belt and braces on top of the smart group: AZ, veteran, subscribed, not test."""
    return (str(fields.get("state") or "").strip().upper() == "AZ"
            and str(fields.get("usertype") or "").strip().lower() == "veteran"
            and str(fields.get("subscribed") or "").strip().lower() == "yes"
            and str(fields.get("testaccount") or "").strip().lower() != "yes")


def acmf_triage_ranks(now):
    """{contact uuid: (rank, determination time)} from Triage Determination runs in the
    lookback — High and Moderate only."""
    if not ACMF_TRIAGE_FLOW:
        return {}
    since = _acmf_since(now)
    out = {}
    for run in iter_runs(ACMF_TRIAGE_FLOW, after=since.isoformat() if since else None):
        det = str(((run.get("values") or {}).get("determination") or {}).get("value", "")).strip().lower()
        rank = _TRIAGE_RANK.get(det)
        if not rank:
            continue
        uid = (run.get("contact") or {}).get("uuid")
        when = _parse_iso(run.get("created_on")) or now
        if uid and (uid not in out or (rank, when) < out[uid]):
            out[uid] = (rank, when)
    return out


def acmf_offers_from_sheet():
    """[(uuid, offered at, answer)] for every ACMF row on the Flow tab (every ACMF offer
    since July). answer is "Yes", "No", another category, or "" for no reply. Read only by
    seed_acmf_offers; the queue reads its own record."""
    r = requests.post(f"{SHEET_SERVICE}/read", json={
        "password": SHEET_PASSWORD, "sheetid": SHEET_ID, "tab": FLOW_TAB,
        "mode": "all", "columns": ["uuid", "provider", "response", "entry_timestamp"]}, timeout=60)
    r.raise_for_status()
    out = []
    for x in (r.json().get("rows") or []):
        uid = str(x.get("uuid") or "").strip()
        if not uid or str(x.get("provider") or "").strip() != ACMF_PROVIDER:
            continue
        out.append((uid, _parse_iso(str(x.get("entry_timestamp") or "").strip()),
                    str(x.get("response") or "").strip()))
    return out


_METADATA_TOKEN = ("http://metadata.google.internal/computeMetadata/v1/instance/"
                   "service-accounts/default/token")


def _bq(sql, params=None, project=None):
    """One standard-SQL statement through the BigQuery REST API, as the service's own account.
    params: {name: value} (all STRING). Returns {"rows": [[str|None, ...]], "affected": int}.
    project: where the job runs (default: the ACMF offer record's project).
    Raises on any error, so a failed read or write fails the run rather than guessing."""
    tok = requests.get(_METADATA_TOKEN, headers={"Metadata-Flavor": "Google"}, timeout=10)
    tok.raise_for_status()
    hdr = {"Authorization": f"Bearer {tok.json()['access_token']}"}
    base = f"https://bigquery.googleapis.com/bigquery/v2/projects/{project or ACMF_OFFER_TABLE.split('.')[0]}"
    body = {"query": sql, "useLegacySql": False, "timeoutMs": 60000, "maxResults": 10000}
    if params:
        body["parameterMode"] = "NAMED"
        body["queryParameters"] = [{"name": k, "parameterType": {"type": "STRING"},
                                    "parameterValue": {"value": v}} for k, v in params.items()]
    r = requests.post(f"{base}/queries", headers=hdr, json=body, timeout=90)
    r.raise_for_status()
    res = r.json()
    job = res.get("jobReference") or {}
    rows, deadline = [], time.time() + 300
    while True:
        if res.get("jobComplete"):
            rows += [[c.get("v") for c in row.get("f", [])] for row in res.get("rows", [])]
            if not res.get("pageToken"):
                break
            q = {"pageToken": res["pageToken"], "maxResults": 10000}
        else:
            if time.time() > deadline:
                raise RuntimeError(f"BigQuery job {job.get('jobId')} not done after 300s")
            q = {"timeoutMs": 30000, "maxResults": 10000}
        if job.get("location"):
            q["location"] = job["location"]
        r = requests.get(f"{base}/queries/{job.get('jobId')}", headers=hdr, params=q, timeout=90)
        r.raise_for_status()
        res = r.json()
    return {"rows": rows, "affected": int(res.get("numDmlAffectedRows") or 0)}


ACMF_OFFER_DDL = """CREATE TABLE IF NOT EXISTS `{t}` (
  uuid STRING NOT NULL OPTIONS(description="TextIt contact uuid"),
  offered_at TIMESTAMP NOT NULL OPTIONS(description="when the ACMF offer run started (TextIt created_on), to the second, UTC"),
  answer STRING OPTIONS(description="Yes, No, another category, or blank for no reply"),
  run_uuid STRING OPTIONS(description="TextIt run uuid; blank for rows carried in from the Flow tab"),
  source STRING OPTIONS(description="where the row was first learned: flow_tab_seed or textit_run"),
  updated_at TIMESTAMP OPTIONS(description="last change to the row")
) OPTIONS(description="ITDO-556: the ACMF queue's own record of every ACMF offer and its answer. Written only by referral-journey-ingest.")"""

ACMF_OFFER_MERGE = """MERGE `{t}` t
USING (
  SELECT JSON_VALUE(r, '$.uuid') AS uuid, TIMESTAMP(JSON_VALUE(r, '$.at')) AS offered_at,
         JSON_VALUE(r, '$.answer') AS answer, NULLIF(JSON_VALUE(r, '$.run'), '') AS run_uuid
  FROM UNNEST(JSON_QUERY_ARRAY(@rows)) AS r
) s
ON t.uuid = s.uuid AND t.offered_at = s.offered_at
WHEN MATCHED AND s.answer != '' AND IFNULL(t.answer, '') != s.answer THEN
  UPDATE SET answer = s.answer, run_uuid = IFNULL(t.run_uuid, s.run_uuid), updated_at = CURRENT_TIMESTAMP()
WHEN MATCHED AND t.run_uuid IS NULL AND s.run_uuid IS NOT NULL THEN
  UPDATE SET run_uuid = s.run_uuid, updated_at = CURRENT_TIMESTAMP()
WHEN NOT MATCHED THEN
  INSERT (uuid, offered_at, answer, run_uuid, source, updated_at)
  VALUES (s.uuid, s.offered_at, s.answer, s.run_uuid, @source, CURRENT_TIMESTAMP())"""


def acmf_offers_from_runs(runs):
    """[(uuid, offered at, answer, run uuid)] for the ACMF offers among offer-flow runs."""
    out = []
    for run in runs:
        row = yellow_flow_row(run)
        if not row or row.get("provider") != ACMF_PROVIDER:
            continue
        when = _parse_iso(row.get("entry_timestamp"))
        if row.get("uuid") and when is not None:
            out.append((row["uuid"], when, row.get("response") or "", run.get("uuid") or ""))
    return out


def acmf_store_offers(offers, source):
    """Bring the queue's offer record up to date with offers [(uuid, offered at, answer, run uuid)].
    Keyed on contact and offer time to the second: a new offer is added; a known one takes a
    newer non-blank answer (never blanked). Returns the number of rows added or changed."""
    by = {}
    for uid, when, ans, run in offers:
        if not uid or when is None:
            continue
        at = when.astimezone(timezone.utc).replace(microsecond=0).strftime("%Y-%m-%dT%H:%M:%SZ")
        old = by.get((uid, at)) or {"answer": "", "run": ""}
        by[(uid, at)] = {"uuid": uid, "at": at, "answer": ans or old["answer"],
                         "run": run or old["run"]}
    if not by:
        return 0
    res = _bq(ACMF_OFFER_MERGE.format(t=ACMF_OFFER_TABLE),
              {"rows": json.dumps(list(by.values())), "source": source})
    return res["affected"]


def acmf_offers_from_store():
    """[(uuid, offered at, answer)] for every offer in the queue's record."""
    res = _bq(f"SELECT uuid, CAST(UNIX_SECONDS(offered_at) AS STRING), IFNULL(answer, '') "
              f"FROM `{ACMF_OFFER_TABLE}`")
    return [(u, datetime.fromtimestamp(int(t), timezone.utc), a or "") for u, t, a in res["rows"]]


def seed_acmf_offers(now=None):
    """Create the queue's offer record if missing and carry in the Flow tab's ACMF rows, then
    the recent offer runs (the run's answer wins, being the newer read). Safe to repeat."""
    now = now or datetime.now(timezone.utc)
    _bq(ACMF_OFFER_DDL.format(t=ACMF_OFFER_TABLE))
    sheet = acmf_offers_from_sheet()
    from_sheet = acmf_store_offers([(u, w, a, "") for u, w, a in sheet], "flow_tab_seed")
    recent = acmf_recent_offer_runs((now - timedelta(days=ACMF_YES_AFTER_DAYS + 10)).isoformat())
    from_runs = acmf_store_offers(acmf_offers_from_runs(recent), "textit_run")
    held = len(acmf_offers_from_store())
    return {"acmf_seed_sheet_rows": len(sheet),
            "acmf_seed_sheet_rows_without_time": sum(1 for _, w, _ in sheet if w is None),
            "acmf_seed_changed_from_sheet": from_sheet, "acmf_seed_changed_from_runs": from_runs,
            "acmf_offer_record": held, "acmf_offer_floor": ACMF_OFFER_FLOOR}


def acmf_offer_history(sheet_offers, recent_runs):
    """{uuid: [(offered at, answer)]} from the queue's offer record and the recent offer-flow
    runs. The same offer in both is kept once; the run's answer wins, being the newer read."""
    by = {}
    for uid, when, ans in sheet_offers:
        if when is not None:
            by.setdefault(uid, {})[when.replace(microsecond=0)] = ans
    for run in recent_runs:
        row = yellow_flow_row(run)
        if not row or row.get("provider") != ACMF_PROVIDER:
            continue
        uid = row.get("uuid")
        when = _parse_iso(row.get("entry_timestamp"))
        if uid and when is not None:
            by.setdefault(uid, {})[when.replace(microsecond=0)] = row.get("response") or ""
    return {uid: sorted(d.items()) for uid, d in by.items()}


def acmf_offer_block(offers, event_time, now):
    """Why a contact may not be offered for a qualifying event at event_time, or None.
    A Yes is not offered again for ACMF_YES_EXCLUDE_DAYS, a No for ACMF_NO_EXCLUDE_DAYS;
    any other offer (no reply, other) does not block by itself. And the same event is
    never offered twice: the qualifying check-in or determination must be newer than the
    contact's last ACMF offer."""
    for when, ans in offers:
        if ans == "Yes" and now - when < timedelta(days=ACMF_YES_EXCLUDE_DAYS):
            return f"said Yes {when.date().isoformat()}"
        if ans == "No" and now - when < timedelta(days=ACMF_NO_EXCLUDE_DAYS):
            return f"said No {when.date().isoformat()}"
    if offers and event_time is not None and event_time <= offers[-1][0]:
        return f"offered {offers[-1][0].date().isoformat()} after this event"
    return None


def acmf_recent_offer_runs(since_iso):
    """Offer-flow runs modified since `since_iso`: covers offers newer than the
    nightly Flow-tab pull, today's count, and the Yes answers for the follow-up."""
    return list(iter_runs(YELLOW_FLOW, after=since_iso))


def _offer_provider(run):
    row = yellow_flow_row(run)
    return row["provider"] if row else ""


def acmf_contact_ready(contact_uuid, fields, now, rules):
    """(ready, reason). Not ready if: a scheduled check-in or referral follow-up is due
    within ACMF_GUARD_HOURS; an active run in a flow not in the interrupt rules; or
    an active run in a listed flow with activity more recent than its hours."""
    guard = timedelta(hours=ACMF_GUARD_HOURS)
    cyc = _parse_iso(fields.get("cycledate"))
    if cyc is not None:
        nxt = cyc + timedelta(days=ACMF_CHECKIN_EVERY_DAYS)
        if now <= nxt <= now + guard:
            return False, "check-in due soon"
    fup = _parse_iso(fields.get("nextreferralfollowup"))
    if fup is not None and now <= fup <= now + guard:
        return False, "referral follow-up due soon"
    since = (now - timedelta(days=8)).isoformat()
    last_msg = None  # fetched only if there is an active run to judge
    for run in _iter_pages("runs.json", {"contact": contact_uuid, "after": since}):
        if run.get("exit_type") or run.get("exited_on"):
            continue  # finished
        flow = (run.get("flow") or {}).get("uuid")
        name = (run.get("flow") or {}).get("name", flow)
        if flow not in rules:
            return False, f"in a flow that is not interrupted: {name}"
        # "No response for N hours" is measured from the contact's last message in
        # either direction, NOT the run's modified_on: a waiting check-in run keeps
        # re-stamping modified_on through its timeouts with no message sent
        # (read 2026-11-29: a run waiting since 11-21 showed modified_on today).
        if last_msg is None:
            stamps = [_parse_iso(m.get("created_on")) for m in
                      _iter_pages("messages.json", {"contact": contact_uuid, "after": since})]
            stamps = [t for t in stamps if t]
            last_msg = max(stamps) if stamps else datetime.min.replace(tzinfo=timezone.utc)
        if now - last_msg < timedelta(hours=rules[flow]):
            return False, f"mid-conversation in {name}"
    return True, ""


def acmf_yes_time(run):
    """(when the Yes was given, where that time came from) for an offer run answered Yes.
    The answer is read as _coalesce_yesno reads it (the latest stage with a Yes or No), and
    its time is that result's own `time`. Falls back to the run's modified_on, then its
    created_on, only if the result carries no time."""
    values = run.get("values") or {}
    key = None
    for k in ("result_1", "result"):  # earliest stage first; a later Yes/No wins
        if _cat(values, k) in ("Yes", "No"):
            key = k
    t = _parse_iso((values.get(key) or {}).get("time")) if key else None
    if t is not None:
        return t, "result time"
    t = _parse_iso(run.get("modified_on"))
    if t is not None:
        return t, "modified_on"
    return _parse_iso(run.get("created_on")), "created_on"


# A referral run starts a few milliseconds after the Yes is saved; the minute of slack only
# guards against TextIt writing one of the two stamps at a coarser precision.
ACMF_REFERRAL_SLACK = timedelta(seconds=60)


def acmf_referral_reached(contact_runs, yes_at):
    """(when the referral reached ACMF, failed tries) for the Yes given at yes_at.
    Looks at the contact's runs of the ACMF referral flow (ACMF_FLOW) started at or after the
    Yes. Reached = the earliest such run whose `acmf_submission` result is Success (the form
    answered 2xx); its result time is the moment. A run that ended Failure, or ended before
    the form post (the county lookup failed, so no `acmf_submission`), is a failed try.
    A later run — the referral re-sent by hand once the cause is fixed — counts the same way.
    Returns (None, failed) when no run succeeded."""
    reached, failed = None, 0
    for r in contact_runs:
        if (r.get("flow") or {}).get("uuid") != ACMF_FLOW:
            continue
        started = _parse_iso(r.get("created_on"))
        if started is None or started < yes_at - ACMF_REFERRAL_SLACK:
            continue
        sub = (r.get("values") or {}).get("acmf_submission") or {}
        if sub.get("category") != "Success":
            if r.get("exit_type") or r.get("exited_on"):
                failed += 1
            continue
        at = _parse_iso(sub.get("time")) or _parse_iso(r.get("modified_on")) or started
        if reached is None or at < reached:
            reached = at
    return reached, failed


def _textit_post(path, body):
    r = requests.post(f"{TEXTIT_BASE}/{path}", json=body,
                      headers={"Authorization": f"Token {TEXTIT_TOKEN}"}, timeout=60)
    r.raise_for_status()
    return r.json()


def acmf_start(flow_uuid, contact_uuids):
    if not contact_uuids:
        return None
    return _textit_post("flow_starts.json", {"flow": flow_uuid, "contacts": list(contact_uuids)})


def _acmf_runs_left(local_now):
    """Scheduled runs left today, this one included (hourly within ACMF_RUN_HOURS)."""
    first, last = _acmf_hours()
    return max(1, last - max(first, local_now.hour) + 1)


def run_acmf_queue(now=None, live=None):
    """One hourly pass. Returns stats with every decision (who, rank, rule, action,
    reason); nothing is started unless live (default: ACMF_QUEUE_LIVE)."""
    if not ACMF_QUEUE_GROUP:
        return {}
    live = ACMF_QUEUE_LIVE if live is None else live
    now = now or datetime.now(timezone.utc)
    local = now.astimezone(ACMF_QUEUE_TZ)
    first, last = _acmf_hours()
    stats = {"acmf_queue_live": live, "acmf_queue_local_time": local.strftime("%Y-%m-%d %H:%M"),
             "decisions": [], "followups": []}
    if local.weekday() not in _acmf_weekdays() or not (first <= local.hour <= last):
        stats["acmf_queue_skipped"] = "outside run days or hours"
        return stats

    rules = acmf_interrupt_rules()
    midnight = local.replace(hour=0, minute=0, second=0, microsecond=0)
    recent = acmf_recent_offer_runs((now - timedelta(days=ACMF_YES_AFTER_DAYS + 10)).isoformat())
    # the queue's own record, brought up to date first; the referral log is never read here
    stats["acmf_offer_record_changed"] = acmf_store_offers(acmf_offers_from_runs(recent), "textit_run")
    stored = acmf_offers_from_store()
    stats["acmf_offer_record"] = len(stored)
    if len(stored) < ACMF_OFFER_FLOOR:
        raise RuntimeError(f"the offer record holds {len(stored)} offers, under the floor of "
                           f"{ACMF_OFFER_FLOOR} (not seeded, or emptied): nobody offered")
    history = acmf_offer_history(stored, recent)
    offered_today = set()
    for run in recent:
        uid = (run.get("contact") or {}).get("uuid")
        created = _parse_iso(run.get("created_on"))
        if uid and created and created.astimezone(ACMF_QUEUE_TZ) >= midnight:
            offered_today.add(uid)
    budget = max(0, ACMF_DAILY_CAP - len(offered_today))
    allowance = -(-budget // _acmf_runs_left(local))  # ceiling division
    stats.update({"acmf_offered_today": len(offered_today), "acmf_budget_left": budget,
                  "acmf_allowance_this_run": allowance})

    # candidates
    triage = acmf_triage_ranks(now)
    cands = []
    contacts = {}
    excluded = {}
    for c in _iter_pages("contacts.json", {"group": ACMF_QUEUE_GROUP}):
        uid = c.get("uuid")
        fields = c.get("fields") or {}
        contacts[uid] = fields
        if not uid or not acmf_base_ok(fields):
            continue
        offers = history.get(uid, [])
        options = []  # (rank, event time, rule), best first
        if uid in triage:
            rank, when = triage[uid]
            options.append((rank, when, "triage High" if rank == RANK_HIGH else "triage Moderate"))
        rule = acmf_checkin_rule(fields, now)
        if rule:
            options.append((RANK_CHECKIN, _parse_iso(fields.get("recent_checkin_date_0")) or now, rule))
        why = None
        for rank, when, rule in options:
            why = acmf_offer_block(offers, when, now)
            if why is None:
                cands.append((rank, when, uid, rule))
                break
        if options and why is not None:
            excluded[uid] = why
            log.info("acmf-queue excluded %s: %s", uid, why)
    cands.sort(key=lambda x: (x[0], x[1]))
    stats["acmf_candidates"] = len(cands)
    stats["acmf_excluded"] = [{"uuid": u, "reason": r} for u, r in sorted(excluded.items())]

    picks = []
    for rank, when, uid, rule in cands:
        d = {"uuid": uid, "rank": rank, "rule": rule, "since": when.isoformat()}
        if len(picks) >= allowance:
            d.update(action="wait", reason="daily total or this run's share used")
        else:
            ok, why = acmf_contact_ready(uid, contacts.get(uid) or {}, now, rules)
            if ok:
                picks.append(uid)
                d.update(action="start" if live else "would start", reason="")
            else:
                d.update(action="skip", reason=why)
        stats["decisions"].append(d)
        log.info("acmf-queue %s", d)
    if live and picks:
        acmf_start(YELLOW_FLOW, picks)
    stats["acmf_started" if live else "acmf_would_start"] = len(picks)

    # YES follow-up: ACMF_YES_AFTER_DAYS after the Yes, and only once the referral reached ACMF
    # (a referral re-sent later moves the clock to the re-send). Not yet followed up; started
    # only on ACMF_FOLLOWUP_WEEKDAYS (a weekend day waits for Monday by default).
    after_days = timedelta(days=ACMF_YES_AFTER_DAYS)
    if local.weekday() not in _acmf_weekdays(ACMF_FOLLOWUP_WEEKDAYS):
        stats["acmf_followups_skipped"] = "not a follow-up day"
        recent_for_followup = []
    else:
        recent_for_followup = recent
    fu_picks = []
    for run in recent_for_followup:
        uid = (run.get("contact") or {}).get("uuid")
        if not uid or _offer_provider(run) != ACMF_PROVIDER:
            continue
        if _coalesce_yesno(run.get("values") or {}, ["result_1", "result"]) != "Yes":
            continue
        created = _parse_iso(run.get("created_on"))
        if not created:
            continue
        if created < _parse_iso(ACMF_FOLLOWUP_SINCE):
            continue  # an offer from before the queue's first run
        yes_at, yes_from = acmf_yes_time(run)
        if yes_from != "result time":
            log.warning("acmf-queue followup %s: the Yes has no time; using the run's %s",
                        uid, yes_from)
        f = {"uuid": uid, "offered": created.isoformat(), "yes_at": yes_at.isoformat()}
        if now - yes_at < after_days:
            # the referral cannot reach ACMF before the Yes, so it is not due either way
            f.update(action="wait", reason=f"due {(yes_at + after_days).isoformat()} at the earliest")
            stats["followups"].append(f)
            log.info("acmf-queue followup %s", f)
            continue
        # TextIt's runs endpoint takes contact OR flow, never both (400), so read the
        # contact's runs since the offer and keep the follow-up flow's and the referral flow's.
        contact_runs = list(_iter_pages("runs.json", {"contact": uid, "after": created.isoformat()}))
        followed = any((r.get("flow") or {}).get("uuid") == YES_FLOW
                       and (_parse_iso(r.get("created_on")) or now) >= created
                       for r in contact_runs)
        if followed:
            continue
        sent_at, failed = acmf_referral_reached(contact_runs, yes_at)
        if sent_at is None:
            f.update(action="none", reason="referral not confirmed"
                     + (f" ({failed} failed)" if failed else " (no successful referral run)"))
            stats["followups"].append(f)
            log.info("acmf-queue followup %s", f)
            continue
        start_at = max(yes_at, sent_at)
        f["referral_at"] = sent_at.isoformat()
        if now - start_at < after_days:
            f.update(action="wait", reason=f"due {(start_at + after_days).isoformat()} (referral re-sent)")
            stats["followups"].append(f)
            log.info("acmf-queue followup %s", f)
            continue
        fields = contacts.get(uid) or {}
        ok, why = acmf_contact_ready(uid, fields, now, rules)
        if ok:
            fu_picks.append(uid)
            f.update(action="start" if live else "would start", reason="")
        else:
            f.update(action="skip", reason=why)
        stats["followups"].append(f)
        log.info("acmf-queue followup %s", f)
    if live and fu_picks:
        acmf_start(YES_FLOW, fu_picks)
    stats["acmf_followups_started" if live else "acmf_followups_would_start"] = len(fu_picks)
    return stats


# ================================================================ EVENT STARTS (ITDO-586)
# The holiday community-event pilot: a veteran who answered Yes or Maybe to "Do you think
# you will attend?" in the pilot's main flow gets the reminder flow at the event's reminder
# time and the day-after flow at its day-after time. The service starts both: no contact
# field, campaign or group holds the times. Each hourly pass reads the main flow's runs,
# works out which start is due for whom, and starts it once.
#
#   EVENT_MAIN_FLOW      the main flow (results `attend` and `event_row`); unset = no-op
#   EVENT_REMINDER_FLOW  started with params {"event_row": "_N"}
#   EVENT_DAYAFTER_FLOW  started with params {"event_row": "_N"}
#   EVENT_SCHEDULE       per event row, three UTC times: reminder / event start / day-after,
#                        "_2=2026-12-17T17:00Z/2026-12-18T16:30Z/2026-12-19T19:00Z;_3=..."
#   EVENT_STARTS_LIVE    "yes" starts; anything else lists who would be started
#
# A start is due from its time until its window closes: the reminder until the event
# starts, the day-after until EVENT_DAYAFTER_HOURS after its time. Before a start the
# contact's own runs are read (any run of the flow to start = already started, never
# twice) and then the contact itself: not in a flow -> start (and TextIt is told to skip
# anyone who entered a flow since that read); in a flow -> the ACMF queue's interrupt
# table (acmf_interrupt_rules, the same ACMF_INTERRUPT_RULES setting): a listed flow
# quiet for its hours may be interrupted, anything else is "not now", tried again next
# hour while the window is open. In the first hour after a window closes, anyone never
# started is logged as missed.
EVENT_MAIN_FLOW = os.environ.get("EVENT_MAIN_FLOW")
EVENT_REMINDER_FLOW = os.environ.get("EVENT_REMINDER_FLOW")
EVENT_DAYAFTER_FLOW = os.environ.get("EVENT_DAYAFTER_FLOW")
EVENT_SCHEDULE = os.environ.get("EVENT_SCHEDULE", "")
EVENT_STARTS_LIVE = os.environ.get("EVENT_STARTS_LIVE", "").strip().lower() == "yes"
EVENT_DAYAFTER_HOURS = float(os.environ.get("EVENT_DAYAFTER_HOURS", "10"))
EVENT_PACE_SEC = float(os.environ.get("EVENT_PACE_SEC", "1.5"))  # between per-contact TextIt reads
EVENT_BATCH = 100              # flow_starts takes at most 100 contacts
EVENT_MISSED_CHECK = timedelta(hours=1)
EVENT_RECENT_DAYS = 8          # how far back a contact's runs and messages are read
EVENT_ATTEND_KEY = "attend"
EVENT_ROW_KEY = "event_row"
EVENT_ATTEND_IN = ("Yes", "Maybe/Unsure")
EVENT_ROW_RE = re.compile(r"^_[0-9]+$")
EVENT_STARTS = ("reminder", "dayafter")


def event_schedule(spec=None):
    """{"_2": {"reminder": dt, "event": dt, "dayafter": dt}, ...} from EVENT_SCHEDULE.
    Raises ValueError on anything it cannot read, so a bad setting fails the run loudly."""
    spec = EVENT_SCHEDULE if spec is None else spec
    out = {}
    for part in (spec or "").split(";"):
        part = part.strip()
        if not part:
            continue
        row, _, times = part.partition("=")
        row = row.strip()
        if not EVENT_ROW_RE.match(row):
            raise ValueError(f"EVENT_SCHEDULE: bad event row {row!r}")
        bits = [_parse_iso(t.strip()) for t in times.split("/")]
        if len(bits) != 3 or any(b is None or b.tzinfo is None for b in bits):
            raise ValueError(f"EVENT_SCHEDULE: row {row} needs three UTC times, reminder/event/day-after")
        rem, event, day = bits
        if not rem < event < day:
            raise ValueError(f"EVENT_SCHEDULE: row {row} times out of order")
        if row in out:
            raise ValueError(f"EVENT_SCHEDULE: row {row} given twice")
        out[row] = {"reminder": rem, "event": event, "dayafter": day}
    if not out:
        raise ValueError("EVENT_SCHEDULE is empty")
    return out


def event_window(times, start):
    """(opens, closes) of one start for one event row."""
    if start == "reminder":
        return times["reminder"], times["event"]
    return times["dayafter"], times["dayafter"] + timedelta(hours=EVENT_DAYAFTER_HOURS)


def event_slot(now, opens, closes):
    """"not yet due" | "due" | "just closed" (the first hour after the window) | "closed"."""
    if now < opens:
        return "not yet due"
    if now < closes:
        return "due"
    if now < closes + EVENT_MISSED_CHECK:
        return "just closed"
    return "closed"


def event_people(runs):
    """(people, out) from the main flow's runs. people: {contact uuid: {"row", "attend",
    "run", "run_created"}} for those whose latest run with an attend answer says Yes or
    Maybe/Unsure. out: counts of everyone else, by reason."""
    latest = {}
    seen = set()
    for run in runs:
        uid = (run.get("contact") or {}).get("uuid")
        if not uid:
            continue
        seen.add(uid)
        values = run.get("values") or {}
        if not (values.get(EVENT_ATTEND_KEY) or {}).get("category"):
            continue
        created = _parse_iso(run.get("created_on")) or datetime.min.replace(tzinfo=timezone.utc)
        if uid not in latest or created > latest[uid][0]:
            latest[uid] = (created, run)
    people, out = {}, {}
    for uid in seen:
        if uid not in latest:
            out["no attend answer"] = out.get("no attend answer", 0) + 1
            continue
        created, run = latest[uid]
        values = run.get("values") or {}
        attend = values[EVENT_ATTEND_KEY]["category"]
        row = ((values.get(EVENT_ROW_KEY) or {}).get("value") or "").strip()
        if attend not in EVENT_ATTEND_IN:
            out[f"attend {attend}"] = out.get(f"attend {attend}", 0) + 1
            continue
        if not EVENT_ROW_RE.match(row):
            out["no event row"] = out.get("no event row", 0) + 1
            log.warning("event-starts %s answered %s with no event row", uid, attend)
            continue
        people[uid] = {"row": row, "attend": attend, "run": run.get("uuid"),
                       "run_created": created}
    return people, out


def _event_flow(start):
    return EVENT_REMINDER_FLOW if start == "reminder" else EVENT_DAYAFTER_FLOW


def event_already_started(contact_uuid, flow_uuid, since):
    """True if the contact has any run of flow_uuid modified since `since`. TextIt refuses
    runs.json with both contact and flow (400), so the contact's runs are read and the
    flow is matched here."""
    for r in _iter_pages("runs.json", {"contact": contact_uuid, "after": since.isoformat()}):
        if (r.get("flow") or {}).get("uuid") == flow_uuid:
            return True
    return False


def event_contact_ready(contact_uuid, now, rules):
    """(verdict, reason, test). verdict: "free" (in no flow), "interrupt" (in a listed flow
    that has been quiet for its hours), or "not now" / "skip" with the reason. Read at the
    moment of the decision, never from an earlier read."""
    found = list(_iter_pages("contacts.json", {"uuid": contact_uuid}))
    if not found:
        return "skip", "contact not found", False
    c = found[0]
    test = str((c.get("fields") or {}).get("testaccount") or "").strip().lower() in ("yes", "true", "1")
    if c.get("status", "active") != "active":
        return "skip", f"contact {c.get('status')}", test
    cur = c.get("flow") or {}
    flow = cur.get("uuid")
    if not flow:
        return "free", "", test
    name = cur.get("name", flow)
    if flow not in rules:
        return "not now", f"in a flow that is not interrupted: {name}", test
    # quiet = no message either way for the listed hours (the ACMF queue's measure)
    since = (now - timedelta(days=EVENT_RECENT_DAYS)).isoformat()
    stamps = [_parse_iso(m.get("created_on")) for m in
              _iter_pages("messages.json", {"contact": contact_uuid, "after": since})]
    stamps = [t for t in stamps if t]
    last = max(stamps) if stamps else datetime.min.replace(tzinfo=timezone.utc)
    if now - last < timedelta(hours=rules[flow]):
        return "not now", f"mid-conversation in {name}", test
    return "interrupt", f"interrupts {name} (quiet {rules[flow]:g} h)", test


def event_start(flow_uuid, contact_uuids, row, exclude_active):
    """Start contacts in a flow with {"event_row": row}, at most EVENT_BATCH per call.
    exclude_active=True makes TextIt skip anyone who is in a flow by the time it starts."""
    ids = list(contact_uuids)
    for i in range(0, len(ids), EVENT_BATCH):
        _textit_post("flow_starts.json", {"flow": flow_uuid, "contacts": ids[i:i + EVENT_BATCH],
                                          "params": {"event_row": row},
                                          "exclude_active": bool(exclude_active)})


def run_event_starts(now=None, live=None, sleep=time.sleep):
    """One hourly pass. Returns stats with one decision per person per start; starts
    nobody unless live (default: EVENT_STARTS_LIVE)."""
    if not EVENT_MAIN_FLOW:
        return {"event_starts_skipped": "EVENT_MAIN_FLOW not set"}
    if not (EVENT_REMINDER_FLOW and EVENT_DAYAFTER_FLOW):
        raise RuntimeError("EVENT_REMINDER_FLOW and EVENT_DAYAFTER_FLOW must be set with EVENT_MAIN_FLOW")
    schedule = event_schedule()
    live = EVENT_STARTS_LIVE if live is None else live
    now = now or datetime.now(timezone.utc)
    rules = acmf_interrupt_rules()
    people, out = event_people(iter_runs(EVENT_MAIN_FLOW))
    stats = {"event_starts_live": live, "event_now": now.isoformat(),
             "event_people": len(people), "event_not_in": out, "decisions": []}
    counts = {}
    to_start = {}  # (start, row, exclude_active) -> [uuid]
    first_read = True
    for uid in sorted(people, key=lambda u: (people[u]["row"], u)):
        p = people[uid]
        times = schedule.get(p["row"])
        for start in EVENT_STARTS:
            d = {"uuid": uid, "row": p["row"], "attend": p["attend"], "start": start}
            if times is None:
                d.update(decision="skip", reason="event row not in EVENT_SCHEDULE")
            else:
                opens, closes = event_window(times, start)
                slot = event_slot(now, opens, closes)
                d["due"] = opens.isoformat()
                if slot in ("not yet due", "closed"):
                    d.update(decision=slot, reason="")
                else:
                    if not first_read:
                        sleep(EVENT_PACE_SEC)
                    first_read = False
                    flow = _event_flow(start)
                    since = min(p["run_created"], now - timedelta(days=EVENT_RECENT_DAYS))
                    if event_already_started(uid, flow, since):
                        d.update(decision="already started", reason="")
                    elif slot == "just closed":
                        d.update(decision="missed", reason=f"window closed {closes.isoformat()}")
                        log.warning("event-starts missed %s", d)
                    else:
                        sleep(EVENT_PACE_SEC)
                        verdict, why, test = event_contact_ready(uid, now, rules)
                        if test:
                            d["test_account"] = True
                        if verdict in ("free", "interrupt"):
                            to_start.setdefault((start, p["row"], verdict == "free"), []).append(uid)
                            d.update(decision="start" if live else "would start", reason=why)
                        else:
                            d.update(decision=verdict, reason=why)
            counts[f"{start} {d['decision']}"] = counts.get(f"{start} {d['decision']}", 0) + 1
            stats["decisions"].append(d)
            log.info("event-starts %s", d)
    if live:
        for (start, row, free), uids in sorted(to_start.items()):
            event_start(_event_flow(start), uids, row, exclude_active=free)
    stats["event_counts"] = counts
    stats["event_started" if live else "event_would_start"] = sum(len(v) for v in to_start.values())
    return stats


# ================================================================================


def run_ingest(rebuild=False):
    # Single watermark derived from the Flow tab (max last_modified). Used for all
    # flows; None on a rebuild or an empty tab => full pull.
    after = None if rebuild else sheet_watermark()

    # 1) partner runs first — build the referral lookup used to enrich journey rows
    acmf = collect_partner(ACMF_FLOW, "acmf_submission", after)
    v4w = collect_partner(V4W_FLOW, "v4w_submission", after)

    # merged partner lookup: latest across whichever partner the uuid hit
    partner = {}
    for src in (acmf, v4w):
        for uuid, rec in src.items():
            prev = partner.get(uuid)
            if prev is None or rec["created_on"] >= prev["created_on"]:
                partner[uuid] = rec

    # 2) yellow outreach flow runs -> journey rows (scoped to provider-present)
    # One read of the tab, so each row costs exactly one write (Sheets API allows
    # only 60 reads/min/user and sheet-service reads the header on every write).
    existing = existing_flow_uuids()
    stats = {"flow_rows": 0, "inserted": 0, "updated": 0, "self_heals": 0,
             "skipped_no_provider": 0, "outreach_updated": 0, "outreach_404": 0,
             "outreach_blank": 0}
    for run in iter_runs(YELLOW_FLOW, after=after):
        row = yellow_flow_row(run)
        if row is None:
            stats["skipped_no_provider"] += 1
            continue
        uuid = row["uuid"]
        # enrich with referral timestamp/fired from the latest partner run for this uuid
        prec = partner.get(uuid)
        if prec and prec["fired"]:
            row["referral_timestamp"] = prec["ts"]
            row["referral_fired"] = "yes"
        else:
            row["referral_timestamp"] = ""
            row["referral_fired"] = "no" if row["response"] == "Yes" else ""
        result = write_flow_row(row, row["uuid"] in existing)
        time.sleep(WRITE_PACE_SEC)
        stats["flow_rows"] += 1
        stats[result] += 1

    # 3) self-heal: partner referral fired but sheet_log did NOT succeed AND
    #    no Referrals row exists -> write the missing Referrals row
    referral_uuids = existing_referral_uuids()
    for uuid, rec in partner.items():
        if rec["fired"] and not rec["logged"]:
            if uuid not in referral_uuids:
                heal_referral_row(uuid, rec["ts"], rec["provider"])
                stats["self_heals"] += 1

    # 4) YES follow-up flow -> `outreach occured?` on the Referrals tab.
    #    Update-in-place on the one column, keyed on uuid. A responder should
    #    already have a Referrals row (from the partner POST); a 404 means none
    #    exists and is surfaced as a count, not silently appended.
    yes = collect_yes_outreach(after)
    for uuid, answer in yes.items():
        if answer not in ("Yes", "No"):
            stats["outreach_blank"] += 1
            continue
        outcome = write_outreach_occured(uuid, answer)
        time.sleep(WRITE_PACE_SEC)
        if outcome == "updated":
            stats["outreach_updated"] += 1
        elif outcome == "skipped_404":
            stats["outreach_404"] += 1

    # 5) testimonial log — SEPARATE workbook, no-op unless configured. Runs after
    #    the referral funnel; its stats merge in under testimonial_* keys. A
    #    failure here would surface as a 500 like any other step; the testimonial
    #    write set is tiny so this is acceptable for the pilot. When it graduates
    #    to its own service, delete this call and the module above.
    stats.update(run_testimonial())

    # 6) follow-up survey log — fills F/G on the testimonial tab. Runs AFTER the
    #    testimonial pass so A-D exist for any row it needs to match; it is
    #    update-only and reports unmatched uuids rather than inserting them.
    stats.update(run_survey())

    # 7) ACMF follow-up survey answer log — its own tab of the referral-log
    #    workbook; no-op unless configured. A missing header raises, so the
    #    step fails visibly instead of writing a partial log.
    stats.update(run_acmf_survey())

    # 8) V2 testimonial log — its own tab of the testimonial workbook, written
    #    whole; no-op unless configured. Also called hourly on /run-testimonial-v2.
    stats.update(run_testimonial_v2())

    return stats


@app.route("/health")
def health():
    return jsonify({"status": "ok"})


@app.route("/run-testimonial", methods=["POST"])
def run_testimonial_endpoint():
    """Testimonial log only — the referral funnel is untouched. Exists so the
    testimonial pass can be scheduled/run on its own cadence, and so it lifts out
    cleanly when it graduates to a standalone service (this endpoint becomes that
    service's `/run`)."""
    started = datetime.now(timezone.utc).isoformat()
    if not (TESTIMONIAL_FLOW and TESTIMONIAL_SHEET_ID):
        return jsonify({"status": "error",
                        "error": "TESTIMONIAL_FLOW / TESTIMONIAL_SHEET_ID not configured",
                        "started": started}), 400
    try:
        stats = run_testimonial()
    except Exception as e:
        log.exception("testimonial ingest failed")
        return jsonify({"status": "error", "error": str(e), "started": started}), 500
    return jsonify({"status": "ok", "started": started, **stats})


@app.route("/run-survey", methods=["POST"])
def run_survey_endpoint():
    """Survey log (F/G) only — nothing else touched. Lets the survey pass be run
    and verified on its own, and becomes the standalone service's `/run` if the
    testimonial log graduates."""
    started = datetime.now(timezone.utc).isoformat()
    if not (SURVEY_YES_FLOW or SURVEY_NONR_FLOW) or not TESTIMONIAL_SHEET_ID:
        return jsonify({"status": "error",
                        "error": "SURVEY_YES_FLOW / SURVEY_NONR_FLOW / "
                                 "TESTIMONIAL_SHEET_ID not configured",
                        "started": started}), 400
    try:
        stats = run_survey()
    except Exception as e:
        log.exception("survey ingest failed")
        return jsonify({"status": "error", "error": str(e), "started": started}), 500
    return jsonify({"status": "ok", "started": started, **stats})


@app.route("/run-acmf-survey", methods=["POST"])
def run_acmf_survey_endpoint():
    """ACMF survey answer log only — nothing else touched. Body {"dry_run": true}
    builds and returns the rows without any sheet call."""
    started = datetime.now(timezone.utc).isoformat()
    if not _acmf_configured():
        return jsonify({"status": "error",
                        "error": "ACMF_SURVEY_TAB / ACMF_DECLINED_FLOW / ACMF_NR_FLOW "
                                 "not configured",
                        "started": started}), 400
    body = request.get_json(silent=True) or {}
    try:
        stats = run_acmf_survey(dry_run=bool(body.get("dry_run")))
    except AcmfHeaderError as e:
        log.error("acmf survey: %s", e)
        return jsonify({"status": "error", "error": str(e), "started": started}), 409
    except Exception as e:
        log.exception("acmf survey ingest failed")
        return jsonify({"status": "error", "error": str(e), "started": started}), 500
    return jsonify({"status": "ok", "started": started, **stats})


@app.route("/run-testimonial-v2", methods=["POST"])
def run_testimonial_v2_endpoint():
    """V2 testimonial log only — nothing else touched. Body {"dry_run": true}
    builds and returns the rows without any sheet call."""
    started = datetime.now(timezone.utc).isoformat()
    if not _v2_configured():
        return jsonify({"status": "error",
                        "error": "TESTIMONIAL_V2_FLOW / TESTIMONIAL_V2_TAB / "
                                 "TESTIMONIAL_V2_CLICKS_TABLE / TESTIMONIAL_SHEET_ID "
                                 "not configured",
                        "started": started}), 400
    body = request.get_json(silent=True) or {}
    try:
        stats = run_testimonial_v2(dry_run=bool(body.get("dry_run")))
    except V2SheetError as e:
        log.error("v2 testimonial: %s", e)
        return jsonify({"status": "error", "error": str(e), "started": started}), 403
    except Exception as e:
        log.exception("v2 testimonial log failed")
        return jsonify({"status": "error", "error": str(e), "started": started}), 500
    return jsonify({"status": "ok", "started": started, **stats})


@app.route("/run-acmf-queue", methods=["POST"])
def run_acmf_queue_endpoint():
    """ACMF offer queue only (ITDO-556) — nothing else touched. Body {"dry_run": true}
    lists who it would start without starting anyone, even when ACMF_QUEUE_LIVE=yes."""
    started = datetime.now(timezone.utc).isoformat()
    if not ACMF_QUEUE_GROUP:
        return jsonify({"status": "error", "error": "ACMF_QUEUE_GROUP not configured",
                        "started": started}), 400
    body = request.get_json(silent=True) or {}
    try:
        stats = run_acmf_queue(live=False if body.get("dry_run") else None)
    except Exception as e:
        log.exception("acmf queue failed")
        return jsonify({"status": "error", "error": str(e), "started": started}), 500
    return jsonify({"status": "ok", "started": started, **stats})


@app.route("/seed-acmf-offers", methods=["POST"])
def seed_acmf_offers_endpoint():
    """Create the ACMF queue's offer record if missing and carry in the referral log's ACMF rows
    (ITDO-556). Safe to repeat: rows already held are matched, never doubled."""
    started = datetime.now(timezone.utc).isoformat()
    try:
        stats = seed_acmf_offers()
    except Exception as e:
        log.exception("acmf offer seed failed")
        return jsonify({"status": "error", "error": str(e), "started": started}), 500
    return jsonify({"status": "ok", "started": started, **stats})


@app.route("/run-event-starts", methods=["POST"])
def run_event_starts_endpoint():
    """Event reminder and day-after starts only (ITDO-586) — nothing else touched. Body
    {"dry_run": true} lists who it would start without starting anyone, even when
    EVENT_STARTS_LIVE=yes. A no-op while EVENT_MAIN_FLOW is unset."""
    started = datetime.now(timezone.utc).isoformat()
    body = request.get_json(silent=True) or {}
    try:
        stats = run_event_starts(live=False if body.get("dry_run") else None)
    except Exception as e:
        log.exception("event starts failed")
        return jsonify({"status": "error", "error": str(e), "started": started}), 500
    return jsonify({"status": "ok", "started": started, **stats})


@app.route("/run", methods=["POST"])
def run_endpoint():
    body = request.get_json(silent=True) or {}
    rebuild = bool(body.get("rebuild"))
    started = datetime.now(timezone.utc).isoformat()
    try:
        stats = run_ingest(rebuild=rebuild)
    except Exception as e:
        log.exception("ingest failed")
        return jsonify({"status": "error", "error": str(e), "started": started}), 500
    return jsonify({"status": "ok", "mode": "rebuild" if rebuild else "incremental",
                    "started": started, **stats})


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "8080")))
