# 架构与数据边界

AnimeWay 是一个 Streamlit 应用。公开作品与地点资料、个人行程和旅行记录分开存储。当前可规划范围是东京精选 1—3 日；全库索引用于发现，不会自动成为可信的 Trip 地点。

## 模块职责

| 路径 | 职责 |
|---|---|
| `app.py` | 初始化公开检索、私人身份和三个顶层入口；只做页面编排 |
| `core/dialogue.py`、`core/agent.py` | UI／CLI 统一对话入口；本地发现与受配额约束的 AI 路书、问答分流 |
| `core/agent_contracts.py`、`core/agent_tools.py` | 严格工具参数、结果、白名单与业务适配；身份／授权只由可信调用方注入 |
| `core/ai_service.py`、`core/service_errors.py` | 统一模型额度、输入预算、提供方错误与服务错误契约 |
| `core/agent_runtime.py`、`core/agent_context.py` | 有预算的原生工具循环、当前 Trip 绑定、提案与最小模型上下文 |
| `core/agent_store.py` | owner 隔离的持久对话、任务、提案、租约和幂等收据 |
| `core/journey.py`、`journey_store.py`、`journey_providers.py` | 私人实际起点、来源新鲜度、交通准入、剩余评估、受控查询与现场幂等事件 |
| `core/after_trip.py`、`travelogue_store.py`、`components/after_trip.py` | 当前确认回顾、游记提案与私人草稿、受控公开投影、再次发现及下一次 Trip |
| `components/journey_assistant.py`、`assets/journey/` | 明确确认实际起点、来源刷新和手机单项待同步记录 |
| `components/agent_workspace.py` | 持久对话、当前行程、方案／修改卡片与恢复入口 |
| `components/` | 表单、预览、地图、旧资料核对和当天操作；消费 `core` 返回的结果 |
| `core/trip.py` | 唯一 Trip 计划结构、编辑规则、日程评估和执行事件语义 |
| `core/trip_transport.py` | 统一交通段结果、估算依据、未知值与过期判断 |
| `core/trip_store.py` | 私人草案、已保存 Trip、版本和当天事件的持久化 |
| `core/trip_adoption.py` | 旧清单逐项审查、转换和差异核对 |
| `core/private_store.py`、`core/journal_store.py` | 匿名身份、旧资料兼容、备份、记录与分享存储 |
| `core/map_*`、`core/public_snapshot.py` | 公开地图索引查询与快照选择 |
| `data_factory/` | 公开数据抓取、规范化、索引和离线快照构建；不接触私人 Trip |
| `scripts/` | 维护者显式执行的审核和只读审计命令 |
| `assets/` | 样式、地图和浏览器身份组件 |
| `tests/` | 按交通、草案、当天操作与旧资料兼容组织的回归用例 |

`core` 不依赖 Streamlit 页面。页面不另算交通时间、费用或行程可行性；同一份计划在草案预览、保存详情和当天清单中调用 `evaluate()`。AI 负责解释需求、选择候选地点和提出编辑操作；AI 输出仍须经过同一计划校验及评估。

Agent 改造按[开发阶段](agent-development.md)推进。前四阶段已实现接口基础、东京规划 MVP、出行中协助与[出行后闭环](after-trip.md)；现有 21 个业务工具，模型获得 17 个查询／提案工具。第四阶段新增 `get_trip_history / propose_travelogue / get_trip_media / get_rediscovery`；`save_travelogue` 只由可信采用动作执行。联网刷新、定位、现场事件、照片权利、发布与撤下不授予模型。写入由用户采用或明确保存授权，ID 和 revision 在服务器绑定，模型参数不能设置 owner、token 或授权。

`AgentStore` 使用独立 `agent_schema=1`，不改变基础 `user_version=2`。`PrivateStore.atomic()` 用 ContextVar 在同路径、同执行上下文复用事务，嵌套 Store 调用使用 savepoint；业务写入、工具收据与对应状态在一次提交中完成。模型与网络调用在事务外进行，任务通过 60 秒租约串行处理同一会话。任务 checkpoint 与 Trip 规划历史分别保存，恢复不能抹掉到访事件。

## 一份 Trip 的生命周期

```text
作品、日期、交通偏好 / 地图、手册、背包选点
              ↓
          Trip 计划草案
              ↓ evaluate(plan, catalog)
          预览与人工编辑
              ↓ 用户明确保存
          同 ID 已保存 Trip
              ↓ 用户开始当天模式
          到访 / 跳过 / 关闭等事件
              ↓ evaluate(plan, catalog, events)
          剩余行程与旅行记录
```

