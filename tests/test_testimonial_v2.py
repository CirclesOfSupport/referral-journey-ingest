"""Unit tests for the V2 testimonial log (run_testimonial_v2 and helpers).

Synthetic flow, runs, messages, people and taps only — no network. Run from the repo root:
    python -m unittest discover -s tests
"""
import os
import sys
import unittest
from unittest import mock

for k, v in {
    "YELLOW_FLOW": "f-yellow", "ACMF_FLOW": "f-acmf", "V4W_FLOW": "f-v4w",
    "YES_FLOW": "f-yes", "SHEET_SERVICE": "https://sheets.test", "SHEET_ID": "sheet-1",
    "TEXTIT_TOKEN": "t",
    "TESTIMONIAL_SHEET_ID": "book-1",
    "TESTIMONIAL_V2_FLOW": "f-req", "TESTIMONIAL_V2_REMINDER_FLOW": "f-rem",
    "TESTIMONIAL_V2_TAB": "V2 Testimonial Requests",
    "TESTIMONIAL_V2_CLICKS_TABLE": "proj-1.OPS.clicks",
    "TESTIMONIAL_V2_USERS_TABLE": "proj-1.RESPONSES.users",
}.items():
    os.environ[k] = v
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from src import main  # noqa: E402

REQ, REM = "f-req", "f-rem"

# Settings are read when the module is first imported, possibly by another test file
# with other settings, so this file sets its own for every test.
SETTINGS = {
    "TESTIMONIAL_SHEET_ID": "book-1", "TESTIMONIAL_V2_FLOW": REQ, "TESTIMONIAL_V2_REMINDER_FLOW": REM,
    "TESTIMONIAL_V2_TAB": "V2 Testimonial Requests", "TESTIMONIAL_V2_CLICKS_TABLE": "proj-1.OPS.clicks",
    "TESTIMONIAL_V2_USERS_TABLE": "proj-1.RESPONSES.users",
}
_settings = mock.patch.multiple(main, **SETTINGS)


def setUpModule():
    _settings.start()


def tearDownModule():
    _settings.stop()
HEADINGS = ["UUID", "User type", "Org code", "Request sent (ET)", "Answer", "Answered (ET)",
            "Other replies", "Reminder sent (ET)", "Link taps", "First tap (ET)", "Last tap (ET)"]


# ---------------------------------------------------------------- the flows (shape of the live V2 flows)
def _send(uid, text, dest):
    return {"uuid": uid, "actions": [{"type": "send_msg", "text": text}],
            "exits": [{"uuid": uid + "-x", "destination_uuid": dest}]}


def _wait(uid, yes, no, later, other):
    cats = [("YES", yes), ("NO", no), ("LATER", later), ("Other", other)]
    return {"uuid": uid, "actions": [],
            "router": {"type": "switch", "result_name": "Result", "operand": "@input.text",
                       "wait": {"type": "msg"},
                       "categories": [{"uuid": f"{uid}-c{i}", "name": n, "exit_uuid": f"{uid}-e{i}"}
                                      for i, (n, _) in enumerate(cats)]},
            "exits": [{"uuid": f"{uid}-e{i}", "destination_uuid": d} for i, (_, d) in enumerate(cats)]}


def _split(uid, dests):
    return {"uuid": uid, "actions": [],
            "router": {"type": "switch", "operand": "@fields.usertype",
                       "categories": [{"uuid": f"{uid}-c{i}", "name": f"c{i}", "exit_uuid": f"{uid}-e{i}"}
                                      for i in range(len(dests))]},
            "exits": [{"uuid": f"{uid}-e{i}", "destination_uuid": d} for i, d in enumerate(dests)]}


REQ_DEF = {"uuid": REQ, "nodes": [
    _split("split", ["ask-v", "ask-s", None]),
    _send("ask-v", "you told us you like check-ins. Reply YES, LATER or NO", "wait-v"),
    _send("ask-s", "we'd love to hear. Reply YES, LATER or NO", "wait-s"),
    _wait("wait-v", "link-v", "bye-v", "later-v", "reask-v"),
    _wait("wait-s", "link-s", "bye-s", "later-s", "reask-s"),
    _send("reask-v", "Got it. Please reply YES, LATER or NO", "wait-v"),
    _send("reask-s", "Got it. Please reply YES, LATER or NO", "wait-s"),
    _send("link-v", "Thanks! use this link", None),
    _send("link-s", "Thanks! use this link", None),
    _send("bye-v", "No problem.", None),
    _send("bye-s", "No problem.", None),
    _send("later-v", "I'll remind you.", None),
    _send("later-s", "I'll remind you.", None),
]}
REM_DEF = {"uuid": REM, "nodes": [
    _split("rsplit", ["rmsg-v", "rmsg-s", None]),
    _send("rmsg-v", "the reminder you requested", None),
    _send("rmsg-s", "the reminder you requested", None),
]}


