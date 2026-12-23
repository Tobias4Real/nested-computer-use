//! A stream owns two imported capture slots and one ordered encoder. Only the
//! compressed output is mapped. No raw image crosses this FFI boundary.
use super::{
    encoder::{packet, Codec},
    wait, Pacer,
};
use crate::viewer::stream::{Capture, Format, Frame};
use std::{
    ffi::c_void,
    io::{self, Error, Write},
    net::TcpStream,
    os::{
        fd::{AsRawFd, RawFd},
        unix::fs::MetadataExt,
    },
    ptr::{self, NonNull},
    time::{Duration, Instant},
};

unsafe extern "C" {
    fn ncu_video_new(
        major: u32,
        minor: u32,
        fds: *const i32,
        width: u32,
        height: u32,
        stride: u32,
        rgb: bool,
        inverted: bool,
        av1: bool,
        shader: *const u32,
        len: usize,
        timing: bool,
        fps: u32,
        direct: *const u32,
        direct_len: usize,
    ) -> *mut c_void;
    fn ncu_video_prepare(video: *mut c_void, slot: u32) -> bool;
    fn ncu_video_submit(video: *mut c_void, refine: bool) -> bool;
    fn ncu_video_ready(video: *mut c_void, timeout_ns: u64) -> i32;
    fn ncu_video_collect(
        video: *mut c_void,
        header: *mut *const u8,
        header_len: *mut usize,
        data: *mut *const u8,
        len: *mut usize,
        conversion_ns: *mut u64,
        encode_ns: *mut u64,
    ) -> bool;
    fn ncu_video_free(video: *mut c_void);
}

const GPU_TIMEOUT: Duration = Duration::from_secs(5);
const IDLE: Duration = Duration::from_millis(300);

struct Pending {
    submitted: Instant,
    reset: bool,
    timing: Option<Timing>,
}

struct Timing {
    presented: Duration,
    capture: Duration,
    dma: Duration,
    deadline: Instant,
    slot: usize,
    capture_ahead: bool,
    conversion_ahead: bool,
}

pub(super) struct Vulkan {
    raw: NonNull<c_void>,
    key: (Codec, Format, u64),
    packet: Vec<u8>,
    pending: Option<Pending>,
    idle: Option<Instant>,
    timing: bool,
}

impl Drop for Vulkan {
    fn drop(&mut self) {
        unsafe { ncu_video_free(self.raw.as_ptr()) }
    }
}

impl Vulkan {
    pub fn new(frame: &Frame<'_>, codec: Codec, node: &str, fps: u32) -> io::Result<Self> {
        let fds = frame
            .dma
            .ok_or_else(|| Error::other("No linear DMA-BUF capture"))?
            .map(|fd| fd.as_raw_fd());
        let timing = std::env::var_os("NCU_WEB_TIMING").as_deref() == Some("1".as_ref());
        let dev = std::fs::metadata(node)?.rdev();
        let fmt = frame.format;
        #[repr(align(4))]
        struct Shader<const N: usize>([u8; N]);
        static CODE: Shader<{ include_bytes!("nv12.spv").len() }> =
            Shader(*include_bytes!("nv12.spv"));
        static DIRECT: Shader<{ include_bytes!("nv12-direct.spv").len() }> =
            Shader(*include_bytes!("nv12-direct.spv"));
        let buffer_copy = std::env::var_os("NCU_WEB_BUFFER_COPY").as_deref() == Some("1".as_ref());
        // Vulkan imports duplicates of both fds and consumes the shader during setup.
        let raw = unsafe {
            ncu_video_new(
                libc::major(dev),
                libc::minor(dev),
                fds.as_ptr(),
                fmt.width,
                fmt.height,
                frame.stride as u32,
                fmt.rgb,
                fmt.inverted,
                codec == Codec::Av1,
                CODE.0.as_ptr().cast(),
                CODE.0.len(),
                timing,
                fps,
                if buffer_copy {
                    ptr::null()
                } else {
                    DIRECT.0.as_ptr().cast()
                },
                DIRECT.0.len(),
            )
        };
        Ok(Self {
            raw: NonNull::new(raw).ok_or_else(|| Error::other("Vulkan Video setup failed"))?,
            key: (codec, fmt, frame.generation),
            packet: Vec::new(),
            pending: None,
            idle: None,
            timing,
        })
    }

