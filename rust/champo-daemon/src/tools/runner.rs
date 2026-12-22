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

    let stdin_pipe = child.stdin.take();
    let dur = Duration::from_secs_f64(if timeout_sec.is_finite() {
        timeout_sec.max(0.1)
    } else {
        DEFAULT_TIMEOUT_SEC
    });
    let output = timeout(dur, async move {
        let write_fut = async move {
            if let (Some(input), Some(mut stdin)) = (stdin_bytes, stdin_pipe) {
                let _ = stdin.write_all(input).await;
                let _ = stdin.shutdown().await;
            }
        };
        let (_, wait_res) = tokio::join!(write_fut, child.wait_with_output());
        wait_res
    })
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
    let resolved = if let Ok(meta) = fs::symlink_metadata(&candidate) {
        if meta.file_type().is_symlink() {
            // Must resolve symlink target (reject dangling symlinks or escapes).
            fs::canonicalize(&candidate).map_err(|_| {
                format!("Path '{raw_path}' is an unresolvable or dangling symlink.")
            })?
        } else {
            fs::canonicalize(&candidate)
                .map_err(|e| format!("Failed to resolve path '{raw_path}': {e}"))?
        }
    } else {
        let mut cur = candidate.as_path();
        let mut suffix_parts = Vec::new();
        while fs::symlink_metadata(cur).is_err() {
            match cur.file_name() {
                Some(name) => suffix_parts.push(name.to_os_string()),
                None => {
                    return Err(format!(
                        "Path '{raw_path}' escapes home directory '{}'.",
                        home.display()
                    ));
                }
            }
            match cur.parent() {
                Some(parent) => cur = parent,
                None => break,
            }
        }
        // Reject any lexical parent-dir traversal in the candidate before canonicalizing ancestor.
        if candidate
            .components()
            .any(|c| matches!(c, std::path::Component::ParentDir))
        {
            // Still allow safe `..` only if every ancestor up to `cur` is canonicalized and
            // suffix contains no `..` (which `file_name()` guarantees, except `cur` itself).
            let mut base = fs::canonicalize(cur)
                .map_err(|e| format!("Failed to resolve ancestor for '{raw_path}': {e}"))?;
            for part in suffix_parts.into_iter().rev() {
                if part == ".." || part == "." {
                    return Err(format!(
                        "Path '{raw_path}' contains invalid traversal component."
                    ));
                }
                base.push(part);
            }
            base
        } else {
            let mut base = fs::canonicalize(cur)
                .map_err(|e| format!("Failed to resolve ancestor for '{raw_path}': {e}"))?;
            for part in suffix_parts.into_iter().rev() {
                base.push(part);
            }
            base
        }
    };

    if !resolved.starts_with(&home) {
        return Err(format!(
            "Path '{raw_path}' escapes home directory '{}'.",
            home.display()
        ));
    }
    Ok(resolved)
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::os::unix::fs::symlink;

    #[test]
    fn resolve_home_path_blocks_dangling_symlink_escape() {
        let tmp = tempfile::tempdir().unwrap();
        let home = tmp.path();
        let link = home.join("escape_link");
        symlink("/etc/nonexistent_champo_target", &link).unwrap();
        let err = resolve_home_path("escape_link", Some(home)).unwrap_err();
        assert!(err.contains("symlink"), "unexpected error: {err}");
    }

    #[test]
    fn resolve_home_path_blocks_parent_escape() {
        let tmp = tempfile::tempdir().unwrap();
        let home = tmp.path();
        assert!(resolve_home_path("/etc/passwd", Some(home)).is_err());
        assert!(resolve_home_path("../../etc/passwd", Some(home)).is_err());
        let ok = resolve_home_path("notes/new_file.md", Some(home)).unwrap();
        assert!(ok.starts_with(fs::canonicalize(home).unwrap()));
    }
}
