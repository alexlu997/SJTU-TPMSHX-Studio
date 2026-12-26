use crate::engine::Reply;
use std::{
    ffi::OsString,
    fs::{self, File, OpenOptions},
    io::Write,
    mem::{offset_of, size_of},
    os::windows::{
        ffi::{OsStrExt, OsStringExt},
        fs::{MetadataExt, OpenOptionsExt},
        io::AsRawHandle,
    },
    path::{Component, Path, PathBuf, Prefix},
};
use windows_sys::Win32::{Storage::FileSystem::*, UI::Controls::Dialogs::*};

#[derive(Clone, Copy)]
pub enum SaveKind {
    CaseJson,
    ResultPng,
    SweepSvg,
    SweepPng,
    MetricsCsv,
    ReportHtml,
    ReportMarkdown { embed_png: bool },
}
impl SaveKind {
    pub(crate) fn info(self) -> (&'static str, &'static str, usize) {
        match self {
            Self::CaseJson => ("json", "算例 JSON", 1 << 20),
            Self::SweepSvg => ("svg", "扫描图 SVG", 2 << 20),
            Self::SweepPng => ("png", "扫描图 PNG", 16 << 20),
            Self::ResultPng => ("png", "场图 PNG", 16 << 20),
            Self::ReportHtml => ("html", "报告 HTML", 32 << 20),
            Self::ReportMarkdown { embed_png } => (
                "md",
                "报告 Markdown",
                if embed_png { 32 << 20 } else { 4 << 20 },
            ),
            Self::MetricsCsv => ("csv", "指标 CSV", 2 << 20),
        }
    }
}

const INVALID: &str = "请选择本地普通文件，不支持链接、目录或设备";

pub(crate) const CONFLICT: &str = "文件已存在，请另选文件名。原文件未修改";

pub(crate) fn selection(ok: bool, code: u32, file: &[u16]) -> Reply<Option<PathBuf>> {
    if !ok {
        return if code == 0 {
            Ok(None)
        } else {
            Err(format!("系统文件对话框错误（{code}）"))
        };
    }
    let n = file.iter().position(|&c| c == 0).ok_or(INVALID)?;
    Ok(Some(PathBuf::from(OsString::from_wide(&file[..n]))))
}

pub async fn choose(
    window: &tauri::WebviewWindow,
    save: bool,
    kind: SaveKind,
) -> Reply<Option<PathBuf>> {
    let owner = window.hwnd().map_err(|_| "无法取得窗口")?.0 as isize;
    tauri::async_runtime::spawn_blocking(move || {
        let mut file = vec![0u16; 32768];
        let (ext, label, _) = kind.info();
        let filter: Vec<u16> = format!("{label} (*.{ext})\0*.{ext}\0\0")
            .encode_utf16()
            .collect();
        let default_ext: Vec<u16> = format!("{ext}\0").encode_utf16().collect();
        let title = if save {
            format!("另存 {} · 请选择新文件名\0", ext.to_ascii_uppercase())
        } else {
            "导入算例 JSON\0".into()
        };
        let title: Vec<_> = title.encode_utf16().collect();
        let mut dialog = OPENFILENAMEW {
            lStructSize: size_of::<OPENFILENAMEW>() as u32,
            hwndOwner: owner as _,
            lpstrFilter: filter.as_ptr(),
            nFilterIndex: 1,
            lpstrFile: file.as_mut_ptr(),
            nMaxFile: file.len() as u32,
            lpstrDefExt: default_ext.as_ptr(),
            lpstrTitle: title.as_ptr(),
            Flags: OFN_NOCHANGEDIR
                | OFN_PATHMUSTEXIST
                | OFN_EXPLORER
                | OFN_HIDEREADONLY
                | OFN_NODEREFERENCELINKS
                | if save {
                    OFN_NOTESTFILECREATE
                } else {
                    OFN_FILEMUSTEXIST
                },
            ..Default::default()
        };
        // Keep the buffers alive until the synchronous dialog returns.
        unsafe {
            let ok = if save {
                GetSaveFileNameW(&mut dialog)
            } else {
                GetOpenFileNameW(&mut dialog)
            };
            selection(
                ok != 0,
                if ok == 0 { CommDlgExtendedError() } else { 0 },
                &file,
            )
        }
    })
    .await
    .map_err(|_| "系统文件选择失败")?
}

pub(crate) fn local_path(path: &Path) -> Reply<()> {
    let Some(Component::Prefix(prefix)) = path.components().next() else {
        return Err(INVALID.into());
    };
    let Prefix::Disk(letter) = prefix.kind() else {
        return Err(INVALID.into());
    };
    let root = [letter as u16, 58, 92, 0];
    // Accept removable disks, fixed disks and RAM disks.
    if !path.is_absolute()
        || !matches!(unsafe { GetDriveTypeW(root.as_ptr()) }, 2 | 3 | 6)
        || path.components().skip(1).any(|c| {
            matches!(c, Component::ParentDir)
                || c.as_os_str().encode_wide().any(|v| v == 58 || v == 0)
        })
    {
        return Err(INVALID.into());
    }
    Ok(())
}
pub(crate) fn device_name(stem: &str) -> bool {
    let first = stem
        .split('.')
        .next()
        .unwrap()
        .trim_end()
        .to_ascii_uppercase();
    matches!(
        first.as_str(),
        "CON" | "PRN" | "AUX" | "NUL" | "CONIN$" | "CONOUT$"
    ) || (first.starts_with("COM") || first.starts_with("LPT"))
        && first.chars().count() == 4
        && first.ends_with([
            '0', '1', '2', '3', '4', '5', '6', '7', '8', '9', '¹', '²', '³',
        ])
}
pub(crate) fn check_path(path: &Path, kind: SaveKind) -> Reply<()> {
    local_path(path)?;
    if !path
        .extension()
        .is_some_and(|s| s.eq_ignore_ascii_case(kind.info().0))
        || device_name(&path.file_name().ok_or(INVALID)?.to_string_lossy())
    {
        return Err(INVALID.into());
    }
    for parent in path.ancestors().skip(1) {
        let meta = fs::symlink_metadata(parent).map_err(|_| INVALID)?;
        if !meta.is_dir() || meta.file_attributes() & FILE_ATTRIBUTE_REPARSE_POINT != 0 {
            return Err(INVALID.into());
        }
    }
    Ok(())
}

