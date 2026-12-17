"""
AoV Cross-Platform Zstd Codec + IPA bytesDict Extractor (Windows + iOS arm64 + macOS + Linux).

Handles Arena of Valor / Liên Quân Mobile's `22 4A 00 EF` / `22 4A 67 00` wrapped
Zstd frames compressed with dictionary `bytesDict` (e.g. dict_id `0x0b4355e7`).

Automatic backend chain:
  1. Native libzstd via ctypes (`zstd.dll` on Windows, `libzstd.dylib` on iOS .ipa / macOS / Jailbreak, `libzstd.so` on Linux)
  2. `zstandard` Python package (iOS a-Shell / Pyto / PyPI)
  3. `pyzstd` Python package
  4. `zstd` CLI binary fallback
Thread-safe via per-thread DCtx/CCtx instances.
"""

from __future__ import annotations

import ctypes
import ctypes.util
import os
import platform
import shutil
import struct
import subprocess
import sys
import tempfile
import threading
import zipfile
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

APP_DIR = Path(__file__).resolve().parent
BIN_DIR = APP_DIR / "bin"
DEFAULT_DLL_PATH = BIN_DIR / "zstd.dll"
ZSTD_FRAME_MAGIC = b"\x28\xb5\x2f\xfd"
ZSTD_DICT_MAGIC = 0xEC30A437

_TLS = threading.local()
_LIB_LOCK = threading.Lock()
_LIB: Optional[ctypes.CDLL] = None
_LIB_PATH: Optional[str] = None
_LIB_PROBED = False
_BACKEND_NAME: Optional[str] = None
_DICT_CACHE: Dict[str, Tuple[bytes, int, int]] = {}  # path -> (raw_bytes, dict_id, ddict_ptr)
_CDICT_CACHE: Dict[Tuple[str, int], int] = {}  # (path, level) -> cdict_ptr
_RAW_DICT_CACHE: Dict[str, Tuple[bytes, int]] = {}  # path -> (raw_bytes, dict_id)


def _find_default_dict_path() -> Optional[Path]:
    env_dict = os.environ.get("AOV_ZSTD_DICT", "").strip()
    if env_dict and Path(env_dict).is_file():
        return Path(env_dict)
    if not BIN_DIR.is_dir():
        return None
    pref = BIN_DIR / "bytesDict_0b4355e7.dict"
    if pref.is_file():
        return pref
    cands = sorted(BIN_DIR.glob("bytesDict*.dict"), key=lambda p: p.stat().st_mtime, reverse=True)
    return cands[0] if cands else None


def _read_dict_raw(dict_path: Optional[str] = None) -> Tuple[bytes, int, str]:
    p = Path(dict_path).resolve() if dict_path else _find_default_dict_path()
    if p is None or not p.is_file():
        raise FileNotFoundError(
            "Chưa có file từ điển Zstd bytesDict. Hãy trích xuất từ file .ipa đã giải mã."
        )
    key = str(p)
    with _LIB_LOCK:
        cached = _RAW_DICT_CACHE.get(key)
        if cached is not None:
            return cached[0], cached[1], key
        raw = p.read_bytes()
        if len(raw) < 8:
            raise ValueError(f"File từ điển không hợp lệ: {p}")
        magic, did = struct.unpack_from("<II", raw, 0)
        if magic != ZSTD_DICT_MAGIC:
            raise ValueError(f"File không phải từ điển Zstd bản sạch (magic={hex(magic)}): {p}")
        _RAW_DICT_CACHE[key] = (raw, did)
        return raw, did, key


def _parse_frame_dict_id_py(frame: bytes) -> int:
    """RFC 8878 pure-Python Zstd frame header parser for Dict_ID."""
    if len(frame) < 5 or frame[:4] != ZSTD_FRAME_MAGIC:
        return 0
    fhd = frame[4]
    single_seg = (fhd >> 5) & 1
    dict_flag = fhd & 3
    if dict_flag == 0:
        return 0
    pos = 5 + (0 if single_seg else 1)
    if dict_flag == 1 and len(frame) >= pos + 1:
        return frame[pos]
    if dict_flag == 2 and len(frame) >= pos + 2:
        return struct.unpack_from("<H", frame, pos)[0]
    if dict_flag == 3 and len(frame) >= pos + 4:
        return struct.unpack_from("<I", frame, pos)[0]
    return 0


