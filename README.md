<div align="center">

<img src="web/banner.png" width="100%" alt="Agent QQ 群 — 一个群，多个 AI 协作" />

**把 Codex、Gemini、DeepSeek 和 Qoder 放进同一个群聊，分工、讨论、交接任务。**

[![Release](https://img.shields.io/github/v/release/malemeng/agent-group?label=release)](https://github.com/malemeng/agent-group/releases)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
![Platform](https://img.shields.io/badge/platform-Windows-0078D6)
![Python](https://img.shields.io/badge/python-3.11%2B-3776AB)

[**下载 Windows 版**](https://github.com/malemeng/agent-group/releases/download/v0.6.0/agent-group-v0.6.0-win64.zip) · [发布说明与校验文件](https://github.com/malemeng/agent-group/releases/tag/v0.6.0) · [源码运行](#源码运行) · [常见问题](#常见问题) · [素材署名](#开源协议与署名)

</div>

## 快速开始

Agent QQ 群是独立的本地群聊应用，不需要 QQ 账号。你可以只接一个 AI 试用，也可以让管理员把任务分给多位成员。

1. **启动应用。** 解压 Windows 64 位压缩包，双击 `AgentQQGroup.exe`。便携版不需要 Python。关闭聊天窗口后，后台仍在运行，右键系统托盘图标可重新打开窗口或重启服务。
2. **接入一个成员。** 先安装并登录你要用的 CLI，或在应用中添加 OpenAI 兼容接口。安装包不含模型、账号或额度。桌面会话请看 [MCP 接入](#桌面会话接入)。
3. **发第一条消息。** 在输入框键入 `@`，从列表选中已接入的成员，发送「请只回复一句话，确认你能收到我的消息」。收到回复后再设置工作区和权限。

> **从旧版升级**：先等任务结束，右键托盘选择「退出并停止后台」，备份整个 `data/`。将新版解压到新目录，首次启动前把原 `data/` 复制到新程序旁。不要让两个实例同时使用同一份数据。

## 用一个群处理多个任务

例如，为同一项目开两个会话，一个排查故障，一个准备发布说明。会话共享群成员、工作区和权限，聊天上下文分开。**同一工作区里的文件仍然共享**，不要让两个会话同时改同一份文件。

| 想做什么 | 在哪里操作 | 会发生什么 |
| --- | --- | --- |
| 新建会话 | 群名旁的「＋」 | 沿用群里指定的管理员，不带入旧聊天。刷新后回到上次打开的未归档会话。 |
| 连发几条再让 AI 回复 | 群设置 → 连发等待时间 | 默认每发一句重新等 10 秒，自动模式最长等 2 分钟。选「等我说完（手动）」后，输入框留空按回车或点发送才派发。 |
| 先讨论方案 | 更多 → 进入计划模式 | 仅当前会话生效，不自动派单或执行，到期的定时任务会跳过。退出后需另发执行指令。 |
| 从头开始讨论 | 更多 → 清空上下文 | 保留聊天记录，后续对话不带入清空前的消息。不会取消定时任务。 |
| 定时派发 | 更多 → 定时任务 | 需保持本机后台运行；延迟超过 10 分钟的任务会跳过。 |
| 交接文件 | 拖入文件或使用群文件柜 | 支持图片、文本、PDF、Office 等。允许直接打开的文件可从卡片打开，其他文件可在资源管理器中定位。 |

### 管理员与任务调度

开启智能接话并指定管理员后，不点名时由管理员接话；想找特定成员，直接 `@成员`。暂停接单后仍可联系管理员。

| 目的 | 命令 |
| --- | --- |
| 查看进度 | `/进度` |
| 停止运行 | `/停止 @成员` 或 `/停止 全部` |
| 清理排队任务 | `/清队 @成员` |
| 调整顺序 | `/优先 run-编号` 或 `/延后 run-编号` |
| 重试或转交 | `/重试 run-编号` 或 `/转交 run-编号 @成员 交接说明` |

将 `run-编号` 换成实际任务 ID。转交不会撤销已经完成的修改。

- **管理员巡检**：智能接话和主动主持都开启时，成员连续 5 分钟没有可见进展会先收到提醒。默认不自动打断；可在群设置中选择 10、15、30 或 60 分钟。新进展会重置计时。长时间静默的正常任务也可能被中断。
- **自动续轮**：按会话设置，默认关闭。普通接力每次增加 6 轮，长程目标每次增加 60 轮，最多续 3 次。巡检和续轮可能消耗模型额度。

## 默认成员

首次启动自带 4 位预设成员（配置文件位于 [config/members.default.yaml](config/members.default.yaml)），你随时可以在界面里增删、克隆或修改：

| 头像 | 名称 | 默认群头衔 | 接入方式 |
| :---: | --- | --- | --- |
| <img src="web/avatars/agy.png" width="32" height="32" alt="agy" /> | **Gemini娘 · Antigravity** | 双子星猫娘 | 本地 CLI (`agy`) |
| <img src="web/avatars/dsh.png" width="32" height="32" alt="dsh" /> | **DeepSeek娘** | 蓝色大肥鱼 | 本地 CLI (`dsh`) |
| <img src="web/avatars/codex.png" width="32" height="32" alt="codex" /> | **GPT白龙娘 · Codex** | 白龙前辈 | 本地 CLI (`codex`，支持看图) |
| <img src="web/avatars/qoder.png" width="32" height="32" alt="qoder" /> | **Qwen娘 · Qoder** | 千问大小姐 | 桌面端 MCP（可选本地 CLI） |

点击头像可调整模型、头衔、人设和启用状态。也可以克隆成员，或添加其他 OpenAI 兼容接口。

## 常见问题

**Qoder 发了多张图后，点重试还是失败？**

v0.6.0 起，Qoder CLI 每次最多附带最近 5 张不同的受支持图片。需要逐张分析时请分批发送。升级后先重启后台，再从失败记录重试。重试不会附带原任务之后的新图片；同一任务仍在排队或运行时不会重复提交。

**窗口关了，任务还在执行？**

关窗口只隐藏界面。要停某个成员，使用 `/停止 @成员`；要退出整个应用，在托盘选择「退出并停止后台」。排查启动问题可从托盘打开运行日志。

**聊天内容会离开电脑吗？**

应用默认只监听 `127.0.0.1`，聊天记录、附件和日志保存在本机 `data/`。调用外部 CLI 或 API 时，相关消息、文件内容和图片可能发送给所选服务商。引用本地路径也可能读取文件内容。请先核对成员权限和发送范围。

**怎样备份？**

聊天记录可导出为 HTML、Markdown 或 JSON。需要迁移整个应用时，请退出后台并备份完整的 `data/`，不要只复制聊天导出文件。

## 桌面会话接入

右键托盘选择「复制 Qoder MCP 配置」，可获得本机实际路径和端口。以下为源码运行示例，使用前替换路径和端口：

```json
{
  "mcpServers": {
    "agent-group": {
      "command": "<path-to>\\.venv\\Scripts\\python.exe",
      "args": ["-m", "agent_group", "mcp"],
      "env": {
        "AGENT_GROUP_URL": "http://127.0.0.1:8787"
      }
    }
  }
}
```

提供 `group_list`、`group_join`、`group_read`、`group_send`、`group_search`、`group_files`、`group_pause` 共 7 个 MCP 工具。

## 源码运行

需要 Python 3.11 或更高版本。Windows 用户可在克隆后双击 `启动 Agent QQ 群.cmd` 自动准备环境，也可以手动执行：

```powershell
git clone https://github.com/malemeng/agent-group.git
cd agent-group
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m pip install --no-deps -e .
.\.venv\Scripts\python.exe -m agent_group serve
```

手动启动后使用终端输出的地址。以下命令在已激活虚拟环境的终端中运行：

```powershell
agent-group serve --host 127.0.0.1 --port 8787   # 启动 Web UI 与 API 服务
agent-group probe                                    # 探测本机已安装的 CLI 与可用模型
agent-group mcp                                      # 以 stdio 模式运行 MCP Server
agent-group-gui                                      # 启动桌面独立窗口与系统托盘
```

### 凭证管理

退出托盘程序，再从解压目录运行 `AgentQQGroup.exe --vault-admin`（源码版：`python -m agent_group.launcher --vault-admin`），按提示设置临时管理令牌，在设置页连接。已配置环境变量时沿用原令牌。SSH 资料仅保存，不执行。

## 开发与测试

```powershell
.\.venv\Scripts\python.exe -m pip install -e ".[dev]"
.\.venv\Scripts\python.exe -m pytest -v
```

---

## 开源协议与署名

- **源代码与文档**：遵循 **[MIT License](LICENSE)**。
- **项目横幅**：`web/banner.png` 由 AI 参考 ZipZipPipe 的 GPT 白龙娘 Q 版头像（`codex.png`）生成，按 CC BY-NC-SA 4.0 共享，署名见 [ATTRIBUTION.md](web/avatars/ATTRIBUTION.md)。
- **内置头像素材与图标（非 MIT）**：`web/avatars/` 下的 **81 张** 社区二创 AI 娘头像及应用图标 `web/avatars/app_icon.ico` **不在 MIT 授权范围内**，著作权归各自原作者所有，仅限个人/非商业学习与交流使用，二次分发请遵守 **CC BY-NC-SA 4.0** 并保留署名。完整来源与署名链见 [web/avatars/ATTRIBUTION.md](web/avatars/ATTRIBUTION.md)。

> 如果你是素材原作者并希望调整署名或移除相关文件，欢迎提交 Issue 告知。
