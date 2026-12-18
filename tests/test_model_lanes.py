import json
import multiprocessing
import stat
import sys
import tempfile
import threading
import tomllib
import unittest
from dataclasses import replace
from pathlib import Path
from unittest import mock

import herdr_model_lanes as quota

NOW = 1_700_000_000


def window(used: int, remaining: int, reset_delta: int | None) -> quota.QuotaWindow:
    resets_at = None if reset_delta is None else NOW + reset_delta
    return quota.QuotaWindow(used, remaining, resets_at)


def codex_bank_usage(bank: object) -> quota.CodexUsage:
    return quota.parse_codex_usage(
        {
            "rateLimits": {
                "primary": {
                    "usedPercent": 11,
                    "windowDurationMins": 10_080,
                    "resetsAt": NOW + 10_000,
                },
                "planType": "pro",
            },
            "rateLimitResetCredits": bank,
        },
        NOW,
    )


def credit_detail(credit_id: str, expires_at: object) -> dict:
    return {"id": credit_id, "status": "available", "expiresAt": expires_at}


class CodexParseTests(unittest.TestCase):
    def test_parses_weekly_primary_window(self) -> None:
        payload = {
            "rateLimits": {
                "primary": {
                    "usedPercent": 93,
                    "windowDurationMins": 10_080,
                    "resetsAt": 1_787_201_523,
                },
                "secondary": None,
                "planType": "pro",
            }
        }

        usage = quota.parse_codex_usage(payload, fetched_at=NOW)

        self.assertEqual(usage.weekly.remaining_percent, 7)
        self.assertEqual(usage.weekly.resets_at, 1_787_201_523)
        self.assertEqual(usage.plan, "pro")

    def test_parses_available_reset_credits_and_ignores_malformed_entries(self) -> None:
        payload = {
            "rateLimits": {
                "primary": {
                    "usedPercent": 11,
                    "windowDurationMins": 10_080,
                    "resetsAt": NOW + 6 * 86_400,
                },
                "planType": "pro",
            },
            "rateLimitResetCredits": {
                "availableCount": 99,
                "credits": [
                    {
                        "id": None,
                        "description": "Not part of normalized quota",
                        "expiresAt": NOW + 2_000,
                        "grantedAt": NOW - 10.5,
                        "status": "AVAILABLE",
                        "resetType": "otherResetType",
                        "title": "Another reset",
                    },
                    {
                        "expiresAt": NOW + 1_000.5,
                        "grantedAt": True,
                        "status": "available",
                        "resetType": "",
                        "title": 10,
                    },
                    {"expiresAt": NOW + 900, "status": "used"},
                    {"expiresAt": NOW + 800},
                    "not a credit",
                    *[
                        {"expiresAt": value, "status": "available"}
                        for value in (
                            None,
                            True,
                            0,
                            -1,
                            "10",
                            float("inf"),
                            float("nan"),
                        )
                    ],
                ],
            },
        }

        usage = quota.parse_codex_usage(payload, fetched_at=NOW)

        self.assertEqual(usage.weekly, window(11, 89, 6 * 86_400))
        self.assertEqual(
            usage.reset_credits,
            (
                quota.CodexResetCredit(NOW + 1_000),
                quota.CodexResetCredit(
                    NOW + 2_000,
                    NOW - 11,
                    "available",
                    "otherResetType",
                    "Another reset",
                ),
            ),
        )

    def test_reset_credit_bank_is_optional(self) -> None:
        payload = {
            "rateLimits": {
                "primary": {
                    "usedPercent": 11,
                    "windowDurationMins": 10_080,
                    "resetsAt": NOW + 6 * 86_400,
                },
            },
        }
        usage = quota.parse_codex_usage(payload, NOW)
        self.assertEqual(usage.reset_credits, ())
        self.assertIsNone(usage.reset_credit_bank)
        for bank in (None, [], "invalid", {}, {"credits": {}}):
            with self.subTest(bank=bank):
                payload["rateLimitResetCredits"] = bank
                usage = quota.parse_codex_usage(payload, NOW)
                self.assertEqual(usage.reset_credits, ())
                self.assertIsNone(usage.reset_credit_bank)

    def test_authoritative_count_and_coverage(self) -> None:
        early = credit_detail("early", NOW + 10)
        later = credit_detail("later", NOW + 20)
        same_date = credit_detail("same-date", NOW + 10)
        no_expiry = credit_detail("no-expiry", None)
        inactive = [
            {"id": "spent", "status": "used"},
            {**credit_detail("redeeming", None), "status": "redeeming"},
            {**credit_detail("redeemed", NOW + 30), "status": "redeemed"},
        ]
        cases = (
            (3, None, False, 0, ()),
            (3, [early], False, 0, (NOW + 10,)),
            (2, [later, *inactive, early], True, 0, (NOW + 10, NOW + 20)),
            (2, [early, same_date], True, 0, (NOW + 10,) * 2),
            (2, [early, no_expiry], True, 1, (NOW + 10,)),
            (2, [no_expiry, credit_detail("another", None)], True, 2, ()),
            (3, [early, no_expiry], False, 1, (NOW + 10,)),
            (0, None, True, 0, ()),
            (0, inactive, True, 0, ()),
            (0, [early], False, 0, (NOW + 10,)),
            (0, {}, False, 0, ()),
        )
        for count, credits, complete, non_expiring, dates in cases:
            with self.subTest(count=count, credits=credits):
                usage = codex_bank_usage({"availableCount": count, "credits": credits})
                self.assertEqual(
                    usage.reset_credit_bank,
                    quota.CodexResetCreditBank(count, complete, non_expiring),
                )
                self.assertEqual(
                    tuple(c.expires_at for c in usage.reset_credits), dates
                )

        self.assertEqual(
            codex_bank_usage({"availableCount": 0}).reset_credit_bank,
            quota.CodexResetCreditBank(0, True, 0),
        )

    def test_dated_details_never_supply_an_unreported_count(self) -> None:
        credits = [credit_detail("one", NOW + 10)]
        banks = (
            {"credits": credits},
            *(
                {"availableCount": count, "credits": credits}
                for count in (None, -1, True, False, 1.0, "1")
            ),
        )
        for bank in banks:
            with self.subTest(bank=bank):
                usage = codex_bank_usage(bank)
                self.assertIsNone(usage.reset_credit_bank)
                self.assertEqual(
                    usage.reset_credits, (quota.CodexResetCredit(NOW + 10),)
                )

    def test_unusable_or_contradictory_details_do_not_prove_coverage(self) -> None:
        early = credit_detail("one", NOW + 10)
        missing_expiry = {"id": "one", "status": "available"}
        cases = (
            (1, [missing_expiry], 0),
            (1, [{"status": "available", "expiresAt": NOW + 10}], 0),
            (1, [credit_detail(" ", None)], 0),
            (2, [early, credit_detail("one", NOW + 20)], 0),
            (1, [early, early], 0),
            (1, [credit_detail("one", None), credit_detail("one", None)], 1),
            (1, [early, credit_detail("another", NOW + 20)], 0),
            (1, [early, {"id": "one", "status": "used"}], 0),
            (1, [early, {"id": "other", "expiresAt": NOW + 20}], 0),
            (1, [early, "not a credit"], 0),
            *(
                (1, [credit_detail("one", expiry)], 0)
                for expiry in (
                    NOW,
                    NOW - 1,
                    NOW + 1.0,
                    str(NOW + 1),
                    True,
                    float("inf"),
                    10**20,
                )
            ),
        )
        for count, credits, non_expiring in cases:
            with self.subTest(count=count, credits=credits):
                usage = codex_bank_usage({"availableCount": count, "credits": credits})
                self.assertEqual(
                    usage.reset_credit_bank,
                    quota.CodexResetCreditBank(count, False, non_expiring),
                )

    def test_excess_explicit_nulls_invalidate_only_the_bank(self) -> None:
        dated = credit_detail("dated", NOW + 10)
        nulls = [credit_detail("first", None), credit_detail("second", None)]
        for count in (0, 1):
            with self.subTest(count=count):
                usage = codex_bank_usage(
                    {"availableCount": count, "credits": [dated, *nulls]}
                )
                self.assertIsNone(usage.reset_credit_bank)
                self.assertEqual(usage.weekly, window(11, 89, 10_000))
                self.assertEqual(
                    usage.reset_credits, (quota.CodexResetCredit(NOW + 10),)
                )

    def test_selects_weekly_window_by_duration_not_position(self) -> None:
        payload = {
            "rateLimits": {
                "primary": {
                    "usedPercent": 20,
                    "windowDurationMins": 300,
                    "resetsAt": NOW + 1_000,
                },
                "secondary": {
                    "usedPercent": 61,
                    "windowDurationMins": 10_080,
                    "resetsAt": NOW + 2_000,
                },
            }
        }

        usage = quota.parse_codex_usage(payload, fetched_at=NOW)

        self.assertEqual(usage.weekly.remaining_percent, 39)
        self.assertEqual(usage.weekly.resets_at, NOW + 2_000)

    def test_rejects_non_weekly_or_invalid_percentage(self) -> None:
        with self.assertRaisesRegex(quota.QuotaError, "weekly"):
            quota.parse_codex_usage(
                {
                    "rateLimits": {
                        "primary": {"usedPercent": 20, "windowDurationMins": 300}
                    }
                },
                fetched_at=NOW,
            )
        with self.assertRaisesRegex(quota.QuotaError, "invalid"):
            quota.parse_codex_usage(
                {
                    "rateLimits": {
                        "primary": {
                            "usedPercent": 110,
                            "windowDurationMins": 10_080,
                            "resetsAt": NOW,
                        }
                    }
                },
                fetched_at=NOW,
            )


class ClaudeParseTests(unittest.TestCase):
    def test_parses_live_claude_helper_output(self) -> None:
        payload = {
            "five_hour": {
                "utilization": 2.0,
                "resets_at": "2023-11-14T23:13:20Z",
            },
            "seven_day": {
                "utilization": 9.0,
                "resets_at": "2023-11-20T22:13:20Z",
            },
            "seven_day_sonnet": None,
            "extra_usage": {"is_enabled": False},
        }

        usage = quota.parse_claude_usage(payload, fetched_at=NOW)

        self.assertEqual(usage.weekly.remaining_percent, 91)
        self.assertEqual(usage.session.remaining_percent, 98)
        self.assertIsNone(usage.sonnet)
        self.assertFalse(usage.source_stale)

    def test_preserves_helper_fallback_staleness_and_age(self) -> None:
        payload = {
            "five_hour": {"utilization": 20, "resets_at": None},
            "seven_day": {"utilization": 40, "resets_at": None},
            "seven_day_sonnet": None,
            "stale": True,
            "stale_age_seconds": 7_200,
        }

        usage = quota.parse_claude_usage(payload, fetched_at=NOW)

        self.assertTrue(usage.source_stale)
        self.assertEqual(usage.fetched_at, NOW - 7_200)
        self.assertIsNone(usage.weekly.resets_at)

    def test_rejects_live_weekly_window_without_reset(self) -> None:
        with self.assertRaisesRegex(quota.QuotaError, "reset"):
            quota.parse_claude_usage(
                {"seven_day": {"utilization": 9, "resets_at": None}},
                fetched_at=NOW,
            )


