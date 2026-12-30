//! Freeze a hash-checked prefix. Templates only receive typed blocks.
use super::{
    assets, claims, comparison, context,
    document::{self, INVALID},
    events::Kind,
    html,
    journal::{self, Summary},
    markdown, sweep_chart, sweep_data,
};
use crate::{engine::Reply, save::SaveKind, Session};
use serde::Deserialize;
use serde_json::{json, Value};
use std::{
    collections::{HashMap, HashSet},
    path::Path,
};

#[derive(Deserialize, Clone, Copy, PartialEq, Eq)]
#[serde(rename_all = "snake_case")]
enum Format {
    Html,
    Markdown,
}
#[derive(Clone, Deserialize, PartialEq, Eq)]
#[serde(deny_unknown_fields)]
pub struct Options {
    pub id: String,
    pub hash: String,
    through_seq: u64,
    format: Format,
    include_prompts: bool,
    include_ai_notes: bool,
    include_incomplete_appendix: bool,
    embed_png: bool,
    #[serde(default)]
    charts: Vec<sweep_chart::Selection>,
}
pub const SUPERSEDED: &str = "导出预览已更新";

#[derive(Clone, Default)]
pub struct PreviewStop(pub Option<tokio::sync::watch::Receiver<bool>>);

impl PreviewStop {
    pub fn check(&self) -> Reply<()> {
        if self.0.as_ref().is_some_and(|rx| *rx.borrow()) {
            return Err(SUPERSEDED.into());
        }
        Ok(())
    }
}

impl Options {
    pub fn kind(&self) -> SaveKind {
        match self.format {
            Format::Html => SaveKind::ReportHtml,
            Format::Markdown => SaveKind::ReportMarkdown {
                embed_png: self.embed_png,
            },
        }
    }
}
pub struct Picture {
    pub caption: String,
    pub digest: String,
    pub encoded: Option<std::sync::Arc<str>>,
}
pub enum Block {
    Chapter(String),
    Heading(String),
    Text(String),
    Foot(String),
    Table(Vec<&'static str>, Vec<Vec<String>>),
    Pair(Vec<Picture>),
    Chart(Picture),
}
use Block::*;
#[derive(Default)]
pub struct ReportDocument {
    pub blocks: Vec<Block>,
    pub status: &'static str,
    pub recorded: String,
    chapters: usize,
    figures: usize,
    missing: usize,
    withheld: usize,
    excess: usize,
}
pub struct Output {
    pub meta: Value,
    pub bytes: Vec<u8>,
}
impl Output {
    pub fn ready(&self) -> Reply<()> {
        if self.meta["over_limit"] == true {
            return Err("文件超限，请缩小记录范围或改用纯文本 Markdown".into());
        }
        if self.bytes.is_empty() {
            return Err("没有可导出的章节，请选择需要的内容".into());
        }
        Ok(())
    }
}

const HIDDEN: &str = "〔含敏感内容，已省略〕";
const CHECKED: &str = "原件已复核";
const ARCHIVED: &str = "历史快照，原件未复核";
pub const READER: &str = "部分 Markdown 阅读器不显示内嵌图片。打印请使用 HTML 印刷版。";

// Reject the entire passage when its boundaries are ambiguous.
pub(crate) fn passage(s: &str) -> String {
    let clean: String = s
        .chars()
        .filter(|&c| !super::memory::is_invisible(c))
        .collect();
    let text = clean.split_whitespace().collect::<Vec<_>>().join(" ");
    let low = text.to_lowercase();
    let user = std::env::var("USERNAME").unwrap_or_default().to_lowercase();
    if !context::safe(&text)
        || (!user.is_empty() && low.contains(&user))
        || [
            "www.",
            "http:",
            "https:",
            "ftp:",
            "api key",
            "private key",
            "access_key",
            "reasoning content",
            "panic at",
            "panicked at",
            "stacktrace",
            "stack backtrace",
            "localhost",
            "developer message",
            "javascript:",
            "data:",
            "mailto:",
            "apikey",
            "password",
            "authorization",
            "token",
            "proxy",
            "system prompt",
            "system:",
            "stack trace",
            "traceback",
            "tool_calls",
            "onerror",
            "<script",
            "<iframe",
            "<object",
            "密钥",
            "密码",
            "系统提示",
        ]
        .iter()
        .any(|s| low.contains(s))
        || text.chars().any(|c| c.is_control())
        || text.contains(['@', '\\', '<', '>'])
        || text
            .replace("m/s", "")
            .replace("kg/s", "")
            .replace("W/m", "")
            .contains('/')
        || text
            .split(|c: char| !c.is_ascii_alphanumeric() && !matches!(c, '-' | '_'))
            .any(|s| s.len() >= 20)
        || text
            .split('.')
            .skip(1)
            .any(|p| p.starts_with(|c: char| c.is_ascii_alphabetic()))
    {
        return HIDDEN.into();
    }
    if text.starts_with(['=', '+', '-']) {
        format!("’{text}")
    } else {
        text
    }
}
fn quoted(msg: &Value, sets: &HashMap<u64, Value>, event_seq: u64) -> Reply<String> {
    let Some(parts) = msg["segments"].as_array() else {
        return Ok(passage(msg["text"].as_str().ok_or(INVALID)?));
    };
    let mut raw_probe = String::new();
    let mut stitched = String::new();
    for part in parts {
        if let Some(s) = part["text"].as_str() {
            raw_probe.push_str(s);
            stitched.push_str(s);
            continue;
        }
        let r = &part["reference"];
        let ref_seq = r["seq"].as_u64().ok_or(INVALID)?;
        if ref_seq >= event_seq {
            return Err(INVALID.into());
        }
        let set = sets.get(&ref_seq).ok_or(INVALID)?;
        if r["fact_set_id"] != set["id"] {
            return Err(INVALID.into());
        }
        let col = r["column"].as_u64().ok_or(INVALID)? as usize;
        if let Some((_, alias)) = claims::study_column(set, col) {
            let k = r["metric"].as_str().ok_or(INVALID)?;
            let m = claims::study_metric(set, col, k).ok_or(INVALID)?;
            raw_probe.push_str("〔核验指标〕");
            stitched.push_str(&format!(
                "〔{alias} · {k} {} {}〕",
                m["value"],
                m["unit"].as_str().ok_or(INVALID)?
            ));
            continue;
        }
        let run = set["runs"]
            .get(r["column"].as_u64().ok_or(INVALID)? as usize)
            .ok_or(INVALID)?;
        let k = r["metric"].as_str().ok_or(INVALID)?;
        let m = claims::metric(run, k).ok_or(INVALID)?;
        // Probe raw text with a neutral token so verified metric units (e.g. W/K, W/(m2 K))
        // never trip the raw path/slash filter while untrusted raw segments remain scrubbed.
        raw_probe.push_str("〔核验指标〕");
        stitched.push_str(&format!(
            "〔#{} · {} {} {}〕",
            run["number"],
            k,
            m["value"],
            m["unit"].as_str().ok_or(INVALID)?
        ));
    }
    if passage(&raw_probe) == HIDDEN {
        return Ok(HIDDEN.into());
    }
    let clean = stitched;
    if clean.starts_with(['=', '+', '-']) {
        Ok(format!("’{clean}"))
    } else {
        Ok(clean)
    }
}
fn shape(v: &Value) -> Reply<String> {
    let dims = v.as_array().ok_or(INVALID)?;
    if !(2..=3).contains(&dims.len()) || !dims.iter().all(Value::is_u64) {
        return Err(INVALID.into());
    }
    Ok(dims
        .iter()
        .map(Value::to_string)
        .collect::<Vec<_>>()
        .join(" × "))
}
fn num(v: &Value) -> Reply<String> {
    v.as_number()
        .map(ToString::to_string)
        .ok_or_else(|| INVALID.into())
}
fn gate(v: &Value) -> &'static str {
    match v.as_bool() {
        Some(true) => "通过",
        Some(false) => "未通过",
        None => "未核实",
    }
}
fn check_core(r: &Value) -> Reply<()> {
    let flags = ["converged", "physics_ok", "applicability_ok"];
    if !matches!(r["topology"].as_str(), Some("Gyroid" | "Diamond"))
        || r["result_id"].as_str().is_none_or(|s| !super::valid_id(s))
        || flags
            .iter()
            .any(|k| !r.get(*k).is_some_and(|v| v.is_boolean() || v.is_null()))
        || !r["reasons"].is_array()
        || r["eligibility"] == "eligible" && !comparison::eligible(r)
        || !r["cell_count"].is_u64()
        || !r["geometry"].is_object()
        || !r["ports"].is_object()
        || r["cell_count"].as_u64()
            != r["actual_shape"]
                .as_array()
                .and_then(|arr| arr.iter().try_fold(1u64, |n, v| n.checked_mul(v.as_u64()?)))
        || r["nu_only_applicability"] == true
            && (r["eligibility"] != "rejected"
                || r["applicability_ok"] != false
                || !comparison::eligible(r))
    {
        return Err(INVALID.into());
    }
    Ok(())
}

