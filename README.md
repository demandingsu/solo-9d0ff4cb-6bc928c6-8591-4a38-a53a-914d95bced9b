# 展区导览图标合包终端服务

把各展区的导览图标源包合进同一台存储受限的终端：FastAPI 提供本地**编包 / 解码检查 / 合包 / 按展区+原编号查询 / 下载**服务；自定义带**魔数、长度、CRC32 校验和索引引用**的二进制格式；单色位图宽高均 ≤ 256，正文支持**原始字节 (raw)** 与**游程编码 (RLE)**；合包按 `(宽, 高, 像素)` 去重（即使源编码不同也只存一份正文）；合包过程**任意时刻最多暂存 2 幅已解码位图**；成包字节数受**设定容量**约束；任一源包魔数/长度/校验/引用有误或成包超容量，都**说明原因并整次退回**，**上次成功的包始终可下载**。

- 技术栈：Python 3.11 + FastAPI 0.115 + Uvicorn + python-multipart；位图/PNG/CRC 全部只用标准库实现。
- 启动方式：`docker compose up --build`（或本地 venv + uvicorn）。
- 交互文档：<http://127.0.0.1:8000/docs>（Swagger UI，可直接 Try it out 完成全部动作）。

---

## 1. 需求逐条对照

| 需求 | 实现位置 | 验证 |
|---|---|---|
| FastAPI 本地编解码及合包服务 | `app/main.py`、`app/codec.py`、`app/source_format.py` | `/docs` 12 个业务/元数据路径，HTTP 自测 58 项 |
| 自定义二进制：魔数 + 长度 + 校验 | GICP 源包 / TICP 合包，均含 4 字节魔数、`total_length`、末尾 CRC32-IEEE | 7 类变异样例分别命中 `bad_magic/bad_length/bad_checksum/...` |
| 单色位图宽高各不超过 256 | `codec.Bitmap` 与两个格式解析器统一强制 `1..=256` | 往返测试覆盖 1×1、256×256；越界返回 `bad_dimensions`/422 |
| 原始字节或游程编码 | `codec.encode_raw/decode_raw`（MSB 打包、行填充位校验）、`encode_rle/decode_rle`（`<H count><B value>`，65535 拆条） | 5 种图案 × 8 种尺寸 × 2 编码往返一致；256×256 全 1 拆成 `(65535,1)+(1,1)` |
| 合包后按展区和原编号查图标、逐像素还原 | `GET /api/v1/icons/{zone}/{orig_no}` 返回 `bit_rows`（0/1）与 `rows`（#/.）；`.../png` 返回标准 PNG | 8 个图标查询像素与源包逐一相等；PNG IHDR 尺寸正确；联系表目视核对 |
| 尺寸和像素相同只存一份正文，即使原编码不同 | `merger.merge_source_blobs` 以 `(w,h,sha256(像素))` 为去重键，命中后再逐像素比对；TICP 用 `body_id` 共享正文 | 8 个图标引用 → 6 份正文；A#3(raw)=B#7(rle) 共用 body；A#1(raw)=C#1(rle) 共用 body |
| 合包时最多同时暂存两幅已解码位图 | `merger.StagingPool(max_slots=2)`，槽位超限直接抛错；`incoming` + 去重比对用 `probe` 恰好 2 槽 | 报告 `staging.peak_decoded_bitmaps=2`、`stage_calls=10`；单测验证第三幅被拒 |
| 成包字节数在设定容量内 | `config.Settings.capacity_bytes`（env `MERGE_CAPACITY_BYTES`，Compose 设 65536）；序列化后容量闸门，超了抛 413 | `capacity=64` 合 484 字节包 → 413 并报超出 420；`capacity=包长` 边界成功 |
| 源包魔数/长度/校验/引用有误 → 说明原因并退回整次合包 | `parse_source_package` 按固定顺序归因；`merge_source_blobs` 先校验全部源包并收集 `reasons`，失败不提交 | 7 个损坏样例逐个/混合/整目录三批测试均 400 且原因码正确 |
| 成包超容量 → 退回；上次成功包仍可下载 | 构建在内存完成，`PackageStore.commit` 仅在成功后临时文件+`os.replace` 原子发布 | 每次失败后 `GET /merged/download` 的 sha256 均等于首次成功包 `23391fda…8882b` |
| Docker Compose 启动 | `Dockerfile` + `docker-compose.yml`（端口 8000、容量 env、`./data` 持久化、`./samples` 只读挂载、健康检查） | YAML 解析通过；本沙箱无容器运行时未实际构建（见 §9 余项） |
| 从 /docs 编包、合包、查询、下载 | `/api/v1/encode`、`/api/v1/merge`（及一键 `merge-bundled`）、`/api/v1/icons/...`、`/api/v1/merged/download` | Swagger 页面 200；全部动作有 HTTP 自测 |
| 附完好及损坏样例 | `samples/good/*.bin`（3 个展区包）、`samples/corrupt/*.bin`（7 个变异包）、`samples/manifest.json`；`scripts/make_samples.py` 可重新生成并自检 | 生成器内置预期错误码自检全部 PASS；`/api/v1/samples` 列出 10 个文件 |
| 收尾核对、自测同号/跨编码去重/坏包退回、写清结果与余项 | `tests/test_core.py`、`scripts/selftest.py`、本文件 | 核心 10/10、pytest 10 passed、HTTP 58/58（见 §8） |

