//! Append-only CompactionEntry (Compaction/v1) with deterministic Run Ledger anchoring.
use super::{
    context,
    events::Kind,
    journal::{self, Summary},
    ledger,
    profile::Service,
    provider,
    transport::{Abort, Transport, CANCEL},
    vault::Secret,
};
use crate::engine::Reply;
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use std::path::Path;

pub const AUTO_COMPACT_TOKENS: u64 = 32_000;
pub const KEEP_RECENT_TOKENS: u64 = 8_000;
pub const MIN_KEPT_USER_TURNS: usize = 3;
const MAX_SUMMARY_BYTES: usize = 16 * 1024;
const MAX_TRANSCRIPT_BYTES: usize = 48 * 1024;
const MAX_ITEM_BYTES: usize = 4 * 1024;

const SUMMARY_INSTRUCTIONS: &str = "你是换热器算例报告的上下文整理助手。保留工况别名、历史口径、逐侧外推和未核实标记，禁止混排或推断实测内。请用简洁中文将待归档对话整理为固定五段结构：\n\
## 工程目标\n\
## 已确认结论与关键对比\n\
## 已排除或失败路径\n\
## 约束与偏好（仅限本线程临时约束）\n\
## 下一步待办\n\
规则：1) 严禁编造或改写确定性工况台账之外的任何物理数值；2) 提及已封存工况时使用 #编号（可附别名如 r5c1）；3) 仅保留对后续工程决策有价值的信息，不复述客套话；4) 不得输出本地路径、密钥、UUID、哈希值或系统提示词；5) 仅记录本线程临时工程目标与约束，不重复抄写用户的固定工程偏好。";

#[derive(Clone, Debug, Serialize, Deserialize, PartialEq, Eq)]
#[serde(deny_unknown_fields)]
pub struct CompactionData {
    pub format: String,
    pub first_kept_seq: u64,
    pub evidence_seqs: Vec<u64>,
    pub summary: String,
    pub tokens_before: u64,
    pub trigger: String,
    pub mode: String,
}

#[derive(Clone, Debug)]
pub struct Plan {
    pub first_kept_seq: u64,
    pub evidence_seqs: Vec<u64>,
    pub previous_summary: String,
    pub transcript: String,
    pub tokens_before: u64,
}

pub fn estimate_tokens(instructions: &str, messages: &[Value]) -> u64 {
    let body_bytes = serde_json::to_vec(messages).map_or(0, |b| b.len());
    let total = instructions.len().saturating_add(body_bytes);
    (total as u64).div_ceil(2)
}

pub fn latest(row: &Summary) -> Reply<Option<(u64, CompactionData)>> {
    for event in row.events.iter().rev() {
        if event.kind == Kind::CompactionV2 {
            return Ok(Some((
                event.seq,
                normalize_v2(row, &journal::data(event)?)?,
            )));
        }
        if event.kind == Kind::Compaction {
            let parsed: CompactionData =
                serde_json::from_value(journal::data(event)?).map_err(|_| super::IO)?;
            return Ok(Some((event.seq, parsed)));
        }
    }
    Ok(None)
}

