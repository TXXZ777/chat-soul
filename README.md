# 她（HER）

> 一个住在聊天软件里的 AI 网友，有自己的作息，也会自己决定要不要回消息。

《她》是一个用 Python 编写、可以自己部署的 AI 陪伴引擎，支持 QQ（通过 OneBot 11 / NapCat）、Telegram 和本地终端。你可以从一份设定底稿创建自己的角色。她会安排日程，在对话里选择回复、等待或沉默，也可能主动找你。聊得久了，共同经历会沉淀成日记、周记和长期记忆。

HER is a self-hosted AI companion for QQ, Telegram, and the terminal. Give her a character sketch and let her build a routine, remember your conversations, and decide when to reply or reach out.

- **个人可免费使用和学习，未经授权不得商用。** 本项目公开源代码，允许在 [PolyForm Noncommercial License 1.0.0](LICENSE) 规定的非商业范围内修改和分享。
- **配置前请读 [隐私说明](PRIVACY.md)**。记忆保存在本地，使用远程模型时，聊天原文、画像、日记以及 QQ 图片等仍可能发送给服务商。
- **作者** · [Xu.xz（@TXXZ777）](https://github.com/TXXZ777)
- [架构与设计取舍](DESIGN.md) · [更新日志](CHANGELOG.md) · [版本标签](https://github.com/TXXZ777/chat-soul/tags)

## 版本与公开状态

本仓库公开源码。`main` 分支的改动记录见 [CHANGELOG.md](CHANGELOG.md)，固定版本见 [GitHub Tags](https://github.com/TXXZ777/chat-soul/tags)。v1.0.3 新增 `init --new`、重置预览、独立隐私说明和 Windows 测试。更新已有安装前，请先确认 `DB_PATH` 与固定角色卡路径。

---

## 核心特点

- **对话无固定兜底台词**。正式聊天遇到模型异常时，记录失败并按回合策略处理。离线试聊使用占位回复。
- **她怎样决定什么时候说话**
  - **生活线**（[engine/schedule.py](engine/schedule.py)）。当天缺少安排时，请模型生成含睡眠声明的日程和小插曲。生成失败时会用预写作息和小事。每天最多两件小事记为已经发生，是否聊起由回合决定。
  - **感知线**（[engine/engine.py](engine/engine.py)）。收到消息后进入处理流程，不模拟未读延迟。支持合并连发（默认 `5.5~6.5s`）、QQ 输入状态续期和插话作废未发送气泡。整轮没有送达时尝试回滚该轮状态。
  - **主动联系**（[engine/heartbeat.py](engine/heartbeat.py)）。引擎定期结合沉默时长、当天小事和关系变化，判断是否让她考虑主动开口。暂停、静默时段、冷却时间和每日上限都会影响主动联系。
- **从最近的聊天到长期记忆**
  - 当天和日记尚未写成的近期对话按整条读取。对话特别长时，较早的消息可能不进入本轮提示词。
  - 后台整理（[engine/reflect.py](engine/reflect.py)）同步维护用户画像 `user_model`、五维关系与判例、带固定席位的高置信事实 `facts`、矛盾悬案 `tensions` 与风格笔记 `style_notes`；
  - 记忆金字塔（[engine/journal.py](engine/journal.py)）逐层沉淀：`日记 → 7 篇合周记 → 5 篇合 35 记 → 沉淀进画像后归档`。
- **多通道 & 看图**：支持 **QQ（OneBot 11 / NapCat）**、**Telegram** 与 **本地终端（`console`）**；QQ 通道支持图片理解（本地视觉模型转客观描述，或主模型直接看图）。

---

## 安装与首次试聊

建议使用 **Python 3.10 或 3.12**。离线试聊无需账号或模型密钥。接入 QQ 需要另行部署 OneBot 11 服务，接入 Telegram 需要 Bot Token。

### 1. 安装依赖

```bash
git clone https://github.com/TXXZ777/chat-soul.git
cd chat-soul
python -m venv .venv
```

在 Windows PowerShell 执行 `.\.venv\Scripts\Activate.ps1`，在 Linux 或 macOS 执行 `source .venv/bin/activate`，再安装依赖。

```bash
python -m pip install -r requirements-lock.txt
```

发布依赖快照含间接依赖，已在 Windows Python 3.10 和 3.12 验证。开发环境可使用 `python -m pip install -r requirements.txt` 安装符合版本下限的新版本。

### 2. 无 API Key 先跑通管道（离线假模型）

```bash
python run.py console --mock
```

`console --mock` 使用内存库，回复为占位文本，仍可能写运行日志。请用虚构内容测试，输入 `/quit` 退出。

### 3. 正式配置与启动

```bash
cp .env.example .env      # Windows CMD 用 copy .env.example .env
```

打开 `.env` 填写模型配置。示例指向 DeepSeek。使用其他服务时，请填写服务商提供的 Chat Completions 接口根地址、模型名和密钥。

```ini
DEEPSEEK_API_KEY=你的_API_KEY
DEEPSEEK_BASE_URL=https://api.deepseek.com
DEEPSEEK_MODEL=deepseek-flash
```

第一次创建角色前，先编辑 [persona.md](persona.md)，写下你想要的性格和生活背景。然后逐条运行以下命令。

```bash
python run.py check       # 检查配置、模型连通性与数据库路径
python run.py init        # 恢复已有角色，或用 persona.md 创建首张角色卡
python run.py console     # 先在终端里跟她聊两句
```

`check` 显示 `[v] 主模型通` 后再开始正式对话。配置密钥前请阅读 [PRIVACY.md](PRIVACY.md)。使用远程接口时，模型请求可能包含聊天原文、长期记忆和图片。

---

## 如何创建和定制你想要的角色

仓库默认**不包含任何预置角色卡（`persona.json`）**，你可以用下面两种方式创建属于你的角色（不限性别、年龄、职业或性格，只要符合“有自己日常生活的具体的人”）：

### 方式一：写设定底稿，让模型补全并固化（推荐）

1. 打开根目录的 [persona.md](persona.md)，按里面的结构修改你想要的角色背景、说话手感、典型作息、喜好厌恶和行为边界（以 `>` 开头的说明行引擎会自动忽略）。
2. 运行初始化命令：

```bash
python run.py init
```

首次创建时，引擎读取 [persona.md](persona.md)（非空 `SEED` 优先，`PERSONA_FILE` 可改路径，`HINT` 提供补充），请求模型生成角色卡并保存到数据库和 `persona.json`。

> 正常启动优先读取有效角色卡，其次使用数据库人格。缺卡时普通 `init` 会尝试从库补写。损坏的文件保留原样，两处都没有有效人格且存在坏卡时停止。名字须为非空文本且不能是兜底名“她”，自述须为至少四个字符的文本。离线假模型的生成结果不会固化。日程安排仍可能调用模型。

### 方式二：直接手写 `persona.json`（精确控制全部字段）

1. 复制 [persona.example.json](persona.example.json) 为 `persona.json`：
   ```bash
   cp persona.example.json persona.json
   ```
2. 按你的想法修改里面的字段（字段含义：`name` 名字、`age` 年龄、`gender` 性别、`city` 城市、`one_line` 一句话印象、`self` 第一人称自述、`voice` 说话/打字习惯、`day_shape` 典型作息、`tastes` 喜好/厌恶/最近在做的事、`edges` 红线/生气点/退缩点、`opening_stance` 初始姿态、`self_deception` 自我欺骗、`hidden` 隐秘心事、`rules` 行为原则）。
3. 执行热重载（无需清空聊天记忆）：
   ```bash
   python run.py reload
   ```

### 改人设 / 换人 / 重置记忆的区别

| 需求 | 怎么做 | 记忆会怎样 |
|---|---|---|
| 微调当前角色（改作息、语气、规则等） | 修改 `persona.json` → `python run.py reload` | **全部保留**（运行中的引擎也能热生效） |
| 明确换人 | 停止运行，移走 `persona.json`，修改 `persona.md`，执行 `python run.py init --new` | 保留旧经历、日程和账号绑定。若要从零认识，换人成功后在开聊前执行 `reset` |
| 角色不变，从头认识 | `python run.py reset`（Windows 可运行 `清空记忆.bat`） | 清理当前库的共同经历、本地引擎日志及 QQ、Telegram 绑定，**保留人格** |

重置后，原账号或新账号都可以重新绑定。如果 `.env` 填了 `QQ_OWNER_ID` 或 `OWNER_CHAT_ID`，换号时请先更新对应配置再重启。未预设时，启动后请用想绑定的账号先发一条私聊。

**迁移与恢复**。关闭所有实例，用 `status` 核对数据库路径。迁移时一起带走 `persona.json`、数据库和仍存在的同名 `-wal`、`-shm` 文件，保持同一份快照，重新配置新机器的 `.env`。仅有数据库时，先确认目标目录没有另一张角色卡，再配置模型运行普通 `init`。若显示“固定人格文件未同步”（退出码 8），请保留数据库，检查路径和权限后重跑 `init`。仅有角色卡只能恢复设定。

**重置前先核对清单**。停止运行后可执行 `python run.py reset --purge --dry-run` 预览。去掉 `--dry-run` 会直接执行。`reset` 不需要模型密钥，拒绝 mock 和内存库。两张有效人格不一致时会停止，请先确认要用哪一张。`--purge` 只额外清理当前库目录中可确认的独立数据库副本，目录、旧存档和其他资料保留。详见[清理范围及退出码](PRIVACY.md#本地清理)。

> **夜班角色**可能遇到作息偏差。日程生成失败或校验未通过时，[engine/schedule.py](engine/schedule.py) 会使用日间作息表。具体限制见 [DESIGN.md](DESIGN.md)。

---

## 通道部署指南

### 1. QQ 通道（OneBot 11 / NapCat）

本仓库出于体积、授权与维护考虑，**不包含 NapCat 二进制运行时**。你可以通过以下任一方式接入：

- **方式 A（目录内自启，适配 Windows 批处理）**：
  1. 前往 [NapCatQQ](https://github.com/NapNeko/NapCatQQ) 获取 Windows 一键包或运行时，解压放入仓库内的 `qq/napcat-dist/` 目录（确保存在 `qq/napcat-dist/napcat.bat`）。
  2. 在 NapCat 中启用 **OneBot 11 正向 WebSocket**（默认地址 `ws://127.0.0.1:3001`；若设了 token 同步填进 `.env` 的 `QQ_TOKEN`）。
  3. 默认本机 `3001` 部署可双击 `一键启动.bat`。脚本检查该端口是否监听，必要时拉起 NapCat，等待最多 180 秒后启动 QQ 通道。端口监听只表示有服务在运行。自定义地址或端口请按方式 B 启动。
- **方式 B（连接你已有的外部 NapCat / Lagrange / LLOneBot）**：
  1. 自行启动任意兼容 OneBot 11 正向 WebSocket 的服务端。
  2. 在 `.env` 中配置 `QQ_WS=ws://127.0.0.1:3001`（及可选 `QQ_TOKEN`、`QQ_SELF_ID`）。
  3. 运行 `python run.py qq`（或双击 `启动QQ.bat`）。

> **安全建议**：默认情况下“第一个私聊她的人”会被绑定为主人。如果该 QQ 号可能被陌生人搜到，强烈建议提前在 `.env` 填写 `QQ_OWNER_ID=你的QQ号`。

### 2. Telegram 通道

1. 找 [@BotFather](https://t.me/BotFather) 创建 Bot 并获取 Token，填入 `.env` 的 `TELEGRAM_BOT_TOKEN`。
2. 如需代理可填 `TELEGRAM_PROXY`（留空时引擎会自动扫描本机常见代理端口如 `7897 / 7890 / 10809`）。
3. 运行 `python run.py bot`（Windows 可双击 `start.bat`），给你的 Bot 发第一条私聊消息即可自动绑定为主人（或提前填 `OWNER_CHAT_ID`）。

### 3. 看图能力（当前仅 QQ 通道）

- **本地视觉模型转述（省钱推荐）**：在 `.env` 中配置 `VISION_MODEL=qwen3.5:9b`（及 `VISION_BASE=http://127.0.0.1:11434`），由本地 Ollama 把图片转为**不带主观情绪的客观文字描述**贴回消息并统一落库进记忆。
- **主模型直看**：将 `VISION_MODEL` 留空，若你使用的主模型支持多模态图片输入，引擎会自动把图片直接传给主模型并同样保留客观文字记录。

---

## 常用命令与配置

### 命令行入口（`run.py`）

| 命令 | 说明 |
|---|---|
| `python run.py check` | 检查主模型、已配置的 Telegram、QQ 连通性与数据库落点。QQ 未通只提示。`--mock` 跳过模型检查 |
| `python run.py init` | 初始化或恢复现有人格，查看日程。明确换人用 `init --new` |
| `python run.py reload` | 应用 `persona.json` 修改（保留全部记忆） |
| `python run.py console` | 在本地终端直接聊天（加 `--mock` 使用离线假模型） |
| `python run.py qq` | 启动 QQ（OneBot 11）通道 |
| `python run.py bot` | 启动 Telegram 长轮询通道 |
| `python run.py status` | 只读查看当前关系读数、状态与最近决策 |
| `python run.py memory` | 只读查看她脑子里的画像、事实、日记与风格笔记 |
| `python run.py journal` | 查看记忆金字塔隔离项（加 `--unstick` 解除并下拍重试） |
| `python run.py preview` | 用当前数据和示例输入组装提示词预览（`--which turn/respond/speak/proactive/day`），全程离线 |
| `python run.py sim --hours 8` | 在内存中离线快进模拟，检查长跑稳定性 |
| `python run.py reset` | 重置当前库记忆并解除库内账号绑定，保留人格。`--purge` 扩大清理范围，`--dry-run` 仅预览 |

### 对话内静默指令

可在 QQ、Telegram 和独立终端模式中发送以下指令。终端处于只读观察模式时，请到正在运行的聊天通道执行。

- `/pause`：暂停主动找你（你发消息她仍会正常处理）
- `/resume`：恢复主动开口
- `/clearq`：清空当前尚未发出的待发气泡队列
- `/status`：把当前内部状态写入数据库的回合日志，可通过 `python run.py status` 或终端 `/log` 查看近期记录

### 常用环境参数

更多常用设置见 [.env.example](.env.example)。同名配置按系统环境变量、`config.json`、`.env` 的顺序取值，优先使用靠前的来源。

| 参数 | 默认值 | 说明 |
|---|---|---|
| `DB_PATH` | `data/engine.db` | SQLite 记忆库路径；若目录不可写会按备选路径回退，但发现旧库只读不可写时会停下报错防“失忆” |
| `DEBOUNCE_MIN` / `DEBOUNCE_MAX` | `5.5` / `6.5` | 用户连发消息的合并等待窗口（秒） |
| `MAX_WAIT_SECONDS` | `1800` | 她决定“等一会儿”的最长延时（秒，30 分钟） |
| `MAX_BUBBLES` | `99` | 单轮拆分气泡的防抽风保险丝上限 |
| `CHAR_PER_SECOND` | `4.8` | 模拟打字速度估算（字/秒，必须大于 0） |
| `HEARTBEAT_TICK` | `40` | 心跳检查周期（秒） |
| `DAY_ROLLOVER_HOUR` | `4.0` | 换日边界（凌晨几点算新的一天） |
| `REENGAGE_HARD_CAP` | `30` | 单日主动开口次数绝对保险丝 |
| `USER_MODEL_LIMIT` | `3000` | 对你的长期画像字数软预算（超限整体语义压缩） |

---

## 质量门与自检工具

| 脚本 | 作用 |
|---|---|
| `python 自检.py` | 离线回归断言套件（960+ 项断言，不联网、不改你的正式库） |
| `python 修复验证.py` | 记忆可靠性、结构化画像与防注入网关定向验证（`--db` 可只读抽查真实库） |
| `python 发布专项测试.py` | 在独立临时目录测试人格、事务、清理范围、错误反馈与 Windows 脚本 |
| `python 体检.py` | 只读分析记忆库趋势（每周话量、单条字数、问句率、重复率、写入与拒收统计） |

---

## 设计取舍与已知边界（摘要）

为了让“像个人”优先于“可控工具”，本项目主动做了一些反直觉取舍，详细背景与权衡请阅读 **[DESIGN.md](DESIGN.md)**：

1. **不做内容级台词干预**：模型失败时宁可保持沉默记日志，也不发送固定兜底话术。
2. **允许她真的沉默、放鸽子或连发多条**：`wait` 不强制留垫场话，`MAX_BUBBLES=99` 不强砍她的连发表达欲。
3. **记忆主权优先**。后台整理的提示词最多要求 12 个顶层字段。违规记忆按项拒收，部分流程会请求重写。部分过长短字段会截断并留痕，日记等长文本按整篇校验。对话上下文遇到预算限制时按整条取舍。
4. **暂未实现的能力**：语音消息、多人群聊、多角色互串、Telegram 端图片理解、情绪/关系曲线可视化前端。

---

## 目录结构

```text
.
├── run.py                  # 命令行总入口
├── persona.md              # 角色设定底稿（用于 init 首次生成）
├── persona.example.json    # 角色卡 JSON 结构示例
├── .env.example            # 常用配置模板
├── requirements.txt        # Python 依赖（httpx / websockets / Pillow / tzdata）
├── DESIGN.md               # 架构原理、设计取舍与已知边界
├── CHANGELOG.md            # 版本演进记录
├── 自检.py / 修复验证.py / 体检.py
├── *.bat                   # Windows 快捷启动脚本
└── engine/                 # 核心引擎
```

---

## 协议与免责声明

- 本项目采用 [PolyForm Noncommercial License 1.0.0](LICENSE)。分发时请向接收者提供许可条款或其链接，并保留 `Required Notice:` 声明。具体权利和条件以许可原文为准。
- **使用风险自负**：本项目的 QQ 通道通过第三方 OneBot 协议（如 NapCat）接入个人账号，请自行遵守对应平台的使用规范，注意频率控制与隐私安全；作者不对因接入方式或大模型输出内容产生的任何后果承担责任。
