"""FIRMS 数据接入与归一化。

FIRMS 提供 4 种 CSV schema（VIIRS S-NPP / VIIRS NOAA-20 / MODIS Terra /
MODIS Aqua），字段与置信度写法都不一致。本模块把它们统一成
`FireRecord` 内部格式（见 docs/02_数据字段规范.md）。

这一层是整个数据管道里最容易出错的��方，因此：
  - 每种 schema 都有对应的归一化分支，不做"通用猜测"
  - 转换前后行数必须一致，任何丢弃都要计数并可追溯
  - 置信度三种写法（l/n/h、low/nominal/high、Low/Nominal/High）都要兼容
"""

from __future__ import annotations

import csv
import math
from dataclasses import dataclass, asdict, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable, Optional

# --------------------------------------------------------------------------
# 卫星元数据
# --------------------------------------------------------------------------

SATELLITE_INFO = {
    "VIIRS_SNPP": {"sensor": "VIIRS", "resolution_m": 375},
    "VIIRS_NOAA20": {"sensor": "VIIRS", "resolution_m": 375},
    "VIIRS_NOAA21": {"sensor": "VIIRS", "resolution_m": 375},
    "MODIS_TERRA": {"sensor": "MODIS", "resolution_m": 1000},
    "MODIS_AQUA": {"sensor": "MODIS", "resolution_m": 1000},
}

# FIRMS 原始 satellite 字段 → 标准名
SATELLITE_ALIASES = {
    "NPP": "VIIRS_SNPP",
    "S-NPP": "VIIRS_SNPP",
    "SNPP": "VIIRS_SNPP",
    "N20": "VIIRS_NOAA20",
    "NOAA-20": "VIIRS_NOAA20",
    "N21": "VIIRS_NOAA21",
    "NOAA-21": "VIIRS_NOAA21",
    "TERRA": "MODIS_TERRA",
    "AQUA": "MODIS_AQUA",
}

# 置信度归一化：兼容缩写与全称、大小写
CONFIDENCE_MAP = {
    "l": "low", "low": "low",
    "n": "nominal", "nom": "nominal", "nominal": "nominal",
    "h": "high", "high": "high",
}

# MODIS_SP 的 confidence 字段是 0-100 的数值概率，不是字符串。
# 实测 2024-07-01 云南数据：confidence = "65"（即 65% 置信）
# 这与 VIIRS 的 l/n/h 是完全不同的编码方式，必须单独处理。
MODIS_SP_CONFIDENCE_CUT = {
    "low": (0, 50),        # < 50
    "nominal": (50, 85),   # 50 ~ 85
    "high": (85, 101),     # >= 85
}

CONFIDENCE_SCORES = {"low": 0.3, "nominal": 0.6, "high": 1.0}

BJT = timezone(timedelta(hours=8))


# --------------------------------------------------------------------------
# 内部记录
# --------------------------------------------------------------------------


@dataclass
class FireRecord:
    """归一化后的火点记录。字段定义见 docs/02_数据字段规范.md。"""

    record_id: str
    satellite: str
    sensor: str
    resolution_m: int
    lat: float
    lon: float
    acq_utc: str
    acq_bjt: str
    confidence: str
    confidence_score: float
    bright_ti4: Optional[float] = None
    bright_ti5: Optional[float] = None
    frp: Optional[float] = None
    daynight: Optional[str] = None
    scan: Optional[int] = None
    track: Optional[int] = None
    version: Optional[str] = None

    # SP 产品专有字段：火点类型（0=山火/林火, 1=农业用火, 2=其他）
    # NRT 产品没有此字段，为 None
    fire_type: Optional[int] = None
    is_agriculture: Optional[bool] = None

    # 判别阶段回填
    cluster_id: Optional[int] = None
    is_fixed_source: Optional[int] = None
    in_forest: Optional[int] = None
    risk_score: Optional[float] = None
    risk_level: Optional[str] = None
    risk_reasons: Optional[str] = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "FireRecord":
        known = set(cls.__dataclass_fields__.keys())
        return cls(**{k: v for k, v in data.items() if k in known})


@dataclass
class LoadStats:
    """加载统计。任何丢弃都必须在这里留下痕迹。"""

    total_rows: int = 0
    parsed: int = 0
    dropped: int = 0
    drop_reasons: dict[str, int] = field(default_factory=dict)
    satellites: dict[str, int] = field(default_factory=dict)
    confidence_dist: dict[str, int] = field(default_factory=dict)

    def drop(self, reason: str) -> None:
        self.dropped += 1
        self.drop_reasons[reason] = self.drop_reasons.get(reason, 0) + 1

    def report(self) -> str:
        lines = [
            f"总行数    : {self.total_rows}",
            f"成功解析  : {self.parsed}",
            f"丢弃      : {self.dropped}",
        ]
        if self.drop_reasons:
            lines.append("丢弃原因：")
            for reason, count in sorted(self.drop_reasons.items(), key=lambda x: -x[1]):
                lines.append(f"    {reason}: {count}")
        if self.satellites:
            lines.append("卫星分布：")
            for sat, count in sorted(self.satellites.items(), key=lambda x: -x[1]):
                lines.append(f"    {sat}: {count}")
        if self.confidence_dist:
            lines.append("置信度分布：")
            for conf, count in sorted(self.confidence_dist.items(), key=lambda x: -x[1]):
                lines.append(f"    {conf}: {count}")
        return "\n".join(lines)


