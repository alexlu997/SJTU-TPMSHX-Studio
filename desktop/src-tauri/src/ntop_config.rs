//! Native-only nTop profiles. Each Worker owns one workspace and generation.
use crate::{
    engine::{Reply, Worker},
    ntop_save::choose_native,
    study, workspace, Session,
};
use serde::Serialize;
use serde_json::{json, Value};
use std::{net::Ipv4Addr, path::PathBuf};
use tauri::Manager;
use windows_sys::Win32::{Foundation::HWND, UI::WindowsAndMessaging::*};

fn wipe<T: Default>(data: &mut [T]) {
    for item in data {
        unsafe { std::ptr::write_volatile(item, T::default()) }
    }
}
pub(crate) struct Frame(pub Vec<u8>, pub bool);
impl Frame {
    pub fn clear_private(&mut self) {
        if self.1 {
            wipe(&mut self.0);
            self.0.clear();
        }
    }
}
impl Drop for Frame {
    fn drop(&mut self) {
        self.clear_private();
    }
}

#[derive(Default)]
struct Secret(Vec<u8>);
impl Drop for Secret {
    fn drop(&mut self) {
        wipe(&mut self.0);
    }
}

#[derive(Default)]
struct Profile {
    id: String,
    revision: u64,
    exe: Option<PathBuf>,
    templates: Option<PathBuf>,
    origin: Option<String>,
    tailscale: bool,
    credential: Secret,
    bound_request: Option<String>,
}

#[derive(Default)]
pub struct Profiles {
    local: Profile,
    remote: Profile,
}

fn discover() -> Option<PathBuf> {
    let known = std::env::var_os("ProgramFiles").map(PathBuf::from);
    let mut dirs = Vec::new();
    if let Some(root) = known {
        for path in [
            "nTopology/nTop",
            "nTopology/nTopology",
            "nTopology/nTop Platform",
        ] {
            dirs.push(root.join(path));
        }
    }
    if let Some(path) = std::env::var_os("PATH") {
        dirs.extend(std::env::split_paths(&path));
    }
    let cwd = std::env::current_dir().ok();
    dirs.into_iter()
        .filter(|d| {
            d.is_absolute()
                && Some(d) != cwd.as_ref()
                && d.to_str()
                    .is_some_and(|s| !s.starts_with(['\\', '/']) && !s.contains(".."))
        })
        .map(|d| d.join("ntopcl.exe"))
        .find(|p| p.is_file())
}

impl Profiles {
    pub fn observe_reply(&mut self, method: &str, reply: &Value) {
        // A late lookup must not invalidate a newer login.
        let Some(id) = self.remote.bound_request.as_deref() else {
            return;
        };
        let rejected =
            method == "study.ntop_bind" && reply["study_error"]["code"] == "credential_required";
        // The bridge can report an HTTP denial as an indeterminate cancel or download.
        if rejected
            || (reply["job"]["request_id"] == id
                && matches!(
                    reply["error"]["code"].as_str(),
                    Some("credential_required" | "download_pending" | "cancel_unknown")
                ))
        {
            self.clear_credential();
        }
    }

    fn clear_credential(&mut self) {
        self.remote.bound_request = None;
        if !self.remote.credential.0.is_empty() {
            self.remote.credential = Secret::default();
            self.remote.revision += 1;
        }
    }

    fn select(&mut self, local: bool) -> Reply<&mut Profile> {
        let p = if local {
            &mut self.local
        } else {
            &mut self.remote
        };
        if p.id.is_empty() {
            p.id = workspace::uuid()?;
            if local {
                p.exe = discover();
                let dir = crate::engine::home().join("resources/ntop/templates/ntop-6.6.2-v1");
                p.templates = dir.is_dir().then_some(dir);
            }
        }
        Ok(p)
    }

