"""她自己的生活：每天一份安排，到点就有"正在做的事"。

日程由模型生成（含手机状态），引擎只负责：
- 每天确保有一份安排
- 查此刻在哪一段里、下一段是什么
- 把当天的小插曲在到点时落地成"今天发生了"
"""

from __future__ import annotations

import logging
import random
from datetime import datetime

from . import prompts, util

log = logging.getLogger("engine.schedule")

SEASONS = {1: "深冬", 2: "冬末", 3: "初春", 4: "春天", 5: "暮春", 6: "初夏",
           7: "盛夏", 8: "夏末", 9: "初秋", 10: "秋天", 11: "深秋", 12: "入冬"}

# --------------------------------------------------------------------------- #
# 兜底作息：只在模型排出来的日程"明显荒谬"时用。
#
# 为什么不能拿它当主路径：每天都是同一张表，三个月后她的日子会变得可预测。
# 它的作用只有一条——保证她不会在下午三点说"准备睡了"。
# 默认兜底表采用日间作息（6:20 起，22:00 睡）；若定制成人或夜班
# 角色，可按需调整下表，否则仅在模型连续产出无效日程时才会退回这里。
# --------------------------------------------------------------------------- #
# (start, end, activity, place)
WEEKDAY_BLOCKS = [
    ("00:00", "06:20", "还睡着", "床上"),
    ("06:20", "06:45", "刚醒", "家"),
    ("06:45", "07:00", "在吃早饭", "家"),
    ("07:00", "07:15", "在去学校的路上", "路上"),
    ("07:15", "08:00", "在早读", "教室"),
    ("08:00", "11:50", "在上课", "教室"),
    ("11:50", "12:40", "在食堂吃饭", "食堂"),
    ("12:40", "13:50", "趴桌上眯一会儿", "教室"),
    ("13:50", "17:30", "在上课", "教室"),
    ("17:30", "18:10", "在回家的路上", "路上"),
    ("18:10", "19:00", "在吃晚饭", "家"),
    ("19:00", "22:00", "在晚自习", "学校"),
    ("22:00", "22:30", "在回家的路上", "路上"),
    ("22:30", "23:00", "在洗澡", "家"),
    ("23:00", "24:00", "躺床上刷手机", "家"),
]

WEEKEND_BLOCKS = [
    ("00:00", "08:30", "还睡着", "床上"),
    ("08:30", "09:30", "刚醒，赖床", "家"),
    ("09:30", "11:00", "在吃早饭，边刷手机", "家"),
    ("11:00", "12:00", "在写作业", "家"),
    ("12:00", "13:30", "在吃午饭", "家"),
    ("13:30", "15:30", "在看剧", "家"),
    ("15:30", "18:00", "在写作业", "家"),
    ("18:00", "19:30", "在吃晚饭", "家"),
    ("19:30", "22:00", "在看剧，或者刷手机", "家"),
    ("22:00", "24:00", "躺床上刷手机", "家"),
]


def _has_asleep_declaration(plan: dict) -> bool:
    """有没有任何一段真的带了 asleep 声明。

    注意：_normalize_plan 会给每个块补 `"asleep": None`，所以不能判断
    `"asleep" in b`；必须判断值不是 None。None = 模型没声明，False 才是
    模型明确说“醒着（熬夜）”。
    """
    return any(isinstance(b, dict) and b.get("asleep") is not None
               for b in (plan.get("blocks") or []))


