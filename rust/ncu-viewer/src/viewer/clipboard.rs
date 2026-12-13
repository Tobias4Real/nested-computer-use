use super::*;
use std::{
    ffi::{CStr, CString},
    os::fd::OwnedFd,
    sync::Arc,
};

const MAX_TEXT_BYTES: usize = 1024 * 1024;
const READ_TIMEOUT: Duration = Duration::from_secs(5);
const PASTE_IDLE_TIMEOUT: Duration = Duration::from_secs(5);
const MAX_PASTES: usize = 8;
const MIME_TYPES: [&CStr; 3] = [c"text/plain;charset=utf-8", c"UTF8_STRING", c"text/plain"];

#[derive(Clone, Copy)]
enum Direction {
    ToSession,
    ToHost,
}

enum Transfer {
    Start(Direction),
    Read(Reading),
    PublishHost(String),
}

struct Pending {
    // The connection generation identifies the selected preview, even on reconnect.
    generation: u64,
    epoch: Option<u32>,
    transfer: Transfer,
}

struct Offer {
    proxy: *mut Proxy,
    mime: Option<(usize, CString)>,
}

impl Default for Offer {
    fn default() -> Self {
        Self {
            proxy: null_mut(),
            mime: None,
        }
    }
}

impl Offer {
    unsafe fn clear(&mut self) {
        if !self.proxy.is_null() {
            ext_data_control_offer_v1_destroy(self.proxy);
        }
        *self = Self::default();
    }
}

struct Reading {
    direction: Direction,
    cancel: gio::Cancellable,
    timeout: Option<glib::SourceId>,
}

impl Drop for Reading {
    fn drop(&mut self) {
        if let Some(timeout) = self.timeout.take() {
            timeout.remove();
        }
        self.cancel.cancel();
    }
}

#[derive(Debug, PartialEq, Eq)]
enum ReadError {
    NoText,
    TooLarge,
    InvalidText,
    Io,
}

impl ReadError {
    fn message(self, direction: Direction) -> &'static str {
        match (self, direction) {
            (Self::NoText, Direction::ToSession) => "No text on the host clipboard",
            (Self::NoText, Direction::ToHost) => "No text on the session clipboard",
            (Self::TooLarge, _) => "Clipboard text exceeds 1 MiB",
            (Self::InvalidText, _) => "Clipboard does not contain valid UTF-8 text",
            (Self::Io, Direction::ToSession) => "Could not read text from the host clipboard",
            (Self::Io, Direction::ToHost) => "Could not read text from the session clipboard",
        }
    }
}

struct Selection {
    proxy: *mut Proxy,
    text: Arc<[u8]>,
}

struct PasteBytes {
    text: Arc<[u8]>,
    offset: usize,
}

impl AsRef<[u8]> for PasteBytes {
    fn as_ref(&self) -> &[u8] {
        &self.text[self.offset..]
    }
}

fn write_paste(
    stream: gio::UnixOutputStream,
    cancel: gio::Cancellable,
    bytes: PasteBytes,
    complete: impl FnOnce() + 'static,
) {
    let priority = glib::Priority::DEFAULT;
    let idle_cancel = cancel.clone();
    let idle = glib::timeout_source_new(PASTE_IDLE_TIMEOUT, None, priority, move || {
        idle_cancel.cancel();
        glib::ControlFlow::Break
    });
    idle.attach(Some(&glib::MainContext::ref_thread_default()));
    let output = stream.clone();
    let request = cancel.clone();
    stream.write_async(bytes, priority, Some(&cancel), move |result| {
        idle.destroy();
        if let Ok((mut bytes, count)) = result {
            bytes.offset += count;
            if count > 0 && !bytes.as_ref().is_empty() && !request.is_cancelled() {
                // Only a successful write starts a new idle interval.
                write_paste(output, request, bytes, complete);
                return;
            }
        }
        output.close_async(priority, gio::Cancellable::NONE, move |_| complete());
    });
}

pub(super) struct Clipboard {
    pub(super) send: gtk::Button,
    pub(super) get: gtk::Button,
    toasts: adw::ToastOverlay,
    manager: *mut Proxy,
    device: *mut Proxy,
    new_offer: Offer,
    selection_offer: Offer,
    source: Option<Selection>,
    pastes: Vec<gio::Cancellable>,
    publication: Option<Selection>,
    pending: Option<Pending>,
    sync: *mut Proxy,
    return_sync: *mut Proxy,
}

