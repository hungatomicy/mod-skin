"""
AoV MSES Databin & BinaryDOM Parser / Serializer / Row-Level Merger.
Pure Python stdlib + zstd_codec (zero external dependencies).

Supports:
  1. Universal MSES Databin table round-trip (`heroSkin.bytes`, `HeroSound.bytes`,
     `BattleBank.bytes`, `LobbyBank.bytes`, `LobbySound.bytes`, `ChatSound.bytes`,
     `ResSkinMotionBaseCfg.bytes`, `hero.bytes`, etc.).
  2. Multi-author row-level MSES merging: takes clean `res goc` Databins and patches ONLY
     each selected hero's modified rows from THAT hero's source mod, eliminating cross-author
     Databin conflicts while preserving all newest game-version skins!
  3. Direct `res goc` skin-pair swapping on `heroSkin.bytes` and all 5 Sound/Bank Databins.
  4. 100% byte-exact `BinaryDOM` (`ActorInfo` / `AssetRef`) tree parser & serializer.
"""

from __future__ import annotations

import struct
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

import zstd_codec

MSES_MAGIC = b"MSES"

# Core skin/sound-keyed Databins safe for per-hero row-level merging across multiple authors
# (hero.bytes is intentionally EXCLUDED so combat stats & hero roster always stay 100% clean res goc!)
MERGEABLE_DATABIN_RELPATHS = {
    "heroskin.bytes": "Databin/Client/Actor/heroSkin.bytes",
    "resskinmotionbasecfg.bytes": "Databin/Client/Motion/ResSkinMotionBaseCfg.bytes",
    "resskinexclusivebattleeffectcfg.bytes": "Databin/Client/Huanhua/ResSkinExclusiveBattleEffectCfg.bytes",
    "battlebank.bytes": "Databin/Client/Sound/BattleBank.bytes",
    "lobbybank.bytes": "Databin/Client/Sound/LobbyBank.bytes",
    "herosound.bytes": "Databin/Client/Sound/HeroSound.bytes",
    "lobbysound.bytes": "Databin/Client/Sound/LobbySound.bytes",
    "chatsound.bytes": "Databin/Client/Sound/ChatSound.bytes",
}


# =====================================================================
# 1. Universal MSES Table Parser & Serializer
# =====================================================================

def parse_mses(dec: bytes) -> Dict[str, Any]:
    if len(dec) < 140 or dec[:4] != MSES_MAGIC:
        raise ValueError(f"Không phải bảng MSES hợp lệ (head={dec[:8].hex()})")
    ver, max_rec, count = struct.unpack_from("<3I", dec, 4)
    hdr_sz = struct.unpack_from("<I", dec, 132)[0]
    if hdr_sz < 136 or hdr_sz > len(dec):
        raise ValueError(f"Kích thước header MSES không hợp lệ: {hdr_sz}")
    hdr = dec[:hdr_sz]
    off = hdr_sz
    recs: List[bytes] = []
    for _ in range(count):
        if off + 4 > len(dec):
            raise ValueError("MSES bị cắt cụt giữa chừng.")
        rlen = struct.unpack_from("<I", dec, off)[0]
        off += 4
        recs.append(dec[off : off + rlen])
        off += rlen
    if off != len(dec):
        raise ValueError(f"MSES còn dư {len(dec) - off} byte cuối.")
    return {
        "ver": ver,
        "max_rec": max_rec,
        "count": count,
        "hdr_sz": hdr_sz,
        "hdr": hdr,
        "recs": recs,
    }


def serialize_mses(tbl: Dict[str, Any]) -> bytes:
    recs: List[bytes] = tbl["recs"]
    hdr = bytearray(tbl["hdr"])
    max_rec = max((len(r) for r in recs), default=tbl.get("max_rec", 0))
    struct.pack_into("<II", hdr, 8, max(max_rec, tbl.get("max_rec", 0)), len(recs))
    out = bytearray(hdr)
    for r in recs:
        out.extend(struct.pack("<I", len(r)))
        out.extend(r)
    return bytes(out)


def _read_len_str(buf: bytes, off: int) -> Tuple[bytes, int]:
    ln = struct.unpack_from("<I", buf, off)[0]
    return buf[off + 4 : off + 4 + ln], off + 4 + ln


# =====================================================================
# 2. Per-Table Hero & Skin ID Extraction
# =====================================================================