const NAMES: [&str; 6] = [
    "换热量 Q",
    "A 出口温度",
    "B 出口温度",
    "A 压降",
    "B 压降",
    "能量不平衡率",
];
fn calibration_blocks(r: &Value, blocks: &mut Vec<Block>) -> Reply<()> {
    let Some(e) = r.get("calibration_evidence") else {
        blocks.push(Text(format!(
            "{}。沿用原归档的阻力与换热设置，未核实实验组合。",
            super::facts::LEGACY
        )));
        if let Some(note) = super::facts::legacy_co2_note(r) {
            blocks.push(Text(note.into()));
        }
        return Ok(());
    };
    if !super::facts::calibration_ok(e, "solved") {
        return Err(INVALID.into());
    }
    blocks.push(Text(format!(
        "{} · desktop_hx_v1 · 执行证据 SHA-256 {}",
        super::facts::physics_label(r),
        e["overall"]["evidence_sha256"].as_str().ok_or(INVALID)?
    )));
    blocks.push(Foot(format!(
        "公式 {} · 资源 SHA-256 {}",
        e["formula_version"],
        e["resources_sha256"].as_str().ok_or(INVALID)?
    )));
    for side in ["A", "B"] {
        let s = &e["sides"][side];
        let d = &s["drag"];
        let t = &s["thermal"];
        let verified = if super::facts::measured(e)
            && s["measured_match"] == true
            && s["reasons"].as_array().is_some_and(Vec::is_empty)
        {
            match s["campaign_record_id"].as_str().map(str::trim) {
                Some(id) if !id.is_empty() => format!("实测内 · {id}"),
                _ => "实测组合未核实，按外推处理".into(),
            }
        } else {
            "实测组合未核实，按外推处理".into()
        };
        blocks.push(Text(format!(
            "{side} 侧 {} · {verified} · 入口速度 {} m/s · 阻力源 {} · 试验 {} · sK {} · sF {} {}",
            s["fluid"].as_str().ok_or(INVALID)?,
            s["resolved_u_mps"],
            s["source_fluid"].as_str().ok_or(INVALID)?,
            d["campaign"],
            d["sK"],
            d["sF_mode"],
            d["sF_or_range"]
        )));
        let alpha = if t["alpha_applied"] == true {
            format!("α {} · {}", t["alpha"], t["parameter_version"])
        } else {
            "未使用 α 倍率".into()
        };
        blocks.push(Text(format!(
            "{side} 侧换热 {} · {} · {} · {}",
            t["base_model"], t["mode"], alpha, t["floor_rule"]
        )));
        for reason in s["reasons"].as_array().ok_or(INVALID)? {
            blocks.push(Foot(format!(
                "{side} 侧 {} · {} · 观测 {} {} · 参考 {} · 数量 {} · 采样位置 {}",
                reason["target"].as_str().ok_or(INVALID)?,
                reason["code"].as_str().ok_or(INVALID)?,
                reason["observed"],
                reason["unit"].as_str().ok_or(INVALID)?,
                reason["reference"],
                reason["count"],
                reason["sample_index"]
            )));
        }
    }
    Ok(())
}

