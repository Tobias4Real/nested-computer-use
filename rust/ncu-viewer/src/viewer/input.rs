use super::*;
impl Core {
    pub(super) unsafe fn host_event(&mut self, event: Event) {
        use Event::*;
        match event {
            WlRegistryGlobal {
                object,
                name,
                interface,
                ..
            } => match interface.as_str() {
                "zwp_relative_pointer_manager_v1" => {
                    self.host.relative_manager = bind(
                        object,
                        name,
                        &raw const zwp_relative_pointer_manager_v1_interface,
                        1,
                    )
                }
                "zwp_pointer_constraints_v1" => {
                    self.host.constraints = bind(
                        object,
                        name,
                        &raw const zwp_pointer_constraints_v1_interface,
                        1,
                    )
                }
                _ => {}
            },
            WlCallbackDone { object, .. } if object == self.host.restore_sync => {
                self.cancel_restore();
                self.manual.pointer_phase = 4;
                self.stats();
            }
            WlPointerEnter {
                object, surface, ..
            } if object == self.host.button_monitor => {
                self.host.monitor_on_window = self.window.surface().is_some_and(|window| {
                    gdk_wayland_surface_get_wl_surface(window.to_glib_none().0) == surface
                });
            }
            WlPointerLeave { object, .. } if object == self.host.button_monitor => {
                self.host.monitor_on_window = false;
            }
            ZwpLockedPointerV1Locked { object } if object == self.host.lock => {
                self.host.pointer_locked = true;
                self.manual.pointer_phase = 2;
                self.stats();
            }
            ZwpLockedPointerV1Unlocked { object } if object == self.host.lock => {
                self.release_control()
            }
            ZwpRelativePointerV1RelativeMotion {
                object,
                utime_hi,
                utime_lo,
                dx,
                dy,
                ..
            } if object == self.host.relative => {
                if !self.manual.armed
                    || !self.manual.have_position
                    || self.capture.shown_width == 0
                    || self.capture.shown_height == 0
                    || self.manual.pointer_phase == 0
                {
                    return;
                }
                let scale = (self.picture.width() as f64 / self.capture.shown_width as f64)
                    .min(self.picture.height() as f64 / self.capture.shown_height as f64)
                    * self.capture.output_scale as f64;
                if scale > 0. {
                    let time = ((((utime_hi as u64) << 32) | utime_lo as u64) / 1000) as u32;
                    zwlr_virtual_pointer_v1_motion(
                        self.session().pointer,
                        time,
                        fixed(dx as f64 / 256. / scale),
                        fixed(dy as f64 / 256. / scale),
                    );
                    zwlr_virtual_pointer_v1_frame(self.session().pointer);
                    self.flush();
                }
            }
            _ => {}
        }
    }

