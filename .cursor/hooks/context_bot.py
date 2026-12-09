#!/usr/bin/env python3
"""Project context continuity hooks for Cursor Agent.

Stores handoffs under ``.cursor/context/`` inside the repo — never under
library / import HDD roots that plex-queue scans.
"""

from __future__ import annotations

import json
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

CONTEXT_REL = Path(".cursor") / "context"
HANDOFFS_REL = CONTEXT_REL / "handoffs"
AUTO_REL = CONTEXT_REL / "auto"
LATEST_NAME = "LATEST.md"
INDEX_NAME = "INDEX.md"
STATE_NAME = ".inject-state.json"
MAX_TRANSCRIPT_LINES = 80
MAX_TEXT = 900
MAX_INJECT = 3500
SECRET_RE = re.compile(
    r"(?i)(api[_-]?key|token|password|secret|authorization|bearer)\s*[:=]\s*\S+"
)


def main() -> int:
    raw = sys.stdin.read()
    if not raw.strip():
        _emit({})
        return 0
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:
        _emit({})
        return 0

    event = str(payload.get("hook_event_name") or "")
    root = _workspace_root(payload)
    if root is None:
        _emit({})
        return 0

    context_dir = root / CONTEXT_REL
    try:
        _ensure_layout(context_dir)
    except OSError:
        _emit({})
        return 0

    if event == "sessionStart":
        _emit({"additional_context": _inject_text(context_dir)})
        return 0
    if event == "beforeSubmitPrompt":
        out: dict = {"continue": True}
        if _should_inject(context_dir, payload):
            out["additional_context"] = _inject_text(context_dir)
        _emit(out)
        return 0
    if event == "preCompact":
        path = _save_compaction_snapshot(context_dir, payload)
        msg = (
            f"Context compaction — auto-saved snapshot to {path.as_posix()}."
            " Prefer a curated handoff in .cursor/context/LATEST.md before long pauses."
            if path is not None
            else "Context compaction — could not auto-save; write .cursor/context/LATEST.md if work should continue later."
        )
        _emit({"user_message": msg})
        return 0

    _emit({})
    return 0


def _workspace_root(payload: dict) -> Path | None:
    env = os.environ.get("CURSOR_PROJECT_DIR") or os.environ.get("CLAUDE_PROJECT_DIR")
    if env:
        path = Path(env).expanduser()
        if path.is_dir():
            return path.resolve()
    roots = payload.get("workspace_roots") or []
    if roots:
        path = Path(str(roots[0])).expanduser()
        if path.is_dir():
            return path.resolve()
    return None


def _ensure_layout(context_dir: Path) -> None:
    context_dir.mkdir(parents=True, exist_ok=True)
    (context_dir / "handoffs").mkdir(exist_ok=True)
    (context_dir / "auto").mkdir(exist_ok=True)
    latest = context_dir / LATEST_NAME
    index = context_dir / INDEX_NAME
    if not latest.exists():
        latest.write_text(
            "# Context handoff\n\n"
            "_No curated handoff yet. When a session is long or about to "
            "compact, the agent writes a short continuation note here "
            "(and a dated copy under `handoffs/`)._\n",
            encoding="utf-8",
        )
    if not index.exists():
        index.write_text(
            "# Context index\n\n"
            "| When | File | Summary |\n"
            "|---|---|---|\n",
            encoding="utf-8",
        )


def _inject_text(context_dir: Path) -> str:
    latest = context_dir / LATEST_NAME
    body = ""
    if latest.is_file():
        try:
            body = latest.read_text(encoding="utf-8", errors="replace")
        except OSError:
            body = ""
    body = _redact(body).strip()
    if len(body) > MAX_INJECT:
        body = body[: MAX_INJECT - 20].rstrip() + "\n…(truncated)"

    recent = _recent_handoffs(context_dir, limit=5)
    lines = [
        "Project context continuity (plex-queue):",
        f"- Canonical handoffs live under `{CONTEXT_REL.as_posix()}/` in this repo.",
        "- Do not write handoffs under library/import HDD roots (Movies/Shows/etc.).",
        f"- Read `{CONTEXT_REL.as_posix()}/{LATEST_NAME}` at the start of substantive work.",
        f"- When context is filling, before a long pause, or on request: update "
        f"`{LATEST_NAME}`, add `handoffs/YYYY-MM-DD_HHMM_<slug>.md`, and append `{INDEX_NAME}`.",
        "- Reference prior handoffs by path instead of pasting them wholesale.",
    ]
    if recent:
        lines.append("- Recent handoffs:")
        lines.extend(f"  - {item}" for item in recent)
    if body:
        lines.extend(["", "--- LATEST.md ---", body])
    return "\n".join(lines)


