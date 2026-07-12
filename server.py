"""
MCP Code Review Server
=======================
A single-file MCP server exposing three tools:

  1. get_repository   - fetch repo metadata from the GitHub API
  2. get_file_content  - fetch a single file's content from a GitHub repo
  3. search_docs        - keyword search over local markdown docs

Run directly for local stdio testing:
    python server.py

Or point an MCP-compatible client (e.g. client.py in this folder) at it.
"""

import base64
import os
import time
import fnmatch
from collections import deque
from pathlib import Path
from typing import Optional

import requests
from dotenv import load_dotenv
from mcp.server.fastmcp import FastMCP

load_dotenv()

# --------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------

GITHUB_API_BASE = "https://api.github.com"
GITHUB_TOKEN = os.getenv("GITHUB_TOKEN", "").strip()
RATE_LIMIT_PER_MIN = int(os.getenv("GITHUB_RATE_LIMIT_PER_MIN", "30"))
DOCS_DIR = Path(os.getenv("DOCS_DIR", "docs"))
REQUEST_TIMEOUT = 10  # seconds

mcp = FastMCP("code-review-server")


# --------------------------------------------------------------------------
# Basic rate limiter (client-side, protects the GitHub token from burning
# through its quota / getting the server 403'd). Sliding window of
# RATE_LIMIT_PER_MIN calls per 60 seconds, shared across all GitHub tools.
# --------------------------------------------------------------------------

class RateLimiter:
    def __init__(self, max_calls: int, period_seconds: float = 60.0):
        self.max_calls = max_calls
        self.period = period_seconds
        self._calls: deque = deque()

    def check(self) -> Optional[str]:
        """Returns an error message if the call should be blocked, else None."""
        now = time.monotonic()
        while self._calls and now - self._calls[0] > self.period:
            self._calls.popleft()
        if len(self._calls) >= self.max_calls:
            wait = self.period - (now - self._calls[0])
            return (
                f"Local rate limit reached ({self.max_calls} calls/"
                f"{int(self.period)}s). Try again in {wait:.0f}s."
            )
        self._calls.append(now)
        return None


_github_limiter = RateLimiter(RATE_LIMIT_PER_MIN)


def _github_headers() -> dict:
    headers = {
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "mcp-code-review-server",
    }
    if GITHUB_TOKEN:
        headers["Authorization"] = f"Bearer {GITHUB_TOKEN}"
    return headers


def _github_get(path: str, params: Optional[dict] = None) -> dict:
    """Shared GET helper for GitHub API calls with rate limiting + error handling."""
    limit_error = _github_limiter.check()
    if limit_error:
        return {"error": limit_error}

    url = f"{GITHUB_API_BASE}{path}"
    try:
        resp = requests.get(url, headers=_github_headers(), params=params, timeout=REQUEST_TIMEOUT)
    except requests.exceptions.Timeout:
        return {"error": f"Request to GitHub timed out after {REQUEST_TIMEOUT}s."}
    except requests.exceptions.ConnectionError as e:
        return {"error": f"Could not connect to GitHub API: {e}"}
    except requests.exceptions.RequestException as e:
        return {"error": f"GitHub request failed: {e}"}

    remaining = resp.headers.get("X-RateLimit-Remaining")
    reset = resp.headers.get("X-RateLimit-Reset")

    if resp.status_code == 404:
        return {"error": "Not found on GitHub (check owner/repo/path spelling and that it's public, "
                          "or that GITHUB_TOKEN has access)."}
    if resp.status_code == 403 and remaining == "0":
        reset_str = time.strftime("%H:%M:%S", time.localtime(int(reset))) if reset else "unknown"
        return {"error": f"GitHub API rate limit exhausted. Resets at {reset_str}. "
                          f"Set GITHUB_TOKEN in .env to raise the limit."}
    if resp.status_code == 401:
        return {"error": "GitHub authentication failed. Check that GITHUB_TOKEN is valid."}
    if not resp.ok:
        return {"error": f"GitHub API returned {resp.status_code}: {resp.text[:300]}"}

    try:
        data = resp.json()
    except ValueError:
        return {"error": "GitHub API returned a non-JSON response."}

    if isinstance(data, dict):
        data["_rate_limit_remaining"] = remaining
    return data


# --------------------------------------------------------------------------
# Tool 1: get_repository
# --------------------------------------------------------------------------

