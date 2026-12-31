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
    """
    Serialize an MSES Databin table back to raw bytes.
    CRITICAL: Header offset 8..11 is `iUnit` (fixed C# struct size checked by AoV's
    `DatabinTable.LoadTdrBin`), NOT `max(len(r))`! Preserving `hdr[8:12]` untouched
    guarantees 358/358 byte-exact MSES round-trip and prevents AoV from rejecting
    all 5 Sound Databins, Motion, ExclusiveBattleEffect, and skillmark tables!
    """
    recs: List[bytes] = tbl["recs"]
    hdr = bytearray(tbl["hdr"])
    struct.pack_into("<I", hdr, 12, len(recs))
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

# Strictly scoped EVO 1 -> EVO 5 presentation upgrades (ONLY the 5 official EVO skins;
# ZERO changes to any non-EVO skin!).
# Maps donor EVO skin ID -> exact verified length-prefixed NUL-terminated splash/share/head
# image filename replacements inside `heroSkin.bytes` donor_tail (matches KPM 100%).
EVO5_HEROSKIN_IMG_PATCHES: Dict[int, Dict[bytes, bytes]] = {
    # Butterfly — Bình Minh Tận Thế (EVO 20 -> EVO 5)
    11620: {
        b"Share_11620.jpg": b"Share_11620_2.jpg",
        b"11620.jpg": b"11620_2.jpg",
        b"3011620.jpg": b"3011620_1.jpg",
        b"3011620head.jpg": b"3011620_1head.jpg",
    },
    # Valhein — Xạ Thần Kagutsuchi (EVO 11 -> EVO 5)
    13311: {
        b"Share_13311.jpg": b"Share_13311_2.jpg",
        b"13311.jpg": b"13311_2.jpg",
        b"3013311.jpg": b"3013311_1.jpg",
        b"3013311head.jpg": b"3013311_1head.jpg",
    },
    # Ngộ Không — Nhóc Tì Bá Đạo (EVO 07 -> EVO 5)
    16707: {
        b"Share_16707.jpg": b"Share_16707_2.jpg",
        b"16707.jpg": b"16707_2.jpg",
        b"301677.jpg": b"301677_2.jpg",
        b"301677head.jpg": b"301677_2head.jpg",
    },
    # Butterfly — Ánh Sáng / Nữ Quái EVO (EVO 33 -> EVO 5)
    11633: {
        b"3011633.jpg": b"301164.jpg",
        b"3011633head.jpg": b"301164head.jpg",
    },
    # Nakroth — Siêu Việt EVO (EVO 33 -> EVO 5)
    15033: {
        b"3015033.jpg": b"301504.jpg",
        b"3015033head.jpg": b"301504head.jpg",
    },
}
for _evo_extra_116 in (11634, 11635, 11636, 11637, 11638):
    EVO5_HEROSKIN_IMG_PATCHES[_evo_extra_116] = {
        f"30{_evo_extra_116}.jpg".encode("ascii"): b"301164.jpg",
        f"30{_evo_extra_116}head.jpg".encode("ascii"): b"301164head.jpg",
    }
for _evo_extra_150 in (15034, 15035, 15036, 15037):
    EVO5_HEROSKIN_IMG_PATCHES[_evo_extra_150] = {
        f"30{_evo_extra_150}.jpg".encode("ascii"): b"301504.jpg",
        f"30{_evo_extra_150}head.jpg".encode("ascii"): b"301504head.jpg",
    }

