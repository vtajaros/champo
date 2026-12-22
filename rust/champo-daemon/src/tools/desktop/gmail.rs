//! Strict read-only Gmail IMAP tools (EXAMINE + BODY.PEEK, zero write operations)
//! and lightweight background GmailInboxNotifier using native `tokio-rustls`.

use crate::tools::registry::ToolRegistry;
use crate::tools::runner::{truncate_output, which};
use crate::tools::{arg_bool, arg_i64, arg_str, err_result, ok_result, Tool};
use async_trait::async_trait;
use champo_proto::{PermissionTier, ToolResult};
use regex::Regex;
use rustls::pki_types::ServerName;
use rustls::{ClientConfig, RootCertStore};
use serde_json::{json, Map, Value};
use std::collections::HashSet;
use std::env;
use std::process::Stdio;
use std::sync::{Arc, OnceLock};
use std::time::Duration;
use tokio::io::{AsyncBufReadExt, AsyncReadExt, AsyncWriteExt, BufReader};
use tokio::net::TcpStream;
use tokio::process::Command;
use tokio::task::JoinHandle;
use tokio::time::{sleep, timeout};
use tokio_rustls::client::TlsStream;
use tokio_rustls::TlsConnector;
use tracing::debug;

const IMAP_HOST: &str = "imap.gmail.com";
const IMAP_PORT: u16 = 993;
const IMAP_TIMEOUT: Duration = Duration::from_secs(15);

pub fn is_gmail_tool(name: &str) -> bool {
    name.starts_with("gmail_")
}

pub fn register(registry: &ToolRegistry) {
    registry.register(Arc::new(GmailListMessagesTool));
    registry.register(Arc::new(GmailSearchTool));
    registry.register(Arc::new(GmailReadMessageTool));
}

fn gmail_credentials() -> Option<(String, String)> {
    let addr = env::var("CHAMPO_GMAIL_ADDRESS").ok()?.trim().to_string();
    let pwd = env::var("CHAMPO_GMAIL_APP_PASSWORD")
        .ok()?
        .replace(' ', "")
        .trim()
        .to_string();
    if addr.is_empty() || pwd.is_empty() {
        return None;
    }
    Some((addr, pwd))
}

const MAX_IMAP_LITERAL_BYTES: usize = 8 * 1024 * 1024;

fn validate_imap_str(s: &str, field: &str) -> Result<(), String> {
    if s.bytes().any(|b| b < 0x20 || b == 0x7f) {
        return Err(format!("Invalid control character in IMAP {field}."));
    }
    Ok(())
}

fn quote_imap(s: &str) -> Result<String, String> {
    validate_imap_str(s, "argument")?;
    Ok(format!(
        "\"{}\"",
        s.replace('\\', "\\\\").replace('"', "\\\"")
    ))
}

struct ReadOnlyImapClient {
    reader: BufReader<tokio::io::ReadHalf<TlsStream<TcpStream>>>,
    writer: tokio::io::WriteHalf<TlsStream<TcpStream>>,
    tag_seq: u32,
}

impl ReadOnlyImapClient {
    async fn connect(mailbox: &str) -> Result<Self, String> {
        let Some((addr, pwd)) = gmail_credentials() else {
            return Err(
                "Gmail credentials not configured. Add CHAMPO_GMAIL_ADDRESS and CHAMPO_GMAIL_APP_PASSWORD to ~/.config/champo/secrets.env."
                    .to_string(),
            );
        };

        let mut roots = RootCertStore::empty();
        roots.extend(webpki_roots::TLS_SERVER_ROOTS.iter().cloned());
        #[allow(deprecated)]
        let crypto_provider = rustls::crypto::ring::default_provider();
        let tls_cfg = ClientConfig::builder_with_provider(Arc::new(crypto_provider))
        .with_safe_default_protocol_versions()
        .map_err(|e| format!("TLS config error: {e}"))?
        .with_root_certificates(roots)
        .with_no_client_auth();
        let connector = TlsConnector::from(Arc::new(tls_cfg));

        let tcp = timeout(IMAP_TIMEOUT, TcpStream::connect((IMAP_HOST, IMAP_PORT)))
            .await
            .map_err(|_| "Timed out connecting to imap.gmail.com:993".to_string())?
            .map_err(|e| format!("TCP connect failed: {e}"))?;
        let server_name = ServerName::try_from(IMAP_HOST.to_string())
            .map_err(|_| "Invalid IMAP server name".to_string())?;
        let tls = timeout(IMAP_TIMEOUT, connector.connect(server_name, tcp))
            .await
            .map_err(|_| "TLS handshake timed out".to_string())?
            .map_err(|e| format!("TLS handshake failed: {e}"))?;

        let (r, w) = tokio::io::split(tls);
        let mut client = Self {
            reader: BufReader::new(r),
            writer: w,
            tag_seq: 0,
        };

        // Read server greeting
        let mut greeting = String::new();
        timeout(IMAP_TIMEOUT, client.reader.read_line(&mut greeting))
            .await
            .map_err(|_| "IMAP greeting timed out".to_string())?
            .map_err(|e| format!("IMAP greeting failed: {e}"))?;

        // LOGIN
        let q_addr = quote_imap(&addr)?;
        let q_pwd = quote_imap(&pwd)?;
        client
            .command(&format!("LOGIN {q_addr} {q_pwd}"))
            .await?;

        // EXAMINE (strictly read-only — never marks messages read)
        let q_mbox = quote_imap(mailbox)?;
        client
            .command(&format!("EXAMINE {q_mbox}"))
            .await?;

        Ok(client)
    }