---

## 2. 目录结构

```
/workspace
├── Dockerfile                  # python:3.11-slim, 装 requirements, 跑 uvicorn, 带 HEALTHCHECK
├── docker-compose.yml          # 单服务 icon-merge-terminal:8000, 容量/数据/样例挂载
├── requirements.txt            # fastapi / uvicorn[standard] / python-multipart（已实测版本）
├── .dockerignore / .gitignore
├── README.md                   # 本文件：实现内容 + 实测结果 + 余项
├── app/
│   ├── config.py               # 环境变量配置：容量 64KiB、DATA_DIR、SAMPLES_DIR、上传上限
│   ├── codec.py                # 单色 Bitmap；raw/RLE 编解码；字符画互转；纯标准库 PNG
│   ├── source_format.py        # GICP 源包：结构、打包、严格解析与四类错误归因
│   ├── merged_format.py        # TICP 合包：展区目录 + 图标引用 + 去重正文表 + 解析
│   ├── merger.py               # 合包编排：全量校验、StagingPool(≤2)、像素去重、容量闸门
│   ├── storage.py              # last-good 原子落盘（tmp+fsync+os.replace）
│   ├── schemas.py              # /docs 编包请求模型（含示例）
│   └── main.py                 # FastAPI 路由、统一错误体、中文引导页、静态样例挂载
├── scripts/
│   ├── make_samples.py         # 生成 3 好包 + 7 损坏包 + manifest，并自检错误码
│   └── selftest.py             # 对运行中服务的 58 项 HTTP 端到端自测（仅标准库）
├── tests/
│   └── test_core.py            # 10 项库级自测（可直接运行，也兼容 pytest）
├── samples/
│   ├── manifest.json           # 样例清单：场景说明与损坏样例预期错误码
│   ├── good/                   # zone_alpha.bin(259B) zone_beta.bin(492B) zone_gamma.bin(256B)
│   └── corrupt/                # bad_magic/length/truncated/checksum/reference/duplicate_orig/rle
└── data/
    ├── .gitkeep
    └── merged/                 # 运行期 last-good：latest.bin + latest.meta.json（gitignore）
```

---

## 3. 快速启动

### 3.1 Docker Compose（交付的标准方式）

```bash
cd /workspace
docker compose up --build          # 构建并后台启动；首次构建需联网拉基础镜像与 pip 依赖
# 浏览器打开 http://127.0.0.1:8000/docs
```

- 端口：宿主机 `8000 → 容器 8000`。
- 容量：`MERGE_CAPACITY_BYTES=65536`（64 KiB，可在 compose 环境变量改）。
- 持久化：`./data:/data`，上次成功包写到 `data/merged/latest.bin`，容器重建不丢。
- 样例：`./samples:/app/samples:ro`，也可直接访问 <http://127.0.0.1:8000/samples/good/zone_alpha.bin> 下载。
- 健康检查：`GET /healthz`（Dockerfile 与 compose 均配置）。

停止：`docker compose down`；查看日志：`docker compose logs -f`。

