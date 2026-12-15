# --- START OF FILE personnel.py ---
# ======================================================================
# Intelli-Tagger Studio: Personnel Scout - Processing Engine (Personnel Engine v2)
# Role: 4-tier waterfall (MusicBrainz + Discogs merged -> Wikipedia
# fallback -> AI Web Search fallback -> AllMusic semi-manual last resort)
# resolving album/track personnel credits into the `edges` graph.
# Physical Location: \tools\personnel\personnel.py
# ======================================================================
import requests
import re
import html
import json
import sys
import hashlib
import traceback
from datetime import datetime
from pathlib import Path
from flask import jsonify, request
from common import db_engine, config_handler
from tools.personnel.edge_normalizer import normalize_personnel, is_junk_name, is_junk_role, classify_role, load_config, hash_artist_identity, hash_album_identity
from tools.personnel import edge_store
from tools.personnel import mb_personnel_engine
from tools.personnel import discogs_personnel_engine

# MBResolutionEngine lives under Intelli-Tagger's own engines/ folder --
# only on sys.path while Intelli-Tagger's run_logic() is executing, so it
# must be added explicitly here too (same reasoning as
# discogs_personnel_engine.py's own bootstrap).
_IT_ENGINES_DIR = Path(__file__).resolve().parents[2] / "tools" / "intelli-tagger" / "engines"
if str(_IT_ENGINES_DIR) not in sys.path:
    sys.path.insert(0, str(_IT_ENGINES_DIR))
from mb_resolution_engine import MBResolutionEngine  # noqa: E402

# Applied when an AI Web Search credit is explicitly tagged [inferred]
# (era/house-band knowledge, not tied to this specific track by any
# source -- see ai_engine.resolve_personnel_ai's 2026-07-10 rebuild).
# Keeps an inferred credit's confidence below both a genuinely
# confirmed AI credit and Discogs' own extraartists baseline (0.9),
# without zeroing it out -- still "useful, not gospel" per this
# project's own guiding philosophy, just weighted honestly.
AI_INFERRED_CONFIDENCE_PENALTY = 0.3

# Applied when a HUMAN manually confirms an AI Web Search credit via the
# Personnel Scout UI's status control (John, 2026-07-11 -- real bug found
# the prior session: the manual toggle only switched to
# confirmed_confidence, which is classify_role()'s role-TEXT
# classification confidence, not a fact-verification confidence -- a
# generic role like "Backing Band" caps out at 0.5 even after a human
# personally checked and confirmed it, which is backwards). Deliberately
# equal to CONFIDENCE_DISCOGS (0.9), not classify_role()'s output, not
# 1.0 -- a human who independently verified a fact is trusted at least as
# much as Discogs' own structured editorial data, but "useful, not
# gospel" still applies; nothing in this pipeline claims certainty.
MANUAL_CONFIRM_CONFIDENCE = 0.9

# Three-tier version of the same idea, for the "click to verify" flow
# (John, 2026-07-11 -- see project_mb_contribution_tool memory for the
# full Google grounding-terms finding this is downstream of). A human who
# clicks through an AI-suggested source and looks at it doesn't always
# find the same STRENGTH of evidence -- a direct statement tying the fact
# to this exact track is worth more than era-general context, which is
# worth more than a vague, uncited mention. Deliberately a SELECT with
# short truncated labels ("Explicit"/"Inferred"/"Anecdotal"), not a free-
# text box -- John's own call: free text adds friction that discourages
# use by anyone but him, AND (a bonus, not the original reason) a fixed
# set of Intelli-Tagger Studio-authored option text can never accidentally contain
# copy-pasted content from the source page, which a free-text box could.
# "explicit" is deliberately the same 0.9 as MANUAL_CONFIRM_CONFIDENCE --
# both represent the same "a human directly confirms this" judgment, just
# reached via two different UI paths (the quick per-row dropdown vs. this
# richer click-through-and-classify flow).
MANUAL_VERIFICATION_TIERS = {
    "explicit": {
        "confidence": MANUAL_CONFIRM_CONFIDENCE,
        "text": "This is directly confirmed by what I found",
    },
    "inferred": {
        "confidence": 0.7,
        "text": "This matches what I found, but isn't specific to this track",
    },
    "anecdotal": {
        # 0.6, not the 0.5 flat "no real evidence" floor used elsewhere
        # (see classify_role()'s fallback and Wikipedia's ASSOCIATED_WITH
        # baseline) -- John, 2026-07-11: even a non-conclusive manual
        # check is still slightly stronger than no human in the loop at
        # all, so this tier deliberately sits just above that floor
        # rather than matching it.
        "confidence": 0.6,
        "text": "There's some supporting mention, but no solid source",
    },
}

USER_AGENT = config_handler.USER_AGENT()
API_URL = "https://en.wikipedia.org/w/api.php"

# Evidence-collection log for a future MB contribution tool (see
# project_mb_contribution_tool memory) -- the submission tool itself is
# still deferred (MB relationship-editor seeding is unconfirmed for
# existing recordings), but there's no reason to let this evidence
# disappear in the meantime, and it lets it be visually spot-checked
# before that tool exists. One JSON line per candidate: a personnel
# credit committed from a non-MusicBrainz source for a person/relation
# MusicBrainz's own data doesn't yet have on this album.
MB_CANDIDATE_LOG = config_handler.DATA_DIR / "musicbrainz" / "personnel_correction_candidates.jsonl"


