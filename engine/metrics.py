# -*- coding: utf-8 -*-
"""体检指标：她还是不是她。

和 `自检.py` 的分工：
    自检 —— 断言。机制死没死，过或不过。
    体检 —— 趋势。她这周比上周是更短、更少问句、还是更少连发。

这里全是纯函数，不碰数据库、不调模型，方便被自检钉住。
数据由 `体检.py` 从 message 表读出来喂进来。
"""

from __future__ import annotations

import re
import statistics

TURN_GAP = 90.0       # 两条之间超过这个秒数，就算新的一轮
WEEK = 7 * 86400


def split_turns(msgs: list[dict], gap: float = TURN_GAP) -> list[list[dict]]:
    """按时间间隔把消息切成"一次发言"。"""
    turns: list[list[dict]] = []
    cur: list[dict] = []
    for m in msgs:
        ts = float(m.get("ts") or 0)
        if cur and ts - float(cur[-1].get("ts") or 0) > gap:
            turns.append(cur)
            cur = []
        cur.append(m)
    if cur:
        turns.append(cur)
    return turns


def _repeat_rate(msgs: list[dict]) -> float:
    """3-gram 重复率：越高说明她开始自我复制。"""
    text = "".join(str(m.get("text") or "") for m in msgs)
    if len(text) < 3:
        return 0.0
    grams = [text[i:i + 3] for i in range(len(text) - 2)]
    return round(1 - len(set(grams)) / len(grams), 3)


def summarize(msgs: list[dict]) -> dict:
    """一段消息的画像。空段返回 {}。"""
    if not msgs:
        return {}
    turns = split_turns(msgs)
    per_turn = [len(t) for t in turns]
    lens = [len(str(m.get("text") or "")) for m in msgs]
    n = len(msgs)
    q = sum(1 for m in msgs if is_question(str(m.get("text") or "")))
    p = sum(1 for m in msgs if str(m.get("text") or "").rstrip().endswith("。"))
    return {
        "n": n,
        "turns": len(turns),
        "bubbles": round(statistics.fmean(per_turn), 2),
        "median_len": round(statistics.median(lens), 1),
        "ask_rate": round(q / n, 2),
        "period_rate": round(p / n, 2),
        "repeat": _repeat_rate(msgs),
    }


def is_question(text: str) -> bool:
    """她问没问人。

    不能只看问号——她几乎不打问号（"胃还疼不疼""你呢"都不带）。只看 ？ 的话，
    一天 44 条问句会被算成 0，看报告的人会以为她完全不关心对方。
    """
    t = str(text or "")
    if "？" in t or "?" in t:
        return True
    if len(t) > 40:          # 长句里出现"什么"多半是陈述，不算问
        return False
    return bool(re.search(
        r"吗|呢|还是|什么|怎么|哪儿|哪里|哪|谁|多少|几点|"
        r"是不是|对不对|有没有|好不好|行不行|要不要", t))


def weekly(msgs: list[dict], weeks: int = 4, tzi=None) -> list[tuple[str, dict]]:
    """按 7 天窗口倒推分组，返回 [(窗口结束日, 指标), …]，从旧到新。

    tzi 是她的时区。不传就退回系统本地时区——但那样跨时区/改了
    TZ 的机器上，"哪一周"的标签会跟她那边差一天。
    """
    if not msgs:
        return []
    latest = max(float(m.get("ts") or 0) for m in msgs)
    out: list[tuple[str, dict]] = []
    for k in range(weeks - 1, -1, -1):
        end = latest - k * WEEK
        start = end - WEEK
        chunk = [m for m in msgs if start < float(m.get("ts") or 0) <= end]
        day = _day_str(end, tzi)
        out.append((day, summarize(chunk)))
    return out


def _day_str(ts: float, tzi=None) -> str:
    """窗口结束日，按她所在时区算。"""
    if tzi is not None:
        try:
            from . import util
            return util.local(ts, tzi).strftime("%m-%d")
        except Exception:
            pass
    import time
    return time.strftime("%m-%d", time.localtime(ts))


def diff(new: dict, old: dict) -> dict:
    """两周之间变了多少。空段返回 {}。"""
    if not new or not old:
        return {}
    keys = ("bubbles", "median_len", "ask_rate", "period_rate", "repeat", "n")
    return {k: round(new.get(k, 0) - old.get(k, 0), 2) for k in keys}
