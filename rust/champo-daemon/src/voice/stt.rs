//! Speech-to-text engines: local `whisper-cli` + Groq `whisper-large-v3-turbo` HTTP multipart.

use crate::secrets::SecretStore;
use crate::tools::runner::{run_exec, which};
use crate::voice::TranscriptResult;
use champo_proto::{now_ms, ChampoError, ErrorCode, SttMode};
use regex::Regex;
use reqwest::{multipart, Client};
use serde_json::Value;
use std::collections::BTreeMap;
use std::fs;
use std::path::PathBuf;
use std::sync::atomic::{AtomicI64, Ordering};
use std::sync::OnceLock;
use std::time::{Duration, Instant};

const GROQ_STT_URL: &str = "https://api.groq.com/openai/v1/audio/transcriptions";
const GROQ_STT_MODEL: &str = "whisper-large-v3-turbo";
const GROQ_TAGLISH_PROMPT: &str = "English and Tagalog/Taglish desktop commands for Champo.";

const BOILERPLATE: &[&str] = &[
    "",
    "thank you",
    "thank you for watching",
    "thanks for watching",
    "subtitles by amara.org",
    "subtitles by the amara.org community",
    "you",
    "[blank_audio]",
    "(blank audio)",
    "[silence]",
    "(silence)",
    "[music]",
    "(music)",
    "[inaudible]",
];

/// Reject non-Latin Whisper hallucinations (Cyrillic/CJK/Arabic) and silence boilerplate.
/// Drops the entire transcript when >30% of alphabetic characters are non-Latin;
/// below that threshold, strips isolated stray non-Latin characters cleanly.
pub fn sanitize_transcript(text: &str) -> String {
    static NON_LATIN_RE: OnceLock<Regex> = OnceLock::new();
    static WS_RE: OnceLock<Regex> = OnceLock::new();
    let re = NON_LATIN_RE.get_or_init(|| {
        Regex::new(r"[\u{0400}-\u{052F}\u{0600}-\u{06FF}\u{3040}-\u{30FF}\u{4E00}-\u{9FFF}\u{AC00}-\u{D7AF}]").unwrap()
    });
    let ws_re = WS_RE.get_or_init(|| Regex::new(r"\s{2,}").unwrap());
    let trimmed = text.trim();
    if trimmed.is_empty() {
        return String::new();
    }

    let non_latin_count = re.find_iter(trimmed).count();
    let cleaned_owned: String;
    let cleaned: &str = if non_latin_count > 0 {
        let alpha_count = trimmed.chars().filter(|c| c.is_alphabetic()).count().max(1);
        if (non_latin_count as f32) / (alpha_count as f32) > 0.30 {
            return String::new();
        }
        let stripped = re.replace_all(trimmed, "");
        cleaned_owned = ws_re.replace_all(stripped.trim(), " ").into_owned();
        &cleaned_owned
    } else {
        trimmed
    };

    if cleaned.is_empty() {
        return String::new();
    }
    let lowered = cleaned
        .to_ascii_lowercase()
        .trim_end_matches(['.', '!', '?', ' '])
        .to_string();
    if BOILERPLATE.contains(&lowered.as_str()) {
        return String::new();
    }
    cleaned.to_string()
}

pub struct SttManager {
    whisper_binary: String,
    whisper_model_path: Option<PathBuf>,
    secrets: SecretStore,
    client: Client,
    groq_cooldown_until_ms: AtomicI64,
    groq_remaining_requests: AtomicI64,
}

const GROQ_PARTIAL_MIN_REMAINING: i64 = 15;

impl SttManager {
    pub fn new(
        whisper_binary: String,
        whisper_model_path: Option<PathBuf>,
        secrets: SecretStore,
    ) -> Self {
        let client = Client::builder()
            .timeout(Duration::from_secs(20))
            .build()
            .expect("failed to build STT reqwest client");
        Self {
            whisper_binary,
            whisper_model_path,
            secrets,
            client,
            groq_cooldown_until_ms: AtomicI64::new(0),
            groq_remaining_requests: AtomicI64::new(-1),
        }
    }

    /// True when STT will hit cloud Groq Whisper rather than local `whisper-cli`.
    pub fn is_cloud_only(&self, mode: SttMode) -> bool {
        match mode {
            SttMode::Groq => true,
            SttMode::Local => false,
            SttMode::Auto => !self.local_available(),
        }
    }

    /// Suppress non-essential live partials when Groq STT is rate-limited or running
    /// low on daily quota so remaining requests are preserved for final turn STT.
    pub fn should_suppress_cloud_partials(&self, mode: SttMode) -> bool {
        if !self.is_cloud_only(mode) {
            return false;
        }
        if now_ms() < self.groq_cooldown_until_ms.load(Ordering::SeqCst) {
            return true;
        }
        let rem = self.groq_remaining_requests.load(Ordering::SeqCst);
        (0..=GROQ_PARTIAL_MIN_REMAINING).contains(&rem)
    }

