#!/usr/bin/env python3
"""端到端自测: 对运行中的 FastAPI 服务走真实 HTTP 链路。

前置: 服务已启动 (本地 uvicorn 或 docker compose up), 并已生成样例
      (python scripts/make_samples.py; Docker 镜像内已含样例)。

用法:
    python scripts/selftest.py                 # 默认 http://127.0.0.1:8000
    BASE_URL=http://127.0.0.1:8000 python scripts/selftest.py

覆盖任务点名的三项:
  1) 同号图标: A/1 小屋 vs B/1 人像 (同编号不同像素), C/1 小屋与 A/1 相同;
  2) 跨编码去重: A/3 raw 与 B/7 rle 共用一个 body_id, 8 图标仅 6 正文;
  3) 坏包退回: 7 类损坏样例 + 混合批次 + 超容量, 每次失败后
     /api/v1/merged/download 的 sha256 与首次成功包完全一致。
另测: 编包接口往返、inspect 解码、PNG 输出、/docs 可访问、404。
"""
from __future__ import annotations

import hashlib
import json
import os
import sys
import urllib.error
import urllib.request
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.codec import bitmap_to_rows, decode_body  # noqa: E402
from app.merged_format import parse_merged_package  # noqa: E402
from app.source_format import parse_source_package  # noqa: E402

BASE_URL = os.environ.get("BASE_URL", "http://127.0.0.1:8000").rstrip("/")
SAMPLES = ROOT / "samples"

_failures: list[str] = []
_passes = 0


def check(cond: bool, label: str, detail: str = "") -> None:
    global _passes
    if cond:
        _passes += 1
        print(f"[PASS] {label}")
    else:
        _failures.append(f"{label} {detail}".strip())
        print(f"[FAIL] {label} {detail}")


