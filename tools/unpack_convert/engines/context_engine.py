# --- START OF FILE context_engine.py ---
# ======================================================================
# Intelli-Tagger Studio Spoke: Context Engine
# Role: Manages .env parsing, manifest generation, and forensic auditing.
# Build 7.5.0: Audit Log Records Failed + Preserved Sources.
# Physical Location: \tools\unpack_convert\engines\context_engine.py
# ======================================================================
import re
import json
import time
import os
from pathlib import Path
from flask import jsonify
from common import config_handler
from common.mf_events import album_log_path

def _read_env_fresh(env_path):
    """
    Internal Helper: Physically reads the .env file as text.
    Ensures 100% synchronization with disk state per Directive III.3.
    """
    target_env = Path(env_path)
    if not target_env.exists():
        target_env = config_handler.ENV_PATH
    
    if target_env.exists():
        try:
            return target_env.read_text(encoding='utf-8')
        except Exception:
            return ""
    return ""

def get_policy(env_path):
    """
    Retrieves current filing policy from .env via fresh physical read.
    """
    content = _read_env_fresh(env_path)
    if content:
        p_match = re.search(r'MF_FILING_POLICY\s*=\s*"?([^"\s\n\r]*)', content)
        if p_match:
            return p_match.group(1).strip().upper()
    return "STANDARD"

def handle_interview_fetch(env_path):
    """
    Retrieves fresh system context for UI synchronization.
    This is called every time the tool is loaded in the SPA Stage.
    """
    content = _read_env_fresh(env_path)
    
    # 1. Atomic Policy Sync
    policy = "STANDARD"
    p_match = re.search(r'MF_FILING_POLICY\s*=\s*"?([^"\s\n\r]*)', content)
    if p_match:
        policy = p_match.group(1).strip().upper()

    # 2. Atomic Consent Sync
    consent = False
    c_match = re.search(r'MF_UNPACKER_CONSENT\s*=\s*"?([^"\s\n\r]*)', content)
    if c_match:
        consent = c_match.group(1).strip().upper() == "TRUE"

    # 3. Category Discovery (For Enhanced Policy)
    categories = []
    if policy == "ENHANCED":
        cat_path = config_handler.APPDATA_MF / "categories.json"
        if cat_path.exists():
            try:
                cat_data = json.loads(cat_path.read_text(encoding='utf-8'))
                categories = cat_data.get('silos', [])
            except Exception:
                pass

    # 4. Locked Filing Category (John's report, 2026-08-11: the in-memory-
    #    only version reset on every full app restart, which read as "the
    #    locks are gone" -- persisted the same way Consent already is.)
    locked_category = ""
    l_match = re.search(r'MF_UNPACKER_LOCKED_CATEGORY\s*=\s*"?([^"\r\n]*)', content)
    if l_match:
        locked_category = l_match.group(1).strip().strip('"')

    # 5. Locked Filing Artist (John's request, 2026-08-14: same lock
    #    pattern as Filing Category, for the same reason -- a run of
    #    consecutive albums by one artist shouldn't require retyping it
    #    each time).
    locked_artist = ""
    a_match = re.search(r'MF_UNPACKER_LOCKED_ARTIST\s*=\s*"?([^"\r\n]*)', content)
    if a_match:
        locked_artist = a_match.group(1).strip().strip('"')

    return jsonify({
        "status": "success",
        "policy": policy,
        "categories": sorted(categories),
        "stored_consent": consent,
        "locked_category": locked_category,
        "locked_artist": locked_artist
    })