def run_logic(action, tools_dir, env_path):
    try:
        if action == "get_folder_context": return _get_folder_context()
        if action == "resolve_waterfall": return _resolve_waterfall()
        if action == "search": return _search()
        if action == "fetch_content": return _fetch_content()
        if action == "parse_allmusic_html": return _parse_allmusic_html()
        if action == "commit": return _commit()
        return jsonify({"status": "error", "message": f"Action '{action}' unrecognized."}), 404
    except Exception:
        print(f"🔥 Personnel Scout Hub Error [{action}]:\n{traceback.format_exc()}")
        return jsonify({"status": "error", "message": "Internal processing error."}), 500

def _get_folder_context():
    data = request.json
    local_path = data.get('local_path')
    if not local_path: return jsonify({"status": "error", "message": "No path provided."})
    manifest_file = Path(local_path) / "manifest.json"
    if manifest_file.exists():
        try:
            m_data = json.loads(manifest_file.read_text(encoding='utf-8'))
            return jsonify({
                "status": "success",
                "context": {
                    "artist_seed": m_data.get("artist_seed", ""),
                    "album_seed": m_data.get("album_seed", ""),
                    "release_year": m_data.get("release_year", "")
                }
            })
        except Exception as e:
            return jsonify({"status": "error", "message": f"Manifest read error: {str(e)}"})
    # v2: not an error state any more. The screen shows this and lets the
    # user type Artist / Album and choose Find credits (1.x discarded the
    # message and the automatic search never ran at all).
    return jsonify({"status": "no_manifest",
                    "message": "This folder has no manifest.json. Type the Artist and Album, then choose Find credits."})


# ==========================================================================
# TIER 1+2: MUSICBRAINZ + DISCOGS (MERGED, AUTOMATIC)
# ==========================================================================

def _resolve_waterfall():
    """
    Runs automatically when Personnel opens on an album (triggered by the
    frontend right after folder-context loads, mirroring the existing
    "Optional: Add Personnel" hand-off from Intelli-Tagger). Merges MB +
    Discogs candidates (don't stop at first -- coverage is complementary,
    per the original design), then auto-falls-back directly to AI Web
    Search if the merged result is still thin. Returns a preview list for
    the user to review/edit before committing -- nothing is written to
    the database here.

    Wikipedia is deliberately NOT an automatic tier here (removed
    2026-07-09, John's own call) -- confirmed live that the AI Web
    Search tier's own grounded search organically cites Wikipedia/
    AllMusic/Discogs alongside independent sources anyway (e.g. a real
    test run against Clancy Eccles' "Feel The Rythm" cited allmusic.com
    directly among its sources), so a separate automatic Wikipedia gate
    mostly just adds a round-trip that rarely independently helps --
    especially for the long-tail/obscure albums this tool serves best,
    where Wikipedia coverage tends to be thinnest anyway. Wikipedia's
    manual "Search Wikipedia" button (selectCandidate/_fetch_content,
    below) is untouched -- still fully available whenever John wants to
    specifically check it himself, same treatment AllMusic already has.
    """
    data = request.json
    local_path = data.get('local_path', '')
    artist = data.get('artist', '')
    album = data.get('album', '')

    manifest = {}
    if local_path:
        manifest_file = Path(local_path) / "manifest.json"
        if manifest_file.exists():
            try:
                manifest = json.loads(manifest_file.read_text(encoding='utf-8'))
            except Exception:
                manifest = {}

    mb_track_map = manifest.get('mb_track_map', []) or []
    mb_preseed = manifest.get('mb_artist_rels_by_recording')  # dict or None if absent
    discogs_preseed = manifest.get('discogs_extraartists')    # dict or None if absent
    # MB's own confirmed label/catalog (see musicbrainz_id.py's
    # get_release_details) -- release-disambiguating context for the AI
    # Web Search tier, sourced from a release the user already picked
    # from a scored candidate list, not a blind top-hit guess.
    mb_label_name = manifest.get('mb_label_name') or None
    mb_catalog_number = manifest.get('mb_catalog_number') or None

    all_edges = []

    if mb_track_map:
        mb = MBResolutionEngine()
        work_cache = {}
        for idx, entry in enumerate(mb_track_map, 1):
            recording_id = entry.get('mb_recording_id')
            if not recording_id or recording_id in ("None", "Unknown", ""):
                continue
            preseeded = mb_preseed.get(recording_id) if mb_preseed is not None else None
            track_number = entry.get('position', idx)
            all_edges.extend(mb_personnel_engine.resolve_track_personnel(
                mb, recording_id, track_number, preseeded, work_cache
            ))

    discogs_edges = discogs_personnel_engine.resolve_album_personnel(artist, album, discogs_preseed)

    # Discogs' own data never carries an MB recording MBID (Discogs
    # doesn't know MB IDs at all) -- but a track-scoped credit's
    # evidence_detail already holds the raw track NUMBER (e.g. "1"), and
    # mb_track_map (loaded above) maps that same position to a real
    # recording MBID for free, no extra fetch needed. Cross-referencing
    # here is what lets a future MB contribution tool build a seeded
    # /recording/{id}/edit URL for a Discogs-sourced credit, the same way
    # MB-sourced edges already carry mb_recording_id natively (see
    # mb_personnel_engine.resolve_track_personnel). Album-scoped credits
    # (evidence_scope == "album") are left without one -- there's no
    # single recording a whole-album fact maps to, see
    # project_mb_contribution_tool memory.
    if mb_track_map:
        position_to_recording = {
            str(entry.get('position', idx)): entry.get('mb_recording_id')
            for idx, entry in enumerate(mb_track_map, 1)
            if entry.get('mb_recording_id') and entry.get('mb_recording_id') not in ("None", "Unknown", "")
        }
        for edge in discogs_edges:
            if edge.get('evidence_scope') == 'track' and edge.get('evidence_detail') in position_to_recording:
                edge['mb_recording_id'] = position_to_recording[edge['evidence_detail']]

    all_edges.extend(discogs_edges)

    thin = _is_thin(all_edges)

    ai_edges = []
    if thin and artist and album:
        ai_edges = _classify_free_text_candidates(
            _auto_ai_personnel(artist, album, mb_label_name, mb_catalog_number), "AI Web Search"
        )
        # Recompute against the FINAL combined set before this leaks into
        # the response -- the value above only ever reflected MB+Discogs
        # alone (that's correct as the GATE deciding whether to bother
        # calling AI at all), but returning that same stale pre-AI value
        # as the final "thin" status is what caused a real bug (John,
        # 2026-07-09): 13+ genuinely valuable AI-sourced credits still
        # got reported as "still thin even after AI Web Search" to the
        # UI, which is simply false. Lost when the Wikipedia tier (which
        # had its own equivalent recompute) was removed earlier the same
        # day -- no replacement recompute was added after AI's turn.
        thin = _is_thin(all_edges + ai_edges)

    candidates = [
        {
            "name": e['name'], "role": e['role'], "relation_type": e['relation_type'],
            "confidence": e['confidence'], "provenance": e['provenance'],
            "evidence_scope": e.get('evidence_scope'), "evidence_detail": e.get('evidence_detail'),
            "mb_recording_id": e.get('mb_recording_id'), "mb_target_mbid": e.get('mbid'),
            "sources": e.get('sources'),
            # Manual-override support for the preview table (John,
            # 2026-07-10) -- ai_confirmed is None for MB/Discogs/Wikipedia
            # (the confirmed/inferred distinction doesn't apply to them),
            # a real True/False for AI Web Search. confirmed_confidence/
            # inferred_confidence are the two exact numbers a status
            # toggle switches between; see _classify_free_text_candidates.
            "ai_confirmed": e.get('ai_confirmed'),
            "confirmed_confidence": e.get('confirmed_confidence'),
            "inferred_confidence": e.get('inferred_confidence'),
            "candidate_urls": e.get('candidate_urls'),
        }
        for e in all_edges + ai_edges
    ]

    # Sent once, top-level, rather than duplicated on every candidate --
    # it's a fixed constant (MANUAL_CONFIRM_CONFIDENCE), not a per-row
    # value. Lets personnel.js's manual-confirm toggle use the exact
    # backend number instead of hardcoding a second copy that could drift
    # out of sync (John, 2026-07-11).
    return jsonify({
        "status": "success", "candidates": candidates, "thin": thin,
        "manual_confirm_confidence": MANUAL_CONFIRM_CONFIDENCE,
        "manual_verification_tiers": MANUAL_VERIFICATION_TIERS,
    })


