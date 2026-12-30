"""Turn YouTube captions into SRT, TXT, DOCX and PDF files. Standard library only.

PDF uses Android's own text layout, so Hindi, Arabic, Chinese etc. are shaped correctly.
"""

from __future__ import annotations

import json
import re
import zipfile
from pathlib import Path
from xml.sax.saxutils import escape

FORMATS = {
    "srt": "application/x-subrip",
    "txt": "text/plain",
    "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "pdf": "application/pdf",
}
_NO_SPACES = ("zh", "ja", "th", "lo", "km", "my")
_RTL = ("ar", "fa", "he", "iw", "ur", "yi", "ps", "sd", "ug")


def list_tracks(info: dict) -> list[dict]:
    """Uploaded subtitles, then the auto-generated captions in the spoken language (no machine translations)."""
    def json3(formats):
        return next((f["url"] for f in formats or [] if f.get("ext") == "json3" and f.get("url")), None)

    def name(formats, code):
        return next((f["name"] for f in formats or [] if f.get("name")), code)

    tracks = []
    for code, formats in (info.get("subtitles") or {}).items():
        url = json3(formats)
        if url and code != "live_chat":
            tracks.append({"code": code, "label": f"{name(formats, code)} (uploaded)", "url": url})
    auto = info.get("automatic_captions") or {}
    codes = [c for c in auto if c.endswith("-orig")]
    if not codes:       # some YouTube responses do not mark the original: take the untranslated ones
        codes = [c for c in auto if (u := json3(auto[c])) and "tlang=" not in u]
    for code in codes:
        url = json3(auto[code])
        if url:
            plain = code.removesuffix("-orig")
            label = name(auto[code], plain).replace(" (Original)", "")
            tracks.append({"code": plain, "label": f"{label} (auto-generated)", "url": url})
    return tracks


def parse_json3(raw: str) -> list[tuple[int, int, str]]:
    """(start_ms, end_ms, text) for every caption line."""
    cues = []
    for event in json.loads(raw).get("events") or []:
        text = "".join(s.get("utf8", "") for s in event.get("segs") or [])
        text = " ".join(re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ufffe\uffff]", "", text).split())
        if text:
            start = int(event.get("tStartMs") or 0)
            cues.append((start, start + int(event.get("dDurationMs") or 2000), text))
    cues.sort(key=lambda c: c[0])
    # Auto captions scroll, so their times overlap: end each line when the next one starts.
    for i in range(len(cues) - 1):
        start, end, text = cues[i]
        if start < cues[i + 1][0] < end:
            cues[i] = (start, cues[i + 1][0], text)
    return cues


def for_clip(cues: list, start_s: int, end_s: int) -> list:
    """Every line spoken during the clip. A line cut by either edge is kept whole."""
    return [c for c in cues if c[0] < end_s * 1000 and c[1] > start_s * 1000]


def rebase(cues: list, start_s: int) -> list:
    """Subtitle times counted from the start of the clip, to match the saved video."""
    return [(max(a - start_s * 1000, 0), b - start_s * 1000, t) for a, b, t in cues]


def _srt_time(ms: int) -> str:
    h, ms = divmod(ms, 3_600_000)
    m, ms = divmod(ms, 60_000)
    s, ms = divmod(ms, 1000)
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def paragraphs(cues: list, lang: str) -> list[str]:
    """About 30 seconds of speech per paragraph, each starting with its time."""
    joiner = "" if lang.split("-")[0] in _NO_SPACES else " "
    out, words, first = [], [], 0

    def flush():
        if words:
            s = first // 1000
            stamp = f"{s // 3600}:{s // 60 % 60:02d}:{s % 60:02d}" if s >= 3600 else f"{s // 60}:{s % 60:02d}"
            out.append(f"[{stamp}] {joiner.join(words)}")
            words.clear()

    for start, _, text in cues:
        if words and start - first >= 30_000:
            flush()
        if not words:
            first = start
        words.append(text)
    flush()
    return out


