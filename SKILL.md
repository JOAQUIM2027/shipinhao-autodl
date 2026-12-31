---
name: shipinhao-autodl
description: 视频号关注账号自动下载。基于本机 wx_channels_download 的本地 API / MCP（127.0.0.1:2022），维护「关注列表」，对关注的视频号账号自动检查新发布的作品并创建下载任务，支持基线、去重、dry-run 与定时运行。当用户要「视频号自动下载」「关注/监控某个视频号的新作品」「批量下载某个视频号」「定时检查视频号更新」时使用。仅处理用户有权访问的内容，不绕过登录/付费/权限。
agent_created: true
---

# shipinhao-autodl

把「刷视频号」变成「关注的号一发新作品就自动躺进硬盘」。全部在本机完成，靠的是上游开源项目 `ltaoo/wx_channels_download` 的本地服务：

- 后端以 `server` 模式运行：`http://127.0.0.1:2022`，MCP 端点 `http://127.0.0.1:2022/mcp`。
- 自动检查依赖电脑端微信开着「视频号」页面（页面会连上后端的 `/ws/channels`，后端的 `get_wxchannels_status` 返回 `available=true`）。
- 所有命令都在本 skill 的 `scripts/autodl.py`，只用 Python 标准库，无第三方依赖。

## 何时触发

- 「帮我自动下载某某视频号的新视频」「监控这几个视频号」「关注这个号，有新作品就下下来」。
- 「视频号批量下载」「下载某视频号的全部作品」。
- 「看看视频号自动下载的进度/任务」。

不触发：单条视频号分享链接下载（用 `qiaomu-wx-video` skill）、普通网页/其他平台视频下载、无权访问的私密内容。

## 环境（首查）

先看一次状态，不要猜：

```bash
python ~/.workbuddy/skills/shipinhao-autodl/scripts/autodl.py status --json
python ~/.workbuddy/skills/shipinhao-autodl/scripts/autodl.py doctor
```

`status` 会给出：后端程序路径、本地 API 是否运行、MCP 工具数、视频号页面是否已连接、关注列表与已见作品数量。
`doctor` 逐项自检：python / 后端已安装 / 后端运行 / MCP 工具 / 视频号页面 / 微信进程 / 关注列表 / 配置文件。

- 后端未安装 → `... backend install`（从 `ltaoo/wx_channels_download` 官方 Release 下载 v261123，按内置 SHA-256 校验后解压到 `~/.shipinhao-autodl/backend/v261123/`）。
- 后端未运行 → `... backend start`（完整模式：启用本地代理，首次需管理员权限安装根证书、会设置系统代理）；只验证 API 用 `... backend start --safe`。
- 页面未连接 → 让用户打开电脑端微信 →「视频号」→ 播放任意视频几秒，再重试。

## 工作流

### 1. 加关注

```bash
# 只知道昵称：先入列表，再解析 username（搜索依赖视频号页面已连接）
python scripts/autodl.py watch add "某某说商业"
python scripts/autodl.py resolve

# 已经知道 @finder username：直接指定，免搜索
python scripts/autodl.py watch add "某某说商业" --username "xxx@finder"

# 把当前微信关注的所有视频号一次性导入（前 N 个用 --top N）
python scripts/autodl.py watch import-followed --top 20

python scripts/autodl.py watch list
```

`resolve` 只在「昵称精确唯一匹配」或「唯一候选」时才写入 username；多个同名候选会列出来让用户确认，不自动乱选。

### 2. 建基线（避免第一次把历史全下下来）

```bash
python scripts/autodl.py baseline            # 所有已解析账号：当前作品标记为已见，不下载
python scripts/autodl.py baseline --name "某某说商业" --replays
```

### 3. 自动下载

```bash
python scripts/autodl.py run --dry-run       # 先看会下什么
python scripts/autodl.py run                 # 真正创建下载任务
python scripts/autodl.py run --limit-per-account 5 --since-hours 48
python scripts/autodl.py run --account "某某说商业"
python scripts/autodl.py run --include-existing   # 首次接入的账号也回填历史（新账号）
python scripts/autodl.py tasks --limit 20    # 看下载任务状态
```

`run` 的规则：

1. 对每个启用且已解析 username 的关注账号，调 `get_wxchannels_account_videos`（默认 1 页，最新在前；`--pages N` 翻页；`--replays` 加查直播回放）。
2. 首次接入且未加 `--include-existing` → 只建基线（记下当前列表为已见），不下载；明确告诉用户「之后新发的才会自动下载」。
3. 已见作品用 `state.json` 去重；新作品按发布时间倒序，取前 `--limit-per-account` 条。
4. 逐条调 `download_wxchannels_video`（传 `oid` + `nid`，`existing_action=skip`），记录任务 id；失败写 `attempts` 和错误，下次重试。
5. `--dry-run` 只列表不建任务。

