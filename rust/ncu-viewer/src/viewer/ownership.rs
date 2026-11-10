//! Renderer threads own release tickets only. Native allocations and protocol
//! objects stay on GTK's thread, including retirement after viewer teardown.
use std::sync::{
    atomic::{AtomicBool, Ordering},
    Arc,
};
#[derive(Clone, Default)]
pub struct Lease(Arc<AtomicBool>);
impl Lease {
    pub fn busy(&self) -> bool {
        self.0.load(Ordering::Acquire)
    }
    pub fn acquire(&self) -> Ticket {
        assert!(
            !self.0.swap(true, Ordering::AcqRel),
            "buffer already in use"
        );
        Ticket(self.0.clone())
    }
}
pub struct Ticket(Arc<AtomicBool>);
#[cfg(test)]
thread_local! {
    static RELEASE_HOOK: std::cell::RefCell<Option<Box<dyn FnOnce()>>> = std::cell::RefCell::new(None);
}
impl Drop for Ticket {
    fn drop(&mut self) {
        self.0.store(false, Ordering::Release);
        #[cfg(test)]
        RELEASE_HOOK.with(|hook| {
            if let Some(hook) = hook.borrow_mut().take() {
                hook();
            }
        });
    }
}
#[cfg(test)]
mod tests {
    use super::*;
    use std::sync::Barrier;
    #[test]
    fn release_after_disconnect_cannot_release_replacement() {
        let old = Lease::default();
        let ticket = old.acquire();
        let replacement = Lease::default();
        let replacement_ticket = replacement.acquire();
        std::thread::spawn(move || drop(ticket)).join().unwrap();
        assert!(!old.busy());
        assert!(replacement.busy());
        drop(replacement_ticket);
    }
    #[test]
    fn forced_publication_before_ticket_destruction() {
        let lease = Lease::default();
        let ticket = lease.acquire();
        let published = Arc::new(Barrier::new(2));
        let reused = Arc::new(Barrier::new(2));
        let (p, r) = (published.clone(), reused.clone());
        let renderer = std::thread::spawn(move || {
            // Pause the real production destructor after publishing reuse,
            // while it still owns its immutable Arc snapshot.
            RELEASE_HOOK.with(|hook| {
                hook.replace(Some(Box::new(move || {
                    p.wait();
                    r.wait();
                })))
            });
            drop(ticket);
        });
        published.wait();
        let next = lease.acquire();
        reused.wait();
        renderer.join().unwrap();
        assert!(lease.busy());
        drop(next);
        assert!(!lease.busy());
    }
    #[test]
    fn million_renderer_releases() {
        let lease = Lease::default();
        let (send, recv) = std::sync::mpsc::sync_channel::<Ticket>(1);
        let renderer = std::thread::spawn(move || {
            for ticket in recv {
                drop(ticket);
            }
        });
        for _ in 0..1_000_000 {
            while lease.busy() {
                std::hint::spin_loop();
            }
            send.send(lease.acquire()).unwrap();
        }
        drop(send);
        renderer.join().unwrap();
        assert!(!lease.busy());
    }
}
