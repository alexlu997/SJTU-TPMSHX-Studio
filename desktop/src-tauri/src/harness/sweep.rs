//! Approval-gated 1D parameter sweep planning, validation, gating, and session-level lease.
use super::{
    context,
    events::Kind,
    facts::{self, Reference},
    journal::{self, Summary},
    policy,
    proposal::{self, Change},
};
use crate::{
    engine::{Reply, Worker},
    workspace::uuid,
};
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use std::{
    collections::{BTreeMap, HashMap, HashSet},
    time::{Duration, Instant},
};

pub const MIN_POINTS: usize = 2;
pub const MAX_POINTS: usize = 8;
const MAX_SAFE_INT: u64 = (1u64 << 53) - 1;
pub const SWEEP_CLOSE_PROMPT: &str =
    "当前正在执行参数扫描。关闭窗口将终止当前算例并取消剩余扫描点，确定要关闭吗？";
pub const SWEEP_FROZEN_RETRY: &str = "__TM1_SWEEP_FROZEN_RETRY__";
pub const SWEEP_STOPPED_BEFORE_SUBMIT: &str = "__TM1_SWEEP_STOPPED_BEFORE_SUBMIT__";
const BAD: &str = "扫描参数与原话不符、范围超限或单位不明确，请核对后重试";
const DENIED: &str = "扫描审批已失效，请重新核对扫描计划";
pub(super) const PRESETS: &[&str] = &["air-2d", "air-3d", "shanghai-2d", "shanghai-3d"];

pub fn parameter_label(field: &str) -> &'static str {
    match field {
        "a_temperature" => "A 入口温度",
        "b_temperature" => "B 入口温度",
        "a_velocity" => "A 入口速度",
        "b_velocity" => "B 入口速度",
        "a_mass" => "A 质量流量",
        "b_mass" => "B 质量流量",
        "a_pressure" => "A 入口压力",
        "b_pressure" => "B 入口压力",
        "a_fluid" => "A 工质",
        "b_fluid" => "B 工质",
        "cell" => "胞元尺寸",
        "wall" => "壁厚",
        "topology" => "拓扑结构",
        _ => "参数",
    }
}

fn preset_label(preset: &str) -> &'static str {
    match preset {
        "shanghai-2d" => "上海 2D",
        "shanghai-3d" => "上海 3D",
        "air-2d" => "空气 2D",
        "air-3d" => "空气 3D",
        _ => "预设",
    }
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub struct SweepInput {
    pub base_kind: String,
    #[serde(default)]
    pub preset: Option<String>,
    #[serde(default)]
    pub base_run: Option<u64>,
    #[serde(default)]
    pub base_changes: Vec<Change>,
    pub parameter: String,
    pub mode: String,
    #[serde(default)]
    pub quotes: Vec<String>,
    #[serde(default)]
    pub start_quote: Option<String>,
    #[serde(default)]
    pub end_quote: Option<String>,
    #[serde(default)]
    pub count: Option<usize>,
    #[serde(default)]
    pub step_quote: Option<String>,
}

#[derive(Clone, Debug, Serialize, Deserialize)]
pub struct SweepChangeView {
    pub field: String,
    pub field_label: String,
    pub quote: String,
}

/// Compact point metadata stored in thread.jsonl (Sweep/v1 proposed event).
#[derive(Clone, Debug, Serialize, Deserialize)]
pub struct SweepPointView {
    pub index: usize,
    pub label: String,
    pub proposal_hash: String,
    pub actual_shape: Vec<u64>,
    pub cell_count: u64,
    pub warning_count: usize,
    pub warnings: Vec<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub calibration_evidence: Option<Value>,
}

/// Full point snapshot retained in memory for verified submission after explicit approval.
#[derive(Clone)]
pub struct SweepPointPlan {
    pub view: SweepPointView,
    pub snapshot: Value,
}

#[derive(Clone)]
pub struct SweepProposal {
    pub sweep_id: String,
    pub sweep_hash: String,
    pub base_kind: String,
    pub base_label: String,
    pub base_preset: Option<String>,
    pub base_run: Option<Reference>,
    pub base_changes: Vec<SweepChangeView>,
    pub auto_grid: bool,
    pub parameter: String,
    pub parameter_label: String,
    pub mode: String,
    pub points: Vec<SweepPointPlan>,
    pub total_cells: u64,
}

impl SweepProposal {
    pub fn event_payload(&self) -> Value {
        let views: Vec<_> = self.points.iter().map(|p| &p.view).collect();
        json!({
            "format": "Sweep/v1",
            "phase": "proposed",
            "sweep_id": self.sweep_id,
            "sweep_hash": self.sweep_hash,
            "base_kind": self.base_kind,
            "base_label": self.base_label,
            "base_preset": self.base_preset,
            "base_run": self.base_run,
            "base_changes": self.base_changes,
            "auto_grid": self.auto_grid,
            "parameter": self.parameter,
            "parameter_label": self.parameter_label,
            "mode": self.mode,
            "points": views,
            "total_cells": self.total_cells,
        })
    }
}

/// Exact fixed-point decimal arithmetic (up to 9 fractional digits) for clean linspace generation.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
struct Decimal {
    scaled: i128,
    scale: u32,
}

impl Decimal {
    fn parse(raw: &str) -> Reply<Self> {
        let s = raw.trim();
        if s.is_empty() {
            return Err(BAD.into());
        }
        let (neg, body) = if let Some(r) = s.strip_prefix('-') {
            (true, r)
        } else if let Some(r) = s.strip_prefix('+') {
            (false, r)
        } else {
            (false, s)
        };
        if body.is_empty() || body.contains(['e', 'E']) {
            return Err(BAD.into());
        }
        let (int_part, frac_part) = match body.split_once('.') {
            Some((a, b)) => (a, b),
            None => (body, ""),
        };
        if (int_part.is_empty() && frac_part.is_empty())
            || frac_part.len() > 9
            || !int_part.bytes().all(|b| b.is_ascii_digit())
            || !frac_part.bytes().all(|b| b.is_ascii_digit())
        {
            return Err(BAD.into());
        }
        let scale = frac_part.len() as u32;
        let combined = format!(
            "{}{}",
            if int_part.is_empty() { "0" } else { int_part },
            frac_part
        );
        let mag = combined.parse::<i128>().map_err(|_| BAD)?;
        Ok(Self {
            scaled: if neg { -mag } else { mag },
            scale,
        })
    }

    fn rescale(self, target_scale: u32) -> Reply<i128> {
        if target_scale < self.scale {
            return Err(BAD.into());
        }
        let diff = target_scale - self.scale;
        let factor = 10i128.checked_pow(diff).ok_or(BAD)?;
        self.scaled.checked_mul(factor).ok_or_else(|| BAD.into())
    }

    fn format_scaled(mut val: i128, mut scale: u32) -> String {
        let neg = val < 0;
        if neg {
            val = -val;
        }
        while scale > 0 && val % 10 == 0 {
            val /= 10;
            scale -= 1;
        }
        let digits = val.to_string();
        let body = if scale == 0 {
            digits
        } else if digits.len() <= scale as usize {
            format!("0.{}{}", "0".repeat(scale as usize - digits.len()), digits)
        } else {
            let split = digits.len() - scale as usize;
            format!("{}.{}", &digits[..split], &digits[split..])
        };
        if neg && val != 0 {
            format!("-{body}")
        } else {
            body
        }
    }
}

