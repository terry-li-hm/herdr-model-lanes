"""Synthetic native Antigravity usage and helper regressions."""

import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import ClassVar
from unittest import mock

import antigravity_cli_source as cli
import antigravity_usage as helper
import herdr_model_lanes as quota

NOW = int(datetime(2030, 1, 2, 20, tzinfo=UTC).timestamp())
WEEK_RESET = int(datetime(2030, 1, 10, tzinfo=UTC).timestamp())
SESSION_RESET = int(datetime(2030, 1, 3, tzinfo=UTC).timestamp())
POOLS = {"antigravity", "antigravity_claude"}
LEGACY = quota.AntigravityUsage(quota.QuotaWindow(99, 1, WEEK_RESET), NOW)
NATIVE_FIXTURE = Path(__file__).with_name("fixtures") / "agy-usage-native.json"


def _payload() -> dict:
    return {
        "status": "SUCCESS",
        "command": {
            "name": "usage",
            "data": {
                "groups": [
                    {
                        "name": "Gemini Models",
                        "buckets": [
                            {
                                "id": "gemini-weekly",
                                "window": "weekly",
                                "remaining_fraction": 0.71,
                                "reset_time": "2030-01-10T00:00:00Z",
                            },
                            {
                                "id": "gemini-5h",
                                "window": "5h",
                                "remaining_fraction": 0.28,
                                "reset_time": "2030-01-03T00:00:00Z",
                            },
                        ],
                    },
                    {
                        "name": "Claude and GPT models",
                        "buckets": [
                            {
                                "id": "3p-weekly",
                                "window": "weekly",
                                "remaining_fraction": 0.63,
                                "reset_time": "2030-01-10T00:00:00Z",
                            }
                        ],
                    },
                ]
            },
        },
    }


