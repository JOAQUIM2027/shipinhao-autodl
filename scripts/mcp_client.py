#!/usr/bin/env python3
"""Minimal Streamable-HTTP MCP client (JSON-RPC 2.0) using only the standard library.

Targets the local MCP endpoint exposed by ltaoo/wx_channels_download:
    http://127.0.0.1:2022/mcp

No third-party dependencies. Works on Windows / macOS / Linux with Python 3.9+.
"""
from __future__ import annotations

import json
import socket
import urllib.error
import urllib.request

DEFAULT_MCP_URL = "http://127.0.0.1:2022/mcp"
DEFAULT_API_BASE = "http://127.0.0.1:2022"


class MCPUnavailable(RuntimeError):
    """Raised when the local backend / MCP endpoint cannot be reached."""


class MCPToolError(RuntimeError):
    """Raised when an MCP tool returns isError=true."""

    def __init__(self, tool: str, message: str):
        super().__init__(f"{tool}: {message}")
        self.tool = tool
        self.message = message


class MCPClient:
    def __init__(self, url: str = DEFAULT_MCP_URL, timeout: float = 60.0):
        self.url = url
        self.timeout = timeout
        self._next_id = 0
        self._initialized = False

    # ---------- transport ----------
    def _post(self, payload: dict) -> tuple[int, dict, str]:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            self.url,
            data=data,
            method="POST",
            headers={
                "Content-Type": "application/json",
                "Accept": "application/json, text/event-stream",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                return resp.status, dict(resp.headers), resp.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", "replace") if exc.fp else ""
            raise MCPUnavailable(f"MCP HTTP {exc.code}: {body[:300]}") from exc
        except (urllib.error.URLError, socket.timeout, ConnectionError, OSError) as exc:
            raise MCPUnavailable(
                f"无法连接本地 MCP 端点 {self.url}：{exc}。"
                "请先启动 wx_video_download 后端（本 skill：python scripts/autodl.py backend start）。"
            ) from exc

    @staticmethod
    def _decode_body(body: str, content_type: str):
        """Return the JSON-RPC response object from either application/json or text/event-stream."""
        text = body.strip()
        if not text:
            return None
        if "text/event-stream" in (content_type or "") or text.startswith(("event:", "data:")):
            last = None
            for line in text.splitlines():
                if line.startswith("data:"):
                    chunk = line[5:].strip()
                    if chunk and chunk != "[DONE]":
                        try:
                            last = json.loads(chunk)
                        except json.JSONDecodeError:
                            continue
            return last
        try:
            return json.loads(text)
        except json.JSONDecodeError:
            # Some servers return a single SSE-looking line even with a JSON content type.
            for line in text.splitlines():
                if line.startswith("data:"):
                    try:
                        return json.loads(line[5:].strip())
                    except json.JSONDecodeError:
                        continue
            raise

    # ---------- JSON-RPC ----------
    def _rpc(self, method: str, params: dict | None = None) -> dict:
        self._next_id += 1
        payload = {"jsonrpc": "2.0", "id": self._next_id, "method": method, "params": params or {}}
        status, headers, body = self._post(payload)
        msg = self._decode_body(body, headers.get("Content-Type", ""))
        if msg is None:
            raise MCPUnavailable(f"MCP 返回空响应（HTTP {status}）")
        if "error" in msg and msg["error"]:
            err = msg["error"]
            raise MCPUnavailable(f"MCP 错误 {err.get('code')}: {err.get('message')}")
        return msg.get("result") or {}

    def initialize(self) -> dict:
        if self._initialized:
            return {}
        result = self._rpc(
            "initialize",
            {
                "protocolVersion": "2025-03-26",
                "capabilities": {},
                "clientInfo": {"name": "shipinhao-autodl", "version": "1.0.0"},
            },
        )
        # Best-effort "initialized" notification; the backend is stateless and tolerates a bare POST.
        try:
            self._post({"jsonrpc": "2.0", "method": "notifications/initialized"})
        except MCPUnavailable:
            pass
        self._initialized = True
        return result

    def list_tools(self) -> list[dict]:
        self.initialize()
        return self._rpc("tools/list").get("tools", [])

    def call(self, name: str, arguments: dict | None = None) -> dict:
        """Call a tool.

        Returns a dict: {"data": <parsed structured content or text>, "text": <raw text>, "is_error": bool}
        Raises MCPToolError when the tool reports isError=true.
        """
        self.initialize()
        result = self._rpc("tools/call", {"name": name, "arguments": arguments or {}})
        is_error = bool(result.get("isError"))
        text_parts = [c.get("text", "") for c in result.get("content", []) if c.get("type") == "text"]
        text = "\n".join(p for p in text_parts if p)
        data = result.get("structuredContent")
        if data is None and text:
            try:
                data = json.loads(text)
            except json.JSONDecodeError:
                data = text
        if is_error:
            message = text or (json.dumps(data, ensure_ascii=False) if isinstance(data, (dict, list)) else str(data))
            raise MCPToolError(name, message or "unknown tool error")
        return {"data": data, "text": text, "is_error": False}


def api_get(api_base: str, path: str, timeout: float = 10.0) -> dict:
    """GET a plain JSON endpoint of the local backend (e.g. /api/mcp/status)."""
    url = api_base.rstrip("/") + path
    req = urllib.request.Request(url, headers={"Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8", "replace") or "{}")
    except (urllib.error.URLError, socket.timeout, ConnectionError, OSError) as exc:
        raise MCPUnavailable(f"无法连接本地 API {url}：{exc}") from exc
