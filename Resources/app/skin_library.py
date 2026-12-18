"""
Skin Library Manager — Pure Python stdlib, zero external deps.

Aggregates modded hero/skin packages from multiple `res mod` folders or `.zip` files
(especially inside `d:\\mod\\source\\`) into a persistent library (`d:\\mod\\SkinLibrary\\`):
  - Uses fast Git-style `ZIP_STORED` packfiles (`packs/<source_id>.zip`) so importing
    3,600+ mod files takes ~2 seconds on Windows NTFS instead of minutes.
  - Auto-detects exact target->donor skin pairs (~99.6% accuracy via dlcconfig) so the UI
    can display Vietnamese skin names & thumbnails.
  - Deduplicates identical `(hero_id, skin_signature)` across sources, ALWAYS keeping
    the NEWEST source (ranked by parsed game version in `version.txt`, build number, then mtime).
  - Preserves distinct skin variants for the same hero from different sources so the user
    accumulates as many unique skins as possible.
  - Builds clean projects (`output/DU_AN1`, `DU_AN2`, ...) from selected library entries
    on top of clean `res goc` with 0 HashCode collisions and 100% Databin CRC32 sync.
"""

from __future__ import annotations

import hashlib
import io
import json
import re
import shutil
import tempfile
import time
import zipfile
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple, Union

import core
import custom_builder
import desync_guard
import hero_tools
import mses_databin
import zstd_codec

LIBRARY_INDEX_FILE = "library.json"
PACKS_DIR_NAME = "packs"


def _parse_version_sort_key(ver_str: str, mtime: float) -> List[Any]:
    """
    Convert AoV version string like '1.64.1.15|1823833' + mtime into a JSON-serializable
    lexicographically comparable sort key: [major, minor, patch, rev, build, int_mtime].
    Higher key == newer source.
    """
    ver_part = ver_str.split("|")[0].strip() if ver_str else ""
    build_part = ver_str.split("|")[1].strip() if ("|" in (ver_str or "")) else ""

    nums = [int(x) for x in re.findall(r"\d+", ver_part)][:4]
    while len(nums) < 4:
        nums.append(0)

    b_match = re.search(r"\d+", build_part)
    build_num = int(b_match.group(0)) if b_match else 0

    return [nums[0], nums[1], nums[2], nums[3], build_num, int(mtime)]


def _folder_mtime(mod_dir: Path, raw_path: Path) -> float:
    candidates = [
        mod_dir / "version.txt",
        mod_dir / "assetbundle/resourcepackerinfosetall.assetbundle",
        mod_dir / "assetbundle/dlcconfig.assetbundle",
        mod_dir,
        raw_path,
    ]
    best = 0.0
    for p in candidates:
        try:
            if p.exists():
                best = max(best, p.stat().st_mtime)
        except OSError:
            pass
    return best or time.time()


