import json, os, subprocess, sys, tempfile, unittest
from pathlib import Path
from unittest.mock import patch, MagicMock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
from schemas import BY_NAME, validate
from ncu import read_session, request, preview_binary, MAX_REQUEST_BYTES, TOOL_CALL_TIMEOUT_SEC
from bridge import Bridge, TEXT_KEYCODES


class Isolation(unittest.TestCase):
    def test_explicit_viewer_selection(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(preview_binary(), ROOT / "build/ncu-preview")
        with patch.dict(os.environ, NCU_VIEWER="rust"):
            self.assertEqual(preview_binary(), ROOT / "build/ncu-preview")
        for implementation in ("c", "typo"):
            with self.subTest(implementation=implementation), patch.dict(os.environ, NCU_VIEWER=implementation):
                with self.assertRaisesRegex(ValueError, "NCU_VIEWER"):
                    preview_binary()

    def test_input_length_boundaries(self):
        for name, field, limit in (
            ("type_text", "text", 128000),
            ("press_key", "key", 128),
        ):
            for char in ("a", "\U0001f600"):
                with self.subTest(name=name, char=char):
                    schema = BY_NAME[name]["inputSchema"]
                    validate(schema, {"app": "a", field: char * limit})
                    with self.assertRaisesRegex(
                        ValueError, f"arguments.{field}: too long"
                    ):
                        validate(schema, {"app": "a", field: char * (limit + 1)})

    def test_large_unicode_request_and_timeout(self):
        payload = dict(
            op="call",
            name="type_text",
            arguments=dict(app="a", text="\U0001f600" * 128000),
        )
        connection = MagicMock()
        connection.makefile.return_value.__enter__.return_value.readline.return_value = b"{}\n"
        with patch(
            "session.read_session", return_value=dict(bridge_socket="/unused")
        ), patch("transport.socket.socket") as socket_factory:
            socket_factory.return_value.__enter__.return_value = connection
            self.assertEqual(request("/unused", payload), {})
            wire = connection.sendall.call_args.args[0]
            self.assertLess(len(wire), MAX_REQUEST_BYTES)
            self.assertEqual(json.loads(wire), payload)
            connection.settimeout.assert_called_with(TOOL_CALL_TIMEOUT_SEC)
            request(
                "/unused",
                dict(
                    op="call", name="press_key", arguments=dict(app="a", key="Return")
                ),
            )
            connection.settimeout.assert_called_with(TOOL_CALL_TIMEOUT_SEC)
            request("/unused", dict(op="status"))
            connection.settimeout.assert_called_with(40)

    def test_full_length_typing_remains_chunked(self):
        import re

        bridge = Bridge(ROOT, {}, None)
        received = []
        symbols = []
        pending = False
        batches = 0

        def emit(op, epoch, **args):
            nonlocal symbols, pending, batches
            self.assertEqual(epoch, 7)
            if op == "barrier_poll":
                self.assertTrue(pending)
                pending = False
                return {}
            self.assertFalse(pending, "Must acknowledge a batch before sending more")
            if op == "keymap":
                symbols = {
                    int(code): chr(int(n, 16))
                    for code, n in re.findall(
                        r"key <K(\d+)> \{ \[ U([0-9A-F]+) \]", args.get("text", "")
                    )
                }
                self.assertLessEqual(len(symbols), len(TEXT_KEYCODES))
                self.assertTrue(set(symbols) <= set(TEXT_KEYCODES))
            elif op == "key_batch":
                self.assertGreater(len(args["codes"]), 0)
                self.assertLessEqual(len(args["codes"]), 64)
                received.extend(symbols[n] for n in args["codes"])
                batches += 1
            if op in ("read_barrier", "key_batch"):
                pending = True
                return {"pending": True}
            return {}

        bridge.emit = emit
        # More symbols than safe positions forces keymap changes and partial batches.
        text = ("".join(chr(0x1F300 + i) for i in range(513)) * 250)[:128000]
        with patch(
            "bridge.time.sleep", side_effect=AssertionError("No per-character sleeps")
        ):
            result = bridge.type_text(text, 7)
        self.assertEqual("".join(received), text)
        self.assertEqual(result["characters_sent"], 128000)
        self.assertEqual(result["batches"], batches)
        self.assertFalse(bridge.keys)

    def test_text_avoids_physical_control_keys(self):
        import re

        printable = set(TEXT_KEYCODES)
        controls = {1, 14, 15, 28, 29, 42, 54, 56, 58, 97, 100, 125, 126}
        self.assertFalse(printable & controls)
        self.assertEqual(len(printable), len(TEXT_KEYCODES))
        bridge = Bridge(ROOT, {}, None)
        maps = []
        bridge.emit = lambda op, epoch, **args: (
            (maps.append(args["text"]) or {})
            if op == "keymap" and "text" in args
            else {}
        )
        bridge.type_text("https://www.youtube.com/@DoshDoshington/videos\r\n\t", 7)
        definitions = re.findall(r"key <K(\d+)> \{ \[ ([^ ]+) \]", maps[0])
        symbols = dict(definitions)
        self.assertEqual(
            len(definitions), len(symbols), "No duplicate physical definitions"
        )
        for code, symbol in symbols.items():
            if symbol == "Return":
                self.assertEqual(int(code), 28)
            elif symbol == "Tab":
                self.assertEqual(int(code), 15)
            else:
                self.assertIn(int(code), printable)
        self.assertEqual(symbols["28"], "Return")
        self.assertEqual(symbols["15"], "Tab")

    def test_typing_stops_at_failed_barrier(self):
        bridge = Bridge(ROOT, {}, None)
        sent = 0

        def emit(op, epoch, **args):
            nonlocal sent
            if op == "key_batch":
                sent += len(args["codes"])
                return {"pending": True}
            if op == "barrier_poll":
                raise RuntimeError("ownership revoked")
            return {}

        bridge.emit = emit
        with self.assertRaisesRegex(RuntimeError, "ownership revoked"):
            bridge.type_text("a" * 128000, 7)
        self.assertEqual(sent, 64)

    def test_typing_deadline_and_preflight(self):
        bridge = Bridge(ROOT, {}, None)
        bridge.emit = MagicMock(return_value={"pending": True})
        with patch("bridge.time.monotonic", side_effect=[0, 0, 121]):
            with self.assertRaisesRegex(RuntimeError, "exceeded 120 seconds"):
                bridge.type_text("abc", 7)
        self.assertEqual(bridge.emit.call_count, 1)
        bridge.emit.reset_mock()
        for text in ("good\x00", "good\ud800"):
            with self.assertRaisesRegex(ValueError, "Unsupported control"):
                bridge.type_text(text, 7)
        bridge.emit.assert_not_called()
        with patch("bridge.time.monotonic", return_value=121):
            with self.assertRaisesRegex(RuntimeError, "exceeded 120 seconds"):
                bridge.type_text("queued", 7, deadline=120)
        bridge.emit.assert_not_called()

    def test_key_duration_contract(self):
        schema = BY_NAME["press_key"]["inputSchema"]
        self.assertEqual(schema["properties"]["duration_ms"]["default"], 150)
        for duration in (1, 150, 10000):
            validate(schema, dict(app="a", key="shift+a", duration_ms=duration))
        for duration in (0, 10001, 1.5, True, "150"):
            with self.assertRaises(ValueError):
                validate(schema, dict(app="a", key="a", duration_ms=duration))
        bridge = Bridge(ROOT, {}, None)
        bridge.rpc = MagicMock(return_value=dict(code=30, modifiers=0))
        bridge.wait = MagicMock()
        bridge.chord("shift+a", 7)
        bridge.wait.assert_called_once_with(.15, 7)
        self.assertFalse(bridge.keys)
        self.assertEqual(bridge.modifiers, 0)

    def test_control_protocol_artifacts(self):
        import hashlib

        xml = (ROOT / "protocols/ncu-control-v1.xml").read_text()
        versions = json.loads((ROOT / "versions.json").read_text())
        hashes = {
            path.name: hashlib.sha256(path.read_bytes()).hexdigest()
            for path in (ROOT / "protocols").glob("*.xml")
        }
        self.assertEqual(hashes, versions["protocols"])
        patch = (ROOT / "patches/labwc-0.9.6-ncu.patch").read_text()
        section = patch.split("+++ b/protocols/ncu-control-v1.xml\n", 1)[1].split("diff --git", 1)[0]
        self.assertEqual("".join(line[1:] + "\n" for line in section.splitlines()
                                 if line.startswith("+")), xml)

    def test_no_host_socket_fallback(self):
        e = os.environ.copy()
        e.pop("NCU_WAYLAND_FD", None)
        r = subprocess.run(
            [str(ROOT / "build/ncu-wayland")], env=e, capture_output=True, text=True
        )
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("host fallback forbidden", r.stderr)

    def test_invalid_manifest_host_path(self):
        with tempfile.TemporaryDirectory(prefix="ncu-unit-") as d:
            p = Path(d) / "session.json"
            p.write_text(
                json.dumps(
                    dict(
                        schema=1,
                        runtime=d,
                        wayland_socket="/run/user/1000/wayland-0",
                        host_wayland_socket="/run/user/1000/wayland-0",
                    )
                )
            )
            with self.assertRaisesRegex(ValueError, "private Wayland"):
                read_session(p)

    def test_inputs(self):
        for q in (
            dict(app="a", x=float("nan")),
            dict(app="a", x=True),
            dict(app="a", unexpected=1),
            dict(app="a", modifiers=["shift", "shift"]),
        ):
            with self.assertRaises(ValueError):
                validate(BY_NAME["click"]["inputSchema"], q)
        validate(
            BY_NAME["get_app_state"]["inputSchema"], dict(app="a", text_limit="max")
        )
        validate(
            BY_NAME["drag"]["inputSchema"],
            dict(
                app="a",
                from_x=1,
                from_y=2,
                to_x=3,
                to_y=4,
                mouse_button="middle",
                modifiers=["ctrl", "shift"],
            ),
        )


class BackgroundSessions(unittest.TestCase):
    def test_explicit_routing_schemas(self):
        from schemas import MANAGED_BY_NAME
        for name in BY_NAME:
            original = BY_NAME[name]["inputSchema"]
            managed = MANAGED_BY_NAME[name]["inputSchema"]
            self.assertNotIn("session_id", original["properties"])
            self.assertIn("session_id", managed["required"])
        schema = MANAGED_BY_NAME["create_session"]["inputSchema"]
        with self.assertRaises(ValueError):
            validate(schema, dict(name="task"))
        validate(schema, dict(name="task", request_id="retry-key"))

    def test_invalid_fixed_manifest_never_falls_back_to_broker(self):
        from mcp import stdio
        with patch("session.read_session", side_effect=ValueError("Invalid manifest")), patch("broker.broker_request") as broker:
            for path in ("", "/missing/session.json"):
                with self.assertRaisesRegex(ValueError, "Invalid manifest"):
                    stdio(path)
            broker.assert_not_called()

    def test_retry_reservation_survives_failure_and_restart(self):
        from broker import Registry
        with tempfile.TemporaryDirectory() as directory:
            registry = Registry(directory)
            args = dict(name="test", request_id="same-request")
            with patch("broker.start_session", side_effect=RuntimeError("startup failed")) as spawn:
                with self.assertRaisesRegex(RuntimeError, "startup failed"):
                    registry.create(args)
                retried = Registry(directory).create(args)
                self.assertEqual(retried["state"], "failed")
                self.assertEqual(spawn.call_count, 1)
                with self.assertRaisesRegex(ValueError, "different parameters"):
                    registry.create(dict(args, width=640))
            self.assertEqual(len(Registry(directory).records), 1)

    def test_retry_reconciles_pending_reservation_after_restart(self):
        from broker import Registry
        with tempfile.TemporaryDirectory() as directory:
            registry = Registry(directory)
            args = dict(name="pending", request_id="once")
            with patch("broker.start_session", side_effect=SystemExit):
                with self.assertRaises(SystemExit):
                    registry.create(args)
            restored = Registry(directory)
            details = dict(state="running", applications=dict(state="running", applications=[]))
            with patch("broker.request", return_value=details), patch("broker.start_session") as spawn:
                retry = restored.create(args)
                self.assertEqual(retry["state"], "running")
                self.assertEqual(retry["session_id"], next(iter(registry.records)))
                spawn.assert_not_called()

    def test_late_create_cannot_resurrect_a_cleaned_session(self):
        from broker import Registry
        with tempfile.TemporaryDirectory() as directory:
            registry = Registry(directory)
            args = dict(name="race", request_id="once")

            def published(*_, metadata, **kwargs):
                # The manifest is visible before start_session returns.
                sid = metadata["id"]
                self.assertEqual(registry.inspect(sid)["state"], "running")
                registry.stop(sid, stopped_by="user")
                registry.cleanup(sid)

            with patch("broker.start_session", side_effect=published), patch("broker.stop_session"), \
                    patch("broker.request", return_value=dict(applications=dict(state="running", applications=[]))):
                result = registry.create(args)
            self.assertEqual(result["state"], "cleaned")
            restored = Registry(directory)
            record = restored.records[result["session_id"]]
            self.assertEqual(record["state"], "cleaned")
            self.assertEqual(record["stopped_by"], "user")
            with self.assertRaisesRegex(ValueError, "cleaned"):
                restored.create(args)

    def test_stale_inspection_cannot_return_stopped_desktop_as_running(self):
        from broker import Registry
        with tempfile.TemporaryDirectory() as directory:
            registry = Registry(directory)
            registry.records["s"] = dict(state="running", manifest="/unused/session.json")

            def stop_before_reply(*_):
                registry.stop("s", stopped_by="agent")
                return dict(windows=["old"], applications=dict(state="running", applications=[]))

            with patch("broker.request", side_effect=stop_before_reply), patch("broker.stop_session"):
                item = registry.inspect("s")
            self.assertEqual(item["state"], "stopped")
            self.assertNotIn("windows", item)
            self.assertNotIn("applications", item)

    def test_inspection_persists_only_lifecycle_changes(self):
        from broker import Registry
        with tempfile.TemporaryDirectory() as directory:
            registry = Registry(directory)
            registry.records["s"] = dict(state="running", manifest=directory + "/session.json")
            with patch.object(registry, "save", wraps=registry.save) as save:
                with patch("broker.request", side_effect=ConnectionRefusedError("unavailable")):
                    for _ in range(3):
                        self.assertEqual(registry.inspect("s")["state"], "failed")
                self.assertEqual(save.call_count, 1)
                details = dict(epoch=9, applications=dict(state="running", applications=[]))
                with patch("broker.request", return_value=details) as rpc:
                    self.assertEqual(registry.inspect("s")["health"], "healthy")
                    rpc.assert_called_once_with(directory + "/session.json",
                                                dict(op="status", include_applications=True))
                self.assertEqual(save.call_count, 2)
            record = Registry(directory).records["s"]
            self.assertEqual(record, dict(state="running", manifest=directory + "/session.json"))

    def test_retry_and_routing_skip_unrelated_probes(self):
        from broker import Registry
        with tempfile.TemporaryDirectory() as directory:
            registry = Registry(directory)
            args = dict(name="first", request_id="first")
            with patch("broker.start_session") as spawn, patch("broker.request") as rpc:
                first = registry.create(args)
                registry.create(dict(name="second", request_id="second"))
                (Path(directory) / "config.json").write_text('{"session_limit":2}')
                self.assertEqual(registry.create(args), first)
                self.assertEqual(spawn.call_count, 2)
                rpc.assert_not_called()
                registry.call("list_apps", dict(session_id=first["session_id"]), expected_epoch=9)
                rpc.assert_called_once_with(first["manifest"],
                                            dict(op="call", name="list_apps", arguments={}, expected_epoch=9))

    def test_capacity_rechecks_reservations_after_unlocked_probe(self):
        from broker import Registry
        with tempfile.TemporaryDirectory() as directory:
            registry = Registry(directory)
            (Path(directory) / "config.json").write_text('{"session_limit":1}')
            with patch("broker.start_session") as spawn:
                first = registry.create(dict(name="first", request_id="first"))
                args = dict(name="second", request_id="second")

                def free_capacity(*_):
                    registry.stop(first["session_id"])
                    registry.create(args)
                    return dict(applications=dict(state="running", applications=[]))

                with patch("broker.request", side_effect=free_capacity), patch("broker.stop_session"):
                    second = registry.create(args)
                self.assertNotEqual(first["session_id"], second["session_id"])
                self.assertEqual(spawn.call_count, 2)

    def test_receipt_epoch_skips_only_the_pre_lock_check(self):
        bridge = Bridge(ROOT, dict(id="s"), None)
        state = dict(epoch=12, windows=[], outputs=[], mode="agent")
        with patch.object(bridge, "status", return_value=state) as status:
            bridge.call("list_apps", {}, expected_epoch=11)
            self.assertEqual(status.call_count, 1)
            bridge.call("list_apps", {})
            self.assertEqual(status.call_count, 3)
            state["windows"] = [dict(id=1, app_id="fixture", title="Fixture")]
            with self.assertRaisesRegex(RuntimeError, "Ownership revoked"):
                bridge.call("press_key", dict(app="fixture", key="Return"), expected_epoch=11)

    def test_stop_clears_failed_session_viewability(self):
        from broker import Registry
        with tempfile.TemporaryDirectory() as directory:
            registry = Registry(directory)
            registry.records["failed"] = dict(state="failed", viewable=True, manifest="/unused/session.json")
            with patch("broker.stop_session") as stop:
                result = registry.stop("failed")
                self.assertEqual(result["state"], "stopped")
                self.assertFalse(result["viewable"])
                self.assertFalse(Registry(directory).inspect("failed")["viewable"])
                self.assertFalse(registry.stop("failed")["viewable"])
                stop.assert_called_once()

    def test_legacy_terminal_records_are_not_viewable(self):
        from broker import Registry
        with tempfile.TemporaryDirectory() as directory:
            registry = Registry(directory)
            for state in ("stopped", "cleaned"):
                registry.records[state] = dict(state=state, viewable=True, manifest="/unused/session.json")
            registry.save()
            with patch("broker.request") as request:
                for state in ("stopped", "cleaned"):
                    self.assertFalse(registry.inspect(state)["viewable"])
                request.assert_not_called()
            self.assertTrue(all(not r["viewable"] for r in Registry(directory).records.values()))

    def test_stop_attribution_persists_and_retries_preserve_original_actor(self):
        from broker import Registry
        with tempfile.TemporaryDirectory() as directory:
            registry = Registry(directory)
            for sid in ("agent", "user"):
                registry.records[sid] = dict(state="running", manifest="/unused/session.json")
            with patch("broker.stop_session"):
                registry.call("stop_session", dict(session_id="agent"))
                registry.stop("user", stopped_by="user")
                registry.call("stop_session", dict(session_id="user"))
            restored = Registry(directory)
            self.assertEqual(restored.inspect("agent")["stopped_by"], "agent")
            self.assertEqual(restored.inspect("user")["stopped_by"], "user")

    def test_profile_expansion_and_endpoint_protection(self):
        from broker import resolve_profile
        with tempfile.TemporaryDirectory() as directory:
            runtime = Path(directory)
            profile = dict(argv=["browser", "--user-data-dir={profile_dir}"], cwd="{runtime}", env={"APP_CACHE": "{profile_dir}"})
            with patch("broker.load_profiles", return_value={"browser": profile}):
                first = resolve_profile(dict(profile="browser", argv=["https://example.test"]), runtime)
                second = resolve_profile(dict(profile="browser"), runtime)
                self.assertEqual(first[0][-1], "https://example.test")
                self.assertEqual(first[0][1], second[0][1])
                self.assertEqual(first[1], str(runtime))
                self.assertTrue(Path(first[2]["APP_CACHE"]).is_dir())
                for key in ("DISPLAY", "WAYLAND_DISPLAY", "DBUS_SESSION_BUS_ADDRESS", "XDG_RUNTIME_DIR"):
                    profile["env"] = {key: "/host"}
                    with self.assertRaisesRegex(ValueError, "session endpoints"):
                        resolve_profile(dict(profile="browser"), runtime)

    def test_launch_cannot_recreate_cleaned_runtime(self):
        from broker import resolve_profile
        with tempfile.TemporaryDirectory() as directory:
            runtime = Path(directory) / "removed"
            with self.assertRaises(FileNotFoundError):
                resolve_profile(dict(argv=["example"]), runtime)
            self.assertFalse(runtime.exists())

    def test_orphan_cleanup_never_targets_host_runtime(self):
        from ncu import stop_session
        with patch("session.request", side_effect=FileNotFoundError), patch("session.os.pidfd_open") as pidfd:
            with self.assertRaisesRegex(ValueError, "private NCU runtime"):
                stop_session(f"/run/user/{os.getuid()}/session.json", allow_missing=True)
            pidfd.assert_not_called()



class LocalTransport(unittest.TestCase):
    def test_lost_reply_never_replays_desktop_input(self):
        from broker import broker_request
        payload = dict(op="call", name="click")
        with patch("broker.ensure_broker"), patch("broker.exchange", side_effect=ConnectionResetError) as rpc:
            with self.assertRaises(ConnectionResetError):
                broker_request(payload)
            rpc.assert_called_once_with(payload)

    def test_disconnect_revokes_in_flight_request(self):
        import socket
        import threading
        import transport
        started = threading.Event()
        revoked = threading.Event()

        class Handler(transport.Handler):
            def on_disconnect(self, q):
                return revoked.set

            def dispatch(self, q):
                started.set()
                return dict(revoked=revoked.wait(2))

        client, server = socket.socketpair()
        with client, server:
            worker = threading.Thread(target=Handler, args=(server, None, None))
            worker.start()
            client.sendall(b'{"op":"call"}\n')
            self.assertTrue(started.wait(2))
            client.close()
            self.assertTrue(revoked.wait(2))
            worker.join(timeout=2)
            self.assertFalse(worker.is_alive())


class AdapterQueues(unittest.TestCase):
    def test_completed_and_unknown_sessions_retire_before_eof(self):
        import mcp
        import queue
        retired = queue.Queue()
        responses = queue.Queue()

        class TrackedQueue(mcp.SessionQueue):
            def shutdown(self, wait):
                super().shutdown(wait)
                retired.put((self.sid, wait))

        def exchange(payload):
            if payload["op"] == "route" and payload["session_id"] != "live":
                raise ValueError("Unknown session_id")
            return dict(epoch=1)

        def messages():
            for i, sid in enumerate(["live", "live", *(str(i) for i in range(25))]):
                yield json.dumps(dict(jsonrpc="2.0", method="tools/call", id=i,
                                      params=dict(name="list_apps", arguments=dict(session_id=sid))))
                response = responses.get(timeout=2)
                self.assertEqual(response["id"], i)
                self.assertEqual(bool(response["result"].get("isError")), sid != "live")
                self.assertEqual(retired.get(timeout=2), (sid, False))

        with patch("mcp.SessionQueue", TrackedQueue), patch("broker.broker_request", exchange), \
                patch("sys.stdin", messages()), patch("builtins.print", lambda line, **_: responses.put(json.loads(line))):
            mcp.stdio()

    def test_revocation_outlives_action_and_queued_cancel_does_not_dispatch(self):
        import mcp
        import queue
        import threading
        started = threading.Event()
        revoking = threading.Event()
        finish = threading.Event()
        replies = queue.Queue()
        calls = []

        def exchange(payload):
            if payload["op"] == "call":
                calls.append(payload["name"])
                started.set()
                revoking.wait(3)
            elif payload["op"] == "route" and payload["payload"]["op"] == "mode":
                revoking.set()
                finish.wait(3)
            return dict(epoch=5)

        def messages():
            try:
                for ident in (1, 2):
                    yield json.dumps(dict(jsonrpc="2.0", method="tools/call", id=ident,
                                          params=dict(name="list_apps", arguments=dict(session_id="s"))))
                self.assertTrue(started.wait(2))
                for ident in (2, 1):
                    yield json.dumps(dict(jsonrpc="2.0", method="notifications/cancelled",
                                          params=dict(requestId=ident)))
                self.assertTrue(revoking.wait(2))
                self.assertEqual(replies.get(timeout=2)["id"], 1)
                self.assertIn("cancelled", replies.get(timeout=2)["error"]["message"])
                self.assertEqual(calls, ["list_apps"])
            finally:
                finish.set()

        with patch("broker.broker_request", exchange), patch("sys.stdin", messages()), \
                patch("builtins.print", lambda line, **_: replies.put(json.loads(line))):
            mcp.stdio()


if __name__ == "__main__":
    unittest.main()
