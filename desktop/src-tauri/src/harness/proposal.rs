use super::{events::sha256, facts::Reference};
use crate::engine::{Reply, Worker};
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use std::collections::BTreeMap;
const BAD: &str = "参数与原话不符或单位不明确，请逐项确认";
pub const FIELDS: &[&str] = &[
    "a_temperature",
    "b_temperature",
    "a_velocity",
    "b_velocity",
    "a_mass",
    "b_mass",
    "a_pressure",
    "b_pressure",
    "a_fluid",
    "b_fluid",
    "cell",
    "wall",
    "topology",
];
#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Change {
    pub field: String,
    pub quote: String,
}
#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Proposed {
    pub preset: String,
    pub changes: Vec<Change>,
}
#[derive(Clone, Serialize)]
pub struct Proposal {
    pub preset: String,
    pub snapshot: Value,
    pub sources: BTreeMap<String, Value>,
    pub proposal_hash: String,
}
pub fn digest(v: &Value) -> Reply<String> {
    Ok(sha256(v.to_string().as_bytes())?
        .iter()
        .map(|b| format!("{b:02x}"))
        .collect())
}
pub(crate) fn units(q: &str) -> Reply<(f64, &str)> {
    let i = q
        .find(|c: char| !c.is_ascii_digit() && !matches!(c, '.' | '-' | '+'))
        .ok_or(BAD)?;
    let n = q[..i].parse::<f64>().map_err(|_| BAD)?;
    if !n.is_finite() {
        return Err(BAD.into());
    }
    Ok((n, q[i..].trim_start()))
}
pub(crate) fn assign(
    config: &mut Value,
    src: &mut BTreeMap<String, Value>,
    changes: &[Change],
    text: Option<&str>,
) -> Reply<()> {
    let mut seen = std::collections::HashSet::new();
    let mut remaining = text.unwrap_or("").to_string();
    let mut links = Vec::new();
    // Two dimensions can share one unit. Never treat the second as cell size.
    const DOMAIN: &str = "外域尺寸请在工作台的“外域”中核对或修改。使用预设时，请省略外域尺寸。";
    if let Some(message) = text {
        for (pos, _) in message.match_indices("mm") {
            let before = message[..pos]
                .trim_end()
                .trim_end_matches(|c: char| c.is_ascii_digit() || c == '.')
                .trim_end();
            if before.ends_with(['×', '*', 'X', 'x']) || before.ends_with("外域") {
                return Err(DOMAIN.into());
            }
        }
    }
    if changes.len() > FIELDS.len() {
        return Err(BAD.into());
    }
    for c in changes {
        let q = c.quote.trim();
        let f = c.field.as_str();
        if !FIELDS.contains(&f) || q.is_empty() || q.len() > 64 {
            return Err(BAD.into());
        }
        if text.is_some() {
            let pos = remaining
                .match_indices(q)
                .find_map(|(i, _)| {
                    let prev = remaining[..i].chars().next_back();
                    let next = remaining[i + q.len()..].chars().next();
                    (!prev.is_some_and(|x| {
                        x.is_ascii_digit() || matches!(x, '.' | '-' | '+' | 'e' | 'E')
                    }) && !next.is_some_and(|x| x.is_ascii_alphanumeric() || x == '/'))
                    .then_some(i)
                })
                .ok_or(BAD)?;
            let original = text.ok_or(BAD)?;
            let after = original[pos + q.len()..]
                .trim_start()
                .trim_start_matches('的')
                .trim_start();
            let before = original[..pos]
                .trim_end()
                .trim_end_matches(['以', '为'])
                .trim_end();
            if f.starts_with("a_") || f.starts_with("b_") {
                let side = if f.starts_with("a_") {
                    "fluid_A"
                } else {
                    "fluid_B"
                };
                if before.ends_with("A 侧") && side != "fluid_A"
                    || before.ends_with("B 侧") && side != "fluid_B"
                {
                    return Err(BAD.into());
                }
                for (noun, fluid) in [
                    ("空气", "air"),
                    ("水", "water"),
                    ("sCO₂", "sco2"),
                    ("CO₂", "co2"),
                ] {
                    if after.starts_with(noun)
                        || before.ends_with(noun) && !(noun == "CO₂" && before.ends_with("sCO₂"))
                    {
                        links.push((side, fluid))
                    }
                }
            }
            // Guard against shared-unit multi-value sweeps being downgraded into a single propose_case
            // (e.g., "15、20、25 m/s", "15 TO 25 m/s", "15 20 25 m/s", or "分别计算 15、20 以及 25 m/s"
            // where only "25 m/s" was quoted).
            let before_raw = original[..pos].trim_end();
            let before_lower = before_raw.to_ascii_lowercase();
            let multi_err =
                "检测到多个候选数值或扫描区间，请改用参数扫描工具 propose_sweep 或明确指定单一数值";
            for sep in [
                "或者取",
                "或者选",
                "或者用",
                "或取",
                "或选",
                "或用",
                "还是",
                "以及",
                "或者",
                "and",
                "or",
                "to",
                "、",
                ",",
                "，",
                "/",
                "和",
                "与",
                "及",
                "或",
                "到",
                "至",
                "~",
                "～",
                "-",
                "—",
                "–",
            ] {
                if let Some(prefix) = before_lower.strip_suffix(sep) {
                    let prev_trimmed = prefix.trim_end();
                    let word_ok = !sep.bytes().all(|b| b.is_ascii_alphabetic())
                        || !prev_trimmed
                            .chars()
                            .next_back()
                            .is_some_and(|c| c.is_ascii_alphabetic());
                    if word_ok
                        && prev_trimmed
                            .chars()
                            .next_back()
                            .is_some_and(|ch| ch.is_ascii_digit())
                    {
                        return Err(multi_err.into());
                    }
                }
            }
            // Also catch whitespace-separated bare numbers immediately preceding this value
            // (e.g., "计算速度 15 20 25 m/s"), while ignoring run references like "#1 25 m/s".
            if before_raw
                .chars()
                .next_back()
                .is_some_and(|ch| ch.is_ascii_digit())
            {
                let num_start = before_raw
                    .rfind(|c: char| !c.is_ascii_digit() && c != '.')
                    .map_or(0, |idx| {
                        idx + before_raw[idx..].chars().next().map_or(1, char::len_utf8)
                    });
                let before_num = before_raw[..num_start].chars().next_back();
                if !before_num.is_some_and(|c| c == '#' || c.is_ascii_alphabetic()) {
                    return Err(multi_err.into());
                }
            }
            // Preserve byte offsets for subsequent source checks.
            remaining.replace_range(pos..pos + q.len(), &" ".repeat(q.len()));
        }
        let side = if f.starts_with("a_") {
            "fluid_A"
        } else {
            "fluid_B"
        };
        let (group, key, v) = match f {
            "a_fluid" | "b_fluid" => {
                let fluid = match q {
                    "空气" | "air" => "air",
                    "水" | "water" => "water",
                    "sCO₂" | "sco2" => "sco2",
                    "CO₂" | "co2" => "co2",
                    _ => return Err(BAD.into()),
                };
                (side, "type", json!(fluid))
            }
            "topology" if matches!(q, "Gyroid" | "Diamond") => ("geometry", "tpms", json!(q)),
            _ => {
                let (n, u) = units(q)?;
                let (group, key, si) = match (f, u) {
                    ("a_temperature" | "b_temperature", "℃" | "°C") => {
                        (side, "T_in_K", n + 273.15)
                    }
                    ("a_temperature" | "b_temperature", "K") => (side, "T_in_K", n),
                    ("a_velocity" | "b_velocity", "m/s") => (side, "u_mps", n),
                    ("a_mass" | "b_mass", "kg/s") => (side, "mass_flow_kg_s", n),
                    ("a_pressure" | "b_pressure", "Pa") => (side, "P_in_Pa", n),
                    ("a_pressure" | "b_pressure", "kPa") => (side, "P_in_Pa", n * 1e3),
                    ("a_pressure" | "b_pressure", "MPa") => (side, "P_in_Pa", n * 1e6),
                    ("cell", "mm") => ("geometry", "L_cell_mm", n),
                    ("wall", "mm") => ("geometry", "t_wall_mm", n),
                    _ => return Err(BAD.into()),
                };
                if !si.is_finite() || si <= 0. {
                    return Err(BAD.into());
                }
                (group, key, json!(si))
            }
        };
        if !seen.insert((group, key)) {
            return Err(BAD.into());
        }
        if key == "u_mps" {
            config[group]["mass_flow_kg_s"] = Value::Null;
            src.remove(&format!("{group}.mass_flow_kg_s"));
        }
        if key == "mass_flow_kg_s" {
            src.remove(&format!("{group}.u_mps"));
        }
        config[group][key] = v;
        src.insert(
            format!("{group}.{key}"),
            json!({"origin":if text.is_some(){"你说的"}else{"你改的"},"quote":q}),
        );
    }
    for (side, fluid) in links {
        if config[side]["type"] != fluid {
            return Err(BAD.into());
        }
    }
    for g in ["fluid_A", "fluid_B"] {
        if seen.contains(&(g, "u_mps")) && seen.contains(&(g, "mass_flow_kg_s")) {
            return Err(BAD.into());
        }
    }
    // Do not silently fall back to template values when a quantity was omitted.
    for (i, c) in remaining.char_indices() {
        if c.is_ascii_digit() {
            let suffix = remaining[i + 1..].trim_start();
            if suffix.starts_with("mm") {
                return Err("请明确胞元尺寸或壁厚。外域尺寸请在工作台的“外域”中修改。".into());
            }
            if ["℃", "°C", "K", "m/s", "kg/s", "MPa", "kPa", "Pa"]
                .iter()
                .any(|u| suffix.starts_with(u))
            {
                return Err(BAD.into());
            }
        }
    }
    Ok(())
}
impl Proposal {
    fn seal(preset: String, snapshot: Value, sources: BTreeMap<String, Value>) -> Reply<Self> {
        let proposal_hash =
            digest(&json!({"preset":preset,"snapshot":snapshot,"sources":sources}))?;
        Ok(Self {
            preset,
            snapshot,
            sources,
            proposal_hash,
        })
    }
    pub async fn create(w: &mut Worker, p: Proposed, text: &str) -> Reply<Self> {
        let mut config = w.cases.iter().find(|v| v["id"] == p.preset).ok_or(BAD)?["config"].clone();
        let mut sources = BTreeMap::new();
        for (group, fields) in config.as_object().ok_or(BAD)? {
            if let Some(fields) = fields.as_object() {
                for key in fields.keys() {
                    let origin = if group == "solver" && matches!(key.as_str(), "Nx" | "Ny" | "Nz")
                    {
                        "自动推荐"
                    } else {
                        "预设补全"
                    };
                    sources.insert(format!("{group}.{key}"), json!({"origin":origin}));
                }
            }
        }
        assign(&mut config, &mut sources, &p.changes, Some(text))?;
        let snapshot = w.report_preview(config).await?;
        Self::seal(p.preset, snapshot, sources)
    }
    pub async fn edit(&self, w: &mut Worker, changes: &[Change]) -> Reply<Self> {
        if self.snapshot.get("parent").is_some() || changes.is_empty() {
            return Err(BAD.into());
        }
        let mut config = self.snapshot["config"].clone();
        let mut sources = self.sources.clone();
        assign(&mut config, &mut sources, changes, None)?;
        let snapshot = w.report_preview(config).await?;
        Self::seal(self.preset.clone(), snapshot, sources)
    }
    pub async fn resume(w: &mut Worker, parent: &Reference) -> Reply<Self> {
        let check = w
            .history_resume_check(parent.job_id.clone(), parent.row_version)
            .await?;
        if check["allowed"] != true || check["number"] != parent.number {
            return Err("当前记录不可续算，请核对暂停点".into());
        }
        let params = w
            .history_parameters(parent.job_id.clone(), parent.row_version)
            .await?;
        Self::seal(
            "resume".into(),
            json!({"parent":parent,"config":params["config"]}),
            BTreeMap::new(),
        )
    }
}
#[cfg(test)]
#[test]
fn actual_units() {
    let mut c = crate::engine::fixture("shanghai-2d");
    let text = "149 ℃ 的空气以 22 m/s、27 ℃ 的水";
    let mut s = BTreeMap::new();
    let mut changes = vec![];
    for (field, quote) in [
        ("a_temperature", "149 ℃"),
        ("a_velocity", "22 m/s"),
        ("b_temperature", "27 ℃"),
    ] {
        changes.push(Change {
            field: field.into(),
            quote: quote.into(),
        });
    }
    assign(&mut c, &mut s, &changes, Some(text)).unwrap();
    assert_eq!(c["fluid_A"]["T_in_K"], 422.15);
    assert_eq!(c["fluid_B"]["T_in_K"], 300.15);
    assert_eq!(c["fluid_A"]["u_mps"], 22.);
    assert!(s.values().all(|v| v["origin"] == "你说的"));
    changes[0].field = "b_temperature".into();
    changes[2].field = "a_temperature".into();
    assert!(assign(&mut c, &mut s, &changes, Some(text)).is_err());
    changes[0].field = "a_temperature".into();
    changes[2].field = "b_temperature".into();
    for bad in ["49 ℃", "149.1 ℃", "422.06 K", "/tmp", "1e400 K"] {
        changes[0].quote = bad.into();
        assert!(assign(&mut c, &mut s, &changes, Some(text)).is_err());
    }
    assert!(assign(&mut c, &mut s, &[], Some(text)).is_err());
    for q in ["182 × 42 mm", "100x42mm", "修改外域 42 mm"] {
        let cell = Change {
            field: "cell".into(),
            quote: "42 mm".into(),
        };
        assert!(assign(&mut c, &mut s, &[cell], Some(q))
            .unwrap_err()
            .contains("外域"));
    }
}
