<div align="center">

<p><code>ANIME PILGRIMAGE NAVIGATOR · 聖地巡礼</code></p>

# AnimeWay · 二次元圣地巡礼

### 穿过次元壁，抵达故事发生的地方。

<img src="assets/images/animeway-hero.webp" width="100%" alt="AnimeWay 二次元圣地巡礼主视觉">

<br><br>

![Python 3.10–3.13](https://img.shields.io/badge/Python-3.10--3.13-68E1FD?style=flat-square&labelColor=111630)
![Streamlit](https://img.shields.io/badge/Streamlit-App-FF70A6?style=flat-square&labelColor=111630)
![Local search](https://img.shields.io/badge/Local_Search-No_AI_Key-69F0AE?style=flat-square&labelColor=111630)
![Code License](https://img.shields.io/badge/Code_License-MIT-9B7BFF?style=flat-square&labelColor=111630)

</div>

AnimeWay 将作品与地点发现、东京精选手册和个人 Trip 接成一条流程：**选作品与时间 → 查看草案 → 修改 → 保存 → 当天使用**。表单、自然语言路书、地图、手册与临时背包最终进入同一个 Trip 编辑器；交通和时间由同一套规则评估。

当前是东京试点，支持 1—3 日行程。短途步行仅给出带说明的估算；东京公交／铁路尚无已验收的在线路线提供方，时间与费用保持“待核查”。真实用户、手机设备和现场试走仍需验收，因此项目不标记为公开发布就绪。完整范围见[验证状态](docs/validation.md)。

全流程巡礼 Agent 改造的[开发阶段与验收记录](docs/agent-development.md)已建立。前四阶段已实现多轮规划与恢复、出行中协助、确认到访游记、分享撤下与再次规划；使用见[出行中协助](docs/journey-assistance.md)与[出行后闭环](docs/after-trip.md)。还剩第五阶段公开运行与内容扩展，真实模型、铁路和真机／现场验收仍需补齐。

[快速开始](#快速开始) · [界面预览](#界面预览) · [使用流程](#使用流程) · [数据范围与扩展准入](docs/data-scope.md) · [架构说明](docs/architecture.md) · [部署与维护](docs/operations.md)

## 界面预览

当前界面以「规划行程、探索地点、我的行程」为主入口。统一的字体、按钮与分组表单让规划过程更清楚；侧栏支持明亮／深色切换，API 配置可按需展开。

以下为 2026 年 11 月 7 日使用独立临时数据目录拍摄的真实运行画面。动图依次展示规划首页、需求表单、作品探索、作品手册、地点详情与行程列表。

<img src="docs/media/animeway-flow.gif" width="100%" alt="AnimeWay 新版规划、作品探索、地点详情和行程管理操作演示">

| 规划首页 | 作品探索 |
|---|---|
| ![新版规划首页，包含开始规划入口与东京精选范围](docs/media/agent-home.webp) | ![作品探索页的搜索筛选与两列作品卡片](docs/media/work-search.webp) |

| 分组需求表单 | 作品手册 |
|---|---|
| ![按旅行目标和节奏分组的巡礼需求表单](docs/media/planner-form.webp) | ![孤独摇滚作品手册与可追溯的场景记录](docs/media/place-list.webp) |

| 地点详情 | 我的行程 |
|---|---|
| ![地点详情中的访问说明、地图导航与场景来源](docs/media/place-detail.webp) | ![我的行程列表的入门空状态](docs/media/my-trips.webp) |

<img src="docs/media/dark-home.webp" width="100%" alt="AnimeWay 深色主题规划界面">

<p align="center"><img src="docs/media/mobile-home.webp" width="270" alt="390px 手机视口中的新版规划首页，主操作在首屏可见"><br><small>390px 浏览器视口实测无横向溢出；真实设备与现场使用仍待验收。</small></p>

截图采用项目已有的主视觉插画。作品与场景的来源、访问限制仍以页面说明为准；未经许可的上游场景图片不会在站内展示。

## 快速开始

需要 Python 3.10–3.13。推荐使用仓库锁文件：

```bash
uv sync --frozen
uv run streamlit run app.py
```

打开 `http://localhost:8501`。本地搜索、表单规划和 Trip 草案不需要 API Key；可在侧栏填写 DashScope / Qwen Key 启用 AI 路书。高德 Key 只用于旧搜索结果的可选地址补充，不参与 Trip 交通评估。应用不会自动读取 `.env` 文件。

没有 `uv` 时也可用 `requirements.txt` 安装依赖，但版本范围安装不保证与锁文件完全一致：

```bash
python -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
python -m streamlit run app.py
```

## 使用流程

1. 在「规划行程」选择「Agent 连续规划」或「表单规划」建立东京 1—3 日草案（旧版「一句话路书」折叠在底部「更多工具」中）。对话与当前 Trip 会持久保存。
2. 核对每天的地点、顺序、访问状态、步行估算及公共交通待核查项。可随时导出**自包含离线可打印 HTML 路书、Google Maps 图层（KML / CSV）或手机日历（`.ics`）**。
3. 草案会在当前私人身份下暂存；点击“保存到我的行程”后继续使用同一个 Trip ID。在「我的行程 → 跨设备迁移」中可生成 **10 分钟一次性加密迁移码** 或下载 **单文件全量归档包（`.animeway.json`）**，把已保存行程、未保存草案、私人游记与足迹照片一键带到手机。
4. 当天模式显示当前站、下一步和剩余交通，可确认实际起点、刷新天气或官方页面，使用弱网面板暂存现场操作。收到服务器回执才算保存；版本冲突需核对。打开外部导航不会自动记到访，到访、跳过与临时关闭由用户分别确认。
5. 在原 Agent 对话中整理已确认到访，采用为私人游记，进入照片／场景配对工作区；核对具体公开预览后分享或撤下。选择未访候选可再生成独立行程，原旅行保留。这些面板操作无需 AI Key。

「探索地点」提供地图、手册与临时背包。旧手册副本继续可读和导出，但不再新建或用于旧版当天模式；转换前会逐项列出可选、重复、缺失或关闭的地点，以及历史资料变化。背包只用于选点和建立个人 Trip 草案，不另算一条路线。愿望清单、旧资料和备份在「我的行程」的二级入口。

## 交通与数据边界

- 步行时间按直线距离 × 1.35、65 米／分钟估算，不代表真实街道路径；直线距离超过 5 公里时不提供确定步行时间。
- 选择公共交通时不会自动切成步行或驾车。用户可明确覆盖某一段交通方式；覆盖会随 Trip 保存、备份与恢复。
- 未知时间和票价不按零计算；前序时间未知时，后续抵达和完整结束时间也保持待核查。外部地图须由用户核对当前位置、路线和现场访问规则。
- 全库索引用于发现，不表示其中所有地点都已核验。可规划 Trip 只接收东京精选范围内当前可用的地点；关闭或撤下的历史选择保留并提示处理。
- AI 不得生成或改写坐标、交通分钟、费用、开放时间和到访事实。

## 数据与配置

私人数据默认写入 `.animeway/private.sqlite3`，该目录被 Git 忽略。匿名身份凭据保存在浏览器，服务端只存摘要；换设备或跨浏览器时，可在「我的行程 → 跨设备迁移」使用 **10 分钟一次性迁移码**（服务端仅存摘要与加密密文，使用一次即销毁）或下载 **全量归档包（`.animeway.json`，含已保存 Trip、未保存草案、私人游记、足迹与照片）**；旧版分开的 JSON 备份仍兼容导入。恢复后在目标设备创建独立副本，无后台自动同步。

连续规划的会话、任务与提案保存在同一私人数据库，用户 JSON 备份不包含这些执行状态。突然中断的任务可从页面恢复；租约最长一分钟，已提交的创建和保存不会重复执行。一次请求可能包含多次模型调用，默认每日额度与配置见[部署与维护](docs/operations.md)。

| 环境变量 | 用途 |
|---|---|
| `ANIMEWAY_DATA_DIR` | 私人数据库与反馈文件的持久目录 |
| `ANIMEWAY_SNAPSHOT_DIR` | 已校验的公开 JSON／SQLite 成对快照目录 |
| `ANIMEWAY_INDEX_DB` | 兼容旧全库检索索引路径 |
| `ANIMEWAY_MAP_ENABLED` | 设为 `0` 隐藏地图子入口，保留文字探索 |
| `ANIMEWAY_PUBLIC_URL` | 分享链接使用的站点根地址 |
| `DASHSCOPE_API_KEY` | 可选 AI 路书与建议 |
| `AMAP_API_KEY` | 旧搜索的可选地点地址补充 |
| `NAVITIME_RAPIDAPI_KEY` | 服务器可选铁路参考查询；未验收不进入抵达计算 |
| `ANIMEWAY_TRANSIT_ACCEPTANCE` | 实际部署的交通人工验收 JSON 路径 |
| `ANIMEWAY_WEATHER_ENABLED` | 非商业试点设 `1` 启用东京区域天气；默认关闭 |

服务部署、完整备份、索引刷新与回退、AI 配额、审核命令见[部署与维护](docs/operations.md)。

## 项目结构与检查

`app.py` 负责页面编排；`components/` 实现 Streamlit 界面；`core/` 保存 Trip、交通、资料核对和持久化规则；`data_factory/` 构建公开索引；`knowledge_base/` 保存公开索引与东京精选内容；`scripts/` 是维护者命令；`assets/` 是样式和浏览器组件；`tests/` 按业务行为组织回归测试。各模块的数据边界见[架构说明](docs/architecture.md)。

```bash
uv sync --frozen --group dev
uv run ruff check .
uv run mypy
uv run python -m unittest discover -s tests -v
node tests/journey_browser_test.cjs
uv run python -m data_factory.release --root /tmp/animeway-public-snapshots --offline
```

CI 还检查锁文件、模块编译和浏览器脚本语法。当前验收结果与剩余现场任务见[验证状态](docs/validation.md)。

## 数据来源与许可

项目代码采用 [MIT License](LICENSE)。仓库的运行用公开数据、作品资料、封面、场景图和地图服务分别受原来源条款约束，不因代码开源而自动适用 MIT。全库数据来源包括 [Bangumi](https://bgm.tv/) 与 [Anitabi](https://anitabi.cn/)；来源登记见[原始数据说明](knowledge_base/raw/README.md)，东京精选结构见[东京内容说明](knowledge_base/pilot/README.md)。Anitabi [开放 API 文档](https://navi.anitabi.cn/docs/api/)列有数据使用和署名要求。未取得展示依据的场景图片仅链接到来源，不打包进仓库。出发前请核对官方信息，并尊重居民、店铺及拍摄规则。

**English / 日本語:** AnimeWay is a Tokyo pilot for one editable pilgrimage Trip, with local place discovery, optional Qwen planning, private journals and route sharing. Walking times are estimates; transit time and fare remain unverified. / AnimeWay は東京向けの巡礼 Trip 試作版です。徒歩時間は推定、公共交通の時間と運賃は要確認です。編集画面は主に中国語です。
