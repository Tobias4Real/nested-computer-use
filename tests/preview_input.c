/* Raw input for the disposable test host's private preview endpoint. Unlike
 * MCP click/drag, button commands do not first reposition the cursor. */
#include "ncu-control-v1.h"
#include "wlr-virtual-pointer-unstable-v1.h"
#include <assert.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>
#include <wayland-client.h>

static struct wl_display *display;
static struct wl_seat *seat;
static struct ncu_control_v1 *control;
static struct zwlr_virtual_pointer_manager_v1 *manager;
static uint32_t epoch;
static bool armed;

static void state(void *d, struct ncu_control_v1 *c, uint32_t mode, uint32_t e) {
    epoch = e;
    armed = false;
}
static void arm(void *d, struct ncu_control_v1 *c, uint32_t e, uint32_t accepted) {
    armed = accepted && epoch == e;
}
static const struct ncu_control_v1_listener listener = {.state = state, .armed = arm};
static void global(void *d, struct wl_registry *r, uint32_t id, const char *name, uint32_t v) {
    if (!strcmp(name, "ncu_control_v1")) {
        control = wl_registry_bind(r, id, &ncu_control_v1_interface, 1);
        ncu_control_v1_add_listener(control, &listener, NULL);
    } else if (!strcmp(name, "wl_seat")) {
        seat = wl_registry_bind(r, id, &wl_seat_interface, 1);
    } else if (!strcmp(name, "zwlr_virtual_pointer_manager_v1")) {
        manager = wl_registry_bind(r, id, &zwlr_virtual_pointer_manager_v1_interface, 1);
    }
}
static void removed(void *d, struct wl_registry *r, uint32_t id) {}
static const struct wl_registry_listener registry_listener = {global, removed};

int main(int argc, char **argv) {
    assert(argc == 2);
    display = wl_display_connect_to_fd(atoi(argv[1]));
    assert(display);
    struct wl_registry *registry = wl_display_get_registry(display);
    wl_registry_add_listener(registry, &registry_listener, NULL);
    assert(wl_display_roundtrip(display) >= 0);
    assert(control && seat && manager);
    ncu_control_v1_set_mode(control, 0);
    assert(wl_display_roundtrip(display) >= 0);
    ncu_control_v1_arm(control, epoch);
    assert(wl_display_roundtrip(display) >= 0 && armed);
    struct zwlr_virtual_pointer_v1 *pointer =
        zwlr_virtual_pointer_manager_v1_create_virtual_pointer(manager, seat);
    setvbuf(stdout, NULL, _IOLBF, 0);
    puts("ready");
    bool frozen = false;
    uint32_t frozen_ms = 0;
    char line[256], op[32];
    while (fgets(line, sizeof(line), stdin)) {
        double x = 0, y = 0;
        unsigned width = 0, height = 0;
        assert(sscanf(line, "%31s %lf %lf %u %u", op, &x, &y, &width, &height) >= 1);
        struct timespec now;
        clock_gettime(CLOCK_MONOTONIC, &now);
        uint32_t ms = now.tv_sec * 1000 + now.tv_nsec / 1000000;
        if (!strcmp(op, "freeze-time")) {
            frozen = true;
            frozen_ms = ms;
        } else if (!strcmp(op, "live-time")) {
            frozen = false;
        }
        if (frozen)
            ms = frozen_ms;
        if (!strcmp(op, "freeze-time") || !strcmp(op, "live-time")) {
            /* Test batching independently of timestamp granularity. */
        } else if (!strcmp(op, "move")) {
            assert(width && height);
            zwlr_virtual_pointer_v1_motion_absolute(pointer, ms, x, y, width, height);
        } else if (!strcmp(op, "relative")) {
            zwlr_virtual_pointer_v1_motion(pointer, ms, wl_fixed_from_double(x), wl_fixed_from_double(y));
        } else if (!strcmp(op, "button")) {
            zwlr_virtual_pointer_v1_button(pointer, ms, x, y);
        } else {
            assert(!"unknown command");
        }
        zwlr_virtual_pointer_v1_frame(pointer);
        assert(wl_display_roundtrip(display) >= 0 && armed);
        puts("ok");
    }
    ncu_control_v1_disarm(control);
    wl_display_roundtrip(display);
    wl_display_disconnect(display);
    return 0;
}
