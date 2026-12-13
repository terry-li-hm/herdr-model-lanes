import unittest

from weekly_refresh import WeeklyRefreshDecision, decide_weekly_refresh, week_has_ended


class WeeklyRefreshTests(unittest.TestCase):
    def decide(self, **changes) -> WeeklyRefreshDecision:
        inputs = {
            "now": 100,
            "fetched_at": None,
            "resets_at": 120,
            "attempted_at": None,
            "attempt_unconfirmed": False,
            "force": False,
            "refresh_interval": 5,
            "cache_ttl": 30,
        }
        return decide_weekly_refresh(**(inputs | changes))

    def test_reset_is_inclusive_and_unknown_reset_never_ends(self) -> None:
        self.assertFalse(week_has_ended(100, 99))
        self.assertTrue(week_has_ended(100, 100))
        self.assertTrue(week_has_ended(100, 101))
        self.assertFalse(week_has_ended(None, 101))

    def test_fresh_balance_suppresses_query_only_before_interval(self) -> None:
        recent = self.decide(fetched_at=96)
        self.assertTrue(recent.use_cached_balance)
        self.assertFalse(recent.should_refresh)
        self.assertTrue(self.decide(fetched_at=95).should_refresh)

    def test_age_at_ttl_is_usable_and_one_second_later_is_discarded(self) -> None:
        self.assertEqual(
            self.decide(fetched_at=70, attempted_at=100, attempt_unconfirmed=True),
            WeeklyRefreshDecision(
                effective_now=100,
                use_cached_balance=True,
                discard_expired_balance=False,
                should_refresh=False,
                stale_from_attempt=True,
            ),
        )
        self.assertEqual(
            self.decide(fetched_at=69, attempted_at=100, attempt_unconfirmed=True),
            WeeklyRefreshDecision(
                effective_now=100,
                use_cached_balance=False,
                discard_expired_balance=True,
                should_refresh=False,
                stale_from_attempt=False,
            ),
        )

    def test_reset_overrides_age_for_reuse_but_not_for_disk_expiry(self) -> None:
        for fetched_at, expired in ((70, False), (69, True)):
            with self.subTest(fetched_at=fetched_at):
                decision = self.decide(
                    fetched_at=fetched_at, resets_at=100, attempted_at=99
                )
                self.assertFalse(decision.use_cached_balance)
                self.assertEqual(decision.discard_expired_balance, expired)
                self.assertTrue(decision.should_refresh)

    def test_reset_without_balance_ignores_only_attempts_before_boundary(self) -> None:
        self.assertFalse(
            self.decide(now=99, resets_at=100, attempted_at=99).should_refresh
        )
        self.assertTrue(self.decide(resets_at=100, attempted_at=99).should_refresh)
        self.assertFalse(self.decide(resets_at=100, attempted_at=100).should_refresh)
        self.assertTrue(
            self.decide(now=105, resets_at=100, attempted_at=100).should_refresh
        )
        self.assertFalse(self.decide(resets_at=None, attempted_at=99).should_refresh)

    def test_delayed_force_uses_recorded_attempt_time_even_across_reset(self) -> None:
        for force in (False, True):
            with self.subTest(force=force):
                decision = self.decide(
                    now=99, fetched_at=97, resets_at=100, attempted_at=100, force=force
                )
                self.assertEqual(decision.effective_now, 100)
                self.assertFalse(decision.use_cached_balance)
                self.assertEqual(decision.should_refresh, force)

    def test_same_second_attempt_only_leaves_stale_balance_if_unconfirmed(self) -> None:
        self.assertTrue(
            self.decide(
                fetched_at=100, attempted_at=100, attempt_unconfirmed=True
            ).stale_from_attempt
        )
        self.assertFalse(
            self.decide(fetched_at=100, attempted_at=100).stale_from_attempt
        )
        self.assertTrue(self.decide(fetched_at=99, attempted_at=100).stale_from_attempt)

    def test_timestamp_zero_can_be_a_new_week_attempt(self) -> None:
        decision = self.decide(now=0, resets_at=0, attempted_at=0)
        self.assertFalse(decision.should_refresh)
