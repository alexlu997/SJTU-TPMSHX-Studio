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
        id: "deepseek-chat".into(),
        display_name: "deepseek-chat".into(),
        reasoning: false,
        reasoning_effort: None,
    });
    entry.service.model = "deepseek-chat".into();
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
    assert!(input[0].get("reasoning_content").is_none());
    let b = provider::turn(&net, &s, &secret(), &token, &req(&input), &mut |s| {
        emit.push_str(s)
    })
    .unwrap();
    assert_eq!(emit, "回答中文问题");
    assert_eq!(b.text, emit);
    let log = net.1.lock().unwrap();
    assert!(!log[1].to_string().contains(PRIVATE));
    assert_eq!(log[0]["thinking"]["type"], "disabled");
    assert_eq!(log[0]["stream_options"], json!({"include_usage": true}));
    for request in &*log {
        assert_eq!(request["tools"].as_array().unwrap().len(), 17);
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
fn tool_capability_matches_the_active_turn_guard() {
    use crate::harness::profile::Model;
    let root = paths().v1.join("capability-test");
    std::fs::create_dir_all(&root).unwrap();
    let mut settings = Settings::load(&root).unwrap();
    assert_eq!(
        settings.view(&root).unwrap()["tool_capability"]["allowed"],
        false
    );
    for (provider, model, effort, protocol, allowed) in [
        (
            "deepseek",
            "deepseek-reasoner",
            None,
            Protocol::OpenaiChatCompletions,
            false,
        ),
        (
            "deepseek",
            "deepseek-chat",
            None,
            Protocol::OpenaiChatCompletions,
            true,
        ),
        (
            "openai",
            "gpt-6.3-astra",
            None,
            Protocol::OpenaiChatCompletions,
            false,
        ),
        (
            "openai",
            "gpt-6.2",
            Some("max"),
            Protocol::OpenaiChatCompletions,
            false,
        ),
        (
            "openai",
            "gpt-6.3-astra",
            Some("max"),
            Protocol::OpenaiResponses,
            true,
        ),
    ] {
        settings.active = provider.into();
        let service = &mut settings
            .services
            .iter_mut()
            .find(|entry| entry.service.provider_id == provider)
            .unwrap()
            .service;
        service.protocol = protocol;
        service.model = model.into();
        service.models = vec![Model {
            id: model.into(),
            display_name: model.into(),
            reasoning: effort.is_some(),
            reasoning_effort: effort.map(str::to_owned),
        }];
        let guard = service.check_turn_protocol();
        assert_eq!(guard.is_ok(), allowed);
        let view = settings.view(&root).unwrap();
        let cap = &view["tool_capability"];
        assert_eq!(cap["allowed"], allowed);
        if let Err(reason) = guard {
            assert_eq!(cap["reason"], reason);
            assert!(!cap["fix_hint"].as_str().unwrap().is_empty());
        } else {
            assert_eq!(cap, &json!({"allowed":true}));
        }
        assert!(json!(settings).get("tool_capability").is_none());
    }
}

#[test]
fn thread_open_accepts_only_one_optional_hash() {
    use super::ThreadAction;
    for (action, hash) in [
        (json!({"kind":"open","id":"t"}), None),
        (
            json!({"kind":"open","id":"t","expected_hash":"h"}),
            Some("h"),
        ),
        (json!({"kind":"open","id":"t","hash":"h"}), Some("h")),
    ] {
        let ThreadAction::Open { id, expected_hash } = serde_json::from_value(action).unwrap()
        else {
            panic!()
        };
        assert_eq!(id, "t");
        assert_eq!(expected_hash.as_deref(), hash);
    }
    assert!(serde_json::from_value::<ThreadAction>(
        json!({"kind":"open","id":"t","hash":"a","expected_hash":"b"})
    )
    .is_err());
    assert!(serde_json::from_value::<ThreadAction>(json!({"kind":"clear","id":"t"})).is_err());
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
    let (validated, trial) = (worker.preview_slot(false), worker.preview_slot(true));
    let session = Session::default();
    session
        .active_generation
        .store(generation, std::sync::atomic::Ordering::Release);
    *session.worker.lock().await = Some(worker);
    let root = paths().v1.join("threads");
    let mut row = journal::create(&root).unwrap();
    let net = Arc::new(Fake::new(vec![
        tool("list_presets", "{}"),
        chat(
            json!({"content":"已按上海二维算例整理入口条件。"}),
            Value::Null,
        ) + &tool("propose_case", &args().to_string()),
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
        trace: Arc::new(|_| {}),
    };
    let mut gate = Gate::default();
    let msg = Message {
        id: row.id.clone(),
        hash: row.hash.clone(),
        request_id: uuid().unwrap(),
        provider_id: "deepseek".into(),
        text: QUESTION.into(),
        references: vec![],
        selected_studies: vec![],
        selected_picks: vec![],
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
    assert!(!net.1.lock().unwrap()[1].to_string().contains(PRIVATE));
    let mut w = session.current(generation).await.unwrap();
    assert_eq!(w.preview_slot(false), validated);
    assert_eq!(w.preview_slot(true), trial);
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
    assert_eq!(facts["calibration_evidence"]["stage"], "solved");
    assert_eq!(state["calibration_evidence"], facts["calibration_evidence"]);
    assert_eq!(
        facts["calibration_evidence"]["overall"]["status"],
        "extrapolated"
    );
    assert_eq!(facts["nu_only_applicability"], false);
    assert_eq!(
        crate::harness::sweep::history_base(&mut w, &r)
            .await
            .unwrap()["source"]["config_sha256"],
        facts["config_sha256"]
    );
    let index = w.thread_list().await.unwrap();
    assert_eq!(w.thread_hash(&row.id, None).await.unwrap(), row.hash);
    assert_eq!(
        w.thread_hash(&row.id, Some(&row.hash)).await.unwrap(),
        row.hash
    );
    assert!(w
        .thread_hash(&row.id, Some(&"0".repeat(64)))
        .await
        .unwrap_err()
        .contains("thread.stale"));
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
    assert!(ctx
        .messages
        .iter()
        .any(|m| m["role"] == "assistant" && m["content"] == "已按上海二维算例整理入口条件。"));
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
    session
        .reserve_run(generation, crate::engine::RUNNING_CLOSE)
        .unwrap();
    w.report_submit(
        &paused_key,
        &row.id,
        &snapshot.proposal_hash,
        &snapshot.snapshot,
        None,
    )
    .await
    .unwrap();
    w.control("pause", None).await.unwrap();
    assert_eq!(crate::tests::terminal(&mut w).await["state"], "paused");
    let parent = w.report_lookup(&paused_key).await.unwrap();
    w.control("detach", None).await.unwrap();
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
    session
        .reserve_run(generation, crate::engine::RUNNING_CLOSE)
        .unwrap();
    submission::faults(&mut w, &root, &snapshot).await;
}

fn extrapolated_calibration(stage: &str) -> Value {
    let reason = |side: &str| {
        json!({"target":"measurement","side":side,"code":"measurement_unverified",
            "observed":null,"reference":null,"unit":"1","count":1,"sample_index":null})
    };
    let make_side = |side: &str, fluid: &str| {
        json!({"fluid":fluid,"measured_match":false,"campaign_record_id":Value::Null,
            "resolved_u_mps":1.0,"drag":{"mode":"experimental","campaign":"water-air-hx-7-6","scope":"HX-effective","pressure_multiplier_applied":false,"sK":1.0,"sF_mode":"scalar","sF_or_range":1.0},
            "source_fluid":fluid,"thermal":{"base_model":"fixed","mode":"correlation","alpha_applied":false,"alpha":Value::Null,"parameter_version":Value::Null,"floor_rule":"none"},"reasons":[reason(side)]})
    };
    json!({"version":"CalibrationEvidence/v1","policy_id":"desktop_hx_v1","formula_version":"hx-ratio-inertia-v1","stage":stage,
        "resources_sha256":"a".repeat(64),"config_sha256":"b".repeat(64),
        "overall":{"status":"extrapolated","reasons":[reason("A"),reason("B")],"evidence_sha256":"c".repeat(64)},
        "sides":{"A":make_side("A","air"),"B":make_side("B","water")}})
}

fn synthetic_measured(stage: &str, record_id: Value) -> Value {
    let side = |id: &Value| {
        json!({"fluid":"air","topology":"Gyroid","measured_match":true,"campaign_record_id":id,
            "resolved_u_mps":1.0,"drag":{"mode":"experimental","pressure_multiplier_applied":false,"sK":1.0,"sF_mode":"scalar"},
            "source_fluid":"air","thermal":{"mode":"correlation"},"reasons":[]})
    };
    json!({"version":"CalibrationEvidence/v1","policy_id":"desktop_hx_v1","formula_version":"hx-ratio-inertia-v1","stage":stage,
        "resources_sha256":"a".repeat(64),"config_sha256":"b".repeat(64),
        "overall":{"status":"measured","reasons":[],"evidence_sha256":"c".repeat(64)},
        "sides":{"A":side(&record_id),"B":side(&record_id)}})
}

fn test_measured_pair() -> (Value, serde_json::Map<String, Value>) {
    let make_side = |id: &str| {
        json!({"fluid":"air","topology":"Gyroid","measured_match":true,"campaign_record_id":id,
            "resolved_u_mps":1.0,"drag":{"mode":"experimental","pressure_multiplier_applied":false,"sK":1.0,"sF_mode":"scalar"},
            "source_fluid":"air","thermal":{"mode":"correlation"},"reasons":[]})
    };
    let ev = json!({"version":"CalibrationEvidence/v1","policy_id":"desktop_hx_v1","formula_version":"hx-ratio-inertia-v1","stage":"prepared",
        "resources_sha256":"a".repeat(64),"config_sha256":"b".repeat(64),
        "overall":{"status":"measured","reasons":[],"evidence_sha256":"c".repeat(64)},
        "sides":{"A":make_side("test-rec-A"),"B":make_side("test-rec-B")}});
    let idx = json!({
        "test-rec-A": {"side":"A","fluid":"air","topology":"Gyroid","resources_sha256":"a".repeat(64),"formula_version":"hx-ratio-inertia-v1"},
        "test-rec-B": {"side":"B","fluid":"air","topology":"Gyroid","resources_sha256":"a".repeat(64),"formula_version":"hx-ratio-inertia-v1"}
    })
    .as_object()
    .unwrap()
    .clone();
    (ev, idx)
}

#[test]
fn deferred_resume_approval_retries_once_and_rejects_replay() {
    use super::consume_approval;
    use crate::harness::proposal::Proposal;

    let row = journal::create(&paths().v1.join("resume-approval")).unwrap();
    let parent = json!({"number":1, "job_id":uuid().unwrap(), "row_version":2});
    let card = Proposal {
        preset: "resume".into(),
        snapshot: json!({"parent":parent, "config":{}}),
        sources: Default::default(),
        proposal_hash: "b".repeat(64),
    };
    assert!(!policy::automatic(&card));
    let mut gate = Gate::default();
    let offer = gate.offer(&row, 7, card.clone()).unwrap();
    let token = offer["token"].as_str().unwrap();
    let hash = &card.proposal_hash;
    for ready in [false, true] {
        assert_eq!(
            consume_approval(&mut gate, &row, 7, hash, "wrong", ready).err(),
            Some(policy::DENIED.into())
        );
    }
    let deferred = consume_approval(&mut gate, &row, 7, hash, token, false)
        .err()
        .unwrap();
    assert_eq!(
        deferred,
        json!({
            "code":"approval_unconsumed", "generation":7, "thread_id":row.id,
            "hash":row.hash, "proposal_hash":hash
        })
    );
    for (generation, proposed) in [(8, hash.as_str()), (7, "stale")] {
        let err = consume_approval(&mut gate, &row, generation, proposed, token, false)
            .err()
            .unwrap();
        assert_eq!(err, policy::DENIED);
    }
    let intent = consume_approval(&mut gate, &row, 7, hash, token, true).unwrap();
    assert!(!intent.automatic);
    assert_eq!(intent.card.snapshot["parent"], parent);
    assert!(intent.card.snapshot.get("report").is_none());
    for ready in [true, false] {
        let err = consume_approval(&mut gate, &row, 7, hash, token, ready)
            .err()
            .unwrap();
        assert_eq!(err, policy::DENIED);
    }
    let offer = gate.offer(&row, 7, card.clone()).unwrap();
    let token = offer["token"].as_str().unwrap();
    gate.invalidate(&row.id);
    for ready in [false, true] {
        assert_eq!(
            consume_approval(&mut gate, &row, 7, hash, token, ready).err(),
            Some(policy::DENIED.into())
        );
    }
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
        snapshot: json!({"config":{"fluid_A":{"type":"air"},"fluid_B":{"type":"water"},"flags":{"desktop_hx_v1":true},"extrap":{"allow":true},"df_mode":"experimental"},"grid":{"cell_count":4000},"report":{"warnings":[],"calibration_evidence":extrapolated_calibration("prepared")}}),
        proposal_hash: "a".repeat(64),
    };
    assert!(!crate::harness::facts::measurement_index_available());
    assert!(!policy::automatic(&p));
    for fake_id in [
        json!(""),
        json!("   "),
        json!("NO-SUCH-CAMPAIGN"),
        json!("synthetic-indexed"),
        Value::Null,
    ] {
        let mut fake = p.clone();
        let ev = synthetic_measured("prepared", fake_id);
        assert!(!crate::harness::facts::calibration_ok(&ev, "prepared"));
        assert!(!crate::harness::facts::measured(&ev));
        fake.snapshot["report"]["calibration_evidence"] = ev;
        assert!(!policy::automatic(&fake));
    }
    for (path, value) in [
        ("/report/calibration_evidence", Value::Null),
        (
            "/report/calibration_evidence/overall/status",
            json!("unverified"),
        ),
        (
            "/report/calibration_evidence/sides/B/measured_match",
            json!(true),
        ),
        ("/config/flags/desktop_hx_v1", json!(false)),
    ] {
        let mut unsafe_card = p.clone();
        *unsafe_card.snapshot.pointer_mut(path).unwrap() = value;
        assert!(!policy::automatic(&unsafe_card));
    }
    for field in [
        "df_mode",
        "extrap",
        "extrap.allow",
        "sco2_nu",
        "sco2_nu.alpha_G",
        "desktop_hx_v1",
        "flags.desktop_hx_v1",
    ] {
        assert!(crate::harness::proposal::apply(
            &mut p.snapshot["config"],
            &mut Default::default(),
            &[crate::harness::proposal::Change {
                field: field.into(),
                quote: "1 mm".into()
            }],
            "你改的"
        )
        .is_err());
    }
    for change in [
        json!({"grid":{"cell_count":50001}}),
        json!({"config":{"fluid_B":{"type":"co2"}}}),
        json!({"parent":{}}),
        json!({"migration":"复制旧算例"}),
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
fn export_preview_identity_covers_all_options_and_chart_digests() {
    let queue = super::ExportPreviews::default();
    let original = export_options(1);
    let register =
        |generation, opts| queue.request(generation, serde_json::from_value(opts).unwrap());
    for (field, value) in [
        ("id", json!("other")),
        ("hash", json!("other")),
        ("through_seq", json!(2)),
        ("format", json!("markdown")),
        ("include_prompts", json!(true)),
        ("include_ai_notes", json!(true)),
        ("include_incomplete_appendix", json!(true)),
        ("embed_png", json!(true)),
    ] {
        let old = register(1, original.clone());
        let mut next = original.clone();
        next[field] = value;
        let _new = register(1, next);
        assert!(*old.stop.borrow());
    }
    let old = register(1, original.clone());
    let mut changed = original.clone();
    changed["charts"][0]["view_digest"] = json!("fresh");
    let new = register(1, changed.clone());
    assert!(*old.stop.borrow());
    let _replacement = register(2, changed);
    assert!(*new.stop.borrow());
}

fn export_options(seq: u64) -> Value {
    json!({"id":"t","hash":"h","through_seq":seq,"format":"html","include_prompts":false,
        "include_ai_notes":false,"include_incomplete_appendix":false,"embed_png":false,
        "charts":[{"sweep_id":"s","sweep_hash":"sh","choice":{"kind":"trend","metric":"Q"},"view_digest":"d"}]})
}

#[tokio::test]
async fn equivalent_exports_share_only_in_flight_metadata() {
    let queue = super::ExportPreviews::default();
    let request = || queue.request(1, serde_json::from_value(export_options(1)).unwrap());
    let first = request();
    let (a, b) = tokio::join!(biased;
        queue.run(&first, |_, _| async {
            tokio::task::yield_now().await;
            Ok(json!({"bytes":123}))
        }),
        async {
            let same = request();
            assert!(Arc::ptr_eq(&first, &same));
            queue.run(&same, |_, _| async {panic!("duplicate compilation")}).await
        }
    );
    assert_eq!(a.as_ref().unwrap(), &json!({"bytes":123}));
    assert_eq!(a, b);
    let fresh = request();
    assert!(!Arc::ptr_eq(&fresh, &first));
    assert!(queue
        .run(&fresh, |_, _| async { Err("changed".into()) })
        .await
        .is_err());
}

#[tokio::test]
async fn only_the_latest_export_waits_while_a_read_drains() {
    use crate::harness::export::SUPERSEDED;
    let queue = super::ExportPreviews::default();
    let request = |seq| queue.request(1, serde_json::from_value(export_options(seq)).unwrap());
    let first = request(1);
    let drained = &std::cell::Cell::new(false);
    let release = &tokio::sync::Notify::new();
    let (old, newest) = tokio::join!(biased;
        queue.run(&first, |_, stop| async move {
            release.notified().await;
            drained.set(true);
            assert!(stop.check().is_err());
            Ok(json!("stale"))
        }),
        async {
            let mut pending = request(2);
            for seq in 3..=10 {
                let (result, next) = tokio::join!(biased;
                    queue.run(&pending, |_, _| async {panic!("expired work ran")}),
                    async {request(seq)}
                );
                assert_eq!(result.unwrap_err(),SUPERSEDED);
                pending = next;
            }
            release.notify_one();
            queue.run(&pending, |_, stop| async move {
                stop.check()?;
                assert!(drained.get());
                Ok(json!(10))
            }).await
        }
    );
    assert_eq!(old.unwrap_err(), SUPERSEDED);
    assert_eq!(newest.unwrap(), 10);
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

pub(crate) fn sample_run(number: u64, q: f64, dp_a: f64, nu_only: bool) -> Value {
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

    // Ignore unexpected private deltas in non-thinking mode.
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
    assert!(ans_r.replay[0].get("reasoning_content").is_none());
    unlabeled.model = "deepseek-reasoner".into();
    assert!(unlabeled.check_turn_protocol().is_err());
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
    let mut s_ds = s_oai.clone();
    s_ds.protocol = Protocol::OpenaiChatCompletions;
    s_ds.models[0].id = "o3".into();
    s_ds.model = "o3".into();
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
        assert_eq!(defs.len(), 17);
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
    let (ev_idx, test_idx) = test_measured_pair();
    let mut card = Proposal {
        preset: "shanghai-2d".into(),
        sources: Default::default(),
        snapshot: json!({
            "config": crate::engine::fixture("shanghai-2d"),
            "grid": {"cell_count": 4000},
            "report": {"warnings": [],"calibration_evidence":ev_idx}
        }),
        proposal_hash: "d".repeat(64),
    };
    assert!(!policy::automatic_with_memory(
        &card,
        "用上海 2D 算一下",
        false
    ));
    assert!(!policy::automatic_with_memory_and_index(
        &card,
        "跑一个默认算例",
        false,
        &test_idx
    ));
    // Empty changes (no "你说的") must fall back to confirmation card when memory is active.
    assert!(!policy::automatic_with_memory_and_index(
        &card,
        "用上海 2D 算一下",
        true,
        &test_idx
    ));
    card.sources.insert(
        "fluid_A.u_mps".into(),
        json!({"origin": "你说的", "quote": "22 m/s"}),
    );
    assert!(!policy::automatic_with_memory_and_index(
        &card,
        "跑一个默认算例",
        true,
        &test_idx
    ));
    assert!(!policy::automatic_with_memory_and_index(
        &card,
        "不要用 shanghai-2d，换一个",
        true,
        &test_idx
    ));
    assert!(!policy::automatic_with_memory_and_index(
        &card,
        "不要用 AIR-2D",
        true,
        &test_idx
    ));
    assert!(policy::automatic_with_memory_and_index(
        &card,
        "用上海 2D 算一下 22 m/s",
        true,
        &test_idx
    ));
    assert!(policy::automatic_with_memory_and_index(
        &card,
        "用 shanghai-2d 算空气和水 22 m/s",
        true,
        &test_idx
    ));
    assert!(policy::automatic_with_memory_and_index(
        &card,
        "用上海 2D 算空气和水 22 m/s",
        true,
        &test_idx
    ));
    assert!(!policy::automatic_with_memory_and_index(
        &card,
        "用上海 3D 算一下 22 m/s",
        true,
        &test_idx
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
            prompt,
        )
        .unwrap_err();
        assert!(
            multi_err.contains("propose_sweep"),
            "expected downgrade rejection for: {prompt}"
        );
    }
    let (ev_idx, test_idx) = test_measured_pair();
    let auto_card = Proposal {
        preset: "shanghai-2d".into(),
        sources: std::collections::BTreeMap::from([(
            "fluid_A.u_mps".into(),
            json!({"origin": "你说的", "quote": "25 m/s"}),
        )]),
        snapshot: json!({
            "config": crate::engine::fixture("shanghai-2d"),
            "grid": {"cell_count": 4000},
            "report": {"warnings": [],"calibration_evidence":ev_idx}
        }),
        proposal_hash: "e".repeat(64),
    };
    assert!(!sweep::allow_single_auto(
        &auto_card,
        "用上海 2D 计算 25 m/s",
        false
    ));
    assert!(!sweep::allow_single_auto_with_index(
        &auto_card,
        "用上海 2D 扫一下 25 m/s",
        false,
        &test_idx
    ));
    assert!(!sweep::allow_single_auto_with_index(
        &auto_card,
        "扫 15～25 m/s",
        false,
        &test_idx
    ));
    assert!(!sweep::allow_single_auto_with_index(
        &auto_card,
        "用上海 2D 算 15～25 m/s",
        false,
        &test_idx
    ));
    assert!(!sweep::allow_single_auto_with_index(
        &auto_card,
        "用上海 2D 分别计算 15、20 以及 25 m/s",
        false,
        &test_idx
    ));
    assert!(!sweep::allow_single_auto_with_index(
        &auto_card,
        "计算速度 15 20 25 m/s",
        false,
        &test_idx
    ));
    assert!(!sweep::allow_single_auto_with_index(
        &auto_card,
        "用上海 2D 算 15 TO 25 m/s",
        false,
        &test_idx
    ));
    assert!(!sweep::allow_single_auto_with_index(
        &auto_card,
        "速度 15 或取 25 m/s",
        false,
        &test_idx
    ));
    assert!(sweep::allow_single_auto_with_index(
        &auto_card,
        "用上海 2D 计算 25 m/s",
        false,
        &test_idx
    ));

    // 2b) Local-group unit matching, compact "20m/s" unconsumed check, clause side affinity,
    //     count boundary & Chinese numeral checks, NBSP/Unicode-case/trailing-space parity, and large-step guard.
    assert!(!context::safe("Bearer\u{00A0}secret-token"));
    assert!(!context::safe("s\u{212A}-secret"));
    assert!(context::safe("Bearer "));
    let check = |s: &str, f: &str, q: &[&str]| {
        crate::harness::instruction::Instruction::parse(s)
            .and_then(|w| w.cover(&cfg, &[], Some((f, q, false))).map(|_| ()))
    };
    for text in [
        "用上海 2D 扫 A 侧速度 15m/s、20m/s、25m/s",
        "用上海 2D A侧速度15、20、25 m/s",
    ] {
        assert!(check(text, "a_velocity", &["15 m/s", "25 m/s"]).is_err());
        assert!(check(text, "b_velocity", &["15 m/s", "20 m/s", "25 m/s"]).is_err());
        assert!(check(text, "a_velocity", &["15 m/s", "20 m/s", "25 m/s"]).is_ok());
    }
    assert!(check(
        "A侧温度 25 ℃，速度 15、20 m/s",
        "a_velocity",
        &["25 m/s", "15 m/s", "20 m/s"]
    )
    .is_err());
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
                    calibration_evidence: None,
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
                    calibration_evidence: None,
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
                    calibration_evidence: None,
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
    crate::study::race_sweep(&approved);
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

fn change(field: &str, q: &str) -> crate::harness::proposal::Change {
    crate::harness::proposal::Change {
        field: field.into(),
        quote: q.into(),
    }
}
fn check_case(pid: &str, text: &str, pairs: &[(&str, &str)]) -> Result<Value, String> {
    use crate::harness::{instruction::Instruction, proposal};
    let mut config = crate::engine::fixture(pid);
    Instruction::parse(text)?.base(Some(pid), None)?;
    let mut sources = Default::default();
    let changes: Vec<_> = pairs.iter().map(|(f, q)| change(f, q)).collect();
    proposal::assign(&mut config, &mut sources, &changes, text)?;
    for proof in sources.values() {
        let start = proof["start_byte"].as_u64().unwrap() as usize;
        let end = proof["end_byte"].as_u64().unwrap() as usize;
        assert_eq!(proof["quote"], text[start..end]);
        assert_eq!(proof["origin"], "你说的");
    }
    Ok(config)
}
#[test]
fn p1_01_02_named_preset_auto_only() {
    let (ev_idx, test_idx) = test_measured_pair();
    let mut p = crate::harness::proposal::Proposal {
        preset: "air-2d".into(),
        sources: Default::default(),
        snapshot: json!({"grid":{"cell_count":3388},"config":crate::engine::fixture("air-2d"),"report":{"warnings":[],"calibration_evidence":ev_idx}}),
        proposal_hash: String::new(),
    };
    let t = "用空气二维预设直接计算";
    assert!(!policy::automatic_with_memory(&p, t, false));
    assert!(policy::automatic_with_memory_and_index(
        &p, t, false, &test_idx
    ));
    assert!(!policy::automatic_with_memory_and_index(
        &p, t, true, &test_idx
    ));
    for s in [
        "用预设直接计算",
        "用空气二维生成算例",
        "不要用空气二维预设直接计算",
        "用空气三维预设直接计算",
        "空气二维 50 万格",
        "先解释空气二维的计算方法",
        "用空气2D把B侧换成sCO2直接计算",
    ] {
        assert!(
            !policy::automatic_with_memory_and_index(&p, s, false, &test_idx),
            "{s}"
        );
    }
    p.preset = "air-3d".into();
    p.snapshot["report"]["warnings"] = json!([{}, {}]);
    assert!(!policy::automatic_with_memory_and_index(
        &p,
        "用空气三维预设直接计算",
        false,
        &test_idx
    ));
}
#[test]
fn p1_03_04_05_longest_fluid_and_side_coverage() {
    let text = "用空气2D把B侧换成sCO2";
    for wrong in [
        &[][..],
        &[("a_fluid", "sCO2")],
        &[("b_fluid", "CO2")],
        &[("b_fluid", "co2")],
    ] {
        assert!(check_case("air-2d", text, wrong).is_err());
    }
    assert!(check_case("shanghai-2d", text, &[("b_fluid", "sCO2")]).is_err());
    let air = check_case("air-2d", text, &[("b_fluid", "sCO2")]).unwrap();
    assert_eq!(air["fluid_B"]["P_in_Pa"], 101325.);
    for (id, aliases) in [
        (
            "sco2",
            &[
                "sCO₂",
                "sCO2",
                "SCO2",
                "sco2",
                "超临界CO2",
                "超临界 CO₂",
                "超临界二氧化碳",
            ][..],
        ),
        ("co2", &["CO₂", "CO2", "co2", "二氧化碳"][..]),
    ] {
        for alias in aliases {
            for (gap, unit_gap) in [("，", " "), (" ", "")] {
                let t = format!(
                    "用上海 3D 几何把 B 侧换成 {alias}{gap}10{unit_gap}MPa，360{unit_gap}K"
                );
                let good = [
                    ("b_temperature", "360 K"),
                    ("b_fluid", *alias),
                    ("b_pressure", "10 MPa"),
                ];
                let cfg = check_case("shanghai-3d", &t, &good).unwrap();
                assert_eq!(
                    cfg["fluid_A"],
                    crate::engine::fixture("shanghai-3d")["fluid_A"]
                );
                assert_eq!(cfg["fluid_B"]["type"], id);
                assert_eq!(cfg["fluid_B"]["P_in_Pa"], 1e7);
                assert_eq!(cfg["fluid_B"]["T_in_K"], 360.);
                for bad in [
                    [("a_temperature", "360 K"), good[1], good[2]],
                    [good[0], good[1], ("a_pressure", "10 MPa")],
                    [good[0], good[1], ("b_pressure", "10000 kPa")],
                ] {
                    assert!(check_case("shanghai-3d", &t, &bad).is_err())
                }
                assert!(check_case("shanghai-3d", &t, &good[..2]).is_err());
            }
        }
    }
    for bad in ["chair", "wastewater", "SCO20", "sCO₂"] {
        assert!(check_case(
            "air-2d",
            &format!("用空气2D B侧换成{bad}"),
            &[("b_fluid", if bad == "sCO₂" { "CO₂" } else { "air" })]
        )
        .is_err());
    }
}
#[test]
fn p1_06_07_conflicts_and_unsupported_constraints() {
    for t in [
        "不要用上海 2D",
        "上海二维还是空气三维",
        "上海2D 3D",
        "上海 2D + air-2d",
        "上海二维 B 侧换水",
        "上海二维改为Diamond",
        "上海二维外域 182×42 mm",
        "上海二维，50 万格",
        "200×50×50",
        "入口 100 bar",
        "上海二维 200kPa",
        "上海二维 A 侧总质量流量",
    ] {
        assert!(check_case("shanghai-2d", t, &[]).is_err(), "{t}")
    }
    assert!(check_case("shanghai-2d", "B 侧改水", &[("a_fluid", "水")]).is_err());
    assert!(check_case(
        "shanghai-2d",
        "B 侧速度 1m/s，质量流量 1kg/s",
        &[("b_velocity", "1m/s"), ("b_mass", "1kg/s")]
    )
    .is_err());
    assert!(check_case("shanghai-2d", "壁厚0.6mm", &[("cell", "0.6 mm")]).is_err());
}
#[test]
fn p1_08_range_count_and_step() {
    use crate::harness::{instruction::Instruction, sweep};
    for text in [
        "分别计算 15、20、25 m/s",
        "15 TO 25 m/s",
        "速度 15 20 25 m/s",
    ] {
        assert!(check_case("shanghai-2d", text, &[("a_velocity", "25m/s")]).is_err())
    }
    let cfg = crate::engine::fixture("shanghai-2d");
    let check = |text: &str, data: Value| {
        let words = Instruction::parse(text)?;
        let input = serde_json::from_value::<sweep::SweepInput>(data).unwrap();
        sweep::check_input(&words, text, &input, &cfg).map(|v| v.0)
    };
    let args = json!({"base_kind":"preset","preset":"shanghai-2d","parameter":"a_velocity","mode":"linspace","count":3,"start_quote":"15m/s","end_quote":"25 m/s"});
    let text = "上海 2D A 侧速度 15 TO 25 m/s，3 个点";
    assert_eq!(
        check(text, args.clone()).unwrap(),
        ["15 m/s", "20 m/s", "25 m/s"]
    );
    for n in [0, 2, 9] {
        let mut bad = args.clone();
        bad["count"] = json!(n);
        assert!(check(text, bad).is_err())
    }
    assert!(check("A侧速度15、25m/s，3 个点", args.clone()).is_err());
    let truncated = json!({"base_kind":"preset","preset":"shanghai-2d","parameter":"a_velocity","mode":"values","quotes":["15m/s","25 m/s"]});
    assert!(check("A侧速度15 TO 25m/s", truncated).is_err());
    let mut step = args;
    step["step_quote"] = json!("5 m/s");
    assert!(check(&format!("{text}，步长5m/s"), step.clone()).is_err());
    step["count"] = Value::Null;
    assert!(check(&format!("{text}，步长5m/s"), step.clone()).is_err());
    assert_eq!(check("A侧速度15到25m/s，步长5m/s", step).unwrap().len(), 3);
    for quotes in [
        json!(["15m/s", "25m/s"]),
        json!(["15m/s", "15m/s"]),
        json!(["20m/s", "15m/s", "25m/s"]),
    ] {
        let bad = json!({"base_kind":"preset","preset":"shanghai-2d","parameter":"a_velocity","mode":"values","quotes":quotes});
        assert!(check("A侧速度15、20、25m/s", bad).is_err());
    }
}
#[test]
fn p1_09_no_fixed_hot_side_or_ambiguous_subject() {
    let text = "上海 2D A侧温度350K，B侧温度350K";
    let cfg = check_case(
        "shanghai-2d",
        text,
        &[("b_temperature", "350K"), ("a_temperature", "350 K")],
    )
    .unwrap();
    assert_eq!(cfg["fluid_A"]["T_in_K"], cfg["fluid_B"]["T_in_K"]);
    assert!(check_case(
        "air-2d",
        "空气 2D，空气温度 350K",
        &[("b_temperature", "350K")]
    )
    .is_err());
    assert!(check_case("shanghai-2d", "热侧温度 350K", &[("a_temperature", "350K")]).is_err());
    let mut reversed = crate::engine::fixture("shanghai-2d");
    reversed["fluid_B"]["T_in_K"] = json!(560.);
    let ins = crate::harness::instruction::Instruction::parse("热侧速度 20 m/s").unwrap();
    assert!(ins
        .cover(&reversed, &[change("b_velocity", "20 m/s")], None)
        .is_ok());
    assert!(ins
        .cover(&reversed, &[change("a_velocity", "20 m/s")], None)
        .is_err());
    assert!(ins.check_final(&reversed, &cfg).is_err());
    assert!(ins
        .check_final(&reversed, &crate::engine::fixture("shanghai-2d"))
        .is_err());
}
#[test]
fn p1_10_11_fixed_inputs_and_variable_do_not_overlap() {
    use crate::harness::{instruction::Instruction, sweep};
    assert!(check_case(
        "air-2d",
        "空气2D A侧质量流量 0.2 kg/s",
        &[("a_mass", "0.2kg/s")]
    )
    .is_err());
    let base = "上海二维 A侧换成 sCO₂，10MPa，360K，速度0.3m/s";
    let cfg = check_case(
        "shanghai-2d",
        base,
        &[
            ("a_fluid", "sCO₂"),
            ("a_pressure", "10 MPa"),
            ("a_temperature", "360 K"),
            ("a_velocity", "0.3m/s"),
        ],
    )
    .unwrap();
    let text = format!("{base}，扫 B 侧入口温度 320、330 K");
    let words = Instruction::parse(&text).unwrap();
    let fixed = [
        change("a_temperature", "360K"),
        change("a_pressure", "10 MPa"),
        change("a_velocity", "0.3 m/s"),
        change("a_fluid", "sCO₂"),
    ];
    let scan = Some(("b_temperature", &["320 K", "330K"][..], false));
    assert!(words.cover(&cfg, &fixed, scan).is_ok());
    assert!(words.cover(&cfg, &fixed[..3], scan).is_err());
    assert!(words
        .cover(
            &cfg,
            &fixed,
            Some(("b_temperature", &["360 K", "330K"], false))
        )
        .is_err());
    let bad=serde_json::from_value::<sweep::SweepInput>(json!({"base_kind":"preset","preset":"air-2d","mode":"linspace","parameter":"topology","start_quote":"Gyroid","end_quote":"Diamond","count":2})).unwrap();
    assert!(sweep::check_input(&words, &text, &bad, &cfg).is_err());
}
#[test]
fn p1_12_history_base_identity() {
    use crate::harness::instruction::Instruction;
    let ins = Instruction::parse("以 #12 为基准，扫 A 侧速度 15、20m/s").unwrap();
    assert!(ins.base(None, Some(12)).is_ok());
    assert!(ins.base(None, Some(1)).is_err());
    assert!(ins.base(Some("air-2d"), None).is_err());
    assert!(Instruction::parse("以 #12、#14 为基准").is_err());
}

#[tokio::test]
#[ignore = "Requires the local Python Worker and published native libraries"]
async fn ws3_archive() {
    use crate::harness::{export, memory, proposal, sweep, sweep_chart, sweep_data};
    let session = Session::default();
    let worker = Worker::start(&session.watch).await.unwrap();
    let generation = worker.generation;
    session
        .active_generation
        .store(generation, std::sync::atomic::Ordering::Release);
    *session.worker.lock().await = Some(worker);
    let root = paths().v1.join("threads");
    let traces = Arc::new(std::sync::Mutex::new(Vec::new()));
    let out = traces.clone();
    let mut turn = Turn {
        session: &session,
        generation,
        root: &root,
        entry: service(),
        key: Arc::new(secret()),
        abort: Abort::new(),
        net: Arc::new(Fake::new(vec![])),
        emit: Arc::new(|_| {}),
        trace: Arc::new(move |v| out.lock().unwrap().push(v)),
    };
    let mut gate = Gate::default();
    let sweeps = tokio::sync::Mutex::new(sweep::SweepGate::default());
    let mut memory = memory::LoadedMemory {
        snapshot: None,
        fingerprint: "disabled".into(),
        enabled: false,
        bytes: 0,
        warning: None,
    };
    let mut row = journal::create(&root).unwrap();
    let mut msg = Message {
        id: row.id.clone(),
        hash: row.hash.clone(),
        request_id: uuid().unwrap(),
        provider_id: "deepseek".into(),
        text: "用空气二维预设直接计算".into(),
        references: vec![],
        selected_studies: vec![],
        selected_picks: vec![],
        direct: true,
    };
    let count = async || {
        session
            .current(generation)
            .await
            .unwrap()
            .history_list("visible".into(), None, None)
            .await
            .unwrap()["total"]
            .as_u64()
            .unwrap()
    };
    let before = count().await;
    // Crossing the threshold with one read tool must send exactly two requests.
    let mut pending = journal::create(&root).unwrap();
    document::record(
        &root,
        &mut pending,
        vec![sample_run(1, 1., 3., false)],
        "binding",
    )
    .unwrap();
    for i in 0..6 {
        journal::record(
            &root,
            &mut pending,
            Kind::User,
            json!({"text":format!("历史问题{i}")}),
        )
        .unwrap();
    }
    let read = Arc::new(Fake::new(vec![
        tool("list_presets", "{}"),
        chat(json!({"content":"已核对"}), json!("stop")) + "data: [DONE]\n\n",
    ]));
    turn.net = read.clone();
    let read_message = Message {
        id: pending.id.clone(),
        hash: pending.hash.clone(),
        request_id: uuid().unwrap(),
        provider_id: "deepseek".into(),
        text: "查看预设".into(),
        references: vec![],
        selected_studies: vec![],
        selected_picks: vec![],
        direct: false,
    };
    turn.run_tracked(
        &mut pending,
        &mut gate,
        None,
        &read_message,
        Some(50_000),
        None,
        &memory,
    )
    .await
    .unwrap();
    assert_eq!(read.1.lock().unwrap().len(), 2);
    assert_eq!(
        compaction::latest(&pending).unwrap().unwrap().1.mode,
        "deterministic_only"
    );
    let air = json!({"preset":"air-2d","changes":[]});
    turn.net = Arc::new(Fake::new(vec![tool("propose_case", &air.to_string())]));
    let answer = turn.run(&mut row, &mut gate, &msg).await.unwrap();
    assert_eq!(
        answer["proposal"]["snapshot"]["report"]["calibration_evidence"]["overall"]["status"],
        "extrapolated"
    );
    assert_eq!(count().await, before);
    assert!(gate
        .consume(
            &row,
            generation,
            answer["proposal"]["proposal_hash"].as_str().unwrap(),
            answer["token"].as_str().unwrap(),
            true
        )
        .is_err());
    let explicit = gate
        .consume(
            &row,
            generation,
            answer["proposal"]["proposal_hash"].as_str().unwrap(),
            answer["token"].as_str().unwrap(),
            false,
        )
        .unwrap();
    let request = explicit.request.clone();
    submission::submit(&session, generation, &root, &mut row, explicit, None)
        .await
        .unwrap();
    let key = request.as_str();
    assert_eq!(
        row.events
            .iter()
            .filter(|e| e.kind == Kind::Approved)
            .count(),
        1
    );
    assert_eq!(
        row.events
            .iter()
            .filter(|e| e.kind == Kind::Binding)
            .count(),
        1
    );
    assert_eq!(
        traces.lock().unwrap().last().unwrap()["phase"],
        "awaiting_approval"
    );
    let mut w = session.current(generation).await.unwrap();
    assert_eq!(crate::tests::terminal(&mut w).await["state"], "completed");
    let hit = w.report_lookup(key).await.unwrap();
    let r = crate::harness::facts::Reference {
        job_id: hit["job_id"].as_str().unwrap().into(),
        number: hit["number"].as_u64().unwrap(),
        row_version: hit["row_version"].as_u64().unwrap(),
        expected_result_id: None,
        expected_sha256: None,
    };
    let air_run = r.read(&mut w).await.unwrap();
    assert_eq!(
        air_run["calibration_evidence"]["overall"]["status"],
        "extrapolated"
    );
    assert_eq!(air_run["eligibility"], "rejected");
    assert_eq!(
        format!("{:.2}", air_run["metrics"]["Q"]["value"].as_f64().unwrap()),
        "31145.10"
    );
    drop(w);
    assert_eq!(count().await, before + 1);
    let mut cases = vec![
        (
            "用空气三维预设直接计算".to_owned(),
            json!({"preset":"air-3d","changes":[]}),
            true,
        ),
        ("用空气二维预设直接计算".into(), air.clone(), true),
        ("用空气2D把B侧换成sCO2".into(), air.clone(), false),
        (
            "用空气2D把B侧换成sCO2".into(),
            json!({"preset":"air-2d","changes":[{"field":"b_fluid","quote":"sCO2"}]}),
            false,
        ),
        (
            "用空气2D把B侧换成sCO2".into(),
            json!({"preset":"air-2d","changes":[{"field":"a_fluid","quote":"sCO2"}]}),
            false,
        ),
        (
            "用空气2D把B侧换成sCO2".into(),
            json!({"preset":"air-2d","changes":[{"field":"b_fluid","quote":"CO2"}]}),
            false,
        ),
        (
            "用上海 3D 几何把 B 侧换成 sCO2，10 MPa，360 K".into(),
            json!({"preset":"shanghai-3d","changes":[{"field":"b_fluid","quote":"sCO2"},{"field":"b_temperature","quote":"360 K"}]}),
            false,
        ),
    ];
    for alias in [
        "sCO₂",
        "sCO2",
        "SCO2",
        "sco2",
        "超临界CO2",
        "超临界 CO₂",
        "超临界二氧化碳",
        "CO₂",
        "CO2",
        "co2",
        "二氧化碳",
    ] {
        cases.push((format!("用上海 3D 几何把 B 侧换成 {alias}，10MPa，360K"),json!({"preset":"shanghai-3d","changes":[{"field":"b_fluid","quote":alias},{"field":"b_temperature","quote":"360 K"},{"field":"b_pressure","quote":"10 MPa"}]}),true));
    }
    for t in [
        "上海 3D，50 万格",
        "200×50×50",
        "入口 100 bar",
        "外域182×42 mm",
        "不要用上海 2D",
        "上海二维还是空气三维",
        "分别计算 15、20、25 m/s",
        "15 TO 25 m/s",
        "速度 15 20 25 m/s",
    ] {
        cases.push((
            t.into(),
            json!({"preset":"shanghai-3d","changes":[]}),
            false,
        ))
    }
    println!(
        "WS3 air Q=31145.10 W/m extrapolated, exactly one explicit binding. Checking {} more proposals.",
        cases.len()
    );
    for (i, (question, params, valid)) in cases.into_iter().enumerate() {
        row = journal::create(&root).unwrap();
        msg.id = row.id.clone();
        msg.hash = row.hash.clone();
        msg.text = question;
        msg.request_id = uuid().unwrap();
        memory.snapshot = (i == 1).then(|| context::MemorySnapshot {
            content: "单位统一".into(),
        });
        turn.net = Arc::new(Fake::new(vec![tool("propose_case", &params.to_string())]));
        let result = turn
            .run_tracked(
                &mut row,
                &mut gate,
                Some(&sweeps),
                &msg,
                None,
                None,
                &memory,
            )
            .await;
        assert_eq!(result.is_ok(), valid, "{i} {:?}", result.as_ref().err());
        assert!(!row
            .events
            .iter()
            .any(|e| matches!(e.kind, Kind::Binding | Kind::Approved)));
        assert_eq!(
            row.events
                .iter()
                .filter(|e| e.kind == Kind::Proposal)
                .count(),
            usize::from(valid)
        );
        if valid {
            let data = result.unwrap();
            assert!(data["token"].is_string());
            let snapshot = &data["proposal"]["snapshot"];
            if i == 0 {
                assert_eq!(snapshot["report"]["warnings"].as_array().unwrap().len(), 2)
            }
            if i >= 7 {
                assert_eq!(snapshot["config"]["fluid_B"]["P_in_Pa"], 1e7);
                assert_eq!(snapshot["config"]["fluid_B"]["T_in_K"], 360.);
                assert_eq!(
                    snapshot["config"]["fluid_B"]["type"],
                    if i < 14 { "sco2" } else { "co2" }
                );
            }
        }
        assert_eq!(
            traces.lock().unwrap().last().unwrap()["phase"],
            if valid { "awaiting_approval" } else { "error" }
        );
    }
    assert_eq!(count().await, before + 1);
    let mut w = session.current(generation).await.unwrap();
    let parse = |args: Value| serde_json::from_value::<sweep::SweepInput>(args).unwrap();
    let history = json!({"base_kind":"run","base_run":r.number,"parameter":"a_velocity","mode":"values","quotes":["12m/s","14m/s"]});
    let question = format!("以 #{} 为基准，扫 A 侧速度 12、14m/s", r.number);
    assert!(
        sweep::propose(&mut w, parse(history.clone()), &question, &[])
            .await
            .is_err()
    );
    let mut stale = r.clone();
    stale.row_version += 1;
    assert!(
        sweep::propose(&mut w, parse(history.clone()), &question, &[stale])
            .await
            .is_err()
    );
    let valid = sweep::propose(&mut w, parse(history), &question, &[r.clone()])
        .await
        .unwrap();
    assert!(!valid.auto_grid);
    assert_eq!(valid.points[0].view.actual_shape, [121, 28]);
    for (t, field, quotes) in [
        (
            "空气二维，扫 A 侧总质量流量 1、2 kg/s",
            "a_mass",
            json!(["1kg/s", "2kg/s"]),
        ),
        (
            "空气二维，扫 B 侧工质 列表 空气、sCO2",
            "b_fluid",
            json!(["空气", "sCO2"]),
        ),
        (
            "空气二维，扫 A 侧速度 10、10 m/s",
            "a_velocity",
            json!(["10m/s", "10m/s"]),
        ),
    ] {
        let data = json!({"base_kind":"preset","preset":"air-2d","parameter":field,"mode":"values","quotes":quotes});
        assert!(sweep::propose(&mut w, parse(data), t, &[]).await.is_err());
    }
    let t = "上海二维 A侧换成 sCO₂，10MPa，360K，速度0.3m/s，扫 B 侧入口温度 320、330 K";
    let base = json!([{"field":"a_fluid","quote":"sCO₂"},{"field":"a_temperature","quote":"360 K"},{"field":"a_pressure","quote":"10 MPa"},{"field":"a_velocity","quote":"0.3 m/s"}]);
    let mut params = json!({"base_kind":"preset","preset":"shanghai-2d","base_changes":base,"parameter":"b_temperature","mode":"values","quotes":["320 K","330 K"]});
    let gas = sweep::propose(&mut w, parse(params.clone()), t, &[])
        .await
        .unwrap();
    for pt in gas.points {
        assert_eq!(pt.snapshot["config"]["fluid_A"]["type"], "sco2")
    }
    params["base_changes"].as_array_mut().unwrap().remove(0);
    assert!(sweep::propose(&mut w, parse(params), t, &[]).await.is_err());
    drop(w);
    assert_eq!(count().await, before + 1);

    row = journal::create(&root).unwrap();
    msg.id = row.id.clone();
    msg.hash = row.hash.clone();
    msg.request_id = uuid().unwrap();
    msg.text = "用空气 2D 扫描 A 侧速度 10、11、12、13、14、15、16、17 m/s".into();
    let params = json!({"base_kind":"preset","preset":"air-2d","mode":"values","parameter":"a_velocity","quotes":(10..=17).map(|n|format!("{n}m/s")).collect::<Vec<_>>()});
    turn.net = Arc::new(Fake::new(vec![tool("propose_sweep", &params.to_string())]));
    let offered = turn
        .run_tracked(
            &mut row,
            &mut gate,
            Some(&sweeps),
            &msg,
            None,
            None,
            &memory,
        )
        .await
        .unwrap();
    assert_eq!(count().await, before + 1);
    for point in offered["sweep"]["points"].as_array().unwrap() {
        assert_eq!(point["calibration_evidence"]["stage"], "prepared");
    }
    let id = offered["sweep"]["sweep_id"].as_str().unwrap();
    let hash = offered["sweep"]["sweep_hash"].as_str().unwrap();
    let approved = sweeps
        .lock()
        .await
        .consume(
            &row,
            generation,
            id,
            hash,
            offered["sweep_token"].as_str().unwrap(),
            vec![1, 3, 6],
            "stop_on_error".into(),
        )
        .unwrap();
    journal::record(&root,&mut row,Kind::Sweep,json!({"format":"Sweep/v1","sweep_id":id,"sweep_hash":hash,"phase":"approved","failure_policy":"stop_on_error","selected_indices":approved.selected_indices,"point_requests":approved.point_requests})).unwrap();
    session.sweep.lock().unwrap().try_begin(&approved).unwrap();
    let mut cuts = vec![row.seq - 1, row.seq];
    for (p, idx) in approved.selected_indices.iter().enumerate() {
        let plan = &approved.plan.points[*idx];
        let req = &approved.point_requests[p];
        journal::record(
            &root,
            &mut row,
            Kind::Approved,
            json!({"request_id":req,"proposal_hash":plan.view.proposal_hash,"automatic":false}),
        )
        .unwrap();
        cuts.push(row.seq);
        let mut w = session.current(generation).await.unwrap();
        w.prepare_sweep_point(&plan.snapshot, approved.plan.auto_grid)
            .await
            .unwrap();
        let job = w
            .submit_sweep_prepared_with_compute(
                req.clone(),
                row.id.clone(),
                id.to_owned(),
                hash.to_owned(),
                *idx,
                plan.view.proposal_hash.clone(),
                plan.snapshot.clone(),
                None,
            )
            .await
            .unwrap();
        assert_eq!(crate::tests::terminal(&mut w).await["state"], "completed");
        submission::reconcile(&mut w, &root, &mut row, 0)
            .await
            .unwrap();
        let seq = row.seq;
        assert!(row.events.last().unwrap().kind == Kind::Evidence);
        submission::reconcile(&mut w, &root, &mut row, 0)
            .await
            .unwrap();
        assert_eq!(row.seq, seq);
        assert_eq!(job["number"], before + 2 + p as u64);
        cuts.extend([seq - 1, seq]);
    }
    {
        let mut gate = session.sweep.lock().unwrap();
        gate.active.as_mut().unwrap().state = "completed".into();
        gate.bump();
    }
    assert_eq!(count().await, before + 4);
    let actor = super::HarnessActor::default();
    let mut key = sweep_data::Key {
        id: row.id.clone(),
        hash: row.hash.clone(),
        through_seq: row.seq,
        sweep_id: id.into(),
        sweep_hash: hash.into(),
    };
    let lab = paths().v1.join("ws3-evidence");
    std::fs::create_dir(&lab).unwrap();
    for (i, cut) in cuts.iter().enumerate() {
        key.through_seq = *cut;
        let data = actor.project(&session, generation, &key).await;
        if i == 0 {
            assert!(data.is_err());
            continue;
        }
        let data = data.unwrap();
        assert_eq!(data.verified.len(), (i - 1) / 3);
        if data.verified.len() == 1 {
            assert!(data.analysis(&row, None).is_err());
            assert!(data.view["plots"]
                .as_array()
                .unwrap()
                .iter()
                .all(|p| p["available"] == false));
            std::fs::write(lab.join("single.json"), data.view.to_string()).unwrap();
        }
    }
    let p = actor.project(&session, generation, &key).await.unwrap();
    assert_eq!(p.view["points"][1]["index"], 3);
    assert_eq!(p.view["points"][1]["sample"]["x"]["value"], 13.);
    assert_eq!(p.view["plots"].as_array().unwrap().len(), 7);
    assert!(p.fresh(&"0".repeat(64)).is_err());
    assert!(p.sample(0).is_err());
    let run = p.sample(3).unwrap();
    let mut w = session.current(generation).await.unwrap();
    let opened = w
        .open_bound(
            run["job_id"].as_str().unwrap().into(),
            run["row_version"].as_u64().unwrap(),
            Some(run),
        )
        .await
        .unwrap();
    assert_eq!(opened["config"]["fluid_A"]["u_mps"], 13.);
    drop(w);
    // Alter copies of decoded events only. The on-disk hash chain stays intact.
    for kind in [Kind::Binding, Kind::Evidence, Kind::Approved] {
        let mut copy = journal::open_latest(&root, &key.id).unwrap();
        let mut duplicate = copy.events.iter().find(|e| e.kind == kind).unwrap().clone();
        duplicate.seq = copy.seq + 1;
        copy.events.push(duplicate);
        copy.seq += 1;
        assert!(sweep_data::Index::read(&copy, copy.seq).is_err());
    }
    for (kind, field, bad) in [
        (Kind::Evidence, "thread_id", json!(uuid().unwrap())),
        (Kind::Approved, "proposal_hash", json!("0".repeat(64))),
        (Kind::Binding, "number", json!(999)),
        (Kind::Approved, "automatic", json!(true)),
    ] {
        let mut copy = journal::open_latest(&root, &key.id).unwrap();
        let event = copy.events.iter_mut().find(|e| e.kind == kind).unwrap();
        let mut data = journal::data(event).unwrap();
        data[field] = bad;
        event.payload = Some(data.to_string());
        assert!(sweep_data::Index::read(&copy, copy.seq).is_err());
    }
    let mut tampered = key.clone();
    tampered.hash = "0".repeat(64);
    assert!(actor
        .project(&session, generation, &tampered)
        .await
        .is_err());
    // Cross-thread sweep request hijack must be rejected by reconcile AND projection (P1-3).
    let mut foreign = journal::create(&root).unwrap();
    let foreign_id = uuid().unwrap();
    let p0_hash = "1".repeat(64);
    let p1_hash = "2".repeat(64);
    let foreign_hash = proposal::digest(&json!({
        "format": "Sweep/v1", "sweep_id": foreign_id, "base_kind": "preset",
        "auto_grid": true, "parameter": "a_velocity", "points": [p0_hash, p1_hash]
    }))
    .unwrap();
    journal::record(
        &root,
        &mut foreign,
        Kind::Sweep,
        json!({
            "format": "Sweep/v1", "phase": "proposed", "sweep_id": foreign_id, "sweep_hash": foreign_hash,
            "base_kind": "preset", "base_label": "上海 2D", "base_preset": "shanghai-2d",
            "base_run": null, "base_changes": [], "auto_grid": true,
            "parameter": "a_velocity", "parameter_label": "A 入口速度", "mode": "values",
            "points": [
                {"index":0,"label":"10 m/s","proposal_hash":p0_hash,"actual_shape":[132,31],"cell_count":4092,"warning_count":0,"warnings":[]},
                {"index":1,"label":"11 m/s","proposal_hash":p1_hash,"actual_shape":[132,31],"cell_count":4092,"warning_count":0,"warnings":[]}
            ],
            "total_cells": 8184
        }),
    )
    .unwrap();
    let stolen_reqs = vec![
        approved.point_requests[0].clone(),
        approved.point_requests[1].clone(),
    ];
    journal::record(
        &root,
        &mut foreign,
        Kind::Sweep,
        json!({
            "format": "Sweep/v1", "phase": "approved", "sweep_id": foreign_id, "sweep_hash": foreign_hash,
            "failure_policy": "stop_on_error", "selected_indices": [0, 1], "point_requests": stolen_reqs
        }),
    )
    .unwrap();
    for (req, ph) in stolen_reqs.iter().zip([&p0_hash, &p1_hash]) {
        journal::record(
            &root,
            &mut foreign,
            Kind::Approved,
            json!({"request_id": req, "proposal_hash": ph, "automatic": false}),
        )
        .unwrap();
    }
    let before_hijack = foreign.seq;
    let mut w = session.current(generation).await.unwrap();
    let rec_hijack = submission::reconcile(&mut w, &root, &mut foreign, 0)
        .await
        .unwrap();
    assert_eq!(foreign.seq, before_hijack);
    assert_eq!(rec_hijack["attempts"][0]["result"]["found"], false);
    assert_eq!(rec_hijack["attempts"][1]["result"]["found"], false);
    // Even if Binding + Evidence were injected manually into foreign thread B, project MUST fail closed.
    let a_hit = w.report_lookup(&stolen_reqs[0]).await.unwrap();
    journal::record(
        &root,
        &mut foreign,
        Kind::Binding,
        json!({"request_id": stolen_reqs[0], "job_id": a_hit["job_id"], "number": a_hit["number"]}),
    )
    .unwrap();
    drop(w);
    let foreign_key = sweep_data::Key {
        id: foreign.id.clone(),
        hash: foreign.hash.clone(),
        through_seq: foreign.seq,
        sweep_id: foreign_id,
        sweep_hash: foreign_hash,
    };
    assert!(actor
        .project(&session, generation, &foreign_key)
        .await
        .is_err());
    let choice = sweep_chart::Choice::Tradeoff {
        pressure_side: "A".into(),
    };
    for (format, file) in [
        (sweep_chart::Format::Png, "chart.png"),
        (sweep_chart::Format::Svg, "chart.svg"),
    ] {
        let (bytes, _) = sweep_chart::render(&p.view, &choice, format).unwrap();
        std::fs::write(lab.join(file), bytes).unwrap();
    }
    for (format, embed, file) in [
        ("html", false, "export.html"),
        ("markdown", false, "export.md"),
        ("markdown", true, "embed.md"),
    ] {
        let opts = json!({"id":key.id,"hash":key.hash,"through_seq":key.through_seq,"format":format,"include_prompts":false,"include_ai_notes":false,"include_incomplete_appendix":false,"embed_png":embed,"charts":[{"sweep_id":id,"sweep_hash":hash,"choice":choice,"view_digest":p.view["view_digest"]}]});
        if format == "html" {
            let mut duplicate = opts.clone();
            duplicate["charts"]
                .as_array_mut()
                .unwrap()
                .push(opts["charts"][0].clone());
            let mut stale = opts.clone();
            stale["charts"][0]["view_digest"] = json!("0".repeat(64));
            let mut truncated = opts.clone();
            truncated["through_seq"] = json!(cuts[0]);
            for bad in [duplicate, stale, truncated] {
                assert!(export::freeze(
                    &root,
                    journal::open_latest(&root, &key.id).unwrap(),
                    serde_json::from_value(bad).unwrap(),
                    &session,
                    generation,
                    Default::default(),
                )
                .await
                .is_err());
            }
        }
        let result = export::freeze(
            &root,
            journal::open_latest(&root, &key.id).unwrap(),
            serde_json::from_value(opts.clone()).unwrap(),
            &session,
            generation,
            Default::default(),
        )
        .await
        .unwrap();
        result.ready().unwrap();
        let text = String::from_utf8(result.bytes).unwrap();
        for term in [
            "实验标定",
            "外推",
            "实测组合未核实",
            "measurement_unverified",
            "阻力源",
        ] {
            assert!(text.replace("\\_", "_").contains(term), "{term}");
        }
        assert_eq!(
            text.contains("data:image/png;base64,"),
            format == "html" || embed
        );
        for forbidden in [
            "<script",
            "<svg",
            "https://",
            "http://",
            PRIVATE,
            "report-tool-step",
        ] {
            assert!(!text.contains(forbidden))
        }
        assert_eq!(result.meta["charts"], 1);
        std::fs::write(lab.join(file), text).unwrap();
        if format == "html" {
            std::fs::write(lab.join("options.json"), opts.to_string()).unwrap()
        }
    }
    let traces = traces.lock().unwrap().clone();
    std::fs::write(lab.join("trace.json"), json!(traces).to_string()).unwrap();
    std::fs::write(lab.join("view.json"), p.view.to_string()).unwrap();
    println!("WS3 evidence {}", lab.display());
    assert!(
        !std::fs::read_to_string(root.join(&row.id).join("thread.jsonl"))
            .unwrap()
            .contains("ToolStep")
    );
    let first = p.sample(1).unwrap();
    let untrusted = proposal::digest(first).unwrap();
    let (prompt, claims, _) = p.analysis(&row, None).unwrap();
    let body = json!(prompt.messages).to_string();
    assert!(!body.contains(&untrusted) && !body.contains(&r.job_id));
    assert!(!claims.contains(&json!({"seq":1,"column":0,"metric":"Q"})));

    // Only manipulate archives in this test's private workspace. Restore before assertions.
    let archive = std::fs::read_dir(paths().v1.join("runs"))
        .unwrap()
        .filter_map(Result::ok)
        .map(|d| d.path().join(format!("run-{}", approved.point_requests[2])))
        .find(|path| path.is_dir())
        .unwrap();
    let result_path = archive.join("results.h5");
    let missing = archive.join("missing.h5");
    std::fs::rename(&result_path, &missing).unwrap();
    let partial = actor.project(&session, generation, &key).await;
    std::fs::rename(&missing, &result_path).unwrap();
    let partial = partial.unwrap();
    assert_eq!(partial.view["points"][2]["status"], "unavailable");
    assert!(partial.view["points"][2].get("sample").is_none());
    assert!(partial.sample(6).is_err());
    assert!(partial
        .fresh(p.view["view_digest"].as_str().unwrap())
        .is_err());
    assert_eq!(partial.verified.len(), 2);
    std::fs::write(lab.join("partial.json"), partial.view.to_string()).unwrap();
    let metrics = archive.join("metrics.json");
    let opts: export::Options =
        serde_json::from_slice(&std::fs::read(lab.join("options.json")).unwrap()).unwrap();
    let meta = super::preview_export(&session, &actor, generation, opts.clone())
        .await
        .unwrap();
    assert_eq!(meta["charts"], 1);
    let clean = std::fs::read(&metrics).unwrap();
    std::fs::write(&metrics, [&clean[..], b" "].concat()).unwrap();
    let corrupt = actor.project(&session, generation, &key).await;
    let save = super::export_snapshot(&actor, &session, generation, opts, Default::default()).await;
    std::fs::write(&metrics, clean).unwrap();
    assert!(corrupt.is_err());
    assert!(save.is_err());
    let stale_run = p.sample(6).unwrap();
    let gap_seq = p.view["points"][2]["sample"]["source"]["seq"]
        .as_u64()
        .unwrap();
    let first_seq = p.view["points"][0]["sample"]["source"]["seq"]
        .as_u64()
        .unwrap();
    let user = "旧消息私密备注";
    journal::record(&root, &mut row, Kind::User, json!({"text":user})).unwrap();
    document::record(
        &root,
        &mut row,
        vec![air_run.clone(), stale_run.clone()],
        "local",
    )
    .unwrap();
    let (prompt, claims, text) = partial.analysis(&row, None).unwrap();
    msg.text = text;
    let answer = format!("[[fact:r{first_seq}c1:Q]] [[fact:r{gap_seq}c1:Q]]");
    let net = Arc::new(Fake::new(vec![
        tool(
            "get_run_result",
            &json!({"number":first["number"]}).to_string(),
        ),
        chat(json!({"content":answer}), json!("stop")) + "data: [DONE]\n\n",
    ]));
    turn.net = net.clone();
    let visible = turn
        .respond(
            &mut row,
            &mut gate,
            None,
            &msg,
            None,
            prompt,
            claims,
            None,
            &memory,
            Some(&partial),
        )
        .await
        .unwrap();
    assert!(visible["text"].as_str().unwrap().contains("引用未核验"));
    let answer = journal::data(row.events.last().unwrap()).unwrap();
    assert!(answer["text"].as_str().unwrap().contains("引用未核验"));
    assert_eq!(answer["segments"][1]["reference"]["seq"], first_seq);
    let log = net.1.lock().unwrap().clone();
    assert_eq!(log.len(), 2);
    for req in log {
        let body = req["messages"].to_string();
        assert!(body.contains(&format!("r{first_seq}c1")));
        for forbidden in [
            user,
            &format!("r{gap_seq}c1"),
            stale_run["job_id"].as_str().unwrap(),
            first["job_id"].as_str().unwrap(),
            "sealed_ledger_index",
            "proposal_hash",
            PRIVATE,
        ] {
            assert!(!body.contains(forbidden))
        }
    }
    for (name, args) in [
        ("propose_case", air),
        ("submit_run", json!({})),
        ("resume_run", json!({"number":first["number"]})),
        ("get_run_result", json!({"number":stale_run["number"]})),
        (
            "compare_runs",
            json!({"numbers":[first["number"],stale_run["number"]]}),
        ),
    ] {
        let (prompt, claims, _) = partial.analysis(&row, None).unwrap();
        turn.net = Arc::new(Fake::new(vec![tool(name, &args.to_string())]));
        assert!(turn
            .respond(
                &mut row,
                &mut gate,
                None,
                &msg,
                None,
                prompt,
                claims,
                None,
                &memory,
                Some(&partial)
            )
            .await
            .is_err());
    }
    assert_eq!(count().await, before + 4);
    session.current(generation).await.unwrap().shutdown().await;
}

fn memory_case() -> crate::harness::memory::LoadedMemory {
    crate::harness::memory::LoadedMemory {
        snapshot: Some(context::MemorySnapshot {
            content: "## 项目用语\n- 减少术语\n- 样件内部编号不能对外显示\n- 水\n- K".into(),
        }),
        fingerprint: "on".into(),
        enabled: true,
        bytes: 55,
        warning: None,
    }
}
#[test]
fn memory_echo_precedes_every_frame_and_replay() {
    use crate::harness::memory::scrub_echo;
    let mem = memory_case();
    let active = mem.snapshot.as_ref();
    let svc = service().service;
    let req = TurnRequest {
        instructions: context::STATIC_INSTRUCTIONS,
        messages: &[],
        tools_enabled: true,
        cache_key: None,
    };
    let start = chat(
        json!({"content":"### 显式工程偏好\n> **项目用语**\n1. 减"}),
        Value::Null,
    ) + &chat(
        json!({"content":"少 术语\n样件内部编\n号不能对外显示\n水温和300K [[fact:r9c1:Q]]"}),
        Value::Null,
    );
    let mut deltas = vec![];
    let reply = provider::turn_with_memory(
        &Fake::new(vec![start.clone() + &tool("list_presets", "{}")]),
        &svc,
        &secret(),
        &Abort::new(),
        &req,
        active,
        &mut |s| deltas.push(s.to_owned()),
    )
    .unwrap();
    assert_eq!(deltas.len(), 1);
    assert!(reply.text == deltas[0] && reply.replay[0]["content"] == reply.text);
    assert!(reply.text.contains("水温和300K [[fact:r9c1:Q]]"));
    for part in [
        "项目用语",
        "显式工程偏好",
        "少 术语",
        "不能对外显示",
        PRIVATE,
    ] {
        assert!(!json!(reply.replay).to_string().contains(part));
    }
    assert!(!scrub_echo("- 水\n- K", active).contains('水'));
    for bad in [
        start.clone(),
        start.clone() + &tool("list_presets", "{}") + &chat(json!({"content":"late"}), Value::Null),
        start.clone() + &tool("get_run_result", "{\"number\":\"减少术语\"}"),
        start
            + &chat(json!({"content":"s"}), Value::Null)
            + &chat(json!({"content":"k-test-sentinel-12345678"}), json!("stop"))
            + "data: [DONE]\n\n",
    ] {
        let mut buffered = false;
        assert!(provider::turn_with_memory(
            &Fake::new(vec![bad]),
            &svc,
            &secret(),
            &Abort::new(),
            &req,
            active,
            &mut |_| buffered = true
        )
        .is_err());
        assert!(!buffered);
    }
    let marker = context::MemorySnapshot {
        content: "secretphrase".into(),
    };
    assert!(!scrub_echo("[[fact:r1c1:secretphrase]]", Some(&marker)).contains("secretphrase"));
    let mut streaming = vec![];
    let stream = chat(json!({"content":"普通输出".repeat(30)}), Value::Null)
        + &chat(json!({"content":"结束"}), json!("stop"))
        + "data: [DONE]\n\n";
    provider::turn_with_memory(
        &Fake::new(vec![stream]),
        &svc,
        &secret(),
        &Abort::new(),
        &req,
        None,
        &mut |s| streaming.push(s.to_owned()),
    )
    .unwrap();
    assert!(streaming.len() > 1);
}

#[tokio::test]
async fn automatic_compaction_only_sends_main_turn() {
    let root = paths().v1.join("local-compaction-test");
    let mut row = journal::create(&root).unwrap();
    document::record(
        &root,
        &mut row,
        vec![sample_run(1, 1., 3., false)],
        "binding",
    )
    .unwrap();
    for i in 0..6 {
        journal::record(
            &root,
            &mut row,
            Kind::User,
            json!({"text":format!("历史问题{i}")}),
        )
        .unwrap()
    }
    let session = Session::default();
    session
        .active_generation
        .store(1, std::sync::atomic::Ordering::Release);
    let msg = Message {
        id: row.id.clone(),
        hash: row.hash.clone(),
        request_id: uuid().unwrap(),
        provider_id: "deepseek".into(),
        text: "检查结果".into(),
        references: vec![],
        selected_studies: vec![],
        selected_picks: vec![],
        direct: false,
    };
    let sentinel = "减少术语";
    let net = Arc::new(Fake::new(vec![
        chat(json!({"content":sentinel}), json!("stop")) + "data: [DONE]\n\n",
        chat(json!({"content":"正常回答"}), json!("stop")) + "data: [DONE]\n\n",
    ]));
    let mut turn = Turn {
        session: &session,
        generation: 1,
        root: &root,
        entry: service(),
        key: Arc::new(secret()),
        abort: Abort::new(),
        net: net.clone(),
        emit: Arc::new(move |s| assert!(!s.contains(sentinel))),
        trace: Arc::new(|_| panic!()),
    };
    let mut gate = Gate::default();
    let loaded = memory_case();
    let result = turn
        .run_tracked(&mut row, &mut gate, None, &msg, Some(50_000), None, &loaded)
        .await
        .unwrap();
    assert!(!result.to_string().contains(sentinel));
    assert_eq!(net.1.lock().unwrap().len(), 1);
    let (_, c) = compaction::latest(&row).unwrap().unwrap();
    assert_eq!(c.trigger, "auto");
    assert_eq!(c.mode, "deterministic_only");
    assert_eq!(c.evidence_seqs, [2]);
    turn.run_tracked(&mut row, &mut gate, None, &msg, None, None, &loaded)
        .await
        .unwrap();
    let log = net.1.lock().unwrap().clone();
    assert_eq!(log.len(), 2);
    for r in log {
        assert_eq!(r["messages"][0]["content"], context::STATIC_INSTRUCTIONS);
        assert_eq!(r.to_string().matches(sentinel).count(), 1);
    }
    let disk = std::fs::read_to_string(root.join(&row.id).join("thread.jsonl")).unwrap();
    assert!(!disk.contains(sentinel));
    let plan = compaction::plan(&row, 50000, 1, 1, true).unwrap().unwrap();
    assert!(!plan.transcript.contains(sentinel));
    turn.abort.cancel();
    assert!(turn
        .run_tracked(&mut row, &mut gate, None, &msg, Some(50_000), None, &loaded)
        .await
        .is_err());
    assert_eq!(net.1.lock().unwrap().len(), 2);
    turn.abort = Abort::new();
    turn.entry.service.model = "deepseek-reasoner".into();
    assert!(turn.run(&mut row, &mut gate, &msg).await.is_err());
    assert_eq!(net.1.lock().unwrap().len(), 2);
}

#[test]
fn steps_are_bounded_ephemeral_and_finish_once() {
    use crate::harness::trace::{Sink, Step};
    let out = Arc::new(std::sync::Mutex::new(vec![]));
    let copy = out.clone();
    let sink: Sink = Arc::new(move |v| copy.lock().unwrap().push(v));
    let abort = Abort::new();
    let (thread, request) = (uuid().unwrap(), uuid().unwrap());
    assert!(Step::start(&sink, &abort, 7, &thread, &request, 1, "untrusted").is_err());
    {
        let mut step =
            Step::start(&sink, &abort, 7, &thread, &request, 1, "get_run_result").unwrap();
        step.runs(&[8]);
        step.ok();
    }
    {
        let mut step = Step::start(&sink, &abort, 7, &thread, &request, 2, "propose_case").unwrap();
        step.denied();
    }
    {
        let _step = Step::start(&sink, &abort, 7, &thread, &request, 3, "compare_runs").unwrap();
        abort.cancel();
    }
    let events = out.lock().unwrap();
    assert_eq!(events.len(), 6);
    for (i, e) in events.iter().enumerate() {
        assert_eq!(e.as_object().unwrap().len(), 12);
        assert_eq!(e["format"], "ToolStep/v1");
        assert_eq!(e["seq"], i + 1);
        assert_eq!(
            e["phase"],
            ["start", "ok", "start", "error", "start", "cancelled"][i]
        );
        if i % 2 == 0 {
            assert_eq!(e["elapsed_ms"], 0)
        }
        if i != 1 {
            assert_eq!(e["summary"], json!({}))
        }
    }
    assert_eq!(events[1]["summary"], json!({"number":8}));
    assert_eq!(events[5]["reason_code"], "interrupted");
}

#[test]
fn gate_p0_1_fluid_side_subject_and_explicit_fluid_change() {
    use crate::harness::{instruction::Instruction, policy, proposal::Proposal, sweep};
    let text = "用上海二维计算，A侧温度350 K，水侧速度0.3 m/s";
    let ok_cfg = check_case(
        "shanghai-2d",
        text,
        &[("a_temperature", "350 K"), ("b_velocity", "0.3 m/s")],
    )
    .unwrap();
    assert_eq!(ok_cfg["fluid_A"]["type"], "air");
    assert_eq!(ok_cfg["fluid_A"]["T_in_K"], 350.);
    assert_eq!(ok_cfg["fluid_B"]["type"], "water");
    assert_eq!(ok_cfg["fluid_B"]["u_mps"], 0.3);
    // Must reject swapping A to water and putting 0.3 m/s on A.
    assert!(check_case(
        "shanghai-2d",
        text,
        &[
            ("a_temperature", "350 K"),
            ("a_fluid", "水"),
            ("a_velocity", "0.3 m/s"),
        ],
    )
    .is_err());
    // Bare fluid after comma without change verb also resolves to original side, never hijacking A.
    let bare = "用上海二维计算，A侧温度350 K，水入口速度0.3 m/s";
    assert!(check_case(
        "shanghai-2d",
        bare,
        &[("a_temperature", "350 K"), ("b_velocity", "0.3 m/s")],
    )
    .is_ok());
    assert!(check_case(
        "shanghai-2d",
        bare,
        &[
            ("a_temperature", "350 K"),
            ("a_fluid", "水"),
            ("a_velocity", "0.3 m/s"),
        ],
    )
    .is_err());
    // Auto-solve allows the right-side proposal only when an approved index backs it, never without one.
    let (ev_idx, test_idx) = test_measured_pair();
    let mut sources = std::collections::BTreeMap::new();
    sources.insert("fluid_A.T_in_K".into(), json!({"origin":"你说的"}));
    sources.insert("fluid_B.u_mps".into(), json!({"origin":"你说的"}));
    let p_good = Proposal {
        preset: "shanghai-2d".into(),
        sources,
        snapshot: json!({"grid":{"cell_count":4092},"config":ok_cfg,"report":{"warnings":[],"calibration_evidence":ev_idx}}),
        proposal_hash: "a".repeat(64),
    };
    assert!(!policy::automatic_with_memory(&p_good, text, false));
    assert!(policy::automatic_with_memory_and_index(
        &p_good, text, false, &test_idx
    ));
    // Sweep mixed-side subject: 水侧 resolves to b_velocity, rejects a_velocity.
    let sweep_text = "用上海二维计算，扫描水侧入口速度，分别取 0.1、0.2、0.3 m/s";
    let words = Instruction::parse(sweep_text).unwrap();
    let cfg = crate::engine::fixture("shanghai-2d");
    let good_in: sweep::SweepInput = serde_json::from_value(json!({
        "base_kind":"preset","preset":"shanghai-2d","parameter":"b_velocity",
        "mode":"values","quotes":["0.1 m/s","0.2 m/s","0.3 m/s"]
    }))
    .unwrap();
    assert!(sweep::check_input(&words, sweep_text, &good_in, &cfg).is_ok());
    let bad_in: sweep::SweepInput = serde_json::from_value(json!({
        "base_kind":"preset","preset":"shanghai-2d","parameter":"a_velocity",
        "mode":"values","quotes":["0.1 m/s","0.2 m/s","0.3 m/s"]
    }))
    .unwrap();
    assert!(sweep::check_input(&words, sweep_text, &bad_in, &cfg).is_err());
    // Explicit fluid change on named subject ("把空气侧工质设置为水") MUST NOT be dropped (P0-1).
    let named_change = "用上海二维计算，把空气侧工质设置为水，A侧温度350 K";
    assert!(check_case("shanghai-2d", named_change, &[("a_temperature", "350 K")]).is_err());
    assert!(check_case(
        "shanghai-2d",
        named_change,
        &[("b_fluid", "水"), ("a_temperature", "350 K")]
    )
    .is_err());
    let swapped = check_case(
        "shanghai-2d",
        named_change,
        &[("a_fluid", "水"), ("a_temperature", "350 K")],
    )
    .unwrap();
    assert_eq!(swapped["fluid_A"]["type"], "water");
    assert_eq!(swapped["fluid_A"]["T_in_K"], 350.);
    // Same named fluid change combined with a sweep must also require a_fluid in base_changes.
    let sweep_named = "用上海二维计算，把空气侧工质设置为水，扫描 A 侧速度 15、20 m/s";
    let words_sn = Instruction::parse(sweep_named).unwrap();
    let drop_fluid_sweep: sweep::SweepInput = serde_json::from_value(json!({
        "base_kind":"preset","preset":"shanghai-2d","parameter":"a_velocity",
        "mode":"values","quotes":["15 m/s","20 m/s"],"base_changes":[]
    }))
    .unwrap();
    assert!(
        sweep::check_input_with_base(&words_sn, sweep_named, &drop_fluid_sweep, &cfg, &cfg)
            .is_err()
    );
    let keep_fluid_sweep: sweep::SweepInput = serde_json::from_value(json!({
        "base_kind":"preset","preset":"shanghai-2d","parameter":"a_velocity",
        "mode":"values","quotes":["15 m/s","20 m/s"],
        "base_changes":[{"field":"a_fluid","quote":"水"}]
    }))
    .unwrap();
    let mut after_fluid = cfg.clone();
    after_fluid["fluid_A"]["type"] = json!("water");
    assert!(sweep::check_input_with_base(
        &words_sn,
        sweep_named,
        &keep_fluid_sweep,
        &cfg,
        &after_fluid
    )
    .is_ok());
}

#[test]
fn gate_p1_2_memory_zero_width_punctuation_and_clause_scrub() {
    use crate::harness::{export, memory::scrub_echo};
    let snap_plain = context::MemorySnapshot {
        content: "内部样件代号蓝鲸".into(),
    };
    let snap_punct = context::MemorySnapshot {
        content: "内部样件代号蓝鲸。".into(),
    };
    let snap_clause = context::MemorySnapshot {
        content: "内部样件代号蓝鲸，优先压降".into(),
    };
    // Zero-width space smuggling must be scrubbed and cannot be restored by export.
    let zwsp = "回复：内部样件\u{200b}代号蓝鲸";
    let scrubbed_zwsp = scrub_echo(zwsp, Some(&snap_plain));
    assert!(!scrubbed_zwsp.contains("蓝鲸") && !scrubbed_zwsp.contains('\u{200b}'));
    assert!(scrubbed_zwsp.contains("〔偏好已隐藏〕"));
    // Omitted trailing punctuation and single-clause echo must also be scrubbed.
    let scrubbed_punct = scrub_echo("回复：内部样件代号蓝鲸", Some(&snap_punct));
    assert!(!scrubbed_punct.contains("蓝鲸"));
    let scrubbed_clause = scrub_echo("回复：内部样件代号蓝鲸", Some(&snap_clause));
    assert!(!scrubbed_clause.contains("蓝鲸"));
    // Cross-frame ZWSP echo through provider::turn_with_memory must scrub reply and reject tool calls.
    let svc = service().service;
    let req = TurnRequest {
        instructions: context::STATIC_INSTRUCTIONS,
        messages: &[],
        tools_enabled: true,
        cache_key: None,
    };
    let split = chat(json!({"content":"内部样件\u{200b}"}), Value::Null)
        + &chat(json!({"content":"代号蓝鲸"}), json!("stop"))
        + "data: [DONE]\n\n";
    let mut emitted = String::new();
    let ans = provider::turn_with_memory(
        &Fake::new(vec![split]),
        &svc,
        &secret(),
        &Abort::new(),
        &req,
        Some(&snap_plain),
        &mut |s| emitted.push_str(s),
    )
    .unwrap();
    assert!(
        !ans.text.contains("蓝鲸") && !emitted.contains("蓝鲸") && !emitted.contains('\u{200b}')
    );
    let bad_tool = chat(json!({"content":""}), Value::Null)
        + &tool("get_run_result", "{\"number\":\"内部样件\\u200b代号蓝鲸\"}");
    assert!(provider::turn_with_memory(
        &Fake::new(vec![bad_tool]),
        &svc,
        &secret(),
        &Abort::new(),
        &req,
        Some(&snap_plain),
        &mut |_| {}
    )
    .is_err());
    // Export renders scrubbed assistant reply without leaking raw secret.
    assert!(!export::passage(&ans.text).contains("蓝鲸"));
    assert!(!export::passage(&scrubbed_zwsp).contains("蓝鲸"));
    // Curly quotes in preference + quote-stripped reply and newline-containing tool args (P1-2).
    let snap_curly = context::MemorySnapshot {
        content: "内部样件代号“蓝鲸”".into(),
    };
    let curly_split = chat(json!({"content":"内部样件"}), Value::Null)
        + &chat(json!({"content":"代号蓝鲸"}), json!("stop"))
        + "data: [DONE]\n\n";
    let mut curly_emitted = String::new();
    let curly_ans = provider::turn_with_memory(
        &Fake::new(vec![curly_split]),
        &svc,
        &secret(),
        &Abort::new(),
        &req,
        Some(&snap_curly),
        &mut |s| curly_emitted.push_str(s),
    )
    .unwrap();
    assert!(
        !curly_ans.text.contains("蓝鲸")
            && !curly_emitted.contains("蓝鲸")
            && !export::passage(&curly_ans.text).contains("蓝鲸")
    );
    let newline_tool = chat(json!({"content":""}), Value::Null)
        + &tool("get_run_result", "{\"note\":\"内部样件\\n代号蓝鲸\"}");
    assert!(provider::turn_with_memory(
        &Fake::new(vec![newline_tool]),
        &svc,
        &secret(),
        &Abort::new(),
        &req,
        Some(&snap_curly),
        &mut |_| {}
    )
    .is_err());
    // ASCII sentence-ending period (while preserving decimals), ordinary square brackets, and U+180B (P1-2).
    let snap_period = context::MemorySnapshot {
        content: "内部样件代号蓝鲸. 优先压降\nInternal codename BlueWhale. Keep 0.3 m/s".into(),
    };
    let period_split = chat(json!({"content":"内部样件"}), Value::Null)
        + &chat(json!({"content":"代号蓝鲸 [[fact:r9c1:Q]]"}), json!("stop"))
        + "data: [DONE]\n\n";
    let mut period_emitted = String::new();
    let period_ans = provider::turn_with_memory(
        &Fake::new(vec![period_split]),
        &svc,
        &secret(),
        &Abort::new(),
        &req,
        Some(&snap_period),
        &mut |s| period_emitted.push_str(s),
    )
    .unwrap();
    assert!(
        !period_ans.text.contains("蓝鲸")
            && !period_emitted.contains("蓝鲸")
            && period_ans.text.contains("[[fact:r9c1:Q]]")
            && !export::passage(&period_ans.text).contains("蓝鲸")
    );
    assert!(
        !scrub_echo("Reply: Internal codename BlueWhale", Some(&snap_period))
            .to_ascii_lowercase()
            .contains("bluewhale")
    );
    assert!(scrub_echo("Keep 0.3 m/s", Some(&snap_period)).contains("〔偏好已隐藏〕"));
    let period_tool = chat(json!({"content":""}), Value::Null)
        + &tool("get_run_result", "{\"note\":\"内部样件\\n代号蓝鲸\"}");
    assert!(provider::turn_with_memory(
        &Fake::new(vec![period_tool]),
        &svc,
        &secret(),
        &Abort::new(),
        &req,
        Some(&snap_period),
        &mut |_| {}
    )
    .is_err());
    let snap_bracket = context::MemorySnapshot {
        content: "内部样件[代号]蓝鲸".into(),
    };
    assert!(!scrub_echo("内部样件代号蓝鲸", Some(&snap_bracket)).contains("蓝鲸"));
    assert!(!scrub_echo("内部样件[代号]蓝鲸", Some(&snap_plain)).contains("蓝鲸"));
    assert!(!scrub_echo("内部样件\u{180b}代号蓝鲸", Some(&snap_plain)).contains("蓝鲸"));
    assert!(!scrub_echo("内部样件\u{180b}代号蓝鲸", Some(&snap_plain)).contains('\u{180b}'));
    // Leading decimals must not be stripped as list numbers, while real numbered lists still strip.
    let snap_dec = context::MemorySnapshot {
        content: "23.5 ℃. 优先压降\n0.35. 优先压降\n0.3 m/s. 优先压降\n1. 列表首项\n2) 列表二项\n3、列表三项"
            .into(),
    };
    let dec_split = chat(json!({"content":"温度为 23."}), Value::Null)
        + &chat(json!({"content":"5 ℃"}), json!("stop"))
        + "data: [DONE]\n\n";
    let mut dec_emitted = String::new();
    let dec_ans = provider::turn_with_memory(
        &Fake::new(vec![dec_split]),
        &svc,
        &secret(),
        &Abort::new(),
        &req,
        Some(&snap_dec),
        &mut |s| dec_emitted.push_str(s),
    )
    .unwrap();
    assert!(
        !dec_ans.text.contains("23.5")
            && !dec_emitted.contains("23.5")
            && !export::passage(&dec_ans.text).contains("23.5")
    );
    let dec_tool =
        chat(json!({"content":""}), Value::Null) + &tool("get_run_result", "{\"note\":\"23.5 ℃\"}");
    assert!(provider::turn_with_memory(
        &Fake::new(vec![dec_tool]),
        &svc,
        &secret(),
        &Abort::new(),
        &req,
        Some(&snap_dec),
        &mut |_| {}
    )
    .is_err());
    assert!(!scrub_echo("系数 0.35", Some(&snap_dec)).contains("0.35"));
    assert!(!scrub_echo("流速 0.3 m/s", Some(&snap_dec)).contains("0.3"));
    assert!(!scrub_echo("注意列表首项", Some(&snap_dec)).contains("列表首项"));
    assert!(!scrub_echo("注意列表二项", Some(&snap_dec)).contains("列表二项"));
    assert!(!scrub_echo("注意列表三项", Some(&snap_dec)).contains("列表三项"));
}

#[test]
fn gate_p1_3_cross_thread_provenance_and_p2_2_expired_discard() {
    use crate::harness::{proposal, submission, sweep};
    let tid_a = uuid().unwrap();
    let tid_b = uuid().unwrap();
    let sid = uuid().unwrap();
    let shash = "a".repeat(64);
    let phash = "b".repeat(64);
    let hit_a = json!({
        "found": true, "attempt_route": "run.full", "number": 1,
        "source": {
            "kind": "report", "id": tid_a, "label": "报告算例",
            "proposal_hash": phash, "sweep_id": sid, "sweep_hash": shash, "point_index": 0
        }
    });
    assert!(submission::source_matches(
        &hit_a,
        &tid_a,
        Some(&phash),
        Some((&sid, &shash, 0))
    ));
    // Wrong thread, wrong sweep_id, wrong point_index, wrong proposal_hash, or missing source all rejected.
    assert!(!submission::source_matches(
        &hit_a,
        &tid_b,
        Some(&phash),
        Some((&sid, &shash, 0))
    ));
    assert!(!submission::source_matches(
        &hit_a,
        &tid_a,
        Some(&phash),
        Some((&sid, &shash, 1))
    ));
    assert!(!submission::source_matches(
        &hit_a,
        &tid_a,
        Some(&"c".repeat(64)),
        Some((&sid, &shash, 0))
    ));
    assert!(!submission::source_matches(
        &json!({"found": true, "number": 1}),
        &tid_a,
        Some(&phash),
        Some((&sid, &shash, 0))
    ));
    // P2-2: SweepGate::discard idempotently releases an unapproved sweep even when not in memory (e.g. after 900s TTL).
    let root = paths().v1.join("gate-p2-2-discard");
    let mut row = journal::create(&root).unwrap();
    let p0_hash = "d".repeat(64);
    let p1_hash = "e".repeat(64);
    let sw_hash = proposal::digest(&json!({
        "format": "Sweep/v1", "sweep_id": sid, "base_kind": "preset",
        "auto_grid": true, "parameter": "a_velocity", "points": [p0_hash, p1_hash]
    }))
    .unwrap();
    journal::record(
        &root,
        &mut row,
        Kind::Sweep,
        json!({
            "format": "Sweep/v1", "phase": "proposed", "sweep_id": sid, "sweep_hash": sw_hash,
            "base_kind": "preset", "base_label": "上海 2D", "base_preset": "shanghai-2d",
            "base_run": null, "base_changes": [], "auto_grid": true,
            "parameter": "a_velocity", "parameter_label": "A 入口速度", "mode": "values",
            "points": [
                {"index":0,"label":"10 m/s","proposal_hash":p0_hash,"actual_shape":[132,31],"cell_count":4092,"warning_count":0,"warnings":[]},
                {"index":1,"label":"11 m/s","proposal_hash":p1_hash,"actual_shape":[132,31],"cell_count":4092,"warning_count":0,"warnings":[]}
            ],
            "total_cells": 8184
        }),
    )
    .unwrap();
    let mut gate = sweep::SweepGate::default();
    assert!(gate.discard(&row, 1, &sid, &sw_hash).is_ok());
    assert!(gate.discard(&row, 1, &sid, &sw_hash).is_ok());
    assert!(gate.discard(&row, 1, &sid, &"0".repeat(64)).is_err());
    // Old unapproved plan A MUST NOT delete a newer live pending plan B in SweepGate (P2-2).
    let sid_b = uuid().unwrap();
    let sw_hash_b = proposal::digest(&json!({
        "format": "Sweep/v1", "sweep_id": sid_b, "base_kind": "preset",
        "auto_grid": true, "parameter": "a_velocity", "points": [p0_hash, p1_hash]
    }))
    .unwrap();
    let plan_b = sweep::SweepProposal {
        sweep_id: sid_b.clone(),
        sweep_hash: sw_hash_b.clone(),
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
            sweep::SweepPointPlan {
                view: sweep::SweepPointView {
                    calibration_evidence: None,
                    index: 0,
                    label: "12 m/s".into(),
                    proposal_hash: p0_hash.clone(),
                    actual_shape: vec![132, 31],
                    cell_count: 4092,
                    warning_count: 0,
                    warnings: vec![],
                },
                snapshot: json!({}),
            },
            sweep::SweepPointPlan {
                view: sweep::SweepPointView {
                    calibration_evidence: None,
                    index: 1,
                    label: "13 m/s".into(),
                    proposal_hash: p1_hash.clone(),
                    actual_shape: vec![132, 31],
                    cell_count: 4092,
                    warning_count: 0,
                    warnings: vec![],
                },
                snapshot: json!({}),
            },
        ],
        total_cells: 8184,
    };
    journal::record(&root, &mut row, Kind::Sweep, plan_b.event_payload()).unwrap();
    gate.offer(&row, 1, plan_b).unwrap();
    assert!(gate.peek(&row, 1).is_some());
    assert!(gate.discard(&row, 1, &sid, &sw_hash).is_err());
    assert!(gate.peek(&row, 1).is_some());
    assert!(gate.discard(&row, 1, &sid_b, &sw_hash_b).is_ok());
    assert!(gate.peek(&row, 1).is_none());
    // Idempotent second discard of latest B succeeds; stale A still rejected.
    assert!(gate.discard(&row, 1, &sid_b, &sw_hash_b).is_ok());
    assert!(gate.discard(&row, 1, &sid, &sw_hash).is_err());
}

#[test]
fn deleting_inactive_provider_key_preserves_active_provider() {
    let root = paths()
        .v1
        .join(format!("profile-del-inactive-{}", uuid().unwrap()));
    std::fs::create_dir_all(&root).unwrap();
    let mut state = Settings::load(&root).unwrap();
    let openai = state.find("openai").unwrap().service.clone();
    state
        .update(
            &root,
            openai,
            Some(Secret::input("sk-openai-active-key-123456".into()).unwrap()),
            false,
        )
        .unwrap();
    assert_eq!(state.active, "openai");

    let deepseek = state.find("deepseek").unwrap().service.clone();
    state
        .update(
            &root,
            deepseek.clone(),
            Some(Secret::input("sk-deepseek-inactive-key-789012".into()).unwrap()),
            false,
        )
        .unwrap();
    // Switch active back to openai by updating openai without changing its key.
    let openai_now = state.find("openai").unwrap().service.clone();
    state.update(&root, openai_now, None, false).unwrap();
    assert_eq!(state.active, "openai");

    // Delete inactive deepseek key: active provider must remain openai.
    state.update(&root, deepseek, None, true).unwrap();
    assert_eq!(state.active, "openai");
    assert!(state.find("deepseek").unwrap().credential_id.is_none());
    assert!(state.find("openai").unwrap().credential_id.is_some());
}

#[test]
fn legacy_v01_multi_run_journal_and_h30_anchor_protection() {
    use crate::harness::{comparison, memory};
    let make_run = |num: u64, jid: &str, q: f64| {
        json!({
            "format": "RunFacts/v1",
            "job_id": jid,
            "result_id": uuid().unwrap(),
            "case_id": uuid().unwrap(),
            "root_job_id": jid,
            "attempt_no": 1,
            "metrics_sha256": "a".repeat(64),
            "build_sha256": "b".repeat(64),
            "config_sha256": format!("{:064x}", num),
            "axes_sha256": "c".repeat(64),
            "geometry": {"tpms": "Gyroid", "L_cell_mm": 6.0, "t_wall_mm": 0.6},
            "ports": {"A": {"dir": 0}, "B": {"dir": 3}},
            "settings_sha256": "d".repeat(64),
            "result_sha256": "e".repeat(64),
            "number": num,
            "label": format!("算例 #{num}"),
            "row_version": 1,
            "state": "completed",
            "topology": "Gyroid",
            "dimension": 3,
            "actual_shape": [10, 6, 6],
            "requested_shape": [10, 6, 6],
            "cell_count": 360,
            "inlets": {
                "A": {"type": "air", "T_in_K": 360.0, "P_in_Pa": 101325.0, "u_mps": 10.0, "control": "velocity", "mass_flow_kg_s": null},
                "B": {"type": "water", "T_in_K": 300.0, "P_in_Pa": 150000.0, "u_mps": 0.2, "control": "velocity", "mass_flow_kg_s": null}
            },
            "metrics": {
                "Q": {"value": q, "unit": "W", "status": "available"},
                "dP_A": {"value": 100.0, "unit": "Pa", "status": "available"},
                "dP_B": {"value": 50.0, "unit": "Pa", "status": "available"},
                "T_out_A": {"value": 340.0, "unit": "K", "status": "available"},
                "T_out_B": {"value": 310.0, "unit": "K", "status": "available"},
                "energy_imbalance_rel": {"value": 1e-6, "unit": "1", "status": "available"}
            },
            "converged": true,
            "physics_ok": true,
            "applicability_ok": true,
            "eligibility": "eligible",
            "diagnostics": [],
            "nu_only_applicability": false,
            "reasons": []
        })
    };
    let r1 = make_run(1, "11111111-1111-4111-8111-111111111111", 100.0);
    let r2 = make_run(2, "22222222-2222-4222-8222-222222222222", 120.0);
    // P1-R01: legacy runs without H30 produce the exact 6-field Comparison/v1 object (no engineering_rows or pec).
    let cmp = comparison::compare(&[r1.clone(), r2.clone()]).unwrap();
    assert!(cmp.get("engineering_rows").is_none());
    assert!(cmp.get("pec").is_none());
    let root = paths().v1.join(format!("legacy-cmp-{}", uuid().unwrap()));
    std::fs::create_dir_all(&root).unwrap();
    let mut row = journal::create(&root).unwrap();
    let set = document::record(
        &root,
        &mut row,
        vec![r1.clone(), r2.clone()],
        "compare_runs",
    )
    .unwrap();
    assert!(set["comparison"].get("engineering_rows").is_none());
    let reopened = journal::open_latest(&root, &row.id).unwrap();
    assert_eq!(reopened.events.len(), 2);
    let decoded = journal::data(&reopened.events[1]).unwrap();
    assert_eq!(decoded["id"], set["id"]);
    assert!(document::validate(&row.id, 2, &decoded).is_ok());
    // Tampering a metric value must still be rejected by document::validate.
    let mut tampered = decoded.clone();
    tampered["runs"][0]["metrics"]["Q"]["value"] = json!(999.0);
    assert!(document::validate(&row.id, 2, &tampered).is_err());
    // Mixing legacy + H30 adds engineering_rows and pec cleanly.
    let mut r2_h30 = r2;
    r2_h30["metrics"]["Nu_A"] = json!({"value": 25.0, "unit": "1", "status": "available"});
    let mixed = comparison::compare(&[r1, r2_h30]).unwrap();
    assert!(mixed["engineering_rows"].is_array());
    assert!(mixed["pec"]["A"].is_array());
    // P2-A01: static instructions list H30 keys, and preference scrubbing preserves H30 [[fact:...]] anchors.
    assert!(context::STATIC_INSTRUCTIONS.contains("LMTD"));
    assert!(context::STATIC_INSTRUCTIONS.contains("Nu_A/B"));
    let snap = context::MemorySnapshot {
        content: "重点关注 Nu_A 与 LMTD 指标".into(),
    };
    let scrubbed = memory::scrub_echo("结果 [[fact:r2c1:Nu_A]] 与 [[fact:r2c1:LMTD]]", Some(&snap));
    assert!(scrubbed.contains("[[fact:r2c1:Nu_A]]"));
    assert!(scrubbed.contains("[[fact:r2c1:LMTD]]"));
}

#[test]
fn calibration_groups_and_legacy_fact_identity() {
    let root = paths().v1.join("calibration-and-legacy");
    let mut row = journal::create(&root).unwrap();
    let legacy = sample_run(1, 12.0, 3.0, true);
    let set = document::record(&root, &mut row, vec![legacy.clone()], "get_run_result").unwrap();
    let mut co2 = legacy.clone();
    co2["inlets"]["B"]["type"] = json!("co2");
    assert!(crate::harness::facts::projection(&co2)["physics_note"].is_string());
    assert!(co2.get("physics_note").is_none());
    let mut historical = legacy.clone();
    historical.as_object_mut().unwrap().remove("label");
    historical.as_object_mut().unwrap().remove("diagnostics");
    assert_eq!(set["runs"][0], historical);
    let sealed = json!({"format":"FactSet/v1","thread_id":row.id,"seq":row.seq,"origin":"get_run_result","runs":[historical],"comparison":null});
    assert_eq!(
        set["id"],
        crate::harness::proposal::digest(&sealed).unwrap()
    );
    assert!(crate::harness::facts::projection(&legacy)["physics_label"]
        .as_str()
        .unwrap()
        .contains("cfd_smooth"));
    assert_eq!(
        document::lookup(&row, set["seq"].as_u64().unwrap()).unwrap(),
        set
    );
    let mut hx = sample_run(2, 14.0, 3.0, false);
    let mut evidence = extrapolated_calibration("solved");
    evidence["dimension"] = json!(2);
    for side in ["A", "B"] {
        evidence["sides"][side]["fluid"] = hx["inlets"][side]["type"].clone();
        evidence["sides"][side]["resolved_u_mps"] = hx["inlets"][side]["u_mps"].clone();
        evidence["sides"][side]["topology"] = hx["topology"].clone();
    }
    hx["calibration_evidence"] = evidence;
    let pair = document::record(&root, &mut row, vec![legacy, hx.clone()], "local").unwrap();
    let d = &pair["comparison"];
    assert_eq!(d["grouped_only"], true);
    assert_eq!(d["design_eligible"], false);
    assert_eq!(d["rows"], json!([]));
    assert_eq!(d["groups"].as_array().unwrap().len(), 2);
    assert!(d.get("pec").is_none());
    let mut tampered = pair.clone();
    tampered["runs"][1]["calibration_evidence"]["resources_sha256"] = json!("f".repeat(64));
    assert!(document::validate(&row.id, row.seq, &tampered).is_err());
    document::validate(&row.id, row.seq, &pair).unwrap();
    // Unverified/synthetic measured campaign IDs and mixed measured_match flags must all be rejected.
    for fake_id in [json!(""), json!("   "), json!("NO-SUCH-CAMPAIGN")] {
        let mut forged = hx.clone();
        let mut fe = synthetic_measured("solved", fake_id);
        fe["dimension"] = json!(2);
        for side in ["A", "B"] {
            fe["sides"][side]["fluid"] = forged["inlets"][side]["type"].clone();
            fe["sides"][side]["resolved_u_mps"] = forged["inlets"][side]["u_mps"].clone();
            fe["sides"][side]["topology"] = forged["topology"].clone();
        }
        forged["calibration_evidence"] = fe;
        assert!(crate::harness::facts::check(&forged).is_err());
        assert!(document::record(&root, &mut row, vec![forged], "get_run_result").is_err());
    }
    let mut contradictory = hx.clone();
    contradictory["calibration_evidence"]["sides"]["A"]["measured_match"] = json!(true);
    assert!(crate::harness::facts::check(&contradictory).is_err());
    assert!(document::record(&root, &mut row, vec![contradictory], "get_run_result").is_err());
    let mut stray_id = hx.clone();
    stray_id["calibration_evidence"]["sides"]["A"]["campaign_record_id"] =
        json!("NO-SUCH-CAMPAIGN");
    assert!(crate::harness::facts::check(&stray_id).is_err());
    let mut noted = hx.clone();
    noted["physics_note"] = json!("原实测标定内");
    noted["physics_label"] = json!("原实测标定内");
    assert!(crate::harness::facts::check(&noted).is_err());
    let cleaned = document::record(&root, &mut row, vec![noted], "get_run_result").unwrap();
    assert!(cleaned["runs"][0].get("physics_note").is_none());
    assert!(cleaned["runs"][0].get("physics_label").is_none());
    document::validate(&row.id, row.seq, &cleaned).unwrap();
    // R3-03: report_facts decoration adds read_only=true, calibration_evidence=null, physics_label, and CO2 note;
    // document::record strips view fields to keep sealed FactSet/v1 hashes identical.
    let dec_air = super::decorate_report_facts(sample_run(1, 12.0, 3.0, true));
    assert_eq!(dec_air["read_only"], true);
    assert!(dec_air["calibration_evidence"].is_null());
    assert_eq!(dec_air["physics_label"], "历史原口径 · cfd_smooth");
    assert!(dec_air.get("physics_note").is_none());
    let mut co2_legacy = sample_run(1, 12.0, 3.0, true);
    co2_legacy["inlets"]["B"]["type"] = json!("co2");
    let dec_co2 = super::decorate_report_facts(co2_legacy.clone());
    assert_eq!(dec_co2["read_only"], true);
    assert!(dec_co2["calibration_evidence"].is_null());
    assert_eq!(dec_co2["physics_label"], "历史原口径 · cfd_smooth");
    assert!(dec_co2["physics_note"]
        .as_str()
        .unwrap()
        .contains("普通 CO₂"));
    let sealed_plain = document::snapshot(co2_legacy);
    let sealed_dec = document::snapshot(dec_co2);
    assert_eq!(sealed_dec, sealed_plain);
    assert!(sealed_dec.get("read_only").is_none());
    assert!(sealed_dec.get("calibration_evidence").is_none());
}

const B3_ID: &str = "249d2fd8-3f4b-4d40-85e5-f84eef027fb9";
const B3_OLD: &[u8] = include_bytes!("../../../tests/fixtures/harness_v2/legacy.jsonl");
const B3_LOG: &[u8] = include_bytes!("../../../tests/fixtures/harness_v2/mixed.jsonl");
fn b3_open(n: usize) -> (std::path::PathBuf, journal::Summary) {
    let root = paths().v1.join(uuid().unwrap());
    let dir = root.join(B3_ID);
    std::fs::create_dir_all(&dir).unwrap();
    let log = dir.join("thread.jsonl");
    let bytes = B3_LOG
        .split_inclusive(|&b| b == b'\n')
        .take(n)
        .flatten()
        .copied()
        .collect::<Vec<_>>();
    std::fs::write(&log, &bytes).unwrap();
    let row = journal::open_latest(&root, B3_ID).unwrap();
    assert_eq!(std::fs::read(log).unwrap(), bytes);
    (root, row)
}

#[test]
fn b3_frozen_journal_and_canonical_projection() {
    use crate::harness::study_report::*;
    let vec: Value = serde_json::from_str(include_str!(
        "../../../tests/fixtures/harness_v2/canonical.json"
    ))
    .unwrap();
    assert_eq!(digest(&vec["value"]).unwrap(), vec["digest"]);
    assert_eq!(
        hex(vec["canonical"].as_str().unwrap().as_bytes()).unwrap(),
        vec["digest"]
    );
    assert_ne!(digest(&json!(-0.0)).unwrap(), digest(&json!(0.0)).unwrap());
    assert!(B3_LOG.starts_with(B3_OLD));
    assert_eq!(
        hex(B3_OLD).unwrap(),
        "9f8a03acb4315d18d09c028e5ddc5ecc7d435fbaa2f70f680eb948599d5f5da5"
    );
    assert_eq!(
        hex(B3_LOG).unwrap(),
        "78c45823f3bd20cf72b03686591c122c4747c6afaee5bc92938855b4d73de5eb"
    );
    let (root, mut old) = b3_open(13);
    let (_, mixed) = b3_open(21);
    let mut last = "0".repeat(64);
    for e in &mixed.events {
        assert_eq!(e.prev_hash, last);
        last = e.digest().unwrap();
    }
    assert_eq!(mixed.hash, last);
    let set = journal::data(&mixed.events[13]).unwrap();
    let old_head = old.hash.clone();
    let written = record(
        &root,
        &mut old,
        "promotion",
        vec![set["columns"][0].clone()],
        None,
    )
    .unwrap();
    assert_eq!(written, set);
    assert_eq!(old.events[13].prev_hash, old_head);
    assert!(std::fs::read(root.join(B3_ID).join("thread.jsonl"))
        .unwrap()
        .starts_with(B3_OLD));
    let (_, compact) = compaction::latest(&mixed).unwrap().unwrap();
    assert_eq!(compact.evidence_seqs, vec![4, 14, 15]);
    let table = ledger::ledger_table(&mixed, &compact.evidence_seqs).unwrap();
    for s in ["s14c1", "q15", "min_normal_mm"] {
        assert!(table.contains(s), "{s}")
    }
    let claims = Claims::from_thread(&mixed).unwrap();
    for s in [
        "s14c1:Q",
        "q15:min_normal_mm",
        "q15:unresolved_boxes",
        "r4c1:Q",
    ] {
        assert!(
            claims.parse(&format!("[[fact:{s}]]"))["segments"][1]["reference"].is_object(),
            "{s}"
        );
    }
    for s in [
        "s14c0:Q",
        "q15:export_allowed",
        "q15:Q",
        "r14c1:Q",
        "s16c1:Q",
    ] {
        assert_eq!(claims.parse(&format!("[[fact:{s}]]"))["text"], "引用未核验");
    }
}

#[test]
fn b3_shared_corruption_corpus() {
    use crate::harness::{events::Record, study_report::digest};
    let vectors: Vec<(String, usize, String, Value)> = serde_json::from_str(include_str!(
        "../../../tests/fixtures/harness_v2/mutations.json"
    ))
    .unwrap();
    for (name, n, op, value) in vectors {
        let mut log = Vec::new();
        for (i, line) in B3_LOG.split_inclusive(|&b| b == b'\n').take(n).enumerate() {
            if i + 1 < n {
                log.extend_from_slice(line);
                continue;
            }
            let mut r: Record = serde_json::from_slice(line).unwrap();
            let mut p = journal::data(&r.event).unwrap();
            match op.as_str() {
                "version" => r.event.schema_version = value.as_u64().unwrap() as u32,
                "seq" => r.event.seq = value.as_u64().unwrap(),
                "hash" | "truncate" | "repeat" => {}
                "duplicate" => {
                    r.event.payload =
                        Some(r.event.payload.unwrap().replacen('{', "{\"seq\":15,", 1))
                }
                path => {
                    if path == "extra" {
                        p["extra"] = json!(1)
                    } else {
                        *p.pointer_mut(path).unwrap() = value.clone()
                    }
                    let k = if n == 17 { "study_proposal_hash" } else { "id" };
                    if matches!(n, 14 | 15 | 17) {
                        p.as_object_mut().unwrap().remove(k);
                        p[k] = json!(digest(&p).unwrap());
                    }
                    r.event.payload = Some(p.to_string());
                }
            }
            r.hash = if op == "hash" {
                "0".repeat(64)
            } else {
                r.event.digest().unwrap()
            };
            log.extend(serde_json::to_vec(&r).unwrap());
            if op != "truncate" {
                log.push(b'\n')
            }
            if op == "repeat" {
                r.event.seq += 1;
                r.event.prev_hash = r.hash;
                r.hash = r.event.digest().unwrap();
                log.extend(serde_json::to_vec(&r).unwrap());
                log.push(b'\n');
            }
        }
        let err = journal::decode(B3_ID, &log)
            .err()
            .unwrap_or_else(|| panic!("accepted {name}"));
        assert_eq!(err.contains("更高"), name == "higher", "{name}");
        assert_eq!(err.contains("尾行"), name == "truncated", "{name}");
    }
}

#[test]
fn b3_grouping_identity_and_manual_gate() {
    use crate::harness::{comparison, study_report, study_tools, tools};
    let (_, row) = b3_open(17);
    let set = journal::data(&row.events[13]).unwrap();
    let first = &set["columns"][0];
    let mut second = first.clone();
    second["reference"]["pick"]["key"]["index"] = json!(1);
    assert!(comparison::study(&[first.clone(), first.clone()]).is_err());
    let cmp = comparison::study(&[first.clone(), second.clone()]).unwrap();
    assert_eq!(cmp["grouped_only"], false);
    assert_eq!(cmp["rows"].as_array().unwrap().len(), 2);
    let history = journal::data(&row.events[3]).unwrap();
    let mixed = comparison::typed(&[
        comparison::Source::Workbench(&history["runs"][0]),
        comparison::Source::Candidate(first),
    ])
    .unwrap();
    assert_eq!(mixed["grouped_only"], true);
    assert_eq!(mixed["rows"], json!([]));
    assert!(mixed["baseline"].is_null());
    assert_eq!(mixed["design_eligible"], false);
    let screening: Value = serde_json::from_str(include_str!(
        "../../../tests/fixtures/harness_v2/screening.json"
    ))
    .unwrap();
    study_report::column(&screening).unwrap();
    for key in [
        "grid",
        "condition",
        "dimension",
        "settings_sha256",
        "policy",
        "inlets",
        "ports",
        "resources_sha256",
        "build_sha256",
        "screening",
        "units",
    ] {
        let mut c = second.clone();
        match key {
            "screening" => c = screening.clone(),
            "units" => c["metrics"]["Q"]["unit"] = json!("W/m"),
            _ => c[key] = Value::Null,
        }
        let cmp = comparison::study(&[first.clone(), c]).unwrap();
        assert_eq!(cmp["grouped_only"], true, "{key}");
        assert!(cmp["baseline"].is_null());
        assert_eq!(cmp["rows"], json!([]));
        assert_eq!(cmp["design_eligible"], false);
        assert!(!cmp["changed_factors"].as_array().unwrap().is_empty());
    }
    let r = &first["reference"];
    assert!(study_tools::validate_scope(&[], &[r.clone(), r.clone()]).is_err());
    assert!(study_tools::validate_scope(&vec![r["pick"]["key"]["ref"].clone(); 5], &[]).is_err());
    let p = journal::data(&row.events[16]).unwrap();
    let selection = json!([r]);
    let mut gate = policy::StudyGate::default();
    let card = gate
        .offer(&row, 4, p.clone(), selection.clone(), &service())
        .unwrap();
    let token = card["token"].as_str().unwrap();
    let hash = p["study_proposal_hash"].as_str().unwrap();
    assert!(gate.peek(&row, 5, token, hash, &selection).is_err());
    assert!(gate.peek(&row, 4, token, hash, &json!([])).is_err());
    assert!(gate.peek(&row, 4, token, "wrong", &selection).is_err());
    assert!(gate.consume(&row, 4, token, hash, &selection).is_ok());
    assert!(gate.consume(&row, 4, token, hash, &selection).is_err());
    for responses in [false, true] {
        let schemas = tools::schemas(responses);
        for (def, &name) in schemas.iter().zip(tools::NAMES.iter()) {
            let f = if responses { def } else { &def["function"] };
            assert_eq!(f["name"], name);
            assert_eq!(f["parameters"]["additionalProperties"], false);
        }
        for denied in [
            "ntop_save",
            "ntop_build",
            "ntop_configure",
            "ntop_recover",
            "study.submit",
            "report_submit",
        ] {
            assert!(!tools::NAMES.contains(&denied));
            assert!(!study_tools::is_study(denied));
            assert!(!study_tools::allowed(&json!({"kind":denied})));
        }
    }
}

#[test]
fn b3_crash_cut_receipt_is_idempotent() {
    let (root, mut row) = b3_open(18);
    let a = journal::data(&row.events[17]).unwrap();
    let hit = json!({"found":true,"origin":submission::study_origin(B3_ID,&a),"kind":"preview","settled":false,
        "job":{"request_id":a["request_id"],"job_id":uuid().unwrap()}});
    for path in [
        "/origin/thread_id",
        "/origin/proposal_seq",
        "/origin/study_proposal_hash",
        "/origin/task_sha256",
        "/job/request_id",
        "/kind",
    ] {
        let mut bad = hit.clone();
        *bad.pointer_mut(path).unwrap() = Value::Null;
        assert!(submission::study_receipt(&root, &mut row, 18, &bad).is_err());
        assert_eq!(row.seq, 18);
    }
    for _ in 0..2 {
        row = journal::open_latest(&root, B3_ID).unwrap();
        submission::study_receipt(&root, &mut row, 18, &hit).unwrap();
        assert_eq!(row.seq, 19);
    }
}

fn b3_tool(responses: bool, name: &str, args: Value) -> String {
    let args = args.to_string();
    if !responses {
        return tool(name, &args);
    }
    let item =
        json!({"id":"fc-1","call_id":"call-1","type":"function_call","name":name,"arguments":args});
    [
        json!({"type":"response.output_item.added","item":item}),
        json!({"type":"response.function_call_arguments.delta","item_id":"fc-1","delta":args}),
        json!({"type":"response.function_call_arguments.done","item_id":"fc-1","arguments":args}),
        json!({"type":"response.completed","response":{"status":"completed","output":[item]}}),
    ]
    .into_iter()
    .enumerate()
    .map(|(i, mut v)| {
        v["sequence_number"] = json!(i);
        format!("event: {}\ndata: {v}\n\n", v["type"].as_str().unwrap())
    })
    .collect()
}

pub(crate) async fn b3_worker(session: &Session, generation: u32, pick: &Value) {
    use crate::{harness::study_report as facts, study};
    let root = paths().v1.join("threads");
    let count = || study::REPORT_SUBMITS.load(std::sync::atomic::Ordering::SeqCst);
    let source = {
        let mut w = session.current(generation).await.unwrap();
        let data = facts::rpc(&mut w, json!({"v":1,"op":"report_facts","pick":pick}))
            .await
            .unwrap();
        data["column"]["reference"].clone()
    };
    for responses in [false, true] {
        let before = count();
        let mut row = journal::create(&root).unwrap();
        let mut gate = Gate::default();
        let mut entry = service();
        entry.service.provider_id = "openai".into();
        entry.service.model = "gpt-4.1".into();
        entry.service.models[0].id = entry.service.model.clone();
        entry.service.base_url = "https://api.openai.com/v1".into();
        if responses {
            entry.service.protocol = Protocol::OpenaiResponses
        }
        let mut turn = Turn {
            session,
            generation,
            root: &root,
            entry,
            key: Arc::new(secret()),
            abort: Abort::new(),
            net: Arc::new(Fake::new(vec![])),
            emit: Arc::new(|_| {}),
            trace: Arc::new(|_| {}),
        };
        let msg = Message {
            id: row.id.clone(),
            hash: row.hash.clone(),
            request_id: uuid().unwrap(),
            provider_id: "openai".into(),
            text: "离线预览 pick1，采样=2×2×2，最小壁厚=1 mm".into(),
            references: vec![],
            selected_studies: vec![pick["key"]["ref"].clone()],
            selected_picks: vec![source.clone()],
            direct: true,
        };
        for (name, args) in [
            ("get_study_candidate", json!({"pick_alias":"pick2"})),
            ("get_study_summary", json!({"study_alias":"study2"})),
            (
                "get_study_candidate",
                json!({"pick_alias":"pick1","path":"secret"}),
            ),
            (
                "inspect_geometry_qc",
                json!({"pick_alias":"pick1","execute":true}),
            ),
            (
                "compare_study_candidates",
                json!({"pick_aliases":["pick1","pick1"]}),
            ),
            (
                "propose_ntop_preview",
                json!({"pick_alias":"pick1","changes":[{"field":"counts","quote":"采样=8×8×8"}]}),
            ),
            (
                "propose_fine_verify",
                json!({"pick_alias":"pick1","changes":[]}),
            ),
            (
                "propose_study_optimization",
                json!({"base_alias":"study1","mode":"continuous","changes":[]}),
            ),
            (
                "propose_quick_design",
                json!({"base_alias":"study1","changes":[]}),
            ),
            ("submit_run", json!({})),
            ("ntop_save", json!({})),
            ("ntop_build", json!({})),
            ("ntop_configure", json!({})),
            ("ntop_recover", json!({})),
            ("study.report_submit", json!({})),
        ] {
            turn.net = Arc::new(Fake::new(vec![b3_tool(responses, name, args)]));
            assert!(turn.run(&mut row, &mut gate, &msg).await.is_err(), "{name}");
        }
        assert_eq!(count(), before);
        let net = Arc::new(Fake::new(vec![
            b3_tool(responses, "list_studies", json!({})),
            b3_tool(
                responses,
                "get_study_summary",
                json!({"study_alias":"study1"}),
            ),
            b3_tool(
                responses,
                "get_study_candidate",
                json!({"pick_alias":"pick1"}),
            ),
            b3_tool(
                responses,
                "inspect_geometry_qc",
                json!({"pick_alias":"pick1"}),
            ),
            b3_tool(
                responses,
                "propose_ntop_preview",
                json!({"pick_alias":"pick1","changes":[
                {"field":"counts","quote":"采样=2×2×2"},{"field":"min_wall_mm","quote":"最小壁厚=1 mm"}]}),
            ),
        ]));
        turn.net = net.clone();
        let card = turn.run(&mut row, &mut gate, &msg).await.unwrap();
        assert_eq!(card["format"], "StudyCard/v1");
        assert!(!card.to_string().contains("docs/"));
        let restored =
            crate::harness::study_tools::executable(&card["study_proposal"]["task"]).unwrap();
        assert_eq!(
            facts::digest(&restored).unwrap(),
            card["study_proposal"]["task_sha256"]
        );
        assert_eq!(count(), before);
        for sent in net.1.lock().unwrap().iter() {
            let data = sent.to_string();
            for denied in [
                "study_token",
                "preview_token",
                "ntop_build",
                source["result_id"].as_str().unwrap(),
                pick["key"]["ref"]["study_id"].as_str().unwrap(),
            ] {
                assert!(!data.contains(denied), "{denied}");
            }
        }
        let p = &card["study_proposal"];
        let selection = json!([msg.selected_studies, msg.selected_picks]);
        let permit = gate
            .study
            .consume(
                &row,
                generation,
                card["token"].as_str().unwrap(),
                p["study_proposal_hash"].as_str().unwrap(),
                &selection,
            )
            .unwrap();
        let a = json!({"proposal_seq":row.seq,"request_id":permit.request,"automatic":false,
            "study_proposal_hash":p["study_proposal_hash"],"task_sha256":p["task_sha256"]});
        let req = json!({"v":1,"op":"report_submit","request_id":permit.request,"task":p["task"],
            "compute_sha256":p["compute_sha256"],"origin":submission::study_origin(&row.id,&a)});
        let lease = study::reserve_report(session, generation, &req, &row.id).unwrap();
        assert!(study::reserve_report(session, generation, &req, &row.id).is_err());
        journal::record(&root, &mut row, Kind::StudyApproved, a).unwrap();
        let seq = row.seq;
        // Cut after the durable approval. Reopen without the gate or any receipt.
        {
            let mut w = session.current(generation).await.unwrap();
            row = journal::open_latest(&root, &row.id).unwrap();
            let mut status = json!({});
            submission::study_reconcile(&mut w, &root, &mut row, 0, &mut status)
                .await
                .unwrap();
            assert_eq!(status["studies"][0]["state"], "unconfirmed");
            assert_eq!(row.seq, seq);
            assert_eq!(count(), before);
        }
        // Lose the direct reply. Only lookup may repair the binding.
        study::test_admit_report(session, lease, &req).await;
        let mut w = session.current(generation).await.unwrap();
        for _ in 0..2 {
            row = journal::open_latest(&root, &row.id).unwrap();
            let mut status = json!({});
            submission::study_reconcile(&mut w, &root, &mut row, 0, &mut status)
                .await
                .unwrap();
            assert_eq!(status["studies"][0]["state"], "completed");
            assert_eq!(
                row.events
                    .iter()
                    .filter(|e| e.kind == Kind::StudyBinding)
                    .count(),
                1
            );
            assert!(row.events.iter().any(|e| e.kind == Kind::QcEvidence));
            assert_eq!(count(), before + 1);
            assert_eq!(
                w.thread_hash(&row.id, Some(&row.hash)).await.unwrap(),
                row.hash
            );
        }
    }
}

#[tokio::test]
async fn b3_read_while_provider_is_streaming() {
    use crate::harness::transport::{Request, Transport};
    use std::sync::{mpsc, Mutex};
    struct Stream {
        started: tokio::sync::Notify,
        release: Mutex<mpsc::Receiver<()>>,
    }
    impl Transport for Stream {
        fn stream(
            &self,
            r: Request<'_>,
            sink: &mut dyn FnMut(&[u8]) -> crate::engine::Reply<()>,
        ) -> crate::engine::Reply<()> {
            sink(chat(json!({"content":"开始"}), Value::Null).as_bytes())?;
            self.started.notify_one();
            self.release
                .lock()
                .unwrap()
                .recv_timeout(std::time::Duration::from_secs(20))
                .unwrap();
            r.abort.check()
        }
    }
    let (tx, rx) = mpsc::channel();
    let net = Arc::new(Stream {
        started: Default::default(),
        release: Mutex::new(rx),
    });
    let (root, b) = b3_open(21);
    let mut a = journal::create(&root).unwrap();
    let actor = super::HarnessActor::default();
    let thread = actor.thread(&a.id).unwrap();
    let mut gate = thread.command().unwrap();
    let request = uuid().unwrap();
    let slot = actor.stream(&a.id, 1, request.clone()).unwrap();
    let session = Session::default();
    let turn = Turn {
        session: &session,
        generation: 1,
        root: &root,
        entry: service(),
        key: Arc::new(secret()),
        abort: slot.1.clone(),
        net: net.clone(),
        emit: Arc::new(|_| {}),
        trace: Arc::new(|_| {}),
    };
    let msg = Message {
        id: a.id.clone(),
        hash: a.hash.clone(),
        request_id: request.clone(),
        provider_id: "deepseek".into(),
        text: QUESTION.into(),
        references: vec![],
        selected_studies: vec![],
        selected_picks: vec![],
        direct: false,
    };
    let read = async {
        net.started.notified().await;
        let other = actor.thread(&b.id).unwrap();
        let _permit = other.command().unwrap();
        let next = actor.stream(&b.id, 1, uuid().unwrap()).unwrap();
        assert!(thread.command().is_err());
        assert!(actor.stream(&uuid().unwrap(), 1, uuid().unwrap()).is_err());
        journal::scan_fence(&root);
        let row = journal::access(&root, &b.id, &b.hash, None).unwrap();
        assert_eq!(row.hash, b.hash);
        assert!(ledger::ledger_table(&row, &[4, 14, 15])
            .unwrap()
            .contains("s14c1"));
        assert!(!actor.abort(&b.id, 1, &request));
        assert!(actor.abort(&msg.id, 1, &request));
        assert!(next.1.check().is_ok());
        tx.send(()).unwrap();
    };
    let (result, ()) = tokio::join!(turn.run(&mut a, &mut gate, &msg), read);
    assert!(result.is_err());
}

pub(crate) async fn b3_proposals(s: &Session, generation: u32, picks: &[Value], quick: bool) {
    use crate::harness::study_report as facts;
    let root = paths().v1.join("threads");
    let mut w = s.current(generation).await.unwrap();
    let mut selected = Vec::new();
    for pick in picks {
        let f = facts::rpc(&mut w, json!({"v":1,"op":"report_facts","pick":pick}))
            .await
            .unwrap();
        selected.push(f["column"]["reference"].clone());
    }
    let mut cases = vec![];
    if quick {
        cases.push(("快速选型 study1，工况1 A侧入口温度=435 K","propose_quick_design",
            json!({"base_alias":"study1","changes":[{"field":"temperature","side":"A","condition":"1","quote":"工况1 A侧入口温度=435 K"}]})));
    } else {
        cases.push(("连续优化 study1，初始点=2","propose_study_optimization",
            json!({"base_alias":"study1","mode":"continuous","changes":[{"field":"n_init","quote":"初始点=2"}]})));
        cases.push(("精网格复核 pick1，精网格=16×12×8","propose_fine_verify",
            json!({"pick_alias":"pick1","changes":[{"field":"fine_grid","quote":"精网格=16×12×8"}]})));
    }
    for responses in [false, true] {
        for (text, name, args) in &cases {
            let mut row = journal::create(&root).unwrap();
            let mut entry = service();
            entry.service.provider_id = "openai".into();
            entry.service.model = "gpt-4.1".into();
            entry.service.models[0].id = entry.service.model.clone();
            entry.service.base_url = "https://api.openai.com/v1".into();
            if responses {
                entry.service.protocol = Protocol::OpenaiResponses
            }
            let mut streams = vec![];
            if quick {
                streams.push(b3_tool(
                    responses,
                    "compare_study_candidates",
                    json!({"pick_aliases":["pick1","pick2"]}),
                ));
            }
            streams.push(b3_tool(responses, name, args.clone()));
            let turn = Turn {
                session: s,
                generation,
                root: &root,
                entry,
                key: Arc::new(secret()),
                abort: Abort::new(),
                net: Arc::new(Fake::new(streams)),
                emit: Arc::new(|_| {}),
                trace: Arc::new(|_| {}),
            };
            let msg = Message {
                id: row.id.clone(),
                hash: row.hash.clone(),
                request_id: uuid().unwrap(),
                provider_id: "openai".into(),
                text: text.to_string(),
                references: vec![],
                selected_studies: vec![picks[0]["key"]["ref"].clone()],
                selected_picks: selected.clone(),
                direct: true,
            };
            let card = turn
                .run(&mut row, &mut Gate::default(), &msg)
                .await
                .unwrap_or_else(|e| panic!("{name}: {e}"));
            assert_eq!(card["format"], "StudyCard/v1");
            assert!(!card.to_string().contains("docs/"));
            let restored =
                crate::harness::study_tools::executable(&card["study_proposal"]["task"]).unwrap();
            assert_eq!(
                facts::digest(&restored).unwrap(),
                card["study_proposal"]["task_sha256"]
            );
            assert_eq!(
                card["study_proposal"]["grounding"][0]["quote"],
                args["changes"][0]["quote"]
            );
            assert!(row.events.iter().all(|e| !matches!(
                e.kind,
                Kind::Approved | Kind::StudyApproved | Kind::Binding | Kind::StudyBinding
            )));
            assert_eq!(
                w.thread_hash(&row.id, Some(&row.hash)).await.unwrap(),
                row.hash
            );
        }
    }
}

#[tokio::test]
async fn b3_archived_study_and_qc_exports() {
    use crate::harness::{export, study_report as facts};
    let (_, mixed) = b3_open(21);
    let root = paths().v1.join(uuid().unwrap());
    let mut row = journal::create(&root).unwrap();
    let mut claims = Claims::default();
    let c = journal::data(&mixed.events[13]).unwrap()["columns"][0].clone();
    let s = facts::record(&root, &mut row, "promotion", vec![c], None).unwrap();
    claims.grant_study(&s);
    let mut qc = journal::data(&mixed.events[14]).unwrap();
    for k in ["format", "thread_id", "seq", "origin", "id"] {
        qc.as_object_mut().unwrap().remove(k);
    }
    let q = facts::record(&root, &mut row, "inspect_geometry_qc", vec![], Some(qc)).unwrap();
    claims.grant_study(&q);
    journal::record(
        &root,
        &mut row,
        Kind::Assistant,
        claims.parse("换热量 [[fact:s2c1:Q]] 和最小壁厚 [[fact:q3:min_normal_mm]]"),
    )
    .unwrap();
    let session = Session::default();
    session
        .active_generation
        .store(1, std::sync::atomic::Ordering::Release);
    for format in ["html", "markdown"] {
        let opts:export::Options=serde_json::from_value(json!({"id":row.id,"hash":row.hash,"through_seq":row.seq,"format":format,
            "include_prompts":true,"include_ai_notes":true,"include_incomplete_appendix":true,"embed_png":false})).unwrap();
        let out = export::freeze(
            &root,
            journal::open_latest(&root, &row.id).unwrap(),
            opts,
            &session,
            1,
            Default::default(),
        )
        .await
        .unwrap();
        assert_eq!(out.meta["status"], "历史快照，原件未复核");
        let result = String::from_utf8(out.bytes).unwrap();
        for k in [
            "研究候选",
            "几何核查",
            "s2c1",
            "q3",
            "0.6 mm",
            q["qc_sha256"].as_str().unwrap(),
            s["id"].as_str().unwrap(),
        ] {
            assert!(result.contains(k), "{format}: {k}");
        }
        for denied in [
            "study_token",
            "preview_token",
            q["reference"]["result_id"].as_str().unwrap(),
        ] {
            assert!(!result.contains(denied));
        }
    }
}

#[test]
fn b3_instruction_units_side_and_literals() {
    use crate::harness::instruction::Instruction;
    let mut task = json!({"kind":"parametric","conditions":[{"condition_id":"额定","P_in_A_Pa":150000.0}],"search":{"n_init":2}});
    let args = json!([{"field":"pressure","quote":"工况额定 A侧入口压力=0.2 MPa","side":"A","condition":"额定"},
        {"field":"n_init","quote":"初始点=4"}]);
    let text = "参数化优化 study2，工况额定 A侧入口压力=0.2 MPa，初始点=4";
    let ground = Instruction::study(text, "参数化优化", "study2", &args, &mut task).unwrap();
    assert_eq!(ground[0]["unit"], "Pa");
    assert_eq!(task["conditions"][0]["P_in_A_Pa"], 200000.);
    assert_eq!(task["search"]["n_init"], 4);
    for bad in [
        format!("不要{text}"),
        format!("{text}，执行建模"),
        text.replace("A侧", "B侧"),
        text.replace("0.2", "0.3"),
        text.replace("MPa", "kPa"),
        text.replace("study2", "study1"),
        format!("{text}，初始点=4"),
    ] {
        assert!(
            Instruction::study(&bad, "参数化优化", "study2", &args, &mut task.clone()).is_err()
        );
    }
}

#[test]
fn b3_proposal_config_is_closed_before_restore() {
    use crate::harness::study_tools::executable;
    let fixture: Value = serde_json::from_str(include_str!(
        "../../../../tests/python/worker/fixtures/study_v1/continuous_hx_request.json"
    ))
    .unwrap();
    let task = &fixture["request"]["task"];
    let mut projection = task.clone();
    let nu = projection["base"]["config"]["sco2_nu"]
        .as_object_mut()
        .unwrap();
    nu.remove("source");
    nu.remove("applicability");
    assert_eq!(executable(&projection).unwrap(), *task);
    assert!(executable(task).is_err());
    for (k, v) in [("path", json!("docs/file")), ("Nx", json!(true))] {
        let mut edited = projection.clone();
        edited["base"]["config"]["solver"][k] = v;
        assert!(executable(&edited).is_err());
    }
}

fn adjoint_proposal(root: &std::path::Path, row: &mut journal::Summary) -> Value {
    use crate::harness::{study_report as facts, study_tools};
    let fixture: Value = serde_json::from_str(include_str!(
        "../../../../tests/python/worker/fixtures/study_v1/continuous_hx_request.json"
    ))
    .unwrap();
    let mut base = fixture["request"]["task"]["base"].clone();
    base["config"]["geometry"]["delta_levelset"] = json!(0.0);
    let mut task = json!({"kind":"adjoint","topology":"Gyroid","base":base,
        "field_spec":{"n_ctrl_x":2,"n_ctrl_y":2,"n_ctrl_z":2,"spline_order":1,"symmetric_y":false,
            "L_bounds":[7.02,7.60],"t_bounds":[0.405,0.499]},
        "smoothness":{"kind":"spline_gradient_v1","max_grad_L":0.035,"max_grad_t":0.005},
        "adjoint":{"steps":2,"max_evaluations":32,"initial_mm":[7.251,0.48],"min_wall_mm":0.405,
            "filter_radius_m":[0.008,0.006],"smooth_weight":0.002,"penalty":2,"pressure_factor":[1.03,1.03],
            "branch_policy":"one_sided","qc":"after_solve"}});
    let source = json!({"study_id":uuid().unwrap(),"attempt_id":uuid().unwrap(),"revision":2,"evidence_sha256":"b".repeat(64)});
    let text = "伴随优化 study1";
    journal::record(root, row, Kind::User, json!({"text":text,"references":[]})).unwrap();
    let task_hash = facts::digest(&task).unwrap();
    for k in ["source", "applicability"] {
        task["base"]["config"]["sco2_nu"]
            .as_object_mut()
            .unwrap()
            .remove(k);
    }
    let mut p = json!({"format":"StudyProposal/v1","kind":"adjoint","thread_id":row.id,
        "user_seq":row.seq,"user_sha256":facts::hex(text.as_bytes()).unwrap(),"source_refs":[source],
        "grounding":[],"base_sha256":task_hash,"task_sha256":task_hash,"task":task,
        "compute_sha256":"c".repeat(64),"engine_sha256":"d".repeat(64),"resources_sha256":"e".repeat(64),
        "cost":study_tools::cost(&task,&json!(1)).unwrap(),"warnings":["未列出的参数沿用所选研究，请逐项核对。"]});
    p["study_proposal_hash"] = json!(facts::digest(&p).unwrap());
    p
}

#[test]
fn adjoint_requires_exact_kind_task_and_fresh_manual_consent() {
    use crate::harness::{study_report as facts, study_tools as tools};
    let (root, mut row) = b3_open(13);
    let p = adjoint_proposal(&root, &mut row);
    let task = tools::executable(&p["task"]).unwrap();
    assert!(tools::allowed(&task));
    assert_eq!(p["cost"]["control_dim"], 16);
    assert_eq!(p["cost"]["solves_bound"], 130);
    let basis = json!({"read_only":false,"original":task});
    let args = json!({"mode":"adjoint","changes":[]});
    tools::optimization_basis(&basis, &args).unwrap();
    for kind in [
        "quick",
        "parametric",
        "continuous",
        "resume",
        "export",
        "ntop_build",
        "research_handoff",
    ] {
        let mut other = basis.clone();
        other["original"]["kind"] = json!(kind);
        assert!(tools::optimization_basis(&other, &args).is_err());
        assert!(tools::optimization_basis(&basis, &json!({"mode":kind,"changes":[]})).is_err());
        assert!(!tools::allowed(&other["original"]));
    }
    assert!(tools::optimization_basis(
        &basis,
        &json!({"mode":"adjoint","changes":[{"field":"n_iter"}]})
    )
    .is_err());
    let mut plan = p.clone();
    plan["threads"] = json!(1);
    tools::check_plan(&p, &task, &plan).unwrap();
    for k in [
        "engine_sha256",
        "compute_sha256",
        "task_sha256",
        "resources_sha256",
        "threads",
    ] {
        let mut bad = plan.clone();
        bad[k] = json!("a".repeat(64));
        assert!(tools::check_plan(&p, &task, &bad).is_err());
    }
    for (path, value) in [
        ("/task/adjoint/steps", json!(3)),
        ("/cost/solves_bound", json!(1)),
        ("/base_sha256", json!("f".repeat(64))),
        ("/kind", json!("continuous")),
    ] {
        let mut bad = p.clone();
        *bad.pointer_mut(path).unwrap() = value;
        bad.as_object_mut().unwrap().remove("study_proposal_hash");
        bad["study_proposal_hash"] = json!(facts::digest(&bad).unwrap());
        assert!(journal::record(&root, &mut row, Kind::StudyProposal, bad).is_err());
    }
    journal::record(&root, &mut row, Kind::StudyProposal, p.clone()).unwrap();
    let selection = json!([p["source_refs"], []]);
    let entry = service();
    let mut gate = policy::StudyGate::default();
    let hash = p["study_proposal_hash"].as_str().unwrap();
    assert!(gate
        .offer(&row, 7, p.clone(), json!([[], []]), &entry)
        .is_err());
    let card = gate
        .offer(&row, 7, p.clone(), selection.clone(), &entry)
        .unwrap();
    let token = card["token"].as_str().unwrap();
    assert!(gate.peek(&row, 8, token, hash, &selection).is_err());
    assert!(gate.peek(&row, 7, token, hash, &json!([[], []])).is_err());
    let permit = gate.peek(&row, 7, token, hash, &selection).unwrap();
    permit.check_model(&entry).unwrap();
    let mut other = entry.clone();
    other.service.model = "another".into();
    assert!(permit.check_model(&other).is_err());
    assert!(!gate.invalidate_adjoint_token("invalid"));
    assert!(gate.invalidate_adjoint_token(token));
    assert!(gate.consume(&row, 7, token, hash, &selection).is_err());
    let card = gate
        .offer(&row, 7, p.clone(), selection.clone(), &entry)
        .unwrap();
    gate.expire_for_test();
    assert!(gate
        .consume(&row, 7, card["token"].as_str().unwrap(), hash, &selection)
        .is_err());
    assert!(row.events.last().unwrap().kind == Kind::StudyProposal);
}

#[test]
fn adjoint_only_official_results_grant_fact_links() {
    use crate::harness::{study_report as facts, study_tools};
    let (root, mut row) = b3_open(14);
    let mut c = journal::data(&row.events[13]).unwrap()["columns"][0].clone();
    c["kind"] = json!("adjoint");
    c["condition"] = json!("base");
    c["reference"]["pick"]["condition_id"] = json!("base");
    let metrics = json!({"Q_adv_A":100.0,"Q_adv_B":-100.0,"dP_A":10.0,"dP_B":20.0,"T_out_A":330.0,"T_out_B":320.0});
    let mut delta = json!({});
    for (key, v) in metrics.as_object().unwrap() {
        delta[key] = json!(0.0);
        c["metrics"][key] = json!({"value":v,"unit":facts::metric_unit(key,3,false,false).unwrap(),"status":"available"});
    }
    for k in ["mass_flow_A", "mass_flow_B"] {
        c["metrics"][k] = json!({"value":0.01,"unit":"kg/s","status":"available"});
    }
    c["metrics"]["Q"]["value"] = json!(100.0);
    let r = &c["reference"];
    let base = json!({"row_sha256":r["pick"]["key"]["row_sha256"],"result_id":r["result_id"],
        "metrics":metrics,"inlet_mass_kg_s":{"A":0.01,"B":0.01},
        "qualification":{"physical":{"status":"passed","passed":true},
            "design":{"status":"rejected","eligible":false,"reasons":c["reasons"]}},
        "calibration_evidence":{"overall":{"status":"extrapolated","evidence_sha256":c["calibration_evidence"]["evidence_sha256"]}}});
    let mut candidate = base.clone();
    candidate["result_id"] = json!(uuid().unwrap());
    candidate["row_sha256"] = json!("f".repeat(64));
    let h = "a".repeat(64);
    c["adjoint"] = json!({"format":"optimization_adjoint_v1","role":"baseline","source":"official",
        "source_step":0,"task_sha256":h,"control_sha256":h,"sampled_sha256":h,"control_shape":[2,2,2],
        "control_ranges_mm":[[7.2,7.2],[0.45,0.45]],"sampled_ranges_mm":[[7.2,7.2],[0.45,0.45]],
        "states":{"recompute":"passed","comparison":"no_gain","physical":"passed","design":"rejected",
            "qc":"warn","handoff":"disabled"},
        "comparison":{"status":"no_gain","pressure_factor":[1.0,1.0],"limits_Pa":{"dP_A":10.0,"dP_B":20.0},
            "margin_Pa":{"dP_A":0.0,"dP_B":0.0},"improvement_W":0.0,"difference":delta,"relative":delta,
            "inlet_mass_change_kg_s":{"A":0.0,"B":0.0}},
        "trace":{"source":"geometry_surrogate_v1","accepted_steps":2,"evaluations":9,
            "max_replay_defect":1e-11,"max_linear_residual":1e-12},
        "official":{"baseline":base,"candidate":candidate},"design_reasons":c["reasons"],
        "calibration_warnings":["continuous_field"],"qc_warnings":["wall"],"qc_failures":[],"qc_unresolved":[]});
    assert!(facts::record(&root, &mut row, "binding", vec![c.clone()], None).is_err());
    let set = facts::record(
        &root,
        &mut row,
        "inspect_geometry_qc",
        vec![c.clone()],
        None,
    )
    .unwrap();
    let mut claims = Claims::default();
    let aliases = claims.grant_study(&set);
    let alias = &aliases[0];
    let prompt = study_tools::projection(&set, aliases.clone()).to_string();
    assert!(prompt.contains("max_linear_residual") && prompt.contains("warn"));
    for name in [
        "attempt_id",
        "study_id",
        "row_sha256",
        "result_id",
        "task_sha256",
        "study_token",
        "x_decision",
    ] {
        assert!(!prompt.contains(name));
    }
    for key in [
        "Q_adv_A",
        "mass_flow_B",
        "Q_adv_A_W",
        "max_linear_residual",
        "source_step",
        "improvement_W",
    ] {
        let parsed = claims.parse(&format!("[[fact:{alias}:{key}]]"));
        assert_eq!(
            parsed["segments"][1]["reference"].is_object(),
            matches!(key, "Q_adv_A" | "mass_flow_B")
        );
    }
    for (path, value) in [
        ("/adjoint/role", json!("candidate")),
        ("/adjoint/source", json!("geometry_surrogate_v1")),
        ("/reference/pick/key/index", json!(2)),
        ("/adjoint/comparison/difference/Q_adv_A", json!(1.0)),
        ("/adjoint/states/handoff", json!("ready")),
        ("/metrics/Q/value", json!(99.0)),
        ("/metrics/Q_adv_A/value", json!(99.0)),
    ] {
        let mut bad = c.clone();
        *bad.pointer_mut(path).unwrap() = value;
        assert!(facts::column(&bad).is_err(), "{path}");
    }
    c["metrics"]["Q_adv_A_W"] = c["metrics"]["Q_adv_A"].clone();
    assert!(facts::column(&c).is_err());
}

#[test]
fn adjoint_lease_precedes_approval_and_receipt_replays_once() {
    use crate::{harness::study_tools, study};
    let (root, mut row) = b3_open(13);
    let p = adjoint_proposal(&root, &mut row);
    journal::record(&root, &mut row, Kind::StudyProposal, p.clone()).unwrap();
    let selection = json!([p["source_refs"], []]);
    let mut gate = policy::StudyGate::default();
    let card = gate
        .offer(&row, 7, p.clone(), selection.clone(), &service())
        .unwrap();
    let token = card["token"].as_str().unwrap();
    let hash = p["study_proposal_hash"].as_str().unwrap();
    let permit = gate.peek(&row, 7, token, hash, &selection).unwrap();
    let mut approval = json!({"proposal_seq":row.seq,"request_id":permit.request,"automatic":true,
        "study_proposal_hash":hash,"task_sha256":p["task_sha256"]});
    assert!(journal::record(&root, &mut row, Kind::StudyApproved, approval.clone()).is_err());
    approval["automatic"] = json!(false);
    let req = json!({"v":1,"op":"report_submit","request_id":approval["request_id"],
        "task":study_tools::executable(&p["task"]).unwrap(),"compute_sha256":p["compute_sha256"],
        "origin":submission::study_origin(&row.id,&approval)});
    let session = Session::default();
    session
        .active_generation
        .store(7, std::sync::atomic::Ordering::Release);
    let lease = study::reserve_report(&session, 7, &req, &row.id).unwrap();
    assert!(study::reserve_report(&session, 7, &req, &row.id).is_err());
    gate.consume(&row, 7, token, hash, &selection).unwrap();
    assert!(gate.consume(&row, 7, token, hash, &selection).is_err());
    journal::record(&root, &mut row, Kind::StudyApproved, approval.clone()).unwrap();
    assert!(journal::record(&root, &mut row, Kind::StudyApproved, approval.clone()).is_err());
    let seq = row.seq;
    study::release_report(&session, &lease);
    let hit = json!({"found":true,"kind":"adjoint","origin":req["origin"],"state":"completed","settled":true,
        "quality":null,"study_id":uuid().unwrap(),"attempt_id":uuid().unwrap(),
        "job":{"request_id":approval["request_id"],"job_id":uuid().unwrap()}});
    let mut reopened = journal::open_latest(&root, &row.id).unwrap();
    for (path, value) in [
        ("/origin/task_sha256", json!("0".repeat(64))),
        ("/origin/thread_id", json!(uuid().unwrap())),
        ("/kind", json!("continuous")),
        ("/study_id", p["source_refs"][0]["study_id"].clone()),
        ("/quality", json!({})),
    ] {
        let mut bad = hit.clone();
        *bad.pointer_mut(path).unwrap() = value;
        assert!(submission::study_receipt(&root, &mut reopened, seq, &bad).is_err());
    }
    for _ in 0..2 {
        submission::study_receipt(&root, &mut reopened, seq, &hit).unwrap();
        reopened = journal::open_latest(&root, &row.id).unwrap();
    }
    assert_eq!(reopened.seq, seq + 1);
    assert_eq!(
        reopened
            .events
            .iter()
            .filter(|e| e.kind == Kind::StudyBinding)
            .count(),
        1
    );
    assert_eq!(
        journal::data(reopened.events.last().unwrap()).unwrap()["attempt_id"],
        hit["attempt_id"]
    );
}
