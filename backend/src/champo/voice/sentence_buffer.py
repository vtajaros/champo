"""Markdown stripping and streaming sentence segmentation for TTS."""

from __future__ import annotations

import re

_FENCED_CODE_RE = re.compile(r"```[\s\S]*?```")
_IMAGE_RE = re.compile(r"!\[([^\]]*)\]\([^)]*\)")
_LINK_RE = re.compile(r"\[([^\]]+)\]\([^)]*\)")
_INLINE_CODE_RE = re.compile(r"`([^`]+)`")
_HEADING_RE = re.compile(r"(?m)^\s*#{1,6}(?:\s+|$)")
_BOLD_ITALIC_STAR_RE = re.compile(r"\*{1,3}([^*\n]+?)\*{1,3}")
_BOLD_ITALIC_UNDER_RE = re.compile(r"(?<!\w)_{1,3}([^_\n]+?)_{1,3}(?!\w)")
_WHITESPACE_RE = re.compile(r"\s+")

_ABBREVIATIONS: frozenset[str] = frozenset(
    {
        "dr.",
        "mr.",
        "mrs.",
        "ms.",
        "prof.",
        "sr.",
        "jr.",
        "st.",
        "vs.",
        "etc.",
        "e.g.",
        "i.e.",
        "u.s.",
        "u.k.",
        "a.m.",
        "p.m.",
        "fig.",
        "no.",
        "inc.",
        "ltd.",
        "approx.",
        "mon.",
        "tue.",
        "tues.",
        "wed.",
        "thu.",
        "thur.",
        "thurs.",
        "fri.",
        "sat.",
        "sun.",
        "jan.",
        "feb.",
        "mar.",
        "apr.",
        "jun.",
        "jul.",
        "aug.",
        "sep.",
        "sept.",
        "oct.",
        "nov.",
        "dec.",
    }
)


def _normalize_latex_for_speech(text: str) -> str:
    """Convert common inline/display LaTeX math into natural spoken English for TTS."""
    if "$" not in text and "\\" not in text:
        return text
    s = text.replace("$$", " ").replace("$", " ")
    s = s.replace(r"\[", " ").replace(r"\]", " ").replace(r"\(", " ").replace(r"\)", " ")
    s = re.sub(r"\\sqrt\{([^{}]+)\}", r" square root of \1 ", s)
    s = re.sub(r"\\[dt]?frac\{([^{}]+)\}\{([^{}]+)\}", r" \1 over \2 ", s)
    replacements = (
        (r"\approx", " is approximately "),
        (r"\times", " times "),
        (r"\cdot", " times "),
        (r"\div", " divided by "),
        (r"\pm", " plus or minus "),
        (r"\neq", " is not equal to "),
        (r"\leq", " is less than or equal to "),
        (r"\geq", " is greater than or equal to "),
        (r"\pi", " pi "),
        (r"\theta", " theta "),
        (r"\omega", " omega "),
        (r"\Omega", " ohms "),
        (r"\infty", " infinity "),
    )
    for cmd, spoken in replacements:
        s = s.replace(cmd, spoken)
    s = re.sub(r"\\[A-Za-z]+", " ", s)
    return s.replace("{", " ").replace("}", " ")


_TIME_RE = re.compile(
    r"(?<!\d)(?<!:)(\d{1,2}):(\d{2})(?!:\d)(?!\d)(?:\s*(a\.?m\.?|p\.?m\.?))?\b",
    re.IGNORECASE,
)


