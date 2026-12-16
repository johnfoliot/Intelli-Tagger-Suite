# --- START OF FILE musicbrainz_submit.py ---
# ======================================================================
# Intelli-Tagger Studio: MusicBrainz Submit
# v2 (2026-11-16): rebuilt as an ALBUM PASS (John's decisions that day).
#
# The goal is giving back to MusicBrainz, so it has to be quick or nobody
# will bother. 1.x worked one credit at a time (open, submit, come back,
# mark), built for ~100 candidates; the queue is now ~41,000.
#
#   Queue:    personnel credits Album Personnel logged that MusicBrainz
#             didn't have, from Discogs, AllMusic and Wikipedia, plus the
#             user's own entries and AI credits the user confirmed in the
#             verify window. Unconfirmed AI credits are never sent (Google's
#             grounding terms don't allow citing them to MusicBrainz).
#             Confidence numbers are NOT used: they are a fixed value per
#             source, not a per-fact measure.
#   Mapping:  each credit's role text decides its MusicBrainz release
#             relationship (producer, arranger, composer, writer, lyricist,
#             vocals, backing vocals, a named instrument, performer). Vague
#             roles ("Featuring", "Musician") are not sendable.
#   Check:    opening an album reads the release from MusicBrainz (release,
#             track AND song level) so nothing it already has is re-sent,
#             and matches artists (MBID, or a unique exact-name match).
#   Batch:    up to 25 selected credits go to the release's own relationship
#             editor in a companion window; the script adds them, writes one
#             edit note, and STOPS. The user clicks "Enter edit". Nothing
#             here submits itself.
#   Done:     afterwards Intelli-Tagger Studio re-reads the release; credits now on
#             MusicBrainz are marked submitted and written to the
#             remediation log. No "Mark Submitted" button.
#   Tracks:   (2026-12-07) credits for single tracks go to those tracks'
#             recordings, on the same page, once each track is confirmed
#             by its title. See SINGLE-TRACK CREDITS below.
#   Songs:    (2026-12-13) writing credits for single tracks go to the track's
#             SONG (MusicBrainz's "work"), as MusicBrainz's style guide asks.
#             A track not yet linked to its song is linked to an existing
#             song found by title and writer. No song is ever created. See
#             SONGS below.
#
# The 1.x "Original Year Corrections" tab (year_corrections.py) was removed
# on 2026-11-18. It seeded MusicBrainz's "Add release" page with a release
# named after one track, without checking whether the real release already
# existed, and so created fake singles. Nothing here creates releases.
# ======================================================================
import contextlib
import difflib
import hashlib
import io
import json
import math
import os
import re
import secrets
import shutil
import threading
import time
import unicodedata
from datetime import datetime
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import quote

from flask import Response, current_app, jsonify, request, stream_with_context

from common import config_handler, db_engine
from common.mf_events import event, run_stream, signal

MB_DIR = config_handler.DATA_DIR / "musicbrainz"
PERSONNEL_CANDIDATE_LOG = MB_DIR / "personnel_correction_candidates.jsonl"
PERSONNEL_REVIEW_STATE = MB_DIR / "personnel_correction_review_state.json"
REMEDIATION_LOG = MB_DIR / "remediation_log.jsonl"
ARTIST_MATCH_CACHE = MB_DIR / "artist_match_cache.json"
ARTIST_CACHE_DAYS = 30
ARTIST_CACHE_VERSION = 2    # 2 (2026-12-07): every same-name artist is offered, not the first 4
NEAR_MATCH_OPTIONS = 4      # near matches offered besides the same-name artists
# Speed (2026-12-05, see _queue): what each album's manifest says about
# Discogs track-only credits, and the last album list that was shown.
DISCOGS_TRACKS_CACHE = MB_DIR / "discogs_track_credits_cache.json"
# Single-track credits (2026-12-07): Discogs' track titles per album, and
# what each album's last check worked out (which tracks each credit is for).
DISCOGS_TRACKLISTS = MB_DIR / "discogs_tracklists.json"
TRACK_MATCH_DIR = MB_DIR / "track_matches"
ALBUMS_SNAPSHOT = MB_DIR / "submit_albums_snapshot.json"
# Songs (2026-12-13): what a search for a track's song on MusicBrainz found.
SONG_CACHE = MB_DIR / "song_matches.json"
SONG_CACHE_DAYS = 30

INTELLITAGGER_HEURISTICS_URL = "https://github.com/johnfoliot/Intelli-Tagger-Suite/blob/main/AI%20Heuristics.md"
BATCH_SIZE = 25

# --- [ QUEUE RULE ] ---------------------------------------------------------
QUEUE_SOURCES = {"Discogs", "AllMusic", "Wikipedia", "Intelli-Tagger Studio (Manual)"}
# AI-found credits (and ones confirmed with Personnel's quick toggle) are sent
# only after the submitter checked a source page and found it explicit or
# inferred evidence. Anecdotal checks and no-source confirmations stay home.
SENDABLE_TIERS = {"explicit", "inferred"}

SOURCE_PHRASE = {
    "Discogs": "Discogs release credits",
    "AllMusic": "AllMusic album credits",
    "Wikipedia": "the Wikipedia article on this album",
    "Intelli-Tagger Studio (Manual)": "the submitter's own research",
    "Submitter Confirmed": "a source the submitter checked",
    "AI Web Search": "a source the submitter checked",
}
SOURCE_LABEL = {"Intelli-Tagger Studio (Manual)": "Your entry", "Submitter Confirmed": "Confirmed by you"}

VERIFICATION_TIER_EDIT_NOTE_TEXT = {
    "explicit": "The submitter directly confirmed this against an independent source.",
    "inferred": "The submitter found this matches independent evidence, though not specific to this exact release.",
    "anecdotal": "The submitter found a supporting mention in an independent source, without a solid citation.",
}


def in_queue(c):
    prov = c.get("provenance")
    if prov in QUEUE_SOURCES:
        return True
    return (prov in ("AI Web Search", "Submitter Confirmed")
            and c.get("verification_tier") in SENDABLE_TIERS
            and bool(c.get("verified_source_url")))


# --- [ ROLE -> MUSICBRAINZ RELEASE RELATIONSHIP ] ---------------------------
# Release-scope link_type IDs, all confirmed live or from MB's own
# relationship pages (see project_mb_contribution_tool memory): the same
# real-world relationship has a different ID per entity pair.
KINDS = {
    #  kind          link_type  type search term  label              MB API type names that already cover it
    "producer":   (30,  "produced",    "Producer",       {"producer"}),
    "arranger":   (295, "arranged",    "Arranger",       {"arranger", "instrument arranger", "vocal arranger", "orchestrator"}),
    "composer":   (55,  "composed",    "Composer",       {"composer", "writer"}),
    "writer":     (54,  "wrote",       "Writer",         {"writer", "composer", "lyricist"}),
    "lyricist":   (56,  "lyrics",      "Lyricist",       {"lyricist", "writer"}),
    "performer":  (51,  "performed",   "Performer",      {"performer", "instrument", "vocal"}),
    "vocals":     (60,  "vocals",      "Vocals",         {"vocal"}),
    "background": (60,  "vocals",      "Backing vocals", {"vocal"}),
    "choir":      (60,  "vocals",      "Choir vocals",   {"vocal"}),
    "instrument": (44,  "instruments", None,             {"instrument"}),
}

# The vocal type picked in MusicBrainz's dialog (its "Vocal" box) per kind.
VOCAL_TYPE = {"background": "background vocals", "choir": "choir vocals"}

ROLE_RULES = [
    (re.compile(r"\barrange(d|r|rs|ment|ments)?\b"), "arranger"),
    (re.compile(r"^(composed by|composer|music by)\b"), "composer"),
    (re.compile(r"^(written[- ]by|writer|songwriter|words and music( by)?)\b"), "writer"),
    (re.compile(r"^(lyrics by|lyricist|words by|lyrics)\b"), "lyricist"),
    (re.compile(r"^(producer|produced by|co-producer)$"), "producer"),
    (re.compile(r"\b(backing|background) vocals?\b"), "background"),
    # A choir is singing, not an instrument: MusicBrainz's vocals relationship
    # with the vocal type "choir vocals" (John, 2026-12-07; "Choir" used to be
    # looked up in the instrument list and refused). "Chorus" is Discogs' word
    # for the same; only as the whole role, so "Chorus Master" stays out.
    (re.compile(r"^(choir|chorus)( vocals?)?$|\bchoir vocals?\b"), "choir"),
    (re.compile(r"\bvocals?\b|\bvoice\b|\bsinger\b"), "vocals"),
]
RELATION_KIND = {"PRODUCED": "producer", "ARRANGED_BY": "arranger", "COMPOSED": "composer",
                 "WRITTEN_BY": "writer", "LYRICIST": "lyricist"}
VAGUE_ROLES = {
    "featuring", "featured", "featured artist", "musician", "musicians", "main personnel", "personnel",
    "backing band", "band", "associated with", "misc", "miscellaneous", "performer", "artist",
    "primary artist", "main artist", "lead artist", "guest", "other", "with", "accompanied by",
    "orchestra", "ensemble", "group member", "member",
}


# Wikipedia/AllMusic role text sometimes lists the tracks: "Backing Vocals (6, 15)",
# "Songwriting (tracks 5 and 13)". Those credits are not release-wide.
TRACK_LIST = re.compile(r"\((tracks?|songs?)?\s*[\d\s,\-–&]+(and\s*\d+)?\)|\btracks?\s+\d")
# Roles that are clearly not an instrument and have no confirmed release relationship.
NOT_INSTRUMENT = re.compile(
    r"\b(program+(ed|ing)?|remix(ed)?|engineer(ed)?|mix(ed|ing)?|master(ed|ing)|record(ed|ing)|"
    r"orchestrat\w*|conduct\w*|photo\w*|design\w*|artwork|art direction|cover|liner|notes|crew|"
    r"management|manager|executive|soloist|guest|speech|instruments|lacquer|sleeve|layout|"
    r"compiled|edited|editor|director|assistant|technician|tour|a&r|copyist|transcri\w*)\b")


QUALIFIED_ROLE = re.compile(r"\b(executive|reissue|compilation|film|associate|assistant|additional|co|remaster\w*)\b")


def _role_base(role):
    """'Arranged By [Strings]' -> 'Arranged By'; 'Drums [Studio]' -> 'Drums'; Wikipedia <ref> tags dropped."""
    role = re.sub(r"<ref[^>]*?/>|<ref[^>]*>.*?</ref>|<ref[^>]*>", " ", role or "")
    return re.sub(r"\s+", " ", re.sub(r"\s*\[.*?\]\s*", " ", role)).strip()


def _not_sendable(label, reason, why):
    return {"sendable": False, "label": label, "reason": reason, "why": why}


def mb_relationship(relation_type, role, tracks=None):
    """What MusicBrainz release relationship a credit becomes, or why it can't be sent.

    tracks: the source restricted this credit to certain tracks (Discogs' own
    "tracks" field), so it is not release-wide.

    -> {"sendable": True, "kind", "link_type", "type_term", "instrument", "label", "mb_types"}
       {"sendable": False, "label", "reason", "why"}   why: tracks | vague | unsupported
    """
    base = _role_base(role)
    low = base.lower()
    if tracks or TRACK_LIST.search(low):
        on = f" (tracks {tracks})" if tracks else ""
        return _not_sendable(base or role, f"Only on some tracks{on}, so it isn't a credit for the whole release.", "tracks")
    # Qualified or non-musical roles never fall back to their broad relation:
    # "Executive Producer", "Reissue Producer" and "Compilation Producer" are
    # not the release's producer, and "Mastered By" is not a performance.
    if QUALIFIED_ROLE.search(low) or NOT_INSTRUMENT.search(low):
        return _not_sendable(base, "Intelli-Tagger Studio can't send this kind of credit to MusicBrainz yet.", "unsupported")
    kind = next((k for rx, k in ROLE_RULES if rx.search(low)), None)
    if not kind:
        kind = RELATION_KIND.get(relation_type)
    if not kind:
        if relation_type in ("PERFORMED_ON", "ASSOCIATED_WITH"):
            if not low or low in VAGUE_ROLES:
                return _not_sendable(base or "No role given", "Too general for a MusicBrainz relationship.", "vague")
            kind = "instrument"
        else:
            return _not_sendable(base or role or relation_type,
                                 "Intelli-Tagger Studio can't send this kind of credit to MusicBrainz yet.", "unsupported")
    link_type, term, label, mb_types = KINDS[kind]
    return {
        "sendable": True, "kind": kind, "link_type": link_type, "type_term": term,
        "instrument": low if kind == "instrument" else None,
        "label": label or base[:1].upper() + base[1:],
        "mb_types": sorted(mb_types),
    }


# --- [ MUSICBRAINZ INSTRUMENT NAMES ] ---------------------------------------
# Credits say "Sax (Tenor)", "Guitars", "Lead Guitar"; MusicBrainz's instrument
# list says "tenor saxophone", "guitar". Each distinct role is looked up once
# (instrument search, exact name or alias only) and remembered. A role with no
# exact MusicBrainz instrument is not sendable: guessing would send a vaguer
# or different fact than the source gives.
INSTRUMENT_CACHE = MB_DIR / "instrument_names.json"
# Raise the number when the matching rules change in a way that could turn a
# remembered miss into a hit: older misses are then looked up once more.
INSTRUMENT_CACHE_MARK, INSTRUMENT_CACHE_V = "(rules)", 2
SECTION_WORDS = re.compile(r"\b(horns|brass|strings|reeds|winds|woodwinds|percussions?|rhythm section)$")


def _instrument_variants(term):
    t = term.strip().lower()
    out = [t]
    m = re.match(r"^(.+?)\s*\((.+)\)$", t)          # "sax (tenor)" -> "tenor sax"
    if m:
        out.append(f"{m.group(2)} {m.group(1)}")
    for v in list(out):
        out.append(re.sub(r"\bsax\b", "saxophone", v))
    for v in list(out):
        if v.endswith(" bass") and v != "double bass":
            out.append(v + " guitar")               # "electric bass" -> "electric bass guitar"
    for v in list(out):
        # "guitars" -> "guitar". Never for section words: "Horns" is a horn
        # section, while MusicBrainz's "horn" is the French horn.
        if v.endswith("s") and not v.endswith("ss") and not SECTION_WORDS.search(v):
            out.append(v[:-1])
    return list(dict.fromkeys(out))