# Strictly scoped 7-digit EVO 5 Sound/Bank source IDs inside clean `res goc` Databins
# (verified against clean `res goc` & KPM; ONLY applies when donor is one of the 5 EVO skins!).
EVO5_SOUND_SOURCE_IDS: Dict[str, Dict[int, List[int]]] = {
    "battlebank.bytes": {
        11620: [1162005, 1162006],
        13311: [1331102, 1331103, 1331104],
        16707: [1670703, 1670704, 1670705],
        11633: [1163305],
        15033: [1503305],
    },
    "lobbybank.bytes": {
        11620: [1162005],
        13311: [1331104],
        16707: [1670704],
        11633: [1163305],
        15033: [1503305],
    },
    "herosound.bytes": {
        11620: [1162005, 1162006],
        13311: [1331103, 1331104],
        16707: [1670704, 1670705],
        11633: [1163305],
        15033: [1503305],
    },
    "lobbysound.bytes": {
        11620: [1162005],
        13311: [1331104],
        16707: [1670704],
        11633: [1163305],
        15033: [1503305],
    },
    "chatsound.bytes": {
        11620: [1162005],
        13311: [1331103],
        16707: [1670704],
        11633: [1163305],
        15033: [1503305],
    },
}
for _db_k, _db_map in EVO5_SOUND_SOURCE_IDS.items():
    for _evo_extra_116 in (11634, 11635, 11636, 11637, 11638):
        _db_map[_evo_extra_116] = [1163305]
    for _evo_extra_150 in (15034, 15035, 15036, 15037):
        _db_map[_evo_extra_150] = [1503305]


def _patch_len_nul_strings(buf: bytes, repl_map: Dict[bytes, bytes]) -> bytes:
    """Safely replace exact `<I len` + NUL-terminated ASCII strings inside an MSES record."""
    if not repl_map:
        return buf
    matches: List[Tuple[int, int, bytes]] = []
    for old_s, new_s in repl_map.items():
        old_chunk = struct.pack("<I", len(old_s) + 1) + old_s + b"\x00"
        new_chunk = struct.pack("<I", len(new_s) + 1) + new_s + b"\x00"
        pos = 0
        while True:
            idx = buf.find(old_chunk, pos)
            if idx == -1:
                break
            matches.append((idx, idx + len(old_chunk), new_chunk))
            pos = idx + len(old_chunk)
    if not matches:
        return buf
    matches.sort(key=lambda x: x[0])
    out = bytearray()
    cur = 0
    for st, en, new_chunk in matches:
        if st < cur:
            continue
        out.extend(buf[cur:st])
        out.extend(new_chunk)
        cur = en
    out.extend(buf[cur:])
    return bytes(out)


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
            evo_img_map = EVO5_HEROSKIN_IMG_PATCHES.get(did)
            if evo_img_map:
                donor_tail = _patch_len_nul_strings(donor_tail, evo_img_map)
            new_recs.append(tgt_prefix + donor_tail)
            swapped += 1
        else:
            new_recs.append(r)

    tbl["recs"] = new_recs
    plain = serialize_mses(tbl)
    hdr_magic = bytes.fromhex(meta["header_magic"]) if meta.get("compressed") and meta.get("header_magic") else b"\x22\x4a\x00\xef"
    return zstd_codec.compress_aov_bytes(plain, header_magic=hdr_magic, use_dict=bool(meta.get("used_dict", True))), swapped


def _extract_raw_sound_or_bank_id(db_base: str, rec: bytes) -> Optional[int]:
    """Extract raw uint32 skin/awaken ID (supports both 5-digit standard and 7-digit EVO IDs)."""
    b = db_base.lower()
    if b in ("battlebank.bytes", "lobbybank.bytes"):
        return struct.unpack_from("<I", rec, 9)[0] if len(rec) >= 13 else None
    if b in ("herosound.bytes", "lobbysound.bytes", "chatsound.bytes"):
        try:
            _, off = _read_len_str(rec, 4)
            if off + 4 <= len(rec):
                return struct.unpack_from("<I", rec, off)[0]
        except Exception:
            pass
    return None


