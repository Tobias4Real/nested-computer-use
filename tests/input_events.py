"""Application-level pointer and timed-key guarantees in fresh isolated sessions."""
import concurrent.futures
import json
from pathlib import Path
import statistics
import subprocess
import sys
import tempfile
import time

from mcp_client import Client, ROOT

sys.path.insert(0, str(ROOT / "src"))
from ncu import request

APP = "input-fixture"
ARTIFACTS = ROOT / "build/validation"


def until(check, description, timeout=5):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = check()
        if value:
            return value
        time.sleep(.01)
    raise AssertionError(f"Timed out waiting for {description}")


def build_fixture():
    protocol = "/usr/share/wayland-protocols/stable/xdg-shell/xdg-shell.xml"
    generated = ROOT / "build/input-protocols"
    generated.mkdir(parents=True, exist_ok=True)
    for mode, suffix in [("client-header", "h"), ("private-code", "c")]:
        subprocess.run(
            ["wayland-scanner", mode, protocol, str(generated / f"xdg-shell.{suffix}")],
            check=True,
        )
    flags = subprocess.check_output(
        ["pkg-config", "--cflags", "--libs", "wayland-client"], text=True,
    ).split()
    sources = [
        "tests/input_fixture.c",
        "build/input-protocols/xdg-shell.c",
        "build/protocols/pointer-constraints-unstable-v1.c",
        "build/protocols/relative-pointer-unstable-v1.c",
    ]
    subprocess.run(
        ["cc", "-g", "-Wall", "-Wno-unused-parameter", "-Ibuild/protocols",
         "-Ibuild/input-protocols", *sources, "-o", "build/input-fixture", *flags],
        cwd=ROOT, check=True,
    )


class Fixture:
    def __init__(self, scale):
        self.scale = scale
        self.client = None
        self.supervisor = None
        self.temporary = tempfile.TemporaryDirectory(prefix="ncu-input-test-")
        self.session = Path(self.temporary.name) / "session/session.json"
        self.events_path = self.session.parent / "input-events.jsonl"
        self.queue_signal = self.session.parent / "queued-action.json"
        self.queue_receipts = []

    def __enter__(self):
        log = self.session.parent.parent / "supervisor.log"
        try:
            with log.open("w") as stream:
                self.supervisor = subprocess.Popen(
                    ["/usr/bin/python3", str(ROOT / "tests/input_supervisor.py"),
                     str(self.session.parent)],
                    stdout=stream, stderr=subprocess.STDOUT,
                )
            until(self.session.exists, "instrumented session startup")
            request(self.session, dict(op="resize", width=1280, height=960, scale=self.scale))
            request(self.session, dict(op="launch", command=[str(ROOT / "build/input-fixture")]))
            until(
                lambda: any(w["app_id"] == APP for w in self.status()["windows"]),
                "input fixture window",
            )
            self.client = Client(self.session)
            return self
        except BaseException:
            self.__exit__(*sys.exc_info())
            raise

    def __exit__(self, *exc):
        try:
            if self.client and not self.client.process.stdin.closed:
                self.client.close()
        finally:
            if self.supervisor:
                self.supervisor.terminate()
                self.supervisor.wait(timeout=5)
            # Preserve evidence, including startup failures, before deleting runtime.
            for name, source in [
                ("events.jsonl", self.events_path),
                ("helper-probes.json", self.session.parent / "helper-probes.json"),
                ("hold-status.jsonl", self.session.parent / "hold-status.jsonl"),
                ("supervisor.log", self.session.parent.parent / "supervisor.log"),
            ]:
                if source.exists():
                    (ARTIFACTS / f"input-scale-{self.scale}-{name}").write_bytes(source.read_bytes())
            (ARTIFACTS / f"input-scale-{self.scale}-queue-receipts.json").write_text(
                json.dumps(self.queue_receipts, indent=2) + "\n"
            )
            self.temporary.cleanup()

    def status(self):
        return request(self.session, dict(op="status"))

    def events(self, mark=0, kind=None):
        events = [json.loads(line) for line in self.events_path.read_text().splitlines()][mark:]
        return events if kind is None else [e for e in events if e["type"] == kind]

    def raw(self, name, **args):
        return self.client.call(name, dict(app=APP, **args))

    def call(self, name, **args):
        result = self.raw(name, **args)
        assert not result.get("isError"), f"{name}({args}) failed: {result}"
        return result["structuredContent"]

    def wait_event(self, kind, mark=0):
        return until(lambda: self.events(mark, kind), f"application {kind} event")[-1]


