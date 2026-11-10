/* Local, frame-clock-driven DMA-BUF viewer and manual input client.
 * GTK connects to the host for presentation; remote connects only to the
 * session's dedicated preview socket. No agent RPCs or image codecs here. */
#define _GNU_SOURCE
#include "linux-dmabuf-v1.h"
#include "ncu-control-v1.h"
#include "pointer-constraints-unstable-v1.h"
#include "relative-pointer-unstable-v1.h"
#include "virtual-keyboard-unstable-v1.h"
#include "wlr-screencopy-unstable-v1.h"
#include "wlr-virtual-pointer-unstable-v1.h"
#include <drm_fourcc.h>
#include <errno.h>
#include <fcntl.h>
#include <gbm.h>
#include <gdk/wayland/gdkwayland.h>
#include <glib-unix.h>
#include <gtk/gtk.h>
#include <json-c/json.h>
#include <linux/input-event-codes.h>
#include <math.h>
#include <stdbool.h>
#include <stdio.h>
#include <string.h>
#include <sys/mman.h>
#include <sys/socket.h>
#include <sys/un.h>
#include <unistd.h>
#include <wayland-client.h>
#include <xkbcommon/xkbcommon.h>

#define SLOTS 3
struct viewer;
struct slot {
    struct viewer *owner;
    struct wl_buffer *buffer;
    struct gbm_bo *bo;
    int fds[4], planes;
    void *pixels;
    size_t size;
    uint32_t width, height, stride, format;
    gint busy; /* GTK may release a texture from a rendering thread. */
};
struct modifier {
    uint32_t format;
    uint64_t modifier;
};
enum pointer_phase_kind { POINTER_ABSOLUTE, POINTER_PENDING, POINTER_LOCKED,
                          POINTER_RESTORING, POINTER_RELATIVE };
struct viewer {
    gint refs;
    struct wl_display *remote;
    struct wl_registry *registry;
    guint source, setup_timeout, failure_source;
    struct wl_callback *setup_sync;
    unsigned setup_phase;
    int connect_fd;
    bool ready;
    char *failure_message;
    int drm_fd;
    struct zwp_relative_pointer_v1 *host_relative;
    struct zwp_locked_pointer_v1 *host_lock;
    bool pointer_locked, toggle_down;
    enum pointer_phase_kind pointer_phase;
    bool nested_locked;
    struct wl_callback *restore_sync;
    guint restore_timeout;
    double lock_x, lock_y;
    uint64_t lock_changes;
    struct wl_shm *shm;
    struct wl_output *output;
    uint32_t output_id, output_width, output_height, output_generation, frame_generation;
    int output_scale;
    struct zwlr_screencopy_manager_v1 *capture;
    struct zwp_linux_dmabuf_v1 *dmabuf;
    struct zwlr_virtual_pointer_manager_v1 *pointer_manager;
    struct zwp_virtual_keyboard_manager_v1 *keyboard_manager;
    struct zwlr_virtual_pointer_v1 *pointer;
    struct zwp_virtual_keyboard_v1 *keyboard;
    struct ncu_control_v1 *control;
    struct wl_seat *seat;
    struct gbm_device *gbm;
    GArray *modifiers;
    struct slot slots[SLOTS], *writing;
    struct zwlr_screencopy_frame_v1 *frame;
    struct zwp_linux_buffer_params_v1 *params;
    bool params_pending;
    uint32_t shm_format, shm_width, shm_height, shm_stride, gpu_format, gpu_width, gpu_height;
    uint32_t frame_flags, epoch, mode;
    bool armed, takeover_pending, stopped, gpu_disabled, first_frame;
    bool keys[KEY_MAX + 1];
    unsigned buttons;
    double last_x, last_y;
    bool have_position;
    struct xkb_keymap *keymap;
    struct xkb_state *key_state;
    char *keymap_text;
    uint64_t frames, allocations;
    int64_t report_time;
    char *session_id;
    uint32_t shown_width, shown_height;
    bool shown_gpu;
};
static struct viewer *v;
static struct zwp_relative_pointer_manager_v1 *host_relative_manager;
static struct zwp_pointer_constraints_v1 *host_constraints;
static GtkWidget *window, *picture, *label, *take, *resume;
static GMainLoop *loop;
static const char *stats_path;
static bool force_shm, manager_mode;
static int viewer_exit_status;
static char *selected_id;
static void viewer_disconnect(void);
static bool viewer_connect(const char *endpoint, const char *id, const char *node);
static void viewer_failed(const char *message);