    // Negotiate using a complete keyframe before committing the HTTP response.
    pub fn first(&mut self, peer: &mut TcpStream, frame: &Frame<'_>) -> io::Result<&[u8]> {
        self.prepare(peer, frame)?;
        self.submit(true, false, None)?;
        self.ready(None)?;
        self.collect()?;
        Ok(&self.packet)
    }

    fn prepare(&mut self, peer: &mut TcpStream, frame: &Frame<'_>) -> io::Result<Duration> {
        let fd = frame
            .dma
            .ok_or_else(|| Error::other("Lost DMA-BUF capture"))?[frame.slot];
        let start = Instant::now();
        self.wait_input(peer, fd.as_raw_fd(), Some(start + Duration::from_secs(3)))?;
        let dma = start.elapsed();
        if !unsafe { ncu_video_prepare(self.raw.as_ptr(), frame.slot as u32) } {
            return Err(Error::other("Vulkan conversion failed"));
        }
        Ok(dma)
    }

    fn submit(&mut self, reset: bool, refine: bool, timing: Option<Timing>) -> io::Result<()> {
        if !unsafe { ncu_video_submit(self.raw.as_ptr(), refine) } {
            return Err(Error::other("Vulkan Video submission failed"));
        }
        self.pending = Some(Pending {
            submitted: Instant::now(),
            reset,
            timing,
        });
        self.idle = None;
        Ok(())
    }

    // Normally the encode completes before the next capture deadline. If it
    // runs long, let the next capture start while the GPU finishes this frame.
    fn ready(&self, until: Option<Instant>) -> io::Result<bool> {
        let limit = self.pending.as_ref().unwrap().submitted + GPU_TIMEOUT;
        let end = until.unwrap_or(limit).min(limit);
        let ns = end.saturating_duration_since(Instant::now()).as_nanos() as u64;
        match unsafe { ncu_video_ready(self.raw.as_ptr(), ns) } {
            1 => Ok(true),
            0 if end < limit && Instant::now() < limit => Ok(false),
            0 => Err(io::ErrorKind::TimedOut.into()),
            _ => Err(Error::other("Vulkan Video fence failed")),
        }
    }

    fn collect(&mut self) -> io::Result<(Pending, u64, u64)> {
        let pending = self.pending.take().unwrap();
        let (mut conversion_ns, mut encode_ns) = (0, 0);
        let (codec, format, _) = self.key;
        let (mut header, mut data) = (ptr::null(), ptr::null());
        let (mut h, mut n) = (0, 0);
        // Both slices belong to the encoder until the next submission or drop.
        unsafe {
            if !ncu_video_collect(
                self.raw.as_ptr(),
                &mut header,
                &mut h,
                &mut data,
                &mut n,
                &mut conversion_ns,
                &mut encode_ns,
            ) {
                return Err(Error::other("Vulkan Video collection failed"));
            }
            let bytes = std::slice::from_raw_parts(data, n);
            let config = std::slice::from_raw_parts(header, h);
            // Low-overhead AV1 uses one temporal delimiter before the sequence header.
            let prefix: &[u8] = if codec == Codec::Av1 { &[0x12, 0] } else { &[] };
            let bytes = bytes.strip_prefix(prefix).unwrap_or(bytes);
            let config = config.strip_prefix(prefix).unwrap_or(config);
            let payload = packet(
                &mut self.packet,
                format,
                pending.reset,
                prefix.len() + config.len() + bytes.len(),
            )?;
            let (start, rest) = payload.split_at_mut(prefix.len());
            start.copy_from_slice(prefix);
            rest[..config.len()].copy_from_slice(config);
            rest[config.len()..].copy_from_slice(bytes);
        }
        Ok((pending, conversion_ns, encode_ns))
    }

