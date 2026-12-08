"""展区导览图标合包终端服务 (Guide Icon Package Terminal).

模块划分:
- config:      环境变量配置 (容量、数据目录、样例目录)
- codec:       单色位图 <-> 原始字节 / 游程编码, 以及纯标准库 PNG 输出
- source_format: 展区源包二进制格式 (魔数 + 长度 + CRC32 + 索引引用)
- merged_format: 终端合包二进制格式 (展区目录 + 去重正文表 + CRC32)
- merger:      合包编排: 全量校验、<=2 幅已解码位图暂存、像素去重、容量闸门
- storage:     上次成功包的原子落盘 (失败回滚不影响 last-good)
- schemas:     /docs 请求体模型
- main:        FastAPI 路由
"""

__version__ = "1.0.0"