fn run_blocks(r: &Value, blocks: &mut Vec<Block>) -> Reply<()> {
    let n = &r["number"];
    let nu = r["nu_only_applicability"] == true;
    let verdict = if comparison::eligible(r) {
        "通过计算门槛"
    } else if r["eligibility"] == "rejected" {
        "不可用于设计"
    } else {
        "未核实"
    };
    blocks.push(Heading(format!(
        "#{n} · {}D {}　{}",
        r["dimension"],
        r["topology"].as_str().ok_or(INVALID)?,
        verdict
    )));
    calibration_blocks(r, blocks)?;
    let g = &r["geometry"];
    let mut sizes = vec![num(&g["L_dom_m"])?, num(&g["H_dom_m"])?];
    if r["dimension"] == 3 {
        sizes.push(num(&g["Lz_m"])?)
    }
    blocks.push(Text(format!(
        "外域 {} m　胞元 {} mm　壁厚 {} mm　导热系数 {} W/(m·K)",
        sizes.join(" × "),
        num(&g["L_cell_mm"])?,
        num(&g["t_wall_mm"])?,
        num(&g["k_s_W_mK"])?
    )));
    blocks.push(Text(format!(
        "请求网格 {}　实际网格 {}（{} 单元）",
        shape(&r["requested_shape"])?,
        shape(&r["actual_shape"])?,
        num(&r["cell_count"])?
    )));
    let mut input = vec![];
    for side in ["A", "B"] {
        let v = &r["inlets"][side];
        let flow = match v["control"].as_str() {
            Some("mass") => format!("质量流量 {} kg/s", num(&v["mass_flow_kg_s"])?),
            Some("velocity") => "速度".into(),
            _ => return Err(INVALID.into()),
        };
        let name = match v["type"].as_str() {
            Some("air") => "空气",
            Some("water") => "水",
            Some("sco2") => "sCO₂",
            Some("co2") => "CO₂",
            _ => return Err(INVALID.into()),
        };
        input.push(vec![
            format!("{side} · {name}"),
            flow,
            num(&v["T_in_K"])?,
            num(&v["P_in_Pa"])?,
            num(&v["u_mps"])?,
            ["+X", "−X", "+Y", "−Y", "+Z", "−Z"]
                .get(r["ports"][side]["dir"].as_u64().ok_or(INVALID)? as usize)
                .ok_or(INVALID)?
                .to_string(),
        ]);
    }
    blocks.push(Table(
        vec![
            "工质",
            "控制方式",
            "入口温度 / K",
            "压力 / Pa",
            "速度 / m/s",
            "流向",
        ],
        input,
    ));
    for side in ["A", "B"] {
        let port = &r["ports"][side];
        let mut widths = Vec::new();
        for (key, name) in [
            ("in_ctr", "入口中心"),
            ("in_w", "入口宽"),
            ("out_ctr", "出口中心"),
            ("out_w", "出口宽"),
            ("in_z_ctr", "入口第二轴中心"),
            ("in_z_w", "入口第二轴宽"),
            ("out_z_ctr", "出口第二轴中心"),
            ("out_z_w", "出口第二轴宽"),
        ] {
            if port[key].is_number() {
                widths.push(format!("{name} {}", num(&port[key])?))
            }
        }
        if !widths.is_empty() {
            blocks.push(Foot(format!("{side} 端口（m）　{}", widths.join("　"))))
        }
    }
    let mut metrics = vec![];
    for (k, name) in comparison::METRICS.into_iter().zip(NAMES) {
        let m = &r["metrics"][k];
        metrics.push(vec![
            name.into(),
            if m["value"].is_null() {
                "不可用".into()
            } else {
                num(&m["value"])?
            },
            m["unit"].as_str().ok_or(INVALID)?.into(),
        ]);
    }
    blocks.push(Table(vec!["求解指标", "原值", "单位"], metrics));
    let h30_names = [
        ("LMTD", "对数平均温差 LMTD"),
        ("UA", "总热导 UA"),
        ("U", "总传热系数 U"),
        ("effectiveness", "换热有效度 ε"),
        ("NTU", "传热单元数 NTU"),
        ("h_v_A", "A 侧体积换热系数 hv"),
        ("h_v_B", "B 侧体积换热系数 hv"),
        ("h_A_A", "A 侧表面换热系数 hA"),
        ("h_A_B", "B 侧表面换热系数 hA"),
        ("Nu_A", "A 侧努塞尔数 Nu"),
        ("Nu_B", "B 侧努塞尔数 Nu"),
        ("Re_A", "A 侧雷诺数 Re"),
        ("Re_B", "B 侧雷诺数 Re"),
        ("f_D_A", "A 侧达西摩擦因子 fD"),
        ("f_D_B", "B 侧达西摩擦因子 fD"),
        ("f_F_A", "A 侧范宁摩擦因子 fF"),
        ("f_F_B", "B 侧范宁摩擦因子 fF"),
    ];
    if let Some(obj) = r["metrics"].as_object() {
        let mut h30_rows = vec![];
        for (k, name) in h30_names {
            if let Some(m) = obj.get(k) {
                h30_rows.push(vec![
                    name.into(),
                    if m["value"].is_null() {
                        "不可用".into()
                    } else {
                        num(&m["value"])?
                    },
                    m["unit"].as_str().ok_or(INVALID)?.into(),
                ]);
            }
        }
        if !h30_rows.is_empty() {
            blocks.push(Table(vec!["工程性能指标（H30）", "原值", "单位"], h30_rows));
            if let (Some(da), Some(db)) = (
                r["ports"]["A"]["dir"].as_u64(),
                r["ports"]["B"]["dir"].as_u64(),
            ) {
                if (da / 2) != (db / 2) {
                    blocks.push(Foot(
                        "叉流按逆流端差计算，未作叉流修正（LMTD、UA、U、NTU 均为逆流基准表观值）。"
                            .into(),
                    ));
                }
            }
        }
    }
    let orig = r["eligibility"].as_str().ok_or(INVALID)?;
    blocks.push(Text(format!(
        "收敛{}　物理{}　适用范围{}。计算核查不代表实验验证。",
        gate(&r["converged"]),
        gate(&r["physics_ok"]),
        if nu {
            "通过"
        } else {
            gate(&r["applicability_ok"])
        }
    )));
    let reasons = r["reasons"]
        .as_array()
        .ok_or(INVALID)?
        .iter()
        .map(|s| match s.as_str() {
            Some("physical") => "物理",
            Some("model_scope") => "模型适用域",
            Some("applicability") => "适用范围",
            Some("convergence") => "收敛",
            Some("execution") => "执行",
            _ => "其他核查",
        })
        .collect::<Vec<_>>()
        .join("、");
    blocks.push(Foot(format!(
        "#{n} 原始资格 {orig} · 原始适用范围{}{}{}",
        gate(&r["applicability_ok"]),
        if reasons.is_empty() {
            String::new()
        } else {
            format!(" · {reasons}")
        },
        if nu {
            "。桌面判定仅忽略 Nu 关联式范围超限。"
        } else {
            ""
        }
    )));
    blocks.push(Foot(format!(
        "尝试 {} · 构建 {} · 配置 {} · 求解设置 {}",
        r["attempt_no"],
        &r["build_sha256"].as_str().ok_or(INVALID)?[..12],
        &r["config_sha256"].as_str().ok_or(INVALID)?[..12],
        &r["settings_sha256"].as_str().ok_or(INVALID)?[..12]
    )));
    for (k, name) in [("result_sha256", "结果"), ("metrics_sha256", "指标")] {
        blocks.push(Foot(format!(
            "#{n} {name} SHA-256　{}",
            r[k].as_str().ok_or(INVALID)?
        )));
    }
    Ok(())
}

