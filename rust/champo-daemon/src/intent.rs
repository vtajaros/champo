//! Zero-latency turn-intent classification and response-shaping directives.
//!
//! Classifies each user turn (fresh per turn, no extra LLM call) so the harness can:
//! 1. Keep yes/no, syntax lookup, casual, and voice replies concise and answer-first.
//! 2. Escalate explicitly deep, comparative, debugging, or multi-line code turns.
//! 3. Inform model routing and provider reasoning-effort settings.

use crate::providers::ReasoningEffort;
use regex::Regex;
use std::collections::BTreeMap;
use std::sync::OnceLock;

/// Per-turn response depth / formatting tier.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum TurnIntent {
    /// Polar / confirmation / either-or question.
    YesNo,
    /// Short factual, syntax, shortcut, or quick how-to lookup.
    QuickLookup,
    /// Short banter, greeting, reaction, or casual 1-liner.
    Casual,
    /// Multi-part, analytical, comparative, code-review, debugging, or explicitly deep turn.
    Deep,
}

impl TurnIntent {
    pub fn as_str(&self) -> &'static str {
        match self {
            Self::YesNo => "yes_no",
            Self::QuickLookup => "quick_lookup",
            Self::Casual => "casual",
            Self::Deep => "deep",
        }
    }
}

/// Optional persistent baseline stored in the SQLite `preferences` table under `response_style`.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum ResponseStylePref {
    Concise,
    Balanced,
    Detailed,
}

impl ResponseStylePref {
    pub fn parse(raw: &str) -> Option<Self> {
        match raw.trim().to_ascii_lowercase().as_str() {
            "concise" | "short" | "brief" | "terse" => Some(Self::Concise),
            "balanced" | "normal" | "default" | "standard" => Some(Self::Balanced),
            "detailed" | "verbose" | "deep" | "thorough" => Some(Self::Detailed),
            _ => None,
        }
    }

    pub fn from_preferences(prefs: &BTreeMap<String, String>) -> Option<Self> {
        prefs.get("response_style").and_then(|v| Self::parse(v))
    }
}

/// Complete per-turn shaping plan derived deterministically before calling a provider.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct TurnStylePlan {
    pub intent: TurnIntent,
    pub explicit_override: Option<TurnIntent>,
    pub voice_mode: bool,
    pub response_style_pref: Option<ResponseStylePref>,
}

impl TurnStylePlan {
    pub fn is_deep(&self) -> bool {
        self.intent == TurnIntent::Deep
    }

    /// Suggested Groq `reasoning_effort` for models that support it (e.g. `openai/gpt-oss-*`).
    pub fn groq_reasoning_effort(&self) -> ReasoningEffort {
        if self.voice_mode {
            return ReasoningEffort::Low;
        }
        match self.intent {
            TurnIntent::Deep => ReasoningEffort::Medium,
            TurnIntent::YesNo | TurnIntent::QuickLookup | TurnIntent::Casual => {
                ReasoningEffort::Low
            }
        }
    }

