use champo_proto::{Message, Role};

const CHARS_PER_TOKEN: usize = 4;
const MESSAGE_OVERHEAD_TOKENS: usize = 8;
const COMPACTION_TRIGGER_RATIO: f64 = 0.75;
const MIN_COMPACTABLE_MESSAGES: usize = 4;

#[derive(Debug, Clone)]
pub struct ContextWindow {
    pub messages: Vec<Message>,
    pub summary_block: String,
    pub estimated_tokens: usize,
    pub needs_compaction: bool,
    pub compactable_messages: Vec<Message>,
    pub compact_through_seq: i64,
}

pub fn estimate_tokens(text: &str) -> usize {
    if text.is_empty() {
        return 0;
    }
    text.len().div_ceil(CHARS_PER_TOKEN).max(1)
}

pub fn estimate_message_tokens(message: &Message) -> usize {
    let mut tokens = MESSAGE_OVERHEAD_TOKENS;
    if message.role == Role::User {
        tokens += estimate_tokens(&message.rendered_user_text());
    } else {
        tokens += estimate_tokens(&message.content);
    }
    for tc in &message.tool_calls {
        tokens += estimate_tokens(&tc.name);
        if let Ok(s) = serde_json::to_string(&tc.arguments) {
            tokens += estimate_tokens(&s);
        }
    }
    if message.content.is_empty() {
        if let Some(tr) = &message.tool_result {
            tokens += estimate_tokens(&tr.content);
        }
    }
    let imgs = message.image_attachments();
    if !imgs.is_empty() {
        tokens += 256 * imgs.len();
    }
    tokens
}

fn truncate_text(text: &str, max_chars: usize) -> String {
    let char_count = text.chars().count();
    if max_chars == 0 || char_count <= max_chars {
        return text.to_string();
    }
    let head_len = ((max_chars as f64) * 0.65) as usize;
    let head_len = head_len.max(1);
    let tail_len = max_chars.saturating_sub(head_len).max(1);
    let omitted = char_count.saturating_sub(head_len + tail_len);
    let head: String = text.chars().take(head_len).collect();
    let tail: String = text
        .chars()
        .skip(char_count.saturating_sub(tail_len))
        .collect();
    format!("{head}\n... [truncated {omitted} chars from earlier tool output] ...\n{tail}")
}

pub fn prune_old_tool_outputs(
    messages: &[Message],
    protect_recent: usize,
    max_tool_chars: usize,
) -> Vec<Message> {
    if messages.is_empty() || max_tool_chars == 0 {
        return messages.to_vec();
    }
    let cutoff = messages.len().saturating_sub(protect_recent);
    messages
        .iter()
        .enumerate()
        .map(|(idx, msg)| {
            if idx < cutoff && msg.role == Role::Tool {
                let raw = if !msg.content.is_empty() {
                    msg.content.as_str()
                } else {
                    msg.tool_result
                        .as_ref()
                        .map(|tr| tr.content.as_str())
                        .unwrap_or("")
                };
                if raw.chars().count() > max_tool_chars {
                    let shortened = truncate_text(raw, max_tool_chars);
                    let mut cloned = msg.clone();
                    cloned.content = shortened.clone();
                    if let Some(ref mut tr) = cloned.tool_result {
                        tr.content = shortened;
                    }
                    return cloned;
                }
            }
            msg.clone()
        })
        .collect()
}

fn group_turns(messages: &[Message]) -> Vec<Vec<Message>> {
    let mut groups: Vec<Vec<Message>> = Vec::new();
    let mut current: Vec<Message> = Vec::new();
    for msg in messages {
        if msg.role == Role::User && !current.is_empty() {
            groups.push(std::mem::take(&mut current));
        }
        current.push(msg.clone());
    }
    if !current.is_empty() {
        groups.push(current);
    }
    groups
}

fn format_summary_block(summary: &str) -> String {
    let cleaned = summary.trim();
    if cleaned.is_empty() {
        return String::new();
    }
    format!(
        "[Earlier Conversation Summary]\n{cleaned}\nUse this summary together with the recent messages below to maintain seamless continuity across the thread."
    )
}

