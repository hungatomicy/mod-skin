"""
Local HTTP Server for AoV Mod Skin Porter Web UI (Python stdlib only).
Launches a clean standalone window via Edge/Chrome --app mode (with default browser fallback).
"""

from __future__ import annotations

import json
import os
import platform
import shutil
import socket
import subprocess
import sys
import threading
import time
import traceback
import uuid
import webbrowser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict
from urllib.parse import parse_qs, quote, unquote, urlparse

import core
import custom_builder
import direct_modder
import hero_tools
import skin_library
import zstd_codec

APP_DIR = Path(__file__).resolve().parent
STATIC_DIR = APP_DIR / "static"
IS_WINDOWS = sys.platform.startswith("win")
IS_IOS = (
    os.environ.get("AOV_IOS_APP") == "1"
    or platform.machine().startswith(("iPhone", "iPad"))
    or "a-Shell" in str(Path.home())
    or "/var/mobile/" in str(Path.home())
)
_env_root = os.environ.get("AOV_DATA_ROOT", "").strip()
PARENT_DIR = Path(_env_root).resolve() if _env_root else APP_DIR.parent

JOBS: Dict[str, Dict[str, Any]] = {}
JOBS_LOCK = threading.Lock()


def _detect_lan_ip() -> str:
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("8.8.8.8", 80))
            return s.getsockname()[0]
    except Exception:
        return "127.0.0.1"


def pick_folder_windows(title: str = "Chọn thư mục", initial_dir: str = "") -> str:
    """Open native Windows Explorer folder picker in a clean isolated Python subprocess."""
    if not IS_WINDOWS:
        return ""
    script = (
        "import sys, tkinter as tk; from tkinter import filedialog; "
        "root = tk.Tk(); root.withdraw(); root.attributes('-topmost', True); "
        "p = filedialog.askdirectory(title=sys.argv[1], initialdir=sys.argv[2] or None); "
        "root.destroy(); print(p or '', end='')"
    )
    init = initial_dir if initial_dir and Path(initial_dir).exists() else str(PARENT_DIR)
    res = subprocess.run(
        [sys.executable, "-c", script, title, init],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=300,
    )
    return res.stdout.strip()


def pick_file_windows(title: str = "Chọn file", initial_dir: str = "", ext_filter: str = "*.ipa") -> str:
    """Open native Windows file picker in an isolated Python subprocess."""
    if not IS_WINDOWS:
        return ""
    script = (
        "import sys, tkinter as tk; from tkinter import filedialog; "
        "root = tk.Tk(); root.withdraw(); root.attributes('-topmost', True); "
        "p = filedialog.askopenfilename(title=sys.argv[1], initialdir=sys.argv[2] or None, "
        "filetypes=[('File IPA', sys.argv[3]), ('All files', '*.*')]); "
        "root.destroy(); print(p or '', end='')"
    )
    init = initial_dir if initial_dir and Path(initial_dir).exists() else str(PARENT_DIR)
    res = subprocess.run(
        [sys.executable, "-c", script, title, init, ext_filter],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=300,
    )
    return res.stdout.strip()


def detect_default_paths() -> Dict[str, Any]:
    goc = PARENT_DIR / "res goc"
    mod = PARENT_DIR / "res mod"
    out = PARENT_DIR / "output"
    src = PARENT_DIR / "source"
    lib = PARENT_DIR / "SkinLibrary"
    for d in (out, src, lib):
        try:
            d.mkdir(parents=True, exist_ok=True)
        except Exception:
            pass
    if IS_IOS:
        for d in (goc, mod):
            try:
                d.mkdir(parents=True, exist_ok=True)
            except Exception:
                pass
    return {
        "goc": str(goc) if (goc.exists() or IS_IOS) else "",
        "mod": str(mod) if (mod.exists() or IS_IOS) else "",
        "output": str(out),
        "source": str(src),
        "library": str(lib),
        "data_root": str(PARENT_DIR),
        "is_windows": IS_WINDOWS,
        "is_ios": IS_IOS,
        "is_ios_app": os.environ.get("AOV_IOS_APP") == "1",
        "platform": platform.system(),
        "path_sep": "\\" if IS_WINDOWS else "/",
    }


