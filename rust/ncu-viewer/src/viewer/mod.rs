//! GTK-thread-owned native Rust viewer. libwayland callbacks enqueue copied
//! events, avoiding aliased mutable Rust references during dispatch. No host
//! roundtrip/dispatch and no Send/Sync escape hatches are used.
mod capture;
mod clipboard;
mod ffi;
mod input;
mod ownership;
mod render;
pub(crate) mod stream;
#[allow(
    dead_code,
    non_snake_case,
    unused_variables,
    clippy::too_many_arguments
)]
mod protocol {
    include!(concat!(env!("OUT_DIR"), "/protocols.rs"));
}
use ffi::*;
use gtk::{gdk, gio, glib, glib::translate::*, prelude::*};
use protocol::*;
use render::*;
use std::{
    cell::RefCell,
    ffi::{c_void, CStr},
    fs::File,
    io::Write,
    os::fd::{AsRawFd, FromRawFd},
    ptr::null_mut,
    rc::{Rc, Weak},
    time::Duration,
};

#[derive(Clone, Debug, PartialEq, Eq)]
pub enum ConnectionState {
    Disconnected,
    Connecting,
    Ready,
    Failed { message: String, during_setup: bool },
}

impl ConnectionState {
    fn active(&self) -> bool {
        matches!(self, Self::Connecting | Self::Ready)
    }
}

pub struct Viewer {
    core: Rc<RefCell<Core>>,
    pub picture: gtk::Widget,
    pub control: gtk::Widget,
    pub clipboard_send: gtk::Button,
    pub clipboard_get: gtk::Button,
}
// GDK owns the display. Only the proxies and XKB objects belong to us.
struct HostInput {
    events: Box<Events>,
    display: *mut Proxy,
    registry: *mut Proxy,
    relative_manager: *mut Proxy,
    constraints: *mut Proxy,
    relative: *mut Proxy,
    button_monitor: *mut Proxy,
    monitor_on_window: bool,
    lock: *mut Proxy,
    restore_sync: *mut Proxy,
    restore_deadline: i64,
    pointer_locked: bool,
    keymap: *mut c_void,
    key_state: *mut c_void,
    keymap_text: Vec<u8>,
    toggle_down: bool,
}
impl Default for HostInput {
    fn default() -> Self {
        Self {
            events: Box::default(),
            display: null_mut(),
            registry: null_mut(),
            relative_manager: null_mut(),
            constraints: null_mut(),
            relative: null_mut(),
            button_monitor: null_mut(),
            monitor_on_window: false,
            lock: null_mut(),
            restore_sync: null_mut(),
            restore_deadline: 0,
            pointer_locked: false,
            keymap: null_mut(),
            key_state: null_mut(),
            keymap_text: Vec::new(),
            toggle_down: false,
        }
    }
}

// Created before the asynchronous socket request, dropped after capture and clipboard.
struct SessionConnection {
    remote: *mut Proxy,
    registry: *mut Proxy,
    setup_sync: *mut Proxy,
    shm: *mut Proxy,
    seat: *mut Proxy,
    output: *mut Proxy,
    capture_manager: *mut Proxy,
    dmabuf: *mut Proxy,
    pointer_manager: *mut Proxy,
    keyboard_manager: *mut Proxy,
    control: *mut Proxy,
    pointer: *mut Proxy,
    keyboard: *mut Proxy,
    output_id: u32,
    source: Option<glib::SourceId>,
    deadline: i64,
    setup_phase: u32,
    cancel: gio::Cancellable,
    events: Box<Events>,
    id: String,
}
impl SessionConnection {
    fn new(id: &str, cancel: gio::Cancellable) -> Self {
        Self {
            remote: null_mut(),
            registry: null_mut(),
            setup_sync: null_mut(),
            shm: null_mut(),
            seat: null_mut(),
            output: null_mut(),
            capture_manager: null_mut(),
            dmabuf: null_mut(),
            pointer_manager: null_mut(),
            keyboard_manager: null_mut(),
            control: null_mut(),
            pointer: null_mut(),
            keyboard: null_mut(),
            output_id: 0,
            source: None,
            deadline: glib::monotonic_time() + 3_000_000,
            setup_phase: 0,
            cancel,
            events: Box::default(),
            id: id.into(),
        }
    }
}

