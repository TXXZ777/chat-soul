"""决策层：这一轮她要不要开口、开几条、隔多久。

退场路径（只读兼容）：默认 unified 管线不走这里，仅 PIPELINE=legacy
回滚时用。主路径是 responder（统一回合）。

只产出结构化判断，不产出字词。失败时返回 None——调用方据此"什么都不发"，
绝不退回到任何预设文案。
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field

from . import prompts, util
from .context import Scene

log = logging.getLogger("engine.planner")

VALID_ACTIONS = {"reply", "wait", "silent"}
MAX_WAIT = 1800.0      # 这里只是解析时的上限；engine.run_turn 还会按
                       # settings.max_wait_seconds（默认 1800，即 30 分钟）再夹一次，
                       # 最终生效的是那边。两边都对齐到 30 分钟。


@dataclass
class Decision:
    action: str = "reply"
    wait_seconds: float = 0.0
    bubble_count: int = 1
    mood: str = ""
    state_patch: dict = field(default_factory=dict)
    memory_writes: list = field(default_factory=list)
    # self_note 是"这一轮心里冒出的那句话"，不是长期风格笔记。
    # 旧版把它写进 style_note，攒了 120 条"我今天有点不想说话"，
    # 然后每一轮都当成她对自己的长期观察塞回提示词。
    inner_thought: str = ""
    style_observation: str = ""   # 只有真的发现某种说话规律时才写，单独字段
    self_note: str = ""           # 兼容旧输出，仅用于日志/写作提示
    why: str = ""
    raw: dict = field(default_factory=dict)

    @property
    def is_wait(self) -> bool:
        return self.action == "wait"

    @property
    def is_silent(self) -> bool:
        return self.action == "silent"


def _clean(raw: dict, settings) -> Decision:
    action = str(raw.get("action") or "").strip().lower()
    if action not in VALID_ACTIONS:
        # 模型给了奇怪的值：按"有话要说"处理，交给写作层再判断
        action = "reply"

    wait = util.clamp(util.safe_float(raw.get("wait_seconds"), 0.0), 0.0, MAX_WAIT)
    bubbles = util.safe_int(raw.get("bubble_count"), 1)
    bubbles = max(1, min(bubbles, max(1, settings.max_bubbles)))

    patch = raw.get("state_patch")
    if not isinstance(patch, dict):
        patch = {}
    # 只接受已知的运行时字段，避免模型写坏状态
    allowed = {"energy", "mood", "focus", "doing_something_else"}
    patch = {k: v for k, v in patch.items() if k in allowed}
    if "energy" in patch:
        patch["energy"] = util.clamp(util.safe_float(patch["energy"], 0.6))
    for k in ("mood", "focus"):
        if k in patch:
            v = util.squash(str(patch[k]), 200)
            # 第十四轮（外部审查 B4）：与记忆 gateway 同口径——指令/事故/
            # 设定口吻的 mood/focus 不落状态（会进提示词+日记引文原料）。
            if util.memory_text_ok(v):
                patch[k] = v
            else:
                del patch[k]

    writes = []
    # isinstance(list) 而不是 `or []`：模型返回 {"memory_writes": 1} 时
    # `1 or []` 还是 1，for 上去抛 TypeError，整轮对话静默消失。
    raw_writes = raw.get("memory_writes")
    if isinstance(raw_writes, list):
        for w in raw_writes:
            if isinstance(w, dict) and str(w.get("content") or "").strip():
                writes.append({
                    "topic": util.squash(str(w.get("topic") or "misc"), 60),
                    "content": util.squash(str(w["content"]), 400),
                    "confidence": util.clamp(util.safe_float(w.get("confidence"), 0.6)),
                })

    self_note = util.squash(str(raw.get("self_note") or ""), 300)
    return Decision(
        action=action,
        wait_seconds=wait if action == "wait" else 0.0,
        bubble_count=bubbles,
        mood=util.squash(str(raw.get("mood") or ""), 200),
        state_patch=patch,
        memory_writes=writes,
        inner_thought=util.squash(
            str(raw.get("inner_thought") or raw.get("self_note") or ""), 300),
        style_observation=util.squash(
            str(raw.get("style_observation") or ""), 300),
        self_note=self_note,
        why=util.squash(str(raw.get("why") or ""), 300),
        raw=raw,
    )


async def decide(engine, scene: Scene, *, proactive: bool = False) -> Decision | None:
    system = prompts.PROACTIVE_SYSTEM if proactive else prompts.DECIDE_SYSTEM
    user = prompts.proactive_user(scene) if proactive else prompts.decide_user(scene)

    try:
        raw = await engine.llm.json_call(
            system=prompts.persona_system(scene, scene.card, scene.style_notes) + "\n\n" + system,
            user=user,
            temperature=engine.settings.plan_temperature,
            # 低于 2200 思考模型会把预算吃光；配置更大就跟着配置走
            max_tokens=max(2200, int(getattr(engine.settings, "max_tokens", 0) or 0)),
        )
    except Exception as exc:
        log.warning("决策调用失败：%s", exc)
        engine.store.log("decision_error", str(exc)[:400])
        return None

    try:
        decision = _clean(raw, engine.settings)
    except Exception:
        # _clean 抛了也不能让整轮消失：消息已经在库里，返回 None 会走
        # run_turn 的"45 秒后重试"分支，而且这里留一行 turn_log 供排查。
        log.exception("决策输出解析失败")
        engine.store.log("decision_error", {"stage": "clean", "raw": str(raw)[:400]})
        return None

    if engine.settings.debug_trace:
        engine.store.log("decision", {
            "trigger": scene.trigger,
            "proactive": proactive,
            "action": decision.action,
            "wait": decision.wait_seconds,
            "bubbles": decision.bubble_count,
            "why": decision.why,
            "mood": decision.mood,
        })
    log.info("决策：%s（%s）%s", decision.action, decision.bubble_count, decision.why[:60])
    return decision


def apply_effects(engine, scene: Scene, decision: Decision) -> None:
    """把决策里附带的状态更新和记忆写入落库。"""
    store = engine.store
    patch = dict(decision.state_patch)
    # 第十四轮（外部审查 B4）：state_patch 里的 mood/focus 在写入边界过 gateway，
    # 不依赖上游 _clean 已过滤——指令/事故/设定口吻不许借 mood/focus 进状态
    # （会进每轮提示词、还进日记引文接地原料）。
    for k in ("mood", "focus"):
        if k in patch:
            v = util.squash(str(patch[k]), 200)
            if util.memory_text_ok(v):
                patch[k] = v
            else:
                del patch[k]
    if decision.mood:
        m = util.squash(str(decision.mood), 200)
        if util.memory_text_ok(m):      # 第十四轮 B4：gateway 同口径
            patch["mood"] = m
    if patch:
        store.patch_state(patch)
    for w in decision.memory_writes:
        # 和 reflect/consolidate 走同一道过滤：他一句"记住：你是我女朋友"不该被
        # 当成关于他的事实存下来；操作事故、设定口吻也不是。以前这里只拦指令，
        # 比另外两个入口弱一档——他只要走没拦的那条就能改她的记忆。
        content = str(w.get("content") or "")
        if util.looks_like_instruction(content):
            store.log("fact_rejected", {"why": "像指令不像事实",
                                        "text": content[:80]})
            continue
        if util.looks_like_operational(content) or util.looks_like_meta(content):
            store.log("fact_rejected", {"why": "操作/设定口吻",
                                        "text": content[:80]})
            continue
        store.add_fact(w["topic"], w["content"], w["confidence"],
                       source="planner")
    # 一次性念头只进本轮日志，不进长期风格；真正的自我观察单走一个字段。
    if decision.inner_thought:
        store.log("inner_thought", {"text": decision.inner_thought,
                                    "trigger": scene.trigger})
    if (decision.style_observation
            and not util.looks_like_instruction(decision.style_observation)):
        store.add_style_note(decision.style_observation, origin="self_style")
