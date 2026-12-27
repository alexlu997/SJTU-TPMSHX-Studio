use super::{publish, read_optional, valid_id, vault, IO};
use crate::{engine::Reply, workspace::directory};
use serde::{Deserialize, Serialize};
use std::path::Path;
use tauri::Url;

const INVALID: &str = "请检查模型、可信 HTTPS 服务地址和代理设置";
#[derive(Clone, Serialize, Deserialize, PartialEq, Eq, Copy)]
#[serde(rename_all = "snake_case")]
pub enum Provider {
    Openai,
    Deepseek,
    Custom,
}
#[derive(Clone, Serialize, Deserialize, PartialEq, Eq)]
#[serde(rename_all = "snake_case")]
pub enum Proxy {
    SystemAuto,
    ExplicitHttps,
    Direct,
}
#[derive(Clone, Serialize, Deserialize, PartialEq, Eq)]
#[serde(deny_unknown_fields)]
pub struct Config {
    pub provider: Provider,
    #[serde(skip)]
    scope: String,
    pub model: String,
    pub base: String,
    pub trusted: bool,
    pub proxy: Proxy,
    pub proxy_address: String,
}
impl Config {
    pub fn normalize(mut self) -> Reply<Self> {
        let raw = self.base.trim_end_matches('/');
        if self.base.len() > 256
            || self.base.ends_with("//")
            || raw.len() > 256
            || !raw.starts_with("https://")
            || !raw.is_ascii()
            || raw
                .bytes()
                .any(|c| !c.is_ascii_alphanumeric() && !b":/-._".contains(&c))
            || raw[8..]
                .split('/')
                .any(|part| matches!(part, "." | ".." | ""))
        {
            return Err(INVALID.into());
        }
        let u = Url::parse(raw).map_err(|_| INVALID)?;
        let host = u.domain().ok_or(INVALID)?;
        if !host.contains('.')
            || host.len() > 253
            || host.split('.').any(|s| {
                s.is_empty()
                    || s.len() > 63
                    || s.starts_with('-')
                    || s.ends_with('-')
                    || !s.bytes().all(|c| c.is_ascii_alphanumeric() || c == b'-')
            })
            || raw[8..].split('/').next().is_some_and(|v| v.ends_with(':'))
            || host.ends_with(".localhost")
            || host.ends_with(".local")
            || u.port() == Some(0)
        {
            return Err(INVALID.into());
        }
        self.base = u.as_str().trim_end_matches('/').into();
        if !valid_model(&self.model) || self.base.to_ascii_lowercase().contains("sk-") {
            return Err(INVALID.into());
        }
        let allowed = match self.provider {
            Provider::Openai => self.base == "https://api.openai.com/v1",
            Provider::Deepseek => self.base == "https://api.deepseek.com",
            Provider::Custom => {
                self.trusted && !matches!(host, "api.openai.com" | "api.deepseek.com")
            }
        };
        if !allowed {
            return Err(INVALID.into());
        }
        if self.proxy == Proxy::ExplicitHttps {
            let (name, port) = self.proxy_address.rsplit_once(':').ok_or(INVALID)?;
            if name.is_empty()
                || name.len() > 253
                || !name
                    .bytes()
                    .all(|c| c.is_ascii_alphanumeric() || b"._-".contains(&c))
                || !port.bytes().all(|c| c.is_ascii_digit())
                || port.parse::<u16>().unwrap_or(0) == 0
            {
                return Err(INVALID.into());
            }
        } else if !self.proxy_address.is_empty() {
            return Err(INVALID.into());
        }
        Ok(self)
    }
    pub fn entropy(&self, id: &str) -> Reply<Vec<u8>> {
        let u = Url::parse(&self.base).map_err(|_| INVALID)?;
        serde_json::to_vec(&(
            if self.scope.is_empty() {
                "tm1.key/1"
            } else {
                &self.scope
            },
            self.provider,
            u.host_str(),
            u.port_or_known_default(),
            u.path(),
            id,
        ))
        .map_err(|_| IO.into())
    }
}
#[derive(Clone, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Profile {
    pub config: Config,
    pub credential_id: Option<String>,
}
#[derive(Serialize, Deserialize, Default)]
#[serde(deny_unknown_fields)]
pub struct Profiles {
    pub active: Option<Provider>,
    pub profiles: Vec<Profile>,
}
#[cfg(test)]
pub fn mock(base: &str) -> Config {
    Config {
        provider: Provider::Custom,
        scope: String::new(),
        base: base.into(),
        model: "fake".into(),
        trusted: true,
        proxy: Proxy::SystemAuto,
        proxy_address: String::new(),
    }
}
#[cfg(test)]
#[test]
fn endpoint_policy() {
    for base in [
        "http://m.test",
        "https://u:p@m.test",
        "https://m.test/../x",
        "https://a..test",
        "https://m.test:",
        "https://bad-.test",
        "https://m.test:0",
        "https://127.0.0.1/v1",
        "https://m.test/v1?key=no",
        "https://api.openai.com/v1",
    ] {
        assert!(mock(base).normalize().is_err())
    }
    let mut proxy = mock("https://m.test/v1");
    proxy.proxy = Proxy::ExplicitHttps;
    for bad in [
        "",
        "user:pass@proxy:3128",
        "proxy:65536",
        "proxy:0",
        "proxy/other:8080",
    ] {
        proxy.proxy_address = bad.into();
        assert!(proxy.clone().normalize().is_err());
    }
    proxy.proxy_address = "127.0.0.1:7890".into();
    assert!(proxy.normalize().is_ok());
    let mut c = mock("https://M.test:443/v1/");
    assert_eq!(c.clone().normalize().unwrap().base, "https://m.test/v1");
    c.trusted = false;
    assert!(c.normalize().is_err());
}

