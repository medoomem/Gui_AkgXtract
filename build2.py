#!/usr/bin/env python3
"""
Unified game archive extractor (v2)
Engines:
 - ZIP / ZIP64 : Index-First Parallel Range Stream (CRC32, Flag 0x08 immune, zip-slip safe, .akg_resume)
 - RAR4 / RAR5 : Parallel Range Stream + On-the-Fly Header Tracker + Slice Wrapper Resume (.akg_resume)
 - TAR / 7Z+   : Parallel Range Stream piped directly into bsdtar (handles unknown Content-Length)

Requirements:
    pip install remotezip tqdm zstandard requests zipfile_deflate64
"""

import argparse
import bz2
import hashlib
import json
import os
import shutil
import signal
import struct
import subprocess
import sys
import threading
import time
import zlib
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

# Force Windows to use UTF-8 so progress output never crashes
if sys.stdout is not None:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

try:
    import zipfile
    import zipfile_deflate64  # noqa: F401 - registers Deflate64 (method 9) in zipfile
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
  │       Universal Archive Extractor         │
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

DEFAULT_UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
VERIFY_SSL = False  # Kept False per project setting

_STOP_EVENT = threading.Event()
_THREAD_LOCAL = threading.local()


def _on_signal(signum, frame):
    _STOP_EVENT.set()


try:
    signal.signal(signal.SIGINT, _on_signal)
    signal.signal(signal.SIGTERM, _on_signal)
except Exception:
    pass


def default_workers() -> int:
    # Scale cleanly with CPU cores for parallel HTTP Range I/O (capped at 12 to avoid CDN 429s)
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
    """Bypass Windows 260-char MAX_PATH limit so deep game files are never skipped."""
    if os.name == "nt":
        p_abs = str(p.resolve())
        if not p_abs.startswith("\\\\?\\"):
            return Path("\\\\?\\" + p_abs)
    return p


def _strip_win_prefix(s: str) -> str:
    return s[4:] if s.startswith("\\\\?\\") else s


def safe_dest_path(output_dir: Path, member_name: str) -> Path | None:
    """Prevent zip-slip (absolute paths, drive letters, .. traversal)."""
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
    """Identify archive across refreshed signed URLs (ignore query token changes)."""
    base_url = url.split("?", 1)[0].split("#", 1)[0]
    raw = f"{base_url}|{total_size}|{extra}".encode("utf-8", errors="replace")
    return hashlib.sha1(raw).hexdigest()[:20]


def box(title: str, rows: list, width: int = 48) -> None:
    print(f"\n  ┌{'─' * (width + 2)}┐")
    print(f"  │  {title:<{width}}│")
    print(f"  ├{'─' * (width + 2)}┤")
    for label, value in rows:
        content = f"{label:<14}: {value}"
        print(f"  │  {content:<{width}}│")
    print(f"  └{'─' * (width + 2)}┘", flush=True)


# ─── Tool locator ─────────────────────────────────────────────────────────────

def _find(name: str) -> str | None:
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


def find_bsdtar() -> str | None:
    found = _find("bsdtar.exe") or _find("bsdtar")
    if found:
        return found
    if os.name == "nt":
        sys_tar = Path(r"C:\Windows\System32\tar.exe")
        if sys_tar.exists():
            return str(sys_tar)
    return None


