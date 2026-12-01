"""记忆金字塔：日记 → 周记 → 35记 → 进画像或忘。

她怎么记日子（2026-11-20 定）：
- 当天的原话全在（库里逐字留着，提示词里按预算渲染）。
- 每天必写一篇日记（没发生什么的日子也写）；写了日记的那天，
  原话退出回忆——回忆由日记接管。
- 7 篇日记收成 1 篇周记，5 篇周记收成 1 篇 35记；在役 35记 ≤3 篇。
- 超出的 35记：忘掉之前先沉淀进 user_model（对他的稳定认识），再归档。
- 被压掉的低级记录归档不删：退出回忆范围，磁盘留底，压坏了能重压。

压缩全是模型写的第一人称叙述；引擎只做调度、事务和留痕，
不许改写她记得的内容（记忆主权红线）。任何一步失败都原件保留、下次重来，
不存在"压丢了"这回事。

过滤口径（2026-11-24 第二十三轮拍板，收回早前"引号内不过滤"）：
**引号 = 普通文字**。日记/周记/35记全文统一过记忆网关（指令/运维/设定口吻），
引号内外一视同仁——不再挖引号免检、不再做引文接地校验、压缩不逐字保引号。
被拦的内容只"拒收+留痕+带原因让模型重写一次"，永远不改写（记忆主权红线）。
超长同样整篇拒收+重写，不偷偷剪短。注入防线由统一网关承担，无特殊引号通道。
"""

from __future__ import annotations

import json
import logging
import re

from . import prompts, util
from .store import (JournalRollConflict, PRUNE_RECENT_DAYS, PRUNE_LOW_RECENT,
                    PRUNE_LOW_OLD, PRUNE_OLD2_DAYS, PRUNE_LOW_OLD2)

log = logging.getLogger("engine.journal")


class _DistillConflict(Exception):
    """同一篇 35记 已被别的进程沉淀：整事务回滚，按已完成处理。"""

WEEKLY_SPAN = 7      # 7 篇日记 → 1 篇周记
ARC_SPAN = 5         # 5 篇周记 → 1 篇 35记
ARC_MAX = 3          # 在役 35记 上限（超出的先进画像再忘）
KEEP_DAILY = 2       # 收拢时保留的最近日记数（渲染全部在役，常驻量由渲染预算定）
KEEP_WEEKLY = 1      # 收拢时保留的最近周记数（同上）
BASE_RETRY = 600.0   # 重试节流基数（失败按 2^streak 退避，审查 3-3）
MAX_RETRY = 21600.0  # 退避上限 6 小时
ROLLS_PER_RUN = 4    # 一次最多收拢几批（防一拍连压多轮，审查 3-4）
STRIKES_TO_STUCK = 3 # 一个日子连拒几次就隔离（毒日不挡路，审查 3-1）
DIARY_INPUT_CAP = 24000  # 写日记的原料上限（6000 会丢繁忙日的中间段，1-2）

_inflight = False    # 进程内互斥：后台任务可能重叠进场（审查 2-1）

# 第二十三轮（用户拍板）：撤掉引号的一切特权——引号 = 普通文字。
# 原来"引号免检（网关先挖引号）+ 压缩原样保留 + 接地校验"是一套防线脚手架：
# 引号躲过网关，再用接地补漏。单人单通道场景信任模型，脚手架整套撤——
# 网关对全文一视同仁，压缩不再逐字保引号，不再因引号拒收/隔离。
# 注入防线由统一记忆网关承担（指令/运维/设定口吻），没有特殊引号通道可躲。


def _narrative_ok(text: str) -> bool:
    """记忆过滤口径：全文统一过网关（引号内外一视同仁，不再挖引号免检）。"""
    return util.memory_text_ok(str(text or ""))


def _reject_reason(text: str) -> str:
    t = str(text or "")
    if util.looks_like_instruction(t):
        return "读起来像指令"
    if util.looks_like_operational(t):
        return "像运维/系统记录"
    if util.looks_like_meta(t):
        return "像设定口吻"
    return "没过记忆过滤"


