use super::{bench, GroupLayout, Layout, MeshLayout, Pinned, Reply, Worker, OFFLINE};
use crate::{RecoverLock, Session};
use std::{
    collections::HashMap,
    sync::{
        atomic::{AtomicUsize, Ordering},
        Arc,
    },
    time::{Duration, Instant},
};
use tauri::Manager;
use tokio::sync::Notify;

#[derive(Default)]
pub(super) struct ReaderGate {
    active: AtomicUsize,
    done: Notify,
}

pub(super) struct ReaderGuard(Arc<ReaderGate>);

impl Drop for ReaderGuard {
    fn drop(&mut self) {
        if self.0.active.fetch_sub(1, Ordering::AcqRel) == 1 {
            self.0.done.notify_waiters();
        }
    }
}

impl ReaderGate {
    pub(super) fn enter(self: &Arc<Self>) -> ReaderGuard {
        self.active.fetch_add(1, Ordering::AcqRel);
        ReaderGuard(self.clone())
    }

    pub(super) async fn wait_zero(&self, limit: Duration) -> bool {
        let deadline = Instant::now() + limit;
        loop {
            let notified = self.done.notified();
            if self.active.load(Ordering::Acquire) == 0 {
                return true;
            }
            let Some(remaining) = deadline.checked_duration_since(Instant::now()) else {
                return self.active.load(Ordering::Acquire) == 0;
            };
            if tokio::time::timeout(remaining, notified).await.is_err() {
                return self.active.load(Ordering::Acquire) == 0;
            }
        }
    }
}

#[derive(Clone, Copy, Debug, Eq, Hash, PartialEq)]
pub enum BlockKind {
    Field,
    Group,
    Mesh,
}

pub(super) enum Checked {
    Field(Layout),
    Group(GroupLayout),
    Mesh(MeshLayout),
}

struct Ticket {
    pin: Option<Arc<Pinned>>,
    _reader: Option<ReaderGuard>,
    layout: Checked,
}

enum Entry {
    Reserved(Instant),
    Ready {
        view: String,
        kind: BlockKind,
        layout: Checked,
        at: Instant,
    },
    Reading,
    Releasing,
    Retired,
}

pub(super) struct Handles {
    generation: u32,
    entries: HashMap<(u32, String), Entry>,
    latest: HashMap<(String, BlockKind), std::sync::Weak<u64>>,
    next: u64,
    retired: bool,
}

pub(super) struct Claim {
    view: String,
    kind: BlockKind,
    pub epoch: Arc<u64>,
}

impl Handles {
    pub fn new(generation: u32) -> Self {
        Self {
            generation,
            entries: HashMap::new(),
            latest: HashMap::new(),
            next: 0,
            retired: false,
        }
    }
    fn key(&self, id: &str) -> (u32, String) {
        (self.generation, id.into())
    }
    pub fn reserve(&mut self, id: &str) -> Reply<()> {
        let key = self.key(id);
        if self.retired || self.entries.contains_key(&key) {
            return Err(OFFLINE.into());
        }
        self.entries.insert(key, Entry::Reserved(Instant::now()));
        Ok(())
    }
    fn prepare(&mut self, view: String, kind: BlockKind) -> Reply<(Claim, Option<String>)> {
        if self.retired {
            return Err(OFFLINE.into());
        }
        self.next = self.next.checked_add(1).ok_or(OFFLINE)?;
        let epoch = Arc::new(self.next);
        self.latest.retain(|_, claim| claim.strong_count() > 0);
        self.latest
            .insert((view.clone(), kind), Arc::downgrade(&epoch));
        let mut old = None;
        for ((_, id), entry) in &mut self.entries {
            if matches!(entry,Entry::Ready{view:v,kind:k,..} if *v==view && *k==kind) {
                old = Some(id.clone());
                *entry = Entry::Releasing;
                break;
            }
        }
        Ok((Claim { view, kind, epoch }, old))
    }
    fn ready(&mut self, id: &str, claim: Claim, layout: Checked) -> Reply<()> {
        let Claim { view, kind, epoch } = claim;
        if !self
            .latest
            .get(&(view.clone(), kind))
            .is_some_and(|entry| entry.ptr_eq(&Arc::downgrade(&epoch)))
        {
            return Err("交换请求已过期".into());
        }
        self.latest.remove(&(view.clone(), kind));
        if self
            .entries
            .values()
            .filter(|e| matches!(e, Entry::Ready { .. }))
            .count()
            >= 8
        {
            return Err("未领取的交换数据已达上限".into());
        }
        let key = self.key(id);
        let entry = self
            .entries
            .get_mut(&key)
            .filter(|e| matches!(e, Entry::Reserved(_)))
            .ok_or(OFFLINE)?;
        *entry = Entry::Ready {
            kind,
            view,
            layout,
            at: Instant::now(),
        };
        Ok(())
    }
    pub(super) fn begin(&mut self, kind: BlockKind, id: &str) -> Reply<Checked> {
        if self.retired {
            return Err(OFFLINE.into());
        }
        if self
            .entries
            .values()
            .filter(|e| matches!(e, Entry::Reading))
            .count()
            >= 2
        {
            return Err("正在读取两份交换数据，请稍后重试".into());
        }
        let key = self.key(id);
        let e = self.entries.get_mut(&key).ok_or("交换数据已失效")?;
        if !matches!(e,Entry::Ready{kind:k,..} if *k==kind) {
            return Err("交换数据已失效".into());
        }
        let Entry::Ready { layout, .. } = std::mem::replace(e, Entry::Reading) else {
            unreachable!()
        };
        Ok(layout)
    }
    pub fn expired(&mut self) -> Vec<String> {
        let mut ids = Vec::new();
        for ((_, id), e) in &mut self.entries {
            if matches!(e,Entry::Ready{at,..}|Entry::Reserved(at) if at.elapsed()>=Duration::from_secs(30))
            {
                *e = Entry::Releasing;
                ids.push(id.clone());
            }
        }
        ids
    }
    pub fn releasing(&mut self, id: &str) -> Reply<()> {
        let key = self.key(id);
        let e = self.entries.get_mut(&key).ok_or(OFFLINE)?;
        if matches!(e, Entry::Retired) {
            return Err(OFFLINE.into());
        }
        *e = Entry::Releasing;
        Ok(())
    }
    pub fn remove(&mut self, id: &str) {
        self.entries.remove(&self.key(id));
    }
    pub fn retire(&mut self) {
        self.retired = true;
        for entry in self.entries.values_mut() {
            *entry = Entry::Retired;
        }
        self.entries.clear();
        self.latest.clear();
    }
}

