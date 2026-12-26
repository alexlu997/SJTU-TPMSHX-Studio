use super::{
    openai::{Answer, Decoder},
    profile::{valid_model, Protocol, Service},
    sse, tools,
    transport::{Abort, Endpoint, Request, Transport, INVALID, LIMIT},
    vault::Secret,
};
use crate::engine::Reply;
use serde_json::{json, Value};

pub fn models(t: &dyn Transport, s: &Service, key: &Secret, abort: &Abort) -> Reply<Vec<String>> {
    let mut buf = Vec::new();
    t.stream(
        Request {
            config: s.config()?,
            key,
            endpoint: Endpoint::Models,
            body: vec![],
            abort,
        },
        &mut |chunk| {
            abort.check()?;
            if buf.len() + chunk.len() > 1024 * 1024 {
                return Err(LIMIT.into());
            }
            buf.extend(chunk);
            Ok(())
        },
    )?;
    abort.check()?;
    let value = sse::object(&buf)?;
    let list = value["data"].as_array().ok_or(INVALID)?;
    if list.len() > 2048 {
        return Err(LIMIT.into());
    }
    let mut ids: Vec<_> = list
        .iter()
        .filter_map(|v| v["id"].as_str())
        .filter(|id| valid_model(id) && !key.contains_in(id.as_bytes()))
        .map(String::from)
        .collect();
    ids.sort();
    ids.dedup();
    Ok(ids)
}

pub struct TurnRequest<'a> {
    pub instructions: &'a str,
    pub messages: &'a [Value],
    pub tools_enabled: bool,
    pub cache_key: Option<&'a str>,
}

pub fn turn(
    t: &dyn Transport,
    s: &Service,
    key: &Secret,
    abort: &Abort,
    req: &TurnRequest<'_>,
    emit: &mut dyn FnMut(&str),
) -> Reply<Answer> {
    turn_with_memory(t, s, key, abort, req, None, emit)
}

