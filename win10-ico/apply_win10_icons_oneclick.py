#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""One-click Windows 10 icon setup for Win11-icon-theme.

Run on Windows (Python 3.8+, standard library only) from any directory:

    python win10-ico/apply_win10_icons_oneclick.py

What it does:
  1. Reads the local Windows system .mun resources under C:\\Windows\\WinSxS
     (no Microsoft icons are shipped with this repository).
  2. Extracts the maximum-resolution PNG frame of each approved icon group
     and verifies it against SHA-256 hashes in win10-icon-manifest.json.
  3. Replaces the corresponding src/ PNG (or SVG wrapper with embedded PNG)
     files and removes the obsolete SVG / links entries, reproducing the
     exact icon tree of the prepared branch on the main branch.
  4. Does NOT commit, stage or push anything. The generated PNGs remain
     uncommitted in the working tree so distribution keeps zero
     Microsoft-derived icon assets.

Options:
  --dry-run         Extract and verify only, do not touch any file.
  --force-branch    Allow running on a branch other than main.
  --allow-dirty     Allow running with uncommitted changes.
  --skip-verify     Ignore SHA-256 mismatches (different Windows builds may
                    renumber icon groups; results are unverified).
  --win-dir PATH    Windows directory (default: C:\\Windows).
"""

from __future__ import annotations

import argparse
import base64
import glob
import hashlib
import io
import json
import os
import struct
import subprocess
import sys
from typing import Dict, List, Optional, Tuple

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
sys.path.insert(0, HERE)
from pe_icons import PEFile, raw_icon_to_png  # noqa: E402
from extract_win10_ico import mun_groups_raw  # noqa: E402

MANIFEST = os.path.join(HERE, "win10-icon-manifest.json")


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def git(*args: str) -> str:
    return subprocess.check_output(["git", *args], cwd=REPO, text=True).strip()


def svg_embed(png: bytes, size: int = 32) -> bytes:
    """Wrap a full-resolution PNG in a scalable SVG container.

    Cinnamon renders some category icons via Gtk.IconSize.BUTTON; raw PNGs
    in those directories are not scaled down, while an SVG container is.
    """
    w, h = struct.unpack(">II", png[16:24])
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<svg xmlns="http://www.w3.org/2000/svg" xmlns:xlink="http://www.w3.org/1999/xlink" '
        'width="%d" height="%d" viewBox="0 0 %d %d">'
        '<image xlink:href="data:image/png;base64,%s" width="%d" height="%d"/></svg>\n'
        % (size, size, w, h, base64.b64encode(png).decode("ascii"), w, h)
    ).encode("utf-8")


def candidate_mun_files(win_dir: str, mun_name: str) -> List[str]:
    patterns = [
        os.path.join(win_dir, "WinSxS", "*", mun_name),
        os.path.join(win_dir, "System32", mun_name),
    ]
    found: List[str] = []
    for pat in patterns:
        found.extend(glob.glob(pat))
    # newest WinSxS version first
    return sorted(set(found), key=lambda p: os.path.basename(os.path.dirname(p)), reverse=True)


def extract_sources(manifest: dict, win_dir: str, skip_verify: bool) -> Dict[str, bytes]:
    pe_cache: Dict[str, Dict[int, list]] = {}
    blobs: Dict[str, bytes] = {}
    failures: List[str] = []
    for key, spec in sorted(manifest["sources"].items()):
        mun, rid, expected = spec["mun"], int(spec["group"]), spec["sha256"]
        chosen: Optional[bytes] = None
        for path in candidate_mun_files(win_dir, mun):
            if path not in pe_cache:
                try:
                    pe = PEFile(open(path, "rb").read())
                    pe_cache[path] = {int(k): v for k, v in mun_groups_raw(pe)}
                except Exception as exc:  # noqa: BLE001
                    print("  [warn] cannot parse %s: %s" % (path, exc))
                    pe_cache[path] = {}
            group = pe_cache[path].get(rid)
            if not group:
                continue
            best = max(group, key=lambda item: item[1])
            try:
                png, _, _ = raw_icon_to_png(best[3])
            except Exception as exc:  # noqa: BLE001
                print("  [warn] cannot convert %s group %d: %s" % (mun, rid, exc))
                continue
            if skip_verify or sha(png) == expected:
                chosen = png
                break
            print("  [warn] %s (%s group %d) hash mismatch: %s != %s"
                  % (key, mun, rid, sha(png)[:12], expected[:12]))
        if chosen is None:
            failures.append("%s (%s group %d)" % (key, mun, rid))
        else:
            blobs[key] = chosen
    if failures:
        raise RuntimeError("Failed to extract/verify %d source icon(s): %s\n"
                           "This usually means a different Windows build renumbers icon groups.\n"
                           "Use --skip-verify only if you accept unverified icons."
                           % (len(failures), ", ".join(failures)))
    return blobs


def build_payloads(manifest: dict, blobs: Dict[str, bytes], skip_verify: bool) -> Dict[str, bytes]:
    out: Dict[str, bytes] = {}
    for target in manifest["targets"]:
        png = blobs[target["source"]]
        data = svg_embed(png) if target.get("embed_svg") else png
        if not skip_verify and sha(data) != target["sha256"]:
            raise RuntimeError("Target hash mismatch for %s: %s != %s"
                               % (target["path"], sha(data)[:12], target["sha256"][:12]))
        out[target["path"]] = data
    return out


def apply_changes(manifest: dict, payloads: Dict[str, bytes]) -> Tuple[int, int]:
    removed = 0
    for rel in manifest["deletes"]:
        path = os.path.join(REPO, *rel.split("/"))
        if os.path.isfile(path) or os.path.islink(path):
            os.remove(path)
            removed += 1
    for rel, data in sorted(payloads.items()):
        path = os.path.join(REPO, *rel.split("/"))
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as fh:
            fh.write(data)
        if sha(data) != next(t["sha256"] for t in manifest["targets"] if t["path"] == rel):
            raise RuntimeError("Verification failed after writing %s" % rel)
    return removed, len(payloads)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--dry-run", action="store_true", help="extract and verify only")
    ap.add_argument("--force-branch", action="store_true", help="allow non-main branch")
    ap.add_argument("--allow-dirty", action="store_true", help="allow uncommitted changes")
    ap.add_argument("--skip-verify", action="store_true", help="ignore SHA-256 mismatches")
    ap.add_argument("--win-dir", default=r"C:\Windows", help="Windows directory")
    args = ap.parse_args()

    if os.name != "nt":
        print("ERROR: this script must run on Windows.")
        return 1
    if not os.path.isfile(MANIFEST):
        print("ERROR: manifest not found: %s" % MANIFEST)
        return 1
    manifest = json.load(open(MANIFEST, encoding="utf-8"))

    try:
        branch = git("symbolic-ref", "--short", "HEAD")
    except subprocess.CalledProcessError:
        print("ERROR: not inside a git branch.")
        return 1
    if branch != "main" and not args.force_branch:
        print("ERROR: current branch is '%s', expected 'main'. "
              "Switch to main or pass --force-branch." % branch)
        return 1
    dirty = git("status", "--porcelain")
    if dirty and not args.allow_dirty:
        print("ERROR: working tree has uncommitted changes; pass --allow-dirty to proceed.")
        return 1

    print("Branch: %s | Windows: %s" % (branch, args.win_dir))
    print("Extracting %d approved icon groups from local system resources..."
          % len(manifest["sources"]))
    blobs = extract_sources(manifest, args.win_dir, args.skip_verify)
    payloads = build_payloads(manifest, blobs, args.skip_verify)
    print("Verified %d source PNGs and %d target files (max original pixel)."
          % (len(blobs), len(payloads)))
    if args.dry_run:
        print("Dry run complete; no files were modified.")
        return 0

    removed, written = apply_changes(manifest, payloads)
    print("Done: %d obsolete SVG/links removed, %d PNG/SVG written." % (removed, written))
    print("NOTE: generated icon files are intentionally left uncommitted. "
          "Do not 'git add' them if you intend to distribute the repository "
          "without Microsoft-derived icon assets.")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:  # noqa: BLE001
        print("ERROR: %s" % exc)
        sys.exit(1)
