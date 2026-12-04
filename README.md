# 减仓一笔持仓后的尾部情景换组 · FastAPI 离线试算页

减掉一笔持仓（把该持仓在各情景的损失清零）后，组合“最坏的 5% 情景”可能换一批。
本项目提供一个**完全离线**的 FastAPI 单页工作台：上传合成 CSV 后，可反复选择
任意一笔持仓试算清零，页面给出原组合/减仓组合两组尾部加权均值、所选持仓按
**原尾部权重**算出的贡献、以及新进入/退出尾部的情景，并支持更正单个情景权重、
权重版本管理与旧版结果标记。

- 后端：FastAPI + 有理数精确计算（`fractions.Fraction`，计算链路不做任何提前舍入）
- 前端：原生 HTML/CSS/JS（无 CDN、无构建步骤、无外部网络请求）
- 部署：Dockerfile + Docker Compose，内置合成样例 `sample/synthetic_portfolio.csv`
- 规模上限：50,000 个情景、20 笔持仓（解析与试算均有校验，已实测 50k×20）

---

## 1. 快速启动

### 方式 A：Docker Compose（推荐）

```bash
docker compose up --build
# 打开 http://localhost:8000
```

容器启动后：

- 工作台：<http://localhost:8000>
- 健康检查：<http://localhost:8000/api/health>
- 内置样例 CSV：<http://localhost:8000/api/sample.csv>
- 页面上点击 **“载入内置合成样例”** 即可一键载入 112 情景 / 5 持仓的样例。

端口可在 `compose.yaml` 的 `ports` 中修改（默认 `8000:8000`）。

### 方式 B：本地直接运行（Python 3.11+）

```bash
python3 -m venv .venv
. .venv/bin/activate
pip install -r requirements.txt
uvicorn app.main:app --host 0.0.0.0 --port 8000
# 打开 http://localhost:8000
```

### 复现/重新生成合成样例

```bash
python3 scripts/make_sample.py   # 确定性重新生成 sample/synthetic_portfolio.csv
```

---

## 2. CSV 格式

首行表头，前三类列按位置/别名识别：

| 列 | 含义 | 要求 |
|---|---|---|
| 第 1 列 `scenario_id`（也识别 `id`/`情景编号`/`场景编号`） | 情景编号 | 非空、唯一 |
| 第 2 列 `weight`（也识别 `权重`/`w`） | 情景权重 | 正整数 |
| 其余每列 | 一笔持仓的损失，列名即持仓名（如 `H1`） | 整数**分**，可为负；最多 20 列、列名唯一 |

示例（即内置样例的开头）：

```csv
scenario_id,weight,H1,H2,H3,H4,H5
S001,100,10000,0,0,0,0
S005,100,9000,0,0,0,0
S009,100,-120,-80,-80,-40,-80
```

约束：数据行 ≤ 50,000；持仓列 ≤ 20；权重必须为正整数（拒绝 `1.5`、`0`、负数）；
损失为整数分（允许 `-35` 这类负值，表示收益）。非法行返回 400 并指明行号与列。

---

## 3. 计算口径（与需求逐条对应）

对每个情景 `s`：

- 原组合损失：`L_s = Σ_h loss[s,h]`（整数分）。
- 清零持仓 `k` 的减仓组合损失：`L′_s = L_s − loss[s,k]`（等价于该列置 0）。

两组**各自独立**执行同一尾部规则：

1. 按组合损失从高到低排序（同额按编号确定性排序）。
2. 总权重 `W = Σ w_s`，目标尾部权重 `T = W × 5% = W/20`。
3. 把损失相同的情景归为同额组。从高到低整组纳入：
   - 若纳入整组后仍不超过 `T`，整组全额计入（系数 `f=1`）；
   - 否则该组就是**临界同额组**：设此前已全额纳入权重 `A`、临界组原始权重合计 `B`，
     则组内每个情景按同一比例

     ```
     λ = (T − A) / B
     ```

     计入（`f = λ`），即“临界处同额的情景按原权重同比例计入”；
   - 若恰好在某同额组结束时累计等于 `T`，则该组 `λ=1` 全额计入，无折减。
4. 尾部加权均值（单位：分/单位权重）：

   ```
   μ = Σ_s f_s · w_s · L_s / T
   ```

   构造上恒有 `Σ f_s·w_s = T`（服务端断言校验）。
5. 所选持仓 `k` 的贡献按**原尾部计入权重**计算：

   ```
   C_k = Σ_s f^原_s · w_s · loss[s,k] / T_原
   ```

   且 `Σ_k C_k = μ_原`（页面同时给出 `C_k/μ_原` 占比）。

所有 `λ`、均值、贡献均以 `Fraction` 精确运算；API 同时返回 `{num, den, text}`
精确值与仅用于展示的定宽小数串（页面的 ¥/分 显示是展示层四舍五入，不回灌计算）。

---

## 4. 页面操作与版本语义

1. **上传**：选择 CSV 点“上传并解析”，或直接点“载入内置合成样例”。
2. **选持仓试算**：持仓以 chips 列出，点击任一笔即发起清零试算；也可选中后点
   “试算清零所选持仓”，或结果区“用当前权重重算”。