def _run(contact, created, path, result=None):
    values = {}
    if result:
        cat, value, t = result
        values["result"] = {"name": "Result", "category": cat, "value": value, "time": t}
    return {"uuid": "run-" + contact + created, "contact": {"uuid": contact}, "created_on": created,
            "path": [{"node": n, "time": created} for n in path], "values": values}


def _msg(text, created, flow=REQ, direction="in", uid=None):
    return {"uuid": uid or (text + created), "direction": direction, "text": text,
            "created_on": created, "flow": {"uuid": flow} if flow else None}


# The people (times UTC; tonight's send at 23:00Z = 6:00 PM Eastern)
YES_TAP = "u-yes-tap"       # Yes first try, tapped twice
LATER = "u-later"           # Later, then the reminder two days on
OTHER_YES = "u-other-yes"   # "maybe" then "can I do it Sunday?" then "yes please"
ONLY_OTHER = "u-only-other"  # one unparseable reply, still waiting
SILENT = "u-silent"         # never answered
TEST = "u-test"             # a test account
TWICE = "u-twice"           # sent twice (a re-run): No first, then Yes
NO_ASK = "u-no-ask"         # user type the split does not route: no message, no row
NOT_IN_TABLE = "u-textit"   # not in the users table: TextIt answers

RUNS = [
    _run(YES_TAP, "2026-12-10T23:00:01Z", ["split", "ask-v", "wait-v", "link-v"],
         ("YES", "Yes", "2026-12-10T23:03:00Z")),
    _run(LATER, "2026-12-10T23:00:02Z", ["split", "ask-s", "wait-s", "later-s"],
         ("LATER", "Later", "2026-12-10T23:04:00Z")),
    _run(OTHER_YES, "2026-12-10T23:00:03Z",
         ["split", "ask-v", "wait-v", "reask-v", "wait-v", "reask-v", "wait-v", "link-v"],
         ("YES", "yes", "2026-12-10T23:10:00.500Z")),
    _run(ONLY_OTHER, "2026-12-10T23:00:04Z", ["split", "ask-v", "wait-v", "reask-v", "wait-v"],
         ("Other", "what is this", "2026-12-10T23:05:00Z")),
    _run(SILENT, "2026-12-10T23:00:05Z", ["split", "ask-s", "wait-s"]),
    _run(TEST, "2026-12-10T22:00:00Z", ["split", "ask-v", "wait-v", "link-v"],
         ("YES", "Yes", "2026-12-10T22:01:00Z")),
    _run(TWICE, "2026-12-10T23:00:06Z", ["split", "ask-v", "wait-v", "bye-v"],
         ("NO", "No", "2026-12-10T23:02:00Z")),
    _run(TWICE, "2026-12-11T23:00:00Z", ["split", "ask-v", "wait-v", "link-v"],
         ("YES", "Yes", "2026-12-11T23:01:00Z")),
    _run(NO_ASK, "2026-12-10T23:00:07Z", ["split"]),
    _run(NOT_IN_TABLE, "2026-12-10T23:00:08Z", ["split", "ask-s", "wait-s"]),
]
REMINDER_RUNS = [
    _run(LATER, "2026-12-12T23:00:00Z", ["rsplit", "rmsg-s"]),
    _run(SILENT, "2026-12-12T23:00:01Z", ["rsplit"]),  # nothing sent: not a reminder
]
MESSAGES = {
    OTHER_YES: [
        _msg("maybe", "2026-12-10T23:05:00Z"),
        _msg("can I do it Sunday?", "2026-12-10T23:07:00Z"),
        _msg("yes please", "2026-12-10T23:10:00.400Z"),
        _msg("thanks!", "2026-12-10T23:12:00Z", flow=None),             # after the flow: not its message
        _msg("Got it. Please reply", "2026-12-10T23:05:01Z", direction="out"),
        _msg("STOP", "2026-12-09T10:00:00Z", flow="f-other"),           # another flow
    ],
    ONLY_OTHER: [_msg("what is this", "2026-12-10T23:05:00Z")],
}
WHO = {
    YES_TAP: ("veteran", "va-baa", ""), LATER: ("student-med", "uab-birmingham", "no"),
    OTHER_YES: ("veteran", "va-baa", None), ONLY_OTHER: ("veteran", "va-phoenix", ""),
    SILENT: ("student-pa", "mcw-milwaukee", ""), TEST: ("veteran", "va-baa", "yes"),
    TWICE: ("veteran", "va-baa", ""),
}
TAPS = {YES_TAP: (2, "2026-12-10T23:03:30Z", "2026-12-11T14:15:00Z"),
        TWICE: (1, "2026-12-11T23:01:30Z", "2026-12-11T23:01:30Z")}


