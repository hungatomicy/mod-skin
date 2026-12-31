"""
Direct `res goc` Multi-Skin Modder — Pure Python stdlib + zstd_codec + mses_databin.

Creates a complete, standalone AoV iOS skin mod directly from clean `res goc` (NO `res mod`
required!) for any arbitrary list of skin pairs across any number of heroes:
  e.g. Ryoma Default (16300) -> Ryoma Ultraman (16307),
       Ryoma Skin 1 (16301)  -> Ryoma Samurai (16304),
       Violet Default (11100)-> Violet Skin 22 (11122).

Patches ALL 5 verified layers cleanly onto a fresh copy of `res goc`:
  1. `Databin/Client/Actor/heroSkin.bytes` (MSES — keeps target ID/slot/name, copies donor presentation tail)
  2. `Databin/Client/Sound/{BattleBank,LobbyBank,HeroSound,LobbySound,ChatSound}.bytes` (MSES)
  3. `Actor_<ID>_Infos.pkg.bytes` (BinaryDOM `ArtPrefabLOD`/`SkinPrefab` via zero-CRC-error KPM-style redirect ZIP)
  4. `Actor_<ID>_Actions.pkg.bytes` (Actions XML `<SkinOrAvatarList>` / donor recall via redirect ZIP)
  5. `dlcconfig.assetbundle`, `resourcepackerinfosetall.assetbundle`, `resourceverificationinfosetall.assetbundle`
     (exact 234/234 Databin CRC32 sync, 0 HashCode collisions, `blocks_pos=144`)
Then exports full `Resources/<ver>/`, `Resources.zip` (`testzip OK`), `manifest.json`, and `project.json`.
"""

from __future__ import annotations

import copy
import io
import json
import re
import shutil
import time
import uuid
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

import core
import custom_builder
import desync_guard
import hero_tools
import mses_databin
import zstd_codec


def _skin_asset_prefix(hero_id: int, skin_slot: int) -> str:
    return f"{hero_id}{skin_slot + 1}_"


def _make_single_entry_zip_bytes(inner_name: str, payload: bytes) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_STORED) as zf:
        zf.writestr(inner_name, payload)
    return buf.getvalue()


def _find_child(node: Dict[str, Any], name: str) -> Optional[Dict[str, Any]]:
    for ch in node.get("children", []):
        if ch.get("name") == name:
            return ch
    return None


def _replace_or_set_child(parent: Dict[str, Any], child_name: str, new_node: Dict[str, Any]) -> None:
    cloned = copy.deepcopy(new_node)
    cloned["name"] = child_name
    for idx, ch in enumerate(parent["children"]):
        if ch["name"] == child_name:
            parent["children"][idx] = cloned
            return
    parent["children"].append(cloned)


def _get_bdom_attr(node: Optional[Dict[str, Any]], key: str) -> Optional[bytes]:
    if not node:
        return None
    for k, v in node.get("attrs", []):
        if k == key:
            return v
    return None


def _get_saved_skin_id(elem: Dict[str, Any]) -> Optional[int]:
    ssid = _find_child(elem, "SavedSkinId")
    if ssid is None:
        return None
    raw_v = _get_bdom_attr(ssid, "V")
    if raw_v is None:
        return None
    s = raw_v.decode("utf-8", errors="ignore").strip()
    return int(s) if s.isdigit() else None


def _resolve_skin_prefab_index(
    orig_skins: List[Dict[str, Any]],
    hero_id: int,
    skin_id: int,
    dlc_paths: Optional[List[str]] = None,
) -> Optional[int]:
    """
    Exact AoV C# `CActorInfo` lookup rule for `SkinPrefab[]` (0/1,169 mismatches across all 131 heroes):
      1. First check if any `SkinPrefab[i]` has explicit `<SavedSkinId>` equal to `slot` (`V{slot}`).
         (Also matches full `skin_id` for rare special entries like Elsu trap `19606`.)
      2. Otherwise walk `SkinPrefab[]` skipping every element that has `SavedSkinId > 0`
         (e.g. Nakroth Evo `33..38` and dummy `10`, Butterfly Evo `33..38`, Krixi `99/98`),
         counting implicit slots `1, 2, 3, ...`; return `i` when `cur_slot == slot`.
      3. Fallback to `slot - 1` only if list is shorter than expected.
    """
    slot = skin_id - hero_id * 100
    if slot <= 0:
        return None

    # Pass 1: Explicit SavedSkinId match
    for i, elem in enumerate(orig_skins):
        sv = _get_saved_skin_id(elem)
        if sv is not None and (sv == slot or sv == skin_id):
            return i

    # Pass 2: Implicit sequential slot index, skipping elements with SavedSkinId > 0
    cur_slot = 0
    for i, elem in enumerate(orig_skins):
        sv = _get_saved_skin_id(elem)
        if sv is not None and sv > 0:
            continue
        cur_slot += 1
        if cur_slot == slot:
            return i

    idx = slot - 1
    if 0 <= idx < len(orig_skins):
        return idx
    return None


# Strictly scoped EVO 1 -> EVO 5 upgrade profiles (ONLY the 5 official EVO skins;
# ZERO changes to any non-EVO skin, ZERO gameplay/lockstep changes!).
# Every path is verified at runtime against `all_goc_hashes` from clean `res goc`.
_EVO5_PROFILES: Dict[int, Dict[str, Any]] = {
    # Butterfly — Bình Minh Tận Thế (EVO 20 -> EVO 5)
    11620: {
        "battle_lod": [
            "Prefab_Characters/Prefab_Hero/116_JingKe/11621_JingKe_AW5_LOD1",
            "Prefab_Characters/Prefab_Hero/116_JingKe/11621_JingKe_AW5_LOD2",
            "Prefab_Characters/Prefab_Hero/116_JingKe/11621_JingKe_AW5_LOD3",
        ],
        "show_lod": [
            "Prefab_Characters/Prefab_Hero/116_JingKe/11621_JingKe_AW5_Show1",
            "Prefab_Characters/Prefab_Hero/116_JingKe/11621_JingKe_AW5_Show2",
            "Prefab_Characters/Prefab_Hero/116_JingKe/11621_JingKe_AW5_Show3",
        ],
        "cam": "Prefab_Characters/Prefab_Hero/116_JingKe/Awaken/11621_JingKe_AW5_Cam",
        "movie": "Prefab_Characters/Prefab_Hero/116_JingKe/Awaken/11621_Jingke_Movie",
        "vfx_prefix": "prefab_skill_effects/component_effects/11620/11620_5",
        "comp_upgrade_from": "prefab_skill_effects/component_effects/11620/11620_3/",
        "sfx_suffix": "_Skin20_AW5",
        "vo_suffix": "_Skin20_AW5",
        "dlc_show_bnks": [
            "Sound_DLC/iOS/Hero_JingKe_Skin_1162005_Show.bnk",
            "Sound_DLC/iOS/Vietnamese/Hero_JingKe_Skin_1162005_Show.bnk",
        ],
    },
    # Valhein — Xạ Thần Kagutsuchi (EVO 11 -> EVO 5)
    13311: {
        "battle_lod": [
            "Prefab_Characters/Prefab_Hero/133_DiRenJie/Awaken/13312_DiRenJie_04_LOD1",
            "Prefab_Characters/Prefab_Hero/133_DiRenJie/Awaken/13312_DiRenJie_04_LOD2",
            "Prefab_Characters/Prefab_Hero/133_DiRenJie/Awaken/13312_DiRenJie_04_LOD3",
        ],
        "show_lod": [
            "Prefab_Characters/Prefab_Hero/133_DiRenJie/Awaken/13312_DiRenJie_04_Show1",
            "Prefab_Characters/Prefab_Hero/133_DiRenJie/Awaken/13312_DiRenJie_04_Show2",
            "Prefab_Characters/Prefab_Hero/133_DiRenJie/Awaken/13312_DiRenJie_04_Show3",
        ],
        "cam": "Prefab_Characters/Prefab_Hero/133_DiRenJie/Awaken/13312_DiRenJie_AW5_Cam",
        "vfx_prefix": "prefab_skill_effects/component_effects/13311/13311_5",
        "sfx_suffix": "_Skin11_AW2",
        "vo_suffix": "_Skin11_AW3",
        "dlc_show_bnks": [
            "Sound_DLC/iOS/Vietnamese/Hero_DiRenJie_Skin_1331104_Show.bnk",
        ],
    },
    # Ngộ Không — Nhóc Tì Bá Đạo (EVO 07 -> EVO 5)
    16707: {
        "battle_lod": [
            "Prefab_Characters/Prefab_Hero/167_WuKong/1678_SunWuKong_AW5_LOD1",
            "Prefab_Characters/Prefab_Hero/167_WuKong/1678_SunWuKong_AW5_LOD2",
            "Prefab_Characters/Prefab_Hero/167_WuKong/1678_SunWuKong_AW5_LOD3",
        ],
        "show_lod": [
            "Prefab_Characters/Prefab_Hero/167_WuKong/1678_SunWuKong_AW5_Show1",
            "Prefab_Characters/Prefab_Hero/167_WuKong/1678_SunWuKong_AW5_Show2",
            "Prefab_Characters/Prefab_Hero/167_WuKong/1678_SunWuKong_AW5_Show3",
        ],
        "cam": "Prefab_Characters/Prefab_Hero/167_WuKong/Awaken/1678_SunWuKong_03_Cam",
        "movie": "Prefab_Characters/Prefab_Hero/167_Wukong/Awaken/1678_SunWuKong_03_Movie",
        "vfx_prefix": "prefab_skill_effects/component_effects/16707/16707_5",
        "sfx_suffix": "_Skin7_AW3",
        "vo_suffix": "_Skin7_AW4",
        "dlc_show_bnks": [
            "Sound_DLC/iOS/Vietnamese/Hero_WuKong_Skin_1670704_Show.bnk",
        ],
    },
    # Butterfly — Ánh Sáng / Nữ Quái EVO (EVO 33 -> EVO 5)
    11633: {
        "battle_lod": [
            "Prefab_Characters/Prefab_Hero/116_JingKe/11633_JingKe_AW5_LOD1",
            "Prefab_Characters/Prefab_Hero/116_JingKe/11633_JingKe_AW5_LOD2",
            "Prefab_Characters/Prefab_Hero/116_JingKe/11633_JingKe_AW5_LOD3",
        ],
        "show_lod": [
            "Prefab_Characters/Prefab_Hero/116_JingKe/11633_JingKe_AW5_Show1",
            "Prefab_Characters/Prefab_Hero/116_JingKe/11633_JingKe_AW5_Show2",
            "Prefab_Characters/Prefab_Hero/116_JingKe/11633_JingKe_AW5_Show3",
        ],
        "vfx_prefix": "prefab_skill_effects/component_effects/11633/11636",
        "sfx_suffix": "_Skin4",
        "vo_suffix": "_Skin4",
        "dlc_show_bnks": [
            "Sound_DLC/iOS/Vietnamese/Hero_JingKe_Skin_11604_Show.bnk",
        ],
    },
    # Nakroth — Siêu Việt EVO (EVO 33 -> EVO 5)
    15033: {
        "battle_lod": [
            "Prefab_Characters/Prefab_Hero/150_HanXin/15033_HanXin_AW5_LOD1",
            "Prefab_Characters/Prefab_Hero/150_HanXin/15033_HanXin_AW5_LOD2",
            "Prefab_Characters/Prefab_Hero/150_HanXin/15033_HanXin_AW5_LOD3",
        ],
        "show_lod": [
            "Prefab_Characters/Prefab_Hero/150_HanXin/15033_HanXin_AW5_Show1",
            "Prefab_Characters/Prefab_Hero/150_HanXin/15033_HanXin_AW5_Show2",
            "Prefab_Characters/Prefab_Hero/150_HanXin/15033_HanXin_AW5_Show3",
        ],
        "vfx_prefix": "prefab_skill_effects/component_effects/15033/15037",
        "sfx_suffix": "_Skin4",
        "vo_suffix": "_Skin4",
        "dlc_show_bnks": [
            "Sound_DLC/iOS/Vietnamese/Hero_HanXin_Skin_15004_Show.bnk",
        ],
    },
}
for _evo_extra_116 in (11634, 11635, 11636, 11637, 11638):
    _EVO5_PROFILES[_evo_extra_116] = _EVO5_PROFILES[11633]
for _evo_extra_150 in (15034, 15035, 15036, 15037):
    _EVO5_PROFILES[_evo_extra_150] = _EVO5_PROFILES[15033]


def _make_str_bdom_node(name: str, val_str: str) -> Dict[str, Any]:
    return {
        "name": name,
        "attrs": [
            ("JT", b"Pri"),
            ("Type", b"System.String"),
            ("V", val_str.encode("utf-8")),
        ],
        "val": b"",
        "children": [],
    }


def _make_str_array_bdom_node(name: str, values: List[str]) -> Dict[str, Any]:
    return {
        "name": name,
        "attrs": [
            ("JT", b"Arr"),
            ("Type", b"System.String"),
        ],
        "val": b"",
        "children": [_make_str_bdom_node("Element", v) for v in values],
    }


def _apply_evo5_to_actorinfo_elem(
    elem: Dict[str, Any],
    profile: Dict[str, Any],
    all_goc_hashes: Optional[Set[int]] = None,
) -> None:
    """
    Upgrade a cloned EVO donor `SkinPrefab` BinaryDOM element from EVO 1 -> EVO 5
    (pure-visual Battle LOD, Lobby Show LOD, Lobby Camera, Lobby Movie ONLY; zero gameplay fields!).
    Every replacement path is verified against `all_goc_hashes` when provided.
    """
    def _all_ok(paths: List[str]) -> bool:
        return bool(paths) and (
            all_goc_hashes is None or all(desync_guard.aov_hash64(p) in all_goc_hashes for p in paths)
        )

    b_lod = profile.get("battle_lod") or []
    if _all_ok(b_lod):
        _replace_or_set_child(elem, "ArtSkinPrefabLOD", _make_str_array_bdom_node("ArtSkinPrefabLOD", b_lod))
    s_lod = profile.get("show_lod") or []
    if _all_ok(s_lod):
        _replace_or_set_child(elem, "ArtSkinLobbyShowLOD", _make_str_array_bdom_node("ArtSkinLobbyShowLOD", s_lod))
    cam = profile.get("cam")
    if cam and _all_ok([cam]):
        _replace_or_set_child(elem, "ArtSkinLobbyShowCamera", _make_str_bdom_node("ArtSkinLobbyShowCamera", cam))
    movie = profile.get("movie")
    if movie and _all_ok([movie]):
        _replace_or_set_child(elem, "ArtSkinLobbyShowMovie", _make_str_bdom_node("ArtSkinLobbyShowMovie", movie))