class FormatTests(unittest.TestCase):
    def test_formats_both_weekly_allowances_and_warnings(self) -> None:
        codex = quota.CodexUsage(window(93, 7, 6 * 86_400 + 3 * 3_600), NOW, "pro")
        claude = quota.ClaudeUsage(
            weekly=window(9, 91, 5 * 86_400 + 2 * 3_600),
            session=window(2, 98, 2 * 3_600),
            sonnet=None,
            fetched_at=NOW,
        )

        self.assertEqual(
            quota.format_quota(codex, claude, now=NOW),
            "Cx 7%!! · 6d3h | Cl 91% · 5d2h",
        )

    def test_surfaces_tighter_five_hour_and_sonnet_constraints(self) -> None:
        claude = quota.ClaudeUsage(
            weekly=window(50, 50, 6 * 86_400),
            session=window(85, 15, 2 * 3_600),
            sonnet=window(92, 8, 3 * 86_400),
            fetched_at=NOW,
        )

        self.assertEqual(
            quota.format_quota(None, claude, now=NOW),
            "Cx n/a | Cl 50% · 6d0h / 5h 15%! · 2h / S 8%!! · 3d0h",
        )

    def test_marks_sources_stale_and_keeps_unknown_independent(self) -> None:
        claude = quota.ClaudeUsage(
            weekly=window(9, 91, None),
            session=None,
            sonnet=None,
            fetched_at=NOW,
            source_stale=True,
        )

        self.assertEqual(
            quota.format_quota(None, claude, now=NOW),
            "Cx n/a | Cl 91%~",
        )

    def test_coerces_wrong_type_optional_segments_to_na(self) -> None:
        wrong = quota.GrokUsage(window(50, 50, 10_000), NOW)

        line = quota.format_quota(
            None,
            None,
            now=NOW,
            grok="not-a-usage",
            glm=wrong,
            antigravity=wrong,
            kimi=wrong,
            cursor=wrong,
        )

        self.assertEqual(
            line,
            "Cx n/a | Cl n/a | Gk n/a | Gl n/a | Ag n/a | Km n/a | Cu n/a",
        )


class CacheTests(unittest.TestCase):
    def test_round_trips_only_normalized_fields(self) -> None:
        codex = quota.CodexUsage(window(93, 7, 10_000), NOW, "pro")
        claude = quota.ClaudeUsage(
            weekly=window(9, 91, 20_000),
            session=window(2, 98, 1_000),
            sonnet=None,
            fetched_at=NOW,
        )
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            codex_path = root / quota.CODEX_CACHE_FILENAME
            claude_path = root / quota.CLAUDE_CACHE_FILENAME
            quota.save_codex_cache(codex_path, codex)
            quota.save_claude_cache(claude_path, claude)
            codex_raw = json.loads(codex_path.read_text())
            claude_raw = json.loads(claude_path.read_text())

            self.assertEqual(quota.load_codex_cache(codex_path), codex)
            self.assertEqual(quota.load_claude_cache(claude_path), claude)

        self.assertEqual(codex_raw.pop("reset_credits"), [])
        self.assertEqual(set(codex_raw), {"weekly", "fetched_at", "plan"})
        self.assertEqual(
            set(claude_raw),
            {"weekly", "session", "sonnet", "fetched_at", "source_stale"},
        )
        self.assertNotIn("access_token", json.dumps(claude_raw).lower())

    def test_codex_cache_round_trips_and_ignores_bad_reset_credits(self) -> None:
        credit = quota.CodexResetCredit(NOW + 3_600, NOW - 3_600)
        codex = quota.CodexUsage(window(11, 89, 6 * 86_400), NOW, "pro", (credit,))
        expected = {
            "expires_at": NOW + 3_600,
            "granted_at": NOW - 3_600,
            "status": "available",
            "reset_type": "codexRateLimits",
            "title": "Full reset",
        }
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / quota.CODEX_CACHE_FILENAME
            quota.save_codex_cache(path, codex)
            self.assertEqual(quota.load_codex_cache(path), codex)
            raw = json.loads(path.read_text())
            self.assertEqual(raw["reset_credits"], [expected])

            raw["reset_credits"] = [
                None,
                {**expected, "expires_at": float("inf")},
                {**expected, "expires_at": True},
                {**expected, "status": False},
                {"status": "available"},
                {**expected, "description": "Not cached"},
            ]
            path.write_text(json.dumps(raw))
            self.assertEqual(quota.load_codex_cache(path), codex)

            for invalid_bank in (None, {}, "invalid"):
                with self.subTest(invalid_bank=invalid_bank):
                    raw["reset_credits"] = invalid_bank
                    path.write_text(json.dumps(raw))
                    self.assertEqual(
                        quota.load_codex_cache(path),
                        quota.CodexUsage(codex.weekly, NOW, "pro"),
                    )

    def test_codex_credit_bank_round_trips_only_normalized_evidence(self) -> None:
        dated = credit_detail("private-dated-id", NOW + 10)
        non_expiring = {
            **credit_detail("private-non-expiring-id", None),
            "title": "Uncached non-expiring title",
        }
        cases = (
            (2, [dated], False, 0),
            (2, [dated, non_expiring], True, 1),
            (1, [non_expiring], True, 1),
            (3, None, False, 0),
            (0, None, True, 0),
            (2, [non_expiring], False, 1),
        )
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / quota.CODEX_CACHE_FILENAME
            for count, credits, complete, non_expiring_count in cases:
                with self.subTest(count=count, credits=credits):
                    usage = codex_bank_usage(
                        {"availableCount": count, "credits": credits}
                    )
                    quota.save_codex_cache(path, usage)
                    encoded = path.read_text()
                    raw = json.loads(encoded)
                    self.assertEqual(
                        raw["reset_credit_bank"],
                        {
                            "available_count": count,
                            "expiries_complete": complete,
                            "non_expiring_count": non_expiring_count,
                        },
                    )
                    self.assertNotIn("private-", encoded)
                    self.assertNotIn(non_expiring["title"], encoded)
                    self.assertEqual(quota.load_codex_cache(path), usage)

    def test_malformed_cached_bank_metadata_leaves_legacy_usage_intact(self) -> None:
        usage = codex_bank_usage({"credits": [credit_detail("one", NOW + 10)]})
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / quota.CODEX_CACHE_FILENAME
            invalid_usage = replace(
                usage, reset_credit_bank=quota.CodexResetCreditBank(1, False, 2)
            )
            quota.save_codex_cache(path, invalid_usage)
            raw = json.loads(path.read_text())
            self.assertNotIn("reset_credit_bank", raw)
            self.assertEqual(quota.load_codex_cache(path), usage)

            complete = {
                "available_count": 1,
                "expiries_complete": True,
                "non_expiring_count": 0,
            }
            for malformed in (
                None,
                [],
                {"available_count": 1, "expiries_complete": True},
                {**complete, "available_count": True},
                {**complete, "available_count": -1},
                {**complete, "expiries_complete": 1},
                {**complete, "non_expiring_count": -1},
                {**complete, "non_expiring_count": 0.0},
                {**complete, "non_expiring_count": 2},
                {**complete, "non_expiring_count": 2, "expiries_complete": False},
            ):
                with self.subTest(bank=malformed):
                    raw["reset_credit_bank"] = malformed
                    path.write_text(json.dumps(raw))
                    self.assertEqual(quota.load_codex_cache(path), usage)

    def test_cached_claim_requires_accounted_for_dates_without_coercion(self) -> None:
        usage = codex_bank_usage(
            {"availableCount": 1, "credits": [credit_detail("one", NOW + 10)]}
        )
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / quota.CODEX_CACHE_FILENAME
            quota.save_codex_cache(path, usage)
            raw = json.loads(path.read_text())
            dated = raw["reset_credits"][0]
            for credits in (
                None,
                [],
                [dated, dated],
                [{**dated, "expires_at": float(NOW + 10)}],
                [{**dated, "expires_at": NOW}],
                [{**dated, "status": "used"}],
            ):
                with self.subTest(credits=credits):
                    raw["reset_credits"] = credits
                    path.write_text(json.dumps(raw))
                    loaded = quota.load_codex_cache(path)
                    self.assertEqual(loaded.weekly, usage.weekly)
                    self.assertEqual(
                        loaded.reset_credit_bank,
                        quota.CodexResetCreditBank(1, False, 0),
                    )

    def test_loads_legacy_codex_cache_without_reset_credits(self) -> None:
        weekly = window(11, 89, 6 * 86_400)
        raw = {
            "weekly": {
                "used_percent": 11,
                "remaining_percent": 89,
                "resets_at": weekly.resets_at,
            },
            "fetched_at": NOW,
            "plan": "pro",
        }
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / quota.CODEX_CACHE_FILENAME
            path.write_text(json.dumps(raw))

            self.assertEqual(
                quota.load_codex_cache(path), quota.CodexUsage(weekly, NOW, "pro")
            )


