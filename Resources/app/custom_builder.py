"""
Custom Selective Mod Pack Builder (Tab 3) — Pure Python stdlib, zero external deps.
Allows users to:
  1. Select specific heroes (with avatars & skin counts) from res mod instead of all 72+ heroes.
  2. Toggle shared mod layers (12 verified Databins, UI/Language overrides, direct Databins).
  3. Optionally stack/merge extra standalone mod folders (direct-override OR KPM redirect style).
  4. Export a full clean 1.64.1.x package: Resources/<ver>/ + Resources.zip + manifest.json
     with round-trip test and 100% post-build integrity audit.
"""

from __future__ import annotations

import json
import re
import shutil
import time
import zipfile
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

import core
import desync_guard
import hero_tools

PROJECT_META_FILE = "project.json"
PROTECTED_META_FILES = {
    "version.txt",
    "filelist.json",
    "apollo_reslist.flist",
}


def _sanitize_project_name(name: str) -> str:
    cleaned = re.sub(r'[<>:"/\\|?*]+', "_", name.strip()).strip(" .")
    if not cleaned:
        raise ValueError("Tên dự án không hợp lệ.")
    return cleaned


def _next_project_name(output_root: Path) -> str:
    max_n = 0
    if output_root.exists():
        for p in output_root.iterdir():
            if p.is_dir():
                m = re.match(r"^DU_AN(\d+)$", p.name, re.IGNORECASE)
                if m:
                    max_n = max(max_n, int(m.group(1)))
    return f"DU_AN{max_n + 1}"


