#!/usr/bin/env python3
"""核心逻辑自测 (不依赖网络/服务器): 直接调用 app 层。

既可直接运行:  /tmp/iconvenv/bin/python tests/test_core.py
也兼容 pytest:  pytest tests/test_core.py
覆盖: 编解码往返 / RLE 65535 拆条 / raw 填充位 / 样例场景 /
      跨编码像素去重 / 暂存槽 <=2 / 容量闸门 / 坏包与超容量回滚 / last-good 持久化。
"""
from __future__ import annotations

import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.codec import (  # noqa: E402
    Bitmap,
    decode_body,
    decode_raw,
    encode_rle,
    encode_raw,
    make_png,
)
from app.merger import MAX_CONCURRENT_DECODED_BITMAPS, MergeFailure, StagingPool, merge_source_blobs  # noqa: E402
from app.merged_format import parse_merged_package  # noqa: E402
from app.source_format import (  # noqa: E402
    PackageFormatError,
    parse_source_package,
)
from app.storage import PackageStore  # noqa: E402

SAMPLES = ROOT / "samples"
GOOD = sorted((SAMPLES / "good").glob("*.bin"))
CORRUPT = sorted((SAMPLES / "corrupt").glob("*.bin"))

CHECKS: list[tuple[str, callable]] = []


def check(name: str):
    def deco(fn):
        CHECKS.append((name, fn))
        return fn

    return deco


def _load_good_blobs() -> list[tuple[str, bytes]]:
    return [(p.name, p.read_bytes()) for p in GOOD]


# ---------------------------------------------------------------- codec

