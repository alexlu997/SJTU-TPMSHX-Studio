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
pub fn automatic(p: &Proposal) -> bool {
    let snap = &p.snapshot;
    snap.get("parent").is_none()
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
pub fn preset_explicitly_named(preset: &str, user_text: &str) -> bool {
    let lower = user_text.to_ascii_lowercase();
    // Reject negation contexts so phrases like "不要用 air-2d" never auto-submit.
    for neg in [
        "不要",
        "不用",
        "别用",
        "勿用",
        "而非",
        "而不是",
        "不是",
        "don't use",
        "do not use",
        "not ",
    ] {
        if lower.contains(neg) {
            return false;
        }
    }
    let has_2d = lower.contains("2d") || user_text.contains("二维");
    let has_3d = lower.contains("3d") || user_text.contains("三维");
    let mentions_shanghai = user_text.contains("上海");
    let mentions_water = user_text.contains("水") || lower.contains("water");
    let mentions_air = user_text.contains("空气") || lower.contains("air");

    let mut matched: Option<&'static str> = None;
    let candidates = [
        (
            "shanghai-2d",
            lower.contains("shanghai-2d") || (mentions_shanghai && has_2d),
        ),
        (
            "shanghai-3d",
            lower.contains("shanghai-3d") || (mentions_shanghai && has_3d),
        ),
        (
            "air-2d",
            lower.contains("air-2d")
                || (mentions_air && has_2d && !mentions_shanghai && !mentions_water),
        ),
        (
            "air-3d",
            lower.contains("air-3d")
                || (mentions_air && has_3d && !mentions_shanghai && !mentions_water),
        ),
    ];
    for (id, hit) in candidates {
        if hit {
            if matched.is_some() {
                // Ambiguous: multiple presets matched in the same prompt.
                return false;
            }
            matched = Some(id);
        }
    }
    matched == Some(preset)
}
// When explicit engineering preferences are active, require the current user message
// to uniquely name the preset positively and provide at least one user-quoted change
// before allowing automatic submission.
pub fn automatic_with_memory(p: &Proposal, user_text: &str, memory_active: bool) -> bool {
    if !automatic(p) {
        return false;
    }
    if !memory_active {
        return true;
    }
    let has_user_quote = p.sources.values().any(|s| s["origin"] == "你说的");
    has_user_quote && preset_explicitly_named(&p.preset, user_text)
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