def _lookup_instrument(term, cache):
    """-> MusicBrainz's own instrument name, or None. Cached (hits and misses)."""
    if term in cache:
        return cache[term]
    # An instrument's own name always wins over an alias: "harmonica" is also
    # an alias of the glass harmonica, a different instrument (seen live).
    # Otherwise an alias counts when exactly one instrument has it; that
    # includes MusicBrainz's own curated search hints ("drums" -> drum set,
    # "vibes" -> vibraphone, "upright bass" -> double bass).
    found = None
    for v in _instrument_variants(term):
        q = v.replace('"', "")
        d = _mb_get("instrument", {"query": f'instrument:"{q}" OR alias:"{q}"', "limit": 25})
        insts = d.get("instruments") or []
        named = [i for i in insts if (i.get("name") or "").lower() == v]
        if named:
            found = v
            break
        aliased = [i for i in insts if any((a.get("name") or "").lower() == v for a in i.get("aliases") or [])]
        if len(aliased) == 1:
            found = (aliased[0].get("name") or "").lower()
            break
        # The same again with accents ignored: a credit's "Bata" is
        # MusicBrainz's "Batá drum" (alias "Batá"). Only when exactly one
        # instrument fits, and MusicBrainz's own spelling is what's sent.
        fv = _fold(v)
        loose = [i for i in insts if _fold(i.get("name")) == fv]
        if len(loose) != 1:
            loose = [i for i in insts if any(_fold(a.get("name")) == fv for a in i.get("aliases") or [])]
        if len(loose) == 1:
            found = (loose[0].get("name") or "").lower()
            break
    cache[term] = found
    return found


def _fold(s):
    """Lower case with accents removed: "Batá" -> "bata"."""
    s = unicodedata.normalize("NFKD", s or "")
    return "".join(ch for ch in s if not unicodedata.combining(ch)).lower().strip()


def _instruments():
    """The remembered instrument look-ups. Misses remembered before accents
    were ignored (2026-12-07) are dropped, so each is asked once more; the
    next check saves the list with the new mark."""
    cache = _read_json(INSTRUMENT_CACHE, {})
    if cache.get(INSTRUMENT_CACHE_MARK) != INSTRUMENT_CACHE_V:
        cache = {k: v for k, v in cache.items() if v and k != INSTRUMENT_CACHE_MARK}
        cache[INSTRUMENT_CACHE_MARK] = INSTRUMENT_CACHE_V
    return cache


# --- [ HELPERS ] ------------------------------------------------------------

def _norm(s):
    """Name comparison key: accents, case, punctuation and 'The ' ignored."""
    s = unicodedata.normalize("NFKD", s or "")
    s = "".join(ch for ch in s if not unicodedata.combining(ch)).lower()
    s = re.sub(r"[^\w\s]", " ", s)
    s = re.sub(r"^the\s+", "", s.strip())
    return re.sub(r"\s+", " ", s).strip()


TITLE_STOP = {"the", "and", "of", "a", "an", "in", "on", "to", "for", "live", "vol", "volume", "edition", "deluxe",
              "remastered", "remaster", "version", "album", "de", "la", "le", "el", "los"}


def _source_elsewhere(url, album):
    """True when a confirmed credit's source link names no word of this album's
    title: the source probably describes a different release (seen live: Lee
    Oskar's "Those Sunny Days" credits confirmed against "So Much In Love")."""
    if not url:
        return False
    from urllib.parse import unquote, urlparse
    path = _norm(unquote(urlparse(url).path).replace("-", " ").replace("_", " "))
    words = [w for w in _norm(album).split() if len(w) > 2 and w not in TITLE_STOP]
    return bool(words) and not any(re.search(rf"\b{re.escape(w)}\b", path) for w in words)


def _candidate_key(c):
    """Same key as 1.x, so existing review state carries over."""
    rid = c.get("mb_recording_id")
    scope = rid if rid else c.get("mf_id")
    return f"{scope}|{c.get('name')}|{c.get('relation_type')}|{c.get('role')}"


def _read_json(path, default):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except Exception:
        return default


def _load_state():
    return _read_json(PERSONNEL_REVIEW_STATE, {})


def _save_state(state):
    """The state file is shared with 1.x. The first v2 write keeps a copy of the 1.x file."""
    PERSONNEL_REVIEW_STATE.parent.mkdir(parents=True, exist_ok=True)
    backup = PERSONNEL_REVIEW_STATE.with_name(PERSONNEL_REVIEW_STATE.stem + ".pre-v2.json")
    if PERSONNEL_REVIEW_STATE.exists() and not backup.exists():
        shutil.copy2(PERSONNEL_REVIEW_STATE, backup)
    tmp = PERSONNEL_REVIEW_STATE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=2), encoding="utf-8")
    tmp.replace(PERSONNEL_REVIEW_STATE)


def _album_log(mf_id, heading, lines, kind="success"):
    """(2026-12-13, John) A short "MusicBrainz Submit" block in the album's
    own Intelli-Tagger.log, the human-readable history other tools write to
    as well. The remediation log (JSONL) stays the record across albums.
    Never breaks the request: an album folder that's gone is skipped."""
    folder = _album_folder(mf_id)
    if not folder or not lines:
        return
    try:
        from common.mf_events import _LogWriter
        log = _LogWriter(folder, "MusicBrainz Submit")
        log.line("step", heading)
        for text in lines:   # "info" while only sent, "success" ([ok]) once on MusicBrainz
            log.line(kind, text)
        log.close(True)
    except Exception:
        pass


def _credit_log_line(c):
    """One credit as the album log says it: what, who, where on MusicBrainz."""
    rel = c["relationship"]
    what = rel.get("instrument") if rel.get("kind") == "instrument" and rel.get("instrument_known") else rel.get("label")
    what = what or c.get("role") or ""
    line = f"{what[:1].upper() + what[1:]}: {c['name']}"
    if rel.get("scope") == "work":
        bits = []
        for s in c.get("songs") or []:
            if not s.get("work"):
                continue
            did = ("track linked to its song, which already credits them" if s["link"] and not s["add"]
                   else "track linked to its song, credit added to the song" if s["link"]
                   else "credit added to the track's song")
            bits.append(f'track {s["n"]} "{s["title"]}", song "{s["song_title"]}" '
                        f"https://musicbrainz.org/work/{s['work']} ({did})")
        return line + (": " + "; ".join(bits) if bits else "")
    if c.get("track"):
        return line + f", track{'' if len(c.get('recs') or []) == 1 else 's'} {c.get('tracks')}"
    return line + ", whole release"


def _log_remediation(payload):
    entry = {"type": "personnel", "timestamp": datetime.now().isoformat(), **payload}
    REMEDIATION_LOG.parent.mkdir(parents=True, exist_ok=True)
    with open(REMEDIATION_LOG, "a", encoding="utf-8") as f:
        f.write(json.dumps(entry) + "\n")


# --- [ THE QUEUE ] ----------------------------------------------------------

