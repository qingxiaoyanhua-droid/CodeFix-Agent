# 会议 Agent 系统架构演进建议

> 基于快手一面面试中暴露的系统设计问题，针对状态管理、挂起恢复、Agent 通讯三个方向给出改进思路。

---

## 一、当前系统的核心问题

根据面试描述，现有系统的状态管理和通讯方式存在以下问题：

### 1.1 状态管理问题

```
当前设计（暴露的问题）：
┌─────────────────────────────────────────────────────┐
│  录音上传 → ASR → RAG → LLM总结 → [人工审批] → 发送  │
│                                 ↑                    │
│                           强阻塞等待                   │
│                           人不在就挂起                  │
│                           但挂起怎么存？没说清楚          │
└─────────────────────────────────────────────────────┘
```

**暴露的三个问题**：
- 挂起状态存储方式不明确（内存？DB？）
- 没有超时机制
- 断点续传只提了一句"用 checkpoint"，具体怎么实现没说清

### 1.2 Agent 通讯问题

- 整个流程是串行的 pipeline，没有真正的异步解耦
- 各 stage 之间是紧耦合的函数调用
- 提到 Kafka 但没有实现，只有"计划"
- 面试官明显感觉到矛盾：一边说"45秒很快所以阻塞无所谓"，一边又说"考虑用 Kafka 解耦"

### 1.3 Human-in-the-Loop 设计问题

- "人在审批时系统空跑还是挂起"——回答不一致
- 没有优先级概念（所有任务同等排队）
- 没有重试机制（审批拒绝后怎么重新提交？）

---

## 二、状态流转设计

### 2.1 引入明确的状态机

```python
class MeetingTaskState(Enum):
    PENDING           = "pending"           # 等待处理
    UPLOADING         = "uploading"          # 录音上传中
    ASR_PROCESSING    = "asr_processing"    # 语音转文字中
    RAG_RETRIEVING    = "rag_retrieving"    # RAG检索中
    LLM_SUMMARIZING   = "llm_summarizing"   # LLM总结中
    PENDING_APPROVAL  = "pending_approval" # 等待人工审批
    APPROVED          = "approved"          # 审批通过
    REJECTED          = "rejected"          # 审批拒绝
    SENDING           = "sending"           # 发送中
    COMPLETED         = "completed"         # 完成
    FAILED            = "failed"            # 失败
    SUSPENDED         = "suspended"         # 挂起（长时等待）
    EXPIRED           = "expired"           # 超时过期
```

### 2.2 状态流转图

```
                    ┌──────────────┐
                    │   PENDING    │
                    └──────┬───────┘
                           ▼
               ┌───────────────────────┐
               │ UPLOADING → ASR → RAG│
               │     → LLM_SUMMARIZING│
               └───────────┬───────────┘
                           ▼
               ┌───────────────────────┐
               │   PENDING_APPROVAL    │◄──────────┐
               └───────────┬───────────┘            │
                           │                        │
              ┌────────────┼────────────┐           │
              ▼            ▼            ▼           │
         ┌─────────┐  ┌──────────┐  ┌─────────┐    │
         │ APPROVED│  │ REJECTED │  │SUSPENDED│────┘
         └────┬────┘  └────┬─────┘  └────┬────┘
              ▼            │              │
         ┌─────────┐       │              │
         │ SENDING │       │              │
         └────┬────┘       │              │
              ▼            ▼              ▼
         ┌─────────┐  ┌──────────┐  ┌──────────┐
         │COMPLETED│  │(重新回到  │  │ EXPIRED  │
         └─────────┘  │ APPROVAL)│  └──────────┘
                      └──────────┘
```

### 2.3 状态持久化设计

```python
# 数据库表设计
class MeetingTask(BaseModel):
    task_id: str                    # 唯一标识
    state: MeetingTaskState          # 当前状态
    created_at: datetime
    updated_at: datetime

    # 阶段性结果（断点续传的核心）
    asr_result: Optional[str]       # ASR结果
    rag_context: Optional[List[str]] # RAG检索结果
    summary_draft: Optional[str]    # 草稿（审批用）
    approval_comment: Optional[str]  # 审批意见

    # 挂起相关
    suspended_at: Optional[datetime]
    suspended_reason: Optional[str] # 挂起原因（等待谁审批）
    timeout_at: Optional[datetime]   # 超时时间
    resume_token: Optional[str]     # 断点续传token

    # 重试相关
    retry_count: int = 0
    max_retries: int = 3
    last_error: Optional[str]

    # 元信息
    file_path: str
    speaker_count: Optional[int]
    owner_id: str                   # 任务发起人
    approver_id: Optional[str]      # 当前待审批人
    priority: int = 0               # 优先级
```

