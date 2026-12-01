# 她（HER）

> 一个住在聊天软件里的网友。不是助手，不是客服，不是功能。

她会给自己安排今天要做的事，会在需要安静的时候不回消息，会在隔一阵子后忽然想起你。
代码里**没有写死任何一句台词**——引擎只负责给她时间、记忆、作息和处境，怎么说话、回不回、什么时候开口，全部交由她自己决定。

- **开源与非商业许可**：本项目采用 [PolyForm Noncommercial License 1.0.0](LICENSE) —— **可免费使用、学习、修改与非营利分享，禁止任何商业用途**。
- **架构与设计取舍详解**：见 [DESIGN.md](DESIGN.md)（强烈建议二次开发前阅读）。

---

## 核心特点

- **零剧本台词**：代码里没有话术模板、没有语气词表、没有情绪枚举，也不会在模型异常时发送“抱歉我出了点问题”之类的机器兜底话。
- **三条生命线咬合运转**：
  - **生活线**（[engine/schedule.py](engine/schedule.py)）：每天过换日点后生成当天的全天安排（含睡眠与熬夜声明）及 2–4 个随机小插曲，到点落地成真实开口由头。
  - **感知线**（[engine/engine.py](engine/engine.py)）：没有“手机静音三小时没看到”的假忙逻辑——消息收到必处理；支持连发合并窗口（默认 `5.5~6.5s`）与 QQ 输入状态续期，支持插话作废未发送气泡，并且**整轮一条都没发出去时自动回滚该轮状态**。
  - **欲望线**（[engine/heartbeat.py](engine/heartbeat.py)）：每 40 秒根据沉默时长、当天小事、心事挂念、关系亲密度、情绪计算冲动值；阈值、冷却和被无视衰减均由五维关系与认识天数连续调制，而不是死板每日硬帽。
- **单日全读 + 记忆金字塔**：
  - 当天及未归档日记前的原话**整条全读**（不截断单条中段）；
  - 后台整理（[engine/reflect.py](engine/reflect.py)）同步维护用户画像 `user_model`、五维关系与判例、带固定席位的高置信事实 `facts`、矛盾悬案 `tensions` 与风格笔记 `style_notes`；
  - 记忆金字塔（[engine/journal.py](engine/journal.py)）逐层沉淀：`日记 → 7 篇合周记 → 5 篇合 35 记 → 沉淀进画像后归档`。
- **多通道 & 看图**：支持 **QQ（OneBot 11 / NapCat）**、**Telegram** 与 **本地终端（`console`）**；QQ 通道支持图片理解（本地视觉模型转客观描述，或主模型直接看图）。

---

## 30 秒快速开始

> 运行环境：**Python 3.10+**

### 1. 安装依赖

```bash
git clone https://github.com/TXXZ777/chat-soul.git
cd chat-soul
python -m venv .venv
# Windows PowerShell: .\.venv\Scripts\Activate.ps1
# Linux / macOS:     source .venv/bin/activate
pip install -r requirements.txt
```

### 2. 无 API Key 先跑通管道（离线假模型）

```bash
python run.py console --mock
```

> `--mock` 模式只使用内存数据库，不会把测试废话写入正式记忆库。

### 3. 正式配置与启动

```bash
cp .env.example .env      # Windows CMD 用 copy .env.example .env
```

打开 `.env` 填写模型配置（任何 **OpenAI 兼容接口** 均可，默认配置指向 DeepSeek）：

```ini
DEEPSEEK_API_KEY=你的_API_KEY
DEEPSEEK_BASE_URL=https://api.deepseek.com
DEEPSEEK_MODEL=deepseek-flash
```

然后检查环境、初始化角色并开聊：

```bash
python run.py check       # 检查配置、模型连通性与数据库路径
python run.py init        # 根据 persona.md 造出她并固化到 persona.json
python run.py console     # 先在终端里跟她聊两句
```

---

## 如何创建和定制你想要的角色

仓库默认**不包含任何预置角色卡（`persona.json`）**，你可以用下面两种方式创建属于你的角色（不限性别、年龄、职业或性格，只要符合“有自己日常生活的具体的人”）：

### 方式一：写设定底稿，让模型补全并固化（推荐）

1. 打开根目录的 [persona.md](persona.md)，按里面的结构修改你想要的角色背景、说话手感、典型作息、喜好厌恶和行为边界（以 `>` 开头的说明行引擎会自动忽略）。
2. 运行初始化命令：

```bash
python run.py init
```

引擎会读取 [persona.md](persona.md)（也可在 `.env` 里通过 `SEED` / `HINT` 或 `PERSONA_FILE` 指定），调用一次模型生成完整的结构化人格并**固化写入 `persona.json`**。

> **重要机制**：一旦 `persona.json` 存在，引擎之后每次启动都会**直接读取它（1 毫秒、不随机、不调用模型重新生成）**，保证她永远是同一个人。如果 `init` 时模型返回内容残缺或使用了 `--mock`，引擎会拒绝固化，防止空白模板覆写正常角色。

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
| 彻底换成另一个全新角色 | 删除 `persona.json` → 修改 `persona.md` → `python run.py init` | 若想“从零认识”，再跑一次 `python run.py reset` |
| 角色不变，只要“从头认识我” | `python run.py reset`（Windows 可运行 `清空记忆.bat`） | **全部清空**并 `VACUUM` 擦除日志与空闲页 |