impl Clipboard {
    pub(super) fn new(toasts: &adw::ToastOverlay) -> Self {
        let button = |icon, label| {
            let button = gtk::Button::builder()
                .icon_name(icon)
                .tooltip_text(label)
                .focus_on_click(false)
                .sensitive(false)
                .build();
            button.update_property(&[gtk::accessible::Property::Label(label)]);
            button
        };
        Self {
            send: button("document-send-symbolic", "Send clipboard to session"),
            get: button("edit-copy-symbolic", "Get clipboard from session"),
            toasts: toasts.clone(),
            manager: null_mut(),
            device: null_mut(),
            new_offer: Offer::default(),
            selection_offer: Offer::default(),
            source: None,
            pastes: Vec::new(),
            publication: None,
            pending: None,
            sync: null_mut(),
            return_sync: null_mut(),
        }
    }

    pub(super) fn connect_buttons(core: &Rc<RefCell<Core>>) {
        let clipboard = &core.borrow().clipboard;
        for (button, direction) in [
            (&clipboard.send, Direction::ToSession),
            (&clipboard.get, Direction::ToHost),
        ] {
            let weak = Rc::downgrade(core);
            button.connect_clicked(move |_| {
                let Some(core) = weak.upgrade() else {
                    return;
                };
                let picture = {
                    let core = core.borrow();
                    if !core.clipboard_available() {
                        return;
                    }
                    core.picture.clone()
                };
                picture.grab_focus();
                let mut core = core.borrow_mut();
                core.resume_control();
                core.queue_clipboard(direction);
            });
        }
    }

    pub(super) unsafe fn bind(&mut self, registry: *mut Proxy, name: u32) {
        self.manager = bind(
            registry,
            name,
            &raw const ext_data_control_manager_v1_interface,
            1,
        );
    }

    pub(super) unsafe fn connect_device(&mut self, seat: *mut Proxy, events: &Events) {
        if !self.manager.is_null() {
            self.device = ext_data_control_manager_v1_get_data_device(self.manager, seat);
            ext_data_control_device_v1_listen(self.device, events);
        }
    }

    fn notify(&self, message: &str) {
        let toast = adw::Toast::new(message);
        toast.set_timeout(3);
        self.toasts.add_toast(toast);
    }

    fn cancel(&mut self) {
        self.pending.take();
        unsafe { destroy(&mut self.sync) };
    }

    unsafe fn clear_source(&mut self) {
        if let Some(source) = self.source.take() {
            ncu_clipboard_source_v1_destroy(source.proxy);
        }
    }

    unsafe fn revoke(&mut self) {
        self.cancel();
        self.clear_source();
        for paste in self.pastes.drain(..) {
            paste.cancel();
        }
    }

    unsafe fn clear_device(&mut self) {
        self.revoke();
        self.new_offer.clear();
        self.selection_offer.clear();
        if !self.device.is_null() {
            ext_data_control_device_v1_destroy(self.device);
            self.device = null_mut();
        }
    }

    pub(super) unsafe fn disconnect(&mut self) {
        self.clear_device();
        if let Some(source) = self.publication.take() {
            ncu_clipboard_source_v1_destroy(source.proxy);
        }
        destroy(&mut self.return_sync);
        if !self.manager.is_null() {
            ext_data_control_manager_v1_destroy(self.manager);
            self.manager = null_mut();
        }
    }
}

fn nonblocking(fd: &OwnedFd) -> bool {
    unsafe { glib::ffi::g_unix_set_fd_nonblocking(fd.as_raw_fd(), 1, null_mut()) != 0 }
}

fn mime_rank(mime: &str) -> Option<usize> {
    MIME_TYPES
        .iter()
        .position(|supported| mime.eq_ignore_ascii_case(supported.to_str().unwrap()))
}

fn read_text(
    stream: gio::InputStream,
    cancel: &gio::Cancellable,
    complete: impl FnOnce(Result<String, ReadError>) + 'static,
) {
    let priority = glib::Priority::DEFAULT;
    let close = stream.clone();
    stream.read_all_async(
        vec![0u8; MAX_TEXT_BYTES + 1],
        priority,
        Some(cancel),
        move |result| {
            close.close_async(priority, gio::Cancellable::NONE, |_| {});
            let text = match result {
                Ok((_, count, _)) if count > MAX_TEXT_BYTES => Err(ReadError::TooLarge),
                Ok((mut bytes, count, None)) => {
                    bytes.truncate(count);
                    String::from_utf8(bytes)
                        .ok()
                        .filter(|text| !text.contains('\0'))
                        .ok_or(ReadError::InvalidText)
                }
                _ => Err(ReadError::Io),
            };
            complete(text);
        },
    );
}