static void flush_remote(void) {
    if (!v->remote)
        return;
    if (wl_display_flush(v->remote) < 0 && errno != EAGAIN) {
        viewer_failed("Session viewer disconnected");
    }
}
static void status_label(void) {
    char text[256];
    /* Focus changes can release input after disconnect. Preserve the manager's
     * lifecycle/error message instead of describing an empty default viewer. */
    if (!v->remote || v->stopped) {
        gtk_widget_set_cursor_from_name(picture, "default");
        return;
    }
    if (!v->ready) {
        gtk_label_set_text(GTK_LABEL(label), "Connecting…");
        return;
    }
    if (!v->shown_width || !v->shown_height) {
        gtk_label_set_text(GTK_LABEL(label), "Connected · waiting for the desktop image…");
        return;
    }
    snprintf(text, sizeof(text), "%s · %u × %u · %s",
             v->armed  ? "You have control · F12 to return"
             : v->mode ? "Agent has control"
                    : "Paused · take control to interact",
             v->shown_width, v->shown_height, v->shown_gpu ? "GPU buffers" : "Shared memory");
    gtk_label_set_text(GTK_LABEL(label), text);
    gtk_widget_set_cursor_from_name(picture, v->armed ? "none" : "default");
}
static void write_stats(void) {
    if (!stats_path)
        return;
    graphene_point_t origin = GRAPHENE_POINT_INIT(0, 0), point = origin;
    if (!gtk_widget_compute_point(picture, window, &origin, &point))
        point = origin;
    char text[768];
    snprintf(text, sizeof(text),
             "{\"session_id\":\"%s\",\"frames\":%llu,\"allocations\":%llu,\"transport\":\"%s\",\"width\":%u,\"height\":%"
             "u,\"mode\":%u,\"armed\":%s,\"time\":%.6f,\"view\":[%.2f,%.2f,%d,%d],"
             "\"pointer_phase\":%u,\"nested_locked\":%s,\"lock_changes\":%llu,"
             "\"lock_position\":[%.3f,%.3f]}\n",
             v->session_id ? v->session_id : "", (unsigned long long)v->frames, (unsigned long long)v->allocations,
             v->shown_gpu ? "dmabuf" : "shm", v->shown_width, v->shown_height, v->mode,
             v->armed ? "true" : "false", g_get_monotonic_time() / 1000000.0, point.x, point.y,
             gtk_widget_get_width(picture), gtk_widget_get_height(picture), v->pointer_phase,
             v->nested_locked ? "true" : "false", (unsigned long long)v->lock_changes, v->lock_x, v->lock_y);
    g_file_set_contents(stats_path, text, -1, NULL);
}
static void slot_clear(struct slot *s) {
    if (s->buffer)
        wl_buffer_destroy(s->buffer);
    for (int i = 0; i < s->planes; i++)
        close(s->fds[i]);
    if (s->bo)
        gbm_bo_destroy(s->bo);
    if (s->pixels)
        munmap(s->pixels, s->size);
    struct viewer *owner = s->owner;
    memset(s, 0, sizeof(*s));
    s->owner = owner;
}
static void viewer_unref(struct viewer *viewer) {
    if (!g_atomic_int_dec_and_test(&viewer->refs))
        return;
    for (int i = 0; i < SLOTS; i++)
        slot_clear(&viewer->slots[i]);
    if (viewer->gbm)
        gbm_device_destroy(viewer->gbm);
    if (viewer->drm_fd >= 0)
        close(viewer->drm_fd);
    g_array_unref(viewer->modifiers);
    if (viewer->key_state)
        xkb_state_unref(viewer->key_state);
    if (viewer->keymap)
        xkb_keymap_unref(viewer->keymap);
    free(viewer->keymap_text);
    g_free(viewer->failure_message);
    g_free(viewer->session_id);
    g_free(viewer);
}
static struct viewer *viewer_new(void) {
    struct viewer *viewer = g_new0(struct viewer, 1);
    viewer->refs = 1;
    viewer->mode = 1;
    viewer->output_scale = 1;
    viewer->first_frame = true;
    viewer->drm_fd = -1;
    viewer->connect_fd = -1;
    viewer->modifiers = g_array_new(FALSE, FALSE, sizeof(struct modifier));
    for (int i = 0; i < SLOTS; i++)
        viewer->slots[i].owner = viewer;
    return viewer;
}
static void texture_released(gpointer data) {
    struct slot *s = data;
    struct viewer *owner = s->owner;
    /* Publishing availability allows GTK's thread to clear/reuse this slot. */
    g_atomic_int_set(&s->busy, 0);
    viewer_unref(owner);
}
static void copy_frame(void);
static bool allocate_shm(struct slot *s);
static void params_created(void *data, struct zwp_linux_buffer_params_v1 *params,
                           struct wl_buffer *buffer) {
    struct slot *s = data;
    s->buffer = buffer;
    v->params_pending = false;
    v->params = NULL;
    zwp_linux_buffer_params_v1_destroy(params);
    if (v->frame && v->writing == s)
        copy_frame();
    else
        slot_clear(s);
}
static void params_failed(void *data, struct zwp_linux_buffer_params_v1 *params) {
    struct slot *s = data;
    v->params_pending = false;
    v->params = NULL;
    zwp_linux_buffer_params_v1_destroy(params);
    slot_clear(s);
    if (!v->frame || v->writing != s)
        return;
    v->gpu_disabled = true;
    g_printerr("Compositor rejected DMA-BUF allocation; using shared memory\n");
    if (!allocate_shm(s))
        g_error("No supported preview buffer");
    copy_frame();
}
static const struct zwp_linux_buffer_params_v1_listener params_listener = {params_created,
                                                                           params_failed};
static GdkTexture *gpu_texture(struct slot *s, bool retain) {
    GdkDmabufTextureBuilder *b = gdk_dmabuf_texture_builder_new();
    gdk_dmabuf_texture_builder_set_display(b, gtk_widget_get_display(window));
    gdk_dmabuf_texture_builder_set_width(b, s->width);
    gdk_dmabuf_texture_builder_set_height(b, s->height);
    gdk_dmabuf_texture_builder_set_fourcc(b, s->format);
    gdk_dmabuf_texture_builder_set_modifier(b, gbm_bo_get_modifier(s->bo));
    gdk_dmabuf_texture_builder_set_n_planes(b, s->planes);
    for (int i = 0; i < s->planes; i++) {
        gdk_dmabuf_texture_builder_set_fd(b, i, s->fds[i]);
        gdk_dmabuf_texture_builder_set_stride(b, i, gbm_bo_get_stride_for_plane(s->bo, i));
        gdk_dmabuf_texture_builder_set_offset(b, i, gbm_bo_get_offset(s->bo, i));
    }
    GError *error = NULL;
    if (retain)
        g_atomic_int_inc(&s->owner->refs);
    GdkTexture *t = gdk_dmabuf_texture_builder_build(b, retain ? texture_released : NULL,
                                                     retain ? s : NULL, &error);
    if (retain && !t)
        viewer_unref(s->owner);
    if (error) {
        g_printerr("Preview DMA-BUF import: %s\n", error->message);
        g_error_free(error);
    }
    g_object_unref(b);
    return t;
}
static bool allocate_gpu(struct slot *s) {
    if (!v->gbm || !v->dmabuf || !v->gpu_format || force_shm || v->gpu_disabled)
        return false;
    GdkDmabufFormats *formats = gdk_display_get_dmabuf_formats(gtk_widget_get_display(window));
    uint64_t accepted[256];
    size_t count = 0;
    for (guint i = 0; i < v->modifiers->len && count < G_N_ELEMENTS(accepted); i++) {
        struct modifier m = g_array_index(v->modifiers, struct modifier, i);
        if (m.format == v->gpu_format && gdk_dmabuf_formats_contains(formats, m.format, m.modifier))
            accepted[count++] = m.modifier;
    }
    if (!count)
        return false;
    s->bo = gbm_bo_create_with_modifiers2(v->gbm, v->gpu_width, v->gpu_height, v->gpu_format, accepted, count,
                                          GBM_BO_USE_RENDERING);
    if (!s->bo)
        return false;
    s->width = v->gpu_width;
    s->height = v->gpu_height;
    s->format = v->gpu_format;
    int planes = gbm_bo_get_plane_count(s->bo);
    if (planes < 1 || planes > 4) {
        slot_clear(s);
        return false;
    }
    for (int i = 0; i < planes; i++) {
        int fd = gbm_bo_get_fd_for_plane(s->bo, i);
        if (fd < 0) {
            slot_clear(s);
            return false;
        }
        s->fds[s->planes++] = fd;
    }
    /* Check GTK's format/plane validation before giving this allocation to capture. */
    GdkTexture *probe = gpu_texture(s, false);
    if (!probe) {
        slot_clear(s);
        return false;
    }
    g_object_unref(probe);
    struct zwp_linux_buffer_params_v1 *params = zwp_linux_dmabuf_v1_create_params(v->dmabuf);
    uint64_t mod = gbm_bo_get_modifier(s->bo);
    for (int i = 0; i < planes; i++)
        zwp_linux_buffer_params_v1_add(params, s->fds[i], i, gbm_bo_get_offset(s->bo, i),
                                       gbm_bo_get_stride_for_plane(s->bo, i), mod >> 32,
                                       mod & UINT32_MAX);
    /* Asynchronous creation permits a clean SHM fallback if import fails. */
    zwp_linux_buffer_params_v1_add_listener(params, &params_listener, s);
    v->params_pending = true;
    v->params = params;
    zwp_linux_buffer_params_v1_create(params, s->width, s->height, s->format, 0);
    v->allocations++;
    return true;
}
static bool allocate_shm(struct slot *s) {
    if (!v->shm_width || !v->shm_height || v->shm_width > 16384 || v->shm_height > 16384 ||
        v->shm_stride < v->shm_width * 4 || v->shm_stride > 131072)
        return false;
    if (v->shm_format != WL_SHM_FORMAT_XRGB8888 && v->shm_format != WL_SHM_FORMAT_ARGB8888 &&
        v->shm_format != WL_SHM_FORMAT_XBGR8888 && v->shm_format != WL_SHM_FORMAT_ABGR8888)
        return false;
    size_t size = (size_t)v->shm_stride * v->shm_height;
    int fd = memfd_create("ncu-preview", MFD_CLOEXEC);
    if (fd < 0)
        return false;
    if (ftruncate(fd, size) < 0) {
        close(fd);
        return false;
    }
    void *pixels = mmap(NULL, size, PROT_READ | PROT_WRITE, MAP_SHARED, fd, 0);
    if (pixels == MAP_FAILED) {
        close(fd);
        return false;
    }
    struct wl_shm_pool *pool = wl_shm_create_pool(v->shm, fd, size);
    s->buffer = wl_shm_pool_create_buffer(pool, 0, v->shm_width, v->shm_height, v->shm_stride, v->shm_format);
    wl_shm_pool_destroy(pool);
    close(fd);
    s->pixels = pixels;
    s->size = size;
    s->width = v->shm_width;
    s->height = v->shm_height;
    s->stride = v->shm_stride;
    s->format = v->shm_format;
    v->allocations++;
    return true;
}
static void frame_buffer(void *d, struct zwlr_screencopy_frame_v1 *f, uint32_t fmt, uint32_t w,
                         uint32_t h, uint32_t stride) {
    v->shm_format = fmt;
    v->shm_width = w;
    v->shm_height = h;
    v->shm_stride = stride;
}
static void frame_dmabuf(void *d, struct zwlr_screencopy_frame_v1 *f, uint32_t fmt, uint32_t w,
                         uint32_t h) {
    v->gpu_format = fmt;
    v->gpu_width = w;
    v->gpu_height = h;
}
static void frame_flags_cb(void *d, struct zwlr_screencopy_frame_v1 *f, uint32_t flags) {
    v->frame_flags = flags;
}
static void frame_damage(void *d, struct zwlr_screencopy_frame_v1 *f, uint32_t x, uint32_t y,
                         uint32_t w, uint32_t h) {}
