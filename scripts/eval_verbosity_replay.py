#!/usr/bin/env python3
"""Replay evaluation harness for Champo's turn-intent & verbosity improvements.

Uses the compiled Rust `champo-daemon` `inspect_turn` example so intent
classification, routing, `reasoning_effort`, and the assembled system prompt
are 100% identical to production (single source of truth).

Modes:
  Dry-run (default):
    Reads real user->assistant pairs from `~/.local/share/champo/champo.db`
    (read-only) and shows baseline DB stats vs. the new Rust intent, route,
    and `reasoning_effort` across both the curated slice and full DB.

  Live (`--live`):
    Calls the real Groq / Gemini APIs for the curated slice using the exact
    Rust-generated `system_prompt` and `reasoning_effort`, then diffs before
    (SQLite baseline) vs. after (char length, answer-first compliance, table
    count, and `###` heading count).
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import statistics
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
RUST_DIR = REPO_ROOT / "rust"
DEFAULT_DB = Path.home() / ".local" / "share" / "champo" / "champo.db"
DEFAULT_SECRETS = Path.home() / ".config" / "champo" / "secrets.env"

# Curated real prompt substrings from champo.db covering yes/no, quick lookup,
# deep coding, and voice-style testing.
CURATED_SUBSTRINGS = [
    "does the word is mean the == operator?",
    "can you edit values in a dict",
    "can you use the same variable name of a function",
    "in python on a function if your parameter is a dict",
    "then for a sentence like i am iron man",
    "do nvim/vim users dont use the arrow keys",
    "does python recognize negative numbers",
    "how do i check if list is empty in python",
    "shortcut key for cut in nvim/lazyvim",
    "how to remove a key value pair in a dict",
    "rate this code that i did",
    "explain the difference between dict and lists in python",
]

ANSWER_FIRST_RE = re.compile(
    r"^\s*(?:\*{0,2})(yes|no|nope|yeah|yep|depends|it depends|not quite|correct|incorrect|false|true)\b",
    re.IGNORECASE,
)
HEADER_RE = re.compile(r"^#{1,4}\s", re.MULTILINE)


def count_tables(text: str) -> int:
    # Strip fenced code blocks so ASCII tables/pipes inside snippets aren't counted.
    stripped = re.sub(r"```.*?```", "", text, flags=re.DOTALL)
    # Count contiguous markdown table blocks (lines containing `|---` or `| ---`).
    return len(re.findall(r"^\s*\|?\s*:?-{2,}:?\s*\|", stripped, re.MULTILINE))


def count_headers(text: str) -> int:
    # Strip fenced code blocks so `# comments` inside snippets aren't counted as Markdown headers.
    stripped = re.sub(r"```.*?```", "", text, flags=re.DOTALL)
    return len(HEADER_RE.findall(stripped))


def is_answer_first(text: str) -> bool:
    first_line = next((ln.strip() for ln in text.splitlines() if ln.strip()), "")
    return bool(ANSWER_FIRST_RE.search(first_line))


def load_dotenv(path: Path) -> dict[str, str]:
    env: dict[str, str] = {}
    if not path.is_file():
        return env
    for raw in path.read_text(encoding="utf-8", errors="ignore").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        if line.startswith("export "):
            line = line[len("export ") :].strip()
        k, v = line.split("=", 1)
        env[k.strip()] = v.strip().strip('"').strip("'")
    return env


def resolve_secret(provider: str, secrets: dict[str, str], env_names: list[str]) -> str:
    for name in env_names:
        val = os.environ.get(name) or secrets.get(name)
        if val and val.strip():
            return val.strip()
    try:
        out = subprocess.run(
            ["secret-tool", "lookup", "service", "champo", "username", f"{provider}_api_key"],
            capture_output=True,
            text=True,
            timeout=2,
        )
        if out.returncode == 0 and out.stdout.strip():
            return out.stdout.strip()
    except (FileNotFoundError, subprocess.TimeoutExpired):
        pass
    return ""


def load_db_pairs(db_path: Path) -> list[dict[str, Any]]:
    uri = f"file:{db_path}?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    conn.row_factory = sqlite3.Row
    rows = conn.execute(
        """
        SELECT
            m1.session_id,
            s.title,
            m1.seq AS user_seq,
            m1.content AS user_text,
            m2.content AS asst_text,
            COALESCE(m2.provider, '?') AS old_provider,
            COALESCE(m2.model, '?') AS old_model,
            (
                SELECT COUNT(*)
                FROM messages mp
                WHERE mp.session_id = m1.session_id
                  AND mp.seq < m1.seq
                  AND mp.role = 'user'
            ) AS prior_user_turns,
            (
                SELECT mp.provider
                FROM messages mp
                WHERE mp.session_id = m1.session_id
                  AND mp.seq < m1.seq
                  AND mp.role = 'assistant'
                ORDER BY mp.seq DESC
                LIMIT 1
            ) AS prev_provider,
            (
                SELECT mp.model
                FROM messages mp
                WHERE mp.session_id = m1.session_id
                  AND mp.seq < m1.seq
                  AND mp.role = 'assistant'
                ORDER BY mp.seq DESC
                LIMIT 1
            ) AS prev_model,
            (
                SELECT mp.content
                FROM messages mp
                WHERE mp.session_id = m1.session_id
                  AND mp.seq < m1.seq
                  AND mp.role = 'assistant'
                ORDER BY mp.seq DESC
                LIMIT 1
            ) AS prev_asst_content
        FROM messages m1
        JOIN messages m2
          ON m1.session_id = m2.session_id
         AND m2.seq = (
             SELECT MIN(seq)
             FROM messages
             WHERE session_id = m1.session_id
               AND seq > m1.seq
               AND role = 'assistant'
         )
        JOIN sessions s ON s.id = m1.session_id
        WHERE m1.role = 'user' AND LENGTH(TRIM(m2.content)) > 0
        ORDER BY m1.created_at_ms DESC
        """
    ).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def run_rust_inspector(requests: list[dict[str, Any]]) -> list[dict[str, Any]]:
    binary = RUST_DIR / "target" / "debug" / "examples" / "inspect_turn"
    build = subprocess.run(
        ["cargo", "build", "--quiet", "-p", "champo-daemon", "--example", "inspect_turn"],
        cwd=RUST_DIR,
        capture_output=True,
        text=True,
    )
    if build.returncode != 0:
        raise RuntimeError(f"cargo build inspect_turn failed:\n{build.stderr}")

    stdin_blob = "\n".join(json.dumps(r) for r in requests) + "\n"
    proc = subprocess.run(
        [str(binary)],
        input=stdin_blob,
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"inspect_turn failed:\n{proc.stderr}")
    return [json.loads(ln) for ln in proc.stdout.splitlines() if ln.strip()]


def call_groq_live(
    api_key: str, model: str, system_prompt: str, user_text: str, reasoning_effort: str
) -> str:
    body: dict[str, Any] = {
        "model": model,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_text},
        ],
        "stream": False,
    }
    if model.startswith("openai/gpt-oss-"):
        body["reasoning_effort"] = reasoning_effort
    req = urllib.request.Request(
        "https://api.groq.com/openai/v1/chat/completions",
        data=json.dumps(body).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            "User-Agent": "champo-eval/0.1",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=60) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    return (data["choices"][0]["message"].get("content") or "").strip()


def call_gemini_live(api_key: str, model: str, system_prompt: str, user_text: str) -> str:
    url = (
        f"https://generativelanguage.googleapis.com/v1beta/models/"
        f"{model}:generateContent"
    )
    body = {
        "systemInstruction": {"parts": [{"text": system_prompt}]},
        "contents": [{"role": "user", "parts": [{"text": user_text}]}],
    }
    req = urllib.request.Request(
        url,
        data=json.dumps(body).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "x-goog-api-key": api_key,
            "User-Agent": "champo-eval/0.1",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=60) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    parts = data["candidates"][0]["content"].get("parts", [])
    return "".join(p.get("text", "") for p in parts if not p.get("thought")).strip()


def select_curated(pairs: list[dict[str, Any]], limit: int) -> list[dict[str, Any]]:
    selected: list[dict[str, Any]] = []
    seen_texts: set[str] = set()
    for sub in CURATED_SUBSTRINGS:
        sub_l = sub.lower()
        for p in pairs:
            if sub_l in p["user_text"].lower() and p["user_text"] not in seen_texts:
                selected.append(p)
                seen_texts.add(p["user_text"])
                break
        if len(selected) >= limit:
            break
    return selected


def load_response_style_pref(db_path: Path) -> str | None:
    uri = f"file:{db_path}?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    try:
        row = conn.execute(
            "SELECT value FROM preferences WHERE key = 'response_style' LIMIT 1"
        ).fetchone()
        return str(row[0]).strip() if row and row[0] else None
    except sqlite3.OperationalError:
        return None
    finally:
        conn.close()


def build_inspect_req(
    pair: dict[str, Any],
    speak_reply: bool = False,
    response_style: str | None = None,
) -> dict[str, Any]:
    prev_asst = pair.get("prev_asst_content") or ""
    return {
        "text": pair["user_text"],
        "has_prior_turns": (pair.get("prior_user_turns") or 0) > 0,
        "speak_reply": speak_reply,
        "previous_turn_had_code": "```" in prev_asst,
        "sticky_provider": pair.get("prev_provider"),
        "sticky_model": pair.get("prev_model"),
        "response_style": response_style,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Replay eval against champo.db")
    parser.add_argument("--db", type=Path, default=DEFAULT_DB, help="Path to champo.db")
    parser.add_argument("--live", action="store_true", help="Call live Groq/Gemini APIs")
    parser.add_argument("--limit", type=int, default=12, help="Max curated cases for live/table")
    parser.add_argument("--voice-check", action="store_true", help="Also run a voice overlay check")
    args = parser.parse_args()

    if not args.db.is_file():
        print(f"Database not found: {args.db}", file=sys.stderr)
        return 1

    all_pairs = load_db_pairs(args.db)
    response_style_pref = load_response_style_pref(args.db)
    print(
        f"Loaded {len(all_pairs)} user->assistant pairs from {args.db} "
        f"(response_style={response_style_pref or 'default'})"
    )

    # 1. Full-DB dry-run summary via real Rust binary
    all_reqs = [build_inspect_req(p, response_style=response_style_pref) for p in all_pairs]
    all_insp = run_rust_inspector(all_reqs)

    by_intent: dict[str, list[tuple[dict[str, Any], dict[str, Any]]]] = {}
    for pair, insp in zip(all_pairs, all_insp):
        by_intent.setdefault(insp["intent"], []).append((pair, insp))

    print("\n=== FULL DB CLASSIFICATION & ROUTING SUMMARY (DRY-RUN) ===")
    for intent in ("yes_no", "quick_lookup", "casual", "deep"):
        bucket = by_intent.get(intent, [])
        if not bucket:
            continue
        old_lens = [len(p["asst_text"]) for p, _ in bucket]
        old_tables = sum(1 for p, _ in bucket if count_tables(p["asst_text"]) > 0)
        new_gemini = sum(1 for _, i in bucket if i["route_provider"] == "gemini")
        new_groq = sum(1 for _, i in bucket if i["route_provider"] == "groq")
        low_effort = sum(1 for _, i in bucket if i["reasoning_effort"] == "low")
        print(
            f"  {intent:12s} n={len(bucket):3d} | old_avg={statistics.mean(old_lens):6.0f}c "
            f"(tables={old_tables:2d}) | new_route: gemini={new_gemini:3d}, groq={new_groq:3d} "
            f"| effort=low:{low_effort:3d}"
        )

    # 2. Curated slice inspection (and optional --live comparison)
    curated = select_curated(all_pairs, args.limit)
    curated_reqs = [build_inspect_req(p, response_style=response_style_pref) for p in curated]
    curated_insp = run_rust_inspector(curated_reqs)

    print(f"\n=== CURATED SLICE ({len(curated)} real prompts) ===")
    for pair, insp in zip(curated, curated_insp):
        u_short = pair["user_text"].replace("\n", " ")[:68]
        old_len = len(pair["asst_text"])
        old_t = count_tables(pair["asst_text"])
        old_h = count_headers(pair["asst_text"])
        print(
            f"- [{insp['intent']:12s} | effort={insp['reasoning_effort']:6s} | "
            f"{insp['route_provider']}:{insp['route_model']} ({insp['route_reason']})]"
        )
        print(f"    U: {u_short}")
        print(f"    Old ({pair['old_model']}): {old_len} chars, tables={old_t}, headers={old_h}")

    if not args.live:
        print("\nDry-run complete. Re-run with `--live` to hit real APIs and diff replies.")
        return 0

    secrets = load_dotenv(DEFAULT_SECRETS)
    groq_key = resolve_secret("groq", secrets, ["CHAMPO_GROQ_API_KEY", "GROQ_API_KEY"])
    gemini_key = resolve_secret(
        "gemini", secrets, ["CHAMPO_GEMINI_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY"]
    )

    print("\n=== LIVE API DIFF (BEFORE champo.db vs AFTER new harness) ===")
    old_lens_all: list[int] = []
    new_lens_all: list[int] = []
    old_tables_total = 0
    new_tables_total = 0
    old_headers_total = 0
    new_headers_total = 0
    yn_total = 0
    yn_answer_first = 0

    for pair, insp in zip(curated, curated_insp):
        provider = insp["route_provider"]
        model = insp["route_model"]
        try:
            if provider == "gemini" and gemini_key:
                reply = call_gemini_live(gemini_key, model, insp["system_prompt"], pair["user_text"])
            elif provider == "groq" and groq_key:
                reply = call_groq_live(
                    groq_key, model, insp["system_prompt"], pair["user_text"], insp["reasoning_effort"]
                )
            elif groq_key:
                provider, model = "groq", "openai/gpt-oss-120b"
                reply = call_groq_live(
                    groq_key, model, insp["system_prompt"], pair["user_text"], insp["reasoning_effort"]
                )
            else:
                print(f"  [skip] missing API key for {provider}", file=sys.stderr)
                continue
        except (urllib.error.URLError, TimeoutError, KeyError) as exc:
            print(f"  [error] {provider}:{model} failed for {pair['user_text'][:40]!r}: {exc}")
            continue

        old_len = len(pair["asst_text"])
        new_len = len(reply)
        old_t = count_tables(pair["asst_text"])
        new_t = count_tables(reply)
        old_h = count_headers(pair["asst_text"])
        new_h = count_headers(reply)

        old_lens_all.append(old_len)
        new_lens_all.append(new_len)
        old_tables_total += old_t
        new_tables_total += new_t
        old_headers_total += old_h
        new_headers_total += new_h

        af_str = ""
        if insp["intent"] == "yes_no":
            yn_total += 1
            af = is_answer_first(reply)
            if af:
                yn_answer_first += 1
            af_str = f" | answer_first={'OK' if af else 'MISS'}"

        pct = 100.0 * (new_len - old_len) / max(old_len, 1)
        print(
            f"\n[{insp['intent']}] {provider}:{model} | {old_len}c -> {new_len}c ({pct:+.0f}%) | "
            f"tables {old_t}->{new_t} | headers {old_h}->{new_h}{af_str}"
        )
        print(f"  U: {pair['user_text'][:110]}")
        preview = reply.replace("\n", " \\n ")[:260]
        print(f"  New: {preview}{'...' if len(reply) > 260 else ''}")

    if args.voice_check and curated and (gemini_key or groq_key):
        sample = curated[0]
        v_insp = run_rust_inspector(
            [build_inspect_req(sample, speak_reply=True, response_style=response_style_pref)]
        )[0]
        try:
            if v_insp["route_provider"] == "gemini" and gemini_key:
                v_reply = call_gemini_live(
                    gemini_key, v_insp["route_model"], v_insp["system_prompt"], sample["user_text"]
                )
            elif groq_key:
                v_reply = call_groq_live(
                    groq_key, "openai/gpt-oss-120b", v_insp["system_prompt"], sample["user_text"], "low"
                )
            elif gemini_key:
                v_reply = call_gemini_live(
                    gemini_key, "gemini-3.5-flash-lite", v_insp["system_prompt"], sample["user_text"]
                )
            else:
                v_reply = ""
            print(
                f"\n[voice_check] len={len(v_reply)}c | tables={count_tables(v_reply)} | "
                f"headers={count_headers(v_reply)} | fenced={'```' in v_reply}"
            )
            print(f"  Voice reply: {v_reply}")
        except Exception as exc:
            print(f"  [voice_check error]: {exc}")

    if old_lens_all:
        avg_old = statistics.mean(old_lens_all)
        avg_new = statistics.mean(new_lens_all)
        delta = 100.0 * (avg_new - avg_old) / max(avg_old, 1)
        print("\n=== LIVE EVAL TOTALS ===")
        print(f"  Avg length   : {avg_old:.0f}c -> {avg_new:.0f}c ({delta:+.0f}%)")
        print(f"  Total tables : {old_tables_total} -> {new_tables_total}")
        print(f"  Total headers: {old_headers_total} -> {new_headers_total}")
        if yn_total:
            print(f"  Yes/No first : {yn_answer_first}/{yn_total}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