---

## 三、挂起与恢复机制

### 3.1 挂起触发条件

```python
def should_suspend(task: MeetingTask, current_state: str) -> Tuple[bool, str]:
    """判断是否应该挂起"""

    # 条件1：等待人工审批，且审批人不在
    if current_state == "pending_approval":
        approver_status = get_approver_status(task.approver_id)
        if approver_status == "offline":
            return True, "approver_offline"

        # 审批人在线但长时间未响应（> 30分钟）
        if task.waiting_duration > timedelta(minutes=30):
            # 降级：发给备用审批人
            send_to_backup_approver(task)

    # 条件2：外部依赖超时（内网API不可用）
    if current_state == "rag_retrieving" and api_timeout:
        return True, "api_timeout"

    # 条件3：任务优先级低，资源紧张
    if get_queue_depth() > THRESHOLD_HIGH and task.priority < 3:
        return True, "low_priority_backoff"

    return False, ""
```

### 3.2 断点续传实现

```python
class CheckpointManager:
    """断点管理器 - 保证任务可恢复"""

    def save_checkpoint(self, task_id: str, stage: str, result: dict):
        """保存检查点"""
        checkpoint = {
            "task_id": task_id,
            "stage": stage,
            "result": result,
            "saved_at": datetime.now(),
            "version": get_pipeline_version()  # 防止版本不一致
        }

        # 同时写DB和Redis（双写保证）
        db.save(checkpoint)
        redis.hset(f"checkpoint:{task_id}", mapping=checkpoint)

        # 记录完整操作日志（用于审计和回放）
        event_log.append({
            "task_id": task_id,
            "action": "checkpoint_saved",
            "stage": stage
        })

    def restore_checkpoint(self, task_id: str) -> dict:
        """从检查点恢复"""
        # 优先从Redis读（快），fallback到DB
        checkpoint = redis.hgetall(f"checkpoint:{task_id}")
        if not checkpoint:
            checkpoint = db.load(task_id)

        return checkpoint

    def clear_checkpoint(self, task_id: str):
        """任务完成后清理检查点"""
        redis.delete(f"checkpoint:{task_id}")
        db.delete(task_id)
```

### 3.3 恢复后处理

```python
async def resume_task(task_id: str):
    """断点续传的核心逻辑"""
    task = get_task(task_id)
    checkpoint = checkpoint_manager.restore_checkpoint(task_id)

    current_stage = checkpoint["stage"]

    # 根据checkpoint恢复对应stage
    if current_stage == "asr_processing":
        # ASR已完成，直接跳过，进入RAG
        await stage_rag(task, checkpoint["result"])
    elif current_stage == "llm_summarizing":
        # LLM总结已完成，跳到审批
        await send_for_approval(task, checkpoint["result"])
    elif current_stage == "suspended":
        # 从挂起恢复，通知审批人
        await notify_approver_resume(task)
```

---

## 四、Agent 通讯方式演进

### 4.1 当前 vs 演进对比

```
❌ 当前（串行紧耦合）：
  Stage1() → Stage2() → Stage3() → Stage4()
             ↑ 问题：任何一个环节慢，全链路阻塞

✅ 演进方案1（消息队列解耦）：
  ┌────────┐    Kafka     ┌────────┐    Kafka     ┌────────┐
  │ Stage1 │ ──────────► │ Stage2 │ ──────────► │ Stage3 │
  └────────┘             └────────┘             └────────┘
       │                                             │
       ▼                                             ▼
  ┌────────┐                                   ┌────────┐
  │  Human │ ◄──────────────────────────────── │ Stage4 │
  │Approval│           WebSocket通知             └────────┘
  └────────┘

✅ 演进方案2（事件驱动 + Actor模式）：
  ┌──────────────┐
  │ MeetingAgent │  (Orchestrator)
  │   (主调度)   │
  └──────┬───────┘
         │ 发送命令 / 订阅事件
    ┌────┴────┬──────────────┐
    ▼         ▼              ▼
  ┌──────┐ ┌──────┐      ┌──────┐
  │ ASR  │ │ RAG  │      │ LLM  │
  │Actor │ │Actor │      │Actor │
  └──┬───┘ └──┬───┘      └──┬───┘
     │         │            │
     └─────────┴────────────┘
              │ 事件总线 (EventBus)
              ▼
         ┌──────────┐
         │ Human-in- │
         │ the-Loop │
         └──────────┘
```

