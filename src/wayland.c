#define _GNU_SOURCE
#include "ncu-control-v1.h"
#include "virtual-keyboard-unstable-v1.h"
#include "wlr-foreign-toplevel-management-unstable-v1.h"
#include "wlr-screencopy-unstable-v1.h"
#include "wlr-virtual-pointer-unstable-v1.h"
#include <errno.h>
#include <json-c/json.h>
#include <math.h>
#include <png.h>
#include <poll.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>
#include <time.h>
#include <unistd.h>
#include <wayland-client.h>
#include <xkbcommon/xkbcommon.h>

static struct wl_display *display;
static struct wl_shm *shm;
static struct wl_seat *seat;
static struct zwlr_screencopy_manager_v1 *capture_manager;
static struct zwlr_virtual_pointer_manager_v1 *pointer_manager;
static struct zwp_virtual_keyboard_manager_v1 *keyboard_manager;
static struct zwlr_foreign_toplevel_manager_v1 *toplevel_manager;
static struct zwlr_virtual_pointer_v1 *pointer;
static struct zwp_virtual_keyboard_v1 *keyboard;
static struct ncu_control_v1 *control;
static struct xkb_context *xkb;
static struct xkb_keymap *keymap;
static char *default_keymap;
static uint32_t epoch, mode;
static bool armed, pointer_valid, pointer_locked;
static double pointer_x, pointer_y;
static uint32_t barrier_cookie, barrier_status;
static bool barrier_pending;
static json_object *protocols;
struct output {
    struct wl_output *proxy;
    uint32_t id;
    int width, height, scale, transform;
    char *name;
};
static struct output outputs[16];
static size_t output_count;
struct window {
    struct zwlr_foreign_toplevel_handle_v1 *proxy;
    unsigned id;
    char *title, *app;
    bool active, maximized, minimized;
    struct window *next;
};
static struct window *windows;
static unsigned next_window = 1;
static uint32_t now_ms(void) {
    struct timespec t;
    clock_gettime(CLOCK_MONOTONIC, &t);
    return t.tv_sec * 1000 + t.tv_nsec / 1000000;
}
static void die(const char *s) {
    fprintf(stderr, "ncu-wayland: %s\n", s);
    exit(1);
}
static json_object *obj(void) {
    return json_object_new_object();
}
#define ADD(o, k, v) json_object_object_add(o, k, v)
#define INT(o, k, v) ADD(o, k, json_object_new_int64(v))
#define STR(o, k, v) ADD(o, k, json_object_new_string((v) ? (v) : ""))
#define BOOL(o, k, v) ADD(o, k, json_object_new_boolean(v))
static json_object *get(json_object *o, const char *k) {
    json_object *v = NULL;
    json_object_object_get_ex(o, k, &v);
    return v;
}
static int64_t num(json_object *o, const char *k) {
    return json_object_get_int64(get(o, k));
}
static const char *str(json_object *o, const char *k) {
    return json_object_get_string(get(o, k));
}
static json_object *error(const char *s) {
    json_object *o = obj();
    STR(o, "error", s);
    return o;
}
static int pump(int timeout) {
    if (wl_display_dispatch_pending(display) < 0)
        die("compositor disconnected");
    while (wl_display_prepare_read(display) != 0)
        if (wl_display_dispatch_pending(display) < 0)
            die("dispatch failed");
    if (wl_display_flush(display) < 0 && errno != EAGAIN)
        die("flush failed");
    struct pollfd p = {wl_display_get_fd(display), POLLIN, 0};
    int n = poll(&p, 1, timeout);
    if (n > 0 && (p.revents & POLLIN)) {
        if (wl_display_read_events(display) < 0)
            die("read failed");
    } else
        wl_display_cancel_read(display);
    if (n > 0 && (p.revents & (POLLHUP | POLLERR)))
        die("compositor disconnected");
    if (wl_display_dispatch_pending(display) < 0)
        die("dispatch failed");
    return n;
}
static void synced(void *data, struct wl_callback *cb, uint32_t serial) {
    *(bool *)data = true;
    wl_callback_destroy(cb);
}
static const struct wl_callback_listener sync_listener = {synced};
static void sync_display(void) {
    bool done = false;
    struct wl_callback *cb = wl_display_sync(display);
    wl_callback_add_listener(cb, &sync_listener, &done);
    uint32_t start = now_ms();
    while (!done) {
        if (now_ms() - start > 3000)
            die("compositor acknowledgement timed out");
        pump(50);
    }
}
static void control_state(void *d, struct ncu_control_v1 *c, uint32_t m, uint32_t e) {
    pointer_valid = false;
    mode = m;
    epoch = e;
    armed = false;
}
static void control_armed(void *d, struct ncu_control_v1 *c, uint32_t e, uint32_t a) {
    armed = a && epoch == e;
}
static void control_barrier(void *d, struct ncu_control_v1 *c, uint32_t cookie, uint32_t status) {
    if (cookie == barrier_cookie) {
        barrier_pending = false;
        barrier_status = status;
    }
}
static void control_role(void *d, struct ncu_control_v1 *c, uint32_t preview) {}
static void control_pointer(void *d, struct ncu_control_v1 *c, uint32_t e,
                            uint32_t locked, wl_fixed_t x, wl_fixed_t y) {
    if (e != epoch) return;
    pointer_valid = true;
    pointer_locked = locked;
    pointer_x = wl_fixed_to_double(x);
    pointer_y = wl_fixed_to_double(y);
}
static const struct ncu_control_v1_listener control_listener = {
    .state = control_state, .armed = control_armed,
    .barrier_done = control_barrier, .role = control_role, .pointer_lock = control_pointer,
};
static void geometry(void *d, struct wl_output *p, int32_t x, int32_t y, int32_t w, int32_t h,
                     int32_t sub, const char *make, const char *model, int32_t transform) {
    ((struct output *)d)->transform = transform;
}
static void output_mode(void *d, struct wl_output *p, uint32_t flags, int32_t w, int32_t h,
                        int32_t rate) {
    if (flags & WL_OUTPUT_MODE_CURRENT) {
        ((struct output *)d)->width = w;
        ((struct output *)d)->height = h;
    }
}
static void output_done(void *d, struct wl_output *p) {}
static void scale(void *d, struct wl_output *p, int32_t s) {
    ((struct output *)d)->scale = s;
}
static void name(void *d, struct wl_output *p, const char *s) {
    struct output *o = d;
    free(o->name);
    o->name = strdup(s);
}
static void description(void *d, struct wl_output *p, const char *s) {}
static const struct wl_output_listener output_listener = {geometry, output_mode, output_done,
                                                          scale,    name,        description};
