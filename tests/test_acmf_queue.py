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
    mock.patch.object(main, "ACMF_OFFER_FLOOR", 0),
]


def setUpModule():
    for p in _PATCHES:
        p.start()


def tearDownModule():
    for p in _PATCHES:
        p.stop()


# Monday 2026-11-30 10:30 Arizona time (UTC-7) = 17:30 UTC
NOW = datetime(2026, 11, 30, 17, 30, tzinfo=timezone.utc)
# the tests' offers predate the live cutoff; count them unless a test says otherwise
main.ACMF_FOLLOWUP_SINCE = "2026-01-01T00:00:00+00:00"


def iso(dt):
    return dt.isoformat().replace("+00:00", "Z")


def referral_run(at, outcome="Success", run_uuid="ref1"):
    """A finished run of the ACMF referral flow started at `at`. outcome: "Success", "Failure",
    or None for a run that ended before the form post (county lookup failed)."""
    vals = {"county": {"value": "Maricopa", "time": iso(at)}}
    if outcome:
        vals["acmf_submission"] = {"value": "200" if outcome == "Success" else "400",
                                   "category": outcome, "time": iso(at + timedelta(seconds=1))}
    return {"uuid": run_uuid, "flow": {"uuid": main.ACMF_FLOW}, "created_on": iso(at),
            "modified_on": iso(at + timedelta(seconds=2)), "exit_type": "completed",
            "exited_on": iso(at + timedelta(seconds=2)), "values": vals}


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

    def test_all_time(self):
        with mock.patch.object(main, "ACMF_LOOKBACK_DAYS", 0):
            self.assertEqual(main.acmf_checkin_rule(fields(["0"], days_ago=400), NOW), "checkin 0")