def extract_record_ids(db_base: str, rec: bytes) -> Tuple[Optional[int], Optional[int]]:
    """
    Return `(hero_id, skin_id)` for a record in a known AoV MSES table.
    `skin_id` is None for hero-only tables (like `hero.bytes`).
    """
    b = db_base.lower()
    if len(rec) < 8:
        return None, None

    if b == "heroskin.bytes":
        sid, hid = struct.unpack_from("<2I", rec, 0)
        return hid, sid

    if b == "hero.bytes":
        hid = struct.unpack_from("<I", rec, 0)[0]
        return hid, None

    if b in ("battlebank.bytes", "lobbybank.bytes"):
        if len(rec) >= 13:
            sid = struct.unpack_from("<I", rec, 9)[0]
            if 10000 <= sid <= 99999:
                return sid // 100, sid
        return None, None

    if b in ("herosound.bytes", "lobbysound.bytes", "chatsound.bytes"):
        try:
            _, off = _read_len_str(rec, 4)
            if off + 4 <= len(rec):
                sid = struct.unpack_from("<I", rec, off)[0]
                if 10000 <= sid <= 99999:
                    return sid // 100, sid
                if 100 <= sid <= 999:
                    return sid, None
        except Exception:
            pass
        return None, None

    if b == "resskinmotionbasecfg.bytes":
        hid = struct.unpack_from("<I", rec, 4)[0]
        rid = struct.unpack_from("<I", rec, 0)[0]
        sid = rid // 100 if 1000000 <= rid <= 9999999 else None
        if 100 <= hid <= 999:
            return hid, sid
        return None, None

    if b == "resskinexclusivebattleeffectcfg.bytes":
        sid = struct.unpack_from("<I", rec, 0)[0]
        if 10000 <= sid <= 99999:
            return sid // 100, sid
        return None, None

    return None, None


# =====================================================================
# 3. Multi-Author Row-Level MSES Merge (for Tab 3 Skin Library)
# =====================================================================

