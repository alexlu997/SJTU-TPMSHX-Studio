//! Phase 3A can prepare and cancel a request. It has no send operation.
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

#[allow(dead_code)]
pub trait Transport {
    type Request;
    fn prepare(&self, config: Config) -> Reply<Self::Request>;
}

// Take ownership exactly once, even if abort races with shutdown.
pub struct Pending<T>(Option<T>);
impl<T> Pending<T> {
    pub fn new(value: T) -> Self {
        Self(Some(value))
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