def _sane(plan: dict) -> bool:
    """她这一天的安排合不合理。只拦"明显不像人"的，不挑风格。"""
    wake = util.to_minutes(plan.get("wake", ""))
    sleep = util.to_minutes(plan.get("sleep", ""))
    if wake < 0 or sleep < 0:
        return False
    blocks = plan.get("blocks") or []
    if len(blocks) < 4:
        return False
    # 8:00–18:00 之间睡大觉 = 模型胡编（默认按日间作息判断）
    if 8 * 60 <= sleep <= 18 * 60:
        return False
    # 醒着的时间不足 8 小时，也不是人
    if (sleep - wake) % (24 * 60) < 8 * 60:
        return False
    # 第二十二轮（#1）：模型完全没标 asleep（忽略要求）→ 退兜底表（兜底有睡块）。
    # 给了 asleep 字段（哪怕全 false 表示熬夜）则尊重，不强制改睡。
    # 这里必须看值：归一化后每个块都有 "asleep" 键，键存在不等于声明过。
    if blocks and not _has_asleep_declaration(plan):
        return False
    return True


def _daily_rng(day: str) -> random.Random:
    """同一天稳定、不同天不一样。"""
    return random.Random(sum((i + 1) * ord(c) for i, c in enumerate(day or "")))


def fallback_plan(day: str, *, weekend: bool = False) -> dict:
    """退回硬表。带着 day / wake / sleep / blocks，和正常 plan 同构。

    每天同一张表会让她变得可预测，而"可预测"正是最初想避免的。
    所以用日期当种子挪一挪：整体后移 0~25 分钟，交界处各 ±4 分钟。
    纯本地、不调模型、同一天稳定（重启也不会跳）。
    """
    table = WEEKEND_BLOCKS if weekend else WEEKDAY_BLOCKS
    rng = _daily_rng(day)
    shift = rng.randint(0, 25)

    blocks = []
    for i, (start, end, activity, place) in enumerate(table):
        s = util.to_minutes(start)
        e = util.to_minutes(end)
        if i:                       # 第一段从 00:00 开始，不挪
            s += shift + rng.randint(-4, 4)
        e += shift + rng.randint(-4, 4)
        if e <= s:
            e += 24 * 60
        blocks.append({
            "start": util.hm(s), "end": util.hm(e),
            "activity": activity, "place": place,
            "asleep": activity == "还睡着",   # 第二十二轮（#1）：兜底表是我们自己的数据，显式标睡块
            "note": "", "_s": s, "_e": e,
        })
    raw_beats = (
        [(10 * 60 + 40, "睡到自然醒，窗外有人在楼下洗车，水声很响"),
         (16 * 60 + 20, "写了半小时作业就跑去翻歌单，找到一首以前没听过的")]
        if weekend else
        [(12 * 60 + 30, "食堂的番茄炒蛋今天特别咸，回教室喝了两杯水"),
         (21 * 60 + 50, "晚自习最后十分钟老师提前放了，走廊里一下全是人")]
    )
    beats = []
    for minutes, text in raw_beats:
        at = minutes + shift
        beats.append({"at": util.hm(at), "text": text, "_m": at})
    return {
        "day": day,
        "intent": "",
        "wake": util.hm(util.to_minutes("08:30" if weekend else "06:20") + shift),
        "sleep": util.hm(util.to_minutes("01:00" if weekend else "00:30") + shift),
        "blocks": blocks,
        "beats": beats,
    }