def _swap_actorinfo_bdom(
    raw_bytes: bytes,
    hero_id: int,
    hero_pairs: Dict[int, int],
    dlc_cfgs: Optional[Dict[int, List[str]]] = None,
    all_goc_hashes: Optional[Set[int]] = None,
) -> Optional[bytes]:
    """
    Swap `ArtPrefabLOD` / `SkinPrefab` entries inside a Hero `ActorInfo` BinaryDOM.
    `hero_pairs`: `{target_skin_id: donor_skin_id}` for this hero.
    Uses prefix-accurate `_resolve_skin_prefab_index` so Evo/shifted slots NEVER swap the wrong 3D model!
    """
    dec, meta = zstd_codec.decompress_aov_bytes(raw_bytes)
    try:
        tree, _ = mses_databin.parse_bdom(dec)
    except Exception:
        return None

    skin_prefab = _find_child(tree, "SkinPrefab")
    if skin_prefab is None:
        return None

    orig_root = copy.deepcopy(tree)
    orig_skins = copy.deepcopy(skin_prefab["children"])
    base_sid = hero_id * 100

    ROOT_TO_SKIN_RENAMED = [
        ("ArtPrefabLOD", "ArtSkinPrefabLOD"),
        ("ArtPrefabLODEx", "ArtSkinPrefabLODEx"),
        ("ArtLobbyShowLOD", "ArtSkinLobbyShowLOD"),
        ("ArtLobbyIdleShowLOD", "ArtSkinLobbyIdleShowLOD"),
        ("ArtEnemyPrefabLOD", "ArtEnemySkinPrefabLOD"),
        ("ArtEnemyPrefabLODEx", "ArtEnemySkinPrefabLODEx"),
        # CRITICAL ANTI-T-POSE MAPPING: SkinPrefab uses `useNewMecanim`,
        # while default slot 0 (root ActorInfo) uses `oriSkinUseNewMecanim`!
        ("oriSkinUseNewMecanim", "useNewMecanim"),
    ]

    ROOT_TO_SKIN_SAME = [
        "ArtSkinLobbyShowCamera",
        "ArtSkinLobbyNode",
        "ArtSkinLobbyShowMovie",
        "ArtSkinLobbyShowHighMovie",
        "ArtSkinLobbyShowMediumMovie",
        "PreloadAnimatorEffects",
        "useStateDrivenMecanim",
        "useMecanim",
        "ignoreActorInfoAnimatorSetting",
        "isHokSkin",
        "hasHokCameraAnim",
        "dontUseBaseRes",
        "bUseCodeAnimComponent",
        "LookAt",
        "LightConfig",
        "LobbyScale",
        "TransConfigs",
        "IdleShowConfigs",
        "CrossFadeTime",
        "CamInterpolateTime",
        "Cam02InterpolateTime",
        "Cam02InterpolateDuration",
        "useTimeline",
        "FallbackSkinId",
        "bDisableDirLight",
        "bUnityLight",
        "bShadowCameraFollowLobbyActor",
        "bDisableCameraOnLoaded",
        "bShouldPlaySecondComeAnim",
        "MSAA",
        "enemyCampUseDifferentArtSkinPrefab",
    ]

    # Optional skin-specific flags on root that should be cleared if donor omits them
    # (prevents old default-skin lobby/HoK/movie/Mecanim flags from clashing with donor!)
    ROOT_CLEAR_IF_ABSENT = {
        "oriSkinUseNewMecanim",
        "useStateDrivenMecanim",
        "useMecanim",
        "ArtSkinLobbyNode",
        "ArtSkinLobbyShowMovie",
        "ArtSkinLobbyShowHighMovie",
        "ArtSkinLobbyShowMediumMovie",
        "PreloadAnimatorEffects",
        "isHokSkin",
        "hasHokCameraAnim",
        "dontUseBaseRes",
        "ignoreActorInfoAnimatorSetting",
        "bDisableDirLight",
        "bUnityLight",
        "bShadowCameraFollowLobbyActor",
        "bDisableCameraOnLoaded",
        "bShouldPlaySecondComeAnim",
        "MSAA",
        "enemyCampUseDifferentArtSkinPrefab",
    }

    ROOT_SKIP_IF_EMPTY = {
        "LightConfig",
        "PreloadAnimatorEffects",
        "TransConfigs",
        "IdleShowConfigs",
    }

    def _remove_child(parent: Dict[str, Any], child_name: str) -> None:
        parent["children"] = [c for c in parent["children"] if c.get("name") != child_name]

    def _is_true_bool_node(node: Optional[Dict[str, Any]]) -> bool:
        if node is None:
            return False
        raw_v = mses_databin.dump_bdom(node).decode("utf-8", errors="ignore")
        return "VTrue" in raw_v or "True" in raw_v

    def _is_empty_bdom_node(node: Dict[str, Any]) -> bool:
        if node.get("children"):
            return False
        if node.get("val"):
            return False
        for k, v in node.get("attrs", []):
            if k == "V" and v:
                return False
        return True

    def _make_bool_bdom_node(name: str, val_bool: bool = True) -> Dict[str, Any]:
        return {
            "name": name,
            "attrs": [
                ("JT", b"Pri"),
                ("Type", b"System.Boolean"),
                ("V", b"True" if val_bool else b"False"),
            ],
            "val": b"",
            "children": [],
        }

    orig_root_sdm = _is_true_bool_node(_find_child(orig_root, "useStateDrivenMecanim"))
    # Track which SkinPrefab indices originally inherited ROOT's StateDrivenMecanim
    orig_inherited_sdm_indices: Set[int] = set()
    if orig_root_sdm:
        for i, elem in enumerate(orig_skins):
            if (
                not _is_true_bool_node(_find_child(elem, "ignoreActorInfoAnimatorSetting"))
                and not _is_true_bool_node(_find_child(elem, "useNewMecanim"))
                and not _is_true_bool_node(_find_child(elem, "useStateDrivenMecanim"))
            ):
                orig_inherited_sdm_indices.add(i)

    def get_skin_element(skin_id: int) -> Optional[Dict[str, Any]]:
        slot = skin_id - base_sid
        if slot == 0:
            ch = []
            for rname, sname in ROOT_TO_SKIN_RENAMED:
                rn = _find_child(orig_root, rname)
                if rn is not None:
                    c = copy.deepcopy(rn)
                    c["name"] = sname
                    ch.append(c)
            for fname in ROOT_TO_SKIN_SAME:
                rn = _find_child(orig_root, fname)
                if rn is not None:
                    ch.append(copy.deepcopy(rn))
            return {"name": "Element", "attrs": [], "val": b"", "children": ch}
        idx = _resolve_skin_prefab_index(orig_skins, hero_id, skin_id, (dlc_cfgs or {}).get(skin_id))
        if idx is not None and 0 <= idx < len(orig_skins):
            elem = copy.deepcopy(orig_skins[idx])
            # Preserve inherited StateDrivenMecanim if donor originally relied on ROOT's flag
            if idx in orig_inherited_sdm_indices and _find_child(elem, "useStateDrivenMecanim") is None:
                elem["children"].append(_make_bool_bdom_node("useStateDrivenMecanim", True))
            return elem
        return None

    changed = False
    swapped_skin_indices: Set[int] = set()
    for tid, did in sorted(hero_pairs.items()):
        t_slot = tid - base_sid
        d_slot = did - base_sid
        if t_slot == d_slot:
            continue
        donor_elem = get_skin_element(did)
        if donor_elem is None:
            continue
        evo5_prof = _EVO5_PROFILES.get(did)
        if evo5_prof is not None:
            _apply_evo5_to_actorinfo_elem(donor_elem, evo5_prof, all_goc_hashes)

        if t_slot == 0:
            # 1. Copy renamed root <-> skin fields (includes ArtPrefabLOD + oriSkinUseNewMecanim!)
            for rname, sname in ROOT_TO_SKIN_RENAMED:
                dn = _find_child(donor_elem, sname)
                if dn is not None:
                    _replace_or_set_child(tree, rname, dn)
                elif rname in ROOT_CLEAR_IF_ABSENT:
                    _remove_child(tree, rname)

            # 2. Copy all animation/Mecanim/HoK/camera/movie/lighting/scale fields
            for fname in ROOT_TO_SKIN_SAME:
                dn = _find_child(donor_elem, fname)
                if dn is not None:
                    if fname in ROOT_SKIP_IF_EMPTY and _is_empty_bdom_node(dn):
                        _remove_child(tree, fname)
                    else:
                        _replace_or_set_child(tree, fname, dn)
                elif fname in ROOT_CLEAR_IF_ABSENT:
                    _remove_child(tree, fname)

            # 3. Clean up conflicting legacy animator flags on root:
            #    - If root had `useNewMecanim`, convert to `oriSkinUseNewMecanim` (matches res mod on Tachi 542)
            #    - If donor enables `useStateDrivenMecanim` or `ignoreActorInfoAnimatorSetting`,
            #      remove legacy `useMecanim` on root so Unity uses the donor's StateDrivenMecanim controller!
            root_unm = _find_child(tree, "useNewMecanim")
            if root_unm is not None:
                if _find_child(tree, "oriSkinUseNewMecanim") is None and _is_true_bool_node(root_unm):
                    _replace_or_set_child(tree, "oriSkinUseNewMecanim", root_unm)
                _remove_child(tree, "useNewMecanim")

            donor_sdm = _is_true_bool_node(_find_child(donor_elem, "useStateDrivenMecanim"))
            donor_ign = _is_true_bool_node(_find_child(donor_elem, "ignoreActorInfoAnimatorSetting"))
            if donor_sdm or donor_ign:
                _remove_child(tree, "useMecanim")

            changed = True
        else:
            t_idx = _resolve_skin_prefab_index(orig_skins, hero_id, tid, (dlc_cfgs or {}).get(tid))
            if t_idx is not None and 0 <= t_idx < len(skin_prefab["children"]):
                orig_target = skin_prefab["children"][t_idx]
                orig_saved_id = _find_child(orig_target, "SavedSkinId")
                donor_elem["name"] = orig_target["name"]
                if not donor_elem["attrs"]:
                    donor_elem["attrs"] = copy.deepcopy(orig_target["attrs"])
                # CRITICAL: Always preserve target's original SavedSkinId so swapping one slot
                # NEVER shifts implicit indices of later skins in SkinPrefab[]!
                _remove_child(donor_elem, "SavedSkinId")
                if orig_saved_id is not None:
                    donor_elem["children"].append(copy.deepcopy(orig_saved_id))
                skin_prefab["children"][t_idx] = donor_elem
                swapped_skin_indices.add(t_idx)
                changed = True

    if not changed:
        return None

    # CRITICAL ANIMATOR / MECANIM ISOLATION (EXACT KPM RULE across all 47 Mecanim heroes!):
    # Every SkinPrefab[i] inherits ROOT.useStateDrivenMecanim UNLESS it carries
    # `ignoreActorInfoAnimatorSetting=True`!
    new_root_sdm = _is_true_bool_node(_find_child(tree, "useStateDrivenMecanim"))
    if (not orig_root_sdm) and new_root_sdm:
        # Case A (e.g. Hayate 13200->13215 Thứ Nguyên Vệ Thần, Murad, Violet, Liliana, Capheny):
        # ROOT gained `useStateDrivenMecanim=True` -> protect every non-SDM SkinPrefab so ALL
        # other skins keep their native S1/S2/S3 animations!
        for elem in skin_prefab["children"]:
            if (
                not _is_true_bool_node(_find_child(elem, "useStateDrivenMecanim"))
                and not _is_true_bool_node(_find_child(elem, "ignoreActorInfoAnimatorSetting"))
            ):
                elem["children"].append(_make_bool_bdom_node("ignoreActorInfoAnimatorSetting", True))
    elif orig_root_sdm and (not new_root_sdm):
        # Case B (e.g. Butterfly 11600->11611 Stacia, Dolia, Biron, Charlotte):
        # ROOT lost `useStateDrivenMecanim=True` -> preserve `useStateDrivenMecanim=True` on every
        # unmodded SkinPrefab that originally inherited it from ROOT!
        for i, elem in enumerate(skin_prefab["children"]):
            if i in swapped_skin_indices:
                continue
            if i in orig_inherited_sdm_indices and _find_child(elem, "useStateDrivenMecanim") is None:
                elem["children"].append(_make_bool_bdom_node("useStateDrivenMecanim", True))
    elif new_root_sdm and swapped_skin_indices:
        # Case C: ROOT stayed `useStateDrivenMecanim=True` and a non-SDM donor was placed in slot > 0
        for i in swapped_skin_indices:
            elem = skin_prefab["children"][i]
            if (
                not _is_true_bool_node(_find_child(elem, "useStateDrivenMecanim"))
                and not _is_true_bool_node(_find_child(elem, "ignoreActorInfoAnimatorSetting"))
            ):
                elem["children"].append(_make_bool_bdom_node("ignoreActorInfoAnimatorSetting", True))

    new_plain = mses_databin.dump_bdom(tree)
    hdr_magic = bytes.fromhex(meta["header_magic"]) if meta.get("compressed") and meta.get("header_magic") else b"\x22\x4a\x00\xef"
    return zstd_codec.compress_aov_bytes(new_plain, header_magic=hdr_magic, use_dict=bool(meta.get("used_dict", True)))


# Pure visual/audio event types safe to rewrite/clone without ever affecting lockstep gameplay
_SAFE_XML_VISUAL_EVENTS = set(desync_guard.PURE_LEAF_PRESENTATION_EVENTS)

# Read-only condition track event types (NO PRNG, NO gameplay side-effects)
_VISUAL_CONDITION_EVENTS = set(desync_guard.READONLY_VISUAL_CONDITION_EVENTS)


def _find_self_template_object(root: ET.Element) -> Tuple[str, str]:
    """Return `(id_str, objectName)` for the hero/caster `TemplateObject` in this Action XML."""
    tol = root.find("TemplateObjectList")
    if tol is not None:
        preferred = ("self", "攻击者", "_selfplayer", "selfplayer", "source")
        for to in tol.findall("TemplateObject"):
            on = to.attrib.get("objectName", "")
            if on.lower() in preferred or on in preferred:
                return to.attrib.get("id", "0"), on
        for to in tol.findall("TemplateObject"):
            if to.attrib.get("id") == "0":
                return "0", to.attrib.get("objectName", "self")
    return "0", "self"


def _is_bullet_action(root: ET.Element) -> bool:
    """Return True if this XML is a Bullet/Sub-Entity Action (where id=0 is `攻击者` / `bullet`)."""
    tol = root.find("TemplateObjectList")
    if tol is None:
        return False
    id0_name = ""
    has_bullet = False
    for to in tol.findall("TemplateObject"):
        on = to.attrib.get("objectName", "")
        if to.attrib.get("id") == "0":
            id0_name = on
        if on.lower() in ("bullet", "bullet1", "bullet2") or on == "攻击者":
            has_bullet = True
    return id0_name == "攻击者" or (has_bullet and id0_name.lower() != "self")


# All 11 pure-visual/beam/mesh/UI/minimap event types whose `hero_skill_effects/` prefab
# paths can be safely redirected to verified donor skin paths in Pass C (excluding SpawnObjectDuration)
_VISUAL_PREFAB_EVENT_ATTR: Dict[str, str] = {
    "TriggerParticle": "resourceName",
    "TriggerParticleTick": "resourceName",
    "MoveBeamDuration": "resourceName",
    "LinkEffectDuration": "resourceName",
    "ChangeActorMeshDuration": "prefabName",
    "ChangeActorMeshTick": "prefabName",
    "BattleUIAnimationDuration": "prefab",
    "BattleUIAnimationTick": "prefab",
    "MaterialSwitchDuration": "prefabName",
    "MinimapEffect": "effect",
    "ShowExtraBtnParticleDuration": "resourcePath",
}


def _set_disable_sound_skin_switch(ev: ET.Element) -> None:
    """
    CRITICAL (fixes silent non-default skin mods across all 131 heroes!):
    In AoV C#, `PlayHeroSoundTick.useSkinSwitch` defaults to `TRUE` when absent from XML!
    On non-default target skins (`tid % 100 > 0`), leaving `useSkinSwitch` absent causes AoV
    to append `_Skin{t_slot}` ON TOP OF `_Skin{d_slot}` (e.g. `Play_..._Skin15_Skin1`), which
    does not exist -> 100% silent! Always set/insert `<bool name="useSkinSwitch" value="false"/>`!
    """
    seen = False
    for ch in ev:
        if ch.tag == "bool" and ch.attrib.get("name") == "useSkinSwitch":
            ch.set("value", "false")
            seen = True
    if not seen:
        ET.SubElement(
            ev,
            "bool",
            {
                "name": "useSkinSwitch",
                "value": "false",
                "refParamName": "",
                "useRefParam": "false",
            },
        )


def _make_check_skin_track(
    skin_ids: List[int],
    self_id: str,
    self_name: str,
    negate: bool = False,
) -> Tuple[ET.Element, str]:
    """
    Build a clean AoV `CheckSkinIdVirtualTick` track checking `self` against `skinIdArray`.
    CRITICAL (verified on live iPhone & KPM): When `skinIdArray` includes a slot-0 skin
    (`sid % 100 == 0`, e.g. `13100`), AoV's `CheckSkinIdVirtualTick` matches ALL skins of
    that hero unless the Track itself ALSO carries `SkinAvatarFilterType="9"` (whitelist)
    with `<SkinOrAvatarList>` (or `"11"` blacklist when `negate=True`)!
    """
    tr_guid = str(uuid.uuid4())
    ev_guid = str(uuid.uuid4())
    uniq_sids = sorted(set(skin_ids))
    has_slot0 = any((s % 100) == 0 for s in uniq_sids)
    tr_attrs = {
        "trackName": "DirectMod_CheckSkin",
        "eventType": "CheckSkinIdVirtualTick",
        "guid": tr_guid,
        "enabled": "true",
        "useRefParam": "false",
        "refParamName": "",
        "r": "0.000",
        "g": "0.000",
        "b": "0.000",
        "execOnForceStopped": "false",
        "execOnActionCompleted": "false",
    }
    if has_slot0:
        tr_attrs["SkinAvatarFilterType"] = "11" if negate else "9"
    tr = ET.Element("Track", tr_attrs)
    ev = ET.SubElement(
        tr,
        "Event",
        {
            "eventName": "CheckSkinIdVirtualTick",
            "time": "0.000",
            "isDuration": "false",
            "guid": ev_guid,
        },
    )
    ET.SubElement(
        ev,
        "TemplateObject",
        {
            "name": "targetId",
            "id": self_id,
            "objectName": self_name,
            "isTemp": "false",
            "refParamName": "",
            "useRefParam": "false",
        },
    )
    if negate:
        ET.SubElement(
            ev,
            "bool",
            {
                "name": "useNegateValue",
                "value": "true",
                "refParamName": "",
                "useRefParam": "false",
            },
        )
    arr = ET.SubElement(
        ev,
        "Array",
        {
            "name": "skinIdArray",
            "refParamName": "",
            "useRefParam": "false",
            "type": "int",
        },
    )
    arr_sids = [s for s in uniq_sids if (s % 100) != 0] if (negate and has_slot0) else uniq_sids
    if not arr_sids:
        arr_sids = [99999]
    for sid in arr_sids:
        ET.SubElement(arr, "int", {"value": str(sid)})
    if has_slot0:
        for sid in uniq_sids:
            ET.SubElement(tr, "SkinOrAvatarList", {"id": str(sid)})
    return tr, tr_guid


