# HappyWan 视频生成后端

阿里云百炼 **HappyWan** 异步视频生成客户端与通道实现。

## 关键约束

- **仅支持业务空间专属域名**：`https://{WorkspaceId}.{region}.maas.aliyuncs.com/api/v1`，
  **不支持**通用 `dashscope.aliyuncs.com` / `dashscope-intl.aliyuncs.com` 域名。
  控制台通过 `DashScope_Workspace_BaseURL` 配置（若主 `HappyHorse_BaseURL_dashscope`
  已填写 `.maas.aliyuncs.com` 域名则自动复用）。
- **异步端点**：
  - 创建：`POST {base}/services/aigc/video-generation/video-synthesis`（头带 `X-DashScope-Async: enable`）
  - 轮询：`GET {base}/tasks/{task_id}`
  - 取消：`POST {base}/tasks/{task_id}/cancel`（仅 `PENDING` 排队态可取消）
- **形态**：文生视频、首帧/尾帧/首尾帧图生视频、全能参考（图/视频/音频，合计 ≤70）、
  视频编辑（`reference_task_type=edit`，强制 `ratio=adaptive`、`duration=-1`）、
  视频续写（`reference_task_type=extend`，强制 `ratio=adaptive`，仅接受视频素材）。
- **计费**：按输出分辨率 ×（输入视频时长 + 输出视频时长）计算，`settle_cost` 依据上游
  `usage`（`input_video_duration` / `output_video_duration` / `SR`）多退少补。

## 模块

- `classify.py`：请求归一化与任务形态判定（`VideoGenSpec`）
- `provider.py`：`HappyWanProvider`（继承 `HappyHorseProvider` 的异步轮询 / 取消 / wire 能力）
- `channel.py`：`HappyWanChannel`（继承 `DashScopeVideoChannel`，接入业务空间域名校验与尾帧产物下载）
