# CODEX.md

本文件是 WeChatbot Lite 的开发交接说明。开始修改前依次阅读 `readme.md`、`config.py`、`bot.py`、`config_editor.py`。

## 产品定位

WeChatbot Lite 是 Windows 本机个人微信助手，强调轻量、通用、可扩展和本地可控。

保留能力：

- 私聊与群聊监听、发送和管理员指令；
- Prompt、上下文、核心记忆、提醒和主动消息；
- 图片识别、联网搜索、本地知识库与 OCR；
- 隐藏 JM 搜索、排行、推荐和下载；
- 供行情、策略与其他本机程序调用的持久通知接口。

## 当前架构

- `bot.py`：消息调度、模型调用、管理员命令、JM、提醒和通知发送线程。
- `wechat_control/`：仓库自带的 Windows UI Automation 控制层。
- `config_editor.py`：Flask 控制面板、知识库管理和 localhost 通知 API。
- `knowledge_base.py`：SQLite 倒排索引、混合检索、Tag 范围与文件解析。
- `notification_gateway.py`：通知去重、计划发送、认领、重试和状态持久化。
- `jm_download_service.py`：延迟导入的 JM 服务封装。
- `templates/config_editor.html`：Lite 控制面板。

## 重要约束

1. 不重新引入任何第三方微信控制包、设备授权接口或远程控制服务。
2. 微信控制必须经 `wechat_control.NativeWeChat` 完成。
3. 项目更新检查保持禁用；依赖缺失时允许 `pip` 联网安装。
4. API Key、聊天记录、数据库、知识库文件、下载内容和私人 Prompt 不得提交。
5. JM 保持隐藏能力，不加入微信 `/help`。
6. 本地通知写接口仅允许回环地址并要求 Token。
7. 每次改动都要保持 Python 3.9-3.12 语法兼容。

## 本地通知协议

`POST /api/notifications`

必填字段：`target`、`message`。

可选字段：`id`、`send_at`、`max_attempts`、`metadata`。调用方应提供稳定的 `id` 以获得幂等保证。Bot 线程通过现有发送锁串行发送，不绕过微信发送控制层。

其他端点：

- `GET /api/notifications/health`
- `GET /api/notifications`
- `GET /api/notifications/<id>`
- `DELETE /api/notifications/<id>`

## 配置要点

- `LISTEN_LIST`：监听聊天及 Prompt。
- `LISTEN_ENABLED_USERS`：运行时启停监听。
- `BOT_ADMIN_NICKNAMES`：管理员私聊账号。
- `ENABLE_KNOWLEDGE_BASE`：知识库总开关。
- `ENABLE_KNOWLEDGE_SCOPE_WALL`：Tag 范围墙。
- `ENABLE_JM_DOWNLOAD`：隐藏 JM 功能总开关。
- `ENABLE_LOCAL_NOTIFICATION_GATEWAY`：本地通知接口总开关。
- `LOCAL_NOTIFICATION_TOKEN`：通知 API Token，也可由环境变量覆盖。

## 验证流程

```powershell
python -m py_compile bot.py config.py config_editor.py knowledge_base.py jm_download_service.py notification_gateway.py
python -m unittest discover -s tests -v
git diff --check
```

微信桌面端验收使用 `TestNativeWechat.bat`。自动化测试通过不能替代真实客户端收发测试。

## Git 与部署

- 远端：`https://github.com/Tony-Su1/WeChatbot_withjm.git`
- 当前仓库名暂不修改，产品名称统一为 WeChatbot Lite。
- 发布前执行定向内容、旧控制库名称和密钥扫描。
- `E:\AI\wxbotlite` 应从推送后的远端干净克隆，不复制本机运行数据。

## 当前版本

Lite 首版使用仓库自有控制层，已移除旧控制库适配路径，新增持久本地通知网关，并清理旧版本遗留的定向默认内容。
