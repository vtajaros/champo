"""Unit tests for markdown speech stripping and streaming SentenceBuffer."""

from __future__ import annotations

from champo.voice.sentence_buffer import SentenceBuffer, strip_markdown_for_speech


def test_strip_markdown_for_speech_removes_formatting_and_links() -> None:
    raw = (
        "# Heading\n"
        "Check **bold**, *italic*, __under__, `inline_code`, and "
        "[CHAMPO docs](https://example.com/docs)."
    )
    cleaned = strip_markdown_for_speech(raw)
    assert cleaned == "Heading Check bold, italic, under, inline_code, and CHAMPO docs."


def test_strip_markdown_for_speech_handles_fenced_code_blocks() -> None:
    raw = "Here is an example:\n```python\nprint('hello')\n```\nHope that helps."
    cleaned = strip_markdown_for_speech(raw)
    assert "print('hello')" not in cleaned
    assert "Here is an example:" in cleaned
    assert "Hope that helps." in cleaned


def test_strip_markdown_for_speech_normalizes_clock_times() -> None:
    assert strip_markdown_for_speech("It is 09:36.") == "It is 9 36 AM."
    assert strip_markdown_for_speech("The meeting is at 17:00.") == "The meeting is at 5 PM."
    assert strip_markdown_for_speech("The ratio is 2:1.") == "The ratio is 2:1."


def test_sentence_buffer_emits_on_sentence_boundaries_and_flush() -> None:
    buf = SentenceBuffer()
    assert buf.push("Good morning, ") == []
    assert buf.push("sir. How ") == ["Good morning, sir."]
    assert buf.push("are you? Fine!") == ["How are you?"]
    assert buf.flush() == ["Fine!"]
    assert buf.flush() == []


def test_sentence_buffer_emits_on_newlines() -> None:
    buf = SentenceBuffer()
    out = buf.push("First line\nSecond line\nThird")
    assert out == ["First line", "Second line"]
    assert buf.flush() == ["Third"]


def test_sentence_buffer_does_not_split_decimals_or_abbreviations() -> None:
    buf = SentenceBuffer()
    text = "Dr. Smith says pi is 3.14, e.g. for circles, i.e. round shapes. Next sentence!"
    out = buf.push(text)
    out.extend(buf.flush())
    assert out == [
        "Dr. Smith says pi is 3.14, e.g. for circles, i.e. round shapes.",
        "Next sentence!",
    ]


def test_sentence_buffer_handles_streamed_decimal_across_chunks() -> None:
    buf = SentenceBuffer()
    assert buf.push("Value is 3.") == []
    assert buf.push("14 meters. ") == ["Value is 3.14 meters."]
    assert buf.flush() == []


def test_sentence_buffer_strips_markdown_and_skips_code_blocks_while_streaming() -> None:
    buf = SentenceBuffer()
    emitted: list[str] = []
    for chunk in [
        "Use **this**:\n",
        "```python\n",
        "x = 1\n",
        "y = 2\n",
        "```\n",
        "All done.",
    ]:
        emitted.extend(buf.push(chunk))
    emitted.extend(buf.flush())

    joined = " ".join(emitted)
    assert "Use this:" in joined
    assert "All done." in joined
    assert "x = 1" not in joined
    assert "y = 2" not in joined
    assert "**" not in joined


def test_sentence_buffer_reset_clears_buffered_text() -> None:
    buf = SentenceBuffer()
    assert buf.push("Unfinished thought") == []
    buf.reset()
    assert buf.flush() == []


def test_strip_markdown_expands_temperatures_units_and_math_symbols() -> None:
    assert strip_markdown_for_speech("Now: 29.5 °C (Clear)") == "Now: 29.5 degrees Celsius (Clear)"
    assert strip_markdown_for_speech("High of 85°F") == "High of 85 degrees Fahrenheit"
    assert (
        strip_markdown_for_speech("26.3—32.4 °C, 15 km/h")
        == "26.3 to 32.4 degrees Celsius, 15 kilometers per hour"
    )
    assert (
        strip_markdown_for_speech("58 ÷ (55 × √34) ≈ 0.181")
        == "58 divided by (55 times square root of 34) approximately 0.181"
    )


def test_strip_markdown_removes_heading_hashes_everywhere() -> None:
    assert strip_markdown_for_speech("### Recent Emails Overview") == "Recent Emails Overview"
    assert strip_markdown_for_speech("- ### Recent Emails Overview") == "Recent Emails Overview"
    assert strip_markdown_for_speech("> ### Recent Emails") == "Recent Emails"
    assert strip_markdown_for_speech("Summary.### Next Section") == "Summary. Next Section"
    assert strip_markdown_for_speech("###Recent") == "Recent"


def test_strip_markdown_expands_shortened_days_and_months() -> None:
    assert strip_markdown_for_speech("Mon, Dec 15") == "Monday, December 15"
    assert (
        strip_markdown_for_speech("Mon–Fri, Jan to Sept")
        == "Monday–Friday, January to September"
    )
    assert (
        strip_markdown_for_speech("Tue, Wed, Thu, Fri, Sat, Sun")
        == "Tuesday, Wednesday, Thursday, Friday, Saturday, Sunday"
    )
    assert (
        strip_markdown_for_speech("Feb, Mar, Apr, Jun, Jul, Aug, Oct, Nov")
        == "February, March, April, June, July, August, October, November"
    )
    assert strip_markdown_for_speech("Tues and Thurs") == "Tuesday and Thursday"
    # Should not alter lowercase words or SAT acronym
    assert strip_markdown_for_speech("The cat sat in the sun.") == "The cat sat in the sun."
    assert strip_markdown_for_speech("Studying for the SAT exam.") == "Studying for the SAT exam."


def test_sentence_buffer_keeps_day_month_abbreviations_together() -> None:
    buf = SentenceBuffer()
    out = buf.push("Meeting on Mon. Dec. 15 at 09:00. See you then!")
    out.extend(buf.flush())
    assert out == [
        "Meeting on Monday December 15 at 9 AM.",
        "See you then!",
    ]