    pub fn binding(&self, w: &Worker, req: &Value) -> Result<Value, &'static str> {
        let task = &req["task"];
        let local = task["mode"] == "local";
        let p = if local { &self.local } else { &self.remote };
        if p.id.is_empty() || (req.get("recovery").is_none() && task["profile_id"] != p.id) {
            return Err("build_changed");
        }
        let mut msg = json!({"v":1,"session_id":w.study_session().map_err(|_|"stale_generation")?,
            "generation":w.generation,"request_id":req["request_id"],"profile_id":task["profile_id"],
            "profile_revision":p.revision,"mode":task["mode"]});
        if local {
            msg["exe"] = json!(p.exe.as_ref().ok_or("engine_unavailable")?);
            msg["templates_dir"] = json!(p.templates.as_ref().ok_or("template_missing")?);
        } else {
            if p.credential.0.is_empty() {
                return Err("credential_required");
            }
            msg["origin"] = json!(p.origin.as_ref().ok_or("untrusted_transport")?);
            msg["allow_tailscale_http"] = json!(p.tailscale);
        }
        Ok(msg)
    }

    // Serialize the bearer directly into a bounded, zeroed pipe buffer.
    pub fn frame(&mut self, id: &str, params: &Value) -> Reply<Frame> {
        #[derive(Serialize)]
        struct Request<'a> {
            #[serde(flatten)]
            fields: &'a Value,
            #[serde(skip_serializing_if = "Option::is_none")]
            token: Option<&'a str>,
        }
        #[derive(Serialize)]
        struct Params<'a> {
            request: Request<'a>,
        }
        #[derive(Serialize)]
        struct Message<'a> {
            jsonrpc: &'a str,
            id: &'a str,
            method: &'a str,
            params: Params<'a>,
        }
        let fields = &params["request"];
        let token = if fields["mode"] == "remote" {
            if fields["origin"] != json!(self.remote.origin) || self.remote.credential.0.is_empty()
            {
                return Err("凭据已失效。".into());
            }
            self.remote.bound_request = Some(
                fields["request_id"]
                    .as_str()
                    .ok_or("缺少请求编号。")?
                    .to_owned(),
            );
            Some(std::str::from_utf8(&self.remote.credential.0).map_err(|_| "凭据无效。")?)
        } else {
            None
        };
        let msg = Message {
            jsonrpc: "2.0",
            id,
            method: "study.ntop_bind",
            params: Params {
                request: Request { fields, token },
            },
        };
        let mut frame = Frame(Vec::with_capacity(256 * 1024), true);
        serde_json::to_writer(&mut frame.0, &msg).map_err(|_| "绑定失败。")?;
        if frame.0.len() > 256 * 1024 {
            return Err("绑定请求过长。".into());
        }
        Ok(frame)
    }
}

fn endpoint(raw: &str, http: bool) -> bool {
    if raw.is_empty() || raw.len() > 512 || !raw.is_ascii() {
        return false;
    }
    let Some(host) = raw.strip_prefix(if http { "http://" } else { "https://" }) else {
        return false;
    };
    let hostname = if let Some((name, port)) = host.split_once(':') {
        if !port.bytes().all(|c| c.is_ascii_digit()) || !port.parse::<u16>().is_ok_and(|p| p != 0) {
            return false;
        }
        name
    } else {
        host
    };
    if http {
        return hostname
            .parse::<Ipv4Addr>()
            .is_ok_and(|ip| u32::from(ip) >> 22 == u32::from(Ipv4Addr::new(100, 64, 0, 0)) >> 22);
    }
    hostname.len() <= 253
        && hostname.split('.').all(|s| {
            !s.is_empty()
                && s.len() <= 63
                && !s.starts_with('-')
                && !s.ends_with('-')
                && s.bytes().all(|c| c.is_ascii_alphanumeric() || c == b'-')
        })
}

struct Input {
    text: Vec<u16>,
    http: bool,
}
impl Drop for Input {
    fn drop(&mut self) {
        wipe(&mut self.text)
    }
}

unsafe extern "system" fn dialog_proc(hwnd: HWND, msg: u32, w: usize, l: isize) -> isize {
    if msg == WM_INITDIALOG {
        SetWindowLongPtrW(hwnd, GWLP_USERDATA, l);
        return 1;
    }
    if msg == WM_COMMAND {
        let id = (w & 65535) as i32;
        if id == IDOK {
            let ptr = GetWindowLongPtrW(hwnd, GWLP_USERDATA) as *mut Input;
            if ptr.is_null() {
                return 0;
            }
            let value = &mut *ptr;
            let n = GetDlgItemTextW(hwnd, 100, value.text.as_mut_ptr(), value.text.len() as i32);
            value.text.truncate(n as usize);
            value.http = SendDlgItemMessageW(hwnd, 101, BM_GETCHECK, 0, 0) == 1;
            SetDlgItemTextW(hwnd, 100, windows_sys::w!(""));
        }
        if id == IDOK || id == IDCANCEL {
            EndDialog(hwnd, id as isize);
            return 1;
        }
    }
    0
}

