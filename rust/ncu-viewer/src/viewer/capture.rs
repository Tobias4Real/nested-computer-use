use super::*;
impl Core {
    pub(super) fn tick(&mut self) {
        unsafe {
            if self.state == ConnectionState::Ready
                && self.capture.frame.is_null()
                && self.capture.params.is_null()
                && !self.session().output.is_null()
            {
                if let Some(i) = self.capture.slots.iter().position(|s| !s.lease.busy()) {
                    self.capture.writing = i;
                    self.capture.frame_generation = self.capture.output_generation;
                    self.capture.shm_width = 0;
                    self.capture.gpu_format = 0;
                    self.capture.frame_flags = 0;
                    self.capture.frame = zwlr_screencopy_manager_v1_capture_output(
                        self.session().capture_manager,
                        1,
                        self.session().output,
                    );
                    zwlr_screencopy_frame_v1_listen(self.capture.frame, &self.session().events);
                    self.flush();
                }
            }
        }
    }
    pub(super) unsafe fn allocate_shm(&mut self) {
        self.capture.slots[self.capture.writing].allocation = Allocation::shm(
            self.session().shm,
            self.capture.shm_width,
            self.capture.shm_height,
            self.capture.shm_stride,
            self.capture.shm_format,
        );
        if self.capture.slots[self.capture.writing]
            .allocation
            .is_none()
        {
            self.fail("Unsupported preview buffer");
        } else {
            self.capture.allocations += 1;
        }
    }
    pub(super) unsafe fn buffer_done(&mut self) {
        let session = self.session.as_ref().unwrap();
        let want_gpu = self.capture.device.is_some()
            && !session.dmabuf.is_null()
            && self.capture.gpu_format != 0
            && !self.force_shm
            && !self.capture.gpu_disabled;
        let capture = &mut self.capture;
        let format = if want_gpu {
            (capture.gpu_width, capture.gpu_height, capture.gpu_format)
        } else {
            (capture.shm_width, capture.shm_height, capture.shm_format)
        };
        let slot = &mut capture.slots[capture.writing];
        if slot.allocation.as_ref().is_some_and(|a| {
            a.bo.is_null() == want_gpu
                || (a.width, a.height, a.format) != format
                || (!want_gpu && a.stride != capture.shm_stride)
        }) {
            slot.clear();
        }
        if slot.allocation.is_none() {
            if want_gpu {
                let display = gtk::prelude::WidgetExt::display(&self.window);
                if let Some(allocation) = self.capture.allocate_gpu(session, &display) {
                    self.capture.slots[self.capture.writing].allocation = Some(allocation);
                    self.capture.allocations += 1;
                    self.flush();
                    return;
                }
                self.capture.gpu_disabled = true;
                eprintln!("DMA-BUF unavailable; using shared memory");
            }
            self.allocate_shm();
        }
        self.copy_frame();
    }
    pub(super) unsafe fn copy_frame(&mut self) {
        if !self.state.active() || self.capture.frame.is_null() {
            return;
        }
        let slot = &self.capture.slots[self.capture.writing];
        let Some(a) = &slot.allocation else {
            return;
        };
        self.capture.ticket = Some(slot.lease.acquire());
        if self.capture.frames == 0 {
            zwlr_screencopy_frame_v1_copy(self.capture.frame, a.buffer);
        } else {
            zwlr_screencopy_frame_v1_copy_with_damage(self.capture.frame, a.buffer);
        }
        self.flush();
    }
    pub(super) unsafe fn frame_ready(&mut self) {
        let slot = &self.capture.slots[self.capture.writing];
        let Some(a) = &slot.allocation else {
            self.capture.end_frame();
            return;
        };
        let Some(ticket) = self.capture.ticket.take() else {
            self.capture.end_frame();
            return;
        };
        let texture = if !a.bo.is_null() {
            if self.capture.frame_flags & 1 != 0 {
                drop(ticket);
                None
            } else {
                a.gpu_texture(
                    &gtk::prelude::WidgetExt::display(&self.window),
                    Some(ticket),
                )
            }
        } else {
            Some(a.memory_texture(ticket, self.capture.frame_flags & 1 != 0))
        };
        if let Some(texture) = texture {
            self.picture.set_paintable(Some(&texture));
            self.capture.shown_width = a.width;
            self.capture.shown_height = a.height;
            self.capture.shown_gpu = !a.bo.is_null();
            self.capture.frames += 1;
            self.status();
        } else {
            self.capture.gpu_disabled = true;
        }
        self.capture.end_frame();
    }
}

impl CaptureState {
    pub(super) unsafe fn end_frame(&mut self) {
        if !self.frame.is_null() {
            zwlr_screencopy_frame_v1_destroy(self.frame);
            self.frame = null_mut();
        }
    }
    unsafe fn allocate_gpu(
        &mut self,
        session: &SessionConnection,
        display: &gdk::Display,
    ) -> Option<Allocation> {
        let device = self.device.as_ref()?;
        let formats = display.dmabuf_formats();
        let modifiers: Vec<_> = self
            .modifiers
            .iter()
            .filter(|(f, m)| *f == self.gpu_format && formats.contains(*f, *m))
            .map(|(_, m)| *m)
            .take(256)
            .collect();
        let a = Allocation::gpu(
            device.clone(),
            self.gpu_width,
            self.gpu_height,
            self.gpu_format,
            &modifiers,
        )?;
        a.gpu_texture(display, None)?;
        self.params = zwp_linux_dmabuf_v1_create_params(session.dmabuf);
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
        zwp_linux_buffer_params_v1_listen(self.params, &session.events);
        zwp_linux_buffer_params_v1_create(
            self.params,
            a.width as i32,
            a.height as i32,
            a.format,
            0,
        );
        Some(a)
    }
}