class Fakes:
    """TextIt, BigQuery and the users table, as the module reads them."""

    def __init__(self, runs=RUNS, reminders=REMINDER_RUNS, who=WHO, taps=TAPS, messages=MESSAGES,
                 textit_contacts=None, table_fails=False):
        self.runs, self.reminders, self.who, self.taps = runs, reminders, who, taps
        self.messages = messages
        self.textit_contacts = textit_contacts if textit_contacts is not None else {
            NOT_IN_TABLE: ("employee", "acme-co", "")}
        self.table_fails = table_fails
        self.bq_sql, self.message_reads, self.contact_reads = [], [], []

    def definition(self, flow):
        return {REQ: REQ_DEF, REM: REM_DEF}[flow]

    def iter_runs(self, flow, after=None):
        return iter({REQ: self.runs, REM: self.reminders}[flow])

    def bq(self, sql, params=None, project=None):
        self.bq_sql.append((sql, params, project))
        if "clicked_at" in sql:
            return {"rows": [[u, str(c), f, l] for u, (c, f, l) in self.taps.items()], "affected": 0}
        if self.table_fails:
            raise RuntimeError("Access Denied")
        asked = set(params["uuids"].split(","))
        return {"rows": [[u, *v] for u, v in self.who.items() if u in asked], "affected": 0}

    def pages(self, path, params):
        assert path == "messages.json"
        self.message_reads.append(dict(params))
        return iter(self.messages.get(params["contact"], []))

    def textit_get(self, url, params=None):
        assert url.endswith("/contacts.json"), url
        self.contact_reads.append(params["uuid"])
        got = self.textit_contacts.get(params["uuid"])
        if not got:
            return {"results": []}
        return {"results": [{"uuid": params["uuid"], "name": "never written", "urns": ["tel:+1555"],
                             "fields": {"usertype": got[0], "orgcode": got[1], "testaccount": got[2],
                                        "zipcode": "85001"}}]}

    def patch(self):
        return mock.patch.multiple(
            main, fetch_flow_definition=self.definition, iter_runs=self.iter_runs, _bq=self.bq,
            _iter_pages=self.pages, _textit_get=self.textit_get)


def build(fakes=None):
    fakes = fakes or Fakes()
    with fakes.patch():
        rows, stats = main.build_v2_rows(sleep=lambda s: None)
    return {r["UUID"]: r for r in rows}, rows, stats, fakes


