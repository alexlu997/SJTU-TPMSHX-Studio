use super::profile::Service;
use serde_json::Value;

// Only the current tool turn can borrow the private reasoning text.
pub fn replay(s: &Service, msg: &mut Value, text: &str) {
    if s.reasoning()
        && (s.provider_id == "deepseek" || s.model.starts_with("deepseek") || !text.is_empty())
    {
        msg["reasoning_content"] = Value::String(text.into());
    }
}