fn split_num_unit(quote: &str) -> Reply<(String, String)> {
    let q = quote.trim();
    let idx = q
        .find(|c: char| !c.is_ascii_digit() && !matches!(c, '.' | '-' | '+'))
        .ok_or(BAD)?;
    let num = q[..idx].trim();
    let unit = q[idx..].trim();
    if num.is_empty() || unit.is_empty() {
        return Err(BAD.into());
    }
    Ok((num.to_owned(), unit.to_owned()))
}

fn normalize_unit_key(u: &str) -> &str {
    match u {
        "°C" => "℃",
        other => other,
    }
}

/// Generate clean decimal points for a linear range without IEEE-754 drift (e.g., 0.6000000000000001).
pub(crate) fn generate_linspace_quotes(
    start_quote: &str,
    end_quote: &str,
    count: Option<usize>,
    step_quote: Option<&str>,
) -> Reply<Vec<String>> {
    let (s_num, s_unit) = split_num_unit(start_quote)?;
    let (e_num, e_unit) = split_num_unit(end_quote)?;
    let unit = normalize_unit_key(&s_unit);
    if normalize_unit_key(&e_unit) != unit {
        return Err("线性扫描起止值请使用相同单位".into());
    }
    let start = Decimal::parse(&s_num)?;
    let end = Decimal::parse(&e_num)?;
    let base_scale = start.scale.max(end.scale);
    let s0 = start.rescale(base_scale)?;
    let s1 = end.rescale(base_scale)?;
    if s0 == s1 {
        return Err("扫描起止值不能相同".into());
    }

    match (count, step_quote) {
        (Some(n), None) => {
            if !(MIN_POINTS..=MAX_POINTS).contains(&n) {
                return Err("参数扫描点数须在 2 到 8 个之间".into());
            }
            let denom = (n - 1) as i128;
            let work_scale = (base_scale + 6).min(12);
            let a = start.rescale(work_scale)?;
            let b = end.rescale(work_scale)?;
            let delta = b.checked_sub(a).ok_or(BAD)?;
            let mut out = Vec::with_capacity(n);
            for i in 0..n {
                let numer = delta.checked_mul(i as i128).ok_or(BAD)?;
                let half = if numer >= 0 { denom / 2 } else { -(denom / 2) };
                let step = numer.checked_add(half).ok_or(BAD)? / denom;
                let val = a.checked_add(step).ok_or(BAD)?;
                out.push(format!(
                    "{} {unit}",
                    Decimal::format_scaled(val, work_scale)
                ));
            }
            Ok(out)
        }
        (None, Some(step_q)) => {
            let (st_num, st_unit) = split_num_unit(step_q)?;
            if normalize_unit_key(&st_unit) != unit {
                return Err("扫描步长与起止值须使用相同单位".into());
            }
            let step_dec = Decimal::parse(&st_num)?;
            if step_dec.scaled <= 0 {
                return Err("扫描步长必须大于零".into());
            }
            let scale = base_scale.max(step_dec.scale);
            let a = start.rescale(scale)?;
            let b = end.rescale(scale)?;
            let step = step_dec.rescale(scale)?;
            let diff = b.checked_sub(a).ok_or(BAD)?;
            let abs_diff = diff.unsigned_abs();
            let ustep = step as u128;
            if abs_diff % ustep != 0 {
                return Err("扫描起止区间须能被步长整除，或改用指定点数".into());
            }
            let steps_u128 = abs_diff / ustep;
            if steps_u128 >= MAX_POINTS as u128 {
                return Err("按步长生成的扫描点数须在 2 到 8 个之间".into());
            }
            let n = (steps_u128 as usize) + 1;
            if !(MIN_POINTS..=MAX_POINTS).contains(&n) {
                return Err("按步长生成的扫描点数须在 2 到 8 个之间".into());
            }
            let dir = if diff > 0 { 1i128 } else { -1i128 };
            let mut out = Vec::with_capacity(n);
            for i in 0..n {
                let val = a + dir * step * (i as i128);
                out.push(format!("{} {unit}", Decimal::format_scaled(val, scale)));
            }
            Ok(out)
        }
        _ => Err("线性区间扫描请提供 count（点数）或 step_quote（步长）之一".into()),
    }
}

fn parse_cn_count(s: &str) -> Option<usize> {
    fn digit(c: char) -> Option<usize> {
        match c {
            '零' => Some(0),
            '一' => Some(1),
            '二' | '两' => Some(2),
            '三' => Some(3),
            '四' => Some(4),
            '五' => Some(5),
            '六' => Some(6),
            '七' => Some(7),
            '八' => Some(8),
            '九' => Some(9),
            _ => None,
        }
    }
    let chars: Vec<char> = s.chars().collect();
    match chars.as_slice() {
        [c] if *c == '十' => Some(10),
        [c] => digit(*c),
        ['十', u] => Some(10 + digit(*u)?),
        [t, '十'] => Some(digit(*t)? * 10),
        [t, '十', u] => Some(digit(*t)? * 10 + digit(*u)?),
        _ => None,
    }
}

/// Extract every explicit sweep point count mentioned in `original` (Arabic or Chinese numerals,
/// including >8 such as "12 个点" / "十二点" / "共 12" / "共十二"), while ignoring ordinals such as
/// "第一点做基准" / "第 1 点" and casual adverbs like "高一点".
pub(crate) fn extract_explicit_counts(original: &str) -> Vec<usize> {
    const SUFFIXES: &[&str] = &[
        "个点",
        "点",
        "组",
        "档",
        "步",
        "个工况",
        "个算例",
        "points",
        "point",
    ];
    const PHYS_UNITS: &[&str] = &["℃", "°C", "K", "m/s", "kg/s", "MPa", "kPa", "Pa", "mm"];
    let mut counts = Vec::new();
    let lower = original.to_ascii_lowercase();
    let bytes = lower.as_bytes();
    let mut i = 0;
    while i < bytes.len() {
        if bytes[i].is_ascii_digit() {
            let start = i;
            while i < bytes.len() && bytes[i].is_ascii_digit() {
                i += 1;
            }
            let end = i;
            let prev = lower[..start].chars().next_back();
            let next = lower[end..].chars().next();
            if prev.is_some_and(|c| c == '.' || c == '#' || c.is_ascii_alphabetic())
                || next.is_some_and(|c| c == '.')
            {
                continue;
            }
            let Ok(val) = lower[start..end].parse::<usize>() else {
                continue;
            };
            let after = lower[end..].trim_start();
            let before = original[..start].trim_end();
            // Skip ordinals ("第 1 点", "第 2 组").
            if before.ends_with('第') {
                continue;
            }
            let has_suffix = SUFFIXES.iter().any(|sfx| after.starts_with(sfx));
            let has_total_prefix = before.ends_with('共')
                && !PHYS_UNITS
                    .iter()
                    .any(|u| after.starts_with(&u.to_ascii_lowercase()))
                && !next.is_some_and(|c| c.is_ascii_alphabetic());
            if has_suffix || has_total_prefix {
                counts.push(val);
            }
        } else {
            i += 1;
        }
    }
    // Also detect Chinese numeral counts (e.g., "三个点", "十二点", "共十二", "十组").
    let cn_chars = [
        '零', '一', '二', '两', '三', '四', '五', '六', '七', '八', '九', '十',
    ];
    let chars: Vec<(usize, char)> = original.char_indices().collect();
    let mut ci = 0;
    while ci < chars.len() {
        if cn_chars.contains(&chars[ci].1) {
            let start_byte = chars[ci].0;
            let mut cj = ci;
            while cj < chars.len() && cn_chars.contains(&chars[cj].1) {
                cj += 1;
            }
            let end_byte = if cj < chars.len() {
                chars[cj].0
            } else {
                original.len()
            };
            let before = original[..start_byte].trim_end();
            let after = original[end_byte..].trim_start();
            // Skip ordinals ("第一点做基准", "第二组").
            if !before.ends_with('第') {
                if let Some(v) = parse_cn_count(&original[start_byte..end_byte]) {
                    let matched_sfx = SUFFIXES.iter().find(|sfx| after.starts_with(**sfx));
                    let has_total_prefix = before.ends_with('共')
                        && !PHYS_UNITS.iter().any(|u| {
                            after
                                .to_ascii_lowercase()
                                .starts_with(&u.to_ascii_lowercase())
                        });
                    // Avoid treating colloquial "高一点" / "慢一点" as count = 1.
                    let casual_one =
                        v == 1 && !has_total_prefix && matches!(matched_sfx, Some(&"点"));
                    if (matched_sfx.is_some() && !casual_one) || has_total_prefix {
                        counts.push(v);
                    }
                }
            }
            ci = cj;
        } else {
            ci += 1;
        }
    }
    counts
}