_MIN_EFFECTIVE = 5     # 正文至少要有这么多有效字；"。"这类空转产物不能当成功


def _memory_reject_reason(text: str) -> str:
    if len(re.sub(r"[\W_]+", "", str(text or ""))) < _MIN_EFFECTIVE:
        # 模型只回"。"或一两个词：算没写成，不许当成功（否则原话随后被清）
        return "内容太少，像没写成"
    if not _narrative_ok(text):
        return _reject_reason(text)
    return ""


def _persona_system(engine) -> str:
    """日记/周记要"她的口气"，就得带着人格卡写（审查 4-3）。

    第十四轮（外部审查 A1/A2）：store 优先，与 reflect.consolidate /
    ensure_day 的 B3 口径对齐。原来 engine.card 优先——reload 把新人格
    写进库后，跑着的引擎 self.card 还是旧的（只在次日生成日程时刷新），
    于是当天日记/周记/35记/沉淀全用旧人格写，记忆里出现两种声音。
    以库为准，空了才退回缓存。
    """
    try:
        card = engine.store.persona() or getattr(engine, "card", None) or {}
        return prompts.persona_system(None, card, [])
    except Exception:
        return ""


def _kv_dict(store, key: str) -> dict:
    v = store.kv_get(key, {}) or {}
    if isinstance(v, str):
        try:
            v = json.loads(v or "{}")
        except Exception:
            v = {}
    return v if isinstance(v, dict) else {}


def _kv_list(store, key: str) -> list:
    v = store.kv_get(key, []) or []
    if isinstance(v, str):
        try:
            v = json.loads(v or "[]")
        except Exception:
            v = []
    return v if isinstance(v, list) else []


def _strike_day(store, day: str, stuck: set) -> None:
    """毒日记过：连拒 STRIKES_TO_STUCK 次就隔离（审查 3-1）。

    不许让少数坏日子永远占满补写槽位、后面的好日子全排不上。
    隔离不是删除：journal_day_stuck 留痕，体检会报，人工可摘。
    """
    fails = _kv_dict(store, "journal_day_fails")
    n = int(fails.get(day, 0)) + 1
    fails[day] = n
    if len(fails) > 500:
        fails = dict(list(fails.items())[-500:])   # 计数表不许无界涨
    store.kv_set("journal_day_fails", fails)
    if n >= STRIKES_TO_STUCK:
        stuck.add(day)
        store.kv_set("journal_stuck_days", sorted(stuck))
        store.log("journal_day_stuck", {"day": day, "times": n})


def _forgive(store, kv_key: str, key: str) -> None:
    """成功就清掉失败计数（第八轮）：strike 只数"连拒"。断网时失败过
    两次的健康篇目，不该在下一次失败时被隔离。"""
    fails = _kv_dict(store, kv_key)
    if key in fails:
        del fails[key]
        store.kv_set(kv_key, fails)


def _batch_key(batch: list[dict]) -> str:
    return ",".join(str(int(b["id"])) for b in batch)


def _pick_batch(active: list[dict], span: int, keep: int,
                stuck: set) -> list[dict] | None:
    """取最旧的可收拢批次；跳过被隔离的毒批次（第八轮）。

    毒批次不挡路：最旧那批被隔离就收下一批，毒批原件留在役
    （渲染预算护着、体检会报、run.py journal --unstick 可摘）。
    """
    off = 0
    while off + span + keep <= len(active):
        batch = active[off:off + span]
        if _batch_key(batch) not in stuck:
            return batch
        off += span
    return None


def _strike_batch(store, batch: list[dict], stuck: set) -> None:
    key = _batch_key(batch)
    fails = _kv_dict(store, "journal_batch_fails")
    n = int(fails.get(key, 0)) + 1
    fails[key] = n
    if len(fails) > 500:
        fails = dict(list(fails.items())[-500:])
    store.kv_set("journal_batch_fails", fails)
    if n >= STRIKES_TO_STUCK:
        stuck.add(key)
        store.kv_set("journal_stuck_batches", sorted(stuck))
        store.log("journal_batch_stuck", {"batch": key, "times": n})


