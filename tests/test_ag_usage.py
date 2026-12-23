import contextlib
import io
import json
import os
import shutil
import signal
import socket
import tempfile
import threading
import unittest
from datetime import UTC, datetime
from itertools import permutations
from pathlib import Path
from unittest import mock

import herdr_model_lanes as quota

NOW = 1_700_000_000


def window(
    used: int,
    remaining: int,
    reset_delta: int | None,
    window_seconds: int = quota.ROUTE_WINDOW_SECONDS,
) -> quota.QuotaWindow:
    resets_at = None if reset_delta is None else NOW + reset_delta
    return quota.QuotaWindow(used, remaining, resets_at, window_seconds)


CODEX_OK = quota.CodexUsage(window(25, 75, 2 * 86_400), NOW, "pro")
CLAUDE_OK = quota.ClaudeUsage(window(9, 91, 5 * 86_400), None, None, NOW)
GROK_OK = quota.GrokUsage(window(70, 30, 3 * 86_400), NOW)
GLM_OK = quota.GlmUsage(window(50, 50, 2 * 3_600, quota.GLM_WINDOW_SECONDS), NOW)
ANTIGRAVITY_OK = quota.AntigravityUsage(window(10, 90, 6 * 86_400), NOW)
# Gemini window plus a third-party (Claude/GPT) five-hour pool reading.
ANTIGRAVITY_CLAUDE = quota.AntigravityUsage(
    window(10, 90, 6 * 86_400), NOW, window(40, 60, 2 * 3_600, 18_000)
)
KIMI_OK = quota.KimiUsage(window(20, 80, 4 * 86_400), NOW)
CURSOR_OK = quota.CursorUsage(window(40, 60, 12 * 86_400), NOW)


def fake_refresh(usage, error=None, stale=False, calls=None, commands=None):
    def _run(force, cache_path, now, command):
        if calls is not None:
            calls.append(force)
        if commands is not None:
            commands.append(command)
        return usage, stale, error

    return _run