3. **更正权重**：权重表分页（50 行/页，可按编号筛选），修改某个输入框后
   **回车或失焦提交**：校验为正整数才生效，否则还原并提示。每次提交（以及
   “恢复原始权重”）都会把权重版本号 `vN` 加一。
4. **同一版权重**：每次试算请求体携带发起时刻的完整权重数组快照
   （`weights`）与版本标签 `revision`；服务端对原组合与减仓组合使用
   **同一个数组**，并返回该数组的 SHA-256 `weights_signature` 与
   `request_weights_signature` 供核对。
5. **旧版结果**：结果与历史记录按其发起时的版本保存。权重一旦修改，
   当前查看的上次结果不会被清空，而是出现琥珀色“旧版结果”横幅；
   历史表中每条记录带 `当前版本 vN` / `旧版 · vN` 标记。
   即使旧请求的响应晚到，渲染时仍按记录自身版本与当前版本比较，
   一律标为旧版；点击任意历史行可回看该次完整结果。
6. **结果展示**：四张指标卡（原尾部均值、减仓尾部均值、差值 Δ、所选持仓原尾部贡献，
   均可展开精确分数）；原/减两组尾部明细表（截止损失、临界组、λ 精确分数、
   逐情景系数与计入权重，分页）；**新进入尾部**与**退出尾部**两张清单
   （含两边损失与系数，分页），以及“系数变化的保留情景”折叠表。

---

