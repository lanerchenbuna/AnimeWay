# 东京精选第二轮扩展审查记录（2026-12-18）

本批在第一轮（[2026-09-30 审查记录](pilot-expansion-20260930.md)）8 部作品、91 个地点的基础上，按[数据范围与扩展准入](data-scope.md)规则对仓库 `animeway.sqlite3`（2026-07-24 快照）中的高需求作品执行第二轮逐点行政归属、公共可达性与重复点归并审查。

原有 8 部作品与 91 个地点（含 2026-09-30 批次的 21 个地点）保持原 ID 与原属性不改写。本批新增 **8 部作品、4 个东京片区、29 个现实公共地点（由 58 条上游记录归并，含 3 处跨作品共址地标）以及 8 条原型短手册**。扩展后东京精选总量为：**16 部作品、120 个归并地点、161 条场景关联、15 条短手册**（161 条上游映射与东京初筛框索引 100% 逐条对应）。

## 逐部审查与准入统计

| 新增作品（Bangumi ID） | 框内候选记录 | 行政与边界排除重点 | 本批纳入记录 | 涉及现实地点 | 新增原型短手册 | 代表性官方参照 |
|---|---:|---|---:|---:|---|---|
| 《秒速5厘米》（927） | 103 | 排除埼玉县武藏浦和站／户田站／第一硝子工场及站台闸内、车厢点 | 8 | 4（含 1 处与《铃芽之旅》共址） | `route-sangubashi-yoyogi-hachiman`、`route-ochanomizu-hijiribashi`（共线） | [涩谷区设施](https://www.city.shibuya.tokyo.jp/)、[小田急电铁](https://www.odakyu.jp/)、[千代田区桥梁公园](https://www.city.chiyoda.lg.jp/shisetsu/koen/017.html) |
| 《言叶之庭》（58949） | 73 | 归并日本庭园同凉亭／紫藤棚多机位重复点，排除列车区间与站台闸内点 | 8 | 4 | `route-shinjuku-gyoen-garden` | [环境省 新宿御苑指南](https://www.env.go.jp/garden/shinjukugyoen/index.html) |
| 《四月是你的谎言》（100444） | 60 | 排除埼玉县川口站／川口音乐厅、小平市框缘点、中小学校园、医院、闭店点及私宅街 | 7 | 4（含 1 处与《GIRLS BAND CRY》共址） | `route-nerima-shakujii-parks` | [东京都公园协会 石神井公园](https://www.tokyo-park.or.jp/park/shakujii/index.html)、[练马区公园指南](https://www.city.nerima.tokyo.jp/shisetsu/koen/index.html) |
| 《命运石之门》（10380） | 50 | 排除已闭店商户（液晶工房）、小学、私有办公楼内部及非开放屋顶 | 8 | 4 | `route-akihabara-steinsgate` | [千代田区立芳林公园](https://www.city.chiyoda.lg.jp/shisetsu/koen/017.html)、[JR东日本](https://www.jreast.co.jp/) |
| 《莉可丽丝》（364450） | 43 | 排除全部带 `【終了】` 的期间限定快闪点及警察署设施，归并锦糸公园重复标点 | 9 | 4 | `route-sumida-kinshicho-oshiage` | [墨田区锦糸公园／隅田公园](https://www.city.sumida.lg.jp/shisetsu_info/koen/kunai_park_annai/sumida_park/kinshi.html)、[东京晴空街道](https://www.tokyo-solamachi.jp/) |
| 《GIRLS BAND CRY》（431767） | 170 | 上游主城市全标“川崎市”；逐点核查剔除多摩川以南神奈川县川崎市／横滨市百余条记录及场馆后台、闸内点，仅保留东京都内公共地点 | 6 | 5（含 2 处跨作品共址） | `route-kitanomaru-budokan`（共线） | [环境省 北之丸公园](https://www.env.go.jp/garden/kokyogaien/2_guide/kitanomaru_area.html)、[世田谷区](https://www.city.setagaya.lg.jp/)、[涩谷区](https://www.city.shibuya.tokyo.jp/) |
| 《BanG Dream! Ave Mujica》（454684） | 79 | 排除埼玉县西川口 Livehouse、成城住宅番地及车厢内部点 | 8 | 4（含 1 处与《GIRLS BAND CRY》共址） | `route-ikebukuro-chitose-tram`、`route-kitanomaru-budokan`（共线） | [环境省 北之丸公园](https://www.env.go.jp/garden/kokyogaien/2_guide/kitanomaru_area.html)、[东京都交通局](https://www.kotsu.metro.tokyo.jp/)、[丰岛区](https://www.city.toshima.lg.jp/) |
| 《铃芽之旅》（362577） | 44 | 排除首都高速隧道入口／神田桥收费站等机动车专用道与列车车厢点 | 4 | 3（含 1 处与《秒速5厘米》共址） | `route-ochanomizu-hijiribashi`（共线） | [千代田区设施](https://www.city.chiyoda.lg.jp/shisetsu/koen/017.html)、[文京区立元町公园](https://www.city.bunkyo.lg.jp/b035/p004721.html) |

## 跨作品共址归并说明

本批有 3 处现实公共设施同时承载两部新增作品的上游记录，均归并为单一 `location_id`（逐部“涉及现实地点”相加为 32，去重后全局新增现实地点为 **29** 个）：

1. **`loc-tokyo-hijiribashi`（聖橋）**：关联《秒速5厘米》1 条与《铃芽之旅》1 条记录。
2. **`loc-tokyo-nippon-budokan-front`（北の丸公園 日本武道館外公共区域）**：关联《GIRLS BAND CRY》2 条与《BanG Dream! Ave Mujica》2 条记录。
3. **`loc-tokyo-shakujii-park`（都立石神井公園）**：关联《四月是你的谎言》2 条与《GIRLS BAND CRY》1 条记录。

## 访问、交通与发布边界

- **状态诚实标记**：所有新增地点 `access.status = "unknown"`、`hours = null`、`fees = null`；新宿御苑明确标注为环境省收费国民公园（有开闭园时刻与周休日），参宫桥 1 号踏切与都电千登世桥周边明确提示严禁侵入轨行区。
- **场景与图片权利**：所有新增场景 `match_status = "community_reported"`、`media.display_allowed = false`，不推测未知集数或时间码，不嵌入或打包上游截图。
- **原型路线约束**：新增 8 条短手册均为 `status = "prototype"`，`content_ready`、`field_verified`、`user_validated` 均为 `false`，站间 `duration_min` 均为 `null`。可作为个人 Trip 草案编辑、保存、导出与跨设备迁移，但不宣称已完成东京现场实测验收。

复算盘点命令：

```bash
.venv/bin/python -m scripts.audit_data_scope --write-inventory
```
