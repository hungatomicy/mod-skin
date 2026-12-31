"""
AoV Anti-Desync Guard ("Chống Trận Ảo") — Pure Python stdlib + zstd_codec + mses_databin.

Prevents deterministic lockstep desync ("trận ảo") when porting outdated `res mod` packs
(e.g. 1.64.1.12) onto a newer clean `res goc` (e.g. 1.64.1.15):
  1. Blocks outdated gameplay-stat Databins (`hero.bytes`, `rescharactercomponent.bytes`)
     from ever overwriting clean `res goc`.
  2. Row-merges skin/sound MSES Databins (`heroskin`, `battlebank`, `lobbybank`,
     `herosound`, `lobbysound`, `chatsound`, `resskinmotionbasecfg`) ONTO clean `res goc`
     so newest skins/heroes are never deleted and outdated balance data never leaks in.
  3. Compares every modded Action XML (including `CommonActions` & `Actor_*_Actions`)
     against clean `res goc` and drops any XML whose deterministic gameplay logic
     (Action length/fps/loop, bullets, hitboxes, buffs, cooldowns, moves, filters)
     diverges from `res goc`, while keeping all presentation-only XMLs (~96%+).
  4. Guards `ActorInfo` overrides against gameplay-critical field diffs (collision, speed, AI).
  5. Provides exact AoV 64-bit `aov_hash64(path_no_ext)` for 100% accurate ZIP entry routing.
"""

from __future__ import annotations

import io
import re
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

import mses_databin
import zstd_codec

# Databins that carry gameplay stats / hero definitions and MUST NEVER be downgraded by an outdated res mod
BLOCKED_GAMEPLAY_DATABINS = {
    "hero.bytes",
    "rescharactercomponent.bytes",
}

# Skin/sound MSES tables that SHOULD be row-merged onto clean res goc instead of full-file replaced
SKIN_SOUND_MERGE_DATABINS = {
    "heroskin.bytes": "Databin/Client/Actor/heroSkin.bytes",
    "resskinmotionbasecfg.bytes": "Databin/Client/Motion/ResSkinMotionBaseCfg.bytes",
    "battlebank.bytes": "Databin/Client/Sound/BattleBank.bytes",
    "lobbybank.bytes": "Databin/Client/Sound/LobbyBank.bytes",
    "herosound.bytes": "Databin/Client/Sound/HeroSound.bytes",
    "lobbysound.bytes": "Databin/Client/Sound/LobbySound.bytes",
    "chatsound.bytes": "Databin/Client/Sound/ChatSound.bytes",
}

