"""Context window assembly, tool-output pruning, and rolling thread compaction."""

from __future__ import annotations

import json
from dataclasses import dataclass

from champo.core.models import Message, Role

_CHARS_PER_TOKEN = 4
_MESSAGE_OVERHEAD_TOKENS = 8
_COMPACTION_TRIGGER_RATIO = 0.75
_MIN_COMPACTABLE_MESSAGES = 4


@dataclass(frozen=True)
class ContextWindow:
    """Prepared per-request message history and compaction metadata."""

    messages: list[Message]
    summary_block: str
    estimated_tokens: int
    needs_compaction: bool
    compactable_messages: list[Message]
    compact_through_seq: int


def estimate_tokens(text: str) -> int:
    """Fast deterministic token estimator (~4 chars/token)."""
    if not text:
        return 0
    return max(1, (len(text) + _CHARS_PER_TOKEN - 1) // _CHARS_PER_TOKEN)


def estimate_message_tokens(message: Message) -> int:
    """Estimate token footprint of a single message including tool calls/attachments."""
    tokens = _MESSAGE_OVERHEAD_TOKENS
    if message.role is Role.USER:
        tokens += estimate_tokens(message.rendered_user_text())
    else:
        tokens += estimate_tokens(message.content)
    for tc in message.tool_calls:
        tokens += estimate_tokens(tc.name) + estimate_tokens(
            json.dumps(tc.arguments, ensure_ascii=False, sort_keys=True)
        )
    if message.tool_result is not None and not message.content:
        tokens += estimate_tokens(message.tool_result.content)
    if message.image_attachments():
        tokens += 256 * len(message.image_attachments())
    return tokens


def _truncate_text(text: str, max_chars: int) -> str:
    if max_chars <= 0 or len(text) <= max_chars:
        return text
    head_len = max(1, int(max_chars * 0.65))
    tail_len = max(1, max_chars - head_len)
    omitted = len(text) - head_len - tail_len
    return (
        f"{text[:head_len]}\n"
        f"... [truncated {omitted} chars from earlier tool output] ...\n"
        f"{text[-tail_len:]}"
    )


def prune_old_tool_outputs(
    messages: list[Message],
    *,
    protect_recent: int,
    max_tool_chars: int,
) -> list[Message]:
    """Compress bulky Role.TOOL outputs older than the recent tail."""
    if not messages or max_tool_chars <= 0:
        return list(messages)
    cutoff = max(0, len(messages) - max(0, protect_recent))
    pruned: list[Message] = []
    for idx, msg in enumerate(messages):
        if idx < cutoff and msg.role is Role.TOOL:
            raw_content = msg.content or (
                msg.tool_result.content if msg.tool_result is not None else ""
            )
            if len(raw_content) > max_tool_chars:
                shortened = _truncate_text(raw_content, max_tool_chars)
                updated_result = (
                    msg.tool_result.model_copy(update={"content": shortened}, deep=True)
                    if msg.tool_result is not None
                    else None
                )
                pruned.append(
                    msg.model_copy(
                        update={"content": shortened, "tool_result": updated_result},
                        deep=False,
                    )
                )
                continue
        pruned.append(msg)
    return pruned


def _group_turns(messages: list[Message]) -> list[list[Message]]:
    """Group messages into atomic turn chunks starting at Role.USER boundaries.

    Keeping assistant tool-call messages paired with their following Role.TOOL results
    prevents ever sending orphaned tool outputs to any provider API.
    """
    groups: list[list[Message]] = []
    current: list[Message] = []
    for msg in messages:
        if msg.role is Role.USER and current:
            groups.append(current)
            current = [msg]
        else:
            current.append(msg)
    if current:
        groups.append(current)
    return groups


def _format_summary_block(summary: str) -> str:
    cleaned = summary.strip()
    if not cleaned:
        return ""
    return (
        "[Earlier Conversation Summary]\n"
        f"{cleaned}\n"
        "Use this summary together with the recent messages below to maintain seamless "
        "continuity across the thread."
    )


def build_request_context(
    messages: list[Message],
    *,
    session_summary: str = "",
    summary_through_seq: int = 0,
    max_tokens: int = 24_000,
    recent_messages: int = 12,
    tool_output_max_chars: int = 1_200,
) -> ContextWindow:
    """Assemble a budget-aware request window with summary, pruning, and safe fallback trim."""
    if not messages:
        return ContextWindow(
            messages=[],
            summary_block="",
            estimated_tokens=0,
            needs_compaction=False,
            compactable_messages=[],
            compact_through_seq=0,
        )

    cleaned_summary = session_summary.strip()
    use_summary = bool(cleaned_summary and summary_through_seq > 0)
    if use_summary:
        uncovered = [m for m in messages if m.seq > summary_through_seq]
        # Never drop everything; if summary watermark somehow covers all messages, keep the tail.
        if not uncovered:
            uncovered = [messages[-1]]
            use_summary = False
    else:
        uncovered = list(messages)

    summary_block = _format_summary_block(cleaned_summary) if use_summary else ""
    summary_tokens = estimate_tokens(summary_block) if summary_block else 0

    pruned = prune_old_tool_outputs(
        uncovered,
        protect_recent=recent_messages,
        max_tool_chars=tool_output_max_chars,
    )

    total_tokens = summary_tokens + sum(estimate_message_tokens(m) for m in pruned)

    # Identify whether background compaction should run after this turn.
    compact_threshold = max(1, int(max_tokens * _COMPACTION_TRIGGER_RATIO))
    compactable: list[Message] = []
    compact_through_seq = 0
    if total_tokens >= compact_threshold and len(pruned) > recent_messages:
        groups = _group_turns(pruned)
        if len(groups) > 1:
            kept_tail_count = 0
            split_group_idx = len(groups) - 1
            for g_idx in range(len(groups) - 1, 0, -1):
                kept_tail_count += len(groups[g_idx])
                split_group_idx = g_idx
                if kept_tail_count >= recent_messages:
                    break
            candidate_older = [m for grp in groups[:split_group_idx] for m in grp]
            if len(candidate_older) >= _MIN_COMPACTABLE_MESSAGES:
                compactable = candidate_older
                compact_through_seq = candidate_older[-1].seq

    # Deterministic safety trim if still over max_tokens (keeps latest turn intact).
    final_messages = list(pruned)
    if total_tokens > max_tokens and len(final_messages) > 1:
        groups = _group_turns(final_messages)
        kept_groups: list[list[Message]] = []
        running_tokens = summary_tokens
        for grp in reversed(groups):
            grp_tokens = sum(estimate_message_tokens(m) for m in grp)
            if not kept_groups or running_tokens + grp_tokens <= max_tokens:
                kept_groups.append(grp)
                running_tokens += grp_tokens
            else:
                break
        kept_groups.reverse()
        final_messages = [m for grp in kept_groups for m in grp]
        total_tokens = running_tokens

    return ContextWindow(
        messages=final_messages,
        summary_block=summary_block,
        estimated_tokens=total_tokens,
        needs_compaction=bool(compactable),
        compactable_messages=compactable,
        compact_through_seq=compact_through_seq,
    )


def build_compaction_prompt(existing_summary: str, messages: list[Message]) -> str:
    """Build the summarization prompt for rolling thread compaction."""
    lines: list[str] = []
    for msg in messages:
        role_label = msg.role.value.upper()
        body = (
            msg.rendered_user_text()
            if msg.role is Role.USER
            else (msg.content or (msg.tool_result.content if msg.tool_result else ""))
        ).strip()
        if not body and msg.tool_calls:
            names = ", ".join(tc.name for tc in msg.tool_calls)
            body = f"[called tools: {names}]"
        if len(body) > 1500:
            body = _truncate_text(body, 1500)
        lines.append(f"{role_label}: {body}")

    transcript = "\n".join(lines)
    prior_section = (
        f"Existing summary so far:\n{existing_summary.strip()}\n\n"
        if existing_summary.strip()
        else ""
    )
    return (
        f"{prior_section}"
        "New conversation messages to fold into the summary:\n"
        f"{transcript}\n\n"
        "Write an updated, concise factual summary of the conversation in bullet points "
        "(under 300 words). Preserve: the active topic, exact commands/tools/files/code "
        "symbols discussed, decisions made, user constraints or preferences mentioned, "
        "and any unresolved follow-up items. Output ONLY the summary bullets."
    )
