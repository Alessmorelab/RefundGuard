# RefundGuard · 本地售后工作台

在浏览器中查询订单、申请退款、核对政策、审批工单和追踪模拟账务。金额使用整数分，PostgreSQL 保存事务和审计。项目不连接支付渠道。默认无需模型密钥，仅供本机使用。

首页是 [售后助手](http://127.0.0.1:8000/#agent)。客服对话、订单查询、工单审批、政策助手、审计日志共用一套模拟业务数据。参见 [Agent 实现与设计](docs/AGENT_DESIGN.md) 和 [本机评测结果](agent-eval.json)。

## 启动和体验

准备 Python 3.12+、uv、Make、运行中的 Docker 和支持 `--wait` 的 Compose。在项目根目录运行以下命令。

```sh
make dev
```

### 直接体验对话退款

[桌面预览](docs/screenshots/home-web.png) · [手机预览](docs/screenshots/home-phone.png)

首页可以直接选单申请退款、查物流或了解退款政策。填写退款信息后会先生成可修改的草稿。要看模型调用与政策依据，在对话右上角点“执行详情”。手机上点左上角菜单可以找到历史对话和 API 设置。

本机已准备好 MLX Qwen3、BGE 中文向量和重排模型，配置在本机忽略提交的 `.env`。初次推理需要加载模型。新环境没有模型时可直接运行规则模式，页面会标注模式。

1. 输入“ORD-0001 尺码不合适，想退一点”。查看订单、物流和政策工具的返回值。
2. 回复“80 元，包装没拆”，再输入“改成 60 元”。最新的草稿才可提交。
3. 点击“提交审核”，从“查看工单”进入审批页。批准或拒绝后返回智能客服，原会话会同步结果。可以切换历史会话，已结束的会话需要新建对话才能发起下一笔申请。
4. 新对话输入“生鲜变质需要什么凭证？”，查看政策引用、实际检索方式和模型耗时。回复风格由用户选择后保存在本机浏览器会话对应的偏好表。

### 模型配置

打开 [API 设置](http://127.0.0.1:8000/#settings) 或点击右上角的“API 设置”。选择 DeepSeek、通义千问或 OpenAI，检查服务地址和模型名称，再粘贴密钥。通义千问可填写百炼控制台的工作空间兼容模式地址。“测试连接”会向所选模型发送一条工具调用样例，可能产生费用，不会提交工单。“保存并启用”会更新本机 .env，单进程服务无需重启。已保存的密钥不会返回页面，留空时保留原值。切换至本机或规则模式会停用云端调用，密钥仍保留在文件里。

此功能限本机单用户使用。密钥明文写入本机 .env，文件权限设为 0600，已被 Git 忽略。不要转发该文件。

在新机器上可参考 [.env.example](.env.example)。配置变更后重启服务。模型权重和密钥均不入库。

| 配置 | 作用 |
| --- | --- |
| `make models` | 安装 ai 可选依赖并下载固定版本的 BGE 中文向量和交叉编码重排模型。Apple Silicon 还会下载约 1 GB 的 Qwen3 1.7B 4-bit 到 .models/qwen3 |
| `RG_PROVIDER=mlx` | 本地 MLX 工具选择和政策生成。仅适用于 Apple Silicon，支持 RG_MLX_PATH |
| `RG_PROVIDER=deepseek` | 使用 DEEPSEEK_API_KEY，可通过 RG_DEEPSEEK_MODEL 和 RG_DEEPSEEK_URL 设置型号和端点 |
| `RG_PROVIDER=qwen` | 使用 DASHSCOPE_API_KEY，可通过 RG_QWEN_MODEL 和 RG_QWEN_URL 设置型号和端点 |
| `RG_PROVIDER=compatible` | 读取 RG_LLM_BASE_URL、RG_LLM_MODEL 与可选的 RG_LLM_KEY，模型需支持工具调用 |
| `RG_PROVIDER=rules` | 按规则选择读工具，直接引用政策原文。无须大模型 |
| `RG_SEMANTIC=1` | 启用 BGE 512 维 pgvector 索引、倒数排名融合和交叉编码重排。缺模型时回退到字符检索并展示实际模式 |

云端模式会将提问、必要的工具观察及政策原文发给所选服务。请仅输入模拟数据。未设置 RG_PROVIDER 时依次检测兼容服务、DeepSeek、通义千问、本机 MLX 和规则模式。独立政策助手与智能客服共用服务商设置，本地模式下独立政策助手仅返回政策原文。

### 订单和审批

[订单详情](docs/screenshots/order-details.png) · [审批列表](docs/screenshots/refund-list.png) · [手机审核页](docs/screenshots/refund-review.png)

订单查询支持按订单号、用户 ID、运单号搜索，按品类、物流、退款状态筛选。点击订单号可查看配送信息和历史退款。存在待处理申请时，选择“查看进度”即可继续。部分退款的订单如还有余额且没有未完成工单，可以再次申请。

审批页可按状态、工单号、订单号和原因查找。拒绝申请前可以填写给申请人看的说明，首次决定会和审批说明一起保存。通过售后助手提交的申请会在原对话同步处理结果。聊天断网后可点击“重新发送”，重试沿用原消息编号。

### 使用表单

打开 [售后工作台](http://127.0.0.1:8000/)。静态页面随 FastAPI 提供，无需单独安装前端依赖。

1. 在订单查询中搜索 `ORD-0001`。初次使用时可退 100 元。点击申请退款，填写 80 元及申请说明，按实际情况勾选包装完整。
2. 在退款审批中核对物流、申请、风险提示和政策快照。批准后立即模拟记账，详情显示流水号。拒绝则保留记录且不扣减余额。
3. 审计日志会显示提交、决定和成功退款的操作人及时间。返回订单页查看剩余 20 元。累计记账退款仅统计本系统流水，订单已退金额包含预置历史金额。
4. 在政策助手中查询“生鲜变质需要哪些凭证？”，查看生鲜例外和限制的编号及版本。

每笔申请均需人工审批。同一订单最多保留一张待审批或待记账的工作台工单。50 元及以上、超七天、特殊品类、物流异常等条件用于提示复核，审批员需结合政策决定。照片勾选项仅表示已线下核验，页面不上传图片。

## 本机使用边界

- 默认仅监听回环地址，演示审批使用 `Authorization: Bearer demo`，本机页面自动携带。任何可访问本机服务的人都可在演示模式审批。需要限制审批时，在启动前用环境变量 `RG_APPROVER_TOKEN` 设置独立的 ASCII 口令，页面将要求填写。订单、申请和审计仍属于本地共享数据，未实现多租户或个人账号体系。请勿公网开放。
- 政策检索通过 PostgreSQL 全文排名和 pgvector 余弦距离排序，使用本地字符片段哈希生成 384 维特征，按品类和生效时段筛选。默认直接引用政策原文。通过 `RG_LLM_BASE_URL`（包含服务需要的版本路径）、`RG_LLM_MODEL` 和可选的 `RG_LLM_KEY` 可启用兼容 Chat Completions 的模型。启用后会把政策助手的问题和检索条款提交至配置的服务，调用失败时退回本地检索。模型无审批或记账权限。
- 服务进程从项目根目录 .env 读取配置，已有环境变量优先。智能客服以 HttpOnly Cookie 区分会话。RG_AGENT_USER_ID 可将客服工具限制到单一模拟用户，原工作台仍为本机共享管理员界面。重复启动保留已有数据。若首笔订单已经退完，可改用 `ORD-0041` 等其他订单。

## 接口与流程

所有业务接口位于 `/api/v1`，交互式参数说明见 [Swagger](http://127.0.0.1:8000/docs)。

| 请求 | 用途 |
| --- | --- |
| GET /overview、/orders、/orders/{order_id} | 汇总、按订单号或用户筛选分页、单笔余额 |
| POST /tickets、GET /tickets | 提交申请或查看工单，提交时使用稳定的 key 和整数 amount_cents |
| POST /tickets/{ticket_id}/decision | 携带审批口令，传递 version 和 APPROVED 或 REJECTED 决定 |
| GET /policies、POST /ask | 查询现行政策或按问题检索依据 |
| GET /audit | 最近 500 条事件，可按 ticket_id 筛选 |

LangGraph 依次执行幂等与订单检查、政策检索、风险评估和创建工单。工单、审批快照及提交审计在同一事务落库。人工等待期间由数据库持久化状态。审批决定与记账分两次提交，已批准工单可在重启后继续执行。

## 验收

```sh
make demo
make check
make evaluate
```

`make demo` 用独立临时库演示领域层的审批、恢复和重放，直接从待审批状态开始。工作台流程还会记录提交事件。`make check` 运行 Ruff 和全部测试，包括工作台接口、并发和故障恢复。

`make evaluate` 在临时库内用配置的模型重复运行 8 个场景各 3 次，覆盖政策引用和必要条件、工具集合、金额、追问、越界申请。报告写入 agent-eval.json，包含实际使用的提供方和检索路径。选择云端时会发生模型调用和相应费用。模型结果与服务延迟因环境变化。

`make dev` 会同步锁定依赖、等待两个容器健康、升级表结构、补齐演示数据，并在本机 8000 端口启动 API。只准备练习环境可运行 `make setup`。另开终端检查服务。

```sh
curl -fsS http://127.0.0.1:8000/health
curl -fsS http://127.0.0.1:8000/api/v1/orders/ORD-0001
```

健康接口访问订单表并向 Redis 发送 PING，正常返回 HTTP 200，依赖不可用时返回 503。首笔订单初始实付 10000 分、已退 0 分。单笔订单查询按来源 IP 限流，每桶容量 10，每秒补充 2 个，所有 POST 接口另共享每个 IP 容量 30、每秒补充 3 个令牌的桶。超额返回 429。接口说明见 [本地 Swagger](http://127.0.0.1:8000/docs)。

按 Ctrl+C 停止 API，仍打开的对话页最多等待 3 秒后断开。用 `docker compose stop` 停止本项目容器，PostgreSQL 数据保存在命名卷中。

## 分步操作

无 Make 时，或需要定位某一步的问题时，按顺序运行。

```sh
export UV_CACHE_DIR=.uv-cache
uv sync --locked --inexact
docker compose up -d --wait
docker compose ps
uv run alembic upgrade head
uv run alembic check
uv run python scripts/seed.py
uv run uvicorn refund_guard.api.main:app --host 127.0.0.1 --port 8000 --timeout-graceful-shutdown 3
```

默认连接只绑定本机。PostgreSQL 16 + pgvector 使用 55432 端口，Redis 7 使用 56379 端口。若端口被占用，在同一终端提前 `export RG_PG_PORT=55433 RG_REDIS_PORT=56380`，然后重新运行启动命令。可用 `RG_DATABASE_URL`（postgresql+asyncpg）和 `RG_REDIS_URL` 覆盖 Python 连接。只使用专用实验环境，Compose 内置口令仅供本机练习。

## 分项验收

测试只需要数据库和 Redis，无需单独运行 API。先验证基建，再从第一关开始。

```sh
uv run ruff check .
uv run ruff format --check .
uv run pytest -q tests/test_infrastructure.py
uv run pytest -q tests/test_phase1_labs.py -k lab1
uv run pytest -q tests/test_phase1_labs.py -k lab2
uv run pytest -q tests/test_phase1_labs.py -k lab3
```

三关均已实现，验收标准见 [三关任务书](LAB_PHASE1.md)。全量测试可运行 `uv run pytest -q`。

每个数据库用例在同一 PostgreSQL 实例新建随机命名的 `rg_test_*` 库并执行真实迁移，结束后删除该临时库。使用 Compose 自带实验账号即可。自备数据库需具备创建数据库及在临时库启用 vector 的权限。Redis 用例仅清理自己的随机键。遇到连接错误先看 `docker compose ps`，再核对当前终端的端口和连接配置。

## 数据与代码导航

| 位置 | 内容 |
| --- | --- |
| `src/refund_guard/domain/labs.py` | 审批、退款和恢复三个异步函数。异常类型在同目录的 `errors.py` |
| `src/refund_guard/persistence/` | ORM 模型、异步客户端、Redis Lua 令牌桶 |
| `src/refund_guard/api/main.py` | FastAPI 应用、健康检查、请求保护及静态站点 |
| `src/refund_guard/agent/` | 调度、工具调用、政策生成、持久化运行器与中断恢复 |
| `src/refund_guard/api/agent.py` | 对话、确认、偏好、SSE 事件和访问校验 |
| `alembic/versions/0002_agent.py` | Agent 表、512 维语义索引和独立检查点 schema |
| `alembic/versions/0001_phase1.py` | vector 扩展、七张业务表和约束。降级保留扩展 |
| `scripts/seed.py` | 400 个订单、400 条物流、7 条模拟政策，按固定标识补缺，保留练习中产生的变更 |
| `src/refund_guard/retrieval/`、`graph/` | 政策检索与 LangGraph 申请流程 |

订单涵盖 1 分、余额仅剩 1 分、已退完、物流异常、签收前后和七天边界。签收时间按首次写入时刻计算，之后自然推移。政策按编号和版本区分，生效区间为左闭右开，结束时间为空表示不限期，另需检查启用标志。POL-001 有过期旧版和现行版，POL-002 与 POL-003 分别表示生鲜限制与例外。全文列使用 PostgreSQL simple 配置和 GIN 索引，样例关键词以空格分隔，未集成中文分词。seed 会补齐空向量。

页面使用 [Lucide 图标](src/refund_guard/api/static/lucide-LICENSE.txt)。

## 并发与恢复

审批事务锁定任务和工单，核对当前申请版本后写入首次决定。相同决定重放会保留原审批人和时间，即使已退款也不会把工单改回已批准。

退款事务先按幂等键获取 PostgreSQL 事务级咨询锁，再锁定工单。即使首笔流水还没生成，同键请求也会依次检查已提交的结果。同工单换键或同键改参均返回幂等冲突。共享订单的不同工单在订单行上依次更新，每次都检查版本和余额。流水、余额、工单和审计在同一事务提交。

API 启动后立即扫描，之后每 30 秒重试当前版本获批且仍有恢复标记的工单。单笔异常会记录在服务日志并继续处理后续工单，可在工单详情手动重试。领域层练习入口 `recover_pending_resumes(sessions)` 保留原有的失败即抛出语义。