// Build a standard Win32 modal dialog in dialog units. Align each item on a DWORD.
fn prompt(owner: isize, origin: Option<&str>) -> Reply<Option<Input>> {
    let password = origin.is_some();
    let style =
        WS_POPUP | WS_CAPTION | WS_SYSMENU | (DS_CENTER | DS_MODALFRAME | DS_SETFONT) as u32;
    let mut words = vec![
        style as u16,
        (style >> 16) as u16,
        0,
        0,
        if password { 4 } else { 5 },
        0,
        0,
        300,
        112,
        0,
        0,
    ];
    words.extend("nTop 工位设置".encode_utf16().chain([0, 10]));
    words.extend("Microsoft YaHei UI".encode_utf16().chain([0]));
    let mut item = |id: u16, class: u16, style: u32, rect: [u16; 4], text: &str| {
        if words.len() % 2 != 0 {
            words.push(0)
        }
        let flags = style | WS_VISIBLE | WS_CHILD;
        words.extend([flags as u16, (flags >> 16) as u16, 0, 0]);
        words.extend(rect);
        words.extend([id, 0xffff, class]);
        words.extend(text.encode_utf16().chain([0, 0]));
    };
    let title = origin
        .map(|s| format!("请输入以下工位的会话凭据（关闭后清除）\n{s}"))
        .unwrap_or_else(|| {
            "请输入 HTTPS 工位地址，可指定端口。不要填写路径、用户名或凭据。".into()
        });
    item(65535, 0x82, 0, [9, 5, 282, 29], &title);
    item(
        100,
        0x81,
        WS_BORDER
            | WS_TABSTOP
            | ES_AUTOHSCROLL as u32
            | if password { ES_PASSWORD as u32 } else { 0 },
        [9, 36, 282, 16],
        "",
    );
    if !password {
        item(
            101,
            0x80,
            WS_TABSTOP | BS_AUTOCHECKBOX as u32,
            [9, 57, 280, 14],
            "仅允许经验证的 Tailscale IPv4 直连使用 HTTP",
        );
    }
    item(
        IDOK as u16,
        0x80,
        WS_TABSTOP | BS_DEFPUSHBUTTON as u32,
        [174, 84, 54, 18],
        "确定",
    );
    item(IDCANCEL as u16, 0x80, WS_TABSTOP, [235, 84, 54, 18], "取消");
    let template: Vec<u32> = words
        .chunks(2)
        .map(|x| x[0] as u32 | ((x.get(1).copied().unwrap_or(0) as u32) << 16))
        .collect();
    let mut input = Input {
        text: vec![0; 4098],
        http: false,
    };
    let result = unsafe {
        DialogBoxIndirectParamW(
            std::ptr::null_mut(),
            template.as_ptr().cast(),
            owner as HWND,
            Some(dialog_proc),
            &mut input as *mut _ as isize,
        )
    };
    match result as i32 {
        IDOK => Ok(Some(input)),
        IDCANCEL => Ok(None),
        _ => Err("无法打开工位设置窗口。".into()),
    }
}

enum Selection {
    File(PathBuf),
    Text(Input),
}

#[tauri::command]
pub async fn ntop_configure(
    app: tauri::AppHandle,
    window: tauri::WebviewWindow,
    generation: u32,
    request: Value,
) -> Reply<Value> {
    let s = app.state::<Session>();
    if !study::generation_ok(&s, generation) {
        return Ok(study::fail("stale_generation"));
    }
    if let Err(code) = study::validate(&request, "NtopConfigure") {
        return Ok(study::fail(code));
    }
    let Ok(_dialog) = s.dialog.try_lock() else {
        return Ok(study::fail("busy"));
    };
    let local = request["mode"] == "local";
    let action = request["action"].as_str().unwrap();
    if (local && matches!(action, "set_endpoint" | "credential"))
        || (!local && action.starts_with("choose_"))
    {
        return Ok(study::fail("invalid"));
    }
    let (origin, revision) = {
        let mut w = s.current(generation).await?;
        if !w.supports_ntop() {
            return Ok(study::fail("unsupported"));
        }
        let p = w.ntop.select(local)?;
        if request.get("profile_id").is_some_and(|v| v != &p.id) {
            return Ok(study::fail("build_changed"));
        }
        if action == "inspect" {
            return Ok(p.summary(local));
        }
        if action == "forget" {
            *p = Profile::default();
            return Ok(w.ntop.select(local)?.summary(local));
        }
        if action == "credential" && p.origin.is_none() {
            return Ok(study::fail("untrusted_transport"));
        }
        (p.origin.clone(), p.revision)
    };
    let hwnd = window.hwnd().map_err(|_| "窗口不可用。")?.0 as isize;
    let op = action.to_owned();
    let selection = tauri::async_runtime::spawn_blocking(move || -> Reply<Option<Selection>> {
        if op.starts_with("choose_") {
            Ok(choose_native(hwnd, &op)
                .map_err(|_| "path_denied")?
                .map(Selection::File))
        } else {
            let display = if op == "credential" {
                origin.as_deref()
            } else {
                None
            };
            Ok(prompt(hwnd, display)?.map(Selection::Text))
        }
    })
    .await;
    let selected = match selection {
        Ok(Ok(Some(item))) => item,
        Ok(Ok(None)) => return Ok(study::ok(Value::Null)),
        _ => return Ok(study::fail("path_denied")),
    };
    let mut w = s.current(generation).await?;
    let p = w.ntop.select(local)?;
    if revision != p.revision {
        return Ok(study::fail("build_changed"));
    }
    match selected {
        Selection::File(path) if action == "choose_exe" => {
            if !path
                .file_name()
                .is_some_and(|n| n.eq_ignore_ascii_case("ntopcl.exe"))
            {
                return Ok(study::fail("engine_untrusted"));
            }
            p.exe = Some(path)
        }
        Selection::File(path) => p.templates = Some(path),
        Selection::Text(input) if action == "credential" => {
            if !(8..=4096).contains(&input.text.len())
                || !input.text.iter().all(|c| (33..=126).contains(c))
            {
                return Ok(study::fail("credential_required"));
            }
            p.credential = Secret(input.text.iter().map(|x| *x as u8).collect())
        }
        Selection::Text(input) => {
            let raw = String::from_utf16(&input.text).unwrap_or_default();
            if !endpoint(&raw, input.http) {
                return Ok(study::fail("untrusted_transport"));
            }
            p.origin = Some(raw);
            p.tailscale = input.http;
            p.credential = Secret::default();
        }
    }
    p.bound_request = None;
    p.revision += 1;
    Ok(p.summary(local))
}
impl Profile {
    fn summary(&self, local: bool) -> Value {
        study::ok(
            json!({"profile_id":self.id,"mode":if local{"local"}else{"remote"},
            "label":if local{"本机 nTop"}else if self.tailscale {"远程工位（尾网直连）"}else{"远程工位（HTTPS）"},
            "configured":if local{self.exe.is_some()&&self.templates.is_some()}else{self.origin.is_some()},
            "credential_present":!self.credential.0.is_empty(),"revision":self.revision}),
        )
    }
}