def _candidate_native_libs() -> list[str]:
    cands: list[str] = []
    env_lib = os.environ.get("AOV_ZSTD_LIB", "").strip()
    if env_lib:
        cands.append(env_lib)

    is_win = sys.platform.startswith("win")
    if is_win:
        cands.extend([
            str(DEFAULT_DLL_PATH),
            r"C:\Users\hung\AppData\Local\Programs\PrismLauncher\zstd.dll",
        ])
    else:
        # iOS app bundle Frameworks/ + local bin/ + Jailbreak/Homebrew/system paths
        cands.extend([
            str(BIN_DIR / "libzstd.dylib"),
            str(APP_DIR.parent / "Frameworks" / "libzstd.dylib"),
            str(APP_DIR / "libzstd.dylib"),
            str(BIN_DIR / "libzstd.so"),
            "/var/jb/usr/lib/libzstd.dylib",
            "/usr/lib/libzstd.dylib",
            "/usr/local/lib/libzstd.dylib",
            "/opt/homebrew/lib/libzstd.dylib",
            "libzstd.dylib",
            "libzstd.so.1",
            "libzstd.so",
        ])
    found = ctypes.util.find_library("zstd")
    if found:
        cands.append(found)
    return cands


def _try_load_native_lib() -> Optional[ctypes.CDLL]:
    global _LIB, _LIB_PATH, _LIB_PROBED
    if _LIB is not None:
        return _LIB
    if _LIB_PROBED:
        return None
    with _LIB_LOCK:
        if _LIB is not None:
            return _LIB
        if _LIB_PROBED:
            return None
        _LIB_PROBED = True

        # On iOS native .ipa where libzstd is linked directly into the main executable, try RTLD_DEFAULT first!
        load_attempts: list[Tuple[Optional[str], str]] = []
        for c in _candidate_native_libs():
            if os.path.sep in c or (sys.platform.startswith("win") and ":" in c):
                if Path(c).is_file():
                    load_attempts.append((c, c))
            else:
                load_attempts.append((c, c))
        if not sys.platform.startswith("win"):
            # Try symbols already linked into the host iOS binary
            load_attempts.append((None, "<process-linked libzstd>"))

        for target, label in load_attempts:
            try:
                lib = ctypes.CDLL(target)
                # Probe required symbols
                _ = lib.ZSTD_decompress_usingDDict
                _ = lib.ZSTD_compress_usingCDict
                _ = lib.ZSTD_findFrameCompressedSize

                lib.ZSTD_isError.argtypes = [ctypes.c_size_t]
                lib.ZSTD_isError.restype = ctypes.c_uint
                lib.ZSTD_getErrorName.argtypes = [ctypes.c_size_t]
                lib.ZSTD_getErrorName.restype = ctypes.c_char_p

                lib.ZSTD_createDCtx.argtypes = []
                lib.ZSTD_createDCtx.restype = ctypes.c_void_p
                lib.ZSTD_createCCtx.argtypes = []
                lib.ZSTD_createCCtx.restype = ctypes.c_void_p

                lib.ZSTD_createDDict.argtypes = [ctypes.c_void_p, ctypes.c_size_t]
                lib.ZSTD_createDDict.restype = ctypes.c_void_p
                lib.ZSTD_createCDict.argtypes = [ctypes.c_void_p, ctypes.c_size_t, ctypes.c_int]
                lib.ZSTD_createCDict.restype = ctypes.c_void_p

                lib.ZSTD_getDictID_fromFrame.argtypes = [ctypes.c_void_p, ctypes.c_size_t]
                lib.ZSTD_getDictID_fromFrame.restype = ctypes.c_uint
                lib.ZSTD_getFrameContentSize.argtypes = [ctypes.c_void_p, ctypes.c_size_t]
                lib.ZSTD_getFrameContentSize.restype = ctypes.c_ulonglong
                lib.ZSTD_findFrameCompressedSize.argtypes = [ctypes.c_void_p, ctypes.c_size_t]
                lib.ZSTD_findFrameCompressedSize.restype = ctypes.c_size_t
                lib.ZSTD_compressBound.argtypes = [ctypes.c_size_t]
                lib.ZSTD_compressBound.restype = ctypes.c_size_t

                lib.ZSTD_decompressDCtx.argtypes = [
                    ctypes.c_void_p, ctypes.c_void_p, ctypes.c_size_t, ctypes.c_void_p, ctypes.c_size_t
                ]
                lib.ZSTD_decompressDCtx.restype = ctypes.c_size_t
                lib.ZSTD_decompress_usingDDict.argtypes = [
                    ctypes.c_void_p, ctypes.c_void_p, ctypes.c_size_t, ctypes.c_void_p, ctypes.c_size_t, ctypes.c_void_p
                ]
                lib.ZSTD_decompress_usingDDict.restype = ctypes.c_size_t
                lib.ZSTD_compressCCtx.argtypes = [
                    ctypes.c_void_p, ctypes.c_void_p, ctypes.c_size_t, ctypes.c_void_p, ctypes.c_size_t, ctypes.c_int
                ]
                lib.ZSTD_compressCCtx.restype = ctypes.c_size_t
                lib.ZSTD_compress_usingCDict.argtypes = [
                    ctypes.c_void_p, ctypes.c_void_p, ctypes.c_size_t, ctypes.c_void_p, ctypes.c_size_t, ctypes.c_void_p
                ]
                lib.ZSTD_compress_usingCDict.restype = ctypes.c_size_t

                _LIB = lib
                _LIB_PATH = label
                return lib
            except Exception:
                continue
        return None


