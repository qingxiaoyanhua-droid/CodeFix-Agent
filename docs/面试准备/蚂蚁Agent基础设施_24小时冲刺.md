# 蚂蚁 Agent 基础设施面试：24 小时冲刺

## 一、岗位真正要的人

这不是只考“会不会调用大模型”。面试官想确认你能否把一个 Agent 做成可复用、可治理、可恢复、可扩展的平台。回答任何题都尽量落到五层：

`开发者入口/SDK -> 控制面 -> Runtime 执行面 -> 安全与资源隔离 -> 可观测和评测闭环`

你的项目最强的证据链是：修复 Runtime（任务规划、模型路由、工具调用）+ ShellSandbox（执行边界）+ checkpoint/recovery（长任务可恢复）+ MCP/Skill（扩展）+ Prometheus/OTel/Badcase Eval（可观测与质量闭环）。

不要把当前项目讲成“已上线分布式 K8s 平台”：它是单机/同进程的 Agent Infra 原型。生产化演进要明确说明为 K8s Job 或 Worker Pool、队列、数据库状态机、容器隔离和 IAM 委托身份。

## 二、90 秒项目开场

“我做的是一个面向代码修复的 Agent Runtime 原型，目标不是只生成代码，而是把生成、工具执行、验证、恢复和评测闭环做成可治理的基础能力。

任务进入后，Manager 按状态驱动 Solver、Reviewer 和 Memory；编译、测试、AST 分析、Ruff 等保留为确定性工具，避免模型自己判断是否成功。执行层用 Sandbox 做超时、输出和工作目录约束；长任务每轮保存 checkpoint，失败后可以从最近状态恢复。对外把文件检索、Git 和影响分析封装为 MCP 工具，并用 Skill 沉淀可复用修复经验。最后通过结构化审计日志、Prometheus、OpenTelemetry、Badcase 回归集记录质量、耗时、模型调用和成本。

当前实现是单机原型；如果面向多租户生产，我会把控制面和执行面拆开：控制面负责策略、配额、状态机和调度，执行面使用隔离 Worker/Job 执行工具，状态和事件放到持久化存储与消息队列中。”

## 三、昨晚补强的三条：怎样诚实地讲

### 1. 多 Agent 修复编排

**你可以说：**“我把代码修复拆成 Manager 驱动的多角色工作流：Solver 产出候选修复，Reviewer 用编译、测试、AST、Ruff 做确定性验证，Memory 沉淀可复用经验。Manager 根据验证结果决定成功、继续重试、请求人工介入或失败收敛。这样模型只负责不确定的推理，正确性由确定性工具兜底。”

**被问‘是不是并行、多机分布式？’：**“不是。当前是同进程、Supervisor 主导、固定阶段的同步编排，目标是先把状态、验证与可恢复性做对。编译、测试、静态检查可以演进为 fan-out 并行验证，但没有压测前我不会宣称延迟收益。多机化需要再补任务队列、幂等键和分布式 trace。”

### 2. Harness 收敛控制

**你可以说：**“我把 Agent 当成受预算约束的执行器，而不是无限 ReAct。运行时有最大轮数、循环检测、模型调用/上下文预算、失败重试和 checkpoint；任务若没有取得新信息或重复调用同类工具，就停止无效探索，并保留可恢复状态。”

**被问‘收敛的判据是什么？’：**“成功判据是确定性验证通过；失败收敛有四类终止原因：最大轮数、重复轨迹/循环、预算耗尽、不可恢复的工具或环境错误。每一种都作为结构化终止原因写入 event 和指标，后续才能分析循环率与单位修复成本。”

**要诚实补一句：**“当前项目的轮数、循环、token 和模型调用控制分布在多个组件，下一步我会收敛为统一的 HarnessBudget/ExecutionPolicy，并在每个 phase 强制检查。”

### 3. Eval-Driven Badcase 飞轮

