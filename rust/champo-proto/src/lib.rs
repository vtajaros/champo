//! Canonical NDJSON v1 protocol, domain models, and error taxonomy shared by
//! `champo-daemon`, `champo-ear`, and `champo-ctl`.

pub mod errors;
pub mod models;
pub mod protocol;

pub use errors::{ChampoError, ErrorCode};
pub use models::{
    ActiveTurnPublic, AssistantState, ContextTransferPolicy, ImageAttachment, Message,
    MessagePublic, PastedTextAttachment, PermissionTier, Role, RoutingMode, Session,
    SessionListItem, SttMode, ThinkingLevel, ToolCall, ToolResult, Usage, VoiceStatus,
};
pub use protocol::{
    encode_ndjson, encode_ndjson_value, parse_client_request, ClientRequest, ClientRole,
    ProtocolError, SfxName, TransferDecision, MAX_NDJSON_LINE_BYTES, PROTOCOL_VERSION,
};

use std::path::PathBuf;
use std::time::{SystemTime, UNIX_EPOCH};

/// Returns the current process's real Unix user ID.
pub fn current_uid() -> u32 {
    // SAFETY: `getuid` is a thread-safe POSIX syscall with no preconditions.
    unsafe { libc::getuid() }
}

/// Returns current wall-clock time in Unix epoch milliseconds.
pub fn now_ms() -> i64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_millis() as i64)
        .unwrap_or(0)
}

/// Resolves the CHAMPO Unix domain socket path according to `docs/SOCKET_CONTRACT.md`:
/// 1. Explicit CLI `--socket <path>` override
/// 2. `$XDG_RUNTIME_DIR/champo.sock` (when non-empty)
/// 3. Fallback `/run/user/<uid>/champo.sock`
pub fn resolve_socket_path(
    cli_override: Option<&str>,
    xdg_runtime_dir: Option<&str>,
    uid: u32,
) -> PathBuf {
    if let Some(path) = cli_override.filter(|p| !p.trim().is_empty()) {
        return PathBuf::from(path);
    }
    if let Some(dir) = xdg_runtime_dir.filter(|d| !d.trim().is_empty()) {
        return PathBuf::from(dir).join("champo.sock");
    }
    PathBuf::from(format!("/run/user/{uid}/champo.sock"))
}

/// Convenience helper reading `$XDG_RUNTIME_DIR` and `getuid()` directly.
pub fn default_socket_path(cli_override: Option<&str>) -> PathBuf {
    let xdg = std::env::var("XDG_RUNTIME_DIR").ok();
    resolve_socket_path(cli_override, xdg.as_deref(), current_uid())
}
