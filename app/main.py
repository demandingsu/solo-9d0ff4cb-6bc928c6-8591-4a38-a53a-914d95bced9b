"""FastAPI 入口: 本地编解码 + 合包 + 查询 + 下载。

启动 (本地验证):
    /tmp/iconvenv/bin/uvicorn app.main:app --host 0.0.0.0 --port 8000
容器:
    docker compose up --build
交互文档: http://127.0.0.1:8000/docs
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

from fastapi import FastAPI, File, Form, Query, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles

from . import __version__
from .codec import bitmap_to_rows, make_png
from .config import settings
from .merger import MergeFailure, merge_source_blobs
from .merged_format import MERGED_MAGIC, MergedFormatError, parse_merged_package
from .schemas import EncodeRequest
from .source_format import (
    SOURCE_MAGIC,
    PackageFormatError,
    SourceIconSpec,
    build_source_package,
    parse_source_package,
)
from .storage import PackageStore

store = PackageStore(settings.data_dir)


class ApiError(Exception):
    def __init__(
        self,
        status_code: int,
        code: str,
        message: str,
        *,
        reasons: list[dict] | None = None,
        extra: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message
        self.reasons = reasons
        self.extra = extra or {}


app = FastAPI(
    title="展区导览图标合包终端服务",
    description=(
        "自定义二进制 (GICP 源包 / TICP 合包, 均含魔数+长度+CRC32+引用) 的本地编解码与合包服务。\n\n"
        "流程: `POST /api/v1/encode` 编出展区源包 -> `POST /api/v1/merge` 上传多个源包合包 "
        "(或 `POST /api/v1/merge-bundled` 直接合入内置完好样例) -> "
        "`GET /api/v1/icons/{zone_id}/{orig_no}` 按展区+原编号逐像素查询 -> "
        "`GET /api/v1/merged/download` 下载上次成功包。\n\n"
        "任一源包魔数/长度/校验/引用有误或成包超容量, 整次合包退回, 上次成功包仍可下载。"
    ),
    version=__version__,
    docs_url="/docs",
    redoc_url="/redoc",
)


@app.exception_handler(ApiError)
async def _api_error_handler(_request, exc: ApiError) -> JSONResponse:
    body: dict[str, Any] = {
        "ok": False,
        "error": {"code": exc.code, "message": exc.message},
    }
    if exc.reasons is not None:
        body["reasons"] = exc.reasons
    body.update(exc.extra)
    return JSONResponse(status_code=exc.status_code, content=body)


@app.exception_handler(MergeFailure)
async def _merge_failure_handler(_request, exc: MergeFailure) -> JSONResponse:
    return JSONResponse(
        status_code=exc.status_code,
        content={
            "ok": False,
            "error": {"code": exc.code, "message": exc.message},
            "reasons": exc.reasons,
            "last_good": _last_good_summary(),
        },
    )


@app.on_event("startup")
def _startup() -> None:
    store.ensure_dir()


# ---------------------------------------------------------------- helpers

def _last_good_summary() -> dict[str, Any] | None:
    fp = store.fingerprint()
    meta = store.current_meta()
    if fp is None:
        return None
    return {
        "available": True,
        "sha256": fp[0],
        "bytes": fp[1],
        "merged_at_utc": (meta or {}).get("merged_at_utc"),
        "download_url": "/api/v1/merged/download",
    }


def _load_current_merged():
    data = store.current_bytes()
    if data is None:
        raise ApiError(
            404,
            "no_merged_package",
            "终端中还没有成功合包: 请先调用 /api/v1/merge (或 /api/v1/merge-bundled)",
        )
    try:
        return parse_merged_package(data)
    except MergedFormatError as exc:
        raise ApiError(500, exc.code, f"上次成功包无法解析: {exc.message}") from exc


def _effective_capacity(request_capacity: int | None) -> int:
    cap = settings.capacity_bytes
    if request_capacity is not None:
        if request_capacity < 1:
            raise ApiError(422, "bad_capacity", f"capacity 必须为正整数, 收到 {request_capacity}")
        # 服务端设定容量是硬上限; 请求值只能更小 (模拟终端本次可用存储)。
        cap = min(cap, request_capacity)
    return cap


def _run_merge(blobs: list[tuple[str, bytes]], capacity: int | None) -> dict[str, Any]:
    cap = _effective_capacity(capacity)
    try:
        result = merge_source_blobs(blobs, cap)
    except MergeFailure:
        raise  # 由全局 handler 统一返回, 且 store 未被触碰
    store.commit(result.package_bytes, result.meta)
    result.report["committed"] = True
    return result.report


# ---------------------------------------------------------------- pages / meta

_INDEX_HTML = """<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>展区图标合包终端服务</title>
<style>
 body{font-family:-apple-system,"Segoe UI","Noto Sans CJK SC",sans-serif;max-width:980px;margin:0 auto;padding:32px 20px;color:#1f2937;line-height:1.65}
 h1{font-size:26px;margin-bottom:4px} .sub{color:#6b7280;margin-top:0}
 code{background:#f3f4f6;padding:2px 6px;border-radius:4px;font-size:13px}
 pre{background:#0f172a;color:#e2e8f0;padding:14px 16px;border-radius:8px;overflow:auto;font-size:13px}
 table{border-collapse:collapse;width:100%;margin:12px 0;font-size:14px}
 th,td{border:1px solid #e5e7eb;padding:8px 10px;text-align:left;vertical-align:top}
 th{background:#f9fafb} .tag{display:inline-block;background:#dbeafe;color:#1e40af;border-radius:4px;padding:0 6px;font-size:12px}
 .ok{color:#047857;font-weight:600} .bad{color:#b91c1c;font-weight:600}
 a{color:#2563eb}
</style></head><body>
<h1>展区导览图标合包终端服务</h1>
<p class="sub">FastAPI · 自定义二进制 GICP/TICP (魔数 + 长度 + CRC32 + 引用) · 单色位图 ≤256×256 · raw/RLE · 像素去重 · 容量闸门 · 坏包整次退回</p>
<p>交互文档: <a href="/docs"><b>/docs (Swagger UI)</b></a> · <a href="/redoc">/redoc</a> · 健康检查 <a href="/healthz">/healthz</a> · 样例清单 <a href="/api/v1/samples">/api/v1/samples</a></p>

<h2>标准流程</h2>
<table>
<tr><th>步骤</th><th>接口</th><th>说明</th></tr>
<tr><td>1 编包</td><td><code>POST /api/v1/encode</code></td><td>提交展区 ID 与字符画图标 (rows), 下载 GICP 源包 <code>.bin</code></td></tr>
<tr><td>2 解码检查</td><td><code>POST /api/v1/inspect</code></td><td>上传源包或合包, 返回结构与逐像素字符画; 坏包给出具体原因</td></tr>
<tr><td>3 合包</td><td><code>POST /api/v1/merge</code></td><td>multipart 上传多个源包; 可选表单 <code>capacity</code> 覆盖本次容量; 成功后发布为 last-good</td></tr>
<tr><td>3′ 一键合样例</td><td><code>POST /api/v1/merge-bundled</code></td><td>直接合入 <code>samples/good/*.bin</code> (含同号图标与跨编码去重场景)</td></tr>
<tr><td>4 查询</td><td><code>GET /api/v1/icons/{zone}/{orig_no}</code></td><td>按展区+原编号返回逐像素 rows; <code>.../png?scale=8</code> 返回 PNG</td></tr>
<tr><td>5 下载</td><td><code>GET /api/v1/merged/download</code></td><td>下载上次成功的 TICP 终端包; <code>/api/v1/merged/info</code> 看合包报告</td></tr>
<tr><td>样例文件</td><td><a href="/samples/good/zone_alpha.bin">good/zone_alpha.bin</a> 等</td><td><code>/samples/good</code> 完好样例; <code>/samples/corrupt</code> 魔数/长度/校验/引用/重复/RLE 损坏样例</td></tr>
</table>

<h2>命令行快速验证</h2>
<pre># 一键合入内置完好样例
curl -sS -X POST http://127.0.0.1:8000/api/v1/merge-bundled

# 查询 A 展区原编号 1 (与 B 展区 1 是不同图标)
curl -sS http://127.0.0.1:8000/api/v1/icons/A/1

# 上传坏包 -> 400 且 reasons 说明原因; 随后 last-good 仍可下载
curl -sS -X POST http://127.0.0.1:8000/api/v1/merge \\
  -F "files=@samples/corrupt/bad_checksum.bin"
curl -sS -o last.bin -w '%{http_code} %{size_download}\\n' \\
  http://127.0.0.1:8000/api/v1/merged/download

# 容量不足 -> 413 capacity_exceeded, 整次退回
curl -sS -X POST http://127.0.0.1:8000/api/v1/merge \\
  -F "capacity=64" \\
  -F "files=@samples/good/zone_alpha.bin" \\
  -F "files=@samples/good/zone_beta.bin" \\
  -F "files=@samples/good/zone_gamma.bin"</pre>
<p class="sub">容器启动: <code>docker compose up --build</code> 后访问 http://127.0.0.1:8000/docs 。自测脚本: <code>python scripts/selftest.py</code>。</p>
</body></html>"""


@app.get("/", response_class=HTMLResponse, include_in_schema=False)
def index() -> HTMLResponse:
    return HTMLResponse(_INDEX_HTML)


@app.get("/healthz", tags=["meta"])
def healthz() -> dict[str, Any]:
    return {"status": "ok", "service": "icon-merge-terminal", "version": __version__}


@app.get("/api/v1/config", tags=["meta"])
def get_config() -> dict[str, Any]:
    return {
        "version": __version__,
        "data_dir": str(settings.data_dir),
        "samples_dir": str(settings.samples_dir),
        "capacity_bytes": settings.capacity_bytes,
        "max_upload_bytes": settings.max_upload_bytes,
        "format": {
            "source_magic": SOURCE_MAGIC.decode("ascii"),
            "merged_magic": MERGED_MAGIC.decode("ascii"),
            "version": 1,
            "max_dimension": 256,
            "encodings": ["raw", "rle"],
            "checksum": "CRC32-IEEE over all bytes except trailing u32",
            "max_concurrent_decoded_bitmaps_during_merge": 2,
        },
        "last_good": _last_good_summary(),
    }


@app.get("/api/v1/samples", tags=["samples"])
def list_samples() -> dict[str, Any]:
    base = Path(settings.samples_dir)
    files: list[dict[str, Any]] = []
    if base.is_dir():
        for p in sorted(base.rglob("*.bin")):
            if not p.is_file():
                continue
            rel = p.relative_to(base).as_posix()
            files.append(
                {
                    "path": rel,
                    "bytes": p.stat().st_size,
                    "download_url": f"/samples/{rel}",
                }
            )
    manifest_path = base / "manifest.json"
    manifest = None
    if manifest_path.is_file():
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            manifest = None
    return {"samples_dir": str(base), "files": files, "manifest": manifest}


# ---------------------------------------------------------------- encode

@app.post(
    "/api/v1/encode",
    tags=["编包"],
    summary="把字符画图标编为展区源包 GICP (.bin 下载)",
    responses={200: {"content": {"application/octet-stream": {}}}},
)
def encode_package(req: EncodeRequest) -> Response:
    specs = [
        SourceIconSpec(
            orig_no=icon.orig_no,
            width=icon.width,
            height=icon.height,
            rows=icon.rows,
            encoding=icon.encoding,
        )
        for icon in req.icons
    ]
    try:
        data = build_source_package(req.zone_id, specs)
    except PackageFormatError as exc:
        raise ApiError(422, exc.code, exc.message) from exc

    filename = f"zone_{req.zone_id}.bin"
    return Response(
        content=data,
        media_type="application/octet-stream",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "X-Package-Magic": SOURCE_MAGIC.decode("ascii"),
            "X-Package-Bytes": str(len(data)),
            "X-Zone-Id": req.zone_id,
            "X-Icon-Count": str(len(req.icons)),
        },
    )


# ---------------------------------------------------------------- inspect / decode

@app.post("/api/v1/inspect", tags=["解码检查"], summary="上传 GICP/TICP 包并逐图标解码为字符画")
async def inspect_package(file: UploadFile = File(..., description="源包或合包 .bin")) -> dict[str, Any]:
    data = await file.read()
    label = file.filename or "upload.bin"
    if len(data) > settings.max_upload_bytes:
        raise ApiError(413, "upload_too_large", f"上传文件超过 {settings.max_upload_bytes} 字节")

    if data[:4] == SOURCE_MAGIC:
        try:
            pkg = parse_source_package(data, label=label)
        except PackageFormatError as exc:
            raise ApiError(400, exc.code, exc.message, extra={"source": label}) from exc
        return {
            "kind": "source",
            "magic": SOURCE_MAGIC.decode("ascii"),
            "source": label,
            "zone_id": pkg.zone_id,
            "icon_count": len(pkg.icons),
            "sha256": pkg.sha256,
            "bytes": len(pkg.raw),
            "icons": [
                {
                    "orig_no": ic.orig_no,
                    "width": ic.width,
                    "height": ic.height,
                    "encoding": ic.encoding,
                    "body_bytes": len(ic.body),
                    "rows": bitmap_to_rows(
                        _decode_or_raise(ic.body, ic.encoding, ic.width, ic.height),
                    ),
                }
                for ic in pkg.icons
            ],
        }

    if data[:4] == MERGED_MAGIC:
        try:
            mp = parse_merged_package(data)
        except MergedFormatError as exc:
            raise ApiError(400, exc.code, exc.message, extra={"source": label}) from exc
        icons_out = []
        for z in mp.zone_order:
            for ref in mp.zones[z]:
                body = mp.bodies[ref.body_id]
                bm = _decode_or_raise(body.payload, body.encoding, body.width, body.height)
                icons_out.append(
                    {
                        "zone_id": z,
                        "orig_no": ref.orig_no,
                        "width": ref.width,
                        "height": ref.height,
                        "encoding": body.encoding,
                        "body_id": ref.body_id,
                        "rows": bitmap_to_rows(bm),
                    }
                )
        return {
            "kind": "merged",
            "magic": MERGED_MAGIC.decode("ascii"),
            "source": label,
            "capacity_limit_bytes": mp.capacity_limit,
            "zone_count": len(mp.zone_order),
            "icon_count": len(mp.refs),
            "body_count": len(mp.bodies),
            "icons": icons_out,
        }

    raise ApiError(
        400,
        "bad_magic",
        f"无法识别的包魔数: 前4字节 {data[:4]!r} (hex {data[:4].hex()}); "
        f"期望 GICP 或 TICP",
        extra={"source": label},
    )


def _decode_or_raise(body: bytes, encoding: str, w: int, h: int):
    from .codec import decode_body

    try:
        return decode_body(body, encoding, w, h)
    except Exception as exc:  # CodecError
        raise ApiError(400, "bad_codec", f"正文解码失败 {w}x{h} {encoding}: {exc}") from exc


# ---------------------------------------------------------------- merge

@app.post(
    "/api/v1/merge",
    tags=["合包"],
    summary="上传多个展区源包执行合包 (坏包/超容量整次退回)",
)
async def merge_packages(
    files: list[UploadFile] = File(..., description="一个或多个 GICP 展区源包"),
    capacity: int | None = Form(
        default=None,
        description="本次合包容量上限(字节); 缺省用服务端 MERGE_CAPACITY_BYTES; "
        "传入值只会取与服务端上限的较小值",
    ),
) -> dict[str, Any]:
    blobs: list[tuple[str, bytes]] = []
    for i, f in enumerate(files):
        data = await f.read()
        if len(data) > settings.max_upload_bytes:
            raise ApiError(
                413,
                "upload_too_large",
                f"文件 {f.filename or i} 为 {len(data)} 字节, 超过上传上限",
            )
        blobs.append((f.filename or f"upload-{i}.bin", data))
    return _run_merge(blobs, capacity)


@app.post(
    "/api/v1/merge-bundled",
    tags=["合包"],
    summary="合入服务端内置样例 (默认 samples/good/*.bin), 便于 /docs 一键演示",
)
def merge_bundled(
    capacity: int | None = Form(default=None, description="可选本次容量上限(字节)"),
    pattern: str = Form(default="good/*.bin", description="相对 samples 目录的 glob"),
) -> dict[str, Any]:
    base = Path(settings.samples_dir).resolve()
    try:
        matched = sorted(base.glob(pattern))
    except (ValueError, OSError) as exc:
        raise ApiError(422, "bad_pattern", f"样例 glob 非法: {pattern!r} ({exc})") from exc

    paths: list[Path] = []
    for p in matched:
        try:
            resolved = p.resolve()
        except OSError:
            continue
        # 只接受解析后仍位于 samples 目录内的常规文件 (防 glob 越界)。
        if resolved.is_file() and (resolved == base or base in resolved.parents):
            paths.append(resolved)
    if not paths:
        raise ApiError(
            404,
            "no_samples",
            f"在 {base} 下没有匹配 {pattern!r} 的 .bin 样例",
        )
    blobs = [(p.name, p.read_bytes()) for p in paths]
    return _run_merge(blobs, capacity)


# ---------------------------------------------------------------- last-good download / info

@app.get("/api/v1/merged/info", tags=["下载"], summary="查看上次成功合包的报告")
def merged_info() -> dict[str, Any]:
    meta = store.current_meta()
    if meta is None:
        raise ApiError(404, "no_merged_package", "尚无成功合包记录")
    return meta


@app.get(
    "/api/v1/merged/download",
    tags=["下载"],
    summary="下载上次成功的 TICP 终端合包",
    responses={200: {"content": {"application/octet-stream": {}}}},
)
def merged_download() -> Response:
    data = store.current_bytes()
    if data is None:
        raise ApiError(404, "no_merged_package", "尚无成功合包可下载, 请先合包")
    import hashlib

    sha = hashlib.sha256(data).hexdigest()
    return Response(
        content=data,
        media_type="application/octet-stream",
        headers={
            "Content-Disposition": 'attachment; filename="terminal-icons.bin"',
            "X-Package-Magic": MERGED_MAGIC.decode("ascii"),
            "X-Package-Bytes": str(len(data)),
            "X-Package-Sha256": sha,
        },
    )


@app.get("/api/v1/zones", tags=["查询图标"], summary="列出当前合包中的展区与图标编号")
def list_zones() -> dict[str, Any]:
    mp = _load_current_merged()
    return {
        "package_sha256": hashlib.sha256(mp.raw).hexdigest(),
        "zone_count": len(mp.zone_order),
        "icon_count": len(mp.refs),
        "body_count": len(mp.bodies),
        "zones": [
            {
                "zone_id": z,
                "icons": [
                    {"orig_no": r.orig_no, "width": r.width, "height": r.height, "body_id": r.body_id}
                    for r in mp.zones[z]
                ],
            }
            for z in mp.zone_order
        ],
    }


@app.get(
    "/api/v1/icons/{zone_id}/{orig_no}",
    tags=["查询图标"],
    summary="按展区+原编号逐像素查询图标 (JSON 字符画)",
)
def get_icon(zone_id: str, orig_no: int) -> dict[str, Any]:
    mp = _load_current_merged()
    found = mp.find(zone_id, orig_no)
    if found is None:
        available = mp.available_keys()
        raise ApiError(
            404,
            "icon_not_found",
            f"当前合包中找不到展区 {zone_id!r} 原编号 {orig_no}; "
            f"共 {len(available)} 个可查图标",
            extra={"available": available[:200]},
        )
    ref, body = found
    bm = _decode_or_raise(body.payload, body.encoding, body.width, body.height)
    return {
        "zone_id": zone_id,
        "orig_no": orig_no,
        "width": bm.width,
        "height": bm.height,
        "encoding": body.encoding,
        "body_id": ref.body_id,
        "deduped_body": True,
        "rows": bitmap_to_rows(bm, ink="#", bg="."),
        "bit_rows": bitmap_to_rows(bm, ink="1", bg="0"),
        "png_url": f"/api/v1/icons/{zone_id}/{orig_no}/png?scale=8",
    }


@app.get(
    "/api/v1/icons/{zone_id}/{orig_no}/png",
    tags=["查询图标"],
    summary="按展区+原编号查询图标并返回 PNG (可 scale 放大显示)",
    responses={200: {"content": {"image/png": {}}}},
)
def get_icon_png(
    zone_id: str,
    orig_no: int,
    scale: int = Query(default=1, ge=1, le=16, description="显示放大倍数, 不改变像素数据"),
) -> Response:
    mp = _load_current_merged()
    found = mp.find(zone_id, orig_no)
    if found is None:
        raise ApiError(404, "icon_not_found", f"找不到 {zone_id}/{orig_no}")
    ref, body = found
    bm = _decode_or_raise(body.payload, body.encoding, body.width, body.height)
    png = make_png(bm, scale=scale)
    return Response(
        content=png,
        media_type="image/png",
        headers={
            "Cache-Control": "no-store",
            "X-Icon-Width": str(bm.width),
            "X-Icon-Height": str(bm.height),
            "X-Orig-No": str(orig_no),
            "X-Zone-Id": zone_id,
        },
    )


# ---------------------------------------------------------------- static samples

if settings.samples_dir.is_dir():
    app.mount(
        "/samples",
        StaticFiles(directory=str(settings.samples_dir)),
        name="samples",
    )
