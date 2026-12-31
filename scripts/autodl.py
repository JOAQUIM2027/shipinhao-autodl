#!/usr/bin/env python3
"""shipinhao-autodl — 视频号「关注账号 → 自动发现新作品 → 自动下载」命令行。

依赖（全部走本机，不联网同步任何数据）：
  * 下载后端：ltaoo/wx_channels_download 的发布版 wx_video_download（v261123 起内置本地 API + MCP）
  * 后端以 server 模式运行在 http://127.0.0.1:2022 ，MCP 端点为 http://127.0.0.1:2022/mcp
  * 微信电脑版已登录并打开视频号页面（页面通过后端注入的脚本连上 /ws/channels）

状态目录：%SHIPINHAO_HOME% 或 ~/.shipinhao-autodl
  watchlist.json   关注列表（名称 / username / 备注 / 是否启用）
  state.json       已见作品与下载结果（去重 + 重试计数）
  settings.json    后端程序路径等本机设置
  config.yaml      后端完整配置（开启代理抓取，首次启动会安装根证书，需要管理员权限）
  config.safe.yaml 后端安全配置（关闭代理，仅 API/MCP，供验证与服务器模式使用）
  workdir/         data.db 等运行时数据
  downloads/       默认下载目录
  logs/            后端与 CLI 日志

退出码：0 成功；2 用法/配置错误；3 视频号页面未连接；4 后端未运行；5 部分下载失败；6 权限/环境不足。
"""
from __future__ import annotations

import argparse
import datetime as _dt
import hashlib
import json
import os
import platform as _platform
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.request
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from mcp_client import (  # noqa: E402
    DEFAULT_API_BASE,
    DEFAULT_MCP_URL,
    MCPClient,
    MCPToolError,
    MCPUnavailable,
    api_get,
)

try:  # Windows 控制台默认 GBK，统一按 UTF-8 输出，避免中文报错
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:  # pragma: no cover
    pass

SKILL_NAME = "shipinhao-autodl"
SKILL_VERSION = "1.0.0"
SKILL_DIR = Path(__file__).resolve().parent.parent
BACKEND_TAG = "v261123"
BACKEND_REPO = "ltaoo/wx_channels_download"
# 取自上游 Release 的 wx_video_download_v261123_checksums.txt（2026-12-31 核对）
RELEASE_ASSETS = {
    "windows-x86_64": ("wx_video_download_v261123_windows_x86_64.zip", "f8cdaefafa43f660d5af8609be6fef0ecad097bc353b3c2fd8682113058fb47d"),
    "windows-arm64": ("wx_video_download_v261123_windows_arm64.zip", "0c0d0942ec522249f626ec90f1dbb866217f580debdc02452b0f04ff63c6d694"),
    "darwin-arm64": ("wx_video_download_v261123_darwin_arm64.zip", "8a110cd95f3eb36d12a9820d04fe0e63722662ddd097973bfb547f9589c2013a"),
    "darwin-x86_64": ("wx_video_download_v261123_darwin_x86_64.zip", "d721c882631eb96a92c1bf13546f91196643a49575788cfa53f48510b77a2296"),
    "linux-x86_64": ("wx_video_download_v261123_linux_x86_64.tar.gz", "5bdc9fef622f5d3abc3fe16b65e8fb300fa217a9d447a590a6bfb7e9e338adae"),
    "linux-arm64": ("wx_video_download_v261123_linux_arm64.tar.gz", "f463bfc3c179a28f9555dfe0713efb9d0e3bd25964f845dcb26d3495b0a25f0f"),
}
EXIT_OK, EXIT_USAGE, EXIT_PAGE, EXIT_BACKEND, EXIT_PARTIAL, EXIT_ENV = 0, 2, 3, 4, 5, 6


# --------------------------------------------------------------------------- paths
def get_home() -> Path:
    raw = os.environ.get("SHIPINHAO_HOME")
    return Path(raw).expanduser() if raw else Path.home() / ".shipinhao-autodl"


def now_iso() -> str:
    return _dt.datetime.now().astimezone().isoformat(timespec="seconds")


def today() -> str:
    return _dt.date.today().isoformat()


def load_json(path: Path, default):
    if not path.exists():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        backup = path.with_suffix(path.suffix + ".broken-" + str(int(time.time())))
        try:
            shutil.copy2(path, backup)
        except Exception:
            pass
        return default


def save_json(path: Path, payload) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + chr(10), encoding="utf-8")
    os.replace(tmp, path)


def ensure_home(home: Path) -> None:
    for sub in ("backend", "workdir", "downloads", "logs"):
        (home / sub).mkdir(parents=True, exist_ok=True)
    template = SKILL_DIR / "config" / "default-config.yaml"
    downloads = (home / "downloads").as_posix()
    full = home / "config.yaml"
    safe = home / "config.safe.yaml"
    if not full.exists() and template.exists():
        text = template.read_text(encoding="utf-8").replace("__DOWNLOAD_DIR__", downloads)
        full.write_text(text, encoding="utf-8", newline="\n")
    if full.exists() and not safe.exists():
        safe.write_text(_disable_proxy(full.read_text(encoding="utf-8")), encoding="utf-8", newline="\n")


def _disable_proxy(text: str) -> str:
    # 只改 proxy 段落里的 enabled / system 两行
    out, section = [], None
    for line in text.splitlines():
        stripped = line.strip()
        if line and not line.startswith(" ") and stripped.endswith(":"):
            section = stripped[:-1]
        if section == "proxy":
            if stripped == "enabled: true":
                line = line.replace("enabled: true", "enabled: false")
            elif stripped == "system: true":
                line = line.replace("system: true", "system: false")
        out.append(line)
    return chr(10).join(out) + chr(10)


# --------------------------------------------------------------------------- backend discovery
def platform_key() -> str:
    system = _platform.system().lower()
    machine = _platform.machine().lower()
    aliases = {"aarch64": "arm64", "amd64": "x86_64", "i386": "x86", "x86": "x86_64"}
    return f"{system}-{aliases.get(machine, machine)}"


def find_backend(home: Path) -> Path | None:
    settings = load_json(home / "settings.json", {})
    candidates: list[Path] = []
    if settings.get("backend_exe"):
        candidates.append(Path(settings["backend_exe"]))
    for name in ("wx_video_download.exe", "wx_video_download"):
        candidates.extend(sorted((home / "backend").glob(f"*/{name}")))
    found = shutil.which("wx_video_download") or shutil.which("wx_video_download.exe")
    if found:
        candidates.append(Path(found))
    for c in candidates:
        if c.is_file():
            return c
    return None


def api_alive(api_base: str) -> dict | None:
    try:
        data = api_get(api_base, "/api/mcp/status", timeout=3)
        return data
    except MCPUnavailable:
        return None
    except Exception:
        return None


def wait_api(api_base: str, seconds: float) -> bool:
    deadline = time.time() + seconds
    while time.time() < deadline:
        if api_alive(api_base):
            return True
        time.sleep(0.5)
    return False


# --------------------------------------------------------------------------- response parsing
def _first(d: dict, *keys):
    for k in keys:
        v = d.get(k)
        if v not in (None, "", 0, "0") and not isinstance(v, (dict, list)):
            return v
    return None


def normalize_item(raw: dict, kind: str = "video") -> dict | None:
    if not isinstance(raw, dict):
        return None
    oid = _first(raw, "id", "objectId", "object_id", "oid")
    nid = _first(raw, "objectNonceId", "object_nonce_id", "nid")
    if not oid and not nid:
        return None
    desc = raw.get("objectDesc") if isinstance(raw.get("objectDesc"), dict) else {}
    contact = raw.get("contact") if isinstance(raw.get("contact"), dict) else {}
    title = _first(desc, "description", "title") or _first(raw, "title", "desc") or ""
    title = re.sub(r"\s+", " ", str(title)).strip()
    ct = _first(raw, "createtime", "createTime", "create_time", "publishTime")
    try:
        ct = int(ct)
        if ct > 10_000_000_000:
            ct //= 1000
    except Exception:
        ct = 0
    author = _first(contact, "nickname") or _first(raw, "nickname", "author", "nickName") or ""
    return {
        "id": str(oid or nid),
        "oid": str(oid or ""),
        "nid": str(nid or ""),
        "title": title or str(oid or nid),
        "create_time": ct,
        "author": str(author),
        "kind": kind,
    }


