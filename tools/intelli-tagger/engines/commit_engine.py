# ======================================================================
# Intelli-Tagger Studio Engine: Relational & Physical Commit (Phase 7)
# Location: Intelli-Tagger Suite\tools\intelli-tagger\engines\commit_engine.py
# Role: PURE Persistence Layer (Write-Only Authority)
# Build 2.3.1: Database schema alignment remediation
# ======================================================================

import json
import sqlite3
import hashlib
from datetime import datetime

from mutagen.id3 import (
    ID3, TIT2, TCON, TBPM, TKEY,
    TXXX, TYER, TORY, TPUB, UFID, COMM,
    ID3NoHeaderError
)

from common import config_handler
from common.mf_events import event, signal   # v2: events, not HTML (see common/mf_events.py)
from year_resolution_engine import SRC_DISCOGS, SRC_DISCOGS_MASTER, SRC_WIKIPEDIA, SRC_AI_WEB
from tools.personnel.edge_normalizer import hash_artist_identity, hash_album_identity

DB_PATH = config_handler.DB_PATH
SIGNATURE = "Metadata by Intelli-Tagger Studio - the music management tool for Serious Collectors."

# Same evidence-collection pattern as tools/personnel/personnel.py's
# MB_CANDIDATE_LOG (added 2026-07-08 at John's request, extended here to
# the original-year waterfall) -- the MB contribution tool itself is
# still deferred, but there's no reason to lose this evidence in the
# meantime, and it lets it be visually spot-checked before that tool
# exists. Only these four source labels represent a NON-MusicBrainz
# source actually winning outright (either MB had nothing, or a
# genuinely different/earlier year overrode MB's own tentative) -- the
# *_CORROBORATED variants mean a second source agreed with MB's existing
# data (nothing to correct), and the MB_* tentative/differing labels are
# MB's own data, just unverified (also nothing to correct).
_YEAR_CANDIDATE_SOURCES = {SRC_DISCOGS, SRC_DISCOGS_MASTER, SRC_WIKIPEDIA, SRC_AI_WEB}
YEAR_CANDIDATE_LOG = config_handler.DATA_DIR / "musicbrainz" / "original_year_correction_candidates.jsonl"


def _log_year_correction_candidate(mf_id, file_path, artist, album, title,
                                    mb_recording_id, current_release_year,
                                    proposed_original_year, orig_year_conf, orig_year_source,
                                    evidence=None):
    """Appends one JSONL entry to YEAR_CANDIDATE_LOG. Never raises -- a
    logging failure must never break a real commit. `evidence` is the
    citation-level detail the resolving tier captured (Discogs release/
    catalog/notes, Wikipedia page/citation text, or AI grounding sources
    -- see year_resolution_engine.py's orig_year_evidence)."""
    entry = {
        "timestamp": datetime.now().isoformat(),
        "mf_id": mf_id, "file_path": file_path,
        "artist": artist, "album": album, "title": title,
        "mb_recording_id": mb_recording_id,
        "current_release_year": current_release_year,
        "proposed_original_year": proposed_original_year,
        "orig_year_conf": orig_year_conf, "orig_year_source": orig_year_source,
        "evidence": evidence,
    }
    try:
        YEAR_CANDIDATE_LOG.parent.mkdir(parents=True, exist_ok=True)
        with open(YEAR_CANDIDATE_LOG, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry) + "\n")
    except Exception as ex:
        print(f"⚠️ Year correction candidate log write failed: {ex}")