# ---------------------------------------------------------------- E1: the row builder
class TestRows(unittest.TestCase):
    def test_headings_fixed_in_conversation_order(self):
        self.assertEqual(main.V2_HEADERS, HEADINGS)
        by, rows, _, _ = build()
        for r in rows:
            self.assertEqual(list(r), HEADINGS)

    def test_yes_with_taps(self):
        r = build()[0][YES_TAP]
        self.assertEqual(r["User type"], "veteran")
        self.assertEqual(r["Org code"], "va-baa")
        self.assertEqual(r["Request sent (ET)"], "2026-12-10T23:00:01Z")
        self.assertEqual((r["Answer"], r["Answered (ET)"]), ("Yes", "2026-12-10T23:03:00Z"))
        self.assertEqual(r["Other replies"], "")
        self.assertEqual(r["Reminder sent (ET)"], "")
        self.assertEqual((r["Link taps"], r["First tap (ET)"], r["Last tap (ET)"]),
                         (2, "2026-12-10T23:03:30Z", "2026-12-11T14:15:00Z"))

    def test_later_with_reminder(self):
        r = build()[0][LATER]
        self.assertEqual((r["Answer"], r["Answered (ET)"]), ("Later", "2026-12-10T23:04:00Z"))
        self.assertEqual(r["Reminder sent (ET)"], "2026-12-12T23:00:00Z")
        self.assertEqual((r["Link taps"], r["First tap (ET)"], r["Last tap (ET)"]), (0, "", ""))

    def test_other_then_yes_keeps_the_other_replies_not_the_yes(self):
        r = build()[0][OTHER_YES]
        self.assertEqual(r["Answer"], "Yes")
        self.assertEqual(r["Other replies"], "maybe | can I do it Sunday?")

    def test_a_reply_only_of_other(self):
        r = build()[0][ONLY_OTHER]
        self.assertEqual((r["Answer"], r["Answered (ET)"]), ("Other", "2026-12-10T23:05:00Z"))
        self.assertEqual(r["Other replies"], "what is this")

    def test_no_answer(self):
        r = build()[0][SILENT]
        self.assertEqual((r["Answer"], r["Answered (ET)"], r["Other replies"]), ("No answer", "", ""))
        self.assertEqual(r["Reminder sent (ET)"], "")  # its reminder run sent nothing

    def test_test_contact_left_out(self):
        by, _, stats, _ = build()
        self.assertNotIn(TEST, by)
        self.assertEqual(stats["testimonial_v2_test_left_out"], 1)

    def test_person_with_two_runs_one_row(self):
        by, rows, _, _ = build()
        self.assertEqual(sum(1 for r in rows if r["UUID"] == TWICE), 1)
        r = by[TWICE]
        self.assertEqual(r["Request sent (ET)"], "2026-12-10T23:00:06Z")  # the earliest
        self.assertEqual((r["Answer"], r["Answered (ET)"]), ("Yes", "2026-12-11T23:01:00Z"))  # the latest
        self.assertEqual(r["Other replies"], "")

    def test_run_that_never_asked_is_not_a_row(self):
        self.assertNotIn(NO_ASK, build()[0])

    def test_one_row_per_person_asked(self):
        by, rows, stats, _ = build()
        asked = {r["contact"]["uuid"] for r in RUNS} - {NO_ASK, TEST}
        self.assertEqual(set(by), asked)
        self.assertEqual(len(rows), len(asked))
        self.assertEqual(stats["testimonial_v2_rows"], len(asked))

    def test_order_is_the_order_the_requests_went_out(self):
        _, rows, _, _ = build()
        self.assertEqual([r["UUID"] for r in rows],
                         [YES_TAP, LATER, OTHER_YES, ONLY_OTHER, SILENT, TWICE, NOT_IN_TABLE])

    def test_a_later_send_adds_rows_at_the_bottom_and_moves_none(self):
        _, before, _, _ = build()
        later = _run("u-friday", "2026-12-11T23:30:00Z", ["split", "ask-v", "wait-v"])
        who = dict(WHO, **{"u-friday": ("veteran", "va-baa", "")})
        _, after, _, _ = build(Fakes(runs=RUNS + [later], who=who))
        self.assertEqual([r["UUID"] for r in after[:len(before)]], [r["UUID"] for r in before])
        self.assertEqual(after[-1]["UUID"], "u-friday")

    def test_messages_read_only_for_people_who_passed_the_reask(self):
        _, _, _, f = build()
        self.assertEqual(sorted(p["contact"] for p in f.message_reads), sorted([OTHER_YES, ONLY_OTHER]))
        for p in f.message_reads:
            self.assertIn("after", p)

    def test_counts(self):
        _, _, stats, _ = build()
        self.assertEqual(stats["testimonial_v2_answered"], 5)
        self.assertEqual(stats["testimonial_v2_reminded"], 1)
        self.assertEqual(stats["testimonial_v2_tapped"], 2)

    def test_unknown_category_is_shown_as_stored(self):
        run = _run("u-x", "2026-12-10T23:00:00Z", ["wait-v"], ("Maybe", "m", "2026-12-10T23:01:00Z"))
        self.assertEqual(main.v2_answer(run)[0], "Maybe")
        nr = _run("u-x", "2026-12-10T23:00:00Z", ["wait-v"], ("No Response", "", "2026-12-10T23:01:00Z"))
        self.assertEqual(main.v2_answer(nr), ("", "", ""))


