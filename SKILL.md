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

### 4. 定时自动化

用 WorkBuddy 的定时任务（automation）在工作时间每隔一段时间跑一次 `run`，例如：

```bash
python ~/.workbuddy/skills/shipinhao-autodl/scripts/autodl.py run --json
```

前提：那时电脑端微信在线且后端在跑（可在自动化提示词里先跑 `status`，后端没起就 `backend start`，页面没连就跳过并说明原因）。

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
