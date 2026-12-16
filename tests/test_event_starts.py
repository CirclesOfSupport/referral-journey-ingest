"""Unit tests for the event reminder and day-after starts (ITDO-586). Synthetic data only — no network.
Run from the repo root:  python -m unittest discover -s tests
"""
import os
import sys
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

for k, v in {
    "YELLOW_FLOW": "f-yellow", "ACMF_FLOW": "f-acmf", "V4W_FLOW": "f-v4w",
    "YES_FLOW": "f-yes", "SHEET_SERVICE": "https://sheets.test", "SHEET_ID": "sheet-1",
    "ACMF_DECLINED_FLOW": "f-survey", "ACMF_NR_FLOW": "",
    "ACMF_SURVEY_TAB": "ACMF Survey Responses", "TEXTIT_TOKEN": "t",
}.items():
    os.environ.setdefault(k, v)
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from src import main  # noqa: E402

UTC = timezone.utc
SCHEDULE = ("_2=2026-12-17T17:00Z/2026-12-18T16:30Z/2026-12-19T19:00Z;"
            "_3=2026-12-18T14:00Z/2026-12-19T16:00Z/2026-12-20T16:00Z")
REM2 = datetime(2026, 12, 17, 17, 0, tzinfo=UTC)
EVENT2 = datetime(2026, 12, 18, 16, 30, tzinfo=UTC)
DAY2 = datetime(2026, 12, 19, 19, 0, tzinfo=UTC)
SENT = datetime(2026, 12, 16, 17, 0, tzinfo=UTC)

_PATCHES = [
    mock.patch.object(main, "EVENT_MAIN_FLOW", "f-main"),
    mock.patch.object(main, "EVENT_REMINDER_FLOW", "f-rem"),
    mock.patch.object(main, "EVENT_DAYAFTER_FLOW", "f-day"),
    mock.patch.object(main, "EVENT_SCHEDULE", SCHEDULE),
    mock.patch.object(main, "EVENT_STARTS_LIVE", False),
    mock.patch.object(main, "ACMF_INTERRUPT_RULES", "f-checkin:6,f-resources:24"),
]


def setUpModule():
    for p in _PATCHES:
        p.start()


def tearDownModule():
    for p in _PATCHES:
        p.stop()


def iso(dt):
    return dt.isoformat().replace("+00:00", "Z")


def main_run(uid, attend=None, row="_2", created=SENT, run_uuid=None):
    values = {}
    if row is not None:
        values["event_row"] = {"value": row, "category": "All Responses", "time": iso(created)}
    if attend is not None:
        values["attend"] = {"value": "1", "category": attend, "time": iso(created + timedelta(minutes=5))}
    return {"uuid": run_uuid or f"run-{uid}-{created.isoformat()}", "contact": {"uuid": uid},
            "flow": {"uuid": "f-main"}, "created_on": iso(created), "values": values}


class FakeTextIt:
    """Stands in for TextIt: main-flow runs, each contact's runs, contacts and messages, and
    records every flow start."""

    def __init__(self, runs, contact_runs=None, contacts=None, messages=None):
        self.runs = runs
        self.contact_runs = contact_runs or {}
        self.contacts = contacts or {}
        self.messages = messages or {}
        self.posts = []
        self.reads = []

    def iter_runs(self, flow_uuid, after=None):
        assert flow_uuid == "f-main"
        return iter(self.runs)

    def iter_pages(self, path, params):
        self.reads.append((path, dict(params)))
        if path == "runs.json":
            assert "flow" not in params  # TextIt refuses contact + flow
            return iter(self.contact_runs.get(params["contact"], []))
        if path == "contacts.json":
            uid = params["uuid"]
            c = self.contacts.get(uid, {"uuid": uid, "status": "active", "flow": None, "fields": {}})
            return iter([c])
        if path == "messages.json":
            return iter(self.messages.get(params["contact"], []))
        raise AssertionError(path)

    def post(self, path, body):
        self.posts.append((path, body))
        return {}

    def run(self, now, live=False):
        with mock.patch.object(main, "iter_runs", self.iter_runs), \
                mock.patch.object(main, "_iter_pages", self.iter_pages), \
                mock.patch.object(main, "_textit_post", self.post):
            return main.run_event_starts(now=now, live=live, sleep=lambda s: None)


def decisions(stats, start=None):
    return {(d["uuid"], d["start"]): d for d in stats["decisions"] if start in (None, d["start"])}