static void end_frame(void) {
    zwlr_screencopy_frame_v1_destroy(v->frame);
    v->frame = NULL;
    v->writing = NULL;
}
static void frame_failed(void *d, struct zwlr_screencopy_frame_v1 *f) {
    if (v->writing) {
        if (v->writing->bo && v->frame_generation == v->output_generation) {
            v->gpu_disabled = true;
            g_printerr("GPU capture failed; using shared memory\n");
        }
        g_atomic_int_set(&v->writing->busy, 0);
    }
    end_frame();
}
static void frame_ready(void *d, struct zwlr_screencopy_frame_v1 *f, uint32_t hi, uint32_t lo,
                        uint32_t ns) {
    struct slot *s = v->writing;
    GdkTexture *texture = NULL;
    /* The normal wlroots GLES capture path is upright. SHM supports a flipped
     * producer too; if a GPU producer is inverted, fall back explicitly. */
    if (s->bo && (v->frame_flags & 1)) {
        v->gpu_disabled = true;
    } else if (s->bo) {
        texture = gpu_texture(s, true);
        if (!texture)
            v->gpu_disabled = true;
    } else {
        GdkMemoryFormat fmt =
            (s->format == WL_SHM_FORMAT_XRGB8888 || s->format == WL_SHM_FORMAT_ARGB8888)
                ? GDK_MEMORY_B8G8R8A8_PREMULTIPLIED
                : GDK_MEMORY_R8G8B8A8_PREMULTIPLIED;
        /* XRGB's unused byte need not contain alpha=255. Use the opaque formats. */
        if (s->format == WL_SHM_FORMAT_XRGB8888)
            fmt = GDK_MEMORY_B8G8R8X8;
        if (s->format == WL_SHM_FORMAT_XBGR8888)
            fmt = GDK_MEMORY_R8G8B8X8;
        GBytes *bytes;
        if (v->frame_flags & 1) {
            unsigned char *copy = g_malloc(s->size);
            for (uint32_t y = 0; y < s->height; y++)
                memcpy(copy + y * s->stride, (char *)s->pixels + (s->height - y - 1) * s->stride,
                       s->stride);
            bytes = g_bytes_new_take(copy, s->size);
            g_atomic_int_set(&s->busy, 0);
        } else {
            g_atomic_int_inc(&s->owner->refs);
            bytes = g_bytes_new_with_free_func(s->pixels, s->size, texture_released, s);
        }
        texture = gdk_memory_texture_new(s->width, s->height, fmt, bytes, s->stride);
        g_bytes_unref(bytes);
    }
    if (texture) {
        gtk_picture_set_paintable(GTK_PICTURE(picture), GDK_PAINTABLE(texture));
        g_object_unref(texture);
        v->shown_width = s->width;
        v->shown_height = s->height;
        v->shown_gpu = s->bo != NULL;
        v->frames++;
        v->first_frame = false;
        status_label();
    } else
        g_atomic_int_set(&s->busy, 0);
    end_frame();
}
static void frame_buffer_done(void *d, struct zwlr_screencopy_frame_v1 *f) {
    bool want_gpu = v->gbm && v->dmabuf && v->gpu_format && !force_shm && !v->gpu_disabled;
    struct slot *s = v->writing;
    if (s->buffer &&
        ((s->bo != NULL) != want_gpu || s->width != (want_gpu ? v->gpu_width : v->shm_width) ||
         s->height != (want_gpu ? v->gpu_height : v->shm_height) ||
         s->format != (want_gpu ? v->gpu_format : v->shm_format) || (!s->bo && s->stride != v->shm_stride)))
        slot_clear(s);
    if (!s->buffer) {
        if (want_gpu && allocate_gpu(s)) {
            flush_remote();
            return;
        }
        if (want_gpu) {
            v->gpu_disabled = true;
            g_printerr("DMA-BUF unavailable; using shared memory\n");
        }
        if (!allocate_shm(s))
            g_error("Unsupported preview buffer");
    }
    copy_frame();
}
static void copy_frame(void) {
    g_atomic_int_set(&v->writing->busy, 1);
    if (v->first_frame)
        zwlr_screencopy_frame_v1_copy(v->frame, v->writing->buffer);
    else
        zwlr_screencopy_frame_v1_copy_with_damage(v->frame, v->writing->buffer);
    flush_remote();
}
static const struct zwlr_screencopy_frame_v1_listener frame_listener = {
    frame_buffer, frame_flags_cb, frame_ready,      frame_failed,
    frame_damage, frame_dmabuf,   frame_buffer_done};