# ─── RAR helpers (from Remote Inspector) ──────────────────────────────────────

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
    """Synthesize minimal valid RAR4/RAR5 archive header so bsdtar can start at any non-solid hpos."""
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
    """
    Zero-overhead on-the-fly RAR4/RAR5 header parser.
    Skips file payloads in O(1); updates last_safe_hpos at every non-solid, non-split file header.
    """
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
        # rar4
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

        if htype == 1:  # Main archive header
            aflags, _ = _vint(blk, pos)
            self.archive_solid = bool(aflags & 0x4)
        elif htype == 2:  # File header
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

        if htype == 0x73:  # Main header
            self.archive_solid = bool(hflags & 0x8)
            if hflags & 0x80:
                self.encrypted_headers = True
                self.enabled = False
                return
        elif htype == 0x74 and hsize >= 32:  # File header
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
    """Single GET Range: bytes=0-15 probe (works even when servers block HEAD)."""
    info = {
        "url": url,
        "type": "unknown",
        "size": 0,
        "supports_range": False,
        "sfx_base": 0,
    }
    sess = get_thread_session()
    try:
        r = sess.get(url, headers={"Range": "bytes=0-15", "Accept-Encoding": "identity"},
                     stream=True, allow_redirects=True, timeout=(15, 25))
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

        if chunk[:4] in (b"PK\x03\x04", b"PK\x05\x06", b"PK\x07\x08"):
            info["type"] = "zip"
            return info

        rfmt, base = find_rar_sig(chunk, allow_sfx=False)
        if rfmt:
            info["type"] = rfmt
            info["sfx_base"] = base
            return info

        if chunk.startswith(b"MZ") and info["supports_range"] and info["size"] > 1024:
            sr = sess.get(info["url"],
                          headers={"Range": f"bytes=0-{min(1024 * 1024, info['size']) - 1}",
                                   "Accept-Encoding": "identity"},
                          stream=True, timeout=(15, 25))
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

    url_l = info["url"].lower().split("?", 1)[0]
    if url_l.endswith(".zip"):
        info["type"] = "zip"
    elif url_l.endswith(".rar"):
        info["type"] = "rar"
    elif ".tar" in url_l or url_l.endswith((".tgz", ".tbz2", ".txz", ".gz", ".bz2", ".xz", ".zst", ".7z")):
        info["type"] = "tar"
    return info


# ─── High-Speed Parallel Sliding-Window Stream Reader ─────────────────────────

def _parse_content_range_start(header_val: str) -> int | None:
    if not header_val.lower().startswith("bytes "):
        return None
    try:
        span = header_val[6:].split("/", 1)[0].strip()
        return int(span.split("-", 1)[0])
    except Exception:
        return None


