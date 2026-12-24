use super::{Message, Turn};
use crate::harness::{
    context,
    events::Kind,
    journal,
    policy::{self, Gate},
    profile::{Protocol, Settings},
    provider::{self, Fake},
    submission,
    transport::{status, Abort},
    vault::Secret,
};
use crate::{
    engine::Worker,
    workspace::{paths, uuid},
    Session,
};
use serde_json::{json, Value};
use std::sync::Arc;

const KEY: &str = "sk-test-sentinel-12345678";
const PRIVATE: &str = "thinking-test-绝不落盘-🙂";
const QUESTION: &str = "用上海 2D 计算，149 ℃ 的空气以 22 m/s、27 ℃ 的水";
fn args() -> Value {
    json!({"preset":"shanghai-2d","changes":[{"field":"a_temperature","quote":"149 ℃"},{"field":"a_velocity","quote":"22 m/s"},{"field":"b_temperature","quote":"27 ℃"}]})
}
fn chat(v: Value, finish: Value) -> String {
    format!(
        "data: {}\r\n\r\n",
        json!({"id":"abc","choices":[{"index":0,"delta":v,"finish_reason":finish}]})
    )
}
fn tool(name: &str, params: &str) -> String {
    let (a, b) = params.split_at(1);
    chat(
        json!({"reasoning_content":PRIVATE,"tool_calls":[{"id":"call-1","index":0,"type":"function","function":{"name":name,"arguments":a}}]}),
        Value::Null,
    ) + &chat(
        json!({"tool_calls":[{"index":0,"id":"","function":{"name":"","arguments":b}}]}),
        json!("tool_calls"),
    ) + "data: [DONE]\n\n"
}
fn service() -> crate::harness::profile::Entry {
    let mut entry = Settings::load(&paths().v1)
        .unwrap()
        .find("deepseek")
        .unwrap()
        .clone();
    entry.service.model = "deepseek-reasoner".into();
    entry
}
fn secret() -> Secret {
    Secret::input(KEY.into()).unwrap()
}
#[test]
fn completion_and_thinking() {
    let s = service().service;
    let token = Abort::new();
    let net = Fake::new(vec![
        tool("list_presets", "{}"),
        chat(json!({"content":"回答中文问题"}), json!("stop")) + "data: [DONE]\n\n",
    ]);
    let mut input = vec![];
    let mut emit = String::new();
    let a = provider::turn(&net, &s, &secret(), &token, &input, &mut |s| {
        emit.push_str(s)
    })
    .unwrap();
    a.follow(&mut input, &s, &json!([])).unwrap();
    assert_eq!(input[0]["reasoning_content"], PRIVATE);
    let b = provider::turn(&net, &s, &secret(), &token, &input, &mut |s| {
        emit.push_str(s)
    })
    .unwrap();
    assert_eq!(emit, "回答中文问题");
    assert_eq!(b.text, emit);
    let log = net.1.lock().unwrap();
    assert_eq!(log[1]["messages"][0]["reasoning_content"], PRIVATE);
    for request in &*log {
        assert_eq!(request["tools"].as_array().unwrap().len(), 7);
        for k in [
            "temperature",
            "top_p",
            "presence_penalty",
            "frequency_penalty",
        ] {
            assert!(request.get(k).is_none())
        }
    }
    let mut other = Settings::load(&paths().v1)
        .unwrap()
        .find("openai")
        .unwrap()
        .service
        .clone();
    other.model = "gpt-4o".into();
    let a = provider::turn(
        &Fake::new(vec![tool("list_presets", "{}")]),
        &other,
        &secret(),
        &token,
        &[],
        &mut |_| {},
    )
    .unwrap();
    assert!(a.replay[0].get("reasoning_content").is_none())
}
#[test]
fn bad_chat() {
    let s = service().service;
    for bad in [
        tool("list_presets", "{}").replace(r#""id":"""#, r#""id":"conflict""#),
        tool("list_presets", "{}").replace(r#""name":"""#, r#""name":"conflict""#),
        tool("propose_case", r#"{"field":1,"field":2}"#),
        chat(json!({"content":"半句"}), Value::Null) + "data: [DONE]\n\n",
        chat(json!({"content":"半句"}), json!("stop")),
        chat(json!({"content":KEY}), json!("stop")) + "data: [DONE]\n\n",
        chat(json!({"tool_calls":[{"index":1}]}), json!("tool_calls")) + "data: [DONE]\n\n",
        chat(
            json!({"tool_calls":[{"index":0},{"index":1}]}),
            json!("tool_calls"),
        ) + "data: [DONE]\n\n",
        chat(json!({"content":"截断"}), json!("length")) + "data: [DONE]\n\n",
        "data: {\"error\":{\"message\":\"sk-test\"}}\n\n".into(),
    ] {
        let mut sent = String::new();
        let result = provider::turn(
            &Fake::new(vec![bad]),
            &s,
            &secret(),
            &Abort::new(),
            &[],
            &mut |s| sent.push_str(s),
        );
        assert!(result.is_err() && !sent.contains(KEY));
    }
    let raw = "private-api-credential";
    let stream = chat(json!({"content":"测试前缀：private-api-"}), Value::Null)
        + &chat(json!({"content":"credential"}), json!("stop"))
        + "data: [DONE]\n\n";
    let mut sent = String::new();
    let key = Secret::input(raw.into()).unwrap();
    assert!(provider::turn(
        &Fake::new(vec![stream]),
        &s,
        &key,
        &Abort::new(),
        &[],
        &mut |v| sent.push_str(v)
    )
    .is_err());
    assert!(!sent.contains("private"));
    for code in [301, 401, 403, 407, 413, 429, 500, 504] {
        assert!(status(code).is_err())
    }
    let abort = Abort::new();
    abort.cancel();
    assert!(provider::turn(
        &Fake::new(vec![tool("list_presets", "{}")]),
        &s,
        &secret(),
        &abort,
        &[],
        &mut |_| panic!()
    )
    .is_err())
}
#[test]
fn responses_and_models() {
    let mut s = service().service;
    s.provider_id = "openai".into();
    s.base_url = "https://api.openai.com/v1".into();
    s.protocol = Protocol::OpenaiResponses;
    let item = json!({"id":"fc-1","call_id":"call-1","type":"function_call","name":"list_presets","arguments":"{}"});
    let stream = [
        json!({"type":"response.output_item.added","item":item}),
        json!({"type":"response.function_call_arguments.delta","item_id":"fc-1","delta":"{"}),
        json!({"type":"response.function_call_arguments.delta","item_id":"fc-1","delta":"}"}),
        json!({"type":"response.function_call_arguments.done","item_id":"fc-1","arguments":"{}"}),
        json!({"type":"response.completed","response":{"status":"completed","output":[item]}}),
    ]
    .into_iter()
    .enumerate()
    .map(|(i, mut v)| {
        v["sequence_number"] = json!(i);
        format!("event: {}\ndata: {v}\n\n", v["type"].as_str().unwrap())
    })
    .collect::<String>();
    let mut next = vec![];
    let a = provider::turn(
        &Fake::new(vec![stream.clone()]),
        &s,
        &secret(),
        &Abort::new(),
        &[],
        &mut |_| {},
    )
    .unwrap();
    a.follow(&mut next, &s, &json!([])).unwrap();
    assert_eq!(next[1]["type"], "function_call_output");
    assert!(provider::turn(
        &Fake::new(vec![
            stream.replace("\"sequence_number\":2", "\"sequence_number\":1")
        ]),
        &s,
        &secret(),
        &Abort::new(),
        &[],
        &mut |_| {}
    )
    .is_err());
    let text="data: {\"type\":\"response.output_text.delta\",\"delta\":\"好\"}\n\ndata: {\"type\":\"response.completed\",\"response\":{\"status\":\"completed\",\"output\":[{\"type\":\"message\",\"role\":\"assistant\",\"content\":[{\"type\":\"output_text\",\"text\":\"好\"}]}]}}\n\n";
    assert_eq!(
        provider::turn(
            &Fake::new(vec![text.into()]),
            &s,
            &secret(),
            &Abort::new(),
            &next,
            &mut |_| {}
        )
        .unwrap()
        .text,
        "好"
    );
    let response = json!({"data":[{"id":"model-2"},{"id":"vendor/model-1"},{"id":"model-2"},{"id":"../bad"},{"id":KEY},{"id":"<alert>"},{"id":"a b"}]});
    assert_eq!(
        provider::models(
            &Fake::new(vec![response.to_string()]),
            &s,
            &secret(),
            &Abort::new()
        )
        .unwrap(),
        vec!["model-2", "vendor/model-1"]
    );
    for bad in [
        json!({"data":vec![json!({});2049]}).to_string(),
        "z".repeat(1048577),
    ] {
        assert!(provider::models(&Fake::new(vec![bad]), &s, &secret(), &Abort::new()).is_err())
    }
}
#[test]
fn settings_and_vault() {
    use crate::harness::profile::Model;
    let root = paths().v1.join("profiles-test");
    std::fs::create_dir_all(&root).unwrap();
    let mut state = Settings::load(&root).unwrap();
    let mut service = state.find("openai").unwrap().service.clone();
    service.models.push(Model {
        id: "model/new-release".into(),
        display_name: "自选模型".into(),
        reasoning: true,
    });
    service.model = "model/new-release".into();
    let key = serde_json::from_value::<Secret>(json!(KEY)).ok();
    state.update(&root, service.clone(), key, false).unwrap();
    assert!(state.view(&root).unwrap().to_string().contains("••••5678"));
    let file = root.join("harness/profiles.json");
    assert!(!std::fs::read_to_string(file).unwrap().contains(KEY));
    service.provider_id = uuid().unwrap();
    service.base_url = "https://api.example.org/v1".into();
    assert!(state
        .update(&root, service.clone(), Some(secret()), false)
        .is_err());
    let mut state = Settings::load(&root).unwrap();
    state
        .update(
            &root,
            service.clone(),
            Some(Secret::input("separate-example-key".into()).unwrap()),
            false,
        )
        .unwrap();
    let mut another = service.clone();
    another.provider_id = uuid().unwrap();
    state.update(&root, another.clone(), None, false).unwrap();
    let id = state
        .find(&service.provider_id)
        .unwrap()
        .credential_id
        .as_ref()
        .unwrap();
    assert!(crate::harness::vault::unlock(&root, &another.config().unwrap(), id).is_err());
    service.base_url.push_str("/new");
    assert!(state.update(&root, service.clone(), None, false).is_err());
    state.update(&root, service.clone(), None, true).unwrap();
    assert!(Settings::load(&root)
        .unwrap()
        .find(&service.provider_id)
        .unwrap()
        .credential_id
        .is_none());
    state.remove(&root, &another.provider_id).unwrap();
    assert!(state.find(&another.provider_id).is_err());
    for invalid in ["sk-x\nbad", "", "a b"] {
        assert!(Secret::input(invalid.into()).is_err())
    }
}

pub(crate) async fn real_report(worker: Worker) {
    use crate::harness::facts::Reference;
    let generation = worker.generation;
    let (validated, trial) = (worker.validated.clone(), worker.trial.clone());
    let session = Session::default();
    *session.worker.lock().await = Some(worker);
    let root = paths().v1.join("threads");
    let mut row = journal::create(&root).unwrap();
    let net = Arc::new(Fake::new(vec![
        tool("list_presets", "{}"),
        tool("propose_case", &args().to_string()),
    ]));
    let mut turn = Turn {
        session: &session,
        generation,
        root: &root,
        entry: service(),
        key: Arc::new(secret()),
        abort: Abort::new(),
        net: net.clone(),
        emit: Arc::new(|_| {}),
    };
    let mut gate = Gate::default();
    let msg = Message {
        id: row.id.clone(),
        hash: row.hash.clone(),
        request_id: uuid().unwrap(),
        provider_id: "deepseek".into(),
        text: QUESTION.into(),
        references: vec![],
        direct: false,
    };
    let view = turn.run(&mut row, &mut gate, &msg).await.unwrap();
    let first = &view["proposal"];
    // A model may refer to the last card. It still cannot approve that card.
    turn.net = Arc::new(Fake::new(vec![tool(
        "submit_run",
        &json!({"proposal_hash": first["proposal_hash"]}).to_string(),
    )]));
    let reoffer = turn.run(&mut row, &mut gate, &msg).await.unwrap();
    assert_ne!(view["token"], reoffer["token"]);
    assert_eq!(first, &reoffer["proposal"]);
    let p = &reoffer["proposal"];
    let config = &p["snapshot"]["config"];
    assert_eq!(config["fluid_A"]["T_in_K"], 422.15);
    assert_eq!(config["fluid_A"]["u_mps"], 22.);
    assert_eq!(config["fluid_B"]["T_in_K"], 300.15);
    assert_eq!(p["snapshot"]["grid"]["actual_shape"], json!([132, 31]));
    assert_eq!(
        net.1.lock().unwrap()[1]["messages"][2]["reasoning_content"],
        PRIVATE
    );
    let mut w = session.current(generation).await.unwrap();
    assert_eq!(w.validated, validated);
    assert_eq!(w.trial, trial);
    let before = w.history_list("visible".into(), None, None).await.unwrap()["total"]
        .as_u64()
        .unwrap();
    assert!(gate
        .consume(
            &row,
            generation,
            p["proposal_hash"].as_str().unwrap(),
            "fake",
            false
        )
        .is_err());
    let changes = vec![crate::harness::proposal::Change {
        field: "a_velocity".into(),
        quote: "22 m/s".into(),
    }];
    let edited = gate
        .peek(&row, generation)
        .unwrap()
        .edit(&mut w, &changes)
        .await
        .unwrap();
    assert_ne!(edited.proposal_hash, p["proposal_hash"]);
    let fresh = super::offer(&root, &mut row, &mut gate, generation, edited).unwrap();
    assert!(gate
        .consume(
            &row,
            generation,
            p["proposal_hash"].as_str().unwrap(),
            view["token"].as_str().unwrap(),
            false
        )
        .is_err());
    let consume = |gate: &mut Gate| {
        gate.consume(
            &row,
            generation,
            fresh["proposal"]["proposal_hash"].as_str().unwrap(),
            fresh["token"].as_str().unwrap(),
            false,
        )
    };
    let intent = consume(&mut gate).unwrap();
    assert!(consume(&mut gate).is_err());
    let key = intent.request.clone();
    assert_eq!(w.report_lookup(&key).await.unwrap()["found"], false);
    drop(w);
    let snapshot = intent.card.clone();
    let submitted = submission::submit(&session, generation, &root, &mut row, intent, None)
        .await
        .unwrap();
    assert_eq!(submitted["job"]["number"], before + 1);
    turn.abort.cancel();
    let mut w = session.current(generation).await.unwrap();
    let state = crate::tests::terminal(&mut w).await;
    assert_eq!(state["state"], "completed");
    let hit = w.report_lookup(&key).await.unwrap();
    let r = Reference {
        number: before + 1,
        job_id: state["id"].as_str().unwrap().into(),
        row_version: hit["row_version"].as_u64().unwrap(),
        expected_result_id: None,
        expected_sha256: None,
    };
    let facts = r.read(&mut w).await.unwrap();
    assert_eq!(facts["inlets"]["A"]["T_in_K"], 422.15);
    assert_eq!(facts["inlets"]["B"]["T_in_K"], 300.15);
    assert_eq!(facts["inlets"]["A"]["u_mps"], 22.);
    assert_eq!(facts["metrics"]["Q"]["unit"], "W/m");
    assert_eq!(facts["actual_shape"], json!([132, 31]));
    println!("Shanghai report facts {}", facts);
    let index = w.thread_list().await.unwrap();
    let item = index["items"]
        .as_array()
        .unwrap()
        .iter()
        .find(|v| v["id"] == row.id)
        .unwrap();
    assert_eq!(item["hash"], row.hash);
    assert_eq!(item["title"], row.title);
    let disk = std::fs::read_to_string(root.join(&row.id).join("thread.jsonl")).unwrap();
    for omitted in [
        KEY,
        PRIVATE,
        view["token"].as_str().unwrap(),
        "reasoning_content",
    ] {
        assert!(!disk.contains(omitted))
    }
    let ctx = context::convert(context::transform(&row).unwrap(), &[]);
    assert_eq!(ctx.len(), 3);
    drop(w);
    for (name, params) in [
        ("submit_run", json!({"approved":true})),
        ("resume_run", json!({"number":99})),
        (
            "propose_case",
            json!({"preset":"air-2d","changes":[],"config":{}}),
        ),
        ("system", json!({"path":"other"})),
        ("get_run_result", json!({"number":1})),
        ("compare_runs", json!({"number":1,"other":2})),
        ("explain_diagnostics", json!({"number":99})),
    ] {
        turn.abort = Abort::new();
        turn.net = Arc::new(Fake::new(vec![tool(name, &params.to_string())]));
        assert!(turn.run(&mut row, &mut gate, &msg).await.is_err());
    }
    turn.net = Arc::new(Fake::new(vec![
        tool("list_presets", "{}");
        policy::MAX_ROUNDS
    ]));
    assert!(turn
        .run(&mut row, &mut gate, &msg)
        .await
        .unwrap_err()
        .contains("上限"));
    let mut w = session.current(generation).await.unwrap();
    assert_eq!(
        w.history_list("visible".into(), None, None).await.unwrap()["total"],
        before + 1
    );
    // A detached pause must use the same explicit approval path, even in direct mode.
    let paused_key = uuid().unwrap();
    w.report_submit(&paused_key, &row.id, &snapshot.snapshot, None)
        .await
        .unwrap();
    w.control("pause").await.unwrap();
    assert_eq!(crate::tests::terminal(&mut w).await["state"], "paused");
    let parent = w.report_lookup(&paused_key).await.unwrap();
    w.control("detach").await.unwrap();
    let reference = |hit: &Value| Reference {
        number: hit["number"].as_u64().unwrap(),
        job_id: hit["job_id"].as_str().unwrap().into(),
        row_version: hit["row_version"].as_u64().unwrap(),
        expected_result_id: None,
        expected_sha256: None,
    };
    drop(w);
    let mut msg = Message {
        references: vec![reference(&parent)],
        text: "继续选中的暂停记录".into(),
        direct: true,
        ..msg
    };
    turn.abort = Abort::new();
    turn.net = Arc::new(Fake::new(vec![tool(
        "resume_run",
        &json!({"number":parent["number"]}).to_string(),
    )]));
    let card = turn.run(&mut row, &mut gate, &msg).await.unwrap();
    assert_eq!(card["proposal"]["preset"], "resume");
    let approve = gate
        .consume(
            &row,
            generation,
            card["proposal"]["proposal_hash"].as_str().unwrap(),
            card["token"].as_str().unwrap(),
            false,
        )
        .unwrap();
    let key = approve.request.clone();
    let resumed = submission::submit(&session, generation, &root, &mut row, approve, None)
        .await
        .unwrap();
    assert_eq!(resumed["job"]["number"], parent["number"]);
    let mut w = session.current(generation).await.unwrap();
    assert_eq!(crate::tests::terminal(&mut w).await["state"], "completed");
    let hit = w.report_lookup(&key).await.unwrap();
    assert_eq!(hit["attempt_no"], 2);
    assert_ne!(hit["job_id"], parent["job_id"]);
    let second = reference(&hit);
    let restored = second.read(&mut w).await.unwrap();
    assert_eq!(facts["metrics"], restored["metrics"]);
    drop(w);
    msg.references = vec![r.clone(), second.clone()];
    msg.text = "比较已选记录并解释诊断".into();
    let net = Arc::new(Fake::new(vec![
        tool("get_run_result", &json!({"number":r.number}).to_string()),
        tool(
            "compare_runs",
            &json!({"number":r.number,"other":second.number}).to_string(),
        ),
        tool(
            "explain_diagnostics",
            &json!({"number":r.number}).to_string(),
        ),
        chat(json!({"content":"已读取记录"}), json!("stop"))
            + "data: [DONE]

",
    ]));
    turn.net = net.clone();
    assert_eq!(
        turn.run(&mut row, &mut gate, &msg).await.unwrap()["text"],
        "已读取记录"
    );
    {
        let log = net.1.lock().unwrap();
        let projection = log.last().unwrap().to_string();
        for expected in [
            "design_eligible",
            "diagnostic_count",
            &facts["metrics"]["Q"]["value"].to_string(),
        ] {
            assert!(projection.contains(expected));
        }
        for private in [
            &r.job_id,
            &second.job_id,
            "warnings_list",
            "water Nu raw",
            "result_sha256",
        ] {
            assert!(!projection.contains(private));
        }
    }
    println!("approved resume: same number, second attempt, identical metrics; reference tools: KPI, comparison and diagnostics");
    let mut w = session.current(generation).await.unwrap();
    submission::faults(&mut w, &root, &snapshot).await;
}

#[test]
fn gate_competition_and_limits() {
    use crate::harness::proposal::Proposal;
    let root = paths().v1.join("gate-tests");
    let row = journal::create(&root).unwrap();
    let mut gate = Gate::default();
    let mut p = Proposal {
        preset: "air-2d".into(),
        sources: Default::default(),
        snapshot: json!({"config":{"fluid_A":{"type":"air"},"fluid_B":{"type":"water"}},"grid":{"cell_count":4000},"report":{"warnings":[]}}),
        proposal_hash: "a".repeat(64),
    };
    assert!(policy::automatic(&p));
    for change in [
        json!({"grid":{"cell_count":50001}}),
        json!({"config":{"fluid_B":{"type":"co2"}}}),
        json!({"parent":{}}),
        json!({"report":{"warnings":[{}]}}),
    ] {
        let mut unsafe_card = p.clone();
        for (k, v) in change.as_object().unwrap() {
            unsafe_card.snapshot[k] = v.clone()
        }
        assert!(!policy::automatic(&unsafe_card))
    }
    let first = gate.offer(&row, 1, p.clone()).unwrap();
    let old = first["token"].as_str().unwrap();
    assert!(gate.consume(&row, 2, &p.proposal_hash, old, false).is_err());
    assert!(gate
        .consume(&row, 1, &p.proposal_hash, "approved", false)
        .is_err());
    p.proposal_hash = "b".repeat(64);
    let next = gate.offer(&row, 1, p.clone()).unwrap();
    assert!(gate.consume(&row, 1, &p.proposal_hash, old, false).is_err());
    let gate = std::sync::Mutex::new(gate);
    let token = next["token"].as_str().unwrap();
    let winners = std::thread::scope(|scope| {
        let all: Vec<_> = (0..16)
            .map(|_| {
                scope.spawn(|| {
                    gate.lock()
                        .unwrap()
                        .consume(&row, 1, &p.proposal_hash, token, false)
                        .is_ok()
                })
            })
            .collect();
        all.into_iter()
            .map(|t| usize::from(t.join().unwrap()))
            .sum::<usize>()
    });
    assert_eq!(winners, 1);
    let actor = super::HarnessActor::default();
    let slot = actor.begin(uuid().unwrap()).unwrap();
    assert!(actor.begin(uuid().unwrap()).is_err());
    drop(slot);
    assert!(actor.begin(uuid().unwrap()).is_ok())
}
#[test]
fn journal_projection() {
    let root = paths().v1.join("projection-test");
    let mut row = journal::create(&root).unwrap();
    for input in [
        KEY,
        "C:/files",
        "/home/me",
        "file:///secret",
        "reasoning_content",
        "Bearer secret",
    ] {
        assert!(context::input(input).is_err())
    }
    journal::record(
        &root,
        &mut row,
        Kind::User,
        json!({"text":"正常消息","layout":"private"}),
    )
    .unwrap();
    journal::record(&root, &mut row, Kind::Proposal, json!({"config":"local"})).unwrap();
    journal::record(&root, &mut row, Kind::Assistant, json!({"text":"C:/local"})).unwrap();
    let projected = context::convert(context::transform(&row).unwrap(), &[]);
    assert_eq!(projected.len(), 2);
    assert_eq!(projected[1], json!({"role":"user","content":"正常消息"}))
}

#[test]
fn safe_legacy_migration() {
    use crate::harness::{profile::mock, vault};
    let root = paths().v1.join("legacy");
    std::fs::create_dir_all(root.join("harness")).unwrap();
    let cfg = mock("https://models.example.org/v1");
    let id = vault::store(&root, &cfg, secret()).unwrap();
    let file = root.join("harness/profiles.json");
    let old = json!({"active":"custom","profiles":[{"config":cfg,"credential_id":id}]}).to_string();
    std::fs::write(&file, &old).unwrap();
    let mut settings = Settings::load(&root).unwrap();
    assert_eq!(std::fs::read_to_string(&file).unwrap(), old);
    let entry = settings.find("custom").unwrap();
    assert_eq!(entry.unlock(&root).unwrap().mask(), "sk-••••5678");
    settings
        .update(&root, entry.service.clone(), None, false)
        .unwrap();
    let updated = Settings::load(&root).unwrap();
    assert!(updated.find("custom").unwrap().unlock(&root).is_ok());
    assert_eq!(updated.services.len(), 3);
    let mut blank = updated.find("custom").unwrap().service.clone();
    blank.models.clear();
    blank.model.clear();
    let net = Fake::new(vec![json!({"data":[{"id":"vendor/v2"}]}).to_string()]);
    assert_eq!(
        provider::models(&net, &blank, &secret(), &Abort::new()).unwrap(),
        vec!["vendor/v2"]
    );
}
#[test]
fn scoped_edits_and_tool_schema() {
    use crate::harness::{
        proposal::{Change, Proposed},
        tools,
    };
    for bad in [
        json!({"field":"a_velocity","quote":"100","path":"foo"}),
        json!({"field":"a_velocity","quote":"x","approved":true}),
    ] {
        assert!(serde_json::from_value::<Change>(bad).is_err())
    }
    assert!(serde_json::from_value::<Proposed>(
        json!({"preset":"air-2d","changes":[],"config":{}})
    )
    .is_err());
    assert!(serde_json::from_value::<Message>(json!({"id":"x","hash":"x","request_id":"x","provider_id":"x","text":"question","mock":true})).is_err());
    for mode in [false, true] {
        let defs = tools::schemas(mode);
        assert_eq!(defs.len(), 7);
        for (d, k) in defs.iter().zip(tools::NAMES) {
            let f = if mode { d } else { &d["function"] };
            assert_eq!(f["name"], k);
            assert_eq!(f["parameters"]["additionalProperties"], false)
        }
    }
}
