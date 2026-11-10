//! Transitional C viewer, confined to GTK's main thread. The Rc marker makes
//! this handle neither Send nor Sync. C owns its connection and renderer-held
//! buffer references; GTK owns the host display. No Rust callback crosses FFI.
use gtk::{glib::translate::*, prelude::*};
use std::{
    ffi::{c_char, c_void, CString},
    marker::PhantomData,
    ptr::NonNull,
    rc::Rc,
};

extern "C" {
    fn ncu_viewer_new(window: *mut gtk::ffi::GtkWindow, shm: i32) -> *mut c_void;
    fn ncu_viewer_picture(viewer: *mut c_void) -> *mut gtk::ffi::GtkWidget;
    fn ncu_viewer_label(viewer: *mut c_void) -> *mut gtk::ffi::GtkWidget;
    fn ncu_viewer_take(viewer: *mut c_void) -> *mut gtk::ffi::GtkWidget;
    fn ncu_viewer_return(viewer: *mut c_void) -> *mut gtk::ffi::GtkWidget;
    fn ncu_viewer_connect(
        viewer: *mut c_void,
        endpoint: *const c_char,
        id: *const c_char,
        node: *const c_char,
    ) -> i32;
    fn ncu_viewer_disconnect(viewer: *mut c_void);
    fn ncu_viewer_ready(viewer: *mut c_void) -> i32;
    fn ncu_viewer_destroy(viewer: *mut c_void);
}

pub struct Viewer {
    handle: NonNull<c_void>,
    pub picture: gtk::Widget,
    pub label: gtk::Label,
    pub take: gtk::Widget,
    pub resume: gtk::Widget,
    _main_thread: PhantomData<Rc<()>>,
}
impl Viewer {
    pub fn new(window: &impl IsA<gtk::Window>, shm: bool) -> Result<Self, String> {
        assert!(gtk::is_initialized_main_thread());
        // SAFETY: window is a live GTK object. C retains it and owns the core.
        // Getter pointers are borrowed GObjects; from_glib_none adds Rust refs.
        unsafe {
            let handle = NonNull::new(ncu_viewer_new(window.as_ref().to_glib_none().0, shm.into()))
                .ok_or("Preview requires a Wayland host and one viewer per process")?;
            let p = handle.as_ptr();
            let label: gtk::Widget = from_glib_none(ncu_viewer_label(p));
            Ok(Self {
                handle,
                picture: from_glib_none(ncu_viewer_picture(p)),
                label: label.downcast().unwrap(),
                take: from_glib_none(ncu_viewer_take(p)),
                resume: from_glib_none(ncu_viewer_return(p)),
                _main_thread: PhantomData,
            })
        }
    }
    pub fn connect(&self, endpoint: &str, id: &str, node: &str) -> Result<(), String> {
        let strings: Result<Vec<_>, _> =
            [endpoint, id, node].map(CString::new).into_iter().collect();
        let strings = strings.map_err(|_| "Invalid NUL in session endpoint")?;
        // SAFETY: live core on GTK thread; C copies all strings during the call.
        let ok = unsafe {
            ncu_viewer_connect(
                self.handle.as_ptr(),
                strings[0].as_ptr(),
                strings[1].as_ptr(),
                strings[2].as_ptr(),
            )
        };
        if ok != 0 {
            Ok(())
        } else {
            Err(self.label.text().to_string())
        }
    }
    pub fn disconnect(&self) {
        // SAFETY: core is live and called only on GTK thread.
        unsafe { ncu_viewer_disconnect(self.handle.as_ptr()) }
    }
    pub fn ready(&self) -> bool {
        // SAFETY: same thread, no retained pointer to mutable state.
        unsafe { ncu_viewer_ready(self.handle.as_ptr()) != 0 }
    }
}
impl Drop for Viewer {
    fn drop(&mut self) {
        // SAFETY: unique owning handle. C removes sources/controllers before
        // freeing core state; textures keep their independent C buffer owners.
        unsafe { ncu_viewer_destroy(self.handle.as_ptr()) }
    }
}
