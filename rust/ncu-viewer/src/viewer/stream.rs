//! Single-threaded, capture-only connection to the private session display.
//! No GTK initialization, input globals, control object or agent observations.
use super::{ffi::*, protocol::*, render::Allocation};
use std::{
    io::{self, Error},
    os::{
        fd::{IntoRawFd, RawFd},
        unix::net::UnixStream,
    },
    ptr::null_mut,
    time::{Duration, Instant},
};

pub(crate) struct Capture {
    display: *mut Proxy,
    registry: *mut Proxy,
    manager: *mut Proxy,
    output: *mut Proxy,
    shm: *mut Proxy,
    events: Box<Events>,
    frame: *mut Proxy,
    buffer: Option<Allocation>,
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
    pub pixels: &'a [u8],
}

impl Capture {
    pub fn connect(path: &str) -> io::Result<Self> {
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
                frame: null_mut(),
                buffer: None,
            })
        }
    }

    pub fn next(
        &mut self,
        wait: impl Fn(RawFd, Option<Instant>) -> io::Result<()>,
    ) -> io::Result<Frame<'_>> {
        let mut full_copy = self.buffer.is_none();
        let mut retries = 2;
        let mut deadline = Some(Instant::now() + Duration::from_secs(3));
        let mut inverted = false;
        let mut copied = false;
        let mut offered = false;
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
                        ZwlrScreencopyFrameV1Buffer {
                            width,
                            height,
                            stride,
                            format,
                            ..
                        } => {
                            if !self.buffer.as_ref().is_some_and(|a| {
                                (a.width, a.height, a.stride, a.format)
                                    == (width, height, stride, format)
                            }) {
                                full_copy = true;
                                self.buffer =
                                    Allocation::shm(self.shm, width, height, stride, format);
                            }
                            offered = true;
                        }
                        ZwlrScreencopyFrameV1BufferDone { .. } => {
                            if !offered {
                                return Err(Error::other("No SHM offer"));
                            }
                            let a = self
                                .buffer
                                .as_ref()
                                .ok_or_else(|| Error::other("Unsupported SHM format"))?;
                            if full_copy {
                                zwlr_screencopy_frame_v1_copy(self.frame, a.buffer);
                            } else {
                                zwlr_screencopy_frame_v1_copy_with_damage(self.frame, a.buffer);
                                // No further damage is perfectly valid. Keep monitoring
                                // for cancellation even on a completely idle desktop.
                                deadline = None;
                            }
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
                            offered = false;
                            copied = false;
                            deadline = Some(Instant::now() + Duration::from_secs(3));
                        }
                        ZwlrScreencopyFrameV1Ready { .. } if copied => {
                            zwlr_screencopy_frame_v1_destroy(self.frame);
                            self.frame = null_mut();
                            let a = self.buffer.as_ref().unwrap();
                            // Ready completes the compositor write. The borrow prevents
                            // another capture into this mapping until encoding finishes.
                            return Ok(Frame {
                                format: Format {
                                    width: a.width,
                                    height: a.height,
                                    rgb: matches!(a.format, 0x34324258 | 0x34324241),
                                    inverted,
                                },
                                stride: a.stride as usize,
                                pixels: std::slice::from_raw_parts(a.pixels.cast(), a.size),
                            });
                        }
                        _ => {}
                    }
                }
            }
        }
    }
}

impl Drop for Capture {
    fn drop(&mut self) {
        unsafe {
            destroy(&mut self.frame);
            self.buffer.take();
            destroy(&mut self.manager);
            destroy(&mut self.output);
            destroy(&mut self.shm);
            destroy(&mut self.registry);
            wl_display_disconnect(self.display);
        }
    }
}