fn differences(set: &Value, blocks: &mut Vec<Block>) -> Reply<()> {
    let d = &set["comparison"];
    if d.is_null() {
        return Ok(());
    }
    if d["grouped_only"] == true {
        blocks.push(Heading("按标定口径分组".into()));
        blocks.push(Text(
            "各组使用不同的标定口径或资源，不计算跨组差值、PEC 或排名。".into(),
        ));
        for group in d["groups"].as_array().ok_or(INVALID)? {
            let numbers = group["columns"]
                .as_array()
                .ok_or(INVALID)?
                .iter()
                .map(|i| {
                    let n = i.as_u64().ok_or(INVALID)? as usize;
                    Ok(format!("#{}", set["runs"][n]["number"]))
                })
                .collect::<Reply<Vec<_>>>()?;
            blocks.push(Text(format!(
                "{} · {}",
                group["policy_id"],
                numbers.join("、")
            )));
        }
        return Ok(());
    }
    blocks.push(Heading(format!("派生对比 · 基准 #{}", d["baseline"])));
    blocks.push(Text("差值为目标减基准，相对变化以基准为分母。能量不平衡率差值用百分点表示。多因素同时变化时，不可归因于单一因素。".into()));
    for (i, col) in d["columns"]
        .as_array()
        .ok_or(INVALID)?
        .iter()
        .enumerate()
        .skip(1)
    {
        let changed = col["changed_factors"]
            .as_array()
            .ok_or(INVALID)?
            .iter()
            .filter_map(Value::as_str)
            .collect::<Vec<_>>()
            .join("、");
        blocks.push(Text(format!(
            "#{}　差异项 · {}",
            col["number"],
            if changed.is_empty() {
                "未发现"
            } else {
                &changed
            }
        )));
        let mut rows = vec![];
        for (key, name) in NAMES.into_iter().enumerate() {
            let c = &d["rows"][key]["cells"][i];
            let unit = if key == 5 {
                "百分点"
            } else {
                set["runs"][i]["metrics"][comparison::METRICS[key]]["unit"]
                    .as_str()
                    .ok_or(INVALID)?
            };
            let reason = c["reason"].as_str().ok_or(INVALID)?;
            let delta = if c["delta"].is_null() {
                "—".into()
            } else {
                format!("{} {unit}", num(&c["delta"])?)
            };
            rows.push(vec![
                name.into(),
                delta,
                if reason.is_empty() {
                    format!("{} %", num(&c["relative_pct"])?)
                } else {
                    reason.into()
                },
            ]);
        }
        blocks.push(Table(vec!["指标", "差值", "相对变化 / 限制"], rows));
        if let Some(eng_rows) = d["engineering_rows"].as_array().filter(|a| !a.is_empty()) {
            let mut h30_diff = vec![];
            for side in ["A", "B"] {
                let p = &d["pec"][side][i];
                if !p.is_null() {
                    let val = if p["status"] == "available" && p["value"].is_number() {
                        num(&p["value"])?
                    } else {
                        "—".into()
                    };
                    let note = p["reason"].as_str().unwrap_or("");
                    h30_diff.push(vec![
                        format!("{side} 侧综合评价因子 PEC"),
                        val,
                        if note.is_empty() {
                            "相对基准".into()
                        } else {
                            note.into()
                        },
                    ]);
                }
            }
            for row in eng_rows {
                let k = row["metric"].as_str().ok_or(INVALID)?;
                let c = &row["cells"][i];
                let unit = set["runs"][i]["metrics"][k]["unit"]
                    .as_str()
                    .or_else(|| set["runs"][0]["metrics"][k]["unit"].as_str())
                    .unwrap_or("");
                let reason = c["reason"].as_str().unwrap_or("");
                let delta = if c["delta"].is_null() {
                    "—".into()
                } else if unit == "1" || unit.is_empty() {
                    num(&c["delta"])?
                } else {
                    format!("{} {unit}", num(&c["delta"])?)
                };
                h30_diff.push(vec![
                    k.into(),
                    delta,
                    if reason.is_empty() && c["relative_pct"].is_number() {
                        format!("{} %", num(&c["relative_pct"])?)
                    } else if reason.is_empty() {
                        "—".into()
                    } else {
                        reason.into()
                    },
                ]);
            }
            blocks.push(Table(
                vec!["工程性能指标 / PEC", "值或差值", "相对变化 / 限制"],
                h30_diff,
            ));
        }
    }
    Ok(())
}

fn date(ms: u64) -> Reply<String> {
    use windows_sys::Win32::Foundation::{FILETIME, SYSTEMTIME};
    #[link(name = "kernel32")]
    extern "system" {
        fn FileTimeToSystemTime(file: *const FILETIME, system: *mut SYSTEMTIME) -> i32;
    }
    let ticks = ms
        .checked_add(11644473600000)
        .and_then(|t| t.checked_mul(10000))
        .ok_or(INVALID)?;
    let file = FILETIME {
        dwLowDateTime: ticks as u32,
        dwHighDateTime: (ticks >> 32) as u32,
    };
    let mut d = SYSTEMTIME::default();
    if unsafe { FileTimeToSystemTime(&file, &mut d) } == 0 {
        return Err(INVALID.into());
    }
    Ok(format!(
        "{:04}-{:02}-{:02} {:02}:{:02} UTC",
        d.wYear, d.wMonth, d.wDay, d.wHour, d.wMinute
    ))
}