class Schedule(unittest.TestCase):
    def test_reads_rows(self):
        s = main.event_schedule(SCHEDULE)
        self.assertEqual(s["_2"]["reminder"], REM2)
        self.assertEqual(s["_2"]["event"], EVENT2)
        self.assertEqual(s["_2"]["dayafter"], DAY2)
        self.assertEqual(set(s), {"_2", "_3"})

    def test_bad_values_raise(self):
        for bad in ["", "_2=2026-12-17T17:00Z/2026-12-18T16:30Z",
                    "2=2026-12-17T17:00Z/2026-12-18T16:30Z/2026-12-19T19:00Z",
                    "_2=2026-12-18T17:00Z/2026-12-17T16:30Z/2026-12-19T19:00Z",
                    "_2=2026-12-17T17:00/2026-12-18T16:30/2026-12-19T19:00",
                    SCHEDULE + ";_2=2026-12-17T17:00Z/2026-12-18T16:30Z/2026-12-19T19:00Z"]:
            with self.assertRaises(ValueError, msg=bad):
                main.event_schedule(bad)


class WindowEdges(unittest.TestCase):
    times = main.event_schedule(SCHEDULE)["_2"]

    def slot(self, start, now):
        return main.event_slot(now, *main.event_window(self.times, start))

    def test_reminder_edges(self):
        s = timedelta(seconds=1)
        self.assertEqual(self.slot("reminder", REM2 - s), "not yet due")
        self.assertEqual(self.slot("reminder", REM2), "due")
        self.assertEqual(self.slot("reminder", EVENT2 - s), "due")
        self.assertEqual(self.slot("reminder", EVENT2), "just closed")
        self.assertEqual(self.slot("reminder", EVENT2 + timedelta(hours=1) - s), "just closed")
        self.assertEqual(self.slot("reminder", EVENT2 + timedelta(hours=1)), "closed")

    def test_dayafter_edges(self):
        s = timedelta(seconds=1)
        close = DAY2 + timedelta(hours=10)
        self.assertEqual(self.slot("dayafter", DAY2 - s), "not yet due")
        self.assertEqual(self.slot("dayafter", DAY2), "due")
        self.assertEqual(self.slot("dayafter", close - s), "due")
        self.assertEqual(self.slot("dayafter", close), "just closed")
        self.assertEqual(self.slot("dayafter", close + timedelta(hours=1)), "closed")


class WhoIsIn(unittest.TestCase):
    def test_yes_and_maybe_in_no_other_and_silent_out(self):
        people, out = main.event_people([
            main_run("yes", "Yes"), main_run("maybe", "Maybe/Unsure", row="_3"),
            main_run("no", "No"), main_run("other", "Other"), main_run("silent"),
        ])
        self.assertEqual(set(people), {"yes", "maybe"})
        self.assertEqual(people["maybe"]["row"], "_3")
        self.assertEqual(out, {"attend No": 1, "attend Other": 1, "no attend answer": 1})

    def test_latest_run_with_an_answer_decides(self):
        later = SENT + timedelta(hours=3)
        people, out = main.event_people([
            main_run("a", "Yes", created=SENT), main_run("a", "No", created=later),
            main_run("b", "No", created=SENT), main_run("b", "Yes", row="_3", created=later),
            main_run("c", "Yes", created=SENT), main_run("c", None, created=later),
        ])
        self.assertNotIn("a", people)
        self.assertEqual(people["b"]["row"], "_3")
        self.assertIn("c", people)  # a later run with no answer does not undo the Yes

    def test_no_event_row_is_out(self):
        people, out = main.event_people([main_run("x", "Yes", row=None)])
        self.assertEqual(people, {})
        self.assertEqual(out, {"no event row": 1})


