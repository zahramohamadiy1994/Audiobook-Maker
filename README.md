# Audiobook Studio

A desktop application that turns PDF books and academic articles into chapter-based audiobooks. You review the chapters and the narration text before any audio is made, so you decide what is read aloud.

Version 1.0.1 replaces the earlier single-file `Audiobook.py`. The previous version remains in the repository history.

---

## Features

* Chapter detection from PDF bookmarks, a printed table of contents, or headings
* Review step: mark each chapter Read or Skip, rename it, edit chapter starts, and edit the narration text
* Optional removal of author-year citations, numbered references, tables, figure captions, small-print footnotes and contents pages
* Running headers, footers and page numbers are removed automatically
* OCR for scanned pages with Tesseract
* Two voice engines:
  * Microsoft Edge neural voices (online, no API key)
  * Qwen3-TTS (local, optional, large first-time download; a GPU is recommended)
* Voice preview before a long conversion
* Pause, stop and resume: completed speech pieces are saved, so an interrupted build continues where it stopped
* One MP3 per chapter, optionally split into parts of a chosen length
* Optional M4B file with chapter markers
* A local listening page (`listen.html`) with chapter list, transcript, search, bookmarks and saved position
* Transcripts, a playlist and an extraction report listing every passage that was removed

---

## Requirements

* Python 3.10–3.13 (3.12 recommended) with Tkinter
* Internet connection for the first launch and for Edge voices
* Tesseract OCR, only for scanned PDFs: [Tesseract releases](https://github.com/tesseract-ocr/tesseract/releases). Select the language data you need during installation.

FFmpeg and the Python packages are installed automatically. No manual `pip install` is needed.

---

## Running the application

```bash
git clone https://github.com/zahramohamadiy1994/Audiobook-Maker
cd Audiobook-Maker
python AudiobookStudio.py
```

The first launch creates an `AudiobookRuntime` folder beside the script and installs PyMuPDF, edge-tts and FFmpeg there. Your other Python environments are not changed.

---

## How it works

1. Choose a PDF and an output folder.
2. Select the text preparation options and click **Analyze**.
3. Review the chapter list and the narration text. Fix chapter starts if needed.
4. Choose a voice and click **Preview voice**.
5. Click **Build / Resume**.
6. Click **Listen** to open the listening page.

PDF layout and OCR are never perfect. Check the extracted text and the extraction report before a long conversion. The program does not summarize or rewrite the text.

---

## Output

For each book the output folder contains:

* chapter MP3 files and matching transcript `.txt` files
* `listen.html`, the listening page (keep it in the same folder as the MP3 files)
* `playlist.m3u8`
* an optional `.m4b` audiobook with chapter markers
* `extraction_report.txt` and `excluded_sections.txt`

---

## Command-line options

```bash
python AudiobookStudio.py --analyze book.pdf --output Audiobooks   # extract and plan chapters without the interface
python AudiobookStudio.py --no-bootstrap                           # use an already prepared Python environment
```

---

## Privacy

Edge voices send the narration text to Microsoft's online speech service. Qwen3-TTS runs on your own computer after installation.

---

## Changes in 1.0.1

* Fixed contents-page detection that could remove body text after a table of contents
* The build recreates a missing extraction report instead of stopping
* Listening page: 0.75× speed is restored correctly, and position saving continues after an audio error
* Closing the app during a build waits for FFmpeg or pip to stop

---

## License

MIT License

---

## Author

Developed by Zahra Mohamadi
PhD Student in Conservation