    fn deliver(&mut self, client: &mut TcpStream, until: Option<Instant>) -> io::Result<()> {
        if self.pending.is_none() || !self.ready(until)? {
            return Ok(());
        }
        let (job, conversion, encode) = self.collect()?;
        let write = Instant::now();
        client.write_all(&self.packet)?;
        self.idle = Some(Instant::now() + IDLE);
        if let Some(t) = job.timing {
            // wlroots timestamps output commits with CLOCK_MONOTONIC.
            let mut now = libc::timespec {
                tv_sec: 0,
                tv_nsec: 0,
            };
            unsafe { libc::clock_gettime(libc::CLOCK_MONOTONIC, &mut now) };
            let age =
                Duration::new(now.tv_sec as u64, now.tv_nsec as u32).saturating_sub(t.presented);
            eprintln!(
                concat!(
                    "ncu web timing codec={} presented_us={} capture_us={} dma_us={} ",
                    "conversion_ns={} encode_ns={} submit_to_packet_us={} write_us={} ",
                    "age_us={} late_us={} slot={} capture_ahead={} conversion_ahead={}"
                ),
                self.key.0.name(),
                t.presented.as_micros(),
                t.capture.as_micros(),
                t.dma.as_micros(),
                conversion,
                encode,
                (write - job.submitted).as_micros(),
                write.elapsed().as_micros(),
                age.as_micros(),
                t.deadline.elapsed().as_micros(),
                t.slot,
                t.capture_ahead,
                t.conversion_ahead
            );
        }
        Ok(())
    }

    fn wait_input(
        &mut self,
        client: &mut TcpStream,
        fd: RawFd,
        deadline: Option<Instant>,
    ) -> io::Result<()> {
        // Only on an overrun do we have a GPU fence and a capture fd to
        // service together. Bound the delivery delay without spinning or
        // requiring exportable fences. Never wait for damage to send a packet.
        while self.pending.is_some() {
            let now = Instant::now();
            self.deliver(client, Some(now))?;
            if self.pending.is_none() {
                break;
            }
            let check = now + Duration::from_millis(1);
            let end = deadline.map_or(check, |d| d.min(check));
            match wait(client, fd, libc::POLLIN, Some(end)) {
                Err(e) if e.kind() == io::ErrorKind::TimedOut && Some(end) != deadline => continue,
                result => return result,
            }
        }
        if let (None, Some(at)) = (deadline, self.idle) {
            match wait(client, fd, libc::POLLIN, Some(at)) {
                Err(e) if e.kind() == io::ErrorKind::TimedOut => {
                    self.submit(false, true, None)?;
                    self.deliver(client, None)?;
                    self.idle = None;
                }
                result => return result,
            }
        }
        wait(client, fd, libc::POLLIN, deadline)
    }

    pub fn stream(
        mut self,
        client: &mut TcpStream,
        mut capture: Capture,
        node: &str,
        mut pacer: Pacer,
    ) -> io::Result<()> {
        self.idle = Some(Instant::now() + IDLE);
        loop {
            let start = Instant::now();
            let capture_ahead = self.pending.is_some();
            // At low rates the idle deadline may already have passed while
            // pacing. Allow the new damage request two refreshes to respond.
            if let Some(at) = &mut self.idle {
                *at = (*at).max(start + Duration::from_millis(40));
            }
            let frame = capture.next(|fd, deadline| self.wait_input(client, fd, deadline))?;
            let capture_time = start.elapsed();
            let next = pacer.advance(Instant::now());
            let (codec, format, generation) = self.key;
            let reset = (format, generation) != (frame.format, frame.generation);
            if reset {
                // Drain before replacing either the codec session or its imports.
                self.deliver(client, None)?;
                drop(self);
                self = Self::new(&frame, codec, node, pacer.fps)?;
            }
            // One conversion can run ahead. Collect and write its predecessor
            // before reusing the encoder, DPB and mapped output.
            let dma = self.prepare(client, &frame)?;
            let conversion_ahead = self.pending.is_some();
            self.deliver(client, None)?;
            let timing = self.timing.then_some(Timing {
                presented: frame.presented,
                capture: capture_time,
                dma,
                deadline: next,
                slot: frame.slot,
                capture_ahead,
                conversion_ahead,
            });
            self.submit(reset, false, timing)?;
            self.deliver(client, Some(next))?;
            Pacer::wait_until(client, next)?;
        }
    }
}
