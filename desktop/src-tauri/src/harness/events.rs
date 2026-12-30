//! The file hash covers the compact JSON event in declaration order.
use crate::engine::Reply;
use serde::{Deserialize, Serialize};
use windows_sys::Win32::Security::Cryptography::{BCryptHash, BCRYPT_SHA256_ALG_HANDLE};

#[derive(Serialize, Deserialize, PartialEq, Eq, Clone, Copy)]
#[serde(rename_all = "snake_case")]
pub enum Kind {
    Created,
    Hidden,
    Restored,
    User,
    Assistant,
    Proposal,
    Approved,
    Tool,
    Evidence,
    Figure,
    Binding,
    Compaction,
    Sweep,
    Error,
    Cancelled,
    Title,
    StudyEvidence,
    QcEvidence,
    StudyProposal,
    StudyApproved,
    StudyBinding,
    CompactionV2,
}

#[derive(Clone, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Event {
    pub schema_version: u32,
    pub thread_id: String,
    pub seq: u64,
    pub utc_ms: u64,
    pub kind: Kind,
    pub prev_hash: String,
    // Keep nested numbers in their original Rust encoding for the Python projection.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub payload: Option<String>,
}
#[derive(Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Record {
    pub event: Event,
    pub hash: String,
}
impl Event {
    pub fn digest(&self) -> Reply<String> {
        let bytes = serde_json::to_vec(self).map_err(|_| "无法编码报告事件")?;
        Ok(sha256(&bytes)?.iter().map(|b| format!("{b:02x}")).collect())
    }
}
pub fn sha256(bytes: &[u8]) -> Reply<[u8; 32]> {
    let mut hash = [0; 32];
    if unsafe {
        BCryptHash(
            BCRYPT_SHA256_ALG_HANDLE,
            std::ptr::null(),
            0,
            bytes.as_ptr(),
            bytes.len() as u32,
            hash.as_mut_ptr(),
            32,
        )
    } < 0
    {
        return Err("无法校验报告事件".into());
    }
    Ok(hash)
}