### 3.2 本地直接运行（本环境实际采用的验证方式）

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/python scripts/make_samples.py        # 生成/校验样例（仓库已附带，可跳过）
PYTHONPATH=/workspace .venv/bin/python -m uvicorn app.main:app --host 127.0.0.1 --port 8000
```

> 本交付沙箱的 Debian Python 3.11 缺少 `ensurepip`/`pip`，实测时改用
> `python3 -m venv --without-pip /tmp/iconvenv` + 官方 `get-pip.py` 引导，
> 再安装同一 `requirements.txt`（版本均已锁定并验证）。

### 3.3 自测

```bash
# 库级（不依赖服务器）
/tmp/iconvenv/bin/python tests/test_core.py     # 或: /tmp/iconvenv/bin/python -m pytest tests/ -q

# HTTP 端到端（先启动服务）
/tmp/iconvenv/bin/python scripts/selftest.py
# 自定义地址: BASE_URL=http://127.0.0.1:8000 python scripts/selftest.py
```

---

## 4. 从 /docs 完成四个动作

Swagger 中分组为 `编包`、`解码检查`、`合包`、`查询图标`、`下载`、`samples`、`meta`。

1. **编包**：`POST /api/v1/encode`，请求体填展区 `zone_id` 与图标数组（`orig_no/width/height/encoding/rows`，`rows` 用 `#`/`.` 字符画，行数=高、行长=宽），Execute 后直接下载 `zone_<zone>.bin`（GICP）。Schema 自带 8×8 示例可一键填入。
2. **合包**：`POST /api/v1/merge`，在 `files` 选择多个 `samples/good/*.bin`（可多选），可选填表单 `capacity`；Execute 返回合包报告（图标数、正文数、去重数、暂存峰值、字节数与 sha256），并把结果发布为 last-good。不想手动选文件可调用 `POST /api/v1/merge-bundled`（默认合入 `good/*.bin`）。
3. **查询**：`GET /api/v1/icons/A/1` 返回逐像素 `bit_rows`/`rows` 与 PNG 地址；`GET /api/v1/icons/A/1/png?scale=8` 直接在浏览器/Swagger 中看图。同编号跨展区用不同 `zone_id` 区分（`A/1` 小屋、`B/1` 人像、`C/1` 小屋）。
4. **下载**：`GET /api/v1/merged/download` 下载 `terminal-icons.bin`（TICP）；`GET /api/v1/merged/info` 查看完整合包报告。

命令行等价流程：

```bash
# 一键合入内置完好样例
curl -sS -X POST http://127.0.0.1:8000/api/v1/merge-bundled

# 同号查询
curl -sS http://127.0.0.1:8000/api/v1/icons/A/1
curl -sS http://127.0.0.1:8000/api/v1/icons/B/1

# 坏包退回（返回 400 + reasons；随后 last-good 仍可下载）
curl -sS -X POST http://127.0.0.1:8000/api/v1/merge \
  -F "files=@samples/corrupt/bad_checksum.bin"
curl -sS -o last.bin -w '%{http_code} %{size_download}\n' \
  http://127.0.0.1:8000/api/v1/merged/download

# 超容量退回（413）
curl -sS -X POST http://127.0.0.1:8000/api/v1/merge \
  -F "capacity=64" \
  -F "files=@samples/good/zone_alpha.bin" \
  -F "files=@samples/good/zone_beta.bin" \
  -F "files=@samples/good/zone_gamma.bin"
```

---

## 5. 二进制格式规范

所有整数小端、结构无填充；CRC 均为 **CRC32-IEEE**（`zlib.crc32`），存于包末 4 字节，覆盖其之前全部字节。

### 5.1 展区源包 GICP（`app/source_format.py`）

```
偏移  长度  字段
0     4    magic = ASCII "GICP" (47 49 43 50)
4     1    version = 1
5     1    flags（保留 0）
6     4    total_length：整包字节数（含末尾 CRC）
10    1    zone_len：展区 ID 的 UTF-8 字节数（API 限 ASCII 1..32，格式支持 UTF-8 ≤64）
11    2    icon_count（1..4096）
13    2    index_offset = 15 + zone_len
15    z    zone_id（UTF-8）
...   16n  索引表，每条 16 字节 <HHHBBII>：
            orig_no u16 | width u16 | height u16（均 1..256）|
            encoding u8（0=raw,1=RLE）| reserved u8 |
            data_len u32 | data_offset u32（相对包首）
...   —    正文区：各图标编码正文，区间由索引引用，互不重叠且落在 [索引表末, CRC 前)
末4   4    CRC32
```

