#!/usr/bin/env python3
"""
AkgXtract v3 — PyWebView (Edge WebView2) Desktop Shell
True native Windows Aero Snap (top/left/right/4-corner snap, Snap Assist, Win+Arrows,
DWM drop shadow, minimize/maximize animations) with custom frameless HTML titlebar.
"""

import ctypes
import json
import os
import subprocess
import sys
import threading
from pathlib import Path

import requests
import urllib3
import webview

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)


def _get_app_dir() -> str:
    if getattr(sys, "frozen", False) or "__compiled__" in globals():
        return os.path.dirname(os.path.abspath(sys.executable))
    return os.path.dirname(os.path.abspath(__file__))


APP_DIR = _get_app_dir()

# Keep references alive so GC never collects Win32 callbacks
_WNDPROC_REFS = {}
_ORIG_PROCS = {}


def get_resume_dir() -> Path:
    if os.name == "nt":
        base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
        return Path(base) / "AkgXtract" / "resumes"
    xdg = os.environ.get("XDG_DATA_HOME") or str(Path.home() / ".local" / "share")
    return Path(xdg) / "akgxtract" / "resumes"


def _base_url(url: str) -> str:
    return (url or "").split("?", 1)[0].split("#", 1)[0].strip().lower()


def _norm_dir_str(path_str: str) -> str:
    if not path_str:
        return ""
    s = path_str[4:] if path_str.startswith("\\\\?\\") else path_str
    return os.path.normcase(os.path.abspath(s))


def _is_dir_alive(path_str: str) -> bool:
    if not path_str:
        return False
    s = path_str[4:] if path_str.startswith("\\\\?\\") else path_str
    if os.name == "nt":
        drv = os.path.splitdrive(s)[0]
        if drv and not os.path.isdir(drv + os.sep):
            return True
    if not os.path.isdir(s):
        return False
    try:
        with os.scandir(s) as it:
            return next(it, None) is not None
    except Exception:
        return True


def prune_resumes(max_age_days: int = 30) -> int:
    removed = 0
    try:
        import time
        rdir = get_resume_dir()
        if not rdir.exists():
            return 0
        cutoff = time.time() - (max_age_days * 86400)
        for p in rdir.glob("*.json"):
            try:
                if p.stat().st_mtime < cutoff:
                    p.unlink()
                    removed += 1
                    continue
                data = json.loads(p.read_text(encoding="utf-8"))
                if not _is_dir_alive(str(data.get("output_dir", ""))):
                    p.unlink()
                    removed += 1
            except Exception:
                pass
    except Exception:
        pass
    return removed


def auto_workers() -> int:
    return max(4, min(12, (os.cpu_count() or 2) * 2))


def find_exe() -> str:
    exe_name = "akgxtract.exe" if sys.platform == "win32" else "extract"
    candidates = [
        os.path.join(APP_DIR, "backend", exe_name),
        os.path.join(APP_DIR, exe_name),
        os.path.join(APP_DIR, "build2.py"),
    ]
    for path in candidates:
        if os.path.exists(path):
            return path
    return os.path.join(APP_DIR, "build2.py")


def resolve_ankergames_url(url: str) -> str:
    if "ankergames" not in url.lower():
        return url
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
        ),
        "Accept": "*/*",
    }
    try:
        with requests.get(
            url, headers=headers, stream=True, allow_redirects=True, timeout=10, verify=False
        ) as resp:
            if resp.url and resp.url != url:
                return resp.url
    except Exception:
        pass
    return url


