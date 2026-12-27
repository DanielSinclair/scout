#!/usr/bin/env -S uv run -q --script
# /// script
# requires-python = ">=3.11"
# dependencies = ["pillow"]
# ///
"""Re-check stored frames that were saved as usable with the current placeholder / offline detector
(tools/camquality.py + tools/camocr.py) and mark provider "camera offline" cards unusable, so pages stop showing them
as the camera's last good image. Never deletes or rewrites an image file; only frames.usable / frames.flags change.

  uv run scripts/recheck_placeholders.py                 # dry run: counts + examples
  uv run scripts/recheck_placeholders.py --since-days 30 --apply
  RW_DATA=/var/lib/route-watch nice -n 15 ...            # on the droplet (as routewatch)
"""
from __future__ import annotations

import argparse
import collections
import os
import sqlite3
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [os.path.join(ROOT, "tools"), os.path.join(ROOT, "service")]
import camquality  # noqa: E402

DATA = os.environ.get("RW_DATA", os.path.join(ROOT, "data"))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--since-days", type=float, default=60)
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--no-ocr", action="store_true", help="hashes + flat-frame heuristic only")
    a = ap.parse_args()
    db = sqlite3.connect(os.path.join(DATA, "route_watch.db"), timeout=30)
    rows = db.execute("SELECT id, cam_id, path, flags FROM frames WHERE usable=1 AND path IS NOT NULL AND ts > ?",
                      (time.time() - a.since_days * 86400,)).fetchall()
    hits, cams, missing = collections.Counter(), collections.Counter(), 0
    upd = []
    for fid, cam, path, flags in rows:
        p = os.path.join(DATA, "frames", path)
        try:
            b = open(p, "rb").read()
        except OSError:
            missing += 1
            continue
        im = camquality.load(b)
        if im is None:
            continue
        why = camquality.known_placeholder(im)
        if not why and camquality.flat_centre(im)[0] < camquality.FLAT_SD and camquality.flat_centre(im)[1] >= 40:
            why = "no picture (flat frame)"
        if not why and not a.no_ocr:
            import camocr
            why = camocr.detect(im)
        if why:
            hits[why] += 1
            cams[cam] += 1
            fl = [f for f in (flags or "").split(",") if f]
            fl += [f for f in ("placeholder", "camera_offline") if f not in fl]
            upd.append((",".join(fl), fid))
    print(f"checked {len(rows)} usable frames ({missing} files missing): {sum(hits.values())} offline cards on {len(cams)} cameras")
    for k, n in hits.most_common():
        print(f"  {n:6d}  {k}")
    print("  cameras:", ", ".join(f"{c} ({n})" for c, n in cams.most_common(15)))
    if a.apply and upd:
        db.executemany("UPDATE frames SET usable=0, flags=? WHERE id=?", upd)
        db.commit()
        print(f"updated {len(upd)} frames (usable=0, +placeholder,camera_offline)")
    elif upd:
        print("dry run: re-run with --apply to mark them unusable")


if __name__ == "__main__":
    main()
