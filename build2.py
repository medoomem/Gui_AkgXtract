#!/usr/bin/env python3
"""
Unified game archive extractor (v3.0)
Engines:
 - ZIP / ZIP64 : Index-First Parallel Range Stream (CRC32, Flag 0x08 immune, zip-slip safe, .akg_resume)
 - RAR4 / RAR5 : Parallel Range Stream + On-the-Fly Header Tracker + Slice Wrapper Resume (.akg_resume)
 - TAR / 7Z+   : Parallel Range Stream piped directly into bsdtar (handles unknown Content-Length)

New in v3.0:
 - Live 64 KB worker byte counter + 1.8 s EMA speed (zero 2 MB chunk stutter)
 - --json-progress JSONL telemetry stream for PyWebView UI
 - Graceful stdin STOP command for instant .akg_resume flushing
"""

import argparse
import bz2
import hashlib
import json
import math
import os
import re
import urllib.parse
import shutil
import signal
import struct
import subprocess
import sys
import threading
import time
import zlib
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

if sys.stdout is not None:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

try:
    import zipfile
    import zipfile_deflate64  # noqa: F401 - registers Deflate64 (method 9)
    HAS_DEFLATE64 = True
except ImportError:
    import zipfile
    HAS_DEFLATE64 = False

try:
    import requests
    from requests.adapters import HTTPAdapter
    import urllib3
    urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
except ImportError:
    sys.exit("[ERROR] requests not installed. Run: pip install requests remotezip tqdm zstandard")

try:
    from tqdm import tqdm
except ImportError:
    sys.exit("[ERROR] tqdm not installed. Run: pip install tqdm")

try:
    from remotezip import RemoteZip
except ImportError:
    sys.exit("[ERROR] remotezip not installed. Run: pip install remotezip")

try:
    import zstandard as zstd
except ImportError:
    zstd = None


BANNER = """
  ┌──────────────────────────────────────────┐
  │       Universal Archive Extractor v3      │
  │   ZIP  RAR  TAR  7Z  GZ  BZ2  ZSTD ...   │
  └──────────────────────────────────────────┘"""

LOCAL_FILE_HEADER_SIG = b"PK\x03\x04"
RAR4_SIG = b"Rar!\x1a\x07\x00"
RAR5_SIG = b"Rar!\x1a\x07\x01\x00"

COMPRESSION_NAMES = {
    0:  "Stored",
    8:  "Deflate",
    9:  "Deflate64",
    12: "BZip2",
    14: "LZMA",
    93: "Zstandard",
    95: "XZ",
    99: "AES",
}

DEFAULT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)
VERIFY_SSL = False

_STOP_EVENT = threading.Event()
_THREAD_LOCAL = threading.local()
_EMIT_LOCK = threading.Lock()
_JSON_MODE = False


def emit_json(payload: dict) -> None:
    if not _JSON_MODE:
        return
    line = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    with _EMIT_LOCK:
        try:
            sys.stdout.write(line + "\n")
            sys.stdout.flush()
        except Exception:
            pass


def log_msg(msg: str, level: str = "info", quiet: bool = False, pbar=None) -> None:
    if _JSON_MODE:
        emit_json({"type": "log", "level": level, "msg": msg})
        return
    if quiet:
        return
    if pbar is not None:
        tqdm.write(msg)
    else:
        print(msg, flush=True)


def _on_signal(signum, frame):
    _STOP_EVENT.set()


try:
    signal.signal(signal.SIGINT, _on_signal)
    signal.signal(signal.SIGTERM, _on_signal)
except Exception:
    pass


def _start_stdin_stop_watcher():
    def _watch():
        try:
            for line in sys.stdin:
                if line.strip().upper() == "STOP":
                    _STOP_EVENT.set()
                    return
        except Exception:
            return
    threading.Thread(target=_watch, daemon=True).start()


def default_workers() -> int:
    cores = os.cpu_count() or 2
    return max(4, min(12, cores * 2))


def make_session() -> requests.Session:
    s = requests.Session()
    s.verify = VERIFY_SSL
    adapter = HTTPAdapter(pool_connections=16, pool_maxsize=16, max_retries=0)
    s.mount("http://", adapter)
    s.mount("https://", adapter)
    s.headers.update({"User-Agent": DEFAULT_UA})
    return s


def get_thread_session() -> requests.Session:
    s = getattr(_THREAD_LOCAL, "session", None)
    if s is None:
        s = make_session()
        _THREAD_LOCAL.session = s
    return s


# ─── Formatting & Path Safety ─────────────────────────────────────────────────

def fmt_size(n: float) -> str:
    for u in ("B", "KB", "MB", "GB", "TB"):
        if abs(n) < 1024:
            return f"{n:.4f} {u}"
        n /= 1024
    return f"{n:.4f} PB"


def fmt_duration(s: float) -> str:
    if s < 60:
        return f"{s:.1f}s"
    m, s = divmod(int(s), 60)
    return f"{m}m {s}s" if m < 60 else f"{m // 60}h {m % 60}m {s}s"


def safe_path(p: Path) -> Path:
    if os.name == "nt":
        p_abs = str(p.resolve())
        if not p_abs.startswith("\\\\?\\"):
            return Path("\\\\?\\" + p_abs)
    return p


def _strip_win_prefix(s: str) -> str:
    return s[4:] if s.startswith("\\\\?\\") else s


def safe_dest_path(output_dir: Path, member_name: str):
    norm = member_name.replace("\\", "/")
    if norm.startswith("/") or (len(norm) >= 2 and norm[1] == ":" and norm[0].isalpha()):
        return None
    parts = [pt for pt in norm.split("/") if pt not in ("", ".")]
    if any(pt == ".." for pt in parts):
        return None
    if not parts:
        return output_dir
    base_abs = os.path.normcase(_strip_win_prefix(str(output_dir.resolve())))
    cand = output_dir.joinpath(*parts)
    cand_abs = os.path.normcase(_strip_win_prefix(str(cand.resolve())))
    if not (cand_abs == base_abs or cand_abs.startswith(base_abs + os.sep)):
        return None
    return safe_path(cand)


def make_archive_id(url: str, total_size: int, extra: str = "") -> str:
    base_url = url.split("?", 1)[0].split("#", 1)[0]
    raw = f"{base_url}|{total_size}|{extra}".encode("utf-8", errors="replace")
    return hashlib.sha1(raw).hexdigest()[:20]


_RUN_META = {
    "url_base": "",
    "orig_url_base": "",
    "archive_name": "",
    "output_dir": "",
    "base_dir": "",
    "subfolder": False,
}

_WIN_RESERVED = {
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}

_ARCHIVE_EXTS = (
    ".tar.gz", ".tar.bz2", ".tar.xz", ".tar.zst",
    ".tgz", ".tbz2", ".txz", ".tzst",
    ".zip", ".7z", ".rar", ".tar", ".gz", ".bz2", ".xz", ".zst",
)


def _base_url(url: str) -> str:
    return (url or "").split("?", 1)[0].split("#", 1)[0].strip()


def _norm_dir(p: Path) -> str:
    return os.path.normcase(_strip_win_prefix(str(p.resolve())))


def get_resume_dir() -> Path:
    if os.name == "nt":
        base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
        d = Path(base) / "AkgXtract" / "resumes"
    else:
        xdg = os.environ.get("XDG_DATA_HOME") or str(Path.home() / ".local" / "share")
        d = Path(xdg) / "akgxtract" / "resumes"
    d.mkdir(parents=True, exist_ok=True)
    return d


def get_resume_path(archive_id: str) -> Path:
    return get_resume_dir() / f"{archive_id}.json"


def _is_dir_alive(path_str: str) -> bool:
    if not path_str:
        return False
    s = _strip_win_prefix(str(path_str))
    if os.name == "nt":
        drv = os.path.splitdrive(s)[0]
        if drv and not os.path.isdir(drv + os.sep):
            return True  # External/USB drive disconnected; keep resume safe
    if not os.path.isdir(s):
        return False
    try:
        with os.scandir(s) as it:
            return next(it, None) is not None
    except Exception:
        return True


def prune_old_resumes(max_age_days: int = 30) -> int:
    removed = 0
    try:
        cutoff = time.time() - (max_age_days * 86400)
        for p in get_resume_dir().glob("*.json"):
            try:
                if p.stat().st_mtime < cutoff:
                    p.unlink()
                    removed += 1
                    continue
                data = json.loads(p.read_text(encoding="utf-8"))
                out_dir = data.get("output_dir", "")
                if not _is_dir_alive(out_dir):
                    p.unlink()
                    removed += 1
            except Exception:
                pass
    except Exception:
        pass
    return removed

def _parse_cd_filename(cd_header: str) -> str:
    if not cd_header:
        return ""
    m = re.search(r"filename\*\s*=\s*[^']*''([^;]+)", cd_header, re.IGNORECASE)
    if m:
        val = urllib.parse.unquote(m.group(1).strip().strip('"'))
        if val:
            return val
    m = re.search(r'filename\s*=\s*"([^"]+)"', cd_header, re.IGNORECASE)
    if m:
        return urllib.parse.unquote_plus(m.group(1).strip())
    m = re.search(r"filename\s*=\s*([^;]+)", cd_header, re.IGNORECASE)
    if m:
        return urllib.parse.unquote_plus(m.group(1).strip().strip('"'))
    return ""


_DOMAIN_TLD_RE = re.compile(
    r"(?<=[A-Za-z0-9]{2})\.(?:com|net|org|io|gg|to|cc|tv|me|info|site|xyz|club|biz|ru|uk|de|fr|pw|pro|online|store|top)$",
    re.IGNORECASE,
)


def _strip_archive_ext(filename: str) -> str:
    name = filename.strip()
    while True:
        prev = name
        m = re.match(r"^(.*?)\.part\d+\.rar$", name, re.IGNORECASE)
        if m and m.group(1).strip():
            name = m.group(1).strip()
            continue
        low = name.lower()
        for ext in _ARCHIVE_EXTS:
            if low.endswith(ext) and len(name) > len(ext):
                name = name[:-len(ext)].strip()
                break
        else:
            cleaned = _DOMAIN_TLD_RE.sub("", name).strip()
            if cleaned:
                name = cleaned
        if name == prev:
            break
    return name

def _sanitize_folder_name(name: str) -> str:
    s = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name)
    s = re.sub(r"(?<!\d)\.|\.(?!\d)", " ", s)
    s = re.sub(r"\s+", " ", s).strip(" .")
    if not s:
        return ""
    if s.upper().split(".", 1)[0] in _WIN_RESERVED:
        s = f"_{s}"
    return s[:120].strip(" .")


def extract_archive_name(url: str, cd_header: str = "", orig_url: str = "") -> str:
    raw = _parse_cd_filename(cd_header)
    if not raw:
        for u in (url, orig_url):
            if not u:
                continue
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(u).query)
            rcd = qs.get("response-content-disposition", [])
            if rcd:
                raw = _parse_cd_filename(rcd[0])
                if raw:
                    break
    if not raw:
        for u in (url, orig_url):
            if not u:
                continue
            base = urllib.parse.unquote(urllib.parse.urlparse(u).path.rsplit("/", 1)[-1])
            low = base.lower()
            if any(low.endswith(ext) for ext in _ARCHIVE_EXTS):
                raw = base
                break
    if raw:
        cleaned = _sanitize_folder_name(_strip_archive_ext(raw))
        if cleaned:
            return cleaned
    short = make_archive_id(url, 0, "name")[:8]
    return f"archive_{short}"


