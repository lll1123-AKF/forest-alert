# -*- coding: utf-8 -*-
"""FIRMS 数据下载脚本（带重试与断点续传）。

为什么不用简单的一次性下载：
  - FIRMS 全球 24h CSV 约 4.9 MB，国内网络下经常中途断开
  - 一次 curl 失败就得从头再来，实测连续超时三次只下了 6.7%
  - 服务端支持 HTTP Range（206 Partial Content），所以可以续传

用法：
    python scripts/fetch_firms.py                       # 下载全局 24h（免密钥）
    python scripts/fetch_firms.py --bbox 97.5 21.0 106.2 29.0              # 区域近 3 天（需 MAP_KEY）
    python scripts/fetch_firms.py --bbox ... --source VIIRS_NOAA20_SP --date 2024-07-01 --days 3
"""

from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from forest_alert.datasources.firms import (
    FIRMS_24H_URL,
    build_area_url,
)

RAW_DIR = Path(__file__).resolve().parents[1] / "data" / "raw"

# 单次连接超时（秒）与最大重试次数
CHUNK_TIMEOUT = 60
MAX_RETRIES = 12
RETRY_WAIT = 3

# 实测：NRT 产品的 DAYS 上限为 3 且只保留最近约 3 个月；
# 历史回溯必须用 SP（标准处理）产品。详见 docs/03_验证方案.md §9
SOURCE_HINTS = {
    "VIIRS_NOAA20_NRT": "近实时，仅最近 3 天，DAYS 上限 3",
    "VIIRS_SNPP_NRT": "近实时，仅最近 3 天，DAYS 上限 3",
    "VIIRS_NOAA20_SP": "标准处理，2018-04 起，可查历史",
    "VIIRS_SNPP_SP": "标准处理，2012-01 起，可查历史",
    "VIIRS_NOAA21_SP": "标准处理，2023-03 起，可查历史",
    "MODIS_SP": "标准处理，2000-11 起，可查历史；置信度是 0-100 数值",
}


def download_with_resume(url: str, dest: Path, max_retries: int = MAX_RETRIES) -> bool:
    """带断点续传的下载。返回是否成功。"""
    import urllib.error
    import urllib.request

    dest.parent.mkdir(parents=True, exist_ok=True)

    for attempt in range(1, max_retries + 1):
        existing = dest.stat().st_size if dest.exists() else 0

        headers = {"User-Agent": "forest-alert/0.1"}
        if existing:
            headers["Range"] = f"bytes={existing}-"

        try:
            request = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(request, timeout=CHUNK_TIMEOUT) as resp:
                mode = "ab" if existing and resp.status == 206 else "wb"
                if mode == "wb":
                    existing = 0
                total = resp.headers.get("Content-Length")
                total = int(total) + existing if total else None

                downloaded = existing
                with dest.open(mode) as fh:
                    while True:
                        chunk = resp.read(65536)
                        if not chunk:
                            break
                        fh.write(chunk)
                        downloaded += len(chunk)

            size = dest.stat().st_size
            print(f"  [{attempt}/{max_retries}] 下载完成：{size:,} bytes")
            return True

        except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as exc:
            size = dest.stat().st_size if dest.exists() else 0
            print(f"  [{attempt}/{max_retries}] 中断：{type(exc).__name__} "
                  f"（已得 {size:,} bytes），{RETRY_WAIT}s 后续传…")
            time.sleep(RETRY_WAIT)

    print(f"  失败：重试 {max_retries} 次仍未完成")
    return False


def load_env_value(name: str) -> str:
    """从 .env 读取指定配置项。找不到返回空串。

    两个实战踩过的坑在这里一并处理：
      1. **BOM**：PowerShell 5.1 的 `Set-Content -Encoding UTF8` 会写入 UTF-8 BOM，
         第一行的 key 会带上 \\ufeff 前缀，导致服务端拒绝。
         → 用 utf-8-sig 读取，它会自动剥离 BOM。
      2. **占位符**：模板里的 sk-你的key 会被误当成真实值。
         → 显式识别并返回空串。

    另外做长度合理性检查：GFW 的 key 是 36 位 UUID，
    FIRMS 的 key 是 32 位十六进制。长度不对说明抄错了，直接当未配置处理。
    """
    env_file = Path(__file__).resolve().parents[1] / ".env"
    if not env_file.exists():
        return ""

    prefix = f"{name}="
    # utf-8-sig 兼容有无 BOM 两种情况
    for raw in env_file.read_text(encoding="utf-8-sig").splitlines():
        line = raw.strip()
        if line.startswith(prefix):
            value = line.split("=", 1)[1].strip().strip('"').strip("'")
            # 跳过模板占位符
            if not value or "你的" in value or "here" in value.lower():
                return ""
            # 长度合理性检查
            expected = _EXPECTED_KEY_LENGTH.get(name)
            if expected and len(value) != expected:
                print(f"  ⚠ .env 里的 {name} 长度为 {len(value)}，"
                      f"预期 {expected}，疑似抄写不完整，按未配置处理")
                return ""
            return value
    return ""