def _build_queue():
    """Every queue credit, latest log line per key, still believed by Intelli-Tagger Studio's own DB.

    1.x took ~100 s here: one edges query per album (77 s) and the junk-role
    regexes rebuilt 5.3 million times (47 s). Now: one edges query, one
    library query, and each distinct role/name checked once.
    """
    if not PERSONNEL_CANDIDATE_LOG.exists():
        return [], {}
    from tools.personnel.edge_normalizer import is_junk_name, is_junk_role, load_config
    config = load_config()
    junk_role, junk_name = {}, {}

    live = {}
    for r in db_engine.execute_query("SELECT source_id, target_id, role FROM edges WHERE source_type='album'") or []:
        live.setdefault(r["source_id"], set()).add((r["target_id"], (r["role"] or "").strip().lower()))
    albums = {r["mf_id"]: r for r in db_engine.execute_query(
        "SELECT mf_id, artist_name, album_title, mb_album_id FROM library_master") or []}

    self_roles = {"primary artist", "artist", "main artist", "performer", "lead artist"}
    by_key = {}
    with open(PERSONNEL_CANDIDATE_LOG, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                c = json.loads(line)
            except Exception:
                continue
            if not in_queue(c):
                continue
            mf_id = c.get("mf_id")
            if mf_id not in albums:
                continue   # album no longer in the library (renamed, merged or removed)
            role = c.get("role") or ""
            name = c.get("name") or ""
            if role not in junk_role:
                junk_role[role] = is_junk_role(role, config)
            if name not in junk_name:
                junk_name[name] = is_junk_name(name, config)
            if junk_role[role] or junk_name[name]:
                continue
            if (c.get("relation_type") == "PERFORMED_ON" and role.strip().lower() in self_roles
                    and _norm(name) == _norm(c.get("artist"))):
                continue   # "the artist performed on their own album": MusicBrainz already knows
            if (c.get("target_id"), role.strip().lower()) not in live.get(mf_id, ()):
                continue   # deleted from Intelli-Tagger Studio's database since it was logged
            key = _candidate_key(c)
            old = by_key.get(key)
            if not old or c.get("timestamp", "") >= old.get("timestamp", ""):
                by_key[key] = c
    cands = list(by_key.values())
    _mark_discogs_track_credits(cands)
    _mark_unmatched_track_credits(cands)
    return cands, albums


def _mark_unmatched_track_credits(cands):
    """A credit Album Personnel logged as track-only (evidence_scope "track")
    but couldn't tie to a MusicBrainz recording is STILL track-only. Real bug
    (John, 2026-11-17): Discogs numbers tracks its own way ("A1", "B6"),
    which never matched MusicBrainz's positions ("1", "2"), so the recording
    ID stayed empty and this tool offered 23,124 such credits on 591 albums
    as credits for the whole release (e.g. 226 "Written-By" on one
    compilation). Marking them here sends them to "Only on some tracks",
    never to MusicBrainz as release-wide facts."""
    for c in cands:
        if c.get("evidence_scope") == "track" and not c.get("mb_recording_id") and not c.get("_tracks"):
            c["_tracks"] = (c.get("evidence_detail") or "").strip() or "not listed"


def _mark_discogs_track_credits(cands):
    """Discogs' release-level credits can carry their own "tracks" field
    ("A1 to A3", "3, 5, 11"). Album Personnel logged those as album-wide;
    the album's manifest still has the field, so read it back here and set
    c["_tracks"]. If the same person also has the same role with no track
    list, the album-wide credit stands. (2,527 of 10,854 such credits, measured
    2026-11-16.)"""
    want = {c["mf_id"] for c in cands if c.get("provenance") == "Discogs" and not c.get("mb_recording_id")}
    if not want:
        return
    from tools.personnel.discogs_personnel_engine import _strip_discogs_disambiguation
    from tools.personnel.edge_normalizer import normalize_personnel
    atoms = {}   # role text -> [(relation_type, role)]: the same split Album Personnel made,
                 # once per distinct text (the parser re-reads its config on every call)

    def split(role_text):
        if role_text not in atoms:
            with contextlib.redirect_stdout(io.StringIO()):   # it prints a DEBUG line per role
                atoms[role_text] = [(a["relation_type"], a["role"]) for a in normalize_personnel(role_text)]
        return atoms[role_text]

    folders = {}
    for r in db_engine.execute_query("SELECT mf_id, file_path FROM tracks") or []:
        if r["mf_id"] in want and r["mf_id"] not in folders:
            folders[r["mf_id"]] = Path(r["file_path"]).parent
    # Reading ~1,200 manifests and splitting their roles was 22 of this
    # build's 33 seconds (measured 2026-12-05), repeated after every change
    # to the database. Each manifest's answer is now kept on disk and reused
    # until that manifest (or performance.json, which decides how a role
    # splits) changes: only its size and date are looked at.
    def stamp(p):
        try:
            st = Path(p).stat()
            return [st.st_size, st.st_mtime_ns]
        except OSError:
            return None
    rules = stamp(Path(__file__).resolve().parent.parent / "personnel" / "performance.json")
    saved = _read_json(DISCOGS_TRACKS_CACHE, {})
    if not isinstance(saved, dict) or saved.get("version") != 1 or saved.get("rules") != rules:
        saved = {}
    old, fresh, changed = saved.get("albums") or {}, {}, False
    restricted = {}
    for mf_id, folder in folders.items():
        manifest = folder / "manifest.json"
        seen = stamp(manifest)
        if seen is None:
            continue
        hit = old.get(mf_id)
        if hit and hit.get("path") == str(manifest) and hit.get("stamp") == seen:
            fresh[mf_id] = hit
            restricted[mf_id] = {(n, rt, ro): t for n, rt, ro, t in hit["restricted"]}
            continue
        changed = True
        try:
            d = json.loads(manifest.read_text(encoding="utf-8"))
        except Exception:
            continue
        limited, whole = {}, set()
        for entry in (d.get("discogs_extraartists") or {}).get("album") or []:
            tracks = (entry.get("tracks") or "").strip()
            name = _strip_discogs_disambiguation(entry.get("name") or "")
            if not name or not entry.get("role"):
                continue
            for rel_type, role in split(entry["role"]):
                k = (name, rel_type, role)
                if tracks:
                    limited.setdefault(k, tracks)
                else:
                    whole.add(k)
        restricted[mf_id] = {k: t for k, t in limited.items() if k not in whole}
        fresh[mf_id] = {"path": str(manifest), "stamp": seen,
                        "restricted": [[*k, t] for k, t in restricted[mf_id].items()]}
    if changed or len(fresh) != len(old):
        try:
            tmp = DISCOGS_TRACKS_CACHE.with_suffix(".tmp")
            tmp.write_text(json.dumps({"version": 1, "rules": rules, "albums": fresh}), encoding="utf-8")
            os.replace(tmp, DISCOGS_TRACKS_CACHE)
        except OSError:
            pass   # only a cache: the next build reads the manifests again
    for c in cands:
        if c.get("provenance") == "Discogs" and not c.get("mb_recording_id"):
            t = restricted.get(c["mf_id"], {}).get((c.get("name"), c.get("relation_type"), c.get("role")))
            if t:
                c["_tracks"] = t


# --- [ SINGLE-TRACK CREDITS ] ------------------------------------------------
# (2026-12-07, John's backlog item of 2026-11-17.) A credit for certain tracks
# only ("guitar on 3 and 7") goes to those tracks' RECORDINGS, on the same
# MusicBrainz page the release credits use (a checkbox per track, then
# "Batch-add a relationship to recordings").
#
# Which track is which is the hard part. The audit of 2026-12-06 measured it:
#   - 24,832 of 46,479 queued credits were for single tracks.
#   - Discogs numbers tracks its own way ("A1", "2-3"), and the Discogs
#     release a credit came from is the top search hit for the album, not
#     necessarily the edition MusicBrainz has. Matching by position alone
#     pointed at a track with a different title for 96 of 1,622 sampled
#     credits (6%). So the recording ID Album Personnel stored on a credit
#     is NOT used here.
#   - Instead a Discogs track is tied to a MusicBrainz track only when their
#     TITLES agree and the answer is unambiguous. Anything else stays in
#     "Only on some tracks" with the reason.
#
# Writing credits for single tracks go one level further, to the track's song
# (see SONGS). Not sent: track credits from sources that give track numbers
# but no titles (Wikipedia, AllMusic).
SONG_KINDS = {"composer", "writer", "lyricist"}
# Recording-scope link_type IDs, read from MusicBrainz's own relationship
# dialog (John, 2026-07-09; see project_mb_contribution_tool memory).
RECORDING_LINK = {"producer": 141, "arranger": 297, "performer": 156,
                  "vocals": 149, "background": 149, "choir": 149, "instrument": 148}
TRACK_LIST_ANYCASE = re.compile(TRACK_LIST.pattern, re.I)
# A title carrying one of these names a particular version, so it only matches
# a title that says the same thing in full ("Song (live)" is not "Song").
VERSION_WORDS = re.compile(
    r"\b(live|remix(ed)?|mix|demo|acoustic|instrumental|alternate|alternative|alt|take|edit|version|"
    r"reprise|session|rehearsal|outtake|dub|mono|stereo|a cappella|acapella|karaoke|unplugged)\b")


def _is_track_credit(c):
    return bool(c.get("mb_recording_id") or c.get("_tracks")
                or TRACK_LIST.search(_role_base(c.get("role")).lower()))


def _track_spec(c):
    """The source's own words for which tracks: "A1", "3", "A1 to A3, B2"."""
    return (c.get("_tracks") or c.get("evidence_detail") or "").strip()


def _track_relationship(c, instruments):
    """A single-track credit's relationship at recording level. Whether its
    tracks can be confirmed is decided later, by the check (_match_album_tracks)."""
    plain = {**c, "_tracks": None, "role": TRACK_LIST_ANYCASE.sub(" ", c.get("role") or "")}
    rel = _release_relationship(plain, instruments)
    if not rel["sendable"]:
        return rel
    if c.get("provenance") != "Discogs":
        return _not_sendable(rel["label"], "The source gives track numbers but not track titles, so the tracks "
                             "can't be confirmed on this release.", "tracks")
    if rel["kind"] in SONG_KINDS:
        return _song_rel(rel, rel["kind"])
    rel["link_type"] = RECORDING_LINK[rel["kind"]]
    rel["scope"] = "recording"
    return rel


def _album_folder(mf_id):
    rows = db_engine.execute_query("SELECT file_path FROM tracks WHERE mf_id=? LIMIT 1", (mf_id,)) or []
    return Path(rows[0]["file_path"]).parent if rows else None


def _discogs_shape(ex, origin):
    """extract_extraartists()' answer, kept small:
    tracks [[position, title, [credited names]]], album [[name, tracks text]]."""
    from tools.personnel.discogs_personnel_engine import _strip_discogs_disambiguation as strip
    by = ex.get("by_track") or {}
    return {
        "release_id": str(ex.get("release_id") or ""), "from": origin, "at": time.time(),
        "tracks": [[p, t, sorted({strip(e.get("name") or "") for e in by.get(p) or []} - {""})]
                   for p, t in ex.get("titles") or []],
        "album": [[strip(e.get("name") or ""), (e.get("tracks") or "").strip()]
                  for e in ex.get("album") or [] if (e.get("tracks") or "").strip()],
    }


def _discogs_tracklist(mf_id, info):
    """Discogs' track titles for the release this album's credits came from, or
    None when Discogs can't be read now (nothing is kept; the next check tries
    again).

    1. The album's manifest, when it was processed since 2026-12-07 (the
       titles are stored with the credits: the same release for certain).
    2. What an earlier check fetched.
    3. Discogs itself, found the way Intelli-Tagger found it (top search hit).
       That can be a different release from the one the credits came from, so
       each credit is then confirmed against it (see _match_member, verify).
    """
    folder = _album_folder(mf_id)
    if folder:
        ex = (_read_json(folder / "manifest.json", {}) or {}).get("discogs_extraartists") or {}
        if ex.get("titles"):
            return _discogs_shape(ex, "manifest")
    cache = _read_json(DISCOGS_TRACKLISTS, {})
    if not isinstance(cache, dict):
        cache = {}
    if cache.get(mf_id):
        return cache[mf_id]
    try:
        import tools.personnel.discogs_personnel_engine   # noqa: F401  (puts Intelli-Tagger's engines folder on the path)
        import discogs_resolution_engine as dg
        release_id = dg.search_release_id(info["artist_name"], info["album_title"])
        data = dg._fetch_release_json(release_id) if release_id else None
    except Exception:
        data = None
    if not data:
        return None
    ex = dg.extract_extraartists(data) or {"release_id": str(data.get("id") or ""), "titles": []}
    shape = _discogs_shape(ex, "discogs")
    cache = _read_json(DISCOGS_TRACKLISTS, {})   # read again: the fetch took a second or two
    if not isinstance(cache, dict):
        cache = {}
    cache[mf_id] = shape
    try:
        DISCOGS_TRACKLISTS.parent.mkdir(parents=True, exist_ok=True)
        tmp = DISCOGS_TRACKLISTS.with_suffix(".tmp")
        tmp.write_text(json.dumps(cache), encoding="utf-8")
        os.replace(tmp, DISCOGS_TRACKLISTS)
    except OSError:
        pass   # only a cache
    return shape


def _title_keys(title):
    """(whole title, title without bracketed parts, names a version?) for comparing."""
    t = (title or "").replace("&", " and ")
    full = _norm(t)
    base = _norm(re.sub(r"\(.*?\)|\[.*?\]", " ", t)) or full
    return full, base, bool(VERSION_WORDS.search(full))


def _same_title(a, b, fuzzy=False):
    full_a, base_a, version_a = a
    full_b, base_b, version_b = b
    if not base_a or not base_b:
        return False
    if version_a or version_b:
        return full_a == full_b
    if base_a == base_b:
        return True
    # Spelling differences only ("Travellin'" / "Traveling"). The numbers must
    # be the same: "Part 1" and "Part 2" are nearly identical as text.
    return (fuzzy and len(base_a) >= 5 and len(base_b) >= 5
            and re.findall(r"\d+", base_a) == re.findall(r"\d+", base_b)
            and difflib.SequenceMatcher(None, base_a, base_b).ratio() >= 0.9)


def _match_tracks(discogs, mb_tracks):
    """{Discogs position (casefolded): the MusicBrainz track (dict), or why not (text)}.
    None when the two releases plainly aren't the same album: fewer than half
    of Discogs' tracks have a track of the same title on MusicBrainz."""
    theirs = [(p, t, _title_keys(t)) for p, t, _names in discogs["tracks"]]
    ours = [(_title_keys(t["title"]), _title_keys(t["rtitle"])) for t in mb_tracks]

    def hits(key, fuzzy):
        return [i for i, (a, b) in enumerate(ours) if _same_title(key, a, fuzzy) or _same_title(key, b, fuzzy)]

    exact = [hits(k, False) for _p, _t, k in theirs]
    found = {}
    for i, (pos, title, key) in enumerate(theirs):
        h = exact[i]
        if len(h) > 1:
            # The same title more than once on both releases (a reprise, two
            # takes): pair them in order, when there are as many on each side.
            twins = [j for j in range(len(theirs)) if exact[j] == h]
            if len(twins) == len(h):
                h = [h[twins.index(i)]]
        if not h:
            h = hits(key, True)
        if len(h) == 1:
            found[pos.casefold()] = h[0]
        elif h:
            found[pos.casefold()] = f"More than one track on the MusicBrainz release is called “{title}”."
        else:
            found[pos.casefold()] = f"No track on the MusicBrainz release is called “{title}”."
    matched = [v for v in found.values() if isinstance(v, int)]
    if theirs and len(matched) * 2 < len(theirs):
        return None
    # Two Discogs tracks landing on one MusicBrainz track. Fine when Discogs
    # gives them the very same title (the same track listed twice, as on a
    # CD + DVD set); otherwise neither is certain.
    titles_on = {}
    for pos, _title, key in theirs:
        v = found[pos.casefold()]
        if isinstance(v, int):
            titles_on.setdefault(v, set()).add(key[0])
    out = {}
    for pos, v in found.items():
        if isinstance(v, int):
            out[pos] = mb_tracks[v] if len(titles_on[v]) == 1 else \
                f"Two Discogs tracks match “{mb_tracks[v]['title']}” on the MusicBrainz release."
        else:
            out[pos] = v
    return out


def _expand_positions(spec, order):
    """"A1 to A3, B2" -> ["A1", "A2", "A3", "B2"], using Discogs' own track
    order. None when any part isn't in the track list."""
    index = {p.casefold(): i for i, p in enumerate(order)}
    out = []
    for part in re.split(r"\s*[,;]\s*", spec.strip()):
        if not part:
            continue
        m = re.fullmatch(r"(.+?)\s+to\s+(.+)", part, re.I)
        if m:
            a, b = index.get(m.group(1).strip().casefold()), index.get(m.group(2).strip().casefold())
            if a is None or b is None or a > b:
                return None
            out.extend(order[a:b + 1])
        elif part.casefold() in index:
            out.append(order[index[part.casefold()]])
        else:
            return None
    return list(dict.fromkeys(out)) or None


def _match_member(c, discogs, pos_map):
    """One credit -> ([MusicBrainz tracks], None) or (None, why not)."""
    spec = _track_spec(c)
    positions = _expand_positions(spec, [p for p, _t, _n in discogs["tracks"]])
    if not positions:
        return None, f"Discogs' track reference “{spec}” isn't in its track list."
    if discogs.get("from") != "manifest":
        # The release was looked up again, so it may not be the one this
        # credit came from. It counts only if it lists this person the same way.
        name = _norm(c.get("name"))
        if c.get("evidence_scope") == "track":
            names = {p.casefold(): {_norm(n) for n in ns} for p, _t, ns in discogs["tracks"]}
            same = all(name in names.get(p.casefold(), ()) for p in positions)
        else:
            same = any(_norm(n) == name and t == spec for n, t in discogs["album"])
        if not same:
            return None, "Discogs doesn't list this credit the same way any more, so its tracks can't be confirmed."
    tracks = []
    for p in positions:
        v = pos_map.get(p.casefold())
        if not isinstance(v, dict):
            return None, v or f"Discogs' track “{p}” couldn't be matched."
        tracks.append(v)
    return tracks, None


def _match_path(mf_id):
    return TRACK_MATCH_DIR / f"{mf_id}.json" if re.fullmatch(r"[0-9A-Za-z_-]{8,}", mf_id or "") else None


def _load_match(mf_id):
    path = _match_path(mf_id)
    data = _read_json(path, None) if path else None
    return data if isinstance(data, dict) else None


def _save_match(mf_id, match):
    path = _match_path(mf_id)
    if not path:
        return
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(match), encoding="utf-8")
        os.replace(tmp, path)
    except OSError:
        pass


def _match_album_tracks(mf_id, info, release, instruments, state):
    """Works out, for every single-track credit of the album that could be
    sent, which MusicBrainz tracks it is for (or why that can't be said), and
    keeps the answer for the screen. May read Discogs (one search, one release).
    -> (match, [(credit, key)] of the writing credits whose tracks were found:
    their songs are worked out next, by _settle_songs)."""
    cands, _albums_by_id = _queue()
    members = []
    for c in cands:
        if c["mf_id"] != mf_id or not _is_track_credit(c):
            continue
        if _track_relationship(c, instruments)["sendable"]:
            members.append(c)
    match = {"at": datetime.now().isoformat(), "discogs_release": "",
             "order": [t["rec"] for t in release["tracks"]],
             "tracks": {t["rec"]: [t["n"], t["title"]] for t in release["tracks"]}, "credits": {}}
    if not members:
        _save_match(mf_id, match)
        return match, []
    discogs = _discogs_tracklist(mf_id, info)
    pos_map, why_all = None, None
    if discogs is None:
        why_all = "Discogs' track list couldn't be read, so the tracks can't be confirmed. Check MusicBrainz again later."
    else:
        match["discogs_release"] = discogs.get("release_id") or ""
        pos_map = _match_tracks(discogs, release["tracks"])
        if pos_map is None:
            why_all = ("The Discogs release these credits come from doesn't have the same tracks as this "
                       "MusicBrainz release, so the tracks can't be confirmed.")
    songs = []
    for c in members:
        key = _candidate_key(c)
        tracks, why = (None, why_all) if why_all else _match_member(c, discogs, pos_map)
        match["credits"][key] = {"why": why} if why else {"recs": [t["rec"] for t in tracks], "there": []}
        if discogs is not None:   # not known either way while Discogs can't be read
            state.setdefault(key, {})["trk"] = "no" if why else "ok"
        if not why and _role_kind(c) in SONG_KINDS:
            songs.append((c, key))
    _save_match(mf_id, match)
    return match, songs


# --- [ SONGS ] ---------------------------------------------------------------
# (2026-12-13, John: "Link existing songs".) MusicBrainz's style guide puts a
# writing credit (writer, composer, lyricist) on the SONG, its "work", never
# on a recording, and at the most specific level known: a credit for certain
# tracks goes to those tracks' songs, not the release
# (https://musicbrainz.org/doc/Style/Relationships).
#
# A track reaches its song through a "recording of" link. Most tracks in the
# library have none yet (Christmas Gumbo: none of 12), so:
#   - linked to one song: the credit is added to that song;
#   - linked to several (a medley): not sent, which song is meant can't be told;
#   - not linked: MusicBrainz is searched for an EXISTING song with the
#     track's title (or an alias of it) that already credits at least one of
#     the writers Discogs gives for that track. One such song: the track is
#     linked to it, then any writer it lacks is added. Several: the one
#     crediting the most of them, or the user chooses. None: not sent.
#     A song is never created (a search that missed would make a duplicate).
# A writer the song already has is not sent again; the link alone completes
# the credit. A writer the song lacks while it credits others starts
# deselected with a note: Discogs often credits an arranger of an old song as
# its writer. "Writer" on a song MusicBrainz lists as having no lyrics is sent
# as "Composer", as the style guide says for instrumental works.
WORK_LINK = {   # kind: (link_type ID on MusicBrainz's song-artist list, dialog search terms)
    "writer": (167, ["writer", "wrote"]),
    "composer": (168, ["composer", "composed"]),
    "lyricist": (165, ["lyricist", "lyrics"]),
}
RECORDING_OF_LINK = 278   # recording-work "performance" ("recording of"), confirmed on musicbrainz.org/relationship
WRITING_TYPES = {"writer", "composer", "lyricist", "librettist"}
MAX_SONG_READS = 10        # candidate songs read in full per track (one request each)
SONG_CACHE_V = 4          # raise when what _find_songs keeps changes
# Read from live songs, 2026-12-13 ("White Christmas" has four arrangements,
# a version in an anime soundtrack and a stage musical of the same name).
# Not "based on": the original "Rudolph, the Red-Nosed Reindeer" is based on
# a book. A song with an arranger AND a disambiguation ("for voice, choir and
# orchestra, Elms") is an arrangement even without the link to its original.
DERIVED_WORK_RELS = {"arrangement", "other version", "parts", "revision of", "orchestration"}
ARRANGER_TYPES = {"arranger", "instrument arranger", "vocal arranger", "orchestrator"}
CONTAINER_WORK_TYPES = {"Musical", "Opera", "Operetta", "Song-cycle", "Suite", "Soundtrack", "Show",
                        "Audio drama", "Play", "Zarzuela", "Ballet", "Cantata", "Oratorio", "Mass"}