pub(crate) fn local_handle(file: &File) -> bool {
    // Check the final volume on the same handle before reading or writing.
    let mut name = vec![0u16; 32768];
    let n = unsafe {
        GetFinalPathNameByHandleW(
            file.as_raw_handle(),
            name.as_mut_ptr(),
            name.len() as u32,
            0,
        )
    } as usize;
    n >= 7
        && n < name.len()
        && name.starts_with(&[92, 92, 63, 92])
        && name[5..7] == [58, 92]
        && matches!(
            unsafe { GetDriveTypeW([name[4], 58, 92, 0].as_ptr()) },
            2 | 3 | 6
        )
}

pub(crate) fn publish(file: &File, path: &Path, replace: bool) -> Reply<()> {
    let name: Vec<u16> = path.as_os_str().encode_wide().collect();
    let len = name.len() * 2;
    let size = size_of::<FILE_RENAME_INFO>() + len;
    let mut storage = vec![0usize; size.div_ceil(size_of::<usize>())];
    // The aligned buffer contains the variable-length UTF-16 name. A zero
    // ReplaceIfExists flag makes the same-volume case rename fail on conflicts.
    unsafe {
        let p = storage.as_mut_ptr().cast::<FILE_RENAME_INFO>();
        (*p).Anonymous.ReplaceIfExists = replace;
        (*p).FileNameLength = len as u32;
        let target = storage
            .as_mut_ptr()
            .cast::<u8>()
            .add(offset_of!(FILE_RENAME_INFO, FileName));
        std::ptr::copy_nonoverlapping(name.as_ptr().cast::<u8>(), target, len);
        if SetFileInformationByHandle(file.as_raw_handle(), FileRenameInfo, p.cast(), size as u32)
            == 0
        {
            return Err(if path.symlink_metadata().is_ok() {
                CONFLICT
            } else {
                "无法发布算例，请检查目录权限"
            }
            .into());
        }
    }
    Ok(())
}

pub fn write(path: &Path, kind: SaveKind, bytes: &[u8]) -> Reply<()> {
    use crate::workspace::{paths, pin_chain, uuid};
    check_path(path, kind)?;
    if bytes.is_empty() || bytes.len() > kind.info().2 {
        return Err("文件大小超过限制".into());
    }
    let leaf = path.file_name().and_then(|v| v.to_str()).ok_or(INVALID)?;
    if leaf.ends_with([' ', '.']) {
        return Err(INVALID.into());
    }
    let parent = path.parent().ok_or(INVALID)?;
    let fold = |p: &Path| PathBuf::from(p.to_string_lossy().replace('/', "\\").to_uppercase());
    let exe = std::env::current_exe().map_err(|_| INVALID)?;
    let app = exe.parent().ok_or(INVALID)?;
    let restricted =
        |dir: &Path| fold(dir).starts_with(fold(&paths().root)) || fold(dir).starts_with(fold(app));
    if restricted(parent) {
        return Err(INVALID.into());
    }
    let pins = pin_chain(parent)?;
    let resolved = if let Some(pin) = pins.last() {
        pin.absolute_name()?
    } else {
        parent.to_owned()
    };
    if restricted(&resolved) || fold(&resolved) != fold(parent) {
        return Err(INVALID.into());
    }
    if path.symlink_metadata().is_ok() {
        return Err(CONFLICT.into());
    }
    let tmp = parent.join(format!(".tm1-{}.tmp", uuid()?));
    let mut file = OpenOptions::new()
        .write(true)
        .access_mode(FILE_GENERIC_WRITE | DELETE)
        .share_mode(0)
        .create_new(true)
        .open(tmp)
        .map_err(|_| "无法创建临时文件，请检查目录权限")?;
    let result = if !local_handle(&file) {
        Err(INVALID.into())
    } else {
        file.write_all(bytes)
            .and_then(|_| file.sync_all())
            .map_err(|_| "写入失败，请检查磁盘空间".to_string())
            .and_then(|_| publish(&file, path, false))
    };
    if result.is_err() {
        // Only remove our unpublished temporary file by its original handle.
        let info = FILE_DISPOSITION_INFO { DeleteFile: true };
        unsafe {
            SetFileInformationByHandle(
                file.as_raw_handle(),
                FileDispositionInfo,
                std::ptr::from_ref(&info).cast(),
                size_of::<FILE_DISPOSITION_INFO>() as u32,
            );
        }
    }
    result
}
