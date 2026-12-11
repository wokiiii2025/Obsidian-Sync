# Obsidian 插件使用说明（v0.2.0）

本文说明 **Zero Knowledge Sync v0.2.0** 插件的安装、零知识登录、实时同步、冲突自动合并、附件管理，以及与 Hermes / 本地 MCP 的零知识协作方式。

## 一、基础使用流程

1. 将插件文件放入 Obsidian Vault 的插件目录：

```text
<Vault>/.obsidian/plugins/obsidian-zero-knowledge-sync/
```

需要包含：

- `manifest.json`
- `main.js`
- `styles.css`

2. 在 Obsidian 中启用插件（支持 macOS / Windows / Linux / iOS / Android）。
3. 打开插件设置 → **账户** 页：
   - 填写 **同步服务器地址**（如需容灾，可在 **备用服务器地址** 每行填一个备用端点）。
   - **已有库登录**：填写 `Vault ID` 与主密码后点击「登录」（客户端只派生并发送 HKDF `AuthKey`，主密码不会发送到服务端；登录后自动获取可轮换 Refresh Token，无需担心令牌静默过期）。
   - **快捷配对登录**：在已登录设备上点击「生成配对链接」（5 分钟一次性有效），复制到新设备的「导入配对链接」即可快速接入，再输入 Vault 密码解锁。
   - **注册新库**：若服务端已关闭公网注册（默认关闭），填写服务端配置的 **注册邀请码** 后再点击「注册」。
4. 建议开启 **记住解锁密钥**：优先写入 Obsidian 原生 `SecretStorage`（桌面端与手机端通用），旧桌面版本自动回退 Electron `safeStorage`，避免每次启动重复输密码。

## 二、同步行为与 WebSocket 实时推送

插件支持多种同步触发方式：

- **WebSocket 实时同步（v0.2.0 默认开启）**：连接服务端 `/api/v1/sync/ws`（首帧 JSON 鉴权，不把 Token 写入 URL），其他设备或 Hermes 推送改动后通常 **1 秒内**自动唤醒拉取；断网自动指数退避重连。
- **手动同步**：点击 Obsidian 右下角状态栏同步图标，或执行命令面板 `立即同步`。
- **定时同步**：按设置的间隔兜底轮询。
- **文件变化后自动同步**：本地文件创建、修改、删除或重命名后延迟触发同步；通过 SHA-256 `contentHash` 对比避免 `mtime` 抖动导致的无效重传。
- **原子重命名**：本地改名会携带 `old_path_hash` 发送 `rename` 操作，保留远端历史版本。
- **日志断层保护**：设备长期离线触发 `log_gap` 时，自动切换 `/api/v1/sync/snapshot` 全量加密快照安全追平。
- **多端点故障转移**：主服务器出现网络超时或 5xx 时，自动切换到「备用服务器地址」。

设置页「状态」标签会展示：

- 当前状态（空闲、同步中、成功、失败、已锁定）与令牌有效期/Refresh Token 自动续签状态。
- 已跟踪文件数量、本次上传/下载/自动合并/冲突统计。
- 最近 20 条同步历史与最近错误信息。

## 三、版本历史与恢复

服务端会在每次接受文件创建、更新、删除、重命名、恢复时保存加密版本快照（>64KB 加密载荷自动走磁盘 SHA-256 去重 Blob 存储，大幅降低数据库体积）。

操作步骤：

1. 在 Obsidian 中打开要查看历史的文件。
2. 回到插件设置页，点击「加载版本」。
3. 选择目标历史版本点击「恢复」，服务端会将其设为当前版本并自动同步回本地。

## 四、Markdown 三方自动合并与可视 Diff 冲突处理