    pub(super) fn cancel_restore(&mut self) {
        unsafe {
            destroy(&mut self.host.restore_sync);
        }
        self.host.restore_deadline = 0;
    }
    fn unlock_pointer(&mut self) {
        unsafe {
            if !self.host.lock.is_null() {
                zwp_locked_pointer_v1_destroy(self.host.lock);
                self.host.lock = null_mut();
            }
        }
        self.host.pointer_locked = false;
    }
    pub(super) fn clear_input(&mut self) {
        self.cancel_restore();
        self.unlock_pointer();
        unsafe {
            if !self.host.relative.is_null() {
                zwp_relative_pointer_v1_destroy(self.host.relative);
                self.host.relative = null_mut();
            }
            if !self.host.key_state.is_null() {
                xkb_state_unref(self.host.key_state);
            }
            self.host.key_state = if self.host.keymap.is_null() {
                null_mut()
            } else {
                xkb_state_new(self.host.keymap)
            };
        }
        unsafe {
            if !self.host.button_monitor.is_null() {
                if wl_proxy_get_version(self.host.button_monitor) >= 3 {
                    wl_pointer_release(self.host.button_monitor);
                    self.host.button_monitor = null_mut();
                } else {
                    destroy(&mut self.host.button_monitor);
                }
            }
        }
        self.host.monitor_on_window = false;
        // Ownership changes invalidate both motion and its button boundaries.
        self.host.events.0.borrow_mut().retain(|event| {
            matches!(
                event,
                Event::WlRegistryGlobal { .. } | Event::WlRegistryGlobalRemove { .. }
            )
        });
        self.manual.nested_locked = false;
        self.manual.pointer_phase = 0;
        self.manual.keys.fill(false);
        self.manual.buttons = 0;
        self.manual.have_position = false;
    }
    pub(super) fn release_control(&mut self) {
        // A focus loss must also revoke an arm whose reply is still in flight.
        unsafe {
            if (self.manual.armed || self.manual.arm_pending) && !self.session().control.is_null() {
                ncu_control_v1_disarm(self.session().control);
            }
        }
        self.manual.armed = false;
        self.manual.arm_pending = false;
        self.clear_input();
        self.status();
        self.stats();
        self.flush();
    }
    pub(super) fn input_focused(&self) -> bool {
        self.window.is_active() && self.picture.has_focus()
    }
    pub(super) fn resume_control(&mut self) {
        if self.state == ConnectionState::Ready
            && self.manual.mode == 0
            && !self.manual.armed
            && !self.manual.arm_pending
            && self.input_focused()
        {
            self.manual.arm_pending = true;
            unsafe {
                ncu_control_v1_arm(self.session().control, self.manual.epoch);
            }
            self.flush();
        }
    }
    pub(super) fn take_control(&mut self) {
        if self.state == ConnectionState::Ready {
            unsafe {
                ncu_control_v1_set_mode(self.session().control, 0);
            }
            self.flush();
        }
    }
    pub(super) fn return_control(&mut self) {
        if self.state == ConnectionState::Ready {
            self.release_control();
            unsafe {
                ncu_control_v1_set_mode(self.session().control, 1);
                self.clipboard_return();
            }
            self.flush();
        }
    }
    unsafe fn refresh_keymap(&mut self) -> bool {
        let Some(device) = gtk::prelude::WidgetExt::display(&self.window)
            .default_seat()
            .and_then(|s| s.keyboard())
        else {
            return false;
        };
        let next = gdk_wayland_device_get_xkb_keymap(device.to_glib_none().0);
        if next.is_null() {
            return false;
        }
        if next == self.host.keymap {
            return true;
        }
        let text = xkb_keymap_get_as_string(next, 1);
        if text.is_null() {
            return false;
        }
        let bytes = CStr::from_ptr(text).to_bytes_with_nul().to_vec();
        free(text.cast());
        if bytes == self.host.keymap_text {
            return true;
        }
        if !self.host.keymap.is_null() {
            if self.manual.armed {
                self.release_control();
            }
            xkb_keymap_unref(self.host.keymap);
        }
        self.host.keymap = xkb_keymap_ref(next);
        self.host.keymap_text = bytes;
        self.clear_input();
        true
    }
    pub(super) unsafe fn send_keymap(&mut self) {
        if !self.refresh_keymap() || !self.manual.armed {
            return;
        }
        let fd = memfd_create(c"ncu-preview-keymap".as_ptr(), 1);
        if fd < 0 {
            self.fail("Keyboard map allocation failed");
            return;
        }
        let mut fd = File::from_raw_fd(fd);
        if fd.write_all(&self.host.keymap_text).is_err() {
            self.fail("Keyboard map allocation failed");
            return;
        }
        zwp_virtual_keyboard_v1_keymap(
            self.session().keyboard,
            1,
            fd.as_raw_fd(),
            self.host.keymap_text.len() as u32,
        );
    }
    fn map_point(&self, x: f64, y: f64) -> Option<(f64, f64, bool)> {
        let (px, py) = map_point(
            x,
            y,
            self.picture.width() as f64,
            self.picture.height() as f64,
            self.capture.shown_width,
            self.capture.shown_height,
        )?;
        Some((
            px,
            py,
            px >= 0.
                && py >= 0.
                && px < self.capture.shown_width as f64
                && py < self.capture.shown_height as f64,
        ))
    }
    pub(super) fn pointer_leave(&mut self) {
        if self.manual.nested_locked || self.manual.buttons != 0 {
            return;
        }
        self.cancel_restore();
        self.manual.pointer_phase = 0;
        self.manual.have_position = false;
    }
    unsafe fn pointer_position(&mut self, x: f64, y: f64, time: u32) {
        let Some((px, py, inside)) = self.map_point(x, y) else {
            return;
        };
        if !self.manual.armed {
            return;
        }
        if !inside && self.manual.buttons == 0 && !self.manual.nested_locked {
            self.pointer_leave();
            return;
        }
        if self.manual.pointer_phase != 0 && !self.host.relative.is_null() {
            self.manual.last_x = px;
            self.manual.last_y = py;
            self.manual.have_position = true;
            return;
        }
        if (self.manual.buttons != 0 || self.manual.pointer_phase != 0) && self.manual.have_position
        {
            zwlr_virtual_pointer_v1_motion(
                self.session().pointer,
                time,
                fixed((px - self.manual.last_x) / self.capture.output_scale as f64),
                fixed((py - self.manual.last_y) / self.capture.output_scale as f64),
            );
        } else if inside {
            zwlr_virtual_pointer_v1_motion_absolute(
                self.session().pointer,
                time,
                px as u32,
                py as u32,
                self.capture.shown_width,
                self.capture.shown_height,
            );
        }
        self.manual.last_x = px;
        self.manual.last_y = py;
        self.manual.have_position = true;
        zwlr_virtual_pointer_v1_frame(self.session().pointer);
    }
    unsafe fn host_pointer(&self) -> *mut Proxy {
        gtk::prelude::WidgetExt::display(&self.window)
            .default_seat()
            .and_then(|s| s.pointer())
            .map_or(null_mut(), |d| {
                gdk_wayland_device_get_wl_pointer(d.to_glib_none().0)
            })
    }
    pub(super) unsafe fn ensure_relative(&mut self) {
        if self.host.button_monitor.is_null() {
            if let Some(device) = gtk::prelude::WidgetExt::display(&self.window)
                .default_seat()
                .and_then(|seat| seat.pointer())
            {
                let seat = gdk_wayland_device_get_wl_seat(device.to_glib_none().0);
                if !seat.is_null() {
                    self.host.button_monitor = wl_seat_get_pointer(seat);
                    wl_pointer_listen(self.host.button_monitor, &self.host.events);
                }
            }
        }
        let p = self.host_pointer();
        if self.host.relative.is_null() && !self.host.relative_manager.is_null() && !p.is_null() {
            self.host.relative =
                zwp_relative_pointer_manager_v1_get_relative_pointer(self.host.relative_manager, p);
            zwp_relative_pointer_v1_listen(self.host.relative, &self.host.events);
        }
    }
    pub(super) unsafe fn lock_pointer(&mut self) {
        self.cancel_restore();
        self.manual.pointer_phase = 1;
        if !self.host.lock.is_null()
            || self.host.constraints.is_null()
            || self.host.relative_manager.is_null()
        {
            return;
        }
        let Some(surface) = self.window.surface() else {
            return;
        };
        let p = self.host_pointer();
        if p.is_null() {
            return;
        }
        self.ensure_relative();
        self.host.lock = zwp_pointer_constraints_v1_lock_pointer(
            self.host.constraints,
            gdk_wayland_surface_get_wl_surface(surface.to_glib_none().0),
            p,
            null_mut(),
            1,
        );
        zwp_locked_pointer_v1_listen(self.host.lock, &self.host.events);
        wl_display_flush(self.host.display);
    }
    pub(super) unsafe fn restore_pointer(&mut self) {
        self.cancel_restore();
        self.manual.pointer_phase = 3;
        if !self.host.lock.is_null()
            && self.host.pointer_locked
            && self.capture.shown_width > 0
            && self.capture.shown_height > 0
        {
            if let Some(surface) = self.window.surface() {
                let w = self.picture.width() as f64;
                let h = self.picture.height() as f64;
                let scale =
                    (w / self.capture.shown_width as f64).min(h / self.capture.shown_height as f64);
                let local = gtk::graphene::Point::new(
                    ((w - self.capture.shown_width as f64 * scale) / 2.
                        + self.manual.lock_x * scale) as f32,
                    ((h - self.capture.shown_height as f64 * scale) / 2.
                        + self.manual.lock_y * scale) as f32,
                );
                if let Some(position) = self.picture.compute_point(&self.window, &local) {
                    zwp_locked_pointer_v1_set_cursor_position_hint(
                        self.host.lock,
                        fixed(position.x() as f64),
                        fixed(position.y() as f64),
                    );
                    wl_surface_commit(gdk_wayland_surface_get_wl_surface(surface.to_glib_none().0));
                }
            }
        }
        self.unlock_pointer();
        self.host.restore_sync = wl_display_sync(self.host.display);
        wl_callback_listen(self.host.restore_sync, &self.host.events);
        self.host.restore_deadline = glib::monotonic_time() + 1_000_000;
        wl_display_flush(self.host.display);
    }
    pub(super) fn outside_picture_button(&mut self, event: &gdk::Event) {
        if event.downcast_ref::<gdk::ButtonEvent>().is_none() {
            return;
        }
        let on_picture = event.position().is_some_and(|(x, y)| {
            self.window
                .pick(x, y, gtk::PickFlags::DEFAULT)
                .is_some_and(|widget| widget == self.picture || widget.is_ancestor(&self.picture))
        });
        // GTK's implicit grab keeps image drags targeted at the picture even
        // when their coordinates leave it. Let its controller handle them.
        if on_picture || self.manual.buttons != 0 {
            return;
        }
        self.process_host_events();
        consume_button(
            &self.host.events,
            self.host.button_monitor,
            event.time(),
            event.event_type() == gdk::EventType::ButtonPress,
        );
    }
    pub(super) fn input(&mut self, event: &gdk::Event) -> glib::Propagation {
        self.process_host_events();
        if event.downcast_ref::<gdk::ButtonEvent>().is_some() {
            consume_button(
                &self.host.events,
                self.host.button_monitor,
                event.time(),
                event.event_type() == gdk::EventType::ButtonPress,
            );
        }
        unsafe {
            use glib::Propagation::{Proceed, Stop};
            let kind = event.event_type();
            let time = event.time();
            if let Some(key) = event.downcast_ref::<gdk::KeyEvent>() {
                if key.keyval() == gdk::Key::F12 {
                    return Stop;
                }
            }
            if !self.manual.armed {
                return Proceed;
            }
            if kind == gdk::EventType::LeaveNotify
                && !self.manual.nested_locked
                && self.manual.buttons == 0
            {
                self.pointer_leave();
                return Proceed;
            }
            if let Some(key) = event.downcast_ref::<gdk::KeyEvent>() {
                if !self.refresh_keymap() || !self.manual.armed {
                    return Stop;
                }
                let code = key.keycode();
                if code < 8
                    || (code - 8) as usize >= self.manual.keys.len()
                    || self.host.key_state.is_null()
                {
                    return Stop;
                }
                let down = kind == gdk::EventType::KeyPress;
                let held = &mut self.manual.keys[(code - 8) as usize];
                if *held == down {
                    return Stop;
                }
                *held = down;
                xkb_state_update_key(self.host.key_state, code, i32::from(down));
                zwp_virtual_keyboard_v1_key(
                    self.session().keyboard,
                    time,
                    code - 8,
                    u32::from(down),
                );
                zwp_virtual_keyboard_v1_modifiers(
                    self.session().keyboard,
                    xkb_state_serialize_mods(self.host.key_state, 1),
                    xkb_state_serialize_mods(self.host.key_state, 2),
                    xkb_state_serialize_mods(self.host.key_state, 4),
                    key.layout(),
                );
                self.flush();
                return Stop;
            }
            if let Some(scroll) = event.downcast_ref::<gdk::ScrollEvent>() {
                if !self.manual.have_position {
                    return Stop;
                }
                zwlr_virtual_pointer_v1_frame(self.session().pointer);
                let wheel = scroll.unit() == gdk::ScrollUnit::Wheel;
                let (dx, dy) = match scroll.direction() {
                    gdk::ScrollDirection::Left => (-1., 0.),
                    gdk::ScrollDirection::Right => (1., 0.),
                    gdk::ScrollDirection::Up => (0., -1.),
                    gdk::ScrollDirection::Down => (0., 1.),
                    _ => scroll.deltas(),
                };
                zwlr_virtual_pointer_v1_axis_source(
                    self.session().pointer,
                    if wheel { 0 } else { 2 },
                );
                for (axis, delta) in [dy, dx].into_iter().enumerate() {
                    if scroll.is_stop() {
                        zwlr_virtual_pointer_v1_axis_stop(
                            self.session().pointer,
                            time,
                            axis as u32,
                        );
                    } else if delta != 0. && wheel {
                        zwlr_virtual_pointer_v1_axis_discrete(
                            self.session().pointer,
                            time,
                            axis as u32,
                            fixed(delta * 15.),
                            delta.round() as i32,
                        );
                    } else if delta != 0. {
                        zwlr_virtual_pointer_v1_axis(
                            self.session().pointer,
                            time,
                            axis as u32,
                            fixed(delta),
                        );
                    }
                }
                zwlr_virtual_pointer_v1_frame(self.session().pointer);
                self.flush();
                return Stop;
            }
            let Some((x, y)) = event.position() else {
                return Proceed;
            };
            let Some(local) = self.window.compute_point(
                &self.picture,
                &gtk::graphene::Point::new(x as f32, y as f32),
            ) else {
                return Proceed;
            };
            let (x, y) = (local.x() as f64, local.y() as f64);
            if kind == gdk::EventType::MotionNotify {
                self.pointer_position(x, y, time);
            } else if let Some(button) = event.downcast_ref::<gdk::ButtonEvent>() {
                let b = button.button();
                let code = match b {
                    1 => 272,
                    2 => 274,
                    3 => 273,
                    8 => 275,
                    9 => 276,
                    _ => return Proceed,
                };
                let down = kind == gdk::EventType::ButtonPress;
                if down && !self.map_point(x, y).is_some_and(|(_, _, inside)| inside) {
                    return Proceed;
                }
                if !self.manual.have_position {
                    self.pointer_position(x, y, time);
                }
                if !down && self.manual.buttons & (1 << b) == 0 {
                    return Stop;
                }
                zwlr_virtual_pointer_v1_button(self.session().pointer, time, code, u32::from(down));
                if down {
                    self.manual.buttons |= 1 << b;
                } else {
                    self.manual.buttons &= !(1 << b);
                }
                zwlr_virtual_pointer_v1_frame(self.session().pointer);
            } else {
                return Proceed;
            }
            self.flush();
            Stop
        }
    }
}
fn map_point(x: f64, y: f64, w: f64, h: f64, width: u32, height: u32) -> Option<(f64, f64)> {
    if width == 0 || height == 0 {
        return None;
    }
    let scale = (w / width as f64).min(h / height as f64);
    if scale <= 0. {
        return None;
    }
    Some((
        (x - (w - width as f64 * scale) / 2.) / scale,
        (y - (h - height as f64 * scale) / 2.) / scale,
    ))
}
#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn letterbox_and_scale() {
        assert_eq!(map_point(100., 50., 400., 300., 800, 400), Some((200., 0.)));
        assert_eq!(
            map_point(200., 150., 400., 300., 1600, 800),
            Some((800., 400.))
        );
        assert!(map_point(0., 0., 0., 0., 800, 400).is_none());
    }
}