class CodexResetHistoryTests(unittest.TestCase):
    def setUp(self) -> None:
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.cache = Path(directory) / quota.CODEX_CACHE_FILENAME
        self.history = self.cache.with_name(quota.CODEX_RESET_HISTORY_FILENAME)

    def save(self, *credits: quota.CodexResetCredit, now: int = NOW) -> None:
        quota.save_codex_cache(
            self.cache, quota.CodexUsage(window(11, 89, 10_000), now, "pro", credits)
        )

    def test_first_active_snapshot_and_unchanged_repeat(self) -> None:
        later = quota.CodexResetCredit(NOW + 200, NOW - 60)
        undated = quota.CodexResetCredit(NOW + 100)
        dated = quota.CodexResetCredit(NOW + 100, NOW - 120)
        inactive = quota.CodexResetCredit(NOW + 300, status="used")
        expired = quota.CodexResetCredit(NOW)
        self.save(later, dated, inactive, undated, expired)
        self.assertEqual(self.history.name, "codex-reset-history.jsonl")
        self.assertEqual(stat.S_IMODE(self.history.stat().st_mode), 0o600)
        self.assertEqual(
            quota.load_codex_reset_history(self.history),
            [
                {
                    "observed_at": NOW,
                    "available_count": 3,
                    "next_expires_at": NOW + 100,
                    "added_expiries": [NOW + 100, NOW + 200],
                    "expired_expiries": [],
                    "consumed_or_removed_expiries": [],
                    "credits": [
                        {
                            "expires_at": credit.expires_at,
                            "granted_at": credit.granted_at,
                            "reset_type": credit.reset_type,
                            "title": credit.title,
                        }
                        for credit in (undated, dated, later)
                    ],
                }
            ],
        )
        first = self.history.read_bytes()
        self.assertEqual(len(first.splitlines()), 1)
        self.save(undated, later, dated, now=NOW + 1)
        self.assertEqual(self.history.read_bytes(), first)

    def test_bank_metadata_leaves_legacy_history_and_sidebar_unchanged(self) -> None:
        dated = credit_detail("dated", NOW + 100)
        legacy = codex_bank_usage({"credits": [dated]})
        quota.save_codex_cache(self.cache, legacy)
        history_before = self.history.read_bytes()
        enriched = codex_bank_usage(
            {"availableCount": 2, "credits": [dated, credit_detail("no-date", None)]}
        )
        quota.save_codex_cache(self.cache, enriched)

        self.assertEqual(enriched.reset_credits, legacy.reset_credits)
        self.assertEqual(self.history.read_bytes(), history_before)
        self.assertEqual(
            quota.format_quota(enriched, None, now=NOW),
            quota.format_quota(legacy, None, now=NOW),
        )

    def test_empty_only_bank_does_not_create_history(self) -> None:
        self.save()
        self.save(quota.CodexResetCredit(NOW), now=NOW + 1)
        self.assertFalse(self.history.exists())
        self.assertEqual(quota.load_codex_reset_history(self.history), [])

    def test_grant_expiry_and_early_removal(self) -> None:
        first = quota.CodexResetCredit(NOW + 10)
        second = quota.CodexResetCredit(NOW + 100)
        self.save(first)
        self.save(first, second, now=NOW + 1)
        self.save(first, second, now=first.expires_at)
        self.save(now=NOW + 20)
        self.save(now=second.expires_at)
        entries = quota.load_codex_reset_history(self.history)
        self.assertEqual(len(entries), 4)
        self.assertEqual(entries[1]["added_expiries"], [second.expires_at])
        self.assertEqual(entries[2]["expired_expiries"], [first.expires_at])
        self.assertEqual(entries[2]["consumed_or_removed_expiries"], [])
        self.assertEqual(entries[2]["next_expires_at"], second.expires_at)
        self.assertEqual(entries[3]["expired_expiries"], [])
        self.assertEqual(
            entries[3]["consumed_or_removed_expiries"], [second.expires_at]
        )
        self.assertEqual(entries[3]["available_count"], 0)
        self.assertIsNone(entries[3]["next_expires_at"])
        self.assertEqual(entries[3]["credits"], [])

    def test_metadata_change_with_same_expiry_is_logged(self) -> None:
        self.save(quota.CodexResetCredit(NOW + 100))
        corrected = quota.CodexResetCredit(NOW + 100, title="Corrected title")
        self.save(corrected, now=NOW + 1)
        self.save(corrected, now=NOW + 2)
        entries = quota.load_codex_reset_history(self.history)
        self.assertEqual(len(entries), 2)
        self.assertEqual(entries[-1]["credits"][0]["title"], corrected.title)
        self.assertEqual(entries[-1]["added_expiries"], [])
        self.assertEqual(entries[-1]["expired_expiries"], [])
        self.assertEqual(entries[-1]["consumed_or_removed_expiries"], [])

    def test_reader_and_writer_recover_from_malformed_trailing_lines(self) -> None:
        credit = quota.CodexResetCredit(NOW + 100)
        self.save(credit)
        initial = quota.load_codex_reset_history(self.history)
        with self.history.open("ab") as handle:
            handle.write(
                b'\n[]\nnull\n{"bad":NaN}\n{"credits":"invalid"}\n\xff\n{"trunc'
            )
        damaged = self.history.read_bytes()
        objects = initial + [{"credits": "invalid"}]
        self.assertEqual(quota.load_codex_reset_history(self.history), objects)
        self.save(credit, now=NOW + 1)
        self.assertEqual(self.history.read_bytes(), damaged)
        self.save(now=NOW + 2)
        self.assertTrue(self.history.read_bytes().startswith(damaged + b"\n"))
        entries = quota.load_codex_reset_history(self.history)
        self.assertEqual(len(entries), 3)
        self.assertEqual(entries[:-1], objects)
        self.assertEqual(
            entries[-1]["consumed_or_removed_expiries"], [credit.expires_at]
        )
        self.assertEqual(
            quota.load_codex_reset_history(self.history, limit=2), entries[-2:]
        )
        self.assertEqual(quota.load_codex_reset_history(self.history, limit=0), [])

    def test_unusable_history_does_not_block_cache_write(self) -> None:
        self.history.mkdir()
        credit = quota.CodexResetCredit(NOW + 100)
        self.save(credit)
        self.assertEqual(quota.load_codex_reset_history(self.history), [])
        self.assertEqual(quota.load_codex_cache(self.cache).reset_credits, (credit,))


class ClaudeQueryTests(unittest.TestCase):
    @mock.patch("herdr_model_lanes.subprocess.run")
    def test_invokes_bounded_helper_and_parses_only_json_output(
        self, run: mock.Mock
    ) -> None:
        run.return_value = mock.Mock(
            returncode=0,
            stdout=json.dumps(
                {
                    "five_hour": None,
                    "seven_day": {
                        "utilization": 9,
                        "resets_at": "2023-11-20T22:13:20Z",
                    },
                    "seven_day_sonnet": None,
                }
            ),
            stderr="",
        )

        usage = quota.query_claude(
            now=NOW, claude_command=["/trusted/claude-max-usage"]
        )

        self.assertEqual(usage.weekly.remaining_percent, 91)
        self.assertEqual(run.call_args.args[0], ["/trusted/claude-max-usage"])
        self.assertFalse(run.call_args.kwargs.get("shell", False))

    @mock.patch("herdr_model_lanes.subprocess.run")
    def test_default_command_uses_bundled_helper_with_current_python(
        self, run: mock.Mock
    ) -> None:
        run.return_value = mock.Mock(
            returncode=0,
            stdout=json.dumps(
                {
                    "five_hour": None,
                    "seven_day": {
                        "utilization": 9,
                        "resets_at": "2023-11-20T22:13:20Z",
                    },
                    "seven_day_sonnet": None,
                }
            ),
            stderr="",
        )

        quota.query_claude(now=NOW)

        command = run.call_args.args[0]
        self.assertEqual(command[0], sys.executable)
        self.assertEqual(Path(command[1]).name, "claude_max_usage.py")
        self.assertEqual(Path(command[1]).parent, Path(quota.__file__).parent)
        self.assertFalse(run.call_args.kwargs.get("shell", False))


class SidebarTests(unittest.TestCase):
    def test_representative_two_rows(self) -> None:
        codex = quota.CodexUsage(window(25, 75, 2 * 86_400), NOW, "pro")
        claude = quota.ClaudeUsage(
            weekly=window(9, 91, 5 * 3_600),
            session=window(50, 50, 3_600),
            sonnet=None,
            fetched_at=NOW,
        )
        grok = quota.GrokUsage(window(80, 20, 86_400), NOW)
        glm = quota.GlmUsage(window(60, 40, 4 * 3_600), NOW)
        kimi = quota.KimiUsage(window(30, 70, 10 * 3_600), NOW)

        core, other = quota.format_sidebar_rows(
            codex, claude, NOW, grok=grok, glm=glm, kimi=kimi
        )

        self.assertEqual(core, "Cx 75%·2d0h  Cl 91%·5h")
        self.assertEqual(other, "5h 50%·1h  Gk 20%·1d0h  +2")
        for row in (core, other):
            self.assertLessEqual(len(row), quota.SIDEBAR_MAX_WIDTH)

    def test_row_width_never_exceeds_36(self) -> None:
        codex = quota.CodexUsage(window(1, 99, 6 * 86_400), NOW, "pro")
        claude = quota.ClaudeUsage(
            weekly=window(1, 99, 6 * 86_400),
            session=window(1, 99, 4 * 3_600),
            sonnet=window(1, 99, 6 * 86_400),
            fetched_at=NOW,
        )
        providers = (
            quota.GrokUsage(window(1, 99, 6 * 86_400), NOW),
            quota.GlmUsage(window(1, 99, 4 * 3_600), NOW),
            quota.AntigravityUsage(window(1, 99, 6 * 86_400), NOW),
            quota.KimiUsage(window(1, 99, 6 * 86_400), NOW),
            quota.CursorUsage(window(1, 99, 20 * 86_400), NOW),
        )

        core, other = quota.format_sidebar_rows(
            codex,
            claude,
            NOW,
            grok=providers[0],
            glm=providers[1],
            antigravity=providers[2],
            kimi=providers[3],
            cursor=providers[4],
        )

        self.assertLessEqual(len(core), 36)
        self.assertLessEqual(len(other), 36)

    def test_overflow_fits_whole_segments_then_plus_n(self) -> None:
        claude = quota.ClaudeUsage(
            weekly=window(1, 99, 6 * 86_400),
            session=window(1, 99, 4 * 3_600),
            sonnet=window(1, 99, 6 * 86_400),
            fetched_at=NOW,
        )
        grok = quota.GrokUsage(window(1, 99, 6 * 86_400), NOW)
        glm = quota.GlmUsage(window(1, 99, 4 * 3_600), NOW)
        antigravity = quota.AntigravityUsage(window(1, 99, 6 * 86_400), NOW)
        kimi = quota.KimiUsage(window(1, 99, 6 * 86_400), NOW)
        cursor = quota.CursorUsage(window(1, 99, 20 * 86_400), NOW)

        core, other = quota.format_sidebar_rows(
            None,
            claude,
            NOW,
            grok=grok,
            glm=glm,
            antigravity=antigravity,
            kimi=kimi,
            cursor=cursor,
        )

        self.assertEqual(core, "Cl 99%·6d0h")
        # The weekly-relative constraints are not tighter, so five optional
        # segments remain; only whole segments fit and the rest is +3.
        self.assertEqual(other, "Gk 99%·6d0h  Gl 99%·4h  +3")
        self.assertLessEqual(len(other), 36)
        # Only whole segments appear: no truncated labels.
        for part in other.split("  "):
            self.assertRegex(part, r"^(5h|S|Gk|Gl|Ag|Km|Cu|\+\d+)")

    def test_omitted_providers_do_not_appear(self) -> None:
        claude = quota.ClaudeUsage(
            weekly=window(10, 90, 86_400),
            session=None,
            sonnet=None,
            fetched_at=NOW,
        )

        core, other = quota.format_sidebar_rows(None, claude, NOW)

        self.assertEqual(core, "Cl 90%·1d0h")
        self.assertEqual(other, "")

    def test_warning_and_stale_marks_survive(self) -> None:
        codex = quota.CodexUsage(window(93, 7, 3_600), NOW, "pro")
        claude = quota.ClaudeUsage(
            weekly=window(85, 15, 3_600),
            session=window(95, 5, 1_800),
            sonnet=None,
            fetched_at=NOW,
        )

        core, other = quota.format_sidebar_rows(
            codex, claude, NOW, codex_stale=True, claude_stale=True
        )

        self.assertEqual(core, "Cx 7%!!~·1h  Cl 15%!~·1h")
        self.assertEqual(other, "5h 5%!!·30m")

    def test_sonnet_appears_only_when_tighter(self) -> None:
        claude = quota.ClaudeUsage(
            weekly=window(10, 90, 86_400),
            session=None,
            sonnet=window(80, 20, 86_400),
            fetched_at=NOW,
        )
        loose = quota.ClaudeUsage(
            weekly=window(10, 90, 86_400),
            session=None,
            sonnet=window(10, 90, 86_400),
            fetched_at=NOW,
        )

        _, tight_row = quota.format_sidebar_rows(None, claude, NOW)
        _, loose_row = quota.format_sidebar_rows(None, loose, NOW)

        self.assertEqual(tight_row, "S 20%·1d0h")
        self.assertEqual(loose_row, "")

    def test_no_live_segments_yield_empty_rows(self) -> None:
        self.assertEqual(quota.format_sidebar_rows(None, None, NOW), ("", ""))

    def test_wrong_optional_types_are_omitted_not_na(self) -> None:
        core, other = quota.format_sidebar_rows(None, None, NOW, grok=object())

        self.assertEqual((core, other), ("", ""))