# Pure visual/audio/animation/UI/skin-check events that do NOT alter deterministic lockstep simulation
PURE_PRESENTATION_EVENTS = {
    "PlayHeroSoundTick",
    "PlaySoundTick",
    "StopSoundTick",
    "TriggerParticle",
    "TriggerParticleTick",
    "PlayAnimDuration",
    "PlayAnimation",
    "PlayAnimationTick",
    "ChangeAnimDuration",
    "ChangeAnimTick",
    "SetAnimationParamsTick",
    "SetAnimationParamsDuration",
    "SetVisibility",
    "SetActorVisibilityTick",
    "SetActorNodeActiveDuration",
    "SetActorNodeActiveTick",
    "SetMeshVisible",
    "CameraShakeDuration",
    "CameraHeightDuration",
    "SetCameraHeightDuration",
    "PlayMaterialEffectDuration",
    "PlayMaterialHurtEffect",
    "MaterialHurtEffect",
    "MaterialSwitchDuration",
    "SetMaterialDuration",
    "ChangeMaterialDuration",
    "SetMaterialParamsDuration",
    "HideActorMeshDuration",
    "HideActorModelDuration",
    "ShowActorMeshDuration",
    "ChangeActorMeshDuration",
    "ChangeActorMeshTick",
    "MoveBeamDuration",
    "LinkEffectDuration",
    "MinimapEffect",
    "ShowExtraBtnParticleDuration",
    "TriggerUIAddPartical",
    "TriggerHeroHudParticle",
    "SkillUIEffectDuration",
    "EnableMeshRenderer",
    "ShowHeroSkinEffect",
    "SwitchSkinEffect",
    # NOTE: `ScaleMeshDuration` is intentionally EXCLUDED (LAGE calls `SetCollisionScale` / `RecorveCollisionScale`!)
    "ChangeModelScaleDuration",
    "ChangeHDHeightDuration",
    "ShowComboEffectDuration",
    "ChangeIndicatorTick",
    "SkinSwitchTick",
    "CheckSkinIdTick",
    "CheckSkinIdVirtualTick",
    "CheckAnimationSystemVirtualTick",
    "BattleUIAnimationDuration",
    "BattleUIAnimationTick",
    "TriggerDynamicHUDPart",
    "SetHudVisibleDuration",
    "CommonSkillProcessBarDuration",
    "TriggerMutiMatsTick",
    "SetMaterialParamsTick",
    "RefreshMainRenderTick",
    "ChangeSpringDuration",
    "SpringNodeDuration",
    "PlayHeroSoundDuration",
    "SetActorVisibilityDuration",
    "SetActorHudScaleDuration",
    "SetParticleAutoSynchroActorAnimatorParams",
    "SetAnimationPlayingTime",
    "GetHolidayResourcePathTick",
}

# Pure leaf visual/audio/render events (excludes CheckSkinId* gates which may guard gameplay tracks!)
PURE_LEAF_PRESENTATION_EVENTS = PURE_PRESENTATION_EVENTS - {
    "CheckSkinIdTick",
    "CheckSkinIdVirtualTick",
}

# Read-only condition events that have ZERO lockstep side-effects (NO PRNG, NO objId, NO buff/bullet)
# and are pure-presentation ONLY when ALL of their transitive dependents are pure-presentation.
# NOTE: `FilterTargetType` (Logic AGE `FilterTargetTypeDynamicData`) is intentionally EXCLUDED;
# only client-only `FilterTargetTypeClient` is allowed!
READONLY_VISUAL_CONDITION_EVENTS = {
    "FilterTargetTypeClient",
    "CheckSkillCombineConditionTick",
    "CheckSkillCombineConditionDuration",
    "CheckConditionDuration",
    "CheckAnimationSystemVirtualTick",
    "CheckSkinIdTick",
    "CheckSkinIdVirtualTick",
}


def _is_logic_checkskin_track(tr: ET.Element) -> bool:
    """
    Return True if `tr` is a `CheckSkinIdTick` that runs inside AoV's LogicFrame
    (i.e. lacks `<bool name="bSkipLogicCheck" value="true" />`).
    `CheckSkinIdVirtualTick` and `CheckSkinIdTick` with `bSkipLogicCheck="true"` are display-only.
    """
    if tr.attrib.get("eventType", "") != "CheckSkinIdTick":
        return False
    ev = tr.find("Event")
    if ev is None:
        return True
    for ch in ev:
        if ch.attrib.get("name") == "bSkipLogicCheck" and ch.attrib.get("value", "").lower() == "true":
            return False
    return True


def _has_logic_param_write(tr: ET.Element) -> bool:
    """Return True if a CheckSkillCombineCondition* track writes a RefParam in Logic (`bCheckSetParam` / `refParamName`)."""
    et = tr.attrib.get("eventType", "")
    if et not in ("CheckSkillCombineConditionTick", "CheckSkillCombineConditionDuration"):
        return False
    ev = tr.find("Event")
    if ev is None:
        return False
    for ch in ev:
        nm = ch.attrib.get("name", "")
        val = ch.attrib.get("value", "")
        if nm == "bCheckSetParam" and val.lower() == "true":
            return True
        if nm == "refParamName" and val.strip():
            return True
        if ch.attrib.get("useRefParam", "").lower() == "true":
            return True
    return False


