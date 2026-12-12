# AGENTS-INSTALL.md — 给安装代理的说明书

你（AI 代理）的任务：在用户本机安装并运行 **chat-soul**（一个本地 AI 陪伴引擎）。

仓库：<https://github.com/TXXZ777/chat-soul>
模型走云端 API，不需要 GPU，不需要容器。

执行前先读仓库根目录的 `README.md` 与 `.env.example`。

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
python3 -m pip install -r requirements.txt
```

- Windows 用 `py -3 -m pip install -r requirements.txt`；
- 若 **Pillow** 编译失败：`pip install --only-binary=:all: pillow`，
  或先装系统图形库（Linux：`libjpeg-dev zlib1g-dev`）；
- 依赖共 4 个：`httpx`、`websockets`、`Pillow`、`tzdata`。

### 3. 配置 .env

```bash
cp .env.example .env      # Windows: copy .env.example .env
```

向用户询问并填入：

```text
DEEPSEEK_API_KEY=用户的_API_KEY        # 必填，任何 OpenAI 兼容接口都行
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

想要自定义角色：编辑 `persona.md` 后再 `init`。

### 5. 验证（三道，全过才算装好）

```bash
python3 run.py check           # 期望：数据库可写、exit 0，且出现 [v] DeepSeek 通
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
   - 全部记忆 = `data/engine.db` 一个文件；备份它 = 备份她的全部记忆；
   - 日志 = `data/engine.log`。
3. **这个软件是干什么的、有什么特点**
   - 读 `README.md` 总结：一个住在你电脑里的 AI 陪伴角色，有自己的生活、记忆、情绪；
   - 记忆存在本地数据库（`data/engine.db`），不上传；但对话内容会发送到你配置的
     模型服务（云端 API）——这是她"思考"的来源。
4. **设计上做了哪些取舍**
   - 读 `DESIGN.md` 总结，用大白话讲 2~3 条最要紧的：
     例如"她不秒回、会等一会儿再答""记忆不删原话但会自己整理""不写死台词"等。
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
| `run.py check` 显示离线假模型（mock） | 忘填 `DEEPSEEK_API_KEY`：补上再跑，必须看到 `[v] DeepSeek 通` 才算 API 验证过 |
| `run.py check` 报 QQ 通道没通 | 非致命：只打 `[-]`，exit 0，本地 console 不受影响 |
| `run.py check` 报 Telegram 连不上 | 若 `.env` 填了 token 却连不上，check 会返回 1：清空 token 或修 token |
| `run.py preview` 里看不到人格（【你自己】） | 连 `persona.json` 都没建时才会这样：先做第 4 步 |

## 数据位置

- **全部记忆** = `data/engine.db`（单个 SQLite 文件，备份它即可）
- 运行日志 = `data/engine.log`
- 人格 = `persona.json`

## 许可

PolyForm Noncommercial License 1.0.0（非商业用途）。商用请联系作者。