def list_projects(output_root: str) -> Dict[str, Any]:
    """List all custom mod projects (DU_AN1, DU_AN2, ...) inside output_root."""
    out_base = Path(output_root).resolve()
    projects = []
    if out_base.exists():
        for p in sorted(out_base.iterdir(), key=lambda x: x.name.lower()):
            if not p.is_dir():
                continue
            # Treat a folder as a project if it has project.json OR matches DU_AN<N>
            meta_p = p / PROJECT_META_FILE
            if not meta_p.is_file() and not re.match(r"^DU_AN\d+$", p.name, re.IGNORECASE):
                continue
            if meta_p.is_file():
                try:
                    meta = json.loads(meta_p.read_text(encoding="utf-8"))
                except Exception:
                    meta = {"name": p.name}
            else:
                meta = {"name": p.name}

            zip_p = p / "Resources.zip"
            direct_pairs = meta.get("direct_pairs") or []
            if not direct_pairs:
                # Backward-compatible recovery for older projects built before direct_pairs persistence
                man_p = p / "manifest.json"
                if man_p.is_file():
                    try:
                        man = json.loads(man_p.read_text(encoding="utf-8"))
                        if isinstance(man.get("pairs"), list):
                            direct_pairs = [
                                {
                                    "hero_id": int(x.get("hero_id") or (int(x["target_skin_id"]) // 100)),
                                    "target_skin_id": int(x["target_skin_id"]),
                                    "donor_skin_id": int(x["donor_skin_id"]),
                                }
                                for x in man["pairs"]
                                if "target_skin_id" in x and "donor_skin_id" in x
                            ]
                    except Exception:
                        pass
            projects.append(
                {
                    "name": meta.get("name", p.name),
                    "path": str(p),
                    "created_at": meta.get("created_at", ""),
                    "updated_at": meta.get("updated_at", ""),
                    "status": meta.get("status", "built" if zip_p.is_file() else "draft"),
                    "goc_dir": meta.get("goc_dir", ""),
                    "mod_dir": meta.get("mod_dir", ""),
                    "selected_hero_ids": meta.get("selected_hero_ids", []),
                    "selected_entry_ids": meta.get("selected_entry_ids", []),
                    "direct_pairs": direct_pairs,
                    "databin_source_id": meta.get("databin_source_id", "auto"),
                    "include_shared_databins": meta.get("include_shared_databins", True),
                    "include_ui_lang": meta.get("include_ui_lang", True),
                    "include_direct_databins": meta.get("include_direct_databins", True),
                    "extra_mod_dirs": meta.get("extra_mod_dirs", []),
                    "export_zip": meta.get("export_zip", True),
                    "export_manifest": meta.get("export_manifest", True),
                    "zip_bytes": zip_p.stat().st_size if zip_p.is_file() else 0,
                    "has_zip": zip_p.is_file(),
                    "last_audit": meta.get("last_audit"),
                }
            )
    return {
        "output_root": str(out_base),
        "suggested_name": _next_project_name(out_base),
        "projects": projects,
    }


def create_or_save_project(
    output_root: str,
    name: str,
    config: Optional[Dict[str, Any]] = None,
    allow_existing: bool = True,
) -> Dict[str, Any]:
    """Create a new project folder output/<DU_ANx> or update its project.json."""
    out_base = Path(output_root).resolve()
    out_base.mkdir(parents=True, exist_ok=True)
    safe_name = _sanitize_project_name(name)
    proj_dir = out_base / safe_name
    meta_p = proj_dir / PROJECT_META_FILE

    if proj_dir.exists() and not allow_existing:
        raise FileExistsError(f"Dự án '{safe_name}' đã tồn tại trong {out_base}")

    proj_dir.mkdir(parents=True, exist_ok=True)
    now_str = time.strftime("%Y-%m-%d %H:%M:%S")
    existing: Dict[str, Any] = {}
    if meta_p.is_file():
        try:
            existing = json.loads(meta_p.read_text(encoding="utf-8"))
        except Exception:
            existing = {}

    cfg = config or {}
    meta = {
        "name": safe_name,
        "created_at": existing.get("created_at") or now_str,
        "updated_at": now_str,
        "status": cfg.get("status", existing.get("status", "draft")),
        "goc_dir": cfg.get("goc_dir", existing.get("goc_dir", "")),
        "mod_dir": cfg.get("mod_dir", existing.get("mod_dir", "")),
        "selected_hero_ids": cfg.get("selected_hero_ids", existing.get("selected_hero_ids", [])),
        "selected_entry_ids": cfg.get("selected_entry_ids", existing.get("selected_entry_ids", [])),
        "direct_pairs": cfg.get("direct_pairs", existing.get("direct_pairs", [])),
        "databin_source_id": cfg.get("databin_source_id", existing.get("databin_source_id", "auto")),
        "include_shared_databins": cfg.get("include_shared_databins", existing.get("include_shared_databins", True)),
        "include_ui_lang": cfg.get("include_ui_lang", existing.get("include_ui_lang", True)),
        "include_direct_databins": cfg.get("include_direct_databins", existing.get("include_direct_databins", True)),
        "extra_mod_dirs": cfg.get("extra_mod_dirs", existing.get("extra_mod_dirs", [])),
        "export_zip": cfg.get("export_zip", existing.get("export_zip", True)),
        "export_manifest": cfg.get("export_manifest", existing.get("export_manifest", True)),
        "last_audit": cfg.get("last_audit", existing.get("last_audit")),
    }
    meta_p.write_text(json.dumps(meta, indent=2, ensure_ascii=False), encoding="utf-8")
    return {"ok": True, "name": safe_name, "path": str(proj_dir), "project": meta}


def rename_project(output_root: str, old_name: str, new_name: str) -> Dict[str, Any]:
    """Rename a project folder inside output_root safely (guarded direct child)."""
    out_base = Path(output_root).resolve()
    safe_old = _sanitize_project_name(old_name)
    safe_new = _sanitize_project_name(new_name)
    if not safe_new:
        raise ValueError("Tên dự án mới không hợp lệ.")
    old_dir = (out_base / safe_old).resolve()
    new_dir = (out_base / safe_new).resolve()
    if old_dir.parent != out_base or new_dir.parent != out_base:
        raise ValueError("Đường dẫn dự án không hợp lệ.")
    if not old_dir.exists():
        raise FileNotFoundError(f"Không tìm thấy dự án '{safe_old}'")
    if safe_old != safe_new:
        if safe_old.lower() != safe_new.lower() and new_dir.exists():
            raise FileExistsError(f"Dự án '{safe_new}' đã tồn tại.")
        old_dir.rename(new_dir)
    meta_p = new_dir / "project.json"
    if meta_p.is_file():
        try:
            meta = json.loads(meta_p.read_text(encoding="utf-8"))
            meta["name"] = safe_new
            meta["updated_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
            meta_p.write_text(json.dumps(meta, indent=2, ensure_ascii=False), encoding="utf-8")
        except Exception:
            pass
    return {"ok": True, "old_name": safe_old, "name": safe_new, "path": str(new_dir)}


def delete_project(output_root: str, name: str) -> Dict[str, Any]:
    """Delete a project folder inside output_root (guarded so it can only delete a direct child)."""
    out_base = Path(output_root).resolve()
    safe_name = _sanitize_project_name(name)
    proj_dir = (out_base / safe_name).resolve()
    if proj_dir.parent != out_base:
        raise ValueError("Đường dẫn dự án không hợp lệ.")
    if not proj_dir.exists():
        raise FileNotFoundError(f"Không tìm thấy dự án '{safe_name}'")
    shutil.rmtree(proj_dir)
    return {"ok": True, "deleted": safe_name}


def _hero_id_from_path(path: str) -> Optional[int]:
    pl = path.lower()
    m = re.search(r"actor_(\d+)_(?:actions|rapidactions|infos)", pl)
    if m:
        return int(m.group(1))
    m = re.search(r"assetrefs/hero/(\d+)_assetref", pl)
    if m:
        return int(m.group(1))
    m = re.search(r"/(?:hero|skin)/(\d{3})\d{0,2}_", pl)
    if m:
        return int(m.group(1))
    return None


def _classify_mod_packs(
    goc_dir: Path,
    mod_dir: Path,
    gm: Dict[str, Any],
    mm: Dict[str, Any],
    mod_pack_paths: Set[str],
) -> Dict[str, Any]:
    """
    Classify every mod pack in res mod into:
      - hero_packs: hero_id -> list of mod pack paths
      - shared_databin_packs: set of mod pack paths overriding Databin/Client/
      - shared_ui_lang_packs: set of mod pack paths for allshared, loadingnotice, languageMap.txt
      - shared_other_packs: set of other shared mod packs (CommonActions, Prefab_Gear, etc.)
    """
    h_to_gpath = {h: p["path"] for p in gm["packs"] for h, _ in p["items"]}

    pack_hero: Dict[str, int] = {}
    shared_databin: Set[str] = set()
    shared_ui_lang: Set[str] = set()
    shared_other: Set[str] = set()
    unknown: List[Dict[str, Any]] = []

    for p in mm["packs"]:
        kp = p["path"]
        if kp not in mod_pack_paths:
            continue

        hids: Set[int] = set()
        gpaths_hit: Set[str] = set()
        for h, _ in p["items"]:
            gp = h_to_gpath.get(h)
            if gp:
                gpaths_hit.add(gp)
                hid = _hero_id_from_path(gp)
                if hid:
                    hids.add(hid)

        # Inspect ZIP inner filename for AssetRef / languageMap / Databin / Hero XML
        zip_names: List[str] = []
        fp = mod_dir / kp
        if not hids and fp.is_file() and fp.read_bytes()[:4] == b"PK\x03\x04":
            try:
                with zipfile.ZipFile(fp) as zf:
                    zip_names = [n.lower() for n in zf.namelist()]
                for nl in zip_names:
                    m = re.match(r"^(\d{3})_assetref\.bytes$", nl)
                    if m:
                        hids.add(int(m.group(1)))
                    m2 = re.match(r"^(\d{3})_", nl)
                    if m2 and nl.endswith(".xml"):
                        hids.add(int(m2.group(1)))
            except Exception:
                pass

        if len(hids) == 1:
            pack_hero[kp] = next(iter(hids))
        elif "Databin/Client/" in gpaths_hit:
            shared_databin.add(kp)
        elif p["tag"] in ("", "LoadingNotice") or any("languagemap.txt" in n for n in zip_names):
            shared_ui_lang.add(kp)
        elif len(hids) > 1 or "Ages/Prefab_Characters/Prefab_Hero/CommonActions.pkg.bytes" in gpaths_hit:
            shared_other.add(kp)
        else:
            unknown.append(p)

    # Propagate hero_id via parent-child links for remaining unknown packs
    neighbors: Dict[str, Set[str]] = {}
    for a, b in mm["pairs"]:
        pa, pb = mm["packs"][a]["path"], mm["packs"][b]["path"]
        neighbors.setdefault(pa, set()).add(pb)
        neighbors.setdefault(pb, set()).add(pa)

    for p in unknown:
        kp = p["path"]
        nhids: Set[int] = set()
        for nb in neighbors.get(kp, ()):
            if nb in pack_hero:
                nhids.add(pack_hero[nb])
            else:
                hid = _hero_id_from_path(nb)
                if hid:
                    nhids.add(hid)
        if len(nhids) == 1:
            pack_hero[kp] = next(iter(nhids))
        else:
            shared_other.add(kp)

    hero_packs: Dict[int, List[str]] = {}
    for kp, hid in pack_hero.items():
        hero_packs.setdefault(hid, []).append(kp)

    return {
        "hero_packs": hero_packs,
        "shared_databin": shared_databin,
        "shared_ui_lang": shared_ui_lang,
        "shared_other": shared_other,
    }


def _find_extra_mod_root(folder: Path, ver_folder: str) -> Tuple[Path, str]:
    """
    Detect an extra donor mod folder type:
      - 'kpm': has assetbundle/resourcepackerinfosetall.assetbundle
      - 'direct': standalone override files (assetbundle/, Ages/, AssetRefs/, Sound/, Databin/, Prefab_Characters/)
    """
    folder = folder.resolve()
    if not folder.exists():
        raise FileNotFoundError(f"Không tìm thấy thư mục mod bổ sung: {folder}")

    # Check if KPM-style (contains resourcepackerinfosetall.assetbundle)
    try:
        vdir, _ = core.find_version_dir(folder)
        return vdir, "kpm"
    except FileNotFoundError:
        pass

    # Otherwise find the root containing Resources/<ver> or direct game subdirs
    known_subdirs = {"assetbundle", "Ages", "AssetRefs", "Prefab_Characters", "Sound", "Databin", "Languages"}
    # Direct hit
    if any((folder / d).is_dir() for d in known_subdirs):
        return folder, "direct"

    # Search for <ver_folder> or Resources/<ver_folder>
    for p in sorted(folder.rglob("*"), key=lambda x: len(x.parts)):
        if not p.is_dir() or "__MACOSX" in p.parts:
            continue
        if p.name == ver_folder or any((p / d).is_dir() for d in known_subdirs):
            if any((p / d).is_dir() for d in known_subdirs):
                return p, "direct"

    raise FileNotFoundError(
        f"Không nhận diện được cấu trúc tài nguyên game (assetbundle / Ages / AssetRefs / Sound / Databin) trong: {folder}"
    )


def scan_custom_sources(
    goc_root: str,
    mod_root: Optional[str] = None,
    extra_mod_dirs: Optional[List[str]] = None,
) -> Dict[str, Any]:
    """Scan res goc, optional main res mod (per-hero breakdown), and optional extra donor folders."""
    goc_dir, ver_folder = core.find_version_dir(Path(goc_root))
    goc_ver = core.read_version_txt(goc_dir)

    g_monos, _, _ = core.parse_packer_bundle(goc_dir / "assetbundle/resourcepackerinfosetall.assetbundle")
    gd, _, _, _ = core.parse_dlc_bundle(goc_dir / "assetbundle/dlcconfig.assetbundle")
    gv, _, _, _ = core.parse_verif_bundle(goc_dir / "assetbundle/resourceverificationinfosetall.assetbundle")
    gm = g_monos["ResourcePackerInfoSetXML"]

    # Map hero_id -> codename from GOC Actions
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

    mod_heroes = []
    shared_info = {"databin_packs": 0, "ui_lang_packs": 0, "other_packs": 0, "direct_databins": []}
    mod_ver = None

    if mod_root and Path(mod_root).exists():
        mod_dir, _ = core.find_version_dir(Path(mod_root))
        mod_ver = core.read_version_txt(mod_dir)
        m_monos, _, _ = core.parse_packer_bundle(mod_dir / "assetbundle/resourcepackerinfosetall.assetbundle")
        md, _, _, _ = core.parse_dlc_bundle(mod_dir / "assetbundle/dlcconfig.assetbundle")
        mm = m_monos["ResourcePackerInfoSetXML"]

        goc_pack_paths = {p["path"] for p in gm["packs"]}
        _extra, mod_pack_paths = core._detect_mod_payload_dirs(goc_dir, mod_dir, mm["packs"], goc_pack_paths)
        cls = _classify_mod_packs(goc_dir, mod_dir, gm, mm, mod_pack_paths)

        # Count DLC modded skins per hero
        g_cfgs = {cid: {gd["items"][i][0] for i in rl} for cid, rl in gd["cfgs"]}
        m_cfgs = {cid: {md["items"][i][0] for i in rl} for cid, rl in md["cfgs"]}
        dlc_mod_by_hero: Dict[int, List[int]] = {}
        for cid, ms in m_cfgs.items():
            if 10000 <= cid <= 99999 and cid in g_cfgs and (ms - g_cfgs[cid]):
                dlc_mod_by_hero.setdefault(cid // 100, []).append(cid)

        all_mod_hids = sorted(set(cls["hero_packs"].keys()) | set(dlc_mod_by_hero.keys()))
        for hid in all_mod_hids:
            packs = cls["hero_packs"].get(hid, [])
            total_bytes = sum((mod_dir / kp).stat().st_size for kp in packs if (mod_dir / kp).is_file())
            cname = codenames.get(hid, f"{hid}_Hero")
            disp, slug = hero_tools._hero_display(hid, cname)
            mod_heroes.append(
                {
                    "hero_id": hid,
                    "name": disp,
                    "slug": slug,
                    "codename": cname,
                    "pack_count": len(packs),
                    "size_mb": round(total_bytes / (1024 * 1024), 2),
                    "modded_skin_ids": sorted(dlc_mod_by_hero.get(hid, [])),
                }
            )

        direct_dbs = core._detect_direct_databin_overrides(goc_dir, mod_dir, {p for p, _ in gv["dbs"]})
        shared_info = {
            "databin_packs": len(cls["shared_databin"]),
            "ui_lang_packs": len(cls["shared_ui_lang"]),
            "other_packs": len(cls["shared_other"]),
            "direct_databins": direct_dbs,
        }

    # Inspect extra donor mod folders
    extras_report = []
    for raw_dir in extra_mod_dirs or []:
        p_in = Path(raw_dir)
        try:
            root, kind = _find_extra_mod_root(p_in, ver_folder)
            files = [
                f.relative_to(root).as_posix()
                for f in root.rglob("*")
                if f.is_file() and "__MACOSX" not in f.parts
            ]
            usable = [
                rel
                for rel in files
                if rel not in PROTECTED_META_FILES and not rel.endswith("_cures.ifs.res")
            ]
            total_b = sum((root / rel).stat().st_size for rel in usable)
            extras_report.append(
                {
                    "input_path": str(p_in),
                    "resolved_root": str(root),
                    "name": p_in.name,
                    "kind": kind,
                    "file_count": len(usable),
                    "size_mb": round(total_b / (1024 * 1024), 2),
                    "ok": True,
                }
            )
        except Exception as e:
            extras_report.append({"input_path": str(p_in), "name": p_in.name, "ok": False, "error": str(e)})

    return {
        "goc_version": goc_ver,
        "mod_version": mod_ver,
        "version_folder": ver_folder,
        "mod_heroes": mod_heroes,
        "shared": shared_info,
        "extras": extras_report,
    }


def build_custom_pack(
    goc_root: str,
    output_root: str,
    mod_root: Optional[str] = None,
    selected_hero_ids: Optional[List[int]] = None,
    include_shared_databins: bool = True,
    include_ui_lang: bool = True,
    include_direct_databins: bool = True,
    extra_mod_dirs: Optional[List[str]] = None,
    export_zip: bool = True,
    export_manifest: bool = True,
    clean_stray_files: bool = True,
    progress_cb: Optional[core.ProgressCallback] = None,
) -> Dict[str, Any]:
    """Build a custom full package (Resources/<ver>/ + Resources.zip + manifest.json)."""
    def emit(pct: int, stage: str, msg: str, level: str = "info") -> None:
        if progress_cb:
            progress_cb(pct, stage, msg, level)

    t0 = time.time()
    goc_dir, ver_folder = core.find_version_dir(Path(goc_root))
    goc_ver = core.read_version_txt(goc_dir)
    out_base = Path(output_root).resolve()
    out_ver_dir = out_base / "Resources" / ver_folder
    out_ver_dir.mkdir(parents=True, exist_ok=True)

    sel_heroes = sorted(set(int(x) for x in (selected_hero_ids or [])))
    sel_hero_set = set(sel_heroes)
    extra_dirs_in = [d for d in (extra_mod_dirs or []) if str(d).strip()]

    if not sel_heroes and not extra_dirs_in:
        raise ValueError("Vui lòng chọn ít nhất 1 tướng từ res mod hoặc thêm ít nhất 1 thư mục mod lẻ.")

    emit(5, "init", f"Khởi tạo gói mod tự chọn trên nền {goc_ver} ({len(sel_heroes)} tướng chọn lọc, {len(extra_dirs_in)} gói mod bổ sung)...", "info")

    # ---------------- Stage 1: Round-Trip Self-Test on Clean GOC ----------------
    emit(10, "roundtrip", "Đang chạy kiểm thử khứ hồi (round-trip) trên 3 bundle gốc sạch...", "info")
    gd, g_du, g_dcab, g_dpid = core.parse_dlc_bundle(goc_dir / "assetbundle/dlcconfig.assetbundle")
    gv, g_vu, g_vcab, g_vpid = core.parse_verif_bundle(goc_dir / "assetbundle/resourceverificationinfosetall.assetbundle")
    g_monos, g_pu, g_pcab = core.parse_packer_bundle(goc_dir / "assetbundle/resourcepackerinfosetall.assetbundle")

    if core.rebuild_serialized_file(g_dcab, {g_dpid: core.serialize_dlc(gd)}) != g_dcab:
        raise RuntimeError("Round-trip thất bại trên dlcconfig gốc!")
    if core.rebuild_serialized_file(g_vcab, {g_vpid: core.serialize_verif(gv)}) != g_vcab:
        raise RuntimeError("Round-trip thất bại trên resourceverificationinfosetall gốc!")
    if core.rebuild_serialized_file(g_pcab, {m["path_id"]: core.serialize_packer_mono(m) for m in g_monos.values()}) != g_pcab:
        raise RuntimeError("Round-trip thất bại trên resourcepackerinfosetall gốc!")
    emit(18, "roundtrip", "Kiểm thử khứ hồi 3/3 bundle gốc ĐẠT 100%.", "success")

    # ---------------- Stage 2: Selective Merge of 3 Core Bundles ----------------
    gm = g_monos["ResourcePackerInfoSetXML"]
    goc_pack_paths = {p["path"] for p in gm["packs"]}

    included_mod_packs: List[Dict[str, Any]] = []
    included_mod_pack_paths: Set[str] = set()
    mod_pack_disk_src: Dict[str, Path] = {}  # rel_path -> absolute source file
    merged_mod_pairs_paths: List[Tuple[str, str]] = []
    removed_zero_parents: Set[str] = set()
    emptied_skin_paths: Set[str] = set()
    lang_patches: Dict[int, int] = {}
    verif_zip_adds: Dict[str, int] = {}
    direct_override_files: Dict[str, Path] = {}  # rel -> src path
    dlc_override_map: Dict[int, List[str]] = {}  # skin_id -> path list
    mod_ver = None

    g_path_to_dlc_idx = {rp: i for i, (rp, _, _) in enumerate(gd["items"])}
    g_dlc_cfgs = {cid: [gd["items"][i][0] for i in rl] for cid, rl in gd["cfgs"]}

    # 2A. Process selected heroes from main res mod
    if sel_heroes and mod_root and Path(mod_root).exists():
        emit(24, "merge", f"Đang trích xuất dữ liệu cho {len(sel_heroes)} tướng đã chọn từ res mod...", "info")
        mod_dir, _ = core.find_version_dir(Path(mod_root))
        mod_ver = core.read_version_txt(mod_dir)
        md, _, _, _ = core.parse_dlc_bundle(mod_dir / "assetbundle/dlcconfig.assetbundle")
        mv, _, _, _ = core.parse_verif_bundle(mod_dir / "assetbundle/resourceverificationinfosetall.assetbundle")
        m_monos, _, _ = core.parse_packer_bundle(mod_dir / "assetbundle/resourcepackerinfosetall.assetbundle")
        mm = m_monos["ResourcePackerInfoSetXML"]

        _extra, all_mod_pack_paths = core._detect_mod_payload_dirs(goc_dir, mod_dir, mm["packs"], goc_pack_paths)
        cls = _classify_mod_packs(goc_dir, mod_dir, gm, mm, all_mod_pack_paths)

        # Pick ONLY KPM packs for selected heroes + enabled shared layers
        for hid in sel_heroes:
            for kp in cls["hero_packs"].get(hid, []):
                included_mod_pack_paths.add(kp)
        if include_shared_databins:
            included_mod_pack_paths |= cls["shared_databin"]
        if include_ui_lang:
            included_mod_pack_paths |= cls["shared_ui_lang"]
        # Always include common/other shared helper packs when heroes from res mod are selected
        included_mod_pack_paths |= cls["shared_other"]

        # Preserve exact MOD relative order for included mod packs
        for p in mm["packs"]:
            if p["path"] in included_mod_pack_paths:
                included_mod_packs.append(p)
                fp = mod_dir / p["path"]
                if fp.is_file():
                    mod_pack_disk_src[p["path"]] = fp

        # Collect parent-child edges involving included mod packs
        for a, b in mm["pairs"]:
            pa, pb = mm["packs"][a]["path"], mm["packs"][b]["path"]
            if pa in included_mod_pack_paths or pb in included_mod_pack_paths:
                merged_mod_pairs_paths.append((pa, pb))

        # Detect replaced zero-item parents ONLY for included mod packs!
        m_nonmod_by_path = {p["path"]: p for p in mm["packs"] if p["path"] not in all_mod_pack_paths}
        inc_child_to_mod_parent: Dict[str, Set[str]] = {}
        for pa, pb in merged_mod_pairs_paths:
            if pa in included_mod_pack_paths:
                inc_child_to_mod_parent.setdefault(pb, set()).add(pa)
        g_parent_to_children: Dict[str, Set[str]] = {}
        for a, b in gm["pairs"]:
            g_parent_to_children.setdefault(gm["packs"][a]["path"], set()).add(gm["packs"][b]["path"])

        inc_hashes = {h for p in included_mod_packs for h, _ in p["items"]}
        for p in gm["packs"]:
            path = p["path"]
            if path not in m_nonmod_by_path and not ({h for h, _ in p["items"]} & inc_hashes):
                if any(ch in inc_child_to_mod_parent for ch in g_parent_to_children.get(path, set())):
                    removed_zero_parents.add(path)

        # Emptied battle/skin packs ONLY for selected heroes!
        for p in gm["packs"]:
            path = p["path"]
            if path in m_nonmod_by_path and len(p["items"]) > 0 and len(m_nonmod_by_path[path]["items"]) == 0:
                hid = _hero_id_from_path(path)
                if hid in sel_hero_set:
                    emptied_skin_paths.add(path)

        # Language hash patches ONLY if include_ui_lang
        if include_ui_lang:
            lang_patches.update(core._detect_language_hash_patches(g_monos, m_monos, inc_hashes))

        # ZIP verification entries ONLY for included mod packs
        g_zip_paths = {p for p, _ in gv["zips"]}
        for zp, crc in mv["zips"]:
            if zp in included_mod_pack_paths and zp not in g_zip_paths:
                verif_zip_adds[zp] = crc

        # DLC config overrides ONLY for selected heroes!
        m_item_set = {rp for rp, _, _ in md["items"]}
        m_cfgs = {cid: [md["items"][i][0] for i in rl] for cid, rl in md["cfgs"]}
        for cid, g_paths in g_dlc_cfgs.items():
            if 10000 <= cid <= 99999 and (cid // 100) in sel_hero_set and cid in m_cfgs:
                m_paths = m_cfgs[cid]
                gs, ms = set(g_paths), set(m_paths)
                if ms - gs:
                    new_paths = [p for p in m_paths if p in g_path_to_dlc_idx]
                    for p in g_paths:
                        if p not in ms and p not in m_item_set:
                            new_paths.append(p)
                    dlc_override_map[cid] = new_paths

        # Direct Databin overrides (optional)
        if include_direct_databins:
            for item in core._detect_direct_databin_overrides(goc_dir, mod_dir, {p for p, _ in gv["dbs"]}):
                direct_override_files[item["path"]] = mod_dir / item["path"]

        emit(
            36,
            "merge",
            f"Đã lọc từ res mod: {len(included_mod_packs)} gói mod, {len(dlc_override_map)} DLC skin, {len(emptied_skin_paths)} pack skin làm rỗng.",
            "success",
        )

    # 2B. Process Extra Donor Mod Folders (direct-override OR KPM redirect)
    extra_kpm_applied = 0
    extra_direct_applied = 0
    for raw_extra in extra_dirs_in:
        root, kind = _find_extra_mod_root(Path(raw_extra), ver_folder)
        if kind == "direct":
            cnt = 0
            for fp in root.rglob("*"):
                if not fp.is_file() or "__MACOSX" in fp.parts:
                    continue
                rel = fp.relative_to(root).as_posix()
                if rel in PROTECTED_META_FILES or rel.endswith("_cures.ifs.res"):
                    continue
                direct_override_files[rel] = fp
                cnt += 1
            extra_direct_applied += cnt
            emit(42, "merge", f"Đã nạp gói mod ghi đè trực tiếp '{Path(raw_extra).name}': {cnt} file.", "success")
        elif kind == "kpm":
            # Merge all KPM packs from this extra folder too!
            emd, _, _, _ = core.parse_dlc_bundle(root / "assetbundle/dlcconfig.assetbundle")
            emv, _, _, _ = core.parse_verif_bundle(root / "assetbundle/resourceverificationinfosetall.assetbundle")
            em_monos, _, _ = core.parse_packer_bundle(root / "assetbundle/resourcepackerinfosetall.assetbundle")
            emm = em_monos["ResourcePackerInfoSetXML"]
            _ed, e_mod_paths = core._detect_mod_payload_dirs(goc_dir, root, emm["packs"], goc_pack_paths)
            for p in emm["packs"]:
                if p["path"] in e_mod_paths and p["path"] not in included_mod_pack_paths:
                    included_mod_pack_paths.add(p["path"])
                    included_mod_packs.append(p)
                    if (root / p["path"]).is_file():
                        mod_pack_disk_src[p["path"]] = root / p["path"]
                    extra_kpm_applied += 1
            for a, b in emm["pairs"]:
                pa, pb = emm["packs"][a]["path"], emm["packs"][b]["path"]
                if pa in e_mod_paths or pb in e_mod_paths:
                    merged_mod_pairs_paths.append((pa, pb))
            g_zip_paths = {p for p, _ in gv["zips"]}
            for zp, crc in emv["zips"]:
                if zp in e_mod_paths and zp not in g_zip_paths:
                    verif_zip_adds[zp] = crc
            em_cfgs = {cid: [emd["items"][i][0] for i in rl] for cid, rl in emd["cfgs"]}
            for cid, g_paths in g_dlc_cfgs.items():
                if cid in em_cfgs and (set(em_cfgs[cid]) - set(g_paths)):
                    dlc_override_map[cid] = [p for p in em_cfgs[cid] if p in g_path_to_dlc_idx]
            emit(44, "merge", f"Đã nạp gói mod KPM bổ sung '{Path(raw_extra).name}': {len(e_mod_paths)} gói.", "success")

    # 2B-bis. Anti-Desync Guard ("Chống Trận Ảo")
    emit(46, "merge", "Đang chạy bộ lọc Chống Trận Ảo (quét logic Actions XML, ActorInfo & MSES Databin)...", "info")
    dg_res = desync_guard.sanitize_mod_packs_against_desync(
        goc_dir=goc_dir,
        gm_packs=gm["packs"],
        mod_packs=included_mod_packs,
        read_pack_bytes_fn=lambda kp: mod_pack_disk_src[kp].read_bytes() if (kp in mod_pack_disk_src and mod_pack_disk_src[kp].is_file()) else None,
        selected_hero_ids=sel_hero_set if sel_hero_set else None,
        row_merge_databins=True,
    )
    dropped_desync = dg_res["dropped_pack_paths"]
    merged_databin_raw = dg_res["merged_databin_raw"]
    dg_stats = dg_res["stats"]
    if dropped_desync:
        included_mod_pack_paths -= dropped_desync
        included_mod_packs = [p for p in included_mod_packs if p["path"] not in dropped_desync]
        for dp in dropped_desync:
            mod_pack_disk_src.pop(dp, None)
            verif_zip_adds.pop(dp, None)
        emit(
            48,
            "merge",
            f"Chống Trận Ảo: chặn {len(dg_stats['blocked_gameplay_databins'])} Databin chỉ số cũ, trộn MSES {len(dg_stats['row_merged_databins'])} bảng, loại {dg_stats['dropped_desync_xmls']}/{dg_stats['checked_action_xmls']} XML lệch logic.",
            "success",
        )

    # 2C. Build merged dlcconfig.assetbundle
    merged_cfgs = []
    for cid, grl in gd["cfgs"]:
        if cid in dlc_override_map:
            merged_cfgs.append((cid, [g_path_to_dlc_idx[p] for p in dlc_override_map[cid]]))
        else:
            merged_cfgs.append((cid, grl))
    merged_dlc = dict(gd)
    merged_dlc["cfgs"] = merged_cfgs
    dlc_cab_name = next(iter(g_du["files"].keys()))
    new_dlc_bytes = core.pack_aov_unityfs(
        dlc_cab_name,
        core.rebuild_serialized_file(g_dcab, {g_dpid: core.serialize_dlc(merged_dlc)}),
        g_du["unity_ver"],
        g_du["unity_rev"],
    )

    # 2D. Build merged resourcepackerinfosetall.assetbundle
    inc_hashes = {h for p in included_mod_packs for h, _ in p["items"]}
    kept_nonmod_packs = []
    removed_overlap_packs = 0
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
        # If ALL or partial items of a hero battle_base pack are overridden AND it was removed in res mod -> check by overlap
        # Remove pack if 100% of its non-empty items are now in included_mod_packs (and not Databin/AssetRefs/Actions)
        is_container = path in ("Databin/Client/", "AssetRefs/") or path.endswith(".pkg.bytes")
        if gh and not is_container and (gh & inc_hashes):
            hid = _hero_id_from_path(path)
            if (hid in sel_hero_set and "_battle_base" in path) or gh.issubset(inc_hashes):
                removed_overlap_packs += 1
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
    for nm, lm_orig in g_monos.items():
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

    packer_cab_name = next(iter(g_pu["files"].keys()))
    new_packer_bytes = core.pack_aov_unityfs(
        packer_cab_name,
        core.rebuild_serialized_file(g_pcab, packer_repls),
        g_pu["unity_ver"],
        g_pu["unity_rev"],
    )

    # 2E. Build merged resourceverificationinfosetall.assetbundle
    merged_zips = list(gv["zips"]) + list(verif_zip_adds.items())

    # Compute exact signed CRC32 for any Databin overridden via included KPM ZIP OR direct extra override!
    kpm_db_crc: Dict[str, int] = {}
    gp_db = next((p for p in gm["packs"] if p["path"] == "Databin/Client/"), None)
    if gp_db:
        h_to_mp = {h: p["path"] for p in included_mod_packs for h, _ in p["items"]}
        for h, _ in gp_db["items"]:
            mp = h_to_mp.get(h)
            if mp and mp in mod_pack_disk_src:
                fp = mod_pack_disk_src[mp]
                if fp.read_bytes()[:4] == b"PK\x03\x04":
                    with zipfile.ZipFile(fp) as zf:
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
            merged_dbs.append((path, core.scrc32(direct_override_files[path].read_bytes())))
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
    verif_cab_name = next(iter(g_vu["files"].keys()))
    new_verif_bytes = core.pack_aov_unityfs(
        verif_cab_name,
        core.rebuild_serialized_file(g_vcab, {g_vpid: core.serialize_verif(merged_verif)}),
        g_vu["unity_ver"],
        g_vu["unity_rev"],
    )
    emit(54, "merge", f"Hợp nhất xong 3 bundle chỉ mục (cập nhật {updated_db_cnt} CRC32 Databin, thêm {len(verif_zip_adds)} ZIP xác thực).", "success")

    # ---------------- Stage 3: Sync Clean Output Directory ----------------
    emit(58, "sync", f"Đang xuất tài nguyên sạch sang {out_ver_dir}...", "info")
    merged_map = {
        "assetbundle/dlcconfig.assetbundle": new_dlc_bytes,
        "assetbundle/resourcepackerinfosetall.assetbundle": new_packer_bytes,
        "assetbundle/resourceverificationinfosetall.assetbundle": new_verif_bytes,
    }
    merged_map.update(merged_databin_raw)

    desired: Dict[str, Path] = {}
    for p in goc_dir.rglob("*"):
        if p.is_file():
            rel = p.relative_to(goc_dir).as_posix()
            if rel not in merged_map:
                desired[rel] = p

    for rel, src in direct_override_files.items():
        if rel not in merged_map:
            desired[rel] = src

    for rel, src in mod_pack_disk_src.items():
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
    for idx, (rel, src) in enumerate(sorted(desired.items()), start=1):
        dst = out_ver_dir / rel
        need = True
        if dst.is_file() and dst.stat().st_size == src.stat().st_size:
            if core.sha256_file(dst) == core.sha256_file(src):
                need = False
        if need:
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)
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

    # ---------------- Stage 4: Full Post-Build Integrity Audit ----------------
    emit(82, "verify", "Đang kiểm định toàn vẹn gói mod tự chọn...", "info")
    o_monos, o_pu, _ = core.parse_packer_bundle(out_ver_dir / "assetbundle/resourcepackerinfosetall.assetbundle")
    ov, o_vu, _, _ = core.parse_verif_bundle(out_ver_dir / "assetbundle/resourceverificationinfosetall.assetbundle")
    od, o_du, _, _ = core.parse_dlc_bundle(out_ver_dir / "assetbundle/dlcconfig.assetbundle")
    om = o_monos["ResourcePackerInfoSetXML"]

    o_mod_packs = [p for p in om["packs"] if p["path"] in included_mod_pack_paths]
    o_nonmod_packs = [p for p in om["packs"] if p["path"] not in included_mod_pack_paths]

    # Verify 0 HashCode collisions between mod and non-mod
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

    # Verify all mod files exist on disk
    for p in o_mod_packs:
        if not (out_ver_dir / p["path"]).is_file():
            raise RuntimeError(f"Thiếu file mod trên đĩa: {p['path']}")

    # Verify 234/234 AllDatabinVerificationInfo CRC32 match actual loaded bytes
    o_mod_dbs = core._read_mod_databin_overrides(out_ver_dir, gm["packs"], o_mod_packs)
    for path, exp_crc in ov["dbs"]:
        base = Path(path).name.lower()
        actual = o_mod_dbs[base][2] if base in o_mod_dbs else core.scrc32((out_ver_dir / path).read_bytes())
        if actual != exp_crc:
            raise RuntimeError(f"Lệch CRC32 Databin tại {path}: actual={actual} vs expected={exp_crc}")

    audit = {
        "total_files": len(all_expected),
        "selected_heroes": len(sel_heroes),
        "mod_packs": len(o_mod_packs),
        "nonmod_packs": len(o_nonmod_packs),
        "hash_collisions": 0,
        "edges": len(om["pairs"]),
        "verif_databins_ok": len(ov["dbs"]),
        "verif_zips": len(ov["zips"]),
        "dlc_swapped_skins": len(dlc_override_map),
        "extra_direct_files": extra_direct_applied,
        "extra_kpm_packs": extra_kpm_applied,
        "desync_guard": dg_stats,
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

    # ---------------- Stage 5: Full Resources.zip + manifest.json ----------------
    zip_info = None
    if export_zip:
        emit(90, "package", "Đang đóng gói Resources.zip đầy đủ...", "info")
        zip_path = out_base / "Resources.zip"
        zip_tmp = out_base / "Resources.zip.tmp"
        all_files = sorted(p for p in out_ver_dir.rglob("*") if p.is_file())
        with zipfile.ZipFile(zip_tmp, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=1) as zf:
            for p in all_files:
                zf.write(p, p.relative_to(out_ver_dir.parent).as_posix())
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
            "mode": "custom_selective_pack",
            "target_version": goc_ver,
            "source_mod_version": mod_ver,
            "version_folder": ver_folder,
            "selected_heroes": [
                {"hero_id": hid, "name": hero_tools.HERO_CATALOG.get(hid, (str(hid), ""))[0]}
                for hid in sel_heroes
            ],
            "options": {
                "include_shared_databins": include_shared_databins,
                "include_ui_lang": include_ui_lang,
                "include_direct_databins": include_direct_databins,
                "extra_mod_dirs": extra_dirs_in,
            },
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

    # Update project.json if building into a project folder (or always persist config for easy reopen)
    create_or_save_project(
        str(out_base.parent),
        out_base.name,
        config={
            "status": "built",
            "goc_dir": goc_root,
            "mod_dir": mod_root or "",
            "selected_hero_ids": sel_heroes,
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

    emit(100, "done", f"Hoàn tất tạo gói Mod tự chọn trong {elapsed}s!", "success")
    return {
        "ok": True,
        "elapsed_sec": elapsed,
        "output_dir": str(out_base),
        "output_version_dir": str(out_ver_dir),
        "audit": audit,
        "zip": zip_info,
        "manifest": manifest_path,
    }
