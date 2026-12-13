use serde_json::Value;

pub fn text<'a>(value: &'a Value, key: &str) -> &'a str {
    value[key].as_str().unwrap_or("")
}
pub fn viewable(session: &Value) -> bool {
    text(session, "state") == "running"
        || (text(session, "state") == "failed" && session["viewable"] == true)
}
pub fn terminal(session: &Value) -> bool {
    matches!(text(session, "state"), "stopped" | "cleaned")
}
pub fn state(session: &Value) -> &'static str {
    match text(session, "state") {
        "failed" => "Failed",
        "stopped" | "cleaned" => "Stopped",
        "starting" => "Starting",
        "stopping" => "Stopping",
        "running" if !session["attention"].is_null() => "Needs you",
        "running" if text(session, "mode") == "manual" => "Manual control",
        "running" if text(session, "mode") == "agent" => "Agent control",
        _ => "Unavailable",
    }
}
pub fn row(session: &Value) -> [(&str, &'static str); 2] {
    let style = if text(session, "state") == "failed" {
        "error"
    } else if !session["attention"].is_null() {
        "warning"
    } else {
        "dim-label"
    };
    [(text(session, "name"), "heading"), (state(session), style)]
}

/// Each selection invalidates replies from operations on earlier selections,
/// including switching away and back to the same session.
#[derive(Default)]
pub struct Selection {
    pub id: Option<String>,
    generation: u64,
}
#[derive(Clone, PartialEq, Debug)]
pub struct Ticket(Option<String>, u64);
impl Selection {
    pub fn select(&mut self, id: Option<String>) {
        self.id = id;
        self.generation += 1;
    }
    pub fn ticket(&self) -> Ticket {
        Ticket(self.id.clone(), self.generation)
    }
    pub fn accepts(&self, ticket: &Ticket) -> bool {
        self.ticket() == *ticket
    }
}
#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;
    #[test]
    fn row_ignores_background_changes_but_reflects_attention_and_ownership() {
        let mut session = json!({"state":"running", "name":"Test", "mode":"agent"});
        let original = session.clone();
        session["epoch"] = json!(4);
        session["windows"] = json!([{"title":"Updated"}]);
        assert_eq!(row(&session), row(&original));
        session["mode"] = json!("manual");
        assert_ne!(row(&session), row(&original));
        session["attention"] = json!({"message":"Help"});
        assert_eq!(row(&session)[1], ("Needs you", "warning"));
        session["state"] = json!("failed");
        assert_eq!(row(&session)[1], ("Failed", "error"));
    }

    #[test]
    fn terminal_metadata_cannot_reconnect() {
        for state in ["stopped", "cleaned", "stopping", "starting", ""] {
            assert!(!viewable(&json!({"state": state, "viewable": true})));
        }
        assert!(viewable(&json!({"state": "running"})));
        assert!(viewable(&json!({"state": "failed", "viewable": true})));
        assert!(!viewable(&json!({"state": "failed", "viewable": false})));
    }
    #[test]
    fn replies_cannot_follow_selection_away_and_back() {
        let mut selection = Selection::default();
        selection.select(Some("a".into()));
        let reply = selection.ticket();
        selection.select(Some("b".into()));
        assert!(!selection.accepts(&reply));
        selection.select(Some("a".into()));
        assert!(!selection.accepts(&reply));
        assert!(selection.accepts(&selection.ticket()));
        selection.select(None);
        assert!(!selection.accepts(&reply));
    }
}
