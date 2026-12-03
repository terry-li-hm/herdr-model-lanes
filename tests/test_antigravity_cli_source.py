"""Synthetic native Antigravity usage and source-isolation regressions."""

import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from datetime import UTC, datetime
from pathlib import Path
from unittest import mock

import antigravity_cli_source as cli
import antigravity_usage as helper
import herdr_model_lanes as quota

NOW = int(datetime(2030, 1, 2, 20, tzinfo=UTC).timestamp())
WEEK_RESET = int(datetime(2030, 1, 10, tzinfo=UTC).timestamp())
SESSION_RESET = int(datetime(2030, 1, 3, tzinfo=UTC).timestamp())
POOLS = {"antigravity", "antigravity_claude"}
LEGACY = quota.AntigravityUsage(quota.QuotaWindow(99, 1, WEEK_RESET), NOW)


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
                self.assertEqual(set(cli.parse_usage(payload)), {pool})
                groups[:] = groups[index : index + 1]
                self.assertEqual(set(cli.parse_usage(payload)), {pool})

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
                with self.assertRaises(cli.PublicProError):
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
            with self.subTest(payload=payload), self.assertRaises(cli.PublicProError):
                cli.parse_usage(payload)


class PublicProReaderTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.home = Path(temporary.name)
        self.state = self.home / "state"
        self.state.mkdir()
        self.cache = self.state / quota.ANTIGRAVITY_CACHE_FILENAME
        self.marker = (
            self.home / ".config" / "herdr-model-lanes" / "antigravity-public-pro"
        )
        self.marker.parent.mkdir(parents=True)
        self.launcher = self.home / ".local" / "bin" / "agy"
        self.launcher.parent.mkdir(parents=True)
        self.calls = self.home / "calls"
        self.enterContext(mock.patch.dict(os.environ, {"HOME": str(self.home)}))
        self.enterContext(
            mock.patch.object(
                helper,
                "discover_servers",
                side_effect=AssertionError("unexpected server discovery"),
            )
        )
        self.enterContext(
            mock.patch.object(
                quota,
                "default_antigravity_command",
                side_effect=AssertionError("unexpected legacy query"),
            )
        )

    def _select(self) -> None:
        self.marker.write_text(" public-pro\n", encoding="ascii")
        self.marker.chmod(0o600)

    def _install(self, output: str, *, returncode: int = 0) -> None:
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
            f"sys.exit({returncode})\n",
            encoding="utf-8",
        )
        self.launcher.chmod(0o700)

    def _assert_calls(self, count: int) -> None:
        self.assertEqual(self.calls.read_text(encoding="ascii"), "usage\n" * count)

    def test_selected_cli_replaces_legacy_quota_without_server(self) -> None:
        quota.save_antigravity_cache(self.cache, LEGACY)
        quota._save_attempt(quota._attempt_path(self.cache), NOW)
        self.assertEqual(quota.load_antigravity_cache(self.cache), LEGACY)
        self._select()
        self.assertIsNone(quota.load_antigravity_cache(self.cache))
        self._install(json.dumps(_payload()))

        rows = quota.collect_usage(False, self.state, NOW + 1, providers=POOLS)

        gemini = quota.QuotaWindow(72, 28, SESSION_RESET, 18_000)
        third_party = quota.QuotaWindow(37, 63, WEEK_RESET, 604_800)
        self.assertEqual(
            [(row.name, row.window, row.error) for row in rows],
            [("antigravity", gemini, None), ("antigravity_claude", third_party, None)],
        )
        self.assertEqual(
            quota.load_antigravity_cache(self.cache),
            quota.AntigravityUsage(gemini, NOW + 1, third_party, "cli-public-pro"),
        )
        self.assertEqual(json.loads(self.cache.read_text())["source"], "cli-public-pro")
        self._assert_calls(1)
        self.marker.unlink()
        self.assertIsNone(quota.load_antigravity_cache(self.cache))

    def test_full_unused_pool_preserves_quota_without_countdown(self) -> None:
        self._select()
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
        self.assertEqual(quota.usage_plan_state(rows[1], NOW), "unknown")
        self._assert_calls(1)

    def test_absent_launcher_never_uses_or_overwrites_legacy_reading(self) -> None:
        quota.save_antigravity_cache(self.cache, LEGACY)
        legacy_bytes = self.cache.read_bytes()
        self._select()
        with mock.patch.dict(os.environ, {"PATH": str(self.home)}):
            decoy = self.home / "agy"
            decoy.write_text("#!/bin/sh\nexit 0\n", encoding="ascii")
            decoy.chmod(0o700)
            rows = quota.collect_usage(False, self.state, NOW + 1, providers=POOLS)
        self.assertEqual(len(rows), 2)
        self.assertTrue(
            all(row.window is None and "unavailable" in row.error for row in rows)
        )
        self.assertIsNone(quota.load_antigravity_cache(self.cache))
        self.assertEqual(self.cache.read_bytes(), legacy_bytes)
        # Switching back ignores the official failed-attempt cooldown.
        with mock.patch.object(
            quota, "query_antigravity", return_value=LEGACY
        ) as legacy:
            self.marker.unlink()
            self.cache.unlink()
            self.assertEqual(
                quota._refresh_antigravity(False, self.cache, NOW + 2, None),
                (LEGACY, False, None),
            )
        legacy.assert_called_once()

    def test_invalid_marker_never_queries_either_source(self) -> None:
        quota.save_antigravity_cache(self.cache, LEGACY)
        self._install(json.dumps(_payload()))
        self.marker.write_text("unexpected", encoding="ascii")
        for make_invalid in (
            lambda: None,
            lambda: self.marker.mkdir(),
            lambda: self.marker.symlink_to(self.launcher),
        ):
            make_invalid()
            with self.subTest(mode=self.marker.lstat().st_mode):
                rows = quota.collect_usage(False, self.state, NOW, providers=POOLS)
                self.assertEqual(len(rows), 2)
                self.assertTrue(
                    all(row.window is None and "invalid" in row.error for row in rows)
                )
                self.assertIsNone(quota.load_antigravity_cache(self.cache))
            if self.marker.is_dir():
                self.marker.rmdir()
            else:
                self.marker.unlink()
        self._select()
        self.marker.chmod(0o666)
        self.assertIs(cli.selected_source(), cli.Source.UNKNOWN)
        self.assertFalse(self.calls.exists())

    def test_untagged_and_unknown_caches_do_not_count_as_selected(self) -> None:
        quota.save_antigravity_cache(self.cache, LEGACY)
        raw = json.loads(self.cache.read_bytes())
        raw["source"] = "unrecognized"
        self.cache.write_text(json.dumps(raw), encoding="ascii")
        self.assertIsNone(quota.load_antigravity_cache(self.cache))
        self._select()
        self.assertIsNone(quota.load_antigravity_cache(self.cache))
        self._install(json.dumps(_payload()))
        # A supplied legacy helper command cannot override the fixed launcher.
        result, stale, error = quota._refresh_antigravity(
            False, self.cache, NOW, ["unused"]
        )
        self.assertEqual(result.gemini.remaining_percent, 28)
        self.assertFalse(stale)
        self.assertIsNone(error)
        self._assert_calls(1)

    def test_selected_five_minute_freshness_failed_backoff_and_age_limit(self) -> None:
        self._select()
        self._install(json.dumps(_payload()))
        first, _, _ = quota._refresh_antigravity(False, self.cache, NOW, None)
        self.assertEqual(
            quota._refresh_antigravity(False, self.cache, NOW + 299, None),
            (first, False, None),
        )
        self._assert_calls(1)
        updated, _, _ = quota._refresh_antigravity(False, self.cache, NOW + 301, None)
        self.assertEqual(updated.fetched_at, NOW + 301)
        self._assert_calls(2)
        official_bytes = self.cache.read_bytes()

        self._install("synthetic stdout detail", returncode=1)
        # A forced failure in the same second must still back off and be stale.
        at = updated.fetched_at
        result, stale, error = quota._refresh_antigravity(True, self.cache, at, None)
        self.assertEqual((result, stale), (updated, True))
        self.assertEqual(error, "Antigravity public-pro CLI usage failed")
        self.assertEqual(
            quota._refresh_antigravity(False, self.cache, at + 301, None),
            (updated, True, None),
        )
        self._assert_calls(3)
        too_old = at + quota.CACHE_TTL_SECS + 1
        self.assertEqual(
            quota._refresh_antigravity(True, self.cache, too_old - 1, None)[:2],
            (updated, True),
        )
        self.assertEqual(
            quota._refresh_antigravity(False, self.cache, too_old, None),
            (None, False, None),
        )
        self.assertEqual(self.cache.read_bytes(), official_bytes)
        self._assert_calls(4)
        self._install(json.dumps(_payload()))
        retry = too_old + quota.ANTIGRAVITY_REFRESH_INTERVAL_SECS
        self.assertEqual(
            quota._refresh_antigravity(False, self.cache, retry, None)[0].fetched_at,
            retry,
        )
        self._assert_calls(5)

    def test_malformed_stdout_and_timeout_are_sanitized(self) -> None:
        self._select()
        self._install("synthetic stdout detail")
        with mock.patch("sys.stderr") as stderr, mock.patch("sys.stdout") as stdout:
            self.assertEqual(helper.main(), 1)
        self.assertEqual(
            stderr.write.call_args_list[0].args[0],
            "antigravity usage error: Antigravity public-pro CLI returned invalid JSON",
        )
        stdout.write.assert_not_called()
        with (
            mock.patch.object(
                cli.subprocess,
                "run",
                side_effect=subprocess.TimeoutExpired(
                    "unused", 9, output=b"synthetic stdout detail"
                ),
            ),
            self.assertRaisesRegex(
                quota.QuotaError, "^Antigravity public-pro CLI timed out$"
            ),
        ):
            quota.query_antigravity(now=NOW)
        self.assertFalse(self.cache.exists())

    def test_unrelated_provider_still_runs_after_selected_failure(self) -> None:
        self._select()
        codex = quota.CodexUsage(quota.QuotaWindow(11, 89, WEEK_RESET), NOW, "plus")
        with mock.patch.object(
            quota, "_refresh_codex", return_value=(codex, False, None)
        ) as refresh:
            rows = quota.collect_usage(
                False, self.state, NOW, providers=POOLS | {"codex"}
            )
        refresh.assert_called_once_with(
            False, self.state / quota.CODEX_CACHE_FILENAME, NOW, "codex"
        )
        self.assertEqual(
            [(row.name, row.window) for row in rows],
            [
                ("codex", codex.weekly),
                ("antigravity", None),
                ("antigravity_claude", None),
            ],
        )