class ParallelRangeStream:
    """
    High-speed sequential byte stream backed by:
      - Parallel sliding-window HTTP 206 Range prefetching (when supported), OR
      - Resilient single-connection streaming fallback (when Range/Content-Length unavailable).
    Supports .seek_to(offset) to jump past already-extracted files without downloading them.
    """
    def __init__(self, url: str, total_size: int, start_offset: int = 0,
                 workers: int = 1, supports_range: bool = True,
                 chunk_size: int = 2 * 1024 * 1024, max_retries: int = 8,
                 pbar=None, stop_event: threading.Event | None = None):
        self.url = url
        self.total_size = total_size
        self.workers = max(1, workers)
        self.supports_range = supports_range
        self.chunk_size = chunk_size
        self.max_retries = max_retries
        self.pbar = pbar
        self.stop_event = stop_event or _STOP_EVENT

        self.logical_pos = start_offset
        self.downloaded_bytes = 0
        self._chunks = deque()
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
        """Jump straight to new_offset via HTTP Range instead of downloading skipped bytes."""
        if new_offset == self.logical_pos:
            return
        if not self.supports_range and new_offset > self.logical_pos:
            # Non-rangeable server: must read and discard
            rem = new_offset - self.logical_pos
            while rem > 0:
                b = self.read_exact(min(256 * 1024, rem))
                if not b:
                    break
                rem -= len(b)
            return
        if self.pbar and new_offset > self.logical_pos:
            self.pbar.update(new_offset - self.logical_pos)
        self._chunks.clear()
        self._cur = b""
        self._cur_off = 0
        self.logical_pos = new_offset
        self._eof = bool(self.total_size and new_offset >= self.total_size)
        if self._use_parallel:
            self._init_parallel(new_offset)
        else:
            self._connect_single(new_offset)

    def _fetch_range_chunk(self, start: int, length: int) -> bytes:
        end = start + length - 1
        backoff = 1.0
        last_err = None
        for attempt in range(self.max_retries):
            if self.stop_event.is_set():
                raise InterruptedError("Stopped by user")
            resp = None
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
                    raise ValueError(f"Server ignored Range header (returned HTTP 200 instead of 206) at offset {start}")
                if resp.status_code in (429, 503):
                    ra = resp.headers.get("Retry-After", "")
                    wait = min(15.0, float(ra)) if ra.isdigit() else backoff
                    raise OSError(f"HTTP {resp.status_code} (rate-limited/unavailable), wait {wait:.1f}s")
                if resp.status_code != 206:
                    raise OSError(f"HTTP {resp.status_code} (expected 206)")
                cr_start = _parse_content_range_start(resp.headers.get("Content-Range", ""))
                if cr_start is not None and cr_start != start:
                    raise ValueError(f"Mismatched Content-Range start {cr_start} != {start}")
                buf = bytearray()
                for part in resp.iter_content(256 * 1024):
                    if self.stop_event.is_set():
                        raise InterruptedError("Stopped by user")
                    if part:
                        buf.extend(part)
                if len(buf) < length:
                    raise OSError(f"Short read at {start}: got {len(buf)}/{length}")
                return bytes(buf[:length])
            except (InterruptedError, ValueError):
                raise
            except Exception as e:
                last_err = e
                if attempt + 1 >= self.max_retries:
                    break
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
        max_inflight = min(self.workers + 4, 16)
        while self._next_fetch_off < self.total_size and len(self._inflight) < max_inflight:
            length = min(self.chunk_size, self.total_size - self._next_fetch_off)
            self._inflight[self._next_submit_idx] = self._executor.submit(
                self._fetch_range_chunk, self._next_fetch_off, length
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
                self._single_iter = resp.iter_content(256 * 1024)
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
                tqdm.write(f"\n  [WARN] Connection dropped at {fmt_size(offset)}. Reconnecting in {backoff:.0f}s... ({e})")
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
            data = fut.result()
            self.downloaded_bytes += len(data)
            if self.pbar:
                self.pbar.update(len(data))
            return data

        # Single stream
        while True:
            if self.stop_event.is_set():
                raise InterruptedError("Stopped by user")
            try:
                chunk = next(self._single_iter)
                if not chunk:
                    raise StopIteration
                self._single_pos += len(chunk)
                self.downloaded_bytes += len(chunk)
                if self.pbar:
                    self.pbar.update(len(chunk))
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

def load_resume(resume_file: Path, expected_id: str) -> dict | None:
    if not resume_file.exists():
        return None
    try:
        raw = resume_file.read_text(encoding="utf-8").strip()
        if not raw:
            return None
        if raw.startswith("{"):
            data = json.loads(raw)
            if data.get("archive_id") and data.get("archive_id") != expected_id:
                return None
            return data
        # Legacy CSV fallback ("offset,bytes") - only used if size is missing? Better ignore mismatched legacy files safely
        return None
    except Exception:
        return None


def save_resume(resume_file: Path, payload: dict) -> None:
    try:
        tmp = resume_file.with_suffix(resume_file.suffix + ".tmp")
        tmp.write_text(json.dumps(payload), encoding="utf-8")
        os.replace(tmp, resume_file)
    except Exception:
        pass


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


def _find_local_header_resync(reader: ParallelRangeStream, first_bytes: bytes, max_scan: int = 65536) -> bytes | None:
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
                             workers: int, quiet: bool) -> None:
    url = probe["url"]
    compressed_total = probe["size"]
    supports_range = probe["supports_range"]
    resume_file = output_dir / ".akg_resume"

    if not quiet:
        eff_w = workers if (supports_range and compressed_total > 2 * 1024 * 1024) else 1
        print(f"\n  Mode    : ZIP (Index-First Parallel {eff_w}x Stream + CRC32 + Resume)")
        print(f"  [*] Reading master Central Directory index upfront...", flush=True)

    try:
        sess = make_session()
        with RemoteZip(url, session=sess, initial_buffer_size=512 * 1024,
                       support_suffix_range=False, headers={"User-Agent": DEFAULT_UA}) as rz:
            raw_entries = rz.infolist()
            entries = sorted(raw_entries, key=lambda e: e.header_offset)
    except Exception as e:
        sys.exit(f"\n  [ERROR] Failed to fetch ZIP index: {e}\n")

    files_to_get = [e for e in entries if not e.filename.endswith("/")]
    total_uncompressed = sum(e.file_size for e in files_to_get)
    archive_id = make_archive_id(url, compressed_total, str(len(files_to_get)))

    start_entry_idx = 0
    start_offset = 0
    total_bytes_uncompressed = 0
    files_done = 0

    if skip_existing:
        saved = load_resume(resume_file, archive_id)
        if saved and saved.get("type") == "zip":
            if saved.get("complete"):
                if not quiet:
                    tqdm.write("  [*] Archive was already fully extracted according to .akg_resume.")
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
                    # Past the last header -> already complete
                    start_entry_idx = len(entries)
                    start_offset = compressed_total
                if not quiet and start_offset > 0:
                    tqdm.write(f"  [*] Resuming directly from file #{files_done + 1} ({fmt_size(start_offset)} skipped)...")

    if not quiet:
        print(f"  Archive : {fmt_size(compressed_total)} compressed")
        print(f"  Files   : {len(files_to_get):,} files ({fmt_size(total_uncompressed)} uncompressed)")
        print(f"  Output  : {output_dir}\n", flush=True)

    t0 = time.time()
    pbar = tqdm(
        total=compressed_total if compressed_total > 0 else None,
        unit="B",
        unit_scale=True,
        unit_divisor=1024,
        colour="cyan",
        desc="  Extracting",
        leave=True,
        disable=quiet,
        mininterval=0.2,
        bar_format="{desc}: {percentage:3.0f}%|{bar}| {n_fmt}/{total_fmt} [{elapsed}<{remaining}, {rate_fmt}{postfix}]"
        if compressed_total > 0 else "{desc}: {n_fmt} [{elapsed}, {rate_fmt}{postfix}]",
    )

    if start_offset > 0:
        pbar.update(start_offset)

    reader = None
    has_errors = False
    stopped = False
    last_ui_ts = 0.0
    last_save_ts = 0.0
    next_resume_offset = start_offset

    def _flush_resume(complete: bool = False):
        if complete:
            save_resume(resume_file, {
                "version": 2, "type": "zip", "archive_id": archive_id,
                "total_size": compressed_total, "next_offset": compressed_total,
                "extracted_bytes": total_bytes_uncompressed, "files_done": files_done,
                "complete": True,
            })
        else:
            save_resume(resume_file, {
                "version": 2, "type": "zip", "archive_id": archive_id,
                "total_size": compressed_total, "next_offset": next_resume_offset,
                "extracted_bytes": total_bytes_uncompressed, "files_done": files_done,
                "complete": False,
            })

    try:
        if start_entry_idx < len(entries):
            reader = ParallelRangeStream(
                url, compressed_total, start_offset=start_offset,
                workers=workers, supports_range=supports_range,
                pbar=pbar, stop_event=_STOP_EVENT,
            )

        for i in range(start_entry_idx, len(entries)):
            if _STOP_EVENT.is_set():
                stopped = True
                break
            entry = entries[i]
            fname = entry.filename
            dest = safe_dest_path(output_dir, fname)
            if dest is None:
                tqdm.write(f"  [SKIP] Unsafe path blocked (zip-slip): {fname}")
                has_errors = True
                continue

            if fname.endswith("/"):
                dest.mkdir(parents=True, exist_ok=True)
                continue

            next_hdr_off = entries[i + 1].header_offset if (i + 1 < len(entries)) else compressed_total

            # Fast jump for already-existing complete files (does NOT download skipped bytes!)
            if skip_existing and dest.exists():
                try:
                    if dest.stat().st_size == entry.file_size:
                        files_done += 1
                        total_bytes_uncompressed += entry.file_size
                        next_resume_offset = next_hdr_off
                        if next_hdr_off > reader.logical_pos and supports_range:
                            reader.seek_to(next_hdr_off)
                        else:
                            reader.skip_bytes(max(0, next_hdr_off - reader.logical_pos))
                        now = time.time()
                        if now - last_save_ts >= 1.5:
                            _flush_resume(False)
                            last_save_ts = now
                        continue
                except OSError:
                    pass

            # Move stream to this file's header offset (seek if large gap, skip if tiny)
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
                tqdm.write(f"  [ERROR] Unexpected EOF reading header for {fname}")
                has_errors = True
                break
            if hdr[:4] != LOCAL_FILE_HEADER_SIG:
                tqdm.write(f"  [WARN] Header offset shift at {fname}, scanning forward...")
                resynced = _find_local_header_resync(reader, hdr)
                if not resynced:
                    tqdm.write(f"  [ERROR] Could not resynchronize header at {fname}")
                    has_errors = True
                    break
                hdr = resynced

            fname_len, extra_len = struct.unpack_from("<HH", hdr, 26)
            if fname_len + extra_len > 0:
                reader.skip_bytes(fname_len + extra_len)

            comp_size = entry.compress_size
            method = entry.compress_type

            if entry.flag_bits & 0x1:
                tqdm.write(f"  [FAIL] {fname}: Encrypted (password required)")
                if supports_range and next_hdr_off > reader.logical_pos:
                    reader.seek_to(next_hdr_off)
                else:
                    reader.skip_bytes(comp_size)
                next_resume_offset = next_hdr_off
                has_errors = True
                continue

            try:
                decompressor = _make_zip_decompressor(method)
            except Exception as e:
                tqdm.write(f"  [FAIL] {fname}: {e}")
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
                tqdm.write(f"  [FAIL] {fname}: CRC32 mismatch or truncated stream (removed corrupt file)")
                try:
                    dest.unlink(missing_ok=True)
                except Exception:
                    pass
                has_errors = True
                continue

            files_done += 1
            total_bytes_uncompressed += written
            next_resume_offset = next_hdr_off

            now = time.time()
            if now - last_save_ts >= 1.5:
                _flush_resume(False)
                last_save_ts = now

            if now - last_ui_ts >= 0.25:
                cur_pos = reader.logical_pos
                ratio = total_bytes_uncompressed / cur_pos if cur_pos > 0 else 1.0
                est_final = compressed_total * ratio if compressed_total > 0 else total_uncompressed
                pbar.set_postfix_str(
                    f"Out: {fmt_size(total_bytes_uncompressed)} | "
                    f"Ratio: {ratio:.4f}x | "
                    f"Est. Total: {fmt_size(est_final)}",
                    refresh=False,
                )
                last_ui_ts = now

    except InterruptedError:
        stopped = True
    except Exception as e:
        tqdm.write(f"  [STREAM ERROR] {e}")
        has_errors = True
    finally:
        if reader is not None:
            downloaded = reader.downloaded_bytes
            final_pos = reader.logical_pos
            reader.close()
        else:
            downloaded = 0
            final_pos = start_offset
        pbar.close()

    elapsed = time.time() - t0
    speed = downloaded / elapsed if elapsed > 0 else 0
    ok = (not has_errors) and (not stopped)

    if ok:
        if resume_file.exists():
            try:
                resume_file.unlink()
            except Exception:
                pass
    else:
        _flush_resume(False)

    box("  Extraction Complete" if ok else ("  Paused (Resumable)" if stopped else "  Finished with errors"), [
        ("Status", "OK" if ok else ("PAUSED" if stopped else "ERROR")),
        ("Files", f"{files_done:,} / {len(files_to_get):,}"),
        ("Compressed", fmt_size(final_pos)),
        ("Extracted", fmt_size(total_bytes_uncompressed)),
        ("Final Ratio", f"{(total_bytes_uncompressed / final_pos):.4f}x" if final_pos else "N/A"),
        ("Time", fmt_duration(elapsed)),
        ("Speed", f"{fmt_size(int(speed))}/s"),
        ("Saved to", str(output_dir)[:38]),
    ])