def check_pointer_transitions(fixture):
    state = fixture.call("get_app_state")
    assert state["pointer"]["epoch"] == state["epoch"], f"pointer epoch mismatch: {state}"
    fixture.call("click", x=640, y=480)
    position = fixture.status()["pointer"]
    mark = len(fixture.events())
    moved = fixture.call("mouse_move", dx=40, dy=24)["pointer"]
    actual_delta = (moved["x"] - position["x"], moved["y"] - position["y"])
    assert all(abs(a - b) < .1 for a, b in zip(actual_delta, (40, 24))), (
        f"scale {fixture.scale}: unexpected screenshot delta {actual_delta}"
    )
    check_relative_event(fixture, mark, 40, 24)
    motion = fixture.wait_event("motion", mark)
    origin = (moved["x"] - motion["x"] * fixture.scale,
              moved["y"] - motion["y"] * fixture.scale)

    mark = len(fixture.events())
    fixture.call("press_key", key="l")
    fixture.wait_event("locked", mark)
    assert fixture.status()["pointer"]["locked"], "compositor did not report lock activation"
    probes = json.loads((fixture.session.parent / "helper-probes.json").read_text())
    assert probes == ["locked absolute", "stale absolute", "stale relative"], probes
    check_locked_position_rejection(fixture)

    mark = len(fixture.events())
    locked = fixture.call("mouse_move", dx=60, dy=-20)["pointer"]
    assert locked["locked"] and (locked["x"], locked["y"]) == (moved["x"], moved["y"]), (
        f"locked relative movement changed cursor position: {moved} -> {locked}"
    )
    check_relative_event(fixture, mark, 60, -20)
    restored = fixture.call("press_key", key="u")["pointer"]
    expected = (origin[0] + 180 * fixture.scale, origin[1] + 160 * fixture.scale)
    assert not restored["locked"], f"destroying constraint did not unlock: {restored}"
    assert abs(restored["x"] - expected[0]) < 1 and abs(restored["y"] - expected[1]) < 1, (
        f"unlock hint expected {expected}, got {restored}"
    )

    mark = len(fixture.events())
    fixture.call("press_key", key="c")
    fixture.wait_event("confined", mark)
    assert not fixture.status()["pointer"]["locked"], "confinement was reported as locking"
    fixture.call("click", x=640, y=480)
    fixture.call("press_key", key="u")


def check_relative_event(fixture, mark, dx, dy):
    event = fixture.wait_event("relative", mark)
    expected = (dx / fixture.scale, dy / fixture.scale)
    assert (event["dx"], event["dy"]) == expected, (
        f"scale {fixture.scale}: expected application delta {expected}, got {event}"
    )


def check_locked_position_rejection(fixture):
    mark = len(fixture.events())
    actions = [
        ("click", dict(x=640, y=480)),
        ("scroll", dict(x=640, y=480, direction="down")),
        ("drag", dict(from_x=640, from_y=480, to_x=680, to_y=500)),
    ]
    for name, args in actions:
        result = fixture.raw(name, **args)
        assert result.get("isError") and "mouse_move" in str(result), (
            f"locked {name} should direct callers to relative movement: {result}"
        )
    unexpected = [e for e in fixture.events(mark) if e["type"] in ("button", "axis")]
    assert not unexpected, f"rejected positioning delivered input: {unexpected}"


def check_key_durations(fixture):
    for duration in (None, 1, 300):
        mark = len(fixture.events())
        options = {} if duration is None else dict(duration_ms=duration)
        fixture.call("press_key", key="shift+a", **options)
        keys = [e for e in fixture.events(mark, "key") if e["code"] == 30]
        expected_ms = 150 if duration is None else duration
        assert len(keys) == 2 and [e["state"] for e in keys] == [1, 0], (
            f"duration {duration}: expected one key down/up pair, got {keys}"
        )
        elapsed = keys[1]["time"] - keys[0]["time"]
        assert expected_ms / 1000 - .005 <= elapsed < expected_ms / 1000 + .2, (
            f"duration {duration}: expected {expected_ms} ms, observed {elapsed * 1000:.2f} ms"
        )
        shift = [e for e in fixture.events(mark, "key") if e["code"] == 42]
        assert len(shift) == 2 and [e["state"] for e in shift] == [1, 0], (
            f"duration {duration}: expected modifier down/up pair, got {shift}"
        )
        assert shift[0]["time"] <= keys[0]["time"] <= keys[1]["time"] <= shift[1]["time"], (
            f"duration {duration}: modifier did not span key hold: {shift}, {keys}"
        )
    for invalid in (0, 10001, 1.5, True):
        result = fixture.raw("press_key", key="a", duration_ms=invalid)
        assert result.get("isError"), f"invalid duration {invalid!r} accepted: {result}"


def check_fast_text(fixture):
    mark = len(fixture.events())
    fixture.call("type_text", text="x" * 128)
    events = fixture.events(mark, "key")
    assert len(events) == 256, f"128 characters should deliver 256 key events, got {len(events)}"
    elapsed = events[-1]["time"] - events[0]["time"]
    assert elapsed < 1, f"fast text path took {elapsed:.3f}s for 128 characters"


def interrupt(fixture, kind):
    if kind == "takeover":
        request(fixture.session, dict(op="mode", mode="manual"))
    elif kind == "resize":
        request(fixture.session, dict(op="resize", width=1280, height=960, scale=fixture.scale))
    elif kind == "cancel":
        fixture.client.process.stdin.write(json.dumps(dict(
            jsonrpc="2.0", method="notifications/cancelled",
            params=dict(requestId=fixture.client.seq),
        )) + "\n")
        fixture.client.process.stdin.flush()
    elif kind == "disconnect":
        fixture.client.process.stdin.close()
    else:
        raise AssertionError(f"unknown interruption: {kind}")


