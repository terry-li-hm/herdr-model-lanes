"""Exercise both wrappers with a stable caller and a deliberately empty PATH."""

import os
import stat
import subprocess
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
BASH = "/bin/bash"
HARNESSES = ("antigravity", "claude")
PAYLOAD = b'{"model":{"display_name":"First model"},"agent_state":"idle"}'
OTHER_PAYLOAD = PAYLOAD.replace(b"First", b"Second")


@pytest.fixture(scope="module", autouse=True)
def require_cache_support():
    if sys.platform != "linux" or not Path(BASH).is_file():
        pytest.skip("render cache needs Linux /proc and Bash 5")
    probe = subprocess.run(
        [
            BASH,
            "-c",
            "(( BASH_VERSINFO[0] >= 5 )) && [[ -n ${EPOCHSECONDS-} && -r /proc/$PPID/stat ]]",
        ],
        check=False,
    )
    if probe.returncode != 0:
        pytest.skip("render cache needs Linux /proc and Bash 5")


@pytest.fixture(params=HARNESSES)
def harness(request):
    return request.param


@pytest.fixture
def env(tmp_path):
    result = os.environ.copy()
    result.pop("MODEL_LANES_RENDER_CACHE", None)
    result.update(
        HERDR_PLUGIN_STATE_DIR=str(tmp_path / "state"),
        MODEL_LANES_STATUSLINE_MIN_INTERVAL="60",
        PYTHONIOENCODING="utf-8",
        NO_COLOR="1",
    )
    return result


def wrapper(harness):
    return ROOT / "bin" / f"{harness}-statusline"


def render(harness, env, payload=PAYLOAD, args=()):
    return subprocess.run(
        [BASH, wrapper(harness), *args],
        env=env,
        input=payload,
        capture_output=True,
        timeout=10,
        check=True,
    ).stdout


def cache_dir(env):
    return Path(env["HERDR_PLUGIN_STATE_DIR"]) / "render-cache"


def starttime(pid):
    return (
        Path(f"/proc/{pid}/stat").read_bytes().rsplit(b")", 1)[1].split()[19].decode()
    )


def cache_path(harness, env, pid=None, ticks=None):
    pid = os.getpid() if pid is None else pid
    ticks = starttime(pid) if ticks is None else ticks
    return cache_dir(env) / f"{harness}-{pid}-{ticks}"


def seed(path, output, *, age=0):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(f"{int(time.time()) - age}\n".encode() + output)


def test_hit_replays_render_without_path(harness, env):
    first = render(harness, env)
    stamp, output = cache_path(harness, env).read_bytes().split(b"\n", 1)
    assert stamp.isdigit()
    assert output == first
    assert render(harness, dict(env, PATH="/nonexistent"), OTHER_PAYLOAD) == first
    assert stat.S_IMODE(cache_dir(env).stat().st_mode) == 0o700
    assert stat.S_IMODE(cache_path(harness, env).stat().st_mode) == 0o600


@pytest.mark.parametrize("terminator", [b"", b"\n\n"])
def test_hit_preserves_arbitrary_bytes(harness, env, terminator):
    cached = b" extra spaces \\ \xff\x00\x00\n\t\x1b[31m" + terminator
    seed(cache_path(harness, env), cached)
    assert render(harness, dict(env, PATH="/nonexistent")) == cached


def test_hit_drains_no_more_than_one_mib(harness, env, tmp_path):
    seed(cache_path(harness, env), b"cached")
    payload_file = tmp_path / "payload"
    payload_file.write_bytes(b"\0" + b"x" * (1024 * 1024) + b"extra")
    with payload_file.open("rb", buffering=0) as stdin:
        result = subprocess.run(
            [BASH, wrapper(harness)],
            env=dict(env, PATH="/nonexistent"),
            stdin=stdin,
            capture_output=True,
            timeout=10,
            check=True,
        )
        assert stdin.read() == b"xextra"
    assert result.stdout == b"cached"


@pytest.mark.parametrize("age", [60, -60], ids=["expired", "future"])
def test_stale_entry_runs_python(harness, env, age):
    path = cache_path(harness, env)
    seed(path, b"stale", age=age)
    output = render(harness, env)
    assert b"First model" in output
    assert path.read_bytes().split(b"\n", 1)[1] == output


def test_starttime_guards_pid_reuse(harness, env):
    old = cache_path(harness, env, ticks=int(starttime(os.getpid())) + 1)
    seed(old, b"from a different process lifetime")
    output = render(harness, env)
    assert b"First model" in output
    assert cache_path(harness, env).read_bytes().split(b"\n", 1)[1] == output