# ─── RAR4/RAR5 & Generic Stream Mode (Parallel Range -> bsdtar) ───────────────

def extract_bsdtar_stream(probe: dict, output_dir: Path, bsdtar: str,
                          skip_existing: bool, workers: int, quiet: bool) -> None:
    url = probe["url"]
    archive_type = probe["type"]
    is_rar = archive_type in ("rar4", "rar5", "rar")
    compressed_total = probe["size"]
    supports_range = probe["supports_range"]
    sfx_base = probe.get("sfx_base", 0)
    output_dir.mkdir(parents=True, exist_ok=True)

    resume_file = output_dir / ".akg_resume"
    archive_id = make_archive_id(url, compressed_total, archive_type)

    start_offset = 0
    resuming = False
    archive_solid = False
    rar_fmt = archive_type if archive_type in ("rar4", "rar5") else ""
    out_bytes_prev = 0
    files_prev = 0

    if is_rar and skip_existing and supports_range and rar_fmt:
        saved = load_resume(resume_file, archive_id)
        if saved and saved.get("type") in ("rar4", "rar5"):
            off = int(saved.get("next_offset", 0))
            if 0 < off < (compressed_total or off + 1):
                start_offset = off
                resuming = True
                rar_fmt = saved.get("type", rar_fmt)
                archive_solid = bool(saved.get("solid", False))
                out_bytes_prev = int(saved.get("extracted_bytes", 0))
                files_prev = int(saved.get("files_seen", 0))
                if not quiet:
                    tqdm.write(f"  [*] Resuming directly from file #{files_prev + 1} ({fmt_size(start_offset)} skipped)...")

    if not quiet:
        eff_w = workers if (supports_range and compressed_total > 2 * 1024 * 1024) else 1
        tag = f"Parallel {eff_w}x Stream" + (" + RAR Block/File Resume" if is_rar and rar_fmt else "")
        print(f"\n  Mode    : {archive_type.upper()} ({tag})")
        print(f"  Archive : {fmt_size(compressed_total) if compressed_total else 'Unknown size'} compressed")
        print(f"  Output  : {output_dir}\n", flush=True)

    bsdtar_args = [bsdtar, "-xf", "-", "-C", str(output_dir)]
    # Only pass -k on fresh/byte-0 run; on mid-archive resume, overwrite just the interrupted file cleanly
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

    err_lines = []

    def _bsdtar_err():
        for raw in bsdtar_proc.stderr:
            txt = raw.decode("utf-8", errors="replace").strip()
            if txt:
                err_lines.append(txt)
                if not quiet:
                    tqdm.write(f"  [bsdtar] {txt}")

    err_t = threading.Thread(target=_bsdtar_err, daemon=True)
    err_t.start()

    tracker = None
    if is_rar and rar_fmt in ("rar4", "rar5"):
        sig_len = len(RAR5_SIG if rar_fmt == "rar5" else RAR4_SIG)
        if resuming:
            tracker = RarCheckpointTracker(rar_fmt, start_pos=start_offset, skip_initial=0, archive_solid=archive_solid)
        else:
            tracker = RarCheckpointTracker(rar_fmt, start_pos=0, skip_initial=sfx_base + sig_len)

    t0 = time.time()
    pbar = tqdm(
        total=compressed_total if compressed_total > 0 else None,
        unit="B",
        unit_scale=True,
        unit_divisor=1024,
        colour="cyan",
        desc="  Extracting",
        leave=True,
        disable=quiet,
        mininterval=0.2,
        bar_format="{desc}: {percentage:3.0f}%|{bar}| {n_fmt}/{total_fmt} [{elapsed}<{remaining}, {rate_fmt}{postfix}]"
        if compressed_total > 0 else "{desc}: {n_fmt} [{elapsed}, {rate_fmt}{postfix}]",
    )

    if start_offset > 0:
        pbar.update(start_offset)

    reader = ParallelRangeStream(
        url, compressed_total, start_offset=start_offset,
        workers=workers, supports_range=supports_range,
        pbar=pbar, stop_event=_STOP_EVENT,
    )

    last_ui_ts = 0.0
    last_save_ts = 0.0
    last_saved_hpos = None
    warned_single_solid = False
    stopped = False
    stream_err = None

    def _flush_rar_resume():
        if not tracker or tracker.last_safe_hpos is None or tracker.last_safe_hpos <= 0:
            return
        save_resume(resume_file, {
            "version": 2,
            "type": rar_fmt,
            "archive_id": archive_id,
            "total_size": compressed_total,
            "next_offset": tracker.last_safe_hpos,
            "solid": tracker.archive_solid,
            "extracted_bytes": out_bytes_prev + tracker.uncompressed_seen,
            "files_seen": files_prev + tracker.files_seen,
            "sfx_base": sfx_base,
        })

    try:
        # When resuming mid-RAR, feed synthesized minimal RAR4/RAR5 header first
        if resuming and rar_fmt in ("rar4", "rar5"):
            wrapper = rar_slice_wrapper(rar_fmt, archive_solid)
            if wrapper:
                bsdtar_proc.stdin.write(wrapper)

        while True:
            if _STOP_EVENT.is_set():
                stopped = True
                break
            if bsdtar_proc.poll() is not None:
                break
            chunk = reader.read_some(512 * 1024)
            if not chunk:
                break
            if tracker is not None:
                tracker.feed(chunk)
                if tracker.encrypted_headers and not warned_single_solid:
                    warned_single_solid = True
                    tqdm.write("  [WARN] Encrypted RAR headers (-hp) detected; cannot track resume offsets.")
                if not warned_single_solid and tracker.is_single_solid_block():
                    warned_single_solid = True
                    tqdm.write("  [INFO] Single solid block detected — cannot resume mid-block if stopped.")
            bsdtar_proc.stdin.write(chunk)

            now = time.time()
            if tracker is not None and tracker.last_safe_hpos is not None:
                if tracker.last_safe_hpos != last_saved_hpos and (now - last_save_ts >= 1.0):
                    _flush_rar_resume()
                    last_saved_hpos = tracker.last_safe_hpos
                    last_save_ts = now

            if now - last_ui_ts >= 0.25:
                cur_pos = reader.logical_pos
                if tracker is not None and tracker.uncompressed_seen > 0:
                    est_out = out_bytes_prev + tracker.uncompressed_seen
                    ratio = est_out / cur_pos if cur_pos > 0 else 1.0
                    est_final = compressed_total * ratio if compressed_total > 0 else est_out
                    pbar.set_postfix_str(
                        f"Out: {fmt_size(est_out)} | "
                        f"Ratio: {ratio:.4f}x | "
                        f"Est. Total: {fmt_size(est_final)}",
                        refresh=False,
                    )
                last_ui_ts = now

    except BrokenPipeError:
        pass
    except InterruptedError:
        stopped = True
    except Exception as e:
        stream_err = e
        tqdm.write(f"  [STREAM ERROR] {e}")
    finally:
        downloaded = reader.downloaded_bytes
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
        pbar.close()

    elapsed = time.time() - t0
    speed = downloaded / elapsed if elapsed > 0 else 0
    ok = (not stopped) and (stream_err is None) and (bsdtar_proc.returncode == 0)

    if ok:
        if resume_file.exists():
            try:
                resume_file.unlink()
            except Exception:
                pass
    elif tracker is not None:
        _flush_rar_resume()

    est_out = (out_bytes_prev + tracker.uncompressed_seen) if tracker is not None else final_pos
    files_lbl = f"{files_prev + tracker.files_seen:,}" if tracker is not None else "N/A"

    box("  Extraction Complete" if ok else ("  Paused (Resumable)" if stopped else "  Finished with errors"), [
        ("Status", "OK" if ok else ("PAUSED" if stopped else f"ERROR ({bsdtar_proc.returncode})")),
        ("Files", files_lbl),
        ("Compressed", fmt_size(final_pos)),
        ("Extracted", fmt_size(est_out)),
        ("Final Ratio", f"{(est_out / final_pos):.4f}x" if final_pos else "N/A"),
        ("Time", fmt_duration(elapsed)),
        ("Speed", f"{fmt_size(int(speed))}/s"),
        ("Saved to", str(output_dir)[:38]),
    ])
    if not ok and not stopped:
        sys.exit(1)