class PublicationTests(unittest.TestCase):
    @mock.patch("herdr_model_lanes.subprocess.run")
    def test_publishes_rows_only_on_focused_workspace(self, run: mock.Mock) -> None:
        run.side_effect = [
            mock.Mock(
                returncode=0,
                stdout=json.dumps(
                    {
                        "result": {
                            "workspaces": [
                                {"workspace_id": "w1", "focused": False},
                                {"workspace_id": "w2", "focused": True},
                            ]
                        }
                    }
                ),
                stderr="",
            )
        ] + [mock.Mock(returncode=0, stdout="{}", stderr="") for _ in range(2)]

        quota.publish_to_focused_workspace("Cx 7%·1h", "5h 50%·1h", herdr_bin="herdr")

        calls = [item.args[0] for item in run.call_args_list]
        self.assertEqual(len(calls), 3)
        self.assertEqual(calls[0], ["herdr", "workspace", "list"])
        self.assertEqual(calls[1][:2], ["herdr", "workspace"])
        self.assertEqual(calls[1][3], "w1")
        self.assertEqual(
            calls[1],
            [
                "herdr",
                "workspace",
                "report-metadata",
                "w1",
                "--source",
                quota.PLUGIN_ID,
                "--ttl-ms",
                str(quota.TOKEN_TTL_MS),
                "--clear-token",
                "model_quota",
                "--clear-token",
                "model_quota_core",
                "--clear-token",
                "model_quota_other",
            ],
        )
        self.assertEqual(calls[2][3], "w2")
        self.assertEqual(
            calls[2],
            [
                "herdr",
                "workspace",
                "report-metadata",
                "w2",
                "--source",
                quota.PLUGIN_ID,
                "--ttl-ms",
                str(quota.TOKEN_TTL_MS),
                "--clear-token",
                "model_quota",
                "--token",
                "model_quota_core=Cx 7%·1h",
                "--token",
                "model_quota_other=5h 50%·1h",
            ],
        )

    @mock.patch("herdr_model_lanes.subprocess.run")
    def test_empty_rows_clear_their_tokens_on_focused_workspace(
        self, run: mock.Mock
    ) -> None:
        run.side_effect = [
            mock.Mock(
                returncode=0,
                stdout=json.dumps(
                    {
                        "result": {
                            "workspaces": [
                                {"workspace_id": "w1", "focused": True},
                            ]
                        }
                    }
                ),
                stderr="",
            ),
            mock.Mock(returncode=0, stdout="{}", stderr=""),
        ]

        quota.publish_to_focused_workspace("", "")

        calls = [item.args[0] for item in run.call_args_list]
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0], ["herdr", "workspace", "list"])
        self.assertEqual(calls[1][3], "w1")
        self.assertEqual(
            calls[1][8:],
            [
                "--clear-token",
                "model_quota",
                "--clear-token",
                "model_quota_core",
                "--clear-token",
                "model_quota_other",
            ],
        )

    @mock.patch("herdr_model_lanes.subprocess.run")
    def test_clear_all_clears_every_token_on_every_workspace(
        self, run: mock.Mock
    ) -> None:
        run.side_effect = [
            mock.Mock(
                returncode=0,
                stdout=json.dumps(
                    {
                        "result": {
                            "workspaces": [
                                {"workspace_id": "w1", "focused": True},
                                {"workspace_id": "w2", "focused": False},
                            ]
                        }
                    }
                ),
                stderr="",
            )
        ] + [mock.Mock(returncode=0, stdout="{}", stderr="") for _ in range(2)]

        quota.clear_all()

        calls = [item.args[0] for item in run.call_args_list]
        self.assertEqual(len(calls), 3)
        self.assertEqual(calls[0], ["herdr", "workspace", "list"])
        expected_clears = [
            "--clear-token",
            "model_quota",
            "--clear-token",
            "model_quota_core",
            "--clear-token",
            "model_quota_other",
        ]
        for call in calls[1:]:
            self.assertEqual(call[:2], ["herdr", "workspace"])
            self.assertEqual(call[6:], expected_clears)
        self.assertEqual([call[3] for call in calls[1:]], ["w1", "w2"])


class RefreshTests(unittest.TestCase):
    @mock.patch("herdr_model_lanes.publish_to_focused_workspace")
    @mock.patch("herdr_model_lanes.query_claude")
    @mock.patch("herdr_model_lanes.query_codex")
    def test_refreshes_sources_on_independent_intervals(
        self,
        query_codex: mock.Mock,
        query_claude: mock.Mock,
        publish: mock.Mock,
    ) -> None:
        cached_codex = quota.CodexUsage(window(93, 7, 10_000), NOW - 100, "pro")
        cached_claude = quota.ClaudeUsage(
            weekly=window(10, 90, 20_000),
            session=None,
            sonnet=None,
            fetched_at=NOW - 2_000,
        )
        refreshed_claude = quota.ClaudeUsage(
            weekly=window(9, 91, 20_000),
            session=None,
            sonnet=None,
            fetched_at=NOW,
        )
        query_claude.return_value = refreshed_claude

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            quota.save_codex_cache(root / quota.CODEX_CACHE_FILENAME, cached_codex)
            quota.save_claude_cache(root / quota.CLAUDE_CACHE_FILENAME, cached_claude)
            outcome = quota.refresh(state_dir=root, now=NOW)

        query_codex.assert_not_called()
        query_claude.assert_called_once()
        self.assertEqual(outcome.codex, cached_codex)
        self.assertEqual(outcome.claude, refreshed_claude)
        publish.assert_called_once_with(
            "Cx 7%!!·2h  Cl 91%·5h",
            "",
            herdr_bin="herdr",
        )

    @mock.patch("herdr_model_lanes.publish_to_focused_workspace")
    @mock.patch("herdr_model_lanes.query_claude")
    @mock.patch("herdr_model_lanes.query_codex")
    def test_failed_refresh_keeps_each_last_value_stale(
        self,
        query_codex: mock.Mock,
        query_claude: mock.Mock,
        publish: mock.Mock,
    ) -> None:
        codex = quota.CodexUsage(window(93, 7, 10_000), NOW - 1_000, "pro")
        claude = quota.ClaudeUsage(
            weekly=window(9, 91, 20_000),
            session=None,
            sonnet=None,
            fetched_at=NOW - 2_000,
        )
        query_codex.side_effect = quota.QuotaError("Codex offline")
        query_claude.side_effect = quota.QuotaError("Claude offline")

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            quota.save_codex_cache(root / quota.CODEX_CACHE_FILENAME, codex)
            quota.save_claude_cache(root / quota.CLAUDE_CACHE_FILENAME, claude)
            outcome = quota.refresh(force=True, state_dir=root, now=NOW)

        self.assertTrue(outcome.codex_stale)
        self.assertTrue(outcome.claude_stale)
        self.assertEqual(len(outcome.errors), 2)
        publish.assert_called_once_with(
            "Cx 7%!!~·2h  Cl 91%~·5h",
            "",
            herdr_bin="herdr",
        )


