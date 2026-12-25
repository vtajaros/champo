use champo_proto::{default_socket_path, ContextTransferPolicy, RoutingMode, SttMode, ThinkingLevel};
use serde::{Deserialize, Serialize};
use std::collections::BTreeMap;
use std::env;
use std::fs;
use std::path::{Path, PathBuf};

/// External MCP stdio server configuration (mirrors `champo.tools.mcp_client.MCPServerConfig`).
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct McpServerConfig {
    pub name: String,
    pub command: String,
    #[serde(default)]
    pub args: Vec<String>,
    #[serde(default)]
    pub env: BTreeMap<String, String>,
    #[serde(default = "default_true")]
    pub enabled: bool,
}

fn default_true() -> bool {
    true
}

fn home_dir() -> PathBuf {
    env::var_os("HOME")
        .map(PathBuf::from)
        .unwrap_or_else(|| PathBuf::from("/tmp"))
}

pub fn default_config_path() -> PathBuf {
    home_dir().join(".config").join("champo").join("config.toml")
}

pub fn default_db_path() -> PathBuf {
    home_dir()
        .join(".local")
        .join("share")
        .join("champo")
        .join("champo.db")
}

pub fn default_knowledge_db_path() -> PathBuf {
    home_dir()
        .join(".local")
        .join("share")
        .join("champo")
        .join("knowledge.db")
}

pub fn default_knowledge_dirs() -> Vec<PathBuf> {
    vec![home_dir().join("Shared").join("Obsidian Vault")]
}

/// Runtime settings for `champo-daemon`, matching `backend/src/champo/config.py`.
#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(default)]
pub struct ChampoConfig {
    pub default_provider: String,
    pub default_groq_model: String,
    pub default_gemini_model: String,
    pub default_openrouter_model: String,
    pub default_nvidia_model: String,
    pub default_cloudflare_model: String,
    pub cloudflare_account_id: Option<String>,
    pub routing_mode: RoutingMode,
    pub fallback_enabled: bool,
    pub context_transfer_policy: ContextTransferPolicy,
    pub context_max_tokens: usize,
    pub context_recent_messages: usize,
    pub context_tool_output_max_chars: usize,
    pub thinking_level: Option<ThinkingLevel>,
    pub enable_dev_tools: bool,
    pub confirm_timeout_sec: f64,
    pub max_tool_rounds: usize,
    pub socket_path: PathBuf,
    pub db_path: PathBuf,
    pub knowledge_db_path: PathBuf,
    pub knowledge_dirs: Vec<PathBuf>,
    pub mcp_servers: Vec<McpServerConfig>,
    pub tts_enabled: bool,
    pub sfx_enabled: bool,
    pub audio_input_target: String,
    pub stt_mode: SttMode,
    pub ducking_enabled: bool,
    pub duck_factor: f64,
    pub piper_model_path: Option<PathBuf>,
    pub kokoro_voice: String,
    pub kokoro_speed: f64,
    pub whisper_model_path: Option<PathBuf>,
    pub whisper_binary: String,
    pub ptt_end_phrases: Vec<String>,
}

impl Default for ChampoConfig {
    fn default() -> Self {
        Self {
            default_provider: "groq".to_string(),
            default_groq_model: "openai/gpt-oss-120b".to_string(),
            default_gemini_model: "gemini-3.5-flash-lite".to_string(),
            default_openrouter_model: "openrouter/free".to_string(),
            default_nvidia_model: "nvidia/nemotron-3.5-lightning-30b-a3b".to_string(),
            default_cloudflare_model: "@cf/meta/llama-3.3-70b-instruct-fp8-fast".to_string(),
            cloudflare_account_id: None,
            routing_mode: RoutingMode::Auto,
            fallback_enabled: true,
            context_transfer_policy: ContextTransferPolicy::CarryOver,
            context_max_tokens: 24_000,
            context_recent_messages: 12,
            context_tool_output_max_chars: 1_200,
            thinking_level: None,
            enable_dev_tools: false,
            confirm_timeout_sec: 60.0,
            max_tool_rounds: 6,
            socket_path: default_socket_path(None),
            db_path: default_db_path(),
            knowledge_db_path: default_knowledge_db_path(),
            knowledge_dirs: default_knowledge_dirs(),
            mcp_servers: Vec::new(),
            tts_enabled: true,
            sfx_enabled: true,
            audio_input_target: "auto_internal".to_string(),
            stt_mode: SttMode::Auto,
            ducking_enabled: false,
            duck_factor: 0.45,
            piper_model_path: None,
            kokoro_voice: "am_puck".to_string(),
            kokoro_speed: 1.05,
            whisper_model_path: None,
            whisper_binary: "whisper-cli".to_string(),
            ptt_end_phrases: Vec::new(),
        }
    }
}

