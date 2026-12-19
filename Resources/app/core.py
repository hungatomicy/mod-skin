"""
AoV / Lien Quan Mobile - Mod Skin Porter Core Engine (Pure Python 3.10+, zero external deps).
Supports porting KPM-style resource-redirect skin mods from an older hotfix onto a clean newer build:
  - Auto-detects Resources/<ver> directory, mod payload folders, direct Databin overrides, language shifts.
  - Reads both standard AoV UnityFS v8 (LZ4/LZ4HC) and obfuscated LZMA UnityFS (flags=0x6c1).
  - Performs round-trip self-test on clean original bundles before merging.
  - Merges dlcconfig, resourcepackerinfosetall, and resourceverificationinfosetall with full CRC32 sync.
  - Runs post-build integrity audit and optional Resources.zip + manifest.json export.
"""

from __future__ import annotations

import hashlib
import json
import lzma
import os
import shutil
import struct
import time
import zipfile
import zlib
from collections import Counter
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple


# =====================================================================
# Low-level LZ4 (pure Python) & AoV UnityFS v8 reader/writer
# =====================================================================

def lz4_decompress(src: bytes, uncompressed_size: int) -> bytes:
    out = bytearray()
    i = 0
    n = len(src)
    while i < n:
        token = src[i]
        i += 1
        lit_len = token >> 4
        if lit_len == 15:
            while True:
                b = src[i]
                i += 1
                lit_len += b
                if b != 255:
                    break
        out.extend(src[i : i + lit_len])
        i += lit_len
        if i >= n:
            break
        offset = src[i] | (src[i + 1] << 8)
        i += 2
        match_len = (token & 0x0F) + 4
        if (token & 0x0F) == 15:
            while True:
                b = src[i]
                i += 1
                match_len += b
                if b != 255:
                    break
        start = len(out) - offset
        for j in range(match_len):
            out.append(out[start + j])
    if len(out) != uncompressed_size:
        raise ValueError(f"LZ4 size mismatch: expected {uncompressed_size}, got {len(out)}")
    return bytes(out)


def lz4_compress(src: bytes) -> bytes:
    n = len(src)
    out = bytearray()
    anchor = 0
    i = 0
    ht: Dict[bytes, int] = {}
    limit = n - 5
    while i < limit:
        seq = src[i : i + 4]
        prev = ht.get(seq)
        ht[seq] = i
        if prev is not None and i - prev <= 65535 and src[prev : prev + 4] == seq:
            mlen = 4
            while i + mlen < limit and src[prev + mlen] == src[i + mlen]:
                mlen += 1
            lit_len = i - anchor
            out.append((min(lit_len, 15) << 4) | min(mlen - 4, 15))
            if lit_len >= 15:
                rem = lit_len - 15
                while rem >= 255:
                    out.append(255)
                    rem -= 255
                out.append(rem)
            out.extend(src[anchor:i])
            off = i - prev
            out.append(off & 0xFF)
            out.append((off >> 8) & 0xFF)
            if mlen - 4 >= 15:
                rem = (mlen - 4) - 15
                while rem >= 255:
                    out.append(255)
                    rem -= 255
                out.append(rem)
            i += mlen
            anchor = i
        else:
            i += 1
    lit_len = n - anchor
    out.append(min(lit_len, 15) << 4)
    if lit_len >= 15:
        rem = lit_len - 15
        while rem >= 255:
            out.append(255)
            rem -= 255
        out.append(rem)
    out.extend(src[anchor:n])
    return bytes(out)


def _read_cstr(data: bytes, pos: int) -> Tuple[str, int]:
    end = data.index(b"\x00", pos)
    return data[pos:end].decode("utf-8", errors="replace"), end + 1


def unpack_aov_unityfs(path: Path) -> Dict[str, Any]:
    data = path.read_bytes()
    pos = 0
    sig, pos = _read_cstr(data, pos)
    if sig != "UnityFS":
        raise ValueError(f"Not a UnityFS bundle: {path} (sig={sig!r})")
    ver = struct.unpack_from(">I", data, pos)[0]
    pos += 4
    unity_ver, pos = _read_cstr(data, pos)
    unity_rev, pos = _read_cstr(data, pos)
    size, c_info_sz, u_info_sz, flags = struct.unpack_from(">QIII", data, pos)
    pos += 20
    if ver >= 7:
        pos = (pos + 15) & ~15
    comp_type = flags & 0x3F

    # Modded/obfuscated AoV LZMA bundles (flags=0x6c1): raw LZMA stream starts at aligned offset 64
    if comp_type == 1:
        props = data[pos]
        dict_sz = struct.unpack_from("<I", data, pos + 1)[0]
        lc = props % 9
        rem = props // 9
        lp = rem % 5
        pb = rem // 5
        dec = lzma.LZMADecompressor(
            format=lzma.FORMAT_RAW,
            filters=[{"id": lzma.FILTER_LZMA1, "lc": lc, "lp": lp, "pb": pb, "dict_size": dict_sz}],
        )
        raw = dec.decompress(data[pos + 5 :])
        return {
            "ver": ver,
            "unity_ver": unity_ver,
            "unity_rev": unity_rev,
            "flags": hex(flags),
            "c_info_sz": 0,
            "blocks_pos": pos,
            "blocks": [],
            "nodes": [("LZMA", 0, len(raw), 4)],
            "files": {"LZMA": raw},
        }

    if flags & 0x80:
        c_info = data[len(data) - c_info_sz :]
        blocks_pos = pos
    else:
        c_info = data[pos : pos + c_info_sz]
        blocks_pos = pos + c_info_sz
        if flags & 0x200:
            blocks_pos = (blocks_pos + 15) & ~15

    if comp_type == 0:
        u_info = c_info
    elif comp_type in (2, 3):
        u_info = lz4_decompress(c_info, u_info_sz)
    else:
        raise ValueError(f"Unsupported UnityFS compression type: {comp_type}")

    ip = 16
    block_count = struct.unpack_from(">I", u_info, ip)[0]
    ip += 4
    blocks = []
    for _ in range(block_count):
        bflags, _pad, u_sz, c_sz = struct.unpack_from(">HHII", u_info, ip)
        ip += 12
        blocks.append((bflags, u_sz, c_sz))
    node_count = struct.unpack_from(">I", u_info, ip)[0]
    ip += 4
    nodes = []
    for _ in range(node_count):
        n_sz, n_off, n_flags = struct.unpack_from(">QQI", u_info, ip)
        ip += 20
        n_path, ip = _read_cstr(u_info, ip)
        nodes.append((n_path, n_off, n_sz, n_flags))

    buf = bytearray()
    cur = blocks_pos
    for bflags, u_sz, c_sz in blocks:
        chunk = data[cur : cur + c_sz]
        cur += c_sz
        bcomp = bflags & 0x3F
        if bcomp == 0:
            buf.extend(chunk)
        elif bcomp in (2, 3):
            buf.extend(lz4_decompress(chunk, u_sz))
        else:
            raise ValueError(f"Unsupported block compression type: {bcomp}")

    files = {n_path: bytes(buf[n_off : n_off + n_sz]) for n_path, n_off, n_sz, _ in nodes}
    return {
        "ver": ver,
        "unity_ver": unity_ver,
        "unity_rev": unity_rev,
        "flags": hex(flags),
        "c_info_sz": c_info_sz,
        "blocks_pos": blocks_pos,
        "blocks": blocks,
        "nodes": nodes,
        "files": files,
    }


