//! Semantic end-of-prompt detection & custom voice trigger phrase stripping.
//!
//! Used during push-to-talk brief pauses (~600ms) and finalization so Champo can:
//! 1. Immediately finalize & strip custom user sign-off commands ("cook that",
//!    "do that", "please brother", "go ahead", "send it", etc.).
//! 2. Recognize complete questions/statements and finalize promptly.
//! 3. Wait patiently through mid-thought pauses (e.g. ending in "and", "like", "uh").

/// Built-in custom end-of-prompt trigger phrases (matched case-insensitively at the end of a prompt).
pub const DEFAULT_END_PHRASES: &[&str] = &[
    "cook that",
    "cook it",
    "champo cook",
    "do that",
    "please brother",
    "please bro",
    "thanks brother",
    "thanks bro",
    "go ahead",
    "send it",
    "answer that",
    "check that",
    "let's go",
];

/// Trailing words indicating the speaker paused mid-thought rather than finished their question.
const INCOMPLETE_TAIL_WORDS: &[&str] = &[
    "and", "or", "but", "so", "because", "if", "when", "while", "that", "which", "who",
    "like", "uh", "um", "umm", "uhh", "erm", "hmm", "wait", "actually", "basically",
    "the", "a", "an", "to", "for", "with", "in", "on", "of", "about", "into", "from",
    "my", "your", "this", "these", "those",
];

/// Auxiliaries that are dangling without terminal `?` (e.g. "can you..." pause) but valid
/// at the end of an explicit question ("What can I do?", "Who do you think it is?").
const DANGLING_AUXILIARY_WORDS: &[&str] = &[
    "is", "are", "was", "were", "can", "could", "would", "should", "will", "do", "does", "did",
];

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum EndOfTurnDecision {
    /// Matched a custom trigger phrase (e.g., "cook that") — finalize immediately with cleaned prompt.
    TriggerPhrase { cleaned_prompt: String, matched: String },
    /// Transcript looks like a complete question or statement — finalize promptly.
    Complete { cleaned_prompt: String },
    /// Transcript looks cut off mid-thought — keep listening a bit longer.
    WaitForMore,
}

fn normalize_word(raw: &str) -> String {
    let normalized = raw.replace(['\u{2019}', '\u{2018}'], "'");
    normalized
        .trim_matches(|c: char| !c.is_alphanumeric())
        .to_lowercase()
}

/// Strip a trailing custom end-of-prompt trigger phrase if present.
/// Returns `Some((cleaned_prompt, matched_phrase))` when a trigger matched.
pub fn strip_end_trigger(text: &str, custom_phrases: &[String]) -> Option<(String, String)> {
    let trimmed = text.trim();
    if trimmed.is_empty() {
        return None;
    }

    // Tokenize with byte offsets so we preserve original casing/punctuation of the remaining prompt.
    let mut tokens: Vec<(usize, usize, String)> = Vec::new();
    let mut in_tok = false;
    let mut start = 0usize;
    for (idx, ch) in trimmed.char_indices() {
        if ch.is_whitespace() {
            if in_tok {
                let norm = normalize_word(&trimmed[start..idx]);
                if !norm.is_empty() {
                    tokens.push((start, idx, norm));
                }
                in_tok = false;
            }
        } else if !in_tok {
            start = idx;
            in_tok = true;
        }
    }
    if in_tok {
        let norm = normalize_word(&trimmed[start..]);
        if !norm.is_empty() {
            tokens.push((start, trimmed.len(), norm));
        }
    }
    if tokens.is_empty() {
        return None;
    }

    let candidates: Vec<&str> = if custom_phrases.is_empty() {
        DEFAULT_END_PHRASES.to_vec()
    } else {
        custom_phrases.iter().map(String::as_str).collect()
    };

    let mut best_match: Option<(usize, usize, String)> = None;
    for phrase in candidates {
        let phrase_words: Vec<String> = phrase
            .split_whitespace()
            .map(normalize_word)
            .filter(|w| !w.is_empty())
            .collect();
        if phrase_words.is_empty() || phrase_words.len() > tokens.len() {
            continue;
        }
        let tail_start = tokens.len() - phrase_words.len();
        let matches = tokens[tail_start..]
            .iter()
            .zip(phrase_words.iter())
            .all(|((_, _, t), p)| t == p);
        if matches {
            let replace = best_match
                .as_ref()
                .is_none_or(|(best_len, _, _)| phrase_words.len() > *best_len);
            if replace {
                best_match = Some((phrase_words.len(), tokens[tail_start].0, phrase.to_string()));
            }
        }
    }
    if let Some((_, cut_byte, matched)) = best_match {
        let remaining = trimmed[..cut_byte]
            .trim_end_matches(|c: char| {
                c.is_whitespace() || matches!(c, ',' | ';' | ':' | '-' | '—' | '–')
            })
            .trim()
            .to_string();
        return Some((remaining, matched));
    }
    None
}

