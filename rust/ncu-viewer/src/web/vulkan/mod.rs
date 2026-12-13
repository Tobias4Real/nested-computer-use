//! A stream owns its import for exactly one capture allocation. Only the
//! compressed output is mapped. No raw image crosses this FFI boundary.
use super::{
    encoder::{packet, Codec},
    wait,
};
use crate::viewer::stream::{Format, Frame};
use std::{
    ffi::c_void,
    io::{self, Error},
    net::TcpStream,
    os::{fd::AsRawFd, unix::fs::MetadataExt},
    ptr::{self, NonNull},
    time::{Duration, Instant},
};

unsafe extern "C" {
    fn ncu_video_new(
        major: u32,
        minor: u32,
        fd: i32,
        width: u32,
        height: u32,
        stride: u32,
        rgb: bool,
        inverted: bool,
        av1: bool,
        shader: *const u32,
        len: usize,
    ) -> *mut c_void;
    fn ncu_video_encode(
        video: *mut c_void,
        header: *mut *const u8,
        header_len: *mut usize,
        data: *mut *const u8,
        len: *mut usize,
    ) -> bool;
    fn ncu_video_free(video: *mut c_void);
}

pub(super) struct Vulkan {
    raw: NonNull<c_void>,
    key: (Codec, Format, u64),
    packet: Vec<u8>,
}

impl Drop for Vulkan {
    fn drop(&mut self) {
        unsafe { ncu_video_free(self.raw.as_ptr()) }
    }
}

impl Vulkan {
    pub fn packet<'a>(
        current: &'a mut Option<Self>,
        peer: &TcpStream,
        frame: &Frame<'_>,
        codec: Codec,
        node: &str,
    ) -> io::Result<&'a [u8]> {
        let fd = frame
            .dma
            .ok_or_else(|| Error::other("No linear DMA-BUF capture"))?
            .as_raw_fd();
        let key = (codec, frame.format, frame.generation);
        let reset = current.as_ref().map(|e| e.key) != Some(key);
        if reset {
            current.take();
            let dev = std::fs::metadata(node)?.rdev();
            let fmt = frame.format;
            #[repr(align(4))]
            struct Shader<const N: usize>([u8; N]);
            static CODE: Shader<{ include_bytes!("nv12.spv").len() }> =
                Shader(*include_bytes!("nv12.spv"));
            // Vulkan imports a duplicate fd and consumes the shader during setup.
            let raw = unsafe {
                ncu_video_new(
                    libc::major(dev),
                    libc::minor(dev),
                    fd,
                    fmt.width,
                    fmt.height,
                    frame.stride as u32,
                    fmt.rgb,
                    fmt.inverted,
                    codec == Codec::Av1,
                    CODE.0.as_ptr().cast(),
                    CODE.0.len(),
                )
            };
            *current = Some(Self {
                raw: NonNull::new(raw).ok_or_else(|| Error::other("Vulkan Video setup failed"))?,
                key,
                packet: Vec::new(),
            });
        }
        let encoder = current.as_mut().unwrap();
        wait(
            peer,
            fd,
            libc::POLLIN,
            Some(Instant::now() + Duration::from_secs(3)),
        )?;
        let (mut header, mut data) = (ptr::null(), ptr::null());
        let (mut h, mut n) = (0, 0);
        // Both slices belong to the encoder until the next submission or drop.
        unsafe {
            if !ncu_video_encode(encoder.raw.as_ptr(), &mut header, &mut h, &mut data, &mut n) {
                return Err(Error::other("Vulkan Video submission failed"));
            }
            let bytes = std::slice::from_raw_parts(data, n);
            let config = std::slice::from_raw_parts(header, h);
            // Low-overhead AV1 uses one temporal delimiter before the sequence header.
            let prefix: &[u8] = if codec == Codec::Av1 { &[0x12, 0] } else { &[] };
            let bytes = bytes.strip_prefix(prefix).unwrap_or(bytes);
            let config = config.strip_prefix(prefix).unwrap_or(config);
            let payload = packet(
                &mut encoder.packet,
                frame.format,
                reset,
                prefix.len() + config.len() + bytes.len(),
            )?;
            let (start, rest) = payload.split_at_mut(prefix.len());
            start.copy_from_slice(prefix);
            rest[..config.len()].copy_from_slice(config);
            rest[config.len()..].copy_from_slice(bytes);
        }
        Ok(&encoder.packet)
    }
}
