//! Loopback-only, one GET per connection. The browser never supplies a broker
//! request, filesystem path, launch command or encoder option.
mod encoder;
mod vulkan;
use crate::{model, viewer::stream::Capture};
use encoder::{Codec, Encoder};
use serde_json::{json, Value};
use std::{
    fs::File,
    io::{self, BufRead, BufReader, Error, Read, Write},
    net::{SocketAddr, TcpListener, TcpStream},
    os::{
        fd::{AsRawFd, RawFd},
        unix::net::UnixStream,
    },
    sync::Arc,
    thread,
    time::{Duration, Instant},
};

#[derive(Clone, Copy, PartialEq)]
enum Backend {
    Auto,
    Vulkan,
    Vaapi,
    Software,
}

struct Server {
    broker: String,
    host: String,
    token: String,
    codecs: &'static [Codec],
    backend: Backend,
    fps: u32,
}

pub fn serve(broker: &str, listen: &str, codec: &str, backend: &str, fps: &str) -> io::Result<()> {
    let fps = fps
        .parse::<u32>()
        .ok()
        .filter(|v| (1..=60).contains(v))
        .ok_or_else(|| Error::other("Expected a frame rate from 1 to 60"))?;
    let codecs: &[Codec] = match codec {
        "auto" => &[Codec::Av1, Codec::H264],
        "av1" => &[Codec::Av1],
        "h264" => &[Codec::H264],
        _ => return Err(Error::other("Unknown web codec")),
    };
    let addr: SocketAddr = listen
        .parse()
        .map_err(|_| Error::other("Expected a loopback IP:port"))?;
    if !addr.ip().is_loopback() {
        return Err(Error::other("Only loopback addresses are supported"));
    }
    let listener = TcpListener::bind(addr)?;
    let address = listener.local_addr()?;
    let host = if address.port() == 80 {
        address.to_string().trim_end_matches(":80").to_owned()
    } else {
        address.to_string()
    };
    let mut random = [0; 32];
    File::open("/dev/urandom")?.read_exact(&mut random)?;
    use std::fmt::Write as _;
    let mut token = String::new();
    for byte in random {
        write!(token, "{byte:02x}").unwrap();
    }
    println!("http://{host}/#{token}");
    let server = Arc::new(Server {
        broker: broker.into(),
        host,
        token,
        codecs,
        fps,
        backend: match backend {
            "auto" => Backend::Auto,
            "vulkan" => Backend::Vulkan,
            "vaapi" => Backend::Vaapi,
            "software" => Backend::Software,
            _ => return Err(Error::other("Unknown web backend")),
        },
    });
    for client in listener.incoming() {
        let client = match client {
            Ok(client) => client,
            Err(e) if e.kind() == io::ErrorKind::ConnectionAborted => continue,
            Err(e) => return Err(e),
        };
        if Arc::strong_count(&server) > 32 {
            continue;
        }
        let server = server.clone();
        thread::spawn(move || {
            if let Err(e) = server.handle(client) {
                if !matches!(
                    e.kind(),
                    io::ErrorKind::BrokenPipe | io::ErrorKind::ConnectionReset
                ) {
                    eprintln!("ncu web: {e}");
                }
            }
        });
    }
    Ok(())
}

// Idle, damage-based capture may wait indefinitely. Also observe TCP FIN so
// switching away always frees the compositor's single preview slot.
fn wait(peer: &TcpStream, fd: RawFd, events: i16, deadline: Option<Instant>) -> io::Result<()> {
    let mut fds = [
        libc::pollfd {
            fd: peer.as_raw_fd(),
            events: libc::POLLIN,
            revents: 0,
        },
        libc::pollfd {
            fd,
            events,
            revents: 0,
        },
    ];
    loop {
        let timeout = deadline.map_or(-1, |t| {
            t.saturating_duration_since(Instant::now())
                .as_nanos()
                .div_ceil(1_000_000) as i32
        });
        let rc = unsafe { libc::poll(fds.as_mut_ptr(), 2, timeout) };
        if rc < 0 {
            let error = Error::last_os_error();
            if error.kind() == io::ErrorKind::Interrupted {
                continue;
            }
            return Err(error);
        }
        if rc == 0 {
            return Err(io::ErrorKind::TimedOut.into());
        }
        if fds[0].revents != 0 {
            return Err(io::ErrorKind::ConnectionReset.into());
        }
        if fds[1].revents & events == 0 {
            return Err(Error::other("Stream descriptor unavailable"));
        }
        return Ok(());
    }
}

