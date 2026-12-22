use serde::{Deserialize, Serialize};
use std::fmt;

/// Unified UPPER_SNAKE_CASE error codes defined by `docs/SOCKET_CONTRACT.md` §3.9.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(rename_all = "SCREAMING_SNAKE_CASE")]
pub enum ErrorCode {
    Auth,
    RateLimit,
    ContextLength,
    BadRequest,
    ToolSchema,
    Network,
    Timeout,
    InvalidRequest,
    NotFound,
    Busy,
    Unknown,
}

impl ErrorCode {
    pub fn as_str(&self) -> &'static str {
        match self {
            Self::Auth => "AUTH",
            Self::RateLimit => "RATE_LIMIT",
            Self::ContextLength => "CONTEXT_LENGTH",
            Self::BadRequest => "BAD_REQUEST",
            Self::ToolSchema => "TOOL_SCHEMA",
            Self::Network => "NETWORK",
            Self::Timeout => "TIMEOUT",
            Self::InvalidRequest => "INVALID_REQUEST",
            Self::NotFound => "NOT_FOUND",
            Self::Busy => "BUSY",
            Self::Unknown => "UNKNOWN",
        }
    }
}

impl fmt::Display for ErrorCode {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(self.as_str())
    }
}

/// Structured backend error carrying wire error code and recoverability.
#[derive(Debug, Clone)]
pub struct ChampoError {
    pub code: ErrorCode,
    pub message: String,
    pub recoverable: bool,
    pub provider: Option<String>,
    pub retryable: bool,
    pub status_code: Option<u16>,
}

impl ChampoError {
    pub fn new(code: ErrorCode, message: impl Into<String>) -> Self {
        Self {
            code,
            message: message.into(),
            recoverable: true,
            provider: None,
            retryable: false,
            status_code: None,
        }
    }

    pub fn not_found(message: impl Into<String>) -> Self {
        Self::new(ErrorCode::NotFound, message)
    }

    pub fn invalid_request(message: impl Into<String>) -> Self {
        Self::new(ErrorCode::InvalidRequest, message)
    }

    pub fn busy(message: impl Into<String>) -> Self {
        Self::new(ErrorCode::Busy, message)
    }

    pub fn unknown(message: impl Into<String>) -> Self {
        Self::new(ErrorCode::Unknown, message)
    }
}

impl fmt::Display for ChampoError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        write!(f, "{}: {}", self.code, self.message)
    }
}

impl std::error::Error for ChampoError {}
