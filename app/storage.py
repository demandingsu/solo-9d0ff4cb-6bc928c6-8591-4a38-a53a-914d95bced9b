"""上次成功合包的持久化存储 (last-good)。

提交采用"同目录临时文件 + fsync + os.replace 原子替换":
- 合包在内存中构建并通过容量闸门后才调用 :meth:`PackageStore.commit`;
- 任何校验/合包/容量失败都不会调用 commit, ``latest.bin`` /
  ``latest.meta.json`` 保持上一次成功的内容, 下载与查询不受影响;
- 进程重启后从数据目录恢复 last-good。
"""
from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path
from typing import Any


class PackageStore:
    def __init__(self, data_dir: Path) -> None:
        self.data_dir = Path(data_dir)
        self.merged_dir = self.data_dir / "merged"
        self.bin_path = self.merged_dir / "latest.bin"
        self.meta_path = self.merged_dir / "latest.meta.json"
        self._tmp_bin = self.merged_dir / ".latest.bin.tmp"
        self._tmp_meta = self.merged_dir / ".latest.meta.tmp"

    def ensure_dir(self) -> None:
        self.merged_dir.mkdir(parents=True, exist_ok=True)

    def current_bytes(self) -> bytes | None:
        try:
            return self.bin_path.read_bytes()
        except FileNotFoundError:
            return None

    def current_meta(self) -> dict[str, Any] | None:
        try:
            return json.loads(self.meta_path.read_text(encoding="utf-8"))
        except (FileNotFoundError, json.JSONDecodeError):
            return None

    def fingerprint(self) -> tuple[str, int] | None:
        data = self.current_bytes()
        if data is None:
            return None
        import hashlib

        return hashlib.sha256(data).hexdigest(), len(data)

    def commit(self, package_bytes: bytes, meta: dict[str, Any]) -> None:
        self.ensure_dir()
        # 1) 包体: 写临时文件 -> flush/fsync -> 原子替换
        with open(self._tmp_bin, "wb") as fh:
            fh.write(package_bytes)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(self._tmp_bin, self.bin_path)

        # 2) 元数据同样原子替换
        payload = json.dumps(meta, ensure_ascii=False, indent=2, sort_keys=False).encode("utf-8")
        with open(self._tmp_meta, "wb") as fh:
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(self._tmp_meta, self.meta_path)

        # 目录 fsync, 保证 rename 落盘 (最佳努力)
        try:
            fd = os.open(self.merged_dir, os.O_RDONLY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
        except OSError:
            pass

    def discard_temp(self) -> None:
        for p in (self._tmp_bin, self._tmp_meta):
            try:
                p.unlink()
            except FileNotFoundError:
                pass
