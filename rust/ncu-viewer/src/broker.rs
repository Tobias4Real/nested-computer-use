//! Async GIO subprocess adapter for the existing CLI contract; no second broker
//! transport or async runtime. Dropping/closing the shell cancels and kills RPCs.
use gtk::{gio, glib, prelude::*};
use serde_json::Value;
use std::{
    cell::{Cell, RefCell},
    collections::HashMap,
    rc::Rc,
};

#[derive(Clone)]
pub struct Broker(Rc<Inner>);
struct Inner {
    cli: String,
    next: Cell<u64>,
    pending: RefCell<HashMap<u64, (gio::Subprocess, gio::Cancellable)>>,
    closed: Cell<bool>,
}
impl Broker {
    pub fn new(cli: String) -> Self {
        Self(Rc::new(Inner {
            cli,
            next: Cell::new(0),
            pending: RefCell::default(),
            closed: Cell::new(false),
        }))
    }
    pub fn close(&self) {
        self.0.closed.set(true);
        for (_, (process, cancel)) in self.0.pending.borrow_mut().drain() {
            cancel.cancel();
            process.force_exit();
        }
    }
    pub fn call(&self, payload: Value, reply: impl FnOnce(Result<Value, String>) + 'static) {
        if self.0.closed.get() {
            return;
        }
        let process = gio::Subprocess::newv(
            &[
                self.0.cli.as_ref(),
                "_manager-rpc".as_ref(),
                payload.to_string().as_ref(),
            ],
            gio::SubprocessFlags::STDOUT_PIPE | gio::SubprocessFlags::STDERR_PIPE,
        );
        let process = match process {
            Ok(p) => p,
            Err(e) => {
                reply(Err(e.to_string()));
                return;
            }
        };
        let id = self.0.next.get();
        self.0.next.set(id + 1);
        let cancel = gio::Cancellable::new();
        self.0
            .pending
            .borrow_mut()
            .insert(id, (process.clone(), cancel.clone()));
        let this = self.clone();
        // Broker operations have bounded transport waits; bound the subprocess
        // too, so a broken CLI cannot leave refresh permanently in flight.
        let timeout_process = process.clone();
        let timeout_cancel = cancel.clone();
        let timeout_id = Rc::new(RefCell::new(None));
        let expired = timeout_id.clone();
        let timeout = glib::timeout_add_local_once(std::time::Duration::from_secs(15), move || {
            expired.borrow_mut().take();
            timeout_cancel.cancel();
            timeout_process.force_exit();
        });
        timeout_id.replace(Some(timeout));
        let completed = process.clone();
        process.communicate_utf8_async(None, Some(&cancel), move |result| {
            if let Some(timeout) = timeout_id.borrow_mut().take() {
                timeout.remove();
            }
            this.0.pending.borrow_mut().remove(&id);
            if this.0.closed.get() {
                return;
            }
            let result = result.map_err(|e| e.to_string()).and_then(|(out, err)| {
                if !completed.is_successful() {
                    return Err(format!(
                        "Broker request failed: {}",
                        err.as_deref().unwrap_or("subprocess exited unsuccessfully")
                    ));
                }
                let value: Value =
                    serde_json::from_str(out.as_deref().unwrap_or("")).map_err(|e| {
                        format!(
                            "Broker request failed: {} ({e})",
                            err.as_deref().unwrap_or("")
                        )
                    })?;
                if value["isError"] == true || !value["error"].is_null() {
                    Err(value.to_string())
                } else {
                    Ok(value)
                }
            });
            reply(result);
        });
    }
}