struct ManualInput {
    pointer_phase: u32,
    nested_locked: bool,
    lock_x: f64,
    lock_y: f64,
    lock_changes: u64,
    mode: u32,
    epoch: u32,
    armed: bool,
    arm_pending: bool,
    keys: [bool; 768],
    buttons: u32,
    last_x: f64,
    last_y: f64,
    have_position: bool,
}
impl Default for ManualInput {
    fn default() -> Self {
        Self {
            pointer_phase: 0,
            nested_locked: false,
            lock_x: 0.,
            lock_y: 0.,
            lock_changes: 0,
            mode: 1,
            epoch: 0,
            armed: false,
            arm_pending: false,
            keys: [false; 768],
            buttons: 0,
            last_x: 0.,
            last_y: 0.,
            have_position: false,
        }
    }
}
struct CaptureState {
    frame: *mut Proxy,
    params: *mut Proxy,
    device: Option<Rc<Device>>,
    modifiers: Vec<(u32, u64)>,
    slots: [Slot; 3],
    writing: usize,
    ticket: Option<ownership::Ticket>,
    shm_format: u32,
    shm_width: u32,
    shm_height: u32,
    shm_stride: u32,
    gpu_format: u32,
    gpu_width: u32,
    gpu_height: u32,
    gpu_disabled: bool,
    frame_flags: u32,
    output_width: u32,
    output_height: u32,
    output_generation: u32,
    frame_generation: u32,
    output_scale: i32,
    shown_width: u32,
    shown_height: u32,
    shown_gpu: bool,
    frames: u64,
    allocations: u64,
}
impl Default for CaptureState {
    fn default() -> Self {
        Self {
            frame: null_mut(),
            params: null_mut(),
            device: None,
            modifiers: Vec::new(),
            slots: Default::default(),
            writing: 0,
            ticket: None,
            shm_format: 0,
            shm_width: 0,
            shm_height: 0,
            shm_stride: 0,
            gpu_format: 0,
            gpu_width: 0,
            gpu_height: 0,
            gpu_disabled: false,
            frame_flags: 0,
            output_width: 0,
            output_height: 0,
            output_generation: 0,
            frame_generation: 0,
            output_scale: 1,
            shown_width: 0,
            shown_height: 0,
            shown_gpu: false,
            frames: 0,
            allocations: 0,
        }
    }
}

impl Drop for HostInput {
    fn drop(&mut self) {
        unsafe {
            destroy(&mut self.registry);
            if !self.relative_manager.is_null() {
                zwp_relative_pointer_manager_v1_destroy(self.relative_manager);
            }
            if !self.constraints.is_null() {
                zwp_pointer_constraints_v1_destroy(self.constraints);
            }
            if !self.key_state.is_null() {
                xkb_state_unref(self.key_state);
            }
            if !self.keymap.is_null() {
                xkb_keymap_unref(self.keymap);
            }
        }
    }
}

