use crate::{
    engine::{Reply, Worker},
    harness::valid_id,
};
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};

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
    out
}
pub fn check(r: &Value) -> Reply<()> {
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
