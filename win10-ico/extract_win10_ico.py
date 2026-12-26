#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""提取本机 Windows 10 系统图标资源为标准 .ico 文件，供人工挑选替换 Linux 图标包。

来源：C:\\Windows\\WinSxS\\*\\*.mun（Win10 图标主库）、C:\\Windows\\**\\*.ico、
以及 C:\\Windows\\System32 顶层含 RT_GROUP_ICON 的 PE 文件。
不修改任何系统文件，只向本脚本所在目录写入提取结果。
"""

from __future__ import annotations

import csv
import glob
import hashlib
import json
import os
import re
import struct
import sys
from collections import defaultdict
from datetime import datetime
from typing import Dict, List, Optional, Tuple

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from pe_icons import (PNG_SIG, PEError, PEFile, RT_GROUP_ICON,
                      icon_groups_from_ico, png_size)

OUT_DIR = os.path.dirname(os.path.abspath(__file__))
WIN_DIR = r"C:\Windows"
PRIMARY = ("imageres.dll.mun", "shell32.dll.mun")


def safe_stem(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "_", name).strip("_") or "icon"


def mun_groups_raw(pe: PEFile):
    """按 Win10 .mun 结构分组，但保留原始 PNG/DIB 字节（不转码）。"""
    collected = pe._collect_entries(RT_GROUP_ICON)
    items = []
    for (rid, name, is_named), langs in collected.items():
        if is_named or rid <= 0 or not langs:
            continue
        _, blob = pe._best_lang(langs)
        w = h = 0
        if blob.startswith(PNG_SIG):
            sz = png_size(blob)
            if not sz:
                continue
            w, h = sz
        elif len(blob) >= 40 and struct.unpack_from("<I", blob, 0)[0] == 40:
            w = struct.unpack_from("<i", blob, 4)[0]
            h = abs(struct.unpack_from("<i", blob, 8)[0]) // 2
        else:
            continue
        if not (0 < w <= 1024 and 0 < h <= 1024):
            continue
        items.append((rid, w, h, blob))
    items.sort(key=lambda x: x[0])
    groups: List[List[Tuple[int, int, int, bytes]]] = []
    cur = []
    for it in items:
        if cur and it[1] >= cur[-1][1]:
            groups.append(cur)
            cur = []
        cur.append(it)
    if cur:
        groups.append(cur)
    return [(str(g[0][0]), g) for g in groups]


def build_ico(images: List[Tuple[int, int, bytes]]) -> bytes:
    """由 (width, height, raw_png_or_dib) 列表构造标准 .ico。"""
    entries = []
    for w, h, raw in images:
        if len(raw) < 8 or w <= 0 or h <= 0:
            continue
        is_png = raw.startswith(PNG_SIG)
        if is_png:
            bpp, planes = 32, 1
            color_count = 0
        else:
            if len(raw) < 40 or struct.unpack_from("<I", raw, 0)[0] != 40:
                continue
            planes = struct.unpack_from("<H", raw, 12)[0] or 1
            bpp = struct.unpack_from("<H", raw, 14)[0]
            colors = struct.unpack_from("<I", raw, 32)[0]
            color_count = 0 if (colors == 0 or bpp >= 8) else min(256, 1 << bpp)
        entries.append((w, h, color_count, planes, bpp, raw))
    if not entries:
        return b""
    # 大尺寸优先，便于预览器选最佳尺寸
    entries.sort(key=lambda e: (-e[0], -e[4]))
    out = bytearray(struct.pack("<HHH", 0, 1, len(entries)))
    offset = 6 + 16 * len(entries)
    for w, h, cc, planes, bpp, raw in entries:
        out += struct.pack("<BBBBHHII",
                           0 if w >= 256 else w,
                           0 if h >= 256 else h,
                           cc, 0, planes, bpp, len(raw), offset)
        offset += len(raw)
    for _, _, _, _, _, raw in entries:
        out += raw
    return bytes(out)


def pick_latest(paths: List[str]) -> List[str]:
    """同名 .mun 多版本时只取体积最大的一份（通常版本最新/资源最全）。"""
    by_name: Dict[str, str] = {}
    for p in paths:
        base = os.path.basename(p).lower()
        prev = by_name.get(base)
        if prev is None or os.path.getsize(p) > os.path.getsize(prev):
            by_name[base] = p
    return sorted(by_name.values())


def main():
    rows: List[Dict] = []
    seen_hash: Dict[str, str] = {}
    stats = {"written": 0, "duplicate": 0, "invalid": 0, "sources": 0}

    def emit(rel_dir: str, base: str, ico: bytes, origin: str, group: str,
             sizes: List[int], source_kind: str):
        if not ico:
            stats["invalid"] += 1
            return
        try:
            parsed = icon_groups_from_ico(ico)
            if not parsed or len(parsed[0].entries) != len(set(sizes)):
                pass  # 尺寸重复属正常，只做基本头校验
        except PEError:
            stats["invalid"] += 1
            return
        digest = hashlib.sha256(ico).hexdigest()
        if digest in seen_hash:
            stats["duplicate"] += 1
            return
        d = os.path.join(OUT_DIR, rel_dir)
        os.makedirs(d, exist_ok=True)
        path = os.path.join(d, base)
        with open(path, "wb") as fh:
            fh.write(ico)
        rel_web = rel_dir.replace(os.sep, "/")
        seen_hash[digest] = rel_web + "/" + base
        stats["written"] += 1
        rows.append({
            "file": rel_web + "/" + base,
            "source": origin,
            "group": group,
            "kind": source_kind,
            "sizes": "x".join(str(s) for s in sorted(set(sizes))),
            "bytes": len(ico),
            "sha256": digest[:16],
        })

    # 1) WinSxS .mun（Win10 系统图标主库）
    muns = pick_latest(glob.glob(os.path.join(WIN_DIR, "WinSxS", "*", "*.mun")))
    for p in muns:
        base = os.path.basename(p)
        stem = safe_stem(base[:-4])
        try:
            with open(p, "rb") as fh:
                pe = PEFile(fh.read())
            groups = mun_groups_raw(pe)
        except (PEError, OSError, ValueError, struct.error):
            continue
        if not groups:
            continue
        stats["sources"] += 1
        if base.lower() in PRIMARY:
            rel_dir = base
            prefix = stem
        else:
            rel_dir = os.path.join("other-mun", stem)
            prefix = stem
        for group_id, items in groups:
            images = [(w, h, raw) for _, w, h, raw in items]
            ico = build_ico(images)
            fname = "%s_g%s.ico" % (prefix, group_id.zfill(4))
            emit(rel_dir, fname, ico, base, group_id,
                 [w for w, _, _ in images], "mun")

    # 2) 独立 .ico 文件（去重）
    standalone = glob.glob(os.path.join(WIN_DIR, "**", "*.ico"), recursive=True)
    for p in sorted(standalone):
        try:
            with open(p, "rb") as fh:
                raw = fh.read()
            groups = icon_groups_from_ico(raw)
            if not groups:
                continue
            images = [(e.width, e.height, e.png_data) for e in groups[0].entries]
        except (PEError, OSError, ValueError, struct.error):
            continue
        ico = build_ico(images)
        orig = safe_stem(os.path.splitext(os.path.basename(p))[0])
        stem = safe_stem(os.path.basename(os.path.dirname(p)))[:24]
        emit("standalone", "%s_%s.ico" % (stem[:24], orig), ico,
             os.path.relpath(p, WIN_DIR), "standalone",
             [e.width for e in groups[0].entries], "ico")

    # 3) System32 顶层含 RT_GROUP_ICON 的 PE
    for p in sorted(glob.glob(os.path.join(WIN_DIR, "System32", "*.*"))):
        if not p.lower().endswith((".dll", ".exe", ".cpl", ".ocx")):
            continue
        if os.path.getsize(p) > 40 * 1024 * 1024:
            continue
        try:
            with open(p, "rb") as fh:
                pe = PEFile(fh.read())
            groups = pe.icon_groups()
        except (PEError, OSError, ValueError, struct.error):
            continue
        if not groups:
            continue
        stats["sources"] += 1
        stem = safe_stem(os.path.splitext(os.path.basename(p))[0])
        for g in groups:
            images = [(e.width, e.height, e.png_data) for e in g.entries]
            ico = build_ico(images)
            emit(os.path.join("system32", stem),
                 "%s_%s.ico" % (stem, safe_stem(g.name)), ico,
                 os.path.basename(p), g.name,
                 [e.width for e in g.entries], "pe")

    # 写清单
    rows.sort(key=lambda r: (0 if "/" not in r["file"] else 1, r["file"]))
    with open(os.path.join(OUT_DIR, "catalog.csv"), "w", newline="", encoding="utf-8-sig") as fh:
        w = csv.DictWriter(fh, fieldnames=["file", "source", "group", "kind", "sizes", "bytes", "sha256"])
        w.writeheader()
        w.writerows(rows)
    manifest = {
        "generated": datetime.now().isoformat(timespec="seconds"),
        "windows": "Windows 10 10.0.19045",
        "out_dir": OUT_DIR,
        "stats": stats,
        "total_rows": len(rows),
    }
    with open(os.path.join(OUT_DIR, "manifest.json"), "w", encoding="utf-8") as fh:
        json.dump(manifest, fh, ensure_ascii=False, indent=2)
    with open(os.path.join(OUT_DIR, "gallery-data.js"), "w", encoding="utf-8") as fh:
        fh.write("window.ICON_CATALOG = ")
        json.dump(rows, fh, ensure_ascii=False, separators=(",", ":"))
        fh.write(";\n")
    print(json.dumps(manifest, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
