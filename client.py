"""
Simple MCP client to test server.py.

Launches server.py as a subprocess over stdio, lists the tools it exposes,
then calls all three tools once each with real arguments so you can see
real GitHub data retrieval and real doc search results.

Usage:
    python client.py
    python client.py --owner anthropics --repo anthropic-sdk-python --path README.md --query authentication
"""

import argparse
import asyncio
import json
import os
import sys

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import get_default_environment, stdio_client


def _print_header(title: str) -> None:
    print("\n" + "=" * 70)
    print(title)
    print("=" * 70)


def _print_result(result) -> None:
    """Pretty-print a CallToolResult, whether it's text or structured content."""
    if getattr(result, "isError", False):
        print("TOOL ERROR:")
    for block in result.content:
        if hasattr(block, "text"):
            # Tool return values (dicts) come back as JSON text content.
            try:
                parsed = json.loads(block.text)
                print(json.dumps(parsed, indent=2)[:2000])
            except (json.JSONDecodeError, TypeError):
                print(block.text[:2000])
        else:
            print(block)


async def main(args: argparse.Namespace) -> None:
    # The MCP SDK only forwards a minimal, "safe" set of env vars to the
    # subprocess by default (for security). Explicitly add back what
    # server.py actually needs: GitHub credentials/config from .env, plus
    # the system's SSL CA bundle so HTTPS calls to the GitHub API verify
    # correctly on machines that use a custom/corporate CA bundle.
    child_env = get_default_environment()
    for key in ("GITHUB_TOKEN", "GITHUB_RATE_LIMIT_PER_MIN", "DOCS_DIR",
                "SSL_CERT_FILE", "REQUESTS_CA_BUNDLE"):
        if key in os.environ:
            child_env[key] = os.environ[key]

    server_params = StdioServerParameters(
        command=sys.executable,
        args=["server.py"],
        env=child_env,
    )

    async with stdio_client(server_params) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()

            _print_header("Available tools")
            tools = await session.list_tools()
            for tool in tools.tools:
                print(f"- {tool.name}: {tool.description.strip().splitlines()[0]}")

            _print_header(f"1. get_repository({args.owner}/{args.repo})")
            result = await session.call_tool(
                "get_repository", {"owner": args.owner, "repo": args.repo}
            )
            _print_result(result)

            _print_header(f"2. get_file_content({args.owner}/{args.repo}, {args.path})")
            result = await session.call_tool(
                "get_file_content",
                {"owner": args.owner, "repo": args.repo, "path": args.path},
            )
            _print_result(result)

            _print_header(f"3. search_docs(query='{args.query}')")
            result = await session.call_tool("search_docs", {"query": args.query})
            _print_result(result)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Test client for the MCP code review server.")
    parser.add_argument("--owner", default="anthropics", help="GitHub repo owner")
    parser.add_argument("--repo", default="anthropic-sdk-python", help="GitHub repo name")
    parser.add_argument("--path", default="README.md", help="File path to fetch from the repo")
    parser.add_argument("--query", default="rate limit", help="Keyword to search docs/ for")
    parsed = parser.parse_args()

    asyncio.run(main(parsed))