def _is_thin(edges):
    """
    Rebuilt 2026-07-09 around John's own value hierarchy for the IPM's
    Personnel Bridge, replacing a flat "count any real relation type"
    threshold that turned out to be wrong on both ends:

    - PERFORMED_ON/COMPOSED/WRITTEN_BY are "super-sticky" connective
      tissue between otherwise-unrelated recordings (a guest soloist, a
      shared house band, a song later covered elsewhere) -- the actual
      thing this tool exists to surface.
    - PRODUCED/ARRANGED_BY/ENGINEERED_BY/A_AND_R are real, valuable
      credits, but weaker connective tissue for that specific purpose.
      A result can look rich by raw count (six distinct producer/
      engineer names) while having ZERO performers or composers -- that
      IS thin for this tool's actual purpose, even though a flat count
      would call it resolved. Confirmed live: a real album returned 13
      real, correctly-classified names, every one of them an engineer or
      producer, zero performers -- the old flat check called that
      "not thin" and skipped straight past the fallback tier.

    Deliberately a "zero, not two" bar, not "at least two performers/
    composers" -- a legitimate one-name solo result (John's own example:
    an a cappella artist with no backing musicians at all) is a
    complete, accurate answer and must not be flagged thin just for
    being short. The old flat threshold of 2 got this backwards too --
    it would have called a single honest solo-performer credit thin and
    sent the waterfall chasing data that doesn't exist. Only the
    specific "plenty of Tier-3 credits, but not a single performer or
    composer" case should trigger a fallback recommendation.

    Junk roles (photography, album design, reissue-process credits,
    etc.) never reach this function at all -- filtered out entirely in
    edge_normalizer.is_junk_role() before classification.
    """
    performer_or_composer_names = {
        e['name'].strip().lower() for e in edges
        if e.get('name') and e.get('relation_type') in ('PERFORMED_ON', 'COMPOSED', 'WRITTEN_BY')
    }
    return len(performer_or_composer_names) == 0