    async fn command(&mut self, cmd: &str) -> Result<Vec<String>, String> {
        if cmd.contains(['\r', '\n', '\0']) {
            return Err("Rejected IMAP command containing control characters.".to_string());
        }
        self.tag_seq += 1;
        let tag = format!("A{:04}", self.tag_seq);
        let wire = format!("{tag} {cmd}\r\n");
        timeout(IMAP_TIMEOUT, self.writer.write_all(wire.as_bytes()))
            .await
            .map_err(|_| "IMAP write timed out".to_string())?
            .map_err(|e| format!("IMAP write failed: {e}"))?;
        timeout(IMAP_TIMEOUT, self.writer.flush())
            .await
            .map_err(|_| "IMAP flush timed out".to_string())?
            .map_err(|e| format!("IMAP flush failed: {e}"))?;

        let mut lines = Vec::new();
        loop {
            let mut line = String::new();
            let n = timeout(IMAP_TIMEOUT, self.reader.read_line(&mut line))
                .await
                .map_err(|_| "IMAP read timed out".to_string())?
                .map_err(|e| format!("IMAP read failed: {e}"))?;
            if n == 0 {
                return Err("IMAP server closed connection unexpectedly".to_string());
            }
            let trimmed = line.trim_end_matches(['\r', '\n']);

            // Handle IMAP literal `{N}` at end of untagged line
            if let Some(lit_len) = parse_imap_literal_len(trimmed) {
                if lit_len > MAX_IMAP_LITERAL_BYTES {
                    return Err(format!(
                        "IMAP literal exceeds maximum allowed size ({lit_len} > {MAX_IMAP_LITERAL_BYTES} bytes)"
                    ));
                }
                lines.push(trimmed.to_string());
                let mut lit_buf = vec![0u8; lit_len];
                timeout(IMAP_TIMEOUT, self.reader.read_exact(&mut lit_buf))
                    .await
                    .map_err(|_| "IMAP literal read timed out".to_string())?
                    .map_err(|e| format!("IMAP literal read failed: {e}"))?;
                lines.push(String::from_utf8_lossy(&lit_buf).into_owned());
                continue;
            }

            if let Some(rest) = trimmed.strip_prefix(&tag) {
                let status = rest.trim_start();
                if status.starts_with("OK") {
                    return Ok(lines);
                }
                return Err(format!("IMAP command failed: {status}"));
            }
            lines.push(trimmed.to_string());
        }
    }

    async fn uid_search(&mut self, criteria: &str) -> Result<Vec<String>, String> {
        let lines = self.command(&format!("UID SEARCH {criteria}")).await?;
        let mut uids = Vec::new();
        for l in lines {
            if let Some(rest) = l.strip_prefix("* SEARCH") {
                for tok in rest.split_whitespace() {
                    if tok.chars().all(|c| c.is_ascii_digit()) {
                        uids.push(tok.to_string());
                    }
                }
            }
        }
        Ok(uids)
    }