class OfferHistory(unittest.TestCase):
    def test_sheet_and_run_merge_once(self):
        t = NOW - timedelta(days=3)
        run = {"contact": {"uuid": "a"}, "created_on": iso(t),
               "values": {"provider": {"value": "ACMF"}, "result_1": {"category": "Yes"}}}
        h = main.acmf_offer_history([("a", t, ""), ("b", t, "No")], [run])
        self.assertEqual(h["a"], [(t.replace(microsecond=0), "Yes")])
        self.assertEqual(h["b"], [(t.replace(microsecond=0), "No")])

    def test_v4w_runs_ignored(self):
        run = {"contact": {"uuid": "a"}, "created_on": iso(NOW),
               "values": {"provider": {"value": "Vets4Warriors"}}}
        self.assertEqual(main.acmf_offer_history([], [run]), {})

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
        def pages(path, params):
            if path == "runs.json" and "contact" in params and "flow" in params:
                # TextIt answers 400: "You may only specify one of the contact, flow parameters"
                raise AssertionError("runs.json read with both contact and flow")
            return iter(contacts if path == "contacts.json" else contact_runs)
        with mock.patch.object(main, "_iter_pages", side_effect=pages), \
             mock.patch.object(main, "acmf_recent_offer_runs", return_value=list(recent)), \
             mock.patch.object(main, "acmf_offers_from_store", return_value=list(sheet)), \
             mock.patch.object(main, "acmf_store_offers", return_value=0) as store, \
             mock.patch.object(main, "acmf_offers_from_sheet",
                               side_effect=AssertionError("the queue read the referral log")), \
             mock.patch.object(main, "acmf_triage_ranks", return_value=triage or {}), \
             mock.patch.object(main, "acmf_start") as start:
            stats = main.run_acmf_queue(now=now, live=live)
        self.store = store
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

    def test_offered_for_this_event_excluded(self):
        # offered (no reply) after the qualifying check-in: the same event is not offered twice
        stats, _ = self._run([self.c("a", ["0"], days_ago=5)], sheet=[("a", NOW - timedelta(days=4), "")])
        self.assertEqual(stats["acmf_candidates"], 0)
        self.assertEqual(stats["acmf_excluded"][0]["uuid"], "a")

    def test_no_reply_offered_again_on_a_newer_event(self):
        stats, _ = self._run([self.c("a", ["0"], days_ago=1)], sheet=[("a", NOW - timedelta(days=4), "")])
        self.assertEqual(stats["acmf_candidates"], 1)

    def test_yes_within_six_months_excluded(self):
        stats, _ = self._run([self.c("a", ["0"], days_ago=1)], sheet=[("a", NOW - timedelta(days=100), "Yes")])
        self.assertEqual(stats["acmf_candidates"], 0)
        self.assertIn("said Yes", stats["acmf_excluded"][0]["reason"])

    def test_yes_after_six_months_eligible(self):
        stats, _ = self._run([self.c("a", ["0"], days_ago=1)], sheet=[("a", NOW - timedelta(days=190), "Yes")])
        self.assertEqual(stats["acmf_candidates"], 1)

    def test_no_within_two_months_excluded(self):
        stats, _ = self._run([self.c("a", ["0"], days_ago=1)], sheet=[("a", NOW - timedelta(days=30), "No")])
        self.assertEqual(stats["acmf_candidates"], 0)
        self.assertIn("said No", stats["acmf_excluded"][0]["reason"])

    def test_no_after_two_months_eligible(self):
        stats, _ = self._run([self.c("a", ["0"], days_ago=1)], sheet=[("a", NOW - timedelta(days=70), "No")])
        self.assertEqual(stats["acmf_candidates"], 1)

    def test_recent_offer_run_counts_as_an_offer(self):
        run = [{"contact": {"uuid": "a"}, "created_on": iso(NOW - timedelta(days=3)),
                "values": {"provider": {"value": "ACMF"}, "result_1": {"category": "No"}}}]
        stats, _ = self._run([self.c("a", ["0"], days_ago=1)], recent=run)
        self.assertEqual(stats["acmf_candidates"], 0)

    def test_old_triage_falls_back_to_newer_checkin(self):
        # triage before the last offer is spent; the newer check-in still qualifies
        stats, _ = self._run([self.c("a", ["0"], days_ago=1)], sheet=[("a", NOW - timedelta(days=10), "")],
                             triage={"a": (1, NOW - timedelta(days=20))})
        self.assertEqual([d["rule"] for d in stats["decisions"]], ["checkin 0"])

    def test_all_time_lookback(self):
        with mock.patch.object(main, "ACMF_LOOKBACK_DAYS", 0):
            stats, _ = self._run([self.c("a", ["0"], days_ago=400)])
        self.assertEqual(stats["acmf_candidates"], 1)

    def test_followup_waits_for_a_weekday(self):
        yes = [{"contact": {"uuid": "y"}, "created_on": iso(NOW - timedelta(days=7)),
                "values": {"provider": {"value": "ACMF"}, "result_1": {"category": "Yes"}}}]
        sunday = NOW - timedelta(days=1)
        with mock.patch.object(main, "ACMF_WEEKDAYS", "0,1,2,3,4,5,6"):
            stats, start = self._run([], recent=yes, live=True, now=sunday)
        start.assert_not_called()
        self.assertEqual(stats["acmf_followups_skipped"], "not a follow-up day")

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
        sent = [referral_run(NOW - timedelta(days=6))]
        stats, start = self._run([], recent=yes, contact_runs=sent, live=True)
        start.assert_called_once_with(main.YES_FLOW, ["y"])

    def test_no_followup_when_already_followed_up(self):
        yes = [{"contact": {"uuid": "y"}, "created_on": iso(NOW - timedelta(days=6)),
                "values": {"provider": {"value": "ACMF"}, "result_1": {"category": "Yes"}}}]
        done = [{"flow": {"uuid": main.YES_FLOW}, "created_on": iso(NOW - timedelta(days=1)),
                 "exit_type": "completed", "exited_on": iso(NOW - timedelta(days=1)), "modified_on": iso(NOW)}]
        stats, start = self._run([], recent=yes, contact_runs=done, live=True)
        start.assert_not_called()

    def test_other_flows_runs_do_not_count_as_followup(self):
        yes = [{"contact": {"uuid": "y"}, "created_on": iso(NOW - timedelta(days=6)),
                "values": {"provider": {"value": "ACMF"}, "result_1": {"category": "Yes"}}}]
        other = [{"flow": {"uuid": "f-other"}, "created_on": iso(NOW - timedelta(days=1)),
                  "exit_type": "completed", "exited_on": iso(NOW - timedelta(days=1)), "modified_on": iso(NOW)},
                 referral_run(NOW - timedelta(days=6))]
        stats, start = self._run([], recent=yes, contact_runs=other, live=True)
        start.assert_called_once_with(main.YES_FLOW, ["y"])

    def test_no_followup_for_offers_before_the_queue(self):
        yes = [{"contact": {"uuid": "y"}, "created_on": iso(NOW - timedelta(days=6)),
                "values": {"provider": {"value": "ACMF"}, "result_1": {"category": "Yes"}}}]
        with mock.patch.object(main, "ACMF_FOLLOWUP_SINCE", iso(NOW - timedelta(days=5))):
            stats, start = self._run([], recent=yes, live=True)
        start.assert_not_called()
        self.assertEqual(stats["followups"], [])

    def test_no_followup_before_five_days(self):
        yes = [{"contact": {"uuid": "y"}, "created_on": iso(NOW - timedelta(days=3)),
                "values": {"provider": {"value": "ACMF"}, "result_1": {"category": "Yes"}}}]
        stats, start = self._run([], recent=yes, live=True)
        start.assert_not_called()


