import asyncio
import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import unicodedata
from pathlib import Path
from tkinter import filedialog, messagebox, ttk
import tkinter as tk

import edge_tts
import fitz


VOICES = {
    "Ava - natural US female": "en-US-AvaMultilingualNeural",
    "Emma - natural US female": "en-US-EmmaMultilingualNeural",
    "Andrew - natural US male": "en-US-AndrewMultilingualNeural",
    "Brian - natural US male": "en-US-BrianMultilingualNeural",
    "Jenny - natural US female": "en-US-JennyNeural",
    "Aria - expressive US female": "en-US-AriaNeural",
    "Guy - warm US male": "en-US-GuyNeural",
    "Steffan - calm US male": "en-US-SteffanNeural",
    "Sonia - clear British female": "en-GB-SoniaNeural",
    "Ryan - clear British male": "en-GB-RyanNeural",
}

DEFAULT_VOICE = "Ava - natural US female"
MAX_CHARS_PER_CHUNK = 1400
CHECKPOINT_NAME = "audiobook_checkpoint.json"
TEXT_CACHE_NAME = "extracted_text_cache.json"
MIN_AUDIO_SIZE = 1000
PAUSE_BETWEEN_CHUNKS_SECONDS = 0.35
COOLDOWN_EVERY_CHUNKS = 20
COOLDOWN_SECONDS = 12
OCR_DPI = 200
OCR_LANGUAGE = "eng"
MIN_USEFUL_PAGE_CHARS = 80
TEXT_EXTRACTION_VERSION = 4
MAX_DEFAULT_OUTPUT_STEM = 70
MAX_ARTIFACT_STEM = 48
MAX_RETRY_CHARS = 650
MIN_NARRATION_CHARS = 10


def safe_filename_stem(stem: str, max_length: int) -> str:
    safe = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", stem).strip(" ._")
    safe = re.sub(r"\s+", " ", safe)

    if not safe:
        safe = "audiobook"

    if len(safe) <= max_length:
        return safe

    digest = hashlib.sha1(safe.encode("utf-8")).hexdigest()[:8]
    keep = max(8, max_length - len(digest) - 1)
    return f"{safe[:keep].rstrip()}_{digest}"


def find_tessdata_path() -> str | None:
    candidates = []

    env_tessdata = os.environ.get("TESSDATA_PREFIX")
    if env_tessdata:
        candidates.append(Path(env_tessdata))

    for env_name in ("LOCALAPPDATA", "ProgramFiles", "ProgramFiles(x86)"):
        base = os.environ.get(env_name)
        if base:
            candidates.append(Path(base) / "Programs" / "Tesseract-OCR" / "tessdata")
            candidates.append(Path(base) / "Tesseract-OCR" / "tessdata")

    for candidate in candidates:
        if (candidate / "eng.traineddata").exists():
            return str(candidate)

    try:
        return fitz.get_tessdata()
    except Exception:
        return None


def get_pdf_signature(pdf_path: Path) -> dict:
    stat = pdf_path.stat()
    return {
        "path": str(pdf_path.resolve()),
        "size": stat.st_size,
        "modified_ns": stat.st_mtime_ns,
        "extractor_version": TEXT_EXTRACTION_VERSION,
        "ocr_dpi": OCR_DPI,
        "ocr_language": OCR_LANGUAGE,
    }


