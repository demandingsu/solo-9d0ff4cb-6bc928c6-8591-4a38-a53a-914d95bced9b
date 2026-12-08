"""终端合包格式 ``TICP`` (Terminal Icon Package), 版本 1。

合包是"展区目录 + 去重正文表":

```
偏移  长度 字段
0     4   magic = b"TICP"
4     1   version = 1
5     1   flags (保留 0)
6     4   total_length (含末尾 CRC)
10    4   capacity_limit: 本次合包设定容量 (字节)
14    2   zone_count
16    4   icon_count: 目录中图标引用总数
20    4   body_count: 去重后正文份数
24    4   directory_offset (= 32)
28    4   body_table_offset
32    ..  展区目录:
          每个展区: <B zone_len> <zone_id UTF-8> <H icon_count>
          每条图标引用 12 字节 <HHHIBB>:
            orig_no H, width H, height H, body_id I, encoding B, reserved B
..    ..  正文索引表: 每正文 14 字节 <HHBBII>:
            width H, height H, encoding B, reserved B, data_len I, data_offset I
..    ..  正文数据区 (每份去重位图仅一份编码正文)
末4   4   CRC32 (覆盖之前全部字节)
```

查询键为 ``(zone_id, orig_no)``; 目录条目通过 ``body_id`` 指向唯一正文,
因此同尺寸同像素、即使源编码不同的图标在包内只占一份正文。
"""
from __future__ import annotations

import struct
import zlib
from dataclasses import dataclass, field

from .codec import CODE_ENCODINGS, ENCODING_CODES, CodecError, decode_body
from .source_format import CRC_STRUCT, crc32_bytes

MERGED_MAGIC = b"TICP"
MERGED_VERSION = 1

# <4sBBIIHIIII> = 4+1+1+4+4+2+4+4+4+4 = 32
HEADER_STRUCT = struct.Struct("<4sBBIIHIIII")
# <HHHIBB> = 2+2+2+4+1+1 = 12
ICON_REF_STRUCT = struct.Struct("<HHHIBB")
# <HHBBII> = 2+2+1+1+4+4 = 14
BODY_ENTRY_STRUCT = struct.Struct("<HHBBII")
ZONE_COUNT_STRUCT = struct.Struct("<H")
ZONE_LEN_STRUCT = struct.Struct("<B")

HEADER_SIZE = HEADER_STRUCT.size
ICON_REF_SIZE = ICON_REF_STRUCT.size
BODY_ENTRY_SIZE = BODY_ENTRY_STRUCT.size
CRC_SIZE = CRC_STRUCT.size


class MergedFormatError(Exception):
    """合包文件本身损坏 (只应出现在存储被外部破坏时)。"""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass(frozen=True)
class BodyRecord:
    body_id: int
    width: int
    height: int
    encoding: str
    payload: bytes
    pixel_digest: bytes = b""  # sha256(未压缩像素), 去重键的一部分


@dataclass(frozen=True)
class IconRef:
    zone_id: str
    orig_no: int
    width: int
    height: int
    body_id: int
    encoding: str  # 正文实际编码 (与 BodyRecord.encoding 一致)


@dataclass(frozen=True)
class MergedPackage:
    capacity_limit: int
    zone_order: tuple[str, ...]
    refs: dict[tuple[str, int], IconRef]
    zones: dict[str, tuple[IconRef, ...]]
    bodies: dict[int, BodyRecord]
    raw: bytes = field(repr=False, default=b"")

    def find(self, zone_id: str, orig_no: int) -> tuple[IconRef, BodyRecord] | None:
        ref = self.refs.get((zone_id, orig_no))
        if ref is None:
            return None
        return ref, self.bodies[ref.body_id]

    def available_keys(self) -> list[dict]:
        return [
            {"zone_id": z, "orig_no": r.orig_no, "width": r.width, "height": r.height}
            for z in self.zone_order
            for r in self.zones[z]
        ]


# ---------------------------------------------------------------- serialize