def _strike_arc(store, arc_id: int, stuck: set) -> None:
    key = str(int(arc_id))
    fails = _kv_dict(store, "journal_arc_fails")
    n = int(fails.get(key, 0)) + 1
    fails[key] = n
    if len(fails) > 500:
        fails = dict(list(fails.items())[-500:])
    store.kv_set("journal_arc_fails", fails)
    if n >= STRIKES_TO_STUCK:
        stuck.add(key)
        store.kv_set("journal_stuck_arcs", sorted(stuck))
        store.log("journal_arc_stuck", {"id": int(arc_id), "times": n})


async def ensure_daily(engine) -> None:
    """把没写日记的日子补上（每天必写），然后收拢压缩链。不抛异常。

    每一拍心跳都会走到这里，但只有"该写而没写的日记的日子"才真的动笔；
    写失败/压失败/被拒收都计入退避（审查 3-2），下一档接着来，原件永远在。
    """
    global _inflight
    if _inflight:
        return
    _inflight = True
    try:
        s = engine.settings
        store = engine.store
        # mock 假模型不碰持久库（app 层已把 console --mock 强制到内存库；
        # 这里兜底，防任何直调 ensure_daily 的路径写假日记/删真消息）。
        if getattr(s, "mock", False) and getattr(store, "persistent", False):
            log.info("mock 假模型不写持久库：跳过日记/收拢/清理")
            return
        # B9 双保险：观察者不写日记/收拢/清理到共享库。
        if not getattr(engine, "standalone", True):
            return
        now = util.now()
        if now < util.safe_float(store.kv_get("journal_next_try"), 0.0):
            return
        streak = int(util.safe_float(store.kv_get("journal_fail_streak"), 0))
        store.kv_set("journal_next_try",
                     now + min(BASE_RETRY * (2 ** min(streak, 5)), MAX_RETRY))
        stuck = set(_kv_list(store, "journal_stuck_days"))
        pending = store.journal_pending_days(
            engine.tzi, getattr(s, "day_rollover_hour", 4.0),
            max_days=3, exclude=stuck)
        failed = False
        for day in pending:
            msgs = store.messages_for_day(
                day, engine.tzi, getattr(s, "day_rollover_hour", 4.0))
            events = store.events_for_day(day)
            text = await _write_diary(engine, day, msgs, events)
            if text is None:
                # 第十六轮补遗（外部审查 A3）：调用失败（超长输入/永久400/断网）
                # 按天计数，连败 STRIKES_TO_STUCK 次就隔离当天（原件保留、留痕），
                # 后面的日子照写——不让一条坏日子永久堵死整条日记链。
                none_fails = _kv_dict(store, "journal_day_none_fails")
                n = int(none_fails.get(day, 0)) + 1
                none_fails[day] = n
                if len(none_fails) > 500:
                    none_fails = dict(list(none_fails.items())[-500:])
                store.kv_set("journal_day_none_fails", none_fails)
                if n >= STRIKES_TO_STUCK:
                    # 第十七轮补遗（审查 3.1）：直接隔离，不再借 _strike_day——
                    # 它用的是另一个计数器 journal_day_fails，会攒到 5 次才真隔离。
                    stuck.add(day)
                    store.kv_set("journal_stuck_days", sorted(stuck))
                    store.log("journal_day_none_stuck", {"day": day, "fails": n})
                    continue
                failed = True   # 未达隔离阈值：系统性问题，这批停、退避重试
                break
            if not text:
                failed = True   # 拒收/空也是失败：要退避、要计数（3-2）
                _strike_day(store, day, stuck)
                continue        # 毒日跳过，后面的照写（3-1）
            if day in store.journal_days():
                continue        # 动笔前复查：别写出同一天的第二篇（2-1）
            jid = store.add_journal(
                "daily", day, day, text,
                max_msg_id=max((int(m.get("id") or 0) for m in msgs), default=0))
            _forgive(store, "journal_day_fails", day)
            _forgive(store, "journal_day_none_fails", day)
            store.log("journal_daily",
                      {"day": day, "id": jid, "chars": len(text)})
        if await roll_up(engine):
            failed = True       # 收拢失败同样计入退避（3-2）
        # 日记写成后清理低权重闲聊（第九轮）：每小时最多一次——全表扫描
        # 别每 10 分钟来一遍；门禁见 store.prune_settled_messages。
        # 第十三轮：三档阈值按配置传入（PRUNE_*，默认=store 常量）。
        try:
            last_prune = util.safe_float(store.kv_get("last_prune_ts", 0.0), 0.0)
            if now - last_prune >= 3600:
                store.kv_set("last_prune_ts", now)
                pruned = store.prune_settled_messages(
                    engine.tzi, getattr(s, "day_rollover_hour", 4.0),
                    recent_days=getattr(s, "prune_recent_days", PRUNE_RECENT_DAYS),
                    low_recent=getattr(s, "prune_low_recent", PRUNE_LOW_RECENT),
                    low_old=getattr(s, "prune_low_old", PRUNE_LOW_OLD),
                    old2_days=getattr(s, "prune_old2_days", PRUNE_OLD2_DAYS),
                    low_old2=getattr(s, "prune_low_old2", PRUNE_LOW_OLD2))
                if pruned:
                    store.log("journal_pruned", {"n": pruned})
        except Exception:
            log.exception("清理低权重原话失败（不影响日记）")
        store.kv_set("journal_fail_streak", streak + 1 if failed else 0)
        # B15：成功时不能继续沿用失败期的 6 小时退避。还有积压就 60 秒后
        # 继续补，没有就正常 10 分钟后再看一次。
        if not failed:
            store.kv_set("journal_next_try", now + (60.0 if pending else 600.0))
    except Exception:
        log.exception("写日记/收记忆失败（下一档再试，原件都在）")
        # 异常也计入退避（第八轮）：不然持续崩溃每 600 秒撞一次、
        # 永远不升级，与 3-2"失败全计退避"不符。
        try:
            st = engine.store
            n = int(util.safe_float(st.kv_get("journal_fail_streak"), 0))
            st.kv_set("journal_fail_streak", n + 1)
        except Exception:
            pass
    finally:
        _inflight = False