WHY_MEDLEY = ("The track is linked to more than one song on MusicBrainz (a medley), so which song this credit "
              "is for can't be told.")
WHY_NO_SONG = ("MusicBrainz has no song with the track's title that credits any of the track's writers, so there "
               "is no song to add the credit to. Intelli-Tagger Studio doesn't create songs.")
WHY_SONG_REFUSED = "You chose none of the songs MusicBrainz offered for the track."
WHY_SEARCH_FAILED = "MusicBrainz couldn't be searched for the track's song. Check MusicBrainz again later."
WHY_NO_LYRICS = "MusicBrainz lists the song as having no lyrics, so a lyricist credit doesn't fit it."


def _role_kind(c):
    """The relationship kind a credit's role gives, ignoring any track list in it."""
    return mb_relationship(c.get("relation_type"), TRACK_LIST_ANYCASE.sub(" ", c.get("role") or "")).get("kind")


def _song_rel(rel, kind):
    """A writing credit as a song (work) relationship of the given kind."""
    _lt, _term, label, mb_types = KINDS[kind]
    return {**rel, "kind": kind, "label": label, "mb_types": sorted(mb_types), "scope": "work",
            "link_type": WORK_LINK[kind][0], "type_term": WORK_LINK[kind][1][0], "type_terms": WORK_LINK[kind][1]}


def _artist_rels(rels):
    """MusicBrainz relationships to artists as (artist_mbid, name, credited as, type, (attributes...))."""
    return [(x["artist"].get("id"), x["artist"].get("name"), x.get("target-credit") or "",
             x.get("type"), tuple(a.lower() for a in (x.get("attributes") or [])))
            for x in rels or [] if x.get("target-type") == "artist" and x.get("artist")]


def _song(w, rels):
    """A song as kept in the match file."""
    langs = w.get("languages") or ([w["language"]] if w.get("language") else [])
    return {"id": w["id"], "title": w.get("title") or "", "dis": w.get("disambiguation") or "",
            "languages": langs, "rels": [list(r) for r in rels]}


def _song_writers(song):
    """'Irving Berlin (composer, lyricist); …' for the screen."""
    by = {}
    for _id, name, credited, typ, _a in song["rels"]:
        if typ in WRITING_TYPES:
            by.setdefault(credited or name, []).append(typ)
    return "; ".join(f"{n} ({', '.join(dict.fromkeys(t))})" for n, t in by.items())


def _names_on(song):
    """Folded names (and credited-as names) of everyone with a writing credit on the song."""
    out = set()
    for _id, name, credited, typ, _a in song["rels"]:
        if typ in WRITING_TYPES:
            out |= {_norm(name), _norm(credited)} - {""}
    return out


def _duo_on(name, song):
    """A writing team credited under one name ("Livingston & Evans"), each
    of whom the song already credits (Jay Livingston, Ray Evans): a surname
    alone counts, as the team's name gives only surnames."""
    names = _names_on(song)
    parts = [_norm(p) for p in re.split(r"\s*&\s*|\s+and\s+|\s*/\s*", name or "")]
    parts = [p for p in parts if p]
    if len(parts) < 2:
        return False
    last = {n.split()[-1] for n in names if n}
    return all(p in names or (len(p.split()) == 1 and p in last) for p in parts)


def _song_title_fits(a, b):
    """A song's title against a track's: the same, spelled a little
    differently, or split differently ("Snowman" / "Snow Man")."""
    if _same_title(a, b, fuzzy=True):
        return True
    full_a, base_a, version_a = a
    full_b, base_b, version_b = b
    if version_a or version_b:
        return full_a.replace(" ", "") == full_b.replace(" ", "")
    return bool(base_a) and base_a.replace(" ", "") == base_b.replace(" ", "")


def _find_songs(track, writers, cache):
    """Existing songs on MusicBrainz this track may be a recording of: the
    track's title (or an alias of it), crediting at least one of `writers`.
    Each with "overlap" (how many of them it credits). None when MusicBrainz
    can't be searched now."""
    wanted = {_norm(n) for n in writers} - {""}
    key = "|".join([_norm(track["title"])] + sorted(wanted))
    hit = cache.get(key)
    if hit and hit.get("v") == SONG_CACHE_V and time.time() - hit.get("at", 0) < SONG_CACHE_DAYS * 86400:
        return hit["songs"]
    title_keys = [_title_keys(track["title"]), _title_keys(track["rtitle"])]

    def esc(s):
        return (s or "").replace("\\", "\\\\").replace('"', '\\"')

    def fits(w):
        names = [w.get("title")] + [a.get("name") for a in w.get("aliases") or []]
        return any(_song_title_fits(_title_keys(n), k) for n in names if n for k in title_keys)

    # The song index knows the artists credited on each song, so the writers
    # narrow the search a lot (a title like "Silent Night" alone finds
    # hundreds of arrangements and translations).
    terms = set()
    for n in writers:   # a team's name is searched by each member's name too
        terms |= {n} | {p for p in re.split(r"\s*&\s*|\s+and\s+|\s*/\s*", n or "") if p != n}
    who = " OR ".join(f'artist:"{esc(n)}"' for n in sorted(terms) if n.strip())
    cands = {}
    for title in dict.fromkeys(t for t in (track["title"], track["rtitle"]) if t):
        q = f'work:"{esc(title)}"' + (f" AND ({who})" if who else "")
        try:
            d = _mb_get("work", {"query": q, "limit": 25})
        except Exception:
            return None
        for w in d.get("works") or []:
            if fits(w):
                cands.setdefault(w["id"], w)
    if not cands and who:
        # The title may be spelled differently there ("Frosty the Snowman" is
        # "Frosty the Snow Man" on MusicBrainz): every song of these writers,
        # compared by title the forgiving way.
        try:
            d = _mb_get("work", {"query": who, "limit": 100})
        except Exception:
            return None
        for w in d.get("works") or []:
            if fits(w):
                cands.setdefault(w["id"], w)
    songs, queue, read = [], list(cands), set()
    while queue and len(read) < MAX_SONG_READS:
        wid = queue.pop(0)
        if wid in read:
            continue
        read.add(wid)
        try:   # the search answer doesn't carry the song's credits: read them
            full = _mb_get(f"work/{wid}", {"inc": "artist-rels+aliases+work-rels"})
        except Exception:
            return None
        s = _song(full, _artist_rels(full.get("relations")))
        s["overlap"] = sum(1 for n in writers if _norm(n) in _names_on(s) or _duo_on(n, s))
        # A version made from another song (an arrangement, "other version"),
        # a part of a bigger work, or a whole show: a recording of the song
        # itself belongs to the original. Its original, when it has the same
        # title, is read too: it may not be among the search's answers.
        made_from = [x["work"] for x in full.get("relations") or []
                     if x.get("target-type") == "work" and x.get("direction") == "backward"
                     and x.get("type") in DERIVED_WORK_RELS and x.get("work")]
        s["derived"] = (full.get("type") in CONTAINER_WORK_TYPES or bool(made_from)
                        or bool(s["dis"] and any(r[3] in ARRANGER_TYPES for r in s["rels"])))
        for p in made_from:
            if p.get("id") and p["id"] not in read and fits(p):
                queue.insert(0, p["id"])
        if not s["overlap"]:
            continue
        # The track's own title is the song's main title (not only an alias):
        # an English recording of "Silent Night" belongs to the English song,
        # not to "Stille Nacht" which has "Silent Night" as an alias.
        s["main"] = any(_song_title_fits(_title_keys(full.get("title")), k) for k in title_keys)
        songs.append(s)
    cache[key] = {"at": time.time(), "v": SONG_CACHE_V, "songs": songs}
    return songs


def _pick_song(found):
    """('one', song) | ('pick', [songs to choose from]) for one track's
    candidate songs (see _find_songs), by MusicBrainz's own logic: the
    original song, under the track's own title, crediting the most of the
    track's writers. Ties go to the user; a derived version is never linked
    without the user choosing it."""
    pool = [s for s in found if not s["derived"]]
    if not pool:
        return "pick", found
    if any(s["main"] for s in pool):
        pool = [s for s in pool if s["main"]]
    pool.sort(key=lambda s: -s["overlap"])
    if len(pool) == 1 or pool[0]["overlap"] > pool[1]["overlap"]:
        return "one", pool[0]
    return "pick", [s for s in pool if s["overlap"] == pool[0]["overlap"]]


def _settle_songs(mf_id, match, release, songs, state):
    """Generator (progress for the check). For each writing credit whose tracks
    were found: the song of each of its tracks, and whether the track still
    has to be linked to it. Fills match["songs"] {rec: {...}} and match["works"]
    {work id: song}, and per credit "song" {rec: work id}, "link" [recs to link],
    "pick" [recs whose song the user still has to choose], or "why"."""
    writers = {}   # rec -> names Discogs credits as writing that track
    for c, key in songs:
        for r in match["credits"][key].get("recs") or []:
            writers.setdefault(r, set()).add(c.get("name") or "")
    tracks = {t["rec"]: t for t in release["tracks"]}
    match["songs"], match["works"] = {}, {}
    todo = []
    for r in writers:
        linked = release["works_by_rec"].get(r) or []
        if len(linked) == 1:
            match["works"][linked[0]["id"]] = linked[0]
            match["songs"][r] = {"mode": "on", "work": linked[0]["id"]}
        elif linked:
            match["songs"][r] = {"mode": "none", "why": WHY_MEDLEY}
        else:
            todo.append(r)
    cache = _read_json(SONG_CACHE, {})
    if not isinstance(cache, dict):
        cache = {}
    for i, r in enumerate(todo, 1):
        yield signal("progress", percent=22 + int(16 * i / len(todo)),
                     label=f"Looking for the tracks' songs on MusicBrainz, {i} of {len(todo)}")
        found = _find_songs(tracks[r], writers[r], cache)
        if found is None:
            match["songs"][r] = {"mode": "none", "why": WHY_SEARCH_FAILED}
            continue
        for s in found:
            match["works"][s["id"]] = s
        chosen = (state.get(f"song|{mf_id}|{r}") or {}).get("work")
        if chosen == "none":
            match["songs"][r] = {"mode": "none", "why": WHY_SONG_REFUSED}
        elif chosen and any(s["id"] == chosen for s in found):
            match["songs"][r] = {"mode": "link", "work": chosen, "chosen": True}
        elif not found:
            match["songs"][r] = {"mode": "none", "why": WHY_NO_SONG}
        else:
            how, got = _pick_song(found)
            if how == "one":
                match["songs"][r] = {"mode": "link", "work": got["id"]}
            else:
                # Equally good (often a duplicate on MusicBrainz), or only
                # arrangements fit: the user chooses; nothing is guessed.
                match["songs"][r] = {"mode": "pick", "options": [s["id"] for s in got]}
    try:
        SONG_CACHE.parent.mkdir(parents=True, exist_ok=True)
        tmp = SONG_CACHE.with_suffix(".tmp")
        tmp.write_text(json.dumps(cache), encoding="utf-8")
        os.replace(tmp, SONG_CACHE)
    except OSError:
        pass   # only a cache

    for c, key in songs:
        m = match["credits"][key]
        for f in ("song", "link", "pick", "kind", "why"):
            m.pop(f, None)
        recs = m.get("recs") or []
        why = next((match["songs"][r]["why"] for r in recs if match["songs"][r]["mode"] == "none"), None)
        kind = _role_kind(c)
        if not why:
            m["song"] = {r: match["songs"][r]["work"] for r in recs if match["songs"][r].get("work")}
            m["link"] = [r for r in recs if match["songs"][r]["mode"] == "link"]
            m["pick"] = [r for r in recs if match["songs"][r]["mode"] == "pick"]
            works = [match["works"][w] for w in dict.fromkeys(m["song"].values())]
            silent = [w for w in works if w["languages"] == ["zxx"]]
            if kind == "lyricist" and silent:
                why = WHY_NO_LYRICS
            elif kind == "writer" and works and len(silent) == len(works) and not m["pick"]:
                m["kind"] = "composer"
        if why:
            m["why"] = why
            m["show"] = recs   # its tracks are still named on screen
        state.setdefault(key, {})["trk"] = "no" if why else "ok"


def _song_check(c, mbid, match, key):
    """The MusicBrainz check of one writing credit, track by track.
    -> (exact | others | None, what MusicBrainz has, recs fully there).
    A track counts as there when it is linked to its song and the song credits
    this person. 'others': a song credits other writers but not this person."""
    m = (match.get("credits") or {}).get(key) or {}
    recs, link = m.get("recs") or [], set(m.get("link") or [])
    there, on_song, others = [], [], []
    for r in recs:
        song = (match.get("works") or {}).get((m.get("song") or {}).get(r))
        if not song:
            continue   # its song is still to be chosen
        rels = [(a, n, cr, t, tuple(at)) for a, n, cr, t, at in song["rels"]]
        if _on_musicbrainz(c, mbid, rels)[0] == "exact" or _duo_on(c["name"], song):
            # Credited on the song already: done if the track is linked to
            # it, otherwise the link is all that's left to send.
            (on_song if r in link else there).append(r)
        elif _names_on(song):
            others.append(f"“{song['title']}” credits {_song_writers(song)}")
    m["there"], m["on_song"] = there, on_song
    if recs and len(there) == len(recs):
        return "exact", None, there
    if others:
        return "others", "; ".join(dict.fromkeys(others)), there
    return None, None, there


def _queue_key():
    def stamp(p):
        try:
            s = Path(p).stat()
            return (s.st_size, s.st_mtime_ns)
        except OSError:
            return None
    return (stamp(PERSONNEL_CANDIDATE_LOG), stamp(config_handler.DB_PATH))


def _queue_cache():
    return current_app.extensions.setdefault("mbs_queue", {"lock": threading.Lock()})


def _queue_ready():
    """True when the queue in memory is still current, so nothing has to be rebuilt."""
    return _queue_cache().get("key") == _queue_key()


def _queue():
    """Cached across requests until the log or the database changes (this file is
    re-executed on every request, so the cache lives on the Flask app).
    One build at a time: a second request waits for the first build
    instead of starting its own (2026-12-05)."""
    cache = _queue_cache()
    with cache["lock"]:
        key = _queue_key()
        if cache.get("key") != key:
            cands, albums = _build_queue()
            cache.update(key=key, cands=cands, albums=albums)
        return cache["cands"], cache["albums"]


def _status(c, state):
    """pending | dismissed | sent | submitted | on_mb (1.x 'submitted'/'dismissed' carry over)."""
    st = (state.get(_candidate_key(c)) or {}).get("status")
    return st if st in ("dismissed", "sent", "submitted", "on_mb") else "pending"


