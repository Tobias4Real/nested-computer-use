use crate::{
    broker::Broker,
    model::{self, Selection},
    viewer::Viewer,
    Mode, Options,
};
use adw::prelude::*;
use gtk::{gio, glib};
use serde_json::{json, Value};
use std::{
    cell::{Cell, RefCell},
    collections::BTreeMap,
    rc::Rc,
    time::Duration,
};

pub struct Shell {
    window: adw::ApplicationWindow,
    preview_title: Option<String>,
    viewer: Viewer,
    broker: Option<Broker>,
    selection: RefCell<Selection>,
    records: RefCell<BTreeMap<String, Value>>,
    rows: RefCell<BTreeMap<String, gtk::ListBoxRow>>,
    list: gtk::ListBox,
    stack: gtk::Stack,
    status: adw::StatusPage,
    toasts: adw::ToastOverlay,
    info: gtk::Button,
    details_dialog: adw::Window,
    details_text: gtk::Label,
    session_actions: gtk::Box,
    stop: gtk::Button,
    retry_connection: gtk::Button,
    configure_resolution: gtk::Button,
    resolution_dialog: adw::Window,
    resize: gtk::Button,
    width: gtk::SpinButton,
    height: gtk::SpinButton,
    refreshing: Cell<bool>,
    refresh_error: RefCell<Option<String>>,
    closed: Cell<bool>,
    failure: Cell<bool>,
    connected: Cell<bool>,
    ever_ready: Cell<bool>,
    updating: Cell<bool>,
    source: RefCell<Option<glib::SourceId>>,
    manifest_cancel: RefCell<Option<gio::Cancellable>>,
}
impl Shell {
    pub fn new(app: &adw::Application, options: &Options) -> Result<Rc<Self>, String> {
        let builder = gtk::Builder::from_string(include_str!("../resources/window.ui"));
        let window = adw::ApplicationWindow::builder()
            .application(app)
            .title("NCU Manager")
            .width_request(360)
            .height_request(360)
            .default_width(1100)
            .default_height(740)
            .build();
        let window_title: adw::WindowTitle = builder.object("window_title").unwrap();
        window
            .bind_property("title", &window_title, "title")
            .sync_create()
            .build();
        let toasts: adw::ToastOverlay = builder.object("toasts").unwrap();
        window.set_content(Some(&toasts));
        let split: adw::OverlaySplitView = builder.object("split").unwrap();
        let sidebar_toggle: gtk::ToggleButton = builder.object("sidebar_toggle").unwrap();
        sidebar_toggle.update_property(&[gtk::accessible::Property::Label("Show sessions")]);
        split
            .bind_property("show-sidebar", &sidebar_toggle, "active")
            .bidirectional()
            .sync_create()
            .build();
        let manager = matches!(options.mode, Mode::Manager(_));
        sidebar_toggle.set_visible(manager);
        if manager {
            let breakpoint = adw::Breakpoint::new(adw::BreakpointCondition::new_length(
                adw::BreakpointConditionLengthType::MaxWidth,
                760.0,
                adw::LengthUnit::Sp,
            ));
            breakpoint.add_setter(&split, "collapsed", Some(&true.to_value()));
            window.add_breakpoint(breakpoint);
            split.connect_collapsed_notify(|s| s.set_show_sidebar(!s.is_collapsed()));
        } else {
            split.set_collapsed(true);
            split.set_show_sidebar(false);
        }
        let viewer = Viewer::new(&window, options.shm, &toasts)?;
        let header: adw::HeaderBar = builder.object("header").unwrap();
        header.pack_end(&viewer.clipboard_get);
        header.pack_end(&viewer.clipboard_send);
        let controls: gtk::Box = builder.object("controls").unwrap();
        controls.set_visible(false);
        let compact = adw::Breakpoint::new(adw::BreakpointCondition::new_length(
            adw::BreakpointConditionLengthType::MaxWidth,
            600.0,
            adw::LengthUnit::Sp,
        ));
        compact.add_setter(
            &controls,
            "orientation",
            Some(&gtk::Orientation::Vertical.to_value()),
        );
        if manager {
            compact.add_setter(&split, "collapsed", Some(&true.to_value()));
        }
        window.add_breakpoint(compact);
        viewer.label.set_hexpand(true);
        viewer.label.set_wrap(true);
        controls.append(&viewer.label);

        let stack: gtk::Stack = builder.object("desktop").unwrap();
        stack.add_named(&viewer.picture, Some("desktop"));
        let status = adw::StatusPage::builder()
            .title("No session selected")
            .icon_name("computer-symbolic")
            .build();
        stack.add_named(&status, Some("status"));
        stack.set_visible_child_name("status");
        let stop = gtk::Button::new();
        let stop_content = gtk::Box::new(gtk::Orientation::Horizontal, 6);
        stop_content.append(&gtk::Label::new(Some("End session")));
        stop_content.append(&gtk::Image::from_icon_name("media-playback-stop-symbolic"));
        stop.set_child(Some(&stop_content));
        stop.update_property(&[gtk::accessible::Property::Label("End session")]);
        stop.set_visible(manager);
        stop.add_css_class("destructive-action");
        stop.set_tooltip_text(Some(
            "Terminates this desktop and all its launched applications",
        ));
        let retry_connection = gtk::Button::with_label("Retry connection");
        retry_connection.set_halign(gtk::Align::Center);
        retry_connection.add_css_class("pill");
        retry_connection.add_css_class("suggested-action");
        retry_connection.set_visible(false);
        status.set_child(Some(&retry_connection));
        let info = gtk::Button::with_label("Info");
        info.set_halign(gtk::Align::Start);
        let details = gtk::Builder::from_string(include_str!("../resources/details.ui"));
        let details_dialog: adw::Window = details.object("details_dialog").unwrap();
        details_dialog.set_transient_for(Some(&window));
        details_dialog.set_destroy_with_parent(true);
        let configure_resolution = gtk::Button::with_label("Resolution");
        configure_resolution.set_halign(gtk::Align::Start);
        let resolution = gtk::Builder::from_string(include_str!("../resources/resolution.ui"));
        let resolution_dialog: adw::Window = resolution.object("resolution_dialog").unwrap();
        resolution_dialog.set_transient_for(Some(&window));
        resolution_dialog.set_destroy_with_parent(true);
        let resize: gtk::Button = resolution.object("resize").unwrap();
        let width: gtk::SpinButton = resolution.object("width").unwrap();
        let height: gtk::SpinButton = resolution.object("height").unwrap();
        let cancel: gtk::Button = resolution.object("cancel").unwrap();
        let dialog = resolution_dialog.downgrade();
        cancel.connect_clicked(move |_| {
            if let Some(dialog) = dialog.upgrade() {
                dialog.close();
            }
        });
        for dialog_window in [&resolution_dialog, &details_dialog] {
            let keys = gtk::EventControllerKey::new();
            let dialog = dialog_window.downgrade();
            keys.connect_key_pressed(move |_, key, _, _| {
                if key == gtk::gdk::Key::Escape {
                    if let Some(dialog) = dialog.upgrade() {
                        dialog.close();
                    }
                    return glib::Propagation::Stop;
                }
                glib::Propagation::Proceed
            });
            dialog_window.add_controller(keys);
        }
        width.update_property(&[gtk::accessible::Property::Label("Desktop width")]);
        height.update_property(&[gtk::accessible::Property::Label("Desktop height")]);
        let actions: gtk::Box = builder.object("options").unwrap();
        actions.append(&info);
        actions.append(&configure_resolution);
        actions.set_visible(manager);
        let ownership: gtk::Box = builder.object("ownership").unwrap();
        ownership.set_spacing(8);
        ownership.append(&viewer.control);
        ownership.append(&stop);
        let session_actions: gtk::Box = builder.object("session_actions").unwrap();
        session_actions.set_visible(!manager);
        let this = Rc::new(Self {
            window,
            preview_title: match &options.mode {
                Mode::Preview { id, .. } => Some(id.clone()),
                Mode::Manager(_) => None,
            },
            viewer,
            broker: match &options.mode {
                Mode::Manager(cli) => Some(Broker::new(cli.clone())),
                _ => None,
            },
            selection: RefCell::default(),
            records: RefCell::default(),
            rows: RefCell::default(),
            list: builder.object("sessions").unwrap(),
            stack,
            status,
            toasts,
            info,
            details_dialog,
            details_text: details.object("details_text").unwrap(),
            session_actions,
            stop,
            retry_connection,
            configure_resolution,
            resolution_dialog,
            resize,
            width,
            height,
            refreshing: Cell::new(false),
            refresh_error: RefCell::default(),
            closed: Cell::new(false),
            failure: Cell::new(false),
            connected: Cell::new(false),
            ever_ready: Cell::new(false),
            updating: Cell::new(false),
            source: RefCell::default(),
            manifest_cancel: RefCell::default(),
        });
        let weak = Rc::downgrade(&this);
        this.window.connect_close_request(move |_| {
            if let Some(this) = weak.upgrade() {
                this.close();
            }
            glib::Propagation::Proceed
        });
        let weak = Rc::downgrade(&this);
        this.list.connect_row_selected(move |_, row| {
            let Some(this) = weak.upgrade() else {
                return;
            };
            if this.updating.get() {
                return;
            }
            let id = row.and_then(|r| {
                this.rows
                    .borrow()
                    .iter()
                    .find(|(_, v)| *v == r)
                    .map(|(k, _)| k.clone())
            });
            this.selection.borrow_mut().select(id);
            this.connect_selected();
            this.update_selection();
        });
        let weak = Rc::downgrade(&this);
        this.list.connect_row_activated(move |_, row| {
            if let Some(this) = weak.upgrade() {
                let id = this
                    .rows
                    .borrow()
                    .iter()
                    .find(|(_, v)| *v == row)
                    .map(|(k, _)| k.clone());
                if let Some(id) = id {
                    this.operation(json!({"op":"attention_clear","session_id":id}));
                }
            }
        });
        let weak = Rc::downgrade(&this);
        this.retry_connection.connect_clicked(move |_| {
            if let Some(this) = weak.upgrade() {
                this.connect_selected();
            }
        });
        let weak = Rc::downgrade(&this);
        this.stop.connect_clicked(move |_| {
            if let Some(this) = weak.upgrade() {
                let id = this.selection.borrow().id.clone();
                if let Some(id) = id {
                    this.operation(json!({"op":"stop_session","session_id":id}));
                }
            }
        });
        let weak = Rc::downgrade(&this);
        this.info.connect_clicked(move |_| {
            if let Some(this) = weak.upgrade() {
                this.details_dialog.present();
            }
        });
        let weak = Rc::downgrade(&this);
        this.configure_resolution.connect_clicked(move |_| {
            if let Some(this) = weak.upgrade() {
                if let Some((width, height)) = this.viewer.desktop_size() {
                    this.width.set_value(width as f64);
                    this.height.set_value(height as f64);
                }
                this.resolution_dialog.present();
                this.width.grab_focus();
            }
        });
        let weak = Rc::downgrade(&this);
        this.resize.connect_clicked(move |_| {
            if let Some(this) = weak.upgrade() {
                let id = this.selection.borrow().id.clone();
                this.width.update();
                this.height.update();
                if let Some(id) = id { this.operation(json!({"op":"route","session_id":id,"payload":{"op":"resize","width":this.width.value_as_int(),"height":this.height.value_as_int()}})); }
                this.resolution_dialog.close();
            }
        });
        for dialog in [&this.resolution_dialog, &this.details_dialog] {
            let weak = Rc::downgrade(&this);
            dialog.connect_unmap(move |_| {
                let weak = weak.clone();
                // Let GTK finish hiding the dialog before choosing the parent
                // window's focus. Activation then resumes human input normally.
                glib::idle_add_local_once(move || {
                    if let Some(this) = weak.upgrade() {
                        if !this.closed.get()
                            && this.viewer.ready()
                            && !this.resolution_dialog.is_visible()
                            && !this.details_dialog.is_visible()
                        {
                            this.viewer.focus_desktop();
                        }
                    }
                });
            });
        }
        if manager {
            this.update_selection();
            this.refresh();
        } else if let Mode::Preview { endpoint, id, node } = &options.mode {
            this.viewer.connect(endpoint, id, node)?;
            this.connected.set(true);
            this.status.set_title("Connecting…");
        }
        let weak = Rc::downgrade(&this);
        let mut ticks = 0;
        this.source.replace(Some(glib::timeout_add_local(
            Duration::from_millis(100),
            move || {
                let Some(this) = weak.upgrade() else {
                    return glib::ControlFlow::Break;
                };
                if this.closed.get() {
                    return glib::ControlFlow::Break;
                }
                ticks += 1;
                if ticks % 10 == 0 && this.broker.is_some() {
                    this.refresh();
                }
                let ready = this.viewer.ready();
                if this.connected.get() {
                    if ready {
                        this.ever_ready.set(true);
                        this.retry_connection.set_visible(false);
                        this.viewer.label.set_visible(true);
                        // Keep picture mapped during initial capture (its frame
                        // clock schedules capture); reveal it as soon as ready.
                        if this.stack.visible_child_name().as_deref() != Some("desktop") {
                            this.stack.set_visible_child_name("desktop");
                            // Focus once when the selected desktop becomes usable.
                            // Human ownership resumes input; agent ownership stays
                            // observational. Refreshes must not steal focus back.
                            this.viewer.focus_desktop();
                        }
                    } else if this.viewer.label.text() != "Connecting…" {
                        this.viewer.label.set_visible(false);
                        this.retry_connection.set_visible(
                            this.broker.is_some() && model::viewable(&this.selected()),
                        );
                        this.status.set_title("Viewer unavailable");
                        this.status.set_description(Some(&this.viewer.label.text()));
                        this.stack.set_visible_child_name("status");
                        if this.broker.is_none() {
                            eprintln!("{}", this.viewer.label.text());
                            this.failure.set(!this.ever_ready.get());
                            this.window.close();
                        }
                    }
                }
                this.update_title();
                glib::ControlFlow::Continue
            },
        )));
        if options.fullscreen {
            this.window.fullscreen();
        }
        this.window.present();
        if options.minimized {
            this.window.minimize();
        }
        Ok(this)
    }
    pub fn failed(&self) -> bool {
        self.failure.get()
    }
    fn close(&self) {
        if self.closed.replace(true) {
            return;
        }
        if let Some(source) = self.source.borrow_mut().take() {
            source.remove();
        }
        if let Some(broker) = &self.broker {
            broker.close();
        }
        if let Some(cancel) = self.manifest_cancel.borrow_mut().take() {
            cancel.cancel();
        }
        self.viewer.disconnect();
    }
    fn operation(self: &Rc<Self>, payload: Value) {
        let weak = Rc::downgrade(self);
        self.broker.as_ref().unwrap().call(payload, move |result| {
            if let Some(this) = weak.upgrade() {
                if let Err(error) = result {
                    this.toasts.add_toast(adw::Toast::new(&error));
                }
                this.refresh();
            }
        });
    }
    fn refresh(self: &Rc<Self>) {
        if self.closed.get() || self.refreshing.replace(true) {
            return;
        }
        let weak = Rc::downgrade(self);
        self.broker.as_ref().unwrap().call(
            json!({"op":"call","name":"list_sessions","arguments":{}}),
            move |result| {
                let Some(this) = weak.upgrade() else {
                    return;
                };
                this.refreshing.set(false);
                match result {
                    Ok(reply) => {
                        if let Some(sessions) = reply["structuredContent"]["sessions"].as_array() {
                            this.refresh_error.borrow_mut().take();
                            this.populate(sessions);
                        } else {
                            this.report_refresh_error("Invalid session list response");
                        }
                    }
                    Err(error) => this.report_refresh_error(&error),
                }
            },
        );
    }
    fn report_refresh_error(&self, error: &str) {
        // Refresh runs every second; report an ongoing failure only once.
        let mut previous = self.refresh_error.borrow_mut();
        if previous.as_deref() != Some(error) {
            self.toasts.add_toast(adw::Toast::new(error));
            *previous = Some(error.into());
        }
    }
    fn populate(&self, sessions: &[Value]) {
        self.updating.set(true);
        let mut records = BTreeMap::new();
        for session in sessions {
            let id = model::text(session, "session_id");
            if id.is_empty() {
                continue;
            }
            if model::terminal(session) {
                if self
                    .rows
                    .borrow_mut()
                    .remove(id)
                    .map(|row| self.list.remove(&row))
                    .is_some()
                {
                    let suffix = if model::text(session, "stopped_by") == "agent" {
                        " (by agent)"
                    } else {
                        ""
                    };
                    self.toasts.add_toast(adw::Toast::new(&format!(
                        "Session {} stopped{suffix}",
                        model::text(session, "name")
                    )));
                }
            } else {
                let row = self
                    .rows
                    .borrow_mut()
                    .entry(id.into())
                    .or_insert_with(|| {
                        let row = gtk::ListBoxRow::new();
                        self.list.append(&row);
                        row
                    })
                    .clone();
                let content = gtk::Box::new(gtk::Orientation::Vertical, 4);
                let state_style = if model::text(session, "state") == "failed" {
                    "error"
                } else if !session["attention"].is_null() {
                    "warning"
                } else {
                    "dim-label"
                };
                for (value, class) in [
                    (model::text(session, "name"), "heading"),
                    (model::state(session), state_style),
                ] {
                    let label = gtk::Label::new(Some(value));
                    label.set_xalign(0.0);
                    label.set_ellipsize(gtk::pango::EllipsizeMode::End);
                    label.add_css_class(class);
                    content.append(&label);
                }
                content.set_margin_top(8);
                content.set_margin_bottom(8);
                content.set_margin_start(12);
                content.set_margin_end(12);
                row.set_child(Some(&content));
            }
            records.insert(id.to_string(), session.clone());
        }
        self.rows.borrow_mut().retain(|id, row| {
            if records.contains_key(id) {
                true
            } else {
                self.list.remove(row);
                false
            }
        });
        self.records.replace(records);
        self.updating.set(false);
        self.update_selection();
    }
    fn selected(&self) -> Value {
        self.selection
            .borrow()
            .id
            .as_ref()
            .and_then(|id| self.records.borrow().get(id).cloned())
            .unwrap_or(Value::Null)
    }
    fn update_selection(&self) {
        let session = self.selected();
        self.session_actions.set_visible(!session.is_null());
        let active = !session.is_null() && !model::terminal(&session);
        self.stop.set_visible(active);
        self.viewer.control.set_visible(active);
        self.configure_resolution.set_visible(active);
        let running = model::text(&session, "state") == "running";
        self.stop
            .set_sensitive(running || model::text(&session, "state") == "failed");
        self.retry_connection
            .set_sensitive(model::viewable(&session));
        for widget in [
            self.configure_resolution.upcast_ref::<gtk::Widget>(),
            self.resize.upcast_ref(),
            self.width.upcast_ref(),
            self.height.upcast_ref(),
        ] {
            widget.set_sensitive(running);
        }
        if !running {
            self.resolution_dialog.close();
        }
        self.info.set_sensitive(!session.is_null());
        if session.is_null() {
            self.details_dialog.close();
        }
        self.viewer.label.set_visible(self.viewer.ready());
        let mut lines = Vec::new();
        for (key, label) in [
            ("name", "Name"),
            ("state", "State"),
            ("mode", "Control"),
            ("owner", "Owner"),
            ("task", "Task"),
            ("error", "Last diagnostic"),
        ] {
            let value = model::text(&session, key);
            if !value.is_empty() {
                lines.push(format!("{label}: {value}"));
            }
        }
        if let Some(windows) = session["windows"].as_array() {
            let names: Vec<_> = windows
                .iter()
                .map(|w| model::text(w, "title"))
                .filter(|s| !s.is_empty())
                .collect();
            if !names.is_empty() {
                lines.push(format!("Windows: {}", names.join(", ")));
            }
        }
        if let Some(apps) = session["applications"]["applications"].as_array() {
            let names: Vec<_> = apps
                .iter()
                .filter(|a| a["returncode"].is_null())
                .filter_map(|a| a["argv"][0].as_str())
                .collect();
            if !names.is_empty() {
                lines.push(format!("Applications: {}", names.join(", ")));
            }
        }
        let attention = model::text(&session["attention"], "message");
        if !attention.is_empty() {
            lines.push(format!("Attention: {attention}"));
        }
        self.details_text.set_text(&lines.join("\n"));
        if !model::viewable(&session) {
            self.retry_connection.set_visible(false);
            self.viewer.disconnect();
            self.connected.set(false);
            self.status.set_title(if session.is_null() {
                "No session selected"
            } else if model::terminal(&session) {
                "Session stopped"
            } else {
                "Session unavailable"
            });
            self.viewer.label.set_text(&self.status.title());
            self.status.set_description(None);
            self.stack.set_visible_child_name("status");
        }
        self.update_title();
    }
    fn update_title(&self) {
        let session = self.selected();
        let name = if session.is_null() {
            self.preview_title.as_deref().unwrap_or("")
        } else {
            let name = model::text(&session, "name");
            if name.is_empty() {
                model::text(&session, "session_id")
            } else {
                name
            }
        };
        let title = if name.is_empty() {
            "NCU Manager".to_string()
        } else if let Some((width, height)) = self.viewer.desktop_size() {
            format!("NCU Manager - {name} ({width}x{height})")
        } else {
            format!("NCU Manager - {name}")
        };
        if self.window.title().as_deref() != Some(title.as_str()) {
            self.window.set_title(Some(&title));
        }
    }
    fn connect_selected(self: &Rc<Self>) {
        self.details_dialog.close();
        self.retry_connection.set_visible(false);
        self.viewer.label.set_visible(false);
        self.resolution_dialog.close();
        if let Some(cancel) = self.manifest_cancel.borrow_mut().take() {
            cancel.cancel();
        }
        self.viewer.disconnect();
        self.connected.set(false);
        let session = self.selected();
        if !model::viewable(&session) {
            return;
        }
        let id = model::text(&session, "session_id").to_string();
        // Retrying also advances the generation, invalidating an older read
        // of the same manifest. Selection alone is insufficient for retries.
        self.selection.borrow_mut().select(Some(id.clone()));
        let ticket = self.selection.borrow().ticket();
        let cancel = gio::Cancellable::new();
        self.manifest_cancel.replace(Some(cancel.clone()));
        self.status.set_title("Connecting…");
        self.status.set_description(None);
        self.stack.set_visible_child_name("status");
        let weak = Rc::downgrade(self);
        gio::File::for_path(model::text(&session, "manifest")).load_contents_async(
            Some(&cancel),
            move |result| {
                let Some(this) = weak.upgrade() else {
                    return;
                };
                if this.closed.get() || !this.selection.borrow().accepts(&ticket) {
                    return;
                }
                this.manifest_cancel.borrow_mut().take();
                if !model::viewable(&this.selected()) {
                    return;
                }
                let result = result
                    .map_err(|e| e.to_string())
                    .and_then(|(bytes, _)| {
                        serde_json::from_slice::<Value>(&bytes).map_err(|e| e.to_string())
                    })
                    .and_then(|manifest| {
                        let endpoint = model::text(&manifest, "preview_socket");
                        if endpoint.is_empty()
                            || std::path::Path::new(endpoint).parent()
                                != Some(std::path::Path::new(model::text(&manifest, "runtime")))
                        {
                            return Err("Invalid session preview endpoint".into());
                        }
                        this.viewer
                            .connect(endpoint, &id, model::text(&manifest, "render_node"))
                    });
                match result {
                    Ok(()) => {
                        this.connected.set(true);
                    }
                    Err(error) => {
                        this.status.set_title("Viewer unavailable");
                        this.status.set_description(Some(&error));
                        this.retry_connection.set_visible(true);
                    }
                }
            },
        );
    }
}
impl Drop for Shell {
    fn drop(&mut self) {
        self.close();
    }
}