static gboolean tick(GtkWidget *widget, GdkFrameClock *clock, gpointer data) {
    if (v->ready && v->remote && !v->stopped && !v->frame && !v->params_pending && v->output) {
        for (int i = 0; i < SLOTS; i++)
            if (!g_atomic_int_get(&v->slots[i].busy)) {
                v->writing = &v->slots[i];
                v->frame_generation = v->output_generation;
                v->shm_width = v->gpu_format = v->frame_flags = 0;
                v->frame = zwlr_screencopy_manager_v1_capture_output(v->capture, 1, v->output);
                zwlr_screencopy_frame_v1_add_listener(v->frame, &frame_listener, NULL);
                flush_remote();
                break;
            }
    }
    int64_t now = g_get_monotonic_time();
    if (now - v->report_time > 1000000) {
        write_stats();
        v->report_time = now;
    }
    return G_SOURCE_CONTINUE;
}
static void unlock_pointer(void) {
    if (v->host_lock) {
        zwp_locked_pointer_v1_destroy(v->host_lock);
        v->host_lock = NULL;
    }
    v->pointer_locked = false;
}
static void cancel_restore(void) {
    if (v->restore_sync) {
        wl_callback_destroy(v->restore_sync);
        v->restore_sync = NULL;
    }
    if (v->restore_timeout) {
        g_source_remove(v->restore_timeout);
        v->restore_timeout = 0;
    }
}
static void clear_local_input(void) {
    cancel_restore();
    unlock_pointer();
    if (v->host_relative) {
        zwp_relative_pointer_v1_destroy(v->host_relative);
        v->host_relative = NULL;
    }
    v->nested_locked = false;
    v->pointer_phase = POINTER_ABSOLUTE;
    memset(v->keys, 0, sizeof(v->keys));
    v->buttons = 0;
    v->have_position = false;
    if (v->key_state)
        xkb_state_unref(v->key_state);
    v->key_state = v->keymap ? xkb_state_new(v->keymap) : NULL;
}
static void release_control(void);
static void ensure_relative_pointer(void);
static void control_pointer_lock(void *d, struct ncu_control_v1 *c, uint32_t e,
                                 uint32_t locked, wl_fixed_t x, wl_fixed_t y);