class TestOtherReplies(unittest.TestCase):
    def test_the_answer_is_dropped_by_time_not_by_text(self):
        # the flow saves the matched word ("yes"); the person typed "yes please"
        run = _run("u", "2026-12-10T23:00:00Z", ["wait-v"], ("YES", "yes", "2026-12-10T23:02:00.300Z"))
        msgs = [_msg("hmm", "2026-12-10T23:01:00Z"), _msg("yes please", "2026-12-10T23:02:00.200Z")]
        self.assertEqual(main.v2_other_replies([run], msgs, REQ), "hmm")

    def test_two_runs_each_drop_their_own_answer(self):
        r1 = _run("u", "2026-12-10T23:00:00Z", ["wait-v"], ("LATER", "Later", "2026-12-10T23:01:00Z"))
        r2 = _run("u", "2026-12-11T23:00:00Z", ["wait-v"], ("NO", "no", "2026-12-11T23:03:00Z"))
        msgs = [_msg("Later", "2026-12-10T23:00:59Z"), _msg("who is this", "2026-12-11T23:02:00Z"),
                _msg("no thanks", "2026-12-11T23:02:59Z")]
        self.assertEqual(main.v2_other_replies([r1, r2], msgs, REQ), "who is this")

    def test_oldest_first_and_repeats_in_a_row_once(self):
        run = _run("u", "2026-12-10T23:00:00Z", ["wait-v"], ("Other", "b", "2026-12-10T23:03:00Z"))
        msgs = [_msg("b", "2026-12-10T23:03:00Z"), _msg("a", "2026-12-10T23:01:00Z"),
                _msg("a", "2026-12-10T23:02:00Z")]
        self.assertEqual(main.v2_other_replies([run], msgs, REQ), "a | b")


# ---------------------------------------------------------------- who
class TestWho(unittest.TestCase):
    def test_from_the_table_then_textit_for_the_rest(self):
        by, _, stats, f = build()
        self.assertEqual(f.contact_reads, [NOT_IN_TABLE])
        self.assertEqual((by[NOT_IN_TABLE]["User type"], by[NOT_IN_TABLE]["Org code"]),
                         ("employee", "acme-co"))
        self.assertEqual(stats["testimonial_v2_no_type_or_org"], 0)
        table_q = [q for q in f.bq_sql if "userType" in q[0]]
        self.assertEqual(len(table_q), 1)
        self.assertEqual(table_q[0][2], "proj-1")
        self.assertNotIn(NO_ASK, table_q[0][1]["uuids"].split(","))

    def test_only_type_and_org_are_written(self):
        by, _, _, _ = build()
        for v in by[NOT_IN_TABLE].values():
            self.assertNotIn(str(v), ("never written", "tel:+1555", "85001"))

    def test_table_failure_falls_back_to_textit_and_notes_it(self):
        f = Fakes(table_fails=True, textit_contacts={u: v for u, v in WHO.items()} | {
            NOT_IN_TABLE: ("employee", "acme-co", "")})
        by, _, stats, f = build(f)
        self.assertEqual(by[YES_TAP]["User type"], "veteran")
        self.assertNotIn(TEST, by)
        self.assertIn("users table not read", stats["testimonial_v2_notes"])

    def test_textit_reads_capped_and_paced(self):
        many = [_run(f"u-{i:03d}", f"2026-12-10T23:{i % 60:02d}:00Z", ["wait-v"]) for i in range(40)]
        f = Fakes(runs=many, who={}, textit_contacts={})
        sleeps = []
        with f.patch():
            _, stats = main.build_v2_rows(sleep=sleeps.append)
        self.assertEqual(len(f.contact_reads), main.V2_CONTACT_CAP)
        self.assertEqual(sleeps, [main.V2_CONTACT_PACE_SEC] * (main.V2_CONTACT_CAP - 1))
        self.assertIn("10 people not looked up", stats["testimonial_v2_notes"])
        self.assertEqual(stats["testimonial_v2_no_type_or_org"], 40)
        self.assertEqual(stats["testimonial_v2_rows"], 40)

    def test_no_users_table_setting_uses_textit_only(self):
        f = Fakes(textit_contacts={u: v for u, v in WHO.items()} | {NOT_IN_TABLE: ("employee", "acme-co", "")})
        with mock.patch.object(main, "TESTIMONIAL_V2_USERS_TABLE", None):
            by, _, _, f = build(f)
        self.assertFalse([q for q in f.bq_sql if "userType" in q[0]])
        self.assertEqual(by[LATER]["User type"], "student-med")