def merge_mses_by_hero_sources(
    goc_raw_bytes: bytes,
    db_base: str,
    hero_to_source_id: Dict[int, str],
    source_id_to_raw_bytes: Dict[str, bytes],
) -> Optional[bytes]:
    """
    Start from clean `res goc` MSES Databin (`goc_raw_bytes`), and for each `hero_id` in
    `hero_to_source_id`, splice in that hero's records from its own `source_id`'s Databin!
    Preserves ALL untouched heroes & newest game skins from `res goc`.
    Returns recompressed AoV bytes (`22 4A 00 EF ...`) or None if file is not MSES or unchanged.
    """
    b = db_base.lower()
    if b not in MERGEABLE_DATABIN_RELPATHS:
        return None

    dec_g, meta_g = zstd_codec.decompress_aov_bytes(goc_raw_bytes)
    if len(dec_g) < 140 or dec_g[:4] != MSES_MAGIC:
        return None
    tbl_g = parse_mses(dec_g)

    # Parse each referenced source Databin once
    src_tables: Dict[str, Dict[int, List[bytes]]] = {}
    needed_sids = {sid for sid in hero_to_source_id.values() if sid in source_id_to_raw_bytes}
    if not needed_sids:
        return None

    for sid in needed_sids:
        try:
            dec_s, _ = zstd_codec.decompress_aov_bytes(source_id_to_raw_bytes[sid])
            if len(dec_s) < 140 or dec_s[:4] != MSES_MAGIC:
                continue
            tbl_s = parse_mses(dec_s)
        except Exception:
            continue
        by_hero: Dict[int, List[bytes]] = {}
        for r in tbl_s["recs"]:
            hid, _ = extract_record_ids(b, r)
            if hid is not None:
                by_hero.setdefault(hid, []).append(r)
        src_tables[sid] = by_hero

    if not src_tables:
        return None

    # For unique-keyed tables (`heroskin.bytes`, `hero.bytes`, `resskinmotionbasecfg.bytes`):
    # Replace matching primary IDs of each selected hero while preserving any NEWER skins in res goc!
    if b in ("heroskin.bytes", "hero.bytes", "resskinmotionbasecfg.bytes", "resskinexclusivebattleeffectcfg.bytes"):
        # Build (hero_id, primary_id) -> modded record from that hero's chosen source
        override_by_pid: Dict[int, bytes] = {}
        for hid, sid in hero_to_source_id.items():
            hrecs = src_tables.get(sid, {}).get(hid, [])
            for r in hrecs:
                pid = struct.unpack_from("<I", r, 0)[0]
                override_by_pid[pid] = r

        new_recs: List[bytes] = []
        changed = False
        for r in tbl_g["recs"]:
            pid = struct.unpack_from("<I", r, 0)[0]
            if pid in override_by_pid and override_by_pid[pid] != r:
                new_recs.append(override_by_pid[pid])
                changed = True
            else:
                new_recs.append(r)
        if not changed:
            return None
        tbl_g["recs"] = new_recs
    else:
        # Multi-row tables (BattleBank, LobbyBank, HeroSound, LobbySound, ChatSound):
        # For each selected hero whose source has rows for it, replace that hero's rows cleanly
        # while keeping any newer skin rows in res goc that didn't exist in the older source!
        heroes_to_patch: Dict[int, List[bytes]] = {}
        for hid, sid in hero_to_source_id.items():
            hrecs = src_tables.get(sid, {}).get(hid)
            if hrecs:
                heroes_to_patch[hid] = hrecs

        if not heroes_to_patch:
            return None

        # Collect existing goc rows per hero to preserve brand-new skins absent in older mod
        goc_by_hero: Dict[int, List[bytes]] = {}
        for r in tbl_g["recs"]:
            hid, _ = extract_record_ids(b, r)
            if hid is not None:
                goc_by_hero.setdefault(hid, []).append(r)

        new_recs = []
        emitted_heroes: Set[int] = set()
        changed = False
        for r in tbl_g["recs"]:
            hid, _ = extract_record_ids(b, r)
            if hid in heroes_to_patch:
                if hid not in emitted_heroes:
                    emitted_heroes.add(hid)
                    mod_rows = heroes_to_patch[hid]
                    if mod_rows != goc_by_hero.get(hid, []):
                        changed = True
                    # Keep any skin rows from res goc whose skin_id is strictly newer than max skin_id in mod
                    mod_sids = {extract_record_ids(b, x)[1] for x in mod_rows}
                    mod_sids.discard(None)
                    max_mod_sid = max(mod_sids) if mod_sids else 0
                    extra_new = [
                        gr for gr in goc_by_hero.get(hid, [])
                        if (extract_record_ids(b, gr)[1] or 0) > max_mod_sid
                    ]
                    new_recs.extend(mod_rows)
                    new_recs.extend(extra_new)
            else:
                new_recs.append(r)
        # Append patched heroes that had 0 rows in res goc
        for hid, mod_rows in sorted(heroes_to_patch.items()):
            if hid not in emitted_heroes:
                new_recs.extend(mod_rows)
                changed = True
        if not changed:
            return None
        tbl_g["recs"] = new_recs

    merged_plain = serialize_mses(tbl_g)
    hdr_magic = bytes.fromhex(meta_g["header_magic"]) if meta_g.get("compressed") and meta_g.get("header_magic") else b"\x22\x4a\x00\xef"
    return zstd_codec.compress_aov_bytes(merged_plain, header_magic=hdr_magic, use_dict=bool(meta_g.get("used_dict", True)))


# =====================================================================
# 4. Direct `res goc` Skin-Pair Swapping on MSES Databins
# =====================================================================

def _split_heroskin_prefix(rec: bytes) -> Tuple[bytes, bytes]:
    """
    Split a `ResHeroSkin` record into `(identity_prefix, presentation_tail)`:
      identity_prefix = dwID (u32) + dwHeroID (u32) + szHeroName (len_str)
                      + dwSkinID (u32) + szSkinName (len_str) + szSkinPicID (len_str)
      presentation_tail = everything after szSkinPicID (~900 bytes: prefab, lobby, icon, motion, tags)
    Verified 100% byte-exact on Toro 10500->10506, Ryoma 16300->16307, Violet 11100->11122.
    """
    o = 8  # past dwID, dwHeroID
    _, o = _read_len_str(rec, o)  # szHeroName
    o += 4  # dwSkinID (slot index)
    _, o = _read_len_str(rec, o)  # szSkinName
    _, o = _read_len_str(rec, o)  # szSkinPicID
    return rec[:o], rec[o:]