# =========================================================
# PUBLIC API
# =========================================================
def execute_commit(
    root_path,
    track_results,
    db_write=True,
    manifest_seeds=None,
    audit_callback=None
):

    if manifest_seeds is None:
        manifest_seeds = {}

    db_requested = db_write
    yield event("step", "Step 4: Writing the tags" + (" and the Intelli-Tagger Studio database" if db_write else ""))


    artist_name = manifest_seeds.get('artist')
    album_title = manifest_seeds.get('album')
    release_year = manifest_seeds.get('release_year', 'Unknown')

    mf_id, mf_artist_id = _generate_mf_hashes(artist_name, album_title)
    now = datetime.now().strftime('%Y-%m-%d %H:%M:%S')

    conn = None
    cursor = None

    if db_write:
        # The same files tagged again under a corrected artist or title get
        # a new album ID. Before saving, move the album's existing record and
        # credits to the new name (John, 2026-11-18). Without this every
        # track failed to save and the credits stayed on the old record.
        try:
            from tools.database_tools.engines import identity_ops
            for line in identity_ops.carry_over_retag(
                    artist_name, album_title,
                    [str(f.resolve()) for f, _ in track_results],
                    mb_album_id=manifest_seeds.get("mb_ids", {}).get("album")):
                yield event("info", line)
        except Exception as e:
            yield event("warning", f"This album's earlier database record couldn't be moved to its new name ({e}). "
                                   "Its credits may still be under the old name; check it in Database Tools")

        try:
            conn = sqlite3.connect(str(DB_PATH))
            cursor = conn.cursor()

            # Only this album's TRACKS are replaced. Its credits (the
            # `edges` table) belong to Album Personnel and are never touched
            # here: the Intelli-Tagger writes no credits, and deleting them
            # on a re-run silently threw away hand-edited and verified
            # credits (found 2026-11-17, John approved the fix).
            cursor.execute("DELETE FROM tracks WHERE mf_id = ?", (mf_id,))

        except Exception as e:
            yield event("error", f"The Intelli-Tagger Studio database couldn't be opened ({e}). Tags are still written to the files, but nothing goes into the database")
            db_write = False

    primary = track_results[0][1] if track_results else {}
    label_val = primary.get('label', 'Unknown')
    personnel_list = primary.get('personnel', [])
    country_val = primary.get('country', 'Unknown')

    # v2: tagged files and database rows are counted separately. 1.x only
    # counted inside the database branch, so a run with database writing
    # switched off reported "0 tracks finalized" after tagging every file.
    tagged_count = 0
    failed_count = 0
    db_ok = db_write

    # Real per-track artist identities encountered this commit, keyed by
    # their own mf_artist_id hash -- distinct from the single album-level
    # mf_artist_id computed above. Populated below and synced into
    # library_artist after the track loop, so a Various Artists compilation
    # gets one node per actual performer instead of collapsing all 18
    # tracks under the album's nominal "Various Artists" filing name (real
    # bug, found live 2026-07-16 via a corrupted mf_artist_id in production).
    track_artist_registry = {}

    # =========================================================
    # TRACK LOOP
    # =========================================================
    for idx, (f_path, data) in enumerate(track_results, 1):

        # Real bug, found live 2026-07-21 (John's Matt Bianco box set
        # report): a file present when the per-track loop scanned it can
        # still vanish before commit runs (that loop takes minutes for a
        # full album). This used to surface only as a bare "[Errno 2] No
        # such file or directory" from _write_physical_tags's ID3() call,
        # caught by the generic except below and indistinguishable from
        # any other write failure. Calling it out explicitly here makes
        # the actual failure mode -- the file disappearing, not a tagging
        # error -- obvious in the log.
        if not f_path.exists():
            failed_count += 1
            yield event("error", "File went missing after it was analysed, so its tags weren't written. Investigate", file=f_path.name)
            continue

        try:
            title = data.get('title', f_path.stem)
            verified_length_seconds = int(data.get('duration', 0))

            _write_physical_tags(f_path, data, release_year)

            if db_write and cursor:

                mb_track_id = _normalize(data.get("mb_track_id"))
                mb_recording_id = _normalize(data.get("mb_recording_id"))
                mb_work_id = _normalize(data.get("mb_work_id"))
                acoustid = _normalize(data.get("acoustid"))
                mb_artist_id = _normalize(data.get("mb_artist_id"))

                track_artist_name = (data.get('artist') or artist_name or '').strip()
                track_mf_artist_id = _hash_artist(track_artist_name) if track_artist_name else mf_artist_id
                track_artist_registry[track_mf_artist_id] = track_artist_name or artist_name

                cursor.execute("""
                    INSERT INTO tracks (
                        file_path, mf_id, mf_artist_id,
                        mb_artist_id, mb_track_id,
                        acoustid, title,
                        genre, sub_genre,
                        original_year,
                        bpm, key_val,
                        mood, intensity,
                        is_remediated,
                        last_updated,
                        mb_work_id,
                        orig_year_conf,
                        orig_year_source,
                        leak_flag,
                        length,
                        sonic_texture,
                        emotional_flavor,
                        mb_recording_id
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """, (
                    str(f_path.resolve()).replace('\\', '/'),
                    mf_id,
                    track_mf_artist_id,
                    mb_artist_id,
                    mb_track_id,
                    acoustid,
                    title,
                    data.get('parent', 'Unknown'),
                    data.get('sub', 'Unknown'),
                    data.get('original_year', release_year),
                    data.get('bpm', 0),
                    data.get('key', '??'),
                    data.get('mood', 'Unknown'),
                    data.get('intensity', 1),
                    1,
                    now,
                    mb_work_id,
                    data.get('orig_year_conf', 0),
                    data.get('orig_year_source', 'Unresolved (Release Year Fallback)'),
                    data.get('leak_flag', 1),
                    verified_length_seconds,
                    data.get('sonic_texture', 'Unknown'),
                    data.get('emotional_flavor', 'Unknown'),
                    mb_recording_id,
                ))

                orig_year_source = data.get('orig_year_source', 'Unresolved (Release Year Fallback)')
                if orig_year_source in _YEAR_CANDIDATE_SOURCES:
                    _log_year_correction_candidate(
                        mf_id, str(f_path.resolve()).replace('\\', '/'),
                        artist_name, album_title, title,
                        mb_recording_id, release_year,
                        data.get('original_year'), data.get('orig_year_conf', 0), orig_year_source,
                        evidence=data.get('orig_year_evidence')
                    )

                pass   # counted below, once the physical tags AND (if on) the database row are written

            tagged_count += 1

        except Exception as e:
            failed_count += 1
            yield event("error", f"Not fully saved: {e}", file=f_path.name)
            continue

    # =========================================================
    # MASTER SYNC
    # =========================================================
    if db_write and conn:
        try:
            _sync_relational_masters(
                cursor,
                mf_id,
                mf_artist_id,
                artist_name,
                album_title,
                release_year,
                label_val,
                country_val,
                manifest_seeds,
                now,
                manifest_seeds.get('is_compilation', 0)
            )

            # One library_artist node per real performer encountered in the
            # track loop above -- covers the Various Artists case where
            # track_artist_registry holds several distinct hashes; a no-op
            # extra upsert for a normal album, where every track hashed to
            # the same mf_artist_id _sync_relational_masters already synced.
            for t_mf_artist_id, t_artist_name in track_artist_registry.items():
                if t_mf_artist_id == mf_artist_id:
                    continue
                _sync_library_artist(cursor, t_mf_artist_id, t_artist_name, "None", "Unknown", now)

            conn.commit()
            conn.close()

        except Exception as e:
            db_ok = False
            yield event("error", f"The database changes couldn't be saved: {e}")

    # =========================================================
    # AUDIT TRAIL
    # =========================================================
    try:
        if callable(audit_callback):
            audit_callback(
                root_path=root_path,
                manifest_seeds=manifest_seeds,
                track_results=track_results,
                label=label_val,
                personnel=personnel_list,
                db_write=db_write,
                release_year=release_year
            )
    except Exception as e:
        yield event("warning", f"The Intelli-Tagger.log summary couldn't be written: {e}")

    saved_where = " and saved to the Intelli-Tagger Studio database" if (db_requested and db_ok) else ""
    if tagged_count:
        yield event("success", f"Tags written to {tagged_count} file{'s' if tagged_count != 1 else ''}{saved_where}")
    # The controller decides whether the run was clean (and so whether to
    # offer the next steps) from this, not from a count of "successes".
    return {"tagged": tagged_count, "failed": failed_count,
            "db_requested": db_requested, "db_ok": bool(db_requested and db_ok)}