def _insert_condition(tr: ET.Element, cond_idx: int, cond_guid: str, status_true: bool) -> None:
    """Insert `<Condition id=... guid=... status=... />` BEFORE `<Event>` (preserving AoV child order)."""
    cond_el = ET.Element(
        "Condition",
        {
            "id": str(cond_idx),
            "guid": cond_guid,
            "status": "true" if status_true else "false",
        },
    )
    # Place right before <Event> (or at end of existing <Condition> block)
    ins_pos = 0
    for idx, ch in enumerate(tr):
        if ch.tag == "Condition":
            ins_pos = idx + 1
        elif ch.tag == "Event":
            ins_pos = idx
            break
    tr.insert(ins_pos, cond_el)


def _set_disable_use_skin(ev: ET.Element) -> None:
    """Ensure `bUseSkin="false"` and `bUseSkinAdvance="false"` on rewritten donor particle tracks."""
    seen_use_skin = False
    for ch in ev:
        nm = ch.attrib.get("name", "")
        if ch.tag == "bool" and nm in ("bUseSkin", "bUseSkinAdvance", "applySkin"):
            ch.set("value", "false")
            if nm == "bUseSkin":
                seen_use_skin = True
    if not seen_use_skin:
        ET.SubElement(
            ev,
            "bool",
            {
                "name": "bUseSkin",
                "value": "false",
                "refParamName": "",
                "useRefParam": "false",
            },
        )


# Strictly scoped targeted fixes ONLY for the 3 requested heroes (150 Nakroth, 599 Billow, 536 Aoi).
# ZERO behavior changes for any other hero/skin!
_TARGETED_FIX_HEROES = frozenset({150, 599, 536})


def _set_no_dynamic_lod(ev: ET.Element) -> None:
    """Ensure `<bool name="bNoDynamicLod" value="true" />` on targeted particle tracks (matches KPM)."""
    for ch in ev:
        if ch.tag == "bool" and ch.attrib.get("name") == "bNoDynamicLod":
            ch.set("value", "true")
            return
    ET.SubElement(
        ev,
        "bool",
        {
            "name": "bNoDynamicLod",
            "value": "true",
            "refParamName": "",
            "useRefParam": "false",
        },
    )


def _disable_allow_empty_effect(ev: ET.Element) -> None:
    """Flip `<bool name="bAllowEmptyEffect" value="true" />` -> `"false"` on cloned Nakroth donor tracks."""
    for ch in ev:
        if ch.tag == "bool" and ch.attrib.get("name") == "bAllowEmptyEffect":
            if ch.attrib.get("value", "").lower() == "true":
                ch.set("value", "false")


def _apply_demorgan_slot0_filters(action: ET.Element, hero_id: int, hero_nz_sids: Set[int]) -> None:
    """
    Convert any 100% PURE-PRESENTATION `<Track>` whose `SkinAvatarFilterType` ("9"/"11") contains
    slot-0 (`hero_id * 100`) into a mathematically equivalent De Morgan filter containing ONLY
    non-zero skin IDs:
      - `ft="9"` (whitelist with slot-0 + nz_set) -> `ft="11"` (blacklist of `hero_nz_sids - nz_set`)
      - `ft="11"` (blacklist with slot-0 + nz_set) -> `ft="9"` (whitelist of `hero_nz_sids - nz_set`)
    STRICT ANTI-DESYNC GUARD: Uses `desync_guard.classify_pure_visual_tracks` so non-presentation
    gameplay tracks (`SpawnBulletTick`, `HitTriggerTick`, `MoveBulletDuration`, `RemoveBuffTick`,
    `CreateRandomNumTick`, `StopTrack/StopTracks` targeting gameplay, or any `CheckSkinId*` with
    a transitive gameplay dependent) are NEVER modified!
    """
    base_sid = hero_id * 100
    all_tracks = list(action.findall("Track"))
    pure_vis = desync_guard.classify_pure_visual_tracks(all_tracks)

    for ti, tr in enumerate(all_tracks):
        if ti not in pure_vis:
            continue
        ft = tr.attrib.get("SkinAvatarFilterType", "")
        if ft not in ("9", "11"):
            continue
        sids = set(_track_skin_ids(tr))
        if base_sid not in sids:
            continue
        nz_sids = {s for s in sids if (s % 100) != 0 and s != 99999}
        comp = sorted(hero_nz_sids - nz_sids)
        for old_el in list(tr.findall("SkinOrAvatarList")):
            tr.remove(old_el)
        if ft == "9":
            if not comp:
                tr.attrib.pop("SkinAvatarFilterType", None)
            else:
                tr.set("SkinAvatarFilterType", "11")
                for sid_v in comp:
                    ET.SubElement(tr, "SkinOrAvatarList", {"id": str(sid_v)})
        else:  # ft == "11"
            tr.set("SkinAvatarFilterType", "9")
            for sid_v in (comp if comp else [99999]):
                ET.SubElement(tr, "SkinOrAvatarList", {"id": str(sid_v)})


def _resolve_donor_particle_path(
    rval: str,
    did: int,
    all_goc_hashes: Set[int],
    hero_codename: Optional[str] = None,
) -> Tuple[Optional[str], Optional[str]]:
    """
    Resolve a `TriggerParticle`/`TriggerParticleTick` `resourceName` to its donor skin path.
    Supports both standard 4-segment paths (`prefab_skill_effects/hero_skill_effects/<hero>/<file>`)
    and 3-segment legacy paths (`prefab_skill_effects/hero_skill_effects/<file>`, e.g. Murad S2.xml
    `Libai_attack_spell02` and Violet S1.xml).
    Returns `(rewritten_donor_path, existing_skin_specific_path)`.
    """
    rlow = rval.lower()
    evo5_prof = _EVO5_PROFILES.get(did)
    if evo5_prof is not None:
        comp_from = evo5_prof.get("comp_upgrade_from")
        vfx_pref = evo5_prof.get("vfx_prefix", "")
        if comp_from and rlow.startswith(comp_from.lower()):
            tail_c = rval[len(comp_from):]
            cand_c = f"{vfx_pref}/{tail_c}"
            if desync_guard.aov_hash64(cand_c) in all_goc_hashes:
                return cand_c, None
    if not rlow.startswith("prefab_skill_effects/hero_skill_effects/"):
        return None, None
    parts = rval.split("/")
    # Already points to a specific 5-digit skin subfolder (e.g. .../13112/... or .../13215/...)
    if len(parts) >= 5 and parts[3].isdigit() and len(parts[3]) >= 5:
        return None, rval
    if (did % 100) == 0:
        return None, None
    candidates: List[str] = []
    if evo5_prof is not None:
        vfx_pref = evo5_prof.get("vfx_prefix", "")
        fn_tail = "/".join(parts[3:]) if len(parts) >= 4 else (parts[2] if len(parts) == 3 else "")
        if vfx_pref and fn_tail:
            candidates.append(f"{vfx_pref}/{fn_tail}")
    if len(parts) >= 4:
        hero_dir = "/".join(parts[:3])
        tail = "/".join(parts[3:])
        candidates.append(f"{hero_dir}/{did}/{tail}")
    elif len(parts) == 3 and hero_codename:
        # 3-segment path missing `<hero_dir>/` (e.g. Murad S2.xml Track 21 `Libai_attack_spell02`)
        candidates.append(f"{parts[0]}/{parts[1]}/{hero_codename}/{did}/{parts[2]}")
        candidates.append(f"{parts[0]}/{parts[1]}/{did}/{parts[2]}")
    for cand in candidates:
        if desync_guard.aov_hash64(cand) in all_goc_hashes:
            return cand, None
    return None, None


def _rewrite_particle_in_track(
    tr: ET.Element,
    did: int,
    all_goc_hashes: Set[int],
    collected_particles: Optional[Set[str]] = None,
    hero_codename: Optional[str] = None,
) -> bool:
    """
    If `tr` is a `TriggerParticle`/`TriggerParticleTick` pointing to a base hero particle path
    and the donor skin `did` has a verified override particle in `all_goc_hashes`, rewrite
    `resourceName` -> `{hero_dir}/{did}/{tail}` and disable `bUseSkin`/`bUseSkinAdvance`/`applySkin`.
    Also records any donor skin particle path into `collected_particles` for `AssetRef` preloading.
    """
    et = tr.attrib.get("eventType", "")
    if et not in ("TriggerParticle", "TriggerParticleTick"):
        return False
    ev = tr.find("Event")
    if ev is None:
        return False
    res_el = None
    for ch in ev:
        if ch.tag == "String" and ch.attrib.get("name") == "resourceName":
            res_el = ch
            break
    if res_el is None:
        return False
    rval = res_el.attrib.get("value", "").strip().replace("\\", "/")
    cand, existing_skin_path = _resolve_donor_particle_path(rval, did, all_goc_hashes, hero_codename)
    if existing_skin_path is not None:
        if collected_particles is not None:
            collected_particles.add(existing_skin_path)
        return False
    if cand is None:
        return False
    res_el.set("value", cand)
    _set_disable_use_skin(ev)
    if collected_particles is not None:
        collected_particles.add(cand)
    return True


def _sound_event_has_bank(
    ename: str,
    did: int,
    battlebank_skins: Set[int],
    battlebank_sfx_skins: Optional[Set[int]] = None,
    battlebank_vo_skins: Optional[Set[int]] = None,
) -> bool:
    el = ename.lower()
    is_vo = ("_vox" in el) or ("_voice" in el) or el.endswith("_vo")
    if is_vo and battlebank_vo_skins is not None:
        return did in battlebank_vo_skins
    if (not is_vo) and battlebank_sfx_skins is not None:
        return did in battlebank_sfx_skins
    return did in battlebank_skins


def _rewrite_sound_in_track(
    tr: ET.Element,
    did: int,
    battlebank_skins: Set[int],
    battlebank_sfx_skins: Optional[Set[int]] = None,
    battlebank_vo_skins: Optional[Set[int]] = None,
) -> bool:
    """If `tr` is a `PlayHeroSoundTick` without `_SkinN` and `did` has matching BattleBank, rewrite to `_Skin{d_slot}`."""
    if tr.attrib.get("eventType", "") != "PlayHeroSoundTick":
        return False
    d_slot = did % 100
    if d_slot == 0:
        return False
    ev = tr.find("Event")
    if ev is None:
        return False
    ev_el = None
    for ch in ev:
        if ch.tag == "String" and ch.attrib.get("name") == "eventName":
            ev_el = ch
            break
    if ev_el is None:
        return False
    ename = ev_el.attrib.get("value", "").strip()
    if not ename or re.search(r"_skin\d+$", ename, re.I):
        return False
    if not _sound_event_has_bank(ename, did, battlebank_skins, battlebank_sfx_skins, battlebank_vo_skins):
        return False
    ev_el.set("value", f"{ename}_Skin{d_slot}")
    # Strip legacy extraSkinId array on rewritten donor sound tracks (matches KPM!)
    for ch in list(ev):
        if ch.tag == "Array" and ch.attrib.get("name") == "extraSkinId":
            ev.remove(ch)
    return True


def _track_skin_ids(tr: ET.Element) -> List[int]:
    ids: List[int] = []
    for el in tr.findall("SkinOrAvatarList"):
        v = el.attrib.get("id", "")
        if v.isdigit():
            ids.append(int(v))
    for el in tr.findall(".//SkinOrAvatar"):
        v = el.attrib.get("id", "")
        if v.isdigit():
            ids.append(int(v))
    return ids


def _track_applies_to_skin(tr: ET.Element, sid: int) -> bool:
    ft = tr.attrib.get("SkinAvatarFilterType")
    sids = set(_track_skin_ids(tr))
    if not ft or not sids:
        return True
    if ft == "9":  # Whitelist
        return sid in sids
    if ft == "11":  # Blacklist
        return sid not in sids
    return True


def _exclude_skin_on_track(tr: ET.Element, tid: int) -> bool:
    """Prevent `tr` from firing for `tid` (without breaking any other skin)."""
    ft = tr.attrib.get("SkinAvatarFilterType")
    sids = _track_skin_ids(tr)
    if ft == "9":
        # Whitelist: remove `tid` from list (if it becomes empty, put dummy 99999 so it doesn't become global)
        removed = False
        for el in list(tr.findall("SkinOrAvatarList")):
            if el.attrib.get("id") == str(tid):
                tr.remove(el)
                removed = True
        if removed and not _track_skin_ids(tr):
            el = ET.SubElement(tr, "SkinOrAvatarList")
            el.set("id", "99999")
        return removed
    if ft == "11":
        if tid in sids:
            return False
        el = ET.SubElement(tr, "SkinOrAvatarList")
        el.set("id", str(tid))
        return True
    # No filter yet -> add Blacklist filter for `tid`
    tr.set("SkinAvatarFilterType", "11")
    el = ET.SubElement(tr, "SkinOrAvatarList")
    el.set("id", str(tid))
    return True


def _clone_track_clean(tr: ET.Element) -> ET.Element:
    """Deep-copy `tr` with fresh UUIDs and strip any `SkinAvatarFilterType` / `SkinOrAvatarList`."""
    cl = copy.deepcopy(tr)
    cl.set("guid", str(uuid.uuid4()))
    ev = cl.find("Event")
    if ev is not None and "guid" in ev.attrib:
        ev.set("guid", str(uuid.uuid4()))
    cl.attrib.pop("SkinAvatarFilterType", None)
    for old_el in list(cl.findall("SkinOrAvatarList")):
        cl.remove(old_el)
    return cl


def _clone_track_for_skin(tr: ET.Element, tid: int) -> ET.Element:
    """Deep-copy `tr` with fresh UUIDs and restrict it strictly to `tid` via SkinAvatarFilterType=9."""
    cl = _clone_track_clean(tr)
    cl.set("SkinAvatarFilterType", "9")
    el = ET.SubElement(cl, "SkinOrAvatarList")
    el.set("id", str(tid))
    return cl


