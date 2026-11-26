# 工具执行与 MCP 接入

## 调用链

`ToolSelector.execute`、AST `ToolRegistry.execute` 和 MCP `call_tool` 共用
`src/tools/runtime.py` 的 ToolRuntime。原有注册接口保留为适配层；并非整个
仓库的所有直接函数调用都已经迁移。Orchestrator 的调用链溯源已迁移。

执行顺序：JSON Schema 校验 → Python 签名校验 → 可选工作目录检查 →
ToolGuard 前置检查 → 调用 → 后置检查/脱敏 → 输出预算 → 结果规范化。

- 同名注册默认拒绝，显式 `replace=True` 才替换。
- 给尚未绑定实现的内置 ToolSelector 工具注入函数时保留分类、依赖和路由信息。
- 工具返回 `success=False` 或失败结果对象，不再被外层包装成成功。
- 审批未完成不会执行；审批通过可信 ToolGuard 回调传入，工具参数不能自批。
- 权限检查异常时拒绝执行。错误分类包括 InvalidArguments、PermissionDenied、
  ApprovalRequired、Timeout、Unavailable、ToolFailed 和 OutputLimitExceeded。
- 仅显式标为幂等的工具发生 TimeoutError/ConnectionError 时标记可重试；
  执行器不会自动重放调用。
- 调用日志记录任务 ID、调用 ID、工具名、结果、耗时，不记录原始参数或输出。
  ToolGuard 自身的审计策略独立管理。

## 本地验证与启动

要求 Python 3.10+。为本次验证建立了 `.tool-runtime-venv`，其中只安装工具层依赖，
不包含模型训练依赖。

```powershell
.\.tool-runtime-venv\Scripts\python.exe -m pytest tests/test_tool_runtime.py tests/test_agent_enhancements.py tests/smoke_test_security.py -q
.\.tool-runtime-venv\Scripts\python.exe -m src.mcp.cli --stdio --workspace-root .
```

其他环境安装 `jsonschema>=4.18,<5`、`mcp>=1.26,<2`，测试另需 pytest。
pyproject.toml 已声明 jsonschema 和可选 MCP 依赖。

## MCP 客户端配置

以下配置以当前工作区为例；在其他机器替换绝对路径。服务端启动目录必须是项目根目录。

```json
{
  "mcpServers": {
    "codefix": {
      "command": "D:/VscodeProject/repobugfix_complete_project/.tool-runtime-venv/Scripts/python.exe",
      "args": ["-m", "src.mcp.cli", "--stdio", "--workspace-root", "D:/VscodeProject/repobugfix_complete_project"],
      "cwd": "D:/VscodeProject/repobugfix_complete_project"
    }
  }
}
```

采用官方 SDK 的初始化、工具发现、调用与 stdio 传输。SDK 缺失或启动失败会报错，
不再降级到不完整的 JSON-RPC 实现。业务失败映射为 MCP `isError=True`。
文件/Git 工具和三项影响分析工具从运行时注册信息导出发现列表。

`tests/test_tool_runtime.py` 使用真实 MCP ClientSession 启动服务端子进程，验证
初始化、发现、文件读取、真实函数调用关系的影响分析及错误返回。

## 当前边界

- 本次完善的是 MCP Server，尚未新增调用外部服务的 MCP Client。
- 调度仍使用既有条件路由；没有引入 DAG 并发调度器。
- 同步工具必须自行实现超时/取消。执行器不会把线程等待超时当成执行已停止。
- 输出上限在返回后检查，不能限制工具计算期间的内存；代码执行仍需沙箱限制。
- MCP 请求中的路径经 resolve 后检查是否在工作目录内，包括直接符号链接。
  这不是 OS 文件系统隔离，不能抵御检查后的路径竞态或所有工具内部的间接访问。
- 本地直接调用 call_tool 默认不限制目录，以兼容现有内部调用；协议入口始终传入
  服务端配置的目录，模型不能通过工具参数修改此配置。
- JSON Schema 与实现函数在服务端构建时绑定并校验；原有静态 Schema 和函数列表
  仍保留为兼容定义，新增工具应通过 ToolRuntime.register 注册。