def http(method: str, path: str, body: bytes | None = None,
         headers: dict[str, str] | None = None, timeout: int = 60):
    req = urllib.request.Request(
        BASE_URL + path, data=body, method=method, headers=headers or {}
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, {k.lower(): v for k, v in resp.headers.items()}, resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, {k.lower(): v for k, v in (exc.headers or {}).items()}, exc.read()


def http_json(method: str, path: str, payload: dict | None = None):
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
    headers = {"Content-Type": "application/json"} if body is not None else {}
    status, _h, raw = http(method, path, body, headers)
    try:
        return status, json.loads(raw.decode("utf-8"))
    except json.JSONDecodeError:
        return status, {"_raw": raw[:500].decode("utf-8", "replace")}


def multipart(fields: dict[str, str], files: list[tuple[str, str, bytes, str]]):
    """files: (表单字段名, 文件名, 字节, content-type)。"""
    boundary = "----selftest" + uuid.uuid4().hex
    chunks: list[bytes] = []
    for name, value in fields.items():
        chunks.append(
            f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n'
            f"{value}\r\n".encode("utf-8")
        )
    for field_name, filename, data, ctype in files:
        chunks.append(
            f'--{boundary}\r\nContent-Disposition: form-data; name="{field_name}"; '
            f'filename="{filename}"\r\nContent-Type: {ctype}\r\n\r\n'.encode("utf-8")
        )
        chunks.append(data)
        chunks.append(b"\r\n")
    chunks.append(f"--{boundary}--\r\n".encode("utf-8"))
    body = b"".join(chunks)
    return body, {"Content-Type": f"multipart/form-data; boundary={boundary}",
                  "Content-Length": str(len(body))}


def merge_files(paths: list[Path], capacity: int | None = None):
    files = [("files", p.name, p.read_bytes(), "application/octet-stream") for p in paths]
    fields = {} if capacity is None else {"capacity": str(capacity)}
    body, headers = multipart(fields, files)
    return http("POST", "/api/v1/merge", body, headers)


def expected_bit_rows(fname: str, orig: int) -> list[str]:
    pkg = parse_source_package((SAMPLES / "good" / fname).read_bytes(), label=fname)
    icon = next(i for i in pkg.icons if i.orig_no == orig)
    bm = decode_body(icon.body, icon.encoding, icon.width, icon.height)
    return bitmap_to_rows(bm, ink="1", bg="0")


def sha256(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def main() -> int:
    print(f"=== 端到端自测 against {BASE_URL} ===\n")

    # 0) 基础可达性 / 文档
    st, _h, raw = http("GET", "/healthz")
    check(st == 200 and json.loads(raw)["status"] == "ok", "健康检查 /healthz", f"status={st}")
    st, _h, raw = http("GET", "/docs")
    check(st == 200 and b"swagger" in raw.lower(), "/docs Swagger 页面可访问", f"status={st}")
    st, _h, raw = http("GET", "/")
    check(st == 200 and "合包" in raw.decode("utf-8", "replace"), "根路径中文引导页", f"status={st}")
    st, _h, raw = http("GET", "/api/v1/config")
    cfg = json.loads(raw)
    check(cfg["format"]["source_magic"] == "GICP"
          and cfg["format"]["merged_magic"] == "TICP"
          and cfg["format"]["max_concurrent_decoded_bitmaps_during_merge"] == 2,
          "配置接口暴露格式与暂存上限", str(cfg.get("format")))

    # 1) 编包接口: JSON 字符画 -> GICP 二进制, 再用 inspect 解码核对
    encode_req = {
        "zone_id": "T",
        "icons": [{
            "orig_no": 7, "width": 8, "height": 8, "encoding": "auto",
            "rows": ["........", "...##...", "..####..", ".######.",
                     "########", "...##...", "...##...", "...##..."],
        }],
    }
    encode_body = json.dumps(encode_req, ensure_ascii=False).encode("utf-8")
    st, headers, raw = http("POST", "/api/v1/encode", encode_body,
                            {"Content-Type": "application/json"})
    check(st == 200 and raw[:4] == b"GICP", "编包接口返回 GICP 源包",
          f"status={st} magic={raw[:4]!r} body={raw[:200]!r}")
    check(headers.get("content-disposition", "").find("zone_T.bin") >= 0,
          "编包响应带下载文件名", headers.get("content-disposition", ""))
    enc_pkg = parse_source_package(raw, label="encode-api")
    check(enc_pkg.zone_id == "T" and len(enc_pkg.icons) == 1
          and enc_pkg.icons[0].orig_no == 7, "编包产物可被同一格式解析",
          f"zone={enc_pkg.zone_id}")

    body, hdrs = multipart({}, [("file", "encoded.bin", raw, "application/octet-stream")])
    st, _h, raw = http("POST", "/api/v1/inspect", body, hdrs)
    insp = json.loads(raw)
    check(st == 200 and insp["kind"] == "source" and insp["icons"][0]["rows"][4] == "########",
          "inspect 解码返回逐像素字符画", f"status={st} {raw[:200]!r}")

    # 非法字符画 (第二行长度 7 != width 8) -> 422
    bad_req = {"zone_id": "T", "icons": [{"orig_no": 1, "width": 8, "height": 2,
                                          "rows": ["........", "..###.."]}]}
    st, errj = http_json("POST", "/api/v1/encode", bad_req)
    check(st == 422 and errj.get("error", {}).get("code") == "bad_codec",
          "行宽不符的编包请求被 422 拒绝并给出原因", f"status={st} body={errj}")

    # 2) 首次成功合入全部完好样例
    good_paths = sorted((SAMPLES / "good").glob("*.bin"))
    st, _h, raw = merge_files(good_paths)
    report = json.loads(raw)
    check(st == 200 and report.get("ok") is True, "合包 3 个完好源包返回 200",
          f"status={st} body={raw[:300]!r}")
    check(report.get("icon_count") == 8, "图标引用总数=8", str(report.get("icon_count")))
    check(report.get("body_count") == 6, "去重后正文数=6 (8 图标)", str(report.get("body_count")))
    dedup = report.get("dedup", {})
    check(dedup.get("reused_icon_references") == 2
          and dedup.get("bodies_saved_vs_icons") == 2,
          "跨包/跨编码去重复用=2 份正文", str(dedup))
    staging = report.get("staging", {})
    check(staging.get("peak_decoded_bitmaps") == 2
          and staging.get("max_concurrent_decoded_bitmaps") == 2,
          "合包暂存已解码位图峰值=2 (上限 2)", str(staging))
    pkg_bytes = report["package"]["bytes"]
    pkg_sha = report["package"]["sha256"]
    check(pkg_bytes <= cfg["capacity_bytes"], "成包字节数在设定容量内",
          f"{pkg_bytes} <= {cfg['capacity_bytes']}")

    # 3) 下载 last-good, 与报告摘要一致
    st, _h, dl1 = http("GET", "/api/v1/merged/download")
    check(st == 200 and dl1[:4] == b"TICP", "下载上次成功包为 TICP", f"status={st}")
    h1 = sha256(dl1)
    check(h1 == pkg_sha, "下载包 sha256 与合包报告一致", f"{h1} vs {pkg_sha}")

    # 4) 同号图标: A/1 vs B/1 不同, C/1 == A/1, 且与源包逐像素一致
    for zone, orig, fname in [("A", 1, "zone_alpha.bin"), ("B", 1, "zone_beta.bin"),
                              ("C", 1, "zone_gamma.bin")]:
        st, _h, raw = http("GET", f"/api/v1/icons/{zone}/{orig}")
        data = json.loads(raw)
        want = expected_bit_rows(fname, orig)
        check(st == 200 and data.get("bit_rows") == want,
              f"同号查询 {zone}/{orig} 逐像素还原与源包一致 ({data.get('width')}x{data.get('height')}, {data.get('encoding')})",
              f"status={st}")
    st, _h, a1 = http("GET", "/api/v1/icons/A/1")
    st2, _h, b1 = http("GET", "/api/v1/icons/B/1")
    check(json.loads(a1)["bit_rows"] != json.loads(b1)["bit_rows"],
          "同原编号 1 的 A/1 与 B/1 是不同图标 (按展区区分)")
    st3, _h, c1 = http("GET", "/api/v1/icons/C/1")
    check(json.loads(c1)["bit_rows"] == json.loads(a1)["bit_rows"],
          "C/1 与 A/1 像素相同 (跨展区同图)")

    # PNG 输出 (默认 1x 与 scale=8 的 IHDR 尺寸)
    st, hh, png = http("GET", "/api/v1/icons/A/1/png")
    check(st == 200 and png[:8] == b"\x89PNG\r\n\x1a\n"
          and int.from_bytes(png[16:20], "big") == 16
          and int.from_bytes(png[20:24], "big") == 16,
          "PNG 接口返回 16x16 灰度图", f"status={st}")
    st, _h, png8 = http("GET", "/api/v1/icons/A/1/png?scale=8")
    check(int.from_bytes(png8[16:20], "big") == 128
          and int.from_bytes(png8[20:24], "big") == 128,
          "PNG scale=8 显示放大为 128x128 (像素数据不变)")

    # 5) 跨编码去重的报告级证据 + 下载包结构级证据
    icons = {(i["zone_id"], i["orig_no"]): i for i in report["icons"]}
    a3 = icons[("A", 3)]
    b7 = icons[("B", 7)]
    check(a3["source_encoding"] == "raw" and b7["source_encoding"] == "rle",
          "A/3 源编码 raw、B/7 源编码 rle", f"{a3['source_encoding']} vs {b7['source_encoding']}")
    check(a3["body_id"] == b7["body_id"] and b7["reused_body"] is True,
          "跨编码同像素齿轮共用同一 body_id 且标记复用",
          f"body_id {a3['body_id']} vs {b7['body_id']}")
    a1r = icons[("A", 1)]
    c1r = icons[("C", 1)]
    check(a1r["body_id"] == c1r["body_id"] and c1r["source_encoding"] == "rle"
          and a1r["source_encoding"] == "raw",
          "A/1(raw) 与 C/1(rle) 共用 body_id")
    mp = parse_merged_package(dl1)
    check(len(mp.bodies) == 6 and mp.find("A", 3)[0].body_id == mp.find("B", 7)[0].body_id,
          "下载的 TICP 包正文表确为 6 份且齿轮仅一份正文")

    st, _h, raw = http("GET", "/api/v1/zones")
    zones = json.loads(raw)
    check(st == 200 and {z["zone_id"] for z in zones["zones"]} == {"A", "B", "C"},
          "展区列表 A/B/C", str([z["zone_id"] for z in zones["zones"]]))

    st, _h, raw = http("GET", "/api/v1/icons/Z/999")
    check(st == 404 and json.loads(raw)["error"]["code"] == "icon_not_found",
          "不存在的 (展区,编号) 返回 404 并附可用清单", f"status={st}")

    # 6) 逐个损坏样例: 400 + 原因码, 且 last-good 哈希不变
    manifest = json.loads((SAMPLES / "manifest.json").read_text(encoding="utf-8"))
    for item in manifest["corrupt"]:
        p = SAMPLES / item["file"]
        st, _h, raw = merge_files([p])
        try:
            err = json.loads(raw)
            code = err["reasons"][0]["code"]
            msg = err["reasons"][0]["message"]
        except Exception:
            code, msg = f"<non-json {raw[:120]!r}>", ""
        check(st == 400 and code == item["expected_code"],
              f"坏包退回 {item['file']} -> {item['expected_code']}",
              f"status={st} code={code} msg={msg[:100]}")
        st, _h, dl = http("GET", "/api/v1/merged/download")
        check(st == 200 and sha256(dl) == h1,
              f"  坏包后 last-good 不变 ({item['file']})")

    # 7) 完好 + 损坏混合批次: 整次退回, 哈希不变
    st, _h, raw = merge_files([good_paths[0], SAMPLES / "corrupt" / "bad_checksum.bin",
                               good_paths[1]])
    err = json.loads(raw)
    check(st == 400 and err["error"]["code"] == "source_invalid"
          and any(r["code"] == "bad_checksum" for r in err.get("reasons", [])),
          "好包+坏包混合批次整次退回并指出坏源", f"status={st} {raw[:200]!r}")
    st, _h, dl = http("GET", "/api/v1/merged/download")
    check(sha256(dl) == h1, "混合坏批次后 last-good 仍为首次成功包")

    # 8) 全部损坏样例一次性合入: 收集 7 条原因
    corrupt_paths = sorted((SAMPLES / "corrupt").glob("*.bin"))
    st, _h, raw = merge_files(corrupt_paths)
    err = json.loads(raw)
    check(st == 400 and len(err.get("reasons", [])) == len(corrupt_paths) == 7,
          "7 个坏包同批合入返回 7 条逐条原因",
          f"status={st} reasons={len(err.get('reasons', []))}")
    st, _h, dl = http("GET", "/api/v1/merged/download")
    check(sha256(dl) == h1, "多坏包批次后 last-good 不变")

    # 9) 容量超限退回 (capacity=64 远小于实际包)
    st, _h, raw = merge_files(good_paths, capacity=64)
    err = json.loads(raw)
    check(st == 413 and err["error"]["code"] == "capacity_exceeded"
          and err["reasons"][0]["package_bytes"] == pkg_bytes
          and err["reasons"][0]["capacity_bytes"] == 64,
          "超容量合包 413 并说明成包/容量/超出字节", f"status={st} {raw[:240]!r}")
    st, _h, dl = http("GET", "/api/v1/merged/download")
    check(sha256(dl) == h1, "超容量退回后 last-good 不变")

    # 10) 容量恰好等于成包字节 -> 成功 (边界 <=); 同参数重复合包字节确定
    st, _h, raw = merge_files(good_paths, capacity=pkg_bytes)
    edge = json.loads(raw)
    check(st == 200 and edge.get("ok") is True and edge["package"]["bytes"] == pkg_bytes,
          "容量恰好等于包长时合包成功 (边界 <=", f"status={st} {raw[:200]!r}")
    st, _h, raw = merge_files(good_paths)  # 不传 capacity -> 服务端默认 65536, 与首次相同
    again = json.loads(raw)
    check(st == 200 and again.get("package", {}).get("sha256") == pkg_sha,
          "相同输入与容量重复合包产出相同包 (序列化确定性)")
    st, _h, dl = http("GET", "/api/v1/merged/download")
    check(sha256(dl) == h1, "last-good 下载内容与首次成功包 sha 一致")

    # 11) 一键合入内置样例端点
    body, hdrs = multipart({"pattern": "good/*.bin"}, [])
    st, _h, raw = http("POST", "/api/v1/merge-bundled", body, hdrs)
    bund = json.loads(raw)
    check(st == 200 and bund.get("icon_count") == 8 and bund.get("body_count") == 6,
          "merge-bundled 一键合入 good 样例", f"status={st} {raw[:200]!r}")
    body, hdrs = multipart({"pattern": "corrupt/*.bin"}, [])
    st, _h, raw = http("POST", "/api/v1/merge-bundled", body, hdrs)
    check(st == 400 and len(json.loads(raw).get("reasons", [])) == 7,
          "merge-bundled 合损坏目录同样整批退回")

    # 12) 退回之后查询服务仍正常 (last-good 可查)
    st, _h, raw = http("GET", "/api/v1/icons/B/7")
    data = json.loads(raw)
    check(st == 200 and data.get("encoding") in ("raw", "rle")
          and data["bit_rows"] == expected_bit_rows("zone_beta.bin", 7),
          "所有退回演练后 B/7 齿轮仍可逐像素查询")
    st, _h, raw = http("GET", "/api/v1/merged/info")
    info = json.loads(raw)
    check(st == 200 and info.get("committed") is True and info.get("icon_count") == 8,
          "/merged/info 报告 last-good 为 8 图标成功包")
    st, _h, raw = http("GET", "/api/v1/samples")
    sl = json.loads(raw)
    check(st == 200 and len(sl["files"]) == 10 and sl.get("manifest") is not None,
          "/api/v1/samples 列出 3 好 + 7 坏共 10 个样例与 manifest",
          f"files={len(sl.get('files', []))}")

    print(f"\n=== 结果: {_passes} 通过, {len(_failures)} 失败 ===")
    if _failures:
        print("失败项:")
        for f in _failures:
            print(" -", f)
        return 1
    print("端到端自测全部通过。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