**你可以说：**“最终失败并不是只写一条日志，而是注册为 Badcase，记录尝试轨迹与失败阶段。经人工确认后进入固定回归集；后续每次改 Prompt、Skill、模型路由或工具策略，都用同一批样本回归。现在还记录已修复 Badcase 的复发率，避免只看一次性的 pass@1。”

**被问‘如何做归因？’：**“我按路由/检索/生成/编译/测试/工具/安全拒绝/预算/环境分阶段归因。目的不是找一个漂亮标签，而是确定该改 Prompt、RAG、Tool、Sandbox、策略还是模型。”

**不要填数字：**没有固定基线和多次 run 的数据，就不要写完成率、循环率或成本下降。回答为“指标字段和统计口径已接入，下一步用固定回归集跑基线和对照实验”。

## 四、MCP 专题：从概念到项目实现

### 1. 30 秒回答

“MCP 是模型与外部能力之间的标准连接协议。我在项目里把文件检索、Git、渐进式上下文构建和 AST 影响分析封装为 MCP tools。Client 通过 stdio 连到 MCP Server，先发现 tool schema，再按 schema 调用；服务端统一经过工具注册、参数校验和 workspace 范围约束后，才调用具体实现。它让工具可发现、可替换、可被不同 MCP Client 复用，但 MCP 本身不等于授权和沙箱，执行权限仍必须由 Runtime 的策略层控制。”

### 2. 项目实现链路

`Cursor/Claude Desktop/自定义 Client -> stdio -> src/mcp/cli.py -> src/mcp/server.py -> ToolRuntime/ToolSpec -> filesystem / git / impact tools`

1. `cli.py --stdio` 使用官方 MCP SDK 建立 stdio transport 和初始化握手；未安装 SDK 时直接失败，不静默降级为伪协议。
2. `server.py` 维护工具 schema 和注册表：工具名称、用途、输入 JSON Schema、实现函数在同一处可发现。
3. `ToolRuntime` 统一承载工具调用；具体工具返回结构化结果，而不是让模型解析散乱 stdout。
4. 文件系统工具包含 `glob_files`、`search_code`、`build_progressive_context`；Git 工具包含 `get_diff`、`get_blame`、`get_status`；影响分析工具基于 AST 返回调用方、潜在副作用和调用链深度。
5. 启动时传入 `--workspace-root` 限定允许访问的仓库根目录，避免把任意本机路径暴露给外部 Client。

### 3. 为什么需要 MCP，而不直接 Python 函数调用？

在 Agent 内部，直接 Python 调用当然更短路径；MCP 的价值是边界标准化：工具可被 Cursor、Claude Desktop 或其他 Client 发现和复用；输入输出有 schema；工具提供者可以独立演进。我的取舍是：核心高频、本进程工具可走直接 Runtime 调用；需要跨 Client/跨进程复用的能力通过 MCP 暴露。

### 4. 高频追问短答

**MCP 工具如何做安全？** 先区分协议和安全：MCP 只做互操作。生产需要鉴权绑定 tenant/主体，按 ToolSpec 做 allowlist 与参数校验，workspace/资源范围约束，工具副作用分级，对写操作审批与审计；代码执行仍进 sandbox。

**如何防 Prompt Injection 调工具？** 模型输出不能直接等于授权。工具参数必须 schema 校验、服务端重新做路径和权限校验；高风险工具要求显式 policy/human approval；系统提示中的指令不应改变服务端权限边界。

**Schema 如何演进？** 工具名和 schema version 化；新字段给默认值并向后兼容；破坏性变更发布新工具版本，旧版本保留一段迁移期；调用日志记录 tool/version/参数摘要，便于回放与定位。

**工具调用失败怎么办？** 工具返回结构化错误码、可重试标记和安全脱敏信息。Runtime 根据错误类别决定短暂重试、切换检索策略、降级或终止；不能把异常栈原样塞回模型，更不能把权限/路径细节泄露给调用方。