impl ChampoConfig {
    /// Load config from optional TOML file with `CHAMPO_*` env var precedence.
    pub fn load(path: Option<&Path>) -> Self {
        let cfg_path = path.map(PathBuf::from).unwrap_or_else(default_config_path);
        let mut cfg = if cfg_path.is_file() {
            match fs::read_to_string(&cfg_path) {
                Ok(raw) => match toml::from_str::<ChampoConfig>(&raw) {
                    Ok(parsed) => parsed,
                    Err(err) => {
                        tracing::warn!(error = %err, path = %cfg_path.display(), "Malformed config.toml; falling back to defaults");
                        Self::default()
                    }
                },
                Err(err) => {
                    tracing::warn!(error = %err, path = %cfg_path.display(), "Failed reading config.toml; falling back to defaults");
                    Self::default()
                }
            }
        } else {
            Self::default()
        };
        cfg.apply_env_overrides();
        cfg
    }

    pub fn active_default_model(&self) -> &str {
        match self.default_provider.as_str() {
            "groq" => &self.default_groq_model,
            "gemini" => &self.default_gemini_model,
            "openrouter" => &self.default_openrouter_model,
            "nvidia" => &self.default_nvidia_model,
            "cloudflare" => &self.default_cloudflare_model,
            _ => &self.default_groq_model,
        }
    }