# ---------------------------------------------------------------- taps
class TestTaps(unittest.TestCase):
    def test_query_counts_only_known_taps_of_the_video_link(self):
        _, _, _, f = build()
        q = [q for q in f.bq_sql if "clicked_at" in q[0]]
        self.assertEqual(len(q), 1)
        sql, params, project = q[0]
        self.assertIn("known = TRUE", sql)
        self.assertIn("source = @source", sql)
        self.assertIn("`proj-1.OPS.clicks`", sql)
        self.assertEqual(params, {"source": "video-testimonials"})
        self.assertEqual(project, "proj-1")

    def test_a_person_with_no_known_tap_reads_zero(self):
        # an unknown tap (known = FALSE) never reaches the module: the query leaves it out
        self.assertEqual(build()[0][SILENT]["Link taps"], 0)


# ---------------------------------------------------------------- cells
class TestCells(unittest.TestCase):
    def test_times_are_eastern_date_time_numbers(self):
        # 2026-12-10 23:00:00Z = 6:00 PM Eastern (EST) on 12-10
        self.assertAlmostEqual(main.v2_serial("2026-12-10T23:00:00Z"), 46366 + 18 / 24, places=6)
        # summer: 2026-07-01 16:00Z = 12:00 PM Eastern (EDT)
        self.assertAlmostEqual(main.v2_serial("2026-07-01T16:00:00Z"), 46204 + 0.5, places=6)
        self.assertEqual(main.v2_serial(""), "")

    def test_cells_keep_text_as_text_and_counts_as_numbers(self):
        by, _, _, _ = build()
        cells = main.v2_cells(by[YES_TAP])
        self.assertEqual(cells[0], YES_TAP)
        self.assertEqual(cells[8], 2)
        for i in (3, 5, 9, 10):
            self.assertIsInstance(cells[i], float)
        self.assertEqual(main.v2_cells(by[SILENT])[5], "")

    def test_display_reads_as_the_framework(self):
        by, _, _, _ = build()
        d = main.v2_display(by[YES_TAP])
        self.assertEqual(d["Request sent (ET)"], "12/10/2026 6:00 PM")
        self.assertEqual(d["Last tap (ET)"], "12/11/2026 9:15 AM")


# ---------------------------------------------------------------- the writer
class FakeSheet:
    def __init__(self, tabs=None):
        self.tabs_ = tabs if tabs is not None else {}
        self.calls = []

    def tabs(self):
        self.calls.append(("tabs",))
        return self.tabs_

    def batch(self, reqs):
        self.calls.append(("batch", reqs))
        if reqs and "addSheet" in reqs[0]:
            return {"replies": [{"addSheet": {"properties": {"sheetId": 77}}}]}
        return {}

    def put(self, rng, values):
        self.calls.append(("put", rng, values))

    def clear(self, rng):
        self.calls.append(("clear", rng))


def _formats(calls):
    return [r for c in calls if c[0] == "batch" for r in c[1] if "addSheet" not in r]