# --------------------------------------------------------------------------
# 归一化
# --------------------------------------------------------------------------


def _normalize_satellite(raw: str) -> str:
    """把 FIRMS 的 satellite 字段映射到标准名。"""
    if not raw:
        return "UNKNOWN"
    key = raw.strip().upper()
    if key in SATELLITE_ALIASES:
        return SATELLITE_ALIASES[key]
    if key in SATELLITE_INFO:
        return key
    # 已经在标准名里
    for std in SATELLITE_INFO:
        if key == std.upper():
            return std
    return "UNKNOWN"


def _normalize_confidence(raw: str) -> Optional[str]:
    """置信度归一化。返回 None 表示无法识别。

    必须兼容三种编码方式（实测）：
      1. VIIRS NRT / SP：字符串缩写 l / n / h
      2. MODIS NRT：字符串全称 low / nominal / high
      3. MODIS SP：**数值 0-100**，如 "65" 表示 65% 置信
    第 3 种最容易被漏掉 —— 它看起来像个无关的数字，
    如果直接当字符串处理会走到"未知置信度"分支被整行丢弃。
    """
    if raw is None:
        return None
    key = str(raw).strip().lower()
    if not key:
        return None
    if key in CONFIDENCE_MAP:
        return CONFIDENCE_MAP[key]
    # MODIS_SP 的数值置信度
    try:
        numeric = float(key)
    except ValueError:
        return None
    if not 0.0 <= numeric <= 100.0:
        return None
    for level, (low, high) in MODIS_SP_CONFIDENCE_CUT.items():
        if low <= numeric < high:
            return level
    return "nominal"


def _parse_acq_time(date_raw: str, time_raw: str) -> Optional[datetime]:
    """把 acq_date + acq_time 解析成 UTC datetime。

    acq_date 形如 2026-12-12
    acq_time 形如 0037（4 位补零 HHMM），也可能是 "0037" 带引号或空白
    """
    if not date_raw:
        return None
    date_str = date_raw.strip()
    try:
        y, m, d = (int(x) for x in date_str.split("-"))
    except (ValueError, AttributeError):
        return None

    hh = mm = 0
    if time_raw:
        t = str(time_raw).strip()
        if t.isdigit() and len(t) >= 3:
            # 4 位补零：0037 -> 00:37；也兼容 3 位：037 -> 00:37
            t = t.zfill(4)
            hh, mm = int(t[:2]), int(t[2:4])
        elif ":" in t:
            parts = t.split(":")
            try:
                hh, mm = int(parts[0]), int(parts[1])
            except (ValueError, IndexError):
                return None
    try:
        return datetime(y, m, d, hh, mm, tzinfo=timezone.utc)
    except ValueError:
        return None


def _to_float(raw: Any) -> Optional[float]:
    if raw is None:
        return None
    text = str(raw).strip()
    if not text or text.upper() in ("N/A", "NA", "NULL", "NONE"):
        return None
    try:
        return float(text)
    except ValueError:
        return None


def _to_int(raw: Any) -> Optional[int]:
    value = _to_float(raw)
    if value is None:
        return None
    return int(value)


def normalize_row(row: dict[str, Any], stats: LoadStats) -> Optional[FireRecord]:
    """归一化单行。返回 None 表示该行被丢弃（原因记入 stats）。"""
    lat = _to_float(row.get("latitude"))
    lon = _to_float(row.get("longitude"))

    if lat is None or lon is None:
        stats.drop("missing_coordinates")
        return None
    if not (-90.0 <= lat <= 90.0) or not (-180.0 <= lon <= 180.0):
        stats.drop("coordinates_out_of_range")
        return None

    confidence = _normalize_confidence(row.get("confidence", ""))
    if confidence is None:
        stats.drop("unknown_confidence")
        return None

    acq_utc = _parse_acq_time(row.get("acq_date", ""), row.get("acq_time", ""))
    if acq_utc is None:
        stats.drop("bad_acq_time")
        return None

    satellite = _normalize_satellite(row.get("satellite", ""))
    info = SATELLITE_INFO.get(satellite, {"sensor": "UNKNOWN", "resolution_m": 0})

    record_id = (
        f"{satellite}_{acq_utc.strftime('%Y%m%d')}_{acq_utc.strftime('%H%M')}"
        f"_{lat:.3f}_{lon:.3f}"
    )

    # 亮温字段名随产品不同：
    #   VIIRS         → bright_ti4 / bright_ti5
    #   MODIS         → brightness / bright_t31
    #   MODIS NRT     → brightness（旧版字段名）
    # 统一映射到内部 bright_ti4 / bright_ti5
    bright_ti4 = _to_float(row.get("bright_ti4")) or _to_float(row.get("brightness"))
    bright_ti5 = _to_float(row.get("bright_ti5")) or _to_float(row.get("bright_t31"))

    # SP 产品多一个 type 字段（0=山火, 1=农业用火等），NRT 没有
    fire_type = row.get("type")

    record = FireRecord(
        record_id=record_id,
        satellite=satellite,
        sensor=info["sensor"],
        resolution_m=info["resolution_m"],
        lat=lat,
        lon=lon,
        acq_utc=acq_utc.isoformat().replace("+00:00", "Z"),
        acq_bjt=acq_utc.astimezone(BJT).isoformat(),
        confidence=confidence,
        confidence_score=CONFIDENCE_SCORES[confidence],
        bright_ti4=bright_ti4,
        bright_ti5=bright_ti5,
        frp=_to_float(row.get("frp")),
        daynight=(str(row.get("daynight")).strip() or None),
        scan=_to_int(row.get("scan")),
        track=_to_int(row.get("track")),
        version=(str(row.get("version")).strip() or None),
        fire_type=(_to_int(fire_type) if fire_type is not None else None),
        is_agriculture=(None if fire_type is None else _to_int(fire_type) == 1),
    )

    stats.parsed += 1
    stats.satellites[satellite] = stats.satellites.get(satellite, 0) + 1
    stats.confidence_dist[confidence] = stats.confidence_dist.get(confidence, 0) + 1
    return record


