"""配置层：只放"环境参数"，不放任何台词。

约定
----
本文件（以及整个 engine/）禁止出现任何面向用户的固定文案、语气词表、模板句。
这里只描述：模型是谁、时间多长、频率多高、上限多少。
"她怎么说话" 全部由模型在运行时根据人格卡与经历生成。
"""

from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

ROOT = Path(__file__).resolve().parent.parent


# --------------------------------------------------------------------------- #
# .env 解析（不引入 python-dotenv，避免多余依赖）
# --------------------------------------------------------------------------- #
def _parse_env_file(path: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    if not path.exists():
        return out
    # 第二十二轮（#5a/P2-03/UTF-16）：编码鲁棒处理——
    # ① UTF-16 BOM（FF FE / FE FF，记事本"Unicode"）→ utf-16 自动认 BOM；
    # ② UTF-8 BOM 先剥掉再判内容编码（防"GBK 内容带 UTF-8 BOM"把键解成 锘緿B_PATH）；
    # ③ 整文件 utf-8 严格 → gbk 严格 → 混合编码逐行 utf-8→gbk；
    # ④ 都失败就报错，**不 errors="replace"**（静默替换会把中文 DB_PATH 变乱码→开错库"失忆"）。
    data = path.read_bytes()
    if data[:2] in (b"\xff\xfe", b"\xfe\xff"):
        text = data.decode("utf-16")
    else:
        if data[:3] == b"\xef\xbb\xbf":
            data = data[3:]
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            try:
                text = data.decode("gbk")
            except UnicodeDecodeError:
                _lines = []
                for _raw in data.split(b"\n"):
                    try:
                        _lines.append(_raw.decode("utf-8"))
                    except UnicodeDecodeError:
                        try:
                            _lines.append(_raw.decode("gbk"))
                        except UnicodeDecodeError:
                            raise ValueError(
                                f".env 含无法识别编码的行（UTF-8/GBK 均失败）：{path}")
                text = "\n".join(_lines)
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.lower().startswith("export "):
            line = line[7:].strip()
        if "=" not in line:
            continue
        k, v = line.split("=", 1)
        k = k.strip()
        v = v.strip()
        # 第二十二轮（#5b）：引号值优先——取引号配对内的内容，引号后的行内注释忽略。
        # 原来要求末字符是引号，`"path#x" # 注释` 带注释就不成立→按" #"切→值里
        # 留下引号→DB_PATH 变非法路径。现在先认引号配对（# 在引号内仍保留），
        # 无引号才切行内注释。
        if v and v[0] in "\"'":
            q = v[0]
            end = v.find(q, 1)
            v = v[1:end] if end > 0 else v[1:]
        elif " #" in v:
            v = v.split(" #", 1)[0].rstrip()
        out[k] = v
    return out


def _as_bool(v: Any) -> bool:
    if isinstance(v, bool):
        return v
    return str(v).strip().lower() in {"1", "true", "yes", "y", "on"}


def _as_float(v: Any) -> float:
    return float(str(v).strip())


def _as_int(v: Any) -> int:
    return int(float(str(v).strip()))


def _as_pair(v: Any) -> tuple[float, float]:
    if isinstance(v, (list, tuple)):
        a, b = v
        return (float(a), float(b))
    parts = [p for p in str(v).replace("，", ",").split(",") if p.strip()]
    if len(parts) == 1:
        return (float(parts[0]), float(parts[0]))
    return (float(parts[0]), float(parts[1]))


def _as_opt_pair(v: Any) -> tuple[float, float] | None:
    # 第三十七轮（外部复查）：config.json 里写数组 [1.5, 8.0] 是自然写法，
    # 旧代码先 str(v) 再按逗号切 → "[1.5" 解析失败、回退默认。先认序列。
    if isinstance(v, (list, tuple)):
        return _as_pair(v)
    s = str(v).strip()
    if not s or s.lower() in {"none", "null", "off", "-"}:
        return None
    return _as_pair(s)


# 常见的"人类写法" → 内部字段名
ALIASES = {
    "DEEPSEEK_API_KEY": "api_key",
    "DEEPSEEK_KEY": "api_key",
    "DEEPSEEK_BASE_URL": "base_url",
    "DEEPSEEK_URL": "base_url",
    "DEEPSEEK_MODEL": "model",
    "MODEL": "model",
    "VISION_MODEL": "vision_model",
    "VISION_BASE": "vision_base",
    "MAX_BUBBLES": "max_bubbles",
    "MAX_WAIT_SECONDS": "max_wait_seconds",
    "MAX_WAIT": "max_wait_seconds",
    "PIPELINE": "pipeline",
    "DEBOUNCE_MIN": "debounce_min",
    "DEBOUNCE_MAX": "debounce_max",
    "TELEGRAM_BOT_TOKEN": "bot_token",
    "TELEGRAM_PROXY": "telegram_proxy",
    "TG_PROXY": "telegram_proxy",
    "TG_BOT_TOKEN": "bot_token",
    "BOT_TOKEN": "bot_token",
    "OWNER_CHAT_ID": "owner_chat_id",
    "QQ_WS": "qq_ws",
    "ONEBOT_WS": "qq_ws",
    "QQ_TOKEN": "qq_token",
    "ONEBOT_TOKEN": "qq_token",
    "QQ_SELF_ID": "qq_self_id",
    "ONEBOT_SELF_ID": "qq_self_id",
    "QQ_OWNER_ID": "qq_owner_id",
    "TZ": "tz_name",
    "TIMEZONE": "tz_name",
    "DB_PATH": "db_path",
    "MOCK": "mock",
    "SEED": "seed",
    "HINT": "hint",
}


def _canon(raw: dict) -> dict:
    out: dict[str, Any] = {}
    for k, v in (raw or {}).items():
        key = str(k).strip()
        up = key.upper()
        # 先剥 SHE_ 再查别名：.env 里的 SHE_TZ / SHE_MAX_WAIT 也要能落到
        # tz_name / max_wait_seconds。以前先查 ALIASES，剥前缀后直接 lower，
        # 别名键（TZ/MAX_WAIT/TG_PROXY…）会掉进 extras 静默失效。
        if up.startswith("SHE_"):
            up = up[4:]
        if up in ALIASES:
            key = ALIASES[up]
        else:
            key = up.lower()
        out[key] = v
    return out


# --------------------------------------------------------------------------- #
# 设置
# --------------------------------------------------------------------------- #
@dataclass
class Settings:
    # ---- 人格 ----
    seed: str = ""                 # 留给用户的"方向"，可以什么都不填
    hint: str = ""                 # 补充约束（可空）
    persona_file: str = "persona.md"   # 设定底稿（人看）
    persona_json: str = "persona.json"  # 固定的人格卡（机器读，有它就不生成）

    # ---- 模型 ----
    api_key: str = ""
    base_url: str = "https://api.deepseek.com"
    model: str = "deepseek-flash"   # 与 .env.example/README 一致（第十四轮 B6 对齐）
    temperature: float = 1.12      # 人格表达需要高温
    plan_temperature: float = 0.35 # 决策层需要稳
    respond_temperature: float = 0.85  # 统一回合：思考要稳一点，说话仍要活
    max_tokens: int = 900
    request_timeout: float = 120.0
    retries: int = 3
    mock: bool = False             # True 时使用离线假模型（无 key 也能跑通管道）

    # ---- 看图（可选）----
    # 她收到图片时，先把图变成一段客观描述，再进上下文——描述随消息
    # 落库，之后压缩/日记/回忆看到的都是同一段描述（B1：两条看图路径
    # 的记忆保留完全一致）。
    # 配了 VISION_MODEL：本地视觉模型转描述（一张图 2~3 秒、零成本）。
    # 留空：交给主模型直接看图（B1 新增）——主模型须支持图片输入
    # （如 deepseek-vl / qwen-vl / gpt-4o 类多模态端点）；不支持时
    # 调用失败，图片保持 [图片] 占位，不影响文字聊天。
    vision_model: str = ""
    vision_base: str = "http://127.0.0.1:11434"

    # ---- Telegram ----
    bot_token: str = ""
    telegram_proxy: str = ""       # 形如 http://127.0.0.1:7897；留空自动探测本机代理
    owner_chat_id: int | None = None

    # ---- QQ（OneBot 11 / NapCat）----
    qq_ws: str = "ws://127.0.0.1:3001"   # NapCat 开的"正向 WebSocket"地址
    qq_token: str = ""                   # 和 NapCat 里配的 access token 保持一致
    qq_self_id: int = 0                  # 她自己的 QQ 号（留空会从事件里自动学）
    qq_owner_id: int = 0                 # 第十四轮 B6：预设主人 QQ（0=先到先得；
                                         # 配了它陌生人先私聊也抢不走主人位）

    # ---- 时间 ----
    tz_name: str = "Asia/Shanghai"
    utc_offset_hours: float = 8.0

    # ---- 存储 ----
    db_path: str = "data/engine.db"
    data_note: str = ""            # 数据被挪走时的说明（运行时填）

    # ---- 输入节奏 ----
    # 连发合并窗口：在 4~5 秒这个窄区间里随机取（C6：旧注释写"固定值，
    # 不再随机"，与 engine 里 rng.uniform(min,max) 的实际行为不符，
    # 注释改成与代码一致）。为什么窄区间可用：你打字连发的节奏大概
    # 2~3 秒一条，中间还可能停下来想一下，4~5 秒能把一整段话收在一起，
    # 又不会让单条消息等太久；两次抽取最多差 1 秒，行为基本可预测。
    # 区间保持窄（1 秒），只是整体抬高：原来 4~5 秒时"恰好 5 秒连发"必然被拆成
    # 两轮（窗口上限 5 秒，第一条必先睡醒开跑，第二条赶不上合并），真人测试反馈
    # 被误判插话。抬到 5.5~6.5 稳盖 5 秒连发；代价是每条回复多等约 1~2 秒。
    # 仍别把区间拉宽——宽随机窗口会让同一动作"有时合并、有时被拆开"。
    debounce_min: float = 5.5      # 用户连发多条时的合并窗口（秒）
    debounce_max: float = 6.5

    # ---- 输入限流与重试节奏 ----
    # 以前这些数字散在 engine/outbox/memory 各处（30 条/60 秒、45/600 秒、
    # 3 次/8 秒、120 秒、48 条），改一处忘一处。统一收进配置。
    max_input_buffer: int = 20         # 一轮最多攒多少条他的话
    input_rate_limit: int = 30         # 一个窗口内超过这么多条就限流
    input_rate_window: float = 60.0    # 限流窗口（秒）
    llm_retry_short: float = 45.0      # 模型/发送失败后的短重试间隔
    llm_retry_long: float = 600.0      # 连续失败后的长退避间隔
    send_max_tries: int = 3            # 单条气泡最多试几次
    send_retry_base: float = 8.0       # 发送重试间隔基数（第 n 次 = n×基数）
    catchup_retry_backoff: float = 0.5  # 第二十二轮（P3-01）：补漏单条重试退避基数（秒，第n次=n×基数）
    stale_drop_guard: float = 120.0    # 刚过期丢过一轮后，多久内不再丢
    compact_batch_messages: int = 48   # 一次摘要最多塞多少条原话

    # ---- 上下文 ----
    context_messages: int = 64     # 仅 compact(CLI 旧管线)保留尾部条数用；在线 recent 单日全读不受它控
    max_bubbles: int = 99          # 一次最多拆成几条发：极高保险丝，只防模型抽风一次吐几十条
                                   # 刷屏。人格"连发三四条"是正常输出，永不被切（原来默认 3
                                   # 把第 4 句静默砍了）。.env 设 MAX_BUBBLES 可覆盖。
    summary_batch: int = 90        # 累积多少条未摘要消息就压缩成"片段记忆"
    user_model_limit: int = 3000   # "对他的认识"多少字，超了整体压缩（不是截断）
    fact_cap: int = 150            # B8：事实表上限（原来写死在 add_fact，现进配置）
    tension_drift_days: float = 30.0  # 第二十四轮（矛盾分级）：同一件事前后相反，超过这么多天
                                      # 当"看法更新"静默归档；近的才留成"对不上"的悬案
    # 节奏常量集中进配置（C16：原来散落 5 个文件，调节奏要翻代码）
    typing_note_seconds: float = 6.0    # "正在输入"状态保留时长
    boot_catchup_delay: float = 10.0    # 启动补接未接消息的延迟
    unseen_rearm_seconds: float = 900.0 # 未接消息多久后自愈重排
    unseen_retry_delay: float = 30.0    # 自愈重排后再等多少秒跑回合
    # ---- 原话分级清理（store.prune_settled_messages；第十三轮进配置）----
    # 越久越只留重话；只删模型复称过（weight_src='ai'）且已写日记的低分句。
    prune_recent_days: float = 14.0  # 第一档窗口（天）：期内留 ≥prune_low_recent
    prune_low_recent: float = 0.30   # 第一档阈值（两周内较松；46轮 0.35→0.30）
    prune_low_old: float = 0.40      # 超第一档：留 ≥此分（46轮 0.5→0.40）
    prune_old2_days: float = 60.0    # 第二档窗口（天）：超过留 ≥prune_low_old2（存储优化）
    prune_low_old2: float = 0.45     # 第二档阈值（低于"别忘"线；46轮 0.55→0.45）

    # ---- 回合管线 ----
    # unified：一次调用里同时产生"心里怎么想"和"嘴上说什么"，默认。
    # legacy：旧的两段式（先 decide 再 write），保留给回滚和对照实验。
    pipeline: str = "unified"
    consolidate_every: int = 12    # 每多少轮做一次"睡前整理"（不是每轮反思）
    consolidate_idle: float = 600.0  # 夜里整理前至少要安静这么久（秒），别聊到一半写日记
    # C3：夜间兜底整理的三个门槛（原来写死在 engine.maybe_consolidate）
    consolidate_quiet_hour: int = 22       # 几点以后算"夜里"
    consolidate_quiet_unread: int = 6      # 夜里至少攒了这么多条未整理才收
    consolidate_quiet_interval: float = 21600.0  # 距上次整理至少这么久（秒）
    consolidate_fail_retry: float = 1800.0  # 整理全失败后，夜间兜底至少隔这么久再试（秒）
    # C12：整理/反思的节奏常量（原来散在 reflect.py 写死）
    consolidate_chunk_chars: int = 8500    # 整理切块：每块最多多少字
    consolidate_chunk_msgs: int = 120      # 整理切块：每块最多多少条
    rewrite_every: int = 8                 # 每这么多次反思，画像整份重写一次
    calibrate_every: int = 10              # 每这么多次整理，校一次关系读数
    compress_at: float = 0.95              # 画像到预算的这个比例就压
    compress_cooldown: float = 21600.0     # 两次画像压缩的最小间隔（秒）
    max_wait_seconds: float = 1800.0  # 她说"等会儿"最多等多久；到点必须回答原问题
    affect_half_life: float = 2700.0   # 情绪半衰期（秒，约 45 分钟）
    max_open_loops: int = 8        # 她心里同时挂着的未完成话题上限
    interrupt_pending: bool = True # 新消息进来时，作废"一条都还没发出去"的旧回合
    recall_facts: int = 6          # 统一管线按相关度取事实的条数
    recall_episodes: int = 3       # 统一管线按相关度取记忆片段的条数

    # ---- 发送手感 ----
    char_per_second: float = 4.8   # 估算打字耗时的字/秒（用户调快：3.6→4.8）
    typing_padding: tuple[float, float] = (0.7, 2.4)

    # ---- 主动消息 ----
    heartbeat_tick: float = 40.0        # 心跳间隔（秒）
    # 第二十八轮卫生：proactive_cooldown / proactive_daily_cap / impulse_threshold /
    # ignored_decay 已删——旧硬帽/固定系数残骸，engine 无消费者（主动由 W/S/T 连续
    # 调制驱动），留着是"拧了没反应"的假旋钮。
    proactive_backoff: tuple[float, float] = (1800.0, 3600.0)   # C12：主动失败后的退避区间（秒）
    quiet_window: tuple[float, float] | None = None  # 形如 (1.5, 8.0) 小时；None = 交给模型判断

    # 冲动值：各项权重/时间常数（阈值 impulse_threshold 已删，见上）
    w_gap: float = 0.58          # 沉默时长；主动不该只由钟表驱动
    w_event: float = 0.27        # 今天刚发生的新鲜事
    w_warmth: float = 0.15       # 关系热度
    w_pending: float = 0.10      # 他有话没被接（只是轻推，不是动机主体）
    w_open: float = 0.22         # 她心里还挂着一件没说完的事
    w_affect: float = 0.12       # 她此刻自己的情绪强度
    w_ignored: float = 0.25      # 她刚主动过、没人接（扣分）
    impulse_gap_tau: float = 3000.0        # 沉默多久算"很久了"（秒，≈50 分钟到 63%）
    impulse_event_window: float = 7200.0   # 小插曲的有效期（秒），过期不再算
    impulse_pending_window: float = 7200.0 # 未回消息还能"补一句"的窗口（秒）
    impulse_ignored_window: float = 5400.0 # 她自己刚说完没人接的抑制窗口（秒）
    ignored_reset_seconds: float = 604800.0  # C12：多久没再开口，被无视的计数自己清零（默认一周）

    # ---- 主动/再开口连续调制（第十六轮：五维驱动 + 模型自决）----
    # W=(亲近+舒服+好奇)/3 驱动门槛；S=0.6*信任+0.4*D 驱动容忍；T=五维均分 驱动综合深度。
    # D=1-e^(-认识天数/days_tau)。频率不再用硬帽，由连续函数+模型自决自然收敛；
    # 软参考只提醒不禁止，hard_cap 是远高于软参考的绝对保险丝（防公式/模型失控）。
    reengage_threshold_base: float = 0.72   # 冲动阈值 = base - span*W
    reengage_threshold_span: float = 0.34
    reengage_cooldown_max: float = 75.0     # 基础冷却(分钟) = max - span*W
    reengage_cooldown_span: float = 57.0
    reengage_decay_base: float = 0.55       # 被无视衰减 = base + span*S
    reengage_decay_span: float = 0.40
    reengage_silence_floor_base: float = 1.0  # 沉默容忍下限(小时) = base + span*S
    reengage_silence_floor_span: float = 3.0
    reengage_branch_a_max: float = 6.0      # 分支A翻篇延迟(小时) = max - span*T，受下限托底
    reengage_branch_a_span: float = 5.0
    reengage_branch_b_max: float = 90.0     # 分支B再开口窗口(分钟) = max - span*T
    reengage_branch_b_span: float = 70.0
    reengage_days_tau: float = 30.0         # D = 1 - e^(-认识天数/tau)
    reengage_stage_familiar: float = 0.35   # T < 此 = 生分期
    reengage_stage_intimate: float = 0.60   # T >= 此 = 亲密期
    reengage_ref_early: int = 5             # 生分期软参考（次/天，只提醒不禁止）
    reengage_ref_familiar: int = 10         # 熟络期软参考
    reengage_ref_intimate: int = 15         # 亲密期软参考
    reengage_hard_cap: int = 30             # 绝对保险丝（次/天，远高于软参考，纯防失控）
    open_loop_fade_seconds: float = 86400.0  # C12：挂念超过这么久没碰，推动力减半
    open_loop_saturation: float = 3.0        # C12：挂念几条算"满"（冲动值到顶）

    # ---- 记忆保留上限 ----
    # 不治理会一路涨；但也不能裁太狠 —— "她记得很久以前的事"是这个项目的核心。
    style_note_cap: int = 120        # 风格笔记（读的时候只取 12 条）
    life_event_cap: int = 500        # 她自己日子里的小事
    turn_log_cap: int = 20000        # 决策日志：排查"她为什么不说话"的唯一凭据

    # ---- 日程 ----
    day_rollover_hour: float = 4.0  # 几点算新的一天

    # ---- 观测 ----
    log_level: str = "INFO"
    debug_trace: bool = True        # 把内部决策写进 turn_log，便于回看"她为什么这么做"

    # 兼容：允许 config.json 里出现未知键而不报错
    extras: dict[str, Any] = field(default_factory=dict)


_FIELD_PARSERS: dict[str, Callable[[Any], Any]] = {
    "seed": str,
    "hint": str,
    "persona_file": str,
    "persona_json": str,
    "api_key": str,
    "base_url": str,
    "model": str,
    "vision_model": str,
    "vision_base": str,
    "temperature": _as_float,
    "plan_temperature": _as_float,
    "respond_temperature": _as_float,
    "max_tokens": _as_int,
    "request_timeout": _as_float,
    "max_wait_seconds": _as_float,
    "pipeline": str,
    "retries": _as_int,
    "mock": _as_bool,
    "bot_token": str,
    "owner_chat_id": lambda v: None if str(v).strip() in {"", "None", "null", "0"} else int(float(str(v).strip())),
    "qq_ws": str,
    "qq_token": str,
    "qq_self_id": _as_int,
    "qq_owner_id": _as_int,
    "tz_name": str,
    "utc_offset_hours": _as_float,
    "db_path": str,
    "debounce_min": _as_float,
    "debounce_max": _as_float,
    "max_input_buffer": _as_int,
    "input_rate_limit": _as_int,
    "input_rate_window": _as_float,
    "llm_retry_short": _as_float,
    "catchup_retry_backoff": _as_float,
    "llm_retry_long": _as_float,
    "send_max_tries": _as_int,
    "send_retry_base": _as_float,
    "stale_drop_guard": _as_float,
    "compact_batch_messages": _as_int,
    "context_messages": _as_int,
    "max_bubbles": _as_int,
    "summary_batch": _as_int,
    "user_model_limit": _as_int,
    "fact_cap": _as_int,
    "tension_drift_days": _as_float,
    "typing_note_seconds": _as_float,
    "boot_catchup_delay": _as_float,
    "unseen_rearm_seconds": _as_float,
    "unseen_retry_delay": _as_float,
    "prune_recent_days": _as_float,
    "prune_low_recent": _as_float,
    "prune_low_old": _as_float,
    "prune_old2_days": _as_float,
    "prune_low_old2": _as_float,
    "consolidate_every": _as_int,
    "consolidate_idle": _as_float,
    "consolidate_quiet_hour": _as_int,
    "consolidate_quiet_unread": _as_int,
    "consolidate_quiet_interval": _as_float,
    "consolidate_fail_retry": _as_float,
    "consolidate_chunk_chars": _as_int,
    "consolidate_chunk_msgs": _as_int,
    "rewrite_every": _as_int,
    "calibrate_every": _as_int,
    "compress_at": _as_float,
    "compress_cooldown": _as_float,
    "affect_half_life": _as_float,
    "max_open_loops": _as_int,
    "interrupt_pending": _as_bool,
    "recall_facts": _as_int,
    "recall_episodes": _as_int,
    "char_per_second": _as_float,
    "typing_padding": _as_pair,
    "heartbeat_tick": _as_float,
    "proactive_backoff": _as_pair,
    "quiet_window": _as_opt_pair,
    "w_gap": _as_float,
    "w_event": _as_float,
    "w_warmth": _as_float,
    "w_pending": _as_float,
    "w_open": _as_float,
    "w_affect": _as_float,
    "w_ignored": _as_float,
    "impulse_gap_tau": _as_float,
    "impulse_event_window": _as_float,
    "impulse_pending_window": _as_float,
    "impulse_ignored_window": _as_float,
    "ignored_reset_seconds": _as_float,
    "reengage_threshold_base": _as_float,
    "reengage_threshold_span": _as_float,
    "reengage_cooldown_max": _as_float,
    "reengage_cooldown_span": _as_float,
    "reengage_decay_base": _as_float,
    "reengage_decay_span": _as_float,
    "reengage_silence_floor_base": _as_float,
    "reengage_silence_floor_span": _as_float,
    "reengage_branch_a_max": _as_float,
    "reengage_branch_a_span": _as_float,
    "reengage_branch_b_max": _as_float,
    "reengage_branch_b_span": _as_float,
    "reengage_days_tau": _as_float,
    "reengage_stage_familiar": _as_float,
    "reengage_stage_intimate": _as_float,
    "reengage_ref_early": _as_int,
    "reengage_ref_familiar": _as_int,
    "reengage_ref_intimate": _as_int,
    "reengage_hard_cap": _as_int,
    "open_loop_fade_seconds": _as_float,
    "open_loop_saturation": _as_float,
    "style_note_cap": _as_int,
    "life_event_cap": _as_int,
    "turn_log_cap": _as_int,
    "day_rollover_hour": _as_float,
    "log_level": str,
    "debug_trace": _as_bool,
}


def _try_dir(d: Path) -> tuple[bool, str]:
    try:
        d.mkdir(parents=True, exist_ok=True)
        # 第十六轮补遗（外部审查 A4）：探针文件名唯一（pid+随机），避免两进程
        # 同时 config.load 写同一个 .write_test、互相 unlink 抛 FileNotFoundError
        # 造成假"权限错误"。unlink(missing_ok) 再兜一道。
        probe = d / f".write_test.{os.getpid()}.{os.urandom(4).hex()}"
        probe.write_text("x", encoding="utf-8")
        probe.unlink(missing_ok=True)
        return True, ""
    except Exception as exc:
        return False, f"{type(exc).__name__}: {exc}"


def db_candidates(settings: Settings) -> list[Path]:
    """可能放数据库的目录，按可靠性从高到低。

    `_resolve_db` 和体检脚本共用这一份，顺序是：
      1. .env 里 DB_PATH 指向的目录
      2. %LOCALAPPDATA%\\她-engine、%APPDATA%\\她-engine（Windows 惯例）
      3. 用户目录\\她-engine、仓库上一级的 她-data
      4. 仓库根目录

    不进 %TEMP%：会被系统清理，而且"已有库优先"之后可能被误复用。
    """
    p = Path(settings.db_path or "data/engine.db")
    if not p.is_absolute():
        p = ROOT / p

    cands: list[Path] = [p.parent]
    for base in (os.environ.get("LOCALAPPDATA"), os.environ.get("APPDATA")):
        if base:
            cands.append(Path(base) / "她-engine")
    cands.append(Path.home() / "她-engine")
    cands.append(ROOT.parent / "她-data")
    # 不放 %TEMP%：临时目录会被系统清理，而且"已有库的目录优先"之后，
    # 只要哪次在临时目录落过一个库，它就会排到 data/ 前面被复用，
    # 然后跟着临时文件一起消失。
    cands.append(ROOT)
    return cands


def _resolve_db(settings: Settings) -> None:
    """确定数据库落点；任何情况下都不拿新空库顶替打不开的旧库。

    显式 DB_PATH 永远优先：旧库存在但不可写就立即停止；旧库不存在且
    目录可写就在指定位置创建。只有指定位置没有旧库、目录又不可写时，
    才搜索后备位置。后备位置若已有旧库，也同样禁止退到另一个新空库。
    """
    if settings.db_path == ":memory:":
        return

    p = Path(settings.db_path)
    if not p.is_absolute():
        p = ROOT / p
    name = p.name or "engine.db"

    explicit_ok, explicit_why = _try_dir(p.parent)
    if p.exists():
        if not explicit_ok:
            raise RuntimeError(
                f"找到旧的数据库：{p}\n"
                f"  但那个目录写不进去（{explicit_why}）。\n"
                "  不会换到新的空库。请修权限，或手动搬库并修改 DB_PATH。"
            )
        settings.db_path = str(p)
        return
    if explicit_ok:
        # 第十六轮补遗（外部审查 A4）：显式目录可写但显式库不存在时，先看后备
        # 位置有没有旧库——有就停下报错，不静默新建空库绕过全部记忆（"她失忆"）。
        # 场景：D 盘暂不可写时旧库落在 LOCALAPPDATA，D 恢复可写后不能直接建空库。
        cands0 = [d for d in db_candidates(settings) if d != p.parent]
        existing0 = [d for d in cands0 if (d / name).exists()]
        if existing0:
            raise RuntimeError(
                f"显式路径没有库：{p}\n"
                f"  但这些位置有旧库：{existing0[0] / name}\n"
                "  不会新建空库绕过记忆。请把旧库搬到 DB_PATH，或修改 DB_PATH。"
            )
        settings.db_path = str(p)
        return

    failed: list[tuple[Path, str]] = [(p.parent, explicit_why)]
    cands = [d for d in db_candidates(settings) if d != p.parent]
    existing = [d for d in cands if (d / name).exists()]
    # 有旧库时只尝试旧库；全部不可写就报错，绝不能继续挑一个新目录。
    ordered = existing or cands
    for d in ordered:
        ok, why = _try_dir(d)
        if ok:
            settings.db_path = str(d / name)
            bits = "；".join(
                f"{fd}（{fw.split(':')[0]}）" for fd, fw in failed[:3])
            settings.data_note = (
                f"数据存在 {d}\\{name}\n    试过但写不进去：{bits}"
            )
            return
        failed.append((d, why))

    if existing:
        raise RuntimeError(
            f"找到旧的数据库：{existing[0] / name}\n"
            "  但所有已有数据库的位置都写不进去，不会换到新的空库。\n"
            "  请修权限，或手动搬库并修改 DB_PATH。"
        )

    settings.db_path = ":memory:"
    settings.data_note = (
        "所有位置都写不进去，这次只能在内存里跑（关掉窗口，聊天记录就没了）。\n"
        + "\n".join(f"    {d}  {w}" for d, w in failed[:5])
        + "\n    解决办法：在 .env 里把 DB_PATH 指到一个你有权限的文件夹。"
    )


def _validate(settings: Settings) -> None:
    """配置加载后的集中校验：下界、跨字段区间。

    以前这些值没人管：STYLE_NOTE_CAP=0 会让 `id NOT IN (空集)` 删光风格笔记；
    负数 cap 改变 SQLite LIMIT 语义，裁剪静默失效；REQUEST_TIMEOUT=0 让每次
    调用立刻超时。配置错误要在启动时喊出来，不能等到删库/空转才发现。
    """
    def _bad(msg: str) -> None:
        raise RuntimeError(f"配置不合法：{msg}\n  改 .env 里对应的那一项，再启动。")

    for name in ("style_note_cap", "life_event_cap", "turn_log_cap"):
        if int(getattr(settings, name)) <= 0:
            _bad(f"{name.upper()} 必须是正整数（0 会删光对应表，负数会让裁剪失效）")
    if settings.request_timeout <= 0:
        _bad("REQUEST_TIMEOUT 必须大于 0")
    if settings.debounce_min < 0 or settings.debounce_max < settings.debounce_min:
        _bad("DEBOUNCE_MIN/MAX 区间无效（要 0 ≤ MIN ≤ MAX）")
    if settings.max_input_buffer < 1:
        _bad("MAX_INPUT_BUFFER 至少是 1")
    if settings.input_rate_limit < 1 or settings.input_rate_window <= 0:
        _bad("INPUT_RATE_LIMIT 至少 1，INPUT_RATE_WINDOW 必须大于 0")
    if settings.llm_retry_short <= 0 or settings.llm_retry_long <= 0:
        _bad("LLM_RETRY_SHORT/LONG 必须大于 0")
    if settings.catchup_retry_backoff < 0:
        _bad("CATCHUP_RETRY_BACKOFF 不能是负数（秒，0 表示不等待）")
    if settings.send_max_tries < 1 or settings.send_retry_base <= 0:
        _bad("SEND_MAX_TRIES 至少 1，SEND_RETRY_BASE 必须大于 0")
    if settings.stale_drop_guard < 0:
        _bad("STALE_DROP_GUARD 不能是负数")
    if settings.compact_batch_messages < 8:
        _bad("COMPACT_BATCH_MESSAGES 至少 8（低于摘要的最小条数）")
    if settings.heartbeat_tick <= 0:
        _bad("HEARTBEAT_TICK 必须大于 0")
    if settings.context_messages < 8:
        _bad("CONTEXT_MESSAGES 至少 8")
    if settings.summary_batch < 8:
        _bad("SUMMARY_BATCH 至少 8")
    if not (0 <= settings.day_rollover_hour < 24):
        _bad("DAY_ROLLOVER_HOUR 必须在 [0, 24) 之间（几点算新的一天；"
             "越界不会报错，只会静默扭曲日记归属/回忆边界/日程所有日界）")
    if settings.user_model_limit < 500:
        _bad("USER_MODEL_LIMIT 至少 500（画像是对他的稳定认识，再小只剩残句；"
             "填 0/负数还会让画像每轮渲染成空，启动却不报错）")
    if settings.fact_cap < 10:
        _bad("FACT_CAP 至少 10（事实表上限，太小会把她记得的具体事裁光）")
    if settings.tension_drift_days < 0:
        _bad("TENSION_DRIFT_DAYS 不能是负数（天；同一件事前后相反，超过这么多天当看法更新）")
    # B6：这些值以前没人管，填错了不报错、只在运行期静默变形——
    # MAX_WAIT_SECONDS=5 会被引擎悄悄抬到 60；CHAR_PER_SECOND=0 会被
    # max(0.5,…) 兜住；MAX_BUBBLES=0 会被 max(1,…) 兜住。配置错误要在
    # 启动时喊出来，而不是让人以为"我设的值生效了"。
    if settings.max_wait_seconds < 60:
        _bad("MAX_WAIT_SECONDS 至少 60（引擎对'等会儿'有 60 秒硬下限，"
             "设更小只会被静默抬到 60）")
    if settings.char_per_second <= 0:
        _bad("CHAR_PER_SECOND 必须大于 0（打字手感：0/负数会被静默兜成 0.5）")
    if settings.max_bubbles < 1:
        _bad("MAX_BUBBLES 至少 1（0/负数会被静默兜成 1）")
    if settings.quiet_window is not None:
        lo, hi = settings.quiet_window
        if not (0 <= lo < 24 and 0 <= hi < 24):
            _bad("QUIET_WINDOW 的两个钟点都必须在 [0, 24) 之间")
    lo, hi = settings.proactive_backoff
    if lo <= 0 or hi < lo:
        _bad("PROACTIVE_BACKOFF 区间无效（要 0 < 下限 ≤ 上限）")
    if not (0 <= settings.consolidate_quiet_hour < 24):
        _bad("CONSOLIDATE_QUIET_HOUR 必须在 [0, 24) 之间")
    if settings.consolidate_quiet_unread < 1:
        _bad("CONSOLIDATE_QUIET_UNREAD 至少 1")
    if settings.consolidate_quiet_interval <= 0:
        _bad("CONSOLIDATE_QUIET_INTERVAL 必须大于 0")
    if settings.consolidate_fail_retry <= 0:
        _bad("CONSOLIDATE_FAIL_RETRY 必须大于 0（整理全失败后的夜间重试间隔）")
    if settings.prune_recent_days <= 0:
        _bad("PRUNE_RECENT_DAYS 必须大于 0（原话清理第一档窗口）")
    if settings.prune_old2_days <= settings.prune_recent_days:
        _bad("PRUNE_OLD2_DAYS 必须大于 PRUNE_RECENT_DAYS（第二档要比第一档久）")
    for _pname, _pval in (("PRUNE_LOW_RECENT", settings.prune_low_recent),
                          ("PRUNE_LOW_OLD", settings.prune_low_old),
                          ("PRUNE_LOW_OLD2", settings.prune_low_old2)):
        if not (0 <= _pval <= 1):
            _bad(f"{_pname} 必须在 [0, 1] 之间（权重是 0~1 的数）")
    if not (settings.prune_low_recent <= settings.prune_low_old
            <= settings.prune_low_old2):
        _bad("三档清理阈值必须递增：PRUNE_LOW_RECENT ≤ PRUNE_LOW_OLD ≤ "
             "PRUNE_LOW_OLD2（越久越只留重话）")
    if settings.consolidate_chunk_chars < 500 or settings.consolidate_chunk_msgs < 8:
        _bad("CONSOLIDATE_CHUNK_CHARS 至少 500、CONSOLIDATE_CHUNK_MSGS 至少 8"
             "（切块太小会把一段经历劈得太碎）")
    if settings.rewrite_every < 1 or settings.calibrate_every < 1:
        _bad("REWRITE_EVERY / CALIBRATE_EVERY 至少 1")
    if not (0 < settings.compress_at <= 1):
        _bad("COMPRESS_AT 必须在 (0, 1] 之间（画像预算的触发比例）")
    if settings.compress_cooldown < 0:
        _bad("COMPRESS_COOLDOWN 不能是负数")
    if settings.ignored_reset_seconds <= 0:
        _bad("IGNORED_RESET_SECONDS 必须大于 0")
    if settings.open_loop_fade_seconds <= 0 or settings.open_loop_saturation <= 0:
        _bad("OPEN_LOOP_FADE_SECONDS / OPEN_LOOP_SATURATION 必须大于 0")
    # 第十四轮（外部审查 B12）：补漏校验——与"配置错误启动即喊"方针一致化。
    # 这些运行期都有兜底（不会崩），但设错了不报错；这里提前喊。
    for _wn, _wv in (("W_GAP", settings.w_gap), ("W_EVENT", settings.w_event),
                     ("W_WARMTH", settings.w_warmth), ("W_PENDING", settings.w_pending),
                     ("W_OPEN", settings.w_open), ("W_AFFECT", settings.w_affect),
                     ("W_IGNORED", settings.w_ignored)):
        if not (0 <= _wv <= 1):
            _bad(f"{_wn} 必须在 [0, 1] 之间（冲动值权重；负数会让行为反直觉）")
    _tp_lo, _tp_hi = settings.typing_padding
    if _tp_lo < 0 or _tp_hi < _tp_lo:
        _bad("TYPING_PADDING 区间无效（要 0 ≤ 下限 ≤ 上限）")
    if settings.consolidate_idle < 0:
        _bad("CONSOLIDATE_IDLE 不能是负数")
    if settings.max_wait_seconds <= 0:
        _bad("MAX_WAIT_SECONDS 必须大于 0")
    if settings.recall_facts < 1 or settings.recall_episodes < 1:
        _bad("RECALL_FACTS / RECALL_EPISODES 至少 1")
    if settings.affect_half_life < 60:
        _bad("AFFECT_HALF_LIFE 至少 60 秒（运行期按 max(60,…) 兜底）")
    if not (-14 <= settings.utc_offset_hours <= 14):
        _bad("UTC_OFFSET_HOURS 必须在 [-14, 14] 之间")
    # 第十五轮（外部审查 A1）：pipeline 拼错会静默退回 legacy 两段式，启动即喊。
    if str(settings.pipeline).strip().lower() not in {"unified", "legacy"}:
        _bad("PIPELINE 只能是 unified 或 legacy（拼错会静默切成 legacy）")
    # 第十六轮：主动/再开口连续调制系数校验。
    if not (0 < settings.reengage_threshold_base <= 1):
        _bad("REENGAGE_THRESHOLD_BASE 必须在 (0, 1]")
    if not (0 <= settings.reengage_threshold_span <= settings.reengage_threshold_base):
        _bad("REENGAGE_THRESHOLD_SPAN 必须在 [0, THRESHOLD_BASE]（阈值不能算成负）")
    if settings.reengage_cooldown_max <= 0 or not (0 <= settings.reengage_cooldown_span <= settings.reengage_cooldown_max):
        _bad("REENGAGE_COOLDOWN_MAX 必须 >0，SPAN 在 [0, MAX]")
    if not (0 <= settings.reengage_decay_base <= 1) or not (0 <= settings.reengage_decay_span <= 1 - settings.reengage_decay_base):
        _bad("REENGAGE_DECAY_BASE 在 [0,1]，SPAN 在 [0, 1-BASE]（衰减不能超 1）")
    if settings.reengage_silence_floor_base <= 0 or settings.reengage_silence_floor_span < 0:
        _bad("REENGAGE_SILENCE_FLOOR_BASE 必须 >0，SPAN >=0")
    if settings.reengage_branch_a_max <= 0 or not (0 <= settings.reengage_branch_a_span <= settings.reengage_branch_a_max):
        _bad("REENGAGE_BRANCH_A_MAX 必须 >0，SPAN 在 [0, MAX]")
    if settings.reengage_branch_b_max <= 0 or not (0 <= settings.reengage_branch_b_span <= settings.reengage_branch_b_max):
        _bad("REENGAGE_BRANCH_B_MAX 必须 >0，SPAN 在 [0, MAX]")
    if settings.reengage_days_tau <= 0:
        _bad("REENGAGE_DAYS_TAU 必须 >0")
    if not (0 < settings.reengage_stage_familiar < settings.reengage_stage_intimate < 1):
        _bad("REENGAGE_STAGE_FAMILIAR / INTIMATE 必须 0 < 生分阈 < 亲密阈 < 1")
    if min(settings.reengage_ref_early, settings.reengage_ref_familiar,
           settings.reengage_ref_intimate) < 1:
        _bad("REENGAGE_REF_* 软参考至少 1")
    if settings.reengage_hard_cap < max(settings.reengage_ref_early,
                                        settings.reengage_ref_familiar,
                                        settings.reengage_ref_intimate):
        _bad("REENGAGE_HARD_CAP 保险丝必须不低于最大软参考（否则软参考还没到就被熔断）")
    # 第十七轮补遗（C10）：基础调用参数校验，避免静默 400/空配置。
    if settings.max_tokens <= 0:
        _bad("MAX_TOKENS 必须大于 0")
    if not str(settings.model).strip():
        _bad("DEEPSEEK_MODEL 不能为空")
    if not str(settings.base_url).strip():
        _bad("DEEPSEEK_BASE_URL 不能为空")


def load(env_path: Path | None = None, cfg_path: Path | None = None,
         *, resolve_db: bool = True, force_memory: bool = False) -> Settings:
    """读取 .env → config.json → 真实环境变量，后者覆盖前者。

    .env 里习惯写大写键名（DEEPSEEK_API_KEY），这里统一映射成字段名。

    resolve_db=False 时不挑落点、也不试写——体检这种只读工具要用这个，
    否则它会在只读环境里把 db_path 降级成 :memory:，然后去找一个不存在的库。
    """
    env_path = env_path or (ROOT / ".env")
    cfg_path = cfg_path or (ROOT / "config.json")

    merged: dict[str, Any] = {}
    merged.update(_canon(_parse_env_file(env_path)))

    if cfg_path.exists():
        try:
            cfg = json.loads(cfg_path.read_text(encoding="utf-8-sig"))
            if isinstance(cfg, dict):
                merged.update(_canon(cfg))
        except Exception as exc:  # 配置文件坏了不应阻断启动
            # 第三十九轮（外部复查 #8a）：以前静默 pass——少个逗号整个文件
            # 失效，人还以为改了生效。至少喊一声，别让配置"看起来改了"。
            logging.getLogger("engine.config").warning(
                "config.json 解析失败，整个文件已忽略（用 .env/默认值）：%s", exc)

    # 真实环境变量优先级最高。不吞系统变量：只认 SHE_ 前缀、已知的
    # 服务前缀，以及**字段名本身**（DB_PATH / TZ / MOCK / DEBOUNCE_MIN 这些）。
    # 以前只认五个前缀，set DB_PATH=... 这种静默无效，还不报错。
    env: dict[str, Any] = {}
    known = set(_FIELD_PARSERS) | set(ALIASES.values()) | set(ALIASES)
    # 短名（TZ / MODEL）在 Docker、WSL、CI 里太常见了，被系统变量盖掉
    # 会让她的整张时间表、换日点、静默时段一起偏移。这类只认 SHE_ 前缀。
    short_names = {"TZ", "MODEL", "MOCK", "LANG", "HOME"}
    for k, v in os.environ.items():
        up = k.strip().upper()
        if up.startswith("SHE_"):
            # 走 _canon 而不是简单 lower：SHE_TZ 要落到 tz_name，
            # 直接 lower 会得到 "tz" —— 它不是字段名，会掉进 extras
            # 变成"这些配置项不认识（可能拼错了）"，而且不生效。
            env.update(_canon({up[4:]: v}))
        elif up.startswith(("DEEPSEEK_", "TELEGRAM_", "TG_", "OWNER_")):
            env.update(_canon({k: v}))
        elif up in short_names:
            continue                      # 系统自带的短名，一律不认
        elif up in known or up.lower() in known:
            env.update(_canon({k: v}))
    merged.update(env)

    settings = Settings()
    for name, parser in _FIELD_PARSERS.items():
        if name not in merged:
            continue
        raw = merged.pop(name)
        if raw is None or (isinstance(raw, str) and not raw.strip()):
            continue
        try:
            setattr(settings, name, parser(raw))
        except Exception as exc:
            # 以前是静默吞掉：写 SHE_MAX_TOKENS=3000字 这种，值解析不了，
            # 这一项就悄悄退回默认值，界面上看还以为生效了。现在至少喊一声。
            logging.getLogger("engine.config").warning(
                "配置 %s 的值看不懂（%r），用的是默认值 %r：%s",
                name, raw, getattr(settings, name, None), exc)
            continue
    settings.extras = merged
    # 拼错的键会静默掉进 extras，什么也不发生 —— 提醒一句，
    # 免得在 .env 里写了半天以为生效了。
    leftovers = [k for k in merged if k not in _FIELD_PARSERS]
    if leftovers:
        logging.getLogger("engine.config").warning(
            "这些配置项不认识（可能拼错了，没生效）：%s",
            ", ".join(sorted(leftovers)[:8]))

    # 没写 SEED 就读 persona.md 里的底稿
    if not settings.seed.strip() and settings.persona_file.strip():
        p = (ROOT / settings.persona_file)
        try:
            if p.exists():
                raw = p.read_text(encoding="utf-8-sig")
                # 去掉给人看的引用说明行，只把设定本身喂给模型
                lines = [ln for ln in raw.splitlines() if not ln.lstrip().startswith(">")]
                settings.seed = "\n".join(lines).strip()
        except Exception:
            pass

    if resolve_db:
        if force_memory:
            settings.db_path = ":memory:"
        else:
            _resolve_db(settings)
    _validate(settings)
    return settings


def describe(settings: Settings) -> str:
    """把生效配置打印成一行行，方便用户核对（不含密钥明文）。"""
    vision = getattr(settings, "vision_model", "") or "未配置"
    lines = [
        f"  {'模型':<10} {settings.model}{' (mock)' if settings.mock else ''}"
        f"    {'视觉模型':<6} {vision}",
        f"  {'API Key':<10} {'已配置' if settings.api_key else '未配置'}",
        f"  {'Telegram':<10} {'已配置' if settings.bot_token else '未配置'}",
        f"  {'主人 Chat ID':<8} "
        f"{str(settings.owner_chat_id) if settings.owner_chat_id else '首条消息自动绑定'}",
        f"  {'时区':<10} {settings.tz_name} (UTC{settings.utc_offset_hours:+g})",
        f"  {'数据库':<10} {settings.db_path}",
        f"  {'回合管线':<8} {settings.pipeline}",
        f"  {'连发合并窗口':<6} {settings.debounce_min}~{settings.debounce_max}s",
        f"  {'最多拆条':<8} {settings.max_bubbles}",
        f"  {'原话清理':<8} ≤{settings.prune_recent_days:g}天留≥{settings.prune_low_recent:g}，"
        f"≤{settings.prune_old2_days:g}天留≥{settings.prune_low_old:g}，"
        f"更久留≥{settings.prune_low_old2:g}",
        f"  {'心跳':<10} {settings.heartbeat_tick}s",
        f"  {'主动调制':<8} 阈值={settings.reengage_threshold_base:g}-{settings.reengage_threshold_span:g}·W，"
        f"冷却=({settings.reengage_cooldown_max:g}-{settings.reengage_cooldown_span:g}·W)min，"
        f"保险丝 {settings.reengage_hard_cap}/天",
        f"  {'主动软参考':<6} 生分{settings.reengage_ref_early}/熟络{settings.reengage_ref_familiar}"
        f"/亲密{settings.reengage_ref_intimate} 次/天（只提醒不禁止；W=(亲近+舒服+好奇)/3）",
    ]
    return "\n".join(lines)
