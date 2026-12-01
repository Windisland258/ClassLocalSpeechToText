"""Export lecture transcripts to Word (.docx), Markdown (.md), Plain Text (.txt), and Subtitles (.srt).

Supports two presentation styles:
- 'document' (default): Clean Word-like flowing paragraphs grouped by natural time window (default 30s),
  section markers, long silences (>5s), or language changes, with yellow highlight on starred key points.
- 'timeline': Original sentence-by-sentence layout with per-sentence timestamps and language badges.
"""

from __future__ import annotations

import io
import time
from typing import Any

from docx import Document
from docx.enum.text import WD_ALIGN_PARAGRAPH, WD_COLOR_INDEX
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Inches, Pt, RGBColor

from .i18n import t as tr

EAST_ASIA_FONT = {"zh-CN": "Microsoft YaHei", "ja-JP": "Yu Gothic", "en-US": "Yu Gothic"}


def format_timestamp(seconds: float) -> str:
    sec = max(0, int(seconds))
    h, rem = divmod(sec, 3600)
    m, s = divmod(rem, 60)
    if h > 0:
        return f"{h:02d}:{m:02d}:{s:02d}"
    return f"{m:02d}:{s:02d}"


def format_srt_time(seconds: float) -> str:
    ms_total = max(0, int(round(seconds * 1000)))
    h, rem = divmod(ms_total, 3_600_000)
    m, rem = divmod(rem, 60_000)
    s, ms = divmod(rem, 1000)
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def _join_texts(segs: list[dict[str, Any]]) -> str:
    parts: list[str] = []
    for seg in segs:
        txt = (seg.get("text") or "").strip()
        if not txt:
            continue
        if not parts:
            parts.append(txt)
        else:
            prev = parts[-1]
            # Add space between Latin/ASCII words, no extra space between CJK characters
            if prev[-1].isascii() and prev[-1].isalnum() and txt[0].isascii() and txt[0].isalnum():
                parts.append(" " + txt)
            else:
                parts.append(txt)
    return "".join(parts)


def group_segments_into_paragraphs(
    segments: list[dict[str, Any]],
    group_sec: int = 30,
) -> list[dict[str, Any]]:
    """Merge sentence segments into clean Word-like paragraphs.

    Starts a new paragraph when:
    - A section marker is encountered
    - Time elapsed since paragraph start reaches `group_sec` (when group_sec > 0)
    - Silence gap between consecutive segments exceeds 5.0 seconds
    - Language changes between segments (e.g. JA -> ZH)
    """
    blocks: list[dict[str, Any]] = []
    current: dict[str, Any] | None = None

    for seg in segments:
        if seg.get("is_marker"):
            if current is not None:
                blocks.append(current)
                current = None
            blocks.append({"is_marker": True, "segment": seg})
            continue

        start = float(seg.get("start_time", 0.0))
        end = float(seg.get("end_time", start))
        lang = seg.get("language") or "auto"

        should_split = False
        if current is not None:
            elapsed = start - current["start_time"]
            gap = start - current["end_time"]
            if group_sec > 0 and elapsed >= group_sec:
                should_split = True
            elif gap >= 5.0:
                should_split = True
            elif current["language"] != lang and current["language"] != "auto" and lang != "auto":
                should_split = True

        if current is None or should_split:
            if current is not None:
                blocks.append(current)
            current = {
                "is_marker": False,
                "start_time": start,
                "end_time": end,
                "language": lang,
                "segments": [seg],
            }
        else:
            current["segments"].append(seg)
            current["end_time"] = max(current["end_time"], end)

    if current is not None:
        blocks.append(current)
    return blocks


def _set_paragraph_bottom_border(paragraph, color_hex: str = "CBD5E1") -> None:
    pPr = paragraph._p.get_or_add_pPr()
    pBdr = OxmlElement("w:pBdr")
    bottom = OxmlElement("w:bottom")
    bottom.set(qn("w:val"), "single")
    bottom.set(qn("w:sz"), "6")
    bottom.set(qn("w:space"), "6")
    bottom.set(qn("w:color"), color_hex)
    pBdr.append(bottom)
    pPr.append(pBdr)


def _configure_cjk_font(doc: Document, lang: str | None = None) -> None:
    # Comfortable Word page margins
    for section in doc.sections:
        section.top_margin = Inches(0.85)
        section.bottom_margin = Inches(0.85)
        section.left_margin = Inches(0.95)
        section.right_margin = Inches(0.95)

    normal = doc.styles["Normal"]
    normal.font.name = "Calibri"
    normal.font.size = Pt(11)
    normal.font.color.rgb = RGBColor(30, 41, 59)
    rPr = normal._element.get_or_add_rPr()
    rFonts = rPr.find(qn("w:rFonts"))
    if rFonts is None:
        rFonts = OxmlElement("w:rFonts")
        rPr.append(rFonts)
    rFonts.set(qn("w:eastAsia"), EAST_ASIA_FONT.get(lang or "", "Microsoft YaHei"))


