# Universal Archive Extractor (AkgXtract)

[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](https://opensource.org/licenses/MIT)
[![Platform](https://img.shields.io/badge/Platform-Windows-lightgrey.svg)](https://isocpp.org/)

Download and unpack archives directly from a link without saving the compressed file to your computer first.

Supported formats: **ZIP** (including very large files, Zstandard, Deflate64, and BZip2), **RAR** (RAR4 and RAR5, including self-extracting files), **7Z**, **TAR**, **GZ**, **BZ2**, **XZ**, and **ZST**.

---

## Preview

https://github.com/user-attachments/assets/85c0ae8a-0600-4bac-9696-a0320c34c575

---

## What It Can Do

* **Unpacks straight into clean subfolders:** Saves extracted files into an archive-named subfolder inside your destination (defaults to `Downloads\AkgXtract\<Archive Name>\`, with an **Auto Archive Subfolder** switch to turn it off) so you never need double the free space or end up with mixed files.
* **Clean folder names automatically:** Reads the real archive name even on random-ID links, removes redundant endings like `.part01.rar` and `.com`, and turns dots into spaces while keeping version numbers like `v1.2`.
* **Clean dark-mode desktop app:** Smooth progress bars, a live speed chart, searchable activity logs, a built-in window to preview the file list before extracting, and a right-click **Cut / Copy / Paste / Select All** menu inside text fields and logs.
* **Feels like a normal Windows window:** Drag the top bar to snap to the top, sides, or corners of your screen, double-click the top bar to maximize or restore, resize from any edge, or use `Win + Arrow` keys.
* **Faster downloads:** Splits supported downloads across multiple connections automatically based on your computer (or pick 1–16 yourself). Automatically switches to one connection when a server doesn't allow multiple.
* **Steady speed & progress tracking:** Shows smooth, easy-to-read download speeds and time remaining without sudden jumps.
* **Clean, central pause & resume:**
  * Works for **ZIP**, **7Z**, and most **RAR** files.
  * Saves resume data in one central folder (`%LOCALAPPDATA%\AkgXtract\resumes\`) so extracted game folders stay completely clutter-free and multiple paused downloads never overwrite each other.
  * Matches saved progress by both link and target folder, so refreshed download tokens on the same link still resume cleanly—and old unused saves clear out automatically after 30 days.
  * Skips files that are already complete in your folder, and checks finished ZIP files automatically to remove damaged files instead of keeping broken ones.
  * *Note:* RAR files packed as one single continuous block and password-protected archives cannot be resumed mid-way (the app will warn you when that happens).
* **Safety & long folder support:** Blocks files that try to save outside your chosen folder and handles very long Windows folder paths automatically.
* **Compatibility note:** Website security certificate checks are turned off by default so links from certain hosts and proxies continue to work.

---

## Open Source & Transparency

If you prefer not to run pre-built downloads, **all source code in this repository is 100% open-source**.

You can read `build2.py` (the download and unpack tool), `gui.py` (the desktop window), and `web/index.html` (the interface) yourself, and build your own copy using the steps below.

---

## Option 1: Run from Source (No Build Needed)

### 1. Install Required Packages
Make sure **Python 3.10+** is installed (automated builds use Python 3.11):

```bash
pip install requests remotezip tqdm zstandard zipfile_deflate64 pywebview py7zr
```

*(If you only want the command-line tool, you can skip `pywebview`.)*

### 2. Open the Desktop App
```cmd
python gui.py
```

### 3. Use the Command-Line Tool
```cmd
# Basic usage (chooses connection count automatically):
python build2.py "<URL>" [output_folder]

# Unpack into an auto-named subfolder + resume or skip finished files:
python build2.py "https://example.com/game.zip" "D:\Games" --subfolder --skip-existing

# Choose a custom number of download connections (1–16):
python build2.py "https://example.com/game.rar" "D:\Games" --subfolder -s --workers 8

# Preview the file list without unpacking (ZIP and 7Z):
python build2.py "https://example.com/game.7z" --info
```

#### Command-Line Options
| Option | What It Does |
| :--- | :--- |
| `--skip-existing`, `-s` | Skip finished files and continue from your saved resume state |
| `--subfolder` | Automatically unpack into a clean subfolder named after the archive |
| `--workers N`, `-w N` | Number of simultaneous download connections (default: automatic, 4–12) |
| `--retry N` | How many times to retry a failed download chunk (default: `8`) |
| `--info`, `-i` | Show the archive's file list without extracting (ZIP and 7Z) |
| `--force-zip` | Treat the link as a ZIP file even if auto-detection misses it |
| `--force-stream` | Force direct sequential unpacking for the link |
| `--json-progress` | Output live structured updates for the desktop app |
| `--quiet`, `-q` | Hide progress output |

---

## Option 2: Build Your Own Windows App

You can turn the Python files into a standalone Windows folder that runs without Python installed using **Nuitka**.

### What You Need
1. **Python 3.10+** (automated builds use Python 3.11)
2. **Nuitka:**
   ```bash
   pip install nuitka
   ```
3. **A C++ compiler:** If you don't already have one on Windows, Nuitka can download one automatically during your first build.
4. **Microsoft Edge WebView2:** Already included on Windows 10 and 11.

---

### Build Steps (PowerShell)

#### Step 1: Build the Extractor (`akgxtract.exe`)
```powershell
python -m nuitka --standalone `
                 --assume-yes-for-downloads `
                 --output-dir=build_backend `
                 --include-package=py7zr `
                 --output-filename=akgxtract.exe `
                 build2.py
```

#### Step 2: Build the Desktop App (`guiextract.exe`)
```powershell
python -m nuitka --standalone `
                 --assume-yes-for-downloads `
                 --windows-console-mode=disable `
                 --include-data-dir=web=web `
                 --nofollow-import-to=PyQt5,PyQt6,PySide2,PySide6,qtpy,gi,cefpython3 `
                 --windows-icon-from-ico=downloader_icon.ico `
                 --output-dir=build_gui `
                 --output-filename=guiextract.exe `
                 gui.py
```

#### Step 3: Put Everything in One Folder
```powershell
# 1. Create the output folders
New-Item -ItemType Directory -Force -Path "dist\guiextract\backend" | Out-Null

# 2. Copy the desktop app, interface files, and icon
Copy-Item -Path "build_gui\gui.dist\*" -Destination "dist\guiextract\" -Recurse -Force
if (!(Test-Path "dist\guiextract\web\index.html")) {
    New-Item -ItemType Directory -Force -Path "dist\guiextract\web" | Out-Null
    Copy-Item -Path "web\*" -Destination "dist\guiextract\web\" -Recurse -Force
}
Copy-Item -Path "downloader_icon.ico" -Destination "dist\guiextract\" -Force

# 3. Make sure the WebView2 helper file is included
$wvLoader = Get-ChildItem -Path "dist\guiextract" -Filter "WebView2Loader.dll" -Recurse | Select-Object -First 1
if (-not $wvLoader) {
    $pkgLoader = python -c "import webview, pathlib; p = pathlib.Path(webview.__file__).parent; hits = list(p.rglob('WebView2Loader.dll')); x64 = [h for h in hits if 'x64' in str(h).lower()]; print(x64[0] if x64 else (hits[0] if hits else ''))"
    if ($pkgLoader -and (Test-Path $pkgLoader)) {
        Copy-Item $pkgLoader -Destination "dist\guiextract\WebView2Loader.dll" -Force
    }
}

# 4. Copy the extractor into backend\
Copy-Item -Path "build_backend\build2.dist\*" -Destination "dist\guiextract\backend\" -Recurse -Force

# 5. Copy the helper unpacking tools into backend\
Copy-Item -Path "Tools used\*" -Destination "dist\guiextract\backend\" -Recurse -Force
```

#### Step 4: Launch the App
```cmd
dist\guiextract\guiextract.exe
```

*(Automated builds, signing, installer creation, and GitHub Releases are set up in `.github/workflows/build.yml` and run automatically when a `v*` version tag is pushed.)*

---

## Final Folder Layout

```text
dist/guiextract/
├── guiextract.exe          # Desktop app
├── WebView2Loader.dll      # Built-in browser window helper
├── downloader_icon.ico     # App icon
├── web/
│   └── index.html          # Dark-mode interface
└── backend/
    ├── akgxtract.exe       # Download and unpack tool
    ├── bsdtar.exe          # Helper tool for unpacking RAR, TAR, and similar files
    ├── msys-*.dll          # Support files needed by bsdtar.exe
    └── ...
```

---

## About the Helper Files (`Tools used/`)

Downloads are handled directly inside `build2.py`. To unpack formats like `.rar` and `.tar` as data arrives without saving a temporary file first, the app passes the data straight to **`bsdtar.exe`**.

* **`bsdtar.exe`:** A standard open-source tool used for unpacking files on the fly.
* **`msys-*.dll`:** Support files that let `bsdtar.exe` receive raw data cleanly on Windows.
* *(`curl.exe` may still appear in `Tools used/` from older versions, but is no longer needed.)*

---

## License

This project is licensed under the [MIT License](LICENSE).
