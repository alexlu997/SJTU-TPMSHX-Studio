use super::{
    facts::{self, Reference},
    openai::Call,
    proposal::{self, Proposal, Proposed},
};
use crate::engine::{Reply, Worker};
use serde::Deserialize;
use serde_json::{json, Value};
const DENY: &str = "工具请求未获许可，请检查参数或手动确认";
pub const NAMES: [&str; 7] = [
    "list_presets",
    "propose_case",
    "submit_run",
    "get_run_result",
    "compare_runs",
    "explain_diagnostics",
    "resume_run",
];
pub fn schemas(responses: bool) -> Vec<Value> {
    NAMES.iter().map(|&name| {
        let number = json!({"type":"integer"});
        let (description,properties)=match name{
            "list_presets"=>("列出本机四个预设",json!({})),
            "propose_case" => (
                "按预设提出算例。quote 只能填写本轮原文中的数值和单位（℃、K、m/s、kg/s、kPa、MPa、Pa、mm）或工质和拓扑原词，不能填入预设默认值。",
                json!({
                    "preset":{"type":"string","enum":["air-2d","air-3d","shanghai-2d","shanghai-3d"]},
                    "changes":{"type":"array","items":{
                        "type":"object",
                        "properties":{"field":{"type":"string","enum":proposal::FIELDS},"quote":{"type":"string"}},
                        "required":["field","quote"],"additionalProperties":false
                    }}
                })
            ),
            "submit_run"=>("请求提交当前提案。仅宿主可批准，不能传入配置或授权。",json!({"proposal_hash":{"type":"string"}})),
            "compare_runs"=>("对比两条已选择的记录",json!({"number":number,"other":number})),
            "resume_run"=>("请求继续用户选中的暂停记录，须确认",json!({"number":number})),
            "explain_diagnostics"=>("读取指定记录的核查原因",json!({"number":number})),
            _=>("读取用户选定的已完成记录",json!({"number":number}))
        };
        let required:Vec<_>=properties.as_object().unwrap().keys().collect();
        let mut function=json!({
            "name":name,"description":description,
            "parameters":{"type":"object","properties":properties,"required":required,"additionalProperties":false}
        });
        if responses {
            function["type"]=json!("function");
            function
        }else{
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
struct Two {
    number: u64,
    other: u64,
}
fn selected(refs: &[Reference], n: u64) -> Reply<&Reference> {
    refs.iter()
        .find(|r| r.number == n)
        .ok_or_else(|| facts::INVALID.into())
}
pub enum Outcome {
    Read(Value),
    Card(Proposal),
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
            let facts = r.read(w).await?;
            let mut out = facts::projection(&facts);
            if c.name == "explain_diagnostics" {
                out["diagnostic_count"] = json!(facts["diagnostics"].as_array().map(Vec::len));
            }
            Ok(Outcome::Read(out))
        }
        "compare_runs" => {
            let pair = serde_json::from_value::<Two>(args).map_err(|_| DENY)?;
            let a = selected(refs, pair.number)?;
            let b = selected(refs, pair.other)?;
            Ok(Outcome::Read(facts::compare(
                &a.read(w).await?,
                &b.read(w).await?,
            )?))
        }
        _ => Err(DENY.into()),
    }
}
