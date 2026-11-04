#!/usr/bin/env python3
"""Record pointer events from a local X11 desktop, without browser hooks.

Requires python-xlib. Start explicitly; stop with Ctrl+C or the time limit.
Only X11 ButtonPress, ButtonRelease and MotionNotify are selected. No keyboard
events, window names, page content or screenshots are requested.
"""

import argparse
from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import signal
import threading
import time

from Xlib import X, display
from Xlib.ext import record
from Xlib.protocol import rq


EVENT_NAMES = {
    X.MotionNotify: "move",
    X.ButtonPress: "button_down",
    X.ButtonRelease: "button_up",
}


class PointerWriter:
    """Write an allowlisted event schema; unwrap the X server's 32-bit clock."""

    def __init__(self, stream):
        self.stream = stream
        self.previous_time = None
        self.elapsed_ms = 0
        self.count = 0

    def write(self, item):
        self.stream.write(json.dumps(item, separators=(",", ":")) + "\n")
        self.stream.flush()

    def event(self, event):
        kind = EVENT_NAMES.get(event.type)
        if kind is None:
            return
        current = event.time
        if self.previous_time is not None:
            delta = (current - self.previous_time) & 0xFFFFFFFF
            if delta > 0x7FFFFFFF:
                raise RuntimeError("X server event timestamps moved backwards")
            self.elapsed_ms += delta
        self.previous_time = current
        item = {"type": kind, "t_ms": self.elapsed_ms,
                "x": event.root_x, "y": event.root_y}
        if event.type != X.MotionNotify:
            item["button"] = event.detail
        self.write(item)
        self.count += 1


def record_pointer(output, seconds):
    """Observe pointer events until interrupted. Never inject input."""
    if os.environ.get("XDG_SESSION_TYPE") == "wayland":
        raise RuntimeError("This recorder needs an X11 desktop; Xwayland cannot observe the whole Wayland desktop")
    display_name = os.environ.get("DISPLAY", "")
    if not (display_name.startswith(":") or display_name.startswith("unix:")):
        raise RuntimeError("Set DISPLAY to a local X11 display, for example :0.0")

    stop = threading.Event()
    started = threading.Event()
    failures = []
    control = display.Display(display_name)
    data = None
    context = None
    worker = None
    old_handlers = {}
    began = time.monotonic()
    reason = "server_stopped"
    try:
        if not control.has_extension("RECORD"):
            raise RuntimeError("The X server does not provide the RECORD extension")
        data = display.Display(display_name)
        context = control.record_create_context(0, [record.AllClients], [{
            "core_requests": (0, 0), "core_replies": (0, 0),
            "ext_requests": (0, 0, 0, 0), "ext_replies": (0, 0, 0, 0),
            "delivered_events": (0, 0),
            "device_events": (X.ButtonPress, X.MotionNotify),
            "errors": (0, 0), "client_started": False, "client_died": False,
        }])
        control.sync()
        output.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        # O_EXCL also refuses existing files and symlinks; recordings are private.
        fd = os.open(output, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            writer = PointerWriter(stream)
            screen = control.screen()
            writer.write({"type": "metadata", "format": "tine.pointer.v1",
                          "backend": "x11-record",
                          "started_at": datetime.now(timezone.utc).isoformat(),
                          "width": screen.width_in_pixels,
                          "height": screen.height_in_pixels,
                          "time_origin": "first_pointer_event",
                          "scope": "whole_local_X11_desktop",
                          "limit_seconds": seconds})

            def receive(reply):
                if reply.category == record.StartOfData:
                    started.set()
                    return
                if reply.category != record.FromServer:
                    return
                if reply.client_swapped:
                    raise RuntimeError("Unexpected byte order in X11 recording")
                pending = reply.data
                while pending:
                    event, pending = rq.EventField(None).parse_binary_value(
                        pending, data.display, None, None)
                    writer.event(event)

            def collect():
                try:
                    data.record_enable_context(context, receive)
                except Exception as exc:
                    # The main thread owns error reporting and cleanup.
                    failures.append(exc)
                finally:
                    stop.set()

            def interrupted(signum, frame):
                nonlocal reason
                reason = signal.Signals(signum).name
                stop.set()

            for signum in (signal.SIGINT, signal.SIGTERM):
                old_handlers[signum] = signal.signal(signum, interrupted)
            worker = threading.Thread(target=collect, daemon=True)
            worker.start()
            deadline = time.monotonic() + 5
            while not started.wait(0.05):
                if stop.is_set():
                    raise RuntimeError("Recorder stopped before it became ready") from (failures[0] if failures else None)
                if time.monotonic() >= deadline:
                    raise RuntimeError("X11 recorder did not become ready within 5 seconds")
            began = time.monotonic()
            print(f"RECORDING pointer only: {output}", flush=True)
            print(f"Stop with Ctrl+C; automatic stop after {seconds:g} seconds.", flush=True)
            if not stop.wait(seconds):
                reason = "time_limit"
            control.record_disable_context(context)
            control.flush()
            worker.join(5)
            if worker.is_alive():
                raise RuntimeError("X11 recorder did not stop; the partial recording has no end marker")
            if failures:
                raise RuntimeError("Pointer recording failed; inspect the partial recording") from failures[0]
            writer.write({"type": "end", "reason": reason, "events": writer.count,
                          "duration_seconds": round(time.monotonic() - began, 3)})
            print(f"STOPPED: saved {writer.count} pointer events to {output}", flush=True)
    finally:
        if context is not None:
            control.record_disable_context(context)
            control.sync()
        if worker is not None and worker.is_alive():
            worker.join(5)
        if context is not None:
            control.record_free_context(context)
        if data is not None and (worker is None or not worker.is_alive()):
            data.close()
        control.close()
        for signum, handler in old_handlers.items():
            signal.signal(signum, handler)


def positive_seconds(value):
    number = float(value)
    if not math.isfinite(number) or number <= 0 or number > 3600:
        raise argparse.ArgumentTypeError("seconds must be finite and between 0 and 3600 (exclusive of 0)")
    return number


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, help="new JSONL file; existing files are never overwritten")
    parser.add_argument("--seconds", type=positive_seconds, default=600,
                        help="automatic stop, in seconds (default: 600; maximum: 3600)")
    args = parser.parse_args()
    output = args.output or Path.cwd() / "pointer-captures" / (
        datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S.%fZ") + ".jsonl")
    try:
        record_pointer(output.absolute(), args.seconds)
    except (OSError, RuntimeError) as exc:
        parser.exit(1, f"Recording failed: {exc}\n")


if __name__ == "__main__":
    main()
