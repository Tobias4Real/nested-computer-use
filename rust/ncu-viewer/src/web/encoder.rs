//! FFmpeg runs only while a desktop is selected. One raw frame in, one encoded
//! packet out, with no pending work or unbounded queue on a slow connection.
use super::wait;
use crate::viewer::stream::{Format, Frame};
use std::{
    io::{self, Error, Read, Write},
    net::TcpStream,
    os::fd::AsRawFd,
    process::{Child, Command, Stdio},
    time::{Duration, Instant},
};

#[derive(Clone, Copy, PartialEq)]
pub(super) enum Codec {
    Av1,
    H264,
}

impl Codec {
    pub fn name(self) -> &'static str {
        match self {
            Self::Av1 => "av1",
            Self::H264 => "h264",
        }
    }

    pub fn encoder(self, software: bool) -> &'static str {
        match (self, software) {
            (Self::Av1, false) => "av1_vaapi",
            (Self::Av1, true) => "libaom-av1",
            (Self::H264, false) => "h264_vaapi",
            (Self::H264, true) => "libx264",
        }
    }
}

pub(super) struct Encoder {
    codec: Codec,
    child: Child,
    format: Format,
    first: bool,
    packet: Vec<u8>,
}

impl Encoder {
    pub fn packet<'a>(
        current: &'a mut Option<Self>,
        peer: &TcpStream,
        frame: &Frame<'_>,
        codec: Codec,
        device: &str,
        software: bool,
        fps: u32,
    ) -> io::Result<&'a [u8]> {
        if current.as_ref().map(|e| (e.codec, e.format)) != Some((codec, frame.format)) {
            // Release the previous hardware codec before allocating a new one.
            current.take();
            *current = Some(Self::new(frame.format, codec, device, software, fps)?);
        }
        current.as_mut().unwrap().encode(peer, frame)
    }

    fn new(
        format: Format,
        codec: Codec,
        device: &str,
        software: bool,
        fps: u32,
    ) -> io::Result<Self> {
        let mut command = Command::new("ffmpeg");
        command.args(["-nostdin", "-loglevel", "error"]);
        if !software {
            command.args(["-vaapi_device", device]);
        }
        let size = format!("{}x{}", format.width, format.height);
        command.args([
            "-f",
            "rawvideo",
            "-pixel_format",
            if format.rgb { "rgba" } else { "bgra" },
            "-video_size",
            &size,
            "-framerate",
            &fps.to_string(),
            "-probesize",
            "32",
            "-analyzeduration",
            "0",
            "-threads",
            "1",
            "-i",
            "pipe:0",
            "-filter_threads",
            "1",
        ]);
        let mut filters = String::new();
        if format.inverted {
            filters.push_str("vflip,");
        }
        if format.width % 2 != 0 || format.height % 2 != 0 {
            filters.push_str("pad=ceil(iw/2)*2:ceil(ih/2)*2,");
        }
        // WebCodecs assumes BT.709 for untagged AV1. Match the conversion
        // explicitly so saturated UI colors survive either decoder path.
        filters.push_str("scale=out_color_matrix=bt709,");
        filters.push_str(if software {
            "format=yuv420p"
        } else {
            "format=nv12,hwupload"
        });
        command.args(["-vf", &filters, "-c:v", codec.encoder(software)]);
        if software {
            command.args(["-threads", "4"]);
            match codec {
                Codec::Av1 => command.args([
                    "-usage",
                    "realtime",
                    "-cpu-used",
                    "8",
                    "-lag-in-frames",
                    "0",
                    "-row-mt",
                    "1",
                ]),
                Codec::H264 => command.args([
                    "-profile:v",
                    "baseline",
                    "-preset",
                    "veryfast",
                    "-tune",
                    "zerolatency",
                ]),
            };
        } else {
            command.args(["-async_depth", "1", "-bf", "0"]);
            if codec == Codec::H264 {
                command.args(["-profile:v", "constrained_baseline"]);
            }
        }
        command.args([
            "-colorspace",
            "bt709",
            "-b:v",
            "6M",
            "-g",
            &(fps * 2).to_string(),
            "-flush_packets",
            "1",
        ]);
        match codec {
            Codec::Av1 => command.args(["-f", "ivf", "pipe:1"]),
            // Annex B delimits NAL units, not complete frames. Have FFmpeg
            // prefix each packet with its byte count on the same pipe, before
            // the raw muxer writes it. No lookahead on a static desktop.
            Codec::H264 => command.args([
                "-stats_mux_pre",
                "pipe:1",
                "-stats_mux_pre_fmt",
                "{size}",
                "-f",
                "h264",
                "pipe:1",
            ]),
        };
        let child = command
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .spawn()?;
        let encoder = Self {
            codec,
            child,
            format,
            first: true,
            packet: Vec::new(),
        };
        for fd in [
            encoder.child.stdin.as_ref().unwrap().as_raw_fd(),
            encoder.child.stdout.as_ref().unwrap().as_raw_fd(),
        ] {
            if unsafe { libc::fcntl(fd, libc::F_SETFL, libc::O_NONBLOCK) } < 0 {
                return Err(Error::last_os_error());
            }
        }
        Ok(encoder)
    }

    fn encode(&mut self, peer: &TcpStream, frame: &Frame<'_>) -> io::Result<&[u8]> {
        let deadline = Instant::now() + Duration::from_secs(5);
        let input = self.child.stdin.as_mut().unwrap();
        let row = self.format.width as usize * 4;
        let (chunk, visible) = if row == frame.stride {
            (frame.pixels.len(), frame.pixels.len())
        } else {
            (frame.stride, row)
        };
        for data in frame.pixels.chunks_exact(chunk) {
            let mut bytes = &data[..visible];
            while !bytes.is_empty() {
                match input.write(bytes) {
                    Ok(0) => return Err(Error::other("Encoder closed")),
                    Ok(n) => bytes = &bytes[n..],
                    Err(e) if e.kind() == io::ErrorKind::WouldBlock => {
                        wait(peer, input.as_raw_fd(), libc::POLLOUT, Some(deadline))?
                    }
                    Err(e) => return Err(e),
                }
            }
        }
        let output = self.child.stdout.as_mut().unwrap();
        let mut read = |mut bytes: &mut [u8]| -> io::Result<()> {
            while !bytes.is_empty() {
                match output.read(bytes) {
                    Ok(0) => return Err(Error::other("Encoder closed")),
                    Ok(n) => bytes = &mut bytes[n..],
                    Err(e) if e.kind() == io::ErrorKind::WouldBlock => {
                        wait(peer, output.as_raw_fd(), libc::POLLIN, Some(deadline))?
                    }
                    Err(e) => return Err(e),
                }
            }
            Ok(())
        };
        let size = match self.codec {
            Codec::Av1 => {
                if self.first {
                    let mut header = [0; 32];
                    read(&mut header)?;
                    if &header[..4] != b"DKIF" || &header[8..12] != b"AV01" {
                        return Err(Error::other("Expected AV1 in IVF"));
                    }
                }
                let mut header = [0; 12];
                read(&mut header)?;
                u32::from_le_bytes(header[..4].try_into().unwrap()) as usize
            }
            Codec::H264 => h264_size(&mut read)?,
        };
        read(packet(&mut self.packet, self.format, self.first, size)?)?;
        self.first = false;
        Ok(&self.packet)
    }
}