fn base64(png: &[u8]) -> Reply<String> {
    use windows_sys::Win32::Security::Cryptography::{
        CryptBinaryToStringA, CRYPT_STRING_BASE64, CRYPT_STRING_NOCRLF,
    };
    let mut buf = vec![0; png.len().div_ceil(3) * 4 + 1];
    let mut n = buf.len() as u32;
    if unsafe {
        CryptBinaryToStringA(
            png.as_ptr(),
            png.len() as u32,
            CRYPT_STRING_BASE64 | CRYPT_STRING_NOCRLF,
            buf.as_mut_ptr(),
            &mut n,
        )
    } == 0
        || n as usize + 1 != buf.len()
    {
        return Err(assets::BAD.into());
    }
    buf.pop();
    String::from_utf8(buf).map_err(|_| assets::BAD.into())
}

fn caption(seq: u64, v: &Value, r: &Value) -> Reply<String> {
    let (quantity, unit) = match v["quantity"].as_str() {
        Some("temperature") => ("温度", "K"),
        Some("pressure") => ("压力", "Pa"),
        Some("speed") => ("速度", "m/s"),
        _ => return Err(assets::BAD.into()),
    };
    let phase = ["流体 A", "流体 B", "固体 S"][v["phase"].as_u64().ok_or(assets::BAD)? as usize];
    let mode = if r["dimension"] == 2 {
        "平面".into()
    } else if v["mode"] == 3 {
        format!("切片 z = {} m", num(&v["z_m"])?)
    } else {
        ["外表面", "晶格", "剖切"][v["mode"].as_u64().ok_or(assets::BAD)? as usize].to_string()
    };
    Ok(format!(
        "图 {seq} · #{} {phase}{quantity} · {mode} · 独立量程 {} 至 {} {unit}",
        r["number"],
        num(&v["limits"][0])?,
        num(&v["limits"][1])?
    ))
}

