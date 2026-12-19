import contextlib
import io
import json
import os
import socket
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import ag_cockpit as cockpit
import herdr_model_lanes as quota

NOW = 1_700_000_000
WEEKLY_RESET = NOW + 4 * 86_400
SESSION_RESET = NOW + 3_600
PRO_COMMAND = ("agy", "--vivesca-profile=pro")
PRO_REASON = "spillover_weekly_floor_to_pro"
OPUS_COMMAND = (
    "claude",
    "--dangerously-skip-permissions",
    "--model",
    "claude-opus-5-5",
    "--effort",
    "xhigh",
)
OPUS_UNSET = [
    "CLAUDE_CODE_OAUTH_TOKEN",
    "CLAUDE_CODE_OAUTH_TOKEN_FILE_DESCRIPTOR",
    "ANTHROPIC_API_KEY",
    "ANTHROPIC_AUTH_TOKEN",
    "ANTHROPIC_BASE_URL",
]


def write_json(path, payload):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload), encoding="utf-8")


def ag_window(remaining, resets_at=WEEKLY_RESET, seconds=604_800):
    return {
        "used_percent": 100 - remaining,
        "remaining_percent": remaining,
        "resets_at": resets_at,
        "window_seconds": seconds,
    }


def ag_cache(weekly=44, session=91, *, fetched_at=NOW - 60):
    return {
        "fetched_at": fetched_at,
        "gemini": ag_window(weekly),
        "gemini_weekly": ag_window(weekly),
        "gemini_session": ag_window(session, SESSION_RESET, 18_000),
    }


def claude_window(utilization, resets_at=WEEKLY_RESET):
    return {"utilization": utilization, "resets_at": resets_at}


def claude_cache(weekly=16, session=0, *, captured_at=NOW - 60):
    return {
        "captured_at": captured_at,
        "seven_day": claude_window(weekly),
        "five_hour": claude_window(session, SESSION_RESET),
    }


class CockpitTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.state = root / "state"
        self.state.mkdir()
        self.home = root / "home"
        self.home.mkdir()
        self.profile = self.home / ".claude-account6"
        self.ag_path = self.state / "antigravity-quota.json"
        self.pro_path = self.state / "antigravity-pro-quota.json"
        self.claude_path = (
            self.state / "profiles" / ".claude-account6" / "claude-statusline.json"
        )
        self.opus_set = {
            "CLAUDE_CONFIG_DIR": str(self.profile),
            "DISABLE_ERROR_REPORTING": "1",
            "DISABLE_FEEDBACK_COMMAND": "1",
            "CLAUDE_CODE_DISABLE_FEEDBACK_SURVEY": "1",
        }
        for name in (
            "refresh",
            "query_antigravity",
            "query_claude",
            "read_picker_choice",
            "resolve_route",
        ):
            blocker = mock.patch.object(quota, name, side_effect=AssertionError(name))
            self.addCleanup(self.enterContext(blocker).assert_not_called)
        blocker = mock.patch.object(
            quota.subprocess, "run", side_effect=AssertionError("subprocess")
        )
        self.addCleanup(self.enterContext(blocker).assert_not_called)

    def decide(self, lane, reason, *, neon_command=("agy",)):
        plan = cockpit.decide_cockpit_launch(self.state, now=NOW, home_dir=self.home)
        self.assertEqual((plan.lane, plan.reason), (lane, reason))
        if lane == "neon":
            self.assertEqual(plan.model, "gemini-4-neon-high")
            self.assertEqual(plan.command, neon_command)
            self.assertEqual(plan.env_set, {"AGY_CLI_HIDE_LOGO": "1"})
            self.assertEqual(plan.env_unset, [])
        else:
            self.assertEqual(plan.model, "claude-opus-5-5")
            self.assertEqual(plan.command, OPUS_COMMAND)
            self.assertEqual(plan.env_set, self.opus_set)
            self.assertEqual(plan.env_unset, OPUS_UNSET)
        return plan

    def capture(self, fn, *args, **kwargs):
        out = io.StringIO()
        err = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            result = fn(*args, **kwargs)
        return result, out.getvalue(), err.getvalue()

    def command(self, argv, **kwargs):
        return self.capture(
            cockpit.cockpit_command,
            argv,
            now=NOW,
            state_dir=self.state,
            home_dir=self.home,
            **kwargs,
        )

    def test_antigravity_missing_and_invalid_documents(self):
        self.assertEqual(
            cockpit.decide_cockpit_launch(None, now=NOW).reason, "antigravity_missing"
        )
        self.decide("neon", "antigravity_missing")
        for payload in (
            "{",
            "[]",
            "null",
            json.dumps({"fetched_at": NOW}),
            json.dumps({**ag_cache(weekly=20), "source": "mock"}),
            json.dumps({**ag_cache(weekly=20), "source": False}),
            *(
                json.dumps(ag_cache(fetched_at=value))
                for value in (True, 0, NOW + 0.5, str(NOW))
            ),
        ):
            with self.subTest(payload=payload):
                self.ag_path.write_text(payload, encoding="utf-8")
                plan = self.decide("neon", "antigravity_missing")
                self.assertEqual(plan.antigravity.status, "missing")
                self.assertIsNone(plan.antigravity.fetched_at)
                self.assertEqual(plan.claude.status, "not_checked")

    def test_antigravity_rejects_any_malformed_gemini_window(self):
        for key, field, value in (
            ("gemini_weekly", "used_percent", True),
            ("gemini", "remaining_percent", False),
            ("gemini_session", "window_seconds", True),
            ("gemini_weekly", "resets_at", True),
            ("gemini_weekly", "used_percent", 100.1),
            ("gemini", "remaining_percent", -0.1),
            ("gemini_session", "window_seconds", float("inf")),
            ("gemini_session", "window_seconds", 0),
            ("gemini_session", "window_seconds", None),
            ("gemini_weekly", "resets_at", 0),
            ("gemini_weekly", "resets_at", None),
            ("gemini_weekly", "remaining_percent", "20"),
        ):
            with self.subTest(key=key, field=field, value=value):
                payload = ag_cache(weekly=20)
                payload[key][field] = value
                write_json(self.ag_path, payload)
                self.decide("neon", "antigravity_missing")
        for key in ("gemini_weekly", "gemini", "gemini_session"):
            with self.subTest(key=key):
                write_json(self.ag_path, {**ag_cache(), key: False})
                self.decide("neon", "antigravity_missing")

    def test_antigravity_treats_null_windows_as_absent(self):
        self.profile.mkdir()
        payload = {**ag_cache(weekly=20), "gemini_session": None}
        for key in ("gemini_weekly", "gemini"):
            with self.subTest(key=key):
                write_json(self.ag_path, {**payload, key: None})
                antigravity = self.decide("opus", "spillover_weekly_floor").antigravity
                self.assertEqual(antigravity.weekly_remaining, 20)
                self.assertIsNone(antigravity.session_remaining)
                self.assertIsNone(antigravity.session_resets_at)
                self.assertFalse(antigravity.session_live)
        write_json(self.ag_path, {**payload, "gemini_weekly": None, "gemini": None})
        self.decide("neon", "antigravity_missing")

    def test_antigravity_accepts_omitted_window_seconds(self):
        self.profile.mkdir()
        payload = ag_cache(weekly=44, session=0)
        for key in ("gemini_weekly", "gemini", "gemini_session"):
            del payload[key]["window_seconds"]
        write_json(self.ag_path, payload)
        self.decide("opus", "spillover_session_exhausted")

    def test_antigravity_refuses_symlinks_and_oversized_files(self):
        target = self.state / "target.json"
        write_json(target, ag_cache(weekly=20))
        self.ag_path.symlink_to(target)
        self.decide("neon", "antigravity_missing")
        self.ag_path.unlink()
        self.ag_path.write_text(
            json.dumps(ag_cache()) + " " * (64 * 1024), encoding="utf-8"
        )
        self.decide("neon", "antigravity_missing")

    def test_antigravity_fifo_is_opened_nonblocking_and_rejected(self):
        os.mkfifo(self.ag_path)
        real_open = os.open

        def nonblocking_open(path, flags):
            self.assertEqual(path, self.ag_path)
            self.assertTrue(flags & os.O_NONBLOCK)
            return real_open(path, flags)

        with mock.patch.object(
            cockpit.os, "open", side_effect=nonblocking_open
        ) as open_cache:
            self.decide("neon", "antigravity_missing")
        open_cache.assert_called_once()

    def test_weekly_preference_and_legacy_fallback(self):
        self.profile.mkdir()
        payload = ag_cache(weekly=20)
        payload["gemini"] = ag_window(44)
        payload["source"] = None
        write_json(self.ag_path, payload)
        self.assertEqual(
            self.decide("opus", "spillover_weekly_floor").antigravity.weekly_remaining,
            20,
        )
        del payload["gemini_weekly"]
        write_json(self.ag_path, payload)
        self.assertEqual(
            self.decide("neon", "antigravity_headroom").antigravity.weekly_remaining, 44
        )
        write_json(self.ag_path, {"gemini_weekly": ag_window(20), "fetched_at": NOW})
        plan = self.decide("opus", "spillover_weekly_floor")
        self.assertIsNone(plan.antigravity.session_remaining)
        self.assertFalse(plan.antigravity.session_live)

    def test_antigravity_freshness_boundaries(self):
        self.profile.mkdir()
        for age, weekly, lane, reason, status in (
            (1801, 44, "neon", "antigravity_stale", "stale"),
            (1800, 44, "neon", "antigravity_headroom", "fresh"),
            (1801, 20, "opus", "spillover_weekly_floor", "fresh"),
            (1800, 20, "opus", "spillover_weekly_floor", "fresh"),
            (-61, 20, "neon", "antigravity_stale", "stale"),
            (-60, 20, "opus", "spillover_weekly_floor", "fresh"),
        ):
            with self.subTest(age=age, weekly=weekly):
                write_json(self.ag_path, ag_cache(weekly=weekly, fetched_at=NOW - age))
                plan = self.decide(lane, reason)
                self.assertEqual(plan.antigravity.status, status)
                self.assertEqual(plan.antigravity.fetched_at, NOW - age)
                self.assertEqual(plan.antigravity.age_seconds, age)

    def test_antigravity_old_weekly_window(self):
        self.profile.mkdir()
        fetched_at = NOW - 4 * 3_600
        for remaining, reset, lane, reason, status in (
            (15, WEEKLY_RESET, "opus", "spillover_weekly_floor", "fresh"),
            (15, NOW - 1, "neon", "antigravity_reset", "reset"),
            (15, NOW, "neon", "antigravity_reset", "reset"),
            (100, None, "neon", "antigravity_reset", "reset"),
            (44, WEEKLY_RESET, "neon", "antigravity_stale", "stale"),
        ):
            with self.subTest(remaining=remaining, reset=reset):
                payload = ag_cache(weekly=remaining, fetched_at=fetched_at)
                payload["gemini_weekly"] = ag_window(remaining, reset)
                write_json(self.ag_path, payload)
                plan = self.decide(lane, reason)
                self.assertEqual(plan.antigravity.status, status)
                self.assertEqual(plan.antigravity.weekly_resets_at, reset)

    def test_antigravity_skew_rejection_precedes_reset(self):
        payload = ag_cache(weekly=15, session=0, fetched_at=NOW + 61)
        for reset in (WEEKLY_RESET, NOW):
            with self.subTest(reset=reset):
                payload["gemini_weekly"]["resets_at"] = reset
                write_json(self.ag_path, payload)
                plan = self.decide("neon", "antigravity_stale")
                self.assertFalse(plan.antigravity.session_live)

    def test_antigravity_weekly_span_limits(self):
        self.profile.mkdir()
        fetched_at = NOW - 4 * 3_600
        for capture, reset, valid in (
            (fetched_at, fetched_at + 604_800 + 3_600, True),
            (fetched_at, fetched_at + 604_800 + 3_601, False),
            (fetched_at, fetched_at + 8 * 86_400, False),
            (NOW + 60, NOW + 61, True),
            (NOW + 60, NOW + 60, False),
            (NOW + 60, NOW + 59, False),
        ):
            for key in ("gemini_weekly", "gemini"):
                with self.subTest(key=key, capture=capture, reset=reset):
                    window = ag_window(0, reset)
                    del window["window_seconds"]
                    payload = {
                        "fetched_at": capture,
                        key: window,
                        "gemini_session": ag_window(0, SESSION_RESET, 18_000),
                    }
                    write_json(self.ag_path, payload)
                    if valid:
                        plan = self.decide("opus", "spillover_weekly_floor")
                        self.assertEqual(plan.antigravity.status, "fresh")
                    else:
                        plan = self.decide("neon", "antigravity_stale")
                        self.assertEqual(plan.antigravity.status, "stale")
                    self.assertTrue(plan.antigravity.session_live)

    def test_antigravity_old_session_exhaustion_ends_at_reset(self):
        self.profile.mkdir()
        payload = ag_cache(weekly=44, session=0, fetched_at=NOW - 2 * 3_600)
        reset = NOW + 7_200
        window = payload["gemini_session"]
        window["resets_at"] = reset
        for omit_seconds in (False, True):
            with self.subTest(omit_seconds=omit_seconds):
                if omit_seconds:
                    del window["window_seconds"]
                write_json(self.ag_path, payload)
                plan = self.decide("opus", "spillover_session_exhausted")
                self.assertEqual(plan.antigravity.status, "fresh")
                self.assertTrue(plan.antigravity.session_live)
                at_reset = cockpit.decide_cockpit_launch(
                    self.state, now=reset, home_dir=self.home
                )
                self.assertEqual(
                    (at_reset.lane, at_reset.reason), ("neon", "antigravity_stale")
                )
                self.assertFalse(at_reset.antigravity.session_live)

    def test_antigravity_session_span_limits(self):
        self.profile.mkdir()
        for age, span, seconds, live, reason in (
            (7_200, 21_600, None, True, "spillover_session_exhausted"),
            (7_200, 21_601, None, False, "antigravity_stale"),
            (7_200, 21_601, 18_001.5, True, "spillover_session_exhausted"),
            (7_200, 36_000, 18_000, False, "antigravity_stale"),
            (60, 21_601, 18_000, False, "antigravity_headroom"),
            (-60, 0, 18_000, False, "antigravity_headroom"),
        ):
            with self.subTest(age=age, span=span, seconds=seconds):
                capture = NOW - age
                payload = ag_cache(weekly=44, fetched_at=capture)
                window = ag_window(0, capture + span, seconds)
                if seconds is None:
                    del window["window_seconds"]
                payload["gemini_session"] = window
                plan_lane = "opus" if live else "neon"
                write_json(self.ag_path, payload)
                plan = self.decide(plan_lane, reason)
                self.assertEqual(plan.antigravity.session_live, live)
                self.assertEqual(plan.antigravity.session_remaining, 0)

    def test_antigravity_weekly_reset_precedes_spillover(self):
        self.profile.mkdir()
        for remaining, resets_at in ((20, NOW - 1), (20, NOW), (100, None)):
            with self.subTest(resets_at=resets_at):
                payload = ag_cache(weekly=remaining, session=0)
                payload["gemini_weekly"] = ag_window(remaining, resets_at)
                write_json(self.ag_path, payload)
                plan = self.decide("neon", "antigravity_reset")
                self.assertEqual(plan.antigravity.status, "reset")
                self.assertEqual(plan.antigravity.weekly_resets_at, resets_at)
                self.assertEqual(plan.claude.status, "not_checked")

    def test_headroom_never_checks_claude(self):
        with mock.patch.object(cockpit, "_read_cockpit_claude") as read_claude:
            for weekly in (21, 20.5):
                write_json(self.ag_path, ag_cache(weekly=weekly, session=1))
                plan = self.decide("neon", "antigravity_headroom")
                self.assertEqual(plan.antigravity.weekly_remaining, weekly)
                self.assertTrue(plan.antigravity.session_live)
                self.assertEqual(plan.claude.status, "not_checked")
                self.assertFalse(plan.claude.profile_exists)
            payload = ag_cache()
            payload["gemini_session"] = ag_window(0, NOW, 18_000)
            write_json(self.ag_path, payload)
            plan = self.decide("neon", "antigravity_headroom")
            self.assertEqual(plan.antigravity.session_remaining, 0)
            self.assertFalse(plan.antigravity.session_live)
        read_claude.assert_not_called()

    def test_pro_cache_is_not_read_without_an_actionable_ultra_weekly_reserve(self):
        self.profile.mkdir()
        write_json(self.claude_path, claude_cache())
        write_json(self.pro_path, ag_cache(weekly=100, session=100))
        for ultra, lane, reason, cache_paths in (
            (ag_cache(weekly=20.5, session=1), "neon", "antigravity_headroom", []),
            (
                ag_cache(weekly=20.5, session=0),
                "opus",
                "spillover_session_exhausted",
                [self.claude_path],
            ),
            (
                ag_cache(weekly=20, fetched_at=NOW + 61),
                "neon",
                "antigravity_stale",
                [],
            ),
            (
                {**ag_cache(weekly=20), "gemini_weekly": ag_window(20, NOW)},
                "neon",
                "antigravity_reset",
                [],
            ),
            ({}, "neon", "antigravity_missing", []),
        ):
            with self.subTest(reason=reason):
                write_json(self.ag_path, ultra)
                with mock.patch.object(
                    cockpit, "_read_cache_file", wraps=cockpit._read_cache_file
                ) as read_cache:
                    self.decide(lane, reason)
                self.assertEqual(
                    read_cache.call_args_list,
                    [mock.call(path) for path in [self.ag_path, *cache_paths]],
                )

    def test_pro_precedes_eligible_opus_at_the_ultra_weekly_reserve(self):
        self.profile.mkdir()
        write_json(self.claude_path, claude_cache())
        write_json(self.pro_path, ag_cache(weekly=20.5, session=0.5))
        for weekly, session, fetched_at in (
            (20, 91, NOW - 60),
            (19, 0, NOW - 60),
            (20, 91, NOW - 2 * 3_600),
        ):
            with self.subTest(weekly=weekly, session=session, fetched_at=fetched_at):
                write_json(
                    self.ag_path, ag_cache(weekly, session, fetched_at=fetched_at)
                )
                with mock.patch.object(
                    cockpit, "_read_cache_file", wraps=cockpit._read_cache_file
                ) as read_cache:
                    plan = self.decide("neon", PRO_REASON, neon_command=PRO_COMMAND)
                self.assertEqual(plan.antigravity.weekly_remaining, weekly)
                self.assertEqual(plan.claude.status, "not_checked")
                self.assertEqual(
                    read_cache.call_args_list,
                    [mock.call(self.ag_path), mock.call(self.pro_path)],
                )

    def test_pro_requires_fresh_snapshot_with_bounded_clock_skew(self):
        self.profile.mkdir()
        write_json(self.ag_path, ag_cache(weekly=20))
        for fetched_at, eligible in (
            (NOW - 1801, False),
            (NOW - 1800, True),
            (NOW + 60, True),
            (NOW + 61, False),
            (True, False),
            (str(NOW), False),
        ):
            with self.subTest(fetched_at=fetched_at):
                write_json(self.pro_path, ag_cache(fetched_at=fetched_at))
                if eligible:
                    self.decide("neon", PRO_REASON, neon_command=PRO_COMMAND)
                else:
                    self.decide("opus", "spillover_weekly_floor")

    def test_pro_requires_both_explicit_gemini_windows(self):
        self.profile.mkdir()
        write_json(self.ag_path, ag_cache(weekly=20))
        payload = ag_cache()
        del payload["gemini"]
        write_json(self.pro_path, payload)
        self.decide("neon", PRO_REASON, neon_command=PRO_COMMAND)
        for missing_keys in (
            ("gemini_weekly",),
            ("gemini_session",),
            ("gemini_weekly", "gemini_session"),
        ):
            with self.subTest(missing_keys=missing_keys):
                payload = ag_cache()
                for key in missing_keys:
                    del payload[key]
                write_json(self.pro_path, payload)
                self.decide("opus", "spillover_weekly_floor")

    def test_pro_rejects_bad_window_lengths_percentages_and_resets(self):
        self.profile.mkdir()
        write_json(self.ag_path, ag_cache(weekly=20))
        for key, changes in (
            ("gemini_weekly", {"window_seconds": 18_000}),
            ("gemini_session", {"window_seconds": 604_800}),
            ("gemini_session", {"window_seconds": 18_000.5}),
            ("gemini_session", {"remaining_percent": True}),
            ("gemini_weekly", {"used_percent": 100}),
            ("gemini_weekly", {"used_percent": 80, "remaining_percent": 20}),
            ("gemini_session", {"used_percent": 100, "remaining_percent": 0}),
            ("gemini_weekly", {"resets_at": None}),
            ("gemini_session", {"resets_at": None}),
            (
                "gemini_session",
                {"remaining_percent": 100, "used_percent": 0.5, "resets_at": None},
            ),
            ("gemini_session", {"resets_at": True}),
            ("gemini_weekly", {"resets_at": NOW - 1}),
            ("gemini_session", {"resets_at": NOW}),
            ("gemini_weekly", ag_window(100, NOW)),
            ("gemini_weekly", {"resets_at": NOW + 604_800 + 3_600}),
            ("gemini_session", {"resets_at": NOW + 18_000 + 3_600}),
        ):
            with self.subTest(key=key, changes=changes):
                payload = ag_cache()
                payload[key].update(changes)
                write_json(self.pro_path, payload)
                self.decide("opus", "spillover_weekly_floor")
        for key in ("gemini_weekly", "gemini_session"):
            with self.subTest(key=key, missing_field="window_seconds"):
                payload = ag_cache()
                del payload[key]["window_seconds"]
                write_json(self.pro_path, payload)
                self.decide("opus", "spillover_weekly_floor")

    def test_pro_accepts_fresh_provider_unused_buckets_without_resets(self):
        write_json(self.ag_path, ag_cache(weekly=20))
        for unused_keys in (
            ("gemini_weekly",),
            ("gemini_session",),
            ("gemini_weekly", "gemini_session"),
        ):
            with self.subTest(unused_keys=unused_keys):
                payload = ag_cache()
                for key in unused_keys:
                    payload[key].update(
                        used_percent=0, remaining_percent=100, resets_at=None
                    )
                write_json(self.pro_path, payload)
                self.decide("neon", PRO_REASON, neon_command=PRO_COMMAND)

    def test_missing_malformed_and_wrong_source_pro_keep_opus_fallback(self):
        self.profile.mkdir()
        write_json(self.ag_path, ag_cache(weekly=20, session=100))
        self.decide("opus", "spillover_weekly_floor")
        valid = json.dumps(ag_cache())
        for document in (
            "{",
            "[]",
            json.dumps({**ag_cache(), "source": "cli-public-pro"}),
            json.dumps({**ag_cache(), "gemini_session": False}),
            '{"fetched_at": 0, ' + valid[1:],
            '{"unexpected": NaN, ' + valid[1:],
        ):
            with self.subTest(document=document):
                self.pro_path.write_text(document, encoding="utf-8")
                self.decide("opus", "spillover_weekly_floor")

    def test_pro_cache_refuses_symlinks_and_oversized_files(self):
        self.profile.mkdir()
        write_json(self.ag_path, ag_cache(weekly=20))
        target = self.state / "target.json"
        write_json(target, ag_cache())
        self.pro_path.symlink_to(target)
        self.decide("opus", "spillover_weekly_floor")
        self.pro_path.unlink()
        self.pro_path.write_text(
            json.dumps(ag_cache()) + " " * (64 * 1024), encoding="utf-8"
        )
        self.decide("opus", "spillover_weekly_floor")

    def test_antigravity_spillover_triggers(self):
        self.profile.mkdir()
        write_json(self.claude_path, claude_cache())
        for weekly, session, reason in (
            (20, 80, "spillover_weekly_floor"),
            (44, 0, "spillover_session_exhausted"),
            (20, 0, "spillover_weekly_floor"),
        ):
            with self.subTest(weekly=weekly, session=session):
                write_json(self.ag_path, ag_cache(weekly, session))
                plan = self.decide("opus", reason)
                self.assertEqual(plan.antigravity.session_remaining, session)
                self.assertTrue(plan.antigravity.session_live)
                self.assertEqual(plan.claude.status, "fresh")
                self.assertTrue(plan.claude.profile_exists)

    def test_claude_profile_must_be_a_real_directory(self):
        write_json(self.ag_path, ag_cache(weekly=20))
        write_json(self.claude_path, claude_cache(weekly=100))
        target = self.home / "other-profile"
        target.mkdir()
        for kind in ("missing", "symlink", "file"):
            with self.subTest(kind=kind):
                if kind == "symlink":
                    self.profile.symlink_to(target, target_is_directory=True)
                elif kind == "file":
                    self.profile.touch()
                plan = self.decide("neon", "claude_profile_missing")
                self.assertFalse(plan.claude.profile_exists)
                self.assertEqual(plan.claude.status, "not_checked")
                if kind != "missing":
                    self.profile.unlink()

    def test_claude_weekly_and_session_boundaries(self):
        self.profile.mkdir()
        write_json(self.ag_path, ag_cache(weekly=20))
        for weekly, session, reset, lane, reason in (
            (90, 100, SESSION_RESET, "neon", "claude_weekly_low"),
            (89.5, 99.5, SESSION_RESET, "opus", "spillover_weekly_floor"),
            (89.5, 100, SESSION_RESET, "neon", "claude_session_exhausted"),
            (89.5, 100, NOW, "opus", "spillover_weekly_floor"),
        ):
            with self.subTest(weekly=weekly, session=session, reset=reset):
                payload = claude_cache(weekly, session)
                payload["five_hour"]["resets_at"] = reset
                write_json(self.claude_path, payload)
                plan = self.decide(lane, reason)
                self.assertEqual(plan.claude.status, "fresh")
                self.assertEqual(plan.claude.weekly_remaining, 100.0 - weekly)
                self.assertEqual(plan.claude.session_remaining, 100.0 - session)
                self.assertEqual(plan.claude.session_resets_at, reset)

    def test_claude_cache_and_cache_directory_symlinks_are_missing(self):
        self.profile.mkdir()
        write_json(self.ag_path, ag_cache(weekly=20))
        target = self.state / "other-cache"
        write_json(target / "claude-statusline.json", claude_cache(weekly=100))
        plan = self.decide("opus", "spillover_weekly_floor")
        self.assertEqual(plan.claude.status, "missing")
        self.claude_path.parent.mkdir(parents=True)
        self.claude_path.symlink_to(target / "claude-statusline.json")
        plan = self.decide("opus", "spillover_weekly_floor")
        self.assertEqual(plan.claude.status, "missing")
        self.claude_path.unlink()
        self.claude_path.parent.rmdir()
        self.claude_path.parent.symlink_to(target, target_is_directory=True)
        plan = self.decide("opus", "spillover_weekly_floor")
        self.assertEqual(plan.claude.status, "missing")

    def test_claude_freshness_and_invalid_capture_time(self):
        self.profile.mkdir()
        write_json(self.ag_path, ag_cache(weekly=20))
        for captured_at, weekly, status in (
            (NOW - 7201, 16, "stale"),
            (NOW - 7201, 90, "fresh"),
            (NOW - 7200, 90, "fresh"),
            (NOW + 61, 90, "stale"),
            (NOW + 60, 90, "fresh"),
            (True, 90, "stale"),
            (None, 90, "stale"),
        ):
            with self.subTest(captured_at=captured_at, weekly=weekly):
                write_json(
                    self.claude_path,
                    claude_cache(weekly=weekly, captured_at=captured_at),
                )
                if status == "stale":
                    plan = self.decide("opus", "spillover_weekly_floor")
                    self.assertIsNone(plan.claude.weekly_remaining)
                else:
                    plan = self.decide("neon", "claude_weekly_low")
                    self.assertEqual(plan.claude.weekly_remaining, 10.0)
                self.assertEqual(plan.claude.status, status)
                expected_capture = captured_at if type(captured_at) is int else None
                self.assertEqual(plan.claude.captured_at, expected_capture)

    def test_claude_old_exhaustion_ends_at_reset(self):
        self.profile.mkdir()
        write_json(self.ag_path, ag_cache(weekly=15, fetched_at=NOW - 4 * 3_600))
        for key, label, used, capture, reset, reason in (
            (
                "seven_day",
                "weekly",
                92,
                NOW - 6 * 3_600,
                WEEKLY_RESET,
                "claude_weekly_low",
            ),
            (
                "five_hour",
                "session",
                100,
                NOW - 3 * 3_600,
                SESSION_RESET,
                "claude_session_exhausted",
            ),
        ):
            for reset_at in (reset, NOW, NOW - 1):
                with self.subTest(key=key, reset_at=reset_at):
                    write_json(
                        self.claude_path,
                        {"captured_at": capture, key: claude_window(used, reset_at)},
                    )
                    if reset_at > NOW:
                        plan = self.decide("neon", reason)
                        self.assertEqual(plan.claude.status, "fresh")
                    else:
                        plan = self.decide("opus", "spillover_weekly_floor")
                        self.assertEqual(plan.claude.status, "reset")
                    self.assertEqual(
                        getattr(plan.claude, f"{label}_remaining"), 100.0 - used
                    )
                    self.assertEqual(
                        getattr(plan.claude, f"{label}_resets_at"), reset_at
                    )

    def test_claude_window_span_limits(self):
        self.profile.mkdir()
        write_json(self.ag_path, ag_cache(weekly=15))
        for key, used, seconds, too_long, reason in (
            ("seven_day", 92, 604_800, 8 * 86_400, "claude_weekly_low"),
            ("five_hour", 100, 18_000, 10 * 3_600, "claude_session_exhausted"),
        ):
            for capture, span, valid in (
                (NOW - 3 * 3_600, seconds + 3_600, True),
                (NOW - 60, seconds + 3_601, False),
                (NOW - 60, too_long, False),
                (NOW + 60, 1, True),
                (NOW + 60, 0, False),
                (NOW + 60, -1, False),
            ):
                with self.subTest(key=key, capture=capture, span=span):
                    write_json(
                        self.claude_path,
                        {
                            "captured_at": capture,
                            key: claude_window(used, capture + span),
                        },
                    )
                    if valid:
                        plan = self.decide("neon", reason)
                        self.assertEqual(plan.claude.status, "fresh")
                    else:
                        plan = self.decide("opus", "spillover_weekly_floor")
                        self.assertEqual(plan.claude.status, "stale")
                        self.assertIsNone(plan.claude.weekly_resets_at)
                        self.assertIsNone(plan.claude.session_resets_at)

    def test_claude_implausible_exhaustion_does_not_override_other_window(self):
        self.profile.mkdir()
        write_json(self.ag_path, ag_cache(weekly=15))
        for weekly, session, lane, reason in (
            (
                claude_window(92, NOW + 8 * 86_400),
                claude_window(0, SESSION_RESET),
                "opus",
                "spillover_weekly_floor",
            ),
            (
                claude_window(16),
                claude_window(100, NOW + 10 * 3_600),
                "opus",
                "spillover_weekly_floor",
            ),
            (
                claude_window(92, NOW + 8 * 86_400),
                claude_window(100, SESSION_RESET),
                "neon",
                "claude_session_exhausted",
            ),
        ):
            with self.subTest(weekly=weekly, session=session):
                write_json(
                    self.claude_path,
                    {
                        "captured_at": NOW - 60,
                        "seven_day": weekly,
                        "five_hour": session,
                    },
                )
                plan = self.decide(lane, reason)
                self.assertEqual(plan.claude.status, "fresh")
                self.assertEqual(plan.claude.weekly_resets_at, weekly["resets_at"])
                self.assertEqual(plan.claude.session_resets_at, session["resets_at"])

    def test_claude_expired_or_malformed_windows_allow_spillover(self):
        self.profile.mkdir()
        write_json(self.ag_path, ag_cache(weekly=20))
        for weekly, session, status, expected_weekly, expected_session in (
            (claude_window(98, NOW - 60), claude_window(100, NOW), "reset", 2.0, 0.0),
            (claude_window(True), claude_window(float("inf")), "missing", None, None),
            (claude_window(101), claude_window(100, True), "missing", None, None),
            (claude_window(100, NOW), {}, "reset", 0.0, None),
            (None, claude_window(10, SESSION_RESET), "fresh", None, 90.0),
            (claude_window(0), None, "fresh", 100.0, None),
        ):
            with self.subTest(weekly=weekly, session=session):
                payload = {"captured_at": NOW}
                if weekly is not None:
                    payload["seven_day"] = weekly
                if session is not None:
                    payload["five_hour"] = session
                write_json(self.claude_path, payload)
                plan = self.decide("opus", "spillover_weekly_floor")
                self.assertEqual(plan.claude.status, status)
                self.assertEqual(plan.claude.weekly_remaining, expected_weekly)
                self.assertEqual(plan.claude.session_remaining, expected_session)

    def test_exec_neon_preserves_base_environment(self):
        exec_fn = mock.Mock()
        base = {
            "SENTINEL": "keep",
            "ANTHROPIC_API_KEY": "keep too",
            "AGY_CLI_HIDE_LOGO": "0",
        }
        self.assertEqual(self.command([], base_env=base, exec_fn=exec_fn), (0, "", ""))
        exec_fn.assert_called_once_with(
            "agy", ("agy",), {**base, "AGY_CLI_HIDE_LOGO": "1"}
        )
        self.assertEqual(base["AGY_CLI_HIDE_LOGO"], "0")

    def test_exec_pro_uses_fixed_profile_and_retains_neon_environment(self):
        write_json(self.ag_path, ag_cache(weekly=20))
        write_json(self.pro_path, ag_cache())
        exec_fn = mock.Mock()
        base = {
            "SENTINEL": "keep",
            "ANTHROPIC_API_KEY": "keep too",
            "AGY_CLI_HIDE_LOGO": "0",
        }
        original = dict(base)
        self.assertEqual(self.command([], base_env=base, exec_fn=exec_fn), (0, "", ""))
        exec_fn.assert_called_once_with(
            "agy", PRO_COMMAND, {**base, "AGY_CLI_HIDE_LOGO": "1"}
        )
        self.assertEqual(base, original)

    def test_exec_opus_sanitizes_a_copy_of_base_environment(self):
        self.profile.mkdir()
        write_json(self.ag_path, ag_cache(weekly=20))
        exec_fn = mock.Mock()
        base = dict.fromkeys(OPUS_UNSET, "remove") | {
            "SENTINEL": "keep",
            "CLAUDE_CONFIG_DIR": "old",
        }
        original = dict(base)
        self.assertEqual(self.command([], base_env=base, exec_fn=exec_fn), (0, "", ""))
        exec_fn.assert_called_once_with(
            "claude", OPUS_COMMAND, {"SENTINEL": "keep", **self.opus_set}
        )
        self.assertEqual(base, original)

    def test_exec_uses_os_environ_by_default_and_reports_a_missing_binary(self):
        exec_fn = mock.Mock(side_effect=FileNotFoundError)
        with mock.patch.dict(os.environ, {"SENTINEL": "keep"}, clear=True):
            self.assertEqual(
                self.command([], exec_fn=exec_fn),
                (127, "", "ag cockpit: agy not found on PATH\n"),
            )
            exec_fn.assert_called_once_with(
                "agy", ("agy",), {"SENTINEL": "keep", "AGY_CLI_HIDE_LOGO": "1"}
            )
            self.assertEqual(dict(os.environ), {"SENTINEL": "keep"})

    def test_json_is_a_stable_complete_plan_and_does_not_execute(self):
        self.profile.mkdir()
        write_json(self.ag_path, ag_cache(weekly=20))
        write_json(self.claude_path, claude_cache())
        exec_fn = mock.Mock()
        expected = {
            "lane": "opus",
            "model": "claude-opus-5-5",
            "reason": "spillover_weekly_floor",
            "command": list(OPUS_COMMAND),
            "env_set": self.opus_set,
            "env_unset": OPUS_UNSET,
            "antigravity": {
                "status": "fresh",
                "fetched_at": NOW - 60,
                "age_seconds": 60,
                "weekly_remaining": 20,
                "weekly_resets_at": WEEKLY_RESET,
                "session_remaining": 91,
                "session_resets_at": SESSION_RESET,
                "session_live": True,
            },
            "claude": {
                "profile_exists": True,
                "status": "fresh",
                "captured_at": NOW - 60,
                "weekly_remaining": 84.0,
                "weekly_resets_at": WEEKLY_RESET,
                "session_remaining": 100.0,
                "session_resets_at": SESSION_RESET,
            },
        }
        for args in (["--json"], ["--dry-run", "--json"]):
            with self.subTest(args=args):
                self.assertEqual(
                    self.command(args, exec_fn=exec_fn),
                    (0, json.dumps(expected) + "\n", ""),
                )
        exec_fn.assert_not_called()

    def test_dry_run_is_one_line_and_does_not_execute(self):
        exec_fn = mock.Mock()
        result, output, error = self.command(["--dry-run"], exec_fn=exec_fn)
        self.assertEqual(result, 0)
        self.assertEqual(error, "")
        self.assertEqual(len(output.splitlines()), 1)
        for text in ("neon", "antigravity_missing", "agy"):
            self.assertIn(text, output)
        exec_fn.assert_not_called()

    def test_pro_dry_run_json_and_planning_use_only_local_cache_reads(self):
        write_json(self.ag_path, ag_cache(weekly=20))
        write_json(self.pro_path, ag_cache())
        exec_fn = mock.Mock(side_effect=AssertionError("exec"))
        real_open = os.open

        def open_cache(path, flags):
            self.assertIn(path, (self.ag_path, self.pro_path))
            self.assertEqual(flags, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            return real_open(path, flags)

        # Allow only the two named cache reads, never a device or live quota probe.
        with (
            mock.patch.object(os, "open", side_effect=open_cache),
            mock.patch("builtins.open", side_effect=AssertionError("file open")),
            mock.patch.object(io, "open", side_effect=AssertionError("file open")),
            mock.patch.object(socket, "socket", side_effect=AssertionError("network")),
            mock.patch.object(
                subprocess, "Popen", side_effect=AssertionError("process")
            ),
        ):
            self.decide("neon", PRO_REASON, neon_command=PRO_COMMAND)
            self.assertEqual(
                self.command(["--dry-run"], exec_fn=exec_fn),
                (
                    0,
                    f"ag cockpit: neon ({PRO_REASON}): agy --vivesca-profile=pro\n",
                    "",
                ),
            )
            for args in (["--json"], ["--dry-run", "--json"]):
                with self.subTest(args=args):
                    result, output, error = self.command(args, exec_fn=exec_fn)
                    self.assertEqual((result, error), (0, ""))
                    plan = json.loads(output)
                    self.assertEqual(plan["reason"], PRO_REASON)
                    self.assertEqual(plan["command"], list(PRO_COMMAND))
                    self.assertEqual(plan["env_set"], {"AGY_CLI_HIDE_LOGO": "1"})
                    self.assertEqual(plan["env_unset"], [])
                    self.assertEqual(plan["antigravity"]["weekly_remaining"], 20)
                    self.assertEqual(plan["claude"]["status"], "not_checked")
        exec_fn.assert_not_called()

    def test_dispatch_and_default_environment_paths(self):
        self.profile.mkdir()
        write_json(self.ag_path, ag_cache(weekly=20))
        env = {"HERDR_PLUGIN_STATE_DIR": str(self.state), "HOME": str(self.home)}
        with (
            mock.patch.dict(os.environ, env, clear=True),
            mock.patch.object(cockpit.time, "time", return_value=NOW),
        ):
            for fn, args in (
                (quota.main, ["ag", "cockpit", "--json"]),
                (quota.ag_command, ["cockpit", "--dry-run", "--json"]),
            ):
                with self.subTest(fn=fn):
                    code, out, err = self.capture(fn, args)
                    self.assertEqual((code, err), (0, ""))
                    payload = json.loads(out)
                    self.assertEqual(payload["reason"], "spillover_weekly_floor")
                    self.assertEqual(payload["env_set"], self.opus_set)

    def test_missing_state_env_uses_ag_default_without_creating_directory(self):
        with mock.patch.dict(
            os.environ, {"XDG_STATE_HOME": str(self.state)}, clear=True
        ):
            code, out, err = self.capture(cockpit.cockpit_command, ["--json"], now=NOW)
            self.assertEqual((code, err), (0, ""))
            self.assertEqual(json.loads(out)["reason"], "antigravity_missing")
            path = self.state / "herdr" / "plugins" / "terry.herdr-model-lanes"
            self.assertEqual(os.environ["HERDR_PLUGIN_STATE_DIR"], str(path))
            self.assertFalse(path.exists())

    def test_help_and_bad_args_dispatch_without_cache_access(self):
        with mock.patch.object(cockpit, "decide_cockpit_launch") as decide:
            for fn, prefix in (
                (quota.main, ["ag", "cockpit"]),
                (quota.ag_command, ["cockpit"]),
            ):
                with self.subTest(fn=fn):
                    result, stdout, stderr = self.capture(fn, [*prefix, "--help"])
                    self.assertEqual((result, stderr), (0, ""))
                    self.assertTrue(stdout.startswith("usage: ag cockpit"))
                    self.assertIn("--dry-run", stdout)
                    self.assertIn("--json", stdout)
                    result, stdout, stderr = self.capture(fn, [*prefix, "--bogus"])
                    self.assertEqual((result, stdout), (2, ""))
                    self.assertTrue(stderr.startswith("usage: ag cockpit"))
                    self.assertIn("unrecognized arguments: --bogus", stderr)
        decide.assert_not_called()


class CockpitImportTests(unittest.TestCase):
    def run_python(self, code):
        result = subprocess.run(
            [sys.executable, "-B", "-c", code],
            cwd=Path(cockpit.__file__).resolve().parent,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_reserve_floor_matches_quota(self):
        self.assertEqual(
            cockpit.ANTIGRAVITY_WEEKLY_RESERVE_FLOOR,
            quota.ANTIGRAVITY_WEEKLY_RESERVE_FLOOR,
        )
        self.assertEqual(
            cockpit.WEEKLY_SAFETY_FLOOR,
            quota.WEEKLY_SAFETY_FLOOR,
        )
        self.assertEqual(
            cockpit.SURPLUS_RESET_WINDOW_SECS,
            quota.SURPLUS_RESET_WINDOW_SECS,
        )
        for resets_at in (
            None,
            NOW - 60,
            NOW,
            NOW + 66 * 3_600,
            NOW + 48 * 3_600,
            NOW + 24 * 3_600,
            NOW + int(19.7 * 3_600),
            NOW + 6 * 3_600,
            NOW + 3 * 3_600,
            NOW + 3_600,
        ):
            for base_floor in (20, 25):
                with self.subTest(base_floor=base_floor, resets_at=resets_at):
                    self.assertEqual(
                        cockpit.effective_weekly_floor(base_floor, resets_at, NOW),
                        quota.effective_weekly_floor(base_floor, resets_at, NOW),
                    )

    def test_tapered_weekly_floor_near_reset(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_dir = root / "state"
            state_dir.mkdir()
            profile = root / cockpit.CLAUDE_MAIN_PROFILE_DIRNAME
            profile.mkdir()
            write_json(
                state_dir
                / "profiles"
                / cockpit.CLAUDE_MAIN_PROFILE_DIRNAME
                / "claude-statusline.json",
                {
                    "captured_at": NOW - 60,
                    "seven_day": {"utilization": 20, "resets_at": NOW + 4 * 86_400},
                },
            )
            for label, hours_left, weekly_left, expected_lane in (
                ("20% with 66h left spills", 66, 20, "opus"),
                ("21% with 66h left stays on Neon", 66, 21, "neon"),
                ("20% with 48h left spills", 48, 20, "opus"),
                ("11% with 24h left stays on Neon", 24, 11, "neon"),
                ("10% with 24h left spills", 24, 10, "opus"),
                ("12% with 19.7h left stays on Neon", 19.7, 12, "neon"),
                ("8% with 19.7h left spills", 19.7, 8, "opus"),
                ("4% with 6h left stays on Neon", 6, 4, "neon"),
                ("3% with 6h left spills at 3% floor", 6, 3, "opus"),
                ("4% with 3h left stays on Neon", 3, 4, "neon"),
                ("3% with 3h left spills at 3% floor", 3, 3, "opus"),
                ("4% with 1h left stays on Neon", 1, 4, "neon"),
                ("3% with 1h left spills at 3% floor", 1, 3, "opus"),
                ("1% with 1h left spills", 1, 1, "opus"),
                ("0% with 1h left spills", 1, 0, "opus"),
            ):
                with self.subTest(label=label):
                    write_json(
                        state_dir / cockpit.ANTIGRAVITY_CACHE_FILENAME,
                        {
                            "fetched_at": NOW - 60,
                            "gemini_weekly": {
                                "used_percent": 100 - weekly_left,
                                "remaining_percent": weekly_left,
                                "resets_at": NOW + int(hours_left * 3_600),
                                "window_seconds": cockpit.ROUTE_WINDOW_SECONDS,
                            },
                            "gemini_session": {
                                "used_percent": 20,
                                "remaining_percent": 80,
                                "resets_at": SESSION_RESET,
                                "window_seconds": cockpit.SESSION_WINDOW_SECONDS,
                            },
                        },
                    )
                    launch = cockpit.decide_cockpit_launch(
                        state_dir, now=NOW, home_dir=root
                    )
                    self.assertEqual(launch.lane, expected_lane)

    def test_cockpit_does_not_contain_credential_operations(self):
        source = Path(cockpit.__file__).read_text(encoding="utf-8")
        for marker in (".credentials.json", "find-generic-password", "Authorization"):
            with self.subTest(marker=marker):
                self.assertNotIn(marker, source)

    def test_quota_imports_cockpit_only_on_dispatch(self):
        self.run_python("""
import sys
import herdr_model_lanes as quota
assert 'ag_cockpit' not in sys.modules
assert quota.main(['ag', 'usage', '--help']) == 0
assert 'ag_cockpit' not in sys.modules
assert quota.main(['ag', 'cockpit', '--help']) == 0
assert 'ag_cockpit' in sys.modules
""")

    def test_standalone_cockpit_does_not_import_quota(self):
        self.run_python("""
import sys
import ag_cockpit
assert 'herdr_model_lanes' not in sys.modules
""")

    def test_script_cockpit_dispatch_skips_full_runtime(self):
        self.run_python("""
import runpy
import sys
for flag, expected in [('--help', 0), ('--bogus', 2)]:
    sys.argv = ['herdr_model_lanes.py', 'ag', 'cockpit', flag]
    try:
        runpy.run_path(sys.argv[0], run_name='__main__')
    except SystemExit as exc:
        assert exc.code == expected, exc.code
    else:
        raise AssertionError('expected SystemExit')
    assert 'fcntl' not in sys.modules
    assert 'herdr_model_lanes' not in sys.modules
""")