impl Core {
    fn clipboard_send_supported(&self) -> bool {
        !self.session().control.is_null()
            && unsafe { wl_proxy_get_version(self.session().control) >= 6 }
    }

    fn clipboard_available(&self) -> bool {
        self.state == ConnectionState::Ready
            && self.manual.mode == 0
            && self.clipboard.return_sync.is_null()
            && !self.clipboard.device.is_null()
    }

    pub(super) fn update_clipboard_buttons(&self) {
        let available = self.clipboard_available()
            && self.clipboard.pending.is_none()
            && self.clipboard.publication.is_none();
        self.clipboard.get.set_sensitive(available);
        self.clipboard
            .send
            .set_sensitive(available && self.clipboard_send_supported());
    }

    fn finish_clipboard(&mut self, message: &str) {
        self.clipboard.cancel();
        self.update_clipboard_buttons();
        self.clipboard.notify(message);
    }

    fn queue_clipboard(&mut self, direction: Direction) {
        if !self.clipboard_available()
            || self.clipboard.pending.is_some()
            || self.clipboard.publication.is_some()
            || (matches!(direction, Direction::ToSession) && !self.clipboard_send_supported())
        {
            return;
        }
        self.clipboard.pending = Some(Pending {
            generation: self.generation,
            epoch: None,
            transfer: Transfer::Start(direction),
        });
        self.update_clipboard_buttons();
        // Keyboard navigation to the buttons can disarm manual input.
        // Process that epoch change before starting the transfer.
        self.clipboard_barrier();
    }

    fn clipboard_barrier(&mut self) {
        unsafe {
            self.clipboard.sync = wl_display_sync(self.session().remote);
            wl_callback_listen(self.clipboard.sync, &self.session().events);
        }
        self.flush();
    }

    pub(super) unsafe fn clipboard_return(&mut self) {
        self.clipboard.revoke();
        destroy(&mut self.clipboard.return_sync);
        self.clipboard.return_sync = wl_display_sync(self.session().remote);
        wl_callback_listen(self.clipboard.return_sync, &self.session().events);
        self.update_clipboard_buttons();
    }

    pub(super) unsafe fn clipboard_state_changed(&mut self) {
        if self.manual.mode != 0 {
            self.clipboard.revoke();
        } else if !self.clipboard_available()
            || self
                .clipboard
                .pending
                .as_ref()
                .and_then(|pending| pending.epoch)
                .is_some_and(|epoch| epoch != self.manual.epoch)
        {
            self.clipboard.cancel();
        }
    }

    fn clipboard_transfer_valid(&self, pending: &Pending) -> bool {
        self.clipboard_available()
            && self.window.is_active()
            && pending.generation == self.generation
            && pending.epoch.is_none_or(|epoch| epoch == self.manual.epoch)
    }

    fn begin_clipboard_read(
        &mut self,
        pending: Pending,
        direction: Direction,
    ) -> (
        gio::Cancellable,
        impl FnOnce(Result<String, ReadError>) + 'static,
    ) {
        let cancel = gio::Cancellable::new();
        let weak = self.weak.clone();
        let timeout = glib::timeout_add_local_once(READ_TIMEOUT, move || {
            if let Some(core) = weak.upgrade() {
                let mut core = core.borrow_mut();
                if let Some(Pending {
                    transfer: Transfer::Read(read),
                    ..
                }) = &mut core.clipboard.pending
                {
                    // This source is already being dispatched.
                    read.timeout.take();
                    core.finish_clipboard("Clipboard read timed out");
                }
            }
        });
        self.clipboard.pending = Some(Pending {
            transfer: Transfer::Read(Reading {
                direction,
                cancel: cancel.clone(),
                timeout: Some(timeout),
            }),
            ..pending
        });
        let weak = self.weak.clone();
        let request = cancel.clone();
        (cancel, move |result| {
            let Some(core) = weak.upgrade() else {
                return;
            };
            let mut core = core.borrow_mut();
            if !matches!(
                &core.clipboard.pending,
                Some(Pending { transfer: Transfer::Read(read), .. }) if read.cancel == request
            ) {
                return;
            }
            match result {
                Ok(text) => match direction {
                    Direction::ToSession => core.set_session_clipboard(text),
                    Direction::ToHost => core.publish_host_clipboard(text),
                },
                Err(error) => core.finish_clipboard(error.message(direction)),
            }
        })
    }

