# 五、计费与统计

## 5.1 dispatch() 的失败语义(排查问题先背这张表)

`core/dispatch/dispatcher.py`,执行顺序与计费后果:

| 阶段 | 异常 | 计费结果 | 统计 |
|---|---|---|---|
| 1. route() | `ModelUnavailableError` | 不扣费 | 不落库 |
| 2. validate() | `ValidationError` | 不扣费(★校验先于扣费) | 不落库 |
| 3. policy.reserve(estimate_cost) | `BillingDeniedError` | 不扣费 | 不落库 |
| 4. model.run() 失败 | 原样抛出 | **先落统计(failed)再退款**(幂等) | status=failed |
| 4. model.run() 超时 | 超过 `Dispatch_Timeout` → `GenerationError`("生成超时") | 退款 | status=failed(不是 cancelled) |
| 4. model.run() 取消/中断 | `BaseException`(CancelledError / DryRunInterrupt)原样抛出 | 同样退款(2026-07-10 起;此前 BaseException 绕过退款吞积分) | CancelledError→status=cancelled,其余=failed |
| 4. model.run() 成功 | — | **settle**(预扣后按 `settle_cost(usage)` 差额对齐,禁止双重扣费) | status=ok,point_cost=实扣 |

### 主动取消 · resume-poll · 最终 wire(2026-08)

> **完整交接见 [§二十](./20-cancel-resume-and-wire-audit.md)**。下文为速查摘要。

**取消**:`cancel_generation(trace_id|record_id)` 仅允许取消尚未发往上游（`vendor_dispatched=False` 且无 `vendor_task_id`）的排队中任务 → `asyncio.Task.cancel` → `status=cancelled` + 退款；一旦进入 `execute_on_channel`（`mark_vendor_dispatched`）或已绑定上游任务号即拒绝取消（不杀任务、不调上游 DELETE）。目录 `supports_cancel` / `supports_remote_cancel` 统一为 `False`。

**resume-poll**:`bind_vendor_cancel` 持久化 `vendor_task_id`，并把通道写入进行中行的
`backend_provider`；宿主重启后 `resume_poll(...)`(不走 dispatch、不二次扣费)。

**统计 wire**:backend POST 前 `set_wire_from_http_body`;`record_task` 终态
`prompt` / `request_body_json` **优先最终上游载荷**,非调用方入参原文。

**预扣金额 = `model.estimate_cost(request)`**(动态计费钩子,默认 = 静态
`point_cost`):校验通过后调用一次,用于 reserve。成功后
`model.settle_cost(request, usage)` 若返回正整数,`policy.settle` **只补/退
与预扣的差额**,`result.cost_points` 与统计 `point_cost` 写成实扣。
`settle_cost` 返回 None(默认)则预扣即终扣。Seedance 2.x 用供应商 token;
gpt-image-2/2.5 用分项 token(见 [§15.2.1](./15-billing-pricing-formulas.md))。

**禁止双重扣费**:settle 绝不能按 actual 再全额扣一次。HTTP 入口
`ExternalPrepaidPolicy` 不碰 RHBind,只把实扣写进 result;调用方
对已预扣账本做同样的差额对齐。

**超时预算**:`PLUGIN_CONFIG.Dispatch_Timeout`(秒,默认 3600,0=不限,
每次 dispatch 实时读、改配置即刻生效)用 `asyncio.wait_for` 包住
"排队等并发闸 + model.run()" 全程 —— 排队发生在扣费之后,没有预算时一个
卡死的上游会占住全局并发闸拖垮后续所有任务。超时被翻译成带人话
user_message 的 `GenerationError`,按普通失败退款落库。

注意:失败路径的 `record_dispatch()` 整体 try/except 兜底**永不抛出**
(它排在退款之前,一旦抛出退款会被跳过);"先落统计再退款"的顺序不许动。

排查"扣了积分没出图":查 `RHComfyuiTaskRecord` 该次记录 —— status=failed
且退款标记为真 = 已退,用户看错了;记录缺失 = 有代码绕过了 dispatch(严重,
必须修);status=ok 但用户没收到 = 入口层发送环节问题。

