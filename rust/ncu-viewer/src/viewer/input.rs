use super::*;
impl Core {
    pub(super) fn cancel_restore(&mut self) {
        unsafe {
            destroy(&mut self.restore_sync);
        }
        self.restore_deadline = 0;
    }
    fn unlock_pointer(&mut self) {
        unsafe {
            if !self.lock.is_null() {
                zwp_locked_pointer_v1_destroy(self.lock);
                self.lock = null_mut();
            }
        }
        self.pointer_locked = false;
    }
    pub(super) fn clear_input(&mut self) {
        self.cancel_restore();
        self.unlock_pointer();
        unsafe {
            if !self.relative.is_null() {
                zwp_relative_pointer_v1_destroy(self.relative);
                self.relative = null_mut();
            }
            if !self.key_state.is_null() {
                xkb_state_unref(self.key_state);
            }
            self.key_state = if self.keymap.is_null() {
                null_mut()
            } else {
                xkb_state_new(self.keymap)
            };
        }
        unsafe {
            if !self.button_monitor.is_null() {
                if wl_proxy_get_version(self.button_monitor) >= 3 {
                    wl_pointer_release(self.button_monitor);
                    self.button_monitor = null_mut();
                } else {
                    destroy(&mut self.button_monitor);
                }
            }
        }
        self.monitor_on_window = false;
        // Ownership changes invalidate both motion and its button boundaries.
        self.host_events.0.borrow_mut().retain(|event| {
            matches!(
                event,
                Event::WlRegistryGlobal { .. } | Event::WlRegistryGlobalRemove { .. }
            )
        });
        self.nested_locked = false;
        self.pointer_phase = 0;
        self.keys.fill(false);
        self.buttons = 0;
        self.have_position = false;
    }
    pub(super) fn release_control(&mut self) {
        // A focus loss must also revoke an arm whose reply is still in flight.
        unsafe {
            if (self.armed || self.arm_pending) && !self.control.is_null() {
                ncu_control_v1_disarm(self.control);
            }
        }
        self.armed = false;
        self.arm_pending = false;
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
            && self.mode == 0
            && !self.armed
            && !self.arm_pending
            && self.input_focused()
        {
            self.arm_pending = true;
            unsafe {
                ncu_control_v1_arm(self.control, self.epoch);
            }
            self.flush();
        }
    }
    pub(super) fn take_control(&mut self) {
        if self.state == ConnectionState::Ready {
            unsafe {
                ncu_control_v1_set_mode(self.control, 0);
            }
            self.flush();
        }
    }
    pub(super) fn return_control(&mut self) {
        if self.state == ConnectionState::Ready {
            self.release_control();
            unsafe {
                ncu_control_v1_set_mode(self.control, 1);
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
        if next == self.keymap {
            return true;
        }
        let text = xkb_keymap_get_as_string(next, 1);
        if text.is_null() {
            return false;
        }
        let bytes = CStr::from_ptr(text).to_bytes_with_nul().to_vec();
        free(text.cast());
        if bytes == self.keymap_text {
            return true;
        }
        if !self.keymap.is_null() {
            if self.armed {
                self.release_control();
            }
            xkb_keymap_unref(self.keymap);
        }
        self.keymap = xkb_keymap_ref(next);
        self.keymap_text = bytes;
        self.clear_input();
        true
    }
    pub(super) unsafe fn send_keymap(&mut self) {
        if !self.refresh_keymap() || !self.armed {
            return;
        }
        let fd = memfd_create(c"ncu-preview-keymap".as_ptr(), 1);
        if fd < 0 {
            self.fail("Keyboard map allocation failed");
            return;
        }
        let mut fd = File::from_raw_fd(fd);
        if fd.write_all(&self.keymap_text).is_err() {
            self.fail("Keyboard map allocation failed");
            return;
        }
        zwp_virtual_keyboard_v1_keymap(
            self.keyboard,
            1,
            fd.as_raw_fd(),
            self.keymap_text.len() as u32,
        );
    }
    fn map_point(&self, x: f64, y: f64) -> Option<(f64, f64, bool)> {
        let (px, py) = map_point(
            x,
            y,
            self.picture.width() as f64,
            self.picture.height() as f64,
            self.shown_width,
            self.shown_height,
        )?;
        Some((
            px,
            py,
            px >= 0. && py >= 0. && px < self.shown_width as f64 && py < self.shown_height as f64,
        ))
    }
    pub(super) fn pointer_leave(&mut self) {
        if self.nested_locked || self.buttons != 0 {
            return;
        }
        self.cancel_restore();
        self.pointer_phase = 0;
        self.have_position = false;
    }
    unsafe fn pointer_position(&mut self, x: f64, y: f64, time: u32) {
        let Some((px, py, inside)) = self.map_point(x, y) else {
            return;
        };
        if !self.armed {
            return;
        }
        if !inside && self.buttons == 0 && !self.nested_locked {
            self.pointer_leave();
            return;
        }
        if self.pointer_phase != 0 && !self.relative.is_null() {
            self.last_x = px;
            self.last_y = py;
            self.have_position = true;
            return;
        }
        if (self.buttons != 0 || self.pointer_phase != 0) && self.have_position {
            zwlr_virtual_pointer_v1_motion(
                self.pointer,
                time,
                fixed((px - self.last_x) / self.output_scale as f64),
                fixed((py - self.last_y) / self.output_scale as f64),
            );
        } else if inside {
            zwlr_virtual_pointer_v1_motion_absolute(
                self.pointer,
                time,
                px as u32,
                py as u32,
                self.shown_width,
                self.shown_height,
            );
        }
        self.last_x = px;
        self.last_y = py;
        self.have_position = true;
        zwlr_virtual_pointer_v1_frame(self.pointer);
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
        if self.button_monitor.is_null() {
            if let Some(device) = gtk::prelude::WidgetExt::display(&self.window)
                .default_seat()
                .and_then(|seat| seat.pointer())
            {
                let seat = gdk_wayland_device_get_wl_seat(device.to_glib_none().0);
                if !seat.is_null() {
                    self.button_monitor = wl_seat_get_pointer(seat);
                    wl_pointer_listen(self.button_monitor, &self.host_events);
                }
            }
        }
        let p = self.host_pointer();
        if self.relative.is_null() && !self.relative_manager.is_null() && !p.is_null() {
            self.relative =
                zwp_relative_pointer_manager_v1_get_relative_pointer(self.relative_manager, p);
            zwp_relative_pointer_v1_listen(self.relative, &self.host_events);
        }
    }
    pub(super) unsafe fn lock_pointer(&mut self) {
        self.cancel_restore();
        self.pointer_phase = 1;
        if !self.lock.is_null() || self.constraints.is_null() || self.relative_manager.is_null() {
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
        self.lock = zwp_pointer_constraints_v1_lock_pointer(
            self.constraints,
            gdk_wayland_surface_get_wl_surface(surface.to_glib_none().0),
            p,
            null_mut(),
            1,
        );
        zwp_locked_pointer_v1_listen(self.lock, &self.host_events);
        wl_display_flush(self.host);
    }
    pub(super) unsafe fn restore_pointer(&mut self) {
        self.cancel_restore();
        self.pointer_phase = 3;
        if !self.lock.is_null()
            && self.pointer_locked
            && self.shown_width > 0
            && self.shown_height > 0
        {
            if let Some(surface) = self.window.surface() {
                let w = self.picture.width() as f64;
                let h = self.picture.height() as f64;
                let scale = (w / self.shown_width as f64).min(h / self.shown_height as f64);
                let local = gtk::graphene::Point::new(
                    ((w - self.shown_width as f64 * scale) / 2. + self.lock_x * scale) as f32,
                    ((h - self.shown_height as f64 * scale) / 2. + self.lock_y * scale) as f32,
                );
                if let Some(position) = self.picture.compute_point(&self.window, &local) {
                    zwp_locked_pointer_v1_set_cursor_position_hint(
                        self.lock,
                        fixed(position.x() as f64),
                        fixed(position.y() as f64),
                    );
                    wl_surface_commit(gdk_wayland_surface_get_wl_surface(surface.to_glib_none().0));
                }
            }
        }
        self.unlock_pointer();
        self.restore_sync = wl_display_sync(self.host);
        wl_callback_listen(self.restore_sync, &self.host_events);
        self.restore_deadline = glib::monotonic_time() + 1_000_000;
        wl_display_flush(self.host);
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
        if on_picture || self.buttons != 0 {
            return;
        }
        self.process_host_events();
        consume_button(
            &self.host_events,
            self.button_monitor,
            event.time(),
            event.event_type() == gdk::EventType::ButtonPress,
        );
    }
    pub(super) fn input(&mut self, event: &gdk::Event) -> glib::Propagation {
        self.process_host_events();
        if event.downcast_ref::<gdk::ButtonEvent>().is_some() {
            consume_button(
                &self.host_events,
                self.button_monitor,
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
            if !self.armed {
                return Proceed;
            }
            if kind == gdk::EventType::LeaveNotify && !self.nested_locked && self.buttons == 0 {
                self.pointer_leave();
                return Proceed;
            }
            if let Some(key) = event.downcast_ref::<gdk::KeyEvent>() {
                if !self.refresh_keymap() || !self.armed {
                    return Stop;
                }
                let code = key.keycode();
                if code < 8 || (code - 8) as usize >= self.keys.len() || self.key_state.is_null() {
                    return Stop;
                }
                let down = kind == gdk::EventType::KeyPress;
                let held = &mut self.keys[(code - 8) as usize];
                if *held == down {
                    return Stop;
                }
                *held = down;
                xkb_state_update_key(self.key_state, code, i32::from(down));
                zwp_virtual_keyboard_v1_key(self.keyboard, time, code - 8, u32::from(down));
                zwp_virtual_keyboard_v1_modifiers(
                    self.keyboard,
                    xkb_state_serialize_mods(self.key_state, 1),
                    xkb_state_serialize_mods(self.key_state, 2),
                    xkb_state_serialize_mods(self.key_state, 4),
                    key.layout(),
                );
                self.flush();
                return Stop;
            }
            if let Some(scroll) = event.downcast_ref::<gdk::ScrollEvent>() {
                if !self.have_position {
                    return Stop;
                }
                zwlr_virtual_pointer_v1_frame(self.pointer);
                let wheel = scroll.unit() == gdk::ScrollUnit::Wheel;
                let (dx, dy) = match scroll.direction() {
                    gdk::ScrollDirection::Left => (-1., 0.),
                    gdk::ScrollDirection::Right => (1., 0.),
                    gdk::ScrollDirection::Up => (0., -1.),
                    gdk::ScrollDirection::Down => (0., 1.),
                    _ => scroll.deltas(),
                };
                zwlr_virtual_pointer_v1_axis_source(self.pointer, if wheel { 0 } else { 2 });
                for (axis, delta) in [dy, dx].into_iter().enumerate() {
                    if scroll.is_stop() {
                        zwlr_virtual_pointer_v1_axis_stop(self.pointer, time, axis as u32);
                    } else if delta != 0. && wheel {
                        zwlr_virtual_pointer_v1_axis_discrete(
                            self.pointer,
                            time,
                            axis as u32,
                            fixed(delta * 15.),
                            delta.round() as i32,
                        );
                    } else if delta != 0. {
                        zwlr_virtual_pointer_v1_axis(self.pointer, time, axis as u32, fixed(delta));
                    }
                }
                zwlr_virtual_pointer_v1_frame(self.pointer);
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
                if !self.have_position {
                    self.pointer_position(x, y, time);
                }
                if !down && self.buttons & (1 << b) == 0 {
                    return Stop;
                }
                zwlr_virtual_pointer_v1_button(self.pointer, time, code, u32::from(down));
                if down {
                    self.buttons |= 1 << b;
                } else {
                    self.buttons &= !(1 << b);
                }
                zwlr_virtual_pointer_v1_frame(self.pointer);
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
