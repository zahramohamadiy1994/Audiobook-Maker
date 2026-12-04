#!/usr/bin/env python3
"""Audiobook Studio 1.0.1 — chapter-based PDF audiobooks for Zahra.

Run: python AudiobookStudio.py                 (Python 3.10–3.13; 3.12 recommended)
The first launch creates AudiobookRuntime beside this file and installs the small
base dependencies there. Your existing Python environments are not modified.
Choose a PDF, Analyze, review the chapter/text preview, then Build / Resume.
Edge voices use Microsoft's online service. Qwen3-TTS runs locally after its
separate first-time installation and model download. No automatic voice fallback.

Outputs: chapter MP3s, a local listening page with resume/bookmarks, transcripts,
a page/time index, a playlist, and optionally a chapter-marked M4B. The working
folder retains completed speech pieces so an interrupted build can resume.

PDF layout and OCR are inherently imperfect: review the extracted text first.
The program does not summarize or rewrite the author's arguments.
"""
from __future__ import annotations

import argparse
import asyncio
from collections import Counter, defaultdict
import copy
from dataclasses import asdict, dataclass, field
import difflib
import hashlib
import importlib.metadata
import importlib.util
import json
import math
import os
from pathlib import Path
import queue
import re
import shutil
import statistics
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import unicodedata
import venv
import wave
import webbrowser

APP_VERSION = "1.0.1"
EXTRACT_VERSION = 1
AUDIO_VERSION = 1
SAMPLE_RATE = 24000
QWEN_MODEL = "Qwen/Qwen3-TTS-12Hz-1.7B-CustomVoice"
BASE_PACKAGES = ["PyMuPDF==1.26.6", "edge-tts==7.3.1", "imageio-ffmpeg==0.6.0"]
EDGE_VOICES = {
    "Ava · US female": "en-US-AvaMultilingualNeural",
    "Emma · US female": "en-US-EmmaMultilingualNeural",
    "Andrew · US male": "en-US-AndrewMultilingualNeural",
    "Brian · US male": "en-US-BrianMultilingualNeural",
    "Jenny · US female": "en-US-JennyNeural",
    "Aria · US female": "en-US-AriaNeural",
    "Guy · US male": "en-US-GuyNeural",
    "Sonia · British female": "en-GB-SoniaNeural",
    "Ryan · British male": "en-GB-RyanNeural",
}
QWEN_VOICES = {
    "Aiden · native English": "aiden", "Ryan · native English": "ryan",
    "Serena · female, native Chinese": "serena",
    "Vivian · female, native Chinese": "vivian",
}
QWEN_LANGUAGES = ["English", "Auto", "Chinese", "Japanese", "Korean", "German",
                  "French", "Russian", "Portuguese", "Spanish", "Italian"]
DEFAULT_STYLE = ("Narrate an academic audiobook in a warm, calm, engaged voice. "
                 "Use clear pronunciation, natural phrasing, and measured pacing.")


class Cancelled(Exception):
    pass


class Control:
    def __init__(self):
        self.stop = threading.Event()
        self.pause = threading.Event()

    def check(self):
        if self.stop.is_set():
            raise Cancelled("Stopped. Completed speech pieces are saved.")
        while self.pause.is_set():
            if self.stop.wait(0.2):
                raise Cancelled("Stopped. Completed speech pieces are saved.")

    def wait(self, seconds):
        if self.stop.wait(seconds):
            self.check()
        self.check()


def digest(value) -> str:
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
                                    separators=(",", ":")).encode("utf-8")).hexdigest()


