"""本地终端模式：不开 Telegram 也能验她的性格与作息。

你在下面打字就是"他"；她的回复会带着打字间隔冒出来。
后台心跳照常在跑，所以她会自己开口。
"""

from __future__ import annotations

import asyncio
import sys
import threading
import uuid

from . import memory, planner, responder, util, writer
from .config import describe
from .engine import COMMANDS


class ConsoleTransport:
    async def send(self, text: str) -> None:
        print(f"\n\033[36m她\033[0m  {text}\n", flush=True)

    async def typing(self) -> None:
        return None

    def show_inner_thought(self, response) -> None:
        """显示她的内心想法"""
        if not response:
            return

        parts = []
        if response.heard:
            parts.append(f"💬 听到：{response.heard}")
        if response.feel and isinstance(response.feel, dict):
            feel_label = response.feel.get("label", "")
            feel_cause = response.feel.get("cause", "")
            if feel_label:
                parts.append(f"❤️  感受：{feel_label}" + (f" ({feel_cause})" if feel_cause else ""))
        if response.want:
            parts.append(f"💭 想法：{response.want}")
        if response.guard:
            parts.append(f"⚠️  顾虑：{response.guard}")
        if response.open_loop:
            parts.append(f"🔄 未完：{response.open_loop}")

        if parts:
            print("\033[90m" + "=" * 60 + "\033[0m", flush=True)
            for p in parts:
                print(f"\033[90m  {p}\033[0m", flush=True)
            print("\033[90m" + "=" * 60 + "\033[0m", flush=True)


def _p(line: str = "") -> None:
    print(line, flush=True)


# 输入线程 → 主协程的队列。专用 daemon 线程读 stdin（B6）：
# 以前用默认 executor，那个线程不可取消，Ctrl+C 后 asyncio.run() 会卡在
# shutdown_default_executor() 里等 readline() 返回，只能 os._exit 硬退，
# 绕过 finally、LLM 关闭和 Ollama 卸载。现在主协程等的是队列——可取消，
# 输入线程是 daemon，进程退出不用等它。
_INPUT_Q: asyncio.Queue | None = None


def _pump_stdin(loop: asyncio.AbstractEventLoop, q: asyncio.Queue) -> None:
    while True:
        try:
            line = sys.stdin.readline()
        except Exception:
            line = ""
        try:
            loop.call_soon_threadsafe(q.put_nowait, line)
        except RuntimeError:
            return          # 事件循环已关：进程在收尾，线程自己退
        if line == "":      # EOF：送一个空串让主循环 break，不再读
            return


async def _readline(prompt: str) -> str:
    """读一行输入。

    专用 daemon 线程 + sys.stdin.readline：IME 正常（中文能打、候选框能出），
    主协程等队列而不是等线程，Ctrl+C 的 CancelledError 能正常抛进来。
    EOF 返回空串 ""（readline 到 EOF 不抛 EOFError），调用方要 break。
    """
    global _INPUT_Q
    loop = asyncio.get_running_loop()
    if _INPUT_Q is None:
        _INPUT_Q = asyncio.Queue()
        threading.Thread(target=_pump_stdin, args=(loop, _INPUT_Q),
                         daemon=True, name="console-stdin").start()
    print(prompt, end="", flush=True)
    return await _INPUT_Q.get()


async def run_console(engine) -> None:
    settings = engine.settings
    _p("=" * 62)
    _p("本地对话模式（不经过 Telegram）")
    if settings.mock:
        _p("!! 当前是离线假模型：她的回复都是占位文本，只用来验证流程。")
        _p("   填上 DEEPSEEK_API_KEY 之后，说话的就是真人了。")
    _p(describe(settings))
    _p("-" * 62)
    _p("命令：/state  /day  /tick  /force  /log  /quit")
    _p("静默控制（独立模式）：/pause  /resume  /clearq  /status")
    _p("=" * 62)

    # B9：观察者（QQ 在线）不跑后台心跳/outbox，避免跨进程写 state 互相覆盖。
    await engine.boot(seed=settings.seed, hint=settings.hint,
                      background=engine.standalone)

    while engine.running:
        try:
            raw = await _readline("\n\033[33m你\033[0m   ")
        except (EOFError, KeyboardInterrupt, asyncio.CancelledError):
            # Ctrl+C 时抛进协程的是 CancelledError（不是 KeyboardInterrupt），
            # 只接后者的话这个循环不会退出，后面的 shutdown 也跳过。
            break
        if raw == "":
            # EOF（管道输入结束 / 终端关了）：readline 返回空串不抛异常，
            # 不 break 的话会一直打印提示符高速空转（B6）。
            break
        line = raw.strip()
        if not line:
            continue

        if line.startswith("/"):
            cmd = line.split()[0].lower()
            if cmd in {"/quit", "/exit", "/q"}:
                break
            if cmd == "/state":
                scene = memory.assemble(engine, trigger="heartbeat")
                _p(_dump_scene(scene))
                continue
            if cmd == "/day":
                plan = engine.store.schedule(engine.schedule.day())
                _p(_dump_day(plan))
                continue
            if cmd == "/tick":
                if not engine.standalone:
                    _p("（观察者模式：QQ 在线，不跑心跳）")
                    continue
                await engine.heartbeat.tick()
                _p("（已跑一次心跳）")
                continue
            if cmd == "/force":
                if not engine.standalone:
                    _p("（观察者模式：QQ 在线，不主动开口）")
                    continue
                await _force_proactive(engine)
                continue
            if cmd == "/log":
                for row in engine.store.recent_logs(20):
                    _p(f"{util.clock_str(row['ts'], engine.tzi)} [{row['kind']}] {row['note']}")
                continue
            if cmd in COMMANDS:
                if engine.standalone:
                    await engine.handle_command(line, None)
                else:
                    _p("（观察者模式：请在正在运行的聊天通道中执行）")
                continue
            _p("（未知命令）")
            continue

        if not engine.standalone:
            # B9/A1：观察者只读，不把他这句话抢来终端里回（QQ 才是正主）。
            _p("（观察者模式：QQ 在线，本终端不回复；去 QQ 里聊）")
            continue
        await engine.on_user_text(line)

    # shutdown 只由 app.cmd_console 的 finally 负责（B6）：这里再调一次
    # 就是重复收尾。A12 之后 shutdown 幂等，但职责还是收在一处。
    _p("已退出。")


