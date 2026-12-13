use super::{
    ffi::*,
    ownership::{Lease, Ticket},
    protocol::*,
};
use gtk::{gdk, glib, glib::translate::*, prelude::*};
use std::{
    ffi::c_void,
    fs::File,
    os::fd::{AsRawFd, FromRawFd},
    ptr::null_mut,
    rc::Rc,
    time::Duration,
};
pub struct Device {
    pub raw: *mut c_void,
    _fd: File,
}
impl Device {
    pub fn open(path: &str) -> Option<Rc<Self>> {
        let fd = File::options().read(true).write(true).open(path).ok()?;
        let raw = unsafe { gbm_create_device(fd.as_raw_fd()) };
        (!raw.is_null()).then(|| Rc::new(Self { raw, _fd: fd }))
    }
}
impl Drop for Device {
    fn drop(&mut self) {
        unsafe { gbm_device_destroy(self.raw) }
    }
}
pub struct Allocation {
    pub buffer: *mut Proxy,
    pub bo: *mut c_void,
    pub pixels: *mut c_void,
    pub width: u32,
    pub height: u32,
    pub stride: u32,
    pub format: u32,
    pub fds: Vec<File>,
    pub size: usize,
    _device: Option<Rc<Device>>,
}
impl Drop for Allocation {
    fn drop(&mut self) {
        unsafe {
            if !self.buffer.is_null() {
                wl_buffer_destroy(self.buffer);
            }
            if !self.bo.is_null() {
                gbm_bo_destroy(self.bo);
            }
            if !self.pixels.is_null() {
                munmap(self.pixels, self.size);
            }
        }
    }
}
#[derive(Default)]
pub struct Slot {
    pub allocation: Option<Allocation>,
    pub lease: Lease,
}
impl Slot {
    pub fn clear(&mut self) {
        assert!(!self.lease.busy());
        self.allocation = None;
    }
    pub fn retire(&mut self) {
        let Some(mut allocation) = self.allocation.take() else {
            return;
        };
        // Protocol destruction belongs to the live session, storage retirement
        // may outlive it. This is always called before display disconnect.
        unsafe {
            if !allocation.buffer.is_null() {
                wl_buffer_destroy(allocation.buffer);
                allocation.buffer = null_mut();
            }
        }
        if self.lease.busy() {
            let lease = self.lease.clone();
            let mut retained = Some(allocation);
            glib::timeout_add_local(Duration::from_millis(16), move || {
                if lease.busy() {
                    glib::ControlFlow::Continue
                } else {
                    retained.take();
                    glib::ControlFlow::Break
                }
            });
        }
    }
}
impl Drop for Slot {
    fn drop(&mut self) {
        self.retire();
    }
}
impl Allocation {
    pub unsafe fn shm(
        shm: *mut Proxy,
        width: u32,
        height: u32,
        stride: u32,
        format: u32,
    ) -> Option<Self> {
        if width == 0
            || height == 0
            || width > 16384
            || height > 16384
            || stride < width * 4
            || stride > 131072
            || ![0, 1, 0x34324258, 0x34324241].contains(&format)
        {
            return None;
        }
        let size = stride as usize * height as usize;
        let fd = memfd_create(c"ncu-preview".as_ptr(), 1);
        if fd < 0 {
            return None;
        }
        let fd = File::from_raw_fd(fd);
        fd.set_len(size as u64).ok()?;
        let pixels = mmap(null_mut(), size, 3, 1, fd.as_raw_fd(), 0);
        if pixels as isize == -1 {
            return None;
        }
        let pool = wl_shm_create_pool(shm, fd.as_raw_fd(), size as i32);
        let buffer =
            wl_shm_pool_create_buffer(pool, 0, width as i32, height as i32, stride as i32, format);
        wl_shm_pool_destroy(pool);
        Some(Self {
            buffer,
            pixels,
            width,
            height,
            stride,
            format,
            size,
            bo: null_mut(),
            fds: Vec::new(),
            _device: None,
        })
    }
    pub unsafe fn gpu(
        device: Rc<Device>,
        width: u32,
        height: u32,
        format: u32,
        modifiers: &[u64],
    ) -> Option<Self> {
        if modifiers.is_empty() {
            return None;
        }
        let bo = gbm_bo_create_with_modifiers2(
            device.raw,
            width,
            height,
            format,
            modifiers.as_ptr(),
            modifiers.len() as u32,
            4,
        );
        if bo.is_null() {
            return None;
        }
        let mut allocation = Self {
            buffer: null_mut(),
            bo,
            pixels: null_mut(),
            width,
            height,
            stride: 0,
            format,
            fds: Vec::new(),
            size: 0,
            _device: Some(device),
        };
        let planes = gbm_bo_get_plane_count(bo);
        if !(1..=4).contains(&planes) {
            return None;
        }
        for i in 0..planes {
            let fd = gbm_bo_get_fd_for_plane(bo, i);
            if fd < 0 {
                return None;
            }
            allocation.fds.push(File::from_raw_fd(fd));
        }
        Some(allocation)
    }
    pub unsafe fn gpu_texture(
        &self,
        display: &gdk::Display,
        ticket: Option<Ticket>,
    ) -> Option<gdk::Texture> {
        let b = gdk::DmabufTextureBuilder::new();
        b.set_display(display);
        b.set_width(self.width);
        b.set_height(self.height);
        b.set_fourcc(self.format);
        b.set_modifier(gbm_bo_get_modifier(self.bo));
        b.set_n_planes(self.fds.len() as u32);
        for (i, fd) in self.fds.iter().enumerate() {
            b.set_fd(i as u32, fd.as_raw_fd());
            b.set_stride(i as u32, gbm_bo_get_stride_for_plane(self.bo, i as i32));
            b.set_offset(i as u32, gbm_bo_get_offset(self.bo, i as i32));
        }
        // Use the native destroy callback: its payload is Send and contains no
        // GTK, GBM, Wayland or allocation pointers. GDK owns it only on success.
        unsafe extern "C" fn released(data: *mut c_void) {
            drop(Box::from_raw(data.cast::<Ticket>()));
        }
        let data = ticket
            .map(|t| Box::into_raw(Box::new(t)))
            .unwrap_or(null_mut());
        let mut error = null_mut();
        let texture = gdk::ffi::gdk_dmabuf_texture_builder_build(
            b.to_glib_none().0,
            if data.is_null() { None } else { Some(released) },
            data.cast(),
            &mut error,
        );
        if !error.is_null() {
            let error: glib::Error = from_glib_full(error);
            eprintln!("Preview DMA-BUF import: {error}");
        }
        if texture.is_null() {
            if !data.is_null() {
                drop(Box::from_raw(data));
            }
            None
        } else {
            Some(from_glib_full(texture))
        }
    }
    pub unsafe fn memory_texture(&self, ticket: Ticket, flipped: bool) -> gdk::Texture {
        let format = match self.format {
            1 => gdk::MemoryFormat::B8g8r8x8,
            0x34324258 => gdk::MemoryFormat::R8g8b8x8,
            0 => gdk::MemoryFormat::B8g8r8a8Premultiplied,
            _ => gdk::MemoryFormat::R8g8b8a8Premultiplied,
        };
        let bytes = if flipped {
            let mut copy = vec![0u8; self.size];
            for y in 0..self.height as usize {
                std::ptr::copy_nonoverlapping(
                    self.pixels
                        .cast::<u8>()
                        .add((self.height as usize - y - 1) * self.stride as usize),
                    copy.as_mut_ptr().add(y * self.stride as usize),
                    self.stride as usize,
                );
            }
            drop(ticket);
            glib::Bytes::from_owned(copy)
        } else {
            unsafe extern "C" fn released(data: *mut c_void) {
                drop(Box::from_raw(data.cast::<Ticket>()));
            }
            from_glib_full(glib::ffi::g_bytes_new_with_free_func(
                self.pixels,
                self.size,
                Some(released),
                Box::into_raw(Box::new(ticket)).cast(),
            ))
        };
        gdk::MemoryTexture::new(
            self.width as i32,
            self.height as i32,
            format,
            &bytes,
            self.stride as usize,
        )
        .upcast()
    }
}

impl Allocation {
    pub unsafe fn create_buffer(&self, dmabuf: *mut Proxy, events: &Events) -> *mut Proxy {
        let params = zwp_linux_dmabuf_v1_create_params(dmabuf);
        let modifier = gbm_bo_get_modifier(self.bo);
        for (i, fd) in self.fds.iter().enumerate() {
            zwp_linux_buffer_params_v1_add(
                params,
                fd.as_raw_fd(),
                i as u32,
                gbm_bo_get_offset(self.bo, i as i32),
                gbm_bo_get_stride_for_plane(self.bo, i as i32),
                (modifier >> 32) as u32,
                modifier as u32,
            );
        }
        zwp_linux_buffer_params_v1_listen(params, events);
        zwp_linux_buffer_params_v1_create(
            params,
            self.width as i32,
            self.height as i32,
            self.format,
            0,
        );
        params
    }
}