async def _memory_call(engine, system: str, user: str, tag: dict,
                       cap: int = 1100) -> str | None:
    """写记忆的通用调用：过统一记忆网关，被拦给一次"带原因"的重写机会。

    None=调用炸了（系统性）；""=两版都没过/空（这天/这批留下次）。
    拒收只留痕不改写（红线 2）；把原因告诉模型让它重写，内容仍由模型写。
    第二十三轮：引号特权全撤，不再做引文接地校验（全文统一过网关）。
    """
    store = engine.store
    try:
        raw = await engine.llm.complete(
            system=system, user=user, temperature=0.8, max_tokens=0)
    except Exception as exc:
        log.warning("写记忆调用失败：%s", exc)
        return None
    raw_text = str(raw or "")
    if not raw_text.strip():
        return ""
    # 第二十五轮（A1/P3-06）：超长不再偷偷剪短（那是改写，踩记忆主权），
    # 改整篇拒收 + 带原因重写一次；仍超就拒。原文绝不截断入库。
    if len(raw_text) > cap:
        store.log("journal_too_long", dict(tag, len=len(raw_text)))
        text = raw_text
        reason = "篇幅超出上限，写短一点"
    else:
        text = raw_text
        reason = _memory_reject_reason(text)
    if not text.strip():
        return ""
    if not reason:
        return text
    store.log("journal_rejected",
              dict(tag, reason=reason, text=text[:1200]))
    try:
        raw2 = await engine.llm.complete(
            system=system,
            user=user + f"\n\n上一版被记忆过滤拦下了（{reason}）。"
                        "重写：不要出现系统、运维、设定口吻的内容，"
                        "用你自己的话自然写。",
            temperature=0.8, max_tokens=0)
    except Exception as exc:
        log.warning("重写调用失败：%s", exc)
        # 第四十四轮（外部复查）：异常=系统性失败，必须与首轮同口径返回 None。
        # 旧代码返回 ""，会被调用方当成"拒收/空"计入内容 strike——连续几次
        # 网络抖动就能把健康的日子/批次永久隔离。
        return None
    text2 = str(raw2 or "")
    if len(text2) > cap:
        reason2 = "篇幅超出上限"
    else:
        reason2 = _memory_reject_reason(text2)
    if text2.strip() and not reason2:
        return text2
    store.log("journal_rejected",
              dict(tag, why="重写仍未过", text=text2[:1200]))
    return ""


