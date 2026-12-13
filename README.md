# ForestAlert · 森林火情监测预警辅助系统

> 林业信息工程课程设计
> 把 NASA 卫星热异常点，加工成**可核查、可追溯、可派工**的森林火情。

**当前阶段**：P1 需求与设计（已完成）→ P2 数据层

| 层 | 技术选型 | 状态 |
|---|---|---|
| Agent 编排 | 自研 Agent Runtime（消息总线 / 工具注册表 / 多轮 tool-calling / Trace） | ✅ 复用 |
| 数据接入 | NASA FIRMS + Global Forest Watch + ESA WorldCover | ⬜ P2 |
| 空间计算 | 纯 Python（点在多边形内 / haversine 距离） | ⬜ P2 |
| 判别与分级 | 伪火点三级过滤 + 四因子风险模型 | ⬜ P3 |
| 验证 | 与 GFW 官方火烧林损交叉比对 + 消融实验 | ⬜ P4 |
| 前端 | Leaflet 地图 + 判定依据面板（静态页 · GitHub Pages） | ⬜ P6 |

---

## 这是什么问题

**FIRMS 记录的是"地表热异常"，不是"森林火情"。**

一条热异常记录可能是森林过火，也可能是秸秆焚烧、垃圾焚烧、天然气井排热。
如果直接推给护林员，误报率会高到系统不可用。

本系统做的是：**把热异常加工成森林火情，并给出每一条的判定依据。**

```
NASA FIRMS 热异常点
        ↓
① 固定热源识别    30 天内反复出现 + FRP 稳定 → 排除
② 重复检出合并    多星多次过境检出的同一事件 → 聚为一个
③ 林地空间判定    不落在林地内 → 排除
        ↓
四因子风险分级    置信度 · FRP · 位置敏感度 · 时段
        ↓
核查任务 + 判定依据（可追溯到每个因子的具体值）
```

---

## 文档

| 文档 | 内容 |
|---|---|
| **[01_需求分析与系统设计](docs/01_需求分析与系统设计.md)** | 问题定义 · 数据方案 · 架构 · 算法 · 功能清单 · 指标定义 · 技术选型 · 风险 |
| **[02_数据字段规范](docs/02_数据字段规范.md)** | 4 种 FIRMS schema 差异 · 内部统一格式 · 匹配规则 · 固定热源库格式 |
| **[03_验证方案](docs/03_验证方案.md)** | 三层验证设计 · 与 GFW 交叉比对 · 消融实验 · 局限说明 |
| [04_开发任务清单](docs/04_开发任务清单.md) | 分阶段任务与提交节奏 |

---

## 快速开始

```bash
git clone https://github.com/lll1123-AKF/forest-alert.git
cd forest-alert
python -m venv .venv
source .venv/Scripts/activate
pip install -r requirements.txt
```

**Windows**：`.venv\Scripts\Activate.ps1`

---

## 数据来源

| 数据源 | 用途 | 密钥 |
|---|---|---|
| [NASA FIRMS](https://firms.modaps.eosdis.nasa.gov/) | 主数据源 · 全球热异常 | 24h CSV 免密钥；Area API 需 MAP_KEY |
| [Global Forest Watch](https://globalforestwatch.org/help/developers/guides/) | **验证基准** · 火烧林损官方产品 | 需 API Key |
| ESA WorldCover | 地表覆盖 / 林地判定 | 免密钥 |

引用需遵循各数据源的使用政策。

---

## 项目关系说明

本项目的 **Agent Runtime 层**（消息总线、工具注册表、多轮 tool-calling 循环、
上下文构建、会话记忆、定时调度、Trace 回放）复用自主开发的 Agent 框架项目
**deadline-bot**（MIT License），本项目是该框架在林业火情场景下的垂直应用。

数据层、判别层、空间计算、验证层与前端均为本项目独立实现。

---

## 许可

MIT
