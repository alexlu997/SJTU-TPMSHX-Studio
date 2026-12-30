//! A generation owns both pipe ends and one ordered projection of all replies.
use super::{token, JobState, Reply, MAX_FRAME, OFFLINE};
use crate::{ntop_config::Frame, RecoverLock};
use serde_json::{json, Value};
use std::{
    collections::HashMap,
    sync::{
        atomic::{AtomicU64, AtomicU8, Ordering},
        Arc, Mutex, Weak,
    },
    time::Duration,
};
use tokio::{
    io::{AsyncRead, AsyncReadExt, AsyncWrite, AsyncWriteExt},
    sync::{mpsc, oneshot, watch},
    time::{timeout_at, Instant},
};

const SLOTS: usize = 32;
const RESERVED: usize = 8;
const BYTES: usize = 32 << 20;
const CONTROL_BYTES: usize = 256 << 10;
const FULL: &str = "计算服务请求队列已满，请稍后重试";

#[derive(Clone, Copy, PartialEq)]
#[repr(u8)]
pub(super) enum Phase {
    Starting,
    Recovering,
    Online,
    Draining,
    Retired,
}

type Merge = Box<dyn FnOnce(&mut JobState, Reply<Value>) -> Reply<Value> + Send>;
type Key = (u32, u64);

struct Pending {
    method: String,
    bytes: usize,
    priority: bool,
    deadline: Instant,
    merge: Option<Merge>,
    reply: oneshot::Sender<Delivery>,
}

// The receiver can disappear both before and after oneshot::send.
struct Delivery {
    result: Reply<Value>,
    release: Option<(Weak<Core>, String)>,
}
impl Drop for Delivery {
    fn drop(&mut self) {
        if let Some((weak, id)) = self.release.take() {
            if let Some(core) = weak.upgrade() {
                RpcTransport(core).release_later(id);
            }
        }
    }
}

struct Outgoing {
    frame: Frame,
    deadline: Instant,
}
enum Input {
    Message(Value),
    Local(Merge, oneshot::Sender<Reply<Value>>),
    Fault,
}

struct Core {
    generation: u32,
    sequence: AtomicU64,
    phase: AtomicU8,
    pending: Mutex<HashMap<Key, Pending>>,
    control: mpsc::Sender<Outgoing>,
    normal: mpsc::Sender<Outgoing>,
    inputs: mpsc::Sender<Input>,
    stop: watch::Sender<bool>,
    state: Arc<Mutex<JobState>>,
    handles: Arc<Mutex<super::transfer::Handles>>,
}

#[derive(Clone)]
pub(super) struct RpcTransport(Arc<Core>);

fn priority(method: &str) -> bool {
    matches!(
        method,
        "job.status"
            | "job.cancel"
            | "job.pause"
            | "study.control"
            | "study.status"
            | "study.publish_ack"
            | "study.ntop_publish_ack"
            | "result.release_block"
            | "result.cancel_paraview"
            | "result.release_paraview"
            | "sys.shutdown"
    )
}

impl RpcTransport {
    pub(super) fn new(
        generation: u32,
        input: impl AsyncWrite + Unpin + Send + 'static,
        output: impl AsyncRead + Unpin + Send + 'static,
        state: Arc<Mutex<JobState>>,
        handles: Arc<Mutex<super::transfer::Handles>>,
    ) -> Self {
        let (stop, mut closed) = watch::channel(false);
        let (normal, requests) = mpsc::channel(SLOTS - RESERVED);
        let (control, priority) = mpsc::channel(SLOTS);
        let (inputs, incoming) = mpsc::channel(SLOTS);
        let core = Arc::new(Core {
            generation,
            sequence: AtomicU64::new(0),
            phase: AtomicU8::new(Phase::Starting as u8),
            pending: Default::default(),
            control,
            normal,
            inputs: inputs.clone(),
            stop,
            state,
            handles,
        });
        let mut shutdown = closed.clone();
        let weak = Arc::downgrade(&core);
        tokio::spawn(async move {
            tokio::select! {
                _ = shutdown.changed() => {},
                _ = writer(input, priority, requests) => {
                    if let Some(c) = weak.upgrade() { RpcTransport(c).retire(); }
                }
            }
        });
        let mut shutdown = closed.clone();
        tokio::spawn(async move {
            tokio::select! {
                _ = shutdown.changed() => {},
                _ = reader(output, &inputs) => { let _ = inputs.send(Input::Fault).await; }
            }
        });
        let weak = Arc::downgrade(&core);
        tokio::spawn(async move {
            tokio::select! {
                _ = closed.changed() => {},
                _ = merger(weak, incoming) => {},
            }
        });
        Self(core)
    }

