pub use champo_proto::{
    current_uid, encode_ndjson_value as encode_ndjson, resolve_socket_path,
};
use serde_json::{json, Map, Value};
use std::io::{BufRead, Write};

/// Synchronous NDJSON client over any `BufRead` + `Write` pair (e.g. `UnixStream`).
pub struct NdjsonClient<R: BufRead, W: Write> {
    reader: R,
    writer: W,
    seq: u64,
    line_buf: String,
}

impl<R: BufRead, W: Write> NdjsonClient<R, W> {
    pub fn new(reader: R, writer: W) -> Self {
        Self {
            reader,
            writer,
            seq: 0,
            line_buf: String::new(),
        }
    }

    pub fn next_req_id(&mut self) -> String {
        self.seq += 1;
        format!("ctl-{}", self.seq)
    }

    pub fn send_raw(&mut self, payload: &Value) -> Result<(), String> {
        let frame = encode_ndjson(payload)?;
        self.writer
            .write_all(frame.as_bytes())
            .map_err(|e| format!("socket write failed: {e}"))?;
        self.writer
            .flush()
            .map_err(|e| format!("socket flush failed: {e}"))?;
        Ok(())
    }

    pub fn read_frame(&mut self) -> Result<Value, String> {
        loop {
            self.line_buf.clear();
            let bytes = self
                .reader
                .read_line(&mut self.line_buf)
                .map_err(|e| format!("socket read failed: {e}"))?;
            if bytes == 0 {
                return Err("socket closed by server".to_string());
            }
            let trimmed = self.line_buf.trim();
            if trimmed.is_empty() {
                continue;
            }
            return serde_json::from_str::<Value>(trimmed)
                .map_err(|e| format!("invalid json frame: {e}"));
        }
    }

    /// Reads NDJSON frames, skipping any interleaved unsolicited events, until a
    /// `type == "response"` frame matching `req_id` arrives.
    pub fn read_until_response(&mut self, req_id: &str) -> Result<Value, String> {
        loop {
            let frame = self.read_frame()?;
            let is_response = frame.get("type").and_then(Value::as_str) == Some("response");
            let matches_id = frame.get("req_id").and_then(Value::as_str) == Some(req_id);
            if is_response && matches_id {
                return Ok(frame);
            }
        }
    }

    /// Reads NDJSON frames until one with the requested `"type"` arrives.
    pub fn read_until_type(&mut self, msg_type: &str) -> Result<Value, String> {
        loop {
            let frame = self.read_frame()?;
            if frame.get("type").and_then(Value::as_str) == Some(msg_type) {
                return Ok(frame);
            }
        }
    }

    /// Sends `client.hello` with role `"ctl"` and optional event subscription filter.
    pub fn send_hello(&mut self, subscribe: Option<&[&str]>) -> Result<Value, String> {
        let req_id = self.next_req_id();
        let sub_val = match subscribe {
            Some(list) => json!(list),
            None => Value::Null,
        };
        let payload = json!({
            "op": "client.hello",
            "req_id": req_id,
            "role": "ctl",
            "subscribe": sub_val,
        });
        self.send_raw(&payload)?;
        self.read_until_response(&req_id)
    }

    /// Sends an operation and returns the correlated `response` frame.
    pub fn call_op(
        &mut self,
        op: &str,
        extra: Option<Map<String, Value>>,
    ) -> Result<Value, String> {
        let req_id = self.next_req_id();
        let mut obj = Map::new();
        obj.insert("op".to_string(), Value::String(op.to_string()));
        obj.insert("req_id".to_string(), Value::String(req_id.clone()));
        if let Some(fields) = extra {
            for (k, v) in fields {
                obj.insert(k, v);
            }
        }
        self.send_raw(&Value::Object(obj))?;
        self.read_until_response(&req_id)
    }

    /// Sends `snapshot.get` and captures the `"snapshot"` event that arrives before
    /// (or alongside) the correlated `"response"` frame.
    pub fn get_snapshot(&mut self) -> Result<Value, String> {
        let req_id = self.next_req_id();
        let payload = json!({
            "op": "snapshot.get",
            "req_id": req_id,
        });
        self.send_raw(&payload)?;
        let mut snapshot: Option<Value> = None;
        loop {
            let frame = self.read_frame()?;
            let frame_type = frame.get("type").and_then(Value::as_str).unwrap_or("");
            if frame_type == "snapshot" {
                snapshot = Some(frame);
                continue;
            }
            if frame_type == "response"
                && frame.get("req_id").and_then(Value::as_str) == Some(req_id.as_str())
            {
                if frame.get("ok").and_then(Value::as_bool) != Some(true) {
                    let msg = frame
                        .get("error")
                        .and_then(Value::as_str)
                        .unwrap_or("snapshot.get failed");
                    return Err(msg.to_string());
                }
                return match snapshot {
                    Some(s) => Ok(s),
                    None => self.read_until_type("snapshot"),
                };
            }
        }
    }

