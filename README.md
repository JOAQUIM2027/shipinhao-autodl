# shipinhao-autodl · 视频号关注账号自动下载 Skill

> 关注的视频号一发新作品，就自动下载到本地。基于 [`ltaoo/wx_channels_download`](https://github.com/ltaoo/wx_channels_download)（v261123）的本地 API + MCP，不依赖任何第三方在线解析服务。

## 它解决什么

| 需求 | 命令 |
|---|---|
| 把某个视频号加入关注 | `autodl.py watch add "名称"` → `autodl.py resolve`（或 `--username xxx@finder`） |
| 一次性导入当前微信关注的视频号 | `autodl.py watch import-followed --top 20` |
| 首次接入不下载历史，只记基线 | `autodl.py baseline` |
| 检查新作品并自动下载 | `autodl.py run`（`--dry-run` 先预览） |
| 定时无人值守下载（自愈后端/代理/等页面/等完成/写日志） | `autodl.py auto`（见 SKILL.md「定时自动化」） |
| 系统代理查看/切换/恢复 | `autodl.py proxy show` / `on` / `off` |
| 回填某账号历史（限条数） | `autodl.py run --include-existing --limit-per-account 5` |
| 查看下载进度 | `autodl.py tasks` |
| 环境自检 | `autodl.py doctor` / `autodl.py status` |
| 安装/启停后端 | `autodl.py backend install` / `start` / `stop` |

## 安装

```bash
# 1) 放到 WorkBuddy 用户级技能目录（Windows: %USERPROFILE%\.workbuddy\skills\）
git clone https://github.com/JOAQUIM2027/shipinhao-autodl.git ~/.workbuddy/skills/shipinhao-autodl

# 2) 安装下载后端（从 ltaoo/wx_channels_download 官方 Release 下载 v261123 并校验 SHA-256）
python ~/.workbuddy/skills/shipinhao-autodl/scripts/autodl.py backend install

# 3) 首次完整模式启动：以管理员身份运行（会安装根证书并设置系统代理 127.0.0.1:2023）
python ~/.workbuddy/skills/shipinhao-autodl/scripts/autodl.py backend start
```

要求：Python 3.9+、Windows 10/11（macOS/Linux 同样可装，后端有对应 Release）、电脑端微信已登录。

## 自动下载怎么运作

```
电脑端微信「视频号」页面 ──(本地代理 127.0.0.1:2023)──> wx_video_download server（API/MCP 127.0.0.1:2022）
                                                             ▲
autodl.py run ──MCP tools/call──> get_wxchannels_account_videos（关注账号作品列表）
                     └──────────> download_wxchannels_video（oid+nid → 创建并启动下载任务）
```

- 关注列表：`~/.shipinhao-autodl/watchlist.json`
- 去重与下载记录：`~/.shipinhao-autodl/state.json`
- 默认下载目录：`~/.shipinhao-autodl/downloads`，文件模板 `{{author}}/{{filename}}_{{spec}}`

## 目录结构

```
shipinhao-autodl/
├── SKILL.md                      # WorkBuddy Skill 主文档（触发条件、工作流、退出码）
├── README.md
├── LICENSE
├── config/default-config.yaml    # 上游 v261123 默认 config.yaml 模板（含 __DOWNLOAD_DIR__ 占位符）
├── scripts/
│   ├── autodl.py                 # 全部命令（stdlib only）
│   └── mcp_client.py             # 极简 Streamable-HTTP MCP 客户端（JSON-RPC 2.0，stdlib only）
└── references/
    ├── tools.md                  # MCP 工具与返回结构速查
    └── troubleshooting.md        # 故障排查
```

## 与 qiaomu-wx-video 的关系

- `qiaomu-wx-video` 负责**单条分享链接**的下载（在线解析优先，失败时本地捕获），偏「一次性」。
- `shipinhao-autodl` 负责**账号维度**的持续自动下载（关注列表 + 新作品检测 + 任务创建）。
- 两者共用同一个上游后端 `wx_video_download`，同一时间只能跑一个实例（端口 2022/2023）。

## 边界与限制

- 自动检查需要电脑端微信在线且视频号页面已连上后端；纯命令行/无微信页面时 `get_wxchannels_status` 返回 `available=false`，`run` 以退出码 3 结束。
- 后端完整模式首次需要管理员权限安装根证书、设置系统代理；`--safe` 模式只起 API/MCP，不抓包。
- 视频号接口随微信版本变化，上游更新后本 skill 的解析逻辑（多键兜底）一般无需改动；字段大改时需同步 `parse_feed_response`。
- 只用于下载你有权访问与保存的内容，遵守平台规则与当地法律；上游 `wx_channels_download` 采用 MIT + Commons Clause，不得把其功能作为收费产品出售。

## 许可

本 skill 自身代码 MIT。上游 `wx_channels_download` 为 MIT + Commons Clause；`config/default-config.yaml` 源自上游默认配置。