class _WeeklyRefreshSequences:
    """Apply the same disk, source and timing expectations to all three readers."""

    provider: str

    def _save_balance(self, usage) -> None:
        getattr(quota, f"save_{self.provider}_cache")(self.cache, usage)

    def _load_balance(self):
        return getattr(quota, f"load_{self.provider}_cache")(self.cache)

    def _refresh_balance(self, now: int, *, force: bool = False):
        return getattr(self, f"refresh_{self.provider}")(now, force=force)

    def _assert_reset_only_cache(self) -> None:
        self.assertIsNone(self._load_balance())
        self.assertEqual(
            json.loads(self.cache.read_text(encoding="utf-8")),
            {"expired_weekly_resets_at": NOW},
        )

    def test_failed_refresh_after_age_expiry_keeps_only_reset_and_retries_at_it(
        self,
    ) -> None:
        before_reset = NOW - 1
        self._save_balance(
            replace(self.previous, fetched_at=before_reset - quota.CACHE_TTL_SECS - 1)
        )
        self.source.side_effect = [quota.QuotaError("offline"), self.fresh]

        self.assertEqual(self._refresh_balance(before_reset), (None, False, "offline"))
        self._assert_reset_only_cache()
        self.assertEqual(self._refresh_balance(before_reset), (None, False, None))
        self.assertEqual(self._refresh_balance(NOW), (self.fresh, False, None))
        self.assertEqual(self._load_balance(), self.fresh)
        self.assertEqual(
            [call.kwargs["now"] for call in self.source.call_args_list],
            [before_reset, NOW],
        )

    def test_exact_ttl_fallback_expires_during_backoff_even_for_delayed_caller(
        self,
    ) -> None:
        at_ttl = NOW - 2
        old = replace(self.previous, fetched_at=at_ttl - quota.CACHE_TTL_SECS)
        self._save_balance(old)
        self.source.side_effect = [quota.QuotaError("offline"), self.fresh]

        self.assertEqual(self._refresh_balance(at_ttl), (old, True, "offline"))
        self.assertEqual(self._load_balance(), old)
        self.assertEqual(self._refresh_balance(at_ttl + 1), (None, False, None))
        self._assert_reset_only_cache()
        self.assertEqual(self._refresh_balance(at_ttl), (None, False, None))
        self.source.assert_called_once()
        self.assertEqual(self._refresh_balance(NOW), (self.fresh, False, None))
        self.assertEqual(self.source.call_count, 2)

    def test_delayed_caller_cannot_revive_ended_week_or_move_attempt_back(self) -> None:
        self._save_balance(self.previous)
        self.source.side_effect = [quota.QuotaError("offline"), self.previous]

        self.assertEqual(self._refresh_balance(NOW), (None, False, "offline"))
        self.assertEqual(self._refresh_balance(NOW - 1), (None, False, None))
        self.assertEqual(
            self._refresh_balance(NOW - 1, force=True),
            (None, False, f"{self.provider.title()} weekly window has already ended"),
        )
        interval = getattr(quota, f"{self.provider.upper()}_REFRESH_INTERVAL_SECS")
        self.assertEqual(self._refresh_balance(NOW + interval - 1), (None, False, None))
        self.assertEqual(self._load_balance(), self.previous)
        self.assertEqual(
            [call.kwargs["now"] for call in self.source.call_args_list], [NOW, NOW]
        )
        attempt = quota._attempt_path(self.cache)
        self.assertEqual(
            json.loads(attempt.read_text(encoding="utf-8")),
            {"attempted_at": NOW, "failed": True},
        )

    def test_malformed_cache_cannot_supply_a_reset_that_bypasses_backoff(self) -> None:
        self._save_balance(self.previous)
        raw = json.loads(self.cache.read_text(encoding="utf-8"))
        weekly = raw["weekly"]
        quota._save_attempt(quota._attempt_path(self.cache), NOW - 1, unconfirmed=True)
        for malformed in (
            {"expired_weekly_resets_at": str(NOW)},
            {"expired_weekly_resets_at": float(NOW)},
            {"expired_weekly_resets_at": NOW, **raw},
            {**raw, "weekly": {"resets_at": NOW}},
            {**raw, "weekly": {**weekly, "resets_at": float(NOW)}},
            {**raw, "weekly": {**weekly, "used_percent": True}},
            {**raw, "fetched_at": float("inf")},
        ):
            with self.subTest(malformed=malformed):
                self.cache.write_text(json.dumps(malformed), encoding="utf-8")
                self.assertEqual(self._refresh_balance(NOW), (None, False, None))
        self.source.assert_not_called()


class CodexWeeklyRefreshTests(_WeeklyRefreshSequences, unittest.TestCase):
    provider = "codex"

    def setUp(self) -> None:
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.cache = Path(directory) / quota.CODEX_CACHE_FILENAME
        self.previous = quota.CodexUsage(window(98, 2, 0), NOW - 20, "pro")
        self.fresh = quota.CodexUsage(window(5, 95, 604_800), NOW, "pro")
        self.source = self.enterContext(mock.patch.object(quota, "query_codex"))
        self.source.return_value = self.fresh

    def refresh_codex(
        self, now: int, *, force: bool = False
    ) -> tuple[quota.CodexUsage | None, bool, str | None]:
        return quota._refresh_codex(force, self.cache, now, "fixture-no-executable")

    def test_recent_balance_is_cached_just_before_reset(self) -> None:
        quota.save_codex_cache(self.cache, self.previous)

        self.assertEqual(self.refresh_codex(NOW - 1), (self.previous, False, None))
        self.source.assert_not_called()

    def test_recent_balance_refreshes_exactly_at_reset(self) -> None:
        quota.save_codex_cache(self.cache, self.previous)

        self.assertEqual(self.refresh_codex(NOW), (self.fresh, False, None))
        self.source.assert_called_once_with(now=NOW, codex_bin="fixture-no-executable")
        self.assertEqual(quota.load_codex_cache(self.cache), self.fresh)

    def test_recent_balance_refreshes_just_after_reset(self) -> None:
        quota.save_codex_cache(self.cache, self.previous)
        fresh = replace(self.fresh, fetched_at=NOW + 1)
        self.source.return_value = fresh

        self.assertEqual(self.refresh_codex(NOW + 1), (fresh, False, None))
        self.source.assert_called_once()

    def test_reset_bypasses_pre_reset_failure_but_backs_off_after_new_failure(
        self,
    ) -> None:
        quota.save_codex_cache(self.cache, self.previous)
        self.source.side_effect = quota.QuotaError("Codex offline")

        before_reset = self.refresh_codex(NOW - 1, force=True)
        at_reset = self.refresh_codex(NOW)
        after_reset = self.refresh_codex(NOW + 1)
        self.assertEqual(before_reset, (self.previous, True, "Codex offline"))
        self.assertEqual(at_reset, (None, False, "Codex offline"))
        self.assertEqual(after_reset, (None, False, None))
        self.assertEqual(
            [call.kwargs["now"] for call in self.source.call_args_list],
            [NOW - 1, NOW],
        )
        self.assertEqual(quota.load_codex_cache(self.cache), self.previous)

        retry_at = NOW + quota.CODEX_REFRESH_INTERVAL_SECS
        fresh = replace(self.fresh, fetched_at=retry_at)
        self.source.side_effect = None
        self.source.return_value = fresh
        self.assertEqual(self.refresh_codex(retry_at), (fresh, False, None))
        self.assertEqual(self.source.call_count, 3)

    def test_force_bypasses_backoff_after_reset(self) -> None:
        quota.save_codex_cache(self.cache, self.previous)
        quota._save_attempt(quota._attempt_path(self.cache), NOW)
        fresh = replace(self.fresh, fetched_at=NOW + 1)
        self.source.return_value = fresh

        self.assertEqual(self.refresh_codex(NOW + 1, force=True), (fresh, False, None))
        self.source.assert_called_once()

    def test_source_reading_at_or_past_its_reset_is_not_returned_or_cached(
        self,
    ) -> None:
        for reset_delta in (0, -1):
            with self.subTest(reset_delta=reset_delta):
                self.source.return_value = quota.CodexUsage(
                    window(95, 5, reset_delta), NOW, "pro"
                )

                usage, stale, error = self.refresh_codex(NOW, force=True)
                self.assertIsNone(usage)
                self.assertFalse(stale)
                self.assertIsNotNone(error)
                self.assertFalse(self.cache.exists())

    def test_source_reading_without_known_reset_is_not_treated_as_ended(self) -> None:
        unknown_reset = quota.CodexUsage(window(5, 95, None), NOW, "pro")
        self.source.return_value = unknown_reset

        self.assertEqual(self.refresh_codex(NOW), (unknown_reset, False, None))
        # The existing loader cannot reuse a disk cache without a known reset.
        self.assertEqual(self.refresh_codex(NOW + 1), (None, False, None))
        self.source.assert_called_once()


