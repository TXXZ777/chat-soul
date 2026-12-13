# AGENTS-INSTALL.md — 给安装代理的说明书

你（AI 代理）的任务：在用户本机安装并运行 **chat-soul**（一个本地 AI 陪伴引擎）。

仓库：<https://github.com/TXXZ777/chat-soul>
使用云端模型时，本机无需 GPU 或容器。也可配置本地 Ollama。

执行前先读 `README.md`、`PRIVACY.md` 与 `.env.example`，配置前向用户说明远程模型会收到哪些数据。

---

## 边界（必须遵守）

1. **不改仓库代码**，不 `git commit` / `git push`，不删用户已有文件；
2. **不要替用户编造敏感信息**（API key、QQ 号、Telegram token）——缺就停下来问；
3. 需要管理员权限、改系统设置、关杀毒软件时，先问再做；
4. 只做：安装、配置、验证、启动。其他一概不碰。

---

## 环境要求

- Python 3.10+（Windows / Linux / macOS 皆可）
- git（或下载 zip 解压）
- 网络（装依赖 + 调云端模型）

---

## 安装步骤

### 1. 获取代码

```bash
git clone https://github.com/TXXZ777/chat-soul.git
cd chat-soul
```

### 2. 安装依赖

```bash
python3 -m pip install -r requirements-lock.txt
```

- Windows 用 `py -3 -m pip install -r requirements-lock.txt`。
- 若 **Pillow** 编译失败：`pip install --only-binary=:all: pillow`，
  或先装系统图形库（Linux：`libjpeg-dev zlib1g-dev`）；
- 直接依赖共 4 个，另有间接依赖。

### 3. 配置 .env

```bash
cp .env.example .env      # Windows: copy .env.example .env
```

向用户询问并填入：

```text
DEEPSEEK_API_KEY=用户的_API_KEY        # 主模型配置。远程接口需兼容 Chat Completions
DEEPSEEK_BASE_URL=                     # 默认 https://api.deepseek.com
DEEPSEEK_MODEL=                        # 默认 deepseek-flash
TZ=Asia/Shanghai
```

**不要把 key 写进任何会被提交或上传的地方。**

### 4. 初始化人格

新克隆的仓库没有 `persona.json`（被 `.gitignore` 忽略），必须先初始化：

```bash
cp persona.example.json persona.json   # 用示例人格，之后手动改
```

或者用模型按 `persona.md` 底稿生成（需要 key 可用）：

```bash
python3 run.py init
```

首次创建可先编辑 `persona.md`。迁移时先核对数据库和固定卡，避免复制示例覆盖已有角色。普通 `init` 优先恢复已有角色。换人请由用户按 README 中的 `init --new` 流程操作。

### 5. 验证（三道，全过才算装好）

```bash
python3 run.py check           # 核对数据库状态、退出码 0 和 [v] 主模型通
python3 自检.py                 # 期望：全部通过（900+ 项，纯离线，不需要网络）
python3 run.py console --mock  # 期望：能和离线假模型对话；输入 /quit 退出
```

任何一道失败：按下面「故障排查」处理，不要跳过。

### 6. 启动（按需选通道）

```bash
python3 run.py console        # 本地对话
python3 run.py bot             # Telegram（需 TELEGRAM_BOT_TOKEN）
python3 run.py qq             # QQ（需 NapCat 桌面端在跑）
```

QQ 通道需要另装 NapCat（桌面端 OneBot 11），`.env` 配：

```text
QQ_WS=ws://127.0.0.1:3001
QQ_SELF_ID=角色的_QQ_号
QQ_OWNER_ID=用户的_QQ_号
```

Telegram 只需 bot token，配置最简单，适合第一次使用。

## 7. 交付与讲解（最后一步，必须做）

用户可能不懂技术，讲解用**大白话**，不要堆术语。装完启动后，向用户说明：

1. **日常怎么启动、怎么停止**
   - 本地对话：双击 `console.bat`（或 `python run.py console`）；
   - QQ/Telegram 通道：`启动QQ.bat` / `python run.py bot`；
   - 停止 = 关掉那个窗口。
2. **记忆存在哪、怎么备份**
   - 用 `python run.py status` 核对实际数据库位置。迁移与备份按 README 的说明处理数据库、仍存在的 SQLite 附属文件及固定角色卡。
   - 运行日志在库目录下的 `engine.log` 及轮转文件中。
3. **这个软件是干什么的、有什么特点**
   - 读 `README.md` 总结：一个住在你电脑里的 AI 陪伴角色，有自己的生活、记忆、情绪；
   - 记忆库存放在本地。模型请求可能包含聊天原文、画像、日记和图片，请结合 `PRIVACY.md` 核对服务端的数据处理政策。
4. **设计上做了哪些取舍**
   - 读 `DESIGN.md` 总结，用大白话讲 2~3 条最要紧的：
     例如「她可能等一会儿再答」「原话整理后，符合条件的低权重消息可能清理」「正式对话由模型生成」。
5. **注意事项**
   - 许可是 PolyForm Noncommercial（非商业），商用要联系作者；
   - QQ 通道要用 NapCat，有账号风险；
   - 模型走云端 API，会按用量计费。

> 提示：如果用户只想要"能聊天"，先跑 `console` 通道就好；
> QQ/Telegram 之后再配。

---

## 故障排查

| 现象 | 处理 |
|---|---|
| `ModuleNotFoundError` | 第 2 步依赖没装全，重跑 |
| `缺少 DEEPSEEK_API_KEY` | 第 3 步没填 |
| `persona.json` 不存在 / 人格不对 | 第 4 步 |
| Pillow 装不上 | `pip install --only-binary=:all: pillow` |
| 中文乱码 | Windows 终端用 UTF-8；Linux 设 `LANG=C.UTF-8` |
| `run.py check` 提示缺少密钥或跳过模型 | 核对 `DEEPSEEK_API_KEY`、`MOCK` 和 `--mock`。看到 `[v] 主模型通` 才表示验证了模型 |
| `run.py check` 报 QQ 通道没通 | 非致命：只打 `[-]`，exit 0，本地 console 不受影响 |
| `run.py check` 报 Telegram 连不上 | 若 `.env` 填了 token 却连不上，check 会返回 1：清空 token 或修 token |
| `run.py preview` 里看不到人格（【你自己】） | 核对固定卡是否有效、配置的库是否可读。两处都缺少有效人格时按第 4 步处理 |

## 数据位置

- 记忆库默认在 `data/engine.db`，可用 `DB_PATH` 配置。
- 运行日志在实际库目录下。
- 固定人格默认在 `persona.json`，库里也有人格副本。

## 许可

PolyForm Noncommercial License 1.0.0（非商业用途）。商用请联系作者。