def parse_feed_response(payload, kind: str = "video") -> tuple[list[dict], str, str]:
    """Return (items, next_marker, error_message)."""
    if not isinstance(payload, dict):
        return [], "", "响应不是 JSON 对象"
    code = payload.get("errCode", payload.get("errcode", payload.get("code", 0)))
    message = payload.get("errMsg") or payload.get("errmsg") or payload.get("msg") or ""
    if isinstance(code, int) and code != 0:
        return [], "", f"微信返回错误：{message or 'unknown'} (errCode={code})"
    data = payload.get("data") if isinstance(payload.get("data"), dict) else payload
    raw_items = None
    keys = ("object", "objectList", "objects", "list", "feeds", "liveObjects") if kind == "video" else ("liveObjects", "object", "objectList", "list")
    for key in keys:
        value = data.get(key)
        if isinstance(value, list) and value:
            raw_items = value
            break
    if raw_items is None:
        for key in keys:
            value = payload.get(key)
            if isinstance(value, list):
                raw_items = value
                break
    items = [it for it in (normalize_item(r, kind) for r in (raw_items or [])) if it]
    marker = data.get("lastBuffer") or data.get("lastbuffer") or data.get("upLastbuffer") or ""
    cont = data.get("continueFlag", data.get("continue_flag"))
    if cont in (0, "0"):
        marker = ""
    if not isinstance(marker, str):
        marker = ""
    return items, marker, ""


def deep_find_contacts(node, out: list[dict]) -> None:
    """递归找出带 username 的账号联系人对象（用于关注列表等结构不固定的响应）。"""
    if isinstance(node, dict):
        username = node.get("username")
        if isinstance(username, str) and username.endswith("@finder"):
            nickname = node.get("nickname") or node.get("nickName") or ""
            if not nickname and isinstance(node.get("contact"), dict):
                nickname = node["contact"].get("nickname") or ""
            out.append({"username": username, "nickname": str(nickname)})
        for v in node.values():
            deep_find_contacts(v, out)
    elif isinstance(node, list):
        for v in node:
            deep_find_contacts(v, out)


# --------------------------------------------------------------------------- watchlist / state helpers
def wl_path(home: Path) -> Path:
    return home / "watchlist.json"


def state_path(home: Path) -> Path:
    return home / "state.json"


def load_watchlist(home: Path) -> dict:
    data = load_json(wl_path(home), {"version": 1, "accounts": []})
    data.setdefault("accounts", [])
    return data


def load_state(home: Path) -> dict:
    data = load_json(state_path(home), {"version": 1, "seen": {}, "initialized": {}, "runs": []})
    data.setdefault("seen", {})
    data.setdefault("initialized", {})
    data.setdefault("runs", [])
    return data


def seen_bucket(state: dict, key: str) -> dict:
    return state["seen"].setdefault(key, {})


def emit(args, human: str, payload: dict | None = None, code: int = EXIT_OK) -> int:
    if getattr(args, "json", False):
        print(json.dumps(payload if payload is not None else {"ok": code == EXIT_OK, "message": human}, ensure_ascii=False, indent=2))
    else:
        print(human)
    return code


# --------------------------------------------------------------------------- MCP helpers
def make_client(args) -> MCPClient:
    return MCPClient(getattr(args, "mcp_url", None) or os.environ.get("SHIPINHAO_MCP_URL") or DEFAULT_MCP_URL)


def page_status(client: MCPClient) -> dict:
    res = client.call("get_wxchannels_status", {})
    data = res.get("data")
    return data if isinstance(data, dict) else {"available": False}


def search_accounts(client: MCPClient, keyword: str, limit: int = 10) -> list[dict]:
    res = client.call("search_wxchannels_accounts", {"keyword": keyword})
    data = res.get("data")
    contacts: list[dict] = []
    deep_find_contacts(data, contacts)
    uniq, seen = [], set()
    for c in contacts:
        if c["username"] in seen:
            continue
        seen.add(c["username"])
        uniq.append(c)
    return uniq[:limit]


# --------------------------------------------------------------------------- commands: status / doctor
def cmd_status(args) -> int:
    home = get_home()
    ensure_home(home)
    client = make_client(args)
    info = {
        "home": str(home),
        "backend_exe": str(find_backend(home) or ""),
        "api_base": args.api_base,
        "api_alive": False,
        "mcp_tools": 0,
        "channels_page_connected": False,
        "watchlist": 0,
        "watchlist_resolved": 0,
        "seen_items": 0,
        "downloaded_items": 0,
    }
    api = api_alive(args.api_base)
    info["api_alive"] = bool(api)
    if api:
        mcp_status = (api.get("data") or {}) if isinstance(api.get("data"), dict) else {}
        info["mcp_enabled"] = bool(mcp_status.get("enabled"))
        try:
            tools = client.list_tools()
            info["mcp_tools"] = len(tools)
            info["channels_page_connected"] = bool(page_status(client).get("available"))
        except (MCPUnavailable, MCPToolError) as exc:
            info["mcp_error"] = str(exc)
    wl = load_watchlist(home)["accounts"]
    st = load_state(home)
    info["watchlist"] = len(wl)
    info["watchlist_resolved"] = sum(1 for a in wl if a.get("username"))
    info["seen_items"] = sum(len(v) for v in st["seen"].values())
    info["downloaded_items"] = sum(1 for v in st["seen"].values() for it in v.values() if it.get("status") == "downloaded")
    lines = [
        f"{SKILL_NAME} v{SKILL_VERSION}  状态目录: {home}",
        f"  后端程序 : {info['backend_exe'] or '未安装（运行: autodl.py backend install）'}",
        f"  本地 API : {'运行中' if info['api_alive'] else '未运行'} {args.api_base}",
        f"  MCP 工具 : {info['mcp_tools']} 个" + (f"（MCP 未开启：在 config.yaml 中 mcp.enabled: true 后重启后端）" if info["api_alive"] and not info["mcp_tools"] else ""),
        f"  视频号页面: {'已连接' if info['channels_page_connected'] else '未连接（请在电脑端微信打开「视频号」页面）'}",
        f"  关注列表 : {info['watchlist']} 个账号，其中 {info['watchlist_resolved']} 个已解析 username",
        f"  已见作品 : {info['seen_items']} 条，已下载 {info['downloaded_items']} 条",
    ]
    info["ok"] = True
    return emit(args, chr(10).join(lines), info)


def cmd_doctor(args) -> int:
    home = get_home()
    ensure_home(home)
    checks = []

    def add(name: str, ok: bool, detail: str):
        checks.append({"name": name, "ok": ok, "detail": detail})

    add("python", sys.version_info >= (3, 9), sys.version.split()[0])
    exe = find_backend(home)
    add("backend_installed", bool(exe), str(exe) if exe else "未找到 wx_video_download，可运行 backend install")
    api = api_alive(args.api_base)
    add("backend_running", bool(api), f"{args.api_base} 可访问" if api else "后端未运行（backend start）")
    tools = 0
    connected = False
    if api:
        try:
            client = make_client(args)
            tools = len(client.list_tools())
            add("mcp_tools", tools > 0, f"{tools} 个工具")
            connected = bool(page_status(client).get("available"))
            add("channels_page", connected, "视频号页面已连接" if connected else "未连接：电脑端微信 → 视频号 → 打开任意视频页面后重试")
        except (MCPUnavailable, MCPToolError) as exc:
            add("mcp_tools", False, str(exc))
    add("wechat_process", _wechat_running(), "检测到 WeChat.exe" if _wechat_running() else "未检测到电脑端微信进程（自动下载需要它在线）")
    wl = load_watchlist(home)
    add("watchlist", len(wl["accounts"]) > 0, f"{len(wl['accounts'])} 个关注账号；没有的话先 watch add")
    safe_cfg = home / "config.safe.yaml"
    full_cfg = home / "config.yaml"
    add("config_files", full_cfg.exists() and safe_cfg.exists(), f"{full_cfg} / {safe_cfg}")
    passed = sum(1 for c in checks if c["ok"])
    human = chr(10).join(("  [OK] " if c["ok"] else "  [--] ") + c["name"] + " : " + c["detail"] for c in checks)
    human = f"自检 {passed}/{len(checks)} 通过" + chr(10) + human
    return emit(args, human, {"ok": passed == len(checks), "checks": checks})


def _wechat_running() -> bool:
    try:
        if os.name == "nt":
            out = subprocess.run(["tasklist", "/FI", "IMAGENAME eq WeChat.exe", "/NH"], capture_output=True, timeout=8).stdout
            return b"WeChat.exe" in out
        out = subprocess.run(["pgrep", "-f", "WeChat"], capture_output=True, timeout=8).stdout
        return bool(out.strip())
    except Exception:
        return False


