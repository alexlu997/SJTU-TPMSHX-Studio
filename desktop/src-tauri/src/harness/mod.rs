//! Own report data under the locked desktop workspace.
pub mod actor;
mod assets;
mod claims;
mod compaction;
pub(crate) mod comparison;
mod context;
mod deepseek;
pub(crate) mod document;
mod events;
mod export;
pub(crate) mod facts;
mod html;
mod instruction;
mod journal;
mod ledger;
mod markdown;
mod memory;
mod openai;
mod policy;
pub mod profile;
mod proposal;
mod provider;
mod sse;
mod study_report;
pub(crate) mod study_tools;
mod submission;
pub(crate) mod sweep;
mod sweep_chart;
mod sweep_data;
mod tools;
mod trace;
pub(crate) use transport::Abort;
mod transport;
mod vault;
mod winhttp;

use crate::{
    engine::Reply,
    workspace::{directory, uuid},
};
use std::{
    fs::{self, OpenOptions},
    io::Write,
    os::windows::{ffi::OsStrExt, fs::OpenOptionsExt},
    path::Path,
};
use windows_sys::Win32::Storage::FileSystem::{DELETE, FILE_GENERIC_WRITE};

const IO: &str = "报告工作区不可用，请检查目录权限或文件完整性";
fn valid_id(id: &str) -> bool {
    id.len() == 36
        && id.bytes().enumerate().all(|(i, c)| {
            if [8, 13, 18, 23].contains(&i) {
                c == b'-'
            } else {
                c.is_ascii_digit() || (b'a'..=b'f').contains(&c)
            }
        })
}
fn wide(path: &Path) -> Vec<u16> {
    path.as_os_str().encode_wide().chain(Some(0)).collect()
}

fn read_optional(root: &Path, name: &str) -> Reply<Option<Vec<u8>>> {
    let pin = directory(root)?;
    match root.join(name).symlink_metadata() {
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => Ok(None),
        Ok(m) if m.len() <= 65536 => pin
            .read(name, m.len() as usize)
            .map(Some)
            .map_err(|_| IO.into()),
        _ => Err(IO.into()),
    }
}

fn publish(root: &Path, name: &str, bytes: &[u8], replace: bool) -> Reply<()> {
    let _pin = directory(root)?;
    let tmp = root.join(format!("{}.tmp", uuid()?));
    let target = root.join(name);
    if read_optional(root, name)?.is_some() && !replace {
        return Err(IO.into());
    }
    let mut out = OpenOptions::new()
        .access_mode(FILE_GENERIC_WRITE | DELETE)
        .create_new(true)
        .share_mode(0)
        .open(&tmp)
        .map_err(|_| IO)?;
    out.write_all(bytes)
        .and_then(|_| out.sync_all())
        .map_err(|_| IO)?;
    crate::save::publish(&out, &target, replace).map_err(|_| IO.to_string())
}

// Ask the Shell to recycle only an explicitly selected local object.
// FOF_WANTNUKEWARNING prevents silent permanent removal if undo is unavailable.
#[repr(C)]
struct Operation {
    hwnd: usize,
    func: u32,
    from: *const u16,
    to: *const u16,
    flags: u16,
    aborted: i32,
    mappings: usize,
    title: *const u16,
}
#[link(name = "shell32")]
extern "system" {
    fn SHFileOperationW(op: *mut Operation) -> i32;
}
fn recycle(path: &Path) -> Reply<()> {
    let mut list = wide(path);
    if list.len() > 259 {
        return Err("路径过长，无法安全移入回收站".into());
    }
    list.push(0);
    let mut op = Operation {
        hwnd: 0,
        func: 3,
        from: list.as_ptr(),
        to: std::ptr::null(),
        flags: 0x40 | 0x10 | 0x4 | 0x4000,
        aborted: 0,
        mappings: 0,
        title: std::ptr::null(),
    };
    if unsafe { SHFileOperationW(&mut op) } != 0
        || op.aborted != 0
        || fs::symlink_metadata(path).is_ok()
    {
        return Err("无法移入 Windows 回收站，文件可能仍被占用".into());
    }
    Ok(())
}