async def _force_proactive(engine) -> None:
    scene = memory.assemble(engine, trigger="heartbeat")
    if str(getattr(engine.settings, "pipeline", "legacy")).lower() == "unified":
        response = await responder.respond(engine, scene, proactive=True)
        if response is None:
            _p("（模型没有回应）")
            return
        responder.apply(engine, scene, response)
        if response.is_silent:
            _p(f"（她选择不说话：{response.want or response.heard}）")
            return
        if response.is_wait:
            _p(f"（她说等 {response.wait_seconds:.0f} 秒："
               f"{response.want or response.heard}）")
            return
        if not response.messages:
            _p("（她决定开口，但没有写出内容）")
            return
        # C10：/force 的主动气泡也要带 turn_id 和主动 TTL。没有 turn_id，
        # 送达时的冷却/每日计数/ignored streak 都不会提交（_commit_said
        # 认 turn_id），她可以紧接着再主动一次；TTL 与心跳主动同口径。
        engine.outbox.enqueue_bubbles(
            response.messages, kind="proactive", ttl=1500.0,
            turn_id=uuid.uuid4().hex[:12])
        engine.note_turn()
        engine.maybe_consolidate()
        _p(f"（已排入 {len(response.messages)} 条，"
           f"她心里想的是：{response.want or response.heard}）")
        return

    decision = await planner.decide(engine, scene, proactive=True)
    if decision is None:
        _p("（模型没有回应）")
        return
    planner.apply_effects(engine, scene, decision)
    if decision.is_silent:
        _p(f"（她选择不说话：{decision.why}）")
        return
    if decision.is_wait:
        _p(f"（她说等 {decision.wait_seconds:.0f} 秒：{decision.why}）")
        return
    bubbles = await writer.write(engine, scene, decision)
    if not bubbles:
        _p("（写作层返回空）")
        return
    engine.outbox.enqueue_bubbles(
        bubbles, kind="proactive", ttl=1500.0, turn_id=uuid.uuid4().hex[:12])
    _p(f"（已排入 {len(bubbles)} 条，理由：{decision.why}）")


def _dump_scene(scene) -> str:
    from . import prompts

    head = [
        "-" * 62,
        f"时间      {scene.date_str} {scene.weekday} {scene.clock}",
        f"在做      {scene.activity or '（无）'}",
        f"体力      {scene.energy:.2f}   心情 {scene.state.get('mood', '')}",
        f"亲密      {scene.affinity:.2f}   认识 {scene.known_days:.0f} 天",
        f"未回      {scene.unanswered}   {scene.unanswered_for:.0f}s",
        f"待发      {scene.state.get('pending_turn_at') and '有延迟任务' or '无'}",
        "-" * 62,
    ]
    return "\n".join(head) + "\n" + prompts.render_scene(scene)[:1800]


def _dump_day(plan: dict) -> str:
    if not plan:
        return "（今天还没有安排）"
    lines = [f"基调：{plan.get('intent', '')}    起 {plan.get('wake')} – 睡 {plan.get('sleep')}", ""]
    for b in plan.get("blocks") or []:
        lines.append(
            f"{b.get('start')}-{b.get('end')}  {b.get('activity')}  {b.get('place', '')}"
            + (f"   （{b.get('note')}）" if b.get("note") else "")
        )
    if plan.get("beats"):
        lines.append("")
        for beat in plan["beats"]:
            lines.append(f"  ~{beat.get('at')} {beat.get('text')}")
    return "\n".join(lines)