impl Drop for SessionConnection {
    fn drop(&mut self) {
        self.cancel.cancel();
        if let Some(source) = self.source.take() {
            source.remove();
        }
        unsafe {
            destroy(&mut self.setup_sync);
            for p in [
                &mut self.pointer,
                &mut self.keyboard,
                &mut self.control,
                &mut self.capture_manager,
                &mut self.dmabuf,
                &mut self.pointer_manager,
                &mut self.keyboard_manager,
                &mut self.output,
                &mut self.shm,
                &mut self.seat,
                &mut self.registry,
            ] {
                destroy(p);
            }
            if !self.remote.is_null() {
                wl_display_disconnect(self.remote);
            }
        }
    }
}
impl Drop for CaptureState {
    fn drop(&mut self) {
        unsafe {
            self.end_frame();
            if !self.params.is_null() {
                zwp_linux_buffer_params_v1_destroy(self.params);
            }
            self.ticket.take();
        }
        // Slot drops retire buffers while the private display is still alive.
    }
}
struct Core {
    weak: Weak<RefCell<Core>>,
    window: gtk::Window,
    picture: gtk::Picture,
    control_toggle: gtk::ToggleButton,
    control_label: gtk::Label,
    control_icon: gtk::Image,
    clipboard: clipboard::Clipboard,
    host: HostInput,
    manual: ManualInput,
    capture: CaptureState,
    session: Option<SessionConnection>,
    generation: u64,
    state: ConnectionState,
    on_change: Option<Rc<dyn Fn(ConnectionState)>>,
    force_shm: bool,
    report_time: i64,
    stats_path: Option<String>,
}
// Consume only the prefix before the next native button. Keeping the boundary
// in the queue lets the eventual GTK event release exactly its preceding motion.
fn take_host_event(events: &Events, monitor: *mut Proxy, on_window: bool) -> Option<Event> {
    let mut queue = events.0.borrow_mut();
    if queue.is_empty()
        || (on_window
            && matches!(queue.first(), Some(Event::WlPointerButton { object, .. }) if *object == monitor))
    {
        None
    } else {
        Some(queue.remove(0))
    }
}
fn consume_button(events: &Events, monitor: *mut Proxy, time: u32, down: bool) {
    let mut queue = events.0.borrow_mut();
    if matches!(queue.first(), Some(Event::WlPointerButton { object, time: native_time, state, .. }) if *object == monitor && *native_time == time && (*state != 0) == down)
    {
        queue.remove(0);
    }
}
impl Viewer {
    pub fn new(
        window: &impl IsA<gtk::Window>,
        shm: bool,
        toasts: &adw::ToastOverlay,
    ) -> Result<Self, String> {
        assert!(gtk::is_initialized_main_thread());
        let window = window.as_ref().clone();
        if !gtk::prelude::WidgetExt::display(&window)
            .type_()
            .name()
            .contains("Wayland")
        {
            return Err("Preview requires a Wayland host".into());
        }
        let picture = gtk::Picture::builder()
            .content_fit(gtk::ContentFit::Contain)
            .can_shrink(true)
            .hexpand(true)
            .vexpand(true)
            .focusable(true)
            .build();
        picture.update_property(&[gtk::accessible::Property::Label("Session desktop")]);
        gio::resources_register_include!("icons.gresource").map_err(|e| e.to_string())?;
        gtk::IconTheme::for_display(&gtk::prelude::WidgetExt::display(&window))
            .add_resource_path("/org/ncu/viewer/icons");
        let control_toggle = gtk::ToggleButton::new();
        let control_content = gtk::Box::new(gtk::Orientation::Horizontal, 6);
        let control_icon = gtk::Image::from_icon_name("ncu-agent-symbolic");
        let control_label = gtk::Label::new(Some("Agent"));
        control_content.append(&control_label);
        control_content.append(&control_icon);
        control_toggle.set_child(Some(&control_content));
        control_toggle.set_tooltip_text(Some("Agent has control · Take control (F12)"));
        control_toggle.update_property(&[gtk::accessible::Property::Label("Take control")]);
        control_toggle.set_sensitive(false);
        let core = Rc::new_cyclic(|weak| {
            RefCell::new(Core {
                weak: weak.clone(),
                window: window.clone(),
                picture: picture.clone(),
                control_toggle: control_toggle.clone(),
                control_label: control_label.clone(),
                control_icon: control_icon.clone(),
                clipboard: clipboard::Clipboard::new(toasts),
                host: HostInput::default(),
                manual: ManualInput::default(),
                capture: CaptureState::default(),
                session: None,
                generation: 0,
                state: ConnectionState::Disconnected,
                on_change: None,
                force_shm: shm,
                report_time: 0,
                stats_path: std::env::var("NCU_PREVIEW_STATS").ok(),
            })
        });
        clipboard::Clipboard::connect_buttons(&core);
        unsafe {
            let mut c = core.borrow_mut();
            c.host.display = gdk_wayland_display_get_wl_display(
                gtk::prelude::WidgetExt::display(&window).to_glib_none().0,
            );
            c.host.registry = wl_display_get_registry(c.host.display);
            wl_registry_listen(c.host.registry, &c.host.events);
            wl_display_flush(c.host.display);
        }
        let weak = Rc::downgrade(&core);
        control_toggle.connect_clicked(move |_| {
            if let Some(core) = weak.upgrade() {
                let human = core.borrow().manual.mode == 0;
                if human {
                    core.borrow_mut().return_control();
                } else {
                    let picture = core.borrow().picture.clone();
                    picture.grab_focus();
                    core.borrow_mut().take_control();
                }
                // The compositor confirms ownership asynchronously. Keep the
                // toggle tied to that state, including F12 and other viewers.
                core.borrow().status();
            }
        });
        let input = gtk::EventControllerLegacy::new();
        input.set_propagation_phase(gtk::PropagationPhase::Capture);
        let weak = Rc::downgrade(&core);
        input.connect_event(move |_, event| {
            weak.upgrade().map_or(glib::Propagation::Proceed, |c| {
                if matches!(event.event_type(), gdk::EventType::ButtonPress) {
                    let pic = c.borrow().picture.clone();
                    pic.grab_focus();
                }
                c.borrow_mut().input(event)
            })
        });
        picture.add_controller(input);
        // Observe buttons that target toolbar/sidebar widgets too, so their
        // native boundaries cannot hold up the picture's relative motion.
        let boundaries = gtk::EventControllerLegacy::new();
        boundaries.set_propagation_phase(gtk::PropagationPhase::Capture);
        let weak = Rc::downgrade(&core);
        boundaries.connect_event(move |_, event| {
            if let Some(core) = weak.upgrade() {
                core.borrow_mut().outside_picture_button(event);
            }
            glib::Propagation::Proceed
        });
        window.add_controller(boundaries);
        let focus = gtk::EventControllerFocus::new();
        let weak = Rc::downgrade(&core);
        focus.connect_enter(move |_| {
            if let Some(c) = weak.upgrade() {
                c.borrow_mut().resume_control();
            }
        });
        let weak = Rc::downgrade(&core);
        focus.connect_leave(move |_| {
            if let Some(c) = weak.upgrade() {
                if let Ok(mut c) = c.try_borrow_mut() {
                    c.release_control();
                }
            }
        });
        picture.add_controller(focus);
        let motion = gtk::EventControllerMotion::new();
        let weak = Rc::downgrade(&core);
        motion.connect_leave(move |_| {
            if let Some(c) = weak.upgrade() {
                c.borrow_mut().pointer_leave();
            }
        });
        picture.add_controller(motion);
        let weak = Rc::downgrade(&core);
        window.connect_is_active_notify(move |w| {
            if let Some(c) = weak.upgrade() {
                if let Ok(mut c) = c.try_borrow_mut() {
                    if w.is_active() {
                        c.resume_control();
                    } else {
                        c.host.toggle_down = false;
                        c.release_control();
                    }
                }
            }
        });
        let toggle = gtk::EventControllerKey::new();
        toggle.set_propagation_phase(gtk::PropagationPhase::Capture);
        let weak = Rc::downgrade(&core);
        toggle.connect_key_pressed(move |_, key, _, _| {
            if key != gdk::Key::F12 {
                return glib::Propagation::Proceed;
            }
            if let Some(c) = weak.upgrade() {
                let pic = c.borrow().picture.clone();
                pic.grab_focus();
                let mut c = c.borrow_mut();
                if !c.host.toggle_down {
                    c.host.toggle_down = true;
                    if c.manual.mode != 0 {
                        c.take_control();
                    } else {
                        c.return_control();
                    }
                }
            }
            glib::Propagation::Stop
        });
        let weak = Rc::downgrade(&core);
        toggle.connect_key_released(move |_, key, _, _| {
            if key == gdk::Key::F12 {
                if let Some(c) = weak.upgrade() {
                    c.borrow_mut().host.toggle_down = false;
                }
            }
        });
        window.add_controller(toggle);
        window.connect_map(|w| {
            if let Some(surface) = w.surface() {
                unsafe {
                    gdk_wayland_toplevel_set_application_id(
                        surface.as_ptr().cast(),
                        c"ncu-preview".as_ptr(),
                    );
                }
            }
        });
        let weak = Rc::downgrade(&core);
        picture.add_tick_callback(move |_, _| {
            if let Some(c) = weak.upgrade() {
                c.borrow_mut().tick();
                glib::ControlFlow::Continue
            } else {
                glib::ControlFlow::Break
            }
        });
        let weak = Rc::downgrade(&core);
        glib::timeout_add_local(Duration::from_millis(10), move || {
            if let Some(c) = weak.upgrade() {
                c.borrow_mut().poll();
                glib::ControlFlow::Continue
            } else {
                glib::ControlFlow::Break
            }
        });
        let clipboard_send = core.borrow().clipboard.send.clone();
        let clipboard_get = core.borrow().clipboard.get.clone();
        Ok(Self {
            core,
            picture: picture.upcast(),
            control: control_toggle.upcast(),
            clipboard_send,
            clipboard_get,
        })
    }
    pub fn focus_desktop(&self) {
        self.picture.grab_focus();
        self.core.borrow_mut().resume_control();
    }
    pub fn desktop_size(&self) -> Option<(u32, u32)> {
        let core = self.core.borrow();
        (core.state == ConnectionState::Ready
            && core.capture.output_width > 0
            && core.capture.output_height > 0)
            .then_some((core.capture.output_width, core.capture.output_height))
    }
    pub fn connect(&self, endpoint: &str, id: &str, node: &str) -> Result<(), String> {
        if endpoint.as_bytes().contains(&0) || endpoint.len() >= 108 {
            return Err("Invalid session preview socket path".into());
        }
        let mut c = self.core.borrow_mut();
        c.disconnect();
        let cancel = gio::Cancellable::new();
        c.session = Some(SessionConnection::new(id, cancel.clone()));
        c.capture.device = Device::open(node);
        c.state = ConnectionState::Connecting;
        c.notify_change();
        let generation = c.generation;
        let weak = Rc::downgrade(&self.core);
        let client = gio::SocketClient::new();
        client.connect_async(
            &gio::UnixSocketAddress::new(std::path::Path::new(endpoint)),
            Some(&cancel),
            move |result| {
                let Some(core) = weak.upgrade() else { return };
                let mut c = core.borrow_mut();
                if generation != c.generation || c.state != ConnectionState::Connecting {
                    return;
                }
                match result {
                    Ok(connection) => unsafe {
                        let fd = dup(connection.socket().as_raw_fd());
                        if fd < 0 {
                            c.fail("Cannot duplicate session preview socket");
                            return;
                        }
                        let session = c.session.as_mut().unwrap();
                        session.remote = wl_display_connect_to_fd(fd);
                        if session.remote.is_null() {
                            c.fail("Cannot connect to session preview socket");
                            return;
                        }
                        session.registry = wl_display_get_registry(session.remote);
                        wl_registry_listen(session.registry, &session.events);
                        c.install_source();
                        c.setup_barrier();
                    },
                    Err(error) => c.fail(&format!("Viewer unavailable: {error}. If another preview is open, close it before retrying.")),
                }
            },
        );
        Ok(())
    }
    pub fn disconnect(&self) {
        self.core.borrow_mut().disconnect();
    }
    pub fn ready(&self) -> bool {
        self.core.borrow().state == ConnectionState::Ready
    }
    pub fn on_change(&self, callback: impl Fn(ConnectionState) + 'static) {
        self.core.borrow_mut().on_change = Some(Rc::new(callback));
    }
}
impl Core {
    fn notify_change(&self) {
        // GTK focus and close handlers can re-enter Core. Deliver only after
        // releasing the current borrow, and discard replaced connections.
        let weak = self.weak.clone();
        let generation = self.generation;
        let state = self.state.clone();
        glib::timeout_add_local_once(Duration::ZERO, move || {
            let Some(core) = weak.upgrade() else { return };
            let callback = {
                let mut c = core.borrow_mut();
                if c.generation != generation || c.state != state {
                    return;
                }
                if matches!(state, ConnectionState::Failed { .. }) {
                    c.teardown();
                }
                c.on_change.clone()
            };
            if let Some(callback) = callback {
                callback(state);
            }
        });
    }
    fn fail(&mut self, message: &str) {
        if self.state.active() {
            self.state = ConnectionState::Failed {
                message: message.into(),
                during_setup: self.state == ConnectionState::Connecting,
            };
            self.notify_change();
        }
    }
    fn session(&self) -> &SessionConnection {
        self.session.as_ref().expect("active viewer connection")
    }
    fn flush(&mut self) {
        let Some(session) = &self.session else { return };
        unsafe {
            if !session.remote.is_null()
                && wl_display_flush(session.remote) < 0
                && std::io::Error::last_os_error().kind() != std::io::ErrorKind::WouldBlock
            {
                self.fail("Session viewer disconnected");
            }
        }
    }
    fn install_source(&mut self) {
        let Some(session) = self.session.as_mut() else {
            return;
        };
        let weak = self.weak.clone();
        let fd = unsafe { wl_display_get_fd(session.remote) };
        session.source = Some(glib::source::unix_fd_add_local(
            fd,
            glib::IOCondition::IN | glib::IOCondition::ERR | glib::IOCondition::HUP,
            move |_, condition| {
                let Some(core) = weak.upgrade() else {
                    return glib::ControlFlow::Break;
                };
                let mut c = core.borrow_mut();
                if condition.intersects(glib::IOCondition::ERR | glib::IOCondition::HUP)
                    || unsafe { wl_display_dispatch(c.session().remote) } < 0
                {
                    c.fail("Session viewer disconnected");
                }
                c.events();
                c.flush();
                glib::ControlFlow::Continue
            },
        ));
    }
    fn setup_barrier(&mut self) {
        let Some(session) = self.session.as_mut() else {
            return;
        };
        unsafe {
            session.setup_sync = wl_display_sync(session.remote);
            wl_callback_listen(session.setup_sync, &session.events);
        }
        self.flush();
    }
    fn poll(&mut self) {
        self.process_host_events();
        if self.state == ConnectionState::Connecting
            && glib::monotonic_time() > self.session().deadline
        {
            self.fail("The connection timed out. Try connecting again.");
        }
        if self.host.restore_deadline > 0 && glib::monotonic_time() > self.host.restore_deadline {
            self.release_control();
        }
        if glib::monotonic_time() - self.report_time > 1_000_000 {
            self.stats();
            self.report_time = glib::monotonic_time();
        }
    }
    fn process_host_events(&mut self) {
        loop {
            let event = take_host_event(
                &self.host.events,
                self.host.button_monitor,
                self.host.monitor_on_window,
            );
            let Some(event) = event else {
                break;
            };
            // Relative motion and native button boundaries share one Wayland
            // queue. GTK delivers its buttons later: never drain motion beyond
            // an as-yet-unhandled button, even when the timestamps are equal.
            unsafe {
                self.host_event(event);
            }
        }
    }
    fn events(&mut self) {
        let events = self.session().events.0.take();
        for event in events {
            if !self.state.active() {
                if let Event::ExtDataControlDeviceV1DataOffer { id, .. } = event {
                    unsafe { wl_proxy_destroy(id) };
                }
                continue;
            }
            unsafe {
                self.event(event);
            }
        }
    }
    fn status(&self) {
        self.update_clipboard_buttons();
        let human = self.manual.mode == 0;
        self.control_toggle.set_active(human);
        self.control_label
            .set_label(if human { "User" } else { "Agent" });
        self.control_icon.set_icon_name(Some(if human {
            "ncu-human-symbolic"
        } else {
            "ncu-agent-symbolic"
        }));
        let action = if human {
            "Return to agent"
        } else {
            "Take control"
        };
        self.control_toggle
            .update_property(&[gtk::accessible::Property::Label(action)]);
        self.control_toggle.set_tooltip_text(Some(&format!(
            "{} · {action} (F12)",
            if human {
                "Human has control"
            } else {
                "Agent has control"
            }
        )));
        if !self.state.active() {
            self.picture.set_cursor_from_name(Some("default"));
            return;
        }
        self.picture
            .set_cursor_from_name(Some(if self.manual.armed { "none" } else { "default" }));
    }
    fn stats(&self) {
        let Some(path) = &self.stats_path else {
            return;
        };
        let point = self
            .picture
            .compute_point(&self.window, &gtk::graphene::Point::new(0., 0.))
            .unwrap_or(gtk::graphene::Point::new(0., 0.));
        let data = serde_json::json!({
            "session_id": self.session.as_ref().map_or("", |s| s.id.as_str()),
            "frames": self.capture.frames,
            "allocations": self.capture.allocations,
            "transport": if self.capture.shown_gpu {"dmabuf"} else {"shm"},
            "width": self.capture.shown_width,
            "height": self.capture.shown_height,
            "mode": self.manual.mode,
            "armed": self.manual.armed,
            "time": glib::monotonic_time() as f64 / 1e6,
            "view": [point.x(), point.y(), self.picture.width(), self.picture.height()],
            "pointer_phase": self.manual.pointer_phase,
            "nested_locked": self.manual.nested_locked,
            "lock_changes": self.manual.lock_changes,
            "lock_position": [self.manual.lock_x, self.manual.lock_y],
        });
        let _ = glib::file_set_contents(path, format!("{data}\n").as_bytes());
    }
    fn disconnect(&mut self) {
        if self.state == ConnectionState::Disconnected {
            return;
        }
        self.state = ConnectionState::Disconnected;
        self.teardown();
        self.notify_change();
    }
    fn teardown(&mut self) {
        if self.session.is_none() {
            return;
        }
        self.release_control();
        self.picture.set_paintable(None::<&gdk::Texture>);
        self.generation += 1;
        unsafe {
            self.clipboard.disconnect();
        }
        self.capture = CaptureState::default();
        self.manual = ManualInput::default();
        self.session = None;
        self.control_toggle.set_sensitive(false);
        self.status();
        self.stats();
    }
}
impl Drop for Core {
    fn drop(&mut self) {
        self.state = ConnectionState::Disconnected;
        self.teardown();
    }
}
impl Core {
    unsafe fn event(&mut self, event: Event) {
        let Some(session) = self.session.as_mut() else {
            return;
        };
        use Event::*;
        match event {
            WlRegistryGlobal {
                object,
                name,
                interface,
                version,
            } => match interface.as_str() {
                "wl_shm" => session.shm = bind(object, name, &raw const wl_shm_interface, 1),
                "wl_seat" => session.seat = bind(object, name, &raw const wl_seat_interface, 1),
                "ext_data_control_manager_v1" => {
                    self.clipboard.bind(object, name);
                }
                "zwlr_screencopy_manager_v1" if version >= 3 => {
                    session.capture_manager = bind(
                        object,
                        name,
                        &raw const zwlr_screencopy_manager_v1_interface,
                        3,
                    )
                }
                "zwlr_virtual_pointer_manager_v1" => {
                    session.pointer_manager = bind(
                        object,
                        name,
                        &raw const zwlr_virtual_pointer_manager_v1_interface,
                        version.min(2),
                    )
                }
                "zwp_virtual_keyboard_manager_v1" => {
                    session.keyboard_manager = bind(
                        object,
                        name,
                        &raw const zwp_virtual_keyboard_manager_v1_interface,
                        1,
                    )
                }
                "wl_output" => {
                    if !session.output.is_null() {
                        self.fail("Exactly one session output is supported");
                        return;
                    }
                    session.output_id = name;
                    session.output =
                        bind(object, name, &raw const wl_output_interface, version.min(4));
                    wl_output_listen(session.output, &session.events);
                }
                "zwp_linux_dmabuf_v1" if version >= 3 => {
                    session.dmabuf =
                        bind(object, name, &raw const zwp_linux_dmabuf_v1_interface, 3);
                    zwp_linux_dmabuf_v1_listen(session.dmabuf, &session.events);
                }
                "ncu_control_v1" => {
                    if version < 4 {
                        self.fail(
                            "Rebuild labwc and start a fresh session for interactive preview",
                        );
                        return;
                    }
                    session.control = bind(
                        object,
                        name,
                        &raw const ncu_control_v1_interface,
                        version.min(6),
                    );
                    ncu_control_v1_listen(session.control, &session.events);
                }
                _ => {}
            },
            WlRegistryGlobalRemove { object, name }
                if object == session.registry && name == session.output_id =>
            {
                self.fail("Session viewer disconnected")
            }
            WlCallbackDone { object, .. } if object == session.setup_sync => {
                destroy(&mut session.setup_sync);
                session.setup_phase += 1;
                if session.setup_phase == 1 {
                    self.setup_barrier();
                    return;
                }
                if [
                    session.shm,
                    session.seat,
                    session.output,
                    session.capture_manager,
                    session.pointer_manager,
                    session.keyboard_manager,
                    session.control,
                ]
                .iter()
                .any(|p| p.is_null())
                {
                    self.fail(
                        "Missing session preview protocols. Rebuild and start a fresh session.",
                    );
                    return;
                }
                session.pointer = zwlr_virtual_pointer_manager_v1_create_virtual_pointer(
                    session.pointer_manager,
                    session.seat,
                );
                session.keyboard = zwp_virtual_keyboard_manager_v1_create_virtual_keyboard(
                    session.keyboard_manager,
                    session.seat,
                );
                self.clipboard.connect_device(session.seat, &session.events);
                self.state = ConnectionState::Ready;
                self.notify_change();
                self.resume_control();
                self.control_toggle.set_sensitive(true);
                self.status();
                self.flush();
            }
            WlOutputGeometry { transform, .. } if transform != 0 => {
                self.fail("Preview requires a normal output transform")
            }
            WlOutputMode {
                flags,
                width,
                height,
                ..
            } if flags & 1 != 0 => {
                if (self.capture.output_width, self.capture.output_height)
                    != (width as u32, height as u32)
                {
                    self.capture.output_width = width as u32;
                    self.capture.output_height = height as u32;
                    self.capture.output_generation += 1;
                    if self.state == ConnectionState::Ready {
                        self.notify_change();
                    }
                }
            }
            WlOutputScale { factor, .. } => self.capture.output_scale = factor.max(1),
            ZwpLinuxDmabufV1Modifier {
                format,
                modifier_hi,
                modifier_lo,
                ..
            } => self
                .capture
                .modifiers
                .push((format, ((modifier_hi as u64) << 32) | modifier_lo as u64)),
            NcuControlV1Role { preview: 0, .. } => {
                self.fail("Expected the session preview endpoint")
            }
            NcuControlV1State { mode, epoch, .. } => {
                self.manual.mode = mode;
                self.manual.epoch = epoch;
                self.clipboard_state_changed();
                self.manual.armed = false;
                self.clear_input();
                self.manual.arm_pending = false;
                self.resume_control();
                self.status();
                self.stats();
                self.flush();
            }
            NcuControlV1Armed {
                epoch, accepted, ..
            } => {
                self.manual.armed = accepted != 0
                    && epoch == self.manual.epoch
                    && self.manual.mode == 0
                    && self.manual.arm_pending
                    && self.input_focused();
                if epoch == self.manual.epoch {
                    self.manual.arm_pending = false;
                }
                if self.manual.armed {
                    self.send_keymap();
                    self.ensure_relative();
                }
                self.status();
                self.stats();
                self.flush();
            }
            NcuControlV1PointerLock {
                epoch,
                locked,
                x,
                y,
                ..
            } if self.manual.armed && epoch == self.manual.epoch => {
                self.manual.lock_x = x as f64 / 256.;
                self.manual.lock_y = y as f64 / 256.;
                self.manual.lock_changes += 1;
                let was = self.manual.nested_locked;
                self.manual.nested_locked = locked != 0;
                if self.manual.nested_locked && !was {
                    self.lock_pointer();
                } else if !self.manual.nested_locked && was {
                    self.restore_pointer();
                }
                self.stats();
            }
            ZwlrScreencopyFrameV1Buffer {
                format,
                width,
                height,
                stride,
                ..
            } => {
                self.capture.shm_format = format;
                self.capture.shm_width = width;
                self.capture.shm_height = height;
                self.capture.shm_stride = stride;
            }
            ZwlrScreencopyFrameV1LinuxDmabuf {
                format,
                width,
                height,
                ..
            } => {
                self.capture.gpu_format = format;
                self.capture.gpu_width = width;
                self.capture.gpu_height = height;
            }
            ZwlrScreencopyFrameV1Flags { flags, .. } => self.capture.frame_flags = flags,
            ZwlrScreencopyFrameV1BufferDone { .. } => self.buffer_done(),
            ZwpLinuxBufferParamsV1Created { object, buffer } if object == self.capture.params => {
                zwp_linux_buffer_params_v1_destroy(self.capture.params);
                self.capture.params = null_mut();
                if let Some(a) = self.capture.slots[self.capture.writing].allocation.as_mut() {
                    a.buffer = buffer;
                }
                self.copy_frame();
            }
            ZwpLinuxBufferParamsV1Failed { object } if object == self.capture.params => {
                zwp_linux_buffer_params_v1_destroy(self.capture.params);
                self.capture.params = null_mut();
                self.capture.slots[self.capture.writing].clear();
                self.capture.gpu_disabled = true;
                eprintln!("Compositor rejected DMA-BUF allocation; using shared memory");
                self.allocate_shm();
                self.copy_frame();
            }
            ZwlrScreencopyFrameV1Failed { .. } => {
                if self.capture.slots[self.capture.writing]
                    .allocation
                    .as_ref()
                    .is_some_and(|a| !a.bo.is_null())
                    && self.capture.frame_generation == self.capture.output_generation
                {
                    self.capture.gpu_disabled = true;
                    eprintln!("GPU capture failed; using shared memory");
                }
                self.capture.ticket.take();
                self.capture.end_frame();
            }
            ZwlrScreencopyFrameV1Ready { .. } => self.frame_ready(),
            event => self.clipboard_event(event),
        }
    }
}
#[cfg(test)]
mod interop_tests {
    use super::*;
    #[test]
    #[ignore = "requires disposable host/session; run tests/viewer_interop.py"]
    fn native_textures_survive_disconnect() {
        gtk::init().unwrap();
        let endpoint = std::env::var("NCU_INTEROP_ENDPOINT").unwrap();
        let node = std::env::var("NCU_INTEROP_NODE").unwrap();
        let context = glib::MainContext::default();
        let spin = |check: &dyn Fn() -> bool| {
            let end = std::time::Instant::now() + Duration::from_secs(8);
            while !check() {
                assert!(std::time::Instant::now() < end, "interop timeout");
                context.iteration(false);
                std::thread::sleep(Duration::from_millis(1));
            }
        };
        for shm in [false, true] {
            let window = gtk::Window::builder()
                .default_width(640)
                .default_height(480)
                .build();
            let viewer = Viewer::new(&window, shm, &adw::ToastOverlay::new()).unwrap();
            window.set_child(Some(&viewer.picture));
            window.present();
            let changes = Rc::new(RefCell::new(Vec::new()));
            let observed = changes.clone();
            let weak = Rc::downgrade(&viewer.core);
            viewer.on_change(move |state| {
                // A notification may synchronously trigger GTK focus handlers.
                assert_eq!(weak.upgrade().unwrap().borrow().state, state);
                observed.borrow_mut().push(state);
            });
            viewer.connect(&endpoint, "cancelled", &node).unwrap();
            viewer.core.borrow_mut().fail("obsolete");
            viewer.disconnect();
            viewer.connect(&endpoint, "interop", &node).unwrap();
            spin(&|| viewer.core.borrow().capture.frames >= 6);
            assert_eq!(changes.borrow().last(), Some(&ConnectionState::Ready));
            assert!(changes.borrow().iter().all(ConnectionState::active));
            let (texture, leases, device) = {
                let c = viewer.core.borrow();
                assert_eq!(c.capture.shown_gpu, !shm);
                let texture = c
                    .picture
                    .paintable()
                    .unwrap()
                    .downcast::<gdk::Texture>()
                    .unwrap();
                let leases: Vec<_> = c
                    .capture
                    .slots
                    .iter()
                    .map(|slot| slot.lease.clone())
                    .collect();
                let device = if shm {
                    None
                } else {
                    c.capture.device.as_ref().map(Rc::downgrade)
                };
                (texture, leases, device)
            };
            assert!(leases.iter().any(ownership::Lease::busy));
            viewer.disconnect();
            {
                let c = viewer.core.borrow();
                assert!(c.session.is_none());
                assert_eq!(c.capture.frames, 0);
                assert!(c.capture.slots.iter().all(|slot| slot.allocation.is_none()));
                assert!(!c.manual.armed);
                assert!(!c.host.registry.is_null());
            }
            assert!(leases.iter().any(ownership::Lease::busy));
            let mut pixels = vec![0u8; texture.width() as usize * texture.height() as usize * 4];
            let stride = texture.width() as usize * 4;
            texture.download(&mut pixels, stride);
            assert!(
                pixels.iter().any(|&p| p != 0),
                "texture storage lost after disconnect"
            );
            if let Some(device) = &device {
                assert!(
                    device.upgrade().is_some(),
                    "GBM device freed while renderer retains texture"
                );
            }
            // A replacement connection must not inherit releases of old slots.
            viewer.connect(&endpoint, "replacement", &node).unwrap();
            spin(&|| viewer.core.borrow().capture.frames >= 3);
            drop(texture);
            spin(&|| leases.iter().all(|lease| !lease.busy()));
            viewer.core.borrow_mut().fail("lost connection");
            spin(&|| {
                matches!(
                    changes.borrow().last(),
                    Some(ConnectionState::Failed {
                        during_setup: false,
                        ..
                    })
                )
            });
            assert!(!viewer.ready());
            assert!(viewer.core.borrow().session.is_none());
            viewer.disconnect();
            spin(&|| changes.borrow().last() == Some(&ConnectionState::Disconnected));
            drop(viewer);
            window.destroy();
            if let Some(device) = device {
                spin(&|| device.upgrade().is_none());
            }
        }
    }
}