def _stop_track_targets(tr: ET.Element) -> List[int]:
    """Return all integer track indices targeted by a `StopTrack` or `StopTracks` element."""
    et = tr.attrib.get("eventType", "")
    ev = tr.find("Event")
    if ev is None:
        return []
    targets: List[int] = []
    if et == "StopTrack":
        for ch in ev:
            if ch.tag == "TrackObject" and ch.attrib.get("name") == "trackId":
                sid = ch.attrib.get("id", "")
                if sid.isdigit():
                    targets.append(int(sid))
    elif et == "StopTracks":
        for ch in ev:
            if ch.tag == "Array" and ch.attrib.get("name") == "trackIds":
                for sub in ch:
                    sid = sub.attrib.get("id", "")
                    if sid.isdigit():
                        targets.append(int(sid))
    return targets


def _non_stop_track_object_refs(tr: ET.Element) -> List[int]:
    """Return all integer track indices referenced via `<TrackObject id=...>` on non-StopTrack events
    (e.g. `CombinationConditionTick`, `CombinationConditionDuration`, `StopFollowParent`, `SaveEventSeq`)."""
    if tr.attrib.get("eventType", "") in ("StopTrack", "StopTracks"):
        return []
    refs: List[int] = []
    for to in tr.findall(".//TrackObject"):
        sid = to.attrib.get("id", "")
        if sid.isdigit():
            refs.append(int(sid))
    return refs


def classify_pure_visual_tracks(tracks: List[ET.Element]) -> Set[int]:
    """
    Two-stage cycle-safe classification of 100% pure-presentation track indices in an AoV Action XML:
      Stage 1 (Backward Gameplay Lock):
        - Seeds `gameplay_locked` with every non-presentation track, every Logic `CheckSkinIdTick`
          (missing `bSkipLogicCheck="true"`), `SetObjectDirectionTick`, `FilterTargetType`, etc.
        - Propagates `gameplay_locked` BACKWARD across BOTH `<Condition id=...>` AND non-StopTrack
          `<TrackObject id=...>` edges (`CombinationConditionTick/Duration`, `StopFollowParent`,
          `SaveEventSeq`), AND across `StopTrack`/`StopTracks` targeting any locked track.
        - Guarantees NO track (not even a `TriggerParticle`/`PlayAnimDuration` leaf!) is ever
          classified as pure-visual if ANY gameplay track depends on it!
      Stage 2 (Bottom-Up Pure-Visual Fixed Point):
        - Starts from unlocked `PURE_LEAF_PRESENTATION_EVENTS` leaves and expands through unlocked
          `StopTrack`/`StopTracks` (all targets pure-visual) and unlocked `READONLY_VISUAL_CONDITION_EVENTS`
          (non-empty dependents, all pure-visual).
    Any track NOT in the returned set MUST NEVER have its `SkinAvatarFilterType`, `<SkinOrAvatarList>`,
    or `CheckSkinId*` condition mutated!
    """
    n = len(tracks)
    dependents: Dict[int, List[int]] = {}
    stop_targets: Dict[int, List[int]] = {}
    for ti, tr in enumerate(tracks):
        for cond in tr.findall("Condition"):
            cid = cond.attrib.get("id", "")
            if cid.isdigit():
                cidx = int(cid)
                if 0 <= cidx < n:
                    dependents.setdefault(cidx, []).append(ti)
        for tidx in _non_stop_track_object_refs(tr):
            if 0 <= tidx < n:
                dependents.setdefault(tidx, []).append(ti)
        if tr.attrib.get("eventType", "") in ("StopTrack", "StopTracks"):
            stop_targets[ti] = [t for t in _stop_track_targets(tr) if 0 <= t < n]

    allowed_vis_types = PURE_LEAF_PRESENTATION_EVENTS | READONLY_VISUAL_CONDITION_EVENTS | {"StopTrack", "StopTracks"}
    gameplay_locked: Set[int] = set()
    for i, tr in enumerate(tracks):
        et = tr.attrib.get("eventType", "")
        if et not in allowed_vis_types or _is_logic_checkskin_track(tr) or _has_logic_param_write(tr):
            gameplay_locked.add(i)

    locked_changed = True
    while locked_changed:
        locked_changed = False
        for i, tr in enumerate(tracks):
            if i in gameplay_locked:
                continue
            ds = dependents.get(i, [])
            if any(d in gameplay_locked for d in ds):
                gameplay_locked.add(i)
                locked_changed = True
                continue
            et = tr.attrib.get("eventType", "")
            if et in ("StopTrack", "StopTracks"):
                tids = stop_targets.get(i, [])
                if (not tids) or any(t in gameplay_locked for t in tids):
                    gameplay_locked.add(i)
                    locked_changed = True

    pure_vis: Set[int] = {
        i for i, tr in enumerate(tracks)
        if (i not in gameplay_locked) and (tr.attrib.get("eventType", "") in PURE_LEAF_PRESENTATION_EVENTS)
    }

    changed = True
    while changed:
        changed = False
        for i, tr in enumerate(tracks):
            if i in pure_vis or i in gameplay_locked:
                continue
            et = tr.attrib.get("eventType", "")
            if et in ("StopTrack", "StopTracks"):
                tids = stop_targets.get(i, [])
                if tids and all(t in pure_vis for t in tids):
                    pure_vis.add(i)
                    changed = True
            elif et in READONLY_VISUAL_CONDITION_EVENTS:
                ds = dependents.get(i, [])
                if ds and all(d in pure_vis for d in ds):
                    pure_vis.add(i)
                    changed = True
    return pure_vis

