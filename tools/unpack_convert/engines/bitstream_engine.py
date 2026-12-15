# --- START OF FILE bitstream_engine.py ---
# ======================================================================
# Intelli-Tagger Studio Spoke: Bitstream Engine
# Role: Executes FFmpeg conversion and surgical ID3 enforcement.
# Build 7.5.0: Per-Disc Track Count Reporting (multi-disc offset source).
# ======================================================================
import os
import re
import subprocess
from pathlib import Path
from common.mf_events import event, signal   # v2: events, not HTML (see common/mf_events.py)
from mutagen.id3 import ID3, ID3NoHeaderError, TXXX, TPE1, TALB, TIT2, TRCK, TPOS
from common.config_handler import FFMPEG_EXE, MP3VAL_EXE, DATA_DIR
from common.audio_check import mp3val_problems

# --- [ PROTOCOLS ] ---
EXTENSIONS_TO_CONVERT = {'.flac', '.ape', '.wav', '.m4a', '.wma', '.ogg', '.aiff', '.aif', '.wv', '.shn', '.tta'}
ID3_WHITELIST = {'TIT2', 'TPE1', 'TALB', 'TRCK', 'TYER', 'TDRC', 'TCON', 'TPOS'}
REMEDIATION_LOG = DATA_DIR / "repair" / "remediation_queue.log"

# Disc-track file names ("2-05 Daddy Blues.mp3", "10-03 Till Then.mp3").
# Real bug (John, 2026-12-15, Hank Thompson 1946-1964 box set): track
# numbers used to be read as "the number at the start of the name", so
# "2-05" read as track 2. Every file on a disc then looked like the same
# track, deduplication kept one and skipped the rest, and that one was
# renamed "202 - ... - 05 Title". The disc part is capped at 2 digits so
# a year ("1985-01 ...") is never mistaken for a disc number.
_DISC_TRACK_RE = re.compile(r'^(\d{1,2})-(\d{1,3})(?=[\s\.\-_]|$)')
_LEADING_NUM_RE = re.compile(r'^(\d+)')


def _track_number(name):
    """The track number a file name claims, or None. "2-05 Title" -> 5."""
    m = _DISC_TRACK_RE.match(name)
    if m:
        return int(m.group(2))
    m = _LEADING_NUM_RE.match(name)
    return int(m.group(1)) if m else None


def _strip_track_prefix(stem):
    """The stem without its leading track (or disc-track) number."""
    m = _DISC_TRACK_RE.match(stem) or _LEADING_NUM_RE.match(stem)
    if m:
        stem = stem[m.end():]
    return stem.lstrip(' .-_').strip()


def _queue_for_repair(file_path, reason):
    """Appends a file to data/repair/remediation_queue.log for tools/repair to rebuild."""
    resolved = str(Path(file_path).resolve())
    REMEDIATION_LOG.parent.mkdir(parents=True, exist_ok=True)
    existing_paths = set()
    if REMEDIATION_LOG.exists():
        for line in REMEDIATION_LOG.read_text(encoding="utf-8").splitlines():
            existing_paths.add(line.split("|")[0].strip())
    if resolved not in existing_paths:
        text = REMEDIATION_LOG.read_text(encoding="utf-8") if REMEDIATION_LOG.exists() else ""
        with open(REMEDIATION_LOG, "a", encoding="utf-8") as f:
            # Never glue onto a last line that has no newline.
            f.write(("\n" if text and not text.endswith("\n") else "") + f"{resolved} | {reason}\n")


def _check_mp3val(mp3_path):
    """
    Runs mp3val in fix mode (handles container/header-level issues), then
    re-checks. If corruption remains, queues the file for tools/repair's
    FFmpeg raw-stream rebuild. Returns True if the file was queued.
    """
    try:
        # mp3val always exits 0 (measured 2026-11-16); damage shows only as
        # WARNING/ERROR lines, so the 1.x return-code test never queued anything.
        if not mp3val_problems(mp3_path):
            return False
        subprocess.run([str(MP3VAL_EXE), "-f", str(mp3_path)], capture_output=True, timeout=30)
        if mp3val_problems(mp3_path):
            _queue_for_repair(mp3_path, "Bitstream Data Corruption (Unpack/Convert)")
            return True
    except Exception:
        pass
    return False

