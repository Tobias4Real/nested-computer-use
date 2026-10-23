"""Test-only enqueue notifications, helper probes, and hold-poll measurements.

This supervisor is launched only by input_events.py; ncu uses the normal Bridge.
The instrumentation intentionally depends on these bridge internals:

* Bridge.call calls status() to capture the receipt epoch immediately before
  entering action_lock. It retains that epoch across the lock wait, unless the
  MCP adapter supplied expected_epoch. No later status read may intervene
  between that capture and lock entry: receipt_epoch is the last status result
  on this request's thread, not a new compositor query at notification time.
* action_lock is a context-managed threading.Lock. A failed nonblocking acquire
  proves the request has reached the queue behind the active action. The lock
  wrapper publishes its signal before the blocking acquire. input_events.py
  reserves press_key("b") as the queued sentinel, waits for the atomic signal,
  checks receipt and MCP epochs, then revokes ownership and checks the original
  epoch-cancellation error. Changing this ordering requires updating both tests.
* wait(seconds, epoch) polls status() on the action thread; its override measures
  those calls without changing the production 10 ms interval. chord() completes
  before helper probes call emit() directly to bypass bridge validation.

Keep these adapters here when bridge internals change; do not add test hooks to
production dispatch, locking, or ownership handling.
"""
import json
from pathlib import Path
import sys
import threading
import time

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
import ncu
from bridge import Bridge


class EnqueueSignalLock:
    def __init__(self, lock, bridge):
        self.lock = lock
        self.bridge = bridge

    def __enter__(self):
        if self.lock.acquire(blocking=False):
            return self
        context = self.bridge.context
        if getattr(context, "queued_key", False):
            # Bridge.call has captured its receipt epoch and is now blocked
            # behind the active action. Publish before waiting for that lock.
            self.bridge.write_json(
                "queued-action.json",
                dict(epoch=context.receipt_epoch, expected_epoch=context.expected_epoch),
            )
        self.lock.acquire()
        return self

    def __exit__(self, *exc):
        self.lock.release()


class ProbeBridge(Bridge):
    def __init__(self, *args):
        super().__init__(*args)
        self.context = threading.local()
        self.action_lock = EnqueueSignalLock(self.action_lock, self)

    def write_json(self, name, value):
        path = Path(self.session["runtime"]) / name
        temporary = path.with_suffix(".tmp")
        temporary.write_text(json.dumps(value))
        temporary.replace(path)

    def call(self, name, args, expected_epoch=None):
        self.context.queued_key = name == "press_key" and args.get("key") == "b"
        self.context.expected_epoch = expected_epoch
        try:
            return super().call(name, args, expected_epoch)
        finally:
            self.context.queued_key = False

    def status(self):
        start = time.perf_counter()
        result = super().status()
        self.context.receipt_epoch = result["epoch"]
        samples = getattr(self.context, "hold_samples", None)
        if samples is not None:
            samples.append((time.perf_counter() - start) * 1000)
        return result

    def wait(self, seconds, epoch):
        self.context.hold_samples = []
        try:
            return super().wait(seconds, epoch)
        finally:
            samples = self.context.hold_samples
            self.context.hold_samples = None
            path = Path(self.session["runtime"]) / "hold-status.jsonl"
            with path.open("a") as stream:
                stream.write(json.dumps(dict(
                    requested_ms=seconds * 1000,
                    status_rpc_ms=samples,
                )) + "\n")

    def chord(self, key, epoch, duration_ms=150):
        super().chord(key, epoch, duration_ms)
        if key != "l":
            return
        assert self.status()["pointer"]["locked"], "helper probe requires active lock"
        checked = []
        for label, op, requested, args, message in [
            ("locked absolute", "move", epoch, dict(x=1, y=1), "mouse_move"),
            ("stale absolute", "move", epoch - 1, dict(x=1, y=1), "ownership revoked"),
            ("stale relative", "relative", epoch - 1, dict(dx=500, dy=500), "ownership revoked"),
        ]:
            try:
                self.emit(op, requested, **args)
            except RuntimeError as error:
                assert message in str(error), f"{label}: {error}"
            else:
                raise AssertionError(f"{label}: unexpectedly accepted by helper")
            checked.append(label)
        self.write_json("helper-probes.json", checked)


if __name__ == "__main__":
    ncu.Bridge = ProbeBridge
    ncu.serve(sys.argv[1], "headless", 1280, 960, None)