- **三方自动合并（v0.2.0 默认开启）**：插件会在本地缓存最近同步基线（`.obsidian/zero-knowledge-sync-bases.json`）。当两台设备同时编辑同一篇 Markdown 的不同段落时，插件自动完成行级三方合并并提示合并数量。
- **可视化 Diff 冲突弹窗**：当同一行发生实质冲突时，插件会保存远端冲突副本并在设置页「冲突副本」列出，支持：
  - **对比差异（Diff）**：直观对比本地与远端行级差异，一键选择「保留本地」或「采用远端」。
  - **打开 / 使用此版本**：直接查看或恢复冲突副本。

## 五、设备管理与凭证续签

- 设置页「设备」标签可刷新并查看当前 Vault 下的活跃设备，支持远程撤销非当前设备。
- 每个安装实例会生成稳定的 `clientInstanceId`（并在检测到整个 Vault 被直接复制到不同平台时自动重置设备身份，防止多端串号）。
- Access Token 默认 24 小时有效期，插件会在到期前 10 分钟自动使用 Refresh Token 无感轮换续签；如遇未持 Refresh Token 的旧凭证过期，设置页与弹窗会明确提示重新登录。

## 六、选择性同步与系统保护文件

设置页「文件」标签可按类型分别开关：

- Markdown 笔记、JSON 数据、图片、文档、音频、视频、压缩包、其他文件、`.obsidian` 配置与插件目录。
- 设备本地私密文件（`.obsidian/plugins/obsidian-zero-knowledge-sync/data.json`、`.obsidian/zero-knowledge-sync-state.json`、`.obsidian/zero-knowledge-sync-bases.json`）永远强制排除，不会跨设备覆盖。

## 七、附件同步与自动整理

开启「管理附件」后，非 Markdown 附件会按规则移入统一目录，并自动改写笔记中的引用（支持 `![[photo.png]]`、`[[doc.pdf]]`、`![photo](photo.png)`、`[doc](doc.pdf)`）：

| 设置项 | 说明 | 示例 |
|---|---|---|
| 管理附件 | 是否自动移动附件并改写链接 | 开启 / 关闭 |
| 附件目录 | 附件基础目录 | `Attachments` |
| 附件整理方式 | 单一目录 / 按类型 / 按日期 / 按类型和日期 | `Attachments/images/2026-06-24/photo.png` |
| 附件日期格式 | 按日期分组的格式 | `YYYY-MM-DD` / `YYYY/MM/DD` |
| 附件类型目录映射 | 扩展名到类型目录的自定义映射 | `images: png, jpg, webp` |

设置页同时提供 **整理已有附件**、**孤立附件扫描** 及二次确认后的 **清理到系统回收站**。

## 八、插件一键更新与语言切换

- **更新**：设置页「更新」标签从配置的 GitHub 仓库/分支检测 `manifest.json`，一键下载替换 `main.js`、`manifest.json`、`styles.css`（桌面端与手机端均适用；安装后重启/重载 Obsidian 生效）。
- **语言**：支持中文与英文实时切换。

## 九、零知识 Hermes 与本地 MCP 对接

为了保持同步服务端 `sync-api` **严格零知识**（不在服务端存放 Vault 主密码），v0.2.0 推荐以下两种 AI 接入方式：

1. **Hermes Agent 零知识插件**（`server/hermes-plugin/obsidian-sync/`）：
   - 在 Hermes 侧配置 `OB_SYNC_VAULT_ID` 与派生密钥 `OB_SYNC_VAULT_KEK`（`sync-api` 无需主密码）。
   - 提供 9 个工具（列表、检索、读取、新建、更新、追加、队列消费），默认禁止 AI 访问 `90-密钥凭证/`、`.obsidian/`、`.obsidian-conflicts/`。
   - 写入经 `/api/v1/sync/push` 提交，所有在线 Obsidian 设备通过 WebSocket 秒级同步。
2. **独立本地 MCP 桥接**（`server/mcp-bridge/obsidian_zk_mcp.py`）：
   - 运行在个人可信电脑上，供 Claude Desktop、Cursor、Cherry Studio 等 MCP 客户端读写同步库，Vault 密码永远不离开本机。