class LifeSchedule:
    def __init__(self, store, settings, tzi):
        self.store = store
        self.settings = settings
        self.tzi = tzi

    # ------------------------------------------------------------------ #
    def day(self, ts: float | None = None) -> str:
        return util.day_key(ts if ts is not None else util.now(), self.tzi,
                            self.settings.day_rollover_hour)

    def local_dt(self, ts: float | None = None) -> datetime:
        return util.local(ts if ts is not None else util.now(), self.tzi)

    # ------------------------------------------------------------------ #
    async def ensure(self, llm, card: dict, ts: float | None = None) -> dict:
        """取今天的安排，没有就让模型现编一份。"""
        day = self.day(ts)
        plan = self.store.schedule(day)
        if plan:
            # 旧版本日程可能整份没有 asleep 字段（模型当时还没被要求标）。
            # 不拿 sleep/wake 时间窗在运行时猜睡；把它当成一次"补声明"的
            # 兜底修复：复用 B5 的“只从当前时间往下生成”，让模型补上睡块。
            # 成功则整份换成新计划；失败按 _fallback_ts 一小时后再试。
            if not plan.get("_fallback") and not _has_asleep_declaration(plan):
                plan = dict(plan)
                plan["_fallback"] = True
                plan["_fallback_ts"] = 0.0
                plan["_fallback_reason"] = "legacy_asleep"
                self.store.save_schedule(day, plan)
                log.info("旧日程缺 asleep 声明，安排一次补声明（不猜睡）")
            # B5：兜底计划不钉死整天——1 小时后且非睡眠段，允许重试真模型，
            # 但基于"已经历的日程"往下生成，不推翻上午（用户拍板）。
            if plan.get("_fallback"):
                now = ts or util.now()
                fb_ts = util.safe_float(plan.get("_fallback_ts"), 0.0)
                dt = self.local_dt(now)
                now_min = dt.hour * 60 + dt.minute
                if now - fb_ts >= 3600 and not self._is_asleep(plan, now_min):
                    retried = await self._retry_fallback(llm, card, day, plan, now)
                    if retried is not None:
                        return retried
            return plan

        dt = self.local_dt(ts)
        recent = self._recent_blocks_text(day)
        log.info("生成本日安排：%s", day)
        # 模型调用 + 结构校验一起兜住（B1）：以前 fallback 只管"返回了
        # 但不合理"，json_call 本身抛异常会一路捅到 heartbeat.tick 开头，
        # 把本拍的延迟回合/未接自愈/主动消息/记忆整理全部跳过，下一拍
        # 又重试日程模型——日程坏了，整个消息状态机跟着停摆。
        try:
            raw = await llm.json_call(
                system=prompts.DAYPLAN_SYSTEM,
                user=prompts.dayplan_user(
                    card, day, util.weekday_cn(ts or util.now(), self.tzi),
                    recent, SEASONS.get(dt.month, "")
                ),
                temperature=0.85,
                max_tokens=5000,
            )
            plan = self._normalize_plan(raw, dt)
            if not _sane(plan):
                raise ValueError(
                    f"日程结构不合理（{plan.get('wake')} 起 / {plan.get('sleep')} 睡 / "
                    f"{len(plan.get('blocks') or [])} 段）")
        except Exception as exc:
            log.warning("本日安排生成失败，使用兜底作息：%s", exc)
            plan = fallback_plan(day, weekend=dt.weekday() >= 5)
            plan["_fallback"] = True
            plan["_fallback_ts"] = util.now()
            self.store.log("schedule_fallback",
                           {"day": day, "why": str(exc)[:200]})
        self.store.save_schedule(day, plan)
        self.store.log("schedule", {"day": day, "blocks": len(plan.get("blocks", []))})
        return plan

    async def _retry_fallback(self, llm, card: dict, day: str,
                              plan: dict, now: float) -> dict | None:
        """B5：兜底日 1h 后重试真模型，只从当前时间往下生成（不推翻上午）。"""
        dt = self.local_dt(now)
        now_min = dt.hour * 60 + dt.minute

        rollover_min = self.settings.day_rollover_hour * 60.0

        def _lived(b) -> bool:
            # C5（自查修复）：按"日程日内的相对进度"判。日程日从
            # rollover_hour 开始，now_min 是墙钟分钟，分不清"还没到今晚
            # 那段"和"已过午夜、那段早已结束"（两者都落在低分钟区）。
            # 旧判定 end<=now_min 对跨午夜块（23:00-00:20）在 01:40 会
            # 误判成"还没经历"，重试时模型把昨夜整晚推翻重排；午夜前
            # 结束的晚间块在凌晨同样看不见。统一换成"距 rollover 的
            # 分钟数"：块一旦开始（s_rel <= progress）就算已经历。
            s = util.to_minutes(b.get("start", "00:00"))
            if s < 0:
                return False
            progress = (now_min - rollover_min) % (24 * 60)
            return (s - rollover_min) % (24 * 60) <= progress

        lived = [b for b in (plan.get("blocks") or []) if _lived(b)]
        lived_txt = "；".join(
            f"{b.get('start')}-{b.get('end')} {b.get('activity')}"
            for b in lived) or "（无）"
        try:
            raw = await llm.json_call(
                system=prompts.DAYPLAN_SYSTEM,
                user=prompts.dayplan_user(
                    card, day, util.weekday_cn(now, self.tzi),
                    self._recent_blocks_text(day), SEASONS.get(dt.month, ""))
                + f"\n\n注意：今天到目前为止已经按这个作息过了：{lived_txt}。"
                  "不要推翻已经过去的部分，只从当前时间往下生成剩余安排，"
                  "保持全天连贯。",
                temperature=0.85, max_tokens=5000)
            new = self._normalize_plan(raw, dt)
            if not _sane(new):
                raise ValueError("重试日程仍不合理")
        except Exception as exc:
            self.store.log("schedule_fallback_retry",
                           {"day": day, "why": str(exc)[:200]})
            plan["_fallback_ts"] = now   # 失败也推进，1h 后再试，不每拍刷
            self.store.save_schedule(day, plan)
            return None
        self.store.save_schedule(day, new)
        self.store.log("schedule_fallback_recovered", {"day": day})
        return new

    def _normalize_plan(self, raw: dict, dt: datetime) -> dict:
        blocks = raw.get("blocks")
        if not isinstance(blocks, list):
            blocks = raw.get("items") if isinstance(raw.get("items"), list) else []

        cleaned: list[dict] = []
        for b in blocks:
            if not isinstance(b, dict):
                continue
            start = util.to_minutes(b.get("start", ""))
            end = util.to_minutes(b.get("end", ""))
            if start < 0 or end < 0:
                continue
            if end <= start:
                end += 24 * 60
            activity = str(b.get("activity") or "").strip()[:120]
            # 第二十一轮（独立审查 B8 补全）：dayplan 的 activity/place/note 也过
            # 记忆网关——指令/设定口吻不许以"她今天在做什么"的身份进提示词/日记
            # （与 beat/fact/style 同口径）。activity 是块的核心，不合格整块拒收；
            # place/note 是附属，不合格清空但保留块。
            # 第二十二轮（P2）：日程是生活叙述，不过 meta 子串检查——
            # “在设定闹钟”不是设定口吻。指令/操作事故仍然拦。
            if not util.memory_text_ok(activity, skip_meta=True):
                log.warning("dayplan activity 被记忆网关拒收：%s", activity[:60])
                continue
            place = str(b.get("place") or "").strip()[:60]
            if not util.memory_text_ok(place, skip_meta=True):
                place = ""
            note = str(b.get("note") or "").strip()[:160]
            if not util.memory_text_ok(note, skip_meta=True):
                note = ""
            # 第二十二轮（#1/P3-14）：asleep 纯字段解析——模型偶尔给 "true"/"false"/1/0，
            # 都转成 bool（这不是关键词猜睡，只是类型归一）；其它/缺失→None（没声明=醒着）。
            _ab_raw = b.get("asleep")
            if isinstance(_ab_raw, bool):
                _ab = _ab_raw
            elif isinstance(_ab_raw, (int, float)) and _ab_raw in (0, 1):
                _ab = bool(_ab_raw)
            elif isinstance(_ab_raw, str) and _ab_raw.strip().lower() in (
                    "true", "false", "1", "0"):
                _ab = _ab_raw.strip().lower() in ("true", "1")
            else:
                _ab = None
            cleaned.append({
                "start": util.hm(start),
                "end": util.hm(end),
                "activity": activity,
                "place": place,
                # 睡没睡由模型 asleep 字段声明；None=没声明=醒着。夜间睡块由 dayplan
                # 提示词要求覆盖（纯字段，无时间窗、不猜字）。
                "asleep": _ab,
                "note": note,
                "_s": start,
                "_e": end,
            })
        cleaned.sort(key=lambda x: x["_s"])

        beats = []
        for beat in (raw.get("beats") or []):
            if not isinstance(beat, dict):
                continue
            at = util.to_minutes(beat.get("at", ""))
            text = str(beat.get("text") or "").strip()
            if at < 0 or not text:
                continue
            beats.append({"at": util.hm(at), "text": text[:200], "_m": at})
        beats.sort(key=lambda x: x["_m"])

        wake = util.to_minutes(raw.get("wake", "08:30"))
        sleep = util.to_minutes(raw.get("sleep", "00:30"))
        # 第二十一轮（独立审查 B8 补全）：一天的基调 intent 也过记忆网关。
        intent = str(raw.get("intent") or "").strip()[:200]
        if not util.memory_text_ok(intent, skip_meta=True):
            log.warning("dayplan intent 被记忆网关拒收：%s", intent[:60])
            intent = ""
        return {
            # 用同一个 day_key（4 点换日），别用自然日：同一个字典里存两套
            # 日期语义，下次谁读 plan["day"] 都会跟 day_key 对不上。
            "day": util.day_key(dt.timestamp(), self.tzi, self.settings.day_rollover_hour),
            "intent": intent,
            "wake": util.hm(wake if wake >= 0 else 510),
            "sleep": util.hm(sleep if sleep >= 0 else 30),
            "blocks": cleaned,
            "beats": beats,
        }

    def _recent_blocks_text(self, today: str) -> str:
        rows = self._recent_schedules(3)
        out = []
        for day, plan in rows:
            if day == today:
                continue
            acts = [f"{b.get('start')}-{b.get('end')} {b.get('activity')}"
                    for b in (plan.get("blocks") or [])][:8]
            if acts:
                out.append(f"{day}: " + "；".join(acts))
        return "\n".join(out)

    def _recent_schedules(self, limit: int) -> list[tuple[str, dict]]:
        try:
            rows = self.store.db.execute(
                "SELECT day, plan FROM schedule ORDER BY day DESC LIMIT ?", (limit,)
            ).fetchall()
        except Exception:
            return []
        out = []
        for r in rows:
            try:
                import json
                out.append((r["day"], json.loads(r["plan"])))
            except Exception:
                continue
        return out

    # ------------------------------------------------------------------ #
    def locate(self, plan: dict, ts: float | None = None) -> tuple[dict | None, dict | None]:
        """返回 (此刻所在的那一段, 下一段)。跨午夜也能对上。"""
        dt = self.local_dt(ts)
        now_min = dt.hour * 60 + dt.minute
        blocks = plan.get("blocks") or []

        current = None
        for b in blocks:
            s = b.get("_s", util.to_minutes(b.get("start", "")))
            e = b.get("_e", util.to_minutes(b.get("end", "")))
            if s < 0 or e < 0:
                continue
            if e <= s:
                e += 24 * 60
            # 左闭右开：正好 10:00 时应该算"10:00-11:00 那段"，
            # 用闭区间会选中已经过完的 09:00-10:00，"她这会儿在做"错一格。
            if s <= now_min < e or s <= now_min + 24 * 60 < e:
                current = b
                break

        nxt = None
        best = None
        for b in blocks:
            s = b.get("_s", util.to_minutes(b.get("start", "")))
            if s < 0:
                continue
            delta = (s - now_min) % (24 * 60)
            if delta <= 1:
                continue
            if best is None or delta < best:
                best, nxt = delta, b

        return current, nxt

    @staticmethod
    def _is_asleep(plan: dict, now_min: float) -> bool:
        """她这个点睡没睡——纯模型声明（用户拍板）。

        只看模型在当前时间段标的 asleep 字段：标 True 才睡，没标/标 False 都当醒着
        （熬夜）。**不用 sleep/wake 时间窗兜底，也不猜活动文字**——睡没睡完全由模型
        声明，引擎不猜（排除词列不完，时间窗也是引擎替模型判，都不要）。
        """
        for b in plan.get("blocks") or []:
            s = b.get("_s", util.to_minutes(b.get("start", "")))
            e = b.get("_e", util.to_minutes(b.get("end", "")))
            if s < 0 or e < 0:
                continue
            if e <= s:
                e += 24 * 60
            # 跨午夜块（23:00–01:30）凌晨那半段也要命中。
            if s <= now_min < e or s <= now_min + 24 * 60 < e:
                return bool(b.get("asleep"))   # 没声明 asleep → False（醒着）
        return False   # 没有块覆盖 → 醒着

    def past_blocks(self, plan: dict, ts: float | None = None) -> list[dict]:
        """今天到现在为止已经过完的段落——她自己记得今天干过什么。"""
        if not plan:
            return []
        dt = self.local_dt(ts)
        now_min = dt.hour * 60 + dt.minute
        # 第二十二轮（审查 A2）：不再用“未来就加 1440”的进度折算。
        # 原实现会把今天还没发生的 11:50 午饭、19:00 晚自习也折进上一周期，
        # 在 10:00 的提示词里写成“今天已经做过”。现在按墙钟分两段：
        #   · 换日点之后（now >= rollover）：同一日历日内，开始过且结束过的才算；
        #   · 换日点之前（now < rollover）：只把“昨晚”（12:00 以后开始）算过去，
        #     凌晨 00-06 这类当天早晨的段落仍是未来/进行中。
        # 换日点之前的日期归属本身就跨日；这里保持与既有 due_beats/_lived 的
        # 日程日语义一致，不引入第二套 day_key。
        rollover_min = int(round(getattr(self.settings, "day_rollover_hour", 4.0) * 60))
        out = []
        for b in plan.get("blocks") or []:
            e = b.get("_e", util.to_minutes(b.get("end", "")))
            s = b.get("_s", util.to_minutes(b.get("start", "")))
            if e < 0 or s < 0:
                continue
            if e <= s:
                e += 1440          # 跨午夜段（23:00-01:00 之类）
            if now_min >= rollover_min:
                # 同一日历日：只有“开始过、且已经结束”的段落算过去。
                if s <= now_min and e <= now_min:
                    out.append(b)
            else:
                # 凌晨：晚上 12 点以后开始的段落属于昨天，已结束才算。
                # 凌晨开始的段落（00-06）是今天早晨，不能提前算过去。
                if s <= now_min:
                    if now_min >= e:
                        out.append(b)
                elif s >= rollover_min and now_min + 1440 >= e:
                    out.append(b)
        return out[-6:]

    # ------------------------------------------------------------------ #
    def due_beats(self, plan: dict, ts: float | None = None) -> list[dict]:
        """当天已经到点、但还没落地的小插曲。"""
        dt = self.local_dt(ts)
        now_min = dt.hour * 60 + dt.minute
        # 第十五轮（外部审查 A5/A1）：按换日点（day_rollover_hour）的日程日内
        # 单调进度比较。原来 (now_min - m) % 1440 裸模运算会把 00:00–04:00 的
        # 拍子（属于日程日末尾）在清晨换日后提前触发（如 04:30 触发当晚 01:30，
        # 提前 21 小时）。深夜拍（m≥1440，如 24:20）取模后仍接得住（C4 不变）。
        rollover_min = int(round(getattr(self.settings, "day_rollover_hour", 4.0) * 60))
        prog_now = (now_min - rollover_min) % 1440
        out = []
        for beat in (plan.get("beats") or []):
            m = beat.get("_m", util.to_minutes(beat.get("at", "")))
            if m < 0:
                continue
            prog_beat = (m - rollover_min) % 1440
            if 0 <= prog_now - prog_beat <= 240:
                out.append(beat)
        return out
