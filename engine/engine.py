"""引擎核心：把输入合并成一轮、决定回不回、交给出口队列。

她没有"忙所以没看到"这种事——消息收到就一定处理。
日程只影响她此刻是什么状态、说话什么味道，不决定她能不能看见你。
看不看得见是引擎的事，回不回是她的事。
"""

from __future__ import annotations

import asyncio
import logging
import random
import time
import uuid

from . import journal, memory, persona, planner, reflect, responder, util, weight, writer
from .heartbeat import Heartbeat, OutboxPump
from .outbox import Outbox
from .schedule import LifeSchedule

log = logging.getLogger("engine.core")

MAX_BUFFER = 20

# 连续短重试都拿不到模型输出之后，隔多久再自己试一轮。
# 不能就此不排：heartbeat 里"他还有一句没被接"的闸门会把每一拍都挡回去，
# 模型恢复了也不会回来，非得他再发一条（线上 13 天撞了 3 次）。
#
# 代价是刻意接受的：放弃分支把计数归零，所以不会退避，key 彻底失效时
# 会一直按"600 秒 + 两轮 45 秒 ≈ 11 分钟一轮、每轮 3 次调用"重试下去
# （一整晚约 150 次失败调用 + 同样多的 llm_giveup 日志）。陪伴型产品里
# "她永远会回来接你那句话"比省这点调用重要。要换成"连败 N 轮退到 1 小时"
# 是另一条策略，改这里之前先想清楚是不是还想让她"自己回来"。
GIVE_UP_RETRY_SECONDS = 600.0


def _state_text(v, limit: int) -> str:
    """运行时私有状态（affect/thread/open_loops）的写入边界 gateway。

    第十五轮（外部审查 A4）：这些字段每轮渲染进提示词，比事实更直接影响
    行为——指令/事故/设定口吻不许借道（与 mood/fact 同一口径 memory_text_ok）。
    """
    s = util.squash(str(v or ""), limit)
    return s if util.memory_text_ok(s) else ""

# 她能识别的命令。**只在这一个地方定义**：以前 telegram.py 里另有一份
# KNOWN_COMMANDS，两份迟早会漂 —— 结果 /reset 漏在白名单外，
# 他发 /reset 会被当成聊天内容，她还可能回一句。
COMMANDS = {"/pause", "/stop", "/resume", "/start", "/status", "/state", "/clearq"}