def serialize_merged(
    capacity_limit: int,
    zone_order: list[str] | tuple[str, ...],
    zone_refs: dict[str, list[IconRef] | tuple[IconRef, ...]],
    bodies: list[BodyRecord] | tuple[BodyRecord, ...],
) -> bytes:
    """把合包逻辑结构序列化为 TICP 字节 (尚未做容量判断, 由调用方把关)。"""
    directory = bytearray()
    total_icons = 0
    for zone_id in zone_order:
        refs = zone_refs[zone_id]
        zb = zone_id.encode("utf-8")
        if len(zb) > 255:
            raise MergedFormatError("bad_zone", f"展区 ID {zone_id!r} UTF-8 过长")
        directory += ZONE_LEN_STRUCT.pack(len(zb))
        directory += zb
        directory += ZONE_COUNT_STRUCT.pack(len(refs))
        total_icons += len(refs)
        for ref in refs:
            code = ENCODING_CODES[ref.encoding]
            directory += ICON_REF_STRUCT.pack(
                ref.orig_no, ref.width, ref.height, ref.body_id, code, 0
            )

    directory_offset = HEADER_SIZE
    body_table_offset = directory_offset + len(directory)
    body_data_offset = body_table_offset + BODY_ENTRY_SIZE * len(bodies)

    body_table = bytearray()
    body_data = bytearray()
    cursor = body_data_offset
    for body in bodies:
        code = ENCODING_CODES[body.encoding]
        body_table += BODY_ENTRY_STRUCT.pack(
            body.width, body.height, code, 0, len(body.payload), cursor
        )
        body_data += body.payload
        cursor += len(body.payload)

    total_length = (
        HEADER_SIZE + len(directory) + len(body_table) + len(body_data) + CRC_SIZE
    )
    header = HEADER_STRUCT.pack(
        MERGED_MAGIC,
        MERGED_VERSION,
        0,
        total_length,
        capacity_limit,
        len(zone_order),
        total_icons,
        len(bodies),
        directory_offset,
        body_table_offset,
    )
    payload = bytes(header) + bytes(directory) + bytes(body_table) + bytes(body_data)
    return payload + CRC_STRUCT.pack(crc32_bytes(payload))


# ---------------------------------------------------------------- parse

