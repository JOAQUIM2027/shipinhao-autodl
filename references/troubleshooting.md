# 故障排查（shipinhao-autodl）

## 1. `run` 报「视频号页面未连接」（退出码 3）

`get_wxchannels_status` 返回 `available=false`。按顺序查：

1. 后端是否以**完整模式**运行？`backend start --safe` 不启用代理，页面永远连不上；用 `backend start`（需要管理员权限安装根证书）。
2. 系统代理是否指向 `127.0.0.1:2023`？（后端启动时会设置；若被其他代理软件覆盖，页面流量不经过后端。）
3. 电脑端微信是否打开？进「视频号」页面，播放任意视频几秒，让页面脚本注册到 `/ws/channels`。
4. 微信版本更新导致注入失效——看 `~/.shipinhao-autodl/logs/backend.log` 与上游 issues，考虑 `backend install --force` 升级到更新的 Release。

## 2. `backend start` 失败 / 超时

- 完整模式首次需要写根证书到系统信任区并改系统代理：必须**以管理员身份**启动终端，否则报错退出。先用 `backend start --safe` 确认 API/MCP 能起，再处理权限。
- 端口 2022/2023 被占用：`netstat -ano | findstr :2022`，关掉旧进程，或改 `~/.shipinhao-autodl/config.yaml` 的 `api.port` / `proxy.port` 并同步改 `--api-base` 与本 skill 的 `SHIPINHAO_API_BASE` / `SHIPINHAO_MCP_URL`。
- 关闭后端后无法上网：系统代理残留。在 Windows「设置 → 网络和 Internet → 代理」关闭手动代理，或重新 `backend start` 后正常 `backend stop`。

## 3. `resolve` 解析不到 username

- 搜索接口依赖视频号页面连接，先解决第 1 条。
- 同名/多候选时脚本不自动选：用 `watch remove` 后 `watch add "名字" --username "xxx@finder"` 精确指定（username 可从视频号页面抓包或 `get_wxchannels_followed_accounts` 结果里拿）。
- `watch import-followed` 可直接把你当前关注的视频号全部导入（username 现成）。

## 4. 运行了但没下载任何东西

- 首次接入的账号默认**只建基线**（避免一次拉下全部历史）；确认基线后再等新作品，或 `run --include-existing` 回填最多 `--limit-per-account` 条。
- `--since-hours` 过滤掉了旧作品。
- 作品已下载过：`state.json` 里 `status=downloaded` 会被跳过；要重下删掉对应条目或把 `run` 的目标账号 `--account` 换掉（`existing_action` 默认 skip）。

## 5. 任务创建了但文件没出现

`run` 只负责创建并启动下载任务。用 `tasks` 看状态：2=下载中、5=完成、6=失败。文件在 `config.yaml` 的 `download.dir`（默认 `~/.shipinhao-autodl/downloads`），文件名模板 `{{author}}/{{filename}}_{{spec}}`。失败任务可等下次重试；视频号流有时效，过久失败需手动重下。

## 6. 与 qiaomu-wx-video 的冲突

两个 skill 共用同一上游后端可以，但**不要同时启动两个 `wx_video_download` 实例**（端口 2022/2023 冲突）。qiaomu-wx-video 的本地捕获流程会自己起停后端；用它的单条链接下载前先 `autodl.py backend stop`，用完再 `backend start`。

## 7. 状态 / 数据在哪

`~/.shipinhao-autodl/`（可用 `SHIPINHAO_HOME` 覆盖）：

- `watchlist.json` 关注列表；`state.json` 去重与下载记录；`settings.json` 后端路径
- `config.yaml`（完整模式）/ `config.safe.yaml`（安全模式）
- `workdir/data.db` 后端 SQLite；`downloads/` 默认下载目录；`logs/backend.log`