# Gameplay-critical ActorInfo BinaryDOM fields (if changed in an outdated mod -> desync!)
GAMEPLAY_ACTORINFO_FIELDS = {
    "collisionType",
    "iCollisionCenter",
    "iCollisionSize",
    "BtResourcePath",
    "callMonsterConfigID",
    "runAnimationBaseSpeed",
    "deadAgePath",
    "iBulletHeight",
    "iMaxSpeed",
}


def _hash31(s: str) -> int:
    h = 0
    for c in s.encode("utf-8"):
        h = (h * 31 + c) & 0xFFFFFFFF
    return h


def aov_hash64(full_path_no_ext: str) -> int:
    """
    Exact AoV 64-bit resource HashCode used by `ResourcePackerInfoSetXML`:
      hi32 = hash31(basename_lower_no_ext)
      lo32 = hash31(full_path_lower_no_ext)
      returns signed int64.
    Verified bit-exact on Actor_105_Actions (`prefab_characters/prefab_hero/105_lianpo/skill/a1` -> 13127186988103).
    """
    norm = full_path_no_ext.replace("\\", "/").strip("/").lower()
    base = norm.rsplit("/", 1)[-1]
    u64 = (_hash31(base) << 32) | _hash31(norm)
    return u64 if u64 < (1 << 63) else u64 - (1 << 64)


def clean_kpm_xml(xml_bytes: bytes) -> str:
    txt = xml_bytes.decode("utf-8-sig", errors="replace")
    txt = re.sub(r'"([A-Za-z_][A-Za-z0-9_:-]*=)', r'" \1', txt)
    txt = re.sub(r"'([A-Za-z_][A-Za-z0-9_:-]*=)", r"' \1", txt)
    txt = re.sub(
        r'\s+[A-Za-z0-9_:-]+="[^"]*(?:KHÁM PHÁ MOBILE|KHÔNG CHO PHÉP BẤT KỲ AI|APP NOX MOD)[^"]*"',
        "",
        txt,
    )

    def esc_attr(m: re.Match) -> str:
        v = m.group(1)
        v = re.sub(r"&(?!(?:amp|lt|gt|quot|apos|#\d+|#x[0-9a-fA-F]+);)", "&amp;", v)
        v = v.replace("<", "&lt;").replace(">", "&gt;")
        return f'"{v}"'

    return re.sub(r'"([^"]*)"', esc_attr, txt)