def _browse_fs(target_dir: str = "", files_ext: str = "") -> Dict[str, Any]:
    base = Path(target_dir).expanduser() if target_dir else PARENT_DIR
    if not base.exists() or not base.is_dir():
        base = PARENT_DIR if PARENT_DIR.exists() else Path.home()
    base = base.resolve()
    parent = str(base.parent) if base.parent != base else ""
    dirs = []
    files = []
    want_ext = files_ext.lower().lstrip("*") if files_ext else ""
    try:
        for entry in sorted(base.iterdir(), key=lambda p: (not p.is_dir(), p.name.lower())):
            if entry.name.startswith("."):
                continue
            if entry.is_dir():
                dirs.append({"name": entry.name, "path": str(entry)})
            elif want_ext and entry.name.lower().endswith(want_ext):
                files.append({"name": entry.name, "path": str(entry), "size": entry.stat().st_size})
    except PermissionError:
        pass
    return {"current": str(base), "parent": parent, "dirs": dirs, "files": files}


def _start_port_job(payload: Dict[str, Any]) -> str:
    job_id = uuid.uuid4().hex[:10]
    with JOBS_LOCK:
        JOBS[job_id] = {
            "id": job_id,
            "status": "running",
            "percent": 0,
            "stage": "init",
            "logs": [],
            "result": None,
            "error": None,
            "started_at": time.time(),
        }

    def on_progress(pct: int, stage: str, msg: str, level: str = "info") -> None:
        ts = time.strftime("%H:%M:%S")
        with JOBS_LOCK:
            job = JOBS[job_id]
            job["percent"] = pct
            job["stage"] = stage
            job["logs"].append({"time": ts, "stage": stage, "level": level, "message": msg})

    def worker() -> None:
        try:
            res = core.run_port(
                goc_root=payload["goc_dir"],
                mod_root=payload["mod_dir"],
                output_root=payload["output_dir"],
                selected_direct_databins=payload.get("direct_databins", []),
                export_zip=bool(payload.get("export_zip", True)),
                export_manifest=bool(payload.get("export_manifest", True)),
                clean_stray_files=bool(payload.get("clean_stray_files", True)),
                progress_cb=on_progress,
            )
            with JOBS_LOCK:
                JOBS[job_id]["status"] = "done"
                JOBS[job_id]["percent"] = 100
                JOBS[job_id]["stage"] = "done"
                JOBS[job_id]["result"] = res
        except Exception as e:
            tb = traceback.format_exc()
            ts = time.strftime("%H:%M:%S")
            with JOBS_LOCK:
                JOBS[job_id]["status"] = "error"
                JOBS[job_id]["error"] = str(e)
                JOBS[job_id]["logs"].append(
                    {"time": ts, "stage": "error", "level": "error", "message": f"LỖI: {e}\n{tb}"}
                )

    threading.Thread(target=worker, daemon=True).start()
    return job_id


def _start_custom_build_job(payload: Dict[str, Any]) -> str:
    job_id = uuid.uuid4().hex[:10]
    with JOBS_LOCK:
        JOBS[job_id] = {
            "id": job_id,
            "status": "running",
            "percent": 0,
            "stage": "init",
            "logs": [],
            "result": None,
            "error": None,
            "started_at": time.time(),
        }

    def on_progress(pct: int, stage: str, msg: str, level: str = "info") -> None:
        ts = time.strftime("%H:%M:%S")
        with JOBS_LOCK:
            job = JOBS[job_id]
            job["percent"] = pct
            job["stage"] = stage
            job["logs"].append({"time": ts, "stage": stage, "level": level, "message": msg})

    def worker() -> None:
        try:
            if payload.get("library_dir") and payload.get("selected_entry_ids") is not None:
                res = skin_library.build_project_from_library(
                    goc_root=payload["goc_dir"],
                    library_dir=payload["library_dir"],
                    output_root=payload["output_dir"],
                    selected_entry_ids=payload.get("selected_entry_ids", []),
                    databin_source_id=payload.get("databin_source_id", "auto"),
                    include_shared_databins=bool(payload.get("include_shared_databins", True)),
                    include_ui_lang=bool(payload.get("include_ui_lang", True)),
                    include_direct_databins=bool(payload.get("include_direct_databins", True)),
                    extra_mod_dirs=payload.get("extra_mod_dirs", []),
                    export_zip=bool(payload.get("export_zip", True)),
                    export_manifest=bool(payload.get("export_manifest", True)),
                    clean_stray_files=bool(payload.get("clean_stray_files", True)),
                    progress_cb=on_progress,
                )
            else:
                res = custom_builder.build_custom_pack(
                    goc_root=payload["goc_dir"],
                    output_root=payload["output_dir"],
                    mod_root=payload.get("mod_dir") or None,
                    selected_hero_ids=payload.get("selected_hero_ids", []),
                    include_shared_databins=bool(payload.get("include_shared_databins", True)),
                    include_ui_lang=bool(payload.get("include_ui_lang", True)),
                    include_direct_databins=bool(payload.get("include_direct_databins", True)),
                    extra_mod_dirs=payload.get("extra_mod_dirs", []),
                    export_zip=bool(payload.get("export_zip", True)),
                    export_manifest=bool(payload.get("export_manifest", True)),
                    clean_stray_files=bool(payload.get("clean_stray_files", True)),
                    progress_cb=on_progress,
                )
            with JOBS_LOCK:
                JOBS[job_id]["status"] = "done"
                JOBS[job_id]["percent"] = 100
                JOBS[job_id]["stage"] = "done"
                JOBS[job_id]["result"] = res
        except Exception as e:
            tb = traceback.format_exc()
            ts = time.strftime("%H:%M:%S")
            with JOBS_LOCK:
                JOBS[job_id]["status"] = "error"
                JOBS[job_id]["error"] = str(e)
                JOBS[job_id]["logs"].append(
                    {"time": ts, "stage": "error", "level": "error", "message": f"LỖI: {e}\n{tb}"}
                )

    threading.Thread(target=worker, daemon=True).start()
    return job_id


