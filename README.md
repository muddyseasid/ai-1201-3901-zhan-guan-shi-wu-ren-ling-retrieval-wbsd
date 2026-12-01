> 本地环境准备见 [RUNNING.md](RUNNING.md)。当前执行环境不提供 Docker，不要先尝试 `docker compose`。

# 展馆失物认领检索

展馆失物柜台在处理混有展位俗称的失物登记单时，需要获得保留原文定位的认领候选卡。本服务包含样本登记、变更发布、查询裁决和运行回执，适合在本地进行班次重放。

## 运行演示

使用 Python 3.11。从项目根目录运行以下命令。

```sh
export PYTHONPATH=src
python3 -m hallclaim demo
python3 -m hallclaim demo --degraded
python3 -m unittest
```

第二条演示发布迟到修订、隔离坏行和撤回旧条目，输出前后决定、采用的版本和退化原因。演示使用临时目录。若环境已预置 pytest，可再运行 `pytest -q`。日常操作可用 `publish`、`hold`、`rollback`、`outcome`、`find-claim` 和 `page-claim` 子命令，参数接受 JSON 文件或标准输入。

`page-claim`（HTTP `POST /claim-pages`，或在发布策略 `selection.pageable=true` 时直接用 `find-claim`）按批次冻结候选顺序翻页：首批返回 `items`、`page`、`page_size`、`total_pages` 与签名 `cursor`，后续页原样回传 `cursor`。翻页途中的新登记/排位变化不改变本批顺序；封存、权限拒绝或核验撤销的未读卡在其页位剔除；策略换版或回滚会以 `PAGING_BATCH_ABORTED` 中止本批并要求重新出批；换查询、跨批凭证与过期分别返回 `PAGING_QUERY_MISMATCH`、`PAGING_BATCH_UNKNOWN`/`PAGING_BATCH_ABORTED` 与 `PAGING_CURSOR_EXPIRED`。样本见 `sample_data/paging_register.json` 与 `sample_data/paging_request.json`。

## HTTP

```sh
docker compose up -d --build
curl -fsS http://127.0.0.1:18200/healthz
curl -fsS -H 'Content-Type: application/json' --data-binary @sample_data/register.json http://127.0.0.1:18200/releases
curl -fsS -H 'Content-Type: application/json' --data-binary @sample_data/request.json http://127.0.0.1:18200/find-claim
curl -fsS -H 'Content-Type: application/json' --data-binary @sample_data/paging_request.json http://127.0.0.1:18200/claim-pages
```

`GET /routes` 列出入口。发布目录和回执均使用带文件锁的原子 JSON，容器将状态写入专用数据卷；宿主机端口仅监听本机。HTTP 面向受信任的运营调用方，角色声明由受信任的调用方提供，服务部署在受保护的本地网络中。调用方需先核验用户身份再传入相应角色。`GET /activity` 可查看代际和当天最近的决定编号。

- [接口契约](docs/SPEC.md)
- [模块与故障回归](docs/DEPTH.md)
