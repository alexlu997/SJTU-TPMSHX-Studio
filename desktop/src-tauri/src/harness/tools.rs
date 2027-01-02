use super::{
    facts::{self, Reference},
    openai::Call,
    proposal::{self, Proposal, Proposed},
    sweep::{self, SweepInput, SweepProposal},
};
use crate::engine::{Reply, Worker};
use serde::Deserialize;
use serde_json::{json, Value};
const DENY: &str = "工具请求未获许可，请检查参数或手动确认";
pub const NAMES: [&str; 17] = [
    "list_presets",
    "propose_case",
    "propose_sweep",
    "submit_run",
    "get_run_result",
    "compare_runs",
    "explain_diagnostics",
    "resume_run",
    "list_studies",
    "get_study_summary",
    "get_study_candidate",
    "compare_study_candidates",
    "inspect_geometry_qc",
    "propose_quick_design",
    "propose_study_optimization",
    "propose_fine_verify",
    "propose_ntop_preview",
];
pub fn schemas(responses: bool) -> Vec<Value> {
    NAMES.iter().map(|&name| {
        let number = json!({"type":"integer"});
        let change_schema = json!({
            "type":"object",
            "properties":{"field":{"type":"string","enum":proposal::FIELDS},"quote":{"type":"string"}},
            "required":["field","quote"],"additionalProperties":false
        });
        let pick=json!({"type":"string","enum":["pick1","pick2","pick3","pick4"]});
        let base=json!({"type":"string","enum":["study1","study2","study3","study4"]});
        let changes=json!({"type":"array","maxItems":12,"items":{"type":"object","additionalProperties":false,
            "properties":{"field":{"type":"string","enum":super::instruction::STUDY_FIELDS},
            "quote":{"type":"string","maxLength":96},"condition":{"type":"string"},"side":{"type":"string","enum":["A","B"]}},
            "required":["field","quote"]}});
        let (description, properties, required): (&str, Value, Vec<&str>) = match name {
            "list_studies"=>("仅列出本轮选择的研究别名",json!({}),vec![]),
            "get_study_summary"=>("读取所选研究的类别和记录数。伴随研究仅核对已封存的官方基线和候选，代理步不能作为指标引用",json!({"study_alias":base}),vec!["study_alias"]),
            "get_study_candidate"|"inspect_geometry_qc"=>("读取一个已选候选或其已有几何核查，不执行计算",json!({"pick_alias":pick}),vec!["pick_alias"]),
            "compare_study_candidates"=>("按选择顺序分组核对候选，仅同组可比较",json!({"pick_aliases":{"type":"array","items":pick,"minItems":2,"maxItems":4,"uniqueItems":true}}),vec!["pick_aliases"]),
            "propose_quick_design"=>("以已选快速选型研究为基准，仅提案，quote 为本轮完整赋值原话",json!({"base_alias":base,"changes":changes}),vec!["base_alias","changes"]),
            "propose_study_optimization"=>("仅提议与所选研究同类的优化，逐项引用本轮原话。伴随优化仅可沿用整份原任务，changes 为空，须单独人工批准",json!({"base_alias":base,"mode":{"type":"string","enum":["continuous","parametric","adjoint"]},"changes":changes}),vec!["base_alias","mode","changes"]),
            "propose_fine_verify"|"propose_ntop_preview"=>("仅提案，单行精网格复核或离线 phase_v2 预览。quote 为本轮完整赋值原话",json!({"pick_alias":pick,"changes":changes}),vec!["pick_alias","changes"]),
            "list_presets" => ("列出本机四个预设", json!({}), vec![]),
            "propose_case" => (
                "按预设提出单个算例。quote 只能填写本轮原文中的数值和单位（℃、K、m/s、kg/s、kPa、MPa、Pa、mm）或工质和拓扑原词，不能填入预设默认值。",
                json!({
                    "preset":{"type":"string","enum":["air-2d","air-3d","shanghai-2d","shanghai-3d"]},
                    "changes":{"type":"array","items":change_schema}
                }),
                vec!["preset", "changes"],
            ),
            "propose_sweep" => (
                "提出 1D 单变量参数扫描计划（2–8 点，强制人工审批）。base_kind 为 preset 时填 preset，为 run 时填本次 selected_runs 中的已完成编号 base_run；mode 为 values 时填 quotes，为 linspace 时填 start_quote、end_quote 以及 count 或 step_quote；所有数值、单位、点数须来自本条用户原话。",
                json!({
                    "base_kind":{"type":"string","enum":["preset","run"]},
                    "preset":{"type":"string","enum":["air-2d","air-3d","shanghai-2d","shanghai-3d"]},
                    "base_run":{"type":"integer"},
                    "base_changes":{"type":"array","items":change_schema},
                    "parameter":{"type":"string","enum":proposal::FIELDS},
                    "mode":{"type":"string","enum":["values","linspace"]},
                    "quotes":{"type":"array","items":{"type":"string"},"minItems":2,"maxItems":8},
                    "start_quote":{"type":"string"},
                    "end_quote":{"type":"string"},
                    "count":{"type":"integer","minimum":2,"maximum":8},
                    "step_quote":{"type":"string"}
                }),
                vec!["base_kind", "parameter", "mode"],
            ),
            "submit_run" => ("请求提交当前单算例提案。仅宿主可批准，不能传入配置或授权。", json!({"proposal_hash":{"type":"string"}}), vec!["proposal_hash"]),
            "compare_runs" => ("按选择顺序对比 2–4 条记录，第一条为基准", json!({"numbers":{"type":"array","items":number,"minItems":2,"maxItems":4,"uniqueItems":true}}), vec!["numbers"]),
            "resume_run" => ("请求继续用户选中的暂停记录，须确认", json!({"number":number}), vec!["number"]),
            "explain_diagnostics" => ("读取指定记录的核查原因", json!({"number":number}), vec!["number"]),
            _ => ("读取用户选定的已完成记录", json!({"number":number}), vec!["number"]),
        };
        let mut function = json!({
            "name":name,"description":description,
            "parameters":{"type":"object","properties":properties,"required":required,"additionalProperties":false}
        });
        if responses {
            function["type"] = json!("function");
            if name == "propose_sweep" || super::study_tools::is_study(name) {
                function["strict"] = json!(false);
            }
            function
        } else {
            json!({"type":"function","function":function})
        }
    }).collect()
}
#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct One {
    number: u64,
}
#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Selection {
    numbers: Vec<u64>,
}
fn selected(refs: &[Reference], n: u64) -> Reply<&Reference> {
    refs.iter()
        .find(|r| r.number == n)
        .ok_or_else(|| facts::INVALID.into())
}
pub enum Outcome {
    Read(Value),
    Evidence(Vec<Reference>),
    Card(Proposal),
    SweepCard(SweepProposal),
    Submit,
}
pub async fn execute(
    w: &mut Worker,
    c: &Call,
    question: &str,
    refs: &[Reference],
    pending: Option<&Proposal>,
) -> Reply<Outcome> {
    let args = c.args.clone();
    match c.name.as_str() {
        "list_presets" if args == json!({}) => {
            let cases: Vec<_> = w
                .cases
                .iter()
                .map(|p| {
                    json!({
                        "id":p["id"], "label":p["label"],
                        "fluid_A":p["config"]["fluid_A"]["type"],
                        "fluid_B":p["config"]["fluid_B"]["type"]
                    })
                })
                .collect();
            Ok(Outcome::Read(json!(cases)))
        }
        "propose_case" => {
            let p = serde_json::from_value::<Proposed>(args).map_err(|_| DENY)?;
            Ok(Outcome::Card(Proposal::create(w, p, question).await?))
        }
        "propose_sweep" => {
            let s = serde_json::from_value::<SweepInput>(args).map_err(|_| DENY)?;
            Ok(Outcome::SweepCard(
                sweep::propose(w, s, question, refs).await?,
            ))
        }
        "submit_run"
            if pending.is_some_and(|p| args == json!({"proposal_hash":p.proposal_hash})) =>
        {
            Ok(Outcome::Submit)
        }
        "get_run_result" | "explain_diagnostics" | "resume_run" => {
            let n = serde_json::from_value::<One>(args)
                .map_err(|_| DENY)?
                .number;
            let r = selected(refs, n)?;
            if c.name == "resume_run" {
                return Ok(Outcome::Card(Proposal::resume(w, r).await?));
            }
            Ok(Outcome::Evidence(vec![r.clone()]))
        }
        "compare_runs" => {
            let args = serde_json::from_value::<Selection>(args).map_err(|_| DENY)?;
            let picked = args
                .numbers
                .into_iter()
                .map(|n| selected(refs, n).cloned())
                .collect::<Reply<Vec<_>>>()?;
            super::document::check_refs(&picked, 2)?;
            Ok(Outcome::Evidence(picked))
        }
        _ => Err(DENY.into()),
    }
}
