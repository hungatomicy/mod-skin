"""
Hero Inspector & Single-Hero Mod Workbench backend (pure Python stdlib, zero external deps).
Reuses core.py parsers to inspect any hero across all 5 resource layers:
  1. Skins & DLC paths (dlcconfig.assetbundle)
  2. AssetBundles & parent-child dependencies (resourcepackerinfosetall.assetbundle)
  3. Action ZIP entries & XML inspection/repacking (Actor_<ID>_Actions.pkg.bytes)
  4. AssetRef, Actor Infos & Verification CrcXor (resourceverificationinfosetall.assetbundle)
  5. Ready-to-edit Hero Workspace export following README.md Section 3 & 12.
"""

from __future__ import annotations

import json
import re
import shutil
import struct
import threading
import zipfile
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import core
import mses_databin
import zstd_codec

_OFFICIAL_CATALOG_CACHE: Dict[str, Dict[str, Any]] = {}
_DLC_BUNDLE_CACHE: Dict[Tuple[str, int, int], Any] = {}
_CACHE_LOCK = threading.Lock()


def _load_dlc_cached(dlc_fp: Path) -> Any:
    st = dlc_fp.stat()
    ck = (str(dlc_fp.resolve()), st.st_mtime_ns, st.st_size)
    with _CACHE_LOCK:
        hit = _DLC_BUNDLE_CACHE.get(ck)
        if hit is not None:
            return hit
    gd, _, _, _ = core.parse_dlc_bundle(dlc_fp)
    with _CACHE_LOCK:
        if len(_DLC_BUNDLE_CACHE) > 6:
            _DLC_BUNDLE_CACHE.clear()
        _DLC_BUNDLE_CACHE[ck] = gd
    return gd


def load_official_skin_catalog(goc_dir: Path) -> Dict[str, Any]:
    """
    Decode official Garena VN hero & skin names + pic_ids directly from `res goc`:
      - `Databin/Client/Actor/heroSkin.bytes`
      - `Languages/VN_Garena_VN/languageMap_Xls.txt` + `languageMap.txt`
    Cached per `goc_dir` path (runs once in ~0.15s).
    """
    key = str(goc_dir.resolve())
    if key in _OFFICIAL_CATALOG_CACHE:
        return _OFFICIAL_CATALOG_CACHE[key]

    result: Dict[str, Any] = {"hero_names": {}, "skins": {}, "skin_names": {}}
    hs_fp = goc_dir / "Databin/Client/Actor/heroSkin.bytes"
    if not hs_fp.is_file() or not zstd_codec.is_available():
        return result

    try:
        lang: Dict[str, str] = {}
        # Load EN fallback first, then VN overrides so EN fills any blank VN keys
        for fn in (
            "Languages/EN_Garena_VN/languageMap_Xls.txt",
            "Languages/EN_Garena_VN/languageMap.txt",
            "Languages/VN_Garena_VN/languageMap_Xls.txt",
            "Languages/VN_Garena_VN/languageMap.txt",
        ):
            lfp = goc_dir / fn
            if not lfp.is_file():
                continue
            dec, _ = zstd_codec.decompress_aov_bytes(lfp.read_bytes())
            txt = dec.decode("utf-8-sig", errors="replace")
            for line in txt.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
                if " = " in line:
                    lk, lv = line.split(" = ", 1)
                    lv_s = lv.strip()
                    if lv_s and not lv_s.startswith("[ex]"):
                        lang[lk.strip()] = lv_s

        # Load dlcconfig skin IDs so skins that already ship full 3D models & effects in res goc
        # (e.g. Tachi Benimaru #54211, Bolt Baron Veldora #59804, Ilumia Shuna #13615, etc.)
        # are NEVER hidden merely because Garena VN left their languageMap string blank!
        dlc_sids: set = set()
        dlc_fp = goc_dir / "assetbundle/dlcconfig.assetbundle"
        if dlc_fp.is_file():
            try:
                gd_cat = _load_dlc_cached(dlc_fp)
                for cid, _rl in gd_cat.get("cfgs", []):
                    if 10000 <= cid <= 99999:
                        dlc_sids.add(cid)
            except Exception:
                pass

        # Curated fallback names for 1.64.1 shipped collab/new skins whose VN languageMap is blank
        _KNOWN_UNNAMED_SKINS: Dict[int, str] = {
            54211: "Benimaru (Slime)",
            59804: "Veldora (Slime)",
            59805: "Thiên Phủ Vô Song",
            13615: "Shuna (Slime)",
            53613: "Aoi Skin #13 (Mới)",
            11122: "Violet Skin #22 (Mới)",
            52016: "Veres Skin #16 (Mới)",
            52417: "Capheny Skin #17 (Mới)",
            56803: "Ming Skin #3 (Mới)",
        }

        # Also load HeroSkinShop.bytes to identify official Garena VN published skins
        # (filters out unreleased/cancelled draft slots like Tachi #54208 & Bolt Baron #59803,
        # and restores 8 real early skins whose names are empty in heroSkin.bytes).
        shop_sids: set = set()
        shop_fallback_names: Dict[int, str] = {}
        shop_fp = goc_dir / "Databin/Client/Shop/HeroSkinShop.bytes"
        if shop_fp.is_file():
            try:
                shop_dec, _ = zstd_codec.decompress_aov_bytes(shop_fp.read_bytes())
                shop_tbl = mses_databin.parse_mses(shop_dec)
                for sr in shop_tbl["recs"]:
                    if len(sr) < 16:
                        continue
                    s_sid, _s_hid = struct.unpack_from("<II", sr, 0)
                    shop_sids.add(s_sid)
                    s_hname_b, so = mses_databin._read_len_str(sr, 8)
                    if so + 4 > len(sr):
                        continue
                    s_slot = struct.unpack_from("<I", sr, so)[0]
                    s_name_b, so = mses_databin._read_len_str(sr, so + 4)
                    if s_slot == 0:
                        continue
                    s_nk = s_name_b.decode("utf-8", errors="replace").rstrip("\x00").strip()
                    s_nv = lang.get(s_nk, "").replace("\xa0", " ").strip()
                    if (
                        s_nv
                        and not s_nv.startswith("[ex]")
                        and s_nv not in ("经典", "Original", "Dùng để giữ chỗ", "Trang phục mới")
                    ):
                        # Strip leading hero name prefix if present (e.g. "Krixi Công Chúa Bướm" -> "Công Chúa Bướm")
                        s_hk = s_hname_b.decode("utf-8", errors="replace").rstrip("\x00").strip()
                        s_hv = lang.get(s_hk, "").replace("\xa0", " ").strip()
                        if s_hv and s_nv.lower().startswith(s_hv.lower() + " "):
                            s_nv = s_nv[len(s_hv) + 1:].strip()
                        if s_nv:
                            shop_fallback_names[s_sid] = s_nv
            except Exception:
                pass

        hs_dec, _ = zstd_codec.decompress_aov_bytes(hs_fp.read_bytes())
        tbl = mses_databin.parse_mses(hs_dec)
        hero_names: Dict[int, str] = {}
        skins: Dict[int, Dict[str, Any]] = {}
        skin_names: Dict[str, str] = {}

        for r in tbl["recs"]:
            if len(r) < 16:
                continue
            sid, hid = struct.unpack_from("<II", r, 0)
            hname_b, o = mses_databin._read_len_str(r, 8)
            if o + 4 > len(r):
                continue
            slot = struct.unpack_from("<I", r, o)[0]
            sname_b, o = mses_databin._read_len_str(r, o + 4)
            picid_b, _ = mses_databin._read_len_str(r, o)

            hk = hname_b.decode("utf-8", errors="replace").rstrip("\x00").strip()
            sk = sname_b.decode("utf-8", errors="replace").rstrip("\x00").strip()
            pic_id = picid_b.decode("utf-8", errors="replace").rstrip("\x00").strip()

            hn = lang.get(hk, "").replace("\xa0", " ").strip()
            sn = lang.get(sk, "").replace("\xa0", " ").strip()

            if hn and not hn.startswith("[ex]") and hid not in hero_names:
                hero_names[hid] = hn

            bad_hs = (not sn) or sn.startswith("[ex]") or sn.isdigit()
            clean_sn = "" if bad_hs else sn
            if not clean_sn and sid in shop_fallback_names:
                clean_sn = shop_fallback_names[sid]
            if not clean_sn and sid in _KNOWN_UNNAMED_SKINS:
                clean_sn = _KNOWN_UNNAMED_SKINS[sid]
            if slot == 0 and not clean_sn:
                clean_sn = "Mặc định"

            in_shop = (slot == 0) or (not shop_sids) or (sid in shop_sids)
            is_evo_dup = (hid < 700 and slot >= 30)
            in_dlc = (slot == 0) or (sid in dlc_sids)
            if not clean_sn and in_shop and in_dlc and not is_evo_dup:
                clean_sn = f"Trang phục #{slot}"
            unreleased = (not clean_sn) or (slot > 0 and not in_shop) or is_evo_dup

            skins[sid] = {
                "skin_id": sid,
                "hero_id": hid,
                "slot": slot,
                "name": clean_sn,
                "pic_id": pic_id,
                "in_shop": in_shop,
                "unreleased": unreleased,
            }
            if clean_sn:
                skin_names[str(sid)] = clean_sn

        result = {"hero_names": hero_names, "skins": skins, "skin_names": skin_names}
        _OFFICIAL_CATALOG_CACHE[key] = result
    except Exception:
        pass
    return result