    async fn fetch_headers(&mut self, uids: &[String]) -> Result<Vec<(String, String, String, String)>, String> {
        if uids.is_empty() {
            return Ok(Vec::new());
        }
        let set = uids.join(",");
        let lines = self
            .command(&format!(
                "UID FETCH {set} (UID BODY.PEEK[HEADER.FIELDS (FROM SUBJECT DATE)])"
            ))
            .await?;

        let mut results = Vec::new();
        let mut current_uid = String::new();
        for l in &lines {
            if l.starts_with("* ") && l.contains("FETCH") {
                if let Some(pos) = l.find("UID ") {
                    let rest = &l[pos + 4..];
                    current_uid = rest
                        .chars()
                        .take_while(|c| c.is_ascii_digit())
                        .collect();
                }
            } else if l.lines().any(|hdr| {
                let low = hdr.to_ascii_lowercase();
                low.starts_with("from:") || low.starts_with("subject:") || low.starts_with("date:")
            }) {
                let mut from = String::new();
                let mut subject = String::new();
                let mut date = String::new();
                for hdr in l.lines() {
                    if let Some((k, v)) = hdr.split_once(':') {
                        match k.trim().to_ascii_lowercase().as_str() {
                            "from" => from = v.trim().to_string(),
                            "subject" => subject = v.trim().to_string(),
                            "date" => date = v.trim().to_string(),
                            _ => {}
                        }
                    }
                }
                if !current_uid.is_empty() {
                    results.push((current_uid.clone(), from, subject, date));
                }
            }
        }
        results.reverse();
        Ok(results)
    }

    async fn fetch_body_peek(&mut self, uid: &str) -> Result<String, String> {
        let lines = self
            .command(&format!("UID FETCH {uid} (BODY.PEEK[])"))
            .await?;
        // The literal payload is the largest block returned.
        let body = lines
            .into_iter()
            .max_by_key(|l| l.len())
            .unwrap_or_default();
        Ok(body)
    }

    async fn logout(mut self) {
        let _ = self.command("LOGOUT").await;
    }
}

fn parse_imap_literal_len(line: &str) -> Option<usize> {
    if !line.ends_with('}') {
        return None;
    }
    let open = line.rfind('{')?;
    let num_str = &line[open + 1..line.len() - 1];
    num_str.parse::<usize>().ok()
}

fn strip_html(raw: &str) -> String {
    static SCRIPT_RE: OnceLock<Regex> = OnceLock::new();
    static TAG_RE: OnceLock<Regex> = OnceLock::new();
    let script_re = SCRIPT_RE
        .get_or_init(|| Regex::new(r"(?is)<(?:script|style)[^>]*>.*?</(?:script|style)>").unwrap());
    let tag_re = TAG_RE.get_or_init(|| Regex::new(r"<[^>]+>").unwrap());
    let s = script_re.replace_all(raw, " ");
    let s = tag_re.replace_all(&s, " ");
    s.lines()
        .map(str::trim)
        .filter(|l| !l.is_empty())
        .collect::<Vec<_>>()
        .join("\n")
}

struct GmailListMessagesTool;

#[async_trait]
impl Tool for GmailListMessagesTool {
    fn name(&self) -> &str {
        "gmail_list_messages"
    }
    fn description(&self) -> &str {
        "List recent emails in a Gmail mailbox (strictly read-only IMAP EXAMINE + BODY.PEEK)."
    }
    fn tier(&self) -> PermissionTier {
        PermissionTier::ReadOnly
    }
    fn parameters_schema(&self) -> Value {
        json!({
            "type": "object",
            "properties": {
                "mailbox": {"type": "string", "default": "INBOX"},
                "limit": {"type": "integer", "default": 10, "minimum": 1, "maximum": 30},
                "unread_only": {"type": "boolean", "default": false}
            }
        })
    }
    async fn execute(&self, args: &Map<String, Value>) -> ToolResult {
        let mailbox = arg_str(args, "mailbox").unwrap_or("INBOX");
        let limit = arg_i64(args, "limit").unwrap_or(10).clamp(1, 30) as usize;
        let unread_only = arg_bool(args, "unread_only").unwrap_or(false);

        let mut client = match ReadOnlyImapClient::connect(mailbox).await {
            Ok(c) => c,
            Err(e) => return err_result(self.name(), format!("Gmail error: {e}")),
        };
        let criteria = if unread_only { "UNSEEN" } else { "ALL" };
        let res = match client.uid_search(criteria).await {
            Ok(uids) if uids.is_empty() => {
                ok_result(self.name(), format!("No messages found in {mailbox}."))
            }
            Ok(uids) => {
                let start = uids.len().saturating_sub(limit);
                match client.fetch_headers(&uids[start..]).await {
                    Ok(items) => {
                        let lines: Vec<String> = items
                            .into_iter()
                            .map(|(uid, from, subj, date)| {
                                format!("[UID {uid}] {date} | From: {from} | Subject: {subj}")
                            })
                            .collect();
                        ok_result(self.name(), lines.join("\n"))
                    }
                    Err(e) => err_result(self.name(), format!("Gmail fetch error: {e}")),
                }
            }
            Err(e) => err_result(self.name(), format!("Gmail search error: {e}")),
        };
        client.logout().await;
        res
    }
}