class NativeParserTests(unittest.TestCase):
    def test_tightest_before_rounding_and_weekly_on_exact_tie(self) -> None:
        payload = _payload()
        session = payload["command"]["data"]["groups"][0]["buckets"][1]
        session.update(remaining_fraction=0.709, reset_time="2030-01-02T19:00:00-05:00")
        reading = quota.parse_antigravity_usage(cli.parse_usage(payload), NOW)
        self.assertEqual(
            reading.gemini, quota.QuotaWindow(29, 71, SESSION_RESET, 18_000)
        )
        session["remaining_fraction"] = 0.71
        reading = quota.parse_antigravity_usage(cli.parse_usage(payload), NOW)
        self.assertEqual(reading.gemini, quota.QuotaWindow(29, 71, WEEK_RESET, 604_800))

    def test_either_pool_may_be_missing(self) -> None:
        for index, pool in enumerate(("gemini", "third_party")):
            with self.subTest(pool=pool):
                payload = _payload()
                groups = payload["command"]["data"]["groups"]
                groups[1 - index]["buckets"].clear()
                expected = {pool, f"{pool}_weekly"}
                if pool == "gemini":
                    expected.add("gemini_session")
                self.assertEqual(set(cli.parse_usage(payload)), expected)
                groups[:] = groups[index : index + 1]
                self.assertEqual(set(cli.parse_usage(payload)), expected)

    def test_session_only_pools_omit_weekly_windows(self) -> None:
        payload = _payload()
        gemini, third_party = payload["command"]["data"]["groups"]
        gemini["buckets"].pop(0)
        third_party["buckets"] = [
            {**gemini["buckets"][0], "id": "3p-5h", "remaining_fraction": 0.12}
        ]

        windows = cli.parse_usage(payload)

        self.assertEqual(
            set(windows),
            {"gemini", "gemini_session", "third_party", "third_party_session"},
        )
        for pool, remaining in (("gemini", 28), ("third_party", 12)):
            self.assertEqual(windows[pool], windows[f"{pool}_session"])
            self.assertEqual(
                windows[f"{pool}_session"],
                {
                    "used_percent": 100 - remaining,
                    "remaining_percent": remaining,
                    "resets_at": "2030-01-03T00:00:00Z",
                    "window_seconds": 18_000,
                },
            )

    def test_exhausted_third_party_weekly_omits_disabled_session(self) -> None:
        payload = _payload()
        buckets = payload["command"]["data"]["groups"][1]["buckets"]
        buckets[0]["remaining_fraction"] = 0
        buckets.append(
            {"id": "3p-5h", "window": "5h", "disabled": True, "remaining_fraction": 1}
        )

        windows = cli.parse_usage(payload)

        self.assertEqual(
            set(windows),
            {
                "gemini",
                "gemini_weekly",
                "gemini_session",
                "third_party",
                "third_party_weekly",
            },
        )
        self.assertEqual(windows["gemini"], windows["gemini_session"])
        self.assertEqual(windows["gemini_weekly"]["remaining_percent"], 71)
        self.assertEqual(windows["gemini_session"]["remaining_percent"], 28)
        self.assertEqual(windows["third_party"], windows["third_party_weekly"])
        self.assertEqual(windows["third_party_weekly"]["remaining_percent"], 0)

    def test_disabled_gemini_session_leaves_weekly_window(self) -> None:
        payload = _payload()
        buckets = payload["command"]["data"]["groups"][0]["buckets"]
        buckets[1] = {"id": "gemini-5h", "window": "5h", "disabled": True}

        windows = cli.parse_usage(payload)

        self.assertNotIn("gemini_session", windows)
        self.assertEqual(windows["gemini"], windows["gemini_weekly"])
        self.assertEqual(windows["gemini_weekly"]["remaining_percent"], 71)

    def test_all_disabled_buckets_omit_pool_and_require_an_enabled_pool(self) -> None:
        payload = _payload()
        gemini, third_party = payload["command"]["data"]["groups"]
        gemini["buckets"] = [
            {"id": "gemini-weekly", "window": "weekly", "disabled": True},
            {"id": "gemini-5h", "window": "5h", "disabled": True},
        ]

        windows = cli.parse_usage(payload)

        self.assertEqual(set(windows), {"third_party", "third_party_weekly"})
        self.assertEqual(windows["third_party"], windows["third_party_weekly"])
        self.assertEqual(windows["third_party_weekly"]["remaining_percent"], 63)
        third_party["buckets"] = [
            {"id": "3p-weekly", "window": "weekly", "disabled": True}
        ]
        with self.assertRaises(cli.NativeCliError):
            cli.parse_usage(payload)

    def test_non_bool_disabled_flag_fails_closed(self) -> None:
        for disabled in ("true", 1, None):
            with self.subTest(disabled=disabled):
                payload = _payload()
                session = payload["command"]["data"]["groups"][0]["buckets"][1]
                session["disabled"] = disabled
                with self.assertRaises(cli.NativeCliError):
                    cli.parse_usage(payload)

    def test_disabled_buckets_still_count_as_duplicate_windows(self) -> None:
        for first_disabled, second_disabled in (
            (False, True),
            (True, False),
            (True, True),
        ):
            with self.subTest(disabled_flags=(first_disabled, second_disabled)):
                payload = _payload()
                buckets = payload["command"]["data"]["groups"][0]["buckets"]
                session = buckets[1]
                session["disabled"] = first_disabled
                buckets.append({**session, "disabled": second_disabled})
                with self.assertRaises(cli.NativeCliError):
                    cli.parse_usage(payload)

    def test_disabled_bucket_still_requires_valid_window_and_id(self) -> None:
        for field, value in (("window", []), ("window", "yearly"), ("id", "3p-5h")):
            with self.subTest(field=field, value=value):
                payload = _payload()
                session = payload["command"]["data"]["groups"][0]["buckets"][1]
                session.update({"disabled": True, field: value})
                with self.assertRaises(cli.NativeCliError):
                    cli.parse_usage(payload)

    def test_explicitly_enabled_buckets_match_omitted_disabled_flags(self) -> None:
        payload = _payload()
        expected = cli.parse_usage(payload)
        for group in payload["command"]["data"]["groups"]:
            for bucket in group["buckets"]:
                bucket["disabled"] = False
        self.assertEqual(cli.parse_usage(payload), expected)

    def test_enabled_bucket_requires_reset_even_when_full(self) -> None:
        for flag in ({}, {"disabled": False}):
            with self.subTest(flag=flag):
                payload = _payload()
                session = payload["command"]["data"]["groups"][0]["buckets"][1]
                session.update(flag, remaining_fraction=1)
                del session["reset_time"]
                with self.assertRaises(cli.NativeCliError):
                    cli.parse_usage(payload)
                session["reset_time"] = None
                with self.assertRaises(cli.NativeCliError):
                    cli.parse_usage(payload)

    def test_missing_third_party_reset_requires_full_numeric_fraction(self) -> None:
        for fraction in (0.5, 0.999, False, True, "1"):
            with self.subTest(fraction=fraction):
                payload = _payload()
                bucket = payload["command"]["data"]["groups"][1]["buckets"][0]
                bucket["remaining_fraction"] = fraction
                del bucket["reset_time"]
                with self.assertRaises(cli.NativeCliError):
                    cli.parse_usage(payload)

    def test_full_third_party_bucket_rejects_explicit_invalid_resets(self) -> None:
        for reset in (None, False, "2030-02-30T00:00:00Z"):
            with self.subTest(reset=reset):
                payload = _payload()
                bucket = payload["command"]["data"]["groups"][1]["buckets"][0]
                bucket.update(remaining_fraction=1, reset_time=reset)
                with self.assertRaises(cli.NativeCliError):
                    cli.parse_usage(payload)

    def test_invalid_bucket_fails_the_entire_reading(self) -> None:
        for field, invalid in (
            ("remaining_fraction", True),
            ("remaining_fraction", "0.63"),
            ("remaining_fraction", -0.01),
            ("remaining_fraction", 1.01),
            ("remaining_fraction", float("nan")),
            ("remaining_fraction", float("inf")),
            ("id", "gemini-weekly"),
            ("id", "3p-5h"),
            ("window", "yearly"),
            ("reset_time", "2030-01-10T00:00:00"),
            ("reset_time", "2030-01-10T00:00:00Z invalid suffix"),
            ("reset_time", "2030-02-30T00:00:00Z"),
            ("reset_time", "2030-01-10T00:00:00+00:60"),
            ("reset_time", "1970-01-01T00:00:00Z"),
            ("reset_time", WEEK_RESET),
        ):
            with self.subTest(field=field, invalid=invalid):
                payload = _payload()
                payload["command"]["data"]["groups"][1]["buckets"][0][field] = invalid
                with self.assertRaises(cli.NativeCliError):
                    cli.parse_usage(payload)

    def test_unexpected_envelopes_fail_closed(self) -> None:
        empty = _payload()
        empty["command"]["data"]["groups"].clear()
        unknown = _payload()
        unknown["command"]["data"]["groups"][1]["name"] = "Unknown models"
        duplicate = _payload()
        groups = duplicate["command"]["data"]["groups"]
        groups.append(groups[0])
        duplicate_bucket = _payload()
        buckets = duplicate_bucket["command"]["data"]["groups"][0]["buckets"]
        buckets.append(buckets[0])
        wrong_command = _payload()
        wrong_command["command"]["name"] = "login"
        for payload in (
            [],
            {**_payload(), "status": "ERROR"},
            wrong_command,
            empty,
            unknown,
            duplicate,
            duplicate_bucket,
        ):
            with self.subTest(payload=payload), self.assertRaises(cli.NativeCliError):
                cli.parse_usage(payload)

    def test_gemini_only_omits_even_valid_third_party_windows(self) -> None:
        payload = _payload()
        windows = cli.parse_usage(payload, gemini_only=True)
        all_windows = cli.parse_usage(payload)
        self.assertEqual(
            windows,
            {
                name: all_windows[name]
                for name in ("gemini", "gemini_weekly", "gemini_session")
            },
        )

    def test_gemini_only_rejects_full_gemini_bucket_without_reset(self) -> None:
        payload = _payload()
        session = payload["command"]["data"]["groups"][0]["buckets"][1]
        session["remaining_fraction"] = 1
        del session["reset_time"]

        with self.assertRaises(cli.NativeCliError):
            cli.parse_usage(payload, gemini_only=True)


