# GFW API Key 获取与使用

> 这是 P4 验证层的**唯一外部依赖**。拿不到 key，交叉比对验证就做不了。

---

## 一、四步流程

```
① 注册账号  →  ② 设密码  →  ③ 换 Bearer Token  →  ④ 建 API Key
   （已有）      （已完成）      POST /auth/token      POST /auth/apikey
```

### ① 注册账号

**https://www.globalforestwatch.org/my-gfw** → 点 **"Sign up!"**

⚠️ **必须用邮箱 + 密码注册**，不能直接用 Google / 微信等社交账号登录。
如果你的账号是社交登录注册的，需要**另建一个邮箱密码账号**。

### ② 设密码

注册后 Okta 会发一封设密码邮件。**设完密码账号才能用于 API 认证**。

### ③ 换 Bearer Token

```powershell
$tokenResp = curl.exe -s -X POST "https://data-api.globalforestwatch.org/auth/token" -H "Content-Type: application/x-www-form-urlencoded" --data-urlencode "username=你的邮箱" --data-urlencode "password=你的密码"
$tokenResp
```

成功返回：
```json
{"data":[{"access_token":"ey2923...","token_type":"bearer"}],"status":"success"}
```

取出来：
```powershell
$token = ($tokenResp | ConvertFrom-Json).data[0].access_token
```

### ④ 建 API Key

**这一步必须用 `Invoke-RestMethod`，不能用 `curl.exe` 传 JSON。**

原因：PowerShell 5.1 把 `$keyBody` 传给 `curl.exe` 时会吃掉双引号，
服务端收到 `{alias:forest-alert,...}` 这样的非法 JSON，返回：

```
{"status":"failed","message":[{"type":"json_invalid",...,
  "ctx":{"error":"Expecting property name enclosed in double quotes"}}]}
```

这是 **PowerShell 引号转义问题，与你的账号无关**。已实测确认：
- JSON 格式正确 + token 无效 → HTTP 401 `Unauthorized access`
- JSON 被破坏 → HTTP 422 `json_invalid`

正确写法：

```powershell
$body = @{
    alias = 'forest-alert'
    email = '你的邮箱'
    organization = 'Personal'
    domains = @()
} | ConvertTo-Json

$resp = Invoke-RestMethod -Method Post -Uri 'https://data-api.globalforestwatch.org/auth/apikey' -Headers @{ 'Authorization' = "Bearer $token" } -ContentType 'application/json' -Body $body

$resp | ConvertTo-Json -Depth 5
```

**备用方案**（写文件，彻底绕开引号问题）：
```powershell
$body | Out-File -FilePath keybody.json -Encoding utf8
curl.exe -s -X POST "https://data-api.globalforestwatch.org/auth/apikey" -H "Authorization: Bearer $token" -H "Content-Type: application/json" --data-binary "@keybody.json"
```

### ⑤ 取 key 并填入 .env

```powershell
$apiKey = $resp.data[0].api_key
$apiKey
```

```powershell
cd D:\workboddy\2026-11-17-17-29-29\forest-alert
notepad .env
```

把 `GFW_API_KEY=` 后面填上这串 key，保存。

```powershell
cls        # 清屏，密码和 token 都留在历史里
```

---

## 二、key 的关键属性

| 项 | 值 |
|---|---|
| 有效期 | **1 年**（响应里的 `expires_on` 字段有准确到期时间） |
| 存放位置 | 只能在 `.env`（已配 `.gitignore`，不会提交 GitHub） |
| 使用方式 | 请求头 `x-api-key: <YOUR_API_KEY>` |
| `domains` | 命令行脚本填 `[]`（不限域名） |

⚠️ **api_key 有效期一年，绝不能出现在截图、聊天或提交的文件里。**
access_token 短期有效，风险有限；api_key 才是要保护的那个。

---

## 三、验证 key 是否可用

```powershell
curl.exe -s "https://data-api.globalforestwatch.org/dataset/umd_tree_cover_loss_from_fires/latest/query/json?sql=SELECT%20*%20FROM%20data" -H "x-api-key: $apiKey"
```

返回 JSON 数据即为正常。若返回：
```json
{"status":"failed","message":"Request is missing valid API key..."}
```
说明 key 没填对或没生效。

---

## 四、项目内置的下载脚本

key 填好后，直接用：

```powershell
python scripts/fetch_gfw.py
python scripts/fetch_gfw.py --dataset umd_modis_burned_areas    # 换对照基准
python scripts/fetch_gfw.py --bbox 97.5 21.0 106.2 29.0 --limit 500
```

脚本会：
1. 从 `.env` 读 `GFW_API_KEY`（读不到会明确提示）
2. 用 `ST_Intersects` + `ST_GeomFromText` 构造空间过滤的 SQL
3. 保存到 `data/raw/gfw_<dataset>.json`
4. 打印首条记录的字段，便于确认数据结构

---

## 五、候选基准数据集

实测自 `GET /datasets`（共 382 个数据集），筛出三个与"火"相关的：

| dataset id | 标题 | 分辨率 | 在本项目中的角色 |
|---|---|---|---|
| **`umd_tree_cover_loss_from_fires`** | 树冠损失-火灾（UMD） | **30m** | **主基准**：只在林地造成的树冠损失，与判据 3 严格对应 |
| `umd_modis_burned_areas` | 全球烧毁面积（UMD） | 500m | 对照基准：含草地等非林地火，检验系统是否过度报警 |
| `nasa_viirs_fire_alerts` | VIIRS 火情告警 | 375m | **仅作参照**：与 FIRMS 同源，不构成独立验证 |

**为什么必须是 UMD 而不是 NASA 的**：
FIRMS 是被动红外热异常探测（瞬时、375m），UMD 是光学影像时序分析（累积、30m），
两者物理原理完全不同 → 结论一致时才可信。
如果拿 `nasa_viirs_fire_alerts` 当基准，等于用 FIRMS 验证 FIRMS，循环论证。

---

## 六、已实测的端点连通性

| 端点 | 无凭据时的返回 | 说明 |
|---|---|---|
| `GET /datasets` | 200，返回 382 个数据集 | 端点正常 |
| `POST /auth/token` | 401 `Authentication failed` | 端点正常 |
| `POST /auth/apikey` | 422 `json_invalid`（JSON 被破坏时） | 端点正常 |

三个端点都活着，问题只在于凭据与引号格式。

---

## 七、相关引用规范

GFW / Global Nature Watch 数据集**各有各的许可**，使用前需查看对应数据集元数据里的
`license` 与 `citation` 字段。`umd_tree_cover_loss_from_fires` 一般为 CC BY 4.0。

课程设计报告里引用数据时，需同时注明：
> Global Forest Watch / Global Nature Watch, UMD Tree Cover Loss from Fires
