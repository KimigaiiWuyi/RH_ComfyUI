# 四、通道与供应商(负载均衡 / 熔断)

## 4.1 概念

- `ProviderChannel`(`core/channels/channel.py`):全模态通用的粗粒度通道
  抽象 —— 凭证管理 + 可用性 + `invoke()` 执行。
- `ChannelBinding(channel, vendor_model)`:模型 × 通道绑定;`vendor_model`
  是该通道下的厂商模型 ID(同一逻辑模型在不同家的 ID 不同)。
- 一个模型 `channel_bindings()` 返回多个绑定 = 自动参与负载均衡与熔断切换。
- `LocalChannel`:单执行路径模型(如 ComfyUI 本地)用,仅提供 name/weight
  让统计口径统一。
- `AdapterChannel`(`models/bridge.py`):把旧 Adapter 适配为 ProviderChannel。

与 `SeedanceProvider` 的关系:后者是视频领域细粒度(render/parse/poll)
抽象,保留;ProviderChannel 是全模态粗粒度抽象,可用薄包装适配。

## 4.2 写一个新通道

```python
class MyGatewayChannel(ProviderChannel):
    name = "my-gateway"
    weight = 5  # weighted 策略权重:官方直连高,代理低

    async def check_available(self) -> bool:
        # ★ 只读配置,禁止网络探测(路由阶段批量调用)
        from ...rh_config.comfyui_config import SERVICE_CONFIG

        return bool(SERVICE_CONFIG.get_config("my_gateway_key").data)

    async def unavailable_reason(self) -> str:
        return "未配置 my_gateway_key"

    async def invoke(self, **kwargs) -> NodeOutput:
        try:
            ...  # 调 utils/backends 里的客户端(POST 建单)
        except httpx.HTTPStatusError as e:
            raise ChannelError.from_http(
                e.response.status_code,
                stage="create",
                channel=self.name,
                message=f"上游拒绝: {e}",
            )
        except httpx.TransportError as e:
            raise ChannelError.from_transport(e, stage="create", channel=self.name)
```

**错误翻译是通道的义务**:上游异常必须翻译为 `ChannelError`,但**后端只报
事实**(HTTP 状态码 / 传输异常 / 出错阶段),`retryable` / `transient` /
换源 / 熔断全部由内核统一推导 —— **不要再手写这两个标志位**。

- HTTP 状态 → `ChannelError.from_http(status, stage=...)`,stage 取
  `create`(建单 POST)/`poll`(轮询 GET)/`result`(取件下载)/`other`。
  分类规则(HTTP 状态 → kind × phase)集中在
  `core/channels/failure.py::classify_http`:
  401/402/403 → AUTH_OR_QUOTA;408 → PROVIDER_FAULT;429 → RATE_LIMITED;
  其余 4xx → INVALID_REQUEST(不换源不计健康);≥500 → PROVIDER_FAULT。
  create 阶段 4xx 与 503 = REJECTED(确定没建单,strict 也换源),
  其余 5xx(500/502/504)= AMBIGUOUS(可能已建单,strict 不换源);
  poll/result 阶段一律 ACCEPTED(已有上游任务号,绝不重复建单)。
- 传输异常 → `ChannelError.from_transport(exc, stage=...)`:
  连不上(ConnectError/ConnectTimeout/PoolTimeout)= BEFORE_SEND;
  其他传输错误 create = AMBIGUOUS、poll/result = ACCEPTED。
- 语义错误显式声明 `kind`/`phase`:NO_TASK_ID → PROVIDER_FAULT+REJECTED;
  TASK_FAILED → TASK_FAILED+ACCEPTED;MEDIA_UPLOAD_FAILED / 素材不支持 →
  CAPABILITY+BEFORE_SEND;缺凭证 → AUTH_OR_QUOTA+BEFORE_SEND;
  参数类 → 不给 kind 的 `retryable=False`(推导 INVALID_REQUEST)。
- 429/503 仍是 transient(`retryable` 且原通道可退避),但现在是推导值:
  RATE_LIMITED 或 PROVIDER_FAULT+http_status=503 自动为 transient。
  有备选通道时 transient **立即换源**;仅单通道时才在原地指数退避
  (`transient_retry_*`,累计最长 3600s)。

## 4.3 给现有模型加一家供应商

在模型的 `channel_bindings()` 里追加绑定:

```python
def channel_bindings(self) -> list[ChannelBinding]:
    return [
        ChannelBinding(OfficialChannel(), vendor_model="doubao-seedance-2-0-260128"),
        ChannelBinding(MyGatewayChannel(), vendor_model="dreamina-seedance-2.0"),
    ]
```

Seedance 系列(`SeedanceVideoModel`)已改为多 ChannelBinding:
`channel_bindings()` 用 `builtin_seedance_channels()` 拼出 ark + runninghub,
`backend_models`(node_def)提供各家 vendor model id;加一家内置供应商就在
这里加一个 `SeedanceProviderChannel`。

`NodeDef.provider` 是**家族 id**(如 `ark` / `gateway` / `aifoundation`),
不是通道实例名。锁死家族时:`lock_bindings_to_provider_family`
(内置表命中只留该条;否则收 `name==家族` 或以 `{家族}_` 开头的外部通道)。
钉扎 `GenerationRequest.channel` 仍必须是 `channels[].name` 实例名
(如 `gateway_slot1_seedance`),传家族名 `gateway` 会 `ValidationError`。

### 4.3.1 外部插件为既有模型加一家供应商(通用扩展点)

不改开源仓库、给任意已注册模型追加一条通道:外部插件构造自己的
`ProviderChannel`(自带凭证面板),经 `channel_registry.register_binding()`
注入:

```python
from RH_ComfyUI.core import channel_registry

channel_registry.register_binding("gpt-image-2", MyAzureChannel())
```

所有桥接模型(`_PipelineBackedMixin.channel_bindings()`)都会自动并入
`channel_registry.bindings_for(self.name)`,与内置通道一起参与负载均衡。
通道自身的 `check_available()` 决定是否被选用(没填 key / 并发占满 →
返回 False 自动让路),`invoke()` 出错抛 `ChannelError(retryable=True)`
则切下一通道。

兼容上游时优先**继承内置通道**而不是新写:`KlingChannel` 暴露 async 钩子
`_prepare_submit(request) -> KlingSubmit`(默认调 `prepare()` 组装),
子类可覆写它在组装前后预处理输入媒体(如把 base64 转存成 URL),
其余建单/轮询/计费逻辑原样复用。

## 4.4 负载均衡与熔断(core/routing/balancer.py + core/channels/health.py)

- 健康状态机(`core/channels/health.py::ChannelHealth`)用两级 key:
  **group 级** `channel.health_group()`(共享同一上游端点的通道返回同值,
  默认 `self.name`;纯读配置、零网络)→ 吃 PROVIDER_FAULT / AUTH_OR_QUOTA;
  **member 级** `(模型, 通道)` → 吃 TASK_FAILED 与旧式无 kind 的 record_failure。
  RATE_LIMITED 只在 member 上写 15s `throttled_until`(降权不熔断);
  INVALID_REQUEST / CAPABILITY 不写任何健康。
- 状态:CLOSED →(连续失败 ≥ `Failure_Threshold`,0=不熔断)→ OPEN,
  冷却 `min(base·2^opens, max) ±20%` 抖动(base=`Circuit_Base_Cooldown` 30s,
  max=`Circuit_Max_Cooldown` 900s;AUTH_OR_QUOTA 起步 ×20);
  到期 → HALF_OPEN 只放一个探测(lease 900s 自动释放);
  探测成功 → CLOSED 清零,失败 → 立即重 OPEN 且冷却翻倍。
- `order_candidates(strict=...)` 排序 = [可探测的 HALF_OPEN(strict 下仅当
  上次失败为 BEFORE_SEND/REJECTED 才排前)] + CLOSED(按策略) + 节流中 +
  OPEN(按到期升序兜底)+ 不可探测的 HALF_OPEN;全灭兜底语义不变。
- `begin_attempt()` 在 HALF_OPEN 时原子占探测令牌,被占且还有备选 → 返回
  None 先跳过(主循环末兜底再试);每次尝试恰以
  record_success / record_failure / end_attempt 之一收尾(finally 保证)。
- `health_snapshot()` 保留旧键 `{scope}/{member}` → `failure_count` /
  `circuit_open`,新增 `state` / `cooldown_remaining` / `last_kind` /
  `last_phase` / `opens` 及 `group:<名>` 条目。
- 策略与阈值读 PLUGIN_CONFIG 通用键 `Load_Balance_Mode` / `Failure_Threshold` /
  `Circuit_Base_Cooldown` / `Circuit_Max_Cooldown`,每次决策实时读取。
