"""AT-SPI is isolated on the session bus, separate from the Wayland transport."""

import json, sys

refs = {}
try:
    import pyatspi
    from gi.repository import Atspi

    Atspi.set_timeout(500, 1000)
    available = True
except ImportError:
    available = False


def handle(q):
    global refs
    if not available:
        return dict(supported=False, reason="pyatspi unavailable")
    if q["op"] == "snapshot":
        refs = {}
        desktop = pyatspi.Registry.getDesktop(0)
        apps = [desktop[i] for i in range(desktop.childCount)]
        candidates = [
            a
            for a in apps
            if a and (a.name or "").lower() in (q["app"].lower(), q["title"].lower())
        ]
        if len(candidates) != 1:
            return dict(
                supported=False,
                reason="No unique matching application on the private AT-SPI bus",
                registered_apps=[a.name for a in apps if a],
                tree="",
            )
        lines = []
        seen = set()
        generation = q["generation"]

        def visit(node, depth):
            if not node or depth > q["max_depth"] or len(refs) >= q["max_nodes"]:
                return
            identity = node
            if identity in seen:
                return
            seen.add(identity)
            key = f"{generation}:{len(refs)}"
            refs[key] = node
            interfaces = list(node.get_interfaces())
            lines.append(
                f'{"  "*depth}{key} {node.getRoleName()} {node.name!r} [{", ".join(interfaces)}]'
            )
            for i in range(min(node.childCount, q["max_nodes"] - len(refs))):
                try:
                    visit(node[i], depth + 1)
                except Exception:
                    pass

        visit(candidates[0], 0)
        return dict(
            supported=True,
            tree="\n".join(lines),
            elements=len(refs),
            generation=generation,
        )
    key = q.get("element_index", "")
    if key not in refs or not key.startswith(q["window"] + ":"):
        return dict(
            supported=False, reason="Stale element reference; request a fresh state"
        )
    node = refs[key]
    if node.getState().contains(pyatspi.STATE_DEFUNCT):
        return dict(supported=False, reason="Element is defunct")
    op = q["op"]
    interfaces = set(node.get_interfaces())
    if op == "click" and "Action" in interfaces:
        a = node.queryAction()
        for i in range(a.nActions):
            if a.getName(i).lower() in ("click", "press", "activate", "toggle"):
                return dict(
                    supported=bool(a.doAction(i)), reason="AT-SPI action failed"
                )
    elif op == "set_value":
        if "EditableText" in interfaces:
            return dict(
                supported=bool(node.queryEditableText().setTextContents(q["value"]))
            )
        if "Value" in interfaces:
            node.queryValue().currentValue = float(q["value"])
            return dict(supported=True)
    elif op == "select_text" and "Text" in interfaces:
        t = node.queryText()
        start, end = q["start"], q["end"]
        if not 0 <= start <= end <= t.characterCount:
            return dict(supported=False, reason="Invalid text range")
        ok = (
            t.setSelection(0, start, end)
            if t.getNSelections()
            else t.addSelection(start, end)
        )
        return dict(supported=bool(ok))
    elif op == "scroll" and "Component" in interfaces:
        directions = {
            "up": pyatspi.SCROLL_TOP_EDGE,
            "down": pyatspi.SCROLL_BOTTOM_EDGE,
            "left": pyatspi.SCROLL_LEFT_EDGE,
            "right": pyatspi.SCROLL_RIGHT_EDGE,
        }
        return dict(
            supported=bool(node.queryComponent().scrollTo(directions[q["direction"]]))
        )
    return dict(
        supported=False,
        reason=f"{op} is not exposed by this element; interfaces: {sorted(interfaces)}",
    )


for line in sys.stdin:
    try:
        result = handle(json.loads(line))
    except Exception as e:
        result = dict(supported=False, reason=str(e))
    print(json.dumps(result), flush=True)
