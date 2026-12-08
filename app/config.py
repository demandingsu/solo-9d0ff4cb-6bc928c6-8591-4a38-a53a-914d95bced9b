"""服务配置: 全部可通过环境变量 / Docker Compose 覆盖。"""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path


def _int_env(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        value = int(raw)
    except ValueError as exc:
        raise RuntimeError(f"环境变量 {name}={raw!r} 不是合法整数") from exc
    if value <= 0:
        raise RuntimeError(f"环境变量 {name} 必须为正整数, 实际 {value}")
    return value


@dataclass(frozen=True)
class Settings:
    data_dir: Path
    samples_dir: Path
    capacity_bytes: int  # 成包字节数硬上限 ("设定容量")
    max_upload_bytes: int
    host: str
    port: int

    @property
    def merged_dir(self) -> Path:
        return self.data_dir / "merged"

    @property
    def latest_bin(self) -> Path:
        return self.merged_dir / "latest.bin"

    @property
    def latest_meta(self) -> Path:
        return self.merged_dir / "latest.meta.json"


def load_settings() -> Settings:
    repo_root = Path(__file__).resolve().parent.parent
    data_dir = Path(os.environ.get("DATA_DIR", str(repo_root / "data")))
    samples_dir = Path(os.environ.get("SAMPLES_DIR", str(repo_root / "samples")))
    return Settings(
        data_dir=data_dir,
        samples_dir=samples_dir,
        # 默认 64 KiB: 远大于样例合包 (~数 KB), 又能体现终端存储受限。
        capacity_bytes=_int_env("MERGE_CAPACITY_BYTES", 64 * 1024),
        max_upload_bytes=_int_env("MAX_UPLOAD_BYTES", 32 * 1024 * 1024),
        host=os.environ.get("HOST", "0.0.0.0"),
        port=_int_env("PORT", 8000),
    )


settings = load_settings()
