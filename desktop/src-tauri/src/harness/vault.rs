use super::{profile::Config, publish, read_optional, valid_id};
use crate::{engine::Reply, workspace::uuid};
use std::{
    path::Path,
    ptr::{null, null_mut},
};
use windows_sys::Win32::{
    Foundation::{LocalFree, HWND},
    Security::Cryptography::*,
    UI::{Controls::EM_SETLIMITTEXT, WindowsAndMessaging::*},
};

const FAIL: &str = "本机密钥无法使用，请重新录入";
const EDIT: i32 = 1001;
const MAX: usize = 2048;
pub(super) fn wipe<T: Copy + Default>(buf: &mut [T]) {
    for b in buf {
        unsafe { std::ptr::write_volatile(b, T::default()) }
    }
    std::sync::atomic::compiler_fence(std::sync::atomic::Ordering::SeqCst);
}
#[derive(PartialEq, Eq)]
pub struct Secret(Vec<u8>);
impl Drop for Secret {
    fn drop(&mut self) {
        wipe(&mut self.0)
    }
}
impl Secret {
    pub fn input(value: String) -> Reply<Self> {
        let key = Self(value.into_bytes());
        if key.0.is_empty() || key.0.len() > MAX || !key.0.iter().all(u8::is_ascii_graphic) {
            return Err("密钥长度或字符无效".into());
        }
        Ok(key)
    }
    pub fn bytes(&self) -> &[u8] {
        &self.0
    }
    pub fn contains_in(&self, b: &[u8]) -> bool {
        !self.0.is_empty() && b.windows(self.0.len()).any(|w| w == self.0)
    }

    pub fn mask(&self) -> String {
        let key = std::str::from_utf8(&self.0).unwrap_or("");
        if key.chars().count() < 12 {
            return "••••••••".into();
        }
        let last = key
            .char_indices()
            .rev()
            .nth(3)
            .map_or(key.len(), |(i, _)| i);
        format!(
            "{}••••{}",
            if key.starts_with("sk-") { "sk-" } else { "" },
            &key[last..]
        )
    }
}
fn crypt(input: &[u8], entropy: &[u8], protect: bool) -> Reply<Vec<u8>> {
    let blob = |b: &[u8]| CRYPT_INTEGER_BLOB {
        cbData: b.len() as u32,
        pbData: b.as_ptr().cast_mut(),
    };
    let mut out = CRYPT_INTEGER_BLOB::default();
    // DPAPI borrows both inputs. It allocates the output with LocalAlloc.
    unsafe {
        let success = if protect {
            CryptProtectData(
                &blob(input),
                null(),
                &blob(entropy),
                null(),
                null(),
                CRYPTPROTECT_UI_FORBIDDEN,
                &mut out,
            )
        } else {
            CryptUnprotectData(
                &blob(input),
                null_mut(),
                &blob(entropy),
                null(),
                null(),
                CRYPTPROTECT_UI_FORBIDDEN,
                &mut out,
            )
        };
        if success == 0 || out.pbData.is_null() {
            return Err(FAIL.into());
        }
        let bytes = std::slice::from_raw_parts_mut(out.pbData, out.cbData as usize);
        let copy = bytes.to_vec();
        wipe(bytes);
        LocalFree(out.pbData.cast());
        Ok(copy)
    }
}
pub fn unlock(root: &Path, config: &Config, id: &str) -> Reply<Secret> {
    if !valid_id(id) {
        return Err(FAIL.into());
    }
    let bytes = read_optional(&root.join("secrets"), &format!("{id}.dpapi"))?.ok_or(FAIL)?;
    unseal(&bytes, &config.entropy(id)?)
}
fn unseal(bytes: &[u8], entropy: &[u8]) -> Reply<Secret> {
    // DPAPI ignores some header bytes. Check the entire stored blob for damage.
    let (data, sum) = bytes
        .split_at_checked(bytes.len().checked_sub(32).ok_or(FAIL)?)
        .ok_or(FAIL)?;
    if super::events::sha256(data)? != sum {
        return Err(FAIL.into());
    }
    crypt(data, entropy, false).map(Secret)
}
pub fn store(root: &Path, config: &Config, key: Secret) -> Reply<String> {
    let id = uuid()?;
    let mut data = crypt(&key.0, &config.entropy(&id)?, true)?;
    data.extend(super::events::sha256(&data)?);
    drop(key);
    publish(&root.join("secrets"), &format!("{id}.dpapi"), &data, false)?;
    unlock(root, config, &id)?;
    Ok(id)
}

