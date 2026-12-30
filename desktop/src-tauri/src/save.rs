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
    ParaviewVtr,
    ParaviewVti,
    ParaviewVtu,
    SweepSvg,
    SweepPng,
    MetricsCsv,
    ReportHtml,
    ReportMarkdown { embed_png: bool },
}
impl SaveKind {
    pub(crate) fn info(self) -> (&'static str, &'static str, usize) {
        match self {
            Self::ParaviewVtr => ("vtr", "ParaView 直角网格体场", 0),
            Self::ParaviewVti => ("vti", "ParaView 均匀体场", 0),
            Self::ParaviewVtu => ("vtu", "ParaView 三角表面", 0),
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
        discard_temp(&file);
    }
    result
}
fn discard_temp(file: &File) {
    // Remove only the unpublished file by its original handle.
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

const STREAM_LIMIT: u64 = 2 << 30;
const SPACE: &str = "磁盘空间不足，写入后须保留至少 1 GiB";
const IO: &str = "导出读写失败，请检查文件和磁盘空间";
pub(crate) struct StreamTarget {
    pub path: PathBuf,
    pins: Vec<crate::block::Pinned>,
}

impl StreamTarget {
    pub fn new(path: PathBuf, kind: SaveKind) -> Reply<Self> {
        if !matches!(
            kind,
            SaveKind::ParaviewVtr | SaveKind::ParaviewVti | SaveKind::ParaviewVtu
        ) {
            return Err(INVALID.into());
        }
        check_path(&path, kind)?;
        let parent = path.parent().ok_or(INVALID)?;
        let exe = std::env::current_exe().map_err(|_| INVALID)?;
        let pins = crate::ntop_save::verify_parent(
            parent,
            &[
                &crate::workspace::paths().root,
                exe.parent().ok_or(INVALID)?,
            ],
        )?;
        if path.symlink_metadata().is_ok() {
            return Err(CONFLICT.into());
        }
        Ok(Self { path, pins })
    }
    fn verify(&self) -> Reply<()> {
        let current = crate::block::Pinned::new(self.path.parent().ok_or(INVALID)?.to_path_buf())?;
        if crate::ntop_save::identity(self.pins.last().ok_or(INVALID)?)?
            != crate::ntop_save::identity(&current)?
        {
            return Err(INVALID.into());
        }
        if self.path.symlink_metadata().is_ok() {
            return Err(CONFLICT.into());
        }
        Ok(())
    }
}

pub(crate) fn publish_stream(
    source: &crate::block::Pinned,
    leaf: &str,
    target: StreamTarget,
    bytes: u64,
    expected: &str,
    check: impl Fn() -> Reply<()>,
    commit: impl FnOnce(&File, &Path) -> Reply<()>,
) -> Reply<()> {
    use sha2::{Digest, Sha256};
    use std::io::Read;
    if !(1..=STREAM_LIMIT).contains(&bytes)
        || !crate::study::hash(expected)
        || leaf.contains(['/', '\\', ':'])
    {
        return Err(INVALID.into());
    }
    let mut input = source.open_leaf(leaf)?;
    if input.metadata().map_err(|_| IO)?.len() != bytes {
        return Err(INVALID.into());
    }
    target.verify()?;
    let parent = target.path.parent().ok_or(INVALID)?;
    let mut free = 0;
    let wide: Vec<_> = parent.as_os_str().encode_wide().chain([0]).collect();
    if unsafe {
        GetDiskFreeSpaceExW(
            wide.as_ptr(),
            &mut free,
            std::ptr::null_mut(),
            std::ptr::null_mut(),
        )
    } == 0
        || free < bytes + (1 << 30)
    {
        return Err(SPACE.into());
    }
    check()?;
    let tmp = parent.join(format!(".tm1-{}.tmp", crate::workspace::uuid()?));
    let mut file = OpenOptions::new()
        .write(true)
        .access_mode(FILE_GENERIC_WRITE | DELETE)
        .share_mode(0)
        .create_new(true)
        .custom_flags(FILE_FLAG_OPEN_REPARSE_POINT)
        .open(tmp)
        .map_err(|_| IO)?;
    let result = (|| -> Reply<()> {
        if !local_handle(&file) {
            return Err(INVALID.into());
        }
        let mut buf = vec![0; 128 << 10];
        let mut count = 0;
        let mut sha = Sha256::new();
        loop {
            check()?;
            let n = input.read(&mut buf).map_err(|_| IO)?;
            if n == 0 {
                break;
            }
            count += n as u64;
            if count > bytes {
                return Err(INVALID.into());
            }
            sha.update(&buf[..n]);
            file.write_all(&buf[..n]).map_err(|_| IO)?;
        }
        if count != bytes || crate::ntop_save::hex(&sha.finalize()) != expected {
            return Err("暂存文件长度或 SHA-256 不匹配".into());
        }
        file.sync_all().map_err(|_| IO)?;
        target.verify()?;
        check()?;
        commit(&file, &target.path)
    })();
    if result.is_err() {
        discard_temp(&file);
    }
    result
}

#[cfg(test)]
mod paraview_tests {
    use super::*;
    use crate::{block::Pinned, workspace::uuid};
    use sha2::{Digest, Sha256};
    fn commit(f: &File, p: &Path) -> Reply<()> {
        publish(f, p, false)
    }
    #[test]
    fn stream_cross_volume_from_read_only_fixture() {
        // Set this variable to a large read-only file on another volume.
        let Some(src) = std::env::var_os("TM1_TEST_STREAM_SOURCE").map(PathBuf::from) else {
            return;
        };
        let dir = std::env::temp_dir().join(uuid().unwrap());
        let size = src.metadata().unwrap().len();
        assert!((128 << 20..=STREAM_LIMIT).contains(&size));
        assert_ne!(src.components().next(), dir.components().next());
        let digest = |path: &Path| {
            let mut hash = Sha256::new();
            use std::io::Read;
            let mut buf = vec![0u8; 128 << 10];
            let mut file = File::open(path).unwrap();
            loop {
                let n = file.read(&mut buf).unwrap();
                if n == 0 {
                    break;
                }
                hash.update(&buf[..n]);
            }
            crate::ntop_save::hex(&hash.finalize())
        };
        let expected = digest(&src);
        fs::create_dir(&dir).unwrap();
        let dst = dir.join("saved.vtr");
        let target = StreamTarget::new(dst.clone(), SaveKind::ParaviewVtr).unwrap();
        let input = Pinned::new(src.parent().unwrap().to_owned()).unwrap();
        publish_stream(
            &input,
            src.file_name().unwrap().to_str().unwrap(),
            target,
            size,
            &expected,
            || Ok(()),
            commit,
        )
        .unwrap();
        assert_eq!(digest(&dst), expected);
        eprintln!("streamed {size} bytes across volumes, SHA-256 {expected}");
        fs::remove_file(dst).unwrap();
        fs::remove_dir(dir).unwrap();
    }
    #[test]
    fn stream_is_bounded_atomic_and_does_not_replace() {
        let dir = std::env::temp_dir().join(uuid().unwrap());
        fs::create_dir(&dir).unwrap();
        let src = dir.join("source");
        let dst = dir.join("saved.vtr");
        let kind = SaveKind::ParaviewVtr;
        let input = Pinned::new(dir.clone()).unwrap();
        let target = || StreamTarget::new(dst.clone(), kind).unwrap();
        let buf = vec![37u8; 1 << 20];
        let mut file = File::create_new(&src).unwrap();
        let mut hash = Sha256::new();
        for _ in 0..129 {
            file.write_all(&buf).unwrap();
            hash.update(&buf);
        }
        drop(file);
        let digest = crate::ntop_save::hex(&hash.finalize());
        let bytes = 129 << 20;
        assert!(write(&dst, kind, &[0]).is_err());
        assert!(publish_stream(
            &input,
            "source",
            target(),
            bytes,
            &digest,
            || Ok(()),
            commit
        )
        .is_ok());
        assert_eq!(dst.metadata().unwrap().len(), bytes);
        assert!(StreamTarget::new(dst.clone(), kind).is_err());
        fs::remove_file(&dst).unwrap();
        fs::write(&src, b"small").unwrap();
        let sha = crate::ntop_save::hex(&Sha256::digest(b"small"));
        assert!(publish_stream(&input, "source", target(), 5, &digest, || Ok(()), commit).is_err());
        assert!(publish_stream(
            &input,
            "source",
            target(),
            5,
            &sha,
            || Ok(()),
            |_, _| Err("已取消".into())
        )
        .is_err());
        assert!(!dst.exists());
        let link = dir.join("link");
        fs::hard_link(&src, &link).unwrap();
        assert!(publish_stream(&input, "link", target(), 5, &sha, || Ok(()), commit).is_err());
        fs::remove_file(&link).unwrap();
        if std::os::windows::fs::symlink_file(&src, &link).is_ok() {
            assert!(publish_stream(&input, "link", target(), 5, &sha, || Ok(()), commit).is_err());
            fs::remove_file(&link).unwrap();
        }
        assert!(publish_stream(
            &input,
            "source",
            target(),
            STREAM_LIMIT + 1,
            &sha,
            || Ok(()),
            commit
        )
        .is_err());
        assert!(publish_stream(
            &input,
            "source",
            target(),
            5,
            &sha,
            || Ok(()),
            |f, p| {
                fs::write(p, b"existing").unwrap();
                commit(f, p)
            }
        )
        .is_err());
        assert_eq!(fs::read(&dst).unwrap(), b"existing");
        fs::remove_file(dst).unwrap();
        fs::remove_file(src).unwrap();
        drop(input);
        fs::remove_dir(dir).unwrap();
    }
}
