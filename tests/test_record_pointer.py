"""Real X11 recording tests use a separate Xvfb, never the user's desktop."""

import importlib.util
import io
import json
import os
from pathlib import Path
import select
import shutil
import signal
import subprocess
import sys
import time
from types import SimpleNamespace

import pytest

pytest.importorskip("Xlib")
from Xlib import X, display
from Xlib.ext import xtest


SCRIPT = Path(__file__).parents[1] / "research/probes/record_pointer.py"
spec = importlib.util.spec_from_file_location("record_pointer", SCRIPT)
recorder = importlib.util.module_from_spec(spec)
spec.loader.exec_module(recorder)


def test_event_allowlist_and_server_clock_wrap():
    stream = io.StringIO()
    writer = recorder.PointerWriter(stream)
    writer.event(SimpleNamespace(type=X.KeyPress, detail=38, secret="must not be stored"))
    writer.event(SimpleNamespace(type=X.MotionNotify, time=0xFFFFFFFE, root_x=10, root_y=20))
    writer.event(SimpleNamespace(type=X.ButtonPress, time=2, root_x=11, root_y=21, detail=1))
    assert [json.loads(line) for line in stream.getvalue().splitlines()] == [
        {"type": "move", "t_ms": 0, "x": 10, "y": 20},
        {"type": "button_down", "t_ms": 4, "x": 11, "y": 21, "button": 1},
    ]


def test_server_ending_early_is_not_reported_as_time_limit(monkeypatch, tmp_path):
    # Model a clean EndOfData from the backend, without using a real display.
    def connection(name):
        return SimpleNamespace(
            has_extension=lambda name: True,
            record_create_context=lambda *args: 1,
            sync=lambda: None,
            flush=lambda: None,
            screen=lambda: SimpleNamespace(width_in_pixels=800, height_in_pixels=600),
            record_enable_context=lambda context, receive: receive(
                SimpleNamespace(category=recorder.record.StartOfData)),
            record_disable_context=lambda context: None,
            record_free_context=lambda context: None,
            close=lambda: None,
        )
    monkeypatch.setenv("DISPLAY", ":99")
    monkeypatch.setenv("XDG_SESSION_TYPE", "x11")
    monkeypatch.setattr(recorder.display, "Display", connection)
    path = tmp_path / "early.jsonl"
    recorder.record_pointer(path, 600)
    end = json.loads(path.read_text().splitlines()[-1])
    assert end["reason"] == "server_stopped"
    assert end["duration_seconds"] < 5


@pytest.fixture
def isolated_x11():
    executable = os.environ.get("TINE_TEST_XVFB") or shutil.which("Xvfb")
    if not executable:
        pytest.skip("Xvfb needed for integration test; the real desktop is never used")
    read_fd, write_fd = os.pipe()
    server = subprocess.Popen(
        [executable, "-displayfd", str(write_fd), "-screen", "0", "800x600x24", "-nolisten", "tcp", "-ac"],
        pass_fds=(write_fd,), stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
    )
    os.close(write_fd)
    try:
        assert select.select([read_fd], [], [], 5)[0], "Xvfb did not start"
        number = os.read(read_fd, 100).decode().strip()
        assert number.isdigit(), "Xvfb did not return a display number"
        yield dict(os.environ, DISPLAY=f":{number}", XDG_SESSION_TYPE="x11")
    finally:
        os.close(read_fd)
        server.terminate()
        try:
            server.communicate(timeout=5)
        except subprocess.TimeoutExpired:
            server.kill()
            server.communicate(timeout=5)


def start_capture(env, path, seconds="5"):
    process = subprocess.Popen(
        [sys.executable, str(SCRIPT), "--output", str(path), "--seconds", seconds],
        env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    ready = select.select([process.stdout], [], [], 8)[0]
    line = process.stdout.readline() if ready else ""
    if not line.startswith("RECORDING"):
        process.kill()
        out, err = process.communicate(timeout=5)
        pytest.fail(f"Recorder did not start: {line} {out} {err}")
    return process


def test_real_capture_excludes_keyboard_and_stops(isolated_x11, tmp_path):
    path = tmp_path / "sample.jsonl"
    process = start_capture(isolated_x11, path)
    x = display.Display(isolated_x11["DISPLAY"])
    try:
        xtest.fake_input(x, X.MotionNotify, x=123, y=234)
        xtest.fake_input(x, X.ButtonPress, detail=1)
        xtest.fake_input(x, X.ButtonRelease, detail=1)
        xtest.fake_input(x, X.KeyPress, detail=38)
        xtest.fake_input(x, X.KeyRelease, detail=38)
        xtest.fake_input(x, X.MotionNotify, x=223, y=334)
        x.sync()
        deadline = time.monotonic() + 3
        while len(path.read_text().splitlines()) < 5 and time.monotonic() < deadline:
            time.sleep(0.01)
        process.send_signal(signal.SIGINT)
        out, err = process.communicate(timeout=8)
        assert process.returncode == 0, (out, err)
        rows = [json.loads(line) for line in path.read_text().splitlines()]
        assert rows[0]["width"] == 800
        assert rows[0]["height"] == 600
        events = rows[1:-1]
        assert [e["type"] for e in events] == ["move", "button_down", "button_up", "move"]
        assert (events[0]["x"], events[0]["y"]) == (123, 234)
        assert (events[-1]["x"], events[-1]["y"]) == (223, 334)
        assert rows[-1]["reason"] == "SIGINT"
        assert rows[-1]["events"] == 4
        assert path.stat().st_mode & 0o777 == 0o600
        xtest.fake_input(x, X.MotionNotify, x=10, y=10)
        x.sync()
        assert len(path.read_text().splitlines()) == len(rows)
    finally:
        x.close()
        if process.poll() is None:
            process.kill()
            process.communicate(timeout=5)


def test_time_limit_and_refuses_overwrite(isolated_x11, tmp_path):
    path = tmp_path / "timed.jsonl"
    process = start_capture(isolated_x11, path, "0.15")
    out, err = process.communicate(timeout=8)
    assert process.returncode == 0, (out, err)
    original = path.read_bytes()
    assert json.loads(original.splitlines()[-1])["reason"] == "time_limit"
    result = subprocess.run(
        [sys.executable, str(SCRIPT), "--output", str(path), "--seconds", "0.1"],
        env=isolated_x11, capture_output=True, timeout=8,
    )
    assert result.returncode != 0
    assert path.read_bytes() == original


def test_refuses_dangling_symlink(isolated_x11, tmp_path):
    target = tmp_path / "target.jsonl"
    link = tmp_path / "link.jsonl"
    link.symlink_to(target)
    result = subprocess.run(
        [sys.executable, str(SCRIPT), "--output", str(link), "--seconds", "0.1"],
        env=isolated_x11, capture_output=True, timeout=8,
    )
    assert result.returncode != 0
    assert not target.exists()


@pytest.mark.parametrize("seconds", ["0", "-1", "nan", "inf", "3601"])
def test_invalid_duration_does_not_start(seconds, tmp_path):
    path = tmp_path / "invalid.jsonl"
    result = subprocess.run(
        [sys.executable, str(SCRIPT), "--output", str(path), "--seconds", seconds],
        capture_output=True, timeout=5,
    )
    assert result.returncode == 2
    assert not path.exists()