    /// Final turn transcription: retries once after a short `Retry-After` (<= 4s) on Groq 429.
    pub async fn transcribe_final(
        &self,
        wav_bytes: &[u8],
        mode: SttMode,
    ) -> Result<TranscriptResult, ChampoError> {
        match self.transcribe(wav_bytes, mode).await {
            Ok(res) => Ok(res),
            Err(err) if err.code == ErrorCode::RateLimit => {
                let wait_ms = self
                    .groq_cooldown_until_ms
                    .load(Ordering::SeqCst)
                    .saturating_sub(now_ms());
                if wait_ms > 0 && wait_ms <= 4_000 {
                    tokio::time::sleep(Duration::from_millis(wait_ms as u64)).await;
                    self.transcribe(wav_bytes, mode).await
                } else {
                    Err(err)
                }
            }
            Err(err) => Err(err),
        }
    }

    pub fn local_available(&self) -> bool {
        let Some(ref model) = self.whisper_model_path else {
            return false;
        };
        if !model.is_file() {
            return false;
        }
        which(&self.whisper_binary).is_some()
            || which("whisper-cli").is_some()
            || which("whisper-cpp").is_some()
    }

    pub async fn groq_available(&self) -> bool {
        self.secrets.has_key("groq").await
    }

    pub async fn engines_status(&self) -> BTreeMap<String, bool> {
        let mut map = BTreeMap::new();
        map.insert("local".to_string(), self.local_available());
        map.insert("groq".to_string(), self.groq_available().await);
        map
    }

    pub async fn transcribe(
        &self,
        wav_bytes: &[u8],
        mode: SttMode,
    ) -> Result<TranscriptResult, ChampoError> {
        match mode {
            SttMode::Local => self.transcribe_local(wav_bytes).await,
            SttMode::Groq => self.transcribe_groq(wav_bytes).await,
            SttMode::Auto => {
                let mut local_err: Option<ChampoError> = None;
                if self.local_available() {
                    match self.transcribe_local(wav_bytes).await {
                        Ok(res) => return Ok(res),
                        Err(err) => local_err = Some(err),
                    }
                }
                match self.transcribe_groq(wav_bytes).await {
                    Ok(res) => Ok(res),
                    Err(groq_err) => {
                        if let Some(le) = local_err {
                            Err(ChampoError::new(
                                groq_err.code,
                                format!("Local STT failed ({}); Groq fallback failed: {}", le.message, groq_err.message),
                            ))
                        } else {
                            Err(groq_err)
                        }
                    }
                }
            }
        }
    }

    async fn transcribe_local(&self, wav_bytes: &[u8]) -> Result<TranscriptResult, ChampoError> {
        let bin = which(&self.whisper_binary)
            .or_else(|| which("whisper-cli"))
            .or_else(|| which("whisper-cpp"))
            .ok_or_else(|| ChampoError::not_found("whisper-cli binary not found."))?;
        let model = self
            .whisper_model_path
            .as_ref()
            .filter(|p| p.is_file())
            .ok_or_else(|| ChampoError::not_found("Local whisper model not configured."))?;

        let base_dir = std::env::var_os("XDG_RUNTIME_DIR")
            .map(PathBuf::from)
            .filter(|p| p.is_dir())
            .unwrap_or_else(std::env::temp_dir);
        let tmp = base_dir.join(format!(
            "champo_stt_{}.wav",
            uuid::Uuid::new_v4().simple()
        ));
        struct TempFileGuard(PathBuf);
        impl Drop for TempFileGuard {
            fn drop(&mut self) {
                let _ = fs::remove_file(&self.0);
            }
        }
        let _tmp_guard = {
            use std::io::Write;
            use std::os::unix::fs::OpenOptionsExt;
            let mut f = fs::OpenOptions::new()
                .write(true)
                .create_new(true)
                .mode(0o600)
                .open(&tmp)
                .map_err(|e| ChampoError::unknown(format!("Failed creating temp wav: {e}")))?;
            let guard = TempFileGuard(tmp.clone());
            f.write_all(wav_bytes)
                .map_err(|e| ChampoError::unknown(format!("Failed writing temp wav: {e}")))?;
            guard
        };

        let t0 = Instant::now();
        let bin_s = bin.to_string_lossy().into_owned();
        let model_s = model.to_string_lossy().into_owned();
        let tmp_s = tmp.to_string_lossy().into_owned();
        let res = run_exec(
            &[
                &bin_s,
                "-m",
                &model_s,
                "-l",
                "auto",
                "-f",
                &tmp_s,
                "--no-timestamps",
                "-nt",
            ],
            None,
            30.0,
        )
        .await;
        drop(_tmp_guard);

        let cmd_out = res.map_err(|e| ChampoError::new(ErrorCode::Timeout, e))?;
        if cmd_out.returncode != 0 {
            return Err(ChampoError::unknown(format!(
                "whisper-cli failed: {}",
                cmd_out.stderr.trim()
            )));
        }
        Ok(TranscriptResult {
            text: sanitize_transcript(&cmd_out.stdout),
            engine: "whisper.cpp".to_string(),
            language: "en".to_string(),
            duration_ms: t0.elapsed().as_millis() as u64,
        })
    }