**MCP Server 如何扩展？** 先实现纯函数工具，再加 JSON schema 和 ToolSpec/注册表，补单测、权限策略、指标和审计。新工具不应绕过 Runtime 的预算、超时和 trace。

### 5. 你能主动抛出的工程点

“我特意把 `build_progressive_context` 做成分级检索：失败时逐级扩大搜索范围，但给 token budget 上限。它避免 Agent 一上来把整个仓库塞入上下文，也让检索成本和召回范围可以观测和调优。”

“影响分析工具不是让模型凭感觉判断改动风险，而是基于 AST 找调用关系与潜在副作用；模型负责规划，静态分析负责证据。”

## 五、六层 ShellSandbox：必须吃透

### 1. 90 秒总回答

“代码修复 Agent 会执行模型生成的代码，因此我把 Sandbox 设计成六层纵深防御，而不是只设置一个 timeout。

第一层是语言白名单，只运行明确支持的 Python、Node 或编译型语言；第二层是危险模式拦截，先阻断明显的命令执行、删除、外联和进程派生代码；第三层是独立子进程和干净环境，避免污染 Agent 主进程；第四层是临时工作目录，把代码和编译产物放在可清理的 workspace；第五层是资源上限，包括 wall-clock timeout、内存、文件大小、输出大小和进程树终止，防止死循环、fork bomb 和日志炸弹；第六层是退出码与结果校验，只有进程成功退出且测试标志通过才把结果交给 Agent。

此外，工具调用前还有 ToolGuard：按 capability、scope、风险等级、频率和审批做授权，调用后做 PII 脱敏和审计。当前实现是轻量进程级护栏；生产环境我会把执行面放到容器或 microVM，并补 namespace、cgroup、seccomp、只读根文件系统和默认断网，防住恶意代码的逃逸和横向移动。”

### 2. 六层逐层讲

| 层 | 当前项目怎么做 | 防什么 | 不能防什么 / 面试必须主动承认 |
|---|---|---|---|
| 1. 准入白名单 | `allowed_languages` 限制可执行语言 | 未安装/未知 runtime、扩大攻击面 | 合法语言自身仍可执行恶意逻辑 |
| 2. 危险模式 | 正则检测 shell、危险 Python builtin、fork bomb 等 | 明显的 `rm -rf`、`curl|sh`、`os.system` | 正则可被编码、间接调用绕过，不能是唯一安全边界 |
| 3. 子进程与干净环境 | `subprocess.Popen`、独立会话、clean env | 崩溃污染、环境变量泄漏、子进程遗留 | **不是 PID namespace**；子进程仍共享宿主内核和权限 |
| 4. 临时 workspace | `cwd=work_dir`，代码/编译产物写临时目录，完成清理 | 残留文件、并发任务互相污染 | 仅设 cwd 不会拦截绝对路径访问；生产要 mount namespace + 只读 rootfs |
| 5. 资源限制 | timeout、输出截断、Unix `RLIMIT_AS/FSIZE/CORE`；Windows Job Object 限内存/进程数；超限杀进程树 | 死循环、内存耗尽、磁盘膨胀、日志炸弹、后台子进程 | 还应限制 CPU 配额、PID、磁盘配额、网络带宽；生产用 cgroup v2 |
| 6. 结果验证 | `exit_code == 0` 且无 resource error；测试层再找 `ALL_TESTS_PASSED` | 把编译错误/超时/运行时异常误判成成功 | exit 0 不代表业务正确，仍要单测、静态分析和 reviewer 验证 |

### 3. 面试官追问时的关键纠偏

**“独立子进程是不是进程隔离？”**

不是安全意义上的完整进程隔离。它只是把执行从 Agent 主进程剥离，便于 kill、回收和清理环境；没有新的 PID namespace、用户 namespace 或内核边界。生产上至少使用容器，风险更高时使用 gVisor/Kata/microVM。