def _classify_free_text_candidates(candidates, provenance):
    """
    Runs raw {name, role} candidates (Wikipedia/AI, which return free
    text, not pre-classified data like MB/Discogs) through the same
    normalize_personnel() atomization/classification/junk-filter every
    other source uses -- so junk is excluded from the PREVIEW too, not
    just eventually at commit time, and so _is_thin() can accurately
    judge whether these results were actually valuable. One raw
    candidate can expand into zero (fully junk), one, or several atomic
    edges (a multi-role credit like "Producer, Photography").

    Two fields added 2026-07-10 for AI Web Search candidates specifically
    (resolve_personnel_ai() now returns them; Wikipedia's raw {name, role}
    dicts never set these, so behavior there is unchanged):
    - evidence_scope/evidence_detail: normalize_personnel() only detects
      track scope from a numeric parenthetical INSIDE the role text
      (Wikipedia's "(5, 7)" style) -- it has no way to know a plain
      "Lead Vocals" role actually came from a "Track 5:" line in the AI
      tier's own structured response. When the candidate itself already
      declares a scope, trust that over normalize_personnel()'s guess.
    - ai_confirmed: whether the AI tier's own [confirmed]/[inferred] tag
      said this credit is tied to this specific track/release, or is
      general era/house-band knowledge. Missing (Wikipedia, or any other
      source) means the confirmed/inferred distinction doesn't apply at
      all for this source -- deliberately kept as None, not defaulted to
      True/False, so the UI can tell "not applicable" apart from a real
      answer (see confirmed_confidence/inferred_confidence below).

    confirmed_confidence/inferred_confidence added same day, for the
    Personnel Scout UI's manual override control (John, 2026-07-10): a
    human reviewer who independently checks an [inferred] credit and
    decides it's actually solid (his own example -- the Clancy Eccles
    house band roster, spot-checked and confirmed against a real source)
    should be able to upgrade it BEFORE committing, not just accept
    whatever confidence the AI tier assigned. Both values are only
    computed for genuine AI-tier candidates (checked via `'ai_confirmed'
    in c`, not truthiness -- a Wikipedia/MB/Discogs candidate never has
    this key at all) so the frontend can render the override control only
    where the distinction is real, and toggling between the two exact
    numbers already computed here avoids re-deriving or duplicating
    AI_INFERRED_CONFIDENCE_PENALTY client-side.
    """
    config = load_config()
    edges = []
    for c in candidates:
        name, role = c.get('name'), c.get('role')
        if not name or not role:
            continue
        if is_junk_name(name, config):
            continue
        is_ai_tier = 'ai_confirmed' in c
        for atom in normalize_personnel(role):
            base = atom['confidence']
            if is_ai_tier:
                confirmed_confidence = base
                inferred_confidence = max(0.1, base - AI_INFERRED_CONFIDENCE_PENALTY)
                confidence = confirmed_confidence if c.get('ai_confirmed') else inferred_confidence
            else:
                confirmed_confidence = inferred_confidence = None
                confidence = base
            edges.append({
                "name": name, "role": atom['role'], "relation_type": atom['relation_type'],
                "confidence": confidence, "provenance": provenance,
                "evidence_scope": c.get('evidence_scope') or atom['evidence_scope'],
                "evidence_detail": c.get('evidence_detail') if c.get('evidence_scope') else atom['evidence_detail'],
                "sources": c.get('sources'),
                "ai_confirmed": c.get('ai_confirmed') if is_ai_tier else None,
                "confirmed_confidence": confirmed_confidence,
                "inferred_confidence": inferred_confidence,
                # Ephemeral per-credit source links for the "click to
                # verify" modal (John, 2026-07-11) -- see
                # ai_engine.py's _credit_candidate_uris. Only meaningful
                # for AI-tier candidates; never persisted past this
                # preview response (see MB_CANDIDATE_LOG entries above,
                # which never include this field).
                "candidate_urls": c.get('candidate_urls') if is_ai_tier else None,
            })
    return edges


# ==========================================================================
# TIER 3: WIKIPEDIA (AUTOMATIC FALLBACK, AND STILL MANUALLY SEARCHABLE)
# ==========================================================================

def _extract_credits_from_wikitext(full_text):
    """
    Shared by both the manual search-and-pick flow (_fetch_content, below)
    and the automatic fallback (_auto_wikipedia_personnel) -- same
    regex-based Personnel/Musicians/Credits section extraction either way.
    Returns (raw_text, candidates) or (None, []) if no credit section
    was found.
    """
    combined_content = []
    for header in ["Personnel", "Musicians", "Credits"]:
        match = re.search(rf"(?i)==\s*{header}\s*==\n(.*?)(?=\n==[^=]|$)", full_text, re.DOTALL)
        if match and len(match.group(1).strip()) > 20: combined_content.append(match.group(1).strip())

    if not combined_content: return None, []

    full_extracted_text = "\n".join(combined_content)

    text = re.sub(r'\{\{[^|}]+\|([^}]+)\}\}', r'\1', full_extracted_text)
    text = re.sub(r'\[\[(?:[^|\]]*\|)?([^\]]+)\]\]', r'\1', text)
    text = re.sub(r'<ref.*?>.*?</ref>', '', text, flags=re.DOTALL)
    text = re.sub(r"'{3,}", "", text)
    text = re.sub(r"''", "", text)
    # Real bug, found live 2026-07-15: this article's actual credit lines
    # use "[[Name]]&nbsp;– role" -- HTML entities were never being
    # decoded at all, so the " – " split below never matched a single
    # one of them, silently dropping every band-member/musician credit
    # (only the bare-colon "X Credits:" lines, unaffected by this, ever
    # got through). html.unescape() alone isn't enough on its own either:
    # &nbsp; decodes to U+00A0 (a real but DIFFERENT character from a
    # plain space), which the split regex still wouldn't match -- also
    # normalized to a plain space.
    text = html.unescape(text).replace('\xa0', ' ')

    config = load_config()
    candidates = []
    for line in text.split('\n'):
        line = line.strip().strip('|').strip()
        if not line or any(x in line.lower() for x in ['colwidth=', 'style=', 'class=', 'title=']): continue
        line = re.sub(r'^[*#]+\s*', '', line)
        parts = re.split(r" – | - |:", line)
        if len(parts) < 2:
            continue

        left, right = parts[0].strip(), parts[1].strip()

        # A junk header (e.g. "Managed Care" -- an admin/business credit,
        # not personnel) can land on either side depending on which
        # direction the line turns out to use -- checked against BOTH
        # before deciding anything else, so it's excluded outright
        # regardless of orientation (John, 2026-07-15).
        if is_junk_role(left, config) or is_junk_role(right, config):
            continue

        # Real bug, found live 2026-07-15: not every Wikipedia credits
        # line follows "Person -- role(s)". Some use the reverse, "Role
        # header: Person, Person, Person" (confirmed against the actual
        # "Music from the Motion Picture" (10,000 Maniacs) article --
        # "Producer Credits: Andreas Laemmermann, Adam Zeitz, ...", "10,000
        # Maniacs Crew: Scott Barton, Colin Braeger", "Touring guitarist &
        # vocalist: Melanie Luciano"). The unconditional name=left/
        # role=right assumption inverted this: the header landed in
        # "name" and got repeated across every atom, while each real
        # person's name landed in "role" and got (mis)classified as if it
        # were role text.
        #
        # Two narrow, well-grounded signals (John, 2026-07-15, explicitly
        # declined a general structural left/right detector as too risky
        # to misread the working "Person -- role, role" lines this same
        # regex already handles correctly everywhere else):
        # 1. LEFT ends in a known generic collective-header suffix
        #    ("Credits"/"Crew") -- confirmed real idioms in this article.
        # 2. LEFT itself classifies as a REAL recognized role via the
        #    SAME classify_role() every other role text in this pipeline
        #    already trusts (not the ASSOCIATED_WITH 0.5 fallback) -- e.g.
        #    "touring guitarist & vocalist" matches the existing "ist$"
        #    pattern, no header suffix needed.
        header_match = re.match(r'(?i)^.+\s+(credits?|crew)$', left)
        _, left_conf = classify_role(left.lower(), config)
        if header_match or left_conf != 0.5:
            role = re.sub(r'(?i)\s+(credits?|crew)$', '', left).strip() if header_match else left
            for person in right.split(','):
                person = person.strip()
                if person:
                    candidates.append({"name": person, "role": role})
        else:
            candidates.append({"name": left, "role": right})

    return text, candidates


