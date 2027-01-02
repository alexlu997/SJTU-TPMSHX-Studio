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
pub struct Gate {
    cases: HashMap<String, Pending>,
    pub study: StudyGate,
}
impl Gate {
    pub fn invalidate(&mut self, id: &str) {
        if let Some(p) = self.cases.get_mut(id) {
            p.token.clear()
        }
    }
    pub fn forget(&mut self, id: &str) {
        self.cases.remove(id);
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
        self.cases.retain(|_, p| {
            p.generation == generation && p.issued.elapsed() < Duration::from_secs(900)
        });
        if self.cases.len() >= 64 {
            return Err("待确认算例过多，请先处理已有提案".into());
        }
        self.cases.insert(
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
        self.cases
            .get(&row.id)
            .filter(|p| {
                !row.hidden
                    && p.head == row.hash
                    && p.generation == generation
                    && p.issued.elapsed() < Duration::from_secs(900)
            })
            .map(|p| &p.card)
    }
    pub fn validate(
        &self,
        row: &Summary,
        generation: u32,
        hash: &str,
        token: &str,
        auto: bool,
    ) -> Reply<()> {
        let p = self.peek(row, generation).ok_or(DENIED)?;
        if token.is_empty()
            || p.proposal_hash != hash
            || self.cases[&row.id].token != token
            || auto && !automatic(p)
        {
            return Err(DENIED.into());
        }
        Ok(())
    }
    pub fn consume(
        &mut self,
        row: &Summary,
        generation: u32,
        hash: &str,
        token: &str,
        auto: bool,
    ) -> Reply<ApprovedIntent> {
        self.validate(row, generation, hash, token, auto)?;
        let p = self.cases.remove(&row.id).ok_or(DENIED)?;
        Ok(ApprovedIntent {
            request: p.request,
            thread: row.id.clone(),
            card: p.card,
            automatic: auto,
        })
    }
}

#[derive(Default)]
pub struct StudyGate(Option<StudyPermit>);
pub struct StudyPermit {
    issued: std::sync::Arc<Instant>,
    workspace: std::path::PathBuf,
    thread: String,
    head: String,
    generation: u32,
    token: String,
    selection: Value,
    model_digest: String,
    pub request: String,
    pub proposal: Value,
}
impl StudyPermit {
    pub fn check_model(&self, entry: &super::profile::Entry) -> Reply<()> {
        if self.model_digest != digest(&json!(entry))? {
            return Err(DENIED.into());
        }
        Ok(())
    }
}
impl StudyGate {
    #[cfg(test)]
    pub(super) fn expire_for_test(&mut self) {
        self.0.as_mut().unwrap().issued =
            std::sync::Arc::new(Instant::now() - Duration::from_secs(901));
    }
    pub fn invalidate_adjoint(&mut self) {
        self.0.take_if(|p| p.proposal["kind"] == "adjoint");
    }
    pub fn invalidate_adjoint_token(&mut self, token: &str) -> bool {
        self.0
            .take_if(|p| p.token == token && p.proposal["kind"] == "adjoint")
            .is_some()
    }
    pub fn discard(&mut self, token: &str) {
        self.0.take_if(|p| p.token == token);
    }
    pub fn forget(&mut self, id: &str) {
        self.0.take_if(|p| p.thread == id);
    }
    pub fn offer(
        &mut self,
        row: &Summary,
        generation: u32,
        proposal: Value,
        selection: Value,
        entry: &super::profile::Entry,
    ) -> Reply<Value> {
        use std::sync::{Arc, Mutex, OnceLock, Weak};
        static LIVE: OnceLock<Mutex<Vec<(u32, Weak<Instant>)>>> = OnceLock::new();
        self.forget(&row.id);
        if proposal["kind"] == "adjoint" {
            let saved = super::study_report::previous(
                row,
                &json!(row.seq),
                super::events::Kind::StudyProposal,
            )?;
            if saved != proposal
                || !selection[0]
                    .as_array()
                    .is_some_and(|refs| refs.contains(&proposal["source_refs"][0]))
            {
                return Err(DENIED.into());
            }
        }
        let model_digest = digest(&json!(entry))?;
        let issued = Arc::new(Instant::now());
        {
            let mut live = LIVE
                .get_or_init(Default::default)
                .lock()
                .map_err(|_| DENIED)?;
            live.retain(|(g, w)| {
                *g == generation
                    && w.upgrade()
                        .is_some_and(|t| t.elapsed() < Duration::from_secs(900))
            });
            if live.len() >= 64 {
                return Err("待确认研究过多，请先处理已有提案".into());
            }
            live.push((generation, Arc::downgrade(&issued)));
        }
        let request = uuid()?;
        let token = digest(&json!([
            uuid()?,
            uuid()?,
            row.id,
            row.hash,
            generation,
            request,
            proposal["study_proposal_hash"],
            model_digest,
            selection
        ]))?;
        let mut view = json!({"format":"StudyCard/v1","hash":row.hash,"study_proposal":proposal,"token":token});
        if proposal["kind"] == "adjoint" {
            view["provider_id"] = json!(entry.service.provider_id);
            view["model"] = json!(entry.service.model);
            view["expires_utc_ms"] = json!(row
                .events
                .last()
                .ok_or(DENIED)?
                .utc_ms
                .saturating_add(900_000));
        }
        self.0 = Some(StudyPermit {
            issued,
            workspace: crate::workspace::paths().v1.clone(),
            thread: row.id.clone(),
            head: row.hash.clone(),
            generation,
            token,
            selection,
            model_digest,
            request,
            proposal,
        });
        Ok(view)
    }
    pub fn peek(
        &self,
        row: &Summary,
        generation: u32,
        token: &str,
        hash: &str,
        selection: &Value,
    ) -> Reply<&StudyPermit> {
        self.0
            .as_ref()
            .filter(|p| {
                !row.hidden
                    && p.workspace == crate::workspace::paths().v1
                    && p.thread == row.id
                    && p.head == row.hash
                    && p.generation == generation
                    && p.token == token
                    && p.proposal["study_proposal_hash"] == hash
                    && p.selection == *selection
                    && p.issued.elapsed() < Duration::from_secs(900)
            })
            .ok_or_else(|| DENIED.into())
    }
    pub fn consume(
        &mut self,
        row: &Summary,
        generation: u32,
        token: &str,
        hash: &str,
        selection: &Value,
    ) -> Reply<StudyPermit> {
        self.peek(row, generation, token, hash, selection)?;
        self.0.take().ok_or_else(|| DENIED.into())
    }
}
