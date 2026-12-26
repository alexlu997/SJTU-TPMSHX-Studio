use super::profile::Service;

pub fn applies(s: &Service) -> bool {
    s.provider_id == "deepseek" || s.model.to_ascii_lowercase().starts_with("deepseek")
}