## 5.2 BillingPolicy(core/billing/)

```
reserve(ctx, cost) -> BillingReservation   # 预扣;不足抛 BillingDeniedError
settle(reservation, actual=None) -> int    # 成功后差额对齐;None=预扣即终扣
commit(reservation)                        # 兼容旧调用;settle 内部会调
refund(reservation)                        # 失败退款;必须幂等(判 reservation.refunded)
```

| 实现 | 用于 | 行为 |
|---|---|---|
| `PointsBillingPolicy` | 命令 / Agent 入口 | RHBind 预扣;settle 补扣/退差 |
| `ExternalPrepaidPolicy` | HTTP 入口 | 调用方已扣费;settle 只记账实扣,不操作 RHBind |

新入口有独立钱包 → 写新的 Policy 子类并在入口构造 `DispatchContext` 时
注入;**不要在 dispatcher 里加分支**。

## 5.3 统计落库(core/telemetry/recorder.py)

`record_dispatch()` 做两件事(全部失败不影响主流程):
1. 产物落盘 `OUTPUT_PATH`;
2. `record_task()` 写 `RHComfyuiTaskRecord`(`utils/database/models.py`)。

关键列:`user_id / bot_id / task_type / task_name / prompt /
point_cost / status / entry_point(command|agent|http) / backend_provider /
elapsed_ms / error / request_body_json / extra_params_json`。

规则:
- **`prompt` / `request_body_json` 终态以 wire 为准**(§二十 §20.4);
  `begin_task` 仅写 running 快照,可被 UPDATE 覆盖;
- 上游接单（`bind_vendor_task`）时，进行中行的 `backend_provider` 写成通道名；
  同一次写入 `extra_params_json` 的 `vendor_task_id` / `vendor_channel`（resume 用）。
  终态若带上 `output.metadata.channel` 会再覆盖供应商列；空通道名不会把该列清掉。
  厂商模型 ID 与凭证脱敏仍在终态写入；
- 外部通道走同一 record_dispatch,只落 `channel` 名,**不落私有密钥**;
  wire body 中 base64 须 `mask_body`;
- 加统计维度:先在 `RHComfyuiTaskRecord` 加列(带默认值,依赖
  gsuid_core 的 exec_list 自动迁移),再在 recorder 补写入;
- 既有列不改名不删(报表与账单依赖)。

## 5.4 并发闸(core/dispatch/concurrency.py)

- 两层两档优先级并发闸（`_PriorityGate`）：
  1. 供应商全局闸（`channel_slot`，key=`channel.name`，上限 `Channel_Concurrency`，默认 100；`runninghub / rh_app / comfyui` 归一至共享池 `rh`，上限 `RH_Channel_Concurrency`，默认 1）；
  2. 模型×通道闸（`channel_slot_for_model`，上限 `min(通道基线, model.max_concurrency)`）。
- **两档前后台隔离**：调度优先级严格归一为两档 —— `dispatch_priority <= 0` 为交互式前台（tier=0），`dispatch_priority > 0` 为后台批量任务（tier=1），同档内严格 FIFO。
  - `limit >= 2` 时按 `FG_Reserved_Slots`（默认 `0` = 自动 `max(1, limit // 3)`）为前台预留槽位，后台上限 `bg_limit = max(1, limit - fg_reserved)`；`channel_has_capacity` 同步感知 `bg_limit`；
  - `limit == 1` 时前台请求优先排在所有排队后台单之前。
- **原地安全热更新**：先比较有效 `(limit, fg_reserved)`；未变时直接复用。存在在途许可或等待队列时原地调用 `reconfigure()` 并按需唤醒等待者，严禁丢弃在途闸导致突破上游并发上限；仅在空载且 `limit` 变更时替换对象。
- 排队发生在扣费之后 —— 这是有意为之（占坑即占预算），排队过长的体验问题靠 `on_progress` 回调播报；总时长兜底由 §5.1 的 `Dispatch_Timeout` 超时预算负责。

## 5.5 历史单按供应商 usage 回算