    fn apply_env_overrides(&mut self) {
        if let Ok(v) = env::var("CHAMPO_DEFAULT_PROVIDER") {
            if !v.trim().is_empty() {
                self.default_provider = v.trim().to_string();
            }
        }
        if let Ok(v) = env::var("CHAMPO_DEFAULT_GROQ_MODEL") {
            if !v.trim().is_empty() {
                self.default_groq_model = v.trim().to_string();
            }
        }
        if let Ok(v) = env::var("CHAMPO_DEFAULT_GEMINI_MODEL") {
            if !v.trim().is_empty() {
                self.default_gemini_model = v.trim().to_string();
            }
        }
        if let Ok(v) = env::var("CHAMPO_DEFAULT_OPENROUTER_MODEL") {
            if !v.trim().is_empty() {
                self.default_openrouter_model = v.trim().to_string();
            }
        }
        if let Ok(v) = env::var("CHAMPO_DEFAULT_NVIDIA_MODEL") {
            if !v.trim().is_empty() {
                self.default_nvidia_model = v.trim().to_string();
            }
        }
        if let Ok(v) = env::var("CHAMPO_DEFAULT_CLOUDFLARE_MODEL") {
            if !v.trim().is_empty() {
                self.default_cloudflare_model = v.trim().to_string();
            }
        }
        if let Ok(v) = env::var("CHAMPO_CLOUDFLARE_ACCOUNT_ID") {
            if !v.trim().is_empty() {
                self.cloudflare_account_id = Some(v.trim().to_string());
            }
        }
        if let Ok(v) = env::var("CHAMPO_SOCKET_PATH") {
            if !v.trim().is_empty() {
                self.socket_path = PathBuf::from(v.trim());
            }
        }
        if let Ok(v) = env::var("CHAMPO_DB_PATH") {
            if !v.trim().is_empty() {
                self.db_path = PathBuf::from(v.trim());
            }
        }
        if let Ok(v) = env::var("CHAMPO_KNOWLEDGE_DB_PATH") {
            if !v.trim().is_empty() {
                self.knowledge_db_path = PathBuf::from(v.trim());
            }
        }
        if let Some(b) = parse_env_bool("CHAMPO_TTS_ENABLED") {
            self.tts_enabled = b;
        }
        if let Some(b) = parse_env_bool("CHAMPO_SFX_ENABLED") {
            self.sfx_enabled = b;
        }
        if let Some(b) = parse_env_bool("CHAMPO_DUCKING_ENABLED") {
            self.ducking_enabled = b;
        }
        if let Some(b) = parse_env_bool("CHAMPO_FALLBACK_ENABLED") {
            self.fallback_enabled = b;
        }
        if let Some(b) = parse_env_bool("CHAMPO_ENABLE_DEV_TOOLS") {
            self.enable_dev_tools = b;
        }
        if let Ok(v) = env::var("CHAMPO_ROUTING_MODE") {
            match v.trim().to_lowercase().as_str() {
                "manual" => self.routing_mode = RoutingMode::Manual,
                "auto" => self.routing_mode = RoutingMode::Auto,
                _ => {}
            }
        }
        if let Ok(v) = env::var("CHAMPO_STT_MODE") {
            match v.trim().to_lowercase().as_str() {
                "auto" => self.stt_mode = SttMode::Auto,
                "local" => self.stt_mode = SttMode::Local,
                "groq" => self.stt_mode = SttMode::Groq,
                _ => {}
            }
        }
        if let Ok(v) = env::var("CHAMPO_KOKORO_VOICE") {
            if !v.trim().is_empty() {
                self.kokoro_voice = v.trim().to_string();
            }
        }
        if let Ok(v) = env::var("CHAMPO_KOKORO_SPEED") {
            if let Ok(parsed) = v.trim().parse::<f64>() {
                if parsed.is_finite() {
                    self.kokoro_speed = parsed;
                }
            }
        }
        if let Ok(v) = env::var("CHAMPO_CONTEXT_TRANSFER_POLICY") {
            match v.trim().to_lowercase().as_str() {
                "ask" => self.context_transfer_policy = ContextTransferPolicy::Ask,
                "carry_over" => self.context_transfer_policy = ContextTransferPolicy::CarryOver,
                "isolated" => self.context_transfer_policy = ContextTransferPolicy::Isolated,
                _ => {}
            }
        }
        if let Ok(v) = env::var("CHAMPO_CONTEXT_MAX_TOKENS") {
            if let Ok(n) = v.trim().parse::<usize>() {
                self.context_max_tokens = n;
            }
        }
        if let Ok(v) = env::var("CHAMPO_CONTEXT_RECENT_MESSAGES") {
            if let Ok(n) = v.trim().parse::<usize>() {
                self.context_recent_messages = n;
            }
        }
        if let Ok(v) = env::var("CHAMPO_CONTEXT_TOOL_OUTPUT_MAX_CHARS") {
            if let Ok(n) = v.trim().parse::<usize>() {
                self.context_tool_output_max_chars = n;
            }
        }
        if let Ok(v) = env::var("CHAMPO_CONFIRM_TIMEOUT_SEC") {
            if let Ok(n) = v.trim().parse::<f64>() {
                if n.is_finite() {
                    self.confirm_timeout_sec = n;
                }
            }
        }
        if let Ok(v) = env::var("CHAMPO_MAX_TOOL_ROUNDS") {
            if let Ok(n) = v.trim().parse::<usize>() {
                self.max_tool_rounds = n;
            }
        }
        if let Ok(v) = env::var("CHAMPO_AUDIO_INPUT_TARGET") {
            if !v.trim().is_empty() {
                self.audio_input_target = v.trim().to_string();
            }
        }
        if let Ok(v) = env::var("CHAMPO_DUCK_FACTOR") {
            if let Ok(n) = v.trim().parse::<f64>() {
                if n.is_finite() {
                    self.duck_factor = n;
                }
            }
        }
        if let Ok(v) = env::var("CHAMPO_PIPER_MODEL_PATH") {
            if !v.trim().is_empty() {
                self.piper_model_path = Some(PathBuf::from(v.trim()));
            }
        }
        if let Ok(v) = env::var("CHAMPO_WHISPER_MODEL_PATH") {
            if !v.trim().is_empty() {
                self.whisper_model_path = Some(PathBuf::from(v.trim()));
            }
        }
        if let Ok(v) = env::var("CHAMPO_WHISPER_BINARY") {
            if !v.trim().is_empty() {
                self.whisper_binary = v.trim().to_string();
            }
        }
    }
}