def swap_heroskin_pairs(goc_raw_bytes: bytes, pair_map: Dict[int, int]) -> Tuple[bytes, int]:
    """
    Apply `{target_skin_id: donor_skin_id}` pairs directly on clean `res goc` `heroSkin.bytes`.
    Returns `(new_compressed_bytes, swapped_count)`.
    """
    dec, meta = zstd_codec.decompress_aov_bytes(goc_raw_bytes)
    tbl = parse_mses(dec)
    by_sid = {struct.unpack_from("<I", r, 0)[0]: r for r in tbl["recs"]}

    swapped = 0
    new_recs: List[bytes] = []
    for r in tbl["recs"]:
        sid = struct.unpack_from("<I", r, 0)[0]
        did = pair_map.get(sid)
        if did is not None and did != sid and did in by_sid:
            tgt_prefix, _ = _split_heroskin_prefix(r)
            _, donor_tail = _split_heroskin_prefix(by_sid[did])
            new_recs.append(tgt_prefix + donor_tail)
            swapped += 1
        else:
            new_recs.append(r)

    tbl["recs"] = new_recs
    plain = serialize_mses(tbl)
    hdr_magic = bytes.fromhex(meta["header_magic"]) if meta.get("compressed") and meta.get("header_magic") else b"\x22\x4a\x00\xef"
    return zstd_codec.compress_aov_bytes(plain, header_magic=hdr_magic, use_dict=bool(meta.get("used_dict", True))), swapped


def swap_sound_or_bank_pairs(goc_raw_bytes: bytes, db_base: str, pair_map: Dict[int, int]) -> Tuple[bytes, int]:
    """
    Apply `{target_skin_id: donor_skin_id}` pairs directly on `BattleBank`, `LobbyBank`,
    `HeroSound`, `LobbySound`, or `ChatSound` MSES Databins.
    Removes old rows of `target_skin_id`, clones rows of `donor_skin_id`, and retargets `dwSkinID`.
    """
    b = db_base.lower()
    dec, meta = zstd_codec.decompress_aov_bytes(goc_raw_bytes)
    tbl = parse_mses(dec)

    # Index donor rows before modifying
    donor_rows: Dict[int, List[bytes]] = {}
    donor_set = set(pair_map.values())
    for r in tbl["recs"]:
        _, sid = extract_record_ids(b, r)
        if sid in donor_set:
            donor_rows.setdefault(sid, []).append(r)

    def retarget_row(rec: bytes, new_sid: int) -> bytes:
        buf = bytearray(rec)
        if b in ("battlebank.bytes", "lobbybank.bytes"):
            struct.pack_into("<I", buf, 9, new_sid)
        else:
            _, off = _read_len_str(rec, 4)
            struct.pack_into("<I", buf, off, new_sid)
        return bytes(buf)

    # Keep all non-target rows (plus target rows if donor had no custom sound rows!)
    targets_with_donor_sound = {tid for tid, did in pair_map.items() if did in donor_rows and tid != did}
    new_recs: List[bytes] = []
    for r in tbl["recs"]:
        _, sid = extract_record_ids(b, r)
        if sid in targets_with_donor_sound:
            continue
        new_recs.append(r)

    added = 0
    for tid in sorted(targets_with_donor_sound):
        did = pair_map[tid]
        for dr in donor_rows[did]:
            new_recs.append(retarget_row(dr, tid))
            added += 1

    if added == 0:
        return goc_raw_bytes, 0

    tbl["recs"] = new_recs
    plain = serialize_mses(tbl)
    hdr_magic = bytes.fromhex(meta["header_magic"]) if meta.get("compressed") and meta.get("header_magic") else b"\x22\x4a\x00\xef"
    return zstd_codec.compress_aov_bytes(plain, header_magic=hdr_magic, use_dict=bool(meta.get("used_dict", True))), added