class ClaudeWeeklyRefreshTests(_WeeklyRefreshSequences, unittest.TestCase):
    provider = "claude"

    def setUp(self) -> None:
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.cache = Path(directory) / quota.CLAUDE_CACHE_FILENAME
        self.previous = quota.ClaudeUsage(window(94, 6, 0), None, None, NOW - 20)
        self.fresh = quota.ClaudeUsage(window(16, 84, 604_800), None, None, NOW)
        self.source = self.enterContext(mock.patch.object(quota, "query_claude"))
        self.source.return_value = self.fresh

    def refresh_claude(
        self, now: int, *, force: bool = False
    ) -> tuple[quota.ClaudeUsage | None, bool, str | None]:
        return quota._refresh_claude(force, self.cache, now, ["fixture-no-executable"])

    def test_recent_balance_is_cached_just_before_reset(self) -> None:
        quota.save_claude_cache(self.cache, self.previous)

        self.assertEqual(self.refresh_claude(NOW - 1), (self.previous, False, None))
        self.source.assert_not_called()

    def test_recent_balance_refreshes_exactly_at_reset(self) -> None:
        quota.save_claude_cache(self.cache, self.previous)

        self.assertEqual(self.refresh_claude(NOW), (self.fresh, False, None))
        self.source.assert_called_once_with(
            now=NOW, claude_command=["fixture-no-executable"]
        )
        self.assertEqual(quota.load_claude_cache(self.cache), self.fresh)

    def test_recent_balance_refreshes_just_after_reset(self) -> None:
        quota.save_claude_cache(self.cache, self.previous)
        fresh = replace(self.fresh, fetched_at=NOW + 1)
        self.source.return_value = fresh

        self.assertEqual(self.refresh_claude(NOW + 1), (fresh, False, None))
        self.source.assert_called_once()

    def test_reset_bypasses_pre_reset_failure_but_backs_off_after_new_failure(
        self,
    ) -> None:
        quota.save_claude_cache(self.cache, self.previous)
        self.source.side_effect = quota.QuotaError("Claude offline")

        before_reset = self.refresh_claude(NOW - 1, force=True)
        at_reset = self.refresh_claude(NOW)
        after_reset = self.refresh_claude(NOW + 1)
        self.assertEqual(before_reset, (self.previous, True, "Claude offline"))
        self.assertEqual(at_reset, (None, False, "Claude offline"))
        self.assertEqual(after_reset, (None, False, None))
        self.assertEqual(
            [call.kwargs["now"] for call in self.source.call_args_list], [NOW - 1, NOW]
        )
        self.assertEqual(quota.load_claude_cache(self.cache), self.previous)

        retry_at = NOW + quota.CLAUDE_REFRESH_INTERVAL_SECS
        fresh = replace(self.fresh, fetched_at=retry_at)
        self.source.side_effect = None
        self.source.return_value = fresh
        self.assertEqual(self.refresh_claude(retry_at), (fresh, False, None))
        self.assertEqual(self.source.call_count, 3)

    def test_force_bypasses_backoff_after_reset(self) -> None:
        quota.save_claude_cache(self.cache, self.previous)
        quota._save_attempt(quota._attempt_path(self.cache), NOW)
        fresh = replace(self.fresh, fetched_at=NOW + 1)
        self.source.return_value = fresh

        self.assertEqual(self.refresh_claude(NOW + 1, force=True), (fresh, False, None))
        self.source.assert_called_once()

    def test_new_window_source_staleness_survives_cache_reuse(self) -> None:
        quota.save_claude_cache(self.cache, self.previous)
        stale_source = replace(self.fresh, source_stale=True, fetched_at=NOW + 5)
        self.source.return_value = stale_source

        self.assertEqual(self.refresh_claude(NOW + 10), (stale_source, True, None))
        self.assertEqual(self.refresh_claude(NOW + 11), (stale_source, True, None))
        self.source.assert_called_once()

    def test_source_reading_at_or_past_its_reset_is_not_returned_or_cached(
        self,
    ) -> None:
        for reset_delta in (0, -1):
            with self.subTest(reset_delta=reset_delta):
                self.source.return_value = replace(
                    self.fresh, weekly=window(95, 5, reset_delta)
                )

                usage, stale, error = self.refresh_claude(NOW, force=True)
                self.assertIsNone(usage)
                self.assertFalse(stale)
                self.assertIsNotNone(error)
                self.assertFalse(self.cache.exists())

    def test_stale_source_without_known_reset_can_be_cached_and_reused(self) -> None:
        unknown_reset = replace(
            self.fresh, weekly=window(16, 84, None), source_stale=True
        )
        self.source.return_value = unknown_reset

        self.assertEqual(self.refresh_claude(NOW), (unknown_reset, True, None))
        self.assertEqual(self.refresh_claude(NOW + 1), (unknown_reset, True, None))
        self.source.assert_called_once()

    def test_cache_past_age_limit_is_not_a_fallback_before_weekly_reset(self) -> None:
        old = replace(self.fresh, fetched_at=NOW - quota.CACHE_TTL_SECS - 1)
        quota.save_claude_cache(self.cache, old)
        self.source.side_effect = quota.QuotaError("Claude offline")

        self.assertEqual(self.refresh_claude(NOW), (None, False, "Claude offline"))
        self.assertIsNone(quota.load_claude_cache(self.cache))
        self.assertEqual(
            json.loads(self.cache.read_text(encoding="utf-8")),
            {"expired_weekly_resets_at": old.weekly.resets_at},
        )
        self.source.assert_called_once()

    def test_expired_stale_source_without_reset_leaves_no_marker(self) -> None:
        old = replace(
            self.fresh,
            weekly=window(16, 84, None),
            source_stale=True,
            fetched_at=NOW - quota.CACHE_TTL_SECS - 1,
        )
        quota.save_claude_cache(self.cache, old)
        self.source.side_effect = quota.QuotaError("Claude offline")

        self.assertEqual(self.refresh_claude(NOW), (None, False, "Claude offline"))
        self.assertFalse(self.cache.exists())
        self.assertEqual(self.refresh_claude(NOW + 1), (None, False, None))
        self.source.assert_called_once()


class GrokWeeklyRefreshTests(_WeeklyRefreshSequences, unittest.TestCase):
    provider = "grok"

    def setUp(self) -> None:
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.cache = Path(directory) / quota.GROK_CACHE_FILENAME
        self.previous = quota.GrokUsage(window(96, 4, 0), NOW - 20)
        self.fresh = quota.GrokUsage(window(14, 86, 604_800), NOW)
        self.source = self.enterContext(mock.patch.object(quota, "query_grok"))
        self.source.return_value = self.fresh

    def refresh_grok(
        self, now: int, *, force: bool = False
    ) -> tuple[quota.GrokUsage | None, bool, str | None]:
        return quota._refresh_grok(force, self.cache, now, None)

    def test_recent_balance_is_reused_before_reset_and_replaced_at_reset(self) -> None:
        quota.save_grok_cache(self.cache, self.previous)

        self.assertEqual(self.refresh_grok(NOW - 1), (self.previous, False, None))
        self.source.assert_not_called()
        self.assertEqual(self.refresh_grok(NOW), (self.fresh, False, None))
        self.source.assert_called_once_with(now=NOW, grok_command=None)
        self.assertEqual(quota.load_grok_cache(self.cache), self.fresh)

    def test_recent_balance_is_replaced_just_after_reset(self) -> None:
        quota.save_grok_cache(self.cache, self.previous)
        fresh = replace(self.fresh, fetched_at=NOW + 1)
        self.source.return_value = fresh

        self.assertEqual(self.refresh_grok(NOW + 1), (fresh, False, None))
        self.source.assert_called_once_with(now=NOW + 1, grok_command=None)

    def test_reset_ignores_pre_reset_failure_even_if_the_old_cache_aged_out(
        self,
    ) -> None:
        # At the age limit just before reset, the cache still records the boundary.
        old = replace(self.previous, fetched_at=NOW - quota.CACHE_TTL_SECS - 1)
        quota.save_grok_cache(self.cache, old)
        self.source.side_effect = [quota.QuotaError("Grok offline"), self.fresh]

        self.assertEqual(self.refresh_grok(NOW - 1), (old, True, "Grok offline"))
        self.assertEqual(self.refresh_grok(NOW), (self.fresh, False, None))
        self.assertEqual(
            [call.kwargs["now"] for call in self.source.call_args_list], [NOW - 1, NOW]
        )

    def test_reset_retries_after_cache_expired_before_failure(self) -> None:
        # The cache is already past the TTL by the time the first query fails.
        expired = replace(self.previous, fetched_at=NOW - quota.CACHE_TTL_SECS - 2)
        quota.save_grok_cache(self.cache, expired)
        self.source.side_effect = [quota.QuotaError("Grok offline"), self.fresh]

        self.assertEqual(self.refresh_grok(NOW - 1), (None, False, "Grok offline"))
        self.assertEqual(self.refresh_grok(NOW), (self.fresh, False, None))
        self.assertEqual(
            [call.kwargs["now"] for call in self.source.call_args_list], [NOW - 1, NOW]
        )

    def test_expiry_at_reset_keeps_balance_unavailable_to_delayed_call(self) -> None:
        before_reset = NOW - 1
        old = replace(self.previous, fetched_at=before_reset - quota.CACHE_TTL_SECS)
        quota.save_grok_cache(self.cache, old)
        self.source.side_effect = quota.QuotaError("Grok offline")

        self.assertEqual(self.refresh_grok(before_reset), (old, True, "Grok offline"))
        self.assertEqual(self.refresh_grok(NOW), (None, False, "Grok offline"))
        self.assertEqual(self.refresh_grok(before_reset), (None, False, None))
        self.assertEqual(
            [call.kwargs["now"] for call in self.source.call_args_list],
            [before_reset, NOW],
        )

    def test_delayed_call_does_not_serve_unexpired_balance_after_reset(self) -> None:
        before_reset = NOW - 1
        for age_at_reset in (quota.CACHE_TTL_SECS, 3_600):
            with self.subTest(age_at_reset=age_at_reset):
                old = replace(self.previous, fetched_at=NOW - age_at_reset)
                quota.save_grok_cache(self.cache, old)
                quota._attempt_path(self.cache).unlink(missing_ok=True)
                self.source.reset_mock()
                self.source.side_effect = quota.QuotaError("Grok offline")

                self.assertEqual(
                    self.refresh_grok(before_reset), (old, True, "Grok offline")
                )
                self.assertEqual(self.refresh_grok(NOW), (None, False, "Grok offline"))
                self.assertEqual(self.refresh_grok(before_reset), (None, False, None))
                self.assertEqual(quota.load_grok_cache(self.cache), old)
                self.assertEqual(
                    self.source.call_args_list,
                    [
                        mock.call(now=before_reset, grok_command=None),
                        mock.call(now=NOW, grok_command=None),
                    ],
                )

    def test_reset_failure_drops_old_balance_and_backs_off_until_retry(self) -> None:
        quota.save_grok_cache(self.cache, self.previous)
        self.source.side_effect = quota.QuotaError("Grok offline")
        retry_at = NOW + quota.GROK_REFRESH_INTERVAL_SECS

        self.assertEqual(self.refresh_grok(NOW), (None, False, "Grok offline"))
        self.assertEqual(self.refresh_grok(NOW + 1), (None, False, None))
        self.assertEqual(self.refresh_grok(retry_at - 1), (None, False, None))
        self.source.assert_called_once_with(now=NOW, grok_command=None)
        self.assertEqual(quota.load_grok_cache(self.cache), self.previous)

        fresh = replace(self.fresh, fetched_at=retry_at)
        self.source.side_effect = None
        self.source.return_value = fresh
        self.assertEqual(self.refresh_grok(retry_at), (fresh, False, None))
        self.assertEqual(self.source.call_count, 2)

    def test_force_bypasses_backoff_after_reset(self) -> None:
        quota.save_grok_cache(self.cache, self.previous)
        quota._save_attempt(quota._attempt_path(self.cache), NOW, unconfirmed=True)
        fresh = replace(self.fresh, fetched_at=NOW + 1)
        self.source.return_value = fresh

        self.assertEqual(self.refresh_grok(NOW + 1, force=True), (fresh, False, None))
        self.source.assert_called_once_with(now=NOW + 1, grok_command=None)

    def test_delayed_force_failure_preserves_current_week_backoff(self) -> None:
        expired = replace(self.previous, fetched_at=NOW - quota.CACHE_TTL_SECS - 1)
        quota.save_grok_cache(self.cache, expired)
        self.source.side_effect = quota.QuotaError("Grok offline")
        offline = (None, False, "Grok offline")

        self.assertEqual(self.refresh_grok(NOW), offline)
        self.assertEqual(self.refresh_grok(NOW - 1, force=True), offline)
        self.assertEqual(
            self.refresh_grok(NOW + quota.GROK_REFRESH_INTERVAL_SECS - 1),
            (None, False, None),
        )
        self.assertEqual(
            self.source.call_args_list, [mock.call(now=NOW, grok_command=None)] * 2
        )

    def test_delayed_force_rejects_already_ended_source_reading(self) -> None:
        quota.save_grok_cache(self.cache, self.previous)
        self.source.side_effect = [quota.QuotaError("Grok offline"), self.previous]

        self.assertEqual(self.refresh_grok(NOW), (None, False, "Grok offline"))
        self.assertEqual(
            self.refresh_grok(NOW - 1, force=True),
            (None, False, "Grok weekly window has already ended"),
        )
        self.assertEqual(quota.load_grok_cache(self.cache), self.previous)
        self.assertEqual(self.source.call_count, 2)

    def test_delayed_force_accepts_current_week_success_without_aging_it(self) -> None:
        quota.save_grok_cache(self.cache, self.previous)
        self.source.side_effect = quota.QuotaError("Grok offline")
        self.assertEqual(self.refresh_grok(NOW), (None, False, "Grok offline"))

        updated = replace(self.fresh, weekly=window(20, 80, 604_800))
        self.source.side_effect = lambda now, grok_command: replace(
            updated, fetched_at=now
        )
        self.assertEqual(self.refresh_grok(NOW - 1, force=True), (updated, False, None))
        self.assertEqual(quota.load_grok_cache(self.cache), updated)
        self.assertEqual(
            self.refresh_grok(NOW + quota.GROK_REFRESH_INTERVAL_SECS - 1),
            (updated, False, None),
        )
        self.assertEqual(self.source.call_count, 2)

    def test_source_reading_at_or_past_its_reset_is_not_returned_or_cached(
        self,
    ) -> None:
        for reset_delta in (0, -1):
            with self.subTest(reset_delta=reset_delta):
                self.source.return_value = replace(
                    self.fresh, weekly=window(95, 5, reset_delta)
                )

                self.assertEqual(
                    self.refresh_grok(NOW, force=True),
                    (None, False, "Grok weekly window has already ended"),
                )
                self.assertFalse(self.cache.exists())

    def test_source_reading_without_known_reset_is_not_treated_as_ended(self) -> None:
        unknown_reset = replace(self.fresh, weekly=window(14, 86, None))
        self.source.return_value = unknown_reset

        self.assertEqual(self.refresh_grok(NOW), (unknown_reset, False, None))
        # The existing loader does not reuse a Grok cache without a known reset.
        self.assertEqual(self.refresh_grok(NOW + 1), (None, False, None))
        self.source.assert_called_once()

    def test_expiry_during_backoff_keeps_balance_unavailable_to_delayed_call(
        self,
    ) -> None:
        first_attempt = NOW - 2
        old = replace(self.previous, fetched_at=first_attempt - quota.CACHE_TTL_SECS)
        quota.save_grok_cache(self.cache, old)
        self.source.side_effect = [quota.QuotaError("Grok offline"), self.fresh]

        # The first call can still fall back at the TTL; the next sees expiry
        # while the failed attempt is in backoff, without starting a new one.
        self.assertEqual(self.refresh_grok(first_attempt), (old, True, "Grok offline"))
        self.assertEqual(self.refresh_grok(NOW - 1), (None, False, None))
        self.assertEqual(self.refresh_grok(first_attempt), (None, False, None))
        self.source.assert_called_once_with(now=first_attempt, grok_command=None)
        self.assertIsNone(quota.load_grok_cache(self.cache))

        self.assertEqual(self.refresh_grok(NOW), (self.fresh, False, None))
        self.assertEqual(quota.load_grok_cache(self.cache), self.fresh)
        self.assertEqual(
            [call.kwargs["now"] for call in self.source.call_args_list],
            [first_attempt, NOW],
        )

    def test_malformed_cache_does_not_bypass_backoff_at_apparent_reset(self) -> None:
        quota._save_attempt(quota._attempt_path(self.cache), NOW - 1, unconfirmed=True)
        for payload in (
            '{"weekly": {"resets_at": 1700000000}}',
            '{"expired_weekly_resets_at": "1700000000"}',
            '{"expired_weekly_resets_at": 1700000000, "weekly": {}}',
            (
                '{"weekly": {"used_percent": 96, "remaining_percent": 4, '
                '"resets_at": 1700000000}, "fetched_at": 1e309}'
            ),
        ):
            with self.subTest(payload=payload):
                self.cache.write_text(payload, encoding="utf-8")

                self.assertEqual(self.refresh_grok(NOW), (None, False, None))
        self.source.assert_not_called()

    def test_expiry_during_backoff_tolerates_failure_to_save_reset(self) -> None:
        old = replace(self.previous, fetched_at=NOW - quota.CACHE_TTL_SECS - 2)
        quota.save_grok_cache(self.cache, old)
        quota._save_attempt(quota._attempt_path(self.cache), NOW - 2, unconfirmed=True)

        with mock.patch.object(
            quota, "_save_json", side_effect=OSError("write failed")
        ):
            self.assertEqual(self.refresh_grok(NOW - 1), (None, False, None))

        self.assertFalse(self.cache.exists())
        self.source.assert_not_called()

    def test_unended_balance_is_reused_until_thirty_minutes_have_elapsed(self) -> None:
        quota.save_grok_cache(self.cache, self.fresh)
        refresh_at = NOW + 1_800
        updated = quota.GrokUsage(window(30, 70, 604_800), refresh_at)
        self.source.return_value = updated

        self.assertEqual(self.refresh_grok(refresh_at - 1), (self.fresh, False, None))
        self.source.assert_not_called()
        self.assertEqual(self.refresh_grok(refresh_at), (updated, False, None))
        self.source.assert_called_once_with(now=refresh_at, grok_command=None)