def yes_offer(uid, offered, yes_at, key="result_1", with_time=True, modified=None):
    """An ACMF offer run started at `offered`, answered Yes at `yes_at` under result `key`."""
    res = {"category": "Yes", "value": "yes"}
    if with_time:
        res["time"] = iso(yes_at)
    return {"uuid": "offer-" + uid, "contact": {"uuid": uid}, "created_on": iso(offered),
            "modified_on": iso(modified or (yes_at + timedelta(seconds=4))), "exit_type": "completed",
            "values": {"provider": {"value": "ACMF"}, key: res}}


class FollowUpFromTheYes(unittest.TestCase):
    """The YES follow-up counts ACMF_YES_AFTER_DAYS from the Yes, and starts only once the
    referral reached ACMF (a later re-send moves the clock). NOW is Monday 10:30 Arizona."""
    _run = Pass._run  # the same stand-ins (and the contact+flow refusal) as the queue pass

    def fu(self, offered, yes_at, contact_runs=(), now=NOW, **kw):
        stats, start = self._run([], recent=[yes_offer("y", offered, yes_at, **kw)],
                                 contact_runs=list(contact_runs), live=True, now=now)
        return stats, start, (stats["followups"] or [{}])[0]

    def test_yes_on_offer_day_followed_after_five_days(self):
        yes_at = NOW - timedelta(days=5, hours=1)
        stats, start, f = self.fu(yes_at - timedelta(minutes=5), yes_at, [referral_run(yes_at)])
        start.assert_called_once_with(main.YES_FLOW, ["y"])
        self.assertEqual(f["yes_at"], yes_at.isoformat())

    def test_yes_on_day_two_waits_five_days_from_the_yes(self):
        # offered 6 days ago (the old clock would start today), answered Yes 4 days ago
        yes_at = NOW - timedelta(days=4)
        stats, start, f = self.fu(NOW - timedelta(days=6), yes_at, [referral_run(yes_at)])
        start.assert_not_called()
        self.assertEqual(f["action"], "wait")
        self.assertIn((yes_at + timedelta(days=5)).isoformat(), f["reason"])

    def test_yes_on_day_two_followed_once_five_days_pass(self):
        yes_at = NOW - timedelta(days=5, minutes=1)
        stats, start, f = self.fu(NOW - timedelta(days=7), yes_at, [referral_run(yes_at)])
        start.assert_called_once_with(main.YES_FLOW, ["y"])

    def test_yes_after_the_second_nudge_uses_that_results_time(self):
        yes_at = NOW - timedelta(days=4)
        stats, start, f = self.fu(NOW - timedelta(days=6), yes_at, [referral_run(yes_at)], key="result")
        self.assertEqual(f["yes_at"], yes_at.isoformat())
        start.assert_not_called()

    def test_yes_without_a_time_falls_back_to_modified_on(self):
        mod = NOW - timedelta(days=4)
        with self.assertLogs(main.log, "WARNING") as logs:
            stats, start, f = self.fu(NOW - timedelta(days=6), mod, [referral_run(mod)],
                                      with_time=False, modified=mod)
        self.assertEqual(f["yes_at"], mod.isoformat())
        self.assertIn("modified_on", logs.output[0])
        start.assert_not_called()

    def test_yes_time_falls_back_to_created_on_last(self):
        run = yes_offer("y", NOW - timedelta(days=6), NOW, with_time=False)
        del run["modified_on"]
        self.assertEqual(main.acmf_yes_time(run), (NOW - timedelta(days=6), "created_on"))

    def test_failed_referral_is_not_followed_up(self):
        yes_at = NOW - timedelta(days=6)
        stats, start, f = self.fu(yes_at, yes_at, [referral_run(yes_at, "Failure")])
        start.assert_not_called()
        self.assertEqual(f["action"], "none")
        self.assertEqual(f["reason"], "referral not confirmed (1 failed)")

    def test_county_lookup_stop_is_not_followed_up(self):
        yes_at = NOW - timedelta(days=6)
        stats, start, f = self.fu(yes_at, yes_at, [referral_run(yes_at, None)])
        start.assert_not_called()
        self.assertEqual(f["reason"], "referral not confirmed (1 failed)")

    def test_no_referral_run_is_not_followed_up(self):
        yes_at = NOW - timedelta(days=6)
        stats, start, f = self.fu(yes_at, yes_at, [])
        start.assert_not_called()
        self.assertEqual(f["reason"], "referral not confirmed (no successful referral run)")

    def test_referral_before_the_yes_does_not_count(self):
        yes_at = NOW - timedelta(days=6)
        stats, start, f = self.fu(yes_at - timedelta(hours=2), yes_at,
                                  [referral_run(yes_at - timedelta(hours=1))])
        start.assert_not_called()
        self.assertEqual(f["action"], "none")

    def test_resend_two_days_later_moves_the_clock(self):
        yes_at = NOW - timedelta(days=6)
        resend = yes_at + timedelta(days=2)
        runs = [referral_run(yes_at, "Failure", "ref1"), referral_run(resend, "Success", "ref2")]
        stats, start, f = self.fu(yes_at, yes_at, runs)
        start.assert_not_called()
        self.assertEqual(f["action"], "wait")
        self.assertIn("re-sent", f["reason"])
        self.assertEqual(f["referral_at"], (resend + timedelta(seconds=1)).isoformat())
        # three days later (Thursday) the 5 days from the re-send have passed
        stats, start, f = self.fu(yes_at, yes_at, runs, now=NOW + timedelta(days=3))
        start.assert_called_once_with(main.YES_FLOW, ["y"])

    def test_first_success_counts_not_a_later_one(self):
        yes_at = NOW - timedelta(days=6)
        runs = [referral_run(yes_at + timedelta(days=3), "Success", "ref2"),
                referral_run(yes_at, "Success", "ref1")]
        stats, start, f = self.fu(yes_at, yes_at, runs)
        start.assert_called_once_with(main.YES_FLOW, ["y"])

    def test_already_followed_up_stays_silent(self):
        yes_at = NOW - timedelta(days=6)
        done = {"flow": {"uuid": main.YES_FLOW}, "created_on": iso(NOW - timedelta(hours=20)),
                "exit_type": "completed", "exited_on": iso(NOW), "modified_on": iso(NOW)}
        stats, start, f = self.fu(yes_at, yes_at, [referral_run(yes_at), done])
        start.assert_not_called()
        self.assertEqual(stats["followups"], [])

    def test_resend_a_week_late_is_still_inside_the_offer_window(self):
        # worst case for the window: Yes on a Sunday after the 1 PM AZ run, re-sent a week
        # later at the same time, so due on the Friday after that day's run and started the
        # Monday after. The offer run must still be inside the recent-offer read then.
        yes_at = datetime(2026, 11, 15, 20, 1, tzinfo=timezone.utc)    # Sun 1:01 PM AZ
        resend = yes_at + timedelta(days=7)
        monday = datetime(2026, 11, 30, 20, 0, 5, tzinfo=timezone.utc)  # Mon 1:00 PM AZ run
        offer = yes_offer("y", yes_at - timedelta(minutes=1), yes_at)
        seen = []

        def recent_since(since_iso):
            since = main._parse_iso(since_iso)
            seen.append(since)
            return [offer] if main._parse_iso(offer["modified_on"]) >= since else []

        runs = [referral_run(yes_at, "Failure", "ref1"), referral_run(resend, "Success", "ref2")]
        pages = lambda path, params: iter([] if path == "contacts.json" else runs)
        with mock.patch.object(main, "ACMF_RUN_HOURS", "13-13"), \
             mock.patch.object(main, "_iter_pages", side_effect=pages), \
             mock.patch.object(main, "acmf_recent_offer_runs", side_effect=recent_since), \
             mock.patch.object(main, "acmf_offers_from_store", return_value=[]), \
             mock.patch.object(main, "acmf_store_offers", return_value=0), \
             mock.patch.object(main, "acmf_triage_ranks", return_value={}), \
             mock.patch.object(main, "acmf_start") as start:
            friday = monday - timedelta(days=3)
            stats = main.run_acmf_queue(now=friday, live=True)
            self.assertEqual(stats["followups"][0]["action"], "wait")
            stats = main.run_acmf_queue(now=monday, live=True)
        start.assert_called_once_with(main.YES_FLOW, ["y"])
        self.assertLess(seen[-1], yes_at)

    def test_runs_read_never_names_contact_and_flow_together(self):
        # the stand-in in Pass._run raises on contact+flow, as TextIt answers 400
        yes_at = NOW - timedelta(days=6)
        stats, start, f = self.fu(yes_at, yes_at, [referral_run(yes_at)])
        start.assert_called_once()


