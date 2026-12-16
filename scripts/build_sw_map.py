"""重建申万行业映射表（命令行入口）。

实际构建逻辑在 core/swmap.py，与 GUI 的【刷新申万数据】按钮共用同一份实现，
避免两处各写一遍导致口径漂移。

用法：
    python scripts/build_sw_map.py              # token 从 config/local.json 读取（已忽略，不入库）
    TUSHARE_TOKEN=xxx python scripts/build_sw_map.py   # 环境变量优先
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core.swmap import MAP_PATH, CATALOG_PATH, ROOT, SwMap, SwMapError  # noqa: E402


def main() -> int:
    print(f"目标文件：{MAP_PATH.relative_to(ROOT)} / {CATALOG_PATH.relative_to(ROOT)}")
    try:
        stats = SwMap().refresh(print)
    except SwMapError as exc:
        print(f"\n失败：{exc}", file=sys.stderr)
        return 1

    print(
        f"\n写入完成：{stats['rows']} 行（沪深 {stats['scope']}）"
        f" · {stats['l2']} 个二级行业 · 耗时 {stats['elapsed']:.1f}s"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