    pub(super) fn sequence(&self) -> u64 {
        self.0.sequence.load(Ordering::Relaxed)
    }

    pub(super) fn advance(&self, phase: Phase) {
        self.0.phase.fetch_max(phase as u8, Ordering::AcqRel);
    }

    pub(super) fn alive(&self) -> bool {
        self.0.phase.load(Ordering::Acquire) < Phase::Draining as u8
    }

    pub(super) fn retire(&self) {
        if self.0.phase.swap(Phase::Retired as u8, Ordering::AcqRel) == Phase::Retired as u8 {
            return;
        }
        self.0.stop.send_replace(true);
        let pending = std::mem::take(&mut *self.0.pending.recover_lock());
        drop(pending);
        self.0.handles.recover_lock().retire();
        self.0.state.recover_lock().retire();
    }

    pub(super) async fn local(
        &self,
        apply: impl FnOnce(&mut JobState) -> Reply<Value> + Send + 'static,
    ) -> Reply<Value> {
        let (tx, rx) = oneshot::channel();
        self.0
            .inputs
            .send(Input::Local(Box::new(move |state, _| apply(state)), tx))
            .await
            .map_err(|_| OFFLINE)?;
        rx.await.map_err(|_| OFFLINE)?
    }

    pub(super) async fn call(
        &self,
        method: &str,
        params: Value,
        timeout: Duration,
        private: impl FnOnce(&str, &Value) -> Reply<Frame>,
        merge: Option<Merge>,
    ) -> Reply<Value> {
        let deadline = Instant::now() + timeout;
        let mut current = self.sequence();
        let seq = loop {
            let next = current.checked_add(1).ok_or(OFFLINE)?;
            match self.0.sequence.compare_exchange_weak(
                current,
                next,
                Ordering::Relaxed,
                Ordering::Relaxed,
            ) {
                Ok(_) => break next,
                Err(actual) => current = actual,
            }
        };
        let id = seq.to_string();
        let frame = if method == "study.ntop_bind" {
            private(&id, &params)?
        } else {
            Frame(
                serde_json::to_vec(
                    &json!({"jsonrpc":"2.0","id":id,"method":method,"params":params}),
                )
                .map_err(|_| "请求序列化失败")?,
                false,
            )
        };
        let bytes = frame.0.len();
        if bytes == 0 || bytes > MAX_FRAME {
            return Err("请求超过协议上限".into());
        }
        let priority = priority(method);
        let (reply, mut response) = oneshot::channel();
        let key = (self.0.generation, seq);
        {
            let mut map = self.0.pending.recover_lock();
            let phase = self.0.phase.load(Ordering::Acquire);
            if phase == Phase::Retired as u8 || (phase == Phase::Draining as u8 && !priority) {
                return Err(OFFLINE.into());
            }
            if map.len() >= SLOTS
                || (!priority && map.values().filter(|p| !p.priority).count() >= SLOTS - RESERVED)
                || map.values().map(|p| p.bytes).sum::<usize>() + bytes
                    > BYTES - if priority { 0 } else { CONTROL_BYTES }
            {
                return Err(FULL.into());
            }
            map.insert(
                key,
                Pending {
                    method: method.into(),
                    bytes,
                    priority,
                    deadline,
                    reply,
                    merge,
                },
            );
        }
        let queue = if priority {
            &self.0.control
        } else {
            &self.0.normal
        };
        if queue.try_send(Outgoing { frame, deadline }).is_err() {
            self.0.pending.recover_lock().remove(&key);
            return Err(OFFLINE.into());
        }
        // A closed receiver is a tombstone. Keep its slot charged until the reader consumes it.
        let mut delivered = match timeout_at(deadline, &mut response).await {
            Ok(Ok(value)) => value,
            Ok(Err(_)) => return Err(OFFLINE.into()),
            Err(_) => {
                if matches!(
                    method,
                    "history.submit"
                        | "study.submit"
                        | "study.ntop_recover"
                        | "study.publish_ack"
                        | "study.ntop_publish_ack"
                ) {
                    // Keep the original id charged. Never retry a mutation with a new key.
                    let recovered = self.lookup_uncertain(method, &params).await;
                    if let Ok(confirmed) = recovered {
                        let callback = self
                            .0
                            .pending
                            .recover_lock()
                            .get_mut(&key)
                            .map(|p| p.merge.take());
                        if let Some(projection) = callback {
                            let result = if let Some(merge) = projection {
                                self.local(move |state| merge(state, Ok(confirmed))).await
                            } else {
                                Ok(confirmed)
                            };
                            self.update_owner();
                            return result;
                        }
                    }
                    if let Ok(mut answer) = response.try_recv() {
                        return std::mem::replace(&mut answer.result, Err(String::new()));
                    }
                    self.retire();
                } else if matches!(
                    method,
                    "result.release_block" | "history.set_hidden" | "history.rebuild"
                ) || (method == "history.compute_settings" && params["action"] == "save")
                {
                    self.retire();
                }
                return Err(format!("{OFFLINE}计算服务响应超时"));
            }
        };
        delivered.release = None;
        std::mem::replace(&mut delivered.result, Err(String::new()))
    }