/// Evaluate a mid-recording pause transcript to decide whether to finalize immediately
/// or keep listening for the rest of the user's thought.
pub fn evaluate_pause_transcript(text: &str, custom_phrases: &[String]) -> EndOfTurnDecision {
    let trimmed = text.trim();
    if trimmed.is_empty() {
        return EndOfTurnDecision::WaitForMore;
    }

    if let Some((cleaned, matched)) = strip_end_trigger(trimmed, custom_phrases) {
        return EndOfTurnDecision::TriggerPhrase {
            cleaned_prompt: cleaned,
            matched,
        };
    }

    // Trailing ellipsis explicitly signals a hesitant pause.
    if trimmed.ends_with("...") || trimmed.ends_with('…') || trimmed.ends_with(',') || trimmed.ends_with('-') {
        return EndOfTurnDecision::WaitForMore;
    }

    let words: Vec<String> = trimmed
        .split_whitespace()
        .map(normalize_word)
        .filter(|w| !w.is_empty())
        .collect();
    if words.len() < 2 {
        return EndOfTurnDecision::WaitForMore;
    }

    if let Some(last) = words.last() {
        if INCOMPLETE_TAIL_WORDS.contains(&last.as_str()) {
            return EndOfTurnDecision::WaitForMore;
        }
        if DANGLING_AUXILIARY_WORDS.contains(&last.as_str())
            && !(trimmed.ends_with('?') && words.len() >= 3)
        {
            return EndOfTurnDecision::WaitForMore;
        }
    }

    // Complete terminal punctuation (? / ! / .) with a non-dangling last word.
    if trimmed.ends_with('?') || trimmed.ends_with('!') || (trimmed.ends_with('.') && words.len() >= 3) {
        return EndOfTurnDecision::Complete {
            cleaned_prompt: trimmed.to_string(),
        };
    }

    EndOfTurnDecision::WaitForMore
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn strips_custom_end_triggers_and_preserves_clean_prompt() {
        let cases = [
            ("What's the weather today, cook that.", "What's the weather today", "cook that"),
            ("Check my unread emails please brother!", "Check my unread emails", "please brother"),
            ("Can you edit values in a dict? Do that", "Can you edit values in a dict?", "do that"),
            ("Explain Python closures — go ahead.", "Explain Python closures", "go ahead"),
        ];
        for (input, expected_clean, expected_match) in cases {
            match evaluate_pause_transcript(input, &[]) {
                EndOfTurnDecision::TriggerPhrase { cleaned_prompt, matched } => {
                    assert_eq!(cleaned_prompt, expected_clean, "input: {input}");
                    assert_eq!(matched, expected_match, "input: {input}");
                }
                other => panic!("expected TriggerPhrase for {input:?}, got {other:?}"),
            }
        }
    }

    #[test]
    fn recognizes_complete_questions_and_waits_on_mid_thought_pauses() {
        assert_eq!(
            evaluate_pause_transcript("What's the weather today?", &[]),
            EndOfTurnDecision::Complete {
                cleaned_prompt: "What's the weather today?".into()
            }
        );
        assert_eq!(
            evaluate_pause_transcript("Can you check if Python dicts can...", &[]),
            EndOfTurnDecision::WaitForMore
        );
        assert_eq!(
            evaluate_pause_transcript("Can you tell me about and", &[]),
            EndOfTurnDecision::WaitForMore
        );
        assert_eq!(
            evaluate_pause_transcript("Wait", &[]),
            EndOfTurnDecision::WaitForMore
        );
    }

    #[test]
    fn supports_user_configured_custom_phrases() {
        let custom = vec!["execute boss".to_string()];
        assert_eq!(
            evaluate_pause_transcript("check the weather execute boss", &custom),
            EndOfTurnDecision::TriggerPhrase {
                cleaned_prompt: "check the weather".into(),
                matched: "execute boss".into(),
            }
        );

        // Curly apostrophe and longest-match preference.
        let overlapping = vec!["go".to_string(), "let's go".to_string()];
        assert_eq!(
            evaluate_pause_transcript("check the weather let\u{2019}s go!", &overlapping),
            EndOfTurnDecision::TriggerPhrase {
                cleaned_prompt: "check the weather".into(),
                matched: "let's go".into(),
            }
        );

        // Complete question ending in an auxiliary verb with `?`.
        assert_eq!(
            evaluate_pause_transcript("What can I do?", &[]),
            EndOfTurnDecision::Complete {
                cleaned_prompt: "What can I do?".into(),
            }
        );
    }
}
