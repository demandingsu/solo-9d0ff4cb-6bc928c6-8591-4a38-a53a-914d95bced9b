"""FastAPI 请求体模型 (主要服务于 /docs 的编包接口)。"""
from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field, field_validator

from .codec import MAX_DIM

EncodingPreference = Literal["raw", "rle", "auto"]

_ICON_EXAMPLE = {
    "orig_no": 1,
    "width": 8,
    "height": 8,
    "encoding": "auto",
    "rows": [
        "........",
        "...##...",
        "..####..",
        ".######.",
        "########",
        "...##...",
        "...##...",
        "...##...",
    ],
}


class IconSpecIn(BaseModel):
    """单个图标: 原编号 + 宽高 (<=256) + 字符画行 + 编码偏好。

    字符约定: ``# * @ █ 1`` 为前景 (像素 1); ``.`` 空格 ``0 -`` 为背景 (0)。
    """

    orig_no: int = Field(ge=0, le=65535, description="展区内原编号 (uint16)")
    width: int = Field(ge=1, le=MAX_DIM, description="位图宽, 不超过 256")
    height: int = Field(ge=1, le=MAX_DIM, description="位图高, 不超过 256")
    encoding: EncodingPreference = Field(
        default="auto",
        description="源包正文编码: raw=原始字节, rle=游程编码, auto=取较短者",
    )
    rows: list[str] = Field(
        min_length=1,
        description="字符画行; 行数必须等于 height, 每行长度必须等于 width",
        json_schema_extra={"example": _ICON_EXAMPLE["rows"]},
    )

    @field_validator("rows")
    @classmethod
    def _check_rows_nonempty(cls, value: list[str]) -> list[str]:
        if any(not isinstance(row, str) for row in value):
            raise ValueError("rows 必须全部为字符串")
        return value


class EncodeRequest(BaseModel):
    zone_id: str = Field(
        min_length=1,
        max_length=32,
        pattern=r"^[A-Za-z0-9_\-]{1,32}$",
        description="展区标识 (ASCII 字母/数字/_/-), 合包后按 (zone_id, orig_no) 查询",
        json_schema_extra={"example": "A"},
    )
    icons: list[IconSpecIn] = Field(min_length=1, max_length=4096)

    model_config = {
        "json_schema_extra": {
            "example": {
                "zone_id": "A",
                "icons": [_ICON_EXAMPLE],
            }
        }
    }


class ApiErrorBody(BaseModel):
    ok: bool = False
    error: dict