if __name__ == "__main__":
    unittest.main()


def offer_run(uid, when, answer="", run_uuid="r1", provider="ACMF"):
    vals = {"provider": {"value": provider}}
    if answer:
        vals["result_1"] = {"category": answer}
    return {"uuid": run_uuid, "contact": {"uuid": uid}, "created_on": iso(when), "values": vals}


class OfferRecord(unittest.TestCase):
    """The queue's own BigQuery record of offers (replaces reading the referral log)."""

    def _queue(self, stored, recent=(), floor=0):
        with mock.patch.object(main, "ACMF_OFFER_FLOOR", floor), \
             mock.patch.object(main, "_iter_pages", side_effect=lambda p, q: iter([])), \
             mock.patch.object(main, "acmf_recent_offer_runs", return_value=list(recent)), \
             mock.patch.object(main, "acmf_offers_from_store", return_value=list(stored)), \
             mock.patch.object(main, "acmf_store_offers", return_value=1) as store, \
             mock.patch.object(main, "acmf_offers_from_sheet",
                               side_effect=AssertionError("the queue read the referral log")), \
             mock.patch.object(main, "acmf_triage_ranks", return_value={}), \
             mock.patch.object(main, "acmf_start") as start:
            return main.run_acmf_queue(now=NOW, live=True), store, start

    def test_under_the_floor_offers_nobody(self):
        t = NOW - timedelta(days=100)
        with self.assertRaises(RuntimeError) as e:
            self._queue([("a", t, "Yes"), ("b", t, "No")], floor=56)
        self.assertIn("under the floor of 56", str(e.exception))

    def test_at_the_floor_runs(self):
        t = NOW - timedelta(days=100)
        stats, _, _ = self._queue([("a", t, "Yes"), ("b", t, "No")], floor=2)
        self.assertEqual(stats["acmf_offer_record"], 2)

    def test_recent_runs_are_written_before_the_read(self):
        t = NOW - timedelta(days=2)
        stats, store, _ = self._queue([], recent=[offer_run("a", t, "Yes", "r9"),
                                                  offer_run("v", t, provider="Vets4Warriors")])
        offers, source = store.call_args[0]
        self.assertEqual(source, "textit_run")
        self.assertEqual(offers, [("a", main._parse_iso(iso(t)), "Yes", "r9")])
        self.assertEqual(stats["acmf_offer_record_changed"], 1)

    def test_store_keeps_one_row_per_offer_second_and_its_answer(self):
        t = datetime(2026, 7, 24, 13, 38, 32, 454911, tzinfo=timezone.utc)
        with mock.patch.object(main, "_bq", return_value={"rows": [], "affected": 1}) as bq:
            n = main.acmf_store_offers([("a", t, "", "r1"), ("a", t.replace(microsecond=0), "Yes", ""),
                                        ("", t, "No", ""), ("b", None, "No", "")], "flow_tab_seed")
        self.assertEqual(n, 1)
        sql, params = bq.call_args[0]
        self.assertIn("MERGE", sql)
        self.assertEqual(params["source"], "flow_tab_seed")
        import json
        self.assertEqual(json.loads(params["rows"]),
                         [{"uuid": "a", "at": "2026-07-24T13:38:32Z", "answer": "Yes", "run": "r1"}])

    def test_store_nothing_makes_no_call(self):
        with mock.patch.object(main, "_bq") as bq:
            self.assertEqual(main.acmf_store_offers([], "textit_run"), 0)
        bq.assert_not_called()

    def test_merge_never_blanks_an_answer(self):
        sql = main.ACMF_OFFER_MERGE
        self.assertIn("WHEN MATCHED AND s.answer != ''", sql)

    def test_read_from_store(self):
        with mock.patch.object(main, "_bq", return_value={"rows": [["a", "1785000000", "Yes"],
                                                                    ["b", "1785000060", ""]], "affected": 0}):
            got = main.acmf_offers_from_store()
        self.assertEqual(got[0], ("a", datetime.fromtimestamp(1785000000, timezone.utc), "Yes"))
        self.assertEqual(got[1][2], "")

    def test_seed_creates_then_sheet_then_runs(self):
        t = NOW - timedelta(days=130)
        calls = []
        def store(offers, source):
            calls.append((source, list(offers)))
            return len(offers)
        with mock.patch.object(main, "_bq", return_value={"rows": [], "affected": 0}) as bq, \
             mock.patch.object(main, "acmf_offers_from_sheet", return_value=[("a", t, "Yes"), ("b", None, "")]), \
             mock.patch.object(main, "acmf_recent_offer_runs", return_value=[offer_run("c", NOW, "", "r3")]), \
             mock.patch.object(main, "acmf_store_offers", side_effect=store), \
             mock.patch.object(main, "acmf_offers_from_store", return_value=[("a", t, "Yes"), ("c", NOW, "")]):
            stats = main.seed_acmf_offers(now=NOW)
        self.assertIn("CREATE TABLE IF NOT EXISTS", bq.call_args_list[0][0][0])
        self.assertEqual([c[0] for c in calls], ["flow_tab_seed", "textit_run"])
        self.assertEqual(calls[0][1][0], ("a", t, "Yes", ""))
        self.assertEqual(stats["acmf_seed_sheet_rows"], 2)
        self.assertEqual(stats["acmf_seed_sheet_rows_without_time"], 1)
        self.assertEqual(stats["acmf_offer_record"], 2)


