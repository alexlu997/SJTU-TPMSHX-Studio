//! Resolve aliases only against the explicit selection of this user turn.
use super::{
    events::Kind, instruction::Instruction, journal::Summary, openai::Call, study_report as facts,
};
use crate::{
    engine::{Reply, Worker},
    study,
};
use facts::{digest, exact, require, valid};
use serde_json::{json, Value};
const DENY: &str = "研究引用或参数与本轮选择不符，请手动核对";

pub fn validate_scope(studies: &[Value], picks: &[Value]) -> Reply<()> {
    for (refs, check) in [(studies, false), (picks, true)] {
        require(
            refs.len() <= 4
                && refs.iter().enumerate().all(|(i, r)| {
                    !refs[..i].contains(r)
                        && if check {
                            facts::reference(r)
                        } else {
                            valid(r, "Ref")
                        }
                }),
        )?;
    }
    Ok(())
}
fn resolve<'a>(alias: &Value, refs: &'a [Value], prefix: &str) -> Reply<&'a Value> {
    refs.iter()
        .enumerate()
        .find(|(i, _)| *alias == format!("{prefix}{}", i + 1))
        .map(|(_, v)| v)
        .ok_or_else(|| DENY.into())
}
pub fn is_study(name: &str) -> bool {
    super::tools::NAMES[8..].contains(&name)
}
pub enum ResultData {
    Summary(Value),
    Evidence(Vec<Value>, Option<Value>),
    Proposal(Value),
}
fn label(kind: &str) -> Reply<&'static str> {
    match kind {
        "quick" => Ok("快速选型"),
        "continuous" => Ok("连续优化"),
        "adjoint" => Ok("伴随优化"),
        "parametric" => Ok("参数化优化"),
        "quick_verify" | "fine" => Ok("精网格复核"),
        "preview" => Ok("离线预览"),
        _ => Err(DENY.into()),
    }
}
// The two release notes contain documentation paths. The task digest binds the
// complete Worker input. The proposal hash binds the path-free projection.
const NU_CONFIGS: [&str; 2] = ["/base/config/sco2_nu", "/template_config/sco2_nu"];
fn task_projection(task: &Value) -> Reply<Value> {
    let mut redacted = task.clone();
    for path in NU_CONFIGS {
        if let Some(o) = redacted.pointer_mut(path).and_then(Value::as_object_mut) {
            o.remove("source");
            o.remove("applicability");
        }
    }
    require(executable(&redacted)? == *task)?;
    Ok(redacted)
}
pub fn executable(projection: &Value) -> Reply<Value> {
    for path in ["/base/config", "/template_config"] {
        if let Some(c) = projection.pointer(path) {
            require(
                valid(c, "ReportConfig")
                    && c["flags"]["desktop_hx_v1"] == true
                    && c["extrap"]["allow"] == true,
            )?;
        }
    }
    let mut task = projection.clone();
    for path in NU_CONFIGS {
        if let Some(o) = task.pointer_mut(path) {
            let resource: Value = serde_json::from_str(include_str!(
                "../../../../src/tm1/model_configs/sco2_effective_nu.json"
            ))
            .map_err(|_| DENY)?;
            require(
                o.is_object() && o.get("source").is_none() && o.get("applicability").is_none(),
            )?;
            for k in ["source", "applicability"] {
                o[k] = resource[k].clone();
            }
            require(*o == resource)?;
        }
    }
    Ok(task)
}
pub fn allowed(task: &Value) -> bool {
    let kind = task["kind"].as_str().unwrap_or("");
    label(kind).is_ok() && study::validate(&json!({"v":1,"op":"submit","request_id":"10000000-1111-4111-8111-111111111111","task":task}),"Request").is_ok()
        && (kind!="adjoint"||adjoint_cost(task).is_ok())
        && (kind!="preview"||task["sample"]["route"]=="phase_v2"&&task["source"]["kind"]=="candidate")
        && (kind!="quick"||task["desktop_hx_v1"]==true&&task["based_on_sha256"].is_null())
        && (task.get("base").is_none()||task["base"]["config"]["flags"]["desktop_hx_v1"]==true)
}
fn adjoint_cost(task: &Value) -> Reply<Value> {
    let cfg = &task["base"]["config"];
    let spec = &task["field_spec"];
    let opts = &task["adjoint"];
    let steps = opts["steps"].as_u64().ok_or(DENY)?;
    let evaluations = opts["max_evaluations"].as_u64().ok_or(DENY)?;
    let axes = ["x", "y", "z"];
    let grid = json!(axes.map(|axis| &cfg["solver"][format!("N{axis}")]));
    let controls = json!(axes.map(|axis| &spec[format!("n_ctrl_{axis}")]));
    let dim = facts::adjoint_dimension(&controls, &grid)?;
    require(
        (1..=20).contains(&steps)
            && steps < evaluations
            && evaluations <= 128
            && spec["symmetric_y"] == false
            && spec["spline_order"] == 1
            && cfg["geometry"]["tpms"] == task["topology"]
            && cfg["geometry"]
                .get("delta_levelset")
                .is_none_or(|v| v.as_f64() == Some(0.))
            && opts["pressure_factor"]
                .as_array()
                .is_some_and(|v| v.iter().all(|x| x.as_f64().is_some_and(|x| x >= 1.)))
            && opts["filter_radius_m"]
                .as_array()
                .is_some_and(|v| v.iter().all(|x| valid(x, "P")))
            && opts["smooth_weight"].as_f64().is_some_and(|x| x >= 0.),
    )?;
    Ok(
        json!({"evaluations":evaluations,"steps":steps,"grid":grid,"control_dim":dim,
        "solves_bound":4*evaluations+2,"official_recomputes":2,"qc":opts["qc"]}),
    )
}
pub(super) async fn basis(w: &mut Worker, r: &Value) -> Reply<Value> {
    let b = facts::rpc(w, json!({"op":"report_basis","v":1,"ref":r})).await?;
    require(
        b["ref"] == *r
            && valid(&b["count"], "I")
            && valid(
                &b["original"]["kind"],
                "quick|parametric|continuous|adjoint",
            ),
    )?;
    if b["original"]["kind"] == "adjoint" {
        let a = &b["adjoint"];
        let refs = a["references"].as_array().ok_or(DENY)?;
        require(
            a["format"] == "optimization_adjoint_v1"
                && valid(&a["states"], "AdjointStates")
                && a["cost"] == adjoint_cost(&b["original"])?
                && b["count"] == refs.len()
                && matches!(refs.len(), 0 | 2)
                && refs.iter().enumerate().all(|(i, x)| {
                    facts::reference(x)
                        && x["pick"]["key"]["ref"] == *r
                        && x["pick"]["key"]["index"] == i
                }),
        )?;
    }
    Ok(b)
}
pub async fn plan(w: &mut Worker, task: &Value) -> Reply<Value> {
    require(allowed(task))?;
    let p = facts::rpc(w, json!({"v":1,"op":"report_plan","task":task})).await?;
    require(
        p["task_sha256"] == digest(task)?
            && valid(&p["threads"], "N")
            && ["compute_sha256", "resources_sha256", "engine_sha256"]
                .iter()
                .all(|k| valid(&p[*k], "H")),
    )?;
    Ok(p)
}
pub(super) fn check_plan(p: &Value, task: &Value, info: &Value) -> Reply<()> {
    require(
        [
            "compute_sha256",
            "resources_sha256",
            "engine_sha256",
            "task_sha256",
        ]
        .iter()
        .all(|k| info[*k] == p[*k])
            && p["task_sha256"] == digest(task)?
            && p["cost"] == cost(task, &info["threads"])?,
    )
}
fn pick_template(kind: &str, pick: &Value, revision: &Value) -> Reply<Value> {
    match kind {
        "preview" => Ok(
            json!({"kind":"preview","source":{"kind":"candidate","pick":pick},"sample":{"route":"phase_v2","sampling":"boundaries"}}),
        ),
        "quick_verify" => {
            Ok(json!({"kind":"quick_verify","key":pick["key"],"coarse_grid":null,"fine_grid":null}))
        }
        "fine" => Ok(
            json!({"kind":"fine","key":pick["key"],"recommendation_revision":revision,"fine_grid":null}),
        ),
        _ => Err(DENY.into()),
    }
}
pub(super) fn optimization_basis(b: &Value, args: &Value) -> Reply<()> {
    require(
        b["read_only"] == false
            && valid(&args["mode"], "continuous|parametric|adjoint")
            && args["mode"] == b["original"]["kind"]
            && (args["mode"] != "adjoint" || args["changes"] == json!([])),
    )
}
pub async fn execute(
    w: &mut Worker,
    c: &Call,
    row: &Summary,
    text: &str,
    studies: &[Value],
    picks: &[Value],
) -> Reply<ResultData> {
    validate_scope(studies, picks)?;
    let a = &c.args;
    let name = c.name.as_str();
    let (source, alias, mut task) = match name {
        "list_studies" if exact(a, "") => {
            return Ok(ResultData::Summary(json!((1..=studies.len())
                .map(|i| format!("study{i}"))
                .collect::<Vec<_>>())))
        }
        "get_study_summary" if exact(a, "study_alias") => {
            let b = basis(w, resolve(&a["study_alias"], studies, "study")?).await?;
            if b["original"]["kind"] == "adjoint" {
                let mut cols = Vec::new();
                for r in b["adjoint"]["references"].as_array().ok_or(DENY)? {
                    cols.push(facts::read(w, r).await?["column"].clone());
                }
                return Ok(if cols.is_empty() {
                    ResultData::Summary(
                        json!({"kind":"adjoint","count":0,"revision":b["ref"]["revision"],
                        "states":b["adjoint"]["states"],"read_only":b["read_only"]}),
                    )
                } else {
                    ResultData::Evidence(cols, None)
                });
            }
            return Ok(ResultData::Summary(
                json!({"kind":b["original"]["kind"],"count":b["count"],"read_only":b["read_only"]}),
            ));
        }
        "get_study_candidate" | "inspect_geometry_qc" if exact(a, "pick_alias") => {
            let v = facts::read(w, resolve(&a["pick_alias"], picks, "pick")?).await?;
            // The adjoint archive has its own QC verdict. It grants no preview or export.
            if name == "inspect_geometry_qc" && v["column"]["kind"] != "adjoint" {
                return Ok(if v["quality"].is_null() {
                    ResultData::Summary(json!({"state":"not_checked"}))
                } else {
                    ResultData::Evidence(vec![], Some(v["quality"].clone()))
                });
            }
            return Ok(ResultData::Evidence(vec![v["column"].clone()], None));
        }
        "compare_study_candidates" if exact(a, "pick_aliases") => {
            let aliases = a["pick_aliases"]
                .as_array()
                .filter(|s| (2..=4).contains(&s.len()))
                .ok_or(DENY)?;
            let mut columns = vec![];
            for (i, x) in aliases.iter().enumerate() {
                require(!aliases[..i].contains(x))?;
                columns.push(facts::read(w, resolve(x, picks, "pick")?).await?["column"].clone());
            }
            return Ok(ResultData::Evidence(columns, None));
        }
        "propose_quick_design" | "propose_study_optimization" => {
            let quick = name == "propose_quick_design";
            require(exact(
                a,
                if quick {
                    "base_alias changes"
                } else {
                    "base_alias mode changes"
                },
            ))?;
            let r = resolve(&a["base_alias"], studies, "study")?;
            let b = basis(w, r).await?;
            let mut task = b["original"].clone();
            if quick {
                require(b["read_only"] == false && task["kind"] == "quick")?;
                task["based_on_sha256"] = Value::Null;
            } else {
                optimization_basis(&b, a)?;
            }
            (r, &a["base_alias"], task)
        }
        "propose_fine_verify" | "propose_ntop_preview" if exact(a, "pick_alias changes") => {
            let r = resolve(&a["pick_alias"], picks, "pick")?;
            let v = facts::read(w, r).await?;
            require(v["column"]["kind"] != "adjoint")?;
            let pick = &r["pick"];
            let kind = if name == "propose_ntop_preview" {
                require(v["column"]["dimension"] == 3)?;
                "preview"
            } else {
                require(v["verify"] == true && pick["grid"] != "fine")?;
                if v["column"]["kind"] == "quick" {
                    "quick_verify"
                } else {
                    "fine"
                }
            };
            let task = pick_template(kind, pick, &v["recommendation_revision"])?;
            (r, &a["pick_alias"], task)
        }
        _ => return Err(DENY.into()),
    };
    let base = digest(&task)?;
    let kind = task["kind"].as_str().ok_or(DENY)?.to_owned();
    let grounding = Instruction::study(
        text,
        label(&kind)?,
        alias.as_str().ok_or(DENY)?,
        &a["changes"],
        &mut task,
    )?;
    let info = plan(w, &task).await?;
    let user = row
        .events
        .iter()
        .rev()
        .find(|e| e.kind == Kind::User)
        .ok_or(DENY)?;
    let mut p = json!({"format":"StudyProposal/v1","thread_id":row.id,"user_seq":user.seq,
        "user_sha256":facts::hex(text.as_bytes())?,"source_refs":[source],"base_sha256":base,
        "kind":kind,"task":task_projection(&task)?,"task_sha256":info["task_sha256"],"grounding":grounding,
        "compute_sha256":info["compute_sha256"],"engine_sha256":info["engine_sha256"],"resources_sha256":info["resources_sha256"],
        "cost":cost(&task,&info["threads"])?,"warnings":["未列出的参数沿用所选研究，请逐项核对。"]});
    p["study_proposal_hash"] = json!(digest(&p)?);
    Ok(ResultData::Proposal(p))
}
pub(super) fn cost(task: &Value, threads: &Value) -> Reply<Value> {
    if task["kind"] == "adjoint" {
        let mut c = adjoint_cost(task)?;
        c["threads"] = threads.clone();
        return Ok(c);
    }
    let s = &task["search"];
    let evaluations = if s.is_object() {
        s["n_init"]
            .as_u64()
            .zip(s["n_iter"].as_u64())
            .and_then(|(i, n)| s["q_batch"].as_u64()?.checked_mul(n)?.checked_add(i))
    } else {
        None
    };
    Ok(json!({"threads":threads,"evaluations":evaluations}))
}
pub fn validate_proposal(row: &Summary, p: &Value) -> Reply<()> {
    let input = executable(&p["task"])?;
    require(exact(p,"format thread_id user_seq user_sha256 source_refs base_sha256 kind task task_sha256 grounding compute_sha256 engine_sha256 resources_sha256 cost warnings study_proposal_hash")
        &&p["format"]=="StudyProposal/v1"&&p["thread_id"]==row.id&&p["kind"]==p["task"]["kind"]&&allowed(&input)
        &&["base_sha256","compute_sha256","engine_sha256","resources_sha256"].iter().all(|k|valid(&p[*k],"H"))
        &&valid(&p["cost"]["threads"],"N")&&p["cost"]==cost(&input,&p["cost"]["threads"])?
        &&(p["kind"]!="adjoint" || p["grounding"]==json!([]) && p["base_sha256"]==p["task_sha256"])
        &&p["warnings"]==json!(["未列出的参数沿用所选研究，请逐项核对。"])
        &&p["source_refs"].as_array().is_some_and(|a|a.len()==1))?;
    let u = facts::previous(row, &p["user_seq"], Kind::User)?;
    let text = u["text"].as_str().ok_or(DENY)?;
    let source = &p["source_refs"][0];
    let kind = p["kind"].as_str().ok_or(DENY)?;
    let prefix = if matches!(kind, "fine" | "quick_verify" | "preview") {
        require(
            facts::reference(source)
                && if kind == "preview" {
                    p["task"]["source"]["pick"] == source["pick"]
                } else {
                    p["task"]["key"] == source["pick"]["key"]
                },
        )?;
        "pick"
    } else {
        require(valid(source, "Ref"))?;
        "study"
    };
    let mut changes = vec![];
    for item in p["grounding"].as_array().ok_or(DENY)? {
        changes.push(json!({"field":item["field"],"quote":item["quote"],"side":item["side"],"condition":item["condition"]}));
    }
    let base = if prefix == "pick" {
        let task = pick_template(kind, &source["pick"], &p["task"]["recommendation_revision"])?;
        require(digest(&task)? == p["base_sha256"])?;
        task
    } else {
        p["task"].clone()
    };
    let label = label(kind)?;
    require((1..=4).any(|i| {
        let mut task = base.clone();
        Instruction::study(
            text,
            label,
            &format!("{prefix}{i}"),
            &json!(changes),
            &mut task,
        )
        .is_ok_and(|g| g == p["grounding"] && task == p["task"])
    }))?;
    let mut unsigned = p.clone();
    unsigned
        .as_object_mut()
        .ok_or(DENY)?
        .remove("study_proposal_hash");
    require(
        p["study_proposal_hash"] == digest(&unsigned)?
            && p["task_sha256"] == digest(&input)?
            && p["user_sha256"] == facts::hex(text.as_bytes())?
            && row
                .events
                .iter()
                .filter(|e| e.seq > p["user_seq"].as_u64().unwrap_or(0))
                .all(|e| !matches!(e.kind, Kind::User | Kind::StudyProposal)),
    )
}
pub fn projection(set: &Value, aliases: Vec<String>) -> Value {
    if set["format"] == "QcFactSet/v1" {
        return json!({"alias":aliases[0],"state":set["state"],"coverage":set["coverage"],"metrics":set["metrics"],"certified":set["wall"]["certified"],"failures":set["failures"],"unresolved":set["unresolved"]});
    }
    let mut columns = Vec::new();
    for (c, alias) in set["columns"].as_array().into_iter().flatten().zip(aliases) {
        let mut col = json!({
            "alias":alias,"kind":c["kind"],"grid":c["grid"],"variant":c["variant"],"dimension":c["dimension"],
            "actual_shape":c["actual_shape"],"topology":c["topology"],"geometry":c["geometry"],"inlets":c["inlets"],
            "eligibility":c["eligibility"],"calibration":c["calibration_evidence"]["status"],"metrics":c["metrics"]
        });
        if c["kind"] == "adjoint" {
            let a = &c["adjoint"];
            col["revision"] = c["reference"]["pick"]["key"]["ref"]["revision"].clone();
            col["reasons"] = c["reasons"].clone();
            for k in [
                "role",
                "source",
                "source_step",
                "control_shape",
                "control_ranges_mm",
                "sampled_ranges_mm",
                "states",
                "comparison",
                "design_reasons",
                "calibration_warnings",
                "qc_warnings",
                "qc_failures",
                "qc_unresolved",
                "trace",
            ] {
                col[k] = a[k].clone();
            }
        }
        columns.push(col);
    }
    json!({"columns":columns,"comparison":set["comparison"]})
}