# Official AoV / Lien Quan Mobile Hero ID -> (Display Name, CDN slug)
HERO_CATALOG: Dict[int, Tuple[str, str]] = {
    105: ("Toro", "toro"),
    106: ("Krixi", "krixi"),
    107: ("Zephys", "zephys"),
    108: ("Gildur", "gildur"),
    109: ("Veera", "veera"),
    110: ("Kahlii", "kahlii"),
    111: ("Violet", "violet"),
    112: ("Yorn", "yorn"),
    113: ("Chaugnar", "chaugnar"),
    114: ("Omega", "omega"),
    115: ("Jinna", "jinna"),
    116: ("Butterfly", "butterfly"),
    117: ("Ormarr", "ormarr"),
    118: ("Alice", "alice"),
    119: ("Mganga", "mganga"),
    120: ("Mina", "mina"),
    121: ("Marja", "marja"),
    123: ("Maloch", "maloch"),
    124: ("Ignis", "ignis"),
    126: ("Arduin", "arduin"),
    127: ("Azzen'Ka", "azzenka"),
    128: ("Lữ Bố", "lu-bo"),
    129: ("Triệu Vân", "trieu-van"),
    130: ("Airi", "airi"),
    131: ("Murad", "murad"),
    132: ("Hayate", "hayate"),
    133: ("Valhein", "valhein"),
    134: ("Skud", "skud"),
    135: ("Thane", "thane"),
    136: ("Ilumia", "ilumia"),
    137: ("Paine", "paine"),
    139: ("Kil'Groth", "kilgroth"),
    140: ("Superman", "superman"),
    141: ("Lauriel", "lauriel"),
    142: ("Natalya", "natalya"),
    144: ("Taara", "taara"),
    146: ("Zill", "zill"),
    148: ("Preyta", "preyta"),
    149: ("Xeniel", "xeniel"),
    150: ("Nakroth", "nakroth"),
    152: ("Điêu Thuyền", "dieu-thuyen"),
    153: ("Kaine", "kaine"),
    154: ("Yena", "yena"),
    156: ("Aleister", "aleister"),
    157: ("Raz", "raz"),
    159: ("Dolia", "dolia"),
    162: ("Kriknak", "kriknak"),
    163: ("Ryoma", "ryoma"),
    166: ("Arthur", "arthur"),
    167: ("Ngộ Không", "ngo-khong"),
    168: ("Lumburr", "lumburr"),
    169: ("Slimz", "slimz"),
    170: ("Moren", "moren"),
    171: ("Cresht", "cresht"),
    173: ("Fennik", "fennik"),
    174: ("Stuart", "stuart"),
    175: ("Grakk", "grakk"),
    177: ("Lindis", "lindis"),
    180: ("Max", "max"),
    184: ("Helen", "helen"),
    186: ("TeeMee", "teemee"),
    187: ("Arum", "arum"),
    189: ("Krizzix", "krizzix"),
    190: ("Tulen", "tulen"),
    191: ("Rouie", "rouie"),
    192: ("Celica", "celica"),
    193: ("Amily", "amily"),
    194: ("Wiro", "wiro"),
    195: ("Enzo", "enzo"),
    196: ("Elsu", "elsu"),
    199: ("Eland'orr", "elandorr"),
    206: ("Charlotte", "charlotte"),
    501: ("Tel'Annas", "telannas"),
    502: ("Astrid", "astrid"),
    503: ("Zuka", "zuka"),
    504: ("Wonder Woman", "wonder-woman"),
    505: ("Baldum", "baldum"),
    506: ("Omen", "omen"),
    507: ("The Flash", "the-flash"),
    508: ("Wisp", "wisp"),
    509: ("Y'bneth", "ybneth"),
    510: ("Liliana", "liliana"),
    511: ("Ata", "ata"),
    512: ("Rourke", "rourke"),
    513: ("Zata", "zata"),
    514: ("Roxie", "roxie"),
    515: ("Richter", "richter"),
    518: ("Quillen", "quillen"),
    519: ("Annette", "annette"),
    520: ("Veres", "veres"),
    521: ("Florentino", "florentino"),
    522: ("Errol", "errol"),
    523: ("D'Arcy", "darcy"),
    524: ("Capheny", "capheny"),
    525: ("Zip", "zip"),
    526: ("Ishar", "ishar"),
    527: ("Sephera", "sephera"),
    528: ("Qi", "qi"),
    529: ("Volkath", "volkath"),
    530: ("Dirak", "dirak"),
    531: ("Keera", "keera"),
    532: ("Thorne", "thorne"),
    533: ("Laville", "laville"),
    534: ("Dextra", "dextra"),
    535: ("Sinestrea", "sinestrea"),
    536: ("Aoi", "aoi"),
    537: ("Allain", "allain"),
    538: ("Iggy", "iggy"),
    539: ("Lorion", "lorion"),
    540: ("Bright", "bright"),
    541: ("Bonnie", "bonnie"),
    542: ("Tachi", "tachi"),
    543: ("Aya", "aya"),
    544: ("Yan", "yan"),
    545: ("Yue", "yue"),
    546: ("Teeri", "teeri"),
    548: ("Bijan", "bijan"),
    563: ("Heino", "heino"),
    567: ("Erin", "erin"),
    568: ("Ming", "ming"),
    577: ("Dyadia", "dyadia"),
    582: ("Flowborn (Pháp Sư)", "flowborn"),
    584: ("Flowborn (Xạ Thủ)", "flowborn"),
    589: ("Evita", "evita"),
    593: ("Tamyn", "tamyn"),
    595: ("Edras", "edras"),
    596: ("Goverra", "goverra"),
    597: ("Biron", "biron"),
    598: ("Bolt Baron", "bolt-baron"),
    599: ("Billow", "billow"),
}