class HermeticUsageTests(unittest.TestCase):
    """Shared hermetic fixture: temp state dir, every provider reader stubbed."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        env = mock.patch.dict(os.environ, {"HERDR_PLUGIN_STATE_DIR": self.tmp.name})
        env.start()
        self.addCleanup(env.stop)
        # The plan's credit row reads only this temporary home, never the real one.
        self.home = Path(self.tmp.name) / "home"
        home = mock.patch.object(Path, "home", return_value=self.home)
        home.start()
        self.addCleanup(home.stop)
        # Every provider reader is stubbed: no network, Keychain, or live quota.
        self.calls: dict[str, list[bool]] = {}
        self.commands: dict[str, list[str | None]] = {}
        defaults = {
            "codex": CODEX_OK,
            "claude": CLAUDE_OK,
            "grok": GROK_OK,
            "glm": GLM_OK,
            "antigravity": ANTIGRAVITY_OK,
            "kimi": KIMI_OK,
            "cursor": CURSOR_OK,
        }
        self.refresh_mocks = {}
        for name, usage in defaults.items():
            self.calls[name] = []
            self.commands[name] = []
            patcher = mock.patch.object(
                quota,
                f"_refresh_{name}",
                fake_refresh(
                    usage,
                    calls=self.calls[name],
                    commands=self.commands[name],
                ),
            )
            self.refresh_mocks[name] = patcher
        self.configured = {
            "grok": mock.patch.object(quota, "_grok_login_exists", return_value=True),
            "glm": mock.patch.object(
                quota.glm_usage, "key_available", return_value=True
            ),
            "antigravity": mock.patch.object(
                quota.antigravity_usage, "probe_available", return_value=True
            ),
            "kimi": mock.patch.object(
                quota.kimi_usage, "key_available", return_value=True
            ),
            "cursor": mock.patch.object(
                quota.cursor_usage, "key_available", return_value=True
            ),
        }
        for patcher in (*self.refresh_mocks.values(), *self.configured.values()):
            patcher.start()
            self.addCleanup(patcher.stop)

    def stub_refresh(self, name, usage, error=None, stale=False) -> None:
        """Stack a replacement reader; cleanups unwind in reverse order."""
        patcher = mock.patch.object(
            quota,
            f"_refresh_{name}",
            fake_refresh(
                usage,
                error=error,
                stale=stale,
                calls=self.calls[name],
                commands=self.commands[name],
            ),
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        self.refresh_mocks[name] = patcher

    def run_usage(self, argv):
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            code = quota.ag_command(["usage", *argv], now=NOW)
        return code, stdout.getvalue()


class UsageCommandTests(HermeticUsageTests):
    def test_plain_output_prints_one_row_per_provider(self) -> None:
        for name, usage in (
            ("codex", CODEX_OK),
            ("claude", CLAUDE_OK),
            ("grok", GROK_OK),
            ("glm", GLM_OK),
            ("antigravity", ANTIGRAVITY_OK),
            ("kimi", KIMI_OK),
            ("cursor", CURSOR_OK),
        ):
            self.stub_refresh(name, usage)

        code, out = self.run_usage([])

        self.assertEqual(code, 0)
        lines = [line for line in out.splitlines() if line]
        self.assertEqual(len(lines), 7)
        self.assertIn("Codex weekly (Cx) 75% · 2d0h", out)
        self.assertIn("Claude weekly (Cl) 91% · 5d0h", out)
        self.assertIn("Grok weekly (Gk) 30% · 3d0h", out)
        self.assertIn("GLM 5h (Gl) 50% · 2h", out)
        self.assertIn("Antigravity Gemini (Ag) 90% · 6d0h", out)
        self.assertIn("Kimi coding (Km) 80% · 4d0h", out)
        self.assertIn("Cursor monthly (Cu) 60% · 12d0h", out)

    def test_banked_resets_in_plain_plan_and_json(self) -> None:
        weekly = window(11, 89, 6 * 86_400 + 13 * 3_600)
        earliest = NOW + 19 * 3_600
        credits = (
            quota.CodexResetCredit(NOW + 8 * 86_400),
            quota.CodexResetCredit(NOW, NOW - 3_600),
            quota.CodexResetCredit(NOW + 1, status="used"),
            quota.CodexResetCredit(NOW + 3 * 86_400),
            quota.CodexResetCredit(earliest, NOW - 3_600),
        )
        self.stub_refresh("codex", quota.CodexUsage(weekly, NOW, "pro", credits))
        format_expiry = quota._format_credit_expiry
        with mock.patch.object(
            quota,
            "_format_credit_expiry",
            side_effect=lambda ts: format_expiry(ts, UTC),
        ):
            plain_code, plain = self.run_usage([])
            planned_code, planned = self.run_usage(["--plan"])

        self.assertEqual((plain_code, planned_code), (0, 0))
        summary = (
            "Codex banked resets (3): 2023-11-15 17:13 UTC, "
            "2023-11-17 22:13 UTC, 2023-11-22 22:13 UTC"
        )
        codex_line = "Codex weekly (Cx) 89% · 6d13h · 3 banked resets (next 19h)"
        plain_lines = plain.splitlines()
        self.assertEqual(len(plain_lines), 8)
        self.assertEqual(plain_lines[0], codex_line)
        self.assertEqual(plain_lines[7], summary)
        planned_lines = planned.splitlines()
        self.assertEqual(planned_lines[0], f"{codex_line} [on_pace]")
        self.assertEqual(planned_lines[7], summary)
        self.assertIn("first 24h", planned_lines[8])
        self.assertIn("expiry is not a refill", planned_lines[8])
        self.assertTrue(planned_lines[9].startswith("Main Claude weekly pace:"))
        self.assertTrue(planned_lines[10].startswith("no expiring surplus"))

        for argv in (["--json"], ["--plan", "--json"]):
            with self.subTest(argv=argv):
                code, encoded = self.run_usage(argv)
                self.assertEqual(code, 0)
                providers = json.loads(encoded)["providers"]
                expected = {
                    "remaining_percent": 89,
                    "resets_at": weekly.resets_at,
                    "stale": False,
                    "error": None,
                    "available_reset_credits": 3,
                    "next_reset_credit_expires_at": earliest,
                    "reset_credits": [
                        {
                            "expires_at": credit.expires_at,
                            "granted_at": credit.granted_at,
                            "reset_type": "codexRateLimits",
                            "title": "Full reset",
                        }
                        for credit in (credits[4], credits[3], credits[0])
                    ],
                }
                if "--plan" in argv:
                    expected["state"] = "on_pace"
                self.assertEqual(providers["codex"], expected)
                credit_keys = {
                    "available_reset_credits",
                    "next_reset_credit_expires_at",
                    "reset_credits",
                }
                for name, provider in providers.items():
                    if name != "codex":
                        self.assertTrue(credit_keys.isdisjoint(provider))

    def test_one_banked_reset_uses_singular(self) -> None:
        credit = quota.CodexResetCredit(NOW + 3_600)
        self.stub_refresh(
            "codex", quota.CodexUsage(CODEX_OK.weekly, NOW, "pro", (credit,))
        )

        code, out = self.run_usage([])

        self.assertEqual(code, 0)
        self.assertTrue(out.splitlines()[0].endswith(" · 1 banked reset (next 1h)"))
        self.assertTrue(out.splitlines()[-1].startswith("Codex banked resets (1): "))

    def test_inactive_resets_leave_plain_output_unchanged(self) -> None:
        _, original = self.run_usage([])
        _, original_plan = self.run_usage(["--plan"])
        credits = (
            quota.CodexResetCredit(NOW - 1),
            quota.CodexResetCredit(NOW),
            quota.CodexResetCredit(NOW + 3_600, status="used"),
        )
        self.stub_refresh(
            "codex", quota.CodexUsage(CODEX_OK.weekly, NOW, "pro", credits)
        )

        self.assertEqual(self.run_usage([]), (0, original))
        self.assertEqual(self.run_usage(["--plan"]), (0, original_plan))
        code, out = self.run_usage(["--json"])
        self.assertEqual(code, 0)
        codex = json.loads(out)["providers"]["codex"]
        self.assertEqual(codex["available_reset_credits"], 0)
        self.assertIsNone(codex["next_reset_credit_expires_at"])
        self.assertEqual(codex["reset_credits"], [])

    def test_antigravity_claude_row_in_plain_plan_and_json(self) -> None:
        self.stub_refresh("antigravity", ANTIGRAVITY_CLAUDE)

        code, plain = self.run_usage([])

        self.assertEqual(code, 0)
        self.assertIn("Antigravity Gemini (Ag) 90% · 6d0h", plain)
        self.assertIn("Antigravity Claude (AgC) 60% · 2h", plain)
        self.assertLess(
            plain.index("Antigravity Gemini (Ag)"),
            plain.index("Antigravity Claude (AgC)"),
        )
        # One refresh serves both pools.
        self.assertEqual(self.calls["antigravity"], [False])

        code, planned = self.run_usage(["--plan"])

        self.assertEqual(code, 0)
        self.assertIn("Antigravity Claude (AgC) 60% · 2h [on_pace]", planned)

        code, encoded = self.run_usage(["--json"])

        self.assertEqual(code, 0)
        providers = json.loads(encoded)["providers"]
        self.assertIn("antigravity_claude", providers)
        self.assertEqual(providers["antigravity_claude"]["remaining_percent"], 60)
        self.assertEqual(providers["antigravity_claude"]["resets_at"], NOW + 7_200)
        self.assertFalse(providers["antigravity_claude"]["stale"])
        self.assertIsNone(providers["antigravity_claude"]["error"])

    def test_pro_plan_uses_its_own_profile_and_cache_even_when_ultra_is_healthy(self):
        path = Path(self.tmp.name) / "antigravity-pro-quota.json"
        path.touch()
        weekly = window(100, 0, 60_320)
        exhausted = quota.AntigravityUsage(weekly, NOW, gemini_weekly=weekly)
        calls = []

        def refresh(force, cache_path, now, command):
            calls.append((force, cache_path, command))
            if cache_path == path:
                return exhausted, False, None
            return ANTIGRAVITY_OK, False, None

        with mock.patch.object(quota, "_refresh_antigravity", refresh):
            code, encoded = self.run_usage(["--plan", "--json"])
            self.assertEqual(code, 0)
            rows = json.loads(encoded)["providers"]
            self.assertEqual(rows["antigravity"]["remaining_percent"], 90)
            self.assertEqual(rows["antigravity_pro"]["remaining_percent"], 0)
            self.assertEqual(rows["antigravity_pro"]["state"], "conserve")
            self.assertEqual(rows["antigravity_pro"]["resets_at"], weekly.resets_at)
            self.assertNotIn("session_remaining_percent", rows["antigravity_pro"])
            self.assertIn(
                (
                    False,
                    path,
                    [*quota.default_antigravity_command(), "--profile", "pro"],
                ),
                calls,
            )
            _, report = self.run_usage(["--plan"])
            self.assertIn("Antigravity Pro Gemini (AgP) 0%!! · 16h [conserve]", report)
            calls.clear()
            self.run_usage(["--providers", "antigravity"])
            self.assertEqual(len(calls), 1)
            self.assertIsNone(calls[0][2])
            calls.clear()
            self.run_usage(["--refresh", "--providers", "antigravity_pro"])
            self.assertEqual(
                calls,
                [
                    (
                        True,
                        path,
                        [*quota.default_antigravity_command(), "--profile", "pro"],
                    )
                ],
            )

    def test_pro_plan_never_treats_a_stale_or_blocked_session_as_headroom(self):
        path = Path(self.tmp.name) / "antigravity-pro-quota.json"
        path.touch()
        weekly = window(10, 90, 86_400)
        for session, stale, expected in (
            (window(100, 0, 3600, 18_000), False, "conserve"),
            (window(95, 5, 3600, 18_000), False, "conserve"),
            (window(20, 80, 3600, 18_000), True, "unknown"),
            (window(20, 80, -1, 18_000), False, "unknown"),
            (None, False, "unknown"),
            (window(20, 80, 3600, 18_000), False, "surplus"),
        ):
            with self.subTest(session=session, stale=stale):
                reading = quota.AntigravityUsage(
                    session or weekly, NOW, gemini_weekly=weekly, gemini_session=session
                )
                self.stub_refresh("antigravity", reading, stale=stale)
                _, encoded = self.run_usage(["--plan", "--json"])
                pro = json.loads(encoded)["providers"]["antigravity_pro"]
                self.assertEqual(pro["state"], expected)

    def test_antigravity_plans_both_pools_on_weekly_but_live_json_uses_5h(self) -> None:
        gemini_session = window(87, 13, 3 * 3_600, 18_000)
        claude_session = window(93, 7, 2 * 3_600, 18_000)
        gemini_weekly = window(11, 89, 86_400)
        claude_weekly = window(22, 78, 36 * 3_600)
        self.stub_refresh(
            "antigravity",
            quota.AntigravityUsage(
                gemini_session,
                NOW,
                claude_session,
                gemini_weekly=gemini_weekly,
                gemini_session=gemini_session,
                third_party_weekly=claude_weekly,
                third_party_session=claude_session,
            ),
        )

        code, planned = self.run_usage(["--plan"])
        self.assertEqual(code, 0)
        self.assertIn(
            "Antigravity Gemini (Ag) 89% · 1d0h · 5h 13% (3h) [surplus]", planned
        )
        self.assertIn(
            "Antigravity Claude (AgC) 78% · 1d12h · 5h 7% (2h) [surplus]", planned
        )

        code, planned_json = self.run_usage(["--plan", "--json"])
        self.assertEqual(code, 0)
        code, live_json = self.run_usage(["--json"])
        self.assertEqual(code, 0)
        plan = json.loads(planned_json)["providers"]
        live = json.loads(live_json)["providers"]
        for name, weekly, session in (
            ("antigravity", gemini_weekly, gemini_session),
            ("antigravity_claude", claude_weekly, claude_session),
        ):
            self.assertEqual(
                plan[name],
                {
                    "remaining_percent": weekly.remaining_percent,
                    "resets_at": weekly.resets_at,
                    "stale": False,
                    "error": None,
                    "state": "surplus",
                    "session_remaining_percent": session.remaining_percent,
                    "session_resets_at": session.resets_at,
                },
            )
            self.assertEqual(
                live[name],
                {
                    "remaining_percent": session.remaining_percent,
                    "resets_at": session.resets_at,
                    "stale": False,
                    "error": None,
                },
            )

    def test_antigravity_plan_session_warning_requires_live_low_nonstale_window(
        self,
    ) -> None:
        weekly = window(15, 85, 86_400)
        for session, stale, json_has_session in (
            (window(90, 10, 0, 18_000), False, False),
            (window(90, 10, 3_600, 18_000), True, True),
            (window(80, 20, 3_600, 18_000), False, True),
            (window(0, 100, None, 18_000), False, True),
        ):
            with self.subTest(session=session, stale=stale):
                self.stub_refresh(
                    "antigravity",
                    quota.AntigravityUsage(
                        weekly, NOW, gemini_weekly=weekly, gemini_session=session
                    ),
                    stale=stale,
                )
                code, planned = self.run_usage(["--plan"])
                self.assertEqual(code, 0)
                gemini_line = next(
                    line
                    for line in planned.splitlines()
                    if line.startswith("Antigravity Gemini")
                )
                self.assertNotIn(" · 5h ", gemini_line)
                code, encoded = self.run_usage(["--plan", "--json"])
                self.assertEqual(code, 0)
                provider = json.loads(encoded)["providers"]["antigravity"]
                if json_has_session:
                    self.assertEqual(
                        provider["session_remaining_percent"], session.remaining_percent
                    )
                    self.assertEqual(provider["session_resets_at"], session.resets_at)
                else:
                    self.assertNotIn("session_remaining_percent", provider)
                    self.assertNotIn("session_resets_at", provider)

    def test_antigravity_claude_omitted_without_third_party(self) -> None:
        for argv in ([], ["--plan"], ["--json"]):
            with self.subTest(argv=argv):
                code, out = self.run_usage(argv)

                self.assertEqual(code, 0)
                self.assertNotIn("antigravity_claude", out)
                self.assertNotIn("AgC", out)

    def test_antigravity_claude_omitted_when_the_reader_fails(self) -> None:
        self.stub_refresh("antigravity", None, error="Antigravity offline")

        code, out = self.run_usage([])

        self.assertEqual(code, 0)
        self.assertIn("Antigravity Gemini (Ag) n/a (Antigravity offline)", out)
        self.assertNotIn("AgC", out)
        self.assertEqual(self.calls["antigravity"], [False])

    def test_json_output_is_stable_and_normalized(self) -> None:
        for name, usage in (
            ("codex", CODEX_OK),
            ("claude", CLAUDE_OK),
            ("grok", GROK_OK),
            ("glm", GLM_OK),
            ("antigravity", ANTIGRAVITY_OK),
            ("kimi", KIMI_OK),
            ("cursor", CURSOR_OK),
        ):
            self.stub_refresh(name, usage)

        code, out = self.run_usage(["--json"])

        self.assertEqual(code, 0)
        payload = json.loads(out)
        self.assertEqual(
            set(payload["providers"]),
            {"codex", "claude", "grok", "glm", "antigravity", "kimi", "cursor"},
        )
        claude = payload["providers"]["claude"]
        self.assertEqual(claude["remaining_percent"], 91)
        self.assertEqual(claude["resets_at"], NOW + 5 * 86_400)
        self.assertFalse(claude["stale"])
        self.assertIsNone(claude["error"])
        self.assertNotIn("token", out.lower())

    def test_codex_reader_receives_executable_name(self) -> None:
        code, out = self.run_usage([])

        self.assertEqual(code, 0)
        self.assertIn("Codex weekly (Cx) 75%", out)
        self.assertEqual(self.commands["codex"], ["codex"])

    def test_existing_output_has_no_plan_fields(self) -> None:
        _, plain = self.run_usage([])
        _, encoded = self.run_usage(["--json"])

        self.assertNotIn("[unknown]", plain)
        self.assertNotIn("[conserve]", plain)
        self.assertNotIn("[on_pace]", plain)
        self.assertNotIn("[surplus]", plain)
        payload = json.loads(encoded)
        self.assertNotIn("recommendation", payload)
        self.assertTrue(
            all("state" not in provider for provider in payload["providers"].values())
        )

    def test_refresh_flag_bypasses_reader_caches(self) -> None:
        self.stub_refresh("grok", GROK_OK)

        self.run_usage(["--refresh"])
        self.assertEqual(self.calls["grok"], [True])

        self.run_usage([])
        self.assertEqual(self.calls["grok"], [True, False])

    def test_partial_failure_is_visible_and_exit_zero(self) -> None:
        self.stub_refresh("grok", None, error="Grok helper failed with rc=1")
        self.stub_refresh("claude", CLAUDE_OK)

        code, out = self.run_usage([])

        self.assertEqual(code, 0)
        self.assertIn("Grok weekly (Gk) n/a (Grok helper failed with rc=1)", out)
        self.assertIn("Claude weekly (Cl) 91%", out)

    def test_partial_failure_json_keeps_error_per_provider(self) -> None:
        self.stub_refresh("kimi", None, error="Kimi helper failed with rc=2")

        code, out = self.run_usage(["--json"])

        self.assertEqual(code, 0)
        kimi = json.loads(out)["providers"]["kimi"]
        self.assertIsNone(kimi["remaining_percent"])
        self.assertEqual(kimi["error"], "Kimi helper failed with rc=2")

    def test_total_failure_exits_nonzero(self) -> None:
        for name in self.refresh_mocks:
            self.stub_refresh(name, None, error=f"{name} unavailable")

        code, out = self.run_usage([])

        self.assertEqual(code, 1)
        self.assertIn("Claude weekly (Cl) n/a", out)

    def test_unconfigured_provider_is_skipped(self) -> None:
        patcher = mock.patch.object(quota, "_grok_login_exists", return_value=False)
        patcher.start()
        self.addCleanup(patcher.stop)

        code, out = self.run_usage([])

        self.assertEqual(code, 0)
        self.assertNotIn("Grok weekly", out)

    def test_invalid_flag_exits_nonzero(self) -> None:
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            code = quota.ag_command(["usage", "--bogus"], now=NOW)

        self.assertEqual(code, 2)

    def test_usage_never_enters_lane_picker(self) -> None:
        with mock.patch.object(
            quota, "resolve_route", side_effect=AssertionError("picker reached")
        ):
            code, _ = self.run_usage([])
            planned_code, _ = self.run_usage(["--plan"])

        self.assertEqual(code, 0)
        self.assertEqual(planned_code, 0)

    def test_plan_state_unknown_for_missing_stale_and_expired(self) -> None:
        missing = quota.UsageRow("x", "X", None, False, None)
        missing_reset = quota.UsageRow("x", "X", window(20, 80, None), False, None)
        stale = quota.UsageRow("x", "X", window(20, 80, 3_600), True, None)
        expired = quota.UsageRow("x", "X", window(20, 80, 0), False, None)

        self.assertEqual(quota.usage_plan_state(missing, NOW), "unknown")
        self.assertEqual(quota.usage_plan_state(missing_reset, NOW), "unknown")
        self.assertEqual(quota.usage_plan_state(stale, NOW), "unknown")
        self.assertEqual(quota.usage_plan_state(expired, NOW), "unknown")

    def test_plan_state_without_reset_clock(self) -> None:
        cases = (
            ("untouched weekly", window(0, 100, None, 604_800), False, "on_pace"),
            ("partially used weekly", window(20, 80, None, 604_800), False, "unknown"),
            ("stale untouched weekly", window(0, 100, None, 604_800), True, "unknown"),
            ("untouched 5h", window(0, 100, None, 18_000), False, "unknown"),
            ("untouched 48h", window(0, 100, None, 48 * 3_600), False, "unknown"),
        )
        for label, quota_window, stale, expected in cases:
            with self.subTest(label=label):
                row = quota.UsageRow(
                    "antigravity_claude", "AgC", quota_window, stale, None
                )
                self.assertEqual(quota.usage_plan_state(row, NOW), expected)

    def test_codex_pace_compares_exhaustion_with_expiry_without_adding_quota(self):
        day = 86_400
        weekly = window(60, 40, 4 * day)
        credits = (
            quota.CodexResetCredit(NOW + day, status="used"),
            quota.CodexResetCredit(NOW + day, reset_type="other"),
            quota.CodexResetCredit(NOW + 3 * day),
        )
        self.stub_refresh("codex", quota.CodexUsage(weekly, NOW, "pro", credits))
        _, encoded = self.run_usage(["--plan", "--json"])
        plan = json.loads(encoded)
        self.assertEqual(plan["providers"]["codex"]["state"], "conserve")
        self.assertEqual(plan["providers"]["codex"]["resets_at"], NOW + 4 * day)
        self.assertEqual(
            plan["codex_pace"],
            {
                "elapsed_seconds": 3 * day,
                "points_per_day": 20.0,
                "projected_empty_at": NOW + 2 * day,
                "bank_expires_at": NOW + 3 * day,
            },
        )
        _, text = self.run_usage(["--plan"])
        self.assertIn("20.0 pts/day", text)
        self.assertIn("empty in ~2d0h before bank expiry", text)
        _, raw = self.run_usage(["--json"])
        self.assertNotIn("codex_pace", json.loads(raw))

    def test_codex_pace_restarts_and_does_not_forecast_past_refresh(self):
        day = 86_400
        for used, time_left, rate, empty in (
            (95, 6 * day + 1, None, None),
            (25, 6 * day, 25.0, NOW + 3 * day),
            (0, 5 * day, 0.0, None),
            (20, 3 * day, 5.0, None),
            (100, 6 * day + 1, None, NOW),
        ):
            with self.subTest(used=used, time_left=time_left):
                weekly = window(used, 100 - used, time_left)
                credit = quota.CodexResetCredit(weekly.resets_at)
                row = quota.UsageRow("codex", "Cx", weekly, False, None, (credit,))
                pace = quota.codex_weekly_pace(row, NOW)
                self.assertEqual(pace.points_per_day, rate)
                self.assertEqual(pace.projected_empty_at, empty)
                self.assertIsNone(pace.bank_expires_at)

    def test_codex_plan_follows_new_clock_after_reset(self):
        day = 86_400
        old = window(60, 40, 4 * day)
        credit = quota.CodexResetCredit(NOW + day)
        self.stub_refresh("codex", quota.CodexUsage(old, NOW, "pro", (credit,)))
        _, report = self.run_usage(["--plan"])
        self.assertIn("empty in ~2d0h at or after bank expiry", report)

        new = window(0, 100, 7 * day)
        self.stub_refresh("codex", quota.CodexUsage(new, NOW, "pro"))
        _, encoded = self.run_usage(["--plan", "--json"])
        plan = json.loads(encoded)
        self.assertEqual(plan["providers"]["codex"]["resets_at"], new.resets_at)
        self.assertIsNone(plan["codex_pace"]["bank_expires_at"])
        self.assertIsNone(plan["codex_pace"]["projected_empty_at"])
        self.assertIsNone(plan["codex_pace"]["points_per_day"])

    def test_codex_pace_requires_a_reliable_weekly_window(self):
        for weekly, stale, error in (
            (None, False, None),
            (window(15, 85, None), False, None),
            (window(15, 85, 0), False, None),
            (window(15, 85, 8 * 86_400), False, None),
            (window(15, 85, 3600, 18_000), False, None),
            (CODEX_OK.weekly, True, None),
            (CODEX_OK.weekly, False, "unavailable"),
        ):
            row = quota.UsageRow("codex", "Cx", weekly, stale, error)
            self.assertIsNone(quota.codex_weekly_pace(row, NOW))

    def test_plan_state_never_substitutes_a_credit_for_weekly_refresh(self) -> None:
        weekly = window(11, 89, 6 * 86_400 + 13 * 3_600)
        later = quota.CodexResetCredit(NOW + 8 * 86_400)
        early = quota.CodexResetCredit(NOW + 19 * 3_600)
        ineligible = (
            later,
            quota.CodexResetCredit(weekly.resets_at),
            quota.CodexResetCredit(NOW),
            quota.CodexResetCredit(NOW + 1, status="used"),
            quota.CodexResetCredit(NOW + 2, reset_type="otherResetType"),
        )
        cases = (
            ("earlier credit", weekly, False, (*ineligible, early), "on_pace"),
            ("no eligible credit", weekly, False, ineligible, "on_pace"),
            (
                "earlier expiry cannot rescue a fast spend rate",
                window(35, 65, 6 * 86_400),
                False,
                (quota.CodexResetCredit(NOW + 3 * 86_400),),
                "conserve",
            ),
            ("zero quota", window(100, 0, 6 * 86_400), False, (early,), "conserve"),
            ("stale", weekly, True, (early,), "unknown"),
            ("no window", None, False, (early,), "unknown"),
            ("no reset", window(11, 89, None), False, (early,), "unknown"),
            ("expired window", window(11, 89, 0), False, (early,), "unknown"),
        )
        for label, quota_window, stale, credits, expected in cases:
            with self.subTest(label=label):
                row = quota.UsageRow("codex", "Cx", quota_window, stale, None, credits)
                self.assertEqual(quota.usage_plan_state(row, NOW), expected)
                self.assertIs(row.window, quota_window)

    def test_plan_state_surplus_below_twenty_at_high_health(self) -> None:
        row = quota.UsageRow("x", "X", window(90, 10, 3_600), False, None)

        self.assertGreater(quota._lane_health(row.window, NOW), 2)
        self.assertEqual(quota.usage_plan_state(row, NOW), "surplus")

    def test_plan_state_surplus_guardrails(self) -> None:
        two_days = 48 * 3_600
        cases = (
            ("no remaining quota", window(100, 0, 3_600), "conserve"),
            (
                "at 3% safety floor near reset is not surplus",
                window(97, 3, 3_600),
                "on_pace",
            ),
            ("below 3% safety floor near reset", window(98, 2, 3_600), "conserve"),
            (
                "above 3% safety floor near reset is surplus",
                window(96, 4, 3_600),
                "surplus",
            ),
            # A long synthetic window keeps health above 2 even past the reset limit.
            (
                "reset just outside 48 hours",
                window(90, 10, two_days + 1, 25 * two_days),
                "conserve",
            ),
            ("below surplus health", window(90, 10, 12 * 3_600), "on_pace"),
            (
                "reset at 48 hours with health exactly 2",
                window(90, 10, two_days, 20 * two_days),
                "surplus",
            ),
            (
                "duration exactly 48 hours",
                window(90, 10, 3_600, two_days),
                "conserve",
            ),
        )
        for label, quota_window, expected in cases:
            with self.subTest(label=label):
                row = quota.UsageRow("x", "X", quota_window, False, None)
                self.assertEqual(quota.usage_plan_state(row, NOW), expected)

    def test_plan_state_conserves_below_planning_health_floor(self) -> None:
        row = quota.UsageRow(
            "x", "X", window(6, 94, 6 * 86_400 + 23 * 3_600), False, None
        )

        self.assertLess(quota._lane_health(row.window, NOW), 0.95)
        self.assertEqual(quota.usage_plan_state(row, NOW), "conserve")

    def test_effective_weekly_floor_boundaries_and_fail_closed(self) -> None:
        cases_20 = (
            ("66h holds full base floor", 66, 20.0),
            ("48h holds full base floor", 48, 20.0),
            ("36h tapers linearly", 36, 15.0),
            ("24h tapers to half", 24, 10.0),
            ("20h tapers linearly", 20, 20.0 * (20 / 48)),
            ("19.7h live Ultra case", 19.7, 20.0 * (19.7 / 48)),
            ("12h tapers to quarter", 12, 5.0),
            ("7.2h hits 3% safety floor", 7.2, 3.0),
            ("6h clamps at 3% safety floor", 6, 3.0),
            ("3h clamps at 3% safety floor", 3, 3.0),
            ("1h clamps at 3% safety floor", 1, 3.0),
        )
        for label, hours, expected in cases_20:
            with self.subTest(base=20, label=label):
                actual = quota.effective_weekly_floor(20, NOW + int(hours * 3_600), NOW)
                self.assertAlmostEqual(actual, expected, places=6)
                self.assertGreaterEqual(actual, 3.0)

        cases_25 = (
            ("66h holds full 25% floor", 66, 25.0),
            ("48h holds full 25% floor", 48, 25.0),
            ("24h tapers to 12.5%", 24, 12.5),
            ("19.7h tapers linearly", 19.7, 25.0 * (19.7 / 48)),
            ("6h tapers to 3.125%", 6, 3.125),
            ("5.76h hits 3% safety floor", 5.76, 3.0),
            ("3h clamps at 3% safety floor", 3, 3.0),
            ("1h clamps at 3% safety floor", 1, 3.0),
        )
        for label, hours, expected in cases_25:
            with self.subTest(base=25, label=label):
                actual = quota.effective_weekly_floor(25, NOW + int(hours * 3_600), NOW)
                self.assertAlmostEqual(actual, expected, places=6)
                self.assertGreaterEqual(actual, 3.0)

        # Clamping never raises a base floor smaller than the safety cushion.
        self.assertEqual(quota.effective_weekly_floor(2, NOW + 24 * 3_600, NOW), 2.0)

        for label, bad_reset in (
            ("missing", None),
            ("zero", 0),
            ("negative", -10),
            ("at now", NOW),
            ("past", NOW - 3_600),
            ("bool", True),
            ("string", "2026-12-20T07:15:00Z"),
            ("nan", float("nan")),
            ("inf", float("inf")),
        ):
            with self.subTest(fail_closed=label):
                self.assertEqual(quota.effective_weekly_floor(20, bad_reset, NOW), 20.0)
                self.assertEqual(quota.effective_weekly_floor(25, bad_reset, NOW), 25.0)

    def test_surplus_always_clears_effective_weekly_floor(self) -> None:
        for hours in (48, 36, 24, 19.7, 12, 7.2, 6, 5.76, 3, 2.5, 1):
            seconds_left = int(hours * 3_600)
            for provider in ("antigravity", "codex"):
                for remaining in range(101):
                    row = quota.UsageRow(
                        provider,
                        provider,
                        window(100 - remaining, remaining, seconds_left),
                        False,
                        None,
                    )
                    state = quota.usage_plan_state(row, NOW)
                    if remaining <= 3:
                        self.assertNotEqual(state, "surplus")
                    if state == "surplus":
                        for base in (20, 25):
                            floor = quota.effective_weekly_floor(
                                base, NOW + seconds_left, NOW
                            )
                            self.assertGreater(remaining, floor)

    def test_plan_state_codex_banked_reset_preserves_weekly_floor(self) -> None:
        weekly = window(88, 12, 5 * 86_400)
        banked_20h = quota.CodexResetCredit(NOW + 20 * 3_600)
        row = quota.UsageRow("codex", "Cx", weekly, False, None, (banked_20h,))
        self.assertEqual(quota.usage_plan_state(row, NOW), "conserve")

        # Without banked reset, 12% at 5 days out stays conserved.
        no_credit_row = quota.UsageRow("codex", "Cx", weekly, False, None)
        self.assertEqual(quota.usage_plan_state(no_credit_row, NOW), "conserve")

        # Below 3% safety floor stays conserved even with an imminent banked reset.
        low_row = quota.UsageRow(
            "codex",
            "Cx",
            window(98, 2, 5 * 86_400),
            False,
            None,
            (quota.CodexResetCredit(NOW + 3_600),),
        )
        self.assertEqual(quota.usage_plan_state(low_row, NOW), "conserve")

        # Zero remaining never clears even with an imminent banked reset.
        zero_row = quota.UsageRow(
            "codex",
            "Cx",
            window(100, 0, 5 * 86_400),
            False,
            None,
            (quota.CodexResetCredit(NOW + 3_600),),
        )
        self.assertEqual(quota.usage_plan_state(zero_row, NOW), "conserve")

    def test_plan_state_antigravity_weekly_reserve_floor(self) -> None:
        cases = (
            ("21% behind linear pace mid-week", window(79, 21, 4 * 86_400), "on_pace"),
            ("20% at reserve floor at 66h", window(80, 20, 66 * 3_600), "conserve"),
            ("20% at reserve floor at 48h", window(80, 20, 48 * 3_600), "conserve"),
            (
                "19% below reserve floor mid-week",
                window(81, 19, 4 * 86_400),
                "conserve",
            ),
            ("7% clears 6.98% floor", window(93, 7, 60_320), "on_pace"),
            ("8% clears 6.98% floor", window(92, 8, 60_320), "on_pace"),
            ("11% above tapered floor at 24h", window(89, 11, 24 * 3_600), "on_pace"),
            ("10% at tapered floor at 24h", window(90, 10, 24 * 3_600), "conserve"),
            (
                "12% above tapered floor at 19.7h",
                window(88, 12, int(19.7 * 3_600)),
                "on_pace",
            ),
            (
                "8% below tapered floor at 19.7h",
                window(92, 8, int(19.7 * 3_600)),
                "conserve",
            ),
            ("4% above 3% safety floor at 6h", window(96, 4, 6 * 3_600), "on_pace"),
            ("3% at 3% safety floor at 6h", window(97, 3, 6 * 3_600), "conserve"),
            ("4% surplus above 3% floor at 3h", window(96, 4, 3 * 3_600), "surplus"),
            ("3% at 3% safety floor at 3h", window(97, 3, 3 * 3_600), "conserve"),
            ("4% surplus at 2.5h wins", window(96, 4, int(2.5 * 3_600)), "surplus"),
            (
                "3% at 2.5h stays conserved at 3% safety floor",
                window(97, 3, int(2.5 * 3_600)),
                "conserve",
            ),
            ("4% surplus at 1h wins", window(96, 4, 3_600), "surplus"),
            ("3% at 1h stays conserved", window(97, 3, 3_600), "conserve"),
            ("1% at 1h stays conserved", window(99, 1, 3_600), "conserve"),
            ("0% always conserved at 1h", window(100, 0, 3_600), "conserve"),
            ("20% surplus takes precedence", window(80, 20, 12 * 3_600), "surplus"),
            ("6% surplus near reset wins", window(94, 6, 4 * 3_600), "surplus"),
        )
        for label, quota_window, expected in cases:
            with self.subTest(label=label):
                row = quota.UsageRow("antigravity", "Ag", quota_window, False, None)
                self.assertEqual(quota.usage_plan_state(row, NOW), expected)

    def test_plan_state_antigravity_reserve_floor_does_not_apply_to_other_rows(
        self,
    ) -> None:
        cases = (
            ("codex", window(33, 67, int(5.84 * 86_400)), "conserve"),
            ("antigravity_claude", window(33, 67, int(5.84 * 86_400)), "conserve"),
            ("antigravity_claude", window(76, 24, 24 * 3_600), "on_pace"),
            ("antigravity", window(50, 50, 4 * 3_600, 18_000), "conserve"),
            ("antigravity", window(76, 24, 3_600, 18_000), "on_pace"),
            ("antigravity", window(76, 24, 3_600, 48 * 3_600), "on_pace"),
        )
        for name, quota_window, expected in cases:
            with self.subTest(provider=name, window=quota_window):
                row = quota.UsageRow(name, name, quota_window, False, None)
                self.assertEqual(quota.usage_plan_state(row, NOW), expected)

    def test_plan_state_tolerates_rounded_weekly_boundary(self) -> None:
        row = quota.UsageRow(
            "codex",
            "Cx",
            window(1, 99, 6 * 86_400 + 23 * 3_600),
            False,
            None,
        )

        self.assertLess(quota._lane_health(row.window, NOW), 1)
        self.assertGreaterEqual(
            quota._lane_health(row.window, NOW), quota.PLANNING_HEALTH_FLOOR
        )
        self.assertEqual(quota.usage_plan_state(row, NOW), "on_pace")

    def test_plan_state_on_pace_outside_surplus_window(self) -> None:
        row = quota.UsageRow("x", "X", window(20, 80, 4 * 86_400), False, None)

        self.assertEqual(quota.usage_plan_state(row, NOW), "on_pace")

    def test_plan_state_weekly_surplus_within_forty_eight_hours(self) -> None:
        row = quota.UsageRow("x", "X", window(50, 50, 24 * 3_600), False, None)

        self.assertEqual(quota.usage_plan_state(row, NOW), "surplus")

    def test_plan_state_five_hour_window_is_never_surplus(self) -> None:
        row = quota.UsageRow(
            "glm",
            "Gl",
            window(0, 100, 3_600, quota.GLM_WINDOW_SECONDS),
            False,
            None,
        )

        self.assertEqual(quota.usage_plan_state(row, NOW), "on_pace")

    def test_planned_plain_rows_include_states_and_error_detail(self) -> None:
        self.stub_refresh("grok", None, error="helper failed")
        self.stub_refresh("kimi", KIMI_OK, error="cached fallback", stale=True)

        code, out = self.run_usage(["--plan"])

        self.assertEqual(code, 0)
        self.assertIn("Codex weekly (Cx) 75% · 2d0h [surplus]", out)
        self.assertIn("GLM 5h (Gl) 50% · 2h [on_pace]", out)
        self.assertIn("Grok weekly (Gk) n/a [unknown] (helper failed)", out)
        self.assertIn("Kimi coding (Km) 80%~ · 4d0h [unknown] (cached fallback)", out)
        self.assertEqual(out.count("(cached fallback)"), 1)
        self.assertTrue(
            out.rstrip().endswith(
                "surplus Codex weekly (Cx): work down the ready, verifiable job list; "
                "do not create work for quota alone"
            )
        )

    def test_plan_recommendation_precedence_and_all_summary_branches(self) -> None:
        def row(label, state_window, stale=False):
            return quota.UsageRow(label.lower(), label, state_window, stale, None)

        surplus = row("S", window(50, 50, 24 * 3_600))
        on_pace = row("O", window(20, 80, 4 * 86_400))
        conserve = row("C", window(50, 50, 6 * 86_400))
        unknown = row("U", None)

        self.assertEqual(
            quota._usage_recommendation([conserve, surplus, on_pace], NOW),
            "surplus S: work down the ready, verifiable job list; "
            "do not create work for quota alone",
        )
        self.assertEqual(
            quota._usage_recommendation([conserve, on_pace], NOW),
            "no expiring surplus; route ready work normally; do not pull work "
            "forward for quota alone",
        )
        self.assertEqual(
            quota._usage_recommendation([unknown, conserve], NOW),
            "conserve available capacity; start no new quota-driven work",
        )
        self.assertEqual(
            quota._usage_recommendation([unknown], NOW),
            "quota state unavailable; do not make a quota-driven decision",
        )

    def test_planned_json_adds_states_and_recommendation(self) -> None:
        code, out = self.run_usage(["--json", "--plan"])

        self.assertEqual(code, 0)
        payload = json.loads(out)
        self.assertEqual(payload["providers"]["codex"]["state"], "surplus")
        self.assertEqual(payload["providers"]["glm"]["state"], "on_pace")
        self.assertEqual(
            payload["recommendation"],
            "surplus Codex weekly (Cx): work down the ready, verifiable job list; "
            "do not create work for quota alone",
        )

    def test_plan_marks_follow_time_to_reset_and_the_limiting_window(self):
        self.stub_refresh(
            "codex", quota.CodexUsage(window(90, 10, 63 * 3600), NOW, "pro")
        )
        for seconds, session_left, expected in (
            (60_312, 80, "7% · 16h [on_pace]"),
            (17 * 3600, 80, "7%! · 17h [conserve]"),
            (60_312, 5, "7% · 16h · 5h 5%! (1h) [conserve]"),
            (60_312, 0, "7% · 16h · 5h 0%!! (1h) [conserve]"),
        ):
            with self.subTest(seconds=seconds, session_left=session_left):
                weekly = window(93, 7, seconds)
                session = window(100 - session_left, session_left, 3600, 18_000)
                self.stub_refresh(
                    "antigravity",
                    quota.AntigravityUsage(
                        weekly, NOW, gemini_weekly=weekly, gemini_session=session
                    ),
                )
                _, report = self.run_usage(["--plan"])
                self.assertIn(
                    "Antigravity Gemini (Ag) " + expected, report.splitlines()
                )
                self.assertIn(
                    "Codex weekly (Cx) 10%! · 2d15h [conserve]", report.splitlines()
                )
                _, encoded = self.run_usage(["--plan", "--json"])
                row = json.loads(encoded)["providers"]["antigravity"]
                self.assertIn(f"[{row['state']}]", expected)
        _, raw = self.run_usage(["--providers", "antigravity"])
        self.assertIn("7%!!", raw)  # unplanned gauge retains its fixed thresholds

    def test_planned_claude_weekly_surplus_at_nine_percent(self) -> None:
        reset_delta = 2 * 3_600 + 60
        claude = quota.ClaudeUsage(window(91, 9, reset_delta), None, None, NOW)
        self.stub_refresh("claude", claude)

        code, plain = self.run_usage(["--plan"])

        self.assertEqual(code, 0)
        self.assertIn("Claude weekly (Cl) 9% · 2h [surplus]", plain.splitlines())

        code, encoded = self.run_usage(["--json", "--plan"])

        self.assertEqual(code, 0)
        self.assertEqual(
            json.loads(encoded)["providers"]["claude"],
            {
                "remaining_percent": 9,
                "resets_at": NOW + reset_delta,
                "stale": False,
                "error": None,
                "state": "surplus",
            },
        )

    def test_main_dispatches_usage_flags_past_ag_parser(self) -> None:
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            code = quota.main(["ag", "usage", "--json"])

        self.assertEqual(code, 0)
        payload = json.loads(stdout.getvalue())
        self.assertEqual(payload["providers"]["grok"]["remaining_percent"], 30)

    def test_main_usage_help_and_invalid_flag(self) -> None:
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            help_code = quota.main(["ag", "usage", "--help"])
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            bad_code = quota.main(["ag", "usage", "--bogus"])

        self.assertEqual(help_code, 0)
        self.assertIn("--refresh", stdout.getvalue())
        self.assertIn("--plan", stdout.getvalue())
        self.assertIn("on_pace", stdout.getvalue())
        self.assertIn("Capacity is not demand", stdout.getvalue())
        self.assertEqual(bad_code, 2)

    def test_existing_ag_parser_still_offers_picker(self) -> None:
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            code = quota.main(["ag", "--help"])

        self.assertEqual(code, 0)
        self.assertIn("--classified", stdout.getvalue())
        self.assertIn("ag usage", stdout.getvalue())


class ScopedUsageTests(HermeticUsageTests):
    def test_scope_skips_all_excluded_provider_work(self) -> None:
        self.stub_refresh("antigravity", ANTIGRAVITY_CLAUDE)
        credit = quota.CodexResetCredit(NOW + 3_600)
        self.stub_refresh(
            "codex", quota.CodexUsage(CODEX_OK.weekly, NOW, "pro", (credit,))
        )
        resolve = quota._provider_usage_module

        def resolve_selected(name):
            self.assertEqual(name, "antigravity_usage")
            return resolve(name)

        excluded = [
            (quota, "_grok_login_exists"),
            (quota.glm_usage, "key_available"),
            (quota.kimi_usage, "key_available"),
            (quota.cursor_usage, "key_available"),
            (quota, "_load_attempt"),
            (Path, "home"),
            (Path, "stat"),
            (Path, "open"),
            (quota.os, "open"),
            (quota.subprocess, "Popen"),
        ]
        for provider in ("grok", "glm", "kimi", "cursor"):
            excluded.extend(
                (quota, name)
                for name in (
                    f"_refresh_{provider}",
                    f"query_{provider}",
                    f"load_{provider}_cache",
                )
            )
        keys = ["antigravity", "antigravity_claude", "claude", "codex"]
        with contextlib.ExitStack() as stack:
            resolver = stack.enter_context(
                mock.patch.object(
                    quota, "_provider_usage_module", side_effect=resolve_selected
                )
            )
            spies = [
                stack.enter_context(
                    mock.patch.object(obj, name, side_effect=AssertionError(name))
                )
                for obj, name in excluded
            ]
            first = self.run_usage(["--json", "--providers", *keys])
            second = self.run_usage(
                ["--json", "--refresh", "--providers", *reversed(keys), *keys]
            )

        self.assertEqual(first, second)
        code, out = first
        self.assertEqual(code, 0)
        payload = json.loads(out)
        self.assertEqual(set(payload), {"providers"})
        self.assertEqual(set(payload["providers"]), set(keys))
        codex = payload["providers"]["codex"]
        self.assertEqual(codex["available_reset_credits"], 1)
        self.assertEqual(codex["next_reset_credit_expires_at"], credit.expires_at)
        self.assertEqual(codex["reset_credits"][0]["expires_at"], credit.expires_at)
        for provider in ("codex", "claude", "antigravity"):
            self.assertEqual(self.calls[provider], [False, True])
        self.assertEqual(resolver.call_args_list, [mock.call("antigravity_usage")] * 2)
        for spy in spies:
            spy.assert_not_called()

    def test_antigravity_rows_are_independently_selectable(self) -> None:
        third_party_only = quota.AntigravityUsage(
            None, NOW, ANTIGRAVITY_CLAUDE.third_party
        )
        cases = (
            (ANTIGRAVITY_CLAUDE, {"antigravity": 90}, 0),
            (ANTIGRAVITY_CLAUDE, {"antigravity_claude": 60}, 0),
            (third_party_only, {"antigravity_claude": 60}, 0),
            (ANTIGRAVITY_CLAUDE, {"antigravity": 90, "antigravity_claude": 60}, 0),
            (ANTIGRAVITY_OK, {"antigravity_claude": None}, 1),
        )
        for usage, expected, status in cases:
            with self.subTest(usage=usage, expected=expected):
                self.calls["antigravity"].clear()
                self.stub_refresh("antigravity", usage)
                with mock.patch.object(
                    quota.antigravity_usage, "probe_available", return_value=True
                ) as probe:
                    code, out = self.run_usage(["--json", "--providers", *expected])

                self.assertEqual(code, status)
                self.assertEqual(
                    {
                        name: row["remaining_percent"]
                        for name, row in json.loads(out)["providers"].items()
                    },
                    expected,
                )
                probe.assert_called_once_with()
                self.assertEqual(self.calls["antigravity"], [False])
        for name, calls in self.calls.items():
            if name != "antigravity":
                self.assertEqual(calls, [], name)

    def test_scope_preserves_evidence_and_uses_only_selected_rows_for_status(
        self,
    ) -> None:
        exhausted = quota.AntigravityUsage(None, NOW, window(100, 0, -1, 18_000))
        self.stub_refresh("antigravity", exhausted, error="cached fallback", stale=True)
        self.stub_refresh("claude", None, error="Claude offline")
        argv = ["--json", "--providers", "antigravity_claude", "claude"]

        code, out = self.run_usage(argv)
        self.assertEqual(code, 0)
        expected = {
            "antigravity_claude": {
                "remaining_percent": 0,
                "resets_at": NOW - 1,
                "stale": True,
                "error": "cached fallback",
            },
            "claude": {
                "remaining_percent": None,
                "resets_at": None,
                "stale": False,
                "error": "Claude offline",
            },
        }
        self.assertEqual(json.loads(out), {"providers": expected})

        self.stub_refresh("antigravity", None, error="Antigravity offline")
        code, out = self.run_usage(argv)
        self.assertEqual(code, 1)
        expected["antigravity_claude"] = {
            "remaining_percent": None,
            "resets_at": None,
            "stale": False,
            "error": "Antigravity offline",
        }
        self.assertEqual(json.loads(out), {"providers": expected})
        self.assertEqual(self.calls["codex"], [])

    def test_invalid_scope_is_rejected_before_runtime(self) -> None:
        cases = (
            (["--providers"], "expected at least one argument"),
            (["--providers", ""], "invalid choice"),
            (["--providers", "codex", "gemini_app"], "invalid choice"),
            (["--plan", "--providers", "codex"], "not allowed with argument --plan"),
        )
        with mock.patch.object(quota, "_run_usage", side_effect=AssertionError) as run:
            for argv, diagnostic in cases:
                with self.subTest(argv=argv):
                    stderr = io.StringIO()
                    with contextlib.redirect_stderr(stderr):
                        self.assertEqual(self.run_usage(argv), (2, ""))
                    self.assertIn(diagnostic, stderr.getvalue())

        run.assert_not_called()

    def test_unfiltered_usage_reads_every_provider_source(self) -> None:
        self.stub_refresh("antigravity", ANTIGRAVITY_CLAUDE)

        code, out = self.run_usage(["--json"])

        self.assertEqual(code, 0)
        payload = json.loads(out)
        self.assertEqual(set(payload["providers"]), {*self.calls, "antigravity_claude"})
        self.assertNotIn("gemini_app", payload)
        self.assertEqual(self.calls, {name: [False] for name in self.calls})

    def test_collect_usage_refreshes_providers_concurrently_and_preserves_order(
        self,
    ) -> None:
        barrier = threading.Barrier(7, timeout=2.0)
        cursor_done = threading.Event()
        usages = {
            "codex": CODEX_OK,
            "claude": CLAUDE_OK,
            "glm": GLM_OK,
            "antigravity": ANTIGRAVITY_CLAUDE,
            "kimi": KIMI_OK,
            "cursor": CURSOR_OK,
        }

        def make_reader(provider_name: str):
            def _reader(force, cache_path, now, command):
                self.calls[provider_name].append(force)
                barrier.wait()
                if provider_name == "grok":
                    raise RuntimeError("boom")
                if provider_name == "codex":
                    self.assertTrue(cursor_done.wait(timeout=2.0))
                if provider_name == "cursor":
                    cursor_done.set()
                return usages[provider_name], False, None

            return _reader

        for name in ("codex", "claude", "grok", "glm", "antigravity", "kimi", "cursor"):
            patcher = mock.patch.object(quota, f"_refresh_{name}", make_reader(name))
            patcher.start()
            self.addCleanup(patcher.stop)

        rows = quota.collect_usage(True, Path(self.tmp.name), NOW)

        self.assertEqual(
            [row.name for row in rows],
            [
                "codex",
                "claude",
                "grok",
                "glm",
                "antigravity",
                "antigravity_claude",
                "kimi",
                "cursor",
            ],
        )
        by_name = {row.name: row for row in rows}
        self.assertIsNone(by_name["grok"].window)
        self.assertFalse(by_name["grok"].stale)
        self.assertEqual(by_name["grok"].error, "RuntimeError")
        self.assertEqual(by_name["codex"].window, CODEX_OK.weekly)
        self.assertEqual(
            by_name["antigravity_claude"].window, ANTIGRAVITY_CLAUDE.third_party
        )
        self.assertEqual(by_name["cursor"].window, CURSOR_OK.monthly)


class ConcurrentUsageRefreshTests(unittest.TestCase):
    """Exercise real per-provider locks, caches, and backoff under concurrent reads."""

    def test_concurrent_real_caches_preserve_locks_and_backoff(self) -> None:
        barrier = threading.Barrier(3, timeout=2.0)
        cached_claude = quota.ClaudeUsage(
            window(15, 85, 5 * 86_400), None, None, NOW - 2_000
        )

        def query_codex_concurrent(*, now, codex_bin):
            barrier.wait()
            return CODEX_OK

        def query_claude_concurrent(*, now, claude_command):
            barrier.wait()
            raise quota.QuotaError("Claude offline")

        def query_glm_concurrent(*, now, glm_command):
            barrier.wait()
            return GLM_OK

        with tempfile.TemporaryDirectory() as directory:
            state_dir = Path(directory)
            quota.save_claude_cache(
                state_dir / quota.CLAUDE_CACHE_FILENAME, cached_claude
            )
            with (
                # Keep local quota policy out of this synthetic refresh scenario.
                mock.patch.object(Path, "home", return_value=state_dir),
                mock.patch.object(quota.glm_usage, "key_available", return_value=True),
                mock.patch.object(
                    quota, "query_codex", side_effect=query_codex_concurrent
                ) as codex_mock,
                mock.patch.object(
                    quota, "query_claude", side_effect=query_claude_concurrent
                ) as claude_mock,
                mock.patch.object(
                    quota, "query_glm", side_effect=query_glm_concurrent
                ) as glm_mock,
            ):
                rows = quota.collect_usage(
                    True, state_dir, NOW, providers={"codex", "claude", "glm"}
                )
                self.assertEqual([row.name for row in rows], ["codex", "claude", "glm"])
                self.assertEqual(rows[0].window, CODEX_OK.weekly)
                self.assertFalse(rows[0].stale)
                self.assertIsNone(rows[0].error)
                self.assertEqual(rows[1].window, cached_claude.weekly)
                self.assertTrue(rows[1].stale)
                self.assertEqual(rows[1].error, "Claude offline")
                self.assertEqual(rows[2].window, GLM_OK.five_hour)
                self.assertFalse(rows[2].stale)
                self.assertIsNone(rows[2].error)

                codex_mock.reset_mock()
                claude_mock.reset_mock()
                glm_mock.reset_mock()
                follow_up = quota.collect_usage(
                    False,
                    state_dir,
                    NOW + 60,
                    providers={"codex", "claude", "glm"},
                )

        codex_mock.assert_not_called()
        claude_mock.assert_not_called()
        glm_mock.assert_not_called()
        self.assertEqual([row.name for row in follow_up], ["codex", "claude", "glm"])
        self.assertEqual(follow_up[0].window, CODEX_OK.weekly)
        self.assertFalse(follow_up[0].stale)
        self.assertEqual(follow_up[1].window, cached_claude.weekly)
        self.assertTrue(follow_up[1].stale)
        self.assertIsNone(follow_up[1].error)
        self.assertEqual(follow_up[2].window, GLM_OK.five_hour)
        self.assertFalse(follow_up[2].stale)


MAIN_PROFILE = ".demo-north"
OTHER_PROFILE = ".demo-south"
WEEK = quota.ROUTE_WINDOW_SECONDS
# Observed at NOW with half a week left: an exactly representable 50.0 percent.
HALF_WEEK_RESET = NOW + WEEK // 2
# A JSON integer too large for a float (float() raises OverflowError).
OVERSIZED_INT = int("1" * 401)


def pace_cache(utilization, observed_at, resets_at):
    return {"utilization": utilization, "resets_at": resets_at}


class ClaudeMainPaceTests(HermeticUsageTests):
    """``--plan`` adds the main Claude account's weekly pace, read-only."""

    def setUp(self) -> None:
        super().setUp()
        self.state = Path(self.tmp.name) / "state"
        self.state.mkdir()
        self.enterContext(
            mock.patch.dict(os.environ, {"HERDR_PLUGIN_STATE_DIR": str(self.state)})
        )
        self.profile = self.state / "profiles" / MAIN_PROFILE
        self.reporting = self.home / ".config/herdr-model-lanes/reporting.json"
        self.reporting.parent.mkdir(parents=True)
        self.write_json(self.reporting, {"claude_cache_profile": MAIN_PROFILE})

    def seed(
        self,
        *,
        overall=None,
        fable=None,
        observed_at=NOW,
        resets_at=None,
        profile_dir=None,
        scope="Fable",
        raw_overall=None,
        raw_fable=None,
        clear=False,
    ) -> Path:
        """Write native-shaped caches; ``None`` leaves a side unwritten."""
        if resets_at is None:
            resets_at = observed_at + WEEK // 2
        target = self.profile if profile_dir is None else profile_dir
        target.mkdir(parents=True, exist_ok=True)
        statusline = target / "claude-statusline.json"
        scoped = target / "claude-scoped-limit.json"
        if clear:
            for path in (statusline, scoped):
                path.unlink(missing_ok=True)
        if raw_overall is not None:
            self.write_json(statusline, raw_overall)
        elif overall is not None:
            self.write_json(
                statusline,
                {
                    "captured_at": observed_at,
                    "seven_day": pace_cache(overall, observed_at, resets_at),
                },
            )
        if raw_fable is not None:
            self.write_json(scoped, raw_fable)
        elif fable is not None:
            self.write_json(
                scoped,
                {
                    "scope": scope,
                    "fetched_at": observed_at,
                    "utilization": fable,
                    "resets_at": resets_at,
                },
            )
        return target

    @staticmethod
    def write_json(path: Path, payload) -> None:
        path.write_text(json.dumps(payload), encoding="utf-8")

    def run_plan(self, *argv):
        code, out = self.run_usage(["--plan", *argv])
        self.assertEqual(code, 0)
        return out

    def pace_json(self, *argv) -> dict:
        return json.loads(self.run_plan("--json", *argv))["claude_main_pace"]

    def assert_pace_line(self, out: str, overall: str, fable: str) -> None:
        self.assertIn(f"Main Claude weekly pace: overall {overall}; Fable {fable}", out)

    # -- valid readings -------------------------------------------------

    def test_both_caches_valid_text_and_json(self) -> None:
        self.seed(overall=60, fable=30)

        out = self.run_plan()

        self.assert_pace_line(
            out, "60% used, pace +10.0 pts", "30% used, pace -20.0 pts"
        )
        # The pace summary sits between the provider rows and the recommendation.
        self.assertLess(
            out.index("Cursor monthly (Cu)"), out.index("Main Claude weekly")
        )
        self.assertTrue(out.splitlines()[-2].startswith("Main Claude weekly pace:"))
        self.assertTrue(
            out.rstrip().endswith(
                "surplus Codex weekly (Cx): work down the ready, verifiable job list; "
                "do not create work for quota alone"
            )
        )
        self.assertNotIn("free", out.lower())
        # High overall use with room left on Fable stays telemetry only: no
        # crowding warning about safe spendable Fable.
        self.assertNotIn("safe spendable Fable", out)

        pace = self.pace_json()

        self.assertEqual(set(pace), {"overall", "fable", "overall_ahead_of_fable"})
        self.assertEqual(
            pace["overall"],
            {
                "utilization": 60.0,
                "elapsed_percent": 50.0,
                "pace_points": 10.0,
                "observed_at": NOW,
                "resets_at": HALF_WEEK_RESET,
            },
        )
        self.assertEqual(pace["fable"]["pace_points"], -20.0)
        self.assertIs(pace["overall_ahead_of_fable"], True)

    def test_high_overall_and_low_fable_pace_is_telemetry_only(self) -> None:
        resets_at = NOW + WEEK // 4  # 75% of the week elapsed.
        for overall, fable in ((82, 54), (95, 54), (97, 30)):
            with self.subTest(overall=overall, fable=fable):
                self.seed(overall=overall, fable=fable, resets_at=resets_at)
                pace = quota.read_claude_main_pace(self.state, NOW)

                self.assertIs(pace.comparable, True)
                self.assertIs(pace.overall_ahead_of_fable, True)
                self.assertEqual(
                    quota._claude_main_pace_lines(pace),
                    [
                        (
                            f"Main Claude weekly pace: overall {overall}% used, "
                            f"pace {overall - 75:+.1f} pts; Fable {fable}% used, "
                            f"pace {fable - 75:+.1f} pts"
                        ),
                    ],
                )
                self.assertEqual(
                    set(quota._claude_main_pace_payload(pace)),
                    {"overall", "fable", "overall_ahead_of_fable"},
                )

    def test_elapsed_percent_is_measured_at_observation_not_now(self) -> None:
        # Observed an hour ago with exactly half the week elapsed then. Measuring
        # at ``now`` instead would give 50.0 + 3600 / WEEK * 100 percent.
        observed = NOW - 3_600
        self.seed(
            overall=50,
            fable=50,
            observed_at=observed,
            resets_at=observed + WEEK // 2,
        )

        pace = self.pace_json()

        self.assertEqual(pace["overall"]["elapsed_percent"], 50.0)
        self.assertEqual(pace["overall"]["pace_points"], 0.0)
        self.assertEqual(pace["fable"]["pace_points"], 0.0)
        self.assertIs(pace["overall_ahead_of_fable"], False)

    def test_each_side_is_independently_useful(self) -> None:
        self.seed(overall=40)

        self.assert_pace_line(self.run_plan(), "40% used, pace -10.0 pts", "n/a")
        pace = self.pace_json()
        self.assertIsNotNone(pace["overall"])
        self.assertIsNone(pace["fable"])
        self.assertIsNone(pace["overall_ahead_of_fable"])
        self.assertFalse(quota.read_claude_main_pace(self.state, NOW).comparable)

        self.seed(fable=20, clear=True)

        out = self.run_plan()
        self.assert_pace_line(out, "n/a", "20% used, pace -30.0 pts")
        self.assertNotIn("ahead of Fable", out)
        pace = self.pace_json()
        self.assertIsNone(pace["overall"])
        self.assertEqual(pace["fable"]["utilization"], 20.0)
        self.assertIsNone(pace["overall_ahead_of_fable"])
        self.assertFalse(quota.read_claude_main_pace(self.state, NOW).comparable)

    def test_equal_utilization_is_not_ahead(self) -> None:
        self.seed(overall=50, fable=50)

        out = self.run_plan()

        self.assert_pace_line(out, "50% used, pace +0.0 pts", "50% used, pace +0.0 pts")
        self.assertNotIn("ahead of Fable", out)
        self.assertIs(self.pace_json()["overall_ahead_of_fable"], False)

    def test_reset_mismatch_keeps_both_sides_but_no_comparison(self) -> None:
        self.seed(overall=60, fable=30, resets_at=NOW + WEEK // 2)
        self.seed(
            raw_fable={
                "scope": "Fable",
                "fetched_at": NOW - 60,
                "utilization": 30,
                "resets_at": NOW + WEEK // 2 + 1,
            }
        )

        pace = self.pace_json()

        self.assertIsNotNone(pace["overall"])
        self.assertIsNotNone(pace["fable"])
        self.assertIsNone(pace["overall_ahead_of_fable"])
        self.assertFalse(quota.read_claude_main_pace(self.state, NOW).comparable)
        out = self.run_plan()
        self.assertIn("Main Claude weekly pace:", out)
        self.assertNotIn("ahead of Fable", out)

    def test_utilization_comparison_uses_unrounded_values(self) -> None:
        self.seed(overall=35.0000001, fable=35)

        self.assert_pace_line(
            self.run_plan(), "35% used, pace -15.0 pts", "35% used, pace -15.0 pts"
        )
        self.assertIs(self.pace_json()["overall_ahead_of_fable"], True)

    # -- profile binding --------------------------------------------------

    def test_ignores_caller_profile_env_and_root_caches(self) -> None:
        self.seed(overall=60, fable=30)
        self.seed(overall=99, fable=99, profile_dir=self.state)
        other = self.seed(
            overall=11,
            fable=11,
            profile_dir=self.state / "profiles" / OTHER_PROFILE,
        )
        self.assertIsNotNone(other)

        with mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(other)}):
            pace = self.pace_json()

        self.assertEqual(pace["overall"]["utilization"], 60.0)
        self.assertEqual(pace["fable"]["utilization"], 30.0)

    def test_configured_profile_switches_pace_and_anomaly_together(self) -> None:
        for name, utilization in ((MAIN_PROFILE, 31), (OTHER_PROFILE, 62)):
            directory = self.state / "profiles" / name
            self.seed(overall=utilization, fable=20, profile_dir=directory)
            snapshot = self.anomaly_snapshot(observed_delta_pct=utilization)
            self.write_json(
                directory / "fable-reconcile.json", {"last_anomaly": snapshot}
            )

        for name, utilization in ((MAIN_PROFILE, 31), (OTHER_PROFILE, 62)):
            with self.subTest(name=name):
                self.write_json(self.reporting, {"claude_cache_profile": name})
                encoded = self.run_plan("--json")
                payload = json.loads(encoded)
                self.assertEqual(
                    payload["claude_main_pace"]["overall"]["utilization"], utilization
                )
                self.assertEqual(
                    payload["fable_anomaly"]["observed_delta_pct"], utilization
                )
                self.assertNotIn(name, encoded)

    def test_unavailable_home_disables_pace_and_anomaly(self) -> None:
        self.seed(overall=60, fable=30)
        self.write_json(
            self.profile / "fable-reconcile.json",
            {"last_anomaly": self.anomaly_snapshot()},
        )
        with mock.patch.object(Path, "home", side_effect=RuntimeError):
            self.assertEqual(
                quota.read_claude_main_pace(self.state, NOW),
                quota.ClaudeMainPace(None, None),
            )
            self.assertIsNone(quota.read_fable_anomaly(self.state, NOW))

    def test_direct_main_profile_state_dir_is_used(self) -> None:
        self.seed(overall=60, fable=30)
        direct = self.profile

        with mock.patch.dict(os.environ, {"HERDR_PLUGIN_STATE_DIR": str(direct)}):
            pace = self.pace_json()

        self.assertEqual(pace["overall"]["utilization"], 60.0)
        self.assertEqual(pace["fable"]["utilization"], 30.0)

    def test_other_direct_profile_state_dirs_are_unavailable(self) -> None:
        self.seed(overall=60, fable=30)
        self.seed(
            overall=60,
            fable=30,
            profile_dir=self.state / "profiles" / OTHER_PROFILE,
        )
        self.seed(overall=60, fable=30, profile_dir=self.state / "profile-abc123")

        for direct in (
            self.state / "profiles" / OTHER_PROFILE,
            self.state / "profile-abc123",
            self.state / "profiles",
        ):
            with (
                self.subTest(direct=direct),
                mock.patch.dict(os.environ, {"HERDR_PLUGIN_STATE_DIR": str(direct)}),
            ):
                pace = self.pace_json()

                self.assertIsNone(pace["overall"])
                self.assertIsNone(pace["fable"])
                self.assert_pace_line(self.run_plan(), "n/a", "n/a")

    def test_no_fallback_when_profile_dir_missing(self) -> None:
        self.seed(overall=60, fable=30, profile_dir=self.state)

        pace = self.pace_json()

        self.assertEqual(
            pace,
            {
                "overall": None,
                "fable": None,
                "overall_ahead_of_fable": None,
            },
        )
        self.assert_pace_line(self.run_plan(), "n/a", "n/a")

    def test_symlinked_profiles_profile_and_cache_entries_are_refused(self) -> None:
        other = self.state / "elsewhere" / MAIN_PROFILE
        statusline = self.profile / "claude-statusline.json"
        scoped = self.profile / "claude-scoped-limit.json"
        variants = {
            "profiles_dir": (False, False),
            "profile_dir": (False, False),
            "statusline_file": (False, True),
            "scoped_file": (True, False),
        }
        for label, (expect_overall, expect_fable) in variants.items():
            with self.subTest(label=label):
                shutil.rmtree(self.state)
                self.state.mkdir()
                # A decoy holding valid caches behind the planted link, plus
                # root-level caches that must never serve as a fallback.
                self.seed(overall=60, fable=30, profile_dir=other)
                self.seed(overall=60, fable=30, profile_dir=self.state)
                if label == "profiles_dir":
                    os.symlink(self.state / "elsewhere", self.state / "profiles")
                elif label == "profile_dir":
                    self.profile.parent.mkdir()
                    os.symlink(other, self.profile)
                else:
                    self.seed(fable=30) if label == "statusline_file" else self.seed(
                        overall=60
                    )
                    target = statusline if label == "statusline_file" else scoped
                    target.unlink(missing_ok=True)
                    os.symlink(other / target.name, target)

                pace = self.pace_json()

                self.assertEqual(pace["overall"] is not None, expect_overall, label)
                self.assertEqual(pace["fable"] is not None, expect_fable, label)
                self.assertIsNone(pace["overall_ahead_of_fable"], label)

    def test_symlinked_direct_main_profile_state_dir_is_refused(self) -> None:
        self.seed(overall=60, fable=30)
        link = self.state / "link"
        os.symlink(self.state / "profiles", link)

        with mock.patch.dict(
            os.environ, {"HERDR_PLUGIN_STATE_DIR": str(link / MAIN_PROFILE)}
        ):
            pace = self.pace_json()

        self.assertIsNone(pace["overall"])

    def test_nonregular_cache_files_are_refused_without_hanging(self) -> None:
        self.seed(overall=60, fable=30)
        os.unlink(self.profile / "claude-statusline.json")
        os.mkfifo(self.profile / "claude-statusline.json")
        signal.alarm(5)
        self.addCleanup(signal.alarm, 0)

        pace = self.pace_json()

        signal.alarm(0)
        self.assertIsNone(pace["overall"])
        self.assertIsNotNone(pace["fable"])

    # -- validation --------------------------------------------------------

    def invalid_overall_documents(self) -> dict:
        valid = pace_cache(60, NOW - 60, HALF_WEEK_RESET)
        cases: dict = {
            "not_json": b"{not json",
            "invalid_utf8": b"\xff\xfe\x00",
            "not_object": b"[]",
            "no_captured_at": {"seven_day": valid},
            "no_seven_day": {"captured_at": NOW - 60},
            "seven_day_not_object": {"captured_at": NOW - 60, "seven_day": 60},
            "no_utilization": {
                "captured_at": NOW - 60,
                "seven_day": {"resets_at": HALF_WEEK_RESET},
            },
            "no_resets": {"captured_at": NOW - 60, "seven_day": {"utilization": 60}},
            "bool_utilization": {
                "captured_at": NOW - 60,
                "seven_day": pace_cache(True, NOW - 60, HALF_WEEK_RESET),
            },
            "bool_captured_at": {"captured_at": True, "seven_day": valid},
            "bool_resets": {
                "captured_at": NOW - 60,
                "seven_day": pace_cache(60, NOW - 60, True),
            },
            "string_utilization": {
                "captured_at": NOW - 60,
                "seven_day": pace_cache("60", NOW - 60, HALF_WEEK_RESET),
            },
            "none_utilization": {
                "captured_at": NOW - 60,
                "seven_day": pace_cache(None, NOW - 60, HALF_WEEK_RESET),
            },
            "fractional_captured_at": {"captured_at": NOW - 60.5, "seven_day": valid},
        }
        for value in (float("nan"), float("inf"), float("-inf"), -0.5, 100.5):
            cases[f"utilization_{value}"] = {
                "captured_at": NOW - 60,
                "seven_day": pace_cache(value, NOW - 60, HALF_WEEK_RESET),
            }
        for value in (float("nan"), float("inf"), float("-inf"), 0, -1):
            cases[f"captured_at_{value}"] = {"captured_at": value, "seven_day": valid}
        for value in (float("nan"), float("inf"), float("-inf"), 0, -1, 1.5):
            cases[f"resets_{value}"] = {
                "captured_at": NOW - 60,
                "seven_day": pace_cache(60, NOW - 60, value),
            }
        stale = NOW - quota.CLAUDE_PACE_MAX_AGE_SECS - 1
        cases["stale"] = {
            "captured_at": stale,
            "seven_day": pace_cache(60, stale, stale + 3 * 86_400),
        }
        too_far_ahead = NOW + quota.CLAUDE_PACE_MAX_AHEAD_SECS + 1
        cases["future_beyond_tolerance"] = {
            "captured_at": too_far_ahead,
            "seven_day": pace_cache(60, too_far_ahead, too_far_ahead + 3 * 86_400),
        }
        cases["reset_already_passed"] = {
            "captured_at": NOW - 60,
            "seven_day": pace_cache(60, NOW - 60, NOW),
        }
        cases["reset_before_observation"] = {
            "captured_at": NOW - 60,
            "seven_day": pace_cache(60, NOW - 60, NOW - 120),
        }
        cases["reset_beyond_seven_days"] = {
            "captured_at": NOW - 60,
            "seven_day": pace_cache(60, NOW - 60, NOW - 60 + WEEK + 1),
        }
        # JSON integers too large for a float: math.isfinite/float() overflow.
        huge = OVERSIZED_INT
        for field in ("utilization", "resets_at"):
            window = pace_cache(60, NOW - 60, HALF_WEEK_RESET)
            window[field] = huge
            cases[f"huge_int_{field}"] = {"captured_at": NOW - 60, "seven_day": window}
        cases["huge_int_captured_at"] = {
            "captured_at": huge,
            "seven_day": pace_cache(60, NOW - 60, HALF_WEEK_RESET),
        }
        cases["negative_huge_int_captured_at"] = {
            "captured_at": -huge,
            "seven_day": pace_cache(60, NOW - 60, HALF_WEEK_RESET),
        }
        return cases

    def test_invalid_overall_readings_fail_soft(self) -> None:
        self.seed(fable=30)
        for label, document in self.invalid_overall_documents().items():
            with self.subTest(label=label):
                if isinstance(document, bytes):
                    (self.profile / "claude-statusline.json").write_bytes(document)
                else:
                    self.write_json(self.profile / "claude-statusline.json", document)

                pace = self.pace_json()

                self.assertIsNone(pace["overall"], label)
                self.assertIsNone(pace["overall_ahead_of_fable"], label)
                self.assertEqual(pace["fable"]["utilization"], 30.0, label)

    def test_invalid_fable_readings_fail_soft(self) -> None:
        self.seed(overall=60)
        valid = {
            "scope": "Fable",
            "fetched_at": NOW - 60,
            "utilization": 30,
            "resets_at": HALF_WEEK_RESET,
        }
        cases: dict = dict(self.invalid_overall_documents())
        for document in list(cases.values()):
            if isinstance(document, dict) and "seven_day" in document:
                window = document["seven_day"]
                if isinstance(window, dict):
                    cases[f"fable_{len(cases)}"] = {
                        "scope": "Fable",
                        "fetched_at": document.get("captured_at"),
                        "utilization": window.get("utilization"),
                        "resets_at": window.get("resets_at"),
                    }
        cases["wrong_scope"] = {**valid, "scope": "Sonnet"}
        cases["scope_missing"] = {k: v for k, v in valid.items() if k != "scope"}
        cases["scope_bool"] = {**valid, "scope": True}
        cases["bool_utilization"] = {**valid, "utilization": False}
        cases["inf_utilization"] = {**valid, "utilization": float("inf")}
        cases["neg_inf_utilization"] = {**valid, "utilization": float("-inf")}
        cases["nan_utilization"] = {**valid, "utilization": float("nan")}
        cases["over_100"] = {**valid, "utilization": 100.5}
        cases["negative"] = {**valid, "utilization": -1}
        cases["bool_fetched_at"] = {**valid, "fetched_at": True}
        cases["stale"] = {
            **valid,
            "fetched_at": NOW - quota.CLAUDE_PACE_MAX_AGE_SECS - 1,
        }
        for field in ("utilization", "fetched_at", "resets_at"):
            cases[f"huge_int_{field}"] = {**valid, field: OVERSIZED_INT}
        cases["negative_huge_int_fetched_at"] = {
            **valid,
            "fetched_at": -OVERSIZED_INT,
        }
        cases["future"] = {
            **valid,
            "fetched_at": NOW + quota.CLAUDE_PACE_MAX_AHEAD_SECS + 1,
        }
        cases["reset_passed"] = {**valid, "resets_at": NOW - 1}
        cases["reset_before_observation"] = {**valid, "resets_at": NOW - 120}
        for label, document in cases.items():
            with self.subTest(label=label):
                if isinstance(document, bytes):
                    (self.profile / "claude-scoped-limit.json").write_bytes(document)
                else:
                    self.write_json(self.profile / "claude-scoped-limit.json", document)

                pace = self.pace_json()

                self.assertIsNone(pace["fable"], label)
                self.assertIsNone(pace["overall_ahead_of_fable"], label)
                self.assertEqual(pace["overall"]["utilization"], 60.0, label)

    def test_oversized_integers_in_either_native_reader_never_stop_the_planner(
        self,
    ) -> None:
        """401-digit JSON ints overflow float(); each reader must fail soft."""
        huge = OVERSIZED_INT
        statusline_valid = {
            "captured_at": NOW,
            "seven_day": pace_cache(60, NOW, HALF_WEEK_RESET),
        }
        scoped_valid = {
            "scope": "Fable",
            "fetched_at": NOW,
            "utilization": 30,
            "resets_at": HALF_WEEK_RESET,
        }
        statusline_cases = {
            "utilization": {
                **statusline_valid,
                "seven_day": pace_cache(huge, NOW, HALF_WEEK_RESET),
            },
            "captured_at": {**statusline_valid, "captured_at": huge},
            "resets_at": {
                **statusline_valid,
                "seven_day": pace_cache(60, NOW, huge),
            },
        }
        scoped_cases = {
            "utilization": {**scoped_valid, "utilization": huge},
            "fetched_at": {**scoped_valid, "fetched_at": huge},
            "resets_at": {**scoped_valid, "resets_at": huge},
        }
        for label, document in statusline_cases.items():
            with self.subTest(reader="statusline", field=label):
                self.seed(overall=60, fable=30, clear=True)
                self.write_json(self.profile / "claude-statusline.json", document)

                out = self.run_plan()
                pace = json.loads(self.run_plan("--json"))["claude_main_pace"]

                self.assertIn("Codex weekly (Cx) 75%", out)
                self.assertIn("Claude weekly (Cl) 91%", out)
                self.assert_pace_line(out, "n/a", "30% used, pace -20.0 pts")
                self.assertTrue(
                    out.rstrip().endswith("do not create work for quota alone")
                )
                self.assertIsNone(pace["overall"])
                self.assertEqual(pace["fable"]["utilization"], 30.0)
                self.assertIsNone(pace["overall_ahead_of_fable"])

        for label, document in scoped_cases.items():
            with self.subTest(reader="scoped", field=label):
                self.seed(overall=60, fable=30, clear=True)
                self.write_json(self.profile / "claude-scoped-limit.json", document)

                out = self.run_plan()
                pace = json.loads(self.run_plan("--json"))["claude_main_pace"]

                self.assertIn("Codex weekly (Cx) 75%", out)
                self.assertIn("Claude weekly (Cl) 91%", out)
                self.assert_pace_line(out, "60% used, pace +10.0 pts", "n/a")
                self.assertIsNone(pace["fable"])
                self.assertEqual(pace["overall"]["utilization"], 60.0)
                self.assertIsNone(pace["overall_ahead_of_fable"])

    def test_pace_reader_exception_keeps_rows_recommendation_and_exit_code(
        self,
    ) -> None:
        self.seed(overall=60, fable=30)
        boom = mock.patch.object(
            quota, "read_claude_main_pace", side_effect=RuntimeError("reader bug")
        )
        boom.start()
        self.addCleanup(boom.stop)

        code, out = self.run_usage(["--plan"])
        _, encoded = self.run_usage(["--plan", "--json"])

        self.assertEqual(code, 0)
        self.assertIn("Codex weekly (Cx) 75%", out)
        self.assert_pace_line(out, "n/a", "n/a")
        self.assertTrue(out.rstrip().endswith("do not create work for quota alone"))
        self.assertEqual(
            json.loads(encoded)["claude_main_pace"],
            {
                "overall": None,
                "fable": None,
                "overall_ahead_of_fable": None,
            },
        )

    def test_boundaries_are_accepted(self) -> None:
        edge = NOW - quota.CLAUDE_PACE_MAX_AGE_SECS
        ahead = NOW + quota.CLAUDE_PACE_MAX_AHEAD_SECS
        self.seed(overall=0, fable=100.0, observed_at=edge, resets_at=edge + WEEK)
        pace = self.pace_json()
        self.assertEqual(pace["overall"]["utilization"], 0.0)
        self.assertEqual(pace["fable"]["utilization"], 100.0)

        self.seed(overall=100, fable=0, observed_at=ahead, resets_at=ahead + WEEK)
        pace = self.pace_json()
        self.assertIsNotNone(pace["overall"])
        self.assertIsNotNone(pace["fable"])
        self.assertEqual(pace["overall"]["elapsed_percent"], 0.0)

    def test_oversized_cache_is_refused(self) -> None:
        self.seed(overall=60, fable=30)
        path = self.profile / "claude-statusline.json"
        padding = "x" * quota.CLAUDE_PACE_CACHE_MAX_BYTES
        self.write_json(
            path,
            {
                "captured_at": NOW - 60,
                "seven_day": {"utilization": 60, "resets_at": HALF_WEEK_RESET},
                "pad": padding,
            },
        )
        self.assertGreater(path.stat().st_size, quota.CLAUDE_PACE_CACHE_MAX_BYTES)
        self.assertIsNone(self.pace_json()["overall"])

        self.write_json(
            path,
            {
                "captured_at": NOW - 60,
                "seven_day": {"utilization": 60, "resets_at": HALF_WEEK_RESET},
            },
        )
        self.assertIsNotNone(self.pace_json()["overall"])

    # -- preserved semantics -------------------------------------------------

    def test_non_plan_output_has_no_pace(self) -> None:
        self.seed(overall=60, fable=30)

        _, plain = self.run_usage([])
        _, encoded = self.run_usage(["--json"])
        _, refreshed = self.run_usage(["--refresh", "--json"])

        self.assertNotIn("Main Claude", plain)
        self.assertNotIn("claude_main_pace", encoded)
        self.assertNotIn("claude_main_pace", refreshed)
        self.assertNotIn("state", json.loads(encoded)["providers"]["codex"])

    def test_pace_does_not_change_exit_codes_or_provider_rows(self) -> None:
        self.seed(overall=60, fable=30)
        for name in self.refresh_mocks:
            self.stub_refresh(name, None, error=f"{name} unavailable")

        code, out = self.run_usage(["--plan"])

        self.assertEqual(code, 1)
        self.assertIn("Claude weekly (Cl) n/a [unknown] (claude unavailable)", out)
        self.assertIn("Main Claude weekly pace: overall 60% used", out)
        self.assertTrue(
            out.rstrip().endswith(
                "quota state unavailable; do not make a quota-driven decision"
            )
        )

    def test_pace_reading_never_refreshes_or_queries(self) -> None:
        self.seed(overall=60, fable=30)

        with (
            mock.patch.object(
                quota, "query_claude", side_effect=AssertionError("network reached")
            ),
            mock.patch.object(
                quota, "refresh", side_effect=AssertionError("refresh reached")
            ),
        ):
            self.run_usage(["--plan"])
            self.run_usage(["--plan", "--refresh"])

        self.assertEqual(self.calls["codex"], [False, True])

    # -- Fable anomaly visibility ----------------------------------------------

    @staticmethod
    def anomaly_snapshot(**overrides):
        return {
            "start_ts": NOW - 3 * 3_600 - 15 * 60,
            "end_ts": NOW - 2 * 3_600 - 15 * 60,
            "resets_at": HALF_WEEK_RESET,
            "observed_delta_pct": 12.0,
            "expected_delta_pct": 0.0,
            "unexplained_delta_pct": 12.0,
            "rate_ratio": None,
            **overrides,
        }

    def assert_no_fable_anomaly(self) -> None:
        self.assertNotIn("Fable burn anomaly:", self.run_plan())
        self.assertNotIn("fable_anomaly", json.loads(self.run_plan("--json")))

    def test_plan_reports_last_anomaly_even_after_a_quiet_interval(self) -> None:
        self.seed(overall=60, fable=30)
        snapshot = self.anomaly_snapshot()
        self.write_json(
            self.profile / "fable-reconcile.json",
            {"anomaly": False, "observed_delta_pct": 0.0, "last_anomaly": snapshot},
        )

        lines = self.run_plan().splitlines()
        pace_index = next(
            i
            for i, line in enumerate(lines)
            if line.startswith("Main Claude weekly pace:")
        )
        self.assertEqual(
            lines[pace_index:-1],
            [
                (
                    "Main Claude weekly pace: overall 60% used, pace +10.0 pts; "
                    "Fable 30% used, pace -20.0 pts"
                ),
                "Fable burn anomaly: +12.0 pts vs 0.0 pts local (+12.0 pts unexplained, 2h15m ago)",
            ],
        )
        self.assertTrue(lines[-1].endswith("do not create work for quota alone"))

        payload = json.loads(self.run_plan("--json"))
        self.assertEqual(
            payload["fable_anomaly"], {**snapshot, "age_seconds": 2 * 3_600 + 15 * 60}
        )
        self.assertEqual(
            set(payload["claude_main_pace"]),
            {"overall", "fable", "overall_ahead_of_fable"},
        )

    def test_plan_anomaly_age_and_reset_jitter_boundaries(self) -> None:
        self.seed(overall=60, fable=30)
        for age, label in (
            (-60, "<1m"),
            (59, "<1m"),
            (60, "1m"),
            (7200, "2h"),
            (86400, "24h"),
        ):
            with self.subTest(age=age):
                self.write_json(
                    self.profile / "fable-reconcile.json",
                    {
                        "last_anomaly": self.anomaly_snapshot(
                            start_ts=NOW - age - 3600,
                            end_ts=NOW - age,
                            resets_at=HALF_WEEK_RESET + 3600,
                            expected_delta_pct=3,
                            unexplained_delta_pct=9,
                            rate_ratio=4,
                        )
                    },
                )

                self.assertIn(f"(+9.0 pts unexplained, {label} ago)", self.run_plan())
                anomaly = json.loads(self.run_plan("--json"))["fable_anomaly"]
                self.assertEqual(anomaly["age_seconds"], max(0, age))
                self.assertEqual(anomaly["rate_ratio"], 4.0)

    def test_plan_anomaly_falls_back_to_legacy_anomalous_document(self) -> None:
        self.seed(overall=60)
        path = self.profile / "fable-reconcile.json"
        legacy = self.anomaly_snapshot(anomaly=True)
        for document in (legacy, {**legacy, "last_anomaly": None}):
            with self.subTest(document=document):
                self.write_json(path, document)
                self.assertIn("Fable burn anomaly:", self.run_plan())
                self.assertIn("fable_anomaly", json.loads(self.run_plan("--json")))

        for invalid in ({}, "invalid"):
            self.write_json(path, {**legacy, "last_anomaly": invalid})
            self.assert_no_fable_anomaly()

    def test_plan_omits_absent_null_corrupt_and_linked_anomalies(self) -> None:
        self.seed(overall=60, fable=30)
        path = self.profile / "fable-reconcile.json"
        self.assert_no_fable_anomaly()

        self.write_json(path, {"anomaly": False, "last_anomaly": None})
        self.assert_no_fable_anomaly()
        path.write_text("{", encoding="utf-8")
        self.assert_no_fable_anomaly()

        target = path.with_name("other.json")
        self.write_json(target, {"last_anomaly": self.anomaly_snapshot()})
        path.unlink()
        path.symlink_to(target)
        self.assert_no_fable_anomaly()

    def test_plan_omits_stale_wrong_week_and_invalid_anomalies(self) -> None:
        self.seed(overall=60, fable=30)
        path = self.profile / "fable-reconcile.json"
        cases = (
            ("too_old", {"start_ts": NOW - 90000, "end_ts": NOW - 86401}),
            ("too_far_ahead", {"end_ts": NOW + 61}),
            ("reset_passed", {"resets_at": NOW}),
            ("wrong_week", {"resets_at": HALF_WEEK_RESET - 3601}),
            ("epoch_bool", {"start_ts": True}),
            ("epoch_zero", {"start_ts": 0}),
            ("epoch_negative", {"start_ts": -1}),
            ("bad_order", {"start_ts": self.anomaly_snapshot()["end_ts"]}),
            ("oversized_epoch", {"resets_at": OVERSIZED_INT}),
            ("delta_nan", {"observed_delta_pct": float("nan")}),
            ("delta_not_positive", {"observed_delta_pct": 0}),
            ("delta_oversized", {"expected_delta_pct": OVERSIZED_INT}),
            ("delta_negative", {"expected_delta_pct": -1}),
            ("delta_string", {"unexplained_delta_pct": "12"}),
            ("rate_bool", {"rate_ratio": True}),
        )
        for label, overrides in cases:
            with self.subTest(label=label):
                self.write_json(
                    path, {"last_anomaly": self.anomaly_snapshot(**overrides)}
                )
                self.assert_no_fable_anomaly()
                if label == "oversized_epoch":
                    self.assertIsNone(quota.read_fable_anomaly(self.state, NOW))

    def test_non_plan_output_never_reads_or_reports_fable_anomaly(self) -> None:
        self.seed(overall=60, fable=30)
        self.write_json(
            self.profile / "fable-reconcile.json",
            {"last_anomaly": self.anomaly_snapshot()},
        )
        with mock.patch.object(
            quota, "read_fable_anomaly", wraps=quota.read_fable_anomaly
        ) as reader:
            code, plain = self.run_usage([])
            json_code, encoded = self.run_usage(["--json"])

        self.assertEqual((code, json_code), (0, 0))
        reader.assert_not_called()
        self.assertNotIn("Fable burn anomaly:", plain)
        self.assertNotIn("fable_anomaly", json.loads(encoded))

    def test_fable_anomaly_reader_exception_keeps_plan_and_exit_code(self) -> None:
        self.seed(overall=60, fable=30)
        with mock.patch.object(
            quota, "read_fable_anomaly", side_effect=RuntimeError("reader bug")
        ):
            out = self.run_plan()
            payload = json.loads(self.run_plan("--json"))

        self.assertIn("Codex weekly (Cx) 75%", out)
        self.assert_pace_line(
            out, "60% used, pace +10.0 pts", "30% used, pace -20.0 pts"
        )
        self.assertTrue(out.rstrip().endswith("do not create work for quota alone"))
        self.assertNotIn("Fable burn anomaly:", out)
        self.assertNotIn("fable_anomaly", payload)
        self.assertIn("codex", payload["providers"])
        self.assertEqual(payload["claude_main_pace"]["fable"]["utilization"], 30.0)
        self.assertTrue(
            payload["recommendation"].endswith("do not create work for quota alone")
        )