**“临时目录能不能防止删宿主机文件？”**

不能单独保证。`cwd` 只决定相对路径起点，绝对路径仍可能访问宿主资源。所以它只是减少污染和便于清理；强文件系统隔离需要 mount namespace、只读 rootfs、受控 writable volume，以及非 root 用户。

**“危险正则可靠么？”**

不可靠到可以作为安全边界。它用于早期、低成本拦截已知危险模式，减少误调用；真正边界是权限、隔离、资源限制和网络策略。面试里主动说出这点比说“我拦住了恶意代码”更专业。

**“资源耗尽怎么处理？”**

先分资源：墙钟时间靠 timeout；内存靠 RLIMIT/cgroup memory.max；文件和 core dump 靠 RLIMIT_FSIZE/CORE；输出靠 max output；进程树靠新 session + killpg/Windows Job；生产还应加 CPU quota、PID max、磁盘 quota 和 egress 限制。资源超限要结构化记录为 `Timeout`、`OutputLimitExceeded` 等错误码，进入 Badcase 和指标，而不是只返回一段 stderr。

### 4. ToolGuard 与 ShellSandbox 的边界

ToolGuard 在“调用前后”决定**能不能调用、以什么权限调用、是否要审批、结果是否脱敏**；ShellSandbox 在“执行时”限制**代码能占多少资源、在哪个工作区运行、异常如何被回收**。两者叠加：先授权再执行，执行后验结果并审计。

你可以这样答：

“Prompt Injection 的根因不是模型说了危险话，而是系统把模型输出当作授权。我的处理是 ToolGuard 先做 scope、参数、风险和审批判断，只有拿到授权才进入 Sandbox；Sandbox 即使被绕过也只承担最小资源和最小文件系统权限。这样授权与执行隔离，单点失效不会直接变成宿主机风险。”

### 5. 生产级七项补齐清单

1. 每任务独立容器或 microVM，非 root 用户。
2. cgroup v2：`cpu.max`、`memory.max`、`pids.max`、`io.max`。
3. namespace：PID、mount、network、user、IPC；根文件系统只读。
4. `seccomp` + AppArmor/SELinux，缩小 syscall 和文件访问面。
5. 默认禁止网络 egress；按域名/服务账户精确放行。
6. 短期委托凭证，不给 Sandbox 注入长期密钥；敏感操作要求审批。
7. 审计与告警：记录 task、tenant、tool、镜像、策略版本、资源消耗、拒绝原因和 trace id。

### 6. 今晚怎么练

先背“90 秒总回答”，再不看文档复述六层表格。最后连续回答四个追问：

1. 为什么临时目录不等于文件系统隔离？
2. 为什么正则拦截不能防 Prompt Injection？
3. subprocess 和 container/microVM 的安全边界区别？
4. 一段 Python fork bomb 或死循环进来时，在哪些层被挡住，最终会留下什么审计证据？

## 六、最容易被深挖的题

### 1. Agent Runtime 与普通后端任务系统有什么不同？

先说共同点：都要解决调度、状态、重试、幂等、资源隔离和观测。不同点有三类不确定性：模型输出不稳定、工具调用有副作用、上下文会膨胀。因此 Runtime 需要额外的：输入/输出 schema、模型与工具预算、循环检测、人工审批、轨迹记录、评测反馈。

追问“状态机怎么设计”：用 `PENDING -> RUNNING -> WAITING_TOOL/WAITING_HUMAN -> SUCCEEDED/FAILED/CANCELLED`。每次状态迁移写事件，checkpoint 包含 task id、步骤、工具输入摘要、模型版本、上下文引用、幂等 key，恢复时从最后一个已确认步骤继续，不能盲目重放副作用工具。

### 2. 如何设计高并发调度？