def _normalize_times_for_speech(text: str) -> str:
    """Convert 24-hour and HH:MM timestamps into natural 12-hour spoken English for TTS."""
    if ":" not in text:
        return text

    def _replace(match: re.Match[str]) -> str:
        raw_hour, raw_min, raw_meridiem = match.group(1), match.group(2), match.group(3)
        hour = int(raw_hour)
        minute = int(raw_min)
        if hour > 23 or minute > 59:
            return match.group(0)

        if raw_meridiem:
            meridiem = "AM" if raw_meridiem.lower().startswith("a") else "PM"
            spoken_hour = hour if 1 <= hour <= 12 else (hour % 12 or 12)
        else:
            # Only convert zero-padded hours or 13..23 to avoid ratios such as "2:1".
            if len(raw_hour) == 1 and hour < 13 and minute != 0:
                return match.group(0)
            meridiem = "AM" if hour < 12 else "PM"
            spoken_hour = hour % 12 or 12

        if minute == 0:
            return f"{spoken_hour} {meridiem}"
        if minute < 10:
            return f"{spoken_hour} oh {minute} {meridiem}"
        return f"{spoken_hour} {minute} {meridiem}"

    return _TIME_RE.sub(_replace, text)


_TEMP_RANGE_RE = re.compile(
    r"(-?\d+(?:\.\d+)?)\s*[–—-]\s*(-?\d+(?:\.\d+)?)\s*°\s*([CFK])?\b",
    re.IGNORECASE,
)
_TEMP_SINGLE_RE = re.compile(
    r"(-?\d+(?:\.\d+)?)\s*°\s*([CFK])\b",
    re.IGNORECASE,
)
_DEGREE_ONLY_RE = re.compile(r"(-?\d+(?:\.\d+)?)\s*°(?!\s*[A-Za-z])")
_NUM_DASH_RANGE_RE = re.compile(r"(\d+(?:\.\d+)?)\s*[–—]\s*(\d+(?:\.\d+)?)")
_SQRT_UNICODE_RE = re.compile(r"√\s*\(([^()]+)\)|√\s*(\d+(?:\.\d+)?)")


def _unit_word(unit: str | None) -> str:
    if not unit:
        return "degrees"
    u = unit.upper()
    if u == "C":
        return "degrees Celsius"
    if u == "F":
        return "degrees Fahrenheit"
    if u == "K":
        return "Kelvin"
    return "degrees"


def _normalize_units_and_symbols_for_speech(text: str) -> str:
    """Expand temperatures, units, ranges, and math symbols into natural spoken English."""
    s = _TEMP_RANGE_RE.sub(
        lambda m: f"{m.group(1)} to {m.group(2)} {_unit_word(m.group(3))}",
        text,
    )
    s = _TEMP_SINGLE_RE.sub(
        lambda m: f"{m.group(1)} {_unit_word(m.group(2))}",
        s,
    )
    s = _DEGREE_ONLY_RE.sub(r"\1 degrees", s)
    s = _NUM_DASH_RANGE_RE.sub(r"\1 to \2", s)
    s = _SQRT_UNICODE_RE.sub(
        lambda m: f" square root of {m.group(1) or m.group(2)}",
        s,
    )
    s = re.sub(r"\bkm/h\b", "kilometers per hour", s, flags=re.IGNORECASE)
    s = re.sub(r"\bmph\b", "miles per hour", s, flags=re.IGNORECASE)
    s = re.sub(r"\bm/s\b", "meters per second", s, flags=re.IGNORECASE)
    for sym, spoken in (
        ("×", " times "),
        ("÷", " divided by "),
        ("≈", " approximately "),
        ("±", " plus or minus "),
        ("≤", " less than or equal to "),
        ("≥", " greater than or equal to "),
        ("≠", " not equal to "),
    ):
        if sym in s:
            s = s.replace(sym, spoken)
    return s


