# 市政井盖代件到货订阅接口约定

## 查询

请求使用 JSON 对象。`request_id` 在同一读者下唯一，完全相同的重试读取已签发回执。`subject` 关联同一次业务，`text` 是原始查询。`district`、`category` 可限制地区与承载等级，`span_mm` 描述请求规格。`amount` 与 `limit` 为正整数。`from_request` 关联本读者同一业务的前序回执。

`at` 是 UTC Unix 秒，可省略。目录、词典和观测取当时版本。历史请求仍需通过现在的授权和禁令。目录条目、关闭令和有效期均使用 `[opens, closes)`。

## 目录与限制

一个目录条目由 `identifier`、`title`、`detail`、`source`、`district`、`category`、`tags`、`audience`、`opens`、`closes`、`capacity`、`span_mm`、`quality`、`fallback`、`flags` 和 `partner` 给出。`sequence` 为来源端单调游标，`upsert` 替换条目，`withdraw` 保留游标并移出当前目录。`fallback` 的单位为 h，在没有可用观测时使用。井框跨度与承载标识需要供应商双重核验。

`POST /api/admin/stage` 使用 `draft, expected_generation, changes` 准备增量，`publish` 使用 `draft, effective_at` 签发，`restore` 使用 `target_generation, expected_generation, effective_at` 恢复旧内容并保留当前游标。相同编号和版本的相同操作可重试，提交到旧世代会得到 409。`restrictions` 用 `rules` 全量替换现行限制，包含 `kind, selector, subject, opens, closes, reason`。授权的 `subject` 为 `principal:role`，角色须出现在条目 `audience`。

## 检索与在线特征

主通道采用BM25 倒排，只统计可见且通过准入的目录。第二候选来源为 `part_tokens`。系统以 `weight / (rrf_floor + rank)` 合并两个通道，原始分数不跨通道直接比较。名次和平分按标识稳定打破。

`observations` 用 `rows` 追加 `arrival_hours`，包含 `identifier, field, sampled, received, schema, unit, value, origin`。`lexicon` 用 `entries` 提交 `source, target, priority, scope`。两者均带 `expected_generation` 与 `effective_at`。第 2 版使用 h，第 1 版的 min 按 `legacy_factor` 转换。采样与交付两时刻都不晚于查询时才可用，并受 `feature_ttl` 约束。按近三次有效观测的衰减权重平滑，版本兼容后再汇总。

## 签发与反馈

`arrival_notices` 是最终列表，`selection` 是给片区道路管养仓管员的业务摘要。`rejected` 给出过滤原因汇总，未授权条目不参与候选统计。`binding` 记录目录、词典、限制和观测版本。上游换版后旧回执返回 `edition_changed`，客户端以新请求编号重新查询。反馈字段为 `request_id, action_id, kind, item_id, note`，同一 `action_id` 可安全重试。

## 排序试行与签收对比（M8）

排序规则分 `current`（现行：到货小时升序，再比库存与供应商等级）与 `trial`（试行，策略可为 `diversified` 按 `district/category/source/partner` 分组均衡、`quality` 供应商等级优先、`relevance` 融合相关分优先）。试行配置是 `experiments` 流的版本化文档，经 `POST /api/admin/experiment`（需 `SEARCH_OPERATOR_KEY`）或 `python3 -m coverwatch load experiment <file>` 全量替换发布，带 `expected_generation` 乐观世代与 `effective_at`；`GET /api/admin/editions` 可查 `experiments` 标记。

文档顶层字段：`campaign`（试验名，缺省 `ordering-trial`）、`state`（`running`/`stopped`，亦接受 `paused`、`enabled:false` 等等价写法）、`salt`、`modulus`（哈希桶数，默认 100）、`groups`（或 `arms`/`rules`）。每个组（臂）给出 `group`、`variant`（`current`/`trial`）、`version`（规则版本号，如 `trial-v1`）、`strategy`、`weight`（相对流量权重）、`opens`/`closes`（半开区间 `[opens, closes)`，缺省继承 `effective_at` 且不关闭）、可选 `per_group`、`attribute`、`target_districts`/`target_categories`。服务按 `sha256(salt + principal:subject) % modulus` 稳定分桶，在当时开放且命中筛选的臂之间按权重切分；同一订阅在同一版本下裁定结果恒定。查询可带字符串字段 `experiment` 显式指定组名/版本作为试运行提示；命名与 `campaign` 相同时仍走哈希裁定。

每次检索在 `details.routing` 写入发出时刻的不可变快照（`name/campaign/group/variant/version/strategy/bucket/notices`，其中 `notices` 逐行给出 `identifier` 与去重键 `identifier@stocked_since`），并在 `ordering_notice` 表逐行登记发出量。`binding.query_editions.experiments` 记录裁定所用试行版世代；`experiments` 属于路由快照而非候选证据，不参与回执 `edition_changed` 过期判定——试行规则换版或停止后，持有旧通知的仓管仍可回读并签收旧回执。反馈（`acknowledge`）把当时回执的 `campaign/group/version/strategy` 复制到 `actions.extra`；迟到签收因此仍计入通知发出时的规则版本。同一 `action_id` 重试幂等；同一通知键以新 `action_id` 重复签收时，统计按 `COUNT(DISTINCT item_id)` 去重。

`state:"stopped"` 的新版文档生效后，新检索一律回到 `current` 排序；旧版试行文档仍保留在 append-only 世代中，历史时刻的检索与统计不变。试行规则中途改发新版本（新 `version`/策略与 `expected_generation+1`）后，生效时刻之后的新通知立即按新臂分流，无需爬坡，从而尽快积累可比较样本。

统计查询返回按 `(campaign, group, version)` 的交叉表行（同时提供 `rows`/`groups`/`cross_tab`、`by_group`、`by_version`、`totals`），每行含 `sent`（通知发出行数）、`distinct_notices`、`signed`（去重通知键签收量）与 `sign_rate`。入口：

- `GET /api/admin/experiment/stats`（操作员密钥；别名 `/api/admin/experiments/stats`、`/api/admin/experiment/statistics`），支持 `campaign/group/version/variant/since/until` 查询参数；
- `GET /api/restock/experiment-stats` 与 `GET /api/experiment/stats`（读者身份，匿名按 `reader`）；
- Python：`RestockDesk.experiment_stats(...)`（别名 `stats/ordering_stats/trial_stats/metrics/report`）或 `OrderingExperiments.stats(journal, ...)`；
- CLI：`python3 -m coverwatch --db <db> experiment-stats [--campaign …] [--group …] [--version …]`。

示例文档见 `sample_data/ordering_trial.json`。