### 4.2 Kafka 实现方案

```python
# 生产者端：每个stage处理完成后发送事件
class StageProducer:
    async def emit(self, topic: str, event: dict):
        await kafka.send(
            topic=topic,
            value=event,
            key=event["task_id"]  # 同一task的消息保证顺序
        )

# Stage之间的事件流
TOPICS = {
    "meeting.uploaded":    "asr-processor",
    "asr.completed":      "rag-processor",
    "rag.completed":       "llm-summarizer",
    "summary.ready":       "approval-service",
    "approval.approved":   "sender-service",
    "approval.rejected":   "llm-summarizer",  # 驳回后打回重做
}

# 消费者端：每个stage作为独立consumer group
class ASRProcessor:
    async def process(self, message: KafkaMessage):
        task_id = message.value["task_id"]
        audio_url = message.value["audio_url"]

        result = await asr_service.transcribe(audio_url)

        # 保存checkpoint
        checkpoint_manager.save_checkpoint(task_id, "asr_completed", result)

        # 发送到下一stage
        await producer.emit("asr.completed", {
            "task_id": task_id,
            "result": result,
            "timestamp": datetime.now().isoformat()
        })
```

### 4.3 Human-in-the-Loop 异步化

```python
# 审批服务：独立部署，不阻塞主流程
class ApprovalService:
    async def request_approval(self, task: MeetingTask):
        # 生成审批链接
        approval_url = generate_approval_url(task)

        # 发送通知（多渠道）
        await notify(
            user_id=task.approver_id,
            channel="wechat|email|webhook",
            message=f"会议纪要待审批: {task.title}",
            action_url=approval_url
        )

        # 任务进入"待审批"状态，继续处理其他会议
        # （不阻塞！这就是Kafka解耦的核心价值）

    async def handle_approval_callback(self, task_id: str, approved: bool, comment: str):
        if approved:
            await producer.emit("approval.approved", {
                "task_id": task_id,
                "approved_by": current_user_id,
                "comment": comment
            })
        else:
            # 驳回：记录反馈，打回LLM重新总结
            await producer.emit("approval.rejected", {
                "task_id": task_id,
                "rejection_reason": comment,
                "original_draft": get_draft(task_id)
            })

            # 触发重做流程
            await schedule_retry(task_id, delay_seconds=60)
```

### 4.4 WebSocket 实时推送（替代轮询）

```python
# 后端：审批状态变化时主动推送
class WebSocketManager:
    async def notify_task_update(self, task_id: str, event: dict):
        """推送任务状态更新到前端"""
        await self.manager.send_to_user(
            user_id=get_task_owner(task_id),
            message={
                "type": "task_update",
                "task_id": task_id,
                "state": event["state"],
                "preview": event.get("summary_preview"),
                "approver_feedback": event.get("comment")
            }
        )

# 前端订阅示例
ws = new WebSocket("wss://api/meeting/tasks/stream")
ws.onmessage = (e) => {
    const update = JSON.parse(e.data);
    if (update.type === "task_update") {
        updateTaskUI(update.task_id, update.state, update.preview);
    }
    if (update.type === "approval_required") {
        showApprovalModal(update);
    }
};
```

---

## 五、完整的异步工作流设计

### 5.1 整体架构图