static void title(void *d, struct zwlr_foreign_toplevel_handle_v1 *p, const char *s) {
    struct window *w = d;
    free(w->title);
    w->title = strdup(s);
}
static void appid(void *d, struct zwlr_foreign_toplevel_handle_v1 *p, const char *s) {
    struct window *w = d;
    free(w->app);
    w->app = strdup(s);
}
static void enter(void *d, struct zwlr_foreign_toplevel_handle_v1 *p, struct wl_output *o) {}
static void leave(void *d, struct zwlr_foreign_toplevel_handle_v1 *p, struct wl_output *o) {}
static void state(void *d, struct zwlr_foreign_toplevel_handle_v1 *p, struct wl_array *a) {
    struct window *w = d;
    w->active = w->maximized = w->minimized = false;
    uint32_t *v;
    wl_array_for_each(v, a) {
        if (*v == 2)
            w->active = true;
        if (*v == 0)
            w->maximized = true;
        if (*v == 1)
            w->minimized = true;
    }
}
static void window_done(void *d, struct zwlr_foreign_toplevel_handle_v1 *p) {}
static void closed(void *d, struct zwlr_foreign_toplevel_handle_v1 *p) {
    struct window *w = d;
    w->proxy = NULL;
    zwlr_foreign_toplevel_handle_v1_destroy(p);
}
static void parent(void *d, struct zwlr_foreign_toplevel_handle_v1 *p,
                   struct zwlr_foreign_toplevel_handle_v1 *q) {}
static const struct zwlr_foreign_toplevel_handle_v1_listener window_listener = {
    title, appid, enter, leave, state, window_done, closed, parent};