class TestWriter(unittest.TestCase):
    def setUp(self):
        _, self.rows, _, _ = build()

    def test_creates_the_tab_when_missing(self):
        s = FakeSheet({"Requests": {"sheetId": 0, "title": "Requests",
                                    "gridProperties": {"rowCount": 1000, "columnCount": 26}}})
        res = main.write_v2_tab(s, "V2 Testimonial Requests", self.rows)
        self.assertTrue(res["created"])
        add = s.calls[1][1][0]["addSheet"]["properties"]
        self.assertEqual(add["title"], "V2 Testimonial Requests")
        self.assertEqual(add["gridProperties"]["frozenRowCount"], 1)
        # the V1 tab is never named in any call
        self.assertNotIn("Requests'!", str([c for c in s.calls if c[0] in ("put", "clear")]).replace("V2 Testimonial Requests'!", ""))

    def test_writes_a1_to_k_whole_header_first(self):
        s = FakeSheet({"V2 Testimonial Requests": {"sheetId": 5, "gridProperties": {"rowCount": 1000,
                                                                                    "columnCount": 26}}})
        main.write_v2_tab(s, "V2 Testimonial Requests", self.rows)
        put = [c for c in s.calls if c[0] == "put"]
        self.assertEqual(len(put), 1)
        self.assertEqual(put[0][1], f"'V2 Testimonial Requests'!A1:K{len(self.rows) + 1}")
        self.assertEqual(put[0][2][0], HEADINGS)
        self.assertEqual(len(put[0][2]), len(self.rows) + 1)
        for v in put[0][2]:
            self.assertEqual(len(v), 11)

    def test_clears_only_a_to_k_below_the_rows(self):
        s = FakeSheet({"V2 Testimonial Requests": {"sheetId": 5, "gridProperties": {"rowCount": 1000,
                                                                                    "columnCount": 26}}})
        main.write_v2_tab(s, "V2 Testimonial Requests", self.rows)
        clears = [c[1] for c in s.calls if c[0] == "clear"]
        self.assertEqual(clears, [f"'V2 Testimonial Requests'!A{len(self.rows) + 2}:K1000"])

    def test_formats_touch_only_columns_a_to_k(self):
        s = FakeSheet({"V2 Testimonial Requests": {"sheetId": 5, "gridProperties": {"rowCount": 1000,
                                                                                    "columnCount": 26}}})
        main.write_v2_tab(s, "V2 Testimonial Requests", self.rows)
        for r in _formats(s.calls):
            if "repeatCell" in r:
                rng = r["repeatCell"]["range"]
                self.assertEqual(rng["sheetId"], 5)
                self.assertLessEqual(rng["endColumnIndex"], 11)
            if "updateDimensionProperties" in r:
                self.assertLessEqual(r["updateDimensionProperties"]["range"]["endIndex"], 11)

    def test_the_formats(self):
        reqs = main.v2_format_requests(5, 300)
        frozen = [r for r in reqs if "updateSheetProperties" in r]
        self.assertEqual(frozen[0]["updateSheetProperties"]["properties"]["gridProperties"]["frozenRowCount"], 1)

        def rc(field):
            return [r["repeatCell"] for r in reqs if "repeatCell" in r
                    and r["repeatCell"]["fields"] == f"userEnteredFormat.{field}"]
        bold = rc("textFormat.bold")
        self.assertEqual([(b["range"]["startRowIndex"], b["range"]["endRowIndex"]) for b in bold], [(0, 1)])
        wraps = [(w["range"]["startRowIndex"], w["range"]["startColumnIndex"], w["range"]["endColumnIndex"],
                  w["cell"]["userEnteredFormat"]["wrapStrategy"]) for w in rc("wrapStrategy")]
        self.assertEqual(wraps, [(1, 0, 11, "CLIP"), (1, 6, 7, "WRAP"), (0, 0, 11, "WRAP")])
        top = rc("verticalAlignment")
        self.assertEqual((top[0]["range"]["startRowIndex"], top[0]["range"]["endRowIndex"],
                          top[0]["range"]["endColumnIndex"]), (0, 300, 11))
        nf = rc("numberFormat")
        self.assertEqual([n["range"]["startColumnIndex"] for n in nf], [3, 5, 7, 9, 10])
        for n in nf:
            self.assertEqual(n["range"]["startRowIndex"], 1)
            self.assertEqual(n["cell"]["userEnteredFormat"]["numberFormat"],
                             {"type": "DATE_TIME", "pattern": "m/d/yyyy h:mm AM/PM"})
        widths = [r["updateDimensionProperties"] for r in reqs if "updateDimensionProperties" in r]
        self.assertEqual([w["properties"]["pixelSize"] for w in widths], main.V2_WIDTHS)
        self.assertEqual([w["range"]["startIndex"] for w in widths], list(range(11)))
        self.assertGreaterEqual(main.V2_WIDTHS[0], 270)  # a uuid, whole

    def test_grows_a_small_grid_and_keeps_a_wide_one(self):
        s = FakeSheet({"V2 Testimonial Requests": {"sheetId": 5, "gridProperties": {"rowCount": 2,
                                                                                    "columnCount": 11}}})
        main.write_v2_tab(s, "V2 Testimonial Requests", self.rows)
        grow = [r for r in _formats(s.calls) if "updateSheetProperties" in r
                and "rowCount" in r["updateSheetProperties"]["fields"]]
        self.assertEqual(grow[0]["updateSheetProperties"]["properties"]["gridProperties"],
                         {"rowCount": len(self.rows) + 101, "columnCount": 11})

    def test_an_empty_log_writes_the_header_and_clears_the_sample_row(self):
        s = FakeSheet({"V2 Testimonial Requests": {"sheetId": 5, "gridProperties": {"rowCount": 1000,
                                                                                    "columnCount": 26}}})
        main.write_v2_tab(s, "V2 Testimonial Requests", [])
        self.assertEqual([c for c in s.calls if c[0] == "put"][0][1:], ("'V2 Testimonial Requests'!A1:K1",
                                                                         [HEADINGS]))
        self.assertEqual([c[1] for c in s.calls if c[0] == "clear"], ["'V2 Testimonial Requests'!A2:K1000"])

    def test_a_refused_write_names_the_sharing(self):
        class R:
            status_code, text, content = 403, "PERMISSION_DENIED", b"x"
        http = mock.Mock()
        http.request.return_value = R()
        sheet = main.V2Sheet("book-1", token="tok", session=http)
        with self.assertRaises(main.V2SheetError) as e:
            sheet.tabs()
        self.assertIn("editor", str(e.exception))