# --------------------------------------------------------------------------- commands: watch
def cmd_watch(args) -> int:
    home = get_home()
    ensure_home(home)
    wl = load_watchlist(home)
    accounts = wl["accounts"]
    action = args.watch_action

    def find(name: str):
        low = name.strip().lower()
        for a in accounts:
            if a.get("name", "").strip().lower() == low or a.get("username") == name or (a.get("nickname") or "").lower() == low:
                return a
        return None

    if action == "list":
        if not accounts:
            return emit(args, "关注列表为空。用 watch add <视频号名称或关键词> 添加。", {"ok": True, "accounts": []})
        lines = ["关注列表："]
        for i, a in enumerate(accounts, 1):
            flag = "启用" if a.get("enabled", True) else "停用"
            lines.append(f"  {i}. {a['name']}  | username={a.get('username') or '未解析'} | {flag} | 备注: {a.get('note') or '-'}")
        return emit(args, chr(10).join(lines), {"ok": True, "accounts": accounts})

    if action == "add":
        name = args.name.strip()
        existing = find(name)
        if existing:
            return emit(args, f"已在关注列表：{existing['name']}", {"ok": True, "account": existing, "existed": True})
        entry = {"name": name, "username": args.username or "", "nickname": "", "note": args.note or "", "enabled": True, "added_at": now_iso()}
        accounts.append(entry)
        save_json(wl_path(home), wl)
        return emit(args, f"已加入关注列表：{name}（解析 username 请运行 autodl.py resolve）", {"ok": True, "account": entry})

    if action == "remove":
        target = find(args.name)
        if not target:
            return emit(args, f"关注列表里没有：{args.name}", {"ok": False, "error": "not found"}, EXIT_USAGE)
        accounts.remove(target)
        save_json(wl_path(home), wl)
        return emit(args, f"已移除：{target['name']}（历史去重记录仍保留在 state.json）", {"ok": True, "removed": target["name"]})

    if action in ("enable", "disable"):
        target = find(args.name)
        if not target:
            return emit(args, f"关注列表里没有：{args.name}", {"ok": False, "error": "not found"}, EXIT_USAGE)
        target["enabled"] = action == "enable"
        save_json(wl_path(home), wl)
        return emit(args, f"已{'启用' if target['enabled'] else '停用'}：{target['name']}", {"ok": True, "account": target})

    if action == "import-followed":
        try:
            client = make_client(args)
            if not page_status(client).get("available"):
                return emit(args, "视频号页面未连接：请先在电脑端微信打开视频号页面，再运行 import-followed。", {"ok": False, "error": "page_not_connected"}, EXIT_PAGE)
            contacts: list[dict] = []
            res = client.call("get_wxchannels_followed_accounts", {})
            deep_find_contacts(res.get("data"), contacts)
            added = []
            for c in contacts[: (args.top or len(contacts))]:
                if not find(c["username"]) and not find(c["nickname"] or c["username"]):
                    entry = {"name": c["nickname"] or c["username"], "username": c["username"], "nickname": c["nickname"], "note": "import-followed", "enabled": True, "added_at": now_iso()}
                    accounts.append(entry)
                    added.append(entry["name"])
            save_json(wl_path(home), wl)
            return emit(args, f"从关注列表导入 {len(added)} 个账号：{', '.join(added) or '无新增'}", {"ok": True, "added": added})
        except MCPUnavailable as exc:
            return emit(args, str(exc), {"ok": False, "error": str(exc)}, EXIT_BACKEND)
        except MCPToolError as exc:
            return emit(args, f"导入失败：{exc}", {"ok": False, "error": str(exc)}, EXIT_PAGE)

    return emit(args, "未知 watch 子命令", {"ok": False}, EXIT_USAGE)


# --------------------------------------------------------------------------- commands: resolve
def cmd_resolve(args) -> int:
    home = get_home()
    wl = load_watchlist(home)
    targets = [a for a in wl["accounts"] if (args.name and (a["name"] == args.name or a.get("username") == args.name)) or (not args.name and not a.get("username"))]
    if not targets:
        return emit(args, "没有需要解析的账号（都已带 username）。", {"ok": True, "resolved": [], "unresolved": []})
    client = make_client(args)
    try:
        if not page_status(client).get("available"):
            return emit(args, "视频号页面未连接：请先在电脑端微信打开视频号页面，再运行 resolve。", {"ok": False, "error": "page_not_connected"}, EXIT_PAGE)
    except MCPUnavailable as exc:
        return emit(args, str(exc), {"ok": False, "error": str(exc)}, EXIT_BACKEND)

    resolved, unresolved, lines = [], [], []
    for a in targets:
        keyword = (a.get("name") or "").strip()
        try:
            cands = search_accounts(client, keyword)
        except MCPToolError as exc:
            unresolved.append({"name": keyword, "reason": str(exc), "candidates": []})
            lines.append(f"  [失败] {keyword}: {exc}")
            continue
        exact = [c for c in cands if (c.get("nickname") or "").strip() == keyword]
        if len(exact) == 1 or (len(cands) == 1 and not exact):
            pick = exact[0] if exact else cands[0]
            a["username"] = pick["username"]
            a["nickname"] = pick.get("nickname") or a.get("nickname") or ""
            a["resolved_at"] = now_iso()
            resolved.append({"name": keyword, "username": a["username"], "nickname": a["nickname"]})
            lines.append(f"  [OK] {keyword} -> {a['username']} ({a['nickname']})")
        else:
            unresolved.append({"name": keyword, "reason": "未找到精确同名账号" if not exact else "存在多个同名账号", "candidates": cands})
            preview = ", ".join(f"{c.get('nickname') or '?'} {c['username']}" for c in cands[:5]) or "无候选"
            lines.append(f"  [待定] {keyword}: 候选 {preview}；请用 watch add/remove 后以 --username 精确指定")
    save_json(wl_path(home), wl)
    code = EXIT_OK if not unresolved else EXIT_PARTIAL
    return emit(args, "解析 username：\n" + chr(10).join(lines), {"ok": not unresolved, "resolved": resolved, "unresolved": unresolved}, code)


# --------------------------------------------------------------------------- commands: baseline
def _fetch_account_items(client: MCPClient, username: str, pages: int, include_replays: bool) -> tuple[list[dict], list[str]]:
    items: list[dict] = []
    errors: list[str] = []
    marker = ""
    for _ in range(max(1, pages)):
        call_args = {"username": username}
        if marker:
            call_args["next_marker"] = marker
        try:
            res = client.call("get_wxchannels_account_videos", call_args)
        except MCPToolError as exc:
            errors.append(f"拉取作品列表失败: {exc}")
            break
        got, marker, err = parse_feed_response(res.get("data"), "video")
        if err:
            errors.append(err)
            break
        items.extend(got)
        if not marker or not got:
            break
    if include_replays:
        try:
            res = client.call("get_wxchannels_live_replays", {"username": username})
            got, _, err = parse_feed_response(res.get("data"), "replay")
            if err:
                errors.append("拉取直播回放失败: " + err)
            else:
                items.extend(got)
        except MCPToolError as exc:
            errors.append(f"拉取直播回放失败: {exc}")
    uniq, seen = [], set()
    for it in items:
        if it["id"] in seen:
            continue
        seen.add(it["id"])
        uniq.append(it)
    return uniq, errors


def cmd_baseline(args) -> int:
    home = get_home()
    wl = load_watchlist(home)
    st = load_state(home)
    targets = [a for a in wl["accounts"] if a.get("enabled", True) and a.get("username") and (not args.name or a["name"] == args.name)]
    if not targets:
        return emit(args, "没有可处理的账号（需要已解析 username 且启用）。先 watch add + resolve。", {"ok": False, "error": "no_target"}, EXIT_USAGE)
    client = make_client(args)
    try:
        if not page_status(client).get("available"):
            return emit(args, "视频号页面未连接：请先在电脑端微信打开视频号页面，再运行 baseline。", {"ok": False, "error": "page_not_connected"}, EXIT_PAGE)
        summary = []
        for a in targets:
            items, errors = _fetch_account_items(client, a["username"], args.pages, args.replays)
            bucket = seen_bucket(st, a["username"])
            st["initialized"][a["username"]] = True
            added = 0
            for it in items:
                if it["id"] not in bucket:
                    bucket[it["id"]] = {"status": "baseline", "title": it["title"], "create_time": it["create_time"], "ts": now_iso()}
                    added += 1
            summary.append({"name": a["name"], "username": a["username"], "listed": len(items), "marked": added, "errors": errors})
        save_json(state_path(home), st)
        lines = [f"基线完成：" + "；".join(f"{s['name']} 共 {s['listed']} 条，标记已见 {s['marked']} 条" + (f"，错误 {len(s['errors'])} 个" if s["errors"] else "") for s in summary)]
        return emit(args, chr(10).join(lines), {"ok": True, "summary": summary})
    except MCPUnavailable as exc:
        return emit(args, str(exc), {"ok": False, "error": str(exc)}, EXIT_BACKEND)


