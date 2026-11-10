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
        connection.makefile.return_value.readline.return_value = b"{}\n"
        with patch(
            "ncu.read_session", return_value=dict(bridge_socket="/unused")
        ), patch("ncu.socket.socket") as socket_factory:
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
        self.assertEqual(hashlib.sha256(xml.encode()).hexdigest(),
                         versions["protocols"]["ncu-control-v1.xml"])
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
        with patch("ncu.read_session", side_effect=ValueError("Invalid manifest")), patch("broker.broker_request") as broker:
            for path in ("", "/missing/session.json"):
                with self.assertRaisesRegex(ValueError, "Invalid manifest"):
                    stdio(path)
            broker.assert_not_called()

    def test_retry_reservation_survives_failure_and_restart(self):
        from broker import Registry
        with tempfile.TemporaryDirectory() as directory:
            registry = Registry(directory)
            args = dict(name="test", request_id="same-request")
            with patch("ncu.start_session", side_effect=RuntimeError("startup failed")) as spawn:
                with self.assertRaisesRegex(RuntimeError, "startup failed"):
                    registry.create(args)
                retried = Registry(directory).create(args)
                self.assertEqual(retried["state"], "failed")
                self.assertEqual(spawn.call_count, 1)
                with self.assertRaisesRegex(ValueError, "different parameters"):
                    registry.create(dict(args, width=640))
            self.assertEqual(len(Registry(directory).records), 1)

    def test_stop_clears_failed_session_viewability(self):
        from broker import Registry
        with tempfile.TemporaryDirectory() as directory:
            registry = Registry(directory)
            registry.records["failed"] = dict(state="failed", viewable=True, manifest="/unused/session.json")
            with patch("ncu.stop_session") as stop:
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
            with patch("ncu.request") as request:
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
            with patch("ncu.stop_session"):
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

    def test_orphan_cleanup_never_targets_host_runtime(self):
        from ncu import stop_session
        with patch("ncu.request", side_effect=FileNotFoundError), patch("ncu.os.pidfd_open") as pidfd:
            with self.assertRaisesRegex(ValueError, "private NCU runtime"):
                stop_session(f"/run/user/{os.getuid()}/session.json", allow_missing=True)
            pidfd.assert_not_called()


if __name__ == "__main__":
    unittest.main()
