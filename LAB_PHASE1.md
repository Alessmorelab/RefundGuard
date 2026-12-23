# 三关退款练习 · 模式 A

在项目根目录运行 `make setup`，再运行 `uv run pytest -q tests/test_infrastructure.py`。基建通过后，打开 [练习入口](src/refund_guard/domain/labs.py)、[领域异常](src/refund_guard/domain/errors.py) 和 [验收用例](tests/test_phase1_labs.py)。启动、迁移及重新填充数据见 [README](README.md)。

三关已实现。可用 `make demo` 观察完整流程，用 `make check` 验收。会话工厂创建独立的异步会话，调用结束后返回的 ORM 对象需能直接读取字段。审计记录使用工单 ID 关联。订单的 `version` 表示余额变更次数所用的并发版本，工单的 `request_version` 表示送审内容的修订版，两者用途不同。

## 第一关 · 谁可以做决定

入口为 `decide_approval`。

```sh
uv run pytest -q tests/test_phase1_labs.py -k lab1
```

- 角色必须为 `APPROVER`，请求版本必须同时匹配审批任务与当前工单。拒绝无权限或过期请求后，数据库状态应原封不动。
- 只有 `PENDING` 允许首次决策。批准和拒绝都要记录审批人、角色和时间，工单跟随决定，只有批准需要恢复。以 `APPROVED` 或 `REJECTED` 写一条审计。
- 同决定重放应返回首个结果。若批准与拒绝同时到达，只接受其中一个，另一个收到 `DecisionConflict`。
- 验收包括十次同时批准、相反决定竞争和审计写入失败。想一想，如何确认自己确实获得了首次转移的资格？

## 第二关 · 一百元能退几个八十元

入口为 `execute_refund`。测试已经提交审批快照，可以直接运行本关。

```sh
uv run pytest -q tests/test_phase1_labs.py -k lab2
```

| 场景 | 可观察结果 |
| --- | --- |
| 未批准、被拒绝、仅旧版本获批 | 抛出 `NotApproved`，账务不变 |
| 金额为浮点数、非正数或与批准金额不符 | 新请求抛出 `InvalidAmount` |
| 同键同参重试 | 返回原流水，指纹保持一致 |
| 同键换工单或改金额、已退工单换键 | 抛出 `IdempotencyConflict`，同键异参优先于普通金额校验 |
| 可退额刚好 8000 分或只剩 7999 分 | 前者成功，后者抛出 `InsufficientBalance` |
| 实付 10000 分，两张工单并发各退 8000 分 | 一笔成功，另一笔余额不足，剩余 2000 分 |
| 同一已批工单并发点击十次 | 十次返回同一流水，余额和订单版本只变一次 |

成功后工单为 `REFUNDED`，恢复标志为假，只增加一条 `REFUNDED` 审计。金额更新必须同时满足订单版本和剩余可退额条件。审计故障应使整笔操作回滚。思考两个问题，数据库唯一约束能解决哪些竞争？余额变化后，请求重放应该看到什么？

## 第三关 · 审批提交后进程退出

入口为 `recover_pending_resumes`。测试直接提交审批状态并关闭会话，用新的调用模拟进程重启。

```sh
# 独立练习扫描、过滤、失败保留和重复扫描
uv run pytest -q tests/test_phase1_labs.py -k 'lab3 and not after_crash'
# 包含真实退款联调
uv run pytest -q tests/test_phase1_labs.py -k lab3
```

只恢复当前版本已批准、工单已批准且 `pending_resume` 为真的记录。退款用工单原有幂等键和申请金额。处理成功后记录不应再次入选。临时故障向上抛出，保留恢复机会。返回本轮成功恢复的工单数。

扫描用例用替身观察退款调用，避免依赖第二关。联调用例 `test_lab3_after_crash` 进入第三关后才会用到第二关的真实退款实现，首次恢复应产生一笔 8000 分流水，接下来三次均返回 0，余额、流水、审计保持不变。

## 如何读失败

并发用例分别持有不同 PostgreSQL 后端连接，用屏障同时释放请求，最后从新事务检查持久化结果。没有共享外层回滚事务。审计故障用例在独立临时库给新审计记录加上必定失败的约束，检查失败后是否留下半完成的状态。

如果遇到连库、迁移或导入失败，先排查环境。验证最终结果时运行 `uv run pytest -q`，全部测试都应通过。