回答顺序：先按租户/优先级/任务类型入队；调度器做配额和公平性；Worker 池按 CPU、内存、GPU、模型并发槽位拉取；对模型调用设限流、熔断、退避；对长任务心跳和租约超时回收；最终通过队列长度、排队时延、运行时长、失败率和饱和度扩缩容。

可加分的取舍：短交互任务偏低延迟，长代理任务偏吞吐和可恢复；不能只按 FIFO，否则大任务会阻塞小任务。至少应按 tenant + priority 做队列隔离，生产上可用 K8s Job/队列 Worker 配合 HPA/KEDA。

### 3. 沙箱如何防止资源耗尽和进程逃逸？

先讲当前：项目的 ShellSandbox 做超时、输出截断、工作目录限制和命令白名单/工具守卫；这是开发和演示边界，不等价于强安全隔离。

再讲生产：每个任务放独立容器或 microVM；cgroup 限 CPU/内存/PID/磁盘/网络；非 root、只读根文件系统、临时工作卷；seccomp/AppArmor/SELinux 限 syscall；默认禁止 egress，仅按目标域名放行；密钥走短期凭证和 sidecar/secret manager，绝不注入长期 AK。高风险代码用 gVisor/Kata 或 microVM，而不是仅靠 subprocess。

### 4. 长任务 checkpoint 怎样避免重复执行？

checkpoint 不是把 Python 内存直接序列化。保存“可重建状态”：状态机版本、已完成步骤、输入输出引用、上下文摘要、工具调用 idempotency key、模型/Prompt/Skill 版本。工具有副作用时先写 intent，再执行，再写 committed；恢复时根据 committed 记录跳过已完成调用。队列消息用 at-least-once 时，这套幂等键比追求 exactly-once 更现实。

### 5. MCP、Skill、Tool 三者怎么分？

Tool 是 Runtime 内可以调用的一个确定性能力，例如编译、测试、AST。
MCP 是把工具能力暴露/接入的标准协议，解决发现、schema 和跨客户端互操作；它不替代安全与调度。
Skill 是可复用的任务知识和操作流程，例如“遇到某类编译错误应如何定位与验证”。Skill 决定“怎么做”，Tool/MCP 决定“能做什么”。

### 6. 多 Agent 通信为何不用一开始就上消息队列？

当前项目是同进程 Supervisor 编排，A2A 路由是同步、白名单约束的，优点是简单、可调试、状态一致性容易控制。外部消息队列适合跨进程、弹性 Worker、异步 fan-out 和故障隔离，但会带来消息重复、顺序、schema 演进和分布式追踪成本。先把控制面状态机、幂等、trace 和消息协议做扎实，再在真正有横向扩展需求时上 Kafka/Pulsar/Redis Stream。

### 7. 上下文预计算、RAG 如何降推理成本？

离线对稳定知识切 chunk、embedding、倒排索引和缓存；在线先按任务意图路由，再用 BM25 + 向量召回 + rerank，返回最小充分上下文。对热门系统提示词和稳定前缀利用 provider 的 prompt cache/prefix cache；对重复工具结果、检索结果和 embedding 做带版本的缓存。缓存 key 要包含 tenant、权限、知识版本、Prompt/模型版本，避免越权和陈旧结果。

### 8. 如何做可观测性和 SLO？

一个 task_id 贯穿 gateway、scheduler、LLM、tool、sandbox、memory 和 eval。日志写结构化事件；trace 记录 Runtime 根 span -> 每轮 phase -> LLM/tool span；metrics 至少有 QPS、排队时延、端到端延迟、TTFT、成功率、工具错误率、超时率、token/成本、缓存命中率、checkpoint 恢复率。

SLO 例子：交互类看 p95 TTFT 和成功率；异步类看任务完成率、p95 排队+执行时延、恢复成功率。先定义错误预算，再决定限流、降级与扩容阈值。

### 9. Badcase/Eval 为什么是基础设施的一部分？