def _kill_process_tree(pid: int) -> None:
    if sys.platform == "win32":
        try:
            subprocess.call(
                ["taskkill", "/F", "/T", "/PID", str(pid)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except Exception:
            pass
    else:
        try:
            os.killpg(os.getpgid(pid), 9)
        except Exception:
            pass


def _popen_kwargs() -> dict:
    kw = {}
    if sys.platform == "win32":
        kw["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    else:
        kw["start_new_session"] = True
    return kw


def _get_hwnd(win):
    if sys.platform != "win32" or win is None:
        return None
    try:
        native = getattr(win, "native", None)
        if native is not None and hasattr(native, "Handle"):
            return int(native.Handle.ToInt64())
    except Exception:
        pass
    return None


def _install_native_frameless_ui_thread(hwnd: int) -> None:
    """MUST run on the WinForms UI thread. Subclasses WM_NCCALCSIZE & WM_NCACTIVATE."""
    if hwnd in _WNDPROC_REFS:
        return

    class RECT(ctypes.Structure):
        _fields_ = [
            ("left", ctypes.c_long), ("top", ctypes.c_long),
            ("right", ctypes.c_long), ("bottom", ctypes.c_long),
        ]

    class NCCALCSIZE_PARAMS(ctypes.Structure):
        _fields_ = [("rgrc", RECT * 3), ("lppos", ctypes.c_void_p)]

    class MARGINS(ctypes.Structure):
        _fields_ = [
            ("cxLeftWidth", ctypes.c_int), ("cxRightWidth", ctypes.c_int),
            ("cyTopHeight", ctypes.c_int), ("cyBottomHeight", ctypes.c_int),
        ]

    WNDPROC = ctypes.WINFUNCTYPE(
        ctypes.c_ssize_t, ctypes.c_void_p, ctypes.c_uint, ctypes.c_size_t, ctypes.c_ssize_t
    )

    user32 = ctypes.windll.user32
    user32.CallWindowProcW.argtypes = [
        ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint, ctypes.c_size_t, ctypes.c_ssize_t
    ]
    user32.CallWindowProcW.restype = ctypes.c_ssize_t
    user32.SetWindowLongPtrW.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p]
    user32.SetWindowLongPtrW.restype = ctypes.c_void_p
    user32.IsZoomed.argtypes = [ctypes.c_void_p]
    user32.IsZoomed.restype = ctypes.c_int
    user32.GetSystemMetrics.argtypes = [ctypes.c_int]
    user32.GetSystemMetrics.restype = ctypes.c_int
    user32.SetWindowPos.argtypes = [
        ctypes.c_void_p, ctypes.c_void_p,
        ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_uint,
    ]
    user32.SetWindowPos.restype = ctypes.c_int

    WM_NCCALCSIZE = 0x0083
    WM_NCACTIVATE = 0x0086
    WM_NCDESTROY = 0x0082
    GWLP_WNDPROC = -4

    def _wndproc(h, msg, wp, lp):
        orig = _ORIG_PROCS.get(hwnd)
        try:
            if msg == WM_NCCALCSIZE and wp:
                # When maximized, inset client rect by invisible resize frame so nothing clips off-screen
                if user32.IsZoomed(h):
                    pad = user32.GetSystemMetrics(92)  # SM_CXPADDEDBORDER
                    fx = user32.GetSystemMetrics(32) + pad  # SM_CXSIZEFRAME
                    fy = user32.GetSystemMetrics(33) + pad  # SM_CYSIZEFRAME
                    params = ctypes.cast(lp, ctypes.POINTER(NCCALCSIZE_PARAMS)).contents
                    params.rgrc[0].left += fx
                    params.rgrc[0].top += fy
                    params.rgrc[0].right -= fx
                    params.rgrc[0].bottom -= fy
                return 0
            if msg == WM_NCACTIVATE:
                # Prevent OS from repainting old border/titlebar on focus change
                return user32.CallWindowProcW(orig, h, msg, wp, -1) if orig else 1
            if msg == WM_NCDESTROY and orig:
                user32.SetWindowLongPtrW(h, GWLP_WNDPROC, orig)
                _WNDPROC_REFS.pop(hwnd, None)
                _ORIG_PROCS.pop(hwnd, None)
                return user32.CallWindowProcW(orig, h, msg, wp, lp)
        except Exception:
            pass
        return user32.CallWindowProcW(orig, h, msg, wp, lp) if orig else 0

    cb = WNDPROC(_wndproc)
    h_ptr = ctypes.c_void_p(hwnd)
    orig_proc = user32.SetWindowLongPtrW(h_ptr, GWLP_WNDPROC, ctypes.cast(cb, ctypes.c_void_p))
    if not orig_proc:
        return
    _WNDPROC_REFS[hwnd] = cb
    _ORIG_PROCS[hwnd] = orig_proc

    # Native DWM drop shadow (and Win11 rounded corners + dark border fallback)
    try:
        dwmapi = ctypes.windll.dwmapi
        dwmapi.DwmExtendFrameIntoClientArea.argtypes = [ctypes.c_void_p, ctypes.POINTER(MARGINS)]
        dwmapi.DwmExtendFrameIntoClientArea.restype = ctypes.c_long
        margins = MARGINS(1, 1, 1, 1)
        dwmapi.DwmExtendFrameIntoClientArea(h_ptr, ctypes.byref(margins))

        dwmapi.DwmSetWindowAttribute.argtypes = [
            ctypes.c_void_p, ctypes.c_uint, ctypes.c_void_p, ctypes.c_uint
        ]
        dwmapi.DwmSetWindowAttribute.restype = ctypes.c_long
        dark = ctypes.c_int(1)
        dwmapi.DwmSetWindowAttribute(h_ptr, 20, ctypes.byref(dark), ctypes.sizeof(dark))
        corner_round = ctypes.c_int(2)
        dwmapi.DwmSetWindowAttribute(h_ptr, 33, ctypes.byref(corner_round), ctypes.sizeof(corner_round))
    except Exception:
        pass

    # Trigger WM_NCCALCSIZE immediately to strip the OS titlebar before first paint
    SWP_FLAGS = 0x0001 | 0x0002 | 0x0004 | 0x0010 | 0x0020  # NOSIZE|NOMOVE|NOZORDER|NOACTIVATE|FRAMECHANGED
    user32.SetWindowPos(h_ptr, None, 0, 0, 0, 0, SWP_FLAGS)


def _schedule_native_frameless(win) -> None:
    """Safely schedule the subclass hook onto WinForms' UI thread (non-blocking BeginInvoke)."""
    if sys.platform != "win32" or win is None:
        return
    try:
        native = getattr(win, "native", None)
        if native is None or not getattr(native, "IsHandleCreated", False):
            return
        hwnd = int(native.Handle.ToInt64())
        if hwnd in _WNDPROC_REFS:
            return
        from System import Action
        native.BeginInvoke(Action(lambda: _install_native_frameless_ui_thread(hwnd)))
    except Exception:
        pass


def _win_read_clipboard() -> str:
    if sys.platform != "win32":
        return ""
    CF_UNICODETEXT = 13
    user32 = ctypes.windll.user32
    kernel32 = ctypes.windll.kernel32
    user32.OpenClipboard.argtypes = [ctypes.c_void_p]
    user32.OpenClipboard.restype = ctypes.c_int
    user32.GetClipboardData.argtypes = [ctypes.c_uint]
    user32.GetClipboardData.restype = ctypes.c_void_p
    user32.CloseClipboard.argtypes = []
    kernel32.GlobalLock.argtypes = [ctypes.c_void_p]
    kernel32.GlobalLock.restype = ctypes.c_void_p
    kernel32.GlobalUnlock.argtypes = [ctypes.c_void_p]
    if not user32.OpenClipboard(None):
        return ""
    try:
        handle = user32.GetClipboardData(CF_UNICODETEXT)
        if not handle:
            return ""
        ptr = kernel32.GlobalLock(handle)
        if not ptr:
            return ""
        try:
            return ctypes.wstring_at(ptr) or ""
        finally:
            kernel32.GlobalUnlock(handle)
    finally:
        user32.CloseClipboard()


def _win_write_clipboard(text: str) -> bool:
    if sys.platform != "win32":
        return False
    CF_UNICODETEXT = 13
    GMEM_MOVEABLE = 0x0002
    user32 = ctypes.windll.user32
    kernel32 = ctypes.windll.kernel32
    user32.OpenClipboard.argtypes = [ctypes.c_void_p]
    user32.OpenClipboard.restype = ctypes.c_int
    user32.EmptyClipboard.argtypes = []
    user32.EmptyClipboard.restype = ctypes.c_int
    user32.SetClipboardData.argtypes = [ctypes.c_uint, ctypes.c_void_p]
    user32.SetClipboardData.restype = ctypes.c_void_p
    user32.CloseClipboard.argtypes = []
    kernel32.GlobalAlloc.argtypes = [ctypes.c_uint, ctypes.c_size_t]
    kernel32.GlobalAlloc.restype = ctypes.c_void_p
    kernel32.GlobalLock.argtypes = [ctypes.c_void_p]
    kernel32.GlobalLock.restype = ctypes.c_void_p
    kernel32.GlobalUnlock.argtypes = [ctypes.c_void_p]
    kernel32.GlobalFree.argtypes = [ctypes.c_void_p]

    data = (text or "").encode("utf-16-le") + b"\x00\x00"
    if not user32.OpenClipboard(None):
        return False
    hmem = None
    try:
        user32.EmptyClipboard()
        hmem = kernel32.GlobalAlloc(GMEM_MOVEABLE, len(data))
        if not hmem:
            return False
        ptr = kernel32.GlobalLock(hmem)
        if not ptr:
            kernel32.GlobalFree(hmem)
            return False
        try:
            ctypes.memmove(ptr, data, len(data))
        finally:
            kernel32.GlobalUnlock(hmem)
        if not user32.SetClipboardData(CF_UNICODETEXT, hmem):
            kernel32.GlobalFree(hmem)
            return False
        hmem = None
        return True
    finally:
        user32.CloseClipboard()


class BridgeAPI:
    """JS-API exposed as window.pywebview.api. Keep internal attrs prefixed with '_'."""

    def __init__(self):
        self._window = None
        self._proc = None
        self._lock = threading.Lock()
        self._running = False
        self._stopped_by_user = False
        self._run_gen = 0
        self._exe = find_exe()
        self._maximized = False

    def _emit(self, payload: dict) -> None:
        win = self._window
        if win is None:
            return
        try:
            js = f"window.akgEvent && window.akgEvent({json.dumps(payload, ensure_ascii=False)});"
            win.evaluate_js(js)
        except Exception:
            pass

    def _log(self, msg: str, level: str = "info") -> None:
        self._emit({"type": "log", "level": level, "msg": msg})

    def get_init_info(self) -> dict:
        pruned = prune_resumes()
        return {
            "pruned": pruned,
            "auto_workers": auto_workers(),
            "exe_name": os.path.basename(self._exe),
            "has_backend": os.path.exists(self._exe),
            "default_out": str(Path.home() / "Downloads" / "AkgXtract"),
            "is_windows": sys.platform == "win32",
            "resume_dir": str(get_resume_dir()),
        }

    def check_resume(self, out_dir: str, url: str = "", respect_out: bool = False) -> dict:
        try:
            prune_resumes()
            rdir = get_resume_dir()
            if not rdir.exists():
                return {"exists": False}
            url_b = _base_url(url)
            if not url_b:
                return {"exists": False}
            base_out = _norm_dir_str(out_dir)
            files = sorted(rdir.glob("*.json"), key=lambda x: x.stat().st_mtime, reverse=True)
            for p in files:
                try:
                    data = json.loads(p.read_text(encoding="utf-8"))
                    if data.get("complete"):
                        continue
                    ub = _base_url(str(data.get("url_base", "")))
                    ob = _base_url(str(data.get("orig_url_base", "")))
                    if url_b not in (ub, ob):
                        continue

                    out_str = str(data.get("output_dir", "") or "")
                    arch_name = str(data.get("archive_name", "") or "")
                    base_dir = str(data.get("base_dir", "") or "")
                    sub_flag = data.get("subfolder")

                    if not base_dir and out_str:
                        op = Path(out_str)
                        if arch_name and op.name.lower() == arch_name.lower():
                            base_dir = str(op.parent)
                            if sub_flag is None:
                                sub_flag = True
                        else:
                            base_dir = out_str
                            if sub_flag is None:
                                sub_flag = False
                    if sub_flag is None:
                        sub_flag = False

                    if respect_out and base_out:
                        saved_out = _norm_dir_str(out_str)
                        saved_base = _norm_dir_str(base_dir)
                        if base_out not in (saved_out, saved_base):
                            continue

                    return {
                        "exists": True,
                        "type": str(data.get("type", "")).upper(),
                        "name": arch_name,
                        "next_offset": int(data.get("next_offset", 0)),
                        "files": int(data.get("files_done", data.get("files_seen", 0))),
                        "total_size": int(data.get("total_size", 0)),
                        "output_dir": out_str,
                        "base_dir": base_dir or out_str,
                        "subfolder": bool(sub_flag),
                    }
                except Exception:
                    continue
            return {"exists": False}
        except Exception:
            return {"exists": False}

    def start(self, url: str, out_dir: str, opts: dict) -> dict:
        url = (url or "").strip()
        out_dir = (out_dir or "").strip() or str(Path.home() / "Downloads" / "AkgXtract")
        if not url:
            return {"ok": False, "error": "URL field is empty."}
        with self._lock:
            if self._running:
                return {"ok": False, "error": "Extraction already running."}
            self._running = True
            self._stopped_by_user = False
            self._run_gen += 1
            gen = self._run_gen

        threading.Thread(
            target=self._run_worker, args=(gen, url, out_dir, opts or {}), daemon=True
        ).start()
        return {"ok": True}

    def _run_worker(self, gen: int, url: str, out_dir: str, opts: dict) -> None:
        done_sent = False
        try:
            if "ankergames" in url.lower():
                self._log("[*] AnkerGames URL detected — resolving direct download link...", "info")
                real_url = resolve_ankergames_url(url)
                if self._stopped_by_user or self._run_gen != gen:
                    self._emit({"type": "done", "status": "paused", "code": 0})
                    done_sent = True
                    return
                if real_url and real_url != url:
                    url = real_url
                    self._emit({"type": "url_resolved", "url": real_url})
                    self._log(f"[*] Resolved link: {real_url}", "ok")
                else:
                    self._log("[WARN] Could not resolve redirect; trying original URL.", "warn")

            workers = max(1, min(16, int(opts.get("workers") or auto_workers())))
            exe = find_exe()
            self._exe = exe
            if not os.path.exists(exe):
                self._log(f"[ERROR] Backend not found: {exe}", "err")
                self._emit({"type": "done", "status": "error", "code": 1})
                done_sent = True
                return

            cmd = [sys.executable, exe, url, out_dir] if exe.endswith(".py") else [exe, url, out_dir]
            cmd += ["--json-progress", "--workers", str(workers)]
            if opts.get("skip_existing"):
                cmd.append("--skip-existing")
            if opts.get("info_only"):
                cmd.append("--info")
            if opts.get("force_zip"):
                cmd.append("--force-zip")
            if opts.get("force_stream"):
                cmd.append("--force-stream")
            if opts.get("subfolder", True) and not opts.get("info_only"):
                cmd.append("--subfolder")

            self._emit({"type": "starting", "workers": workers})
            self._log(f"[*] Launching {os.path.basename(exe)} ({workers} workers)", "info")

            env = os.environ.copy()
            env.pop("_MEIPASS2", None)
            env.pop("_MEIPASS", None)
            env["PYTHONIOENCODING"] = "utf-8"
            env["PYTHONUNBUFFERED"] = "1"

            proc = subprocess.Popen(
                cmd,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                shell=False,
                env=env,
                **_popen_kwargs(),
            )
            with self._lock:
                self._proc = proc

            for raw in iter(proc.stdout.readline, ""):
                line = raw.strip()
                if not line:
                    continue
                if line.startswith("{"):
                    try:
                        evt = json.loads(line)
                        if isinstance(evt, dict) and "type" in evt:
                            if evt["type"] == "done":
                                done_sent = True
                            self._emit(evt)
                            continue
                    except Exception:
                        pass
                self._log(line, "muted")

            proc.wait()
            rc = proc.returncode
            if not done_sent:
                st = "paused" if self._stopped_by_user else ("ok" if rc == 0 else "error")
                self._emit({"type": "done", "status": st, "code": rc})
        except Exception as e:
            self._log(f"[ERROR] {e}", "err")
            if not done_sent:
                self._emit({"type": "done", "status": "error", "code": -1})
        finally:
            with self._lock:
                self._proc = None
                if self._run_gen == gen:
                    self._running = False

    def stop(self) -> dict:
        with self._lock:
            self._stopped_by_user = True
            proc = self._proc
        if proc is None or proc.poll() is not None:
            return {"ok": True}

        self._log("[!] Stopping gracefully & flushing .akg_resume...", "warn")
        try:
            if proc.stdin:
                proc.stdin.write("STOP\n")
                proc.stdin.flush()
        except Exception:
            _kill_process_tree(proc.pid)
            return {"ok": True}

        def _watchdog():
            try:
                proc.wait(timeout=2.5)
            except Exception:
                if proc.poll() is None:
                    _kill_process_tree(proc.pid)

        threading.Thread(target=_watchdog, daemon=True).start()
        return {"ok": True}

    def browse_folder(self, current: str = "") -> dict:
        if self._window is None:
            return {"path": ""}
        try:
            dlg_type = getattr(getattr(webview, "FileDialog", None), "FOLDER", None)
            if dlg_type is None:
                dlg_type = webview.FOLDER_DIALOG
            res = self._window.create_file_dialog(
                dlg_type,
                directory=current if (current and os.path.isdir(current)) else str(Path.home()),
            )
            if res and len(res) > 0:
                return {"path": str(res[0])}
        except Exception as e:
            self._log(f"[WARN] Folder dialog failed: {e}", "warn")
        return {"path": ""}

    def open_folder(self, path: str) -> dict:
        try:
            if not path:
                return {"ok": False}
            Path(path).mkdir(parents=True, exist_ok=True)
            if sys.platform == "win32":
                os.startfile(path)
            elif sys.platform == "darwin":
                subprocess.Popen(["open", path])
            else:
                subprocess.Popen(["xdg-open", path])
            return {"ok": True}
        except Exception:
            return {"ok": False}

    def read_clipboard(self) -> dict:
        return {"text": _win_read_clipboard().strip()}

    def write_clipboard(self, text: str) -> dict:
        return {"ok": _win_write_clipboard(str(text or ""))}

    def minimize(self) -> None:
        if self._window:
            self._window.minimize()

    def toggle_maximize(self) -> None:
        hwnd = _get_hwnd(self._window)
        if sys.platform == "win32" and hwnd:
            try:
                user32 = ctypes.windll.user32
                user32.IsZoomed.argtypes = [ctypes.c_void_p]
                user32.IsZoomed.restype = ctypes.c_int
                user32.ShowWindow.argtypes = [ctypes.c_void_p, ctypes.c_int]
                user32.ShowWindow.restype = ctypes.c_int
                h = ctypes.c_void_p(hwnd)
                user32.ShowWindow(h, 9 if user32.IsZoomed(h) else 3)  # SW_RESTORE : SW_MAXIMIZE
                return
            except Exception:
                pass
        if self._window:
            if self._maximized:
                self._window.restore()
                self._maximized = False
            else:
                self._window.maximize()
                self._maximized = True

    def close(self) -> None:
        self.cleanup()
        if self._window:
            self._window.destroy()

    def start_resize(self, ht_code: int) -> None:
        """Dispatch double-click maximize + ReleaseCapture + WM_NCLBUTTONDOWN onto the WinForms UI thread."""
        if sys.platform != "win32" or not self._window:
            return
        native = getattr(self._window, "native", None)
        hwnd = _get_hwnd(self._window)
        if native is None or not hwnd:
            return
        ht = int(ht_code)

        def _do_nc():
            import time
            try:
                class POINT(ctypes.Structure):
                    _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]

                class RECT(ctypes.Structure):
                    _fields_ = [
                        ("left", ctypes.c_long), ("top", ctypes.c_long),
                        ("right", ctypes.c_long), ("bottom", ctypes.c_long),
                    ]

                u = ctypes.windll.user32
                u.GetCursorPos.argtypes = [ctypes.POINTER(POINT)]
                u.GetCursorPos.restype = ctypes.c_int
                u.GetWindowRect.argtypes = [ctypes.c_void_p, ctypes.POINTER(RECT)]
                u.GetWindowRect.restype = ctypes.c_int
                u.GetDoubleClickTime.argtypes = []
                u.GetDoubleClickTime.restype = ctypes.c_uint
                u.GetSystemMetrics.argtypes = [ctypes.c_int]
                u.GetSystemMetrics.restype = ctypes.c_int
                u.IsZoomed.argtypes = [ctypes.c_void_p]
                u.IsZoomed.restype = ctypes.c_int
                u.ShowWindow.argtypes = [ctypes.c_void_p, ctypes.c_int]
                u.ShowWindow.restype = ctypes.c_int
                u.GetAsyncKeyState.argtypes = [ctypes.c_int]
                u.GetAsyncKeyState.restype = ctypes.c_short
                u.ReleaseCapture.argtypes = []
                u.ReleaseCapture.restype = ctypes.c_int
                u.PostMessageW.argtypes = [
                    ctypes.c_void_p, ctypes.c_uint, ctypes.c_size_t, ctypes.c_ssize_t
                ]
                u.PostMessageW.restype = ctypes.c_int

                h = ctypes.c_void_p(hwnd)
                pt = POINT()
                rc = RECT()
                u.GetCursorPos(ctypes.byref(pt))
                u.GetWindowRect(h, ctypes.byref(rc))

                # Detect double-click before checking mouse-held state (handles fast clicks & modal move loop)
                if ht == 2:
                    now = time.monotonic()
                    dbl_s = max(0.25, u.GetDoubleClickTime() / 1000.0)
                    cx = max(4, u.GetSystemMetrics(36))  # SM_CXDOUBLECLK
                    cy = max(4, u.GetSystemMetrics(37))  # SM_CYDOUBLECLK
                    prev = getattr(self, "_last_cap", None)
                    win_pos = (rc.left, rc.top)

                    if (
                        prev is not None
                        and (now - prev[0]) <= dbl_s
                        and abs(pt.x - prev[1]) <= cx
                        and abs(pt.y - prev[2]) <= cy
                        and prev[3] == win_pos
                    ):
                        self._last_cap = None
                        u.ShowWindow(h, 9 if u.IsZoomed(h) else 3)  # SW_RESTORE : SW_MAXIMIZE
                        return

                    self._last_cap = (now, pt.x, pt.y, win_pos)

                if not (u.GetAsyncKeyState(0x01) & 0x8000):
                    return

                lparam = ((pt.y & 0xFFFF) << 16) | (pt.x & 0xFFFF)
                u.ReleaseCapture()
                u.PostMessageW(h, 0x00A1, ht, lparam)  # WM_NCLBUTTONDOWN
            except Exception as e:
                print(f"[start_resize] {e}", flush=True)

        try:
            from System import Action
            native.BeginInvoke(Action(_do_nc))
        except Exception as e:
            print(f"[BeginInvoke] {e}", flush=True)





    def cleanup(self) -> None:
        with self._lock:
            self._stopped_by_user = True
            proc = self._proc
        if proc is not None and proc.poll() is None:
            _kill_process_tree(proc.pid)


def main():
    api = BridgeAPI()
    html_file = Path(APP_DIR) / "web" / "index.html"
    if not html_file.exists():
        sys.exit(f"[ERROR] Missing UI file: {html_file}")

    icon_file = os.path.join(APP_DIR, "downloader_icon.ico")
    # frameless=False keeps real WS_OVERLAPPEDWINDOW so native Aero Snap works 100%;
    # _schedule_native_frameless subclasses WM_NCCALCSIZE to hide the OS titlebar cleanly.
    win = webview.create_window(
        title="AkgXtract v3",
        url=html_file.resolve().as_uri(),
        js_api=api,
        width=1120,
        height=740,
        min_size=(960, 640),
        frameless=False,
        resizable=True,
        text_select=True,
        background_color="#060910",
    )
    api._window = win
    try:
        win.events.before_show += lambda: _schedule_native_frameless(win)
        win.events.shown += lambda: _schedule_native_frameless(win)
        win.events.closed += api.cleanup
    except Exception:
        pass

    start_kw = {"debug": False}
    if sys.platform == "win32":
        start_kw["gui"] = "edgechromium"
    if os.path.exists(icon_file):
        try:
            webview.start(icon=icon_file, **start_kw)
            return
        except TypeError:
            pass
    webview.start(**start_kw)


if __name__ == "__main__":
    main()
