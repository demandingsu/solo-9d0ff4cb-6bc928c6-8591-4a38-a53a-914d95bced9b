"""合包编排。

关键约束的落地方式:

1. 任一源包先做完整校验 (魔数/长度/CRC/引用/重复编号/逐正文解码),
   所有坏源包的原因一次性收集; 只要有一个不合格就抛出 :class:`MergeFailure`,
   不产生任何新包, 存储层的 last-good 原封不动。
2. 合包过程用 :class:`StagingPool` 显式管理"已解码位图"暂存槽, 上限 2:
   - 处理新图标时只暂存 ``incoming`` 一幅;
   - 命中像素摘要时, 为做逐像素防碰撞比对, 再解码规范正文得到 ``probe``
     一幅 —— 此刻恰好 2 槽; 比对完立即释放。
   槽位超限会直接抛错 (而不是靠约定), 并记录峰值 ``peak`` 写入报告。
3. 去重键为 ``(width, height, sha256(未压缩像素))``; 摘要命中后仍逐像素
   比对 (防哈希碰撞), 相同则复用同一 body_id, 即使两个源正文编码不同。
4. 序列化出完整 TICP 后再做容量闸门: ``len(package) <= capacity_limit``,
   否则 :class:`MergeFailure` (status 413), 同样不提交。
"""
from __future__ import annotations

import hashlib
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Iterator

from .codec import Bitmap, decode_body, encode_bitmap
from .merged_format import BodyRecord, IconRef, serialize_merged
from .source_format import PackageFormatError, SourcePackage, parse_source_package

MAX_CONCURRENT_DECODED_BITMAPS = 2


class MergeFailure(Exception):
    """合包被拒绝 / 退回。``reasons`` 为逐条原因 (坏源包或容量)。"""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        status_code: int = 400,
        reasons: list[dict] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code
        self.reasons = reasons or []


class StagingLimitError(RuntimeError):
    pass


class StagingPool:
    """已解码位图暂存池: 任意时刻存活的解码位图不超过 ``max_slots``。"""

    def __init__(self, max_slots: int = MAX_CONCURRENT_DECODED_BITMAPS) -> None:
        if max_slots < 1:
            raise ValueError("max_slots 必须 >= 1")
        self.max_slots = max_slots
        self._slots: dict[str, Bitmap] = {}
        self.peak = 0
        self.stage_calls = 0

    def stage(self, name: str, bitmap: Bitmap) -> Bitmap:
        if name in self._slots:
            raise StagingLimitError(f"暂存槽位 {name!r} 已被占用")
        if len(self._slots) >= self.max_slots:
            raise StagingLimitError(
                f"已解码位图暂存数将达到 {len(self._slots) + 1}, "
                f"超过上限 {self.max_slots} —— 合包内存约束被破坏"
            )
        self._slots[name] = bitmap
        self.stage_calls += 1
        self.peak = max(self.peak, len(self._slots))
        return bitmap

    def release(self, name: str) -> None:
        self._slots.pop(name, None)

    @contextmanager
    def staged(self, name: str, bitmap: Bitmap) -> Iterator[Bitmap]:
        try:
            yield self.stage(name, bitmap)
        finally:
            self.release(name)

    @property
    def active(self) -> int:
        return len(self._slots)


@dataclass
class MergeResult:
    package_bytes: bytes
    report: dict
    meta: dict
    sources: list[SourcePackage] = field(default_factory=list)


def _pixel_digest(bm: Bitmap) -> bytes:
    return hashlib.sha256(bm.pixels).digest()