def _start_direct_mod_job(payload: Dict[str, Any]) -> str:
    job_id = uuid.uuid4().hex[:10]
    with JOBS_LOCK:
        JOBS[job_id] = {
            "id": job_id,
            "status": "running",
            "percent": 0,
            "stage": "init",
            "logs": [],
            "result": None,
            "error": None,
            "started_at": time.time(),
        }

    def on_progress(pct: int, stage: str, msg: str, level: str = "info") -> None:
        ts = time.strftime("%H:%M:%S")
        with JOBS_LOCK:
            job = JOBS[job_id]
            job["percent"] = pct
            job["stage"] = stage
            job["logs"].append({"time": ts, "stage": stage, "level": level, "message": msg})

    def worker() -> None:
        try:
            res = direct_modder.build_direct_skin_mod(
                goc_root=payload["goc_dir"],
                output_root=payload["output_dir"],
                pairs=payload.get("pairs", []),
                export_zip=bool(payload.get("export_zip", True)),
                export_manifest=bool(payload.get("export_manifest", True)),
                clean_stray_files=bool(payload.get("clean_stray_files", True)),
                progress_cb=on_progress,
            )
            with JOBS_LOCK:
                JOBS[job_id]["status"] = "done"
                JOBS[job_id]["percent"] = 100
                JOBS[job_id]["stage"] = "done"
                JOBS[job_id]["result"] = res
        except Exception as e:
            tb = traceback.format_exc()
            ts = time.strftime("%H:%M:%S")
            with JOBS_LOCK:
                JOBS[job_id]["status"] = "error"
                JOBS[job_id]["error"] = str(e)
                JOBS[job_id]["logs"].append(
                    {"time": ts, "stage": "error", "level": "error", "message": f"LỖI: {e}\n{tb}"}
                )

    threading.Thread(target=worker, daemon=True).start()
    return job_id