> **定制成人 / 夜班角色提示**：[engine/schedule.py](engine/schedule.py) 里的硬兜底作息表（仅在模型连续排出不合理日程时才触发）目前是一份日间作息表。如果你定制的是夜班、自由职业或时差作息角色，建议同步微调 `engine/schedule.py` 中的 `WEEKDAY_BLOCKS` / `WEEKEND_BLOCKS` 与 `_sane()` 校验区间（详见 [DESIGN.md](DESIGN.md)）。

---

## 通道部署指南

### 1. QQ 通道（OneBot 11 / NapCat）

本仓库出于体积、授权与维护考虑，**不包含 NapCat 二进制运行时**。你可以通过以下任一方式接入：

- **方式 A（目录内自启，适配 Windows 批处理）**：
  1. 前往 [NapCatQQ](https://github.com/NapNeko/NapCatQQ) 获取 Windows 一键包或运行时，解压放入仓库内的 `qq/napcat-dist/` 目录（确保存在 `qq/napcat-dist/napcat.bat`）。
  2. 在 NapCat 中启用 **OneBot 11 正向 WebSocket**（默认地址 `ws://127.0.0.1:3001`；若设了 token 同步填进 `.env` 的 `QQ_TOKEN`）。
  3. 双击 `一键启动.bat`：脚本会先拉起 NapCat 等待扫码登录，端口就绪后自动启动 `python run.py qq`。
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
| `python run.py check` | 检查配置、API Key、Bot Token 与数据库落点 |
| `python run.py init` | 生成并查看角色卡与今天的日程安排 |
| `python run.py reload` | 应用 `persona.json` 修改（保留全部记忆） |
| `python run.py console` | 在本地终端直接聊天（加 `--mock` 使用离线假模型） |
| `python run.py qq` | 启动 QQ（OneBot 11）通道 |
| `python run.py bot` | 启动 Telegram 长轮询通道 |
| `python run.py status` | 只读查看当前关系读数、状态与最近决策 |
| `python run.py memory` | 只读查看她脑子里的画像、事实、日记与风格笔记 |
| `python run.py journal` | 查看记忆金字塔隔离项（加 `--unstick` 解除并下拍重试） |
| `python run.py preview` | 打印此刻真正发给模型的完整提示词（`--which turn/respond/speak/proactive/day`） |
| `python run.py sim --hours 8` | 在内存中离线快进模拟，检查长跑稳定性 |
| `python run.py reset` | 清空全部记忆并擦除日志/空闲页（加 `--purge` 清理同目录备份副本） |

### 对话内静默指令

在 QQ / Telegram / 终端聊天窗口直接发送，不会产生回复气泡：

- `/pause`：暂停主动找你（你发消息她仍会正常处理）
- `/resume`：恢复主动开口
- `/clearq`：清空当前尚未发出的待发气泡队列
- `/status`：把当前内部状态写入运行日志

### 常用环境参数（全量参数见 [.env.example](.env.example)）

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
| `python 体检.py` | 只读分析记忆库趋势（每周话量、单条字数、问句率、重复率、写入与拒收统计） |

---

## 设计取舍与已知边界（摘要）

为了让“像个人”优先于“可控工具”，本项目主动做了一些反直觉取舍，详细背景与权衡请阅读 **[DESIGN.md](DESIGN.md)**：

1. **不做内容级台词干预**：模型失败时宁可保持沉默记日志，也不发送固定兜底话术。
2. **允许她真的沉默、放鸽子或连发多条**：`wait` 不强制留垫场话，`MAX_BUBBLES=99` 不强砍她的连发表达欲。
3. **记忆主权优先**：后台整理（`consolidate`）输出严格限制在 ≤ 12 个字段；过滤网关只做“拒收 + 留痕 + 让模型重写”，绝不暗自改写正文；单条超长消息不砍中段，而是整条让位或极端隔离。
4. **暂未实现的能力**：语音消息、多人群聊、多角色互串、Telegram 端图片理解、情绪/关系曲线可视化前端。

---

## 目录结构

```text
.
├── run.py                  # 命令行总入口
├── persona.md              # 角色设定底稿（用于 init 首次生成）
├── persona.example.json    # 角色卡 JSON 结构示例
├── .env.example            # 全部可调参数模板
├── requirements.txt        # Python 依赖（httpx / websockets / Pillow / tzdata）
├── DESIGN.md               # 架构原理、设计取舍与已知边界
├── CHANGELOG.md            # 版本演进记录
├── 自检.py / 修复验证.py / 体检.py
├── *.bat                   # Windows 快捷启动脚本
└── engine/                 # 核心引擎（26 个模块）
```

---

## 协议与免责声明

- 本项目基于 **[PolyForm Noncommercial License 1.0.0](LICENSE)** 发布：你可以免费用于个人学习、研究、实验与非商业用途，修改后在非商业前提下分发须保留协议与版权声明，**禁止用于任何商业用途**。
- **使用风险自负**：本项目的 QQ 通道通过第三方 OneBot 协议（如 NapCat）接入个人账号，请自行遵守对应平台的使用规范，注意频率控制与隐私安全；作者不对因接入方式或大模型输出内容产生的任何后果承担责任。