def merge_source_blobs(
    blobs: list[tuple[str, bytes]],
    capacity_limit: int,
) -> MergeResult:
    """对 ``(来源标签, 源包字节)`` 列表执行完整合包, 返回可提交的结果。

    任何失败都抛 :class:`MergeFailure`; 调用方据此保证不覆盖 last-good。
    """
    if not blobs:
        raise MergeFailure("no_sources", "没有收到任何源包文件")
    if capacity_limit < 1:
        raise MergeFailure("bad_capacity", f"容量上限非法: {capacity_limit}")

    # ---- 阶段 1: 全部源包校验, 收集原因 -------------------------------------
    sources: list[SourcePackage] = []
    reasons: list[dict] = []
    for label, data in blobs:
        try:
            pkg = parse_source_package(data, label=label or "unnamed")
        except PackageFormatError as exc:
            reasons.append(
                {
                    "source": label or "unnamed",
                    "code": exc.code,
                    "message": exc.message,
                }
            )
        else:
            sources.append(pkg)

    if reasons:
        raise MergeFailure(
            "source_invalid",
            f"{len(reasons)} 个源包未通过魔数/长度/校验/引用检查, "
            "整次合包退回, 上次成功的包保持可下载",
            status_code=400,
            reasons=reasons,
        )

    # ---- 阶段 2: 逐图标解码、去重、建目录 ----------------------------------
    pool = StagingPool(MAX_CONCURRENT_DECODED_BITMAPS)
    bodies: list[BodyRecord] = []
    # 去重索引: (w, h, sha256(pixels)) -> [body_id, ...] (摘要碰撞时逐个体检)
    body_index: dict[tuple[int, int, bytes], list[int]] = {}

    zone_order: list[str] = []
    zone_refs: dict[str, list[IconRef]] = {}
    seen_identity: set[tuple[str, int]] = set()

    icon_reports: list[dict] = []
    total_icons = 0
    reused_refs = 0

    for src in sources:
        if src.zone_id not in zone_refs:
            zone_refs[src.zone_id] = []
            zone_order.append(src.zone_id)

        for icon in src.icons:
            identity = (src.zone_id, icon.orig_no)
            if identity in seen_identity:
                raise MergeFailure(
                    "duplicate_identity",
                    f"展区 {src.zone_id} 的原编号 {icon.orig_no} 出现在多个源包中, "
                    "查询键 (展区, 原编号) 不唯一, 整次合包退回",
                    status_code=400,
                    reasons=[
                        {
                            "source": src.sha256[:12],
                            "code": "duplicate_identity",
                            "message": f"({src.zone_id}, {icon.orig_no}) 重复引用",
                        }
                    ],
                )
            seen_identity.add(identity)

            # 槽位 1: 当前待合入的已解码位图
            with pool.staged(
                "incoming",
                decode_body(icon.body, icon.encoding, icon.width, icon.height),
            ) as incoming:
                digest = _pixel_digest(incoming)
                dedup_key = (icon.width, icon.height, digest)

                chosen_body_id: int | None = None
                match_via = "new"
                for candidate_id in body_index.get(dedup_key, []):
                    candidate = bodies[candidate_id]
                    # 槽位 2: 把候选规范正文解码成位图做逐像素比对
                    with pool.staged(
                        "probe",
                        decode_body(
                            candidate.payload,
                            candidate.encoding,
                            candidate.width,
                            candidate.height,
                        ),
                    ) as probe:
                        identical = probe.pixels == incoming.pixels
                    if identical:
                        chosen_body_id = candidate_id
                        match_via = "pixel_dedup"
                        break
                    # 摘要碰撞 (理论上 sha256 不会发生): 继续找下一个候选

                if chosen_body_id is None:
                    # 新正文: 用 auto 选较小编码作为合包内的规范正文
                    canonical_encoding, payload = encode_bitmap(incoming, "auto")
                    body_id = len(bodies)
                    bodies.append(
                        BodyRecord(
                            body_id=body_id,
                            width=icon.width,
                            height=icon.height,
                            encoding=canonical_encoding,
                            payload=payload,
                            pixel_digest=digest,
                        )
                    )
                    body_index.setdefault(dedup_key, []).append(body_id)
                    canonical_encoding_name = canonical_encoding
                else:
                    reused_refs += 1
                    canonical_encoding_name = bodies[chosen_body_id].encoding

            ref = IconRef(
                zone_id=src.zone_id,
                orig_no=icon.orig_no,
                width=icon.width,
                height=icon.height,
                body_id=chosen_body_id if chosen_body_id is not None else body_id,
                encoding=canonical_encoding_name,
            )
            zone_refs[src.zone_id].append(ref)
            total_icons += 1

            icon_reports.append(
                {
                    "zone_id": src.zone_id,
                    "orig_no": icon.orig_no,
                    "width": icon.width,
                    "height": icon.height,
                    "source_encoding": icon.encoding,
                    "canonical_encoding": canonical_encoding_name,
                    "body_id": ref.body_id,
                    "reused_body": match_via == "pixel_dedup",
                    "dedup_match": match_via,
                    "source_sha256": src.sha256,
                }
            )

    # 不变量自检: 暂存峰值不得超过 2
    if pool.peak > MAX_CONCURRENT_DECODED_BITMAPS:
        raise MergeFailure(
            "staging_limit_violation",
            f"暂存峰值 {pool.peak} 超过上限 {MAX_CONCURRENT_DECODED_BITMAPS}",
        )

    # ---- 阶段 3: 序列化 + 容量闸门 -----------------------------------------
    package_bytes = serialize_merged(capacity_limit, zone_order, zone_refs, bodies)
    package_size = len(package_bytes)
    package_sha = hashlib.sha256(package_bytes).hexdigest()

    if package_size > capacity_limit:
        raise MergeFailure(
            "capacity_exceeded",
            f"成包 {package_size} 字节超过设定容量 {capacity_limit} 字节 "
            f"(超出 {package_size - capacity_limit} 字节); 整次合包退回, "
            "上次成功的包仍可下载",
            status_code=413,
            reasons=[
                {
                    "code": "capacity_exceeded",
                    "message": (
                        f"package_bytes={package_size} > capacity_bytes={capacity_limit}"
                    ),
                    "package_bytes": package_size,
                    "capacity_bytes": capacity_limit,
                    "excess_bytes": package_size - capacity_limit,
                }
            ],
        )

    report = {
        "ok": True,
        "package": {
            "magic": "TICP",
            "bytes": package_size,
            "sha256": package_sha,
            "capacity_limit_bytes": capacity_limit,
            "capacity_remaining_bytes": capacity_limit - package_size,
        },
        "zones": zone_order,
        "icon_count": total_icons,
        "body_count": len(bodies),
        "dedup": {
            "rule": "width/height/pixels 完全相同 -> 全包仅存一份正文 (与源编码无关)",
            "reused_icon_references": reused_refs,
            "bodies_saved_vs_icons": total_icons - len(bodies),
        },
        "staging": {
            "max_concurrent_decoded_bitmaps": MAX_CONCURRENT_DECODED_BITMAPS,
            "peak_decoded_bitmaps": pool.peak,
            "stage_calls": pool.stage_calls,
        },
        "sources": [
            {
                "label": _label_for(blobs, pkg),
                "zone_id": pkg.zone_id,
                "icon_count": len(pkg.icons),
                "bytes": len(pkg.raw),
                "sha256": pkg.sha256,
            }
            for pkg in sources
        ],
        "icons": icon_reports,
        "committed": False,  # 由 storage.commit 成功后置为 True 的 meta 副本
    }
    meta = {
        "merged_at_utc": _utc_now_iso(),
        **report,
        "committed": True,
    }
    return MergeResult(package_bytes=package_bytes, report=report, meta=meta, sources=sources)


def _label_for(blobs: list[tuple[str, bytes]], pkg: SourcePackage) -> str:
    for label, data in blobs:
        if bytes(data) == pkg.raw:
            return label
    return pkg.zone_id


def _utc_now_iso() -> str:
    from datetime import datetime, timezone

    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
