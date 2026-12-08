#!/usr/bin/env python3
"""生成随仓库分发的完好样例与损坏样例 (samples/ 目录)。

完好样例刻意覆盖三类自测场景:
- 同号图标: A#1=小屋、B#1=人像、C#1=小屋 —— 同为原编号 1, 按展区区分;
- 跨编码去重: A#3 齿轮(raw) 与 B#7 齿轮(rle) 像素完全相同;
  A#1 小屋(raw) 与 C#1 小屋(rle) 像素完全相同;
- 尺寸/像素多样: 12x12 星形、32x16 箭头、16x16 旗帜等。

损坏样例由完好包做定点变异并 (除校验损坏外) 重算 CRC, 保证每个文件
只暴露目标错误类别; 生成后立即用 app.source_format 自检预期错误码。

用法: /tmp/iconvenv/bin/python scripts/make_samples.py
"""
from __future__ import annotations

import json
import math
import struct
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.codec import Bitmap, encode_bitmap, rows_to_bitmap  # noqa: E402
from app.source_format import (  # noqa: E402
    CRC_STRUCT,
    HEADER_STRUCT,
    INDEX_STRUCT,
    PackageFormatError,
    SourceIcon,
    SourceIconSpec,
    build_source_package,
    crc32_bytes,
    pack_source,
    parse_source_package,
)

SAMPLES = ROOT / "samples"
GOOD = SAMPLES / "good"
CORRUPT = SAMPLES / "corrupt"


# ---------------------------------------------------------------- 像素画

HOME_ROWS = [
    "................",
    ".......##.......",
    "......####......",
    ".....######.....",
    "....########....",
    "...##########...",
    "..############..",
    ".##############.",
    "################",
    "................",
    ".....######.....",
    ".....##..##.....",
    ".....##..##.....",
    ".....##..##.....",
    ".....######.....",
    "................",
]

STAR_ROWS = [
    ".....##.....",
    ".....##.....",
    ".....##.....",
    "....####....",
    "##########..",
    ".##########.",
    "..########..",
    "...######...",
    "...##..##...",
    "..##....##..",
    ".##......##.",
    "............",
]

PERSON_ROWS = [
    "................",
    "................",
    ".....######.....",
    "....########....",
    "....########....",
    ".....######.....",
    "......####......",
    ".....######.....",
    "....########....",
    "...##########...",
    "...##......##...",
    "...##......##...",
    "...##......##...",
    "..###......###..",
    "..##........##..",
    "................",
]

FLAG_ROWS = [
    "................",
    ".##.............",
    ".##.#########...",
    ".##.##########..",
    ".##.#########...",
    ".##.########....",
    ".##.............",
    ".##.............",
    ".##.............",
    ".##.............",
    ".##.............",
    ".##.............",
    ".##.............",
    ".##.............",
    "................",
    "................",
]


class Canvas:
    """程序化单色画布, 保证宽高与像素确定。"""

    def __init__(self, width: int, height: int) -> None:
        self.width = width
        self.height = height
        self.pixels = bytearray(width * height)

    def set(self, x: int, y: int, value: int = 1) -> None:
        if 0 <= x < self.width and 0 <= y < self.height:
            self.pixels[y * self.width + x] = value

    def rect(self, x0: int, y0: int, x1: int, y1: int, value: int = 1) -> None:
        for y in range(y0, y1 + 1):
            for x in range(x0, x1 + 1):
                self.set(x, y, value)

    def bitmap(self) -> Bitmap:
        return Bitmap(self.width, self.height, bytes(self.pixels))


def gear_bitmap(size: int = 24) -> Bitmap:
    """8 齿齿轮 + 中心孔, 确定性参数绘制。"""
    c = Canvas(size, size)
    center = (size - 1) / 2.0
    tooth_step = math.pi / 4.0
    for y in range(size):
        for x in range(size):
            dx = x - center
            dy = y - center
            radius = math.hypot(dx, dy)
            theta = math.atan2(dy, dx)
            # 到最近齿轴 (k*pi/4) 的角距离
            angle_dist = abs((theta + tooth_step / 2) % tooth_step - tooth_step / 2)
            in_disk = radius <= 8.6
            in_tooth = angle_dist <= 0.22 and 7.0 <= radius <= 11.8
            if (in_disk or in_tooth) and radius >= 3.0:
                c.set(x, y, 1)
    return c.bitmap()


def arrow_bitmap(width: int = 32, height: int = 16) -> Bitmap:
    """向右箭头: 矩形箭杆 + 三角形箭头。"""
    c = Canvas(width, height)
    c.rect(0, 6, 23, 9)  # 箭杆
    cy = (height - 1) / 2.0
    for x in range(22, width):
        t = (x - 22) / max(1, width - 1 - 22)
        half = 2.0 + t * (cy - 2.0)
        y0 = max(0, round(cy - half))
        y1 = min(height - 1, round(cy + half))
        c.rect(x, y0, x, y1)
    return c.bitmap()


