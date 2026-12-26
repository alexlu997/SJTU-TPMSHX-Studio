use super::{Message, Turn};
use crate::harness::{
    claims::Claims,
    compaction, context, document,
    events::Kind,
    journal, ledger,
    policy::{self, Gate},
    profile::{Protocol, Settings},
    provider::{self, Fake, TurnRequest},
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
    use crate::harness::profile::Model;
    let mut entry = Settings::load(&paths().v1)
        .unwrap()
        .find("deepseek")
        .unwrap()
        .clone();
    entry.service.models.push(Model {
        id: "deepseek-reasoner".into(),
        display_name: "deepseek-reasoner".into(),
        reasoning: true,
        reasoning_effort: None,
    });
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
    fn req(messages: &[Value]) -> TurnRequest<'_> {
        TurnRequest {
            instructions: "",
            messages,
            tools_enabled: true,
            cache_key: None,
        }
    }
    let a = provider::turn(&net, &s, &secret(), &token, &req(&input), &mut |s| {
        emit.push_str(s)
    })
    .unwrap();
    a.follow(&mut input, &s, &json!([])).unwrap();
    assert_eq!(input[0]["reasoning_content"], PRIVATE);
    let b = provider::turn(&net, &s, &secret(), &token, &req(&input), &mut |s| {
        emit.push_str(s)
    })
    .unwrap();
    assert_eq!(emit, "回答中文问题");
    assert_eq!(b.text, emit);
    let log = net.1.lock().unwrap();
    assert_eq!(log[1]["messages"][0]["reasoning_content"], PRIVATE);
    assert_eq!(log[0]["stream_options"], json!({"include_usage": true}));
    for request in &*log {
        assert_eq!(request["tools"].as_array().unwrap().len(), 8);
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
    other.protocol = Protocol::OpenaiChatCompletions;
    other.models.push(crate::harness::profile::Model {
        id: "gpt-4o".into(),
        display_name: "gpt-4o".into(),
        reasoning: false,
        reasoning_effort: None,
    });
    other.model = "gpt-4o".into();
    let a = provider::turn(
        &Fake::new(vec![tool("list_presets", "{}")]),
        &other,
        &secret(),
        &token,
        &req(&[]),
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
            &TurnRequest {
                instructions: "",
                messages: &[],
                tools_enabled: true,
                cache_key: None,
            },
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
        &TurnRequest {
            instructions: "",
            messages: &[],
            tools_enabled: true,
            cache_key: None,
        },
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
        &TurnRequest {
            instructions: "",
            messages: &[],
            tools_enabled: true,
            cache_key: None,
        },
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
    fn req(messages: &[Value]) -> TurnRequest<'_> {
        TurnRequest {
            instructions: "静态指令",
            messages,
            tools_enabled: true,
            cache_key: Some("tm1-0123456789abcdef0123456789abcdef"),
        }
    }
    let fake_first = Fake::new(vec![stream.clone()]);
    let a = provider::turn(
        &fake_first,
        &s,
        &secret(),
        &Abort::new(),
        &req(&[]),
        &mut |_| {},
    )
    .unwrap();
    {
        let sent = &fake_first.1.lock().unwrap()[0];
        assert_eq!(sent["input"][0]["role"], "system");
        assert_eq!(sent["input"][0]["content"], "静态指令");
        assert_eq!(
            sent["prompt_cache_key"],
            "tm1-0123456789abcdef0123456789abcdef"
        );
    }
    a.follow(&mut next, &s, &json!([])).unwrap();
    assert_eq!(next[1]["type"], "function_call_output");
    assert!(provider::turn(
        &Fake::new(vec![
            stream.replace("\"sequence_number\":2", "\"sequence_number\":1")
        ]),
        &s,
        &secret(),
        &Abort::new(),
        &req(&[]),
        &mut |_| {}
    )
    .is_err());
    let text="data: {\"type\":\"response.output_text.delta\",\"delta\":\"好\"}\n\ndata: {\"type\":\"response.completed\",\"response\":{\"status\":\"completed\",\"usage\":{\"input_tokens\":1200,\"output_tokens\":80,\"input_tokens_details\":{\"cached_tokens\":900}},\"output\":[{\"type\":\"message\",\"role\":\"assistant\",\"content\":[{\"type\":\"output_text\",\"text\":\"好\"}]}]}}\n\n";
    let done = provider::turn(
        &Fake::new(vec![text.into()]),
        &s,
        &secret(),
        &Abort::new(),
        &req(&next),
        &mut |_| {},
    )
    .unwrap();
    assert_eq!(done.text, "好");
    assert_eq!(
        done.usage,
        Some(crate::harness::openai::Usage {
            prompt_tokens: 1200,
            completion_tokens: 80,
            cached_tokens: 900,
        })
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
    // Fresh built-in services start with no hardcoded model list; OpenAI defaults to Responses.
    assert_eq!(
        state.find("openai").unwrap().service.protocol,
        Protocol::OpenaiResponses
    );
    assert_eq!(
        state.find("deepseek").unwrap().service.protocol,
        Protocol::OpenaiChatCompletions
    );
    for builtin_id in ["openai", "deepseek"] {
        let entry = state.find(builtin_id).unwrap();
        assert!(entry.service.models.is_empty() && entry.service.model.is_empty());
    }
    let mut service = state.find("openai").unwrap().service.clone();
    // Saving a key before fetching models must succeed so GET /models can run immediately.
    state
        .update(&root, service.clone(), Some(secret()), false)
        .unwrap();
    service.models.push(Model {
        id: "model/new-release".into(),
        display_name: "自选模型".into(),
        reasoning: true,
        reasoning_effort: None,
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
    let ctx = context::build(&row, &[], None, None).unwrap();
    assert!(!ctx.instructions.is_empty());
    assert!(ctx.messages.len() >= 2);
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
        ("compare_runs", json!({"numbers":[1,2]})),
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
            &json!({"numbers":[r.number,second.number]}).to_string(),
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
    let projected = context::preview(&row, None).unwrap();
    assert_eq!(projected.messages.len(), 1);
    assert_eq!(
        projected.messages[0],
        json!({"role":"user","content":"正常消息"})
    )
}

fn sample_run(number: u64, q: f64, dp_a: f64, nu_only: bool) -> Value {
    let hex = format!("{:064x}", number);
    let job_id = format!("00000000-0000-4000-8000-{:012x}", number);
    let result_id = format!("11111111-1111-4111-8111-{:012x}", number);
    json!({
        "format": "RunFacts/v1",
        "state": "completed",
        "number": number,
        "job_id": job_id,
        "root_job_id": job_id,
        "row_version": 1,
        "attempt_no": 1,
        "result_id": result_id,
        "config_sha256": hex,
        "axes_sha256": hex,
        "result_sha256": hex,
        "metrics_sha256": hex,
        "build_sha256": hex,
        "settings_sha256": hex,
        "dimension": 2,
        "topology": "Gyroid",
        "actual_shape": [132, 31],
        "requested_shape": [132, 31],
        "cell_count": 4092,
        "geometry": {"L_dom_m": 0.1, "H_dom_m": 0.03, "L_cell_mm": 6.0, "t_wall_mm": 0.6, "k_s_W_mK": 16.0},
        "ports": {"A": {"dir": 0}, "B": {"dir": 3}},
        "inlets": {
            "A": {"type": "air", "T_in_K": 422.15, "P_in_Pa": 101325.0, "u_mps": 22.0, "control": "velocity", "mass_flow_kg_s": null},
            "B": {"type": "water", "T_in_K": 300.15, "P_in_Pa": 101325.0, "u_mps": 0.5, "control": "velocity", "mass_flow_kg_s": null}
        },
        "metrics": {
            "Q": {"value": q, "unit": "W/m", "status": "available"},
            "T_out_A": {"value": 358.2, "unit": "K", "status": "available"},
            "T_out_B": {"value": 311.4, "unit": "K", "status": "available"},
            "dP_A": {"value": dp_a, "unit": "Pa", "status": "available"},
            "dP_B": {"value": 420.0, "unit": "Pa", "status": "available"},
            "energy_imbalance_rel": {"value": 0.0018, "unit": "1", "status": "available"}
        },
        "converged": true,
        "physics_ok": true,
        "applicability_ok": !nu_only,
        "nu_only_applicability": nu_only,
        "eligibility": if nu_only { "rejected" } else { "eligible" },
        "reasons": if nu_only { json!(["applicability"]) } else { json!([]) },
        "label": "绝密本地标签",
        "diagnostics": ["内部本地警告"]
    })
}

#[test]
fn context_prefix_stability_and_alternation() {
    use crate::harness::{facts::Reference, proposal::Proposal};
    let root = paths().v1.join("context-prefix-test");
    let mut row = journal::create(&root).unwrap();
    journal::record(&root, &mut row, Kind::User, json!({"text": "查看 #3"})).unwrap();
    let set = document::record(
        &root,
        &mut row,
        vec![sample_run(3, 12450.0, 1840.0, true)],
        "get_run_result",
    )
    .unwrap();
    let claims = Claims::from_thread(&row).unwrap();
    let alias = format!("r{}c1", set["seq"]);
    let reply_val = claims.parse(&format!(
        "换热量为 [[fact:{alias}:Q]]，压降 [[fact:{alias}:dP_A]]。"
    ));
    journal::record(&root, &mut row, Kind::Assistant, reply_val).unwrap();
    // Next user turn, plus another consecutive user turn (simulating a failed turn).
    journal::record(
        &root,
        &mut row,
        Kind::User,
        json!({"text": "临时中断的提问"}),
    )
    .unwrap();
    journal::record(&root, &mut row, Kind::User, json!({"text": "解释 #3 压降"})).unwrap();

    let ref3 = Reference {
        number: 3,
        job_id: "00000000-0000-4000-8000-000000000003".into(),
        row_version: 1,
        expected_result_id: None,
        expected_sha256: None,
    };
    let ref5 = Reference {
        number: 5,
        job_id: "00000000-0000-4000-8000-000000000005".into(),
        row_version: 1,
        expected_result_id: None,
        expected_sha256: None,
    };
    let prior = Proposal {
        preset: "shanghai-2d".into(),
        proposal_hash: "c".repeat(64),
        snapshot: json!({}),
        sources: Default::default(),
    };
    let p1 = context::build(&row, &[], None, None).unwrap();
    let p2 = context::build(&row, &[ref3.clone(), ref5], Some(&prior), None).unwrap();

    // L0 static prefix is byte-identical and contains neither selected_runs nor proposal hash.
    assert_eq!(p1.instructions, p2.instructions);
    assert!(!p1.instructions.contains("selected_runs: ["));
    assert!(!p2.instructions.contains(&prior.proposal_hash));
    // All history messages prior to the tail user turn are byte-identical (Prompt Cache safe).
    assert_eq!(p1.messages.len(), p2.messages.len());
    assert_eq!(
        p1.messages[..p1.messages.len() - 1],
        p2.messages[..p2.messages.len() - 1]
    );
    // Strict user/assistant alternation without synthetic assistant filler turns.
    for (i, msg) in p2.messages.iter().enumerate() {
        let expected = if i % 2 == 0 { "user" } else { "assistant" };
        assert_eq!(
            msg["role"], expected,
            "role mismatch at {i}: {:?}",
            p2.messages
        );
        assert_ne!(msg["content"], "已记录。");
    }
    // Restored numeric values replace 〔核验指标〕 and leak no private fields.
    let serialized = serde_json::to_string(&p2.messages).unwrap();
    assert!(serialized.contains("12450 W/m"));
    assert!(serialized.contains("1840 Pa"));
    assert!(serialized.contains("通过(桌面忽略Nu超限)"));
    assert!(!serialized.contains("〔核验指标〕"));
    assert!(!serialized.contains("绝密本地标签"));
    assert!(!serialized.contains("内部本地警告"));
    assert!(!serialized.contains("00000000-0000-4000-8000-000000000003"));
    assert!(!p2.cache_key.contains(&row.id));

    // Phase 4.2 MemorySnapshot slot anchors cleanly into L1 without touching L0.
    let mem = context::MemorySnapshot {
        content: "默认使用 SI 单位，优先关注压降 <= 2500 Pa。".into(),
    };
    let p3 = context::build(&row, &[ref3], None, Some(&mem)).unwrap();
    assert_eq!(p3.instructions, p1.instructions);
    assert!(p3.messages[0]["content"]
        .as_str()
        .unwrap()
        .contains("显式工程偏好"));
    assert_eq!(p3.messages[0]["role"], "user");
    assert_eq!(p3.messages[1]["role"], "assistant");

    // Verify enhanced privacy filters catch relative paths, mounts, basic auth, and internal IDs.
    for unsafe_text in [
        "../client/private.txt",
        "/mnt/e/private",
        "Basic dXNlcjpwYXNz",
        "apikey=123",
    ] {
        assert!(!context::safe(unsafe_text), "should reject {unsafe_text}");
    }
    assert!(context::has_internal_id(
        "泄露了 00000000-0000-4000-8000-000000000003 标识"
    ));
    assert!(context::has_internal_id(&format!(
        "hash {}",
        "a".repeat(64)
    )));
    assert!(!context::has_internal_id("正常中文与 12450.5 W/m"));
}

#[test]
fn chat_usage_parsing_for_deepseek_openai_and_custom() {
    let s_ds = service().service;
    let ds_stream = chat(json!({"content": "结论"}), json!("stop"))
        + &format!(
            "data: {}\n\ndata: [DONE]\n\n",
            json!({"choices": [], "usage": {"prompt_tokens": 5000, "completion_tokens": 120, "prompt_cache_hit_tokens": 4200}})
        );
    let fake_ds = Fake::new(vec![ds_stream]);
    let ans = provider::turn(
        &fake_ds,
        &s_ds,
        &secret(),
        &Abort::new(),
        &TurnRequest {
            instructions: "sys",
            messages: &[json!({"role": "user", "content": "hi"})],
            tools_enabled: false,
            cache_key: None,
        },
        &mut |_| {},
    )
    .unwrap();
    assert_eq!(
        ans.usage,
        Some(crate::harness::openai::Usage {
            prompt_tokens: 5000,
            completion_tokens: 120,
            cached_tokens: 4200,
        })
    );
    assert_eq!(
        fake_ds.1.lock().unwrap()[0]["stream_options"],
        json!({"include_usage": true})
    );
    assert!(fake_ds.1.lock().unwrap()[0].get("tools").is_none());

    // OpenAI Chat Completions nested prompt_tokens_details.cached_tokens.
    let mut s_oai = Settings::load(&paths().v1)
        .unwrap()
        .find("openai")
        .unwrap()
        .service
        .clone();
    s_oai.protocol = Protocol::OpenaiChatCompletions;
    s_oai.models.push(crate::harness::profile::Model {
        id: "gpt-test".into(),
        display_name: "gpt-test".into(),
        reasoning: false,
        reasoning_effort: None,
    });
    s_oai.model = "gpt-test".into();
    let oai_stream = chat(json!({"content": "ok"}), json!("stop"))
        + &format!(
            "data: {}\n\ndata: [DONE]\n\n",
            json!({"choices": [], "usage": {"prompt_tokens": 3000, "completion_tokens": 50, "prompt_tokens_details": {"cached_tokens": 2560}}})
        );
    let ans_oai = provider::turn(
        &Fake::new(vec![oai_stream]),
        &s_oai,
        &secret(),
        &Abort::new(),
        &TurnRequest {
            instructions: "sys",
            messages: &[],
            tools_enabled: false,
            cache_key: None,
        },
        &mut |_| {},
    )
    .unwrap();
    assert_eq!(ans_oai.usage.unwrap().cached_tokens, 2560);

    // Custom provider does not force stream_options and tolerates missing usage.
    let mut s_custom = s_ds;
    s_custom.provider_id = "custom".into();
    s_custom.base_url = "https://models.example.org/v1".into();
    s_custom.trusted = true;
    let fake_custom = Fake::new(vec![
        chat(json!({"content": "ok"}), json!("stop")) + "data: [DONE]\n\n",
    ]);
    let ans_custom = provider::turn(
        &fake_custom,
        &s_custom,
        &secret(),
        &Abort::new(),
        &TurnRequest {
            instructions: "sys",
            messages: &[],
            tools_enabled: false,
            cache_key: None,
        },
        &mut |_| {},
    )
    .unwrap();
    assert!(ans_custom.usage.is_none());
    assert!(fake_custom.1.lock().unwrap()[0]
        .get("stream_options")
        .is_none());

    // Reject usage frames with mismatched response id or duplicate empty-choices tails.
    let mismatch_id = chat(json!({"content": "a"}), json!("stop"))
        + &format!(
            "data: {}\n\ndata: [DONE]\n\n",
            json!({"id": "other-id", "choices": [], "usage": {"prompt_tokens": 999}})
        );
    assert!(provider::turn(
        &Fake::new(vec![mismatch_id]),
        &s_oai,
        &secret(),
        &Abort::new(),
        &TurnRequest {
            instructions: "",
            messages: &[],
            tools_enabled: false,
            cache_key: None,
        },
        &mut |_| {},
    )
    .is_err());

    let duplicate_tail = chat(json!({"content": "a"}), json!("stop"))
        + &format!(
            "data: {}\n\ndata: {}\n\ndata: [DONE]\n\n",
            json!({"id": "abc", "choices": [], "usage": {"prompt_tokens": 10}}),
            json!({"id": "abc", "choices": [], "usage": {"prompt_tokens": 20}})
        );
    assert!(provider::turn(
        &Fake::new(vec![duplicate_tail]),
        &s_oai,
        &secret(),
        &Abort::new(),
        &TurnRequest {
            instructions: "",
            messages: &[],
            tools_enabled: false,
            cache_key: None,
        },
        &mut |_| {},
    )
    .is_err());

    // Even if a DeepSeek reasoning model was imported without the reasoning flag,
    // any non-empty reasoning_content received in the same tool turn is replayed.
    let mut unlabeled = service().service;
    unlabeled.models[0].reasoning = false;
    unlabeled.model = unlabeled.models[0].id.clone();
    let ans_r = provider::turn(
        &Fake::new(vec![tool("list_presets", "{}")]),
        &unlabeled,
        &secret(),
        &Abort::new(),
        &TurnRequest {
            instructions: "",
            messages: &[],
            tools_enabled: true,
            cache_key: None,
        },
        &mut |_| {},
    )
    .unwrap();
    assert_eq!(ans_r.replay[0]["reasoning_content"], PRIVATE);
}

#[test]
fn reasoning_effort_protocol_and_validation() {
    use crate::harness::profile::Model;
    let resp_stream = |text: &str| {
        format!(
            "event: response.output_text.delta\ndata: {}\n\nevent: response.completed\ndata: {}\n\n",
            json!({"type":"response.output_text.delta","delta":text,"sequence_number":0}),
            json!({"type":"response.completed","sequence_number":1,"response":{"status":"completed","output":[{"type":"message","role":"assistant","content":[{"type":"output_text","text":text}]}]}})
        )
    };
    let mut s_oai = Settings::load(&paths().v1)
        .unwrap()
        .find("openai")
        .unwrap()
        .service
        .clone();
    s_oai.protocol = Protocol::OpenaiResponses;
    s_oai.models.push(Model {
        id: "gpt-6.3-astra".into(),
        display_name: "gpt-6.3-astra".into(),
        reasoning: true,
        reasoning_effort: Some("max".into()),
    });
    s_oai.model = "gpt-6.3-astra".into();
    assert!(s_oai.config().is_ok());

    // OpenAI Responses sends nested reasoning.effort and encrypted_content include on tool turns.
    let net_resp = Fake::new(vec![resp_stream("ok")]);
    provider::turn(
        &net_resp,
        &s_oai,
        &secret(),
        &Abort::new(),
        &TurnRequest {
            instructions: "sys",
            messages: &[json!({"role":"user","content":"hi"})],
            tools_enabled: true,
            cache_key: None,
        },
        &mut |_| {},
    )
    .unwrap();
    let req0 = &net_resp.1.lock().unwrap()[0];
    assert_eq!(req0["reasoning"], json!({"effort": "max"}));
    assert_eq!(req0["include"], json!(["reasoning.encrypted_content"]));

    // Compaction / non-tool calls omit reasoning.effort to avoid stalling summaries.
    let net_sum = Fake::new(vec![resp_stream("summary")]);
    provider::turn(
        &net_sum,
        &s_oai,
        &secret(),
        &Abort::new(),
        &TurnRequest {
            instructions: "sys",
            messages: &[json!({"role":"user","content":"sum"})],
            tools_enabled: false,
            cache_key: None,
        },
        &mut |_| {},
    )
    .unwrap();
    let req_sum = &net_sum.1.lock().unwrap()[0];
    assert!(req_sum.get("reasoning").is_none());

    // effort = "none" on Responses sends reasoning.effort = "none" without encrypted_content include.
    s_oai.models[0].reasoning_effort = Some("none".into());
    let net_none = Fake::new(vec![resp_stream("fast")]);
    provider::turn(
        &net_none,
        &s_oai,
        &secret(),
        &Abort::new(),
        &TurnRequest {
            instructions: "sys",
            messages: &[json!({"role":"user","content":"hi"})],
            tools_enabled: true,
            cache_key: None,
        },
        &mut |_| {},
    )
    .unwrap();
    let req_none = &net_none.1.lock().unwrap()[0];
    assert_eq!(req_none["reasoning"], json!({"effort": "none"}));
    assert!(req_none.get("include").is_none());

    // Chat Completions sends top-level reasoning_effort when set, omits when None.
    let mut s_ds = service().service;
    s_ds.models[0].reasoning_effort = Some("high".into());
    let net_chat = Fake::new(vec![
        chat(json!({"content":"done"}), json!("stop")) + "data: [DONE]\n\n",
    ]);
    provider::turn(
        &net_chat,
        &s_ds,
        &secret(),
        &Abort::new(),
        &TurnRequest {
            instructions: "sys",
            messages: &[json!({"role":"user","content":"hi"})],
            tools_enabled: true,
            cache_key: None,
        },
        &mut |_| {},
    )
    .unwrap();
    assert_eq!(net_chat.1.lock().unwrap()[0]["reasoning_effort"], "high");

    // Default (None) and non-reasoning models omit reasoning_effort.
    s_ds.models[0].reasoning_effort = None;
    let net_def = Fake::new(vec![
        chat(json!({"content":"done"}), json!("stop")) + "data: [DONE]\n\n",
    ]);
    provider::turn(
        &net_def,
        &s_ds,
        &secret(),
        &Abort::new(),
        &TurnRequest {
            instructions: "sys",
            messages: &[json!({"role":"user","content":"hi"})],
            tools_enabled: true,
            cache_key: None,
        },
        &mut |_| {},
    )
    .unwrap();
    assert!(net_def.1.lock().unwrap()[0]
        .get("reasoning_effort")
        .is_none());

    // Invalid wire names (like display alias "light") are rejected fail-closed.
    for bad in ["light", "ultra", "HIGH", ""] {
        let mut bad_svc = s_oai.clone();
        bad_svc.models[0].reasoning_effort = Some(bad.into());
        assert!(bad_svc.config().is_err(), "expected error for effort={bad}");
    }

    // Legacy Model JSON without reasoning_effort deserializes cleanly.
    let legacy: Model =
        serde_json::from_value(json!({"id":"o3-mini","display_name":"o3-mini","reasoning":true}))
            .unwrap();
    assert!(legacy.reasoning_effort.is_none());

    // Built-in OpenAI on Chat Completions blocks GPT-6.3 Astra tool turns and max effort pre-turn.
    let mut conflict = s_oai.clone();
    conflict.protocol = Protocol::OpenaiChatCompletions;
    conflict.models[0].reasoning_effort = Some("high".into());
    assert!(conflict.check_turn_protocol().is_err());
    conflict.models[0].id = "gpt-6.2-astra".into();
    conflict.model = "gpt-6.2-astra".into();
    assert!(conflict.check_turn_protocol().is_ok());
    conflict.models[0].reasoning_effort = Some("max".into());
    assert!(conflict.check_turn_protocol().is_err());
    // Built-in OpenAI recognizes GPT-6.3 Astra as reasoning even when saved with legacy reasoning=false;
    // custom gateways never force reasoning by name.
    let mut legacy_astra = s_oai.clone();
    legacy_astra.models[0].reasoning = false;
    legacy_astra.models[0].reasoning_effort = None;
    assert!(legacy_astra.reasoning());
    assert!(legacy_astra.reasoning_effort().is_none());
    let mut custom_astra = legacy_astra.clone();
    custom_astra.provider_id = "custom".into();
    custom_astra.base_url = "https://models.example.org/v1".into();
    assert!(!custom_astra.reasoning());

    // Custom gateways are not blocked by the built-in OpenAI protocol guard.
    conflict.provider_id = "custom".into();
    conflict.base_url = "https://models.example.org/v1".into();
    assert!(conflict.check_turn_protocol().is_ok());
}

#[test]
fn compaction_dual_track_cross_turn_claims_and_validation() {
    let root = paths().v1.join("compaction-test");
    let mut row = journal::create(&root).unwrap();
    journal::record(
        &root,
        &mut row,
        Kind::User,
        json!({"text": "第一轮：分析 #3"}),
    )
    .unwrap();
    let ev1 = document::record(
        &root,
        &mut row,
        vec![sample_run(3, 12450.0, 1840.0, true)],
        "binding",
    )
    .unwrap();
    let ev1_seq = ev1["seq"].as_u64().unwrap();
    journal::record(
        &root,
        &mut row,
        Kind::Assistant,
        json!({"text": "已记录 #3"}),
    )
    .unwrap();

    journal::record(
        &root,
        &mut row,
        Kind::User,
        json!({"text": "第二轮：分析 #5"}),
    )
    .unwrap();
    let ev2 = document::record(
        &root,
        &mut row,
        vec![sample_run(5, 15120.0, 3390.0, false)],
        "get_run_result",
    )
    .unwrap();
    let ev2_seq = ev2["seq"].as_u64().unwrap();
    journal::record(
        &root,
        &mut row,
        Kind::Assistant,
        json!({"text": "已记录 #5"}),
    )
    .unwrap();

    // Cross-turn verifiable claim referencing earlier binding FactSet ev1 across user turns.
    journal::record(
        &root,
        &mut row,
        Kind::User,
        json!({"text": "第三轮：复述 #3 换热量"}),
    )
    .unwrap();
    let claims = Claims::from_thread(&row).unwrap();
    let parsed = claims.parse(&format!("回溯 #3 换热量为 [[fact:r{ev1_seq}c1:Q]]，#5 为 [[fact:r{ev2_seq}c1:Q]]，伪造 [[fact:r99c1:Q]]。"));
    assert_eq!(parsed["segments"][1]["reference"]["seq"], ev1_seq);
    assert_eq!(parsed["segments"][3]["reference"]["seq"], ev2_seq);
    assert!(parsed["text"].as_str().unwrap().contains("引用未核验"));
    journal::record(&root, &mut row, Kind::Assistant, parsed).unwrap();

    journal::record(
        &root,
        &mut row,
        Kind::User,
        json!({"text": "第四轮：准备调参"}),
    )
    .unwrap();
    journal::record(&root, &mut row, Kind::Assistant, json!({"text": "收到"})).unwrap();

    // Verify full replay succeeds with cross-turn claims.
    let reloaded = journal::access(&root, &row.id, &row.hash, None).unwrap();
    assert_eq!(reloaded.seq, row.seq);
    assert_eq!(ledger::sealed_run_count(&reloaded).unwrap(), 2);

    // 1) LLM-assisted compaction.
    let plan = compaction::plan(&row, 40_000, 1, 1, false)
        .unwrap()
        .unwrap();
    assert!(plan.evidence_seqs.contains(&ev1_seq));
    assert!(plan.evidence_seqs.contains(&ev2_seq));
    let summary_stream = chat(
        json!({"content": "## 工程目标\n控制压降同时提升换热量\n## 下一步待办\n评估 Diamond 拓扑"}),
        json!("stop"),
    ) + "data: [DONE]\n\n";
    let net = Fake::new(vec![summary_stream]);
    let c1 = compaction::run(
        &root,
        &mut row,
        &plan,
        "auto",
        Some((&net, &service().service, &secret(), &Abort::new())),
    )
    .unwrap()
    .unwrap();
    assert_eq!(c1.mode, "llm_summary");
    assert_eq!(c1.trigger, "auto");
    let after_c1 = journal::access(&root, &row.id, &row.hash, None).unwrap();
    let built = context::preview(&after_c1, None).unwrap();
    let anchor = built.messages[0]["content"].as_str().unwrap();
    assert!(anchor.contains("确定性工况台账"));
    assert!(anchor.contains("#3"));
    assert!(anchor.contains("#5"));
    assert!(anchor.contains("12450 W/m"));
    assert!(anchor.contains("15120 W/m"));
    assert!(anchor.contains("控制压降同时提升换热量"));
    assert!(!anchor.contains("绝密本地标签"));

    // 2) Add another turn + multi-run local comparison Evidence and verify fallback to deterministic_only on LLM error.
    journal::record(
        &root,
        &mut row,
        Kind::User,
        json!({"text": "第五轮：对比 #5 与 #7"}),
    )
    .unwrap();
    let ev3 = document::record(
        &root,
        &mut row,
        vec![
            sample_run(5, 15120.0, 3390.0, false),
            sample_run(7, 16000.0, 2100.0, false),
        ],
        "local",
    )
    .unwrap();
    let ev3_seq = ev3["seq"].as_u64().unwrap();
    let ev3_block = ledger::evidence_block(ev3_seq, &ev3).unwrap();
    assert!(ev3_block.contains("百分点"));
    journal::record(
        &root,
        &mut row,
        Kind::Assistant,
        json!({"text": "已查看 #7"}),
    )
    .unwrap();
    journal::record(
        &root,
        &mut row,
        Kind::User,
        json!({"text": "第六轮：确认方案"}),
    )
    .unwrap();
    journal::record(&root, &mut row, Kind::Assistant, json!({"text": "确认"})).unwrap();

    let plan2 = compaction::plan(&row, 42_000, 1, 1, true).unwrap().unwrap();
    assert_eq!(plan2.evidence_seqs, vec![ev1_seq, ev2_seq, ev3_seq]);
    let bad_net = Fake::new(vec!["data: {\"error\":{\"message\":\"boom\"}}\n\n".into()]);
    let c2 = compaction::run(
        &root,
        &mut row,
        &plan2,
        "manual",
        Some((&bad_net, &service().service, &secret(), &Abort::new())),
    )
    .unwrap()
    .unwrap();
    assert_eq!(c2.mode, "deterministic_only");
    assert_eq!(c2.evidence_seqs, vec![ev1_seq, ev2_seq, ev3_seq]);
    // Reload validates schema_version 3 compaction chain end-to-end.
    let reloaded2 = journal::access(&root, &row.id, &row.hash, None).unwrap();
    let built2 = context::preview(&reloaded2, None).unwrap();
    let anchor2 = built2.messages[0]["content"].as_str().unwrap();
    assert!(anchor2.contains("#3") && anchor2.contains("#5") && anchor2.contains("#7"));

    // 3) Tampered compaction payloads are rejected by compaction::validate.
    let bad_seq = json!({
        "format": "Compaction/v1",
        "first_kept_seq": 2,
        "evidence_seqs": [ev1_seq],
        "summary": "ok",
        "tokens_before": 100,
        "trigger": "manual",
        "mode": "deterministic_only"
    });
    assert!(compaction::validate(&reloaded2, reloaded2.seq + 1, &bad_seq).is_err());
    let bad_secret = json!({
        "format": "Compaction/v1",
        "first_kept_seq": reloaded2.seq + 1,
        "evidence_seqs": [ev1_seq],
        "summary": "leak sk-123456",
        "tokens_before": 100,
        "trigger": "manual",
        "mode": "llm_summary"
    });
    assert!(compaction::validate(&reloaded2, reloaded2.seq + 1, &bad_secret).is_err());

    // 4) Pure-text thread without evidence refuses empty deterministic wipe,
    //    and huge first turn + short follow-ups still makes forward progress.
    let mut text_only = journal::create(&root).unwrap();
    journal::record(
        &root,
        &mut text_only,
        Kind::User,
        json!({"text": "第一轮短问"}),
    )
    .unwrap();
    journal::record(
        &root,
        &mut text_only,
        Kind::Assistant,
        json!({"text": "大段说明".repeat(4500)}),
    )
    .unwrap();
    for i in 2..=4 {
        journal::record(
            &root,
            &mut text_only,
            Kind::User,
            json!({"text": format!("追问 {i}")}),
        )
        .unwrap();
        journal::record(
            &root,
            &mut text_only,
            Kind::Assistant,
            json!({"text": "简答"}),
        )
        .unwrap();
    }
    let big_plan = compaction::plan(
        &text_only,
        compaction::AUTO_COMPACT_TOKENS + 100,
        compaction::KEEP_RECENT_TOKENS,
        compaction::MIN_KEPT_USER_TURNS,
        false,
    )
    .unwrap()
    .expect("huge first reply must still advance cut point");
    assert!(big_plan.first_kept_seq > 2);
    // Offline deterministic compaction with zero evidence and no summary refuses to wipe text.
    let skipped = compaction::run(&root, &mut text_only, &big_plan, "manual", None).unwrap();
    assert!(skipped.is_none());

    // 5) Ledger index distinguishes unverified vs rejected vs eligible vs nu_only.
    let mut gate_row = journal::create(&root).unwrap();
    let mut unverified_run = sample_run(9, 1000.0, 50.0, false);
    unverified_run["eligibility"] = json!("unverified");
    unverified_run["converged"] = Value::Null;
    document::record(&root, &mut gate_row, vec![unverified_run], "binding").unwrap();
    assert!(ledger::ledger_index(&gate_row).unwrap().contains("未核实"));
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
    assert_eq!(
        updated.find("openai").unwrap().service.protocol,
        Protocol::OpenaiChatCompletions
    );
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
        assert_eq!(defs.len(), 8);
        for (d, k) in defs.iter().zip(tools::NAMES) {
            let f = if mode { d } else { &d["function"] };
            assert_eq!(f["name"], k);
            assert_eq!(f["parameters"]["additionalProperties"], false);
            if k == "propose_sweep" {
                assert_eq!(
                    f["parameters"]["required"],
                    json!(["base_kind", "parameter", "mode"])
                );
            }
        }
    }
}

#[test]
fn memory_lifecycle_guards_and_auto_solve_policy() {
    use crate::harness::{memory, proposal::Proposal};
    let root = paths().v1.join("memory-test");
    std::fs::create_dir_all(root.join("harness")).unwrap();

    // 1) Initial defaults: disabled, empty, zero overhead.
    let v0 = memory::load_view(&root).unwrap();
    assert!(!v0.enabled && v0.content.is_empty() && v0.health == "ok");
    let a0 = memory::load_active(&root).unwrap();
    assert!(
        a0.snapshot.is_none() && a0.warning.is_none() && a0.fingerprint.starts_with("disabled:")
    );

    // 2) Save valid template with enabled=true -> immediately active and enters L1 only.
    let v1 = memory::save(&root, true, memory::TEMPLATE.into(), v0.digest.clone()).unwrap();
    assert!(v1.enabled && v1.health == "ok" && v1.bytes == memory::TEMPLATE.len());
    let a1 = memory::load_active(&root).unwrap();
    assert!(a1.snapshot.is_some() && a1.warning.is_none());

    // Build prompt with active memory: L0 static instructions stay unchanged, L1 receives memory.
    let threads_root = root.join("threads");
    let mut row = journal::create(&threads_root).unwrap();
    journal::record(
        &threads_root,
        &mut row,
        Kind::User,
        json!({"text": "对比 #1"}),
    )
    .unwrap();
    let p_off = context::build(&row, &[], None, None).unwrap();
    let p_on = context::build(&row, &[], None, a1.snapshot.as_ref()).unwrap();
    assert_eq!(p_off.instructions, p_on.instructions);
    assert_eq!(p_off.cache_key, p_on.cache_key);
    assert!(p_on.messages[0]["content"]
        .as_str()
        .unwrap()
        .contains("显式工程偏好"));
    // Journal on disk never embeds memory.md text.
    let disk = std::fs::read_to_string(threads_root.join(&row.id).join("thread.jsonl")).unwrap();
    assert!(!disk.contains("常用单位与表达"));

    // 3) Toggle disabled keeps content intact on disk and stops injection immediately.
    let v2 = memory::save(&root, false, v1.content.clone(), v1.digest.clone()).unwrap();
    assert!(!v2.enabled && v2.content == memory::TEMPLATE);
    assert!(memory::load_active(&root).unwrap().snapshot.is_none());
    let v3 = memory::save(&root, true, v2.content.clone(), v2.digest.clone()).unwrap();

    // 4) Size cap (4 KiB) and privacy/ID filters reject unsafe saves (including prefixed IDs and tabs).
    assert!(memory::save(
        &root,
        true,
        "a".repeat(memory::MAX_BYTES + 1),
        v3.digest.clone()
    )
    .is_err());
    for bad in [
        "不要泄露 sk-secret-123",
        "文件在 ../private/a.txt",
        "Bearer\tsecret-token",
        "Basic\tdXNlcjpwYXNz",
        "参考 id-00000000-0000-4000-8000-000000000001",
        &format!("sha256-{}", "a".repeat(64)),
    ] {
        assert!(
            memory::save(&root, true, bad.into(), v3.digest.clone()).is_err(),
            "should reject unsafe memory: {bad}"
        );
    }

    // 5) External edit conflict protection covers BOTH memory.md and memory.json,
    //    and distinguishes equal-length oversized files.
    let md_path = root.join("harness/memory.md");
    let meta_path = root.join("harness/memory.json");
    std::fs::write(&meta_path, r#"{"version":1,"enabled":false}"#).unwrap();
    assert!(
        memory::save(&root, true, v3.content.clone(), v3.digest.clone())
            .unwrap_err()
            .contains("外部修改")
    );
    let after_meta_off = memory::load_view(&root).unwrap();
    assert!(!after_meta_off.enabled);
    let reenabled = memory::save(
        &root,
        true,
        after_meta_off.content.clone(),
        after_meta_off.digest.clone(),
    )
    .unwrap();
    assert!(reenabled.enabled);

    std::fs::write(&md_path, "外部记事本改过的内容\n").unwrap();
    assert!(
        memory::save(&root, true, "界面旧草稿".into(), reenabled.digest.clone())
            .unwrap_err()
            .contains("外部修改")
    );
    let refreshed = memory::load_view(&root).unwrap();
    assert_eq!(refreshed.content, "外部记事本改过的内容\n");

    // 6) Corrupt / unsafe / array-JSON / >64 KiB external edits degrade safely and remain recoverable.
    std::fs::write(&meta_path, "[1,true]").unwrap();
    let bad_meta = memory::load_active(&root).unwrap();
    assert!(!bad_meta.enabled && bad_meta.snapshot.is_none() && bad_meta.warning.is_some());
    std::fs::write(&meta_path, r#"{"version":1,"enabled":true}"#).unwrap();

    std::fs::write(&md_path, "外部写入 sk-leaked-token\n").unwrap();
    let unsafe_active = memory::load_active(&root).unwrap();
    assert!(unsafe_active.snapshot.is_none() && unsafe_active.warning.is_some());
    let unsafe_view = memory::load_view(&root).unwrap();
    assert_eq!(unsafe_view.health, "invalid");
    assert!(unsafe_view.content.contains("sk-leaked-token"));

    std::fs::write(&md_path, [0xffu8, 0xfe, 0x00]).unwrap();
    let bad_utf8 = memory::load_active(&root).unwrap();
    assert!(bad_utf8.snapshot.is_none() && bad_utf8.warning.is_some());

    // Equal-length oversized files (4097 B) must yield distinct digests so external edits are caught.
    std::fs::write(&md_path, "a".repeat(memory::MAX_BYTES + 1)).unwrap();
    let over_a = memory::load_view(&root).unwrap();
    std::fs::write(&md_path, "b".repeat(memory::MAX_BYTES + 1)).unwrap();
    let over_b = memory::load_view(&root).unwrap();
    assert_ne!(over_a.digest, over_b.digest);

    // A >64 KiB plain file (65537 B) must still be clearable/recoverable via save().
    std::fs::write(&md_path, "x".repeat(65537)).unwrap();
    let huge_view = memory::load_view(&root).unwrap();
    assert_eq!(huge_view.health, "invalid");
    let clean = memory::save(&root, true, "压降优先用 kPa\n".into(), huge_view.digest).unwrap();
    assert_eq!(clean.health, "ok");
    assert!(memory::load_active(&root).unwrap().snapshot.is_some());

    // 7) Fail-closed disabling: if memory.json is locked while disabling, memory.md stays untouched.
    {
        use std::os::windows::fs::OpenOptionsExt;
        let _lock = std::fs::OpenOptions::new()
            .read(true)
            .share_mode(1) // FILE_SHARE_READ only: blocks replace/delete
            .open(&meta_path)
            .unwrap();
        let before_fail = memory::load_view(&root).unwrap();
        assert!(memory::save(
            &root,
            false,
            "不应被激活的新草稿\n".into(),
            before_fail.digest
        )
        .is_err());
    }
    assert_eq!(
        std::fs::read_to_string(&md_path).unwrap(),
        "压降优先用 kPa\n"
    );

    // 8) Safe reveal target holds single-link handle and rejects hardlinks.
    {
        let (_pin, _leaf, revealed) = memory::reveal_target(&root).unwrap();
        assert!(revealed.ends_with("memory.md"));
    }
    let alias = root.join("harness/memory-hardlink.md");
    std::fs::hard_link(&md_path, &alias).unwrap();
    assert!(memory::reveal_target(&root).is_err());
    assert!(memory::load_active(&root).unwrap().snapshot.is_none());
    std::fs::remove_file(&alias).unwrap();
    assert!(memory::reveal_target(&root).is_ok());

    // 9) Echo scrubbing prevents active preferences from leaking into journal/exports.
    let active_snap = context::MemorySnapshot {
        content: "## 分析关注重点\n- 空气水工况压降控制在 2.5 kPa 以内\n".into(),
    };
    let echoed = "按你的要求：空气水工况压降控制在 2.5 kPa 以内，建议调整速度。";
    let scrubbed = memory::scrub_echo(echoed, Some(&active_snap));
    assert!(!scrubbed.contains("空气水工况压降控制在 2.5 kPa 以内"));
    assert!(scrubbed.contains("建议调整速度"));

    // 10) Auto-solve preset drift guard: requires unique positive preset + user-quoted change.
    let mut card = Proposal {
        preset: "shanghai-2d".into(),
        sources: Default::default(),
        snapshot: json!({
            "config": {"fluid_A": {"type": "air"}, "fluid_B": {"type": "water"}},
            "grid": {"cell_count": 4000},
            "report": {"warnings": []}
        }),
        proposal_hash: "d".repeat(64),
    };
    assert!(policy::automatic_with_memory(
        &card,
        "跑一个默认算例",
        false
    ));
    // Empty changes (no "你说的") must fall back to confirmation card when memory is active.
    assert!(!policy::automatic_with_memory(
        &card,
        "用上海 2D 算一下",
        true
    ));
    card.sources.insert(
        "fluid_A.u_mps".into(),
        json!({"origin": "你说的", "quote": "22 m/s"}),
    );
    assert!(!policy::automatic_with_memory(
        &card,
        "跑一个默认算例",
        true
    ));
    assert!(!policy::automatic_with_memory(
        &card,
        "不要用 shanghai-2d，换一个",
        true
    ));
    assert!(!policy::automatic_with_memory(&card, "不要用 AIR-2D", true));
    assert!(policy::automatic_with_memory(
        &card,
        "用上海 2D 算一下 22 m/s",
        true
    ));
    assert!(policy::automatic_with_memory(
        &card,
        "用 shanghai-2d 算空气和水 22 m/s",
        true
    ));
    assert!(policy::automatic_with_memory(
        &card,
        "用上海 2D 算空气和水 22 m/s",
        true
    ));
    assert!(!policy::automatic_with_memory(
        &card,
        "用上海 3D 算一下 22 m/s",
        true
    ));
    // Ambiguous dual-preset prompt must require confirmation.
    assert!(!policy::automatic_with_memory(
        &card,
        "用 shanghai-2d 或 air-2d 算 22 m/s",
        true
    ));
}

#[test]
fn sweep_linspace_gate_journal_lease_and_guards() {
    use crate::harness::{
        proposal::{self, Change, Proposal},
        sweep::{self, SweepGate, SweepLease, SweepPointPlan, SweepPointView, SweepProposal},
    };

    // 1) Fixed-point decimal linspace produces exact strings without IEEE-754 tail drift.
    let pts = sweep::generate_linspace_quotes("0.4 mm", "0.8 mm", Some(3), None).unwrap();
    assert_eq!(pts, vec!["0.4 mm", "0.6 mm", "0.8 mm"]);
    let by_step =
        sweep::generate_linspace_quotes("0.4 mm", "0.8 mm", None, Some("0.2 mm")).unwrap();
    assert_eq!(by_step, vec!["0.4 mm", "0.6 mm", "0.8 mm"]);
    let desc = sweep::generate_linspace_quotes("30 m/s", "15 m/s", Some(4), None).unwrap();
    assert_eq!(desc, vec!["30 m/s", "25 m/s", "20 m/s", "15 m/s"]);
    assert!(sweep::generate_linspace_quotes("10 m/s", "10 m/s", Some(2), None).is_err());
    assert!(sweep::generate_linspace_quotes("10 m/s", "20 m/s", Some(9), None).is_err());
    assert!(sweep::generate_linspace_quotes("10 m/s", "20 K", Some(3), None).is_err());
    assert!(sweep::generate_linspace_quotes("0.4 mm", "0.8 mm", None, Some("0.3 mm")).is_err());

    // 2) Guard against downgrading multi-value shared-unit sweeps into a single propose_case.
    let mut cfg = crate::engine::fixture("shanghai-2d");
    let mut src = std::collections::BTreeMap::new();
    for prompt in [
        "用上海 2D 把速度按 15、20、25 m/s 扫一下",
        "扫 15～25 m/s",
        "用上海 2D 算 15—25 m/s",
        "用上海 2D 分别计算 15、20 以及 25 m/s",
        "计算速度 15 20 25 m/s",
        "用上海 2D 算 15 TO 25 m/s",
        "速度 15 或取 25 m/s",
    ] {
        let multi_err = proposal::assign(
            &mut cfg,
            &mut src,
            &[Change {
                field: "a_velocity".into(),
                quote: "25 m/s".into(),
            }],
            Some(prompt),
        )
        .unwrap_err();
        assert!(
            multi_err.contains("propose_sweep"),
            "expected downgrade rejection for: {prompt}"
        );
    }
    let auto_card = Proposal {
        preset: "shanghai-2d".into(),
        sources: std::collections::BTreeMap::from([(
            "fluid_A.u_mps".into(),
            json!({"origin": "你说的", "quote": "25 m/s"}),
        )]),
        snapshot: json!({
            "config": {"fluid_A": {"type": "air"}, "fluid_B": {"type": "water"}},
            "grid": {"cell_count": 4000},
            "report": {"warnings": []}
        }),
        proposal_hash: "e".repeat(64),
    };
    assert!(!sweep::allow_single_auto(
        &auto_card,
        "用上海 2D 扫一下 25 m/s",
        false
    ));
    assert!(!sweep::allow_single_auto(
        &auto_card,
        "扫 15～25 m/s",
        false
    ));
    assert!(!sweep::allow_single_auto(
        &auto_card,
        "用上海 2D 算 15～25 m/s",
        false
    ));
    assert!(!sweep::allow_single_auto(
        &auto_card,
        "用上海 2D 分别计算 15、20 以及 25 m/s",
        false
    ));
    assert!(!sweep::allow_single_auto(
        &auto_card,
        "计算速度 15 20 25 m/s",
        false
    ));
    assert!(!sweep::allow_single_auto(
        &auto_card,
        "用上海 2D 算 15 TO 25 m/s",
        false
    ));
    assert!(!sweep::allow_single_auto(
        &auto_card,
        "速度 15 或取 25 m/s",
        false
    ));
    assert!(sweep::allow_single_auto(
        &auto_card,
        "用上海 2D 计算 25 m/s",
        false
    ));

    // 2b) Local-group unit matching, compact "20m/s" unconsumed check, clause side affinity,
    //     count boundary & Chinese numeral checks, NBSP/Unicode-case/trailing-space parity, and large-step guard.
    assert!(!context::safe("Bearer\u{00A0}secret-token"));
    assert!(!context::safe("s\u{212A}-secret"));
    assert!(context::safe("Bearer "));
    let mut rem = "温度 25 ℃，速度 15、20 m/s".to_owned();
    assert!(
        sweep::consume_quote_or_shared(&mut rem, "温度 25 ℃，速度 15、20 m/s", "25 m/s").is_err()
    );
    assert!(
        sweep::consume_quote_or_shared(&mut rem, "温度 25 ℃，速度 15、20 m/s", "15 ℃").is_err()
    );
    assert!(
        sweep::consume_quote_or_shared(&mut rem, "温度 25 ℃，速度 15、20 m/s", "15 m/s").is_ok()
    );
    assert!(
        sweep::consume_quote_or_shared(&mut rem, "温度 25 ℃，速度 15、20 m/s", "20 m/s").is_ok()
    );
    assert!(sweep::ensure_no_unconsumed_quantities(&rem, "温度 25 ℃，速度 15、20 m/s").is_err());
    assert!(sweep::consume_quote_or_shared(&mut rem, "温度 25 ℃，速度 15、20 m/s", "25 ℃").is_ok());
    assert!(sweep::ensure_no_unconsumed_quantities(&rem, "温度 25 ℃，速度 15、20 m/s").is_ok());

    // Compact unit without space ("20m/s") must not be skipped!
    let compact_src = "用上海 2D 扫 15m/s、20m/s、25m/s";
    let mut compact_rem = compact_src.to_owned();
    assert!(sweep::consume_quote_or_shared(&mut compact_rem, compact_src, "15 m/s").is_ok());
    assert!(sweep::consume_quote_or_shared(&mut compact_rem, compact_src, "25 m/s").is_ok());
    assert!(sweep::ensure_no_unconsumed_quantities(&compact_rem, compact_src).is_err());

    // Clause-level side affinity rejects sweeping B-side as a_velocity.
    let b_side_prompt = "用上海 2D 把 B 侧速度按 15、20 m/s 扫一下";
    let mut b_rem = b_side_prompt.to_owned();
    let span_15 = sweep::consume_quote_or_shared(&mut b_rem, b_side_prompt, "15 m/s").unwrap();
    let mut links = Vec::new();
    assert!(sweep::check_local_affinity(b_side_prompt, span_15, "a_velocity", &mut links).is_err());
    assert!(sweep::check_local_affinity(b_side_prompt, span_15, "b_velocity", &mut links).is_ok());

    // Dropped middle item "20" in "15、20、25 m/s" must be caught.
    let orig_list = "用上海 2D 扫速度 15、20、25 m/s";
    let mut rem_list = orig_list.to_owned();
    assert!(sweep::consume_quote_or_shared(&mut rem_list, orig_list, "15 m/s").is_ok());
    assert!(sweep::consume_quote_or_shared(&mut rem_list, orig_list, "25 m/s").is_ok());
    assert!(sweep::ensure_no_unconsumed_quantities(&rem_list, orig_list).is_err());

    // Explicit counts (Arabic + Chinese, including >8 & "共十二"), while ignoring ordinals ("第一点做基准").
    assert_eq!(
        sweep::extract_explicit_counts("扫 15～25 m/s，12 个点"),
        vec![12]
    );
    assert_eq!(
        sweep::extract_explicit_counts("扫 15～25 m/s，十二点"),
        vec![12]
    );
    assert_eq!(
        sweep::extract_explicit_counts("扫 15～25 m/s，共十二"),
        vec![12]
    );
    assert_eq!(
        sweep::extract_explicit_counts("用第一点做基准把速度按 15、20 m/s 扫一下"),
        Vec::<usize>::new()
    );
    assert!(sweep::verify_count_in_text("扫 15～25 m/s，12 个点", 2).is_err());
    assert!(sweep::verify_count_in_text("扫 15～25 m/s，共十二", 2).is_err());
    assert!(sweep::verify_count_in_text("扫 15～25 m/s，共 25 组", 2).is_err());
    assert!(sweep::verify_count_in_text("扫 15～25 m/s，共 5 个点", 5).is_ok());
    assert!(sweep::generate_linspace_quotes(
        "0.000001 mm",
        "1000000 mm",
        None,
        Some("0.000001 mm")
    )
    .is_err());
    let resp_tools = crate::harness::tools::schemas(true);
    let sweep_schema = resp_tools
        .iter()
        .find(|t| t["name"] == "propose_sweep")
        .unwrap();
    assert_eq!(sweep_schema["strict"], false);

    // 3) Kind::Sweep v4 journal chain + SweepGate single-use approval + replay rejection.
    let root = paths().v1.join("sweep-test");
    let mut row = journal::create(&root).unwrap();
    let sweep_id = uuid().unwrap();
    let p0_hash = "1".repeat(64);
    let p1_hash = "2".repeat(64);
    let p2_hash = "3".repeat(64);
    let sweep_hash = "4".repeat(64);
    let plan = SweepProposal {
        sweep_id: sweep_id.clone(),
        sweep_hash: sweep_hash.clone(),
        base_kind: "preset".into(),
        base_label: "上海 2D".into(),
        base_preset: Some("shanghai-2d".into()),
        base_run: None,
        base_changes: vec![],
        auto_grid: true,
        parameter: "a_velocity".into(),
        parameter_label: "A 入口速度".into(),
        mode: "values".into(),
        points: vec![
            SweepPointPlan {
                view: SweepPointView {
                    index: 0,
                    label: "15 m/s".into(),
                    proposal_hash: p0_hash,
                    actual_shape: vec![132, 31],
                    cell_count: 4092,
                    warning_count: 0,
                    warnings: vec![],
                },
                snapshot: json!({"config": {}}),
            },
            SweepPointPlan {
                view: SweepPointView {
                    index: 1,
                    label: "20 m/s".into(),
                    proposal_hash: p1_hash,
                    actual_shape: vec![132, 31],
                    cell_count: 4092,
                    warning_count: 0,
                    warnings: vec![],
                },
                snapshot: json!({"config": {}}),
            },
            SweepPointPlan {
                view: SweepPointView {
                    index: 2,
                    label: "25 m/s".into(),
                    proposal_hash: p2_hash,
                    actual_shape: vec![132, 31],
                    cell_count: 4092,
                    warning_count: 0,
                    warnings: vec![],
                },
                snapshot: json!({"config": {}}),
            },
        ],
        total_cells: 12276,
    };
    journal::record(&root, &mut row, Kind::Sweep, plan.event_payload()).unwrap();
    let mut gate = SweepGate::default();
    let offer = gate.offer(&row, 1, plan).unwrap();
    let token = offer["sweep_token"].as_str().unwrap().to_owned();
    assert!(gate.peek(&row, 1).is_some());
    // Reject wrong token, < 2 points, unsorted indices, invalid failure policy.
    assert!(gate
        .consume(
            &row,
            1,
            &sweep_id,
            &sweep_hash,
            "bad-token",
            vec![0, 1],
            "stop_on_error".into()
        )
        .is_err());
    assert!(gate
        .consume(
            &row,
            1,
            &sweep_id,
            &sweep_hash,
            &token,
            vec![0],
            "stop_on_error".into()
        )
        .is_err());
    assert!(gate
        .consume(
            &row,
            1,
            &sweep_id,
            &sweep_hash,
            &token,
            vec![2, 0],
            "stop_on_error".into()
        )
        .is_err());
    let approved = gate
        .consume(
            &row,
            1,
            &sweep_id,
            &sweep_hash,
            &token,
            vec![0, 2],
            "continue_on_error".into(),
        )
        .unwrap();
    // Single-use token: second consume must fail.
    assert!(gate
        .consume(
            &row,
            1,
            &sweep_id,
            &sweep_hash,
            &token,
            vec![0, 2],
            "stop_on_error".into()
        )
        .is_err());
    journal::record(
        &root,
        &mut row,
        Kind::Sweep,
        json!({
            "format": "Sweep/v1",
            "phase": "approved",
            "sweep_id": approved.plan.sweep_id,
            "sweep_hash": approved.plan.sweep_hash,
            "selected_indices": approved.selected_indices,
            "failure_policy": approved.failure_policy,
            "point_requests": approved.point_requests,
        }),
    )
    .unwrap();
    // Full journal reload via open_latest validates v4 Sweep chain and exact approved point slot.
    let reloaded = journal::open_latest(&root, &row.id).unwrap();
    assert_eq!(reloaded.seq, row.seq);
    let p0_hash_chk = "1".repeat(64);
    assert!(sweep::verify_approved_point(
        &reloaded,
        &sweep_id,
        &sweep_hash,
        0,
        0,
        &p0_hash_chk,
        &approved.point_requests[0]
    )
    .is_ok());
    assert!(sweep::verify_approved_point(
        &reloaded,
        &sweep_id,
        &sweep_hash,
        1,
        2,
        &"3".repeat(64),
        &approved.point_requests[0]
    )
    .is_err());
    assert!(sweep::verify_approved_point(
        &reloaded,
        &sweep_id,
        &"f".repeat(64),
        0,
        0,
        &p0_hash_chk,
        &approved.point_requests[0]
    )
    .is_err());
    assert!(sweep::verify_approved_point(
        &reloaded,
        &sweep_id,
        &sweep_hash,
        0,
        0,
        &p0_hash_chk,
        &uuid().unwrap()
    )
    .is_err());
    // Duplicate approval and malformed payloads (strict parity with Python thread_index.py).
    assert!(sweep::validate_event(
        &reloaded,
        &json!({
            "format": "Sweep/v1",
            "phase": "approved",
            "sweep_id": approved.plan.sweep_id,
            "sweep_hash": approved.plan.sweep_hash,
            "selected_indices": [0, 1],
            "failure_policy": "stop_on_error",
            "point_requests": [uuid().unwrap(), uuid().unwrap()],
        })
    )
    .is_err());
    let dup_req = uuid().unwrap();
    let fresh_sid = uuid().unwrap();
    let base_prop = json!({
        "format": "Sweep/v1",
        "phase": "proposed",
        "sweep_id": fresh_sid,
        "sweep_hash": "5".repeat(64),
        "base_kind": "preset",
        "base_label": "上海 2D",
        "base_preset": "shanghai-2d",
        "base_run": null,
        "base_changes": [],
        "auto_grid": true,
        "parameter": "a_velocity",
        "parameter_label": "A 入口速度",
        "mode": "values",
        "points": [
            {"index": 0, "label": "15 m/s", "proposal_hash": "6".repeat(64), "actual_shape": [10, 10], "cell_count": 100, "warning_count": 0, "warnings": []},
            {"index": 1, "label": "20 m/s", "proposal_hash": "7".repeat(64), "actual_shape": [10, 10], "cell_count": 100, "warning_count": 0, "warnings": []}
        ],
        "total_cells": 200
    });
    assert!(sweep::validate_event(&reloaded, &base_prop).is_ok());
    // Missing actual_shape
    let mut bad = base_prop.clone();
    bad["points"][0]
        .as_object_mut()
        .unwrap()
        .remove("actual_shape");
    assert!(sweep::validate_event(&reloaded, &bad).is_err());
    // Out-of-order point index
    let mut bad = base_prop.clone();
    bad["points"][0]["index"] = json!(1);
    bad["points"][1]["index"] = json!(0);
    assert!(sweep::validate_event(&reloaded, &bad).is_err());
    // Contradictory preset base
    let mut bad = base_prop.clone();
    bad["auto_grid"] = json!(false);
    assert!(sweep::validate_event(&reloaded, &bad).is_err());
    // Unsafe label (sk- and NBSP Bearer) + 11 CJK chars (33 UTF-8 bytes > 32 limit)
    let mut bad = base_prop.clone();
    bad["points"][0]["label"] = json!("sk-leaked-secret");
    assert!(sweep::validate_event(&reloaded, &bad).is_err());
    let mut bad = base_prop.clone();
    bad["points"][0]["label"] = json!("Bearer\u{00A0}secret");
    assert!(sweep::validate_event(&reloaded, &bad).is_err());
    let mut bad = base_prop.clone();
    bad["parameter_label"] = json!("温".repeat(11));
    assert!(sweep::validate_event(&reloaded, &bad).is_err());
    // Extra field in base_run must be rejected.
    let mut bad = base_prop.clone();
    bad["base_kind"] = json!("run");
    bad["base_preset"] = Value::Null;
    bad["auto_grid"] = json!(false);
    bad["base_run"] = json!({
        "number": 1,
        "job_id": uuid().unwrap(),
        "row_version": 1,
        "expected_result_id": null,
        "expected_sha256": null,
        "extra": "not-allowed"
    });
    assert!(sweep::validate_event(&reloaded, &bad).is_err());
    // Product mismatch
    let mut bad = base_prop.clone();
    bad["points"][0]["cell_count"] = json!(101);
    bad["total_cells"] = json!(201);
    assert!(sweep::validate_event(&reloaded, &bad).is_err());
    // Duplicate point_requests in approved AND cross-sweep reused request_id must be rejected.
    let mut temp_row = journal::create(&root).unwrap();
    journal::record(&root, &mut temp_row, Kind::Sweep, base_prop.clone()).unwrap();
    assert!(sweep::validate_event(
        &temp_row,
        &json!({
            "format": "Sweep/v1",
            "phase": "approved",
            "sweep_id": fresh_sid,
            "sweep_hash": "5".repeat(64),
            "selected_indices": [0, 1],
            "failure_policy": "stop_on_error",
            "point_requests": [dup_req, dup_req],
        })
    )
    .is_err());
    journal::record(&root, &mut row, Kind::Sweep, base_prop).unwrap();
    assert!(sweep::validate_event(
        &row,
        &json!({
            "format": "Sweep/v1",
            "phase": "approved",
            "sweep_id": fresh_sid,
            "sweep_hash": "5".repeat(64),
            "selected_indices": [0, 1],
            "failure_policy": "stop_on_error",
            "point_requests": [approved.point_requests[0], uuid().unwrap()],
        })
    )
    .is_err());

    // Sweep point Kind::Approved validation: mismatched slot hash, automatic=true, and duplicate slot are rejected.
    assert!(sweep::validate_point_approved(
        &reloaded,
        &json!({
            "proposal_hash": "2".repeat(64),
            "request_id": approved.point_requests[0],
            "automatic": false
        })
    )
    .is_err());
    assert!(sweep::validate_point_approved(
        &reloaded,
        &json!({
            "proposal_hash": p0_hash_chk,
            "request_id": approved.point_requests[0],
            "automatic": true
        })
    )
    .is_err());
    journal::record(
        &root,
        &mut row,
        Kind::Approved,
        json!({
            "proposal_hash": p0_hash_chk,
            "request_id": approved.point_requests[0],
            "automatic": false
        }),
    )
    .unwrap();
    // Second Kind::Approved for the same sweep point slot must be rejected by both record() and validate_point_approved().
    assert!(journal::record(
        &root,
        &mut row,
        Kind::Approved,
        json!({
            "proposal_hash": p0_hash_chk,
            "request_id": approved.point_requests[0],
            "automatic": false
        }),
    )
    .is_err());

    // 4) Session-level SweepLease mutex, close-gap freeze/unfreeze, monotonic seq, and targeted stop.
    let mut lease = SweepLease::default();
    assert!(!lease.is_active());
    let snap = lease.try_begin(&approved).unwrap();
    assert_eq!(snap.total, 2);
    assert!(snap.seq >= 1);
    assert!(lease.is_active());
    assert!(lease.try_begin(&approved).is_err());
    assert!(lease.freeze_for_close().is_some());
    assert!(lease.frozen_for_close);
    lease.unfreeze_after_cancel_close();
    assert!(!lease.frozen_for_close);
    assert!(lease.request_stop(Some(("other-id", 1))).is_none());
    assert!(lease.request_stop(Some((&sweep_id, 99))).is_none());
    let (stop_snap, _, was_submitting, stop_dl) = lease.request_stop(Some((&sweep_id, 1))).unwrap();
    assert!(!was_submitting);
    assert_eq!(lease.stop_deadline, Some(stop_dl));
    assert!(stop_snap.seq > snap.seq);
    assert_eq!(stop_snap.state, "stopping");
    assert!(lease.stop_requested);

    // 5) Ledger includes cell, wall, and mass-flow axes so sweeps never lose independent variable.
    let mut run_mass = sample_run(8, 9800.0, 1100.0, false);
    run_mass["inlets"]["A"]["control"] = json!("mass");
    run_mass["inlets"]["A"]["mass_flow_kg_s"] = json!(0.025);
    let ev = document::record(&root, &mut row, vec![run_mass], "binding").unwrap();
    let ev_seq = ev["seq"].as_u64().unwrap();
    let block = ledger::evidence_block(ev_seq, &ev).unwrap();
    assert!(block.contains("cell=6mm wall=0.6mm"));
    assert!(block.contains("m=0.025kg/s"));
    let table = ledger::ledger_table(&row, &[ev_seq]).unwrap();
    assert!(table.contains("cell=6mm wall=0.6mm"));
    assert!(table.contains("m=0.025kg/s"));
}
