//! Match only complete tokens. All offsets refer to the original UTF-8 message.
use super::{proposal::Change, sweep};
use crate::engine::Reply;
use serde_json::Value;
use std::ops::Range;

const BAD: &str = "参数、侧别或单位与原话不符，请明确 A/B 侧及各项取值";
const OTHER: &str = "当前工具不支持该工况、单位或网格，请到工作台核对并设置";
const MULTI: &str =
    "检测到多个候选数值或扫描区间，请改用参数扫描工具 propose_sweep 或明确指定单一数值";
const FLUIDS: &[(&str, &str)] = &[
    ("超临界二氧化碳", "sco2"),
    ("超临界co2", "sco2"),
    ("sco2", "sco2"),
    ("二氧化碳", "co2"),
    ("co2", "co2"),
    ("空气", "air"),
    ("air", "air"),
    ("water", "water"),
    ("水", "water"),
];
fn word(c: char) -> bool {
    c.is_ascii_alphanumeric() || c == '_' || c == '₂'
}

// Match the optional space after 超临界 and between a preset name and its dimension.
fn token(s: &str, at: usize, pattern: &str) -> Option<usize> {
    if pattern.starts_with(|c: char| c.is_ascii_alphanumeric()) && s[..at].ends_with(word) {
        return None;
    }
    let mut rest = &s[at..];
    for c in pattern.chars() {
        if c == ' ' {
            rest = rest.trim_start();
            continue;
        }
        let raw = rest.chars().next()?;
        if raw.to_ascii_lowercase() != c && !(raw == '₂' && c == '2') {
            return None;
        }
        rest = &rest[raw.len_utf8()..];
    }
    if pattern.ends_with(word) && rest.starts_with(word) {
        return None;
    }
    Some(s.len() - rest.len())
}

fn fluid_at(s: &str, i: usize) -> Option<(usize, &'static str)> {
    FLUIDS.iter().find_map(|&(p, id)| {
        let pattern = match p {
            "超临界co2" => "超临界 co2",
            "超临界二氧化碳" => "超临界 二氧化碳",
            _ => p,
        };
        token(s, i, pattern).map(|end| (end, id))
    })
}
pub fn fluid(s: &str) -> Option<&'static str> {
    fluid_at(s, 0)
        .filter(|(end, _)| *end == s.len())
        .map(|(_, v)| v)
}
pub fn topology(s: &str) -> Option<&'static str> {
    ["Gyroid", "Diamond"]
        .into_iter()
        .find(|t| s.eq_ignore_ascii_case(t))
}
fn group(f: &str) -> &'static str {
    if f.starts_with("a_") {
        "fluid_A"
    } else if f.starts_with("b_") {
        "fluid_B"
    } else {
        "geometry"
    }
}

#[derive(Clone, Copy, PartialEq, Debug)]
enum Side {
    Exact(&'static str),
    Named(&'static str),
    Hot(bool),
}
impl Side {
    fn resolve(self, config: &Value) -> Reply<&'static str> {
        let first = match self {
            Self::Exact(g) => return Ok(g),
            Self::Named(f) => match (
                config["fluid_A"]["type"] == f,
                config["fluid_B"]["type"] == f,
            ) {
                (true, false) => true,
                (false, true) => false,
                _ => return Err(BAD.into()),
            },
            Self::Hot(hot) => {
                let a = config["fluid_A"]["T_in_K"].as_f64().ok_or(BAD)?;
                let b = config["fluid_B"]["T_in_K"].as_f64().ok_or(BAD)?;
                if a == b {
                    return Err(BAD.into());
                }
                (a > b) == hot
            }
        };
        Ok(if first { "fluid_A" } else { "fluid_B" })
    }
}
#[derive(Debug)]
struct Span<'a> {
    bytes: Range<usize>,
    raw: &'a str,
    kind: &'static str,
    side: Option<Side>,
    unit: &'a str,
    num: &'a str,
    step: bool,
    shared: bool,
    fixed: bool,
    explicit_change: bool,
}
impl Span<'_> {
    fn matches(&self, field: &str, q: &str, base: &Value, config: &Value, step: bool) -> bool {
        if self.step != step || field.rsplit('_').next() != Some(self.kind) {
            return false;
        }
        if group(field) != "geometry" {
            let side_cfg = if self.kind == "fluid"
                && self.explicit_change
                && matches!(self.side, Some(Side::Named(_)))
            {
                base
            } else {
                config
            };
            if self.side.and_then(|s| s.resolve(side_cfg).ok()) != Some(group(field)) {
                return false;
            }
            if matches!(self.side, Some(Side::Hot(_))) && self.kind == "temperature" {
                return false;
            }
        }
        if self.num.is_empty() {
            return self.raw == q;
        }
        let Some(u) = q.strip_prefix(self.num) else {
            return false;
        };
        let canon = |s: &str| matches!(s, "°C" | "℃");
        self.unit == u.trim_start() || canon(self.unit) && canon(u.trim_start())
    }
}