def _auto_wikipedia_personnel(artist, album):
    """
    Automatic tier-3 fallback: searches Wikipedia, takes the top-scored
    result (same scoring _search() already uses), fetches and extracts --
    no human pick required, since this only runs when MB+Discogs were
    already thin and the alternative is nothing at all. Never raises;
    returns an empty list on any failure.
    """
    try:
        search_query = f'"{album}" {artist} album'
        params = {"action": "query", "list": "search", "srsearch": search_query, "format": "json", "srlimit": 5}
        res = requests.get(API_URL, params=params, headers={'User-Agent': USER_AGENT}, timeout=10)
        res.raise_for_status()
        raw_results = res.json().get('query', {}).get('search', [])
        scored = [r for r in raw_results if album.lower() in r['title'].lower()]
        if not scored:
            return []
        title = scored[0]['title']

        params = {"action": "query", "prop": "revisions", "titles": title, "rvprop": "content", "rvslots": "main", "format": "json"}
        res = requests.get(API_URL, params=params, headers={'User-Agent': USER_AGENT}, timeout=10)
        res.raise_for_status()
        page_data = res.json()
        page_id = list(page_data['query']['pages'].keys())[0]
        if page_id == "-1":
            return []

        full_text = page_data['query']['pages'][page_id]['revisions'][0]['slots']['main']['*']
        _, candidates = _extract_credits_from_wikitext(full_text)
        return candidates
    except Exception:
        return []


# ==========================================================================
# TIER 4: AI WEB SEARCH (AUTOMATIC, ONLY IF STILL THIN AFTER WIKIPEDIA)
# ==========================================================================

def _auto_ai_personnel(artist, album, label=None, catalog_number=None):
    """
    Automatic last-resort AI tier, mirroring the original-year waterfall's
    AI Web Search tier -- only reached when MB+Discogs+Wikipedia together
    are still thin. Deliberately source-agnostic (see
    ai_engine.resolve_personnel_ai's own docstring for why AllMusic is
    never named in the prompt). Never raises; returns an empty list on
    any failure.

    label/catalog_number are MB's own confirmed release identity (see
    _resolve_waterfall's manifest read) -- passed through as
    disambiguating context, not required.
    """
    try:
        import ai_engine
        return ai_engine.resolve_personnel_ai(artist, album, label, catalog_number)
    except Exception:
        return []


def _search():
    data = request.json
    artist, album, year = data.get('artist', ''), data.get('album', ''), data.get('year', '')
    search_query = f'"{album}" {artist} album'
    if year: search_query += f" {year}"
    params = {"action": "query", "list": "search", "srsearch": search_query, "format": "json", "srlimit": 10}
    # Bounded, matching the pattern already used in the automatic
    # Wikipedia tier -- this call previously had no timeout at all, so a
    # slow/unreachable Wikipedia response would hang indefinitely with
    # zero feedback (John, 2026-07-08: "hangs... even after 60+ seconds").
    res = requests.get(API_URL, params=params, headers={'User-Agent': USER_AGENT}, timeout=10)
    res.raise_for_status()
    raw_results = res.json().get('query', {}).get('search', [])
    guarded_results = [{"title": r['title'], "pageid": r['pageid'], "score": 50 if album.lower() in r['title'].lower() else 0} for r in raw_results]
    guarded_results.sort(key=lambda x: x['score'], reverse=True)
    return jsonify({"status": "success", "results": guarded_results})

def _fetch_content():
    data = request.json
    title = data.get('title')
    params = {"action": "query", "prop": "revisions", "titles": title, "rvprop": "content", "rvslots": "main", "format": "json"}
    res = requests.get(API_URL, params=params, headers={'User-Agent': USER_AGENT}, timeout=10)
    res.raise_for_status()
    data = res.json()
    page_id = list(data['query']['pages'].keys())[0]
    if page_id == "-1": return jsonify({"status": "error", "message": "Page unavailable."})

    full_text = data['query']['pages'][page_id]['revisions'][0]['slots']['main']['*']
    text, raw_candidates = _extract_credits_from_wikitext(full_text)

    if text is None: return jsonify({"status": "error", "message": "No credit sections identified."})

    # Junk-filtered/pre-classified here too, same as the automatic tier
    # and the AllMusic paste path -- package credits never reach the
    # review table at all, regardless of which source found them.
    candidates = _classify_free_text_candidates(raw_candidates, "Wikipedia")

    return jsonify({"status": "success", "raw_text": text, "candidates": candidates})