    async fn verify(&self, method: &str, params: Value) -> Reply<Value> {
        Box::pin(self.call(
            method,
            params,
            Duration::from_secs(2),
            |_, _| unreachable!(),
            None,
        ))
        .await
    }

    async fn lookup_uncertain(&self, method: &str, params: &Value) -> Reply<Value> {
        if method == "history.submit" {
            let request = params["request_id"].as_str().ok_or(OFFLINE)?;
            let prior = self
                .verify("history.lookup", json!({"request_id":request}))
                .await?;
            let id = prior["job_id"]
                .as_str()
                .filter(|_| prior["found"] == true)
                .ok_or(OFFLINE)?;
            let job = self.verify("job.status", json!({"job_id":id})).await?;
            if job["job_id"] != id {
                return Err(OFFLINE.into());
            }
            return Ok(json!({"job":job,"number":prior["number"],"created":true}));
        }
        let req = &params["request"];
        if matches!(method, "study.submit" | "study.ntop_recover") {
            let id = req["request_id"].as_str().ok_or(OFFLINE)?;
            let status = self
                .verify(
                    "study.lookup",
                    json!({"request":{"v":1,"op":"lookup","request_id":id}}),
                )
                .await?;
            if status["job"]["request_id"] != id {
                return Err(OFFLINE.into());
            }
            return Ok(status);
        }
        let status = self
            .verify(
                "study.status",
                json!({"request":{"v":1,"op":"status","job":req["job"]}}),
            )
            .await?;
        if status["job"] != req["job"] || status["settled"] != true {
            return Err(OFFLINE.into());
        }
        // The publication owner checks the entire acknowledgement before it clears pending.
        Ok(status)
    }

    pub(super) fn release_later(&self, id: String) {
        let this = self.clone();
        tokio::spawn(async move {
            let _ = this.release(&id, Duration::from_secs(10)).await;
        });
    }

    pub(super) async fn release(&self, id: &str, wait: Duration) -> Reply<()> {
        self.0.handles.recover_lock().releasing(id)?;
        let until = Instant::now() + wait;
        loop {
            let left = until.saturating_duration_since(Instant::now());
            let result = self
                .call(
                    "result.release_block",
                    json!({"resource_id":id}),
                    left,
                    |_, _| unreachable!(),
                    None,
                )
                .await;
            if result.as_ref().is_err_and(|e| e == FULL) && Instant::now() < until {
                tokio::time::sleep(Duration::from_millis(15)).await;
                continue;
            }
            self.0.handles.recover_lock().remove(id);
            if result?["released"] != true {
                return Err("交换资源释放失败".into());
            }
            return Ok(());
        }
    }

