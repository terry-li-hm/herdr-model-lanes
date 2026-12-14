"""Exercise five-minute readers through their real caches and attempt records."""

import tempfile
import unittest
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from unittest import mock

import herdr_model_lanes as quota

RESET = 1_800_000_000
INTERVAL = 300
HOUR = 3_600
SESSION = 5 * HOUR
WEEK = 7 * 24 * HOUR
OFFLINE = "synthetic helper unavailable"


def reading(left, reset):
    return {"used_percent": 100 - left, "remaining_percent": left, "resets_at": reset}


def ag_window(left, reset, duration):
    stamp = None if reset is None else datetime.fromtimestamp(reset, UTC).isoformat()
    return {**reading(left, stamp), "window_seconds": duration}


class ResetReaderCases:
    """Run the shared cache contract against each concrete reader."""

    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.cache = Path(directory) / "quota.json"
        self.helper = self.enterContext(
            mock.patch.object(quota, "_load_helper_payload")
        )

    def read(self, now, *, force=False):
        return self.refresh(force, self.cache, now, [self.command])

    def assert_fresh_balance(self, result, left, reset, fetched_at):
        usage, stale, error = result
        self.assertEqual((stale, error), (False, None))
        self.assertEqual(
            getattr(usage, self.primary, None),
            quota.QuotaWindow(100 - left, left, reset, self.duration),
        )
        self.assertEqual(usage.fetched_at, fetched_at)

    def seed_balance(self, fetched_at, reset):
        self.helper.return_value = self.payload(7, reset)
        result = self.read(fetched_at)
        self.assert_fresh_balance(result, 7, reset, fetched_at)
        self.helper.assert_called_once()
        return result[0]

    def test_failure_one_second_before_reset_does_not_hide_crossing(self):
        for now in (RESET, RESET + 1):
            with self.subTest(first_request=now):
                self.cache = self.cache.with_name(f"crossing-{now}.json")
                self.helper.reset_mock(side_effect=True)
                prior = self.seed_balance(RESET - INTERVAL - 1, RESET)
                self.helper.side_effect = quota.QuotaError(OFFLINE)
                self.assertEqual(self.read(RESET - 1), (prior, True, OFFLINE))
                self.assertEqual(self.helper.call_count, 2)

                self.helper.side_effect = None
                self.helper.return_value = self.payload(99, RESET + HOUR)
                fresh = self.read(now)
                self.assertEqual(self.helper.call_count, 3)
                self.assert_fresh_balance(fresh, 99, RESET + HOUR, now)
                self.assertEqual(self.read(now + 1), fresh)
                self.assertEqual(self.helper.call_count, 3)

    def test_failure_at_reset_drops_balance_and_backs_off_for_five_minutes(self):
        self.seed_balance(RESET - 60, RESET)
        self.helper.side_effect = quota.QuotaError(OFFLINE)
        # Force establishes an at-reset attempt independently of rollover detection.
        failed = self.read(RESET, force=True)
        with self.subTest(attempt="at reset"):
            self.assertEqual(self.helper.call_count, 2)
            self.assertEqual(failed, (None, False, OFFLINE))
        for now in (RESET, RESET + 1, RESET + INTERVAL - 1):
            with self.subTest(backoff_at=now):
                self.assertEqual(self.read(now), (None, False, None))
                self.assertEqual(self.helper.call_count, 2)

        self.helper.side_effect = None
        self.helper.return_value = self.payload(96, RESET + HOUR)
        retried = self.read(RESET + INTERVAL)
        self.assertEqual(self.helper.call_count, 3)
        self.assert_fresh_balance(retried, 96, RESET + HOUR, RESET + INTERVAL)

    def test_delayed_caller_cannot_resurrect_balance_or_rewind_backoff(self):
        self.seed_balance(RESET - 60, RESET)
        self.helper.side_effect = quota.QuotaError(OFFLINE)
        self.read(RESET, force=True)
        with self.subTest(force=False):
            self.assertEqual(self.read(RESET - 1), (None, False, None))
            self.assertEqual(self.helper.call_count, 2)

        # A delayed forced query may run, but its pre-reset clock cannot make
        # a reply ending at the already attempted reset usable again.
        self.helper.side_effect = None
        self.helper.return_value = self.payload(12, RESET)
        forced = self.read(RESET - 1, force=True)
        with self.subTest(force=True):
            self.assertEqual(self.helper.call_count, 3)
            self.assertEqual(forced[:2], (None, False))
            self.assertTrue(forced[2])
        self.assertEqual(self.read(RESET + INTERVAL - 1), (None, False, None))
        self.assertEqual(self.helper.call_count, 3)

    def test_already_ended_reply_is_a_failure_and_enters_backoff(self):
        self.helper.return_value = self.payload(3, RESET - 1)
        failed = self.read(RESET)
        self.assertEqual(failed[:2], (None, False))
        self.assertTrue(failed[2])
        self.assertEqual(self.read(RESET + 1), (None, False, None))
        self.helper.assert_called_once()

    def test_unused_balance_without_reset_respects_ordinary_cadence(self):
        self.helper.return_value = self.payload(100, None)
        initial = self.read(RESET)
        self.assert_fresh_balance(initial, 100, None, RESET)
        self.assertEqual(self.read(RESET + 1), initial)
        self.assertEqual(self.read(RESET + INTERVAL - 1), initial)
        self.helper.assert_called_once()

        due = self.read(RESET + INTERVAL)
        self.assert_fresh_balance(due, 100, None, RESET + INTERVAL)
        self.assertEqual(self.helper.call_count, 2)

    def test_force_bypasses_backoff_and_live_balance_survives_failure_stale(self):
        live_until = RESET + HOUR
        prior = self.seed_balance(RESET - 1, live_until)
        self.helper.side_effect = quota.QuotaError(OFFLINE)
        self.assertEqual(self.read(RESET, force=True), (prior, True, OFFLINE))
        self.assertEqual(self.read(RESET + 1), (prior, True, None))
        self.assertEqual(self.helper.call_count, 2)

        self.helper.side_effect = None
        self.helper.return_value = self.payload(6, live_until)
        forced = self.read(RESET + 2, force=True)
        self.assert_fresh_balance(forced, 6, live_until, RESET + 2)
        self.assertEqual(self.helper.call_count, 3)