def _patch_action_xml_tree(
    orig_xml_bytes: bytes,
    hero_pairs: Dict[int, int],
    all_goc_hashes: Set[int],
    battlebank_skins: Set[int],
    is_common: bool = False,
    collected_particles: Optional[Dict[int, Set[str]]] = None,
    collected_actions: Optional[Dict[int, Set[str]]] = None,
    hero_codename: Optional[str] = None,
    battlebank_sfx_skins: Optional[Set[int]] = None,
    battlebank_vo_skins: Optional[Set[int]] = None,
    hero_id: Optional[int] = None,
    xml_rel_name: Optional[str] = None,
    hero_nz_sids: Optional[Set[int]] = None,
) -> Tuple[Optional[bytes], Dict[str, int]]:
    """
    Full Anti-Desync-verified Actions XML skin-effect patcher (verified across all 131 heroes,
    SS/SSS/SSS+/Collab skins, Skill Actions, Bullet Actions `S2B1`/`U1B1`, and CommonActions):
      - Pass A: `<SkinOrAvatarList id="..." />` propagation. On Hero Actions when a slot-0 `tid`
                is added, converts `SkinAvatarFilterType` to a `CheckSkinIdVirtualTick` condition
                so Bullet Actions (e.g. Hayate 13215 `S1B1.xml`) match slot 0 reliably!
      - Pass B: On Hero Actions, converts `CheckSkinIdTick` / `CheckSkinIdVirtualTick` IN-PLACE
                to `CheckSkinIdVirtualTick` with `<Array name="skinIdArray" type="int">` (exact
                KPM method!), unlocking ALL 605 skin-gated tracks across all SS/SSS/SSS+/Collab
                skins (Murad Zenitsu `U1B11` Cut-In, Nakroth `15015`, Violet `u1b1_T3`, Lauriel
                `s1b11..s1b22`, Airi `s2b1_13011`, etc.) while collecting spawned `ActionName`s
                and `BattleUIAnimationDuration` prefabs for `AssetRef` preloading!
                On CommonActions, uses safe visual-only branch cloning.
      - Pass C: `TriggerParticle` / `TriggerParticleTick` donor skin prefab rewrite (supporting
                both 4-segment and 3-segment paths like Murad `S2.xml` `Libai_attack_spell02`!),
                gated via `CheckSkinIdVirtualTick` (`targetId=self`) instead of `SkinAvatarFilterType`
                so Bullet Actions (`S2B1.xml`, `U1B1.xml`) work 100% on slot 0 AND slot > 0!
      - Pass D: `PlayHeroSoundTick` donor `_Skin{slot}` battle SFX/VO rewrite (SFX/VO bank-aware,
                strips `extraSkinId`, gated via `CheckSkinIdVirtualTick`).
    All new `CheckSkinIdVirtualTick` tracks are appended BEFORE cloned tracks (`chk_idx < clone_idx`),
    existing track indices NEVER shift, and `extract_strict_logic_sig` stays 100% identical!
    """
    metrics = {"skinlist": 0, "checkskin": 0, "particles": 0, "sounds": 0}
    if b"<Project" not in orig_xml_bytes[:512]:
        return None, metrics

    try:
        xml_txt = orig_xml_bytes.decode("utf-8-sig", errors="replace")
        root = ET.fromstring(xml_txt)
    except Exception:
        return None, metrics

    action = root.find("Action")
    if action is None:
        return None, metrics

    orig_tracks = list(action.findall("Track"))
    if not orig_tracks:
        return None, metrics

    donor_to_targets: Dict[int, List[int]] = {}
    for tid, did in sorted(hero_pairs.items()):
        if tid != did:
            donor_to_targets.setdefault(did, []).append(tid)
    all_targets = set(hero_pairs.keys())
    if not donor_to_targets:
        return None, metrics

    self_id, self_name = _find_self_template_object(root)
    bullet_action = (not is_common) and _is_bullet_action(root)
    allowed_events = _SAFE_XML_VISUAL_EVENTS
    check_tracks_to_append: List[ET.Element] = []
    check_track_cache: Dict[Tuple[Tuple[int, ...], bool], Tuple[int, str]] = {}
    cloned_tracks_to_append: List[ET.Element] = []
    # Track Pass C / mixed-Pass B clones by original track index: orig_t_idx -> list of (pos_in_cloned_tracks, cl_guid)
    pass_c_clones_by_orig: Dict[int, List[Tuple[int, str]]] = {}
    changed = False

    def get_or_create_check_track(sids_key: Tuple[int, ...], negate: bool = False) -> Tuple[int, str]:
        cache_key = (sids_key, negate)
        if cache_key in check_track_cache:
            return check_track_cache[cache_key]
        chk_idx = len(orig_tracks) + len(check_tracks_to_append)
        chk_tr, chk_guid = _make_check_skin_track(list(sids_key), self_id, self_name, negate=negate)
        check_tracks_to_append.append(chk_tr)
        check_track_cache[cache_key] = (chk_idx, chk_guid)
        return chk_idx, chk_guid

    # Pre-compute condition dependents map & STRICT global pure-visual track classification!
    # Any track NOT in `pure_vis_indices` is deterministic lockstep gameplay and MUST NEVER have
    # its SkinAvatarFilterType, <SkinOrAvatarList>, or CheckSkinId* gate mutated (ALL 131 HEROES!).
    dependents: Dict[int, List[int]] = {}
    for t_idx, tr in enumerate(orig_tracks):
        for cond in tr.findall("Condition"):
            cid_s = cond.attrib.get("id", "")
            if cid_s.isdigit():
                dependents.setdefault(int(cid_s), []).append(t_idx)
    pure_vis_indices = desync_guard.classify_pure_visual_tracks(orig_tracks)

    # Track effective skin applicability per original track index (for Pass C/D after Pass A)
    # None -> applies to all skins; (is_whitelist, set_of_sids) -> restricted
    track_filter_override: Dict[int, Tuple[bool, Set[int]]] = {}

    # Pass A: Propagate `<SkinOrAvatarList id="..." />` — STRICTLY PURE-VISUAL TRACKS ONLY (ALL 131 HEROES!)
    for t_idx, tr in enumerate(orig_tracks):
        et = tr.attrib.get("eventType", "")
        sids = _track_skin_ids(tr)
        if not sids:
            continue
        if t_idx not in pure_vis_indices:
            # GLOBAL ANTI-DESYNC (ALL 131 HEROES): Never mutate skin filters on deterministic
            # gameplay tracks (HitTriggerTick, SpawnBulletTick, RemoveBuffTick, WZRemoveBuffTick,
            # SimpleSpawnBuffTick, RemoveBulletTick, SpawnObjectDuration, MoveBulletDuration,
            # SetCollisionTick, CreateRandomNumTick, CheckRandomRangeTick, gameplay StopTrack, etc.)!
            continue
        ft = tr.attrib.get("SkinAvatarFilterType", "")
        sid_set = set(sids)
        orig_sid_set = set(sids)
        slot0_touched = False
        nonzero_tid_added = False
        for tid, did in sorted(hero_pairs.items()):
            if did in orig_sid_set and tid not in sid_set:
                sid_set.add(tid)
                if (tid % 100) == 0:
                    slot0_touched = True
                else:
                    nonzero_tid_added = True
            elif tid in orig_sid_set and did not in orig_sid_set:
                sid_set.discard(tid)
                if (tid % 100) == 0:
                    slot0_touched = True

        if sid_set == orig_sid_set:
            continue

        if not sid_set:
            sid_set.add(99999)

        if bullet_action and slot0_touched and ft in ("9", "11"):
            # On Bullet Actions (e.g. Hayate 13215 S1B1.xml) where SkinAvatarFilterType fails for
            # slot 0, use CheckSkinIdVirtualTick. CRITICAL: for `ft == "11"` (blacklist), ALWAYS
            # use a dedicated `negate=True` check track with `status_true=True` (NEVER `status="false"`
            # on an `ft=9` track, which breaks unmodded skins!).
            chk_idx, chk_guid = get_or_create_check_track(tuple(sorted(sid_set)), negate=(ft == "11"))
            tr.attrib.pop("SkinAvatarFilterType", None)
            for old_el in list(tr.findall("SkinOrAvatarList")):
                tr.remove(old_el)
            _insert_condition(tr, chk_idx, chk_guid, status_true=True)
            track_filter_override[t_idx] = (ft == "9", set(sid_set))
            metrics["skinlist"] += 1
            changed = True
        else:
            # EXACT KPM METHOD on Hero Actions & CommonActions: preserve SkinAvatarFilterType="9"/"11"
            # directly on `<Track>` (keeps PlayAnimDuration / ChangeAnimDuration working 100% for ALL
            # skins — fixes Hayate S1 & S3 animations across all 36 heroes!).
            for old_el in list(tr.findall("SkinOrAvatarList")):
                tr.remove(old_el)
            for sid_v in sorted(sid_set):
                el = ET.SubElement(tr, "SkinOrAvatarList")
                el.set("id", str(sid_v))
            metrics["skinlist"] += 1
            changed = True

        # If any modded `tid` was added to a skin-specific PlayHeroSoundTick or visual prefab
        # track (e.g. Back.xml / U1.xml `..._Skin15`), disable auto-suffixing so AoV NEVER
        # double-appends `_Skin{t_slot}` on non-default targets (and matches KPM on slot 0)!
        if ft == "9":
            ev_a = tr.find("Event")
            if ev_a is not None:
                if et == "PlayHeroSoundTick":
                    for ch in ev_a:
                        if ch.tag == "String" and ch.attrib.get("name") == "eventName":
                            if re.search(r"_skin\d+$", ch.attrib.get("value", ""), re.I):
                                _set_disable_sound_skin_switch(ev_a)
                            break
                elif et in _VISUAL_PREFAB_EVENT_ATTR:
                    aname = _VISUAL_PREFAB_EVENT_ATTR[et]
                    for ch in ev_a:
                        if ch.tag == "String" and ch.attrib.get("name") == aname:
                            parts = ch.attrib.get("value", "").strip().replace("\\", "/").split("/")
                            if len(parts) >= 5 and parts[3].isdigit() and len(parts[3]) >= 5:
                                _set_disable_use_skin(ev_a)
                            break

    def effective_applies_to_skin(t_idx: int, tr: ET.Element, sid: int) -> bool:
        if t_idx in track_filter_override:
            is_wl, sset = track_filter_override[t_idx]
            return (sid in sset) if is_wl else (sid not in sset)
        return _track_applies_to_skin(tr, sid)

    # Pass B: Handle CheckSkinIdTick / CheckSkinIdVirtualTick tracks (BOTH `skinId` AND `skinIdArray`!)
    check_skin_tracks: Dict[int, Tuple[Set[int], bool]] = {}  # idx -> ({skinIds}, is_positive)
    relevant_sids = set(donor_to_targets.keys()) | all_targets
    for idx, tr in enumerate(orig_tracks):
        if tr.attrib.get("enabled") == "false":
            continue
        et = tr.attrib.get("eventType", "")
        if et not in ("CheckSkinIdTick", "CheckSkinIdVirtualTick"):
            continue
        ev = tr.find("Event")
        if ev is None:
            continue
        c_sids: Set[int] = set()
        b_equal = True
        use_neg = False
        for ch in ev:
            nm = ch.attrib.get("name", "")
            val = ch.attrib.get("value", "")
            if nm == "skinId" and val.isdigit():
                iv = int(val)
                if iv > 0:
                    c_sids.add(iv)
            elif ch.tag == "Array" and nm == "skinIdArray":
                for sub in ch:
                    sv = sub.attrib.get("value", "")
                    if sv.isdigit():
                        iv = int(sv)
                        if iv > 0:
                            c_sids.add(iv)
            elif nm == "bEqual":
                b_equal = val.lower() != "false"
            elif nm == "useNegateValue":
                use_neg = val.lower() == "true"
        if not (c_sids & relevant_sids):
            continue

        if (not is_common) and (idx in pure_vis_indices):
            # GLOBAL ANTI-DESYNC (ALL 131 HEROES): Only rewrite CheckSkinId* IN-PLACE when
            # 100% of its transitive dependents are pure-presentation tracks (`idx in pure_vis_indices`)!
            # Any CheckSkinId* gating gameplay tracks (SpawnBulletTick, HitTriggerTick, RemoveBuffTick,
            # MoveBulletDuration, SetCollisionTick, CreateRandomNumTick, gameplay StopTracks, etc.)
            # stays 100% UNTOUCHED, while its direct pure-visual dependents are rescued via safe cloning!
            new_sids = set(c_sids)
            for tid, did in sorted(hero_pairs.items()):
                if did in c_sids:
                    new_sids.add(tid)
                elif tid in c_sids and did not in c_sids:
                    new_sids.discard(tid)
            if not new_sids:
                new_sids.add(99999)
            if new_sids != c_sids:
                tr.set("eventType", "CheckSkinIdVirtualTick")
                ev.set("eventName", "CheckSkinIdVirtualTick")
                for ch in list(ev):
                    nm = ch.attrib.get("name", "")
                    if nm in ("skinId", "skinIdArray", "bEqual", "bSkipLogicCheck", "useNegateValue"):
                        ev.remove(ch)
                final_negate = (not b_equal) ^ use_neg
                sorted_new = sorted(new_sids)
                has_slot0 = any((s % 100) == 0 for s in sorted_new)
                if final_negate:
                    ET.SubElement(
                        ev,
                        "bool",
                        {
                            "name": "useNegateValue",
                            "value": "true",
                            "refParamName": "",
                            "useRefParam": "false",
                        },
                    )
                arr = ET.SubElement(
                    ev,
                    "Array",
                    {
                        "name": "skinIdArray",
                        "refParamName": "",
                        "useRefParam": "false",
                        "type": "int",
                    },
                )
                arr_sids = [s for s in sorted_new if (s % 100) != 0] if (final_negate and has_slot0) else sorted_new
                if not arr_sids:
                    arr_sids = [99999]
                for sid_v in arr_sids:
                    ET.SubElement(arr, "int", {"value": str(sid_v)})
                # CRITICAL (exact KPM fix): When `new_sids` includes a slot-0 skin (e.g. 13100),
                # guard the CheckSkinIdVirtualTick Track itself with SkinAvatarFilterType="9"/"11"
                # + <SkinOrAvatarList> so slot-0 NEVER leaks onto non-modded skins of the hero
                # (fixes Murad C3 Zenitsu Cut-In appearing on all Murad skins)!
                if has_slot0:
                    for old_sl in list(tr.findall("SkinOrAvatarList")):
                        tr.remove(old_sl)
                    tr.set("SkinAvatarFilterType", "11" if final_negate else "9")
                    for sid_v in sorted_new:
                        ET.SubElement(tr, "SkinOrAvatarList", {"id": str(sid_v)})
                metrics["checkskin"] += 1
                changed = True
        else:
            # CommonActions OR mixed/gameplay-gating CheckSkinId* on Hero Actions:
            # NEVER mutate the CheckSkinId* track itself (0% gameplay desync!); instead queue it
            # for safe visual-only branch cloning of its direct pure-presentation dependents!
            is_pos = b_equal ^ use_neg
            check_skin_tracks[idx] = (c_sids, is_pos)

    # Safe visual-only branch cloning for CommonActions, Logic CheckSkinIdTick (lacking bSkipLogicCheck="true"),
    # and mixed gameplay+visual CheckSkinId* gates!
    pass_b_cloned_tids: Dict[int, Set[int]] = {}
    if check_skin_tracks:
        for t_idx, tr in enumerate(orig_tracks):
            if tr.attrib.get("enabled") == "false":
                continue
            if t_idx not in pure_vis_indices:
                continue
            et = tr.attrib.get("eventType", "")
            if et not in allowed_events:
                continue
            conds = tr.findall("Condition")
            if not conds:
                continue
            for cond in conds:
                cid_s = cond.attrib.get("id", "")
                if not cid_s.isdigit():
                    continue
                c_idx = int(cid_s)
                if c_idx not in check_skin_tracks:
                    continue
                c_sids, is_pos = check_skin_tracks[c_idx]
                st_true = cond.attrib.get("status", "true").lower() == "true"
                want_match = (is_pos == st_true)

                matched_donors = sorted(c_sids & set(donor_to_targets.keys()))
                matched_targets = sorted(c_sids & all_targets)

                if matched_donors:
                    if want_match:
                        cloned_tids: Set[int] = set()
                        for did in matched_donors:
                            for tid in donor_to_targets[did]:
                                if tid in cloned_tids:
                                    continue
                                cloned_tids.add(tid)
                                pass_b_cloned_tids.setdefault(t_idx, set()).add(tid)
                                if bullet_action and (tid % 100) == 0:
                                    chk_idx_b, chk_guid_b = get_or_create_check_track((tid,), negate=False)
                                    cl = _clone_track_clean(tr)
                                    for c2 in list(cl.findall("Condition")):
                                        if c2.attrib.get("id") == cid_s:
                                            cl.remove(c2)
                                    _insert_condition(cl, chk_idx_b, chk_guid_b, status_true=True)
                                else:
                                    cl = _clone_track_for_skin(tr, tid)
                                    for c2 in list(cl.findall("Condition")):
                                        if c2.attrib.get("id") == cid_s:
                                            cl.remove(c2)
                                cl_ev_b = cl.find("Event")
                                if cl_ev_b is not None:
                                    if et == "PlayHeroSoundTick":
                                        for ch_b in cl_ev_b:
                                            if ch_b.tag == "String" and ch_b.attrib.get("name") == "eventName":
                                                en_b = ch_b.attrib.get("value", "").strip()
                                                if re.search(r"_skin\d+$", en_b, re.I):
                                                    _set_disable_sound_skin_switch(cl_ev_b)
                                                elif (not is_common) and en_b and (did % 100) > 0:
                                                    evo5_b = _EVO5_PROFILES.get(did)
                                                    if evo5_b is not None:
                                                        el_b = en_b.lower()
                                                        is_vo_b = ("_vo_" in el_b) or ("_vox" in el_b) or ("_voice" in el_b) or el_b.endswith("_vo") or ("tiaoxin" in el_b)
                                                        ch_b.set("value", f"{en_b}{evo5_b['vo_suffix'] if is_vo_b else evo5_b['sfx_suffix']}")
                                                        _set_disable_sound_skin_switch(cl_ev_b)
                                                    elif _sound_event_has_bank(en_b, did, battlebank_skins, battlebank_sfx_skins, battlebank_vo_skins):
                                                        ch_b.set("value", f"{en_b}_Skin{did % 100}")
                                                        _set_disable_sound_skin_switch(cl_ev_b)
                                                break
                                    elif et in _VISUAL_PREFAB_EVENT_ATTR:
                                        aname_b = _VISUAL_PREFAB_EVENT_ATTR[et]
                                        for ch_b in cl_ev_b:
                                            if ch_b.tag == "String" and ch_b.attrib.get("name") == aname_b:
                                                pval_b = ch_b.attrib.get("value", "").strip().replace("\\", "/")
                                                parts_b = pval_b.split("/")
                                                if len(parts_b) >= 5 and parts_b[3].isdigit() and len(parts_b[3]) >= 5:
                                                    if et not in ("ChangeActorMeshDuration", "ChangeActorMeshTick"):
                                                        _set_disable_use_skin(cl_ev_b)
                                                    if collected_particles is not None:
                                                        collected_particles.setdefault(tid, set()).add(pval_b)
                                                elif (not is_common) and (did % 100) > 0:
                                                    cand_b, _ = _resolve_donor_particle_path(pval_b, did, all_goc_hashes, hero_codename)
                                                    if cand_b is not None:
                                                        ch_b.set("value", cand_b)
                                                        if et not in ("ChangeActorMeshDuration", "ChangeActorMeshTick"):
                                                            _set_disable_use_skin(cl_ev_b)
                                                        if hero_id in _TARGETED_FIX_HEROES and et in ("TriggerParticle", "TriggerParticleTick"):
                                                            _set_no_dynamic_lod(cl_ev_b)
                                                            if hero_id == 150:
                                                                _disable_allow_empty_effect(cl_ev_b)
                                                        if collected_particles is not None:
                                                            collected_particles.setdefault(tid, set()).add(cand_b)
                                                break
                                cl_pos_b = len(cloned_tracks_to_append)
                                cloned_tracks_to_append.append(cl)
                                if not is_common:
                                    pass_c_clones_by_orig.setdefault(t_idx, []).append((cl_pos_b, cl.attrib.get("guid", "")))
                                metrics["checkskin"] += 1
                                changed = True
                    else:
                        for did in matched_donors:
                            for tid in donor_to_targets[did]:
                                if bullet_action and (tid % 100) == 0:
                                    neg_idx_b, neg_guid_b = get_or_create_check_track((tid,), negate=True)
                                    _insert_condition(tr, neg_idx_b, neg_guid_b, status_true=True)
                                    metrics["checkskin"] += 1
                                    changed = True
                                elif _exclude_skin_on_track(tr, tid):
                                    metrics["checkskin"] += 1
                                    changed = True
                if matched_targets and want_match:
                    for tid in matched_targets:
                        if hero_pairs.get(tid) in c_sids:
                            continue
                        if bullet_action and (tid % 100) == 0:
                            neg_idx_b, neg_guid_b = get_or_create_check_track((tid,), negate=True)
                            _insert_condition(tr, neg_idx_b, neg_guid_b, status_true=True)
                            metrics["checkskin"] += 1
                            changed = True
                        elif _exclude_skin_on_track(tr, tid):
                            metrics["checkskin"] += 1
                            changed = True

    # Pass C & D (Hero Actions only — not CommonActions): Automatic Particle & Sound rewriting
    # STRICTLY PURE-VISUAL TRACKS ONLY (`t_idx in pure_vis_indices`) so gameplay tracks depending on
    # a visual track (e.g. Krixi U1E1, Astrid S2E55, Evita s1b123/u2b*) NEVER get suppressed!
    if not is_common:
        for t_idx, tr in enumerate(orig_tracks):
            if tr.attrib.get("enabled") == "false":
                continue
            if t_idx not in pure_vis_indices:
                continue
            et = tr.attrib.get("eventType", "")
            ev = tr.find("Event")
            if ev is None:
                continue

            # Collect donor BattleUIAnimationDuration prefabs (e.g. Murad 13112 `LiBai_Cutin` & `LiBai_Cutin_Camera`)
            if et == "BattleUIAnimationDuration" and collected_particles is not None:
                for ch in ev:
                    if ch.tag == "String" and ch.attrib.get("name") == "prefab":
                        pval = ch.attrib.get("value", "").strip().replace("\\", "/")
                        if pval:
                            for did, tids in donor_to_targets.items():
                                if f"/{did}/" in pval.lower():
                                    for tid in tids:
                                        collected_particles.setdefault(tid, set()).add(pval)

            # Pass C: Rewrite ALL 11 pure-visual/beam/mesh/UI/minimap event types verified against
            # `all_goc_hashes` (TriggerParticle*, MoveBeamDuration, LinkEffectDuration,
            # ChangeActorMesh*, BattleUIAnimation*, MaterialSwitchDuration, MinimapEffect, etc.)!
            if et in _VISUAL_PREFAB_EVENT_ATTR:
                attr_name = _VISUAL_PREFAB_EVENT_ATTR[et]
                res_el = None
                for ch in ev:
                    if ch.tag == "String" and ch.attrib.get("name") == attr_name:
                        res_el = ch
                        break
                if res_el is None:
                    continue
                rval = res_el.attrib.get("value", "").strip().replace("\\", "/")
                rlow_c = rval.lower()
                is_evo_comp = (
                    rlow_c.startswith("prefab_skill_effects/component_effects/")
                    and any(d in _EVO5_PROFILES for d in donor_to_targets)
                )
                if not rlow_c.startswith("prefab_skill_effects/hero_skill_effects/") and not is_evo_comp:
                    continue

                # Check if already pointing to a 5-digit skin subfolder (record for AssetRef preloading!)
                parts = rval.split("/")
                if (not is_evo_comp) and len(parts) >= 5 and parts[3].isdigit() and len(parts[3]) >= 5:
                    if collected_particles is not None:
                        sid_folder = int(parts[3])
                        for tid, did in sorted(hero_pairs.items()):
                            if sid_folder == did or effective_applies_to_skin(t_idx, tr, tid):
                                collected_particles.setdefault(tid, set()).add(rval)
                    continue

                suppressed_tids: List[int] = []
                use_check_cond = bullet_action
                for tid, did in sorted(hero_pairs.items()):
                    if (did % 100) == 0:
                        continue
                    if tid in pass_b_cloned_tids.get(t_idx, ()):
                        continue
                    if not effective_applies_to_skin(t_idx, tr, tid):
                        continue
                    cand, _ = _resolve_donor_particle_path(rval, did, all_goc_hashes, hero_codename)
                    if cand is None:
                        # Scoped Nakroth (150) U1.xml fix: suppress base `hanxin_attack03_spell02`
                        # (red default slash) when the donor skin (e.g. 15009/15015/15016/15017)
                        # does not have a `hanxin_attack03_spell02` override.
                        if (
                            hero_id == 150
                            and (xml_rel_name or "").lower().endswith("/u1.xml")
                            and rval.lower().endswith("/hanxin_attack03_spell02")
                        ):
                            suppressed_tids.append(tid)
                            changed = True
                        continue
                    if use_check_cond and (tid % 100) == 0:
                        chk_idx, chk_guid = get_or_create_check_track((tid,), negate=False)
                        cl = _clone_track_clean(tr)
                        _insert_condition(cl, chk_idx, chk_guid, status_true=True)
                    else:
                        # Direct SkinAvatarFilterType="9" on non-bullet Hero Actions & slot>0 targets
                        # (matches native AoV & KPM: zero CheckSkinIdVirtualTick overhead, zero
                        # backward-index conditions — fixes Nakroth 15009 U1 & Billow 59903 Swim!)
                        cl = _clone_track_for_skin(tr, tid)
                    cl_ev = cl.find("Event")
                    if cl_ev is not None:
                        for ch in cl_ev:
                            if ch.tag == "String" and ch.attrib.get("name") == attr_name:
                                ch.set("value", cand)
                                break
                        # ChangeActorMeshDuration/Tick has no `bUseSkin` field in AoV C#
                        if et not in ("ChangeActorMeshDuration", "ChangeActorMeshTick"):
                            _set_disable_use_skin(cl_ev)
                        # Strictly scoped fixes ONLY for heroes 150 (Nakroth), 599 (Billow), 536 (Aoi):
                        if hero_id in _TARGETED_FIX_HEROES and et in ("TriggerParticle", "TriggerParticleTick"):
                            _set_no_dynamic_lod(cl_ev)
                            if hero_id == 150:
                                _disable_allow_empty_effect(cl_ev)
                    cl_pos = len(cloned_tracks_to_append)
                    cloned_tracks_to_append.append(cl)
                    pass_c_clones_by_orig.setdefault(t_idx, []).append((cl_pos, cl.attrib.get("guid", "")))
                    suppressed_tids.append(tid)
                    if collected_particles is not None:
                        collected_particles.setdefault(tid, set()).add(cand)
                    metrics["particles"] += 1
                    changed = True

                # Suppress original track for all modded `tid`s
                for tid in suppressed_tids:
                    if use_check_cond and (tid % 100) == 0:
                        neg_idx, neg_guid = get_or_create_check_track((tid,), negate=True)
                        _insert_condition(tr, neg_idx, neg_guid, status_true=True)
                    else:
                        _exclude_skin_on_track(tr, tid)

            # Pass D: PlayHeroSoundTick donor battle SFX/VO (EXACT KPM method!)
            # Uses SkinAvatarFilterType="9"/"11" directly on PlayHeroSoundTick, preserves
            # `<Array name="extraSkinId">`, AND ALWAYS inserts `<bool name="useSkinSwitch" value="false"/>`
            # so non-default skin mods (`tid % 100 > 0`) NEVER double-append `_Skin{t_slot}`!
            elif et == "PlayHeroSoundTick":
                ev_el = None
                for ch in ev:
                    if ch.tag == "String" and ch.attrib.get("name") == "eventName":
                        ev_el = ch
                        break
                if ev_el is None:
                    continue
                ename = ev_el.attrib.get("value", "").strip()
                if not ename or re.search(r"_skin\d+$", ename, re.I):
                    continue
                for tid, did in sorted(hero_pairs.items()):
                    d_slot = did % 100
                    if d_slot == 0:
                        continue
                    if tid in pass_b_cloned_tids.get(t_idx, ()):
                        continue
                    evo5_prof = _EVO5_PROFILES.get(did)
                    if evo5_prof is not None:
                        if not effective_applies_to_skin(t_idx, tr, tid):
                            continue
                        el_s = ename.lower()
                        is_vo_ev = ("_vo_" in el_s) or ("_vox" in el_s) or ("_voice" in el_s) or el_s.endswith("_vo") or ("tiaoxin" in el_s)
                        donor_ename = f"{ename}{evo5_prof['vo_suffix'] if is_vo_ev else evo5_prof['sfx_suffix']}"
                    else:
                        if not _sound_event_has_bank(ename, did, battlebank_skins, battlebank_sfx_skins, battlebank_vo_skins):
                            continue
                        if not effective_applies_to_skin(t_idx, tr, tid):
                            continue
                        donor_ename = f"{ename}_Skin{d_slot}"
                    cl = _clone_track_for_skin(tr, tid)
                    cl_ev = cl.find("Event")
                    if cl_ev is not None:
                        for ch in cl_ev:
                            if ch.tag == "String" and ch.attrib.get("name") == "eventName":
                                ch.set("value", donor_ename)
                                break
                        _set_disable_sound_skin_switch(cl_ev)
                    cloned_tracks_to_append.append(cl)
                    _exclude_skin_on_track(tr, tid)
                    metrics["sounds"] += 1
                    changed = True

    # Strictly scoped CommonActions Recall VFX for EVO 5 donors ONLY (pure-visual TriggerParticle* tracks!)
    if is_common and xml_rel_name and xml_rel_name.lower().endswith(("back.xml", "quickback.xml")):
        evo_recall_targets = [(tid, did, _EVO5_PROFILES[did]) for tid, did in sorted(hero_pairs.items()) if did in _EVO5_PROFILES]
        if evo_recall_targets:
            for tr in orig_tracks:
                if tr.attrib.get("enabled") == "false":
                    continue
                et = tr.attrib.get("eventType", "")
                if et not in ("TriggerParticle", "TriggerParticleTick"):
                    continue
                ev = tr.find("Event")
                if ev is None:
                    continue
                res_el = None
                for ch in ev:
                    if ch.tag == "String" and ch.attrib.get("name") == "resourceName":
                        res_el = ch
                        break
                if res_el is None:
                    continue
                rval_b = res_el.attrib.get("value", "").strip().lower()
                ref_p = res_el.attrib.get("refParamName", "").strip()
                ft_b = tr.attrib.get("SkinAvatarFilterType", "")
                if tr.findall("Condition"):
                    continue
                # Match universal Recall start (`strReturnCityEffectPath` / `huicheng_tongyong_01`)
                # and Recall finish (`strReturnCityFall` / `huijidi_01`) tracks only!
                recall_fn = None
                if (ft_b in ("", "11")) and (ref_p == "strReturnCityEffectPath" or rval_b.endswith("/huicheng_tongyong_01")):
                    recall_fn = "huicheng_tongyong_01"
                elif (ft_b in ("", "11")) and (ref_p == "strReturnCityFall" or rval_b.endswith("/huijidi_01")):
                    recall_fn = "huijidi_01"
                if recall_fn is None:
                    continue
                for tid, did, eprof in evo_recall_targets:
                    vfx_pref = eprof.get("vfx_prefix", "")
                    cand_r = f"{vfx_pref}/{recall_fn}"
                    if not vfx_pref or desync_guard.aov_hash64(cand_r) not in all_goc_hashes:
                        continue
                    cl = _clone_track_for_skin(tr, tid)
                    cl_ev = cl.find("Event")
                    if cl_ev is not None:
                        for ch in cl_ev:
                            if ch.tag == "String" and ch.attrib.get("name") == "resourceName":
                                ch.set("value", cand_r)
                                ch.set("refParamName", "")
                                ch.set("useRefParam", "false")
                                break
                        _set_disable_use_skin(cl_ev)
                    cloned_tracks_to_append.append(cl)
                    _exclude_skin_on_track(tr, tid)
                    metrics["particles"] += 1
                    changed = True

    if not changed:
        return None, metrics

    # Universal StopTrack / StopTracks propagation for ALL Pass C cloned tracks!
    # ANTI-DESYNC & ANTI-RECONNECT-DESYNC GUARD:
    # NEVER mutate a gameplay `StopTracks` / `StopTrack` track (`t_idx not in pure_vis_indices`)
    # because `LAGE.StopTracks` runs inside Lockstep Logic (e.g. Hayate `A1B1.xml` T[14]/T[15],
    # Violet `U1.xml` T[17], Aoi `S2B1.xml`/`S2E10`/`S2E12`, Allain `S21B1`, Biron `S2B3`, Billow `u1b1`)!
    # Instead, emit dedicated pure-visual `StopTrack` tracks targeting each cloned visual track,
    # inheriting the cloned track's skin filter so modded slot-0 particles (like Hayate 13200->13215
    # `A1B1.xml` T[20]/T[21]) ARE stopped cleanly without touching 1 byte of any GP `StopTracks`!
    if pass_c_clones_by_orig:
        clone_base_idx = len(orig_tracks) + len(check_tracks_to_append)
        extra_stop_tracks: List[ET.Element] = []

        def _make_visual_stop_track(src_tr: ET.Element, src_ev: ET.Element, cl_pos: int, cl_guid: str) -> ET.Element:
            final_cl_idx = clone_base_idx + cl_pos
            cl_tr = cloned_tracks_to_append[cl_pos]
            st_cl = ET.Element("Track")
            for ak, av in src_tr.attrib.items():
                if ak in ("SkinAvatarFilterType",):
                    continue
                st_cl.set(ak, av)
            st_cl.set("trackName", f"StopTrack_vis_{final_cl_idx}")
            st_cl.set("eventType", "StopTrack")
            st_cl.set("guid", str(uuid.uuid4()))
            # Inherit the cloned visual track's skin filter (if any) instead of a conflicting donor-only filter on src_tr
            cl_ft = cl_tr.attrib.get("SkinAvatarFilterType", "")
            cl_sids = _track_skin_ids(cl_tr)
            if cl_ft and cl_sids:
                st_cl.set("SkinAvatarFilterType", cl_ft)
            for c_el in src_tr.findall("Condition"):
                st_cl.append(copy.deepcopy(c_el))
            ev_attrs = dict(src_ev.attrib)
            ev_attrs["eventName"] = "StopTrack"
            if "guid" in ev_attrs:
                ev_attrs["guid"] = str(uuid.uuid4())
            st_ev = ET.SubElement(st_cl, "Event", ev_attrs)
            ET.SubElement(
                st_ev,
                "TrackObject",
                {
                    "name": "trackId",
                    "id": str(final_cl_idx),
                    "guid": cl_guid,
                    "refParamName": "",
                    "useRefParam": "false",
                },
            )
            for ch_s in src_ev:
                if ch_s.attrib.get("name") == "alsoStopNotStartedTrack":
                    st_ev.append(copy.deepcopy(ch_s))
                    break
            if cl_ft and cl_sids:
                for sid_v in cl_sids:
                    ET.SubElement(st_cl, "SkinOrAvatarList", {"id": str(sid_v)})
            return st_cl

        for t_idx, tr in enumerate(orig_tracks):
            if tr.attrib.get("enabled") == "false":
                continue
            et = tr.attrib.get("eventType", "")
            ev = tr.find("Event")
            if ev is None:
                continue
            if et == "StopTrack":
                t_obj = None
                for ch in ev:
                    if ch.tag == "TrackObject" and ch.attrib.get("name") == "trackId":
                        t_obj = ch
                        break
                if t_obj is None:
                    continue
                tid_s = t_obj.attrib.get("id", "")
                if tid_s.isdigit() and int(tid_s) in pass_c_clones_by_orig:
                    for cl_pos, cl_guid in pass_c_clones_by_orig[int(tid_s)]:
                        extra_stop_tracks.append(_make_visual_stop_track(tr, ev, cl_pos, cl_guid))
            elif et == "StopTracks":
                arr_el = None
                for ch in ev:
                    if ch.tag == "Array" and ch.attrib.get("name") == "trackIds":
                        arr_el = ch
                        break
                if arr_el is None:
                    continue
                if t_idx not in pure_vis_indices:
                    # GAMEPLAY StopTracks (`LAGE.StopTracks`): NEVER mutate `tr`!
                    # Emit dedicated pure-visual `StopTrack` tracks for each cloned visual particle/beam instead.
                    seen_cl: Set[int] = set()
                    for sub in list(arr_el):
                        if sub.tag != "TrackObject":
                            continue
                        sid_s = sub.attrib.get("id", "")
                        if sid_s.isdigit() and int(sid_s) in pass_c_clones_by_orig:
                            for cl_pos, cl_guid in pass_c_clones_by_orig[int(sid_s)]:
                                if cl_pos not in seen_cl:
                                    seen_cl.add(cl_pos)
                                    extra_stop_tracks.append(_make_visual_stop_track(tr, ev, cl_pos, cl_guid))
                else:
                    existing_ids = {sub.attrib.get("id", "") for sub in arr_el if sub.tag == "TrackObject"}
                    to_add: List[Tuple[int, str]] = []
                    for sub in list(arr_el):
                        if sub.tag != "TrackObject":
                            continue
                        sid_s = sub.attrib.get("id", "")
                        if sid_s.isdigit() and int(sid_s) in pass_c_clones_by_orig:
                            for cl_pos, cl_guid in pass_c_clones_by_orig[int(sid_s)]:
                                final_cl_idx = clone_base_idx + cl_pos
                                if str(final_cl_idx) not in existing_ids:
                                    existing_ids.add(str(final_cl_idx))
                                    to_add.append((final_cl_idx, cl_guid))
                    for final_cl_idx, cl_guid in to_add:
                        ET.SubElement(
                            arr_el,
                            "TrackObject",
                            {
                                "id": str(final_cl_idx),
                                "guid": cl_guid,
                                "refParamName": "",
                                "useRefParam": "false",
                            },
                        )
        if extra_stop_tracks:
            cloned_tracks_to_append.extend(extra_stop_tracks)

    # Append check tracks FIRST (exact pre-allocated indices), then cloned tracks AFTER them!
    for chk_tr in check_tracks_to_append:
        action.append(chk_tr)
    for cl in cloned_tracks_to_append:
        action.append(cl)

    # Strictly scoped De Morgan slot-0 filter rewrite ONLY for heroes 150, 599, 536!
    if (not is_common) and hero_id in _TARGETED_FIX_HEROES and hero_nz_sids:
        _apply_demorgan_slot0_filters(action, hero_id, hero_nz_sids)

    out_bytes = ('<?xml version="1.0" encoding="utf-8"?>\r\n' + ET.tostring(root, encoding="unicode")).encode("utf-8")

    # MANDATORY ANTI-DESYNC SELF-CHECK (ALL 131 HEROES): deterministic gameplay logic,
    # gameplay skin filters, and CheckSkinId* gates feeding gameplay MUST stay 100% identical!
    if desync_guard.extract_strict_logic_sig(
        orig_xml_bytes, lock_skin_gates=True
    ) != desync_guard.extract_strict_logic_sig(out_bytes, lock_skin_gates=True):
        return None, {"skinlist": 0, "checkskin": 0, "particles": 0, "sounds": 0}

    return out_bytes, metrics