def export_docx(
    session: dict[str, Any],
    starred_only: bool = False,
    style: str = "document",
    group_sec: int = 30,
    include_timestamps: bool = True,
    lang: str | None = None,
) -> bytes:
    doc = Document()
    _configure_cjk_font(doc, lang)

    # Title
    title_p = doc.add_paragraph()
    title_p.paragraph_format.space_before = Pt(0)
    title_p.paragraph_format.space_after = Pt(4)
    t_run = title_p.add_run(session.get("title") or tr("export.untitled", lang))
    t_run.bold = True
    t_run.font.size = Pt(20)
    t_run.font.color.rgb = RGBColor(15, 23, 42)

    # Metadata subtitle with subtle divider line
    created_str = time.strftime("%Y-%m-%d %H:%M", time.localtime(session.get("created_at", time.time())))
    meta_parts = [tr("export.recorded_at", lang, value=created_str)]
    if session.get("course"):
        meta_parts.append(tr("export.course", lang, value=session["course"]))
    if session.get("duration"):
        meta_parts.append(tr("export.duration", lang, value=format_timestamp(session["duration"])))
    if starred_only:
        meta_parts.append(tr("export.filter_starred", lang))

    meta_p = doc.add_paragraph("   |   ".join(meta_parts))
    meta_p.paragraph_format.space_after = Pt(14)
    for run in meta_p.runs:
        run.font.size = Pt(9.5)
        run.font.color.rgb = RGBColor(100, 116, 139)
    _set_paragraph_bottom_border(meta_p, "CBD5E1")

    segments = session.get("segments", [])
    if starred_only:
        segments = [s for s in segments if s.get("is_starred") or s.get("is_marker")]

    if style == "document":
        blocks = group_segments_into_paragraphs(segments, group_sec=group_sec)
        for blk in blocks:
            if blk["is_marker"]:
                seg = blk["segment"]
                hp = doc.add_paragraph()
                hp.paragraph_format.space_before = Pt(14)
                hp.paragraph_format.space_after = Pt(6)
                h_run = hp.add_run(seg["text"])
                h_run.bold = True
                h_run.font.size = Pt(13.5)
                h_run.font.color.rgb = RGBColor(67, 56, 202)
                if include_timestamps:
                    ts_r = hp.add_run(f"   ({format_timestamp(seg['start_time'])})")
                    ts_r.font.size = Pt(9.5)
                    ts_r.font.color.rgb = RGBColor(148, 163, 184)
                continue

            p = doc.add_paragraph()
            p.paragraph_format.line_spacing = 1.5
            p.paragraph_format.space_after = Pt(10)

            if include_timestamps:
                ts_run = p.add_run(f"[{format_timestamp(blk['start_time'])}]  ")
                ts_run.font.size = Pt(9)
                ts_run.font.color.rgb = RGBColor(148, 163, 184)

            notes_in_para: list[str] = []
            prev_text = ""
            for seg in blk["segments"]:
                txt = (seg.get("text") or "").strip()
                if not txt:
                    continue
                prefix_space = ""
                if prev_text and prev_text[-1].isascii() and prev_text[-1].isalnum() and txt[0].isascii() and txt[0].isalnum():
                    prefix_space = " "
                run = p.add_run(prefix_space + txt)
                run.font.size = Pt(11)
                if seg.get("is_starred"):
                    run.bold = True
                    run.font.highlight_color = WD_COLOR_INDEX.YELLOW
                prev_text = txt
                if seg.get("note"):
                    notes_in_para.append(seg["note"])

            for note_txt in notes_in_para:
                np_p = doc.add_paragraph()
                np_p.paragraph_format.left_indent = Pt(18)
                np_p.paragraph_format.space_before = Pt(0)
                np_p.paragraph_format.space_after = Pt(8)
                n_run = np_p.add_run(tr("export.note", lang, value=note_txt))
                n_run.italic = True
                n_run.font.size = Pt(9.5)
                n_run.font.color.rgb = RGBColor(71, 85, 105)
    else:
        # Original per-sentence timeline style
        for seg in segments:
            if seg.get("is_marker"):
                h = doc.add_heading(f"📌 {seg['text']}  ({format_timestamp(seg['start_time'])})", level=2)
                continue

            p = doc.add_paragraph()
            p.paragraph_format.line_spacing = 1.35
            p.paragraph_format.space_after = Pt(6)

            star = "★ " if seg.get("is_starred") else ""
            lang_code = (seg.get("language") or "auto").upper()
            ts_run = p.add_run(f"{star}[{format_timestamp(seg['start_time'])}] [{lang_code}] ")
            ts_run.bold = bool(seg.get("is_starred"))
            ts_run.font.size = Pt(9.5)
            ts_run.font.color.rgb = RGBColor(217, 119, 6) if seg.get("is_starred") else RGBColor(79, 70, 229)

            text_run = p.add_run(seg["text"])
            text_run.font.size = Pt(11)
            if seg.get("is_starred"):
                text_run.bold = True
                text_run.font.highlight_color = WD_COLOR_INDEX.YELLOW

            if seg.get("note"):
                note_p = doc.add_paragraph()
                note_p.paragraph_format.left_indent = Pt(18)
                note_p.paragraph_format.space_after = Pt(6)
                n_run = note_p.add_run(tr("export.note", lang, value=seg["note"]))
                n_run.italic = True
                n_run.font.size = Pt(10)
                n_run.font.color.rgb = RGBColor(71, 85, 105)

    buf = io.BytesIO()
    doc.save(buf)
    return buf.getvalue()