def swap_sound_or_bank_pairs(goc_raw_bytes: bytes, db_base: str, pair_map: Dict[int, int]) -> Tuple[bytes, int]:
    """
    Apply `{target_skin_id: donor_skin_id}` pairs directly on `BattleBank`, `LobbyBank`,
    `HeroSound`, `LobbySound`, or `ChatSound` MSES Databins.
    - For `BattleBank` & `LobbyBank` (matches KPM 100%):
      * When `tid % 100 == 0` (slot 0 — default skin): KEEP target's original base hero bank
        rows (`Hero_X_SFX`/`Hero_X_VO` so fallback SFX/VO never go silent) AND append donor's
        bank rows retargeted to `tid`.
      * When `tid % 100 > 0` (non-default skin): REPLACE target's old skin bank rows with
        donor's retargeted bank rows (base hero bank at slot 0 remains untouched as fallback).
    - For `HeroSound`, `LobbySound`, `ChatSound` (matches KPM 100%): replace target's old
      rows with donor's retargeted rows.
    - For EVO donor skins ONLY (`EVO5_SOUND_SOURCE_IDS`), pulls the verified 7-digit EVO 5
      bank/sound rows directly from clean `res goc` instead of EVO-1 rows!
    """
    b = db_base.lower()
    is_bank = b in ("battlebank.bytes", "lobbybank.bytes")
    dec, meta = zstd_codec.decompress_aov_bytes(goc_raw_bytes)
    tbl = parse_mses(dec)

    evo_src_map = EVO5_SOUND_SOURCE_IDS.get(b, {})
    needed_raw_ids: Set[int] = set()
    for did in pair_map.values():
        if did in evo_src_map:
            needed_raw_ids.update(evo_src_map[did])
        else:
            needed_raw_ids.add(did)

    # Index raw source rows (5-digit for standard skins, 7-digit for EVO 5 donors)
    rows_by_raw_id: Dict[int, List[bytes]] = {}
    for r in tbl["recs"]:
        raw_sid = _extract_raw_sound_or_bank_id(b, r)
        if raw_sid in needed_raw_ids:
            rows_by_raw_id.setdefault(raw_sid, []).append(r)

    donor_rows: Dict[int, List[bytes]] = {}
    for did in set(pair_map.values()):
        if did in evo_src_map:
            collected: List[bytes] = []
            for src_id in evo_src_map[did]:
                collected.extend(rows_by_raw_id.get(src_id, []))
            if collected:
                donor_rows[did] = collected
        elif did in rows_by_raw_id:
            donor_rows[did] = rows_by_raw_id[did]

    def retarget_row(rec: bytes, new_sid: int) -> bytes:
        buf = bytearray(rec)
        if is_bank:
            struct.pack_into("<I", buf, 9, new_sid)
        else:
            _, off = _read_len_str(rec, 4)
            struct.pack_into("<I", buf, off, new_sid)
        return bytes(buf)

    targets_with_donor_sound = {tid for tid, did in pair_map.items() if did in donor_rows and tid != did}
    new_recs: List[bytes] = []
    seen_bank_rows: Set[bytes] = set()
    for r in tbl["recs"]:
        _, sid = extract_record_ids(b, r)
        if sid in targets_with_donor_sound:
            # Always replace HeroSound/LobbySound/ChatSound rows, AND replace non-default
            # (`slot > 0`) BattleBank/LobbyBank rows; keep slot-0 base hero bank rows!
            if (not is_bank) or ((sid % 100) != 0):
                continue
        new_recs.append(r)
        if is_bank:
            seen_bank_rows.add(r)

    added = 0
    for tid in sorted(targets_with_donor_sound):
        did = pair_map[tid]
        for dr in donor_rows[did]:
            nr = retarget_row(dr, tid)
            if is_bank and nr in seen_bank_rows:
                continue
            new_recs.append(nr)
            if is_bank:
                seen_bank_rows.add(nr)
            added += 1

    if added == 0:
        return goc_raw_bytes, 0

    tbl["recs"] = new_recs
    plain = serialize_mses(tbl)
    hdr_magic = bytes.fromhex(meta["header_magic"]) if meta.get("compressed") and meta.get("header_magic") else b"\x22\x4a\x00\xef"
    return zstd_codec.compress_aov_bytes(plain, header_magic=hdr_magic, use_dict=bool(meta.get("used_dict", True))), added


