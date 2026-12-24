use super::{
    deepseek,
    profile::{Protocol, Service},
    sse::{object, Frame},
    transport::{INVALID, LIMIT},
};
use crate::engine::Reply;
use serde_json::{json, Value};

pub struct Call {
    pub name: String,
    pub args: Value,
    pub id: String,
}
pub struct Answer {
    pub text: String,
    pub call: Option<Call>,
    pub replay: Vec<Value>,
}
impl Answer {
    pub fn follow(&self, input: &mut Vec<Value>, service: &Service, result: &Value) -> Reply<()> {
        let id = &self.call.as_ref().ok_or(INVALID)?.id;
        input.extend(self.replay.iter().cloned());
        input.push(if service.protocol == Protocol::OpenaiResponses {
            json!({"type":"function_call_output","call_id":id,"output":result.to_string()})
        } else {
            json!({"role":"tool","tool_call_id":id,"content":result.to_string()})
        });
        Ok(())
    }
}
#[derive(Default)]
pub struct Decoder {
    pub text: String,
    reason: String,
    name: String,
    id: String,
    args: String,
    finish: bool,
    done: bool,
    sequence: Option<u64>,
    items: Vec<Value>,
    item_id: Option<String>,
    arg_end: bool,
    response_id: Option<String>,
}
fn string(v: &Value) -> Reply<&str> {
    v.as_str().ok_or_else(|| INVALID.into())
}
fn delta(buf: &mut String, v: &Value) -> Reply<()> {
    if !v.is_null() {
        buf.push_str(string(v)?)
    }
    if buf.len() > 65536 {
        return Err(LIMIT.into());
    }
    Ok(())
}
fn valid_id(s: &str) -> bool {
    !s.is_empty()
        && s.len() <= 192
        && s.bytes()
            .all(|b| b.is_ascii_alphanumeric() || b"_-.:".contains(&b))
}
impl Decoder {
    pub fn frame(&mut self, protocol: Protocol, frame: Frame) -> Reply<()> {
        let Frame::Json(event, v) = frame else {
            if !self.finish || self.done {
                return Err(INVALID.into());
            }
            self.done = true;
            return Ok(());
        };
        if self.done || !v["error"].is_null() {
            return Err(INVALID.into());
        }
        if protocol == Protocol::OpenaiResponses {
            if self.finish || !event.is_empty() && v["type"] != event {
                return Err(INVALID.into());
            }
            self.responses(&v)
        } else {
            let choices = v["choices"].as_array().ok_or(INVALID)?;
            if choices.is_empty() && v["usage"].is_object() {
                return Ok(());
            }
            if self.finish
                || choices.len() != 1
                || (!choices[0]["index"].is_null() && choices[0]["index"] != 0)
            {
                return Err(INVALID.into());
            }
            if let Some(id) = v["id"].as_str() {
                if self.response_id.get_or_insert_with(|| id.into()) != id {
                    return Err(INVALID.into());
                }
            }
            let d = &choices[0]["delta"];
            if !d.is_object()
                || !d["refusal"].is_null()
                || !d["function_call"].is_null()
                || !d["role"].is_null() && d["role"] != "assistant"
            {
                return Err(INVALID.into());
            }
            delta(&mut self.text, &d["content"])?;
            delta(&mut self.reason, &d["reasoning_content"])?;
            if !d["tool_calls"].is_null() {
                let calls = d["tool_calls"].as_array().ok_or(INVALID)?;
                if calls.len() > 1 {
                    return Err(INVALID.into());
                }
                if let Some(c) = calls.first() {
                    if c["index"] != 0 || !c["type"].is_null() && c["type"] != "function" {
                        return Err(INVALID.into());
                    }
                    if self.id.is_empty() {
                        self.id = string(&c["id"])?.into();
                        self.name = string(&c["function"]["name"])?.into();
                        if !valid_id(&self.id) || !valid_id(&self.name) {
                            return Err(INVALID.into());
                        }
                    } else if c["id"].as_str().is_some_and(|s| !s.is_empty())
                        || c["function"]["name"]
                            .as_str()
                            .is_some_and(|s| !s.is_empty())
                    {
                        return Err(INVALID.into());
                    }
                    delta(&mut self.args, &c["function"]["arguments"])?;
                }
            }
            let why = &choices[0]["finish_reason"];
            if !why.is_null() {
                if why
                    != if self.id.is_empty() {
                        "stop"
                    } else {
                        "tool_calls"
                    }
                {
                    return Err(INVALID.into());
                }
                self.finish = true;
            }
            Ok(())
        }
    }
    fn responses(&mut self, v: &Value) -> Reply<()> {
        if !v["sequence_number"].is_null() || self.sequence.is_some() {
            let seq = v["sequence_number"].as_u64().ok_or(INVALID)?;
            if self.sequence.is_some_and(|n| n + 1 != seq) {
                return Err(INVALID.into());
            }
            self.sequence = Some(seq);
        }
        let t = string(&v["type"])?;
        let item = &v["item"];
        match t {
            "response.created" => {
                if self.response_id.is_some() {
                    return Err(INVALID.into());
                }
                self.response_id = Some(string(&v["response"]["id"])?.into())
            }
            "response.output_text.delta" => delta(&mut self.text, &v["delta"])?,
            "response.output_item.added" if item["type"] == "function_call" => {
                if !self.id.is_empty() {
                    return Err(INVALID.into());
                }
                self.id = string(&item["call_id"])?.into();
                self.name = string(&item["name"])?.into();
                self.item_id = Some(string(&item["id"])?.into());
                if !valid_id(&self.id) || !valid_id(&self.name) {
                    return Err(INVALID.into());
                }
            }
            "response.function_call_arguments.delta" | "response.function_call_arguments.done" => {
                if self.arg_end || self.item_id.as_deref() != Some(string(&v["item_id"])?) {
                    return Err(INVALID.into());
                }
                if t.ends_with(".done") {
                    if v["arguments"] != self.args {
                        return Err(INVALID.into());
                    }
                    self.arg_end = true
                } else {
                    delta(&mut self.args, &v["delta"])?
                }
            }
            "response.completed" => {
                let r = &v["response"];
                if r["status"] != "completed"
                    || self.response_id.as_ref().is_some_and(|id| r["id"] != *id)
                {
                    return Err(INVALID.into());
                }
                let output = r["output"].as_array().ok_or(INVALID)?;
                let mut count = 0;
                let mut text = String::new();
                for it in output {
                    match string(&it["type"])? {
                        "function_call" => {
                            count += 1;
                            if !self.arg_end
                                || it["id"].as_str() != self.item_id.as_deref()
                                || it["call_id"] != self.id
                                || it["name"] != self.name
                                || it["arguments"] != self.args
                            {
                                return Err(INVALID.into());
                            }
                            self.items.push(json!({"type":"function_call","name":self.name,"call_id":self.id,"arguments":self.args}));
                        }
                        "reasoning" => {
                            if let Some(encrypted) = it["encrypted_content"].as_str() {
                                self.items.push(json!({"type":"reasoning","id":it["id"],"summary":[],"encrypted_content":encrypted}));
                            }
                        }
                        "message" => {
                            if it["role"] != "assistant" {
                                return Err(INVALID.into());
                            }
                            for c in it["content"].as_array().ok_or(INVALID)? {
                                if c["type"] != "output_text" {
                                    return Err(INVALID.into());
                                }
                                text.push_str(string(&c["text"])?)
                            }
                        }
                        _ => return Err(INVALID.into()),
                    }
                }
                if count != usize::from(!self.id.is_empty()) || text != self.text {
                    return Err(INVALID.into());
                }
                self.finish = true
            }
            "response.in_progress"
            | "response.queued"
            | "response.content_part.added"
            | "response.output_text.done"
            | "response.content_part.done"
            | "response.output_item.done"
            | "response.output_item.added" => {}
            _ if t.starts_with("response.reasoning_") => {}
            _ => return Err(INVALID.into()),
        }
        Ok(())
    }
    pub fn end(mut self, s: &Service) -> Reply<Answer> {
        if !self.finish
            || (s.protocol == Protocol::OpenaiChatCompletions && !self.done)
            || self.id.is_empty() && self.text.trim().is_empty()
        {
            return Err(INVALID.into());
        }
        let call = if self.id.is_empty() {
            None
        } else {
            let args = object(self.args.as_bytes())?;
            if s.protocol == Protocol::OpenaiChatCompletions {
                let mut msg = json!({"role":"assistant","content":self.text,"tool_calls":[{"id":self.id,"type":"function","function":{"name":self.name,"arguments":self.args}}]});
                deepseek::replay(s, &mut msg, &self.reason);
                self.items.push(msg)
            }
            Some(Call {
                id: self.id,
                name: self.name,
                args,
            })
        };
        Ok(Answer {
            text: self.text,
            call,
            replay: self.items,
        })
    }
}