pub struct Instruction<'a> {
    text: &'a str,
    preset: Option<&'static str>,
    family: Option<&'static str>,
    dim: Option<u8>,
    history: Option<u64>,
    pub sweep: bool,
    run: bool,
    uncertain: bool,
    spans: Vec<Span<'a>>,
}

fn list_sep(s: &str) -> bool {
    matches!(
        s.trim().to_ascii_lowercase().as_str(),
        "" | "、"
            | ","
            | "，"
            | "/"
            | "和"
            | "与"
            | "及"
            | "或"
            | "或取"
            | "或选"
            | "或用"
            | "或者取"
            | "或者选"
            | "或者用"
            | "或者"
            | "还是"
            | "以及"
            | "到"
            | "至"
            | "~"
            | "～"
            | "-"
            | "—"
            | "–"
            | "and"
            | "or"
            | "to"
    )
}
fn quantity(u: &str) -> Option<&'static str> {
    Some(match u {
        "m/s" => "velocity",
        "kg/s" => "mass",
        "MPa" | "kPa" | "Pa" => "pressure",
        "K" | "℃" | "°C" => "temperature",
        "mm" => "mm",
        _ => return None,
    })
}
fn number_end(s: &str) -> usize {
    let s1 = s.strip_prefix(['+', '-']).unwrap_or(s);
    let end = s1.trim_start_matches(|c: char| c.is_ascii_digit() || c == '.');
    s.len() - end.len()
}