校验/归因顺序（先发生的错误即该包原因）：

1. 长度不足最小包头+CRC → `bad_length`；
2. 魔数不符 → `bad_magic`（返回期望/实际 hex）；
3. 版本不符 → `bad_version`；
4. `total_length != 实际字节数` → `bad_length`（截断/追加/长度字段篡改）；
5. CRC 不符 → `bad_checksum`（返回存储值/计算值）；
6. 展区 ID、计数、`index_offset` 自洽性 → `bad_zone`/`bad_count`/`bad_reference`；
7. 每条引用：宽高范围、编码标记、`data_len>0`、`[offset,offset+len)` 不越界、正文区间不重叠 → `bad_dimensions`/`bad_encoding`/`bad_reference`；
8. 同展区 `orig_no` 重复 → `duplicate_orig_no`；
9. 逐正文严格解码（raw 定长且行填充位为 0；RLE 记录完整、游程值合法、解码像素数恰为 w×h）→ `bad_codec`。

### 5.2 终端合包 TICP（`app/merged_format.py`）

```
偏移  长度  字段
0     4    magic = "TICP"
4     1    version = 1
5     1    flags = 0
6     4    total_length（含 CRC）
10    4    capacity_limit：本次合包设定容量（字节，写入包头便于终端核验）
14    2    zone_count
16    4    icon_count：目录引用总数
20    4    body_count：去重后正文份数
24    4    directory_offset（=32）
28    4    body_table_offset
32    —    展区目录：每展区 <B zone_len><zone_id><H icon_count>，
            每条图标引用 12 字节 <HHHIBB>：
            orig_no H | width H | height H | body_id I | encoding B | reserved B
...   14b×body_count  正文索引表 <HHBBII>：
            width H | height H | encoding B | reserved B | data_len I | data_offset I
...   —    正文数据区：每份去重位图恰好一份规范编码正文（auto 选 raw/RLE 较短者）
末4   4    CRC32
```

查询键 `(zone_id, orig_no)` → 图标引用 → `body_id` → 唯一正文 → 解码还原。解析 TICP 时同样做魔数/长度/CRC/引用/尺寸一致性/重复键校验。

### 5.3 编码细节

- **raw**：每行 MSB-first 打包为 `ceil(width/8)` 字节，行末填充位必须为 0；总长 `ceil(w/8)*h`。
- **RLE**：行优先扫描的同值游程，每条记录 `<u16 count><u8 value>`，`count∈[1,65535]`、`value∈{0,1}`；更长游程拆条（256×256 全同色唯一边界：65535+1）。
- **PNG**：`codec.make_png` 用标准库 `zlib/struct` 生成 8 位灰度 PNG（前景 255/背景 0），支持 `scale` 整数放大仅用于显示。

---

## 6. 关键机制说明

### 6.1 先全量校验、再合包；错误一次性列明、整次退回

`POST /api/v1/merge` 读取全部上传字节后，`merge_source_blobs` 对每个源包调用 `parse_source_package`；所有不合格包收集为 `reasons:[{source, code, message}]`，只要有一个失败就抛 `MergeFailure(source_invalid, 400)`，**此时尚未序列化新包、更未触碰存储**。HTTP 层统一返回 `{ok:false, error:{code,message}, reasons:[...], last_good:{...}}`。合包期还可能出现 `duplicate_identity`（同一 `(展区,原编号)` 跨源包冲突）；容量失败为 `capacity_exceeded`（HTTP 413，reasons 内含 `package_bytes/capacity_bytes/excess_bytes`）。

### 6.2 像素级去重，与原编码无关

去重键是 `(width, height, sha256(未压缩像素字节))`。摘要命中后并不直接复用，而是把候选规范正文再解码成一幅 `probe` 位图与当前 `incoming` **逐字节比较**（防御哈希碰撞）；相同才复用 `body_id`，不同则另建正文。新正文用 `auto` 选较短编码写入 TICP 正文表。报告 `icons[].reused_body/dedup_match/source_encoding/canonical_encoding/body_id` 保留完整血缘。

