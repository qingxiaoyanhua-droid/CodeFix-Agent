# MCP Integration Guide

最新运行方式、工具执行策略、验证命令与边界见 [工具执行与 MCP 接入](../../docs/tool-runtime.md)。
stdio 使用官方 SDK，不再提供缺少初始化流程的简易协议降级；使用 `--workspace-root`
指定允许访问的仓库目录。新增 `mcp_analyze_impact`、`mcp_estimate_side_effects`、
`mcp_get_call_chain_depth` 三个影响分析工具。

## Overview

This directory contains MCP (Model Context Protocol) server tools that expose CodeFix-Agent's filesystem and Git capabilities to external systems (Cursor AI, Claude Desktop, custom MCP Clients).

## Quick Start

### 1. Install MCP dependencies

```bash
pip install -e ".[mcp]"
```

### 2. Add to Cursor (or any MCP-compatible client)

In Cursor Settings → MCP → Add Server, configure:

```json
{
  "mcpServers": {
    "codefix-filesystem": {
      "command": "python",
      "args": ["-m", "src.mcp.cli", "--stdio"]
    },
    "codefix-git": {
      "command": "python",
      "args": ["-m", "src.mcp.cli", "--stdio", "--mode", "git"]
    }
  }
}
```

Or use the pre-configured `mcp_config.json` at project root:

```bash
# Copy to your cursor config or reference directly
cp mcp_config.json ~/.cursor/mcp_servers/
```

### 3. Verify tools are available

After restarting Cursor, type in a chat:

```
@codefix-filesystem: read_file path="src/core/agents/codefixer.py"
@codefix-git: get_blame file_path="src/core/agents/codefixer.py"
```

## Available Tools

### Filesystem Tools

| Tool | Description |
|------|-------------|
| `read_file` | Read file content with encoding support and max lines |
| `list_directory` | List directory contents with filtering |
| `search_in_file` | Search patterns in files (regex supported) |
| `get_code_structure` | Extract functions and classes from code |
| `get_file_info` | Get file metadata (size, modified time, etc.) |

### Git Tools

| Tool | Description |
|------|-------------|
| `is_git_repo` | Check if path is a git repository |
| `get_file_history` | Get commit history for a file |
| `get_blame` | Get line-by-line blame info |
| `get_diff` | Get file or repo diff |
| `get_current_branch` | Get current branch name |
| `get_status` | Get repo working tree status |
| `get_last_commit_for_lines` | Get last commit for specific line numbers |

## Architecture

```
┌─────────────────────────────────────┐
│   Cursor / Claude Desktop / Client   │
└──────────────┬──────────────────────┘
               │ MCP Stdio Protocol
┌──────────────▼──────────────────────┐
│   src/mcp/cli.py (stdio server)    │
└──────────────┬──────────────────────┘
               │
┌──────────────▼──────────────────────┐
│   src/mcp/server.py (tool router)   │
│   - get_tool_schemas()             │
│   - call_tool(name, args)          │
└──────────────┬──────────────────────┘
               │
    ┌──────────┴──────────┐
    │                     │
┌───▼─────────┐   ┌──────▼──────────┐
│ filesystem   │   │   git           │
│ tools.py     │   │   tools.py      │
└─────────────┘   └──────────────────┘
```

## How this helps CodeFix-Agent

### Scenario 1: Bug Understanding via Git History

When fixing a bug, the Agent can now call `get_blame` to understand who last modified the problematic code and why:

```
Agent: "The off-by-one error at line 42 — get_blame for that line"
Result: "{author: 'zhangsan', date: '2024-03-15', message: 'fix: handle edge case for empty list'}"
→ Agent now knows this was an intentional change for edge cases
```

### Scenario 2: Project Structure Exploration

Before attempting a fix, the Agent can explore the project structure:

```
Agent: "list_directory path='src' extensions_filter=['.py']"
Result: "{items: [{name: 'core', type: 'directory'}, {name: 'agents', type: 'directory'}, ...]}"
```

### Scenario 3: Code Change Context

```
Agent: "get_diff path='src/core/agents/codefixer.py' staged=true"
Result: "{has_changes: true, diff: '...@@ -100,6 +100,8 @@...'"
→ Agent knows exactly what changed since the last commit
```

## MCP SDK vs Simple Mode

- **With `mcp` package**: Uses official MCP SDK with full protocol support, tool discovery, streaming
- **Without `mcp` package**: Falls back to simple JSON-RPC over stdio, still works but less feature-rich

```bash
# Check which mode is active
python -m src.mcp.cli --mode full
# Output shows which mode is running
```

## Extending with More Tools

To add new MCP tools:

1. Implement the function in `tools/filesystem.py` or `tools/git.py`
2. Add its schema to `get_tool_schemas()` in `server.py`
3. Add to `TOOL_MAP` dictionary in `server.py`

Example:

```python
# tools/git.py
def get_commits_by_author(repo_path: str, author: str, max_count: int = 10) -> dict:
    ...

# server.py
TOOL_MAP = {
    ...
    "get_commits_by_author": get_commits_by_author,
}
```
