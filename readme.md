# WeChatbot Lite

WeChatbot Lite 是一个运行在 Windows 本机的个人微信 AI 助手。它使用仓库自带的微信控制层，提供消息监听、模型回复、知识库、提醒、图片识别、联网搜索、隐藏 JM 工具和本地通知接口。

项目基于 [KouriChat/KouriChat](https://github.com/KouriChat/KouriChat) 二次开发，当前 GitHub 仓库仍为 [Tony-Su1/WeChatbot_withjm](https://github.com/Tony-Su1/WeChatbot_withjm)。

## 主要能力

- 仓库自带的 Windows 微信控制层，不需要额外的微信自动化私有包或设备授权服务。
- 私聊与群聊监听，支持群聊开头关键词、@ 提及和按聊天启停监听。
- OpenAI 与兼容 Chat Completions 接口，支持独立的聊天、辅助、图片和联网模型配置。
- Prompt、短期上下文、核心记忆和主动消息。
- PDF、DOCX、XLSX、TXT、Markdown 本地知识库，支持 Tag 权限范围和可选 OCR。
- 定时提醒与持久化本地通知队列。
- 隐藏的 JM 搜索、排行、推荐和下载能力。
- 本地 Web 控制面板，默认地址 `http://127.0.0.1:5000/`。

## 运行要求

- Windows 10 或 Windows 11
- 64 位 Python 3.9-3.12
- 已登录的 Windows 微信客户端
- 至少一个自行配置的模型 API Key

当前控制层主要针对微信 4.x 桌面端验证。界面更新可能改变 UI Automation 结构，升级微信后建议先运行 `TestNativeWechat.bat`。

## 快速开始

1. 下载或克隆仓库。
2. 打开并登录微信，保持微信主窗口可用。
3. 双击 `Run.bat`。
4. 浏览器打开控制面板后，填写模型 API、Prompt 和监听对象。
5. 保存配置并点击“启动 Bot”。

`Run.bat` 只在依赖缺失时从 Python 包索引安装依赖。项目自动更新已禁用，启动时不会连接原项目的更新节点。

也可以手动安装：

```powershell
python -m pip install -r requirements.txt
python -m pip install -r requirements-optional.txt
python config_editor.py
```

`requirements-optional.txt` 包含 OCR 与 JM 依赖；安装失败不会阻止控制面板和基础聊天功能启动。

## 配置与隐私

建议使用环境变量保存密钥：

```powershell
setx OPENAI_API_KEY "your-api-key"
setx WECHATBOT_NOTIFICATION_TOKEN "your-random-local-token"
```

也可以在控制面板中填写。真实密钥、聊天记录、Prompt、记忆、知识库原文件、数据库和下载内容均已排除在 Git 跟踪之外。

首次使用需要在“用户与权限”中添加准确的微信聊天名称，并为它选择一个 Prompt。可从 `prompts/example.md` 开始修改。

## 本地通知接口

本机的行情、监控或策略程序可调用：

```text
POST http://127.0.0.1:5000/api/notifications
Authorization: Bearer <token>
Content-Type: application/json
```

请求示例：

```json
{
  "id": "btc-alert-20260728-001",
  "target": "文件传输助手",
  "message": "BTC 监控条件已触发",
  "send_at": "2026-07-28T22:30:00+08:00",
  "metadata": {"source": "btc-monitor"}
}
```

- `target` 和 `message` 必填。
- `id` 可选；重复提交相同 `id` 不会重复发送。
- `send_at` 可选；缺省时立即进入发送队列。
- 队列存储在 SQLite 中，Bot 暂停或重启后仍会保留。
- 写接口只接受本机回环地址并要求 Token。

仓库还提供命令行示例：

```powershell
python examples/send_notification.py --target "文件传输助手" --message "策略信号已触发"
```

## 网络访问边界

程序不会自动检查项目版本。运行期间只会在相应功能启用或被调用时访问：

- 你在控制面板配置的模型 API；
- 你配置的联网搜索 API；
- JM 功能使用的数据源；
- 新设备缺少依赖时由 `pip` 访问的 Python 包索引。

微信控制、知识库检索、记忆、提醒和通知队列均在本机完成。

## 目录结构

```text
bot.py                     主运行时
config.py                  默认配置
config_editor.py           本地控制面板与通知 REST API
wechat_control/            仓库自带微信控制层
knowledge_base.py          本地知识库索引与检索
notification_gateway.py    SQLite 通知队列
jm_download_service.py     隐藏 JM 功能封装
templates/                 控制面板页面
scripts/                   控制层诊断脚本
tests/                     自动化测试
```

## 验证

```powershell
python -m unittest discover -s tests -v
python -m py_compile bot.py config.py config_editor.py knowledge_base.py notification_gateway.py
```

真实微信控制验收：

```powershell
TestNativeWechat.bat
```

## 法律说明

本项目仅用于个人学习、研究、测试和本地自用。原项目许可与署名以 KouriChat/KouriChat 为准，详情见 `LICENSE` 和 `LICENSE_COMPLIANCE.md`。