# ==========================================================================
# TIER 4: ALLMUSIC (SEMI-MANUAL, TRUE LAST RESORT)
# ==========================================================================

def _extract_allmusic_credits(content):
    """
    Runs the AllMusic credits-table regex against a single string. Same
    regex previously living in tools/personnel/temp/parse_credits.py,
    ported from a stdin-reading CLI script into a route. Verified
    2026-07-08 against a real captured AllMusic credits table (21/21
    entries parsed correctly) -- the regex itself was never the problem,
    see _parse_allmusic_html's docstring for what actually was.

    [^>]* added after both class attributes -- real bug, John's report
    2026-08-07: pasting from Vivaldi produced zero matches while the
    identical paste from Firefox worked fine. Diagnosed against the
    actual failed-paste debug dump (data/personnel/debug/): Vivaldi's
    clipboard HTML serialization injects an inline style="..." attribute
    onto these spans (e.g. `<span class="artist" style="display:
    block;">`), which the old pattern's literal `class="artist">` could
    never match since it required the tag to close immediately after the
    class attribute. Firefox's clipboard HTML doesn't add that extra
    attribute, which is why only Firefox worked before this fix.
    """
    if not content:
        return []

    pattern = r'<span class="artist"[^>]*>\s*<a[^>]*>(.*?)</a>\s*</span>\s*<span class="artistCredits"[^>]*>(.*?)</span>'
    matches = re.findall(pattern, content, re.DOTALL)

    candidates = []
    for name, role in matches:
        clean_name = re.sub(r'<[^>]+>', '', name).strip()
        clean_role = re.sub(r'<[^>]+>', '', role).strip()
        if clean_name and clean_role:
            candidates.append({"name": clean_name, "role": clean_role})
    return candidates


def _parse_allmusic_html():
    """
    Parses AllMusic's #credits table HTML, pasted by the user into
    Personnel's own modal (the fetch itself stays 100% human-driven --
    see project_mb_contribution_tool memory's ToS research; this endpoint
    only ever receives HTML the user already copied in their own browser,
    it never fetches anything from AllMusic itself).

    Tries the html clipboard field first, falls back to plain -- a
    normal Ctrl+C on rendered text has the real markup in text/html, but
    copying from a "View Selection Source" page (John, 2026-07-08) is
    different: that page displays markup AS TEXT, so ITS OWN text/html
    is the browser's syntax-highlighting wrapper around that display,
    not the original page's markup. The literal source text lives in
    text/plain for that path instead. Confirmed live: the regex itself
    correctly parses a real captured AllMusic sample (21/21 entries) --
    the bug was reading the wrong clipboard field for the view-source
    case, not the parser.
    """
    data = request.json
    raw_candidates = _extract_allmusic_credits(data.get('html', ''))
    if not raw_candidates:
        raw_candidates = _extract_allmusic_credits(data.get('plain', ''))

    if not raw_candidates:
        # TEMP DIAGNOSTIC (John, 2026-07-08): a normal Firefox copy of the
        # rendered credits table failed to parse despite the regex being
        # verified correct against a real View-Source sample. Dumping the
        # actual received payload so the next failed paste can be inspected
        # directly instead of guessed at. Remove once the real-copy path
        # is confirmed working.
        try:
            debug_dir = config_handler.DATA_DIR / "personnel" / "debug"
            debug_dir.mkdir(parents=True, exist_ok=True)
            stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            (debug_dir / f"allmusic_paste_{stamp}_html.txt").write_text(data.get('html', ''), encoding="utf-8")
            (debug_dir / f"allmusic_paste_{stamp}_plain.txt").write_text(data.get('plain', ''), encoding="utf-8")
        except Exception:
            pass
        return jsonify({"status": "error", "message": "No recognizable credits table found in the pasted content."})

    # Junk-filtered/pre-classified here too (not just at eventual commit)
    # so package credits (photography, design, etc.) never show up in
    # the review table for John to have to notice and delete by hand.
    candidates = _classify_free_text_candidates(raw_candidates, "AllMusic")

    if not candidates:
        return jsonify({"status": "error", "message": "Found a credits table, but every entry was a non-musical package credit (photography, design, etc.) -- nothing to add."})

    return jsonify({"status": "success", "candidates": candidates})


# ==========================================================================
# COMMIT (SHARED BY EVERY TIER)
# ==========================================================================