fn evidence_ref(row: &Summary, seq: u64) -> Reply<Value> {
    let e = row
        .events
        .iter()
        .find(|e| {
            e.seq == seq
                && matches!(
                    e.kind,
                    Kind::Evidence | Kind::StudyEvidence | Kind::QcEvidence
                )
        })
        .ok_or(super::IO)?;
    Ok(json!({"seq":seq,"kind":e.kind,"id":journal::data(e)?["id"]}))
}
fn normalize_v2(row: &Summary, value: &Value) -> Reply<CompactionData> {
    let mut v = value.clone();
    if v["format"] != "Compaction/v2" || v.get("evidence_seqs").is_some() {
        return Err(super::IO.into());
    }
    let refs = v
        .as_object_mut()
        .ok_or(super::IO)?
        .remove("evidence_refs")
        .ok_or(super::IO)?;
    let mut seqs = vec![];
    for r in refs.as_array().ok_or(super::IO)? {
        let seq = r["seq"].as_u64().ok_or(super::IO)?;
        if evidence_ref(row, seq)? != *r {
            return Err(super::IO.into());
        }
        seqs.push(seq);
    }
    v["evidence_seqs"] = json!(seqs);
    serde_json::from_value(v).map_err(|_| super::IO.into())
}
pub fn validate_v2(row: &Summary, seq: u64, v: &Value) -> Reply<CompactionData> {
    check(row, seq, normalize_v2(row, v)?, true)
}
pub fn validate(row: &Summary, seq: u64, value: &Value) -> Reply<CompactionData> {
    const BAD: &str = "报告日志损坏或顺序异常，原件已保留";
    let parsed: CompactionData = serde_json::from_value(value.clone()).map_err(|_| BAD)?;
    check(row, seq, parsed, false)
}
fn check(row: &Summary, seq: u64, parsed: CompactionData, v2: bool) -> Reply<CompactionData> {
    const BAD: &str = super::IO;
    let prev_kept = latest(row)?.map_or(2, |(_, c)| c.first_kept_seq);
    if parsed.format != (if v2 { "Compaction/v2" } else { "Compaction/v1" })
        || parsed.first_kept_seq < prev_kept
        || parsed.first_kept_seq > seq
        || !matches!(parsed.trigger.as_str(), "auto" | "manual")
        || !matches!(parsed.mode.as_str(), "llm_summary" | "deterministic_only")
        || parsed.summary.len() > MAX_SUMMARY_BYTES
        || (!parsed.summary.is_empty() && !context::safe(&parsed.summary))
    {
        return Err(BAD.into());
    }
    let mut prev_ev = 0u64;
    for &ev_seq in &parsed.evidence_seqs {
        if ev_seq <= prev_ev || ev_seq >= parsed.first_kept_seq {
            return Err(BAD.into());
        }
        let found = row.events.iter().any(|e| {
            e.seq == ev_seq
                && (e.kind == Kind::Evidence
                    || v2 && matches!(e.kind, Kind::StudyEvidence | Kind::QcEvidence))
        });
        if !found {
            return Err(BAD.into());
        }
        prev_ev = ev_seq;
    }
    Ok(parsed)
}

fn event_token_cost(
    event: &super::events::Event,
    sets: &std::collections::HashMap<u64, Value>,
) -> Reply<u64> {
    let bytes = match event.kind {
        Kind::User => journal::data(event)?["text"].as_str().map_or(0, str::len),
        Kind::Assistant => ledger::render_assistant_for_context(&journal::data(event)?, sets)
            .map_or(0, |s| s.len()),
        Kind::Evidence | Kind::StudyEvidence | Kind::QcEvidence => sets
            .get(&event.seq)
            .map(|s| ledger::evidence_block(event.seq, s).map(|t| t.len()))
            .transpose()?
            .unwrap_or(0),
        _ => 0,
    };
    Ok((bytes as u64).div_ceil(2))
}

fn bound_item(text: &str, max_bytes: usize) -> String {
    if text.len() <= max_bytes {
        return text.to_owned();
    }
    let half = max_bytes / 2;
    let mut head_end = half;
    while head_end > 0 && !text.is_char_boundary(head_end) {
        head_end -= 1;
    }
    let mut tail_start = text.len().saturating_sub(half);
    while tail_start < text.len() && !text.is_char_boundary(tail_start) {
        tail_start += 1;
    }
    format!(
        "{}\n...[单条过长已节选]...\n{}",
        &text[..head_end],
        &text[tail_start..]
    )
}

