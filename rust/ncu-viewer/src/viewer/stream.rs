//! Single-threaded, capture-only connection to the private session display.
//! No GTK initialization, input globals, control object or agent observations.
use super::{
    ffi::*,
    protocol::*,
    render::{Allocation, Device},
};
use std::{
    io::{self, Error},
    os::{
        fd::{AsFd, BorrowedFd, IntoRawFd, RawFd},
        unix::net::UnixStream,
    },
    ptr::null_mut,
    rc::Rc,
    time::{Duration, Instant},
};

pub(crate) struct Capture {
    display: *mut Proxy,
    registry: *mut Proxy,
    manager: *mut Proxy,
    output: *mut Proxy,
    shm: *mut Proxy,
    dmabuf: *mut Proxy,
    params: *mut Proxy,
    device: Option<Rc<Device>>,
    require_dma: bool,
    linear: Vec<u32>,
    generation: u64,
    events: Box<Events>,
    frame: *mut Proxy,
    buffers: [Option<Allocation>; 2],
    slot: usize,
}

#[derive(Clone, Copy, PartialEq)]
pub(crate) struct Format {
    pub width: u32,
    pub height: u32,
    pub rgb: bool,
    pub inverted: bool,
}

pub(crate) struct Frame<'a> {
    pub format: Format,
    pub stride: usize,
    pub dma: Option<[BorrowedFd<'a>; 2]>,
    pub slot: usize,
    pub presented: Duration,
    pub generation: u64,
    pub pixels: &'a [u8],
}

impl Capture {
    pub fn require_dma(&mut self) {
        self.require_dma = true;
    }

    pub fn use_shm(&mut self) {
        self.device = None;
        self.buffers = [None, None];
        self.slot = 0;
    }

    pub fn connect(path: &str, node: Option<&str>) -> io::Result<Self> {
        let socket = UnixStream::connect(path)?;
        unsafe {
            let display = wl_display_connect_to_fd(socket.into_raw_fd());
            if display.is_null() {
                return Err(Error::last_os_error());
            }
            let registry = wl_display_get_registry(display);
            let events = Box::default();
            wl_registry_listen(registry, &events);
            Ok(Self {
                display,
                registry,
                events,
                manager: null_mut(),
                output: null_mut(),
                shm: null_mut(),
                dmabuf: null_mut(),
                params: null_mut(),
                device: node.and_then(Device::open),
                require_dma: false,
                linear: Vec::new(),
                generation: 0,
                frame: null_mut(),
                buffers: [None, None],
                slot: 0,
            })
        }
    }

