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
pub const H30_METRICS: [&str; 17] = [
    "LMTD",
    "UA",
    "U",
    "effectiveness",
    "NTU",
    "h_v_A",
    "h_v_B",
    "h_A_A",
    "h_A_B",
    "Nu_A",
    "Nu_B",
    "Re_A",
    "Re_B",
    "f_D_A",
    "f_D_B",
    "f_F_A",
    "f_F_B",
];
pub fn h30_unit(k: &str, dim: u64) -> Option<&'static str> {
    match k {
        "LMTD" => Some("K"),
        "UA" if dim == 2 => Some("W/(m K)"),
        "UA" => Some("W/K"),
        "U" | "h_A_A" | "h_A_B" => Some("W/(m2 K)"),
        "h_v_A" | "h_v_B" => Some("W/(m3 K)"),
        "effectiveness" | "NTU" | "Nu_A" | "Nu_B" | "Re_A" | "Re_B" | "f_D_A" | "f_D_B"
        | "f_F_A" | "f_F_B" => Some("1"),
        _ => None,
    }
}
pub fn pec(base: &Value, run: &Value, side: &str, is_base: bool) -> Value {
    let nu_key = if side == "B" { "Nu_B" } else { "Nu_A" };
    let f_key = if side == "B" { "f_D_B" } else { "f_D_A" };
    let unavailable =
        |reason: &str| json!({"value":null,"unit":"1","status":"unavailable","reason":reason});
    if !super::facts::same_policy(base, run) {
        return unavailable("标定口径不同");
    }
    let bm_nu = &base["metrics"][nu_key];
    let bm_f = &base["metrics"][f_key];
    let rm_nu = &run["metrics"][nu_key];
    let rm_f = &run["metrics"][f_key];
    if bm_nu["unit"] != "1" || bm_f["unit"] != "1" || rm_nu["unit"] != "1" || rm_f["unit"] != "1" {
        return unavailable("缺少 H30 指标");
    }
    let (Some(nu0), Some(f0)) = (value(bm_nu), value(bm_f)) else {
        return unavailable("基准缺少 Nu 或 f_D");
    };
    if nu0 <= 0. || f0 <= 0. {
        return unavailable("基准 Nu 或 f_D 非正");
    }
    if is_base {
        return json!({"value":1.0,"unit":"1","status":"available","reason":"基准"});
    }
    let (Some(nu), Some(f)) = (value(rm_nu), value(rm_f)) else {
        return unavailable("指标不可用");
    };
    if nu <= 0. || f <= 0. {
        return unavailable("Nu 或 f_D 非正");
    }
    let ratio = (nu / nu0) / (f / f0).cbrt();
    if !ratio.is_finite() || ratio <= 0. {
        return unavailable("PEC 溢出");
    }
    json!({"value":ratio,"unit":"1","status":"available","reason":""})
}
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
    if a.is_null() || b.is_null() {
        return none("指标不可用");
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
    if !super::facts::same_policy(a, b) {
        changed.push("标定口径或资源");
    }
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
    if runs.iter().any(|r| !super::facts::same_policy(a, r)) {
        let mut groups: Vec<Value> = Vec::new();
        let mut columns = Vec::new();
        for (i, run) in runs.iter().enumerate() {
            let group = groups.iter().position(|g| {
                let first=g["columns"][0].as_u64().unwrap() as usize;
                super::facts::same_policy(&runs[first],run)
            }).unwrap_or_else(|| {
                groups.push(json!({"policy_id":super::facts::policy(run),
                    "resources_sha256":run["calibration_evidence"]["resources_sha256"],
                    "formula_version":run["calibration_evidence"]["formula_version"],"columns":[]}));
                groups.len()-1
            });
            groups[group]["columns"]
                .as_array_mut()
                .unwrap()
                .push(json!(i));
            columns.push(json!({"number":run["number"],"group":group,"physics_label":super::facts::physics_label(run),
                "display_passed":eligible(run),"changed_factors":factors(a,run)}));
        }
        return Ok(
            json!({"format":"Comparison/v1","formula_version":1,"baseline":null,
            "grouped_only":true,"groups":groups,"columns":columns,"rows":[],"design_eligible":false}),
        );
    }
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
    let has_h30 = runs.iter().any(|r| {
        r["metrics"]
            .as_object()
            .is_some_and(|m| H30_METRICS.iter().any(|k| m.contains_key(*k)))
    });
    if !has_h30 {
        return Ok(json!({
            "format":"Comparison/v1","formula_version":1,"baseline":a["number"],
            "columns":columns,"rows":rows,"design_eligible":runs.iter().all(eligible)
        }));
    }
    let engineering_rows: Vec<_> = H30_METRICS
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
    let pec_a: Vec<_> = runs
        .iter()
        .enumerate()
        .map(|(i, r)| pec(a, r, "A", i == 0))
        .collect();
    let pec_b: Vec<_> = runs
        .iter()
        .enumerate()
        .map(|(i, r)| pec(a, r, "B", i == 0))
        .collect();
    Ok(json!({
        "format":"Comparison/v1","formula_version":1,"baseline":a["number"],
        "columns":columns,"rows":rows,"engineering_rows":engineering_rows,
        "pec":{"A":pec_a,"B":pec_b},"design_eligible":runs.iter().all(eligible)
    }))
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
    // PEC formula check: (Nu/Nu0) / (f_D/f_D0)^(1/3).
    let base = json!({"metrics":{"Nu_A":m(20.0,"1"),"f_D_A":m(1.0,"1")}});
    let cand = json!({"metrics":{"Nu_A":m(40.0,"1"),"f_D_A":m(8.0,"1")}});
    let p0 = pec(&base, &base, "A", true);
    let p1 = pec(&base, &cand, "A", false);
    assert_eq!(p0["value"], 1.0);
    assert_eq!(p0["reason"], "基准");
    assert!((p1["value"].as_f64().unwrap() - 1.0).abs() < 1e-12);
    let cand_better = json!({"metrics":{"Nu_A":m(30.0,"1"),"f_D_A":m(1.0,"1")}});
    assert!(
        (pec(&base, &cand_better, "A", false)["value"]
            .as_f64()
            .unwrap()
            - 1.5)
            .abs()
            < 1e-12
    );
    let zero_f = json!({"metrics":{"Nu_A":m(30.0,"1"),"f_D_A":m(0.0,"1")}});
    assert_eq!(pec(&base, &zero_f, "A", false)["status"], "unavailable");
    assert_eq!(pec(&base, &cand, "B", false)["status"], "unavailable");
}

