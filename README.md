# PDF Audiobook Creator

A clean and reliable Python application that converts PDF files into high-quality audiobooks using Microsoft Edge Neural Text-to-Speech voices.

Designed for long academic PDFs, scanned books, articles, and research papers — with automatic OCR support, resume capability, chunk management, and MP3 merging.

---

## Features

* High-quality neural voices using `edge-tts`
* Automatic PDF text extraction
* OCR support for scanned/image-based PDFs
* Resume interrupted audiobook generation
* Automatic chunking for long documents
* MP3 merging with `ffmpeg`
* Clean Tkinter desktop interface
* Cached text extraction for faster reruns
* Adjustable speech speed
* Optional keeping of numbered MP3 parts

---

# Preview

<img width="505" height="407" alt="image" src="https://github.com/user-attachments/assets/88187f15-7857-4bbd-ac82-e9cdb68bc54d" />

---

## Technologies Used

* Python 3.10+
* Tkinter
* PyMuPDF (`fitz`)
* Microsoft Edge TTS (`edge-tts`)
* Tesseract OCR
* FFmpeg

---

## Installation

### 1. Clone the repository

```bash
git clone https://github.com/zahramohamadiy1994/Audiobook-Maker
cd pdf-audiobook-creator
```

---

### 2. Install Python dependencies

```bash
pip install edge-tts pymupdf
```

---

### 3. Install FFmpeg (recommended)

FFmpeg is used to merge MP3 files properly.

#### Windows

Download from:

* [FFmpeg Official Website](https://ffmpeg.org/download.html?utm_source=chatgpt.com)

After installation, add FFmpeg to your system PATH.

Verify installation:

```bash
ffmpeg -version
```

---

### 4. Install Tesseract OCR (required for scanned PDFs)

#### Windows

Download from:

* [Tesseract OCR GitHub Releases](https://github.com/tesseract-ocr/tesseract/releases?utm_source=chatgpt.com)

During installation, make sure English language data is selected.

Verify installation:

```bash
tesseract --version
```

---

## Running the Application

```bash
python Audiobook.py
```

---

## How It Works

1. Select a PDF file
2. Choose a voice
3. Adjust speaking speed
4. Select output location
5. Generate audiobook

The application automatically:

* extracts text
* detects scanned pages
* runs OCR when needed
* splits text into safe chunks
* generates MP3 parts
* resumes failed sessions
* combines everything into a final audiobook

---

## Supported Voices

| Voice   | Description          |
| ------- | -------------------- |
| Jenny   | Natural US female    |
| Aria    | Expressive US female |
| Guy     | Warm US male         |
| Steffan | Calm US male         |
| Sonia   | British female       |
| Ryan    | British male         |

---

## Project Structure

Audiobook-Maker/
│
├── Audiobook.py                  # Main GUI Application script
├── test.py                       # Test script for isolated feature trials
├── README.md                     # Project documentation
│
├── audiobook_parts/              # Temporary directory for chunk processing
│   ├── part_0001.mp3
│   ├── part_0002.mp3
│   ├── audiobook_checkpoint.json # Save-state for resume support
│   └── extracted_text_cache.json # Cached text to avoid re-running OCR
│
└── final_audiobook.mp3           # Seamlessly merged final output


## Resume Support

If generation stops due to:

* internet issues
* API failures
* power loss
* crashes

the application resumes automatically from the last completed chunk.

No progress is lost.

---

## OCR Support

The app automatically detects scanned PDFs and switches to OCR mode using Tesseract.

Useful for:

* scanned books
* old documents
* image-based articles
* archival material

---

## Performance Notes

* Large PDFs may take time depending on OCR usage
* Neural voice generation requires internet access
* FFmpeg is strongly recommended for reliable MP3 merging

---

## Example Use Cases

* Academic paper narration
* Listening to research articles
* Converting books into audiobooks
* Accessibility workflows
* Long-form document review
* Language learning

---

## Future Improvements

* Chapter detection
* EPUB support
* Pause/resume UI controls
* Multiple language OCR
* Voice preview
* Subtitle generation
* Batch PDF processing

---

## License

MIT License

---

## Author

Developed by Zahra Mohamadi
PhD Student in Conservation — Digital Toolkits for Sustainable Heritage Management
