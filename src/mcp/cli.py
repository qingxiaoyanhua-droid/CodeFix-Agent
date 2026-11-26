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
    """Run the official SDK handshake and stdio transport; never silently downgrade."""
    if not MCP_SDK_AVAILABLE:
        raise RuntimeError("MCP SDK unavailable; install the project's [mcp] extra")
    import asyncio
    from mcp.server.stdio import stdio_server
    from .server import mcp_server

    async def main():
        async with stdio_server() as (read_stream, write_stream):
            await mcp_server.run(read_stream, write_stream,
                                 mcp_server.create_initialization_options())

    asyncio.run(main())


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
    parser.add_argument("--workspace-root", default=".", help="Allowed repository root")
    args = parser.parse_args()
    from .server import configure_workspace
    configure_workspace(args.workspace_root)

    if args.stdio:
        run_stdio_server()
    else:
        run_direct_demo(args.mode)