# ---------------------------------------------------------------- the pass and the endpoint
class TestPass(unittest.TestCase):
    def test_dry_run_makes_no_sheet_call(self):
        f = Fakes()
        with f.patch(), mock.patch.object(main, "V2Sheet") as S:
            stats = main.run_testimonial_v2(dry_run=True, sleep=lambda s: None)
        S.assert_not_called()
        self.assertEqual(len(stats["testimonial_v2_preview"]), 7)
        self.assertEqual(list(stats["testimonial_v2_preview"][0]), HEADINGS)

    def test_a_pass_writes_the_tab_named_by_the_setting(self):
        f, s = Fakes(), FakeSheet()
        with f.patch():
            stats = main.run_testimonial_v2(sheet=s, sleep=lambda x: None)
        self.assertTrue(stats["testimonial_v2_tab_created"])
        self.assertEqual([c for c in s.calls if c[0] == "put"][0][1][:26], "'V2 Testimonial Requests'!")

    def test_unset_settings_skip_the_pass(self):
        for name in ("TESTIMONIAL_V2_FLOW", "TESTIMONIAL_V2_TAB", "TESTIMONIAL_V2_CLICKS_TABLE",
                     "TESTIMONIAL_SHEET_ID"):
            with mock.patch.object(main, name, None):
                self.assertEqual(main.run_testimonial_v2(), {})
                r = main.app.test_client().post("/run-testimonial-v2", json={})
                self.assertEqual(r.status_code, 400)

    def test_no_reminder_setting_leaves_the_column_blank(self):
        f = Fakes()
        with mock.patch.object(main, "TESTIMONIAL_V2_REMINDER_FLOW", None):
            by, _, _, _ = build(f)
        self.assertEqual(by[LATER]["Reminder sent (ET)"], "")

    def test_endpoint_dry_run(self):
        f = Fakes()
        with f.patch(), mock.patch.object(main.time, "sleep"):
            r = main.app.test_client().post("/run-testimonial-v2", json={"dry_run": True})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.get_json()["testimonial_v2_rows"], 7)

    def test_endpoint_sharing_refusal_is_403_with_the_reason(self):
        f = Fakes()
        with f.patch(), mock.patch.object(main.time, "sleep"), \
                mock.patch.object(main, "V2Sheet", side_effect=main.V2SheetError("must be an editor")):
            r = main.app.test_client().post("/run-testimonial-v2", json={})
        self.assertEqual(r.status_code, 403)
        self.assertIn("editor", r.get_json()["error"])

    def test_nightly_run_calls_the_pass_last(self):
        order = []
        names = ["sheet_watermark", "collect_partner", "existing_flow_uuids", "iter_runs",
                 "existing_referral_uuids", "collect_yes_outreach", "run_testimonial", "run_survey",
                 "run_acmf_survey", "run_testimonial_v2"]
        fakes = {"sheet_watermark": None, "collect_partner": {}, "existing_flow_uuids": {},
                 "iter_runs": iter(()), "existing_referral_uuids": {}, "collect_yes_outreach": {},
                 "run_testimonial": {}, "run_survey": {}, "run_acmf_survey": {},
                 "run_testimonial_v2": {"testimonial_v2_rows": 3}}

        def rec(n):
            def f(*a, **k):
                order.append(n)
                return fakes[n]
            return f
        with mock.patch.multiple(main, **{n: rec(n) for n in names}):
            stats = main.run_ingest()
        self.assertEqual(order[-1], "run_testimonial_v2")
        self.assertEqual(stats["testimonial_v2_rows"], 3)


if __name__ == "__main__":
    unittest.main()