static void toplevel(void *d, struct zwlr_foreign_toplevel_manager_v1 *p,
                     struct zwlr_foreign_toplevel_handle_v1 *t) {
    struct window *w = calloc(1, sizeof(*w));
    w->proxy = t;
    w->id = next_window++;
    w->next = windows;
    windows = w;
    zwlr_foreign_toplevel_handle_v1_add_listener(t, &window_listener, w);
}
static void finished(void *d, struct zwlr_foreign_toplevel_manager_v1 *p) {
    die("toplevel manager finished");
}
static const struct zwlr_foreign_toplevel_manager_v1_listener manager_listener = {toplevel,
                                                                                  finished};
static void global(void *d, struct wl_registry *r, uint32_t id, const char *i, uint32_t v) {
    json_object *p = obj();
    STR(p, "interface", i);
    INT(p, "version", v);
    json_object_array_add(protocols, p);
#define BIND(n, var, version)                                                                      \
    if (!strcmp(i, #n))                                                                            \
    var = wl_registry_bind(r, id, &n##_interface, v < version ? v : version)
    BIND(wl_shm, shm, 1);
    BIND(wl_seat, seat, 7);
    BIND(zwlr_screencopy_manager_v1, capture_manager, 3);
    BIND(zwlr_virtual_pointer_manager_v1, pointer_manager, 2);
    BIND(zwp_virtual_keyboard_manager_v1, keyboard_manager, 1);
    if (!strcmp(i, "ncu_control_v1")) {
        if (v < 5)
            die("NCU control v5 required; rebuild labwc and start a new session");
        control = wl_registry_bind(r, id, &ncu_control_v1_interface, 5);
        ncu_control_v1_add_listener(control, &control_listener, NULL);
    }
    if (!strcmp(i, "zwlr_foreign_toplevel_manager_v1")) {
        toplevel_manager =
            wl_registry_bind(r, id, &zwlr_foreign_toplevel_manager_v1_interface, v < 3 ? v : 3);
        zwlr_foreign_toplevel_manager_v1_add_listener(toplevel_manager, &manager_listener, NULL);
    }
    if (!strcmp(i, "wl_output") && output_count < 16) {
        struct output *o = &outputs[output_count++];
        o->id = id;
        o->scale = 1;
        o->proxy = wl_registry_bind(r, id, &wl_output_interface, v < 4 ? v : 4);
        wl_output_add_listener(o->proxy, &output_listener, o);
    }
}
static void removed(void *d, struct wl_registry *r, uint32_t id) {
    for (size_t i = 0; i < output_count; i++)
        if (outputs[i].id == id) {
            wl_output_release(outputs[i].proxy);
            outputs[i].proxy = NULL;
        }
}
static const struct wl_registry_listener registry_listener = {global, removed};
struct capture {
    struct wl_buffer *buffer;
    void *pixels;
    size_t size;
    uint32_t width, height, stride, format, flags;
    bool done, failed;
    uint64_t seconds;
    uint32_t nsec;
};
static void buffer(void *d, struct zwlr_screencopy_frame_v1 *f, uint32_t format, uint32_t w,
                   uint32_t h, uint32_t stride) {
    struct capture *c = d;
    c->width = w;
    c->height = h;
    c->stride = stride;
    c->format = format;
    if (!w || !h || w > 16384 || h > 16384 || stride < w * 4 || stride > 131072) {
        c->failed = c->done = true;
        return;
    }
    c->size = (size_t)stride * h;
    int fd = memfd_create("ncu-capture", MFD_CLOEXEC);
    if (fd < 0 || ftruncate(fd, c->size) < 0)
        die("shm allocation failed");
    c->pixels = mmap(NULL, c->size, PROT_READ | PROT_WRITE, MAP_SHARED, fd, 0);
    if (c->pixels == MAP_FAILED)
        die("mmap failed");
    struct wl_shm_pool *pool = wl_shm_create_pool(shm, fd, c->size);
    c->buffer = wl_shm_pool_create_buffer(pool, 0, w, h, stride, format);
    wl_shm_pool_destroy(pool);
    close(fd);
}
static void flags(void *d, struct zwlr_screencopy_frame_v1 *f, uint32_t flags) {
    ((struct capture *)d)->flags = flags;
}
static void ready(void *d, struct zwlr_screencopy_frame_v1 *f, uint32_t hi, uint32_t lo,
                  uint32_t ns) {
    struct capture *c = d;
    c->seconds = ((uint64_t)hi << 32) | lo;
    c->nsec = ns;
    c->done = true;
}
static void failed(void *d, struct zwlr_screencopy_frame_v1 *f) {
    struct capture *c = d;
    c->failed = c->done = true;
}
static void damage(void *d, struct zwlr_screencopy_frame_v1 *f, uint32_t x, uint32_t y, uint32_t w,
                   uint32_t h) {}
static void dmabuf(void *d, struct zwlr_screencopy_frame_v1 *f, uint32_t format, uint32_t w,
                   uint32_t h) {}
static void buffer_done(void *d, struct zwlr_screencopy_frame_v1 *f) {
    struct capture *c = d;
    if (c->buffer && !c->failed)
        zwlr_screencopy_frame_v1_copy(f, c->buffer);
    else
        c->failed = c->done = true;
}
static const struct zwlr_screencopy_frame_v1_listener capture_listener = {
    buffer, flags, ready, failed, damage, dmabuf, buffer_done};
static json_object *capture(const char *path, struct output *o) {
    if (wl_proxy_get_version((struct wl_proxy *)capture_manager) < 3)
        return error("screencopy v3 required");
    if (o->transform != WL_OUTPUT_TRANSFORM_NORMAL)
        return error("transformed output unsupported");
    struct capture c = {0};
    struct zwlr_screencopy_frame_v1 *f =
        zwlr_screencopy_manager_v1_capture_output(capture_manager, 0, o->proxy);
    zwlr_screencopy_frame_v1_add_listener(f, &capture_listener, &c);
    uint32_t start = now_ms();
    while (!c.done && now_ms() - start < 3000)
        pump(50);
    json_object *result;
    if (!c.done || c.failed)
        result =
            error("capture failed or timed out; host frame throttling may require headless mode");
    else if (c.format != WL_SHM_FORMAT_XRGB8888 && c.format != WL_SHM_FORMAT_ARGB8888 &&
             c.format != WL_SHM_FORMAT_XBGR8888 && c.format != WL_SHM_FORMAT_ABGR8888)
        result = error("unsupported shm pixel format");
    else {
        uint8_t *rgb = malloc((size_t)c.width * c.height * 3);
        bool bgr = c.format == WL_SHM_FORMAT_XRGB8888 || c.format == WL_SHM_FORMAT_ARGB8888;
        for (uint32_t y = 0; y < c.height; y++) {
            uint32_t sy = (c.flags & 1) ? c.height - y - 1 : y;
            uint8_t *row = (uint8_t *)c.pixels + sy * c.stride;
            for (uint32_t x = 0; x < c.width; x++) {
                size_t n = ((size_t)y * c.width + x) * 3;
                rgb[n] = row[x * 4 + (bgr ? 2 : 0)];
                rgb[n + 1] = row[x * 4 + 1];
                rgb[n + 2] = row[x * 4 + (bgr ? 0 : 2)];
            }
        }
        png_image image = {.version = PNG_IMAGE_VERSION,
                           .width = c.width,
                           .height = c.height,
                           .format = PNG_FORMAT_RGB};
        if (!png_image_write_to_file(&image, path, 0, rgb, 0, NULL))
            result = error(image.message);
        else {
            result = obj();
            INT(result, "width", c.width);
            INT(result, "height", c.height);
            INT(result, "scale", o->scale);
            INT(result, "frame_seconds", c.seconds);
            INT(result, "frame_nanoseconds", c.nsec);
            STR(result, "path", path);
            STR(result, "output", o->name);
        }
        free(rgb);
        png_image_free(&image);
    }
    zwlr_screencopy_frame_v1_destroy(f);
    if (c.buffer)
        wl_buffer_destroy(c.buffer);
    if (c.pixels)
        munmap(c.pixels, c.size);
    return result;
}
static void set_keymap(const char *s) {
    int fd = memfd_create("ncu-keymap", MFD_CLOEXEC);
    size_t n = strlen(s) + 1;
    if (fd < 0 || write(fd, s, n) != (ssize_t)n)
        die("keymap failed");
    zwp_virtual_keyboard_v1_keymap(keyboard, WL_KEYBOARD_KEYMAP_FORMAT_XKB_V1, fd, n);
    close(fd);
}
static json_object *status(void) {
    json_object *r = obj(), *a = json_object_new_array(), *outs = json_object_new_array();
    INT(r, "epoch", epoch);
    STR(r, "mode", mode ? "agent" : "manual");
    BOOL(r, "armed", armed);
    json_object *p = NULL;
    if (pointer_valid) {
        p = obj();
        INT(p, "epoch", epoch);
        BOOL(p, "locked", pointer_locked);
        ADD(p, "x", json_object_new_double(pointer_x));
        ADD(p, "y", json_object_new_double(pointer_y));
    }
    ADD(r, "pointer", p);
    BOOL(r, "text_barrier_pending", barrier_pending);
    for (struct window *w = windows; w; w = w->next)
        if (w->proxy) {
            json_object *j = obj();
            INT(j, "id", w->id);
            STR(j, "title", w->title);
            STR(j, "app_id", w->app);
            BOOL(j, "active", w->active);
            BOOL(j, "maximized", w->maximized);
            BOOL(j, "minimized", w->minimized);
            json_object_array_add(a, j);
        }
    for (size_t i = 0; i < output_count; i++)
        if (outputs[i].proxy) {
            struct output *o = &outputs[i];
            json_object *j = obj();
            INT(j, "id", o->id);
            STR(j, "name", o->name);
            INT(j, "width", o->width);
            INT(j, "height", o->height);
            INT(j, "scale", o->scale);
            INT(j, "transform", o->transform);
            json_object_array_add(outs, j);
        }
    ADD(r, "windows", a);
    ADD(r, "outputs", outs);
    return r;
}
static json_object *barrier_result(void) {
    if (!mode || !armed)
        return error("ownership revoked during text input");
    if (barrier_pending) {
        json_object *r = obj();
        BOOL(r, "pending", true);
        return r;
    }
    switch (barrier_status) {
    case 0:
        return obj();
    case 1:
        return error("ownership revoked during text input");
    case 2:
        return error("text input requires a focused XDG application");
    case 3:
        return error("text input client did not answer ping within 1000 ms; text may be partial");
    case 4:
        return error("text input focus lost or application closed; text may be partial");
    default:
        return error("text input barrier already pending");
    }
}
static json_object *start_barrier(uint32_t requested_epoch) {
    barrier_pending = true;
    barrier_status = 0;
    ncu_control_v1_read_barrier(control, requested_epoch, ++barrier_cookie);
    /* Return to Python between short waits, allowing mode/cancellation RPCs. */
    pump(0);
    return barrier_result();
}
static bool text_keycode(int64_t code) {
    /* Keep in sync with bridge.py's printable positions and Tab/Return. Never
     * map ordinary text onto physical editing, modifier, or function keys. */
    return (code >= 2 && code <= 13) || (code >= 16 && code <= 27) || (code >= 30 && code <= 41) ||
           (code >= 43 && code <= 53) || code == 57 || code == 15 || code == 28;
}
static json_object *command(json_object *q) {
    ncu_control_v1_get_pointer(control);
    sync_display();
    const char *op = str(q, "op");
    if (!op)
        return error("missing op");
    if (!strcmp(op, "status"))
        return status();
    if (!strcmp(op, "protocols"))
        return json_object_get(protocols);
    if (!strcmp(op, "mode")) {
        ncu_control_v1_set_mode(control, num(q, "agent") ? 1 : 0);
        sync_display();
        return status();
    }
    if (!strcmp(op, "arm")) {
        ncu_control_v1_arm(control, num(q, "epoch"));
        sync_display();
        /* A revoked text action cannot restore its temporary map. Reset it on
         * the next valid lease before resolving/sending ordinary key chords. */
        if (armed) {
            set_keymap(default_keymap);
            sync_display();
        }
        return armed ? status() : error("ownership revoked");
    }
    if (!strcmp(op, "resize")) {
        ncu_control_v1_resize(control, num(q, "width"), num(q, "height"), num(q, "scale"));
        sync_display();
        return status();
    }
    if (!strcmp(op, "disarm")) {
        ncu_control_v1_disarm(control);
        armed = false;
        sync_display();
        return status();
    }
    struct output *out = NULL;
    for (size_t i = 0; i < output_count; i++)
        if (outputs[i].proxy) {
            if (out)
                return error("exactly one output required");
            out = &outputs[i];
        }
    if (!out)
        return error("no output");
    if (!strcmp(op, "capture")) {
        const char *path = str(q, "path");
        if (!path)
            return error("missing path");
        return capture(path, out);
    }
    if (!strcmp(op, "resolve")) {
        const char *key = str(q, "key");
        if (!key)
            return error("missing key");
        xkb_keysym_t sym = xkb_keysym_from_name(key, XKB_KEYSYM_CASE_INSENSITIVE);
        if (strlen(key) == 1)
            sym = (unsigned char)key[0];
        for (xkb_keycode_t k = xkb_keymap_min_keycode(keymap); k <= xkb_keymap_max_keycode(keymap);
             k++)
            for (int l = 0; l < 2; l++) {
                const xkb_keysym_t *syms;
                int n = xkb_keymap_key_get_syms_by_level(keymap, k, 0, l, &syms);
                if (n == 1 && sym && syms[0] == sym) {
                    json_object *r = obj();
                    INT(r, "code", k - 8);
                    INT(r, "modifiers", l ? 1 : 0);
                    return r;
                }
            }
        return error("unsupported key");
    }
    if (!mode || !armed || num(q, "epoch") != epoch)
        return error("ownership revoked");
    if (!strcmp(op, "read_barrier")) {
        if (barrier_pending)
            return error("text input barrier already pending");
        return start_barrier(epoch);
    }
    if (!strcmp(op, "barrier_poll")) {
        if (barrier_pending)
            pump(10);
        return barrier_result();
    }
    if (!strcmp(op, "key_batch")) {
        json_object *codes = get(q, "codes");
        if (barrier_pending || !json_object_is_type(codes, json_type_array) ||
            json_object_array_length(codes) == 0 || json_object_array_length(codes) > 64)
            return error("expected 1 to 64 keycodes with no pending barrier");
        for (size_t i = 0; i < json_object_array_length(codes); i++) {
            json_object *code = json_object_array_get_idx(codes, i);
            if (!json_object_is_type(code, json_type_int) ||
                !text_keycode(json_object_get_int64(code)))
                return error("invalid text keycode");
        }
        for (size_t i = 0; i < json_object_array_length(codes); i++) {
            uint32_t code = json_object_get_int(json_object_array_get_idx(codes, i));
            zwp_virtual_keyboard_v1_key(keyboard, now_ms(), code, 1);
            zwp_virtual_keyboard_v1_key(keyboard, now_ms(), code, 0);
        }
        return start_barrier(epoch);
    }
    if (!strcmp(op, "activate") || !strcmp(op, "maximize") || !strcmp(op, "minimize")) {
        struct window *w = windows;
        while (w && (w->id != num(q, "id") || !w->proxy))
            w = w->next;
        if (!w)
            return error("stale window");
        if (!strcmp(op, "maximize"))
            zwlr_foreign_toplevel_handle_v1_set_maximized(w->proxy);
        else if (!strcmp(op, "minimize"))
            zwlr_foreign_toplevel_handle_v1_set_minimized(w->proxy);
        else {
            zwlr_foreign_toplevel_handle_v1_unset_minimized(w->proxy);
            zwlr_foreign_toplevel_handle_v1_activate(w->proxy, seat);
        }
    } else if (!strcmp(op, "move")) {
        if (!pointer_valid)
            return error("pointer state unavailable; refresh with get_app_state before absolute positioning");
        if (pointer_locked)
            return error("absolute positioning unavailable while pointer locked; use mouse_move(dx, dy)");
        double x = json_object_get_double(get(q, "x")), y = json_object_get_double(get(q, "y"));
        if (x < 0 || y < 0 || x >= out->width || y >= out->height)
            return error("coordinates outside screenshot");
        zwlr_virtual_pointer_v1_motion_absolute(pointer, now_ms(), x, y, out->width, out->height);
        zwlr_virtual_pointer_v1_frame(pointer);
    } else if (!strcmp(op, "relative")) {
        double dx = json_object_get_double(get(q, "dx")) / out->scale;
        double dy = json_object_get_double(get(q, "dy")) / out->scale;
        if (!isfinite(dx) || !isfinite(dy) || fabs(dx) > 8388607 || fabs(dy) > 8388607)
            return error("relative movement outside protocol bounds");
        zwlr_virtual_pointer_v1_motion(pointer, now_ms(),
                                      wl_fixed_from_double(dx), wl_fixed_from_double(dy));
        zwlr_virtual_pointer_v1_frame(pointer);
    } else if (!strcmp(op, "button")) {
        zwlr_virtual_pointer_v1_button(pointer, now_ms(), num(q, "button"), num(q, "state"));
        zwlr_virtual_pointer_v1_frame(pointer);
    } else if (!strcmp(op, "key"))
        zwp_virtual_keyboard_v1_key(keyboard, now_ms(), num(q, "code"), num(q, "state"));
    else if (!strcmp(op, "mods"))
        zwp_virtual_keyboard_v1_modifiers(keyboard, num(q, "mask"), 0, 0, 0);
    else if (!strcmp(op, "keymap"))
        set_keymap(str(q, "text") ? str(q, "text") : default_keymap);
    else if (!strcmp(op, "scroll")) {
        zwlr_virtual_pointer_v1_axis_source(pointer, WL_POINTER_AXIS_SOURCE_WHEEL);
        zwlr_virtual_pointer_v1_axis_discrete(
            pointer, now_ms(), num(q, "axis"),
            wl_fixed_from_double(json_object_get_double(get(q, "value"))), num(q, "steps"));
        zwlr_virtual_pointer_v1_frame(pointer);
    } else
        return error("unknown op");
    sync_display();
    if (!mode || num(q, "epoch") != epoch)
        return error("ownership revoked during action");
    return obj();
}
int main(void) {
    /* Never consult WAYLAND_DISPLAY: only the inherited, authorized fd. */
    const char *fd = getenv("NCU_WAYLAND_FD");
    if (!fd)
        die("NCU_WAYLAND_FD required; host fallback forbidden");
    char *end;
    long n = strtol(fd, &end, 10);
    if (*end || n < 3)
        die("invalid fd");
    display = wl_display_connect_to_fd(n);
    if (!display)
        die("connect failed");
    protocols = json_object_new_array();
    struct wl_registry *registry = wl_display_get_registry(display);
    wl_registry_add_listener(registry, &registry_listener, NULL);
    sync_display();
    sync_display();
    if (!control || !pointer_manager || !keyboard_manager || !capture_manager ||
        !toplevel_manager || !seat || !shm)
        die("required private/Wayland protocols unavailable");
    pointer = zwlr_virtual_pointer_manager_v1_create_virtual_pointer(pointer_manager, seat);
    keyboard = zwp_virtual_keyboard_manager_v1_create_virtual_keyboard(keyboard_manager, seat);
    xkb = xkb_context_new(XKB_CONTEXT_NO_FLAGS);
    struct xkb_rule_names names = {.layout = "us"};
    keymap = xkb_keymap_new_from_names(xkb, &names, XKB_KEYMAP_COMPILE_NO_FLAGS);
    if (!keymap)
        die("xkb keymap failed");
    default_keymap = xkb_keymap_get_as_string(keymap, XKB_KEYMAP_FORMAT_TEXT_V1);
    set_keymap(default_keymap);
    sync_display();
    setvbuf(stdout, NULL, _IOLBF, 0);
    char line[1048576];
    size_t used = 0;
    for (;;) {
        if (wl_display_dispatch_pending(display) < 0)
            die("disconnect");
        wl_display_flush(display);
        struct pollfd fds[2] = {{STDIN_FILENO, POLLIN, 0}, {wl_display_get_fd(display), POLLIN, 0}};
        if (poll(fds, 2, -1) < 0) {
            if (errno == EINTR)
                continue;
            die("poll failed");
        }
        if (fds[1].revents)
            pump(0);
        if (fds[0].revents & (POLLIN | POLLHUP)) {
            ssize_t count = read(0, line + used, sizeof(line) - used - 1);
            if (count <= 0)
                break;
            used += count;
            line[used] = 0;
            char *start = line, *nl;
            while ((nl = strchr(start, '\n'))) {
                *nl = 0;
                json_object *q = json_tokener_parse(start);
                json_object *r = q ? command(q) : error("invalid JSON");
                puts(json_object_to_json_string_ext(r, JSON_C_TO_STRING_PLAIN));
                json_object_put(r);
                if (q)
                    json_object_put(q);
                start = nl + 1;
            }
            used -= start - line;
            memmove(line, start, used);
            if (used >= sizeof(line) - 1)
                die("command too large");
        }
    }
    wl_display_disconnect(display);
    return 0;
}