def load_csv(path: str | Path, encoding: str = "utf-8-sig") -> tuple[list[FireRecord], LoadStats]:
    """加载并归一化 FIRMS CSV。

    FIRMS 的 CSV 常带 BOM，所以默认用 utf-8-sig。
    """
    stats = LoadStats()
    records: list[FireRecord] = []

    with Path(path).open("r", encoding=encoding, newline="") as fh:
        reader = csv.DictReader(fh)
        for row in reader:
            stats.total_rows += 1
            record = normalize_row(row, stats)
            if record is not None:
                records.append(record)

    return records, stats


def write_csv(records: Iterable[FireRecord], path: str | Path) -> int:
    """写出归一化结果。返回写入行数。"""
    records = list(records)
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)

    fields = list(FireRecord.__dataclass_fields__.keys())
    with path.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=fields)
        writer.writeheader()
        for record in records:
            writer.writerow(record.to_dict())

    return len(records)


def read_processed_csv(path: str | Path) -> list[FireRecord]:
    """读回归一化后的 CSV。"""
    records: list[FireRecord] = []
    with Path(path).open("r", encoding="utf-8", newline="") as fh:
        for row in csv.DictReader(fh):
            data: dict[str, Any] = {}
            for key, value in row.items():
                if value in ("", None):
                    continue
                if key in ("lat", "lon", "confidence_score", "frp", "bright_ti4",
                           "bright_ti5", "risk_score"):
                    data[key] = _to_float(value)
                elif key in ("resolution_m", "scan", "track", "cluster_id",
                             "is_fixed_source", "in_forest"):
                    data[key] = _to_int(value)
                else:
                    data[key] = value
            records.append(FireRecord.from_dict(data))
    return records


# --------------------------------------------------------------------------
# 下载
# --------------------------------------------------------------------------

# 免密钥的 24h 全局 CSV（NOAA-20 VIIRS 375m Collection 2 NRT）
FIRMS_24H_URL = (
    "https://firms.modaps.eosdis.nasa.gov/data/active_fire/noaa-20-viirs-c2/csv/"
    "J1_VIIRS_C2_Global_24h.csv"
)

# Area API（需 MAP_KEY）：{MAP_KEY}/{SOURCE}/{BBOX}/{DAYS}
FIRMS_AREA_API = "https://firms.modaps.eosdis.nasa.gov/api/area/csv/{key}/{source}/{bbox}/{days}"


def build_area_url(map_key: str, bbox: tuple[float, float, float, float],
                   days: int = 1, source: str = "VIIRS_NOAA20_NRT",
                   date: Optional[str] = None) -> str:
    """构造 Area API URL。

    bbox = (lon_min, lat_min, lon_max, lat_max)
    date 形如 2024-07-01（历史回溯时必填，否则只返回最近几天）
    """
    lon_min, lat_min, lon_max, lat_max = bbox
    url = FIRMS_AREA_API.format(
        key=map_key.strip(),
        source=source,
        bbox=f"{lon_min},{lat_min},{lon_max},{lat_max}",
        days=days,
    )
    if date:
        url += f"/{date}"
    return url


def download_csv(url: str, dest: str | Path, timeout: int = 120) -> Path:
    """下载 CSV 到本地。用标准库 urllib，不引入 requests 依赖。"""
    import urllib.request

    dest = Path(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)

    request = urllib.request.Request(url, headers={"User-Agent": "forest-alert/0.1"})
    with urllib.request.urlopen(request, timeout=timeout) as resp:
        content = resp.read()

    dest.write_bytes(content)
    return dest


def filter_bbox(records: list[FireRecord], bbox: tuple[float, float, float, float]) -> list[FireRecord]:
    """按外接矩形过滤。"""
    lon_min, lat_min, lon_max, lat_max = bbox
    return [
        r for r in records
        if lon_min <= r.lon <= lon_max and lat_min <= r.lat <= lat_max
    ]
