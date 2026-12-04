import contextlib
import io
import json
import os
import stat
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest import mock

import gemini_app_usage as meter
import herdr_model_lanes as quota

NOW = datetime(2026, 7, 13, 12, tzinfo=UTC)


def iso(value):
    return value.isoformat().replace("+00:00", "Z")


def record_args(
    observed=NOW,
    *,
    current=17,
    weekly=42,
    current_in=timedelta(hours=4),
    weekly_in=timedelta(days=2),
    extra="off",
):
    return [
        "record",
        "--current-used",
        str(current),
        "--weekly-used",
        str(weekly),
        "--current-reset",
        iso(observed + current_in),
        "--weekly-reset",
        iso(observed + weekly_in),
        "--extra-usage",
        extra,
        "--observed-at",
        iso(observed),
    ]


class GeminiAppTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.state = self.root / "state"
        self.app_dir = self.state / meter.STATE_NAME
        self.cache = self.app_dir / meter.CACHE_NAME
        self.lock = self.app_dir / meter.LOCK_NAME
        self.enterContext(
            mock.patch.dict(
                os.environ,
                {
                    "HOME": str(self.root),
                    "HERDR_PLUGIN_STATE_DIR": str(self.state),
                },
            )
        )

    def invoke(self, args, now=NOW, *, command="gemini-app"):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = quota.ag_command([command, *args], now=now.timestamp())
        return rc, out.getvalue(), err.getvalue()

    def store(self, *args, now=NOW, **params):
        rc, out, err = self.invoke(record_args(*args, **params), now)
        self.assertEqual(
            (rc, out, err), (0, "Gemini web app observation recorded.\n", "")
        )

    def read(self, *args, now=NOW, code=0):
        rc, out, err = self.invoke([*args, "--json"], now)
        self.assertEqual((rc, err), (code, ""))
        return json.loads(out)

    def test_fresh_report_both_windows_and_advice(self):
        self.store()
        app = self.read()
        self.assertEqual(app["source"], "manual_gemini_web_app")
        self.assertEqual(app["observed_at"], "2026-07-13T12:00:00Z")
        self.assertEqual(app["status"], "fresh")
        self.assertEqual(
            app["current"],
            {
                "used_percent": 17,
                "remaining_percent": 83,
                "resets_at": "2026-07-13T16:00:00Z",
                "status": "fresh",
            },
        )
        self.assertEqual(
            app["weekly"],
            {
                "used_percent": 42,
                "remaining_percent": 58,
                "resets_at": "2026-07-15T12:00:00Z",
                "status": "fresh",
            },
        )
        self.assertEqual(app["extra_usage"], "off")
        self.assertEqual(app["effective_headroom"], "available")
        self.assertIn(
            "existing authorized public/synthetic app work only", app["advice"]
        )
        self.assertIn("do not start work just to use quota", app["advice"])
        rc, text, err = self.invoke([])
        self.assertEqual((rc, err), (0, ""))
        self.assertIn("Gemini web app (manual observation)", text)
        self.assertIn("current (5h) 17% used, 83% remaining", text)
        self.assertIn("weekly 42% used, 58% remaining", text)
        self.assertIn("extra usage observed: off (not baseline quota)", text)
        self.assertIn(app["advice"], text)
        self.assertEqual(stat.S_IMODE(self.cache.stat().st_mode), 0o600)

    def test_shared_root_is_preserved_and_child_is_private(self):
        self.state.mkdir()
        self.state.chmod(0o775)
        original = self.state.stat()
        sentinel = self.state / meter.CACHE_NAME
        sentinel.write_text("not an app cache")
        self.assertEqual(self.read()["status"], "missing")
        self.assertEqual(self.read("history")["samples"], [])
        self.assertFalse(self.app_dir.exists())
        self.store()
        self.assertEqual(self.read()["current"]["remaining_percent"], 83)
        self.assertEqual(len(self.read("history")["samples"]), 1)
        self.assertTrue(os.path.samestat(self.state.stat(), original))
        self.assertEqual(self.state.stat().st_mode, original.st_mode)
        self.assertEqual(stat.S_IMODE(self.state.stat().st_mode), 0o775)
        self.assertEqual(stat.S_IMODE(self.app_dir.stat().st_mode), 0o700)
        for path in (self.app_dir, self.cache, self.lock):
            self.assertEqual(path.stat().st_uid, os.geteuid())
        self.assertEqual(stat.S_IMODE(self.cache.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(self.lock.stat().st_mode), 0o600)
        self.assertEqual(sentinel.read_text(), "not an app cache")
        self.assertEqual(set(self.state.iterdir()), {sentinel, self.app_dir})

    def test_text_uses_local_offset_while_json_keeps_utc(self):
        self.store()
        try:
            with mock.patch.dict(os.environ, {"TZ": "EST5"}):
                time.tzset()
                rc, text, err = self.invoke([])
                self.assertEqual((rc, err), (0, ""))
                self.assertIn("observed 2026-07-13 07:00:00-05:00", text)
                self.assertIn("reset 2026-07-13 11:00:00-05:00", text)
                self.assertIn("reset 2026-07-15 07:00:00-05:00", text)
                self.assertEqual(self.read()["observed_at"], "2026-07-13T12:00:00Z")
                _, text, _ = self.invoke([], NOW + timedelta(hours=4))
                self.assertIn("expired, reset 2026-07-13 11:00:00-05:00", text)
        finally:
            time.tzset()

    def test_stale_reading_has_history_but_no_current_capacity(self):
        self.store()
        self.assertEqual(self.read(now=NOW + timedelta(minutes=59))["status"], "fresh")
        now = NOW + timedelta(hours=1)
        app = self.read(now=now)
        self.assertEqual(app["status"], "stale")
        for key, percent in (("current", 17), ("weekly", 42)):
            window = app[key]
            self.assertEqual(window["status"], "stale")
            self.assertIsNone(window["remaining_percent"])
            self.assertIsNone(window["used_percent"])
            self.assertEqual(
                window["last_observed"],
                {
                    "used_percent": percent,
                    "remaining_percent": 100 - percent,
                },
            )
        self.assertEqual(app["effective_headroom"], "unknown")
        self.assertNotIn("advice", app)
        _, text, _ = self.invoke([], now)
        self.assertIn("current (5h) unknown (stale", text)
        self.assertIn("last observed 17% used, 83% remaining", text)

    def test_windows_expire_independently_even_during_fresh_reading(self):
        for expired in ("current", "weekly"):
            with self.subTest(expired=expired):
                spans = {f"{expired}_in": timedelta(minutes=5)}
                self.store(**spans)
                app = self.read(now=NOW + timedelta(minutes=5))
                other = "weekly" if expired == "current" else "current"
                self.assertEqual(app["status"], "fresh")
                self.assertEqual(app[expired]["status"], "expired")
                self.assertIsNone(app[expired]["remaining_percent"])
                self.assertIn("last_observed", app[expired])
                self.assertEqual(app[other]["status"], "fresh")
                self.assertEqual(app["effective_headroom"], "unknown")
                self.assertNotIn("advice", app)
                self.cache.unlink()

    def test_depleted_and_near_reset_hint_guardrails(self):
        cases = (
            ({"current": 100, "extra": "on"}, "depleted", "current"),
            ({"weekly": 100, "extra": "unknown"}, "depleted", "weekly"),
            ({"current": 0, "weekly": 51}, "available", None),
            ({"weekly_in": timedelta(hours=48, seconds=1)}, "available", None),
        )
        for params, headroom, depleted in cases:
            with self.subTest(params=params):
                self.store(**params)
                app = self.read()
                self.assertEqual(app["effective_headroom"], headroom)
                self.assertEqual(app["extra_usage"], params.get("extra", "off"))
                self.assertNotIn("advice", app)
                if depleted:
                    self.assertEqual(app[depleted]["status"], "depleted")
                    self.assertEqual(app[depleted]["remaining_percent"], 0)
                self.cache.unlink()

    def test_missing_is_unknown_and_does_not_create_state(self):
        app = self.read()
        self.assertEqual(app["status"], "missing")
        self.assertIsNone(app["observed_at"])
        self.assertIsNone(app["current"])
        self.assertIsNone(app["weekly"])
        self.assertEqual(app["effective_headroom"], "unknown")
        self.assertEqual(app["extra_usage"], "unknown")
        self.assertEqual(self.read("history")["samples"], [])
        self.assertFalse(self.state.exists())

    def test_defaults_and_normalizes_offset_timestamps(self):
        args = record_args()[:-2]
        args[args.index("--current-reset") + 1] = "2026-07-13T21:30+05:30"
        args[args.index("--weekly-reset") + 1] = "2026-07-15T08:00:00-0400"
        self.assertEqual(self.invoke(args)[0], 0)
        history = self.read("history")
        self.assertEqual(history["status"], "historical")
        self.assertEqual(
            history["samples"],
            [
                {
                    "observed_at": "2026-07-13T12:00:00Z",
                    "current_used": 17,
                    "weekly_used": 42,
                    "current_reset": "2026-07-13T16:00:00Z",
                    "weekly_reset": "2026-07-15T12:00:00Z",
                    "extra_usage": "off",
                }
            ],
        )

    def test_invalid_inputs_are_rejected_without_echo_or_overwrite(self):
        self.store()
        before = self.cache.read_bytes()
        invalid = (
            ("--current-used", "true"),
            ("--weekly-used", "42.0"),
            ("--current-used", "-1"),
            ("--weekly-used", "101"),
            ("--current-used", "private-marker"),
            ("--extra-usage", "private-marker"),
            ("--current-reset", "2026-07-13T16:00:00"),
            ("--current-reset", "2026-07-13T16:00:00+00:99"),
            ("--weekly-reset", "2026-07-32T16:00:00Z"),
            ("--current-reset", "2026-07-13T16:00:00Z\n"),
            ("--observed-at", "2026-07-13T12:01:01Z"),
            ("--current-reset", "2026-07-13T12:00:00Z"),
            ("--weekly-reset", "2026-07-13T11:59:59Z"),
            ("--current-reset", "2026-07-13T17:05:01Z"),
            ("--weekly-reset", "2026-07-20T12:05:01Z"),
            ("--observed-at", "0001-01-01T00:00:00+01:00"),
        )
        for option, value in invalid:
            with self.subTest(option=option, value=value):
                args = record_args()
                args[args.index(option) + 1] = value
                rc, out, err = self.invoke(args)
                self.assertEqual((rc, out), (2, ""))
                self.assertNotIn("private-marker", err)
                self.assertEqual(self.cache.read_bytes(), before)
        rc, out, err = self.invoke([*record_args(), "--unexpected-color=violet-marker"])
        self.assertEqual((rc, out), (2, ""))
        self.assertNotIn("violet-marker", err)
        rc, out, _ = self.invoke([*record_args(), "--current-used", "17"])
        self.assertEqual((rc, out), (2, ""))
        self.assertEqual(self.cache.read_bytes(), before)

    def test_skew_and_reset_tolerance_allowance(self):
        self.store(
            NOW + timedelta(seconds=60),
            current_in=timedelta(hours=5, minutes=5),
            weekly_in=timedelta(days=7, minutes=5),
        )
        self.assertEqual(self.read()["observed_at"], "2026-07-13T12:01:00Z")

    def test_duplicate_conflict_old_sample_and_chronological_history(self):
        self.store(NOW - timedelta(minutes=1))
        self.store(current=18)
        before = self.cache.stat().st_ino, self.cache.read_bytes()
        duplicate = record_args(current=18)
        duplicate[-1] = "2026-07-13T13:00:00+01:00"
        self.assertEqual(self.invoke(duplicate)[0], 0)
        self.assertEqual(self.invoke(record_args(current=19))[0], 2)
        self.assertEqual(self.invoke(record_args(NOW - timedelta(minutes=2)))[0], 2)
        self.assertEqual((self.cache.stat().st_ino, self.cache.read_bytes()), before)
        samples = self.read("history")["samples"]
        self.assertEqual([sample["current_used"] for sample in samples], [17, 18])
        self.assertEqual(
            [sample["observed_at"] for sample in samples],
            [
                "2026-07-13T11:59:00Z",
                "2026-07-13T12:00:00Z",
            ],
        )

    def test_history_cap_and_concurrent_duplicates(self):
        start = NOW - timedelta(seconds=130)
        for step in range(129):
            self.store(start + timedelta(seconds=step))
        sample = meter.Sample(
            NOW, 17, 42, NOW + timedelta(hours=1), NOW + timedelta(days=1), "off"
        )
        with ThreadPoolExecutor(max_workers=4) as pool:
            futures = [
                pool.submit(meter._record, self.state, sample, NOW) for _ in range(7)
            ]
            for future in futures:
                future.result(timeout=5)
        samples = self.read("history")["samples"]
        self.assertEqual(len(samples), 128)
        self.assertEqual(samples[0]["observed_at"], iso(start + timedelta(seconds=2)))
        self.assertEqual(samples[-1]["observed_at"], iso(NOW))
        self.assertEqual(sum(entry["observed_at"] == iso(NOW) for entry in samples), 1)

    def test_malformed_state_fails_closed_without_leaking_contents(self):
        self.store()
        raw = self.cache.read_bytes()
        valid = json.loads(raw)[0]
        invalid = [
            b"[private-marker]",
            b"[]",
            b"{" * (meter.MAX_BYTES + 1),
            b"\xff",
            raw.replace(b'"current_used":17', b'"current_used":20,"current_used":17'),
        ]
        for field, value in (
            ("current_used", True),
            ("weekly_used", 42.0),
            ("weekly_used", "42"),
            ("current_reset", 0),
            ("observed_at", "2026-07-13T12:00:00+00:00"),
            ("extra_usage", ["off"]),
            ("unexpected", "private-marker"),
        ):
            invalid.append(json.dumps([{**valid, field: value}]).encode())
        for entries in ([valid, valid], [None], [valid] * (meter.HISTORY_LIMIT + 1)):
            invalid.append(json.dumps(entries).encode())
        for index, content in enumerate(invalid):
            with self.subTest(index=index):
                self.cache.write_bytes(content)
                app = self.read(code=1)
                self.assertEqual(app["status"], "unavailable")
                self.assertEqual(app["effective_headroom"], "unknown")
                self.assertEqual(self.read("history", code=1)["samples"], [])
                rc, out, err = self.invoke(record_args(NOW + timedelta(seconds=1)))
                self.assertEqual((rc, out), (1, ""))
                self.assertNotIn("private-marker", err)
                self.assertEqual(self.cache.read_bytes(), content)

    def test_unsafe_state_files_and_directory(self):
        self.store()
        decoy = self.root / "decoy.json"
        self.cache.rename(decoy)
        before = decoy.read_bytes()
        for make in (
            lambda: self.cache.symlink_to(decoy),
            lambda: os.mkfifo(self.cache, 0o600),
        ):
            make()
            self.assertEqual(self.read(code=1)["status"], "unavailable")
            self.assertEqual(self.invoke(record_args())[0], 1)
            self.cache.unlink()
        decoy.rename(self.cache)
        self.cache.chmod(0o644)
        self.assertEqual(self.read(code=1)["status"], "unavailable")
        self.assertEqual(self.invoke(record_args())[0], 1)
        self.assertEqual(self.cache.read_bytes(), before)
        self.cache.chmod(0o600)
        self.lock.unlink()
        self.lock.symlink_to(self.cache)
        self.assertEqual(self.invoke(record_args())[0], 1)
        self.assertEqual(self.cache.read_bytes(), before)

    def test_unsafe_root_and_child_fail_closed_without_repair(self):
        self.store()
        observed = NOW + timedelta(seconds=1)
        before = self.cache.read_bytes()
        for path, mode in ((self.state, 0o777), (self.app_dir, 0o770)):
            with self.subTest(path=path.name):
                original = stat.S_IMODE(path.stat().st_mode)
                path.chmod(mode)
                self.assertEqual(self.read(code=1)["status"], "unavailable")
                self.assertEqual(self.invoke(record_args(observed))[0], 1)
                self.assertEqual(self.cache.read_bytes(), before)
                self.assertEqual(stat.S_IMODE(path.stat().st_mode), mode)
                path.chmod(original)
        # Simulate a foreign owner without chown or privileged system operations.
        with mock.patch.object(meter.os, "geteuid", return_value=os.geteuid() + 1):
            self.assertEqual(self.read(code=1)["status"], "unavailable")
            self.assertEqual(self.invoke(record_args(observed))[0], 1)
        real_stat = os.stat

        def foreign_child(name, *args, **kwargs):
            info = real_stat(name, *args, **kwargs)
            if name == meter.STATE_NAME and kwargs.get("dir_fd") is not None:
                fields = list(info)
                fields[4] = os.geteuid() + 1  # st_uid in the stat sequence
                return os.stat_result(fields)
            return info

        with mock.patch.object(meter.os, "stat", side_effect=foreign_child):
            self.assertEqual(self.read(code=1)["status"], "unavailable")
            self.assertEqual(self.invoke(record_args(observed))[0], 1)
        self.assertEqual(self.cache.read_bytes(), before)

    def test_root_and_child_symlinks_are_refused(self):
        self.store()
        before = self.cache.read_bytes()
        for path in (self.state, self.app_dir):
            with self.subTest(path=path.name):
                relative_cache = self.cache.relative_to(path)
                moved = self.root / "moved"
                path.rename(moved)
                path.symlink_to(moved, target_is_directory=True)
                self.assertEqual(self.read(code=1)["status"], "unavailable")
                self.assertEqual(
                    self.invoke(record_args(NOW + timedelta(seconds=1)))[0], 1
                )
                self.assertTrue(path.is_symlink())
                self.assertEqual((moved / relative_cache).read_bytes(), before)
                path.unlink()
                moved.rename(path)

    def test_replaced_root_or_child_during_commit_cannot_receive_write(self):
        self.store()
        before = self.cache.read_bytes()
        sync = os.fsync
        moved = self.root / "moved"
        for path in (self.state, self.app_dir):
            with self.subTest(path=path.name):

                def replace_during_sync(fd, path=path):
                    sync(fd)
                    path.rename(moved)
                    path.mkdir(mode=0o700)

                with mock.patch.object(
                    meter.os, "fsync", side_effect=replace_during_sync
                ):
                    self.assertEqual(
                        self.invoke(record_args(NOW + timedelta(seconds=1)))[0], 1
                    )
                self.assertEqual(list(path.iterdir()), [])
                path.rmdir()
                moved.rename(path)
                self.assertEqual(self.cache.read_bytes(), before)
                self.assertEqual(set(self.app_dir.iterdir()), {self.cache, self.lock})

    def test_replaced_child_during_read_cannot_report_capacity(self):
        self.store()
        original_load = meter._load
        moved = self.root / "moved"

        def replace_during_load(dir_fd, at):
            result = original_load(dir_fd, at)
            self.app_dir.rename(moved)
            self.app_dir.mkdir(mode=0o700)
            return result

        with mock.patch.object(meter, "_load", side_effect=replace_during_load):
            app = self.read(code=1)
        self.assertEqual(app["effective_headroom"], "unknown")
        self.assertEqual(app["status"], "unavailable")
        self.assertEqual(list(self.app_dir.iterdir()), [])
        self.assertTrue((moved / self.cache.name).is_file())

    def test_state_replaced_during_write_is_not_overwritten(self):
        self.store()
        decoy = self.root / "decoy.json"
        decoy.write_bytes(b"private-marker")
        sync = os.fsync

        def replace_during_sync(fd):
            sync(fd)
            self.cache.unlink()
            self.cache.symlink_to(decoy)

        with mock.patch.object(meter.os, "fsync", side_effect=replace_during_sync):
            rc, out, err = self.invoke(record_args(NOW + timedelta(seconds=1)))
        self.assertEqual((rc, out), (1, ""))
        self.assertNotIn("private-marker", err)
        self.assertTrue(self.cache.is_symlink())
        self.assertEqual(decoy.read_bytes(), b"private-marker")
        self.assertEqual(set(self.app_dir.iterdir()), {self.cache, self.lock})

    def test_read_and_write_errors_do_not_echo_or_erase(self):
        self.store()
        before = self.cache.read_bytes()
        with mock.patch.object(
            meter.os, "replace", side_effect=PermissionError("private-marker")
        ):
            rc, out, err = self.invoke(record_args(NOW + timedelta(seconds=1)))
        self.assertEqual((rc, out), (1, ""))
        self.assertNotIn("private-marker", err)
        self.assertEqual(self.cache.read_bytes(), before)
        self.assertEqual(set(self.app_dir.iterdir()), {self.cache, self.lock})
        with mock.patch.object(
            meter.os, "open", side_effect=PermissionError("private-marker")
        ):
            self.assertEqual(self.read(code=1)["status"], "unavailable")
            self.assertEqual(self.read("history", code=1)["samples"], [])

    def test_standalone_commands_do_not_call_providers_or_home(self):
        assertions = AssertionError("standalone meter tried a non-cache path")
        for obj, name in (
            (quota, "collect_usage"),
            (quota, "resolve_route"),
            (quota, "refresh"),
            (Path, "home"),
        ):
            self.enterContext(mock.patch.object(obj, name, side_effect=assertions))
        for target in ("socket.socket", "socket.create_connection", "subprocess.Popen"):
            self.enterContext(mock.patch(target, side_effect=assertions))
        with mock.patch.object(meter, "_now", return_value=NOW):
            for args in (record_args(), ["--json"], ["history", "--json"]):
                out, err = io.StringIO(), io.StringIO()
                with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                    self.assertEqual(quota.main(["ag", "gemini-app", *args]), 0)
                self.assertEqual(err.getvalue(), "")
                self.assertTrue(out.getvalue())

    def test_usage_opt_in_preserves_provider_rows_and_recommendation(self):
        epoch = int(NOW.timestamp())
        rows = [
            quota.UsageRow("codex", "Codex weekly (Cx)", None, False, "unavailable"),
            quota.UsageRow(
                "antigravity",
                "Antigravity Gemini (Ag)",
                quota.QuotaWindow(10, 90, epoch + 7200),
                True,
                None,
            ),
            quota.UsageRow(
                "claude",
                "Claude weekly (Cl)",
                quota.QuotaWindow(9, 91, epoch + 7200),
                False,
                None,
            ),
        ]
        collect = self.enterContext(
            mock.patch.object(quota, "collect_usage", return_value=rows)
        )
        modes = ([], ["--plan"], ["--json"], ["--json", "--plan", "--refresh"])
        without = [self.invoke(mode, command="usage") for mode in modes]
        self.assertFalse(self.state.exists())
        self.state.mkdir()
        self.state.chmod(0o775)
        self.assertEqual(
            [self.invoke(mode, command="usage") for mode in modes], without
        )
        self.assertEqual(list(self.state.iterdir()), [])
        self.store()
        for mode, (old_rc, plain, old_err) in zip(modes, without):
            with self.subTest(mode=mode):
                rc, out, err = self.invoke(mode, command="usage")
                self.assertEqual((rc, err), (old_rc, old_err))
                if "--plan" in mode:
                    collect.assert_called_with(
                        "--refresh" in mode, self.state, epoch, prefer_weekly=True
                    )
                else:
                    collect.assert_called_with("--refresh" in mode, self.state, epoch)
                if "--json" in mode:
                    data = json.loads(out)
                    app = data.pop("gemini_app")
                    self.assertEqual(app["current"]["remaining_percent"], 83)
                    self.assertEqual(
                        list(data["providers"]), list(json.loads(plain)["providers"])
                    )
                    self.assertEqual(data, json.loads(plain))
                    self.assertEqual("advice" in app, "--plan" in mode)
                else:
                    self.assertEqual(plain, out.rsplit("\n", 2)[0] + "\n")
                    self.assertIn("Gemini web app (manual observation):", out)
                    self.assertEqual(
                        "public/synthetic app work" in out, "--plan" in mode
                    )
        self.cache.write_text("corrupt-private-marker")
        for mode, (old_rc, plain, old_err) in zip(modes, without):
            with self.subTest(corrupt_mode=mode):
                rc, out, err = self.invoke(mode, command="usage")
                self.assertEqual((rc, err), (old_rc, old_err))
                self.assertNotIn("private-marker", out)
                if "--json" in mode:
                    data = json.loads(out)
                    app = data.pop("gemini_app")
                    self.assertEqual(app["status"], "unavailable")
                    self.assertEqual(app["effective_headroom"], "unknown")
                    self.assertIsNone(app["current"])
                    self.assertIsNone(app["weekly"])
                    self.assertNotIn("advice", app)
                    self.assertEqual(data, json.loads(plain))
                else:
                    self.assertEqual(
                        out,
                        plain
                        + "Gemini web app (manual observation): unavailable; baseline headroom unknown\n",
                    )

    def test_app_does_not_make_unavailable_providers_available(self):
        self.store()
        rows = [
            quota.UsageRow("codex", "Codex weekly (Cx)", None, False, "unavailable")
        ]
        now = NOW + timedelta(hours=1)
        with mock.patch.object(quota, "collect_usage", return_value=rows):
            rc, out, err = self.invoke(["--plan", "--json"], now, command="usage")
        self.assertEqual((rc, err), (1, ""))
        data = json.loads(out)
        self.assertEqual(data["providers"]["codex"]["state"], "unknown")
        self.assertIn("quota state unavailable", data["recommendation"])
        self.assertEqual(data["gemini_app"]["effective_headroom"], "unknown")
        self.assertNotIn("advice", data["gemini_app"])