def parse_merged_package(data: bytes | bytearray) -> MergedPackage:
    data = bytes(data)

    def fail(code: str, message: str) -> None:
        raise MergedFormatError(code, message)

    if len(data) < HEADER_SIZE + CRC_SIZE:
        fail("bad_length", f"合包仅 {len(data)} 字节, 不足最小长度")
    (
        magic,
        version,
        _flags,
        total_length,
        capacity_limit,
        zone_count,
        icon_count,
        body_count,
        directory_offset,
        body_table_offset,
    ) = HEADER_STRUCT.unpack_from(data, 0)

    if magic != MERGED_MAGIC:
        fail("bad_magic", f"合包魔数不符: 期望 {MERGED_MAGIC!r}, 实际 {magic!r}")
    if version != MERGED_VERSION:
        fail("bad_version", f"合包版本={version} 不受支持")
    if total_length != len(data):
        fail("bad_length", f"合包长度字段 {total_length} != 实际 {len(data)}")

    crc_offset = len(data) - CRC_SIZE
    (stored_crc,) = CRC_STRUCT.unpack_from(data, crc_offset)
    if stored_crc != crc32_bytes(data[:crc_offset]):
        fail("bad_checksum", "合包 CRC32 校验失败, 文件可能已损坏")

    if directory_offset != HEADER_SIZE:
        fail("bad_reference", f"directory_offset={directory_offset} 非法")
    if body_table_offset < directory_offset:
        fail("bad_reference", "body_table_offset 位于目录之前")

    # ---- 正文表
    table_end = body_table_offset + BODY_ENTRY_SIZE * body_count
    if table_end > crc_offset:
        fail("bad_reference", "正文索引表越界")

    bodies: dict[int, BodyRecord] = {}
    body_ranges: list[tuple[int, int]] = []
    for bid in range(body_count):
        off = body_table_offset + bid * BODY_ENTRY_SIZE
        width, height, enc_code, _res, data_len, data_offset = BODY_ENTRY_STRUCT.unpack_from(
            data, off
        )
        if not (1 <= width <= 256 and 1 <= height <= 256):
            fail("bad_dimensions", f"正文#{bid} 宽高 {width}x{height} 非法")
        if enc_code not in CODE_ENCODINGS:
            fail("bad_encoding", f"正文#{bid} 编码标记 {enc_code} 非法")
        body_end = data_offset + data_len
        data_start = table_end  # 数据区紧跟索引表 (序列化约定)
        if data_offset < data_start or body_end > crc_offset:
            fail(
                "bad_reference",
                f"正文#{bid} 引用 [{data_offset},{body_end}) 越界 "
                f"(数据区起点 {data_start}, CRC 前边界 {crc_offset})",
            )
        for s, e in body_ranges:
            if data_offset < e and s < body_end:
                fail("bad_reference", f"正文#{bid} 与其他正文区间重叠")
        body_ranges.append((data_offset, body_end))
        payload = data[data_offset:body_end]
        encoding = CODE_ENCODINGS[enc_code]
        try:
            decode_body(payload, encoding, width, height)
        except CodecError as exc:
            fail("bad_codec", f"正文#{bid} ({width}x{height},{encoding}) 解码失败: {exc}")
        bodies[bid] = BodyRecord(bid, width, height, encoding, payload)

    # ---- 展区目录
    pos = directory_offset
    zones: dict[str, list[IconRef]] = {}
    refs: dict[tuple[str, int], IconRef] = {}
    zone_order: list[str] = []
    parsed_icons = 0
    for _z in range(zone_count):
        if pos + ZONE_LEN_STRUCT.size > crc_offset:
            fail("bad_reference", "展区长度字段越界")
        (zone_len,) = ZONE_LEN_STRUCT.unpack_from(data, pos)
        pos += ZONE_LEN_STRUCT.size
        if zone_len == 0 or pos + zone_len + ZONE_COUNT_STRUCT.size > crc_offset:
            fail("bad_reference", "展区 ID 越界或为空")
        zone_id = data[pos : pos + zone_len].decode("utf-8")
        pos += zone_len
        (zicon_count,) = ZONE_COUNT_STRUCT.unpack_from(data, pos)
        pos += ZONE_COUNT_STRUCT.size
        if zone_id in zones:
            fail("duplicate_zone", f"合包目录中展区 {zone_id!r} 重复")
        zone_refs_list: list[IconRef] = []
        for _i in range(zicon_count):
            if pos + ICON_REF_SIZE > crc_offset:
                fail("bad_reference", "图标引用条目越界")
            orig_no, width, height, body_id, enc_code, _res = ICON_REF_STRUCT.unpack_from(
                data, pos
            )
            pos += ICON_REF_SIZE
            if body_id not in bodies:
                fail("bad_reference", f"展区 {zone_id} orig={orig_no} 引用不存在的 body_id={body_id}")
            body = bodies[body_id]
            if (width, height) != (body.width, body.height):
                fail(
                    "bad_reference",
                    f"展区 {zone_id} orig={orig_no} 尺寸 {width}x{height} 与正文 "
                    f"#{body_id} 尺寸 {body.width}x{body.height} 不一致",
                )
            if enc_code != ENCODING_CODES[body.encoding]:
                fail("bad_encoding", f"展区 {zone_id} orig={orig_no} 编码标记与正文不一致")
            key = (zone_id, orig_no)
            if key in refs:
                fail("duplicate_orig_no", f"合包中 {zone_id}/{orig_no} 重复")
            ref = IconRef(zone_id, orig_no, width, height, body_id, body.encoding)
            refs[key] = ref
            zone_refs_list.append(ref)
            parsed_icons += 1
        zones[zone_id] = tuple(zone_refs_list)
        zone_order.append(zone_id)

    if parsed_icons != icon_count:
        fail("bad_count", f"目录图标数 {parsed_icons} 与头部 icon_count={icon_count} 不符")
    if pos != body_table_offset:
        fail(
            "bad_reference",
            f"目录结束于 {pos}, 与 body_table_offset={body_table_offset} 不一致",
        )

    return MergedPackage(
        capacity_limit=capacity_limit,
        zone_order=tuple(zone_order),
        refs=refs,
        zones=zones,
        bodies=bodies,
        raw=bytes(data),
    )
