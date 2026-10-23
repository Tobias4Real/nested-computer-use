/* Real Wayland application event receiver; only used in disposable sessions. */
#define _GNU_SOURCE
#include <wayland-client.h>
#include "xdg-shell.h"
#include "pointer-constraints-unstable-v1.h"
#include "relative-pointer-unstable-v1.h"
#include <assert.h>
#include <sys/mman.h>
#include <unistd.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>

static struct wl_display *display;
static struct wl_compositor *compositor;
static struct wl_shm *shm;
static struct wl_seat *seat;
static struct wl_pointer *pointer;
static struct wl_surface *surface;
static struct xdg_wm_base *wm;
static struct zwp_pointer_constraints_v1 *constraints;
static struct zwp_relative_pointer_manager_v1 *relative;
static struct zwp_locked_pointer_v1 *lock;
static struct zwp_confined_pointer_v1 *confine;
static FILE *events;
static double now(void) {
    struct timespec ts; clock_gettime(CLOCK_MONOTONIC, &ts);
    return ts.tv_sec + ts.tv_nsec / 1e9;
}
static void constraint_on(void *d, struct zwp_locked_pointer_v1 *p) { fprintf(events,"{\"type\":\"locked\"}\n"); }
static void constraint_off(void *d, struct zwp_locked_pointer_v1 *p) { fprintf(events,"{\"type\":\"unlocked\"}\n"); }
static const struct zwp_locked_pointer_v1_listener lock_listener = {constraint_on,constraint_off};
static void confined(void *d, struct zwp_confined_pointer_v1 *p) { fprintf(events,"{\"type\":\"confined\"}\n"); }
static void unconfined(void *d, struct zwp_confined_pointer_v1 *p) { fprintf(events,"{\"type\":\"unconfined\"}\n"); }
static const struct zwp_confined_pointer_v1_listener confine_listener = {confined,unconfined};
static void keymap(void *d, struct wl_keyboard *k, uint32_t format, int fd, uint32_t size) { close(fd); }
static void key_enter(void *d, struct wl_keyboard *k, uint32_t serial, struct wl_surface *s, struct wl_array *keys) {}
static void key_leave(void *d, struct wl_keyboard *k, uint32_t serial, struct wl_surface *s) {}
static void key(void *d, struct wl_keyboard *k, uint32_t serial, uint32_t time, uint32_t code, uint32_t state) {
    fprintf(events,"{\"type\":\"key\",\"code\":%u,\"state\":%u,\"time\":%.9f}\n",code,state,now());
    if (!state) return;
    if (code == 38 && !lock && !confine) { /* L */
        lock=zwp_pointer_constraints_v1_lock_pointer(constraints,surface,pointer,NULL,1);
        zwp_locked_pointer_v1_add_listener(lock,&lock_listener,NULL);
        zwp_locked_pointer_v1_set_cursor_position_hint(lock,wl_fixed_from_int(180),wl_fixed_from_int(160));
        wl_surface_commit(surface);
    } else if (code == 22) { /* U */
        if (lock) { zwp_locked_pointer_v1_destroy(lock); lock=NULL; }
        if (confine) { zwp_confined_pointer_v1_destroy(confine); confine=NULL; }
        fprintf(events,"{\"type\":\"destroyed\"}\n");
    } else if (code == 46 && !lock && !confine) { /* C */
        confine=zwp_pointer_constraints_v1_confine_pointer(constraints,surface,pointer,NULL,1);
        zwp_confined_pointer_v1_add_listener(confine,&confine_listener,NULL);
    }
}
static void modifiers(void *d, struct wl_keyboard *k, uint32_t serial, uint32_t depressed, uint32_t latched, uint32_t locked, uint32_t group) {
    fprintf(events,"{\"type\":\"mods\",\"mask\":%u,\"time\":%.9f}\n",depressed,now());
}
static void repeat(void *d, struct wl_keyboard *k, int32_t rate, int32_t delay) {}
static const struct wl_keyboard_listener keys = {keymap,key_enter,key_leave,key,modifiers,repeat};
static void enter(void *d, struct wl_pointer *p, uint32_t serial, struct wl_surface *s, wl_fixed_t x, wl_fixed_t y) {
    fprintf(events,"{\"type\":\"enter\",\"x\":%.4f,\"y\":%.4f}\n",wl_fixed_to_double(x),wl_fixed_to_double(y));
}
static void leave(void *d, struct wl_pointer *p, uint32_t serial, struct wl_surface *s) {}
static void motion(void *d, struct wl_pointer *p, uint32_t time, wl_fixed_t x, wl_fixed_t y) {
    fprintf(events,"{\"type\":\"motion\",\"x\":%.4f,\"y\":%.4f}\n",wl_fixed_to_double(x),wl_fixed_to_double(y));
}
static void button(void *d, struct wl_pointer *p, uint32_t serial, uint32_t time, uint32_t b, uint32_t state) {
    fprintf(events,"{\"type\":\"button\",\"button\":%u,\"state\":%u}\n",b,state);
}
static void axis(void *d, struct wl_pointer *p, uint32_t time, uint32_t axis, wl_fixed_t value) { fprintf(events,"{\"type\":\"axis\"}\n"); }
static const struct wl_pointer_listener pointers = {.enter=enter,.leave=leave,.motion=motion,.button=button,.axis=axis};
static void relative_motion(void *d, struct zwp_relative_pointer_v1 *p, uint32_t hi, uint32_t lo, wl_fixed_t x, wl_fixed_t y, wl_fixed_t ux, wl_fixed_t uy) {
    fprintf(events,"{\"type\":\"relative\",\"dx\":%.4f,\"dy\":%.4f}\n",wl_fixed_to_double(x),wl_fixed_to_double(y));
}
static const struct zwp_relative_pointer_v1_listener relative_listener = {relative_motion};
static void ping(void *d, struct xdg_wm_base *w, uint32_t serial) { xdg_wm_base_pong(w,serial); }
static const struct xdg_wm_base_listener wm_listener = {ping};
static void configure(void *d, struct xdg_surface *s, uint32_t serial) { xdg_surface_ack_configure(s,serial); }
static const struct xdg_surface_listener surface_listener = {configure};
static void top_configure(void *d, struct xdg_toplevel *t, int32_t w, int32_t h, struct wl_array *states) {}
static void top_close(void *d, struct xdg_toplevel *t) { exit(0); }
static const struct xdg_toplevel_listener top_listener = {.configure=top_configure,.close=top_close};
static void global(void *d, struct wl_registry *r, uint32_t id, const char *name, uint32_t v) {
#define BIND(iface, var, version) if (!strcmp(name,#iface)) var=wl_registry_bind(r,id,&iface##_interface,version)
    BIND(wl_compositor,compositor,4); BIND(wl_shm,shm,1); BIND(wl_seat,seat,4);
    BIND(xdg_wm_base,wm,1); BIND(zwp_pointer_constraints_v1,constraints,1); BIND(zwp_relative_pointer_manager_v1,relative,1);
}
static void removed(void *d, struct wl_registry *r, uint32_t id) {}
static const struct wl_registry_listener registry_listener = {global,removed};
int main(void) {
    char path[4096]; snprintf(path,sizeof(path),"%s/input-events.jsonl",getenv("XDG_RUNTIME_DIR"));
    events=fopen(path,"w"); assert(events); setvbuf(events,NULL,_IOLBF,0);
    display=wl_display_connect(NULL); assert(display);
    wl_registry_add_listener(wl_display_get_registry(display),&registry_listener,NULL);
    assert(wl_display_roundtrip(display)>=0);
    assert(compositor && shm && wm && seat && constraints && relative);
    xdg_wm_base_add_listener(wm,&wm_listener,NULL);
    wl_keyboard_add_listener(wl_seat_get_keyboard(seat),&keys,NULL);
    pointer=wl_seat_get_pointer(seat); wl_pointer_add_listener(pointer,&pointers,NULL);
    zwp_relative_pointer_v1_add_listener(zwp_relative_pointer_manager_v1_get_relative_pointer(relative,pointer),&relative_listener,NULL);
    surface=wl_compositor_create_surface(compositor);
    struct xdg_surface *xdg=xdg_wm_base_get_xdg_surface(wm,surface);
    xdg_surface_add_listener(xdg,&surface_listener,NULL);
    struct xdg_toplevel *top=xdg_surface_get_toplevel(xdg);
    xdg_toplevel_add_listener(top,&top_listener,NULL);
    xdg_toplevel_set_app_id(top,"input-fixture"); xdg_toplevel_set_title(top,"input-fixture");
    wl_surface_commit(surface); assert(wl_display_roundtrip(display)>=0);
    int size=640*480*4, fd=memfd_create("input-fixture",0); assert(fd>=0 && ftruncate(fd,size)==0);
    void *pixels=mmap(NULL,size,PROT_READ|PROT_WRITE,MAP_SHARED,fd,0); assert(pixels!=MAP_FAILED); memset(pixels,120,size);
    struct wl_shm_pool *pool=wl_shm_create_pool(shm,fd,size);
    struct wl_buffer *buffer=wl_shm_pool_create_buffer(pool,0,640,480,640*4,WL_SHM_FORMAT_XRGB8888);
    wl_surface_attach(surface,buffer,0,0); wl_surface_damage(surface,0,0,640,480); wl_surface_commit(surface);
    while (wl_display_dispatch(display)>=0) {}
}
