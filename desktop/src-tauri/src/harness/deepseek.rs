use super::profile::Service;
use serde_json::Value;

// Only the current tool turn can borrow the private reasoning text.
pub fn replay(s: &Service, msg: &mut Value, text: &str) {
    let deepseek = s.provider_id == "deepseek" || s.model.starts_with("deepseek");
    if (deepseek && (s.reasoning() || !text.is_empty())) || (s.reasoning() && !text.is_empty()) {
        msg["reasoning_content"] = Value::String(text.into());
    }
}