def load_text_cache(cache_file: Path, pdf_path: Path) -> str | None:
    if not cache_file.exists():
        return None

    try:
        data = json.loads(cache_file.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None

    if data.get("pdf") == get_pdf_signature(pdf_path):
        text = data.get("text", "")
        if isinstance(text, str) and text.strip():
            return text

    return None


def save_text_cache(cache_file: Path, pdf_path: Path, text: str) -> None:
    cache_file.write_text(
        json.dumps(
            {
                "pdf": get_pdf_signature(pdf_path),
                "text": text,
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )


def clean_pdf_text(
    text: str,
    remove_end_matter: bool = True,
    preserve_paragraphs: bool = False,
) -> str:
    text = text.replace("\u00ad", "")

    if preserve_paragraphs:
        text = text.replace("\r\n", "\n").replace("\r", "\n")
        text = re.sub(r"[ \t]+\n", "\n", text)
        text = re.sub(r"\n[ \t]+", "\n", text)
        text = re.sub(r"(?<=\w)-\n(?=\w)", "", text)
        text = re.sub(r"\n{2,}", "\n\n", text)
        text = re.sub(r"(?<!\n)\n(?!\n)", " ", text)
        text = re.sub(r"[ \t]+", " ", text)
    else:
        text = re.sub(r"(?<=\w)-\s+(?=\w)", "", text)
        text = re.sub(r"\s+", " ", text)

    if remove_end_matter:
        stop_markers = [
            r"\bReferences\b",
            r"\bBibliography\b",
            r"\bWorks Cited\b",
        ]

        for marker in stop_markers:
            match = re.search(marker, text, flags=re.IGNORECASE)
            if match and match.start() > len(text) * 0.55:
                text = text[: match.start()]
                break

    text = re.sub(r"https?://\S+", " ", text)
    text = re.sub(r"\bdoi:\s*\S+", " ", text, flags=re.IGNORECASE)
    text = re.sub(r"\([^)]{0,120}\b\d{4}[a-z]?[^)]{0,120}\)", " ", text)
    text = re.sub(r"\[[0-9,\-\s]{1,40}\]", " ", text)

    if preserve_paragraphs:
        paragraphs = [re.sub(r"\s+", " ", paragraph).strip() for paragraph in text.split("\n\n")]
        text = "\n\n".join(paragraph for paragraph in paragraphs if paragraph)
    else:
        text = re.sub(r"\s+", " ", text)

    return text.strip()


def prepare_text_for_narration(text: str) -> str:
    text = clean_pdf_text(text, remove_end_matter=True, preserve_paragraphs=True)
    text = re.sub(r"\b(?:fig|figure|table)\.?\s+\d+[a-z]?\b", " ", text, flags=re.IGNORECASE)
    text = re.sub(r"\bpage\s+\d+\b", " ", text, flags=re.IGNORECASE)
    text = re.sub(r"\s+([,.;:!?])", r"\1", text)
    text = re.sub(r"([,;:])(?=\S)", r"\1 ", text)
    text = re.sub(r"([.!?])(?=[A-Z])", r"\1 ", text)
    return clean_pdf_text(text, remove_end_matter=False, preserve_paragraphs=True)


def is_missing_tesseract_error(error: Exception) -> bool:
    message = str(error).lower()
    return "tesseract is not installed" in message or "no tessdata specified" in message


def useful_text_length(text: str) -> int:
    return len(re.sub(r"[^A-Za-z0-9]", "", text))


def extract_embedded_page_text(page) -> str:
    return page.get_text("text")


def extract_pdf_text(
    pdf_path: Path,
    progress_callback,
    status_callback=None,
    cache_file: Path | None = None,
) -> str:
    if cache_file:
        cached_text = load_text_cache(cache_file, pdf_path)
        if cached_text:
            progress_callback(20)
            if status_callback:
                status_callback("Using saved extracted text...")
            return cached_text

    pages = []
    saw_scanned_pages = False
    tessdata = None
    ocr_pages = 0

    with fitz.open(pdf_path) as doc:
        if doc.needs_pass:
            raise RuntimeError(
                "This PDF is password-protected. Please unlock it or save an unprotected copy first."
            )

        total_pages = len(doc)

        for index, page in enumerate(doc):
            page_number = index + 1
            if status_callback:
                status_callback(f"Reading page {page_number}/{total_pages}...")

            raw_text = extract_embedded_page_text(page)
            cleaned = clean_pdf_text(raw_text, remove_end_matter=False, preserve_paragraphs=True)

            if useful_text_length(cleaned) < MIN_USEFUL_PAGE_CHARS and page.get_images(full=True):
                saw_scanned_pages = True
                if tessdata is None:
                    tessdata = find_tessdata_path()
                    if not tessdata:
                        raise RuntimeError(
                            "This PDF looks like a scanned/image PDF, so it needs OCR before audio can be made. "
                            "Install Tesseract OCR, then run the app again."
                        )

                try:
                    if status_callback:
                        status_callback(f"OCR reading page {page_number}/{total_pages}...")
                    textpage = page.get_textpage_ocr(
                        language=OCR_LANGUAGE,
                        dpi=OCR_DPI,
                        full=True,
                        tessdata=tessdata,
                    )
                    cleaned = clean_pdf_text(
                        page.get_text("text", textpage=textpage),
                        remove_end_matter=False,
                        preserve_paragraphs=True,
                    )
                    ocr_pages += 1
                except Exception as error:
                    if is_missing_tesseract_error(error):
                        raise RuntimeError(
                            "This PDF looks like a scanned/image PDF, so it needs OCR before audio can be made. "
                            "Install Tesseract OCR, then run the app again."
                        ) from error
                    raise RuntimeError(f"OCR failed on page {index + 1}: {error}") from error

            if cleaned:
                pages.append(cleaned)

            progress_callback(int(((index + 1) / total_pages) * 20))

    text = "\n\n".join(pages).strip()
    if not text and saw_scanned_pages:
        raise RuntimeError(
            "This PDF appears to contain page images instead of selectable text. "
            "OCR did not find readable text."
        )

    text = prepare_text_for_narration(text)
    if cache_file and text:
        save_text_cache(cache_file, pdf_path, text)
    if status_callback and ocr_pages:
        status_callback(f"Extracted text with OCR on {ocr_pages} page(s).")

    return text


def chunk_text(text: str, max_chars: int = MAX_CHARS_PER_CHUNK) -> list[str]:
    chunks = []
    current = []
    current_length = 0

    paragraphs = [paragraph.strip() for paragraph in re.split(r"\n{2,}", text) if paragraph.strip()]

    for paragraph in paragraphs:
        sentences = re.split(r"(?<=[.!?])\s+", re.sub(r"\s+", " ", paragraph).strip())

        for sentence in sentences:
            sentence = sentence.strip()
            if not sentence:
                continue

            if len(sentence) > max_chars:
                if current:
                    chunks.append(" ".join(current))
                    current = []
                    current_length = 0

                for start in range(0, len(sentence), max_chars):
                    chunks.append(sentence[start : start + max_chars].strip())
                continue

            extra_space = 1 if current else 0
            if current and current_length + extra_space + len(sentence) > max_chars:
                chunks.append(" ".join(current))
                current = [sentence]
                current_length = len(sentence)
            else:
                current.append(sentence)
                current_length += extra_space + len(sentence)

        if current:
            paragraph_chunk = " ".join(current)
            if paragraph_chunk and not paragraph_chunk.endswith((".", "!", "?", ";", ":")):
                paragraph_chunk += "."
            chunks.append(paragraph_chunk)
            current = []
            current_length = 0

    return chunks


def make_narration_chunk(text: str) -> str:
    text = unicodedata.normalize("NFKC", text)
    text = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", " ", text)
    text = text.replace("\u2022", ". ")
    text = text.replace("\u2014", ", ")
    text = text.replace("\u2013", ", ")
    text = text.replace("\u2026", "...")
    text = re.sub(r"[^\S\r\n]+", " ", text)
    text = re.sub(r"\s+", " ", text).strip()
    if not text:
        return ""

    if text[-1] not in ".!?":
        text += "."

    return text


def prepare_audio_chunks(text: str) -> list[str]:
    chunks = []

    for chunk in chunk_text(text):
        narration_chunk = make_narration_chunk(chunk)
        if len(narration_chunk) >= MIN_NARRATION_CHARS:
            chunks.append(narration_chunk)

    return chunks


def split_chunk_for_retry(text: str, max_chars: int = MAX_RETRY_CHARS) -> list[str]:
    sentences = [
        sentence.strip()
        for sentence in re.split(r"(?<=[.!?])\s+", re.sub(r"\s+", " ", text).strip())
        if sentence.strip()
    ]
    pieces = []
    current = []
    current_length = 0

    for sentence in sentences:
        if len(sentence) > max_chars:
            if current:
                pieces.append(" ".join(current))
                current = []
                current_length = 0

            for start in range(0, len(sentence), max_chars):
                pieces.append(sentence[start : start + max_chars].strip())
            continue

        extra_space = 1 if current else 0
        if current and current_length + extra_space + len(sentence) > max_chars:
            pieces.append(" ".join(current))
            current = [sentence]
            current_length = len(sentence)
        else:
            current.append(sentence)
            current_length += extra_space + len(sentence)

    if current:
        pieces.append(" ".join(current))

    return pieces or [text]


def pitch_to_hz(value: int) -> str:
    return f"{value:+d}Hz"


def volume_to_percent(value: int) -> str:
    return f"{value:+d}%"


def rate_to_percent(value: int) -> str:
    return f"{value:+d}%"


def load_checkpoint(path: Path) -> dict:
    if not path.exists():
        return {}

    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}


def save_checkpoint(path: Path, data: dict) -> None:
    path.write_text(json.dumps(data, indent=2), encoding="utf-8")


def combine_mp3_files(part_files: list[Path], output_file: Path) -> None:
    ffmpeg = shutil.which("ffmpeg")

    if ffmpeg:
        with tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False, encoding="utf-8") as list_file:
            list_path = Path(list_file.name)
            for part_file in part_files:
                escaped = str(part_file).replace("\\", "/").replace("'", r"'\''")
                list_file.write(f"file '{escaped}'\n")

        try:
            subprocess.run(
                [
                    ffmpeg,
                    "-y",
                    "-f",
                    "concat",
                    "-safe",
                    "0",
                    "-i",
                    str(list_path),
                    "-c",
                    "copy",
                    str(output_file),
                ],
                check=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                text=True,
            )
            return
        finally:
            list_path.unlink(missing_ok=True)

    with output_file.open("wb") as combined:
        for part_file in part_files:
            combined.write(part_file.read_bytes())


class AudiobookApp:
    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        self.root.title("PDF Audiobook Creator")
        self.root.geometry("680x600")
        self.root.resizable(False, False)

        self.pdf_path: Path | None = None
        self.output_file: Path | None = None

        self.build_ui()

    def build_ui(self) -> None:
        ttk.Label(
            self.root,
            text="PDF Audiobook Creator",
            font=("Arial", 16, "bold"),
        ).pack(pady=15)

        pdf_frame = ttk.LabelFrame(self.root, text="PDF", padding=15)
        pdf_frame.pack(fill="x", padx=15, pady=8)
        pdf_frame.columnconfigure(1, weight=1)

        ttk.Button(pdf_frame, text="Select PDF", command=self.select_pdf).grid(row=0, column=0)
        self.pdf_label = ttk.Label(pdf_frame, text="No PDF selected", foreground="gray", wraplength=500)
        self.pdf_label.grid(row=0, column=1, padx=10, sticky="w")

        settings = ttk.LabelFrame(self.root, text="Voice settings", padding=15)
        settings.pack(fill="x", padx=15, pady=8)

        ttk.Label(settings, text="Voice").grid(row=0, column=0, sticky="w")
        self.voice_var = tk.StringVar(value=DEFAULT_VOICE)
        ttk.Combobox(
            settings,
            textvariable=self.voice_var,
            values=list(VOICES.keys()),
            state="readonly",
            width=34,
        ).grid(row=0, column=1, padx=10, sticky="w")

        ttk.Label(settings, text="Speed").grid(row=1, column=0, sticky="w", pady=12)
        self.speed_var = tk.IntVar(value=-8)
        ttk.Scale(
            settings,
            from_=-30,
            to=20,
            variable=self.speed_var,
            orient="horizontal",
            length=260,
            command=self.update_speed_label,
        ).grid(row=1, column=1, padx=10, sticky="w")

        self.speed_label = ttk.Label(settings, text="")
        self.speed_label.grid(row=1, column=2, padx=10, sticky="w")
        self.update_speed_label()

        ttk.Label(settings, text="Pitch").grid(row=2, column=0, sticky="w", pady=12)
        self.pitch_var = tk.IntVar(value=0)
        ttk.Scale(
            settings,
            from_=-25,
            to=25,
            variable=self.pitch_var,
            orient="horizontal",
            length=260,
            command=self.update_pitch_label,
        ).grid(row=2, column=1, padx=10, sticky="w")

        self.pitch_label = ttk.Label(settings, text="")
        self.pitch_label.grid(row=2, column=2, padx=10, sticky="w")
        self.update_pitch_label()

        ttk.Label(settings, text="Volume").grid(row=3, column=0, sticky="w", pady=12)
        self.volume_var = tk.IntVar(value=0)
        ttk.Scale(
            settings,
            from_=-20,
            to=20,
            variable=self.volume_var,
            orient="horizontal",
            length=260,
            command=self.update_volume_label,
        ).grid(row=3, column=1, padx=10, sticky="w")

        self.volume_label = ttk.Label(settings, text="")
        self.volume_label.grid(row=3, column=2, padx=10, sticky="w")
        self.update_volume_label()

        options = ttk.LabelFrame(self.root, text="Output", padding=15)
        options.pack(fill="x", padx=15, pady=8)

        self.keep_parts_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(
            options,
            text="Keep numbered MP3 parts as well as the joined audiobook",
            variable=self.keep_parts_var,
        ).pack(anchor="w")

        self.status_label = ttk.Label(
            self.root,
            text="Ready",
            foreground="blue",
            font=("Arial", 10, "italic"),
        )
        self.status_label.pack(pady=(22, 6))

        self.progress = ttk.Progressbar(self.root, orient="horizontal", length=620, mode="determinate")
        self.progress.pack()

        self.start_btn = ttk.Button(self.root, text="Generate Audiobook", command=self.prepare_and_start)
        self.start_btn.pack(pady=24, ipadx=22, ipady=8)

    def select_pdf(self) -> None:
        filename = filedialog.askopenfilename(filetypes=[("PDF files", "*.pdf")])
        if filename:
            self.pdf_path = Path(filename)
            self.pdf_label.config(text=self.pdf_path.name, foreground="black")

    def update_speed_label(self, event=None) -> None:
        value = int(float(self.speed_var.get()))
        self.speed_var.set(value)

        if value < 0:
            text = f"{value}% slower"
        elif value > 0:
            text = f"+{value}% faster"
        else:
            text = "normal"

        self.speed_label.config(text=text)

    def update_pitch_label(self, event=None) -> None:
        value = int(float(self.pitch_var.get()))
        self.pitch_var.set(value)

        if value < 0:
            text = f"{value} Hz lower"
        elif value > 0:
            text = f"+{value} Hz higher"
        else:
            text = "normal"

        self.pitch_label.config(text=text)

    def update_volume_label(self, event=None) -> None:
        value = int(float(self.volume_var.get()))
        self.volume_var.set(value)

        if value < 0:
            text = f"{value}% quieter"
        elif value > 0:
            text = f"+{value}% louder"
        else:
            text = "normal"

        self.volume_label.config(text=text)

    def prepare_and_start(self) -> None:
        if not self.pdf_path:
            messagebox.showerror("Missing PDF", "Please select a PDF first.")
            return

        output = filedialog.asksaveasfilename(
            title="Save audiobook as",
            initialfile=f"{safe_filename_stem(self.pdf_path.stem, MAX_DEFAULT_OUTPUT_STEM)}_audiobook.mp3",
            defaultextension=".mp3",
            filetypes=[("MP3 audio", "*.mp3")],
        )

        if not output:
            return

        self.output_file = Path(output)
        self.start_btn.config(state="disabled")
        self.progress.config(value=0)

        worker = threading.Thread(target=self.run_async, daemon=True)
        worker.start()

    def run_async(self) -> None:
        try:
            asyncio.run(self.process_book())
        except Exception as error:
            self.set_status("Failed.")
            self.show_error(str(error))
        finally:
            self.safe_ui(lambda: self.start_btn.config(state="normal"))

    def safe_ui(self, func) -> None:
        self.root.after(0, func)

    def set_status(self, text: str) -> None:
        self.safe_ui(lambda: self.status_label.config(text=text))

    def set_progress(self, value: int) -> None:
        self.safe_ui(lambda: self.progress.config(value=value))

    def show_error(self, text: str) -> None:
        self.safe_ui(lambda: messagebox.showerror("Error", text))

    def show_success(self, text: str) -> None:
        self.safe_ui(lambda: messagebox.showinfo("Success", text))

    async def try_save_tts(
        self,
        text: str,
        voice: str,
        rate: str,
        pitch: str,
        volume: str,
        output_file: Path,
    ) -> str | None:
        try:
            communicate = edge_tts.Communicate(
                text=text,
                voice=voice,
                rate=rate,
                pitch=pitch,
                volume=volume,
                receive_timeout=120,
            )
            await communicate.save(str(output_file))

            if output_file.exists() and output_file.stat().st_size > MIN_AUDIO_SIZE:
                return None

            size = output_file.stat().st_size if output_file.exists() else 0
            return f"Output was too small ({size} bytes)."
        except Exception as error:
            return str(error)

    async def generate_audio_chunk(
        self,
        text: str,
        voice: str,
        rate: str,
        pitch: str,
        volume: str,
        output_file: Path,
    ) -> bool:
        text = make_narration_chunk(text)
        if len(text) < MIN_NARRATION_CHARS:
            return False

        last_error = ""
        retry_waits = [2, 4, 8, 15, 30, 60, 90, 120]
        for attempt, wait_seconds in enumerate(retry_waits, start=1):
            last_error = await self.try_save_tts(text, voice, rate, pitch, volume, output_file)
            if last_error is None:
                return True

            print(f"Chunk attempt {attempt} failed: {last_error}")
            self.set_status(f"Part failed, waiting {wait_seconds}s before retry {attempt + 1}...")
            await asyncio.sleep(wait_seconds)

        retry_pieces = split_chunk_for_retry(text)
        if len(retry_pieces) <= 1:
            return False

        self.set_status(f"Retrying part in {len(retry_pieces)} smaller pieces...")
        retry_files = []
        retry_dir = output_file.parent / f"{output_file.stem}_retry"
        retry_dir.mkdir(parents=True, exist_ok=True)

        try:
            for retry_index, retry_text in enumerate(retry_pieces, start=1):
                retry_file = retry_dir / f"{output_file.stem}_{retry_index:02}.mp3"
                retry_files.append(retry_file)
                retry_text = make_narration_chunk(retry_text)

                retry_error = ""
                for attempt, wait_seconds in enumerate([2, 5, 10, 20, 40], start=1):
                    retry_error = await self.try_save_tts(
                        retry_text,
                        voice,
                        rate,
                        pitch,
                        volume,
                        retry_file,
                    )
                    if retry_error is None:
                        break

                    print(
                        f"Small retry {retry_index}/{len(retry_pieces)} "
                        f"attempt {attempt} failed: {retry_error}"
                    )
                    await asyncio.sleep(wait_seconds)
                else:
                    print(f"Small retry failed: {retry_error or last_error}")
                    return False

            combine_mp3_files(retry_files, output_file)
            return output_file.exists() and output_file.stat().st_size > MIN_AUDIO_SIZE
        finally:
            for retry_file in retry_files:
                retry_file.unlink(missing_ok=True)
            try:
                retry_dir.rmdir()
            except OSError:
                pass

        return False

    async def process_book(self) -> None:
        assert self.pdf_path is not None
        assert self.output_file is not None

        output_file = self.output_file
        output_dir = output_file.parent
        artifact_stem = safe_filename_stem(output_file.stem, MAX_ARTIFACT_STEM)
        parts_dir = output_dir / f"{artifact_stem}_parts"
        checkpoint_file = parts_dir / CHECKPOINT_NAME
        text_cache_file = parts_dir / TEXT_CACHE_NAME

        parts_dir.mkdir(parents=True, exist_ok=True)

        self.set_status("Extracting PDF text...")
        text = extract_pdf_text(self.pdf_path, self.set_progress, self.set_status, text_cache_file)

        if not text:
            raise RuntimeError("No readable text was found in this PDF.")

        chunks = prepare_audio_chunks(text)
        if not chunks:
            raise RuntimeError("No audiobook chunks could be prepared from this PDF.")

        voice = VOICES[self.voice_var.get()]
        speed = int(float(self.speed_var.get()))
        pitch_value = int(float(self.pitch_var.get()))
        volume_value = int(float(self.volume_var.get()))
        rate = rate_to_percent(speed)
        pitch = pitch_to_hz(pitch_value)
        volume = volume_to_percent(volume_value)
        checkpoint = load_checkpoint(checkpoint_file)
        current_settings = {
            "voice": voice,
            "rate": rate,
            "pitch": pitch,
            "volume": volume,
            "text_extraction_version": TEXT_EXTRACTION_VERSION,
        }
        checkpoint_settings = {
            "voice": checkpoint.get("voice"),
            "rate": checkpoint.get("rate"),
            "pitch": checkpoint.get("pitch", "+0Hz"),
            "volume": checkpoint.get("volume", "+0%"),
            "text_extraction_version": checkpoint.get("text_extraction_version"),
        }
        completed = set(checkpoint.get("completed_chunks", [])) if checkpoint_settings == current_settings else set()
        part_files = []

        self.set_status(f"Prepared {len(chunks)} audio parts.")

        for index, chunk in enumerate(chunks, start=1):
            part_file = parts_dir / f"part_{index:04}.mp3"
            part_files.append(part_file)

            if index in completed and part_file.exists() and part_file.stat().st_size > MIN_AUDIO_SIZE:
                self.set_status(f"Using existing part {index}/{len(chunks)}...")
            else:
                self.set_status(f"Recording part {index}/{len(chunks)}...")
                ok = await self.generate_audio_chunk(chunk, voice, rate, pitch, volume, part_file)

                if not ok:
                    failed_text_file = parts_dir / f"failed_part_{index:04}.txt"
                    failed_text_file.write_text(chunk, encoding="utf-8")
                    raise RuntimeError(
                        f"Audio generation failed at part {index}. "
                        f"The text for that part was saved here:\n{failed_text_file}\n\n"
                        "You can run the script again to resume."
                    )

                completed.add(index)
                save_checkpoint(
                    checkpoint_file,
                    {
                        "pdf": str(self.pdf_path),
                        "output": str(output_file),
                        **current_settings,
                        "completed_chunks": sorted(completed),
                    },
                )

                await asyncio.sleep(PAUSE_BETWEEN_CHUNKS_SECONDS)
                if index % COOLDOWN_EVERY_CHUNKS == 0 and index < len(chunks):
                    self.set_status(f"Cooling down after part {index}/{len(chunks)}...")
                    await asyncio.sleep(COOLDOWN_SECONDS)

            self.set_progress(20 + int((index / len(chunks)) * 65))

        self.set_status("Joining MP3 parts...")
        combine_mp3_files(part_files, output_file)
        self.set_progress(95)

        if not self.keep_parts_var.get():
            for part_file in part_files:
                part_file.unlink(missing_ok=True)
            checkpoint_file.unlink(missing_ok=True)
            text_cache_file.unlink(missing_ok=True)
            try:
                parts_dir.rmdir()
            except OSError:
                pass
        else:
            checkpoint_file.unlink(missing_ok=True)

        self.set_progress(100)
        self.set_status("Audiobook completed successfully.")

        message = f"Created:\n{output_file}"
        if self.keep_parts_var.get():
            message += f"\n\nParts saved in:\n{parts_dir}"
        if not shutil.which("ffmpeg"):
            message += "\n\nNote: ffmpeg was not found, so the joined MP3 uses simple MP3 joining. The numbered parts are the most reliable files."

        self.show_success(message)


if __name__ == "__main__":
    root = tk.Tk()
    app = AudiobookApp(root)
    root.mainloop()
