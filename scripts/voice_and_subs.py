import re
from pathlib import Path
from typing import Any, Dict, List


def _format_ass_time(seconds: float) -> str:
    sec = max(0.0, float(seconds))
    hours = int(sec // 3600)
    minutes = int((sec % 3600) // 60)
    whole_sec = int(sec % 60)
    centis = int(round((sec - int(sec)) * 100))
    if centis >= 100:
        centis = 0
        whole_sec += 1
    if whole_sec >= 60:
        whole_sec = 0
        minutes += 1
    if minutes >= 60:
        minutes = 0
        hours += 1
    return f"{hours}:{minutes:02d}:{whole_sec:02d}.{centis:02d}"


def _escape_ass_text(text: str) -> str:
    if not text:
        return ""
    s = str(text).replace("\r\n", "\n").replace("\r", "\n")
    s = s.replace("{", "(").replace("}", ")")
    lines = [line.strip() for line in s.split("\n") if line.strip()]
    return "\\N".join(lines)


def _split_caption_lines(text: str, max_chars: int = 24, max_lines: int = 2) -> str:
    cleaned = re.sub(r"\s+", " ", str(text or "")).strip().upper()
    if not cleaned:
        return ""
    words = cleaned.split(" ")
    lines: List[str] = []
    cur = ""
    for w in words:
        cand = f"{cur} {w}".strip() if cur else w
        if len(cand) <= max_chars:
            cur = cand
        else:
            if cur:
                lines.append(cur)
            cur = w
            if len(lines) >= max_lines:
                break
    if cur and len(lines) < max_lines:
        lines.append(cur)
    return "\n".join(lines[:max_lines])


def write_ass_subtitles(
    items: List[Dict[str, Any]],
    durations: List[float],
    out_ass_path: Path,
    font_name: str = "DejaVu Sans",
) -> Path:
    """Создаёт ASS-файл субтитров под вертикальный кадр 1080x1920."""
    out_ass_path.parent.mkdir(parents=True, exist_ok=True)
    header = (
        "[Script Info]\n"
        "ScriptType: v4.00+\n"
        "PlayResX: 1080\n"
        "PlayResY: 1920\n"
        "ScaledBorderAndShadow: yes\n\n"
        "[V4+ Styles]\n"
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, "
        "Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, "
        "Alignment, MarginL, MarginR, MarginV, Encoding\n"
        f"Style: Default,{font_name},56,&H00FFFFFF,&H000000FF,&H00000000,&H80000000,"
        "-1,0,0,0,100,100,0,0,1,3,2,2,70,70,320,1\n\n"
        "[Events]\n"
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
    )

    events: List[str] = []
    cursor = 0.0
    for idx, item in enumerate(items):
        dur = float(durations[idx]) if idx < len(durations) else 4.0
        start_sec = cursor
        end_sec = max(start_sec + 0.5, cursor + dur - 0.05)
        cursor += dur

        raw_sub = item.get("subtitle_text") or item.get("caption") or ""
        wrapped = _split_caption_lines(raw_sub, max_chars=24, max_lines=2)
        ass_text = _escape_ass_text(wrapped)
        if not ass_text:
            continue

        start_str = _format_ass_time(start_sec)
        end_str = _format_ass_time(end_sec)
        events.append(f"Dialogue: 0,{start_str},{end_str},Default,,0,0,0,,{ass_text}")

    out_ass_path.write_text(header + "\n".join(events) + ("\n" if events else ""), encoding="utf-8")
    return out_ass_path