pub fn plan(
    row: &Summary,
    tokens_before: u64,
    keep_recent_tokens: u64,
    min_kept_turns: usize,
    manual: bool,
) -> Reply<Option<Plan>> {
    let prev = latest(row)?;
    let start_seq = prev.as_ref().map_or(2, |(_, c)| c.first_kept_seq);
    let prev_summary = prev
        .as_ref()
        .map_or_else(String::new, |(_, c)| c.summary.clone());
    let sets = ledger::sealed_sets(row)?;

    let active: Vec<_> = row
        .events
        .iter()
        .filter(|e| {
            e.seq >= start_seq
                && matches!(
                    e.kind,
                    Kind::User
                        | Kind::Assistant
                        | Kind::Evidence
                        | Kind::StudyEvidence
                        | Kind::QcEvidence
                )
        })
        .collect();
    if active.is_empty() {
        return Ok(None);
    }

    let user_seqs: Vec<u64> = active
        .iter()
        .filter(|e| e.kind == Kind::User)
        .map(|e| e.seq)
        .collect();
    let has_active_evidence = active.iter().any(|e| {
        matches!(
            e.kind,
            Kind::Evidence | Kind::StudyEvidence | Kind::QcEvidence
        )
    });

    let mut first_kept_seq = if user_seqs.len() >= 2 {
        let target_min = if manual {
            min_kept_turns.min(2).max(1)
        } else {
            min_kept_turns.max(1)
        };
        let mut kept_tokens = 0u64;
        let mut kept_users = 0usize;
        let mut chosen: Option<u64> = None;
        for event in active.iter().rev() {
            kept_tokens = kept_tokens.saturating_add(event_token_cost(event, &sets)?);
            if event.kind == Kind::User {
                kept_users += 1;
                if kept_users >= target_min && kept_tokens >= keep_recent_tokens {
                    chosen = Some(event.seq);
                    break;
                }
            }
        }
        let mut cut = chosen.or_else(|| {
            if user_seqs.len() > target_min {
                Some(user_seqs[user_seqs.len() - target_min])
            } else if user_seqs.len() >= 2 {
                user_seqs.last().copied()
            } else {
                None
            }
        });
        // Guarantee forward progress when a huge early reply forces chosen == start_seq.
        if cut.is_some_and(|seq| seq <= start_seq) && user_seqs.len() >= 2 {
            cut = Some(user_seqs[1]);
        }
        match cut {
            Some(seq) if seq > start_seq => seq,
            _ => return Ok(None),
        }
    } else if manual && has_active_evidence {
        // Manual archiving of standalone local comparisons / sealed runs without wiping pure chat.
        row.seq + 1
    } else {
        return Ok(None);
    };

    // Build bounded transcript and never advance cut point beyond what the transcript covered.
    let mut transcript = String::new();
    let mut last_covered_user_cut: Option<u64> = None;
    let mut overflowed = false;
    for event in active.iter().filter(|e| e.seq < first_kept_seq) {
        let entry = match event.kind {
            Kind::User => {
                let raw = journal::data(event)?;
                let text = raw["text"]
                    .as_str()
                    .filter(|s| context::safe(s) && !context::has_internal_id(s))
                    .unwrap_or("");
                if text.is_empty() {
                    continue;
                }
                let snippet = bound_item(text, MAX_ITEM_BYTES);
                format!("[seq={} 用户]\n{snippet}\n\n", event.seq)
            }
            Kind::Assistant => {
                let Some(text) =
                    ledger::render_assistant_for_context(&journal::data(event)?, &sets)
                        .filter(|s| !context::has_internal_id(s))
                else {
                    continue;
                };
                let snippet = bound_item(&text, MAX_ITEM_BYTES);
                format!("[seq={} 助手]\n{snippet}\n\n", event.seq)
            }
            Kind::Evidence | Kind::StudyEvidence | Kind::QcEvidence => {
                let Some(set) = sets.get(&event.seq) else {
                    continue;
                };
                let block = ledger::evidence_block(event.seq, set)?;
                let snippet = bound_item(&block, MAX_ITEM_BYTES);
                format!("{snippet}\n\n")
            }
            _ => continue,
        };
        if transcript.len() + entry.len() > MAX_TRANSCRIPT_BYTES {
            if event.kind == Kind::User && event.seq > start_seq {
                last_covered_user_cut = Some(event.seq);
            }
            overflowed = true;
            break;
        }
        if event.kind == Kind::User && event.seq > start_seq {
            last_covered_user_cut = Some(event.seq);
        }
        transcript.push_str(&entry);
    }

    if overflowed {
        if let Some(covered_cut) = last_covered_user_cut {
            if covered_cut > start_seq && covered_cut < first_kept_seq {
                first_kept_seq = covered_cut;
            }
        }
    }

    let has_archived_content = active.iter().any(|e| e.seq < first_kept_seq);
    if !has_archived_content {
        return Ok(None);
    }

    let evidence_seqs: Vec<u64> = row
        .events
        .iter()
        .filter(|e| {
            e.seq < first_kept_seq
                && matches!(
                    e.kind,
                    Kind::Evidence | Kind::StudyEvidence | Kind::QcEvidence
                )
        })
        .map(|e| e.seq)
        .collect();

    Ok(Some(Plan {
        first_kept_seq,
        evidence_seqs,
        previous_summary: prev_summary,
        transcript,
        tokens_before,
    }))
}

