"""心跳：她的"没事就自己过日子"的那部分。

每 tick 做四件事：
1. 跨日了就准备新一天的安排；到点的小插曲落地。
2. 她说过"等我一会儿"的，到点就处理。
3. 有东西要发就等它发完，不叠加。
4. 算一个"想不想开口"的冲动值；过了线才去问模型，模型说不想就真不发。
"""

from __future__ import annotations

import asyncio
import logging
import math
import time

from . import memory, planner, reflect, responder, util, weight, writer

log = logging.getLogger("engine.heartbeat")


# --------------------------------------------------------------------------- #
# 第十六轮：主动/再开口的五维连续调制。
# W=(亲近+舒服+好奇)/3 驱动门槛；S=0.6*信任+0.4*D 驱动容忍；T=五维均分 驱动综合深度。
# 频率不再靠硬帽，由这些连续函数 + 模型自决自然收敛；hard_cap 只是防失控的保险丝。
# --------------------------------------------------------------------------- #
def _drivers(rel: dict, days: float, s) -> tuple[float, float, float]:
    """关系五维 + 认识天数 → (W 门槛, S 容忍, T 综合深度)，均 0~1。"""
    rel = rel or {}

    def g(k):
        return util.clamp(util.safe_float(rel.get(k), 0.3))

    q, t, c, cu, f = g("亲近"), g("信任"), g("舒服"), g("好奇"), g("熟悉")
    W = (q + c + cu) / 3.0
    D = 1.0 - math.exp(-max(0.0, days) / max(1.0, s.reengage_days_tau))
    S = 0.6 * t + 0.4 * D
    T = (q + t + c + cu + f) / 5.0
    return W, S, T


def _known_days(eng) -> float:
    try:
        row = eng.store.db.execute("SELECT created FROM persona WHERE id=1").fetchone()
        created = float(row["created"]) if row else 0.0
    except Exception:
        created = 0.0
    # 第十六轮补遗（B11）：与 assemble 同口径，优先用关系起点 known_since。
    known_since = util.safe_float(eng.store.kv_get("known_since", 0), 0)
    base = known_since or created
    return (time.time() - base) / 86400.0 if base else 0.0


def _threshold(s, W: float) -> float:
    """冲动阈值：亲近+舒服+好奇越高，越容易开口（0.72→0.38）。
    合法配置下 base-span>=0 恒非负；测试可设负 base 强制过线（绕过校验）。"""
    return s.reengage_threshold_base - s.reengage_threshold_span * W


def _cooldown_sec(s, W: float) -> float:
    """基础冷却：门槛越高冷却越短（75→18 分钟）。"""
    return max(60.0, (s.reengage_cooldown_max - s.reengage_cooldown_span * W) * 60.0)


def _decay(s, S: float) -> float:
    """被无视衰减：安全感越高越不扣分（0.55→0.95）。"""
    return util.clamp(s.reengage_decay_base + s.reengage_decay_span * S, 0.0, 1.0)


def _silence_floor_sec(s, S: float) -> float:
    """沉默容忍下限：信任+认识天数越高，前几小时越沉得住气（1→4 小时）。"""
    return (s.reengage_silence_floor_base + s.reengage_silence_floor_span * S) * 3600.0


def _branch_a_sec(s, T: float, S: float) -> float:
    """分支A（她主动沉默）翻篇延迟：综合分越高越快翻篇，但受沉默容忍下限托底。"""
    return max((s.reengage_branch_a_max - s.reengage_branch_a_span * T) * 3600.0,
               _silence_floor_sec(s, S))


def _branch_b_sec(s, T: float) -> float:
    """分支B（她发了他没回）再开口窗口：综合分越高越快（90→20 分钟）。"""
    return max(60.0, (s.reengage_branch_b_max - s.reengage_branch_b_span * T) * 60.0)


def _stage(s, T: float) -> tuple[str, int]:
    """关系阶段 → (名称, 软参考次数/天)。软参考只提醒不禁止。"""
    if T < s.reengage_stage_familiar:
        return "生分期", s.reengage_ref_early
    if T < s.reengage_stage_intimate:
        return "熟络期", s.reengage_ref_familiar
    return "亲密期", s.reengage_ref_intimate