    async fn transcribe_groq(&self, wav_bytes: &[u8]) -> Result<TranscriptResult, ChampoError> {
        let api_key = self.secrets.get_key("groq").await.ok_or_else(|| {
            ChampoError::new(
                ErrorCode::Auth,
                "Missing Groq API key for speech transcription.",
            )
        })?;

        let t0 = Instant::now();
        let file_part = multipart::Part::bytes(wav_bytes.to_vec())
            .file_name("audio.wav")
            .mime_str("audio/wav")
            .map_err(|e| ChampoError::unknown(e.to_string()))?;

        let form = multipart::Form::new()
            .part("file", file_part)
            .text("model", GROQ_STT_MODEL)
            .text("prompt", GROQ_TAGLISH_PROMPT)
            .text("response_format", "verbose_json");

        let resp = self
            .client
            .post(GROQ_STT_URL)
            .bearer_auth(api_key)
            .multipart(form)
            .send()
            .await
            .map_err(|e| ChampoError::new(ErrorCode::Network, format!("Groq STT failed: {e}")))?;

        if let Some(rem) = resp
            .headers()
            .get("x-ratelimit-remaining-requests")
            .and_then(|v| v.to_str().ok())
            .and_then(|s| s.trim().parse::<i64>().ok())
        {
            self.groq_remaining_requests.store(rem, Ordering::SeqCst);
        }

        if !resp.status().is_success() {
            let status = resp.status();
            let retry_after_sec = resp
                .headers()
                .get("retry-after")
                .and_then(|v| v.to_str().ok())
                .and_then(|s| s.trim().parse::<f64>().ok());
            if status.as_u16() == 429 {
                let wait_ms = (retry_after_sec.unwrap_or(20.0).clamp(1.0, 300.0) * 1000.0) as i64;
                self.groq_cooldown_until_ms
                    .store(now_ms() + wait_ms, Ordering::SeqCst);
            }
            let body = resp.text().await.unwrap_or_default();
            return Err(ChampoError::new(
                if status.as_u16() == 429 {
                    ErrorCode::RateLimit
                } else {
                    ErrorCode::Network
                },
                format!("Groq STT HTTP {status}: {body}"),
            ));
        }

        let val: Value = resp
            .json()
            .await
            .map_err(|e| ChampoError::unknown(format!("Invalid Groq STT JSON: {e}")))?;
        let raw_text = val.get("text").and_then(Value::as_str).unwrap_or("");
        let lang = val
            .get("language")
            .and_then(Value::as_str)
            .unwrap_or("en")
            .to_string();

        Ok(TranscriptResult {
            text: sanitize_transcript(raw_text),
            engine: "groq".to_string(),
            language: lang,
            duration_ms: t0.elapsed().as_millis() as u64,
        })
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn sanitize_transcript_drops_heavy_non_latin_but_strips_isolated_strays() {
        assert_eq!(sanitize_transcript("Спасибо за просмотр"), "");
        assert_eq!(sanitize_transcript("[BLANK_AUDIO]"), "");
        assert_eq!(
            sanitize_transcript("check the weather in 東京 please"),
            "check the weather in please"
        );
        assert_eq!(
            sanitize_transcript("open firefox please"),
            "open firefox please"
        );
    }

    #[test]
    fn cloud_partials_suppress_on_cooldown_or_low_quota() {
        let mgr = SttManager::new("nonexistent-whisper-bin".into(), None, SecretStore::env_only());
        assert!(mgr.is_cloud_only(SttMode::Auto));
        assert!(!mgr.should_suppress_cloud_partials(SttMode::Auto));

        // Low daily remaining quota suppresses partials to save budget for final turn STT.
        mgr.groq_remaining_requests.store(10, Ordering::SeqCst);
        assert!(mgr.should_suppress_cloud_partials(SttMode::Auto));

        // Healthy quota re-enables partials unless in active 429 cooldown.
        mgr.groq_remaining_requests.store(40, Ordering::SeqCst);
        assert!(!mgr.should_suppress_cloud_partials(SttMode::Auto));

        mgr.groq_cooldown_until_ms
            .store(now_ms() + 15_000, Ordering::SeqCst);
        assert!(mgr.should_suppress_cloud_partials(SttMode::Auto));
    }
}