def _log_mb_correction_candidate(mf_id, artist, album, name, target_id, relation_type, role,
                                  provenance, confidence, evidence_scope, evidence_detail,
                                  mb_recording_id=None, mb_target_mbid=None, sources=None,
                                  manually_reviewed=None, verification_tier=None,
                                  verified_source_url=None):
    """Appends one JSONL entry to MB_CANDIDATE_LOG. Never raises -- a
    logging failure must never break a real commit.

    mb_recording_id/mb_target_mbid let a future MB contribution tool
    build a real seeded /recording/{id}/edit URL (confirmed live
    2026-07-09 -- see project_mb_contribution_tool memory) without
    needing to re-derive them after the fact. Both are None for sources
    that never had them available (a free-text name with no MB artist
    match, an album-scoped credit with no single recording target) --
    that's expected, not an error; the MB contribution tool's own job is
    to do a live artist-name-search fallback for the missing mbid case.

    sources is the AI Web Search grounding chunks' site titles (John,
    2026-07-09, "can we 'hint' at the sources that the AI search
    referenced?") -- domain names only, never a URL (that's what
    verified_source_url, below, is for). Always None for MB/Discogs/
    manual provenance, which have no AI grounding to report.

    manually_reviewed (2026-07-11): True/False if a human touched this
    row's confidence status via Personnel Scout's manual override control
    (see personnel.js's updateConfidenceStatus), None if never touched --
    kept distinct from a bare confidence NUMBER so the MB submission tool
    can eventually say "a human verified this" in an edit note rather
    than just showing a higher number with no explanation of why.

    verification_tier (2026-07-11): one of MANUAL_VERIFICATION_TIERS'
    keys ("explicit"/"inferred"/"anecdotal") if this row went through the
    "click to verify" flow (a human clicked an AI-suggested source and
    judged the STRENGTH of what they found there), None otherwise. Kept
    separate from manually_reviewed -- that flag covers the quick per-row
    status dropdown, which is a binary confirm/un-confirm with no
    strength judgment attached. A row can have manually_reviewed=True and
    verification_tier=None (quick toggle only) or both set (toggle, then
    later click-verified) -- never assume one implies the other.

    verified_source_url (2026-07-13, John changed his mind on "titles
    only, no URLs" once he saw a real edit note with nothing clickable in
    it): the RESOLVED destination page's own URL, captured via
    window.location.href inside the verify window itself after a real
    human-driven page load -- e.g. the actual discogs.com/wikipedia.org
    page, never Gemini's opaque grounding-chunk redirect link
    (vertexaisearch.cloud.google.com/grounding-api-redirect/...), which
    stays exactly as off-limits as it always was. That distinction is
    load-bearing: a URL discovered by asking the browser "what page is
    this" after a genuine end-user navigation isn't a component of
    Google's Grounded Result the way the original redirect link is. Only
    ever set when verification_tier is also set (both come from the same
    click-to-verify submission); None for every other path."""
    entry = {
        "timestamp": datetime.now().isoformat(),
        "mf_id": mf_id, "artist": artist, "album": album,
        "name": name, "target_id": target_id,
        "relation_type": relation_type, "role": role,
        "provenance": provenance, "confidence": confidence,
        "evidence_scope": evidence_scope, "evidence_detail": evidence_detail,
        "mb_recording_id": mb_recording_id, "mb_target_mbid": mb_target_mbid,
        "sources": sources, "manually_reviewed": manually_reviewed,
        "verification_tier": verification_tier,
        "verified_source_url": verified_source_url,
    }
    try:
        MB_CANDIDATE_LOG.parent.mkdir(parents=True, exist_ok=True)
        with open(MB_CANDIDATE_LOG, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry) + "\n")
    except Exception as ex:
        print(f"⚠️ MB correction candidate log write failed: {ex}")


def _commit():
    """
    Shared commit path for every source. Rows already carrying a
    relation_type (MB/Discogs -- pre-classified, structured data) are
    written as-is via edge_store.upsert_edge(), no re-classification.
    Rows with only a free-text role (Wikipedia/AllMusic/manual entries)
    go through normalize_personnel()/classify_role() first, same as
    always. Either way, upsert_edge() handles dedup -- a re-commit of the
    same fact updates the existing row instead of duplicating it.

    Also logs a candidate MB correction (see MB_CANDIDATE_LOG above) for
    any committed edge whose provenance isn't MusicBrainz AND for which
    no MusicBrainz-provenance edge already exists for the same
    (target, relation_type) on this album -- i.e. something MB's own
    data doesn't have yet. The check is a single query per commit, not
    per row.
    """
    data = request.json
    artist, album, personnel = data.get('artist'), data.get('album'), data.get('personnel', [])

    # v2 (2026-11-15): the album is found by its EXACT identity, the same
    # hash Intelli-Tagger's commit gives it (hash_album_identity). 1.x used
    # "album_title LIKE %album% AND artist_name LIKE %artist% LIMIT 1", which
    # picked whichever partial match came first: a read-only replay against
    # the real database found 14 albums whose credits would land on another
    # album ("Up" -> "Stand Up", "ALICIA" -> "The Diary of Alicia Keys"...).
    # No match is now an honest stop, never a guess.
    mf_id = hash_album_identity(artist or "", album or "")
    res = db_engine.execute_query("SELECT mf_id FROM library_master WHERE mf_id = ? LIMIT 1", (mf_id,))
    if not res:
        # A handful of older albums carry an id that predates the current
        # hashing (5 of 1,365 on 2026-11-15). Second, still-exact step: the
        # whole artist AND album names, ignoring case. Accepted only when it
        # names exactly ONE album; never a partial match.
        exact = db_engine.execute_query(
            "SELECT mf_id FROM library_master WHERE lower(artist_name) = lower(?) AND lower(album_title) = lower(?)",
            ((artist or "").strip(), (album or "").strip()))
        if exact and len(exact) == 1:
            mf_id, res = exact[0]['mf_id'], exact
        elif exact and len(exact) > 1:
            return jsonify({"status": "error", "reason": "album_ambiguous",
                            "message": f"The database has {len(exact)} albums named \\u201c{artist} / {album}\\u201d, "
                                       f"so nothing was saved (Intelli-Tagger Studio won't guess which one). This needs sorting out in Database Tools."})
    if not res:
        return jsonify({"status": "error", "reason": "album_not_found",
                        "message": f"\u201c{artist} / {album}\u201d isn't in the Intelli-Tagger Studio database yet, so nothing was saved. "
                                   f"Run Intelli-Tagger on this album with database writing on, or check the Artist and Album spelling."})

    count = 0
    failed = []   # (name, reason): a credit that couldn't be saved is reported, never silently lost

    mb_rows = db_engine.execute_query(
        "SELECT target_id, relation_type FROM edges WHERE source_id=? AND source_type='album' AND provenance='MusicBrainz'",
        (mf_id,)
    )
    mb_known = {(r['target_id'], r['relation_type']) for r in mb_rows} if mb_rows else set()

    def _maybe_log_candidate(name, tid, relation_type, role, provenance, confidence, evidence_scope, evidence_detail,
                              mb_recording_id=None, mb_target_mbid=None, sources=None, manually_reviewed=None,
                              verification_tier=None, verified_source_url=None):
        if provenance != "MusicBrainz" and (tid, relation_type) not in mb_known:
            _log_mb_correction_candidate(
                mf_id, artist, album, name, tid, relation_type, role,
                provenance, confidence, evidence_scope, evidence_detail,
                mb_recording_id, mb_target_mbid, sources, manually_reviewed,
                verification_tier, verified_source_url,
            )

    for p in personnel:
        name = (p.get('name') or '').strip()
        if not name: continue
        try:
            count += _commit_one(p, name, mf_id, _maybe_log_candidate)
        except Exception as ex:
            print(f"Personnel commit failed for {name}: {ex}")
            failed.append({"name": name, "role": (p.get('role') or '').strip(), "reason": str(ex)})

    # Optional next step: Bio Builder, offered only when this artist has no
    # bio yet (John, 2026-11-15). Same artist identity key Bio Builder uses.
    bio_rows = db_engine.execute_query(
        "SELECT biography FROM library_artist WHERE mf_artist_id = ? LIMIT 1", (hash_artist_identity(artist or ""),))
    has_bio = bool(bio_rows and (bio_rows[0].get('biography') or '').strip())

    return jsonify({"status": "success" if not failed else "partial",
                    "count": count, "failed": failed, "has_bio": has_bio}), 200


