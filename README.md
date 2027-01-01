# Universal Archive Extractor (AkgXtract)

[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](https://opensource.org/licenses/MIT)
[![Platform](https://img.shields.io/badge/Platform-Windows-lightgrey.svg)](https://isocpp.org/)

A lightweight utility that downloads and extracts archives on-the-fly directly from a URL without saving temporary compressed files to your hard drive.

Supported formats: **ZIP / ZIP64** (Stored, Deflate, Deflate64, BZip2, Zstandard), **RAR4 / RAR5** (including SFX), **TAR**, **7Z**, **GZ**, **BZ2**, **XZ**, and **ZST**.

---

## Preview

https://github.com/user-attachments/assets/85c0ae8a-0600-4bac-9696-a0320c34c575

---

## Key Features (v2.0.0)

* **Parallel Sliding-Window HTTP Range Streaming:** Multi-threaded HTTP `206` Range prefetching across ZIP, RAR, TAR, and 7Z archives to bypass per-connection throttling. Automatically scales workers from your CPU cores (`Auto`, 4–12 connections) and falls back to single-stream if a server does not support byte ranges or omits `Content-Length`.
* **Pause & Resume (`.akg_resume`) for ZIP, RAR4 & RAR5:**
  * **ZIP / ZIP64:** Index-First Central Directory reader immune to Flag `0x08` data descriptors, with `archive_id` tracking (survives refreshed signed URL tokens), range-jump skipping of already extracted files, and full **CRC32 verification**.
  * **RAR4 / RAR5:** Zero-overhead on-the-fly header tracker checkpoints the last safe non-solid file/block header offset and resumes directly via HTTP `Range` with synthesized minimal RAR headers. *(Note: single-solid-block RAR archives cannot be resumed mid-block due to how solid compression works; encrypted `-hp` headers are also detected and warned about.)*
* **Safety & Reliability:**
  * **Zip-slip protection** blocks `..` traversal, absolute paths, and drive letters inside archives.
  * **Windows Long Path Bypass (`\\?\`)** handles deeply nested game folders past the 260-character `MAX_PATH` limit.
  * Strict HTTP `206` / `Content-Range` verification prevents silent corruption on reconnect.

---

## Code Transparency & Security

If you prefer not to run pre-compiled binary releases from the internet, **all code in this repository is 100% open-source**.

You can inspect `build2.py` (CLI extraction engine) and `gui.py` (CustomTkinter UI) directly, audit every network request, and compile your own clean executable locally using the instructions below.

*(Note: TLS certificate verification is disabled by default for compatibility with certain game hosts/proxies.)*

---

## Option 1: Run directly from Source (No Compilation Required)

The fastest and most transparent way to use this tool is to run the raw Python scripts directly.

### 1. Install Dependencies
Ensure you have **Python 3.10+** installed. Install the required Python packages:

```bash
pip install requests remotezip tqdm zstandard zipfile_deflate64 customtkinter pillow
```

### 2. Run the CLI Engine
```cmd
# Basic usage (auto-scales parallel connections from CPU cores):
python build2.py "<URL>" [output_directory]

# Resume / skip already extracted files:
python build2.py "https://example.com/game_archive.zip" "D:\Games\MyGame" --skip-existing

# Override parallel download connections (1–16):
python build2.py "https://example.com/game_archive.rar" "D:\Games\MyGame" -s --workers 8

# Inspect ZIP contents without extracting:
python build2.py "https://example.com/game_archive.zip" --info
```

#### CLI Options
| Flag | Description |
| :--- | :--- |
| `--skip-existing`, `-s` | Skip existing files and resume from `.akg_resume` |
| `--workers N`, `-w N` | Parallel HTTP Range connections (default: auto, 4–12) |
| `--retry N` | Max retries per chunk (default: `8`) |
| `--info`, `-i` | List archive contents without extracting (ZIP only) |
| `--force-zip` | Force ZIP mode even if auto-detection misses it |
| `--force-stream` | Force raw `bsdtar` streaming pipe (even for ZIP) |
| `--quiet`, `-q` | Suppress progress output |

### 3. Run the GUI
```cmd
python gui.py
```

---

## Option 2: Compile Your Own Standalone Executable

If you want to package the code into a standalone `.exe` folder that runs without Python installed, compile it with **Nuitka** (which translates Python to native C/C++).

### Prerequisites
1. **Python 3.10+** (CI builds with Python 3.11)
2. **Nuitka:**
   ```bash
   pip install nuitka
   ```
3. **C++ Compiler:** MSVC or MinGW on Windows. If none is installed, `--assume-yes-for-downloads` lets Nuitka fetch a portable GCC compiler automatically.

---

### Step-by-Step Self-Compilation Guide (PowerShell)

#### Step 1: Compile the CLI Backend (`akgxtract.exe`)
```powershell
python -m nuitka --standalone `
                 --assume-yes-for-downloads `
                 --output-dir=build_backend `
                 --output-filename=akgxtract.exe `
                 build2.py
```

#### Step 2: Compile the GUI Frontend (`guiextract.exe`)
```powershell
python -m nuitka --standalone `
                 --assume-yes-for-downloads `
                 --windows-console-mode=disable `
                 --enable-plugin=tk-inter `
                 --include-package-data=customtkinter `
                 --windows-icon-from-ico=downloader_icon.ico `
                 --output-dir=build_gui `
                 --output-filename=guiextract.exe `
                 gui.py
```

#### Step 3: Assemble Your Local Executable Folder
The GUI expects `akgxtract.exe` and `bsdtar.exe` (plus its runtime DLLs) inside a `backend\` subfolder:

```powershell
# 1. Create target folder structure
New-Item -ItemType Directory -Force -Path "dist\guiextract\backend" | Out-Null

# 2. Copy compiled GUI files + icon
Copy-Item -Path "build_gui\gui.dist\*" -Destination "dist\guiextract\" -Recurse -Force
Copy-Item -Path "downloader_icon.ico" -Destination "dist\guiextract\" -Force

# 3. Copy compiled CLI backend into backend\
Copy-Item -Path "build_backend\build2.dist\*" -Destination "dist\guiextract\backend\" -Recurse -Force

# 4. Copy streaming utilities (bsdtar.exe + DLLs) into backend\
Copy-Item -Path "Tools used\*" -Destination "dist\guiextract\backend\" -Recurse -Force
```

#### Step 4: Run Your Freshly Built App
```cmd
dist\guiextract\guiextract.exe
```

*(Automated builds, code signing, Inno Setup packaging, and GitHub Releases are also defined in `.github/workflows/build.yml`.)*

---

## Final Compiled Directory Layout

```text
dist/guiextract/
├── guiextract.exe          # Main GUI Executable (Self-Compiled)
├── downloader_icon.ico     # Window Icon
├── CustomTkinter Assets/   # UI Themes & Fonts
└── backend/
    ├── akgxtract.exe       # CLI Extraction Backend (Self-Compiled)
    ├── bsdtar.exe          # Stream Extraction Engine (RAR / TAR / 7Z / etc.)
    ├── msys-*.dll          # MSYS2 Pipe Communication Libraries
    └── ...
```

---

## Understanding Included Binaries (`Tools used/`)

Network downloading and parallel Range streaming are handled directly in Python (`build2.py`). To extract sequential formats (like `.rar`, `.tar`, or `.7z`) directly from stdin without saving temporary archives to disk, the engine pipes the raw byte stream into **`bsdtar.exe`**.

* **`bsdtar.exe`:** Standard open-source (libarchive) CLI utility used for streaming extraction.
* **`msys-*.dll`:** Standard MSYS2 runtime libraries required for binary stdin/stdout streaming without Windows line-ending corruption.
* *(`curl.exe` may still sit in `Tools used/` for legacy compatibility, but is no longer required by v2.0.0.)*

---

## License

This project is licensed under the [MIT License](LICENSE).