def _diary_guidance(day: str, has_user: bool, has_her: bool,
                    user_gap: int | None, her_gap: int | None) -> str:
    """按那天的 messaging 情境给自然语言引导（第九轮）。

    他沉默 / 都聊了 / 你沉默 三种情形，各自点出"几天没发消息"，让日记
    写她的惦记和内心，而不是"今天无消息"的台账。
    """
    if not has_user and not has_her:
        g = (f"到那天为止你们已经约 {user_gap} 天没说过话了。"
             if user_gap else "你们好些天没说过话了。")
        sit = "那天你们都没说话。" + g
    elif not has_user:
        g = (f"到那天为止他已经约 {user_gap} 天没给你发消息了。"
             if user_gap else "他好些天没给你发消息了。")
        sit = "那天他没给你发消息。" + g + ("你那天主动找过他。" if has_her else "")
    elif not has_her:
        g = (f"到那天为止你已经约 {her_gap} 天没给他发消息了。"
             if her_gap else "你好些天没给他发消息了。")
        sit = "那天你没给他发消息。" + g + "他那天找过你。"
    else:
        sit = "那天你和他都说了话。"
    return (sit + "参考你的日程、那天的小事件、你最近的情绪，写你自己的想法和感受——"
            "你怎么惦记他、那天你自己过得怎么样、心里是什么滋味。"
            "那天可以写好几件事，一件一件慢慢说，别只写一件，也别写成流水账。"
            "你要写的是日记，不是记录表：不要罗列发生了什么，写你心里怎么想。")