# --------------------------------------------------------------------------- commands: run
def _is_done(bucket: dict, item_id: str) -> bool:
    """已下载 / 已建基线视为完成；失败记录在尝试次数未达上限前允许重试。"""
    rec = bucket.get(item_id)
    if not rec:
        return False
    if rec.get("status") == "failed" and int(rec.get("attempts", 0)) < 3:
        return False
    return True


def cmd_run(args) -> int:
    home = get_home()
    wl = load_watchlist(home)
    st = load_state(home)
    targets = [a for a in wl["accounts"] if a.get("enabled", True) and (not args.account or a["name"] == args.account or a.get("username") == args.account)]
    if not targets:
        return emit(args, "关注列表为空（或都被停用）。先 watch add <名称> 再 resolve，或 watch import-followed。", {"ok": False, "error": "empty_watchlist"}, EXIT_USAGE)
    client = make_client(args)
    try:
        if not page_status(client).get("available"):
            return emit(
                args,
                "视频号页面未连接，无法自动检查。\n"
                "  1) 确认后端以完整模式运行（autodl.py backend start，需要用管理员身份完成首次证书安装）\n"
                "  2) 打开电脑端微信，进入「视频号」页面，播放任意视频几秒\n"
                "  3) 重新运行 autodl.py run",
                {"ok": False, "error": "page_not_connected"},
                EXIT_PAGE,
            )
    except MCPUnavailable as exc:
        return emit(args, str(exc), {"ok": False, "error": str(exc)}, EXIT_BACKEND)

    now = time.time()
    report = {"ok": True, "dry_run": bool(args.dry_run), "started_at": now_iso(), "accounts": [], "downloaded": 0, "failed": 0, "baselined": 0}
    lines = [f"自动检查开始（dry_run={bool(args.dry_run)}，每账号最多下载 {args.limit_per_account} 条新作品）"]
    pending_failures = 0
    for a in targets:
        entry = {"name": a["name"], "username": a.get("username") or "", "fetched": 0, "new": [], "downloaded": [], "skipped": [], "failed": [], "baseline": False, "errors": []}
        report["accounts"].append(entry)
        username = a.get("username")
        if not username:
            try:
                cands = search_accounts(client, a["name"])
                exact = [c for c in cands if (c.get("nickname") or "").strip() == a["name"]]
                if len(exact) == 1:
                    username = a["username"] = exact[0]["username"]
                    a["nickname"] = exact[0].get("nickname") or ""
                    a["resolved_at"] = now_iso()
                else:
                    entry["errors"].append("username 未解析（先运行 resolve，或用 watch add ... --username 指定）")
                    lines.append(f"[{a['name']}] 跳过：username 未解析")
                    continue
            except MCPToolError as exc:
                entry["errors"].append(str(exc))
                lines.append(f"[{a['name']}] 跳过：{exc}")
                continue
        entry["username"] = username
        items, errors = _fetch_account_items(client, username, args.pages, args.replays)
        entry["errors"].extend(errors)
        entry["fetched"] = len(items)
        bucket = seen_bucket(st, username)
        is_new_account = not st["initialized"].get(username)

        # 首次接入且未明确要求回填 → 只建立基线，不下载历史
        if is_new_account and not args.include_existing:
            for it in items:
                bucket[it["id"]] = {"status": "baseline", "title": it["title"], "create_time": it["create_time"], "ts": now_iso()}
            st["initialized"][username] = True
            entry["baseline"] = True
            report["baselined"] += 1
            lines.append(f"[{a['name']}] 首次接入：建立基线，记下当前最新 {len(items)} 条（不下载历史）；之后的新作品才会自动下载。要立即回填历史请加 --include-existing。")
            continue

        unseen = [it for it in items if not _is_done(bucket, it["id"])]
        if args.since_hours and args.since_hours > 0:
            cutoff = now - args.since_hours * 3600
            unseen = [it for it in unseen if not it["create_time"] or it["create_time"] >= cutoff]
        unseen.sort(key=lambda x: x["create_time"], reverse=True)
        chosen = unseen[: max(0, args.limit_per_account)]
        entry["new"] = [{"id": it["id"], "title": it["title"], "create_time": it["create_time"]} for it in chosen]
        if not chosen:
            lines.append(f"[{a['name']}] 无新作品（拉取 {len(items)} 条，未下载）")
            continue
        lines.append(f"[{a['name']}] 发现 {len(unseen)} 条新作品，本次处理 {len(chosen)} 条")
        for it in chosen:
            when = _dt.datetime.fromtimestamp(it["create_time"]).strftime("%Y-%m-%d") if it["create_time"] else "未知日期"
            if args.dry_run:
                entry["skipped"].append({"id": it["id"], "title": it["title"], "reason": "dry_run"})
                lines.append(f"    · [dry-run] {when} {it['title']}")
                continue
            prev = bucket.get(it["id"], {})
            attempts = int(prev.get("attempts", 0))
            dl_args = {"existing_action": "skip"}
            if it["oid"] and it["nid"]:
                dl_args["oid"], dl_args["nid"] = it["oid"], it["nid"]
            else:
                dl_args["eid"] = it["id"]
            try:
                res = client.call("download_wxchannels_video", dl_args)
                data = res.get("data") if isinstance(res.get("data"), dict) else {}
                task_id = None
                ids = data.get("ids")
                if isinstance(ids, list) and ids:
                    task_id = ids[0]
                elif isinstance(data.get("task"), dict):
                    task_id = data["task"].get("id")
                record = {"status": "downloaded", "title": it["title"], "create_time": it["create_time"], "task_id": task_id, "ts": now_iso(), "attempts": attempts + 1}
                bucket[it["id"]] = record
                entry["downloaded"].append({"id": it["id"], "title": it["title"], "task_id": task_id, "already_skipped": bool(data.get("skipped"))})
                report["downloaded"] += 1
                lines.append(f"    ✓ {when} {it['title']} → 下载任务 {task_id if task_id is not None else '(已排队/已存在)'}")
            except MCPToolError as exc:
                bucket[it["id"]] = {"status": "failed", "title": it["title"], "create_time": it["create_time"], "ts": now_iso(), "attempts": attempts + 1, "error": str(exc)[:300]}
                entry["failed"].append({"id": it["id"], "title": it["title"], "error": str(exc)[:300]})
                report["failed"] += 1
                pending_failures += 1
                lines.append(f"    ✗ {when} {it['title']} 下载失败: {str(exc)[:160]}")
    save_json(wl_path(home), wl) if any(a.get("resolved_at") for a in targets) else None
    save_json(state_path(home), st)
    st["runs"].append({"ts": now_iso(), "dry_run": bool(args.dry_run), "downloaded": report["downloaded"], "failed": report["failed"], "baselined": report["baselined"]})
    st["runs"] = st["runs"][-50:]
    save_json(state_path(home), st)
    report["finished_at"] = now_iso()
    code = EXIT_PARTIAL if pending_failures else EXIT_OK
    report["ok"] = code == EXIT_OK
    lines.append(f"完成：下载 {report['downloaded']} 条，失败 {report['failed']} 条，建基线 {report['baselined']} 个账号。")
    return emit(args, chr(10).join(lines), report, code)


# --------------------------------------------------------------------------- commands: tasks
def cmd_tasks(args) -> int:
    client = make_client(args)
    try:
        if not api_alive(args.api_base):
            return emit(args, "后端未运行（autodl.py backend start）", {"ok": False, "error": "backend_down"}, EXIT_BACKEND)
        res = client.call("get_download_tasks", {"page": 1, "page_size": args.limit})
        data = res.get("data")
    except (MCPUnavailable, MCPToolError) as exc:
        return emit(args, str(exc), {"ok": False, "error": str(exc)}, EXIT_BACKEND)
    tasks = []
    if isinstance(data, dict):
        for key in ("list", "items", "tasks", "rows", "records"):
            if isinstance(data.get(key), list):
                tasks = data[key]
                break
    elif isinstance(data, list):
        tasks = data
    lines = [f"最近下载任务（{len(tasks)} 条）："]
    status_text = {0: "等待", 1: "准备", 2: "下载中", 3: "暂停", 4: "合并", 5: "完成", 6: "失败", 7: "取消"}
    for t in tasks:
        if not isinstance(t, dict):
            continue
        tid = _first(t, "id", "taskId", "task_id")
        st = t.get("status")
        st_text = status_text.get(st, str(st))
        name = _first(t, "name", "title", "filename", "fileName") or ""
        lines.append(f"  #{tid} [{st_text}] {name}")
    if not tasks:
        lines.append("  （暂无任务；接口返回：" + json.dumps(data, ensure_ascii=False)[:200] + "）")
    return emit(args, chr(10).join(lines), {"ok": True, "tasks": tasks, "raw": data})