impl Ticket {
    async fn read(self, id: &str, discard: bool) -> Reply<Vec<u8>> {
        let Ticket {
            pin,
            _reader,
            layout,
        } = self;
        if discard {
            drop(pin);
            drop(_reader);
            return Ok(Vec::new());
        }
        let name = format!("{id}.bin");
        let queued = Instant::now();
        tokio::task::spawn_blocking(move || {
            bench::mark("readQueue", queued);
            let bytes = match &layout {
                Checked::Field(l) => l.bytes,
                Checked::Group(l) => l.bytes(),
                Checked::Mesh(l) => l.bytes,
            };
            let start = Instant::now();
            let raw = {
                let pin = pin.ok_or("交换已关闭")?;
                pin.read(&name, bytes)?
            };
            drop(_reader);
            bench::mark("read", start);
            let check = Instant::now();
            match layout {
                Checked::Field(l) => l.validate(&raw),
                Checked::Group(l) => l.validate(&raw),
                Checked::Mesh(l) => l.validate(&raw),
            }?;
            bench::mark("validate", check);
            Ok(raw)
        })
        .await
        .map_err(|_| "交换数据读取任务中断")?
    }
}

impl Worker {
    pub(super) async fn prepare_transfer(&self, view: String, kind: BlockKind) -> Reply<Claim> {
        let (claim, old) = self.handles.recover_lock().prepare(view, kind)?;
        if let Some(id) = old {
            let rpc = self.transport.clone();
            let deadline = self.deadline;
            tokio::spawn(async move { rpc.release(&id, deadline).await })
                .await
                .map_err(|_| OFFLINE)??;
        }
        Ok(claim)
    }

    pub(super) fn offer(&self, claim: Claim, id: &str, layout: Reply<Checked>) -> Reply<()> {
        let result = layout.and_then(|layout| self.handles.recover_lock().ready(id, claim, layout));
        if result.is_err() {
            self.transport.release_later(id.into());
        }
        result
    }

    pub(super) async fn consume_direct(
        &self,
        kind: BlockKind,
        id: &str,
        discard: bool,
    ) -> Reply<Vec<u8>> {
        let layout = self.handles.recover_lock().begin(kind, id)?;
        let (pin, reader) = {
            let guard = self.exchange.recover_lock();
            match guard.clone() {
                Some(pin) => (Some(pin), Some(self.readers.enter())),
                None => (None, None),
            }
        };
        let ticket = Ticket {
            pin,
            _reader: reader,
            layout,
        };
        let rpc = self.transport.clone();
        let id = id.to_owned();
        let deadline = self.deadline;
        tokio::spawn(async move {
            let data = ticket.read(&id, discard).await;
            let start = Instant::now();
            rpc.release(&id, deadline).await?;
            bench::mark("releaseRpc", start);
            data
        })
        .await
        .map_err(|_| "交换数据任务中断")?
    }
}

