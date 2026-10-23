"""Computer Use public-adapter vocabulary, with documented Wayland extensions."""


def field(kind, description="", **kw):
    return dict(type=kind, description=description, **kw)


S = field("string")
N = field("number")
I = field("integer")
APP = field(
    "string",
    "App ID, unique window title, or session-qualified window ID from list_apps.",
)
MOD = field(
    "array",
    "Held modifiers for the action.",
    items=field("string", enum=["shift", "ctrl", "alt", "super"]),
    maxItems=4,
    uniqueItems=True,
)
BUTTON = field("string", enum=["left", "right", "middle"])


def tool(name, description, properties, required, read=False):
    return dict(
        name=name,
        description=description,
        inputSchema=dict(
            type="object",
            properties=properties,
            required=required,
            additionalProperties=False,
        ),
        annotations=dict(readOnlyHint=read, destructiveHint=False, openWorldHint=False),
    )


TOOLS = [
    tool(
        "list_apps",
        "List running windows only in this isolated Wayland session.",
        {},
        [],
        True,
    ),
    tool(
        "get_app_state",
        "Get a fresh output screenshot, window metadata and available AT-SPI tree. Coordinates refer to the entire screenshot, including decorations.",
        dict(
            app=APP,
            text_limit={
                "anyOf": [
                    field("integer", minimum=0, maximum=100000),
                    field("string", enum=["max"]),
                ]
            },
            max_tree_nodes=field("integer", minimum=1, maximum=2000),
            max_tree_depth=field("integer", minimum=1, maximum=64),
        ),
        ["app"],
        True,
    ),
    tool(
        "click",
        "Click an AT-SPI element or screenshot coordinates. Observe first; resized screenshots invalidate coordinates.",
        dict(
            app=APP,
            element_index=S,
            x=N,
            y=N,
            click_count=field("integer", minimum=1, maximum=3),
            mouse_button=BUTTON,
            modifiers=MOD,
            click_method=field(
                "string",
                enum=["auto", "accessibility", "app_post", "sky_click", "global"],
            ),
        ),
        ["app"],
    ),
    tool(
        "type_text",
        "Type literal Unicode text through a virtual Wayland keyboard in receiver-paced batches. A client pong has a 1-second deadline; the action has a 120-second deadline. Cancellation or timeout may leave partial text.",
        dict(app=APP, text=field("string", maxLength=128000)),
        ["app", "text"],
    ),
    tool(
        "press_key",
        "Hold an XKB key or chord for duration_ms (default 150 ms), such as Return or ctrl+a.",
        dict(app=APP, key=field("string", maxLength=128),
             duration_ms=field("integer", minimum=1, maximum=10000, default=150)),
        ["app", "key"],
    ),
    tool(
        "mouse_move",
        "Move without a held button by screenshot-pixel deltas, including while locked. Observe first.",
        dict(app=APP, dx=N, dy=N),
        ["app", "dx", "dy"],
    ),
    tool(
        "drag",
        "Drag between screenshot pixels, with optional mouse button and held modifiers.",
        dict(
            app=APP,
            from_x=N,
            from_y=N,
            to_x=N,
            to_y=N,
            mouse_button=BUTTON,
            modifiers=MOD,
            duration_ms=field("integer", minimum=50, maximum=10000),
        ),
        ["app", "from_x", "from_y", "to_x", "to_y"],
    ),
    tool(
        "scroll",
        "Scroll at screenshot coordinates, or use an exposed AT-SPI element. Coordinate scrolling uses wheel steps; pages defaults to 1 (three steps).",
        dict(
            app=APP,
            x=N,
            y=N,
            element_index=S,
            direction=field("string", enum=["up", "down", "left", "right"]),
            pages=field("number", minimum=0.01, maximum=100),
        ),
        ["app", "direction"],
    ),
    tool(
        "set_value",
        "Set text or numeric value through AT-SPI when supported.",
        dict(app=APP, element_index=S, value=S),
        ["app", "element_index", "value"],
    ),
    tool(
        "select_text",
        "Select a range of text through AT-SPI when supported.",
        dict(
            app=APP,
            element_index=S,
            start=field("integer", minimum=0),
            end=field("integer", minimum=0),
        ),
        ["app", "element_index", "start", "end"],
    ),
]
BY_NAME = {t["name"]: t for t in TOOLS}