class Engine:
    def __init__(self, settings, store, llm, transport, tzi):
        self.settings = settings
        self.store = store
        self.llm = llm
        self.transport = transport
        self.tzi = tzi
        # standalone=False（观察者）：不回收在途、不补接未接、不主动开口。
        # console 与 QQ 同开一个库时，console 拿不到实例锁就降为观察者，
        # 避免误回收 QQ 正在发的气泡、抢走他在 QQ 里的未接消息（审查 A1）。
        self.standalone = True
        try:
            store.set_timezone(tzi, getattr(settings, "day_rollover_hour", 4.0))
        except Exception:
            pass

        self.rng = random.Random()
        self.schedule = LifeSchedule(store, settings, tzi)
        self.outbox = Outbox(self)
        self.heartbeat = Heartbeat(self)
        self.pump = OutboxPump(self)

        self.running = True
        self._closed = False    # shutdown 幂等标记（console/app 可能各调一次）
        # 后台任务的引用（asyncio 要求自己持有，否则可能被 GC）
        self._bg: set[asyncio.Task] = set()
        # 这一轮是否已经进到 run_turn 里（在等模型）。
        # 用计数不用布尔：重叠回合时布尔会被先结束的那个清掉。
        self._turn_running = 0
        self.card: dict = {}
        self.owner_chat_id: int | None = settings.owner_chat_id

        self.turn_lock = asyncio.Lock()
        # compact 专用锁（B3）：反思/整理/心跳都会触发压缩，不能各压各的。
        self._compact_lock = asyncio.Lock()
        self._buffer: list[str] = []
        self._debounce: asyncio.Task | None = None
        self._tasks: list[asyncio.Task] = []
        # 对方"正在输入"的状态。NapCat 会推 notice，onebot 那边调 note_typing。
        # 有这个信号就不用靠"多久没新消息"猜他打完没。
        self._typing_until: float = 0.0
        self._typing_rearms: int = 0

        # 同一轮输入被重复触发时的保险。22:21 那次不是 outbox 重发，
        # 是两次空 burst 的 run_turn 都在回答上一句；这里记下签名的指纹。
        self._last_turn_sig: tuple | None = None
        self._last_turn_at: float = 0.0
        # 第二十二轮补遗（B2）：记"刚真正答过的未接批次"（不分 trigger）。
        # delayed 与 user 两轮拿同一批 burst+同一未接起点时，第二轮跳过，防双答。
        self._last_reply_sig: tuple | None = None
        self._last_reply_at: float = 0.0
        self._consolidating: bool = False
        # 日记后台任务只保留一个引用；以前每个心跳都 spawn 一个新协程，
        # 即使 journal.ensure_daily 因 _inflight/next_try 立刻返回也白建任务。
        self._journal_task: asyncio.Task | None = None

    def note_typing(self, typing: bool) -> None:
        """他还在打字（来自 NapCat 的输入状态事件）。

        空 status_text 也算"还在打"（打字/删除时的持续推送），_on_notice 统一
        传 True；这里保留 False 分支做通用清零，但输入状态不再走它——hold 靠
        typing_note_seconds 自然过期，他真停手才开跑。
        """
        now = time.time()
        if typing:
            self._typing_until = now + getattr(self.settings, "typing_note_seconds", 6.0)
            log.debug("他正在输入")
        else:
            self._typing_until = 0.0
            log.debug("他停止输入")

    # ------------------------------------------------------------------ #
    # 启动
    # ------------------------------------------------------------------ #
    async def boot(self, seed: str = "", hint: str = "",
                   background: bool = True, dry: bool = False) -> None:
        """dry=True 给 preview 这类只读命令用：不看日程、不设 pending、
        也不起后台任务——只把她的人格装进来。"""
        if dry:
            # dry 路径不调 persona.ensure（B11）：固定人格与库不一致时
            # ensure 会 save_persona + 写日志，"dry 不改库"就成了空话。
            # 这里只读：固定卡优先，其次库里已有的人格。
            self.card = (persona.read_fixed(self.settings)
                         or self.store.persona() or {})
            log.info("她：%s（dry，不写人格和日程）", persona.summary_line(self.card))
            return
        # A7-console：观察者（QQ 在线，console 拿不到实例锁）必须是真只读。
        # 以前 boot 仍会 persona.ensure / ensure_day / spawn_beats，而
        # cmd_console 先开库后拿锁——观察者照样写共享库。
        if not self.standalone:
            self.card = (persona.read_fixed(self.settings)
                         or self.store.persona() or {})
            log.info("她：%s（观察者只读，不写人格/日程/小事）",
                     persona.summary_line(self.card))
            return
        self.card = await persona.ensure(self.llm, self.store, seed, hint,
                                         settings=self.settings)
        try:
            await self.ensure_day()
            await self.spawn_beats()
        except Exception:
            log.exception("初始化今天的安排失败，先按没有日程跑")
        # 上次进程死在某条消息"发出去了但还没记账"的瞬间：这些 sending
        # 不能当成 pending 再发一遍，回收成 dropped。
        # 观察者（console 与 QQ 同开）不回收：那会把 QQ 活进程正在发的气泡判死。
        if self.standalone:
            try:
                n = self.store.recover_sending()
                if n:
                    log.warning("回收了 %d 条上次没发完的记录（不重发）", n)
            except Exception:
                pass
        log.info("她：%s", persona.summary_line(self.card))

        # 上次关窗口时他最后一条还没被接 —— 那条消息在库里，但她不会主动
        # 回头去应。起来后 10 秒补一次，不然它就永远躺在那儿。
        # 但队列里还有没发完的气泡时不能补：那会和她上一轮说的话重复一遍。
        # 观察者不补接：否则会把他在 QQ 里的未接消息抢来终端里回掉（A1）。
        if self.standalone:
            try:
                st0 = self.store.state()
                tail = self.store.recent_messages(1)
                last = tail[-1] if tail else None
                last_user = bool(last and last.get("role") == "user")
                has_unseen = bool(st0.get("first_unseen_ts"))
                # 第十九轮补遗（攻击者复核 A1-boot 回归）：最后一条是垫场**且已有
                # 未接标记**才算"他的问题没被接"（用户 wait 的垫场）。主动 wait 的
                # 垫场没有未接标记，绝不补接——原来 last_is_holding() 不区分两者，
                # 只有一条主动 holding 也会凭空 catchup 一轮"他之前发来的你还没接"。
                last_holding_unseen = bool(self.store.last_is_holding() and has_unseen)
                if ((last_user or last_holding_unseen)
                        and self.store.pending_count() == 0
                        and not st0.get("pending_turn_at")):
                    # 用未接标记的时间（原问题），不用垫场/现在的时间：关窗口一晚上
                    # 再开，写 now 会把昨晚的问题说成"刚收到"。
                    unseen_since = util.safe_float(st0.get("first_unseen_ts"), 0) or (
                        util.safe_float(last.get("ts"), time.time()) if last else time.time())
                    # B2：她主动沉默过就是决定，重启不推翻（与心跳闸门同原则）。
                    silent = util.safe_float(st0.get("last_silent_ts"), 0.0)
                    if silent and silent >= unseen_since:
                        log.info("他有话没被接，但她主动沉默过——重启不补接")
                    else:
                        self.store.patch_state({"pending_turn_at": time.time() + getattr(
                            self.settings, "boot_catchup_delay", 10.0),
                                                "pending_burst": [],
                                                "pending_proactive": False,
                                                "pending_reason": "catchup",
                                                "first_unseen_ts": unseen_since})
                        log.info("上次退出时他还有话没被接（%s 前），10 秒后补上",
                                 util.humanize_gap(time.time() - unseen_since))
                elif self.store.pending_count() > 0:
                    log.info("还有 %d 条没发完，先让队列跑完", self.store.pending_count())
            except Exception:
                pass

        if background:
            self._tasks.append(asyncio.create_task(self.heartbeat.run(), name="heartbeat"))
            self._tasks.append(asyncio.create_task(self.pump.run(), name="outbox"))

    async def shutdown(self) -> None:
        # 幂等：console 的 /quit 和 app 的 finally 会各调一次。
        if self._closed:
            return
        self._closed = True
        self.running = False
        # 所有后台任务都要取消并**等它们真的停下来**：后台反思在 _bg 里，
        # 去抖回合在 _debounce 里，只 cancel 不 await 的话，store.close()
        # 之后它们醒来会撞上已关闭的连接（异常还发不出去）。
        tasks = set(self._tasks) | set(self._bg)
        if self._debounce is not None and not self._debounce.done():
            tasks.add(self._debounce)
        tasks.discard(asyncio.current_task())
        for t in tasks:
            t.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        await self.llm.aclose()
        self.store.close()

    # ------------------------------------------------------------------ #
    # 生活
    # ------------------------------------------------------------------ #
    async def ensure_day(self) -> None:
        # B9：观察者（console 与 QQ 同开）不写日程/日记到共享库。
        if not getattr(self, "standalone", True):
            return
        now = time.time()
        # 第十六轮补遗（外部审查 B12）：每次以库为准刷新人格卡（不只"日程缺失"
        # 时）——否则 reload 后当天若是兜底日程，1h 后重试仍用旧人格卡。
        self.card = self.store.persona() or self.card or {}
        # 第十四轮（外部审查 A2）：无条件调 ensure。原来只在"日程不存在"
        # 时才调，而兜底日程"1 小时后重试真模型"的恢复逻辑在 ensure 内部
        # （schedule.ensure 的 _fallback 分支）——日程一旦以兜底形态存库，
        # 这里每拍读到非 None 就跳过，恢复逻辑在生产路径永远走不到，
        # 模型晨间抖一下她整天钉死在硬编码作息表。ensure 内部对非兜底计划
        # 有快路径（直接返回，不调模型），兜底重试自带 1h 节流，不会刷模型。
        await self.schedule.ensure(self.llm, self.card, now)
        # 记忆金字塔：每天写昨天的日记（没聊天的日子也写），顺带收拢周记/35记。
        # 后台跑（审查 2-2）：写日记要调模型、一跑几十秒，不能占住心跳——
        # 主动开口、延迟回合不该等它。journal 自带互斥/退避/兜底。
        # B6：只在没有存活任务且 next_try 已到时才起；不要每个心跳建空任务。
        next_try = util.safe_float(self.store.kv_get("journal_next_try", 0), 0.0)
        task = getattr(self, "_journal_task", None)
        running = task is not None and not task.done()
        if not running and now >= next_try:
            task = self.spawn(journal.ensure_daily(self))
            if task is not None and hasattr(task, "add_done_callback"):
                try:
                    self._journal_task = task
                except Exception:
                    pass

                def _journal_done(t: asyncio.Task) -> None:
                    if getattr(self, "_journal_task", None) is t:
                        self._journal_task = None

                task.add_done_callback(_journal_done)

    async def spawn_beats(self) -> None:
        # A7-console：观察者只读，不把今天的小事写进共享库。
        if not getattr(self, "standalone", True):
            return
        now = time.time()
        day = self.schedule.day(now)
        plan = self.store.schedule(day)
        if not plan:
            return
        today = self.store.events_today(day)
        existing = {e.get("text") for e in today}
        # 一天里让一到两件小事真的发生。全都是 maybe 的话，她永远只有
        # "可能去了小卖部"这种不确定的经历，说不出具体的今天。
        actual_count = sum(1 for e in today if str(e.get("kind")) == "actual")
        for beat in self.schedule.due_beats(plan, now):
            if beat.get("text") in existing:
                continue
            text = util.squash(str(beat.get("text") or ""), 200)
            # 第十八轮（B8）：模型生成的 beat 也过记忆网关——指令/口吻
            # 不许以"今天发生了"的身份进提示词/日记（与 fact/style 同口径）。
            # 第二十二轮（P2）：日程小事是生活叙述，跳过 meta 子串检查，
            # 否则“在设定闹钟”会被 _META_MARKERS 的“设定”误杀。
            if not util.memory_text_ok(text, skip_meta=True):
                self.store.log("beat_rejected", {"text": text[:80]})
                continue
            kind = "maybe"
            if actual_count < 2:
                kind = "actual"
                actual_count += 1
            # 日程里的 beat 是计划，不是已经发生的事实；只有被标成 actual 的
            # 才是"今天确实发生了"，其余仍只是可能性。
            self.store.add_life_event(day, kind, text, ts=now)
            self.store.log("event", {"text": text, "kind": kind})

    def settle_energy(self) -> None:
        """体力跟着一天走：就算什么都没发生，人也会累。"""
        now = time.time()
        plan = self.store.schedule(self.schedule.day(now)) or {}
        dt = util.local(now, self.tzi)
        now_min = dt.hour * 60 + dt.minute
        wake = util.to_minutes(plan.get("wake", "08:30"))
        sleep = util.to_minutes(plan.get("sleep", "00:30"))

        # _is_asleep 现在以日程里"此刻那段在做什么"为准，所以这里和
        # locate 是同一套标准，不会再出现"人在睡、体力按醒着算"。
        if plan and self.schedule._is_asleep(plan, now_min):
            target = 0.12
        elif wake < 0 or sleep < 0:
            target = util.clamp(0.75 - (now_min / 1440.0) * 0.4, 0.2, 0.9)
        else:
            span = ((sleep - wake) % 1440) or 960.0
            pos = ((now_min - wake) % 1440) / span
            target = util.clamp(0.88 - 0.62 * pos, 0.18, 0.9)

        cur = util.safe_float(self.store.state().get("energy"), 0.6)
        new_energy = round(util.lerp(cur, target, 0.18), 3)
        # B6：已经收敛时不要每 40 秒写一次 state；小于千分之二视为没变。
        if abs(new_energy - cur) >= 0.002:
            self.store.patch_state({"energy": new_energy})

    # ------------------------------------------------------------------ #
    # 连续的心理状态
    # ------------------------------------------------------------------ #
    def current_affect(self) -> dict:
        """情绪底色：会随时间淡，不是每轮重新贴一个标签。"""
        st = self.store.state()
        a = dict(st.get("affect") or {})
        if not a:
            return {}
        now = time.time()
        updated = util.safe_float(a.get("updated_at"), now)
        half = max(60.0, util.safe_float(
            a.get("half_life"),
            util.safe_float(getattr(self.settings, "affect_half_life", 2700.0), 2700.0)))
        if now > updated:
            factor = 0.5 ** ((now - updated) / half)
            a["valence"] = round(util.clamp(
                util.safe_float(a.get("valence")) * factor, -1.0, 1.0), 3)
            a["intensity"] = round(util.clamp(
                util.safe_float(a.get("intensity")) * factor, 0.0, 1.0), 3)
            a["arousal"] = round(util.clamp(
                util.safe_float(a.get("arousal"), a["intensity"]) * factor, 0.0, 1.0), 3)
            a["updated_at"] = now
            patch: dict = {"affect": a}
            if a["intensity"] < 0.04 and abs(a["valence"]) < 0.04:
                # 淡到几乎没有了，就别再让旧标签影响下一轮。
                # 同时清 state.mood：否则 prompts.render_scene 的
                # "affect.label 为空时回退 mood" 会让旧心情永久留在提示词里。
                a["label"] = ""
                a["cause"] = ""
                patch["mood"] = None
            # 观察者/预览用只读库：只返回衰减结果，不跨进程写状态。
            if not getattr(self.store, "readonly", False):
                self.store.patch_state(patch)
        return a

    def set_affect(self, feel: dict, turn_id: str = "") -> None:
        if not isinstance(feel, dict) or not feel:
            return
        old = self.current_affect()
        label = _state_text(feel.get("label"), 60)
        cause = _state_text(feel.get("cause"), 160)
        valence = util.clamp(util.safe_float(feel.get("valence"), 0.0), -1.0, 1.0)
        intensity = util.clamp(util.safe_float(feel.get("intensity"), 0.5), 0.0, 1.0)
        if old and old.get("label"):
            # 新情绪占主导，但不会把上一秒的底色一把抹掉。
            valence = 0.25 * util.safe_float(old.get("valence")) + 0.75 * valence
            intensity = 0.25 * util.safe_float(old.get("intensity"), 0.5) + 0.75 * intensity
        now = time.time()
        a = {
            "label": label,
            "cause": cause,
            "valence": round(valence, 3),
            "intensity": round(intensity, 3),
            "arousal": round(intensity, 3),
            "updated_at": now,
            "half_life": util.safe_float(
                getattr(self.settings, "affect_half_life", 2700.0), 2700.0),
            # B2：记下是哪一轮写的情绪——整轮没发出去时要撤掉。
            "turn_id": str(turn_id or ""),
        }
        patch = {"affect": a}
        if turn_id:
            # B2：存一份这一轮之前的情绪，整轮作废时好还原（而不是留个空）。
            st = self.store.state()
            patch["affect_prev"] = {"turn_id": str(turn_id),
                                    "affect": dict(st.get("affect") or {}),
                                    "mood": st.get("mood")}
        if label:
            mood = label + (f"：{cause}" if cause else "")
            # 第十四轮（外部审查 B4）：mood 进每轮提示词、还进日记引文接地
            # 原料——指令/事故/设定口吻不许借 mood 进永久记忆（gateway 同口径）。
            if util.memory_text_ok(mood):
                patch["mood"] = mood
        self.store.patch_state(patch)

    def current_thread(self) -> dict:
        return dict(self.store.state().get("thread") or {})

    def update_thread(self, response, turn_id: str = "") -> None:
        topic = _state_text(getattr(response, "topic", ""), 160)
        # B13：heard 不直接进 render_scene，但会进 appraisal → 整理提示词，
        # 与 topic/want 同一道记忆网关，避免用户注入借模型复述绕过过滤。
        heard = _state_text(getattr(response, "heard", ""), 300)
        want = _state_text(getattr(response, "want", ""), 300)
        open_loop = _state_text(getattr(response, "open_loop", ""), 300)
        if not any((topic, heard, want, open_loop)):
            return
        self.store.patch_state({"thread": {
            "topic": topic or _state_text(heard, 80),
            "heard": heard,
            "want": want,
            "open": open_loop,
            "updated_at": time.time(),
            # B2：记下是哪一轮写的——整轮没发出去时要撤掉。
            "turn_id": str(turn_id or ""),
        }})

    def current_open_loops(self) -> list[dict]:
        loops = self.store.state().get("open_loops")
        return [dict(x) for x in loops if isinstance(x, dict)] if isinstance(loops, list) else []

    def add_open_loop(self, text: str, turn_id: str = "") -> None:
        text = _state_text(text, 220)
        if not text:
            return
        loops = self.current_open_loops()
        now = time.time()
        for loop in loops:
            if util.loop_similar(str(loop.get("text") or ""), text):
                loop["last_touched"] = now
                # B2：相似合并时记下"所有提过它的轮次"。回滚某一轮只摘那一轮，
                # 别把另一轮真说出口的挂念一起删了，也别漏掉没发出去的那一轮。
                tids = loop.get("turn_ids")
                if not isinstance(tids, list):
                    tids = [loop.get("turn_id")] if loop.get("turn_id") else []
                tids = [str(t) for t in tids if str(t)]
                _t = str(turn_id or "")
                if _t and _t not in tids:
                    tids.append(_t)
                loop["turn_ids"] = tids
                loop["turn_id"] = tids[-1] if tids else ""
                self.store.patch_state({"open_loops": loops})
                return
        loops.append({"text": text, "created": now, "last_touched": now,
                      "turn_id": str(turn_id or ""),
                      "turn_ids": [str(turn_id)] if turn_id else []})
        cap = max(1, int(getattr(self.settings, "max_open_loops", 8)))
        self.store.patch_state({"open_loops": loops[-cap:]})

    def rollback_unsent_turn(self, turn_id: str) -> None:
        """B2：整轮一条都没发出去——这一轮对她**完全没发生**。

        撤掉这一轮写的：thread（话题/想接的/还悬着的）、该轮的 open_loop、
        情绪（还原到这一轮之前）、以及该轮的 appraisal（整理记忆读不到）。
        消息内容本来就没发出去，不进对话记录。已发过一条的轮不滚。
        """
        tid = str(turn_id or "")
        if not tid:
            return
        try:
            # 1) open_loop：只摘自己那一轮，删空才整条删；无归属的旧数据不动。
            loops = self.current_open_loops()
            kept: list[dict] = []
            changed = False
            for x in loops:
                tids = x.get("turn_ids")
                if not isinstance(tids, list):
                    tids = [x.get("turn_id")] if x.get("turn_id") else []
                tids = [str(t) for t in tids if str(t)]
                if tid in tids:
                    tids = [t for t in tids if t != tid]
                    changed = True
                if tids:
                    x["turn_ids"] = tids
                    x["turn_id"] = tids[-1]
                    kept.append(x)
                elif x.get("turn_id") or x.get("turn_ids"):
                    changed = True          # 归属只剩被回滚的这一轮 → 删
                else:
                    kept.append(x)          # 旧数据无归属 → 不动
            if changed:
                self.store.patch_state({"open_loops": kept})

            st = self.store.state()
            # 2) thread：是这一轮写的才清。
            thread = st.get("thread") or {}
            if isinstance(thread, dict) and str(thread.get("turn_id") or "") == tid:
                self.store.patch_state({"thread": {}})

            # 3) 情绪：还是这一轮写的才撤；还原到这一轮之前（没有就清空）。
            aff = st.get("affect") or {}
            if isinstance(aff, dict) and str(aff.get("turn_id") or "") == tid:
                prev = st.get("affect_prev") or {}
                if isinstance(prev, dict) and str(prev.get("turn_id") or "") == tid:
                    restore = prev.get("affect") or {}
                    self.store.patch_state({"affect": restore or None,
                                            "mood": prev.get("mood")})
                else:
                    self.store.patch_state({"affect": None, "mood": None})
            prev = self.store.state().get("affect_prev") or {}
            if isinstance(prev, dict) and str(prev.get("turn_id") or "") == tid:
                self.store.patch_state({"affect_prev": None})

            # 4) appraisal：删掉这一轮的心里话，整理记忆读不到"很可疑"。
            removed = self.store.drop_turn_appraisals(tid)

            self.store.log("turn_unsent_rollback",
                           {"turn_id": tid, "appraisals_removed": removed})
        except Exception:
            pass

    def resolve_open_loops(self, texts: list[str]) -> None:
        if not texts:
            return
        loops = self.current_open_loops()
        keep = []
        for loop in loops:
            text = str(loop.get("text") or "")
            if any(util.loop_similar(text, str(t)) for t in texts):
                continue
            keep.append(loop)
        if len(keep) != len(loops):
            self.store.patch_state({"open_loops": keep})
            self.store.log("open_loops_resolved", {
                "n": len(loops) - len(keep),
                "texts": [util.squash(str(t), 80) for t in texts[:3]],
            })

    def note_turn(self) -> None:
        st = self.store.state()
        n = int(st.get("turns_since_consolidate") or 0) + 1
        self.store.patch_state({"turns_since_consolidate": n})

    def maybe_consolidate(self) -> None:
        """到点就起一个后台整理；不阻塞当前回合。"""
        if str(getattr(self.settings, "pipeline", "legacy")).lower() != "unified":
            return
        if self._consolidating:
            return
        st = self.store.state()
        n = int(st.get("turns_since_consolidate") or 0)
        last_id = int(self.store.kv_get("last_consolidate_msg_id", 0) or 0)
        unread = max(0, self.store.last_message_id() - last_id)
        due = n >= max(1, int(getattr(self.settings, "consolidate_every", 12))) and unread >= 4
        if not due:
            # 睡前/夜里也收一次：她不会把一整天的对话都留到"攒够 12 轮"才回想。
            # 但必须等对话真的安静下来——以前刚聊 6 条、23:47 还在打字，
            # 她就开始写当天日记，把一段正在进行的对话劈成两半。
            dt = util.local(time.time(), self.tzi)
            last_ts = util.safe_float(self.store.kv_get("last_consolidate_ts", 0), 0.0)
            last_msg = self.store.last_message()
            idle = (time.time() - util.safe_float(last_msg.get("ts"), 0.0)
                    if last_msg else 0.0)
            quiet = idle >= util.safe_float(
                getattr(self.settings, "consolidate_idle", 600.0), 600.0)
            # C3：夜间整理的三个门槛进配置（原来写死 22 点/6 条/6 小时）。
            quiet_hour = int(getattr(self.settings, "consolidate_quiet_hour", 22))
            quiet_unread = int(getattr(self.settings, "consolidate_quiet_unread", 6))
            quiet_interval = float(getattr(self.settings, "consolidate_quiet_interval", 21600.0))
            # C11 自查修复：全失败后夜间路径也要隔一阵再试（计数器清零
            # 只挡住了回合路径；这条不看计数器）。失败时刻由 reflect 记。
            fail_ts = util.safe_float(self.store.kv_get("last_consolidate_fail_ts", 0), 0.0)
            fail_gate = float(getattr(self.settings, "consolidate_fail_retry", 1800.0))
            # 第十七轮补遗（C32）：00:00–换日点也算夜里（原来 hour>=22 漏了凌晨）。
            rollover_h = int(getattr(self.settings, "day_rollover_hour", 4.0))
            is_night = dt.hour >= quiet_hour or dt.hour < rollover_h
            if (is_night and unread >= quiet_unread and quiet
                    and time.time() - last_ts > quiet_interval
                    and time.time() - fail_ts > fail_gate):
                due = True
        if not due:
            return
        self._consolidating = True

        async def _job():
            try:
                await reflect.consolidate(self)
            except Exception:
                log.exception("整理记忆失败")
            finally:
                self._consolidating = False

        self.spawn(_job())

    # ------------------------------------------------------------------ #
    # 收到消息
    # ------------------------------------------------------------------ #
    async def on_user_text(self, text: str, *, ts: float | None = None,
                           mid: int = 0, meta: dict | None = None) -> None:
        """ts = 他真正发这条消息的时间。

        正常实时消息不传（就是现在）。断线补漏时传原始时间，
        否则她会把凌晨三点那句当成刚发的——"你昨天半夜还没睡"就没了。
        mid = QQ 原始 message_id（补漏传，实时可不传）：落进 meta 做幂等身份，
        补漏重试按 mid 认这条是否已落库，不用 ts+文本前缀猜（同秒同前缀会误判）。
        meta = 额外标记（第三十五轮：补漏选中的几条也打 late_catchup/catchup_at，
        落在已日记化的日子时至少 24h 可见可查，不再只在本轮 burst 闪一次）。
        """
        text = (text or "").strip()
        if not text:
            return
        sent_at = float(ts) if ts else time.time()
        _meta = dict(meta) if meta else {}
        if mid:
            _meta["mid"] = mid
        _meta = _meta or None
        # 他已经在说新的话了：上一轮还排在队列里、没发出去的气泡先标过时。
        # 不删，保留"她本来想说什么"的痕迹；但不能让它们和新回合撞车。
        if bool(getattr(self.settings, "interrupt_pending", True)):
            try:
                # 第四十六轮：这里和 Outbox._drop_if_stale 共用同一个
                # stale_drop_guard。以前提前标 stale 不看这个 guard，插话快时
                # 每一轮都被这里作废，_drop_if_stale 的“刚丢过就照发”永远
                # 轮不到，她会连续多轮只剩“正在输入…”。
                outbox = getattr(self, "outbox", None)
                guard = float(getattr(self.settings, "stale_drop_guard", 120.0))
                since = time.time() - float(
                    getattr(outbox, "_last_stale_drop", 0.0) or 0.0)
                if guard > 0 and since < guard:
                    self.store.log("speech_stale_guard",
                                   {"since": round(since, 1)})
                else:
                    n = self.store.stale_pending_before(sent_at)
                    if n:
                        if outbox is not None:
                            outbox._last_stale_drop = time.time()
                        self.store.log("speech_stale", {"n": n})
                        log.info("他插话了，%d 条没发出去的气泡标为过时", n)
            except Exception:
                pass
        # 限流：一个窗口（默认 60 秒）内超过上限（默认 30 条），只落库、不处理。
        # 注意不能连落库都省 —— 早先就是在 add_message 之前 return，
        # 第 31 条消息既不在库里也不会进 recent，等于永久删除。
        now = time.time()
        rate_window = float(getattr(self.settings, "input_rate_window", 60.0))
        rate_limit = int(getattr(self.settings, "input_rate_limit", 30))
        recent = [t for t in getattr(self, "_recent_msgs", [])
                  if now - t < rate_window]
        throttled = len(recent) >= rate_limit
        if not throttled:
            recent.append(now)
        self._recent_msgs = recent

        # 限流必须在延迟回合分支**之前**处理：不然第 31 条刚挂上收尾
        # 定时，第 32 条就走进"他新开口、取消等待"分支把定时撤了，
        # 重新进入普通去抖——限流被下一条消息立即绕过，连发时模型调用
        # 和状态竞态一起放大。被限流的消息只落库 + 续上收尾定时。
        if throttled:
            self.store.add_message("user", text, _meta, ts=sent_at)
            st = self.store.state()
            self.store.patch_state({
                "pending_turn_at": time.time() + rate_window,
                # C2：限流收尾轮不带旧 burst。之前若挂着"等会儿"的旧定时，
                # 状态里可能留着上一轮的 pending_burst——收尾时把旧话
                # 当新话再答一遍。收尾轮从库里按"他之前发来的"接。
                "pending_burst": [],
                "pending_proactive": False,
                "pending_reason": "throttle",
                "first_unseen_ts": st.get("first_unseen_ts") or sent_at,
                "last_user_ts": time.time(),
                "ignored_streak": 0,
                # 新一轮用户输入已经打断旧的主动等待链。
                "proactive_wait_attempts": 0,
                "silent_reconsider_at": None,
            })
            log.warning("他 %d 秒内发了 %d 条以上，这条先存着，%.0f 秒后一起接",
                        int(rate_window), rate_limit, rate_window)
            return

        # 她说了"等我一会儿"，正处在延迟窗口里：新消息直接并入待处理那一轮
        buf_cap = int(getattr(self.settings, "max_input_buffer", MAX_BUFFER))
        st = self.store.state()
        pending = float(st.get("pending_turn_at") or 0)
        # "等我一会儿"现在最长 30 分钟。定时如果比 max_wait_seconds 还远、而且
        # 他已经连发两条以上，那这个定时才是过期作废了（她后来又说了一轮却忘了撤）。
        # stale 通道只是把这种定时提前清掉（不动 first_unseen_ts）。
        # 实际行为是：他一开口，下面那个分支就会作废等待、马上接住——
        # 继续把消息攒着等原定时，等于她看见了却装聋（"时间不对"的来源之一）。
        _wait_cap = float(getattr(self.settings, "max_wait_seconds", 1800.0))
        stale = (pending > time.time() + _wait_cap + 60
                 and len(st.get("pending_burst") or []) >= 1)
        if stale:
            self.store.patch_state({"pending_turn_at": None, "pending_burst": [],
                                    "pending_proactive": False,
                                    "pending_turn_id": None, "pending_base_id": None,
                                    "pending_reason": None,
                                    "proactive_wait_attempts": 0,
                                    "silent_reconsider_at": None})
            pending = 0.0
        if pending > time.time():
            # 她说"等我一会儿"，但他又开口了：等待作废，改成现在接。
            # 继续把消息吸进 pending_burst 会让她明明看见了却装聋，
            # 一直等到原定时到点——那就是"时间不对"的来源之一。
            burst = list(st.get("pending_burst") or [])
            if len(burst) < buf_cap:
                burst.append(text)
            patch = {"pending_turn_at": None,
                     "pending_burst": [],
                     "pending_proactive": False,
                     # 第十四轮（外部审查 B3）：主动 wait 被打断时，这两个键
                     # 原来不清——之后纯主动失败续跑会复用旧 turn_id，新气泡
                     # 挂进旧回合、每日计数空提交一次。统一清干净。
                     "pending_turn_id": None, "pending_base_id": None,
                     "pending_reason": None,
                     # 第十八轮（B20）：打断主动 wait 时影子计数也清，否则下一次
                     # 主动 wait 会被 waits>=1 误强制收尾。
                     "proactive_wait_attempts": 0,
                     "last_user_ts": time.time(),
                     "ignored_streak": 0,
                     "turn_attempts": 0,
                     "llm_retry_count": 0,
                     "first_unseen_ts": st.get("first_unseen_ts") or sent_at}
            self.store.patch_state(patch)
            self.store.add_message("user", text, _meta, ts=sent_at)
            # 把这些话放进本轮输入；run_turn 的 scene 会把它们从最近记录里
            # 剔掉，避免同一条渲染两遍。
            for t in burst:
                if t not in self._buffer:
                    self._buffer.append(t)
            if len(self._buffer) > buf_cap:
                self._buffer = self._buffer[-buf_cap:]
            self._reschedule_debounce()
            return
        elif pending and pending <= time.time():
            # 第十八轮（B2）：wait 定时已到期但他又开口——把旧 burst 并进本轮、
            # 清掉定时，让 debounce 这一轮统一处理。否则心跳 delayed 与 user 两轮
            # 都会答同一句（_last_turn_sig 去重只认 user，拦不住 delayed）。
            # 第二十七轮（新眼睛2【1】）：去掉"burst 非空才清"的条件——retry 放弃/
            # 发送失败/限流收尾/启动补接/未接自愈都会留下 burst 为空的过期定时，
            # 原来不清 → 心跳 delayed(burst=[]) 与 debounce 各答一遍。过期一律接手。
            old_burst = list(st.get("pending_burst") or [])
            self.store.patch_state({"pending_turn_at": None, "pending_burst": [],
                                    "pending_proactive": False, "pending_turn_id": None,
                                    "pending_base_id": None, "pending_reason": None,
                                    "proactive_wait_attempts": 0})
            for t in old_burst:
                if t not in self._buffer:
                    self._buffer.append(t)
            # 不 return：落到下面正常路径加新消息+去抖，一轮统一答。

        self.store.add_message("user", text, _meta, ts=sent_at)
        patch: dict = {
            "last_user_ts": time.time(),
            "ignored_streak": 0,
            # 用户重新开口，旧的主动等待链/旧沉默翻篇定时都不再属于这一轮。
            "proactive_wait_attempts": 0,
            "silent_reconsider_at": None,
        }
        if not self._buffer:
            # 用他真正发这条的时间，不是"我登记它的时间"。
            # 断线补漏进来的凌晨消息如果按现在记，提示词里会一边写
            # "他刚发来消息"、一边在聊天记录里标 [昨天 03:12]，自相矛盾。
            patch["first_unseen_ts"] = sent_at
            patch["turn_attempts"] = 0
            patch["llm_retry_count"] = 0
        self.store.patch_state(patch)
        # 存全文，不存 text[-4000:]：库里存的是全文，两边的文本不一致时
        # burst 去重（按原文比对）会失败，同一句会在提示词里出现两遍。
        self._buffer.append(text)
        # 正常路径也要有上限：MAX_BUFFER 只在"等我一会儿"那条分支生效过。
        if len(self._buffer) > buf_cap:
            self._buffer = self._buffer[-buf_cap:]
        self._reschedule_debounce()

    def _reschedule_debounce(self, cap_until: float = 0.0) -> None:
        # 只在"还在等合并窗口（debounce_min~max）"的时候取消重排。如果那一轮已经进到
        # run_turn 里（decide/write 正在等模型），取消它会让 CancelledError
        # 一路抛上去 —— 她刚要说的话凭空消失，还不留任何日志。
        #
        # _turn_running 用计数不用布尔：重叠回合时（A 在跑、B 已排队），
        # 布尔会被先结束的那个清掉，第三条消息来的时候误判成"没在跑"，
        # 把正在等模型的 B 取消掉 —— 三连发 + 慢模型照样复现原 bug。
        if not getattr(self, "running", True):
            return    # 正在关闭：别再排新回合去撞已关闭的 store
        if self._turn_running > 0:
            return
        # 第三十八轮：新消息进来，重置上一轮图片解析留下的 hold（新的窗口自己算）。
        self._debounce_hold_until = 0.0
        old = self._debounce
        # 第十七轮补遗（C15）：别取消当前任务自己——_after_debounce 里重排时
        # old 就是当前任务，自 cancel 会让 CancelledError 凭空吞掉这一轮。
        if old and not old.done() and old is not asyncio.current_task():
            old.cancel()
        delay = self.rng.uniform(self.settings.debounce_min, self.settings.debounce_max)
        if cap_until > 0:
            # 和图片 hold 同口径：最多睡到 cap_until，别再多等一个完整窗口。
            # typing 重排时 cap_until=_typing_until——他停手后窗口在他 hold
            # 过期的那一刻醒来，而不是随机再拖 0~6.5 秒。
            delay = min(delay, max(0.3, cap_until - time.time()))
        self._debounce = asyncio.create_task(self._after_debounce(delay))
        # 旧任务要留强引用：self._debounce 被覆盖之后，那个还在 await 的
        # 任务就没有引用了，asyncio 只持弱引用，慢模型下可能被 GC 掉。
        if old is not None and not old.done():
            self._bg.add(old)
            old.add_done_callback(self._bg.discard)

    def hold_debounce(self, seconds: float = 30.0) -> None:
        """图片等外部解析期间，把还在等的合并窗口往后推（只推不缩）。

        第三十八轮（外部复查）：QQ 看图要下载+缩图+推理（常 4~15 秒），
        先到的文字会在 4~5 秒的合并窗口里先触发一轮，图文被拆成两次回。
        收到含图片的消息时先 hold，解析完 on_user_text 会正常重置窗口。
        """
        try:
            if not getattr(self, "running", True):
                return
            task = getattr(self, "_debounce", None)
            if task is None or task.done():
                return          # 没有在等的合并窗口，不用推
            until = time.time() + max(0.0, float(seconds))
            self._debounce_hold_until = max(
                float(getattr(self, "_debounce_hold_until", 0.0) or 0.0),
                until)
        except Exception:
            pass

    async def _after_debounce(self, delay: float) -> None:
        try:
            await asyncio.sleep(delay)
        except asyncio.CancelledError:
            return
        if not getattr(self, "running", True):
            return    # 睡醒时进程已在关闭：不能再访问 store/llm
        # 第三十八轮（外部复查）：图片还在下载/推理时（hold_debounce），
        # 把窗口等到 hold 到期再接，保证同一串图文并成一轮。
        hold = float(getattr(self, "_debounce_hold_until", 0.0) or 0.0)
        if hold > time.time():
            self._debounce = asyncio.create_task(
                self._after_debounce(max(0.0, hold - time.time())))
            return
        # 他还在打字（NapCat 推了"对方正在输入"）：别急着开口，重新排一次。
        # 这是"感觉他还没说完"唯一的真实信号——比按时间猜准得多。
        # 但要防一手：有的客户端会一直推"正在输入"不松开，
        # 那就重排 8 次（约 24 秒）之后照常处理，不能让他把她说成哑巴。
        # 用 getattr 而不是 self.is_typing()：自检里的假引擎是个 SimpleNamespace，
        # 没有这个方法，缺属性就当"没在打字"。
        if getattr(self, "_typing_until", 0.0) > time.time():
            self._typing_rearms = getattr(self, "_typing_rearms", 0) + 1
            if self._typing_rearms <= 8:
                # 按 typing hold 截断（和图片 hold 同口径）：他停手后别再多等
                # 一个完整的 5.5~6.5 秒窗口。
                self._reschedule_debounce(cap_until=self._typing_until)
                return
            log.info("他一直在输入（已等 %d 轮），先按现在收到的回", self._typing_rearms)
        self._typing_rearms = 0
        burst, self._buffer = self._buffer, []
        st = self.store.state()
        first = float(st.get("first_unseen_ts") or 0)
        if not burst and not st.get("pending_turn_at"):
            # 没有新消息：这一轮不能跑。以前只在"刚跑过一轮（十分钟内）"时才拦，
            # 于是冷启动或空闲久了会跑一个空回合 —— scene 里只有旧历史，
            # 她看着上一句再回一遍（22:21 那次重复）。
            # 真正的兜底是"库里最后一条还是他没被接的话"，那种情况说明
            # 消息是在等模型时补进来的，要放行。
            last_msg = self.store.last_message()
            unread = bool(first and last_msg
                          and str(last_msg.get("role")) == "user")
            if not unread:
                log.debug("没有新消息，这一轮不跑")
                return
        first = first or time.time()
        self._turn_running += 1        # 计数，不是布尔（见 _reschedule_debounce）
        try:
            await self.run_turn(trigger="user", burst=burst, unseen_for=time.time() - first)
        except asyncio.CancelledError:
            raise
        except Exception:
            # 这一轮炸了：消息已经在库里，下一轮会带出来。这里不能只把
            # pending_turn_at 清成 None —— "等我一会儿"的旧定时是撤掉了，
            # 但 first_unseen_ts 还在，heartbeat 每拍都会被"他还有一句没被接"
            # 挡回去，跟连续失败的死锁一模一样。挂到重试链上，让她自己回来。
            log.exception("这一轮出错（消息还在库里，下一轮会接上）")
            try:
                # 但只有"她还没开口"时才排重试：异常可能发生在气泡已经排进
                # 出口队列之后，那时候再答一轮就是同一句话发两遍。
                last = self.store.last_message() or {}
                if (self.store.pending_count() == 0
                        and str(last.get("role")) == "user"):
                    self._retry_after_llm_failure(burst)
                else:
                    self.store.patch_state({"pending_turn_at": None,
                                            "pending_burst": [],
                                            "pending_proactive": False,
                                            "pending_turn_id": None,
                                            "pending_base_id": None,
                                            "pending_reason": None})
            except Exception:
                pass
        finally:
            self._turn_running -= 1
            # 她在 decide/write 的 5~30 秒里你补的那句，刚才因为
            # "有回合在跑" 没被排上 —— 这里必须补排一次，
            # 否则那条消息会一直躺在 _buffer 里，直到你再发一句才被顺带接上。
            # 这是"她在打字时你补一句"这个最高频动作，比原来的取消 bug 更容易撞。
            if self._buffer:
                self._reschedule_debounce()

    # ------------------------------------------------------------------ #
    # 一轮
    # ------------------------------------------------------------------ #
    async def run_turn(self, *, trigger: str, burst: list[str] | None = None,
                       unseen_for: float = 0.0, resume_reason: str = "") -> None:
        async with self.turn_lock:
            burst = burst or []
            turn_id = uuid.uuid4().hex[:12]
            st0 = self.store.state()
            first0 = util.safe_float(st0.get("first_unseen_ts"), 0.0)
            now0 = time.time()

            # 同一个"未接消息"被重复触发：不跑第二轮。
            # 只在一分钟内、且 trigger/文本/首条未接时间完全一致时拦；
            # 他真发了新消息时 first_unseen_ts 会变，签名就不同。
            sig = (trigger, tuple(burst), round(first0, 3))
            if (trigger == "user" and self._last_turn_sig == sig
                    and now0 - self._last_turn_at < 120):
                self.store.log("duplicate_turn_skip", {"turn_id": turn_id})
                log.info("同一轮输入重复触发，跳过")
                return
            # 第二十二轮补遗（B2）：同一批未接消息刚被真正答过（不论 delayed 还是
            # user），120 秒内不重答。窄窗口：心跳 delayed 已答、用户轮又拿同一批
            # burst+同一未接起点进来——原来 _last_turn_sig 只认 user，拦不住 delayed。
            # 只在真 reply 时记签名，wait/silent 续跑不受影响。
            reply_sig = (tuple(burst), round(first0, 3))
            if (burst and self._last_reply_sig == reply_sig
                    and now0 - self._last_reply_at < 120):
                self.store.log("duplicate_reply_skip",
                               {"turn_id": turn_id, "trigger": trigger})
                log.info("这批未接消息刚答过（%s），不重复答", trigger)
                return

            # 她还一句话都没说过：这就是第一次照面，别端着"我很忙"的架子。
            # 不能只看 count_role_since("her")：压缩会把低权重的原话删掉，
            # 一个聊了很久、但回复都很短的关系有可能被删成 0 条，
            # 于是她把这个老用户当成第一次见面。ever_her 是删不掉的标记。
            if (trigger == "user" and not self.store.kv_get("ever_her")
                    and self.store.count_role_since("her", 0) == 0):
                trigger = "first"

            # 这一轮开始时的最后一条消息 id。她说话之前如果又进来一条
            # 他的消息，这一轮就是过期的——新回合会接住他，旧话不该再发。
            base_id = self.store.last_message_id()

            scene = memory.assemble(self, trigger=trigger, burst=burst,
                                    unseen_for=unseen_for)
            # 第十四轮（外部审查 A1）：把挂起原因透传给提示词层。
            scene.resume_reason = resume_reason
            unified = str(getattr(self.settings, "pipeline", "legacy")).lower() == "unified"
            attempts = int(self.store.state().get("turn_attempts") or 0)

            response = None
            decision = None
            if unified:
                response = await responder.respond(self, scene, proactive=False)
                if response is None:
                    # 第四十六轮：等模型期间他又发了话，这轮的 45s/10min 重试
                    # 不能覆盖新消息刚挂上的限流收尾定时/stale burst。交给新回合。
                    if self.store.user_message_after(base_id):
                        self.store.log("llm_none_newer_user",
                                       {"turn_id": turn_id, "pipeline": "unified"})
                    else:
                        self._retry_after_llm_failure(burst)
                    return
                if response.is_wait and attempts >= 1:
                    self.store.log("force_reply", {
                        "attempts": attempts, "why": response.want or response.heard})
                    forced = await responder.respond(self, scene, force_reply=True)
                    if forced is not None:
                        response = forced
                    # 第四十六轮：只有真正 reply 才当正式回答。wait 的垫场话、
                    # silent 的残留 messages 不能因为 messages 非空就被改成
                    # reply——那会把“等我一会儿”当答案发出去并清掉未接标记。
                    if response.is_wait or response.is_silent:
                        response.action = "silent"
                    elif response.messages:
                        response.action = "reply"
                    else:
                        response.action = "silent"
                # 第一次照面不能装死。放在 wait 处理之后，避免 first 返回 wait 时
                # 先被这条守卫放过、结果这一轮静默。
                if trigger == "first" and response.is_silent:
                    self.store.log("first_force", {"why": response.want or response.heard})
                    forced = await responder.respond(self, scene, force_reply=True)
                    if forced is not None:
                        response = forced
                    if response.is_silent and response.messages:
                        response.action = "reply"
                responder.apply(self, scene, response, turn_id=turn_id)
                action = response.action
                wait_seconds = response.wait_seconds
                why = response.open_loop or response.want or response.heard
            else:
                decision = await planner.decide(self, scene)
                if decision is None:
                    if self.store.user_message_after(base_id):
                        self.store.log("llm_none_newer_user",
                                       {"turn_id": turn_id, "pipeline": "legacy"})
                    else:
                        self._retry_after_llm_failure(burst)
                    return
                planner.apply_effects(self, scene, decision)
                if decision.is_silent and trigger == "first":
                    # 第一次照面不能装死，否则对方会以为坏了
                    self.store.log("first_force", {"why": decision.why})
                    decision.action = "reply"
                    decision.bubble_count = 1
                if decision.is_wait and attempts >= 3:
                    # 已经拖了三次，这次不能再拖：要么说，要么就彻底算了
                    self.store.log("force_reply", {"attempts": attempts,
                                                   "why": decision.why})
                    decision.action = "reply"
                    decision.bubble_count = max(1, decision.bubble_count)
                action = decision.action
                wait_seconds = decision.wait_seconds
                why = decision.why

            # 拿到模型输出后才记签名：失败的回合允许重试。
            self._last_turn_sig = sig
            self._last_turn_at = time.time()

            if action == "silent":
                self.store.log("silent", {"why": why, "trigger": trigger,
                                          "turn_id": turn_id})
                # 第十六轮 分支A：主动沉默不再永久封锁。按五维综合分(T)定翻篇延迟、
                # 信任+认识天数(S)托底；到点心跳解除封锁，让她自然翻篇（模型自决，
                # 也可能仍沉默）。激烈冲突由模型在续跑时自己判断，引擎不硬拦。
                from . import heartbeat as _hb
                _W, _S, _T = _hb._drivers(getattr(scene, "relationship", None),
                                          getattr(scene, "known_days", 0.0), self.settings)
                reconsider = time.time() + _hb._branch_a_sec(self.settings, _T, _S)
                # 沉默不等于"这条消息处理完了"：first_unseen_ts 必须留着，
                # 否则下一轮她会以为他没有未接的话，主动消息也可能插进来。
                # 第四十三轮（外部复查）：模型思考的这几十秒里他又发了话——这轮的
                # silent 已经过期。不能写 last_silent_ts（会把他新发的话误判成
                # "她主动沉默"锁进 1~6 小时），也不能清 pending_turn_at（可能正是
                # 限流刚挂上的收尾定时）。交给新消息自己那轮。
                if self.store.user_message_after(base_id):
                    self.store.log("silent_newer_user", {"turn_id": turn_id})
                    self.note_turn()
                    self.maybe_consolidate()
                    return
                self.store.patch_state({"last_silent_ts": time.time(),
                                        "silent_reconsider_at": reconsider,
                                        "turn_attempts": 0,
                                        "llm_retry_count": 0,
                                        "proactive_wait_attempts": 0,
                                        # "等我一会儿"的定时撤掉，但不表示她回了。
                                        "pending_turn_at": None,
                                        "pending_burst": [],
                                        "pending_proactive": False,
                                        "pending_turn_id": None,
                                        "pending_base_id": None,
                                        "pending_reason": None})
                self.note_turn()
                self.maybe_consolidate()
                log.info("她这轮没回：%s", why[:60])
                return

            if action == "wait":
                # 她可以"等我一会儿"，但最少 60 秒、最多 30 分钟。
                # 没有下限会出事：模型给个 wait_seconds=1，一秒后就到点，
                # 心跳马上重开一轮，她又说等——四秒内两次决策，看着像卡住了。
                base = wait_seconds if wait_seconds > 0 \
                    else self.rng.uniform(60, 300)
                cap = util.safe_float(
                    getattr(self.settings, "max_wait_seconds", 1800.0), 1800.0)
                wait = min(max(base, 60.0), max(60.0, cap))
                # 说"等会儿"不能凭空消失：有垫场的话就先发出去，
                # 让人知道她看见了、只是晚点认真答。到点后再回答原问题。
                # 第四十三轮（外部复查）：他在这轮等模型时又发了新话——这轮的
                # wait 已过期，别把旧垫场话发出去、也别覆写新回合的
                # pending_burst/定时（限流收尾定时可能正挂着）。
                if self.store.user_message_after(base_id):
                    self.store.log("wait_newer_user", {
                        "turn_id": turn_id,
                        # 第四十三轮补遗：legacy 管线里 response 恒为 None，
                        # 这里的日志不能再无条件取 response.messages（会 AttributeError）。
                        "holding": (len(response.messages or [])
                                    if (unified and response) else 0)})
                    self.note_turn()
                    self.maybe_consolidate()
                    return
                holding = response.messages if (unified and response) else []
                if holding:
                    self.outbox.enqueue_bubbles(
                        holding, kind="bubble", turn_id=turn_id, base_id=base_id,
                        holding=True)   # 第十六轮补遗 A1：垫场不算回答
                    # ever_her 不在这里设：垫场话真正发出去才算"她开口了"
                    # （outbox 发送成功后提交）。
                else:
                    self.store.log("wait_no_holding", {"turn_id": turn_id})
                self.store.patch_state({
                    "pending_turn_at": time.time() + wait,
                    "pending_burst": burst,
                    "pending_reason": "wait",
                    # C1：run_turn 只收 user/delayed/first，从不收 heartbeat
                    # （主动回合走 heartbeat._run_proactive_turn，那边的 wait
                    # 由 _proactive_wait 置 True）。这里的 wait 永远是"接他
                    # 的话"的延续，置 False。旧条件 trigger=="heartbeat"
                    # 永远不成立，是死条件。
                    "pending_proactive": False,
                    "turn_attempts": attempts + 1,
                    "llm_retry_count": 0,
                    "first_unseen_ts": self.store.state().get("first_unseen_ts") or time.time(),
                })
                self.store.log("wait", {"seconds": round(wait, 1), "why": why,
                                        "turn_id": turn_id,
                                        "holding": len(holding)})
                self.note_turn()
                self.maybe_consolidate()
                log.info("她说等一会儿：%.0f 秒后再说（%s）", wait, why[:30])
                return

            if unified:
                bubbles = response.messages if response else []
            else:
                bubbles = await writer.write(self, scene, decision)
            if not bubbles:
                # 第二十二轮（#2）：reply 但没可用台词（格式失败，如 <msg>mood</msg>
                # 被 _extract 滤空）——不能静默 abort 让他的消息悬空（原来清 pending、
                # 归零计数、不重试，失败自愈因计数=0 不触发，他那句就没人接了）。
                # 当格式失败处理：走限次重试（设计数+挂定时），到点再接他那句。
                self.store.log("abort_empty_retry",
                               {"trigger": trigger, "turn_id": turn_id})
                # B2 补遗：想回但台词被滤空＝这一轮一个字没发出去，和"入队后整轮
                # 作废"同类。先撤本轮 thread/open_loop/情绪/appraisal，别留废稿给
                # 下一轮当"心里正想着"、也别让整理读走假心声；然后再挂重试。
                self.rollback_unsent_turn(turn_id)
                # 第四十五轮（外部复查）：他在这轮等模型时又发了话（可能挂着
                # 限流收尾定时）——别再拿旧 burst 覆盖新回合的 pending。
                if not self.store.user_message_after(base_id):
                    self._retry_after_llm_failure(burst)
                self.note_turn()
                self.maybe_consolidate()
                return

            # 发出前最后看一眼：他这时候开始打字了，就等他把手放下。
            # 这是响应式的（他真在打字才等），不是固定延迟；
            # 最多等 10 秒，免得某个客户端一直推"正在输入"把她卡在这里。
            for _ in range(10):
                if not (getattr(self, "_typing_until", 0.0) > time.time()):
                    break
                await asyncio.sleep(1.0)

            # 她不是秒回的机器：决定要说之后停 1~2 秒再发，
            # 这段时间在对方看来就是"正在输入"。
            await asyncio.sleep(self.rng.uniform(1.0, 2.0))

            self.outbox.enqueue_bubbles(bubbles, kind="bubble", turn_id=turn_id,
                                        base_id=base_id)
            # 第二十二轮补遗（B2）：真正答了这批，记签名供下一轮去重（防 delayed/user 双答）。
            self._last_reply_sig = (tuple(burst), round(first0, 3))
            self._last_reply_at = time.time()
            # "她开口了"（ever_her）和"他那句接上了"（first_unseen_ts 清除）
            # 都移到 outbox 真正发送成功之后：入队只是决定要说，三次失败、
            # TTL 过期、整轮作废时他一个字都没收到，状态不能显示已经回了。
            #
            # 他在这轮生成期间又发了一条的话，这一轮的状态提交不能碰
            # 新回合的 pending/未接标记——包括限流刚挂上的收尾定时。
            # 用 user_message_after(base_id) 判断，不能用 last_message()：
            # 新消息之后若又落了一条旧 her 记录，看"最后一条是谁"会误判。
            newer_user = self.store.user_message_after(base_id)
            if not newer_user:
                # pending_turn_at 必须清：她刚才说"等我一会儿"，结果又开口了
                # ——那个定时还挂着的话，之后他发的每一条都会被并进
                # pending_burst，一直等到定时到点才处理（看着就是"她不回了"）。
                self.store.patch_state({"turn_attempts": 0,
                                        "llm_retry_count": 0,
                                        "pending_turn_at": None,
                                        "pending_burst": [],
                                        "pending_proactive": False,
                                        "pending_turn_id": None,
                                        "pending_base_id": None,
                                        "pending_reason": None,
                                        "proactive_wait_attempts": 0})
            self.store.log("turn_ok", {
                "trigger": trigger, "n": len(bubbles),
                "chars": sum(len(b.text) for b in bubbles),
                "turn_id": turn_id,
                "heard": getattr(response, "heard", "") if unified else "",
                "want": getattr(response, "want", "") if unified else "",
                "open_loop": getattr(response, "open_loop", "") if unified else "",
            })
            self.note_turn()

            if unified:
                self.maybe_consolidate()
            else:
                transcript = "\n".join(
                    [f"他：{t}" for t in burst]
                    + [f"你：{b.text}" for b in bubbles]
                )
                # 引用要留着：asyncio 明确要求保存 task 引用，不然可能在
                # 等待期间被 GC 掉，后台反思就静默消失。
                self.spawn(self._reflect_later(scene, transcript))

    def _retry_after_llm_failure(self, burst: list[str]) -> None:
        """模型失败时，把未接消息留到 45 秒后重试；再失败就 10 分钟后再试。

        用独立的 llm_retry_count，不碰 turn_attempts —— 后者是"她连着说了
        几次等会儿"，两件事共用一个计数器，会让她主动说过一次"等会儿"之后，
        他下次发消息时她的第一次"等会儿"直接被强行改成回复。
        """
        tries = int(self.store.state().get("llm_retry_count") or 0)
        _s = getattr(self, "settings", None)
        short = float(getattr(_s, "llm_retry_short", 45.0))
        long_retry = float(getattr(_s, "llm_retry_long", GIVE_UP_RETRY_SECONDS))
        if tries >= 2:
            st = self.store.state()
            unseen = st.get("first_unseen_ts")
            # 放弃"立刻重试"，不是放弃"回来"：模型/网络故障多半是暂时的。
            # 以前这里把 pending_turn_at 清成 None，只留 first_unseen_ts，
            # 于是 heartbeat 每一拍都在"他还有一句没被接"那道闸门上直接
            # return —— 模型恢复了对话框也死着，只能等他再发一条。
            # 现在挂一个更远的定时，到点从心跳那条路安静地再接一次。
            log.warning("连续两轮没拿到模型输出，%.0f 分钟后自己再试",
                        long_retry / 60)
            patch = {
                "llm_retry_count": 0,
                "pending_turn_at": time.time() + long_retry,
                "pending_reason": "retry",
                # 不带 burst：这期间他可能又说了话，带旧的那几句会答重。
                # 未接的消息在库里，到点按"他之前发来的"从历史里接。
                "pending_burst": [],
                # 纯主动开口失败时没有"未接的消息"：醒来要走 heartbeat 那条
                # 分支，别写成"他发来的消息你还没接"，那会让她凭空应答。
                "pending_proactive": not burst and not unseen,
            }
            if unseen:
                # 只有真的有未接消息才保留这个标记。用 time.time() 造一个
                # 假的会让之后每一轮都以为"他还有话没被接"。
                patch["first_unseen_ts"] = unseen
            self.store.patch_state(patch)
            self.store.log("llm_giveup", {
                "retry_in": long_retry,
                "unseen": bool(unseen), "burst": len(burst)})
            return
        st = self.store.state()
        unseen = st.get("first_unseen_ts")
        patch = {
            "pending_turn_at": time.time() + short,
            "pending_burst": burst,
            "pending_proactive": not burst and not unseen,
            "pending_reason": "retry",
            "llm_retry_count": tries + 1,
        }
        if unseen:
            patch["first_unseen_ts"] = unseen
        self.store.patch_state(patch)
        log.warning("这一轮没拿到模型输出，%.0f 秒后重试", short)

    def _retry_after_send_failure(self) -> None:
        """整轮气泡一条都没发出去（重试耗尽/TTL 过期）：回来接他那句。

        以前只留一条 send_dropped 日志——状态却已经当成"她回了"，
        未接自愈也不触发，那句话就永久石沉大海。现在挂一个重试定时，
        到点走延迟回合从历史里接。连着失败就退到 10 分钟，别在通道
        彻底坏掉时每 45 秒刷一次模型。
        """
        st = self.store.state()
        if st.get("pending_turn_at"):
            # 已有等待/收尾定时（"等我一会儿"或限流收尾），别覆盖它。
            return
        if not st.get("first_unseen_ts"):
            # 没有未接的话（比如纯主动的垫场），不需要补。
            return
        n = int(st.get("send_fail_streak") or 0) + 1
        _s = getattr(self, "settings", None)
        short = float(getattr(_s, "llm_retry_short", 45.0))
        long_retry = float(getattr(_s, "llm_retry_long", GIVE_UP_RETRY_SECONDS))
        delay = short if n < 3 else long_retry
        self.store.patch_state({"pending_turn_at": time.time() + delay,
                                "pending_burst": [],
                                "pending_proactive": False,
                                "pending_reason": "retry",
                                "send_fail_streak": n})
        self.store.log("send_failed_retry", {"streak": n, "retry_in": delay})
        log.warning("整轮都没发出去，%.0f 秒后回来接他那句", delay)

    def spawn(self, coro):
        """起一个后台任务，并且把引用留到它结束（防 GC 吞掉）。"""
        task = asyncio.create_task(coro)

        def _done(t: asyncio.Task) -> None:
            self._bg.discard(t)
            if t.cancelled():
                return
            try:
                exc = t.exception()
            except asyncio.CancelledError:
                return
            if exc is not None:
                log.error("后台任务异常：%s", t.get_name(),
                          exc_info=(type(exc), exc, exc.__traceback__))

        self._bg.add(task)
        task.add_done_callback(_done)
        return task

    async def _reflect_later(self, scene, transcript: str) -> None:
        await asyncio.sleep(15 + self.rng.uniform(0, 20))
        try:
            await reflect.run(self, scene, transcript)
            await weight.backfill(self)     # 攒够 8 条才真的调模型，否则直接返回
            # memory.compact 停用（2026-11-20）：日记金字塔接管了"压旧对话"
            # （每天写日记、原话留库）。函数保留给旧库维护用。
        except Exception:
            log.exception("后台反思失败")

    # ------------------------------------------------------------------ #
    # 控制命令（静默执行，不产生任何固定文案）
    # ------------------------------------------------------------------ #
    async def handle_command(self, text: str, chat_id: int | None) -> None:
        cmd = text.strip().split()[0].lower()
        if chat_id:
            self.owner_chat_id = int(chat_id)
            self.store.kv_set("owner_chat_id", int(chat_id))

        if cmd in {"/pause", "/stop"}:
            self.store.patch_state({"paused": True})
            self.store.log("cmd", "paused")
        elif cmd in {"/resume", "/start"}:
            self.store.patch_state({"paused": False, "next_proactive_at": 0})
            has_history = self.store.last_message_id() > 0
            if cmd == "/start" and not has_history:
                self.spawn(self.run_turn(trigger="first", burst=[]))
        elif cmd in {"/status", "/state"}:
            self.store.log("cmd", {"state": self.store.state()})
        elif cmd == "/clearq":   # C20：清队列改名 /clearq，与 run.py reset(清记忆)区分
            n = self.store.drop_all_pending()
            self.store.log("cmd", f"清空队列 {n}")
        else:
            self.store.log("cmd", {"unknown": cmd})