    fn read_host_clipboard(&mut self, pending: Pending) {
        let (cancel, complete) = self.begin_clipboard_read(pending, Direction::ToSession);
        let mime_types = MIME_TYPES.map(|mime| mime.to_str().unwrap());
        let read_cancel = cancel.clone();
        self.window.clipboard().read_async(
            &mime_types,
            glib::Priority::DEFAULT,
            Some(&cancel),
            move |result| match result {
                Ok((stream, _)) => read_text(stream, &read_cancel, complete),
                Err(error) if error.matches(gio::IOErrorEnum::NotSupported) => {
                    complete(Err(ReadError::NoText));
                }
                Err(_) => complete(Err(ReadError::Io)),
            },
        );
    }

    fn read_session_clipboard(&mut self, pending: Pending) {
        let offer = &self.clipboard.selection_offer;
        let Some((_, mime)) = offer.mime.as_ref() else {
            self.finish_clipboard("No text on the session clipboard");
            return;
        };
        // g_unix_open_pipe expects FD_CLOEXEC. The source application keeps its
        // normal blocking write end, while GIO can wait on the read end.
        const FD_CLOEXEC: i32 = 1;
        let Ok((read, write)) = glib::unix_open_pipe(FD_CLOEXEC) else {
            self.finish_clipboard("Could not open the clipboard transfer pipe");
            return;
        };
        let (read, write) = unsafe { (OwnedFd::from_raw_fd(read), OwnedFd::from_raw_fd(write)) };
        unsafe {
            ext_data_control_offer_v1_receive(offer.proxy, mime.as_ptr(), write.as_raw_fd());
        }
        drop(write);
        let stream = unsafe { gio::UnixInputStream::take_fd(read) };
        let (cancel, complete) = self.begin_clipboard_read(pending, Direction::ToHost);
        read_text(stream.upcast(), &cancel, complete);
        self.flush();
    }

    fn publish_host_clipboard(&mut self, text: String) {
        let Some(pending) = self.clipboard.pending.take() else {
            return;
        };
        if !self.clipboard_transfer_valid(&pending) {
            self.update_clipboard_buttons();
            return;
        }
        self.clipboard.pending = Some(Pending {
            transfer: Transfer::PublishHost(text),
            ..pending
        });
        // Observe ownership changes already processed by the compositor before
        // publishing an asynchronous read to the host clipboard.
        self.clipboard_barrier();
    }

    fn set_session_clipboard(&mut self, text: String) {
        let Some(pending) = self.clipboard.pending.take() else {
            return;
        };
        let Some(epoch) = pending
            .epoch
            .filter(|_| self.clipboard_transfer_valid(&pending))
        else {
            self.update_clipboard_buttons();
            return;
        };
        let proxy = unsafe {
            let proxy = ncu_control_v1_set_clipboard(self.session().control, epoch);
            ncu_clipboard_source_v1_listen(proxy, &self.session().events);
            proxy
        };
        // A submitted selection may already have displaced the old one.
        // Keep its source until the compositor answers or the connection closes.
        self.clipboard.publication = Some(Selection {
            proxy,
            text: text.into_bytes().into(),
        });
        self.flush();
    }

    unsafe fn clipboard_synced(&mut self) {
        destroy(&mut self.clipboard.sync);
        let Some(mut pending) = self.clipboard.pending.take() else {
            return;
        };
        self.update_clipboard_buttons();
        if !self.clipboard_transfer_valid(&pending) {
            return;
        }
        match pending.transfer {
            Transfer::Start(direction) => {
                pending.epoch = Some(self.manual.epoch);
                match direction {
                    Direction::ToSession => self.read_host_clipboard(pending),
                    Direction::ToHost => self.read_session_clipboard(pending),
                }
                self.update_clipboard_buttons();
            }
            Transfer::PublishHost(text) => {
                self.window.clipboard().set_text(&text);
                self.clipboard.notify("Copied text to the host clipboard");
            }
            _ => {}
        }
    }