def pack_aov_unityfs(cab_name: str, cab_bytes: bytes, unity_ver: str = "5.x.x", unity_rev: str = "2022.3.5f1") -> bytes:
    block_sz = (len(cab_bytes) + 15) & ~15
    block_data = cab_bytes + b"\x00" * (block_sz - len(cab_bytes))

    u_info = bytearray()
    u_info.extend(b"\x00" * 16)
    u_info.extend(struct.pack(">I", 1))
    u_info.extend(struct.pack(">HHII", 0x0040, 0x0000, block_sz, block_sz))
    u_info.extend(struct.pack(">I", 1))
    u_info.extend(struct.pack(">QQI", len(cab_bytes), 0, 4))
    u_info.extend(cab_name.encode("utf-8") + b"\x00")
    u_info_bytes = bytes(u_info)

    c_info = lz4_compress(u_info_bytes)
    if lz4_decompress(c_info, len(u_info_bytes)) != u_info_bytes:
        raise RuntimeError("LZ4 self-verification failed")

    prefix = b"UnityFS\x00" + struct.pack(">I", 8) + unity_ver.encode() + b"\x00" + unity_rev.encode() + b"\x00"
    hdr_end = len(prefix) + 20
    info_start = (hdr_end + 15) & ~15
    blocks_start = (info_start + len(c_info) + 15) & ~15
    total_size = blocks_start + len(block_data)

    out = bytearray()
    out.extend(prefix)
    out.extend(struct.pack(">QIII", total_size, len(c_info), len(u_info_bytes), 0x243))
    out.extend(b"\x00" * (info_start - len(out)))
    out.extend(c_info)
    out.extend(b"\x00" * (blocks_start - len(out)))
    out.extend(block_data)
    return bytes(out)


# =====================================================================
# Unity SerializedFile & MonoBehaviour parsers / serializers
# =====================================================================

def parse_serialized_file(b: bytes) -> Dict[str, Any]:
    pos = 0
    meta_sz, file_sz, ver, data_off = struct.unpack_from(">IIII", b, pos)
    pos += 16
    endian = b[pos]
    pos += 4
    if ver >= 22:
        meta_sz, file_sz, data_off = struct.unpack_from(">IQQ", b, pos)
        pos += 20
        pos += 8
    ef = "<" if endian == 0 else ">"

    def r_cstr() -> str:
        nonlocal pos
        end = b.index(b"\x00", pos)
        s = b[pos:end].decode("utf-8", errors="replace")
        pos = end + 1
        return s

    unity_ver = r_cstr()
    target_platform = struct.unpack_from(ef + "i", b, pos)[0]
    pos += 4
    enable_type_tree = b[pos]
    pos += 1
    type_count = struct.unpack_from(ef + "i", b, pos)[0]
    pos += 4
    types = []
    for _ in range(type_count):
        class_id = struct.unpack_from(ef + "i", b, pos)[0]
        pos += 4 + 1 + 2
        if class_id == 114:
            pos += 16
        pos += 16
        if enable_type_tree:
            node_cnt, str_buf_sz = struct.unpack_from(ef + "II", b, pos)
            pos += 8 + node_cnt * 32 + str_buf_sz
            dep_cnt = struct.unpack_from(ef + "i", b, pos)[0]
            pos += 4 + dep_cnt * 4
        types.append(class_id)
    obj_count = struct.unpack_from(ef + "i", b, pos)[0]
    pos += 4
    objects = []
    for _ in range(obj_count):
        pos = (pos + 3) & ~3
        entry_pos = pos
        path_id = struct.unpack_from(ef + "q", b, pos)[0]
        byte_start = struct.unpack_from(ef + "Q", b, pos + 8)[0]
        byte_sz = struct.unpack_from(ef + "I", b, pos + 16)[0]
        type_idx = struct.unpack_from(ef + "i", b, pos + 20)[0]
        pos += 24
        objects.append(
            {
                "path_id": path_id,
                "byte_start": byte_start,
                "offset": data_off + byte_start,
                "size": byte_sz,
                "type_idx": type_idx,
                "class_id": types[type_idx],
                "entry_pos": entry_pos,
            }
        )
    return {
        "ver": ver,
        "endian": endian,
        "meta_sz": meta_sz,
        "file_sz": file_sz,
        "data_off": data_off,
        "unity_ver": unity_ver,
        "target_platform": target_platform,
        "objects": objects,
    }


def rebuild_serialized_file(orig_cab: bytes, replacements_by_path_id: Dict[int, bytes]) -> bytes:
    sf = parse_serialized_file(orig_cab)
    data_off = sf["data_off"]
    header_meta = bytearray(orig_cab[:data_off])
    objs_sorted = sorted(sf["objects"], key=lambda o: o["offset"])

    data_buf = bytearray()
    new_meta: Dict[int, Tuple[int, int]] = {}
    for o in objs_sorted:
        rem = len(data_buf) & 7
        if rem:
            data_buf.extend(b"\x00" * (8 - rem))
        new_start = len(data_buf)
        payload = replacements_by_path_id.get(o["path_id"], orig_cab[o["offset"] : o["offset"] + o["size"]])
        data_buf.extend(payload)
        new_meta[o["path_id"]] = (new_start, len(payload))

    new_file_sz = data_off + len(data_buf)
    struct.pack_into(">Q", header_meta, 24, new_file_sz)
    ef = "<" if sf["endian"] == 0 else ">"
    for o in sf["objects"]:
        ep = o["entry_pos"]
        new_start, new_sz = new_meta[o["path_id"]]
        struct.pack_into(ef + "Q", header_meta, ep + 8, new_start)
        struct.pack_into(ef + "I", header_meta, ep + 16, new_sz)
    return bytes(header_meta) + bytes(data_buf)


class _Reader:
    def __init__(self, b: bytes, pos: int = 0):
        self.b = b
        self.pos = pos

    def align4(self) -> None:
        self.pos = (self.pos + 3) & ~3

    def i32(self) -> int:
        v = struct.unpack_from("<i", self.b, self.pos)[0]
        self.pos += 4
        return v

    def i64(self) -> int:
        v = struct.unpack_from("<q", self.b, self.pos)[0]
        self.pos += 8
        return v

    def u64(self) -> int:
        v = struct.unpack_from("<Q", self.b, self.pos)[0]
        self.pos += 8
        return v

    def u16(self) -> int:
        v = struct.unpack_from("<H", self.b, self.pos)[0]
        self.pos += 2
        return v

    def u8(self) -> int:
        v = self.b[self.pos]
        self.pos += 1
        return v

    def string(self) -> str:
        n = self.i32()
        s = self.b[self.pos : self.pos + n].decode("utf-8", errors="replace")
        self.pos += n
        self.align4()
        return s

    def mono_header(self) -> Dict[str, Any]:
        go = (self.i32(), self.i64())
        enabled = self.u8()
        self.align4()
        script = (self.i32(), self.i64())
        name = self.string()
        return {"go": go, "enabled": enabled, "script": script, "name": name}


class _Writer:
    def __init__(self):
        self.buf = bytearray()

    def align4(self) -> None:
        rem = len(self.buf) & 3
        if rem:
            self.buf.extend(b"\x00" * (4 - rem))

    def i32(self, v: int) -> None:
        self.buf.extend(struct.pack("<i", v))

    def i64(self, v: int) -> None:
        self.buf.extend(struct.pack("<q", v))

    def u64(self, v: int) -> None:
        self.buf.extend(struct.pack("<Q", v))

    def u16(self, v: int) -> None:
        self.buf.extend(struct.pack("<H", v))

    def u8(self, v: int) -> None:
        self.buf.append(v & 0xFF)

    def string(self, s: str) -> None:
        b = s.encode("utf-8")
        self.i32(len(b))
        self.buf.extend(b)
        self.align4()

    def mono_header(self, hdr: Dict[str, Any]) -> None:
        self.i32(hdr["go"][0])
        self.i64(hdr["go"][1])
        self.u8(hdr["enabled"])
        self.align4()
        self.i32(hdr["script"][0])
        self.i64(hdr["script"][1])
        self.string(hdr["name"])

    def bytes(self) -> bytes:
        return bytes(self.buf)


