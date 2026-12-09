# TigerBot 美股晨报

TigerBot 为一位所有者交付每个北京时间自然日的美股纸面研究。每份结果保留原生运行编号、最近真实收盘日、研究摘要、Markdown/HTML 日报和核验回执。工作台展示最新运行，也保留最近一份已核验结果。

| 迁移项 | TigerBot 实现 |
| --- | --- |
| 源项目 | [workroom-tiger@9ecbd862](https://github.com/geniusdapeng-collab/workroom-tiger/tree/9ecbd862c8f5d65da103ce432c56797821f9f56c) |
| 原生入口和权属 | `scripts/tiger-agent.mjs` 运行 `us-public-intelligence-paper-v2`、`public-usd`。原生 Tiger 管理研究、模型证据、账户和回执 |
| 调度和接单 | Linux systemd 驱动 `python -m tigerbot tick --follow`。每个报告日以接单时的纽约日历日期固定一个键 `tigerbot-us-YYYY-MM-DD`，提交前落盘，后续沿原运行编号查询 |
| 成功依据 | `receipt` 和 `verify` 均完成、绑定同一运行及回执 SHA，基准日线对应本场收盘日，报告逐份核对字节与 SHA |
| 送达 | 已核验报告进入私有工作台，显示报告入箱是否在北京时间 09:00 前。可以单独启用 Tiger PnL 官网自动发布 |
| 数据隔离 | 独立仓、独立服务和独立状态目录。默认新建 USD 100,000 的纸面账户，完整模拟账户保留在原生状态树 |
| 运行级别 | 私有单用户纸面研究和回读。凭据及真实市场数据由本实例获准来源提供，券商权限不进入部署 |
| 回退 | 停止新排程，保留状态卷与原生编号。从同一版本和状态目录用原生只读 CLI 核查 |

## 晨间计划

北京时间 07:00 起按北京时间日期启动研究，采用截至当时最近一次真实美股收盘及当天可用资料，07:20 停止发起新研究。原生业务时限为 90 分钟，预留 10 分钟给状态查询、独立验真和日报归档，目标 09:00 之前入箱。休市期间的连续报告可使用同一收盘日。交易所休市、夏令时与提前收盘沿用源仓日历。收盘计划确定日期，实际日线和情报的可用性由源端证明。

数据滞后、模型或来源缺口会显示为失败、错过时限或待核对。当天有计划时，先推进当天接单和交付，再补查历史记录。收到重复触发会沿用原记录。接单回执超时且身份未知时，在接单窗口内只复用原键。窗口关闭后保留待核对状态。获得原 `run_id` 后按同一状态目录回读。原生中断的人工恢复沿用 Tiger 的 `resume` 约定，未知外部调用先对账。 [原生操作指南](TIGER-OPERATOR.md)

## 接口与数据

工作台和查询 API 使用同一份结果。访问要求所有者账户，工作台仅监听本机回环地址。

| 只读入口 | 用途 |
| --- | --- |
| `GET /` | 最新运行、已核验摘要和历史 |
| `GET /bot/v1/projects/tigerbot/capabilities` | 本实例能力和边界 |
| `GET /bot/v1/tasks?before=YYYY-MM-DD` | 历史分页 |
| `GET /bot/v1/tasks/YYYY-MM-DD` | 场次、状态、原生运行和可下载报告 |
| `GET /bot/v1/tasks/YYYY-MM-DD/events?after=0` | 事件游标划页 |
| `GET /bot/v1/tasks/YYYY-MM-DD/artifacts/receipt.json` | 验真后的回执下载，日报同路径下使用 `report.md` 或 `report.html` |

未登录返回 401。已登录的未知场次、无报告或未知文件返回 404。保存的报告损坏时返回 503。下载使用固定文件名和摘要核对。原生 HTML 作为附件提供。

持久卷保存 `sessions/<接单时的纽约日期>.json`、`artifacts/<接单时的纽约日期>/` 和 `paper/`。按接单时的纽约日期索引场次，以原生 `run_id` 关联两份记录。单机文件锁串行推进，状态及报告采用原子替换，已发布状态只在归档和验真通过后写入。

官网发布在独立的进程中运行，需要官网已部署 V3 研究接口并授予独立研究凭据。发布前按同一场次复核归档的原生回执和摘要。未知结果先查询原幂等键。官网私有回执及匿名看板同时对应原运行、原回执哈希及公开记录，才记为 `published_and_verified`。本机发布状态保存于 `website/<接单时的纽约日期>.json`。 [官网发布部署](../deploy/tigerbot/README.md#每个北京时间自然日发布到-tiger-官网)

## 本机诊断

依赖安装、Linux 服务和 SSH 工作台见 [单机部署](../deploy/tigerbot/README.md)。

```sh
.venv/bin/python -m tigerbot doctor
.venv/bin/python -m pytest -q tests/test_tigerbot_scheduler.py tests/test_tigerbot_web.py
node --test scripts/tiger-agent.test.mjs scripts/tiger-agent-mcp.test.mjs scripts/tiger-intelligence-workflow.test.mjs
```

`doctor` 检查依赖、原生能力、运行时间策略及模型凭据存在性。它不发出模型请求。测试夹具用于验证恢复、幂等、超时、损坏、权限和本机 HTTP。连续真实晨报的验收需要云机的数据连通性、真实模型五阶段、原生验真和入箱时钟记录。