def _make_assetref_str_pair_elem(path_str: str) -> Dict[str, Any]:
    return {
        "name": "Element",
        "attrs": [
            ("JT", b"Com"),
            ("Type", b"AssetRefAnalyser.Pair`2[System.String,System.Int32]"),
        ],
        "val": b"",
        "children": [
            {
                "name": "v1",
                "attrs": [
                    ("JT", b"Pri"),
                    ("Type", b"System.String"),
                    ("V", path_str.encode("utf-8")),
                ],
                "val": b"",
                "children": [],
            },
            {
                "name": "v2",
                "attrs": [
                    ("JT", b"Pri"),
                    ("Type", b"System.Int32"),
                    ("V", b"1"),
                ],
                "val": b"",
                "children": [],
            },
        ],
    }


def _make_assetref_str_list_node(field_name: str) -> Dict[str, Any]:
    return {
        "name": field_name,
        "attrs": [
            ("JT", b"Cus"),
            ("Type", b"System.Collections.Generic.List`1[AssetRefAnalyser.Pair`2[System.String,System.Int32]]"),
        ],
        "val": b"",
        "children": [],
    }


def _elem_v1_key(el: Dict[str, Any]) -> str:
    v1 = _find_child(el, "v1")
    if v1 is not None:
        raw = _get_bdom_attr(v1, "V")
        if raw is not None:
            return raw.decode("utf-8", errors="ignore").strip().lower()
    raw = _get_bdom_attr(el, "V")
    return raw.decode("utf-8", errors="ignore").strip().lower() if raw is not None else ""


