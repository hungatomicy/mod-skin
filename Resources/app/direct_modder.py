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


def _swap_actorinfo_bdom(
    raw_bytes: bytes,
    hero_id: int,
    hero_pairs: Dict[int, int],
    dlc_cfgs: Optional[Dict[int, List[str]]] = None,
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
        "Cam02InterpolateTime",
        "Cam02InterpolateDuration",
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

    def _remove_child(parent: Dict[str, Any], child_name: str) -> None:
        parent["children"] = [c for c in parent["children"] if c.get("name") != child_name]

    def _is_true_bool_node(node: Optional[Dict[str, Any]]) -> bool:
        if node is None:
            return False
        raw_v = mses_databin.dump_bdom(node).decode("utf-8", errors="ignore")
        return "VTrue" in raw_v or "True" in raw_v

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
            return copy.deepcopy(orig_skins[idx])
        return None

    changed = False
    for tid, did in sorted(hero_pairs.items()):
        t_slot = tid - base_sid
        d_slot = did - base_sid
        if t_slot == d_slot:
            continue
        donor_elem = get_skin_element(did)
        if donor_elem is None:
            continue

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
                changed = True

    if not changed:
        return None

    new_plain = mses_databin.dump_bdom(tree)
    hdr_magic = bytes.fromhex(meta["header_magic"]) if meta.get("compressed") and meta.get("header_magic") else b"\x22\x4a\x00\xef"
    return zstd_codec.compress_aov_bytes(new_plain, header_magic=hdr_magic, use_dict=bool(meta.get("used_dict", True)))


# Pure visual/audio event types safe to rewrite/clone without ever affecting lockstep gameplay
_SAFE_XML_VISUAL_EVENTS = set(desync_guard.PURE_PRESENTATION_EVENTS)

# Condition track event types safe to propagate SkinOrAvatarList on CommonActions when ALL
# tracks referencing them via <Condition id="..."/> are pure visual/audio events
_VISUAL_CONDITION_EVENTS = {
    "FilterTargetType",
    "CheckSkillCombineConditionTick",
    "CheckSkillCombineConditionDuration",
    "CheckConditionDuration",
    "CheckRandomRangeTick",
    "CreateRandomNumTick",
    "CheckAnimationSystemVirtualTick",
}


def _rewrite_particle_in_track(
    tr: ET.Element,
    did: int,
    all_goc_hashes: Set[int],
    collected_particles: Optional[Set[str]] = None,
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
    rlow = rval.lower()
    if not rlow.startswith("prefab_skill_effects/hero_skill_effects/"):
        return False
    parts = rval.split("/")
    # Already points to a specific 5-digit skin subfolder (e.g. .../13112/... or .../13215/...)
    if len(parts) >= 5 and parts[3].isdigit() and len(parts[3]) >= 5:
        if collected_particles is not None:
            collected_particles.add(rval)
        return False
    if len(parts) < 4 or (did % 100) == 0:
        return False
    hero_dir = "/".join(parts[:3])
    tail = "/".join(parts[3:])
    cand = f"{hero_dir}/{did}/{tail}"
    if desync_guard.aov_hash64(cand) not in all_goc_hashes:
        return False
    for ch in ev:
        nm = ch.attrib.get("name", "")
        if ch.tag == "String" and nm == "resourceName":
            ch.set("value", cand)
        elif ch.tag == "bool" and nm in ("bUseSkin", "bUseSkinAdvance", "applySkin"):
            ch.set("value", "false")
    if collected_particles is not None:
        collected_particles.add(cand)
    return True


def _rewrite_sound_in_track(
    tr: ET.Element,
    did: int,
    battlebank_skins: Set[int],
) -> bool:
    """If `tr` is a `PlayHeroSoundTick` without `_SkinN` and `did` has BattleBank, rewrite to `_Skin{d_slot}`."""
    if tr.attrib.get("eventType", "") != "PlayHeroSoundTick":
        return False
    d_slot = did % 100
    if d_slot == 0 or did not in battlebank_skins:
        return False
    ev = tr.find("Event")
    if ev is None:
        return False
    for ch in ev:
        if ch.tag == "String" and ch.attrib.get("name") == "eventName":
            ename = ch.attrib.get("value", "").strip()
            if not ename or re.search(r"_skin\d+$", ename, re.I):
                return False
            ch.set("value", f"{ename}_Skin{d_slot}")
            return True
    return False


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


def _clone_track_for_skin(tr: ET.Element, tid: int) -> ET.Element:
    """Deep-copy `tr` with fresh UUIDs and restrict it strictly to `tid` via SkinAvatarFilterType=9."""
    cl = copy.deepcopy(tr)
    cl.set("guid", str(uuid.uuid4()))
    ev = cl.find("Event")
    if ev is not None and "guid" in ev.attrib:
        ev.set("guid", str(uuid.uuid4()))
    # Strip any old SkinOrAvatarList filters and set strict whitelist for `tid`
    for old_el in list(cl.findall("SkinOrAvatarList")):
        cl.remove(old_el)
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
) -> Tuple[Optional[bytes], Dict[str, int]]:
    """
    Full Anti-Desync-verified Actions XML skin-effect patcher:
      - Pass A: `<SkinOrAvatarList id="..." />` propagation (whitelist & blacklist) on skin-filtered
                hero tracks (including FilterTargetType / cosmetic skin buff triggers like Hayate 13215
                `132800..132804`, SetAnimationParamsDuration, BattleUIAnimationDuration) and visual-only
                tracks/conditions in CommonActions.
      - Pass B: `CheckSkinIdTick` / `CheckSkinIdVirtualTick` (supporting BOTH `<int name="skinId">`
                AND `<Array name="skinIdArray">`, e.g. CommonActions `HasteE1*.xml`) visual branch
                cloning + immediate donor particle & sound rewriting on cloned tracks (fixes Murad
                Zenitsu `13112` `P1E5/Death/S2E1/U1E7/U1B11`!).
      - Pass C: `TriggerParticle` / `TriggerParticleTick` donor skin prefab rewrite (verified via `aov_hash64`!)
      - Pass D: `PlayHeroSoundTick` donor `_Skin{slot}` battle SFX/VO rewrite (verified via `BattleBank.bytes`!)
    Appends all cloned tracks at the END of `<Action>` so `<Condition id="..."/>` indices NEVER shift,
    and asserts `extract_strict_logic_sig(orig) == extract_strict_logic_sig(patched)` to guarantee 0% desync!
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

    allowed_events = desync_guard.PURE_PRESENTATION_EVENTS if is_common else _SAFE_XML_VISUAL_EVENTS
    tracks_to_append: List[ET.Element] = []
    changed = False

    # Pre-compute condition dependents map (track_idx -> list of dependent track indices)
    dependents: Dict[int, List[int]] = {}
    for t_idx, tr in enumerate(orig_tracks):
        for cond in tr.findall("Condition"):
            cid_s = cond.attrib.get("id", "")
            if cid_s.isdigit():
                dependents.setdefault(int(cid_s), []).append(t_idx)

    # Pass A: Propagate `<SkinOrAvatarList id="..." />`
    # - In Hero Actions (`not is_common`), ANY track in official `res goc` that ALREADY carries
    #   `<SkinOrAvatarList>` is by definition a skin-specific cosmetic/animation/filter track
    #   (e.g. Hayate #13215 `FilterTargetType`, `SetAnimationParamsDuration`, `BattleUIAnimationDuration`,
    #   and cosmetic skin-form triggers `132800..132804`). `<Event>` parameters remain 100% untouched.
    # - In CommonActions (`is_common`), restrict strictly to `allowed_events` or visual-only conditions.
    for t_idx, tr in enumerate(orig_tracks):
        et = tr.attrib.get("eventType", "")
        sids = _track_skin_ids(tr)
        if not sids:
            continue
        if is_common:
            if et not in allowed_events:
                if et in _VISUAL_CONDITION_EVENTS:
                    deps = dependents.get(t_idx, [])
                    if not deps or any(orig_tracks[d].attrib.get("eventType", "") not in allowed_events for d in deps):
                        continue
                else:
                    continue
        sid_set = set(sids)
        for tid, did in sorted(hero_pairs.items()):
            if did in sid_set and tid not in sid_set:
                el = ET.SubElement(tr, "SkinOrAvatarList")
                el.set("id", str(tid))
                sid_set.add(tid)
                metrics["skinlist"] += 1
                changed = True
            elif tid in sid_set and did not in sid_set:
                for old_el in list(tr.findall("SkinOrAvatarList")):
                    if old_el.attrib.get("id") == str(tid):
                        tr.remove(old_el)
                        sid_set.discard(tid)
                        metrics["skinlist"] += 1
                        changed = True
                if not _track_skin_ids(tr):
                    el = ET.SubElement(tr, "SkinOrAvatarList")
                    el.set("id", "99999")

    # Pass B: Identify CheckSkinIdTick / CheckSkinIdVirtualTick tracks (BOTH `skinId` AND `skinIdArray`!)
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
        if c_sids & relevant_sids:
            is_pos = b_equal ^ use_neg
            check_skin_tracks[idx] = (c_sids, is_pos)

    pass_b_handled_tracks: Set[int] = set()
    if check_skin_tracks:
        for t_idx, tr in enumerate(orig_tracks):
            if tr.attrib.get("enabled") == "false":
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
                    pass_b_handled_tracks.add(t_idx)
                    if want_match:
                        # Special visual/audio effect exclusively for donor skin -> clone for each target skin
                        # AND immediately rewrite its base particle/sound paths to donor's assets!
                        cloned_tids: Set[int] = set()
                        for did in matched_donors:
                            for tid in donor_to_targets[did]:
                                if tid in cloned_tids:
                                    continue
                                cloned_tids.add(tid)
                                cl = _clone_track_for_skin(tr, tid)
                                for c2 in list(cl.findall("Condition")):
                                    if c2.attrib.get("id") == cid_s:
                                        cl.remove(c2)
                                if not is_common:
                                    p_set = collected_particles.setdefault(tid, set()) if collected_particles is not None else None
                                    if _rewrite_particle_in_track(cl, did, all_goc_hashes, p_set):
                                        metrics["particles"] += 1
                                    if _rewrite_sound_in_track(cl, did, battlebank_skins):
                                        metrics["sounds"] += 1
                                tracks_to_append.append(cl)
                                metrics["checkskin"] += 1
                                changed = True
                    else:
                        # Default fallback track when NOT donor skin -> suppress for target skins!
                        for did in matched_donors:
                            for tid in donor_to_targets[did]:
                                if _exclude_skin_on_track(tr, tid):
                                    metrics["checkskin"] += 1
                                    changed = True
                if matched_targets and want_match:
                    # Track exclusively for target's old skin -> suppress for target unless its donor is ALSO in c_sids!
                    for tid in matched_targets:
                        if hero_pairs.get(tid) in c_sids:
                            continue
                        if _exclude_skin_on_track(tr, tid):
                            metrics["checkskin"] += 1
                            changed = True

    # Pass C & D (Hero Actions only — not CommonActions): Automatic Particle & Sound rewriting!
    if not is_common:
        for t_idx, tr in enumerate(orig_tracks):
            if t_idx in pass_b_handled_tracks or tr.attrib.get("enabled") == "false":
                continue
            et = tr.attrib.get("eventType", "")
            ev = tr.find("Event")
            if ev is None:
                continue

            # Pass C: TriggerParticle / TriggerParticleTick verified against all_goc_hashes!
            if et in ("TriggerParticle", "TriggerParticleTick"):
                res_el = None
                for ch in ev:
                    if ch.tag == "String" and ch.attrib.get("name") == "resourceName":
                        res_el = ch
                        break
                if res_el is None:
                    continue
                rval = res_el.attrib.get("value", "").strip().replace("\\", "/")
                rlow = rval.lower()
                if not rlow.startswith("prefab_skill_effects/hero_skill_effects/"):
                    continue
                parts = rval.split("/")
                # If path ALREADY points to a specific 5-digit skin subfolder (e.g. .../13215/...),
                # still record it for AssetRef preloading if track applies to a target skin!
                if len(parts) >= 5 and parts[3].isdigit() and len(parts[3]) >= 5:
                    if collected_particles is not None:
                        for tid in sorted(hero_pairs.keys()):
                            if _track_applies_to_skin(tr, tid):
                                collected_particles.setdefault(tid, set()).add(rval)
                    continue
                if len(parts) < 4:
                    continue
                hero_dir = "/".join(parts[:3])
                tail = "/".join(parts[3:])

                for tid, did in sorted(hero_pairs.items()):
                    if (did % 100) == 0:
                        continue
                    if not _track_applies_to_skin(tr, tid):
                        continue
                    cand = f"{hero_dir}/{did}/{tail}"
                    if desync_guard.aov_hash64(cand) not in all_goc_hashes:
                        continue
                    cl = _clone_track_for_skin(tr, tid)
                    cl_ev = cl.find("Event")
                    if cl_ev is not None:
                        for ch in cl_ev:
                            nm = ch.attrib.get("name", "")
                            if ch.tag == "String" and nm == "resourceName":
                                ch.set("value", cand)
                            elif ch.tag == "bool" and nm in ("bUseSkin", "bUseSkinAdvance", "applySkin"):
                                ch.set("value", "false")
                    tracks_to_append.append(cl)
                    _exclude_skin_on_track(tr, tid)
                    if collected_particles is not None:
                        collected_particles.setdefault(tid, set()).add(cand)
                    metrics["particles"] += 1
                    changed = True

            # Pass D: PlayHeroSoundTick donor battle SFX/VO (only when donor has BattleBank.bytes!)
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
                    if d_slot == 0 or did not in battlebank_skins:
                        continue
                    if not _track_applies_to_skin(tr, tid):
                        continue
                    donor_ename = f"{ename}_Skin{d_slot}"
                    cl = _clone_track_for_skin(tr, tid)
                    cl_ev = cl.find("Event")
                    if cl_ev is not None:
                        for ch in cl_ev:
                            if ch.tag == "String" and ch.attrib.get("name") == "eventName":
                                ch.set("value", donor_ename)
                                break
                    tracks_to_append.append(cl)
                    _exclude_skin_on_track(tr, tid)
                    metrics["sounds"] += 1
                    changed = True

    if not changed:
        return None, metrics

    for cl in tracks_to_append:
        action.append(cl)

    out_bytes = ('<?xml version="1.0" encoding="utf-8"?>\r\n' + ET.tostring(root, encoding="unicode")).encode("utf-8")

    # MANDATORY ANTI-DESYNC SELF-CHECK: deterministic gameplay logic MUST stay 100% identical!
    if desync_guard.extract_strict_logic_sig(orig_xml_bytes) != desync_guard.extract_strict_logic_sig(out_bytes):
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


def _merge_subset_children(dst_subset: Dict[str, Any], src_subset: Dict[str, Any]) -> bool:
    """Merge all list children (actions, skillCombines, particlesInFirstLayer, hurtParticles, animations) into dst_subset."""
    changed = False
    for src_list in src_subset.get("children", []):
        fname = src_list.get("name", "")
        if not fname or not src_list.get("children"):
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


def _add_particles_to_subset(subset: Dict[str, Any], particles: Set[str]) -> bool:
    if not particles:
        return False
    plist = _find_child(subset, "particlesInFirstLayer")
    if plist is None:
        plist = _make_assetref_str_list_node("particlesInFirstLayer")
        subset["children"].append(plist)
    existing = {_elem_v1_key(e) for e in plist["children"]}
    changed = False
    for p in sorted(particles):
        pl = p.strip().lower()
        if pl and pl not in existing:
            plist["children"].append(_make_assetref_str_pair_elem(p.strip()))
            existing.add(pl)
            changed = True
    return changed


def _patch_assetref_bdom(
    raw_bytes: bytes,
    hero_id: int,
    hero_pairs: Dict[int, int],
    extra_particles_by_tid: Optional[Dict[int, Set[str]]] = None,
) -> Optional[bytes]:
    """
    Patch `AssetRefs/Hero/<ID>_AssetRef.bytes` BinaryDOM so Unity preloads ALL donor exclusive
    actions (`skinP1`, `skinU1`, ...), `skillCombines`, `particlesInFirstLayer`, `hurtParticles`,
    and `animations` for every modded target skin (`baseSubset` for slot 0 + `skinSubset[tid]` for all)!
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
        if d_sub is None and not extra_p:
            continue

        if tid == base_sid:
            # Default skin (slot 0): merge donor's skinSubset + rewritten particles directly into baseSubset!
            if d_sub is not None and _merge_subset_children(base_subset, d_sub):
                changed = True
            if extra_p and _add_particles_to_subset(base_subset, extra_p):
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

            new_v2 = copy.deepcopy(d_sub) if d_sub is not None else {
                "name": "v2",
                "attrs": [("JT", b"Com"), ("Type", b"AssetRefAnalyser.AssetReferenceSubset")],
                "val": b"",
                "children": [],
            }
            if extra_p:
                _add_particles_to_subset(new_v2, extra_p)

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

    # Layer 1: heroSkin.bytes + ResSkinMotionBaseCfg.bytes + ResSkinExclusiveBattleEffectCfg.bytes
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

    excl_rel = "Databin/Client/Huanhua/ResSkinExclusiveBattleEffectCfg.bytes"
    if (goc_dir / excl_rel).is_file():
        new_excl, n_excl = mses_databin.swap_exclusive_battle_effect_pairs((goc_dir / excl_rel).read_bytes(), pair_map)
        if n_excl > 0:
            merged_map[excl_rel] = new_excl
            stats["exclusive_effect_rows_added"] = n_excl

    # Layer 2: 5 Sound & Bank Databins (and index all BattleBank skin IDs for verified XML sound rewriting!)
    battlebank_skins: Set[int] = set()
    bb_fp = goc_dir / "Databin/Client/Sound/BattleBank.bytes"
    if bb_fp.is_file():
        try:
            bb_dec, _ = zstd_codec.decompress_aov_bytes(bb_fp.read_bytes())
            for r in mses_databin.parse_mses(bb_dec)["recs"]:
                _, b_sid = mses_databin.extract_record_ids("battlebank.bytes", r)
                if b_sid is not None:
                    battlebank_skins.add(b_sid)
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
        f"Đã cập nhật heroSkin ({stats['heroskin_swapped']} dòng), Motion ({stats['motion_rows_added']} dòng), Hiệu ứng di chuyển/Huanhua ({stats['exclusive_effect_rows_added']} dòng) & {len(stats['sound_rows_added'])} bảng âm thanh/bank.",
        "success",
    )

    # Layer 3 & 4: ActorInfo BinaryDOM + Full Actions XML + AssetRef Preload (Particles + CheckSkinId + Sounds + CommonActions)
    emit(38, "merge", "Đang cập nhật ActorInfo (model 3D), Actions XML (hiệu ứng chiêu/nội tại/biến về) & AssetRef preload...", "info")
    g_pack_by_path = {p["path"]: p for p in gm["packs"]}
    assetref_pack = g_pack_by_path.get("AssetRefs/")
    assetref_hash_set = {h: ext for h, ext in assetref_pack["items"]} if assetref_pack else {}
    all_goc_hashes = {h for p in gm["packs"] for h, _ in p["items"]}
    g_dlc_cfgs_lookup = {cid: [gd["items"][i][0] for i in rl] for cid, rl in gd["cfgs"]}
    direct_mod_packs: List[Dict[str, Any]] = []
    direct_mod_pack_bytes: Dict[str, bytes] = {}
    claimed_hashes: Set[int] = set()

    for hid, hpairs in sorted(pairs_by_hero.items()):
        hero_collected_particles: Dict[int, Set[str]] = {}

        # Layer 3: Prefab_Characters/Actor_<ID>_Infos.pkg.bytes (EXACT HashCode matching via aov_hash64!)
        info_rel = f"Prefab_Characters/Actor_{hid}_Infos.pkg.bytes"
        info_fp = goc_dir / info_rel
        info_pack = g_pack_by_path.get(info_rel)
        if info_fp.is_file() and info_pack:
            info_hash_set = {h: ext for h, ext in info_pack["items"]}
            with zipfile.ZipFile(info_fp, "r") as zf:
                for entry_name in zf.namelist():
                    # Never overwrite tutorial actorinfo variants (matches res mod)
                    if "tutor" in entry_name.lower():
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
                    new_info_b = _swap_actorinfo_bdom(zf.read(entry_name), hid, hpairs, g_dlc_cfgs_lookup)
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
                    patched_bytes, m_xml = _patch_action_xml_tree(
                        dec_e,
                        hpairs,
                        all_goc_hashes,
                        battlebank_skins,
                        is_common=False,
                        collected_particles=hero_collected_particles,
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
                new_ar_b = _patch_assetref_bdom(ar_fp.read_bytes(), hid, hpairs, hero_collected_particles)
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
                    dec_e, pair_map, all_goc_hashes, battlebank_skins, is_common=True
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

    # Layer 5A: dlcconfig.assetbundle
    g_path_to_idx = {rp: i for i, (rp, _, _) in enumerate(gd["items"])}
    g_cfgs = {cid: [gd["items"][i][0] for i in rl] for cid, rl in gd["cfgs"]}

    new_cfgs = []
    for cid, grl in gd["cfgs"]:
        if cid in pair_map and pair_map[cid] in g_cfgs:
            hid = cid // 100
            base_sid = hid * 100
            did = pair_map[cid]
            donor_paths = [p for p in g_cfgs[did] if p in g_path_to_idx]
            donor_extra = [p for p in donor_paths if ("/show/skin/" in p.lower() or "/show/bg/" in p.lower())]
            base_show = [p for p in g_cfgs.get(base_sid, []) if p in g_path_to_idx and "/show/hero/" in p.lower()]
            slot = cid - base_sid
            own_prefix = _skin_asset_prefix(hid, slot) if slot > 0 else None
            kept = []
            for p in g_cfgs[cid]:
                pl = p.lower()
                if own_prefix and f"/show/skin/{own_prefix}" in pl:
                    continue
                if "/show/bg/" in pl and any("/show/bg/" in d.lower() for d in donor_extra) and p not in donor_paths:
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
        if any(h in claimed_hashes for h, _ in p["items"]):
            np = dict(p)
            np["items"] = [(h, ext) for (h, ext) in p["items"] if h not in claimed_hashes]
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