def test_forwarding_ignores_render_cache(harness, env):
    path = cache_path(harness, env)
    seed(path, b"cached")
    previous = path.read_bytes()
    env["MODEL_LANES_RENDER_CACHE"] = str(path)
    downstream = (
        "import sys; sys.stdout.buffer.write(bytes(1) + sys.stdin.buffer.read())"
    )
    args = ("--", sys.executable, "-c", downstream)
    assert render(harness, env, args=args) == b"\0" + PAYLOAD
    assert b"First model" in render(harness, env, args=("--",))
    assert path.read_bytes() == previous


@pytest.mark.parametrize("window", ["0", "not-an-integer", ""])
def test_disabled_window_neither_reads_nor_writes(harness, env, window):
    path = cache_path(harness, env)
    seed(path, b"cached")
    previous = path.read_bytes()
    env.update(
        MODEL_LANES_STATUSLINE_MIN_INTERVAL=window, MODEL_LANES_RENDER_CACHE=str(path)
    )
    assert b"First model" in render(harness, env)
    assert path.read_bytes() == previous


def test_unwritable_state_still_renders(harness, env):
    # A file in place of the directory denies writes even when running as root.
    state = Path(env["HERDR_PLUGIN_STATE_DIR"])
    state.touch()
    result = subprocess.run(
        [BASH, wrapper(harness)],
        env=env,
        input=PAYLOAD,
        capture_output=True,
        timeout=10,
        check=True,
    )
    assert b"First model" in result.stdout
    assert not result.stderr
    assert state.is_file()


def test_comm_with_spaces_and_parens_through_shells(harness, env):
    script = """
import ctypes, os, subprocess, sys

assert ctypes.CDLL(None).prctl(15, b'agent ) test)', 0, 0, 0) == 0
print(os.getpid(), flush=True)
command = [sys.argv[1], sys.argv[2]]
for _ in range(3):
    command = [sys.argv[1], '-c', '"$@"; exit $?', 'shell', *command]
subprocess.run(command, check=True)
"""
    result = subprocess.run(
        [sys.executable, "-c", script, BASH, wrapper(harness)],
        env=env,
        input=PAYLOAD,
        capture_output=True,
        timeout=10,
        check=True,
    )
    pid, output = result.stdout.split(b"\n", 1)
    [path] = cache_dir(env).iterdir()
    prefix, key_pid, ticks = path.name.split("-")
    assert prefix == harness
    assert key_pid == pid.decode()
    assert ticks.isdigit()
    assert path.read_bytes().split(b"\n", 1)[1] == output


def test_harness_keys_never_collide(env):
    outputs = {name: render(name, env) for name in HARNESSES}
    assert set(cache_dir(env).iterdir()) == {
        cache_path(name, env) for name in HARNESSES
    }
    for name, output in outputs.items():
        assert render(name, dict(env, PATH="/nonexistent"), OTHER_PAYLOAD) == output


def test_failed_render_does_not_write(harness, env):
    result = subprocess.run(
        [BASH, wrapper(harness)],
        env=env,
        input=b"invalid JSON",
        capture_output=True,
        timeout=10,
        check=False,
    )
    assert result.returncode == 1
    assert not result.stdout
    assert not cache_dir(env).exists()


def test_prunes_files_with_old_stamp_or_mtime(harness, env, tmp_path):
    directory = cache_dir(env)
    old_stamp = directory / "old-stamp"
    old_mtime = directory / "old-mtime"
    seed(old_stamp, b"old", age=3601)
    seed(old_mtime, b"old")
    timestamp = time.time() - 3601
    os.utime(old_mtime, (timestamp, timestamp))
    fresh = directory / "fresh"
    seed(fresh, b"fresh")
    outside = tmp_path / "outside"
    seed(outside, b"outside", age=3601)
    link = directory / "outside-link"
    link.symlink_to(outside)
    render(harness, env)
    assert set(directory.iterdir()) == {fresh, link, cache_path(harness, env)}
    assert outside.exists()


def test_non_utf8_stdout_bytes_are_cached(harness, env):
    env["PYTHONIOENCODING"] = "utf-16"
    output = render(harness, env)
    assert b"\0" in output
    assert cache_path(harness, env).read_bytes().split(b"\n", 1)[1] == output
    assert render(harness, dict(env, PATH="/nonexistent")) == output