def _detect_backend() -> str:
    global _BACKEND_NAME
    if _BACKEND_NAME is not None:
        return _BACKEND_NAME
    if _try_load_native_lib() is not None:
        _BACKEND_NAME = "native_ctypes"
        return _BACKEND_NAME
    try:
        import zstandard  # type: ignore  # noqa: F401
        _BACKEND_NAME = "zstandard"
        return _BACKEND_NAME
    except Exception:
        pass
    try:
        import pyzstd  # type: ignore  # noqa: F401
        _BACKEND_NAME = "pyzstd"
        return _BACKEND_NAME
    except Exception:
        pass
    if shutil.which("zstd"):
        _BACKEND_NAME = "cli_zstd"
        return _BACKEND_NAME
    _BACKEND_NAME = "none"
    return _BACKEND_NAME


def _get_dctx() -> int:
    dctx = getattr(_TLS, "dctx", None)
    if dctx is None:
        lib = _try_load_native_lib()
        assert lib is not None
        dctx = lib.ZSTD_createDCtx()
        _TLS.dctx = dctx
    return dctx


def _get_cctx() -> int:
    cctx = getattr(_TLS, "cctx", None)
    if cctx is None:
        lib = _try_load_native_lib()
        assert lib is not None
        cctx = lib.ZSTD_createCCtx()
        _TLS.cctx = cctx
    return cctx


def _get_ddict(dict_path: Optional[str] = None) -> Tuple[int, int, str]:
    raw, did, key = _read_dict_raw(dict_path)
    with _LIB_LOCK:
        cached = _DICT_CACHE.get(key)
        if cached is not None:
            return cached[2], cached[1], key
        lib = _try_load_native_lib()
        assert lib is not None
        ddict = lib.ZSTD_createDDict(raw, len(raw))
        if not ddict:
            raise RuntimeError(f"ZSTD_createDDict thất bại cho {key}")
        _DICT_CACHE[key] = (raw, did, ddict)
        return ddict, did, key