    fn message(&self, mut msg: Value) -> Reply<()> {
        if msg["jsonrpc"] != "2.0" {
            return Err(OFFLINE.into());
        }
        if msg.get("method").is_some() {
            if msg["method"] != "job.event"
                || msg.get("id").is_some()
                || msg.get("result").is_some()
                || msg.get("error").is_some()
            {
                return Err(OFFLINE.into());
            }
            let event = msg["params"].take();
            let gap = {
                let mut state = self.0.state.recover_lock();
                let seq = event["seq"].as_u64().unwrap_or_default();
                let last = state.job["last_seq"].as_u64().unwrap_or_default();
                let gap = (event["job_id"] == state.job["job_id"] && seq > last.saturating_add(1))
                    .then(|| (event["job_id"].clone(), last, seq - 1));
                state.event(event)?;
                gap
            };
            if let Some((job, last, end)) = gap {
                self.recover_events(job, last, end);
            }
            return Ok(());
        }
        let id = msg["id"].as_str().ok_or(OFFLINE)?;
        let seq = id.parse::<u64>().map_err(|_| OFFLINE)?;
        if id != seq.to_string() || msg.get("result").is_some() == msg.get("error").is_some() {
            return Err(OFFLINE.into());
        }
        let p = self
            .0
            .pending
            .recover_lock()
            .remove(&(self.0.generation, seq))
            .ok_or(OFFLINE)?;
        let method = p.method.as_str();
        if let Some(error) = msg.get("error") {
            if !error["code"].is_i64() || !error["message"].is_string() {
                return Err(OFFLINE.into());
            }
        } else if !msg["result"].is_object()
            && !(matches!(method, "study.lookup" | "history.lookup") && msg["result"].is_null())
        {
            return Err(OFFLINE.into());
        }
        if let Some(result) = msg.get("result") {
            let valid = match method {
                "job.status" | "job.cancel" | "job.pause" => {
                    result["job_id"].is_string()
                        && result["last_seq"].is_u64()
                        && result["state"].is_string()
                }
                "history.submit" => {
                    result["created"].is_boolean() && result["job"]["job_id"].is_string()
                }
                "history.list" => result["items"].is_array(),
                "result.release_block" => result["released"].is_boolean(),
                "result.export_field_block"
                | "result.export_field_group"
                | "geometry.export_lattice_mesh"
                | "geometry.export_study_mesh"
                | "result.export_surface_mesh" => result["resource_id"].is_string(),
                _ => true,
            };
            if !valid {
                return Err(OFFLINE.into());
            }
        }
        let mut result = super::decode(method, msg);
        let mut release = None;
        if let Ok(value) = &result {
            if let Some(resource) = value.get("resource_id") {
                let id = resource.as_str().filter(|id| token(id)).ok_or(OFFLINE)?;
                self.0.handles.recover_lock().reserve(id)?;
                release = Some((Arc::downgrade(&self.0), id.to_owned()));
            }
        }
        {
            let mut state = self.0.state.recover_lock();
            if let Ok(v) = &mut result {
                if method.starts_with("study.") {
                    state.study(method, v)?;
                }
            }
            if let Some(merge) = p.merge {
                result = merge(&mut state, result);
            }
        }
        if matches!(
            method,
            "history.submit" | "job.status" | "job.cancel" | "job.pause"
        ) {
            self.update_owner();
        }
        let _ = p.reply.send(Delivery { result, release });
        Ok(())
    }

    fn recover_events(&self, job: Value, mut after: u64, end: u64) {
        let rpc = self.clone();
        tokio::spawn(async move {
            // Live snapshots carry state. Replay only missing lifecycle warnings.
            for _ in 0..4 {
                let Ok(page) = rpc
                    .verify(
                        "job.events",
                        json!({"job_id":job,"after_seq":after,"until_seq":end,"limit":128}),
                    )
                    .await
                else {
                    return;
                };
                let Some(events) = page["events"].as_array() else {
                    rpc.retire();
                    return;
                };
                if events.is_empty() {
                    return;
                }
                for event in events {
                    if event["job_id"] != job || event["seq"].as_u64() != after.checked_add(1) {
                        rpc.retire();
                        return;
                    }
                    after += 1;
                }
                let id = job.clone();
                if rpc
                    .local(move |state| {
                        if state.job["job_id"] == id {
                            for e in page["events"]
                                .as_array()
                                .unwrap()
                                .iter()
                                .filter(|e| e["type"] == "warning")
                            {
                                state.event(e.clone())?;
                            }
                        }
                        Ok(Value::Null)
                    })
                    .await
                    .is_err()
                    || after >= end
                {
                    return;
                }
            }
        });
    }