static bool refresh_keymap(void) {
    GdkSeat *host_seat = gdk_display_get_default_seat(gtk_widget_get_display(window));
    GdkDevice *device = gdk_seat_get_keyboard(host_seat);
    struct xkb_keymap *next = device ? gdk_wayland_device_get_xkb_keymap(device) : NULL;
    if (!next)
        return false;
    if (next == v->keymap)
        return true;
    char *text = xkb_keymap_get_as_string(next, XKB_KEYMAP_FORMAT_TEXT_V1);
    if (v->keymap_text && !strcmp(text, v->keymap_text)) {
        free(text);
        return true;
    }
    if (v->keymap && v->armed)
        release_control();
    if (v->keymap)
        xkb_keymap_unref(v->keymap);
    v->keymap = xkb_keymap_ref(next);
    free(v->keymap_text);
    v->keymap_text = text;
    clear_local_input();
    return true;
}
static void send_keymap(void) {
    if (!refresh_keymap() || !v->armed)
        return;
    size_t size = strlen(v->keymap_text) + 1;
    int fd = memfd_create("ncu-preview-keymap", MFD_CLOEXEC);
    if (fd < 0 || write(fd, v->keymap_text, size) != (ssize_t)size)
        g_error("Keyboard map allocation failed");
    zwp_virtual_keyboard_v1_keymap(v->keyboard, WL_KEYBOARD_KEYMAP_FORMAT_XKB_V1, fd, size);
    close(fd);
}
static void control_state(void *d, struct ncu_control_v1 *c, uint32_t m, uint32_t e) {
    v->mode = m;
    v->epoch = e;
    v->armed = false;
    clear_local_input();
    if (v->takeover_pending && !v->mode) {
        ncu_control_v1_arm(v->control, v->epoch);
        v->takeover_pending = false;
    }
    if (label) {
        status_label();
        write_stats();
    }
    flush_remote();
}
static void control_armed(void *d, struct ncu_control_v1 *c, uint32_t e, uint32_t accepted) {
    v->armed = accepted && e == v->epoch && !v->mode;
    if (v->armed) {
        send_keymap();
        ensure_relative_pointer();
    }
    if (label) {
        status_label();
        write_stats();
    }
    flush_remote();
}
static void control_barrier(void *d, struct ncu_control_v1 *c, uint32_t cookie, uint32_t status) {}
static void control_role(void *d, struct ncu_control_v1 *c, uint32_t preview) {
    if (!preview)
        g_error("Expected the session preview endpoint");
}
static const struct ncu_control_v1_listener control_listener = {
    .state = control_state, .armed = control_armed,
    .barrier_done = control_barrier, .role = control_role,
    .pointer_lock = control_pointer_lock,
};
static void take_control(GtkButton *button, gpointer data) {
    if (!v->ready || !v->remote || v->stopped)
        return;
    gtk_widget_grab_focus(picture);
    v->takeover_pending = true;
    ncu_control_v1_set_mode(v->control, 0);
    flush_remote();
}
static void return_control(GtkButton *button, gpointer data) {
    if (!v->ready || !v->remote || v->stopped)
        return;
    v->takeover_pending = false;
    ncu_control_v1_set_mode(v->control, 1);
    flush_remote();
}
static void release_control(void) {
    v->takeover_pending = false;
    if (v->armed && v->control)
        ncu_control_v1_disarm(v->control);
    v->armed = false;
    clear_local_input();
    status_label();
    write_stats();
    flush_remote();
}
static void focus_changed(GObject *object, GParamSpec *pspec, gpointer data) {
    if (!gtk_window_is_active(GTK_WINDOW(window))) {
        v->toggle_down = false;
        release_control();
    }
}
static void picture_focus_leave(GtkEventControllerFocus *controller, gpointer data) {
    release_control();
}
static bool map_point(double x, double y, double *px, double *py) {
    if (!v->shown_width || !v->shown_height)
        return false;
    double w = gtk_widget_get_width(picture), h = gtk_widget_get_height(picture);
    double scale = fmin(w / v->shown_width, h / v->shown_height);
    if (scale <= 0)
        return false;
    *px = (x - (w - v->shown_width * scale) / 2) / scale;
    *py = (y - (h - v->shown_height * scale) / 2) / scale;
    return *px >= 0 && *py >= 0 && *px < v->shown_width && *py < v->shown_height;
}
static void pointer_leave(GtkEventControllerMotion *controller, gpointer data) {
    if (v->nested_locked || v->buttons)
        return;
    cancel_restore();
    v->pointer_phase = POINTER_ABSOLUTE;
    v->have_position = false;
}
static void pointer_position(double x, double y, uint32_t time) {
    double px, py;
    bool inside = map_point(x, y, &px, &py);
    if (!v->armed)
        return;
    if (!inside && !v->buttons && !v->nested_locked) {
        pointer_leave(NULL, NULL);
        return;
    }
    /* Once restored, keep using real movement deltas until the pointer leaves
     * the picture. Host compositors may ignore position hints, and GTK may
     * retain a pre-warp absolute position until the next motion event. */
    if (v->pointer_phase != POINTER_ABSOLUTE && v->host_relative) {
        v->last_x = px;
        v->last_y = py;
        v->have_position = true;
        return;
    }
    if ((v->buttons || v->pointer_phase != POINTER_ABSOLUTE) && v->have_position) {
        zwlr_virtual_pointer_v1_motion(v->pointer, time,
                                       wl_fixed_from_double((px - v->last_x) / v->output_scale),
                                       wl_fixed_from_double((py - v->last_y) / v->output_scale));
    } else if (inside) {
        zwlr_virtual_pointer_v1_motion_absolute(v->pointer, time, px, py, v->shown_width, v->shown_height);
    }
    v->last_x = px;
    v->last_y = py;
    v->have_position = true;
    zwlr_virtual_pointer_v1_frame(v->pointer);
}
static void relative_motion(void *d, struct zwp_relative_pointer_v1 *p, uint32_t hi, uint32_t lo,
                            wl_fixed_t dx, wl_fixed_t dy, wl_fixed_t dx_unaccel,
                            wl_fixed_t dy_unaccel) {
    if (!v->armed || !v->have_position || !v->shown_width || !v->shown_height || v->pointer_phase == POINTER_ABSOLUTE)
        return;
    double scale = fmin((double)gtk_widget_get_width(picture) / v->shown_width,
                        (double)gtk_widget_get_height(picture) / v->shown_height) *
                   v->output_scale;
    if (scale <= 0)
        return;
    uint32_t time = (((uint64_t)hi << 32) | lo) / 1000;
    zwlr_virtual_pointer_v1_motion(v->pointer, time,
                                   wl_fixed_from_double(wl_fixed_to_double(dx) / scale),
                                   wl_fixed_from_double(wl_fixed_to_double(dy) / scale));
    zwlr_virtual_pointer_v1_frame(v->pointer);
    flush_remote();
}
static const struct zwp_relative_pointer_v1_listener relative_listener = {relative_motion};
static struct wl_pointer *host_pointer(void) {
    GdkDevice *device =
        gdk_seat_get_pointer(gdk_display_get_default_seat(gtk_widget_get_display(window)));
    return device ? gdk_wayland_device_get_wl_pointer(device) : NULL;
}
static void ensure_relative_pointer(void) {
    struct wl_pointer *p = host_pointer();
    if (!v->host_relative && host_relative_manager && p) {
        v->host_relative = zwp_relative_pointer_manager_v1_get_relative_pointer(host_relative_manager, p);
        zwp_relative_pointer_v1_add_listener(v->host_relative, &relative_listener, NULL);
    }
}
static void host_locked(void *d, struct zwp_locked_pointer_v1 *p) {
    v->pointer_locked = true;
    v->pointer_phase = POINTER_LOCKED;
    write_stats();
}
static void host_unlocked(void *d, struct zwp_locked_pointer_v1 *p) {
    /* An unsolicited host unlock revokes manual input rather than leaving a
     * defunct oneshot lock or continuing an application drag without focus. */
    release_control();
}
static const struct zwp_locked_pointer_v1_listener lock_listener = {host_locked, host_unlocked};
static void lock_pointer(void) {
    cancel_restore();
    v->pointer_phase = POINTER_PENDING;
    if (v->host_lock || !host_constraints || !host_relative_manager)
        return;
    GdkSurface *surface = gtk_native_get_surface(gtk_widget_get_native(window));
    struct wl_pointer *p = host_pointer();
    if (!surface || !p)
        return;
    ensure_relative_pointer();
    v->host_lock = zwp_pointer_constraints_v1_lock_pointer(
        host_constraints, gdk_wayland_surface_get_wl_surface(surface), p, NULL,
        ZWP_POINTER_CONSTRAINTS_V1_LIFETIME_ONESHOT);
    zwp_locked_pointer_v1_add_listener(v->host_lock, &lock_listener, NULL);
}
static void restore_done(void *d, struct wl_callback *cb, uint32_t serial) {
    cancel_restore();
    v->pointer_phase = POINTER_RELATIVE;
    write_stats();
}
static const struct wl_callback_listener restore_listener = {restore_done};
static gboolean restore_expired(gpointer d) {
    v->restore_timeout = 0;
    release_control();
    return G_SOURCE_REMOVE;
}
static void restore_pointer(double px, double py) {
    cancel_restore();
    v->pointer_phase = POINTER_RESTORING;
    GdkSurface *surface = gtk_native_get_surface(gtk_widget_get_native(window));
    if (v->host_lock && v->pointer_locked && surface && v->shown_width && v->shown_height) {
        double w = gtk_widget_get_width(picture), h = gtk_widget_get_height(picture);
        double scale = fmin(w / v->shown_width, h / v->shown_height);
        graphene_point_t local = GRAPHENE_POINT_INIT(
            (w - v->shown_width * scale) / 2 + px * scale,
            (h - v->shown_height * scale) / 2 + py * scale), position;
        if (gtk_widget_compute_point(picture, window, &local, &position)) {
            zwp_locked_pointer_v1_set_cursor_position_hint(v->host_lock,
                wl_fixed_from_double(position.x), wl_fixed_from_double(position.y));
            /* The hint is double-buffered and must be committed before destroy. */
            wl_surface_commit(gdk_wayland_surface_get_wl_surface(surface));
        }
    }
    unlock_pointer();
    struct wl_display *host = gdk_wayland_display_get_wl_display(gtk_widget_get_display(window));
    v->restore_sync = wl_display_sync(host);
    wl_callback_add_listener(v->restore_sync, &restore_listener, NULL);
    v->restore_timeout = g_timeout_add(1000, restore_expired, NULL);
    wl_display_flush(host);
}
static void control_pointer_lock(void *d, struct ncu_control_v1 *c, uint32_t e,
                                 uint32_t locked, wl_fixed_t x, wl_fixed_t y) {
    if (!v->armed || e != v->epoch)
        return;
    v->lock_x = wl_fixed_to_double(x);
    v->lock_y = wl_fixed_to_double(y);
    v->lock_changes++;
    bool was_locked = v->nested_locked;
    v->nested_locked = locked != 0;
    if (v->nested_locked && !was_locked)
        lock_pointer();
    else if (!v->nested_locked && was_locked)
        restore_pointer(v->lock_x, v->lock_y);
    write_stats();
}
static uint32_t button_code(unsigned b) {
    switch (b) {
    case 1:
        return BTN_LEFT;
    case 2:
        return BTN_MIDDLE;
    case 3:
        return BTN_RIGHT;
    case 8:
        return BTN_SIDE;
    case 9:
        return BTN_EXTRA;
    default:
        return 0;
    }
}
static void send_modifiers(uint32_t group) {
    if (!v->key_state)
        return;
    zwp_virtual_keyboard_v1_modifiers(
        v->keyboard, xkb_state_serialize_mods(v->key_state, XKB_STATE_MODS_DEPRESSED),
        xkb_state_serialize_mods(v->key_state, XKB_STATE_MODS_LATCHED),
        xkb_state_serialize_mods(v->key_state, XKB_STATE_MODS_LOCKED), group);
}
static gboolean toggle_key(GtkEventControllerKey *controller, guint keyval, guint keycode,
                           GdkModifierType state, gpointer data) {
    if (keyval != GDK_KEY_F12)
        return FALSE;
    if (v->toggle_down)
        return TRUE;
    v->toggle_down = true;
    if (v->mode)
        take_control(NULL, NULL);
    else
        return_control(NULL, NULL);
    return TRUE;
}
static void toggle_release(GtkEventControllerKey *controller, guint keyval, guint keycode,
                           GdkModifierType state, gpointer data) {
    if (keyval == GDK_KEY_F12)
        v->toggle_down = false;
}
static gboolean input_event(GtkEventControllerLegacy *controller, GdkEvent *event, gpointer data) {
    GdkEventType type = gdk_event_get_event_type(event);
    uint32_t time = gdk_event_get_time(event);
    if ((type == GDK_KEY_PRESS || type == GDK_KEY_RELEASE) &&
        gdk_key_event_get_keyval(event) == GDK_KEY_F12)
        return TRUE;
    if (!v->armed)
        return FALSE;
    if (type == GDK_LEAVE_NOTIFY && !v->nested_locked && !v->buttons) {
        pointer_leave(NULL, NULL);
        return FALSE;
    }
    if (type == GDK_KEY_PRESS || type == GDK_KEY_RELEASE) {
        if (!refresh_keymap() || !v->armed)
            return TRUE;
        unsigned code = gdk_key_event_get_keycode(event);
        if (code < 8 || code - 8 > KEY_MAX || !v->key_state)
            return TRUE;
        bool down = type == GDK_KEY_PRESS;
        /* Wayland applications perform their own repeat. Don't inject GTK's repeat. */
        if (v->keys[code - 8] == down)
            return TRUE;
        v->keys[code - 8] = down;
        xkb_state_update_key(v->key_state, code, down ? XKB_KEY_DOWN : XKB_KEY_UP);
        zwp_virtual_keyboard_v1_key(v->keyboard, time, code - 8, down);
        send_modifiers(gdk_key_event_get_layout(event));
        flush_remote();
        return TRUE;
    }
    if (type == GDK_SCROLL) {
        /* Buttons and scrolling act at the nested cursor. Cached GTK positions
         * can predate an application warp and must never reposition it. */
        if (!v->have_position)
            return TRUE;
        /* Some clients coalesce motion and scroll in one pointer frame. */
        zwlr_virtual_pointer_v1_frame(v->pointer);
        double dx = 0, dy = 0;
        GdkScrollDirection dir = gdk_scroll_event_get_direction(event);
        bool wheel = gdk_scroll_event_get_unit(event) == GDK_SCROLL_UNIT_WHEEL;
        if (dir == GDK_SCROLL_SMOOTH)
            gdk_scroll_event_get_deltas(event, &dx, &dy);
        else {
            dx = dir == GDK_SCROLL_LEFT ? -1 : dir == GDK_SCROLL_RIGHT ? 1 : 0;
            dy = dir == GDK_SCROLL_UP ? -1 : dir == GDK_SCROLL_DOWN ? 1 : 0;
        }
        zwlr_virtual_pointer_v1_axis_source(v->pointer, wheel ? WL_POINTER_AXIS_SOURCE_WHEEL
                                                           : WL_POINTER_AXIS_SOURCE_CONTINUOUS);
        double delta[] = {dy, dx};
        for (unsigned axis = 0; axis < 2; axis++) {
            if (gdk_scroll_event_is_stop(event))
                zwlr_virtual_pointer_v1_axis_stop(v->pointer, time, axis);
            else if (delta[axis] && wheel)
                zwlr_virtual_pointer_v1_axis_discrete(v->pointer, time, axis,
                                                      wl_fixed_from_double(delta[axis] * 15),
                                                      lround(delta[axis]));
            else if (delta[axis])
                zwlr_virtual_pointer_v1_axis(v->pointer, time, axis,
                                             wl_fixed_from_double(delta[axis]));
        }
        zwlr_virtual_pointer_v1_frame(v->pointer);
        flush_remote();
        return TRUE;
    }
    double x, y;
    if (!gdk_event_get_position(event, &x, &y))
        return FALSE;
    /* GDK event positions are relative to the native window surface. */
    graphene_point_t p = GRAPHENE_POINT_INIT(x, y), local;
    if (!gtk_widget_compute_point(window, picture, &p, &local))
        return FALSE;
    if (type == GDK_MOTION_NOTIFY)
        pointer_position(local.x, local.y, time);
    else if (type == GDK_BUTTON_PRESS || type == GDK_BUTTON_RELEASE) {
        unsigned b = gdk_button_event_get_button(event);
        uint32_t code = button_code(b);
        if (!code)
            return FALSE;
        double px, py;
        if (type == GDK_BUTTON_PRESS && !map_point(local.x, local.y, &px, &py))
            return FALSE;
        gtk_widget_grab_focus(picture);
        if (!v->have_position)
            pointer_position(local.x, local.y, time);
        bool down = type == GDK_BUTTON_PRESS;
        if (!down && !(v->buttons & (1u << b)))
            return TRUE;
        zwlr_virtual_pointer_v1_button(v->pointer, time, code, down);
        if (down)
            v->buttons |= 1u << b;
        else
            v->buttons &= ~(1u << b);
        zwlr_virtual_pointer_v1_frame(v->pointer);
    } else
        return FALSE;
    flush_remote();
    return TRUE;
}
static void output_geometry(void *d, struct wl_output *o, int32_t x, int32_t y, int32_t w,
                            int32_t h, int32_t sub, const char *make, const char *model,
                            int32_t transform) {
    if (transform != WL_OUTPUT_TRANSFORM_NORMAL)
        g_error("Preview requires a normal output transform");
}
static void output_mode(void *d, struct wl_output *o, uint32_t flags, int32_t w, int32_t h,
                        int32_t rate) {
    if ((flags & WL_OUTPUT_MODE_CURRENT) &&
        (v->output_width != (uint32_t)w || v->output_height != (uint32_t)h)) {
        v->output_width = w;
        v->output_height = h;
        v->output_generation++;
    }
}
static void output_done(void *d, struct wl_output *o) {}
static void output_scale_cb(void *d, struct wl_output *o, int32_t scale) {
    v->output_scale = scale;
}
static void output_name(void *d, struct wl_output *o, const char *name) {}
static const struct wl_output_listener output_listener = {
    output_geometry, output_mode, output_done, output_scale_cb, output_name, output_name};