def export_markdown(
    session: dict[str, Any],
    starred_only: bool = False,
    style: str = "document",
    group_sec: int = 30,
    lang: str | None = None,
) -> str:
    created_str = time.strftime("%Y-%m-%d %H:%M", time.localtime(session.get("created_at", time.time())))
    lines = [f"# {session.get('title') or tr('export.untitled', lang)}", ""]
    lines.append(f"- {tr('export.recorded_at', lang, value=created_str)}")
    if session.get("course"):
        lines.append(f"- {tr('export.course', lang, value=session['course'])}")
    if session.get("duration"):
        lines.append(f"- {tr('export.duration', lang, value=format_timestamp(session['duration']))}")
    if starred_only:
        lines.append(f"- {tr('export.filter_starred', lang)}")
    lines.append("")
    lines.append("---")
    lines.append("")

    segments = session.get("segments", [])
    if starred_only:
        segments = [s for s in segments if s.get("is_starred") or s.get("is_marker")]

    if style == "document":
        for blk in group_segments_into_paragraphs(segments, group_sec=group_sec):
            if blk["is_marker"]:
                seg = blk["segment"]
                lines.append(f"\n## {seg['text']} (`{format_timestamp(seg['start_time'])}`)\n")
                continue
            parts = []
            notes = []
            for seg in blk["segments"]:
                t = (seg.get("text") or "").strip()
                if not t:
                    continue
                parts.append(f"**{t}**" if seg.get("is_starred") else t)
                if seg.get("note"):
                    notes.append(seg["note"])
            lines.append(f"`[{format_timestamp(blk['start_time'])}]` " + "".join(parts))
            lines.append("")
            for n in notes:
                lines.append(f"> {tr('export.note', lang, value=n)}\n")
    else:
        for seg in segments:
            ts = format_timestamp(seg["start_time"])
            if seg.get("is_marker"):
                lines.append(f"\n## 📌 {seg['text']} (`{ts}`)\n")
                continue
            seg_lang = (seg.get("language") or "auto").upper()
            prefix = "⭐ " if seg.get("is_starred") else ""
            text = f"**{seg['text']}**" if seg.get("is_starred") else seg["text"]
            lines.append(f"- {prefix}`{ts}` `{seg_lang}` {text}")
            if seg.get("note"):
                lines.append(f"  > {tr('export.note', lang, value=seg['note'])}")
    return "\n".join(lines) + "\n"


def export_txt(
    session: dict[str, Any],
    starred_only: bool = False,
    include_timestamps: bool = True,
    style: str = "document",
    group_sec: int = 30,
    lang: str | None = None,
) -> str:
    lines = [session.get("title") or tr("export.untitled", lang), "=" * 40, ""]
    segments = session.get("segments", [])
    if starred_only:
        segments = [s for s in segments if s.get("is_starred") or s.get("is_marker")]

    if style == "document":
        for blk in group_segments_into_paragraphs(segments, group_sec=group_sec):
            if blk["is_marker"]:
                seg = blk["segment"]
                lines.append(f"\n【{seg['text']}】\n")
                continue
            body = _join_texts(blk["segments"])
            if include_timestamps:
                lines.append(f"[{format_timestamp(blk['start_time'])}] {body}")
            else:
                lines.append(body)
            for seg in blk["segments"]:
                if seg.get("note"):
                    lines.append(f"  ({tr('export.note', lang, value=seg['note'])})")
            lines.append("")
    else:
        for seg in segments:
            if seg.get("is_marker"):
                lines.append(f"\n--- {seg['text']} ({format_timestamp(seg['start_time'])}) ---\n")
                continue
            star = f"[{tr('export.starred_tag', lang)}] " if seg.get("is_starred") else ""
            if include_timestamps:
                seg_lang = (seg.get("language") or "auto").upper()
                lines.append(f"{star}[{format_timestamp(seg['start_time'])}] [{seg_lang}] {seg['text']}")
            else:
                lines.append(f"{star}{seg['text']}")
            if seg.get("note"):
                lines.append(f"    {tr('export.note', lang, value=seg['note'])}")
    return "\n".join(lines) + "\n"


def export_srt(session: dict[str, Any], starred_only: bool = False) -> str:
    segments = [s for s in session.get("segments", []) if not s.get("is_marker")]
    if starred_only:
        segments = [s for s in segments if s.get("is_starred")]

    blocks = []
    for idx, seg in enumerate(segments, 1):
        start = format_srt_time(seg["start_time"])
        end = format_srt_time(max(seg["end_time"], seg["start_time"] + 0.5))
        blocks.append(f"{idx}\n{start} --> {end}\n{seg['text']}\n")
    return "\n".join(blocks)