#[derive(Clone, Copy, PartialEq)]
pub enum Source<'a> {
    Workbench(&'a Value),
    Candidate(&'a Value),
}
impl<'a> Source<'a> {
    fn column(self) -> &'a Value {
        match self {
            Self::Workbench(c) | Self::Candidate(c) => c,
        }
    }
    fn identity(self) -> Value {
        let c = self.column();
        match self {
            Self::Candidate(_) => c["reference"].clone(),
            Self::Workbench(_) => json!([
                "workbench",
                c["job_id"],
                c["number"],
                c["row_version"],
                c["result_id"],
                c["result_sha256"]
            ]),
        }
    }
}
fn calibration(c: &Value) -> Value {
    let a = &c["calibration_evidence"];
    let side = |s: &str| {
        json!([
            a[s]["source_fluid"],
            a[s]["thermal"],
            a[s]["sF_mode"],
            a[s]["measured_match"]
        ])
    };
    json!([a["status"], side("A"), side("B")])
}
pub fn study(columns: &[Value]) -> Reply<Value> {
    typed(&columns.iter().map(Source::Candidate).collect::<Vec<_>>())
}
/// Keep Workbench and Study in separate groups. Do not reissue legacy FactSets.
pub fn typed(sources: &[Source<'_>]) -> Reply<Value> {
    let columns = sources.iter().map(|s| s.column()).collect::<Vec<_>>();
    if !(2..=4).contains(&columns.len()) {
        return Err(super::document::INVALID.into());
    }
    let base = &columns[0];
    let mut changed = std::collections::BTreeSet::new();
    let mut grouped = false;
    for (i, c) in columns.iter().enumerate() {
        if sources[..i]
            .iter()
            .any(|s| s.identity() == sources[i].identity())
        {
            return Err(super::document::INVALID.into());
        }
        if std::mem::discriminant(&sources[i]) != std::mem::discriminant(&sources[0]) {
            changed.insert("source");
            grouped = true;
        }
        if calibration(base) != calibration(c) {
            changed.insert("calibration");
            grouped = true;
        }
        for key in [
            "grid",
            "dimension",
            "condition",
            "ports",
            "inlets",
            "policy",
            "resources_sha256",
            "formula_version",
            "settings_sha256",
            "actual_shape",
            "build_sha256",
            "topology",
            "geometry",
            "variant",
            "axes_sha256",
        ] {
            if base[key] != c[key] {
                changed.insert(key);
                grouped |= !matches!(key, "topology" | "geometry" | "variant" | "axes_sha256");
            }
        }
        let units = |r: &Value| -> std::collections::BTreeMap<String, Value> {
            r["metrics"]
                .as_object()
                .into_iter()
                .flatten()
                .map(|(k, v)| (k.clone(), v["unit"].clone()))
                .collect()
        };
        if units(base) != units(c) {
            grouped = true;
            changed.insert("units");
        }
    }
    let solved = matches!(sources[0], Source::Candidate(_))
        && matches!(base["grid"].as_str(), Some("coarse" | "fine"));
    let design = !grouped
        && solved
        && columns
            .iter()
            .all(|c| eligible(c) && c["eligibility"] == "eligible");
    let mut rows = vec![];
    if !grouped {
        for (i, c) in columns.iter().enumerate() {
            let delta: serde_json::Map<_, _> = c["metrics"]
                .as_object()
                .ok_or(super::document::INVALID)?
                .iter()
                .map(|(key, m)| {
                    let d = value(m)
                        .zip(value(&base["metrics"][key]))
                        .map(|(v, b)| v - b)
                        .filter(|v| v.is_finite());
                    (key.clone(), json!(d))
                })
                .collect();
            let mut item = json!({"column":i,"delta":delta,"pec":null});
            if solved && eligible(base) && eligible(c) {
                item["pec"] = json!({"A":pec(base,c,"A",i==0),"B":pec(base,c,"B",i==0)});
            }
            rows.push(item);
        }
    }
    Ok(
        json!({"format":"StudyComparison/v1","grouped_only":grouped,"baseline":(!grouped).then_some(0),
        "rows":rows,"design_eligible":design,"changed_factors":changed}),
    )
}