# =========================================================
# PHYSICAL TAG WRITER
# =========================================================
def _write_physical_tags(file_path, data, album_reissue_year):
    # encoding=1 (UTF-16) throughout: ID3v2.3 (v2_version=3 below) only
    # officially permits Latin-1 or UTF-16 for text frames -- UTF-8 wasn't
    # added to the spec until v2.4. Matches bitstream_engine.py and
    # musicbrainz_id.py's writers.
    try:
        tags = ID3(str(file_path))
    except ID3NoHeaderError:
        tags = ID3()

    tags.delall("UFID:http://musicbrainz.org")
    tags.delall("COMM")
    # Only clear the specific TXXX fields Intelli-Tagger Studio itself manages (current
    # names plus prior Intelli-Tagger Studio-internal names, for migration) -- leave any
    # other TXXX data on the file (Picard tags Intelli-Tagger Studio doesn't own, tags
    # from earlier pipeline stages like Unpack/Convert's CATEGORY, etc.) untouched.
    MANAGED_TXXX = [
        "MusicBrainz Artist Id", "MusicBrainz Album Id",
        "MusicBrainz Release Group Id", "MusicBrainz Release Track Id",
        "Acoustid Id",
        "MB Artist ID", "MB Album ID", "MB Release Group ID", "MB Recording ID", "AcoustID",
        "Sub-Genre", "Intensity", "Sonic Texture", "Emotional Flavor", "Mood",
    ]
    for desc in MANAGED_TXXX:
        tags.delall(f"TXXX:{desc}")

    tags.add(
        COMM(
            encoding=1,
            lang="XXX",
            desc="",
            text=[SIGNATURE]
        )
    )

    mb_track_id = _normalize(data.get("mb_track_id"))
    mb_artist_id = _normalize(data.get("mb_artist_id"))
    mb_album_id = _normalize(data.get("mb_album_id"))
    mb_group_id = _normalize(data.get("mb_group_id"))
    mb_recording_id = _normalize(data.get("mb_recording_id"))
    acoustid = _normalize(data.get("acoustid"))

    # UFID holds the Recording ID (Picard convention -- the true, cross-release
    # identity anchor). mb_track_id is release-specific (e.g. "which reissue/
    # compilation this copy came from") and gets its own TXXX field instead.
    if mb_recording_id:
        tags.add(
            UFID(
                owner="http://musicbrainz.org",
                data=mb_recording_id.encode("utf-8")
            )
        )

    if mb_artist_id:
        tags.add(TXXX(encoding=1, desc="MusicBrainz Artist Id", text=[mb_artist_id]))

    if mb_album_id:
        tags.add(TXXX(encoding=1, desc="MusicBrainz Album Id", text=[mb_album_id]))

    if mb_group_id:
        tags.add(TXXX(encoding=1, desc="MusicBrainz Release Group Id", text=[mb_group_id]))

    if mb_track_id:
        tags.add(TXXX(encoding=1, desc="MusicBrainz Release Track Id", text=[mb_track_id]))

    if acoustid:
        tags.add(TXXX(encoding=1, desc="Acoustid Id", text=[acoustid]))

    tags.add(TIT2(encoding=1, text=[data.get("title", "")]))
    tags.add(TYER(encoding=1, text=[str(album_reissue_year)]))
    tags.add(TORY(encoding=1, text=[str(data.get("original_year", album_reissue_year))]))
    tags.add(TCON(encoding=1, text=[data.get("parent", "Unknown")]))
    tags.add(TBPM(encoding=1, text=[str(data.get("bpm", 0))]))
    tags.add(TKEY(encoding=1, text=[data.get("key", "??")]))

    # Mood has no ID3v2.3 equivalent -- TMOO is a v2.4-only frame, and
    # update_to_v23() silently drops it entirely on save (verified: zero
    # frames survive), rather than erroring or downgrading it. TXXX is
    # the same fix already applied to every other non-standard field
    # here (Sub-Genre, Intensity, Sonic Texture, Emotional Flavor).
    tags.add(TXXX(encoding=1, desc="Mood", text=[data.get("mood", "Unknown")]))
    tags.add(TXXX(encoding=1, desc="Sub-Genre", text=[data.get("sub", "Unknown")]))
    tags.add(TXXX(encoding=1, desc="Intensity", text=[str(data.get("intensity", 1))]))
    tags.add(TXXX(encoding=1, desc="Sonic Texture", text=[data.get("sonic_texture", "Unknown")]))
    tags.add(TXXX(encoding=1, desc="Emotional Flavor", text=[data.get("emotional_flavor", "Unknown")]))

    if data.get("label"):
        tags.add(TPUB(encoding=1, text=[data["label"]]))

    # Mutagen's save() alone does not downgrade v2.4-native frames -- per
    # its own docs, it defaults to v2.4 internally and only the on-disk
    # header/serialization respects v2_version. Without this call, TYER/
    # TORY get silently replaced by TDRC/TDOR (v2.4-only frame types)
    # even though the file is declared ID3v2.3.
    tags.update_to_v23()
    tags.save(str(file_path), v2_version=3)