def _load_library_raw(lib_dir: Path) -> Dict[str, Any]:
    idx = lib_dir / LIBRARY_INDEX_FILE
    if idx.is_file():
        try:
            data = json.loads(idx.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                data.setdefault("sources", [])
                data.setdefault("entries", [])
                data.setdefault("superseded_count", 0)
                return data
        except Exception:
            pass
    return {
        "schema_version": 2,
        "updated_at": "",
        "sources": [],
        "entries": [],
        "superseded_count": 0,
    }


def _save_library_raw(lib_dir: Path, data: Dict[str, Any]) -> None:
    lib_dir.mkdir(parents=True, exist_ok=True)
    data["updated_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
    idx = lib_dir / LIBRARY_INDEX_FILE
    tmp = lib_dir / (LIBRARY_INDEX_FILE + ".tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
    tmp.replace(idx)


def _gc_unused_packs(lib_dir: Path, data: Dict[str, Any]) -> int:
    """Remove packfile ZIPs no longer referenced by any source."""
    used_sids = {s["source_id"] for s in data.get("sources", []) if s.get("source_id")}
    packs_dir = lib_dir / PACKS_DIR_NAME
    removed = 0
    if packs_dir.is_dir():
        for fp in packs_dir.iterdir():
            if fp.is_file() and fp.suffix.lower() == ".zip" and fp.stem not in used_sids:
                try:
                    fp.unlink()
                    removed += 1
                except OSError:
                    pass
    return removed


def _build_show_to_skin_index(gd: Dict[str, Any]) -> Tuple[Dict[int, Set[str]], Dict[str, Set[int]]]:
    g_cfgs: Dict[int, Set[str]] = {cid: {gd["items"][i][0] for i in rl} for cid, rl in gd["cfgs"]}
    show_to_skin: Dict[str, Set[int]] = {}
    for cid, ps in g_cfgs.items():
        if 10000 <= cid <= 99999:
            for p in ps:
                pl = p.lower()
                if "/show/skin/" in pl or "/show/bg/" in pl:
                    show_to_skin.setdefault(p, set()).add(cid)
    return g_cfgs, show_to_skin


def _detect_hero_skin_pairs(
    hero_id: int,
    g_cfgs: Dict[int, Set[str]],
    m_cfgs: Dict[int, Set[str]],
    show_to_skin: Dict[str, Set[int]],
) -> List[Dict[str, Any]]:
    """Detect exact target_skin_id -> donor_skin_id pairs for a hero in a res mod."""
    lo, hi = hero_id * 100, hero_id * 100 + 99
    pairs: List[Dict[str, Any]] = []
    for cid in sorted(g_cfgs.keys()):
        if not (lo <= cid <= hi) or cid not in m_cfgs:
            continue
        added = [
            p
            for p in (m_cfgs[cid] - g_cfgs[cid])
            if ("/show/skin/" in p.lower() or "/show/bg/" in p.lower())
        ]
        if not added:
            continue
        scores: Dict[int, int] = {}
        for p in added:
            for cand in show_to_skin.get(p, ()):
                if cand // 100 == hero_id and cand != cid:
                    scores[cand] = scores.get(cand, 0) + 1
        best = max(scores, key=lambda k: (scores[k], k)) if scores else None
        pairs.append(
            {
                "target_skin_id": cid,
                "target_slot": cid - lo,
                "donor_skin_id": best,
                "donor_slot": (best - lo) if best is not None else None,
            }
        )
    return pairs


def _deduplicate_entries(entries: List[Dict[str, Any]]) -> Tuple[List[Dict[str, Any]], int]:
    """
    Deduplicate entries by `(hero_id, skin_signature)`:
      - Keep ONLY the newest entry (highest `source_sort_key`).
      - Preserve different `skin_signature` variants of the same hero!
      - Annotate `is_newest_for_hero` and `variant_count` per hero.
    """
    best_by_key: Dict[Tuple[int, str], Dict[str, Any]] = {}
    superseded = 0

    for ent in entries:
        key = (int(ent["hero_id"]), str(ent["skin_signature"]))
        cur = best_by_key.get(key)
        if cur is None:
            best_by_key[key] = ent
        else:
            superseded += 1
            if list(ent.get("source_sort_key", [])) > list(cur.get("source_sort_key", [])):
                best_by_key[key] = ent

    kept = list(best_by_key.values())

    by_hero: Dict[int, List[Dict[str, Any]]] = {}
    for ent in kept:
        by_hero.setdefault(int(ent["hero_id"]), []).append(ent)

    for hid, group in by_hero.items():
        group.sort(key=lambda e: (list(e.get("source_sort_key", [])), e.get("entry_id", "")), reverse=True)
        for idx, ent in enumerate(group):
            ent["is_newest_for_hero"] = idx == 0
            ent["variant_count"] = len(group)

    kept.sort(key=lambda e: (int(e["hero_id"]), not e["is_newest_for_hero"], e.get("entry_id", "")))
    return kept, superseded


def _load_goc_context(goc_root: str) -> Dict[str, Any]:
    goc_dir, ver_folder = core.find_version_dir(Path(goc_root))
    goc_ver = core.read_version_txt(goc_dir)
    g_monos, g_pu, g_pcab = core.parse_packer_bundle(goc_dir / "assetbundle/resourcepackerinfosetall.assetbundle")
    gd, g_du, g_dcab, g_dpid = core.parse_dlc_bundle(goc_dir / "assetbundle/dlcconfig.assetbundle")
    gv, g_vu, g_vcab, g_vpid = core.parse_verif_bundle(goc_dir / "assetbundle/resourceverificationinfosetall.assetbundle")
    gm = g_monos["ResourcePackerInfoSetXML"]

    actions_dir = goc_dir / "Ages/Prefab_Characters/Prefab_Hero"
    codenames: Dict[int, str] = {}
    for p in actions_dir.glob("Actor_*_Actions.pkg.bytes"):
        m = re.match(r"Actor_(\d+)_Actions\.pkg\.bytes$", p.name)
        if not m:
            continue
        hid = int(m.group(1))
        try:
            with zipfile.ZipFile(p) as zf:
                nl = zf.namelist()
                if nl and "/" in nl[0]:
                    codenames[hid] = nl[0].split("/", 1)[0]
        except Exception:
            pass

    g_cfgs, show_to_skin = _build_show_to_skin_index(gd)
    g_parent_to_children: Dict[str, Set[str]] = {}
    g_child_to_parents: Dict[str, Set[str]] = {}
    for a, b in gm["pairs"]:
        pa, pb = gm["packs"][a]["path"], gm["packs"][b]["path"]
        g_parent_to_children.setdefault(pa, set()).add(pb)
        g_child_to_parents.setdefault(pb, set()).add(pa)

    g_pack_by_path = {p["path"]: p for p in gm["packs"]}

    return {
        "goc_dir": goc_dir,
        "ver_folder": ver_folder,
        "goc_ver": goc_ver,
        "g_monos": g_monos,
        "gm": gm,
        "g_pu": g_pu,
        "g_pcab": g_pcab,
        "gd": gd,
        "g_du": g_du,
        "g_dcab": g_dcab,
        "g_dpid": g_dpid,
        "gv": gv,
        "g_vu": g_vu,
        "g_vcab": g_vcab,
        "g_vpid": g_vpid,
        "goc_pack_paths": set(g_pack_by_path.keys()),
        "g_pack_by_path": g_pack_by_path,
        "g_path_to_dlc_idx": {rp: i for i, (rp, _, _) in enumerate(gd["items"])},
        "g_cfgs": g_cfgs,
        "show_to_skin": show_to_skin,
        "g_parent_to_children": g_parent_to_children,
        "g_child_to_parents": g_child_to_parents,
        "g_zip_paths": {p for p, _ in gv["zips"]},
        "g_db_paths": {p for p, _ in gv["dbs"]},
        "codenames": codenames,
    }


def _import_single_mod_into_data(
    ctx: Dict[str, Any],
    lib_dir: Path,
    data: Dict[str, Any],
    mod_root_path: Path,
    source_name: str,
    origin_label: str,
    override_mtime: Optional[float] = None,
) -> Dict[str, Any]:
    """Parse one KPM-style res mod folder, pack its blobs into packs/<source_id>.zip, and add to `data`."""
    packs_dir = lib_dir / PACKS_DIR_NAME
    packs_dir.mkdir(parents=True, exist_ok=True)

    mod_dir, _ = core.find_version_dir(mod_root_path)
    mod_ver = core.read_version_txt(mod_dir)
    mtime = override_mtime if override_mtime is not None else _folder_mtime(mod_dir, mod_root_path)
    sort_key = _parse_version_sort_key(mod_ver, mtime)

    m_monos, _, _ = core.parse_packer_bundle(mod_dir / "assetbundle/resourcepackerinfosetall.assetbundle")
    md, _, _, _ = core.parse_dlc_bundle(mod_dir / "assetbundle/dlcconfig.assetbundle")
    mv, _, _, _ = core.parse_verif_bundle(mod_dir / "assetbundle/resourceverificationinfosetall.assetbundle")
    mm = m_monos["ResourcePackerInfoSetXML"]

    goc_dir = ctx["goc_dir"]
    gm = ctx["gm"]
    _extra, mod_pack_paths = core._detect_mod_payload_dirs(goc_dir, mod_dir, mm["packs"], ctx["goc_pack_paths"])
    if not mod_pack_paths:
        raise ValueError(f"Không tìm thấy gói mod KPM nào trong: {source_name}")

    cls = custom_builder._classify_mod_packs(goc_dir, mod_dir, gm, mm, mod_pack_paths)
    m_packs_ordered = [p for p in mm["packs"] if p["path"] in mod_pack_paths]
    m_packs_by_path = {p["path"]: p for p in m_packs_ordered}
    m_nonmod_by_path = {p["path"]: p for p in mm["packs"] if p["path"] not in mod_pack_paths}
    m_verif_zips = {zp: crc for zp, crc in mv["zips"] if zp in mod_pack_paths and zp not in ctx["g_zip_paths"]}

    m_item_set = {rp for rp, _, _ in md["items"]}
    m_cfgs_list = {cid: [md["items"][i][0] for i in rl] for cid, rl in md["cfgs"]}
    m_cfgs_set = {cid: set(ps) for cid, ps in m_cfgs_list.items()}

    source_id = hashlib.sha1(f"{source_name}|{origin_label}".encode("utf-8")).hexdigest()[:10]
    pack_zip_path = packs_dir / f"{source_id}.zip"
    pack_zip_tmp = packs_dir / f"{source_id}.zip.tmp"

    # Remove old entries/source with exact same source_id (clean re-import)
    data["sources"] = [s for s in data["sources"] if s.get("source_id") != source_id]
    data["entries"] = [e for e in data["entries"] if e.get("source_id") != source_id]

    # Pre-index pairs & emptied skins in O(N) once!
    pairs_by_pack: Dict[str, List[List[str]]] = {}
    for a, b in mm["pairs"]:
        pa, pb = mm["packs"][a]["path"], mm["packs"][b]["path"]
        if pa in mod_pack_paths or pb in mod_pack_paths:
            pair = [pa, pb]
            if pa in mod_pack_paths:
                pairs_by_pack.setdefault(pa, []).append(pair)
            if pb in mod_pack_paths and pb != pa:
                pairs_by_pack.setdefault(pb, []).append(pair)

    emptied_by_hero: Dict[int, List[str]] = {}
    for p in gm["packs"]:
        path = p["path"]
        if path in m_nonmod_by_path and len(p["items"]) > 0 and len(m_nonmod_by_path[path]["items"]) == 0:
            hid = custom_builder._hero_id_from_path(path)
            if hid:
                emptied_by_hero.setdefault(hid, []).append(path)

    # Stream ALL unique mod blobs + direct databins into ONE fast ZIP_STORED packfile!
    written_blobs: Set[str] = set()
    file_meta_cache: Dict[Path, Tuple[str, int]] = {}

    with zipfile.ZipFile(pack_zip_tmp, "w", compression=zipfile.ZIP_STORED) as pzf:
        def pack_file(src_fp: Path) -> Tuple[Optional[str], int]:
            if not src_fp.is_file():
                return None, 0
            cached = file_meta_cache.get(src_fp)
            if cached is not None:
                return cached
            raw = src_fp.read_bytes()
            sha = hashlib.sha256(raw).hexdigest()
            sz = len(raw)
            if sha not in written_blobs:
                pzf.writestr(sha, raw)
                written_blobs.add(sha)
            file_meta_cache[src_fp] = (sha, sz)
            return sha, sz

        def serialize_pack(p: Dict[str, Any]) -> Dict[str, Any]:
            sha, sz = pack_file(mod_dir / p["path"])
            return {
                "path": p["path"],
                "pkgType": int(p["pkgType"]),
                "crcXor": int(p["crcXor"]),
                "tag": p["tag"],
                "flags": int(p["flags"]),
                "items": [[int(h), ext] for (h, ext) in p["items"]],
                "blob_sha256": sha,
                "pack_source_id": source_id,
                "size_bytes": sz,
            }

        def find_zero_parents(pack_set: Set[str], pair_list: List[List[str]]) -> List[str]:
            p_hashes = {h for kp in pack_set if kp in m_packs_by_path for h, _ in m_packs_by_path[kp]["items"]}
            children = {pb for pa, pb in pair_list if pa in pack_set}
            cand_parents: Set[str] = set()
            for ch in children:
                cand_parents |= ctx["g_child_to_parents"].get(ch, set())
            res = []
            for gp in sorted(cand_parents):
                if gp not in m_nonmod_by_path:
                    gpack = ctx["g_pack_by_path"].get(gp)
                    if gpack and not ({h for h, _ in gpack["items"]} & p_hashes):
                        res.append(gp)
            return res

        # Shared packs for this source
        shared_db_set = cls["shared_databin"]
        shared_ui_set = cls["shared_ui_lang"]
        shared_oth_set = cls["shared_other"]
        shared_all_set = shared_db_set | shared_ui_set | shared_oth_set

        shared_db_ser = [serialize_pack(p) for p in m_packs_ordered if p["path"] in shared_db_set]
        shared_ui_ser = [serialize_pack(p) for p in m_packs_ordered if p["path"] in shared_ui_set]
        shared_oth_ser = [serialize_pack(p) for p in m_packs_ordered if p["path"] in shared_oth_set]

        shared_pairs_dedup: List[List[str]] = []
        seen_sp: Set[Tuple[str, str]] = set()
        for kp in shared_all_set:
            for pair in pairs_by_pack.get(kp, ()):
                t = (pair[0], pair[1])
                if t not in seen_sp:
                    seen_sp.add(t)
                    shared_pairs_dedup.append(pair)
        shared_verif = {zp: crc for zp, crc in m_verif_zips.items() if zp in shared_all_set}
        shared_zero_parents = find_zero_parents(shared_all_set, shared_pairs_dedup)

        shared_hashes = {h for kp in shared_all_set if kp in m_packs_by_path for h, _ in m_packs_by_path[kp]["items"]}
        lang_patches_map = core._detect_language_hash_patches(ctx["g_monos"], m_monos, shared_hashes)
        lang_patches_list = [[int(old_h), int(new_h)] for old_h, new_h in lang_patches_map.items()]

        direct_dbs_ser = []
        for item in core._detect_direct_databin_overrides(goc_dir, mod_dir, ctx["g_db_paths"]):
            sha, sz = pack_file(mod_dir / item["path"])
            if sha:
                direct_dbs_ser.append(
                    {"path": item["path"], "blob_sha256": sha, "pack_source_id": source_id, "size_bytes": sz}
                )

        # Group ordered mod packs by hero_id in O(N) once!
        pack_to_hid: Dict[str, int] = {}
        for hid, plist in cls["hero_packs"].items():
            for kp in plist:
                pack_to_hid[kp] = hid
        ordered_packs_by_hero: Dict[int, List[Dict[str, Any]]] = {}
        for p in m_packs_ordered:
            hid = pack_to_hid.get(p["path"])
            if hid is not None:
                ordered_packs_by_hero.setdefault(hid, []).append(p)

        dlc_mod_hids: Set[int] = set()
        for cid, ms in m_cfgs_set.items():
            if 10000 <= cid <= 99999 and cid in ctx["g_cfgs"] and (ms - ctx["g_cfgs"][cid]):
                dlc_mod_hids.add(cid // 100)
        all_hids = sorted(set(ordered_packs_by_hero.keys()) | dlc_mod_hids)

        new_entries = []
        for hid in all_hids:
            h_packs_raw = ordered_packs_by_hero.get(hid, [])
            h_pack_paths = {p["path"] for p in h_packs_raw}
            h_packs_ser = [serialize_pack(p) for p in h_packs_raw]

            h_pairs: List[List[str]] = []
            seen_hp: Set[Tuple[str, str]] = set()
            for kp in h_pack_paths:
                for pair in pairs_by_pack.get(kp, ()):
                    t = (pair[0], pair[1])
                    if t not in seen_hp:
                        seen_hp.add(t)
                        h_pairs.append(pair)

            h_verif = {zp: crc for zp, crc in m_verif_zips.items() if zp in h_pack_paths}
            h_emptied = emptied_by_hero.get(hid, [])
            h_zero_parents = find_zero_parents(h_pack_paths, h_pairs)

            h_dlc_overrides: Dict[str, List[str]] = {}
            lo, hi = hid * 100, hid * 100 + 99
            for cid in range(lo, hi + 1):
                if cid in ctx["g_cfgs"] and cid in m_cfgs_set:
                    gs, ms = ctx["g_cfgs"][cid], m_cfgs_set[cid]
                    if ms - gs:
                        m_paths = m_cfgs_list[cid]
                        new_paths = [p for p in m_paths if p in ctx["g_path_to_dlc_idx"]]
                        for p in ctx["g_cfgs"][cid]:
                            if p not in ms and p not in m_item_set and p in ctx["g_path_to_dlc_idx"]:
                                new_paths.append(p)
                        h_dlc_overrides[str(cid)] = new_paths

            skin_pairs = _detect_hero_skin_pairs(hid, ctx["g_cfgs"], m_cfgs_set, ctx["show_to_skin"])
            if skin_pairs:
                sig = ",".join(
                    f"{sp['target_skin_id']}>{sp['donor_skin_id'] if sp['donor_skin_id'] is not None else 'custom'}"
                    for sp in skin_pairs
                )
            else:
                h_hashes = {h for p in h_packs_raw for h, _ in p["items"]}
                pack_sig_src = "|".join(sorted(str(h) for h in h_hashes))
                sig = "packs:" + hashlib.sha1(pack_sig_src.encode("utf-8")).hexdigest()[:12]

            total_bytes = sum(p["size_bytes"] for p in h_packs_ser)
            cname = ctx["codenames"].get(hid, f"{hid}_Hero")
            disp, slug = hero_tools._hero_display(hid, cname)
            entry_id = f"{hid}_{source_id}_{hashlib.sha1(sig.encode('utf-8')).hexdigest()[:6]}"

            new_entries.append(
                {
                    "entry_id": entry_id,
                    "hero_id": hid,
                    "name": disp,
                    "slug": slug,
                    "codename": cname,
                    "source_id": source_id,
                    "source_name": source_name,
                    "source_version": mod_ver,
                    "source_mtime": int(mtime),
                    "source_mtime_str": time.strftime("%Y-%m-%d %H:%M", time.localtime(mtime)),
                    "source_sort_key": sort_key,
                    "skin_signature": sig,
                    "skin_pairs": skin_pairs,
                    "pack_count": len(h_packs_ser),
                    "size_bytes": total_bytes,
                    "size_mb": round(total_bytes / (1024 * 1024), 2),
                    "packs": h_packs_ser,
                    "pairs": h_pairs,
                    "verif_zips": h_verif,
                    "dlc_overrides": h_dlc_overrides,
                    "emptied_skin_paths": h_emptied,
                    "removed_zero_parents": h_zero_parents,
                }
            )

    pack_zip_tmp.replace(pack_zip_path)

    source_rec = {
        "source_id": source_id,
        "name": source_name,
        "origin": origin_label,
        "version": mod_ver,
        "mtime": int(mtime),
        "mtime_str": time.strftime("%Y-%m-%d %H:%M", time.localtime(mtime)),
        "sort_key": sort_key,
        "imported_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "hero_count": len(new_entries),
        "shared_databin_packs": shared_db_ser,
        "shared_ui_lang_packs": shared_ui_ser,
        "shared_other_packs": shared_oth_ser,
        "shared_pairs": shared_pairs_dedup,
        "shared_verif_zips": shared_verif,
        "shared_removed_zero_parents": shared_zero_parents,
        "lang_patches": lang_patches_list,
        "direct_databins": direct_dbs_ser,
    }

    data["sources"].append(source_rec)
    data["sources"].sort(key=lambda s: list(s.get("sort_key", [])), reverse=True)
    data["entries"].extend(new_entries)

    return {
        "source_id": source_id,
        "name": source_name,
        "version": mod_ver,
        "heroes_found": len(new_entries),
    }


def get_library_summary(library_dir: str) -> Dict[str, Any]:
    """Return lightweight UI-ready summary of the Skin Library (without heavy pack item lists)."""
    lib_dir = Path(library_dir).resolve()
    data = _load_library_raw(lib_dir)

    sources_ui = [
        {
            "source_id": s["source_id"],
            "name": s["name"],
            "origin": s.get("origin", ""),
            "version": s.get("version", ""),
            "mtime_str": s.get("mtime_str", ""),
            "imported_at": s.get("imported_at", ""),
            "hero_count": s.get("hero_count", 0),
            "databin_packs": len(s.get("shared_databin_packs", [])),
            "ui_lang_packs": len(s.get("shared_ui_lang_packs", [])),
            "direct_databins": len(s.get("direct_databins", [])),
        }
        for s in data.get("sources", [])
    ]

    entries_ui = [
        {
            "entry_id": e["entry_id"],
            "hero_id": e["hero_id"],
            "name": e["name"],
            "slug": e["slug"],
            "codename": e["codename"],
            "source_id": e["source_id"],
            "source_name": e["source_name"],
            "source_version": e.get("source_version", ""),
            "source_mtime_str": e.get("source_mtime_str", ""),
            "skin_signature": e["skin_signature"],
            "skin_pairs": e.get("skin_pairs", []),
            "pack_count": e.get("pack_count", 0),
            "size_mb": e.get("size_mb", 0),
            "is_newest_for_hero": e.get("is_newest_for_hero", True),
            "variant_count": e.get("variant_count", 1),
        }
        for e in data.get("entries", [])
    ]

    unique_heroes = len({e["hero_id"] for e in entries_ui})
    total_mb = round(sum(e.get("size_bytes", 0) for e in data.get("entries", [])) / (1024 * 1024), 2)

    return {
        "library_dir": str(lib_dir),
        "updated_at": data.get("updated_at", ""),
        "sources": sources_ui,
        "entries": entries_ui,
        "stats": {
            "source_count": len(sources_ui),
            "entry_count": len(entries_ui),
            "unique_heroes": unique_heroes,
            "superseded_duplicates": data.get("superseded_count", 0),
            "total_mb": total_mb,
        },
    }


def import_mod_source(
    goc_root: str,
    library_dir: str,
    mod_root: str,
    source_name: Optional[str] = None,
) -> Dict[str, Any]:
    """Import a single res mod folder (or .zip archive) into the Skin Library and deduplicate newest-first."""
    lib_dir = Path(library_dir).resolve()
    src_path = Path(mod_root).resolve()
    if not src_path.exists():
        raise FileNotFoundError(f"Không tìm thấy nguồn mod: {src_path}")

    ctx = _load_goc_context(goc_root)
    data = _load_library_raw(lib_dir)
    label = (source_name or (src_path.stem if src_path.is_file() else src_path.name)).strip()

    if src_path.is_file() and src_path.suffix.lower() == ".zip":
        zip_mtime = src_path.stat().st_mtime
        with tempfile.TemporaryDirectory(prefix="aov_src_zip_") as tmpd:
            with zipfile.ZipFile(src_path, "r") as zf:
                zf.extractall(tmpd)
            res = _import_single_mod_into_data(
                ctx, lib_dir, data, Path(tmpd), label, str(src_path), override_mtime=zip_mtime
            )
    else:
        res = _import_single_mod_into_data(ctx, lib_dir, data, src_path, label, str(src_path))

    before = len(data["entries"])
    deduped, sup = _deduplicate_entries(data["entries"])
    data["entries"] = deduped
    data["superseded_count"] = data.get("superseded_count", 0) + sup
    _save_library_raw(lib_dir, data)
    _gc_unused_packs(lib_dir, data)

    return {
        "ok": True,
        "imported": res,
        "duplicates_merged": before - len(deduped),
        "library": get_library_summary(str(lib_dir)),
    }


def sync_from_source_dir(
    goc_root: str,
    library_dir: str,
    source_dir: str,
    also_include_mod_root: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Scan ALL `res mod` subfolders and `.zip` archives inside `source_dir` (e.g. `d:\\mod\\source\\`),
    optionally also including `also_include_mod_root` (e.g. `d:\\mod\\res mod`),
    aggregate every unique skin into the Skin Library, and deduplicate keeping ONLY the NEWEST!
    """
    lib_dir = Path(library_dir).resolve()
    src_root = Path(source_dir).resolve()
    src_root.mkdir(parents=True, exist_ok=True)

    candidates: List[Tuple[str, Path]] = []

    try:
        core.find_version_dir(src_root)
        if (src_root / "Resources").is_dir() or (src_root / "assetbundle/resourcepackerinfosetall.assetbundle").is_file():
            candidates.append((src_root.name, src_root))
    except FileNotFoundError:
        pass

    if not candidates:
        for child in sorted(src_root.iterdir(), key=lambda p: p.name.lower()):
            if child.name.startswith(".") or child.name == "__MACOSX":
                continue
            if child.is_dir():
                candidates.append((child.name, child))
            elif child.is_file() and child.suffix.lower() == ".zip":
                candidates.append((child.stem, child))

    if also_include_mod_root and Path(also_include_mod_root).exists():
        mr = Path(also_include_mod_root).resolve()
        if all(c[1].resolve() != mr for c in candidates):
            candidates.append((mr.name, mr))

    if not candidates:
        return {
            "ok": True,
            "imported_sources": [],
            "skipped": [],
            "duplicates_merged": 0,
            "message": f"Thư mục '{src_root}' chưa có thư mục/file .zip res mod nào.",
            "library": get_library_summary(str(lib_dir)),
        }

    ctx = _load_goc_context(goc_root)
    data = _load_library_raw(lib_dir)

    imported_sources = []
    skipped = []
    for label, path in candidates:
        try:
            if path.is_file() and path.suffix.lower() == ".zip":
                zip_mtime = path.stat().st_mtime
                with tempfile.TemporaryDirectory(prefix="aov_src_zip_") as tmpd:
                    with zipfile.ZipFile(path, "r") as zf:
                        zf.extractall(tmpd)
                    r = _import_single_mod_into_data(
                        ctx, lib_dir, data, Path(tmpd), label, str(path), override_mtime=zip_mtime
                    )
            else:
                r = _import_single_mod_into_data(ctx, lib_dir, data, path, label, str(path))
            imported_sources.append(r)
        except Exception as e:
            skipped.append({"name": label, "path": str(path), "reason": str(e)})

    before = len(data["entries"])
    deduped, sup = _deduplicate_entries(data["entries"])
    data["entries"] = deduped
    data["superseded_count"] = sup
    _save_library_raw(lib_dir, data)
    _gc_unused_packs(lib_dir, data)

    return {
        "ok": True,
        "imported_sources": imported_sources,
        "skipped": skipped,
        "duplicates_merged": before - len(deduped),
        "library": get_library_summary(str(lib_dir)),
    }


def delete_source(library_dir: str, source_id: str) -> Dict[str, Any]:
    """Remove a source and all its entries from the Skin Library, then remove its packfile."""
    lib_dir = Path(library_dir).resolve()
    data = _load_library_raw(lib_dir)
    data["sources"] = [s for s in data.get("sources", []) if s.get("source_id") != source_id]
    data["entries"] = [e for e in data.get("entries", []) if e.get("source_id") != source_id]
    deduped, _ = _deduplicate_entries(data["entries"])
    data["entries"] = deduped
    _save_library_raw(lib_dir, data)
    freed = _gc_unused_packs(lib_dir, data)
    return {"ok": True, "freed_blobs": freed, "library": get_library_summary(str(lib_dir))}


def clear_library(library_dir: str) -> Dict[str, Any]:
    lib_dir = Path(library_dir).resolve()
    if lib_dir.exists():
        shutil.rmtree(lib_dir)
    return {"ok": True, "library": get_library_summary(str(lib_dir))}


# Source descriptor: either a disk Path or ("pack", source_id, blob_sha256, size_bytes)
FileSpec = Union[Path, Tuple[str, str, str, int]]


def build_project_from_library(
    goc_root: str,
    library_dir: str,
    output_root: str,
    selected_entry_ids: List[str],
    databin_source_id: str = "auto",
    include_shared_databins: bool = True,
    include_ui_lang: bool = True,
    include_direct_databins: bool = True,
    extra_mod_dirs: Optional[List[str]] = None,
    export_zip: bool = True,
    export_manifest: bool = True,
    clean_stray_files: bool = True,
    progress_cb: Optional[core.ProgressCallback] = None,
) -> Dict[str, Any]:
    """
    Copy clean `res goc` into `output_root` (e.g. `output/DU_AN1`), merge selected Skin Library
    entries (from any number of sources) + shared Databins + optional extra mod folders,
    verify 0 HashCode collisions & 100% Databin CRC32, and export Resources.zip + manifest.json.
    """
    t0 = time.time()

    def emit(pct: int, stage: str, msg: str, level: str = "info") -> None:
        if progress_cb:
            progress_cb(pct, stage, msg, level)

    lib_dir = Path(library_dir).resolve()
    packs_dir = lib_dir / PACKS_DIR_NAME
    lib_data = _load_library_raw(lib_dir)
    entries_by_id = {e["entry_id"]: e for e in lib_data.get("entries", [])}
    sources_by_id = {s["source_id"]: s for s in lib_data.get("sources", [])}

    extra_dirs_in = [d.strip() for d in (extra_mod_dirs or []) if d and d.strip()]

    chosen_by_hero: Dict[int, Dict[str, Any]] = {}
    for eid in selected_entry_ids or []:
        ent = entries_by_id.get(eid)
        if not ent:
            continue
        hid = int(ent["hero_id"])
        cur = chosen_by_hero.get(hid)
        if cur is None or list(ent.get("source_sort_key", [])) > list(cur.get("source_sort_key", [])):
            chosen_by_hero[hid] = ent

    chosen_entries = [chosen_by_hero[h] for h in sorted(chosen_by_hero.keys())]
    if not chosen_entries and not extra_dirs_in:
        raise ValueError("Vui lòng chọn ít nhất 1 skin từ Thư viện hoặc thêm thư mục mod lẻ.")

    out_base = Path(output_root).resolve()
    goc_dir, ver_folder = core.find_version_dir(Path(goc_root))
    goc_ver = core.read_version_txt(goc_dir)
    out_ver_dir = out_base / "Resources" / ver_folder
    out_ver_dir.mkdir(parents=True, exist_ok=True)

    # Open referenced library packfiles once, cleanly closed in finally
    open_packs: Dict[str, zipfile.ZipFile] = {}

    def get_pack_zf(sid: str) -> Optional[zipfile.ZipFile]:
        if sid in open_packs:
            return open_packs[sid]
        zp = packs_dir / f"{sid}.zip"
        if not zp.is_file():
            return None
        zf = zipfile.ZipFile(zp, "r")
        open_packs[sid] = zf
        return zf

    def read_spec_bytes(spec: FileSpec) -> bytes:
        if isinstance(spec, Path):
            return spec.read_bytes()
        _, sid, sha, _ = spec
        zf = get_pack_zf(sid)
        if zf is None:
            raise FileNotFoundError(f"Thiếu file pack thư viện: {sid}.zip")
        return zf.read(sha)

    try:
        # ---------------- Stage 1: Clean Round-Trip Test ----------------
        emit(8, "roundtrip", f"Đang kiểm thử round-trip trên 3 bundle gốc sạch ({goc_ver})...", "info")
        ctx = _load_goc_context(goc_root)
        gm = ctx["gm"]
        gd = ctx["gd"]
        gv = ctx["gv"]
        g_path_to_dlc_idx = ctx["g_path_to_dlc_idx"]

        if core.rebuild_serialized_file(ctx["g_dcab"], {ctx["g_dpid"]: core.serialize_dlc(gd)}) != ctx["g_dcab"]:
            raise RuntimeError("Round-trip thất bại trên dlcconfig gốc!")
        if core.rebuild_serialized_file(ctx["g_vcab"], {ctx["g_vpid"]: core.serialize_verif(gv)}) != ctx["g_vcab"]:
            raise RuntimeError("Round-trip thất bại trên resourceverificationinfosetall gốc!")
        if core.rebuild_serialized_file(
            ctx["g_pcab"], {m["path_id"]: core.serialize_packer_mono(m) for m in ctx["g_monos"].values()}
        ) != ctx["g_pcab"]:
            raise RuntimeError("Round-trip thất bại trên resourcepackerinfosetall gốc!")
        emit(16, "roundtrip", "Round-trip 3 bundle gốc đạt 100%.", "success")

        # ---------------- Stage 2: Assemble Library Entries ----------------
        emit(22, "merge", f"Đang nạp {len(chosen_entries)} tướng từ Thư viện Skin...", "info")

        primary_source: Optional[Dict[str, Any]] = None
        if databin_source_id and databin_source_id != "auto" and databin_source_id in sources_by_id:
            primary_source = sources_by_id[databin_source_id]
        elif chosen_entries:
            counts: Dict[str, int] = {}
            for ent in chosen_entries:
                sid = ent["source_id"]
                counts[sid] = counts.get(sid, 0) + 1
            best_sid = max(
                counts.keys(),
                key=lambda sid: (counts[sid], list(sources_by_id.get(sid, {}).get("sort_key", []))),
            )
            primary_source = sources_by_id.get(best_sid)
        elif lib_data.get("sources"):
            primary_source = lib_data["sources"][0]

        included_mod_packs: List[Dict[str, Any]] = []
        included_mod_pack_paths: Set[str] = set()
        mod_pack_src: Dict[str, FileSpec] = {}
        mod_pack_blob_sha: Dict[str, str] = {}
        seen_mod_hashes: Set[int] = set()
        merged_mod_pairs_paths: List[Tuple[str, str]] = []
        verif_zip_adds: Dict[str, int] = {}
        dlc_override_map: Dict[int, List[str]] = {}
        emptied_skin_paths: Set[str] = set()
        removed_zero_parents: Set[str] = set()
        lang_patches: Dict[int, int] = {}
        direct_override_files: Dict[str, FileSpec] = {}
        sel_hero_set: Set[int] = set(chosen_by_hero.keys())

        def _add_library_pack_batch(
            pack_list: List[Dict[str, Any]],
            pairs_list: List[List[str]],
            verif_map: Dict[str, int],
            default_sid: str,
            namespace: str,
        ) -> int:
            path_remap: Dict[str, str] = {}
            added = 0
            for p in pack_list:
                orig_path = p["path"]
                blob_sha = p.get("blob_sha256")
                sid = p.get("pack_source_id") or default_sid
                if not blob_sha:
                    continue
                zf = get_pack_zf(sid)
                if zf is None or blob_sha not in zf.namelist():
                    continue

                raw_items = [(int(h), ext) for (h, ext) in p.get("items", [])]
                kept_items = [(h, ext) for (h, ext) in raw_items if h not in seen_mod_hashes]
                if raw_items and not kept_items:
                    continue

                target_path = orig_path
                if target_path in included_mod_pack_paths:
                    if mod_pack_blob_sha.get(target_path) == blob_sha:
                        path_remap[orig_path] = target_path
                        continue
                    target_path = f"Mod_Library/{namespace}/{Path(orig_path).name}"
                    suffix = 1
                    while target_path in included_mod_pack_paths:
                        target_path = f"Mod_Library/{namespace}/{suffix}_{Path(orig_path).name}"
                        suffix += 1

                path_remap[orig_path] = target_path
                included_mod_pack_paths.add(target_path)
                mod_pack_src[target_path] = ("pack", sid, blob_sha, int(p.get("size_bytes", 0)))
                mod_pack_blob_sha[target_path] = blob_sha
                for h, _ in kept_items:
                    seen_mod_hashes.add(h)
                included_mod_packs.append(
                    {
                        "path": target_path,
                        "pkgType": int(p["pkgType"]),
                        "crcXor": int(p["crcXor"]),
                        "tag": p["tag"],
                        "flags": int(p["flags"]),
                        "items": kept_items,
                    }
                )
                if orig_path in verif_map and target_path not in ctx["g_zip_paths"]:
                    verif_zip_adds[target_path] = int(verif_map[orig_path])
                added += 1

            for pa, pb in pairs_list:
                ra = path_remap.get(pa, pa)
                rb = path_remap.get(pb, pb)
                if ra in included_mod_pack_paths or rb in included_mod_pack_paths:
                    merged_mod_pairs_paths.append((ra, rb))
            return added

        # 2A. Selected hero entries (newest sources first)
        entries_ordered = sorted(
            chosen_entries,
            key=lambda e: (list(e.get("source_sort_key", [])), e["hero_id"]),
            reverse=True,
        )
        for ent in entries_ordered:
            _add_library_pack_batch(
                ent.get("packs", []),
                ent.get("pairs", []),
                ent.get("verif_zips", {}),
                default_sid=ent["source_id"],
                namespace=f"{ent['source_id']}_{ent['hero_id']}",
            )
            for cid_str, paths in ent.get("dlc_overrides", {}).items():
                cid = int(cid_str)
                valid = [p for p in paths if p in g_path_to_dlc_idx]
                if valid:
                    dlc_override_map[cid] = valid
            for ep in ent.get("emptied_skin_paths", []):
                emptied_skin_paths.add(ep)
            for zp in ent.get("removed_zero_parents", []):
                removed_zero_parents.add(zp)

        # 2B. Row-level MSES Databin merge across ALL selected sources (when Zstd dict is available!)
        merged_databin_raw: Dict[str, bytes] = {}
        row_merged_bases: Set[str] = set()
        if include_shared_databins and chosen_entries and zstd_codec.is_available():
            hero_to_sid = {int(e["hero_id"]): e["source_id"] for e in chosen_entries}
            used_sids = sorted(set(hero_to_sid.values()))
            # Extract per-source Databin raw bytes from each source's shared_databin_packs
            db_by_base_and_sid: Dict[str, Dict[str, bytes]] = {}
            for sid in used_sids:
                srec = sources_by_id.get(sid)
                if not srec:
                    continue
                zf_pack = get_pack_zf(sid)
                if zf_pack is None:
                    continue
                for p in srec.get("shared_databin_packs", []):
                    sha = p.get("blob_sha256")
                    if not sha or sha not in zf_pack.namelist():
                        continue
                    raw_kpm = zf_pack.read(sha)
                    if raw_kpm[:4] != b"PK\x03\x04":
                        continue
                    try:
                        with zipfile.ZipFile(io.BytesIO(raw_kpm)) as kzf:
                            inf = kzf.infolist()[0]
                            with kzf.open(inf) as f:
                                f._expected_crc = None
                                bname = Path(inf.filename).name.lower()
                                if bname in mses_databin.MERGEABLE_DATABIN_RELPATHS:
                                    db_by_base_and_sid.setdefault(bname, {})[sid] = f.read()
                    except Exception:
                        pass

            for db_base, rel_path in mses_databin.MERGEABLE_DATABIN_RELPATHS.items():
                gp_file = goc_dir / rel_path
                src_map = db_by_base_and_sid.get(db_base)
                if not gp_file.is_file() or not src_map:
                    continue
                try:
                    merged_b = mses_databin.merge_mses_by_hero_sources(
                        gp_file.read_bytes(), db_base, hero_to_sid, src_map
                    )
                    if merged_b is not None:
                        merged_databin_raw[rel_path] = merged_b
                        row_merged_bases.add(db_base)
                except Exception:
                    pass

            if row_merged_bases:
                emit(
                    33,
                    "merge",
                    f"Trộn MSES theo từng dòng thành công {len(row_merged_bases)} bảng Databin từ {len(used_sids)} nguồn ({', '.join(sorted(row_merged_bases))}).",
                    "success",
                )

        # Shared packs from primary_source (skipping KPM Databin ZIPs already row-merged onto res goc!)
        if primary_source:
            shared_batch: List[Dict[str, Any]] = []
            if include_shared_databins:
                zf_prim = get_pack_zf(primary_source["source_id"])
                for p in primary_source.get("shared_databin_packs", []):
                    skip_kpm = False
                    if row_merged_bases and zf_prim is not None and p.get("blob_sha256") in zf_prim.namelist():
                        raw_kpm = zf_prim.read(p["blob_sha256"])
                        if raw_kpm[:4] == b"PK\x03\x04":
                            try:
                                with zipfile.ZipFile(io.BytesIO(raw_kpm)) as kzf:
                                    bname = Path(kzf.infolist()[0].filename).name.lower()
                                    if bname in row_merged_bases:
                                        skip_kpm = True
                            except Exception:
                                pass
                    if not skip_kpm:
                        shared_batch.append(p)
            if include_ui_lang:
                shared_batch.extend(primary_source.get("shared_ui_lang_packs", []))
            shared_batch.extend(primary_source.get("shared_other_packs", []))

            _add_library_pack_batch(
                shared_batch,
                primary_source.get("shared_pairs", []),
                primary_source.get("shared_verif_zips", {}),
                default_sid=primary_source["source_id"],
                namespace=f"{primary_source['source_id']}_shared",
            )
            for zp in primary_source.get("shared_removed_zero_parents", []):
                removed_zero_parents.add(zp)
            if include_ui_lang:
                for old_h, new_h in primary_source.get("lang_patches", []):
                    lang_patches[int(old_h)] = int(new_h)
            if include_direct_databins:
                for db in primary_source.get("direct_databins", []):
                    sid = db.get("pack_source_id") or primary_source["source_id"]
                    direct_override_files[db["path"]] = ("pack", sid, db["blob_sha256"], int(db.get("size_bytes", 0)))

            emit(
                36,
                "merge",
                f"Đã ghép {len(chosen_entries)} tướng ({len(included_mod_packs)} gói mod) • Bộ Databin phụ: {primary_source['name']} ({primary_source.get('version', '')}).",
                "success",
            )

        # 2C. Optional extra ad-hoc folders
        extra_direct_applied = 0
        extra_kpm_applied = 0
        g_dlc_cfgs_list = {cid: [gd["items"][i][0] for i in rl] for cid, rl in gd["cfgs"]}
        for raw_extra in extra_dirs_in:
            root, kind = custom_builder._find_extra_mod_root(Path(raw_extra), ver_folder)
            if kind == "direct":
                cnt = 0
                for fp in root.rglob("*"):
                    if not fp.is_file() or "__MACOSX" in fp.parts:
                        continue
                    rel = fp.relative_to(root).as_posix()
                    if rel in custom_builder.PROTECTED_META_FILES or rel.endswith("_cures.ifs.res"):
                        continue
                    direct_override_files[rel] = fp
                    cnt += 1
                extra_direct_applied += cnt
                emit(42, "merge", f"Đã nạp mod lẻ ghi đè trực tiếp '{Path(raw_extra).name}': {cnt} file.", "success")
            elif kind == "kpm":
                emd, _, _, _ = core.parse_dlc_bundle(root / "assetbundle/dlcconfig.assetbundle")
                emv, _, _, _ = core.parse_verif_bundle(root / "assetbundle/resourceverificationinfosetall.assetbundle")
                em_monos, _, _ = core.parse_packer_bundle(root / "assetbundle/resourcepackerinfosetall.assetbundle")
                emm = em_monos["ResourcePackerInfoSetXML"]
                _ed, e_mod_paths = core._detect_mod_payload_dirs(goc_dir, root, emm["packs"], ctx["goc_pack_paths"])
                e_nonmod = {p["path"]: p for p in emm["packs"] if p["path"] not in e_mod_paths}
                e_ns = hashlib.sha1(str(root).encode("utf-8")).hexdigest()[:8]
                e_remap: Dict[str, str] = {}
                for p in emm["packs"]:
                    if p["path"] not in e_mod_paths:
                        continue
                    fp = root / p["path"]
                    if not fp.is_file():
                        continue
                    kept_items = [(h, ext) for (h, ext) in p["items"] if h not in seen_mod_hashes]
                    if p["items"] and not kept_items:
                        continue
                    tp = p["path"]
                    if tp in included_mod_pack_paths:
                        tp = f"Mod_Extra/{e_ns}/{Path(tp).name}"
                    e_remap[p["path"]] = tp
                    included_mod_pack_paths.add(tp)
                    mod_pack_src[tp] = fp
                    for h, _ in kept_items:
                        seen_mod_hashes.add(h)
                    included_mod_packs.append(
                        {
                            "path": tp,
                            "pkgType": int(p["pkgType"]),
                            "crcXor": int(p["crcXor"]),
                            "tag": p["tag"],
                            "flags": int(p["flags"]),
                            "items": kept_items,
                        }
                    )
                    extra_kpm_applied += 1
                for a, b in emm["pairs"]:
                    pa, pb = emm["packs"][a]["path"], emm["packs"][b]["path"]
                    ra, rb = e_remap.get(pa, pa), e_remap.get(pb, pb)
                    if ra in included_mod_pack_paths or rb in included_mod_pack_paths:
                        merged_mod_pairs_paths.append((ra, rb))
                for zp, crc in emv["zips"]:
                    rz = e_remap.get(zp, zp)
                    if zp in e_mod_paths and rz in included_mod_pack_paths and rz not in ctx["g_zip_paths"]:
                        verif_zip_adds[rz] = crc
                for p in gm["packs"]:
                    path = p["path"]
                    if path in e_nonmod and len(p["items"]) > 0 and len(e_nonmod[path]["items"]) == 0:
                        emptied_skin_paths.add(path)
                        hid = custom_builder._hero_id_from_path(path)
                        if hid:
                            sel_hero_set.add(hid)
                em_cfgs = {cid: [emd["items"][i][0] for i in rl] for cid, rl in emd["cfgs"]}
                for cid, g_paths in g_dlc_cfgs_list.items():
                    if cid in em_cfgs and (set(em_cfgs[cid]) - set(g_paths)):
                        dlc_override_map[cid] = [p for p in em_cfgs[cid] if p in g_path_to_dlc_idx]
                        if 10000 <= cid <= 99999:
                            sel_hero_set.add(cid // 100)
                emit(44, "merge", f"Đã nạp gói KPM bổ sung '{Path(raw_extra).name}': {extra_kpm_applied} gói.", "success")

        # 2C-bis. Anti-Desync Guard ("Chống Trận Ảo"): block hero.bytes/rescharactercomponent & drop desync XMLs/ActorInfos
        emit(47, "merge", "Đang chạy bộ lọc Chống Trận Ảo (quét logic Actions XML, ActorInfo & Databin chỉ số)...", "info")
        dg_res = desync_guard.sanitize_mod_packs_against_desync(
            goc_dir=goc_dir,
            gm_packs=gm["packs"],
            mod_packs=included_mod_packs,
            read_pack_bytes_fn=lambda kp: read_spec_bytes(mod_pack_src[kp]) if kp in mod_pack_src else None,
            selected_hero_ids=sel_hero_set,
            row_merge_databins=False,
        )
        dropped_desync = dg_res["dropped_pack_paths"]
        dg_stats = dg_res["stats"]
        if dropped_desync:
            included_mod_pack_paths -= dropped_desync
            included_mod_packs = [p for p in included_mod_packs if p["path"] not in dropped_desync]
            for dp in dropped_desync:
                mod_pack_src.pop(dp, None)
                verif_zip_adds.pop(dp, None)
            emit(
                49,
                "merge",
                f"Chống Trận Ảo: chặn {len(dg_stats['blocked_gameplay_databins'])} Databin chỉ số cũ, loại {dg_stats['dropped_desync_xmls']}/{dg_stats['checked_action_xmls']} XML lệch logic & {dg_stats['dropped_desync_actorinfos']} ActorInfo lệch gameplay.",
                "success",
            )

        # 2D. Build merged dlcconfig.assetbundle
        merged_cfgs = []
        for cid, grl in gd["cfgs"]:
            if cid in dlc_override_map:
                merged_cfgs.append((cid, [g_path_to_dlc_idx[p] for p in dlc_override_map[cid]]))
            else:
                merged_cfgs.append((cid, grl))
        merged_dlc = dict(gd)
        merged_dlc["cfgs"] = merged_cfgs
        dlc_cab_name = next(iter(ctx["g_du"]["files"].keys()))
        new_dlc_bytes = core.pack_aov_unityfs(
            dlc_cab_name,
            core.rebuild_serialized_file(ctx["g_dcab"], {ctx["g_dpid"]: core.serialize_dlc(merged_dlc)}),
            ctx["g_du"]["unity_ver"],
            ctx["g_du"]["unity_rev"],
        )

        # 2E. Build merged resourcepackerinfosetall.assetbundle
        inc_hashes = {h for p in included_mod_packs for h, _ in p["items"]}
        kept_nonmod_packs = []
        for p in gm["packs"]:
            path = p["path"]
            if path in removed_zero_parents:
                continue
            gh = {h for h, _ in p["items"]}
            if path in emptied_skin_paths:
                np = dict(p)
                np["items"] = []
                kept_nonmod_packs.append(np)
                continue
            is_container = path in ("Databin/Client/", "AssetRefs/") or path.endswith(".pkg.bytes")
            if gh and not is_container and (gh & inc_hashes):
                hid = custom_builder._hero_id_from_path(path)
                if (hid in sel_hero_set and "_battle_base" in path) or gh.issubset(inc_hashes):
                    continue
            if gh & inc_hashes:
                np = dict(p)
                np["items"] = [(h, ext) for (h, ext) in p["items"] if h not in inc_hashes]
                kept_nonmod_packs.append(np)
            else:
                kept_nonmod_packs.append(p)

        merged_packs = included_mod_packs + kept_nonmod_packs
        path_to_idx = {p["path"]: i for i, p in enumerate(merged_packs)}

        seen_edges = set()
        merged_pairs = []
        for pa, pb in merged_mod_pairs_paths:
            if pa in path_to_idx and pb in path_to_idx:
                e = (path_to_idx[pa], path_to_idx[pb])
                if e not in seen_edges:
                    seen_edges.add(e)
                    merged_pairs.append(e)
        for a, b in gm["pairs"]:
            pa, pb = gm["packs"][a]["path"], gm["packs"][b]["path"]
            if pa in path_to_idx and pb in path_to_idx:
                e = (path_to_idx[pa], path_to_idx[pb])
                if e not in seen_edges:
                    seen_edges.add(e)
                    merged_pairs.append(e)

        merged_main = dict(gm)
        merged_main["packs"] = merged_packs
        merged_main["pairs"] = merged_pairs

        packer_repls = {merged_main["path_id"]: core.serialize_packer_mono(merged_main)}
        for nm, lm_orig in ctx["g_monos"].items():
            if nm == "ResourcePackerInfoSetXML":
                continue
            lm = dict(lm_orig)
            new_lp = []
            for p in lm["packs"]:
                np = dict(p)
                np["items"] = [(lang_patches.get(h, h), ext) for (h, ext) in p["items"]]
                new_lp.append(np)
            lm["packs"] = new_lp
            packer_repls[lm["path_id"]] = core.serialize_packer_mono(lm)

        packer_cab_name = next(iter(ctx["g_pu"]["files"].keys()))
        new_packer_bytes = core.pack_aov_unityfs(
            packer_cab_name,
            core.rebuild_serialized_file(ctx["g_pcab"], packer_repls),
            ctx["g_pu"]["unity_ver"],
            ctx["g_pu"]["unity_rev"],
        )

        # 2F. Build merged resourceverificationinfosetall.assetbundle with exact Databin CRC32
        merged_zips = list(gv["zips"]) + list(verif_zip_adds.items())
        kpm_db_crc: Dict[str, int] = {}
        gp_db = next((p for p in gm["packs"] if p["path"] == "Databin/Client/"), None)
        if gp_db:
            h_to_mp = {h: p["path"] for p in included_mod_packs for h, _ in p["items"]}
            for h, _ in gp_db["items"]:
                mp = h_to_mp.get(h)
                if mp and mp in mod_pack_src:
                    raw_kpm = read_spec_bytes(mod_pack_src[mp])
                    if raw_kpm[:4] == b"PK\x03\x04":
                        with zipfile.ZipFile(io.BytesIO(raw_kpm)) as zf:
                            inf = zf.infolist()[0]
                            with zf.open(inf) as f:
                                f._expected_crc = None
                                kpm_db_crc[inf.filename.lower()] = core.scrc32(f.read())

        merged_dbs = []
        updated_db_cnt = 0
        for path, gcrc in gv["dbs"]:
            base = Path(path).name.lower()
            if path in merged_databin_raw:
                merged_dbs.append((path, core.scrc32(merged_databin_raw[path])))
                updated_db_cnt += 1
            elif base in kpm_db_crc:
                merged_dbs.append((path, kpm_db_crc[base]))
                updated_db_cnt += 1
            elif path in direct_override_files:
                merged_dbs.append((path, core.scrc32(read_spec_bytes(direct_override_files[path]))))
                updated_db_cnt += 1
            else:
                goc_db_fp = goc_dir / path
                if goc_db_fp.is_file():
                    actual_gcrc = core.scrc32(goc_db_fp.read_bytes())
                    merged_dbs.append((path, actual_gcrc))
                    if actual_gcrc != gcrc:
                        updated_db_cnt += 1
                else:
                    merged_dbs.append((path, gcrc))

        merged_verif = dict(gv)
        merged_verif["zips"] = merged_zips
        merged_verif["dbs"] = merged_dbs
        verif_cab_name = next(iter(ctx["g_vu"]["files"].keys()))
        new_verif_bytes = core.pack_aov_unityfs(
            verif_cab_name,
            core.rebuild_serialized_file(ctx["g_vcab"], {ctx["g_vpid"]: core.serialize_verif(merged_verif)}),
            ctx["g_vu"]["unity_ver"],
            ctx["g_vu"]["unity_rev"],
        )
        emit(54, "merge", f"Hợp nhất xong 3 bundle chỉ mục ({updated_db_cnt} CRC32 Databin, {len(verif_zip_adds)} ZIP xác thực).", "success")

        # ---------------- Stage 3: Sync Clean Output Directory ----------------
        emit(58, "sync", f"Đang copy sạch res goc + nạp mod sang {out_ver_dir}...", "info")
        merged_map = {
            "assetbundle/dlcconfig.assetbundle": new_dlc_bytes,
            "assetbundle/resourcepackerinfosetall.assetbundle": new_packer_bytes,
            "assetbundle/resourceverificationinfosetall.assetbundle": new_verif_bytes,
        }
        merged_map.update(merged_databin_raw)

        desired: Dict[str, FileSpec] = {}
        for p in goc_dir.rglob("*"):
            if p.is_file():
                rel = p.relative_to(goc_dir).as_posix()
                if rel not in merged_map:
                    desired[rel] = p

        for rel, src in direct_override_files.items():
            if rel not in merged_map:
                desired[rel] = src

        for rel, src in mod_pack_src.items():
            desired[rel] = src

        all_expected = set(desired.keys()) | set(merged_map.keys())
        removed_strays: List[str] = []
        if clean_stray_files and out_ver_dir.exists():
            for p in list(out_ver_dir.rglob("*")):
                if p.is_file():
                    rel = p.relative_to(out_ver_dir).as_posix()
                    if rel not in all_expected:
                        p.unlink()
                        removed_strays.append(rel)

        copied = 0
        skipped = 0
        total_sync = len(desired)
        for idx, (rel, spec) in enumerate(sorted(desired.items()), start=1):
            dst = out_ver_dir / rel
            if isinstance(spec, Path):
                need = True
                if dst.is_file() and dst.stat().st_size == spec.stat().st_size:
                    if core.sha256_file(dst) == core.sha256_file(spec):
                        need = False
                if need:
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(spec, dst)
                    copied += 1
                else:
                    skipped += 1
            else:
                _, _sid, expected_sha, expected_sz = spec
                need = True
                if dst.is_file() and dst.stat().st_size == expected_sz:
                    if core.sha256_file(dst) == expected_sha:
                        need = False
                if need:
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    dst.write_bytes(read_spec_bytes(spec))
                    copied += 1
                else:
                    skipped += 1
            if idx % 1000 == 0 or idx == total_sync:
                emit(58 + int(20 * idx / max(total_sync, 1)), "sync", f"Đã đồng bộ {idx}/{total_sync} file...", "info")

        for rel, raw_b in merged_map.items():
            dst = out_ver_dir / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            dst.write_bytes(raw_b)
            copied += 1

        emit(80, "sync", f"Đồng bộ xong {len(all_expected)} file (ghi {copied}, giữ nguyên {skipped}, xóa thừa {len(removed_strays)}).", "success")
    finally:
        for zf in open_packs.values():
            try:
                zf.close()
            except Exception:
                pass

    # ---------------- Stage 4: Full Post-Build Integrity Audit ----------------
    emit(82, "verify", "Đang kiểm định toàn vẹn gói mod từ Thư viện...", "info")
    o_monos, o_pu, _ = core.parse_packer_bundle(out_ver_dir / "assetbundle/resourcepackerinfosetall.assetbundle")
    ov, o_vu, _, _ = core.parse_verif_bundle(out_ver_dir / "assetbundle/resourceverificationinfosetall.assetbundle")
    _, o_du, _, _ = core.parse_dlc_bundle(out_ver_dir / "assetbundle/dlcconfig.assetbundle")
    om = o_monos["ResourcePackerInfoSetXML"]

    o_mod_packs = [p for p in om["packs"] if p["path"] in included_mod_pack_paths]
    o_nonmod_packs = [p for p in om["packs"] if p["path"] not in included_mod_pack_paths]

    o_mod_h = {h for p in o_mod_packs for h, _ in p["items"]}
    o_nonmod_h = {h for p in o_nonmod_packs for h, _ in p["items"]}
    if o_mod_h & o_nonmod_h:
        raise RuntimeError(f"Phát hiện {len(o_mod_h & o_nonmod_h)} xung đột HashCode!")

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
            f"Thiếu {len(missing_critical)} gói tài nguyên lõi (gây lỗi load trận): {', '.join(missing_critical[:5])}"
        )

    for p in o_mod_packs:
        if not (out_ver_dir / p["path"]).is_file():
            raise RuntimeError(f"Thiếu file mod trên đĩa: {p['path']}")

    o_mod_dbs = core._read_mod_databin_overrides(out_ver_dir, gm["packs"], o_mod_packs)
    for path, exp_crc in ov["dbs"]:
        base = Path(path).name.lower()
        actual = o_mod_dbs[base][2] if base in o_mod_dbs else core.scrc32((out_ver_dir / path).read_bytes())
        if actual != exp_crc:
            raise RuntimeError(f"Lệch CRC32 Databin tại {path}: actual={actual} vs expected={exp_crc}")

    audit = {
        "total_files": len(all_expected),
        "selected_heroes": len(chosen_entries),
        "mod_packs": len(o_mod_packs),
        "nonmod_packs": len(o_nonmod_packs),
        "hash_collisions": 0,
        "edges": len(om["pairs"]),
        "verif_databins_ok": len(ov["dbs"]),
        "verif_zips": len(ov["zips"]),
        "dlc_swapped_skins": len(dlc_override_map),
        "databin_source": primary_source["name"] if primary_source else None,
        "row_merged_databins": sorted(row_merged_bases),
        "desync_guard": dg_stats,
        "extra_direct_files": extra_direct_applied,
        "extra_kpm_packs": extra_kpm_applied,
        "blocks_pos": {
            "dlcconfig": o_du["blocks_pos"],
            "resourcepackerinfosetall": o_pu["blocks_pos"],
            "resourceverificationinfosetall": o_vu["blocks_pos"],
        },
    }
    emit(
        88,
        "verify",
        f"Kiểm định ĐẠT 100%: 0 xung đột HashCode, {len(ov['dbs'])}/{len(ov['dbs'])} CRC32 Databin khớp, {len(o_mod_packs)} gói mod hợp lệ.",
        "success",
    )

    # ---------------- Stage 5: Full Resources.zip + manifest.json + project.json ----------------
    zip_info = None
    if export_zip:
        emit(90, "package", "Đang đóng gói Resources.zip đầy đủ...", "info")
        zip_path = out_base / "Resources.zip"
        zip_tmp = out_base / "Resources.zip.tmp"
        all_files = sorted(p for p in out_ver_dir.rglob("*") if p.is_file())
        with zipfile.ZipFile(zip_tmp, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=1) as zf:
            for p in all_files:
                zf.write(p, p.relative_to(out_base).as_posix())
        with zipfile.ZipFile(zip_tmp, "r") as zf:
            bad = zf.testzip()
            if bad is not None:
                raise RuntimeError(f"Lỗi kiểm tra ZIP tại: {bad}")
            n_zip = len(zf.namelist())
        zip_tmp.replace(zip_path)
        zip_info = {"path": str(zip_path), "bytes": zip_path.stat().st_size, "entries": n_zip}
        emit(97, "package", f"Đã xuất Resources.zip ({round(zip_info['bytes'] / (1024 * 1024), 2)} MB, {n_zip} file, testzip OK).", "success")

    manifest_path = None
    if export_manifest:
        mp = out_base / "manifest.json"
        mdata = {
            "mode": "skin_library_project",
            "target_version": goc_ver,
            "version_folder": ver_folder,
            "databin_source": primary_source["name"] if primary_source else None,
            "selected_skins": [
                {
                    "entry_id": e["entry_id"],
                    "hero_id": e["hero_id"],
                    "name": e["name"],
                    "source_name": e["source_name"],
                    "source_version": e.get("source_version", ""),
                    "skin_pairs": e.get("skin_pairs", []),
                }
                for e in chosen_entries
            ],
            "audit": audit,
            "modified_bundles": {
                rel: {"sha256": core.sha256_file(out_ver_dir / rel), "bytes": (out_ver_dir / rel).stat().st_size}
                for rel in sorted(merged_map.keys())
            },
            "zip": zip_info,
            "restore_note": f"Khôi phục bằng cách chép lại bản gốc sạch {goc_ver}.",
        }
        mp.write_text(json.dumps(mdata, indent=2, ensure_ascii=False), encoding="utf-8")
        manifest_path = str(mp)

    elapsed = round(time.time() - t0, 1)

    custom_builder.create_or_save_project(
        str(out_base.parent),
        out_base.name,
        config={
            "status": "built",
            "goc_dir": goc_root,
            "selected_hero_ids": [e["hero_id"] for e in chosen_entries],
            "selected_entry_ids": [e["entry_id"] for e in chosen_entries],
            "databin_source_id": databin_source_id,
            "include_shared_databins": include_shared_databins,
            "include_ui_lang": include_ui_lang,
            "include_direct_databins": include_direct_databins,
            "extra_mod_dirs": extra_dirs_in,
            "export_zip": export_zip,
            "export_manifest": export_manifest,
            "last_audit": audit,
        },
        allow_existing=True,
    )

    emit(100, "done", f"Hoàn tất xuất Dự án từ Thư viện Skin trong {elapsed}s!", "success")
    return {
        "ok": True,
        "elapsed_sec": elapsed,
        "output_dir": str(out_base),
        "output_version_dir": str(out_ver_dir),
        "audit": audit,
        "zip": zip_info,
        "manifest": manifest_path,
    }