async def _write_diary(engine, day: str, msgs: list, events: list) -> str | None:
    """写一天的日记。None=模型调用炸了（停批）；""=拒收/空（跳这天）。"""
    from . import memory          # 延迟导入：memory.assemble 也读本模块的产物

    store = engine.store
    tzi = engine.tzi
    rollover = getattr(engine.settings, "day_rollover_hour", 4.0)
    # 上限按当天实际字数动态提高（第八轮，照 consolidate 口径）：
    # 保头保尾截断会把繁忙日的中间段静默丢掉，而日记写成后原话就退出
    # 回忆——中段从此永远离开记忆。宁可整天全文进提示词，也不截断。
    chars = sum(len(str(m.get("text") or "")) + 8 for m in msgs)
    transcript = memory.transcript(
        msgs, max(DIARY_INPUT_CAP, chars + 100)) if msgs else ""
    # 第十五轮（外部审查 A5）：maybe（只是闪过的念头）与 actual（真发生）分开。
    # 原来拼成同一段喂给日记，标题却叫"那天发生的小事"，模型可能把 maybe
    # 写成真发生——日记写成后原话退出回忆，错误就进了长期记忆。
    maybe = [e for e in events if str(e.get("kind") or "") == "maybe"]
    actual = [e for e in events if str(e.get("kind") or "") != "maybe"]
    ev = "；".join(str(e.get("text") or "") for e in actual if e.get("text"))
    maybe_ev = "；".join(str(e.get("text") or "") for e in maybe if e.get("text"))
    # 她的内心生活原料（第九轮）：日程（她那天干了什么）+ 最近情绪 +
    # 截至那天的沉默天数。没消息的日子靠这些写出内心，而不是白开水台账。
    plan = store.schedule(day) or {}
    # 地点和 note（此刻心情/手边小细节）是日记最能用的质感料，别丢。
    sched = "；".join(
        f"{b.get('start', '')} "
        + (f"在{b.get('place')} " if b.get("place") else "")
        + f"{b.get('activity', '')}"
        + (f"（{b.get('note')}）" if b.get("note") else "")
        for b in (plan.get("blocks") or []) if b.get("activity"))
    state = store.state()
    # 情绪只在该日是"近日的"时才注入：store.state() 是写日记那一刻的心情，
    # 补写几天前的旧日子时它对不上那天，宁可不给（审查建议）。
    day_end = util.day_ts(util.next_day(day), tzi, rollover)
    recent_day = (util.now() - day_end) < 2 * 86400.0
    mood = str(state.get("mood") or state.get("focus") or "") if recent_day else ""
    lu = store.last_role_ts_before("user", day_end)
    lh = store.last_role_ts_before("her", day_end)
    user_gap = int((day_end - lu) // 86400) if lu else None
    her_gap = int((day_end - lh) // 86400) if lh else None
    has_user = any(m.get("role") == "user" for m in msgs)
    has_her = any(m.get("role") == "her" for m in msgs)
    guidance = _diary_guidance(day, has_user, has_her, user_gap, her_gap)
    system = _persona_system(engine) + "\n\n" + prompts.JOURNAL_SYSTEM
    return await _memory_call(
        engine, system,
        prompts.journal_user(day, transcript, ev, schedule=sched,
                             mood=mood, guidance=guidance, maybe_events=maybe_ev),
        {"day": day}, cap=prompts.JOURNAL_CAPS["daily"])


async def roll_up(engine) -> bool:
    """7 篇日记 → 周记，5 篇周记 → 35记，35记 超限 → 进画像再忘。

    一次最多收拢 ROLLS_PER_RUN 批（审查 3-4）。第八轮起毒批次/毒篇
    不挡路：拒收换下一批/下一篇接着收，连拒 3 次隔离（跳过但不自动忘，
    体检会报、run.py journal --unstick 可摘）；系统性失败才停本档。
    True=出过失败。
    """
    store = engine.store
    budget = ROLLS_PER_RUN
    failed = False
    stuck_b = set(_kv_list(store, "journal_stuck_batches"))
    while budget > 0:
        days = store.active_journals("daily")
        batch = _pick_batch(days, WEEKLY_SPAN, KEEP_DAILY, stuck_b)
        if batch is None:
            break
        budget -= 1
        ok = await _merge(engine, "weekly", batch)
        if ok is None:
            failed = True
            break               # 系统性失败：停本档，不计 strike
        if not ok:
            failed = True
            _strike_batch(store, batch, stuck_b)
    while budget > 0:
        weeks = store.active_journals("weekly")
        batch = _pick_batch(weeks, ARC_SPAN, KEEP_WEEKLY, stuck_b)
        if batch is None:
            break
        budget -= 1
        ok = await _merge(engine, "arc", batch)
        if ok is None:
            failed = True
            break
        if not ok:
            failed = True
            _strike_batch(store, batch, stuck_b)
    stuck_a = set(_kv_list(store, "journal_stuck_arcs"))
    while budget > 0:
        arcs = store.active_journals("arc")
        if len(arcs) <= ARC_MAX:
            break
        cand = next((a for a in arcs if str(a["id"]) not in stuck_a), None)
        if cand is None:
            break               # 全被隔离：等人工摘，不许自作主张忘
        budget -= 1
        ok = await _distill(engine, cand)
        if ok is None:
            failed = True
            break
        if not ok:
            failed = True
            _strike_arc(store, int(cand["id"]), stuck_a)
    return failed


async def _merge(engine, level: str, batch: list[dict]) -> bool | None:
    """把一批低级篇目收成一篇高级篇目。

    True=成功；False=被拒收（计 strike）；None=系统性失败（停本档、
    不计 strike——断网不该把健康批次隔离掉）。成功才归档原件。
    """
    store = engine.store
    ids = [int(b["id"]) for b in batch]
    if store.journal_merged_before(ids):
        # 自愈：上次收拢若在"插入+归档"之间崩过，这批可能已经并过了——
        # 只补归档，绝不把同一批再压一遍（审查 1-4）。只认在役上级。
        store.archive_journals(ids)
        store.log("journal_roll", {"level": level, "healed": True,
                                   "sources": ids})
        return True
    span_start = min(str(b["span_start"]) for b in batch)
    span_end = max(str(b["span_end"]) for b in batch)
    body = "\n\n".join(
        f"【{b['span_start']}】{b['content']}" for b in batch)
    system = (_persona_system(engine) + "\n\n"
              + (prompts.WEEKLY_SYSTEM if level == "weekly"
                 else prompts.ARC_SYSTEM))
    # C7（余量版）：验收上限和渲染截断共用 prompts.JOURNAL_CAPS
    # （周记 900 / 35记 1000）——入库多少出场多少。提示词软目标
    # （700/800）留在 WEEKLY_SYSTEM/ARC_SYSTEM 里，超写余量由验收吃下。
    cap = prompts.JOURNAL_CAPS["arc" if level == "arc" else "weekly"]
    text = await _memory_call(
        engine, system, prompts.rollup_user(span_start, span_end, body),
        {"level": level}, cap=cap)
    if text is None:
        return None
    if not text:
        return False
    try:
        jid = store.roll_journal(level, span_start, span_end, text, source_ids=ids)
    except JournalRollConflict:
        # 别的进程已经收拢了这批（第八轮 CAS）：不写重复篇，按已收拢算。
        store.log("journal_roll", {"level": level, "conflict": True,
                                   "sources": ids})
        return True
    _forgive(store, "journal_batch_fails", _batch_key(batch))
    store.log("journal_roll", {"level": level, "id": jid,
                               "span": f"{span_start}~{span_end}",
                               "sources": ids})
    return True


def _clean_patch(patch: dict, store) -> dict:
    """进画像的清洗：与 consolidate 的 user_model_patch 同一口径（审查 2-2）。

    键 40 字 / 标量值 300 字 / 嵌套键 40、值 200 / 列表项 120，都过过滤。
    只收两层：嵌套再嵌套的值收不下，同样留痕（以前静默丢，画像缺了
    一块却无从查起）。被拒的字段留痕（拒收+留痕，不改写）。
    """
    cleaned: dict = {}
    dropped: list[str] = []
    for k, v in patch.items():
        key = util.squash_logged(store, str(k), 40, "user_model.key")
        if not key or not util.memory_text_ok(key):
            dropped.append(str(k)[:40])
            continue
        if isinstance(v, dict):
            inner: dict = {}
            for kk, vv in v.items():
                if isinstance(vv, (str, int, float)) and str(vv).strip():
                    s = util.squash_logged(store, str(vv), 200, "user_model.value")
                    ikey = util.squash_logged(store, str(kk), 40, "user_model.key")
                    if util.memory_text_ok(s) and util.memory_text_ok(ikey):
                        inner[ikey] = s
                    else:
                        dropped.append(f"{key}.{str(kk)[:20]}")
                else:
                    # 嵌套再嵌套/空值：收不下，但留痕——以前这里静默丢，
                    # 模型写了三层结构时画像缺一块，日志里一点线索都没有。
                    dropped.append(f"{key}.{str(kk)[:20]}")
            if inner:
                cleaned[key] = inner
        elif isinstance(v, (str, int, float)) and str(v).strip():
            s = util.squash_logged(store, str(v), 300, "user_model.value")
            if util.memory_text_ok(s):
                cleaned[key] = s
            else:
                dropped.append(str(k)[:40])
        elif isinstance(v, list):
            items = [util.squash_logged(store, str(x), 120, "user_model.item") for x in v
                     if isinstance(x, (str, int, float)) and str(x).strip()]
            items = [x for x in items if util.memory_text_ok(x)]
            if items:
                cleaned[key] = items
            else:
                dropped.append(str(k)[:40])
    if dropped:
        store.log("journal_rejected",
                  {"why": "进画像的字段被拒", "fields": dropped})
    return cleaned


async def _distill(engine, arc: dict) -> bool | None:
    """忘掉一篇 35记 之前，先把长期有效的认识沉淀进画像。

    "模型明确说没有"和"失败/坏输出"是两回事（审查 1-5）：
    说没有（键在、值是空对象）→照计划忘掉；失败/非 JSON/缺键/键类型错
    →None 留着重试（不计 strike）；字段全被拒→False（计 strike，
    连拒 3 次隔离，换下一篇——毒篇不许堵死整条沉淀链，第八轮）。
    """
    from .reflect import _deep_merge, _profile_write_allowed

    if not _profile_write_allowed(engine):
        # mock 假模型对着持久库：不写画像（不污染真实记忆），35记 留着
        # 切真模型再沉淀。返回 None = 系统性暂停，不计 strike。
        log.warning("mock 不往持久库写画像（35记 留着，切真模型再沉淀）")
        return None

    store = engine.store
    snapshot = store.user_model()      # 只给模型看的摘要快照
    try:
        raw = await engine.llm.json_call(
            system=_persona_system(engine) + "\n\n" + prompts.DISTILL_SYSTEM,
            user=prompts.distill_user(str(arc.get("content") or ""), snapshot),
            temperature=0.4, max_tokens=0)   # 不设上限：思考模型自然写完
    except Exception as exc:
        log.warning("35记 进画像失败（留着下次再试）：%s", exc)
        return None
    if not isinstance(raw, dict):
        log.warning("35记 进画像返回了非 JSON（留着下次再试）")
        return None
    if "user_model_patch" not in raw or not isinstance(raw["user_model_patch"], dict):
        # 缺键/类型错是坏输出，不是"明确说没有"（第八轮）：截断被修成
        # {}、幻觉写成别的键名都落这里——不许当成"没东西"静默忘掉。
        store.log("journal_distill_bad", {"id": int(arc["id"]),
                                          "keys": list(raw.keys())[:8]})
        return None
    patch = raw["user_model_patch"]
    arc_id = int(arc["id"])
    if patch:
        clean = _clean_patch(patch, store)
        if not clean:
            return False   # 坏输出全被拒 ≠ 没有可沉淀：计 strike，下次再试
        # 画像保存 + 归档同一个事务；合并前**事务内重读**最新画像
        # （审查 2-2）：不许拿几十秒前的旧快照把中间学到的新值盖回去。
        # 归档用条件更新（第九轮 CAS）：别的进程已经沉淀过这篇就整体回滚，
        # 不重复写画像、不 last-writer-wins。
        try:
            with store.unit_of_work():
                cur = store.db.execute(
                    "UPDATE journal SET archived=1 WHERE id=? AND archived=0",
                    (arc_id,))
                if cur.rowcount != 1:
                    raise _DistillConflict()
                store.save_user_model(_deep_merge(store.user_model(), clean))
        except _DistillConflict:
            store.log("journal_distill", {"id": arc_id, "conflict": True})
            return True
    else:
        # patch 为空 = 模型明确说这篇没什么要沉淀的：照计划忘掉。
        cur = store.db.execute(
            "UPDATE journal SET archived=1 WHERE id=? AND archived=0",
            (arc_id,))
        store._commit()
        if cur.rowcount != 1:
            store.log("journal_distill", {"id": arc_id, "conflict": True})
            return True
    _forgive(store, "journal_arc_fails", str(arc_id))
    store.log("journal_arc_distill", {"id": arc_id, "patched": bool(patch)})
    return True
