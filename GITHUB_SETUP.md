# GitHub 版本使用说明

仓库不会提交 API Key、聊天记录、记忆、数据库、知识库原文件、下载内容、私人 Prompt、安装程序或本机 wheel。

## 新设备部署

1. 安装 64 位 Python 3.9-3.12 和 Windows 微信客户端。
2. 克隆仓库并双击 `Run.bat`。
3. 在控制面板填写模型 API、监听聊天与 Prompt。
4. 为本地通知接口设置随机 Token。
5. 保存配置并启动 Bot。

`Run.bat` 会安装缺少的 Python 依赖，但不会自动拉取项目更新。

## 安全提醒

推荐通过环境变量设置 `OPENAI_API_KEY` 和 `WECHATBOT_NOTIFICATION_TOKEN`。推送前运行密钥扫描，并确认 `git status` 中没有运行数据或私人文件。
