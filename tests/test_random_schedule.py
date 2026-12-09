"""Daily random plans are deterministic on retry and safe across local dates."""

import copy
import unittest
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from test_system import Base
from xautoposter.config import load, validate
from xautoposter.planning import estimate, simulate
from xautoposter.scheduling import daily_quiet_window, daily_slots, slots_between
from xautoposter.util import UTC, iso, parse_date


def minute_values(slots):
    return [int(value[:2]) * 60 + int(value[3:]) for value in slots]


class RandomScheduleTests(unittest.TestCase):
    def setUp(self):
        self.cfg = load()
        self.cfg["schedule"].update(
            mode="random_daily",
            random_seed="13af7d6092e448bfa83c4216bd943a7e",
            daily_target=15,
            minimum_gap_minutes=45,
            max_per_run=5,
            interval_hours=6,
            lookahead_hours=12,
            lead_minutes=10,
            timezone="Asia/Shanghai",
            cron_utc="17 0,6,12,18 * * *",
        )

    def test_daily_properties_and_midnight_gap_for_a_year(self):
        previous, seen, quiet_starts = None, set(), set()
        for offset in range(366):
            day = date(2026, 1, 1) + timedelta(days=offset)
            slots = daily_slots(day, self.cfg)
            minutes = minute_values(slots)
            self.assertEqual(len(slots), 15)
            self.assertEqual(minutes, sorted(set(minutes)))
            self.assertTrue(all(value % 60 != 0 for value in minutes))
            quiet = daily_quiet_window(day, self.cfg)
            start, end = minute_values([quiet["start"], quiet["end"]])
            self.assertEqual(end - start, 300)
            self.assertEqual(quiet["duration_minutes"], 300)
            self.assertTrue(0 <= start < end <= 1440)
            self.assertTrue(all(not start <= value < end for value in minutes))
            quiet_starts.add(start)
            self.assertTrue(all(right - left >= 45 for left, right in zip(minutes, minutes[1:])))
            if previous is not None:
                self.assertGreaterEqual(1440 - previous[-1] + minutes[0], 45)
                timeline = [value - 1440 for value in previous] + minutes
                self.assertTrue(all(timeline[i + 5] - timeline[i] >= 360
                                    for i in range(len(timeline) - 5)))
            doubled = minutes + [value + 1440 for value in minutes]
            for start in minutes:
                self.assertLessEqual(sum(start <= value < start + 360 for value in doubled), 5)
            self.assertNotIn(tuple(slots), seen)
            seen.add(tuple(slots))
            previous = minutes
        self.assertGreater(len(quiet_starts), 200)

    def test_same_day_is_stable_across_copies_and_seed_changes_plan(self):
        day = date(2026, 10, 12)
        slots = daily_slots(day, self.cfg)
        self.assertEqual(slots, daily_slots(day, copy.deepcopy(self.cfg)))
        quiet = daily_quiet_window(day, self.cfg)
        self.assertEqual(quiet, daily_quiet_window(day, copy.deepcopy(self.cfg)))
        uppercase = copy.deepcopy(self.cfg)
        uppercase["schedule"]["random_seed"] = self.cfg["schedule"]["random_seed"].upper()
        self.assertEqual(slots, daily_slots(day, uppercase))
        self.assertEqual(quiet, daily_quiet_window(day, uppercase))
        other = copy.deepcopy(self.cfg)
        other["schedule"]["random_seed"] = "b" * 32
        self.assertNotEqual(slots, daily_slots(day, other))
        self.assertNotEqual(quiet, daily_quiet_window(day, other))
        self.assertNotEqual(slots, daily_slots(day + timedelta(days=1), self.cfg))

    def test_all_supported_daily_targets_keep_spacing(self):
        for target in range(1, 21):
            self.cfg["schedule"]["daily_target"] = target
            validate(self.cfg)
            left = minute_values(daily_slots(date(2026, 10, 12), self.cfg))
            right = minute_values(daily_slots(date(2026, 10, 13), self.cfg))
            self.assertEqual(len(left), target)
            quiet = daily_quiet_window(date(2026, 10, 12), self.cfg)
            start, end = minute_values([quiet["start"], quiet["end"]])
            self.assertTrue(all(not start <= value < end for value in left))
            self.assertTrue(all(value % 60 for value in left))
            for before, after in zip(left, left[1:]):
                self.assertGreaterEqual(after - before, 45)
            self.assertGreaterEqual(1440 - left[-1] + right[0], 45)

    def test_invalid_random_configuration_is_rejected(self):
        for key, value in (
            ("mode", "random"),
            ("mode", True),
            ("random_seed", None),
            ("random_seed", "a" * 31),
            ("random_seed", "x" * 32),
            ("random_seed", "a" * 129),
            ("minimum_gap_minutes", 96),
            ("minimum_gap_minutes", 75),
            ("minimum_gap_minutes", 1440),
            ("daily_target", True),
        ):
            with self.subTest(key=key, value=value):
                cfg = copy.deepcopy(self.cfg)
                cfg["schedule"][key] = value
                with self.assertRaises(ValueError):
                    validate(cfg)

    def test_missing_mode_and_explicit_fixed_mode_use_existing_slots(self):
        cfg = copy.deepcopy(self.cfg)
        cfg["schedule"].pop("mode")
        expected = sorted(cfg["schedule"]["slots"])
        self.assertEqual(daily_slots(date(2026, 10, 12), cfg), expected)
        self.assertIsNone(daily_quiet_window(date(2026, 10, 12), cfg))
        cfg["schedule"]["mode"] = "fixed"
        cfg["schedule"].pop("random_seed")
        validate(cfg)
        self.assertEqual(daily_slots(date(2026, 10, 13), cfg), expected)
        self.assertIsNone(daily_quiet_window(date(2026, 10, 13), cfg))

    def test_quiet_time_run_only_selects_allowed_future_slots(self):
        day = date(2026, 10, 12)
        self.cfg["schedule"]["lookahead_hours"] = 24
        quiet = daily_quiet_window(day, self.cfg)
        start, end = minute_values([quiet["start"], quiet["end"]])
        midnight = datetime(2026, 10, 12, tzinfo=ZoneInfo("Asia/Shanghai"))
        now = (midnight + timedelta(minutes=start + 150)).astimezone(UTC)
        selected = slots_between(now, self.cfg, [])
        self.assertTrue(selected)
        self.assertGreaterEqual(selected[0], (midnight + timedelta(minutes=end)).astimezone(UTC))
        for due in selected:
            local = due.astimezone(ZoneInfo("Asia/Shanghai"))
            window = daily_quiet_window(local.date(), self.cfg)
            low, high = minute_values([window["start"], window["end"]])
            self.assertFalse(low <= local.hour * 60 + local.minute < high)

    def test_active_day_gap_boundary_is_validated(self):
        self.cfg["schedule"]["minimum_gap_minutes"] = 74
        validate(self.cfg)
        self.assertEqual(len(daily_slots(date(2026, 10, 12), self.cfg)), 15)
        for count, gap in ((1, 1436), (12, 118), (20, 70)):
            with self.subTest(count=count, gap=gap):
                self.cfg["schedule"].update(daily_target=count, minimum_gap_minutes=gap)
                with self.assertRaises(ValueError):
                    validate(self.cfg)

    def test_quiet_window_can_start_or_end_at_midnight(self):
        self.cfg["schedule"]["random_seed"] = "0123456789abcdef0123456789abcdef"
        for day, start, end in (
            (date(2028, 6, 8), "00:00", "05:00"),
            (date(2030, 11, 26), "19:00", "24:00"),
        ):
            with self.subTest(day=day):
                self.assertEqual(daily_quiet_window(day, self.cfg), {
                    "start": start, "end": end, "duration_minutes": 300,
                })
                low, high = minute_values([start, end])
                self.assertTrue(all(not low <= minute < high
                                    for minute in minute_values(daily_slots(day, self.cfg))))

    def test_cross_date_filter_busy_lead_and_repeat_are_stable(self):
        self.cfg["schedule"]["lookahead_hours"] = 24
        now = datetime(2026, 10, 12, 23, 17, tzinfo=ZoneInfo("Asia/Shanghai")).astimezone(UTC)
        slots = slots_between(now, self.cfg, [])
        self.assertTrue(slots)
        self.assertTrue(all(now + timedelta(minutes=10) <= due < now + timedelta(hours=24) for due in slots))
        self.assertEqual(slots_between(now, self.cfg, []), slots)
        for due in slots:
            local = due.astimezone(ZoneInfo("Asia/Shanghai"))
            self.assertIn(local.strftime("%H:%M"), daily_slots(local.date(), self.cfg))
        busy = slots[len(slots) // 2] + timedelta(minutes=20)
        remaining = slots_between(now, self.cfg, [iso(busy), "invalid"])
        self.assertLess(len(remaining), len(slots))
        self.assertTrue(all(abs((due - busy).total_seconds()) >= 45 * 60 for due in remaining))

    def test_fixed_dst_skips_nonexistent_hour_and_uses_fallback_once(self):
        cfg = copy.deepcopy(self.cfg)
        cfg["schedule"].update(mode="fixed", timezone="America/New_York", slots=["01:30", "02:30", "03:30"])
        spring = datetime(2026, 3, 8, 0, tzinfo=ZoneInfo("America/New_York")).astimezone(UTC)
        local_spring = [due.astimezone(ZoneInfo("America/New_York")).strftime("%H:%M") for due in slots_between(spring, cfg, [])]
        self.assertEqual(local_spring, ["01:30", "03:30"])
        fall = datetime(2026, 11, 1, 0, tzinfo=ZoneInfo("America/New_York")).astimezone(UTC)
        fallback = slots_between(fall, cfg, [])
        self.assertEqual(len(fallback), 3)
        self.assertEqual(fallback[0], datetime(2026, 11, 1, 5, 30, tzinfo=UTC))

    def test_random_dst_utc_spacing_still_applies(self):
        cfg = copy.deepcopy(self.cfg)
        cfg["schedule"].update(timezone="America/New_York", lookahead_hours=24)
        for day in ((2026, 3, 8), (2026, 11, 1)):
            now = datetime(*day, tzinfo=ZoneInfo("America/New_York")).astimezone(UTC)
            slots = slots_between(now, cfg, [])
            self.assertTrue(slots)
            for before, after in zip(slots, slots[1:]):
                self.assertGreaterEqual((after - before).total_seconds(), 45 * 60)
            self.assertEqual(len(slots), len(set(slots)))

    def test_estimate_uses_random_capacity_instead_of_fixed_slots(self):
        self.cfg["schedule"]["slots"] = ["10:15"]
        result = estimate(self.cfg)
        self.assertEqual(result["schedule_mode"], "random_daily")
        self.assertEqual(result["daily_slot_capacity"], 15)
        self.assertNotIn("每日发布时间槽少于目标", result["warnings"])
        self.assertEqual(result["buffer_estimated_requests"][0], 30 * (4 * 4 + 15))
        self.cfg["schedule"]["mode"] = "fixed"
        fixed = estimate(self.cfg)
        self.assertEqual(fixed["daily_slot_capacity"], 1)
        self.assertIn("每日发布时间槽少于目标", fixed["warnings"])

    def test_short_lookahead_warns_about_random_lead_gap(self):
        self.cfg["schedule"]["lookahead_hours"] = 6
        warnings = estimate(self.cfg)["warnings"]
        self.assertIn("随机时刻可能落在任务启动后的提前量空窗；应增加队列覆盖时间", warnings)

    def test_four_runs_reach_fifteen_with_sufficient_approved_fixtures(self):
        result = simulate(self.cfg, days=7, scenario="normal")
        self.assertTrue(result["safety_check"], result)
        self.assertEqual(set(result["published_per_day"].values()), {15})
        self.assertEqual(result["network_calls"], 0)
        self.assertEqual(result["billable_calls"], 0)
        self.assertEqual(result["real_posts"], 0)

    def test_missed_run_keeps_daily_target_queue_and_duplicate_guards(self):
        result = simulate(self.cfg, days=7, scenario="missed_run")
        self.assertTrue(result["safety_check"], result)
        self.assertTrue(all(count <= 15 for count in result["published_per_day"].values()))
        self.assertEqual(result["duplicate_remote_texts"], 0)
        self.assertLessEqual(result["peak_queue"], 10)


class RandomPipelineSpacingTests(Base):
    def prepare_ready_posts(self):
        self.cfg["schedule"].update(
            mode="random_daily", random_seed="13af7d6092e448bfa83c4216bd943a7e",
            daily_target=15, lookahead_hours=12,
        )
        day = date(2026, 10, 12)
        first = daily_slots(day, self.cfg)[0]
        hour, minute = map(int, first.split(":"))
        due = datetime(2026, 10, 12, hour, minute, tzinfo=ZoneInfo("Asia/Shanghai")).astimezone(UTC)
        now = due - timedelta(minutes=25)
        self.collector.count = 0
        for index in range(5):
            self.seed(index, now)
        self.assertIn(due, slots_between(now, self.cfg, []))
        return now, due, due - timedelta(minutes=30)

    def assert_recent_post_spacing(self, now, due, sent):
        result = self.pipeline.run(now)
        self.assertEqual(result["submitted"], 5, result)
        self.assertEqual(self.ai.calls, 0)
        planned = [parse_date(post["due_at"]) for post in self.db.posts(["queued"])]
        self.assertNotIn(due, planned)
        self.assertTrue(all(abs((value - sent).total_seconds()) >= 45 * 60 for value in planned))

    def test_recent_remote_sent_post_blocks_first_random_slot(self):
        now, due, sent = self.prepare_ready_posts()
        self.buffer.remote.append({
            "id": "manual-remote-post", "status": "sent", "text": "Manual synthetic post",
            "sentAt": iso(sent), "dueAt": iso(sent), "createdAt": iso(sent),
        })
        self.assert_recent_post_spacing(now, due, sent)

    def test_local_published_post_outside_remote_snapshot_blocks_first_slot(self):
        now, due, sent = self.prepare_ready_posts()
        historical = self.seed("historical", sent)
        self.db.update_post(historical["id"], sent, status="published", published_at=iso(sent))
        self.assert_recent_post_spacing(now, due, sent)


if __name__ == "__main__":
    unittest.main()