    /// Sends `chat.send` and streams `chat.chunk` deltas to `out` until `chat.done`.
    pub fn ask(&mut self, text: &str, out: &mut impl Write) -> Result<(), String> {
        let mut extra = Map::new();
        extra.insert("text".to_string(), Value::String(text.to_string()));
        let resp = self.call_op("chat.send", Some(extra))?;

        if resp.get("ok").and_then(Value::as_bool) != Some(true) {
            let code = resp
                .get("error_code")
                .and_then(Value::as_str)
                .unwrap_or("ERROR");
            let msg = resp
                .get("error")
                .and_then(Value::as_str)
                .unwrap_or("request failed");
            return Err(format!("{code}: {msg}"));
        }

        let turn_id = resp
            .get("data")
            .and_then(|d| d.get("turn_id"))
            .and_then(Value::as_str)
            .ok_or_else(|| "server response missing data.turn_id".to_string())?
            .to_string();

        let mut wrote_any = false;
        let mut ended_with_newline = false;

        loop {
            let frame = self.read_frame()?;
            let frame_type = frame.get("type").and_then(Value::as_str).unwrap_or("");
            let frame_turn = frame.get("turn_id").and_then(Value::as_str);

            match frame_type {
                "chat.chunk" if frame_turn == Some(turn_id.as_str()) => {
                    if let Some(delta) = frame.get("delta").and_then(Value::as_str) {
                        out.write_all(delta.as_bytes())
                            .map_err(|e| format!("stdout write failed: {e}"))?;
                        out.flush()
                            .map_err(|e| format!("stdout flush failed: {e}"))?;
                        if !delta.is_empty() {
                            wrote_any = true;
                            ended_with_newline = delta.ends_with('\n');
                        }
                    }
                }
                "tool.confirm_request" if frame_turn == Some(turn_id.as_str()) => {
                    if let Some(confirm_id) = frame.get("confirm_id").and_then(Value::as_str) {
                        let tool_name = frame
                            .get("tool_name")
                            .and_then(Value::as_str)
                            .unwrap_or("tool");
                        let desc = frame
                            .get("description")
                            .and_then(Value::as_str)
                            .unwrap_or("");
                        let args = frame.get("arguments").cloned().unwrap_or(Value::Null);
                        let approved = if std::io::IsTerminal::is_terminal(&std::io::stdin()) {
                            let _ = writeln!(
                                out,
                                "\n[confirm] Tool '{tool_name}' ({desc}) args={args}"
                            );
                            let _ = write!(out, "Approve? [y/N]: ");
                            let _ = out.flush();
                            let mut ans = String::new();
                            let _ = std::io::stdin().read_line(&mut ans);
                            matches!(ans.trim().to_ascii_lowercase().as_str(), "y" | "yes")
                        } else {
                            let _ = writeln!(
                                out,
                                "\n[confirm] Non-interactive session; auto-denying Tier-2 tool '{tool_name}'."
                            );
                            false
                        };
                        let confirm_req_id = self.next_req_id();
                        let confirm_payload = json!({
                            "op": "tool.confirm",
                            "req_id": confirm_req_id,
                            "confirm_id": confirm_id,
                            "approved": approved,
                        });
                        // Send without draining via call_op() so interleaved chat.chunk /
                        // chat.done / error frames are handled by this loop instead of dropped.
                        let _ = self.send_raw(&confirm_payload);
                    }
                }
                "chat.done" if frame_turn == Some(turn_id.as_str()) => {
                    if !wrote_any {
                        if let Some(content) = frame
                            .get("message")
                            .and_then(|m| m.get("content"))
                            .and_then(Value::as_str)
                        {
                            if !content.is_empty() {
                                out.write_all(content.as_bytes())
                                    .map_err(|e| format!("stdout write failed: {e}"))?;
                                wrote_any = true;
                                ended_with_newline = content.ends_with('\n');
                            }
                        }
                    }
                    if wrote_any && !ended_with_newline {
                        out.write_all(b"\n")
                            .map_err(|e| format!("stdout write failed: {e}"))?;
                        out.flush()
                            .map_err(|e| format!("stdout flush failed: {e}"))?;
                    }
                    if frame.get("cancelled").and_then(Value::as_bool) == Some(true) {
                        return Err("turn cancelled".to_string());
                    }
                    return Ok(());
                }
                "error" if frame_turn == Some(turn_id.as_str()) => {
                    let recoverable = frame
                        .get("recoverable")
                        .and_then(Value::as_bool)
                        .unwrap_or(false);
                    if !recoverable {
                        let code = frame
                            .get("code")
                            .and_then(Value::as_str)
                            .unwrap_or("ERROR");
                        let msg = frame
                            .get("message")
                            .and_then(Value::as_str)
                            .unwrap_or("turn failed");
                        return Err(format!("{code}: {msg}"));
                    }
                }
                _ => {}
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::io::Cursor;
    use std::path::PathBuf;

    #[test]
    fn resolves_socket_path_with_precedence() {
        assert_eq!(
            resolve_socket_path(Some("/tmp/custom.sock"), Some("/run/user/1000"), 1000),
            PathBuf::from("/tmp/custom.sock")
        );
        assert_eq!(
            resolve_socket_path(None, Some("/run/user/1000"), 1000),
            PathBuf::from("/run/user/1000/champo.sock")
        );
        assert_eq!(
            resolve_socket_path(Some(""), Some(""), 1042),
            PathBuf::from("/run/user/1042/champo.sock")
        );
        assert_eq!(
            resolve_socket_path(None, None, 1001),
            PathBuf::from("/run/user/1001/champo.sock")
        );
    }

    #[test]
    fn get_snapshot_captures_snapshot_preceding_response() {
        let server_frames = concat!(
            "{\"type\":\"snapshot\",\"state\":\"IDLE\",\"session_id\":\"sess_1\"}\n",
            "{\"type\":\"response\",\"req_id\":\"ctl-1\",\"ok\":true,\"data\":{}}\n",
        );
        let reader = Cursor::new(server_frames.as_bytes());
        let mut writer = Vec::<u8>::new();
        let mut client = NdjsonClient::new(reader, &mut writer);
        let snap = client.get_snapshot().expect("snapshot should not deadlock");
        assert_eq!(snap["type"], "snapshot");
        assert_eq!(snap["session_id"], "sess_1");
    }

    #[test]
    fn encodes_compact_ndjson_with_trailing_newline() {
        let frame = encode_ndjson(&json!({"op": "ping", "req_id": "ctl-1"})).unwrap();
        assert!(frame.ends_with('\n'));
        assert_eq!(frame.matches('\n').count(), 1);
        let parsed: Value = serde_json::from_str(frame.trim()).unwrap();
        assert_eq!(parsed["op"], "ping");
        assert_eq!(parsed["req_id"], "ctl-1");
    }

    #[test]
    fn correlates_response_skipping_interleaved_events() {
        let server_stream = concat!(
            "{\"type\":\"snapshot\",\"state\":\"IDLE\"}\n",
            "{\"type\":\"state.changed\",\"state\":\"LISTENING\"}\n",
            "{\"type\":\"response\",\"req_id\":\"ctl-99\",\"ok\":true}\n",
            "{\"type\":\"response\",\"req_id\":\"ctl-1\",\"ok\":true,\"data\":{\"pong\":true}}\n"
        );
        let reader = Cursor::new(server_stream.as_bytes());
        let mut writer = Vec::new();
        let mut client = NdjsonClient::new(reader, &mut writer);

        let resp = client.call_op("ping", None).unwrap();
        assert_eq!(resp["req_id"], "ctl-1");
        assert_eq!(resp["ok"], true);
        assert_eq!(resp["data"]["pong"], true);

        let sent = String::from_utf8(writer).unwrap();
        assert!(sent.ends_with('\n'));
        let sent_json: Value = serde_json::from_str(sent.trim()).unwrap();
        assert_eq!(sent_json["op"], "ping");
        assert_eq!(sent_json["req_id"], "ctl-1");
    }

    #[test]
    fn ask_streams_matching_chunks_until_chat_done() {
        let server_stream = concat!(
            "{\"type\":\"snapshot\",\"state\":\"IDLE\"}\n",
            "{\"type\":\"response\",\"req_id\":\"ctl-1\",\"ok\":true,\"data\":{\"turn_id\":\"turn_42\"}}\n",
            "{\"type\":\"chat.chunk\",\"turn_id\":\"turn_other\",\"seq\":1,\"delta\":\"IGNORE\"}\n",
            "{\"type\":\"chat.chunk\",\"turn_id\":\"turn_42\",\"seq\":1,\"delta\":\"Hello \"}\n",
            "{\"type\":\"state.changed\",\"state\":\"PROCESSING\"}\n",
            "{\"type\":\"chat.chunk\",\"turn_id\":\"turn_42\",\"seq\":2,\"delta\":\"Champo!\"}\n",
            "{\"type\":\"chat.done\",\"turn_id\":\"turn_42\",\"cancelled\":false}\n"
        );
        let reader = Cursor::new(server_stream.as_bytes());
        let mut writer = Vec::new();
        let mut out = Vec::new();
        let mut client = NdjsonClient::new(reader, &mut writer);

        client.ask("say hi", &mut out).unwrap();
        assert_eq!(String::from_utf8(out).unwrap(), "Hello Champo!\n");

        let sent = String::from_utf8(writer).unwrap();
        let sent_json: Value = serde_json::from_str(sent.trim()).unwrap();
        assert_eq!(sent_json["op"], "chat.send");
        assert_eq!(sent_json["text"], "say hi");
    }
}
