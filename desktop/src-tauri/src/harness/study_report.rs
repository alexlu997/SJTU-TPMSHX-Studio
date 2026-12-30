//! Study evidence and approval records use a separate v5 digest domain.
use super::{
    comparison,
    document::INVALID,
    events::{sha256, Kind},
    journal::{self, Summary},
};
use crate::{
    engine::{Reply, Worker},
    study, Session,
};
use serde_json::{json, Value};
use std::{fmt::Write, path::Path};

pub fn require(ok: bool) -> Reply<()> {
    if ok {
        Ok(())
    } else {
        Err(INVALID.into())
    }
}
pub fn exact(v: &Value, keys: &str) -> bool {
    v.as_object().is_some_and(|o| {
        o.len() == keys.split_whitespace().count()
            && keys.split_whitespace().all(|k| o.contains_key(k))
    })
}
pub fn valid(v: &Value, ty: &str) -> bool {
    study::validate(v, ty).is_ok()
}
pub fn hex(bytes: &[u8]) -> Reply<String> {
    Ok(sha256(bytes)?.iter().map(|b| format!("{b:02x}")).collect())
}
fn quoted(out: &mut String, s: &str) {
    out.push('"');
    for c in s.chars() {
        match c {
            '"' | '\\' => {
                out.push('\\');
                out.push(c)
            }
            '\0'..='\u{1f}' => write!(out, "\\u{:04x}", c as u32).unwrap(),
            _ => out.push(c),
        }
    }
    out.push('"');
}
fn encode(out: &mut String, v: &Value) -> Reply<()> {
    match v {
        Value::Object(o) => {
            let mut keys = o.keys().collect::<Vec<_>>();
            keys.sort_unstable();
            out.push('{');
            for (i, k) in keys.into_iter().enumerate() {
                if i != 0 {
                    out.push(',')
                }
                quoted(out, k);
                out.push(':');
                encode(out, &o[k])?;
            }
            out.push('}');
        }
        Value::Array(a) => {
            out.push('[');
            for (i, x) in a.iter().enumerate() {
                if i != 0 {
                    out.push(',')
                }
                encode(out, x)?;
            }
            out.push(']');
        }
        Value::String(s) => quoted(out, s),
        Value::Number(n) if n.is_f64() => {
            let f = n.as_f64().filter(|x| x.is_finite()).ok_or(INVALID)?;
            write!(out, "\"{:016x}\"", f.to_bits()).unwrap();
        }
        Value::Number(n) => {
            require(n.as_i64().is_some_and(|i| i.unsigned_abs() < 1 << 53))?;
            out.push_str(&n.to_string());
        }
        _ => out.push_str(&v.to_string()),
    }
    Ok(())
}
pub fn digest(v: &Value) -> Reply<String> {
    let mut s = String::new();
    encode(&mut s, v)?;
    hex(s.as_bytes())
}
pub fn reference(r: &Value) -> bool {
    let screen = r["pick"]["grid"] == "screening";
    valid(r, "StudyReference")
        && (r["pick"]["variant"] == "screening") == screen
        && ["result_id", "result_sha256", "metrics_sha256"]
            .iter()
            .all(|k| r[*k].is_null() == screen)
}
pub fn metric_unit(k: &str, dim: u64, screen: bool, qc: bool) -> Option<&'static str> {
    if qc {
        return match k {
            "min_normal_mm" | "min_clearance_mm" | "clearance_lower_mm" | "min_required_mm" => {
                Some("mm")
            }
            "unresolved_boxes" => Some("1"),
            _ => None,
        };
    }
    if screen {
        return match k {
            "screening_Q_W" | "screening_Q_cold_W" => Some("W"),
            "screening_dP_A_Pa" | "screening_dP_B_Pa" => Some("Pa"),
            "screening_dP_hot_frac" | "screening_dP_cold_frac" => Some("1"),
            "screening_T_out_hot_K" | "screening_T_out_cold_K" => Some("K"),
            _ => None,
        };
    }
    match k {
        "Q" => Some(if dim == 2 { "W/m" } else { "W" }),
        "T_out_A" | "T_out_B" => Some("K"),
        "dP_A" | "dP_B" => Some("Pa"),
        "energy_imbalance_rel" => Some("1"),
        _ => comparison::h30_unit(k, dim),
    }
}
fn metrics(v: &Value, qc: bool) -> Reply<()> {
    let dim = v["dimension"].as_u64().unwrap_or(0);
    let screen = v["grid"] == "screening";
    let m = v["metrics"].as_object().ok_or(INVALID)?;
    for (k, x) in m {
        require(
            exact(x, "value unit status")
                && x["unit"] == metric_unit(k, dim, screen, qc).ok_or(INVALID)?
                && match x["status"].as_str() {
                    Some("available") => comparison::value(x).is_some(),
                    Some("unsupported" | "insufficient_data" | "invalid") => x["value"].is_null(),
                    _ => false,
                },
        )?;
        if qc {
            let value = if k == "unresolved_boxes" {
                &v["continuous_topology"][k]
            } else {
                &v["wall"][k]
            };
            require(x["value"] == *value)?;
        }
    }
    require(if qc {
        m.len() == 5
    } else {
        screen || comparison::METRICS.iter().all(|k| m.contains_key(*k))
    })
}
pub fn column(c: &Value) -> Reply<()> {
    require(exact(c,"reference integrity kind condition grid variant dimension actual_shape axes_sha256 topology geometry ports inlets policy resources_sha256 formula_version settings_sha256 build_sha256 converged physics_ok applicability_ok eligibility calibration_evidence smoothness_checks metrics reasons"))?;
    let r = &c["reference"];
    let p = &r["pick"];
    let dim = c["dimension"].as_u64().ok_or(INVALID)?;
    require(
        reference(r)
            && c["condition"] == p["condition_id"]
            && c["grid"] == p["grid"]
            && c["variant"] == p["variant"]
            && matches!(dim, 2 | 3)
            && valid(&c["kind"], "quick|parametric|continuous")
            && valid(&c["topology"], "Topo")
            && valid(&c["geometry"], "ReportGeometry")
            && valid(&c["ports"], "ReportPorts")
            && valid(&c["inlets"], "ReportInlets")
            && valid(&c["build_sha256"], "H")
            && valid(&c["settings_sha256"], "H")
            && valid(&c["policy"], "desktop_hx_v1|cfd_smooth")
            && valid(&c["smoothness_checks"], "ReportSmoothness?")
            && c["reasons"]
                .as_array()
                .is_some_and(|rs| rs.iter().all(|x| valid(x, "S"))),
    )?;
    if let Some(s) = c["smoothness_checks"].as_object() {
        require(c["kind"] == "continuous" && !s.is_empty())?;
    }
    for side in ["A", "B"] {
        let inlet = &c["inlets"][side];
        require((inlet["control"] == "mass") == inlet["mass_flow_kg_s"].is_number())?;
    }
    let flags = ["converged", "physics_ok", "applicability_ok"];
    let screen = c["grid"] == "screening";
    if screen {
        require(
            c["kind"] == "quick"
                && c["integrity"] == "screening_verified"
                && c["eligibility"] == "unverified"
                && c["axes_sha256"].is_null()
                && c["actual_shape"].is_null()
                && flags.iter().all(|k| c[*k].is_null()),
        )?;
    } else {
        require(
            c["integrity"] == "result_verified"
                && valid(&c["axes_sha256"], "H")
                && c["actual_shape"]
                    .as_array()
                    .is_some_and(|a| a.len() == dim as usize && a.iter().all(|n| valid(n, "N")))
                && valid(&c["eligibility"], "eligible|unverified|rejected")
                && c["converged"].is_boolean()
                && flags.iter().all(|k| valid(&c[*k], "B?"))
                && (c["eligibility"] != "eligible" || flags.iter().all(|k| c[*k] == true)),
        )?;
    }
    let cal = &c["calibration_evidence"];
    if !screen && c["policy"] == "desktop_hx_v1" {
        require(
            valid(cal, "ReportCalibration")
                && cal["config_sha256"] == r["config_sha256"]
                && cal["resources_sha256"] == c["resources_sha256"]
                && cal["formula_version"] == c["formula_version"]
                && ["A", "B"].iter().all(|&side| {
                    let s = &cal[side];
                    let inlet = &c["inlets"][side];
                    s["fluid"] == inlet["type"]
                        && s["resolved_u_mps"] == inlet["u_mps"]
                        && (s["measured_match"] == true) == s["campaign_record_id"].is_string()
                        && (cal["status"] == "measured") == (s["measured_match"] == true)
                        && (cal["status"] != "measured"
                            || s["reason_count"] == 0
                                && super::facts::measurement_index_available())
                }),
        )?;
    } else {
        require(
            cal.is_null() && c["resources_sha256"].is_null() && c["formula_version"].is_null(),
        )?;
    }
    metrics(c, false)
}
fn qc(v: &Value) -> Reply<()> {
    require(exact(v,"format id thread_id seq origin reference source_sha256 phase_plan_sha256 plan_sha256 qc_sha256 policy_sha256 domain_mm sample coverage state wall continuous_topology distortion openings failures unresolved export_allowed metrics")
        &&v["format"]=="QcFactSet/v1"&&valid(&v["origin"],"inspect_geometry_qc|binding|promotion")&&reference(&v["reference"])
        &&["source_sha256","phase_plan_sha256","plan_sha256","qc_sha256","policy_sha256"].iter().all(|k|valid(&v[*k],"H"))
        &&valid(&v["sample"],"Sample")&&v["sample"]["route"]=="phase_v2"&&valid(&v["wall"],"ReportWall")
        &&valid(&v["continuous_topology"],"ReportTopology")&&valid(&v["distortion"],"ReportDistortion")
        &&valid(&v["domain_mm"],"P[]")&&v["domain_mm"].as_array().is_some_and(|a|a.len()==3)
        &&valid(&v["coverage"],"full_voxel|screening|unresolved")&&valid(&v["state"],"pass|warn|fail|unresolved")&&v["export_allowed"].is_boolean()
        &&["failures","unresolved","openings"].iter().all(|k|v[*k].as_array().is_some_and(|a|a.iter().all(|x|valid(x,if *k=="openings"{"ReportOpening"}else{"Name"})))))?;
    for field in ["failures", "unresolved"] {
        for code in v[field].as_array().ok_or(INVALID)? {
            require(
                code.as_str()
                    .is_some_and(|s| s.bytes().all(|b| b.is_ascii_alphanumeric() || b == b'_')),
            )?;
        }
    }
    if v["export_allowed"] == true {
        require(
            v["continuous_topology"]["certified"] == true
                && matches!(v["state"].as_str(), Some("pass" | "warn"))
                && v["failures"] == json!([])
                && v["unresolved"] == json!([]),
        )?;
    }
    for k in ["worst_xyz_mm", "min_normal_xyz_mm"] {
        require(v["wall"][k].as_array().is_none_or(|a| a.len() == 3))?;
    }
    require(v["wall"]["clearance_pair_mm"].as_array().is_none_or(|a| {
        a.len() == 2 && a.iter().all(|x| x.as_array().is_some_and(|p| p.len() == 3))
    }))?;
    metrics(v, true)
}
fn evidence(row: &Summary, kind: Kind, v: &Value) -> Reply<()> {
    let mut unsigned = v.clone();
    let id = unsigned
        .as_object_mut()
        .ok_or(INVALID)?
        .remove("id")
        .ok_or(INVALID)?;
    require(
        v["thread_id"] == row.id
            && v["seq"] == row.seq + 1
            && id == digest(&unsigned)?
            && study::fits_json(v, 128 * 1024),
    )?;
    if kind == Kind::QcEvidence {
        return qc(v);
    }
    let columns = v["columns"].as_array().ok_or(INVALID)?;
    require(
        exact(v, "format id thread_id seq origin columns comparison")
            && v["format"] == "StudyFactSet/v1"
            && match v["origin"].as_str() {
                Some("compare_study_candidates") => (2..=4).contains(&columns.len()),
                Some("binding" | "promotion" | "get_study_candidate") => columns.len() == 1,
                _ => false,
            },
    )?;
    for c in columns {
        column(c)?;
    }
    let comparison = if columns.len() > 1 {
        comparison::study(columns)?
    } else {
        Value::Null
    };
    require(v["comparison"] == comparison)
}
pub fn record(
    root: &Path,
    row: &mut Summary,
    origin: &str,
    cols: Vec<Value>,
    qc: Option<Value>,
) -> Reply<Value> {
    let (kind, mut set) = if let Some(q) = qc {
        (Kind::QcEvidence, q)
    } else {
        let diff = if cols.len() > 1 {
            comparison::study(&cols)?
        } else {
            Value::Null
        };
        (
            Kind::StudyEvidence,
            json!({"columns":cols,"comparison":diff}),
        )
    };
    set["format"] = json!(if kind == Kind::QcEvidence {
        "QcFactSet/v1"
    } else {
        "StudyFactSet/v1"
    });
    set["origin"] = json!(origin);
    set["seq"] = json!(row.seq + 1);
    set["thread_id"] = json!(row.id);
    set["id"] = json!(digest(&set)?);
    journal::record(root, row, kind, set.clone())?;
    Ok(set)
}
pub async fn rpc(w: &mut Worker, req: Value) -> Reply<Value> {
    study::validate(&req, "HarnessRequest").map_err(|_| INVALID)?;
    let result = study::rpc(
        w,
        &format!("study.{}", req["op"].as_str().ok_or(INVALID)?),
        &req,
    )
    .await?;
    require(result["ok"] == true)?;
    Ok(result["data"].clone())
}
pub async fn read(w: &mut Worker, r: &Value) -> Reply<Value> {
    require(reference(r))?;
    let facts = rpc(
        w,
        json!({"v":1,"op":"report_facts","pick":r["pick"],"expected":r}),
    )
    .await?;
    require(facts["format"] == "StudyFacts/v1" && facts["column"]["reference"] == *r)?;
    column(&facts["column"])?;
    Ok(facts)
}
pub async fn verify(session: &Session, generation: u32, set: &Value) -> Reply<()> {
    let mut w = session.current(generation).await?;
    if let Some(cols) = set["columns"].as_array() {
        for c in cols {
            require(read(&mut w, &c["reference"]).await?["column"] == *c)?;
        }
    } else {
        let fresh = read(&mut w, &set["reference"]).await?;
        let mut summary = set.clone();
        for key in ["id", "seq", "thread_id", "format", "origin"] {
            summary.as_object_mut().ok_or(INVALID)?.remove(key);
        }
        require(fresh["quality"] == summary)?;
    }
    require(study::generation_ok(session, generation))
}
pub fn previous(row: &Summary, seq: &Value, kind: Kind) -> Reply<Value> {
    let e = row
        .events
        .iter()
        .find(|e| e.kind == kind && *seq == e.seq)
        .ok_or(INVALID)?;
    journal::data(e)
}
fn used(v: &Value, id: &Value) -> bool {
    v["request_id"] == *id
        || v["point_requests"]
            .as_array()
            .is_some_and(|a| a.contains(id))
}
pub fn check_legacy_collision(row: &Summary, kind: Kind, v: &Value) -> Reply<()> {
    for e in &row.events {
        if matches!(e.kind, Kind::StudyApproved | Kind::StudyBinding) {
            let old = journal::data(e)?;
            require(!used(v, &old["request_id"]))?;
            if e.kind == Kind::StudyBinding {
                require(
                    v["job_id"] != old["job_id"]
                        && (kind != Kind::Evidence
                            || !v["runs"]
                                .as_array()
                                .is_some_and(|a| a.iter().any(|r| r["job_id"] == old["job_id"]))),
                )?;
            }
        }
    }
    Ok(())
}
pub fn validate(row: &Summary, kind: Kind, v: &Value) -> Reply<()> {
    match kind {
        Kind::StudyEvidence | Kind::QcEvidence => evidence(row, kind, v),
        Kind::CompactionV2 => super::compaction::validate_v2(row, row.seq + 1, v).map(|_| ()),
        Kind::StudyProposal => super::study_tools::validate_proposal(row, v),
        Kind::StudyApproved => {
            let p = previous(row, &v["proposal_seq"], Kind::StudyProposal)?;
            require(
                valid(v, "StudyApproval")
                    && v["automatic"] == false
                    && v["proposal_seq"] == row.seq
                    && p["study_proposal_hash"] == v["study_proposal_hash"]
                    && p["task_sha256"] == v["task_sha256"],
            )?;
            for e in &row.events {
                if matches!(
                    e.kind,
                    Kind::StudyApproved | Kind::Approved | Kind::Binding | Kind::Sweep
                ) {
                    let old = journal::data(e)?;
                    require(
                        !used(&old, &v["request_id"])
                            && (e.kind != Kind::StudyApproved
                                || old["proposal_seq"] != v["proposal_seq"]),
                    )?;
                }
            }
            Ok(())
        }
        Kind::StudyBinding => {
            let a = previous(row, &v["approval_seq"], Kind::StudyApproved)?;
            let p = previous(row, &a["proposal_seq"], Kind::StudyProposal)?;
            let temp = v["kind"] == "preview";
            require(
                valid(v, "StudyBinding")
                    && v["study_id"].is_null() == temp
                    && v["attempt_id"].is_null() == temp
                    && v["kind"] == p["kind"]
                    && ["request_id", "study_proposal_hash", "task_sha256"]
                        .iter()
                        .all(|k| v[*k] == a[*k]),
            )?;
            for e in &row.events {
                if matches!(e.kind, Kind::Binding | Kind::StudyBinding | Kind::Evidence) {
                    let old = journal::data(e)?;
                    require(
                        (temp
                            || e.kind != Kind::StudyBinding
                            || old["study_id"] != v["study_id"]
                            || old["attempt_id"] != v["attempt_id"])
                            && old["job_id"] != v["job_id"]
                            && old["request_id"] != v["request_id"]
                            && !old["runs"]
                                .as_array()
                                .is_some_and(|a| a.iter().any(|r| r["job_id"] == v["job_id"])),
                    )?;
                }
            }
            Ok(())
        }
        _ => Err(INVALID.into()),
    }
}