impl<'a> Instruction<'a> {
    pub fn parse(text: &'a str) -> Reply<Self> {
        if text.len() > 8192 || !super::context::safe(text) {
            return Err(BAD.into());
        }
        let lower = text.to_ascii_lowercase();
        if [
            "不要",
            "不用",
            "别用",
            "勿用",
            "别换",
            "别改",
            "不改",
            "不使用",
            "而非",
            "不是",
            "不选",
            "不算",
            "无需",
            "不需要",
            "排除",
            "否定",
            "不运行",
            "禁止",
            "取消",
            "don't",
            "do not",
            "not ",
        ]
        .iter()
        .any(|s| lower.contains(s))
        {
            return Err("存在否定条件，请只列出需要计算的正向工况".into());
        }
        if text.contains("外域")
            || text.contains('×')
            || text.contains('*')
            || text
                .as_bytes()
                .windows(2)
                .any(|p| p[0].is_ascii_digit() && matches!(p[1], b'x' | b'X'))
        {
            return Err("外域尺寸或网格请在工作台中核对并设置".into());
        }
        if [
            "网格",
            "万格",
            "万单元",
            "外推",
            "外形",
            "外部尺寸",
            "出口",
            "掺混",
            "混合",
            "氩气",
            "甲烷",
            "氨气",
            "纯氧",
            "液氮",
            "氟利昂",
            "空气压缩机",
            "海水",
            "盐水",
            "废水",
            "冷却液",
            "乙二醇",
            "氮气",
            "氢气",
            "蒸汽",
            "水蒸气",
            "氧气",
            "氦气",
            "传热系数",
            "导热",
            "公差",
            "收敛容差",
            "迭代",
            "端口",
            "流向",
            "相对压力",
            "表压",
        ]
        .iter()
        .any(|s| text.contains(s))
        {
            return Err(OTHER.into());
        }
        let mut out = Self {
            text,
            preset: None,
            family: None,
            dim: None,
            history: None,
            spans: vec![],
            sweep: false,
            run: false,
            uncertain: false,
        };
        let mut side = None;
        let mut hint = None;
        let mut wait_side = false;
        let mut change_fluid = false;
        let mut step = false;
        let mut fixed = false;
        let mut sweep_start = None;
        let mut i = 0;
        while i < text.len() {
            let tail = &text[i..];
            let c = tail.chars().next().unwrap();
            let here = |s: &str| token(text, i, s);
            if c.is_whitespace() && c != '\n' {
                i += c.len_utf8();
                continue;
            }
            if matches!(c, '。' | '！' | '？' | ';' | '；' | '\n' | '!' | '?') {
                if hint.is_some() || wait_side || step {
                    return Err(BAD.into());
                }
                side = None;
                change_fluid = false;
                fixed = false;
                i += c.len_utf8();
                continue;
            }
            if let Some((end, id)) = [
                ("shanghai-2d", "shanghai-2d"),
                ("shanghai-3d", "shanghai-3d"),
                ("air-2d", "air-2d"),
                ("air-3d", "air-3d"),
                ("上海 2d", "shanghai-2d"),
                ("上海 3d", "shanghai-3d"),
                ("上海 二维", "shanghai-2d"),
                ("上海 三维", "shanghai-3d"),
                ("空气 2d", "air-2d"),
                ("空气 3d", "air-3d"),
                ("空气 二维", "air-2d"),
                ("空气 三维", "air-3d"),
                ("air 2d", "air-2d"),
                ("air 3d", "air-3d"),
                ("shanghai 2d", "shanghai-2d"),
                ("shanghai 3d", "shanghai-3d"),
            ]
            .into_iter()
            .find_map(|(p, id)| here(p).map(|e| (e, id)))
            {
                if out.preset.replace(id).is_some()
                    || out.history.is_some()
                    || wait_side
                    || hint.is_some()
                {
                    return Err(BAD.into());
                }
                i = end;
                continue;
            }
            if let Some((end, d)) = [("2d", 2), ("二维", 2), ("3d", 3), ("三维", 3)]
                .into_iter()
                .find_map(|(p, d)| here(p).map(|e| (e, d)))
            {
                if out.dim.replace(d).is_some_and(|old| old != d) {
                    return Err(BAD.into());
                }
                i = end;
                continue;
            }
            if tail.starts_with("上海") {
                if out.family.replace("shanghai").is_some() {
                    return Err(BAD.into());
                }
                i += "上海".len();
                continue;
            }
            if tail.starts_with(['#', '＃']) || tail.starts_with("编号") {
                let digits = tail
                    .trim_start_matches(['#', '＃'])
                    .trim_start_matches("编号")
                    .trim_start();
                let n = digits.len()
                    - digits
                        .trim_start_matches(|c: char| c.is_ascii_digit())
                        .len();
                let number = digits[..n].parse::<u64>().map_err(|_| BAD)?;
                if number == 0 || out.history.replace(number).is_some() || out.preset.is_some() {
                    return Err(BAD.into());
                }
                i = text.len() - digits.len() + n;
                continue;
            }
            if let Some((end, s)) = [
                ("流体 a", Side::Exact("fluid_A")),
                ("流体 b", Side::Exact("fluid_B")),
                ("a", Side::Exact("fluid_A")),
                ("b", Side::Exact("fluid_B")),
                ("热侧", Side::Hot(true)),
                ("冷侧", Side::Hot(false)),
            ]
            .into_iter()
            .find_map(|(p, s)| here(p).map(|e| (e, s)))
            {
                if wait_side || hint.is_some() {
                    return Err(BAD.into());
                }
                side = Some(s);
                wait_side = true;
                change_fluid = false;
                i = end;
                continue;
            }
            if let Some((f_end, fid)) = fluid_at(text, i) {
                let after = text[f_end..].trim_start_matches([' ', '\t']);
                if let Some(marker) = ["侧", "通道"].into_iter().find(|m| after.starts_with(m)) {
                    if wait_side || hint.is_some() {
                        return Err(BAD.into());
                    }
                    side = Some(Side::Named(fid));
                    wait_side = true;
                    change_fluid = false;
                    i = text.len() - after.len() + marker.len();
                    continue;
                }
            }
            if let Some((end, k)) = [
                ("质量流量", "mass"),
                ("总质量", "mass"),
                ("流速", "velocity"),
                ("速度", "velocity"),
                ("温度", "temperature"),
                ("压力", "pressure"),
                ("绝压", "pressure"),
                ("定速", "velocity"),
                ("定质量流量", "mass"),
                ("胞元", "cell"),
                ("单元尺寸", "cell"),
                ("壁厚", "wall"),
                ("拓扑", "topology"),
                ("工质", "fluid"),
                ("mass flow", "mass"),
                ("velocity", "velocity"),
                ("pressure", "pressure"),
                ("temperature", "temperature"),
            ]
            .into_iter()
            .find_map(|(p, k)| here(p).map(|e| (e, k)))
            {
                if hint.replace(k).is_some_and(|old| old != k) {
                    return Err(BAD.into());
                }
                i = end;
                continue;
            }
            if tail.starts_with("步长") || tail.starts_with("间隔") || here("step").is_some() {
                if step {
                    return Err(BAD.into());
                }
                out.sweep = true;
                step = true;
                i += if c.is_ascii() { 4 } else { 6 };
                continue;
            }
            if let Some(p) = [
                "扫描", "扫", "分别", "依次", "逐个", "批量", "linspace", "sweep",
            ]
            .into_iter()
            .find(|s| here(s).is_some())
            {
                if sweep_start.is_some_and(|n| n < out.spans.len()) {
                    return Err("仅支持单变量扫描，其他工况请在工作台中设置".into());
                }
                sweep_start = Some(out.spans.len());
                out.sweep = true;
                fixed = false;
                i += p.len();
                continue;
            }
            if tail.starts_with("固定") {
                fixed = true;
                i += 6;
                continue;
            }
            let mut num = "";
            let mut unit = "";
            let (end, mut kind) = if let Some((end, _)) = fluid_at(text, i) {
                (end, "fluid")
            } else if let Some(end) = here("gyroid").or_else(|| here("diamond")) {
                (end, "topology")
            } else if c.is_ascii_digit()
                || matches!(c, '.' | '+' | '-')
                    && tail.as_bytes().get(1).is_some_and(u8::is_ascii_digit)
            {
                if c == '-' && text[..i].ends_with(|x: char| x.is_ascii_digit()) {
                    i += 1;
                    continue;
                }
                let len = number_end(tail);
                num = &tail[..len];
                num.parse::<f64>().map_err(|_| BAD)?;
                let rest = tail[len..].trim_start();
                let prefix = text[..i].trim_end();
                if [
                    "个点",
                    "点",
                    "组",
                    "档",
                    "步",
                    "个工况",
                    "个算例",
                    "points",
                    "point",
                ]
                .iter()
                .any(|s| rest.starts_with(s))
                    || prefix.ends_with('共')
                        && !rest.starts_with(|c: char| c.is_ascii_alphabetic())
                {
                    if !prefix.ends_with('第') {
                        out.sweep = true
                    }
                    if num.parse::<usize>().is_err() {
                        return Err(BAD.into());
                    }
                    i += len;
                    continue;
                }
                unit = ["kg/s", "m/s", "MPa", "kPa", "Pa", "mm", "°C", "℃", "K"]
                    .into_iter()
                    .find(|u| {
                        rest.strip_prefix(u).is_some_and(|after| {
                            !after.starts_with(word) && !after.starts_with('/')
                        })
                    })
                    .unwrap_or("");
                if unit.is_empty() {
                    (i + len, "")
                } else {
                    (
                        text.len() - rest.len() + unit.len(),
                        quantity(unit).unwrap(),
                    )
                }
            } else {
                if tail.starts_with("算例") {
                    i += "算例".len();
                    continue;
                }
                if let Some(word) = [
                    "直接计算",
                    "计算",
                    "运行",
                    "求解",
                    "算一下",
                    "开算",
                    "算",
                    "跑",
                    "run",
                    "solve",
                ]
                .into_iter()
                .find(|p| here(p).is_some())
                {
                    out.run = true;
                    i += word.len();
                    continue;
                }
                if let Some(p) = [
                    "使用",
                    "预设",
                    "基准",
                    "几何",
                    "模板",
                    "原样",
                    "默认",
                    "入口",
                    "通道",
                    "换成",
                    "改成",
                    "换为",
                    "改用",
                    "修改",
                    "调整",
                    "改为",
                    "设置为",
                    "设置",
                    "条件",
                    "设为",
                    "变为",
                    "尺寸",
                    "保持",
                    "流体",
                    "工况",
                    "直接",
                    "帮我",
                    "请",
                    "用",
                    "按",
                    "从",
                    "为",
                    "的",
                    "以",
                    "把",
                    "将",
                    "给",
                    "设",
                    "改",
                    "换",
                    "和",
                    "及",
                    "与",
                    "对",
                    "侧",
                    "做",
                    "到",
                    "是",
                    "了",
                    "一下",
                ]
                .iter()
                .find(|p| tail.starts_with(**p))
                {
                    if side.is_some()
                        && (matches!(
                            *p,
                            "换成"
                                | "改成"
                                | "改为"
                                | "换为"
                                | "改用"
                                | "设为"
                                | "设置为"
                                | "变为"
                                | "改"
                                | "换"
                                | "设"
                        ) || (wait_side && matches!(*p, "用" | "使用" | "为" | "是")))
                    {
                        change_fluid = true;
                    }
                    i += p.len();
                    continue;
                }
                if c.is_ascii_alphabetic() {
                    if let Some(p) = ["to", "or", "and", "points", "point"]
                        .iter()
                        .find(|p| here(p).is_some())
                    {
                        i += p.len();
                        continue;
                    }
                    return Err(OTHER.into());
                }
                if matches!(c, ',' | '，') {
                    change_fluid = false;
                } else if wait_side && matches!(c, ':' | '：' | '=') {
                    change_fluid = true;
                }
                if !matches!(
                    c,
                    ',' | '，'
                        | '、'
                        | '：'
                        | ':'
                        | '='
                        | '（'
                        | '）'
                        | '('
                        | ')'
                        | '～'
                        | '~'
                        | '—'
                        | '–'
                        | '/'
                        | '-'
                        | '「'
                        | '」'
                ) {
                    out.uncertain = true
                }
                i += c.len_utf8();
                continue;
            };
            let raw = &text[i..end];
            let mut bound = side;
            let hint_was_fluid = hint == Some("fluid");
            if let Some(h) = hint.take() {
                if kind.is_empty() || kind == "mm" && matches!(h, "cell" | "wall") {
                    kind = h
                }
                if h != kind {
                    return Err(BAD.into());
                }
            }
            let mut is_explicit_change = false;
            if kind == "fluid" {
                let fluid_list = out.spans.last().is_some_and(|p| {
                    p.kind == "fluid" && p.side.is_some() && list_sep(&text[p.bytes.end..i])
                });
                let explicit_change = hint_was_fluid || change_fluid || fluid_list;
                if explicit_change && side.is_some() {
                    is_explicit_change = true;
                } else {
                    if matches!(side, Some(Side::Exact(_) | Side::Hot(_))) && wait_side {
                        return Err(BAD.into());
                    }
                    bound = None;
                    side = Some(Side::Named(fluid(raw).ok_or(BAD)?));
                }
            }
            if kind == "fluid" {
                if let Some(prev) = out.spans.last_mut() {
                    if !prev.num.is_empty() && text[prev.bytes.end..i].trim() == "的" {
                        if matches!(prev.side, None | Some(Side::Named(_))) {
                            prev.side = Some(Side::Named(fluid(raw).ok_or(BAD)?))
                        }
                    }
                }
            }
            if matches!(kind, "cell" | "wall" | "topology" | "mm") {
                bound = None
            }
            if raw.len() > 64 || out.spans.len() >= 64 {
                return Err(BAD.into());
            }
            out.spans.push(Span {
                bytes: i..end,
                raw,
                kind,
                side: bound,
                unit,
                num,
                step,
                shared: false,
                fixed,
                explicit_change: is_explicit_change,
            });
            wait_side = false;
            change_fluid = false;
            step = false;
            i = end;
        }
        if wait_side || hint.is_some() || step {
            return Err(BAD.into());
        }
        if !sweep::extract_explicit_counts(text).is_empty() {
            out.sweep = true
        }
        for i in (0..out.spans.len()).rev() {
            let (left, right) = out.spans.split_at_mut(i + 1);
            let t = &mut left[i];
            if t.num.is_empty() || !t.unit.is_empty() {
                continue;
            }
            let next = right.first().ok_or(OTHER)?;
            let sep = &text[t.bytes.end..next.bytes.start];
            if next.unit.is_empty() || !list_sep(sep) || t.side != next.side || next.step {
                return Err(OTHER.into());
            }
            t.unit = next.unit;
            t.shared = true;
            if t.kind.is_empty() {
                t.kind = next.kind
            }
            out.sweep = true;
        }
        for i in 0..out.spans.len() {
            let (before, after) = out.spans.split_at_mut(i);
            let span = &mut after[0];
            if span.unit == "mm" && span.kind == "mm" {
                if let Some(prev) = before.last().filter(|p| {
                    matches!(p.kind, "cell" | "wall")
                        && list_sep(&text[p.bytes.end..span.bytes.start])
                }) {
                    span.kind = prev.kind;
                } else {
                    return Err("请明确胞元尺寸或壁厚，外域请在工作台中修改".into());
                }
            }
            if !span.num.is_empty()
                && quantity(span.unit) != Some(span.kind)
                && !(span.unit == "mm" && matches!(span.kind, "wall" | "cell"))
            {
                return Err(BAD.into());
            }
        }
        if let Some(id) = out.preset {
            out.base(Some(id), None)?;
        }
        Ok(out)
    }
    pub fn base(&self, preset: Option<&str>, run: Option<u64>) -> Reply<bool> {
        if let Some(id) = preset {
            if self.history.is_some()
                || run.is_some()
                || self.preset.is_some_and(|p| p != id)
                || self.family.is_some_and(|f| !id.starts_with(f))
                || self.dim.is_some_and(|d| !id.ends_with(&format!("{d}d")))
            {
                return Err(BAD.into());
            }
            return Ok(self.preset == Some(id));
        }
        if run.is_none() || self.history != run || self.preset.is_some() || self.family.is_some() {
            return Err(BAD.into());
        }
        Ok(true)
    }

