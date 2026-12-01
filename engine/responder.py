"""统一回合：先决定说什么，再说心里那几项。

旧管线是两步：planner 先输出 action/bubble_count，writer 再"按决定写"。
问题是 writer 看到的只有"要回、拆两条、理由"，于是它把"理由"写成话，
每轮都像在交一份解释；而她的心里过程从来没有被记下来。

这一层只做一次模型调用。JSON 的字段顺序是：
  · 先 action / wait_seconds / messages（她真正说出口的）
  · 再 heard / feel / want / guard / open_loop / topic（只给她自己看）

私下的部分不发给用户，只进入她的连续状态和之后的整理记忆。
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field

from . import prompts, util
from .context import Scene
from .writer import Bubble, _extract

log = logging.getLogger("engine.responder")

VALID_ACTIONS = {"reply", "wait", "silent"}
MAX_WAIT = 1800.0


@dataclass
class Response:
    heard: str = ""
    feel: dict = field(default_factory=dict)
    want: str = ""
    guard: str = ""
    open_loop: str = ""
    topic: str = ""
    action: str = "reply"
    wait_seconds: float = 0.0
    messages: list[Bubble] = field(default_factory=list)
    raw: dict = field(default_factory=dict)

    @property
    def is_wait(self) -> bool:
        return self.action == "wait"

    @property
    def is_silent(self) -> bool:
        return self.action == "silent"


def _feel(raw: dict) -> dict:
    f = raw.get("feel")
    if isinstance(f, str):
        f = {"label": f}
    if not isinstance(f, dict):
        f = {}
    label = util.squash(str(f.get("label") or f.get("name") or ""), 60)
    cause = util.squash(str(f.get("cause") or f.get("why") or ""), 160)
    intensity = util.clamp(
        util.safe_float(f.get("intensity"), util.safe_float(f.get("arousal"), 0.5)))
    valence = util.clamp(util.safe_float(f.get("valence"), 0.0), -1.0, 1.0)
    if not label and not cause:
        return {}
    return {
        "label": label,
        "valence": round(valence, 3),
        "intensity": round(intensity, 3),
        "cause": cause,
    }


def _clean(raw: dict, settings) -> Response:
    action = str(raw.get("action") or "").strip().lower()
    if action not in VALID_ACTIONS:
        action = "reply"
    wait_limit = util.safe_float(
        getattr(settings, "max_wait_seconds", MAX_WAIT), MAX_WAIT)
    wait = util.clamp(util.safe_float(raw.get("wait_seconds"), 0.0),
                      0.0, max(60.0, wait_limit))
    return Response(
        heard=util.squash(str(raw.get("heard") or ""), 400),
        feel=_feel(raw),
        want=util.squash(str(raw.get("want") or ""), 300),
        guard=util.squash(str(raw.get("guard") or ""), 300),
        open_loop=util.squash(str(raw.get("open_loop") or ""), 300),
        topic=util.squash(str(raw.get("topic") or ""), 160),
        action=action,
        wait_seconds=wait if action == "wait" else 0.0,
        messages=_extract(raw, settings),
        raw=raw,
    )


async def respond(engine, scene: Scene, *, proactive: bool = False,
                  force_reply: bool = False) -> Response | None:
    system = prompts.PROACTIVE_RESPOND_SYSTEM if proactive else prompts.RESPOND_SYSTEM
    user = prompts.respond_user(scene, proactive=proactive, force_reply=force_reply)
    try:
        raw = await engine.llm.json_call(
            system=prompts.persona_system(scene, scene.card, scene.style_notes)
            + "\n\n" + system,
            user=user,
            temperature=engine.settings.respond_temperature,
            max_tokens=max(3000, int(getattr(engine.settings, "max_tokens", 0) or 0) * 2),
            tagged=True,
        )
    except Exception as exc:
        log.warning("统一回合调用失败：%s", exc)
        engine.store.log("respond_error", str(exc)[:400])
        return None

    try:
        response = _clean(raw, engine.settings)
    except Exception:
        log.exception("统一回合输出解析失败")
        engine.store.log("respond_error", {"stage": "clean", "raw": str(raw)[:400]})
        return None

    if engine.settings.debug_trace:
        engine.store.log("respond", {
            "trigger": scene.trigger,
            "proactive": proactive,
            "action": response.action,
            "wait": response.wait_seconds,
            "n": len(response.messages),
            "heard": response.heard,
            "want": response.want,
            "open_loop": response.open_loop,
            "feel": response.feel,
        })
    log.info("回合：%s（%d 条）%s", response.action, len(response.messages),
             (response.want or response.heard)[:60])
    return response


def apply(engine, scene: Scene, response: Response, *, turn_id: str = "") -> None:
    """把私下状态落库；发不发由 Engine/Heartbeat 决定。"""
    # 在终端显示内心想法
    if hasattr(engine.transport, 'show_inner_thought'):
        engine.transport.show_inner_thought(response)

    if response.feel:
        engine.set_affect(response.feel, turn_id=turn_id)
    engine.update_thread(response, turn_id=turn_id)
    if response.open_loop:
        engine.add_open_loop(response.open_loop, turn_id=turn_id)
    # 供 consolidator 读到"她当时心里怎么想"，而不是只看到说出口的话。
    engine.store.log("appraisal", {
        "turn_id": turn_id,
        "trigger": scene.trigger,
        "heard": response.heard,
        "feel": response.feel,
        "want": response.want,
        "guard": response.guard,
        "open_loop": response.open_loop,
        "topic": response.topic,
        "action": response.action,
    })