fn origin(card: &Value) -> String {
    let mut sources = vec![];
    for (key, name) in [
        ("fluid_A.T_in_K", "A 温度"),
        ("fluid_A.P_in_Pa", "A 压力"),
        ("fluid_A.u_mps", "A 速度"),
        ("fluid_A.mass_flow_kg_s", "A 流量"),
        ("fluid_B.T_in_K", "B 温度"),
        ("fluid_B.P_in_Pa", "B 压力"),
        ("fluid_B.u_mps", "B 速度"),
        ("fluid_B.mass_flow_kg_s", "B 流量"),
        ("geometry.L_cell_mm", "胞元"),
        ("geometry.t_wall_mm", "壁厚"),
        ("solver.Nx", "网格"),
    ] {
        if let Some(s @ ("你说的" | "你改的" | "自动推荐" | "预设补全")) =
            card["sources"][key]["origin"].as_str()
        {
            sources.push(format!("{name} · {s}"))
        }
    }
    sources.join("，")
}
fn chart_blocks(
    view: &Value,
    choice: &sweep_chart::Choice,
    embed: bool,
    remaining: usize,
    doc: &mut ReportDocument,
) -> Reply<usize> {
    let plot = sweep_chart::selected(view, choice)?;
    let (bytes, digest) = sweep_chart::render(view, choice, sweep_chart::Format::Png)?;
    let size = if embed {
        bytes.len().div_ceil(3) * 4
    } else {
        0
    };
    let encoded = if size > remaining {
        doc.excess += size;
        None
    } else if embed {
        Some(base64(&bytes)?.into())
    } else {
        None
    };
    let title = sweep_chart::title(plot);
    let points = view["points"].as_array().ok_or(INVALID)?;
    let marks = plot["marks"].as_array().ok_or(INVALID)?;
    let caption = format!(
        "{} · 绘制 {}/{} 点 · 截至记录 {}",
        title,
        marks.len(),
        points.len(),
        view["key"]["through_seq"]
    );
    doc.chapters += 1;
    doc.blocks.push(Chapter(format!("参数扫描 · {title}")));
    doc.blocks.push(Chart(Picture {
        caption,
        digest,
        encoded,
    }));
    let mut rows = Vec::new();
    let mut sources = Vec::new();
    for p in points {
        let mut cells = vec![(p["index"].as_u64().ok_or(INVALID)? + 1).to_string()];
        let s = &p["sample"];
        if p["status"] != "verified" {
            let reason = match p["reason_code"].as_str() {
                Some("missing_archive") => ARCHIVED,
                Some("awaiting_submit") => "等待提交",
                Some("awaiting_reconcile") => "待对账",
                Some("awaiting_seal") => "待封存",
                Some("job_failed") => "计算失败",
                Some("job_cancelled") => "已取消",
                Some("job_paused") => "已暂停",
                _ => "待复核",
            };
            cells.push(reason.into());
            cells.resize(8, "—".into());
        } else {
            let x = &s["x"];
            let verdict = if sweep_chart::eligible(&s["qualification"]) {
                "资格通过"
            } else {
                "仅诊断"
            };
            let source = &s["source"];
            cells.push(format!("#{} · {verdict}", s["number"]));
            cells.push(match x["key"].as_str() {
                Some(k) => k.to_owned(),
                None => format!("{} {}", x["value"], x["unit"].as_str().ok_or(INVALID)?),
            });
            for k in sweep_data::METRICS {
                let m = &s["metrics"][k];
                cells.push(match comparison::value(m) {
                    Some(v) => format!("{} {}", v, m["unit"].as_str().ok_or(INVALID)?),
                    None => "不可用".into(),
                });
            }
            let front = if plot["nondominated_indices"]
                .as_array()
                .is_some_and(|a| a.contains(&p["index"]))
            {
                " · 当前样本非支配点"
            } else {
                ""
            };
            sources.push(format!(
                "#{} · 记录 {} / 列 {} · {}{}",
                s["number"],
                source["seq"],
                source["column"],
                source["fact_set_id"].as_str().ok_or(INVALID)?,
                front
            ));
        }
        rows.push(cells);
    }
    doc.blocks.push(Table(
        vec![
            "点",
            "编号 / 状态",
            super::sweep::parameter_label(view["parameter"].as_str().ok_or(INVALID)?),
            "Q",
            "A 压降",
            "B 压降",
            "A 出口温度",
            "B 出口温度",
        ],
        rows,
    ));
    for note in plot["notes"].as_array().ok_or(INVALID)? {
        doc.blocks.push(Foot(note.as_str().ok_or(INVALID)?.into()))
    }
    doc.blocks.push(Foot(format!(
        "原件已复核 · 证据列从 0 开始\n{}",
        sources.join("\n")
    )));
    Ok(size)
}
fn compile(
    root: &Path,
    row: &Summary,
    opts: &Options,
    sets: HashMap<u64, Value>,
    status: &'static str,
    index: sweep_data::Index,
    views: HashMap<String, Value>,
    stop: PreviewStop,
) -> Reply<Output> {
    stop.check()?;
    let embed = matches!(opts.format, Format::Html) || opts.embed_png;
    let cap = opts.kind().info().2;
    let mut doc = ReportDocument {
        status,
        chapters: sets.len(),
        ..Default::default()
    };
    let mut encoded = 0usize;
    // Repeated events can name the same file. Verify each distinct image once per freeze.
    let mut files: HashMap<(String, u64, u64, u64), Option<std::sync::Arc<str>>> = HashMap::new();
    let mut images: HashMap<u64, Vec<Picture>> = HashMap::new();
    let mut appendix = vec![];
    let mut conversations = vec![];
    let mut proposals = HashMap::new();
    let mut approvals = HashMap::new();
    let mut sources = HashMap::new();
    let mut pending = HashSet::new();
    let mut proposal_seq = None;
    let finished: HashSet<_> = sets
        .values()
        .filter_map(|s| s["runs"].as_array())
        .flatten()
        .map(|r| &r["job_id"])
        .collect();
    let mut unanswered = None;
    let mut last = 0;
    for event in row.events.iter().take(opts.through_seq as usize) {
        stop.check()?;
        let seq = event.seq;
        last = event.utc_ms;
        let e = || journal::data(event);
        match event.kind {
            Kind::User | Kind::Assistant => {
                let user = event.kind == Kind::User;
                unanswered = if user { Some(seq) } else { None };
                if user && opts.include_prompts || !user && opts.include_ai_notes {
                    let msg = e()?;
                    let text = if user {
                        passage(msg["text"].as_str().ok_or(INVALID)?)
                    } else {
                        quoted(&msg, &sets, seq)?
                    };
                    doc.withheld += usize::from(text == HIDDEN);
                    let name = if user {
                        "用户提问引文"
                    } else {
                        "AI 解读（未核验）"
                    };
                    conversations.push(Heading(format!("{name} · 记录 {seq}")));
                    conversations.push(Text(text));
                }
            }
            Kind::Error | Kind::Cancelled => {
                unanswered = None;
                appendix.push((
                    seq,
                    if event.kind == Kind::Cancelled {
                        "已取消"
                    } else {
                        "未完成，发生错误"
                    },
                ));
            }
            Kind::Proposal => {
                unanswered = None;
                let card = e()?;
                if let Some(key) = card["proposal_hash"].as_str() {
                    proposal_seq = Some(seq);
                    proposals.insert(key.to_owned(), origin(&card));
                }
            }
            Kind::Sweep => {
                unanswered = None;
            }
            Kind::StudyProposal => {
                unanswered = None;
                pending.insert(seq);
            }
            Kind::StudyApproved => {
                pending.remove(&e()?["proposal_seq"].as_u64().ok_or(INVALID)?);
                pending.insert(seq);
            }
            Kind::StudyBinding => {
                pending.remove(&e()?["approval_seq"].as_u64().ok_or(INVALID)?);
            }
            Kind::Approved => {
                proposal_seq = None;
                pending.insert(seq);
                let a = e()?;
                let label = if a["automatic"] == true {
                    "自动求解"
                } else {
                    "确认后求解"
                };
                let source = index
                    .request_source(a["request_id"].as_str().ok_or(INVALID)?)
                    .or_else(|| proposals.get(a["proposal_hash"].as_str()?).cloned())
                    .unwrap_or_default();
                approvals.insert(
                    a["request_id"].as_str().ok_or(INVALID)?.to_owned(),
                    (seq, format!("{label}　{source}")),
                );
            }
            Kind::Binding => {
                let b = e()?;
                if let Some((s, src)) = approvals.remove(b["request_id"].as_str().ok_or(INVALID)?) {
                    pending.remove(&s);
                    sources.insert(b["job_id"].as_str().ok_or(INVALID)?.to_owned(), src);
                }
                if !finished.contains(&b["job_id"]) {
                    appendix.push((seq, "已提交，未封存完成结果"))
                }
            }
            Kind::Evidence | Kind::StudyEvidence | Kind::QcEvidence => unanswered = None,
            Kind::Figure => {
                let data = e()?;
                let f = assets::parse(row, &data)?;
                let set = sets.get(&f.evidence_seq).ok_or(INVALID)?;
                let mut label = caption(seq, &data["view"], &set["runs"][f.column])?;
                let digest = data["png_sha256"].as_str().ok_or(INVALID)?.to_owned();
                let bytes = data["bytes"].as_u64().ok_or(INVALID)?;
                let key = (
                    digest.clone(),
                    bytes,
                    data["width"].as_u64().ok_or(INVALID)?,
                    data["height"].as_u64().ok_or(INVALID)?,
                );
                let n = if embed {
                    (bytes as usize).div_ceil(3) * 4
                } else {
                    0
                };
                let entry = match files.entry(key) {
                    std::collections::hash_map::Entry::Occupied(entry) => entry.into_mut(),
                    std::collections::hash_map::Entry::Vacant(entry) => {
                        stop.check()?;
                        entry.insert(match assets::read(root, &row.id, &f) {
                            Ok(bytes) if n > 0 && encoded + n <= cap => {
                                stop.check()?;
                                Some(base64(&bytes)?.into())
                            }
                            Ok(_) => Some("".into()),
                            Err(_) => None,
                        })
                    }
                };
                let png = if let Some(data) = entry {
                    doc.figures += 1;
                    encoded += n;
                    if encoded > cap {
                        doc.excess += n;
                        None
                    } else if embed {
                        Some(data.clone())
                    } else {
                        None
                    }
                } else {
                    doc.missing += 1;
                    label.push_str(" · 图件缺失或损坏，未嵌入");
                    None
                };
                images.entry(f.evidence_seq).or_default().push(Picture {
                    caption: label,
                    digest,
                    encoded: png,
                });
            }
            _ => {}
        }
    }
    doc.recorded = format!("截至记录 {} · {}", opts.through_seq, date(last)?);
    if matches!(opts.format, Format::Markdown) && embed {
        doc.blocks.push(Foot(READER.into()))
    }
    for e in row
        .events
        .iter()
        .take(opts.through_seq as usize)
        .filter(|e| {
            matches!(
                e.kind,
                Kind::Evidence | Kind::StudyEvidence | Kind::QcEvidence
            )
        })
    {
        stop.check()?;
        let set = &sets[&e.seq];
        if e.kind != Kind::Evidence {
            let title = if e.kind == Kind::QcEvidence {
                "几何核查"
            } else {
                "研究候选"
            };
            doc.blocks
                .push(Chapter(format!("{title} · 记录 {}", e.seq)));
            doc.blocks.push(Foot(format!(
                "{} · 证据 SHA-256　{}",
                date(e.utc_ms)?,
                set["id"].as_str().ok_or(INVALID)?
            )));
            for line in super::ledger::study_block(set)?.lines() {
                doc.blocks.push(Text(line.to_owned()));
            }
            for i in 0..set["columns"].as_array().map_or(1, Vec::len) {
                let (col, alias) = claims::study_column(set, i).ok_or(INVALID)?;
                let src = &col["reference"];
                doc.blocks.push(Foot(format!(
                    "{alias} · 来源 SHA-256　{} · 配置 SHA-256　{}",
                    src["pick"]["key"]["ref"]["evidence_sha256"]
                        .as_str()
                        .ok_or(INVALID)?,
                    src["config_sha256"].as_str().ok_or(INVALID)?
                )));
            }
            if e.kind == Kind::QcEvidence {
                doc.blocks.push(Foot(format!(
                    "预览计划 SHA-256　{} · 几何核查 SHA-256　{}",
                    set["plan_sha256"].as_str().ok_or(INVALID)?,
                    set["qc_sha256"].as_str().ok_or(INVALID)?
                )));
            }
            continue;
        }
        doc.blocks
            .push(Chapter(format!("求解器核验事实 · 记录 {}", e.seq)));
        doc.blocks.push(Foot(format!(
            "{} · 证据 SHA-256　{}",
            date(e.utc_ms)?,
            set["id"].as_str().ok_or(INVALID)?
        )));
        for r in set["runs"].as_array().ok_or(INVALID)? {
            run_blocks(r, &mut doc.blocks)?;
            if let Some(src) = sources.get(r["job_id"].as_str().ok_or(INVALID)?) {
                doc.blocks.push(Foot(src.clone()))
            }
        }
        differences(set, &mut doc.blocks)?;
        if let Some(pics) = images.remove(&e.seq) {
            doc.blocks.push(Heading("场图与图注".into()));
            let mut iter = pics.into_iter();
            loop {
                let pair: Vec<_> = iter.by_ref().take(2).collect();
                if pair.is_empty() {
                    break;
                }
                doc.blocks.push(Pair(pair));
            }
        } else {
            doc.blocks.push(Foot("此记录未生成场图。".into()))
        }
    }
    for chart in &opts.charts {
        stop.check()?;
        let view = views.get(&chart.sweep_id).ok_or(INVALID)?;
        encoded += chart_blocks(
            view,
            &chart.choice,
            embed,
            cap.saturating_sub(encoded),
            &mut doc,
        )?;
    }
    if !conversations.is_empty() {
        doc.chapters += 1;
        doc.blocks.push(Chapter("对话摘录".into()));
        doc.blocks.extend(conversations);
    }
    if opts.include_incomplete_appendix {
        if let Some(s) = proposal_seq {
            appendix.push((s, "提案未确认"))
        }
        appendix.extend(pending.into_iter().map(|s| (s, "提案或审批未完成")));
        if let Some(s) = unanswered {
            appendix.push((s, "尚未收到回复"))
        }
        if !appendix.is_empty() {
            appendix.sort_unstable();
            doc.chapters += 1;
            doc.blocks.push(Chapter("附录 · 未完成或已取消记录".into()));
            for (seq, s) in appendix {
                doc.blocks.push(Text(format!("记录 {seq} · {s}")))
            }
        }
    }
    stop.check()?;
    let data = if doc.chapters == 0 {
        String::new()
    } else {
        match opts.format {
            Format::Html => html::render(&doc),
            Format::Markdown => markdown::render(&doc),
        }
    };
    let size = data.len() + doc.excess;
    Ok(Output {
        meta: json!({"format":"ReportDocument/v1","status":status,"chapters":doc.chapters,"figures":doc.figures,"charts":opts.charts.len(),"missing":doc.missing,"withheld":doc.withheld,"bytes":size,"limit":cap,"over_limit":size>cap}),
        bytes: if size > cap {
            vec![]
        } else {
            data.into_bytes()
        },
    })
}

