//! Emit only host-approved identifiers and counts. No trace enters the journal.
use super::{proposal, sweep, tools, transport::Abort};
use crate::engine::Reply;
use serde_json::{json, Value};
use std::{sync::Arc, time::Instant};

pub type Sink = Arc<dyn Fn(Value) + Send + Sync>;

pub struct Step<'a> {
    sink: &'a Sink,
    abort: &'a Abort,
    started: Instant,
    event: Value,
}

impl<'a> Step<'a> {
    pub fn start(
        sink: &'a Sink,
        abort: &'a Abort,
        generation: u32,
        thread: &str,
        request: &str,
        round: usize,
        tool: &str,
    ) -> Reply<Self> {
        // The decoder accepts at most one call per response.
        if generation == 0
            || !super::valid_id(thread)
            || !super::valid_id(request)
            || !tools::NAMES.contains(&tool)
            || !(1..=super::policy::MAX_ROUNDS).contains(&round)
        {
            return Err("工具请求未获许可".into());
        }
        let event = json!({"format":"ToolStep/v1","generation":generation,"thread_id":thread,
            "request_id":request,"round":round,"step":round,"seq":round*2-1,"tool":tool,
            "phase":"start","summary":{},"elapsed_ms":0,"reason_code":null});
        let started = Instant::now();
        sink(event.clone());
        Ok(Self {
            sink,
            abort,
            started,
            event,
        })
    }

    pub fn case(&mut self, p: &proposal::Proposal) {
        let n = p
            .sources
            .values()
            .filter(|s| s["origin"] == "你说的")
            .count();
        if self.event["tool"] == "propose_case"
            && sweep::PRESETS.contains(&p.preset.as_str())
            && n <= proposal::FIELDS.len()
        {
            self.event["summary"] = json!({"preset":p.preset,"change_count":n});
        } else if self.event["tool"] == "resume_run" {
            if let Some(n) = p.snapshot["parent"]["number"].as_u64() {
                self.runs(&[n]);
            }
        }
    }

    pub fn plan(&mut self, p: &sweep::SweepProposal) {
        if self.event["tool"] != "propose_sweep"
            || !proposal::FIELDS.contains(&p.parameter.as_str())
            || !(2..=8).contains(&p.points.len())
        {
            return;
        }
        let mut summary = json!({"field":p.parameter,"point_count":p.points.len()});
        if let Some(s) = p
            .base_preset
            .as_deref()
            .filter(|s| sweep::PRESETS.contains(s))
        {
            summary["preset"] = json!(s);
        } else if let Some(r) = &p.base_run {
            summary["number"] = json!(r.number);
        }
        self.event["summary"] = summary;
    }

    pub fn runs(&mut self, nums: &[u64]) {
        if nums.iter().any(|n| !(1..1 << 53).contains(n)) {
            return;
        }
        self.event["summary"] = match (self.event["tool"].as_str(), nums) {
            (Some("compare_runs"), ns) if (2..=4).contains(&ns.len()) => json!({"numbers":ns}),
            (Some("get_run_result" | "explain_diagnostics" | "resume_run"), [n]) => {
                json!({"number":n})
            }
            _ => json!({}),
        };
    }
    pub fn ok(&mut self) {
        self.event["phase"] = json!("ok");
    }
    pub fn pending(&mut self) {
        self.event["phase"] = json!("awaiting_approval");
    }
    pub fn denied(&mut self) {
        self.event["reason_code"] = json!("denied");
    }
}
impl Drop for Step<'_> {
    fn drop(&mut self) {
        if self.event["phase"] == "start" {
            self.event["summary"] = json!({});
            if self.abort.check().is_err() {
                self.event["phase"] = json!("cancelled");
                self.event["reason_code"] = json!("interrupted");
            } else {
                self.event["phase"] = json!("error");
                if self.event["reason_code"].is_null() {
                    self.event["reason_code"] = json!("internal");
                }
            }
        }
        self.event["seq"] = json!(self.event["step"].as_u64().unwrap() * 2);
        self.event["elapsed_ms"] = json!(self.started.elapsed().as_millis() as u64);
        (self.sink)(self.event.take());
    }
}