class Handler(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args: Any) -> None:
        return  # Keep console clean

    def _send_json(self, data: Any, status: int = 200) -> None:
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)

    def _read_json(self) -> Dict[str, Any]:
        length = int(self.headers.get("Content-Length", "0"))
        raw = self.rfile.read(length) if length > 0 else b"{}"
        return json.loads(raw.decode("utf-8"))

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path

        if path == "/" or path == "/index.html":
            idx = STATIC_DIR / "index.html"
            body = idx.read_bytes()
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)
            return

        if path == "/api/defaults":
            self._send_json(detect_default_paths())
            return

        if path == "/api/health":
            self._send_json({"ok": True})
            return

        if path == "/api/zstd/status":
            self._send_json({"ok": True, "data": zstd_codec.status()})
            return

        if path == "/api/custom/projects/export":
            qs = parse_qs(parsed.query)
            out_root = unquote((qs.get("output_root") or [""])[0]).strip() or str(PARENT_DIR / "output")
            proj_name = unquote((qs.get("name") or [""])[0]).strip()
            if not proj_name:
                self._send_json({"error": "Thiếu tên dự án cần xuất"}, status=400)
                return
            try:
                plist = custom_builder.list_projects(out_root)
                found = next((x for x in plist.get("projects", []) if x["name"] == proj_name), None)
                if not found:
                    self._send_json({"error": f"Không tìm thấy dự án: {proj_name}"}, status=404)
                    return
                export_obj = {
                    "format": "aov_modskin_project_v1",
                    "name": found["name"],
                    "exported_at": time.strftime("%Y-%m-%d %H:%M:%S"),
                    "direct_pairs": found.get("direct_pairs", []),
                    "selected_hero_ids": found.get("selected_hero_ids", []),
                    "export_zip": found.get("export_zip", True),
                    "export_manifest": found.get("export_manifest", True),
                }
                body_b = json.dumps(export_obj, indent=2, ensure_ascii=False).encode("utf-8")
                dl_name = f"{found['name']}_ModSkinProject.json"
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Disposition", f'attachment; filename="{dl_name}"')
                self.send_header("Content-Length", str(len(body_b)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(body_b)
            except Exception as e:
                self._send_json({"error": str(e)}, status=400)
            return

        if path == "/api/download-zip":
            qs = parse_qs(parsed.query)
            raw_p = unquote((qs.get("path") or [""])[0]).strip()
            if not raw_p:
                self._send_json({"error": "Thiếu tham số path"}, status=400)
                return
            zp = Path(raw_p).resolve()
            if zp.is_dir():
                zp = zp / "Resources.zip"
            if not zp.is_file() or zp.suffix.lower() != ".zip":
                self._send_json({"error": f"Không tìm thấy file ZIP: {zp}"}, status=404)
                return
            dl_name = f"{zp.parent.name}_Resources.zip" if zp.name.lower() == "resources.zip" else zp.name
            fsize = zp.stat().st_size
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "application/zip")
            self.send_header("Content-Disposition", f'attachment; filename="{dl_name}"')
            self.send_header("Content-Length", str(fsize))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            with zp.open("rb") as fh:
                while True:
                    chunk = fh.read(256 * 1024)
                    if not chunk:
                        break
                    self.wfile.write(chunk)
            return

        if path.startswith("/api/job/"):
            job_id = path.split("/api/job/", 1)[1]
            with JOBS_LOCK:
                job = JOBS.get(job_id)
                if not job:
                    self._send_json({"error": "Không tìm thấy tiến trình"}, status=404)
                    return
                snapshot = dict(job)
                snapshot["logs"] = list(job["logs"])
            self._send_json(snapshot)
            return

        self._send_json({"error": "Not found"}, status=404)

    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path

        try:
            body = self._read_json()
        except Exception as e:
            self._send_json({"error": f"JSON không hợp lệ: {e}"}, status=400)
            return

        if path == "/api/browse-fs":
            try:
                data = _browse_fs(
                    target_dir=body.get("path", "").strip(),
                    files_ext=body.get("ext", "").strip(),
                )
                self._send_json({"ok": True, "data": data})
            except Exception as e:
                self._send_json({"ok": False, "error": str(e)}, status=400)
            return

        if path == "/api/pick-folder":
            try:
                if not IS_WINDOWS:
                    self._send_json({"path": "", "use_web_picker": True})
                    return
                chosen = pick_folder_windows(
                    title=body.get("title", "Chọn thư mục"),
                    initial_dir=body.get("initial_dir", ""),
                )
                self._send_json({"path": chosen})
            except Exception as e:
                self._send_json({"error": str(e)}, status=500)
            return

        if path == "/api/pick-file":
            try:
                if not IS_WINDOWS:
                    self._send_json({"path": "", "use_web_picker": True})
                    return
                chosen = pick_file_windows(
                    title=body.get("title", "Chọn file .ipa"),
                    initial_dir=body.get("initial_dir", ""),
                    ext_filter=body.get("ext_filter", "*.ipa"),
                )
                self._send_json({"path": chosen})
            except Exception as e:
                self._send_json({"error": str(e)}, status=500)
            return

        if path == "/api/zstd/extract-ipa":
            try:
                ipa_path = body.get("ipa_path", "").strip()
                if not ipa_path:
                    self._send_json({"error": "Vui lòng chọn file .ipa."}, status=400)
                    return
                res = zstd_codec.extract_dict_from_ipa(ipa_path)
                self._send_json(res)
            except Exception as e:
                self._send_json({"ok": False, "error": str(e)}, status=400)
            return

        if path == "/api/direct/build":
            try:
                if not body.get("goc_dir", "").strip() or not body.get("output_dir", "").strip():
                    self._send_json({"error": "Thiếu đường dẫn thư mục Gốc hoặc Output."}, status=400)
                    return
                job_id = _start_direct_mod_job(body)
                self._send_json({"ok": True, "job_id": job_id})
            except Exception as e:
                self._send_json({"ok": False, "error": str(e)}, status=500)
            return

        if path == "/api/open-folder":
            target = Path(body.get("path", ""))
            if target.exists():
                if IS_WINDOWS and hasattr(os, "startfile"):
                    os.startfile(str(target))
                    self._send_json({"ok": True})
                else:
                    self._send_json({"ok": True, "ios_path": str(target)})
            else:
                self._send_json({"error": f"Không tồn tại: {target}"}, status=404)
            return

        if path == "/api/scan":
            try:
                goc = body.get("goc_dir", "").strip()
                mod = body.get("mod_dir", "").strip()
                if not goc or not mod:
                    self._send_json({"error": "Vui lòng chọn cả thư mục Gốc và thư mục Mod."}, status=400)
                    return
                report = core.analyze_folders(goc, mod)
                self._send_json({"ok": True, "report": report})
            except Exception as e:
                self._send_json({"ok": False, "error": str(e)}, status=400)
            return

        if path == "/api/port":
            try:
                for req in ("goc_dir", "mod_dir", "output_dir"):
                    if not body.get(req, "").strip():
                        self._send_json({"error": f"Thiếu đường dẫn {req}"}, status=400)
                        return
                job_id = _start_port_job(body)
                self._send_json({"ok": True, "job_id": job_id})
            except Exception as e:
                self._send_json({"ok": False, "error": str(e)}, status=500)
            return

        if path == "/api/heroes/list":
            try:
                goc = body.get("goc_dir", "").strip()
                mod = body.get("mod_dir", "").strip() or None
                if not goc:
                    self._send_json({"error": "Vui lòng chọn thư mục Gốc (res goc)."}, status=400)
                    return
                data = hero_tools.list_heroes(goc, mod)
                self._send_json({"ok": True, "data": data})
            except Exception as e:
                self._send_json({"ok": False, "error": str(e)}, status=400)
            return

        if path == "/api/heroes/inspect":
            try:
                goc = body.get("goc_dir", "").strip()
                mod = body.get("mod_dir", "").strip() or None
                hero_id = int(body.get("hero_id"))
                fast = bool(body.get("fast", False))
                data = hero_tools.inspect_hero(goc, hero_id, mod, fast=fast)
                self._send_json({"ok": True, "data": data})
            except Exception as e:
                self._send_json({"ok": False, "error": str(e)}, status=400)
            return

        if path == "/api/heroes/action-read":
            try:
                goc = body.get("goc_dir", "").strip()
                hero_id = int(body.get("hero_id"))
                entry_name = body.get("entry_name", "").strip()
                dict_path = body.get("dict_path", "").strip() or None
                data = hero_tools.read_action_entry(goc, hero_id, entry_name, dict_path)
                self._send_json({"ok": True, "data": data})
            except Exception as e:
                self._send_json({"ok": False, "error": str(e)}, status=400)
            return

        if path == "/api/heroes/action-repack":
            try:
                goc = body.get("goc_dir", "").strip()
                hero_id = int(body.get("hero_id"))
                entry_name = body.get("entry_name", "").strip()
                xml_text = body.get("xml_text", "")
                output_pkg_path = body.get("output_pkg_path", "").strip()
                if not output_pkg_path:
                    self._send_json({"error": "Thiếu đường dẫn file đích."}, status=400)
                    return
                data = hero_tools.repack_action_entry(goc, hero_id, entry_name, xml_text, output_pkg_path)
                self._send_json(data)
            except Exception as e:
                self._send_json({"ok": False, "error": str(e)}, status=400)
            return

        if path == "/api/heroes/export-workspace":
            try:
                goc = body.get("goc_dir", "").strip()
                mod = body.get("mod_dir", "").strip() or None
                hero_id = int(body.get("hero_id"))
                target_dir = body.get("target_dir", "").strip()
                if not target_dir:
                    self._send_json({"error": "Vui lòng chọn thư mục lưu Workspace."}, status=400)
                    return
                data = hero_tools.export_hero_workspace(goc, hero_id, target_dir, mod)
                self._send_json(data)
            except Exception as e:
                self._send_json({"ok": False, "error": str(e)}, status=400)
            return

        if path == "/api/heroes/apply-skin-pairs":
            try:
                goc = body.get("goc_dir", "").strip()
                out = body.get("output_dir", "").strip()
                mod = body.get("mod_dir", "").strip() or None
                hero_id = int(body.get("hero_id"))
                pairs = body.get("pairs", [])
                data = hero_tools.apply_skin_pairs(goc, out, hero_id, pairs, mod)
                self._send_json(data)
            except Exception as e:
                self._send_json({"ok": False, "error": str(e)}, status=400)
            return

        if path == "/api/heroes/apply-multi-skin":
            try:
                goc = body.get("goc_dir", "").strip()
                out = body.get("output_dir", "").strip()
                mod = body.get("mod_dir", "").strip() or None
                hero_id = int(body.get("hero_id"))
                donor_skin_id = int(body.get("donor_skin_id"))
                target_skin_ids = [int(x) for x in body.get("target_skin_ids", [])]
                data = hero_tools.apply_multi_skin_swap(goc, out, hero_id, donor_skin_id, target_skin_ids, mod)
                self._send_json(data)
            except Exception as e:
                self._send_json({"ok": False, "error": str(e)}, status=400)
            return

        if path == "/api/heroes/restore-skins":
            try:
                goc = body.get("goc_dir", "").strip()
                out = body.get("output_dir", "").strip()
                hero_id = int(body.get("hero_id"))
                target_skin_ids = [int(x) for x in body.get("target_skin_ids", [])]
                data = hero_tools.restore_skins_to_original(goc, out, hero_id, target_skin_ids)
                self._send_json(data)
            except Exception as e:
                self._send_json({"ok": False, "error": str(e)}, status=400)
            return

        if path == "/api/library/get":
            try:
                lib_dir = body.get("library_dir", "").strip()
                if not lib_dir:
                    self._send_json({"error": "Thiếu đường dẫn Thư viện Skin."}, status=400)
                    return
                data = skin_library.get_library_summary(lib_dir)
                self._send_json({"ok": True, "data": data})
            except Exception as e:
                self._send_json({"ok": False, "error": str(e)}, status=400)
            return

        if path == "/api/library/sync-source":
            try:
                goc = body.get("goc_dir", "").strip()
                lib_dir = body.get("library_dir", "").strip()
                src_dir = body.get("source_dir", "").strip()
                also_mod = body.get("also_include_mod_root", "").strip() or None
                if not goc or not lib_dir or not src_dir:
                    self._send_json({"error": "Thiếu đường dẫn Gốc, Thư mục source hoặc Thư viện."}, status=400)
                    return
                data = skin_library.sync_from_source_dir(goc, lib_dir, src_dir, also_mod)
                self._send_json(data)
            except Exception as e:
                self._send_json({"ok": False, "error": str(e)}, status=400)
            return

        if path == "/api/library/import-one":
            try:
                goc = body.get("goc_dir", "").strip()
                lib_dir = body.get("library_dir", "").strip()
                mod_root = body.get("mod_root", "").strip()
                src_name = body.get("source_name", "").strip() or None
                if not goc or not lib_dir or not mod_root:
                    self._send_json({"error": "Thiếu đường dẫn Gốc, Thư viện hoặc thư mục Mod cần nhập."}, status=400)
                    return
                data = skin_library.import_mod_source(goc, lib_dir, mod_root, src_name)
                self._send_json(data)
            except Exception as e:
                self._send_json({"ok": False, "error": str(e)}, status=400)
            return

        if path == "/api/library/delete-source":
            try:
                lib_dir = body.get("library_dir", "").strip()
                source_id = body.get("source_id", "").strip()
                if not lib_dir or not source_id:
                    self._send_json({"error": "Thiếu thông tin nguồn cần xóa."}, status=400)
                    return
                data = skin_library.delete_source(lib_dir, source_id)
                self._send_json(data)
            except Exception as e:
                self._send_json({"ok": False, "error": str(e)}, status=400)
            return

        if path == "/api/custom/projects/list":
            try:
                out_root = body.get("output_root", "").strip()
                if not out_root:
                    self._send_json({"error": "Thiếu đường dẫn thư mục output gốc."}, status=400)
                    return
                data = custom_builder.list_projects(out_root)
                self._send_json({"ok": True, "data": data})
            except Exception as e:
                self._send_json({"ok": False, "error": str(e)}, status=400)
            return

        if path == "/api/custom/projects/create":
            try:
                out_root = body.get("output_root", "").strip()
                name = body.get("name", "").strip()
                if not out_root or not name:
                    self._send_json({"error": "Vui lòng nhập thư mục output gốc và tên dự án."}, status=400)
                    return
                data = custom_builder.create_or_save_project(
                    output_root=out_root,
                    name=name,
                    config=body.get("config"),
                    allow_existing=bool(body.get("allow_existing", False)),
                )
                self._send_json(data)
            except Exception as e:
                self._send_json({"ok": False, "error": str(e)}, status=400)
            return

        if path == "/api/custom/projects/rename":
            try:
                out_root = body.get("output_root", "").strip()
                old_name = body.get("old_name", "").strip()
                new_name = body.get("new_name", "").strip()
                if not out_root or not old_name or not new_name:
                    self._send_json({"error": "Thiếu thông tin đổi tên dự án."}, status=400)
                    return
                data = custom_builder.rename_project(out_root, old_name, new_name)
                self._send_json(data)
            except Exception as e:
                self._send_json({"ok": False, "error": str(e)}, status=400)
            return

        if path == "/api/custom/projects/delete":
            try:
                out_root = body.get("output_root", "").strip()
                name = body.get("name", "").strip()
                if not out_root or not name:
                    self._send_json({"error": "Thiếu thông tin dự án cần xóa."}, status=400)
                    return
                data = custom_builder.delete_project(out_root, name)
                self._send_json(data)
            except Exception as e:
                self._send_json({"ok": False, "error": str(e)}, status=400)
            return

        if path == "/api/custom/projects/export-file":
            try:
                out_root = body.get("output_root", "").strip() or str(PARENT_DIR / "output")
                name = body.get("name", "").strip()
                pairs_override = body.get("direct_pairs")
                plist = custom_builder.list_projects(out_root)
                found = next((x for x in plist.get("projects", []) if x["name"] == name), None) if name else None
                if found:
                    proj_name = found["name"]
                    pairs_out = pairs_override if isinstance(pairs_override, list) else found.get("direct_pairs", [])
                    target_dir = Path(found["path"])
                else:
                    proj_name = custom_builder._sanitize_project_name(name or "ModSkinProject")
                    pairs_out = pairs_override if isinstance(pairs_override, list) else []
                    target_dir = Path(out_root).resolve()
                target_dir.mkdir(parents=True, exist_ok=True)
                clean_pairs = []
                for x in pairs_out:
                    if not isinstance(x, dict):
                        continue
                    if "target_skin_id" in x and "donor_skin_id" in x:
                        tid = int(x["target_skin_id"])
                        did = int(x["donor_skin_id"])
                        hid = int(x.get("hero_id") or (tid // 100))
                        if tid != did:
                            clean_pairs.append({"hero_id": hid, "target_skin_id": tid, "donor_skin_id": did})
                export_obj = {
                    "format": "aov_modskin_project_v1",
                    "name": proj_name,
                    "exported_at": time.strftime("%Y-%m-%d %H:%M:%S"),
                    "direct_pairs": clean_pairs,
                    "selected_hero_ids": sorted({p["hero_id"] for p in clean_pairs}),
                    "export_zip": True,
                    "export_manifest": True,
                }
                fname = f"{proj_name}_ModSkinProject.json"
                fpath = target_dir / fname
                fpath.write_text(json.dumps(export_obj, indent=2, ensure_ascii=False), encoding="utf-8")
                self._send_json({"ok": True, "path": str(fpath), "filename": fname, "data": export_obj})
            except Exception as e:
                self._send_json({"ok": False, "error": str(e)}, status=400)
            return

        if path == "/api/custom/projects/import":
            try:
                out_root = body.get("output_root", "").strip() or str(PARENT_DIR / "output")
                proj_data = body.get("project_data") or {}
                if isinstance(proj_data, str):
                    proj_data = json.loads(proj_data)
                if not isinstance(proj_data, dict):
                    self._send_json({"ok": False, "error": "File project không đúng định dạng JSON."}, status=400)
                    return
                raw_pairs = proj_data.get("direct_pairs") or proj_data.get("pairs") or []
                if not isinstance(raw_pairs, list):
                    self._send_json({"ok": False, "error": "Danh sách cặp skin (direct_pairs) không hợp lệ."}, status=400)
                    return
                clean_pairs = []
                seen_tids = set()
                for x in raw_pairs:
                    if not isinstance(x, dict):
                        continue
                    if "target_skin_id" not in x or "donor_skin_id" not in x:
                        continue
                    tid = int(x["target_skin_id"])
                    did = int(x["donor_skin_id"])
                    hid = int(x.get("hero_id") or (tid // 100))
                    if tid != did and tid not in seen_tids:
                        seen_tids.add(tid)
                        clean_pairs.append({"hero_id": hid, "target_skin_id": tid, "donor_skin_id": did})
                raw_name = (body.get("name") or proj_data.get("name") or "").strip()
                out_base = Path(out_root).resolve()
                out_base.mkdir(parents=True, exist_ok=True)
                if raw_name:
                    base_name = custom_builder._sanitize_project_name(raw_name)
                else:
                    base_name = custom_builder._next_project_name(out_base)
                final_name = base_name
                if not body.get("overwrite", False):
                    suffix = 2
                    while (out_base / final_name).exists():
                        final_name = f"{base_name}_{suffix}"
                        suffix += 1
                res = custom_builder.create_or_save_project(
                    output_root=str(out_base),
                    name=final_name,
                    config={
                        "status": "draft",
                        "goc_dir": body.get("goc_dir", ""),
                        "direct_pairs": clean_pairs,
                        "selected_hero_ids": sorted({p["hero_id"] for p in clean_pairs}),
                        "export_zip": bool(proj_data.get("export_zip", True)),
                        "export_manifest": bool(proj_data.get("export_manifest", True)),
                    },
                    allow_existing=True,
                )
                self._send_json(res)
            except Exception as e:
                self._send_json({"ok": False, "error": str(e)}, status=400)
            return

        if path == "/api/custom/scan":
            try:
                goc = body.get("goc_dir", "").strip()
                mod = body.get("mod_dir", "").strip() or None
                extras = body.get("extra_mod_dirs", [])
                if not goc:
                    self._send_json({"error": "Vui lòng chọn thư mục Gốc (res goc)."}, status=400)
                    return
                data = custom_builder.scan_custom_sources(goc, mod, extras)
                self._send_json({"ok": True, "data": data})
            except Exception as e:
                self._send_json({"ok": False, "error": str(e)}, status=400)
            return

        if path == "/api/custom/build":
            try:
                if not body.get("goc_dir", "").strip() or not body.get("output_dir", "").strip():
                    self._send_json({"error": "Thiếu đường dẫn thư mục Gốc hoặc Output."}, status=400)
                    return
                job_id = _start_custom_build_job(body)
                self._send_json({"ok": True, "job_id": job_id})
            except Exception as e:
                self._send_json({"ok": False, "error": str(e)}, status=500)
            return

        if path == "/api/shutdown":
            self._send_json({"ok": True})
            threading.Thread(target=self.server.shutdown, daemon=True).start()
            return

        self._send_json({"error": "Not found"}, status=404)


def find_free_port(preferred: int = 18641) -> int:
    for port in [preferred, 0]:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            try:
                s.bind(("127.0.0.1", port))
                return s.getsockname()[1]
            except OSError:
                continue
    return 0


def launch_app_window(url: str) -> None:
    """Open URL in Edge/Chrome standalone --app window if available, else default browser."""
    browser_candidates = [
        shutil.which("msedge"),
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
        shutil.which("chrome"),
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    ]
    for exe in browser_candidates:
        if exe and Path(exe).is_file():
            try:
                subprocess.Popen([exe, f"--app={url}", "--window-size=1140,860"])
                return
            except Exception:
                pass
    webbrowser.open(url)


def main() -> None:
    no_browser = "--no-browser" in sys.argv or IS_IOS
    port_arg = None
    host_arg = "127.0.0.1"
    for i, a in enumerate(sys.argv):
        if a == "--port" and i + 1 < len(sys.argv):
            port_arg = int(sys.argv[i + 1])
        elif a == "--host" and i + 1 < len(sys.argv):
            host_arg = sys.argv[i + 1]

    port = port_arg if port_arg is not None else find_free_port(18641)
    server = ThreadingHTTPServer((host_arg, port), Handler)
    url = f"http://127.0.0.1:{port}"
    print(f"AoV Mod Skin Porter dang chay tai: {url}", flush=True)
    if host_arg == "0.0.0.0":
        print(f"Mo tren iPhone cung Wi-Fi tai: http://{_detect_lan_ip()}:{port}", flush=True)

    if not no_browser:
        threading.Timer(0.4, lambda: launch_app_window(url)).start()

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