def _hero_display(hero_id: int, codename: str) -> Tuple[str, str]:
    if hero_id in HERO_CATALOG:
        return HERO_CATALOG[hero_id]
    fallback = codename.split("_", 1)[1] if "_" in codename else codename
    slug = re.sub(r"[^a-z0-9]+", "-", fallback.lower()).strip("-")
    return fallback, slug


def _inspect_wrapper(raw: bytes) -> Dict[str, Any]:
    """Inspect binary header (Zstd 22 4A 00 EF, Encrypted 22 4A 67 00, XML, or other)."""
    if len(raw) >= 13 and raw[:4] == b"\x22\x4a\x00\xef":
        usz = struct.unpack_from("<I", raw, 4)[0]
        dict_id = None
        if raw[8:12] == b"\x28\xb5\x2f\xfd":
            fhd = raw[12]
            single_seg = (fhd >> 5) & 1
            dict_flag = fhd & 3
            pos = 13 + (0 if single_seg else 1)
            if dict_flag == 1 and len(raw) >= pos + 1:
                dict_id = hex(raw[pos])
            elif dict_flag == 2 and len(raw) >= pos + 2:
                dict_id = hex(struct.unpack_from("<H", raw, pos)[0])
            elif dict_flag == 3 and len(raw) >= pos + 4:
                dict_id = hex(struct.unpack_from("<I", raw, pos)[0])
        return {
            "format": "Zstd (22 4A 00 EF)",
            "plain_text": False,
            "compressed_bytes": len(raw),
            "uncompressed_bytes": usz,
            "dict_id": dict_id,
        }
    if len(raw) >= 8 and raw[:4] == b"\x22\x4a\x67\x00":
        usz = struct.unpack_from("<I", raw, 4)[0]
        return {
            "format": "Encrypted (22 4A 67 00)",
            "plain_text": False,
            "compressed_bytes": len(raw),
            "uncompressed_bytes": usz,
            "dict_id": None,
        }
    # Check if readable XML / UTF-8 text
    sample = raw[:256].lstrip(b"\xef\xbb\xbf \t\r\n")
    if sample.startswith(b"<") or sample.startswith(b"<?xml"):
        return {
            "format": "XML rõ (Plain UTF-8)",
            "plain_text": True,
            "compressed_bytes": len(raw),
            "uncompressed_bytes": len(raw),
            "dict_id": None,
        }
    return {
        "format": f"Binary ({raw[:4].hex()})",
        "plain_text": False,
        "compressed_bytes": len(raw),
        "uncompressed_bytes": len(raw),
        "dict_id": None,
    }


def _hero_skin_range(hero_id: int) -> Tuple[int, int]:
    return hero_id * 100, hero_id * 100 + 99


def _matches_hero_bundle(path: str, hero_id: int, codename_lower: str) -> bool:
    """Check if an assetbundle/resource path belongs to hero_id."""
    pl = path.lower()
    hid_str = str(hero_id)
    # Match /<hero_id>_ (e.g. /544_painter_battle_base.assetbundle, /544_assetref.bytes)
    if re.search(rf"(^|/){hid_str}_", pl):
        return True
    # Match /<hero_id><skin_idx>_ (e.g. /5443_painter_battle.assetbundle, /54400_icon.assetbundle, /11123_sunshangxiang)
    if re.search(rf"(^|/)({hid_str}\d{{1,2}})_", pl):
        # Guard against short hero_id matching unrelated longer hero_id (only match skin/icon/bg folders)
        if any(k in pl for k in ("/skin/", "/icon/hero/", "/bg_", "_skin_", "heromovie_", "personalbuttoneffect_")):
            return True
    # Match bg_<name>_<hero_id>
    short_name = codename_lower.split("_", 1)[1] if "_" in codename_lower else codename_lower
    if short_name and len(short_name) >= 3 and f"_{short_name}_" in pl and f"/{hid_str}" in pl:
        return True
    if f"actor_{hid_str}_" in pl:
        return True
    return False


