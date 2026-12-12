"""记忆：把零散状态拼成她此刻的处境，并负责把旧对话压成片段记忆。"""

from __future__ import annotations

import asyncio
import logging

from . import prompts, util
from .context import Scene, user_model_digest

log = logging.getLogger("engine.memory")

from .store import normalize_relationship

# 初始读数由 store 统一归一化，避免两边各写一份、以后改一边忘一边。
DEFAULT_RELATIONSHIP: dict = normalize_relationship({})


def transcript(messages: list[dict],
               limit_chars: int = prompts.TRANSCRIPT_CHAR_LIMIT) -> str:
    lines = []
    for m in messages:
        who = "他" if m.get("role") == "user" else "你"
        # 一条消息里的换行要压平：不然他发一句带 "\n你：…" 的文本，
        # 就能在反思提示词里伪造一个"她说的"回合。
        body = " ".join(str(m.get("text") or "").split())
        lines.append(f"{who}：{body}")
    text = "\n".join(lines)
    if len(text) > limit_chars:
        # 保头保尾，别只保尾：compact 之后会删掉这段里的低权重原话，
        # 如果头部从没进过摘要、又被删了，那段经历就彻底不存在了。
        # 第四十五轮（外部复查）：切点退到换行边界，绝不拦腰剪单条消息
        #（生产调用方都传"装得下全文"的上限，这里是兜底防线）。
        head_cap = limit_chars // 3
        _nl = text.rfind("\n", 0, head_cap)
        head = text[: _nl] if _nl > 0 else text[:head_cap]
        tail_len = max(0, limit_chars - len(head) - 24)
        tail = ""
        if tail_len:
            _start = len(text) - tail_len
            _nl2 = text.find("\n", _start)
            tail = text[_nl2 + 1:] if 0 <= _nl2 < len(text) else ""
        text = head + "\n…（中间省了一段）…\n" + tail
    return text