    fn serve_paste(&mut self, object: *mut Proxy, fd: OwnedFd) {
        let Some(source) = self
            .clipboard
            .source
            .as_ref()
            .filter(|source| source.proxy == object)
        else {
            return;
        };
        if self.clipboard.pastes.len() >= MAX_PASTES || !nonblocking(&fd) {
            return;
        }
        let stream = unsafe { gio::UnixOutputStream::take_fd(fd) };
        let cancel = gio::Cancellable::new();
        self.clipboard.pastes.push(cancel.clone());
        let request = cancel.clone();
        let weak = self.weak.clone();
        // The operation owns its snapshot even when the selection is replaced.
        let bytes = PasteBytes {
            text: source.text.clone(),
            offset: 0,
        };
        write_paste(stream, cancel, bytes, move || {
            if let Some(core) = weak.upgrade() {
                core.borrow_mut()
                    .clipboard
                    .pastes
                    .retain(|paste| paste != &request);
            }
        });
    }

    pub(super) unsafe fn clipboard_event(&mut self, event: Event) {
        use Event::*;
        match event {
            WlCallbackDone { object, .. } if object == self.clipboard.sync => {
                self.clipboard_synced()
            }
            WlCallbackDone { object, .. } if object == self.clipboard.return_sync => {
                destroy(&mut self.clipboard.return_sync);
                self.update_clipboard_buttons();
            }
            ExtDataControlDeviceV1DataOffer { object, id } => {
                if object == self.clipboard.device {
                    self.clipboard.new_offer.clear();
                    self.clipboard.new_offer.proxy = id;
                } else {
                    ext_data_control_offer_v1_destroy(id);
                }
            }
            ExtDataControlOfferV1Offer { object, mime_type } => {
                let offer = &mut self.clipboard.new_offer;
                if object == offer.proxy {
                    if let Some(rank) = mime_rank(&mime_type) {
                        if offer.mime.as_ref().is_none_or(|(best, _)| rank < *best) {
                            offer.mime = Some((rank, CString::new(mime_type).unwrap()));
                        }
                    }
                }
            }
            ExtDataControlDeviceV1Selection { object, id } if object == self.clipboard.device => {
                let clipboard = &mut self.clipboard;
                clipboard.selection_offer.clear();
                if !id.is_null() && id == clipboard.new_offer.proxy {
                    clipboard.selection_offer = std::mem::take(&mut clipboard.new_offer);
                }
                if matches!(
                    &clipboard.pending,
                    Some(Pending {
                        transfer: Transfer::Read(Reading {
                            direction: Direction::ToHost,
                            ..
                        }) | Transfer::PublishHost(_),
                        ..
                    })
                ) {
                    self.finish_clipboard("Session clipboard changed. Try copying again.");
                }
            }
            ExtDataControlDeviceV1PrimarySelection { object, id }
                if object == self.clipboard.device && !id.is_null() =>
            {
                if id == self.clipboard.new_offer.proxy {
                    self.clipboard.new_offer.clear();
                }
            }
            ExtDataControlDeviceV1Finished { object } if object == self.clipboard.device => {
                self.clipboard.clear_device();
                self.update_clipboard_buttons();
            }
            NcuClipboardSourceV1Published { object, accepted }
                if self
                    .clipboard
                    .publication
                    .as_ref()
                    .is_some_and(|source| source.proxy == object) =>
            {
                let source = self.clipboard.publication.take().unwrap();
                // Returning control still releases a selection if the compositor
                // applied it just before processing the return request.
                if accepted != 0 && self.clipboard_available() {
                    self.clipboard.clear_source();
                    self.clipboard.source = Some(source);
                    self.clipboard
                        .notify("Text is ready to paste in the session");
                } else {
                    ncu_clipboard_source_v1_destroy(source.proxy);
                    if accepted == 0 && self.clipboard_available() {
                        self.clipboard
                            .notify("Session control changed. Try sending the clipboard again.");
                    }
                }
                self.update_clipboard_buttons();
            }
            NcuClipboardSourceV1Cancelled { object } => {
                if self
                    .clipboard
                    .source
                    .as_ref()
                    .is_some_and(|source| source.proxy == object)
                {
                    self.clipboard.clear_source();
                }
            }
            NcuClipboardSourceV1Send { object, fd } => self.serve_paste(object, fd),
            _ => {}
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::{cell::Cell, io::Read, os::unix::net::UnixStream, time::Instant};

    #[track_caller]
    fn spin(mut check: impl FnMut() -> bool) {
        let context = glib::MainContext::ref_thread_default();
        let deadline = Instant::now() + Duration::from_secs(8);
        while !check() {
            assert!(Instant::now() < deadline, "clipboard test timed out");
            context.iteration(false);
            std::thread::sleep(Duration::from_millis(1));
        }
    }

    #[test]
    fn oversized_stream_is_rejected_without_waiting_for_eof() {
        let context = glib::MainContext::new();
        context
            .with_thread_default(|| {
                let (reader, mut writer) = UnixStream::pair().unwrap();
                writer
                    .set_read_timeout(Some(Duration::from_secs(10)))
                    .unwrap();
                let writer = std::thread::spawn(move || {
                    writer.write_all(&vec![b'x'; MAX_TEXT_BYTES + 1]).unwrap();
                    // Leave the selection open until the reader closes its end.
                    assert_eq!(writer.read(&mut [0]).unwrap(), 0);
                });
                let input = unsafe { gio::UnixInputStream::take_fd(reader) };
                let result = Rc::new(Cell::new(None));
                let done = result.clone();
                read_text(input.upcast(), &gio::Cancellable::new(), move |text| {
                    done.set(Some(text));
                });
                spin(|| match result.take() {
                    Some(text) => {
                        assert_eq!(text, Err(ReadError::TooLarge));
                        true
                    }
                    None => false,
                });
                spin(|| writer.is_finished());
                writer.join().unwrap();
            })
            .unwrap();
    }

    fn begin_host_read(core: &mut Core) {
        core.clipboard.pending = Some(Pending {
            generation: core.generation,
            epoch: Some(core.manual.epoch),
            transfer: Transfer::Read(Reading {
                direction: Direction::ToSession,
                cancel: gio::Cancellable::new(),
                timeout: None,
            }),
        });
    }

    #[test]
    #[ignore = "requires disposable host/session; run tests/viewer_interop.py"]
    fn native_clipboard_publication_and_paste_lifetime() {
        gtk::init().unwrap();
        let endpoint = std::env::var("NCU_INTEROP_ENDPOINT").unwrap();
        let node = std::env::var("NCU_INTEROP_NODE").unwrap();
        let manifest = std::env::var("NCU_INTEROP_SESSION").unwrap();
        let cli = std::env::var("NCU_INTEROP_CLI").unwrap();
        let window = gtk::Window::new();
        let viewer = Viewer::new(&window, true, &adw::ToastOverlay::new()).unwrap();
        window.set_child(Some(&viewer.picture));
        window.present();
        viewer
            .connect(&endpoint, "clipboard-interop", &node)
            .unwrap();
        spin(|| {
            viewer.ready()
                && window.is_active()
                && viewer
                    .core
                    .borrow()
                    .clipboard
                    .selection_offer
                    .mime
                    .is_some()
        });
        let original_offer = viewer.core.borrow().clipboard.selection_offer.proxy;

        viewer.core.borrow_mut().take_control();
        spin(|| viewer.core.borrow().manual.mode == 0);
        let stale_epoch = viewer.core.borrow().manual.epoch;
        let output = std::process::Command::new(cli)
            .args(["mode", "--session", &manifest, "agent"])
            .output()
            .unwrap();
        assert!(output.status.success(), "{:?}", output);

        let reject_stale = || {
            let reply = Box::new(Events::default());
            let source = {
                let mut core = viewer.core.borrow_mut();
                unsafe {
                    let source = ncu_control_v1_set_clipboard(core.session().control, stale_epoch);
                    ncu_clipboard_source_v1_listen(source, &reply);
                    core.flush();
                    source
                }
            };
            spin(|| !reply.0.borrow().is_empty());
            assert!(matches!(
                &reply.0.borrow()[..],
                [Event::NcuClipboardSourceV1Published { accepted: 0, .. }]
            ));
            unsafe { ncu_clipboard_source_v1_destroy(source) };
            assert_eq!(
                viewer.core.borrow().clipboard.selection_offer.proxy,
                original_offer
            );
        };
        // The GUI has yet to dispatch the external ownership change.
        assert_eq!(viewer.core.borrow().manual.mode, 0);
        reject_stale();
        assert_eq!(viewer.core.borrow().manual.mode, 1);
        viewer.core.borrow_mut().take_control();
        spin(|| viewer.core.borrow().manual.mode == 0);
        reject_stale(); // Correct mode, stale epoch.

        window.clipboard().set_text(&"x".repeat(MAX_TEXT_BYTES + 1));
        {
            let mut core = viewer.core.borrow_mut();
            core.queue_clipboard(Direction::ToSession);
        }
        spin(|| viewer.core.borrow().clipboard.pending.is_none());
        assert!(viewer.core.borrow().clipboard.publication.is_none());
        assert_eq!(
            viewer.core.borrow().clipboard.selection_offer.proxy,
            original_offer
        );

        let submit = |text: &str| {
            let mut core = viewer.core.borrow_mut();
            begin_host_read(&mut core);
            core.set_session_clipboard(text.to_owned());
        };
        let wait_published = |text: &str| {
            spin(|| {
                let core = viewer.core.borrow();
                core.clipboard.publication.is_none()
                    && core
                        .clipboard
                        .source
                        .as_ref()
                        .is_some_and(|source| source.text.as_ref() == text.as_bytes())
            });
        };
        let begin_paste = || {
            let active = viewer.core.borrow().clipboard.pastes.len();
            let (reader, writer) = UnixStream::pair().unwrap();
            reader.set_nonblocking(true).unwrap();
            {
                let mut core = viewer.core.borrow_mut();
                let offer = &core.clipboard.selection_offer;
                unsafe {
                    ext_data_control_offer_v1_receive(
                        offer.proxy,
                        offer.mime.as_ref().unwrap().1.as_ptr(),
                        writer.as_raw_fd(),
                    );
                }
                core.flush();
            }
            drop(writer);
            spin(|| viewer.core.borrow().clipboard.pastes.len() > active);
            reader
        };
        let drain_paste = |mut reader: UnixStream| {
            let mut received = Vec::new();
            spin(|| match reader.read_to_end(&mut received) {
                Ok(_) => true,
                Err(error) if error.kind() == std::io::ErrorKind::WouldBlock => false,
                Err(error) => panic!("{error}"),
            });
            received
        };
        let payload = "old selection\n".repeat(70_000);
        submit(&payload);
        wait_published(&payload);
        let mut reader = begin_paste();

        // Withhold the replacement's reply as the older paste drains slowly.
        // Its writes must survive more than one idle interval in total.
        viewer
            .core
            .borrow_mut()
            .session
            .as_mut()
            .unwrap()
            .source
            .take()
            .unwrap()
            .remove();
        submit("new selection");
        let resume_at = Instant::now() + PASTE_IDLE_TIMEOUT + Duration::from_millis(200);
        let mut received = Vec::new();
        let mut next_read = Instant::now();
        spin(|| {
            let now = Instant::now();
            if now >= next_read {
                next_read = now + Duration::from_millis(400);
                let mut chunk = [0; 32 * 1024];
                match reader.read(&mut chunk) {
                    Ok(0) => panic!("slow paste closed before draining"),
                    Ok(count) => received.extend_from_slice(&chunk[..count]),
                    Err(error) if error.kind() == std::io::ErrorKind::WouldBlock => {}
                    Err(error) => panic!("{error}"),
                }
            }
            now >= resume_at
        });
        {
            let mut core = viewer.core.borrow_mut();
            assert!(core.clipboard.publication.is_some());
            assert_eq!(core.clipboard.pastes.len(), 1);
            core.install_source();
        }
        wait_published("new selection");
        received.extend(drain_paste(reader));
        assert_eq!(received, payload.as_bytes());

        submit(&payload);
        wait_published(&payload);
        let stalled: Vec<_> = (0..MAX_PASTES).map(|_| begin_paste()).collect();
        assert_eq!(viewer.core.borrow().clipboard.pastes.len(), MAX_PASTES);
        spin(|| viewer.core.borrow().clipboard.pastes.is_empty());
        for reader in stalled {
            assert!(drain_paste(reader).len() < payload.len());
        }
        assert_eq!(drain_paste(begin_paste()), payload.as_bytes());
        spin(|| viewer.core.borrow().clipboard.pastes.is_empty());

        let reader = begin_paste();
        viewer.core.borrow_mut().return_control();
        spin(|| viewer.core.borrow().manual.mode == 1);
        assert!(drain_paste(reader).len() < payload.len());
        assert!(viewer.core.borrow().clipboard.pastes.is_empty());

        viewer.disconnect();
        window.destroy();
    }
}
