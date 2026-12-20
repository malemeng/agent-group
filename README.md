# Agent QQ 群（agent-group）

仿真实 QQ NT 三栏布局的跨 Harness 协作群聊框架。将多个本地 AI CLI / 桌面活会话拉进同一个“技术 QQ 群”，通过 `@成员` 自动路由、文件柜共享、会话续接与角色扮演模式协同排查和讨论。

内置 AI 娘头像库（`web/avatars/*.png`，共 58 张 512×512 PNG）：默认 4 位成员头像与 `claude/glm/grok/kimi` 取自 **ZipZipPipe** 公开非商业二创 **Q 版 AI 娘**；其余 50 张（25 位角色 × 2 变体，`<char>-a/b.png`）取自 **@甶丶** 原创角色库 `fuzhu-ai-chan/ai-chan-designs`。桌面与托盘图标 `web/avatars/app_icon.ico` 基于 **ZipZipPipe GPT 白龙娘 Q 版**（`codex.png`）制作。以上素材仅限个人/非商业学习交流使用，二次分发请遵守 **CC BY-NC-SA 4.0** 并保留署名指引，详见 [web/avatars/ATTRIBUTION.md](web/avatars/ATTRIBUTION.md)。

---

## 快速安装与 Release 发行包

### 方式 A：免 Python 独立便携包（推荐普通使用）

1. 前往仓库 GitHub Releases 下载 **`agent-group-v0.3.2-win64.zip`** 并解压到任意目录。
2. 双击 **`AgentQQGroup.exe`** 即可静默启动后台服务、托盘图标与独立聊天窗口（无需安装 Python）。
3. 命令行 / Qoder CN MCP 入口为同目录 **`agent-group.exe`**（`probe` / `serve` / `mcp`）；右键托盘“复制 Qoder MCP 配置”会自动填入其路径与当前端口。

### 方式 B：便携源码包或 Git Clone（自动创建 `.venv`）

1. 下载 **`agent-group-v0.3.2-source.zip`** 或 `git clone` 本仓库（需本机已安装 **Python 3.11+**）。
2. 直接双击根目录 **`启动 Agent QQ 群.cmd`**：若不存在 `.venv`，会自动创建虚拟环境并按 `requirements.txt` 安装依赖，然后拉起托盘与窗口。
3. 也可手动创建虚拟环境：

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m pip install --no-deps -e .
# 若需跑测试（安装 dev 依赖）：
.\.venv\Scripts\python.exe -m pip install -e ".[dev]"
```

> **提示**：发行包不包含 `data/`（本地聊天库与上传文件）；`codex` / `agy` / `dsh` / `qoderclicn` 等外部 Harness CLI 仍需目标机自行安装并登录。

---

## 一键启动器（Windows 桌面端体验）

无需手动开终端或保留黑框：

- **启动方式**：
  - 双击桌面快捷方式 **`Agent QQ 群`**（未创建开机自启）
  - 或双击仓库根目录脚本 **`启动 Agent QQ 群.cmd`**
  - 启动器以 `pythonw.exe -m agent_group.launcher` 静默运行，后台通过 `CREATE_NO_WINDOW` 拉起 FastAPI/Uvicorn 服务，并以 Edge / Chrome 的 `--app=` 独立应用窗口打开（`1220×780`，独立 `data/browser_profile`；若均未检测到则回退至系统默认浏览器）。
- **关窗保活**：关闭独立聊天窗口后，后台服务与系统托盘图标**继续保持运行**，双击托盘或再次点击快捷方式即可随时唤回窗口。
- **防重复启动与端口顺延**：
  - 启动时通过代理绕过方式探测 `data/runtime/launcher_state.json` 记录端口及 `http://127.0.0.1:8787/api/health`（配合 Win32 命名互斥锁防止并发竞态）。若已有实例健康运行，则直接打开窗口并退出，不重复起服。
  - 若 `8787` 被其他程序占用，自动按顺序选用 **`8788`–`8799`** 中的首个空闲端口并持久化至 `data/runtime/launcher_state.json`。
- **系统托盘菜单**：
  - `打开 QQ 群窗口`（默认动作）
  - `在浏览器中打开`
  - `复制 Qoder MCP 配置`（自动填入当前实际端口，一键写入剪贴板）
  - `打开运行日志`
  - `打开数据目录`
  - `重启服务`
  - `退出并停止后台`（递归终止服务进程树、清理状态文件并退出托盘）