# ─── CLI Entrypoint ───────────────────────────────────────────────────────────

def main() -> None:
    def_w = default_workers()
    p = argparse.ArgumentParser(
        prog="extract",
        description="Extract ZIP, RAR, TAR, 7Z archives directly from a URL.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument("url", help="URL of the archive")
    p.add_argument("output_dir", nargs="?", default="./extracted", help="Output directory (default: ./extracted)")
    p.add_argument("--info", "-i", action="store_true", help="Show archive info without extracting (ZIP only)")
    p.add_argument("--skip-existing", "-s", action="store_true", help="Skip existing files & resume from .akg_resume")
    p.add_argument("--workers", "-w", metavar="N", type=int, default=def_w,
                   help=f"Parallel HTTP Range connections (default: {def_w} auto from CPU)")
    p.add_argument("--retry", metavar="N", type=int, default=8, help="Max retries per chunk (default: 8)")
    p.add_argument("--force-zip", action="store_true", help="Force ZIP mode even if not detected")
    p.add_argument("--force-stream", action="store_true", help="Force bsdtar raw stream pipe even for ZIP")
    p.add_argument("--quiet", "-q", action="store_true", help="Suppress progress output")

    args = p.parse_args()
    workers = max(1, min(16, args.workers))

    if not args.quiet:
        print(BANNER)

    output_dir = Path(args.output_dir).resolve()
    output_dir.mkdir(parents=True, exist_ok=True)

    if not args.quiet:
        print(f"\n  Detecting archive type...")
    probe = probe_remote(args.url)
    if args.force_zip:
        probe["type"] = "zip"

    if not args.quiet:
        print(f"  Type    : {probe['type'].upper()}")
        print(f"  Range   : {'YES (parallel ' + str(workers) + 'x)' if probe['supports_range'] else 'NO (single stream)'}", flush=True)

    if args.info:
        if probe["type"] != "zip":
            print("\n  [WARN] --info only works for ZIP. RAR has no unified central index.\n")
            sys.exit(0)
        try:
            sess = make_session()
            with RemoteZip(probe["url"], session=sess, initial_buffer_size=512 * 1024,
                           support_suffix_range=False, headers={"User-Agent": DEFAULT_UA}) as z:
                entries = [e for e in z.infolist() if not e.filename.endswith("/")]
        except Exception as e:
            sys.exit(f"\n  [ERROR] {e}\n")

        total_unc = sum(e.file_size for e in entries)
        total_comp = sum(e.compress_size for e in entries)
        methods = {}
        for e in entries:
            m = COMPRESSION_NAMES.get(e.compress_type, f"method {e.compress_type}")
            methods[m] = methods.get(m, 0) + 1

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
        extract_zip_index_stream(probe, output_dir, args.skip_existing, workers, args.quiet)
    else:
        bsdtar = find_bsdtar()
        if not bsdtar:
            print("\n  [ERROR] Not found: bsdtar")
            print("  Place bsdtar.exe in this folder or 'Tools used'.\n")
            sys.exit(1)
        extract_bsdtar_stream(probe, output_dir, bsdtar, args.skip_existing, workers, args.quiet)


if __name__ == "__main__":
    main()