# =========================================================
# NORMALIZATION
# =========================================================
def _normalize(value):
    if value in [None, "", "None", "Unknown"]:
        return None
    return str(value)


# =========================================================
# HASHING
# =========================================================
def _generate_mf_hashes(artist, album):
    return (
        hash_album_identity(artist, album),
        _hash_artist(artist)
    )


def _hash_artist(name):
    # Same identity key edges.target_id/library_artist.mf_artist_id already
    # use elsewhere -- Personnel Bridge depends on this being computed
    # identically everywhere an artist identity gets hashed, not just here,
    # so this delegates to the one shared derivation rather than keeping
    # its own copy of the hashing logic.
    return hash_artist_identity(str(name))


# =========================================================
# RELATIONAL SYNC
# =========================================================
def _sync_relational_masters(
    cursor,
    mf_id,
    mf_artist_id,
    artist_name,
    album_title,
    release_year,
    label_val,
    country_val,
    manifest_seeds,
    now,
    is_compilation=0
):
    cursor.execute("SELECT 1 FROM library_master WHERE mf_id = ?", (mf_id,))
    if cursor.fetchone():
        cursor.execute("""
            UPDATE library_master
            SET last_updated=?,
                mb_album_id=?,
                original_year=?,
                label=?,
                date_audit_status=1
            WHERE mf_id=?
        """, (
            now,
            manifest_seeds.get("mb_ids", {}).get("album", "None"),
            release_year,
            label_val,
            mf_id
        ))
    else:
        cursor.execute("""
            INSERT INTO library_master (
                mf_id, mf_artist_id, artist_name, album_title,
                mb_album_id, original_year, label,
                is_compilation, last_updated, date_audit_status
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (
            mf_id,
            mf_artist_id,
            artist_name,
            album_title,
            manifest_seeds.get("mb_ids", {}).get("album", "None"),
            release_year,
            label_val,
            is_compilation,
            now,
            1
        ))

    _sync_library_artist(
        cursor, mf_artist_id, artist_name,
        manifest_seeds.get("mb_ids", {}).get("artist", "None"),
        country_val, now
    )


def _sync_library_artist(cursor, mf_artist_id, artist_name, mb_artist_id, country_val, now):
    # Non-destructive on mb_artist_id/country -- "None"/"Unknown" here (the
    # per-track call site has no real per-performer MBID or country to
    # offer) must never overwrite a value this artist already has from
    # Personnel Scout or the MBID backfill. Same COALESCE-style precedent
    # as personnel.py's _commit() UPSERT fixed 2026-07-16.
    cursor.execute(
        "SELECT mb_artist_id, country FROM library_artist WHERE mf_artist_id = ?",
        (mf_artist_id,)
    )
    existing = cursor.fetchone()
    if existing:
        existing_mbid, existing_country = existing
        resolved_mbid = mb_artist_id if mb_artist_id not in (None, "", "None") else existing_mbid
        resolved_country = country_val if country_val not in (None, "", "Unknown") else existing_country

        cursor.execute("""
            UPDATE library_artist
            SET artist_name=?, last_updated=?, mb_artist_id=?, country=?
            WHERE mf_artist_id=?
        """, (
            artist_name,
            now,
            resolved_mbid,
            resolved_country,
            mf_artist_id
        ))
    else:
        cursor.execute("""
            INSERT INTO library_artist (
                mf_artist_id, mb_artist_id, artist_name, last_updated, country
            )
            VALUES (?, ?, ?, ?, ?)
        """, (
            mf_artist_id,
            mb_artist_id,
            artist_name,
            now,
            country_val
        ))