# 各类 key 的预期长度（用于识别抄写不完整）
_EXPECTED_KEY_LENGTH = {
    "FIRMS_MAP_KEY": 32,   # 十六进制
    "GFW_API_KEY": 36,     # UUID 格式
}


def load_env_key() -> str:
    """从 .env 读取 FIRMS_MAP_KEY。"""
    return load_env_value("FIRMS_MAP_KEY")


def main() -> int:
    parser = argparse.ArgumentParser(
        description="下载 FIRMS 火点数据",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="可用数据源：\n" + "\n".join(f"  {k:<20} {v}" for k, v in SOURCE_HINTS.items()),
    )
    parser.add_argument("--bbox", nargs=4, type=float, metavar=("W", "S", "E", "N"),
                        help="区域外接矩形（西 南 东 北），需 MAP_KEY")
    parser.add_argument("--days", type=int, default=1,
                        help="回溯天数。NRT 上限 3，SP 可到 10")
    parser.add_argument("--date", help="历史日期 YYYY-MM-DD。历史回溯必须用 SP 产品")
    parser.add_argument("--source", default="VIIRS_NOAA20_NRT",
                        help="数据源标识，默认近实时。查历史请用 *_SP")
    parser.add_argument("--out", help="输出文件路径")
    args = parser.parse_args()

    if args.bbox:
        key = load_env_key()
        if not key:
            print("✗ 需要 MAP_KEY 才能用区域 API。")
            print("  申请：https://firms.modaps.eosdis.nasa.gov/api/map_key")
            print("  然后在项目根目录的 .env 里填 FIRMS_MAP_KEY=<你的key>")
            return 1

        # 实测约束：NRT 只保留最近约 3 个月，且 DAYS 上限为 3
        if args.date and not args.source.endswith("_SP"):
            print(f"⚠ 注意：{args.source} 是近实时产品，查不到 {args.date} 的历史数据。")
            print("  历史数据必须用 SP 产品，例如 --source VIIRS_NOAA20_SP")
            print("  数据可用性查询：https://firms.modaps.eosdis.nasa.gov/api/data_availability/")
            print("  继续下载大概率返回空表，继续？[y/N] ")
            if input().strip().lower() != "y":
                return 1

        bbox = tuple(args.bbox)
        url = build_area_url(key, bbox, days=args.days,
                             source=args.source, date=args.date)
        name = args.out or f"firms_{args.source}_{args.date or 'recent'}_{args.days}d.csv"
        print(f"区域 API：{args.source}")
        print(f"  bbox={bbox}  days={args.days}  date={args.date or '(最近)'}")
        if args.source in SOURCE_HINTS:
            print(f"  说明：{SOURCE_HINTS[args.source]}")
    else:
        url = FIRMS_24H_URL
        name = args.out or "J1_VIIRS_C2_Global_24h.csv"
        print("全局 24h CSV（免密钥）")

    dest = RAW_DIR / name
    print(f"目标：{dest}")
    print("开始下载（支持断点续传）…")

    if not download_with_resume(url, dest):
        return 1

    # 下载后立即做一次结构自检
    import csv

    with dest.open("r", encoding="utf-8-sig", newline="") as fh:
        reader = csv.DictReader(fh)
        fields = reader.fieldnames or []
        count = sum(1 for _ in reader)

    print()
    print(f"✓ 下载完成：{dest}")
    print(f"  行数 {count:,}　字段 {len(fields)} 个")
    print(f"  字段: {', '.join(fields)}")
    print()
    print("下一步：python -c \"from forest_alert.datasources import load_csv; "
          "load_csv(r'%s')\"" % dest)
    return 0


if __name__ == "__main__":
    sys.exit(main())