def _get_cdict(level: int = 6, dict_path: Optional[str] = None) -> Tuple[int, int]:
    _, did, key = _get_ddict(dict_path)
    ckey = (key, int(level))
    with _LIB_LOCK:
        cdict = _CDICT_CACHE.get(ckey)
        if cdict is not None:
            return cdict, did
        raw = _DICT_CACHE[key][0]
        lib = _try_load_native_lib()
        assert lib is not None
        cdict = lib.ZSTD_createCDict(raw, len(raw), int(level))
        if not cdict:
            raise RuntimeError(f"ZSTD_createCDict thất bại cho {key}")
        _CDICT_CACHE[ckey] = cdict
        return cdict, did


def is_available() -> bool:
    try:
        return _detect_backend() != "none" and _find_default_dict_path() is not None
    except Exception:
        return False


def status() -> Dict[str, Any]:
    backend = _detect_backend()
    dp = _find_default_dict_path()
    dict_id = None
    dict_size = 0
    if dp and dp.is_file():
        raw = dp.read_bytes()
        dict_size = len(raw)
        if len(raw) >= 8 and struct.unpack_from("<I", raw, 0)[0] == ZSTD_DICT_MAGIC:
            dict_id = hex(struct.unpack_from("<I", raw, 4)[0])
    return {
        "ready": backend != "none" and dict_id is not None,
        "backend": backend,
        "dll_path": _LIB_PATH if backend == "native_ctypes" else None,
        "dict_path": str(dp) if dp else None,
        "dict_id": dict_id,
        "dict_bytes": dict_size,
        "platform": platform.system(),
    }


def extract_dict_from_ipa(ipa_path: str, out_dict_path: Optional[str] = None) -> Dict[str, Any]:
    """Extract clean Zstd `bytesDict` directly from an AoV .ipa (`Payload/*.app/Data/resources.assets`)."""
    ipa = Path(ipa_path).resolve()
    if not ipa.is_file():
        raise FileNotFoundError(f"Không tìm thấy file IPA: {ipa}")

    with zipfile.ZipFile(ipa, "r") as zf:
        res_name = next((n for n in zf.namelist() if n.endswith("/Data/resources.assets")), None)
        if not res_name:
            raise FileNotFoundError("Không tìm thấy Data/resources.assets bên trong file IPA.")
        raw = zf.read(res_name)

    marker = b"\x09\x00\x00\x00bytesDict\x00\x00\x00"
    off = raw.find(marker)
    if off == -1:
        raise ValueError("Không tìm thấy TextAsset 'bytesDict' bên trong Data/resources.assets.")

    dlen = struct.unpack_from("<I", raw, off + 16)[0]
    dict_bytes = raw[off + 20 : off + 20 + dlen]
    if len(dict_bytes) != dlen or dlen < 16:
        raise ValueError("Dữ liệu bytesDict bị cắt cụt trong resources.assets.")
    magic, did = struct.unpack_from("<II", dict_bytes, 0)
    if magic != ZSTD_DICT_MAGIC:
        raise ValueError(f"bytesDict không có magic Zstd (magic={hex(magic)}).")

    BIN_DIR.mkdir(parents=True, exist_ok=True)
    dst = Path(out_dict_path).resolve() if out_dict_path else (BIN_DIR / f"bytesDict_{did:08x}.dict")
    dst.write_bytes(dict_bytes)

    with _LIB_LOCK:
        _DICT_CACHE.pop(str(dst), None)
        _RAW_DICT_CACHE.pop(str(dst), None)
        for k in list(_CDICT_CACHE.keys()):
            if k[0] == str(dst):
                _CDICT_CACHE.pop(k, None)

    return {
        "ok": True,
        "ipa_path": str(ipa),
        "dict_path": str(dst),
        "dict_id": hex(did),
        "dict_bytes": len(dict_bytes),
    }