static void dma_format(void *d, struct zwp_linux_dmabuf_v1 *m, uint32_t format) {}
static void dma_modifier(void *d, struct zwp_linux_dmabuf_v1 *m, uint32_t format, uint32_t hi,
                         uint32_t lo) {
    struct modifier entry = {format, ((uint64_t)hi << 32) | lo};
    g_array_append_val(v->modifiers, entry);
}
static const struct zwp_linux_dmabuf_v1_listener dma_listener = {dma_format, dma_modifier};
static void registry_global(void *d, struct wl_registry *r, uint32_t id, const char *name,
                            uint32_t version) {
#define BIND(iface, target, v)                                                                     \
    if (!strcmp(name, #iface))                                                                     \
    target = wl_registry_bind(r, id, &iface##_interface, MIN(version, v))
    BIND(wl_shm, v->shm, 1);
    BIND(wl_seat, v->seat, 1);
    BIND(zwlr_screencopy_manager_v1, v->capture, 3);
    BIND(zwlr_virtual_pointer_manager_v1, v->pointer_manager, 2);
    BIND(zwp_virtual_keyboard_manager_v1, v->keyboard_manager, 1);
    if (!strcmp(name, "wl_output")) {
        if (v->output)
            g_error("Exactly one session output is supported");
        v->output_id = id;
        v->output = wl_registry_bind(r, id, &wl_output_interface, MIN(version, 4));
        wl_output_add_listener(v->output, &output_listener, NULL);
    }
    if (!strcmp(name, "zwp_linux_dmabuf_v1") && version >= 3) {
        v->dmabuf = wl_registry_bind(r, id, &zwp_linux_dmabuf_v1_interface, 3);
        zwp_linux_dmabuf_v1_add_listener(v->dmabuf, &dma_listener, NULL);
    }
    if (!strcmp(name, "ncu_control_v1")) {
        if (version < 4)
            g_error("Rebuild labwc and start a new session for interactive preview");
        v->control = wl_registry_bind(r, id, &ncu_control_v1_interface, 4);
        ncu_control_v1_add_listener(v->control, &control_listener, NULL);
    }
#undef BIND
}
static void registry_remove(void *d, struct wl_registry *r, uint32_t id) {
    if (id == v->output_id) {
        viewer_failed("Session viewer disconnected");
    }
}
static const struct wl_registry_listener registry_listener = {registry_global, registry_remove};
/* Bind only pointer-lock/relative-motion protocols on GTK's host connection.
 * Keyboard maps come directly from GTK's Wayland keyboard device. */
static void host_global(void *d, struct wl_registry *r, uint32_t id, const char *name, uint32_t v) {
    if (!strcmp(name, "zwp_relative_pointer_manager_v1"))
        host_relative_manager =
            wl_registry_bind(r, id, &zwp_relative_pointer_manager_v1_interface, 1);
    if (!strcmp(name, "zwp_pointer_constraints_v1"))
        host_constraints = wl_registry_bind(r, id, &zwp_pointer_constraints_v1_interface, 1);
}
static void host_remove(void *d, struct wl_registry *r, uint32_t id) {}
static const struct wl_registry_listener host_registry_listener = {host_global, host_remove};
static gboolean dispatch_wayland(gint fd, GIOCondition condition, gpointer data) {
    struct wl_display *display = data;
    if ((condition & (G_IO_ERR | G_IO_HUP)) || wl_display_dispatch(display) < 0) {
        g_printerr("Preview Wayland connection closed\n");
        v->source = 0;
        viewer_failed("Session viewer disconnected");
        return G_SOURCE_REMOVE;
    }
    wl_display_flush(display);
    return G_SOURCE_CONTINUE;
}
static gboolean close_window(GtkWindow *w, gpointer data) {
    release_control();
    v->stopped = true;
    g_main_loop_quit(loop);
    return TRUE;
}
static void viewer_disconnect(void) {
    v->stopped = true;
    release_control();
    gtk_picture_set_paintable(GTK_PICTURE(picture), NULL);
    if (v->source)
        g_source_remove(v->source);
    if (v->setup_timeout)
        g_source_remove(v->setup_timeout);
    if (v->failure_source)
        g_source_remove(v->failure_source);
    if (v->setup_sync)
        wl_callback_destroy(v->setup_sync);
    if (v->connect_fd >= 0)
        close(v->connect_fd);
    if (v->frame)
        zwlr_screencopy_frame_v1_destroy(v->frame);
    if (v->params)
        zwp_linux_buffer_params_v1_destroy(v->params);
    for (int i = 0; i < SLOTS; i++) {
        if (v->slots[i].buffer) {
            wl_buffer_destroy(v->slots[i].buffer);
            v->slots[i].buffer = NULL;
        }
    }
#define DROP(member) if (v->member) wl_proxy_destroy((struct wl_proxy *)v->member)
    DROP(pointer); DROP(keyboard); DROP(control); DROP(capture); DROP(dmabuf);
    DROP(pointer_manager); DROP(keyboard_manager); DROP(output); DROP(shm); DROP(seat); DROP(registry);
#undef DROP
    if (v->remote)
        wl_display_disconnect(v->remote);
    viewer_unref(v);
    v = viewer_new();
    gtk_widget_set_sensitive(take, FALSE);
    gtk_widget_set_sensitive(resume, FALSE);
}
static gboolean disconnect_failed(gpointer data) {
    v->failure_source = 0;
    char *message = g_strdup(v->failure_message);
    viewer_disconnect();
    gtk_label_set_text(GTK_LABEL(label), message);
    g_free(message);
    return G_SOURCE_REMOVE;
}
static void viewer_failed(const char *message) {
    if (v->stopped)
        return;
    v->stopped = true;
    v->failure_message = g_strdup(message);
    if (manager_mode) {
        gtk_label_set_text(GTK_LABEL(label), message);
        v->failure_source = g_idle_add(disconnect_failed, v);
    } else {
        if (!v->ready)
            viewer_exit_status = 1;
        g_printerr("%s\n", message);
        g_main_loop_quit(loop);
    }
}
static void setup_done(void *data, struct wl_callback *callback, uint32_t serial);
static const struct wl_callback_listener setup_listener = {setup_done};
static void setup_barrier(void) {
    v->setup_sync = wl_display_sync(v->remote);
    wl_callback_add_listener(v->setup_sync, &setup_listener, v);
    flush_remote();
}
static void setup_done(void *data, struct wl_callback *callback, uint32_t serial) {
    wl_callback_destroy(callback);
    v->setup_sync = NULL;
    if (v->stopped)
        return;
    if (++v->setup_phase == 1) {
        /* Registry globals have arrived. Bind replies (output, control and
         * buffer formats) must arrive before enabling capture or manual input. */
        setup_barrier();
        return;
    }
    if (!v->shm || !v->seat || !v->output || !v->capture || !v->pointer_manager ||
        !v->keyboard_manager || !v->control) {
        viewer_failed("Missing session preview protocols. Rebuild and start a fresh session.");
        return;
    }
    v->pointer = zwlr_virtual_pointer_manager_v1_create_virtual_pointer(v->pointer_manager, v->seat);
    v->keyboard = zwp_virtual_keyboard_manager_v1_create_virtual_keyboard(v->keyboard_manager, v->seat);
    v->ready = true;
    g_source_remove(v->setup_timeout);
    v->setup_timeout = 0;
    gtk_widget_set_sensitive(take, TRUE);
    gtk_widget_set_sensitive(resume, TRUE);
    status_label();
    flush_remote();
}
static gboolean setup_expired(gpointer data) {
    v->setup_timeout = 0;
    viewer_failed("Viewer connection timed out. Select Reconnect viewer to retry.");
    return G_SOURCE_REMOVE;
}
static bool setup_display(void) {
    int fd = v->connect_fd;
    v->connect_fd = -1; /* wl_display_connect_to_fd consumes the descriptor. */
    v->remote = wl_display_connect_to_fd(fd);
    if (!v->remote) {
        viewer_failed("Cannot connect to session preview socket.");
        return false;
    }
    v->source = g_unix_fd_add(wl_display_get_fd(v->remote), G_IO_IN | G_IO_ERR | G_IO_HUP,
                             dispatch_wayland, v->remote);
    v->registry = wl_display_get_registry(v->remote);
    wl_registry_add_listener(v->registry, &registry_listener, NULL);
    setup_barrier();
    return !v->stopped;
}
static gboolean connect_ready(gint fd, GIOCondition condition, gpointer data) {
    int error = 0;
    socklen_t length = sizeof(error);
    v->source = 0;
    if ((condition & (G_IO_ERR | G_IO_HUP)) ||
        getsockopt(fd, SOL_SOCKET, SO_ERROR, &error, &length) < 0 || error) {
        viewer_failed("Cannot connect to session preview socket.");
    } else
        setup_display();
    return G_SOURCE_REMOVE;
}
static bool viewer_connect(const char *endpoint, const char *id, const char *node) {
    viewer_disconnect();
    v->session_id = g_strdup(id);
    gtk_label_set_text(GTK_LABEL(label), "Connecting…");
    v->drm_fd = open(node, O_RDWR | O_CLOEXEC);
    if (v->drm_fd >= 0)
        v->gbm = gbm_create_device(v->drm_fd);
    struct sockaddr_un address = {.sun_family = AF_UNIX};
    if (strlen(endpoint) >= sizeof(address.sun_path)) {
        viewer_failed("Invalid session preview socket path.");
        return false;
    }
    strcpy(address.sun_path, endpoint);
    v->connect_fd = socket(AF_UNIX, SOCK_STREAM | SOCK_CLOEXEC | SOCK_NONBLOCK, 0);
    if (v->connect_fd < 0) {
        viewer_failed("Cannot create session preview socket.");
        return false;
    }
    v->setup_timeout = g_timeout_add(3000, setup_expired, v);
    if (connect(v->connect_fd, (struct sockaddr *)&address, sizeof(address)) == 0)
        return setup_display();
    if (errno == EINPROGRESS) {
        v->source = g_unix_fd_add(v->connect_fd, G_IO_OUT | G_IO_ERR | G_IO_HUP, connect_ready, v);
        return true;
    }
    viewer_failed("Viewer unavailable. Close any standalone preview, then select Reconnect viewer.");
    return false;
}
#ifndef NCU_VIEWER_CORE
#include "manager.inc.c"
int main(int argc, char **argv) {
    manager_mode = argc == 3 && !strcmp(argv[1], "--manager");
    if (!manager_mode && argc < 4) {
        fprintf(stderr, "Usage: ncu-preview PREVIEW_SOCKET SESSION_ID RENDER_NODE [--minimized] [--fullscreen] [--shm]\n");
        return 2;
    }
    bool minimized = false, fullscreen = false;
    for (int i = 4; i < argc; i++) {
        if (!strcmp(argv[i], "--shm"))
            force_shm = true;
        else if (!strcmp(argv[i], "--minimized"))
            minimized = true;
        else if (!strcmp(argv[i], "--fullscreen"))
            fullscreen = true;
        else
            return 2;
    }
    v = viewer_new();
    stats_path = getenv("NCU_PREVIEW_STATS");
    g_set_prgname("ncu-preview");
    gtk_init();
    if (!GDK_IS_WAYLAND_DISPLAY(gdk_display_get_default()))
        g_error("Preview requires a Wayland host");
    loop = g_main_loop_new(NULL, FALSE);
    window = gtk_window_new();
    char *title = manager_mode ? g_strdup("NCU Session Manager")
                               : g_strdup_printf("Nested Computer Use — %s", argv[2]);
    gtk_window_set_title(GTK_WINDOW(window), title);
    g_free(title);
    gtk_window_set_default_size(GTK_WINDOW(window), 1100, 740);
    GtkWidget *box = gtk_box_new(GTK_ORIENTATION_VERTICAL, 0);
    gtk_window_set_child(GTK_WINDOW(window), box);
    GtkWidget *bar = gtk_box_new(GTK_ORIENTATION_HORIZONTAL, 10);
    gtk_widget_set_margin_start(bar, 8);
    gtk_widget_set_margin_end(bar, 8);
    gtk_widget_set_margin_top(bar, 4);
    gtk_widget_set_margin_bottom(bar, 4);
    if (!manager_mode)
        gtk_box_append(GTK_BOX(box), bar);
    label = gtk_label_new("Connecting…");
    gtk_widget_set_hexpand(label, TRUE);
    gtk_box_append(GTK_BOX(bar), label);
    take = gtk_button_new_with_label("Take control");
    resume = gtk_button_new_with_label("Return to agent");
    gtk_box_append(GTK_BOX(bar), take);
    gtk_box_append(GTK_BOX(bar), resume);
    g_signal_connect(take, "clicked", G_CALLBACK(take_control), NULL);
    g_signal_connect(resume, "clicked", G_CALLBACK(return_control), NULL);
    picture = gtk_picture_new();
    gtk_picture_set_content_fit(GTK_PICTURE(picture), GTK_CONTENT_FIT_CONTAIN);
    gtk_picture_set_can_shrink(GTK_PICTURE(picture), TRUE);
    gtk_widget_set_hexpand(picture, TRUE);
    gtk_widget_set_vexpand(picture, TRUE);
    gtk_widget_set_focusable(picture, TRUE);
    if (manager_mode)
        manager_build(box, bar, argv[2]);
    else
        gtk_box_append(GTK_BOX(box), picture);
    GtkEventController *input = gtk_event_controller_legacy_new();
    gtk_event_controller_set_propagation_phase(input, GTK_PHASE_CAPTURE);
    g_signal_connect(input, "event", G_CALLBACK(input_event), NULL);
    gtk_widget_add_controller(picture, input);
    GtkEventController *motion = gtk_event_controller_motion_new();
    g_signal_connect(motion, "leave", G_CALLBACK(pointer_leave), NULL);
    gtk_widget_add_controller(picture, motion);
    GtkEventController *focus = gtk_event_controller_focus_new();
    g_signal_connect(focus, "leave", G_CALLBACK(picture_focus_leave), NULL);
    gtk_widget_add_controller(picture, focus);
    g_signal_connect(window, "notify::is-active", G_CALLBACK(focus_changed), NULL);
    g_signal_connect(window, "close-request", G_CALLBACK(close_window), NULL);
    GtkEventController *toggle = gtk_event_controller_key_new();
    gtk_event_controller_set_propagation_phase(toggle, GTK_PHASE_CAPTURE);
    g_signal_connect(toggle, "key-pressed", G_CALLBACK(toggle_key), NULL);
    g_signal_connect(toggle, "key-released", G_CALLBACK(toggle_release), NULL);
    gtk_widget_add_controller(window, toggle);
    if (!manager_mode && !viewer_connect(argv[1], argv[2], argv[3])) {
        g_printerr("Preview connection rejected (another viewer may be open)\n");
        return 1;
    }
    struct wl_display *host_display =
        gdk_wayland_display_get_wl_display(gtk_widget_get_display(window));
    struct wl_registry *hr = wl_display_get_registry(host_display);
    wl_registry_add_listener(hr, &host_registry_listener, NULL);
    if (wl_display_roundtrip(host_display) < 0)
        g_error("Host Wayland connection closed");
    gtk_widget_add_tick_callback(picture, tick, NULL, NULL);
    if (fullscreen)
        gtk_window_fullscreen(GTK_WINDOW(window));
    gtk_window_present(GTK_WINDOW(window));
    if (minimized)
        gtk_window_minimize(GTK_WINDOW(window));
    g_main_loop_run(loop);
    write_stats();
    /* Disconnect revokes the lease even on SIGKILL. GPU buffers remain alive
     * until GTK exits; never destroy an allocation still used by its renderer. */
    viewer_disconnect();
    viewer_unref(v);
    return viewer_exit_status;
}

#endif /* NCU_VIEWER_CORE */