def check_interruption(fixture, kind):
    fixture.call("press_key", key="l")
    old_epoch = fixture.status()["epoch"]
    fixture.queue_signal.unlink(missing_ok=True)
    other = Client(fixture.session)
    try:
        with concurrent.futures.ThreadPoolExecutor() as pool:
            active = pool.submit(fixture.raw, "press_key", key="shift+a", duration_ms=10000)
            until(lambda: fixture.status()["held_input"]["modifiers"], f"{kind}: active modifier hold")
            mark = len(fixture.events())
            queued = pool.submit(other.call, "press_key", dict(app=APP, key="b"))
            until(fixture.queue_signal.exists, f"{kind}: second action blocked at action lock")
            receipt = json.loads(fixture.queue_signal.read_text())
            assert receipt["local_epoch"] is None and receipt["expected_epoch"] == old_epoch, (
                f"{kind}: queued action failed to reuse the MCP epoch: {receipt}"
            )
            assert not queued.done(), f"{kind}: second request finished before revocation"
            fixture.queue_receipts.append(dict(interruption=kind, **receipt))
            start = time.monotonic()
            interrupt(fixture, kind)
            for label, future in [("active", active), ("queued", queued)]:
                result = future.result(timeout=2)
                assert result.get("isError"), f"{kind}: {label} action succeeded: {result}"
                if label == "queued":
                    assert "Ownership revoked; queued/in-flight action cancelled" in str(result), (
                        f"{kind}: queued action failed without exercising epoch validation: {result}"
                    )
            elapsed = time.monotonic() - start
            assert elapsed < .5, f"{kind}: interruption took {elapsed:.3f}s"
    finally:
        other.close()
    check_interrupted_events(fixture, kind, mark, old_epoch)
    request(fixture.session, dict(op="mode", mode="agent"))
    if kind == "disconnect":
        fixture.client.process.wait(timeout=2)
        fixture.client = Client(fixture.session)
    result = fixture.raw("mouse_move", dx=1, dy=1)
    assert result.get("isError"), f"{kind}: stale screenshot movement succeeded: {result}"
    fixture.call("get_app_state")
    fixture.call("press_key", key="u")


def check_interrupted_events(fixture, kind, mark, old_epoch):
    until(
        lambda: any(e["code"] == 30 and e["state"] == 0 for e in fixture.events(mark, "key")),
        f"{kind}: application key release",
    )
    events = fixture.events(mark)
    for code, label in [(30, "key"), (42, "Shift")]:
        assert any(e["type"] == "key" and e["code"] == code and e["state"] == 0 for e in events), (
            f"{kind}: missing {label} release: {events}"
        )
    assert any(e["type"] == "mods" and e["mask"] == 0 for e in events), (
        f"{kind}: modifiers not cleared: {events}"
    )
    assert not any(e["type"] == "key" and e["code"] == 48 and e["state"] == 1 for e in events), (
        f"{kind}: stale queued B key reached application: {events}"
    )
    assert any(e["type"] == "unlocked" for e in events), f"{kind}: application lock not revoked: {events}"
    state = fixture.status()
    assert not state["held_input"]["keys"] and not state["held_input"]["modifiers"], (
        f"{kind}: bridge still holds input: {state}"
    )
    assert state["epoch"] != old_epoch and state["pointer"]["epoch"] == state["epoch"], (
        f"{kind}: pointer epoch was not refreshed: {state}"
    )
    assert not state["pointer"]["locked"], f"{kind}: pointer still locked: {state}"


def hold_poll_measurements(fixture):
    records = [json.loads(line) for line in
               (fixture.session.parent / "hold-status.jsonl").read_text().splitlines()]
    samples = [sample for record in records for sample in record["status_rpc_ms"]]
    return dict(
        calls=len(samples),
        median_rpc_ms=round(statistics.median(samples), 3),
        max_rpc_ms=round(max(samples), 3),
        total_rpc_ms=round(sum(samples), 3),
    )


def run():
    build_fixture()
    ARTIFACTS.mkdir(parents=True, exist_ok=True)
    results = []
    for scale in (1, 2):
        with Fixture(scale) as fixture:
            for check in (check_pointer_transitions, check_key_durations, check_fast_text):
                check(fixture)
                print(f"PASS scale {scale}: {check.__name__}", flush=True)
            for kind in ("takeover", "resize", "cancel", "disconnect"):
                check_interruption(fixture, kind)
                print(f"PASS scale {scale}: interruption {kind}", flush=True)
            result = dict(scale=scale, hold_status=hold_poll_measurements(fixture))
            results.append(result)
            print(result, flush=True)
    (ARTIFACTS / "input-events.json").write_text(json.dumps(results, indent=2) + "\n")


if __name__ == "__main__":
    run()