class Heartbeat:
    def __init__(self, engine):
        self.engine = engine
        # 已入队、还没确认送达的主动回合元信息（turn_id → why/条数/用过的小事）。
        # 冷却/每日计数/ignored streak 在第一次实际送达时才提交（outbox 钩子），
        # 这里只暂存提交时要用的上下文。进程重启会丢——在途那条本来就被
        # recover_sending 回收成 dropped，计数不提交是对的。
        self._proactive_meta: dict[str, dict] = {}

    # ------------------------------------------------------------------ #
    async def run(self) -> None:
        eng = self.engine
        while eng.running:
            try:
                await self.tick()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("心跳异常（已跳过本轮）")
            await asyncio.sleep(max(5.0, eng.settings.heartbeat_tick))

    # ------------------------------------------------------------------ #
    async def tick(self) -> None:
        eng = self.engine
        store = eng.store
        now = time.time()

        await eng.ensure_day()
        await eng.spawn_beats()
        eng.settle_energy()

        # 快照必须在这三句之后读。
        # ensure_day 里可能调模型（生成今天的安排，最慢几十秒），
        # 在那之前抓的 st 已经过期了 —— /pause、冷却、pending_turn_at
        # 都会被旧值覆盖，最多少生效一个 tick。
        st = store.state()
        now = time.time()

        # 日程说她这会儿在睡觉：不要主动开口。
        # 以前只有体力掉到 0.12，冲动值照样涨，凌晨三点她会给"今天发生"
        # 的小事发消息。睡眠是硬生理约束，不是"忙"。
        day = eng.schedule.day(now)
        plan = store.schedule(day) or {}
        if plan:
            dt0 = util.local(now, eng.tzi)
            now_min0 = dt0.hour * 60 + dt0.minute
            try:
                asleep = eng.schedule._is_asleep(plan, now_min0)
            except Exception:
                asleep = False
            if asleep:
                pending = st.get("pending_turn_at")
                # 她睡前说"等我一会儿"但已经睡着了：超过半小时就撤掉，
                # 别在凌晨突然补一句。
                # 第十七轮补遗（A1 闭环）：只撤主动 wait；用户的 wait 留着，
                # 醒来后 pending 已过期，tick 到点分支会自然补答他的问题。
                if pending and now - float(pending) > 1800 and st.get("pending_proactive"):
                    store.patch_state({"pending_turn_at": None, "pending_burst": [],
                                       "pending_proactive": False,
                                       "pending_turn_id": None,
                                       "pending_base_id": None,
                                       "pending_reason": None})
                return

        # 他正在打字：所有主动开口都得让路。
        # 必须放在 pending_turn_at 前面 —— 她说过"等我一会儿"，到点那一刻
        # 他正在打字的话，那也算抢话；放到后面会让这条路径绕过检查。
        if getattr(eng, "_typing_until", 0.0) > now:
            return

        # 1) 她说过"等我一会儿"的，到点了
        pending = st.get("pending_turn_at")
        if pending and now >= float(pending):
            # 上一轮的气泡还没发完就先别接：会连着叠出两轮主动输出。
            # 队列空了下一 tick 自然还会进来。
            if store.pending_count() > 0:
                return
            # 已经有一轮在跑（慢模型 + 重试，单轮能跑十几分钟）：不能在它
            # 头上再开一轮，也不能现在把定时清掉——那一轮成功/沉默时自己会
            # 清，失败会重新排。下一拍再看，等它把锁放下来。
            lock = getattr(eng, "turn_lock", None)
            if lock is not None and lock.locked():
                return
            burst = st.get("pending_burst") or []
            first = float(st.get("first_unseen_ts") or now)
            # 这轮定时如果是她自己"等会儿再说"（不是他发来消息触发的），
            # 醒来要走主动回合那条管线——不能借普通 run_turn：那会用错
            # 提示词、kind=bubble、漏掉冷却/每日计数/主动退避。
            resume_proactive = bool(st.get("pending_proactive"))
            resume_turn_id = str(st.get("pending_turn_id") or "")
            resume_base_id = st.get("pending_base_id")
            resume_reason = str(st.get("pending_reason") or "")
            store.patch_state({"pending_turn_at": None, "pending_burst": [],
                               "pending_proactive": False,
                               "pending_turn_id": None, "pending_base_id": None,
                               "pending_reason": None})
            # first_unseen_ts 不在这里清：这一轮可能沉默、抛异常、模型连败，
            # 提前清掉的话"他还有一句没被接"的自愈就断了，burst=[] 的
            # 启动补回还会在失败重试里被误判成纯主动。真正接上了，
            # outbox 发送成功时自会清。
            if resume_proactive and not burst:
                await self._run_proactive_turn(
                    resume=True, turn_id=resume_turn_id, base_id=resume_base_id)
            else:
                await eng.run_turn(trigger="delayed", burst=burst,
                                   unseen_for=now - first,
                                   resume_reason=resume_reason)
            return

        # 2) 还有话没发完
        if store.pending_count() > 0:
            return

        # 他还有一句话没被接住：原则上不能"主动找话题"绕开他的问题自说自话，
        # 要么回、要么沉默。例外（第十六轮分支A）：她主动沉默后到翻篇定时，
        # 可自然翻篇另起话题（下面 reconsider 分支，模型自决）。
        last = store.last_message()
        # 第十七轮补遗（A1 闭环）：最后一条是她的垫场也算"没被接"——
        # 垫场不是回答，他的问题还等着补答（原来只认 last.role==user，标记保住了
        # 却没有任何路径去补答）。
        if (last and (str(last.get("role")) == "user" or store.last_is_holding())
                and st.get("first_unseen_ts")):
            silent = util.safe_float(st.get("last_silent_ts"), 0.0)
            unseen = util.safe_float(st.get("first_unseen_ts"), 0.0)
            # 正在跑的那一轮可能还没到 15 分钟就已经超时重试了好几轮：
            # 这时候排第二轮，等它成功/沉默之后第二轮照样开跑——同一条消息
            # 回两遍。有回合在跑就让给那一轮，它结束时会自己接管状态。
            lock = getattr(eng, "turn_lock", None)
            running = bool(lock is not None and lock.locked())
            # 第十六轮 分支A：她主动沉默后不再永久封锁。到翻篇定时（五维综合分
            # 驱动、信任+天数托底）就解除封锁、清未接标记，落到主动路径让她自然
            # 翻篇另起话题（模型自决：翻篇/轻戳/仍沉默）。激烈冲突由模型自判。
            reconsider = util.safe_float(st.get("silent_reconsider_at"), 0.0)
            # 第十六轮补遗（外部审查 A2）：老库的沉默没有 silent_reconsider_at
            # （第十六轮之前写下的），reconsider=0 会让分支A永远不成立、永久锁死
            # 翻篇——恰恰违背本轮"取消永久封锁"的目标。缺失就按当前关系回填一个
            # 翻篇定时（以沉默时刻为基准），老库/新库都覆盖。
            if silent >= unseen and silent and not reconsider:
                _W, _S, _T = _drivers(store.relationship(), _known_days(eng), eng.settings)
                reconsider = silent + _branch_a_sec(eng.settings, _T, _S)
                store.patch_state({"silent_reconsider_at": reconsider})
                st["silent_reconsider_at"] = reconsider
                store.log("silent_reconsider_backfilled", {"reconsider_at": reconsider})
            if (not running and not st.get("pending_turn_at")
                    and silent >= unseen and reconsider and now >= reconsider):
                # 第十六轮：先确认硬边界不拦再清未接标记——否则翻篇没翻成、他的
                # 消息却先被当成已处理（未接标记提前丢失，这是我初版引入的回归）。
                # 拦着就保留标记，下一拍 reconsider 仍在，会再试。
                if self._reengage_blocked(eng, st, now):
                    eng.maybe_consolidate()
                    return
                store.patch_state({"first_unseen_ts": None, "last_silent_ts": None,
                                   "silent_reconsider_at": None,
                                   "next_proactive_at": None})
                st["first_unseen_ts"] = None
                st["next_proactive_at"] = None
                store.log("silent_reengage", {"silent_for": round(now - silent, 1)})
                log.info("她沉默了一阵，到点翻篇再开口（模型自决）")
                # 不 return：落到下面主动路径，_proactive_allowed 会重读最新状态。
            elif (not running and not st.get("pending_turn_at") and silent < unseen
                    and now - unseen > getattr(eng.settings, "unseen_rearm_seconds", 900.0)
                    and (int(st.get("llm_retry_count") or 0) > 0
                         or int(st.get("turn_attempts") or 0) > 0
                         or int(st.get("send_fail_streak") or 0) > 0)):
                # 防丢消息自愈：只有真有过回合失败/发送失败（残留死锁）才强制重排
                # 一轮去接。第二十一轮（初心）收窄触发——单纯未接（如他嗯嗯收尾）
                # 不算故障，不强制答话，落到主动路径让她自说自话。
                store.patch_state({"pending_turn_at": now + getattr(
                    eng.settings, "unseen_retry_delay", 30.0),
                                   "pending_burst": [],
                                   "pending_proactive": False,
                                   "pending_reason": "rearm"})
                store.log("unseen_rearm",
                          {"unseen_for": round(now - unseen, 1)})
                log.info("他有一条 %.0f 分钟没被接的消息（有过失败），30 秒后自己再试一轮",
                         (now - unseen) / 60)
                eng.maybe_consolidate()
                return
            elif (not running and not st.get("pending_turn_at")
                    and silent >= unseen and reconsider and now < reconsider):
                # 第三十八轮（外部复查）：她刚自己选了沉默、翻篇倒计时还没到——
                # 不能 fall through 直接跑主动开口（40 秒后"反悔"，且到翻篇点
                # 还会再触发一次）。守住这段她自己选的沉默冷却期，等翻篇点由
                # 上面的分支自然接手。
                eng.maybe_consolidate()
                return
            elif running or st.get("pending_turn_at"):
                # 有回合在跑 / 有定时挂着：让给那一轮，不插脚（防双答，正确性）。
                eng.maybe_consolidate()
                return
            else:
                # 第二十一轮（初心：可以自说自话）：没失败、没在跑、没定时——不硬堵
                # 主动。落到下面主动路径，让她自己定：接他的问题，或自然起个话头。
                eng.maybe_consolidate()
                # 不 return：fall through 到主动路径（_proactive_allowed 已去硬闸门）。

        # 被暂停：不主动开口
        if st.get("paused"):
            return

        # 3) 冷却与每日上限（便宜预检；锁内、模型后还会由
        # _proactive_allowed 拿最新状态复查，这里只省每拍组装 scene 的开销）
        if now < float(st.get("next_proactive_at") or 0):
            return
        today = eng.schedule.day(now)
        if st.get("proactive_day") != today:
            store.patch_state({"proactive_day": today, "proactive_today": 0})
            st["proactive_today"] = 0
        if int(st.get("proactive_today") or 0) >= eng.settings.reengage_hard_cap:
            return

        # 用户设置的静默时段（可选）
        qw = eng.settings.quiet_window
        dt = util.local(now, eng.tzi)
        if qw:
            hour = dt.hour + dt.minute / 60.0
            lo, hi = qw
            inside = (lo <= hour < hi) if lo <= hi else (hour >= lo or hour < hi)
            if inside:
                return

        # 4) 她自己说了"等我一会儿"、还没到点之前，不许主动再开口 ——
        # 否则会和他刚发进来的消息抢同一个回合，而且那个定时会一直挂着。
        if float(st.get("pending_turn_at") or 0) > now:
            return

        # 冲动值、锁、双重准入、模型、入队都在统一入口里：
        # 首次主动和 wait 续跑共用同一套收尾，不再各写一份。
        await self._run_proactive_turn()

    def _cheap_impulse_possible(self, eng) -> bool:
        """B6：不组 scene 的保守预筛。

        返回 True 只表示“值得完整算一次”，不代表过线。任何一项成立就放行：
        未接消息、今天真有小事、还有挂念、情绪未散、已经安静很久。
        这样纯安静期不会每 40 秒做一次 recent/facts/episodes/journals 全量查询。
        """
        store = eng.store
        st = store.state()
        if st.get("first_unseen_ts"):
            return True
        # 第二十二轮补遗（F4）：末条是他→可能有未接的 pending 推动，必须完整算。
        # 否则分支A刚清未接标记那一拍，upper 漏算 w_pending 会偶尔延迟翻篇。
        last = store.last_message()
        if last and str(last.get("role")) == "user":
            return True
        now = time.time()
        try:
            day = eng.schedule.day(now)
            events = store.events_today(day)
            if any(str(e.get("kind") or "") != "maybe" for e in events):
                return True
        except Exception:
            return True
        loops = st.get("open_loops")
        if isinstance(loops, list) and loops:
            return True
        affect = st.get("affect")
        affect_score = 0.0
        if isinstance(affect, dict):
            if str(affect.get("label") or "").strip():
                return True
            affect_score = util.clamp(
                0.6 * abs(util.safe_float(affect.get("valence"), 0.0))
                + 0.4 * util.safe_float(affect.get("intensity"), 0.0),
                0.0, 1.0)
        try:
            her_last = store.last_role_ts("her")
            rel = store.relationship()
        except Exception:
            return True
        gap = (now - her_last) if her_last else 86400.0
        gap_score = (1.0 - math.exp(-max(0.0, gap) / max(60.0, eng.settings.impulse_gap_tau)))
        weights = {"亲近": 0.35, "信任": 0.25, "舒服": 0.20,
                   "熟悉": 0.15, "好奇": 0.05}
        warmth = util.clamp(sum(
            w * util.clamp(util.safe_float((rel or {}).get(k), 0.3))
            for k, w in weights.items()))
        W, _S, _T = _drivers(rel, _known_days(eng), eng.settings)
        threshold = _threshold(eng.settings, W)
        # 这是不含 event/open/pending 的上界；忽略 ignored 惩罚只会高估，
        # 高估的代价最多是多组一次 scene，不会漏过线。
        upper = (eng.settings.w_gap * gap_score
                 + eng.settings.w_warmth * warmth
                 + eng.settings.w_affect * affect_score)
        return upper >= threshold

    # ------------------------------------------------------------------ #
    async def _run_proactive_turn(self, *, resume: bool = False,
                                  turn_id: str = "",
                                  base_id: int | None = None) -> None:
        """主动回合的唯一入口：首次开口和"等我一会儿"续跑都走这里。

        以前续跑借普通 run_turn：proactive 提示词变普通回复、kind=bubble、
        不调 _schedule_next、不加每日计数、失败走用户的 45 秒重试而不是
        主动退避。现在统一：proactive 提示词、kind=proactive、
        锁内/模型后双重准入、冷却和计数在首次实际送达时提交。
        """
        eng = self.engine
        store = eng.store
        now = time.time()
        # 第二十二轮（B2）：新的一次主动开口是新的等待链，不能继承
        # 上一次（可能被用户打断/沉默收尾）的 wait 尝试计数；续跑才保留。
        if not resume and not getattr(store, "readonly", False):
            store.patch_state({"proactive_wait_attempts": 0})
        # 用户消息基线在锁外记：等锁期间他发来的新消息，
        # 锁内复查才认得出来（锁后才记的话就被 base_id 吞掉了）。
        if base_id is None:
            base_id = store.last_message_id()
        base_id = int(base_id)
        if not self._proactive_allowed(base_id, resume=resume):
            return
        # B6：先做便宜预筛，避免每 40 秒都完整 assemble 一次。
        # 只在她可能“忍不住”时才组场景：有未接、有今天发生的事、有挂念、
        # 有情绪，或者已经安静了足够久。这个门槛刻意保守（1800 秒）；
        # 真过线仍由完整 impulse 决定，预筛不会替模型做决定。
        if not resume and not self._cheap_impulse_possible(eng):
            eng.maybe_consolidate()
            return
        scene = memory.assemble(eng, trigger="heartbeat")
        if not resume:
            score, parts = self.impulse(scene)
            # 第十六轮：冲动阈值由门槛 W（亲近+舒服+好奇）连续驱动，越熟越容易开口。
            W, _S, _T = _drivers(getattr(scene, "relationship", None),
                                 getattr(scene, "known_days", 0.0), eng.settings)
            thr = _threshold(eng.settings, W)
            # 只在真的过线时记一笔。以前是每个心跳（40 秒）都写一行 JSON，
            # 一天 2160 行，turn_log 只增不删 —— 这是库膨胀的第一大来源，
            # 而且 99% 的行都是"没到线"，回看时全是噪音。
            if eng.settings.debug_trace and score >= thr:
                store.log("impulse", {k: round(v, 3) for k, v in parts.items()}
                          | {"score": round(score, 3)})
            if score < thr:
                # 没有主动开口，也可能是"该收一下今天的记忆了"。
                eng.maybe_consolidate()
                return
        if not turn_id:
            turn_id = f"pro-{int(now)}-{eng.rng.randrange(1000, 9999)}"

        # 主动开口与用户回合互斥，避免两个回合同时写库
        async with eng.turn_lock:
            # 等锁这几秒里他可能发了消息、/pause、排了新的延迟回合。
            if not self._proactive_allowed(base_id, resume=resume):
                return
            # scene 是锁外组装的：等锁期间状态变了，锁内重建一份。
            scene = memory.assemble(eng, trigger="heartbeat")
            unified = str(getattr(eng.settings, "pipeline", "legacy")).lower() == "unified"
            response = None
            decision = None

            if unified:
                response = await responder.respond(eng, scene, proactive=True)
                if response is None:
                    self._backoff(eng, time.time())
                    return
                # 主动开口时的"等会儿"也一样：没有垫场话就别挂一个定时，
                # 否则她会在没人看见的地方自己干等一长段时间。
                # A2：wait 链已有过一次（waits>=1）就强制收尾，哪怕带垫场话，
                # 否则模型持续 wait+messages 会无限循环。
                waits = int(util.safe_float(
                    eng.store.state().get("proactive_wait_attempts"), 0))
                if response.is_wait and (not response.messages or waits >= 1):
                    forced = await responder.respond(
                        eng, scene, proactive=True, force_reply=True)
                    if forced is not None:
                        response = forced
                    if response.is_wait and (not response.messages or waits >= 1):
                        response.action = "silent"
                # 模型跑的这几十秒里也可能来新消息、/pause、入睡：再查一次。
                if not self._proactive_allowed(base_id, resume=resume):
                    return
                responder.apply(eng, scene, response, turn_id=turn_id)
                if response.is_silent:
                    self._schedule_next(eng, response)
                    eng.note_turn()
                    eng.maybe_consolidate()
                    return
                if response.is_wait:
                    self._proactive_wait(eng, scene, response, turn_id, base_id)
                    return
                # 落地为 reply/silent：清掉 wait 链计数（A2）。
                eng.store.patch_state({"proactive_wait_attempts": 0})
                bubbles = response.messages
                why = response.open_loop or response.want or response.heard
            else:
                decision = await planner.decide(eng, scene, proactive=True)
                if decision is None:
                    self._backoff(eng, time.time())
                    return
                if not self._proactive_allowed(base_id, resume=resume):
                    return
                planner.apply_effects(eng, scene, decision)
                if decision.is_silent:
                    self._schedule_next(eng, decision)
                    return
                # A2（legacy 同帽）：wait 链已有过一次就收尾，不无限循环。
                if decision.is_wait and int(util.safe_float(
                        eng.store.state().get("proactive_wait_attempts"), 0)) >= 1:
                    decision.action = "silent"
                if decision.is_wait:
                    self._proactive_wait(eng, scene, decision, turn_id, base_id)
                    return
                eng.store.patch_state({"proactive_wait_attempts": 0})
                bubbles = await writer.write(eng, scene, decision)
                why = decision.why

            if not bubbles:
                # 模型说"该开口"，却一句都没写出来。什么都不做的话，
                # 下一拍（几十秒后）又走到这里，变成空转刷模型。
                self._backoff(eng, time.time(), "没写出任何一句")
                return
            # 写作阶段也可能变了天：入队前最后一道准入。
            if not self._proactive_allowed(base_id, resume=resume):
                return

            ids = eng.outbox.enqueue_bubbles(bubbles, kind="proactive", ttl=1500.0,
                                             turn_id=turn_id, base_id=base_id)
            if not ids:
                # 整轮被判重、一条都没入队：不算一次主动开口，
                # 不消耗冷却/额度，退避一下别每拍空转刷模型。
                self._backoff(eng, time.time(), "整轮被判重复")
                return
            # 第四十三轮（外部复查）：垫场话已经送达并提交过计数/冷却，
            # 续跑正题时不必再注册 meta（was_sent 之后也不会再 pop，会滞留）。
            # 只在"这一轮还什么都没送达"时才注册（垫场入队失败时仍需要）。
            if not eng.store.turn_has_sent(turn_id, include_sending=False):
                self._register_proactive(turn_id, scene, why, len(ids))
            store.log("proactive_queued", {
                "n": len(ids), "why": util.squash(str(why or ""), 120),
                "turn_id": turn_id, "resume": resume})
            # 冷却/每日计数/ignored streak/小事标记都在第一次实际送达时
            # 提交（note_proactive_delivered）：入队不等于说出口。

            if unified:
                eng.note_turn()
                eng.maybe_consolidate()
            else:
                transcript = "（她主动开口）\n" + "\n".join(b.text for b in bubbles)
                # 用 eng.spawn 而不是裸 create_task：要留引用，否则这个后台反思
                # 可能在 await 里被 GC 掉，而且不报错。
                eng.spawn(self._delayed_reflect(scene, transcript))

    def _proactive_wait(self, eng, scene, resp, turn_id: str, base_id: int) -> None:
        """主动开口说"等会儿"：垫场话入队，续跑定时挂上。

        续跑复用同一个 turn_id（存在 state 里）：垫场和正题是同一次
        主动开口，每日计数只在首次实际送达时提交一次。
        """
        store = eng.store
        now = time.time()
        messages = getattr(resp, "messages", None) or []
        if messages:
            ids = eng.outbox.enqueue_bubbles(
                messages, kind="proactive", ttl=1500.0,
                turn_id=turn_id, base_id=base_id,
                holding=True)   # 第十六轮补遗 A1：垫场不算回答
            if ids:
                why = (getattr(resp, "open_loop", "") or getattr(resp, "want", "")
                       or getattr(resp, "heard", "") or getattr(resp, "why", ""))
                self._register_proactive(turn_id, scene, why, len(ids))
        else:
            store.log("wait_no_holding", {"turn_id": turn_id})
        base = resp.wait_seconds if resp.wait_seconds > 0 else 180.0
        cap = util.safe_float(
            getattr(eng.settings, "max_wait_seconds", 1800.0), 1800.0)
        store.patch_state({
            "pending_turn_at": now + min(max(base, 60.0), max(60.0, cap)),
            "pending_burst": [],
            "pending_proactive": True,
            "pending_reason": "proactive",
            "pending_turn_id": turn_id,
            "pending_base_id": base_id,
            # A2：主动 wait 链独立计数。用户回合有 attempts>=1 强制回，
            # 主动回合以前没有帽——模型持续 wait+垫场会无限循环烧模型/刷垫场。
            "proactive_wait_attempts": int(util.safe_float(
                store.state().get("proactive_wait_attempts"), 0)) + 1,
            # turn_attempts 记的是"她连着说了几次等会儿"，由 run_turn 的
            # wait 分支自己 +1。这里（她自己起头说要等）再写一次，等于让
            # 主动开口的那次也占掉他下一次消息的额度：他第一句就会撞上
            # "必须回"。first_unseen_ts 干脆不碰：中途他发来消息时这个值
            # 已经被更新（甚至是刚被置上），拿旧快照回写会把它冲掉/删掉。
        })
        eng.note_turn()
        eng.maybe_consolidate()

    def _reengage_blocked(self, eng, st, now: float) -> bool:
        """分支A翻篇前的硬边界预检：暂停/保险丝/静默时段/睡眠拦着就先不清未接标记。"""
        if st.get("paused"):
            return True
        today = eng.schedule.day(now)
        count = (int(st.get("proactive_today") or 0)
                 if st.get("proactive_day") == today else 0)
        if count >= eng.settings.reengage_hard_cap:
            return True
        qw = eng.settings.quiet_window
        if qw:
            dt = util.local(now, eng.tzi)
            hour = dt.hour + dt.minute / 60.0
            lo, hi = qw
            if (lo <= hour < hi) if lo <= hi else (hour >= lo or hour < hi):
                return True
        plan = eng.store.schedule(today) or {}
        if plan:
            try:
                dt0 = util.local(now, eng.tzi)
                if eng.schedule._is_asleep(plan, dt0.hour * 60 + dt0.minute):
                    return True
            except Exception:
                pass
        return False

    def _proactive_allowed(self, base_id: int, *, resume: bool = False) -> bool:
        """主动开口的准入。锁内、模型后各复查一次，用的都是最新状态。

        resume（"等我一会儿"续跑）跳过冷却和 pending 定时检查：
        垫场送达时已经设了冷却，续跑是同一件事的下半段，不能被自己挡回去；
        定时也刚被 tick 清掉。其余条件（暂停、新消息、在途队列、每日上限、
        睡眠、静默时段、他正在打字）首次和续跑一视同仁。
        """
        eng = self.engine
        store = eng.store
        st = store.state()
        now = time.time()
        # 观察者（console 与 QQ 同开）不主动开口，避免双重主动消息（A1）。
        if not getattr(eng, "standalone", True):
            return False
        # 第四十五轮（外部复查）：用户正在 4~5 秒合并窗口里连发——先到的消息
        # 已进 buffer、debounce 在等、或回合正在跑；这时抢主动会插队/双答。
        if getattr(eng, "_buffer", None):
            return False
        _db = getattr(eng, "_debounce", None)
        if _db is not None and not _db.done():
            return False
        if int(getattr(eng, "_turn_running", 0) or 0) > 0:
            return False
        if st.get("paused"):
            return False
        if store.user_message_after(base_id):
            return False
        if store.pending_count() > 0:
            return False
        if getattr(eng, "_typing_until", 0.0) > now:
            return False
        # 第二十一轮（初心：可以自说自话）：不再因"他还有话没被接"硬堵主动。
        # 一个人会主动找你——昨晚互道晚安、他嗯嗯收尾，第二天她自己起来说话，
        # 这不是"绕开他的问题"，是自然主动。接不接他的问题、还是自己起个话头，
        # 由模型看着处境自己定（提示词透传了他最后说什么、多久没接）。
        # 防丢消息/防双答靠 pending_turn_at / turn_lock / pending_count 与失败自愈，
        # 不靠这道硬闸门。（此前 P2-3 曾把它收紧成"标记在就拦"，方向反了，撤销。）
        if not resume:
            if st.get("pending_turn_at"):
                return False
            if now < float(st.get("next_proactive_at") or 0):
                return False
        today = eng.schedule.day(now)
        count = (int(st.get("proactive_today") or 0)
                 if st.get("proactive_day") == today else 0)
        # 第十六轮：删每日软帽，只留绝对保险丝（远高于软参考，防公式/模型失控连发）。
        if count >= eng.settings.reengage_hard_cap:
            return False
        # 睡眠是硬生理约束，不是"忙"；静默时段是用户设的边界。
        plan = store.schedule(today) or {}
        if plan:
            dt0 = util.local(now, eng.tzi)
            try:
                if eng.schedule._is_asleep(plan, dt0.hour * 60 + dt0.minute):
                    return False
            except Exception:
                pass
        qw = eng.settings.quiet_window
        if qw:
            dt = util.local(now, eng.tzi)
            hour = dt.hour + dt.minute / 60.0
            lo, hi = qw
            if (lo <= hour < hi) if lo <= hi else (hour >= lo or hour < hi):
                return False
        return True

    def _register_proactive(self, turn_id: str, scene, why, n: int) -> None:
        """暂存主动回合的上下文，等首次实际送达时提交计数用。"""
        W, S, T = _drivers(scene.relationship, scene.known_days, self.engine.settings)
        self._proactive_meta[turn_id] = {
            "why": util.squash(str(why or ""), 160),
            "n": int(n),
            # 第十六轮：送达时按五维连续函数算冷却/窗口，先存驱动值。
            "W": W, "S": S, "T": T,
            # 用过的"今天的小事"：送达了才标记，免得它一直当基线抬着冲动值。
            # 只标真的发生过的；日程里的 maybe 还没发生，不能写死。
            "events": [dict(e) for e in scene.events
                       if str(e.get("kind") or "") != "maybe"][-2:],
            "at": time.time(),
        }
        # 防无界：只留最近 32 个（送达/失败会 pop，这里兜底崩溃残留）。
        # B14：stale_pending_before() 直接把 outbox 标 stale，不会回调
        # note_proactive_failed，meta 可能长期占着；顺手清 1 小时前的。
        now = time.time()
        for k, m in list(self._proactive_meta.items()):
            if now - util.safe_float(m.get("at"), now) > 3600:
                self._proactive_meta.pop(k, None)
        if len(self._proactive_meta) > 32:
            oldest = sorted(self._proactive_meta,
                            key=lambda k: self._proactive_meta[k]["at"])
            for k in oldest[:-32]:
                self._proactive_meta.pop(k, None)

    def note_proactive_delivered(self, turn_id: str) -> None:
        """主动消息第一次真正送达：这时才提交冷却/每日计数/ignored streak。

        入队不等于说出口：整轮被判重、发送三连败、TTL 过期都不该消耗额度。
        wait 垫场和续跑共用一个 turn_id，所以只会提交一次。
        """
        eng = self.engine
        store = eng.store
        meta = self._proactive_meta.pop(turn_id, None) or {}
        now = time.time()
        latest = store.state()      # 用最新状态，别用入队时的快照
        today = eng.schedule.day(now)
        count = (int(latest.get("proactive_today") or 0)
                 if latest.get("proactive_day") == today else 0)
        # 上一次主动之后他一直没说话 → streak +1；说过话就清零。
        # 上限三次：四不过三，她就自己去过日子了。
        last_pro = float(latest.get("last_proactive_ts") or 0)
        last_user = float(latest.get("last_user_ts") or 0)
        streak = int(latest.get("ignored_streak") or 0)
        # 第十六轮补遗（外部审查 B1）：与 impulse 同口径——一周没再开口先清零，
        # 再按"上次主动后他有没有说话"累加，避免计数只增不减。
        if last_pro and (now - last_pro) > eng.settings.ignored_reset_seconds:
            streak = 0
        elif last_pro and last_user < last_pro:
            streak = streak + 1
        else:
            streak = 0
        W = util.safe_float(meta.get("W"), 0.3)
        T = util.safe_float(meta.get("T"), 0.3)
        # 基础冷却(W)±抖动，与分支B再开口窗口(T)取大，作为再开口间隔。
        cd = _cooldown_sec(eng.settings, W) * eng.rng.uniform(0.85, 1.15)
        wait = max(cd, _branch_b_sec(eng.settings, T))
        store.patch_state({
            "proactive_day": today,
            "proactive_today": count + 1,
            "last_proactive_ts": now,
            "ignored_streak": streak,
            "next_proactive_at": now + wait,
        })
        store.log("proactive_sent", {"n": meta.get("n", 1),
                                     "why": meta.get("why", ""),
                                     "turn_id": turn_id})
        for ev in meta.get("events", []):
            try:
                if not int(ev.get("used") or 0):
                    store.mark_event_used(int(ev["id"]))
            except Exception:
                pass

    def note_proactive_failed(self, turn_id: str, *, stale: bool = False) -> None:
        """主动回合整轮没发出去：不计数，但要退避，别每拍再刷一次模型。"""
        meta = self._proactive_meta.pop(turn_id, None)
        if meta is None:
            return
        eng = self.engine
        if stale:
            # 他先说了新话：不算失败，正常冷却就行，新回合会接住他。
            # 第十六轮：与送达冷却同口径，用门槛 W 连续冷却（不再用旧固定元组）。
            W, _S, _T = _drivers(eng.store.relationship(), _known_days(eng), eng.settings)
            cd = _cooldown_sec(eng.settings, W) * eng.rng.uniform(0.85, 1.15)
            eng.store.patch_state({"next_proactive_at": time.time() + cd})
            return
        self._backoff(eng, time.time(), "主动消息一条都没发出去")

    # ------------------------------------------------------------------ #
    def impulse(self, scene) -> tuple[float, dict]:
        """她此刻有多想开口。

        设计上，动机只能来自她自己这边：空得久了、刚碰上什么事、想起这个人。
        "他有话没被接"只给一点点推动——那不是她开口的理由，是她的愧疚感，
        给多了就会变成"沉默一小时后又自己找上来"。
        """
        s = self.engine.settings
        now = time.time()
        gap = scene.her_last_speech_gap or 0.0

        # 1) 沉默越久越想说话。50 分钟左右到六成，两个多小时基本到底。
        gap_score = (1.0 - math.exp(-gap / max(60.0, s.impulse_gap_tau))) if gap > 0 else 0.0

        # 2) 今天刚发生的小事。只在窗口内有效，过期就什么都不算——
        #    不能让它变成一根长期抬着基线的常数项。
        event_score = 0.0
        actual_events = [e for e in scene.events
                         if str(e.get("kind") or "") != "maybe"]
        if actual_events:
            last = actual_events[-1]
            age = max(0.0, now - util.safe_float(last.get("ts"), 0.0))
            if age < s.impulse_event_window:
                event_score = 1.0 - age / s.impulse_event_window
                if int(last.get("used") or 0):
                    event_score *= 0.25

        # 3) 他有话她还没接：小窗口内的轻微推动
        pending = 0.0
        if scene.unanswered and scene.unanswered_for < s.impulse_pending_window:
            pending = 1.0 - scene.unanswered_for / s.impulse_pending_window

        # 4) 她自己刚说完没人接：扣分，别显得急着找补
        penalty = 0.0
        last_msg = self.engine.store.last_message()
        if last_msg and last_msg.get("role") == "her":
            idle = max(0.0, now - util.safe_float(last_msg.get("ts"), 0.0))
            if idle < s.impulse_ignored_window:
                penalty = 1.0 - idle / s.impulse_ignored_window

        # 5) 她心里还挂着一件没说完的事：这是"自己这边有念头"，
        #    比单纯沉默更接近人真正会主动找人的原因。
        open_score = 0.0
        loops = getattr(scene, "open_loops", None) or []
        stamps = [util.safe_float(x.get("last_touched"), 0.0)
                  for x in loops if isinstance(x, dict)]
        if loops:
            open_score = min(1.0, len(loops) / max(0.1, s.open_loop_saturation))
            newest = max(stamps) if stamps else 0.0
            if newest and now - newest > s.open_loop_fade_seconds:
                open_score *= 0.5

        # 6) 情绪强度：很高兴/很烦/很在意的时候，更容易忍不住开口。
        a = getattr(scene, "affect", None) or {}
        affect_score = util.clamp(
            0.6 * abs(util.safe_float(a.get("valence")))
            + 0.4 * util.safe_float(a.get("intensity")), 0.0, 1.0)

        warmth = getattr(scene, "closeness", None)
        if warmth is None:
            warmth = getattr(scene, "affinity", 0.3)
        parts = {
            "gap": s.w_gap * gap_score,
            "event": s.w_event * event_score,
            "warmth": s.w_warmth * util.clamp(util.safe_float(warmth, 0.3)),
            "pending": s.w_pending * pending,
            "open": s.w_open * open_score,
            "affect": s.w_affect * affect_score,
            "ignored": -s.w_ignored * penalty,
        }
        score = sum(parts.values())

        # 连续被无视：她开口过几次都没人接，就越不想再开口。
        # 这不是惩罚他，是让她自己收着——人不会一直对着空气说话。
        getter = getattr(self.engine.store, "state", None)
        st = (getter() if getter else {}) or {}
        streak = int(st.get("ignored_streak") or 0)
        if streak > 0:
            last_pro = float(st.get("last_proactive_ts") or 0)
            # 一周没再开口，她也会想起来再问一句（C12：时长进配置）。
            # 没有这条，一次冷场会变成永久静默——她只是收着，不是死了。
            if last_pro and (now - last_pro) > s.ignored_reset_seconds:
                streak = 0
                # 第十六轮补遗（外部审查 B1）：真正写回状态——原来只改局部变量，
                # state.ignored_streak 不清，提示词"连续 M 次没被回"会无限增长。
                self.engine.store.patch_state({"ignored_streak": 0})
            else:
                # 第十六轮：衰减由安全感 S（信任+认识天数）连续驱动——高信任+久
                # 几乎不扣分（沉得住气）；不再固定 0.55、不再硬帽 3 次。
                _, S, _ = _drivers(getattr(scene, "relationship", None),
                                   getattr(scene, "known_days", 0.0), s)
                score *= _decay(s, S) ** streak
        return score, parts

    # ------------------------------------------------------------------ #
    def _backoff(self, eng, now: float, why: str = "没拿到模型输出") -> None:
        # 模型挂了不能每 40 秒再打一次。用户消息那条路有 turn_attempts 兜，
        # 主动这条没有。退避 30~60 分钟且随机（C12：区间进配置）：断网时
        # gap 还在涨，冲动值照样过线，退避太短就会每 10 分钟撞一次——
        # 实测深夜断网那一夜撞了 116 次（还叠加了双实例）。
        backoff = util.jitter(eng.rng, eng.settings.proactive_backoff)
        eng.store.patch_state({"next_proactive_at": now + backoff})
        log.warning("主动开口%s，%.0f 分钟后再试", why, backoff / 60.0)

    def _schedule_next(self, eng, decision) -> None:
        W, _S, _T = _drivers(eng.store.relationship(), _known_days(eng), eng.settings)
        wait = _cooldown_sec(eng.settings, W) * eng.rng.uniform(0.85, 1.15)
        # 模型自己想慢慢来的话，就再往后推
        if decision.wait_seconds > 0:
            wait = max(wait, decision.wait_seconds)
        eng.store.patch_state({"next_proactive_at": time.time() + wait})

    async def _delayed_reflect(self, scene, transcript: str) -> None:
        await asyncio.sleep(25 + self.engine.rng.uniform(0, 20))
        try:
            # 主动消息也是对话，也要走收尾：反思 → 权重回填。压缩这一环
            # 由日记金字塔接管（每天写日记、原话留库），compact 停用。
            await reflect.run(self.engine, scene, transcript)
            await weight.backfill(self.engine)
        except Exception:
            log.exception("后台反思失败")


class OutboxPump:
    """独立的小循环，保证"到点就发"这件事不被心跳的长任务拖慢。"""

    def __init__(self, engine):
        self.engine = engine

    async def run(self) -> None:
        eng = self.engine
        while eng.running:
            try:
                await eng.outbox.pump()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("发送循环异常")
            await asyncio.sleep(1.0)