def _commit_one(p, name, mf_id, _maybe_log_candidate):
    """
    Writes one staged credit; returns how many edges it produced. Split out
    of _commit (v2, 2026-11-15) so each credit succeeds or fails on its own
    and a failure is reported by name instead of a bare 500 that hid the
    credits already saved before it.
    """
    count = 0
    if name:   # the caller already skips blank names; kept as a guard

        tid = hash_artist_identity(name)
        # Real gap found live 2026-07-16: mb_target_mbid was already being
        # read off every candidate here (see _maybe_log_candidate below) and
        # forwarded to the MB-Submit JSONL log, but never reached
        # library_artist.mb_artist_id -- the actual identity table Personnel
        # Bridge (see project_playlist_maker_vision memory) needs a real
        # MBID on, not the bare name-hash target_id alone. Upsert instead of
        # INSERT OR IGNORE so a second commit for an already-known artist
        # can still backfill the MBID the first time it's actually
        # available; COALESCE never lets a later credit with no MBID
        # overwrite one a prior credit already resolved.
        db_engine.execute_query(
            """INSERT INTO library_artist (mf_artist_id, artist_name, mb_artist_id) VALUES (?, ?, ?)
               ON CONFLICT(mf_artist_id) DO UPDATE SET
                   mb_artist_id = COALESCE(excluded.mb_artist_id, library_artist.mb_artist_id)""",
            (tid, name, p.get('mb_target_mbid')), commit=True
        )

        if p.get('relation_type'):
            role = (p.get('role') or '').strip()
            if not role: return count
            confidence = p.get('confidence', 0.9)
            provenance = p.get('provenance', 'Intelli-Tagger Studio')
            evidence_scope = p.get('evidence_scope')
            evidence_detail = p.get('evidence_detail')
            edge_store.upsert_edge(
                source_type="album", source_id=mf_id, target_type="artist", target_id=tid,
                relation_type=p['relation_type'], role=role,
                confidence=confidence, provenance=provenance,
                evidence_scope=evidence_scope, evidence_detail=evidence_detail,
            )
            _maybe_log_candidate(
                name, tid, p['relation_type'], role, provenance, confidence, evidence_scope, evidence_detail,
                mb_recording_id=p.get('mb_recording_id'), mb_target_mbid=p.get('mb_target_mbid'),
                sources=p.get('sources'), manually_reviewed=p.get('manually_reviewed'),
                verification_tier=p.get('verification_tier'),
                verified_source_url=p.get('verified_source_url'),
            )
            count += 1
        else:
            role_string = (p.get('role') or '').strip()
            if not role_string: return count
            provenance = p.get('provenance', 'Wikipedia')
            # The screen's Tracks field (2026-12-15): once edited it decides
            # the scope (blank = whole album), the same mapping Database
            # Tools' track_scope uses. Absent = the field was never touched,
            # so a "(track 3)" written into the role still counts.
            track_scope = p.get('track_scope')

            for edge in normalize_personnel(role_string):
                if track_scope is not None:
                    track_scope = str(track_scope).strip()
                    edge['evidence_scope'] = 'track' if track_scope else 'album'
                    edge['evidence_detail'] = track_scope or None
                edge_store.upsert_edge(
                    source_type="album", source_id=mf_id, target_type="artist", target_id=tid,
                    relation_type=edge['relation_type'], role=edge['role'],
                    confidence=edge['confidence'], provenance=provenance,
                    evidence_scope=edge['evidence_scope'], evidence_detail=edge['evidence_detail'],
                    weight=edge['weight']
                )
                _maybe_log_candidate(name, tid, edge['relation_type'], edge['role'], provenance,
                                      edge['confidence'], edge['evidence_scope'], edge['evidence_detail'])
                count += 1

    return count
# --- END OF FILE personnel.py ---