def validate(schema, value, path="arguments"):
    if "anyOf" in schema:
        for variant in schema["anyOf"]:
            try:
                validate(variant, value, path)
                return
            except ValueError:
                pass
        raise ValueError(f"{path}: does not match supported types")
    types = {
        "object": dict,
        "array": list,
        "string": str,
        "integer": int,
        "number": (int, float),
    }
    if not isinstance(value, types[schema["type"]]) or isinstance(value, bool):
        raise ValueError(f'{path}: expected {schema["type"]}')
    if schema["type"] == "object":
        if set(value) - schema["properties"].keys():
            raise ValueError(f"{path}: unknown fields")
        if set(schema.get("required", [])) - value.keys():
            raise ValueError(f"{path}: missing required fields")
        for k, v in value.items():
            validate(schema["properties"][k], v, f"{path}.{k}")
    if schema["type"] == "array":
        if len(value) > schema.get("maxItems", 100):
            raise ValueError(f"{path}: too many items")
        if schema.get("uniqueItems") and len(set(value)) != len(value):
            raise ValueError(f"{path}: duplicates")
        for v in value:
            validate(schema["items"], v, path)
    if schema["type"] == "string" and len(value) > schema.get("maxLength", 100000):
        raise ValueError(f"{path}: too long")
    if schema["type"] in ("integer", "number"):
        import math

        if not math.isfinite(value) or not schema.get(
            "minimum", -1e8
        ) <= value <= schema.get("maximum", 1e8):
            raise ValueError(f"{path}: outside bounds")
    if "enum" in schema and value not in schema["enum"]:
        raise ValueError(f"{path}: unsupported value")

# Fixed-session adapters retain TOOLS verbatim. The broker requires an explicit
# identity on every desktop operation; there is deliberately no selected session.
import copy
MANAGED_TOOLS = []
for original in TOOLS:
    routed = copy.deepcopy(original)
    routed["inputSchema"]["properties"]["session_id"] = field("string", maxLength=128)
    routed["inputSchema"]["required"].append("session_id")
    MANAGED_TOOLS.append(routed)
MANAGED_TOOLS += [
    tool("create_session", "Create a background headless desktop. Reuse request_id on retry; differing parameters with that ID are rejected.",
         dict(name=field("string", maxLength=200), request_id=field("string", maxLength=200),
              width=field("integer", minimum=320, maximum=7680), height=field("integer", minimum=240, maximum=4320),
              owner=field("string", maxLength=200), task=field("string", maxLength=1000)),
         ["name", "request_id"]),
    tool("list_sessions", "List all managed desktops, including stopped and failed sessions.", {}, [], True),
    tool("get_session", "Inspect lifecycle, applications, ownership and attention status.", dict(session_id=S), ["session_id"], True),
    tool("launch_app", "Launch in this session's private environment. Process start does not establish that a window appeared or the app is ready.",
         dict(session_id=S, argv=field("array", items=field("string", maxLength=8192), maxItems=100), profile=S), ["session_id"]),
    tool("stop_session", "Terminate this session and its applications. Its stopped record remains visible.", dict(session_id=S), ["session_id"]),
    tool("request_help", "Mark Needs attention without opening or selecting any window. Notifications are locally opt-in.",
         dict(session_id=S, message=field("string", maxLength=2000)), ["session_id", "message"]),
    tool("cleanup_session", "Remove a stopped/failed session's runtime and registry record. Stop running sessions explicitly first.",
         dict(session_id=S), ["session_id"]),
    tool("list_launch_profiles", "List locally configured application launch profiles.", {}, [], True),
]
MANAGED_BY_NAME = {t["name"]: t for t in MANAGED_TOOLS}