// Keep capture starts on an absolute schedule. Small overruns consume
// slack in the next period. Rebase after idle or a stall instead of
// replaying missed ticks in a burst.
struct Pacer {
    fps: u32,
    period: Duration,
    next: Instant,
}

impl Pacer {
    fn new(fps: u32) -> Self {
        Self {
            fps,
            period: Duration::from_secs_f64(1.0 / f64::from(fps)),
            next: Instant::now(),
        }
    }

    // A slow stream may wait a full second. Observe disconnects during
    // that interval so a new viewer can acquire the preview immediately.
    fn wait_until(peer: &TcpStream, next: Instant) -> io::Result<()> {
        if next <= Instant::now() {
            return Ok(());
        }
        // poll ignores the negative descriptor, leaving just the peer.
        match wait(peer, -1, 0, Some(next)) {
            Err(e) if e.kind() == io::ErrorKind::TimedOut => Ok(()),
            result => result,
        }
    }

    fn advance(&mut self, now: Instant) -> Instant {
        self.next += self.period;
        // A capture can span one display refresh. If it just missed
        // its deadline, start the next capture without an extra sleep.
        if now >= self.next + self.period {
            self.next = now + self.period;
        }
        self.next
    }
}

fn headers(
    client: &mut TcpStream,
    status: &str,
    mime: &str,
    stream: Option<(Codec, &str, u32)>,
) -> io::Result<()> {
    write!(client, "HTTP/1.1 {status}\r\n\
        Connection: close\r\n\
        Content-Type: {mime}\r\n\
        Cache-Control: no-store\r\n\
        X-Content-Type-Options: nosniff\r\n\
        Referrer-Policy: no-referrer\r\n\
        Cross-Origin-Resource-Policy: same-origin\r\n\
        Content-Security-Policy: default-src 'self'; frame-ancestors 'none'; base-uri 'none'; object-src 'none'; form-action 'none'\r\n")?;
    if let Some((codec, backend, fps)) = stream {
        write!(
            client,
            "X-NCU-Codec: {}\r\nX-NCU-Backend: {backend}\r\nX-NCU-FPS: {fps}\r\n",
            codec.name()
        )?;
    }
    client.write_all(b"\r\n")
}
fn reject(client: &mut TcpStream, status: &str, message: &str) -> io::Result<()> {
    headers(client, status, "text/plain; charset=utf-8", None)?;
    client.write_all(message.as_bytes())
}

impl Server {
    fn rpc(&self, name: &str, arguments: Value) -> io::Result<Value> {
        let mut socket = UnixStream::connect(&self.broker)?;
        socket.set_read_timeout(Some(Duration::from_secs(8)))?;
        writeln!(
            socket,
            "{}",
            json!({"op":"call","name":name,"arguments":arguments})
        )?;
        let mut line = String::new();
        BufReader::new(socket.take(32 * 1024 * 1024)).read_line(&mut line)?;
        let mut response: Value = serde_json::from_str(&line)?;
        if response["isError"] != false {
            return Err(Error::other("Broker request failed"));
        }
        Ok(response["structuredContent"].take())
    }

    fn sessions(&self) -> io::Result<Vec<Value>> {
        let result = self.rpc("list_sessions", json!({}))?;
        let sessions = result["sessions"]
            .as_array()
            .ok_or_else(|| Error::other("Missing sessions"))?;
        Ok(sessions.iter().filter(|s| !model::terminal(s)).map(|s| json!({
            "id":s["session_id"],"name":s["name"],"task":s["task"],"owner":s["owner"],
            "status":model::state(s),"attention":s["attention"]["message"],"viewable":model::viewable(s)
        })).collect())
    }

    fn manifest(&self, id: &str) -> io::Result<Value> {
        let session = self.rpc("get_session", json!({"session_id":id}))?;
        if !model::viewable(&session) || session["session_id"] != id {
            return Err(Error::other("Session unavailable"));
        }
        let manifest: Value =
            serde_json::from_reader(File::open(model::text(&session, "manifest"))?)?;
        if manifest["id"] != id {
            return Err(Error::other("Session identity changed"));
        }
        Ok(manifest)
    }