    /// Build the dynamic per-turn `[Response Guidance]` block appended to the system prompt.
    pub fn prompt_directive(&self) -> String {
        let mut lines: Vec<&'static str> = Vec::with_capacity(6);
        lines.push("[Turn Response Guidance]");

        if self.voice_mode {
            lines.push(
                "- Voice/TTS turn: reply in 1–3 plain spoken sentences and answer immediately.",
            );
            lines.push(
                "- Use zero Markdown tables, headings, bullet lists, dividers, or code fences.",
            );
            if self.intent == TurnIntent::YesNo {
                lines.push("- Lead the first sentence directly with Yes, No, or It depends.");
            }
            lines.push("- Stop cleanly once answered; no sign-off filler.");
            return lines.join("\n");
        }

        match self.intent {
            TurnIntent::YesNo => {
                lines.push(
                    "- Turn type: Yes/No question. Lead sentence 1 directly with **Yes**, **No**, or **Depends** plus the direct answer.",
                );
                lines.push(
                    "- Keep the entire reply to 1–3 concise sentences and at most 1 tiny example if it clarifies the point.",
                );
                lines.push(
                    "- Do NOT use `###` headings, `---` dividers, Markdown tables, or multi-section breakdowns.",
                );
            }
            TurnIntent::QuickLookup => {
                lines.push(
                    "- Turn type: Quick lookup. Give the direct answer or single best snippet immediately.",
                );
                lines.push(
                    "- Keep explanation to 1–3 concise sentences and at most 1 short example; skip alternative-method tables, `###` headings, and `---` dividers.",
                );
            }
            TurnIntent::Casual => {
                lines.push(
                    "- Turn type: Casual chat. Reply naturally in 1–2 brief sentences with no headings, bullets, or tables.",
                );
            }
            TurnIntent::Deep => {
                lines.push(
                    "- Turn type: Detailed / analytical request. Still lead with the direct conclusion or verdict first, then provide a clear, scannable breakdown.",
                );
                lines.push(
                    "- Short `###` headings, concise bullets with **bold labels**, and compact tables (2–4 columns) are welcome when comparing or reviewing multi-part material.",
                );
            }
        }

        if self.explicit_override.is_none() {
            match self.response_style_pref {
                Some(ResponseStylePref::Concise) => {
                    lines.push(
                        "- Saved preference (`response_style: concise`): stay extra tight (1–2 sentences unless code requires a few more lines).",
                    );
                }
                Some(ResponseStylePref::Detailed) if self.intent != TurnIntent::Deep => {
                    lines.push(
                        "- Saved preference (`response_style: detailed`): after giving the direct answer in sentence 1, include a brief extra paragraph or second example if genuinely helpful.",
                    );
                }
                _ => {}
            }
        }

        lines.push("- Stop cleanly once the question is answered—no sign-off offers like 'Let me know if you want more examples!'.");
        lines.join("\n")
    }
}

const EXPLICIT_YES_NO_CUES: &[&str] = &[
    "just yes or no",
    "yes or no",
    "simple yes or no",
];

const EXPLICIT_BRIEF_CUES: &[&str] = &[
    "short answer",
    "quick answer",
    "keep it short",
    "keep it brief",
    "briefly",
    "in short",
    "tldr",
    "tl;dr",
    "one sentence",
    "1 sentence",
    "in simple terms",
    "eli5",
    "don't overexplain",
    "dont overexplain",
    "no long explanation",
];

const EXPLICIT_DEEP_CUES: &[&str] = &[
    "explain in detail",
    "in detail",
    "deep dive",
    "deep analysis",
    "step by step",
    "step-by-step",
    "walk me through",
    "comprehensive",
    "thoroughly",
    "elaborate",
    "go deeper",
    "more detail",
    "more details",
    "more examples",
    "give me examples",
    "teach me",
    "rate this code",
    "review this code",
    "code review",
    "difference between",
    "pros and cons",
    "trade-off",
    "tradeoff",
    "architecture",
    "architectural",
    "refactor plan",
    "root cause",
    "compare ",
    "critique",
    "design document",
    "formal proof",
    "essay",
];

const DEBUG_DEEP_CUES: &[&str] = &[
    "traceback (most recent call last)",
    "stacktrace",
    "stack trace",
    "segfault",
    "whats the error",
    "what's the error",
    "fix this code",
    "debug this",
    "my problem is",
    "doesn't work",
    "doesnt work",
    "not working",
];

fn deep_followup_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| {
        Regex::new(
            r"(?i)^\s*(why\??|how\s+come\??|how\s+does\s+that\s+work\??|elaborate\b|expand\b|go\s+on\b|tell\s+me\s+more\b|explain\s+(more|further|that|why)\b|more\s+(examples?|details?|info)\b|what\s+do\s+you\s+mean\??)\s*$",
        )
        .unwrap()
    })
}

fn action_request_after_can_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| {
        Regex::new(
            r"(?i)^\s*(?:(?:hey|yo|bro|brother|champo|please|wait|so|ok|okay)[,\s]+)*(?:can|could|will|would)\s+you\s+(?:please\s+)?(?:tell|show|give|teach|explain|write|make|create|build|generate|check|search|find|open|launch|run|set|play|stop|remind|summarize|summarise|translate|list|read|rate|review|debug|fix|help|send|fetch|look\s+up)\b",
        )
        .unwrap()
    })
}