def file_digest(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for block in iter(lambda: f.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def atomic_text(path: Path, text: str):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    with tmp.open("w", encoding="utf-8", newline="\n") as f:
        f.write(text)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def write_json(path: Path, data):
    atomic_text(path, json.dumps(data, ensure_ascii=False, indent=2))


def read_json(path: Path, default=None):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def slug(text: str, limit=65) -> str:
    text = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", text)
    text = re.sub(r"\s+", " ", text).strip(" ._") or "Audiobook"
    if re.fullmatch(r"(?:CON|PRN|AUX|NUL|COM[0-9]|LPT[0-9])", text, re.I):
        text = "_" + text
    return text[:limit].rstrip(" .")


def normalized(text: str) -> str:
    return re.sub(r"[^\w]+", " ", unicodedata.normalize("NFKC", text).casefold()).strip()


def title_key(text: str) -> str:
    text = re.sub(r"^(?:chapter|part|section)\s+(?:\d+|[ivxlcdm]+)\s*[.:-]?\s*", "", text, flags=re.I)
    text = re.sub(r"^\d+(?:\.\d+)*[.)]?\s+", "", text)
    return normalized(text)


def page_ranges(value: str, page_count: int) -> set[int]:
    result = set()
    if not value.strip():
        return result
    for part in value.split(","):
        m = re.fullmatch(r"\s*(\d+)(?:\s*-\s*(\d+))?\s*", part)
        if not m:
            raise ValueError("Skip pages must look like 1-4, 9, 20-22 (PDF page numbers).")
        a, b = int(m[1]), int(m[2] or m[1])
        if not 1 <= a <= b <= page_count:
            raise ValueError(f"Invalid PDF page range: {part!r}; this PDF has {page_count} pages.")
        result.update(range(a, b + 1))
    return result


@dataclass
class ExtractOptions:
    citations: bool = True
    tables: bool = True
    footnotes: bool = True
    captions: bool = True
    contents: bool = True
    skip_pages: str = ""
    ocr_language: str = "eng"
    chapter_level: int = 0  # 0 = choose the first useful bookmark level


@dataclass
class VoiceOptions:
    engine: str = "edge"
    voice: str = "en-US-AvaMultilingualNeural"
    language: str = "English"
    speed: int = -5
    style: str = DEFAULT_STYLE
    model: str = QWEN_MODEL
    max_minutes: int = 15  # 0 = one MP3 per chapter
    m4b: bool = False


def looks_like_citation(inner: str) -> bool:
    """Conservative author-year citations; ordinary dates/measurements survive."""
    if len(inner) > 600:
        return False
    for entry in inner.split(";"):
        entry = re.sub(r"^(?:see(?: also)?|cf\.|e\.g\.,?)\s+", "", entry.strip(), flags=re.I)
        m = re.fullmatch(r"(.+?),?\s+((?:1[89]|20)\d{2}[a-z]?)(?:\s*[,;:]\s*(?:pp?\.?\s*)?[\d–\- ,]+)?", entry)
        if not m:
            return False
        author = m[1].rstrip(", ")
        tokens = re.findall(r"[^\W\d_]+(?:['’\-][^\W\d_]+)*", author)
        if not tokens or len(tokens) > 12 or not tokens[0][0].isupper():
            return False
        allowed = {"et", "al", "and", "de", "del", "van", "von", "der", "da", "di"}
        if any(not t[0].isupper() and t.lower() not in allowed for t in tokens):
            return False
        if re.search(r"\d|[=<>]", author):
            return False
    return True


def clean_text(text: str, citations=True) -> str:
    text = unicodedata.normalize("NFKC", text).replace("\u00ad", "")
    # Join a word broken at a printed line ending, not ordinary spaced hyphens.
    text = re.sub(r"(?<=[^\W\d_])-\s*\n\s*(?=[a-zà-ÿ])", "", text)
    text = re.sub(r"\s+", " ", text)
    if citations:
        text = re.sub(r"\(([^()]*)\)", lambda m: " " if looks_like_citation(m[1]) else m[0], text)
        def bracket(m):
            nums = re.findall(r"\d+", m[0])
            return " " if nums and all(int(n) < 1000 for n in nums) else m[0]
        text = re.sub(r"\[\s*\d+(?:\s*[,;–\-]\s*\d+)*\s*\]", bracket, text)
    text = re.sub(r"https?://\S+|\b(?:doi\s*:\s*)10\.\d{4,9}/\S+", " ", text, flags=re.I)
    text = re.sub(r"\s+([,.;:!?])", r"\1", text)
    return re.sub(r"\s+", " ", text).strip()


EXCLUDED_TITLE = re.compile(
    r"^(?:(?:\d+(?:\.\d+)*[.)]?|[ivxlcdm]+)\s+)?"
    r"(?:table of contents|contents|list of (?:figures|tables|illustrations|abbreviations)|"
    r"references(?: cited)?|bibliography|works cited|notes|endnotes|index|"
    r"acknowledg(?:e)?ments|copyright|title page|cover|front matter|"
    r"appendi(?:x|ces)(?:\s+[a-z0-9]+)?)(?:\s*[:.].*)?$", re.I)
BACK_TITLE = re.compile(r"^(?:(?:\d+(?:\.\d+)*[.)]?|[ivxlcdm]+)\s+)?"
                        r"(?:references(?: cited)?|bibliography|works cited|endnotes|index)$", re.I)
CHAPTER_PATTERN = re.compile(r"^(?:chapter|part|book)\s+(?:\d+|[ivxlcdm]+|one|two|three|four|five|six|seven|eight|nine|ten)\b", re.I)
COMMON_HEADING = re.compile(r"^(?:abstract|introduction|background|literature review|"
    r"theoretical framework|method(?:s|ology)?|materials and methods|results|discussion|"
    r"conclusions?|limitations|references|bibliography|acknowledg(?:e)?ments|appendices)$", re.I)


def join_lines(lines):
    return clean_text("\n".join(lines), citations=False)


def order_columns(blocks: list[dict], width: float) -> list[dict]:
    """Common one/two-column layouts, split into bands at full-width text."""
    mid = width / 2
    left = [b for b in blocks if b["bbox"][2] <= mid + 8 and len(b["text"]) > 100]
    right = [b for b in blocks if b["bbox"][0] >= mid - 8 and len(b["text"]) > 100]
    if not left or not right:
        return sorted(blocks, key=lambda b: (round(b["bbox"][1], 1), b["bbox"][0]))
    wide = sorted([b for b in blocks if b["bbox"][0] < mid - 8 and b["bbox"][2] > mid + 8],
                  key=lambda b: b["bbox"][1])
    narrow = [b for b in blocks if b not in wide]
    ordered = []
    for separator in wide + [None]:
        edge = separator["bbox"][1] if separator else float("inf")
        band = [b for b in narrow if b["bbox"][1] < edge]
        narrow = [b for b in narrow if b["bbox"][1] >= edge]
        ordered.extend(sorted(band, key=lambda b: (b["bbox"][0] >= mid - 8, b["bbox"][1], b["bbox"][0])))
        if separator:
            ordered.append(separator)
    return ordered


def find_tessdata(language: str):
    roots = [os.environ.get("TESSDATA_PREFIX", "")]
    for env in ("ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA"):
        root = os.environ.get(env, "")
        if root:
            roots += [str(Path(root) / "Tesseract-OCR" / "tessdata"),
                      str(Path(root) / "Programs" / "Tesseract-OCR" / "tessdata")]
    roots += ["/usr/share/tesseract-ocr/5/tessdata", "/usr/share/tessdata"]
    try:
        import pymupdf
        roots.append(pymupdf.get_tessdata())
    except Exception:
        pass
    for root in roots:
        if root and all((Path(root) / f"{lang}.traineddata").exists() for lang in language.split("+")):
            return root
    return None


def page_blocks(page, textpage=None):
    import pymupdf
    data = page.get_text("dict", flags=pymupdf.TEXTFLAGS_TEXT, textpage=textpage)
    output = []
    for block in data["blocks"]:
        if block.get("type") != 0:
            continue
        groups, group, previous = [], [], None
        for line in block.get("lines", []):
            spans = [s for s in line["spans"] if s["text"].strip()]
            if not spans:
                continue
            size = statistics.median(s["size"] for s in spans)
            # A heading and body may share a PDF block; preserve their boundary.
            if previous and (abs(size - previous[0]) > 1.5 or line["bbox"][1] - previous[1] > size * 0.85):
                groups.append(group)
                group = []
            group.append(line)
            previous = (size, line["bbox"][3])
        if group:
            groups.append(group)
        for lines in groups:
            spans = [s for ln in lines for s in ln["spans"] if s["text"].strip()]
            if not spans:
                continue
            raw = "\n".join("".join(s["text"] for s in ln["spans"]) for ln in lines)
            text = join_lines(raw.splitlines())
            if text:
                output.append({"text": text, "raw": raw,
                    "bbox": [min(ln["bbox"][0] for ln in lines), min(ln["bbox"][1] for ln in lines),
                             max(ln["bbox"][2] for ln in lines), max(ln["bbox"][3] for ln in lines)],
                    "size": round(statistics.median(s["size"] for s in spans), 1),
                    "bold": sum(len(s["text"]) for s in spans if s.get("flags", 0) & 16) > len(raw) / 2})
    return output


ROMAN = r"m{0,3}(?:cm|cd|d?c{0,3})(?:xc|xl|l?x{0,3})(?:ix|iv|v?i{0,3})"


def toc_lines(blocks):
    """Read printed contents lines with dot leaders or a final page number."""
    entries, pending = [], ""
    for block in blocks:
        for line in block["raw"].splitlines():
            line = line.strip()
            m = re.match(r"^(.{3,150}?)(?:\.{2,}|\s+)\s*(\d{1,4}|(?=[ivxlcdm])" + ROMAN + r")\s*$", line, re.I)
            if m and not re.fullmatch(r"[\d\W]+", m[1]) and len(m[1].split()) <= 20:
                entries.append((re.sub(r"\.{2,}", "", m[1]).strip(), m[2]))
                pending = ""
            elif re.fullmatch(r"\d{1,4}", line) and pending:
                entries.append((pending, line))
                pending = ""
            elif 3 <= len(line) <= 150 and len(line.split()) <= 20:
                pending = line
    return entries


def toc_share(blocks):
    """Share of a page's lines that read as contents entries."""
    lines = [line for b in blocks for line in b["raw"].splitlines() if line.strip()]
    return len(toc_lines(blocks)) / len(lines) if lines else 0.0


def is_contents_page(blocks):
    top_lines = [line.strip() for b in blocks[:5] for line in b["raw"].splitlines()]
    explicit = any(re.fullmatch(r"(?:table of )?contents|list of (?:figures|tables|illustrations)", line, re.I)
                   for line in top_lines[:12])
    entries = toc_lines(blocks)
    leaders = sum(bool(re.search(r"\.{3,}\s*\d+", b["raw"])) for b in blocks)
    return (explicit and len(entries) >= 2) or (len(entries) >= 7 and leaders >= 2)


def heading_match(title: str, blocks: list[dict], page: int, dest_y=None):
    candidates = [(i, b) for i, b in enumerate(blocks) if b["page"] == page]
    target = title_key(title)
    matches = []
    for i, b in candidates:
        key = title_key(b["text"])
        if not target or not key or len(b["text"]) > 240:
            continue
        score = difflib.SequenceMatcher(None, target, key).ratio()
        if target == key or (len(target) > 8 and key.startswith(target + " ")):
            score = 1.0
        if score >= 0.82:
            matches.append((score, -abs(b["bbox"][1] - (dest_y or 0)), i))
    if matches:
        return max(matches)[2], True
    if not candidates:
        later = next((i for i, b in enumerate(blocks) if b["page"] >= page), len(blocks))
        return later, False
    if dest_y is not None and dest_y > 25:
        # Bookmark positions can be a few points above the visible heading.
        later = [(i, b) for i, b in candidates if b["bbox"][1] >= dest_y - 14]
        if later:
            return later[0][0], False
    return candidates[0][0], False


def choose_boundaries(blocks, bookmarks, printed_entries, level, warnings):
    entries = []
    for row in bookmarks:
        idx, matched = heading_match(row["title"], blocks, row["page"], row.get("y"))
        if idx < len(blocks):
            entries.append({**row, "index": idx, "matched": matched})
    selected = []
    if entries:
        levels = sorted(set(e["level"] for e in entries))
        if level:
            selected = [e for e in entries if e["level"] <= level]
        else:
            for depth in levels:
                candidate = [e for e in entries if e["level"] == depth]
                if len({e["index"] for e in candidate if not EXCLUDED_TITLE.fullmatch(e["title"])}) >= 2:
                    selected = candidate
                    break
        if selected:
            # Bibliographies at deeper levels still create exclusion boundaries.
            selected += [e for e in entries if BACK_TITLE.fullmatch(e["title"]) and e not in selected]
            source = "PDF bookmarks"
        else:
            source = "headings"
    else:
        source = "headings"
    if not selected and printed_entries:
        found = []
        for title, printed_page in printed_entries:
            key = title_key(title)
            options = [(i, b) for i, b in enumerate(blocks) if len(b["text"]) < 240
                       and title_key(b["text"]) == key and key]
            if options:
                i, b = options[0]
                found.append({"index": i, "title": title, "page": b["page"], "level": 1,
                              "matched": True})
        if len(found) >= 2:
            selected, source = found, "printed contents matched to headings"
        else:
            warnings.append("Printed contents could not be matched reliably. Headings are used; review chapter starts.")
    if not selected:
        candidates = []
        for i, b in enumerate(blocks):
            t = b["text"]
            if len(t) > 180 or len(t.split()) > 22:
                continue
            style = b["size"] >= b["body_size"] * 1.14 or b["bold"]
            explicit = bool(CHAPTER_PATTERN.match(t))
            numbered = bool(re.match(r"^\d+(?:\.\d+)*[.)]?\s+\S", t))
            if explicit or (style and (numbered or COMMON_HEADING.fullmatch(t) or BACK_TITLE.fullmatch(t))) or (
                b["size"] >= b["body_size"] * 1.35 and i > 0):
                candidates.append({"index": i, "title": t, "page": b["page"], "level": 1,
                                   "matched": True, "explicit": explicit})
        has_chapters = sum(e["explicit"] for e in candidates) >= 2
        if has_chapters:
            candidates = [e for e in candidates if e["explicit"] or BACK_TITLE.fullmatch(e["title"])
                          or COMMON_HEADING.fullmatch(e["title"]) and e["title"].casefold() in ("introduction", "abstract", "conclusion", "conclusions")]
        elif level <= 1:
            candidates = [e for e in candidates if not re.match(r"^\d+\.\d+", e["title"])]
        selected = candidates
        warnings.append("Chapter starts were inferred from text and typography. Review them before a long conversion.")
    # Recognize a real standalone bibliography even if it has no bookmark.
    for i, b in enumerate(blocks):
        if BACK_TITLE.fullmatch(b["text"]) and (b["bold"] or b["size"] >= b["body_size"]):
            if all(e["index"] != i for e in selected):
                selected.append({"index": i, "title": b["text"], "page": b["page"], "matched": True})
    selected.sort(key=lambda e: e["index"])
    deduped = []
    for e in selected:
        if deduped and deduped[-1]["index"] == e["index"]:
            # Prefer the more descriptive child when parent and child coincide.
            if len(e["title"]) > len(deduped[-1]["title"]):
                deduped[-1] = e
        else:
            deduped.append(e)
    if deduped and deduped[0]["index"] > 0:
        first = deduped[0]["index"]
        # Never silently drop article text that precedes its first recognized heading.
        title = "Opening text" if blocks[first]["page"] <= blocks[0]["page"] + 1 else "Front matter"
        deduped.insert(0, {"index": 0, "title": title, "page": blocks[0]["page"], "matched": True})
    if not deduped:
        deduped = [{"index": 0, "title": "Main text", "page": blocks[0]["page"], "matched": False}]
        warnings.append("No dependable chapters found. Use Edit chapter starts, or keep automatic time-based parts.")
    if any(not e.get("matched") for e in deduped):
        warnings.append("Some bookmarks did not match a visible heading; their PDF positions were used.")
    return deduped, source


def sections_from_boundaries(blocks, boundaries):
    result = []
    for n, entry in enumerate(boundaries):
        start = entry["index"]
        end = boundaries[n + 1]["index"] if n + 1 < len(boundaries) else len(blocks)
        selected = blocks[start:end]
        if not selected:
            continue
        title = entry["title"]
        # Combine "Chapter 1" with a separate following chapter title.
        if CHAPTER_PATTERN.match(title) and len(title.split()) <= 3 and len(selected) > 1:
            following = selected[1]
            if len(following["text"]) < 130 and following["size"] > following["body_size"] * 1.12:
                title += " — " + following["text"]
        result.append({"title": title, "include": not bool(EXCLUDED_TITLE.fullmatch(entry["title"])),
                       "start_page": selected[0]["page"], "end_page": selected[-1]["page"],
                       "start_index": start, "end_index": end,
                       "paragraphs": [{"text": b["text"], "page": b["page"], "end_page": b["page"]} for b in selected]})
    return result


def analyze_pdf(pdf_path: Path, output_root: Path, options: ExtractOptions,
                control: Control, status=lambda s: None, fresh=False):
    import pymupdf
    status("Reading PDF identity…")
    source_hash = file_digest(pdf_path)
    work = output_root / f"{slug(pdf_path.stem, 46)}-{source_hash[:8]}"
    work.mkdir(parents=True, exist_ok=True)
    project_file = work / "project.json"
    signature = digest({"pdf": source_hash, "options": asdict(options), "extractor": EXTRACT_VERSION})
    previous = read_json(project_file, {})
    if not fresh and previous.get("signature") == signature:
        previous["work"] = str(work.resolve())
        previous["pdf_path"] = str(pdf_path.resolve())
        status("Loaded saved chapter selection and text edits.")
        return previous
    pages, bookmarks, warnings, removed, unreadable = [], [], [], [], []
    with pymupdf.open(pdf_path) as doc:
        if doc.needs_pass:
            raise ValueError("This PDF is locked. Open an unlocked copy first.")
        if not len(doc):
            raise ValueError("The PDF has no pages.")
        skips = page_ranges(options.skip_pages, len(doc))
        title = (doc.metadata or {}).get("title", "").strip() or pdf_path.stem
        if len(title) > 200 or title.casefold() in {"untitled", "document", "microsoft word"}:
            title = pdf_path.stem
        for row in doc.get_toc(simple=False):
            if len(row) >= 3 and 1 <= row[2] <= len(doc):
                dest = row[3] if len(row) > 3 else {}
                point = dest.get("to")
                bookmarks.append({"level": row[0], "title": str(row[1]).strip(), "page": row[2],
                                  "y": float(point.y) if point is not None else None})
        for p, page in enumerate(doc, 1):
            control.check()
            status(f"Reading PDF page {p}/{len(doc)}…")
            if p in skips:
                pages.append({"page": p, "blocks": [], "width": page.rect.width, "height": page.rect.height, "skip": True})
                removed.append({"page": p, "reason": "User skipped page", "text": ""})
                continue
            blocks = page_blocks(page)
            ocr = False
            count = sum(sum(c.isalnum() for c in b["text"]) for b in blocks)
            image_area = sum(pymupdf.Rect(info["bbox"]).get_area() for info in page.get_image_info())
            if count < 60 and image_area > page.rect.get_area() * 0.55:
                tessdata = find_tessdata(options.ocr_language)
                if not tessdata:
                    unreadable.append(p)
                    warnings.append(f"PDF page {p} needs OCR. Install Tesseract language data ({options.ocr_language}), or explicitly skip this page.")
                else:
                    try:
                        status(f"OCR on PDF page {p}…")
                        tp = page.get_textpage_ocr(language=options.ocr_language, dpi=250, full=True, tessdata=tessdata)
                        blocks = page_blocks(page, tp)
                        ocr = True
                        if sum(len(b["text"]) for b in blocks) < 20:
                            unreadable.append(p)
                            warnings.append(f"OCR returned little text on PDF page {p}; inspect or explicitly skip it.")
                    except Exception as exc:
                        unreadable.append(p)
                        warnings.append(f"OCR failed on PDF page {p}: {exc}")
            table_boxes = []
            if options.tables and not ocr:
                try:
                    for table in page.find_tables(strategy="lines_strict").tables:
                        if table.row_count >= 2 and table.col_count >= 2:
                            table_boxes.append(list(table.bbox))
                            if table.header.external:
                                table_boxes.append(list(table.header.bbox))
                except Exception as exc:
                    warnings.append(f"Table detection failed on PDF page {p}; its text was retained ({type(exc).__name__}).")
            pages.append({"page": p, "blocks": blocks, "width": page.rect.width, "height": page.rect.height,
                          "tables": table_boxes, "ocr": ocr, "label": page.get_label()})
        page_count = len(doc)
    control.check()
    sizes = Counter()
    margin_pages = defaultdict(set)
    for page in pages:
        for b in page["blocks"]:
            if len(b["text"]) > 60:
                sizes[b["size"]] += len(b["text"])
            if b["bbox"][3] < page["height"] * 0.10 or b["bbox"][1] > page["height"] * 0.90:
                key = re.sub(r"\d+", "#", normalized(b["text"]))
                if len(b["text"]) < 180:
                    margin_pages[key].add(page["page"])
    body_size = sizes.most_common(1)[0][0] if sizes else 11.0
    repeats = {k for k, p in margin_pages.items() if len(p) >= max(2, min(4, math.ceil(page_count * 0.15)))}
    blocks, printed = [], []
    last_was_toc = False
    for page in pages:
        control.check()
        pb = page["blocks"]
        is_toc = is_contents_page(pb)
        # A continued contents page must consist mostly of entries, not prose.
        if last_was_toc and len(toc_lines(pb)) >= 5 and toc_share(pb) >= 0.6:
            is_toc = True
        last_was_toc = is_toc
        if is_toc:
            printed.extend(toc_lines(pb))
        if is_toc and options.contents:
            removed.append({"page": page["page"], "reason": "Contents / list page", "text": "\n".join(b["text"] for b in pb)})
            continue
        kept = []
        for b in pb:
            reason, text = "", b["text"]
            box = pymupdf.Rect(b["bbox"])
            margin = box.y1 < page["height"] * 0.10 or box.y0 > page["height"] * 0.90
            key = re.sub(r"\d+", "#", normalized(text))
            if margin and (key in repeats or re.fullmatch(r"(?:page\s*)?\d+(?:\s*(?:of|/)\s*\d+)?|[ivxlcdm]+", text, re.I)):
                reason = "Running header / footer / page number"
            elif options.tables and any((box & pymupdf.Rect(tb)).get_area() > box.get_area() * 0.5 for tb in page.get("tables", [])):
                reason = "Detected table"
            elif options.captions and re.match(r"^(?:fig(?:ure)?\.?|table|plate)\s+\d+[a-z]?[.:\s]", text, re.I) and (
                b["size"] < body_size or len(text) < 350):
                reason = "Figure / table caption"
            elif options.footnotes and box.y0 > page["height"] * 0.70 and b["size"] <= body_size * 0.83:
                reason = "Small-print footnote region"
            elif re.fullmatch(r"\S+@\S+|(?:https?://|doi\s*:).+", text, re.I):
                reason = "Contact / link metadata"
            if reason:
                removed.append({"page": page["page"], "reason": reason, "text": text})
                continue
            cleaned = clean_text(text, options.citations)
            if cleaned != text:
                removed.append({"page": page["page"], "reason": "Inline cleanup (before → after)", "text": text + "\n→ " + cleaned})
            if cleaned:
                kept.append({**b, "text": cleaned, "page": page["page"], "body_size": body_size})
        blocks.extend(order_columns(kept, page["width"]))
    if not blocks:
        detail = "\n".join(warnings[:8])
        raise ValueError("No readable narrative text remains. Check skipped pages or OCR.\n" + detail)
    boundaries, source = choose_boundaries(blocks, bookmarks, printed, options.chapter_level, warnings)
    project = {"signature": signature, "source_hash": source_hash, "version": EXTRACT_VERSION,
               "pdf_path": str(pdf_path.resolve()), "title": title, "page_count": page_count,
               "work": str(work.resolve()), "options": asdict(options), "blocks": blocks,
               "chapters": sections_from_boundaries(blocks, boundaries), "chapter_source": source,
               "warnings": list(dict.fromkeys(warnings)), "unreadable_pages": unreadable,
               "exclusions": removed}
    write_json(project_file, project)
    raw = "\n\n".join(f"=== PDF page {p['page']} ===\n" + "\n\n".join(b["raw"] for b in p["blocks"]) for p in pages)
    atomic_text(work / "raw_extracted_text.txt", raw)
    write_analysis_report(project)
    return project


def write_analysis_report(project):
    lines = [project["title"], "", "CHAPTER DETECTION: " + project["chapter_source"], "",
             "All page numbers below refer to PDF pages, starting at 1.", "",
             "WARNINGS", *(project["warnings"] or ["None detected. Preview remains advisable."]), "", "CHAPTERS"]
    for c in project["chapters"]:
        lines.append(f"{'READ' if c['include'] else 'SKIP'} | PDF {c['start_page']}-{c['end_page']} | {c['title']}")
    lines += ["", "EXCLUDED OR CLEANED TEXT (source PDF is unchanged)"]
    for entry in project["exclusions"]:
        lines += [f"\nPDF page {entry['page']} · {entry['reason']}", entry["text"]]
    atomic_text(Path(project["work"]) / "extraction_report.txt", "\n".join(lines))


def manual_boundaries(project, specification: str):
    boundaries = []
    for line in specification.splitlines():
        if not line.strip():
            continue
        m = re.fullmatch(r"\s*(\d+)\s*\|\s*(.+?)\s*", line)
        if not m:
            raise ValueError("Use one line per chapter: PDF page | Chapter title")
        page, title = int(m[1]), m[2]
        if not 1 <= page <= project["page_count"]:
            raise ValueError(f"PDF page {page} is outside this document.")
        idx, matched = heading_match(title, project["blocks"], page)
        if idx >= len(project["blocks"]):
            raise ValueError(f"No readable text at or after PDF page {page}.")
        if boundaries and idx <= boundaries[-1]["index"]:
            raise ValueError("Chapter starts must follow reading order. On the same page, use the exact heading text.")
        boundaries.append({"index": idx, "title": title, "page": page, "matched": matched})
    if not boundaries:
        raise ValueError("Enter at least one chapter.")
    project["chapters"] = sections_from_boundaries(project["blocks"], boundaries)
    project["chapter_source"] = "Manually reviewed starts"
    return project


def sentence_chunks(text: str, limit: int) -> list[str]:
    """Bounded chunks without dropping short trailing sentences or long words."""
    protected = re.sub(r"\b(?:Mr|Mrs|Ms|Dr|Prof|Fig|No|vs|etc|e\.g|i\.e)\.",
                       lambda m: m[0].replace(".", "\uE000"), text)
    sentences = re.split(r"(?<=[.!?。！？])\s+", protected)
    parts, current = [], ""
    for sentence in sentences:
        sentence = sentence.replace("\uE000", ".").strip()
        while len(sentence) > limit:
            if current:
                parts.append(current)
                current = ""
            cut = max(sentence.rfind("; ", 0, limit), sentence.rfind(", ", 0, limit), sentence.rfind(" ", 0, limit))
            cut = cut + 1 if cut >= limit // 3 else limit
            parts.append(sentence[:cut].strip())
            sentence = sentence[cut:].strip()
        if not sentence:
            continue
        candidate = (current + " " + sentence).strip()
        if len(candidate) <= limit:
            current = candidate
        else:
            if current:
                parts.append(current)
            current = sentence
    if current:
        parts.append(current)
    return parts


def narration_chunks(chapter, limit):
    chunks = []
    for para in chapter["paragraphs"]:
        pieces = sentence_chunks(para["text"], limit)
        for i, text in enumerate(pieces):
            if text.strip():
                chunks.append({"text": text, "page": para["page"], "end_page": para.get("end_page", para["page"]),
                               "edited": para.get("edited", False), "gap": 0.32 if i == len(pieces) - 1 else 0.10})
    return chunks


def ffmpeg_path():
    found = shutil.which("ffmpeg")
    if found:
        return found
    try:
        import imageio_ffmpeg
        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception as exc:
        raise RuntimeError("FFmpeg is unavailable. Relaunch normally to install the bundled FFmpeg dependency.") from exc


def run_process(args, control: Control, cwd=None, timeout=None):
    """Bounded log capture; no shell invocation; cancellation kills child process."""
    start = time.monotonic()
    with tempfile.TemporaryFile() as log:
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
        process = subprocess.Popen([str(a) for a in args], cwd=cwd, stdout=log, stderr=subprocess.STDOUT,
                                   creationflags=flags)
        try:
            while process.poll() is None:
                control.check()
                if timeout and time.monotonic() - start > timeout:
                    raise TimeoutError(f"Command timed out after {timeout} seconds.")
                time.sleep(0.15)
        except BaseException:
            process.terminate()
            try:
                process.wait(3)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
            raise
        if process.returncode:
            log.seek(0, 2)
            size = log.tell()
            log.seek(max(0, size - 4500))
            message = log.read().decode("utf-8", errors="replace")
            raise RuntimeError(f"{Path(str(args[0])).name} failed ({process.returncode}):\n{message}")


class OutputLock:
    def __init__(self, path):
        self.path, self.file = path, None

    def __enter__(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.file = self.path.open("a+b")
        if self.path.stat().st_size == 0:
            self.file.write(b"0")
            self.file.flush()
        self.file.seek(0)
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(self.file.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(self.file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            self.file.close()
            raise RuntimeError("Another build is using this book's output folder. Stop it before continuing.") from exc
        return self

    def __exit__(self, *args):
        self.file.seek(0)
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(self.file.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            fcntl.flock(self.file, fcntl.LOCK_UN)
        self.file.close()


def wav_info(path: Path):
    with wave.open(str(path), "rb") as wav:
        if (wav.getnchannels(), wav.getsampwidth(), wav.getframerate()) != (1, 2, SAMPLE_RATE):
            raise ValueError("Unexpected cached WAV format.")
        frames = wav.getnframes()
        if frames <= SAMPLE_RATE // 10:
            raise ValueError("Generated audio is empty or too short.")
        read = 0
        while True:
            block = wav.readframes(65536)
            if not block:
                break
            read += len(block) // 2
        if read != frames:
            raise ValueError("Truncated audio file.")
        return {"frames": frames, "duration": frames / SAMPLE_RATE}


def normalize_audio(raw: Path, output: Path, gap: float, speed: float, control: Control):
    filters = []
    if abs(speed - 1) > 0.001:
        filters.append(f"atempo={speed:.4f}")
    filters.append(f"apad=pad_dur={gap:.4f}")
    run_process([ffmpeg_path(), "-hide_banner", "-loglevel", "error", "-nostdin", "-y", "-i", raw,
                 "-vn", "-af", ",".join(filters), "-ac", "1", "-ar", str(SAMPLE_RATE),
                 "-c:a", "pcm_s16le", output], control, timeout=300)


def package_version(name):
    try:
        return importlib.metadata.version(name)
    except importlib.metadata.PackageNotFoundError:
        return "not-installed"


def audio_identity(opts: VoiceOptions):
    data = {"engine": opts.engine, "voice": opts.voice, "speed": opts.speed,
            "sample_rate": SAMPLE_RATE, "audio_version": AUDIO_VERSION}
    if opts.engine == "qwen":
        data.update(model=opts.model, language=opts.language, style=opts.style,
                    package=package_version("qwen-tts"), temperature=0.65,
                    top_p=0.9, repetition_penalty=1.05, max_new_tokens=2048)
    else:
        data.update(package=package_version("edge-tts"))
    return data


class SpeechEngine:
    def __init__(self, options: VoiceOptions, status):
        self.options, self.status, self.model = options, status, None

    def load(self):
        if self.options.engine == "edge":
            if importlib.util.find_spec("edge_tts") is None:
                raise RuntimeError("Edge TTS is missing. Relaunch the app without --no-bootstrap.")
            return
        if self.model is not None:
            return
        if importlib.util.find_spec("qwen_tts") is None:
            raise RuntimeError("Local Qwen is not installed yet. Click Install local Qwen, then try Preview voice.")
        import torch
        from qwen_tts import Qwen3TTSModel
        device = "cuda:0" if torch.cuda.is_available() else "cpu"
        dtype = (torch.bfloat16 if torch.cuda.is_bf16_supported() else torch.float16) if device.startswith("cuda") else torch.float32
        self.status(f"Loading Qwen on {device}. First use downloads model weights; this can take several minutes…")
        # SDPA avoids the optional FlashAttention compiler requirement on Windows.
        try:
            self.model = Qwen3TTSModel.from_pretrained(self.options.model, device_map=device,
                                                      dtype=dtype, attn_implementation="sdpa")
        except ValueError as exc:
            if "sdpa" not in str(exc).lower() and "attention" not in str(exc).lower():
                raise
            self.model = Qwen3TTSModel.from_pretrained(self.options.model, device_map=device,
                                                      dtype=dtype, attn_implementation="eager")
        speakers = [s.casefold() for s in (self.model.get_supported_speakers() or [])]
        languages = [s.casefold() for s in (self.model.get_supported_languages() or [])]
        if speakers and self.options.voice.casefold() not in speakers:
            raise ValueError(f"Voice is unsupported by this Qwen model. Choose one of: {', '.join(speakers)}")
        if languages and self.options.language.casefold() not in languages:
            raise ValueError(f"Language is unsupported by this Qwen model. Choose one of: {', '.join(languages)}")
        self.status(f"Qwen ready on {device}." + (" CPU execution may be slow; see the PyTorch GPU setup link." if device == "cpu" else ""))

    def generate(self, text: str, output: Path, control: Control):
        self.load()
        control.check()
        if self.options.engine == "edge":
            import edge_tts
            async def save():
                job = asyncio.create_task(edge_tts.Communicate(text, self.options.voice,
                    rate=f"{self.options.speed:+d}%").save(str(output)))
                start = time.monotonic()
                try:
                    while not job.done():
                        if control.stop.is_set():
                            raise Cancelled("Stopped; completed pieces are saved.")
                        if time.monotonic() - start > 150:
                            raise TimeoutError("Edge TTS request timed out.")
                        await asyncio.sleep(0.2)
                    await job
                finally:
                    if not job.done():
                        job.cancel()
                        await asyncio.gather(job, return_exceptions=True)
            try:
                asyncio.run(save())
            except Exception as exc:
                if "CERTIFICATE_VERIFY_FAILED" in str(exc):
                    raise RuntimeError("The network certificate prevented access to Edge TTS. Choose local Qwen, or have your network administrator configure the required certificate. TLS verification has not been disabled.") from exc
                raise
        else:
            import numpy as np
            import soundfile as sf
            import torch
            seed = int(digest({"text": text, "voice": self.options.voice})[:8], 16)
            torch.manual_seed(seed)
            with torch.inference_mode():
                wavs, rate = self.model.generate_custom_voice(
                    text=text, language=self.options.language, speaker=self.options.voice,
                    instruct=self.options.style, non_streaming_mode=True,
                    max_new_tokens=2048, do_sample=True, temperature=0.65,
                    top_p=0.9, repetition_penalty=1.05)
            control.check()
            audio = np.asarray(wavs[0], dtype=np.float32).reshape(-1)
            if not len(audio) or not np.isfinite(audio).all() or np.max(np.abs(audio)) < 0.00001:
                raise ValueError("Qwen returned empty, silent, or non-finite audio.")
            # 12 Hz generation capped at 2048 tokens: near-cap output may have been truncated.
            if len(audio) / rate >= 2048 / 12 - 2:
                raise ValueError("Qwen reached its generation limit. Shorten this narration paragraph before retrying.")
            sf.write(str(output), audio, rate, subtype="PCM_16", format="WAV")


def cached_piece(chunk, cache: Path, engine, identity, control: Control, status):
    key = digest({"voice": identity, "text": chunk["text"], "gap": chunk["gap"]})
    path, meta_path = cache / f"{key}.wav", cache / f"{key}.json"
    meta = read_json(meta_path, {})
    if path.exists() and meta.get("key") == key:
        try:
            info = wav_info(path)
            if info["frames"] == meta.get("frames") and meta.get("sha256") == file_digest(path):
                return path, info, True
        except (OSError, EOFError, wave.Error, ValueError):
            pass
    cache.mkdir(parents=True, exist_ok=True)
    raw = cache / f"{key}.source.{'mp3' if identity['engine'] == 'edge' else 'wav'}"
    pending = cache / f"{key}.pending.wav"
    last_error = None
    for attempt in range(3):
        control.check()
        try:
            raw.unlink(missing_ok=True)
            pending.unlink(missing_ok=True)
            engine.generate(chunk["text"], raw, control)
            speed = 1 + engine.options.speed / 100 if identity["engine"] == "qwen" else 1.0
            normalize_audio(raw, pending, chunk["gap"], speed, control)
            info = wav_info(pending)
            words = max(len(chunk["text"].split()), len(chunk["text"]) / 9)
            if info["duration"] < max(0.25, words / 8) or info["duration"] > words * 2.5 + 20:
                raise ValueError("Speech duration is implausible for this text; the piece was not accepted.")
            control.check()
            os.replace(pending, path)
            write_json(meta_path, {"key": key, **info, "sha256": file_digest(path)})
            return path, info, False
        except (Cancelled, KeyboardInterrupt):
            raise
        except Exception as exc:
            last_error = exc
            if attempt < 2:
                status(f"Speech request failed; retry {attempt + 2}/3 ({type(exc).__name__})…")
                control.wait(2 ** (attempt + 1))
        finally:
            raw.unlink(missing_ok=True)
            pending.unlink(missing_ok=True)
    atomic_text(cache.parent / "failed_narration.txt", chunk["text"])
    raise RuntimeError("This piece could not be generated. Completed audio is saved; Build / Resume retries it.\n"
                       "The problem text is in .work/failed_narration.txt.\n\n" + str(last_error))


def concat_list(paths: list[Path], destination: Path):
    lines = ["ffconcat version 1.0"]
    for path in paths:
        value = path.resolve().as_posix()
        if "\n" in value or "\r" in value:
            raise ValueError("Output folder paths cannot contain line breaks.")
        lines.append("file '" + value.replace("'", "'\\''") + "'")
    atomic_text(destination, "\n".join(lines) + "\n")


def encode_track(paths, output, title, album, number, control):
    listing = output.with_suffix(".concat.txt")
    pending = output.with_name(output.stem + ".pending.mp3")
    concat_list(paths, listing)
    try:
        run_process([ffmpeg_path(), "-hide_banner", "-loglevel", "error", "-nostdin", "-y",
            "-f", "concat", "-safe", "0", "-i", listing, "-vn", "-af", "loudnorm=I=-18:TP=-2:LRA=9",
            "-ac", "1", "-ar", str(SAMPLE_RATE), "-c:a", "libmp3lame", "-b:a", "96k",
            "-id3v2_version", "3", "-write_xing", "1", "-metadata", f"title={title}",
            "-metadata", f"album={album}", "-metadata", f"track={number}", "-metadata", "genre=Audiobook",
            pending], control)
        if not pending.exists() or pending.stat().st_size < 100:
            raise ValueError("FFmpeg did not produce a playable chapter.")
        os.replace(pending, output)
    finally:
        listing.unlink(missing_ok=True)
        pending.unlink(missing_ok=True)


def metadata_escape(text):
    return re.sub(r"([\\=;#])", r"\\\1", text).replace("\r", " ").replace("\n", " ")


def export_m4b(paths, tracks, output, title, control):
    listing, metadata = output.with_suffix(".concat.txt"), output.with_suffix(".ffmeta")
    pending = output.with_name(output.stem + ".pending.m4b")
    concat_list(paths, listing)
    lines = [";FFMETADATA1", "title=" + metadata_escape(title), "genre=Audiobook"]
    frames = 0
    for track in tracks:
        lines += ["[CHAPTER]", f"TIMEBASE=1/{SAMPLE_RATE}", f"START={frames}",
                  f"END={frames + track['frames']}", "title=" + metadata_escape(track["title"])]
        frames += track["frames"]
    atomic_text(metadata, "\n".join(lines) + "\n")
    try:
        run_process([ffmpeg_path(), "-hide_banner", "-loglevel", "error", "-nostdin", "-y",
            "-f", "concat", "-safe", "0", "-i", listing, "-f", "ffmetadata", "-i", metadata,
            "-map", "0:a:0", "-map_metadata", "1", "-map_chapters", "1",
            "-af", "loudnorm=I=-18:TP=-2:LRA=9", "-ac", "1", "-ar", str(SAMPLE_RATE),
            "-c:a", "aac", "-b:a", "96k", "-movflags", "+faststart", "-f", "ipod", pending], control)
        os.replace(pending, output)
    finally:
        listing.unlink(missing_ok=True)
        metadata.unlink(missing_ok=True)
        pending.unlink(missing_ok=True)


PLAYER_HTML = r'''<!doctype html>
<html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Audiobook Studio · Listen</title>
<style>
:root{color-scheme:light;--ink:#19332f;--muted:#62746e;--green:#156958;--paper:#f7f6f1;--line:#d8e1db}
*{box-sizing:border-box}body{margin:0;background:var(--paper);color:var(--ink);font:16px/1.55 system-ui,sans-serif}
header{padding:30px 5vw 20px;background:#e8efe8;border-bottom:1px solid var(--line)}small,.muted{color:var(--muted)}
h1{font:600 clamp(25px,3vw,40px)/1.2 Georgia,serif;margin:10px 0}h2{font-size:18px;margin:0 0 12px}
main{display:grid;grid-template-columns:minmax(240px,320px) 1fr;gap:28px;max-width:1300px;margin:auto;padding:28px 4vw}
button,input,select{font:inherit;border:1px solid var(--line);border-radius:8px;padding:9px 12px;background:#fff;color:var(--ink)}
button{cursor:pointer}button:hover{border-color:var(--green);background:#edf4ef}button:focus-visible{outline:3px solid #43a48d}
.row{display:flex;gap:8px;align-items:center;flex-wrap:wrap}.controls{position:sticky;top:0;padding:16px;background:var(--paper);border:1px solid var(--line);border-radius:12px;z-index:1}
audio{width:100%;margin:10px 0}.chapters{max-height:55vh;overflow:auto;margin-bottom:25px}
.track{display:block;width:100%;text-align:left;margin-bottom:6px}.track.active{background:var(--green);color:white}
.cue{display:block;width:100%;text-align:left;border:0;border-left:3px solid transparent;border-radius:0;background:transparent;margin:8px 0;padding:12px 16px;line-height:1.7}
.cue.playing{border-left-color:var(--green);background:#e8efe8}.cue small{display:block;font-size:12px;margin-bottom:5px}
#transcript{padding-top:12px}.notice{padding:8px 0;font-size:13px;color:var(--muted)}#search{width:100%;margin-top:12px}
#bookmarks button{display:block;margin:6px 0;font-size:14px}.primary{background:var(--green);color:white}
@media(max-width:750px){main{grid-template-columns:1fr}.chapters{max-height:220px}.controls{position:static}}
</style>
<header><small>AUDIOBOOK STUDIO · YOUR LISTENING COPY</small><h1 id="book-title"></h1><div id="book-info" class="muted"></div></header>
<main><aside><h2>Chapters & parts</h2><div id="chapters" class="chapters"></div><h2>Bookmarks</h2>
<div class="row"><button id="bookmark">Add bookmark</button><button id="export">Save position file</button><button id="import">Load position file</button></div>
<input type="file" id="position-file" accept="application/json,.json" hidden><div id="bookmarks"></div>
<p class="notice" id="storage-note">Your position is saved in this browser. Keep the folder in the same location. A position file is a portable backup.</p>
<p class="notice">Keep this page beside its MP3 files. It works locally without an account or internet connection.</p></aside>
<section><div class="controls"><h2 id="track-title">Choose a chapter</h2><audio id="audio" controls preload="metadata"></audio>
<div class="row"><button id="previous">Previous</button><button id="back">−15 seconds</button><button id="forward">+15 seconds</button><button id="next">Next</button>
<label>Speed <select id="speed"><option value="0.75">0.75</option><option value="1">1</option><option value="1.15">1.15</option><option value="1.25">1.25</option><option value="1.5">1.5</option><option value="1.75">1.75</option><option value="2">2</option></select>×</label></div>
<input id="search" placeholder="Find a phrase in this part…" aria-label="Search this part's transcript">
<div class="notice">Click a paragraph to jump to that passage. PDF page numbers refer to the original file.</div></div><div id="transcript"></div></section></main>
<script id="book-data" type="application/json">__BOOK_JSON__</script>
<script>
'use strict';
const book=JSON.parse(document.getElementById('book-data').textContent), $=id=>document.getElementById(id);
const a=$('audio'), tracks=book.tracks, key='audiobook-studio-'+book.id;
let state={bookId:book.id,index:0,time:0,speed:1,bookmarks:[]},index=0,loading=false,lastSaved=0;
try{const old=JSON.parse(localStorage.getItem(key));if(old&&old.bookId===book.id)state={...state,...old};}catch(e){$('storage-note').textContent='Browser storage is unavailable. Use Save position file before closing.';}
if(!Array.isArray(state.bookmarks))state.bookmarks=[];
const stamp=s=>{s=Math.max(0,Math.floor(Number(s)||0));return Math.floor(s/3600)+':'+String(Math.floor(s%3600/60)).padStart(2,'0')+':'+String(s%60).padStart(2,'0');};
const mediaURL=p=>p.split('/').map(encodeURIComponent).join('/');
$('book-title').textContent=book.title;$('book-info').textContent=tracks.length+' completed parts · '+book.status+' · '+stamp(tracks.reduce((s,t)=>s+t.duration,0));
function store(){if(!loading&&tracks.length){state.index=index;state.time=Number.isFinite(a.currentTime)?a.currentTime:0;state.speed=a.playbackRate;}
 try{localStorage.setItem(key,JSON.stringify(state));}catch(e){$('storage-note').textContent='Automatic saving is unavailable. Use Save position file.';}}
function showBookmarks(){$('bookmarks').replaceChildren();state.bookmarks.forEach((b,n)=>{if(!Number.isInteger(b.index)||!tracks[b.index])return;
 const row=document.createElement('div'),go=document.createElement('button'),del=document.createElement('button');
 go.textContent=(b.name||'Bookmark')+' · '+stamp(b.time);go.onclick=()=>select(b.index,b.time,true);del.textContent='Remove';del.onclick=()=>{state.bookmarks.splice(n,1);store();showBookmarks();};row.append(go,del);$('bookmarks').append(row);});}
function transcript(){const list=$('transcript');list.replaceChildren();const q=$('search').value.toLocaleLowerCase();
 tracks[index].cues.forEach(c=>{if(q&&!c.text.toLocaleLowerCase().includes(q))return;const button=document.createElement('button');button.className='cue';button.dataset.start=c.start;button.dataset.end=c.end;
 const label=document.createElement('small');label.textContent=stamp(c.start)+' · PDF '+c.page+(c.end_page!==c.page?'–'+c.end_page:'')+(c.edited?' (edited passage; chapter page range)':'');
 const text=document.createElement('span');text.textContent=c.text;button.append(label,text);button.onclick=()=>{a.currentTime=c.start;a.play().catch(()=>{});};list.append(button);});}
function select(i,when=0,play=false){if(!tracks.length)return;index=Math.max(0,Math.min(tracks.length-1,Number(i)||0));loading=true;
 $('track-title').textContent=tracks[index].title;document.querySelectorAll('.track').forEach((el,n)=>el.classList.toggle('active',n===index));
 a.onloadedmetadata=()=>{a.currentTime=Math.min(Math.max(0,Number(when)||0),Math.max(0,(a.duration||tracks[index].duration)-0.1));a.playbackRate=Number(state.speed)||1;loading=false;store();if(play)a.play().catch(()=>{});};
 a.src=mediaURL(tracks[index].file);a.load();$('search').value='';transcript();}
tracks.forEach((t,i)=>{const btn=document.createElement('button');btn.className='track';btn.textContent=t.title+' · '+stamp(t.duration);btn.onclick=()=>select(i,0,true);$('chapters').append(btn);});
$('previous').onclick=()=>select(index-1,0,true);$('next').onclick=()=>select(index+1,0,true);
$('back').onclick=()=>{a.currentTime=Math.max(0,a.currentTime-15);};$('forward').onclick=()=>{a.currentTime=Math.min(a.duration||0,a.currentTime+15);};
$('speed').value=String(state.speed);if(!$('speed').value)$('speed').value='1';$('speed').onchange=()=>{state.speed=Number($('speed').value);a.playbackRate=state.speed;store();};
$('bookmark').onclick=()=>{const name=prompt('Bookmark name',tracks[index]?.title||'Bookmark');if(name===null)return;state.bookmarks.push({name,index,time:a.currentTime||0});store();showBookmarks();};
$('export').onclick=()=>{store();const blob=new Blob([JSON.stringify(state,null,2)],{type:'application/json'});const link=document.createElement('a');link.href=URL.createObjectURL(blob);link.download='listening-position.json';link.click();setTimeout(()=>URL.revokeObjectURL(link.href),1000);};
$('import').onclick=()=>$('position-file').click();$('position-file').onchange=async e=>{try{const s=JSON.parse(await e.target.files[0].text());if(s.bookId!==book.id||!Number.isInteger(s.index)||!tracks[s.index]||!Number.isFinite(s.time))throw Error('This position belongs to a different audiobook or is invalid.');state={...state,...s};if(!Array.isArray(state.bookmarks))state.bookmarks=[];showBookmarks();select(s.index,s.time,false);}catch(err){alert(err.message);}e.target.value='';};
$('search').oninput=transcript;
a.ontimeupdate=()=>{document.querySelectorAll('.cue').forEach(el=>el.classList.toggle('playing',a.currentTime>=Number(el.dataset.start)&&a.currentTime<Number(el.dataset.end)));if(Date.now()-lastSaved>2000){store();lastSaved=Date.now();}};
a.onpause=store;a.onended=()=>{if(index+1<tracks.length)select(index+1,0,true);else store();};
a.onerror=()=>{loading=false;$('track-title').textContent='Audio could not be opened. Keep listen.html and the MP3 files in the same folder.';};
window.addEventListener('pagehide',store);document.addEventListener('keydown',e=>{if(/INPUT|SELECT|TEXTAREA/.test(e.target.tagName))return;if(e.code==='Space'){e.preventDefault();a.paused?a.play().catch(()=>{}):a.pause();}});
showBookmarks();if(tracks.length)select(state.index,state.time,false);
</script></html>'''


def write_player(folder, manifest):
    data = json.dumps(manifest, ensure_ascii=False).replace("<", "\\u003c").replace("\u2028", "\\u2028").replace("\u2029", "\\u2029")
    atomic_text(folder / "listen.html", PLAYER_HTML.replace("__BOOK_JSON__", data))


def write_exports(folder, manifest):
    write_json(folder / "audiobook.json", manifest)
    write_player(folder, manifest)
    playlist = ["#EXTM3U"]
    for track in manifest["tracks"]:
        playlist += [f"#EXTINF:{track['duration']:.3f},{track['title']}", track["file"]]
    atomic_text(folder / "playlist.m3u8", "\n".join(playlist) + "\n")


def build_audiobook(project, opts: VoiceOptions, control: Control, status=lambda s: None,
                    progress=lambda v: None, engine=None):
    if project.get("unreadable_pages"):
        raise ValueError("Some PDF pages need OCR. Re-analyze after installing Tesseract, or enter those pages in Skip PDF pages.\n"
                         "Unresolved PDF pages: " + ", ".join(map(str, project["unreadable_pages"])))
    selected = [c for c in project["chapters"] if c["include"]]
    if not selected or not any(p["text"].strip() for c in selected for p in c["paragraphs"]):
        raise ValueError("Select at least one nonempty chapter.")
    work = Path(project["work"])
    cache = work / ".work" / "speech"
    limit = 550 if opts.engine == "qwen" else 1100
    identity = audio_identity(opts)
    book_id = digest({"source": project["source_hash"], "chapters": selected, "voice": identity,
                      "minutes": opts.max_minutes, "app": APP_VERSION})
    folder = work / f"Audio-{opts.engine}-{book_id[:8]}"
    folder.mkdir(parents=True, exist_ok=True)
    manifest = {"id": book_id, "title": project["title"], "source_pdf": Path(project["pdf_path"]).name,
                "voice": identity, "status": "Building", "tracks": [], "app_version": APP_VERSION}
    prepared = [(c, narration_chunks(c, limit)) for c in selected]
    total = sum(len(chunks) for c, chunks in prepared)
    if not total:
        raise ValueError("No narration remains.")
    engine = engine or SpeechEngine(opts, status)
    completed, reused, all_paths = 0, 0, []
    with OutputLock(work / ".work" / "build.lock"):
        write_exports(folder, manifest)
        if not (work / "extraction_report.txt").exists():
            write_analysis_report(project)
        shutil.copyfile(work / "extraction_report.txt", folder / "extraction_report.txt")
        atomic_text(folder / "excluded_sections.txt", "\n".join(c["title"] for c in project["chapters"] if not c["include"]))
        try:
            for chapter_index, (chapter, chunks) in enumerate(prepared, 1):
                group, frames, part = [], 0, 1
                def finish_group():
                    nonlocal group, frames, part
                    if not group:
                        return
                    control.check()
                    suffix = f" · Part {part:02d}" if opts.max_minutes else ""
                    title = chapter["title"] + suffix
                    filename = f"{chapter_index:03d}-{part:02d} {slug(chapter['title'], 54)}.mp3"
                    output = folder / filename
                    status(f"Saving {title}…")
                    paths = [g["path"] for g in group]
                    encode_key = digest({"parts": [p.stem for p in paths], "title": title,
                                         "album": project["title"], "track": len(manifest["tracks"]) + 1,
                                         "encoder": "mp3-96k-loudnorm-18-v1"})
                    stamp_file = cache / f"track-{encode_key}.json"
                    stamp = read_json(stamp_file, {})
                    if not (output.exists() and stamp.get("key") == encode_key and
                            stamp.get("sha256") == file_digest(output)):
                        encode_track(paths, output, title, project["title"], len(manifest["tracks"]) + 1, control)
                        write_json(stamp_file, {"key": encode_key, "sha256": file_digest(output)})
                    cues, elapsed = [], 0
                    for g in group:
                        cues.append({"start": elapsed / SAMPLE_RATE, "end": (elapsed + g["frames"]) / SAMPLE_RATE,
                                     **{k: g["chunk"][k] for k in ("text", "page", "end_page", "edited")}})
                        elapsed += g["frames"]
                    text_file = output.with_suffix(".txt")
                    atomic_text(text_file, "\n\n".join(f"[PDF {c['page']}{'-' + str(c['end_page']) if c['end_page'] != c['page'] else ''}]\n{c['text']}" for c in cues))
                    track = {"title": title, "chapter": chapter["title"], "file": filename,
                             "duration": frames / SAMPLE_RATE, "frames": frames, "cues": cues,
                             "transcript": text_file.name}
                    manifest["tracks"].append(track)
                    all_paths.extend(paths)
                    write_exports(folder, manifest)
                    group, frames, part = [], 0, part + 1
                for chunk in chunks:
                    control.check()
                    status(f"{chapter_index}/{len(prepared)} · {chapter['title']} · speech piece {completed + 1}/{total}")
                    path, info, was_reused = cached_piece(chunk, cache, engine, identity, control, status)
                    if opts.max_minutes and group and frames + info["frames"] > opts.max_minutes * 60 * SAMPLE_RATE:
                        finish_group()
                    group.append({"path": path, "frames": info["frames"], "chunk": chunk})
                    frames += info["frames"]
                    completed += 1
                    reused += int(was_reused)
                    progress(completed / total * 94)
                    if opts.engine == "edge" and not was_reused:
                        control.wait(0.35)
                finish_group()
            if opts.m4b:
                control.check()
                status("Creating chapter-marked M4B…")
                target = folder / (slug(project["title"], 70) + ".m4b")
                export_m4b(all_paths, manifest["tracks"], target, project["title"], control)
                manifest["m4b"] = target.name
            manifest.update(status="Complete", speech_pieces=completed, reused_pieces=reused)
            write_exports(folder, manifest)
            progress(100)
            status(f"Finished · {len(manifest['tracks'])} parts · {reused} speech pieces reused.")
            return folder
        except BaseException as exc:
            manifest["status"] = "Stopped — resume in Audiobook Studio" if isinstance(exc, Cancelled) else "Incomplete — resume in Audiobook Studio"
            write_exports(folder, manifest)
            raise


def preview_voice(project, opts, control, status, engine=None):
    selected = next((c for c in project["chapters"] if c["include"] and c["paragraphs"]), None)
    sample = "This is a short narration preview. A good audiobook makes it easy to follow an argument, pause, and return to the same passage."
    if selected:
        sample = " ".join(p["text"] for p in selected["paragraphs"][:3])
    sample = sentence_chunks(sample, 350)[0]
    cache = Path(project["work"]) / ".work" / "speech"
    engine = engine or SpeechEngine(opts, status)
    chunk = {"text": sample, "gap": 0.32}
    path, info, reused = cached_piece(chunk, cache, engine, audio_identity(opts), control, status)
    output = Path(project["work"]) / "voice_preview.wav"
    shutil.copyfile(path, output)
    return output


def install_qwen(control, status):
    status("Installing local Qwen in the app's Python environment. This is a large first-time download…")
    # Detect the driver's supported CUDA version; never change drivers or global PATH.
    index = "https://download.pytorch.org/whl/cpu"
    smi = shutil.which("nvidia-smi")
    if smi:
        try:
            result = subprocess.run([smi], capture_output=True, text=True, timeout=15)
            match = re.search(r"CUDA Version:\s*(\d+)\.(\d+)", result.stdout)
            if match:
                version = tuple(map(int, match.groups()))
                if version >= (12, 8):
                    index = "https://download.pytorch.org/whl/cu128"
                elif version >= (12, 6):
                    index = "https://download.pytorch.org/whl/cu126"
                elif version >= (11, 8):
                    index = "https://download.pytorch.org/whl/cu118"
        except (OSError, subprocess.TimeoutExpired):
            pass
    if sys.platform == "darwin":
        torch_command = [sys.executable, "-m", "pip", "install", "torch==2.7.1", "torchaudio==2.7.1"]
    else:
        torch_command = [sys.executable, "-m", "pip", "install", "torch==2.7.1", "torchaudio==2.7.1", "--index-url", index]
    status("Installing PyTorch 2.7.1 / " + index.rsplit("/", 1)[-1] + ". Download progress is recorded by pip; please allow time.")
    run_process(torch_command, control)
    status("Installing Qwen3-TTS and its dependencies…")
    run_process([sys.executable, "-m", "pip", "install", "qwen-tts==0.1.1"], control)
    importlib.invalidate_caches()
    status("Qwen is installed. Model weights download the first time you preview or build.")


def open_local(path: Path):
    if path.is_dir() and os.name == "nt":
        os.startfile(str(path))
    elif path.suffix.lower() in (".wav", ".mp3", ".m4b") and os.name == "nt":
        os.startfile(str(path))
    else:
        webbrowser.open(path.resolve().as_uri())


class AudiobookApp:
    """All Tk reads/writes occur on the main thread; workers communicate via Queue."""
    def __init__(self, root):
        import tkinter as tk
        from tkinter import ttk
        self.tk, self.ttk, self.root = tk, ttk, root
        self.project, self.current_index, self.last_folder = None, None, None
        self.events, self.control = queue.Queue(), Control()
        self.busy, self.worker = False, None
        self.engine_cache = None
        self.mutables = []
        self.settings_file = Path(__file__).resolve().with_name("AudiobookStudio.settings.json")
        saved = read_json(self.settings_file, {})
        root.title("Audiobook Studio")
        width, height = min(1180, root.winfo_screenwidth() - 80), min(900, root.winfo_screenheight() - 80)
        root.geometry(f"{width}x{height}")
        root.minsize(850, 650)
        style = ttk.Style()
        if "clam" in style.theme_names():
            style.theme_use("clam")
        style.configure("TButton", padding=(10, 7))
        style.configure("Treeview", rowheight=28)
        style.configure("Accent.TButton", background="#196b58", foreground="white")
        outer = ttk.Frame(root, padding=16)
        outer.pack(fill="both", expand=True)
        ttk.Label(outer, text="Audiobook Studio", font=("Segoe UI", 23, "bold")).pack(anchor="w")
        ttk.Label(outer, text="1  Choose a PDF     2  Review chapters and narration     3  Build, listen, and resume", foreground="#536a60").pack(anchor="w", pady=(2, 12))
        self.pdf = tk.StringVar(value=saved.get("pdf", ""))
        self.output = tk.StringVar(value=saved.get("output", str(Path.home() / "Documents" / "Audiobooks")))
        files = ttk.Frame(outer)
        files.pack(fill="x")
        files.columnconfigure(1, weight=1)
        for row, (label, var, action) in enumerate([("PDF", self.pdf, self.pick_pdf), ("Save to", self.output, self.pick_output)]):
            ttk.Label(files, text=label, width=9).grid(row=row, column=0, sticky="w", pady=3)
            entry = ttk.Entry(files, textvariable=var)
            entry.grid(row=row, column=1, sticky="ew", padx=5, pady=3)
            button = ttk.Button(files, text="Browse", command=action)
            button.grid(row=row, column=2, padx=(5, 0))
            self.mutables += [entry, button]
        options = ttk.LabelFrame(outer, text="Text preparation", padding=8)
        options.pack(fill="x", pady=(10, 7))
        self.clean_vars = {}
        for i, (key, label) in enumerate([("citations", "Remove citations"), ("contents", "Skip contents"),
            ("tables", "Skip detected tables"), ("captions", "Skip captions"), ("footnotes", "Skip small footnotes")]):
            var = tk.BooleanVar(value=saved.get(key, True)); self.clean_vars[key] = var
            cb = ttk.Checkbutton(options, text=label, variable=var)
            cb.grid(row=0, column=i, sticky="w", padx=5)
            self.mutables.append(cb)
        self.skips, self.depth, self.ocr = tk.StringVar(value=saved.get("skips", "")), tk.StringVar(value=saved.get("depth", "Auto")), tk.StringVar(value=saved.get("ocr", "eng"))
        extra = ttk.Frame(options); extra.grid(row=1, column=0, columnspan=5, sticky="ew", pady=(6, 0))
        for label, var, size in [("Skip PDF pages", self.skips, 18), ("OCR language", self.ocr, 8)]:
            ttk.Label(extra, text=label).pack(side="left", padx=(5, 4))
            entry = ttk.Entry(extra, textvariable=var, width=size); entry.pack(side="left"); self.mutables.append(entry)
        ttk.Label(extra, text="Bookmark depth").pack(side="left", padx=(16, 4))
        combo = ttk.Combobox(extra, textvariable=self.depth, values=["Auto", "1", "2", "3"], state="readonly", width=7)
        combo.pack(side="left"); self.mutables.append(combo)
        for label, action in [("Analyze", self.analyze), ("Re-analyze", lambda: self.analyze(True))]:
            b = ttk.Button(extra, text=label, command=action); b.pack(side="right", padx=3); self.mutables.append(b)
        voices = ttk.LabelFrame(outer, text="Narration", padding=8); voices.pack(fill="x", pady=(0, 8))
        voice_row = ttk.Frame(voices); voice_row.pack(fill="x")
        self.engine_var = tk.StringVar(value=saved.get("engine", "Edge · online"))
        self.voice_var = tk.StringVar()
        self.language = tk.StringVar(value=saved.get("language", "English"))
        self.speed = tk.StringVar(value=str(saved.get("speed", -5)))
        self.minutes = tk.StringVar(value=str(saved.get("minutes", 15)))
        self.make_m4b = tk.BooleanVar(value=saved.get("m4b", False))
        self.voice_style = tk.StringVar(value=saved.get("style", DEFAULT_STYLE))
        engine_box = ttk.Combobox(voice_row, textvariable=self.engine_var, values=["Edge · online", "Qwen3 · local"], state="readonly", width=17)
        engine_box.pack(side="left"); engine_box.bind("<<ComboboxSelected>>", self.change_engine)
        self.voice_box = ttk.Combobox(voice_row, textvariable=self.voice_var, state="readonly", width=30)
        self.voice_box.pack(side="left", padx=7)
        lang = ttk.Combobox(voice_row, textvariable=self.language, values=QWEN_LANGUAGES, state="readonly", width=10)
        lang.pack(side="left")
        ttk.Label(voice_row, text="Speed %").pack(side="left", padx=(12, 4))
        speed = ttk.Spinbox(voice_row, from_=-40, to=40, textvariable=self.speed, width=5); speed.pack(side="left")
        self.mutables += [engine_box, self.voice_box, lang, speed]
        detail = ttk.Frame(voices); detail.pack(fill="x", pady=(7, 0))
        ttk.Label(detail, text="Max minutes per MP3 (0 = whole chapter)").pack(side="left")
        minutes = ttk.Spinbox(detail, from_=0, to=120, textvariable=self.minutes, width=5); minutes.pack(side="left", padx=5)
        m4b = ttk.Checkbutton(detail, text="Also create M4B with chapter markers", variable=self.make_m4b); m4b.pack(side="left", padx=7)
        install = ttk.Button(detail, text="Install local Qwen", command=self.setup_qwen); install.pack(side="right")
        gpu_help = ttk.Button(detail, text="GPU setup", command=lambda: webbrowser.open("https://pytorch.org/get-started/locally/"))
        gpu_help.pack(side="right", padx=4)
        self.mutables += [minutes, m4b, install, gpu_help]
        self.engine_note = ttk.Label(voices, foreground="#536a60", wraplength=1000)
        self.engine_note.pack(anchor="w", pady=(6, 0))
        style_row = ttk.Frame(voices); style_row.pack(fill="x", pady=(6, 0))
        ttk.Label(style_row, text="Qwen voice style").pack(side="left", padx=(0, 8))
        entry = ttk.Entry(style_row, textvariable=self.voice_style); entry.pack(side="left", fill="x", expand=True); self.mutables.append(entry)
        self.change_engine()
        if saved.get("voice") in self.voice_box["values"]:
            self.voice_var.set(saved["voice"])
        middle = ttk.Panedwindow(outer, orient="horizontal"); middle.pack(fill="both", expand=True, pady=6)
        chapter_frame = ttk.Frame(middle); middle.add(chapter_frame, weight=2)
        self.tree = ttk.Treeview(chapter_frame, columns=("read", "title", "pages"), show="headings", selectmode="browse")
        for key, label, size in [("read", "Read", 45), ("title", "Chapter / section", 260), ("pages", "PDF pages", 75)]:
            self.tree.heading(key, text=label); self.tree.column(key, width=size, minwidth=40, stretch=key == "title")
        scrollbar = ttk.Scrollbar(chapter_frame, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=scrollbar.set); scrollbar.pack(side="right", fill="y")
        self.tree.pack(fill="both", expand=True)
        self.tree.bind("<<TreeviewSelect>>", self.select_chapter)
        self.tree.bind("<Double-1>", lambda e: self.toggle_chapter())
        chapter_buttons = ttk.Frame(chapter_frame); chapter_buttons.pack(fill="x", pady=5)
        for label, action in [("Read / skip", self.toggle_chapter), ("Rename", self.rename_chapter), ("Edit chapter starts", self.edit_starts)]:
            b = ttk.Button(chapter_buttons, text=label, command=action); b.pack(side="left", padx=(0, 4)); self.mutables.append(b)
        tabs = ttk.Notebook(middle); middle.add(tabs, weight=3)
        edit_tab, log_tab = ttk.Frame(tabs), ttk.Frame(tabs)
        tabs.add(edit_tab, text="Narration preview / edit"); tabs.add(log_tab, text="Warnings / activity")
        self.editor = tk.Text(edit_tab, wrap="word", undo=True, font=("Segoe UI", 11), padx=12, pady=10)
        es = ttk.Scrollbar(edit_tab, command=self.editor.yview); es.pack(side="right", fill="y"); self.editor.configure(yscrollcommand=es.set); self.editor.pack(fill="both", expand=True)
        ttk.Label(edit_tab, text="Edits are saved when you switch chapters, preview, or build.", foreground="#536a60").pack(anchor="w", padx=8, pady=4)
        self.log = tk.Text(log_tab, wrap="word", font=("Consolas", 10), state="disabled", padx=10, pady=8)
        self.log.pack(fill="both", expand=True)
        footer = ttk.Frame(outer); footer.pack(fill="x", pady=(6, 3))
        for label, action, accent in [("Preview voice", self.preview, False), ("Build / Resume", self.build, True),
                                      ("Listen", self.listen, False), ("Open output", self.open_output, False)]:
            b = ttk.Button(footer, text=label, command=action, style="Accent.TButton" if accent else "TButton")
            b.pack(side="left", padx=(0, 7)); self.mutables.append(b)
        self.pause_button = ttk.Button(footer, text="Pause after piece", command=self.pause_job, state="disabled")
        self.pause_button.pack(side="right", padx=4)
        self.stop_button = ttk.Button(footer, text="Stop after piece", command=lambda: self.control.stop.set(), state="disabled")
        self.stop_button.pack(side="right")
        self.progress = ttk.Progressbar(outer, maximum=100); self.progress.pack(fill="x", pady=5)
        self.status = tk.StringVar(value="Choose a PDF, then Analyze. Chapters and their text can be reviewed before narration.")
        ttk.Label(outer, textvariable=self.status, wraplength=1050).pack(anchor="w")
        root.after(100, self.poll)
        root.protocol("WM_DELETE_WINDOW", self.close)

    def change_engine(self, event=None):
        qwen = self.engine_var.get().startswith("Qwen")
        choices = QWEN_VOICES if qwen else EDGE_VOICES
        self.voice_box.configure(values=list(choices))
        self.voice_var.set(next(iter(choices)))
        self.engine_note.configure(text=("Qwen runs locally. First use downloads model weights. The selected language applies to Qwen; English voices are the default."
            if qwen else "Edge is online: narration text is sent to Microsoft's speech service. English voices are listed; no API key is required."))

    def pick_pdf(self):
        from tkinter import filedialog
        selected = filedialog.askopenfilename(filetypes=[("PDF documents", "*.pdf")])
        if selected:
            self.pdf.set(selected)

    def pick_output(self):
        from tkinter import filedialog
        selected = filedialog.askdirectory()
        if selected:
            self.output.set(selected)

    def extract_options(self):
        return ExtractOptions(**{k: v.get() for k, v in self.clean_vars.items()}, skip_pages=self.skips.get(),
            ocr_language=self.ocr.get().strip() or "eng", chapter_level=0 if self.depth.get() == "Auto" else int(self.depth.get()))

    def voice_options(self):
        qwen = self.engine_var.get().startswith("Qwen")
        speed, minutes = int(self.speed.get()), int(self.minutes.get())
        if not -40 <= speed <= 40 or not 0 <= minutes <= 120:
            raise ValueError("Speed must be between -40 and 40; max minutes must be between 0 and 120.")
        return VoiceOptions(engine="qwen" if qwen else "edge", voice=(QWEN_VOICES if qwen else EDGE_VOICES)[self.voice_var.get()],
            language=self.language.get(), speed=speed, style=self.voice_style.get(), max_minutes=minutes, m4b=self.make_m4b.get())

    def save_settings(self):
        data = {"pdf": self.pdf.get(), "output": self.output.get(), "engine": self.engine_var.get(), "voice": self.voice_var.get(),
                "speed": self.speed.get(), "minutes": self.minutes.get(), "language": self.language.get(), "style": self.voice_style.get(),
                "m4b": self.make_m4b.get(), "skips": self.skips.get(), "depth": self.depth.get(), "ocr": self.ocr.get(),
                **{k: v.get() for k, v in self.clean_vars.items()}}
        try:
            write_json(self.settings_file, data)
        except OSError:
            pass  # Projects and rendered outputs still have their own saved state.

    def commit_editor(self):
        if self.current_index is None or self.project is None:
            return
        chapter = self.project["chapters"][self.current_index]
        value = self.editor.get("1.0", "end-1c").strip()
        original = "\n\n".join(p["text"] for p in chapter["paragraphs"]).strip()
        if value != original:
            chapter["paragraphs"] = [{"text": p.strip(), "page": chapter["start_page"], "end_page": chapter["end_page"], "edited": True}
                                     for p in re.split(r"\n\s*\n", value) if p.strip()]
        self.save_project()

    def save_project(self):
        if self.project:
            write_json(Path(self.project["work"]) / "project.json", self.project)
            write_analysis_report(self.project)

    def refresh_tree(self):
        self.current_index = None
        self.editor.delete("1.0", "end")
        self.tree.delete(*self.tree.get_children())
        for i, c in enumerate(self.project["chapters"]):
            self.tree.insert("", "end", iid=str(i), values=("Yes" if c["include"] else "Skip", c["title"], f"{c['start_page']}–{c['end_page']}"))
        if self.project["chapters"]:
            self.tree.selection_set("0")

    def select_chapter(self, event=None):
        if self.busy or not self.tree.selection() or not self.project:
            return
        self.commit_editor()
        self.current_index = int(self.tree.selection()[0])
        self.editor.delete("1.0", "end")
        self.editor.insert("1.0", "\n\n".join(p["text"] for p in self.project["chapters"][self.current_index]["paragraphs"]))
        self.editor.edit_reset()

    def toggle_chapter(self):
        if self.busy or self.current_index is None:
            return
        self.commit_editor(); c = self.project["chapters"][self.current_index]; c["include"] = not c["include"]
        self.tree.set(str(self.current_index), "read", "Yes" if c["include"] else "Skip"); self.save_project()

    def rename_chapter(self):
        from tkinter import simpledialog
        if self.current_index is None or self.busy:
            return
        self.commit_editor(); c = self.project["chapters"][self.current_index]
        title = simpledialog.askstring("Chapter name", "Name for this chapter:", initialvalue=c["title"], parent=self.root)
        if title and title.strip():
            c["title"] = title.strip(); self.tree.set(str(self.current_index), "title", c["title"]); self.save_project()

    def edit_starts(self):
        from tkinter import messagebox
        if not self.project or self.busy:
            return
        self.commit_editor()
        dialog = self.tk.Toplevel(self.root); dialog.title("Edit chapter starts"); dialog.geometry("700x480"); dialog.transient(self.root); dialog.grab_set()
        self.ttk.Label(dialog, text="One start per line: PDF page | Exact heading title\nPDF pages count from 1, including the cover. Rebuilding starts resets narration edits.\nStarts on the same page need distinct headings that match the PDF.", wraplength=650).pack(padx=14, pady=12, anchor="w")
        edit = self.tk.Text(dialog, wrap="word", font=("Consolas", 11)); edit.pack(fill="both", expand=True, padx=14)
        edit.insert("1.0", "\n".join(f"{c['start_page']} | {c['title']}" for c in self.project["chapters"]))
        def apply():
            try:
                manual_boundaries(self.project, edit.get("1.0", "end")); self.save_project(); self.refresh_tree(); dialog.destroy()
            except Exception as exc:
                messagebox.showerror("Check chapter starts", str(exc), parent=dialog)
        self.ttk.Button(dialog, text="Apply chapter starts", command=apply).pack(pady=12)

    def emit(self, message):
        self.events.put(("status", message))

    def engine_for(self, opts):
        key = digest(audio_identity(opts))
        if not self.engine_cache or self.engine_cache[0] != key:
            self.engine_cache = (key, SpeechEngine(opts, self.emit))
        return self.engine_cache[1]

    def start_job(self, function, kind):
        if self.busy:
            return
        self.save_settings()
        self.busy = True; self.control = Control()
        self.old_states = [(w, str(w.cget("state"))) for w in self.mutables]
        for w, state in self.old_states:
            w.configure(state="disabled")
        self.editor.configure(state="disabled")
        self.tree.configure(selectmode="none")
        self.stop_button.configure(state="normal")
        self.pause_button.configure(state="normal" if kind == "build" else "disabled", text="Pause after piece")
        self.progress.configure(value=0, mode="indeterminate" if kind in ("analyze", "install", "preview") else "determinate")
        if kind != "build":
            self.progress.start(12)
        def work():
            try:
                value = function()
                self.events.put(("done", (kind, value)))
            except Cancelled as exc:
                self.events.put(("cancelled", str(exc)))
            except Exception as exc:
                self.events.put(("error", (str(exc), traceback.format_exc())))
        self.worker = threading.Thread(target=work, daemon=True)
        self.worker.start()

    def ready(self):
        self.busy = False
        self.progress.stop(); self.progress.configure(mode="determinate")
        for w, state in self.old_states:
            w.configure(state=state)
        self.editor.configure(state="normal")
        self.tree.configure(selectmode="browse")
        self.stop_button.configure(state="disabled"); self.pause_button.configure(state="disabled")

    def poll(self):
        from tkinter import messagebox
        try:
            while True:
                event, value = self.events.get_nowait()
                if event == "status":
                    self.status.set(value)
                    self.log.configure(state="normal"); self.log.insert("end", value + "\n"); self.log.see("end")
                    if int(self.log.index("end-1c").split(".")[0]) > 700:
                        self.log.delete("1.0", "150.0")
                    self.log.configure(state="disabled")
                elif event == "progress":
                    self.progress["value"] = value
                elif event == "done":
                    self.ready(); kind, result = value
                    if kind == "analyze":
                        self.project = result; self.refresh_tree()
                        existing = sorted(Path(result["work"]).glob("Audio-*/listen.html"), key=lambda p: p.stat().st_mtime)
                        self.last_folder = existing[-1].parent if existing else None
                        self.emit(f"{len(result['chapters'])} sections · {result['chapter_source']}. Review Read / Skip and the narration text.")
                        for warning in result["warnings"]:
                            self.emit("Check: " + warning)
                        if result["unreadable_pages"]:
                            messagebox.showwarning("Pages need OCR", "Audio is blocked until these PDF pages are OCR-readable or explicitly skipped:\n" + ", ".join(map(str, result["unreadable_pages"])), parent=self.root)
                    elif kind == "build":
                        self.last_folder = result
                        messagebox.showinfo("Audiobook ready", f"Chapter MP3s and the listening page are ready.\n\n{result}\n\nClick Listen to open the player.", parent=self.root)
                    elif kind == "preview":
                        self.emit("Voice preview saved. Listen to it before a long conversion.")
                        open_local(result)
                    elif kind == "install":
                        messagebox.showinfo("Qwen installed", "Select Qwen3 · local, then Preview voice. The first preview downloads the model.\n\nNo API key is needed.", parent=self.root)
                elif event == "cancelled":
                    self.ready(); self.emit(value)
                elif event == "error":
                    self.ready(); message, detail = value
                    self.emit(message)
                    if self.project:
                        atomic_text(Path(self.project["work"]) / "last_error.txt", detail)
                    messagebox.showerror("Could not complete this step", message, parent=self.root)
        except queue.Empty:
            pass
        self.root.after(100, self.poll)

    def analyze(self, fresh=False):
        from tkinter import messagebox
        if self.busy:
            return
        try:
            self.commit_editor()
            path = Path(self.pdf.get()).expanduser()
            if not path.is_file() or path.suffix.lower() != ".pdf":
                raise ValueError("Choose an existing PDF first.")
            if not self.output.get().strip():
                raise ValueError("Choose an output folder.")
            if fresh and self.project and not messagebox.askyesno("Re-analyze PDF", "This resets manual chapter/text edits for this document. Continue?", parent=self.root):
                return
            destination, options = Path(self.output.get()).expanduser(), self.extract_options()
            self.start_job(lambda: analyze_pdf(path, destination, options, self.control, self.emit, fresh), "analyze")
        except Exception as exc:
            messagebox.showerror("Check input", str(exc), parent=self.root)

    def validate_project(self):
        if not self.project:
            raise ValueError("Click Analyze first, then review the chapter list.")
        if Path(self.pdf.get()).expanduser().resolve() != Path(self.project["pdf_path"]).resolve():
            raise ValueError("The selected PDF changed. Click Analyze before building.")
        if asdict(self.extract_options()) != self.project["options"]:
            raise ValueError("Text preparation settings changed. Click Analyze to apply them.")
        expected = Path(self.output.get()).expanduser().resolve()
        if Path(self.project["work"]).parent != expected:
            raise ValueError("The output folder changed. Click Analyze to prepare that location.")
        self.commit_editor()

    def preview(self):
        from tkinter import messagebox
        try:
            self.validate_project(); opts = self.voice_options(); project = copy.deepcopy(self.project)
            self.start_job(lambda: preview_voice(project, opts, self.control, self.emit, self.engine_for(opts)), "preview")
        except Exception as exc:
            messagebox.showerror("Check preview", str(exc), parent=self.root)

    def build(self):
        from tkinter import messagebox
        try:
            self.validate_project(); opts = self.voice_options(); project = copy.deepcopy(self.project)
            def work():
                if file_digest(Path(project["pdf_path"])) != project["source_hash"]:
                    raise ValueError("The PDF changed on disk. Click Re-analyze before building.")
                return build_audiobook(project, opts, self.control, self.emit,
                    lambda p: self.events.put(("progress", p)), self.engine_for(opts))
            self.start_job(work, "build")
        except Exception as exc:
            messagebox.showerror("Check build", str(exc), parent=self.root)

    def setup_qwen(self):
        from tkinter import messagebox
        if messagebox.askyesno("Install local Qwen", "Download PyTorch and Qwen3-TTS into this app's Python environment?\n\nThis needs several GB and an internet connection. Model weights download on first use. Your PDF is not uploaded by Qwen.", parent=self.root):
            self.start_job(lambda: install_qwen(self.control, self.emit), "install")

    def pause_job(self):
        if self.control.pause.is_set():
            self.control.pause.clear(); self.pause_button.configure(text="Pause after piece")
            self.emit("Resuming…")
        else:
            self.control.pause.set(); self.pause_button.configure(text="Resume")
            self.emit("Pause requested. An active speech request may finish first.")

    def listen(self):
        from tkinter import messagebox
        if self.last_folder and (self.last_folder / "listen.html").exists():
            open_local(self.last_folder / "listen.html")
        else:
            messagebox.showinfo("No audiobook yet", "Build an audiobook first. Finished parts are also available in the output folder.", parent=self.root)

    def open_output(self):
        path = Path(self.project["work"]) if self.project else Path(self.output.get()).expanduser()
        path.mkdir(parents=True, exist_ok=True); open_local(path)

    def close(self):
        from tkinter import messagebox
        if self.busy:
            if not messagebox.askyesno("Close during conversion?", "Completed speech pieces are saved. The current unfinished piece may need to be repeated. Close now?", parent=self.root):
                return
            self.control.stop.set()
            if self.worker and self.worker.is_alive():
                self.status.set("Stopping after the current piece…")
                self.root.update_idletasks()
                self.worker.join(timeout=20)
        else:
            self.commit_editor(); self.save_settings()
        self.root.destroy()


def bootstrap():
    """Create a dedicated app runtime, then launch this same single-file program."""
    if "--app" in sys.argv or "--no-bootstrap" in sys.argv:
        return
    runtime = Path(__file__).resolve().parent / "AudiobookRuntime"
    python = runtime / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    stamp = runtime / "audiobook-base-installed.json"
    if not python.exists():
        print("First launch: creating an isolated AudiobookRuntime folder. Your other Python environments stay unchanged.", flush=True)
        venv.EnvBuilder(with_pip=True).create(runtime)
    if read_json(stamp, {}).get("packages") != BASE_PACKAGES:
        print("Installing PDF, speech and FFmpeg tools. Keep this terminal open…", flush=True)
        subprocess.check_call([str(python), "-m", "pip", "install", "--upgrade", "pip"])
        subprocess.check_call([str(python), "-m", "pip", "install", *BASE_PACKAGES])
        write_json(stamp, {"packages": BASE_PACKAGES})
    args = [str(python), str(Path(__file__).resolve()), "--app", *sys.argv[1:]]
    raise SystemExit(subprocess.call(args))


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--app", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--no-bootstrap", action="store_true", help="Use an already prepared Python environment.")
    parser.add_argument("--analyze", type=Path, help="Extract and plan a PDF without opening the GUI or generating speech.")
    parser.add_argument("--output", type=Path, default=Path.cwd() / "Audiobooks")
    parser.add_argument("--fresh", action="store_true", help="Re-extract instead of loading saved edits.")
    args = parser.parse_args()
    if not (3, 10) <= sys.version_info[:2] <= (3, 13):
        raise RuntimeError("Use Python 3.10–3.13. Python 3.12 is recommended for the local Qwen environment.")
    bootstrap()
    if args.analyze:
        project = analyze_pdf(args.analyze.resolve(), args.output.resolve(), ExtractOptions(), Control(), print, args.fresh)
        print(json.dumps({"work": project["work"], "chapters": [c["title"] for c in project["chapters"]],
                          "warnings": project["warnings"]}, ensure_ascii=False, indent=2))
        return
    import tkinter as tk
    root = tk.Tk()
    AudiobookApp(root)
    root.mainloop()


if __name__ == "__main__":
    try:
        if hasattr(sys.stdout, "reconfigure"):
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        main()
    except Exception as exc:
        traceback.print_exc()
        try:
            import tkinter as tk
            from tkinter import messagebox
            error_root = tk.Tk(); error_root.withdraw()
            messagebox.showerror("Audiobook Studio", str(exc) + "\n\nPython 3.12 is recommended. If this was an installation failure, fix the connection and run the same file again.")
            error_root.destroy()
        except Exception:
            pass
        raise SystemExit(1)