pub(super) fn packet(
    buf: &mut Vec<u8>,
    format: Format,
    reset: bool,
    size: usize,
) -> io::Result<&mut [u8]> {
    if !(1..=32 * 1024 * 1024).contains(&size) {
        return Err(Error::other("Invalid encoded packet size"));
    }
    // Wire record: payload length, visible width and height (little
    // endian), decoder reset flag, then one complete encoded frame.
    buf.resize(9 + size, 0);
    buf[..4].copy_from_slice(&(size as u32).to_le_bytes());
    buf[4..6].copy_from_slice(&(format.width as u16).to_le_bytes());
    buf[6..8].copy_from_slice(&(format.height as u16).to_le_bytes());
    buf[8] = reset.into();
    Ok(&mut buf[9..])
}

impl Drop for Encoder {
    fn drop(&mut self) {
        let _ = self.child.kill();
        let _ = self.child.wait();
    }
}

// The packet limit is 32 MiB, so allow at most eight decimal digits.
fn h264_size(mut read: impl FnMut(&mut [u8]) -> io::Result<()>) -> io::Result<usize> {
    let mut size = 0;
    for digits in 0..=8 {
        let mut byte = [0];
        read(&mut byte)?;
        match byte[0] {
            b'\n' if size > 0 => return Ok(size),
            b'0'..=b'9' if digits < 8 => size = size * 10 + (byte[0] - b'0') as usize,
            _ => break,
        }
    }
    Err(Error::other("Invalid H.264 packet length"))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn bounded_h264_length_leaves_the_first_nal_intact() {
        let mut stream = &b"1234\n\0\0\0\x01\x67"[..];
        assert_eq!(h264_size(|buf| stream.read_exact(buf)).unwrap(), 1234);
        assert_eq!(stream, b"\0\0\0\x01\x67");
        for mut invalid in ["", "12", "\n", "0\n", "-1\n", "1a\n", "000000000\n"].map(str::as_bytes)
        {
            assert!(h264_size(|buf| invalid.read_exact(buf)).is_err());
        }
    }
}
