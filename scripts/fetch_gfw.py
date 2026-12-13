# -*- coding: utf-8 -*-
"""GFW（Global Forest Watch / Global Nature Watch）火烧林损基准数据下载。

这个数据集是本项目的**验证基准**：
  - FIRMS 是被动红外热异常探测（瞬时、375m）
  - GFW umd_tree_cover_loss_from_fires 是光学影像时序分析（累积、30m）
  - 两者物理原理完全不同，因此构成**真正独立的交叉验证**

用法：
    python scripts/fetch_gfw.py                      # 下载默认区域火烧林损
    python scripts/fetch_gfw.py --dataset umd_modis_burned_areas   # 换对照基准
    python scripts/fetch_gfw.py --bbox 97.5 21.0 106.2 29.0 --limit 500
"""

from __future__ import annotations

import argparse
import json
import sys
import urllib.parse
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.fetch_firms import load_env_value  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
RAW_DIR = ROOT / "data" / "raw"

GFW_API = "https://data-api.globalforestwatch.org"

# 候选基准数据集（实测自 /datasets，共 382 个）
DATASETS = {
    "umd_tree_cover_loss_from_fires": {
        "title": "树冠损失-火灾（UMD）",
        "resolution": "30m",
        "role": "主基准：只在林地造成的树冠损失，与判据 3 严格对应",
    },
    "umd_modis_burned_areas": {
        "title": "全球烧毁面积（UMD）",
        "resolution": "500m",
        "role": "对照基准：含草地等非林地火，用于检验系统是否过度报警",
    },
    "nasa_viirs_fire_alerts": {
        "title": "VIIRS 火情告警",
        "resolution": "375m",
        "role": "仅作参照：与 FIRMS 同源，不构成独立验证",
    },
}


def build_query_sql(bbox: tuple[float, float, float, float],
                    limit: int) -> str:
    """构造 GFW SQL 查询语句。

    GFW 的 query 接口接受 SQL over the `data` 表。
    空间过滤用 ST_Intersects + ST_GeomFromText 构造的多边形。
    """
    w, s, e, n = bbox
    poly = f"POLYGON(({w} {s}, {e} {s}, {e} {n}, {w} {n}, {w} {s}))"
    sql = (
        f"SELECT * FROM data "
        f"WHERE ST_Intersects(ST_GeomFromText('{poly}'), "
        f"ST_GeomFromText(geom)) "
        f"LIMIT {limit}"
    )
    return sql


def fetch(dataset: str, bbox: tuple[float, float, float, float],
          limit: int, api_key: str) -> tuple[bool, str]:
    """调用 GFW query 接口，返回 (是否成功, 说明)。"""
    import urllib.request

    sql = build_query_sql(bbox, limit)
    url = (
        f"{GFW_API}/dataset/{dataset}/latest/query/json?sql="
        f"{urllib.parse.quote(sql)}"
    )

    request = urllib.request.Request(
        url, headers={"x-api-key": api_key, "User-Agent": "forest-alert/0.1"}
    )
    try:
        with urllib.request.urlopen(request, timeout=120) as resp:
            body = resp.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")[:300]
        return False, f"HTTP {exc.code}：{detail}"
    except Exception as exc:
        return False, f"{type(exc).__name__}: {exc}"

    try:
        payload = json.loads(body)
    except json.JSONDecodeError:
        return False, f"响应不是合法 JSON：{body[:200]}"

    if payload.get("status") == "failed":
        return False, str(payload.get("message"))[:300]

    rows = payload.get("data") or []
    return True, rows


def main() -> int:
    parser = argparse.ArgumentParser(
        description="下载 GFW 火烧林损基准数据",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="可用数据集：\n" + "\n".join(
            f"  {k:<36} {v['resolution']:>5}  {v['role']}" for k, v in DATASETS.items()
        ),
    )
    parser.add_argument("--dataset", default="umd_tree_cover_loss_from_fires",
                        choices=list(DATASETS), help="基准数据集")
    parser.add_argument("--bbox", nargs=4, type=float, metavar=("W", "S", "E", "N"),
                        default=[97.5, 21.0, 106.2, 29.0], help="区域外接矩形")
    parser.add_argument("--limit", type=int, default=2000, help="最多取多少条")
    parser.add_argument("--out", help="输出文件路径")
    args = parser.parse_args()

    api_key = load_env_value("GFW_API_KEY")
    if not api_key:
        print("✗ 没读到 GFW_API_KEY。请检查项目根目录的 .env 文件。")
        print("  申请：https://globalforestwatch.org/help/developers/guides/create-and-use-an-api-key/")
        print("  取 key：POST /auth/apikey，响应里的 data[].api_key")
        return 1

    info = DATASETS[args.dataset]
    bbox = tuple(args.bbox)
    print(f"数据集：{args.dataset}（{info['title']}，{info['resolution']}）")
    print(f"  定位：{info['role']}")
    print(f"  区域：{bbox}　上限 {args.limit} 条")
    print()

    ok, result = fetch(args.dataset, bbox, args.limit, api_key)
    if not ok:
        print(f"✗ 拉取失败：{result}")
        return 1

    rows = result
    if not isinstance(rows, list):
        rows = [rows]

    name = args.out or f"gfw_{args.dataset}.json"
    dest = RAW_DIR / name
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(json.dumps(rows, ensure_ascii=False, indent=2), encoding="utf-8")

    print(f"✓ 拉取成功：{len(rows)} 条")
    print(f"  已保存：{dest}")

    if rows:
        print()
        print("  首条记录字段：")
        first = rows[0]
        for key in list(first.keys())[:12]:
            value = str(first[key])[:60]
            print(f"    {key:<28} = {value}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