def _normalized_checkskin_sig(tr: ET.Element) -> Tuple[Any, ...]:
    """Canonical signature of a CheckSkinIdTick / CheckSkinIdVirtualTick track."""
    et = tr.attrib.get("eventType", "")
    ft = tr.attrib.get("SkinAvatarFilterType", "")
    sl = tuple(sorted(el.attrib.get("id", "") for el in tr.findall("SkinOrAvatarList")))
    ev = tr.find("Event")
    sids: List[str] = []
    b_eq = "true"
    u_neg = "false"
    if ev is not None:
        for ch in ev:
            nm = ch.attrib.get("name", "")
            val = ch.attrib.get("value", "")
            if nm == "skinId" and val:
                sids.append(val)
            elif ch.tag == "Array" and nm == "skinIdArray":
                for sub in ch:
                    sv = sub.attrib.get("value", "")
                    if sv:
                        sids.append(sv)
            elif nm == "bEqual":
                b_eq = val.lower()
            elif nm == "useNegateValue":
                u_neg = val.lower()
    return (et, ft, sl, tuple(sorted(sids)), b_eq, u_neg)


def extract_strict_logic_sig(xml_bytes: bytes, lock_skin_gates: bool = False) -> Tuple[Any, ...]:
    txt = clean_kpm_xml(xml_bytes)
    root = ET.fromstring(txt)
    action = root.find("Action")
    if action is None:
        return ("NO_ACTION", ())
    meta = (
        action.attrib.get("length", ""),
        action.attrib.get("fps", ""),
        action.attrib.get("loop", ""),
    )
    tracks = list(action.findall("Track"))
    track_ev_types = [t.attrib.get("eventType", "") for t in tracks]
    pure_vis = classify_pure_visual_tracks(tracks) if lock_skin_gates else set()
    logic = []
    for ti, tr in enumerate(tracks):
        et = tr.attrib.get("eventType", "")
        if tr.attrib.get("enabled", "true").lower() == "false":
            continue
        if lock_skin_gates:
            if ti in pure_vis:
                continue
        else:
            if et in PURE_PRESENTATION_EVENTS:
                continue
            if et == "StopTrack":
                # Stopping a pure-presentation track (e.g. cloned TriggerParticle / MoveBeamDuration)
                # never affects deterministic lockstep gameplay!
                ev0 = tr.find("Event")
                t_obj = ev0.find("TrackObject") if ev0 is not None else None
                tid_s = t_obj.attrib.get("id", "") if t_obj is not None else ""
                if tid_s.isdigit():
                    tidx = int(tid_s)
                    if 0 <= tidx < len(track_ev_types) and track_ev_types[tidx] in PURE_PRESENTATION_EVENTS:
                        continue
        evs = []
        for ev in tr.findall("Event"):
            t = ev.attrib.get("time", "")
            ln = ev.attrib.get("length", "")
            params = []
            for ch in ev:
                nm = ch.attrib.get("name", "")
                val = ch.attrib.get("value", "")
                if et == "StopTracks" and ch.tag == "Array" and nm == "trackIds":
                    # When `lock_skin_gates=True`, a surviving StopTracks is a GAMEPLAY (`LAGE.StopTracks`)
                    # track — lock ALL of its trackIds strictly so NO visual clone ID can ever be injected!
                    kept_ids = []
                    for sub in ch:
                        sid_s = sub.attrib.get("id", "")
                        if not lock_skin_gates and sid_s.isdigit():
                            sidx = int(sid_s)
                            if 0 <= sidx < len(track_ev_types) and track_ev_types[sidx] in PURE_PRESENTATION_EVENTS:
                                continue
                        kept_ids.append(sid_s)
                    params.append((ch.tag, nm, ",".join(kept_ids)))
                    continue
                if any(
                    k in nm.lower()
                    for k in (
                        "skin",
                        "effect",
                        "sound",
                        "anim",
                        "prefab",
                        "particle",
                        "camera",
                        "resourcename",
                        "eventname",
                        "clipname",
                        "bindpoint",
                    )
                ):
                    continue
                params.append((ch.tag, nm, val))
            evs.append((t, ln, tuple(sorted(params))))
        if lock_skin_gates:
            # Lock exact skin filter & any CheckSkinId* condition gating this gameplay track!
            ft = tr.attrib.get("SkinAvatarFilterType", "")
            sl = tuple(sorted(el.attrib.get("id", "") for el in tr.findall("SkinOrAvatarList")))
            cond_skin_gates = []
            for c in tr.findall("Condition"):
                cid_s = c.attrib.get("id", "")
                if cid_s.isdigit():
                    cidx = int(cid_s)
                    if 0 <= cidx < len(tracks) and track_ev_types[cidx] in ("CheckSkinIdTick", "CheckSkinIdVirtualTick"):
                        cond_skin_gates.append((c.attrib.get("status", "true"), _normalized_checkskin_sig(tracks[cidx])))
            # Also lock the CheckSkinId* track itself if it survived pure_vis filtering (means it gates gameplay!)
            self_chk = _normalized_checkskin_sig(tr) if et in ("CheckSkinIdTick", "CheckSkinIdVirtualTick") else ()
            logic.append((et, ft, sl, self_chk, tuple(sorted(cond_skin_gates)), tuple(evs)))
        else:
            logic.append((et, tuple(evs)))
    return (meta, tuple(sorted(logic)))


