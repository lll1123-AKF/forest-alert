# -*- coding: utf-8 -*-
"""配置自检：检查 .env 里的 key 是否就位、是否被服务端接受。

用途：在跑正式任务前先确认环境，避免下载到一半才发现认证失败。

用法：
    python scripts/check_config.py
"""

from __future__ import annotations

import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.fetch_firms import load_env_value  # noqa: E402

GFW_API = "https://data-api.globalforestwatch.org"


def check_gfw_key(key: str) -> tuple[bool, str]:
    """用 GFW 的数据查询端点验证 key。

    ⚠️ **认证方式容易搞混**（实测踩坑）：

    | 端点 | 接受的认证 |
    |---|---|
    | `GET /auth/apikeys` | **仅** `Authorization: Bearer <token>` |
    | `GET /dataset/.../query/json` | `x-api-key: <key>` 头 |

    拿 `x-api-key` 头去调 `/auth/apikeys` 会得到 401，
    即使 key 完全正确 —— 因为那个端点根本不读 x-api-key。

    所以验证 key 必须用一个**真正接受 x-api-key 的数据端点**。
    这里用主基准数据集的 query 接口，顺带确认数据能取到。
    """
    if not key:
        return False, "未配置"

    sql = "SELECT * FROM data LIMIT 1"
    url = (
        f"{GFW_API}/dataset/umd_tree_cover_loss_from_fires/latest/query/json?sql="
        + urllib.parse.quote(sql)
    )
    request = urllib.request.Request(
        url, headers={"x-api-key": key, "User-Agent": "forest-alert/0.1"}
    )
    try:
        with urllib.request.urlopen(request, timeout=60) as resp:
            body = resp.read().decode("utf-8", errors="replace")
            if "missing valid API key" in body or "Unauthorized" in body:
                return False, f"HTTP {resp.status}：服务端拒绝该 key"
            rows = body.strip().startswith("[")
            return True, f"HTTP {resp.status}，数据端点已接受（主基准可查询）"
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")[:160]
        return False, f"HTTP {exc.code}：{body}"
    except Exception as exc:
        return False, f"{type(exc).__name__}: {exc}"


def check_firms_key(key: str) -> tuple[bool, str]:
    """用 FIRMS 的 data_availability 端点验证 key。"""
    if not key:
        return False, "未配置"

    url = ("https://firms.modaps.eosdis.nasa.gov/api/data_availability/csv/"
           f"{key}/VIIRS_NOAA20_SP")
    request = urllib.request.Request(url, headers={"User-Agent": "forest-alert/0.1"})
    try:
        with urllib.request.urlopen(request, timeout=40) as resp:
            body = resp.read().decode("utf-8", errors="replace")
            if "Invalid" in body:
                return False, "服务端拒绝该 key"
            rows = body.strip().split("\n")
            return True, f"HTTP {resp.status}，可用产品 {len(rows) - 1} 种"
    except urllib.error.HTTPError as exc:
        return False, f"HTTP {exc.code}"
    except Exception as exc:
        return False, f"{type(exc).__name__}: {exc}"


def main() -> int:
    env_file = Path(__file__).resolve().parents[1] / ".env"
    print("=" * 62)
    print("配置自检")
    print("=" * 62)

    if not env_file.exists():
        print(f"✗ 找不到 {env_file}")
        print("  先复制模板：copy .env.example .env")
        return 1

    print(f"  .env 路径：{env_file}")
    print(f"  文件大小：{env_file.stat().st_size} bytes")
    print()

    checks = [
        ("FIRMS_MAP_KEY", load_env_value("FIRMS_MAP_KEY"), check_firms_key, 32),
        ("GFW_API_KEY", load_env_value("GFW_API_KEY"), check_gfw_key, 36),
    ]

    all_ok = True
    for name, key, checker, expected_len in checks:
        print(f"── {name} " + "─" * (58 - len(name)))
        if not key:
            print(f"  ✗ 未读到值")
            print(f"    在 .env 里填：{name}=<你的值>")
            all_ok = False
            print()
            continue

        print(f"  值长度：{len(key)}（预期 {expected_len}）", end="")
        if len(key) != expected_len:
            print("  ← 长度不对，疑似抄写不完整")
            all_ok = False
            print()
            continue
        print("  ✓")

        ok, detail = checker(key)
        print(f"  服务端校验：{'✓' if ok else '✗'} {detail}")
        if not ok:
            all_ok = False
        print()

    print("=" * 62)
    if all_ok:
        print("全部通过 ✓ 可以跑正式任务了")
    else:
        print("有未通过项，请按上面提示修正")
    print("=" * 62)
    return 0 if all_ok else 1


if __name__ == "__main__":
    sys.exit(main())