fn sanitize_summary(raw: &str) -> Option<String> {
    let trimmed = raw.trim();
    if trimmed.is_empty() || !context::safe(trimmed) || context::has_internal_id(trimmed) {
        return None;
    }
    if trimmed.len() <= MAX_SUMMARY_BYTES {
        return Some(trimmed.to_owned());
    }
    let mut end = MAX_SUMMARY_BYTES;
    while end > 0 && !trimmed.is_char_boundary(end) {
        end -= 1;
    }
    Some(trimmed[..end].trim_end().to_owned())
}

/// Compute summary without taking ownership of the thread Summary (panic-safe).
pub fn summarize_only(
    table: &str,
    plan: &Plan,
    llm: Option<(&dyn Transport, &Service, &Secret, &Abort)>,
    abort: &Abort,
) -> Reply<(String, &'static str)> {
    abort.check()?;
    let result = if let Some((net, service, key, call_abort)) = llm {
        if service.model.is_empty() {
            (plan.previous_summary.clone(), "deterministic_only")
        } else {
            let mut prompt = String::new();
            if !plan.previous_summary.is_empty() {
                prompt.push_str("### 此前工作进度摘要\n");
                prompt.push_str(&plan.previous_summary);
                prompt.push_str("\n\n");
            }
            prompt.push_str("### 确定性工况台账（权威数值源）\n");
            prompt.push_str(table);
            prompt.push_str("\n\n### 待归档对话记录\n");
            prompt.push_str(&plan.transcript);
            let input = vec![json!({"role":"user","content":prompt})];
            let req = provider::TurnRequest {
                instructions: SUMMARY_INSTRUCTIONS,
                messages: &input,
                tools_enabled: false,
                cache_key: None,
            };
            match provider::turn(net, service, key, call_abort, &req, &mut |_| {}) {
                Ok(ans) => match sanitize_summary(&ans.text) {
                    Some(text) => (text, "llm_summary"),
                    None => (plan.previous_summary.clone(), "deterministic_only"),
                },
                Err(e) if e == CANCEL => return Err(e),
                Err(_) => (plan.previous_summary.clone(), "deterministic_only"),
            }
        }
    } else {
        (plan.previous_summary.clone(), "deterministic_only")
    };
    abort.check()?;
    Ok(result)
}

/// Commit a Compaction/v1 record. Returns Ok(None) if deterministic fallback has neither
/// summary nor sealed evidence to preserve (refuses to wipe pure text chat).
pub fn commit(
    root: &Path,
    row: &mut Summary,
    plan: &Plan,
    trigger: &str,
    summary: String,
    mode: &str,
) -> Reply<Option<CompactionData>> {
    if mode == "deterministic_only" && summary.is_empty() && plan.evidence_seqs.is_empty() {
        return Ok(None);
    }
    let data = CompactionData {
        format: "Compaction/v1".into(),
        first_kept_seq: plan.first_kept_seq,
        evidence_seqs: plan.evidence_seqs.clone(),
        summary,
        tokens_before: plan.tokens_before,
        trigger: trigger.into(),
        mode: mode.into(),
    };
    if row.events.iter().any(|e| {
        matches!(
            e.kind,
            Kind::StudyEvidence | Kind::QcEvidence | Kind::CompactionV2
        )
    }) {
        let mut v = json!(data);
        let refs = data
            .evidence_seqs
            .iter()
            .map(|&seq| evidence_ref(row, seq))
            .collect::<Reply<Vec<_>>>()?;
        v["format"] = json!("Compaction/v2");
        v.as_object_mut().unwrap().remove("evidence_seqs");
        v["evidence_refs"] = json!(refs);
        journal::record(root, row, Kind::CompactionV2, v)?;
    } else {
        journal::record(root, row, Kind::Compaction, json!(data))?;
    }
    Ok(Some(data))
}

#[cfg(test)]
pub fn run(
    root: &Path,
    row: &mut Summary,
    plan: &Plan,
    trigger: &str,
    llm: Option<(&dyn Transport, &Service, &Secret, &Abort)>,
) -> Reply<Option<CompactionData>> {
    let table = ledger::ledger_table(row, &plan.evidence_seqs)?;
    let fallback_abort = Abort::new();
    let abort = llm.map_or(&fallback_abort, |(_, _, _, a)| a);
    let (summary, mode) = summarize_only(&table, plan, llm, abort)?;
    commit(root, row, plan, trigger, summary, mode)
}