### 6.3 最多两幅已解码位图同时暂存

`StagingPool` 只有两个槽位：处理每个图标时暂存 `incoming`；仅在去重比对时额外暂存 `probe`（峰值恰为 2），`with` 块结束立即释放。槽位计数是硬约束——试图暂存第三幅会抛 `StagingLimitError`。报告回传 `peak_decoded_bitmaps` 与 `stage_calls`（样例批次为峰值 2、10 次暂存调用 = 8 图标 + 2 次比对探测）。源包校验阶段的逐正文解码是"解码-校验-丢弃"的顺序过程，并发峰值为 1；查询/inspect 每次只解码一幅。

### 6.4 容量闸门

有效容量 `effective = min(服务端 MERGE_CAPACITY_BYTES, 请求表单 capacity)`——服务端配置是硬上限，请求值只能更小（模拟本次可用存储）。TICP 完整序列化后才判断 `len(package) <= capacity`；失败即退回。样例合包实测 **484 字节**，默认容量 65536。

### 6.5 last-good 原子发布

`PackageStore.commit` 把包体写到 `data/merged/.latest.bin.tmp`，`flush+fsync` 后 `os.replace` 原子替换 `latest.bin`，元数据同样原子替换并 fsync 目录。读路径永远只看到完整的旧包或完整的新包；进程重启后从 `latest.bin` 恢复。任何失败路径都不调用 commit，因此下载与查询始终指向最近一次成功合包。

---

## 7. 随附样例（`samples/`）

| 文件 | 展区 | 图标（原编号 / 尺寸 / 源编码 / 内容） | 场景 |
|---|---|---|---|
| `good/zone_alpha.bin` (259B) | A | 1 / 16×16 / raw / 小屋；2 / 12×12 / rle / 星形；3 / 24×24 / raw / 齿轮 | 同号、跨编码去重 |
| `good/zone_beta.bin` (492B) | B | 1 / 16×16 / rle / 人像；7 / 24×24 / **rle / 齿轮**；42 / 32×16 / raw / 箭头 | A#1 同号不同图；与 A#3 同像素跨编码 |
| `good/zone_gamma.bin` (256B) | C | 1 / 16×16 / **rle / 小屋**；99 / 16×16 / rle / 旗帜 | 与 A#1 同像素跨编码 |
| `corrupt/bad_magic.bin` | — | 魔数改 `XXXX` 并重算 CRC | `bad_magic` |
| `corrupt/bad_length.bin` | — | `total_length` 改成实际+16 并重算 CRC | `bad_length` |
| `corrupt/bad_truncated.bin` | — | 截断末尾 7 字节 | `bad_length` |
| `corrupt/bad_checksum.bin` | — | 翻转首个正文字节，不更新 CRC | `bad_checksum` |
| `corrupt/bad_reference.bin` | — | 首图标 `data_offset` 改为 `0xFFFFFFF0` 并重算 CRC | `bad_reference` |
| `corrupt/bad_duplicate_orig.bin` | D | 两图标原编号均为 5（CRC/结构合法） | `duplicate_orig_no` |
| `corrupt/bad_rle.bin` | E | 8×1 的 RLE 只声明 5 个像素 | `bad_codec` |

`manifest.json` 是机器可读清单；`make_samples.py` 每次生成后会用正式解析器对每个损坏样例断言预期错误码。

---

## 8. 实测结果（2026-12-08，Python 3.11.2 / FastAPI 0.115.6）

> 说明：本交付沙箱**没有 Docker 二进制、没有容器 socket、当前用户无 root/sudo**，因此未能在此实际执行 `docker compose up`；改为用同一 Python 3.11 与 `requirements.txt` 锁定版本在独立 venv 中以 Uvicorn 启动真实服务并完成全部 HTTP 自测。Compose/YAML 已用解析器校验，Dockerfile 步骤与本地验证一致。容器路径请在有 Docker 的环境按 §3.1 复跑（见 §9 余项）。

### 8.1 样例生成与错误码自检

