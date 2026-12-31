# 后端 MCP 工具与返回结构速查（wx_channels_download v261123）

MCP 端点：`http://127.0.0.1:2022/mcp`（Streamable HTTP，JSON-RPC 2.0，无状态；客户端见 `scripts/mcp_client.py`）。
`tools/list` 共 39 个工具（`GET /api/mcp/status` 可查当前启用列表）。本 skill 只用到下面这些：

## 1. 页面状态与账号

| 工具 | 参数 | 返回要点 |
|---|---|---|
| `get_wxchannels_status` | 无 | `{"available": true/false}`，false 表示没有视频号页面连上 `/ws/channels` |
| `search_wxchannels_accounts` | `keyword`（必填）、`next_marker` | 微信原始响应；账号联系人对象含 `username`（`xxx@finder`）与 `nickname`，散落在 `data.infoList[].contact` 等位置，脚本用递归搜索兜底 |
| `get_wxchannels_followed_accounts` | `next_marker` | 当前微信用户关注的视频号列表；翻页游标为 `data.lastBuffer` |
| `get_wxchannels_account_videos` | `username`（必填，缺 `@finder` 自动补齐）、`next_marker` | `{errCode, errMsg, data: {object: [...], lastBuffer, continueFlag}}`；每个 object 含 `id`(即 oid)、`objectNonceId`(即 nid)、`objectDesc.description`(标题/文案)、`createtime`、`contact.nickname` |
| `get_wxchannels_live_replays` | 同上 | 直播回放列表，结构类似，条目同样带 `id`/`objectNonceId` |
| `get_wxchannels_play_history` / `get_wxchannels_interacted_videos` | `next_marker`（后者 `flag` 默认 7） | 播放记录 / 赞过与收藏，用于「顺便下载我看过的」扩展 |

翻页规则：把上一页响应里的 `data.lastBuffer` 原样作为下一次的 `next_marker`；`continueFlag == 0` 时结束。不要自己解码改写游标。

## 2. 下载

| 工具 | 参数 | 返回要点 |
|---|---|---|
| `download_wxchannels_video` | `oid` + `nid`，或 `eid`，或分享链接 `url`；可选 `download_dir`、`filename`、`existing_action`(error/skip/overwrite/duplicate)、`video_variant_key/spec` | `{created, started, skipped, task:{id,...}, ids:[任务id...], source}`。工具内部会先取视频详情再创建任务，**不需要**先调 `get_wxchannels_video_profile` |
| `download_content` | `job_id`（来自 `fetch_content`）或 `url` | 通用平台下载入口；`wait_for_completion: true` 可等待完成 |
| `get_download_tasks` | `page`、`page_size`(≤100)、`statuses`(0-7) | 任务列表与统计；状态：0 等待 / 1 准备 / 2 下载中 / 3 暂停 / 4 合并 / 5 完成 / 6 失败 / 7 取消 |
| `get_download_task_detail` | `id` | 任务、文件、进度、关联内容 |
| `download_wxchannels_live` | `account`（精确昵称或 username） | 自动定位当前直播并建任务；只用于「正在直播」 |

## 3. 错误形态

- 工具级错误：`result.isError = true`，`content[0].text` 为中文原因（如「工具参数无效: json: unknown field "limit"」）。
- 业务级错误：HTTP 200 但 `structuredContent.errCode != 0`，`errMsg` 为微信侧原因。
- 本 skill 的 `mcp_client.py` 把 `isError` 转成 `MCPToolError`，`errCode != 0` 由 `parse_feed_response` 识别并写入错误列表。

## 4. 上游文档（仓库内路径）

- `docs/cli/mcp.md`、`docs/feature/mcp.md`、`docs/feature/mcp/commands.md`
- `docs/feature/mcp/scenarios/fetch-and-download.md`、`query-account-content.md`
- `docs/config/channels/*.md`（视频号相关配置：`channels.download.defaultHighest`、`forceCheckAllFeeds` 等）
- 工具 schema 以运行中的 `tools/list` 为准（版本升级后字段可能变化，脚本解析处都做了多键兜底）。
