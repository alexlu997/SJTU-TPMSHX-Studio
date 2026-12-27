use crate::{
    engine::{Reply, Worker},
    harness::valid_id,
};
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use std::sync::OnceLock;

#[derive(Deserialize, Serialize, Clone, PartialEq)]
#[serde(deny_unknown_fields)]
pub struct Reference {
    pub number: u64,
    pub job_id: String,
    pub row_version: u64,
    pub expected_result_id: Option<String>,
    pub expected_sha256: Option<String>,
}
pub const INVALID: &str = "请先从运行历史选择要引用的记录";
impl Reference {
    pub async fn read(&self, worker: &mut Worker) -> Reply<Value> {
        if !self.valid() {
            return Err(INVALID.into());
        }
        let facts = worker
            .report_facts(json!({"job_id":self.job_id,"row_version":self.row_version,
            "expected_result_id":self.expected_result_id,"expected_sha256":self.expected_sha256}))
            .await?;
        if facts["format"] != "RunFacts/v1"
            || facts["state"] != "completed"
            || !facts["nu_only_applicability"].is_boolean()
            || facts["job_id"] != self.job_id
            || facts["row_version"] != self.row_version
            || facts["number"] != self.number
            || !facts["result_sha256"]
                .as_str()
                .is_some_and(|v| v.len() == 64 && v.bytes().all(|b| b.is_ascii_hexdigit()))
            || self
                .expected_sha256
                .as_ref()
                .is_some_and(|v| facts["result_sha256"] != *v)
            || self
                .expected_result_id
                .as_ref()
                .is_some_and(|v| facts["result_id"] != *v)
            || !matches!(
                facts["eligibility"].as_str(),
                Some("eligible" | "rejected" | "unverified")
            )
        {
            return Err(INVALID.into());
        }
        check(&facts)?;
        Ok(facts)
    }
}
pub const LEGACY: &str = "历史原口径 · cfd_smooth";
pub const HX: &str = "desktop_hx_v1";

pub fn policy(run: &Value) -> &'static str {
    if run
        .get("calibration_evidence")
        .is_some_and(|v| !v.is_null())
    {
        HX
    } else {
        "cfd_smooth"
    }
}

pub fn same_policy(a: &Value, b: &Value) -> bool {
    policy(a) == policy(b)
        && ["resources_sha256", "formula_version"]
            .iter()
            .all(|&k| a["calibration_evidence"][k] == b["calibration_evidence"][k])
}

pub fn physics_label(run: &Value) -> &'static str {
    let Some(e) = run.get("calibration_evidence").filter(|v| !v.is_null()) else {
        return LEGACY;
    };
    match e["overall"]["status"].as_str() {
        Some("measured") if measured(e) => "实验标定 · 实测内",
        Some("extrapolated") => "实验标定 · 外推",
        _ => "实验标定 · 实测组合未核实",
    }
}

pub fn legacy_co2_note(run: &Value) -> Option<&'static str> {
    (!run
        .get("calibration_evidence")
        .is_some_and(|v| !v.is_null())
        && ["A", "B"]
            .iter()
            .any(|s| run["inlets"][*s]["type"] == "co2"))
    .then_some("含普通 CO₂。历史光滑口径可能含固定修正，请在历史详情核对原档倍率。")
}

fn hx_spec() -> &'static Value {
    static SPEC: OnceLock<Value> = OnceLock::new();
    SPEC.get_or_init(|| {
        serde_json::from_str(include_str!(
            "../../../../src/tm1/model_configs/desktop_hx_v1.json"
        ))
        .expect("bundled desktop_hx_v1.json must be valid JSON")
    })
}

#[cfg(test)]
pub fn measurement_index_available() -> bool {
    hx_spec()["measurement_index"]
        .as_object()
        .is_some_and(|m| !m.is_empty())
}

pub fn measured_against(e: &Value, index: Option<&serde_json::Map<String, Value>>) -> bool {
    let Some(index) = index.filter(|m| !m.is_empty()) else {
        return false;
    };
    e["overall"]["status"] == "measured"
        && e["overall"]["reasons"]
            .as_array()
            .is_some_and(Vec::is_empty)
        && ["A", "B"].iter().all(|&s| {
            let row = &e["sides"][s];
            row["measured_match"] == true
                && row["reasons"].as_array().is_some_and(Vec::is_empty)
                && row["campaign_record_id"]
                    .as_str()
                    .map(str::trim)
                    .filter(|id| !id.is_empty())
                    .and_then(|id| index.get(id))
                    .is_some_and(|rec| {
                        rec["side"] == s
                            && rec["fluid"] == row["fluid"]
                            && rec["topology"] == row["topology"]
                            && rec["resources_sha256"] == e["resources_sha256"]
                            && rec["formula_version"] == e["formula_version"]
                    })
        })
}

