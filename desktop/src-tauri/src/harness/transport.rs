use super::profile::Config;
use crate::engine::Reply;
use std::sync::atomic::{AtomicUsize, Ordering};

pub static SESSIONS: AtomicUsize = AtomicUsize::new(0);
pub static AUTO_PROXY_SESSIONS: AtomicUsize = AtomicUsize::new(0);
pub fn counts() -> [usize; 2] {
    [
        SESSIONS.load(Ordering::Relaxed),
        AUTO_PROXY_SESSIONS.load(Ordering::Relaxed),
    ]
}

use super::vault::Secret;
use std::{
    sync::{atomic::AtomicBool, Arc},
    time::{Duration, Instant},
};
#[derive(Clone)]
pub struct Abort {
    stopped: Arc<AtomicBool>,
    deadline: Instant,
}
pub const CANCEL: &str = "已停止生成";
pub const TIMEOUT: &str = "模型服务请求超时";
pub const NETWORK: &str = "无法连接模型服务，请检查网络与证书";
pub const LIMIT: &str = "模型响应超过大小限制";
pub const INVALID: &str = "模型服务返回了无效或不完整的数据";
impl Abort {
    pub fn new() -> Self {
        Self {
            stopped: Arc::new(AtomicBool::new(false)),
            deadline: Instant::now() + Duration::from_secs(180),
        }
    }
    pub fn cancel(&self) {
        self.stopped.store(true, Ordering::Release)
    }
    pub fn bounded(&self, limit: Duration) -> Self {
        Self {
            stopped: self.stopped.clone(),
            deadline: self.deadline.min(Instant::now() + limit),
        }
    }
    pub fn check(&self) -> Reply<()> {
        if self.stopped.load(Ordering::Acquire) {
            Err(CANCEL.into())
        } else if Instant::now() >= self.deadline {
            Err(TIMEOUT.into())
        } else {
            Ok(())
        }
    }
}
pub enum Endpoint {
    Models,
    Chat,
    Responses,
}
impl Endpoint {
    pub fn path(&self) -> &'static str {
        match self {
            Self::Models => "/models",
            Self::Chat => "/chat/completions",
            Self::Responses => "/responses",
        }
    }
}
pub fn status(code: u32) -> Reply<()> {
    Err(match code {
        200 => return Ok(()),
        401 => "密钥无效（401）",
        403 => "模型访问被拒绝（403）",
        407 => "代理要求身份验证（407）",
        413 => "对话过长（413）",
        429 => "请求过于频繁或配额不足（429）",
        500..=599 => "模型服务暂不可用（5xx）",
        300..=399 => "已拒绝服务重定向",
        _ => "模型服务拒绝请求，请检查模型和协议",
    }
    .into())
}
pub struct Request<'a> {
    pub config: Config,
    pub key: &'a Secret,
    pub endpoint: Endpoint,
    pub body: Vec<u8>,
    pub abort: &'a Abort,
}
pub trait Transport: Send + Sync {
    fn stream(&self, req: Request<'_>, on_data: &mut dyn FnMut(&[u8]) -> Reply<()>) -> Reply<()>;
}

// Workspace startup authenticates and pins the lab before it sets mode to test.
// Never inspect a script in user mode. Never contact a network in a lab.
pub fn select() -> Reply<Arc<dyn Transport>> {
    let paths = crate::workspace::paths();
    select_for(paths.mode, || {
        let dir = paths.root.parent().ok_or(INVALID)?.join("files");
        super::read_optional(&dir, "mock-transport.json")?
            .ok_or_else(|| "测试工作区未提供离线响应".into())
    })
}
fn select_for(mode: &str, load: impl FnOnce() -> Reply<Vec<u8>>) -> Reply<Arc<dyn Transport>> {
    if mode != "test" {
        return Ok(Arc::new(super::winhttp::WinHttp));
    }
    let script: LabScript = serde_json::from_slice(&load()?).map_err(|_| INVALID)?;
    Ok(Arc::new(script))
}
#[derive(serde::Deserialize)]
#[serde(deny_unknown_fields)]
struct LabScript {
    models: String,
    streams: std::sync::Mutex<std::collections::VecDeque<String>>,
    delay_ms: u64,
}
impl Transport for LabScript {
    fn stream(&self, req: Request<'_>, sink: &mut dyn FnMut(&[u8]) -> Reply<()>) -> Reply<()> {
        let body = match req.endpoint {
            Endpoint::Models => self.models.clone(),
            _ => self
                .streams
                .lock()
                .map_err(|_| INVALID)?
                .pop_front()
                .ok_or(INVALID)?,
        };
        for chunk in body.as_bytes().chunks(61) {
            req.abort.check()?;
            if self.delay_ms > 0 {
                std::thread::sleep(Duration::from_millis(self.delay_ms.min(40)));
            }
            req.abort.check()?;
            sink(chunk)?;
        }
        Ok(())
    }
}
#[cfg(test)]
#[test]
fn production_never_reads_lab_transport() {
    let _live = select_for("user", || panic!("must not read the file")).unwrap();
    assert!(select_for("test", || Err(INVALID.into())).is_err());
    assert!(select_for("test", || Ok(b"{}".to_vec())).is_err());
}
// Take ownership exactly once, even if abort races with shutdown.
pub struct Pending<T>(Option<T>);
impl<T> Pending<T> {
    pub fn new(value: T) -> Self {
        Self(Some(value))
    }
    pub fn get(&self) -> Reply<&T> {
        self.0.as_ref().ok_or_else(|| CANCEL.into())
    }
    pub fn cancel(&mut self) {
        drop(self.0.take())
    }
}
impl<T> Drop for Pending<T> {
    fn drop(&mut self) {
        self.cancel()
    }
}
#[cfg(test)]
#[test]
fn cancel_is_idempotent() {
    struct Mock<'a>(&'a AtomicUsize);
    impl Drop for Mock<'_> {
        fn drop(&mut self) {
            self.0.fetch_add(1, Ordering::SeqCst);
        }
    }
    let count = AtomicUsize::new(0);
    for _ in 0..100 {
        let mut pending = Pending::new(Mock(&count));
        pending.cancel();
        pending.cancel();
    }
    assert_eq!(count.load(Ordering::SeqCst), 100);
}

#[cfg(test)]
#[test]
fn expired() {
    let mut a = Abort::new();
    a.deadline = Instant::now();
    assert_eq!(a.check().unwrap_err(), TIMEOUT);
    a.cancel();
    assert_eq!(a.check().unwrap_err(), CANCEL);
}
