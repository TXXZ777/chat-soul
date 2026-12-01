"""场景（Scene）：把数据库里的散装状态拼成"她此刻的处境"。

Scene 只承载事实——现在几点、我在干什么、手机在不在手边、
他上一条消息是多久以前、我们认识多久、我都记得他什么。
它不包含任何一句话该怎么说。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from . import util


@dataclass
class Scene:
    now_ts: float
    clock: str
    date_str: str
    weekday: str

    card: dict
    style_notes: list[str] = field(default_factory=list)
    user_model: dict = field(default_factory=dict)
    user_model_text: str = ""      # 按预算渲染好的设定（超了按顶层键整组让位，不剪半句）
    user_model_prev: str = ""      # 上一版画像的一行摘要：她会记得自己变过
    relationship: dict = field(default_factory=dict)
    facts: list[dict] = field(default_factory=list)
    open_questions: list[dict] = field(default_factory=list)  # 还没弄明白、不能当结论的事
    highlights: list[dict] = field(default_factory=list)  # 他亲口说过、分量最重的话
    episodes: list[str] = field(default_factory=list)
    journals: dict = field(default_factory=dict)  # 记忆金字塔：diaries/weekly/arcs
    recent: list[dict] = field(default_factory=list)
    late_catchup: list[dict] = field(default_factory=list)  # 断线补漏的旧消息（只展示）
    recent_limit: int = 0          # 0 = 单日全读不切条；>0 = 显式切条（控制台/离线测试）

    # 连续心理状态：不是每轮重置的"心情标签"，而是会随时间和新刺激变化的底色
    affect: dict = field(default_factory=dict)       # label / valence / arousal / intensity / cause
    thread: dict = field(default_factory=dict)       # 刚才说到哪、她心里想接什么
    thread_spoken: bool = True                       # 这个"话题"是否真的说出口过（38轮）
    rollover: float = 4.0                            # 日界小时（45轮：时间戳按引擎日界算）
    open_loops: list[dict] = field(default_factory=list)  # 还没放下的事
    pending_speech: list[dict] = field(default_factory=list)  # 已决定但还没发出去的气泡

    block: dict | None = None
    next_block: dict | None = None
    past_blocks: list[dict] = field(default_factory=list)
    day_intent: str = ""
    state: dict = field(default_factory=dict)
    events: list[dict] = field(default_factory=list)

    trigger: str = "user"                 # user | delayed | heartbeat | first
    burst: list[str] = field(default_factory=list)
    # 第十四轮（外部审查 A1）：delayed 回合的挂起原因（wait/retry/throttle/
    # rearm/catchup）。"接着你自己刚才的话"提示只认 wait——原来用 burst 空否
    # 判断，恰好反了：真 wait 续跑 burst 非空（漏渲染），重试/限流/自愈 burst
    # 空（误渲染"你刚说了等会儿"）。由 run_turn 从 pending_reason 透传。
    resume_reason: str = ""
    unseen_for: float = 0.0               # 用户最后一条消息距今多久（秒）
    her_last_speech_gap: float | None = None  # 她上次开口距今（秒）
    unanswered: bool = False              # 他最后一条还没被接
    unanswered_for: float = 0.0

    # 关系新鲜度：认识多少天
    known_days: float = 0.0
    # 第十六轮：主动/再开口的状态透传（引擎给客观数据，模型自决分寸）。
    reply_gaps: list[float] = field(default_factory=list)  # 最近"她发→他回"间隔样本(秒)
    reply_gap_median: float | None = None   # 回复间隔中位数（模型据此判秒回/居中/慢回）
    proactive_n: int = 0                    # 今天已主动开口次数
    ignored_m: int = 0                      # 最近连续没被回复次数
    rel_stage: str = ""                     # 关系阶段：生分期/熟络期/亲密期
    soft_ref: int = 0                       # 该阶段软参考（次/天，只提醒不禁止）
    over_ref: bool = False                  # 是否已超软参考（超了注入提醒）
    open_topic: str = ""                    # 她抛出还没被接的话题/提问
    # 本地时区对象，只用于把时间戳格式化成钟点
    tzi: Any = None

    @property
    def activity(self) -> str:
        b = self.block or {}
        return str(b.get("activity") or self.state.get("focus") or "")

    @property
    def energy(self) -> float:
        return util.clamp(util.safe_float(self.state.get("energy"), 0.6))

    @property
    def affinity(self) -> float:
        rel = self.relationship or {}
        raw = rel.get("亲近", rel.get("affinity"))
        return util.clamp(util.safe_float(raw, 0.3))

    @property
    def closeness(self) -> float:
        """五个读数合成的"她此刻有多想靠近他"，只给冲动值当软权重用。

        不是权限，也不决定她能不能说什么；只是让主动开口的冲动
        随着亲近、信任、舒服、熟悉、好奇一起慢慢变重。
        """
        rel = self.relationship or {}
        weights = {"亲近": 0.35, "信任": 0.25, "舒服": 0.20,
                   "熟悉": 0.15, "好奇": 0.05}
        total = 0.0
        for key, w in weights.items():
            total += w * util.clamp(util.safe_float(rel.get(key), 0.3))
        return util.clamp(total)


def user_model_digest(model: dict, limit: int = 1600) -> str:
    if not model:
        return ""
    text = _flatten(model)
    if len(text) <= limit:
        return text
    # 第三十五轮（新眼睛【2】）：原来 text[:head]+text[-tail:] 是字符切片，
    # 边界字段被剪半句、中间整组认识静默消失——踩"不丢中段"红线。
    # 改按顶层键**整组让位**：保头（骨架上位词）也保尾（最近修订），
    # 中间整组丢、留标记；单组自身超预算时整组保留（同单条超长消息口径）。
    blocks = [_flatten({k: v}) for k, v in model.items()]
    blocks = [b for b in blocks if b]
    if not blocks:
        return ""
    head_budget = int(limit * 0.55)
    head_blocks: list[str] = []
    used = 0
    for b in blocks:
        if used + len(b) + 1 <= head_budget:
            head_blocks.append(b)
            used += len(b) + 1
        else:
            break
    tail_blocks: list[str] = []
    used_t = 0
    tail_budget = max(0, limit - used - 24)
    for b in reversed(blocks[len(head_blocks):]):
        if used_t + len(b) + 1 <= tail_budget:
            tail_blocks.insert(0, b)
            used_t += len(b) + 1
        else:
            break
    if not head_blocks and not tail_blocks:
        return blocks[-1]          # 单组超预算：整组保真，不剪
    mid = len(blocks) - len(head_blocks) - len(tail_blocks)
    parts = list(head_blocks)
    if mid > 0:
        parts.append(f"…（中间略过 {mid} 组认识）…")
    parts.extend(tail_blocks)
    return "\n".join(parts)


def _flatten(obj: Any, depth: int = 0) -> str:
    """把用户画像压成可读的一行行，省 token。"""
    pad = "  " * depth
    if isinstance(obj, dict):
        parts = []
        for k, v in obj.items():
            if isinstance(v, (dict, list)):
                inner = _flatten(v, depth + 1)
                if inner:
                    parts.append(f"{pad}{k}:\n{inner}")
            elif v not in (None, "", [], {}):
                parts.append(f"{pad}{k}: {v}")
        return "\n".join(parts)
    if isinstance(obj, list):
        return "\n".join(f"{pad}- {_flatten(i, 0) if isinstance(i, (dict, list)) else i}" for i in obj)
    return f"{pad}{obj}"