pub fn measured(e: &Value) -> bool {
    measured_against(e, hx_spec()["measurement_index"].as_object())
}

pub fn calibration_ok_against(
    e: &Value,
    stage: &str,
    index: Option<&serde_json::Map<String, Value>>,
) -> bool {
    let is_measured = measured_against(e, index);
    if e["version"] != "CalibrationEvidence/v1"
        || e["stage"] != stage
        || e["policy_id"] != HX
        || !e["resources_sha256"]
            .as_str()
            .is_some_and(crate::study::hash)
        || !e["config_sha256"].as_str().is_some_and(crate::study::hash)
        || !e["overall"]["evidence_sha256"]
            .as_str()
            .is_some_and(crate::study::hash)
        || !e["sides"].as_object().is_some_and(|m| m.len() == 2)
        || !(is_measured
            || matches!(
                e["overall"]["status"].as_str(),
                Some("extrapolated" | "unverified")
            ))
    {
        return false;
    }
    let Some(reasons) = e["overall"]["reasons"].as_array() else {
        return false;
    };
    let mut count = 0;
    for side in ["A", "B"] {
        let s = &e["sides"][side];
        let Some(local) = s["reasons"].as_array() else {
            return false;
        };
        let rid_ok = match s.get("campaign_record_id") {
            None | Some(Value::Null) => s["measured_match"] != true,
            Some(Value::String(v)) => s["measured_match"] == true && !v.trim().is_empty(),
            _ => false,
        };
        if s["drag"]["mode"] != "experimental"
            || s["drag"]["pressure_multiplier_applied"] != false
            || !s["drag"]["sK"].is_number()
            || !matches!(s["drag"]["sF_mode"].as_str(), Some("field" | "scalar"))
            || !s["resolved_u_mps"].is_number()
            || !s["measured_match"].is_boolean()
            || (s["measured_match"] == true && (!is_measured || !local.is_empty()))
            || !rid_ok
            || !s["source_fluid"].is_string()
            || !s["thermal"]["mode"].is_string()
            || (s["fluid"] == "sco2"
                && (s["thermal"]["mode"] != "experimental" || !s["thermal"]["alpha"].is_number()))
            || local.iter().any(|r| {
                r["side"] != side
                    || !r["code"].is_string()
                    || !r["target"].is_string()
                    || !reasons.contains(r)
            })
        {
            return false;
        }
        count += local.len();
    }
    count == reasons.len()
}

pub fn calibration_ok(e: &Value, stage: &str) -> bool {
    calibration_ok_against(e, stage, hx_spec()["measurement_index"].as_object())
}

// Keep machine-local identifiers and raw warnings out of model messages.
fn projected_calibration(e: &Value) -> Value {
    let mut out = json!({"policy_id":e["policy_id"], "status":e["overall"]["status"],"sides":{}});
    for side in ["A", "B"] {
        let s = &e["sides"][side];
        let reasons: Vec<_> = s["reasons"]
            .as_array()
            .into_iter()
            .flatten()
            .map(|r| json!({"target":r["target"],"code":r["code"]}))
            .collect();
        out["sides"][side] = json!({"measured_match":s["measured_match"],"source_fluid":s["source_fluid"],
            "drag_mode":s["drag"]["mode"],"campaign":s["drag"]["campaign"],"thermal_mode":s["thermal"]["mode"],
            "base_model":s["thermal"]["base_model"],"reasons":reasons});
    }
    out
}

