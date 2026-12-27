use super::{
    journal::Summary,
    proposal::{digest, Proposal},
};
use crate::{engine::Reply, workspace::uuid};
use serde_json::{json, Value};
use std::{
    collections::HashMap,
    time::{Duration, Instant},
};

pub const DENIED: &str = "审批已失效，请重新核对参数";
pub const MAX_ROUNDS: usize = 6;
#[cfg(test)]
fn automatic_with_index(p: &Proposal, index: Option<&serde_json::Map<String, Value>>) -> bool {
    let snap = &p.snapshot;
    let calibration = &snap["report"]["calibration_evidence"];
    snap.get("parent").is_none()
        && snap["migration"].is_null()
        && snap["report"]["migration"].is_null()
        && snap["config"]["flags"]["desktop_hx_v1"] == true
        && snap["config"]["df_mode"] == "experimental"
        && snap["config"]["extrap"]["allow"] == true
        && super::facts::calibration_ok_against(calibration, "prepared", index)
        && super::facts::measured_against(calibration, index)
        && snap["grid"]["cell_count"]
            .as_u64()
            .is_some_and(|n| (1..=50000).contains(&n))
        && snap["report"]["warnings"]
            .as_array()
            .is_some_and(Vec::is_empty)
        && ["fluid_A", "fluid_B"]
            .iter()
            .all(|side| matches!(snap["config"][side]["type"].as_str(), Some("air" | "water")))
}
pub fn automatic(p: &Proposal) -> bool {
    let snap = &p.snapshot;
    let calibration = &snap["report"]["calibration_evidence"];
    snap.get("parent").is_none()
        && snap["migration"].is_null()
        && snap["report"]["migration"].is_null()
        && snap["config"]["flags"]["desktop_hx_v1"] == true
        && snap["config"]["df_mode"] == "experimental"
        && snap["config"]["extrap"]["allow"] == true
        && super::facts::calibration_ok(calibration, "prepared")
        && super::facts::measured(calibration)
        && snap["grid"]["cell_count"]
            .as_u64()
            .is_some_and(|n| (1..=50000).contains(&n))
        && snap["report"]["warnings"]
            .as_array()
            .is_some_and(Vec::is_empty)
        && ["fluid_A", "fluid_B"]
            .iter()
            .all(|side| matches!(snap["config"][side]["type"].as_str(), Some("air" | "water")))
}
pub fn automatic_with_memory(p: &Proposal, user_text: &str, memory_active: bool) -> bool {
    let changed = p.sources.values().any(|s| s["origin"] == "你说的");
    automatic(p)
        && (!memory_active || changed)
        && !p.sources.values().any(|s| s["origin"] == "你改的")
        && super::instruction::Instruction::parse(user_text).is_ok_and(|w| {
            w.auto(&p.preset, changed)
                && (changed || w.cover(&p.snapshot["config"], &[], None).is_ok())
        })
}
#[cfg(test)]
pub(crate) fn automatic_with_memory_and_index(
    p: &Proposal,
    user_text: &str,
    memory_active: bool,
    index: &serde_json::Map<String, Value>,
) -> bool {
    let changed = p.sources.values().any(|s| s["origin"] == "你说的");
    automatic_with_index(p, Some(index))
        && (!memory_active || changed)
        && !p.sources.values().any(|s| s["origin"] == "你改的")
        && super::instruction::Instruction::parse(user_text).is_ok_and(|w| {
            w.auto(&p.preset, changed)
                && (changed || w.cover(&p.snapshot["config"], &[], None).is_ok())
        })
}
pub struct Pending {
    pub card: Proposal,
    token: String,
    request: String,
    head: String,
    generation: u32,
    issued: Instant,
}
pub struct ApprovedIntent {
    pub request: String,
    pub thread: String,
    pub card: Proposal,
    pub automatic: bool,
}
#[derive(Default)]
pub struct Gate(HashMap<String, Pending>);
impl Gate {
    pub fn invalidate(&mut self, id: &str) {
        if let Some(p) = self.0.get_mut(id) {
            p.token.clear()
        }
    }
    pub fn forget(&mut self, id: &str) {
        self.0.remove(id);
    }
    pub fn offer(&mut self, row: &Summary, generation: u32, card: Proposal) -> Reply<Value> {
        let request = uuid()?;
        let token = digest(&json!([
            uuid()?,
            generation,
            row.id,
            row.hash,
            card.proposal_hash,
            request
        ]))?;
        let view = json!({"token":token,"proposal":card,"hash":row.hash});
        self.0.retain(|_, p| {
            p.generation == generation && p.issued.elapsed() < Duration::from_secs(900)
        });
        if self.0.len() >= 64 {
            return Err("待确认算例过多，请先处理已有提案".into());
        }
        self.0.insert(
            row.id.clone(),
            Pending {
                card,
                token,
                request,
                head: row.hash.clone(),
                generation,
                issued: Instant::now(),
            },
        );
        Ok(view)
    }
    pub fn peek(&self, row: &Summary, generation: u32) -> Option<&Proposal> {
        self.0
            .get(&row.id)
            .filter(|p| {
                !row.hidden
                    && p.head == row.hash
                    && p.generation == generation
                    && p.issued.elapsed() < Duration::from_secs(900)
            })
            .map(|p| &p.card)
    }
    pub fn consume(
        &mut self,
        row: &Summary,
        generation: u32,
        hash: &str,
        token: &str,
        auto: bool,
    ) -> Reply<ApprovedIntent> {
        let p = self.peek(row, generation).ok_or(DENIED)?;
        if token.is_empty()
            || p.proposal_hash != hash
            || self.0[&row.id].token != token
            || auto && !automatic(p)
        {
            return Err(DENIED.into());
        }
        let p = self.0.remove(&row.id).ok_or(DENIED)?;
        Ok(ApprovedIntent {
            request: p.request,
            thread: row.id.clone(),
            card: p.card,
            automatic: auto,
        })
    }
}