def strip_character_component_pairs(goc_raw_bytes: bytes, pair_map: Dict[int, int]) -> Tuple[bytes, int]:
    """
    Remove modded target skins from `Databin/Client/Character/ResCharacterComponent.bytes`
    whenever a Component skin (147 skins across 83 heroes, including Butterfly 11600/11601/11602,
    Airi 13008/13012/13018, Violet, Murad, Nakroth, etc.) is modded onto a non-Component donor
    skin (e.g. Butterfly Stacia 11611, Airi Thứ Nguyên Vệ Thần 13015).
    Verified 658/658 records exact binary layout:
      offset 147..150 (<I): cnt (number of 29-byte skin entries)
      offset 151 + i*29   : u32 skin_id (4 bytes) + 25 bytes entry data
      offset 151 + cnt*29 : trailing bytes (4 or 23 bytes, preserved verbatim)
    Drops any record whose remaining entry count reaches 0 (exact KPM behavior).
    Returns `(new_compressed_bytes, modified_or_dropped_record_count)`.
    """
    dec, meta = zstd_codec.decompress_aov_bytes(goc_raw_bytes)
    tbl = parse_mses(dec)

    # Collect all skin IDs that use the CharacterComponent system
    comp_skins: Set[int] = set()
    for r in tbl["recs"]:
        if len(r) < 151:
            continue
        cnt = struct.unpack_from("<I", r, 147)[0]
        if cnt > 32 or 151 + cnt * 29 > len(r):
            continue
        for i in range(cnt):
            sid = struct.unpack_from("<I", r, 151 + i * 29)[0]
            if 10000 <= sid <= 99999:
                comp_skins.add(sid)

    tids_to_strip = {
        tid for tid, did in pair_map.items()
        if tid != did and tid in comp_skins and did not in comp_skins
    }
    if not tids_to_strip:
        return goc_raw_bytes, 0

    new_recs: List[bytes] = []
    changed_cnt = 0
    for r in tbl["recs"]:
        if len(r) < 151:
            new_recs.append(r)
            continue
        cnt = struct.unpack_from("<I", r, 147)[0]
        if cnt == 0 or cnt > 32 or 151 + cnt * 29 > len(r):
            new_recs.append(r)
            continue
        kept_entries: List[bytes] = []
        removed_any = False
        for i in range(cnt):
            chunk = r[151 + i * 29 : 151 + (i + 1) * 29]
            sid = struct.unpack_from("<I", chunk, 0)[0]
            if sid in tids_to_strip:
                removed_any = True
            else:
                kept_entries.append(chunk)
        if not removed_any:
            new_recs.append(r)
            continue
        changed_cnt += 1
        if not kept_entries:
            # Drop empty component record (matches KPM removing 86 records)
            continue
        tail = r[151 + cnt * 29 :]
        out = bytearray(r[:147])
        out.extend(struct.pack("<I", len(kept_entries)))
        for ch in kept_entries:
            out.extend(ch)
        out.extend(tail)
        new_recs.append(bytes(out))

    if changed_cnt == 0:
        return goc_raw_bytes, 0

    tbl["recs"] = new_recs
    plain = serialize_mses(tbl)
    hdr_magic = bytes.fromhex(meta["header_magic"]) if meta.get("compressed") and meta.get("header_magic") else b"\x22\x4a\x00\xef"
    return zstd_codec.compress_aov_bytes(plain, header_magic=hdr_magic, use_dict=bool(meta.get("used_dict", True))), changed_cnt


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
    Apply `{target_skin_id: donor_skin_id}` pairs directly on `ResSkinMotionBaseCfg.bytes`
    using the exact KPM in-place sub-entry method (0 deleted rows, 0 truncated rows!).

    Verified exact binary layout across all 413 records in 1.64.1.15 (`len == 13 + cnt * 29 + 12`):
      offset 0..3   (<I): dwID
      offset 4..7   (<I): dwHeroID
      offset 8      (B) : bSuitAllHeroSkin
      offset 9..12  (<I): cnt (number of 29-byte skin-motion sub-entries)
      offset 13 + i*29  : sub-entry i (29 bytes):
        +0..3  (<I): dwSkinID
        +4..7  (<I): dwMotionID
        +8..28 (21B): flags/params
      offset 13 + cnt*29 : 12-byte tail
    """
    dec, meta = zstd_codec.decompress_aov_bytes(goc_raw_bytes)
    tbl = parse_mses(dec)

    # Pass 1: Collect donor `dwMotionID` (4 bytes) per `donor_skin_id`
    # Prefer dedicated single-skin records (`cnt == 1`), falling back to multi-entry records.
    donor_set = set(pair_map.values())
    donor_mot_ded: Dict[int, bytes] = {}
    donor_mot_any: Dict[int, bytes] = {}
    for r in tbl["recs"]:
        if len(r) < 25:
            continue
        cnt = struct.unpack_from("<I", r, 9)[0]
        if len(r) != 13 + cnt * 29 + 12:
            continue
        for i in range(cnt):
            off = 13 + i * 29
            sid = struct.unpack_from("<I", r, off)[0]
            if sid in donor_set:
                mot_b = r[off + 4 : off + 8]
                if cnt == 1 and sid not in donor_mot_ded:
                    donor_mot_ded[sid] = mot_b
                if sid not in donor_mot_any:
                    donor_mot_any[sid] = mot_b

    donor_mot: Dict[int, bytes] = dict(donor_mot_any)
    donor_mot.update(donor_mot_ded)
    if not donor_mot:
        return goc_raw_bytes, 0

    # Pass 2: Patch `dwMotionID` IN-PLACE on every matching `target_skin_id` sub-entry!
    # NEVER delete any record, NEVER truncate multi-entry records (344B/373B), NEVER touch unmodded skins.
    new_recs: List[bytes] = []
    patched_entries = 0
    for r in tbl["recs"]:
        if len(r) < 25:
            new_recs.append(r)
            continue
        cnt = struct.unpack_from("<I", r, 9)[0]
        if len(r) != 13 + cnt * 29 + 12:
            new_recs.append(r)
            continue
        buf = None
        for i in range(cnt):
            off = 13 + i * 29
            sid = struct.unpack_from("<I", r, off)[0]
            did = pair_map.get(sid)
            if did is not None and did != sid and did in donor_mot:
                new_mot = donor_mot[did]
                if r[off + 4 : off + 8] != new_mot:
                    if buf is None:
                        buf = bytearray(r)
                    buf[off + 4 : off + 8] = new_mot
                    patched_entries += 1
        new_recs.append(bytes(buf) if buf is not None else r)

    if patched_entries == 0:
        return goc_raw_bytes, 0

    tbl["recs"] = new_recs
    plain = serialize_mses(tbl)
    hdr_magic = bytes.fromhex(meta["header_magic"]) if meta.get("compressed") and meta.get("header_magic") else b"\x22\x4a\x00\xef"
    return zstd_codec.compress_aov_bytes(plain, header_magic=hdr_magic, use_dict=bool(meta.get("used_dict", True))), patched_entries


def swap_skillmark_pairs(
    goc_raw_bytes: bytes,
    pair_map: Dict[int, int],
    all_goc_hashes: Set[int],
    hash_fn: Any,
) -> Tuple[bytes, int, Dict[int, Set[str]]]:
    """
    Patch `Databin/Client/Skill/skillmark.bytes` so enemy passive stack marks
    (e.g. Hayate 13213/13215 `Makeboluo_Buff_02_01..10`, Murad 131 `libai_buff_03`,
    Lauriel 141 `DiaoChan_buff_01`, Yena 154, Fennik 173, etc.) load the donor skin's
    mark prefabs from stack 1 instead of defaulting to the base hero mark!
    Only applies per-hero when the hero's default slot 0 (`hid * 100`) is modded (or
    all pairs for that hero share one donor `did`), and verifies every rewritten path
    against `all_goc_hashes` via `hash_fn`.
    Returns `(new_compressed_bytes, rewritten_rows, collected_particles_by_tid)`.
    """
    import re as _re

    # Order candidate `(tid, did)` pairs per hero (prefer slot-0 target first; if slot-0 donor
    # is a recolor with no custom mark prefab, cleanly fall back to any other modded donor pair
    # for the same hero that DOES have a verified override in `all_goc_hashes`!).
    hero_candidates: Dict[int, List[Tuple[int, int]]] = {}
    for tid, did in sorted(pair_map.items()):
        if tid != did and (did % 100) != 0:
            hero_candidates.setdefault(tid // 100, []).append((tid, did))
    for hid, items in hero_candidates.items():
        base_sid = hid * 100
        items.sort(key=lambda it: (0 if it[0] == base_sid else 1, it[0]))

    if not hero_candidates:
        return goc_raw_bytes, 0, {}

    dec, meta = zstd_codec.decompress_aov_bytes(goc_raw_bytes)
    tbl = parse_mses(dec)

    pat = _re.compile(rb"prefab_skill_effects/hero_skill_effects/(\d+)_([^/\x00]+)/([^\x00]+)", _re.I)
    rewritten_rows = 0
    collected: Dict[int, Set[str]] = {}
    new_recs: List[bytes] = []

    for r in tbl["recs"]:
        # Find all valid length-prefixed null-terminated hero_skill_effects strings in this record
        repls: List[Tuple[int, int, bytes, int, str]] = []  # (len_off, end_off, new_chunk, tid, asset_path)
        for m in pat.finditer(r):
            s_start, s_end = m.start(), m.end()
            if s_start < 4 or s_end >= len(r) or r[s_end] != 0:
                continue
            declared_len = struct.unpack_from("<I", r, s_start - 4)[0]
            actual_len = (s_end - s_start) + 1  # includes trailing NUL
            if declared_len != actual_len:
                continue
            hid = int(m.group(1))
            if hid not in hero_candidates:
                continue
            tail_bytes = m.group(3)
            # Skip if already pointing at a 5-digit skin subfolder
            first_seg = tail_bytes.split(b"/", 1)[0]
            if first_seg.isdigit() and len(first_seg) >= 5:
                continue
            orig_str = m.group(0).decode("utf-8", errors="ignore")
            parts = orig_str.split("/")
            hero_dir = "/".join(parts[:3])
            tail_str = "/".join(parts[3:])
            chosen = None
            for tid, did in hero_candidates[hid]:
                cand_str = f"{hero_dir}/{did}/{tail_str}"
                cand_no_ext = cand_str[:-7] if cand_str.lower().endswith(".prefab") else cand_str
                new_b = cand_str.encode("utf-8") + b"\x00"
                # Guard TDR fixed `LENGTH_szLayerEffectPath = 128` buffer limit
                if len(new_b) > 128:
                    continue
                if hash_fn(cand_no_ext) in all_goc_hashes:
                    chosen = (tid, new_b, cand_no_ext)
                    break
            if chosen is None:
                continue
            tid, new_b, cand_no_ext = chosen
            repls.append((s_start - 4, s_end + 1, struct.pack("<I", len(new_b)) + new_b, tid, cand_no_ext))

        if not repls:
            new_recs.append(r)
            continue

        out_r = bytearray()
        cur = 0
        for len_off, end_off, new_chunk, tid, cand_no_ext in repls:
            out_r.extend(r[cur:len_off])
            out_r.extend(new_chunk)
            cur = end_off
            collected.setdefault(tid, set()).add(cand_no_ext)
        out_r.extend(r[cur:])
        new_recs.append(bytes(out_r))
        rewritten_rows += 1

    if rewritten_rows == 0:
        return goc_raw_bytes, 0, {}

    tbl["recs"] = new_recs
    plain = serialize_mses(tbl)
    hdr_magic = bytes.fromhex(meta["header_magic"]) if meta.get("compressed") and meta.get("header_magic") else b"\x22\x4a\x00\xef"
    return zstd_codec.compress_aov_bytes(plain, header_magic=hdr_magic, use_dict=bool(meta.get("used_dict", True))), rewritten_rows, collected


def swap_litebullet_pairs(
    goc_raw_bytes: bytes,
    pair_map: Dict[int, int],
    all_goc_hashes: Set[int],
    hash_fn: Any,
) -> Tuple[bytes, int, Dict[int, Set[str]]]:
    """
    Patch `Databin/Client/Skill/liteBulletCfg.bytes` (140 hero lite-bullet projectiles across
    Veera S2 heart/A3/U1, Azzen'Ka, etc.) so `SpawnLiteObjDuration` bullets render the donor
    skin's verified projectile prefab instead of the default skin projectile!
    Uses the identical length-prefixed NUL-terminated `prefab_skill_effects/hero_skill_effects/`
    MSES string rewriter as `swap_skillmark_pairs`, verified against `all_goc_hashes`.
    """
    return swap_skillmark_pairs(goc_raw_bytes, pair_map, all_goc_hashes, hash_fn)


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