@check("raw/rle 往返: 多种尺寸与图案逐像素一致 (含 256x256)")
def test_codec_roundtrip():
    patterns = {
        "allzero": lambda w, h: bytes(w * h),
        "allone": lambda w, h: bytes((1,) * (w * h)),
        "checker": lambda w, h: bytes(((x + y) & 1) for y in range(h) for x in range(w)),
        "stripes": lambda w, h: bytes((x // 3) & 1 for y in range(h) for x in range(w)),
        "pseudo": lambda w, h: bytes(((x * 7 + y * 13 + x * y) * 31 + 7) & 1
                                  for y in range(h) for x in range(w)),
    }
    sizes = [(1, 1), (1, 8), (8, 1), (9, 1), (16, 16), (24, 24), (32, 16), (256, 256)]
    for w, h in sizes:
        for pname, maker in patterns.items():
            bm = Bitmap(w, h, maker(w, h))
            for enc, enc_fn, dec in (
                ("raw", encode_raw, decode_raw),
                ("rle", encode_rle, lambda d, W, H: decode_body(d, "rle", W, H)),
            ):
                body = enc_fn(bm)
                restored = dec(body, w, h) if enc == "raw" else decode_body(body, "rle", w, h)
                assert restored.pixels == bm.pixels, f"{w}x{h} {pname} {enc} 像素不一致"
    # PNG 签名与 IHDR 尺寸
    png = make_png(Bitmap(4, 2, bytes([1, 0, 1, 0] * 2)), scale=3)
    assert png[:8] == b"\x89PNG\r\n\x1a\n"
    assert png[16:20] == (12).to_bytes(4, "big") and png[20:24] == (6).to_bytes(4, "big")


@check("RLE 超长游程 65536 像素拆成 65535+1 两条且可还原")
def test_rle_split():
    bm = Bitmap(256, 256, bytes((1,) * 65536))
    body = encode_rle(bm)
    import struct
    runs = [struct.unpack_from("<HB", body, off) for off in range(0, len(body), 3)]
    assert runs == [(65535, 1), (1, 1)], runs
    assert decode_body(body, "rle", 256, 256).pixels == bm.pixels


@check("raw 行填充位非 0 被拒绝")
def test_raw_padding():
    # 9 宽: 每行 2 字节, 最后字节低 7 位为填充; 置一个填充位
    bad = bytearray(encode_raw(Bitmap(9, 1, bytes([1] * 9))))
    bad[1] |= 0x01
    try:
        decode_raw(bytes(bad), 9, 1)
    except Exception as exc:
        assert "填充位" in str(exc)
    else:
        raise AssertionError("填充位非 0 应当报错")


# ---------------------------------------------------------------- samples / scenarios

@check("完好样例全部解析, 同号不同图/跨编码同像素关系成立")
def test_sample_relationships():
    pkgs = {p.name: parse_source_package(p.read_bytes(), label=p.name) for p in GOOD}
    a = pkgs["zone_alpha.bin"]
    b = pkgs["zone_beta.bin"]
    c = pkgs["zone_gamma.bin"]

    def icon(pkg, orig):
        return next(i for i in pkg.icons if i.orig_no == orig)

    a1 = decode_body(icon(a, 1).body, icon(a, 1).encoding, 16, 16)
    b1 = decode_body(icon(b, 1).body, icon(b, 1).encoding, 16, 16)
    c1 = decode_body(icon(c, 1).body, icon(c, 1).encoding, 16, 16)
    assert a1.pixels != b1.pixels, "A/1 与 B/1 必须是不同图标 (同号不同图)"
    assert a1.pixels == c1.pixels, "A/1(raw) 与 C/1(rle) 必须像素相同"

    a3 = icon(a, 3)
    b7 = icon(b, 7)
    assert (a3.encoding, b7.encoding) == ("raw", "rle")
    ga = decode_body(a3.body, a3.encoding, 24, 24)
    gb = decode_body(b7.body, b7.encoding, 24, 24)
    assert ga.pixels == gb.pixels, "A/3 raw 与 B/7 rle 必须像素相同 (跨编码去重前提)"


@check("7 个损坏样例各自命中预期错误码")
def test_corrupt_codes():
    expected = {
        "bad_magic.bin": "bad_magic",
        "bad_length.bin": "bad_length",
        "bad_truncated.bin": "bad_length",
        "bad_checksum.bin": "bad_checksum",
        "bad_reference.bin": "bad_reference",
        "bad_duplicate_orig.bin": "duplicate_orig_no",
        "bad_rle.bin": "bad_codec",
    }
    for p in CORRUPT:
        try:
            parse_source_package(p.read_bytes(), label=p.name)
        except PackageFormatError as exc:
            assert exc.code == expected[p.name], f"{p.name}: {exc.code} != {expected[p.name]}"
        else:
            raise AssertionError(f"{p.name} 应当失败")


# ---------------------------------------------------------------- merge

@check("合入全部完好样例: 8 图标 -> 6 正文, 复用 2 次, 暂存峰值 2")
def test_merge_dedup_report():
    result = merge_source_blobs(_load_good_blobs(), capacity_limit=65536)
    r = result.report
    assert r["icon_count"] == 8, r["icon_count"]
    assert r["body_count"] == 6, r["body_count"]
    assert r["dedup"]["reused_icon_references"] == 2, r["dedup"]
    assert r["dedup"]["bodies_saved_vs_icons"] == 2
    assert r["staging"]["max_concurrent_decoded_bitmaps"] == 2
    assert r["staging"]["peak_decoded_bitmaps"] == 2, r["staging"]
    assert r["package"]["bytes"] <= 65536
    assert result.package_bytes[:4] == b"TICP"

    mp = parse_merged_package(result.package_bytes)
    assert mp.zone_order == ("A", "B", "C")
    # 同号图标逐像素还原正确
    src = {p.name: parse_source_package(p.read_bytes()) for p in GOOD}
    for zone, orig, fname in [("A", 1, "zone_alpha.bin"), ("B", 1, "zone_beta.bin"),
                              ("C", 1, "zone_gamma.bin"), ("A", 3, "zone_alpha.bin"),
                              ("B", 7, "zone_beta.bin"), ("C", 99, "zone_gamma.bin"),
                              ("B", 42, "zone_beta.bin"), ("A", 2, "zone_alpha.bin")]:
        ref, body = mp.find(zone, orig)
        assert ref is not None, f"缺少 {zone}/{orig}"
        got = decode_body(body.payload, body.encoding, body.width, body.height).pixels
        sic = next(i for i in src[fname].icons if i.orig_no == orig)
        want = decode_body(sic.body, sic.encoding, sic.width, sic.height).pixels
        assert got == want, f"{zone}/{orig} 像素还原不一致"

    # 去重事实: A/3 与 B/7 指向同一 body_id; A/1 与 C/1 同一 body_id
    assert mp.find("A", 3)[0].body_id == mp.find("B", 7)[0].body_id
    assert mp.find("A", 1)[0].body_id == mp.find("C", 1)[0].body_id
    # 每个正文只出现一份载荷
    assert len(mp.bodies) == 6


@check("暂存池强制上限 2: 第三幅位图直接抛错")
def test_staging_pool_limit():
    pool = StagingPool(MAX_CONCURRENT_DECODED_BITMAPS)
    bm = Bitmap(1, 1, b"\x01")
    pool.stage("a", bm)
    pool.stage("b", bm)
    assert pool.peak == 2
    try:
        pool.stage("c", bm)
    except Exception as exc:
        assert "上限 2" in str(exc)
    else:
        raise AssertionError("第三幅暂存应被拒绝")
    pool.release("a")
    pool.release("b")
    assert pool.active == 0


@check("超容量合包抛 413 且原因含字节数; 容量恰好等于包长时成功")
def test_capacity_gate():
    blobs = _load_good_blobs()
    ok = merge_source_blobs(blobs, 65536)
    size = ok.package_bytes and len(ok.package_bytes)
    try:
        merge_source_blobs(blobs, capacity_limit=size - 1)
    except MergeFailure as exc:
        assert exc.code == "capacity_exceeded"
        assert exc.status_code == 413
        assert exc.reasons[0]["package_bytes"] == size
        assert exc.reasons[0]["excess_bytes"] == 1
    else:
        raise AssertionError("容量差 1 也应失败")
    # 边界: 恰好容纳
    edge = merge_source_blobs(blobs, capacity_limit=size)
    assert len(edge.package_bytes) == size


@check("坏源包收集原因并整体拒绝 (不产生结果)")
def test_bad_sources_rejected():
    bad = (SAMPLES / "corrupt" / "bad_checksum.bin").read_bytes()
    try:
        merge_source_blobs([("good.bin", GOOD[0].read_bytes()),
                            ("bad_checksum.bin", bad)], 65536)
    except MergeFailure as exc:
        assert exc.code == "source_invalid" and exc.status_code == 400
        codes = {r["code"] for r in exc.reasons}
        assert "bad_checksum" in codes
        assert exc.reasons[0]["source"] == "bad_checksum.bin"
    else:
        raise AssertionError("含坏包的合包必须失败")

    # 一次传入多个坏包 -> 多个原因
    multi = [("m1.bin", (SAMPLES / "corrupt" / "bad_magic.bin").read_bytes()),
             ("m2.bin", (SAMPLES / "corrupt" / "bad_reference.bin").read_bytes())]
    try:
        merge_source_blobs(multi, 65536)
    except MergeFailure as exc:
        assert len(exc.reasons) == 2, exc.reasons
        assert {r["code"] for r in exc.reasons} == {"bad_magic", "bad_reference"}


# ---------------------------------------------------------------- storage rollback

@check("last-good 原子提交; 失败合包不覆盖; 新 store 实例可恢复")
def test_storage_rollback_and_recovery():
    with tempfile.TemporaryDirectory() as td:
        store = PackageStore(Path(td) / "data")
        first = merge_source_blobs(_load_good_blobs(), 65536)
        store.commit(first.package_bytes, first.meta)
        fp1 = store.fingerprint()
        assert fp1 is not None and fp1[1] == len(first.package_bytes)

        # 坏包合包失败 -> 存储不变
        try:
            merge_source_blobs([("x.bin", (SAMPLES / "corrupt" / "bad_magic.bin").read_bytes())], 65536)
        except MergeFailure:
            pass
        else:
            raise AssertionError("坏包应失败")
        assert store.fingerprint() == fp1

        # 超容量失败 -> 存储不变
        try:
            merge_source_blobs(_load_good_blobs(), capacity_limit=32)
        except MergeFailure as exc:
            assert exc.code == "capacity_exceeded"
        else:
            raise AssertionError("超容量应失败")
        assert store.fingerprint() == fp1

        # 模拟进程重启: 新 store 读回 last-good 且可解析
        reopened = PackageStore(Path(td) / "data")
        data = reopened.current_bytes()
        assert data == first.package_bytes
        mp = parse_merged_package(data)
        assert len(mp.refs) == 8 and len(mp.bodies) == 6
        meta = reopened.current_meta()
        assert meta and meta["committed"] is True and meta["icon_count"] == 8


def main() -> int:
    print(f"运行 {len(CHECKS)} 项核心自测 ...\n")
    passed = 0
    for name, fn in CHECKS:
        try:
            fn()
        except Exception as exc:  # noqa: BLE001
            print(f"[FAIL] {name}: {type(exc).__name__}: {exc}")
            return 1
        print(f"[PASS] {name}")
        passed += 1
    print(f"\n全部 {passed}/{len(CHECKS)} 项通过。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