# --------------------------------------------------------------------------- commands: backend
def cmd_backend(args) -> int:
    home = get_home()
    ensure_home(home)
    action = args.backend_action
    if action == "install":
        return backend_install(args, home)
    exe = find_backend(home)
    if action == "status":
        api = api_alive(args.api_base)
        return emit(args, f"后端程序: {exe or '未安装'}\n本地 API {args.api_base}: {'运行中' if api else '未运行'}", {"ok": True, "backend_exe": str(exe or ""), "running": bool(api)})
    if not exe:
        return emit(args, "未找到 wx_video_download，先运行: autodl.py backend install", {"ok": False, "error": "backend_missing"}, EXIT_ENV)
    if action == "start":
        ok, msg, payload = start_backend(home, args.api_base, args.safe, args.wait)
        return emit(args, msg, payload, EXIT_OK if ok else EXIT_ENV)
    if action == "stop":
        cfg = home / "config.yaml"
        try:
            subprocess.run([str(exe), "server", "stop", "-c", str(cfg), "--workdir", str(home / "workdir")], capture_output=True, timeout=20)
        except Exception as exc:
            return emit(args, f"停止失败：{exc}", {"ok": False, "error": str(exc)}, EXIT_ENV)
        deadline = time.time() + 8
        while time.time() < deadline and api_alive(args.api_base):
            time.sleep(0.4)
        stopped = not api_alive(args.api_base)
        stale_note = _clear_stale_pid(home) if stopped else ""
        msg = ("后端已停止" + ("；" + stale_note if stale_note else "")) if stopped else "后端仍在运行，请查看日志或手动结束进程"
        return emit(args, msg, {"ok": stopped}, EXIT_OK if stopped else EXIT_ENV)
    return emit(args, "未知 backend 子命令", {"ok": False}, EXIT_USAGE)


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        if os.name == "nt":
            out = subprocess.run(["tasklist", "/FI", f"PID eq {pid}", "/NH"], capture_output=True, timeout=8).stdout
            return str(pid).encode() in out
        os.kill(pid, 0)
        return True
    except Exception:
        return False


def _clear_stale_pid(home: Path) -> str:
    """上游 `server stop` 可能留下已失效的 workdir/wx_video_download.pid，导致下次 server 拒绝启动（服务器已在运行）。"""
    pid_file = home / "workdir" / "wx_video_download.pid"
    if not pid_file.exists():
        return ""
    try:
        pid = int(pid_file.read_text(encoding="utf-8").strip() or "0")
    except Exception:
        pid = 0
    if pid and _pid_alive(pid):
        return ""
    try:
        pid_file.unlink()
        return f"已清理残留 pid 文件（PID {pid} 已不存在）"
    except Exception:
        return ""


def _tail(path: Path, n: int) -> str:
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        return chr(10).join(lines[-n:])
    except Exception:
        return ""


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def backend_install(args, home: Path) -> int:
    key = platform_key()
    asset = RELEASE_ASSETS.get(key)
    if not asset:
        return emit(args, f"当前平台 {key} 没有预置校验信息，请从 {BACKEND_REPO} Releases 手动下载。", {"ok": False, "error": "unsupported_platform", "platform": key}, EXIT_ENV)
    filename, expected = asset
    destination = home / "backend" / BACKEND_TAG
    exe_name = "wx_video_download.exe" if key.startswith("windows") else "wx_video_download"
    if (destination / exe_name).is_file() and not args.force:
        return emit(args, f"后端已安装：{destination / exe_name}", {"ok": True, "cached": True, "backend_exe": str(destination / exe_name), "tag": BACKEND_TAG})
    url = f"https://github.com/{BACKEND_REPO}/releases/download/{BACKEND_TAG}/{filename}"
    tmpdir = Path(tempfile.mkdtemp(prefix="shipinhao-backend-"))
    archive = tmpdir / filename
    try:
        req = urllib.request.Request(url, headers={"User-Agent": f"{SKILL_NAME}/{SKILL_VERSION}"})
        with urllib.request.urlopen(req, timeout=300) as resp, open(archive, "wb") as out:
            shutil.copyfileobj(resp, out)
        actual = _sha256(archive)
        if actual.lower() != expected.lower():
            return emit(args, f"SHA-256 不匹配，已拒绝安装：期望 {expected}，实际 {actual}", {"ok": False, "error": "sha256_mismatch"}, EXIT_ENV)
        stage = home / "backend" / (".stage-" + BACKEND_TAG)
        if stage.exists():
            shutil.rmtree(stage, ignore_errors=True)
        stage.mkdir(parents=True)
        if filename.endswith(".zip"):
            with zipfile.ZipFile(archive) as bundle:
                for member in bundle.infolist():
                    target = (stage / member.filename).resolve()
                    if stage.resolve() not in target.parents and target != stage.resolve():
                        raise ValueError("archive path escapes destination")
                    if (member.external_attr >> 16) & 0o170000 == 0o120000:
                        raise ValueError("archive symlink not allowed")
                bundle.extractall(stage)
        else:
            with tarfile.open(archive, "r:gz") as bundle:
                for member in bundle.getmembers():
                    if member.issym() or member.islnk() or not (member.isfile() or member.isdir()):
                        raise ValueError("archive special entries not allowed")
                    target = (stage / member.name).resolve()
                    if stage.resolve() not in target.parents and target != stage.resolve():
                        raise ValueError("archive path escapes destination")
                bundle.extractall(stage)
        found = next(stage.rglob(exe_name), None)
        if not found:
            return emit(args, "压缩包内未找到 wx_video_download 可执行文件", {"ok": False, "error": "exe_missing"}, EXIT_ENV)
        if destination.exists():
            shutil.rmtree(destination, ignore_errors=True)
        destination.parent.mkdir(parents=True, exist_ok=True)
        stage.replace(destination)
        exe = destination / exe_name
        try:
            exe.chmod(exe.stat().st_mode | 0o700)
        except Exception:
            pass
        save_json(home / "settings.json", {**load_json(home / "settings.json", {}), "backend_exe": str(exe), "backend_tag": BACKEND_TAG, "sha256": actual, "source": url})
        return emit(args, f"后端安装完成：{exe}（{BACKEND_TAG}，SHA-256 已校验）", {"ok": True, "backend_exe": str(exe), "tag": BACKEND_TAG, "sha256": actual})
    except Exception as exc:
        return emit(args, f"安装失败：{exc}", {"ok": False, "error": str(exc)}, EXIT_ENV)
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


# --------------------------------------------------------------------------- backend launcher (shared)
def start_backend(home: Path, api_base: str, safe: bool, wait: float) -> tuple[bool, str, dict]:
    """启动后端 server 进程（已运行则直接返回）。返回 (ok, message, payload)。"""
    exe = find_backend(home)
    if api_alive(api_base):
        return True, f"后端已在运行：{api_base}", {"ok": True, "api_base": api_base, "already_running": True}
    if not exe:
        return False, "未找到 wx_video_download，先运行: autodl.py backend install", {"ok": False, "error": "backend_missing", "api_base": api_base}
    stale_note = _clear_stale_pid(home)
    cfg = home / ("config.safe.yaml" if safe else "config.yaml")
    log_path = home / "logs" / "backend.log"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    cmd = [str(exe), "server", "-c", str(cfg), "--workdir", str(home / "workdir"), "--enable-log"]
    env = dict(os.environ)
    env.setdefault("WX_ENABLE_LOG", "1")
    kwargs: dict = {"cwd": str(exe.parent), "stdin": subprocess.DEVNULL, "stdout": open(log_path, "ab"), "stderr": subprocess.STDOUT, "env": env}
    if os.name == "nt":
        kwargs["creationflags"] = 0x00000008 | 0x00000200  # DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP
    else:
        kwargs["start_new_session"] = True
    subprocess.Popen(cmd, **kwargs)
    ok = wait_api(api_base, wait)
    tail = _tail(log_path, 12) if not ok else ""
    mode = "安全模式（不启用代理，仅 API/MCP）" if safe else "完整模式（启用本地代理，首次运行会安装根证书并设置系统代理）"
    msg = (f"后端已启动：{api_base}（{mode}）\n日志：{log_path}" if ok else f"后端启动失败或超时（{wait}s）。日志末尾：\n{tail}")
    if stale_note:
        msg += "\n" + stale_note
    if not safe and not ok:
        msg += "\n提示：完整模式需要管理员权限安装根证书。请右键以管理员身份打开终端后再试，或先 `backend start --safe` 验证 API。"
    return ok, msg, {"ok": ok, "api_base": api_base, "mode": "safe" if safe else "full", "log": str(log_path)}


