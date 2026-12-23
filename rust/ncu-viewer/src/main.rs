mod broker;
mod model;
mod shell;
mod viewer;
mod web;

use adw::prelude::*;
use gtk::{gio, glib};
use std::{cell::RefCell, rc::Rc};

#[derive(Clone, Debug)]
pub enum Mode {
    Manager(String),
    Preview {
        endpoint: String,
        id: String,
        node: String,
    },
}
#[derive(Clone, Debug)]
pub struct Options {
    mode: Mode,
    shm: bool,
    fullscreen: bool,
    minimized: bool,
}
impl Options {
    fn parse(args: &[String]) -> Result<Self, String> {
        let usage = "Usage: ncu-preview --manager NCU | PREVIEW_SOCKET SESSION_ID RENDER_NODE [--shm] [--fullscreen] [--minimized]";
        let (mode, flags) = if args.len() == 2 && args[0] == "--manager" {
            (Mode::Manager(args[1].clone()), &args[2..])
        } else if args.len() >= 3 && !args[0].starts_with("--") {
            (
                Mode::Preview {
                    endpoint: args[0].clone(),
                    id: args[1].clone(),
                    node: args[2].clone(),
                },
                &args[3..],
            )
        } else {
            return Err(usage.into());
        };
        if flags
            .iter()
            .any(|a| !matches!(a.as_str(), "--shm" | "--fullscreen" | "--minimized"))
        {
            return Err(usage.into());
        }
        Ok(Self {
            mode,
            shm: flags.iter().any(|s| s == "--shm"),
            fullscreen: flags.iter().any(|s| s == "--fullscreen"),
            minimized: flags.iter().any(|s| s == "--minimized"),
        })
    }
}
fn main() -> glib::ExitCode {
    let args = std::env::args().skip(1).collect::<Vec<_>>();
    if let [flag, broker, listen, codec, backend, fps] = args.as_slice() {
        if flag == "--web" {
            if let Err(error) = web::serve(broker, listen, codec, backend, fps) {
                eprintln!("ncu web: {error}");
                return glib::ExitCode::FAILURE;
            }
            return glib::ExitCode::SUCCESS;
        }
    }
    let options = match Options::parse(&args) {
        Ok(options) => options,
        Err(error) => {
            eprintln!("{error}");
            return glib::ExitCode::from(2);
        }
    };
    glib::set_prgname(Some("ncu-preview"));
    let app = adw::Application::builder()
        .application_id("org.ncu.Manager")
        .flags(gio::ApplicationFlags::NON_UNIQUE)
        .build();
    let shell = Rc::new(RefCell::new(None));
    let retained = shell.clone();
    app.connect_activate(move |app| match shell::Shell::new(app, &options) {
        Ok(window) => {
            retained.replace(Some(window));
        }
        Err(error) => {
            eprintln!("{error}");
            app.quit();
        }
    });
    let result = app.run_with_args::<&str>(&[]);
    let shell = shell.borrow_mut().take();
    if shell.as_ref().is_some_and(|s| s.failed()) || shell.is_none() {
        glib::ExitCode::FAILURE
    } else {
        result
    }
}
#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn launch_contract() {
        let args = |s: &str| s.split_whitespace().map(String::from).collect::<Vec<_>>();
        assert!(Options::parse(&args("--manager /ncu")).is_ok());
        let p = Options::parse(&args(
            "/socket id /dev/dri/renderD128 --shm --fullscreen --minimized",
        ))
        .unwrap();
        assert!(p.shm && p.fullscreen && p.minimized);
        for bad in [
            "",
            "--manager",
            "--manager /ncu extra",
            "/socket id node --bad",
        ] {
            assert!(Options::parse(&args(bad)).is_err());
        }
    }
}