def _docx(path: Path, title: str, paras: list[str], rtl: bool) -> None:
    def para(text: str, bold: bool = False) -> str:
        ppr = '<w:spacing w:after="160"/>'
        rpr = ("<w:b/><w:bCs/>" if bold else "") + ("<w:rtl/>" if rtl else "")
        if rtl:
            ppr = "<w:bidi/>" + ppr
        return (f'<w:p><w:pPr>{ppr}</w:pPr><w:r><w:rPr>{rpr}</w:rPr>'
                f'<w:t xml:space="preserve">{escape(text)}</w:t></w:r></w:p>')

    ns = "http://schemas.openxmlformats.org"
    head = '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("[Content_Types].xml", head +
                   f'<Types xmlns="{ns}/package/2006/content-types">'
                   '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
                   '<Default Extension="xml" ContentType="application/xml"/>'
                   '<Override PartName="/word/document.xml" ContentType="application/'
                   'vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/></Types>')
        z.writestr("_rels/.rels", head +
                   f'<Relationships xmlns="{ns}/package/2006/relationships"><Relationship Id="rId1" '
                   f'Type="{ns}/officeDocument/2006/relationships/officeDocument" Target="word/document.xml"/>'
                   '</Relationships>')
        z.writestr("word/document.xml", head +
                   f'<w:document xmlns:w="{ns}/wordprocessingml/2006/main"><w:body>' +
                   para(title, True) + "".join(para(p) for p in paras) + "</w:body></w:document>")


def _pdf(path: Path, title: str, paras: list[str]) -> None:
    try:
        from java import jclass
    except ImportError:
        raise RuntimeError("PDF can only be made inside the Android app.")
    PdfDocument = jclass("android.graphics.pdf.PdfDocument")
    PageBuilder = jclass("android.graphics.pdf.PdfDocument$PageInfo$Builder")
    TextPaint = jclass("android.text.TextPaint")
    LayoutBuilder = jclass("android.text.StaticLayout$Builder")
    FileOutputStream = jclass("java.io.FileOutputStream")

    width, height, margin = 595, 842, 50                  # A4 in points
    doc = PdfDocument()
    state = {"page": None, "number": 0, "y": margin}

    def new_page():
        if state["page"] is not None:
            doc.finishPage(state["page"])
        state["number"] += 1
        state["page"] = doc.startPage(PageBuilder(width, height, state["number"]).create())
        state["y"] = margin

    def draw(text: str, size: float):
        paint = TextPaint()
        paint.setAntiAlias(True)
        paint.setTextSize(float(size))
        length = len(text.encode("utf-16-le")) // 2       # Java counts UTF-16 units
        layout = LayoutBuilder.obtain(text, 0, length, paint, width - 2 * margin).build()
        line, count = 0, layout.getLineCount()
        while line < count:
            top, last = layout.getLineTop(line), line
            while last < count and layout.getLineBottom(last) - top <= height - margin - state["y"]:
                last += 1
            if last == line:
                new_page()
                continue
            used = layout.getLineBottom(last - 1) - top
            canvas = state["page"].getCanvas()
            canvas.save()
            canvas.translate(float(margin), float(state["y"] - top))
            canvas.clipRect(0, top, width - 2 * margin, top + used)
            layout.draw(canvas)
            canvas.restore()
            state["y"] += used
            line = last
        state["y"] += 9

    try:
        new_page()
        draw(title, 15)
        for p in paras:
            draw(p, 11)
        doc.finishPage(state["page"])
        stream = FileOutputStream(str(path))
        try:
            doc.writeTo(stream)
        finally:
            stream.close()
    finally:
        doc.close()


def write(path: Path, fmt: str, title: str, cues: list, lang: str) -> None:
    if fmt == "srt":
        path.write_text("".join(f"{i}\n{_srt_time(a)} --> {_srt_time(b)}\n{t}\n\n"
                                for i, (a, b, t) in enumerate(cues, 1)), encoding="utf-8")
        return
    paras = paragraphs(cues, lang)
    if fmt == "txt":
        path.write_text(title + "\n\n" + "\n\n".join(paras) + "\n", encoding="utf-8")
    elif fmt == "docx":
        _docx(path, title, paras, lang.split("-")[0] in _RTL)
    elif fmt == "pdf":
        _pdf(path, title, paras)
    else:
        raise ValueError("Choose SRT, TXT, PDF or DOCX.")
