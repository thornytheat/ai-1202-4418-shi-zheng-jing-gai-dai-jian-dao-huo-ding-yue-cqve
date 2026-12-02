> 本地环境准备见 [RUNNING.md](RUNNING.md)。当前执行环境不提供 Docker，不要先尝试 `docker compose`。

# 市政井盖代件到货订阅

片区道路管养仓管员提交市政管养井盖缺货订阅，服务返回受已签收通知去重的到货提示。每条建议带有效版本、检索来源和观测状态。井框跨度与承载标识需要供应商双重核验。

## 本地运行

```sh
export PYTHONPATH=src
python3 -m coverwatch demo
python3 -m coverwatch demo --dirty
python3 -m unittest
pytest -q
```

`demo --dirty` 使用独立的临时库，先查询登记册，再签发含错误行的增量、变更限制与观测值，最后展示变化前后的结果与拒绝原因。

## 查询与发布

```sh
python3 -m coverwatch seed
python3 -m coverwatch restock '井框替换' --request-id local-example
python3 -m coverwatch versions
python3 -m coverwatch serve --seed
```

`--input` 可以读取由 `working_register.json` 的 `query` 对象另存的请求。`load` 接收登记、签发、恢复、词典、限制和观测 JSON。

## 排序试行对比

现行排序与试行排序的签收表现按“组 × 规则版本”对比。先发布试行配置（字段字典见 [docs/SPEC.md](docs/SPEC.md#排序试行与签收对比m8)，示例见 `sample_data/ordering_trial.json`）：

```sh
python3 -m coverwatch seed
python3 -m coverwatch load experiment sample_data/ordering_trial.json
python3 -m coverwatch experiment-stats
```

HTTP 方式（变更接口需要 `SEARCH_OPERATOR_KEY`）：

```sh
curl -fsS -X POST http://127.0.0.1:18217/api/admin/experiment \
  -H 'Authorization: Bearer $SEARCH_OPERATOR_KEY' -H 'Content-Type: application/json' \
  --data @sample_data/ordering_trial.json
curl -fsS 'http://127.0.0.1:18217/api/admin/experiment/stats?version=trial-v1' \
  -H 'Authorization: Bearer $SEARCH_OPERATOR_KEY'
```

要点：检索结果的 `details.routing` 记录该通知发出时的 `group/version/strategy`；换版后迟到的 `acknowledge` 签收仍归入发出时版本，同一通知的签收重试不重复计数；发布 `state:"stopped"` 的新版后，新到货通知立即回到现行排序；试行规则改版后新臂在生效时刻即获得分流样本，旧通知仍可回读和签收。

## Compose

```sh
docker compose up --build -d
curl -fsS http://127.0.0.1:18217/healthz
curl -fsS http://127.0.0.1:18217/routes
docker compose exec app python3 -m coverwatch demo --dirty
docker compose exec app python3 -m unittest
docker compose down
```

使用 `POST /api/restock` 提交查询，`GET /api/restock/receipt?request_id=…` 回读判断，`POST /api/restock/feedback` 记反馈。变更接口需要 `SEARCH_OPERATOR_KEY`。通过 `SEARCH_READER_KEYS` 配置可读取授权条目的身份。两项均由环境注入。查询与管理的字段字典见 [接口与运行数据](docs/SPEC.md)。
