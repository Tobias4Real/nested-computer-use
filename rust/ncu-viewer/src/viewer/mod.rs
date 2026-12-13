//! GTK-thread-owned native Rust viewer. libwayland callbacks enqueue copied
//! events, avoiding aliased mutable Rust references during dispatch. No host
//! roundtrip/dispatch and no Send/Sync escape hatches are used.
mod clipboard;
mod ffi;
mod input;
mod ownership;
mod render;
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
struct Core {
    weak: Weak<RefCell<Core>>,
    window: gtk::Window,
    picture: gtk::Picture,
    control_toggle: gtk::ToggleButton,
    control_label: gtk::Label,
    control_icon: gtk::Image,
    clipboard: clipboard::Clipboard,
    events: Box<Events>,
    host_events: Box<Events>,
    host: *mut Proxy,
    host_registry: *mut Proxy,
    relative_manager: *mut Proxy,
    constraints: *mut Proxy,
    relative: *mut Proxy,
    button_monitor: *mut Proxy,
    monitor_on_window: bool,
    lock: *mut Proxy,
    restore_sync: *mut Proxy,
    restore_deadline: i64,
    pointer_locked: bool,
    pointer_phase: u32,
    nested_locked: bool,
    lock_x: f64,
    lock_y: f64,
    lock_changes: u64,
    remote: *mut Proxy,
    registry: *mut Proxy,
    setup_sync: *mut Proxy,
    shm: *mut Proxy,
    seat: *mut Proxy,
    output: *mut Proxy,
    capture: *mut Proxy,
    dmabuf: *mut Proxy,
    pointer_manager: *mut Proxy,
    keyboard_manager: *mut Proxy,
    control: *mut Proxy,
    pointer: *mut Proxy,
    keyboard: *mut Proxy,
    frame: *mut Proxy,
    params: *mut Proxy,
    output_id: u32,
    source: Option<glib::SourceId>,
    deadline: i64,
    setup_phase: u32,
    generation: u64,
    cancel: Option<gio::Cancellable>,
    state: ConnectionState,
    on_change: Option<Rc<dyn Fn(ConnectionState)>>,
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
    force_shm: bool,
    frame_flags: u32,
    output_width: u32,
    output_height: u32,
    output_generation: u32,
    frame_generation: u32,
    output_scale: i32,
    first_frame: bool,
    shown_width: u32,
    shown_height: u32,
    shown_gpu: bool,
    mode: u32,
    epoch: u32,
    armed: bool,
    arm_pending: bool,
    toggle_down: bool,
    keys: [bool; 768],
    buttons: u32,
    last_x: f64,
    last_y: f64,
    have_position: bool,
    keymap: *mut c_void,
    key_state: *mut c_void,
    keymap_text: Vec<u8>,
    frames: u64,
    allocations: u64,
    report_time: i64,
    session_id: String,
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
                events: Box::default(),
                host_events: Box::default(),
                host: null_mut(),
                host_registry: null_mut(),
                relative_manager: null_mut(),
                constraints: null_mut(),
                relative: null_mut(),
                button_monitor: null_mut(),
                monitor_on_window: false,
                lock: null_mut(),
                restore_sync: null_mut(),
                restore_deadline: 0,
                pointer_locked: false,
                pointer_phase: 0,
                nested_locked: false,
                lock_x: 0.,
                lock_y: 0.,
                lock_changes: 0,
                remote: null_mut(),
                registry: null_mut(),
                setup_sync: null_mut(),
                shm: null_mut(),
                seat: null_mut(),
                output: null_mut(),
                capture: null_mut(),
                dmabuf: null_mut(),
                pointer_manager: null_mut(),
                keyboard_manager: null_mut(),
                control: null_mut(),
                pointer: null_mut(),
                keyboard: null_mut(),
                frame: null_mut(),
                params: null_mut(),
                output_id: 0,
                source: None,
                deadline: 0,
                setup_phase: 0,
                generation: 0,
                cancel: None,
                state: ConnectionState::Disconnected,
                on_change: None,
                device: None,
                modifiers: Vec::new(),
                slots: std::array::from_fn(|_| Slot::default()),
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
                force_shm: shm,
                frame_flags: 0,
                output_width: 0,
                output_height: 0,
                output_generation: 0,
                frame_generation: 0,
                output_scale: 1,
                first_frame: true,
                shown_width: 0,
                shown_height: 0,
                shown_gpu: false,
                mode: 1,
                epoch: 0,
                armed: false,
                arm_pending: false,
                toggle_down: false,
                keys: [false; 768],
                buttons: 0,
                last_x: 0.,
                last_y: 0.,
                have_position: false,
                keymap: null_mut(),
                key_state: null_mut(),
                keymap_text: Vec::new(),
                frames: 0,
                allocations: 0,
                report_time: 0,
                session_id: String::new(),
                stats_path: std::env::var("NCU_PREVIEW_STATS").ok(),
            })
        });
        clipboard::Clipboard::connect_buttons(&core);
        unsafe {
            let mut c = core.borrow_mut();
            c.host = gdk_wayland_display_get_wl_display(
                gtk::prelude::WidgetExt::display(&window).to_glib_none().0,
            );
            c.host_registry = wl_display_get_registry(c.host);
            wl_registry_listen(c.host_registry, &c.host_events);
            wl_display_flush(c.host);
        }
        let weak = Rc::downgrade(&core);
        control_toggle.connect_clicked(move |_| {
            if let Some(core) = weak.upgrade() {
                let human = core.borrow().mode == 0;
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
                        c.toggle_down = false;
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
                if !c.toggle_down {
                    c.toggle_down = true;
                    if c.mode != 0 {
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
                    c.borrow_mut().toggle_down = false;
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
        (core.state == ConnectionState::Ready && core.output_width > 0 && core.output_height > 0)
            .then_some((core.output_width, core.output_height))
    }
    pub fn connect(&self, endpoint: &str, id: &str, node: &str) -> Result<(), String> {
        if endpoint.as_bytes().contains(&0) || endpoint.len() >= 108 {
            return Err("Invalid session preview socket path".into());
        }
        let mut c = self.core.borrow_mut();
        c.disconnect();
        c.session_id = id.into();
        c.device = Device::open(node);
        c.state = ConnectionState::Connecting;
        c.notify_change();
        c.deadline = glib::monotonic_time() + 3_000_000;
        let cancel = gio::Cancellable::new();
        c.cancel = Some(cancel.clone());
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
                        c.remote = wl_display_connect_to_fd(fd);
                        if c.remote.is_null() {
                            c.fail("Cannot connect to session preview socket");
                            return;
                        }
                        c.install_source();
                        c.registry = wl_display_get_registry(c.remote);
                        wl_registry_listen(c.registry, &c.events);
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
    fn flush(&mut self) {
        unsafe {
            if !self.remote.is_null()
                && wl_display_flush(self.remote) < 0
                && std::io::Error::last_os_error().kind() != std::io::ErrorKind::WouldBlock
            {
                self.fail("Session viewer disconnected");
            }
        }
    }
    fn install_source(&mut self) {
        let weak = self.weak.clone();
        let fd = unsafe { wl_display_get_fd(self.remote) };
        self.source = Some(glib::source::unix_fd_add_local(
            fd,
            glib::IOCondition::IN | glib::IOCondition::ERR | glib::IOCondition::HUP,
            move |_, condition| {
                let Some(core) = weak.upgrade() else {
                    return glib::ControlFlow::Break;
                };
                let mut c = core.borrow_mut();
                if condition.intersects(glib::IOCondition::ERR | glib::IOCondition::HUP)
                    || unsafe { wl_display_dispatch(c.remote) } < 0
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
        unsafe {
            self.setup_sync = wl_display_sync(self.remote);
            wl_callback_listen(self.setup_sync, &self.events);
        }
        self.flush();
    }
    fn poll(&mut self) {
        self.process_host_events();
        if self.state == ConnectionState::Connecting && glib::monotonic_time() > self.deadline {
            self.fail("The connection timed out. Try connecting again.");
        }
        if self.restore_deadline > 0 && glib::monotonic_time() > self.restore_deadline {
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
                &self.host_events,
                self.button_monitor,
                self.monitor_on_window,
            );
            let Some(event) = event else {
                break;
            };
            // Relative motion and native button boundaries share one Wayland
            // queue. GTK delivers its buttons later: never drain motion beyond
            // an as-yet-unhandled button, even when the timestamps are equal.
            unsafe {
                self.event(event);
            }
        }
    }
    fn events(&mut self) {
        let events = self.events.0.take();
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
        let human = self.mode == 0;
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
        if self.remote.is_null() || !self.state.active() {
            self.picture.set_cursor_from_name(Some("default"));
            return;
        }
        self.picture
            .set_cursor_from_name(Some(if self.armed { "none" } else { "default" }));
    }
    fn stats(&self) {
        let Some(path) = &self.stats_path else {
            return;
        };
        let point = self
            .picture
            .compute_point(&self.window, &gtk::graphene::Point::new(0., 0.))
            .unwrap_or(gtk::graphene::Point::new(0., 0.));
        let data = serde_json::json!({"session_id":self.session_id,"frames":self.frames,"allocations":self.allocations,"transport":if self.shown_gpu {"dmabuf"}else{"shm"},"width":self.shown_width,"height":self.shown_height,"mode":self.mode,"armed":self.armed,"time":glib::monotonic_time() as f64/1e6,"view":[point.x(),point.y(),self.picture.width(),self.picture.height()],"pointer_phase":self.pointer_phase,"nested_locked":self.nested_locked,"lock_changes":self.lock_changes,"lock_position":[self.lock_x,self.lock_y]});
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
        unsafe {
            self.release_control();
            self.picture.set_paintable(None::<&gdk::Texture>);
            self.generation += 1;
            if let Some(cancel) = self.cancel.take() {
                cancel.cancel();
            }
            if let Some(source) = self.source.take() {
                source.remove();
            }
            destroy(&mut self.setup_sync);
            self.clipboard.disconnect();
            if !self.frame.is_null() {
                zwlr_screencopy_frame_v1_destroy(self.frame);
                self.frame = null_mut();
            }
            if !self.params.is_null() {
                zwp_linux_buffer_params_v1_destroy(self.params);
                self.params = null_mut();
            }
            self.ticket.take();
            for slot in &mut self.slots {
                slot.retire();
            }
            self.slots = std::array::from_fn(|_| Slot::default());
            for p in [
                &mut self.pointer,
                &mut self.keyboard,
                &mut self.control,
                &mut self.capture,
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
                self.remote = null_mut();
            }
            self.events.0.borrow_mut().clear();
            self.host_events.0.borrow_mut().retain(|event| {
                matches!(
                    event,
                    Event::WlRegistryGlobal { .. } | Event::WlRegistryGlobalRemove { .. }
                )
            });
            self.session_id.clear();
            self.device = None;
            self.modifiers.clear();
            self.setup_phase = 0;
            self.deadline = 0;
            self.mode = 1;
            self.epoch = 0;
            self.first_frame = true;
            self.gpu_disabled = false;
            self.shown_width = 0;
            self.shown_height = 0;
            self.frames = 0;
            self.allocations = 0;
            self.lock_changes = 0;
            self.output_generation = 0;
            self.output_width = 0;
            self.output_height = 0;
            self.output_scale = 1;
            self.control_toggle.set_sensitive(false);
            self.status();
            self.stats();
        }
    }
}
impl Drop for Core {
    fn drop(&mut self) {
        self.state = ConnectionState::Disconnected;
        self.teardown();
        unsafe {
            destroy(&mut self.host_registry);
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
impl Core {
    unsafe fn event(&mut self, event: Event) {
        use Event::*;
        match event {
            WlRegistryGlobal {
                object,
                name,
                interface,
                version,
            } => {
                if object == self.host_registry {
                    match interface.as_str() {
                        "zwp_relative_pointer_manager_v1" => {
                            self.relative_manager = bind(
                                object,
                                name,
                                &raw const zwp_relative_pointer_manager_v1_interface,
                                1,
                            )
                        }
                        "zwp_pointer_constraints_v1" => {
                            self.constraints = bind(
                                object,
                                name,
                                &raw const zwp_pointer_constraints_v1_interface,
                                1,
                            )
                        }
                        _ => {}
                    }
                } else {
                    match interface.as_str() {
                        "wl_shm" => self.shm = bind(object, name, &raw const wl_shm_interface, 1),
                        "wl_seat" => {
                            self.seat = bind(object, name, &raw const wl_seat_interface, 1)
                        }
                        "ext_data_control_manager_v1" => {
                            self.clipboard.bind(object, name);
                        }
                        "zwlr_screencopy_manager_v1" if version >= 3 => {
                            self.capture = bind(
                                object,
                                name,
                                &raw const zwlr_screencopy_manager_v1_interface,
                                3,
                            )
                        }
                        "zwlr_virtual_pointer_manager_v1" => {
                            self.pointer_manager = bind(
                                object,
                                name,
                                &raw const zwlr_virtual_pointer_manager_v1_interface,
                                version.min(2),
                            )
                        }
                        "zwp_virtual_keyboard_manager_v1" => {
                            self.keyboard_manager = bind(
                                object,
                                name,
                                &raw const zwp_virtual_keyboard_manager_v1_interface,
                                1,
                            )
                        }
                        "wl_output" => {
                            if !self.output.is_null() {
                                self.fail("Exactly one session output is supported");
                                return;
                            }
                            self.output_id = name;
                            self.output =
                                bind(object, name, &raw const wl_output_interface, version.min(4));
                            wl_output_listen(self.output, &self.events);
                        }
                        "zwp_linux_dmabuf_v1" if version >= 3 => {
                            self.dmabuf =
                                bind(object, name, &raw const zwp_linux_dmabuf_v1_interface, 3);
                            zwp_linux_dmabuf_v1_listen(self.dmabuf, &self.events);
                        }
                        "ncu_control_v1" => {
                            if version < 4 {
                                self.fail("Rebuild labwc and start a fresh session for interactive preview");
                                return;
                            }
                            self.control = bind(
                                object,
                                name,
                                &raw const ncu_control_v1_interface,
                                version.min(6),
                            );
                            ncu_control_v1_listen(self.control, &self.events);
                        }
                        _ => {}
                    }
                }
            }
            WlRegistryGlobalRemove { object, name }
                if object == self.registry && name == self.output_id =>
            {
                self.fail("Session viewer disconnected")
            }
            WlCallbackDone { object, .. } if object == self.setup_sync => {
                destroy(&mut self.setup_sync);
                self.setup_phase += 1;
                if self.setup_phase == 1 {
                    self.setup_barrier();
                    return;
                }
                if [
                    self.shm,
                    self.seat,
                    self.output,
                    self.capture,
                    self.pointer_manager,
                    self.keyboard_manager,
                    self.control,
                ]
                .iter()
                .any(|p| p.is_null())
                {
                    self.fail(
                        "Missing session preview protocols. Rebuild and start a fresh session.",
                    );
                    return;
                }
                self.pointer = zwlr_virtual_pointer_manager_v1_create_virtual_pointer(
                    self.pointer_manager,
                    self.seat,
                );
                self.keyboard = zwp_virtual_keyboard_manager_v1_create_virtual_keyboard(
                    self.keyboard_manager,
                    self.seat,
                );
                self.clipboard.connect_device(self.seat, &self.events);
                self.state = ConnectionState::Ready;
                self.notify_change();
                self.resume_control();
                self.control_toggle.set_sensitive(true);
                self.status();
                self.flush();
            }
            WlCallbackDone { object, .. } if object == self.restore_sync => {
                self.cancel_restore();
                self.pointer_phase = 4;
                self.stats();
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
                if (self.output_width, self.output_height) != (width as u32, height as u32) {
                    self.output_width = width as u32;
                    self.output_height = height as u32;
                    self.output_generation += 1;
                    if self.state == ConnectionState::Ready {
                        self.notify_change();
                    }
                }
            }
            WlOutputScale { factor, .. } => self.output_scale = factor.max(1),
            ZwpLinuxDmabufV1Modifier {
                format,
                modifier_hi,
                modifier_lo,
                ..
            } => self
                .modifiers
                .push((format, ((modifier_hi as u64) << 32) | modifier_lo as u64)),
            NcuControlV1Role { preview: 0, .. } => {
                self.fail("Expected the session preview endpoint")
            }
            NcuControlV1State { mode, epoch, .. } => {
                self.mode = mode;
                self.epoch = epoch;
                self.clipboard_state_changed();
                self.armed = false;
                self.clear_input();
                self.arm_pending = false;
                self.resume_control();
                self.status();
                self.stats();
                self.flush();
            }
            NcuControlV1Armed {
                epoch, accepted, ..
            } => {
                self.armed = accepted != 0
                    && epoch == self.epoch
                    && self.mode == 0
                    && self.arm_pending
                    && self.input_focused();
                if epoch == self.epoch {
                    self.arm_pending = false;
                }
                if self.armed {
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
            } if self.armed && epoch == self.epoch => {
                self.lock_x = x as f64 / 256.;
                self.lock_y = y as f64 / 256.;
                self.lock_changes += 1;
                let was = self.nested_locked;
                self.nested_locked = locked != 0;
                if self.nested_locked && !was {
                    self.lock_pointer();
                } else if !self.nested_locked && was {
                    self.restore_pointer();
                }
                self.stats();
            }
            WlPointerEnter {
                object, surface, ..
            } if object == self.button_monitor => {
                self.monitor_on_window = self.window.surface().is_some_and(|window| {
                    gdk_wayland_surface_get_wl_surface(window.to_glib_none().0) == surface
                });
            }
            WlPointerLeave { object, .. } if object == self.button_monitor => {
                self.monitor_on_window = false;
            }
            ZwpLockedPointerV1Locked { object } if object == self.lock => {
                self.pointer_locked = true;
                self.pointer_phase = 2;
                self.stats();
            }
            ZwpLockedPointerV1Unlocked { object } if object == self.lock => self.release_control(),
            ZwpRelativePointerV1RelativeMotion {
                object,
                utime_hi,
                utime_lo,
                dx,
                dy,
                ..
            } if object == self.relative => {
                if !self.armed
                    || !self.have_position
                    || self.shown_width == 0
                    || self.shown_height == 0
                    || self.pointer_phase == 0
                {
                    return;
                }
                let scale = (self.picture.width() as f64 / self.shown_width as f64)
                    .min(self.picture.height() as f64 / self.shown_height as f64)
                    * self.output_scale as f64;
                if scale > 0. {
                    let time = ((((utime_hi as u64) << 32) | utime_lo as u64) / 1000) as u32;
                    zwlr_virtual_pointer_v1_motion(
                        self.pointer,
                        time,
                        fixed(dx as f64 / 256. / scale),
                        fixed(dy as f64 / 256. / scale),
                    );
                    zwlr_virtual_pointer_v1_frame(self.pointer);
                    self.flush();
                }
            }
            ZwlrScreencopyFrameV1Buffer {
                format,
                width,
                height,
                stride,
                ..
            } => {
                self.shm_format = format;
                self.shm_width = width;
                self.shm_height = height;
                self.shm_stride = stride;
            }
            ZwlrScreencopyFrameV1LinuxDmabuf {
                format,
                width,
                height,
                ..
            } => {
                self.gpu_format = format;
                self.gpu_width = width;
                self.gpu_height = height;
            }
            ZwlrScreencopyFrameV1Flags { flags, .. } => self.frame_flags = flags,
            ZwlrScreencopyFrameV1BufferDone { .. } => self.buffer_done(),
            ZwpLinuxBufferParamsV1Created { object, buffer } if object == self.params => {
                zwp_linux_buffer_params_v1_destroy(self.params);
                self.params = null_mut();
                if let Some(a) = self.slots[self.writing].allocation.as_mut() {
                    a.buffer = buffer;
                }
                self.copy_frame();
            }
            ZwpLinuxBufferParamsV1Failed { object } if object == self.params => {
                zwp_linux_buffer_params_v1_destroy(self.params);
                self.params = null_mut();
                self.slots[self.writing].clear();
                self.gpu_disabled = true;
                eprintln!("Compositor rejected DMA-BUF allocation; using shared memory");
                self.allocate_shm();
                self.copy_frame();
            }
            ZwlrScreencopyFrameV1Failed { .. } => {
                if self.slots[self.writing]
                    .allocation
                    .as_ref()
                    .is_some_and(|a| !a.bo.is_null())
                    && self.frame_generation == self.output_generation
                {
                    self.gpu_disabled = true;
                    eprintln!("GPU capture failed; using shared memory");
                }
                self.ticket.take();
                self.end_frame();
            }
            ZwlrScreencopyFrameV1Ready { .. } => self.frame_ready(),
            event => self.clipboard_event(event),
        }
    }
    fn tick(&mut self) {
        unsafe {
            if self.state == ConnectionState::Ready
                && self.frame.is_null()
                && self.params.is_null()
                && !self.output.is_null()
            {
                if let Some(i) = self.slots.iter().position(|s| !s.lease.busy()) {
                    self.writing = i;
                    self.frame_generation = self.output_generation;
                    self.shm_width = 0;
                    self.gpu_format = 0;
                    self.frame_flags = 0;
                    self.frame =
                        zwlr_screencopy_manager_v1_capture_output(self.capture, 1, self.output);
                    zwlr_screencopy_frame_v1_listen(self.frame, &self.events);
                    self.flush();
                }
            }
        }
    }
    unsafe fn allocate_shm(&mut self) {
        self.slots[self.writing].allocation = Allocation::shm(
            self.shm,
            self.shm_width,
            self.shm_height,
            self.shm_stride,
            self.shm_format,
        );
        if self.slots[self.writing].allocation.is_none() {
            self.fail("Unsupported preview buffer");
        } else {
            self.allocations += 1;
        }
    }
    unsafe fn buffer_done(&mut self) {
        let want_gpu = self.device.is_some()
            && !self.dmabuf.is_null()
            && self.gpu_format != 0
            && !self.force_shm
            && !self.gpu_disabled;
        let slot = &mut self.slots[self.writing];
        if slot.allocation.as_ref().is_some_and(|a| {
            a.bo.is_null() == want_gpu
                || a.width
                    != if want_gpu {
                        self.gpu_width
                    } else {
                        self.shm_width
                    }
                || a.height
                    != if want_gpu {
                        self.gpu_height
                    } else {
                        self.shm_height
                    }
                || a.format
                    != if want_gpu {
                        self.gpu_format
                    } else {
                        self.shm_format
                    }
                || (a.bo.is_null() && a.stride != self.shm_stride)
        }) {
            slot.clear();
        }
        if slot.allocation.is_none() {
            if want_gpu {
                let display = gtk::prelude::WidgetExt::display(&self.window);
                let formats = display.dmabuf_formats();
                let modifiers: Vec<_> = self
                    .modifiers
                    .iter()
                    .filter(|(f, m)| *f == self.gpu_format && formats.contains(*f, *m))
                    .map(|(_, m)| *m)
                    .take(256)
                    .collect();
                if let Some(a) = Allocation::gpu(
                    self.device.as_ref().unwrap().clone(),
                    self.gpu_width,
                    self.gpu_height,
                    self.gpu_format,
                    &modifiers,
                ) {
                    if a.gpu_texture(&display, None).is_some() {
                        self.params = zwp_linux_dmabuf_v1_create_params(self.dmabuf);
                        let modifier = gbm_bo_get_modifier(a.bo);
                        for (i, fd) in a.fds.iter().enumerate() {
                            zwp_linux_buffer_params_v1_add(
                                self.params,
                                fd.as_raw_fd(),
                                i as u32,
                                gbm_bo_get_offset(a.bo, i as i32),
                                gbm_bo_get_stride_for_plane(a.bo, i as i32),
                                (modifier >> 32) as u32,
                                modifier as u32,
                            );
                        }
                        zwp_linux_buffer_params_v1_listen(self.params, &self.events);
                        zwp_linux_buffer_params_v1_create(
                            self.params,
                            a.width as i32,
                            a.height as i32,
                            a.format,
                            0,
                        );
                        slot.allocation = Some(a);
                        self.allocations += 1;
                        self.flush();
                        return;
                    }
                }
                self.gpu_disabled = true;
                eprintln!("DMA-BUF unavailable; using shared memory");
            }
            self.allocate_shm();
        }
        self.copy_frame();
    }
    unsafe fn copy_frame(&mut self) {
        if !self.state.active() || self.frame.is_null() {
            return;
        }
        let slot = &self.slots[self.writing];
        let Some(a) = &slot.allocation else {
            return;
        };
        self.ticket = Some(slot.lease.acquire());
        if self.first_frame {
            zwlr_screencopy_frame_v1_copy(self.frame, a.buffer);
        } else {
            zwlr_screencopy_frame_v1_copy_with_damage(self.frame, a.buffer);
        }
        self.flush();
    }
    unsafe fn end_frame(&mut self) {
        if !self.frame.is_null() {
            zwlr_screencopy_frame_v1_destroy(self.frame);
            self.frame = null_mut();
        }
    }
    unsafe fn frame_ready(&mut self) {
        let slot = &self.slots[self.writing];
        let Some(a) = &slot.allocation else {
            self.end_frame();
            return;
        };
        let Some(ticket) = self.ticket.take() else {
            self.end_frame();
            return;
        };
        let texture = if !a.bo.is_null() {
            if self.frame_flags & 1 != 0 {
                drop(ticket);
                None
            } else {
                a.gpu_texture(
                    &gtk::prelude::WidgetExt::display(&self.window),
                    Some(ticket),
                )
            }
        } else {
            Some(a.memory_texture(ticket, self.frame_flags & 1 != 0))
        };
        if let Some(texture) = texture {
            self.picture.set_paintable(Some(&texture));
            self.shown_width = a.width;
            self.shown_height = a.height;
            self.shown_gpu = !a.bo.is_null();
            self.frames += 1;
            self.first_frame = false;
            self.status();
        } else {
            self.gpu_disabled = true;
        }
        self.end_frame();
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
            spin(&|| viewer.core.borrow().frames >= 6);
            assert_eq!(changes.borrow().last(), Some(&ConnectionState::Ready));
            assert!(changes.borrow().iter().all(ConnectionState::active));
            let (texture, leases, device) = {
                let c = viewer.core.borrow();
                assert_eq!(c.shown_gpu, !shm);
                let texture = c
                    .picture
                    .paintable()
                    .unwrap()
                    .downcast::<gdk::Texture>()
                    .unwrap();
                let leases: Vec<_> = c.slots.iter().map(|slot| slot.lease.clone()).collect();
                let device = if shm {
                    None
                } else {
                    c.device.as_ref().map(Rc::downgrade)
                };
                (texture, leases, device)
            };
            assert!(leases.iter().any(ownership::Lease::busy));
            viewer.disconnect();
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
            spin(&|| viewer.core.borrow().frames >= 3);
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