    fn update_owner(&self) {
        let update = self.0.state.recover_lock().update_owner();
        if let Some((gate, ticket, job)) = update {
            let mut gate = gate.recover_lock();
            if job.is_none() {
                gate.release(&ticket);
            } else if let Some(o) = gate.owner.as_mut().filter(|o| o.matches(&ticket)) {
                o.job_id = job;
                o.phase = super::OwnerPhase::Running;
            }
        }
    }
}

async fn writer(
    mut pipe: impl AsyncWrite + Unpin,
    mut control: mpsc::Receiver<Outgoing>,
    mut normal: mpsc::Receiver<Outgoing>,
) {
    loop {
        let Some(mut request) = (tokio::select! {
            biased;
            item = control.recv() => item,
            item = normal.recv() => item,
        }) else {
            return;
        };
        let result = timeout_at(request.deadline, async {
            pipe.write_u32(request.frame.0.len() as u32).await?;
            pipe.write_all(&request.frame.0).await?;
            pipe.flush().await
        })
        .await;
        request.frame.clear_private();
        if !matches!(result, Ok(Ok(()))) {
            return;
        }
    }
}

async fn reader(mut pipe: impl AsyncRead + Unpin, tx: &mpsc::Sender<Input>) -> Option<()> {
    loop {
        let n = pipe.read_u32().await.ok()? as usize;
        if n == 0 || n > MAX_FRAME {
            return None;
        }
        let mut buf = vec![0; n];
        pipe.read_exact(&mut buf).await.ok()?;
        let msg = serde_json::from_slice(&buf).ok()?;
        tx.send(Input::Message(msg)).await.ok()?;
    }
}

