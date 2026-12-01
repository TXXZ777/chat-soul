"""出口队列：所有"要说的话"先落库再发送。

好处是：进程重启不丢；连发多条可以有真实间隔；"在打字"这个动作可以先于文字出现。

"决定要说"和"已经说出口"是两件事：ever_her、first_unseen_ts 的清除、
主动消息的冷却/每日计数，都只在 transport.send 真正成功之后提交。
入队即记账的话，三次发送失败/TTL 过期/整轮作废时，状态会显示"她已经回了"，
而他一个字都没收到——未接消息的自愈也就永远不触发了。
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from difflib import SequenceMatcher

from . import util
from .writer import Bubble, bubble_gaps

log = logging.getLogger("engine.outbox")

MAX_TYPING = 22.0     # 单条"正在输入"最长展示时间
MAX_TRIES = 3
DEDUPE_WINDOW = 1800.0  # 只跟最近半小时她说过的话比
# 半小时内她会说很多句：只看最近 12 条的话，聊得密的时候这个窗口很快就
# 滚过去了，半小时内原样重复一句还是会被发出去（线上 23:42 又把 23:15
# 那句"我平时也不这么说话"说了一遍）。条数放宽到足以覆盖整个时间窗，
# 真正的边界是 DEDUPE_WINDOW，不是条数。
DEDUPE_LOOKBACK = 120


def _norm(text: str) -> str:
    return "".join(str(text).split()).strip("。！？!?，,、…~～ ")


def _too_similar(a: str, b: str) -> bool:
    """跨回合判重。短句（"嗯""在"）不算——人本来就会重复。

    只拦两种：完全一样且不短；以及都够长、换几个字又发一遍。
    """
    a, b = _norm(a), _norm(b)
    if not a or not b:
        return False
    if a == b:
        return len(a) >= 6
    if len(a) < 10 or len(b) < 10:
        return False
    return SequenceMatcher(None, a, b).ratio() >= 0.82


class Outbox:
    def __init__(self, engine):
        self.engine = engine
        self.store = engine.store
        self._lock = asyncio.Lock()
        # 上一次"整轮过期丢弃"的时刻。连着丢两轮就等于她一直不说话，
        # 所以第二轮不再丢（见 _drop_if_stale）。
        self._last_stale_drop = 0.0

    # ------------------------------------------------------------------ #
    def enqueue_bubbles(self, bubbles: list[Bubble], *, kind: str = "bubble",
                        start_delay: float = 0.0, ttl: float = 7200.0,
                        turn_id: str = "", base_id: int | None = None,
                        holding: bool = False) -> list[int]:
        """排好每条的发送时刻，返回真正入队的 outbox ID 列表。

        due 存的是"她开始打这条字"的时刻，打字时长由 pump 在发送前消耗。
        所以真正发出去的时刻是 due + typing，不是 due + 2×typing。

        返回 ID 而不是"最后一条的时刻"：调用方要能分辨"一条都没入队"
        （整轮被判重）——主动消息那种情况不该消耗冷却和每日额度。
        """
        engine = self.engine
        now = time.time()
        recent = self.store.recent_her_texts(DEDUPE_LOOKBACK,
                                             since=now - DEDUPE_WINDOW)
        recent += [str(p.get("text") or "") for p in self.store.pending_speech(12)
                   if str(p.get("status")) in {"pending", "sending"}]
        kept: list[Bubble] = []
        for b in bubbles:
            if (any(_too_similar(b.text, old) for old in recent)
                    or any(_too_similar(b.text, k.text) for k in kept)):
                log.info("跨回合重复，丢掉：%s", util.squash(b.text, 40))
                self.store.log("send_dedupe", util.squash(b.text, 80))
                continue
            kept.append(b)
        if not kept:
            # 他问了，她总得答。整轮都被判成"和刚才说的一样"时，重复也比
            # 一个字不说好——沉默是这里最像"坏掉"的反应。主动开口仍然可以
            # 整轮丢掉：那是她自己起的话头，没人等着。
            if kind == "proactive" or not bubbles:
                return []
            kept = [bubbles[0]]
            log.info("整轮都被判重复，保留第一条：%s",
                     util.squash(bubbles[0].text, 40))
        gaps = bubble_gaps(engine, kept)
        t = now + max(0.0, start_delay)
        ids: list[int] = []
        for b, gap in zip(kept, gaps):
            t += gap                       # 上一条发完之后，隔这么久才抬手打这条
            typing = min(MAX_TYPING, util.typing_seconds(
                b.text, engine.settings.char_per_second,
                engine.settings.typing_padding, engine.rng))
            ids.append(self.store.enqueue(t, kind, {
                "text": b.text,
                "typing": typing,
                "ttl": ttl,
                "turn_id": turn_id,
                "base_id": base_id if base_id is not None else self.store.last_message_id(),
                # 第十六轮补遗（外部审查 A1）：垫场话不是回答，送达不清未接标记。
                "holding": bool(holding),
            }))
            t += typing                    # 打完才能轮到下一条
        return ids

    # ------------------------------------------------------------------ #
    async def pump(self) -> None:
        async with self._lock:
            self._sweep_stale()
            await self._pump_once()

    def _sweep_stale(self) -> None:
        """收尾"整轮在发送前就被标 stale"的行（第三十九轮，外部复查 #7）。

        stale_pending_before 只改状态；泵以前只看 pending，这些行永远轮不到
        _turn_terminal → 主动冷却不落地、_proactive_meta 只能等 1 小时扫描。
        这里按 turn_id 各收尾一次（_turn_terminal 内部只处理"整轮一条都没发"），
        然后把行标 dropped，别一直躺在表里。
        """
        rows = self.store.stale_items(200)
        if not rows:
            return
        seen: set[str] = set()
        for it in rows:
            payload = _payload(it)
            tid = str(payload.get("turn_id") or "")
            if tid and tid not in seen:
                seen.add(tid)
                self._turn_terminal(it, payload, stale=True)
        for it in rows:
            self.store.finish_item(it["id"], "dropped")
        self.store.log("send_stale_swept", {"n": len(rows)})

    def _drop_if_stale(self, item: dict, payload: dict) -> bool:
        """这一轮还没开口、他却已经说了新话：整轮作废。返回 True=已丢弃。

        typing 前后各查一次：打字那几秒到二十几秒里他完全可能插话。
        """
        turn_id = str(payload.get("turn_id") or "")
        base_id = payload.get("base_id")
        if not (turn_id and base_id is not None):
            return False
        if self.store.turn_has_sent(turn_id):
            # 已经开口的那半段属于同一段话，不作废。
            return False
        if payload.get("said_once"):
            # 长消息部分送达后的余段（C4）：前半段他已经收到了，行却还
            # 是 pending（turn_has_sent 认不到）。这半句属于已经开口的
            # 那段话，不能因为他插话就拦腰丢掉。
            return False
        if not self.store.user_message_after(int(base_id)):
            return False
        # 他打字快的时候，会连着每一轮都在生成期间补一句。以前是
        # 每一轮都丢——他看到的永远是"正在输入…"然后什么都没发生。
        # 连着丢过一轮之后就不丢了：第二轮照发，让下一轮接新的话。
        since_drop = time.time() - self._last_stale_drop
        guard = float(getattr(self.engine.settings, "stale_drop_guard", 120.0))
        if since_drop < guard:
            log.info("上一轮刚过期丢过（%.0f 秒前），这一轮照发", since_drop)
            return False
        n = self.store.drop_turn_pending(turn_id)
        if not n:
            # drop_turn_pending 现在按 turn_id 索引扫（不再限一小时，C2/C9）。
            # 若队首这条不属于该回合或更老而扫不到，至少把它自己丢掉，
            # 否则它永远发不出去，还一直堵着后面的气泡。
            self.store.finish_item(item["id"], "dropped")
            n = 1
        # 只有真的丢掉了东西才算"刚丢过"。没丢也记时间的话，
        # 接下来 120 秒该丢的会全被放过去。
        self._last_stale_drop = time.time()
        self.store.log("send_stale", {"turn": turn_id, "n": n})
        log.info("回合已过期，丢弃 %d 条（他先说了新话）", n)
        self._turn_terminal(item, payload, stale=True)
        return True

    def _turn_terminal(self, item: dict, payload: dict, *, stale: bool) -> None:
        """一条气泡到达终态后，看整轮是不是"一条都没说出去"。

        是的话：普通回复要安排重试——他那句还挂着，不能只留一条日志
        就算回了；主动消息要退避——不计数，但也别每拍再刷一次模型。
        """
        turn_id = str(payload.get("turn_id") or "")
        if not turn_id:
            return
        # 还有已发出/在途/待发的，整轮就没结束，谈不上失败。
        if self.store._turn_rows(turn_id, ("sent", "sending", "pending")):
            return
        # B2：走到这里 = 整轮一条都没发出去（被插话作废/空文本/TTL/重试耗尽）。
        # 这一轮对她完全没发生：撤 thread/open_loop/情绪/appraisal。
        # 重试中的 bump 不会进来；有 sent 行的也在上面提前 return 了。
        try:
            self.engine.rollback_unsent_turn(turn_id)
        except Exception:
            pass
        if str(item.get("kind") or "") == "proactive":
            hb = getattr(self.engine, "heartbeat", None)
            if hb is not None:
                hb.note_proactive_failed(turn_id, stale=stale)
            return
        if stale:
            return    # 他说了新话，新回合会接住，不用补
        base_id = payload.get("base_id")
        if base_id is not None and self.store.user_message_after(int(base_id)):
            return
        retry = getattr(self.engine, "_retry_after_send_failure", None)
        if retry is not None:
            retry()

    async def _pump_once(self) -> None:
        items = self.store.due_items()
        if not items:
            return
        max_tries = max(1, int(getattr(self.engine.settings, "send_max_tries",
                                       MAX_TRIES)))
        retry_base = float(getattr(self.engine.settings, "send_retry_base", 8.0))
        # 只发队首。一条失败时它的 due 会被推后，如果不卡队首，后面的气泡
        # 就会插队 —— 顺序会乱（"刚才在上课""老师拖堂了"……八秒后"在"）。
        # pump 每秒一次，一次发一条完全够（气泡间隔本来就是 2~15 秒）。
        head = self.store.head_pending_id()
        if head is None:
            return
        # 第二十六轮（新眼睛 P0）：原来比 items[0](按 due) 与 head(按 id)。队首
        # 失败被 bump 推后 due 后，后面那条 due 更早、恒为 items[0] → 永远
        # mismatch → 队首再也没机会发（TTL 都走不到）→ 整条队列死锁、心跳全停。
        # 改成：在 due 列表里找 head；head 没到点就等（保序），到点只发 head
        # （不管别人 due 更早）。
        head_item = next((i for i in items if int(i["id"]) == int(head)), None)
        if head_item is None:
            return  # 队首还没到点：等，不插队
        items = [head_item]
        for item in items[:1]:
            payload = _payload(item)
            text = str(payload.get("text") or "").strip()
            if not text:
                self.store.finish_item(item["id"], "dropped")
                self._turn_terminal(item, payload, stale=False)
                continue

            # 这一轮还没开口，他已经又发了一条：整轮作废，让新回合接住他。
            if self._drop_if_stale(item, payload):
                continue

            ttl = util.safe_float(payload.get("ttl"), 7200.0)
            if time.time() - float(item["created"]) > ttl:
                self.store.finish_item(item["id"], "dropped")
                self.store.log("send_expired", {"text": util.squash(text, 60)})
                self._turn_terminal(item, payload, stale=False)
                continue

            turn_id = str(payload.get("turn_id") or "")
            base_id = payload.get("base_id")
            typing = util.safe_float(payload.get("typing"), 1.0)
            try:
                await self.engine.transport.typing()
                if typing > 0:
                    await asyncio.sleep(min(MAX_TYPING, typing))
                # typing 这一觉里他可能插了话、/reset 可能清了队列：
                # 醒来再查一次，别把已经作废的话发出去。
                if self._drop_if_stale(item, payload):
                    continue
                # 条件认领：只有仍是 pending 的才改 sending。
                # 认领失败 = 已被标 stale/dropped，或被另一个实例认领。
                if not self.store.mark_sending(item["id"]):
                    status = self.store.item_status(item["id"])
                    if status in ("stale", "dropped"):
                        self._turn_terminal(item, payload, stale=(status == "stale"))
                    continue
                # 主动计数只在"这一轮第一次确认送达"时提交：
                # sending 不算 sent（还不确定对方收没收到）。
                # said_once：长消息部分送达过后半段重试时，这条还没变成
                # sent，但"她开过口"已经提交过了，不能重复计数。
                was_sent = (self.store.turn_has_sent(turn_id, include_sending=False)
                            if turn_id else True) or bool(payload.get("said_once"))
                result = await self.engine.transport.send(text)
                # 兼容旧 transport / 测试桩：返回 None 按"整条送达"处理。
                if result is None:
                    result = util.SendResult(delivered_text=text, complete=True)
            except Exception as exc:
                # 不要在这里 +1：bump_item 自己会 tries=tries+1。
                # 两头都加的话 max_tries=3 实际只重试 2 次。
                tries = int(item["tries"])
                if tries + 1 >= max_tries:
                    self.store.finish_item(item["id"], "dropped")
                    log.warning("发送放弃：%s", exc)
                    # 进 turn_log：README 说那是"排查她为什么不说话的唯一凭据"，
                    # 只写文件日志的话，翻数据库的人永远看不到少了一句。
                    self.store.log("send_dropped",
                                   {"text": util.squash(text, 80), "err": str(exc)[:200]})
                    self._turn_terminal(item, payload, stale=False)
                else:
                    bumped = self.store.bump_item(item["id"], delay=retry_base * (tries + 1))
                    if not bumped:
                        # 第十六轮补遗（外部审查 B13）：/clearq 已把它标 dropped，
                        # bump 改不动（rowcount=0）——不复活用户明确清掉的队列。
                        self.store.finish_item(item["id"], "dropped")
                        self._turn_terminal(item, payload, stale=True)
                        break
                    log.warning("发送失败（%d/%d）：%s", tries + 1, max_tries, exc)
                    self.store.log("send_retry",
                                   {"n": tries + 1, "text": util.squash(text, 80),
                                    "err": str(exc)[:200]})

                # 一条失败就停这一批：后面的气泡必须等它，否则顺序会乱。
                # 实测三条（在 / 刚才在上课 / 老师拖堂了），第一条失败后
                # 后两条照发，她实际说出去的是「刚才在上课」「老师拖堂了」
                # …… 八秒后 ——「在」。代价是最多晚 8 秒，换回顺序。
                break

            # 记账放在发送的 try 外面：他那边已经收到了，add_message 这类
            # 写库要是抛了不能当成"发送失败"去重发一遍——那就是同一句话
            # 他说两遍。宁可这条记录缺一次，也不能重复说。
            try:
                delivered = str(getattr(result, "delivered_text", "") or "")
                complete = bool(getattr(result, "complete", True))
                remainder = str(getattr(result, "remainder", "") or "")
                if complete:
                    # B3（第二十二轮）：已发送后的“记消息 / 关队列 / 提交状态”
                    # 必须原子。以前 add_message 成功、_commit_said 失败时，
                    # first_unseen_ts 还挂着，下一轮可能再答一遍。
                    with self.store.unit_of_work():
                        self.store.add_message("her", delivered or text, {
                            "src": item["kind"], "turn_id": turn_id,
                            "holding": bool(payload.get("holding"))})
                        self.store.finish_item(item["id"], "sent")
                        self._commit_said(item, turn_id, base_id, was_sent)
                    log.info("发出：%s", util.squash(text, 40))
                elif delivered:
                    # 部分送达（C4）：只把他真收到的记进对话历史；没发出的
                    # 后半段改回队列、只重试那一段——不整条重发（他会把
                    # 前几段再看一遍），也不把整条记成"她说过"（她的记忆
                    # 会包含他根本没收到的话）。
                    with self.store.unit_of_work():
                        self.store.add_message("her", delivered, {
                            "src": item["kind"], "turn_id": turn_id,
                            "holding": bool(payload.get("holding"))})
                        self._commit_said(item, turn_id, base_id, was_sent)
                        tries = int(item["tries"])
                        if tries + 1 >= max_tries:
                            self.store.finish_item(item["id"], "dropped")
                            self.store.log("send_dropped", {
                                "text": util.squash(remainder, 80),
                                "err": "长消息后半段重试耗尽（前半段已送达）"})
                            log.warning("长消息后半段没发出去（前半段已送达）：%s",
                                        util.squash(remainder, 40))
                        else:
                            payload["text"] = remainder
                            payload["said_once"] = True
                            self.store.update_payload(item["id"], payload)
                            bumped = self.store.bump_item(item["id"],
                                                          delay=retry_base * (tries + 1))
                            if not bumped:
                                # 第十七轮补遗（审查 3.3）：/clearq 已丢弃，bump 改不动——
                                # 不复活，也不误报"稍后重试"。
                                self.store.finish_item(item["id"], "dropped")
                            else:
                                self.store.log("send_partial", {
                                    "delivered": util.squash(delivered, 60),
                                    "remainder": util.squash(remainder, 60)})
                                log.info("长消息部分送达，后半段 %.0f 秒后重试",
                                         retry_base * (tries + 1))
                else:
                    # 一个字没发出去又不完整：按发送失败处理。
                    tries = int(item["tries"])
                    if tries + 1 >= max_tries:
                        self.store.finish_item(item["id"], "dropped")
                        self.store.log("send_dropped", {
                            "text": util.squash(text, 80),
                            "err": "transport 报告未完整且零送达"})
                        self._turn_terminal(item, payload, stale=False)
                    else:
                        self.store.bump_item(item["id"],
                                             delay=retry_base * (tries + 1))
                        self.store.log("send_retry", {
                            "n": tries + 1, "text": util.squash(text, 80),
                            "err": "未完整且零送达"})
            except Exception as exc:
                # 至少把队列里这条关掉，不然它一直挂在 sending 上。
                try:
                    self.store.finish_item(item["id"], "sent")
                except Exception:
                    pass
                log.exception("发出去了但记账失败（不重发）：%s", exc)
                try:
                    self.store.log("send_bookkeeping_error",
                                   {"text": util.squash(text, 60),
                                    "err": str(exc)[:200]})
                except Exception:
                    pass

    def _commit_said(self, item: dict, turn_id: str, base_id,
                     was_sent: bool) -> None:
        """真正说出口之后的状态提交（整条/部分送达共用）。

        ever_her、未接标记清除、主动冷却/每日计数都只在这里提交——
        入队即记账的话，发送全失败时状态会显示"她已经回了"，
        而他一个字都没收到，未接自愈也永远不触发。
        """
        self._last_stale_drop = 0.0   # 说出口了，连续丢的计数归零
        self.store.patch_state({"last_bot_ts": time.time()})
        self.store.kv_set("ever_her", True)
        # 未接标记：他在这轮生成期间又发了新话时不能清，
        # 那条新消息还没被接，清了自愈就断了。
        # 第十六轮补遗（外部审查 A1）：垫场话（holding）不是回答——送达也不清
        # 未接标记，否则定时一旦丢失（重启/睡着/clearq），他的问题就永久没人接。
        # 第二十二轮补遗（A1）：主动消息默认也不清。P2-3 撤掉"未接不主动"的
        # 硬闸门后，她可以在他有话没被接时自说自话；若这时按普通回复清标记，
        # 他的问题就被当成"已接"，之后不会再补答。调用方确实要把它标成
        # 回答时，显式写 payload.answers_unseen=True（目前只有普通用户回合默认）。
        payload = _payload(item)
        is_proactive = str(item.get("kind") or "") == "proactive"
        answers_unseen = bool(payload.get("answers_unseen", not is_proactive))
        if (answers_unseen
                and not payload.get("holding")
                and base_id is not None
                and not self.store.user_message_after(int(base_id))):
            self.store.patch_state({"first_unseen_ts": None})
        if self.store.state().get("send_fail_streak"):
            self.store.patch_state({"send_fail_streak": 0})
        # 主动消息的冷却/每日计数/ignored streak：首次确认送达才提交。
        if str(item["kind"]) == "proactive" and turn_id and not was_sent:
            hb = getattr(self.engine, "heartbeat", None)
            if hb is not None:
                hb.note_proactive_delivered(turn_id)


def _payload(item: dict) -> dict:
    try:
        raw = json.loads(item.get("payload") or "{}")
        return raw if isinstance(raw, dict) else {}
    except Exception:
        return {}
