"""单色位图编解码。

像素的权威内存表示是 ``Bitmap.pixels``: 长度 width*height 的 ``bytes``,
每个字节取值 0(背景) 或 1(前景), 按行优先 (row-major) 排列。

两种线格式:
- raw (encoding=0): 每行按 MSB-first 打包成 ``ceil(width/8)`` 字节,
  行末不足 8 位的填充位必须为 0; 总长 ``ceil(w/8)*h``。
- rle (encoding=1): 行优先扫描后的游程序列, 每个游程写成
  ``<H count> <B value>`` (count 1..65535, value 0/1);
  超过 65535 的连续游程拆成多条记录 (256*256=65536 时唯一的边界情况)。

另含纯标准库的 8 位灰度 PNG 输出, 供查询接口直接在 /docs/浏览器中显示。
"""
from __future__ import annotations

import struct
import zlib
from dataclasses import dataclass

RAW = "raw"
RLE = "rle"
AUTO = "auto"
ENCODING_CODES = {RAW: 0, RLE: 1}
CODE_ENCODINGS = {0: RAW, 1: RLE}

MAX_DIM = 256

# 字符画支持的字符: 前景 / 背景
_INK_CHARS = frozenset("#*@█■1Xx")
_BG_CHARS = frozenset(". 0-·○□　")


class CodecError(ValueError):
    """位图数据非法 (长度/字符/游程越界等)。"""


@dataclass(frozen=True)
class Bitmap:
    width: int
    height: int
    pixels: bytes  # 长度 w*h, 每字节 0/1

    def __post_init__(self) -> None:
        if not (1 <= self.width <= MAX_DIM and 1 <= self.height <= MAX_DIM):
            raise CodecError(f"宽高必须在 1..{MAX_DIM} 之间, 得到 {self.width}x{self.height}")
        if len(self.pixels) != self.width * self.height:
            raise CodecError(
                f"像素字节数 {len(self.pixels)} 与 {self.width}x{self.height} "
                f"={self.width * self.height} 不符"
            )
        if any(p not in (0, 1) for p in self.pixels):
            raise CodecError("像素值只允许 0/1")


# ---------------------------------------------------------------- characters

def rows_to_bitmap(rows: list[str], width: int, height: int) -> Bitmap:
    """把字符画行转换成 Bitmap。每行长度必须恰为 width, 行数必须为 height。"""
    if len(rows) != height:
        raise CodecError(f"字符画行数 {len(rows)} 与 height={height} 不一致")
    pixels = bytearray(width * height)
    for y, row in enumerate(rows):
        if len(row) != width:
            raise CodecError(
                f"第 {y} 行长度为 {len(row)}, 与 width={width} 不一致: {row!r}"
            )
        for x, ch in enumerate(row):
            if ch in _INK_CHARS:
                pixels[y * width + x] = 1
            elif ch in _BG_CHARS:
                pixels[y * width + x] = 0
            else:
                raise CodecError(
                    f"第 {y} 行第 {x} 个字符 {ch!r} 不受支持; "
                    "前景可用 # * @ █ 1, 背景可用 . 空格 0 -"
                )
    return Bitmap(width, height, bytes(pixels))


def bitmap_to_rows(bm: Bitmap, ink: str = "#", bg: str = ".") -> list[str]:
    return [
        "".join(ink if bm.pixels[y * bm.width + x] else bg for x in range(bm.width))
        for y in range(bm.height)
    ]


# ---------------------------------------------------------------- raw