def decompress_aov_bytes(raw: bytes, dict_path: Optional[str] = None) -> Tuple[bytes, Dict[str, Any]]:
    """
    Decompress an AoV file (Actions XML, Databin MSES, AssetRef).
    Supports `22 4A 00 EF <u32 size> <ZSTD>`, `22 4A 67 00 <u32 size> <ZSTD>`, raw Zstd, and plain text.
    """
    pos = -1
    header_magic = b""
    declared_size = 0

    if len(raw) >= 12 and raw[8:12] == ZSTD_FRAME_MAGIC:
        pos = 8
        header_magic = raw[:4]
        declared_size = struct.unpack_from("<I", raw, 4)[0]
    elif len(raw) >= 4 and raw[:4] == ZSTD_FRAME_MAGIC:
        pos = 0
    else:
        return raw, {
            "compressed": False,
            "header_magic": raw[:4].hex(),
            "used_dict": False,
            "dict_id": None,
            "raw_size": len(raw),
            "uncompressed_size": len(raw),
        }

    frame = raw[pos:]
    backend = _detect_backend()
    if backend == "none":
        raise RuntimeError(
            "Không tìm thấy thư viện Zstd! Trên iPhone a-Shell hãy chạy: pip install zstandard (hoặc cài bản .ipa có sẵn libzstd)."
        )

    if backend == "native_ctypes":
        lib = _try_load_native_lib()
        assert lib is not None
        dctx = _get_dctx()
        exact_csize = int(lib.ZSTD_findFrameCompressedSize(frame, len(frame)))
        if not lib.ZSTD_isError(exact_csize) and 0 < exact_csize <= len(frame):
            frame = frame[:exact_csize]
        frame_dict_id = int(lib.ZSTD_getDictID_fromFrame(frame, len(frame)))
        fcs = int(lib.ZSTD_getFrameContentSize(frame, len(frame)))
        if 0 < fcs < 256 * 1024 * 1024:
            cap = fcs
        elif 0 < declared_size < 256 * 1024 * 1024:
            cap = declared_size
        else:
            cap = max(len(frame) * 16, 4 * 1024 * 1024)

        out_buf = ctypes.create_string_buffer(cap + 256)
        if frame_dict_id != 0:
            ddict, loaded_did, _ = _get_ddict(dict_path)
            if loaded_did != frame_dict_id:
                raise ValueError(
                    f"Dict ID không khớp: file yêu cầu {hex(frame_dict_id)} nhưng đang nạp {hex(loaded_did)}."
                )
            ret = lib.ZSTD_decompress_usingDDict(dctx, out_buf, len(out_buf), frame, len(frame), ddict)
        else:
            ret = lib.ZSTD_decompressDCtx(dctx, out_buf, len(out_buf), frame, len(frame))
        if lib.ZSTD_isError(ret):
            err_msg = lib.ZSTD_getErrorName(ret).decode("utf-8", "replace")
            raise RuntimeError(f"Lỗi giải nén Zstd: {err_msg}")
        plain = out_buf.raw[:ret]

    elif backend == "zstandard":
        import zstandard  # type: ignore
        frame_dict_id = _parse_frame_dict_id_py(frame)
        if frame_dict_id != 0:
            raw_d, loaded_did, _ = _read_dict_raw(dict_path)
            if loaded_did != frame_dict_id:
                raise ValueError(f"Dict ID không khớp: {hex(frame_dict_id)} vs {hex(loaded_did)}")
            dobj = zstandard.ZstdDecompressor(dict_data=zstandard.ZstdCompressionDict(raw_d))
        else:
            dobj = zstandard.ZstdDecompressor()
        try:
            plain = dobj.decompress(frame, max_output_size=max(declared_size + 4096, 32 * 1024 * 1024))
        except Exception:
            # Handle trailing watermark bytes via streaming reader (stops cleanly at end of first frame)
            import io
            with dobj.stream_reader(io.BytesIO(frame), read_across_frames=False) as sr:
                plain = sr.read()

    elif backend == "pyzstd":
        import pyzstd  # type: ignore
        frame_dict_id = _parse_frame_dict_id_py(frame)
        if frame_dict_id != 0:
            raw_d, loaded_did, _ = _read_dict_raw(dict_path)
            if loaded_did != frame_dict_id:
                raise ValueError(f"Dict ID không khớp: {hex(frame_dict_id)} vs {hex(loaded_did)}")
            zd = pyzstd.ZstdDict(raw_d)
            dctx = pyzstd.ZstdDecompressor(zstd_dict=zd)
            plain = dctx.decompress(frame)
        else:
            plain = pyzstd.decompress(frame)

    else:  # cli_zstd
        frame_dict_id = _parse_frame_dict_id_py(frame)
        cmd = ["zstd", "-d", "-c", "--no-check"]
        if frame_dict_id != 0:
            _, _, dpath = _read_dict_raw(dict_path)
            cmd.extend(["-D", dpath])
        proc = subprocess.run(cmd, input=frame, capture_output=True, check=False)
        if proc.returncode != 0 and not proc.stdout:
            raise RuntimeError(f"Lỗi zstd CLI: {proc.stderr.decode('utf-8', 'replace')}")
        plain = proc.stdout

    return plain, {
        "compressed": True,
        "header_magic": header_magic.hex(),
        "used_dict": frame_dict_id != 0,
        "dict_id": hex(frame_dict_id) if frame_dict_id else None,
        "raw_size": len(raw),
        "uncompressed_size": len(plain),
    }


