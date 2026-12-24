use crate::{
    engine::{Reply, Worker},
    harness::valid_id,
};
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};

#[derive(Deserialize, Serialize, Clone)]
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
pub fn compare(a: &Value, b: &Value) -> Reply<Value> {
    if a["job_id"] == b["job_id"]
        || a["dimension"] != b["dimension"]
        || a["metrics"]["Q"]["unit"] != b["metrics"]["Q"]["unit"]
    {
        return Err("请选择不同记录，换热量单位和维度须一致".into());
    }
    Ok(
        json!({"runs":[projection(a),projection(b)],"design_eligible":a["eligibility"]=="eligible"&&b["eligibility"]=="eligible"}),
    )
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
    let context = super::context::convert(vec![], &[]);
    assert!(context[0]["content"]
        .as_str()
        .unwrap()
        .contains("nu_only_applicability 为 true"));
}