pub fn turn_with_memory(
    t: &dyn Transport,
    s: &Service,
    key: &Secret,
    abort: &Abort,
    req: &TurnRequest<'_>,
    memory: Option<&super::context::MemorySnapshot>,
    emit: &mut dyn FnMut(&str),
) -> Reply<Answer> {
    abort.check()?;
    if req.tools_enabled {
        s.check_turn_protocol()?;
    }
    let responses = s.protocol == Protocol::OpenaiResponses;
    let mut payload = json!({"model": s.model, "stream": true});
    if req.tools_enabled {
        payload["tools"] = json!(tools::schemas(responses));
    }
    let effort = req.tools_enabled.then(|| s.reasoning_effort()).flatten();
    let endpoint = if responses {
        let mut input = Vec::with_capacity(req.messages.len() + 1);
        if !req.instructions.is_empty() {
            // Keep L0 static instructions inside input[0] so GPT-6.2+ prompt caching covers it.
            input.push(json!({"role": "system", "content": req.instructions}));
        }
        input.extend(req.messages.iter().cloned());
        payload["input"] = json!(input);
        payload["store"] = json!(false);
        if let Some(cache_key) = req.cache_key {
            payload["prompt_cache_key"] = json!(cache_key);
        }
        if let Some(level) = effort {
            payload["reasoning"] = json!({"effort": level});
        }
        if s.reasoning() && req.tools_enabled && effort != Some("none") {
            payload["include"] = json!(["reasoning.encrypted_content"])
        }
        Endpoint::Responses
    } else {
        let mut messages = Vec::with_capacity(req.messages.len() + 1);
        if !req.instructions.is_empty() {
            messages.push(json!({"role": "system", "content": req.instructions}));
        }
        messages.extend(req.messages.iter().cloned());
        payload["messages"] = json!(messages);
        if req.tools_enabled && s.provider_id == "deepseek" {
            payload["thinking"] = json!({"type":"disabled"});
        }
        if let Some(level) = effort {
            payload["reasoning_effort"] = json!(level);
        }
        if matches!(s.provider_id.as_str(), "openai" | "deepseek") {
            payload["stream_options"] = json!({"include_usage": true});
        }
        Endpoint::Chat
    };
    let body = serde_json::to_vec(&payload).map_err(|_| INVALID)?;
    if body.len() > 512 * 1024 || key.contains_in(&body) {
        return Err(LIMIT.into());
    }
    let mut stream = sse::Stream::default();
    let mut d = Decoder::default();
    let mut shown = 0;
    let check = |text: &str| -> Reply<()> {
        let clean = super::memory::strip_invisible(text);
        if key.contains_in(text.as_bytes())
            || key.contains_in(clean.as_bytes())
            || clean.to_ascii_lowercase().contains("sk-")
        {
            Err("模型响应包含疑似敏感内容".into())
        } else {
            Ok(())
        }
    };
    t.stream(
        Request {
            config: s.config()?,
            key,
            endpoint,
            body,
            abort,
        },
        &mut |chunk| {
            abort.check()?;
            stream.push(chunk, |frame| {
                abort.check()?;
                d.frame(s.protocol, frame)?;
                // Hold back one key length so a token split across deltas cannot escape.
                let mut end = d.text.len().saturating_sub(key.bytes().len().max(3));
                if end > shown && memory.is_none() {
                    check(&d.text[shown..])?;
                    while !d.text.is_char_boundary(end) {
                        end -= 1
                    }
                    if end > shown {
                        abort.check()?;
                        let clean_chunk = super::memory::strip_invisible(&d.text[shown..end]);
                        if !clean_chunk.is_empty() {
                            emit(&clean_chunk);
                        }
                        shown = end
                    }
                }
                Ok(())
            })
        },
    )?;
    abort.check()?;
    stream.end()?;
    let mut answer = d.end(s)?;
    let raw_tail = if memory.is_none() && shown <= answer.text.len() {
        Some(super::memory::strip_invisible(&answer.text[shown..]))
    } else {
        None
    };
    answer.text = super::memory::strip_invisible(&answer.text);
    check(&answer.text)?;
    for item in &mut answer.replay {
        if item["role"] == "assistant" {
            item["content"] = Value::Null;
        }
        check(&item.to_string())?;
    }
    if let Some(mem) = memory {
        let has_echo = |s: &str| {
            let clean = super::memory::strip_invisible(s);
            clean != s || super::memory::scrub_echo(&clean, Some(mem)) != clean
        };
        fn walk_value(v: &Value, f: &dyn Fn(&str) -> bool) -> bool {
            match v {
                Value::String(s) => {
                    if f(s) {
                        return true;
                    }
                    // Also inspect decoded JSON strings (e.g. tool call `arguments` inside replay).
                    let trimmed = s.trim();
                    if (trimmed.starts_with('{') && trimmed.ends_with('}'))
                        || (trimmed.starts_with('[') && trimmed.ends_with(']'))
                    {
                        if let Ok(inner) = serde_json::from_str::<Value>(trimmed) {
                            return walk_value(&inner, f);
                        }
                    }
                    false
                }
                Value::Array(arr) => arr.iter().any(|x| walk_value(x, f)),
                Value::Object(map) => map.iter().any(|(k, val)| f(k) || walk_value(val, f)),
                _ => false,
            }
        }
        if let Some(call) = &answer.call {
            // Keep provider identifiers and arguments exact or reject the entire response.
            if has_echo(&call.name)
                || has_echo(&call.id)
                || walk_value(&call.args, &has_echo)
                || answer.replay.iter().any(|item| walk_value(item, &has_echo))
            {
                return Err("模型响应包含疑似敏感内容".into());
            }
        }
        answer.text = super::memory::scrub_echo(&answer.text, Some(mem));
        check(&answer.text)?;
    }
    for item in &mut answer.replay {
        if item["role"] == "assistant" {
            item["content"] = json!(answer.text);
        }
    }
    abort.check()?;
    if let Some(tail) = raw_tail {
        if !tail.is_empty() {
            emit(&tail);
        }
    } else if shown < answer.text.len() {
        emit(&answer.text[shown..])
    }
    Ok(answer)
}

#[cfg(test)]
pub struct Fake(
    pub std::sync::Mutex<Vec<Vec<u8>>>,
    pub std::sync::Mutex<Vec<Value>>,
);
#[cfg(test)]
impl Fake {
    pub fn new(streams: Vec<String>) -> Self {
        Self(
            std::sync::Mutex::new(streams.into_iter().rev().map(String::into_bytes).collect()),
            Default::default(),
        )
    }
}
#[cfg(test)]
impl Transport for Fake {
    fn stream(&self, r: Request<'_>, on_data: &mut dyn FnMut(&[u8]) -> Reply<()>) -> Reply<()> {
        if !r.body.is_empty() {
            self.1.lock().unwrap().push(sse::object(&r.body)?)
        }
        let bytes = self.0.lock().unwrap().pop().ok_or(INVALID)?;
        for chunk in bytes.chunks(1) {
            on_data(chunk)?
        }
        Ok(())
    }
}