fn leading_polar_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| {
        Regex::new(
            r"(?i)^\s*(?:(?:hey|yo|bro|brother|champo|wait|so|then|well|ok|okay|um|uh|actually)[,\s]+)*(?:is|are|was|were|am|do|does|did|can|could|will|would|should|has|have|had|isn't|aren't|wasn't|weren't|doesn't|don't|didn't|can't|couldn't|won't|wouldn't|shouldn't|isnt|arent|doesnt|dont|didnt|cant|wont|shouldnt)\b",
        )
        .unwrap()
    })
}

fn embedded_polar_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| {
        Regex::new(
            r"(?i)(?:\b(?:right|correct|true|valid|possible)\s*\?\s*$|\bor\s+(?:not|no)\b|\bam\s+i\s+(?:right|wrong|remembering)\b|\b(?:do|does|did|can|could|should|would|will|is|are)\s+(?:you|i|we|it|this|that|they|there|python|rust|vim|nvim)\b[^?!]{2,90}\?\s*$)",
        )
        .unwrap()
    })
}

fn leading_wh_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| {
        Regex::new(
            r"(?i)^\s*(?:(?:hey|yo|bro|brother|champo|wait|so|then|ok|okay)[,\s]+)*(?:how|what|what's|whats|which|where|where's|wheres|when|who|why|give\s+me|show\s+me|shortcut|syntax|logic|getting)\b",
        )
        .unwrap()
    })
}

fn quick_lookup_cue_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| {
        Regex::new(
            r"(?i)\b(?:how\s+to|how\s+do\s+i|shortcut|syntax|format|command|check\s+if|convert|turn\s+.*into|email|emails|inbox|weather|remind|system\s+summary|volume|brightness|model\s+are\s+you)\b",
        )
        .unwrap()
    })
}

fn polar_indirect_if_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| {
        Regex::new(
            r"(?i)^\s*(?:(?:hey|yo|bro|brother|champo|please|wait|so|ok|okay)[,\s]+)*(?:can|could|will|would)\s+you\s+(?:please\s+)?(?:tell\s+me|check|confirm|verify|let\s+me\s+know)\s+(?:if|whether)\b",
        )
        .unwrap()
    })
}

fn non_question_imperative_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| {
        Regex::new(
            r"(?i)^\s*(?:(?:hey|yo|bro|brother|champo|please|ok|okay)[,\s]+)*(?:do\s+not\b|don't\s+(?:overexplain|explain|forget|worry|bother|hesitate|ever|use|make|include|add|give|write|show|tell|answer|mention|output|print|repeat)\b|dont\s+(?:overexplain|explain|forget|worry|bother|hesitate|ever|use|make|include|add|give|write|show|tell|answer|mention|output|print|repeat)\b|have\s+(?:a\s+|an\s+|fun\b|some\b|good\b|great\b|nice\b)|will\s+do\b)",
        )
        .unwrap()
    })
}

fn looks_like_yes_no(trimmed: &str, lower: &str) -> bool {
    if polar_indirect_if_re().is_match(trimmed) {
        return true;
    }
    if action_request_after_can_re().is_match(trimmed) {
        return false;
    }
    if !trimmed.ends_with('?') && non_question_imperative_re().is_match(trimmed) {
        return false;
    }
    if leading_polar_re().is_match(trimmed) {
        return true;
    }
    if !leading_wh_re().is_match(trimmed) && embedded_polar_re().is_match(trimmed) {
        return true;
    }
    // Hypothesis-check follow-ups like "then for a sentence like X, the first iteration is A...?"
    if !leading_wh_re().is_match(trimmed)
        && trimmed.ends_with('?')
        && (lower.starts_with("then ")
            || lower.starts_with("so ")
            || lower.starts_with("wait "))
    {
        return true;
    }
    false
}

fn looks_like_pasted_code_or_long(trimmed: &str, lower: &str) -> bool {
    let char_len = trimmed.chars().count();
    let line_count = trimmed.lines().count();
    if trimmed.contains("```") {
        return true;
    }
    if char_len >= 340 {
        return true;
    }
    if line_count >= 4 && char_len >= 60 {
        return true;
    }
    if DEBUG_DEEP_CUES.iter().any(|c| lower.contains(c)) && char_len >= 45 {
        return true;
    }
    false
}

fn is_cue_boundary(ch: Option<char>) -> bool {
    match ch {
        None => true,
        Some(c) => !c.is_alphanumeric() && c != '-' && c != '_',
    }
}