def _all_hero_ids_from_mses(db_base: str, raw_bytes: bytes) -> Set[int]:
    dec, _ = zstd_codec.decompress_aov_bytes(raw_bytes)
    if len(dec) < 140 or dec[:4] != mses_databin.MSES_MAGIC:
        return set()
    tbl = mses_databin.parse_mses(dec)
    hids: Set[int] = set()
    for r in tbl["recs"]:
        hid, _ = mses_databin.extract_record_ids(db_base, r)
        if hid is not None:
            hids.add(hid)
    return hids


def sanitize_mod_packs_against_desync(
    goc_dir: Path,
    gm_packs: List[Dict[str, Any]],
    mod_packs: List[Dict[str, Any]],
    read_pack_bytes_fn: Callable[[str], Optional[bytes]],
    selected_hero_ids: Optional[Set[int]] = None,
    row_merge_databins: bool = True,
) -> Dict[str, Any]:
    """
    Audit a list of KPM mod packs against clean `res goc` and prevent ALL desync ("trận ảo") causes:
      1. Drops `hero.bytes` & `rescharactercomponent.bytes` KPM overrides (always keep clean `res goc`).
      2. If `row_merge_databins=True` and Zstd dict is available, row-merges the 7 skin/sound MSES
         Databins onto clean `res goc` (preserving all newest heroes/skins) and drops their KPM ZIPs.
      3. Compares every Action XML override (`CommonActions` + `Actor_*_Actions`) against clean
         `res goc` and drops any XML whose strict gameplay logic differs from `res goc`.
      4. Compares every `ActorInfo` override against clean `res goc` and drops any whose gameplay
         fields (collision, speed, AI, deadAgePath) differ from `res goc`.

    Returns:
      {
        "dropped_pack_paths": set[str],
        "merged_databin_raw": dict[rel_path, compressed_bytes],
        "stats": {
            "blocked_gameplay_databins": list[str],
            "row_merged_databins": list[str],
            "checked_action_xmls": int,
            "dropped_desync_xmls": int,
            "dropped_desync_actorinfos": int,
            "dropped_xml_samples": list[str],
        }
      }
    """
    dropped_paths: Set[str] = set()
    merged_databin_raw: Dict[str, bytes] = {}
    stats: Dict[str, Any] = {
        "blocked_gameplay_databins": [],
        "row_merged_databins": [],
        "checked_action_xmls": 0,
        "dropped_desync_xmls": 0,
        "dropped_desync_actorinfos": 0,
        "dropped_xml_samples": [],
    }

    if not zstd_codec.is_available():
        return {"dropped_pack_paths": dropped_paths, "merged_databin_raw": merged_databin_raw, "stats": stats}

    # Build HashCode -> clean GOC container maps
    db_hashes: Set[int] = set()
    action_hash_to_pkg: Dict[int, str] = {}
    info_hash_to_pkg: Dict[int, str] = {}

    for p in gm_packs:
        pl = p["path"]
        if pl == "Databin/Client/":
            db_hashes = {h for h, _ in p["items"]}
        elif pl.startswith("Ages/Prefab_Characters/Prefab_Hero/") and pl.endswith(".pkg.bytes"):
            for h, _ in p["items"]:
                action_hash_to_pkg[h] = pl
        elif pl.startswith("Prefab_Characters/Actor_") and pl.endswith("_Infos.pkg.bytes"):
            for h, _ in p["items"]:
                info_hash_to_pkg[h] = pl

    open_zips: Dict[str, zipfile.ZipFile] = {}
    zip_entries_by_base: Dict[str, Dict[str, str]] = {}

    def get_goc_zip(rel: str) -> Tuple[Optional[zipfile.ZipFile], Dict[str, str]]:
        if rel not in open_zips:
            fp = goc_dir / rel
            if not fp.is_file():
                open_zips[rel] = None  # type: ignore
                zip_entries_by_base[rel] = {}
            else:
                zf = zipfile.ZipFile(fp, "r")
                open_zips[rel] = zf
                zip_entries_by_base[rel] = {Path(n).name.lower(): n for n in zf.namelist()}
        return open_zips[rel], zip_entries_by_base[rel]

    try:
        for p in mod_packs:
            kp = p["path"]
            items = p.get("items", [])
            if not items:
                continue
            p_hashes = {h for h, _ in items}

            # 1 & 2. Databin packs: block gameplay tables, row-merge skin/sound MSES tables onto clean res goc
            if p_hashes & db_hashes:
                raw_kpm = read_pack_bytes_fn(kp)
                if raw_kpm and raw_kpm[:4] == b"PK\x03\x04":
                    try:
                        with zipfile.ZipFile(io.BytesIO(raw_kpm), "r") as mz:
                            inf = mz.infolist()[0]
                            bname = Path(inf.filename).name.lower()
                            if bname in BLOCKED_GAMEPLAY_DATABINS:
                                dropped_paths.add(kp)
                                stats["blocked_gameplay_databins"].append(bname)
                                continue
                            if row_merge_databins and bname in SKIN_SOUND_MERGE_DATABINS:
                                rel_db = SKIN_SOUND_MERGE_DATABINS[bname]
                                gp_file = goc_dir / rel_db
                                if gp_file.is_file():
                                    with mz.open(inf) as f:
                                        f._expected_crc = None
                                        mod_db_raw = f.read()
                                    if selected_hero_ids is not None:
                                        hmap = {hid: "mod" for hid in selected_hero_ids}
                                    else:
                                        all_hids = _all_hero_ids_from_mses(bname, mod_db_raw)
                                        hmap = {hid: "mod" for hid in all_hids}
                                    merged_b = mses_databin.merge_mses_by_hero_sources(
                                        gp_file.read_bytes(), bname, hmap, {"mod": mod_db_raw}
                                    )
                                    if merged_b is not None:
                                        merged_databin_raw[rel_db] = merged_b
                                        dropped_paths.add(kp)
                                        stats["row_merged_databins"].append(bname)
                                        continue
                    except Exception:
                        pass
                continue

            # 3. Action XML packs (CommonActions + Actor_*_Actions): strict gameplay logic check!
            act_pkg = next((action_hash_to_pkg[h] for h, _ in items if h in action_hash_to_pkg), None)
            if act_pkg:
                raw_kpm = read_pack_bytes_fn(kp)
                if raw_kpm and raw_kpm[:4] == b"PK\x03\x04":
                    try:
                        with zipfile.ZipFile(io.BytesIO(raw_kpm), "r") as mz:
                            inf = mz.infolist()[0]
                            kpm_base = Path(inf.filename).name.lower()
                            if kpm_base.endswith(".xml"):
                                gz, g_map = get_goc_zip(act_pkg)
                                g_entry = g_map.get(kpm_base)
                                if gz is not None and g_entry:
                                    with mz.open(inf) as f:
                                        f._expected_crc = None
                                        m_dec, _ = zstd_codec.decompress_aov_bytes(f.read())
                                    g_dec, _ = zstd_codec.decompress_aov_bytes(gz.read(g_entry))
                                    stats["checked_action_xmls"] += 1
                                    sg = extract_strict_logic_sig(g_dec)
                                    sm = extract_strict_logic_sig(m_dec)
                                    if sg != sm:
                                        dropped_paths.add(kp)
                                        stats["dropped_desync_xmls"] += 1
                                        if len(stats["dropped_xml_samples"]) < 15:
                                            stats["dropped_xml_samples"].append(g_entry)
                    except Exception:
                        pass
                continue

            # 4. ActorInfo packs: guard gameplay-critical fields (collision, speed, AI, deadAgePath)
            info_pkg = next((info_hash_to_pkg[h] for h, _ in items if h in info_hash_to_pkg), None)
            if info_pkg:
                raw_kpm = read_pack_bytes_fn(kp)
                if raw_kpm and raw_kpm[:4] == b"PK\x03\x04":
                    try:
                        with zipfile.ZipFile(io.BytesIO(raw_kpm), "r") as mz:
                            inf = mz.infolist()[0]
                            kpm_base = Path(inf.filename).name.lower()
                            gz, g_map = get_goc_zip(info_pkg)
                            g_entry = g_map.get(kpm_base)
                            if gz is not None and g_entry:
                                with mz.open(inf) as f:
                                    f._expected_crc = None
                                    m_dec, _ = zstd_codec.decompress_aov_bytes(f.read())
                                g_dec, _ = zstd_codec.decompress_aov_bytes(gz.read(g_entry))
                                tg, _ = mses_databin.parse_bdom(g_dec)
                                tm, _ = mses_databin.parse_bdom(m_dec)
                                g_gp = {
                                    c["name"]: mses_databin.dump_bdom(c)
                                    for c in tg["children"]
                                    if c["name"] in GAMEPLAY_ACTORINFO_FIELDS
                                }
                                m_gp = {
                                    c["name"]: mses_databin.dump_bdom(c)
                                    for c in tm["children"]
                                    if c["name"] in GAMEPLAY_ACTORINFO_FIELDS
                                }
                                if g_gp != m_gp:
                                    dropped_paths.add(kp)
                                    stats["dropped_desync_actorinfos"] += 1
                    except Exception:
                        pass
    finally:
        for zf in open_zips.values():
            if zf is not None:
                try:
                    zf.close()
                except Exception:
                    pass

    stats["blocked_gameplay_databins"] = sorted(set(stats["blocked_gameplay_databins"]))
    stats["row_merged_databins"] = sorted(set(stats["row_merged_databins"]))
    return {
        "dropped_pack_paths": dropped_paths,
        "merged_databin_raw": merged_databin_raw,
        "stats": stats,
    }