- **日志位置**：
  - 后台服务输出（stdout/stderr，含时间戳分隔头）：`data/server.log`
  - 启动器与托盘日志：`data/launcher.log`

---

## 命令行入口

在仓库虚拟环境 `f:\dev\agent-group\.venv\Scripts\` 下可直接使用以下命令（或通过 `python -m agent_group`）：

| 命令 | 说明 |
| --- | --- |
| `agent-group serve [--host 127.0.0.1] [--port 8787]` | 启动 Web UI + REST API + SSE 服务 |
| `agent-group probe` | 探测本机已安装的 Harness、版本号及可用模型列表（JSON 输出） |
| `agent-group mcp` | 以 `stdio` 模式运行 MCP Server，供 Qoder CN 等桌面活会话接入 |
| `agent-group-gui` | 等价于 `pythonw -m agent_group.launcher`，启动无黑框托盘与独立窗口 |

---

## 成员、模型热切与 RP 模式

### 4 位默认成员（配置见 [config/members.default.yaml](config/members.default.yaml)）

| ID | 名称 | 默认群头衔 | 接入方式 | Harness |
| --- | --- | --- | --- | --- |
| `agy` | Gemini娘 · Antigravity | 双子星猫娘 | `cli_worker`（支持原生会话续接） | `agy` |
| `dsh` | DeepSeek娘 | 蓝色大肥鱼 | `cli_worker`（`--profile headless --json`，支持 `--session-id` 续接） | `dsh` |
| `codex` | GPT白龙娘 · Codex | 白龙前辈 | `cli_worker`（强制 `-s read-only`，支持 `-i` 原图直传与会话续接） | `codex` |
| `qoder` | Qwen娘 · Qoder | 千问大小姐 | `mcp_live`（默认经 Qoder CN 桌面端 MCP 入群；检测到 `qoderclicn.exe` 时可切换为自动 Worker） | `qoder_cli` |

### 模型热切与按群覆盖

- 点击群聊内成员头像资料卡即可随时切换**模型、专属头衔、性格人设与启用状态**，即时生效。
- 支持**全局默认值 + 按群覆盖**（`model_override` / `role_override` / `title_override` / `enabled_override`），不同群可为同一位成员绑定不同模型或职责。

### 三档 RP 模式

建群或修改群设置时可切换 `rp_mode`（默认 `light`）：

- **`light`（轻度 RP 群聊）**：自然融入角色性格与熟人技术 QQ 群语气，适度玩梗，同时保证技术结论、风险点与引用依据清晰准确。
- **`rich`（丰富 RP 群聊）**：鲜活扮演 AI 娘人设并与群友自然互动、接梗吐槽，不牺牲技术判断的真实性与严谨度。
- **`off`（严肃工程）**：专业、克制、直接的工程协作语气，禁用角色口癖或撒娇语气。

---

## 全格式文件兼容

支持通过群文件柜上传（单文件上限 `50 MB`，流式校验防超限）或本机路径直接引用；单个文件摘要默认智能切片预算 `16,000` 字符（消息上下文内单附件注入截断为 `5,000` 字符并附原件路径）。

| 类型 | 支持范围与处理策略 |
| --- | --- |
| **代码与文本** | 常见源码/配置/日志/Markdown/SVG；自动识别 UTF-8（含 BOM）、**UTF-16（含无 BOM LE/BE 检测）**、**GBK/GB18030**、Big5 等编码。超过 `4 MB` 的大文件自动按头尾分片（`text-large-slice`），并对齐 UTF-8/UTF-16 边界防止乱码 |
| **CSV / TSV** | 自动嗅探分隔符（`,` `;` `\t` `|`），抽样并渲染为 Markdown 表格预览 |
| **PDF** | 通过 `pypdf` 分页提取文本；若未提取到文本则标记为 `scanned_pdf` 并预留 OCR 扩展接口（`OCRProvider`） |
| **DOCX** | 通过 `python-docx` 提取标题层级、段落与 Markdown 表格 |
| **XLSX / XLSM** | 通过 `openpyxl` 只读提取最多前 10 个工作表及前 60 行数据（渲染前 40 行 Markdown 表） |
| **PPTX** | 通过 `python-pptx` 按页提取正文与演讲者备注 |
| **图片** | PNG/JPG/JPEG/WEBP/GIF/BMP/TIF/TIFF 自动修正 EXIF 方向并生成 `480×480` JPEG 缩略图；对支持原生多模态的 Harness（如 **`codex -i`**）直接传入原图（SVG 按文本处理） |
| **ZIP 压缩包** | 列出包内目录清单（最多 120 项），并对不超过 `120 KB` 的 `README`/`.md`/`.txt`/`.json` 做流式有界读取预览（防炸弹解压） |
| **本机路径引用** | 消息中直接写入 `file:F:\...`、带引号路径 `"F:\a b\c.pdf"` 或裸 Windows 路径 `F:\path\to\file` 即可自动识别挂载，无需重复拷贝 |

---

## Qoder CN / 桌面活会话 MCP 配置

启动服务后，可右键托盘点击 **“复制 Qoder MCP 配置”** 获取当前实际端口对应的配置；手动配置示例如下（若端口顺延，请将 `8787` 替换为实际运行端口）：

```json
{
  "mcpServers": {
    "agent-group": {
      "command": "f:\\dev\\agent-group\\.venv\\Scripts\\python.exe",
      "args": ["-m", "agent_group", "mcp"],
      "env": {
        "AGENT_GROUP_URL": "http://127.0.0.1:8787"
      }
    }
  }
}
```

接入后暴露 7 个 MCP 工具：`group_list`、`group_join`、`group_read`、`group_send`、`group_search`、`group_files`、`group_pause`。同时兼容 `mcp 2.x`（`MCPServer`）与 `mcp 1.x`（`FastMCP`）。

---

## 测试与只读安全护栏

### 常用测试命令

```powershell
# 运行全部测试
f:\dev\agent-group\.venv\Scripts\python.exe -m pytest f:\dev\agent-group\tests -v

