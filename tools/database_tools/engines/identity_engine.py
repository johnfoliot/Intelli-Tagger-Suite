# --- START OF FILE identity_engine.py ---
# ======================================================================
# Intelli-Tagger Studio: Identity Spoke (Identity Radar)
# Physical Location: \tools\database_tools\engines\identity_engine.py
# Build 2.8.1: Added commit enforcement and explicit HTTP status responses.
# ======================================================================
import json
import re
from flask import jsonify, request
from common import db_engine, config_handler
from tools.database_tools.engines import identity_ops
from tools.personnel.edge_constants import RelationType

def handle(action):
    if action == "get_taxonomy": return _get_taxonomy()
    
    if action == "search_artist":
        artist = request.args.get('artist', '').strip()
        return _search_artist_logic(artist)
        
    if action == "get_artist_details": 
        aid = request.args.get('mf_artist_id')
        return _get_artist_details_logic(aid)

    if action == "save_artist": return _save_artist()
    if action == "merge_artists": return _merge_artists()
        
    return jsonify({"status": "error", "message": "Action unknown"}), 404

def _get_taxonomy():
    path = config_handler.DATA_DIR / "taxonomy.json"
    if not path.exists():
        return jsonify({"status": "error", "message": "Taxonomy missing"}), 404

    response = {
        "status": "success",
        "taxonomy": json.loads(path.read_text(encoding='utf-8'))
    }

    # Feeds the track-edit modal's Mood/Sonic Texture/Emotional Flavor
    # dropdowns -- same closed-vocabulary source ai_engine.py validates
    # against, added here rather than a new endpoint since this action
    # already exists and is already just "hand back a config JSON file".
    moods_path = config_handler.DATA_DIR / "moods.json"
    if moods_path.exists():
        response["moods"] = json.loads(moods_path.read_text(encoding='utf-8'))

    return jsonify(response)

def _search_artist_logic(query_str):
    # ORDER BY added 2026-07-29 (John's report): candidates used to come
    # back in whatever order SQLite happened to return them in (no ORDER
    # BY = effectively rowid/insertion order, i.e. "whenever the artist
    # was first added to the database") -- confusing when disambiguating
    # a short/common substring against a large library.
    res = db_engine.execute_query(
        "SELECT * FROM library_artist WHERE artist_name LIKE ? ORDER BY artist_name COLLATE NOCASE",
        (f"%{query_str}%",)
    )
    if not res:
        return jsonify({"status": "error", "message": f"No records found matching name: {query_str}"})

    # Same fix as album_engine.py's _search_album (2026-07-29, John's
    # report): SQL LIKE '%query%' matches anywhere, including mid-word --
    # "Ace" was matching "Ac-ERN-o", "Wall-ACE", "Hor-ACE", "Gr-ACE",
    # "M-ACE-o" purely by substring coincidence. The SQL LIKE stays as a
    # cheap pre-filter; this narrows to genuine whole-word matches only.
    word_pattern = re.compile(r'\b' + re.escape(query_str) + r'\b', re.IGNORECASE)
    res = [row for row in res if word_pattern.search(row['artist_name'] or '')]
    if not res:
        return jsonify({"status": "error", "message": f"No records found matching name: {query_str}"})

    if len(res) > 1:
        candidates = []
        for row in res:
            candidates.append({
                "mf_artist_id": row['mf_artist_id'],
                "artist_name": row['artist_name'],
                "country": row['country'] if row['country'] else "Unknown"
            })
        return jsonify({"status": "multiple", "candidates": candidates})
    
    # Single match identified
    return _get_artist_details_logic(res[0]['mf_artist_id'])

def _album_year(value):
    """The album's release year as four digits, or "" when there isn't one."""
    m = re.search(r"\d{4}", str(value or ""))
    return m.group(0) if m else ""


# Writing credits: the three writing relation types, plus credits the
# classifier left in the ASSOCIATED_WITH catch-all whose role text is
# plainly a writing one ("Composed By", "Written By", "Lyrics By [Lyrics]").
WRITING_TYPES = {RelationType.WRITTEN_BY.value, RelationType.COMPOSED.value, RelationType.LYRICIST.value}
_WRITING_ROLE = re.compile(r"writ|compos|lyric|words by|music by", re.IGNORECASE)


def _is_writing_credit(relation_type, role):
    if relation_type in WRITING_TYPES:
        return True
    return relation_type == RelationType.ASSOCIATED_WITH.value and bool(_WRITING_ROLE.search(role or ""))


