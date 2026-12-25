pub mod capture;
pub mod ducking;
pub mod end_of_turn;
pub mod manager;
pub mod sentence_buffer;
pub mod sfx;
pub mod stt;
pub mod tts;

use serde::{Deserialize, Serialize};

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct TranscriptResult {
    pub text: String,
    pub engine: String,
    pub language: String,
    pub duration_ms: u64,
}