class CreditPoolRowTests(HermeticUsageTests):
    """``--plan`` adds one local-estimate row for the prepaid Claude API credit.

    The row is built only from three files under the temporary home: the
    config, the spend ledger, and the exhaustion marker.
    """

    LABEL = "Claude API credit (Cr)"
    NAMESPACE = "demo-gold"

    def setUp(self) -> None:
        super().setUp()
        self.reporting = self.home / ".config/herdr-model-lanes/reporting.json"
        self.reporting.parent.mkdir(parents=True)
        self.write_reporting(credit_namespace=self.NAMESPACE)

    def write_reporting(self, **fields) -> None:
        self.reporting.write_text(json.dumps(fields), encoding="utf-8")

    @staticmethod
    def epoch(day: str) -> int:
        return int(datetime.strptime(day, "%Y-%m-%d").replace(tzinfo=UTC).timestamp())

    @staticmethod
    def normal_config(**overrides) -> dict:
        """A valid config: $100 cap, cycle from 2023-11-01 to 2023-11-28 (13d1h off)."""
        return {
            "cap_usd": 100,
            "cycle_start": "2023-11-01",
            "refill": "2023-11-28",
            **overrides,
        }

    def write_config(self, document) -> None:
        """Write the config from a dict, or from raw text for unusable cases."""
        path = quota.credit_pool_paths(self.home).config
        path.parent.mkdir(parents=True, exist_ok=True)
        text = document if isinstance(document, str) else json.dumps(document)
        path.write_text(text, encoding="utf-8")

    def write_ledger(self, *lines) -> None:
        """Write the ledger: each dict is one JSON row, each string a raw line."""
        path = quota.credit_pool_paths(self.home).ledger
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            "".join(
                f"{line if isinstance(line, str) else json.dumps(line)}\n"
                for line in lines
            ),
            encoding="utf-8",
        )

    def write_marker(
        self, text: str = '{"since": "2023-11-12", "refill": "2023-11-28"}'
    ) -> None:
        path = quota.credit_pool_paths(self.home).marker
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")

    def run_plan(self, *argv):
        code, out = self.run_usage(["--plan", *argv])
        self.assertEqual(code, 0)
        return out

    def credit_line(self, out: str) -> str:
        lines = [line for line in out.splitlines() if line.startswith(self.LABEL)]
        self.assertEqual(len(lines), 1, out)
        return lines[0]

    def credit_provider(self) -> dict:
        return json.loads(self.run_plan("--json"))["providers"].get("claude_credit")

    def assert_row_omitted(self) -> None:
        self.assertNotIn(self.LABEL, self.run_plan())
        self.assertIsNone(self.credit_provider())

    # -- where the files are and when the row is absent ----------------

    def test_paths_resolve_through_one_home(self) -> None:
        ambient_home = self.home / "ambient"
        ambient_config = ambient_home / ".config"
        ambient_reporting = ambient_config / "herdr-model-lanes/reporting.json"
        ambient_reporting.parent.mkdir(parents=True)
        ambient_reporting.write_text('{"credit_namespace": "decoy"}', encoding="utf-8")
        self.enterContext(mock.patch.object(Path, "home", return_value=ambient_home))
        self.enterContext(
            mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": str(ambient_config)})
        )
        local = self.home / ".local"
        for namespace, spend in ((self.NAMESPACE, 8), (".demo_silver", 17)):
            with self.subTest(namespace=namespace):
                self.write_reporting(credit_namespace=namespace)
                paths = quota.credit_pool_paths(self.home)
                self.assertEqual(
                    (paths.config, paths.ledger, paths.marker),
                    (
                        self.home / ".config" / namespace / "credit.json",
                        local / "share" / namespace / "credit-spend.jsonl",
                        local / "state" / namespace / "credit-exhausted.json",
                    ),
                )
                self.write_config(self.normal_config())
                self.write_ledger({"ts": NOW, "cost": spend})
                self.assertEqual(
                    quota.read_credit_pool(self.home).left_usd, 100 - spend
                )
                self.write_marker()
                self.assertEqual(quota.read_credit_pool(self.home).left_usd, 0)

    def test_absent_or_malformed_reporting_document_disables_credit(self) -> None:
        self.write_config(self.normal_config())
        self.reporting.rename(self.reporting.with_suffix(".unused"))
        self.assertIsNone(quota.credit_pool_paths(self.home))
        self.assert_row_omitted()
        for payload in (
            b"{",
            b"[]",
            b"\xff",
            b'{"credit_namespace": NaN}',
            json.dumps(
                {"credit_namespace": self.NAMESPACE, "pad": "x" * 65_536}
            ).encode(),
        ):
            with self.subTest(payload=payload[:40]):
                self.reporting.write_bytes(payload)
                self.assertIsNone(quota.credit_pool_paths(self.home))
                self.assertIsNone(quota.read_credit_pool(self.home))

    def test_missing_or_invalid_field_leaves_the_other_source_enabled(self) -> None:
        self.write_config(self.normal_config())
        state = Path(self.tmp.name)
        cache = state / "profiles" / MAIN_PROFILE / "claude-statusline.json"
        cache.parent.mkdir(parents=True)
        cache.write_text(
            json.dumps(
                {
                    "captured_at": NOW,
                    "seven_day": {"utilization": 31, "resets_at": HALF_WEEK_RESET},
                }
            ),
            encoding="utf-8",
        )
        for fields in ({}, {"claude_cache_profile": f"./{MAIN_PROFILE}"}):
            self.write_reporting(credit_namespace=self.NAMESPACE, **fields)
            self.assertIsNone(quota.read_claude_main_pace(state, NOW).overall)
            self.assertEqual(quota.read_credit_pool(self.home).left_usd, 100)
        for fields in ({}, {"credit_namespace": f"../{self.NAMESPACE}"}):
            self.write_reporting(claude_cache_profile=MAIN_PROFILE, **fields)
            self.assertIsNone(quota.read_credit_pool(self.home))
            self.assertEqual(
                quota.read_claude_main_pace(state, NOW).overall.utilization, 31
            )

    def test_reporting_accepts_only_ascii_basenames_up_to_128_characters(self) -> None:
        for name in (
            None,
            5,
            "",
            ".",
            "..demo",
            "./demo",
            "/demo",
            "demo/other",
            "~demo",
            "demo\\other",
            "demo\n",
            "démo",
            "-demo",
            "_demo",
            "d" * 129,
        ):
            with self.subTest(name=name):
                self.write_reporting(credit_namespace=name)
                self.assertIsNone(quota.credit_pool_paths(self.home))
        name = ".A" + "0._-" * 31 + "z9"
        self.write_reporting(credit_namespace=name)
        self.assertEqual(quota.credit_pool_paths(self.home).config.parent.name, name)

    def test_linked_and_special_reporting_sources_are_refused(self) -> None:
        signal.alarm(5)
        self.addCleanup(signal.alarm, 0)
        for kind in ("directory-link", "file-link", "fifo"):
            with self.subTest(kind=kind):
                home = self.home / kind
                directory = home / ".config/herdr-model-lanes"
                directory.parent.mkdir(parents=True)
                if kind == "directory-link":
                    directory.symlink_to(self.reporting.parent)
                else:
                    directory.mkdir()
                    path = directory / "reporting.json"
                    if kind == "file-link":
                        path.symlink_to(self.reporting)
                    else:
                        os.mkfifo(path)
                self.assertIsNone(quota.credit_pool_paths(home))
        signal.alarm(0)

    def test_linked_and_special_credit_data_is_unavailable(self) -> None:
        signal.alarm(5)
        self.addCleanup(signal.alarm, 0)
        for source in ("config", "ledger"):
            for kind in ("directory-link", "file-link", "fifo"):
                with self.subTest(source=source, kind=kind):
                    namespace = f"demo-{source}-{kind}"
                    self.write_reporting(credit_namespace=namespace)
                    self.write_config(self.normal_config())
                    self.write_ledger({"ts": NOW, "cost": 20})
                    path = getattr(quota.credit_pool_paths(self.home), source)
                    if kind == "directory-link":
                        path = path.parent
                    target = path.rename(path.with_suffix(".saved"))
                    if kind == "fifo":
                        os.mkfifo(path)
                    else:
                        path.symlink_to(target)
                    self.assertIsNone(quota.read_credit_pool(self.home))
        signal.alarm(0)

    def test_dangling_link_marker_still_means_spent(self) -> None:
        self.write_config(self.normal_config())
        marker = quota.credit_pool_paths(self.home).marker
        marker.parent.mkdir(parents=True)
        marker.symlink_to(marker.with_suffix(".missing"))

        self.assertEqual(quota.read_credit_pool(self.home).left_usd, 0)
        self.assertEqual(self.credit_provider()["state"], "spent")

    def test_no_config_omits_the_row_without_error(self) -> None:
        self.write_ledger({"ts": "2023-11-10T12:00:00Z", "cost": 20})
        self.write_marker()

        self.assert_row_omitted()
        self.assertIsNone(quota.read_credit_pool(self.home))

    def test_unusable_config_omits_the_row(self) -> None:
        cases = (
            ("invalid json", '{"cap_usd": 100,'),
            ("not an object", "[100]"),
            ("cap is a string", self.normal_config(cap_usd="100")),
            ("cap is a bool", self.normal_config(cap_usd=True)),
            ("cap is not positive", self.normal_config(cap_usd=0)),
            ("cap missing", {"cycle_start": "2023-11-01", "refill": "2023-11-28"}),
            ("refill missing", {"cap_usd": 100, "cycle_start": "2023-11-01"}),
            ("refill not a date", self.normal_config(refill="11/28/2023")),
            ("cycle start not a date", self.normal_config(cycle_start=1_698_796_800)),
            ("refill before cycle start", self.normal_config(refill="2023-10-31")),
        )
        for label, document in cases:
            with self.subTest(label=label):
                self.write_config(document)

                self.assertIsNone(quota.read_credit_pool(self.home))
                self.assert_row_omitted()

    def test_unreadable_config_omits_the_row(self) -> None:
        quota.credit_pool_paths(self.home).config.mkdir(parents=True)

        self.assertIsNone(quota.read_credit_pool(self.home))
        self.assert_row_omitted()

    def test_unreadable_ledger_omits_the_row(self) -> None:
        self.write_config(self.normal_config())
        ledger = quota.credit_pool_paths(self.home).ledger
        for label, make_unreadable in (
            ("directory", lambda: ledger.mkdir()),
            ("invalid utf-8", lambda: ledger.write_bytes(b"\xff\x00{}")),
        ):
            with self.subTest(label=label):
                ledger.parent.mkdir(parents=True)
                make_unreadable()

                self.assertIsNone(quota.read_credit_pool(self.home))
                self.assert_row_omitted()
                shutil.rmtree(ledger.parent)

    def test_missing_ledger_shows_the_whole_cap(self) -> None:
        self.write_config(self.normal_config())

        self.assertEqual(
            self.credit_line(self.run_plan()),
            f"{self.LABEL} $100 of $100 · 13d1h [on_pace] (local estimate)",
        )

    def test_only_plan_output_has_the_row(self) -> None:
        self.write_config(self.normal_config())
        self.write_ledger({"ts": "2023-11-10T12:00:00Z", "cost": 20})

        _, plain = self.run_usage([])
        _, encoded = self.run_usage(["--json"])

        self.assertNotIn(self.LABEL, plain)
        self.assertNotIn("claude_credit", json.loads(encoded)["providers"])

    # -- what the row shows --------------------------------------------

    def test_normal_cycle_shows_dollars_left_and_time_to_refill(self) -> None:
        self.write_config(self.normal_config())
        self.write_ledger(
            {"ts": "2023-11-10T12:00:00Z", "cost": 12.4},
            {"ts": "2023-11-13T08:30:00Z", "cost": 0.2},
        )

        out = self.run_plan()

        # $87.40 left rounds to whole dollars; the refill date is 13d1h away.
        self.assertEqual(
            self.credit_line(out),
            f"{self.LABEL} $87 of $100 · 13d1h [on_pace] (local estimate)",
        )
        # The row follows the provider rows and precedes the pace summary.
        self.assertLess(out.index("Cursor monthly (Cu)"), out.index(self.LABEL))
        self.assertLess(out.index(self.LABEL), out.index("Main Claude weekly"))
        self.assertEqual(
            self.credit_provider(),
            {
                "remaining_percent": 87,
                "resets_at": self.epoch("2023-11-28"),
                "stale": False,
                "error": None,
                "state": "on_pace",
                "remaining_usd": 87.4,
                "cap_usd": 100.0,
            },
        )

    def test_ledger_rows_before_cycle_start_are_ignored(self) -> None:
        self.write_config(self.normal_config(cycle_start="2023-11-10"))
        self.write_ledger(
            {"ts": "2023-11-09T23:59:59Z", "cost": 60},
            {"ts": "2023-11-10T00:00:00Z", "cost": 20},
            # 2023-11-10T01:00Z once the -05:00 offset is applied: inside the cycle.
            {"ts": "2023-11-09T20:00:00-05:00", "cost": 5},
        )

        # 20 + 5 counted, 60 ignored: $75 left.
        self.assertEqual(
            self.credit_line(self.run_plan()),
            f"{self.LABEL} $75 of $100 · 13d1h [on_pace] (local estimate)",
        )

    def test_ledger_accepts_epoch_seconds_and_iso_timestamps_together(self) -> None:
        cycle_start = self.epoch("2023-11-10")
        self.write_config(self.normal_config(cycle_start="2023-11-10"))
        self.write_ledger(
            # A numeric ts is Unix epoch seconds, int or float, and counts like an ISO one.
            {"ts": cycle_start + 3_600, "cost": 11},
            {"ts": float(cycle_start + 7_200), "cost": 22},
            {"ts": "2023-11-12T12:00:00Z", "cost": 7},
            # Before the cycle in either form: ignored.
            {"ts": cycle_start - 1, "cost": 50},
            {"ts": "2023-11-09T23:59:59Z", "cost": 60},
            # A bool is not a number; non-finite numbers and other types are skipped.
            {"ts": True, "cost": 40},
            {"ts": float("nan"), "cost": 30},
            {"ts": float("inf"), "cost": 20},
            {"ts": ["2023-11-12"], "cost": 10},
            {"ts": {"iso": "2023-11-12"}, "cost": 5},
        )

        # 11 + 22 + 7 counted: $60 left.
        self.assertEqual(
            self.credit_line(self.run_plan()),
            f"{self.LABEL} $60 of $100 · 13d1h [on_pace] (local estimate)",
        )

    def test_fallback_rows_are_ignored(self) -> None:
        self.write_config(self.normal_config())
        self.write_ledger(
            {"ts": "2023-11-10T12:00:00Z", "cost": 20, "fallback": "glm"},
            {"ts": "2023-11-10T13:00:00Z", "cost": 5, "fallback": None},
            {"ts": "2023-11-10T14:00:00Z", "cost": 7},
        )

        # Only the null and the missing fallback count: $88 left.
        self.assertEqual(
            self.credit_line(self.run_plan()),
            f"{self.LABEL} $88 of $100 · 13d1h [on_pace] (local estimate)",
        )

    def test_malformed_ledger_lines_are_skipped(self) -> None:
        self.write_config(self.normal_config())
        self.write_ledger(
            "not json",
            "",
            "[1, 2, 3]",
            '{"ts": "2023-11-10T12:00:00Z", "cost": "20"}',
            '{"ts": "2023-11-10T12:00:00Z", "cost": true}',
            '{"ts": "2023-11-10T12:00:00Z", "cost": NaN}',
            '{"ts": "yesterday", "cost": 20}',
            '{"ts": "2023-11-10T12:00:00Z"}',
            '{"cost": 20}',
            {"ts": "2023-11-10T12:00:00Z", "cost": 20},
        )

        self.assertEqual(
            self.credit_line(self.run_plan()),
            f"{self.LABEL} $80 of $100 · 13d1h [on_pace] (local estimate)",
        )

    # -- state ----------------------------------------------------------

    def test_exhaustion_marker_makes_the_row_spent(self) -> None:
        self.write_config(self.normal_config())
        self.write_ledger({"ts": "2023-11-10T12:00:00Z", "cost": 20})
        for label, marker in (
            ("readable", '{"since": "2023-11-12", "refill": "2023-11-28"}'),
            ("unreadable json", "{not json"),
            ("empty", ""),
        ):
            with self.subTest(label=label):
                self.write_marker(marker)

                self.assertEqual(
                    self.credit_line(self.run_plan()),
                    f"{self.LABEL} $0 of $100 · 13d1h [spent] (local estimate)",
                )
                provider = self.credit_provider()
                self.assertEqual(provider["state"], "spent")
                self.assertEqual(provider["remaining_usd"], 0.0)
                self.assertEqual(provider["remaining_percent"], 0)

    def test_nothing_left_is_spent_without_a_marker(self) -> None:
        self.write_config(self.normal_config())
        for label, costs in (("exactly the cap", (40, 60)), ("over the cap", (40, 70))):
            with self.subTest(label=label):
                self.write_ledger(
                    *({"ts": "2023-11-10T12:00:00Z", "cost": cost} for cost in costs)
                )

                self.assertEqual(
                    self.credit_line(self.run_plan()),
                    f"{self.LABEL} $0 of $100 · 13d1h [spent] (local estimate)",
                )

    def test_surplus_needs_refill_soon_and_more_than_ten_percent_left(self) -> None:
        # Refill 2023-11-16 is 1d1h away; 2023-11-17 is 2d1h, past the 48 hours.
        cases = (
            ("11% left, refill in 1d1h", {}, 89, "$11 of $100", "1d1h", "surplus"),
            ("exactly 10% left", {}, 90, "$10 of $100", "1d1h", "on_pace"),
            (
                "50% left but refill in 2d1h",
                {"refill": "2023-11-17"},
                50,
                "$50 of $100",
                "2d1h",
                "on_pace",
            ),
            ("nothing left with refill near", {}, 100, "$0 of $100", "1d1h", "spent"),
            (
                "$20.50 of $200 is over 10%",
                {"cap_usd": 200},
                179.5,
                "$20 of $200",
                "1d1h",
                "surplus",
            ),
            (
                "$20 of $200 is exactly 10%",
                {"cap_usd": 200},
                180,
                "$20 of $200",
                "1d1h",
                "on_pace",
            ),
        )
        for label, overrides, spent, dollars, countdown, state in cases:
            with self.subTest(label=label):
                config = self.normal_config(
                    cycle_start="2023-11-10", refill="2023-11-16"
                )
                config.update(overrides)
                self.write_config(config)
                self.write_ledger({"ts": "2023-11-11T12:00:00Z", "cost": spent})

                self.assertEqual(
                    self.credit_line(self.run_plan()),
                    f"{self.LABEL} {dollars} · {countdown} [{state}] (local estimate)",
                )
                self.assertEqual(self.credit_provider()["state"], state)

    def test_balance_and_state_do_not_depend_on_charge_order(self) -> None:
        # Both the 10% surplus boundary ($10 left -> on_pace) and the $0 spent
        # boundary ($0 left -> spent) must hold for every charge ordering,
        # along with exact quarter-dollar controls.
        self.write_config(
            self.normal_config(cycle_start="2023-11-01", refill="2023-11-16")
        )
        scenarios = (
            ([0.02, 0.02, 89.96], "$10 of $100", "on_pace", 10.0, 10),
            ([0.02, 0.02, 99.96], "$0 of $100", "spent", 0.0, 0),
            ([0.25, 0.25, 89.50], "$10 of $100", "on_pace", 10.0, 10),
            ([0.25, 0.25, 99.50], "$0 of $100", "spent", 0.0, 0),
        )
        for base_costs, dollars, state, remaining_usd, remaining_percent in scenarios:
            for costs in dict.fromkeys(permutations(base_costs)):
                with self.subTest(costs=costs):
                    self.write_ledger(
                        *(
                            {"ts": "2023-11-12T00:00:00Z", "cost": cost}
                            for cost in costs
                        )
                    )

                    out = self.run_plan()
                    self.assertEqual(
                        self.credit_line(out),
                        f"{self.LABEL} {dollars} · 1d1h [{state}] (local estimate)",
                    )
                    provider = self.credit_provider()
                    self.assertEqual(provider["state"], state)
                    self.assertEqual(provider["remaining_usd"], remaining_usd)
                    self.assertEqual(provider["remaining_percent"], remaining_percent)
                    # Neither on_pace nor spent joins a surplus recommendation.
                    self.assertNotIn(self.LABEL, out.splitlines()[-1])

    def test_sub_cent_amounts_around_the_ten_percent_boundary_stay_distinct(
        self,
    ) -> None:
        # Sub-cent differences around both 10% left ($90 spent) and $0 left
        # ($100 spent) must remain distinct rather than rounding entries to cents.
        self.write_config(
            self.normal_config(cycle_start="2023-11-01", refill="2023-11-16")
        )
        # (spent, exact left, printed dollars, state, JSON remaining_usd)
        cases = (
            (89.999, "10.001", "$10 of $100", "surplus", 10.0),
            (89.9999, "10.0001", "$10 of $100", "surplus", 10.0),
            (90, "10", "$10 of $100", "on_pace", 10.0),
            (90.0001, "9.9999", "$10 of $100", "on_pace", 10.0),
            (90.001, "9.999", "$10 of $100", "on_pace", 10.0),
            (99.9999, "0.0001", "$0 of $100", "on_pace", 0.0),
            (100, "0", "$0 of $100", "spent", 0.0),
            (100.0001, "0", "$0 of $100", "spent", 0.0),
        )
        for spent, left, dollars, state, remaining_usd in cases:
            with self.subTest(spent=spent):
                self.write_ledger({"ts": "2023-11-12T00:00:00Z", "cost": spent})
                self.assertEqual(
                    quota.read_credit_pool(self.home).left_usd, quota.Decimal(left)
                )

                self.assertEqual(
                    self.credit_line(self.run_plan()),
                    f"{self.LABEL} {dollars} · 1d1h [{state}] (local estimate)",
                )
                provider = self.credit_provider()
                self.assertEqual(provider["state"], state)
                self.assertEqual(provider["remaining_usd"], remaining_usd)

    def test_sub_cent_charges_sum_exactly_in_any_order(self) -> None:
        self.write_config(
            self.normal_config(cycle_start="2023-11-01", refill="2023-11-16")
        )
        # 10,000 charges of a tenth of a cent sum to exactly $1, so $9 is left.
        charges = [{"ts": "2023-11-12T00:00:00Z", "cost": 0.0001}] * 10_000
        for label, ledger in (
            ("small first", charges + [{"ts": "2023-11-12T00:00:00Z", "cost": 90}]),
            ("large first", [{"ts": "2023-11-12T00:00:00Z", "cost": 90}] + charges),
        ):
            with self.subTest(label=label):
                self.write_ledger(*ledger)

                pool = quota.read_credit_pool(self.home)
                self.assertEqual(pool.left_usd, quota.Decimal("9"))
                self.assertEqual(self.credit_provider()["state"], "on_pace")
                self.assertEqual(self.credit_provider()["remaining_usd"], 9.0)

    def test_extreme_and_invalid_ledger_numbers_never_raise(self) -> None:
        self.write_config(self.normal_config())
        self.write_ledger(
            '{"ts": "2023-11-12T00:00:00Z", "cost": 1e999999999999999999999}',
            '{"ts": "2023-11-12T00:00:00Z", "cost": -1e-999999999999999999999}',
            '{"ts": "2023-11-12T00:00:00Z", "cost": 1e400}',
            '{"ts": "2023-11-12T00:00:00Z", "cost": 1e-400}',
            '{"ts": "2023-11-12T00:00:00Z", "cost": NaN}',
            '{"ts": "2023-11-12T00:00:00Z", "cost": Infinity}',
            '{"ts": "2023-11-12T00:00:00Z", "cost": -Infinity}',
            '{"ts": "2023-11-12T00:00:00Z", "cost": true}',
            '{"ts": "2023-11-12T00:00:00Z", "cost": -5}',
            '{"ts": "2023-11-12T00:00:00Z", "cost": 10000000000000000000000000000001}',
            "",
        )

        # 10**31 + 1 exhausts the cap; 1e400 and invalid lines are skipped.
        self.assertEqual(quota.read_credit_pool(self.home).left_usd, 0)
        self.assertEqual(self.credit_provider()["state"], "spent")

    def test_huge_finite_cap_formats_and_serializes_without_error(self) -> None:
        for cap in (10**30, 1e300):
            with self.subTest(cap=cap):
                self.write_config(self.normal_config(cap_usd=cap))
                self.write_ledger({"ts": "2023-11-12T00:00:00Z", "cost": 1})

                line = self.credit_line(self.run_plan())
                self.assertIn("[on_pace]", line)
                provider = self.credit_provider()
                self.assertEqual(provider["state"], "on_pace")
                self.assertEqual(provider["cap_usd"], float(cap))

    def test_huge_or_non_finite_cap_omits_the_row(self) -> None:
        for label, cap in (
            ("decimal too large", "1e99999999999999999"),
            ("underflows float", "1e-400"),
            ("infinity", "Infinity"),
            ("nan", "NaN"),
        ):
            with self.subTest(label=label):
                self.write_config(
                    f'{{"cap_usd": {cap}, "cycle_start": "2023-11-01", '
                    f'"refill": "2023-11-28"}}'
                )
                self.assertIsNone(quota.read_credit_pool(self.home))
                self.assert_row_omitted()

    def test_refill_date_already_passed_is_unknown(self) -> None:
        self.write_config(
            self.normal_config(cycle_start="2023-10-01", refill="2023-11-01")
        )

        self.assertEqual(
            self.credit_line(self.run_plan()),
            f"{self.LABEL} $100 of $100 · 0m [unknown] (local estimate)",
        )
        self.assertEqual(self.credit_provider()["state"], "unknown")

    def test_surplus_credit_row_joins_the_recommendation(self) -> None:
        self.write_config(
            self.normal_config(cycle_start="2023-11-10", refill="2023-11-16")
        )
        self.write_ledger({"ts": "2023-11-11T12:00:00Z", "cost": 50})

        out = self.run_plan()

        self.assertTrue(
            out.rstrip().endswith(
                "surplus Codex weekly (Cx), Claude API credit (Cr): work down the "
                "ready, verifiable job list; do not create work for quota alone"
            )
        )

    def test_spent_credit_row_does_not_drive_the_recommendation(self) -> None:
        self.write_config(self.normal_config())
        self.write_marker()
        self.stub_refresh(
            "codex", quota.CodexUsage(window(20, 80, 4 * 86_400), NOW, "pro")
        )

        out = self.run_plan()

        self.assertIn(f"{self.LABEL} $0 of $100", self.credit_line(out))
        self.assertEqual(
            out.splitlines()[-1],
            "no expiring surplus; route ready work normally; do not pull work "
            "forward for quota alone",
        )

    # -- the row stays local and additive -------------------------------

    def test_credit_row_reads_local_files_only(self) -> None:
        self.write_config(self.normal_config())
        self.write_ledger({"ts": "2023-11-10T12:00:00Z", "cost": 20})
        self.write_marker()
        forbidden = [
            (quota.subprocess, "Popen"),
            (quota.subprocess, "run"),
            (socket, "socket"),
            (socket, "create_connection"),
            (quota, "query_codex"),
            (quota, "query_claude"),
            (quota, "_load_helper_payload"),
            (quota, "_herdr"),
        ]
        with contextlib.ExitStack() as stack:
            spies = [
                stack.enter_context(
                    mock.patch.object(obj, name, side_effect=AssertionError(name))
                )
                for obj, name in forbidden
            ]
            out = self.run_plan()
            payload = json.loads(self.run_plan("--json"))

        self.assertEqual(
            self.credit_line(out),
            f"{self.LABEL} $0 of $100 · 13d1h [spent] (local estimate)",
        )
        self.assertEqual(payload["providers"]["claude_credit"]["state"], "spent")
        for spy in spies:
            spy.assert_not_called()

    def test_credit_row_keeps_the_all_providers_failed_exit_code(self) -> None:
        self.write_config(self.normal_config())
        for name in self.refresh_mocks:
            self.stub_refresh(name, None, error=f"{name} unavailable")

        code, out = self.run_usage(["--plan"])

        self.assertEqual(code, 1)
        self.assertEqual(
            self.credit_line(out),
            f"{self.LABEL} $100 of $100 · 13d1h [on_pace] (local estimate)",
        )

    def test_credit_reader_bug_keeps_plan_and_exit_code(self) -> None:
        self.write_config(self.normal_config())
        with mock.patch.object(
            quota, "read_credit_pool", side_effect=RuntimeError("reader bug")
        ):
            out = self.run_plan()
            payload = json.loads(self.run_plan("--json"))

        self.assertIn("Codex weekly (Cx) 75%", out)
        self.assertNotIn(self.LABEL, out)
        self.assertNotIn("claude_credit", payload["providers"])

    def test_undeterminable_home_omits_the_row(self) -> None:
        with mock.patch.object(
            Path,
            "home",
            side_effect=RuntimeError("Could not determine home directory."),
        ):
            self.assert_row_omitted()