#[cfg(test)]
pub fn fixture_dir() -> Option<PathBuf> {
    let dir = workspace::paths().root.parent()?.join("ntop-fixture");
    dir.join("sitecustomize.py").is_file().then_some(dir)
}
#[cfg(test)]
impl Profiles {
    pub fn mock_profile(&mut self, dir: &std::path::Path, origin: Option<String>) -> String {
        let p = self.select(origin.is_none()).unwrap();
        p.exe = Some(dir.join("ntopcl.exe"));
        p.templates = Some(dir.to_owned());
        p.origin = origin;
        p.credential = Secret(b"Mock+Ntop/Session!94".to_vec());
        p.bound_request = None;
        p.revision += 1;
        p.id.clone()
    }
    pub fn expire_test_token(&mut self) {
        self.remote.credential = Secret(b"expired-session-token".to_vec());
    }
    pub fn test_summary(&self, local: bool) -> Value {
        if local {
            self.local.summary(true)
        } else {
            self.remote.summary(false)
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn endpoint_requires_a_bare_origin_and_explicit_tailnet_http() {
        assert!(endpoint("https://station.example:8443", false));
        assert!(endpoint("http://100.64.0.1:8081", true));
        for raw in [
            "https://x:0",
            "https://x:65536",
            "https://a/x",
            "https://a?secret",
            "https://user@station",
            "https://a\\x",
            "https://a\n",
            "http://100.128.0.1",
            "http://127.0.0.1",
        ] {
            assert!(!endpoint(raw, false) && !endpoint(raw, true));
        }
        assert!(!endpoint("http://100.64.0.1", false));
    }

    #[test]
    fn private_frame_and_credential_follow_the_bound_request() {
        let mut profiles = Profiles::default();
        profiles.remote.origin = Some("https://station".into());
        for code in ["credential_required", "cancel_unknown", "download_pending"] {
            profiles.remote.credential = Secret(b"example-secret".to_vec());
            let mut msg = json!({"request":{"request_id":"current","mode":"remote","origin":"https://other"}});
            assert!(profiles.frame("1", &msg).is_err());
            msg["request"]["origin"] = json!("https://station");
            let mut frame = profiles.frame("2", &msg).unwrap();
            assert!(!msg.to_string().contains("example-secret"));
            assert!(!profiles
                .remote
                .summary(false)
                .to_string()
                .contains("example-secret"));
            assert!(std::str::from_utf8(&frame.0)
                .unwrap()
                .contains("example-secret"));
            frame.clear_private();
            assert!(frame.0.is_empty());
            let mut result = json!({"job":{"request_id":"old"},"error":{"code":code}});
            profiles.observe_reply("study.lookup", &result);
            assert!(!profiles.remote.credential.0.is_empty());
            result["job"]["request_id"] = json!("current");
            profiles.observe_reply("study.status", &result);
            assert!(profiles.remote.credential.0.is_empty());
        }
    }
}
