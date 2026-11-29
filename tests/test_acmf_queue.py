"""Unit tests for the ACMF offer queue (ITDO-556). Synthetic data only — no network.
Run from the repo root:  python -m unittest discover -s tests
"""
import os
import sys
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

# Same base env as test_acmf_survey (whichever file imports main first sets it);
# the queue's own settings are patched per test below, so import order never matters.
for k, v in {
    "YELLOW_FLOW": "f-yellow", "ACMF_FLOW": "f-acmf", "V4W_FLOW": "f-v4w",
    "YES_FLOW": "f-yes", "SHEET_SERVICE": "https://sheets.test", "SHEET_ID": "sheet-1",
    "ACMF_DECLINED_FLOW": "f-survey", "ACMF_NR_FLOW": "",
    "ACMF_SURVEY_TAB": "ACMF Survey Responses", "TEXTIT_TOKEN": "t",
}.items():
    os.environ.setdefault(k, v)
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from src import main  # noqa: E402

_PATCHES = [
    mock.patch.object(main, "ACMF_QUEUE_GROUP", "g-az-vets"),
    mock.patch.object(main, "ACMF_INTERRUPT_RULES", "f-checkin:6,f-distress:6,f-resources:24"),
]


def setUpModule():
    for p in _PATCHES:
        p.start()


def tearDownModule():
    for p in _PATCHES:
        p.stop()


# Monday 2026-11-30 10:30 Arizona time (UTC-7) = 17:30 UTC
NOW = datetime(2026, 11, 30, 17, 30, tzinfo=timezone.utc)


def iso(dt):
    return dt.isoformat().replace("+00:00", "Z")


def fields(scores, days_ago=2, **extra):
    f = {"state": "AZ", "usertype": "veteran", "subscribed": "Yes", "testaccount": None,
         "recent_checkin_date_0": iso(NOW - timedelta(days=days_ago)),
         "cycledate": iso(NOW - timedelta(days=days_ago)),
         "nextreferralfollowup": None}
    for i, s in enumerate(scores):
        f[f"recent_checkin_response_{i}"] = s
    f.update(extra)
    return f


class CheckinRule(unittest.TestCase):
    def test_zero(self):
        self.assertEqual(main.acmf_checkin_rule(fields(["0", "8", "9"]), NOW), "checkin 0")

    def test_last3(self):
        self.assertEqual(main.acmf_checkin_rule(fields(["4", "3", "2"]), NOW), "last 3 add to 9 or less")

    def test_last3_needs_three(self):
        self.assertIsNone(main.acmf_checkin_rule(fields(["5", "5", None]), NOW))

    def test_last2(self):
        self.assertEqual(main.acmf_checkin_rule(fields(["4", "0", None]), NOW), "last 2 add to 4 or less")

    def test_three_or_less(self):
        self.assertEqual(main.acmf_checkin_rule(fields(["3", "9", "9"]), NOW), "checkin 3 or less")

    def test_fine(self):
        self.assertIsNone(main.acmf_checkin_rule(fields(["7", "8", "9"]), NOW))

    def test_outside_lookback(self):
        self.assertIsNone(main.acmf_checkin_rule(fields(["0"], days_ago=31), NOW))

    def test_blank_score(self):
        self.assertIsNone(main.acmf_checkin_rule(fields([None]), NOW))


class Ready(unittest.TestCase):
    rules = {"f-checkin": 6, "f-distress": 6, "f-resources": 24}

    def _ready(self, runs, **f):
        # each run tuple: (flow, hours since the contact's last message, done)
        runs_json = [{"flow": {"uuid": fl, "name": fl}, "exit_type": "completed" if done else None,
                      "exited_on": iso(NOW) if done else None, "modified_on": iso(NOW)}
                     for fl, _, done in runs]
        msgs = [{"created_on": iso(NOW - timedelta(hours=h))} for _, h, _ in runs]
        pages = lambda path, params: iter(runs_json if path == "runs.json" else msgs)
        with mock.patch.object(main, "_iter_pages", side_effect=pages):
            return main.acmf_contact_ready("c1", fields(["0"], **f), NOW, self.rules)

    def run_(self, flow, hours_ago, done=False):
        return (flow, hours_ago, done)

    def test_idle(self):
        self.assertEqual(self._ready([]), (True, ""))

    def test_finished_runs_ignored(self):
        self.assertTrue(self._ready([self.run_("f-other", 1, done=True)])[0])

    def test_distress_recent(self):
        self.assertFalse(self._ready([self.run_("f-distress", 2)])[0])

    def test_distress_quiet(self):
        self.assertTrue(self._ready([self.run_("f-distress", 7)])[0])

    def test_resources_24(self):
        self.assertFalse(self._ready([self.run_("f-resources", 10)])[0])
        self.assertTrue(self._ready([self.run_("f-resources", 25)])[0])

    def test_restamped_run_with_old_messages_is_ready(self):
        # a waiting check-in run re-stamps modified_on; the last message is what counts
        self.assertTrue(self._ready([self.run_("f-checkin", 190)])[0])

    def test_unlisted_flow_never(self):
        ok, why = self._ready([self.run_("f-demographics", 100)])
        self.assertFalse(ok)
        self.assertIn("not interrupted", why)

    def test_checkin_due_soon(self):
        cyc = iso(NOW - timedelta(days=7) + timedelta(hours=1))
        self.assertEqual(self._ready([], cycledate=cyc), (False, "check-in due soon"))


