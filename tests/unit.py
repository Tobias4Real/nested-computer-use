import json, os, subprocess, sys, tempfile, unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
from schemas import BY_NAME, validate
from ncu import read_session


class Isolation(unittest.TestCase):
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


if __name__ == "__main__":
    unittest.main()