fn contains_unnegated_cue(lower: &str, cue: &str) -> bool {
    let cue_trimmed = cue.trim_end();
    let require_trailing_space = cue.ends_with(' ');
    let mut start = 0;
    while let Some(rel) = lower[start..].find(cue_trimmed) {
        let pos = start + rel;
        let end = pos + cue_trimmed.len();
        let before_ch = lower[..pos].chars().next_back();
        let after_ch = lower[end..].chars().next();

        let boundary_ok = if require_trailing_space {
            is_cue_boundary(before_ch) && after_ch.is_some_and(char::is_whitespace)
        } else {
            is_cue_boundary(before_ch) && is_cue_boundary(after_ch)
        };

        if boundary_ok {
            let prefix = lower[..pos].trim_end();
            let negated = prefix.ends_with("don't")
                || prefix.ends_with("dont")
                || prefix.ends_with("do not")
                || prefix.ends_with("not")
                || prefix.ends_with("no")
                || prefix.ends_with("without")
                || prefix.ends_with("never")
                || prefix.ends_with("don't explain")
                || prefix.ends_with("don't answer")
                || prefix.ends_with("do not explain")
                || prefix.ends_with("do not answer");

            // Guard adjective uses of "elaborate" (e.g., "an elaborate setup", "very elaborate plan").
            let adjective_elaborate = cue_trimmed == "elaborate"
                && (prefix.ends_with("an")
                    || prefix.ends_with("the")
                    || prefix.ends_with("this")
                    || prefix.ends_with("that")
                    || prefix.ends_with("very")
                    || prefix.ends_with("quite")
                    || prefix.ends_with("pretty")
                    || prefix.ends_with("too")
                    || prefix.ends_with("most")
                    || prefix.ends_with("more")
                    || prefix.ends_with("such an"));

            if !negated && !adjective_elaborate {
                return true;
            }
        }
        start = pos + cue_trimmed.len();
    }
    false
}