## 5. HTTP API 摘要

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/health` | 健康检查 |
| GET | `/api/sample.csv` | 内置合成样例下载 |
| POST | `/api/upload` | `multipart/form-data`，字段 `file`；返回 `dataset_id`、`ids`、`weights`、`holdings`、`total_weight` 等 |
| GET | `/api/datasets/{id}` | 数据集元信息 |
| POST | `/api/trial` | JSON：`{dataset_id, holding, weights?: int[], revision?: str, include_rows?: bool}` |

`/api/trial` 响应核心结构（节选）：

```json
{
  "revision": "v1",
  "weights_signature": "...",
  "request_weights_signature": "...",
  "original": {
    "total_weight": 2100,
    "target_weight": {"num": 105, "den": 1, "text": "105/1"},
    "cutoff_loss": 500,
    "boundary": {"loss": 500, "group_size": 2, "group_weight": 200,
                 "factor": {"num": 1, "den": 40, "text": "1/40"}, "partial": true},
    "mean_loss_cents": {"num": 20500, "den": 21, "text": "20500/21"},
    "mean_loss_yuan": {"num": 20500, "den": 2100, "text": "20500/2100"},
    "scenarios": [{"id": "A1", "loss": 1000, "weight": 100, "fn": 1, "fd": 1}, ...]
  },
  "reduced": { "...": "..." },
  "delta_mean_cents": {"num": "...", "den": "..."},
  "contribution": {"holding": "P",
                   "cents": {"num": "...", "den": "..."},
                   "yuan":  {...}, "share_percent": "..."},
  "diff": {"entered_count": 2, "exited_count": 0, "factor_changed_count": 1,
           "entered": [...], "exited": [...], "factor_changed": [...]}
}
```

错误：CSV/权重/持仓问题返回 400（中文 detail），未知数据集返回 404，
上传超过 64MB 返回 413。数据集保存在进程内存（最多保留 16 个，LRU 淘汰），重启清空。

---

## 6. 交付前核对：已实现 / 已验证 / 未完成

### 6.1 已实现

- FastAPI 应用（`app/main.py`）：页面与静态资源托管、健康检查、样例下载、
  上传解析校验、试算 API、内存数据集存储与错误码。
- 精确尾部引擎（`app/core.py`）：CSV 解析（中英文表头别名、BOM、严格整数）、
  同额组临界比例 `λ=(T−A)/B`、`Fraction` 全链路均值/贡献/差值、
  进出/系数变化 diff、精确分数与展示串序列化、权重 SHA-256 签名。
- 单页工作台（`app/static/index.html` + `styles.css` + `app.js`，零外部依赖）：
  上传/样例一键载入、持仓 chips 反复试算、权重分页更正与校验、
  版本徽标、旧版横幅、历史记录回看、晚到旧结果标记、全部表格分页/筛选、
  精确分数展开、响应式布局。
- 部署与样例：`Dockerfile`（python:3.12-slim + 健康检查）、`compose.yaml`、
  `requirements.txt`（与实测版本对齐）、`.dockerignore`、
  合成样例 `sample/synthetic_portfolio.csv`（112 情景 × 5 持仓，确定性生成器
  `scripts/make_sample.py`，内含构造好的临界同额结构）。
- 测试与核对脚本：`tests/test_core.py`（46 项纯标准库断言）、
  `tests/verify_e2e.py`（38 项 FastAPI TestClient/HTTP 级核对，含 50k×20 与
  50k 全同额极端用例）、`tests/frontend_smoke.mjs`（27 项 jsdom 真实 DOM
  流程冒烟，需 jsdom）、手工夹具 `tests/fixtures/critical_tie.csv`、
  `tests/fixtures/weight_swap.csv`。

### 6.2 已验证（本环境实际跑过）

1. **临界同额试跑**（`tests/fixtures/critical_tie.csv`，30 情景、W=3000、T=150）：
   最高组 H1（损失 1000、权重 100）全额；临界组 B1/B2（损失 900、合计权重 200）
   `λ=(150−100)/200=1/4`；计入权重合计精确等于 150；
   原尾部均值 `μ=145000/150=2900/3` 分；持仓 A 的原尾部贡献同为 `2900/3`（占比 100%）。
   清零 A 后全部 30 情景损失归零、统一 `λ=1/20`、均值 0；
   进出清单为 27 个 L 情景进入、0 退出、H1/B1/B2 系数变化。**46/46 核心断言通过。**
2. **改权重后尾部换组**（`tests/fixtures/weight_swap.csv`，13 情景）：
   原始权重 W=1300、T=65，原尾部仅 A1（损失 1000、权重 100）且 `λ=13/20`，均值 1000；
   仅把 C1 权重 `100→900` 后 W′=2100、T′=105，A1 变全额，
   临界组换成 B1/B2（损失 500）`λ=1/40`，尾部成员变为 `{A1,B1,B2}`，
   均值 `20500/21`；两版权重签名不同。**E2E 38/38 通过。**
3. **内置样例真实 HTTP 试跑**（本地 uvicorn `127.0.0.1:8000` + curl）：
   样例 W=11200、T=560；H1 原尾部为 S001–S008，`λ=2/5`，
   均值 `68000/7` 分（≈¥97.1429），H1 贡献占比 100%；清零 H1 后
   S001–S008 全部退出、6 个填充情景进入，减仓截止损失 5150。
   把 S009 权重 `100→5000` 后 W=16100、T=805，原临界组 S005–S008 转为全额、
   新临界移到损失 7581 的情景（`λ=1/20`，成员 9 个）——权重更正确实换组。
4. **前端真实 DOM 流程**（jsdom 加载运行中的站点，`node tests/frontend_smoke.mjs`）：
   一键载入样例→自动试算→指标/精确分数/系数 2/5/进出 6 与 8 全部渲染；
   更正 S001 权重后版本 v0→v1、旧版横幅与历史“旧版 · v0”标记出现且旧结果保留；
   点“用当前权重重算”后新记录为当前 v1、横幅消失；点历史 v0 行可回看并重现旧版横幅；
   权重表分页翻页正常。**27/27 通过；`node --check app/static/app.js` 通过。**
5. **规模与健壮性**：50,000×20 CSV（5.4MB）上传解析约 2.2s、单次双尾部试算约 0.75s
   （TestClient 口径）；50,000 情景损失全相同的最大同额组用例 `λ=1/20`、
   50k 成员全部比例计入（含响应序列化约 3.7s）；21 持仓、50001 情景、
   零/负权重、坏整数、长度不符、未知数据集/持仓等均正确返回 400/404。
6. **交付核对**：`git status`/`git diff --stat` 核对全部新增/修改文件；
   `compose.yaml` 通过 YAML 解析校验；页面与静态资源经真实 HTTP 200 返回。

复现命令：

```bash
python3 tests/test_core.py
PYTHONPATH=/tmp/pylibs python3 tests/verify_e2e.py   # 需 fastapi 等依赖
node --check app/static/app.js
# 另起服务后：
PYTHONPATH=/tmp/pylibs python3 -m uvicorn app.main:app --host 127.0.0.1 --port 8000 &
node tests/frontend_smoke.mjs
```

> 注：本沙箱内系统 Python 无 pip/venv 且**没有 docker CLI / daemon**，
> 因此 Docker Compose 的实际 `build/up` 未在本环境执行；
> 应用已用与 `requirements.txt` 对齐的依赖在 Python 3.11 下以 uvicorn 实跑验证
> （Docker 镜像基于 `python:3.12-slim`，依赖版本均有对应 wheel）。

### 6.3 未完成 / 已知限制

- **未在本沙箱实际运行 `docker compose up`**（环境无 Docker 运行时）；
  Compose/Dockerfile 已按标准写法提供并做了 YAML 校验，需在带 Docker 的环境
  执行一次 `docker compose up --build` 做最终冒烟。
- 数据集与试算状态仅在 FastAPI 进程内存（离线单用户工作台定位）；
  多进程/多 worker 下上传与试算需打到同一 worker（当前 Compose 为单 worker，
  与本场景匹配）；重启后需重新上传。
- 前端未做真实 Chromium/Playwright 浏览器截图级验证（沙箱无浏览器），
  以 jsdom DOM 流程冒烟 + 语法检查 + 真实 HTTP API 测试替代；
  复杂 CSS 布局（如窄屏）未做视觉回归。
- 权重输入按“提交（失焦/回车）”生成新版本；输入过程中未提交的内容不会进入
  快照（点击试算按钮会先同步提交当前聚焦输入）。
- 页面小数展示统一为四舍五入（元 4 位、分 2/6 位），精确值始终在
  指标卡“精确分数”折叠区与 API `num/den/text` 中保留。