def list_heroes(goc_root: str, mod_root: Optional[str] = None) -> Dict[str, Any]:
    """List all heroes found in res goc with skin counts and mod status."""
    goc_dir, ver_folder = core.find_version_dir(Path(goc_root))
    goc_ver = core.read_version_txt(goc_dir)

    gd = _load_dlc_cached(goc_dir / "assetbundle/dlcconfig.assetbundle")
    dlc_by_hero: Dict[int, List[int]] = {}
    for cid, _rl in gd["cfgs"]:
        if 10000 <= cid <= 99999:
            hid = cid // 100
            dlc_by_hero.setdefault(hid, []).append(cid)

    modded_heroes = set()
    mod_ver = None
    if mod_root and Path(mod_root).exists():
        try:
            mod_dir, _ = core.find_version_dir(Path(mod_root))
            mod_ver = core.read_version_txt(mod_dir)
            md, _, _, _ = core.parse_dlc_bundle(mod_dir / "assetbundle/dlcconfig.assetbundle")
            g_cfgs = {cid: {gd["items"][i][0] for i in rl} for cid, rl in gd["cfgs"]}
            m_cfgs = {cid: {md["items"][i][0] for i in rl} for cid, rl in md["cfgs"]}
            for cid, ms in m_cfgs.items():
                if 10000 <= cid <= 99999 and cid in g_cfgs and (ms - g_cfgs[cid]):
                    modded_heroes.add(cid // 100)
        except Exception:
            pass

    actions_dir = goc_dir / "Ages/Prefab_Characters/Prefab_Hero"
    official_cat = load_official_skin_catalog(goc_dir)
    official_hero_names = official_cat.get("hero_names", {})
    official_skins_map = official_cat.get("skins", {})
    heroes = []
    for p in sorted(actions_dir.glob("Actor_*_Actions.pkg.bytes")):
        m = re.match(r"Actor_(\d+)_Actions\.pkg\.bytes$", p.name)
        if not m:
            continue
        hid = int(m.group(1))
        codename = f"{hid}_Hero"
        entry_count = 0
        try:
            with zipfile.ZipFile(p) as zf:
                nl = zf.namelist()
                entry_count = len(nl)
                if nl and "/" in nl[0]:
                    codename = nl[0].split("/", 1)[0]
        except Exception:
            pass
        skins = sorted(dlc_by_hero.get(hid, []))
        released_skins = [
            sid for sid in skins
            if not official_skins_map.get(sid, {}).get("unreleased", False)
            and (sid == hid * 100 or bool(official_skins_map.get(sid, {}).get("name")))
        ]
        non_default_released = [sid for sid in released_skins if sid > hid * 100 and (sid % 100) < 33]
        if not non_default_released:
            non_default_released = [sid for sid in released_skins if sid > hid * 100]
        newest_skin_id = non_default_released[-1] if non_default_released else None
        disp_name, slug = _hero_display(hid, codename)
        off_hn = official_hero_names.get(hid, "")
        if off_hn and off_hn.upper() != "EX" and hid not in (582, 584):
            disp_name = off_hn
            if hid not in HERO_CATALOG:
                slug = re.sub(r"[^a-z0-9]+", "-", disp_name.lower()).strip("-") or slug
        heroes.append(
            {
                "hero_id": hid,
                "name": disp_name,
                "slug": slug,
                "codename": codename,
                "action_count": entry_count,
                "skin_count": len(skins),
                "released_skin_count": len(released_skins),
                "skin_ids": skins,
                "released_skin_ids": released_skins,
                "newest_skin_id": newest_skin_id,
                "modded_in_res_mod": hid in modded_heroes,
            }
        )

    heroes.sort(key=lambda x: x["hero_id"])
    return {
        "goc_version": goc_ver,
        "mod_version": mod_ver,
        "version_folder": ver_folder,
        "total_heroes": len(heroes),
        "modded_count": sum(1 for h in heroes if h["modded_in_res_mod"]),
        "heroes": heroes,
        "skin_names": official_cat.get("skin_names", {}),
    }


def inspect_hero(goc_root: str, hero_id: int, mod_root: Optional[str] = None, fast: bool = False) -> Dict[str, Any]:
    """Full 5-layer forensic inspection of a single hero (or fast skin-list mode for instant mobile sheet loading)."""
    goc_dir, ver_folder = core.find_version_dir(Path(goc_root))
    goc_ver = core.read_version_txt(goc_dir)

    actions_rel = f"Ages/Prefab_Characters/Prefab_Hero/Actor_{hero_id}_Actions.pkg.bytes"
    rapid_rel = f"Ages/Prefab_Characters/Prefab_Hero/Actor_{hero_id}_RapidActions.pkg.bytes"
    assetref_rel = f"AssetRefs/Hero/{hero_id}_AssetRef.bytes"
    infos_rel = f"Prefab_Characters/Actor_{hero_id}_Infos.pkg.bytes"

    actions_path = goc_dir / actions_rel
    if not actions_path.is_file():
        raise FileNotFoundError(f"Không tìm thấy {actions_rel} cho tướng ID {hero_id}")

    # Fast mode: only cached dlcconfig + cached official VN skin catalog (<5ms, 0 MB RAM spike on iOS!)
    if fast:
        gd = _load_dlc_cached(goc_dir / "assetbundle/dlcconfig.assetbundle")
        official_cat = load_official_skin_catalog(goc_dir)
        official_skins = official_cat.get("skins", {})
        official_hero_names = official_cat.get("hero_names", {})
        lo, hi = _hero_skin_range(hero_id)
        skins = []
        for cid, grl in gd["cfgs"]:
            if lo <= cid <= hi:
                g_paths = [gd["items"][i][0] for i in grl]
                oskin = official_skins.get(cid, {})
                skins.append(
                    {
                        "skin_id": cid,
                        "skin_slot": cid - lo,
                        "skin_name": oskin.get("name", ""),
                        "pic_id": oskin.get("pic_id", ""),
                        "in_shop": bool(oskin.get("in_shop", True)),
                        "unreleased": bool(oskin.get("unreleased", False)),
                        "goc_paths": g_paths,
                        "mod_added": [],
                        "mod_removed": [],
                        "is_modded": False,
                    }
                )
        skins.sort(key=lambda x: x["skin_id"])
        codename = f"{hero_id}_Hero"
        try:
            with zipfile.ZipFile(actions_path) as zf:
                nl = zf.namelist()
                if nl and "/" in nl[0]:
                    codename = nl[0].split("/", 1)[0]
        except Exception:
            pass
        disp_name, slug = _hero_display(hero_id, codename)
        off_hn = official_hero_names.get(hero_id, "")
        if off_hn and off_hn.upper() != "EX" and hero_id not in (582, 584):
            disp_name = off_hn
            if hero_id not in HERO_CATALOG:
                slug = re.sub(r"[^a-z0-9]+", "-", disp_name.lower()).strip("-") or slug
        return {
            "hero_id": hero_id,
            "name": disp_name,
            "slug": slug,
            "codename": codename,
            "goc_version": goc_ver,
            "mod_version": None,
            "version_folder": ver_folder,
            "has_mod": False,
            "summary": {
                "skin_count": len(skins),
                "modded_skins": 0,
                "bundle_count": 0,
                "action_count": 0,
                "plain_xml_count": 0,
                "hero_mod_packs_count": 0,
            },
            "files": {},
            "skins": skins,
            "bundles": [],
            "actions": [],
        }

    # Load GOC 3 core bundles
    gd = _load_dlc_cached(goc_dir / "assetbundle/dlcconfig.assetbundle")
    g_monos, _, _ = core.parse_packer_bundle(goc_dir / "assetbundle/resourcepackerinfosetall.assetbundle")
    gv, _, _, _ = core.parse_verif_bundle(goc_dir / "assetbundle/resourceverificationinfosetall.assetbundle")
    gm = g_monos["ResourcePackerInfoSetXML"]

    # Optional MOD comparison
    has_mod = False
    mod_dir: Optional[Path] = None
    mod_ver: Optional[str] = None
    md = mm = None
    mod_pack_paths: set = set()
    mod_hash_to_packs: Dict[int, List[str]] = {}
    m_nonmod_by_path: Dict[str, Dict[str, Any]] = {}
    m_cfgs_map: Dict[int, List[str]] = {}

    if mod_root and Path(mod_root).exists():
        try:
            mod_dir, _ = core.find_version_dir(Path(mod_root))
            mod_ver = core.read_version_txt(mod_dir)
            md, _, _, _ = core.parse_dlc_bundle(mod_dir / "assetbundle/dlcconfig.assetbundle")
            m_monos, _, _ = core.parse_packer_bundle(mod_dir / "assetbundle/resourcepackerinfosetall.assetbundle")
            mm = m_monos["ResourcePackerInfoSetXML"]
            goc_pack_paths = {p["path"] for p in gm["packs"]}
            _extra, mod_pack_paths = core._detect_mod_payload_dirs(goc_dir, mod_dir, mm["packs"], goc_pack_paths)
            for p in mm["packs"]:
                if p["path"] in mod_pack_paths:
                    for h, _ in p["items"]:
                        mod_hash_to_packs.setdefault(h, []).append(p["path"])
                else:
                    m_nonmod_by_path[p["path"]] = p
            m_cfgs_map = {cid: [md["items"][i][0] for i in rl] for cid, rl in md["cfgs"]}
            has_mod = True
        except Exception:
            has_mod = False

    # 1. Inspect Actions ZIP
    codename = f"{hero_id}_Hero"
    action_entries = []
    with zipfile.ZipFile(actions_path) as zf:
        for info in zf.infolist():
            if info.is_dir():
                continue
            if codename == f"{hero_id}_Hero" and "/" in info.filename:
                codename = info.filename.split("/", 1)[0]
            raw = zf.read(info.filename)
            w = _inspect_wrapper(raw)
            action_entries.append(
                {
                    "name": info.filename,
                    "format": w["format"],
                    "plain_text": w["plain_text"],
                    "compressed_bytes": w["compressed_bytes"],
                    "uncompressed_bytes": w["uncompressed_bytes"],
                    "dict_id": w["dict_id"],
                }
            )

    # Check which mod KPM packs override items from Actor_<ID>_Actions.pkg.bytes
    g_pack_by_path = {p["path"]: p for p in gm["packs"]}
    action_mod_packs: List[str] = []
    if has_mod and actions_rel in g_pack_by_path:
        seen_ap = set()
        for h, _ in g_pack_by_path[actions_rel]["items"]:
            for mp in mod_hash_to_packs.get(h, []):
                if mp not in seen_ap:
                    seen_ap.add(mp)
                    action_mod_packs.append(mp)

    # 2. Inspect AssetRef & Infos
    assetref_info: Dict[str, Any] = {"path": assetref_rel, "exists": (goc_dir / assetref_rel).is_file()}
    if assetref_info["exists"]:
        ar_raw = (goc_dir / assetref_rel).read_bytes()
        assetref_info.update(_inspect_wrapper(ar_raw))
        # Check if AssetRefs/ pack in GOC has an item overridden by a KPM ZIP containing <id>_assetref.bytes
        if has_mod and mod_dir:
            target_ar_name = f"{hero_id}_assetref.bytes"
            ar_mod_pack = None
            gp_ar = g_pack_by_path.get("AssetRefs/")
            if gp_ar:
                checked = set()
                for h, _ in gp_ar["items"]:
                    for mp in mod_hash_to_packs.get(h, []):
                        if mp in checked:
                            continue
                        checked.add(mp)
                        fp = mod_dir / mp
                        if fp.is_file() and fp.read_bytes()[:4] == b"PK\x03\x04":
                            with zipfile.ZipFile(fp) as zf:
                                if any(n.lower() == target_ar_name for n in zf.namelist()):
                                    ar_mod_pack = mp
                                    break
                    if ar_mod_pack:
                        break
            assetref_info["mod_override_pack"] = ar_mod_pack

    infos_info: Dict[str, Any] = {"path": infos_rel, "exists": (goc_dir / infos_rel).is_file(), "entries": []}
    if infos_info["exists"]:
        infos_info["size"] = (goc_dir / infos_rel).stat().st_size
        with zipfile.ZipFile(goc_dir / infos_rel) as zf:
            for inf in zf.infolist():
                if not inf.is_dir():
                    w = _inspect_wrapper(zf.read(inf.filename))
                    infos_info["entries"].append({"name": inf.filename, **w})
        if has_mod and infos_rel in g_pack_by_path:
            ov_packs = sorted({mp for h, _ in g_pack_by_path[infos_rel]["items"] for mp in mod_hash_to_packs.get(h, [])})
            infos_info["mod_override_packs"] = ov_packs

    # Verification CrcXor lookup
    g_vzip = dict(gv["zips"])
    verif_entries = {
        "actions_crcxor": str(g_vzip.get(actions_rel, "")),
        "actions_crcxor_hex": hex(g_vzip[actions_rel]) if actions_rel in g_vzip else None,
        "infos_crcxor": str(g_vzip.get(infos_rel, "")),
        "infos_crcxor_hex": hex(g_vzip[infos_rel]) if infos_rel in g_vzip else None,
        "rapid_exists": (goc_dir / rapid_rel).is_file(),
    }

    # 3. Inspect Skins & DLC Config (enriched with official VN names & pic_ids from heroSkin.bytes!)
    official_cat = load_official_skin_catalog(goc_dir)
    official_skins = official_cat.get("skins", {})
    lo, hi = _hero_skin_range(hero_id)
    skins = []
    for cid, grl in gd["cfgs"]:
        if lo <= cid <= hi:
            g_paths = [gd["items"][i][0] for i in grl]
            m_paths = m_cfgs_map.get(cid) if has_mod else None
            added = sorted(set(m_paths) - set(g_paths)) if m_paths is not None else []
            removed = sorted(set(g_paths) - set(m_paths)) if m_paths is not None else []
            oskin = official_skins.get(cid, {})
            skins.append(
                {
                    "skin_id": cid,
                    "skin_slot": cid - lo,
                    "skin_name": oskin.get("name", ""),
                    "pic_id": oskin.get("pic_id", ""),
                    "in_shop": bool(oskin.get("in_shop", True)),
                    "unreleased": bool(oskin.get("unreleased", False)),
                    "goc_paths": g_paths,
                    "mod_added": added,
                    "mod_removed": removed,
                    "is_modded": bool(added),
                }
            )
    skins.sort(key=lambda x: x["skin_id"])

    # 4. Inspect ResourcePacker bundles & dependencies for this hero
    g_parents_of: Dict[str, List[str]] = {}
    g_children_of: Dict[str, List[str]] = {}
    for a, b in gm["pairs"]:
        pa, pb = gm["packs"][a]["path"], gm["packs"][b]["path"]
        g_parents_of.setdefault(pb, []).append(pa)
        g_children_of.setdefault(pa, []).append(pb)

    codename_lower = codename.lower()
    bundles = []
    hero_mod_packs_all = set(action_mod_packs)
    if assetref_info.get("mod_override_pack"):
        hero_mod_packs_all.add(assetref_info["mod_override_pack"])
    for mp in infos_info.get("mod_override_packs", []):
        hero_mod_packs_all.add(mp)

    for p in gm["packs"]:
        path = p["path"]
        if not _matches_hero_bundle(path, hero_id, codename_lower):
            continue
        status = "Gốc"
        mod_redirects: List[str] = []
        if has_mod:
            ov = sorted({mp for h, _ in p["items"] for mp in mod_hash_to_packs.get(h, [])})
            hero_mod_packs_all.update(ov)
            mod_redirects = ov
            if path not in m_nonmod_by_path:
                status = "Bị thay thế bởi Mod" if ov else "Mới ở bản gốc"
            elif len(p["items"]) > 0 and len(m_nonmod_by_path[path]["items"]) == 0:
                status = "Bị làm rỗng bởi Mod"
            elif ov:
                status = f"Ghi đè một phần ({len(ov)} gói)"

        bundles.append(
            {
                "path": path,
                "pkgType": p["pkgType"],
                "tag": p["tag"],
                "item_count": len(p["items"]),
                "exists_in_goc": (goc_dir / path).is_file(),
                "parents": g_parents_of.get(path, [])[:12],
                "children_count": len(g_children_of.get(path, [])),
                "mod_status": status,
                "mod_redirects": mod_redirects[:8],
                "mod_redirects_total": len(mod_redirects),
            }
        )

    disp_name, slug = _hero_display(hero_id, codename)
    return {
        "hero_id": hero_id,
        "name": disp_name,
        "slug": slug,
        "codename": codename,
        "goc_version": goc_ver,
        "mod_version": mod_ver,
        "version_folder": ver_folder,
        "has_mod": has_mod,
        "summary": {
            "skin_count": len(skins),
            "modded_skins": sum(1 for s in skins if s["is_modded"]),
            "bundle_count": len(bundles),
            "action_count": len(action_entries),
            "plain_xml_count": sum(1 for a in action_entries if a["plain_text"]),
            "hero_mod_packs_count": len(hero_mod_packs_all),
        },
        "files": {
            "actions_rel": actions_rel,
            "actions_size": actions_path.stat().st_size,
            "actions_mod_packs_count": len(action_mod_packs),
            "assetref": assetref_info,
            "infos": infos_info,
            "verif": verif_entries,
        },
        "skins": skins,
        "bundles": bundles,
        "actions": action_entries,
        "hero_mod_packs": sorted(hero_mod_packs_all),
    }


def read_action_entry(goc_root: str, hero_id: int, entry_name: str, dict_path: Optional[str] = None) -> Dict[str, Any]:
    """Read a specific entry from Actor_<ID>_Actions.pkg.bytes (auto-decodes plain XML, optional Zstd dict)."""
    goc_dir, _ = core.find_version_dir(Path(goc_root))
    pkg = goc_dir / f"Ages/Prefab_Characters/Prefab_Hero/Actor_{hero_id}_Actions.pkg.bytes"
    with zipfile.ZipFile(pkg) as zf:
        raw = zf.read(entry_name)

    info = _inspect_wrapper(raw)
    xml_text = None
    note = None

    if info["plain_text"]:
        xml_text = raw.decode("utf-8-sig", errors="replace")
    elif raw[:4] in (b"\x22\x4a\x00\xef", b"\x22\x4a\x67\x00") or raw[:4] == b"\x28\xb5\x2f\xfd":
        try:
            dec, meta = zstd_codec.decompress_aov_bytes(raw, dict_path=dict_path)
            xml_text = dec.decode("utf-8-sig", errors="replace")
            info["zstd_decoded"] = True
            info["dict_id"] = meta.get("dict_id") or info.get("dict_id")
        except Exception as e:
            note = (
                f"Không giải nén được Zstd (dict_id={info.get('dict_id')}): {e}. "
                "Hãy trích xuất bytesDict từ file .ipa ở Tab 3 hoặc nạp XML rõ."
            )

    refs = []
    if xml_text:
        # Extract resourceName / prefab_skill_effects / audio events for quick review
        refs = sorted(set(re.findall(r'value="([^"]*(?:prefab_|sound|hero_|skin_)[^"]*)"', xml_text, re.IGNORECASE)))[:50]

    return {
        "entry_name": entry_name,
        "info": info,
        "xml_text": xml_text,
        "extracted_refs": refs,
        "note": note,
    }


def repack_action_entry(
    goc_root: str,
    hero_id: int,
    entry_name: str,
    xml_text: str,
    output_pkg_path: str,
    compress_zstd: bool = True,
) -> Dict[str, Any]:
    """Safely repack Actor_<ID>_Actions.pkg.bytes replacing a single entry (preserving AoV Zstd dict wrapper if originally compressed)."""
    goc_dir, _ = core.find_version_dir(Path(goc_root))
    src = goc_dir / f"Ages/Prefab_Characters/Prefab_Hero/Actor_{hero_id}_Actions.pkg.bytes"
    dst = Path(output_pkg_path).resolve()
    dst.parent.mkdir(parents=True, exist_ok=True)
    plain_bytes = xml_text.encode("utf-8-sig")

    with zipfile.ZipFile(src, "r") as original:
        if original.namelist().count(entry_name) != 1:
            raise ValueError(f"Không tìm thấy đúng 1 entry '{entry_name}' trong {src.name}")
        orig_entry = original.read(entry_name)
        was_zstd = len(orig_entry) >= 12 and orig_entry[8:12] == b"\x28\xb5\x2f\xfd"
        if compress_zstd and was_zstd and zstd_codec.is_available():
            hdr_magic = orig_entry[:4]
            replacement = zstd_codec.compress_aov_bytes(plain_bytes, header_magic=hdr_magic, use_dict=True)
        else:
            replacement = xml_text.encode("utf-8")

        tmp = dst.with_suffix(dst.suffix + ".tmp")
        with zipfile.ZipFile(tmp, "w") as out:
            out.comment = original.comment
            for info in original.infolist():
                data = replacement if info.filename == entry_name else original.read(info)
                out.writestr(info, data)
        with zipfile.ZipFile(tmp, "r") as check:
            bad = check.testzip()
            if bad is not None:
                raise RuntimeError(f"ZIP kiểm tra lỗi tại: {bad}")
        tmp.replace(dst)

    return {
        "ok": True,
        "output_path": str(dst),
        "entry_name": entry_name,
        "entry_bytes": len(replacement),
        "compressed_zstd": compress_zstd and was_zstd and zstd_codec.is_available(),
        "zip_bytes": dst.stat().st_size,
    }


def export_hero_workspace(
    goc_root: str,
    hero_id: int,
    target_root: str,
    mod_root: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Export a clean single-hero mod workspace following README.md Section 3:
      hero_<ID>_<codename>/
        clean/Documents/Resources/<ver>/...
        donor/...  (if mod_root provided)
        edited/Documents/Resources/<ver>/
        evidence/mapping_<ID>.json & HUONG_DAN_<ID>.md
        release/Documents/Resources/<ver>/
    """
    data = inspect_hero(goc_root, hero_id, mod_root)
    goc_dir, ver_folder = core.find_version_dir(Path(goc_root))
    ws = Path(target_root).resolve() / f"hero_{hero_id}_{data['codename']}"

    clean_res = ws / "clean/Documents/Resources" / ver_folder
    edited_res = ws / "edited/Documents/Resources" / ver_folder
    release_res = ws / "release/Documents/Resources" / ver_folder
    donor_dir = ws / "donor"
    evidence_dir = ws / "evidence"

    for d in (clean_res, edited_res, release_res, donor_dir, evidence_dir):
        d.mkdir(parents=True, exist_ok=True)

    copied_clean = []
    # Copy core clean files of this hero
    rel_candidates = [
        data["files"]["actions_rel"],
        f"Ages/Prefab_Characters/Prefab_Hero/Actor_{hero_id}_RapidActions.pkg.bytes",
        data["files"]["assetref"]["path"],
        data["files"]["infos"]["path"],
    ]
    for b in data["bundles"]:
        if b["exists_in_goc"]:
            rel_candidates.append(b["path"])

    for rel in sorted(set(rel_candidates)):
        sp = goc_dir / rel
        if sp.is_file():
            dp = clean_res / rel
            dp.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(sp, dp)
            copied_clean.append(rel)

    copied_donor = []
    if mod_root and data["has_mod"]:
        mod_dir, _ = core.find_version_dir(Path(mod_root))
        for rel in data["hero_mod_packs"]:
            sp = mod_dir / rel
            if sp.is_file():
                dp = donor_dir / rel
                dp.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(sp, dp)
                copied_donor.append(rel)

    # Write mapping JSON
    mapping_path = evidence_dir / f"mapping_{hero_id}.json"
    mapping_path.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")

    # Write customized Markdown guide for this specific hero
    skin_lines = "\n".join(
        f"- `{s['skin_id']}` (slot {s['skin_slot']}): {len(s['goc_paths'])} DLC paths"
        + (f" — **Mod thêm {len(s['mod_added'])} path**" if s["is_modded"] else "")
        for s in data["skins"]
    )
    guide_md = f"""# Hồ sơ Mod Tướng {hero_id} ({data['codename']})

- **Phiên bản gốc:** `{data['goc_version']}` (`Resources/{ver_folder}`)
- **File Actions:** `{data['files']['actions_rel']}` ({data['summary']['action_count']} entry, `CrcXor={data['files']['verif']['actions_crcxor_hex']}`)
- **File AssetRef:** `{data['files']['assetref']['path']}` ({data['files']['assetref'].get('format', 'N/A')})
- **File Actor Infos:** `{data['files']['infos']['path']}` (`CrcXor={data['files']['verif']['infos_crcxor_hex']}`)
- **Tổng số bundle liên quan:** {data['summary']['bundle_count']}
- **File gốc đã trích xuất vào `clean/`:** {len(copied_clean)}
- **File mod tham khảo trích vào `donor/`:** {len(copied_donor)}

## 1. Danh sách Skin trong `dlcconfig.assetbundle`
{skin_lines or '(Không có skin trong dlcconfig)'}

## 2. Quy trình tự mod tướng {data['codename']} (theo README.md)
1. **Không sửa trực tiếp trong `clean/`** — sao chép file cần chỉnh sang `edited/Documents/Resources/{ver_folder}/`.
2. **Test round-trip trước:** Đọc một bundle sạch rồi ghi lại chưa sửa để chắc chắn công cụ đọc/ghi tương thích Unity `2022.3.5f1`.
3. **Lớp Model & Animation:** Đối chiếu danh sách bundle trong `evidence/mapping_{hero_id}.json` (`battle_base`, `battle_base_low`, `show_base`, `_raw_h`, `_raw_mat`).
4. **Lớp Action (`Actor_{hero_id}_Actions.pkg.bytes`):** Chỉnh track trình bày (clip, `resourceName` hiệu ứng, sự kiện âm thanh), giữ nguyên logic gameplay; dùng tính năng Repack ZIP trong app để ghi an toàn.
5. **Lớp DLC & Chỉ mục:** Đồng bộ `dlcconfig.assetbundle`, `resourcepackerinfosetall.assetbundle` và `resourceverificationinfosetall.assetbundle`.
6. **Kiểm thử trên thiết bị:** So sánh **sảnh → vừa vào Thử tướng → chọn lại skin → trận tùy chỉnh**.
"""
    guide_path = evidence_dir / f"HUONG_DAN_{hero_id}.md"
    guide_path.write_text(guide_md, encoding="utf-8")

    return {
        "ok": True,
        "workspace_dir": str(ws),
        "clean_files": len(copied_clean),
        "donor_files": len(copied_donor),
        "mapping_file": str(mapping_path),
        "guide_file": str(guide_path),
    }


def _skin_asset_prefix(hero_id: int, skin_slot: int) -> str:
    """In AoV assets, skin slot 1 -> <hero_id>2_, slot 6 -> <hero_id>7_, slot 10 -> <hero_id>11_."""
    return f"{hero_id}{skin_slot + 1}_"


def apply_skin_pairs(
    goc_root: str,
    output_root: str,
    hero_id: int,
    pairs: List[Dict[str, int]],
    mod_root: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Apply independent per-skin replacement pairs on a single hero:
      e.g. [{"target_skin_id": 16300, "donor_skin_id": 16307},
            {"target_skin_id": 16301, "donor_skin_id": 16305}]
    donor_skin_id == -1 means "use modded skin from res mod".
    """
    if not pairs:
        raise ValueError("Chưa có cặp skin nào để áp dụng.")

    # Normalize & deduplicate pairs (last assignment wins per target_skin_id)
    pair_map: Dict[int, int] = {}
    for p in pairs:
        tid = int(p["target_skin_id"])
        did = int(p["donor_skin_id"])
        if tid != did:
            pair_map[tid] = did
    if not pair_map:
        raise ValueError("Tất cả cặp chọn đều trùng giữa skin gốc và skin nguồn.")

    goc_dir, ver_folder = core.find_version_dir(Path(goc_root))
    out_base = Path(output_root).resolve()
    out_ver_dir = out_base / "Resources" / ver_folder
    out_ver_dir.mkdir(parents=True, exist_ok=True)

    for bn in ("assetbundle/dlcconfig.assetbundle", "assetbundle/resourcepackerinfosetall.assetbundle"):
        dst = out_ver_dir / bn
        if not dst.is_file():
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(goc_dir / bn, dst)

    gd, _, _, _ = core.parse_dlc_bundle(goc_dir / "assetbundle/dlcconfig.assetbundle")
    od, o_du, o_dcab, o_dpid = core.parse_dlc_bundle(out_ver_dir / "assetbundle/dlcconfig.assetbundle")

    o_path_to_idx = {rp: i for i, (rp, _, _) in enumerate(od["items"])}
    g_cfgs = {cid: [gd["items"][i][0] for i in rl] for cid, rl in gd["cfgs"]}

    # Lazy-load res mod dlcconfig only if any pair uses donor_skin_id == -1
    mod_donor_paths: Optional[List[str]] = None
    if -1 in pair_map.values():
        if not mod_root or not Path(mod_root).exists():
            raise ValueError("Không tìm thấy thư mục res mod để lấy skin nguồn.")
        mod_dir, _ = core.find_version_dir(Path(mod_root))
        md, _, _, _ = core.parse_dlc_bundle(mod_dir / "assetbundle/dlcconfig.assetbundle")
        lo, hi = _hero_skin_range(hero_id)
        for cid, mrl in md["cfgs"]:
            if lo <= cid <= hi:
                mp = [md["items"][i][0] for i in mrl]
                if set(mp) - set(g_cfgs.get(cid, [])):
                    mod_donor_paths = [p for p in mp if p in o_path_to_idx]
                    break
        if not mod_donor_paths:
            raise ValueError(f"Không tìm thấy cấu hình skin mod cho tướng #{hero_id} trong res mod.")

    def get_donor_paths(did: int) -> List[str]:
        if did == -1:
            assert mod_donor_paths is not None
            return mod_donor_paths
        if did not in g_cfgs:
            raise ValueError(f"Không tìm thấy skin nguồn {did} trong dlcconfig gốc.")
        return [p for p in g_cfgs[did] if p in o_path_to_idx]

    base_skin_id = hero_id * 100
    base_show_paths = [
        p for p in g_cfgs.get(base_skin_id, []) if p in o_path_to_idx and "/show/hero/" in p.lower()
    ]

    # Pre-resolve all donor paths cleanly before editing od["cfgs"]
    resolved_donors = {did: get_donor_paths(did) for did in set(pair_map.values())}

    updated_pairs = []
    new_cfgs = []
    for cid, orl in od["cfgs"]:
        if cid in pair_map:
            did = pair_map[cid]
            donor_paths = resolved_donors[did]
            donor_extra = [p for p in donor_paths if ("/show/skin/" in p.lower() or "/show/bg/" in p.lower())]
            slot = cid - base_skin_id
            old_paths = [od["items"][i][0] for i in orl]
            own_prefix = _skin_asset_prefix(hero_id, slot) if slot > 0 else None
            kept = []
            for p in old_paths:
                pl = p.lower()
                if own_prefix and f"/show/skin/{own_prefix}" in pl:
                    continue
                if "/show/bg/" in pl and any("/show/bg/" in d.lower() for d in donor_extra):
                    if p not in donor_paths:
                        continue
                kept.append(p)
            merged_paths = list(dict.fromkeys(kept + base_show_paths + donor_extra))
            new_cfgs.append((cid, [o_path_to_idx[p] for p in merged_paths if p in o_path_to_idx]))
            updated_pairs.append({"target_skin_id": cid, "donor_skin_id": did})
        else:
            new_cfgs.append((cid, orl))

    od["cfgs"] = new_cfgs
    dlc_cab_name = next(iter(o_du["files"].keys()))
    (out_ver_dir / "assetbundle/dlcconfig.assetbundle").write_bytes(
        core.pack_aov_unityfs(
            dlc_cab_name,
            core.rebuild_serialized_file(o_dcab, {o_dpid: core.serialize_dlc(od)}),
            o_du["unity_ver"],
            o_du["unity_rev"],
        )
    )

    # Step 2: Empty non-default target skins' battle/skin packs in resourcepackerinfosetall
    # Protect any skin that is ALSO used as a donor in another pair!
    donor_id_set = set(pair_map.values())
    prefixes_to_empty = []
    for tid in sorted(pair_map.keys()):
        slot = tid - base_skin_id
        if slot > 0 and tid not in donor_id_set:
            prefixes_to_empty.append(_skin_asset_prefix(hero_id, slot))

    emptied_battle_packs = []
    if prefixes_to_empty:
        o_monos, o_pu, o_pcab = core.parse_packer_bundle(
            out_ver_dir / "assetbundle/resourcepackerinfosetall.assetbundle"
        )
        om = o_monos["ResourcePackerInfoSetXML"]
        new_packs = []
        for p in om["packs"]:
            pl = p["path"].lower()
            is_target_battle_skin = (
                pl.startswith("assetbundle/battle/skin/")
                and "_raw_" not in pl
                and any(pl.startswith(f"assetbundle/battle/skin/{pref}") for pref in prefixes_to_empty)
            )
            if is_target_battle_skin and len(p["items"]) > 0:
                np = dict(p)
                np["items"] = []
                new_packs.append(np)
                emptied_battle_packs.append(p["path"])
            else:
                new_packs.append(p)
        om["packs"] = new_packs
        packer_cab_name = next(iter(o_pu["files"].keys()))
        (out_ver_dir / "assetbundle/resourcepackerinfosetall.assetbundle").write_bytes(
            core.pack_aov_unityfs(
                packer_cab_name,
                core.rebuild_serialized_file(o_pcab, {om["path_id"]: core.serialize_packer_mono(om)}),
                o_pu["unity_ver"],
                o_pu["unity_rev"],
            )
        )

    plan_path = out_base / f"skin_pairs_hero_{hero_id}.json"
    plan_data = {
        "hero_id": hero_id,
        "pairs": updated_pairs,
        "emptied_battle_packs": emptied_battle_packs,
        "note": (
            "Đã áp dụng tất cả cặp skin độc lập vào dlcconfig.assetbundle và dọn battle/skin cũ trong resourcepackerinfosetall.assetbundle. "
            "Các cặp đã có sẵn cấu hình trong heroSkin.bytes của res mod sẽ hiển thị đầy đủ; cặp tự tạo mới hoàn toàn sẽ cần đồng bộ dòng tương ứng trong heroSkin.bytes khi có Zstd dictionary 0xb4355e7."
        ),
    }
    plan_path.write_text(json.dumps(plan_data, indent=2, ensure_ascii=False), encoding="utf-8")

    return {
        "ok": True,
        "hero_id": hero_id,
        "pairs": updated_pairs,
        "updated_dlc_skins": [x["target_skin_id"] for x in updated_pairs],
        "emptied_battle_packs": emptied_battle_packs,
        "plan_file": str(plan_path),
        "note": plan_data["note"],
    }


def apply_multi_skin_swap(
    goc_root: str,
    output_root: str,
    hero_id: int,
    donor_skin_id: int,
    target_skin_ids: List[int],
    mod_root: Optional[str] = None,
) -> Dict[str, Any]:
    """Convenience wrapper: map multiple target skins to a single donor skin."""
    pairs = [{"target_skin_id": int(t), "donor_skin_id": int(donor_skin_id)} for t in target_skin_ids]
    res = apply_skin_pairs(goc_root, output_root, hero_id, pairs, mod_root)
    res["donor_label"] = "Skin mod từ res mod" if donor_skin_id == -1 else f"Skin {donor_skin_id}"
    return res


def restore_skins_to_original(
    goc_root: str,
    output_root: str,
    hero_id: int,
    target_skin_ids: List[int],
) -> Dict[str, Any]:
    """Restore selected skin IDs in output back to clean original res goc (dlcconfig + battle/skin items)."""
    if not target_skin_ids:
        raise ValueError("Vui lòng chọn ít nhất 1 skin cần khôi phục.")

    goc_dir, ver_folder = core.find_version_dir(Path(goc_root))
    out_ver_dir = Path(output_root).resolve() / "Resources" / ver_folder
    if not (out_ver_dir / "assetbundle/dlcconfig.assetbundle").is_file():
        raise FileNotFoundError(f"Chưa có dlcconfig.assetbundle trong {out_ver_dir}")

    gd, _, _, _ = core.parse_dlc_bundle(goc_dir / "assetbundle/dlcconfig.assetbundle")
    od, o_du, o_dcab, o_dpid = core.parse_dlc_bundle(out_ver_dir / "assetbundle/dlcconfig.assetbundle")
    o_path_to_idx = {rp: i for i, (rp, _, _) in enumerate(od["items"])}
    g_cfgs = {cid: [gd["items"][i][0] for i in rl] for cid, rl in gd["cfgs"]}

    target_set = sorted(set(int(x) for x in target_skin_ids))
    restored_dlc = []
    new_cfgs = []
    for cid, orl in od["cfgs"]:
        if cid in target_set and cid in g_cfgs:
            new_cfgs.append((cid, [o_path_to_idx[p] for p in g_cfgs[cid] if p in o_path_to_idx]))
            restored_dlc.append(cid)
        else:
            new_cfgs.append((cid, orl))
    od["cfgs"] = new_cfgs
    dlc_cab_name = next(iter(o_du["files"].keys()))
    (out_ver_dir / "assetbundle/dlcconfig.assetbundle").write_bytes(
        core.pack_aov_unityfs(
            dlc_cab_name,
            core.rebuild_serialized_file(o_dcab, {o_dpid: core.serialize_dlc(od)}),
            o_du["unity_ver"],
            o_du["unity_rev"],
        )
    )

    # Restore emptied battle/skin packs in resourcepackerinfosetall from res goc
    g_monos, _, _ = core.parse_packer_bundle(goc_dir / "assetbundle/resourcepackerinfosetall.assetbundle")
    o_monos, o_pu, o_pcab = core.parse_packer_bundle(out_ver_dir / "assetbundle/resourcepackerinfosetall.assetbundle")
    gm = g_monos["ResourcePackerInfoSetXML"]
    om = o_monos["ResourcePackerInfoSetXML"]
    g_pack_by_path = {p["path"]: p for p in gm["packs"]}

    base_skin_id = hero_id * 100
    prefixes = [_skin_asset_prefix(hero_id, cid - base_skin_id) for cid in target_set if cid > base_skin_id]
    restored_packs = []
    if prefixes:
        o_mod_hashes = {
            h for p in om["packs"] if p["path"] not in g_pack_by_path for h, _ in p["items"]
        }
        new_packs = []
        for p in om["packs"]:
            pl = p["path"].lower()
            is_match = (
                pl.startswith("assetbundle/battle/skin/")
                and "_raw_" not in pl
                and any(pl.startswith(f"assetbundle/battle/skin/{pref}") for pref in prefixes)
            )
            if is_match and p["path"] in g_pack_by_path and len(p["items"]) == 0:
                orig_items = [(h, ext) for (h, ext) in g_pack_by_path[p["path"]]["items"] if h not in o_mod_hashes]
                np = dict(p)
                np["items"] = orig_items
                new_packs.append(np)
                restored_packs.append(p["path"])
            else:
                new_packs.append(p)
        om["packs"] = new_packs
        packer_cab_name = next(iter(o_pu["files"].keys()))
        (out_ver_dir / "assetbundle/resourcepackerinfosetall.assetbundle").write_bytes(
            core.pack_aov_unityfs(
                packer_cab_name,
                core.rebuild_serialized_file(o_pcab, {om["path_id"]: core.serialize_packer_mono(om)}),
                o_pu["unity_ver"],
                o_pu["unity_rev"],
            )
        )

    return {
        "ok": True,
        "hero_id": hero_id,
        "restored_dlc_skins": restored_dlc,
        "restored_battle_packs": restored_packs,
    }