    fn handle(&self, mut client: TcpStream) -> io::Result<()> {
        client.set_read_timeout(Some(Duration::from_secs(3)))?;
        client.set_write_timeout(Some(Duration::from_secs(5)))?;
        client.set_nodelay(true)?;
        let mut request = String::new();
        let mut reader = BufReader::new((&client).take(16 * 1024));
        while !request.ends_with("\r\n\r\n") {
            if reader.read_line(&mut request)? == 0 {
                return Ok(());
            }
        }
        let mut lines = request.lines();
        let Some(path) = lines
            .next()
            .and_then(|l| l.strip_prefix("GET "))
            .and_then(|l| l.strip_suffix(" HTTP/1.1"))
        else {
            return reject(&mut client, "400 Bad Request", "Expected GET");
        };
        let mut host = None;
        let mut auth = None;
        let mut supported = "av1,h264";
        for line in lines.take_while(|line| !line.is_empty()) {
            let Some((name, value)) = line.split_once(':') else {
                return reject(&mut client, "400 Bad Request", "Invalid header");
            };
            let value = value.trim();
            match name.to_ascii_lowercase().as_str() {
                "host" => {
                    if host.replace(value).is_some() {
                        return reject(&mut client, "400 Bad Request", "Duplicate host");
                    }
                }
                "x-ncu-codecs" => supported = value,
                "authorization" => auth = value.strip_prefix("Bearer "),
                "origin" if value != format!("http://{}", self.host) => {
                    return reject(&mut client, "403 Forbidden", "Wrong origin")
                }
                _ => {}
            }
        }
        if host != Some(self.host.as_str()) {
            return reject(&mut client, "403 Forbidden", "Wrong host");
        }
        let asset: Option<(&str, &[u8])> = match path {
            "/" => Some(("text/html; charset=utf-8", include_bytes!("index.html"))),
            "/manager.js" => Some((
                "text/javascript; charset=utf-8",
                include_bytes!("manager.js"),
            )),
            "/style.css" => Some(("text/css", include_bytes!("style.css"))),
            "/icon.svg" => Some((
                "image/svg+xml",
                include_bytes!("../../../../assets/ncu-manager.svg"),
            )),
            _ => None,
        };
        if let Some((mime, bytes)) = asset {
            headers(&mut client, "200 OK", mime, None)?;
            return client.write_all(bytes);
        }
        if auth != Some(self.token.as_str()) {
            return reject(
                &mut client,
                "401 Unauthorized",
                "Open the private URL printed by ncu web.",
            );
        }
        if path == "/sessions" {
            let Ok(sessions) = self.sessions() else {
                return reject(
                    &mut client,
                    "503 Service Unavailable",
                    "Cannot reach the session broker.",
                );
            };
            headers(&mut client, "200 OK", "application/json", None)?;
            return serde_json::to_writer(client, &sessions).map_err(Error::other);
        }
        let Some(id) = path
            .strip_prefix("/stream/")
            .filter(|s| s.len() == 32 && s.bytes().all(|b| b.is_ascii_hexdigit()))
        else {
            return reject(&mut client, "404 Not Found", "Unknown request");
        };
        self.stream(client, id, supported)
    }