`python scripts/make_samples.py` 成功生成 3 好包 + 7 坏包 + manifest，关键输出：

```
good zone_alpha.bin: zone=A icons=3 codes=['raw', 'rle', 'raw']
good zone_beta.bin:  zone=B icons=3 codes=['rle', 'rle', 'raw']
good zone_gamma.bin: zone=C icons=2 codes=['rle', 'rle']
check bad_magic.bin:             code=bad_magic            expected=bad_magic            PASS
check bad_length.bin:            code=bad_length           expected=bad_length           PASS
check bad_truncated.bin:         code=bad_length           expected=bad_length           PASS
check bad_checksum.bin:          code=bad_checksum         expected=bad_checksum         PASS
check bad_reference.bin:         code=bad_reference         expected=bad_reference        PASS
check bad_duplicate_orig.bin:    code=duplicate_orig_no    expected=duplicate_orig_no    PASS
check bad_rle.bin:               code=bad_codec            expected=bad_codec           PASS
All samples generated and validated.
```

### 8.2 库级自测

`python tests/test_core.py` → **10/10 通过**；`pytest tests/ -q` → **10 passed**。覆盖：raw/RLE 五种图案×八种尺寸（含 256×256）往返逐像素一致、RLE 65535 拆条、raw 填充位拒绝、样例同号/跨编码像素关系、7 坏包错误码、8→6 去重与峰值 2、暂存池第三槽拒绝、容量边界与 413、坏包原因收集（单/双）、`PackageStore` 回滚与"重启"恢复。

### 8.3 HTTP 端到端自测（真实 Uvicorn + 真实 multipart）

`python scripts/selftest.py` → **`=== 结果: 58 通过, 0 失败 ===`**。任务点名的三项均有显式断言：

- **同号图标**：`A/1`、`B/1`、`C/1` 三个查询的 `bit_rows` 与各自源包解码像素完全一致；`A/1 ≠ B/1`（同编号不同图），`C/1 == A/1`。
- **跨编码去重**：报告中 `(A,3)` 源编码 `raw`、`(B,7)` 源编码 `rle`，二者 `body_id` 相同且 `reused_body=true`；`(A,1)` raw 与 `(C,1)` rle 同 body；下载的 TICP 经独立解析确认 `body_count=6`、齿轮仅一份正文。
- **坏包退回**：7 个损坏样例**逐个**上传均返回 400 且 `reasons[0].code` 等于预期；"好包+坏包"混合批次、7 坏包同批（返回 7 条原因）、`capacity=64` 超容量（413，`package_bytes=484 > capacity_bytes=64`，超出 420）全部退回；**每一次失败后** `GET /api/v1/merged/download` 的 sha256 都等于首次成功包。

### 8.4 合包关键数字与接口原文

```
合入 good/*.bin（A/B/C 共 8 个图标引用）:
  icon_count=8  body_count=6  reused_icon_references=2  bodies_saved=2
  staging.peak_decoded_bitmaps=2  stage_calls=10
  TICP package bytes=484  capacity_limit=65536  remaining=65052
  sha256=23391fda933d7e00637fced04a9eeddc67029b04c4660792c90948028c08882b
```

坏包响应（节选）：

```json
{"ok": false,
 "error": {"code": "source_invalid",
           "message": "1 个源包未通过魔数/长度/校验/引用检查, 整次合包退回, 上次成功的包保持可下载"},
 "reasons": [{"source": "bad_checksum.bin", "code": "bad_checksum",
              "message": "[bad_checksum.bin] CRC32 校验失败: 尾部存储=d156225e, 按正文计算=d4113aee; ..."}],
 "last_good": {"available": true, "sha256": "23391fda…8882b", "bytes": 484,
               "download_url": "/api/v1/merged/download"}}
```

超容量响应：`HTTP 413`，`error.code=capacity_exceeded`，reason 含 `package_bytes=484, capacity_bytes=64, excess_bytes=420`。

### 8.5 像素还原目视核对

