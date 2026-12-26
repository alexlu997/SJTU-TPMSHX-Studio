use crate::engine::Reply;
use serde_json::{json, Value};
pub const METRICS: [&str; 6] = [
    "Q",
    "T_out_A",
    "T_out_B",
    "dP_A",
    "dP_B",
    "energy_imbalance_rel",
];
pub fn eligible(r: &Value) -> bool {
    r["converged"] == true
        && r["physics_ok"] == true
        && ((r["eligibility"] == "eligible" && r["applicability_ok"] == true)
            || (r["nu_only_applicability"] == true
                && r["eligibility"] == "rejected"
                && r["applicability_ok"] == false))
}
pub fn value(m: &Value) -> Option<f64> {
    m["value"]
        .as_f64()
        .filter(|v| m["status"] == "available" && v.is_finite())
}
fn cell(a: &Value, b: &Value, k: &str, base: bool) -> Value {
    let none = |reason: &str| json!({"delta":null,"relative_pct":null,"reason":reason});
    if base {
        return none("基准");
    }
    if a["unit"] != b["unit"] {
        return none("单位不同");
    }
    let (Some(x), Some(y)) = (value(a), value(b)) else {
        return none("指标不可用");
    };
    let diff = y - x;
    let delta = if k == "energy_imbalance_rel" {
        diff * 100.
    } else {
        diff
    };
    if !delta.is_finite() {
        return none("差值溢出");
    }
    let rel = diff / x * 100.;
    let reason = if x == 0. {
        "基准为零"
    } else if x < 0. {
        "负基准"
    } else if !rel.is_finite() {
        "变化率溢出"
    } else {
        ""
    };
    json!({"delta":delta,"relative_pct":reason.is_empty().then_some(rel),"reason":reason})
}
pub(super) fn factors(a: &Value, b: &Value) -> Vec<&'static str> {
    let mut changed = Vec::new();
    for (key, label) in [
        ("dimension", "维度"),
        ("topology", "拓扑"),
        ("geometry", "几何与导热"),
        ("ports", "端口"),
        ("axes_sha256", "实际网格"),
        ("requested_shape", "请求网格"),
        ("settings_sha256", "求解设置"),
        ("build_sha256", "构建"),
    ] {
        if a[key] != b[key] {
            changed.push(label)
        }
    }
    for (side, labels) in [
        (
            "A",
            ["A 工质", "A 温度", "A 压力", "A 流控", "A 质量", "A 速度"],
        ),
        (
            "B",
            ["B 工质", "B 温度", "B 压力", "B 流控", "B 质量", "B 速度"],
        ),
    ] {
        for (k, label) in [
            "type",
            "T_in_K",
            "P_in_Pa",
            "control",
            "mass_flow_kg_s",
            "u_mps",
        ]
        .into_iter()
        .zip(labels)
        {
            if a["inlets"][side][k] != b["inlets"][side][k] {
                changed.push(label)
            }
        }
    }
    if changed.is_empty() && a["config_sha256"] != b["config_sha256"] {
        changed.push("其他设置")
    }
    changed
}
pub fn compare(runs: &[Value]) -> Reply<Value> {
    if !(2..=4).contains(&runs.len())
        || runs.iter().enumerate().any(|(i, r)| {
            runs[..i]
                .iter()
                .any(|p| p["job_id"] == r["job_id"] || p["number"] == r["number"])
        })
    {
        return Err("请选择 2–4 个不同的已完成运行".into());
    }
    let a = &runs[0];
    let rows: Vec<_> = METRICS
        .iter()
        .map(|&k| {
            let cells: Vec<_> = runs
                .iter()
                .enumerate()
                .map(|(i, r)| cell(&a["metrics"][k], &r["metrics"][k], k, i == 0))
                .collect();
            json!({"metric":k,"cells":cells})
        })
        .collect();
    let columns:Vec<_>=runs.iter().map(|r|json!({"number":r["number"],"changed_factors":factors(a,r),"display_passed":eligible(r)})).collect();
    Ok(
        json!({"format":"Comparison/v1","formula_version":1,"baseline":a["number"],"columns":columns,"rows":rows,"design_eligible":runs.iter().all(eligible)}),
    )
}
#[test]
fn signed_and_unavailable() {
    let m = |v: f64, u: &str| json!({"value":v,"unit":u,"status":"available"});
    let d = |v: f64, w: f64| cell(&m(v, "W"), &m(w, "W"), "Q", false);
    assert_eq!(d(4., 2.)["relative_pct"], -50.);
    assert_eq!(d(-4., -1.)["delta"], 3.);
    assert!(d(-4., -1.)["relative_pct"].is_null());
    assert_eq!(d(0., 1.)["reason"], "基准为零");
    assert!(cell(&m(5., "W"), &m(1., "W/m"), "Q", false)["delta"].is_null());
    assert!(cell(&Value::Null, &Value::Null, "Q", false)["delta"].is_null());
    assert_eq!(
        cell(&m(0.01, "1"), &m(0.02, "1"), "energy_imbalance_rel", false)["delta"],
        1.
    );
    assert!(d(-f64::MAX, f64::MAX)["delta"].is_null());
    let r = json!({"converged":true,"physics_ok":true,"applicability_ok":false,"eligibility":"rejected","nu_only_applicability":true});
    assert!(eligible(&r));
    assert!(compare(&[r.clone(), r]).is_err());
}