if __name__ == "__main__":
    unittest.main()


def test_usage_help_and_invalid_flag_leave_provider_modules_unloaded() -> None:
    import subprocess
    import sys

    probe = """\
import sys
import herdr_model_lanes as quota

providers = {'antigravity_usage', 'cursor_usage', 'glm_usage', 'kimi_usage'}
assert not providers.intersection(sys.modules), providers.intersection(sys.modules)
code = quota.main(['ag', 'usage', sys.argv[1]])
assert not providers.intersection(sys.modules), providers.intersection(sys.modules)
raise SystemExit(code)
"""

    def unwrap_usage(output: bytes, usage_end: bytes) -> bytes:
        # argparse versions wrap the synopsis differently; keep the help body
        # and error line byte-for-byte by stopping at the synopsis boundary.
        usage, boundary, rest = output.partition(usage_end)
        if not boundary:
            return output
        return usage.replace(b"\n                ", b" ") + boundary + rest

    usage_line = (
        b"usage: ag usage [-h] [--json] [--refresh] "
        b"[--plan | --observe-week | --history | --providers PROVIDER [PROVIDER ...]]\n"
    )
    help_text = (
        usage_line
        + b"""
Print one row per configured provider with remaining percentage and reset
time. Providers: Codex, Claude, Grok, GLM, Antigravity, Kimi Code, Cursor. A
failed provider shows n/a with its error; the exit code is nonzero only if
every provider fails. --plan marks each row unknown, conserve, on_pace, or
surplus. For surplus, work down the ready, verifiable job list; do not create
work for quota alone. Capacity is not demand.

options:
  -h, --help            show this help message and exit
  --json                Emit a stable machine-readable object instead of rows
  --refresh             Bypass each reader's cache and query the provider now
  --plan                Add planning states and a quota-capacity
                        recommendation
  --observe-week        Start a one-week local observation of fresh Codex and
                        Gemini reads; no polling
  --history             Report local observations without contacting providers
  --providers PROVIDER [PROVIDER ...]
                        Read only the selected quota rows. Choices: codex,
                        claude, grok, glm, antigravity, antigravity_claude,
                        antigravity_pro, kimi, cursor
"""
    )
    for flag, code, stdout, stderr in (
        ("--help", 0, help_text, b""),
        (
            "--bogus",
            2,
            b"",
            usage_line + b"ag usage: error: unrecognized arguments: --bogus\n",
        ),
    ):
        result = subprocess.run(
            [sys.executable, "-B", "-c", probe, flag],
            cwd=Path(__file__).resolve().parents[1],
            env={**os.environ, "COLUMNS": "80"},
            capture_output=True,
            check=False,
        )
        assert result.returncode == code, result.stderr
        assert unwrap_usage(result.stdout, b"\n\n") == stdout
        assert unwrap_usage(result.stderr, b"\nag usage: error:") == stderr