# --- [ DISPATCH ] -----------------------------------------------------------

def run_logic(action, tools_dir, env_path):
    actions = {
        "albums": _albums, "album": _album, "check": _check, "set_credit": _set_credit,
        "set_artist": _set_artist, "set_song": _set_song, "skip_album": _skip_album, "batch": _batch,
        "batch_status": _batch_status, "batch_done": _batch_done, "stats": _stats,
    }
    fn = actions.get(action)
    if not fn:
        return jsonify({"status": "error", "message": f"Unknown action: {action}"}), 400
    return fn()


# --- [ YOUR MUSICBRAINZ STATS ] ---------------------------------------------
# (John, 2026-12-16) The panel's opening text ends with the user's own
# MusicBrainz numbers: edits and added entities, read from their public
# profile page (musicbrainz.org/user/<name>). The edit list itself needs a
# login, the profile doesn't. The user name is MB_USERNAME in Settings; with
# none, nothing is shown. The web service has no editor statistics, so this
# reads the page's "statistics" tables, through mb_client so it keeps to
# MusicBrainz's shared pace.

STATS_CACHE_SECONDS = 600
_stats_cache = {}       # user name -> (time read, result)
SITE_CACHE_SECONDS = 6 * 3600     # MusicBrainz updates its site statistics daily
_site_cache = {}        # {"at": time read, "editors": int, "applied": int}

# "Your contributions place you in the top N%" (John, 2026-12-16).
# MusicBrainz publishes no rank below its top 25, so this is a guaranteed
# limit, not an estimate: if everyone ranked above you has at least your
# applied edits, there can be at most (all applied edits / yours) of them.
# Divided by the number of editors who have ever edited, that is the worst
# your percentage can be; the real one is better. Rounded UP, never down.


class _StatsTables(HTMLParser):
    """{table heading: [(row label, value), ...]} for each table.statistics."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.tables, self._table, self._cell, self._row, self._text = {}, None, None, [], ""

    def handle_starttag(self, tag, attrs):
        if tag == "table" and "statistics" in (dict(attrs).get("class") or "").split():
            self._table = []
        elif self._table is not None and tag in ("th", "td"):
            self._cell, self._text = tag, ""
        elif self._table is not None and tag == "tr":
            self._row = []

    def handle_data(self, data):
        if self._cell:
            self._text += data

    def handle_endtag(self, tag):
        if self._table is None:
            return
        if tag in ("th", "td") and self._cell:
            self._row.append(" ".join(self._text.split()))
            self._cell = None
        elif tag == "tr" and self._row:
            self._table.append(self._row)
            self._row = []
        elif tag == "table":
            rows = self._table
            self._table = None
            if rows and rows[0]:
                self.tables[rows[0][0]] = [tuple(r[:2]) for r in rows[1:] if len(r) == 2]


def _site_totals():
    """{"editors": accounts that have edited, "applied": all applied edits}
    from musicbrainz.org/statistics, or None if it can't be read."""
    if _site_cache and time.time() - _site_cache["at"] < SITE_CACHE_SECONDS:
        return _site_cache
    from common import mb_client
    try:
        page = mb_client.get("https://musicbrainz.org/statistics", headers={"Accept": "text/html"}, timeout=20).text
    except Exception as e:
        print(f"[musicbrainz_submit] site statistics couldn't be read: {e}")
        return None

    def figure(label):
        m = re.search(r">\s*" + re.escape(label) + r"\s*</th>\s*<td>\s*([\d,]+)", page)
        return int(m.group(1).replace(",", "")) if m else None

    editors, applied = figure("who edit:"), figure("Applied:")
    if not editors or not applied:
        print("[musicbrainz_submit] site statistics page didn't have the expected figures")
        return None
    _site_cache.update(at=time.time(), editors=editors, applied=applied)
    return _site_cache


def _top_percent(mine):
    """The worst your "top N%" can be (see above), rounded up to 0.1, or None."""
    site = _site_totals()
    if not site or mine <= 0:
        return None
    pct = site["applied"] / mine / site["editors"] * 100
    if pct >= 100:
        return None
    return math.ceil(pct * 10) / 10


def _stats():
    """The user's MusicBrainz edit and added-entity counts, or {"user": ""}
    when no user name is set. Read at most every 10 minutes."""
    name = (os.getenv("MB_USERNAME") or "").strip()
    if not name:
        return jsonify({"status": "success", "user": ""})
    hit = _stats_cache.get(name)
    if hit and time.time() - hit[0] < STATS_CACHE_SECONDS:
        return jsonify(hit[1])
    from common import mb_client
    try:
        res = mb_client.get(f"https://musicbrainz.org/user/{quote(name, safe='')}",
                            headers={"Accept": "text/html"}, timeout=20)
        parser = _StatsTables()
        parser.feed(res.text)
    except Exception as e:
        status = getattr(getattr(e, "response", None), "status_code", None)
        why = (f"MusicBrainz has no user called \u201c{name}\u201d. Check the name in Settings."
               if status == 404 else f"MusicBrainz couldn't be reached ({e}).")
        return jsonify({"status": "error", "message": why}), 502
    edits = dict(parser.tables.get("Edits") or [])
    added = parser.tables.get("Added entities") or []
    if not edits:
        return jsonify({"status": "error", "message": "MusicBrainz's profile page didn't list any edit statistics."}), 502
    try:
        mine = int(edits.get("Total applied", "0").replace(",", ""))
    except ValueError:
        mine = 0
    result = {"status": "success", "user": name, "read_at": datetime.now().isoformat(timespec="seconds"),
              "edits": edits, "added": added, "top_percent": _top_percent(mine)}
    _stats_cache[name] = (time.time(), result)
    return jsonify(result)


# --- [ ALBUM LIST ] ---------------------------------------------------------

def _albums():
    """The album list. With {"quick": true}, when the queue has to be rebuilt
    first (the database or the log changed: several seconds, sometimes far
    longer), the list as it was last shown comes back at once, marked
    "fresh": false; the screen shows it and then asks again without
    "quick", which waits for the rebuild. (John's report, 2026-12-05: the
    panel sat on "Loading the albums" for a long time. Measured: the wait
    was this rebuild, not the size of the list.)"""
    data = request.get_json(silent=True) or {}
    if data.get("quick") and not _queue_ready():
        snap = _read_json(ALBUMS_SNAPSHOT, {})
        rows = snap.get("albums") if isinstance(snap, dict) else None
        if not isinstance(rows, list):
            return jsonify({"status": "ok", "albums": [], "credits": 0, "fresh": False, "as_of": None})
        return jsonify({"status": "ok", "albums": rows, "credits": snap.get("credits", 0),
                        "fresh": False, "as_of": snap.get("as_of")})
    cands, albums = _queue()
    state = _load_state()
    instruments = _instruments()
    sendable = {}   # each distinct relationship text is worked out once, not once per credit
    is_track = {}   # same for "is this a single-track credit?"
    counted = set()
    writers = _track_writers(cands)
    out = {}
    for c in cands:
        mf = c["mf_id"]
        a = out.get(mf)
        if a is None:
            info = albums[mf]
            a = out[mf] = {"mf_id": mf, "artist": info["artist_name"], "album": info["album_title"],
                           "to_send": 0, "waiting": 0, "newest": "", "has_release": bool(info["mb_album_id"]),
                           "skipped": (state.get(f"album|{mf}") or {}).get("status") == "skipped",
                           "checked": bool((state.get(f"album|{mf}") or {}).get("checked_at"))}
        a["newest"] = max(a["newest"], c.get("timestamp", ""))
        st = _status(c, state)
        if st not in ("sent", "pending"):
            continue
        tk = (c.get("role"), bool(c.get("mb_recording_id")), bool(c.get("_tracks")))
        if tk not in is_track:
            is_track[tk] = _is_track_credit(c)
        unit = None
        if is_track[tk]:
            # Single-track credits: the screen shows one line per person and
            # role, however many tracks, so that is what is counted. Ones the
            # album's check couldn't tie to a track are left out.
            if (state.get(_candidate_key(c)) or {}).get("trk") == "no":
                continue
            unit = (st, mf, c.get("name"), c.get("relation_type"), c.get("role"))
            if unit in counted:
                continue
        if st == "sent":
            a["waiting"] += 1
        else:
            k = (c.get("relation_type"), c.get("role"), c.get("_tracks"), is_track[tk],
                 c.get("provenance") if is_track[tk] else None)
            if k not in sendable:
                sendable[k] = _relationship(c, instruments)["sendable"]
            if not sendable[k]:
                continue
            if not is_track[tk] and _norm(c.get("name")) in writers.get(mf, ()) and _role_kind(c) in SONG_KINDS:
                continue   # goes on the songs instead (see _track_writers)
            a["to_send"] += 1
        if unit:
            counted.add(unit)
    rows = [a for a in out.values() if a["has_release"] and (a["to_send"] or a["waiting"])]
    credits = sum(a["to_send"] for a in rows if not a["skipped"])
    # The Dashboard's backlog tile shows this count, with its date, without
    # building the queue itself (that takes ~100 s).
    as_of = datetime.now().isoformat(timespec="seconds")
    try:
        summary = PERSONNEL_CANDIDATE_LOG.parent / "submit_summary.json"
        tmp = summary.with_suffix(".tmp")
        tmp.write_text(json.dumps({"credits": credits, "albums": sum(1 for a in rows if a["to_send"] and not a["skipped"]),
                                   "as_of": as_of}), encoding="utf-8")
        os.replace(tmp, summary)
        # The list itself, for the next visit's quick answer (see the docstring).
        tmp = ALBUMS_SNAPSHOT.with_suffix(".tmp")
        tmp.write_text(json.dumps({"albums": rows, "credits": credits, "as_of": as_of}), encoding="utf-8")
        os.replace(tmp, ALBUMS_SNAPSHOT)
    except OSError:
        pass
    return jsonify({"status": "ok", "albums": rows, "credits": credits, "fresh": True, "as_of": as_of})


# --- [ ONE ALBUM ] ----------------------------------------------------------

WHY_LEVEL = ("Discogs gives this person's writing credits track by track, so they go on those tracks' songs "
             "instead of the whole release (MusicBrainz's style guide: use the most specific level known).")


def _track_writers(cands, mf_id=None):
    """{mf_id: {names}} of the people Discogs credits with writing certain
    tracks. A whole-release writing credit for one of them (AllMusic's
    "Composer", say) is not sent: MusicBrainz's style guide asks for the most
    specific level known and no redundant credits, and on a compilation a
    release-wide "Composer" is wrong for every track they didn't write."""
    kinds, out = {}, {}
    for c in cands:
        if (mf_id and c["mf_id"] != mf_id) or c.get("provenance") != "Discogs":
            continue
        rk = (c.get("relation_type"), c.get("role"))
        if rk not in kinds:
            kinds[rk] = _role_kind(c)
        if kinds[rk] in SONG_KINDS and _is_track_credit(c):
            out.setdefault(c["mf_id"], set()).add(_norm(c.get("name")))
    return out


def _relationship(c, instruments):
    """What a credit becomes on MusicBrainz: a release relationship, or for a
    single-track credit a recording relationship."""
    if _is_track_credit(c):
        return _track_relationship(c, instruments)
    return _release_relationship(c, instruments)


def _release_relationship(c, instruments):
    """mb_relationship plus what's known about MusicBrainz's instrument names."""
    rel = mb_relationship(c.get("relation_type"), c.get("role"), c.get("_tracks"))
    if rel["sendable"] and rel["kind"] == "instrument" and rel["instrument"] in instruments:
        mb_name = instruments[rel["instrument"]]
        if not mb_name:
            return _not_sendable(rel["label"], f"MusicBrainz has no instrument called “{rel['label']}”.", "instrument")
        rel["instrument"] = mb_name
        rel["instrument_known"] = True
    return rel