pub async fn freeze(
    root: &Path,
    mut row: Summary,
    opts: Options,
    session: &Session,
    generation: u32,
    stop: PreviewStop,
) -> Reply<Output> {
    stop.check()?;
    if opts.through_seq == 0 || opts.through_seq > row.seq {
        return Err("请选择有效的记录范围".into());
    }
    row.events.truncate(opts.through_seq as usize);
    let index = sweep_data::Index::read(&row, opts.through_seq)?;
    let keys = index.keys(&row, opts.through_seq);
    let mut selections = HashSet::new();
    for c in &opts.charts {
        if !keys
            .iter()
            .any(|k| k.sweep_id == c.sweep_id && k.sweep_hash == c.sweep_hash)
            || !selections.insert((&c.sweep_id, &c.choice))
        {
            return Err("扫描图重复或超出记录范围".into());
        }
    }
    let mut views = HashMap::new();
    let mut sets = HashMap::new();
    let mut status = "没有封存结果";
    let mut checked = HashMap::new();
    for key in keys {
        stop.check()?;
        let projected = index
            .project_checked(session, generation, &key, || stop.check())
            .await?;
        for p in projected.view["points"].as_array().ok_or(INVALID)? {
            if p["status"] == "retryable" {
                return Err("原件暂时无法复核，请重试".into());
            }
        }
        for c in opts.charts.iter().filter(|c| c.sweep_id == key.sweep_id) {
            projected.fresh(&c.view_digest)?;
            sweep_chart::selected(&projected.view, &c.choice)?;
        }
        for verified in projected.verified {
            let r = &verified.set["runs"][0];
            checked.insert(r["job_id"].as_str().ok_or(INVALID)?.to_owned(), r.clone());
        }
        if opts.charts.iter().any(|c| c.sweep_id == key.sweep_id) {
            views.insert(key.sweep_id, projected.view);
        }
    }
    for e in row.events.iter().filter(|e| {
        matches!(
            e.kind,
            Kind::Evidence | Kind::StudyEvidence | Kind::QcEvidence
        )
    }) {
        stop.check()?;
        let set = journal::data(e)?;
        if sets.is_empty() {
            status = CHECKED
        }
        if e.kind != Kind::Evidence {
            if document::verify(session, generation, &set).await.is_err() {
                if !crate::study::generation_ok(session, generation) {
                    return Err(INVALID.into());
                }
                status = ARCHIVED;
            }
            sets.insert(e.seq, set);
            continue;
        }
        for r in set["runs"].as_array().ok_or(INVALID)? {
            stop.check()?;
            check_core(r)?;
            let key = r["job_id"].as_str().ok_or(INVALID)?.to_owned();
            if let Some(prev) = checked.get(&key) {
                if prev != r {
                    return Err(INVALID.into());
                }
                continue;
            }
            let mut w = session.current(generation).await?;
            stop.check()?;
            match document::reference(r)?.read(&mut w).await {
                Ok(fresh) => {
                    if document::snapshot(fresh) != *r {
                        return Err(INVALID.into());
                    }
                }
                Err(e)
                    if e.ends_with("history.missing）") || e.ends_with("history.not_found）") =>
                {
                    status = ARCHIVED;
                    continue;
                }
                _ => {
                    return Err(format!(
                        "#{} 原件身份、摘要或记录不一致，无法导出。请检查运行历史。",
                        r["number"]
                    ))
                }
            }
            checked.insert(key, r.clone());
        }
        sets.insert(e.seq, set);
    }
    stop.check()?;
    let root = root.to_owned();
    tauri::async_runtime::spawn_blocking(move || {
        compile(&root, &row, &opts, sets, status, index, views, stop)
    })
    .await
    .map_err(|_| INVALID)?
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn local_text_and_clock() {
        for s in [
            "E:\\users\\x",
            "b\u{200b}earer xyz",
            "javascript:alert(0)",
            "/tmp/a",
            "sk-\u{2066}test",
            "proxy https://example.org",
            "reasoning_content",
            "x.example.org",
            "<script>",
            "Traceback",
        ] {
            assert_eq!(passage(s), HIDDEN)
        }
        assert_eq!(passage("入口 22 m/s\n水温 27 ℃"), "入口 22 m/s 水温 27 ℃");
        assert_eq!(base64(b"1234").unwrap(), "MTIzNA==");
        assert_eq!(date(0).unwrap(), "1970-01-01 00:00 UTC");
    }
    #[test]
    fn sealed_reference_has_no_model_value() {
        let set = json!({"id":"set","runs":[{"number":4,"metrics":{
            "Q":{"value":-1.25,"unit":"W","status":"available"},
            "U":{"value":817.3,"unit":"W/(m2 K)","status":"available"},
            "UA":{"value":112.4,"unit":"W/K","status":"available"},
            "h_v_A":{"value":310085.0,"unit":"W/(m3 K)","status":"available"}
        }}]});
        let sets = HashMap::from([(3, set)]);
        let mut message = json!({"text":"999 W","segments":[{"text":"结果 "},{"reference":{"seq":3,"column":0,"metric":"Q","fact_set_id":"set"}}]});
        assert_eq!(
            quoted(&message, &sets, 4).unwrap(),
            "结果 〔#4 · Q -1.25 W〕"
        );
        // P2-E01: H30 units containing '/' (W/(m2 K), W/K, W/(m3 K)) pass cleanly while raw paths stay hidden.
        let h30_msg = json!({"text":"","segments":[
            {"text":"传热系数 "},{"reference":{"seq":3,"column":0,"metric":"U","fact_set_id":"set"}},
            {"text":"，热导 "},{"reference":{"seq":3,"column":0,"metric":"UA","fact_set_id":"set"}},
            {"text":"，体积换热 "},{"reference":{"seq":3,"column":0,"metric":"h_v_A","fact_set_id":"set"}}
        ]});
        let rendered = quoted(&h30_msg, &sets, 4).unwrap();
        assert!(rendered.contains("〔#4 · U 817.3 W/(m2 K)〕"));
        assert!(rendered.contains("〔#4 · UA 112.4 W/K〕"));
        assert!(rendered.contains("〔#4 · h_v_A 310085.0 W/(m3 K)〕"));
        let bad_raw = json!({"text":"","segments":[
            {"text":"路径 /tmp/secret "},{"reference":{"seq":3,"column":0,"metric":"U","fact_set_id":"set"}}
        ]});
        assert_eq!(quoted(&bad_raw, &sets, 4).unwrap(), HIDDEN);
        // P1-E02: verified numbers near/past 1200 chars must never be truncated mid-number.
        let set_long = json!({"id":"set","runs":[{"number":1,"metrics":{
            "Q":{"value":2801.7457671470206_f64,"unit":"W","status":"available"},
            "U":{"value":817.329803_f64,"unit":"W/(m2 K)","status":"available"}
        }}]});
        let sets_long = HashMap::from([(2, set_long)]);
        let long_msg = json!({"text":"","segments":[
            {"reference":{"seq":2,"column":0,"metric":"Q","fact_set_id":"set"}},
            {"text":format!("{}回值", "计算记录。".repeat(232))},
            {"reference":{"seq":2,"column":0,"metric":"Q","fact_set_id":"set"}},
            {"text":"，传热系数"},
            {"reference":{"seq":2,"column":0,"metric":"U","fact_set_id":"set"}},
            {"text":"。"}
        ]});
        let long_rendered = quoted(&long_msg, &sets_long, 3).unwrap();
        assert_eq!(
            long_rendered
                .matches("〔#1 · Q 2801.7457671470206 W〕")
                .count(),
            2
        );
        assert!(long_rendered.contains("〔#1 · U 817.329803 W/(m2 K)〕"));
        assert!(quoted(&message, &sets, 3).is_err());
        message["segments"][1]["reference"]["fact_set_id"] = json!("other");
        assert!(quoted(&message, &sets, 4).is_err());
    }
    #[test]
    fn fixed_budgets() {
        for (k, n) in [
            (SaveKind::ReportHtml, 32),
            (SaveKind::ReportMarkdown { embed_png: false }, 4),
            (SaveKind::ReportMarkdown { embed_png: true }, 32),
        ] {
            assert_eq!(k.info().2, n << 20);
        }
        assert!(serde_json::from_value::<Options>(json!({"id":"x","hash":"y","through_seq":2,"format":"html","embed_png":false,"include_prompts":false,"include_ai_notes":false,"include_incomplete_appendix":false,"path":"x"})).is_err());
    }
}