    pub fn next(
        &mut self,
        mut wait: impl FnMut(RawFd, Option<Instant>) -> io::Result<()>,
    ) -> io::Result<Frame<'_>> {
        // The stream collects the previous use of this slot before asking
        // for it again. The other slot may still be encoding.
        if self.buffers[1].is_some() {
            self.slot ^= 1;
        }
        let mut full_copy = self.buffers[self.slot].is_none();
        let mut retries = 2;
        let mut deadline = Some(Instant::now() + Duration::from_secs(3));
        let mut inverted = false;
        let mut copied = false;
        let mut shm = None;
        let mut gpu = None;
        // Only this thread dispatches the private display. All event data is
        // copied by the generated listeners before we touch the event queue.
        unsafe {
            loop {
                if self.frame.is_null()
                    && !self.manager.is_null()
                    && !self.shm.is_null()
                    && !self.output.is_null()
                {
                    self.frame =
                        zwlr_screencopy_manager_v1_capture_output(self.manager, 1, self.output);
                    zwlr_screencopy_frame_v1_listen(self.frame, &self.events);
                }
                if wl_display_flush(self.display) < 0 {
                    return Err(Error::last_os_error());
                }
                wait(wl_display_get_fd(self.display), deadline)?;
                if wl_display_dispatch(self.display) < 0 {
                    return Err(Error::other("Preview unavailable"));
                }
                use Event::*;
                for event in self.events.0.take() {
                    match event {
                        WlRegistryGlobal {
                            object,
                            name,
                            interface,
                            version,
                        } => match interface.as_str() {
                            "zwp_linux_dmabuf_v1" if version >= 3 && self.device.is_some() => {
                                self.dmabuf =
                                    bind(object, name, &raw const zwp_linux_dmabuf_v1_interface, 3);
                                zwp_linux_dmabuf_v1_listen(self.dmabuf, &self.events);
                            }
                            "wl_shm" => {
                                self.shm = bind(object, name, &raw const wl_shm_interface, 1)
                            }
                            "wl_output" => {
                                self.output = bind(object, name, &raw const wl_output_interface, 1)
                            }
                            "zwlr_screencopy_manager_v1" if version >= 3 => {
                                self.manager = bind(
                                    object,
                                    name,
                                    &raw const zwlr_screencopy_manager_v1_interface,
                                    3,
                                );
                            }
                            _ => {}
                        },
                        ZwpLinuxDmabufV1Modifier {
                            format,
                            modifier_hi: 0,
                            modifier_lo: 0,
                            ..
                        } => self.linear.push(format),
                        ZwlrScreencopyFrameV1Buffer {
                            width,
                            height,
                            stride,
                            format,
                            ..
                        } => shm = Some((width, height, stride, format)),
                        ZwlrScreencopyFrameV1LinuxDmabuf {
                            width,
                            height,
                            format,
                            ..
                        } => gpu = Some((width, height, format)),
                        ZwlrScreencopyFrameV1BufferDone { .. } => {
                            if let Some((w, h, f)) = gpu.filter(|(_, _, f)| {
                                self.device.is_some() && self.linear.contains(f)
                            }) {
                                if !self.buffers[self.slot].as_ref().is_some_and(|a| {
                                    !a.bo.is_null() && (a.width, a.height, a.format) == (w, h, f)
                                }) {
                                    self.buffers = [None, None];
                                    self.slot = 0;
                                    if let Some(pair) = self.linear_pair(w, h, f) {
                                        self.params =
                                            pair[0].create_buffer(self.dmabuf, &self.events);
                                        self.buffers = pair.map(Some);
                                        self.generation += 1;
                                        full_copy = true;
                                        continue;
                                    }
                                }
                            } else {
                                self.device = None;
                            }
                            if self.buffers[self.slot].is_none() || self.device.is_none() {
                                full_copy |= self.prepare_shm(shm)?;
                            }
                            self.copy(full_copy);
                            copied = true;
                        }
                        ZwpLinuxBufferParamsV1Created { object, buffer }
                            if object == self.params =>
                        {
                            zwp_linux_buffer_params_v1_destroy(object);
                            self.params = null_mut();
                            self.buffers[self.slot].as_mut().unwrap().buffer = buffer;
                            // Validate both wl_buffers before committing to Vulkan.
                            if self.slot == 0 {
                                self.slot = 1;
                                self.params = self.buffers[1]
                                    .as_ref()
                                    .unwrap()
                                    .create_buffer(self.dmabuf, &self.events);
                                continue;
                            }
                            self.slot = 0;
                            self.copy(true);
                            copied = true;
                        }
                        ZwpLinuxBufferParamsV1Failed { object } if object == self.params => {
                            zwp_linux_buffer_params_v1_destroy(object);
                            self.params = null_mut();
                            self.prepare_shm(shm)?;
                            self.copy(true);
                            copied = true;
                        }
                        ZwlrScreencopyFrameV1Flags { flags, .. } => inverted = flags & 1 != 0,
                        ZwlrScreencopyFrameV1Failed { .. } => {
                            // Resizing can invalidate an outstanding damage request.
                            // Retry on this same display and force a fresh full frame.
                            if retries == 0 {
                                return Err(Error::other("Capture failed"));
                            }
                            retries -= 1;
                            zwlr_screencopy_frame_v1_destroy(self.frame);
                            self.frame = null_mut();
                            full_copy = true;
                            inverted = false;
                            if !self.params.is_null() {
                                zwp_linux_buffer_params_v1_destroy(self.params);
                                self.params = null_mut();
                                self.buffers = [None, None];
                                self.slot = 0;
                            }
                            if retries == 0 {
                                self.use_shm();
                            }
                            shm = None;
                            gpu = None;
                            copied = false;
                            deadline = Some(Instant::now() + Duration::from_secs(3));
                        }
                        ZwlrScreencopyFrameV1Ready {
                            tv_sec_hi,
                            tv_sec_lo,
                            tv_nsec,
                            ..
                        } if copied => {
                            zwlr_screencopy_frame_v1_destroy(self.frame);
                            self.frame = null_mut();
                            let a = self.buffers[self.slot].as_ref().unwrap();
                            let dma = self.buffers[1].as_ref().map(|second| {
                                [
                                    self.buffers[0].as_ref().unwrap().fds[0].as_fd(),
                                    second.fds[0].as_fd(),
                                ]
                            });
                            return Ok(Frame {
                                format: Format {
                                    width: a.width,
                                    height: a.height,
                                    rgb: matches!(a.format, 0x34324258 | 0x34324241),
                                    inverted,
                                },
                                stride: a.stride as usize,
                                generation: self.generation,
                                slot: self.slot,
                                presented: Duration::new(
                                    (u64::from(tv_sec_hi) << 32) | u64::from(tv_sec_lo),
                                    tv_nsec,
                                ),
                                dma,
                                pixels: if a.bo.is_null() {
                                    std::slice::from_raw_parts(a.pixels.cast(), a.size)
                                } else {
                                    &[]
                                },
                            });
                        }
                        _ => {}
                    }
                }
                // A damage request can stay pending indefinitely on an idle desktop.
                if copied && !full_copy {
                    deadline = None;
                }
            }
        }
    }

    // Both imports use the same shader push constants, including stride.
    unsafe fn linear_pair(&self, w: u32, h: u32, f: u32) -> Option<[Allocation; 2]> {
        let first = self.linear_buffer(w, h, f)?;
        let second = self.linear_buffer(w, h, f)?;
        (first.stride == second.stride).then_some([first, second])
    }

    unsafe fn linear_buffer(&self, w: u32, h: u32, f: u32) -> Option<Allocation> {
        if !(1..=8192).contains(&w)
            || !(1..=8192).contains(&h)
            || !matches!(f, 0x34325258 | 0x34325241 | 0x34324258 | 0x34324241)
        {
            return None;
        }
        let mut a = Allocation::gpu(self.device.clone()?, w, h, f, &[0])?;
        if a.fds.len() != 1 || gbm_bo_get_modifier(a.bo) != 0 || gbm_bo_get_offset(a.bo, 0) != 0 {
            return None;
        }
        a.stride = gbm_bo_get_stride_for_plane(a.bo, 0);
        (a.stride >= w * 4
            && a.stride % 4 == 0
            && u64::from(a.stride) * u64::from(h) <= 128 * 1024 * 1024)
            .then_some(a)
    }

    unsafe fn prepare_shm(&mut self, offer: Option<(u32, u32, u32, u32)>) -> io::Result<bool> {
        if self.require_dma {
            return Err(Error::new(
                io::ErrorKind::Unsupported,
                "Linear DMA-BUF capture unavailable",
            ));
        }
        self.device = None;
        self.buffers[1] = None;
        self.slot = 0;
        let (w, h, stride, f) = offer.ok_or_else(|| Error::other("No SHM offer"))?;
        if self.buffers[self.slot].as_ref().is_some_and(|a| {
            a.bo.is_null() && (a.width, a.height, a.stride, a.format) == (w, h, stride, f)
        }) {
            return Ok(false);
        }
        self.buffers[self.slot] = Some(
            Allocation::shm(self.shm, w, h, stride, f)
                .ok_or_else(|| Error::other("Unsupported SHM format"))?,
        );
        Ok(true)
    }

    unsafe fn copy(&self, full: bool) {
        let buffer = self.buffers[self.slot].as_ref().unwrap().buffer;
        if full {
            zwlr_screencopy_frame_v1_copy(self.frame, buffer);
        } else {
            zwlr_screencopy_frame_v1_copy_with_damage(self.frame, buffer);
        }
    }
}

impl Drop for Capture {
    fn drop(&mut self) {
        unsafe {
            destroy(&mut self.frame);
            self.buffers = [None, None];
            destroy(&mut self.params);
            destroy(&mut self.dmabuf);
            destroy(&mut self.manager);
            destroy(&mut self.output);
            destroy(&mut self.shm);
            destroy(&mut self.registry);
            wl_display_disconnect(self.display);
        }
    }
}
