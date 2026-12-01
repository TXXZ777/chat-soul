"""写作层：把"要回"变成真的要发出去的几行字。

退场路径（只读兼容）：默认 unified 管线不走这里，仅 PIPELINE=legacy
回滚时用。主路径是 responder（统一回合）。

这一层是唯一产出用户可见文本的地方，它的输入是人格卡 + 处境 + 上一步的决定。
如果模型返回空，我们就什么都不发——不存在兜底文案。
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from difflib import SequenceMatcher

from . import prompts, util
from .context import Scene
from .planner import Decision

log = logging.getLogger("engine.writer")

GAP_HINT_TO_SECONDS = {
    "short": (0.8, 2.2),
    "medium": (2.5, 7.0),
    "long": (8.0, 26.0),
}

# 模型偶尔会把 JSON 的字段名或枚举值当成一条消息塞进 messages 里 —— 那不是话。
# 实测出现过：mood、gap_hint、short（2026-10-24 易依赖测试、10-26 真实对话 16:59）。
# 只做"整条完全等于"的匹配，所以"今天 mood 不太好"这种正常句子不会被误杀。
_FIELD_NOISE = {
    "text", "content", "messages", "items", "reply", "bubble", "bubbles",
    "mood", "gap", "gap_hint", "state_patch", "self_note", "why",
    "thinking", "think", "reasoning",
    "heard", "feel", "want", "guard", "open_loop", "topic",
    "action", "wait_seconds",
    "short", "medium", "long",
}


@dataclass
class Bubble:
    text: str
    gap: str = "short"


def _extract(raw: dict, settings) -> list[Bubble]:
    items = raw.get("messages")
    if items is None:
        items = raw.get("items")
    if isinstance(items, str):
        items = [items]
    if isinstance(items, dict):
        # {"messages": {"text": "…"}} —— 一个对象而不是数组。
        # 以前这里会走到下面的 single 分支，而 single 只认 text/reply，
        # 于是整轮静默无回复（她看起来像没听见）。
        items = [items]
    if not isinstance(items, list):
        # 有些模型会直接给一个 text 字段
        single = raw.get("text") or raw.get("reply")
        items = [single] if isinstance(single, str) else []

    out: list[Bubble] = []
    for it in items:
        if isinstance(it, str):
            text, gap = it, "short"
        elif isinstance(it, dict):
            text = it.get("text") or it.get("content") or ""
            gap = str(it.get("gap_hint") or it.get("gap") or "short").lower()
        else:
            continue
        text = str(text).strip()
        if not text:
            continue
        if gap not in GAP_HINT_TO_SECONDS:
            gap = "short"
        # 去掉模型偶尔包上的整体引号
        if len(text) > 2 and text[0] == text[-1] and text[0] in "\"“”":
            text = text[1:-1].strip()
        if not text:
            continue
        # 只有"她明确按了回车"才拆成新气泡。句号不再拆——一句话里有两三个
        # 句号是正常的，机械地按句号切会把她的语气切成电报。
        # 第三十九轮（作者要求）：长段落也**不切**——她写小作文就整段发。
        # 以前 >160 字会被硬切（提示词禁句号→常从词中间劈开），已删除；
        # 真要超 QQ 单条上限（约4500字）由发送层 _send_chunks 按 API 边界处理。
        pieces: list[str] = []
        for line in text.split("\n"):
            line = line.strip()
            if not line:
                continue
            pieces.append(line)
        for i, piece in enumerate(pieces):
            # 字段名 / 枚举值不是话，丢掉
            if piece.lower().strip(":：") in _FIELD_NOISE:
                log.warning("丢掉一条把字段名当消息的输出：%r", piece)
                continue
            out.append(Bubble(text=piece, gap=gap if i == 0 else "short"))

    # 重复的气泡去掉：和**所有已保留的前项**比，不只比相邻——模型确实会
    # 绕回去把第一句再说一遍，"A、B、A"只发 A、B 两条。
    # 短句（<6 字）只判精确重复、不算相似度（短串相似度不可靠）：
    # 连发两个相同的"嗯"当故障去掉，"嗯""好"这种不同的短句互不影响。
    deduped: list[Bubble] = []
    for b in out:
        # 第二十五轮（【4】）：0.85 会把"去医院/去医院复查"这种带新增信息的补充句
        # 当重复吃掉。收紧到"完全相同 或 ≥0.95 近乎 identical"，补充句保留；
        # 去重是防模型复读有意加的，不撤只收紧，且命中留痕不再静默。
        dup = any(
            b.text == x.text
            or (len(b.text) >= 6 and len(x.text) >= 6
                and SequenceMatcher(None, b.text, x.text).ratio() >= 0.95)
            for x in deduped
        )
        if dup:
            log.info("气泡去重（复读/近乎相同）：%r", b.text[:40])
            continue
        deduped.append(b)

    # 条数不在这里卡：决策层 bubble_count 定节奏，换行拆出来的是语音习惯（一句一条），
    # 再截一刀就变成"话被切掉"。max_bubbles 只是极高保险丝（默认 99），防模型抽风
    # 一次吐几十条刷屏——人格正常的三四条永远碰不到它。真熔断才截断并留痕。
    limit = max(1, settings.max_bubbles)
    if len(deduped) > limit:
        log.warning("气泡数 %d 超保险丝 %d，截断（模型可能抽风刷屏）", len(deduped), limit)
        return deduped[:limit]
    return deduped


async def write(engine, scene: Scene, decision: Decision) -> list[Bubble]:
    try:
        raw = await engine.llm.json_call(
            system=prompts.persona_system(scene, scene.card, scene.style_notes) + "\n\n" + prompts.SPEAK_SYSTEM,
            user=prompts.speak_user(scene, {
                "bubble_count": decision.bubble_count,
                "mood": decision.mood,
                "inner_thought": decision.inner_thought,
            }),
            temperature=engine.settings.temperature,
            max_tokens=max(2000, engine.settings.max_tokens * 2),
        )
    except Exception as exc:
        log.warning("写作调用失败：%s", exc)
        engine.store.log("write_error", str(exc)[:400])
        return []

    bubbles = _extract(raw, engine.settings)
    if not bubbles:
        engine.store.log("write_empty", {"raw": util.squash(str(raw), 300)})
        return []

    mood = str(raw.get("mood") or "").strip()
    if mood:
        mood = util.squash(mood, 200)
        # 第十四轮（外部审查 B4）：与记忆 gateway 同口径过滤。
        if util.memory_text_ok(mood):
            engine.store.patch_state({"mood": mood})

    if engine.settings.debug_trace:
        engine.store.log("write", {"n": len(bubbles), "chars": sum(len(b.text) for b in bubbles)})
    return bubbles


def bubble_gaps(engine, bubbles: list[Bubble]) -> list[float]:
    """第一条立即（由 typing 时长兜底），后续按 gap_hint 采样。"""
    rng = engine.rng
    gaps: list[float] = [0.0]
    for b in bubbles[1:]:
        gaps.append(util.jitter(rng, GAP_HINT_TO_SECONDS.get(b.gap, GAP_HINT_TO_SECONDS["short"])))
    return gaps