#[cfg(test)]
mod ordering_tests {
    use super::*;
    #[test]
    fn buttons_bound_motion_even_with_identical_timestamps() {
        let monitor = std::ptr::NonNull::<Proxy>::dangling().as_ptr();
        let events = Events::default();
        let motion = |dx| Event::ZwpRelativePointerV1RelativeMotion {
            object: monitor,
            utime_hi: 0,
            utime_lo: 42_000,
            dx,
            dy: 0,
            dx_unaccel: dx,
            dy_unaccel: 0,
        };
        events.0.borrow_mut().extend([
            motion(12),
            Event::WlPointerButton {
                object: monitor,
                serial: 1,
                time: 42,
                button: 274,
                state: 1,
            },
            motion(60),
            Event::WlPointerButton {
                object: monitor,
                serial: 2,
                time: 42,
                button: 274,
                state: 0,
            },
            motion(90),
        ]);
        assert!(matches!(
            take_host_event(&events, monitor, true),
            Some(Event::ZwpRelativePointerV1RelativeMotion { dx: 12, .. })
        ));
        assert!(take_host_event(&events, monitor, true).is_none());
        // Neither a different button state nor a different timestamp releases
        // the boundary. Once consumed, only the next prefix becomes available.
        consume_button(&events, monitor, 42, false);
        consume_button(&events, monitor, 43, true);
        assert!(take_host_event(&events, monitor, true).is_none());
        consume_button(&events, monitor, 42, true);
        assert!(matches!(
            take_host_event(&events, monitor, true),
            Some(Event::ZwpRelativePointerV1RelativeMotion { dx: 60, .. })
        ));
        assert!(take_host_event(&events, monitor, true).is_none());
        consume_button(&events, monitor, 42, false);
        assert!(matches!(
            take_host_event(&events, monitor, true),
            Some(Event::ZwpRelativePointerV1RelativeMotion { dx: 90, .. })
        ));
        assert!(take_host_event(&events, monitor, true).is_none());
    }
}
