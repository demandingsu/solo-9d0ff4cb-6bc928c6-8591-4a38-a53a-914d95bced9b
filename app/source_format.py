"""展区源包格式 ``GICP`` (Guide Icon Container Package), 版本 1。

布局 (全部小端, 无结构填充):

```
偏移   长度   字段
0      4      magic = b"GICP"
4      1      version = 1
5      1      flags (保留, 0)
6      4      total_length: 整包字节数 (含末尾 CRC)
10     1      zone_len: 展区 ID 的 UTF-8 字节数 (1..64)
11     2      icon_count: 图标条目数 (1..4096)
13     2      index_offset: 索引表起始偏移 (= 15 + zone_len)
15     z      zone_id (UTF-8)
...    16*n   索引表, 每条 16 字节:
               <H orig_no> <H width> <H height> <B encoding> <B reserved>
               <I data_len> <I data_offset>
...    正文区  各图标编码正文 (raw 或 RLE), 区间由索引引用
末4    4      CRC32(IEEE), 覆盖其之前的全部字节
```

校验顺序即错误归因顺序: 魔数 -> 版本 -> 总长度 -> CRC -> 结构/引用 -> 重复编号
-> 逐正文解码。任何一步失败都抛出 :class:`PackageFormatError`, 由合包流程
收集为"哪一个源包、哪一类原因", 并整体退回。
"""
from __future__ import annotations

import hashlib
import re
import struct
import zlib
from dataclasses import dataclass, field
from typing import Sequence

from .codec import (
    AUTO,
    CODE_ENCODINGS,
    ENCODING_CODES,
    MAX_DIM,
    CodecError,
    Bitmap,
    decode_body,
    encode_bitmap,
    rows_to_bitmap,
)

SOURCE_MAGIC = b"GICP"
SOURCE_VERSION = 1

HEADER_STRUCT = struct.Struct("<4sBBIBHH")   # 15 字节
INDEX_STRUCT = struct.Struct("<HHHBBII")      # 16 字节: orig/w/h 各 u16 + 2×u8 + 2×u32
CRC_STRUCT = struct.Struct("<I")

HEADER_SIZE = HEADER_STRUCT.size
INDEX_ENTRY_SIZE = INDEX_STRUCT.size
CRC_SIZE = CRC_STRUCT.size

MAX_ZONE_BYTES = 64
MAX_ICONS_PER_PACKAGE = 4096
ZONE_ID_RE = re.compile(r"^[A-Za-z0-9_\-]{1,32}$")

# 错误码 -> 中文说明 (接口返回 code + message)
ERR_BAD_MAGIC = "bad_magic"
ERR_BAD_VERSION = "bad_version"
ERR_BAD_LENGTH = "bad_length"
ERR_BAD_CHECKSUM = "bad_checksum"
ERR_BAD_ZONE = "bad_zone"
ERR_BAD_COUNT = "bad_count"
ERR_BAD_REFERENCE = "bad_reference"
ERR_BAD_DIMENSIONS = "bad_dimensions"
ERR_BAD_ENCODING = "bad_encoding"
ERR_DUPLICATE_ORIG = "duplicate_orig_no"
ERR_BAD_CODEC = "bad_codec"