class GlmResetTests(ResetReaderCases, unittest.TestCase):
    refresh = staticmethod(quota._refresh_glm)
    command = "synthetic-glm"
    primary = "five_hour"
    duration = SESSION

    def payload(self, left, reset):
        return {"five_hour": reading(left, reset)}


class AntigravityResetTests(ResetReaderCases, unittest.TestCase):
    refresh = staticmethod(quota._refresh_antigravity)
    command = "synthetic-antigravity"
    primary = "gemini"
    duration = WEEK

    def payload(self, left, reset):
        return {"gemini": ag_window(left, reset, WEEK)}

    def test_each_window_can_trigger_refresh_just_after_its_own_end(self):
        durations = {
            "gemini": SESSION,
            "third_party": SESSION,
            "gemini_weekly": WEEK,
            "third_party_weekly": WEEK,
            "gemini_session": SESSION,
            "third_party_session": SESSION,
        }
        for field, duration in durations.items():
            with self.subTest(window=field):
                self.cache = self.cache.with_name(f"{field}.json")
                self.helper.reset_mock()
                # Only this field ends; a sibling must not be needed to trigger it.
                before = {
                    "gemini": ag_window(52, RESET + 2 * HOUR, SESSION),
                    "third_party": ag_window(64, RESET + 3 * HOUR, SESSION),
                    field: ag_window(80, RESET, duration),
                }
                self.helper.return_value = before
                initial, stale, error = self.read(RESET - 15)
                self.assertEqual((stale, error), (False, None))
                self.assertEqual(
                    getattr(initial, field, None),
                    quota.QuotaWindow(20, 80, RESET, duration),
                )
                self.helper.assert_called_once()

                live_until = RESET + duration
                self.helper.return_value = {
                    **before,
                    field: ag_window(98, live_until, duration),
                }
                usage, stale, error = self.read(RESET + 1)
                self.assertEqual(self.helper.call_count, 2)
                self.assertEqual((stale, error), (False, None))
                self.assertEqual(
                    getattr(usage, field, None),
                    quota.QuotaWindow(2, 98, live_until, duration),
                )
                self.assertEqual(usage.fetched_at, RESET + 1)

    def test_new_boundary_during_backoff_prunes_ended_windows_without_promoting_primary(
        self,
    ):
        next_reset = RESET + 60
        self.helper.return_value = {
            "gemini": ag_window(28, next_reset, SESSION),
            "gemini_weekly": ag_window(65, RESET + 2 * 24 * HOUR, WEEK),
            "gemini_session": ag_window(28, next_reset, SESSION),
            "third_party": ag_window(35, RESET + 3 * 24 * HOUR, WEEK),
            "third_party_session": ag_window(62, RESET, SESSION),
            "third_party_weekly": ag_window(35, RESET + 3 * 24 * HOUR, WEEK),
        }
        initial, stale, error = self.read(RESET - 20)
        self.assertEqual((stale, error), (False, None))
        self.assertIsNotNone(initial)
        self.helper.assert_called_once()
        self.helper.side_effect = quota.QuotaError(OFFLINE)

        # The optional session expires behind two live primaries; the next
        # boundary is independent even though the first attempt is still recent.
        first = self.read(RESET)
        self.assertEqual(self.helper.call_count, 2)
        first_live = replace(initial, third_party_session=None)
        self.assertEqual(first, (first_live, True, OFFLINE))
        self.assertEqual(self.read(next_reset - 1), (first_live, True, None))
        self.assertEqual(self.helper.call_count, 2)

        second = self.read(next_reset)
        self.assertEqual(self.helper.call_count, 3)
        second_live = replace(first_live, gemini=None, gemini_session=None)
        self.assertEqual(second, (second_live, True, OFFLINE))
        self.assertEqual(self.read(next_reset + 1), (second_live, True, None))
        self.assertEqual(self.helper.call_count, 3)

    def test_already_ended_optional_member_rejects_the_entire_mixed_reply(self):
        prior = self.seed_balance(RESET - INTERVAL, RESET + 24 * HOUR)
        self.helper.return_value = {
            "gemini": ag_window(90, RESET + 24 * HOUR, WEEK),
            "gemini_session": ag_window(81, RESET, SESSION),
        }
        usage, stale, error = self.read(RESET)
        self.assertEqual((usage, stale), (prior, True))
        self.assertTrue(error)
        self.assertEqual(self.read(RESET + 1), (prior, True, None))
        self.assertEqual(self.helper.call_count, 2)

    def test_unused_optional_session_never_shortens_failure_backoff(self):
        self.helper.return_value = {
            "gemini": ag_window(23, RESET + 24 * HOUR, WEEK),
            "gemini_session": ag_window(100, None, SESSION),
        }
        initial, stale, error = self.read(RESET - INTERVAL)
        self.assertEqual((stale, error), (False, None))
        self.assertEqual(
            getattr(initial, "gemini_session", None),
            quota.QuotaWindow(0, 100, None, SESSION),
        )
        self.helper.side_effect = quota.QuotaError(OFFLINE)
        self.assertEqual(self.read(RESET), (initial, True, OFFLINE))
        self.assertEqual(self.read(RESET + INTERVAL - 1), (initial, True, None))
        self.assertEqual(self.helper.call_count, 2)

    def test_weekly_reset_survives_expiry_of_the_cached_percentages(self):
        self.seed_balance(RESET - 7 * HOUR, RESET)
        self.helper.side_effect = quota.QuotaError(OFFLINE)
        # More than six hours old, but the real weekly boundary is still ahead.
        self.assertEqual(self.read(RESET - HOUR + 1), (None, False, OFFLINE))
        # Timing metadata may remain, but the old percentages must be gone on disk.
        if self.cache.exists():
            stored = self.cache.read_text(encoding="utf-8")
            self.assertNotIn('"used_percent"', stored)
            self.assertNotIn('"remaining_percent"', stored)
        self.assertEqual(self.read(RESET - HOUR + 2), (None, False, None))
        self.assertEqual(self.helper.call_count, 2)
        self.assertEqual(self.read(RESET - 1), (None, False, OFFLINE))
        self.assertEqual(self.helper.call_count, 3)

        self.helper.side_effect = None
        self.helper.return_value = self.payload(98, RESET + WEEK)
        fresh = self.read(RESET)
        self.assertEqual(self.helper.call_count, 4)
        self.assert_fresh_balance(fresh, 98, RESET + WEEK, RESET)

    def test_only_exact_timing_records_can_interrupt_backoff(self):
        field = "expired_window_resets_at"
        timing = {field: {"gemini": RESET}}
        ordinary = {"gemini": reading(7, RESET), "fetched_at": RESET - 10}
        invalid_records = [
            {field: [RESET]},
            {field: {"five_hour": RESET}},
            {**timing, "extra": 1},
            {**timing, "source": None},
            {**timing, **ordinary},
            {**ordinary, "source": "removed-selector"},
            {**ordinary, "third_party": reading(7, None)},
            {"gemini_weekly": reading(7, RESET), "fetched_at": RESET - 10},
        ]
        # One valid boundary must not be salvaged from an invalid timing map.
        for invalid in (True, False, None, float(RESET), str(RESET), reading(7, RESET)):
            invalid_records.append({field: {"gemini": RESET, "gemini_weekly": invalid}})

        attempt = quota._attempt_path(self.cache)
        quota._save_attempt(attempt, RESET - 1, unconfirmed=True)
        for record in invalid_records:
            with self.subTest(record=record):
                quota._save_json(self.cache, record)
                self.assertEqual(self.read(RESET), (None, False, None))
                self.helper.assert_not_called()

        quota._save_json(self.cache, timing)
        self.helper.return_value = self.payload(98, RESET + WEEK)
        self.assert_fresh_balance(self.read(RESET), 98, RESET + WEEK, RESET)
        self.helper.assert_called_once()

    def test_distinct_resets_survive_loss_of_primary_and_ttl_during_backoff(self):
        self.helper.return_value = {
            "gemini": ag_window(7, RESET, WEEK),
            "gemini_session": ag_window(12, RESET + 20, SESSION),
            "gemini_weekly": ag_window(40, RESET + 40, WEEK),
            "third_party_weekly": ag_window(29, RESET + 60, WEEK),
        }
        initial, stale, error = self.read(RESET - quota.CACHE_TTL_SECS)
        self.assertEqual((stale, error), (False, None))
        self.helper.side_effect = quota.QuotaError(OFFLINE)
        self.assertEqual(self.read(RESET), (None, False, OFFLINE))
        self.assertEqual(quota.load_antigravity_cache(self.cache), initial)

        self.assertEqual(self.read(RESET + 1), (None, False, None))
        self.assertNotIn("percent", self.cache.read_text(encoding="utf-8"))
        self.assertEqual(self.read(RESET + 19), (None, False, None))
        self.assertEqual(self.read(RESET + 20), (None, False, OFFLINE))
        self.assertEqual(self.read(RESET + 39), (None, False, None))
        self.assertEqual(self.helper.call_count, 3)

        self.helper.side_effect = None
        self.helper.return_value = self.payload(99, RESET + WEEK)
        fresh = self.read(RESET + 40)
        self.assert_fresh_balance(fresh, 99, RESET + WEEK, RESET + 40)
        self.assertEqual(self.read(RESET + 60), fresh)
        self.assertEqual(self.helper.call_count, 4)

    def test_failed_balance_replacement_keeps_only_live_fallback_unconfirmed(self):
        self.helper.return_value = {
            "gemini": ag_window(7, RESET + WEEK, WEEK),
            "gemini_session": ag_window(29, RESET, SESSION),
        }
        prior, stale, error = self.read(RESET - 10)
        self.assertEqual((stale, error), (False, None))
        attempt = quota._attempt_path(self.cache)
        pending = quota._AttemptRecord(RESET, unconfirmed=True)
        replace_file = quota.os.replace

        def reply(*args):
            self.assertEqual(quota._load_attempt(attempt), pending)
            return self.payload(99, RESET + WEEK)

        def fail_balance_only(source, destination):
            if destination == self.cache:
                raise OSError("synthetic replacement failure")
            replace_file(source, destination)

        self.helper.side_effect = reply
        with mock.patch.object(quota.os, "replace", side_effect=fail_balance_only):
            usage, stale, error = self.read(RESET)
        live = replace(prior, gemini_session=None)
        self.assertEqual((usage, stale), (live, True))
        self.assertTrue(error)
        self.assertEqual(quota._load_attempt(attempt), pending)
        self.assertEqual(quota.load_antigravity_cache(self.cache), prior)
        self.assertEqual(self.read(RESET + 1), (live, True, None))
        self.assertEqual(self.helper.call_count, 2)