struct GmailSearchTool;

#[async_trait]
impl Tool for GmailSearchTool {
    fn name(&self) -> &str {
        "gmail_search"
    }
    fn description(&self) -> &str {
        "Search emails in Gmail by keyword (strictly read-only IMAP EXAMINE + BODY.PEEK)."
    }
    fn tier(&self) -> PermissionTier {
        PermissionTier::ReadOnly
    }
    fn parameters_schema(&self) -> Value {
        json!({
            "type": "object",
            "properties": {
                "query": {"type": "string"},
                "mailbox": {"type": "string", "default": "INBOX"},
                "limit": {"type": "integer", "default": 10, "minimum": 1, "maximum": 30}
            },
            "required": ["query"]
        })
    }
    async fn execute(&self, args: &Map<String, Value>) -> ToolResult {
        let Some(query) = arg_str(args, "query").map(str::trim).filter(|s| !s.is_empty()) else {
            return err_result(self.name(), "Missing required 'query'.");
        };
        let mailbox = arg_str(args, "mailbox").unwrap_or("INBOX");
        let limit = arg_i64(args, "limit").unwrap_or(10).clamp(1, 30) as usize;

        let mut client = match ReadOnlyImapClient::connect(mailbox).await {
            Ok(c) => c,
            Err(e) => return err_result(self.name(), format!("Gmail error: {e}")),
        };
        let q = match quote_imap(query) {
            Ok(q) => q,
            Err(e) => {
                client.logout().await;
                return err_result(self.name(), format!("Invalid query: {e}"));
            }
        };
        let criteria = format!("OR (SUBJECT {q}) (OR (FROM {q}) (BODY {q}))");
        let res = match client.uid_search(&criteria).await {
            Ok(uids) if uids.is_empty() => {
                ok_result(self.name(), format!("No emails matched '{query}' in {mailbox}."))
            }
            Ok(uids) => {
                let start = uids.len().saturating_sub(limit);
                match client.fetch_headers(&uids[start..]).await {
                    Ok(items) => {
                        let lines: Vec<String> = items
                            .into_iter()
                            .map(|(uid, from, subj, date)| {
                                format!("[UID {uid}] {date} | From: {from} | Subject: {subj}")
                            })
                            .collect();
                        ok_result(self.name(), lines.join("\n"))
                    }
                    Err(e) => err_result(self.name(), format!("Gmail fetch error: {e}")),
                }
            }
            Err(e) => err_result(self.name(), format!("Gmail search error: {e}")),
        };
        client.logout().await;
        res
    }
}

struct GmailReadMessageTool;

#[async_trait]
impl Tool for GmailReadMessageTool {
    fn name(&self) -> &str {
        "gmail_read_message"
    }
    fn description(&self) -> &str {
        "Read an email body by UID (strictly read-only BODY.PEEK[], never marks as read)."
    }
    fn tier(&self) -> PermissionTier {
        PermissionTier::ReadOnly
    }
    fn parameters_schema(&self) -> Value {
        json!({
            "type": "object",
            "properties": {
                "uid": {"type": "string"},
                "mailbox": {"type": "string", "default": "INBOX"},
                "max_chars": {"type": "integer", "default": 4000, "minimum": 200, "maximum": 12000}
            },
            "required": ["uid"]
        })
    }
    async fn execute(&self, args: &Map<String, Value>) -> ToolResult {
        let Some(uid) = arg_str(args, "uid")
            .map(str::trim)
            .filter(|s| !s.is_empty() && s.chars().all(|c| c.is_ascii_digit()))
        else {
            return err_result(self.name(), "Invalid or missing numeric 'uid'.");
        };
        let mailbox = arg_str(args, "mailbox").unwrap_or("INBOX");
        let max_chars = arg_i64(args, "max_chars").unwrap_or(4000).clamp(200, 12000) as usize;

        let mut client = match ReadOnlyImapClient::connect(mailbox).await {
            Ok(c) => c,
            Err(e) => return err_result(self.name(), format!("Gmail error: {e}")),
        };
        let res = match client.fetch_body_peek(uid).await {
            Ok(raw) => {
                let cleaned = if raw.contains("<html") || raw.contains("<HTML") || raw.contains("<div") {
                    strip_html(&raw)
                } else {
                    raw
                };
                ok_result(self.name(), truncate_output(&cleaned, max_chars))
            }
            Err(e) => err_result(self.name(), format!("Gmail read error: {e}")),
        };
        client.logout().await;
        res
    }
}