def parse_dlc_bundle(bundle_path: Path) -> Tuple[Dict[str, Any], Dict[str, Any], bytes, int]:
    u = unpack_aov_unityfs(bundle_path)
    cab = next(iter(u["files"].values()))
    sf = parse_serialized_file(cab)
    obj = next(o for o in sf["objects"] if o["class_id"] == 114)
    r = _Reader(cab, obj["offset"])
    hdr = r.mono_header()
    n_items = r.i32()
    items = [(r.string(), r.u64(), r.u64()) for _ in range(n_items)]
    n_cfgs = r.i32()
    cfgs = []
    for _ in range(n_cfgs):
        cid = r.i32()
        n_rl = r.i32()
        rl = list(struct.unpack_from(f"<{n_rl}i", r.b, r.pos))
        r.pos += 4 * n_rl
        cfgs.append((cid, rl))
    rev = r.string()
    appver = r.string()
    btype = r.i32()
    exc = r.u8()
    r.align4()
    if r.pos != obj["offset"] + obj["size"]:
        raise ValueError(f"DLCConfig parse mismatch: {r.pos} vs {obj['offset'] + obj['size']}")
    dlc = {"hdr": hdr, "items": items, "cfgs": cfgs, "rev": rev, "appver": appver, "btype": btype, "exc": exc}
    return dlc, u, cab, obj["path_id"]


def serialize_dlc(dlc: Dict[str, Any]) -> bytes:
    w = _Writer()
    w.mono_header(dlc["hdr"])
    w.i32(len(dlc["items"]))
    for rp, crc, sz in dlc["items"]:
        w.string(rp)
        w.u64(crc)
        w.u64(sz)
    w.i32(len(dlc["cfgs"]))
    for cid, rl in dlc["cfgs"]:
        w.i32(cid)
        w.i32(len(rl))
        if rl:
            w.buf.extend(struct.pack(f"<{len(rl)}i", *rl))
    w.string(dlc["rev"])
    w.string(dlc["appver"])
    w.i32(dlc["btype"])
    w.u8(dlc["exc"])
    w.align4()
    return w.bytes()


def parse_verif_bundle(bundle_path: Path) -> Tuple[Dict[str, Any], Dict[str, Any], bytes, int]:
    u = unpack_aov_unityfs(bundle_path)
    cab = next(iter(u["files"].values()))
    sf = parse_serialized_file(cab)
    obj = next(o for o in sf["objects"] if o["class_id"] == 114)
    r = _Reader(cab, obj["offset"])
    hdr = r.mono_header()
    ver = r.string()
    svn = r.string()
    nz = r.i32()
    zips = [(r.string(), r.u64()) for _ in range(nz)]
    nd = r.i32()
    dbs = [(r.string(), r.i64()) for _ in range(nd)]
    if r.pos != obj["offset"] + obj["size"]:
        raise ValueError(f"Verif parse mismatch: {r.pos} vs {obj['offset'] + obj['size']}")
    v = {"hdr": hdr, "ver": ver, "svn": svn, "zips": zips, "dbs": dbs}
    return v, u, cab, obj["path_id"]


def serialize_verif(v: Dict[str, Any]) -> bytes:
    w = _Writer()
    w.mono_header(v["hdr"])
    w.string(v["ver"])
    w.string(v["svn"])
    w.i32(len(v["zips"]))
    for p, crc in v["zips"]:
        w.string(p)
        w.u64(crc)
    w.i32(len(v["dbs"]))
    for p, crc in v["dbs"]:
        w.string(p)
        w.i64(crc)
    return w.bytes()


def parse_packer_bundle(bundle_path: Path) -> Tuple[Dict[str, Dict[str, Any]], Dict[str, Any], bytes]:
    u = unpack_aov_unityfs(bundle_path)
    cab = next(iter(u["files"].values()))
    sf = parse_serialized_file(cab)
    monos: Dict[str, Dict[str, Any]] = {}
    for o in sf["objects"]:
        if o["class_id"] != 114:
            continue
        r = _Reader(cab, o["offset"])
        hdr = r.mono_header()
        ver = r.string()
        svn = r.string()
        set_name = r.string()
        n_packs = r.i32()
        packs = []
        for _ in range(n_packs):
            path_ifs = r.string()
            pkg_type = r.i32()
            crc_xor = r.u64()
            tag = r.string()
            flags = r.u16()
            r.align4()
            n_res = r.i32()
            items = [(r.i64(), r.string()) for _ in range(n_res)]
            packs.append(
                {
                    "path": path_ifs,
                    "pkgType": pkg_type,
                    "crcXor": crc_xor,
                    "tag": tag,
                    "flags": flags,
                    "items": items,
                }
            )
        n_map = r.i32()
        pmap = list(struct.unpack_from(f"<{2 * n_map}i", r.b, r.pos))
        r.pos += 8 * n_map
        pairs = [(pmap[2 * i], pmap[2 * i + 1]) for i in range(n_map)]
        if r.pos != o["offset"] + o["size"]:
            raise ValueError(f"Packer parse mismatch in {hdr['name']}: {r.pos} vs {o['offset'] + o['size']}")
        monos[hdr["name"]] = {
            "hdr": hdr,
            "path_id": o["path_id"],
            "ver": ver,
            "svn": svn,
            "set_name": set_name,
            "packs": packs,
            "pairs": pairs,
        }
    return monos, u, cab


def serialize_packer_mono(m: Dict[str, Any]) -> bytes:
    w = _Writer()
    w.mono_header(m["hdr"])
    w.string(m["ver"])
    w.string(m["svn"])
    w.string(m["set_name"])
    w.i32(len(m["packs"]))
    for p in m["packs"]:
        w.string(p["path"])
        w.i32(p["pkgType"])
        w.u64(p["crcXor"])
        w.string(p["tag"])
        w.u16(p["flags"])
        w.align4()
        w.i32(len(p["items"]))
        for h, ext in p["items"]:
            w.i64(h)
            w.string(ext)
    w.i32(len(m["pairs"]))
    if m["pairs"]:
        flat = [x for pair in m["pairs"] for x in pair]
        w.buf.extend(struct.pack(f"<{len(flat)}i", *flat))
    return w.bytes()


# =====================================================================
# Auto-detection helpers (generalized across versions & mod authors)
# =====================================================================

def scrc32(b: bytes) -> int:
    c = zlib.crc32(b) & 0xFFFFFFFF
    return c if c < 0x80000000 else c - 0x100000000


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def find_version_dir(root: Path) -> Tuple[Path, str]:
    """Locate the Resources/<ver> directory inside a selected folder."""
    root = Path(root).resolve()
    if not root.exists():
        raise FileNotFoundError(f"Không tìm thấy thư mục: {root}")

    marker = Path("assetbundle/resourcepackerinfosetall.assetbundle")
    # Direct hit
    if (root / marker).is_file():
        return root, root.name

    # Search up to depth 4 (skip __MACOSX)
    candidates: List[Path] = []
    for p in root.rglob("resourcepackerinfosetall.assetbundle"):
        if "__MACOSX" in p.parts:
            continue
        if p.parent.name == "assetbundle":
            ver_dir = p.parent.parent
            candidates.append(ver_dir)

    if not candidates:
        raise FileNotFoundError(
            f"Không tìm thấy 'assetbundle/resourcepackerinfosetall.assetbundle' trong: {root}"
        )
    # Pick shallowest candidate
    candidates.sort(key=lambda x: len(x.parts))
    ver_dir = candidates[0]
    return ver_dir, ver_dir.name


def read_version_txt(ver_dir: Path) -> str:
    vp = ver_dir / "version.txt"
    return vp.read_text(encoding="utf-8", errors="replace").strip() if vp.is_file() else ver_dir.name