_DATE_ABBR_MAP: dict[str, str] = {
    "Mon": "Monday",
    "MON": "Monday",
    "Tue": "Tuesday",
    "Tues": "Tuesday",
    "TUE": "Tuesday",
    "TUES": "Tuesday",
    "Wed": "Wednesday",
    "WED": "Wednesday",
    "Thu": "Thursday",
    "Thur": "Thursday",
    "Thurs": "Thursday",
    "THU": "Thursday",
    "THUR": "Thursday",
    "THURS": "Thursday",
    "Fri": "Friday",
    "FRI": "Friday",
    "Sat": "Saturday",
    "Sun": "Sunday",
    "Jan": "January",
    "JAN": "January",
    "Feb": "February",
    "FEB": "February",
    "Mar": "March",
    "MAR": "March",
    "Apr": "April",
    "APR": "April",
    "Jun": "June",
    "JUN": "June",
    "Jul": "July",
    "JUL": "July",
    "Aug": "August",
    "AUG": "August",
    "Sep": "September",
    "Sept": "September",
    "SEP": "September",
    "SEPT": "September",
    "Oct": "October",
    "OCT": "October",
    "Nov": "November",
    "NOV": "November",
    "Dec": "December",
    "DEC": "December",
}
_DATE_ABBR_RE = re.compile(
    r"\b("
    + "|".join(sorted(_DATE_ABBR_MAP, key=len, reverse=True))
    + r")\b(\.?)(?=\s|$|[,;:!?\-–—/)\]])"
)


def _normalize_dates_for_speech(text: str) -> str:
    """Expand shortened weekday and month names (e.g. Mon -> Monday, Dec -> December)."""

    def _replace(match: re.Match[str]) -> str:
        word = _DATE_ABBR_MAP[match.group(1)]
        dot = match.group(2)
        if dot:
            # Keep sentence-ending period at end of string, drop mid-sentence abbreviation dot.
            tail = text[match.end() :]
            if not tail.strip():
                return f"{word}."
        return word

    return _DATE_ABBR_RE.sub(_replace, text)


def strip_markdown_for_speech(text: str) -> str:
    """Strip markdown syntax so TTS reads natural prose."""
    cleaned = _FENCED_CODE_RE.sub(" code snippet ", text)
    cleaned = _normalize_latex_for_speech(cleaned)
    cleaned = _normalize_times_for_speech(cleaned)
    cleaned = _normalize_units_and_symbols_for_speech(cleaned)
    cleaned = _normalize_dates_for_speech(cleaned)
    cleaned = _IMAGE_RE.sub(r"\1", cleaned)
    cleaned = _LINK_RE.sub(r"\1", cleaned)
    cleaned = re.sub(r"(?m)^\s*\|?(?:\s*:?-+:?\s*\|)+\s*$", " ", cleaned)
    cleaned = cleaned.replace("|", ", ")
    cleaned = _INLINE_CODE_RE.sub(r"\1", cleaned)
    cleaned = re.sub(r"(?m)^\s*>\s*", "", cleaned)
    cleaned = re.sub(r"(?m)^\s*[-*•◦]\s+", "", cleaned)
    cleaned = _HEADING_RE.sub("", cleaned)
    cleaned = re.sub(r"#{2,}\s*", " ", cleaned)
    # Apply emphasis stripping twice to handle nested formatting like **_text_**.
    for _ in range(2):
        cleaned = _BOLD_ITALIC_STAR_RE.sub(r"\1", cleaned)
        cleaned = _BOLD_ITALIC_UNDER_RE.sub(r"\1", cleaned)
    cleaned = cleaned.replace("*", "").replace("`", "").replace("~", "")
    # Speak pawprints/cat emojis as "meow" and silently strip all other emojis/symbols
    cleaned = re.sub(r"[🐾🐱🐈]+", " meow ", cleaned)
    cleaned = re.sub(
        r"[\U0001F000-\U0001FFFF\u2600-\u27BF\uFE0F\u200D]+",
        " ",
        cleaned,
    )
    return _WHITESPACE_RE.sub(" ", cleaned).strip()


def _ends_with_abbreviation(candidate: str) -> bool:
    stripped = candidate.rstrip()
    if not stripped.endswith("."):
        return False
    last_token = stripped.rsplit(None, 1)[-1].lstrip("([\"'").lower()
    return last_token in _ABBREVIATIONS