def _album_credits(mf_id, state):
    """The album's credits as the screen's rows.

    A release credit is one row. Single-track credits are logged one per
    track, so they are gathered: one row per person and relationship, with
    "keys" (every logged credit in it) and, once the album has been checked,
    "recs" (the recordings still to send to) and "track_list" (their numbers
    and titles). "track_pending" means the tracks haven't been worked out yet.
    """
    cands, albums = _queue()
    info = albums.get(mf_id)
    if not info:
        return None, []
    instruments = _instruments()
    match = _load_match(mf_id) or {}
    matched = match.get("credits") or {}
    song_writers = _track_writers(cands, mf_id).get(mf_id, set())
    rows, groups = [], {}
    for c in cands:
        if c["mf_id"] != mf_id:
            continue
        key = _candidate_key(c)
        rel = _relationship(c, instruments)
        own = state.get(key) or {}
        status = _status(c, state)
        if not _is_track_credit(c):
            if rel["sendable"] and rel["kind"] in SONG_KINDS and _norm(c.get("name")) in song_writers:
                rel = _not_sendable(rel["label"], WHY_LEVEL, "level")
            rows.append({
                "key": key, "keys": [key], "name": c.get("name"), "role": c.get("role"),
                "source": SOURCE_LABEL.get(c.get("provenance"), c.get("provenance")),
                "provenance": c.get("provenance"),
                "verification_tier": c.get("verification_tier"),
                "verified_source_url": c.get("verified_source_url"),
                "source_elsewhere": _source_elsewhere(c.get("verified_source_url"), info["album_title"]),
                "track": False,
                "tracks": None,
                "relationship": rel,
                "status": status,
                "artist_mbid": own.get("artist_mbid") or c.get("mb_target_mbid"),
                "artist_name": own.get("artist_name"),
                "artist_chosen": bool(own.get("artist_mbid")),
                "artist_match": own.get("artist_match"),
                "mb_check": own.get("mb_check"),
                "mb_has": own.get("mb_has"),
                "timestamp": c.get("timestamp"),
            })
            continue

        m = matched.get(key)
        pending, recs = False, []
        if rel["sendable"]:
            if m is None or (rel.get("scope") == "work" and "song" not in m and not m.get("why")):
                pending = True          # the album hasn't been checked since this credit arrived
            elif m.get("why"):
                rel = _not_sendable(rel["label"], m["why"], "tracks")
            else:
                if m.get("kind"):       # "Writer" on a song without lyrics goes as "Composer"
                    rel = {**_song_rel(rel, m["kind"]), "credited_kind": rel["label"]}
                there = set(m.get("there") or []) if status in ("pending", "dismissed") else set()
                recs = [r for r in m.get("recs") or [] if r not in there]
        show = (m or {}).get("show") if m and m.get("why") else None
        # Selected and deselected credits of one person share a row (its
        # checkbox is on when any of them is still to send).
        phase = "open" if status in ("pending", "dismissed") else status
        gk = (c.get("name"), rel.get("label"), rel.get("instrument"), rel["sendable"], rel.get("reason"), phase, pending)
        g = groups.get(gk)
        if g is None:
            gid = "trk|" + hashlib.sha1("\x1f".join(str(x) for x in (mf_id,) + gk).encode("utf-8")).hexdigest()[:20]
            g = groups[gk] = {
                "key": gid, "keys": [], "name": c.get("name"), "role": c.get("role"),
                "source": SOURCE_LABEL.get(c.get("provenance"), c.get("provenance")),
                "provenance": c.get("provenance"),
                "verification_tier": None, "verified_source_url": None, "source_elsewhere": False,
                "track": True, "track_pending": pending, "tracks": None, "track_list": [],
                "recs": [], "_specs": [], "_show": [], "_show_all": True,
                # Writing credits: each track's song, and what is left to send.
                "_song": {}, "_link": set(), "_on_song": set(), "_pick": set(),
                "discogs_release": match.get("discogs_release") or "",
                "relationship": rel,
                "status": status,
                "artist_mbid": None, "artist_name": None, "artist_chosen": False, "artist_match": None,
                "mb_check": None, "mb_has": None,
                "timestamp": c.get("timestamp"),
            }
            rows.append(g)
        g["keys"].append(key)
        if status == "pending":
            g["status"] = "pending"
        g["recs"].extend(r for r in recs if r not in g["recs"])
        if recs and rel.get("scope") == "work":
            g["_song"].update({r: w for r, w in (m.get("song") or {}).items() if r in recs})
            g["_link"].update(r for r in m.get("link") or [] if r in recs)
            g["_on_song"].update(r for r in m.get("on_song") or [] if r in recs)
            g["_pick"].update(r for r in m.get("pick") or [] if r in recs)
        if show:
            g["_show"].extend(r for r in show if r not in g["_show"])
        else:
            g["_show_all"] = False
        spec = _track_spec(c)
        if spec and spec not in g["_specs"]:
            g["_specs"].append(spec)
        if not g["artist_mbid"] and (own.get("artist_mbid") or c.get("mb_target_mbid")):
            g["artist_mbid"] = own.get("artist_mbid") or c.get("mb_target_mbid")
            g["artist_name"] = own.get("artist_name")
            g["artist_chosen"] = bool(own.get("artist_mbid"))
        if not g["artist_match"] and own.get("artist_match"):
            g["artist_match"] = own["artist_match"]
        if own.get("mb_check") in ("similar", "others") or (own.get("mb_check") and not g["mb_check"]):
            g["mb_check"], g["mb_has"] = own.get("mb_check"), own.get("mb_has")

    order = {r: i for i, r in enumerate(match.get("order") or [])}
    names = match.get("tracks") or {}
    for g in groups.values():
        specs = g.pop("_specs")
        g["recs"].sort(key=lambda r: order.get(r, 1e9))
        # A credit that isn't sent names its tracks only when every one was matched.
        show = g.pop("_show")
        listed = g["recs"] or (sorted(show, key=lambda r: order.get(r, 1e9)) if g.pop("_show_all") else [])
        g.pop("_show_all", None)
        g["track_list"] = [{"n": (names.get(r) or ["?", ""])[0], "title": (names.get(r) or ["?", ""])[1]}
                           for r in listed]
        # MusicBrainz's own track numbers once matched; the source's words until then.
        g["tracks"] = ", ".join(t["n"] for t in g["track_list"]) if g["recs"] else "; ".join(specs)
        # Writing credits: per track, its song and what sending does there
        # ("link": link the track to it; "add": add this writer to it), and
        # the tracks whose song the user has to choose ("pick").
        song, link, on_song, pick = g.pop("_song"), g.pop("_link"), g.pop("_on_song"), g.pop("_pick")
        if g["relationship"].get("scope") == "work":
            works = match.get("works") or {}
            g["songs"] = []
            for r in g["recs"]:
                n, title = names.get(r) or ["?", ""]
                s = works.get(song.get(r)) or {}
                g["songs"].append({"rec": r, "n": n, "title": title, "work": s.get("id"),
                                   "song_title": s.get("title"), "dis": s.get("dis"),
                                   "writers": _song_writers(s) if s else "",
                                   "link": r in link, "add": r not in on_song, "pick": r in pick,
                                   "options": [{"id": w, "title": works[w]["title"], "dis": works[w]["dis"],
                                                "writers": _song_writers(works[w])}
                                               for w in ((match.get("songs") or {}).get(r) or {}).get("options") or []
                                               if w in works] if r in pick else []})
            g["song_pick"] = any(x["pick"] for x in g["songs"])
            # Every song already credits this writer: only the tracks' links
            # are sent, so no MusicBrainz artist is needed (a team name such
            # as "Livingston & Evans" has none).
            g["link_only"] = bool(g["songs"]) and all(x["link"] and not x["add"] for x in g["songs"])
    rows.sort(key=lambda r: (r["relationship"].get("label") or "", _norm(r["name"])))
    return info, rows


def _album():
    data = request.get_json(silent=True) or {}
    state = _load_state()
    info, rows = _album_credits(data.get("mf_id"), state)
    if not info:
        return jsonify({"status": "error", "message": "That album isn't in the queue any more."}), 404
    album_state = state.get(f"album|{info['mf_id']}") or {}
    return jsonify({"status": "ok", "album": {
        "mf_id": info["mf_id"], "artist": info["artist_name"], "album": info["album_title"],
        "release": info["mb_album_id"], "checked_at": album_state.get("checked_at"),
        "skipped": album_state.get("status") == "skipped"}, "credits": rows})


# --- [ MUSICBRAINZ CHECK ] --------------------------------------------------

def _mb_get(path, params):
    from common import mb_client
    res = mb_client.get(path, params=params, timeout=30)
    return res.json()


def _read_release(release_id):
    """One read of the release from MusicBrainz.

    "found":   every artist relationship at release, track (recording) and song
               (work) level: (artist_mbid, name, credited as, type, (attributes...)).
    "release": the release-level ones only.
    "by_rec":  {recording id: that recording's own}.
    "tracks":  [{"rec", "n", "title", "rtitle"}] in order ("n" is the track
               number as MusicBrainz shows it, with the disc when there are several).
    "works_by_rec": {recording id: [songs it is a recording of]} (see _song).
    """
    d = _mb_get(f"release/{release_id}", {
        "inc": "artist-rels+recordings+recording-level-rels+work-rels+work-level-rels+artist-credits"})

    take = _artist_rels
    release = take(d.get("relations"))
    found, by_rec, tracks, works_by_rec = list(release), {}, [], {}
    media = d.get("media") or []
    for medium in media:
        for track in medium.get("tracks") or []:
            rec = track.get("recording") or {}
            own = take(rec.get("relations"))
            found.extend(own)
            songs = []
            for x in rec.get("relations") or []:
                if x.get("target-type") == "work" and x.get("work"):
                    found.extend(take(x["work"].get("relations")))
                    if x["work"].get("id") and x.get("type") == "performance":   # "recording of"
                        songs.append(_song(x["work"], take(x["work"].get("relations"))))
            if not rec.get("id"):
                continue
            by_rec.setdefault(rec["id"], []).extend(own)
            works_by_rec.setdefault(rec["id"], [])
            for s in songs:
                if all(s["id"] != o["id"] for o in works_by_rec[rec["id"]]):
                    works_by_rec[rec["id"]].append(s)
            number = str(track.get("number") or track.get("position") or "")
            tracks.append({"rec": rec["id"],
                           "n": f"{medium.get('position')}.{number}" if len(media) > 1 else number,
                           "title": track.get("title") or "", "rtitle": rec.get("title") or ""})
    return {"found": found, "release": release, "by_rec": by_rec, "tracks": tracks, "works_by_rec": works_by_rec}


def _on_musicbrainz(credit, mbid, found):
    """('exact' | 'similar' | None, what MusicBrainz has). 'similar' = same person
    already credited in a related way that doesn't clearly match (e.g. organ
    where we have keyboards)."""
    rel = credit["relationship"]
    want = set(rel["mb_types"])
    name = _norm(credit["name"])
    similar = set()
    for a_id, a_name, credited, typ, attrs in found:
        same_person = (mbid and a_id == mbid) or name in (_norm(a_name), _norm(credited))
        if not same_person:
            continue
        has = f"{typ}: {', '.join(attrs)}" if attrs else typ
        if typ in want:
            if rel["kind"] == "instrument":
                inst = rel["instrument"]
                if any(a == inst or a.startswith(inst + " (") or inst.startswith(a + " (") for a in attrs):
                    return "exact", has
                similar.add(has)
            elif rel["kind"] in VOCAL_TYPE:
                if any(rel["kind"] in a for a in attrs):
                    return "exact", has
                similar.add(has)
            else:
                return "exact", has
        elif typ in ("instrument", "vocal", "performer") and rel["kind"] in ("instrument", "vocals", "background", "choir", "performer"):
            similar.add(has)
    return ("similar", "; ".join(sorted(similar))) if similar else (None, None)


def _cache_fresh(hit):
    """A cached artist match that can still be used. Matches the user had to
    choose from, saved before every same-name artist was offered (no "v"),
    are looked up again."""
    if not hit or time.time() - hit.get("at", 0) >= ARTIST_CACHE_DAYS * 86400:
        return False
    return hit.get("v") == ARTIST_CACHE_VERSION or hit.get("status") not in ("ambiguous", "loose")


def _match_artist(name, cache):
    """MusicBrainz artist for a credited name. 'exact' only when exactly one artist
    scores 100 with this exact name (or alias); otherwise the user chooses."""
    key = _norm(name)
    hit = cache.get(key)
    if _cache_fresh(hit):
        return hit
    q = name.replace("\\", "\\\\").replace('"', '\\"')
    try:
        # 100 is the most MusicBrainz gives in one answer. It was 5, which hid
        # artists from the user's choice (John, 2026-12-07: "Dave Palmer" has
        # 8 or more entries and the right one wasn't offered).
        d = _mb_get("artist", {"query": f'artist:"{q}" OR alias:"{q}"', "limit": 100})
    except Exception:
        return {"status": "error", "options": []}
    options = []
    for a in d.get("artists") or []:
        names = {_norm(a.get("name"))} | {_norm(x.get("name")) for x in a.get("aliases") or []}
        options.append({"mbid": a.get("id"), "name": a.get("name"), "score": a.get("score"),
                        "disambiguation": a.get("disambiguation") or "", "country": a.get("country") or "",
                        "same_name": key in names})
    # "Perfect match" = exactly one result whose name or alias IS this name.
    # MusicBrainz's score ranks results against each other, so a real exact
    # name can score under 100 when a band name containing it ranks higher
    # (seen live: "Frank Gambale" vs "Frank Gambale All Star Band").
    exact = [o for o in options if o["same_name"]]
    status = "exact" if len(exact) == 1 else ("ambiguous" if len(exact) > 1 else ("loose" if options else "none"))
    # Offered to the user: EVERY artist with this name, plus the first few
    # near matches (a name that only contains this one, e.g. a band).
    offered, near = [], 0
    for o in options:
        if not o["same_name"]:
            near += 1
            if near > NEAR_MATCH_OPTIONS:
                continue
        offered.append(o)
    hit = {"status": status, "mbid": exact[0]["mbid"] if status == "exact" else None,
           "name": exact[0]["name"] if status == "exact" else None, "options": offered,
           "at": time.time(), "v": ARTIST_CACHE_VERSION}
    cache[key] = hit
    return hit


def _check():
    """NDJSON stream: read the release from MusicBrainz, settle each credit
    (already there / now there / needs checking), match artists."""
    data = request.get_json(silent=True) or {}
    mf_id = data.get("mf_id")
    lock = current_app.extensions.setdefault("mbs_check_lock", threading.Lock())
    if not lock.acquire(blocking=False):
        return jsonify({"status": "error", "message": "MusicBrainz is already being checked."}), 409

    def gen():
        try:
            yield from _check_stream(mf_id)
        except Exception as e:
            # Anything unexpected is said on screen. Without this the stream
            # was simply cut, which the screen could only call "network error".
            import traceback
            traceback.print_exc()
            yield event("error", f"The check stopped because of a problem in Intelli-Tagger Studio: {type(e).__name__}: {e}")
        finally:
            lock.release()
    return Response(stream_with_context(run_stream(gen(), "MusicBrainz Submit")), mimetype="application/x-ndjson")


