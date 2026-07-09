"""
MCP CLI 入口
============
两种运行模式：
1. stdio 模式（供 MCP Client 通过 stdin/stdout 调用）
2. direct 模式（直接 Python 调用，调试用）
"""

import sys
import json
import logging
from typing import Any, Dict

from .server import get_tool_schemas, call_tool, MCP_SDK_AVAILABLE

logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")
logger = logging.getLogger(__name__)


# ==================== Stdio 协议（供 MCP Client 调用） ====================

def run_stdio_server():
    """
    标准 MCP Stdio Server 循环。
    MCP Client 通过 stdin 发送 JSON-RPC 请求，Server 通过 stdout 返回响应。
    """
    if not MCP_SDK_AVAILABLE:
        logger.error("MCP SDK not installed. Install with: pip install mcp")
        logger.info("Falling back to simple JSON-RPC mode")
        run_simple_stdio_server()
        return

    try:
        from mcp.server.stdio import serve

        async def main():
            from .server import mcp_server
            async with serve(mcp_server):
                logger.info("CodeFix-Agent MCP Server started (stdio mode)")
                await any(asyncio_future for asyncio_future in {})

        # 使用 asyncio 运行
        import asyncio
        asyncio.run(main())

    except Exception:
        run_simple_stdio_server()


def run_simple_stdio_server():
    """
    简单的 JSON-RPC Stdio 实现（不依赖 MCP SDK）。
    协议：
    - 输入：{"jsonrpc": "2.0", "method": "tools/call", "params": {"name": "...", "arguments": {...}}, "id": 1}
    - 输入：{"jsonrpc": "2.0", "method": "tools/list", "params": {}, "id": 2}
    - 输出：{"jsonrpc": "2.0", "result": {...}, "id": 1}
    """
    while True:
        try:
            line = sys.stdin.readline()
            if not line:
                break

            request = json.loads(line.strip())
            method = request.get("method", "")
            req_id = request.get("id")

            if method == "tools/list":
                result = {"tools": get_tool_schemas()}
            elif method == "tools/call":
                params = request.get("params", {})
                name = params.get("name", "")
                arguments = params.get("arguments", {})
                result = call_tool(name, arguments)
            else:
                result = {"error": f"Unknown method: {method}"}

            response = {"jsonrpc": "2.0", "result": result, "id": req_id}
            sys.stdout.write(json.dumps(response, ensure_ascii=False) + "\n")
            sys.stdout.flush()

        except json.JSONDecodeError:
            continue
        except KeyboardInterrupt:
            break
        except Exception as e:
            logger.exception("Stdio server error")
            break


# ==================== Direct 调用（调试用） ====================

def run_direct_demo(mode: str = "filesystem"):
    """直接调用 MCP 工具，调试用"""
    print(f"=== CodeFix-Agent MCP Tools Demo ({mode}) ===\n")

    if mode in ("filesystem", "full"):
        print("--- Filesystem Tools ---")
        from .tools.filesystem import read_file, get_code_structure

        # 读取本文件作为演示
        demo_path = __file__
        print(f"Reading: {demo_path}")
        result = read_file(demo_path, max_lines=20)
        print(f"Success: {result['success']}")
        if result["success"]:
            print(f"Lines: {result['line_count']}, Content preview:")
            print(result["content"][:300])

        print("\n--- Code Structure ---")
        struct = get_code_structure(demo_path, "python")
        print(f"Functions: {[f['name'] for f in struct.get('functions', [])]}")

    if mode in ("git", "full"):
        print("\n--- Git Tools ---")
        from .tools.git import is_git_repo, get_status, get_current_branch

        repo = "."
        print(f"Checking repo: {repo}")
        print(f"Is git repo: {is_git_repo(repo)}")
        print(f"Current branch: {get_current_branch(repo)}")
        print(f"Status: {get_status(repo)}")

    print("\n=== Available Tools ===")
    schemas = get_tool_schemas()
    for s in schemas:
        print(f"  {s['name']}: {s['description'][:60]}")


# ==================== CLI 入口 ====================

if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="CodeFix-Agent MCP Server / CLI")
    parser.add_argument(
        "--mode",
        choices=["filesystem", "git", "full"],
        default="full",
        help="运行模式: filesystem/git/full（stdio 模式会忽略此参数）"
    )
    parser.add_argument(
        "--stdio",
        action="store_true",
        help="以 stdio server 模式运行（供 MCP Client 调用）"
    )
    args = parser.parse_args()

    if args.stdio:
        run_stdio_server()
    else:
        run_direct_demo(args.mode)