/// Verify an explicit sweep count matches every count stated in `original` (so "12 个点" / "共 25"
/// can never be shrunk to 2).
pub(crate) fn verify_count_in_text(original: &str, count: usize) -> Reply<()> {
    if !(MIN_POINTS..=MAX_POINTS).contains(&count) {
        return Err("参数扫描点数须在 2 到 8 个之间".into());
    }
    let counts = extract_explicit_counts(original);
    if !counts.is_empty() && counts.iter().all(|&c| c == count) {
        return Ok(());
    }
    Err("请在消息中明确指定扫描点数（例如「扫 5 个点」，且与原话点数一致）或步长".into())
}

fn conflicts_with_parameter(parameter: &str, base_changes: &[Change]) -> bool {
    fn side_pair(f: &str) -> &str {
        match f {
            "a_velocity" | "a_mass" => "a_flow",
            "b_velocity" | "b_mass" => "b_flow",
            other => other,
        }
    }
    let target = side_pair(parameter);
    base_changes.iter().any(|c| side_pair(&c.field) == target)
}

fn is_numeric_sweepable(field: &str) -> bool {
    !matches!(field, "a_fluid" | "b_fluid" | "topology")
}

fn history_matches(run: &Value, cfg: &Value) -> bool {
    if run["geometry"] != cfg["geometry"] {
        return false;
    }
    for side in ["A", "B"] {
        let inlet = &run["inlets"][side];
        let fluid = &cfg[format!("fluid_{side}")];
        if run["ports"][side] != cfg[format!("bc_{side}")]
            || ["T_in_K", "P_in_Pa", "type", "mass_flow_kg_s"]
                .iter()
                .any(|&k| inlet[k] != fluid[k])
            || (inlet["control"] == "velocity" && inlet["u_mps"] != fluid["u_mps"])
        {
            return false;
        }
    }
    true
}