### 4. 定时自动化（无人值守）

用 WorkBuddy 的定时任务（automation）定时跑 `auto`。它把「自愈 + 下载 + 等完成 + 写日志」合成一条命令：

```bash
python ~/.workbuddy/skills/shipinhao-autodl/scripts/autodl.py auto --pages 2 --limit-per-account 5 --wait-page 90 --wait-tasks 420 --json
python ~/.workbuddy/skills/shipinhao-autodl/scripts/autodl.py auto --limit-per-account 1 --wait-tasks 120   # 手动冒烟（真实下载）
python ~/.workbuddy/skills/shipinhao-autodl/scripts/autodl.py auto --dry-run                                 # 只看不下
```

`auto` 每一步都会留痕（`--json` 的 `steps` 与 `lines`）：

1. **后端**：本地 API 不通时用安全配置 `config.safe.yaml` 自动拉起（`start_backend`，已运行的进程不会被打断）。
2. **系统代理**（Windows WinINET）：不是 `127.0.0.1:2023` 时自动写入并通知生效；首次改写前把用户原代理备份到 `~/.shipinhao-autodl/proxy_backup.json`。`--no-proxy` 可跳过。
3. **等视频号页面**：最多 `--wait-page` 秒（默认 90）；若微信没在运行，自动拉起 `Weixin.exe / WeChat.exe` 再等一轮（`--no-wake-wechat` 可关）。仍未连接 → 退出码 3，不假装成功。
4. **下载**：等价于 `run --pages 2 --limit-per-account 5`（已存在文件会被后端跳过并如实标注）。
5. **等任务**：轮询 `get_download_tasks` 直到新建任务进入终态（5 完成 / 6 失败 / 7 取消）或超时 `--wait-tasks`（默认 420 秒）。**只有状态 5 才在汇报里写「已完成」**。
6. **写日志**：每次运行追加一行 JSON 到 `~/.shipinhao-autodl/logs/cron.log`，并覆盖 `logs/last_auto.json`（含 `ok / exit / error / steps / lines / summary / tasks`）。

实测（2026-12-31）：停掉后端后直接跑 `auto`，16 秒内自动拉起后端并等到微信视频号页面重连；隔离状态模拟 1 条新作品，成功建任务 #17 并等到状态 5。

系统代理的日常切换（不依赖定时任务）：

```bash
python scripts/autodl.py proxy show   # 当前系统代理 + 自动切换前的备份
python scripts/autodl.py proxy on     # 指向 127.0.0.1:2023（自动备份原设置）
python scripts/autodl.py proxy off    # 恢复 proxy_backup.json 里的原设置（如 127.0.0.1:7897）
```

注意：`auto` 依赖电脑端微信在线；若定时点微信没开且自动拉起后仍未登录/未打开视频号页，`auto` 会以退出码 3 结束并在汇报里提示用户手动打开一次。

## 退出码（脚本与自动化按此判断）

| 码 | 含义 | 处理 |
|---|---|---|
| 0 | 成功 | — |
| 2 | 用法/关注列表为空 | 先 `watch add` / `resolve` |
| 3 | 视频号页面未连接 | 打开电脑端微信视频号页面后重试 |
| 4 | 后端未运行 | `backend start` |
| 5 | 部分下载失败 | 看输出里的失败条目，下次 `run` 自动重试 |
| 6 | 权限/环境不足 | 管理员身份重开终端，或 `backend start --safe` 验证 |

## 输出约定

- 给用户汇报时引用 `--json` 结果：哪些账号、发现几条新作品、创建了哪些任务号、失败原因、是否需要用户动作（开微信/开代理/管理员权限）。
- 绝不说「已经下载完成」除非 `tasks` 里任务状态为完成（5）；`run` 只是创建并启动下载任务。
- 下载文件位置由后端配置决定：`~/.shipinhao-autodl/config.yaml` 的 `download.dir`（默认 `~/.shipinhao-autodl/downloads`），文件名模板 `{{author}}/{{filename}}_{{spec}}`。

## 合规边界

- 只下载用户有权访问与保存的内容；不绕过登录、付费、权限、地域限制。
- 不把 Cookie、登录态、抓包内容发给任何第三方；本 skill 不联网（除 `backend install` 从 GitHub 官方 Release 下载外）。
- 自动下载到的内容仅供个人学习、研究与对标参考，不要再分发给第三方或用于侵权搬运。

## 参考

- 工具参数与返回结构：`references/tools.md`
- 故障排查：`references/troubleshooting.md`
- 上游：https://github.com/ltaoo/wx_channels_download （本仓库镜像：https://github.com/JOAQUIM2027/wx_channels_download）