def box(title: str, rows: list, width: int = 48) -> None:
    if _JSON_MODE:
        return
    print(f"\n  ┌{'─' * (width + 2)}┐")
    print(f"  │  {title:<{width}}│")
    print(f"  ├{'─' * (width + 2)}┤")
    for label, value in rows:
        content = f"{label:<14}: {value}"
        print(f"  │  {content:<{width}}│")
    print(f"  └{'─' * (width + 2)}┘", flush=True)


# ─── Tool Locator ─────────────────────────────────────────────────────────────

def _find(name: str):
    base_dir = os.path.dirname(os.path.abspath(__file__))
    candidates = [
        Path(base_dir) / name,
        Path(base_dir) / "Tools used" / name,
        Path(os.path.dirname(sys.executable)) / name,
    ]
    for p in candidates:
        if p.exists():
            return str(p)
    return shutil.which(name)


def find_bsdtar():
    found = _find("bsdtar.exe") or _find("bsdtar")
    if found:
        return found
    if os.name == "nt":
        sys_tar = Path(r"C:\Windows\System32\tar.exe")
        if sys_tar.exists():
            return str(sys_tar)
    return None


# ─── Live Byte Meter & Smooth 1.8s EMA Speed ──────────────────────────────────

class LiveByteMeter:
    """
    Thread-safe live byte counter updated on every 64 KB piece arriving from ANY worker.
    Eliminates 1-2 MB chunk completion stutters on both CLI tqdm and PyWebView UI.
    """
    def __init__(self, start_offset: int, total_size: int):
        self._lock = threading.Lock()
        self.total_size = total_size
        self.base_offset = start_offset
        self.live_bytes = 0
        self.net_bytes = 0
        self.generation = 0
        self._last_t = time.monotonic()
        self._last_net = 0
        self._ema_bps = 0.0

    def add_live(self, delta: int, gen: int) -> None:
        with self._lock:
            if gen != self.generation or delta == 0:
                return
            self.live_bytes = max(0, self.live_bytes + delta)
            self.net_bytes = max(0, self.net_bytes + delta)

    def jump_to(self, new_offset: int) -> int:
        with self._lock:
            self.generation += 1
            self.base_offset = new_offset
            self.live_bytes = 0
            return self.generation

    def snapshot(self) -> tuple:
        with self._lock:
            now = time.monotonic()
            dt = now - self._last_t
            cur_net = self.net_bytes
            if dt >= 0.05:
                delta = max(0, cur_net - self._last_net)
                self._last_t = now
                self._last_net = cur_net
                inst = delta / dt
                alpha = 1.0 - math.exp(-dt / 1.8)
                self._ema_bps = inst if self._ema_bps == 0.0 else (self._ema_bps + alpha * (inst - self._ema_bps))
            done = self.base_offset + self.live_bytes
            if self.total_size > 0:
                done = min(self.total_size, done)
            return done, cur_net, int(self._ema_bps)


# ─── RAR Helpers & On-the-Fly Header Tracker ──────────────────────────────────

def _vint(buf, pos):
    result = 0
    shift = 0
    ln = len(buf)
    while pos < ln:
        b = buf[pos]
        pos += 1
        result |= (b & 0x7F) << shift
        if not (b & 0x80):
            return result, pos
        shift += 7
        if shift > 63:
            raise ValueError("bad vint")
    raise ValueError("vint truncated")


def find_rar_sig(data: bytes, allow_sfx: bool = False):
    if data.startswith(RAR5_SIG):
        return "rar5", 0
    if data.startswith(RAR4_SIG):
        return "rar4", 0
    if allow_sfx and data.startswith(b"MZ"):
        idx5 = data.find(RAR5_SIG)
        idx4 = data.find(RAR4_SIG)
        cands = []
        if idx5 >= 0:
            cands.append((idx5, "rar5"))
        if idx4 >= 0:
            cands.append((idx4, "rar4"))
        if cands:
            cands.sort()
            return cands[0][1], cands[0][0]
    return None, 0


def rar_slice_wrapper(fmt: str, is_solid: bool) -> bytes:
    if fmt == "rar5":
        mb = bytes([1, 0, 4 if is_solid else 0])
        crc = zlib.crc32(bytes([len(mb)]) + mb) & 0xFFFFFFFF
        return RAR5_SIG + struct.pack("<I", crc) + bytes([len(mb)]) + mb
    if fmt == "rar4":
        mb = struct.pack("<BHHHI", 0x73, 0x0008 if is_solid else 0, 13, 0, 0)
        crc = zlib.crc32(mb) & 0xFFFF
        return RAR4_SIG + struct.pack("<H", crc) + mb
    return b""


class RarCheckpointTracker:
    """Zero-overhead RAR4/RAR5 header parser. Skips file payloads in O(1)."""
    def __init__(self, fmt: str, start_pos: int, skip_initial: int = 0, archive_solid: bool = False):
        self.fmt = fmt
        self.pos = start_pos
        self.skip_remaining = skip_initial
        self.hdr_buf = bytearray()
        self.hdr_start = start_pos
        self.enabled = True
        self.archive_solid = archive_solid
        self.encrypted_headers = False
        self.last_safe_hpos = None
        self.first_file_hpos = None
        self.files_seen = 0
        self.uncompressed_seen = 0
        self.solid_files_seen = 0
        self.eoa_seen = False

    def _needed_bytes(self) -> int:
        blen = len(self.hdr_buf)
        if self.fmt == "rar5":
            if blen < 8:
                return 8
            try:
                hsize, p = _vint(self.hdr_buf, 4)
            except ValueError:
                if blen < 16:
                    return 16
                raise
            total = p + hsize
            if hsize == 0 or total > 2 * 1024 * 1024:
                raise ValueError(f"implausible RAR5 header size {hsize}")
            return total
        if blen < 7:
            return 7
        hsize = struct.unpack_from("<H", self.hdr_buf, 5)[0]
        if hsize < 7:
            raise ValueError(f"implausible RAR4 header size {hsize}")
        return hsize

    def _consume_rar5(self, blk: bytes, hstart: int):
        hsize, p = _vint(blk, 4)
        total = p + hsize
        stored_crc = struct.unpack_from("<I", blk, 0)[0]
        if (zlib.crc32(blk[4:total]) & 0xFFFFFFFF) != stored_crc:
            self.enabled = False
            return
        htype, pos = _vint(blk, p)
        hflags, pos = _vint(blk, pos)
        if hflags & 0x1:
            _extra, pos = _vint(blk, pos)
        data_size = 0
        if hflags & 0x2:
            data_size, pos = _vint(blk, pos)

        if htype == 1:
            aflags, _ = _vint(blk, pos)
            self.archive_solid = bool(aflags & 0x4)
        elif htype == 2:
            fflags, pos = _vint(blk, pos)
            unp_size, pos = _vint(blk, pos)
            _attr, pos = _vint(blk, pos)
            if fflags & 0x2:
                pos += 4
            if fflags & 0x4:
                pos += 4
            comp, pos = _vint(blk, pos)
            is_dir = bool(fflags & 0x1)
            is_solid = bool(comp & 0x40)
            is_split = bool(hflags & 0x4) or bool(hflags & 0x8)
            if not is_dir:
                self.files_seen += 1
                self.uncompressed_seen += unp_size
                if self.first_file_hpos is None:
                    self.first_file_hpos = hstart
                if is_solid:
                    self.solid_files_seen += 1
                elif not is_split:
                    self.last_safe_hpos = hstart
        elif htype == 4:
            self.encrypted_headers = True
            self.enabled = False
            return
        elif htype == 5:
            self.eoa_seen = True
            self.enabled = False
            return

        self.skip_remaining = data_size

    def _consume_rar4(self, blk: bytes, hstart: int):
        hsize = len(blk)
        stored_crc, htype, hflags, _hs = struct.unpack_from("<HBHH", blk, 0)
        crc_ok = (zlib.crc32(blk[2:hsize]) & 0xFFFF) == stored_crc
        if not crc_ok and htype in (0x73, 0x74):
            self.enabled = False
            return
        add = struct.unpack_from("<I", blk, 7)[0] if (hflags & 0x8000 and hsize >= 11) else 0

        if htype == 0x73:
            self.archive_solid = bool(hflags & 0x8)
            if hflags & 0x80:
                self.encrypted_headers = True
                self.enabled = False
                return
        elif htype == 0x74 and hsize >= 32:
            pack, unp = struct.unpack_from("<II", blk, 7)
            if (hflags & 0x100) and hsize >= 40:
                hp, hu = struct.unpack_from("<II", blk, 32)
                pack |= hp << 32
                unp |= hu << 32
            add = pack
            is_dir = (hflags & 0xE0) == 0xE0
            is_solid = bool(hflags & 0x10)
            is_split = bool(hflags & 0x1) or bool(hflags & 0x2)
            if not is_dir:
                self.files_seen += 1
                self.uncompressed_seen += unp
                if self.first_file_hpos is None:
                    self.first_file_hpos = hstart
                if is_solid:
                    self.solid_files_seen += 1
                elif not is_split:
                    self.last_safe_hpos = hstart
        elif htype == 0x7B:
            self.eoa_seen = True
            self.enabled = False
            return

        self.skip_remaining = add

    def feed(self, chunk: bytes):
        if not self.enabled or not chunk:
            return
        view = memoryview(chunk)
        i = 0
        n = len(view)
        while i < n and self.enabled:
            if self.skip_remaining > 0:
                take = min(self.skip_remaining, n - i)
                self.skip_remaining -= take
                self.pos += take
                i += take
                continue
            if not self.hdr_buf:
                self.hdr_start = self.pos
            try:
                need = self._needed_bytes()
            except Exception:
                self.enabled = False
                return
            take = min(need - len(self.hdr_buf), n - i)
            self.hdr_buf.extend(view[i:i + take])
            self.pos += take
            i += take
            if len(self.hdr_buf) >= need:
                try:
                    need = self._needed_bytes()
                except Exception:
                    self.enabled = False
                    return
                if len(self.hdr_buf) < need:
                    continue
                blk = bytes(self.hdr_buf)
                hstart = self.hdr_start
                self.hdr_buf.clear()
                try:
                    if self.fmt == "rar5":
                        self._consume_rar5(blk, hstart)
                    else:
                        self._consume_rar4(blk, hstart)
                except Exception:
                    self.enabled = False
                    return

    def is_single_solid_block(self) -> bool:
        return (
            self.files_seen >= 3
            and self.solid_files_seen == self.files_seen - 1
            and self.last_safe_hpos == self.first_file_hpos
        )


# ─── Single-Request Remote Probe ──────────────────────────────────────────────