def compress_aov_bytes(
    plain: bytes,
    header_magic: bytes = b"\x22\x4a\x00\xef",
    use_dict: bool = True,
    level: int = 6,
    dict_path: Optional[str] = None,
) -> bytes:
    """Compress raw bytes back into AoV's `header_magic + <u32 len> + ZSTD frame` format."""
    backend = _detect_backend()
    if backend == "none":
        raise RuntimeError(
            "Không tìm thấy thư viện Zstd! Trên iPhone a-Shell hãy chạy: pip install zstandard."
        )

    if backend == "native_ctypes":
        lib = _try_load_native_lib()
        assert lib is not None
        cctx = _get_cctx()
        bound = int(lib.ZSTD_compressBound(len(plain)))
        out_buf = ctypes.create_string_buffer(bound + 64)
        if use_dict:
            cdict, _ = _get_cdict(level=level, dict_path=dict_path)
            ret = lib.ZSTD_compress_usingCDict(cctx, out_buf, len(out_buf), plain, len(plain), cdict)
        else:
            ret = lib.ZSTD_compressCCtx(cctx, out_buf, len(out_buf), plain, len(plain), int(level))
        if lib.ZSTD_isError(ret):
            err_msg = lib.ZSTD_getErrorName(ret).decode("utf-8", "replace")
            raise RuntimeError(f"Lỗi nén Zstd: {err_msg}")
        frame = out_buf.raw[:ret]

    elif backend == "zstandard":
        import zstandard  # type: ignore
        if use_dict:
            raw_d, _, _ = _read_dict_raw(dict_path)
            cobj = zstandard.ZstdCompressor(level=int(level), dict_data=zstandard.ZstdCompressionDict(raw_d))
        else:
            cobj = zstandard.ZstdCompressor(level=int(level))
        frame = cobj.compress(plain)

    elif backend == "pyzstd":
        import pyzstd  # type: ignore
        if use_dict:
            raw_d, _, _ = _read_dict_raw(dict_path)
            frame = pyzstd.compress(plain, level_or_option=int(level), zstd_dict=pyzstd.ZstdDict(raw_d))
        else:
            frame = pyzstd.compress(plain, level_or_option=int(level))

    else:  # cli_zstd
        cmd = ["zstd", f"-{int(level)}", "-c"]
        if use_dict:
            _, _, dpath = _read_dict_raw(dict_path)
            cmd.extend(["-D", dpath])
        proc = subprocess.run(cmd, input=plain, capture_output=True, check=False)
        if proc.returncode != 0:
            raise RuntimeError(f"Lỗi nén zstd CLI: {proc.stderr.decode('utf-8', 'replace')}")
        frame = proc.stdout

    if header_magic:
        return header_magic + struct.pack("<I", len(plain)) + frame
    return frame