// Standard dialog template. Each child starts on a DWORD boundary.
fn template(target: &str) -> Vec<u32> {
    fn string(v: &mut Vec<u16>, s: &str) {
        v.extend(s.encode_utf16().chain([0]))
    }
    let style =
        WS_POPUP | WS_CAPTION | WS_SYSMENU | (DS_CENTER | DS_SETFONT | DS_MODALFRAME) as u32;
    let mut d = vec![
        style as u16,
        (style >> 16) as u16,
        0,
        0,
        4,
        0,
        0,
        312,
        114,
        0,
        0,
    ];
    string(&mut d, "TM1 · 录入 API Key");
    d.push(10);
    string(&mut d, "Microsoft YaHei UI");
    for (class, id, flags, rect, label) in [
        (0x82, 0, 0, [12, 9, 288, 32], target),
        (
            0x81,
            EDIT,
            WS_BORDER | WS_TABSTOP | (ES_PASSWORD | ES_AUTOHSCROLL) as u32,
            [12, 43, 288, 18],
            "",
        ),
        (0x80, IDCANCEL, WS_TABSTOP, [176, 79, 58, 22], "取消"),
        (
            0x80,
            IDOK,
            WS_TABSTOP | BS_DEFPUSHBUTTON as u32,
            [242, 79, 58, 22],
            "保存",
        ),
    ] {
        if d.len() % 2 != 0 {
            d.push(0)
        }
        let s = WS_CHILD | WS_VISIBLE | flags;
        d.extend([s as u16, (s >> 16) as u16, 0, 0]);
        d.extend(rect);
        d.extend([id as u16, 0xffff, class]);
        string(&mut d, label);
        d.push(0);
    }
    d.push(0);
    d.chunks_exact(2)
        .map(|pair| pair[0] as u32 | (pair[1] as u32) << 16)
        .collect()
}
unsafe extern "system" fn proc(hwnd: HWND, msg: u32, w: usize, l: isize) -> isize {
    match msg {
        WM_INITDIALOG => {
            SetWindowLongPtrW(hwnd, GWLP_USERDATA, l);
            SendDlgItemMessageW(hwnd, EDIT, EM_SETLIMITTEXT, MAX + 1, 0);
            1
        }
        WM_COMMAND if w as u16 == IDOK as u16 => {
            let data = GetWindowLongPtrW(hwnd, GWLP_USERDATA) as *mut [u16; MAX + 2];
            if data.is_null() {
                return 0;
            }
            let n = GetDlgItemTextW(hwnd, EDIT, data.cast(), (MAX + 2) as i32);
            SetDlgItemTextW(hwnd, EDIT, windows_sys::w!(""));
            EndDialog(hwnd, n as isize + 1);
            1
        }
        WM_CLOSE | WM_COMMAND if msg == WM_CLOSE || w as u16 == IDCANCEL as u16 => {
            SetDlgItemTextW(hwnd, EDIT, windows_sys::w!(""));
            EndDialog(hwnd, 0);
            1
        }
        _ => 0,
    }
}
fn result(n: isize, data: &mut [u16]) -> Reply<Option<Secret>> {
    let parsed = (|| {
        if n == 0 {
            return Ok(None);
        }
        if n <= 1 || n > MAX as isize + 1 {
            return Err("密钥为空或过长".into());
        }
        let chars = &data[..(n - 1) as usize];
        if char::decode_utf16(chars.iter().copied())
            .any(|c| c.map_or(true, |c| c.is_control() || c.is_whitespace()))
        {
            return Err("密钥中不能包含空白或控制字符".into());
        }
        let mut s = String::with_capacity(chars.len() * 3);
        s.extend(char::decode_utf16(chars.iter().copied()).flatten());
        Ok(Some(Secret(s.into_bytes())))
    })();
    wipe(data);
    parsed
}
pub fn prompt(owner: isize, target: &str) -> Reply<Option<Secret>> {
    let mut data = [0u16; MAX + 2];
    let dialog = template(&format!(
        "仅保存在此 Windows 账户中。请核对服务地址。\n{target}"
    ));
    let n = unsafe {
        DialogBoxIndirectParamW(
            null_mut(),
            dialog.as_ptr().cast(),
            owner as HWND,
            Some(proc),
            data.as_mut_ptr() as isize,
        )
    };
    result(n, &mut data)
}