```
┌─────────────────────────────────────────────────────────────────┐
│                         前端（Web / App）                         │
│   拖拽上传录音 │ 实时任务状态 │ 审批弹窗 │ 历史记录查询             │
└────────────────────────────┬────────────────────────────────────┘
                             │ HTTP / WebSocket
                             ▼
┌─────────────────────────────────────────────────────────────────┐
│                      API Gateway                                 │
│         统一入口 │ 鉴权 │ 限流 │ 路由                             │
└────────────────────────────┬────────────────────────────────────┘
                             │
         ┌───────────────────┼───────────────────┐
         │                   │                    │
         ▼                   ▼                    ▼
┌─────────────────┐  ┌─────────────────┐  ┌─────────────────┐
│   Kafka         │  │  Approval       │  │  State          │
│   Event Bus     │  │  Service       │  │  Manager        │
│                 │  │                 │  │                 │
│ topics:         │  │ - 生成审批链接  │  │ - 状态机管理    │
│  asr.*          │  │ - 多渠道通知   │  │ - checkpoint    │
│  rag.*          │  │ - 超时处理     │  │ - 事件日志      │
│  llm.*          │  │ - 催办机制     │  │                 │
│  approval.*     │  │                 │  │                 │
│  sender.*       │  │                 │  │                 │
└────────┬────────┘  └────────┬────────┘  └────────┬────────┘
         │                    │                    │
         ▼                    ▼                    ▼
┌────────────┐ ┌────────────┐ ┌────────────┐ ┌────────────────┐
│ ASR Worker│ │RAG Worker │ │LLM Worker  │ │  PostgreSQL    │
│(FunASR)   │ │(BGE+QAnyt)│ │(Qwen2.5-2B)│ │  + Redis      │
└────────────┘ └────────────┘ └────────────┘ │  (状态持久化)  │
         │              │              │    └────────────────┘
         └──────────────┴──────────────┘
                    │
                    ▼
         ┌─────────────────────┐
         │  Human-in-the-Loop  │
         │  审批节点（异步）     │
         └─────────────────────┘
                    │
                    ▼
         ┌─────────────────────┐
         │  Sender Service     │
         │  (内网API任务派发)   │
         └─────────────────────┘
```

### 5.2 关键设计决策

| 设计点 | 方案选择 | 理由 |
|--------|---------|------|
| 消息队列 | Kafka | 面试提到了，有计划；适合高并发、可持久化、顺序保证 |
| 状态存储 | PostgreSQL + Redis | PostgreSQL存完整状态，Redis做缓存加速查询 |
| 超时处理 | 审批超时30min后降级发给备用审批人，超过24h自动过期 | 防止任务永远挂起 |
| 重试策略 | 驳回后延迟1min重做，最多3次 | 避免无限循环 |
| 并发控制 | Kafka consumer group + 限流 | 防止下游服务过载 |

---

## 六、面试回答改进建议

如果二面被问到这套系统的状态管理，可以这样回答：

### 回答模板

> "我们设计了一个七状态的状态机，覆盖从上传到完成的完整生命周期。每个阶段处理完成后都会写 checkpoint（同时落 DB 和 Redis），保证任务可中断可恢复。
>
> 人工审批环节是异步非阻塞的——审批请求通过多渠道（企业微信/邮件）发出，任务在 Kafka 里排队等待。审批人回来后通过审批链接处理，结果通过 WebSocket 实时推送给前端。
>
> 目前这块是单机实现的，还没有上 Kafka。我规划的是每个处理 stage 作为独立的 Kafka consumer group，通过事件驱动替代当前的串行调用，这样任何一个环节慢了都不会阻塞其他会议的处理。"

### 关键技术点（二面可以主动提）

1. **状态机 + checkpoint** 是标配，要能画出状态流转图
2. **Kafka 的 consumer group 概念** 要理解：每个 stage 独立消费，横向扩展
3. **幂等性**：会议发送是不可逆的，要说清楚怎么保证不重复发送
4. **超时降级**：审批超时怎么处理，是转派还是过期

---

## 七、还需要想清楚的问题

以下几个问题是面试官很可能继续追问的，建议提前想清楚：

1. **如果审批人离职了怎么办？** — 转派机制、代理审批
2. **如果 LLM 服务挂了怎么办？** — 降级策略、兜底方案
3. **同一场会议多次提交怎么处理？** — 去重机制、幂等保证
4. **Kafka 消息顺序怎么保证？** — 同一 task_id 用相同的 partition key
5. **checkpoint 和 Kafka 消费进度的一致性？** — 事务性写入方案