# --------------------------------------------------------------------------- system proxy (Windows WinINET)
_INET_SETTINGS = r"Software\Microsoft\Windows\CurrentVersion\Internet Settings"
DEFAULT_LOCAL_PROXY_PORT = 2023


def system_proxy_get() -> dict:
    """读取当前系统代理（仅 Windows 的 WinINET 设置；其他平台返回 supported=False）。"""
    if os.name != "nt":
        return {"supported": False}
    import winreg
    out = {"supported": True, "enable": 0, "server": "", "override": ""}
    key = winreg.OpenKey(winreg.HKEY_CURRENT_USER, _INET_SETTINGS, 0, winreg.KEY_READ)
    try:
        for name, field in (("ProxyEnable", "enable"), ("ProxyServer", "server"), ("ProxyOverride", "override")):
            try:
                out[field] = winreg.QueryValueEx(key, name)[0]
            except FileNotFoundError:
                pass
    finally:
        winreg.CloseKey(key)
    try:
        out["enable"] = int(out["enable"] or 0)
    except Exception:
        out["enable"] = 0
    out["server"] = str(out["server"] or "")
    out["override"] = str(out["override"] or "")
    return out


def _wininet_refresh() -> None:
    """通知 WinINET 系统代理已变更，避免设置写入注册表后不立即生效。"""
    try:
        import ctypes
        wininet = ctypes.windll.Wininet
        wininet.InternetSetOptionW(0, 39, 0, 0)  # INTERNET_OPTION_SETTINGS_CHANGED
        wininet.InternetSetOptionW(0, 37, 0, 0)  # INTERNET_OPTION_REFRESH
    except Exception:
        pass


def system_proxy_set(enable: int, server: str | None = None, override: str | None = None) -> bool:
    """写入系统代理。server/override 为 None 时不改对应项。"""
    if os.name != "nt":
        return False
    import winreg
    key = winreg.OpenKey(winreg.HKEY_CURRENT_USER, _INET_SETTINGS, 0, winreg.KEY_SET_VALUE)
    try:
        winreg.SetValueEx(key, "ProxyEnable", 0, winreg.REG_DWORD, int(enable))
        if server is not None:
            winreg.SetValueEx(key, "ProxyServer", 0, winreg.REG_SZ, str(server))
        if override is not None:
            winreg.SetValueEx(key, "ProxyOverride", 0, winreg.REG_SZ, str(override))
    finally:
        winreg.CloseKey(key)
    _wininet_refresh()
    return True


def ensure_local_proxy(home: Path, port: int = DEFAULT_LOCAL_PROXY_PORT) -> tuple[bool, str]:
    """确保系统代理指向后端本地代理（127.0.0.1:2023）。首次改写前把用户原设置备份到 proxy_backup.json。"""
    target = f"127.0.0.1:{port}"
    cur = system_proxy_get()
    if not cur.get("supported"):
        return True, "非 Windows 系统，跳过系统代理设置"
    if cur["enable"] == 1 and cur["server"] == target:
        return True, f"系统代理已是 {target}"
    backup = home / "proxy_backup.json"
    if not backup.exists():
        save_json(backup, {"enable": cur["enable"], "server": cur["server"], "override": cur["override"], "saved_at": now_iso()})
    try:
        system_proxy_set(1, target, cur["override"])
    except Exception as exc:
        return False, f"写入系统代理失败（可能缺少权限）：{exc}"
    now = system_proxy_get()
    if now["enable"] == 1 and now["server"] == target:
        return True, f"系统代理已从 {cur['server'] or '未设置'} 切到 {target}（原设置已备份到 {backup}）"
    return False, f"系统代理写入后未生效（当前 {now['enable']}/{now['server']}）"


def cmd_proxy(args) -> int:
    home = get_home()
    ensure_home(home)
    action = args.proxy_action
    if action == "show":
        cur = system_proxy_get()
        if not cur.get("supported"):
            return emit(args, "非 Windows 系统，无 WinINET 系统代理。", cur)
        backup = load_json(home / "proxy_backup.json", None)
        human = f"系统代理：{'开启' if cur['enable'] == 1 else '关闭'}，服务器 {cur['server'] or '（空）'}\n" + (f"备份（自动切换前的原设置）：{'开启' if backup.get('enable') == 1 else '关闭'}，{backup.get('server') or '（空）'}" if backup else "备份：无")
        return emit(args, human, {"ok": True, **cur, "backup": backup})
    if action == "on":
        ok, msg = ensure_local_proxy(home)
        return emit(args, msg, {"ok": ok, "message": msg}, EXIT_OK if ok else EXIT_ENV)
    if action == "off":
        cur = system_proxy_get()
        backup = load_json(home / "proxy_backup.json", None)
        if not cur.get("supported"):
            return emit(args, "非 Windows 系统，无需恢复。", {"ok": True})
        try:
            if backup:
                system_proxy_set(1 if backup.get("enable") == 1 else 0, backup.get("server") or "", backup.get("override") or cur.get("override", ""))
                msg = f"已恢复到自动切换前的系统代理：{'开启' if backup.get('enable') == 1 else '关闭'}，{backup.get('server') or '（空）'}"
            else:
                system_proxy_set(0, None, cur.get("override", ""))
                msg = "没有备份文件，已把系统代理关闭（不再指向本地抓包端口）"
        except Exception as exc:
            return emit(args, f"恢复系统代理失败：{exc}", {"ok": False, "error": str(exc)}, EXIT_ENV)
        now = system_proxy_get()
        return emit(args, msg + f"（当前：{'开启' if now['enable'] == 1 else '关闭'}，{now['server'] or '（空）'}）", {"ok": True, "proxy": now})
    return emit(args, "未知 proxy 子命令", {"ok": False}, EXIT_USAGE)


# --------------------------------------------------------------------------- commands: auto (unattended scheduled entry)
def _run_json(argv: list[str], timeout: float = 900) -> tuple[int, dict | None, str]:
    """以子进程调用 autodl.py 自身（--json），返回 (退出码, 解析后的 JSON, 原始输出)。"""
    try:
        proc = subprocess.run([sys.executable, str(Path(__file__).resolve()), "--json", *argv], capture_output=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return EXIT_ENV, None, "子命令超时"
    raw = (proc.stdout or b"").decode("utf-8", "replace").strip()
    try:
        return proc.returncode, json.loads(raw), raw
    except Exception:
        return proc.returncode, None, raw + "\n" + (proc.stderr or b"").decode("utf-8", "replace").strip()


def _append_auto_log(home: Path, rec: dict) -> None:
    log = home / "logs" / "cron.log"
    try:
        log.parent.mkdir(parents=True, exist_ok=True)
        with open(log, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec, ensure_ascii=False) + chr(10))
    except Exception:
        pass
    save_json(home / "logs" / "last_auto.json", rec)


_TASK_STATUS = {0: "等待", 1: "准备", 2: "下载中", 3: "暂停", 4: "合并", 5: "完成", 6: "失败", 7: "取消"}


def _extract_tasks(data) -> list[dict]:
    if isinstance(data, dict):
        for key in ("list", "items", "tasks", "rows", "records"):
            if isinstance(data.get(key), list):
                return data[key]
        return []
    return data if isinstance(data, list) else []


def _wechat_running() -> bool:
    """电脑端微信（4.x 进程名 Weixin.exe / 3.x 为 WeChat.exe）是否在运行。"""
    if os.name != "nt":
        return False
    for image in ("Weixin.exe", "WeChat.exe"):
        try:
            out = subprocess.run(["tasklist", "/FI", f"IMAGENAME eq {image}", "/NH"], capture_output=True, timeout=8).stdout.decode("utf-8", "replace")
        except Exception:
            out = ""
        if image.lower() in out.lower():
            return True
    return False


def _wechat_exe_candidates() -> list[Path]:
    bases = [os.environ.get("ProgramFiles"), os.environ.get("ProgramFiles(x86)"), "D:\\Program Files", "C:\\Program Files", "D:\\", "C:\\"]
    out: list[Path] = []
    for base in bases:
        if not base:
            continue
        for sub in ("Weixin\\Weixin.exe", "Tencent\\Weixin\\Weixin.exe", "WeChat\\WeChat.exe", "Tencent\\WeChat\\WeChat.exe"):
            p = Path(base) / sub
            if p.is_file() and p not in out:
                out.append(p)
    return out