class PackageFormatError(Exception):
    """源包格式/引用/校验错误。"""

    def __init__(self, code: str, message: str, *, source: str | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.source = source


def crc32_bytes(data: bytes) -> int:
    return zlib.crc32(data) & 0xFFFFFFFF


@dataclass(frozen=True)
class SourceIcon:
    orig_no: int
    width: int
    height: int
    encoding: str          # "raw" | "rle" (正文实际编码)
    body: bytes
    index: int = 0


@dataclass(frozen=True)
class SourcePackage:
    zone_id: str
    icons: tuple[SourceIcon, ...]
    raw: bytes = field(repr=False, default=b"")
    sha256: str = ""


@dataclass(frozen=True)
class SourceIconSpec:
    """编包接口 / 样例生成用的图标描述 (字符画 + 编码偏好)。"""

    orig_no: int
    width: int
    height: int
    rows: Sequence[str]
    encoding: str = AUTO  # raw | rle | auto


# ---------------------------------------------------------------- build

def pack_source(zone_id: str, icons: Sequence[SourceIcon]) -> bytes:
    """把已编码的 :class:`SourceIcon` 列表序列化为完整源包字节。"""
    zb = zone_id.encode("utf-8")
    if not ZONE_ID_RE.match(zone_id):
        raise PackageFormatError(
            ERR_BAD_ZONE,
            f"展区 ID {zone_id!r} 非法: 仅允许 1..32 位字母/数字/下划线/连字符",
        )
    if len(zb) > MAX_ZONE_BYTES:
        raise PackageFormatError(ERR_BAD_ZONE, f"展区 ID UTF-8 长度 {len(zb)} 超过 {MAX_ZONE_BYTES}")
    n = len(icons)
    if not (1 <= n <= MAX_ICONS_PER_PACKAGE):
        raise PackageFormatError(ERR_BAD_COUNT, f"图标数量 {n} 超出 1..{MAX_ICONS_PER_PACKAGE}")

    index_offset = HEADER_SIZE + len(zb)
    data_cursor = index_offset + INDEX_ENTRY_SIZE * n

    index_parts: list[bytes] = []
    body_parts: list[bytes] = []
    for i, icon in enumerate(icons):
        if not (0 <= icon.orig_no <= 0xFFFF):
            raise PackageFormatError(ERR_BAD_REFERENCE, f"图标#{i} 原编号 {icon.orig_no} 超出 uint16")
        if not (1 <= icon.width <= MAX_DIM and 1 <= icon.height <= MAX_DIM):
            raise PackageFormatError(
                ERR_BAD_DIMENSIONS,
                f"图标 orig={icon.orig_no} 宽高 {icon.width}x{icon.height} 超出 1..{MAX_DIM}",
            )
        code = ENCODING_CODES.get(icon.encoding)
        if code is None:
            raise PackageFormatError(ERR_BAD_ENCODING, f"图标 orig={icon.orig_no} 编码 {icon.encoding!r} 未知")
        offset = data_cursor
        data_cursor += len(icon.body)
        index_parts.append(
            INDEX_STRUCT.pack(
                icon.orig_no,
                icon.width,
                icon.height,
                code,
                0,  # reserved
                len(icon.body),
                offset,
            )
        )
        body_parts.append(icon.body)

    total_length = data_cursor + CRC_SIZE
    header = HEADER_STRUCT.pack(
        SOURCE_MAGIC,
        SOURCE_VERSION,
        0,  # flags
        total_length,
        len(zb),
        n,
        index_offset,
    )
    payload = header + zb + b"".join(index_parts) + b"".join(body_parts)
    return payload + CRC_STRUCT.pack(crc32_bytes(payload))


def build_source_package(zone_id: str, specs: Sequence[SourceIconSpec]) -> bytes:
    """由字符画描述直接编出源包 (编包接口与样例生成共用)。"""
    icons: list[SourceIcon] = []
    for i, spec in enumerate(specs):
        try:
            bitmap: Bitmap = rows_to_bitmap(list(spec.rows), spec.width, spec.height)
            encoding, body = encode_bitmap(bitmap, spec.encoding)
        except CodecError as exc:
            raise PackageFormatError(
                ERR_BAD_CODEC, f"图标#{i} orig={spec.orig_no} 位图编码失败: {exc}"
            ) from exc
        icons.append(
            SourceIcon(
                orig_no=spec.orig_no,
                width=spec.width,
                height=spec.height,
                encoding=encoding,
                body=body,
                index=i,
            )
        )
    return pack_source(zone_id, icons)


# ---------------------------------------------------------------- parse

def parse_source_package(data: bytes | bytearray, label: str = "source") -> SourcePackage:
    """完整校验并解析一个源包; 任何错误抛 :class:`PackageFormatError`。"""
    data = bytes(data)

    def fail(code: str, message: str) -> None:
        raise PackageFormatError(code, f"[{label}] {message}", source=label)

    min_size = HEADER_SIZE + CRC_SIZE
    if len(data) < min_size:
        fail(ERR_BAD_LENGTH, f"包仅 {len(data)} 字节, 不足最小长度 {min_size}")

    magic, version, _flags, total_length, zone_len, count, index_offset = HEADER_STRUCT.unpack_from(
        data, 0
    )

    if magic != SOURCE_MAGIC:
        fail(
            ERR_BAD_MAGIC,
            f"魔数不符: 期望 {SOURCE_MAGIC!r} (hex {SOURCE_MAGIC.hex()}), "
            f"实际前4字节 {magic!r} (hex {bytes(magic).hex()})",
        )
    if version != SOURCE_VERSION:
        fail(ERR_BAD_VERSION, f"格式版本={version}, 本服务仅支持版本 {SOURCE_VERSION}")

    if total_length != len(data):
        delta = len(data) - total_length
        fail(
            ERR_BAD_LENGTH,
            f"长度字段 total_length={total_length} 与实际字节数 {len(data)} 不一致 "
            f"(实际-声明={delta:+d}); 包可能被截断、追加或长度字段被篡改",
        )

    crc_offset = len(data) - CRC_SIZE
    (stored_crc,) = CRC_STRUCT.unpack_from(data, crc_offset)
    actual_crc = crc32_bytes(data[:crc_offset])
    if stored_crc != actual_crc:
        fail(
            ERR_BAD_CHECKSUM,
            f"CRC32 校验失败: 尾部存储={stored_crc:08x}, 按正文计算={actual_crc:08x}; "
            "内容可能已损坏或被篡改",
        )

    zone_start = HEADER_SIZE
    zone_end = zone_start + zone_len
    if zone_len == 0 or zone_end > crc_offset:
        fail(ERR_BAD_REFERENCE, f"展区 ID 长度字段 zone_len={zone_len} 越界")
    try:
        zone_id = data[zone_start:zone_end].decode("utf-8")
    except UnicodeDecodeError as exc:
        fail(ERR_BAD_ZONE, f"展区 ID 不是合法 UTF-8: {exc}")
    if not ZONE_ID_RE.match(zone_id):
        fail(ERR_BAD_ZONE, f"展区 ID {zone_id!r} 非法 (要求 1..32 位字母/数字/_/-)")

    if not (1 <= count <= MAX_ICONS_PER_PACKAGE):
        fail(ERR_BAD_COUNT, f"icon_count={count} 超出允许范围 1..{MAX_ICONS_PER_PACKAGE}")

    expected_index_offset = zone_end
    if index_offset != expected_index_offset:
        fail(
            ERR_BAD_REFERENCE,
            f"index_offset={index_offset} 与按头部推导的 {expected_index_offset} 不一致",
        )

    index_end = index_offset + INDEX_ENTRY_SIZE * count
    if index_end > crc_offset:
        fail(
            ERR_BAD_REFERENCE,
            f"索引表结束于偏移 {index_end}, 超出 CRC 前边界 {crc_offset}",
        )

    icons: list[SourceIcon] = []
    seen_orig: set[int] = set()
    body_ranges: list[tuple[int, int, int]] = []  # (start, end, orig_no)

    for i in range(count):
        entry_off = index_offset + i * INDEX_ENTRY_SIZE
        orig_no, width, height, enc_code, _reserved, data_len, data_offset = INDEX_STRUCT.unpack_from(
            data, entry_off
        )

        if not (1 <= width <= MAX_DIM and 1 <= height <= MAX_DIM):
            fail(
                ERR_BAD_DIMENSIONS,
                f"索引#{i} orig_no={orig_no} 的宽高 {width}x{height} 超出 1..{MAX_DIM}",
            )
        if enc_code not in CODE_ENCODINGS:
            fail(
                ERR_BAD_ENCODING,
                f"索引#{i} orig_no={orig_no} 的 encoding 标记={enc_code} 非法 "
                "(仅 0=raw, 1=RLE)",
            )
        encoding = CODE_ENCODINGS[enc_code]

        if data_len == 0:
            fail(ERR_BAD_REFERENCE, f"图标 orig_no={orig_no} 的 data_len=0")
        body_end = data_offset + data_len
        if data_offset < index_end or body_end > crc_offset or body_end < data_offset:
            fail(
                ERR_BAD_REFERENCE,
                f"图标 orig_no={orig_no} 的正文引用越界: data_offset={data_offset}, "
                f"data_len={data_len}, 区间 [{data_offset},{body_end}); "
                f"允许的正文区为 [{index_end},{crc_offset})",
            )
        for start, end, other_orig in body_ranges:
            if data_offset < end and start < body_end:
                fail(
                    ERR_BAD_REFERENCE,
                    f"图标 orig_no={orig_no} 的正文区间 [{data_offset},{body_end}) "
                    f"与 orig_no={other_orig} 的区间 [{start},{end}) 重叠",
                )
        body_ranges.append((data_offset, body_end, orig_no))

        if orig_no in seen_orig:
            fail(
                ERR_DUPLICATE_ORIG,
                f"同一展区 {zone_id} 内原编号 orig_no={orig_no} 出现多次, 查询引用不唯一",
            )
        seen_orig.add(orig_no)

        body = data[data_offset:body_end]
        # 逐正文严格解码: 长度/游程/填充位都要与宽高吻合。
        try:
            decode_body(body, encoding, width, height)
        except CodecError as exc:
            fail(
                ERR_BAD_CODEC,
                f"图标 orig_no={orig_no} ({width}x{height}, {encoding}) 正文无法逐像素还原: {exc}",
            )

        icons.append(
            SourceIcon(
                orig_no=orig_no,
                width=width,
                height=height,
                encoding=encoding,
                body=body,
                index=i,
            )
        )

    return SourcePackage(
        zone_id=zone_id,
        icons=tuple(icons),
        raw=bytes(data),
        sha256=hashlib.sha256(data).hexdigest(),
    )
