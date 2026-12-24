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