# Visual-only AssetRef subset lists (EXACT KPM parity: NEVER merge logic lists `skillCombines`,
# `skillIDs`, or `passiveSkillIDs` into `baseSubset` — prevents leaking skin-specific buffs like 132800..132804!)
_VISUAL_ASSETREF_LISTS = {
    "particlesInFirstLayer",
    "hurtParticlesInFirstLayer",
    "animations",
    "actions",
}


def _merge_subset_children(dst_subset: Dict[str, Any], src_subset: Dict[str, Any]) -> bool:
    """Merge ONLY visual preload lists (particlesInFirstLayer, hurtParticlesInFirstLayer, animations, actions) into dst_subset."""
    changed = False
    for src_list in src_subset.get("children", []):
        fname = src_list.get("name", "")
        if fname not in _VISUAL_ASSETREF_LISTS or not src_list.get("children"):
            continue
        dst_list = _find_child(dst_subset, fname)
        if dst_list is None:
            dst_subset["children"].append(copy.deepcopy(src_list))
            changed = True
            continue
        existing = {_elem_v1_key(e) for e in dst_list["children"]}
        for el in src_list["children"]:
            k = _elem_v1_key(el)
            if k and k not in existing:
                dst_list["children"].append(copy.deepcopy(el))
                existing.add(k)
                changed = True
    return changed


def _add_str_list_to_subset(subset: Dict[str, Any], field_name: str, values: Set[str]) -> bool:
    if not values:
        return False
    flist = _find_child(subset, field_name)
    if flist is None:
        flist = _make_assetref_str_list_node(field_name)
        subset["children"].append(flist)
    existing = {_elem_v1_key(e) for e in flist["children"]}
    changed = False
    for v in sorted(values):
        vl = v.strip().lower()
        if vl and vl not in existing:
            flist["children"].append(_make_assetref_str_pair_elem(v.strip()))
            existing.add(vl)
            changed = True
    return changed


def _add_particles_to_subset(subset: Dict[str, Any], particles: Set[str]) -> bool:
    return _add_str_list_to_subset(subset, "particlesInFirstLayer", particles)


def _patch_assetref_bdom(
    raw_bytes: bytes,
    hero_id: int,
    hero_pairs: Dict[int, int],
    extra_particles_by_tid: Optional[Dict[int, Set[str]]] = None,
    extra_actions_by_tid: Optional[Dict[int, Set[str]]] = None,
) -> Optional[bytes]:
    """
    Patch `AssetRefs/Hero/<ID>_AssetRef.bytes` BinaryDOM so Unity preloads ALL donor exclusive
    actions (`skinP1`, `skinU1`, `u1b11`, ...), `skillCombines`, `particlesInFirstLayer`,
    `hurtParticles`, and `animations` for every modded target skin (`baseSubset` for slot 0 +
    `skinSubset[tid]` for all)!
    Matches `res mod` (`KPM`) 100% and round-trips cleanly via `mses_databin.dump_bdom`.
    """
    dec, meta = zstd_codec.decompress_aov_bytes(raw_bytes)
    try:
        tree, _ = mses_databin.parse_bdom(dec)
    except Exception:
        return None

    base_subset = _find_child(tree, "baseSubset")
    if base_subset is None:
        return None

    skin_subset = _find_child(tree, "skinSubset")
    donor_subsets: Dict[int, Dict[str, Any]] = {}
    existing_ss_idx: Dict[int, int] = {}
    if skin_subset is not None:
        for idx, el in enumerate(skin_subset.get("children", [])):
            v1 = _find_child(el, "v1")
            v2 = _find_child(el, "v2")
            raw_k = _get_bdom_attr(v1, "V") if v1 is not None else None
            if raw_k is not None:
                ks = raw_k.decode("utf-8", errors="ignore").strip()
                if ks.isdigit():
                    sid_k = int(ks)
                    existing_ss_idx[sid_k] = idx
                    if v2 is not None:
                        donor_subsets[sid_k] = copy.deepcopy(v2)

    base_sid = hero_id * 100
    changed = False

    for tid, did in sorted(hero_pairs.items()):
        if tid == did:
            continue
        d_sub = donor_subsets.get(did)
        extra_p = (extra_particles_by_tid or {}).get(tid, set())
        extra_a = (extra_actions_by_tid or {}).get(tid, set())
        if d_sub is None and not extra_p and not extra_a:
            continue

        if tid == base_sid:
            # Default skin (slot 0): merge donor's skinSubset + rewritten particles/actions directly into baseSubset!
            if d_sub is not None and _merge_subset_children(base_subset, d_sub):
                changed = True
            if extra_p and _add_particles_to_subset(base_subset, extra_p):
                changed = True
            if extra_a and _add_str_list_to_subset(base_subset, "actions", extra_a):
                changed = True
        else:
            # Non-zero target skin: clone donor's skinSubset entry (or create fresh subset) under `skinSubset[tid]`
            if skin_subset is None:
                skin_subset = {
                    "name": "skinSubset",
                    "attrs": [
                        ("JT", b"Cus"),
                        ("Type", b"System.Collections.Generic.List`1[AssetRefAnalyser.Pair`2[System.UInt32,AssetRefAnalyser.AssetReferenceSubset]]"),
                    ],
                    "val": b"",
                    "children": [],
                }
                tree["children"].append(skin_subset)

            # Start from target's existing skinSubset (if any) so target's own logic lists stay intact,
            # and merge ONLY visual preload lists from donor's skinSubset (NEVER donor skillCombines/skillIDs)!
            if tid in donor_subsets:
                new_v2 = copy.deepcopy(donor_subsets[tid])
            else:
                new_v2 = {
                    "name": "v2",
                    "attrs": [("JT", b"Com"), ("Type", b"AssetRefAnalyser.AssetReferenceSubset")],
                    "val": b"",
                    "children": [],
                }
            if d_sub is not None:
                _merge_subset_children(new_v2, d_sub)
            if extra_p:
                _add_particles_to_subset(new_v2, extra_p)
            if extra_a:
                _add_str_list_to_subset(new_v2, "actions", extra_a)

            new_entry = {
                "name": "Element",
                "attrs": [
                    ("JT", b"Com"),
                    ("Type", b"AssetRefAnalyser.Pair`2[System.UInt32,AssetRefAnalyser.AssetReferenceSubset]"),
                ],
                "val": b"",
                "children": [
                    {
                        "name": "v1",
                        "attrs": [
                            ("JT", b"Pri"),
                            ("Type", b"System.UInt32"),
                            ("V", str(tid).encode("utf-8")),
                        ],
                        "val": b"",
                        "children": [],
                    },
                    new_v2,
                ],
            }
            if tid in existing_ss_idx:
                skin_subset["children"][existing_ss_idx[tid]] = new_entry
            else:
                existing_ss_idx[tid] = len(skin_subset["children"])
                skin_subset["children"].append(new_entry)
            changed = True

    if not changed:
        return None

    new_plain = mses_databin.dump_bdom(tree)
    hdr_magic = bytes.fromhex(meta["header_magic"]) if meta.get("compressed") and meta.get("header_magic") else b"\x22\x4a\x00\xef"
    return zstd_codec.compress_aov_bytes(new_plain, header_magic=hdr_magic, use_dict=bool(meta.get("used_dict", True)))