def _recent_handoffs(context_dir: Path, limit: int) -> list[str]:
    handoffs = context_dir / "handoffs"
    if not handoffs.is_dir():
        return []
    files = sorted(
        (p for p in handoffs.glob("*.md") if p.is_file()),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    out: list[str] = []
    for path in files[:limit]:
        rel = path.relative_to(context_dir.parent.parent).as_posix()
        summary = _first_heading(path) or path.stem
        out.append(f"`{rel}` — {summary}")
    return out


def _first_heading(path: Path) -> str:
    try:
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            line = line.strip()
            if line.startswith("#"):
                return line.lstrip("#").strip()[:120]
    except OSError:
        return ""
    return ""


def _should_inject(context_dir: Path, payload: dict) -> bool:
    """Inject once per conversation, or again if LATEST.md changed since then."""
    state_path = context_dir / STATE_NAME
    conversation_id = str(payload.get("conversation_id") or "")
    latest = context_dir / LATEST_NAME
    mtime = latest.stat().st_mtime if latest.is_file() else 0.0
    state: dict = {}
    if state_path.is_file():
        try:
            state = json.loads(state_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            state = {}
    prev = state.get(conversation_id) if conversation_id else None
    if isinstance(prev, dict) and float(prev.get("latest_mtime") or -1) >= mtime:
        return False
    if conversation_id:
        state[conversation_id] = {"latest_mtime": mtime}
        # Keep the map small.
        if len(state) > 40:
            keys = list(state.keys())[:-40]
            for key in keys:
                state.pop(key, None)
        try:
            state_path.write_text(json.dumps(state), encoding="utf-8")
        except OSError:
            pass
    return True


def _save_compaction_snapshot(context_dir: Path, payload: dict) -> Path | None:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    out = context_dir / "auto" / f"compact-{stamp}.md"
    transcript = _transcript_path(payload)
    excerpt = _transcript_excerpt(transcript) if transcript else "_No transcript path available._"
    usage = payload.get("context_usage_percent")
    tokens = payload.get("context_tokens")
    window = payload.get("context_window_size")
    trigger = payload.get("trigger")
    lines = [
        f"# Auto compaction snapshot — {stamp}",
        "",
        f"- trigger: `{trigger}`",
        f"- usage: `{usage}%` ({tokens}/{window} tokens)",
        f"- conversation: `{payload.get('conversation_id')}`",
        f"- transcript: `{transcript}`" if transcript else "- transcript: _(none)_",
        "",
        "## Recent dialogue (redacted / truncated)",
        "",
        excerpt,
        "",
        "## Next step for agents",
        "",
        f"If this work continues, write a curated handoff to "
        f"`{CONTEXT_REL.as_posix()}/{LATEST_NAME}` and a dated file under "
        f"`{HANDOFFS_REL.as_posix()}/`, then index it in `{INDEX_NAME}`.",
        "",
    ]
    try:
        out.write_text("\n".join(lines), encoding="utf-8")
        _index_append(
            context_dir,
            when=stamp,
            rel=out.relative_to(context_dir.parent.parent).as_posix(),
            summary=f"auto compact ({usage}%)",
        )
        return out.relative_to(context_dir.parent.parent)
    except OSError:
        return None


def _transcript_path(payload: dict) -> Path | None:
    for candidate in (
        payload.get("transcript_path"),
        os.environ.get("CURSOR_TRANSCRIPT_PATH"),
    ):
        if not candidate:
            continue
        path = Path(str(candidate)).expanduser()
        if path.is_file():
            return path.resolve()
        if path.is_dir():
            matches = sorted(path.glob("*.jsonl"))
            if matches:
                return matches[0].resolve()
    return None


def _transcript_excerpt(path: Path) -> str:
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return "_Failed to read transcript._"
    picked: list[str] = []
    for line in lines[-400:]:
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            continue
        role = row.get("role")
        if role not in {"user", "assistant"}:
            continue
        text = _message_text(row)
        if not text:
            continue
        text = _redact(text)
        if len(text) > MAX_TEXT:
            text = text[: MAX_TEXT - 12].rstrip() + "…"
        picked.append(f"### {role}\n\n{text}\n")
        if len(picked) >= MAX_TRANSCRIPT_LINES:
            picked = picked[-MAX_TRANSCRIPT_LINES:]
    return "\n".join(picked) if picked else "_No user/assistant text extracted._"


def _message_text(row: dict) -> str:
    message = row.get("message") or {}
    content = message.get("content")
    chunks: list[str] = []
    if isinstance(content, str):
        chunks.append(content)
    elif isinstance(content, list):
        for part in content:
            if not isinstance(part, dict):
                continue
            if part.get("type") == "text" and part.get("text"):
                chunks.append(str(part["text"]))
    text = "\n".join(chunks).strip()
    # Drop huge system wrappers; keep the user_query / final prose when present.
    match = re.search(r"<user_query>\s*(.*?)\s*</user_query>", text, re.S)
    if match:
        return match.group(1).strip()
    return text


def _index_append(context_dir: Path, when: str, rel: str, summary: str) -> None:
    index = context_dir / INDEX_NAME
    try:
        existing = index.read_text(encoding="utf-8") if index.exists() else ""
    except OSError:
        return
    if not existing.strip():
        existing = (
            "# Context index\n\n"
            "| When | File | Summary |\n"
            "|---|---|---|\n"
        )
    if "| When |" not in existing:
        existing = existing.rstrip() + "\n\n| When | File | Summary |\n|---|---|---|\n"
    line = f"| {when} | `{rel}` | {summary} |\n"
    if line in existing:
        return
    try:
        index.write_text(existing.rstrip() + "\n" + line, encoding="utf-8")
    except OSError:
        return


def _redact(text: str) -> str:
    return SECRET_RE.sub(r"\1=[redacted]", text)


def _emit(payload: dict) -> None:
    sys.stdout.write(json.dumps(payload, ensure_ascii=False))
    sys.stdout.flush()


if __name__ == "__main__":
    raise SystemExit(main())