def process_targets(root, artist, album, category, report_data, disc_num=1, total_discs=1, offset=0, is_multidisc=False, do_norm=False):
    """
    Identifies audio targets and executes conversion or normalization.

    Build 7.5.0: records this disc's track count in
    report_data['disc_track_counts'][disc_num] for unpack_convert.py to
    build the next disc's album-wide TRCK offset from. Real bug, found in
    the 2026-10-01 review: the orchestrator used to compute that offset by
    counting every audio file left in the disc folder afterward -- which
    also counted preserved failed sources and skipped duplicate MP3s, so
    one bad track or one duplicate inflated every later disc's TRCK.

    The recorded count is the highest per-disc track number among this
    disc's deduplicated targets -- counted BEFORE conversion, so a track
    that fails to convert still holds its slot. Album-wide numbering then
    stays aligned with the real disc layout once that track is repaired.
    """
    disc_note = f" (disc {disc_num} of {total_discs})" if is_multidisc else ""
    yield event("step", f"Step 2: Converting to MP3(V0) and cleaning metadata{disc_note}")

    if 'failed_targets' not in report_data:
        report_data['failed_targets'] = []
    report_data.setdefault('disc_track_counts', {})


    already_flagged = set(report_data['failed_targets'])
    all_files = [
        f for f in root.iterdir()
        if f.is_file() and (f.suffix.lower() in EXTENSIONS_TO_CONVERT or f.suffix.lower() == '.mp3')
        and f.name not in already_flagged
    ]

    if not all_files:
        report_data['disc_track_counts'][disc_num] = 0
        yield signal("progress", phase=2, current=1, total=1)
        return

    # 2. SORTING
    def _strict_track_key(path):
        track_num = _track_number(path.name)
        if track_num is None:
            track_num = 999
        ext_priority = 0 if path.suffix.lower() != '.mp3' else 1
        return (track_num, ext_priority, path.name)

    all_files.sort(key=_strict_track_key)

    # 3. DEDUPLICATION
    final_targets = []
    seen_tracks = set()
    for f_p in all_files:
        track_id = _track_number(f_p.name)
        if track_id is not None:
            if track_id in seen_tracks: continue
            seen_tracks.add(track_id)
        final_targets.append(f_p)

    total_to_process = len(final_targets)
    disc_max_track = 0

    # --- [ EMBEDDED ART RESCUE ] ---
    art_dir = root / "art"
    if not art_dir.exists() or not any(art_dir.iterdir()):
        if final_targets:
            _rescue_embedded_art(final_targets[0], root)

    # 4. EXECUTION LOOP
    for idx, f_p in enumerate(final_targets, 1):
        claimed_track = _track_number(f_p.name)

        original_stem = f_p.stem
        parts = original_stem.split(" - ")
        if len(parts) >= 3:
            extracted_title = parts[-1].strip()
        elif len(parts) == 2:
            extracted_title = parts[1].strip()
        else:
            extracted_title = _strip_track_prefix(original_stem)

        mp3_path = None

        if is_multidisc and claimed_track:
            filing_id = str(claimed_track) if claimed_track >= 100 else str((disc_num * 100) + claimed_track)
        else:
            filing_id = str(claimed_track if claimed_track else idx)

        # Track this disc's length from the target list itself (before
        # conversion), not from whatever survives on disk afterward.
        per_disc_track = int(filing_id) % 100 if int(filing_id) >= 100 else int(filing_id)
        disc_max_track = max(disc_max_track, per_disc_track)

        is_already_mp3 = f_p.suffix.lower() == '.mp3'

        # v2 (John, 2026-11-13): everything done to one file is collected
        # and reported as ONE "track" entry (file name as the headline), so
        # each track stands apart instead of a wall of 2-3 lines per file.
        # Errors still go out on their own, straight away.
        actions = []
        if not is_already_mp3 or do_norm:
            success = False
            # _convert_to_mp3 reports its output file in the event itself
            # ("output"), instead of the 1.x scrape of "Converted: <name></div>"
            # out of the HTML it had just built.
            for ev in _convert_to_mp3(f_p, artist, filing_id, extracted_title, do_norm, report_data):
                if ev.get("output"):
                    success = True
                    mp3_path = f_p.parent / ev["output"]
                    actions.append(ev["text"])
                elif ev.get("action"):
                    actions.append(ev["text"])
                else:
                    yield ev
            if not success:
                report_data['failed_targets'].append(f_p.name)
        else:
            mp3_path = _rename_existing_mp3(f_p, artist, filing_id, extracted_title)
            actions.append("Existing MP3: renamed")

        # 5. METADATA ENFORCEMENT
        if mp3_path:
            # Physical filename keeps the 3-digit disc+track enumerator
            # (filing_id, e.g. "205") so files sort correctly on disk.
            # The ID3 TRCK tag, however, should be the album-wide running
            # count across all discs (offset is the cumulative track count
            # of every prior disc, computed by unpack_convert.py from
            # report_data['disc_track_counts']) -- per-disc-only numbering
            # here would make disc 2+ restart at 1 in the tags even though
            # the files are correctly enumerated.
            metadata_track = str(offset + per_disc_track) if is_multidisc else str(per_disc_track)
            _enforce_metadata_truth(mp3_path, artist, album, extracted_title, metadata_track, category, disc_num, total_discs, is_multidisc)

            where = f"disc {disc_num}, track {metadata_track}" if is_multidisc else f"track {metadata_track}"
            actions.append(f"metadata cleaned ({where})")

            if mp3_path.name not in report_data['conversion']:
                report_data['conversion'].append(mp3_path.name)

            # 6. BITSTREAM VALIDATION (mp3val runs on every resulting file)
            damaged = _check_mp3val(mp3_path)
            summary = ", ".join(actions)
            yield event("track", summary[:1].upper() + summary[1:], file=mp3_path.name)
            if damaged:
                yield event("warning", "Damage found in the MP3 stream; queued for Repair", file=mp3_path.name)

        yield signal("progress", phase=2, current=idx, total=total_to_process)

    report_data['disc_track_counts'][disc_num] = disc_max_track