class SentenceBuffer:
    """Accumulates streamed LLM text deltas and emits speakable sentences."""

    def __init__(self) -> None:
        self._buf: str = ""
        self._in_code_block: bool = False

    def reset(self) -> None:
        """Clear buffered text and fence state."""
        self._buf = ""
        self._in_code_block = False

    def push(self, delta: str) -> list[str]:
        """Append a streamed text delta and return any newly completed sentences."""
        if not delta:
            return []
        self._buf += delta
        return self._drain(flush_all=False)

    def flush(self) -> list[str]:
        """Emit any remaining buffered text at end of turn."""
        emitted = self._drain(flush_all=True)
        self.reset()
        return emitted

    def _drain(self, *, flush_all: bool) -> list[str]:
        emitted: list[str] = []
        while self._buf:
            if self._in_code_block:
                close_idx = self._buf.find("```")
                if close_idx == -1:
                    if flush_all:
                        self._buf = ""
                    break
                self._buf = self._buf[close_idx + 3 :]
                self._in_code_block = False
                continue

            fence_idx = self._buf.find("```")
            if fence_idx != -1:
                before = self._buf[:fence_idx]
                self._buf = self._buf[fence_idx + 3 :]
                self._in_code_block = True
                emitted.extend(self._extract_sentences(before, flush_all=True))
                continue

            # If buffer ends with 1 or 2 backticks and we're not flushing, wait for potential fence.
            if not flush_all and self._buf.endswith("`") and not self._buf.endswith("```"):
                # Still drain anything complete well before the trailing backticks.
                safe_prefix = self._buf.rstrip("`")
                trailing = self._buf[len(safe_prefix) :]
                if not safe_prefix:
                    break
                remainder, sentences = self._split_prefix(safe_prefix, flush_all=False)
                emitted.extend(sentences)
                self._buf = remainder + trailing
                break

            remainder, sentences = self._split_prefix(self._buf, flush_all=flush_all)
            emitted.extend(sentences)
            if remainder == self._buf:
                break
            self._buf = remainder

        return emitted

    def _extract_sentences(self, text: str, *, flush_all: bool) -> list[str]:
        _, sentences = self._split_prefix(text, flush_all=flush_all)
        return sentences

    def _split_prefix(self, text: str, *, flush_all: bool) -> tuple[str, list[str]]:
        emitted: list[str] = []
        start = 0
        length = len(text)
        idx = 0

        while idx < length:
            ch = text[idx]
            if ch == "\n":
                segment = text[start:idx]
                cleaned = strip_markdown_for_speech(segment)
                if cleaned:
                    emitted.append(cleaned)
                idx += 1
                start = idx
                continue

            if ch in ".!?":
                # Consume consecutive terminal punctuation (e.g. "...", "?!").
                end_punct = idx
                while end_punct + 1 < length and text[end_punct + 1] in ".!?":
                    end_punct += 1
                next_idx = end_punct + 1

                # Require whitespace after terminal punctuation while streaming so decimals
                # (3.14), URLs, or partial abbreviations don't prematurely split.
                if next_idx < length and text[next_idx].isspace():
                    candidate = text[start:next_idx]
                    if ch == "." and end_punct == idx and _ends_with_abbreviation(candidate):
                        idx = next_idx + 1
                        continue
                    cleaned = strip_markdown_for_speech(candidate)
                    if cleaned:
                        emitted.append(cleaned)
                    # Skip the separating whitespace (except keep newlines handled on next pass).
                    while next_idx < length and text[next_idx] in (" ", "\t", "\r"):
                        next_idx += 1
                    start = next_idx
                    idx = start
                    continue

                idx = next_idx
                continue

            idx += 1

        remainder = text[start:]
        if flush_all:
            cleaned = strip_markdown_for_speech(remainder)
            if cleaned:
                emitted.append(cleaned)
            return "", emitted
        return remainder, emitted