class Pass(unittest.TestCase):
    def _run(self, contacts, recent=(), sheet=(), contact_runs=(), triage=None, live=False, now=NOW):
        pages = lambda path, params: iter(contacts if path == "contacts.json" else contact_runs)
        with mock.patch.object(main, "_iter_pages", side_effect=pages), \
             mock.patch.object(main, "acmf_recent_offer_runs", return_value=list(recent)), \
             mock.patch.object(main, "acmf_offered_from_sheet", return_value=set(sheet)), \
             mock.patch.object(main, "acmf_triage_ranks", return_value=triage or {}), \
             mock.patch.object(main, "acmf_start") as start:
            stats = main.run_acmf_queue(now=now, live=live)
        return stats, start

    def c(self, uid, scores, days_ago=2, **extra):
        return {"uuid": uid, "fields": fields(scores, days_ago, **extra)}

    def test_list_only_starts_nobody(self):
        stats, start = self._run([self.c("a", ["0"])])
        start.assert_not_called()
        self.assertEqual(stats["acmf_would_start"], 1)

    def test_live_starts_offer(self):
        stats, start = self._run([self.c("a", ["0"])], live=True)
        start.assert_called_once_with(main.YELLOW_FLOW, ["a"])

    def test_already_offered_excluded(self):
        stats, _ = self._run([self.c("a", ["0"])], sheet={"a"})
        self.assertEqual(stats["acmf_candidates"], 0)

    def test_not_az_excluded(self):
        stats, _ = self._run([self.c("a", ["0"], state="CA")])
        self.assertEqual(stats["acmf_candidates"], 0)

    def test_rank_order(self):
        stats, _ = self._run([self.c("chk", ["0"], days_ago=9), self.c("mod", ["9"]), self.c("hi", ["9"])],
                             triage={"hi": (1, NOW), "mod": (2, NOW - timedelta(days=1))})
        self.assertEqual([d["uuid"] for d in stats["decisions"]], ["hi", "mod", "chk"])

    def test_pacing_spreads_the_cap(self):
        many = [self.c(f"p{i}", ["0"], days_ago=1 + i % 20) for i in range(30)]
        stats, _ = self._run(many)  # 10:30 AZ: runs 10..16 left = 7; 12/7 -> 2
        self.assertEqual(stats["acmf_allowance_this_run"], 2)
        self.assertEqual(stats["acmf_would_start"], 2)

    def test_cap_counts_today(self):
        today = [{"contact": {"uuid": f"t{i}"}, "created_on": iso(NOW - timedelta(minutes=30 + i)),
                  "values": {"provider": {"value": "ACMF"}}} for i in range(12)]
        stats, _ = self._run([self.c("a", ["0"])], recent=today)
        self.assertEqual(stats["acmf_budget_left"], 0)
        self.assertEqual(stats["acmf_would_start"], 0)

    def test_outside_hours(self):
        stats, _ = self._run([self.c("a", ["0"])], now=NOW.replace(hour=2))
        self.assertEqual(stats["acmf_queue_skipped"], "outside run days or hours")

    def test_weekend(self):
        stats, _ = self._run([self.c("a", ["0"])], now=NOW - timedelta(days=1))
        self.assertEqual(stats["acmf_queue_skipped"], "outside run days or hours")

    def test_followup_after_yes(self):
        yes = [{"contact": {"uuid": "y"}, "created_on": iso(NOW - timedelta(days=6)),
                "values": {"provider": {"value": "ACMF"}, "result_1": {"category": "Yes"}}}]
        stats, start = self._run([], recent=yes, live=True)
        start.assert_called_once_with(main.YES_FLOW, ["y"])

    def test_no_followup_before_five_days(self):
        yes = [{"contact": {"uuid": "y"}, "created_on": iso(NOW - timedelta(days=3)),
                "values": {"provider": {"value": "ACMF"}, "result_1": {"category": "Yes"}}}]
        stats, start = self._run([], recent=yes, live=True)
        start.assert_not_called()


if __name__ == "__main__":
    unittest.main()