def _launch_wechat() -> tuple[bool, str]:
    if _wechat_running():
        return True, "微信进程已在运行"
    cands = _wechat_exe_candidates()
    last = "未在常见安装目录找到 Weixin.exe / WeChat.exe"
    for exe in cands:
        try:
            subprocess.Popen([str(exe)], cwd=str(exe.parent), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return True, f"已启动微信：{exe}"
        except Exception as exc:
            last = f"启动 {exe} 失败：{exc}"
    return False, last


def cmd_auto(args) -> int:
    """无人值守定时入口：确保后端在跑 → 确保系统代理指向本地 → 等视频号页面 → run 下载 → 等任务跑完 → 写日志。

    任何一步不满足条件都会以明确退出码结束（3=页面未连接，4=后端不可用），不会假装成功。
    """
    home = get_home()
    ensure_home(home)
    t0 = time.time()
    steps: list[dict] = []
    lines: list[str] = []

    def finish(code: int, error: str = "", extra: dict | None = None) -> int:
        rec = {"ts": now_iso(), "dry_run": bool(args.dry_run), "ok": code == EXIT_OK, "exit": code, "error": error,
               "seconds": round(time.time() - t0, 1), "steps": steps, "lines": lines}
        if extra:
            rec.update(extra)
        _append_auto_log(home, rec)
        return emit(args, chr(10).join(lines) or error or "完成", rec, code)

    # 1) 后端
    if api_alive(args.api_base):
        steps.append({"step": "backend", "action": "already_running", "ok": True})
        lines.append(f"后端：运行中（{args.api_base}）")
    else:
        ok, msg, payload = start_backend(home, args.api_base, True, args.wait_backend)
        steps.append({"step": "backend", "action": "started" if ok else "start_failed", "ok": ok, "message": msg[-400:]})
        if not ok:
            lines.append("后端：原未运行且自动启动失败。" + msg[-300:])
            return finish(EXIT_BACKEND, "backend_down")
        lines.append("后端：原未运行，已自动启动（安全配置 config.safe.yaml）")

    # 2) 系统代理
    if args.no_proxy:
        steps.append({"step": "proxy", "action": "skipped", "ok": True})
    else:
        ok, msg = ensure_local_proxy(home)
        steps.append({"step": "proxy", "ok": ok, "message": msg})
        lines.append("系统代理：" + msg)
        if not ok:
            return finish(EXIT_BACKEND, "proxy_set_failed")

    # 3) 等视频号页面连接（等不到时，如果微信没开则尝试拉起微信再等一轮）
    client = make_client(args)
    wait_page = max(0.0, args.wait_page)
    started_wait = time.time()
    page_ok, last_err = False, ""

    def _wait_page(seconds: float) -> bool:
        nonlocal last_err
        deadline = time.time() + seconds
        while True:
            try:
                if page_status(client).get("available"):
                    return True
            except (MCPUnavailable, MCPToolError) as exc:
                last_err = str(exc)
            if time.time() >= deadline:
                return False
            time.sleep(3)

    page_ok = _wait_page(wait_page)
    woke = ""
    if not page_ok and not args.no_wake_wechat and not _wechat_running():
        ok_wake, woke = _launch_wechat()
        steps.append({"step": "wake_wechat", "ok": ok_wake, "message": woke})
        if ok_wake:
            lines.append("微信未运行：" + woke + "，再等 " + str(int(wait_page)) + " 秒看页面能否连上…")
            page_ok = _wait_page(wait_page)
    steps.append({"step": "page", "ok": page_ok, "waited_seconds": round(time.time() - started_wait, 1), "last_error": last_err[:200]})
    if not page_ok:
        lines.append(f"视频号页面：等待 {int(time.time() - started_wait)} 秒仍未连接。")
        if woke:
            lines.append("  → 微信刚被自动启动，但视频号页面还没连上；请确认微信已登录并打开「视频号」页面。")
        else:
            lines.append("  → 请在电脑端微信里打开「视频号」页面（播放任意视频几秒），下次运行即可自动接上。")
        return finish(EXIT_PAGE, "page_not_connected")
    lines.append("视频号页面：已连接")

    # 4) 检查并下载
    run_argv = ["run", "--pages", str(args.pages), "--limit-per-account", str(args.limit_per_account)]
    if args.account:
        run_argv += ["--account", args.account]
    if args.since_hours:
        run_argv += ["--since-hours", str(args.since_hours)]
    if args.replays:
        run_argv.append("--replays")
    if args.dry_run:
        run_argv.append("--dry-run")
    code, report, raw = _run_json(run_argv)
    steps.append({"step": "run", "exit": code})
    if not isinstance(report, dict):
        lines.append("检查/创建下载任务失败：" + raw[-300:])
        return finish(code or EXIT_ENV, "run_failed")

    task_ids: list[str] = []
    summary: list[dict] = []
    for a in report.get("accounts", []):
        entry = {"name": a.get("name"), "fetched": a.get("fetched", 0), "new": len(a.get("new") or []),
                 "created": len(a.get("downloaded") or []), "failed": len(a.get("failed") or []), "baseline": bool(a.get("baseline"))}
        summary.append(entry)
        if a.get("baseline"):
            lines.append(f"[{a['name']}] 首次接入：记下当前 {a.get('fetched', 0)} 条为基线（不下载历史）")
            continue
        if (a.get("errors") or []):
            for err in a["errors"]:
                lines.append(f"[{a['name']}] 提示：{str(err)[:160]}")
        if not entry["new"] and not entry["created"] and not entry["failed"]:
            lines.append(f"[{a['name']}] 无新作品（检查 {a.get('fetched', 0)} 条）")
            continue
        if args.dry_run:
            lines.append(f"[{a['name']}] 发现 {entry['new']} 条新作品（dry-run，不下载）：")
            for s in a.get("skipped") or []:
                lines.append(f"    · {str(s.get('title', ''))[:70]}")
            continue
        skipped_existing = [d for d in (a.get("downloaded") or []) if d.get("already_skipped")]
        created_list = [d for d in (a.get("downloaded") or []) if not d.get("already_skipped")]
        entry["created"] = len(created_list)
        entry["skipped_existing"] = len(skipped_existing)
        parts = [f"新建下载任务 {len(created_list)} 条"]
        if skipped_existing:
            parts.append(f"本地已存在跳过 {len(skipped_existing)} 条")
        if entry["failed"]:
            parts.append(f"失败 {entry['failed']} 条")
        lines.append(f"[{a['name']}] 新作品 {entry['new']} 条：" + "，".join(parts))
        for d in created_list:
            tid = d.get("task_id")
            if tid is not None:
                task_ids.append(str(tid))
            lines.append(f"    · {str(d.get('title', ''))[:60]} → 任务 {tid if tid is not None else '（已排队）'}")
        for d in skipped_existing:
            lines.append(f"    · {str(d.get('title', ''))[:60]} → 本地已有文件，跳过")
        for f in a.get("failed") or []:
            lines.append(f"    ✗ {str(f.get('title', ''))[:60]}：{str(f.get('error', ''))[:120]}")

    # 5) 等下载任务跑完（状态 5 才算真正下载完成）
    task_results: list[dict] = []
    if task_ids and not args.dry_run and args.wait_tasks > 0:
        wanted = set(task_ids)
        seen_status: dict[str, tuple] = {}
        deadline = time.time() + args.wait_tasks
        while time.time() < deadline:
            try:
                res = client.call("get_download_tasks", {"page": 1, "page_size": 50})
                for t in _extract_tasks(res.get("data")):
                    if not isinstance(t, dict):
                        continue
                    tid = _first(t, "id", "taskId", "task_id")
                    if tid is not None:
                        seen_status[str(tid)] = (t.get("status"), _first(t, "name", "title", "filename", "fileName") or "")
            except (MCPUnavailable, MCPToolError):
                pass
            if all(seen_status.get(tid, (None,))[0] in (5, 6, 7) for tid in wanted):
                break
            time.sleep(4)
        for tid in task_ids:
            st, name = seen_status.get(tid, (None, ""))
            task_results.append({"id": tid, "status": st, "status_text": _TASK_STATUS.get(st, "未出现在任务列表") if st is not None else "未出现在任务列表", "name": name})
        for tr in task_results:
            lines.append(f"    任务 #{tr['id']}：{tr['status_text']}" + (f" {str(tr['name'])[:50]}" if tr["name"] else ""))
        steps.append({"step": "wait_tasks", "count": len(task_results), "done": sum(1 for t in task_results if t["status"] == 5)})

    done_cnt = sum(1 for t in task_results if t["status"] == 5)
    failed_tasks = [t for t in task_results if t["status"] in (6, 7)]
    if args.dry_run:
        lines.append("完成（dry-run）：未创建下载任务。")
    elif not task_ids and not report.get("failed"):
        if report.get("downloaded"):
            lines.append(f"完成：{report['downloaded']} 条新作品本地已存在文件，后端已跳过（未新建任务）。")
        else:
            lines.append("完成：无新作品，未创建下载任务。")
    else:
        lines.append(f"完成：新建下载任务 {len(task_ids)} 个，已完成（状态 5）{done_cnt} 个" + (f"，失败/取消 {len(failed_tasks)} 个" if failed_tasks else "") + "。")
        if task_ids and len(task_results) < len(task_ids):
            lines.append("注意：部分任务创建后未拿到任务号，请用 autodl.py tasks 查看实际状态。")

    final = code
    if code == EXIT_OK and (report.get("failed") or failed_tasks):
        final = EXIT_PARTIAL
    extra = {"run_exit": code, "summary": summary, "task_ids": task_ids, "tasks": task_results,
             "created": report.get("downloaded", 0), "failed_create": report.get("failed", 0), "baselined": report.get("baselined", 0)}
    if final != EXIT_OK:
        return finish(final, "partial_failure", extra)
    return finish(EXIT_OK, "", extra)


# --------------------------------------------------------------------------- argparse
def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="autodl.py", description="视频号关注账号自动下载（基于 wx_channels_download 本地 API/MCP）")
    p.add_argument("--api-base", default=os.environ.get("SHIPINHAO_API_BASE") or DEFAULT_API_BASE, help="本地 API 地址（默认 http://127.0.0.1:2022）")
    p.add_argument("--mcp-url", default=os.environ.get("SHIPINHAO_MCP_URL") or "", help="MCP 端点（默认 http://127.0.0.1:2022/mcp）")
    p.add_argument("--json", action="store_true", help="输出结构化 JSON")
    sub = p.add_subparsers(dest="command", required=True)

    sub.add_parser("status", help="查看后端 / MCP / 页面连接 / 关注列表状态").set_defaults(func=cmd_status)
    sub.add_parser("doctor", help="环境自检").set_defaults(func=cmd_doctor)
    rs = sub.add_parser("resolve", help="把关注列表里的名称解析为 username")
    rs.add_argument("--name")
    rs.set_defaults(func=cmd_resolve)

    w = sub.add_parser("watch", help="管理关注列表")
    wsub = w.add_subparsers(dest="watch_action", required=True)
    wa = wsub.add_parser("add", help="添加关注账号")
    wa.add_argument("name")
    wa.add_argument("--username", help="直接指定 @finder username，跳过搜索解析")
    wa.add_argument("--note")
    wa.set_defaults(func=cmd_watch)
    wsub.add_parser("list", help="列出关注账号").set_defaults(func=cmd_watch)
    wr = wsub.add_parser("remove", help="移除关注账号"); wr.add_argument("name"); wr.set_defaults(func=cmd_watch)
    for act in ("enable", "disable"):
        wsub.add_parser(act, help=f"{act} 关注账号").add_argument("name")
    wsub.choices["enable"].set_defaults(func=cmd_watch)
    wsub.choices["disable"].set_defaults(func=cmd_watch)
    wi = wsub.add_parser("import-followed", help="把当前微信关注的视频号导入关注列表")
    wi.add_argument("--top", type=int, default=0, help="只导入前 N 个（0=全部）")
    wi.set_defaults(func=cmd_watch)

    b = sub.add_parser("baseline", help="把账号当前已有作品标记为已见（不下载），之后只下载新作品")
    b.add_argument("--name", help="只处理某个账号")
    b.add_argument("--pages", type=int, default=2, help="翻页数（默认 2）")
    b.add_argument("--replays", action="store_true", help="同时读取直播回放")
    b.set_defaults(func=cmd_baseline)

    r = sub.add_parser("run", help="检查关注账号并自动下载新作品")
    r.add_argument("--account", help="只处理某个账号（名称或 username）")
    r.add_argument("--pages", type=int, default=1, help="每个账号拉取的列表页数（默认 1，最新在前）")
    r.add_argument("--limit-per-account", type=int, default=3, help="每个账号本次最多下载几条（默认 3）")
    r.add_argument("--since-hours", type=float, default=0, help="只处理 N 小时内发布的作品（0=不限）")
    r.add_argument("--replays", action="store_true", help="同时检查直播回放")
    r.add_argument("--include-existing", action="store_true", help="首次接入的账号也下载历史（默认只建基线）")
    r.add_argument("--dry-run", action="store_true", help="只列出将下载的作品，不创建任务")
    r.add_argument("--all", action="store_true", help=argparse.SUPPRESS)
    r.set_defaults(func=cmd_run)

    t = sub.add_parser("tasks", help="查看下载任务")
    t.add_argument("--limit", type=int, default=15)
    t.set_defaults(func=cmd_tasks)

    bk = sub.add_parser("backend", help="管理 wx_video_download 后端")
    bsub = bk.add_subparsers(dest="backend_action", required=True)
    bi = bsub.add_parser("install", help="下载并校验上游发布版（v261123）")
    bi.add_argument("--force", action="store_true")
    bi.set_defaults(func=cmd_backend)
    bs = bsub.add_parser("start", help="启动后端 server 模式")
    bs.add_argument("--safe", action="store_true", help="安全模式：不启用代理/证书，仅 API+MCP（用于验证或服务器）")
    bs.add_argument("--wait", type=float, default=25, help="等待 API 就绪的秒数")
    bs.set_defaults(func=cmd_backend)
    bsub.add_parser("stop", help="停止后端").set_defaults(func=cmd_backend)
    bsub.add_parser("status", help="后端运行状态").set_defaults(func=cmd_backend)

    px = sub.add_parser("proxy", help="查看 / 切换 / 恢复系统代理（Windows WinINET）")
    px.add_argument("proxy_action", choices=("show", "on", "off"), help="show=查看；on=指向本地 2023；off=恢复切换前的设置")
    px.set_defaults(func=cmd_proxy)

    au = sub.add_parser("auto", help="无人值守定时入口：自愈后端与系统代理 → 等视频号页面 → 下载新作品 → 等任务完成 → 写日志")
    au.add_argument("--account", help="只处理某个账号（名称或 username）")
    au.add_argument("--pages", type=int, default=2, help="每个账号拉取的列表页数（默认 2）")
    au.add_argument("--limit-per-account", type=int, default=5, help="每个账号本次最多下载几条（默认 5）")
    au.add_argument("--since-hours", type=float, default=0, help="只处理 N 小时内发布的作品（0=不限）")
    au.add_argument("--replays", action="store_true", help="同时检查直播回放")
    au.add_argument("--dry-run", action="store_true", help="只列出将下载的作品，不创建任务")
    au.add_argument("--no-proxy", action="store_true", help="不检查/不改系统代理")
    au.add_argument("--no-wake-wechat", action="store_true", help="页面等不到时不自动启动微信")
    au.add_argument("--wait-backend", type=float, default=25, help="启动后端后等待 API 就绪的秒数")
    au.add_argument("--wait-page", type=float, default=90, help="等待视频号页面连接的秒数（默认 90）")
    au.add_argument("--wait-tasks", type=float, default=420, help="等待下载任务完成的秒数（默认 420；0=不等）")
    au.set_defaults(func=cmd_auto)
    return p


def _hoist_global_flags(argv: list[str]) -> list[str]:
    """允许把 --json / --api-base / --mcp-url 写在子命令后面（agent 最常这么写）。"""
    flags, rest, i = [], [], 0
    while i < len(argv):
        tok = argv[i]
        name = tok.split("=", 1)[0]
        if name == "--json":
            flags.append(tok)
            i += 1
        elif name in ("--api-base", "--mcp-url"):
            if "=" in tok or i + 1 >= len(argv):
                flags.append(tok)
                i += 1
            else:
                flags.extend([tok, argv[i + 1]])
                i += 2
        else:
            rest.append(tok)
            i += 1
    return flags + rest


def main(argv=None) -> int:
    parser = build_parser()
    raw = list(sys.argv[1:] if argv is None else argv)
    args = parser.parse_args(_hoist_global_flags(raw))
    try:
        return args.func(args)
    except MCPUnavailable as exc:
        return emit(args, str(exc), {"ok": False, "error": str(exc)}, EXIT_BACKEND)
    except MCPToolError as exc:
        return emit(args, str(exc), {"ok": False, "error": str(exc)}, EXIT_PAGE)
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
