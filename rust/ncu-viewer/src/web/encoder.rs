//! FFmpeg runs only while a desktop is selected. One raw frame in, one IVF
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

pub(super) struct Encoder {
    child: Child,
    format: Format,
    first: bool,
    packet: Vec<u8>,
}

impl Encoder {
    pub fn packet<'a>(
        current: &'a mut Option<Self>,
        peer: &TcpStream,
        frame: Frame<'_>,
        device: &str,
        software: bool,
    ) -> io::Result<&'a [u8]> {
        if current.as_ref().map(|e| e.format) != Some(frame.format) {
            // Release the previous hardware codec before allocating a new one.
            current.take();
            *current = Some(Self::new(frame.format, device, software)?);
        }
        current.as_mut().unwrap().encode(peer, frame)
    }

    fn new(format: Format, device: &str, software: bool) -> io::Result<Self> {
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
            "30",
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
        if software {
            filters.push_str("format=yuv420p");
            command.args([
                "-vf",
                &filters,
                "-c:v",
                "libaom-av1",
                "-usage",
                "realtime",
                "-cpu-used",
                "8",
                "-lag-in-frames",
                "0",
                "-threads",
                "4",
                "-row-mt",
                "1",
            ]);
        } else {
            filters.push_str("format=nv12,hwupload");
            command.args([
                "-vf",
                &filters,
                "-c:v",
                "av1_vaapi",
                "-async_depth",
                "1",
                "-bf",
                "0",
            ]);
        }
        let child = command
            .args([
                "-colorspace",
                "bt709",
                "-b:v",
                "6M",
                "-g",
                "60",
                "-flush_packets",
                "1",
                "-f",
                "ivf",
                "pipe:1",
            ])
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .spawn()?;
        let encoder = Self {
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

    fn encode(&mut self, peer: &TcpStream, frame: Frame<'_>) -> io::Result<&[u8]> {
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
        if self.first {
            let mut header = [0; 32];
            read(&mut header)?;
            if &header[..4] != b"DKIF" || &header[8..12] != b"AV01" {
                return Err(Error::other("Expected AV1 in IVF"));
            }
        }
        let mut header = [0; 12];
        read(&mut header)?;
        let size = u32::from_le_bytes(header[..4].try_into().unwrap()) as usize;
        if !(1..=32 * 1024 * 1024).contains(&size) {
            return Err(Error::other("Invalid IVF packet size"));
        }
        // Wire record: payload length, visible width and height (little
        // endian), decoder reset flag, then one AV1 temporal unit.
        self.packet.resize(9 + size, 0);
        self.packet[..4].copy_from_slice(&header[..4]);
        self.packet[4..6].copy_from_slice(&(self.format.width as u16).to_le_bytes());
        self.packet[6..8].copy_from_slice(&(self.format.height as u16).to_le_bytes());
        self.packet[8] = self.first.into();
        read(&mut self.packet[9..])?;
        self.first = false;
        Ok(&self.packet)
    }
}

impl Drop for Encoder {
    fn drop(&mut self) {
        let _ = self.child.kill();
        let _ = self.child.wait();
    }
}