`reconcile_seedance_usage_billing`(默认 `seedance2` / `seedance2.5`):
扫 `RHComfyuiTaskRecord` 中 **status=ok、未退款、raw_response_json 能解析出
token 用量** 的行,按 `settle_*_points` 算实扣,与当前 `point_cost` 只做差额。
`apply=False` 预览;`adjust_wallet=True` 时同步改 RHBind(与预扣同一账本)。
已对齐的行跳过,可重复执行。调用方若另有任务表,用返回的 `changes[].trace_id`
自行回写,引擎不感知调用方表结构。

## 5.6 供应商对账

统计表已带 `backend_provider / backend_key_prefix / elapsed_ms / status` 维度,
聚合出口是 `RHComfyuiTaskRecord.get_provider_summaries()`(按供应商聚合
总单数/成功率/平均耗时/总积分,空 provider 的单通道历史记录不计入)+
管理员命令 `rh 供应商统计 [最近N天]`(附本次运行期熔断快照;见 §10、§13.6)。

## 5.7 逐任务操作回执（2026-08-31）

- 唯一余额仍是 `RHBind`。新增 `RHWalletOperation` 只保存同一资金事务的不可变结果，
  不保存第二份可修改余额。钱包实际主键是 `id`；操作前先拒绝重复 user/bot 候选，
  再按该行主键更新，不给所有旧绑定强加复合唯一约束。
- 公开 `WalletOperationCommand`、`charge_points_once`、`settle_points_once`、
  `refund_points_once` 及相应 `*_in_session`；查询用 `get_wallet_operation` /
  `get_wallet_job_operations`。共享事务调用方先保留写事务，再写自己的请求/job 与 RH 操作，
  最后一次 commit；内部接口不 commit，不做网络。
- 命令金额仅接受 0..2,000,000,000 的整数（不接受 bool/浮点）；相同键只认回原命令，
  更改主体/请求/目标额冲突。`declined` 结果冻结，补充额度后不会自动追扣旧命令。
- charge 预扣，settle 只做目标净额差，refund 的目标固定为 0，由已提交操作计算应退额。
  refund 已提交后，晚到的 settle 不得重新扣款；无已提交 charge 不可退款。
- `billed_delta_points` 是计费点数；三桶只是额度。unlimited、cap 或周期刷新导致的
  额度变动不等于计费金额。退款不触发周期刷新，不得把降档后高于 cap 的旧余额压低。
- 旧扣退、建钱包、查询刷新、改档和分桶补满复用同一事务内部方法；旧退款写失败向调用方抛出，
  不再返回正常余额。无 job 的旧业务不伪造新操作回执。
- 新表与唯一/金额约束由现有 Core metadata/create_all 建立；不可变触发器仅定义于
  `WALLET_OPERATION_MIGRATIONS` 并接入 `exec_list`。请求内不建表。
  旧维护回算按已冻结 external_ref + user/bot 识别新协议，在统计写入前复用同一个 settle；
  补扣不足保留已确认金额。`adjust_wallet=False` 不绕过回执改写新订单。
- 已发生新协议资金操作后，回滚不得覆盖数据库或让旧无回执代码处理新单。暂停新单也须保留
  回执查询、既有操作重放和退款识别。
- 真实 SQLAlchemy/SQLite 测试入口：`tests/test_wallet_operation_transactions.py`。
  覆盖写入故障、跨进程重放、commit 后进程终止、退款/结算竞态及旧入口刷新竞争；
  使用 pytest 临时库，拒绝生产 `GsData.db`；子进程禁用外网。
- 已持久建单的宿主调用 `submit(strict_create_once=True)`：请求级 ContextVar
  只约束该次执行，共用 HTTP client 的写请求只发一次，模型通道循环不重跑/切换。
  GET 查询及下载仍沿用原重试，不修改全局 client 或模型单例。
- `resume_poll` 缺少引用、查询网络异常及产物下载失败不再自动 finalize/refund；
  只有 `ResumeFailedError.definitive=True` 或上游明确取消代表已确认终态。
  无持久引用的 ACK 丢失由调用方自行保留不确定结果，不能重新 create。