@mcp.tool()
def get_repository(owner: str, repo: str) -> dict:
    """
    Get metadata about a GitHub repository (description, stars, language,
    default branch, open issues, license, last push, etc.).

    Args:
        owner: The GitHub username or org that owns the repo (e.g. "anthropics").
        repo: The repository name (e.g. "anthropic-sdk-python").
    """
    if not owner or not repo:
        return {"error": "Both 'owner' and 'repo' are required."}

    data = _github_get(f"/repos/{owner}/{repo}")
    if "error" in data:
        return data

    return {
        "full_name": data.get("full_name"),
        "description": data.get("description"),
        "url": data.get("html_url"),
        "default_branch": data.get("default_branch"),
        "language": data.get("language"),
        "stars": data.get("stargazers_count"),
        "forks": data.get("forks_count"),
        "open_issues": data.get("open_issues_count"),
        "license": (data.get("license") or {}).get("name"),
        "visibility": data.get("visibility"),
        "last_pushed": data.get("pushed_at"),
        "archived": data.get("archived"),
    }


# --------------------------------------------------------------------------
# Tool 2: get_file_content
# --------------------------------------------------------------------------

@mcp.tool()
def get_file_content(owner: str, repo: str, path: str, ref: Optional[str] = None) -> dict:
    """
    Read a single file's content from a GitHub repository.

    Args:
        owner: The GitHub username or org that owns the repo.
        repo: The repository name.
        path: Path to the file within the repo (e.g. "src/main.py").
        ref: Optional branch, tag, or commit SHA. Defaults to the repo's default branch.
    """
    if not owner or not repo or not path:
        return {"error": "'owner', 'repo', and 'path' are all required."}

    params = {"ref": ref} if ref else None
    data = _github_get(f"/repos/{owner}/{repo}/contents/{path}", params=params)
    if "error" in data:
        return data

    if isinstance(data, list):
        return {"error": f"'{path}' is a directory, not a file. "
                          f"Contains {len(data)} item(s): "
                          f"{', '.join(i.get('name', '?') for i in data[:10])}"}

    if data.get("type") != "file":
        return {"error": f"'{path}' is not a regular file (type: {data.get('type')})."}

    encoding = data.get("encoding")
    raw = data.get("content", "")
    if encoding == "base64":
        try:
            content = base64.b64decode(raw).decode("utf-8", errors="replace")
        except Exception as e:
            return {"error": f"Failed to decode file content: {e}"}
    else:
        content = raw

    return {
        "path": data.get("path"),
        "size_bytes": data.get("size"),
        "sha": data.get("sha"),
        "url": data.get("html_url"),
        "content": content,
    }


# --------------------------------------------------------------------------
# Tool 3: search_docs
# --------------------------------------------------------------------------

@mcp.tool()
def search_docs(query: str, max_results: int = 5) -> dict:
    """
    Search local markdown documentation (.md files under the docs/ folder)
    for a keyword or phrase. Case-insensitive. Returns matching files with
    a relevant snippet and the count of matches per file, ranked by match count.

    Args:
        query: Keyword or phrase to search for.
        max_results: Maximum number of matching files to return (default 5).
    """
    if not query or not query.strip():
        return {"error": "'query' must not be empty."}

    if not DOCS_DIR.exists():
        return {"error": f"Docs directory '{DOCS_DIR}' does not exist."}

    md_files = sorted(DOCS_DIR.rglob("*.md"))
    if not md_files:
        return {"error": f"No markdown files found under '{DOCS_DIR}'."}

    query_lower = query.lower()
    results = []

    for md_path in md_files:
        try:
            text = md_path.read_text(encoding="utf-8", errors="replace")
        except OSError as e:
            continue  # skip unreadable files rather than failing the whole search

        lines = text.splitlines()
        matches = [
            (i, line) for i, line in enumerate(lines)
            if query_lower in line.lower()
        ]
        if not matches:
            continue

        first_idx, first_line = matches[0]
        start = max(0, first_idx - 1)
        end = min(len(lines), first_idx + 2)
        snippet = "\n".join(lines[start:end]).strip()

        results.append({
            "file": str(md_path.relative_to(DOCS_DIR)),
            "match_count": len(matches),
            "snippet": snippet,
        })

    if not results:
        return {"query": query, "results": [], "message": "No matches found."}

    results.sort(key=lambda r: r["match_count"], reverse=True)
    return {"query": query, "results": results[:max_results], "total_files_matched": len(results)}


# --------------------------------------------------------------------------
# Entrypoint
# --------------------------------------------------------------------------

if __name__ == "__main__":
    mcp.run(transport="stdio")