use serde_json::{json, Value};
pub fn valid_model(s: &str) -> bool {
    !s.is_empty()
        && s.len() <= 128
        && !s.to_ascii_lowercase().contains("sk-")
        && s.as_bytes()[0].is_ascii_alphanumeric()
        && s.bytes()
            .all(|v| v.is_ascii_alphanumeric() || b"-_./:".contains(&v))
        && !s.split('/').any(|v| matches!(v, "." | ".." | ""))
}
fn label(s: &str) -> bool {
    !s.trim().is_empty()
        && s.len() <= 128
        && !s.chars().any(char::is_control)
        && !s.contains(['\\', '/'])
        && !s.to_ascii_lowercase().contains("sk-")
}
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum Protocol {
    OpenaiChatCompletions,
    OpenaiResponses,
}
pub fn valid_reasoning_effort(s: &str) -> bool {
    matches!(
        s,
        "none" | "minimal" | "low" | "medium" | "high" | "xhigh" | "max"
    )
}
#[derive(Clone, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Model {
    pub id: String,
    pub display_name: String,
    pub reasoning: bool,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub reasoning_effort: Option<String>,
}
impl Model {
    fn default_for(id: &str) -> Self {
        Self {
            id: id.into(),
            display_name: id.into(),
            reasoning: id == "deepseek-reasoner",
            reasoning_effort: None,
        }
    }
}
#[derive(Clone, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Service {
    pub provider_id: String,
    pub display_name: String,
    pub protocol: Protocol,
    pub base_url: String,
    pub trusted: bool,
    pub proxy: Proxy,
    pub proxy_address: String,
    pub models: Vec<Model>,
    pub model: String,
}
fn builtin_reasoning(provider_id: &str, model_id: &str) -> bool {
    model_id == "deepseek-reasoner"
        || (provider_id == "openai" && model_id.to_ascii_lowercase().starts_with("gpt-6.3-astra"))
}
impl Service {
    pub fn config(&self) -> Reply<Config> {
        let id = self.provider_id.as_str();
        let provider = match id {
            "openai" => Provider::Openai,
            "deepseek" if self.protocol == Protocol::OpenaiChatCompletions => Provider::Deepseek,
            "custom" => Provider::Custom,
            _ if valid_id(id) => Provider::Custom,
            _ => return Err(INVALID.into()),
        };
        if !label(&self.display_name)
            || self.models.len() > 128
            || !(self.models.is_empty() && self.model.is_empty()
                || self.models.iter().any(|v| v.id == self.model))
            || self.models.iter().enumerate().any(|(i, v)| {
                !valid_model(&v.id)
                    || (!label(&v.display_name) && v.id != v.display_name)
                    || v.reasoning_effort
                        .as_deref()
                        .is_some_and(|e| !valid_reasoning_effort(e))
                    || self.models[..i].iter().any(|p| p.id == v.id)
            })
        {
            return Err(INVALID.into());
        }
        Config {
            provider,
            scope: if valid_id(id) {
                format!("tm1.key/2/{id}")
            } else {
                String::new()
            },
            base: self.base_url.clone(),
            model: if self.models.is_empty() {
                "unselected".into()
            } else {
                self.model.clone()
            },
            proxy: self.proxy.clone(),
            proxy_address: self.proxy_address.clone(),
            trusted: self.trusted,
        }
        .normalize()
    }
    pub fn reasoning(&self) -> bool {
        builtin_reasoning(&self.provider_id, &self.model)
            || self
                .models
                .iter()
                .any(|v| v.id == self.model && v.reasoning)
    }
    pub fn reasoning_effort(&self) -> Option<&str> {
        if !self.reasoning() {
            return None;
        }
        self.models
            .iter()
            .find(|v| v.id == self.model)
            .and_then(|v| v.reasoning_effort.as_deref())
    }
    fn tool_block(&self) -> Option<(&'static str, &'static str)> {
        if self.model.is_empty() {
            return Some(("请先选择模型", "在「模型与密钥」中添加或选择模型"));
        }
        if super::deepseek::applies(self) && self.reasoning() {
            return Some((
                "请切换到 DeepSeek 非思考模式。当前模式要求跨轮传递私有推理。",
                "选择非思考模型",
            ));
        }
        if self.provider_id == "openai" && self.protocol == Protocol::OpenaiChatCompletions {
            let lower = self.model.to_ascii_lowercase();
            if lower.starts_with("gpt-6.3-astra") {
                return Some(("GPT-6.3 Astra 工具调用需使用 OpenAI Responses 协议，请在「模型与密钥」中切换 API 协议",
                    "改用 OpenAI Responses 协议"));
            }
            if self.reasoning_effort() == Some("max") {
                return Some(("OpenAI 的 max 思考强度需使用 OpenAI Responses 协议，请在「模型与密钥」中切换 API 协议",
                    "改用 OpenAI Responses 协议或降低思考强度"));
            }
        }
        None
    }
    pub fn check_turn_protocol(&self) -> Reply<()> {
        match self.tool_block() {
            Some((reason, _)) => Err(reason.into()),
            None => Ok(()),
        }
    }
}
#[derive(Clone, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Entry {
    pub service: Service,
    pub credential_id: Option<String>,
}
impl Entry {
    pub fn unlock(&self, root: &Path) -> Reply<vault::Secret> {
        vault::unlock(
            root,
            &self.service.config()?,
            self.credential_id.as_deref().ok_or("请先录入密钥")?,
        )
    }
}
#[derive(Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Settings {
    version: u8,
    pub active: String,
    pub services: Vec<Entry>,
}
fn legacy_id(p: Provider) -> &'static str {
    match p {
        Provider::Openai => "openai",
        Provider::Deepseek => "deepseek",
        Provider::Custom => "custom",
    }
}
fn defaults_with(openai_protocol: Protocol) -> Settings {
    let mut services = Vec::new();
    for (id, title, url, protocol) in [
        (
            "openai",
            "OpenAI",
            "https://api.openai.com/v1",
            openai_protocol,
        ),
        (
            "deepseek",
            "DeepSeek",
            "https://api.deepseek.com",
            Protocol::OpenaiChatCompletions,
        ),
    ] {
        services.push(Entry {
            credential_id: None,
            service: Service {
                provider_id: id.into(),
                display_name: title.into(),
                base_url: url.into(),
                trusted: true,
                proxy: Proxy::SystemAuto,
                proxy_address: String::new(),
                protocol,
                model: String::new(),
                models: Vec::new(),
            },
        });
    }
    Settings {
        version: 2,
        active: "openai".into(),
        services,
    }
}
fn defaults() -> Settings {
    defaults_with(Protocol::OpenaiResponses)
}
fn legacy_defaults() -> Settings {
    defaults_with(Protocol::OpenaiChatCompletions)
}
impl Settings {
    pub fn find(&self, id: &str) -> Reply<&Entry> {
        self.services
            .iter()
            .find(|p| p.service.provider_id == id)
            .ok_or_else(|| INVALID.into())
    }
    fn migrate(&mut self, c: Config, credential_id: Option<String>) -> Reply<()> {
        let id = legacy_id(c.provider);
        let mut s = self
            .find(id)
            .map(|p| p.service.clone())
            .unwrap_or_else(|_| self.services[0].service.clone());
        if id == "custom" && self.find(id).is_err() {
            s.protocol = Protocol::OpenaiChatCompletions;
            s.models.clear();
            s.display_name = "自定义兼容服务".into();
        }
        s.provider_id = id.into();
        s.proxy = c.proxy;
        s.proxy_address = c.proxy_address;
        s.trusted = c.trusted;
        s.base_url = c.base;
        s.model = c.model;
        if !s.models.iter().any(|v| v.id == s.model) {
            s.models.push(Model::default_for(&s.model))
        }
        self.services.retain(|v| v.service.provider_id != id);
        self.services.push(Entry {
            service: s,
            credential_id,
        });
        Ok(())
    }
    fn validate(&self) -> Reply<()> {
        if self.version != 2 || self.services.len() > 32 {
            return Err(IO.into());
        }
        self.find("openai")?;
        self.find("deepseek")?;
        self.find(&self.active)?;
        for (i, p) in self.services.iter().enumerate() {
            if p.service.config()?.base != p.service.base_url
                || p.credential_id.as_ref().is_some_and(|s| !valid_id(s))
                || self.services[..i].iter().any(|q| {
                    q.service.provider_id == p.service.provider_id
                        || p.credential_id.is_some() && p.credential_id == q.credential_id
                })
            {
                return Err(IO.into());
            }
        }
        Ok(())
    }
    pub fn load(root: &Path) -> Reply<Self> {
        let Some(bytes) = read_optional(&root.join("harness"), "profiles.json")? else {
            return Ok(defaults());
        };
        let state = if let Ok(old) = serde_json::from_slice::<Profiles>(&bytes) {
            let mut state = legacy_defaults();
            let mut seen = Vec::new();
            for p in old.profiles {
                if seen.contains(&p.config.provider) {
                    return Err(IO.into());
                }
                seen.push(p.config.provider);
                state.migrate(p.config, p.credential_id)?;
            }
            let active = old.active.ok_or(IO)?;
            if !seen.contains(&active) {
                return Err(IO.into());
            }
            state.active = legacy_id(active).into();
            state
        } else {
            serde_json::from_slice::<Self>(&bytes).map_err(|_| IO)?
        };
        state.validate()?;
        Ok(state)
    }
    pub fn view(&self, root: &Path) -> Reply<Value> {
        let mut v = json!(self);
        v["tool_capability"] = match self.find(&self.active)?.service.tool_block() {
            Some((reason, hint)) => json!({"allowed":false,"reason":reason,"fix_hint":hint}),
            None => json!({"allowed":true}),
        };
        for (i, p) in self.services.iter().enumerate() {
            let mask = p.unlock(root).ok().map(|k| k.mask());
            v["services"][i]["health"] = json!(if p.credential_id.is_none() {
                "missing"
            } else if mask.is_some() {
                "ok"
            } else {
                "damaged"
            });
            v["services"][i]["mask"] = json!(mask);
        }
        Ok(v)
    }
    pub fn legacy_view(&self, root: &Path) -> Reply<Value> {
        let mut profiles = vec![];
        for p in &self.services {
            if valid_id(&p.service.provider_id) {
                continue;
            }
            profiles.push(json!({"config":p.service.config()?,"credential_id":p.credential_id,"mask":p.unlock(root).ok().map(|k|k.mask())}));
        }
        Ok(
            json!({"profiles":profiles,"active":if valid_id(&self.active){"openai"}else{&self.active}}),
        )
    }
    pub fn legacy_update(
        &mut self,
        root: &Path,
        c: Config,
        key: Option<vault::Secret>,
        delete: bool,
    ) -> Reply<()> {
        let mut next = Self {
            version: 2,
            active: self.active.clone(),
            services: self.services.clone(),
        };
        next.migrate(c, None)?;
        self.update(root, next.services.pop().ok_or(IO)?.service, key, delete)
    }
    pub fn remove(&mut self, root: &Path, id: &str) -> Reply<()> {
        if matches!(id, "openai" | "deepseek") {
            return Err(INVALID.into());
        }
        let old = self.find(id)?.credential_id.clone();
        self.services.retain(|p| p.service.provider_id != id);
        if self.active == id {
            self.active = "openai".into()
        }
        self.save(root, old)
    }
    pub fn update(
        &mut self,
        root: &Path,
        mut s: Service,
        key: Option<vault::Secret>,
        delete: bool,
    ) -> Reply<()> {
        let c = s.config()?;
        s.base_url = c.base.clone();
        let old = self.find(&s.provider_id).ok();
        let previous = old.and_then(|p| p.credential_id.clone());
        if delete && key.is_some() {
            return Err(INVALID.into());
        }
        if !delete
            && key.is_none()
            && previous.is_some()
            && old.is_some_and(|p| p.service.base_url != c.base)
        {
            return Err("服务地址已更改，请为新地址单独录入密钥".into());
        }
        let bytes = serde_json::to_vec(&s).map_err(|_| IO)?;
        if key.as_ref().is_some_and(|k| k.contains_in(&bytes)) {
            return Err(INVALID.into());
        }
        for p in self.services.iter().filter(|p| p.credential_id.is_some()) {
            if let Ok(stored) = p.unlock(root) {
                if stored.contains_in(&bytes) {
                    return Err(INVALID.into());
                }
                if key.as_ref() == Some(&stored)
                    && (p.service.provider_id != s.provider_id || p.service.base_url != c.base)
                {
                    return Err("请为不同服务地址录入独立密钥".into());
                }
            }
        }
        self.services
            .retain(|p| p.service.provider_id != s.provider_id);
        if !delete {
            self.active = s.provider_id.clone();
        }
        self.services.push(Entry {
            service: s,
            credential_id: if delete { None } else { previous.clone() },
        });
        self.validate()?;
        if serde_json::to_vec(self).map_err(|_| IO)?.len() > 65400 {
            return Err("模型设置过大".into());
        }
        let replace = delete || key.is_some();
        if let Some(k) = key {
            self.services.last_mut().ok_or(IO)?.credential_id = Some(vault::store(root, &c, k)?);
        }
        self.save(root, previous.filter(|_| replace))
    }
    fn save(&self, root: &Path, old: Option<String>) -> Reply<()> {
        self.validate()?;
        publish(
            &root.join("harness"),
            "profiles.json",
            &serde_json::to_vec(self).map_err(|_| IO)?,
            true,
        )?;
        if let Some(id) = old {
            let dir = root.join("secrets");
            let _pin = directory(&dir)?;
            let name = format!("{id}.dpapi");
            if read_optional(&dir, &name)?.is_some() {
                super::recycle(&dir.join(name)).map_err(|_| "设置已保存，旧密文未能移入回收站")?
            }
        }
        Ok(())
    }
}
