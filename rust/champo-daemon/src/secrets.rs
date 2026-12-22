use std::collections::{BTreeMap, HashMap};
use std::env;
use std::sync::Arc;
use std::time::{Duration, Instant};
use tokio::process::Command;
use tokio::sync::RwLock;
use tokio::time::timeout;
use tracing::warn;

pub const DEFAULT_KEYRING_SERVICE: &str = "champo";
pub const DEFAULT_KEYRING_TIMEOUT: Duration = Duration::from_secs(2);
const DEFAULT_CACHE_TTL: Duration = Duration::from_secs(60);

fn keyring_username(provider_id: &str) -> String {
    format!("{}_api_key", provider_id.trim().to_lowercase())
}

fn env_var_name(provider_id: &str) -> String {
    format!("CHAMPO_{}_API_KEY", provider_id.trim().to_uppercase())
}

fn normalize_secret(raw: Option<String>) -> Option<String> {
    raw.and_then(|s| {
        let trimmed = s.trim();
        if trimmed.is_empty() {
            None
        } else {
            Some(trimmed.to_string())
        }
    })
}

struct CachedKeyringEntry {
    value: Option<String>,
    fetched_at: Instant,
}

/// Keyring-first secret lookup (with strict 2s non-blocking timeout, 60s TTL cache,
/// and `CHAMPO_*_API_KEY` environment fallback). Never persists or logs key material.
#[derive(Clone)]
pub struct SecretStore {
    service: String,
    timeout: Duration,
    cache_ttl: Duration,
    use_keyring: bool,
    cache: Arc<RwLock<HashMap<String, CachedKeyringEntry>>>,
}

impl Default for SecretStore {
    fn default() -> Self {
        Self::new()
    }
}

impl SecretStore {
    pub fn new() -> Self {
        Self {
            service: DEFAULT_KEYRING_SERVICE.to_string(),
            timeout: DEFAULT_KEYRING_TIMEOUT,
            cache_ttl: DEFAULT_CACHE_TTL,
            use_keyring: true,
            cache: Arc::new(RwLock::new(HashMap::new())),
        }
    }

    pub fn env_only() -> Self {
        Self {
            service: DEFAULT_KEYRING_SERVICE.to_string(),
            timeout: DEFAULT_KEYRING_TIMEOUT,
            cache_ttl: DEFAULT_CACHE_TTL,
            use_keyring: false,
            cache: Arc::new(RwLock::new(HashMap::new())),
        }
    }

    async fn lookup_keyring(&self, username: &str) -> Option<String> {
        if !self.use_keyring {
            return None;
        }
        {
            let guard = self.cache.read().await;
            if let Some(entry) = guard.get(username) {
                if entry.fetched_at.elapsed() < self.cache_ttl {
                    return entry.value.clone();
                }
            }
        }

        let mut cmd = Command::new("secret-tool");
        cmd.args([
            "lookup",
            "service",
            &self.service,
            "username",
            username,
        ])
        .kill_on_drop(true);

        let value = match timeout(self.timeout, cmd.output()).await {
            Ok(Ok(out)) if out.status.success() => {
                let s = String::from_utf8_lossy(&out.stdout).into_owned();
                normalize_secret(Some(s))
            }
            Ok(Ok(_)) => None,
            Ok(Err(_)) => None,
            Err(_) => {
                warn!(
                    username,
                    timeout_ms = self.timeout.as_millis() as u64,
                    "Keyring lookup timed out; falling back to environment"
                );
                None
            }
        };

        self.cache.write().await.insert(
            username.to_string(),
            CachedKeyringEntry {
                value: value.clone(),
                fetched_at: Instant::now(),
            },
        );
        value
    }

    /// Return API key for `provider_id` from keyring first, falling back to env.
    pub async fn get_key(&self, provider_id: &str) -> Option<String> {
        let username = keyring_username(provider_id);
        if let Some(secret) = self.lookup_keyring(&username).await {
            return Some(secret);
        }
        normalize_secret(env::var(env_var_name(provider_id)).ok())
    }

    pub async fn has_key(&self, provider_id: &str) -> bool {
        self.get_key(provider_id).await.is_some()
    }

    /// Resolve availability across all providers concurrently without blocking sequentially.
    pub async fn status_map(&self, provider_ids: &[&str]) -> BTreeMap<String, bool> {
        let mut handles = Vec::with_capacity(provider_ids.len());
        for &pid in provider_ids {
            let store = self.clone();
            let pid_owned = pid.to_string();
            handles.push(tokio::spawn(async move {
                let has = store.has_key(&pid_owned).await;
                (pid_owned, has)
            }));
        }
        let mut out = BTreeMap::new();
        for h in handles {
            if let Ok((pid, has)) = h.await {
                out.insert(pid, has);
            }
        }
        out
    }
}