class BigQueryRest(unittest.TestCase):
    class R:
        def __init__(self, body, ok=True):
            self.body, self.ok = body, ok
        def json(self):
            return self.body
        def raise_for_status(self):
            if not self.ok:
                raise RuntimeError("HTTP 400")

    def test_waits_and_pages(self):
        gets = [self.R({"access_token": "tok"}),
                self.R({"jobComplete": True, "rows": [{"f": [{"v": "a"}]}], "pageToken": "p2"}),
                self.R({"jobComplete": True, "rows": [{"f": [{"v": "b"}]}], "numDmlAffectedRows": "0"})]
        post = self.R({"jobComplete": False, "jobReference": {"jobId": "j1", "location": "US"}})
        with mock.patch.object(main.requests, "get", side_effect=gets) as g, \
             mock.patch.object(main.requests, "post", return_value=post) as p:
            res = main._bq("SELECT 1", {"x": "y"})
        self.assertEqual(res["rows"], [["a"], ["b"]])
        body = p.call_args[1]["json"]
        self.assertFalse(body["useLegacySql"])
        self.assertEqual(body["queryParameters"][0]["parameterValue"]["value"], "y")
        self.assertIn("/queries/j1", g.call_args_list[1][0][0])
        self.assertEqual(g.call_args_list[2][1]["params"]["pageToken"], "p2")
        self.assertIn("early-alert-responses", p.call_args[0][0])

    def test_error_raises(self):
        with mock.patch.object(main.requests, "get", return_value=self.R({"access_token": "t"})), \
             mock.patch.object(main.requests, "post", return_value=self.R({}, ok=False)):
            with self.assertRaises(RuntimeError):
                main._bq("SELECT nonsense")