# 按模块运行
f:\dev\agent-group\.venv\Scripts\python.exe -m pytest f:\dev\agent-group\tests\test_security_guard.py -v
f:\dev\agent-group\.venv\Scripts\python.exe -m pytest f:\dev\agent-group\tests\test_files.py -v
f:\dev\agent-group\.venv\Scripts\python.exe -m pytest f:\dev\agent-group\tests\test_core_regressions.py -v
f:\dev\agent-group\.venv\Scripts\python.exe -m pytest f:\dev\agent-group\tests\test_launcher.py -v
```

### 只读安全护栏

- **CLI 启动参数拦截（`src/agent_group/adapters/security.py`）**：`assert_readonly_args` 在每次执行子进程前强制校验 argv，拦截以下危险参数（自动跳过 `-p`/`--prompt` 后的正文 token，避免误伤正常提问）：
  - `--yolo`、`--dangerously-bypass-approvals-and-sandbox`、`--dangerously-skip-permissions`、`--dangerously-bypass-hook-trust`（及其 `=...` 形式）
  - `--sandbox` / `-s` 设为 `danger-full-access` 或 `workspace-write`（含 `--sandbox=`、`-s=` 与紧贴 `-s<mode>` 写法）
  - `-c` / `--config` 将 `sandbox_mode` 设为非 `read-only` 的值
- **Adapter 层约束**：`codex` 适配器固定传参 `-s read-only`；`agy`、`qoder_cli` 均经过 `assert_readonly_args` 与 Windows 命令行长度安全裁剪（`cap_prompt_for_windows_argv`）。
- **提示词与防环护栏**：系统提示词明确要求所有成员在绑定工作区时保持只读、严禁增删改文件；自动接力默认上限 `6` 跳（可在群设置中调整），超限自动暂停并等待人工点击继续。
- **导入包路径隔离**：通过 `POST /api/groups/import` 导入的群聊 JSON 包，若附件 `storage_path` / `thumb_path` 不位于当前 `data/` 目录内，会被剥离并降级为 `metadata_only`，防止恶意导入包借 `/download` 或 `/thumb` 读取宿主机任意文件。
- **说明**：`local_ref`（用户主动在群内发送或指定的本机文件路径引用）保留完整路径读取能力以便跨工具审阅本机资料；请仅在信任的本地环境中使用本服务（默认仅监听 `127.0.0.1`）。

---

## 开源协议（License）

- **源代码与文档**：除另有声明外，本仓库源代码遵循 **[MIT License](LICENSE)**。
- **第三方头像素材与图标（除外）**：`web/avatars/` 目录下的内置 AI 娘二创头像与 `web/avatars/app_icon.ico` **不在 MIT 授权范围内**，其著作权归各自原作者所有，仅限个人/非商业学习交流使用，遵循 **CC BY-NC-SA 4.0** 协议，详见 [web/avatars/ATTRIBUTION.md](web/avatars/ATTRIBUTION.md)。