class ProNativeReaderTests(unittest.TestCase):
    GEMINI_ONLY = quota.AntigravityUsage(
        gemini=quota.QuotaWindow(72, 28, SESSION_RESET, 18_000),
        fetched_at=NOW,
        gemini_weekly=quota.QuotaWindow(29, 71, WEEK_RESET, 604_800),
        gemini_session=quota.QuotaWindow(72, 28, SESSION_RESET, 18_000),
    )

    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        home = Path(temporary.name)
        self.launcher = home / ".local" / "bin" / "agy"
        self.launcher.parent.mkdir(parents=True)
        self.calls = home / "calls"
        self.cache = home / "state" / quota.ANTIGRAVITY_CACHE_FILENAME
        self.command = [*quota.default_antigravity_command(), "--profile", "pro"]
        self.enterContext(mock.patch.dict(os.environ, HOME=str(home), PATH=str(home)))

    def _install(self, payload: dict) -> None:
        self.launcher.write_text(
            f"#!{sys.executable}\n"
            "import os, sys\n"
            f"with open({str(self.calls)!r}, 'a') as log:\n"
            "    log.write('usage\\n')\n"
            "assert sys.argv[1:] == ['--vivesca-profile=pro', 'usage', '--json']\n"
            "assert os.getcwd() == '/'\n"
            "assert sys.stdin.buffer.read() == b''\n"
            f"print({json.dumps(payload)!r})\n"
            "print('synthetic native stderr detail', file=sys.stderr)\n",
            encoding="utf-8",
        )
        self.launcher.chmod(0o700)

    def _assert_cached(self, expected: quota.AntigravityUsage) -> None:
        self.assertEqual(
            quota._refresh_antigravity(True, self.cache, NOW, self.command),
            (expected, False, None),
        )
        self.assertEqual(quota.load_antigravity_cache(self.cache), expected)

    def test_pro_executable_accepts_unused_resetless_third_party_buckets(self) -> None:
        payload = _payload()
        payload["response"] = "synthetic native stdout detail"
        third_party = payload["command"]["data"]["groups"][1]
        third_party["buckets"] = [
            {"id": f"3p-{window}", "window": window, "remaining_fraction": 1}
            for window in ("weekly", "5h")
        ]
        expected = cli.parse_usage(payload)
        for key in ("third_party", "third_party_weekly", "third_party_session"):
            self.assertIsNone(expected[key]["resets_at"])
        self._install(payload)

        result = subprocess.run(
            self.command,
            input="synthetic input that must not reach the launcher",
            capture_output=True,
            text=True,
            timeout=quota.ANTIGRAVITY_HELPER_TIMEOUT_SECS,
            check=False,
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr, "")
        self.assertEqual(json.loads(result.stdout), expected)
        self.assertEqual(self.calls.read_text(encoding="ascii"), "usage\n")

    def test_pro_cache_keeps_zero_weekly_and_omits_disabled_session(self) -> None:
        payload = _payload()
        buckets = payload["command"]["data"]["groups"][1]["buckets"]
        buckets[0]["remaining_fraction"] = 0
        buckets.append({"id": "3p-5h", "window": "5h", "disabled": True})
        self._install(payload)

        weekly = quota.QuotaWindow(100, 0, WEEK_RESET, 604_800)
        self._assert_cached(
            replace(self.GEMINI_ONLY, third_party=weekly, third_party_weekly=weekly)
        )

    def test_pro_cache_keeps_distinct_enabled_third_party_session(self) -> None:
        payload = _payload()
        buckets = payload["command"]["data"]["groups"][1]["buckets"]
        buckets.append(
            {
                "id": "3p-5h",
                "window": "5h",
                "disabled": False,
                "remaining_fraction": 0.12,
                "reset_time": "2030-01-03T00:00:00Z",
            }
        )
        self._install(payload)

        session = quota.QuotaWindow(88, 12, SESSION_RESET, 18_000)
        self._assert_cached(
            replace(
                self.GEMINI_ONLY,
                third_party=session,
                third_party_weekly=quota.QuotaWindow(37, 63, WEEK_RESET, 604_800),
                third_party_session=session,
            )
        )

    def test_pro_cache_omits_missing_or_invalid_optional_group(self) -> None:
        gemini, third_party = _payload()["command"]["data"]["groups"]
        weekly = third_party["buckets"][0]
        for label, optional_groups in (
            ("missing", []),
            ("invalid bucket list", [{**third_party, "buckets": None}]),
            (
                "malformed session beside valid weekly",
                [{**third_party, "buckets": [weekly, {"id": "3p-5h", "window": "5h"}]}],
            ),
            (
                "duplicate window even when disabled",
                [{**third_party, "buckets": [weekly, {**weekly, "disabled": True}]}],
            ),
            ("duplicate groups", [third_party, third_party]),
        ):
            with self.subTest(label=label):
                payload = _payload()
                payload["command"]["data"]["groups"] = [gemini, *optional_groups]
                self._install(payload)
                self._assert_cached(self.GEMINI_ONLY)

    def test_pro_cache_requires_valid_gemini_and_known_groups(self) -> None:
        gemini, third_party = _payload()["command"]["data"]["groups"]
        resetless_session = {"id": "gemini-5h", "window": "5h", "remaining_fraction": 1}
        for label, groups in (
            ("missing Gemini", [third_party]),
            ("empty Gemini", [{**gemini, "buckets": []}, third_party]),
            (
                "malformed Gemini beside valid third party",
                [
                    {**gemini, "buckets": [gemini["buckets"][0], resetless_session]},
                    third_party,
                ],
            ),
            ("duplicate Gemini", [gemini, third_party, gemini]),
            ("unknown group", [gemini, third_party, {"name": "Unknown models"}]),
            ("unnamed group", [gemini, third_party, {"buckets": []}]),
        ):
            with self.subTest(label=label):
                payload = _payload()
                payload["command"]["data"]["groups"] = groups
                self._install(payload)
                self.assertEqual(
                    quota._refresh_antigravity(True, self.cache, NOW, self.command),
                    (None, False, "Antigravity helper failed with rc=1"),
                )
                self.assertFalse(self.cache.exists())