def _detect_mod_payload_dirs(goc_dir: Path, mod_dir: Path, mm_packs: List[Dict[str, Any]], goc_pack_paths: set) -> Tuple[List[str], set]:
    """Dynamically detect custom mod directories and mod pack paths (no hardcoded KPM names)."""
    goc_top_dirs = {p.name for p in goc_dir.iterdir() if p.is_dir()}
    mod_top_dirs = {p.name for p in mod_dir.iterdir() if p.is_dir() and p.name != "__MACOSX"}
    extra_dirs = sorted(mod_top_dirs - goc_top_dirs)
    extra_prefixes = tuple(f"{d}/" for d in extra_dirs)

    mod_pack_paths = set()
    for p in mm_packs:
        path = p["path"]
        if path in goc_pack_paths:
            continue
        if extra_prefixes and path.startswith(extra_prefixes):
            mod_pack_paths.add(path)
        elif (mod_dir / path).is_file() and not (goc_dir / path).is_file():
            mod_pack_paths.add(path)
    return extra_dirs, mod_pack_paths


def _detect_direct_databin_overrides(goc_dir: Path, mod_dir: Path, goc_verif_dbs: set) -> List[Dict[str, Any]]:
    """
    Detect non-verified Databin files directly overwritten by the mod installer.
    Uses timestamp matching against the mod's modified bundles (dlcconfig/packer/verif)
    plus known FPS/Render/Sound override heuristics if timestamps were flattened.
    """
    # Estimate mod install timestamp from the 3 modified assetbundles
    bundle_mtimes = []
    for bn in [
        "assetbundle/dlcconfig.assetbundle",
        "assetbundle/resourcepackerinfosetall.assetbundle",
        "assetbundle/resourceverificationinfosetall.assetbundle",
    ]:
        p = mod_dir / bn
        if p.is_file():
            bundle_mtimes.append(p.stat().st_mtime)
    mod_mtime = sorted(bundle_mtimes)[len(bundle_mtimes) // 2] if bundle_mtimes else 0.0

    # Estimate base game mtime from common untouched files in mod_dir
    base_mtimes = [
        p.stat().st_mtime
        for p in mod_dir.iterdir()
        if p.is_file() and p.name.endswith(".pkg.bytes")
    ]
    base_mtime = sorted(base_mtimes)[len(base_mtimes) // 2] if base_mtimes else 0.0
    has_distinct_mtime = abs(mod_mtime - base_mtime) > 120  # > 2 minutes apart

    known_direct_names = {
        "60fpswhitelist.bytes",
        "veryhighframemodeblacklist.bytes",
        "defaultrenderhd.bytes",
        "resawakenbattlesound.bytes",
        "rescomponentprefabreplace.bytes",
    }

    candidates = []
    db_root = mod_dir / "Databin/Client"
    if not db_root.is_dir():
        return candidates

    for mp in sorted(db_root.rglob("*.bytes")):
        rel = mp.relative_to(mod_dir).as_posix()
        gp = goc_dir / rel
        if not gp.is_file():
            continue
        if rel in goc_verif_dbs:
            # Verified Databins are handled via mod ZIP overrides + CRC update, not direct overwrite
            continue
        if mp.stat().st_size == gp.stat().st_size and sha256_file(mp) == sha256_file(gp):
            continue

        near_mod_time = has_distinct_mtime and abs(mp.stat().st_mtime - mod_mtime) <= 300
        is_known = mp.name.lower() in known_direct_names
        if near_mod_time or is_known:
            candidates.append(
                {
                    "path": rel,
                    "goc_size": gp.stat().st_size,
                    "mod_size": mp.stat().st_size,
                    "reason": "Trùng thời điểm cài mod" if near_mod_time else "Databin tùy chỉnh phổ biến",
                    "selected_by_default": True,
                }
            )
    return candidates


def _detect_language_hash_patches(
    g_monos: Dict[str, Dict[str, Any]],
    m_monos: Dict[str, Dict[str, Any]],
    mod_pack_hashes: set,
) -> Dict[int, int]:
    """Automatically detect shifted languageMap.txt (or other language file) hashes."""
    patches: Dict[int, int] = {}
    for nm, gm in g_monos.items():
        if nm == "ResourcePackerInfoSetXML" or nm not in m_monos:
            continue
        mm = m_monos[nm]
        g_by_path = {p["path"]: p["items"] for p in gm["packs"]}
        m_by_path = {p["path"]: p["items"] for p in mm["packs"]}
        for path, g_items in g_by_path.items():
            if path not in m_by_path:
                continue
            m_items = m_by_path[path]
            g_set = set(g_items)
            m_set = set(m_items)
            g_only = [(h, ext) for (h, ext) in g_set - m_set if h in mod_pack_hashes]
            m_only = list(m_set - g_set)
            for gh, gext in g_only:
                # Find corresponding shifted hash with same extension in m_only
                same_ext = [mh for (mh, mext) in m_only if mext == gext]
                if len(same_ext) == 1:
                    patches[gh] = same_ext[0]
                elif same_ext:
                    # Pick closest hash (typically shifted by 0x200000000)
                    best = min(same_ext, key=lambda mh: abs(mh - gh))
                    patches[gh] = best
    return patches


def _read_mod_databin_overrides(
    mod_dir: Path,
    gm_packs: List[Dict[str, Any]],
    mod_packs: List[Dict[str, Any]],
) -> Dict[str, Tuple[str, bytes, int]]:
    """Map lowercased databin filename -> (mod_pack_path, raw_bytes, signed_crc32)."""
    gp_db = next((p for p in gm_packs if p["path"] == "Databin/Client/"), None)
    if not gp_db:
        return {}
    hash_to_modpack = {}
    for p in mod_packs:
        for h, _ in p["items"]:
            hash_to_modpack.setdefault(h, p["path"])

    result: Dict[str, Tuple[str, bytes, int]] = {}
    for h, _ in gp_db["items"]:
        mp_path = hash_to_modpack.get(h)
        if not mp_path:
            continue
        fp = mod_dir / mp_path
        if not fp.is_file() or fp.read_bytes()[:4] != b"PK\x03\x04":
            continue
        with zipfile.ZipFile(fp) as zf:
            if not zf.infolist():
                continue
            inf = zf.infolist()[0]
            with zf.open(inf) as f:
                f._expected_crc = None  # AoV/KPM mod zips may set CRC=0
                raw = f.read()
            result[inf.filename.lower()] = (mp_path, raw, scrc32(raw))
    return result


# =====================================================================
# Public API 1: Analyze / Scan (pre-flight preview)
# =====================================================================

def analyze_folders(goc_root: str, mod_root: str) -> Dict[str, Any]:
    goc_dir, goc_ver_folder = find_version_dir(Path(goc_root))
    mod_dir, mod_ver_folder = find_version_dir(Path(mod_root))

    goc_ver = read_version_txt(goc_dir)
    mod_ver = read_version_txt(mod_dir)

    g_monos, g_pu, _ = parse_packer_bundle(goc_dir / "assetbundle/resourcepackerinfosetall.assetbundle")
    m_monos, m_pu, _ = parse_packer_bundle(mod_dir / "assetbundle/resourcepackerinfosetall.assetbundle")
    gm = g_monos["ResourcePackerInfoSetXML"]
    mm = m_monos["ResourcePackerInfoSetXML"]

    gv, _, _, _ = parse_verif_bundle(goc_dir / "assetbundle/resourceverificationinfosetall.assetbundle")
    mv, _, _, _ = parse_verif_bundle(mod_dir / "assetbundle/resourceverificationinfosetall.assetbundle")
    gd, _, _, _ = parse_dlc_bundle(goc_dir / "assetbundle/dlcconfig.assetbundle")
    md, _, _, _ = parse_dlc_bundle(mod_dir / "assetbundle/dlcconfig.assetbundle")

    goc_pack_paths = {p["path"] for p in gm["packs"]}
    extra_dirs, mod_pack_paths = _detect_mod_payload_dirs(goc_dir, mod_dir, mm["packs"], goc_pack_paths)
    mod_packs = [p for p in mm["packs"] if p["path"] in mod_pack_paths]
    mod_hashes = {h for p in mod_packs for h, _ in p["items"]}

    # Count files in goc & mod payload dirs
    goc_file_count = sum(1 for p in goc_dir.rglob("*") if p.is_file())
    mod_payload_files = 0
    mod_payload_bytes = 0
    for d in extra_dirs:
        for p in (mod_dir / d).rglob("*"):
            if p.is_file():
                mod_payload_files += 1
                mod_payload_bytes += p.stat().st_size

    # Replaced zero-item parents
    m_nonmod_by_path = {p["path"]: p for p in mm["packs"] if p["path"] not in mod_pack_paths}
    m_child_to_mod_parents: Dict[str, set] = {}
    for a, b in mm["pairs"]:
        pa, pb = mm["packs"][a]["path"], mm["packs"][b]["path"]
        if pa in mod_pack_paths:
            m_child_to_mod_parents.setdefault(pb, set()).add(pa)
    g_parent_to_children: Dict[str, set] = {}
    for a, b in gm["pairs"]:
        g_parent_to_children.setdefault(gm["packs"][a]["path"], set()).add(gm["packs"][b]["path"])

    replaced_zero_parents = []
    removed_overlap_packs = 0
    emptied_packs = 0
    for p in gm["packs"]:
        path = p["path"]
        gh = {h for h, _ in p["items"]}
        if path not in m_nonmod_by_path:
            if gh & mod_hashes:
                removed_overlap_packs += 1
            elif any(ch in m_child_to_mod_parents for ch in g_parent_to_children.get(path, set())):
                replaced_zero_parents.append(path)
        else:
            if len(p["items"]) > 0 and len(m_nonmod_by_path[path]["items"]) == 0:
                emptied_packs += 1

    # Databin overrides & CRC updates
    mod_db_overrides = _read_mod_databin_overrides(mod_dir, gm["packs"], mod_packs)
    verif_db_updates = []
    for path, _gcrc in gv["dbs"]:
        base = Path(path).name.lower()
        if base in mod_db_overrides:
            verif_db_updates.append(path)

    g_zip_paths = {p for p, _ in gv["zips"]}
    verif_zip_adds = [p for p, _ in mv["zips"] if p in mod_pack_paths and p not in g_zip_paths]

    # DLC config diff preview
    m_cfgs = {cid: {md["items"][i][0] for i in rl} for cid, rl in md["cfgs"]}
    dlc_swapped = 0
    dlc_system_kept = 0
    for cid, grl in gd["cfgs"]:
        if cid in m_cfgs:
            gs = {gd["items"][i][0] for i in grl}
            ms = m_cfgs[cid]
            if ms - gs:
                dlc_swapped += 1
            elif gs != ms:
                dlc_system_kept += 1

    lang_patches = _detect_language_hash_patches(g_monos, m_monos, mod_hashes)
    direct_databins = _detect_direct_databin_overrides(goc_dir, mod_dir, {p for p, _ in gv["dbs"]})

    warnings = []
    if goc_ver_folder != mod_ver_folder:
        warnings.append(
            f"Thư mục phiên bản khác nhau ({mod_ver_folder} → {goc_ver_folder}). Hãy kiểm tra kỹ trên thiết bị sau khi xuất."
        )
    if verif_db_updates:
        warnings.append(
            f"Có {len(verif_db_updates)} bảng Databin mod (như heroSkin/hero/HeroSound...) được giữ từ bản {mod_ver} và tự động đồng bộ CRC32. "
            f"Các skin/tướng hoàn toàn mới chỉ xuất hiện ở bản {goc_ver} có thể thiếu cấu hình nếu dùng bảng Databin cũ."
        )
    if not extra_dirs and not mod_pack_paths:
        warnings.append("Không phát hiện gói tài nguyên mod chuyển hướng nào trong thư mục mod đã chọn!")

    return {
        "goc_dir": str(goc_dir),
        "mod_dir": str(mod_dir),
        "goc_version": goc_ver,
        "mod_version": mod_ver,
        "version_folder": goc_ver_folder,
        "goc_file_count": goc_file_count,
        "mod_payload_dirs": extra_dirs,
        "mod_payload_files": mod_payload_files,
        "mod_payload_size_mb": round(mod_payload_bytes / (1024 * 1024), 2),
        "mod_packs_count": len(mod_packs),
        "mod_bundle_format": "UnityFS v8 LZMA (0x6c1)" if m_pu["flags"] == "0x6c1" else f"UnityFS v8 ({m_pu['flags']})",
        "goc_bundle_format": f"UnityFS v8 ({g_pu['flags']})",
        "stats": {
            "removed_overlap_packs": removed_overlap_packs,
            "replaced_zero_parents": replaced_zero_parents,
            "emptied_packs": emptied_packs,
            "verif_zip_adds": len(verif_zip_adds),
            "verif_db_updates": len(verif_db_updates),
            "verif_db_list": verif_db_updates,
            "dlc_swapped_cfgs": dlc_swapped,
            "dlc_system_kept_cfgs": dlc_system_kept,
            "dlc_new_cfgs": len(gd["cfgs"]) - len(set(cid for cid, _ in gd["cfgs"]) & set(m_cfgs)),
            "lang_patches": len(lang_patches),
        },
        "direct_databins": direct_databins,
        "warnings": warnings,
    }


# =====================================================================
# Public API 2: Execute Full Port Pipeline
# =====================================================================

ProgressCallback = Callable[[int, str, str, str], None]  # (percent, stage, message, level)


def run_port(
    goc_root: str,
    mod_root: str,
    output_root: str,
    selected_direct_databins: Optional[List[str]] = None,
    export_zip: bool = True,
    export_manifest: bool = True,
    clean_stray_files: bool = True,
    progress_cb: Optional[ProgressCallback] = None,
) -> Dict[str, Any]:
    def emit(pct: int, stage: str, msg: str, level: str = "info") -> None:
        if progress_cb:
            progress_cb(pct, stage, msg, level)

    t0 = time.time()
    goc_dir, ver_folder = find_version_dir(Path(goc_root))
    mod_dir, _ = find_version_dir(Path(mod_root))
    out_base = Path(output_root).resolve()
    out_ver_dir = out_base / "Resources" / ver_folder
    out_ver_dir.mkdir(parents=True, exist_ok=True)

    goc_ver = read_version_txt(goc_dir)
    mod_ver = read_version_txt(mod_dir)
    emit(5, "init", f"Bắt đầu chuyển mod: {mod_ver} → {goc_ver} (Resources/{ver_folder})", "info")

    # ---------------- Stage 1: Round-Trip Self-Test on Clean GOC ----------------
    emit(10, "roundtrip", "Đang chạy kiểm thử khứ hồi (round-trip) trên 3 bundle gốc sạch...", "info")
    gd, g_du, g_dcab, g_dpid = parse_dlc_bundle(goc_dir / "assetbundle/dlcconfig.assetbundle")
    gv, g_vu, g_vcab, g_vpid = parse_verif_bundle(goc_dir / "assetbundle/resourceverificationinfosetall.assetbundle")
    g_monos, g_pu, g_pcab = parse_packer_bundle(goc_dir / "assetbundle/resourcepackerinfosetall.assetbundle")

    # Verify byte-for-byte CAB rebuild on clean GOC
    rt_dcab = rebuild_serialized_file(g_dcab, {g_dpid: serialize_dlc(gd)})
    if rt_dcab != g_dcab:
        raise RuntimeError("Round-trip thất bại trên dlcconfig.assetbundle gốc!")
    rt_vcab = rebuild_serialized_file(g_vcab, {g_vpid: serialize_verif(gv)})
    if rt_vcab != g_vcab:
        raise RuntimeError("Round-trip thất bại trên resourceverificationinfosetall.assetbundle gốc!")
    rt_pcab = rebuild_serialized_file(g_pcab, {m["path_id"]: serialize_packer_mono(m) for m in g_monos.values()})
    if rt_pcab != g_pcab:
        raise RuntimeError("Round-trip thất bại trên resourcepackerinfosetall.assetbundle gốc!")
    emit(18, "roundtrip", "Kiểm thử khứ hồi 3/3 bundle gốc ĐẠT 100% (CAB khớp từng byte).", "success")

    # ---------------- Stage 2: Merge 3 Core AssetBundles ----------------
    emit(22, "merge", "Đang giải mã & đọc 3 bundle chỉ mục từ bản mod...", "info")
    md, _, _, _ = parse_dlc_bundle(mod_dir / "assetbundle/dlcconfig.assetbundle")
    mv, _, _, _ = parse_verif_bundle(mod_dir / "assetbundle/resourceverificationinfosetall.assetbundle")
    m_monos, _, _ = parse_packer_bundle(mod_dir / "assetbundle/resourcepackerinfosetall.assetbundle")

    gm = g_monos["ResourcePackerInfoSetXML"]
    mm = m_monos["ResourcePackerInfoSetXML"]
    goc_pack_paths = {p["path"] for p in gm["packs"]}
    extra_dirs, mod_pack_paths = _detect_mod_payload_dirs(goc_dir, mod_dir, mm["packs"], goc_pack_paths)
    mod_packs = [p for p in mm["packs"] if p["path"] in mod_pack_paths]

    # 2.0 Anti-Desync Guard ("Chống Trận Ảo"): block outdated hero.bytes/rescharactercomponent,
    # row-merge skin/sound MSES Databins onto clean res goc, and drop logic-divergent Action XMLs & ActorInfos!
    import desync_guard

    emit(24, "merge", "Đang chạy bộ lọc Chống Trận Ảo (quét logic Actions XML, ActorInfo & MSES Databin)...", "info")
    dg_res = desync_guard.sanitize_mod_packs_against_desync(
        goc_dir=goc_dir,
        gm_packs=gm["packs"],
        mod_packs=mod_packs,
        read_pack_bytes_fn=lambda kp: (mod_dir / kp).read_bytes() if (mod_dir / kp).is_file() else None,
        selected_hero_ids=None,
        row_merge_databins=True,
    )
    dropped_desync_paths = dg_res["dropped_pack_paths"]
    dropped_desync_hashes = {
        h for p in mod_packs if p["path"] in dropped_desync_paths for h, _ in p["items"]
    }
    merged_databin_raw = dg_res["merged_databin_raw"]
    dg_stats = dg_res["stats"]
    if dropped_desync_paths:
        mod_pack_paths = mod_pack_paths - dropped_desync_paths
        mod_packs = [p for p in mod_packs if p["path"] not in dropped_desync_paths]
        emit(
            26,
            "merge",
            f"Chống Trận Ảo: chặn {len(dg_stats['blocked_gameplay_databins'])} Databin chỉ số cũ ({', '.join(dg_stats['blocked_gameplay_databins'])}), "
            f"trộn MSES {len(dg_stats['row_merged_databins'])} bảng lên nền gốc, loại {dg_stats['dropped_desync_xmls']}/{dg_stats['checked_action_xmls']} XML lệch logic & {dg_stats['dropped_desync_actorinfos']} ActorInfo lệch gameplay.",
            "success",
        )
    mod_hashes = {h for p in mod_packs for h, _ in p["items"]}

    # 2a. Merge dlcconfig
    emit(28, "merge", "Đang hợp nhất dlcconfig.assetbundle...", "info")
    g_path_to_idx = {rp: i for i, (rp, _, _) in enumerate(gd["items"])}
    m_item_set = {rp for rp, _, _ in md["items"]}
    m_cfgs = {cid: [md["items"][i][0] for i in rl] for cid, rl in md["cfgs"]}

    merged_cfgs = []
    dlc_swapped = 0
    dlc_system_kept = 0
    for cid, grl in gd["cfgs"]:
        g_paths = [gd["items"][i][0] for i in grl]
        if cid in m_cfgs:
            m_paths = m_cfgs[cid]
            gs, ms = set(g_paths), set(m_paths)
            if ms - gs:
                new_paths = [p for p in m_paths if p in g_path_to_idx]
                for p in g_paths:
                    if p not in ms and p not in m_item_set:
                        new_paths.append(p)
                merged_cfgs.append((cid, [g_path_to_idx[p] for p in new_paths]))
                dlc_swapped += 1
            else:
                if gs != ms:
                    dlc_system_kept += 1
                merged_cfgs.append((cid, grl))
        else:
            merged_cfgs.append((cid, grl))

    merged_dlc = dict(gd)
    merged_dlc["cfgs"] = merged_cfgs
    dlc_cab_name = next(iter(g_du["files"].keys()))
    new_dlc_bytes = pack_aov_unityfs(
        dlc_cab_name,
        rebuild_serialized_file(g_dcab, {g_dpid: serialize_dlc(merged_dlc)}),
        g_du["unity_ver"],
        g_du["unity_rev"],
    )
    emit(34, "merge", f"Xong dlcconfig: áp dụng {dlc_swapped} config skin mod, giữ nguyên {dlc_system_kept} config hệ thống mới.", "success")

    # 2b. Merge resourcepackerinfosetall
    emit(38, "merge", "Đang hợp nhất resourcepackerinfosetall.assetbundle...", "info")
    m_nonmod_by_path = {
        p["path"]: p for p in mm["packs"]
        if p["path"] not in mod_pack_paths and p["path"] not in dropped_desync_paths
    }

    m_child_to_mod_parents: Dict[str, set] = {}
    for a, b in mm["pairs"]:
        pa, pb = mm["packs"][a]["path"], mm["packs"][b]["path"]
        if pa in mod_pack_paths:
            m_child_to_mod_parents.setdefault(pb, set()).add(pa)
    g_parent_to_children: Dict[str, set] = {}
    for a, b in gm["pairs"]:
        g_parent_to_children.setdefault(gm["packs"][a]["path"], set()).add(gm["packs"][b]["path"])

    replaced_zero_parents = set()
    for p in gm["packs"]:
        path = p["path"]
        if path not in m_nonmod_by_path and not ({h for h, _ in p["items"]} & mod_hashes):
            if any(ch in m_child_to_mod_parents for ch in g_parent_to_children.get(path, set())):
                replaced_zero_parents.add(path)

    removed_overlap_packs = 0
    emptied_packs = 0
    stripped_items = 0
    kept_nonmod_packs = []

    for p in gm["packs"]:
        path = p["path"]
        gh = {h for h, _ in p["items"]}
        is_container = path in ("Databin/Client/", "AssetRefs/") or path.endswith(".pkg.bytes")
        has_restored_desync = bool(gh & dropped_desync_hashes)
        if path in replaced_zero_parents and not is_container and not has_restored_desync:
            continue
        if path not in m_nonmod_by_path:
            if (gh & mod_hashes) and not is_container and not has_restored_desync:
                removed_overlap_packs += 1
                continue
            if gh & mod_hashes:
                new_items = [(h, ext) for (h, ext) in p["items"] if h not in mod_hashes]
                stripped_items += len(p["items"]) - len(new_items)
                if new_items:
                    np = dict(p)
                    np["items"] = new_items
                    kept_nonmod_packs.append(np)
                else:
                    removed_overlap_packs += 1
            else:
                kept_nonmod_packs.append(p)
            continue

        mp = m_nonmod_by_path[path]
        if len(p["items"]) > 0 and len(mp["items"]) == 0 and not is_container and not has_restored_desync:
            np = dict(p)
            np["items"] = []
            kept_nonmod_packs.append(np)
            emptied_packs += 1
            stripped_items += len(p["items"])
        else:
            new_items = [(h, ext) for (h, ext) in p["items"] if h not in mod_hashes]
            stripped_items += len(p["items"]) - len(new_items)
            np = dict(p)
            np["items"] = new_items
            kept_nonmod_packs.append(np)

    merged_packs = mod_packs + kept_nonmod_packs
    path_to_idx = {p["path"]: i for i, p in enumerate(merged_packs)}

    seen_edges = set()
    merged_pairs = []
    mod_edges_added = 0
    for a, b in mm["pairs"]:
        pa, pb = mm["packs"][a]["path"], mm["packs"][b]["path"]
        if pa in mod_pack_paths or pb in mod_pack_paths:
            if pa in path_to_idx and pb in path_to_idx:
                e = (path_to_idx[pa], path_to_idx[pb])
                if e not in seen_edges:
                    seen_edges.add(e)
                    merged_pairs.append(e)
                    mod_edges_added += 1
    goc_edges_kept = 0
    for a, b in gm["pairs"]:
        pa, pb = gm["packs"][a]["path"], gm["packs"][b]["path"]
        if pa in path_to_idx and pb in path_to_idx:
            e = (path_to_idx[pa], path_to_idx[pb])
            if e not in seen_edges:
                seen_edges.add(e)
                merged_pairs.append(e)
                goc_edges_kept += 1

    merged_main = dict(gm)
    merged_main["packs"] = merged_packs
    merged_main["pairs"] = merged_pairs

    lang_patches = _detect_language_hash_patches(g_monos, m_monos, mod_hashes)
    packer_repls = {merged_main["path_id"]: serialize_packer_mono(merged_main)}
    lang_patched_cnt = 0
    for nm, lm_orig in g_monos.items():
        if nm == "ResourcePackerInfoSetXML":
            continue
        lm = dict(lm_orig)
        new_lp = []
        for p in lm["packs"]:
            np = dict(p)
            new_it = []
            for h, ext in p["items"]:
                if h in lang_patches:
                    new_it.append((lang_patches[h], ext))
                    lang_patched_cnt += 1
                else:
                    new_it.append((h, ext))
            np["items"] = new_it
            new_lp.append(np)
        lm["packs"] = new_lp
        packer_repls[lm["path_id"]] = serialize_packer_mono(lm)

    packer_cab_name = next(iter(g_pu["files"].keys()))
    new_packer_bytes = pack_aov_unityfs(
        packer_cab_name,
        rebuild_serialized_file(g_pcab, packer_repls),
        g_pu["unity_ver"],
        g_pu["unity_rev"],
    )
    emit(
        46,
        "merge",
        f"Xong resourcepackerinfosetall: {len(mod_packs)} gói mod, gỡ {removed_overlap_packs} pack trùng + {len(replaced_zero_parents)} bundle cha rỗng, làm rỗng {emptied_packs} pack skin, vá {lang_patched_cnt} hash ngôn ngữ.",
        "success",
    )

    # 2c. Merge resourceverificationinfosetall
    emit(50, "merge", "Đang hợp nhất resourceverificationinfosetall.assetbundle & tính CRC32 Databin...", "info")
    g_zip_paths = {p for p, _ in gv["zips"]}
    mod_zips = [(p, crc) for p, crc in mv["zips"] if p in mod_pack_paths and p not in g_zip_paths]
    merged_zips = list(gv["zips"]) + mod_zips

    mod_db_overrides = _read_mod_databin_overrides(mod_dir, gm["packs"], mod_packs)
    merged_dbs = []
    updated_db_paths = []
    for path, gcrc in gv["dbs"]:
        base = Path(path).name.lower()
        if path in merged_databin_raw:
            merged_dbs.append((path, scrc32(merged_databin_raw[path])))
            updated_db_paths.append(path)
        elif base in mod_db_overrides:
            _mp, _raw, kcrc = mod_db_overrides[base]
            merged_dbs.append((path, kcrc))
            updated_db_paths.append(path)
        else:
            goc_db_fp = goc_dir / path
            if goc_db_fp.is_file():
                actual_gcrc = scrc32(goc_db_fp.read_bytes())
                merged_dbs.append((path, actual_gcrc))
                if actual_gcrc != gcrc:
                    updated_db_paths.append(path)
            else:
                merged_dbs.append((path, gcrc))

    merged_verif = dict(gv)
    merged_verif["zips"] = merged_zips
    merged_verif["dbs"] = merged_dbs
    verif_cab_name = next(iter(g_vu["files"].keys()))
    new_verif_bytes = pack_aov_unityfs(
        verif_cab_name,
        rebuild_serialized_file(g_vcab, {g_vpid: serialize_verif(merged_verif)}),
        g_vu["unity_ver"],
        g_vu["unity_rev"],
    )
    emit(
        56,
        "merge",
        f"Xong resourceverificationinfosetall: thêm {len(mod_zips)} ZIP mod, cập nhật {len(updated_db_paths)} CRC32 Databin.",
        "success",
    )

    # ---------------- Stage 3: Sync Clean Output Folder ----------------
    emit(60, "sync", f"Đang đồng bộ file sang {out_ver_dir}...", "info")
    direct_set = set(selected_direct_databins or [])
    merged_map = {
        "assetbundle/dlcconfig.assetbundle": new_dlc_bytes,
        "assetbundle/resourcepackerinfosetall.assetbundle": new_packer_bytes,
        "assetbundle/resourceverificationinfosetall.assetbundle": new_verif_bytes,
    }
    merged_map.update(merged_databin_raw)

    desired_files: Dict[str, Path] = {}
    for p in goc_dir.rglob("*"):
        if p.is_file():
            rel = p.relative_to(goc_dir).as_posix()
            if rel not in merged_map:
                desired_files[rel] = p

    for rel in direct_set:
        mp = mod_dir / rel
        if mp.is_file():
            desired_files[rel] = mp

    for d in extra_dirs:
        for p in (mod_dir / d).rglob("*"):
            if p.is_file():
                rel = p.relative_to(mod_dir).as_posix()
                if rel not in dropped_desync_paths:
                    desired_files[rel] = p

    all_expected_rels = set(desired_files.keys()) | set(merged_map.keys())

    removed_strays: List[str] = []
    if clean_stray_files and out_ver_dir.exists():
        for p in list(out_ver_dir.rglob("*")):
            if p.is_file():
                rel = p.relative_to(out_ver_dir).as_posix()
                if rel not in all_expected_rels:
                    p.unlink()
                    removed_strays.append(rel)

    copied_cnt = 0
    skipped_cnt = 0
    total_to_sync = len(desired_files)
    for idx, (rel, src) in enumerate(sorted(desired_files.items()), start=1):
        dst = out_ver_dir / rel
        need_copy = True
        if dst.is_file() and dst.stat().st_size == src.stat().st_size:
            if sha256_file(dst) == sha256_file(src):
                need_copy = False
        if need_copy:
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)
            copied_cnt += 1
        else:
            skipped_cnt += 1
        if idx % 1000 == 0 or idx == total_to_sync:
            pct = 60 + int(18 * idx / max(total_to_sync, 1))
            emit(pct, "sync", f"Đã đồng bộ {idx}/{total_to_sync} file...", "info")

    for rel, raw_bytes in merged_map.items():
        dst = out_ver_dir / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_bytes(raw_bytes)
        copied_cnt += 1

    emit(
        80,
        "sync",
        f"Đồng bộ xong: tổng {len(all_expected_rels)} file (ghi mới/cập nhật {copied_cnt}, giữ nguyên khớp {skipped_cnt}, xóa thừa {len(removed_strays)}).",
        "success",
    )

    # ---------------- Stage 4: Post-Build Integrity Audit ----------------
    emit(82, "verify", "Đang chạy kiểm định toàn vẹn trên thư mục xuất...", "info")
    o_monos, o_pu, _ = parse_packer_bundle(out_ver_dir / "assetbundle/resourcepackerinfosetall.assetbundle")
    ov, o_vu, _, _ = parse_verif_bundle(out_ver_dir / "assetbundle/resourceverificationinfosetall.assetbundle")
    od, o_du, _, _ = parse_dlc_bundle(out_ver_dir / "assetbundle/dlcconfig.assetbundle")

    om = o_monos["ResourcePackerInfoSetXML"]
    o_mod_packs = [p for p in om["packs"] if p["path"] in mod_pack_paths]
    o_nonmod_packs = [p for p in om["packs"] if p["path"] not in mod_pack_paths]

    # Check 0 HashCode overlap between mod and non-mod
    o_mod_h = {h for p in o_mod_packs for h, _ in p["items"]}
    o_nonmod_h = {h for p in o_nonmod_packs for h, _ in p["items"]}
    if o_mod_h & o_nonmod_h:
        raise RuntimeError(f"Phát hiện {len(o_mod_h & o_nonmod_h)} xung đột HashCode trong output!")

    # Check 0 missing critical GOC container hashes (prevents battle loading screen hangs!)
    o_all_h = o_mod_h | o_nonmod_h
    missing_critical = []
    for gp in gm["packs"]:
        gpl = gp["path"]
        if gpl in ("Databin/Client/", "AssetRefs/") or gpl.endswith(".pkg.bytes"):
            miss_cnt = sum(1 for h, _ in gp["items"] if h not in o_all_h)
            if miss_cnt:
                missing_critical.append(f"{gpl} ({miss_cnt}/{len(gp['items'])})")
    if missing_critical:
        raise RuntimeError(
            f"Thiếu {len(missing_critical)} gói tài nguyên lõi trong output (gây lỗi load trận): {', '.join(missing_critical[:5])}"
        )

    # Check all mod pack files exist on disk
    missing_mod_files = [p["path"] for p in o_mod_packs if not (out_ver_dir / p["path"]).is_file()]
    if missing_mod_files:
        raise RuntimeError(f"Thiếu {len(missing_mod_files)} file mod trên đĩa (ví dụ: {missing_mod_files[0]})!")

    # Check all edges in bounds
    n_p = len(om["packs"])
    for a, b in om["pairs"]:
        if not (0 <= a < n_p and 0 <= b < n_p):
            raise RuntimeError("Chỉ số parent-child vượt quá phạm vi!")

    # Check 100% AllDatabinVerificationInfo signed CRC32 against actual loaded bytes
    o_mod_dbs = _read_mod_databin_overrides(out_ver_dir, gm["packs"], o_mod_packs)
    for path, exp_crc in ov["dbs"]:
        base = Path(path).name.lower()
        actual_crc = o_mod_dbs[base][2] if base in o_mod_dbs else scrc32((out_ver_dir / path).read_bytes())
        if actual_crc != exp_crc:
            raise RuntimeError(f"Lệch CRC32 Databin tại {path}: actual={actual_crc} vs expected={exp_crc}")

    # Check DLC index bounds
    n_dlc_items = len(od["items"])
    for _cid, rl in od["cfgs"]:
        for idx in rl:
            if not (0 <= idx < n_dlc_items):
                raise RuntimeError("Chỉ số DLC vượt quá phạm vi!")

    audit_summary = {
        "total_files": len(all_expected_rels),
        "mod_packs": len(o_mod_packs),
        "nonmod_packs": len(o_nonmod_packs),
        "hash_collisions": 0,
        "edges": len(om["pairs"]),
        "verif_databins_ok": len(ov["dbs"]),
        "verif_zips": len(ov["zips"]),
        "dlc_items": len(od["items"]),
        "dlc_cfgs": len(od["cfgs"]),
        "blocks_pos": {
            "dlcconfig": o_du["blocks_pos"],
            "resourcepackerinfosetall": o_pu["blocks_pos"],
            "resourceverificationinfosetall": o_vu["blocks_pos"],
        },
        "desync_guard": dg_stats,
        "removed_strays": removed_strays,
    }
    emit(
        88,
        "verify",
        f"Kiểm định ĐẠT 100%: 0 xung đột HashCode, {len(ov['dbs'])}/{len(ov['dbs'])} CRC32 Databin khớp, {len(om['pairs'])} liên kết hợp lệ.",
        "success",
    )

    # ---------------- Stage 5: Optional Resources.zip & manifest.json ----------------
    zip_info = None
    if export_zip:
        emit(90, "package", "Đang đóng gói Resources.zip...", "info")
        zip_path = out_base / "Resources.zip"
        zip_tmp = out_base / "Resources.zip.tmp"
        # Zip ONLY out_ver_dir (`Resources/<ver_folder>/...`) so stray sibling dirs in Resources/ are never bundled!
        all_files = sorted(p for p in out_ver_dir.rglob("*") if p.is_file())
        with zipfile.ZipFile(zip_tmp, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=1) as zf:
            for p in all_files:
                zf.write(p, p.relative_to(out_ver_dir.parent).as_posix())
        with zipfile.ZipFile(zip_tmp, "r") as zf:
            bad = zf.testzip()
            if bad is not None:
                raise RuntimeError(f"Lỗi kiểm tra ZIP tại entry: {bad}")
            n_zip = len(zf.namelist())
        zip_tmp.replace(zip_path)
        zip_info = {"path": str(zip_path), "bytes": zip_path.stat().st_size, "entries": n_zip}
        emit(
            97,
            "package",
            f"Đã xuất Resources.zip ({round(zip_info['bytes'] / (1024 * 1024), 2)} MB, {n_zip} file, testzip OK).",
            "success",
        )

    manifest_path = None
    if export_manifest:
        mp = out_base / "manifest.json"
        modified_rels = sorted(direct_set | set(merged_map.keys()))
        manifest_data = {
            "target_version": goc_ver,
            "source_mod_version": mod_ver,
            "version_folder": ver_folder,
            "total_files_in_output": len(all_expected_rels),
            "mod_payload_dirs": extra_dirs,
            "audit": audit_summary,
            "modified_files": [
                {
                    "path": rel,
                    "goc_sha256": sha256_file(goc_dir / rel) if (goc_dir / rel).is_file() else None,
                    "mod_sha256": sha256_file(mod_dir / rel) if (mod_dir / rel).is_file() else None,
                    "output_sha256": sha256_file(out_ver_dir / rel),
                    "output_bytes": (out_ver_dir / rel).stat().st_size,
                }
                for rel in modified_rels
            ],
            "zip": zip_info,
            "restore_note": f"Khôi phục bằng cách chép lại bản gốc sạch {goc_ver}.",
        }
        mp.write_text(json.dumps(manifest_data, indent=2, ensure_ascii=False), encoding="utf-8")
        manifest_path = str(mp)

    elapsed = round(time.time() - t0, 1)
    emit(100, "done", f"Hoàn tất toàn bộ quy trình trong {elapsed}s!", "success")

    return {
        "ok": True,
        "elapsed_sec": elapsed,
        "output_dir": str(out_base),
        "output_version_dir": str(out_ver_dir),
        "goc_version": goc_ver,
        "mod_version": mod_ver,
        "audit": audit_summary,
        "zip": zip_info,
        "manifest": manifest_path,
    }