def _check_stream(mf_id):
    state = _load_state()
    info, credits = _album_credits(mf_id, state)
    if not info or not info["mb_album_id"]:
        yield event("error", "This album has no MusicBrainz release ID, so it can't be checked.")
        return
    yield signal("progress", percent=2, label="Checking MusicBrainz: reading the release…")
    try:
        release = _read_release(info["mb_album_id"])
    except Exception as e:
        yield event("error", f"MusicBrainz couldn't be reached: {e}")
        return

    instruments = _instruments()
    unknown = sorted({c["relationship"]["instrument"] for c in credits
                      if c["relationship"].get("kind") == "instrument" and not c["relationship"].get("instrument_known")
                      and c["status"] in ("pending", "sent")})
    if unknown:
        for i, term in enumerate(unknown, 1):
            yield signal("progress", percent=3 + int(17 * i / len(unknown)),
                         label=f"Checking MusicBrainz: instrument names, {i} of {len(unknown)}")
            try:
                _lookup_instrument(term, instruments)
            except Exception:
                pass   # left unknown; looked up again next time
        INSTRUMENT_CACHE.parent.mkdir(parents=True, exist_ok=True)
        INSTRUMENT_CACHE.write_text(json.dumps(instruments, indent=1), encoding="utf-8")
        info, credits = _album_credits(mf_id, state)

    # Single-track credits: which track is which (may read Discogs).
    if any(c["track"] and c["relationship"]["sendable"] for c in credits):
        yield signal("progress", percent=21, label="Checking the track titles against Discogs…")
    match, songs = _match_album_tracks(mf_id, info, release, instruments, state)
    # Writing credits: each track's song (may search MusicBrainz).
    if songs:
        yield from _settle_songs(mf_id, match, release, songs, state)
        _save_match(mf_id, match)
    info, credits = _album_credits(mf_id, state)

    cache = _read_json(ARTIST_MATCH_CACHE, {})
    in_scope = [c for c in credits if c["relationship"]["sendable"] and not c.get("track_pending")
                and c["status"] in ("pending", "sent")]
    need_lookup = sorted({c["name"] for c in in_scope if not c["artist_mbid"]}, key=_norm)
    matches = {}
    for i, name in enumerate(need_lookup, 1):
        if _norm(name) not in cache or time.time() - cache[_norm(name)].get("at", 0) >= ARTIST_CACHE_DAYS * 86400:
            yield signal("progress", percent=40 + int(55 * i / max(1, len(need_lookup))),
                         label=f"Checking MusicBrainz: matching artists, {i} of {len(need_lookup)}")
        matches[name] = _match_artist(name, cache)
    ARTIST_MATCH_CACHE.parent.mkdir(parents=True, exist_ok=True)
    ARTIST_MATCH_CACHE.write_text(json.dumps(cache), encoding="utf-8")

    now = datetime.now().isoformat()
    counts = {"already": 0, "added": 0, "similar": 0}
    confirmed = []   # rows whose sent credits are now on MusicBrainz, for the album log
    for c in in_scope:
        m = None if c["artist_mbid"] else matches.get(c["name"])
        mbid = c["artist_mbid"] or (m or {}).get("mbid")
        seen = set()   # a row of several logged credits is counted once
        for key in c["keys"]:
            entry = state.setdefault(key, {})
            if m:   # options are kept only when the user has to choose (keeps the state file small)
                # .get: a lookup that failed has only a status ("error") and no
                # mbid or name. m[k] crashed here, which cut the stream and left
                # the screen saying "network error" with nothing saved (John,
                # 2026-12-05: one name of 142 failed on The Kenton Era).
                entry["artist_match"] = {k: m.get(k) for k in ("status", "mbid", "name")}
                if m["status"] != "exact":
                    entry["artist_match"]["options"] = [{k: o[k] for k in ("mbid", "name", "disambiguation", "country")}
                                                        for o in m["options"]]
            recs = []
            if c["track"] and c["relationship"].get("scope") == "work":
                where, has, recs = _song_check(c, mbid, match, key)
            elif c["track"]:
                # Track by track: against that recording's own credits, and the
                # release's (a credit for the whole release covers every track).
                mine = (match.get("credits") or {}).get(key) or {}
                recs = mine.get("recs") or []
                res = [_on_musicbrainz(c, mbid, release["release"] + release["by_rec"].get(r, [])) for r in recs]
                mine["there"] = [r for r, (w, _h) in zip(recs, res) if w == "exact"]
                if recs and len(mine["there"]) == len(recs):
                    where = "exact"
                else:
                    where = "similar" if any(w == "similar" for w, _h in res) else None
                has = next((h for w, h in res if w == where), None) if where else None
            else:
                where, has = _on_musicbrainz(c, mbid, release["found"])
            entry["mb_check"], entry["mb_has"] = where, has
            if where == "exact":
                if entry.get("status") == "sent":
                    entry.update(status="submitted", timestamp=now, confirmed_at=now)
                    seen.add("added")
                    if c not in confirmed:
                        confirmed.append(c)
                    if not entry.get("remediation_logged"):
                        _log_remediation({"key": key, "mf_id": mf_id, "artist": info["artist_name"],
                                          "album": info["album_title"], "name": c["name"], "role": c["role"],
                                          "provenance": c["provenance"], "mb_release_id": info["mb_album_id"],
                                          "artist_mbid": mbid, "relationship": c["relationship"]["label"],
                                          **({"mb_recording_ids": recs} if c["track"] else {}),
                                          **({"mb_work_ids": sorted({(match["credits"][key].get("song") or {}).get(r)
                                                                     for r in recs} - {None})}
                                             if c["relationship"].get("scope") == "work" else {}),
                                          "via": "album pass (v2)"})
                        entry["remediation_logged"] = True
                elif entry.get("status") != "dismissed":
                    entry.update(status="on_mb", timestamp=now)
                    seen.add("already")
            elif where == "similar":
                seen.add("similar")
        for what in seen:
            counts[what] += 1
    _save_match(mf_id, match)
    state.setdefault(f"album|{mf_id}", {})["checked_at"] = now
    _save_state(state)
    if confirmed:
        _album_log(mf_id, f"Now on MusicBrainz (https://musicbrainz.org/release/{info['mb_album_id']}): "
                   f"{len(confirmed)} credit{'' if len(confirmed) == 1 else 's'} sent from Intelli-Tagger Studio",
                   [_credit_log_line(c) for c in confirmed])
    yield signal("progress", percent=100, label="Checked")
    bits = []
    if counts["added"]:
        bits.append(f"{counts['added']} you sent {'is' if counts['added'] == 1 else 'are'} now on MusicBrainz")
    if counts["already"]:
        bits.append(f"{counts['already']} {'was' if counts['already'] == 1 else 'were'} already there")
    if counts["similar"]:
        bits.append(f"{counts['similar']} need{'s' if counts['similar'] == 1 else ''} checking")
    yield signal("checked")
    yield event("done", "MusicBrainz checked" + (": " + "; ".join(bits) + "." if bits else "."))


# --- [ USER CHOICES ] -------------------------------------------------------

def _set_credit():
    """Select / clear one credit, or several at once ("keys": a heading's
    Select all / Clear all, one save instead of one per credit).
    'dismissed' is remembered: don't send this credit."""
    data = request.get_json(silent=True) or {}
    keys = data.get("keys") or ([data["key"]] if data.get("key") else [])
    send = data.get("send")
    if not keys or not all(isinstance(k, str) and k for k in keys):
        return jsonify({"status": "error", "message": "No credit given."}), 400
    state = _load_state()
    now = datetime.now().isoformat()
    for key in keys:
        entry = state.setdefault(key, {})
        if send:
            if entry.get("status") == "dismissed":
                entry.pop("status", None)
        else:
            entry["status"] = "dismissed"
        entry["timestamp"] = now
    _save_state(state)
    return jsonify({"status": "ok"})


def _set_artist():
    """The user picked which MusicBrainz artist a credit means (or cleared it).
    "keys": every logged credit behind one row (single-track credits)."""
    data = request.get_json(silent=True) or {}
    keys = data.get("keys") or ([data["key"]] if data.get("key") else [])
    if not keys or not all(isinstance(k, str) and k for k in keys):
        return jsonify({"status": "error", "message": "No credit given."}), 400
    state = _load_state()
    for key in keys:
        entry = state.setdefault(key, {})
        if data.get("mbid"):
            entry["artist_mbid"], entry["artist_name"] = data["mbid"], data.get("name") or ""
        else:
            entry.pop("artist_mbid", None)
            entry.pop("artist_name", None)
    _save_state(state)
    return jsonify({"status": "ok"})


def _set_song():
    """The user chose which MusicBrainz song a track is a recording of, when
    more than one fitted equally ("none": none of them). The screen then
    checks the album again, which uses the choice."""
    data = request.get_json(silent=True) or {}
    mf_id, rec, work = data.get("mf_id"), data.get("rec"), data.get("work")
    if not (isinstance(mf_id, str) and isinstance(rec, str) and isinstance(work, str) and mf_id and rec and work):
        return jsonify({"status": "error", "message": "No song given."}), 400
    state = _load_state()
    state[f"song|{mf_id}|{rec}"] = {"work": work, "timestamp": datetime.now().isoformat()}
    _save_state(state)
    return jsonify({"status": "ok"})


def _skip_album():
    data = request.get_json(silent=True) or {}
    mf_id = data.get("mf_id")
    state = _load_state()
    entry = state.setdefault(f"album|{mf_id}", {})
    if data.get("skip", True):
        entry["status"] = "skipped"
    else:
        entry.pop("status", None)
    _save_state(state)
    return jsonify({"status": "ok"})


# --- [ BATCH ] --------------------------------------------------------------

def _song_steps(c):
    """A writing credit's work on the MusicBrainz page:
    links [{rec, work, n, title, songTitle}] tracks to link to their song first,
    works [work ids] songs to add the writer to (not already credited there)."""
    links, works = [], []
    for s in c.get("songs") or []:
        if not s["work"]:
            continue
        if s["link"]:
            links.append({"rec": s["rec"], "work": s["work"], "n": s["n"], "songTitle": s["song_title"]})
        if s["add"] and s["work"] not in works:
            works.append(s["work"])
    return links, works


def _link_note(s, writers, discogs_release):
    """The edit note's line for linking one track to its song: why this song."""
    src = f"https://www.discogs.com/release/{discogs_release}" if discogs_release else "Discogs"
    return (f"- Track {s['n']} “{s['title']}” is a recording of the work “{s['song_title']}” "
            f"(https://musicbrainz.org/work/{s['work']}): matching title, and the work already credits "
            f"{s['writers']}. Discogs credits the track's writing to {', '.join(writers)} ({src}).")


def _note_line(c):
    rel = c["relationship"]
    line = f"- {rel['label']}: {c['name']}"
    if rel.get("scope") == "work":
        # Only the songs this writer is added to; the tracks' links have
        # lines of their own (_link_note), one per track.
        line += ", on " + "; ".join(f"the song “{s['song_title']}” (https://musicbrainz.org/work/{s['work']}), "
                                    f"track {s['n']}" for s in c["songs"] if s["work"] and s["add"])
        if rel.get("credited_kind"):
            line += (f". Credited as {rel['credited_kind'].lower()}; entered as {rel['label'].lower()} because "
                     "MusicBrainz lists the song as having no lyrics")
        line += f" (from {SOURCE_PHRASE.get(c['provenance'], c['provenance'])}"
        if c.get("discogs_release"):
            line += f": https://www.discogs.com/release/{c['discogs_release']}"
        return line + ")"
    if c.get("track"):
        line += f", track{'' if len(c['recs']) == 1 else 's'} {c['tracks']}"
    line += f" (from {SOURCE_PHRASE.get(c['provenance'], c['provenance'])}"
    if c.get("track") and c.get("discogs_release"):
        line += f": https://www.discogs.com/release/{c['discogs_release']}"
    if c.get("verified_source_url"):
        line += f": {c['verified_source_url']}"
    line += ")"
    tier = VERIFICATION_TIER_EDIT_NOTE_TEXT.get(c.get("verification_tier") or "")
    if tier:
        line += " " + tier
    return line


def _batch():
    """Builds the companion-window script for up to 25 selected credits."""
    data = request.get_json(silent=True) or {}
    mf_id, keys = data.get("mf_id"), list(dict.fromkeys(data.get("keys") or []))[:BATCH_SIZE]
    state = _load_state()
    info, credits = _album_credits(mf_id, state)
    if not info or not info["mb_album_id"]:
        return jsonify({"status": "error", "message": "This album has no MusicBrainz release ID."}), 400
    by_key = {c["key"]: c for c in credits}
    rec_writers = {}   # track -> the writers Discogs gives for it (for the edit note)
    for c in credits:
        for s in c.get("songs") or []:
            rec_writers.setdefault(s["rec"], [])
            if c["name"] not in rec_writers[s["rec"]]:
                rec_writers[s["rec"]].append(c["name"])
    items = []
    for k in keys:
        c = by_key.get(k)
        if not c or not c["relationship"]["sendable"] or c["status"] != "pending":
            continue
        if c["track"] and (c.get("track_pending") or not c["recs"]):
            continue   # its tracks aren't confirmed (yet)
        if c.get("song_pick"):
            continue   # the user hasn't chosen a track's song yet
        if c["relationship"]["kind"] == "instrument" and not c["relationship"].get("instrument_known"):
            continue   # not checked against MusicBrainz's instrument list yet
        mbid = c["artist_mbid"] or ((c.get("artist_match") or {}).get("mbid"))
        if not mbid and not c.get("link_only"):
            continue
        rel = c["relationship"]
        song = rel.get("scope") == "work"
        links, works = _song_steps(c) if song else ([], [])
        if song and not links and not works:
            continue
        for link in links:   # the reason for each link, said once per track in the edit note
            s = next(x for x in c["songs"] if x["rec"] == link["rec"])
            link["note"] = _link_note(s, rec_writers.get(link["rec"], [c["name"]]), c.get("discogs_release"))
        items.append({"key": k, "name": c["name"], "mbid": mbid, "linkType": str(rel["link_type"]),
                      "typeTerm": rel["type_term"], "typeTerms": rel.get("type_terms") or [rel["type_term"]],
                      "instrument": rel["instrument"],
                      "vocal": VOCAL_TYPE.get(rel["kind"]), "label": rel["label"],
                      # Single-track credits: the recordings to select on the page.
                      "recordings": c["recs"] if c["track"] and not song else None,
                      # Writing credits: tracks to link to their song, then songs to credit.
                      "links": links if song else None, "works": works if song else None,
                      "tracks": c["tracks"] if c["track"] else None,
                      # A credit that only links its tracks has no line of its own.
                      "noteLine": _note_line(c) if not song or works else None})
    if not items:
        return jsonify({"status": "error", "message": "None of the selected credits can be sent yet."}), 400
    token = secrets.token_urlsafe(16)
    batches = current_app.extensions.setdefault("mbs_batches", {})
    batches[token] = {"mf_id": mf_id, "keys": [i["key"] for i in items], "results": {},
                      "members": {i["key"]: by_key[i["key"]]["keys"] for i in items},
                      "log": {i["key"]: _credit_log_line(by_key[i["key"]]) for i in items},
                      "release": info["mb_album_id"],
                      "finished": False, "closed": False, "started": time.time()}
    head = ("Relationships added from published credits for this release:"
            if any(i["recordings"] or i["links"] or i["works"] for i in items)
            else "Release relationships added from published credits for this release:")
    foot = ("Artists were matched by MusicBrainz ID, by a unique exact name match, "
            "or chosen by the submitter. "
            + ("Tracks were matched to the Discogs release by title. Each track was linked to an existing work with a matching "
               "title that already credits at least one of the track's writers (chosen by the submitter where several fitted); "
               "no works were created. "
               if any(i["links"] for i in items) else "")
            + "\n\n"
            f"Proposed with Intelli-Tagger Studio. Methodology: {INTELLITAGGER_HEURISTICS_URL}")
    report = request.host_url.rstrip("/") + f"/mb_report/{token}"
    script = _automation_js(items, head, foot, report)
    return jsonify({"status": "ok", "token": token, "count": len(items),
                    "url": f"https://musicbrainz.org/release/{info['mb_album_id']}/edit-relationships",
                    "title": f"MusicBrainz: {info['album_title']}", "script": script})


def _batch_status():
    data = request.get_json(silent=True) or {}
    b = current_app.extensions.setdefault("mbs_batches", {}).get(data.get("token"))
    if not b:
        return jsonify({"status": "error", "message": "Unknown batch."}), 404
    return jsonify({"status": "ok", "results": b["results"], "finished": b["finished"],
                    "closed": b["closed"], "count": len(b["keys"])})


