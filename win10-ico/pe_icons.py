#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
pe_icons.py — 纯标准库的 Windows PE 图标资源解析器与 PNG 编码器。

仅用于读取用户本地 Windows 系统文件（.dll/.exe/.cpl/.mui/.ico）中的
RT_GROUP_ICON(3) / RT_ICON(14) 资源，并转换为 Linux 可直接使用的 PNG。

不依赖 icoutils / Pillow / Wine，也不内置任何图标数据。
"""

from __future__ import annotations

import struct
import zlib
from dataclasses import dataclass
from typing import Dict, Iterable, List, Optional, Tuple

PNG_SIG = b"\x89PNG\r\n\x1a\n"

RT_GROUP_ICON = 3
RT_ICON = 14

# 语言优先级：英语(美国)、简体中文、中性、繁体中文、日语、德语
LANG_PRIORITY = (1033, 2052, 0, 1028, 1031, 1041, 1036, 3082)


@dataclass(frozen=True)
class IconEntry:
    """一个 RT_GROUP_ICON 中的单张图像描述。"""
    width: int                 # 显示宽度（0 表示 256）
    height: int                # 显示高度（0 表示 256）
    color_count: int
    bit_count: int
    bytes_in_res: int
    resource_id: int           # 对应 RT_ICON 的资源 ID
    png_data: bytes = b""      # 转换后的 PNG 数据（由 build_png 填充）
    native_png: bool = False   # 原始数据即为 PNG（非 DIB 转换），可直接输出 .png


@dataclass(frozen=True)
class IconGroup:
    """一个图标组（如 imageres.dll 中的 -1001 号图标）。"""
    name: str                  # 资源名字符串或十进制 ID
    is_named: bool
    lang: int
    entries: Tuple[IconEntry, ...]


class PEError(Exception):
    """PE 或图标资源格式无法解析。"""


# ---------------------------------------------------------------------------
# PNG 基础工具
# ---------------------------------------------------------------------------

def _png_chunk(chunk_type: bytes, data: bytes) -> bytes:
    return (struct.pack(">I", len(data)) + chunk_type + data +
            struct.pack(">I", zlib.crc32(chunk_type + data) & 0xFFFFFFFF))


def encode_rgba_png(width: int, height: int, rgba_rows: List[bytes]) -> bytes:
    """把自上而下的 RGBA 行数据编码为 PNG（8bit RGBA，无隔行）。"""
    if width <= 0 or height <= 0 or len(rgba_rows) != height:
        raise PEError("PNG 行数据尺寸不一致")
    raw = bytearray()
    for row in rgba_rows:
        if len(row) != width * 4:
            raise PEError("PNG 行长度不正确")
        raw.append(0)          # filter type 0 (None)
        raw.extend(row)
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0)
    return (PNG_SIG + _png_chunk(b"IHDR", ihdr) +
            _png_chunk(b"IDAT", zlib.compress(bytes(raw), 9)) +
            _png_chunk(b"IEND", b""))


def png_size(data: bytes) -> Optional[Tuple[int, int]]:
    """读取 PNG 的 IHDR 宽高。"""
    if not data.startswith(PNG_SIG) or len(data) < 24:
        return None
    if data[12:16] != b"IHDR":
        return None
    return struct.unpack(">II", data[16:24])


def _rebuild_png_height(data: bytes, new_height: int) -> bytes:
    """修改 PNG 的 IHDR 高度并裁剪 IDAT 至前 new_height 行（用于 Vista PNG 图标）。"""
    if new_height <= 0 or not data.startswith(PNG_SIG):
        raise PEError("无效的 PNG 数据")
    pos = 8
    chunks: List[Tuple[bytes, bytes]] = []
    idat = bytearray()
    ihdr_data = None
    while pos + 8 <= len(data):
        length = struct.unpack(">I", data[pos:pos + 4])[0]
        ctype = data[pos + 4:pos + 8]
        payload = data[pos + 8:pos + 8 + length]
        pos += 12 + length
        if ctype == b"IHDR":
            ihdr_data = payload
        elif ctype == b"IDAT":
            idat.extend(payload)
        elif ctype == b"IEND":
            break
        else:
            chunks.append((ctype, payload))
    if ihdr_data is None or len(ihdr_data) < 13:
        raise PEError("PNG 缺少 IHDR")
    width, height, depth, color_type, comp, filt, interlace = struct.unpack(
        ">IIBBBBB", ihdr_data[:13])
    if interlace != 0:
        # 隔行 PNG 不支持简单裁剪，原样返回
        return data
    channels = {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}.get(color_type)
    if channels is None:
        return data
    bits_per_pixel = channels * depth
    row_bytes = (width * bits_per_pixel + 7) // 8
    stride = row_bytes + 1
    try:
        raw = zlib.decompress(bytes(idat))
    except zlib.error as exc:
        raise PEError("PNG IDAT 解压失败: %s" % exc) from exc
    keep = min(new_height, height) * stride
    if len(raw) < keep:
        return data
    new_ihdr = struct.pack(">IIBBBBB", width, min(new_height, height),
                           depth, color_type, comp, filt, interlace)
    out = bytearray(PNG_SIG)
    out.extend(_png_chunk(b"IHDR", new_ihdr))
    for ctype, payload in chunks:
        out.extend(_png_chunk(ctype, payload))
    out.extend(_png_chunk(b"IDAT", zlib.compress(raw[:keep], 9)))
    out.extend(_png_chunk(b"IEND", b""))
    return bytes(out)


def vista_png_to_icon_png(data: bytes) -> Tuple[bytes, int, int]:
    """Vista+ ICO 内嵌 PNG：IHDR 高度为显示高度的 2 倍，裁掉下半部分掩码区。"""
    size = png_size(data)
    if size is None:
        raise PEError("不是 PNG 数据")
    w, h = size
    if h >= 2 * w and h % 2 == 0:
        disp_h = h // 2
        return _rebuild_png_height(data, disp_h), w, disp_h
    return data, w, h


# ---------------------------------------------------------------------------
# BMP DIB -> RGBA PNG
# ---------------------------------------------------------------------------

def _channel(v: int) -> int:
    return max(0, min(255, v))


def _shift_mask(value: int, mask: int) -> int:
    """把位域 mask 对应的分量扩展到 0..255。"""
    if mask == 0:
        return 0
    shift = (mask & -mask).bit_length() - 1
    width = mask.bit_length() - shift
    maxv = (1 << width) - 1
    v = (value & mask) >> shift
    return _channel(round(v * 255 / maxv)) if maxv else 0


def dib_to_png(data: bytes) -> Tuple[bytes, int, int]:
    """把 ICO 中的 BMP DIB（含 AND 透明掩码）转换为 RGBA PNG。"""
    if len(data) < 40:
        raise PEError("DIB 数据过短")
    header_size = struct.unpack_from("<I", data, 0)[0]
    if header_size < 40 or header_size > len(data):
        raise PEError("不支持的 DIB 头大小: %d" % header_size)
    width = abs(struct.unpack_from("<i", data, 4)[0])
    bi_height = struct.unpack_from("<i", data, 8)[0]
    bit_count = struct.unpack_from("<H", data, 14)[0]
    compression = struct.unpack_from("<I", data, 16)[0]
    clr_used = struct.unpack_from("<I", data, 32)[0]
    if width <= 0 or width > 2048 or bi_height == 0 or abs(bi_height) > 4096:
        raise PEError("DIB 尺寸异常")

    icon_h = abs(bi_height) // 2
    if icon_h <= 0:
        icon_h = abs(bi_height)
    bottom_up = bi_height > 0

    # 颜色掩码（BI_BITFIELDS 或 V4/V5 头）
    if compression == 3 and header_size >= 52:
        r_mask, g_mask, b_mask = struct.unpack_from("<III", data, 40)
        a_mask = struct.unpack_from("<I", data, 52)[0] if header_size >= 56 else 0
    elif compression == 3 and header_size == 40 and len(data) >= 52:
        r_mask, g_mask, b_mask = struct.unpack_from("<III", data, 40)
        a_mask = 0
    elif header_size >= 56:
        r_mask, g_mask, b_mask, a_mask = struct.unpack_from("<IIII", data, 40)
    else:
        r_mask = g_mask = b_mask = a_mask = 0

    # 调色板
    palette: List[Tuple[int, int, int, int]] = []
    if bit_count <= 8:
        count = clr_used or (1 << bit_count)
        pal_off = header_size
        for i in range(count):
            off = pal_off + i * 4
            if off + 4 > len(data):
                break
            b, g, r, a = data[off:off + 4]
            palette.append((r, g, b, a))
        xor_off = pal_off + count * 4
    else:
        xor_off = header_size

    stride = ((width * bit_count + 31) // 32) * 4
    and_stride = ((width + 31) // 32) * 4
    and_off = xor_off + stride * icon_h
    if xor_off + stride * icon_h > len(data):
        raise PEError("DIB XOR 位图数据不完整")

    def and_bit(x: int, y_out: int) -> int:
        """AND 掩码是否为透明位（1=透明）；行序与 XOR 位图一致，需按 bottom_up 翻转。"""
        y_and = (icon_h - 1 - y_out) if bottom_up else y_out
        off = and_off + y_and * and_stride + (x // 8)
        if off >= len(data):
            return 0
        return (data[off] >> (7 - (x % 8))) & 1

    def and_alpha(x: int, y_out: int) -> int:
        return 0 if and_bit(x, y_out) else 255

    rows: List[bytes] = []
    for y_out in range(icon_h):
        y_xor = (icon_h - 1 - y_out) if bottom_up else y_out
        row_off = xor_off + y_xor * stride
        row = bytearray(width * 4)
        if bit_count == 32:
            if r_mask and g_mask and b_mask:
                for x in range(width):
                    off = row_off + x * 4
                    v = struct.unpack_from("<I", data, off)[0]
                    a = _shift_mask(v, a_mask) if a_mask else and_alpha(x, y_out)
                    if and_bit(x, y_out):
                        a = 0  # AND 掩码透明位优先
                    row[x * 4:x * 4 + 4] = bytes((
                        _shift_mask(v, r_mask), _shift_mask(v, g_mask),
                        _shift_mask(v, b_mask), a))
            else:
                # 先检查 alpha 通道是否有效；Windows 图标常见 alpha 全 0，需用 AND 掩码
                alpha_valid = any(
                    data[row_off + x * 4 + 3] != 0 for x in range(width))
                for x in range(width):
                    off = row_off + x * 4
                    b, g, r, a = data[off:off + 4]
                    if and_bit(x, y_out):
                        a = 0  # AND 掩码透明位与 XOR alpha 结合（修正底部黑边）
                    elif not alpha_valid:
                        a = 255
                    row[x * 4:x * 4 + 4] = bytes((r, g, b, a))
        elif bit_count == 24:
            for x in range(width):
                off = row_off + x * 3
                b, g, r = data[off:off + 3]
                row[x * 4:x * 4 + 4] = bytes((r, g, b, and_alpha(x, y_out)))
        elif bit_count == 16:
            rm = r_mask or 0x7C00
            gm = g_mask or 0x03E0
            bm = b_mask or 0x001F
            for x in range(width):
                off = row_off + x * 2
                if off + 2 > len(data):
                    v = 0
                else:
                    v = struct.unpack_from("<H", data, off)[0]
                row[x * 4:x * 4 + 4] = bytes((
                    _shift_mask(v, rm), _shift_mask(v, gm),
                    _shift_mask(v, bm), and_alpha(x, y_out)))
        elif bit_count in (1, 4, 8):
            for x in range(width):
                bit_off = x * bit_count
                byte = data[row_off + bit_off // 8] if row_off + bit_off // 8 < len(data) else 0
                shift = 8 - bit_count - (bit_off % 8)
                idx = (byte >> shift) & ((1 << bit_count) - 1)
                if idx < len(palette):
                    r, g, b, a = palette[idx]
                else:
                    r = g = b = a = 0
                row[x * 4:x * 4 + 4] = bytes((r, g, b, and_alpha(x, y_out)))
        else:
            raise PEError("不支持的 DIB 位深: %d" % bit_count)
        rows.append(bytes(row))
    return encode_rgba_png(width, icon_h, rows), width, icon_h


def raw_icon_to_png(data: bytes) -> Tuple[bytes, int, int]:
    """把单个 RT_ICON 资源（PNG 或 DIB）转成规范 PNG。"""
    if data.startswith(PNG_SIG):
        return vista_png_to_icon_png(data)
    return dib_to_png(data)


# ---------------------------------------------------------------------------
# PE 资源表解析
# ---------------------------------------------------------------------------

class PEFile:
    def __init__(self, data: bytes):
        self.data = data
        if len(data) < 0x40 or data[:2] != b"MZ":
            raise PEError("不是 PE 文件（缺少 MZ 头）")
        pe_off = struct.unpack_from("<I", data, 0x3C)[0]
        if pe_off + 24 > len(data) or data[pe_off:pe_off + 4] != b"PE\0\0":
            raise PEError("不是有效的 PE 文件（缺少 PE 签名）")
        coff = pe_off + 4
        num_sections = struct.unpack_from("<H", data, coff + 2)[0]
        opt_size = struct.unpack_from("<H", data, coff + 16)[0]
        opt = coff + 20
        if opt + 2 > len(data):
            raise PEError("PE 可选头不完整")
        magic = struct.unpack_from("<H", data, opt)[0]
        if magic == 0x10B:
            dd_off = opt + 96
            nrva_off = opt + 92
        elif magic == 0x20B:
            dd_off = opt + 112
            nrva_off = opt + 108
        else:
            raise PEError("未知 PE 可选头 Magic: 0x%X" % magic)
        num_rva = struct.unpack_from("<I", data, nrva_off)[0] if nrva_off + 4 <= len(data) else 0
        self.sections: List[Tuple[int, int, int, int]] = []
        sec_off = opt + opt_size
        for i in range(num_sections):
            off = sec_off + i * 40
            if off + 40 > len(data):
                break
            vsize, vaddr, raw_size, raw_ptr = struct.unpack_from("<IIII", data, off + 8)
            self.sections.append((vaddr, max(vsize, raw_size), raw_ptr, raw_size))
        self.res_rva = 0
        self.res_size = 0
        if num_rva > 2 and dd_off + 24 <= len(data):
            self.res_rva, self.res_size = struct.unpack_from("<II", data, dd_off + 16)

    def rva_to_offset(self, rva: int) -> int:
        for vaddr, span, raw_ptr, raw_size in self.sections:
            if vaddr <= rva < vaddr + span:
                delta = rva - vaddr
                if delta >= raw_size:
                    raise PEError("RVA 落在未初始化数据区")
                return raw_ptr + delta
        if rva < 0x1000:
            return rva
        raise PEError("无法映射 RVA 0x%X" % rva)

    def _collect_entries(self, rtype: int) -> Dict[Tuple[int, str, bool], Dict[int, bytes]]:
        """解析资源树，返回 {(id, name, is_named): {lang: bytes}}。"""
        if not self.res_rva:
            return {}
        base = self.rva_to_offset(self.res_rva)
        if base + 16 > len(self.data):
            return {}
        out: Dict[Tuple[int, str, bool], Dict[int, bytes]] = {}

        def leaf_langs(dir_off: int) -> Dict[int, bytes]:
            pos = base + (dir_off & 0x7FFFFFFF)
            if pos + 16 > len(self.data):
                return {}
            _, _, _, _, nn, ni = struct.unpack_from("<IIHHHH", self.data, pos)
            found: Dict[int, bytes] = {}
            for i in range(nn + ni):
                eoff = pos + 16 + i * 8
                if eoff + 8 > len(self.data):
                    break
                lid, child = struct.unpack_from("<II", self.data, eoff)
                if child & 0x80000000:
                    continue
                de = base + child
                if de + 16 > len(self.data):
                    continue
                drva, size, _, _ = struct.unpack_from("<IIII", self.data, de)
                if size <= 0 or size > 64 * 1024 * 1024:
                    continue
                try:
                    foff = self.rva_to_offset(drva)
                except PEError:
                    continue
                found[lid & 0xFFFF] = self.data[foff:foff + size]
            return found

        _, _, _, _, nn, ni = struct.unpack_from("<IIHHHH", self.data, base)
        for i in range(nn + ni):
            eoff = base + 16 + i * 8
            if eoff + 8 > len(self.data):
                break
            type_id, type_child = struct.unpack_from("<II", self.data, eoff)
            if type_id != rtype or not (type_child & 0x80000000):
                continue
            tpos = base + (type_child & 0x7FFFFFFF)
            if tpos + 16 > len(self.data):
                continue
            tnn, tni = struct.unpack_from("<HH", self.data, tpos + 12)
            for j in range(tnn + tni):
                noff = tpos + 16 + j * 8
                if noff + 8 > len(self.data):
                    break
                nid, nchild = struct.unpack_from("<II", self.data, noff)
                if nid & 0x80000000:
                    soff = base + (nid & 0x7FFFFFFF)
                    if soff + 2 > len(self.data):
                        continue
                    slen = struct.unpack_from("<H", self.data, soff)[0]
                    try:
                        name = self.data[soff + 2:soff + 2 + slen * 2].decode("utf-16-le")
                    except UnicodeDecodeError:
                        continue
                    key = (0, name, True)
                else:
                    key = (nid, "", False)
                if nchild & 0x80000000:
                    langs = leaf_langs(nchild)
                    if langs:
                        out[key] = langs
        return out

    @staticmethod
    def _best_lang(langs: Dict[int, bytes]) -> Tuple[int, bytes]:
        for lid in LANG_PRIORITY:
            if lid in langs:
                return lid, langs[lid]
        lid = min(langs)
        return lid, langs[lid]

    def icon_groups(self) -> List[IconGroup]:
        """解析 PE 中所有 RT_GROUP_ICON，返回 IconGroup 列表。"""
        groups = self._collect_entries(RT_GROUP_ICON)
        icons = self._collect_entries(RT_ICON)
        icon_by_id: Dict[int, bytes] = {}
        for (rid, _, _), langs in icons.items():
            _, blob = self._best_lang(langs)
            icon_by_id[rid] = blob

        result: List[IconGroup] = []
        for (rid, name, is_named), langs in groups.items():
            lang, blob = self._best_lang(langs)
            if len(blob) < 6:
                continue
            reserved, rtype, count = struct.unpack_from("<HHH", blob, 0)
            if reserved != 0 or rtype != 1 or count == 0:
                continue
            entries: List[IconEntry] = []
            for i in range(count):
                off = 6 + i * 14
                if off + 14 > len(blob):
                    break
                w, h, cc, _, planes, bpp, sz, nid = struct.unpack_from(
                    "<BBBBHHIH", blob, off)
                raw = icon_by_id.get(nid)
                if raw is None or len(raw) < 8:
                    continue
                entries.append(IconEntry(
                    width=w or 256, height=h or 256, color_count=cc,
                    bit_count=bpp, bytes_in_res=sz, resource_id=nid,
                    png_data=raw))
            if entries:
                result.append(IconGroup(
                    name=name or str(rid), is_named=is_named,
                    lang=lang, entries=tuple(entries)))
        return result

    def mun_icon_groups(self) -> List[IconGroup]:
        """解析 Windows 11 .mun（SystemResources）中的图标资源。

        .mun 的 RT_GROUP_ICON(3) 下每个数字 ID 直接是一张独立图像（PNG 或 DIB），
        不再是传统的 GRPICONDIR 组结构。同一图标的多个尺寸占用连续 ID，
        尺寸按 256,64,48,40,32,24,20,16 递减；当宽度回升即视为下一个图标组。
        组名取组内最小资源 ID（即 256px 主图的 ID）。
        """
        collected = self._collect_entries(RT_GROUP_ICON)
        items: List[Tuple[int, int, IconEntry, bool]] = []
        for (rid, name, is_named), langs in collected.items():
            if is_named or rid <= 0 or not langs:
                continue
            lang, blob = self._best_lang(langs)
            native = False
            if blob.startswith(PNG_SIG):
                sz = png_size(blob)
                if not sz:
                    continue
                w, h = sz
                png, bpp = blob, 32
                native = True
            elif len(blob) >= 40 and struct.unpack_from("<I", blob, 0)[0] == 40:
                try:
                    png, w, h = dib_to_png(blob)
                except PEError:
                    continue
                bpp = struct.unpack_from("<H", blob, 14)[0]
            else:
                continue
            if not (0 < w <= 1024 and 0 < h <= 1024):
                continue
            entry = IconEntry(
                width=w, height=h, color_count=0, bit_count=bpp,
                bytes_in_res=len(blob), resource_id=rid,
                png_data=png, native_png=native)
            items.append((rid, lang, entry, native))

        items.sort(key=lambda x: x[0])
        if not items:
            return []

        groups: List[List[Tuple[int, int, IconEntry, bool]]] = []
        cur: List[Tuple[int, int, IconEntry, bool]] = []
        for it in items:
            if cur and it[2].width >= cur[-1][2].width:
                groups.append(cur)
                cur = []
            cur.append(it)
        if cur:
            groups.append(cur)

        result: List[IconGroup] = []
        for grp in groups:
            lead_id = grp[0][0]
            lang = grp[0][1]
            result.append(IconGroup(
                name=str(lead_id), is_named=False, lang=lang,
                entries=tuple(it[2] for it in grp)))
        return result


def icon_groups_from_ico(data: bytes) -> List[IconGroup]:
    """解析独立 .ico / .cur 文件，接口与 PEFile.icon_groups() 一致。"""
    if len(data) < 6 or data[:4] not in (b"\x00\x00\x01\x00", b"\x00\x00\x02\x00"):
        raise PEError("不是有效的 ICO/CUR 文件")
    reserved, rtype, count = struct.unpack_from("<HHH", data, 0)
    if reserved != 0 or rtype not in (1, 2) or count == 0:
        raise PEError("ICO/CUR 头字段异常")
    entries: List[IconEntry] = []
    for i in range(count):
        off = 6 + i * 16
        if off + 16 > len(data):
            break
        w, h, cc, _, planes, bpp, sz, data_off = struct.unpack_from("<BBBBHHII", data, off)
        if data_off + sz > len(data):
            continue
        entries.append(IconEntry(
            width=w or 256, height=h or 256, color_count=cc, bit_count=bpp,
            bytes_in_res=sz, resource_id=i, png_data=data[data_off:data_off + sz]))
    if not entries:
        return []
    return [IconGroup(name="ico", is_named=True, lang=0, entries=tuple(entries))]


def extract_icons_from_file(path: str) -> List[IconGroup]:
    """从 .ico/.cur、传统 PE 或 Windows 11 .mun 中提取图标组（不写任何文件）。"""
    with open(path, "rb") as fh:
        data = fh.read()
    if data[:4] in (b"\x00\x00\x01\x00", b"\x00\x00\x02\x00"):
        return icon_groups_from_ico(data)
    pe = PEFile(data)
    groups = pe.icon_groups()
    if groups:
        return groups
    # .mun 的 RT_GROUP_ICON 是单图直存，传统 icon_groups() 返回空
    return pe.mun_icon_groups()


def select_best_entry(entries: Iterable[IconEntry], target_size: int) -> Optional[IconEntry]:
    """选择与目标尺寸最接近、且尽量不低于目标尺寸的图标条目。"""
    pool = [e for e in entries if e.png_data]
    if not pool:
        return None
    # 优先 >= target_size 中最小者；否则取最大者
    ge = [e for e in pool if e.width >= target_size]
    if ge:
        return min(ge, key=lambda e: (e.width, -e.bit_count))
    return max(pool, key=lambda e: (e.width, e.bit_count))
