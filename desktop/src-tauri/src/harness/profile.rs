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
    pub model: String,
    pub base: String,
    pub trusted: bool,
    pub proxy: Proxy,
    pub proxy_address: String,
}
impl Config {
    pub fn normalize(mut self) -> Reply<Self> {
        let raw = self.base.trim_end_matches('/');
        if raw.len() > 256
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
            || host.ends_with('.')
            || host.ends_with(".localhost")
            || host.ends_with(".local")
            || u.port() == Some(0)
        {
            return Err(INVALID.into());
        }
        self.base = u.as_str().trim_end_matches('/').into();
        if self.model.is_empty()
            || self.model.len() > 96
            || self.model.starts_with("sk-")
            || !self
                .model
                .bytes()
                .all(|v| v.is_ascii_alphanumeric() || b"-_./:".contains(&v))
        {
            return Err(INVALID.into());
        }
        let allowed = match self.provider {
            Provider::Openai => {
                self.base == "https://api.openai.com/v1"
                    && matches!(self.model.as_str(), "gpt-4o" | "gpt-4o-mini")
            }
            Provider::Deepseek => {
                self.base == "https://api.deepseek.com"
                    && matches!(self.model.as_str(), "deepseek-chat" | "deepseek-reasoner")
            }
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
            "tm1.key/1",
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
impl Profiles {
    pub fn load(root: &Path) -> Reply<Self> {
        let Some(bytes) = read_optional(&root.join("harness"), "profiles.json")? else {
            return Ok(Self::default());
        };
        let state: Self = serde_json::from_slice(&bytes).map_err(|_| IO)?;
        if state.profiles.len() > 3
            || !state
                .profiles
                .iter()
                .any(|p| Some(p.config.provider) == state.active)
        {
            return Err(IO.into());
        }
        for (i, p) in state.profiles.iter().enumerate() {
            if p.config.clone().normalize()? != p.config
                || p.credential_id.as_ref().is_some_and(|id| !valid_id(id))
                || state.profiles[..i].iter().any(|q| {
                    q.config.provider == p.config.provider
                        || p.credential_id.is_some() && p.credential_id == q.credential_id
                })
            {
                return Err(IO.into());
            }
        }
        Ok(state)
    }
    pub fn view(&self, root: &Path) -> Reply<serde_json::Value> {
        let mut view = serde_json::to_value(self).map_err(|_| IO)?;
        for (i, p) in self.profiles.iter().enumerate() {
            if let Some(id) = &p.credential_id {
                view["profiles"][i]["mask"] = match vault::unlock(root, &p.config, id) {
                    Ok(key) => serde_json::json!(key.mask()),
                    Err(_) => serde_json::Value::Null,
                };
            }
        }
        Ok(view)
    }
    pub fn update(
        &mut self,
        root: &Path,
        config: Config,
        key: Option<vault::Secret>,
        delete: bool,
    ) -> Reply<()> {
        let config = config.normalize()?;
        let provider = config.provider;
        let old = self.profiles.iter().find(|p| p.config.provider == provider);
        let previous = old.and_then(|p| p.credential_id.clone());
        if old.is_some_and(|p| p.config.base != config.base) && previous.is_some() && key.is_none()
        {
            return Err("服务地址已更改，请为新地址单独录入密钥".into());
        }
        let id = if let Some(key) = key {
            for p in &self.profiles {
                if p.config.base != config.base || p.config.provider != provider {
                    if let Some(id) = &p.credential_id {
                        if vault::unlock(root, &p.config, id).is_ok_and(|stored| stored == key) {
                            return Err("请为不同服务地址录入独立密钥".into());
                        }
                    }
                }
            }
            Some(vault::store(root, &config, key)?)
        } else if delete {
            None
        } else {
            previous.clone()
        };
        self.profiles.retain(|p| p.config.provider != provider);
        self.profiles.push(Profile {
            config,
            credential_id: id.clone(),
        });
        self.active = Some(provider);
        publish(
            &root.join("harness"),
            "profiles.json",
            &serde_json::to_vec(self).map_err(|_| IO)?,
            true,
        )?;
        if let Some(old) = previous.filter(|p| Some(p) != id.as_ref()) {
            let dir = root.join("secrets");
            let _pin = directory(&dir)?;
            let name = format!("{old}.dpapi");
            if read_optional(&dir, &name)?.is_some() {
                super::recycle(&dir.join(name)).map_err(|_| "设置已保存，旧密文未能移入回收站")?;
            }
        }
        Ok(())
    }
}
#[cfg(test)]
pub fn mock(base: &str) -> Config {
    Config {
        provider: Provider::Custom,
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
