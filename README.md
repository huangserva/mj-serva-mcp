> **停用说明：这个走 Safari 和系统辅助功能的老办法已经停用，不再继续维护。**
>
> **以前做 Midjourney 自动化，必须抢占你正在用的 Safari 或日常浏览器，还要反复授辅助功能和自动化权限，弹窗或者切窗口经常会把它打断。**
>
> **现在我把整个流程换成了后台跑 ego lite 的新办法。**
>
> 新方案已经放进开源仓库 [huangserva/servasyy_skills](https://github.com/huangserva/servasyy_skills) 的 `illustration-generator` 目录里。
>
> 它会在后台单独开一个任务空间操作你自己的 Midjourney 目录，不会碰你的 Safari 和日常 Chrome，也不需要再配 macOS 辅助功能权限。
>
> **怎么迁过去：**
>
> 1，拉取 [huangserva/servasyy_skills](https://github.com/huangserva/servasyy_skills) 里的 `illustration-generator`。
>
> 2，在 `illustration-generator` 目录下复制 `config.example.json` 为 `config.json`，填上你自己的 ego lite 资料 ID 和 Midjourney 目录链接。
>
> 3，照着里面的 `SKILL.md` 三步装好，就可以直接用新流程出无字底图和全平台封面。如果手头已经有无字底图，不接 Midjourney 也可以直接跑排字和检查。
>
> 本仓库只保留作历史存档，不再新增功能，也不会继续适配 Midjourney 网页改版。

---

# mj-serva-mcp

[English Documentation](./README.en.md)

一个面向 macOS 的本地 stdio [Model Context Protocol (MCP)](https://modelcontextprotocol.io/) 服务，通过 **macOS 辅助功能 (Accessibility API)** 与 **AppleScript** 操作你本机已登录的 Midjourney 网页，让 AI 编程助手（Codex、Claude Code、Antigravity、Gemini CLI 等）在严格护栏下安全地生成和下载图片。

> **风险与合规声明（请务必阅读）**
>
> Midjourney 官方 [社区规则 (Community Guidelines)](https://docs.midjourney.com/hc/en-us/articles/32013696484109-Community-Guidelines) 限制共享账号及未经授权的自动化操作，使用本工具存在触发风控或 **封号风险**。本项目仅作为技术探索与个人本地辅助工具开源，不与 Midjourney 存在任何关联或背书。**使用本工具产生的一切后果及账号风险由使用者自行承担。**

---

## 为什么这样设计

大多数 Midjourney 自动化方案要么导出你的登录 Cookie / Token，要么开启浏览器的远程调试端口（CDP），这会带来明显的凭据泄露面和越权风险。`mj-serva-mcp` 采用相反的思路——**零凭据接触 + 可见界面操作 + 强护栏**：

| 安全维度 | 实现方式 |
| --- | --- |
| **不碰凭据** | 不读取、不导出、不存储任何 Cookie、密码、Session Token 或验证码；不开启远程调试端口 |
| **只操作可见界面** | 通过 macOS Accessibility 树读取和点击已登录浏览器（原生支持 **Safari** / **Safari Technology Preview** 以及默认 Comet、Chrome 等 Chromium 系浏览器）中的可见控件 |
| **单目录强隔离** | 必须绑定**一个**指定的 Midjourney **Private** 目录（UUID + 目录名），页面 URL 偏离立即中止 |
| **实时所有者核验** | 每次敏感操作前打开目录的 `Share` 面板，核验标题 `Share “<目录名>”`、成员列表精确为 `[<owner>, "you", "Owner"]` 且访问权限为 `GENERAL ACCESS Private`，核验后立即关闭弹窗（失败也会关闭） |
| **只用 Relax + Raw + 白名单参数** | 强制拼装 `--ar <aspect> --raw --relax`，仅放行受控白名单参数（`--p`/`--profile`、`--sref`、`--s`/`--stylize`、`--raw`、`--ar`、`--exp`、`--v 9`/`8.2`、`--relax`）并逐项校验取值；一律拦截 `--fast`、`--turbo`、未知 `--` 参数、`{}` 排列、URL、图片附件及控制字符 |
| **默认试填不提交** | `imagine` 默认 `submit=false`：仅试填并校验页面解析出 `Image · <aspect>`、含 `raw` 与 `Relax`（且无 Fast/Turbo）的 `Settings` 以及干净 `Attachments`，随后自动清空提示词 |
| **保护用户草稿** | 若输入框非空，或已有附件/参考图/风格/个性化/Fast/Turbo 设置，立即中止且不写入任何内容 |
| **防重复出图** | 使用进程文件锁（`session.lock`）串行化调用，并用 `request_id` 本地账本记录摘要与状态：同 `request_id` 重试直接幂等返回，存在 `pending` 任务时禁止提交新任务 |
| **安全下载校验** | `download` 仅允许下载本机账本已登记且当前目录可见的任务；校验下载文件属主前缀、PNG 文件头/尾（`IEND`）和最小体积，拒绝符号链接和覆盖不一致文件 |

---

## 前置条件与 macOS 权限

1. **操作系统**：macOS（依赖 `AppKit`、`ApplicationServices` 和 `/usr/bin/osascript`）。
2. **Python & `uv`**：Python 3.11+（推荐 3.13）及 [uv](https://docs.astral.sh/uv/)。
3. **浏览器**：已登录 `https://www.midjourney.com/` 的 **Safari**（含 **Safari Technology Preview**）或 Chromium 系浏览器（默认 **Comet**，也支持 **Google Chrome**、**Brave Browser**、**Microsoft Edge**、**Chromium**、**Vivaldi**、**Arc**）。
   - Midjourney 页面语言必须为 **英文**（控件按英文标签识别，如 `Share`、`Prompt`、`Download image`、`Rerun`、`Close`）。
   - 请在浏览器设置中允许 `https://www.midjourney.com` 自动下载多个文件（否则连续下载 4 张原图时可能被拦截弹窗打断）。
   - **Safari 专属配置要点**：
     - 将 `MJ_BROWSER_APP`（或 `config.json` 的 `browser_app`）设为 `Safari`（自动匹配 `com.apple.Safari`；使用技术预览版可设为 `Safari Technology Preview`）。
     - 允许下载：`Safari → 设置 → 网站 → 下载`，将 `midjourney.com`（或 `www.midjourney.com`）设为 **允许 (Allow)**，避免下载 PNG 时弹出系统确认框中断流程。
     - 保持目标 Private 目录标签页在 Safari 窗口中处于当前打开状态（或授权自动化权限后使用 `status(open_folder=true)` 自动打开标签页；若 Safari 当前无窗口，会自动新建窗口打开）。
   - 在 Midjourney 中新建一个 **Private** 目录，记下它的目录 UUID（URL 中 `/folders/<UUID>` 部分）、目录完整名称，以及你的账号显示名（打开目录右上角 `Share` 弹窗可见）。
4. **macOS 系统权限**（授予实际启动 MCP 服务的宿主应用，例如 Terminal、iTerm2、Warp、Codex、Claude Code、Antigravity 等）：
   - **辅助功能 (Accessibility)**：`系统设置 → 隐私与安全性 → 辅助功能`，勾选你的终端或 IDE/MCP 宿主。
   - **自动化 (Automation)**：`系统设置 → 隐私与安全性 → 自动化`，允许宿主控制目标浏览器（例如允许控制 `Safari` 或你的 Chromium 浏览器；在使用 `status(open_folder=true)` 打开新标签页，或 Safari 需回退读取当前标签页 URL 时需要）。

---

## 安装

```sh
git clone https://github.com/huangserva/mj-serva-mcp.git
cd mj-serva-mcp
uv sync --frozen
```

---

## 配置

服务启动时会强制校验必填配置；**任何必填项缺失或格式非法，都会在启动时明确报错并退出**，不会带着不完整配置运行。

支持两种配置方式（**环境变量优先级高于 `config.json`**）：

### 方式一：环境变量（推荐，适合直接写入各 MCP 客户端配置）

| 环境变量 | `config.json` 键名 | 必填 | 默认值 | 说明 |
| --- | --- | --- | --- | --- |
| `MJ_FOLDER_ID` | `folder_id` | 是 | — | Midjourney Private 目录的 36 位 UUID（取自 `https://www.midjourney.com/folders/<UUID>`） |
| `MJ_FOLDER_NAME` | `folder_name` | 是 | — | 该 Private 目录在 Midjourney 页面上的精确显示名称 |
| `MJ_OWNER` | `owner` | 是 | — | 你的 Midjourney 账号名（需与 `Share` 面板中 `you / Owner` 对应的名字及下载文件前缀完全一致） |
| `MJ_BROWSER_APP` | `browser_app` | 否 | `Comet` | 浏览器应用名，内置支持 `Safari`、`Safari Technology Preview`、`Comet`、`Google Chrome`、`Chrome`、`Brave Browser`、`Microsoft Edge`、`Chromium`、`Vivaldi`、`Arc` |
| `MJ_BROWSER_BUNDLE_ID` | `browser_bundle_id` | 否 | 按应用名自动匹配 | 若使用其他浏览器或自定义构建，可手动指定 macOS Bundle ID（如 `com.apple.Safari`、`com.google.Chrome`） |
| `MJ_OUTPUT_DIR` | `output_dir` | 否 | `./downloads` | 校验通过后保存原图的目标目录（按 `<output_dir>/<job_id>/01.png`..`04.png` 存放） |
| `MJ_STATE_DIR` | `state_dir` | 否 | `./.state` | 本地请求账本（`<request_id>.json`）和进程锁（`session.lock`）存放目录 |
| `MJ_BROWSER_DOWNLOADS_DIR` | `browser_downloads_dir` | 否 | `~/Downloads` | 浏览器默认下载目录（用于抓取刚下载的 PNG 再校验复制到 `MJ_OUTPUT_DIR`） |
| `MJ_CONFIG_FILE` | — | 否 | `./config.json`（若存在） | 指定自定义 JSON 配置文件路径 |

### 方式二：本地 `config.json`

```sh
cp config.example.json config.json
```

编辑 `config.json`（该文件已被 `.gitignore` 忽略，不会被提交）：

```json
{
  "folder_id": "00000000-0000-4000-8000-000000000000",
  "folder_name": "My-Private-Folder",
  "owner": "your_midjourney_username",
  "browser_app": "Safari",
  "browser_bundle_id": "",
  "output_dir": "./downloads",
  "state_dir": "./.state",
  "browser_downloads_dir": "~/Downloads"
}
```

> 若使用 Comet / Chrome 等 Chromium 系浏览器，将 `"browser_app"` 改为 `"Comet"` 或 `"Google Chrome"` 即可（未配置时默认 `"Comet"`）。

---

## 在各 AI 客户端中注册 MCP

以下示例中的 `/path/to/mj-serva-mcp` 请替换为你的本地仓库路径；如果你已配置好 `config.json`，也可以省略 `env` 块中的变量。

### Codex

使用 CLI 注册：

```sh
codex mcp add mj-serva \
  --env MJ_FOLDER_ID=00000000-0000-4000-8000-000000000000 \
  --env MJ_FOLDER_NAME=My-Private-Folder \
  --env MJ_OWNER=your_midjourney_username \
  --env MJ_BROWSER_APP=Comet \
  -- /path/to/mj-serva-mcp/run.sh
```

或在 `~/.codex/config.toml` 中添加：

```toml
[mcp_servers.mj-serva]
command = "/path/to/mj-serva-mcp/run.sh"

[mcp_servers.mj-serva.env]
MJ_FOLDER_ID = "00000000-0000-4000-8000-000000000000"
MJ_FOLDER_NAME = "My-Private-Folder"
MJ_OWNER = "your_midjourney_username"
MJ_BROWSER_APP = "Comet"
```

### Claude Code

使用 CLI 注册：

```sh
claude mcp add mj-serva \
  -e MJ_FOLDER_ID=00000000-0000-4000-8000-000000000000 \
  -e MJ_FOLDER_NAME=My-Private-Folder \
  -e MJ_OWNER=your_midjourney_username \
  -e MJ_BROWSER_APP=Comet \
  -- /path/to/mj-serva-mcp/run.sh
```

或在 `.mcp.json` / `~/.claude.json` 的 `mcpServers` 中添加：

```json
{
  "mcpServers": {
    "mj-serva": {
      "command": "/path/to/mj-serva-mcp/run.sh",
      "env": {
        "MJ_FOLDER_ID": "00000000-0000-4000-8000-000000000000",
        "MJ_FOLDER_NAME": "My-Private-Folder",
        "MJ_OWNER": "your_midjourney_username",
        "MJ_BROWSER_APP": "Comet"
      }
    }
  }
}
```

### Antigravity

在 Antigravity 的 MCP 配置（如 `mcp_config.json`）中添加：

```json
{
  "mcpServers": {
    "mj-serva": {
      "command": "/path/to/mj-serva-mcp/run.sh",
      "env": {
        "MJ_FOLDER_ID": "00000000-0000-4000-8000-000000000000",
        "MJ_FOLDER_NAME": "My-Private-Folder",
        "MJ_OWNER": "your_midjourney_username",
        "MJ_BROWSER_APP": "Comet"
      }
    }
  }
}
```

### Gemini CLI

在 `~/.gemini/settings.json` 的 `mcpServers` 中添加：

```json
{
  "mcpServers": {
    "mj-serva": {
      "command": "/path/to/mj-serva-mcp/run.sh",
      "env": {
        "MJ_FOLDER_ID": "00000000-0000-4000-8000-000000000000",
        "MJ_FOLDER_NAME": "My-Private-Folder",
        "MJ_OWNER": "your_midjourney_username",
        "MJ_BROWSER_APP": "Comet"
      }
    }
  }
}
```

---

## 六个工具说明

推荐调用顺序：`status` → `imagine(submit=false)` 试填校验 → `imagine(submit=true)` 正式提交 → `poll(save=true)` 等待并下载。

### 1. `status`

核验当前页面是否为配置的 Private 目录及唯一所有者，列出当前可见的任务 ID、输入框状态和拦截项。

- 参数：
  - `open_folder` (`bool`，默认 `false`)：设为 `true` 时通过 AppleScript 在目标浏览器前景窗口中新建标签页并打开配置的目录 URL（Safari 若当前无窗口会自动新建窗口）。
- 返回：`owner`、`folder`、`folder_name`、`browser`、`browser_engine`（`safari` 或 `chromium`）、`jobs`、`options`、`prompt_empty`、`input_blockers`。

### 2. `imagine`

校验并在指定 Private 目录提交一次纯文生图（始终强制 `--ar <aspect> --raw --relax`）。

- 参数：
  - `text` (`str`，必填)：提示词（正文 10–2000 字符，禁止包含 `{`、`}`、`://`、换行、制表符、`—`、`–`），末尾仅允许追加下方白名单参数。
  - `request_id` (`str`，必填)：唯一请求编号（正则 `[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}`），用于幂等防重复。重试时沿用原编号，不要换号重发。
  - `aspect` (`str`，默认 `"4:5"`)：允许值为 `"4:5"`、`"3:4"`、`"2:3"`、`"1:1"`、`"3:2"`、`"16:9"`、`"9:16"`、`"21:9"`（若 `text` 末尾显式传入合法 `--ar`，以 `--ar` 为准且不重复拼接）。
  - `submit` (`bool`，默认 `false`)：`false` 仅试填并验证参数识别结果，随后清空输入框；只有明确传 `true` 时才会写入账本并点击发送。

#### 允许的 Midjourney 参数白名单

仅允许在 `text` 末尾（以空格分隔）附带以下参数，并严格校验取值；**其他一切 `--` 参数（尤其是 `--fast`、`--turbo`、`--draft`、`--stealth`、`--repeat`、`--iw`、`--cref`、`--sw`、`--sv` 等）一律拦截**，且最终输出始终强制带 `--raw --relax`：

| 参数 | 允许取值 | 说明 |
| --- | --- | --- |
| `--p <代码>` / `--profile <代码>` | 1–10 个代码（字母/数字/`_`/`-`，最长 64 字符，可选 `::权重`，权重 `0 < w <= 1000`） | 个性化档案或情绪板代码，不支持 URL |
| `--sref <数字或代码>` | 1–10 个数字或代码（同上，可选 `::权重`，权重 `0 < w <= 1000`） | 风格参考码，不支持图片 URL |
| `--s <0-1000>` / `--stylize <0-1000>` | 整数 `0..1000` | 风格化强度 |
| `--raw` | 无取值 | Raw 模式（默认已自动附加，不重复拼接） |
| `--ar <画幅>` | `4:5`、`3:4`、`2:3`、`1:1`、`3:2`、`16:9`、`9:16`、`21:9` | 画幅比例（覆盖默认 `aspect` 参数） |
| `--exp <0-100>` | 整数 `0..100` | Experimental 美学张力 |
| `--v <版本>` | `9` 或 `8.2` | 模型版本 |
| `--relax` | 无取值 | Relax 速度模式（默认已强制附加，禁止任何非 Relax 速度参数） |

试填示例（不提交）：

```sh
uv run python client.py imagine '{"text":"A cinematic obsidian monolith in mist --ar 21:9 --raw --p abc1234::1 def5678::2 --sref 1234567890::2 --s 220 --exp 15 --v 9","request_id":"demo-02","submit":false}'
```

### 3. `poll`

轮询已提交任务的状态，不会重新提交任务。

- 参数：
  - `request_id` (`str`，必填)：提交时使用的 `request_id`。
  - `wait_seconds` (`int`，默认 `0`，范围 `0..40`)：本次轮询最长等待秒数（建议 `20`）。
  - `save` (`bool`，默认 `false`)：任务完成后是否自动下载全部 4 张原图。
- 返回：包含 `status`（`pending` / `complete` / `not_visible` / `closed`）、`job`（绑定后）、以及 `save=true` 完成时的 `images` 路径与 SHA-256 校验值。

### 4. `download`

单独下载某个已在本机账本登记且当前目录可见任务的原图。

- 参数：
  - `job` (`str`，必填)：任务 UUID。
  - `index` (`int`，默认 `0`)：`1..4` 下载单张，`0` 下载全部 4 张。已有合法缓存时不重复下载。

### 5. `restore`

如果下载过程中因权限弹窗或切页中断并停留在单图详情页，使用此工具安全关闭详情页并返回配置的 Private 目录。

- 参数：
  - `request_id` (`str`，必填)：对应的请求编号。
  - `index` (`int`，默认 `1`)：当前停留的图序号（`1..4`）。

### 6. `release_pending`

仅在你**人工核对网页确认任务并未提交**、且本地账本中尚未绑定任何 `job` 时，关闭卡住的 `pending` 本地记录，解除后续提交阻塞。它不会取消或重发任何远端任务。

- 参数：
  - `request_id` (`str`，必填)：待关闭的请求编号。
  - `confirm_not_submitted` (`bool`，默认 `false`)：必须显式设为 `true`。

### 使用内置 CLI 客户端调试

不通过 AI 客户端也可以用随附的 `client.py` 直接走 stdio 测试：

```sh
# 列出可用工具
uv run python client.py

# 只读状态检查
uv run python client.py status

# 试填校验（不提交）
uv run python client.py imagine '{"text":"A quiet lotus garden in morning mist","request_id":"demo-01","aspect":"4:5","submit":false}'
```

---

## 常见报错与处理

| 报错信息 | 原因 | 处理方式 |
| --- | --- | --- |
| `Configuration error: Missing required setting: MJ_FOLDER_ID ...` | 缺少必填环境变量或 `config.json` | 配齐 `MJ_FOLDER_ID`、`MJ_FOLDER_NAME`、`MJ_OWNER` 后重启 MCP |
| `macOS Accessibility permission is unavailable to this MCP host` | 宿主应用未获 macOS 辅助功能权限 | 到 `系统设置 → 隐私与安全性 → 辅助功能` 勾选终端/IDE 后重启宿主 |
| `<Browser> unavailable` / `No window` | 目标浏览器未启动、未打开窗口或启动了多个同 Bundle 实例 | 保持目标浏览器单实例运行并打开至少一个窗口；若非 Comet 请设置 `MJ_BROWSER_APP` |
| `Please open https://www.midjourney.com/folders/... in <Browser>` | 当前活动标签页不是配置的 Private 目录 | 手动切到该目录标签页，或调用 `status(open_folder=true)` |
| `Share count=0` | 目录页面被滚动导致 `Share` 按钮不在可见区域，或页面非英文 | 滚动回目录顶部、确认网页语言为英文后重试 |
| `Cannot verify <owner> as sole owner of private <folder>` | 当前登录账号不匹配、目录非 Private，或存在其他协作者 | 检查登录账号、将目录设为 Private 仅本人可见，并核对 `MJ_OWNER` 与 `MJ_FOLDER_NAME` |
| `Preserve user draft. Input blocked by ...` | 输入框已有草稿，或附带参考图/风格/非 Relax 设置 | 先调用 `status` 查看 `input_blockers`，确认不需要后手动清空输入栏草稿或附件（不要删作品） |
| `A pending task needs poll before a new submission` | 本地状态目录仍有 `pending` 任务未完成 | 先对原 `request_id` 调用 `poll`；若已人工确认未发出，再调用 `release_pending` |
| `status: "not_visible"` | 已绑定的任务不在当前目录可视列表中 | 回到该 Private 目录并滚动使该任务可见后再 `poll` |
| `Unrecognized job, no action taken` | `download` 传入的任务 ID 不在本机账本中 | 仅支持下载通过本实例 `imagine` 创建并记录的任务 |
| `BlockingIOError` / 锁冲突 | 另一个工具调用正在执行 | 等待上一次调用结束后重试 |

---

## 已知限制

- **仅支持 macOS**：依赖 macOS Accessibility API 与 AppleScript。
- **依赖前端英文 UI**：Midjourney 网页改版、控件语义变化或切换非英文界面都可能导致识别中断。
- **仅支持纯文生图（Raw + Relax + 受控参数白名单）**：支持白名单内的风格档案/情绪板/参考码与画幅参数，但不支持图片附件、图生图、垫图、Vary/Upscale 或 Fast/Turbo 模式。
- **账号并发边界**：Private 目录无法隔离同一 Midjourney 账号在其他设备或标签页中的并发操作。
- **浏览器兼容性**：支持 macOS 原生 **Safari**（含 Safari Technology Preview）及 Chromium 系浏览器（Comet、Chrome、Brave、Edge、Vivaldi、Arc 等，通过 `MJ_BROWSER_APP` / `MJ_BROWSER_BUNDLE_ID` 配置）。不同浏览器版本对 AppleScript 新建标签页的细节支持可能略有差异（如遇差异可手动打开目录标签页，不使用 `open_folder=true`）。

---

## 离线安全测试

无需登录 Midjourney、无需真实账号或浏览器权限即可运行全部安全护栏单元测试：

```sh
uv run python -m unittest -v test_safety.py
```

---

## License

[MIT](./LICENSE)
