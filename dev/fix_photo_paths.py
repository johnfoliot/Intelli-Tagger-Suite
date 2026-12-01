# --- START OF FILE dev/fix_photo_paths.py ---
# ======================================================================
# Intelli-Tagger Studio: one-off fix after the project folder was renamed
# from "D:\MetaForge Suite" to "D:\Intelli-Tagger Suite" (December 2026).
#
# The database stores each artist photo's full path. This rewrites the
# old folder name in those paths to wherever the project lives now.
#
#   python dev\fix_photo_paths.py            shows what would change
#   python dev\fix_photo_paths.py --apply    backs up the database, then changes it
#
# Close Intelli-Tagger Studio first. Run it from an ordinary PowerShell
# window (not from inside the Claude app, which keeps its own private
# copy of AppData).
# ======================================================================
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from common import config_handler  # noqa: E402

OLD_PREFIX = "D:\\MetaForge Suite\\photos\\"
NEW_DIR = config_handler.PROJECT_ROOT / "photos"
DB = config_handler.DB_PATH


def main():
    apply = "--apply" in sys.argv
    print(f"Database: {DB}")
    print(f"Photos folder now: {NEW_DIR}")
    conn = sqlite3.connect(str(DB))
    rows = conn.execute(
        "SELECT mf_artist_id, photo_path FROM library_artist WHERE photo_path LIKE ?",
        (OLD_PREFIX + "%",)).fetchall()
    found = sum(1 for _, p in rows if (NEW_DIR / p[len(OLD_PREFIX):]).exists())
    print(f"Paths still pointing at the old folder: {len(rows)}")
    print(f"  of which the photo file exists in the new folder: {found}")
    if not rows:
        print("Nothing to change.")
        return
    if not apply:
        print("Nothing changed. Run again with --apply to update them.")
        return
    backup = DB.with_name(f"{DB.name}.pre-photo-paths-{datetime.now():%Y%m%d-%H%M%S}")
    dst = sqlite3.connect(str(backup))
    conn.backup(dst)
    dst.close()
    print(f"Backup written: {backup}")
    with conn:
        for artist_id, old in rows:
            conn.execute("UPDATE library_artist SET photo_path = ? WHERE mf_artist_id = ? AND photo_path = ?",
                         (str(NEW_DIR / old[len(OLD_PREFIX):]), artist_id, old))
    left = conn.execute("SELECT COUNT(*) FROM library_artist WHERE photo_path LIKE ?",
                        (OLD_PREFIX + "%",)).fetchone()[0]
    print(f"Updated {len(rows)} paths. Still pointing at the old folder: {left}")


if __name__ == "__main__":
    main()

# --- END OF FILE dev/fix_photo_paths.py ---