/// Lightweight zero-token background IMAP poller pushing native `notify-send` alerts.
pub struct GmailInboxNotifier {
    interval: Duration,
    handle: Option<JoinHandle<()>>,
}

impl GmailInboxNotifier {
    pub fn new(interval_sec: f64) -> Self {
        let secs = if interval_sec.is_finite() {
            interval_sec.max(30.0)
        } else {
            120.0
        };
        Self {
            interval: Duration::from_secs_f64(secs),
            handle: None,
        }
    }

    pub fn start(&mut self) {
        if self.handle.is_some() || gmail_credentials().is_none() {
            return;
        }
        let interval = self.interval;
        self.handle = Some(tokio::spawn(async move {
            sleep(Duration::from_secs(5)).await;
            let mut seen: HashSet<String> = HashSet::new();
            let mut initialized = false;
            loop {
                match poll_unseen_once(&mut seen, !initialized).await {
                    Ok(items) => {
                        initialized = true;
                        if !items.is_empty() {
                            notify_new_emails(&items).await;
                        }
                    }
                    Err(e) => debug!(error = %e, "Gmail background poll skipped"),
                }
                sleep(interval).await;
            }
        }));
    }

    pub fn stop(&mut self) {
        if let Some(h) = self.handle.take() {
            h.abort();
        }
    }
}

async fn poll_unseen_once(
    seen: &mut HashSet<String>,
    baseline_only: bool,
) -> Result<Vec<(String, String, String, String)>, String> {
    let mut client = ReadOnlyImapClient::connect("INBOX").await?;
    let current = client.uid_search("UNSEEN").await?;
    if baseline_only {
        seen.extend(current);
        client.logout().await;
        return Ok(Vec::new());
    }
    let new_uids: Vec<String> = current
        .iter()
        .filter(|u| !seen.contains(*u))
        .cloned()
        .collect();
    seen.extend(current);
    if new_uids.is_empty() {
        client.logout().await;
        return Ok(Vec::new());
    }
    let start = new_uids.len().saturating_sub(10);
    let items = client.fetch_headers(&new_uids[start..]).await?;
    client.logout().await;
    Ok(items)
}

async fn notify_new_emails(items: &[(String, String, String, String)]) {
    let Some(notify_bin) = which("notify-send") else {
        return;
    };
    if items.len() <= 3 {
        for (_, from, subject, _) in items {
            let sender = from.split('<').next().unwrap_or("Gmail").trim().trim_matches('"');
            let _ = Command::new(&notify_bin)
                .args(["-a", "Champo", "-i", "mail-unread", &format!("New email · {sender}"), subject])
                .stdin(Stdio::null())
                .stdout(Stdio::null())
                .stderr(Stdio::null())
                .status()
                .await;
        }
    } else {
        let sender = items[0]
            .1
            .split('<')
            .next()
            .unwrap_or("Gmail")
            .trim()
            .trim_matches('"');
        let _ = Command::new(&notify_bin)
            .args([
                "-a",
                "Champo",
                "-i",
                "mail-unread",
                "--",
                &format!("{} new emails", items.len()),
                &format!("Latest from {sender}: {}", items[0].2),
            ])
            .stdin(Stdio::null())
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            .status()
            .await;
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn quote_imap_rejects_crlf_and_control_injection() {
        assert!(quote_imap("INBOX").is_ok());
        assert!(quote_imap("hello \"world\"").is_ok());
        assert!(quote_imap("INBOX\r\nA999 SELECT INBOX").is_err());
        assert!(quote_imap("query\nEXPUNGE").is_err());
        assert!(quote_imap("bad\0null").is_err());
    }
}