def _lock_writer(state_dir: str, remaining: int) -> None:
    path = Path(state_dir) / quota.CODEX_CACHE_FILENAME
    usage = quota.CodexUsage(window(100 - remaining, remaining, 10_000), NOW, "pro")
    for _ in range(25):
        with quota._cache_lock(path):
            quota.save_codex_cache(path, usage)
            loaded = quota.load_codex_cache(path)
            if loaded is None:
                raise RuntimeError("corrupt cache")


class BackoffTests(unittest.TestCase):
    @mock.patch("herdr_model_lanes.query_claude")
    def test_stale_attempt_does_not_block_forced_refresh(
        self, query_claude: mock.Mock
    ) -> None:
        refreshed = quota.ClaudeUsage(
            weekly=window(9, 91, 20_000),
            session=None,
            sonnet=None,
            fetched_at=NOW,
        )
        query_claude.return_value = refreshed
        with tempfile.TemporaryDirectory() as directory:
            cache_path = Path(directory) / quota.CLAUDE_CACHE_FILENAME
            quota._save_attempt(quota._attempt_path(cache_path), NOW)
            usage, stale, error = quota._refresh_claude(
                True, cache_path, NOW, ["/trusted/claude-max-usage"]
            )

        query_claude.assert_called_once()
        self.assertEqual(usage, refreshed)
        self.assertFalse(stale)
        self.assertIsNone(error)

    @mock.patch("herdr_model_lanes.query_claude")
    def test_failed_claude_attempt_is_backed_off_without_a_cache(
        self, query_claude: mock.Mock
    ) -> None:
        query_claude.side_effect = quota.QuotaError("rate limited")
        with tempfile.TemporaryDirectory() as directory:
            cache_path = Path(directory) / quota.CLAUDE_CACHE_FILENAME
            first = quota._refresh_claude(
                False, cache_path, NOW, ["/trusted/claude-max-usage"]
            )
            second = quota._refresh_claude(
                False, cache_path, NOW + 10, ["/trusted/claude-max-usage"]
            )

        self.assertIsNone(first[0])
        self.assertIsNone(second[0])
        query_claude.assert_called_once()


