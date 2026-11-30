//! Native ABI only. Every pointer is confined to GTK's thread. The host display,
//! surface, keyboard map and pointer are borrowed from GDK, never dispatched or
//! disconnected here. Generated protocol callbacks attach listeners to newly
//! advertised objects and enqueue events without borrowing viewer state.
#![allow(dead_code)]
use std::ffi::{c_char, c_int, c_void};
#[repr(C)]
pub struct Proxy {
    _private: [u8; 0],
}
#[repr(C)]
pub struct Interface {
    pub name: *const c_char,
    pub version: c_int,
    pub method_count: c_int,
    pub methods: *const c_void,
    pub event_count: c_int,
    pub events: *const c_void,
}
extern "C" {
    pub fn wl_proxy_marshal_flags(
        p: *mut Proxy,
        opcode: u32,
        interface: *const Interface,
        version: u32,
        flags: u32,
        ...
    ) -> *mut Proxy;
    pub fn wl_proxy_get_version(p: *mut Proxy) -> u32;
    pub fn wl_proxy_destroy(p: *mut Proxy);
    pub fn wl_proxy_add_listener(
        p: *mut Proxy,
        listener: *const c_void,
        data: *mut c_void,
    ) -> c_int;
    pub fn wl_display_connect_to_fd(fd: c_int) -> *mut Proxy;
    pub fn wl_display_disconnect(p: *mut Proxy);
    pub fn wl_display_get_fd(p: *mut Proxy) -> c_int;
    pub fn wl_display_dispatch(p: *mut Proxy) -> c_int;
    pub fn wl_display_flush(p: *mut Proxy) -> c_int;
    pub fn gdk_wayland_display_get_wl_display(p: *mut gtk::gdk::ffi::GdkDisplay) -> *mut Proxy;
    pub fn gdk_wayland_surface_get_wl_surface(p: *mut gtk::gdk::ffi::GdkSurface) -> *mut Proxy;
    pub fn gdk_wayland_device_get_wl_seat(p: *mut gtk::gdk::ffi::GdkDevice) -> *mut Proxy;
    pub fn gdk_wayland_device_get_wl_pointer(p: *mut gtk::gdk::ffi::GdkDevice) -> *mut Proxy;
    pub fn gdk_wayland_device_get_xkb_keymap(p: *mut gtk::gdk::ffi::GdkDevice) -> *mut c_void;
    pub fn gdk_wayland_toplevel_set_application_id(
        p: *mut gtk::gdk::ffi::GdkToplevel,
        id: *const c_char,
    );
    pub fn gbm_create_device(fd: c_int) -> *mut c_void;
    pub fn gbm_device_destroy(p: *mut c_void);
    pub fn gbm_bo_create_with_modifiers2(
        dev: *mut c_void,
        w: u32,
        h: u32,
        format: u32,
        modifiers: *const u64,
        count: u32,
        flags: u32,
    ) -> *mut c_void;
    pub fn gbm_bo_destroy(p: *mut c_void);
    pub fn gbm_bo_get_modifier(p: *mut c_void) -> u64;
    pub fn gbm_bo_get_plane_count(p: *mut c_void) -> c_int;
    pub fn gbm_bo_get_fd_for_plane(p: *mut c_void, plane: c_int) -> c_int;
    pub fn gbm_bo_get_stride_for_plane(p: *mut c_void, plane: c_int) -> u32;
    pub fn gbm_bo_get_offset(p: *mut c_void, plane: c_int) -> u32;
    pub fn xkb_keymap_get_as_string(p: *mut c_void, format: c_int) -> *mut c_char;
    pub fn xkb_keymap_ref(p: *mut c_void) -> *mut c_void;
    pub fn xkb_keymap_unref(p: *mut c_void);
    pub fn xkb_state_new(p: *mut c_void) -> *mut c_void;
    pub fn xkb_state_unref(p: *mut c_void);
    pub fn xkb_state_update_key(p: *mut c_void, key: u32, direction: c_int) -> u32;
    pub fn xkb_state_serialize_mods(p: *mut c_void, components: u32) -> u32;
    pub fn free(p: *mut c_void);
    pub fn memfd_create(name: *const c_char, flags: u32) -> c_int;
    pub fn mmap(
        addr: *mut c_void,
        len: usize,
        prot: c_int,
        flags: c_int,
        fd: c_int,
        offset: i64,
    ) -> *mut c_void;
    pub fn munmap(addr: *mut c_void, len: usize) -> c_int;
}
pub unsafe fn destroy(p: &mut *mut Proxy) {
    if !p.is_null() {
        wl_proxy_destroy(*p);
        *p = std::ptr::null_mut();
    }
}
pub unsafe fn bind(
    registry: *mut Proxy,
    id: u32,
    interface: *const Interface,
    version: u32,
) -> *mut Proxy {
    wl_proxy_marshal_flags(
        registry,
        0,
        interface,
        version,
        0,
        id,
        (*interface).name,
        version,
        std::ptr::null_mut::<c_void>(),
    )
}
pub fn fixed(value: f64) -> i32 {
    (value * 256.0).round() as i32
}
extern "C" {
    pub fn dup(fd: c_int) -> c_int;
}
