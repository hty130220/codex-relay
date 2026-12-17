# Codex Relay

**把任务递给 Codex，把干净结果带回来。**

`codex-relay` 是一个零运行时依赖的命令行小工具：它把提示词作为一个参数交给 [Codex CLI](https://github.com/openai/codex)，把过程日志和最后回答分文件保存，并把最终回答干净地送到你的终端。

> 作者小站：[130220.top](https://130220.top/) · GitHub：[@hty130220](https://github.com/hty130220)

![Python](https://img.shields.io/badge/Python-3.9%2B-3776AB?style=flat-square)
![License](https://img.shields.io/badge/License-MIT-green?style=flat-square)
![Website](https://img.shields.io/badge/website-130220.top-FF6B4A?style=flat-square)

## 它解决什么

直接用 `codex exec` 做一次只读审查，通常会碰到几件麻烦事：

- PowerShell 里多行提示词很容易被拆成多个参数，报 `unexpected argument`；
- 把提示词从 stdin 喂进去，在某些 Windows 构建上会长时间没有输出；
- Codex 的 `exec` 日志和最终回答混在同一个输出里，不方便直接引用；
- 审查跑了半小时后，原始提示和过程日志已经找不全了。

Codex Relay 把一条可靠的调用约定固定下来：

1. **提示词只当最后一个参数传**，不经 shell 拼接，不改用 stdin 喂给 Codex；
2. 默认 **`read-only`**，只让它读和说，不碰文件；要改文件必须显式传 `--sandbox workspace-write`；
3. 每次调用独立落盘：提示词、stdout、stderr、最终回答、元数据各归各位；
4. 默认加 `--skip-git-repo-check`，任何普通目录都能直接送审。

## 环境要求

- Python 3.9 或更高版本；
- 已安装并登录的 [Codex CLI](https://github.com/openai/codex)（需要终端里能运行 `codex`）。

如果 Codex 不在 `PATH`，可以用 `--codex /path/to/codex`，或设置环境变量 `CODEX_RELAY_CODEX` 指向它。

**Windows 注意：**请指向原生的 `codex.exe`（或 `.com`）。npm 全局安装常见的 `codex.cmd` 批处理包装脚本不会被启动——这类脚本会让提示词再次经过 `cmd.exe` 解析，存在转义和命令注入风险。可以从 `@openai/codex-win32-x64` 包里的 `vendor/.../bin/codex.exe` 取原生文件，或使用官方提供的独立可执行文件。

## 安装

从仓库目录安装：

```powershell
git clone https://github.com/hty130220/codex-relay.git
cd codex-relay
python -m pip install .
```

也可以直接不安装，以模块方式运行：

```powershell
python -m codex_relay --help
```

若用 [pipx](https://pipx.pypa.io/) 管理 CLI 工具，在仓库目录里执行 `pipx install .` 即可。

## 快速开始

### 1. 只读审查一个项目

```powershell
codex-relay review E:\path\to\project --focus "消息回调、状态更新和边界条件"
```

它会要求 Codex：

- 不创建、修改或删除文件；
- 只报告能从实际代码中确认的问题；
- 按严重度输出清单，每条包含 `严重度 | 文件:行号 | 现象 | 最小改法`；
- 优先给 1–3 行的小修法，不重写整个文件。

想沿用自己 Codex 配置里的默认模型，不传 `--model` 即可。要指定模型：

```powershell
codex-relay review . --model your-model-name --focus "并发安全和数据一致性"
```

### 2. 发送任意一条提示

```powershell
codex-relay ask "解释这个仓库的构建步骤，只给命令和必要说明。" -C .\codex-relay
```

从 UTF-8 文件读取较长提示：

```powershell
codex-relay ask --prompt-file .\review-prompt.md -C .\project
```

也可以用 `-` 从标准输入读入提示词——是包装器读进来，再作为单个参数交给 Codex：

```powershell
Get-Content -Raw -Encoding UTF8 .\review-prompt.md | codex-relay ask - -C .\project
```

### 3. 先看看会怎么调用

`--dry-run` 只打印命令形状和提示词长度，不运行 Codex，也不创建输出目录：

```powershell
codex-relay review . --focus "内存泄漏" --dry-run
```

## 输出长什么样

每次运行都会在 `--output-dir` 下新建独立目录。默认输出到当前用户的状态目录，而不是项目目录：Linux / macOS 是 `~/.local/state/codex-relay/runs/`（可用 `XDG_STATE_HOME` 改根目录），Windows 是 `%LOCALAPPDATA%\codex-relay\runs\`。在 POSIX 上新建目录使用仅当前用户可访问的权限。

```text
runs/
└── 20261217-141530-review-codex-relay/
    ├── prompt.md       # 实际交给 Codex 的完整提示词
    ├── stdout.log      # Codex 的原始标准输出（含 exec 过程）
    ├── stderr.log      # 原始标准错误 / 进度信息
    ├── final.md        # Codex 最后一条回答，干净、可直接阅读
    └── result.json     # 退出码、超时、耗时、沙箱、模型等元数据
```

最终回答同时打印到终端标准输出；运行进度和目录位置打印到标准错误，所以可以安心重定向：

```powershell
codex-relay review . > review-answer.md
```

退出码：`0` 成功；`124` 超时；`130` 被中断；`2` 参数或运行环境问题；其他非零值沿用 Codex 进程的退出码。最终回答不是有效 UTF-8、超过 4 MB 或无法安全读取时返回 `1`，并在标准错误说明具体原因。

## 命令参考

```text
codex-relay review [PATH] [选项]
codex-relay ask (PROMPT | --prompt-file FILE) [选项]
```

### `review`

| 参数 | 说明 |
| --- | --- |
| `PATH` | 要审查的目录，默认取 `-C/--directory`（再默认当前目录） |
| `--focus TEXT` | 审查重点；默认关注正确性、安全性、边界条件和可维护性 |
| `--max-findings N` | 最多要求多少条发现，默认 `15` |

### `ask`

| 参数 | 说明 |
| --- | --- |
| `PROMPT` | 提示词正文；传 `-` 表示从标准输入读取 |
| `--prompt-file FILE` | 从 UTF-8 文件读取提示词，与 `PROMPT` 二选一 |

### 通用选项

| 选项 | 默认 | 说明 |
| --- | --- | --- |
| `-C, --directory DIR` | `.` | Codex 的工作目录 |
| `-m, --model MODEL` | Codex 自身配置 | 传给 `codex exec --model`；也可设 `CODEX_RELAY_MODEL` |
| `--sandbox MODE` | `read-only` | `read-only` 或 `workspace-write` |
| `--timeout SECONDS` | `1800` | 超时后终止本次 Codex 进程并记录 `timed_out: true` |
| `--output-dir DIR` | 用户状态目录下的 `codex-relay/runs` | 运行记录根目录；`workspace-write` 时必须位于工作目录之外 |
| `--codex PATH` | `codex` | Codex 可执行文件路径；也支持 `CODEX_RELAY_CODEX`。Windows 只接受原生 `.exe` / `.com` |
| `--ephemeral` | 关闭 | 额外传 `--ephemeral`，请 Codex 不保存会话 |
| `--dry-run` | 关闭 | 只打印将使用的参数，不执行、不写文件 |

## 它实际怎样调用 Codex

核心命令等价于：

```text
codex exec --cd <绝对路径> --skip-git-repo-check --sandbox read-only ^
  --color never --output-last-message <run-dir>\final.md ^
  [--model <模型>] [--ephemeral] -- "<完整提示词>"
```

实现上有几个有意的取舍：

- **参数列表直传**：Python 的 `subprocess` 接收参数列表，Windows 下不经过 `shell=True`，也不接受 `.cmd` / `.bat` 包装器；换行、空格、中文和引号都保持在同一参数里。子进程的标准输入接到空设备，避免额外管道内容被 Codex 当作提示词或一直等 EOF。
- **用 `--output-last-message` 收尾**：`exec` 过程留在 `stdout.log`，最终回答由 Codex 单独写入 `final.md`，读它就行。
- **只交付完整成功的结果**：只有退出码为 `0` 且没有超时才读取 `final.md`；回答独占交付，读取有 4 MB 上限，失败时残缺或超大的回答不会打印到标准输出。
- **运行记录与可写工作区分离**：默认输出目录在项目之外，`--sandbox workspace-write` 还会拒绝把记录写进可写工作目录，避免被审查的进程改写日志或最终回答。显式指定的输出路径请自行选在可信位置。
- **拆开标准输出和标准错误**：排查代理、登录、额度问题时看得到原始报错，又不会污染最终正文。
- **默认只读**：`review` 默认传 `--sandbox read-only`。`workspace-write` 仅在你显式指定时使用，允许 Codex 在工作目录内落盘改动，请先确认它要改的目录。

### 关于提示词长度的说明

为了避免 stdin 兼容性和 shell 转义问题，完整提示词会作为一个命令行参数传入。工具内置上限为 **24,000 个字符**，超过会直接报错，不截断。`review` 的提示词很短，一般远低于这个上限；`ask` 如果要塞很长的资料，建议先整理成重点或改用 Codex 自己的文件读取能力：把资料放进工作目录，然后在提示里告诉它去读哪个文件。

## 开发与测试

仓库只使用 Python 标准库。运行测试：

```powershell
python -m unittest discover -s tests -v
```

测试覆盖提示词生成、参数构造、独立运行记录、非零退出码、超时、输入校验、可执行文件与输出目录链接拒绝、Windows 批处理包装拒绝、最终回答安全读取与控制字符清理、`workspace-write` 输出位置限制和 `--dry-run`，不会真的请求模型。

## 边界与提醒

- Codex Relay 只是 Codex CLI 的调用包装器，**不是 OpenAI 官方项目**，也不替代 Codex 自身的登录、额度和网络配置。
- `read-only` 是传给 Codex 的沙箱模式，不代表对任意第三方程序的系统级隔离保证；审查不可信代码时仍建议使用独立环境。
- 运行记录可能包含源码路径、提示词和模型回答。`codex-runs/` 也已放进本仓库的 `.gitignore`；分享日志前请自行检查是否含敏感信息。`stdout.log` / `stderr.log` 保留原始输出；若让 Codex 执行会产生海量输出的任务，请自行限制输出或清理旧记录。
- 提示词作为 argv 传入，在同一台机器上可能被其他具有足够权限的进程看到；不要在提示词里放密钥或令牌。

## License

[MIT](./LICENSE) © 2026 hty130220

---

<p align="center">用喜欢的方式，占一小块地方。 · <a href="https://130220.top/">130220.top</a></p>