fn parse_env_bool(key: &str) -> Option<bool> {
    let v = env::var(key).ok()?;
    match v.trim().to_lowercase().as_str() {
        "1" | "true" | "yes" | "on" => Some(true),
        "0" | "false" | "no" | "off" => Some(false),
        _ => None,
    }
}

/// Load simple `KEY=VALUE` env files into process env without overwriting existing vars.
/// Mirrors `_load_dotenv_into_environ` in Python `__main__.py`.
pub fn load_dotenv_files(paths: &[PathBuf]) {
    for path in paths {
        let Ok(contents) = fs::read_to_string(path) else {
            continue;
        };
        for raw_line in contents.lines() {
            let mut line = raw_line.trim();
            if line.is_empty() || line.starts_with('#') || !line.contains('=') {
                continue;
            }
            if let Some(rest) = line.strip_prefix("export ") {
                line = rest.trim();
            }
            let Some((raw_key, raw_val)) = line.split_once('=') else {
                continue;
            };
            let key = raw_key.trim();
            let raw_v = raw_val.trim();
            let unquoted = if (raw_v.len() >= 2 && raw_v.starts_with('"') && raw_v.ends_with('"'))
                || (raw_v.len() >= 2 && raw_v.starts_with('\'') && raw_v.ends_with('\''))
            {
                &raw_v[1..raw_v.len() - 1]
            } else {
                raw_v
            };
            let val = unquoted.trim();
            if !key.is_empty() && !val.is_empty() && env::var_os(key).is_none() {
                env::set_var(key, val);
            }
        }
    }
}

/// Default secret/env files loaded at daemon startup.
pub fn default_dotenv_paths() -> Vec<PathBuf> {
    let home = home_dir();
    vec![
        home.join(".config").join("champo").join("secrets.env"),
        home.join(".config").join("llama-xd").join("env"),
    ]
}

#[cfg(test)]
mod tests {
    use super::*;
    use tempfile::tempdir;

    #[test]
    fn load_dotenv_strips_only_matching_outer_quotes() {
        let dir = tempdir().unwrap();
        let env_path = dir.path().join("test.env");
        fs::write(
            &env_path,
            "CHAMPO_TEST_Q1=\"hello'world\"\nCHAMPO_TEST_Q2='single\"inner'\nCHAMPO_TEST_Q3=\"mismatched'\n",
        )
        .unwrap();
        env::remove_var("CHAMPO_TEST_Q1");
        env::remove_var("CHAMPO_TEST_Q2");
        env::remove_var("CHAMPO_TEST_Q3");

        load_dotenv_files(&[env_path]);
        assert_eq!(env::var("CHAMPO_TEST_Q1").unwrap(), "hello'world");
        assert_eq!(env::var("CHAMPO_TEST_Q2").unwrap(), "single\"inner");
        assert_eq!(env::var("CHAMPO_TEST_Q3").unwrap(), "\"mismatched'");

        env::remove_var("CHAMPO_TEST_Q1");
        env::remove_var("CHAMPO_TEST_Q2");
        env::remove_var("CHAMPO_TEST_Q3");
    }
}