def build_direct_skin_mod(
    goc_root: str,
    output_root: str,
    pairs: List[Dict[str, int]],
    export_zip: bool = True,
    export_manifest: bool = True,
    clean_stray_files: bool = True,
    progress_cb: Optional[core.ProgressCallback] = None,
) -> Dict[str, Any]:
    """
    Build a complete standalone skin mod directly from clean `res goc` into `output_root`
    (e.g. `d:\\mod\\output\\DU_AN1`) for any list of `{hero_id, target_skin_id, donor_skin_id}` pairs.
    """
    t0 = time.time()

    def emit(pct: int, stage: str, msg: str, level: str = "info") -> None:
        if progress_cb:
            progress_cb(pct, stage, msg, level)

    if not zstd_codec.is_available():
        raise RuntimeError(
            "Chưa có từ điển Zstd bytesDict_0b4355e7.dict hoặc zstd.dll. Hãy trích xuất từ file .ipa trước."
        )

    # Normalize & deduplicate pairs (last assignment wins per target_skin_id)
    pair_map: Dict[int, int] = {}
    pairs_by_hero: Dict[int, Dict[int, int]] = {}
    for p in pairs or []:
        tid = int(p["target_skin_id"])
        did = int(p["donor_skin_id"])
        hid = int(p.get("hero_id") or (tid // 100))
        if tid != did and (tid // 100) == hid and (did // 100) == hid:
            pair_map[tid] = did
            pairs_by_hero.setdefault(hid, {})[tid] = did

    if not pair_map:
        raise ValueError("Chưa có cặp skin hợp lệ nào (cần ít nhất 1 cặp Skin gốc -> Skin thay thế khác nhau).")

    out_base = Path(output_root).resolve()
    goc_dir, ver_folder = core.find_version_dir(Path(goc_root))
    goc_ver = core.read_version_txt(goc_dir)
    out_ver_dir = out_base / "Resources" / ver_folder
    out_ver_dir.mkdir(parents=True, exist_ok=True)

    # ---------------- Stage 1: Clean Round-Trip Test ----------------
    emit(8, "roundtrip", f"Đang kiểm thử round-trip trên 3 bundle gốc sạch ({goc_ver})...", "info")
    gd, g_du, g_dcab, g_dpid = core.parse_dlc_bundle(goc_dir / "assetbundle/dlcconfig.assetbundle")
    gv, g_vu, g_vcab, g_vpid = core.parse_verif_bundle(goc_dir / "assetbundle/resourceverificationinfosetall.assetbundle")
    g_monos, g_pu, g_pcab = core.parse_packer_bundle(goc_dir / "assetbundle/resourcepackerinfosetall.assetbundle")
    gm = g_monos["ResourcePackerInfoSetXML"]

    if core.rebuild_serialized_file(g_dcab, {g_dpid: core.serialize_dlc(gd)}) != g_dcab:
        raise RuntimeError("Round-trip thất bại trên dlcconfig gốc!")
    if core.rebuild_serialized_file(g_vcab, {g_vpid: core.serialize_verif(gv)}) != g_vcab:
        raise RuntimeError("Round-trip thất bại trên resourceverificationinfosetall gốc!")
    if core.rebuild_serialized_file(g_pcab, {m["path_id"]: core.serialize_packer_mono(m) for m in g_monos.values()}) != g_pcab:
        raise RuntimeError("Round-trip thất bại trên resourcepackerinfosetall gốc!")
    emit(16, "roundtrip", "Round-trip 3 bundle gốc đạt 100%.", "success")

    # ---------------- Stage 2: Patch All 5 Layers Directly From res goc ----------------
    emit(22, "merge", f"Đang sửa MSES Databin cho {len(pair_map)} cặp skin ({len(pairs_by_hero)} tướng)...", "info")
    merged_map: Dict[str, bytes] = {}
    stats: Dict[str, Any] = {
        "heroskin_swapped": 0,
        "motion_rows_added": 0,
        "exclusive_effect_rows_added": 0,
        "skillmark_rows_updated": 0,
        "litebullet_rows_updated": 0,
        "component_rows_stripped": 0,
        "sound_rows_added": {},
        "actorinfo_packs": 0,
        "assetref_packs": 0,
        "action_xml_packs": 0,
        "common_xml_packs": 0,
        "xml_particles_rewritten": 0,
        "xml_sounds_rewritten": 0,
        "xml_checkskin_cloned": 0,
        "xml_skinlist_patched": 0,
        "dlc_skins_updated": 0,
        "emptied_battle_packs": 0,
    }

    all_goc_hashes = {h for p in gm["packs"] for h, _ in p["items"]}

    # Layer 1: heroSkin.bytes + ResSkinMotionBaseCfg.bytes + ResSkinExclusiveBattleEffectCfg.bytes + skillmark.bytes
    hs_rel = "Databin/Client/Actor/heroSkin.bytes"
    if (goc_dir / hs_rel).is_file():
        new_hs, n_hs = mses_databin.swap_heroskin_pairs((goc_dir / hs_rel).read_bytes(), pair_map)
        if n_hs > 0:
            merged_map[hs_rel] = new_hs
            stats["heroskin_swapped"] = n_hs

    mot_rel = "Databin/Client/Motion/ResSkinMotionBaseCfg.bytes"
    if (goc_dir / mot_rel).is_file():
        new_mot, n_mot = mses_databin.swap_motion_pairs((goc_dir / mot_rel).read_bytes(), pair_map)
        if n_mot > 0:
            merged_map[mot_rel] = new_mot
            stats["motion_rows_added"] = n_mot

    # Layer 1A: `Databin/Client/Skill/skillmark.bytes` — ONLY rewrites visual `szLayerEffectPath`
    # strings (checked against `all_goc_hashes` & `< 127`-byte TDR limit, zero gameplay fields touched!)
    # so enemy passive stack marks (Yena 154 `HuaMuLan_buff01..05_spell02` petals, Hayate 132,
    # Lauriel 141, Murad 131, Fennik 173, etc.) render the donor skin's effects from stack 1!
    # NOTE (Anti-Desync — exact KPM parity): `ResSkinExclusiveBattleEffectCfg.bytes` and
    # `Databin/Client/Skill/liteBulletCfg.bytes` (iUnit=156 overflow risk) remain 100% UNTOUCHED!
    skillmark_particles_by_tid: Dict[int, Set[str]] = {}
    sm_rel = "Databin/Client/Skill/skillmark.bytes"
    if (goc_dir / sm_rel).is_file():
        new_sm, n_sm, sm_parts = mses_databin.swap_skillmark_pairs(
            (goc_dir / sm_rel).read_bytes(), pair_map, all_goc_hashes, desync_guard.aov_hash64
        )
        if n_sm > 0:
            merged_map[sm_rel] = new_sm
            stats["skillmark_rows_updated"] = n_sm
            skillmark_particles_by_tid = sm_parts

    # Layer 1B: ResCharacterComponent.bytes — strip modded Component skins (e.g. Butterfly
    # 11600/11601/11602, Airi 13008/13012/13018, etc. — 147 skins across 83 heroes) so AoV
    # NEVER overlays broken Component body/hair meshes onto non-Component donor models!
    rcc_rel = "Databin/Client/Character/ResCharacterComponent.bytes"
    if (goc_dir / rcc_rel).is_file():
        new_rcc, n_rcc = mses_databin.strip_character_component_pairs(
            (goc_dir / rcc_rel).read_bytes(), pair_map
        )
        if n_rcc > 0:
            merged_map[rcc_rel] = new_rcc
            stats["component_rows_stripped"] = n_rcc

    # Layer 2: 5 Sound & Bank Databins (index BattleBank SFX & VO skin IDs for verified XML sound rewriting!)
    battlebank_skins: Set[int] = set()
    battlebank_sfx_skins: Set[int] = set()
    battlebank_vo_skins: Set[int] = set()
    bb_fp = goc_dir / "Databin/Client/Sound/BattleBank.bytes"
    if bb_fp.is_file():
        try:
            bb_dec, _ = zstd_codec.decompress_aov_bytes(bb_fp.read_bytes())
            for r in mses_databin.parse_mses(bb_dec)["recs"]:
                _, b_sid = mses_databin.extract_record_ids("battlebank.bytes", r)
                if b_sid is not None:
                    battlebank_skins.add(b_sid)
                    r_low = r.lower()
                    if b"_vo" in r_low:
                        battlebank_vo_skins.add(b_sid)
                    if b"_sfx" in r_low or b"_vo" not in r_low:
                        battlebank_sfx_skins.add(b_sid)
        except Exception:
            pass

    for db_base, rel in (
        ("battlebank.bytes", "Databin/Client/Sound/BattleBank.bytes"),
        ("lobbybank.bytes", "Databin/Client/Sound/LobbyBank.bytes"),
        ("herosound.bytes", "Databin/Client/Sound/HeroSound.bytes"),
        ("lobbysound.bytes", "Databin/Client/Sound/LobbySound.bytes"),
        ("chatsound.bytes", "Databin/Client/Sound/ChatSound.bytes"),
    ):
        fp = goc_dir / rel
        if fp.is_file():
            new_b, n_added = mses_databin.swap_sound_or_bank_pairs(fp.read_bytes(), db_base, pair_map)
            if n_added > 0:
                merged_map[rel] = new_b
                stats["sound_rows_added"][db_base] = n_added

    emit(
        32,
        "merge",
        f"Đã cập nhật heroSkin ({stats['heroskin_swapped']} dòng), Motion ({stats['motion_rows_added']} dòng), Huanhua ({stats['exclusive_effect_rows_added']} dòng), SkillMark ({stats['skillmark_rows_updated']} dòng) & {len(stats['sound_rows_added'])} bảng âm thanh/bank.",
        "success",
    )

    # Layer 3 & 4: ActorInfo BinaryDOM + Full Actions XML + AssetRef Preload (Particles + CheckSkinId + Sounds + CommonActions)
    emit(38, "merge", "Đang cập nhật ActorInfo (model 3D), Actions XML (hiệu ứng chiêu/nội tại/biến về) & AssetRef preload...", "info")
    g_pack_by_path = {p["path"]: p for p in gm["packs"]}
    assetref_pack = g_pack_by_path.get("AssetRefs/")
    assetref_hash_set = {h: ext for h, ext in assetref_pack["items"]} if assetref_pack else {}
    databin_pack = g_pack_by_path.get("Databin/Client/")
    databin_hash_set = {h: ext for h, ext in databin_pack["items"]} if databin_pack else {}
    g_dlc_cfgs_lookup = {cid: [gd["items"][i][0] for i in rl] for cid, rl in gd["cfgs"]}
    direct_mod_packs: List[Dict[str, Any]] = []
    direct_mod_pack_bytes: Dict[str, bytes] = {}
    claimed_hashes: Set[int] = set()

    # Deliver ALL modified Databins (heroSkin, Motion, skillmark visual paths, ResCharacterComponent,
    # and all 5 Sound Databins; NEVER touching `liteBulletCfg` or `ResSkinExclusiveBattleEffectCfg`)
    # via KPM-style redirect ZIPs in `Mod_Direct/databin/` + exact CRC32 in `resourceverificationinfosetall`!
    for rel in (
        "Databin/Client/Actor/heroSkin.bytes",
        "Databin/Client/Motion/ResSkinMotionBaseCfg.bytes",
        "Databin/Client/Skill/skillmark.bytes",
        "Databin/Client/Character/ResCharacterComponent.bytes",
        "Databin/Client/Sound/BattleBank.bytes",
        "Databin/Client/Sound/LobbyBank.bytes",
        "Databin/Client/Sound/HeroSound.bytes",
        "Databin/Client/Sound/LobbySound.bytes",
        "Databin/Client/Sound/ChatSound.bytes",
    ):
        if rel not in merged_map or not databin_hash_set:
            continue
        hcode = desync_guard.aov_hash64(rel.rsplit(".", 1)[0])
        if hcode in databin_hash_set and hcode not in claimed_hashes:
            ext = databin_hash_set[hcode]
            bname = Path(rel).name.lower()
            rpath = f"Mod_Direct/databin/{bname}.zip"
            direct_mod_pack_bytes[rpath] = _make_single_entry_zip_bytes(bname, merged_map[rel])
            direct_mod_packs.append(
                {
                    "path": rpath,
                    "pkgType": 2,
                    "crcXor": 0,
                    "tag": "DirectMod",
                    "flags": 512,
                    "items": [(hcode, ext)],
                }
            )
            claimed_hashes.add(hcode)

    # Collect known non-zero skin IDs strictly for the 3 targeted fix heroes (150, 599, 536)
    targeted_nz_sids_by_hero: Dict[int, Set[int]] = {}
    if any(h in _TARGETED_FIX_HEROES for h in pairs_by_hero):
        for h_t in _TARGETED_FIX_HEROES:
            if h_t in pairs_by_hero:
                targeted_nz_sids_by_hero[h_t] = {h_t * 100 + s for s in range(1, 21)}
        hs_fp_nz = goc_dir / "Databin/Client/Actor/heroSkin.bytes"
        if hs_fp_nz.is_file():
            try:
                hs_dec_nz, _ = zstd_codec.decompress_aov_bytes(hs_fp_nz.read_bytes())
                for r_nz in mses_databin.parse_mses(hs_dec_nz)["recs"]:
                    r_hid, r_sid = mses_databin.extract_record_ids("heroskin.bytes", r_nz)
                    if r_hid in targeted_nz_sids_by_hero and r_sid is not None and (r_sid % 100) != 0:
                        targeted_nz_sids_by_hero[r_hid].add(r_sid)
            except Exception:
                pass

    for hid, hpairs in sorted(pairs_by_hero.items()):
        hero_collected_particles: Dict[int, Set[str]] = {}
        hero_collected_actions: Dict[int, Set[str]] = {}
        for tid, did in hpairs.items():
            if tid in skillmark_particles_by_tid:
                hero_collected_particles.setdefault(tid, set()).update(skillmark_particles_by_tid[tid])
            # Preload EVO 5 Recall VFX into AssetRef for EVO donors only
            evo_p = _EVO5_PROFILES.get(did)
            if evo_p and evo_p.get("vfx_prefix"):
                for _rfn in ("huicheng_tongyong_01", "huijidi_01"):
                    _rcand = f"{evo_p['vfx_prefix']}/{_rfn}"
                    if desync_guard.aov_hash64(_rcand) in all_goc_hashes:
                        hero_collected_particles.setdefault(tid, set()).add(_rcand)

        # Layer 3: Prefab_Characters/Actor_<ID>_Infos.pkg.bytes (EXACT HashCode matching via aov_hash64!)
        info_rel = f"Prefab_Characters/Actor_{hid}_Infos.pkg.bytes"
        info_fp = goc_dir / info_rel
        info_pack = g_pack_by_path.get(info_rel)
        if info_fp.is_file() and info_pack:
            info_hash_set = {h: ext for h, ext in info_pack["items"]}
            with zipfile.ZipFile(info_fp, "r") as zf:
                for entry_name in zf.namelist():
                    # Never overwrite tutorial actorinfo variants (matches res mod)
                    if "tutor" in entry_name.lower() or "xinshou" in entry_name.lower():
                        continue
                    no_ext = entry_name.rsplit(".", 1)[0]
                    # Try both exact path and `prefab_characters/<entry>` variants
                    hcode = None
                    for cand in (no_ext, f"prefab_characters/{no_ext}"):
                        h_try = desync_guard.aov_hash64(cand)
                        if h_try in info_hash_set:
                            hcode = h_try
                            break
                    if hcode is None or hcode in claimed_hashes:
                        continue
                    ext = info_hash_set[hcode]
                    new_info_b = _swap_actorinfo_bdom(
                        zf.read(entry_name), hid, hpairs, g_dlc_cfgs_lookup, all_goc_hashes=all_goc_hashes
                    )
                    if new_info_b is not None:
                        bname = Path(entry_name).name.lower()
                        rpath = f"Mod_Direct/hero_{hid}/{bname}.zip"
                        direct_mod_pack_bytes[rpath] = _make_single_entry_zip_bytes(bname, new_info_b)
                        direct_mod_packs.append(
                            {
                                "path": rpath,
                                "pkgType": 2,
                                "crcXor": 0,
                                "tag": "DirectMod",
                                "flags": 512,
                                "items": [(hcode, ext)],
                            }
                        )
                        claimed_hashes.add(hcode)
                        stats["actorinfo_packs"] += 1

        # Layer 4: Ages/Prefab_Characters/Prefab_Hero/Actor_<ID>_Actions.pkg.bytes (EXACT HashCode via aov_hash64!)
        act_rel = f"Ages/Prefab_Characters/Prefab_Hero/Actor_{hid}_Actions.pkg.bytes"
        act_fp = goc_dir / act_rel
        act_pack = g_pack_by_path.get(act_rel)
        if act_fp.is_file() and act_pack:
            act_hash_set = {h: ext for h, ext in act_pack["items"]}
            with zipfile.ZipFile(act_fp, "r") as zf:
                for entry_name in zf.namelist():
                    if not entry_name.lower().endswith(".xml"):
                        continue
                    # Never modify `/stone/` XMLs (e.g. `132_MaKeBoLuo/Stone/13215_ACE.xml` — late-game ACE/tower
                    # stone actions; verified 0/63 modified in KPM across all 131 heroes!)
                    if "/stone/" in entry_name.replace("\\", "/").lower():
                        continue
                    no_ext = entry_name.rsplit(".", 1)[0]
                    hcode = None
                    for cand in (f"prefab_characters/prefab_hero/{no_ext}", f"ages/prefab_characters/prefab_hero/{no_ext}", no_ext):
                        h_try = desync_guard.aov_hash64(cand)
                        if h_try in act_hash_set:
                            hcode = h_try
                            break
                    if hcode is None or hcode in claimed_hashes:
                        continue
                    ext = act_hash_set[hcode]
                    raw_e = zf.read(entry_name)
                    try:
                        dec_e, meta_e = zstd_codec.decompress_aov_bytes(raw_e)
                    except Exception:
                        continue
                    hero_codename = entry_name.replace("\\", "/").split("/", 1)[0]
                    patched_bytes, m_xml = _patch_action_xml_tree(
                        dec_e,
                        hpairs,
                        all_goc_hashes,
                        battlebank_skins,
                        is_common=False,
                        collected_particles=hero_collected_particles,
                        collected_actions=hero_collected_actions,
                        hero_codename=hero_codename,
                        battlebank_sfx_skins=battlebank_sfx_skins,
                        battlebank_vo_skins=battlebank_vo_skins,
                        hero_id=hid if hid in _TARGETED_FIX_HEROES else None,
                        xml_rel_name=entry_name if hid in _TARGETED_FIX_HEROES else None,
                        hero_nz_sids=targeted_nz_sids_by_hero.get(hid),
                    )
                    if patched_bytes is not None:
                        if meta_e.get("compressed"):
                            hdr_m = bytes.fromhex(meta_e["header_magic"]) if meta_e.get("header_magic") else b"\x22\x4a\x00\xef"
                            new_e = zstd_codec.compress_aov_bytes(patched_bytes, header_magic=hdr_m, use_dict=bool(meta_e.get("used_dict", True)))
                        else:
                            new_e = patched_bytes
                        bname = Path(entry_name).name.lower()
                        safe_rel = re.sub(r"[^a-z0-9_.-]+", "_", entry_name.lower())
                        rpath = f"Mod_Direct/hero_{hid}/act_{safe_rel}.zip"
                        direct_mod_pack_bytes[rpath] = _make_single_entry_zip_bytes(bname, new_e)
                        direct_mod_packs.append(
                            {
                                "path": rpath,
                                "pkgType": 2,
                                "crcXor": 0,
                                "tag": "DirectMod",
                                "flags": 512,
                                "items": [(hcode, ext)],
                            }
                        )
                        claimed_hashes.add(hcode)
                        stats["action_xml_packs"] += 1
                        stats["xml_particles_rewritten"] += m_xml["particles"]
                        stats["xml_sounds_rewritten"] += m_xml["sounds"]
                        stats["xml_checkskin_cloned"] += m_xml["checkskin"]
                        stats["xml_skinlist_patched"] += m_xml["skinlist"]

        # Layer 3B: AssetRefs/Hero/<ID>_AssetRef.bytes (preload donor skinSubset actions/particles/animations!)
        ar_fp = goc_dir / f"AssetRefs/Hero/{hid}_AssetRef.bytes"
        if ar_fp.is_file() and assetref_hash_set:
            ar_hcode = None
            for cand in (f"assetrefs/hero/{hid}_assetref", f"hero/{hid}_assetref", f"{hid}_assetref"):
                h_try = desync_guard.aov_hash64(cand)
                if h_try in assetref_hash_set:
                    ar_hcode = h_try
                    break
            if ar_hcode is not None and ar_hcode not in claimed_hashes:
                ar_ext = assetref_hash_set[ar_hcode]
                new_ar_b = _patch_assetref_bdom(
                    ar_fp.read_bytes(), hid, hpairs, hero_collected_particles, hero_collected_actions
                )
                if new_ar_b is not None:
                    bname = f"{hid}_assetref.bytes"
                    rpath = f"Mod_Direct/hero_{hid}/{bname}.zip"
                    direct_mod_pack_bytes[rpath] = _make_single_entry_zip_bytes(bname, new_ar_b)
                    direct_mod_packs.append(
                        {
                            "path": rpath,
                            "pkgType": 2,
                            "crcXor": 0,
                            "tag": "DirectMod",
                            "flags": 512,
                            "items": [(ar_hcode, ar_ext)],
                        }
                    )
                    claimed_hashes.add(ar_hcode)
                    if hid in _TARGETED_FIX_HEROES:
                        merged_map[f"AssetRefs/Hero/{hid}_AssetRef.bytes"] = new_ar_b
                    stats["assetref_packs"] += 1

    # Layer 4B: CommonActions.pkg.bytes (Recall Back.xml, HasteE1.xml, Born.xml, Dance.xml — pure visual tracks ONLY!)
    common_rel = "Ages/Prefab_Characters/Prefab_Hero/CommonActions.pkg.bytes"
    common_fp = goc_dir / common_rel
    common_pack = g_pack_by_path.get(common_rel)
    if common_fp.is_file() and common_pack:
        common_hash_set = {h: ext for h, ext in common_pack["items"]}
        with zipfile.ZipFile(common_fp, "r") as zf:
            for entry_name in zf.namelist():
                if not entry_name.lower().endswith(".xml"):
                    continue
                no_ext = entry_name.rsplit(".", 1)[0]
                hcode = None
                for cand in (f"prefab_characters/prefab_hero/{no_ext}", f"ages/prefab_characters/prefab_hero/{no_ext}", no_ext):
                    h_try = desync_guard.aov_hash64(cand)
                    if h_try in common_hash_set:
                        hcode = h_try
                        break
                if hcode is None or hcode in claimed_hashes:
                    continue
                ext = common_hash_set[hcode]
                raw_e = zf.read(entry_name)
                try:
                    dec_e, meta_e = zstd_codec.decompress_aov_bytes(raw_e)
                except Exception:
                    continue
                patched_bytes, m_xml = _patch_action_xml_tree(
                    dec_e, pair_map, all_goc_hashes, battlebank_skins, is_common=True, xml_rel_name=entry_name
                )
                if patched_bytes is not None:
                    if meta_e.get("compressed"):
                        hdr_m = bytes.fromhex(meta_e["header_magic"]) if meta_e.get("header_magic") else b"\x22\x4a\x00\xef"
                        new_e = zstd_codec.compress_aov_bytes(patched_bytes, header_magic=hdr_m, use_dict=bool(meta_e.get("used_dict", True)))
                    else:
                        new_e = patched_bytes
                    bname = Path(entry_name).name.lower()
                    safe_rel = re.sub(r"[^a-z0-9_.-]+", "_", entry_name.lower())
                    rpath = f"Mod_Direct/common/act_{safe_rel}.zip"
                    direct_mod_pack_bytes[rpath] = _make_single_entry_zip_bytes(bname, new_e)
                    direct_mod_packs.append(
                        {
                            "path": rpath,
                            "pkgType": 2,
                            "crcXor": 0,
                            "tag": "DirectMod",
                            "flags": 512,
                            "items": [(hcode, ext)],
                        }
                    )
                    claimed_hashes.add(hcode)
                    stats["common_xml_packs"] += 1
                    stats["xml_checkskin_cloned"] += m_xml["checkskin"]
                    stats["xml_skinlist_patched"] += m_xml["skinlist"]

    emit(
        46,
        "merge",
        f"Đã tạo {stats['actorinfo_packs']} ActorInfo, {stats['assetref_packs']} AssetRef, {stats['action_xml_packs']} Actions XML tướng & {stats['common_xml_packs']} CommonActions "
        f"({stats['xml_particles_rewritten']} hiệu ứng hạt, {stats['xml_sounds_rewritten']} âm thanh chiêu, {stats['xml_checkskin_cloned']} nhánh CheckSkinId, {stats['xml_skinlist_patched']} SkinOrAvatarList).",
        "success",
    )

    # Layer 5A: dlcconfig.assetbundle — Update ALL 4 CID buckets per modded skin (EXACT KPM COVERAGE!):
    #   - 0 + tid        : Low-quality lobby Show model + BG
    #   - 100000 + tid   : High/Mid-quality lobby Show model + BG + HeroMovie_*.mp4 (fixes Airi 13011 missing model!)
    #   - 14000000 + tid : High/Mid-quality DLC Show model + BG + HeroMovie_*.mp4
    #   - 13000000 + tid : Lobby Show Sound Bank (`Sound_DLC/iOS/Vietnamese/Hero_*_Show.bnk` — fixes lobby sound!)
    g_path_to_idx = {rp: i for i, (rp, _, _) in enumerate(gd["items"])}
    g_cfgs = {cid: [gd["items"][i][0] for i in rl] for cid, rl in gd["cfgs"]}

    def _split_dlc_cid(cid: int) -> Tuple[int, Optional[int]]:
        if 10000 <= cid <= 99999:
            return 0, cid
        if 110000 <= cid <= 199999:
            return 100000, cid - 100000
        if 13010000 <= cid <= 13099999:
            return 13000000, cid - 13000000
        if 14010000 <= cid <= 14099999:
            return 14000000, cid - 14000000
        return -1, None

    new_cfgs = []
    for cid, grl in gd["cfgs"]:
        bucket, tid = _split_dlc_cid(cid)
        if tid is not None and tid in pair_map:
            did = pair_map[tid]
            donor_cid = bucket + did
            if donor_cid not in g_cfgs:
                new_cfgs.append((cid, grl))
                continue
            hid = tid // 100
            base_sid = hid * 100
            donor_paths = [p for p in g_cfgs[donor_cid] if p in g_path_to_idx]
            if bucket == 13000000:
                # Lobby Show Sound Bank bucket: keep base hero Show.bnk + add donor's Show.bnk!
                base_bnks = [p for p in g_cfgs.get(bucket + base_sid, []) if p in g_path_to_idx]
                evo_bnks = [
                    p for p in (_EVO5_PROFILES.get(did, {}).get("dlc_show_bnks") or [])
                    if p in g_path_to_idx
                ]
                merged_paths = list(dict.fromkeys(base_bnks + donor_paths + evo_bnks))
            else:
                # Show model / BG / HeroMovie / FeatureMovie / Component buckets (`0`, `100000`, `14000000`)
                donor_has_comp = any("/charactercomponent/" in p.lower() for p in donor_paths)
                donor_extra = [
                    p
                    for p in donor_paths
                    if (
                        "/show/skin/" in p.lower()
                        or "/show/bg/" in p.lower()
                        or "/show/fallback/" in p.lower()
                        or "heromovie" in p.lower()
                        or "featuremovie" in p.lower()
                        or "/charactercomponent/" in p.lower()
                    )
                ]
                base_show = [
                    p
                    for p in g_cfgs.get(bucket + base_sid, [])
                    if p in g_path_to_idx and "/show/hero/" in p.lower()
                ]
                slot = tid - base_sid
                own_prefix = _skin_asset_prefix(hid, slot) if slot > 0 else None
                kept = []
                for p in g_cfgs[cid]:
                    pl = p.lower()
                    if own_prefix and f"/show/skin/{own_prefix}" in pl:
                        continue
                    if (not donor_has_comp) and "/charactercomponent/" in pl:
                        continue
                    if "/show/bg/" in pl and any("/show/bg/" in d.lower() for d in donor_extra) and p not in donor_paths:
                        continue
                    if "heromovie" in pl and any("heromovie" in d.lower() for d in donor_extra) and p not in donor_paths:
                        continue
                    if "featuremovie" in pl and any("featuremovie" in d.lower() for d in donor_extra) and p not in donor_paths:
                        continue
                    kept.append(p)
                merged_paths = list(dict.fromkeys(kept + base_show + donor_extra))
            new_cfgs.append((cid, [g_path_to_idx[p] for p in merged_paths if p in g_path_to_idx]))
            stats["dlc_skins_updated"] += 1
        else:
            new_cfgs.append((cid, grl))

    merged_dlc = dict(gd)
    merged_dlc["cfgs"] = new_cfgs
    dlc_cab = next(iter(g_du["files"].keys()))
    merged_map["assetbundle/dlcconfig.assetbundle"] = core.pack_aov_unityfs(
        dlc_cab,
        core.rebuild_serialized_file(g_dcab, {g_dpid: core.serialize_dlc(merged_dlc)}),
        g_du["unity_ver"],
        g_du["unity_rev"],
    )

    # Layer 5B: resourcepackerinfosetall.assetbundle
    # Empty non-default target battle/skin packs (protecting any skin used as a donor!)
    donor_id_set = set(pair_map.values())
    # Strictly scoped LOD downgrade strip ONLY for Aoi Mikasa (53612) S2 circle & Billow Okarun (59903) S1 aura:
    # Removes ONLY `_mid` & `_low` RPIS hashes of those specific prefabs so Medium/Low quality settings fall back
    # cleanly to the full High prefab (`Circle_Ninja` with 18-child Shiganshina city; `lvmeng_attack_spell01B` +
    # `5991_LvMeng_Shak` + `LvMeng_buff_01` red flame aura & mask) with ZERO `_HD` mutation and ZERO effect on other skins!
    stripped_lod_hashes: Set[int] = set()
    if 53612 in donor_id_set:
        for _bn in ("Circle_Ninja", "Circle_Ninja_E"):
            for _suf in ("_mid", "_low"):
                stripped_lod_hashes.add(
                    desync_guard.aov_hash64(f"prefab_skill_effects/hero_skill_effects/536_Ninja/53612/{_bn}{_suf}")
                )
    if 59903 in donor_id_set:
        for _bn in (
            "lvmeng_attack_spell01A",
            "lvmeng_attack_spell01B",
            "lvmeng_attack_spell01E",
            "lvmeng_attack_spell01F",
            "lvmeng_attack_spell01G",
            "5991_LvMeng_Shak",
            "LvMeng_buff_01",
        ):
            for _suf in ("_mid", "_low"):
                stripped_lod_hashes.add(
                    desync_guard.aov_hash64(f"prefab_skill_effects/hero_skill_effects/599_lvmeng/59903/{_bn}{_suf}")
                )

    prefixes_to_empty: List[str] = []
    for tid in sorted(pair_map.keys()):
        hid = tid // 100
        slot = tid - hid * 100
        if slot > 0 and tid not in donor_id_set:
            prefixes_to_empty.append(_skin_asset_prefix(hid, slot))

    kept_nonmod_packs = []
    for p in gm["packs"]:
        pl = p["path"].lower()
        is_target_battle_skin = (
            prefixes_to_empty
            and pl.startswith("assetbundle/battle/skin/")
            and "_raw_" not in pl
            and any(pl.startswith(f"assetbundle/battle/skin/{pref}") for pref in prefixes_to_empty)
        )
        if is_target_battle_skin and len(p["items"]) > 0:
            np = dict(p)
            np["items"] = []
            kept_nonmod_packs.append(np)
            stats["emptied_battle_packs"] += 1
            continue
        if any((h in claimed_hashes or h in stripped_lod_hashes) for h, _ in p["items"]):
            np = dict(p)
            np["items"] = [(h, ext) for (h, ext) in p["items"] if h not in claimed_hashes and h not in stripped_lod_hashes]
            kept_nonmod_packs.append(np)
        else:
            kept_nonmod_packs.append(p)

    merged_packs = direct_mod_packs + kept_nonmod_packs
    path_to_idx = {p["path"]: i for i, p in enumerate(merged_packs)}
    merged_pairs = []
    for a, b in gm["pairs"]:
        pa, pb = gm["packs"][a]["path"], gm["packs"][b]["path"]
        if pa in path_to_idx and pb in path_to_idx:
            merged_pairs.append((path_to_idx[pa], path_to_idx[pb]))

    merged_main = dict(gm)
    merged_main["packs"] = merged_packs
    merged_main["pairs"] = merged_pairs

    packer_repls = {merged_main["path_id"]: core.serialize_packer_mono(merged_main)}
    for nm, lm in g_monos.items():
        if nm != "ResourcePackerInfoSetXML":
            packer_repls[lm["path_id"]] = core.serialize_packer_mono(lm)

    packer_cab = next(iter(g_pu["files"].keys()))
    merged_map["assetbundle/resourcepackerinfosetall.assetbundle"] = core.pack_aov_unityfs(
        packer_cab,
        core.rebuild_serialized_file(g_pcab, packer_repls),
        g_pu["unity_ver"],
        g_pu["unity_rev"],
    )

    # Layer 5C: resourceverificationinfosetall.assetbundle (exact Databin CRC32 sync!)
    # Always compute actual on-disk CRC32 for untouched Databins too so hotfix-updated `res goc`
    # Databins (e.g. ResKillBillboardCfg.bytes) never trigger a false CRC32 mismatch!
    merged_dbs = []
    updated_db_cnt = 0
    for path, gcrc in gv["dbs"]:
        if path in merged_map:
            merged_dbs.append((path, core.scrc32(merged_map[path])))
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
    merged_verif["dbs"] = merged_dbs
    verif_cab = next(iter(g_vu["files"].keys()))
    merged_map["assetbundle/resourceverificationinfosetall.assetbundle"] = core.pack_aov_unityfs(
        verif_cab,
        core.rebuild_serialized_file(g_vcab, {g_vpid: core.serialize_verif(merged_verif)}),
        g_vu["unity_ver"],
        g_vu["unity_rev"],
    )
    merged_map.update(direct_mod_pack_bytes)
    emit(54, "merge", f"Hợp nhất xong 3 bundle chỉ mục (đồng bộ {updated_db_cnt} CRC32 Databin).", "success")

    # ---------------- Stage 3: Sync Clean Output Directory ----------------
    emit(58, "sync", f"Đang copy sạch res goc + xuất mod trực tiếp sang {out_ver_dir}...", "info")
    desired: Dict[str, Path] = {}
    for p in goc_dir.rglob("*"):
        if p.is_file():
            rel = p.relative_to(goc_dir).as_posix()
            if rel not in merged_map:
                desired[rel] = p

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
    emit(82, "verify", "Đang kiểm định toàn vẹn 100%...", "info")
    o_monos, o_pu, _ = core.parse_packer_bundle(out_ver_dir / "assetbundle/resourcepackerinfosetall.assetbundle")
    ov, o_vu, _, _ = core.parse_verif_bundle(out_ver_dir / "assetbundle/resourceverificationinfosetall.assetbundle")
    _, o_du, _, _ = core.parse_dlc_bundle(out_ver_dir / "assetbundle/dlcconfig.assetbundle")
    om = o_monos["ResourcePackerInfoSetXML"]

    direct_paths = set(direct_mod_pack_bytes.keys())
    o_mod_packs = [p for p in om["packs"] if p["path"] in direct_paths]
    o_nonmod_packs = [p for p in om["packs"] if p["path"] not in direct_paths]
    o_mod_h = {h for p in o_mod_packs for h, _ in p["items"]}
    o_nonmod_h = {h for p in o_nonmod_packs for h, _ in p["items"]}
    if o_mod_h & o_nonmod_h:
        raise RuntimeError(f"Phát hiện {len(o_mod_h & o_nonmod_h)} xung đột HashCode!")

    # Verify 0 missing critical container hashes (prevents battle loading screen hangs!)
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
            raise RuntimeError(f"Thiếu file redirect trên đĩa: {p['path']}")

    for path, exp_crc in ov["dbs"]:
        actual = core.scrc32((out_ver_dir / path).read_bytes())
        if actual != exp_crc:
            raise RuntimeError(f"Lệch CRC32 Databin tại {path}: actual={actual} vs expected={exp_crc}")

    audit = {
        "total_files": len(all_expected),
        "selected_heroes": len(pairs_by_hero),
        "swapped_pairs": len(pair_map),
        "mod_packs": len(o_mod_packs),
        "hash_collisions": 0,
        "verif_databins_ok": len(ov["dbs"]),
        "stats": stats,
        "blocks_pos": {
            "dlcconfig": o_du["blocks_pos"],
            "resourcepackerinfosetall": o_pu["blocks_pos"],
            "resourceverificationinfosetall": o_vu["blocks_pos"],
        },
    }
    emit(
        88,
        "verify",
        f"Kiểm định ĐẠT 100%: 0 xung đột HashCode, {len(ov['dbs'])}/{len(ov['dbs'])} CRC32 Databin khớp, {len(pair_map)} cặp skin đã áp dụng đủ 5 lớp.",
        "success",
    )

    # ---------------- Stage 5: Full Resources.zip + manifest.json + project.json ----------------
    zip_info = None
    if export_zip:
        emit(90, "package", "Đang đóng gói Resources.zip đầy đủ...", "info")
        zip_path = out_base / "Resources.zip"
        zip_tmp = out_base / "Resources.zip.tmp"
        all_files = sorted(p for p in out_ver_dir.rglob("*") if p.is_file())
        # Archive relative to `out_ver_dir.parent` (`1.64.1/...` directly inside Resources.zip)
        # so extracting Resources.zip on iPhone/PC yields `Resources/1.64.1/...` ready to use immediately!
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
            "mode": "direct_res_goc_mod",
            "target_version": goc_ver,
            "version_folder": ver_folder,
            "pairs": [
                {
                    "hero_id": tid // 100,
                    "hero_name": hero_tools.HERO_CATALOG.get(tid // 100, (str(tid // 100), ""))[0],
                    "target_skin_id": tid,
                    "donor_skin_id": did,
                }
                for tid, did in sorted(pair_map.items())
            ],
            "audit": audit,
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
            "selected_hero_ids": sorted(pairs_by_hero.keys()),
            "direct_pairs": [
                {"hero_id": tid // 100, "target_skin_id": tid, "donor_skin_id": did}
                for tid, did in sorted(pair_map.items())
            ],
            "export_zip": export_zip,
            "export_manifest": export_manifest,
            "last_audit": audit,
        },
        allow_existing=True,
    )

    emit(100, "done", f"Hoàn tất tạo Mod Skin trực tiếp từ res goc trong {elapsed}s!", "success")
    return {
        "ok": True,
        "elapsed_sec": elapsed,
        "output_dir": str(out_base),
        "output_version_dir": str(out_ver_dir),
        "audit": audit,
        "zip": zip_info,
        "manifest": manifest_path,
    }
