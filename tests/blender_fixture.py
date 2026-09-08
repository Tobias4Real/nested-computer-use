"""Read-only telemetry for end-to-end validation of UI actions."""

import bpy, gpu, json, os, time
from pathlib import Path

bpy.context.preferences.view.show_splash = False
path = Path(os.environ["XDG_RUNTIME_DIR"]) / "blender-state.json"


def sample():
    views = []
    for w in bpy.context.window_manager.windows:
        for a in w.screen.areas:
            if a.type == "VIEW_3D":
                r = a.spaces.active.region_3d
                views.append(
                    dict(
                        rotation=list(r.view_rotation),
                        location=list(r.view_location),
                        distance=r.view_distance,
                    )
                )
    result = dict(
        time=time.monotonic(),
        objects=[o.name for o in bpy.data.objects],
        views=views,
        gpu=dict(
            vendor=gpu.platform.vendor_get(),
            renderer=gpu.platform.renderer_get(),
            version=gpu.platform.version_get(),
        ),
        active_object=(
            bpy.context.active_object.name if bpy.context.active_object else None
        ),
    )
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(result))
    tmp.replace(path)
    return 0.1


bpy.app.timers.register(sample, first_interval=0.2, persistent=True)