class GlmCacheTests(unittest.TestCase):
    def test_failed_expiry_replacement_retries_without_serving_the_balance(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        cache = Path(directory) / "quota.json"
        helper = self.enterContext(mock.patch.object(quota, "_load_helper_payload"))

        def read(now):
            return quota._refresh_glm(False, cache, now, ["synthetic-glm"])

        last_live = RESET - 10
        helper.return_value = {"five_hour": reading(7, RESET)}
        prior, stale, error = read(last_live - quota.CACHE_TTL_SECS)
        self.assertEqual((stale, error), (False, None))
        helper.side_effect = quota.QuotaError(OFFLINE)
        self.assertEqual(read(last_live), (prior, True, OFFLINE))
        with mock.patch.object(quota.os, "replace", side_effect=OSError(OFFLINE)):
            with mock.patch.object(
                Path, "unlink", side_effect=PermissionError(OFFLINE)
            ):
                self.assertEqual(read(last_live + 1), (None, False, None))
            self.assertTrue(cache.exists())
            self.assertEqual(read(last_live + 1), (None, False, None))
        self.assertFalse(cache.exists())
        # A caller sampled one second earlier must not recover the old balance.
        self.assertEqual(read(last_live), (None, False, None))
        self.assertEqual(read(RESET), (None, False, None))
        self.assertEqual(helper.call_count, 2)
        self.assertEqual(read(last_live + INTERVAL), (None, False, OFFLINE))
        self.assertEqual(helper.call_count, 3)


class AttemptReadFailureTests(unittest.TestCase):
    def test_unreadable_glm_attempt_blocks_delayed_reads_and_refreshes(self):
        self.check_attempt_failure(
            quota._refresh_glm, "five_hour", lambda left: reading(left, RESET)
        )

    def test_unreadable_antigravity_attempt_blocks_delayed_reads_and_refreshes(self):
        self.check_attempt_failure(
            quota._refresh_antigravity,
            "gemini",
            lambda left: ag_window(left, RESET, WEEK),
        )

    def check_attempt_failure(self, refresh, primary, window):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        cache = Path(directory) / "quota.json"
        attempt = quota._attempt_path(cache)
        helper = self.enterContext(mock.patch.object(quota, "_load_helper_payload"))

        def read(now, *, force=False):
            return refresh(force, cache, now, ["synthetic-helper"])

        fetched_at = RESET - 60
        self.assertFalse(attempt.exists())
        helper.return_value = {primary: window(7)}
        usage, stale, error = read(fetched_at)
        self.assertEqual((usage.fetched_at, stale, error), (fetched_at, False, None))
        helper.side_effect = quota.QuotaError(OFFLINE)
        self.assertEqual(read(RESET, force=True), (None, False, OFFLINE))
        pending = quota._AttemptRecord(RESET, unconfirmed=True)
        self.assertEqual(quota._load_attempt(attempt), pending)

        # Only the attempt read fails. A mistaken refresh could still replace it.
        helper.side_effect = None
        helper.return_value = {primary: window(12)}
        read_text = Path.read_text

        def deny_attempt(path, *args, **kwargs):
            nonlocal attempt_reads
            if path == attempt:
                attempt_reads += 1
                raise PermissionError()
            return read_text(path, *args, **kwargs)

        expired = fetched_at + quota.CACHE_TTL_SECS + 1
        for now, force in ((RESET - 1, False), (RESET - 1, True), (expired, False)):
            with self.subTest(now=now, force=force):
                attempt_reads = 0
                with mock.patch.object(Path, "read_text", deny_attempt):
                    usage, stale, error = read(now, force=force)
                self.assertEqual(attempt_reads, 1)
                self.assertEqual((usage, stale), (None, False))
                self.assertIsInstance(error, str)
                self.assertTrue(error)
                self.assertEqual(helper.call_count, 2)
                self.assertEqual(quota._load_attempt(attempt), pending)
                if now == expired:
                    self.assertEqual(
                        quota.json.loads(cache.read_text(encoding="utf-8")),
                        {"expired_window_resets_at": {primary: RESET}},
                    )
                else:
                    self.assertEqual(read(RESET + INTERVAL - 1), (None, False, None))
                    self.assertEqual(helper.call_count, 2)