Agent 的失败不是单一 bug。必须将路由、检索、生成、编译、测试、安全拒绝、预算耗尽、环境失败分阶段归因；确认后的样本进入固定回归集，版本化记录模型、Prompt、Skill、策略与知识库。每次策略改动先离线评测，再小流量试验，观察 pass@1、成本、时延和已修复 Badcase 复发率。

### 10. 遇到大模型故障/高延迟时如何降级？

按请求类型分级：先用缓存/规则/小模型处理；主模型异常时熔断和指数退避；允许异步的任务转队列并返回 task id；只读检索和确定性校验可继续服务；写操作进入审批或延迟重试。核心是把“返回一个差答案”与“拒绝/延后高风险动作”区分开。

## 七、24 小时安排

### T-24 ~ T-20：建立主线

1. 背熟 90 秒开场，录音三遍，删掉不能证明的表述。
2. 画一张架构图：SDK/API -> Gateway/Auth/Quota -> Scheduler/State -> Agent Runtime -> Model/Tool/Sandbox -> Memory/RAG -> OTel/Prometheus/Eval。
3. 对图中每层准备：职责、一个故障、一个指标、一个生产化演进点。

### T-20 ~ T-16：安全与可靠性

1. 口述沙箱隔离、最小权限、身份委托、密钥管理、网络 egress、资源限制。
2. 口述 checkpoint、幂等、租约、消息重复、恢复和取消。
3. 模拟两题：“恶意 prompt 让工具删库怎么办？”“Worker 死在工具执行中如何恢复？”

### T-16 ~ T-12：调度与平台化

1. 复习 K8s 基础：Pod/Job、requests/limits、HPA/KEDA、namespace、NetworkPolicy、PDB。
2. 练习“100 倍流量”系统设计：队列隔离、优先级、限流、背压、扩缩容、过载降级。
3. 准备 API/SDK 设计：TaskSpec、ToolSpec、Policy、Run、Event、Checkpoint 六个对象即可。

### T-12 ~ T-8：观测、评测、成本

1. 分清 TTFT、端到端时延、模型耗时、工具耗时、排队耗时。
2. 背质量指标：pass@1、验证通过率、已修复 Badcase 复发率；背成本指标：input/output token、缓存命中、每成功任务成本。
3. 演练“新 Prompt 上线如何防退化”：离线回归 -> 灰度 -> 显著性/护栏 -> 回滚。

### T-8 ~ T-4：项目追问模拟

按“背景—约束—设计—取舍—结果/下一步”回答上面十题。每题控制 90 秒，追问控制 30 秒。不会的数据只说“当前原型未跑出可比较数字，我会用固定回归集和 run summary 统计后再下结论”，不要编造。

### T-4 ~ 面试前：压缩与休息

1. 只看本文件的第二、三部分和自己画的架构图。
2. 准备三个反问：团队当前 Runtime 的控制面/执行面边界如何划分？最棘手的多租户安全或成本问题是什么？评测与线上质量信号怎样进入发布决策？
3. 睡眠优先；临场不再扩充新框架名词。

## 八、绝对不要硬讲的点

- 不要说“沙箱已防进程逃逸”。当前实现更准确是进程级约束；生产需要容器或 microVM 边界。
- 不要说“多 Agent 已分布式并行”。当前是同进程 Supervisor 管理的同步编排。
- 不要填没有实验支持的完成率、成本或时延提升。
- 不要把 MCP 当安全方案；MCP 是互操作协议，授权、审计、限流、沙箱仍是 Runtime 的责任。

## 九、临场答题模板

“我先明确目标和约束。对于这个场景，我会把控制面和执行面拆开：控制面负责策略、身份、配额、状态和调度，执行面负责隔离执行模型和工具。关键风险是 X，所以用 Y 控制；指标上看 Z。当前我的项目原型已实现 A/B，生产化还需要 C，这也是我会优先补的部分。”