def write_audit_log(root, report_data, inside_run=False):
    """
    Writes or Appends to the forensic Intelli-Tagger.log.
    Build 7.4.0: Maintained forensic track count logging.
    Build 7.5.0 (2026-10-01 review): now also records
      - FAILED: report_data['failed_targets'] -- sources an engine tried
        and could not process. janitor_engine's SAFETY ALERT has always
        said "Check Intelli-Tagger.log" for these, but they were never
        actually written here.
      - PRESERVED: report_data['preserved'] -- source files no engine
        processed at all (janitor_engine Build 7.3.0 keeps them instead
        of deleting), plus any CUE sheet kept alongside them for retry.
    """
    log_path = album_log_path(root)
    timestamp = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime())

    if inside_run:
        # v2 (Phase 0.3): the run already has its own block in the log
        # (common/mf_events.run_stream writes the header, every event, and
        # the "Finished" footer), so the summary sits inside it as a
        # sub-section instead of opening a second banner of its own.
        log_content = ["", "SUMMARY"]
    else:
        log_content = [
            f"\n{'='*60}",
            f"INTELLI-TAGGER STUDIO AUDIT LOG | {timestamp}",
            f"Intelli-Tagger Studio Process: {report_data.get('phase', 'Unpack & Convert')}",
            f"{'-'*60}"
        ]

    # Forensic Track Count Persistence
    final_count = report_data.get('final_track_count', 0)
    log_content.append(f"TRACKS: {final_count} audio files identified in final structure.")
    
    if report_data.get('extraction'):
        source_name = report_data['extraction'].get('source', 'Unknown')
        unpacked_count = report_data['extraction'].get('count', 0)
        if unpacked_count > 0:
            log_content.append(f"SOURCE: {source_name}")
            log_content.append(f"UNPACKED: {unpacked_count} files.")

    if report_data.get('conversion'):
        log_content.append(f"CONVERSION: Converted {len(report_data['conversion'])} files to MP3 VBR (V0).")
        for f in sorted(report_data['conversion']):
            log_content.append(f"  > {f}")

    if report_data.get('artwork'):
        log_content.append(f"ARTWORK: Moved {len(report_data['artwork'])} images to /art folder.")
        for f in sorted(report_data['artwork']):
            log_content.append(f"  [+] {f}")

    if report_data.get('deletions'):
        log_content.append(f"PURGE: Permanently deleted {len(report_data['deletions'])} legacy files:")
        for f in sorted(report_data['deletions']):
            log_content.append(f"  [X] {f}")

    if report_data.get('failed_targets'):
        failed = sorted(set(report_data['failed_targets']))
        log_content.append(f"FAILED: {len(failed)} source file(s) could not be processed and were preserved for retry:")
        for f in failed:
            log_content.append(f"  [!] {f}")

    if report_data.get('preserved'):
        preserved = sorted(set(report_data['preserved']))
        log_content.append(f"PRESERVED: {len(preserved)} unprocessed source file(s) kept (no engine handled them):")
        for f in preserved:
            log_content.append(f"  [?] {f}")

    log_content.append("" if inside_run else f"{'='*60}\n")

    try:
        with open(log_path, 'a', encoding='utf-8') as f:
            f.write("\n".join(log_content))
    except Exception:
        pass

def update_consent_status(env_path, status_str):
    """
    Physically updates the .env file to persist the Unpacker Consent choice.
    """
    target_env = Path(env_path)
    if not target_env.exists():
        target_env = config_handler.ENV_PATH
    
    if not target_env.exists(): 
        return
    
    content = target_env.read_text(encoding='utf-8')
    key = "MF_UNPACKER_CONSENT"
    value = status_str.upper()
    
    # Surgical Regex Update to preserve other .env keys
    pattern = re.compile(rf'^{key}\s*=.*$', re.MULTILINE)
    
    if pattern.search(content):
        new_content = pattern.sub(f"{key}={value}", content)
    else:
        new_content = content.rstrip() + f"\n{key}={value}\n"
        
    target_env.write_text(new_content, encoding='utf-8')

def update_locked_category(env_path, category):
    """
    Physically updates the .env file to persist the locked Filing Category
    (or clear it, when category is empty/None) -- same surgical-regex
    pattern as update_consent_status, so this key coexists cleanly with
    every other .env value.
    """
    target_env = Path(env_path)
    if not target_env.exists():
        target_env = config_handler.ENV_PATH

    if not target_env.exists():
        return

    content = target_env.read_text(encoding='utf-8')
    key = "MF_UNPACKER_LOCKED_CATEGORY"
    value = (category or "").strip()

    pattern = re.compile(rf'^{key}\s*=.*$', re.MULTILINE)

    if pattern.search(content):
        new_content = pattern.sub(f'{key}="{value}"', content)
    else:
        new_content = content.rstrip() + f'\n{key}="{value}"\n'

    target_env.write_text(new_content, encoding='utf-8')

def update_locked_artist(env_path, artist):
    """
    Physically updates the .env file to persist the locked Filing Artist
    (or clear it, when artist is empty/None) -- same surgical-regex
    pattern as update_locked_category.
    """
    target_env = Path(env_path)
    if not target_env.exists():
        target_env = config_handler.ENV_PATH

    if not target_env.exists():
        return

    content = target_env.read_text(encoding='utf-8')
    key = "MF_UNPACKER_LOCKED_ARTIST"
    value = (artist or "").strip()

    pattern = re.compile(rf'^{key}\s*=.*$', re.MULTILINE)

    if pattern.search(content):
        new_content = pattern.sub(f'{key}="{value}"', content)
    else:
        new_content = content.rstrip() + f'\n{key}="{value}"\n'

    target_env.write_text(new_content, encoding='utf-8')

def generate_manifest(root, artist, album, category, library_type, track_count=0):
    """
    Creates the JSON manifest for Step 2 ingestion (Intelli-Tagger).
    Build 7.4.0: Includes 'working_directory' for frictionless tool handoff.
    """
    manifest_path = root / "manifest.json"
    local_ts = time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime())
    
    data = {
        "artist_seed": artist,
        "album_seed": album,
        "category_seed": category,
        "library_type": library_type,
        "track_count": track_count,
        "working_directory": str(root.resolve()),
        "prepared_at": local_ts
    }
    
    try:
        manifest_path.write_text(json.dumps(data, indent=4), encoding='utf-8')
    except Exception:
        pass

# --- END OF FILE context_engine.py ---
