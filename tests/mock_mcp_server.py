#!/usr/bin/env python3
"""本地模拟 wx_video_download 的 MCP 端点，用来在没有微信页面时验证 autodl.py 的完整逻辑。

用法：
    python tests/mock_mcp_server.py --port 2099 --scenario tests/scenario.example.json --log tests/downloads.log

然后：
    python scripts/autodl.py --api-base http://127.0.0.1:2099 --mcp-url http://127.0.0.1:2099/mcp --json run ...
"""
from __future__ import annotations

import argparse
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ARGS = None


def load_scenario() -> dict:
    return json.loads(Path(ARGS.scenario).read_text(encoding="utf-8"))


def save_download(entry: dict) -> None:
    path = Path(ARGS.log)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry, ensure_ascii=False) + chr(10))


def feed_objects(scenario: dict, username: str) -> list[dict]:
    out = []
    for it in scenario.get("feeds", {}).get(username, []):
        out.append({
            "id": it["id"],
            "objectNonceId": it["nid"],
            "createtime": it.get("ct", 0),
            "type": "2",
            "objectDesc": {"description": it.get("title", "")},
            "contact": {"username": username, "nickname": it.get("author", "模拟账号")},
        })
    return out


def call_tool(name: str, arguments: dict) -> tuple[bool, object]:
    sc = load_scenario()
    if name == "get_wxchannels_status":
        return False, {"available": bool(sc.get("available", True))}
    if name == "search_wxchannels_accounts":
        kw = arguments.get("keyword", "")
        infos = [{"contact": {"username": a["username"], "nickname": a["nickname"]}} for a in sc.get("accounts", []) if kw in a["nickname"]]
        return False, {"errCode": 0, "errMsg": "", "data": {"infoList": infos}}
    if name == "get_wxchannels_account_videos":
        username = arguments.get("username", "")
        return False, {"errCode": 0, "errMsg": "", "data": {"object": feed_objects(sc, username), "lastBuffer": "", "continueFlag": 0}}
    if name == "get_wxchannels_live_replays":
        return False, {"errCode": 0, "errMsg": "", "data": {"liveObjects": sc.get("replays", {}).get(arguments.get("username", ""), []), "lastBuffer": ""}}
    if name == "get_wxchannels_followed_accounts":
        rows = [{"contact": {"username": a["username"], "nickname": a["nickname"]}} for a in sc.get("accounts", []) if a.get("followed")]
        return False, {"errCode": 0, "errMsg": "", "data": {"list": rows, "lastBuffer": ""}}
    if name == "download_wxchannels_video":
        oid = arguments.get("oid", "")
        if oid in sc.get("fail_oids", []):
            return True, "模拟失败：微信侧取视频详情超时"
        path = Path(ARGS.log)
        count = 0
        if path.exists():
            count = len(path.read_text(encoding="utf-8").splitlines())
        task_id = 1000 + count + 1
        save_download({"task_id": task_id, "oid": oid, "nid": arguments.get("nid", ""), "args": arguments})
        return False, {"created": True, "started": True, "skipped": False, "task": {"id": task_id, "status": 0}, "ids": [task_id]}
    if name == "get_download_tasks":
        entries = []
        path = Path(ARGS.log)
        if path.exists():
            entries = [json.loads(l) for l in path.read_text(encoding="utf-8").splitlines() if l.strip()]
        tasks = [{"id": e["task_id"], "name": e["oid"], "status": 5} for e in entries]
        return False, {"list": tasks, "total": len(tasks), "page": 1, "page_size": 15, "stats": {}}
    return True, f"模拟端点未实现工具: {name}"


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):  # quiet
        pass

    def _send(self, code: int, payload: dict):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        length = int(self.headers.get("Content-Length", 0))
        msg = json.loads(self.rfile.read(length).decode("utf-8"))
        method = msg.get("method")
        if method == "initialize":
            return self._send(200, {"jsonrpc": "2.0", "id": msg.get("id"), "result": {"protocolVersion": "2025-03-26", "capabilities": {"tools": {}}, "serverInfo": {"name": "mock-wxchannels", "version": "0.1"}}})
        if method == "tools/list":
            return self._send(200, {"jsonrpc": "2.0", "id": msg.get("id"), "result": {"tools": [{"name": "mock"}]}})
        if method == "tools/call":
            params = msg.get("params") or {}
            is_error, data = call_tool(params.get("name", ""), params.get("arguments") or {})
            text = data if isinstance(data, str) else json.dumps(data, ensure_ascii=False)
            result = {"content": [{"type": "text", "text": text}], "isError": is_error}
            if not isinstance(data, str):
                result["structuredContent"] = data
            return self._send(200, {"jsonrpc": "2.0", "id": msg.get("id"), "result": result})
        return self._send(200, {"jsonrpc": "2.0", "id": msg.get("id"), "result": {}})

    def do_GET(self):
        # 模拟 /api/mcp/status
        return self._send(200, {"code": 0, "msg": "成功", "data": {"enabled": True, "status": "running", "transport": "streamable_http", "tools": ["mock"]}})


def main():
    global ARGS
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=2099)
    parser.add_argument("--scenario", required=True)
    parser.add_argument("--log", required=True)
    ARGS = parser.parse_args()
    server = ThreadingHTTPServer(("127.0.0.1", ARGS.port), Handler)
    print(f"mock MCP server on http://127.0.0.1:{ARGS.port}/mcp", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