def _batch_done():
    """The MusicBrainz window closed. Only the user knows whether they clicked
    "Enter edit", so they say: entered -> the added credits are "sent" (waiting
    for MusicBrainz; a later check marks them submitted). Not entered ->
    nothing changes."""
    data = request.get_json(silent=True) or {}
    b = current_app.extensions.setdefault("mbs_batches", {}).pop(data.get("token"), None)
    if not b:
        return jsonify({"status": "error", "message": "Unknown batch."}), 404
    marked = 0
    if data.get("entered"):
        state = _load_state()
        now = datetime.now().isoformat()
        for k, r in b["results"].items():
            if r.get("ok") and k in b["keys"]:
                done = False
                for member in (b.get("members") or {}).get(k) or [k]:
                    entry = state.setdefault(member, {})
                    # A deselected credit that shares the row was not sent.
                    if entry.get("status") not in ("submitted", "on_mb", "dismissed"):
                        entry.update(status="sent", timestamp=now, sent_at=now)
                        done = True
                marked += done
        _save_state(state)
        sent = [b["log"][k] for k in b["keys"] if (b["results"].get(k) or {}).get("ok") and k in (b.get("log") or {})]
        _album_log(b["mf_id"], f"Edit entered on MusicBrainz for https://musicbrainz.org/release/{b.get('release')} "
                   f"({len(sent)} credit{'' if len(sent) == 1 else 's'}; it shows there once accepted, "
                   f"which can take up to a week of voting)", sent, kind="info")
    return jsonify({"status": "ok", "marked": marked})


def _automation_js(items, head, foot, report_url):
    """Runs inside the companion window on MusicBrainz's own
    /release/{id}/edit-relationships page. For each credit it drives the page's
    "Add relationship" dialog (same steps 1.x proved live one credit at a time),
    reports each result to Intelli-Tagger Studio, writes ONE edit note listing only what
    was actually added, and STOPS. It never clicks "Enter edit".

    Selectors and waits are 1.x's live-tested ones. New and still to be
    confirmed live: several credits in one session, and the vocal attribute
    for backing vocals.

    2026-12-07: an item with "recordings" is a single-track credit. Its
    tracks' checkboxes are selected and "Batch-add a relationship to
    recordings" opens the same dialog. Written from MusicBrainz's published
    source, NOT yet run on the live page: John's live test decides.

    2026-12-13: an item with "links"/"works" is a writing credit: tracks are
    linked to their existing songs first, then the writer is added to the
    songs (see the script's "Writing credits" part). Also NOT yet run live.
    """
    payload = json.dumps({"items": items, "head": head, "foot": foot, "report": report_url})
    return """
(function () {
  if (!/\\/edit-relationships\\/?$/.test(location.pathname)) return;   // e.g. after "Enter edit"
  if (window.__mfBatchRan) return;
  window.__mfBatchRan = true;
  var DATA = %s;

  function report(body) {
    return fetch(DATA.report, {method: 'POST', headers: {'Content-Type': 'application/json'},
                               body: JSON.stringify(body)}).catch(function () {});
  }
  function visible(sel) {
    var els = document.querySelectorAll(sel);
    for (var i = 0; i < els.length; i++) if (els[i].offsetParent !== null) return els[i];
    return null;
  }
  function setValue(el, value) {
    var d = Object.getOwnPropertyDescriptor(Object.getPrototypeOf(el), 'value');
    if (d && d.set) d.set.call(el, value); else el.value = value;
    el.dispatchEvent(new Event('input', {bubbles: true}));
  }
  function directText(li) {
    var t = '';
    for (var i = 0; i < li.childNodes.length; i++) {
      var n = li.childNodes[i];
      if (n.nodeType === Node.TEXT_NODE) t += n.textContent; else break;
    }
    return t.trim().toLowerCase();
  }
  function waitFor(fn, ms) {
    return new Promise(function (resolve, reject) {
      var waited = 0, timer = setInterval(function () {
        var r; try { r = fn(); } catch (e) { r = null; }
        if (r) { clearInterval(timer); resolve(r); }
        else if ((waited += 150) >= ms) { clearInterval(timer); reject(new Error('timed out waiting for the page')); }
      }, 150);
    });
  }
  function pause(ms) { return new Promise(function (r) { setTimeout(r, ms); }); }
  function pickOption(text) {   // MusicBrainz's exact name; never a near miss
    return waitFor(function () {
      var opts = document.querySelectorAll('li[role="option"]');
      for (var i = 0; i < opts.length; i++) if (directText(opts[i]) === text) return opts[i];
      return null;
    }, 6000);
  }
  async function closeDialog() {
    var btns = document.querySelectorAll('.form .buttons-right button, .dialog button');
    for (var i = 0; i < btns.length; i++) {
      if (/cancel/i.test(btns[i].textContent) && btns[i].offsetParent !== null) { btns[i].click(); await pause(300); return; }
    }
    document.dispatchEvent(new KeyboardEvent('keydown', {key: 'Escape', bubbles: true}));
    await pause(300);
  }

  // --- Single-track credits (2026-12-07) ---
  // The page lists every track (tr.track) with a checkbox for its recording
  // (input.recording) and a link to it (/recording/<id>). The credit's tracks
  // are selected, then "Batch-add a relationship to recordings" opens the
  // same dialog the release button does. Markup read from MusicBrainz's own
  // source (root/static/scripts/release/components); to be confirmed live.
  function trackBox(recId) {
    var rows = document.querySelectorAll('tr.track');
    for (var i = 0; i < rows.length; i++) {
      if (rows[i].querySelector('a[href*="/recording/' + recId + '"]')) return rows[i].querySelector('input.recording');
    }
    return null;
  }
  function clearTracks() {
    var on = document.querySelectorAll('tr.track input.recording:checked');
    for (var i = 0; i < on.length; i++) on[i].click();
  }
  async function selectTracks(item) {
    await waitFor(function () { return document.querySelector('tr.track input.recording'); }, 20000);
    clearTracks();
    await pause(150);
    for (var i = 0; i < item.recordings.length; i++) {
      var box = trackBox(item.recordings[i]);
      // Never a partial credit: every track, or nothing.
      if (!box) throw new Error('one of its tracks is not shown on the MusicBrainz page (tracks ' + item.tracks + ')');
      if (!box.checked) box.click();
    }
    await pause(200);
    var want = item.recordings.length;
    if (document.querySelectorAll('tr.track input.recording:checked').length !== want) {
      throw new Error('the tracks could not be selected on the MusicBrainz page (tracks ' + item.tracks + ')');
    }
    return waitFor(function () {
      var b = document.querySelector('button.batch-add-recording-relationship');
      return b && !b.disabled ? b : null;
    }, 6000);
  }

  // --- Writing credits (2026-12-13) ---
  // A writing credit goes on the track's SONG (work). A track not yet linked
  // to its song is linked first: its checkbox, "Batch-add a relationship to
  // recordings", related type Work, "recording of", the song's MBID. (Not
  // the track's own "Add related work" button: that one starts from a NEW
  // song named after the track, and a missed step would create it.) Then the
  // song's checkbox (input.work beside its link, /work/<id>) and "Batch-add a
  // relationship to works" add the writer. From MusicBrainz's source; to be
  // confirmed live.
  function trackRow(recId) {
    var rows = document.querySelectorAll('tr.track');
    for (var i = 0; i < rows.length; i++) {
      if (rows[i].querySelector('td.recording a[href*="/recording/' + recId + '"]')) return rows[i];
    }
    return null;
  }
  function linkedTo(recId, workId) {
    var row = trackRow(recId);
    return !!(row && row.querySelector('td.works a[href*="/work/' + workId + '"]'));
  }
  function workBox(workId) {
    var links = document.querySelectorAll('td.works h3 a[href*="/work/' + workId + '"]');
    for (var i = 0; i < links.length; i++) {
      var box = links[i].closest('h3').querySelector('input.work');
      if (box) return box;
    }
    return null;
  }
  async function clearWorks() {
    for (var n = 0; n < 60; n++) {   // one click deselects that song wherever it is listed
      var on = document.querySelector('td.works input.work:checked');
      if (!on) return;
      on.click();
      await pause(100);
    }
  }
  async function selectWorks(item) {
    await clearWorks();
    for (var i = 0; i < item.works.length; i++) {
      var box = workBox(item.works[i]);
      if (!box) throw new Error('its song is not shown on the MusicBrainz page (tracks ' + item.tracks + ')');
      if (!box.checked) box.click();
      await pause(100);
    }
    await pause(200);
    // Exactly these songs, and no other, are selected.
    var on = document.querySelectorAll('td.works input.work:checked');
    for (var j = 0; j < on.length; j++) {
      var a = on[j].closest('h3').querySelector('a[href*="/work/"]');
      if (!a || !item.works.some(function (w) { return a.href.indexOf('/work/' + w) !== -1; })) {
        throw new Error('the songs could not be selected on the MusicBrainz page (tracks ' + item.tracks + ')');
      }
    }
    for (var k = 0; k < item.works.length; k++) {
      var b = workBox(item.works[k]);
      if (!b || !b.checked) throw new Error('the songs could not be selected on the MusicBrainz page (tracks ' + item.tracks + ')');
    }
    return waitFor(function () {
      var btn = document.querySelector('button.batch-add-work-relationship');
      return btn && !btn.disabled ? btn : null;
    }, 6000);
  }
  async function addSong(item) {
    for (var i = 0; i < item.links.length; i++) {
      var l = item.links[i];
      if (linkedTo(l.rec, l.work)) continue;   // linked by an earlier credit of this batch
      var btn = await selectTracks({recordings: [l.rec], tracks: l.n});
      btn.click();
      await dialog({entityType: 'work', linkType: '278', typeTerms: ['recording of', 'performance'], target: l.work});
      clearTracks();
      try {
        await waitFor(function () { return linkedTo(l.rec, l.work); }, 8000);
      } catch (e) {
        throw new Error('track ' + l.n + ' could not be linked to the song “' + l.songTitle + '”');
      }
    }
    if (!item.works.length) return;
    var add = await selectWorks(item);
    add.click();
    await dialog({entityType: 'artist', linkType: item.linkType, typeTerms: item.typeTerms, target: item.mbid});
    await clearWorks();
  }

  async function addOne(item) {
    if (item.links) { await addSong(item); return; }
    var addBtn;
    if (item.recordings) {
      addBtn = await selectTracks(item);
    } else {
      addBtn = await waitFor(function () {
        var s = document.getElementById('release-rels');
        return s ? s.querySelector('button.add-relationship') : null;
      }, 20000);
    }
    addBtn.click();
    await dialog({entityType: item.recordings ? 'artist' : null, linkType: item.linkType,
                  typeTerms: item.typeTerms || [item.typeTerm], instrument: item.instrument,
                  vocal: item.vocal, target: item.mbid});
  }

  // The open "Add relationship" dialog: related type, relationship type,
  // instrument or vocal type, target (an MBID), then "Done".
  async function dialog(o) {
    if (o.entityType) {
      // "Related type" (the batch dialogs can link to several kinds of thing).
      var kind = await waitFor(function () { return visible('select.entity-type') || visible('input.relationship-type'); }, 6000);
      if (kind.tagName === 'SELECT' && kind.value !== o.entityType) {
        var sd = Object.getOwnPropertyDescriptor(HTMLSelectElement.prototype, 'value');
        sd.set.call(kind, o.entityType);
        kind.dispatchEvent(new Event('change', {bubbles: true}));
        await pause(300);
        if (kind.value !== o.entityType) throw new Error('the related type could not be set to ' + o.entityType);
      }
    }
    var typeOpt = null;
    for (var t = 0; t < o.typeTerms.length && !typeOpt; t++) {
      var typeInput = await waitFor(function () { return visible('input.relationship-type'); }, 6000);
      typeInput.click(); typeInput.focus();
      setValue(typeInput, o.typeTerms[t]);
      typeOpt = await waitFor(function () {
        return document.querySelector('li[id$="-item-' + o.linkType + '"]');
      }, 4000).catch(function () { return null; });
    }
    if (!typeOpt) throw new Error('MusicBrainz did not offer the relationship type');
    typeOpt.click();

    if (o.instrument) {
      var inst = await waitFor(function () {
        return visible('.attribute-container.instrument input[placeholder="instrument"]');
      }, 6000);
      inst.click(); inst.focus();
      setValue(inst, o.instrument);
      (await pickOption(o.instrument)).click();
    }
    if (o.vocal) {
      var voc = await waitFor(function () {
        return visible('.attribute-container.vocal input');
      }, 6000);
      voc.click(); voc.focus();
      setValue(voc, o.vocal);
      (await pickOption(o.vocal)).click();
    }

    await pause(400);   // the dialog re-renders after a type/attribute is chosen
    var target = await waitFor(function () { return visible('input.relationship-target'); }, 6000);
    target.click(); target.focus();
    setValue(target, o.target);
    if (target.value !== o.target) {
      target = await waitFor(function () { return visible('input.relationship-target'); }, 4000);
      target.click(); target.focus();
      setValue(target, o.target);
    }
    await waitFor(function () {
      if (target.value && target.value !== o.target) return true;
      var opt = document.querySelector('li[id*="' + o.target + '"]');
      if (opt) { opt.click(); return true; }
      return false;
    }, 8000);
    var done = await waitFor(function () {
      var b = document.querySelectorAll('.form .buttons-right button.positive');
      for (var i = 0; i < b.length; i++) if (!b[i].disabled) return b[i];
      return null;
    }, 6000);
    done.click();
    await pause(400);
  }

  async function run() {
    var added = [], failed = [];
    for (var i = 0; i < DATA.items.length; i++) {
      var item = DATA.items[i];
      try {
        await addOne(item);
        added.push(item);
        await report({key: item.key, ok: true});
      } catch (e) {
        failed.push(item);
        await report({key: item.key, ok: false, message: (e && e.message) || 'unknown error'});
        await closeDialog();
      }
      // The next credit must not inherit this one's selected tracks.
      if (item.recordings || item.links) { try { clearTracks(); await pause(150); } catch (e2) { /* page changed */ } }
      if (item.links) { try { await clearWorks(); } catch (e3) { /* page changed */ } }
    }
    if (added.length) {
      // Each track's link to its song once (several writers may share it), then the credits.
      var lines = [], linked = {};
      added.forEach(function (x) {
        (x.links || []).forEach(function (l) {
          if (!linked[l.rec]) { linked[l.rec] = true; lines.push(l.note); }
        });
      });
      added.forEach(function (x) { if (x.noteLine) lines.push(x.noteLine); });
      var note = DATA.head + '\\n' + lines.join('\\n') + '\\n\\n' + DATA.foot;
      await pause(400);
      var noteEl = await waitFor(function () { return document.getElementById('edit-note-text'); }, 4000).catch(function () { return null; });
      if (noteEl) {
        setValue(noteEl, note);
        if (noteEl.value !== note) {
          noteEl = document.getElementById('edit-note-text');
          if (noteEl) setValue(noteEl, note);
        }
      }
    }
    await report({finished: true, added: added.length, failed: failed.length});
    alert('Intelli-Tagger Studio added ' + added.length + ' of ' + DATA.items.length + ' relationships' +
          (failed.length ? ' (' + failed.length + ' could not be added: Intelli-Tagger Studio lists them).' : '.') +
          (added.length ? '\\n\\nCheck them and the edit note below, then click "Enter edit" yourself.' : ''));
  }
  run();
})();
""" % payload

# --- END OF FILE musicbrainz_submit.py ---
