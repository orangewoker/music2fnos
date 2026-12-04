"""LRC sidecars; align translations by exact millisecond timestamps."""
import re
from pathlib import Path

from .atomic import atomic_target

TIMESTAMP = re.compile(r"\[(\d{1,4}):([0-5]\d)(?:[.:](\d{1,3}))?\]")


def _entries(text):
    timings = {}
    headers = []
    for line in text.splitlines():
        index = 0
        matches = []
        while match := TIMESTAMP.match(line, index):
            matches.append(match)
            index = match.end()
        if not matches:
            if line.strip():
                headers.append(line.strip())
            continue
        for match in matches:
            minutes, seconds, fraction = match.groups()
            tick = (int(minutes) * 60 + int(seconds)) * 1000 + int((fraction or "").ljust(3, "0"))
            timings.setdefault(tick, []).append(line[index:].strip())
    return headers, timings


def merge_lrc(original: str, translation: str) -> str:
    headers, source = _entries(original)
    _, translated = _entries(translation)
    if not source or not translated:
        return original
    lines = headers.copy()
    for tick, content in sorted(source.items()):
        minutes, milliseconds = divmod(tick, 60_000)
        seconds, fraction = divmod(milliseconds, 1_000)
        combined = " / ".join(dict.fromkeys(text for text in content + translated.get(tick, []) if text))
        lines.append(f"[{minutes:02d}:{seconds:02d}.{fraction:03d}]{combined}")
    return "\n".join(lines) + "\n"


def _lyric(result, key):
    obj = result.get(key)
    text = obj.get("lyric") if isinstance(obj, dict) else None
    return text if isinstance(text, str) and text.strip() else ""


def lyrics_text(result, merge):
    if not isinstance(result, dict):
        return ""
    original, translated = _lyric(result, "lrc"), _lyric(result, "tlyric")
    return merge_lrc(original, translated) if original and translated and merge else original


def write_lyrics(target: Path, text: str):
    with atomic_target(target.with_suffix(".lrc")) as tmp:
        tmp.write_text(text, encoding="utf-8", newline="\n")