def _rescue_embedded_art(source_file, root):
    """Extracts image stream from source audio for Step 4 discovery."""
    art_dir = root / "art"
    art_dir.mkdir(parents=True, exist_ok=True)
    out_path = art_dir / "rescued_embedded_art.jpg"

    cmd = [
        str(FFMPEG_EXE), "-i", str(source_file),
        "-an", "-vcodec", "mjpeg",
        "-frames:v", "1",
        str(out_path), "-y", "-loglevel", "quiet"
    ]
    try:
        subprocess.run(cmd, timeout=5)
        if out_path.exists() and out_path.stat().st_size == 0:
            out_path.unlink()
    except Exception:
        pass

def _convert_to_mp3(f_path, artist, filing_id, title, do_norm, report_data):
    """Standardizes bitstream to MP3 VBR(V0)."""
    out_name = f"{filing_id} - {artist} - {title}.mp3"
    out_path = f_path.parent / out_name

    work_path = out_path
    is_same_file = f_path.resolve() == out_path.resolve()

    if is_same_file:
        work_path = out_path.with_suffix('.tmp.mp3')

    cmd = [str(FFMPEG_EXE), "-i", str(f_path)]
    if do_norm:
        cmd.extend(["-af", "loudnorm=I=-16:TP=-1.5:LRA=11"])

    cmd.extend([
        "-codec:a", "libmp3lame", "-q:a", "0",
        "-map_metadata", "0", "-id3v2_version", "3",
        str(work_path), "-y", "-loglevel", "error"
    ])

    res = subprocess.run(cmd)

    if res.returncode == 0 and work_path.exists():
        if is_same_file:
            f_path.unlink()
            work_path.rename(out_path)
        else:
            try:
                if f_path.name not in report_data['deletions']:
                    report_data['deletions'].append(f_path.name)
                os.remove(f_path)
            except: pass

        yield event("detail", "Converted to MP3 (V0)", file=out_name, output=out_name)
        if do_norm:
            yield event("detail", "loudness normalized", file=out_name, action=True)
    else:
        _queue_for_repair(f_path, "FFmpeg Conversion Failure - Source Likely Corrupted")
        yield event("error", "Conversion failed; the source was kept and queued for Repair", file=f_path.name)

def _rename_existing_mp3(f_path, artist, filing_id, title):
    """Aligns existing MP3 filenames with the standard."""
    out_name = f"{filing_id} - {artist} - {title}.mp3"
    out_path = f_path.parent / out_name

    if f_path.resolve() != out_path.resolve():
        try:
            if out_path.exists(): out_path.unlink()
            f_path.rename(out_path)
        except: return f_path
    return out_path

def _clean_filename_stem(stem, artist):
    """Surgical removal of existing sequence noise."""
    clean = re.sub(r'^\d+[\s\.\-_]*', '', stem)
    if artist.lower() in clean.lower():
        clean = re.compile(re.escape(artist), re.IGNORECASE).sub('', clean)
    return clean.strip(" .-_")

def _enforce_metadata_truth(f_path, artist, album, title, track, category, disc_num, total_discs, is_multidisc):
    """Surgically purges junk and injects truth per Directive IX."""
    try:
        tags = ID3(str(f_path))
        to_delete = [k for k in tags.keys() if not any(k.startswith(w) for w in ID3_WHITELIST)]
        for key in to_delete: tags.delall(key)

        tags.add(TPE1(encoding=1, text=[artist]))
        tags.add(TALB(encoding=1, text=[album]))
        tags.add(TIT2(encoding=1, text=[title]))
        tags.add(TRCK(encoding=1, text=[track]))
        if is_multidisc:
            tags.add(TPOS(encoding=1, text=[f"{disc_num}/{total_discs}"]))
        if category:
            tags.add(TXXX(encoding=1, desc='CATEGORY', text=[category]))
        # save() alone doesn't downgrade v2.4-native frames (e.g. TDRC ->
        # TYER) even when v2_version=3 is requested -- must call this first.
        tags.update_to_v23()
        tags.save(v2_version=3)
    except ID3NoHeaderError:
        tags = ID3()
        tags.add(TPE1(encoding=1, text=[artist]))
        tags.add(TALB(encoding=1, text=[album]))
        tags.add(TIT2(encoding=1, text=[title]))
        tags.add(TRCK(encoding=1, text=[track]))
        if is_multidisc:
            tags.add(TPOS(encoding=1, text=[f"{disc_num}/{total_discs}"]))
        if category:
            tags.add(TXXX(encoding=1, desc='CATEGORY', text=[category]))
        tags.update_to_v23()
        tags.save(str(f_path), v2_version=3)

# --- END OF FILE bitstream_engine.py ---