计划保存需求、日期、地点 ID、顺序、停留、交通默认方式及单段覆盖方式；草案自动暂存，明确保存后进入已保存 Trip。保存和重新打开不改变用户选择。执行事件与规划历史分开，跳过和打开外部导航都不算到访。重新评估使用当前公开地点资料；它会提示关闭或撤下，但不会私自删改计划。当前尚未持久化“保存时交通评估快照”，因此不能把重新打开后的评估当作历史查询结果。

## 交通与事实规则

- 用户可选步行为主或公共交通为主；单段覆盖需人工指定，默认方式变化不会清除单段设置。
- 短途步行仅是带规则版本的直线距离估算；超过支持距离保持未知。
- 已实现 NAVITIME 铁路参考适配，但当前没有真实提供方验收。未准入时不参与抵达计算；准入后也保留未知的移动／等待拆分、站内步行及完整费用，时刻表不代表实时运行。详细准入与降级见[出行中协助](journey-assistance.md)。
- 地点关闭、撤下或不在东京精选范围时停止将其作为可用新 Trip 地点。旧手册保存的内容仍可查看，转换时以当前资料与历史原值逐项对照。
- 外部地图链接仅帮助导航；打开链接不会验证交通结果，也不会自动写入到访。
- 当天现场时间只在所选日期为当前东京日期时自动填写；其他日期需人工输入。早于计划开始或已有事件的时间拒绝写入，不自动改为计划时刻。
- 用户确认实际起点后，`JourneyService` 向同一 `evaluate()` 注入独立上下文；计划与执行前缀不变。实际起点 30 分钟／新事件后失效，交通资料按端点、时刻、事实版本、准入记录和有效期匹配。
- 现场修改提案绑定上下文版本及来源新鲜度；更换起点或资料过期使旧提案失效。模型投影剔除两端坐标，天气与官方网页仅返回新鲜缓存，不晋升为开放许可。

现场事件经 `JourneyStore.event()` 检查具体站点、revision 与请求签名，将业务和收据原子提交。手机单项队列保存到原浏览器，在线使用原 request_id 重放；冲突不自动更换站点。查询额度预留和旧缓存清理先提交，HTTP 在事务外进行，迟到响应不能覆盖新现场版本。三类来源共用身份每日 20 次、实例每日 200 次，单类型 30 秒冷却。

## 私人数据与旧资料

第四阶段游记依据当前确认足迹和 Trip 显式 visit；足迹撤销／删除优先于不可改写的原日志。正文只选／排事实，由程序生成，不采用模型自由经历文字；实际停留只用足迹中的用户输入。游记与来源 fingerprint 绑定，失效稿保留私人历史，公开读取暂停。手机、地图和导航不推断到访。

私人游记采用复用 Agent proposal／receipt 的原子事务，保留当前 Trip 绑定；发布采用独立 owner 请求收据与具体投影，重复发布或撤下后重放不再次公开。公开投影仅含已选择确认地点与本人允许照片，去除具体日期、时刻、住宿、私人感想和内部 ID；标题由用户核对。分享复制在事务内复核当前有效性，只生成新的筹备 Trip，无执行事件。

私人数据默认位于 `.animeway/private.sqlite3`，不进入 Git。匿名身份凭据在浏览器端，数据库只存摘要。`TripStore` 继承 `PrivateStore`，用户 JSON 备份不含身份凭据；未保存草案不包含在用户备份中，跨浏览器前应先保存。

旧格式手册副本不再新建或编辑；旧备份导入是恢复历史数据的兼容入口。模板和旧清单通过 `trip_adoption` 建立个人 Trip 草案。转换前列明全部原始项、缺失或重复原因、当前事实变化及未进入的项；写入前核对顺序、必去属性和停留时长。`scripts/audit_legacy_trips.py` 只读汇总现有旧副本，不输出私人内容。完整备份、升级与回退见[部署与维护](operations.md)。

## 公开数据

`knowledge_base/raw/` 是上游数据来源，`knowledge_base/pilot/tokyo.json` 是东京精选编辑资料，`knowledge_base/animeway.sqlite3` 与 `knowledge_base/index.json` 是仓库内运行所需的公开索引。线上刷新先生成候选，再审核来源、撤下、图片许可及数量变化，最后发布不可变成对快照；应用运行时不自动爬取。构建与回退命令见[部署与维护](operations.md)。