class LegacyNativeReaderTests(unittest.TestCase):
    """The ordinary read uses only the fixed launcher when executable."""

    UNUSED: ClassVar[dict] = {
        "used_percent": 0,
        "remaining_percent": 100,
        "resets_at": None,
    }
    PARTLY_USED: ClassVar[dict] = {
        "used_percent": 5,
        "remaining_percent": 95,
        "resets_at": None,
    }
    NATIVE_SESSION_RESET = int(datetime(2026, 12, 4, 3, 2, 20, tzinfo=UTC).timestamp())
    NATIVE_WEEKLY_RESET = int(datetime(2026, 12, 10, 8, 6, 45, tzinfo=UTC).timestamp())

    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.home = Path(temporary.name)
        self.state = self.home / "state"
        self.state.mkdir()
        self.cache = self.state / quota.ANTIGRAVITY_CACHE_FILENAME
        self.launcher = self.home / ".local" / "bin" / "agy"
        self.launcher.parent.mkdir(parents=True)
        self.calls = self.home / "calls"
        self.enterContext(mock.patch.dict(os.environ, {"HOME": str(self.home)}))
        self.enterContext(
            mock.patch.object(
                helper,
                "_run",
                side_effect=AssertionError("unexpected server discovery command"),
            )
        )
        self.marker = (
            self.home / ".config" / "herdr-model-lanes" / "antigravity-public-pro"
        )
        self.marker.parent.mkdir(parents=True)

    def _select(self) -> None:
        self.marker.write_text(" public-pro\n", encoding="ascii")
        self.marker.chmod(0o600)

    def _install(self, output: str, *, exit_code: int = 0) -> None:
        self.launcher.write_text(
            f"#!{sys.executable}\n"
            "import os, sys\n"
            "assert sys.argv[1:] == ['usage', '--json']\n"
            "assert os.getcwd() == '/'\n"
            "assert sys.stdin.buffer.read() == b''\n"
            f"with open({str(self.calls)!r}, 'a') as log:\n"
            "    log.write('usage\\n')\n"
            f"print({output!r})\n"
            "print('synthetic stderr detail', file=sys.stderr)\n"
            f"raise SystemExit({exit_code})\n",
            encoding="utf-8",
        )
        self.launcher.chmod(0o700)

    def _assert_calls(self, count: int) -> None:
        self.assertEqual(self.calls.read_text(encoding="ascii"), "usage\n" * count)

    def test_only_an_unused_window_accepts_no_reset(self) -> None:
        week = "2030-01-10T00:00:00Z"
        # (overrides on an unused window, valid, expected resets_at)
        cases = (
            ({}, True, None),
            ({"resets_at": week}, True, WEEK_RESET),
            ({"used_percent": 1}, False, None),
            ({"used_percent": 100}, False, None),
            (self.PARTLY_USED, False, None),
            ({"resets_at": "1970-01-01T00:00:00Z"}, False, None),
        )
        for field in ("gemini", "third_party"):
            for overrides, valid, resets_at in cases:
                with self.subTest(field=field, overrides=overrides):
                    raw = {**self.UNUSED, **overrides}
                    payload = {
                        "gemini": {**self.UNUSED, "resets_at": week},
                        field: {**raw, "window_seconds": 604_800},
                    }
                    if not valid:
                        with self.assertRaisesRegex(
                            quota.QuotaError, "has no reset timestamp"
                        ):
                            quota.parse_antigravity_usage(payload, NOW)
                        continue
                    reading = quota.parse_antigravity_usage(payload, NOW)
                    self.assertEqual(
                        getattr(reading, field),
                        quota.QuotaWindow(0, 100, resets_at, 604_800),
                    )

    def test_full_unused_pool_preserves_quota_without_countdown(self) -> None:
        payload = _payload()
        buckets = payload["command"]["data"]["groups"][1]["buckets"]
        buckets[0].update(remaining_fraction=1, reset_time="1970-01-01T00:00:00Z")
        buckets.append({**buckets[0], "id": "3p-5h", "window": "5h"})
        self._install(json.dumps(payload))

        with (
            mock.patch.dict(os.environ, {"HERDR_PLUGIN_STATE_DIR": str(self.state)}),
            mock.patch("sys.stdout", new_callable=io.StringIO) as output,
        ):
            self.assertEqual(
                quota.usage_command(["--providers", *sorted(POOLS)], now=NOW), 0
            )
        self.assertEqual(
            output.getvalue().splitlines(),
            ["Antigravity Gemini (Ag) 28% · 4h", "Antigravity Claude (AgC) 100%"],
        )
        reading = quota.load_antigravity_cache(self.cache)
        self.assertEqual(
            reading.gemini, quota.QuotaWindow(72, 28, SESSION_RESET, 18_000)
        )
        full = quota.QuotaWindow(0, 100, None, 604_800)
        self.assertEqual(reading.third_party, full)
        self.assertIsNone(
            json.loads(self.cache.read_bytes())["third_party"]["resets_at"]
        )
        rows = quota.collect_usage(False, self.state, NOW + 1, providers=POOLS)
        self.assertEqual(
            [(row.window, row.error) for row in rows],
            [(reading.gemini, None), (full, None)],
        )
        self.assertEqual(quota.usage_plan_state(rows[1], NOW), "on_pace")
        self._assert_calls(1)

    def test_valid_public_pro_marker_changes_nothing(self) -> None:
        self._select()
        self._install(json.dumps(_payload()))

        with mock.patch("sys.stdout", new_callable=io.StringIO) as output:
            self.assertEqual(helper.main(), 0)
        reading = json.loads(output.getvalue())
        self.assertNotIn("source", reading)
        self.assertEqual(reading, cli.parse_usage(_payload()))

        rows = quota.collect_usage(False, self.state, NOW, providers=POOLS)

        gemini = quota.QuotaWindow(72, 28, SESSION_RESET, 18_000)
        third_party = quota.QuotaWindow(37, 63, WEEK_RESET, 604_800)
        self.assertEqual(
            [(row.name, row.window, row.error) for row in rows],
            [("antigravity", gemini, None), ("antigravity_claude", third_party, None)],
        )
        self.assertEqual(
            quota.load_antigravity_cache(self.cache),
            quota.AntigravityUsage(
                gemini,
                NOW,
                third_party,
                gemini_weekly=quota.QuotaWindow(29, 71, WEEK_RESET, 604_800),
                gemini_session=gemini,
                third_party_weekly=third_party,
            ),
        )
        self.assertNotIn("source", json.loads(self.cache.read_text()))
        self.assertNotIn(
            "source", json.loads(quota._attempt_path(self.cache).read_text())
        )
        self._assert_calls(2)

    def test_cache_stamped_by_removed_selector_is_absent(self) -> None:
        gemini = quota.QuotaWindow(2, 98, SESSION_RESET, 18_000)
        reading = quota.AntigravityUsage(gemini, NOW)
        quota.save_antigravity_cache(self.cache, reading)
        raw = json.loads(self.cache.read_bytes())
        for stamp in ("cli-public-pro", "unrecognized", ""):
            with self.subTest(stamp=stamp):
                raw["source"] = stamp
                self.cache.write_text(json.dumps(raw), encoding="ascii")
                self.assertIsNone(quota.load_antigravity_cache(self.cache))
        raw["source"] = None
        self.cache.write_text(json.dumps(raw), encoding="ascii")
        self.assertEqual(quota.load_antigravity_cache(self.cache), reading)
        quota._save_attempt(quota._attempt_path(self.cache), NOW)
        self.assertEqual(
            quota._load_attempt(quota._attempt_path(self.cache)).attempted_at, NOW
        )
        self.cache.write_text(
            json.dumps({**raw, "source": "cli-public-pro"}), encoding="ascii"
        )
        self.assertIsNone(quota.load_antigravity_cache(self.cache))

    def test_legacy_cache_round_trips_unused_window_without_reset(self) -> None:
        gemini = quota.QuotaWindow(2, 98, SESSION_RESET, 18_000)
        unused = quota.QuotaWindow(0, 100, None, 604_800)
        reading = quota.AntigravityUsage(gemini, NOW, unused)
        quota.save_antigravity_cache(self.cache, reading)
        raw = json.loads(self.cache.read_bytes())
        self.assertNotIn("source", raw)
        self.assertIsNone(raw["third_party"]["resets_at"])
        self.assertEqual(quota.load_antigravity_cache(self.cache), reading)
        self.assertEqual(
            quota._refresh_antigravity(False, self.cache, NOW, None),
            (reading, False, None),
        )
        # Any other percentage without a reset stays an unreadable cache.
        raw["third_party"].update(used_percent=5, remaining_percent=95)
        self.cache.write_text(json.dumps(raw), encoding="ascii")
        self.assertIsNone(quota.load_antigravity_cache(self.cache))

    def test_failed_launcher_cannot_cache_quota_from_explicit_pro_process(self) -> None:
        self._install("synthetic native failure detail", exit_code=1)
        quota.save_antigravity_cache(self.cache, LEGACY)
        prior_bytes = self.cache.read_bytes()
        cold_cache = self.home / "cold-state" / self.cache.name
        now = NOW + quota.ANTIGRAVITY_REFRESH_INTERVAL_SECS
        discovery_results = {
            "ps": "321 S /usr/local/bin/agy --gemini_dir=/synthetic/explicit-pro/.gemini\n",
            "lsof": "agy 321 user 7u IPv4 0x1 0t0 TCP 127.0.0.1:63842 (LISTEN)\n",
        }
        pro_windows = cli.parse_usage(_payload(), gemini_only=True)
        helper_stdout = []

        def run_helper(command: list[str], **_options) -> subprocess.CompletedProcess:
            # Simulate the helper subprocess while keeping the real consumer and cache path.
            self.assertEqual(command, quota.default_antigravity_command())
            with (
                mock.patch("sys.stdout", new_callable=io.StringIO) as stdout,
                mock.patch("sys.stderr", new_callable=io.StringIO) as stderr,
            ):
                status = helper.main()
            helper_stdout.append(stdout.getvalue())
            return subprocess.CompletedProcess(
                command, status, stdout=stdout.getvalue(), stderr=stderr.getvalue()
            )

        with (
            mock.patch.object(
                quota, "subprocess", mock.Mock(wraps=subprocess)
            ) as consumer,
            mock.patch.object(
                helper,
                "_run",
                side_effect=lambda command, _timeout: discovery_results[command[0]],
            ) as discovery_command,
            mock.patch.object(
                helper, "fetch_quota", return_value=pro_windows
            ) as fetch_pro,
        ):
            consumer.run.side_effect = run_helper
            error = "Antigravity helper failed with rc=1"
            self.assertEqual(
                quota._refresh_antigravity(False, self.cache, now, None),
                (LEGACY, True, error),
            )
            self.assertEqual(
                quota._refresh_antigravity(False, cold_cache, now, None),
                (None, False, error),
            )

        self._assert_calls(2)
        discovery_command.assert_not_called()
        fetch_pro.assert_not_called()
        self.assertEqual(helper_stdout, ["", ""])
        self.assertEqual(self.cache.read_bytes(), prior_bytes)
        self.assertEqual(quota.load_antigravity_cache(self.cache).fetched_at, NOW)
        self.assertFalse(cold_cache.exists())

    def test_native_fixture_reads_through_helper_and_query_path(self) -> None:
        self._assert_native_fixture_usage(NATIVE_FIXTURE.read_text(encoding="utf-8"))

    def test_native_fixture_after_reset_is_rejected_without_caching(self) -> None:
        self._install(NATIVE_FIXTURE.read_text(encoding="utf-8"))
        rows = quota.collect_usage(False, self.state, NOW, providers=POOLS)

        error = "gemini window has already ended"
        self.assertEqual(
            [(row.name, row.window, row.error) for row in rows],
            [("antigravity", None, error), ("antigravity_claude", None, error)],
        )
        self.assertIsNone(quota.load_antigravity_cache(self.cache))
        self._assert_calls(1)

    def test_missing_third_party_resets_keep_ordinary_usage(self) -> None:
        payload = json.loads(NATIVE_FIXTURE.read_text(encoding="utf-8"))
        groups = payload["command"]["data"]["groups"]
        third_party = next(
            group for group in groups if group["name"] == "Claude and GPT models"
        )
        for bucket in third_party["buckets"]:
            del bucket["reset_time"]

        self._assert_native_fixture_usage(json.dumps(payload))

    def _assert_native_fixture_usage(self, captured: str) -> None:
        self._install(captured)

        with mock.patch("sys.stdout", new_callable=io.StringIO) as output:
            self.assertEqual(helper.main(), 0)
        payload = json.loads(output.getvalue())
        self.assertNotIn("source", payload)
        self.assertEqual(
            payload,
            {
                "gemini": {
                    "used_percent": 2,
                    "remaining_percent": 98,
                    "resets_at": "2026-12-04T03:02:20Z",
                    "window_seconds": 18_000,
                },
                "gemini_weekly": {
                    "used_percent": 2,
                    "remaining_percent": 98,
                    "resets_at": "2026-12-10T08:06:45Z",
                    "window_seconds": 604_800,
                },
                "gemini_session": {
                    "used_percent": 2,
                    "remaining_percent": 98,
                    "resets_at": "2026-12-04T03:02:20Z",
                    "window_seconds": 18_000,
                },
                "third_party": {
                    "used_percent": 0,
                    "remaining_percent": 100,
                    "resets_at": None,
                    "window_seconds": 604_800,
                },
                "third_party_weekly": {**self.UNUSED, "window_seconds": 604_800},
                "third_party_session": {**self.UNUSED, "window_seconds": 18_000},
            },
        )
        self.assertTrue(helper.probe_available())

        fixture_now = self.NATIVE_SESSION_RESET - 1
        rows = quota.collect_usage(False, self.state, fixture_now, providers=POOLS)

        gemini = quota.QuotaWindow(2, 98, self.NATIVE_SESSION_RESET, 18_000)
        unused = quota.QuotaWindow(0, 100, None, 604_800)
        self.assertEqual(
            [(row.name, row.window, row.error) for row in rows],
            [
                ("antigravity", gemini, None),
                ("antigravity_claude", unused, None),
            ],
        )
        self.assertEqual(
            quota.load_antigravity_cache(self.cache),
            quota.AntigravityUsage(
                gemini,
                fixture_now,
                unused,
                gemini_weekly=quota.QuotaWindow(
                    2, 98, self.NATIVE_WEEKLY_RESET, 604_800
                ),
                gemini_session=gemini,
                third_party_weekly=unused,
                third_party_session=quota.QuotaWindow(0, 100, None, 18_000),
            ),
        )
        self.assertEqual(self.calls.read_text(encoding="ascii"), "usage\n" * 2)