def swap_exclusive_battle_effect_pairs(goc_raw_bytes: bytes, pair_map: Dict[int, int]) -> Tuple[bytes, int]:
    """
    Apply `{target_skin_id: donor_skin_id}` pairs on `ResSkinExclusiveBattleEffectCfg.bytes`.
    Provides exclusive movement/sprint/recall/battle effects (e.g. Murad Zenitsu 13112 `Spring`,
    Hayate Dimension Breaker 13215 `EF_13215_Makeboluo_sprint_loop`, Nakroth 15013/15015/15016).
    Record key at offset 0..3 (<I) is exact `skin_id`.
    """
    dec, meta = zstd_codec.decompress_aov_bytes(goc_raw_bytes)
    tbl = parse_mses(dec)

    donor_by_sid: Dict[int, bytes] = {}
    donor_set = set(pair_map.values())
    for r in tbl["recs"]:
        if len(r) < 4:
            continue
        sid = struct.unpack_from("<I", r, 0)[0]
        if sid in donor_set:
            donor_by_sid[sid] = r

    targets_with_donor = {tid for tid, did in pair_map.items() if did in donor_by_sid and tid != did}
    if not targets_with_donor:
        return goc_raw_bytes, 0

    new_recs: List[bytes] = []
    for r in tbl["recs"]:
        if len(r) >= 4 and struct.unpack_from("<I", r, 0)[0] in targets_with_donor:
            continue
        new_recs.append(r)

    added = 0
    for tid in sorted(targets_with_donor):
        did = pair_map[tid]
        buf = bytearray(donor_by_sid[did])
        struct.pack_into("<I", buf, 0, tid)
        new_recs.append(bytes(buf))
        added += 1

    tbl["recs"] = new_recs
    plain = serialize_mses(tbl)
    hdr_magic = bytes.fromhex(meta["header_magic"]) if meta.get("compressed") and meta.get("header_magic") else b"\x22\x4a\x00\xef"
    return zstd_codec.compress_aov_bytes(plain, header_magic=hdr_magic, use_dict=bool(meta.get("used_dict", True))), added


def swap_motion_pairs(goc_raw_bytes: bytes, pair_map: Dict[int, int]) -> Tuple[bytes, int]:
    """
    Apply `{target_skin_id: donor_skin_id}` pairs directly on `ResSkinMotionBaseCfg.bytes`.
    Record layout verified on 1.64.1.15:
      offset 0..3 (<I): dwID = skin_id * 100 + motion_slot
      offset 4..7 (<I): dwHeroID
      offset 13..16 (<I): dwSkinID (exact skin_id)
    """
    dec, meta = zstd_codec.decompress_aov_bytes(goc_raw_bytes)
    tbl = parse_mses(dec)

    donor_rows: Dict[int, List[bytes]] = {}
    donor_set = set(pair_map.values())
    for r in tbl["recs"]:
        if len(r) < 17:
            continue
        u0 = struct.unpack_from("<I", r, 0)[0]
        sid = u0 // 100
        if sid in donor_set:
            donor_rows.setdefault(sid, []).append(r)

    targets_with_donor = {tid for tid, did in pair_map.items() if did in donor_rows and tid != did}
    if not targets_with_donor:
        return goc_raw_bytes, 0

    new_recs: List[bytes] = []
    used_pids: Set[int] = set()
    for r in tbl["recs"]:
        u0 = struct.unpack_from("<I", r, 0)[0]
        sid = u0 // 100
        if sid in targets_with_donor:
            continue
        new_recs.append(r)
        used_pids.add(u0)

    added = 0
    for tid in sorted(targets_with_donor):
        did = pair_map[tid]
        for dr in donor_rows[did]:
            buf = bytearray(dr)
            old_u0 = struct.unpack_from("<I", buf, 0)[0]
            new_u0 = tid * 100 + (old_u0 % 100)
            if new_u0 in used_pids:
                continue
            struct.pack_into("<I", buf, 0, new_u0)
            if len(buf) >= 17 and struct.unpack_from("<I", buf, 13)[0] == did:
                struct.pack_into("<I", buf, 13, tid)
            new_recs.append(bytes(buf))
            used_pids.add(new_u0)
            added += 1

    if added == 0:
        return goc_raw_bytes, 0

    tbl["recs"] = new_recs
    plain = serialize_mses(tbl)
    hdr_magic = bytes.fromhex(meta["header_magic"]) if meta.get("compressed") and meta.get("header_magic") else b"\x22\x4a\x00\xef"
    return zstd_codec.compress_aov_bytes(plain, header_magic=hdr_magic, use_dict=bool(meta.get("used_dict", True))), added