def raw_byte_length(width: int, height: int) -> int:
    return ((width + 7) // 8) * height


def encode_raw(bm: Bitmap) -> bytes:
    row_bytes = (bm.width + 7) // 8
    out = bytearray(row_bytes * bm.height)
    for y in range(bm.height):
        for x in range(bm.width):
            if bm.pixels[y * bm.width + x]:
                out[y * row_bytes + x // 8] |= 0x80 >> (x % 8)
    return bytes(out)


def decode_raw(data: bytes, width: int, height: int) -> Bitmap:
    expected = raw_byte_length(width, height)
    if len(data) != expected:
        raise CodecError(f"raw 正文长度 {len(data)} != 期望 {expected} ({width}x{height})")
    row_bytes = (width + 7) // 8
    pixels = bytearray(width * height)
    # 每行最后一个字节的低 (8 - width%8) 位是填充位, 必须为 0。
    pad_mask = 0xFF >> (width % 8) if width % 8 else 0
    for y in range(height):
        base = y * row_bytes
        if width % 8 and (data[base + row_bytes - 1] & pad_mask):
            raise CodecError(f"raw 第 {y} 行填充位非 0")
        for x in range(width):
            if data[base + x // 8] & (0x80 >> (x % 8)):
                pixels[y * width + x] = 1
    return Bitmap(width, height, bytes(pixels))


# ---------------------------------------------------------------- RLE

_RUN_STRUCT = struct.Struct("<HB")


def encode_rle(bm: Bitmap) -> bytes:
    out = bytearray()
    total = bm.width * bm.height
    i = 0
    while i < total:
        value = bm.pixels[i]
        run = 1
        i += 1
        while i < total and bm.pixels[i] == value and run < 65535:
            run += 1
            i += 1
        # run 可能 == 65535 而后面还有同值像素: 下一轮继续拆条。
        out += _RUN_STRUCT.pack(run, value)
    return bytes(out)


def decode_rle(data: bytes, width: int, height: int) -> Bitmap:
    if len(data) == 0 or len(data) % _RUN_STRUCT.size != 0:
        raise CodecError(f"RLE 正文长度 {len(data)} 不是游程记录 {_RUN_STRUCT.size} 字节的整数倍")
    total = width * height
    pixels = bytearray()
    for off in range(0, len(data), _RUN_STRUCT.size):
        count, value = _RUN_STRUCT.unpack_from(data, off)
        if value not in (0, 1):
            raise CodecError(f"RLE 游程值非法: {value} (offset={off})")
        if count < 1:
            raise CodecError(f"RLE 游程长度为 0 (offset={off})")
        if len(pixels) + count > total:
            raise CodecError(
                f"RLE 解码像素数超出 {width}x{height}={total}: "
                f"在 offset={off} 的游程后将达 {len(pixels) + count}"
            )
        pixels.extend(bytes((value,)) * count)
    if len(pixels) != total:
        raise CodecError(f"RLE 解码得到 {len(pixels)} 像素, 与 {total} ({width}x{height}) 不符")
    return Bitmap(width, height, bytes(pixels))


# ---------------------------------------------------------------- dispatch

def encode_bitmap(bm: Bitmap, encoding: str = AUTO) -> tuple[str, bytes]:
    """返回 (实际编码名, 正文)。AUTO 选两者中较短者, 等长选 raw。"""
    if encoding == RAW:
        return RAW, encode_raw(bm)
    if encoding == RLE:
        return RLE, encode_rle(bm)
    if encoding == AUTO:
        raw = encode_raw(bm)
        rle = encode_rle(bm)
        return (RAW, raw) if len(raw) <= len(rle) else (RLE, rle)
    raise CodecError(f"未知编码方式 {encoding!r} (可选 raw/rle/auto)")


def decode_body(body: bytes, encoding: str | int, width: int, height: int) -> Bitmap:
    if isinstance(encoding, int):
        encoding = CODE_ENCODINGS.get(encoding)
        if encoding is None:
            raise CodecError(f"未知编码标记 {encoding}")
    if encoding == RAW:
        return decode_raw(body, width, height)
    if encoding == RLE:
        return decode_rle(body, width, height)
    raise CodecError(f"未知编码方式 {encoding!r}")


# ---------------------------------------------------------------- PNG (stdlib)

_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"


def _png_chunk(chunk_type: bytes, payload: bytes) -> bytes:
    chunk = chunk_type + payload
    return (
        struct.pack(">I", len(payload))
        + chunk
        + struct.pack(">I", zlib.crc32(chunk) & 0xFFFFFFFF)
    )


def make_png(bm: Bitmap, scale: int = 1) -> bytes:
    """生成 8 位灰度 PNG; scale 为整数放大倍数 (仅用于显示, 不改变像素数据)。"""
    if not (1 <= scale <= 16):
        raise CodecError("scale 必须在 1..16 之间")
    w, h = bm.width * scale, bm.height * scale
    scan = bytearray()
    for y in range(bm.height):
        row_values = bytes(255 if bm.pixels[y * bm.width + x] else 0 for x in range(bm.width))
        for _sy in range(scale):
            scan.append(0)  # filter type 0 (None)
            for v in row_values:
                scan.extend(bytes((v,)) * scale)
    ihdr = struct.pack(">IIBBBBB", w, h, 8, 0, 0, 0, 0)  # 8-bit grayscale
    return (
        _PNG_SIGNATURE
        + _png_chunk(b"IHDR", ihdr)
        + _png_chunk(b"IDAT", zlib.compress(bytes(scan), 9))
        + _png_chunk(b"IEND", b"")
    )