- **四种策略**(`Load_Balance_Mode`,仅 CLOSED 桶内排序,熔断/节流桶语义不变):
  - `round_robin`:按 scope 轮询;
  - `weighted`:**只有第一抽**按权重随机,其余候选跟在后面(不是加权分布全序);
  - `least_failures`:按 member 连续失败数升序;
  - `priority_failover`:按 `channel.weight` 降序,同权重内部轮询;
    某通道**任一在途任务**超过 `Priority_Stuck_Minutes`(默认 15 分钟)未交付,
    该通道降级 —— 排序时稳定移到非降级通道之后,新请求转投低权重通道。
    滞留任务本身不重路由(上游已受理)。恢复条件二选一:
    (a) 滞留任务交付(成功/失败/取消);(b) 通道负载(在途+本地排队)
    < `Priority_Queue_Cap`(默认 150)× `Priority_Recover_Percent`(默认 20%)
    —— 负载恢复后已滞留任务被 ack,不再重复触发,只有**新**滞留才再次降级。
    降级/恢复转换打日志(`[priority_failover]`)。
- priority_failover 注意:
  - 滞留统计是**进程内**计数,重启清零;`resume_poll` 恢复的任务不计入;
  - 跟踪按 `channel.name` 全局聚合(跨模型/跨 scope),全模式都记录,
    切换策略即刻生效;`attempt_started/finished` 在两层并发闸**之内**,
    排队等待不算滞留;
  - `Channel_Concurrency` 应 ≥ `Priority_Queue_Cap`,否则在途数永远到不了
    上限,负载恢复判定失真;
  - `priority_snapshot()` 仅供调试,不进任何 HTTP 响应。
- `run()` 先写健康再决策(strict 也记):INVALID_REQUEST 不记;参数类
  (`retryable=False`)不换源直接抛 —— 与旧语义一致。
- **审核/版权拦截按 INVALID_REQUEST(轮询终态)**:`is_content_violation_message`
  (`core/channels/failure.py`)对供应商失败文案做保守子串匹配(ark 错误目录
  英文片段/错误码、网关安全拦截串、中文文案;故意不匹配裸「审核」/「版权」)。
  Seedance 系异步视频任务只在 poll 终态 FAILED 才暴露审核/版权拒答,命中时
  `kind` 翻为 INVALID_REQUEST(不换源、不计健康)而非 TASK_FAILED ——
  因为同一段违规内容换一家通道必然再败(白烧钱),且健康通道不该被
  用户内容熔断。gemini PROHIBITED_CONTENT 是同一口径的先例。
- **请求钉扎**:`GenerationRequest.channel`(或 `params.channel`)指定
  `GET /models` 的 `channels[].name`。空 / `auto` = 上表负载均衡。
  指定名称则只走该通道名(同名多路仍可互切),不切到其它名称;
  名称不在该模型声明列表、或当前 `check_available()` 为 False
  → `ValidationError`(dispatcher 在扣费前拦截)。
  公开函数:`api.resolve_channel_pin(model, channel)` 供调用方预扣前校验。

## 4.5 轮询型上游

"创建任务 → 轮询终态"型上游用 `PollingChannelMixin`
(`core/channels/polling.py`)提供的通用骨架,不要自己写 while+sleep。
模型侧把 `execution_mode` 声明为 `async_poll`(HTTP 清单会透出,
调用方据此展示进度条)。

### 4.5.1 网络抖动重试(与模型无关)

上游 HTTP 的 **ReadError / ConnectError / 超时** 等传输层失败,在发出请求的
那一层等 **5 秒再发同一请求**,共 **5 次**;五次都失败才向上抛
`POLL_NETWORK_ERROR` / `PROVIDER_NETWORK_ERROR`。实现:

- `utils/backends/http_retry.py`:`RetryingAsyncClient` / `call_with_network_retry`
- Seedance / HappyHorse / MiniMax H3 的 `_get_client()` 已换成该 client,
  网关 Seedance GET 轮询走同一路径
- **不要**在 `poll_until_done` 再套一层同样的 5×5s(会变成 25 次)

HTTP 4xx/5xx **响应**不是网络抖动,不走这层;轮询 GET 的 408/429/5xx
由 `PollErrorTolerance`(`core/channels/polling.py`)在窗口内(默认 600s)
退避吸收 —— 上游已受理的任务不再因轮询抖动被判失败或重复建单;
窗口耗尽后抛原有错误码(phase=ACCEPTED,推导 retryable=False)。