#[cfg(test)]
pub(super) fn check_input<'a>(
    words: &super::instruction::Instruction<'a>,
    question: &str,
    input: &SweepInput,
    config: &Value,
) -> Reply<(Vec<String>, Vec<(std::ops::Range<usize>, &'a str)>)> {
    check_input_with_base(words, question, input, config, config)
}

pub(super) fn check_input_with_base<'a>(
    words: &super::instruction::Instruction<'a>,
    question: &str,
    input: &SweepInput,
    base: &Value,
    config: &Value,
) -> Reply<(Vec<String>, Vec<(std::ops::Range<usize>, &'a str)>)> {
    let counts = extract_explicit_counts(question);
    let mut explicit = Vec::new();
    let pts = match input.mode.as_str() {
        "values" => {
            if !(MIN_POINTS..=MAX_POINTS).contains(&input.quotes.len())
                || input.count.is_some()
                || input.step_quote.is_some()
                || input.start_quote.is_some()
                || input.end_quote.is_some()
            {
                return Err(BAD.into());
            }
            explicit.extend(input.quotes.iter().map(String::as_str));
            input.quotes.clone()
        }
        "linspace" => {
            if !is_numeric_sweepable(&input.parameter) || !input.quotes.is_empty() {
                return Err("线性扫描仅支持数值区间。工质及拓扑请使用列表".into());
            }
            let start = input.start_quote.as_deref().ok_or(BAD)?;
            let end = input.end_quote.as_deref().ok_or(BAD)?;
            explicit.extend([start, end]);
            match (input.step_quote.as_deref(), input.count) {
                (Some(step), None) if counts.is_empty() => explicit.push(step),
                (None, Some(n)) => verify_count_in_text(question, n)?,
                _ => return Err("点数和步长必须且只能指定一项".into()),
            }
            generate_linspace_quotes(start, end, input.count, input.step_quote.as_deref())?
        }
        _ => return Err(BAD.into()),
    };
    if counts.iter().any(|&n| n != pts.len()) {
        return Err("扫描点数与原话不一致".into());
    }
    let proof = words.cover_with_base(
        base,
        config,
        &input.base_changes,
        Some((&input.parameter, &explicit, input.step_quote.is_some())),
    )?;
    let values = &proof[input.base_changes.len()..];
    let range = values.windows(2).enumerate().any(|(i, w)| {
        let sep = question[w[0].0.end..w[1].0.start].trim();
        let interval = matches!(sep, "到" | "至" | "~" | "～" | "-" | "—" | "–")
            || sep.eq_ignore_ascii_case("to");
        interval && (input.mode == "values" || i == 0)
    });
    if (input.mode == "linspace") != range {
        return Err("请区分离散列表与明确区间，并注明点数或步长".into());
    }
    Ok((pts, proof))
}

pub async fn history_base(w: &mut Worker, r: &Reference) -> Reply<Value> {
    let facts = r.read(w).await?;
    let params = w
        .history_parameters(r.job_id.clone(), r.row_version)
        .await?;
    if params["job_id"] != r.job_id
        || params["number"] != r.number
        || !params["config"].is_object()
        || params["config_sha256"] != facts["config_sha256"]
        || !history_matches(&facts, &params["config"])
    {
        return Err("历史参数、网格或流控已变化，请核对后重新扫描".into());
    }
    let mut copy = w.history_copy(r.job_id.clone(), r.row_version).await?;
    if copy["source"]["config_sha256"] != facts["config_sha256"]
        || copy["gridChanged"] != false
        || copy["flowChanged"] != false
    {
        return Err("历史网格或流控已变化，请核对后重新扫描".into());
    }
    copy["source"]["result_sha256"] = facts["result_sha256"].clone();
    Ok(copy)
}

/// Parse, validate against user text, preview every point, and build a SweepProposal.
pub async fn propose(
    w: &mut Worker,
    input: SweepInput,
    question: &str,
    refs: &[Reference],
) -> Reply<SweepProposal> {
    let words = super::instruction::Instruction::parse(question)?;
    let named = words.base(input.preset.as_deref(), input.base_run)?;
    if input.preset.is_some() != (input.base_kind == "preset")
        || input.base_run.is_some() != (input.base_kind == "run")
    {
        return Err(BAD.into());
    }
    if !proposal::FIELDS.contains(&input.parameter.as_str()) {
        return Err(BAD.into());
    }
    if conflicts_with_parameter(&input.parameter, &input.base_changes) {
        return Err("扫描变量与固定修改项冲突（同字段或同侧流速与质量流量冲突）".into());
    }

    // 1) Resolve base config & grid mode (preset -> auto_grid=true; history run -> preserve grid).
    let mut archive = Value::Null;
    let (mut base_config, base_label, base_preset, base_run, auto_grid) =
        match input.base_kind.as_str() {
            "preset" => {
                let pid = input.preset.as_deref().ok_or(BAD)?;
                if !PRESETS.contains(&pid) {
                    return Err(BAD.into());
                }
                let case = w.cases.iter().find(|v| v["id"] == pid).ok_or(BAD)?;
                (
                    case["config"].clone(),
                    if named {
                        preset_label(pid).to_owned()
                    } else {
                        format!("建议基准 · {}", preset_label(pid))
                    },
                    Some(pid.to_owned()),
                    None,
                    true,
                )
            }
            "run" => {
                let num = input.base_run.ok_or(BAD)?;
                let r = refs
                    .iter()
                    .find(|r| r.number == num)
                    .ok_or(facts::INVALID)?
                    .clone();
                let mut copy = history_base(w, &r).await?;
                archive = copy["source"].take();
                let label = if copy["migration"].is_string() {
                    format!("#{num} · 复制 cfd_smooth 改用实验标定外推")
                } else {
                    format!("历史算例 #{num}")
                };
                (copy["config"].take(), label, None, Some(r), false)
            }
            _ => return Err(BAD.into()),
        };

    // Guard: 2D cases without physical depth Lz_m cannot sweep total mass flow.
    if matches!(input.parameter.as_str(), "a_mass" | "b_mass") {
        let nz = base_config["solver"]["Nz"].as_u64().unwrap_or(1);
        let lz = base_config["geometry"]["Lz_m"].as_f64();
        if nz <= 1 && !lz.is_some_and(|v| v.is_finite() && v > 0.) {
            return Err(
                "当前二维基准未设置物理深度 Lz，不能按总质量流量扫描，请改扫速度或改用含深度基准"
                    .into(),
            );
        }
    }

    let initial = base_config.clone();
    let mut base_sources = BTreeMap::new();
    proposal::apply(
        &mut base_config,
        &mut base_sources,
        &input.base_changes,
        "你说的",
    )?;
    let (point_quotes, evidence) =
        check_input_with_base(&words, question, &input, &initial, &base_config)?;
    let base_change_views = input
        .base_changes
        .iter()
        .zip(&evidence)
        .map(|(c, (_, raw))| SweepChangeView {
            field: c.field.clone(),
            field_label: parameter_label(&c.field).to_owned(),
            quote: (*raw).to_owned(),
        })
        .collect();

    // 3) Build each point, verify uniqueness, and run real Worker preview.
    let mut points = Vec::with_capacity(point_quotes.len());
    let mut seen_configs = HashSet::new();
    let mut total_cells = 0u64;
    for (idx, q) in point_quotes.iter().enumerate() {
        let mut cfg = base_config.clone();
        let mut srcs = base_sources.clone();
        let change = Change {
            field: input.parameter.clone(),
            quote: q.clone(),
        };
        let at = |e: String| format!("第 {} 点 · {e}", idx + 1);
        let origin = if input.mode == "linspace" {
            "自动推荐"
        } else {
            "你说的"
        };
        proposal::apply(&mut cfg, &mut srcs, &[change], origin).map_err(at)?;
        words.check_final(&initial, &cfg).map_err(at)?;
        let snapshot = w.report_preview_mode(cfg, auto_grid).await.map_err(at)?;
        if !seen_configs.insert(snapshot["config"].to_string()) {
            return Err(at("扫描点位存在重复数值，请检查扫描列表或区间".into()));
        }
        let actual_shape: Vec<u64> = snapshot["grid"]["actual_shape"]
            .as_array()
            .ok_or(super::IO)?
            .iter()
            .map(|v| v.as_u64().ok_or_else(|| super::IO.to_string()))
            .collect::<Reply<Vec<_>>>()?;
        let cell_count = snapshot["grid"]["cell_count"].as_u64().ok_or(super::IO)?;
        total_cells = total_cells.checked_add(cell_count).ok_or(super::IO)?;
        let warnings: Vec<String> = snapshot["report"]["warnings"]
            .as_array()
            .map(|arr| {
                arr.iter()
                    .filter_map(|w| w["message"].as_str())
                    .filter(|s| s.len() <= 512 && context::safe(s))
                    .map(String::from)
                    .collect()
            })
            .unwrap_or_default();
        let label = q.trim().to_owned();
        if label.is_empty() || label.len() > 64 || !context::safe(&label) {
            return Err(BAD.into());
        }
        let calibration = &snapshot["report"]["calibration_evidence"];
        if !facts::calibration_ok(calibration, "prepared") {
            return Err(at("标定证据缺失或已变化".into()));
        }
        let proposal_hash = proposal::digest(&json!({
            "kind": "sweep_point",
            "index": idx,
            "auto_grid": auto_grid,
            "snapshot": snapshot,
            "sources": srcs,
            "spans": evidence,
            "archive": archive,
        }))?;
        points.push(SweepPointPlan {
            view: SweepPointView {
                index: idx,
                label,
                proposal_hash,
                actual_shape,
                cell_count,
                warning_count: warnings.len(),
                calibration_evidence: Some(calibration.clone()),
                warnings,
            },
            snapshot,
        });
    }

    let sweep_id = uuid()?;
    let views: Vec<_> = points.iter().map(|p| &p.view).collect();
    let sweep_hash = proposal::digest(&json!({
        "format": "Sweep/v1",
        "sweep_id": sweep_id,
        "base_kind": input.base_kind,
        "auto_grid": auto_grid,
        "parameter": input.parameter,
        "points": views,
    }))?;

    Ok(SweepProposal {
        sweep_id,
        sweep_hash,
        base_kind: input.base_kind,
        base_label,
        base_preset,
        base_run,
        base_changes: base_change_views,
        auto_grid,
        parameter: input.parameter.clone(),
        parameter_label: parameter_label(&input.parameter).to_owned(),
        mode: input.mode,
        points,
        total_cells,
    })
}

fn is_hex64(s: &str) -> bool {
    s.len() == 64
        && s.bytes()
            .all(|b| b.is_ascii_hexdigit() && !b.is_ascii_uppercase())
}

fn is_safe_pos_u64(v: &Value) -> Option<u64> {
    v.as_u64().filter(|&n| (1..=MAX_SAFE_INT).contains(&n))
}

/// Validate Sweep/v1 events during journal replay (strictly mirrors Python thread_index.py).
pub fn validate_event(row: &Summary, value: &Value) -> Reply<()> {
    const JOURNAL_BAD: &str = "报告日志损坏或顺序异常，原件已保留";
    let obj = value.as_object().ok_or(JOURNAL_BAD)?;
    if value["format"] != "Sweep/v1" {
        return Err(JOURNAL_BAD.into());
    }
    let phase = value["phase"].as_str().ok_or(JOURNAL_BAD)?;
    let sweep_id = value["sweep_id"]
        .as_str()
        .filter(|s| super::valid_id(s))
        .ok_or(JOURNAL_BAD)?;
    let sweep_hash = value["sweep_hash"]
        .as_str()
        .filter(|s| is_hex64(s))
        .ok_or(JOURNAL_BAD)?;

    let mut proposed_map: HashMap<String, (String, usize)> = HashMap::new();
    let mut approved_set: HashSet<String> = HashSet::new();
    let mut used_reqs: HashSet<String> = HashSet::new();
    for prev in &row.events {
        if prev.kind == Kind::Approved {
            if let Ok(d) = journal::data(prev) {
                if let Some(req_id) = d["request_id"].as_str() {
                    used_reqs.insert(req_id.to_owned());
                }
            }
            continue;
        }
        if prev.kind != Kind::Sweep {
            continue;
        }
        let d = journal::data(prev)?;
        let Some(sid) = d["sweep_id"].as_str() else {
            continue;
        };
        if d["phase"] == "proposed" {
            let hash = d["sweep_hash"].as_str().unwrap_or("").to_owned();
            let count = d["points"].as_array().map_or(0, Vec::len);
            proposed_map.insert(sid.to_owned(), (hash, count));
        } else if d["phase"] == "approved" {
            approved_set.insert(sid.to_owned());
            if let Some(reqs) = d["point_requests"].as_array() {
                for r in reqs {
                    if let Some(s) = r.as_str() {
                        used_reqs.insert(s.to_owned());
                    }
                }
            }
        }
    }

    match phase {
        "proposed" => {
            const EXPECTED_KEYS: &[&str] = &[
                "format",
                "phase",
                "sweep_id",
                "sweep_hash",
                "base_kind",
                "base_label",
                "base_preset",
                "base_run",
                "base_changes",
                "auto_grid",
                "parameter",
                "parameter_label",
                "mode",
                "points",
                "total_cells",
            ];
            if obj.len() != EXPECTED_KEYS.len()
                || !EXPECTED_KEYS.iter().all(|k| obj.contains_key(*k))
                || proposed_map.contains_key(sweep_id)
            {
                return Err(JOURNAL_BAD.into());
            }
            let base_kind = value["base_kind"].as_str().ok_or(JOURNAL_BAD)?;
            match base_kind {
                "preset" => {
                    if !value["base_preset"]
                        .as_str()
                        .is_some_and(|p| PRESETS.contains(&p))
                        || !value["base_run"].is_null()
                        || value["auto_grid"] != true
                    {
                        return Err(JOURNAL_BAD.into());
                    }
                }
                "run" => {
                    const BASE_RUN_KEYS: &[&str] = &[
                        "number",
                        "job_id",
                        "row_version",
                        "expected_result_id",
                        "expected_sha256",
                    ];
                    if !value["base_preset"].is_null() || value["auto_grid"] != false {
                        return Err(JOURNAL_BAD.into());
                    }
                    let br = value["base_run"].as_object().ok_or(JOURNAL_BAD)?;
                    if br.len() != BASE_RUN_KEYS.len()
                        || !BASE_RUN_KEYS.iter().all(|k| br.contains_key(*k))
                        || is_safe_pos_u64(&br["number"]).is_none()
                        || is_safe_pos_u64(&br["row_version"]).is_none()
                        || !br["job_id"].as_str().is_some_and(super::valid_id)
                        || !(br["expected_result_id"].is_null()
                            || br["expected_result_id"]
                                .as_str()
                                .is_some_and(super::valid_id))
                        || !(br["expected_sha256"].is_null()
                            || br["expected_sha256"].as_str().is_some_and(is_hex64))
                    {
                        return Err(JOURNAL_BAD.into());
                    }
                }
                _ => return Err(JOURNAL_BAD.into()),
            }
            let base_label = value["base_label"].as_str().ok_or(JOURNAL_BAD)?;
            let param = value["parameter"].as_str().ok_or(JOURNAL_BAD)?;
            let param_label = value["parameter_label"].as_str().ok_or(JOURNAL_BAD)?;
            let mode = value["mode"].as_str().ok_or(JOURNAL_BAD)?;
            let total_cells = is_safe_pos_u64(&value["total_cells"]).ok_or(JOURNAL_BAD)?;
            if base_label.is_empty()
                || base_label.len() > 64
                || !context::safe(base_label)
                || !proposal::FIELDS.contains(&param)
                || param_label.is_empty()
                || param_label.len() > 32
                || !context::safe(param_label)
                || !matches!(mode, "values" | "linspace")
            {
                return Err(JOURNAL_BAD.into());
            }
            let base_changes = value["base_changes"].as_array().ok_or(JOURNAL_BAD)?;
            if base_changes.len() > proposal::FIELDS.len() {
                return Err(JOURNAL_BAD.into());
            }
            let mut seen_change_fields = HashSet::new();
            for ch in base_changes {
                let co = ch.as_object().ok_or(JOURNAL_BAD)?;
                if co.len() != 3 {
                    return Err(JOURNAL_BAD.into());
                }
                let f = ch["field"].as_str().ok_or(JOURNAL_BAD)?;
                let fl = ch["field_label"].as_str().ok_or(JOURNAL_BAD)?;
                let q = ch["quote"].as_str().ok_or(JOURNAL_BAD)?;
                if !proposal::FIELDS.contains(&f)
                    || f == param
                    || !seen_change_fields.insert(f)
                    || fl.is_empty()
                    || fl.len() > 32
                    || !context::safe(fl)
                    || q.is_empty()
                    || q.len() > 64
                    || !context::safe(q)
                {
                    return Err(JOURNAL_BAD.into());
                }
            }
            let points = value["points"].as_array().ok_or(JOURNAL_BAD)?;
            if !(MIN_POINTS..=MAX_POINTS).contains(&points.len()) {
                return Err(JOURNAL_BAD.into());
            }
            let mut seen_hashes = HashSet::new();
            let mut cell_sum = 0u64;
            for (expected_idx, pt) in points.iter().enumerate() {
                let po = pt.as_object().ok_or(JOURNAL_BAD)?;
                if po.len() != 7 + usize::from(po.contains_key("calibration_evidence"))
                    || points[0].get("calibration_evidence").is_some()
                        != po.contains_key("calibration_evidence")
                    || po
                        .get("calibration_evidence")
                        .is_some_and(|e| !facts::calibration_ok(e, "prepared"))
                {
                    return Err(JOURNAL_BAD.into());
                }
                let idx = pt["index"].as_u64().ok_or(JOURNAL_BAD)? as usize;
                let ph = pt["proposal_hash"]
                    .as_str()
                    .filter(|s| is_hex64(s))
                    .ok_or(JOURNAL_BAD)?;
                let lbl = pt["label"].as_str().ok_or(JOURNAL_BAD)?;
                let shape = pt["actual_shape"].as_array().ok_or(JOURNAL_BAD)?;
                let cells = is_safe_pos_u64(&pt["cell_count"]).ok_or(JOURNAL_BAD)?;
                let warnings = pt["warnings"].as_array().ok_or(JOURNAL_BAD)?;
                let wcount = pt["warning_count"].as_u64().ok_or(JOURNAL_BAD)? as usize;
                if idx != expected_idx
                    || !seen_hashes.insert(ph)
                    || lbl.is_empty()
                    || lbl.len() > 64
                    || !context::safe(lbl)
                    || !(2..=3).contains(&shape.len())
                    || wcount != warnings.len()
                    || warnings.iter().any(|w| {
                        !w.as_str()
                            .is_some_and(|s| s.len() <= 512 && context::safe(s))
                    })
                {
                    return Err(JOURNAL_BAD.into());
                }
                let mut prod = 1u64;
                for d in shape {
                    let dim = is_safe_pos_u64(d).ok_or(JOURNAL_BAD)?;
                    prod = prod.checked_mul(dim).ok_or(JOURNAL_BAD)?;
                }
                if prod != cells {
                    return Err(JOURNAL_BAD.into());
                }
                cell_sum = cell_sum.checked_add(cells).ok_or(JOURNAL_BAD)?;
            }
            if cell_sum != total_cells {
                return Err(JOURNAL_BAD.into());
            }
            Ok(())
        }
        "approved" => {
            const EXPECTED_KEYS: &[&str] = &[
                "format",
                "phase",
                "sweep_id",
                "sweep_hash",
                "selected_indices",
                "failure_policy",
                "point_requests",
            ];
            if obj.len() != EXPECTED_KEYS.len()
                || !EXPECTED_KEYS.iter().all(|k| obj.contains_key(*k))
                || approved_set.contains(sweep_id)
            {
                return Err(JOURNAL_BAD.into());
            }
            let Some((expected_hash, point_count)) = proposed_map.get(sweep_id) else {
                return Err(JOURNAL_BAD.into());
            };
            if expected_hash != sweep_hash {
                return Err(JOURNAL_BAD.into());
            }
            let policy = value["failure_policy"].as_str().ok_or(JOURNAL_BAD)?;
            if !matches!(policy, "stop_on_error" | "continue_on_error") {
                return Err(JOURNAL_BAD.into());
            }
            let indices = value["selected_indices"].as_array().ok_or(JOURNAL_BAD)?;
            let reqs = value["point_requests"].as_array().ok_or(JOURNAL_BAD)?;
            if !(MIN_POINTS..=*point_count).contains(&indices.len()) || reqs.len() != indices.len()
            {
                return Err(JOURNAL_BAD.into());
            }
            let mut prev_idx: Option<usize> = None;
            let mut seen_reqs = HashSet::new();
            for (iv, rv) in indices.iter().zip(reqs.iter()) {
                let idx = iv.as_u64().ok_or(JOURNAL_BAD)? as usize;
                if idx >= *point_count || prev_idx.is_some_and(|p| idx <= p) {
                    return Err(JOURNAL_BAD.into());
                }
                let req_id = rv.as_str().ok_or(JOURNAL_BAD)?;
                if !super::valid_id(req_id)
                    || !seen_reqs.insert(req_id)
                    || used_reqs.contains(req_id)
                {
                    return Err(JOURNAL_BAD.into());
                }
                prev_idx = Some(idx);
            }
            Ok(())
        }
        _ => Err(JOURNAL_BAD.into()),
    }
}

/// Verify a thread's journal holds a valid proposed -> approved Sweep/v1 chain matching the exact
/// sweep identity, hash, point index, proposal hash, and request slot position.
pub fn verify_approved_point(
    row: &Summary,
    sweep_id: &str,
    sweep_hash: &str,
    pos: usize,
    pt_idx: usize,
    proposal_hash: &str,
    req_id: &str,
) -> Reply<()> {
    let mut proposed_seq: Option<u64> = None;
    for event in &row.events {
        if event.kind != Kind::Sweep {
            continue;
        }
        let d = journal::data(event)?;
        if d["sweep_id"] != sweep_id {
            continue;
        }
        if d["phase"] == "proposed" {
            if d["sweep_hash"] == sweep_hash
                && d["points"]
                    .get(pt_idx)
                    .is_some_and(|p| p["index"] == pt_idx && p["proposal_hash"] == proposal_hash)
            {
                proposed_seq = Some(event.seq);
            }
        } else if d["phase"] == "approved" {
            if let Some(pseq) = proposed_seq {
                if event.seq > pseq
                    && d["sweep_hash"] == sweep_hash
                    && d["selected_indices"].get(pos).and_then(Value::as_u64) == Some(pt_idx as u64)
                    && d["point_requests"].get(pos).and_then(Value::as_str) == Some(req_id)
                {
                    return Ok(());
                }
            }
        }
    }
    Err(DENIED.into())
}

/// Validate a Kind::Approved event during journal replay/record: if its request_id belongs to an
/// approved Sweep/v1 slot, require exact 3-key shape, matching point proposal_hash, automatic=false,
/// and at most one Kind::Approved per slot (strictly mirrors Python thread_index.py).
pub fn validate_point_approved(row: &Summary, value: &Value) -> Reply<()> {
    const JOURNAL_BAD: &str = "报告日志损坏或顺序异常，原件已保留";
    let Some(req_id) = value.get("request_id").and_then(Value::as_str) else {
        return Ok(());
    };
    let mut proposed_hashes: HashMap<String, Vec<String>> = HashMap::new();
    let mut sweep_point_slots: HashMap<String, String> = HashMap::new();
    let mut seen_sweep_approved: HashSet<String> = HashSet::new();
    for prev in &row.events {
        if prev.kind == Kind::Sweep {
            let d = journal::data(prev)?;
            let Some(sid) = d["sweep_id"].as_str() else {
                continue;
            };
            if d["phase"] == "proposed" {
                if let Some(pts) = d["points"].as_array() {
                    let hashes: Vec<String> = pts
                        .iter()
                        .filter_map(|p| p["proposal_hash"].as_str().map(String::from))
                        .collect();
                    proposed_hashes.insert(sid.to_owned(), hashes);
                }
            } else if d["phase"] == "approved" {
                if let (Some(hashes), Some(indices), Some(reqs)) = (
                    proposed_hashes.get(sid),
                    d["selected_indices"].as_array(),
                    d["point_requests"].as_array(),
                ) {
                    for (iv, rv) in indices.iter().zip(reqs.iter()) {
                        if let (Some(idx), Some(r)) = (iv.as_u64(), rv.as_str()) {
                            if let Some(h) = hashes.get(idx as usize) {
                                sweep_point_slots.insert(r.to_owned(), h.clone());
                            }
                        }
                    }
                }
            }
        } else if prev.kind == Kind::Approved {
            if let Ok(d) = journal::data(prev) {
                if let Some(r) = d["request_id"].as_str() {
                    if sweep_point_slots.contains_key(r) {
                        seen_sweep_approved.insert(r.to_owned());
                    }
                }
            }
        }
    }
    if let Some(expected_hash) = sweep_point_slots.get(req_id) {
        let obj = value.as_object().ok_or(JOURNAL_BAD)?;
        if obj.len() != 3
            || !obj.contains_key("proposal_hash")
            || !obj.contains_key("request_id")
            || !obj.contains_key("automatic")
            || value["proposal_hash"].as_str() != Some(expected_hash.as_str())
            || value["automatic"] != Value::Bool(false)
            || seen_sweep_approved.contains(req_id)
        {
            return Err(JOURNAL_BAD.into());
        }
    }
    Ok(())
}

/// Memory-only approval gate for SweepProposal (never auto-approves).
pub struct PendingSweep {
    pub plan: SweepProposal,
    token: String,
    head: String,
    generation: u32,
    issued: Instant,
}

pub struct ApprovedSweep {
    pub thread_id: String,
    pub generation: u32,
    pub plan: SweepProposal,
    pub selected_indices: Vec<usize>,
    pub point_requests: Vec<String>,
    pub failure_policy: String,
}

#[derive(Default)]
pub struct SweepGate(HashMap<String, PendingSweep>);

impl SweepGate {
    pub fn forget(&mut self, thread_id: &str) {
        self.0.remove(thread_id);
    }

    pub fn offer(&mut self, row: &Summary, generation: u32, plan: SweepProposal) -> Reply<Value> {
        let token = proposal::digest(&json!([
            uuid()?,
            generation,
            row.id,
            row.hash,
            plan.sweep_id,
            plan.sweep_hash,
        ]))?;
        let inlets:Vec<_>=plan.points.iter().map(|p|json!({"index":p.view.index,"fluid_A":p.snapshot["config"]["fluid_A"],"fluid_B":p.snapshot["config"]["fluid_B"],"flows":p.snapshot["flows"]})).collect();
        let view = json!({
            "inlets":inlets,
            "sweep_token": token,
            "sweep": plan.event_payload(),
            "hash": row.hash,
        });
        self.0.retain(|_, p| {
            p.generation == generation && p.issued.elapsed() < Duration::from_secs(900)
        });
        if self.0.len() >= 16 {
            return Err("待确认扫描计划过多，请先处理已有计划".into());
        }
        self.0.insert(
            row.id.clone(),
            PendingSweep {
                plan,
                token,
                head: row.hash.clone(),
                generation,
                issued: Instant::now(),
            },
        );
        Ok(view)
    }

    pub fn peek(&self, row: &Summary, generation: u32) -> Option<&SweepProposal> {
        self.0
            .get(&row.id)
            .filter(|p| {
                !row.hidden
                    && p.head == row.hash
                    && p.generation == generation
                    && p.issued.elapsed() < Duration::from_secs(900)
            })
            .map(|p| &p.plan)
    }

    pub fn discard(
        &mut self,
        row: &Summary,
        generation: u32,
        sweep_id: &str,
        sweep_hash: &str,
    ) -> Reply<()> {
        if row.hidden {
            return Err(super::sweep_data::STALE.into());
        }
        if let Some(live) = self.0.get(&row.id) {
            if live.head == row.hash
                && live.generation == generation
                && live.plan.sweep_id == sweep_id
                && live.plan.sweep_hash == sweep_hash
            {
                self.0.remove(&row.id);
                return Ok(());
            }
            if live.head == row.hash
                && live.generation == generation
                && live.issued.elapsed() < Duration::from_secs(900)
            {
                return Err(super::sweep_data::STALE.into());
            }
        }
        let mut latest_proposed: Option<(String, String)> = None;
        let mut approved = false;
        for e in &row.events {
            if e.kind == Kind::Sweep {
                if let Ok(d) = journal::data(e) {
                    if d["phase"] == "proposed" {
                        if let (Some(sid), Some(sh)) =
                            (d["sweep_id"].as_str(), d["sweep_hash"].as_str())
                        {
                            latest_proposed = Some((sid.to_owned(), sh.to_owned()));
                            approved = false;
                        }
                    } else if d["phase"] == "approved"
                        && latest_proposed.as_ref().is_some_and(|(sid, sh)| {
                            d["sweep_id"] == *sid && d["sweep_hash"] == *sh
                        })
                    {
                        approved = true;
                    }
                }
            }
        }
        if !approved
            && latest_proposed
                .as_ref()
                .is_some_and(|(sid, sh)| sid == sweep_id && sh == sweep_hash)
        {
            if self.0.get(&row.id).is_some_and(|p| {
                p.head != row.hash
                    || p.generation != generation
                    || p.issued.elapsed() >= Duration::from_secs(900)
            }) {
                self.0.remove(&row.id);
            }
            return Ok(());
        }
        Err(super::sweep_data::STALE.into())
    }

    pub fn consume(
        &mut self,
        row: &Summary,
        generation: u32,
        sweep_id: &str,
        sweep_hash: &str,
        token: &str,
        selected_indices: Vec<usize>,
        failure_policy: String,
    ) -> Reply<ApprovedSweep> {
        let Some(entry) = self.0.get(&row.id) else {
            return Err(DENIED.into());
        };
        if row.hidden
            || entry.head != row.hash
            || entry.generation != generation
            || entry.issued.elapsed() >= Duration::from_secs(900)
            || token.is_empty()
            || entry.token != token
            || entry.plan.sweep_id != sweep_id
            || entry.plan.sweep_hash != sweep_hash
            || !matches!(
                failure_policy.as_str(),
                "stop_on_error" | "continue_on_error"
            )
        {
            return Err(DENIED.into());
        }
        let point_count = entry.plan.points.len();
        if !(MIN_POINTS..=point_count).contains(&selected_indices.len()) {
            return Err("请至少保留 2 个扫描点位".into());
        }
        for (i, &idx) in selected_indices.iter().enumerate() {
            if idx >= point_count || (i > 0 && idx <= selected_indices[i - 1]) {
                return Err(DENIED.into());
            }
        }
        let mut point_requests = Vec::with_capacity(selected_indices.len());
        for _ in 0..selected_indices.len() {
            point_requests.push(uuid()?);
        }
        let entry = self.0.remove(&row.id).ok_or(DENIED)?;
        Ok(ApprovedSweep {
            thread_id: row.id.clone(),
            generation,
            plan: entry.plan,
            selected_indices,
            point_requests,
            failure_policy,
        })
    }
}

/// Session-level active sweep lease shared between main.rs (CloseRequested / simulate)
/// and HarnessActor background runner.
#[derive(Clone, Debug, Serialize)]
pub struct PointRuntime {
    pub index: usize,
    pub label: String,
    pub request_id: String,
    pub state: String,
    pub job_id: Option<String>,
    pub number: Option<u64>,
    pub error: Option<String>,
}

#[derive(Clone, Debug, Serialize)]
pub struct SweepRuntimeSnapshot {
    pub seq: u64,
    pub sweep_id: String,
    pub thread_id: String,
    pub generation: u32,
    pub state: String,
    pub current_pos: usize,
    pub total: usize,
    pub active_job_id: Option<String>,
    pub failure_policy: String,
    pub points: Vec<PointRuntime>,
    pub message: Option<String>,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub(crate) enum Mutation {
    Run,
    Resume,
    Approve,
    Sweep,
    Study,
    Notebook,
    Settings,
    History,
    Apply,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub(crate) enum OwnerPhase {
    Reserved,
    Submitting,
    Running,
    Publishing,
    Stopping,
}

#[derive(Debug, Clone)]
pub(crate) struct Owner {
    pub generation: u32,
    pub serial: u64,
    pub kind: Mutation,
    pub request_id: String,
    pub job_id: Option<String>,
    pub thread_id: Option<String>,
    pub phase: OwnerPhase,
    pub stop_deadline: Option<tokio::time::Instant>,
}

impl Owner {
    pub fn matches(&self, other: &Self) -> bool {
        self.generation == other.generation
            && self.serial == other.serial
            && self.kind == other.kind
            && self.request_id == other.request_id
    }
}

#[derive(Default)]
pub struct SweepLease {
    pub(crate) owner: Option<Owner>,
    next_owner: u64,
    approval: Option<(std::thread::ThreadId, Owner)>,
    pub study: Option<crate::study::Lease>,
    pub retiring_study: bool,
    pub closing: bool,
    pub active: Option<SweepRuntimeSnapshot>,
    pub frozen_for_close: bool,
    pub stop_requested: bool,
    pub submitting: bool,
    pub stop_deadline: Option<tokio::time::Instant>,
    pub stop_error: Option<String>,
    pub stop_notify: std::sync::Arc<tokio::sync::Notify>,
    next_seq: u64,
}

impl SweepLease {
    pub(crate) fn reserve(
        &mut self,
        generation: u32,
        kind: Mutation,
        request_id: String,
        thread_id: Option<String>,
    ) -> Reply<Owner> {
        if self.occupied() {
            return Err("已有计算、研究或导出正在进行，或工作台正在关闭".into());
        }
        self.next_owner = self.next_owner.checked_add(1).ok_or("任务序号已耗尽")?;
        let owner = Owner {
            generation,
            serial: self.next_owner,
            kind,
            request_id,
            thread_id,
            job_id: None,
            phase: OwnerPhase::Reserved,
            stop_deadline: None,
        };
        // The approval journal and request binding run in the same synchronous poll.
        self.approval =
            (kind == Mutation::Approve).then(|| (std::thread::current().id(), owner.clone()));
        self.owner = Some(owner.clone());
        Ok(owner)
    }

    pub(crate) fn pending_approval(&mut self, generation: u32) -> Option<Owner> {
        let (thread, ticket) = self.approval.as_ref()?;
        if *thread != std::thread::current().id()
            || ticket.generation != generation
            || !self.owner.as_ref()?.matches(ticket)
        {
            return None;
        }
        self.approval.take().map(|(_, owner)| owner)
    }

    pub(crate) fn release(&mut self, ticket: &Owner) -> bool {
        if self.owner.as_ref().is_some_and(|o| o.matches(ticket)) {
            self.owner = None;
            return true;
        }
        false
    }

    pub(crate) fn abort_sweep(&mut self, generation: u32, id: &str) {
        if self.owner.as_ref().is_some_and(|o| {
            o.kind == Mutation::Sweep && o.generation == generation && o.request_id == id
        }) {
            self.active = None;
            self.owner = None;
        }
    }

    pub fn bump(&mut self) -> Option<SweepRuntimeSnapshot> {
        if let (Some(owner), Some(s)) = (&mut self.owner, &self.active) {
            if owner.kind == Mutation::Sweep
                && owner.generation == s.generation
                && owner.request_id == s.sweep_id
            {
                owner.job_id = s.active_job_id.clone();
                owner.stop_deadline = self.stop_deadline;
                owner.phase = if self.stop_requested {
                    OwnerPhase::Stopping
                } else {
                    OwnerPhase::Running
                };
                if !matches!(s.state.as_str(), "running" | "stopping") {
                    self.owner = None;
                }
            }
        }
        self.next_seq = self.next_seq.saturating_add(1);
        if let Some(a) = self.active.as_mut() {
            a.seq = self.next_seq;
            Some(a.clone())
        } else {
            None
        }
    }

    pub fn is_active(&self) -> bool {
        self.active
            .as_ref()
            .is_some_and(|s| matches!(s.state.as_str(), "running" | "stopping"))
    }

    pub fn occupied(&self) -> bool {
        self.closing || self.owner.is_some() || self.is_active() || self.study.is_some()
    }

    pub fn active_thread(&self) -> Option<&str> {
        self.active
            .as_ref()
            .filter(|s| matches!(s.state.as_str(), "running" | "stopping"))
            .map(|s| s.thread_id.as_str())
    }

    pub fn try_begin(&mut self, approved: &ApprovedSweep) -> Reply<SweepRuntimeSnapshot> {
        if self.occupied() {
            return Err("当前已有正在进行的参数扫描，请先等待完成或停止扫描".into());
        }
        self.next_seq = self.next_seq.saturating_add(1);
        let points: Vec<_> = approved
            .selected_indices
            .iter()
            .zip(approved.point_requests.iter())
            .map(|(&idx, req_id)| PointRuntime {
                index: idx,
                label: approved.plan.points[idx].view.label.clone(),
                request_id: req_id.clone(),
                state: "queued".into(),
                job_id: None,
                number: None,
                error: None,
            })
            .collect();
        let snap = SweepRuntimeSnapshot {
            seq: self.next_seq,
            sweep_id: approved.plan.sweep_id.clone(),
            thread_id: approved.thread_id.clone(),
            generation: approved.generation,
            state: "running".into(),
            current_pos: 0,
            total: points.len(),
            active_job_id: None,
            failure_policy: approved.failure_policy.clone(),
            points,
            message: None,
        };
        self.reserve(
            approved.generation,
            Mutation::Sweep,
            snap.sweep_id.clone(),
            Some(snap.thread_id.clone()),
        )?;
        self.active = Some(snap.clone());
        self.frozen_for_close = false;
        self.stop_requested = false;
        self.submitting = false;
        self.stop_deadline = None;
        self.stop_error = None;
        Ok(snap)
    }

    pub fn freeze_for_close(&mut self) -> Option<&'static str> {
        self.closing = true;
        if self.is_active() {
            self.frozen_for_close = true;
            Some(SWEEP_CLOSE_PROMPT)
        } else {
            None
        }
    }

    pub fn unfreeze_after_cancel_close(&mut self) {
        self.closing = false;
        self.frozen_for_close = false;
    }

    pub fn request_stop(
        &mut self,
        expected: Option<(&str, u32)>,
    ) -> Option<(
        SweepRuntimeSnapshot,
        Option<String>,
        bool,
        tokio::time::Instant,
    )> {
        let (active_job, was_submitting, deadline) = {
            let active = self.active.as_mut()?;
            if !matches!(active.state.as_str(), "running" | "stopping") {
                return None;
            }
            if let Some((expected_id, expected_gen)) = expected {
                if active.sweep_id != expected_id || active.generation != expected_gen {
                    return None;
                }
            }
            self.stop_requested = true;
            let dl = *self
                .stop_deadline
                .get_or_insert_with(|| tokio::time::Instant::now() + Duration::from_secs(10));
            active.state = "stopping".into();
            (active.active_job_id.clone(), self.submitting, dl)
        };
        self.stop_notify.notify_waiters();
        let snap = self.bump()?;
        Some((snap, active_job, was_submitting, deadline))
    }
}

/// Also forbid single-case automatic submission when the user text asks for a sweep, range,
/// or multi-value list ("分别计算 15、20 以及 25 m/s", "15 TO 25 m/s", "计算速度 15 20 25 m/s").
pub fn allow_single_auto(p: &proposal::Proposal, user_text: &str, memory_active: bool) -> bool {
    policy::automatic_with_memory(p, user_text, memory_active)
}
#[cfg(test)]
pub(crate) fn allow_single_auto_with_index(
    p: &proposal::Proposal,
    user_text: &str,
    memory_active: bool,
    index: &serde_json::Map<String, Value>,
) -> bool {
    policy::automatic_with_memory_and_index(p, user_text, memory_active, index)
}
