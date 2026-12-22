use std::env;
use std::fs;
use std::os::unix::fs::PermissionsExt;
use std::path::{Path, PathBuf};
use std::process::Stdio;
use std::time::Duration;
use tokio::io::AsyncWriteExt;
use tokio::process::Command;
use tokio::time::timeout;

pub const DEFAULT_TIMEOUT_SEC: f64 = 10.0;
pub const DEFAULT_MAX_OUTPUT_CHARS: usize = 4000;
const TRUNCATION_SUFFIX: &str = "\n...[truncated]";

#[derive(Debug, Clone)]
pub struct CommandResult {
    pub returncode: i32,
    pub stdout: String,
    pub stderr: String,
}

pub fn truncate_output(text: &str, max_chars: usize) -> String {
    let count = text.chars().count();
    if count <= max_chars {
        return text.to_string();
    }
    if max_chars <= TRUNCATION_SUFFIX.len() {
        return text.chars().take(max_chars).collect();
    }
    let keep = max_chars - TRUNCATION_SUFFIX.len();
    let prefix: String = text.chars().take(keep).collect();
    format!("{prefix}{TRUNCATION_SUFFIX}")
}

/// Locate an executable binary on `$PATH` (mirrors `shutil.which`).
pub fn which(binary: &str) -> Option<PathBuf> {
    if binary.contains('/') {
        let p = PathBuf::from(binary);
        return is_executable(&p).then_some(p);
    }
    let path_var = env::var_os("PATH")?;
    for dir in env::split_paths(&path_var) {
        let candidate = dir.join(binary);
        if is_executable(&candidate) {
            return Some(candidate);
        }
    }
    None
}

fn is_executable(path: &Path) -> bool {
    fs::metadata(path)
        .map(|m| m.is_file() && (m.permissions().mode() & 0o111) != 0)
        .unwrap_or(false)
}

/// Run an argv command directly (no shell) with strict timeout enforcement.
pub async fn run_exec(
    argv: &[&str],
    stdin_bytes: Option<&[u8]>,
    timeout_sec: f64,
) -> Result<CommandResult, String> {
    if argv.is_empty() {
        return Err("argv must contain at least one executable argument.".to_string());
    }
    let mut cmd = Command::new(argv[0]);
    if argv.len() > 1 {
        cmd.args(&argv[1..]);
    }
    cmd.stdin(if stdin_bytes.is_some() {
        Stdio::piped()
    } else {
        Stdio::null()
    })
    .stdout(Stdio::piped())
    .stderr(Stdio::piped())
    .kill_on_drop(true);

    let mut child = cmd
        .spawn()
        .map_err(|e| format!("Failed to spawn '{}': {e}", argv[0]))?;

    if let Some(input) = stdin_bytes {
        if let Some(mut stdin) = child.stdin.take() {
            let _ = stdin.write_all(input).await;
            drop(stdin);
        }
    }

    let dur = Duration::from_secs_f64(timeout_sec.max(0.1));
    let output = timeout(dur, child.wait_with_output())
        .await
        .map_err(|_| format!("Command '{}' timed out after {:.1}s", argv[0], timeout_sec))?
        .map_err(|e| format!("Failed waiting for '{}': {e}", argv[0]))?;

    Ok(CommandResult {
        returncode: output.status.code().unwrap_or(-1),
        stdout: String::from_utf8_lossy(&output.stdout).into_owned(),
        stderr: String::from_utf8_lossy(&output.stderr).into_owned(),
    })
}

pub fn home_dir() -> PathBuf {
    env::var_os("HOME")
        .map(PathBuf::from)
        .unwrap_or_else(|| PathBuf::from("/tmp"))
}

/// Resolve a user-supplied path and ensure it stays strictly inside `$HOME`.
pub fn resolve_home_path(raw_path: &str, home_override: Option<&Path>) -> Result<PathBuf, String> {
    let cleaned = raw_path.trim();
    if cleaned.is_empty() {
        return Err("Path must not be empty.".to_string());
    }
    let home_raw = home_override
        .map(PathBuf::from)
        .unwrap_or_else(home_dir);
    let home = fs::canonicalize(&home_raw).unwrap_or(home_raw);

    let candidate = if cleaned == "~" {
        home.clone()
    } else if let Some(rest) = cleaned.strip_prefix("~/") {
        home.join(rest)
    } else if cleaned.starts_with('~') {
        return Err(format!(
            "Path '{raw_path}' escapes home directory '{}'.",
            home.display()
        ));
    } else {
        let p = Path::new(cleaned);
        if p.is_absolute() {
            p.to_path_buf()
        } else {
            home.join(p)
        }
    };

    // Canonicalize existing path or nearest existing ancestor (for write_file targets).
    let resolved = if candidate.exists() {
        fs::canonicalize(&candidate).unwrap_or(candidate)
    } else {
        let mut cur = candidate.as_path();
        let mut suffix_parts = Vec::new();
        while !cur.exists() {
            if let Some(name) = cur.file_name() {
                suffix_parts.push(name.to_os_string());
            }
            match cur.parent() {
                Some(parent) => cur = parent,
                None => break,
            }
        }
        let mut base = fs::canonicalize(cur).unwrap_or_else(|_| cur.to_path_buf());
        for part in suffix_parts.into_iter().rev() {
            base.push(part);
        }
        base
    };

    if !resolved.starts_with(&home) {
        return Err(format!(
            "Path '{raw_path}' escapes home directory '{}'.",
            home.display()
        ));
    }
    Ok(resolved)
}