把服务返回的 8 个图标 PNG 拼成联系表（`/tmp/iconpng/contact.png`，由同一套 PNG 编码器生成）目视确认：A#1 小屋、A#2 星形、A#3 齿轮、B#1 人像、B#7 齿轮（与 A#3 同形）、B#42 右箭头、C#1 小屋（与 A#1 同形）、C#99 旗帜，形状均正确。导出的单图 PNG 头为 `89 50 4E 47`，IHDR 尺寸与宽高一致（如 A/1 `128×128` at scale=8、B/42 `256×128`）；`A_3.png` 与 `B_7.png` 字节数同为 332、`A_1.png` 与 `C_1.png` 同为 179，从产物层面印证去重。

### 8.6 文档与接口可达性

- `GET /docs` → 200 且页面含 Swagger；`GET /openapi.json` 生成成功，12 条路径全部注册，`/api/v1/merge` 的 multipart schema 含 `files: array<binary>` 与可选 `capacity: integer`。
- `GET /` 中文引导页、`/healthz`、`/api/v1/config`、`/api/v1/samples`（10 个文件 + manifest）均实测 200。
- `python -m compileall app scripts tests` 全部通过；`pip install -r requirements.txt` 在 Python 3.11 环境解析/安装无误。

---

## 9. 余项与已知限制

1. **Docker Compose 未在本沙箱实跑**：环境无 `docker`/`docker-compose`/容器 socket，且当前用户非 root、无 sudo。已完成：`docker-compose.yml` 通过 YAML 解析与字段核对；`Dockerfile` 基于 `python:3.11-slim`，其 `pip install -r requirements.txt` 与本地实测的依赖版本完全一致；服务以同一应用代码在 Uvicorn 上完成全部 58 项 HTTP 自测。在有 Docker 的机器上执行 `docker compose up --build` 即可复现，建议随后跑 `python scripts/selftest.py`（指向映射后的 8000 端口）。
2. **Swagger UI 静态资源走 FastAPI 默认 CDN**（`cdn.jsdelivr.net`）；在完全离线的浏览器中打开 `/docs` 可能只显示空白文档壳，API 本身与 `/redoc`/curl 不受影响。如需纯离线，可把 `swagger-ui-dist` 静态文件挂到本地并自定义 `docs_url`。
3. **无鉴权/多租户**：定位为本地终端服务，默认监听 `127.0.0.1`（Compose 映射到 `0.0.0.0:8000` 以便宿主访问）；若部署到共享网络，应加反向代理鉴权或网络隔离。
4. **只保留一份 last-good**：原子替换保证回滚语义，但不保留历史成功包；如需版本历史可在 `storage.py` 增加带时间戳的归档。
5. **容量覆盖是单次表单参数**，且与服务端 env 取最小值；终端侧的"设定容量"以 `MERGE_CAPACITY_BYTES` 为准，TICP 包头记录实际使用的 `capacity_limit`。
6. **样例图标为内置像素画**（字符画/参数化绘制）；编包接口接受任意符合字符集的 1..256 位图，也可在后续扩展 base64 打包像素等输入方式。
7. 自测脚本使用标准库手写 multipart，未依赖 requests；`tests/test_core.py` 同时可被 pytest 收集，但仓库未配置 CI/格式化工具。

---

## 10. 一键复现实验

```bash
cd /workspace
# 方式 A：Docker（在有 Docker 的环境）
docker compose up --build
# 另开终端
python scripts/make_samples.py          # 可选：重建样例（容器内已自带）
BASE_URL=http://127.0.0.1:8000 python scripts/selftest.py

# 方式 B：本地 Python 3.11
python3 -m venv /tmp/iconvenv && /tmp/iconvenv/bin/pip install -r requirements.txt
/tmp/iconvenv/bin/python scripts/make_samples.py
/tmp/iconvenv/bin/python tests/test_core.py
PYTHONPATH=/workspace /tmp/iconvenv/bin/python -m uvicorn app.main:app --port 8000 &
/tmp/iconvenv/bin/python scripts/selftest.py
```

预期：核心自测 10/10、pytest 10 passed、HTTP 自测 58/58；最后一次成功合包为 484 字节 TICP（sha256 `23391fda933d7e00637fced04a9eeddc67029b04c4660792c90948028c08882b`，随样例/容量变化而变化），所有坏包与超容量演练后该包仍可经 `/api/v1/merged/download` 下载、经 `/api/v1/icons/...` 查询。