async fn consume_session(
    session: &Session,
    generation: u32,
    id: String,
    discard: bool,
    kind: BlockKind,
) -> Reply<Vec<u8>> {
    let worker = session.current(generation).await?;
    let data = worker.consume_direct(kind, &id, discard).await;
    if session.current(generation).await.is_err() {
        return Err(OFFLINE.into());
    }
    data
}

pub async fn consume_block(
    app: tauri::AppHandle,
    generation: u64,
    id: String,
    discard: bool,
    kind: BlockKind,
) -> Reply<Vec<u8>> {
    let generation = u32::try_from(generation).map_err(|_| OFFLINE)?;
    // The task owns the whole transaction even if the WebView drops the reply.
    tokio::spawn(async move {
        consume_session(&app.state::<Session>(), generation, id, discard, kind).await
    })
    .await
    .map_err(|_| "交换数据任务中断")?
}

#[cfg(test)]
impl Handles {
    pub fn empty(&self) -> bool {
        self.entries.is_empty()
    }
    pub fn insert_test(&mut self, id: &str, layout: Checked) {
        let kind = match &layout {
            Checked::Field(_) => BlockKind::Field,
            Checked::Mesh(_) => BlockKind::Mesh,
            Checked::Group(_) => BlockKind::Group,
        };
        let claim = self.prepare(id.into(), kind).unwrap().0;
        self.reserve(id).unwrap();
        self.ready(id, claim, layout).unwrap();
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::{engine::tests::mock_worker, workspace::uuid};
    use std::{fs, sync::mpsc, time::Duration};
    use tokio::time::timeout;

    #[test]
    fn limits_reaper_and_view_replacement_never_steal_a_copy() {
        let mut handles = Handles::new(19);
        for n in 0..8 {
            handles.insert_test(&n.to_string(), Checked::Field(Layout::default()));
        }
        let (ninth, _) = handles.prepare("ninth".into(), BlockKind::Mesh).unwrap();
        assert!(handles.reserve("1").is_err());
        handles.reserve("9").unwrap();
        assert!(handles
            .ready("9", ninth, Checked::Mesh(MeshLayout::default()))
            .is_err());
        handles.begin(BlockKind::Field, "0").unwrap();
        handles.begin(BlockKind::Field, "1").unwrap();
        assert!(handles.begin(BlockKind::Field, "2").is_err());
        let (_, old) = handles.prepare("0".into(), BlockKind::Field).unwrap();
        assert!(old.is_none());
        let (stale, old) = handles.prepare("2".into(), BlockKind::Field).unwrap();
        assert_eq!(old.as_deref(), Some("2"));
        let (_, old) = handles.prepare("2".into(), BlockKind::Field).unwrap();
        assert!(old.is_none());
        assert!(handles
            .ready("9", stale, Checked::Field(Layout::default()))
            .is_err());
        for e in handles.entries.values_mut() {
            if let Entry::Ready { at, .. } | Entry::Reserved(at) = e {
                *at -= Duration::from_secs(31);
            }
        }
        assert_eq!(handles.expired().len(), 6);
        assert!(handles.expired().is_empty());
        assert_eq!(
            handles
                .entries
                .values()
                .filter(|e| matches!(e, Entry::Reading))
                .count(),
            2
        );
    }

    #[tokio::test]
    async fn cancelled_standalone_read_finishes_before_the_next_ticket() {
        use crate::{tree::Watch, workspace::paths};
        use std::process::Stdio;
        use tokio::process::Command;
        let dir = paths().v1.join("tmp").join(uuid().unwrap());
        fs::create_dir_all(&dir).unwrap();
        let frame = br#"{"jsonrpc":"2.0","id":"1","result":{"released":true}}"#;
        let mut bytes = (frame.len() as u32).to_be_bytes().to_vec();
        bytes.extend(frame);
        fs::write(dir.join("response.bin"), bytes).unwrap();
        let child = Command::new("cmd.exe")
            .current_dir(&dir)
            .args([
                "/d",
                "/q",
                "/c",
                "pause >nul & type response.bin & for /l %i in (1,1,128) do @pause >nul",
            ])
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .kill_on_drop(true)
            .spawn()
            .unwrap();
        let mut w = Worker::attach(
            child,
            &Watch::default(),
            dir.clone(),
            Pinned::new(dir.clone()).unwrap(),
        )
        .unwrap();
        *w.exchange.recover_lock() = Some(Arc::new(Pinned::new(dir.clone()).unwrap()));
        w.deadline = Duration::from_secs(3);
        let id = uuid().unwrap().replace('-', "");
        let file = dir.join(format!("{id}.bin"));
        fs::write(&file, []).unwrap();
        w.handles
            .recover_lock()
            .insert_test(&id, Checked::Field(Layout::default()));
        tokio::select! {
            biased;
            _ = w.consume(&id,false) => panic!("the read task must still be pending"),
            _ = std::future::ready(()) => {}
        }
        timeout(Duration::from_secs(4), async {
            while !w.handles.recover_lock().empty() {
                tokio::task::yield_now().await;
            }
        })
        .await
        .unwrap();
        assert!(w.alive());
        assert!(w.consume(&id, true).await.is_err());
        assert_eq!(w.transport.sequence(), 1);
        w.disconnect();
        w.wait_child().await.unwrap();
        drop(w);
        fs::remove_file(file).unwrap();
        fs::remove_file(dir.join("response.bin")).unwrap();
        fs::remove_dir(dir).unwrap();
    }

    #[test]
    fn pending_read_unlocks_session_and_cannot_release_on_replacement() {
        // Keep the public integration signature checked in the isolated engine build.
        fn accepts_entry<F, R>(_: F)
        where
            F: Fn(tauri::AppHandle, u64, String, bool, crate::engine::BlockKind) -> R,
            R: std::future::Future<Output = Result<Vec<u8>, String>> + Send,
        {
        }
        accepts_entry(crate::engine::consume_block);
        let runtime = tokio::runtime::Builder::new_current_thread()
            .enable_all()
            .max_blocking_threads(1)
            .build()
            .unwrap();
        runtime.block_on(async {
            let session = Session::default();
            let worker = mock_worker();
            let generation = worker.generation;
            let id = uuid().unwrap().replace('-', "");
            worker
                .handles
                .recover_lock()
                .insert_test(&id, Checked::Field(Layout::default()));
            *session.worker.lock().await = Some(worker);
            // Occupy the only blocking thread until the async guard is available.
            let (unblock, wait) = mpsc::channel();
            let busy =
                tokio::task::spawn_blocking(move || wait.recv_timeout(Duration::from_secs(5)));
            let read = consume_session(&session, generation, id.clone(), false, BlockKind::Field);
            tokio::pin!(read);
            tokio::select! {
                biased;
                _ = &mut read => panic!("the read must be queued"),
                _ = tokio::task::yield_now() => {}
            }
            {
                let mut slot = session
                    .worker
                    .try_lock()
                    .expect("the blocking read held the lock");
                let w = slot.as_mut().unwrap();
                assert!(matches!(
                    w.handles
                        .recover_lock()
                        .entries
                        .get(&(generation, id.clone())),
                    Some(Entry::Reading)
                ));
                assert!(w
                    .handles
                    .recover_lock()
                    .begin(BlockKind::Field, &id)
                    .is_err());
                w.disconnect();
                *slot = Some(mock_worker());
            }
            unblock.send(()).unwrap();
            busy.await.unwrap().unwrap();
            assert_eq!(read.await.unwrap_err(), OFFLINE);
            assert_eq!(
                session
                    .worker
                    .lock()
                    .await
                    .as_ref()
                    .unwrap()
                    .transport
                    .sequence(),
                0
            );
        });
    }

    #[tokio::test]
    async fn detached_read_finishes_one_release_even_on_invalid_bytes_or_discard() {
        for (discard, size) in [(false, 0), (false, 1), (true, 1)] {
            let session = Arc::new(Session::default());
            let mut worker = mock_worker();
            worker.deadline = Duration::from_millis(50);
            let generation = worker.generation;
            let id = uuid().unwrap().replace('-', "");
            let file = worker.session.join(format!("{id}.bin"));
            fs::write(&file, vec![0; size]).unwrap();
            worker
                .handles
                .recover_lock()
                .insert_test(&id, Checked::Field(Layout::default()));
            *session.worker.lock().await = Some(worker);
            let task_session = session.clone();
            let (tx, rx) = tokio::sync::oneshot::channel();
            drop(tokio::spawn(async move {
                let reply =
                    consume_session(&task_session, generation, id, discard, BlockKind::Field).await;
                tx.send(reply).unwrap();
            }));
            // The mock never answers release. The one RPC must retire the session.
            let reply = timeout(Duration::from_secs(3), rx).await.unwrap().unwrap();
            assert!(reply.unwrap_err().starts_with(OFFLINE));
            let slot = session.worker.lock().await;
            let worker = slot.as_ref().unwrap();
            assert_eq!(worker.transport.sequence(), 1);
            assert!(worker.handles.recover_lock().empty());
            fs::remove_file(file).unwrap();
        }
    }
}
