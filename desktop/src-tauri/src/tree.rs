use std::{
    io,
    mem::size_of,
    os::windows::io::{AsRawHandle, FromRawHandle, OwnedHandle},
    ptr::null,
    sync::{Arc, Mutex, Weak},
};
use tokio::process::Child;
use windows_sys::Win32::System::JobObjects::*;

// Only the desktop owns this handle. The solver can still join its inner job.
pub struct Tree(OwnedHandle);
#[derive(Default)]
pub struct Watch(Mutex<(u32, Weak<Tree>)>);
impl Watch {
    pub fn bind_generation(&self, generation: u32, child: &Child) -> io::Result<Arc<Tree>> {
        let process = child.raw_handle().ok_or(io::ErrorKind::BrokenPipe)?;
        unsafe {
            let handle = CreateJobObjectW(null(), null());
            if handle.is_null() {
                return Err(io::Error::last_os_error());
            }
            let tree = Arc::new(Tree(OwnedHandle::from_raw_handle(handle)));
            let mut limits = JOBOBJECT_EXTENDED_LIMIT_INFORMATION::default();
            limits.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE;
            if SetInformationJobObject(
                handle,
                JobObjectExtendedLimitInformation,
                (&limits as *const JOBOBJECT_EXTENDED_LIMIT_INFORMATION).cast(),
                size_of::<JOBOBJECT_EXTENDED_LIMIT_INFORMATION>() as u32,
            ) == 0
                || AssignProcessToJobObject(handle, process) == 0
            {
                return Err(io::Error::last_os_error());
            }
            *self.0.lock().unwrap() = (generation, Arc::downgrade(&tree));
            Ok(tree)
        }
    }
    // Do not wait for the RPC mutex on the timeout path.
    pub fn stop(&self) {
        let selected = self.0.lock().unwrap().1.upgrade();
        if let Some(tree) = selected {
            tree.stop()
        }
    }
    /// Atomically verify generation and upgrade the pinned Tree inside the Watch lock so
    /// stale-generation cleanup can never terminate a newer generation's worker tree.
    pub fn stop_generation(&self, expected: u32) -> bool {
        let tree = {
            let guard = self.0.lock().unwrap();
            if guard.0 != expected {
                return false;
            }
            guard.1.upgrade()
        };
        if let Some(tree) = tree {
            tree.stop();
            true
        } else {
            false
        }
    }
}
impl Tree {
    pub fn terminate(&self) {
        unsafe {
            TerminateJobObject(self.0.as_raw_handle(), 1);
        }
    }
    pub fn stop(&self) {
        unsafe {
            let h = self.0.as_raw_handle();
            if TerminateJobObject(h, 1) != 0 {
                let mut info = JOBOBJECT_BASIC_ACCOUNTING_INFORMATION::default();
                let deadline = std::time::Instant::now() + std::time::Duration::from_secs(5);
                while std::time::Instant::now() < deadline
                    && QueryInformationJobObject(
                        h,
                        JobObjectBasicAccountingInformation,
                        (&mut info as *mut JOBOBJECT_BASIC_ACCOUNTING_INFORMATION).cast(),
                        size_of::<JOBOBJECT_BASIC_ACCOUNTING_INFORMATION>() as u32,
                        std::ptr::null_mut(),
                    ) != 0
                    && info.ActiveProcesses > 0
                {
                    std::thread::sleep(std::time::Duration::from_millis(10));
                }
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use tokio::{
        process::Command,
        time::{timeout, Duration},
    };
    fn active(tree: &Tree) -> u32 {
        let mut info = JOBOBJECT_BASIC_ACCOUNTING_INFORMATION::default();
        let ok = unsafe {
            QueryInformationJobObject(
                tree.0.as_raw_handle(),
                JobObjectBasicAccountingInformation,
                (&mut info as *mut JOBOBJECT_BASIC_ACCOUNTING_INFORMATION).cast(),
                size_of::<JOBOBJECT_BASIC_ACCOUNTING_INFORMATION>() as u32,
                std::ptr::null_mut(),
            )
        };
        assert_ne!(ok, 0);
        info.ActiveProcesses
    }
    #[tokio::test]
    async fn isolated_jobs() {
        use tokio::io::AsyncWriteExt;
        let spawn = || {
            Command::new("cmd.exe")
                .args(["/d", "/q"])
                .stdin(std::process::Stdio::piped())
                .stdout(std::process::Stdio::null())
                .kill_on_drop(true)
                .spawn()
                .unwrap()
        };
        let (mut a, mut b) = (spawn(), spawn());
        let watch = Watch::default();
        let first = watch.bind_generation(1, &a).unwrap();
        let second = Watch::default().bind_generation(2, &b).unwrap();
        a.stdin
            .as_mut()
            .unwrap()
            .write_all(b"cmd /d /q /c pause\r\n")
            .await
            .unwrap();
        let group = &first;
        let wait_for = |count| async move {
            while active(group) != count {
                tokio::time::sleep(Duration::from_millis(10)).await;
            }
        };
        timeout(Duration::from_secs(3), wait_for(2)).await.unwrap();
        // Wrong generation must never stop the active tree.
        assert!(!watch.stop_generation(2));
        assert_eq!(active(group), 2);
        assert!(watch.stop_generation(1));
        timeout(Duration::from_secs(3), a.wait())
            .await
            .unwrap()
            .unwrap();
        assert!(b.try_wait().unwrap().is_none());
        timeout(Duration::from_secs(3), wait_for(0)).await.unwrap();
        drop(second);
        timeout(Duration::from_secs(3), b.wait())
            .await
            .unwrap()
            .unwrap();
    }
}