    pub fn auto(&self, preset: &str, has_change: bool) -> bool {
        !self.sweep
            && !self.uncertain
            && (has_change || self.run)
            && self.base(Some(preset), None) == Ok(true)
    }

    // Allocate after applying fixed changes, so fluid names use the final inlet assignment
    // while explicit fluid changes on a named subject resolve against the original base config.
    pub fn cover(
        &self,
        config: &Value,
        changes: &[Change],
        scan: Option<(&str, &[&str], bool)>,
    ) -> Reply<Vec<(Range<usize>, &'a str)>> {
        self.cover_with_base(config, config, changes, scan)
    }

    pub fn cover_with_base(
        &self,
        base: &Value,
        config: &Value,
        changes: &[Change],
        scan: Option<(&str, &[&str], bool)>,
    ) -> Reply<Vec<(Range<usize>, &'a str)>> {
        if scan.is_none() && self.sweep {
            return Err(MULTI.into());
        }
        let mut used = vec![false; self.spans.len()];
        let mut evidence = Vec::new();
        let mut assign = |f: &str, q: &str, point: bool, step: bool| -> Reply<usize> {
            let q = q.trim();
            if q.is_empty() || q.len() > 64 || !super::context::safe(q) {
                return Err(BAD.into());
            }
            let mut found = self.spans.iter().enumerate().filter(|(i, t)| {
                !used[*i]
                    && !(point && t.fixed)
                    && (!t.shared || point)
                    && t.matches(f, q, base, config, step)
            });
            let (idx, t) = found.next().ok_or(BAD)?;
            if found.next().is_some() {
                return Err(BAD.into());
            }
            used[idx] = true;
            evidence.push((t.bytes.clone(), t.raw));
            Ok(idx)
        };
        for c in changes {
            assign(&c.field, &c.quote, false, false)?;
        }
        if let Some((field, quotes, has_step)) = scan {
            let mut prev = None;
            for (j, q) in quotes.iter().enumerate() {
                let idx = assign(field, q, true, has_step && j + 1 == quotes.len())?;
                if prev.is_some_and(|p| p >= idx) {
                    return Err(BAD.into());
                }
                prev = Some(idx);
            }
        }
        for (i, span) in self.spans.iter().enumerate() {
            if used[i] {
                continue;
            }
            if let Some((field, _, _)) = scan {
                if field == "topology" && span.kind == "topology"
                    || field.ends_with("_fluid")
                        && span.kind == "fluid"
                        && span
                            .side
                            .is_none_or(|side| side.resolve(config).ok() == Some(group(field)))
                {
                    return Err(BAD.into());
                }
            }
            match span.kind {
                "fluid" => {
                    if span.explicit_change {
                        return Err(BAD.into());
                    }
                    let wanted = fluid(span.raw).ok_or(BAD)?;
                    let prefix = self.text[..span.bytes.start].trim_end();
                    if [
                        "换成",
                        "改成",
                        "改为",
                        "换为",
                        "改用",
                        "设置为",
                        "设为",
                        "变为",
                        "改",
                        "换",
                    ]
                    .iter()
                    .any(|s| prefix.ends_with(s))
                    {
                        return Err(BAD.into());
                    }
                    if let Some(s) = span.side {
                        if config[s.resolve(config)?]["type"] != wanted {
                            return Err(BAD.into());
                        }
                    } else if ["fluid_A", "fluid_B"]
                        .iter()
                        .filter(|&&g| config[g]["type"] == wanted)
                        .count()
                        != 1
                    {
                        return Err(BAD.into());
                    }
                }
                "topology" if config["geometry"]["tpms"].as_str() == topology(span.raw) => {}
                _ => return Err(BAD.into()),
            }
        }
        Ok(evidence)
    }

