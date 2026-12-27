use super::{
    events::sha256,
    facts::Reference,
    instruction::{self, Instruction},
};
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
pub(crate) fn apply(
    config: &mut Value,
    src: &mut BTreeMap<String, Value>,
    changes: &[Change],
    origin: &'static str,
) -> Reply<Vec<String>> {
    let mut seen = std::collections::HashSet::new();
    let mut keys = Vec::new();
    if changes.len() > FIELDS.len() {
        return Err(BAD.into());
    }
    for c in changes {
        let q = c.quote.trim();
        let f = c.field.as_str();
        if !FIELDS.contains(&f) || q.is_empty() || q.len() > 64 {
            return Err(BAD.into());
        }
        let side = if f.starts_with("a_") {
            "fluid_A"
        } else {
            "fluid_B"
        };
        let (group, key, v) = match f {
            "a_fluid" | "b_fluid" => (side, "type", json!(instruction::fluid(q).ok_or(BAD)?)),
            "topology" => (
                "geometry",
                "tpms",
                json!(instruction::topology(q).ok_or(BAD)?),
            ),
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
            if !config["geometry"]["Lz_m"]
                .as_f64()
                .is_some_and(|v| v.is_finite() && v > 0.)
            {
                return Err("当前基准未设置物理深度 Lz，不能使用总质量流量，请到工作台设置".into());
            }
            src.remove(&format!("{group}.u_mps"));
        }
        config[group][key] = v;
        keys.push(format!("{group}.{key}"));
        src.insert(format!("{group}.{key}"), json!({"origin":origin,"quote":q}));
    }
    for g in ["fluid_A", "fluid_B"] {
        if seen.contains(&(g, "u_mps")) && seen.contains(&(g, "mass_flow_kg_s")) {
            return Err(BAD.into());
        }
    }
    Ok(keys)
}

fn apply_message(
    config: &mut Value,
    src: &mut BTreeMap<String, Value>,
    changes: &[Change],
    words: &Instruction<'_>,
) -> Reply<()> {
    let base = config.clone();
    let keys = apply(config, src, changes, "你说的")?;
    let evidence = words.cover_with_base(&base, config, changes, None)?;
    words.check_final(&base, config)?;
    for (key, (r, q)) in keys.into_iter().zip(evidence) {
        src.insert(
            key,
            json!({"origin":"你说的","quote":q,"start_byte":r.start,"end_byte":r.end}),
        );
    }
    Ok(())
}

#[cfg(test)]
pub fn assign(
    config: &mut Value,
    src: &mut BTreeMap<String, Value>,
    changes: &[Change],
    text: &str,
) -> Reply<()> {
    apply_message(config, src, changes, &Instruction::parse(text)?)
}
impl Proposal {
    fn seal(preset: String, snapshot: Value, sources: BTreeMap<String, Value>) -> Reply<Self> {
        if snapshot.get("parent").is_none()
            && !super::facts::calibration_ok(
                &snapshot["report"]["calibration_evidence"],
                "prepared",
            )
        {
            return Err("标定证据缺失或已变化，请重新预检".into());
        }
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
        let words = Instruction::parse(text)?;
        let named = words.base(Some(&p.preset), None)?;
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
        apply_message(&mut config, &mut sources, &p.changes, &words)?;
        if !named {
            sources.insert("preset".into(), json!({"origin":"建议基准"}));
        }
        let snapshot = w
            .report_preview(config)
            .await
            .map_err(|e| format!("{e}，请核对两侧工质及入口温度、绝压和流量"))?;
        Self::seal(p.preset, snapshot, sources)
    }
    pub async fn edit(&self, w: &mut Worker, changes: &[Change]) -> Reply<Self> {
        if self.snapshot.get("parent").is_some() || changes.is_empty() {
            return Err(BAD.into());
        }
        let mut config = self.snapshot["config"].clone();
        let mut sources = self.sources.clone();
        apply(&mut config, &mut sources, changes, "你改的")?;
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
    assign(&mut c, &mut s, &changes, text).unwrap();
    assert_eq!(c["fluid_A"]["T_in_K"], 422.15);
    assert_eq!(c["fluid_B"]["T_in_K"], 300.15);
    assert_eq!(c["fluid_A"]["u_mps"], 22.);
    assert!(s.values().all(|v| v["origin"] == "你说的"));
    changes[0].field = "b_temperature".into();
    changes[2].field = "a_temperature".into();
    assert!(assign(&mut c, &mut s, &changes, text).is_err());
    changes[0].field = "a_temperature".into();
    changes[2].field = "b_temperature".into();
    for bad in ["49 ℃", "149.1 ℃", "422.06 K", "/tmp", "1e400 K"] {
        changes[0].quote = bad.into();
        assert!(assign(&mut c, &mut s, &changes, text).is_err());
    }
    assert!(assign(&mut c, &mut s, &[], text).is_err());
    for q in ["182 × 42 mm", "100x42mm", "修改外域 42 mm"] {
        let cell = Change {
            field: "cell".into(),
            quote: "42 mm".into(),
        };
        assert!(assign(&mut c, &mut s, &[cell], q)
            .unwrap_err()
            .contains("外域"));
    }
}