    fn stream(&self, mut client: TcpStream, id: &str, supported: &str) -> io::Result<()> {
        let mut candidates = self
            .codecs
            .iter()
            .copied()
            .filter(|codec| supported.split(',').any(|name| name.trim() == codec.name()));
        let Some(mut codec) = candidates.next() else {
            return reject(
                &mut client,
                "406 Not Acceptable",
                "This browser cannot decode the configured video codec.",
            );
        };
        let Ok(manifest) = self.manifest(id) else {
            return reject(&mut client, "404 Not Found", "Session unavailable.");
        };
        let node = model::text(&manifest, "render_node");
        let gpu = matches!(self.backend, Backend::Auto | Backend::Vulkan);
        let software = self.backend == Backend::Software;
        let mut capture = match Capture::connect(
            model::text(&manifest, "preview_socket"),
            gpu.then_some(node),
        ) {
            Ok(capture) => capture,
            Err(_) => {
                return reject(
                    &mut client,
                    "409 Conflict",
                    "Cannot connect to this preview.",
                )
            }
        };
        if self.backend == Backend::Vulkan {
            capture.require_dma();
        }
        let mut encoder: Option<Encoder> = None;
        let mut direct: Option<vulkan::Vulkan> = None;
        let initial = (codec, candidates.clone());
        let mut started = false;
        let mut pacer = Pacer::new(self.fps);
        'capture: loop {
            let frame =
                match capture.next(|fd, deadline| wait(&client, fd, libc::POLLIN, deadline)) {
                    Ok(frame) => frame,
                    Err(e) if !started && e.kind() == io::ErrorKind::Unsupported => {
                        return reject(
                            &mut client,
                            "503 Service Unavailable",
                            "Linear DMA-BUF capture unavailable for Vulkan Video.",
                        )
                    }
                    Err(_) if !started => return reject(
                        &mut client,
                        "409 Conflict",
                        "Preview unavailable. Close any other viewer for this session and retry.",
                    ),
                    Err(e) => return Err(e),
                };
            let next = pacer.advance(Instant::now());
            // Negotiate before committing the response. A failed encoder
            // can retry the same frame without reacquiring the preview slot.
            let packet = loop {
                let result = if frame.dma.is_some() {
                    match vulkan::Vulkan::new(&frame, codec, node, self.fps) {
                        Ok(video) => direct.insert(video).first(&mut client, &frame),
                        Err(e) => Err(e),
                    }
                } else {
                    Encoder::packet(
                        &mut encoder,
                        &client,
                        &frame,
                        codec,
                        node,
                        software,
                        self.fps,
                    )
                };
                match result {
                    Ok(packet) => break packet,
                    Err(e) if e.kind() == io::ErrorKind::ConnectionReset => return Ok(()),
                    Err(e) if !started => {
                        direct.take();
                        eprintln!("ncu web: {} failed: {e}", codec.name());
                        if let Some(next) = candidates.next() {
                            codec = next;
                            continue;
                        }
                        if frame.dma.is_some() && self.backend == Backend::Auto {
                            capture.use_shm();
                            (codec, candidates) = initial.clone();
                            continue 'capture;
                        }
                        return reject(
                            &mut client,
                            "503 Service Unavailable",
                            if self.backend == Backend::Vulkan {
                                "Direct Vulkan Video requires linear DMA-BUF capture and a compatible encoder."
                            } else if software {
                                "Software encoding failed. Check the FFmpeg encoders for the selected codecs."
                            } else {
                                "Hardware encoding failed. Check FFmpeg and VA-API or start ncu web --software."
                            },
                        );
                    }
                    Err(e) => return Err(e),
                }
            };
            if !started {
                let backend = if frame.dma.is_some() {
                    // Once advertised, keep the same backend across resizes.
                    capture.require_dma();
                    "vulkan"
                } else if software {
                    "software"
                } else {
                    "vaapi"
                };
                headers(
                    &mut client,
                    "200 OK",
                    "application/octet-stream",
                    Some((codec, backend, self.fps)),
                )?;
                started = true;
            }
            client.write_all(packet)?;
            Pacer::wait_until(&client, next)?;
            if let Some(video) = direct {
                return video.stream(&mut client, capture, node, pacer);
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn pacing_does_not_accumulate_wakeup_delay() {
        for fps in [1, 24, 30, 50, 60] {
            let mut pacer = Pacer::new(fps);
            let start = pacer.next;
            for tick in 1..=90 {
                let late = start + pacer.period * (tick - 1) + Duration::from_millis(6);
                assert_eq!(pacer.advance(late), start + pacer.period * tick);
            }
        }
    }

    #[test]
    fn one_slow_refresh_does_not_add_another_frame_of_sleep() {
        let mut pacer = Pacer::new(60);
        let start = pacer.next;
        let ready = start + Duration::from_millis(18);
        assert!(pacer.advance(ready) <= ready);
        assert_eq!(pacer.advance(ready), start + pacer.period * 2);
    }

    #[test]
    fn pacing_resumes_without_a_backlog_after_idle() {
        let mut pacer = Pacer::new(30);
        let resumed = Instant::now() + Duration::from_secs(60);
        assert_eq!(pacer.advance(resumed), resumed + pacer.period);
        let stalled = resumed + pacer.period * 3;
        assert_eq!(pacer.advance(stalled), stalled + pacer.period);
    }
}