// Do not send local identities, labels or raw warnings to an external model.
pub fn projection(row: &Value) -> Value {
    let mut out = row.clone();
    if let Some(obj) = out.as_object_mut() {
        obj.retain(|k, _| {
            matches!(
                k.as_str(),
                "number"
                    | "topology"
                    | "dimension"
                    | "actual_shape"
                    | "inlets"
                    | "metrics"
                    | "converged"
                    | "physics_ok"
                    | "applicability_ok"
                    | "nu_only_applicability"
                    | "eligibility"
                    | "reasons"
            )
        });
        if let Some(metrics) = obj.get_mut("metrics").and_then(Value::as_object_mut) {
            for m in metrics.values_mut() {
                if let Some(v) = m.as_object_mut() {
                    v.remove("reason");
                }
            }
        }
    }
    if row["format"] == "RunFacts/v1" {
        out["physics_label"] = json!(physics_label(row));
        if let Some(note) = legacy_co2_note(row) {
            out["physics_note"] = json!(note);
        }
        if let Some(e) = row.get("calibration_evidence") {
            out["calibration"] = projected_calibration(e);
        }
    }
    out
}
pub fn check(r: &Value) -> Reply<()> {
    if r.get("physics_label").is_some() || r.get("physics_note").is_some() {
        return Err(INVALID.into());
    }
    if let Some(e) = r.get("calibration_evidence") {
        if !calibration_ok(e, "solved")
            || e["dimension"] != r["dimension"]
            || r["nu_only_applicability"] != false
            || ["A", "B"].iter().any(|&s| {
                let side = &e["sides"][s];
                side["fluid"] != r["inlets"][s]["type"]
                    || side["topology"] != r["topology"]
                    || side["resolved_u_mps"] != r["inlets"][s]["u_mps"]
            })
        {
            return Err(INVALID.into());
        }
    }
    let dim = r["dimension"].as_u64().ok_or(INVALID)?;
    if !matches!(dim, 2 | 3)
        || r["format"] != "RunFacts/v1"
        || r["state"] != "completed"
        || !r["inlets"].is_object()
        || !r["metrics"].is_object()
        || !r["nu_only_applicability"].is_boolean()
        || !super::document::reference(r)?.valid()
        || [
            "config_sha256",
            "axes_sha256",
            "result_sha256",
            "metrics_sha256",
            "build_sha256",
            "settings_sha256",
        ]
        .iter()
        .any(|&k| {
            !r[k]
                .as_str()
                .is_some_and(|s| s.len() == 64 && s.bytes().all(|c| c.is_ascii_hexdigit()))
        })
    {
        return Err(INVALID.into());
    }
    if !r["actual_shape"].as_array().is_some_and(|v| {
        v.len() == dim as usize && v.iter().all(|n| n.as_u64().is_some_and(|n| n > 0))
    }) || !matches!(r["topology"].as_str(), Some("Gyroid" | "Diamond"))
        || !r["attempt_no"].as_u64().is_some_and(|n| n > 0)
        || !r["root_job_id"].as_str().is_some_and(valid_id)
        || !matches!(
            r["eligibility"].as_str(),
            Some("eligible" | "rejected" | "unverified")
        )
        || ["A", "B"].iter().any(|s| {
            let v = &r["inlets"][*s];
            !matches!(v["type"].as_str(), Some("air" | "water" | "sco2" | "co2"))
                || !["T_in_K", "P_in_Pa", "u_mps"]
                    .iter()
                    .all(|k| v[*k].as_f64().is_some_and(f64::is_finite))
        })
    {
        return Err(INVALID.into());
    }
    for k in super::comparison::METRICS {
        let unit = match k {
            "Q" if dim == 2 => "W/m",
            "Q" => "W",
            "T_out_A" | "T_out_B" => "K",
            "dP_A" | "dP_B" => "Pa",
            _ => "1",
        };
        let m = &r["metrics"][k];
        if m["unit"] != unit
            || !match m["status"].as_str() {
                Some("available") => super::comparison::value(m).is_some(),
                Some("unsupported" | "insufficient_data" | "invalid") => m["value"].is_null(),
                _ => false,
            }
        {
            return Err(INVALID.into());
        }
    }
    if let Some(metrics_obj) = r["metrics"].as_object() {
        for &k in &super::comparison::H30_METRICS {
            let Some(m) = metrics_obj.get(k) else {
                continue;
            };
            let Some(unit) = super::comparison::h30_unit(k, dim) else {
                return Err(INVALID.into());
            };
            if m["unit"] != unit
                || !match m["status"].as_str() {
                    Some("available") => super::comparison::value(m).is_some(),
                    Some("unsupported" | "insufficient_data" | "invalid") => m["value"].is_null(),
                    _ => false,
                }
            {
                return Err(INVALID.into());
            }
        }
    }
    Ok(())
}
impl Reference {
    pub fn valid(&self) -> bool {
        self.number > 0
            && self.row_version > 0
            && valid_id(&self.job_id)
            && self.expected_result_id.as_deref().is_none_or(valid_id)
            && self
                .expected_sha256
                .as_ref()
                .is_none_or(|v| v.len() == 64 && v.bytes().all(|b| b.is_ascii_hexdigit()))
    }
}

#[test]
fn projection_preserves_recorded_qualification_and_display_policy() {
    let raw = json!({"eligibility":"rejected","applicability_ok":false,"reasons":["applicability"],"nu_only_applicability":true});
    let mut row = raw.clone();
    row["diagnostics"] = json!(["local warning"]);
    assert_eq!(projection(&row), raw);
    let prompt = super::context::STATIC_INSTRUCTIONS;
    assert!(prompt.contains("nu_only_applicability 为 true"));
}
