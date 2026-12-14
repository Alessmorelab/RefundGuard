# RefundGuard 第一期 · 模式 A

本地模拟退款实验。你会在真实 PostgreSQL 事务中练习审批、幂等记账和崩溃恢复。所有金额使用整数分，只读 API 只展示模拟数据，项目没有支付渠道、真实退款或外部模型调用。

## 从这里开始

准备 Python 3.12+、uv、运行中的 Docker 和支持 `--wait` 的 Compose。仓库默认选择 Python 3.12。在项目根目录运行以下命令，需要 Make。

```sh
make dev
```

它会同步锁定依赖、等待两个容器健康、升级表结构、补齐演示数据，并在本机 8000 端口启动 API。只准备练习环境可运行 `make setup`。另开终端检查服务。

```sh
curl -fsS http://127.0.0.1:8000/health
curl -fsS http://127.0.0.1:8000/api/v1/orders/ORD-0001
```

健康接口访问订单表并向 Redis 发送 PING，正常返回 HTTP 200，依赖不可用时返回 503。首笔订单初始实付 10000 分、已退 0 分。订单查询按来源 IP 限流，每桶容量 10，每秒补充 2 个，超额返回 429。接口说明见 [本地 Swagger](http://127.0.0.1:8000/docs)。

按 Ctrl+C 停止 API。用 `docker compose stop` 停止本项目容器，PostgreSQL 数据保存在命名卷中。

## 分步操作

无 Make 时，或需要定位某一步的问题时，按顺序运行。

```sh
export UV_CACHE_DIR=.uv-cache
uv sync --locked
docker compose up -d --wait
docker compose ps
uv run alembic upgrade head
uv run alembic check
uv run python scripts/seed.py
uv run uvicorn refund_guard.api.main:app --host 127.0.0.1 --port 8000
```

默认连接只绑定本机。PostgreSQL 16 + pgvector 使用 55432 端口，Redis 7 使用 56379 端口。若端口被占用，在同一终端提前 `export RG_PG_PORT=55433 RG_REDIS_PORT=56380`，然后重新运行启动命令。可用 `RG_DATABASE_URL`（postgresql+asyncpg）和 `RG_REDIS_URL` 覆盖 Python 连接。只使用专用实验环境，Compose 内置口令仅供本机练习。

## 分开看绿灯和红灯

测试只需要数据库和 Redis，无需单独运行 API。先验证基建，再从第一关开始。

```sh
uv run ruff check .
uv run ruff format --check .
uv run pytest -q tests/test_infrastructure.py
uv run pytest -q tests/test_phase1_labs.py -k lab1
uv run pytest -q tests/test_phase1_labs.py -k lab2
uv run pytest -q tests/test_phase1_labs.py -k lab3
```

第一次运行应看到基建全绿，练习分别在对应的 `NotImplementedError` 处失败。详见 [三关任务书](LAB_PHASE1.md)。全部完成后再运行 `uv run pytest -q`。

每个数据库用例在同一 PostgreSQL 实例新建随机命名的 `rg_test_*` 库并执行真实迁移，结束后删除该临时库。使用 Compose 自带实验账号即可。自备数据库需具备创建数据库及在临时库启用 vector 的权限。Redis 用例仅清理自己的随机键。遇到连接错误先看 `docker compose ps`，再核对当前终端的端口和连接配置。

## 数据与代码导航

| 位置 | 内容 |
| --- | --- |
| `src/refund_guard/domain/labs.py` | 三个待实现的异步函数。异常类型在同目录的 `errors.py` |
| `src/refund_guard/persistence/` | ORM 模型、异步客户端、Redis Lua 令牌桶 |
| `src/refund_guard/api/main.py` | FastAPI 健康检查及只读订单查询 |
| `alembic/versions/0001_phase1.py` | vector 扩展、七张业务表和约束。降级保留扩展 |
| `scripts/seed.py` | 400 个订单、400 条物流、7 条模拟政策，按固定标识补缺，保留练习中产生的变更 |
| `src/refund_guard/retrieval/`、`graph/` | 后续阶段预留的 Python 包 |

订单涵盖 1 分、余额仅剩 1 分、已退完、物流异常、签收前后和七天边界。签收时间按首次写入时刻计算，之后自然推移。政策按编号和版本区分，生效区间为左闭右开，结束时间为空表示不限期，另需检查启用标志。POL-001 有过期旧版和现行版，POL-002 与 POL-003 分别表示生鲜限制与例外。全文列使用 PostgreSQL simple 配置和 GIN 索引，样例关键词以空格分隔，未集成中文分词；384 维向量列暂留空。

## 本机验收记录

2026-12-14 使用 Python 3.12.14、PostgreSQL 16.16、pgvector 1.0.0、Redis 7.4.12 实测。Compose 健康检查、`make dev`、两个 HTTP 接口、迁移升降级、`alembic check`、重复 seed 和两项 Ruff 检查通过。8 个基建用例通过，练习 9 / 13 / 5 个用例均在各自占位处失败，测试后未留下临时库。业务正确性需在填完练习后重新验收。