def swap_exclusive_battle_effect_pairs(goc_raw_bytes: bytes, pair_map: Dict[int, int]) -> Tuple[bytes, int]:
    """
    Apply `{target_skin_id: donor_skin_id}` pairs on `ResSkinExclusiveBattleEffectCfg.bytes`.
    Provides exclusive movement/sprint/recall/battle effects (e.g. Murad Zenitsu 13112 `Spring`,
    Hayate Dimension Breaker 13215 `EF_13215_Makeboluo_sprint_loop`, Nakroth 15013/15015/15016).
    Record key at offset 0..3 (<I) is exact `skin_id`.
    """
    dec, meta = zstd_codec.decompress_aov_bytes(goc_raw_bytes)
    tbl = parse_mses(dec)

    donor_by_sid: Dict[int, bytes] = {}
    donor_set = set(pair_map.values())
    for r in tbl["recs"]:
        if len(r) < 4:
            continue
        sid = struct.unpack_from("<I", r, 0)[0]
        if sid in donor_set:
            donor_by_sid[sid] = r

    targets_with_donor = {tid for tid, did in pair_map.items() if did in donor_by_sid and tid != did}
    if not targets_with_donor:
        return goc_raw_bytes, 0

    new_recs: List[bytes] = []
    for r in tbl["recs"]:
        if len(r) >= 4 and struct.unpack_from("<I", r, 0)[0] in targets_with_donor:
            continue
        new_recs.append(r)

    added = 0
    for tid in sorted(targets_with_donor):
        did = pair_map[tid]
        buf = bytearray(donor_by_sid[did])
        struct.pack_into("<I", buf, 0, tid)
        new_recs.append(bytes(buf))
        added += 1

    tbl["recs"] = new_recs
    plain = serialize_mses(tbl)
    hdr_magic = bytes.fromhex(meta["header_magic"]) if meta.get("compressed") and meta.get("header_magic") else b"\x22\x4a\x00\xef"
    return zstd_codec.compress_aov_bytes(plain, header_magic=hdr_magic, use_dict=bool(meta.get("used_dict", True))), added


# =====================================================================
# 5. Byte-Exact BinaryDOM Parser & Serializer (ActorInfo & AssetRef)
# =====================================================================

def parse_bdom(buf: bytes, off: int = 0) -> Tuple[Dict[str, Any], int]:
    total = struct.unpack_from("<I", buf, off)[0]
    name_blk = struct.unpack_from("<I", buf, off + 4)[0]
    name = buf[off + 8 : off + 4 + name_blk].decode("utf-8", "replace")
    cur = off + 4 + name_blk

    attrs_blk = struct.unpack_from("<I", buf, cur)[0]
    attrs: List[Tuple[str, bytes]] = []
    if attrs_blk > 4:
        acnt = struct.unpack_from("<I", buf, cur + 4)[0]
        acur = cur + 8
        for _ in range(acnt):
            a_tot = struct.unpack_from("<I", buf, acur)[0]
            a_nblk = struct.unpack_from("<I", buf, acur + 4)[0]
            aname = buf[acur + 8 : acur + 4 + a_nblk].decode("utf-8", "replace")
            aval = buf[acur + 4 + a_nblk : acur + a_tot]
            attrs.append((aname, aval))
            acur += a_tot
    cur += attrs_blk

    val_blk = struct.unpack_from("<I", buf, cur)[0]
    val = buf[cur + 4 : cur + val_blk]
    cur += val_blk

    ch_blk = struct.unpack_from("<I", buf, cur)[0]
    children: List[Dict[str, Any]] = []
    if ch_blk > 4:
        ccnt = struct.unpack_from("<I", buf, cur + 4)[0]
        ccur = cur + 8
        for _ in range(ccnt):
            child, ccur = parse_bdom(buf, ccur)
            children.append(child)
    cur += ch_blk

    if cur != off + total:
        raise ValueError(f"BinaryDOM lệch kích thước node '{name}': {cur} != {off + total}")
    return {"name": name, "attrs": attrs, "val": val, "children": children}, cur


def dump_bdom(node: Dict[str, Any]) -> bytes:
    nb = node["name"].encode("utf-8")
    name_blk = struct.pack("<I", 4 + len(nb)) + nb
    if node["attrs"]:
        ab = bytearray()
        for k, v in node["attrs"]:
            kb = k.encode("utf-8")
            ab.extend(struct.pack("<II", 8 + len(kb) + len(v), 4 + len(kb)))
            ab.extend(kb)
            ab.extend(v)
        attrs_blk = struct.pack("<II", 8 + len(ab), len(node["attrs"])) + ab
    else:
        attrs_blk = struct.pack("<I", 4)
    val_blk = struct.pack("<I", 4 + len(node["val"])) + node["val"]
    if node["children"]:
        cb = bytearray()
        for ch in node["children"]:
            cb.extend(dump_bdom(ch))
        ch_blk = struct.pack("<II", 8 + len(cb), len(node["children"])) + cb
    else:
        ch_blk = struct.pack("<I", 4)
    body = name_blk + attrs_blk + val_blk + ch_blk
    return struct.pack("<I", 4 + len(body)) + body