def probe_remote(url: str) -> dict:
    info = {
        "url": url,
        "orig_url": url,
        "type": "unknown",
        "size": 0,
        "supports_range": False,
        "sfx_base": 0,
        "name": "",
    }
    ct_hdr = ""
    cd_hdr = ""
    cd_raw = ""
    sess = get_thread_session()
    try:
        r = sess.get(
            url,
            headers={"Range": "bytes=0-15", "Accept-Encoding": "identity"},
            stream=True,
            allow_redirects=True,
            timeout=(15, 25),
        )
        try:
            info["url"] = r.url or url
            if r.status_code == 206:
                info["supports_range"] = True
                cr = r.headers.get("Content-Range", "")
                tail = cr.rsplit("/", 1)[-1].strip()
                if tail.isdigit():
                    info["size"] = int(tail)
            elif r.status_code == 200:
                cl = r.headers.get("Content-Length", "")
                if cl.isdigit():
                    info["size"] = int(cl)
            chunk = b""
            for part in r.iter_content(64):
                if part:
                    chunk += part
                    if len(chunk) >= 16:
                        break
        finally:
            r.close()

        cd_raw = r.headers.get("Content-Disposition", "") or ""
        ct_hdr = (r.headers.get("Content-Type", "") or "").lower()
        cd_hdr = cd_raw.lower()
        info["name"] = extract_archive_name(info["url"], cd_raw, url)

        if chunk[:6] == b"7z\xbc\xaf\x27\x1c":
            info["type"] = "7z"
            return info

        if chunk[:4] in (b"PK\x03\x04", b"PK\x05\x06", b"PK\x07\x08"):
            info["type"] = "zip"
            return info

        rfmt, base = find_rar_sig(chunk, allow_sfx=False)
        if rfmt:
            info["type"] = rfmt
            info["sfx_base"] = base
            return info

        if chunk.startswith(b"MZ") and info["supports_range"] and info["size"] > 1024:
            sr = sess.get(
                info["url"],
                headers={
                    "Range": f"bytes=0-{min(1024 * 1024, info['size']) - 1}",
                    "Accept-Encoding": "identity",
                },
                stream=True,
                timeout=(15, 25),
            )
            try:
                if sr.status_code == 206:
                    sfx_head = b"".join(sr.iter_content(65536))
                    rfmt, base = find_rar_sig(sfx_head, allow_sfx=True)
                    if rfmt:
                        info["type"] = rfmt
                        info["sfx_base"] = base
                        return info
            finally:
                sr.close()
    except Exception:
        pass

    if not info["name"]:
        info["name"] = extract_archive_name(info["url"], cd_raw, url)
    url_l = info["url"].lower().split("?", 1)[0]
    if url_l.endswith(".zip"):
        info["type"] = "zip"
    elif url_l.endswith(".rar"):
        info["type"] = "rar"
    elif url_l.endswith(".7z") or "7z" in ct_hdr or ".7z" in cd_hdr:
        info["type"] = "7z"
    elif ".tar" in url_l or url_l.endswith((".tgz", ".tbz2", ".txz", ".gz", ".bz2", ".xz", ".zst")):
        info["type"] = "tar"
    return info

# ─── High-Speed Parallel Sliding-Window Stream Reader ─────────────────────────

def _parse_content_range_start(header_val: str):
    if not header_val.lower().startswith("bytes "):
        return None
    try:
        span = header_val[6:].split("/", 1)[0].strip()
        return int(span.split("-", 1)[0])
    except Exception:
        return None


class ParallelRangeStream:
    """
    Parallel HTTP 206 Range sliding-window streamer (1 MB chunks, 64 KB live byte reporting).
    Falls back cleanly to single-connection streaming when Range/Content-Length unavailable.
    """
    def __init__(self, url: str, total_size: int, start_offset: int = 0,
                 workers: int = 1, supports_range: bool = True,
                 chunk_size: int = 1024 * 1024, max_retries: int = 8,
                 meter: LiveByteMeter = None, stop_event=None, quiet: bool = False):
        self.url = url
        self.total_size = total_size
        self.workers = max(1, workers)
        self.supports_range = supports_range
        self.chunk_size = chunk_size
        self.max_retries = max_retries
        self.meter = meter or LiveByteMeter(start_offset, total_size)
        self.stop_event = stop_event or _STOP_EVENT
        self.quiet = quiet

        self.logical_pos = start_offset
        self._cur = b""
        self._cur_off = 0
        self._eof = False

        self._use_parallel = (
            self.supports_range
            and self.total_size > 0
            and self.workers > 1
            and (self.total_size - start_offset) > self.chunk_size
        )
        self._executor = None
        self._inflight = {}
        self._next_fetch_off = start_offset
        self._next_emit_idx = 0
        self._next_submit_idx = 0
        self._single_resp = None
        self._single_iter = None
        self._single_pos = start_offset
        self._gen = self.meter.generation

        if self._use_parallel:
            self._init_parallel(start_offset)
        else:
            self._connect_single(start_offset)

    def _init_parallel(self, start_offset: int):
        self._close_parallel()
        self._executor = ThreadPoolExecutor(max_workers=self.workers)
        self._inflight = {}
        self._next_fetch_off = start_offset
        self._next_emit_idx = 0
        self._next_submit_idx = 0
        self._eof = start_offset >= self.total_size
        self._fill_window()

    def _close_parallel(self):
        for fut in self._inflight.values():
            fut.cancel()
        self._inflight.clear()
        if self._executor is not None:
            self._executor.shutdown(wait=False, cancel_futures=True)
            self._executor = None

    def _close_single(self):
        if self._single_resp is not None:
            try:
                self._single_resp.close()
            except Exception:
                pass
            self._single_resp = None
            self._single_iter = None

    def close(self):
        self._close_parallel()
        self._close_single()

    def seek_to(self, new_offset: int):
        if new_offset == self.logical_pos:
            return
        if not self.supports_range and new_offset > self.logical_pos:
            rem = new_offset - self.logical_pos
            while rem > 0:
                b = self.read_exact(min(256 * 1024, rem))
                if not b:
                    break
                rem -= len(b)
            return
        self._cur = b""
        self._cur_off = 0
        self.logical_pos = new_offset
        self._gen = self.meter.jump_to(new_offset)
        self._eof = bool(self.total_size and new_offset >= self.total_size)
        if self._use_parallel:
            self._init_parallel(new_offset)
        else:
            self._connect_single(new_offset)

    def _fetch_range_chunk(self, start: int, length: int, gen: int) -> bytes:
        end = start + length - 1
        backoff = 1.0
        last_err = None
        for attempt in range(self.max_retries):
            if self.stop_event.is_set():
                raise InterruptedError("Stopped by user")
            resp = None
            attempt_bytes = 0
            try:
                sess = get_thread_session()
                resp = sess.get(
                    self.url,
                    headers={"Range": f"bytes={start}-{end}", "Accept-Encoding": "identity"},
                    stream=True,
                    timeout=(15, 45),
                )
                if resp.status_code in (401, 403, 404, 410, 416):
                    raise ValueError(f"Permanent HTTP {resp.status_code} at offset {start}")
                if resp.status_code == 200:
                    raise ValueError(f"Server ignored Range header (returned HTTP 200) at offset {start}")
                if resp.status_code in (429, 503):
                    ra = resp.headers.get("Retry-After", "")
                    wait = min(15.0, float(ra)) if ra.isdigit() else backoff
                    raise OSError(f"HTTP {resp.status_code} (rate-limited/unavailable), retry in {wait:.0f}s")
                if resp.status_code != 206:
                    raise OSError(f"HTTP {resp.status_code} (expected 206)")
                cr_start = _parse_content_range_start(resp.headers.get("Content-Range", ""))
                if cr_start is not None and cr_start != start:
                    raise ValueError(f"Mismatched Content-Range start {cr_start} != {start}")
                buf = bytearray()
                for part in resp.iter_content(64 * 1024):
                    if self.stop_event.is_set():
                        raise InterruptedError("Stopped by user")
                    if part:
                        buf.extend(part)
                        n = len(part)
                        attempt_bytes += n
                        self.meter.add_live(n, gen)
                if len(buf) < length:
                    raise OSError(f"Short read at {start}: got {len(buf)}/{length}")
                if len(buf) > length:
                    self.meter.add_live(-(len(buf) - length), gen)
                return bytes(buf[:length])
            except (InterruptedError, ValueError):
                if attempt_bytes:
                    self.meter.add_live(-attempt_bytes, gen)
                raise
            except Exception as e:
                if attempt_bytes:
                    self.meter.add_live(-attempt_bytes, gen)
                last_err = e
                if attempt + 1 >= self.max_retries:
                    break
                log_msg(f"[WARN] Chunk @{fmt_size(start)} retry {attempt + 1}/{self.max_retries}: {e}", "warn", self.quiet)
                if self.stop_event.wait(backoff):
                    raise InterruptedError("Stopped by user")
                backoff = min(15.0, backoff * 2)
            finally:
                if resp is not None:
                    try:
                        resp.close()
                    except Exception:
                        pass
        raise ConnectionError(f"Failed range {start}-{end} after {self.max_retries} retries: {last_err}")

    def _fill_window(self):
        if not self._executor:
            return
        max_inflight = min(self.workers + 6, 20)
        while self._next_fetch_off < self.total_size and len(self._inflight) < max_inflight:
            length = min(self.chunk_size, self.total_size - self._next_fetch_off)
            self._inflight[self._next_submit_idx] = self._executor.submit(
                self._fetch_range_chunk, self._next_fetch_off, length, self._gen
            )
            self._next_fetch_off += length
            self._next_submit_idx += 1

    def _connect_single(self, offset: int):
        self._close_single()
        self._single_pos = offset
        backoff = 1.0
        for attempt in range(self.max_retries):
            if self.stop_event.is_set():
                raise InterruptedError("Stopped by user")
            resp = None
            try:
                sess = get_thread_session()
                hdrs = {"Accept-Encoding": "identity"}
                if offset > 0:
                    hdrs["Range"] = f"bytes={offset}-"
                resp = sess.get(self.url, headers=hdrs, stream=True, timeout=(15, 45))
                if resp.status_code in (401, 403, 404, 410, 416):
                    raise ValueError(f"Permanent HTTP {resp.status_code}")
                if offset > 0 and resp.status_code != 206:
                    raise ValueError(f"Server returned HTTP {resp.status_code} on Range resume (expected 206)")
                if offset == 0 and resp.status_code not in (200, 206):
                    raise OSError(f"HTTP {resp.status_code}")
                self._single_resp = resp
                self._single_iter = resp.iter_content(64 * 1024)
                return
            except (InterruptedError, ValueError):
                if resp is not None:
                    try:
                        resp.close()
                    except Exception:
                        pass
                raise
            except Exception as e:
                if resp is not None:
                    try:
                        resp.close()
                    except Exception:
                        pass
                if attempt + 1 >= self.max_retries:
                    raise ConnectionError(f"Stream connect failed after {self.max_retries} retries: {e}")
                log_msg(f"[WARN] Connection dropped at {fmt_size(offset)}. Reconnecting in {backoff:.0f}s... ({e})", "warn", self.quiet)
                if self.stop_event.wait(backoff):
                    raise InterruptedError("Stopped by user")
                backoff = min(15.0, backoff * 2)

    def _pull_chunk(self) -> bytes:
        if self._eof:
            return b""
        if self._use_parallel:
            if self._next_emit_idx not in self._inflight:
                self._eof = True
                return b""
            fut = self._inflight.pop(self._next_emit_idx)
            self._next_emit_idx += 1
            self._fill_window()
            return fut.result()

        while True:
            if self.stop_event.is_set():
                raise InterruptedError("Stopped by user")
            try:
                chunk = next(self._single_iter)
                if not chunk:
                    raise StopIteration
                self._single_pos += len(chunk)
                self.meter.add_live(len(chunk), self._gen)
                return chunk
            except StopIteration:
                if not self.total_size or self._single_pos >= self.total_size:
                    self._eof = True
                    return b""
                if not self.supports_range:
                    raise ConnectionError(f"Stream ended early at {self._single_pos}/{self.total_size} (no Range support)")
                self._connect_single(self._single_pos)
            except requests.exceptions.RequestException:
                if self.total_size and self._single_pos >= self.total_size:
                    self._eof = True
                    return b""
                if not self.supports_range:
                    raise
                self._connect_single(self._single_pos)

    def read_some(self, max_bytes: int = 512 * 1024) -> bytes:
        if self._cur_off >= len(self._cur):
            nxt = self._pull_chunk()
            if not nxt:
                return b""
            self._cur = nxt
            self._cur_off = 0
        take = min(max_bytes, len(self._cur) - self._cur_off)
        out = self._cur[self._cur_off:self._cur_off + take]
        self._cur_off += take
        self.logical_pos += take
        return out

    def read_exact(self, n: int) -> bytes:
        if n <= 0:
            return b""
        parts = []
        got = 0
        while got < n:
            b = self.read_some(n - got)
            if not b:
                break
            parts.append(b)
            got += len(b)
        return parts[0] if len(parts) == 1 else b"".join(parts)

    def skip_bytes(self, n: int) -> int:
        skipped = 0
        while skipped < n:
            b = self.read_some(min(512 * 1024, n - skipped))
            if not b:
                break
            skipped += len(b)
        return skipped