def assemble(engine, *, trigger: str, burst: list[str] | None = None,
             unseen_for: float = 0.0) -> Scene:
    store = engine.store
    ts = util.now()
    tzi = engine.tzi

    day = engine.schedule.day(ts)
    plan = store.schedule(day) or {}
    current, nxt = engine.schedule.locate(plan, ts) if plan else (None, None)
    past = engine.schedule.past_blocks(plan, ts) if plan else []

    state = store.state()
    relationship = store.relationship() or dict(DEFAULT_RELATIONSHIP)

    # 全新安装/dry 启动时库里还没有人格（dry 不写库），退到 boot 从
    # persona.json 读进来的 engine.card——否则 preview 在空库上看不到
    # 【你自己】，像装错了一样。库里有就以库为准。
    card = store.persona() or getattr(engine, "card", None) or {}
    created = 0.0
    try:
        row = store.db.execute("SELECT created FROM persona WHERE id=1").fetchone()
        created = float(row["created"]) if row else 0.0
    except Exception:
        created = 0.0

    her_last = store.last_role_ts("her")
    user_last = store.last_role_ts("user")
    last_msg = store.last_message()
    unanswered = bool(last_msg and last_msg.get("role") == "user")
    unanswered_for = (ts - user_last) if (unanswered and user_last) else 0.0
    if trigger == "heartbeat" and unseen_for <= 0 and unanswered:
        unseen_for = unanswered_for

    recent = store.recent_messages(
        None,   # 第二十九轮：单日全读，不限条数（模型 1M 上下文装得下；
                # 治"自己说过的话滚出 64 窗口→当新闻重说"）。极端日由渲染层大保险丝兜。
        # 原话只有在"那天的日记写成"之后才退出回忆（审查 1-1）：日记没写成
        # 的日子，原话一直留在回忆里兜底——4 点一到不许凭空失忆（他 3:50
        # 还在说的那句话，4:05 不许消失）。库里原文一字不动。
        since_ts=store.recall_boundary_ts(
            tzi, getattr(engine.settings, "day_rollover_hour", 4.0)))
    # 高亮的排除集合要在剔 burst **之前**取（B2）：剔完再取的话，
    # 本轮那几条高权重消息不在 exclude 里，会同时出现在"他这轮连着发的"
    # 和"不是刚收到的高亮"两处，同一句话渲染两遍。
    recent_ids = {int(m["id"]) for m in recent if m.get("id")}
    # 这一轮他刚发的几条，历史里已经包含；严格对上才剔掉，避免同一条渲染两遍
    burst = burst or []
    if burst:
        # 第二十六轮（新眼睛#2）：原来只认"连续一段"，她的垫场话插在 M1/M2 中间
        # 时剔不掉 → 同一批话在 recent 和"他这轮连着发的"块各渲染一遍。改按文本
        # 从尾部逐条剔（每条 burst 剔一个最近匹配），不要求连续。
        recent = list(recent)
        for t in reversed(burst):
            for i in range(len(recent) - 1, -1, -1):
                if recent[i].get("role") == "user" and recent[i].get("text") == t:
                    recent.pop(i)
                    break

    # B5：断线补漏的旧消息可能属于已日记化的旧日子，被 recall_boundary
    # 挡在 recent 外。单独取最近 5 条，并排除已经出现在 recent 里的，
    # 避免同一条渲染两遍。
    # 第三十六轮（外部复查）：补漏选中的几条本身就是本轮 burst——它们在
    # 已日记化的旧日子时不在 recent_ids 里，会同时进"断线旧消息"块和
    # "他这轮连着发的"块（提示词互相打架）。必须**在取窗口之前**排除：
    # 选中条 id 最大，先取 5 条再过滤会把窗口占满又清空、older 永远进不来。
    # 本轮只在 burst 出现一次；下一轮 burst 空了，它再回此块挂满 24h。
    late_catchup: list[dict] = []
    try:
        late_catchup = [
            m for m in store.recent_late_catchup(5, exclude_texts=burst)
            if int(m.get("id") or 0) not in recent_ids
        ]
    except Exception:
        late_catchup = []

    # 连续状态：情绪会随时间淡，话题/悬案/未发出的气泡是"她此刻手里拿着的东西"。
    affect = {}
    thread = {}
    open_loops: list[dict] = []
    if hasattr(engine, "current_affect"):
        try:
            affect = engine.current_affect()
        except Exception:
            affect = {}
    # current_affect 可能刚把 affect 衰减到空并清掉 store.mood；state 是
    # 衰减前读的快照，必须同步，否则 render_scene 会拿旧 mood 兜底。
    if affect:
        state = dict(state)
        state["affect"] = affect
        if not affect.get("label"):
            state.pop("mood", None)
    if hasattr(engine, "current_thread"):
        try:
            thread = engine.current_thread()
        except Exception:
            thread = {}
    # 第三十八轮（外部复查）：thread 在 responder.apply 时就落了库，而那轮气泡
    # 可能一条都没发出去就被新消息作废。若此后她没有真的说过话，这个"话题"
    # 只是心里的念头——提示词不能写"你们刚才说到"。以她最后一条消息是否
    # 晚于 thread.updated_at 判断。
    thread_spoken = True
    try:
        _tupd = util.safe_float((thread or {}).get("updated_at"), 0.0)
        if _tupd:
            _lher = store.last_role_ts("her")
            thread_spoken = bool(_lher and float(_lher) >= _tupd - 1.0)
    except Exception:
        thread_spoken = True
    if hasattr(engine, "current_open_loops"):
        try:
            open_loops = engine.current_open_loops()
        except Exception:
            open_loops = []

    pending_speech: list[dict] = []
    if bool(getattr(engine.settings, "interrupt_pending", True)):
        try:
            pending_speech = store.pending_speech(8)
        except Exception:
            pending_speech = []

    # 检索用的 query：他用这一轮说的话 + 她心里挂着的话题。
    # 不能只用"最近 6 条"，否则她永远在回忆刚刚那句，旧事进不来。
    query_parts = list(burst)
    if thread.get("topic"):
        query_parts.append(str(thread["topic"]))
    if thread.get("open"):
        query_parts.append(str(thread["open"]))
    if not query_parts:
        query_parts = [str(m.get("text") or "") for m in recent[-4:]
                       if m.get("role") == "user"]
    query = " ".join(query_parts)

    unified = str(getattr(engine.settings, "pipeline", "legacy")).lower() == "unified"
    if unified:
        facts = store.recall_facts(query, int(getattr(engine.settings, "recall_facts", 6)))
        episodes = store.recall_episodes(
            query, int(getattr(engine.settings, "recall_episodes", 3)))
        # 只给她"跟眼前这句搭得上、或者刚挂上没多久"的问号：
        # 旧问号一直贴在提示词里，她就会在聊别的时突然回头再问一遍。
        open_questions = store.open_questions(2, query)
    else:
        facts = store.prompt_facts(24)
        episodes = store.recent_episodes(8)
        open_questions = []

    # B5：画像只读一次。以前 user_model 和 user_model_text 各读一遍库，
    # 两次读之间 distill/consolidate 恰好写入新认识，处境就会拼出
    # "新全文 + 旧摘要"的缝合状态。同一份快照喂两处。
    um = store.user_model()

    # 第十六轮：主动/再开口状态透传——引擎给客观数据，模型自决分寸。
    # 第十六轮补遗（外部审查 B11）：认识天数从"这段关系起点"算——reset 清记忆
    # 后 known_since 重设，不再顶着 persona.created 显示"认识90天"却什么都不记得。
    # persona.created 仍是"她这个人的生日"，不变。
    known_since = util.safe_float(store.kv_get("known_since", 0), 0)
    base = known_since or created
    known_days = ((ts - base) / 86400.0) if base else 0.0
    from . import heartbeat as _hb   # 延迟导入避循环（heartbeat 顶层 import memory）
    _W, _S, T = _hb._drivers(relationship, known_days, engine.settings)
    rel_stage, soft_ref = _hb._stage(engine.settings, T)
    today = engine.schedule.day(ts)
    proactive_n = (int(state.get("proactive_today") or 0)
                   if state.get("proactive_day") == today else 0)
    ignored_m = int(state.get("ignored_streak") or 0)
    over_ref = proactive_n > soft_ref
    # 玩家回复习惯样本：最近"她发→他回"的间隔（一天内才算），模型判秒回/居中/慢回。
    reply_gaps: list[float] = []
    last_her_ts = None
    for m in sorted(recent, key=lambda x: util.safe_float(x.get("ts"), 0.0)):
        mts = util.safe_float(m.get("ts"), 0.0)
        if m.get("role") == "her":
            last_her_ts = mts
        elif m.get("role") == "user" and last_her_ts is not None:
            g = mts - last_her_ts
            if 0 <= g <= 86400:
                reply_gaps.append(g)
            last_her_ts = None
    reply_gaps = reply_gaps[-20:]
    reply_gap_median = (sorted(reply_gaps)[len(reply_gaps) // 2]
                        if reply_gaps else None)
    # 未闭环话题（分支B：她问了/挂着话题，他没接）。是不是问句、他是不是不想答，
    # 第二十二轮起不再在代码里判——原样给模型，让它自己判断（见 prompts 的 open_topic 段）。
    open_topic = ""
    if last_msg and str(last_msg.get("role")) == "her":
        ht = str(last_msg.get("text") or "").strip()
        if ht.endswith(("?", "？")):
            open_topic = util.squash(ht, 120)
        elif open_loops:
            open_topic = util.squash(str(open_loops[-1].get("text") or ""), 120)

    return Scene(
        now_ts=ts,
        clock=util.clock_str(ts, tzi),
        date_str=util.local(ts, tzi).strftime("%Y-%m-%d"),
        weekday=util.weekday_cn(ts, tzi),
        card=card,
        style_notes=store.style_notes(12),
        user_model=um,
        user_model_text=user_model_digest(
            um,
            int(getattr(engine.settings, "user_model_limit", 3000))),
        user_model_prev=store.user_model_prev(),
        relationship=relationship,
        facts=facts,
        open_questions=open_questions,
        highlights=store.prompt_highlights(3, exclude=recent_ids),
        episodes=episodes,
        journals=store.prompt_journals(),
        recent=recent,
        late_catchup=late_catchup,
        recent_limit=0,   # 第二十九轮：0=单日全读，不按条数切
        affect=affect,
        thread=thread,
        thread_spoken=thread_spoken,
        rollover=float(getattr(engine.settings, "day_rollover_hour", 4.0) or 4.0),
        open_loops=open_loops,
        pending_speech=pending_speech,
        block=current,
        next_block=nxt,
        past_blocks=past,
        day_intent=str(plan.get("intent") or ""),
        state=state,
        events=store.events_today(day),
        trigger=trigger,
        burst=burst or [],
        unseen_for=unseen_for,
        her_last_speech_gap=(ts - her_last) if her_last else None,
        unanswered=unanswered,
        unanswered_for=unanswered_for,
        known_days=known_days,
        reply_gaps=reply_gaps,
        reply_gap_median=reply_gap_median,
        proactive_n=proactive_n,
        ignored_m=ignored_m,
        rel_stage=rel_stage,
        soft_ref=soft_ref,
        over_ref=over_ref,
        open_topic=open_topic,
        tzi=tzi,
    )


SUMMARY_MIN_KEEP = 8      # 至少要压几条，太少不值得调模型
SUMMARY_MAX_KEEP = 48     # 一次塞进提示词的原文上限
SUMMARY_KEEP_WEIGHT = 0.35  # 低于这个权重的句子不进摘要（"嗯""哦""哈哈哈"）


def _pick_for_summary(msgs: list[dict]) -> list[dict]:
    """从一段旧对话里挑"值得被记住的"去压缩。

    为什么不能全丢给模型：60 条里有一半是"嗯""哦""在干嘛"，
    平摊了模型的注意力，压出来的东西就成了流水账。

    规则：
      · 首尾各两条无条件留 —— 那一段怎么开始的、怎么结束的，是上下文；
      · 中间按 weight 筛，闲聊沉下去；
      · 筛完太少就退回最近几条，宁可平庸也不能压空。
    """
    n = len(msgs)
    if n <= SUMMARY_MIN_KEEP:
        return msgs

    picked = []
    for i, m in enumerate(msgs):
        edge = i < 2 or i >= n - 2
        w = float(m.get("weight") or 0.35)
        if edge or w >= SUMMARY_KEEP_WEIGHT:
            picked.append(m)

    if len(picked) < SUMMARY_MIN_KEEP:
        picked = msgs[-SUMMARY_MIN_KEEP:]
    picked = picked[-SUMMARY_MAX_KEEP:]

    # 再按总字数收一遍：transcript 那边超长会截断，而 compact 之后会删掉
    # 这段里的低权重原话 —— 被"中间省了一段"省掉的那截，既没进摘要、
    # 又被删了，就彻底不存在了。所以宁可少挑几条，也别让 transcript 超限。
    #
    # 从尾部往前挑：picked 是旧→新排的，顺着挑会留下最旧的、丢掉最新的，
    # 而"最新的"恰恰最该进记忆。头部 2 条单独保（那一段是怎么开始的）。
    head, rest = picked[:2], picked[2:]
    budget = prompts.TRANSCRIPT_CHAR_LIMIT - sum(
        len(str(m.get("text") or "")) for m in head)
    tail_kept: list[dict] = []
    for m in reversed(rest):
        size = len(str(m.get("text") or ""))
        if tail_kept and budget - size < 0:
            break
        tail_kept.append(m)
        budget -= size
    tail_kept.reverse()
    return head + tail_kept


async def compact(engine) -> bool:
    """把一长段旧对话压成一句"她的记忆"。返回是否压缩了。

    退场路径（2026-11-20 停用）：日记金字塔接管"压旧对话"后，在线链路
    不再调它；只剩 CLI 旧管线维护/回滚用。新库 episode=0。

    并发锁（B3）：多个后台反思可能同时读到同一个 boundary，各压一份、
    互相把游标写回旧值。拿锁后重读游标再决定压哪段。锁是进程内的；
    跨进程的竞态由写入事务里的游标 CAS 兜底。
    """
    lock = getattr(engine, "_compact_lock", None)
    if lock is None:
        lock = asyncio.Lock()
        try:
            engine._compact_lock = lock
        except Exception:
            pass
    async with lock:
        return await _compact_locked(engine)


async def _compact_locked(engine) -> bool:
    # A1：mock（假模型）永不写真实记忆。CLI 层已把 compact --mock 切到
    # 内存库，这里再兜一道：就算有调用方绕过入口直接进来，[mock] 摘要
    # 也不会落库、真原话也不会被删。
    if getattr(engine.settings, "mock", False):
        return False
    store = engine.store
    # 以前拿 episode 表的最大 to_id 当游标，可日记每 12 轮也往 episode 里写一条，
    # 游标被日记一路顶到最新消息旁边，这里就永远凑不够 summary_batch 条原话——
    # prune_messages 实际上从来没跑过。改成自己单独记一个游标。
    boundary = store.kv_get("last_compact_msg_id", None)
    if boundary is None:
        # 老库升级：接着"整段摘要"已经压到的地方开始。只能认 summary，
        # 不能认 diary：日记只记一个瞬间，拿它的末尾当边界，diary 之前
        # 那整段原话就永远没有摘要、低权重原话也永远不清理（新库首轮
        # consolidate 先写 diary 再 compact，必踩）。legacy 老行来源不明，
        # 宁可从 0 重压——读取侧有区间去重，不会把同一段记两遍。
        boundary = store.last_summary_boundary()
        store.kv_set("last_compact_msg_id", boundary)
    boundary = int(boundary or 0)
    last = store.last_message_id()
    if last - boundary < engine.settings.summary_batch:
        return False

    to_id = last - max(8, engine.settings.context_messages)
    if to_id <= boundary:
        return False

    msgs = store.messages_between(boundary, to_id)
    if len(msgs) < 8:
        return False

    # 一次只压最老的 SUMMARY_MAX_KEEP 条。原先把 boundary..to_id 整段都标成
    # "已进摘要"，可提示词里最多只放得下 48 条——积压 90~150 条时，那一多半
    # 既没进摘要、又被 prune 删掉，那段经历就凭空消失了。现在按批推进：
    # 剩下的下一轮接着压（积压越多会连着压几轮，一条都不丢）。
    batch_n = max(SUMMARY_MIN_KEEP,
                  int(getattr(engine.settings, "compact_batch_messages",
                              SUMMARY_MAX_KEEP)))
    batch = msgs[:batch_n]
    batch_to = int(batch[-1]["id"])

    # 同一段经历会有两份记忆（consolidate 的日记 + 这里的摘要），但**不能
    # 因此跳过摘要**：日记只记"一个瞬间"，整段的压缩回忆只有这里产出，
    # 跳过等于把片段层削掉一半还照删原话。重复的代价由读取侧消化——
    # recall_episodes/recent_episodes 按区间去重，同一段经历只进提示词一份
    # （两份是不同的镜头：日记是当时的感受，摘要是整段的回忆；
    # recall 按相关度取更像的那份，recent 取新的那份）。
    kept = _pick_for_summary(batch)
    if len(kept) < SUMMARY_MIN_KEEP:
        # 第二十三轮（#5）：最早两条超长把预算吃光→挑不足 8 条→原来直接
        # return False，游标不动，同一批超长消息永远挡在前面（永久卡死）。
        # 改成把开头的超长消息独立成批压缩：游标只推过它们，原文逐字进摘要
        # （transcript 预算抬到装得下，不截断），剩下的下一轮接着压。
        # 保证前进，且不丢中段。
        oversized = []
        for m in batch[:SUMMARY_MIN_KEEP]:
            if len(str(m.get("text") or "")) > prompts.TRANSCRIPT_CHAR_LIMIT // 2:
                oversized.append(m)
            else:
                break
        if not oversized:
            return False
        kept = oversized
        batch = oversized
        batch_to = int(oversized[-1]["id"])

    # transcript 预算至少装得下 kept 全文：超长独立批不截断→不丢中段。
    t_limit = max(prompts.TRANSCRIPT_CHAR_LIMIT,
                  sum(len(str(m.get("text") or "")) for m in kept) + 200)
    try:
        raw = await engine.llm.json_call(
            system=prompts.SUMMARIZE_SYSTEM,
            user=prompts.summarize_user(transcript(kept, t_limit)),
            temperature=0.5,
            max_tokens=0,   # 不设上限：思考模型自然写完
        )
        summary = str(raw.get("summary") or "").strip()
        # 摘要也是模型输出：指令/操作事故/设定口吻不能进长期记忆。
        # 以前任意非空即入库，是一段免检通道（过滤与 reflect 共用同一份）。
        if not util.memory_text_ok(summary):
            store.log("summary_rejected", {"text": summary[:100]})
            return False
        # 摘要 + 游标 + 清理同一个事务（B3）：以前三次独立提交，中间崩了
        # 不是丢段就是重复。LLM 调用在事务外（事务里等网络会占死写锁）。
        with store.unit_of_work():
            # 游标 CAS：等模型这几十秒里，另一个进程/任务可能已经压过
            # 这一段。游标变了就整块放弃，不写重复摘要、不把游标写回旧值。
            cur = int(store.kv_get("last_compact_msg_id", 0) or 0)
            if cur != boundary:
                log.info("记忆压缩：游标已被推进（%d→%d），这一段不重复压",
                         boundary, cur)
                return False
            store.add_episode(boundary, batch_to, summary, source="summary",
                              idempotent=True)
            store.kv_set("last_compact_msg_id", batch_to)
            # 原话也清一批：只删这一批里权重低的，重要的留着给高亮和事实用。
            # 不清的话 message 表只增不删，跑三个月就是几十万行。
            # C15：只删模型复称过的（weight_src='ai'）——和日记金字塔的
            # prune_settled_messages 同一道门禁。本地正则分只是排队期的
            # 临时占位，模型还没称过的低分句可能藏着具体事实，不能删。
            dropped = store.prune_messages(boundary, batch_to, keep_weight=0.35,
                                           require_ai=True)
        log.info("记忆压缩：%s（%d/%d 条进摘要，清掉 %d 条低权重的原话）",
                 summary[:40], len(kept), len(batch), dropped)
        return True
    except Exception as exc:
        log.warning("记忆压缩失败：%s", exc)
        return False