/// Classify a single turn deterministically in microseconds.
pub fn classify_turn(
    user_text: &str,
    has_prior_turns: bool,
    voice_mode: bool,
    response_style_pref: Option<ResponseStylePref>,
) -> TurnStylePlan {
    let normalized = user_text.replace(['\u{2019}', '\u{2018}'], "'");
    let trimmed = normalized.trim();
    let lower = trimmed.to_lowercase();

    let has_explicit_deep = EXPLICIT_DEEP_CUES
        .iter()
        .any(|c| contains_unnegated_cue(&lower, c));

    // 1. Explicit user brevity / yes-no overrides win unless paired with an explicit deep request.
    if !has_explicit_deep && EXPLICIT_YES_NO_CUES.iter().any(|c| lower.contains(c)) {
        return TurnStylePlan {
            intent: TurnIntent::YesNo,
            explicit_override: Some(TurnIntent::YesNo),
            voice_mode,
            response_style_pref,
        };
    }

    if !has_explicit_deep
        && EXPLICIT_BRIEF_CUES
            .iter()
            .any(|c| contains_unnegated_cue(&lower, c))
    {
        let intent = if looks_like_yes_no(trimmed, &lower) {
            TurnIntent::YesNo
        } else {
            TurnIntent::QuickLookup
        };
        return TurnStylePlan {
            intent,
            explicit_override: Some(intent),
            voice_mode,
            response_style_pref,
        };
    }

    // 2. Explicit depth / analytical cues or drill-down follow-ups.
    if has_explicit_deep || (has_prior_turns && deep_followup_re().is_match(trimmed)) {
        return TurnStylePlan {
            intent: TurnIntent::Deep,
            explicit_override: Some(TurnIntent::Deep),
            voice_mode,
            response_style_pref,
        };
    }

    // 3. Multi-line code, tracebacks, debugging reports, or long prompts.
    if looks_like_pasted_code_or_long(trimmed, &lower) {
        return TurnStylePlan {
            intent: TurnIntent::Deep,
            explicit_override: None,
            voice_mode,
            response_style_pref,
        };
    }

    // 4. Polar / confirmation / yes-no questions.
    if looks_like_yes_no(trimmed, &lower) {
        return TurnStylePlan {
            intent: TurnIntent::YesNo,
            explicit_override: None,
            voice_mode,
            response_style_pref,
        };
    }

    // 5. Quick factual, syntax, shortcut, or action lookups.
    let char_len = trimmed.chars().count();
    let is_lookup = leading_wh_re().is_match(trimmed)
        || quick_lookup_cue_re().is_match(trimmed)
        || action_request_after_can_re().is_match(trimmed)
        || trimmed.ends_with('?');

    if is_lookup {
        // Saved `response_style = detailed` upgrades non-explicit quick lookups to Deep
        // (except during voice turns, which stay spoken and concise).
        let intent = if !voice_mode && response_style_pref == Some(ResponseStylePref::Detailed) {
            TurnIntent::Deep
        } else {
            TurnIntent::QuickLookup
        };
        return TurnStylePlan {
            intent,
            explicit_override: None,
            voice_mode,
            response_style_pref,
        };
    }

    // 6. Short banter / conversational replies vs general medium prompts.
    let intent = if char_len <= 95 {
        TurnIntent::Casual
    } else if !voice_mode && response_style_pref == Some(ResponseStylePref::Detailed) {
        TurnIntent::Deep
    } else {
        TurnIntent::QuickLookup
    };

    TurnStylePlan {
        intent,
        explicit_override: None,
        voice_mode,
        response_style_pref,
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn classifies_real_champo_db_yes_no_questions() {
        let cases = [
            "does the word is mean the == operator?",
            "can you edit values in a dict",
            "can you use the same variable name of a function like name(scores) like can i use scores outside that function",
            "in python on a function if your parameter is a dict do you make it like def funcName(dict[]) or no square brackets?",
            "then for a sentence like i am iron man , the first iteration i in i then the second is am and then the third is iron?",
            "do nvim/vim users dont use the arrow keys",
            "should i actually define or initialize the variables that i used inside the for loop",
            "does python recognize negative numbers, i feel like when i coded in c++ before negative numbers are not supported or am i remembering it incorrectly",
            "does pasting or installing the same dotfiles on another arch linux setup guarantee that that system would be similar to the previous one",
        ];
        for prompt in cases {
            let plan = classify_turn(prompt, false, false, None);
            assert_eq!(
                plan.intent,
                TurnIntent::YesNo,
                "expected YesNo for prompt: {prompt}"
            );
            assert_eq!(plan.groq_reasoning_effort(), ReasoningEffort::Low);
        }
    }

    #[test]
    fn classifies_real_champo_db_quick_lookups() {
        let cases = [
            "how do i check if list is empty in python",
            "shortcut key for cut in nvim/lazyvim",
            "what programming language uses tolower",
            "how to remove a key value pair in a dict",
            "dict format or syntax",
            "getting the key in a dict with highest pair value",
            "Can you tell me what the weather is for the next 3 hours?",
            "check unread emails",
            "explain facism to me in simple terms, why are protesters still labeling it",
        ];
        for prompt in cases {
            let plan = classify_turn(prompt, false, false, None);
            assert_eq!(
                plan.intent,
                TurnIntent::QuickLookup,
                "expected QuickLookup for prompt: {prompt}"
            );
            assert_eq!(plan.groq_reasoning_effort(), ReasoningEffort::Low);
        }
    }

    #[test]
    fn classifies_deep_and_followup_escalations() {
        let deep_cases = [
            "can you teach me python",
            "rate this code that i did, did i do things right in python standards",
            "explain the difference between dict and lists in python",
            "explain how Python closures work in detail",
            "compare Rust vs Go for desktop daemons",
            "my problem is the cursor highlight is always 1 before the end in neovim",
            "```python\ndef f(x):\n    return x + 1\n```\nwhy does this fail?",
        ];
        for prompt in deep_cases {
            let plan = classify_turn(prompt, false, false, None);
            assert_eq!(
                plan.intent,
                TurnIntent::Deep,
                "expected Deep for prompt: {prompt}"
            );
            assert_eq!(plan.groq_reasoning_effort(), ReasoningEffort::Medium);
        }

        for followup in ["why?", "elaborate", "more examples", "how does that work?"] {
            let plan = classify_turn(followup, true, false, None);
            assert_eq!(
                plan.intent,
                TurnIntent::Deep,
                "expected Deep follow-up for: {followup}"
            );
        }
    }

    #[test]
    fn classifies_casual_banter() {
        for prompt in ["hello", "yo brother", "thanks boss", "nothing."] {
            let plan = classify_turn(prompt, false, false, None);
            assert_eq!(
                plan.intent,
                TurnIntent::Casual,
                "expected Casual for: {prompt}"
            );
        }
    }

    #[test]
    fn honors_saved_preference_and_explicit_turn_overrides() {
        // Detailed saved pref upgrades regular quick lookup.
        let pref_plan = classify_turn(
            "how to check if dict is empty in python",
            false,
            false,
            Some(ResponseStylePref::Detailed),
        );
        assert_eq!(pref_plan.intent, TurnIntent::Deep);

        // Explicit short override beats saved Detailed pref.
        let override_plan = classify_turn(
            "short answer: how to check if dict is empty in python",
            false,
            false,
            Some(ResponseStylePref::Detailed),
        );
        assert_eq!(override_plan.intent, TurnIntent::QuickLookup);
        assert_eq!(override_plan.explicit_override, Some(TurnIntent::QuickLookup));

        // Explicit deep override beats saved Concise pref.
        let deep_override = classify_turn(
            "explain in detail how Python dicts hash keys",
            false,
            false,
            Some(ResponseStylePref::Concise),
        );
        assert_eq!(deep_override.intent, TurnIntent::Deep);
        assert_eq!(deep_override.explicit_override, Some(TurnIntent::Deep));
    }

    #[test]
    fn voice_mode_forces_spoken_overlay_and_low_reasoning() {
        let plan = classify_turn("explain in detail how git rebase works", false, true, None);
        assert!(plan.voice_mode);
        assert_eq!(plan.groq_reasoning_effort(), ReasoningEffort::Low);
        let directive = plan.prompt_directive();
        assert!(directive.contains("Voice/TTS turn"));
        assert!(directive.contains("zero Markdown tables"));
    }

    #[test]
    fn avoids_imperative_false_positives_and_handles_unicode_and_negations() {
        // Non-question imperatives must NOT classify as YesNo.
        for prompt in [
            "Do not forget to buy milk",
            "Have a great day",
            "Will do, thanks",
        ] {
            let plan = classify_turn(prompt, false, false, None);
            assert_ne!(
                plan.intent,
                TurnIntent::YesNo,
                "imperative statement should not be YesNo: {prompt}"
            );
        }

        // Indirect polar "can you tell me if..." should be YesNo.
        let indirect = classify_turn("Can you tell me if python has pointers?", false, false, None);
        assert_eq!(indirect.intent, TurnIntent::YesNo);

        // Curly apostrophes normalize cleanly.
        let curly = classify_turn("don\u{2019}t overexplain how git stash works", false, false, None);
        assert_eq!(curly.intent, TurnIntent::QuickLookup);
        assert_eq!(curly.explicit_override, Some(TurnIntent::QuickLookup));

        // Negated deep cue ("don't explain in detail") must not trigger Deep.
        let neg_deep = classify_turn("what is a closure, don't explain in detail", false, false, None);
        assert_ne!(neg_deep.intent, TurnIntent::Deep);

        // "yes or no, and explain in detail" honors the explicit Deep request.
        let yn_deep = classify_turn("yes or no, and explain in detail why Rust has borrow checking", false, false, None);
        assert_eq!(yn_deep.intent, TurnIntent::Deep);

        // Short 4-line casual greeting must not falsely trigger Deep.
        let short_lines = classify_turn("hi\nhow\nare\nyou", false, false, None);
        assert_ne!(short_lines.intent, TurnIntent::Deep);

        // Word/hyphen boundary and adjective guards.
        let short_term = classify_turn("what is stored in short-term memory?", false, false, None);
        assert_eq!(short_term.explicit_override, None);

        let adj_elab = classify_turn("is that an elaborate setup?", false, false, None);
        assert_eq!(adj_elab.intent, TurnIntent::YesNo);
        assert_eq!(adj_elab.explicit_override, None);

        let verb_elab = classify_turn("please elaborate on how tokio tasks work", false, false, None);
        assert_eq!(verb_elab.intent, TurnIntent::Deep);
        assert_eq!(verb_elab.explicit_override, Some(TurnIntent::Deep));
    }
}