async fn merger(weak: Weak<Core>, mut rx: mpsc::Receiver<Input>) {
    let mut timer = tokio::time::interval(Duration::from_millis(250));
    loop {
        let item = tokio::select! {
            item = rx.recv() => item,
            _ = timer.tick() => None,
        };
        let Some(core) = weak.upgrade() else { return };
        let rpc = RpcTransport(core);
        let failed = match item {
            Some(Input::Message(msg)) => rpc.message(msg).is_err(),
            Some(Input::Local(apply, reply)) => {
                let result = apply(&mut rpc.0.state.recover_lock(), Ok(Value::Null));
                let _ = reply.send(result);
                false
            }
            Some(Input::Fault) => true,
            None => {
                let expired = rpc.0.handles.recover_lock().expired();
                for id in expired {
                    rpc.release_later(id);
                }
                rpc.0
                    .pending
                    .recover_lock()
                    .values()
                    .any(|p| Instant::now() > p.deadline + Duration::from_secs(5))
            }
        };
        if failed {
            rpc.retire();
            return;
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use tokio::io::{duplex, DuplexStream};
    use tokio::time::timeout;

    fn pair(generation: u32) -> (RpcTransport, DuplexStream, DuplexStream) {
        let (writer, requests) = duplex(65536);
        let (replies, reader) = duplex(65536);
        let handles = super::super::transfer::Handles::new(generation);
        let rpc = RpcTransport::new(
            generation,
            writer,
            reader,
            Default::default(),
            Arc::new(Mutex::new(handles)),
        );
        rpc.advance(Phase::Recovering);
        rpc.advance(Phase::Online);
        (rpc, requests, replies)
    }

    async fn read(pipe: &mut DuplexStream) -> Value {
        let n = pipe.read_u32().await.unwrap();
        let mut frame = vec![0; n as usize];
        pipe.read_exact(&mut frame).await.unwrap();
        serde_json::from_slice(&frame).unwrap()
    }

    async fn send(pipe: &mut DuplexStream, msg: Value) {
        let bytes = serde_json::to_vec(&msg).unwrap();
        pipe.write_u32(bytes.len() as u32).await.unwrap();
        pipe.write_all(&bytes).await.unwrap();
    }

    fn start(
        rpc: &RpcTransport,
        method: &'static str,
        tag: usize,
    ) -> tokio::task::JoinHandle<Reply<Value>> {
        let service = rpc.clone();
        tokio::spawn(async move {
            service
                .call(
                    method,
                    json!({"tag":tag}),
                    Duration::from_secs(10),
                    |_, _| unreachable!(),
                    None,
                )
                .await
        })
    }

    #[tokio::test]
    async fn reverse_replies_disconnect_and_rebind_for_one_hundred_generations() {
        timeout(Duration::from_secs(20), async {
            for generation in 1..=100 {
                let (rpc,mut requests,mut replies) = pair(generation);
                let reads:Vec<_> = (0..4).map(|tag|start(&rpc,"history.list",tag)).collect();
                let mut frames = Vec::new();
                for _ in 0..4 {frames.push(read(&mut requests).await);}
                for request in frames.into_iter().rev(){
                    send(&mut replies,json!({"jsonrpc":"2.0","id":request["id"],
                        "result":{"items":[],"tag":request["params"]["tag"],"generation":generation}})).await;
                }
                for (tag,read) in reads.into_iter().enumerate(){
                    let reply=read.await.unwrap().unwrap();
                    assert_eq!(reply["tag"],tag);
                    assert_eq!(reply["generation"],generation);
                }
                let a=start(&rpc,"job.status",1);
                let b=start(&rpc,"job.cancel",2);
                let _=read(&mut requests).await;
                let _=read(&mut requests).await;
                if generation % 2 == 0 {
                    send(&mut replies,json!({"jsonrpc":"2.0","id":"1","result":{}})).await;
                }
                drop(replies);
                assert!(a.await.unwrap().is_err() && b.await.unwrap().is_err());
                assert!(!rpc.alive());
            }
        }).await.unwrap();
    }

    #[tokio::test]
    async fn cancelled_reader_consumes_its_late_descriptor_once() {
        timeout(Duration::from_secs(5), async {
            let (rpc, mut requests, mut replies) = pair(11);
            let read_task = start(&rpc, "result.export_field_block", 0);
            let request = read(&mut requests).await;
            read_task.abort();
            assert!(read_task.await.unwrap_err().is_cancelled());
            assert_eq!(rpc.0.pending.recover_lock().len(), 1);
            let id = "1234567890abcdef1234567890abcdef";
            send(
                &mut replies,
                json!({"jsonrpc":"2.0","id":request["id"],"result":{"resource_id":id}}),
            )
            .await;
            let release = read(&mut requests).await;
            assert_eq!(release["method"], "result.release_block");
            assert_eq!(release["params"]["resource_id"], id);
            send(
                &mut replies,
                json!({"jsonrpc":"2.0","id":release["id"],"result":{"released":true}}),
            )
            .await;
            while !rpc.0.handles.recover_lock().empty() {
                tokio::task::yield_now().await;
            }
            assert!(rpc.alive());
            assert_eq!(rpc.sequence(), 2);
            assert!(rpc.0.pending.recover_lock().is_empty());
        })
        .await
        .unwrap();
    }

    #[tokio::test]
    async fn submit_timeout_uses_original_key_and_consumes_late_receipt() {
        timeout(Duration::from_secs(5),async{
            let (rpc,mut requests,mut replies)=pair(30);
            let caller=rpc.clone();
            let task=tokio::spawn(async move{
                caller.call("history.submit",json!({"request_id":"original"}),Duration::from_millis(100),
                    |_,_|unreachable!(),Some(Box::new(|state,value|{
                        state.sequence+=1;
                        Ok(value?["job"].clone())
                    }))).await
            });
            let first=read(&mut requests).await;
            let lookup=read(&mut requests).await;
            assert_eq!(lookup["method"],"history.lookup");
            assert_eq!(lookup["params"]["request_id"],"original");
            send(&mut replies,json!({"jsonrpc":"2.0","id":lookup["id"],"result":{"found":true,"job_id":"bound","number":8}})).await;
            let status=read(&mut requests).await;
            assert_eq!(status["method"],"job.status");
            let job=json!({"state":"running","job_id":"bound","last_seq":2});
            send(&mut replies,json!({"jsonrpc":"2.0","id":status["id"],"result":job})).await;
            assert_eq!(task.await.unwrap().unwrap(),job);
            send(&mut replies,json!({"jsonrpc":"2.0","id":first["id"],"result":{"created":true,"job":job,"number":8}})).await;
            while !rpc.0.pending.recover_lock().is_empty(){tokio::task::yield_now().await;}
            assert!(rpc.alive());
            assert_eq!(rpc.0.state.recover_lock().sequence,1);
            assert_eq!(rpc.sequence(),3);
        }).await.unwrap();
    }

    #[tokio::test]
    async fn control_slots_survive_normal_saturation() {
        let (rpc, mut requests, _replies) = pair(45);
        let mut pending = vec![];
        for tag in 0..24 {
            pending.push(start(&rpc, "history.list", tag));
            let _ = read(&mut requests).await;
        }
        assert!(start(&rpc, "history.list", 24)
            .await
            .unwrap()
            .unwrap_err()
            .contains("队列已满"));
        for tag in 0..8 {
            pending.push(start(&rpc, "job.cancel", tag));
            let _ = read(&mut requests).await;
        }
        assert!(start(&rpc, "job.status", 8)
            .await
            .unwrap()
            .unwrap_err()
            .contains("队列已满"));
        assert_eq!(rpc.0.pending.recover_lock().len(), 32);
        rpc.retire();
        for task in pending {
            assert!(task.await.unwrap().is_err());
        }
        assert!(rpc.0.pending.recover_lock().is_empty());
    }

    #[tokio::test]
    async fn paraview_cancel_and_release_bypass_saturated_normal_queue() {
        let (rpc, mut requests, mut replies) = pair(49);
        let mut normal = vec![];
        for tag in 0..24 {
            normal.push(start(&rpc, "history.list", tag));
            let _ = read(&mut requests).await;
        }
        assert!(start(&rpc, "history.list", 24)
            .await
            .unwrap()
            .unwrap_err()
            .contains("队列已满"));
        for method in ["result.cancel_paraview", "result.release_paraview"] {
            let task = start(&rpc, method, 99);
            let req = read(&mut requests).await;
            assert_eq!(req["method"], method);
            send(
                &mut replies,
                json!({"jsonrpc":"2.0","id":req["id"],"result":{"ok":true}}),
            )
            .await;
            assert_eq!(task.await.unwrap().unwrap()["ok"], true);
        }
        rpc.retire();
        for task in normal {
            assert!(task.await.unwrap().is_err());
        }
    }

    #[tokio::test]
    async fn reject_oversized_frames_and_bad_envelopes() {
        let (rpc, _requests, mut replies) = pair(46);
        let too_large = rpc
            .call(
                "history.list",
                json!({"data":"x".repeat(MAX_FRAME)}),
                Duration::from_secs(1),
                |_, _| unreachable!(),
                None,
            )
            .await;
        assert!(too_large.unwrap_err().contains("协议上限"));
        assert!(rpc.0.pending.recover_lock().is_empty());
        replies.write_u32((MAX_FRAME + 1) as u32).await.unwrap();
        timeout(Duration::from_secs(2), async {
            while rpc.alive() {
                tokio::task::yield_now().await;
            }
        })
        .await
        .unwrap();
        for msg in [
            json!({"jsonrpc":"2.0","id":"1","result":{},"error":{}}),
            json!({"jsonrpc":"2.0","id":"01","result":{}}),
            json!({"jsonrpc":"1.0","id":"1","result":{}}),
            json!({"jsonrpc":"2.0","id":"1","result":{"resource_id":false}}),
        ] {
            let (rpc, mut requests, mut replies) = pair(47);
            let task = start(&rpc, "history.list", 0);
            let _ = read(&mut requests).await;
            send(&mut replies, msg).await;
            assert!(task.await.unwrap().is_err());
            assert!(!rpc.alive());
        }
    }
}