# ---------------------------------------------------------------- 变异工具

def fix_crc(package: bytearray | bytes) -> bytes:
    """重算末尾 CRC32 (用于"只改目标字段"的变异样例)。"""
    b = bytearray(package)
    crc = crc32_bytes(bytes(b[:-4]))
    CRC_STRUCT.pack_into(b, len(b) - 4, crc)
    return bytes(b)


def write_bin(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    print(f"  written {path.relative_to(ROOT)}  ({len(data)} bytes)")


def expect_code(path: Path, expected: str) -> None:
    try:
        parse_source_package(path.read_bytes(), label=path.name)
    except PackageFormatError as exc:
        ok = exc.code == expected
        print(f"  check {path.name}: code={exc.code} expected={expected} "
              f"{'PASS' if ok else 'FAIL'}  -- {exc.message[:90]}")
        if not ok:
            raise SystemExit(f"样例 {path.name} 预期错误码 {expected}, 实际 {exc.code}")
        return
    raise SystemExit(f"样例 {path.name} 应当解析失败 ({expected}), 但解析通过了")


# ---------------------------------------------------------------- 图标构造辅助

def _split(bitmap: Bitmap, encoding: str) -> tuple[str, bytes]:
    tag, body = encode_bitmap(bitmap, encoding)
    return tag, body


def icon_from_spec(spec: SourceIconSpec) -> SourceIcon:
    """字符画描述 -> 已编码 SourceIcon (编码偏好按 spec.encoding 落实)。"""
    bm = rows_to_bitmap(list(spec.rows), spec.width, spec.height)
    tag, body = encode_bitmap(bm, spec.encoding)
    return SourceIcon(
        orig_no=spec.orig_no,
        width=spec.width,
        height=spec.height,
        encoding=tag,
        body=body,
    )


def canvas_icon(orig_no: int, bm: Bitmap, encoding: str) -> SourceIcon:
    tag, body = _split(bm, encoding)
    return SourceIcon(
        orig_no=orig_no,
        width=bm.width,
        height=bm.height,
        encoding=tag,
        body=body,
    )


# ---------------------------------------------------------------- main

def main() -> None:
    GOOD.mkdir(parents=True, exist_ok=True)
    CORRUPT.mkdir(parents=True, exist_ok=True)

    gear = gear_bitmap()
    arrow = arrow_bitmap()

    # ---- 完好包 A: 小屋(raw, #1) / 星形(rle, #2) / 齿轮(raw, #3) --------
    alpha = pack_source(
        "A",
        [
            icon_from_spec(SourceIconSpec(1, 16, 16, HOME_ROWS, encoding="raw")),
            icon_from_spec(SourceIconSpec(2, 12, 12, STAR_ROWS, encoding="rle")),
            canvas_icon(3, gear, "raw"),
        ],
    )
    write_bin(GOOD / "zone_alpha.bin", alpha)

    # ---- 完好包 B: 人像(rle, #1) / 齿轮(rle, #7, 与 A#3 同像素) ----------
    beta = pack_source(
        "B",
        [
            icon_from_spec(SourceIconSpec(1, 16, 16, PERSON_ROWS, encoding="rle")),
            canvas_icon(7, gear, "rle"),
            canvas_icon(42, arrow, "raw"),
        ],
    )
    write_bin(GOOD / "zone_beta.bin", beta)

    # ---- 完好包 C: 小屋(rle, #1, 与 A#1 同像素) / 旗帜(rle, #99) --------
    gamma = pack_source(
        "C",
        [
            icon_from_spec(SourceIconSpec(1, 16, 16, HOME_ROWS, encoding="rle")),
            icon_from_spec(SourceIconSpec(99, 16, 16, FLAG_ROWS, encoding="rle")),
        ],
    )
    write_bin(GOOD / "zone_gamma.bin", gamma)

    # 三个完好包必须全部通过严格解析
    for p in sorted(GOOD.glob("*.bin")):
        pkg = parse_source_package(p.read_bytes(), label=p.name)
        print(f"  good {p.name}: zone={pkg.zone_id} icons={len(pkg.icons)} "
              f"codes={[i.encoding for i in pkg.icons]}")

    # ---- 损坏样例 ----------------------------------------------------------
    base = alpha

    # 1) 魔数错误 (改魔数后重算 CRC, 使其余字段全部合法)
    bm = bytearray(base)
    bm[0:4] = b"XXXX"
    write_bin(CORRUPT / "bad_magic.bin", fix_crc(bm))

    # 2) 长度字段错误 (声明长度 +16, 重算 CRC; 校验顺序中长度先于 CRC)
    bl = bytearray(base)
    struct.pack_into("<I", bl, 6, len(base) + 16)
    write_bin(CORRUPT / "bad_length.bin", fix_crc(bl))

    # 3) 截断 (实际字节少于声明长度, 且 CRC 也随之失效; 先报长度)
    write_bin(CORRUPT / "bad_truncated.bin", base[:-7])

    # 4) 校验错误: 翻转第一个图标的一个正文字节, 不更新 CRC
    _magic, _ver, _flags, _total, zlen, count, idx_off = HEADER_STRUCT.unpack_from(base, 0)
    _orig, _w, _h, _enc, _res, dlen, data_offset = INDEX_STRUCT.unpack_from(base, idx_off)
    bc = bytearray(base)
    bc[data_offset] ^= 0xFF
    write_bin(CORRUPT / "bad_checksum.bin", bytes(bc))

    # 5) 引用错误: 把首个图标的 data_offset 改成越界值, 重算 CRC
    br = bytearray(base)
    entry0 = idx_off
    data_offset_field = entry0 + 12  # <HHHBBII> 中 data_offset 位于条目内偏移 12
    struct.pack_into("<I", br, data_offset_field, 0xFFFFFFF0)
    write_bin(CORRUPT / "bad_reference.bin", fix_crc(br))

    # 6) 同展区原编号重复 (结构/CRC 全合法, 语义引用不唯一)
    dup = build_source_package(
        "D",
        [
            SourceIconSpec(5, 16, 16, HOME_ROWS, encoding="raw"),
            SourceIconSpec(5, 12, 12, STAR_ROWS, encoding="rle"),
        ],
    )
    write_bin(CORRUPT / "bad_duplicate_orig.bin", dup)

    # 7) RLE 正文与宽高不符 (引用/CRC 合法, 解码阶段失败)
    bad_rle = pack_source(
        "E",
        [SourceIcon(1, 8, 1, "rle", struct.pack("<HB", 5, 1))],  # 8x1 需要 8 像素
    )
    write_bin(CORRUPT / "bad_rle.bin", bad_rle)

    # ---- 生成 manifest -----------------------------------------------------
    manifest = {
        "description": "展区图标合包服务随附样例; good 用于合包/查询/去重自测, corrupt 用于坏包退回演示",
        "good": [
            {
                "file": "good/zone_alpha.bin",
                "zone_id": "A",
                "icons": [
                    {"orig_no": 1, "size": "16x16", "encoding": "raw", "note": "小屋"},
                    {"orig_no": 2, "size": "12x12", "encoding": "rle", "note": "星形"},
                    {"orig_no": 3, "size": "24x24", "encoding": "raw", "note": "齿轮(与 B/7 同像素)"},
                ],
            },
            {
                "file": "good/zone_beta.bin",
                "zone_id": "B",
                "icons": [
                    {"orig_no": 1, "size": "16x16", "encoding": "rle", "note": "人像(与 A/1 同号不同图)"},
                    {"orig_no": 7, "size": "24x24", "encoding": "rle", "note": "齿轮(与 A/3 同像素, 跨编码)"},
                    {"orig_no": 42, "size": "32x16", "encoding": "raw", "note": "箭头"},
                ],
            },
            {
                "file": "good/zone_gamma.bin",
                "zone_id": "C",
                "icons": [
                    {"orig_no": 1, "size": "16x16", "encoding": "rle", "note": "小屋(与 A/1 同像素, 跨编码)"},
                    {"orig_no": 99, "size": "16x16", "encoding": "rle", "note": "旗帜"},
                ],
            },
        ],
        "corrupt": [
            {"file": "corrupt/bad_magic.bin", "expected_code": "bad_magic", "mutation": "魔数改为 XXXX 并重算 CRC"},
            {"file": "corrupt/bad_length.bin", "expected_code": "bad_length", "mutation": "total_length 改为实际+16 并重算 CRC"},
            {"file": "corrupt/bad_truncated.bin", "expected_code": "bad_length", "mutation": "截断末尾 7 字节"},
            {"file": "corrupt/bad_checksum.bin", "expected_code": "bad_checksum", "mutation": "翻转首个正文字节, 不更新 CRC"},
            {"file": "corrupt/bad_reference.bin", "expected_code": "bad_reference", "mutation": "首图标 data_offset 改为 0xFFFFFFF0 并重算 CRC"},
            {"file": "corrupt/bad_duplicate_orig.bin", "expected_code": "duplicate_orig_no", "mutation": "同一展区内两个图标 orig_no 均为 5"},
            {"file": "corrupt/bad_rle.bin", "expected_code": "bad_codec", "mutation": "8x1 位图的 RLE 只声明 5 个像素"},
        ],
    }
    (SAMPLES / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    print("  written samples/manifest.json")

    # ---- 损坏样例预期码自检 ------------------------------------------------
    print("\ncorrupt sample self-check:")
    for item in manifest["corrupt"]:
        expect_code(SAMPLES / item["file"], item["expected_code"])

    print("\nAll samples generated and validated.")


if __name__ == "__main__":
    main()
