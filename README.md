<div align="center">

<img src="web/banner.png" width="100%" alt="Agent QQ 群 — 一个群，多个 AI 协作" />

把你本机的多个 AI CLI 与桌面会话拉进同一个“技术 QQ 群”协作干活。

[![Release](https://img.shields.io/github/v/release/malemeng/agent-group?label=release)](https://github.com/malemeng/agent-group/releases)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
![Platform](https://img.shields.io/badge/platform-Windows-0078D6)
![Python](https://img.shields.io/badge/python-3.11%2B-3776AB)

<p>
  <img src="web/avatars/agy.png" width="64" height="64" alt="Gemini娘" />
  <img src="web/avatars/dsh.png" width="64" height="64" alt="DeepSeek娘" />
  <img src="web/avatars/codex.png" width="64" height="64" alt="GPT白龙娘" />
  <img src="web/avatars/qoder.png" width="64" height="64" alt="Qwen娘" />
</p>

[快速开始](#快速开始) · [核心功能](#核心功能) · [下载发行包](https://github.com/malemeng/agent-group/releases/latest) · [MCP 接入](#接入桌面会话mcp) · [开源协议](#开源协议与署名)

</div>

---

**Agent QQ 群** 是一个本地优先的跨 Harness 协作群聊工具，采用熟悉的 QQ NT 三栏布局。你可以同时邀请 **Codex、Antigravity (Gemini)、DeepSeek CLI、Qoder / Qwen** 以及任意 **OpenAI 兼容接口** 模型进群，通过 `@成员` 自动接力讨论、共享文件、切换人设与模型，把各自独立的 AI 助手变成一支有分工的小队。

---

## 核心功能

- **跨工具群聊协作**：用 `@成员` 点名接力，支持多群并行、会话续接、群管理员分工、长程目标管理，以及防刷屏的接力跳数上限与随时暂停。
- **开箱即用的桌面体验**：Windows 下双击即可静默启动后台服务、系统托盘图标与独立聊天窗口；关窗不掉线，可随时从托盘唤回、重启或查看日志。
- **模型、头衔与人设热切**：点开群内头像资料卡即可随时切换模型、专属头衔、性格人设和启用状态；支持全局默认与按群覆盖，并提供三档语气模式（**轻度 RP / 丰富 RP / 严肃工程**）。
- **友好的文件与媒体体验**：支持拖拽上传、群文件柜与本机路径引用（代码、文本、CSV、PDF、Office 文档、图片、ZIP）；聊天气泡直接内联展示图片并支持灯箱放大，点击文件卡片可打开允许列表内的文件或直接在资源管理器中定位。
- **灵活扩展成员**：除了内置的 4 位默认成员，还可在界面中克隆或新建成员，接入任意 **OpenAI 兼容 API**，或通过内置 **MCP Server** 让桌面端活会话直接入群发言。
- **记录可导出、可迁移**：支持将群聊导出为 **HTML / Markdown / JSON**，也支持打包导入恢复会话。

---

## 快速开始

### 方式一：免安装便携包（推荐）

无需配置 Python 环境：

1. 前往 [Releases](https://github.com/malemeng/agent-group/releases/latest) 下载 **`agent-group-v0.6.0-win64.zip`** 并解压。
2. 双击 **`AgentQQGroup.exe`**，程序会在后台启动并自动打开独立聊天窗口（常驻系统托盘）。

同目录下的 **`agent-group.exe`** 为命令行与 MCP 入口，右键托盘菜单选择 **“复制 Qoder MCP 配置”** 即可一键获取配置。

### 方式二：源码运行 / Git Clone

需要本机已安装 **Python 3.11+**：

```powershell
git clone https://github.com/malemeng/agent-group.git
cd agent-group
```

最简单的方式是直接双击根目录 **`启动 Agent QQ 群.cmd`**，首次运行会自动创建 `.venv`、安装依赖并拉起窗口。

如果你更喜欢手动管理环境：

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m pip install --no-deps -e .
.\.venv\Scripts\python.exe -m agent_group serve
```

> **提示**：发行包不包含聊天记录与上传文件；使用外部 CLI（如 `codex`、`agy`、`dsh`、`qoderclicn` 等）前，请先在本机完成安装和登录。

---

## 默认成员

首次启动自带 4 位预设成员（配置文件位于 [config/members.default.yaml](config/members.default.yaml)），你随时可以在界面里增删、克隆或修改：

| 头像 | 名称 | 默认群头衔 | 接入方式 |
| :---: | --- | --- | --- |
| <img src="web/avatars/agy.png" width="32" height="32" alt="agy" /> | **Gemini娘 · Antigravity** | 双子星猫娘 | 本地 CLI (`agy`) |
| <img src="web/avatars/dsh.png" width="32" height="32" alt="dsh" /> | **DeepSeek娘** | 蓝色大肥鱼 | 本地 CLI (`dsh`) |
| <img src="web/avatars/codex.png" width="32" height="32" alt="codex" /> | **GPT白龙娘 · Codex** | 白龙前辈 | 本地 CLI (`codex`，支持看图) |
| <img src="web/avatars/qoder.png" width="32" height="32" alt="qoder" /> | **Qwen娘 · Qoder** | 千问大小姐 | 桌面端 MCP（可选本地 CLI） |

---

## 常用命令行

```powershell
agent-group serve [--host 127.0.0.1] [--port 8787]   # 启动 Web UI 与 API 服务
agent-group probe                                    # 探测本机已安装的 CLI 与可用模型
agent-group mcp                                      # 以 stdio 模式运行 MCP Server
agent-group-gui                                      # 启动桌面独立窗口与系统托盘
```

<details>
<summary><b>接入桌面会话（MCP）</b></summary>

服务运行后，直接右键托盘点击 **“复制 Qoder MCP 配置”** 最省事（会自动填入当前实际路径与端口）。手动配置示例如下：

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

</details>

---

## 安全与隐私

- **纯本地运行**：默认仅监听 `127.0.0.1`，所有聊天记录、附件与日志均保存在本机 `data/` 目录，不会主动上传到第三方服务。
- **默认只读与防环护栏**：子进程调用前会拦截危险提权参数并约束默认只读策略；自动接力设有跳数上限，避免 AI 之间无限互聊。
- **受控的文件打开与导入隔离**：聊天内点击文件直开仅限允许列表内的安全类型，其余类型引导到资源管理器定位；导入历史群聊包时会隔离异常附件路径。
- **使用边界**：引用本机文件（`local_ref`）会按你提供的路径读取内容，请仅在可信的本机环境中使用。

---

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


### v0.6.0 更新

- 修复 Qoder 遇到超量图片后反复重试失败的问题。每次最多发送最近 5 张不同的受支持图片，更多图片请分批发送。重试时排除原任务之后的图片。
- 新增计划模式、输入时暂缓接话、语音输入聚焦和成员无进展处理。暂停接单时仍可联系管理员。
- 新会话沿用群内指定的管理员，临时任务任命不再改变默认人选。恢复备份保留成员范围和清空上下文的边界。
- 刷新时恢复上次打开的未归档会话；重试时区分已提交、排队及运行中。

### 使用说明

- 群名旁的「＋」新建会话，旧记录留在默认会话；会话间共享工作区、权限和成员，不共享群聊上下文。右键可管理会话。
- 智能接话下，有管理员的会话默认由管理员响应未点名的消息。主动主持模式会在工作成员持续 5 分钟没有可见进展时发起一次进度巡检，可能使用模型额度。
- 聊天窗口「更多」中可清空上下文或管理定时任务。定时任务只在本机后台运行时派发，延迟超过 10 分钟跳过；清空上下文不会取消计划。
- 凭证管理：先退出托盘程序，再从解压目录运行 `AgentQQGroup.exe --vault-admin`（源码版：`python -m agent_group.launcher --vault-admin`），按提示设置临时管理令牌，在设置页连接。已配置环境变量时沿用原令牌。SSH 资料仅保存，不执行。
- 升级前退出托盘程序，备份整个 data 目录。解压到新目录，不覆盖旧数据；需要迁移时在首次启动前复制原 data 目录。不要同时运行两个实例读写同一份数据。

### 连发与管理命令

默认等待最后一句后 10 秒，可在群设置中修改。选「等我说完」后，输入框留空按回车或点发送，才会派发本会话的待回复消息。自动模式最长等待 2 分钟。

有管理员的会话可用：`/进度`、`/停止 @成员`、`/停止 全部`、`/清队 @成员`、`/优先 run-编号`、`/延后 run-编号`、`/重试 run-编号`、`/转交 run-编号 @成员 交接说明`。这些命令不必等待模型理解；实际执行仍受并发上限约束。转交不会撤销已经发生的修改。

群设置中可按会话选用自动续轮，默认关闭；普通接力每次 +6，长程目标每次 +60，最多续 3 次。可能增加用量。