class Decisions(unittest.TestCase):
    def test_not_yet_due_reads_nothing(self):
        t = FakeTextIt([main_run("a", "Yes")])
        stats = t.run(REM2 - timedelta(minutes=55))
        d = decisions(stats)
        self.assertEqual(d[("a", "reminder")]["decision"], "not yet due")
        self.assertEqual(d[("a", "reminder")]["due"], REM2.isoformat())
        self.assertEqual(d[("a", "dayafter")]["decision"], "not yet due")
        self.assertEqual(t.reads, [])
        self.assertEqual(stats["event_would_start"], 0)

    def test_due_and_free_would_start_in_dry_run(self):
        t = FakeTextIt([main_run("a", "Yes"), main_run("b", "Maybe/Unsure")])
        stats = t.run(REM2 + timedelta(minutes=5), live=False)
        d = decisions(stats, "reminder")
        self.assertEqual(d[("a", "reminder")]["decision"], "would start")
        self.assertEqual(d[("b", "reminder")]["decision"], "would start")
        self.assertEqual(t.posts, [])
        self.assertEqual(stats["event_would_start"], 2)

    def test_live_starts_with_params_per_row_and_excludes_active(self):
        t = FakeTextIt([main_run("a", "Yes"), main_run("b", "Maybe/Unsure"),
                        main_run("c", "Yes", row="_3")])
        # 2026-12-18 16:05Z: row _2's reminder (17:00Z on the 17th) and row _3's (14:00Z) both due
        stats = t.run(datetime(2026, 12, 18, 16, 5, tzinfo=UTC), live=True)
        self.assertEqual(stats["event_started"], 3)
        bodies = sorted((b["params"]["event_row"], tuple(b["contacts"])) for p, b in t.posts)
        self.assertEqual(bodies, [("_2", ("a", "b")), ("_3", ("c",))])
        for path, body in t.posts:
            self.assertEqual(path, "flow_starts.json")
            self.assertEqual(body["flow"], "f-rem")
            self.assertIs(body["exclude_active"], True)

    def test_already_started_is_never_started_again(self):
        t = FakeTextIt([main_run("a", "Yes")], contact_runs={
            "a": [{"flow": {"uuid": "f-rem"}, "created_on": iso(REM2 + timedelta(minutes=5))}]})
        stats = t.run(REM2 + timedelta(hours=1, minutes=5), live=True)
        self.assertEqual(decisions(stats)[("a", "reminder")]["decision"], "already started")
        self.assertEqual(t.posts, [])
        # it was decided before the contact was read
        self.assertNotIn("contacts.json", [p for p, _ in t.reads])

    def test_other_flows_runs_do_not_count_as_started(self):
        t = FakeTextIt([main_run("a", "Yes")], contact_runs={
            "a": [{"flow": {"uuid": "f-main"}}, {"flow": {"uuid": "f-day"}}]})
        stats = t.run(REM2 + timedelta(minutes=5), live=True)
        self.assertEqual(decisions(stats)[("a", "reminder")]["decision"], "start")

    def test_in_unlisted_flow_is_not_now(self):
        t = FakeTextIt([main_run("a", "Yes")], contacts={
            "a": {"uuid": "a", "status": "active", "flow": {"uuid": "f-main", "name": "Pilot main"}}})
        stats = t.run(REM2 + timedelta(minutes=5), live=True)
        d = decisions(stats)[("a", "reminder")]
        self.assertEqual(d["decision"], "not now")
        self.assertIn("Pilot main", d["reason"])
        self.assertEqual(t.posts, [])

    def test_listed_flow_quiet_is_interrupted_without_exclude_active(self):
        t = FakeTextIt([main_run("a", "Yes")], contacts={
            "a": {"uuid": "a", "status": "active", "flow": {"uuid": "f-checkin", "name": "Check-in"}}},
            messages={"a": [{"created_on": iso(REM2 - timedelta(hours=7))}]})
        stats = t.run(REM2 + timedelta(minutes=5), live=True)
        self.assertEqual(decisions(stats)[("a", "reminder")]["decision"], "start")
        self.assertEqual(len(t.posts), 1)
        self.assertIs(t.posts[0][1]["exclude_active"], False)

    def test_listed_flow_recent_is_not_now(self):
        t = FakeTextIt([main_run("a", "Yes")], contacts={
            "a": {"uuid": "a", "status": "active", "flow": {"uuid": "f-checkin", "name": "Check-in"}}},
            messages={"a": [{"created_on": iso(REM2 - timedelta(hours=5))}]})
        stats = t.run(REM2 + timedelta(minutes=5), live=True)
        d = decisions(stats)[("a", "reminder")]
        self.assertEqual((d["decision"], d["reason"]), ("not now", "mid-conversation in Check-in"))
        self.assertEqual(t.posts, [])

    def test_stopped_contact_skipped(self):
        t = FakeTextIt([main_run("a", "Yes")], contacts={"a": {"uuid": "a", "status": "stopped"}})
        stats = t.run(REM2 + timedelta(minutes=5), live=True)
        self.assertEqual(decisions(stats)[("a", "reminder")]["decision"], "skip")
        self.assertEqual(t.posts, [])

    def test_test_account_flagged_not_dropped(self):
        t = FakeTextIt([main_run("a", "Yes")], contacts={
            "a": {"uuid": "a", "status": "active", "flow": None, "fields": {"testaccount": "yes"}}})
        stats = t.run(REM2 + timedelta(minutes=5))
        d = decisions(stats)[("a", "reminder")]
        self.assertEqual(d["decision"], "would start")
        self.assertTrue(d["test_account"])

    def test_dayafter_uses_its_own_flow(self):
        t = FakeTextIt([main_run("a", "Yes")], contact_runs={"a": [{"flow": {"uuid": "f-rem"}}]})
        stats = t.run(DAY2 + timedelta(minutes=5), live=True)
        d = decisions(stats)
        self.assertEqual(d[("a", "reminder")]["decision"], "closed")
        self.assertEqual(d[("a", "dayafter")]["decision"], "start")
        self.assertEqual(t.posts[0][1]["flow"], "f-day")
        self.assertEqual(t.posts[0][1]["params"], {"event_row": "_2"})

    def test_missed_logged_only_in_the_hour_after_close(self):
        t = FakeTextIt([main_run("a", "Yes")])
        stats = t.run(EVENT2 + timedelta(minutes=35), live=True)
        self.assertEqual(decisions(stats)[("a", "reminder")]["decision"], "missed")
        self.assertEqual(t.posts, [])
        t2 = FakeTextIt([main_run("a", "Yes")])
        stats = t2.run(EVENT2 + timedelta(hours=1, minutes=35), live=True)
        self.assertEqual(decisions(stats)[("a", "reminder")]["decision"], "closed")
        self.assertEqual(t2.reads, [])

    def test_started_then_closed_is_not_missed(self):
        t = FakeTextIt([main_run("a", "Yes")], contact_runs={"a": [{"flow": {"uuid": "f-rem"}}]})
        stats = t.run(EVENT2 + timedelta(minutes=35))
        self.assertEqual(decisions(stats)[("a", "reminder")]["decision"], "already started")

    def test_row_missing_from_schedule_is_skipped(self):
        t = FakeTextIt([main_run("a", "Yes", row="_7")])
        stats = t.run(REM2 + timedelta(minutes=5), live=True)
        d = decisions(stats)[("a", "reminder")]
        self.assertEqual((d["decision"], d["reason"]), ("skip", "event row not in EVENT_SCHEDULE"))

    def test_batches_of_at_most_100(self):
        runs = [main_run(f"c{i:03d}", "Yes") for i in range(250)]
        t = FakeTextIt(runs)
        t.run(REM2 + timedelta(minutes=5), live=True)
        self.assertEqual([len(b["contacts"]) for _, b in t.posts], [100, 100, 50])
        self.assertTrue(all(b["params"] == {"event_row": "_2"} for _, b in t.posts))

    def test_dry_run_endpoint_never_starts_even_when_live(self):
        t = FakeTextIt([main_run("a", "Yes")])
        with mock.patch.object(main, "EVENT_STARTS_LIVE", True), \
                mock.patch.object(main, "iter_runs", t.iter_runs), \
                mock.patch.object(main, "_iter_pages", t.iter_pages), \
                mock.patch.object(main, "_textit_post", t.post), \
                mock.patch.object(main.time, "sleep", lambda s: None), \
                mock.patch.object(main, "datetime", wraps=datetime) as dt:
            dt.now.return_value = REM2 + timedelta(minutes=5)
            r = main.app.test_client().post("/run-event-starts", json={"dry_run": True})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.get_json()["event_would_start"], 1)
        self.assertEqual(t.posts, [])


class Unconfigured(unittest.TestCase):
    def test_no_main_flow_is_a_no_op(self):
        with mock.patch.object(main, "EVENT_MAIN_FLOW", None):
            self.assertEqual(main.run_event_starts(), {"event_starts_skipped": "EVENT_MAIN_FLOW not set"})
            r = main.app.test_client().post("/run-event-starts", json={})
        self.assertEqual(r.status_code, 200)

    def test_bad_schedule_fails_the_run(self):
        with mock.patch.object(main, "EVENT_SCHEDULE", "_2=nonsense"):
            r = main.app.test_client().post("/run-event-starts", json={"dry_run": True})
        self.assertEqual(r.status_code, 500)


if __name__ == "__main__":
    unittest.main()
