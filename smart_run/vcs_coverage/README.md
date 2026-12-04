# 共享 VCS 覆盖率点表与位图工具

本目录提供 `PreCov-Lab` 四个 DUT（`rocket`、`e603`、`c910`、`VexRiscv`）共用的 VCS VDB 解析器、共享点表构建器与压缩位图编解码器，以及 C910 裸机汇编链接脚本：

- `vdb.py`：直接解析 `coverage.vdb/snps/coverage/db/` 下的 XML 形状、实例层级、参数化 FSM 状态与二值测试记录（`count=0`），计算静态布局指纹 `fingerprint()`。
- `index.py`：生成共享点表 `points.xz`（首行为含 `build_id`/`layout_id`/`bit_count`/`groups` 的索引 JSON，次行为源码路径与形状描述符 JSON），读写 48 字节大端头（魔数 `C910HIT\x01` + 32 字节 `build_id` + 8 字节 `bit_count`）的 LZMA 压缩位图 `hits.bin`，并提供 `index`、`capture`（含 `--cache` 点表校验缓存）、`merge`、`verify`、`query`、`vectors`、`summary` 子命令。
- `standalone.ld`：C910 裸机汇编激励链接脚本（复位入口 `_start` 固定于 `0x0`，数据区起始于 `0x40000`），供 `dv/vcs/c910/run.sh` 与 `dv/audit_opcodes.py` 使用。