#[cfg(test)]
mod tests {
    use super::super::profile::mock;
    use super::*;
    #[test]
    fn cancel_and_clear() {
        let mut input = [45; 10];
        assert!(result(0, &mut input).unwrap().is_none());
        assert_eq!(input, [0; 10]);
        input[0] = 13;
        assert!(result(2, &mut input).is_err());
        assert_eq!(input, [0; 10]);
    }
    #[test]
    fn dpapi_identity_damage_and_rotation() {
        let root = &crate::workspace::paths().v1;
        let c = mock("https://model.test/v1");
        let raw = "sk-test-假口令-sentinel".as_bytes();
        let id = store(root, &c, Secret(raw.to_vec())).unwrap();
        let second = store(root, &c, Secret(b"example-second".to_vec())).unwrap();
        let mut wrong = c.clone();
        wrong.provider = super::super::profile::Provider::Openai;
        assert!(unlock(root, &wrong, &id).is_err());
        let duplicate = uuid().unwrap();
        std::fs::hard_link(
            root.join("secrets").join(format!("{second}.dpapi")),
            root.join("secrets").join(format!("{duplicate}.dpapi")),
        )
        .unwrap();
        assert!(unlock(root, &c, &second).is_err());
        assert_ne!(id, second);
        assert_eq!(unlock(root, &c, &id).unwrap().0, raw);
        for other in [
            "https://model.test/v2",
            "https://other.test/v1",
            "https://model.test:444/v1",
        ] {
            assert!(unlock(root, &mock(other), &id).is_err())
        }
        let mut data = std::fs::read(root.join("secrets").join(format!("{id}.dpapi"))).unwrap();
        assert!(!data.windows(raw.len()).any(|v| v == raw));
        assert!(unseal(&data, &c.entropy(&second).unwrap()).is_err());
        data[7] ^= 1;
        assert!(unseal(&data, &c.entropy(&id).unwrap()).is_err());
    }
}

impl<'de> serde::Deserialize<'de> for Secret {
    fn deserialize<D: serde::Deserializer<'de>>(d: D) -> Result<Self, D::Error> {
        struct Key;
        impl<'de> serde::de::Visitor<'de> for Key {
            type Value = Secret;
            fn expecting(&self, f: &mut std::fmt::Formatter) -> std::fmt::Result {
                f.write_str("请输入有效密钥")
            }
            fn visit_str<E: serde::de::Error>(self, v: &str) -> Result<Secret, E> {
                self.visit_string(v.into())
            }
            fn visit_string<E: serde::de::Error>(self, v: String) -> Result<Secret, E> {
                Secret::input(v).map_err(|_| E::custom(FAIL))
            }
        }
        d.deserialize_string(Key)
            .map_err(|_| serde::de::Error::custom(FAIL))
    }
}
