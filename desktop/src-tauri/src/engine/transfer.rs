use super::{bench, take_live, GroupLayout, Layout, MeshLayout, Pinned, Reply, Worker, OFFLINE};
use crate::Session;
use std::{sync::Arc, time::Instant};
use tauri::Manager;

#[derive(Clone, Copy, Debug, Eq, Hash, PartialEq)]
pub enum BlockKind {
    Field,
    Group,
    Mesh,
}

enum Checked {
    Field(Layout),
    Group(GroupLayout),
    Mesh(MeshLayout),
}

struct Ticket {
    pin: Option<Arc<Pinned>>,
    layout: Checked,
}

impl Ticket {
    async fn read(self, id: &str, discard: bool) -> Reply<Vec<u8>> {
        if discard {
            return Ok(Vec::new());
        }
        let name = format!("{id}.bin");
        let queued = Instant::now();
        tokio::task::spawn_blocking(move || {
            bench::mark("readQueue", queued);
            let bytes = match &self.layout {
                Checked::Field(l) => l.bytes,
                Checked::Group(l) => l.bytes(),
                Checked::Mesh(l) => l.bytes,
            };
            let start = Instant::now();
            let raw = self.pin.ok_or("交换已关闭")?.read(&name, bytes)?;
            bench::mark("read", start);
            let check = Instant::now();
            match self.layout {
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
    pub(super) fn check_available(&self, kind: BlockKind) -> Reply<()> {
        if self.in_flight.contains_key(&kind) {
            return Err("正在读取同类交换数据，请稍后重试".into());
        }
        Ok(())
    }

    fn begin_read(&mut self, kind: BlockKind, id: &str) -> Reply<Ticket> {
        self.check_available(kind)?;
        let layout = match kind {
            BlockKind::Field => Checked::Field(take_live(&mut self.handles.live_field, id)?),
            BlockKind::Group => Checked::Group(take_live(&mut self.handles.live_group, id)?),
            BlockKind::Mesh => Checked::Mesh(take_live(&mut self.handles.live_mesh, id)?),
        };
        self.in_flight.insert(kind, id.to_owned());
        Ok(Ticket {
            pin: self.exchange.clone(),
            layout,
        })
    }

    async fn finish_read(&mut self, kind: BlockKind, id: &str) -> Reply<()> {
        if self.in_flight.get(&kind).map(String::as_str) != Some(id) {
            return Err("交换数据已失效".into());
        }
        self.in_flight.remove(&kind);
        let start = Instant::now();
        let released = self.release(id).await;
        bench::mark("releaseRpc", start);
        released
    }

    // Standalone callers own the Worker. IPC callers use consume_block below.
    pub(super) async fn consume_direct(
        &mut self,
        kind: BlockKind,
        id: &str,
        discard: bool,
    ) -> Reply<Vec<u8>> {
        let ticket = self.begin_read(kind, id)?;
        let data = ticket.read(id, discard).await;
        self.finish_read(kind, id).await?;
        data
    }
}

async fn consume_session(
    session: &Session,
    generation: u32,
    id: String,
    discard: bool,
    kind: BlockKind,
) -> Reply<Vec<u8>> {
    let ticket = {
        let mut worker = session.current(generation).await?;
        worker.begin_read(kind, &id)?
    };
    let data = ticket.read(&id, discard).await;
    // A replacement cannot own this ticket. Shutdown reclaims the retired session.
    let mut worker = session.current(generation).await?;
    worker.finish_read(kind, &id).await?;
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
mod tests {
    use super::*;
    use crate::{engine::tests::mock_worker, workspace::uuid};
    use std::{fs, sync::mpsc, time::Duration};
    use tokio::time::timeout;

    #[test]
    fn pending_read_unlocks_session_and_cannot_release_on_replacement() {
        let runtime = tokio::runtime::Builder::new_current_thread()
            .enable_all()
            .max_blocking_threads(1)
            .build()
            .unwrap();
        runtime.block_on(async {
            let session = Session::default();
            let mut worker = mock_worker();
            let generation = worker.generation;
            let id = uuid().unwrap().replace('-', "");
            worker.handles.live_field = Some((id.clone(), Layout::default()));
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
                assert!(w.in_flight.contains_key(&BlockKind::Field));
                assert!(w.begin_read(BlockKind::Field, &id).is_err());
                assert!(w.check_available(BlockKind::Group).is_ok());
                *slot = Some(mock_worker());
            }
            unblock.send(()).unwrap();
            busy.await.unwrap().unwrap();
            assert_eq!(read.await.unwrap_err(), OFFLINE);
            assert_eq!(session.worker.lock().await.as_ref().unwrap().seq, 0);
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
            worker.handles.live_field = Some((id.clone(), Layout::default()));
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
            assert_eq!(worker.seq, 1);
            assert!(worker.in_flight.is_empty() && worker.handles.live_field.is_none());
            fs::remove_file(file).unwrap();
        }
    }
}