pub fn build_request_context(
    messages: &[Message],
    session_summary: &str,
    summary_through_seq: i64,
    max_tokens: usize,
    recent_messages: usize,
    tool_output_max_chars: usize,
) -> ContextWindow {
    if messages.is_empty() {
        return ContextWindow {
            messages: Vec::new(),
            summary_block: String::new(),
            estimated_tokens: 0,
            needs_compaction: false,
            compactable_messages: Vec::new(),
            compact_through_seq: 0,
        };
    }

    let cleaned_summary = session_summary.trim();
    let mut use_summary = !cleaned_summary.is_empty() && summary_through_seq > 0;
    let uncovered: Vec<Message> = if use_summary {
        let filtered: Vec<Message> = messages
            .iter()
            .filter(|m| m.seq > summary_through_seq)
            .cloned()
            .collect();
        if filtered.is_empty() {
            use_summary = false;
            vec![messages.last().unwrap().clone()]
        } else {
            filtered
        }
    } else {
        messages.to_vec()
    };

    let summary_block = if use_summary {
        format_summary_block(cleaned_summary)
    } else {
        String::new()
    };
    let summary_tokens = estimate_tokens(&summary_block);

    let pruned = prune_old_tool_outputs(&uncovered, recent_messages, tool_output_max_chars);
    let mut total_tokens = summary_tokens
        + pruned
            .iter()
            .map(estimate_message_tokens)
            .sum::<usize>();

    let compact_threshold = ((max_tokens as f64) * COMPACTION_TRIGGER_RATIO).max(1.0) as usize;
    let mut compactable: Vec<Message> = Vec::new();
    let mut compact_through_seq: i64 = 0;

    if total_tokens >= compact_threshold && pruned.len() > recent_messages {
        let groups = group_turns(&pruned);
        if groups.len() > 1 {
            let mut kept_tail = 0usize;
            let mut split_idx = groups.len() - 1;
            for g_idx in (1..groups.len()).rev() {
                kept_tail += groups[g_idx].len();
                split_idx = g_idx;
                if kept_tail >= recent_messages {
                    break;
                }
            }
            let older: Vec<Message> = groups[..split_idx].iter().flatten().cloned().collect();
            if older.len() >= MIN_COMPACTABLE_MESSAGES {
                compact_through_seq = older.last().map(|m| m.seq).unwrap_or(0);
                compactable = older;
            }
        }
    }

    let mut final_messages = pruned;
    if total_tokens > max_tokens && final_messages.len() > 1 {
        let groups = group_turns(&final_messages);
        let mut kept_groups: Vec<Vec<Message>> = Vec::new();
        let mut running_tokens = summary_tokens;
        for grp in groups.into_iter().rev() {
            let grp_tokens: usize = grp.iter().map(estimate_message_tokens).sum();
            if kept_groups.is_empty() || running_tokens + grp_tokens <= max_tokens {
                kept_groups.push(grp);
                running_tokens += grp_tokens;
            } else {
                break;
            }
        }
        kept_groups.reverse();
        final_messages = kept_groups.into_iter().flatten().collect();
        total_tokens = running_tokens;
    }

    let needs_compaction = !compactable.is_empty();
    ContextWindow {
        messages: final_messages,
        summary_block,
        estimated_tokens: total_tokens,
        needs_compaction,
        compactable_messages: compactable,
        compact_through_seq,
    }
}

pub fn build_compaction_prompt(existing_summary: &str, messages: &[Message]) -> String {
    let mut lines = Vec::with_capacity(messages.len());
    for msg in messages {
        let role_label = msg.role.as_str().to_uppercase();
        let mut body = if msg.role == Role::User {
            msg.rendered_user_text()
        } else if !msg.content.is_empty() {
            msg.content.clone()
        } else {
            msg.tool_result
                .as_ref()
                .map(|tr| tr.content.clone())
                .unwrap_or_default()
        };
        body = body.trim().to_string();
        if body.is_empty() && !msg.tool_calls.is_empty() {
            let names: Vec<&str> = msg.tool_calls.iter().map(|tc| tc.name.as_str()).collect();
            body = format!("[called tools: {}]", names.join(", "));
        }
        if body.chars().count() > 1500 {
            body = truncate_text(&body, 1500);
        }
        lines.push(format!("{role_label}: {body}"));
    }
    let transcript = lines.join("\n");
    let prior = if existing_summary.trim().is_empty() {
        String::new()
    } else {
        format!("Existing summary so far:\n{}\n\n", existing_summary.trim())
    };
    format!(
        "{prior}New conversation messages to fold into the summary:\n{transcript}\n\n\
         Write an updated, concise factual summary of the conversation in bullet points \
         (under 300 words). Preserve: the active topic, exact commands/tools/files/code \
         symbols discussed, decisions made, user constraints or preferences mentioned, \
         and any unresolved follow-up items. Output ONLY the summary bullets."
    )
}
