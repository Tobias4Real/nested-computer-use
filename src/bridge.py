"""Persistent, serialized direct Wayland session service. No host automation paths."""

import base64, hashlib, json, math, os, select, subprocess, threading, time, uuid
from pathlib import Path
from schemas import BY_NAME, validate

TEXT_BATCH_SIZE = 64
TEXT_ACTION_TIMEOUT_SEC = 120
# Linux evdev positions that normally produce text. Browsers may interpret
# physical control-key positions (especially Tab) even with printable keysyms.
TEXT_KEYCODES = (*range(2, 14), *range(16, 28), *range(30, 42), *range(43, 54), 57)
TEXT_CONTROL_KEYCODES = {"\n": 28, "\r": 28, "\t": 15}


class Bridge:
    def __init__(self, root, session, process):
        self.root, self.session, self.process = root, session, process
        self.rpc_lock = threading.Lock()
        self.action_lock = threading.Lock()
        self.observations = {}
        self.keys = set()
        self.buttons = set()
        self.modifiers = 0
        self.semantic = None

    def rpc(self, op, **args):
        with self.rpc_lock:
            if self.process.poll() is not None:
                raise RuntimeError(
                    "Wayland bridge disconnected; session is manual. Restart the session to reconnect."
                )
            self.process.stdin.write(json.dumps(dict(op=op, **args)) + "\n")
            self.process.stdin.flush()
            if not select.select([self.process.stdout], [], [], 5)[0]:
                self.process.kill()
                raise RuntimeError("Wayland bridge timed out; input connection revoked")
            line = self.process.stdout.readline()
            if not line:
                raise RuntimeError("Wayland bridge/compositor disconnected")
            result = json.loads(line)
            if isinstance(result, dict) and "error" in result:
                raise RuntimeError(result["error"])
            return result

    def status(self):
        return self.rpc("status")

    def window_id(self, w):
        return f'{self.session["id"]}:{w["id"]}'

    def resolve(self, app, status):
        matches = [
            w
            for w in status["windows"]
            if app in (self.window_id(w), w["app_id"], w["title"])
            or app.lower() == w["app_id"].lower()
        ]
        if not matches:
            raise ValueError(
                "App/window not found in this session; launch it with ncu launch"
            )
        if len(matches) > 1:
            raise ValueError("Ambiguous app; use the session-qualified window ID")
        return matches[0]

    def active(self, w, epoch):
        self.rpc("activate", id=w["id"], epoch=epoch)
        deadline = time.monotonic() + 1.5
        while time.monotonic() < deadline:
            st = self.status()
            self.check(st, epoch)
            if any(x["id"] == w["id"] and x["active"] for x in st["windows"]):
                return
            time.sleep(0.02)
        raise RuntimeError("Window activation not observed")

    def check(self, st, epoch):
        if st["mode"] != "agent" or st["epoch"] != epoch:
            raise RuntimeError("Ownership revoked; queued/in-flight action cancelled")

    def metadata(self, st):
        return dict(
            session_id=self.session["id"],
            mode=st["mode"],
            epoch=st["epoch"],
            windows=[dict(w, window_id=self.window_id(w)) for w in st["windows"]],
            outputs=st["outputs"],
            pointer=st.get("pointer"),
            text_barrier_pending=st.get("text_barrier_pending", False),
            held_input=dict(
                keys=sorted(self.keys),
                buttons=sorted(self.buttons),
                modifiers=self.modifiers,
            ),
        )

    def sem(self, request):
        if self.semantic is None:
            self.semantic = subprocess.Popen(
                ["/usr/bin/python3", str(self.root / "src/semantic.py")],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                text=True,
                bufsize=1,
            )
        if self.semantic.poll() is not None:
            return dict(supported=False, reason="AT-SPI worker unavailable")
        self.semantic.stdin.write(json.dumps(request) + "\n")
        self.semantic.stdin.flush()
        if not select.select([self.semantic.stdout], [], [], 2)[0]:
            self.semantic.kill()
            self.semantic = None
            return dict(supported=False, reason="AT-SPI timeout")
        return json.loads(self.semantic.stdout.readline())

    def observe(self, w, args, settle=False, text_delivery=None):
        start = time.monotonic()
        last = None
        stable = False
        cap = None
        data = None
        captures = 0
        # A fresh capture plus temporal sampling, never treating wl_display.sync as UI completion.
        path = Path(self.session["runtime"]) / "capture.png"
        while True:
            cap = self.rpc("capture", path=str(path))
            data = path.read_bytes()
            captures += 1
            digest = hashlib.sha256(data).hexdigest()
            if last == digest and time.monotonic() - start >= 0.15:
                stable = True
                break
            if not settle or time.monotonic() - start >= 1.2:
                break
            last = digest
            time.sleep(0.09)
        st = self.status()
        if not any(x["id"] == w["id"] for x in st["windows"]):
            raise RuntimeError("Window closed during observation")
        observation = uuid.uuid4().hex
        self.observations[w["id"]] = (
            cap["width"],
            cap["height"],
            cap["scale"],
            st["epoch"],
        )
        semantic = self.sem(
            dict(
                op="snapshot",
                app=w["app_id"],
                title=w["title"],
                generation=f"{self.window_id(w)}:{observation}",
                max_nodes=args.get("max_tree_nodes", 400),
                max_depth=args.get("max_tree_depth", 32),
            )
        )
        text_limit = args.get("text_limit", 4000)
        if text_limit == "max":
            text_limit = 100000
        if "tree" in semantic:
            semantic["tree"] = semantic["tree"][:text_limit]
        metadata = dict(
            self.metadata(st),
            target_window=self.window_id(w),
            observation_id=observation,
            screenshot={k: v for k, v in cap.items() if k != "path"},
            coordinate_space="output screenshot pixels; origin top-left",
            window_geometry=None,
            accessibility=semantic,
            observation=dict(
                captures=captures,
                stable=stable,
                elapsed_ms=round((time.monotonic() - start) * 1000),
                completion="fresh frame; application completion is not guaranteed",
            ),
        )
        if text_delivery is not None:
            metadata["text_input"] = text_delivery
        return dict(
            content=[
                dict(type="text", text=json.dumps(metadata, ensure_ascii=False)),
                dict(
                    type="image",
                    mimeType="image/png",
                    data=base64.b64encode(data).decode(),
                ),
            ],
            structuredContent=metadata,
            isError=False,
        )

    def emit(self, op, epoch, **args):
        return self.rpc(op, epoch=epoch, **args)

    def button(self, code, state, epoch):
        self.emit("button", epoch, button=code, state=state)
        (self.buttons.add if state else self.buttons.discard)(code)

    def key(self, code, state, epoch):
        self.emit("key", epoch, code=code, state=state)
        (self.keys.add if state else self.keys.discard)(code)

    def mods(self, n, epoch):
        # Some clients (including Blender) track modifier key events as well as masks.
        for bit, code in ((1, 42), (4, 29), (8, 56), (64, 125)):
            if (n & bit) != (self.modifiers & bit):
                self.key(code, 1 if n & bit else 0, epoch)
        self.emit("mods", epoch, mask=n)
        self.modifiers = n

    def release(self, epoch):
        try:
            for b in list(self.buttons):
                self.button(b, 0, epoch)
            self.mods(0, epoch)
            for k in list(self.keys):
                self.key(k, 0, epoch)
            self.emit("keymap", epoch)
            self.rpc("disarm")
        except (RuntimeError, BrokenPipeError):
            pass  # compositor already released on revocation/disconnect
        self.buttons.clear()
        self.keys.clear()
        self.modifiers = 0

    def wait(self, seconds, epoch):
        deadline = time.monotonic() + seconds
        while True:
            self.check(self.status(), epoch)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return
            time.sleep(min(remaining, 0.01))

    def chord(self, key, epoch, duration_ms=150):
        parts = key.split("+")
        mask = 0
        modmap = {"shift": 1, "ctrl": 4, "control": 4, "alt": 8, "super": 64}
        for m in parts[:-1]:
            if m.lower() not in modmap:
                raise ValueError(f"Unsupported modifier: {m}")
            mask |= modmap[m.lower()]
        resolved = self.rpc("resolve", key=parts[-1])
        self.mods(mask | resolved["modifiers"], epoch)
        self.key(resolved["code"], 1, epoch)
        self.wait(duration_ms / 1000, epoch)
        self.key(resolved["code"], 0, epoch)
        self.mods(0, epoch)

    def type_text(self, text, epoch, deadline=None):
        if any(
            (ord(c) < 32 and c not in "\n\r\t")
            or 0xD800 <= ord(c) <= 0xDFFF
            or ord(c) == 127
            for c in text
        ):
            raise ValueError("Unsupported control character or Unicode surrogate")
        if deadline is None:
            deadline = time.monotonic() + TEXT_ACTION_TIMEOUT_SEC
        batches = 0

        def barrier(op, **args):
            if time.monotonic() >= deadline:
                raise RuntimeError(
                    "Text input exceeded 120 seconds; text may be partial"
                )
            result = self.emit(op, epoch, **args)
            while result.get("pending"):
                if time.monotonic() >= deadline:
                    raise RuntimeError(
                        "Text input exceeded 120 seconds; text may be partial"
                    )
                # Each poll blocks at most 10 ms, releasing rpc_lock for takeover.
                result = self.emit("barrier_poll", epoch)

        # Pin focus and confirm that the receiver is responsive before input.
        barrier("read_barrier")
        offset = 0
        while offset < len(text):
            # Keep a stable map for as much text as possible. Only change maps
            # when the next printable character would exhaust the safe positions.
            codes = {}
            printable_count = 0
            end = offset
            while end < len(text):
                c = text[end]
                if c not in codes:
                    if c in TEXT_CONTROL_KEYCODES:
                        codes[c] = TEXT_CONTROL_KEYCODES[c]
                    else:
                        if printable_count == len(TEXT_KEYCODES):
                            break
                        codes[c] = TEXT_KEYCODES[printable_count]
                        printable_count += 1
                end += 1

            def sym(c):
                return {"\n": "Return", "\r": "Return", "\t": "Tab"}.get(
                    c, f"U{ord(c):04X}"
                )

            # CR and LF both mean Return and share one physical key definition.
            mapped_symbols = {code: sym(c) for c, code in codes.items()}
            keycodes = " ".join(f"<K{code}> = {code+8};" for code in mapped_symbols)
            symbols = " ".join(
                f"key <K{code}> {{ [ {symbol} ] }};"
                for code, symbol in mapped_symbols.items()
            )
            keymap = f'xkb_keymap {{ xkb_keycodes "ncu" {{ minimum=8; maximum=255; {keycodes} }}; xkb_types "ncu" {{ type "ONE_LEVEL" {{ modifiers=None; level_name[Level1]="Any"; }}; }}; xkb_compatibility "ncu" {{ }}; xkb_symbols "ncu" {{ {symbols} }}; }};'
            self.emit("keymap", epoch, text=keymap)
            barrier("read_barrier")
            for pos in range(offset, end, TEXT_BATCH_SIZE):
                barrier(
                    "key_batch",
                    codes=[
                        codes[c] for c in text[pos : min(pos + TEXT_BATCH_SIZE, end)]
                    ],
                )
                batches += 1
            offset = end
        self.emit("keymap", epoch)
        barrier("read_barrier")
        return dict(
            characters_sent=len(text), batches=batches, acknowledgement="client_read"
        )

    def call(self, name, args, expected_epoch=None):
        if name not in BY_NAME:
            raise ValueError("Unknown tool")
        validate(BY_NAME[name]["inputSchema"], args)
        # Include time queued behind another action in the text deadline.
        text_deadline = time.monotonic() + TEXT_ACTION_TIMEOUT_SEC
        # Record ownership at enqueue, before waiting for another action.
        if name == "click":
            method = args.get("click_method", "auto")
            if method not in ("auto", "accessibility"):
                raise ValueError(
                    f"Unsupported click_method {method}: this bridge uses direct Wayland or AT-SPI only"
                )
            if method == "accessibility" and "element_index" not in args:
                raise ValueError("accessibility requires element_index")
        if "element_index" in args:
            if any(
                k in args
                for k in ("x", "y", "mouse_button", "modifiers", "click_count")
            ):
                raise ValueError(
                    "Element actions cannot be combined with pointer options"
                )
            if name == "scroll" and args.get("pages", 1) != 1:
                raise ValueError("AT-SPI scrollTo exposes edges, not fractional pages")
        receipt = self.status()
        epoch = receipt["epoch"] if expected_epoch is None else expected_epoch
        with self.action_lock:
            st = self.status()
            if name == "list_apps":
                m = self.metadata(st)
                m["capabilities"] = {
                    "recent_apps": False,
                    "capture": "wlr-screencopy-v3",
                    "window_discovery": "wlr-foreign-toplevel-v3",
                    "accessibility": "AT-SPI, application dependent",
                }
                return dict(
                    content=[dict(type="text", text=json.dumps(m))],
                    structuredContent=m,
                    isError=False,
                )
            w = self.resolve(args["app"], st)
            if name == "get_app_state":
                if st["mode"] == "agent":
                    self.check(st, epoch)
                    self.rpc("arm", epoch=epoch)
                    try:
                        self.active(w, epoch)
                    finally:
                        self.release(epoch)
                return self.observe(w, args, settle=True)
            self.check(st, epoch)
            self.rpc("arm", epoch=epoch)
            try:
                self.active(w, epoch)
                if "element_index" in args or name in ("set_value", "select_text"):
                    self.check(self.status(), epoch)
                    if (
                        self.observations.get(w["id"], (None, None, None, None))[3]
                        != epoch
                    ):
                        raise ValueError(
                            "Stale element observation after takeover; call get_app_state"
                        )
                    result = self.sem(dict(args, op=name, window=self.window_id(w)))
                    if not result.get("supported"):
                        raise ValueError(
                            "Unsupported accessibility action: "
                            + result.get("reason", "unknown")
                        )
                    self.check(self.status(), epoch)
                else:
                    coordinate = name in ("click", "drag", "scroll", "mouse_move")
                    if coordinate:
                        coordinate_state = self.status()
                        output = coordinate_state["outputs"]
                        observed = self.observations.get(w["id"])
                        if (
                            len(output) != 1
                            or not observed
                            or observed
                            != (
                                output[0]["width"],
                                output[0]["height"],
                                output[0]["scale"],
                                epoch,
                            )
                        ):
                            raise ValueError(
                                "Missing/stale screenshot (resize or takeover); call get_app_state"
                            )
                        pointer = coordinate_state.get("pointer")
                        if name != "mouse_move" and pointer and pointer["locked"]:
                            raise ValueError(
                                "Pointer locked; use mouse_move(dx, dy) for relative movement"
                            )
                        points = [] if name == "mouse_move" else (
                            [("from_x", "from_y"), ("to_x", "to_y")]
                            if name == "drag"
                            else [("x", "y")]
                        )
                        for x, y in points:
                            if x not in args or y not in args:
                                raise ValueError(
                                    "Coordinates or element_index required"
                                )
                            if (
                                not 0 <= args[x] < observed[0]
                                or not 0 <= args[y] < observed[1]
                            ):
                                raise ValueError("Coordinates outside screenshot")
                    mask = sum(
                        {"shift": 1, "ctrl": 4, "alt": 8, "super": 64}[m]
                        for m in args.get("modifiers", [])
                    )
                    button = {"left": 272, "right": 273, "middle": 274}[
                        args.get("mouse_button", "left")
                    ]
                    if name == "mouse_move":
                        self.emit("relative", epoch, dx=args["dx"], dy=args["dy"])
                    elif name == "click":
                        self.emit("move", epoch, x=args["x"], y=args["y"])
                        self.mods(mask, epoch)
                        for _ in range(args.get("click_count", 1)):
                            self.button(button, 1, epoch)
                            time.sleep(0.025)
                            self.button(button, 0, epoch)
                            time.sleep(0.05)
                    elif name == "drag":
                        self.emit("move", epoch, x=args["from_x"], y=args["from_y"])
                        self.mods(mask, epoch)
                        self.button(button, 1, epoch)
                        duration = args.get("duration_ms", 500) / 1000
                        steps = max(2, math.ceil(duration / 0.016))
                        for i in range(1, steps + 1):
                            time.sleep(duration / steps)
                            t = i / steps
                            self.emit(
                                "relative",
                                epoch,
                                dx=(args["to_x"] - args["from_x"]) / steps,
                                dy=(args["to_y"] - args["from_y"]) / steps,
                            )
                        self.button(button, 0, epoch)
                    elif name == "scroll":
                        self.emit("move", epoch, x=args["x"], y=args["y"])
                        direction = args["direction"]
                        steps = max(1, round(args.get("pages", 1) * 3)) * (
                            -1 if direction in ("up", "left") else 1
                        )
                        self.emit(
                            "scroll",
                            epoch,
                            axis=1 if direction in ("left", "right") else 0,
                            value=steps * 15,
                            steps=steps,
                        )
                    elif name == "press_key":
                        self.chord(args["key"], epoch, args.get("duration_ms", 150))
                    elif name == "type_text":
                        text_delivery = self.type_text(
                            args["text"], epoch, text_deadline
                        )
                self.check(self.status(), epoch)
            finally:
                self.release(epoch)
            result = self.observe(
                w,
                args,
                settle=True,
                text_delivery=text_delivery if name == "type_text" else None,
            )
            self.check(self.status(), epoch)
            return result