    pub fn check_final(&self, base: &Value, point: &Value) -> Reply<()> {
        if self
            .dim
            .is_some_and(|d| (d == 2) != (point["solver"]["Nz"].as_u64() == Some(1)))
        {
            return Err(BAD.into());
        }
        for t in &self.spans {
            let Some(s) = t.side else {
                continue;
            };
            if t.kind == "fluid" && t.explicit_change && matches!(s, Side::Named(_)) {
                s.resolve(base)?;
                continue;
            }
            if s.resolve(base)? != s.resolve(point)? {
                return Err(BAD.into());
            }
        }
        Ok(())
    }
}

pub const STUDY_FIELDS: &[&str] = &[
    "fine_grid",
    "counts",
    "min_wall_mm",
    "n_init",
    "n_iter",
    "q_batch",
    "seed",
    "method",
    "topology",
    "temperature",
    "pressure",
    "mass_flow",
    "pressure_limit",
    "Q_W",
];

/// Parse complete field assignments. A repeated number alone does not identify a side or condition.
impl Instruction<'_> {
    pub fn study(
        text: &str,
        label: &str,
        alias: &str,
        changes: &Value,
        task: &mut Value,
    ) -> Reply<Value> {
        use serde_json::json;
        let changes = changes.as_array().filter(|a| a.len() <= 12).ok_or(BAD)?;
        let mut spans = Vec::new();
        let mut covered = text.to_owned();
        let mut seen = std::collections::HashSet::new();
        for c in changes {
            let obj = c.as_object().ok_or(BAD)?;
            if obj
                .keys()
                .any(|k| !matches!(k.as_str(), "field" | "quote" | "condition" | "side"))
            {
                return Err(BAD.into());
            }
            let field = c["field"]
                .as_str()
                .filter(|k| STUDY_FIELDS.contains(k))
                .ok_or(BAD)?;
            let quote = c["quote"]
                .as_str()
                .filter(|s| !s.is_empty() && s.len() <= 96 && s.trim() == *s)
                .ok_or(BAD)?;
            if text.matches(quote).count() != 1 {
                return Err(BAD.into());
            }
            let start = text.find(quote).ok_or(BAD)?;
            let end = start + quote.len();
            let (name, raw) = quote.split_once(['=', '＝']).ok_or(BAD)?;
            let raw = raw.trim();
            let side = c["side"].as_str();
            let condition = c["condition"].as_str();
            let side_field = matches!(
                field,
                "temperature" | "pressure" | "mass_flow" | "pressure_limit"
            );
            let per = side_field || field == "Q_W";
            if (!c["side"].is_null() && side.is_none())
                || (!c["condition"].is_null() && condition.is_none())
                || side_field != side.is_some()
                || side.is_some_and(|s| !matches!(s, "A" | "B"))
                || per != condition.is_some()
                || !seen.insert((field, condition, side))
            {
                return Err(BAD.into());
            }
            let mut prefix = condition.map(|s| format!("工况{s} ")).unwrap_or_default();
            if let Some(s) = side {
                prefix.push_str(&format!("{s}侧"));
            }
            let title = match field {
                "fine_grid" => "精网格",
                "counts" => "采样",
                "min_wall_mm" => "最小壁厚",
                "n_init" => "初始点",
                "n_iter" => "迭代次数",
                "q_batch" => "批量",
                "seed" => "种子",
                "method" => "方法",
                "topology" => "拓扑",
                "temperature" => "入口温度",
                "pressure" => "入口压力",
                "mass_flow" => "质量流量",
                "pressure_limit" => "压降上限",
                "Q_W" => "换热量",
                _ => return Err(BAD.into()),
            };
            if name.trim() != format!("{prefix}{title}")
                && name.trim() != format!("{prefix}{field}")
            {
                return Err(BAD.into());
            }
            let (value, unit) = match field {
                "fine_grid" | "counts" => {
                    let grid = raw
                        .split(['x', '×', 'X'])
                        .map(|n| n.trim().parse::<u32>().map_err(|_| BAD))
                        .collect::<Result<Vec<_>, _>>()?;
                    if grid.len() != 3 || grid.contains(&0) {
                        return Err(BAD.into());
                    }
                    (json!(grid), "cells")
                }
                "method" if matches!(raw, "sobol" | "qlognei" | "qlognehvi") => (json!(raw), "1"),
                "topology" if matches!(raw, "Diamond" | "Gyroid") => (json!(raw), "1"),
                "n_init" | "n_iter" | "q_batch" | "seed" => {
                    (json!(raw.parse::<u32>().map_err(|_| BAD)?), "1")
                }
                _ => {
                    let (n, u) = super::proposal::units(raw)?;
                    let (n, u) = match (field, u) {
                        ("min_wall_mm", "mm") => (n, "mm"),
                        ("temperature", "K") => (n, "K"),
                        ("temperature", "℃" | "°C") => (n + 273.15, "K"),
                        ("pressure", "Pa") => (n, "Pa"),
                        ("pressure", "kPa") => (n * 1e3, "Pa"),
                        ("pressure", "MPa") => (n * 1e6, "Pa"),
                        ("mass_flow", "kg/s") => (n, "kg/s"),
                        ("Q_W", "W") => (n, "W"),
                        ("pressure_limit", "%") => (n / 100.0, "1"),
                        _ => return Err(BAD.into()),
                    };
                    if !n.is_finite() || n <= 0. {
                        return Err(BAD.into());
                    }
                    (json!(n), u)
                }
            };
            let kind = task["kind"].as_str().ok_or(BAD)?.to_string();
            match (kind.as_str(), field) {
                ("fine" | "quick_verify", "fine_grid") => task[field] = value.clone(),
                ("preview", "counts" | "min_wall_mm") => task["sample"][field] = value.clone(),
                (
                    "parametric" | "continuous",
                    "n_init" | "n_iter" | "q_batch" | "seed" | "method",
                ) => task["search"][field] = value.clone(),
                ("parametric" | "continuous", "topology") => task[field] = value.clone(),
                ("quick", _) if per => {
                    let row = task["cases"]
                        .as_array_mut()
                        .ok_or(BAD)?
                        .iter_mut()
                        .find(|r| r["case"].to_string() == condition.unwrap())
                        .ok_or(BAD)?;
                    let s = if side == Some("A") { "hot" } else { "cold" };
                    let k = match field {
                        "Q_W" if row["dT_hot_K"].is_null() => "Q_W".into(),
                        "pressure_limit" => format!("dP_{s}_limit_frac"),
                        "mass_flow" => format!("mdot_{s}_kg_s"),
                        "temperature" => format!("T_in_{s}_K"),
                        "pressure" => format!("P_in_{s}_Pa"),
                        _ => return Err(BAD.into()),
                    };
                    row[k] = value.clone();
                }
                ("parametric" | "continuous", _) if side_field => {
                    let row = task["conditions"]
                        .as_array_mut()
                        .ok_or(BAD)?
                        .iter_mut()
                        .find(|r| r["condition_id"] == condition.unwrap())
                        .ok_or(BAD)?;
                    let s = side.unwrap();
                    let k = match field {
                        "mass_flow" => format!("mass_flow_{s}_kg_s"),
                        "temperature" => format!("T_in_{s}_K"),
                        "pressure" => format!("P_in_{s}_Pa"),
                        _ => return Err(BAD.into()),
                    };
                    row[k] = value.clone();
                }
                _ => return Err(BAD.into()),
            }
            covered = covered.replacen(quote, "", 1);
            spans.push(
                json!({"field":field,"quote":quote,"condition":condition,"side":side,
                "start":start,"end":end,"value":value,"unit":unit}),
            );
        }
        // Reject unstated changes, ambiguous free text and negated commands.
        let clean = covered
            .trim()
            .trim_start_matches("请")
            .trim()
            .trim_start_matches("提议")
            .trim();
        let rest = clean.strip_prefix(label).ok_or(BAD)?.trim();
        let rest = rest.strip_prefix(alias).ok_or(BAD)?;
        if !rest
            .chars()
            .all(|c| c.is_whitespace() || "，,；;。:：".contains(c))
        {
            return Err(BAD.into());
        }
        Ok(json!(spans))
    }
}