class RefreshAttemptResultTests(unittest.TestCase):
    def test_same_second_interrupted_retry_preserves_stale_fallback(self) -> None:
        reading = quota.CodexUsage(window(40, 60, 604_800), NOW, "pro")
        replacement = replace(reading, weekly=window(50, 50, 604_800))
        with (
            tempfile.TemporaryDirectory() as directory,
            mock.patch.object(
                quota,
                "query_codex",
                side_effect=[
                    reading,
                    quota.QuotaError("offline"),
                    KeyboardInterrupt(),
                    replacement,
                ],
            ) as source,
        ):
            cache = Path(directory) / quota.CODEX_CACHE_FILENAME
            quota._refresh_codex(True, cache, NOW, "unused")
            self.assertEqual(
                quota._refresh_codex(True, cache, NOW, "unused"),
                (reading, True, "offline"),
            )
            with self.assertRaises(KeyboardInterrupt):
                quota._refresh_codex(True, cache, NOW, "unused")

            waited = quota._refresh_codex(False, cache, NOW + 1, "unused")
            self.assertEqual(source.call_count, 3)
            self.assertEqual(waited, (reading, True, None))
            self.assertEqual(
                quota._refresh_codex(True, cache, NOW, "unused"),
                (replacement, False, None),
            )
            self.assertEqual(
                quota._refresh_codex(False, cache, NOW + 1, "unused"),
                (replacement, False, None),
            )
            self.assertEqual(source.call_count, 4)

    def test_interrupted_cache_write_does_not_confirm_refresh(self) -> None:
        reading = quota.CodexUsage(window(40, 60, 604_800), NOW, "pro")
        replacement = replace(reading, weekly=window(50, 50, 604_800))
        with (
            tempfile.TemporaryDirectory() as directory,
            mock.patch.object(quota, "query_codex", return_value=replacement) as source,
        ):
            cache = Path(directory) / quota.CODEX_CACHE_FILENAME
            quota.save_codex_cache(cache, reading)
            with (
                mock.patch.object(
                    quota, "save_codex_cache", side_effect=KeyboardInterrupt
                ),
                self.assertRaises(KeyboardInterrupt),
            ):
                quota._refresh_codex(True, cache, NOW, "unused")

            waited = quota._refresh_codex(False, cache, NOW + 1, "unused")
            source.assert_called_once()
            self.assertEqual(waited, (reading, True, None))

    def test_same_second_failure_stays_stale_until_forced_recovery(self) -> None:
        weekly = window(40, 60, 604_800)
        readings = {
            "codex": quota.CodexUsage(weekly, NOW, "pro"),
            "claude": quota.ClaudeUsage(weekly, None, None, NOW),
            "grok": quota.GrokUsage(weekly, NOW),
            "glm": quota.GlmUsage(
                quota.QuotaWindow(40, 60, NOW + 10_000, quota.GLM_WINDOW_SECONDS), NOW
            ),
            "antigravity": quota.AntigravityUsage(weekly, NOW),
            "kimi": quota.KimiUsage(weekly, NOW),
            "cursor": quota.CursorUsage(weekly, NOW),
        }
        for provider, reading in readings.items():
            with (
                self.subTest(provider=provider),
                tempfile.TemporaryDirectory() as directory,
                mock.patch.object(
                    quota,
                    f"query_{provider}",
                    side_effect=[reading, quota.QuotaError("fixture offline"), reading],
                ) as source,
            ):
                cache = Path(directory) / f"{provider}.json"
                refresh = getattr(quota, f"_refresh_{provider}")
                interval = getattr(quota, f"{provider.upper()}_REFRESH_INTERVAL_SECS")
                self.assertEqual(
                    refresh(True, cache, NOW, None), (reading, False, None)
                )
                self.assertEqual(
                    refresh(False, cache, NOW, None), (reading, False, None)
                )
                self.assertEqual(
                    refresh(True, cache, NOW, None), (reading, True, "fixture offline")
                )
                at_start = refresh(False, cache, NOW, None)
                at_end = refresh(False, cache, NOW + interval - 1, None)
                self.assertEqual(source.call_count, 2)
                self.assertEqual(at_start, (reading, True, None))
                self.assertEqual(at_end, (reading, True, None))
                self.assertEqual(
                    refresh(True, cache, NOW, None), (reading, False, None)
                )
                self.assertEqual(
                    refresh(False, cache, NOW + 1, None), (reading, False, None)
                )
                self.assertEqual(source.call_count, 3)

    def test_success_on_another_provider_does_not_clear_failure(self) -> None:
        weekly = window(40, 60, 604_800)
        codex_reading = quota.CodexUsage(weekly, NOW, "pro")
        grok_reading = quota.GrokUsage(weekly, NOW)
        with (
            tempfile.TemporaryDirectory() as directory,
            mock.patch.object(
                quota,
                "query_codex",
                side_effect=[codex_reading, quota.QuotaError("offline")],
            ) as codex_source,
            mock.patch.object(
                quota, "query_grok", return_value=grok_reading
            ) as grok_source,
        ):
            codex_cache = Path(directory) / quota.CODEX_CACHE_FILENAME
            grok_cache = Path(directory) / quota.GROK_CACHE_FILENAME
            quota._refresh_codex(True, codex_cache, NOW, "unused")
            quota._refresh_codex(True, codex_cache, NOW, "unused")
            quota._refresh_grok(True, grok_cache, NOW, None)

            self.assertEqual(
                quota._refresh_grok(False, grok_cache, NOW + 1, None),
                (grok_reading, False, None),
            )
            self.assertEqual(
                quota._refresh_codex(False, codex_cache, NOW + 1, "unused"),
                (codex_reading, True, None),
            )
            grok_source.assert_called_once()
            self.assertEqual(codex_source.call_count, 2)

    def test_timestamp_only_attempt_uses_strict_order_for_staleness(self) -> None:
        reading = quota.CodexUsage(window(40, 60, 604_800), NOW, "pro")
        with (
            tempfile.TemporaryDirectory() as directory,
            mock.patch.object(quota, "query_codex") as source,
        ):
            cache = Path(directory) / quota.CODEX_CACHE_FILENAME
            quota.save_codex_cache(cache, reading)
            attempt = quota._attempt_path(cache)
            for attempted_at, stale in (
                (NOW - 1, False),
                (NOW, False),
                (NOW + 1, True),
            ):
                with self.subTest(attempted_at=attempted_at):
                    attempt.write_text(
                        json.dumps({"attempted_at": attempted_at}), encoding="utf-8"
                    )
                    self.assertEqual(
                        quota._load_attempt(attempt).attempted_at, attempted_at
                    )
                    self.assertEqual(
                        quota._refresh_codex(False, cache, NOW + 2, "unused"),
                        (reading, stale, None),
                    )
            source.assert_not_called()

    def test_selector_stamped_attempt_does_not_throttle_refresh(self) -> None:
        reading = quota.AntigravityUsage(window(40, 60, 604_800), NOW)
        with (
            tempfile.TemporaryDirectory() as directory,
            mock.patch.object(
                quota, "query_antigravity", return_value=reading
            ) as source,
        ):
            cache = Path(directory) / quota.ANTIGRAVITY_CACHE_FILENAME
            attempt = quota._attempt_path(cache)
            attempt.write_text(
                json.dumps({"attempted_at": NOW, "source": "cli-public-pro"}),
                encoding="utf-8",
            )
            self.assertIsNone(quota._load_attempt(attempt).attempted_at)
            self.assertEqual(
                quota._refresh_antigravity(False, cache, NOW, None),
                (reading, False, None),
            )
            source.assert_called_once()


class LockTests(unittest.TestCase):
    def test_concurrent_writers_do_not_corrupt_cache(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            procs = [
                multiprocessing.Process(
                    target=_lock_writer, args=(directory, remaining)
                )
                for remaining in (10, 90)
            ]
            for proc in procs:
                proc.start()
            for proc in procs:
                proc.join(timeout=15)
            self.assertTrue(all(proc.exitcode == 0 for proc in procs))
            loaded = quota.load_codex_cache(
                Path(directory) / quota.CODEX_CACHE_FILENAME
            )
            self.assertIsNotNone(loaded)
            self.assertIn(loaded.weekly.remaining_percent, (10, 90))


class PublishResilienceTests(unittest.TestCase):
    @mock.patch("herdr_model_lanes.query_claude")
    def test_missing_herdr_does_not_abort_refresh(
        self, query_claude: mock.Mock
    ) -> None:
        query_claude.side_effect = quota.QuotaError("no claude")
        cached = quota.CodexUsage(window(20, 80, 10_000), NOW, "pro")
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            quota.save_codex_cache(root / quota.CODEX_CACHE_FILENAME, cached)
            outcome = quota.refresh(
                state_dir=root,
                now=NOW,
                herdr_bin="/no-such-herdr-binary",
            )

        self.assertEqual(outcome.codex, cached)

    @mock.patch("herdr_model_lanes.publish_to_focused_workspace")
    @mock.patch("herdr_model_lanes.query_grok")
    @mock.patch("herdr_model_lanes.query_claude")
    @mock.patch("herdr_model_lanes.query_codex")
    def test_refresh_queries_included_providers_concurrently_and_preserves_error_order(
        self,
        query_codex: mock.Mock,
        query_claude: mock.Mock,
        query_grok: mock.Mock,
        publish: mock.Mock,
    ) -> None:
        barrier = threading.Barrier(3, timeout=2.0)
        grok_failed = threading.Event()
        cached_codex = quota.CodexUsage(window(93, 7, 10_000), NOW - 1_000, "pro")
        cached_grok = quota.GrokUsage(window(60, 40, 15_000), NOW - 2_000)
        refreshed_claude = quota.ClaudeUsage(
            weekly=window(9, 91, 20_000),
            session=None,
            sonnet=None,
            fetched_at=NOW,
        )

        def fail_codex(*, now, codex_bin):
            barrier.wait()
            self.assertTrue(grok_failed.wait(timeout=2.0))
            raise quota.QuotaError("Codex offline")

        def succeed_claude(*, now, claude_command):
            barrier.wait()
            return refreshed_claude

        def fail_grok(*, now, grok_command):
            barrier.wait()
            grok_failed.set()
            raise quota.QuotaError("Grok offline")

        query_codex.side_effect = fail_codex
        query_claude.side_effect = succeed_claude
        query_grok.side_effect = fail_grok

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            quota.save_codex_cache(root / quota.CODEX_CACHE_FILENAME, cached_codex)
            quota.save_grok_cache(root / quota.GROK_CACHE_FILENAME, cached_grok)
            outcome = quota.refresh(
                force=True,
                state_dir=root,
                now=NOW,
                include_grok=True,
                emit=False,
            )

        self.assertEqual(outcome.codex, cached_codex)
        self.assertTrue(outcome.codex_stale)
        self.assertEqual(outcome.claude, refreshed_claude)
        self.assertFalse(outcome.claude_stale)
        self.assertEqual(outcome.grok, cached_grok)
        self.assertTrue(outcome.grok_stale)
        self.assertEqual(outcome.errors, ("Codex offline", "Grok offline"))
        publish.assert_called_once()


class ManifestTests(unittest.TestCase):
    def test_manifest_uses_model_quota_identity_and_local_commands(self) -> None:
        manifest = tomllib.loads(Path("herdr-plugin.toml").read_text())

        self.assertEqual(manifest["id"], "terry.herdr-model-lanes")
        self.assertEqual(manifest["version"], "3.9.0")
        self.assertEqual(manifest["min_herdr_version"], "0.9.5")
        self.assertEqual(manifest["platforms"], ["macos", "linux"])
        self.assertNotIn("build", manifest)
        self.assertNotIn("daemon", manifest)
        self.assertNotIn("schedule", manifest)
        action_ids = [item["id"] for item in manifest["actions"]]
        self.assertCountEqual(
            action_ids,
            [
                "refresh",
                "clear",
                "route-medium",
                "route-high",
                "route-explain",
                "handoff-status",
                "handoff-check",
            ],
        )
        expected_handoff_actions = [
            {
                "id": "handoff-status",
                "title": "Show quota handoff status",
                "command": ["python3", "quota_handoff.py", "status"],
            },
            {
                "id": "handoff-check",
                "title": "Check for confirmed usage-limit handoffs",
                "command": ["python3", "quota_handoff.py", "event"],
            },
        ]
        self.assertEqual(
            [item for item in manifest["actions"] if item["id"].startswith("handoff-")],
            expected_handoff_actions,
        )
        route_high = next(
            item for item in manifest["actions"] if item["id"] == "route-high"
        )
        self.assertEqual(
            route_high["command"],
            ["python3", "herdr_model_lanes.py", "route", "high", "--launch"],
        )
        self.assertTrue(
            all("on" in event and "event" not in event for event in manifest["events"])
        )
        self.assertEqual(
            manifest["startup"],
            [
                {"command": ["python3", "herdr_model_lanes.py"]},
            ],
        )
        self.assertEqual(
            manifest["events"],
            [
                {
                    "on": "workspace.focused",
                    "command": ["python3", "herdr_model_lanes.py"],
                },
                {
                    "on": "pane.agent_status_changed",
                    "command": ["python3", "herdr_model_lanes.py"],
                },
                {
                    "on": "pane.agent_status_changed",
                    "command": ["python3", "quota_handoff.py", "event"],
                },
            ],
        )
        commands = []
        for section in ("startup", "actions", "events"):
            commands.extend(item["command"] for item in manifest.get(section, []))
        expected_handoff_commands = [
            item["command"] for item in expected_handoff_actions
        ]
        for command in commands:
            if command[0:2] == ["python3", "quota_handoff.py"]:
                self.assertIn(command, expected_handoff_commands)
            else:
                self.assertEqual(command[0:2], ["python3", "herdr_model_lanes.py"])


if __name__ == "__main__":
    unittest.main()