# ─── Resume Checkpoint Helpers ────────────────────────────────────────────────

def load_resume(resume_file: Path, expected_id: str, output_dir: Path = None):
    if not resume_file.exists():
        return None
    try:
        raw = resume_file.read_text(encoding="utf-8").strip()
        if not raw or not raw.startswith("{"):
            return None
        data = json.loads(raw)
        if data.get("archive_id") and data.get("archive_id") != expected_id:
            return None
        if output_dir is not None:
            saved_out = data.get("output_dir", "")
            if not saved_out:
                return None
            if _norm_dir(Path(saved_out)) != _norm_dir(output_dir):
                return None
        return data
    except Exception:
        return None


def save_resume(resume_file: Path, payload: dict) -> None:
    try:
        merged = dict(payload)
        merged.setdefault("updated_at", int(time.time()))
        for k, v in _RUN_META.items():
            if v:
                merged.setdefault(k, v)
        resume_file.parent.mkdir(parents=True, exist_ok=True)
        tmp = resume_file.with_suffix(resume_file.suffix + ".tmp")
        tmp.write_text(json.dumps(merged, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, resume_file)
    except Exception:
        pass

# ─── Smooth Telemetry Emitter Thread ──────────────────────────────────────────

def start_telemetry_thread(meter: LiveByteMeter, state_fn, quiet: bool, pbar=None):
    stop_ev = threading.Event()

    def _loop():
        last_cli_done = meter.base_offset
        while not stop_ev.wait(0.08):
            done, _net, speed_bps = meter.snapshot()
            st = state_fn()
            total = meter.total_size
            out_bytes = st.get("out", 0)
            ratio = (out_bytes / done) if (done > 0 and out_bytes > 0) else 1.0
            est_total = int(total * ratio) if total > 0 else out_bytes
            eta_s = int((total - done) / speed_bps) if (total > 0 and speed_bps > 0 and done < total) else None
            pct = round((done / total) * 100.0, 2) if total > 0 else 0.0

            if _JSON_MODE:
                emit_json({
                    "type": "progress",
                    "pct": min(100.0, max(0.0, pct)),
                    "done": done,
                    "total": total,
                    "speed_bps": speed_bps,
                    "eta_s": eta_s,
                    "out": out_bytes,
                    "ratio": round(ratio, 4),
                    "est_total": est_total,
                    "files_done": st.get("files_done", 0),
                    "files_total": st.get("files_total"),
                    "safe_offset": st.get("safe_offset", 0),
                })
            elif pbar is not None and not quiet:
                delta = done - last_cli_done
                if delta > 0:
                    pbar.update(delta)
                    last_cli_done = done
                pbar.set_postfix_str(
                    f"Out: {fmt_size(out_bytes)} | Ratio: {ratio:.4f}x | Est. Total: {fmt_size(est_total)}",
                    refresh=False,
                )

    t = threading.Thread(target=_loop, daemon=True)
    t.start()
    return stop_ev, t


# ─── ZIP Mode: Index-First Parallel Range Stream ──────────────────────────────

def _make_zip_decompressor(method: int):
    if method == 0:
        return None
    if method == 8:
        return zlib.decompressobj(-15)
    if method == 9 and HAS_DEFLATE64:
        return zipfile._get_decompressor(9)
    if method == 12:
        return bz2.BZ2Decompressor()
    if method == 93:
        if zstd is None:
            raise RuntimeError("Zstandard required. Run: pip install zstandard")
        return zstd.ZstdDecompressor().decompressobj()
    raise RuntimeError(f"Unsupported compression method {method} ({COMPRESSION_NAMES.get(method, 'unknown')})")


def _find_local_header_resync(reader: ParallelRangeStream, first_bytes: bytes, max_scan: int = 65536):
    buf = bytearray(first_bytes)
    scanned = 0
    while scanned < max_scan:
        idx = buf.find(LOCAL_FILE_HEADER_SIG)
        if idx >= 0:
            if len(buf) - idx < 30:
                buf.extend(reader.read_exact(30 - (len(buf) - idx)))
            if len(buf) - idx >= 30:
                return bytes(buf[idx:idx + 30])
            return None
        extra = reader.read_exact(4096)
        if not extra:
            return None
        scanned += len(extra)
        del buf[:-3]
        buf.extend(extra)
    return None


def extract_zip_index_stream(probe: dict, output_dir: Path, skip_existing: bool,
                             workers: int, max_retries: int, quiet: bool) -> None:
    url = probe["url"]
    compressed_total = probe["size"]
    supports_range = probe["supports_range"]

    eff_w = workers if (supports_range and compressed_total > 1024 * 1024) else 1
    if not _JSON_MODE and not quiet:
        print(f"\n  Mode    : ZIP (Index-First Parallel {eff_w}x Stream + CRC32 + Resume)")
    log_msg("[*] Reading master Central Directory index upfront...", "info", quiet)

    try:
        sess = make_session()
        with RemoteZip(
            url, session=sess, initial_buffer_size=512 * 1024,
            support_suffix_range=False, headers={"User-Agent": DEFAULT_UA},
        ) as rz:
            raw_entries = rz.infolist()
            entries = sorted(raw_entries, key=lambda e: e.header_offset)
    except Exception as e:
        msg = f"Failed to fetch ZIP index: {e}"
        if _JSON_MODE:
            emit_json({"type": "log", "level": "err", "msg": f"[ERROR] {msg}"})
            emit_json({"type": "done", "status": "error", "code": 1, "files_done": 0, "files_total": 0,
                       "downloaded": 0, "extracted": 0, "ratio": 0.0, "elapsed_s": 0.0, "speed_bps": 0,
                       "output_dir": str(output_dir)})
            sys.exit(1)
        sys.exit(f"\n  [ERROR] {msg}\n")

    files_to_get = [e for e in entries if not e.filename.endswith("/")]
    total_uncompressed = sum(e.file_size for e in files_to_get)
    archive_id = make_archive_id(url, compressed_total, str(len(files_to_get)))
    resume_file = get_resume_path(archive_id)
    emit_json({"type": "index", "files": len(files_to_get), "uncompressed": total_uncompressed})

    start_entry_idx = 0
    start_offset = 0
    total_bytes_uncompressed = 0
    files_done = 0

    if skip_existing:
        saved = load_resume(resume_file, archive_id, output_dir)
        if saved and saved.get("type") == "zip":
            if saved.get("complete"):
                log_msg("[*] Archive was already fully extracted according to saved resume state.", "ok", quiet)
                start_entry_idx = len(entries)
                start_offset = compressed_total
                total_bytes_uncompressed = saved.get("extracted_bytes", total_uncompressed)
                files_done = len(files_to_get)
            else:
                saved_offset = int(saved.get("next_offset", 0))
                total_bytes_uncompressed = int(saved.get("extracted_bytes", 0))
                files_done = int(saved.get("files_done", 0))
                matched = False
                for idx, e in enumerate(entries):
                    if e.header_offset >= saved_offset:
                        start_entry_idx = idx
                        start_offset = e.header_offset
                        matched = True
                        break
                if not matched and saved_offset > 0 and entries:
                    start_entry_idx = len(entries)
                    start_offset = compressed_total
                if start_offset > 0:
                    emit_json({"type": "resume", "offset": start_offset, "files": files_done, "fmt": "zip"})
                    log_msg(f"[*] Resuming directly from file #{files_done + 1} ({fmt_size(start_offset)} skipped)...", "ckpt", quiet)

    if not _JSON_MODE and not quiet:
        print(f"  Archive : {fmt_size(compressed_total)} compressed")
        print(f"  Files   : {len(files_to_get):,} files ({fmt_size(total_uncompressed)} uncompressed)")
        print(f"  Output  : {output_dir}\n", flush=True)

    t0 = time.monotonic()
    meter = LiveByteMeter(start_offset=start_offset, total_size=compressed_total)
    pbar = None
    if not _JSON_MODE:
        pbar = tqdm(
            total=compressed_total if compressed_total > 0 else None,
            unit="B", unit_scale=True, unit_divisor=1024,
            colour="cyan", desc="  Extracting", leave=True, disable=quiet,
            mininterval=0.1, smoothing=0.15,
            bar_format="{desc}: {percentage:3.0f}%|{bar}| {n_fmt}/{total_fmt} [{elapsed}<{remaining}, {rate_fmt}{postfix}]"
            if compressed_total > 0 else "{desc}: {n_fmt} [{elapsed}, {rate_fmt}{postfix}]",
        )
        if start_offset > 0:
            pbar.update(start_offset)

    next_resume_offset = start_offset
    shared = {"out": total_bytes_uncompressed, "files_done": files_done,
              "files_total": len(files_to_get), "safe_offset": next_resume_offset}
    em_stop, em_thread = start_telemetry_thread(meter, lambda: shared, quiet, pbar)

    reader = None
    has_errors = False
    stopped = False
    last_save_ts = 0.0

    def _flush_resume(complete: bool = False):
        payload = {
            "version": 3, "type": "zip", "archive_id": archive_id,
            "total_size": compressed_total,
            "next_offset": compressed_total if complete else next_resume_offset,
            "extracted_bytes": total_bytes_uncompressed,
            "files_done": files_done,
            "complete": complete,
        }
        save_resume(resume_file, payload)
        if not complete:
            emit_json({"type": "checkpoint", "files": files_done, "offset": next_resume_offset})

    try:
        if start_entry_idx < len(entries):
            reader = ParallelRangeStream(
                url, compressed_total, start_offset=start_offset,
                workers=workers, supports_range=supports_range,
                chunk_size=1024 * 1024, max_retries=max_retries,
                meter=meter, stop_event=_STOP_EVENT, quiet=quiet,
            )

        for i in range(start_entry_idx, len(entries)):
            if _STOP_EVENT.is_set():
                stopped = True
                break
            entry = entries[i]
            fname = entry.filename
            dest = safe_dest_path(output_dir, fname)
            if dest is None:
                log_msg(f"[SKIP] Unsafe path blocked (zip-slip): {fname}", "warn", quiet, pbar)
                has_errors = True
                continue

            if fname.endswith("/"):
                dest.mkdir(parents=True, exist_ok=True)
                continue

            next_hdr_off = entries[i + 1].header_offset if (i + 1 < len(entries)) else compressed_total

            if skip_existing and dest.exists():
                try:
                    if dest.stat().st_size == entry.file_size:
                        files_done += 1
                        total_bytes_uncompressed += entry.file_size
                        next_resume_offset = next_hdr_off
                        shared["out"] = total_bytes_uncompressed
                        shared["files_done"] = files_done
                        shared["safe_offset"] = next_resume_offset
                        if next_hdr_off > reader.logical_pos and supports_range:
                            reader.seek_to(next_hdr_off)
                        else:
                            reader.skip_bytes(max(0, next_hdr_off - reader.logical_pos))
                        now = time.monotonic()
                        if now - last_save_ts >= 1.5:
                            _flush_resume(False)
                            last_save_ts = now
                        continue
                except OSError:
                    pass

            gap = entry.header_offset - reader.logical_pos
            if gap > 0:
                if gap > 256 * 1024 and supports_range:
                    reader.seek_to(entry.header_offset)
                else:
                    reader.skip_bytes(gap)
            elif gap < 0 and supports_range:
                reader.seek_to(entry.header_offset)

            hdr = reader.read_exact(30)
            if len(hdr) < 30:
                log_msg(f"[ERROR] Unexpected EOF reading header for {fname}", "err", quiet, pbar)
                has_errors = True
                break
            if hdr[:4] != LOCAL_FILE_HEADER_SIG:
                log_msg(f"[WARN] Header offset shift at {fname}, scanning forward...", "warn", quiet, pbar)
                resynced = _find_local_header_resync(reader, hdr)
                if not resynced:
                    log_msg(f"[ERROR] Could not resynchronize header at {fname}", "err", quiet, pbar)
                    has_errors = True
                    break
                hdr = resynced

            fname_len, extra_len = struct.unpack_from("<HH", hdr, 26)
            if fname_len + extra_len > 0:
                reader.skip_bytes(fname_len + extra_len)

            comp_size = entry.compress_size
            if entry.flag_bits & 0x1:
                log_msg(f"[FAIL] {fname}: Encrypted (password required)", "err", quiet, pbar)
                if supports_range and next_hdr_off > reader.logical_pos:
                    reader.seek_to(next_hdr_off)
                else:
                    reader.skip_bytes(comp_size)
                next_resume_offset = next_hdr_off
                has_errors = True
                continue

            try:
                decompressor = _make_zip_decompressor(entry.compress_type)
            except Exception as e:
                log_msg(f"[FAIL] {fname}: {e}", "err", quiet, pbar)
                if supports_range and next_hdr_off > reader.logical_pos:
                    reader.seek_to(next_hdr_off)
                else:
                    reader.skip_bytes(comp_size)
                next_resume_offset = next_hdr_off
                has_errors = True
                continue

            dest.parent.mkdir(parents=True, exist_ok=True)
            bytes_left = comp_size
            written = 0
            crc = 0

            with open(dest, "wb", buffering=1024 * 1024) as f:
                while bytes_left > 0:
                    if _STOP_EVENT.is_set():
                        stopped = True
                        break
                    take = min(512 * 1024, bytes_left)
                    chunk = reader.read_exact(take)
                    if not chunk:
                        break
                    bytes_left -= len(chunk)
                    out = decompressor.decompress(chunk) if decompressor else chunk
                    if out:
                        f.write(out)
                        crc = zlib.crc32(out, crc)
                        written += len(out)
                        shared["out"] = total_bytes_uncompressed + written

                if not stopped and decompressor and hasattr(decompressor, "flush"):
                    out = decompressor.flush()
                    if out:
                        f.write(out)
                        crc = zlib.crc32(out, crc)
                        written += len(out)

            if stopped:
                try:
                    dest.unlink(missing_ok=True)
                except Exception:
                    pass
                break

            if bytes_left > 0 or ((crc & 0xFFFFFFFF) != (entry.CRC & 0xFFFFFFFF)):
                log_msg(f"[FAIL] {fname}: CRC32 mismatch or truncated stream", "err", quiet, pbar)
                try:
                    dest.unlink(missing_ok=True)
                except Exception:
                    pass
                has_errors = True
                continue

            files_done += 1
            total_bytes_uncompressed += written
            next_resume_offset = next_hdr_off
            shared["out"] = total_bytes_uncompressed
            shared["files_done"] = files_done
            shared["safe_offset"] = next_resume_offset

            now = time.monotonic()
            if now - last_save_ts >= 1.5:
                _flush_resume(False)
                last_save_ts = now

    except InterruptedError:
        stopped = True
    except Exception as e:
        log_msg(f"[STREAM ERROR] {e}", "err", quiet, pbar)
        has_errors = True
    finally:
        em_stop.set()
        em_thread.join(timeout=1.0)
        if reader is not None:
            final_pos = reader.logical_pos
            reader.close()
        else:
            final_pos = start_offset
        if pbar is not None:
            pbar.close()

    done_snap, downloaded, _ = meter.snapshot()
    elapsed = max(0.001, time.monotonic() - t0)
    speed = int(downloaded / elapsed)
    ok = (not has_errors) and (not stopped)
    ratio = round(total_bytes_uncompressed / max(1, final_pos), 4) if final_pos else 0.0

    if ok:
        if resume_file.exists():
            try:
                resume_file.unlink()
            except Exception:
                pass
    else:
        _flush_resume(False)

    status_str = "ok" if ok else ("paused" if stopped else "error")
    emit_json({
        "type": "progress",
        "pct": 100.0 if ok else (round(min(100.0, (done_snap / compressed_total) * 100.0), 2) if compressed_total > 0 else 0.0),
        "done": compressed_total if ok else done_snap,
        "total": compressed_total,
        "speed_bps": speed,
        "eta_s": 0 if ok else None,
        "out": total_bytes_uncompressed,
        "ratio": ratio,
        "est_total": total_bytes_uncompressed if ok else int(compressed_total * ratio),
        "files_done": files_done,
        "files_total": len(files_to_get),
        "safe_offset": next_resume_offset,
    })
    emit_json({
        "type": "done",
        "status": status_str,
        "resumable": bool(stopped and next_resume_offset > 0),
        "code": 0 if (ok or stopped) else 1,
        "files_done": files_done,
        "files_total": len(files_to_get),
        "downloaded": downloaded,
        "extracted": total_bytes_uncompressed,
        "ratio": ratio,
        "elapsed_s": round(elapsed, 2),
        "speed_bps": speed,
        "output_dir": str(output_dir),
    })

    box("  Extraction Complete" if ok else ("  Paused (Resumable)" if stopped else "  Finished with errors"), [
        ("Status", "OK" if ok else ("PAUSED" if stopped else "ERROR")),
        ("Files", f"{files_done:,} / {len(files_to_get):,}"),
        ("Compressed", fmt_size(final_pos)),
        ("Extracted", fmt_size(total_bytes_uncompressed)),
        ("Final Ratio", f"{ratio:.4f}x" if final_pos else "N/A"),
        ("Time", fmt_duration(elapsed)),
        ("Speed", f"{fmt_size(speed)}/s"),
        ("Saved to", str(output_dir)[:38]),
    ])
    if not ok and not stopped:
        sys.exit(1)


# ─── RAR4/RAR5 & Generic Stream Mode (Parallel Range -> bsdtar) ───────────────

def extract_bsdtar_stream(probe: dict, output_dir: Path, bsdtar: str,
                          skip_existing: bool, workers: int, max_retries: int, quiet: bool) -> None:
    url = probe["url"]
    archive_type = probe["type"]
    is_rar = archive_type in ("rar4", "rar5", "rar")
    compressed_total = probe["size"]
    supports_range = probe["supports_range"]
    sfx_base = probe.get("sfx_base", 0)
    output_dir.mkdir(parents=True, exist_ok=True)

    archive_id = make_archive_id(url, compressed_total, archive_type)
    resume_file = get_resume_path(archive_id)

    start_offset = 0
    resuming = False
    archive_solid = False
    rar_fmt = archive_type if archive_type in ("rar4", "rar5") else ""
    out_bytes_prev = 0
    files_prev = 0

    if is_rar and skip_existing and supports_range and rar_fmt:
        saved = load_resume(resume_file, archive_id, output_dir)
        if saved and saved.get("type") in ("rar4", "rar5"):
            off = int(saved.get("next_offset", 0))
            if 0 < off < (compressed_total or off + 1):
                start_offset = off
                resuming = True
                rar_fmt = saved.get("type", rar_fmt)
                archive_solid = bool(saved.get("solid", False))
                out_bytes_prev = int(saved.get("extracted_bytes", 0))
                files_prev = int(saved.get("files_seen", 0))
                emit_json({"type": "resume", "offset": start_offset, "files": files_prev, "fmt": rar_fmt})
                log_msg(f"[*] Resuming directly from file #{files_prev + 1} ({fmt_size(start_offset)} skipped)...", "ckpt", quiet)

    eff_w = workers if (supports_range and compressed_total > 1024 * 1024) else 1
    if not _JSON_MODE and not quiet:
        tag = f"Parallel {eff_w}x Stream" + (" + RAR Block/File Resume" if is_rar and rar_fmt else "")
        print(f"\n  Mode    : {archive_type.upper()} ({tag})")
        print(f"  Archive : {fmt_size(compressed_total) if compressed_total else 'Unknown size'} compressed")
        print(f"  Output  : {output_dir}\n", flush=True)
    else:
        log_msg(f"[*] ParallelRangeStream started: {eff_w} workers · 1 MB chunks · 64 KB live ticker", "ok", quiet)

    bsdtar_args = [bsdtar, "-xf", "-", "-C", str(output_dir)]
    if skip_existing and not resuming:
        bsdtar_args.insert(1, "-k")

    popen_kw = {}
    if os.name == "nt":
        popen_kw["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)

    bsdtar_proc = subprocess.Popen(
        bsdtar_args,
        stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        bufsize=1024 * 1024,
        **popen_kw,
    )

    pbar = None

    bsdtar_fatal = [False]

    def _bsdtar_err():
        for raw in bsdtar_proc.stderr:
            txt = raw.decode("utf-8", errors="replace").strip()
            if txt:
                log_msg(f"[bsdtar] {txt}", "warn", quiet, pbar)
                if "error seeking in stdin" in txt.lower() or "unrecognized archive format" in txt.lower():
                    bsdtar_fatal[0] = True

    err_t = threading.Thread(target=_bsdtar_err, daemon=True)
    err_t.start()

    tracker = None
    if is_rar and rar_fmt in ("rar4", "rar5"):
        sig_len = len(RAR5_SIG if rar_fmt == "rar5" else RAR4_SIG)
        if resuming:
            tracker = RarCheckpointTracker(rar_fmt, start_pos=start_offset, skip_initial=0, archive_solid=archive_solid)
        else:
            tracker = RarCheckpointTracker(rar_fmt, start_pos=0, skip_initial=sfx_base + sig_len)

    t0 = time.monotonic()
    meter = LiveByteMeter(start_offset=start_offset, total_size=compressed_total)
    if not _JSON_MODE:
        pbar = tqdm(
            total=compressed_total if compressed_total > 0 else None,
            unit="B", unit_scale=True, unit_divisor=1024,
            colour="cyan", desc="  Extracting", leave=True, disable=quiet,
            mininterval=0.1, smoothing=0.15,
            bar_format="{desc}: {percentage:3.0f}%|{bar}| {n_fmt}/{total_fmt} [{elapsed}<{remaining}, {rate_fmt}{postfix}]"
            if compressed_total > 0 else "{desc}: {n_fmt} [{elapsed}, {rate_fmt}{postfix}]",
        )
        if start_offset > 0:
            pbar.update(start_offset)

    shared = {"out": out_bytes_prev, "files_done": files_prev, "files_total": None, "safe_offset": start_offset}
    em_stop, em_thread = start_telemetry_thread(meter, lambda: shared, quiet, pbar)

    reader = ParallelRangeStream(
        url, compressed_total, start_offset=start_offset,
        workers=workers, supports_range=supports_range,
        chunk_size=1024 * 1024, max_retries=max_retries,
        meter=meter, stop_event=_STOP_EVENT, quiet=quiet,
    )

    last_save_ts = 0.0
    last_saved_hpos = None
    warned_single_solid = False
    stopped = False
    stream_err = None

    def _flush_rar_resume(emit_evt: bool = True):
        if not tracker or tracker.last_safe_hpos is None or tracker.last_safe_hpos <= 0:
            return
        save_resume(resume_file, {
            "version": 3,
            "type": rar_fmt,
            "archive_id": archive_id,
            "total_size": compressed_total,
            "next_offset": tracker.last_safe_hpos,
            "solid": tracker.archive_solid,
            "extracted_bytes": out_bytes_prev + tracker.uncompressed_seen,
            "files_seen": files_prev + tracker.files_seen,
            "sfx_base": sfx_base,
        })
        if emit_evt:
            emit_json({"type": "checkpoint", "files": files_prev + tracker.files_seen, "offset": tracker.last_safe_hpos})

    try:
        if resuming and rar_fmt in ("rar4", "rar5"):
            wrapper = rar_slice_wrapper(rar_fmt, archive_solid)
            if wrapper:
                bsdtar_proc.stdin.write(wrapper)
                log_msg(f"[*] Prepended synthetic {rar_fmt.upper()} main header -> bsdtar stdin pipe", "ok", quiet, pbar)

        while True:
            if _STOP_EVENT.is_set():
                stopped = True
                break
            if bsdtar_fatal[0] or bsdtar_proc.poll() is not None:
                if bsdtar_fatal[0]:
                    stream_err = RuntimeError("bsdtar cannot stream this format from stdin (requires seeking).")
                    bsdtar_proc.terminate()
                break
            chunk = reader.read_some(512 * 1024)
            if not chunk:
                break
            if tracker is not None:
                tracker.feed(chunk)
                shared["out"] = out_bytes_prev + tracker.uncompressed_seen
                shared["files_done"] = files_prev + tracker.files_seen
                if tracker.last_safe_hpos is not None:
                    shared["safe_offset"] = tracker.last_safe_hpos
                if not tracker.enabled and not tracker.eoa_seen and not tracker.encrypted_headers and not warned_single_solid:
                    warned_single_solid = True
                    log_msg("[WARN] RAR header tracker stopped (unexpected/corrupt header); resume paused.", "warn", quiet, pbar)
                if tracker.encrypted_headers and not warned_single_solid:
                    warned_single_solid = True
                    log_msg("[WARN] Encrypted RAR headers (-hp) detected; cannot track resume offsets.", "warn", quiet, pbar)
                if not warned_single_solid and tracker.is_single_solid_block():
                    warned_single_solid = True
                    log_msg("[WARN] Single solid block detected — cannot resume mid-block if stopped.", "warn", quiet, pbar)
            bsdtar_proc.stdin.write(chunk)

            now = time.monotonic()
            if tracker is not None and tracker.last_safe_hpos is not None:
                if tracker.last_safe_hpos != last_saved_hpos and (now - last_save_ts >= 1.0):
                    _flush_rar_resume(True)
                    last_saved_hpos = tracker.last_safe_hpos
                    last_save_ts = now

    except BrokenPipeError:
        pass
    except InterruptedError:
        stopped = True
    except Exception as e:
        stream_err = e
        log_msg(f"[STREAM ERROR] {e}", "err", quiet, pbar)
    finally:
        em_stop.set()
        em_thread.join(timeout=1.0)
        final_pos = reader.logical_pos
        reader.close()
        try:
            if bsdtar_proc.stdin:
                bsdtar_proc.stdin.close()
        except Exception:
            pass
        if stopped:
            try:
                bsdtar_proc.terminate()
                bsdtar_proc.wait(timeout=3)
            except Exception:
                try:
                    bsdtar_proc.kill()
                except Exception:
                    pass
        else:
            bsdtar_proc.wait()
        err_t.join(timeout=2)
        if pbar is not None:
            pbar.close()

    done_snap, downloaded, _ = meter.snapshot()
    elapsed = max(0.001, time.monotonic() - t0)
    speed = int(downloaded / elapsed)
    ok = (not stopped) and (stream_err is None) and (bsdtar_proc.returncode == 0)

    if ok:
        if resume_file.exists():
            try:
                resume_file.unlink()
            except Exception:
                pass
    elif tracker is not None:
        _flush_rar_resume(True)

    est_out = (out_bytes_prev + tracker.uncompressed_seen) if tracker is not None else 0
    files_done = (files_prev + tracker.files_seen) if tracker is not None else 0
    ratio = round(est_out / max(1, final_pos), 4) if final_pos else 0.0
    status_str = "ok" if ok else ("paused" if stopped else "error")

    emit_json({
        "type": "progress",
        "pct": 100.0 if ok else (round(min(100.0, (done_snap / compressed_total) * 100.0), 2) if compressed_total > 0 else 0.0),
        "done": compressed_total if ok else done_snap,
        "total": compressed_total,
        "speed_bps": speed,
        "eta_s": 0 if ok else None,
        "out": est_out,
        "ratio": ratio,
        "est_total": est_out if ok else int(compressed_total * ratio),
        "files_done": files_done,
        "files_total": None,
        "safe_offset": tracker.last_safe_hpos if (tracker and tracker.last_safe_hpos) else start_offset,
    })
    has_ckpt = bool(stopped and tracker is not None and tracker.last_safe_hpos)
    emit_json({
        "type": "done",
        "status": status_str,
        "resumable": has_ckpt,
        "code": 0 if (ok or stopped) else (bsdtar_proc.returncode or 1),
        "files_done": files_done,
        "files_total": None,
        "downloaded": downloaded,
        "extracted": est_out,
        "ratio": ratio,
        "elapsed_s": round(elapsed, 2),
        "speed_bps": speed,
        "output_dir": str(output_dir),
    })

    box("  Extraction Complete" if ok else ("  Paused (Resumable)" if stopped else "  Finished with errors"), [
        ("Status", "OK" if ok else ("PAUSED" if stopped else f"ERROR ({bsdtar_proc.returncode})")),
        ("Files", f"{files_done:,}" if tracker is not None else "N/A"),
        ("Compressed", fmt_size(final_pos)),
        ("Extracted", fmt_size(est_out)),
        ("Final Ratio", f"{ratio:.4f}x" if final_pos else "N/A"),
        ("Time", fmt_duration(elapsed)),
        ("Speed", f"{fmt_size(speed)}/s"),
        ("Saved to", str(output_dir)[:38]),
    ])
    if not ok and not stopped:
        sys.exit(1)


# ─── 7Z On-the-Fly Streaming Engine (py7zr + HTTP Range, Zero Temp File) ─────

SEVENZ_SIG = b"7z\xbc\xaf\x27\x1c"

try:
    import py7zr
    from py7zr.io import Py7zIO as _Py7zIO, WriterFactory as _WriterFactory
    HAS_PY7ZR = True
except ImportError:
    py7zr = None
    _Py7zIO = object
    _WriterFactory = object
    HAS_PY7ZR = False


import io as _io


class RemoteRangeFile(_io.RawIOBase):
    """
    Seekable binary file-like wrapper over HTTP 206 Range requests.
    - Metadata phase (header at EOF / --info): small 256 KB LRU-cached Range fetches.
    - Extract phase (enable_parallel): delegates straight to ParallelRangeStream (12x + live 64 KB EMA).
    """
    def __init__(self, url: str, total_size: int, quiet: bool = False):
        self.url = url
        self.total_size = total_size
        self.quiet = quiet
        self._pos = 0
        self._block_sz = 256 * 1024
        self._cache = {}
        self._cache_order = []
        self._max_cache = 16
        self._stream = None
        self._parallel = False

    def enable_parallel(self, workers: int, meter: LiveByteMeter, max_retries: int):
        if self._stream is not None:
            self._stream.close()
        self._parallel = True
        self._stream = ParallelRangeStream(
            self.url, self.total_size, start_offset=self._pos,
            workers=workers, supports_range=True,
            chunk_size=1024 * 1024, max_retries=max_retries,
            meter=meter, stop_event=_STOP_EVENT, quiet=self.quiet,
        )

    def readable(self) -> bool:
        return True

    def writable(self) -> bool:
        return False

    def seekable(self) -> bool:
        return True

    def tell(self) -> int:
        return self._pos

    def flush(self) -> None:
        pass

    def seek(self, offset: int, whence: int = 0) -> int:
        if whence == 0:
            target = offset
        elif whence == 1:
            target = self._pos + offset
        elif whence == 2:
            target = self.total_size + offset
        else:
            raise ValueError(f"Unsupported whence: {whence}")
        self._pos = max(0, min(self.total_size, target))
        return self._pos

    def _fetch_meta_block(self, block_idx: int) -> bytes:
        hit = self._cache.get(block_idx)
        if hit is not None:
            return hit
        start = block_idx * self._block_sz
        if start >= self.total_size:
            return b""
        end = min(self.total_size, start + self._block_sz) - 1
        sess = get_thread_session()
        last_err = None
        for attempt in range(5):
            if _STOP_EVENT.is_set():
                raise InterruptedError("Stopped by user")
            resp = None
            try:
                resp = sess.get(
                    self.url,
                    headers={"Range": f"bytes={start}-{end}", "Accept-Encoding": "identity"},
                    stream=True,
                    timeout=(15, 30),
                )
                if resp.status_code != 206:
                    raise IOError(f"HTTP {resp.status_code} reading 7z metadata (expected 206)")
                data = b"".join(resp.iter_content(64 * 1024))
                self._cache[block_idx] = data
                self._cache_order.append(block_idx)
                if len(self._cache_order) > self._max_cache:
                    old = self._cache_order.pop(0)
                    self._cache.pop(old, None)
                return data
            except Exception as e:
                last_err = e
                time.sleep(min(4.0, 0.5 * (attempt + 1)))
            finally:
                if resp is not None:
                    try:
                        resp.close()
                    except Exception:
                        pass
        raise ConnectionError(f"Failed 7z metadata read at {start}: {last_err}")

    def read(self, size: int = -1) -> bytes:
        if _STOP_EVENT.is_set():
            raise InterruptedError("Stopped by user")
        if self._pos >= self.total_size:
            return b""
        if size is None or size < 0:
            n = self.total_size - self._pos
        else:
            n = min(size, self.total_size - self._pos)
        if n <= 0:
            return b""

        if self._parallel and self._stream is not None:
            if self._pos != self._stream.logical_pos:
                self._stream.seek_to(self._pos)
            data = self._stream.read_exact(n)
            self._pos += len(data)
            return data

        out = bytearray()
        rem = n
        while rem > 0 and self._pos < self.total_size:
            bidx = self._pos // self._block_sz
            boff = self._pos % self._block_sz
            blk = self._fetch_meta_block(bidx)
            if not blk or boff >= len(blk):
                break
            take = min(rem, len(blk) - boff)
            out.extend(blk[boff:boff + take])
            self._pos += take
            rem -= take
        return bytes(out)

    def readinto(self, b) -> int:
        data = self.read(len(b))
        n = len(data)
        b[:n] = data
        return n

    def close(self) -> None:
        if self.closed:
            return
        super().close()
        if self._stream is not None:
            self._stream.close()
            self._stream = None
        self._cache.clear()
        self._cache_order.clear()


class _Null7zWriter(_Py7zIO):
    def __init__(self):
        self._size = 0

    def write(self, s):
        if _STOP_EVENT.is_set():
            raise InterruptedError("Stopped by user")
        n = len(s)
        self._size += n
        return n

    def read(self, size=None):
        return b""

    def seek(self, offset, whence=0):
        return 0

    def flush(self):
        pass

    def size(self):
        return self._size

    def close(self):
        pass


class _Disk7zWriter(_Py7zIO):
    def __init__(self, dest: Path, on_bytes, on_done):
        self._dest = dest
        self._on_bytes = on_bytes
        self._on_done = on_done
        self._written = 0
        self._closed = False
        parent = dest.parent
        if parent.exists() and parent.is_file():
            if parent.stat().st_size == 0:
                parent.unlink()
            else:
                raise RuntimeError(f"Parent path exists as a file: {parent}")
        parent.mkdir(parents=True, exist_ok=True)
        self._fp = open(dest, "wb", buffering=1024 * 1024)

    def write(self, s):
        if _STOP_EVENT.is_set():
            raise InterruptedError("Stopped by user")
        if s:
            self._fp.write(s)
            n = len(s)
            self._written += n
            self._on_bytes(n)
            return n
        return 0

    def read(self, size=None):
        return b""

    def seek(self, offset, whence=0):
        return self._written

    def flush(self):
        try:
            self._fp.flush()
        except Exception:
            pass

    def size(self):
        return self._written

    def close(self):
        if self._closed:
            return
        self._closed = True
        try:
            self._fp.close()
        except Exception:
            pass
        if _STOP_EVENT.is_set():
            try:
                self._dest.unlink(missing_ok=True)
            except Exception:
                pass
        else:
            self._on_done(self._written)


class _Streaming7zFactory(_WriterFactory):
    def __init__(self, output_dir: Path, on_bytes, on_file_done, quiet: bool, known_dirs=None):
        self.output_dir = output_dir
        self.on_bytes = on_bytes
        self.on_file_done = on_file_done
        self.quiet = quiet
        self.known_dirs = known_dirs or set()
        self.unsafe_count = 0

    def create(self, filename: str):
        rel = filename
        if os.path.isabs(filename):
            try:
                base_str = _strip_win_prefix(str(self.output_dir.resolve()))
                cand_str = _strip_win_prefix(str(Path(filename).resolve()))
                base_cmp = os.path.normcase(base_str)
                cand_cmp = os.path.normcase(cand_str)
                if not (cand_cmp == base_cmp or cand_cmp.startswith(base_cmp + os.sep)):
                    raise ValueError("outside output dir")
                rel = os.path.relpath(cand_str, base_str)
            except Exception:
                self.unsafe_count += 1
                log_msg(f"[SKIP] Unsafe path blocked (zip-slip): {filename}", "warn", self.quiet)
                return _Null7zWriter()

        rel_norm = rel.replace("\\", "/").strip("/")
        if rel_norm in ("", ".") or rel_norm.lower() in self.known_dirs:
            return _Null7zWriter()

        dest = safe_dest_path(self.output_dir, rel)
        if dest is None:
            self.unsafe_count += 1
            log_msg(f"[SKIP] Unsafe path blocked (zip-slip): {filename}", "warn", self.quiet)
            return _Null7zWriter()

        if dest.exists() and dest.is_dir():
            return _Null7zWriter()

        return _Disk7zWriter(dest, self.on_bytes, self.on_file_done)


def extract_7z_stream(probe: dict, output_dir: Path, skip_existing: bool,
                      workers: int, max_retries: int, quiet: bool, info_only: bool = False) -> None:
    if not HAS_PY7ZR:
        msg = "py7zr is required to stream .7z on the fly. Run: pip install py7zr"
        log_msg(f"[ERROR] {msg}", "err", quiet)
        emit_json({"type": "done", "status": "error", "code": 1, "resumable": False,
                   "files_done": 0, "files_total": 0, "downloaded": 0, "extracted": 0,
                   "ratio": 0.0, "elapsed_s": 0.0, "speed_bps": 0, "output_dir": str(output_dir)})
        sys.exit(1)

    url = probe["url"]
    compressed_total = probe["size"]
    supports_range = probe["supports_range"]
    if not supports_range or compressed_total <= 0:
        msg = ".7z on-the-fly streaming requires HTTP 206 Range + Content-Length."
        log_msg(f"[ERROR] {msg}", "err", quiet)
        emit_json({"type": "done", "status": "error", "code": 1, "resumable": False,
                   "files_done": 0, "files_total": 0, "downloaded": 0, "extracted": 0,
                   "ratio": 0.0, "elapsed_s": 0.0, "speed_bps": 0, "output_dir": str(output_dir)})
        sys.exit(1)

    output_dir.mkdir(parents=True, exist_ok=True)
    eff_w = workers if compressed_total > 1024 * 1024 else 1

    if not _JSON_MODE and not quiet:
        print(f"\n  Mode    : 7Z (Zero-Temp-File Parallel {eff_w}x Range Stream)")
    log_msg("[*] Reading .7z end-of-file index via HTTP Range...", "info", quiet)

    rf = RemoteRangeFile(url, compressed_total, quiet=quiet)
    try:
        archive = py7zr.SevenZipFile(rf, mode="r")
    except Exception as e:
        rf.close()
        msg = f"Failed to open remote .7z index: {e}"
        log_msg(f"[ERROR] {msg}", "err", quiet)
        emit_json({"type": "done", "status": "error", "code": 1, "resumable": False,
                   "files_done": 0, "files_total": 0, "downloaded": 0, "extracted": 0,
                   "ratio": 0.0, "elapsed_s": 0.0, "speed_bps": 0, "output_dir": str(output_dir)})
        sys.exit(1)

    try:
        if getattr(archive, "needs_password", lambda: False)():
            msg = "Password-protected .7z archives are not supported yet."
            log_msg(f"[ERROR] {msg}", "err", quiet)
            emit_json({"type": "done", "status": "error", "code": 1, "resumable": False,
                       "files_done": 0, "files_total": 0, "downloaded": 0, "extracted": 0,
                       "ratio": 0.0, "elapsed_s": 0.0, "speed_bps": 0, "output_dir": str(output_dir)})
            sys.exit(1)

        all_info = archive.list()
        dir_entries = [fi for fi in all_info if fi.is_directory]
        raw_files = [fi for fi in all_info if not fi.is_directory]

        # Collect explicit dirs + every parent path (catches folders where py7zr leaves is_directory=False)
        known_dirs = {}
        for d_info in dir_entries:
            dn = d_info.filename.replace("\\", "/").strip("/")
            if dn:
                known_dirs.setdefault(dn.lower(), dn)
        for f_info in raw_files:
            parts = f_info.filename.replace("\\", "/").strip("/").split("/")[:-1]
            acc = ""
            for pt in parts:
                acc = f"{acc}/{pt}" if acc else pt
                known_dirs.setdefault(acc.lower(), acc)

        file_entries = [
            fi for fi in raw_files
            if fi.filename.replace("\\", "/").strip("/").lower() not in known_dirs
        ]
        total_unc = sum(fi.uncompressed for fi in file_entries)

        if info_only:
            if _JSON_MODE:
                emit_json({
                    "type": "info_table",
                    "entries": [
                        {"name": fi.filename, "method": "7Z", "size": fi.uncompressed}
                        for fi in file_entries[:2000]
                    ],
                    "truncated": len(file_entries) > 2000,
                    "total_files": len(file_entries),
                    "total_comp": compressed_total,
                    "total_unc": total_unc,
                    "methods": {"7Z": len(file_entries)},
                })
                emit_json({"type": "done", "status": "ok", "code": 0, "resumable": False,
                           "files_done": len(file_entries), "files_total": len(file_entries),
                           "downloaded": 0, "extracted": 0, "ratio": 0.0, "elapsed_s": 0.0,
                           "speed_bps": 0, "output_dir": str(output_dir)})
            else:
                print(f"\n  {'FILE':<60} {'SIZE':>12}")
                print(f"  {'─' * 60} {'─' * 12}")
                for fi in file_entries:
                    print(f"  {fi.filename[:60]:<60} {fmt_size(fi.uncompressed):>12}")
                box("  7Z Archive Info", [
                    ("Files", f"{len(file_entries):,}"),
                    ("Compressed", fmt_size(compressed_total)),
                    ("Extracted", fmt_size(total_unc)),
                ])
            return

        emit_json({"type": "index", "files": len(file_entries), "uncompressed": total_unc})
        log_msg(f"[*] Indexed {len(file_entries):,} files ({fmt_size(total_unc)} uncompressed) · zero temp file", "ok", quiet)

        # Create directory tree first (cleaning any stray 0-byte file collisions)
        for d_rel in sorted(known_dirs.values(), key=len):
            d_dest = safe_dest_path(output_dir, d_rel)
            if d_dest is None:
                continue
            if d_dest.exists() and d_dest.is_file() and d_dest.stat().st_size == 0:
                d_dest.unlink()
            d_dest.mkdir(parents=True, exist_ok=True)

        # Skip already-complete files on resume
        targets = None
        skipped_files = 0
        skipped_bytes = 0
        if skip_existing:
            remaining = []
            for fi in file_entries:
                dest = safe_dest_path(output_dir, fi.filename)
                if dest is not None and dest.exists() and dest.is_file():
                    try:
                        if dest.stat().st_size == fi.uncompressed:
                            skipped_files += 1
                            skipped_bytes += fi.uncompressed
                            continue
                    except OSError:
                        pass
                remaining.append(fi.filename)
            if skipped_files > 0:
                targets = remaining
                log_msg(f"[*] Skipping {skipped_files:,} existing files ({fmt_size(skipped_bytes)})...", "ckpt", quiet)
                emit_json({"type": "resume", "offset": 0, "files": skipped_files, "fmt": "7z"})

        if targets is not None and len(targets) == 0:
            log_msg("[*] All files already extracted!", "ok", quiet)
            emit_json({"type": "done", "status": "ok", "code": 0, "resumable": False,
                       "files_done": skipped_files, "files_total": len(file_entries),
                       "downloaded": 0, "extracted": skipped_bytes, "ratio": 0.0,
                       "elapsed_s": 0.0, "speed_bps": 0, "output_dir": str(output_dir)})
            return

        archive_id = make_archive_id(url, compressed_total, f"7z:{len(file_entries)}")
        resume_file = get_resume_path(archive_id)
        t0 = time.monotonic()
        meter = LiveByteMeter(start_offset=0, total_size=compressed_total)
        rf.enable_parallel(eff_w, meter, max_retries)

        shared = {"out": skipped_bytes, "files_done": skipped_files,
                  "files_total": len(file_entries), "safe_offset": 0}
        pbar = None
        if not _JSON_MODE:
            pbar = tqdm(
                total=compressed_total, unit="B", unit_scale=True, unit_divisor=1024,
                colour="cyan", desc="  Extracting", leave=True, disable=quiet,
                mininterval=0.1, smoothing=0.15,
                bar_format="{desc}: {percentage:3.0f}%|{bar}| {n_fmt}/{total_fmt} [{elapsed}<{remaining}, {rate_fmt}{postfix}]",
            )
        em_stop, em_thread = start_telemetry_thread(meter, lambda: shared, quiet, pbar)

        last_save = [0.0]
        _stat_lock = threading.Lock()

        def _on_bytes(n: int):
            with _stat_lock:
                shared["out"] += n

        def _on_file_done(_written: int):
            with _stat_lock:
                shared["files_done"] += 1
            now = time.monotonic()
            if now - last_save[0] >= 1.5:
                save_resume(resume_file, {
                    "version": 3, "type": "7z", "archive_id": archive_id,
                    "total_size": compressed_total, "next_offset": 0,
                    "files_done": shared["files_done"], "extracted_bytes": shared["out"],
                })
                emit_json({"type": "checkpoint", "files": shared["files_done"], "offset": 0})
                last_save[0] = now

        factory = _Streaming7zFactory(output_dir, _on_bytes, _on_file_done, quiet, known_dirs=known_dirs)
        stopped = False
        has_err = False
        try:
            if targets is not None:
                archive.extract(path=output_dir, targets=targets, factory=factory)
            else:
                archive.extractall(path=output_dir, factory=factory)
        except InterruptedError:
            stopped = True
        except Exception as e:
            if _STOP_EVENT.is_set():
                stopped = True
            else:
                has_err = True
                log_msg(f"[ERROR] 7z stream error: {e}", "err", quiet, pbar)
        finally:
            em_stop.set()
            em_thread.join(timeout=1.0)
            if pbar is not None:
                pbar.close()

        done_snap, downloaded, _ = meter.snapshot()
        elapsed = max(0.001, time.monotonic() - t0)
        speed = int(downloaded / elapsed)
        ok = (not stopped) and (not has_err)
        ratio = round(shared["out"] / max(1, done_snap), 4) if done_snap > 0 else 0.0
        resumable = False

        if ok:
            if resume_file.exists():
                try:
                    resume_file.unlink()
                except Exception:
                    pass
        elif stopped:
            save_resume(resume_file, {
                "version": 3, "type": "7z", "archive_id": archive_id,
                "total_size": compressed_total, "next_offset": 0,
                "files_done": shared["files_done"], "extracted_bytes": shared["out"],
            })
            resumable = True

        status_str = "ok" if ok else ("paused" if stopped else "error")
        emit_json({
            "type": "progress",
            "pct": 100.0 if ok else round(min(100.0, (done_snap / compressed_total) * 100.0), 2),
            "done": compressed_total if ok else done_snap,
            "total": compressed_total,
            "speed_bps": speed,
            "eta_s": 0 if ok else None,
            "out": shared["out"],
            "ratio": ratio,
            "est_total": shared["out"] if ok else int(compressed_total * ratio),
            "files_done": shared["files_done"],
            "files_total": len(file_entries),
            "safe_offset": 0,
        })
        emit_json({
            "type": "done",
            "status": status_str,
            "resumable": resumable,
            "code": 0 if (ok or stopped) else 1,
            "files_done": shared["files_done"],
            "files_total": len(file_entries),
            "downloaded": downloaded,
            "extracted": shared["out"],
            "ratio": ratio,
            "elapsed_s": round(elapsed, 2),
            "speed_bps": speed,
            "output_dir": str(output_dir),
        })
        box("  Extraction Complete" if ok else ("  Paused (File-Level Resume)" if stopped else "  Finished with errors"), [
            ("Status", "OK" if ok else ("PAUSED" if stopped else "ERROR")),
            ("Files", f"{shared['files_done']:,} / {len(file_entries):,}"),
            ("Compressed", fmt_size(done_snap)),
            ("Extracted", fmt_size(shared["out"])),
            ("Final Ratio", f"{ratio:.4f}x" if done_snap else "N/A"),
            ("Time", fmt_duration(elapsed)),
            ("Speed", f"{fmt_size(speed)}/s"),
            ("Saved to", str(output_dir)[:38]),
        ])
        if not ok and not stopped:
            sys.exit(1)
    finally:
        try:
            archive.close()
        except Exception:
            pass
        rf.close()


# ─── CLI Entrypoint ───────────────────────────────────────────────────────────

def main() -> None:
    global _JSON_MODE
    def_w = default_workers()
    p = argparse.ArgumentParser(
        prog="extract",
        description="Extract ZIP, RAR, TAR, 7Z archives directly from a URL.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument("url", help="URL of the archive")
    p.add_argument("output_dir", nargs="?", default="./extracted", help="Output directory")
    p.add_argument("--info", "-i", action="store_true", help="Show archive info without extracting (ZIP only)")
    p.add_argument("--skip-existing", "-s", action="store_true", help="Skip existing files & resume from .akg_resume")
    p.add_argument("--workers", "-w", metavar="N", type=int, default=def_w,
                   help=f"Parallel HTTP Range connections (default: {def_w})")
    p.add_argument("--retry", metavar="N", type=int, default=8, help="Max retries per chunk (default: 8)")
    p.add_argument("--force-zip", action="store_true", help="Force ZIP mode even if not detected")
    p.add_argument("--force-stream", action="store_true", help="Force bsdtar raw stream pipe even for ZIP")
    p.add_argument("--subfolder", action="store_true", help="Always extract into a subfolder named after the archive")
    p.add_argument("--quiet", "-q", action="store_true", help="Suppress progress output")
    p.add_argument("--json-progress", action="store_true", help="Emit JSONL events for PyWebView UI")

    args = p.parse_args()
    _JSON_MODE = bool(args.json_progress)
    workers = max(1, min(16, args.workers))
    max_retries = max(1, args.retry)

    if _JSON_MODE:
        _start_stdin_stop_watcher()
    elif not args.quiet:
        print(BANNER)

    prune_old_resumes(30)
    base_dir = Path(args.output_dir).resolve()

    log_msg("[*] Probing remote archive...", "info", args.quiet)
    probe = probe_remote(args.url)
    if args.force_zip:
        probe["type"] = "zip"

    archive_name = probe.get("name") or extract_archive_name(probe["url"], "", args.url)
    if args.subfolder and not args.info:
        output_dir = base_dir / archive_name
        output_dir.mkdir(parents=True, exist_ok=True)
    else:
        output_dir = base_dir
        if not args.info:
            output_dir.mkdir(parents=True, exist_ok=True)

    _RUN_META.update({
        "url_base": _base_url(probe["url"]),
        "orig_url_base": _base_url(args.url),
        "archive_name": archive_name,
        "output_dir": _strip_win_prefix(str(output_dir.resolve())),
        "base_dir": _strip_win_prefix(str(base_dir.resolve())),
        "subfolder": bool(args.subfolder and not args.info),
    })

    eff_w = workers if (probe["supports_range"] and probe["size"] > 1024 * 1024) else 1
    emit_json({
        "type": "probe",
        "fmt": probe["type"],
        "size": probe["size"],
        "range": probe["supports_range"],
        "workers": eff_w,
        "url": probe["url"],
        "name": archive_name,
        "target_dir": str(output_dir),
    })
    if args.subfolder and not args.info:
        log_msg(f"[*] Target folder: {output_dir}", "info", args.quiet)
    if not _JSON_MODE and not args.quiet:
        print(f"  Type    : {probe['type'].upper()}")
        print(f"  Range   : {'YES (parallel ' + str(eff_w) + 'x)' if probe['supports_range'] else 'NO (single stream)'}", flush=True)
    else:
        r_txt = "HTTP 206 Range YES" if probe["supports_range"] else "single stream"
        sz_txt = fmt_size(probe["size"]) if probe["size"] > 0 else "unknown size"
        log_msg(f"[*] Detected {probe['type'].upper()} ({sz_txt}, {r_txt})", "info", args.quiet)

    if args.info:
        if probe["type"] == "7z":
            extract_7z_stream(probe, output_dir, args.skip_existing, workers, max_retries, args.quiet, info_only=True)
            return
        if probe["type"] != "zip":
            log_msg("[WARN] --info only works for ZIP. RAR has no unified central index.", "warn", args.quiet)
            emit_json({"type": "done", "status": "ok", "code": 0, "files_done": 0, "files_total": 0,
                       "downloaded": 0, "extracted": 0, "ratio": 0.0, "elapsed_s": 0.0, "speed_bps": 0,
                       "output_dir": str(output_dir)})
            sys.exit(0)
        try:
            sess = make_session()
            with RemoteZip(
                probe["url"], session=sess, initial_buffer_size=512 * 1024,
                support_suffix_range=False, headers={"User-Agent": DEFAULT_UA},
            ) as z:
                entries = [e for e in z.infolist() if not e.filename.endswith("/")]
        except Exception as e:
            log_msg(f"[ERROR] {e}", "err", args.quiet)
            emit_json({"type": "done", "status": "error", "code": 1, "files_done": 0, "files_total": 0,
                       "downloaded": 0, "extracted": 0, "ratio": 0.0, "elapsed_s": 0.0, "speed_bps": 0,
                       "output_dir": str(output_dir)})
            sys.exit(1)

        total_unc = sum(e.file_size for e in entries)
        total_comp = sum(e.compress_size for e in entries)
        methods = {}
        for e in entries:
            m = COMPRESSION_NAMES.get(e.compress_type, f"method {e.compress_type}")
            methods[m] = methods.get(m, 0) + 1

        if _JSON_MODE:
            emit_json({
                "type": "info_table",
                "entries": [
                    {
                        "name": e.filename,
                        "method": COMPRESSION_NAMES.get(e.compress_type, f"method {e.compress_type}"),
                        "size": e.file_size,
                    }
                    for e in entries[:2000]
                ],
                "truncated": len(entries) > 2000,
                "total_files": len(entries),
                "total_comp": total_comp,
                "total_unc": total_unc,
                "methods": methods,
            })
            emit_json({"type": "done", "status": "ok", "code": 0, "files_done": len(entries),
                       "files_total": len(entries), "downloaded": 0, "extracted": 0, "ratio": 0.0,
                       "elapsed_s": 0.0, "speed_bps": 0, "output_dir": str(output_dir)})
            return

        print(f"\n  {'FILE':<60} {'METHOD':<12} {'SIZE':>10}")
        print(f"  {'─' * 60} {'─' * 12} {'─' * 10}")
        for e in entries:
            m = COMPRESSION_NAMES.get(e.compress_type, f"method {e.compress_type}")
            print(f"  {e.filename[:60]:<60} {m:<12} {fmt_size(e.file_size):>10}")
        box("  Archive Info", [
            ("Files", f"{len(entries):,}"),
            ("Compressed", fmt_size(total_comp)),
            ("Extracted", fmt_size(total_unc)),
            ("Methods", ", ".join(f"{v}× {k}" for k, v in methods.items())),
        ])
        return

    if probe["type"] == "zip" and not args.force_stream:
        extract_zip_index_stream(probe, output_dir, args.skip_existing, workers, max_retries, args.quiet)
    elif probe["type"] == "7z" and not args.force_stream:
        extract_7z_stream(probe, output_dir, args.skip_existing, workers, max_retries, args.quiet)
    else:
        bsdtar = find_bsdtar()
        if not bsdtar:
            msg = "Not found: bsdtar (place bsdtar.exe in this folder or 'Tools used')."
            log_msg(f"[ERROR] {msg}", "err", args.quiet)
            emit_json({"type": "done", "status": "error", "code": 1, "files_done": 0, "files_total": None,
                       "downloaded": 0, "extracted": 0, "ratio": 0.0, "elapsed_s": 0.0, "speed_bps": 0,
                       "output_dir": str(output_dir)})
            sys.exit(1)
        extract_bsdtar_stream(probe, output_dir, bsdtar, args.skip_existing, workers, max_retries, args.quiet)


if __name__ == "__main__":
    main()