def _get_artist_details_logic(aid):
    res = db_engine.execute_query(
        "SELECT * FROM library_artist WHERE mf_artist_id = ?", (aid,)
    )
    if not res:
        return jsonify({"status": "error", "message": "Artist details lookup failure."}), 404
        
    row = res[0]
    artist = {
        "mf_artist_id": row['mf_artist_id'],
        "artist_name": row['artist_name'],
        "country": row['country'] if row['country'] else "",
        "biography": row['biography'] if row['biography'] else "",
        "photo_path": row['photo_path'] if row['photo_path'] else ""
    }

    # 2. Albums where this artist is the album artist (v2: by ID; matching
    # by name text missed albums whose name differed by case or apostrophe).
    albums_res = db_engine.execute_query(
        "SELECT mf_id, album_title, original_year FROM library_master WHERE mf_artist_id = ?", (aid,)
    )
    
    albums = []
    if albums_res:
        for r in albums_res:
            albums.append({
                "mf_id": r['mf_id'],
                "album_title": r['album_title'],
                "year": _album_year(r['original_year']),
                "role": "Primary Artist"
            })
            
    # Keep track of album keys to track and suppress secondary duplicates
    primary_ids = set(a['mf_id'] for a in albums)
    
    # 3. Every other album falls into exactly one of two tiers (John,
    # 2026-12-01): "Appears On" when the artist has any credit there that
    # isn't a writing credit, "Contributes To" when writing credits are all
    # they have. Someone who both wrote and played stays "Appears On".
    edges = db_engine.execute_query(
        "SELECT e.source_id as mf_id, m.album_title, m.original_year, e.relation_type, e.role FROM edges e "
        "JOIN library_master m ON e.source_id = m.mf_id "
        "WHERE e.target_id = ? AND e.source_type = 'album'", (aid,)
    )

    others = {}  # mf_id -> album entry, in the order first seen
    for e in edges or []:
        mid = e['mf_id']
        if mid in primary_ids:
            continue
        entry = others.setdefault(mid, {
            "mf_id": mid,
            "album_title": e['album_title'],
            "year": _album_year(e['original_year']),
            "role": "Contributes To"
        })
        if not _is_writing_credit(e['relation_type'], e['role']):
            entry["role"] = "Appears On"

    # 4. Track-level performer identity (tracks.mf_artist_id, populated by
    # commit_engine.py) -- real bug found live 2026-07-17: this artist can
    # be the actual performer on individual tracks of a Various Artists
    # compilation without ever being the release's own primary artist_name
    # or holding a personnel edge, so #2/#3 above missed it entirely. This
    # is exactly the Various Artists case Personnel Bridge exists for.
    # Performing a track is never just a writing credit: always "Appears On".
    track_albums = db_engine.execute_query(
        "SELECT DISTINCT t.mf_id, m.album_title, m.original_year FROM tracks t "
        "JOIN library_master m ON t.mf_id = m.mf_id "
        "WHERE t.mf_artist_id = ?", (aid,)
    )

    for r in track_albums or []:
        mid = r['mf_id']
        if mid in primary_ids:
            continue
        others.setdefault(mid, {
            "mf_id": mid,
            "album_title": r['album_title'],
            "year": _album_year(r['original_year']),
        })["role"] = "Appears On"

    # MusicBrainz placeholders ([traditional], [anonymous]...) aren't real
    # songwriters, so their writing-only albums are left out (John, 2026-12-01).
    placeholder = (row['artist_name'] or '').lstrip().startswith('[')
    albums.extend(a for a in others.values()
                  if not (placeholder and a["role"] == "Contributes To"))

    # Oldest release first (John, 2026-11-18). Albums with no year go last;
    # albums from the same year are in title order.
    albums.sort(key=lambda a: (a['year'] == "", a['year'], (a['album_title'] or "").casefold()))
    artist['albums'] = albums
    return jsonify({"status": "success", "type": "artist", "artist": artist})

def _save_artist():
    """v2 (2026-11-15). Saves country, biography and photo; a new name is
    carried through to the artist's albums, tracks, credits and tags by
    identity_ops (merging with an artist who already has that name),
    after a preview the user confirms."""
    data = request.json or {}
    aid = data.get('mf_artist_id')
    found = db_engine.execute_query("SELECT * FROM library_artist WHERE mf_artist_id = ?", (aid,))
    if not found:
        return jsonify({"status": "error", "message": "This artist is no longer in the database."}), 404
    name = (data.get('name') or '').strip()
    if not name:
        return jsonify({"status": "error", "message": "The artist needs a name."}), 400
    renamed = name != found[0]['artist_name']
    if renamed and not data.get('confirmed'):
        prev = identity_ops.run("artist_merge", ids=[aid], name=name)
        return jsonify({"status": "confirm", "summary": prev["summary"], "notes": prev["notes"]})

    db_engine.execute_query(
        "UPDATE library_artist SET country = ?, biography = ?, photo_path = ?, last_updated = CURRENT_TIMESTAMP WHERE mf_artist_id = ?",
        ((data.get('country') or '').strip(), data.get('biography') or '', data.get('photo_path') or '', aid),
        commit=True
    )
    problems = []
    if renamed:
        res = identity_ops.run("artist_merge", apply=True, label=f"rename {name}", ids=[aid], name=name)
        aid = res["artist_ids"].get(aid, aid)
        problems = res["problems"]
    return jsonify({"status": "success", "mf_artist_id": aid, "problems": problems})


def _merge_artists():
    """Merges other_id into keep_id under the chosen name (either
    artist's). Preview first; the user confirms."""
    data = request.json or {}
    keep, other = data.get('keep_id'), data.get('other_id')
    if not keep or not other or keep == other:
        return jsonify({"status": "error", "message": "Choose two different artists."}), 400
    rows = db_engine.execute_query(
        "SELECT mf_artist_id, artist_name FROM library_artist WHERE mf_artist_id IN (?, ?)", (keep, other))
    names = {r['mf_artist_id']: r['artist_name'] for r in rows or []}
    if len(names) != 2:
        return jsonify({"status": "error", "message": "One of these artists is no longer in the database."}), 404
    name = (data.get('name') or names[keep]).strip()
    if name not in names.values():
        return jsonify({"status": "error", "message": "Keep one of the two names."}), 400
    ids = [keep, other] if name == names[keep] else [other, keep]
    if not data.get('confirmed'):
        prev = identity_ops.run("artist_merge", ids=ids, name=name)
        return jsonify({"status": "confirm", "summary": prev["summary"], "notes": prev["notes"]})
    res = identity_ops.run("artist_merge", apply=True, label=f"merge {name}", ids=ids, name=name)
    from tools.personnel.edge_normalizer import hash_artist_identity
    return jsonify({"status": "success", "mf_artist_id": hash_artist_identity(name), "problems": res["problems"]})

# --- END OF FILE identity_engine.py ---
