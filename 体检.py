# -*- coding: utf-8 -*-
"""体检：她还是不是她。

    python 体检.py

只读数据库，不改任何东西，不调模型。

为什么需要它
------------
`自检.py` 能告诉你机制有没有死，但答不了"她是不是变了"：
    · 她这周每轮说几条？上个月是 2.1 条，现在 1.4 条 —— 她话变少了；
    · 她的单条字数在涨？—— 她开始写长句，那是客服腔的前兆；
    · 问句率在跌？—— 她不再问你了；
    · 3-gram 重复率在涨？—— 她在自我复制。

这些都不是断言能抓的，因为它们没有"正确答案"，只有趋势。
所以这里只给数字，不下结论——像不像她，最后还得你自己读对话。
"""

from __future__ import annotations

import json
import os
import sqlite3
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

from engine import config  # noqa: E402
from engine import metrics, util  # noqa: E402


def _tzi():
    """她的时区。读不到就退回系统时区（_day_str 会兜住）。"""
    try:
        s = config.load(HERE / ".env", resolve_db=False)
        return util.tz(s)
    except Exception:
        return None


def _rollover():
    """换日点读配置（C14：原来硬编码 4.0，改了 DAY_ROLLOVER_HOUR 体检会错）。"""
    try:
        s = config.load(HERE / ".env", resolve_db=False)
        return float(getattr(s, "day_rollover_hour", 4.0))
    except Exception:
        return 4.0


def _find_db() -> Path | None:
    """和数据落点用同一份候选目录（config.db_candidates）。

    以前这里自己猜 `%LOCALAPPDATA%\\她\\`，而引擎实际落在 `她-engine\\`，
    新机器上体检会直接说"没找到数据库"。
    """
    # resolve_db=False：只读工具不许试写。不然在只读环境里 db_path 会被
    # 降级成 :memory:，然后它去找一个根本不存在的库。
    s = config.load(HERE / ".env", resolve_db=False)
    # 文件名要跟落库侧一致：.env 里 DB_PATH=data/她.db 时，
    # 落库那边会保住 "她.db"，体检这边不能还死找 engine.db。
    name = Path(str(s.db_path or "data/engine.db")).name or "engine.db"
    seen: set[Path] = set()
    cands: list[Path] = []
    for d in config.db_candidates(s):
        p = d / name
        if p in seen:
            continue
        seen.add(p)
        try:
            if p.exists() and p.stat().st_size > 0:
                cands.append(p)
        except OSError:
            continue
    # 候选不止一个时挑**最近改过**的：旧目录里可能留着一个早被弃用的空库，
    # 按顺序取第一个会读到它（看起来"一条消息都没有"）。
    if not cands:
        return None
    return max(cands, key=lambda p: p.stat().st_mtime)


def _open_ro(p: Path) -> sqlite3.Connection:
    """只读打开。

    坑：WAL 模式的库在只读打开时会去建/碰 `-shm`，写不了就报
    "unable to open database file"——看起来像路径坏了，其实是权限。
    写不了 -shm 时退到 immutable=1（不读 WAL，可能看到旧一点的数据，
    但趋势报告够用）。
    """
    last: Exception | None = None
    for q in ("?mode=ro", "?mode=ro&immutable=1"):
        try:
            con = sqlite3.connect(p.as_uri() + q, uri=True)
            con.execute("SELECT COUNT(*) FROM sqlite_master")
            return con
        except sqlite3.Error as exc:
            last = exc
    raise sqlite3.OperationalError(f"打不开 {p}（{last}）")


def _row(label: str, m: dict) -> str:
    if not m:
        return f"{label:<8}" + "—".rjust(7) * 6
    return (f"{label:<8}{m['n']:>6}{m['bubbles']:>7.2f}{m['median_len']:>7.1f}"
            f"{m['ask_rate']:>7.2f}{m['period_rate']:>7.2f}{m['repeat']:>7.2f}")


def _hint(d: dict) -> list[str]:
    out = []
    if not d:
        return out
    if d.get("bubbles", 0) <= -0.4:
        out.append("她话变少了（每轮少了大半条）")
    if d.get("bubbles", 0) >= 0.6:
        out.append("她话变多了")
    if d.get("median_len", 0) >= 5:
        out.append("她的句子变长了——客服腔的前兆")
    if d.get("ask_rate", 0) <= -0.08:
        out.append("她问得少了")
    if d.get("repeat", 0) >= 0.05:
        out.append("她在重复自己")
    if d.get("n", 0) <= -40:
        out.append("她说的总量在减少")
    return out


def _pyramid_snapshot(con) -> dict:
    """金字塔体检用的原始数（必须在 con.close() 之前取好）。"""
    d: dict = {"has_journal": bool(con.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name='journal'"
    ).fetchone())}
    if not d["has_journal"]:
        return d
    d["first_msg"] = con.execute("SELECT MIN(ts) m FROM message").fetchone()[0]
    d["actives"] = {
        lv: con.execute(
            "SELECT COUNT(*) c FROM journal WHERE level=? AND archived=0",
            (lv,)).fetchone()[0]
        for lv in ("daily", "weekly", "arc")}
    d["yesterday"] = util.day_key(util.now() - 86400, _tzi(), _rollover())
    d["yesterday_has"] = con.execute(
        "SELECT COUNT(*) c FROM journal WHERE level='daily' AND span_start=?",
        (d["yesterday"],)).fetchone()[0]
    d["kv"] = {}
    for k in ("journal_fail_streak", "journal_stuck_days",
              "journal_stuck_batches", "journal_stuck_arcs"):
        r = con.execute("SELECT v FROM kv WHERE k=?", (k,)).fetchone()
        try:
            d["kv"][k] = json.loads(r[0]) if r and r[0] else None
        except Exception:
            d["kv"][k] = None
    return d


def _arg(name: str) -> str | None:
    argv = sys.argv[1:]
    if name in argv:
        i = argv.index(name)
        if i + 1 < len(argv):
            return argv[i + 1]
    return None


def main() -> int:
    print("=" * 62)
    print("  她 · 体检（只读，不改库，不调模型）")
    print("=" * 62)

    given = _arg("--db")
    p = Path(given).resolve() if given else _find_db()
    if p is None:
        print("\n没找到数据库。先跑一次 `python run.py init` 或 `python run.py bot`。")
        print("指定别的库：python 体检.py --db 路径\\engine.db")
        return 1
    if not p.exists():
        print(f"\n没有这个库：{p}")
        return 1

    con = _open_ro(p)
    log_rows: list = []
    try:
        rows = con.execute(
            "SELECT ts, role, text FROM message ORDER BY id").fetchall()
        try:
            log_rows = con.execute("SELECT ts, kind FROM turn_log").fetchall()
        except sqlite3.Error:
            log_rows = []
        try:
            pyr = _pyramid_snapshot(con)   # 金字塔体检数：关连接前取好
        except sqlite3.Error:
            pyr = {}
    except sqlite3.Error as exc:
        print(f"\n读不了 message 表：{exc}")
        return 1
    finally:
        con.close()

    # 只算她真正说出口的话。以前把 event（生活事件/系统记录）也算进来，
    # 周表的字数、重复率被事件文本污染——她"句子变长"可能只是事件描述变长了。
    hers = [{"ts": r[0], "text": r[2]} for r in rows if r[1] == "her"]
    his = [r for r in rows if r[1] == "user"]

    print(f"\n库：{p}")
    print(f"消息 {len(rows)} 条（她 {len(hers)} / 他 {len(his)}）")
    if not hers:
        print("\n她还一句话都没说过。先跟她聊几句再来体检。")
        return 0

    weeks = metrics.weekly(hers, weeks=4, tzi=_tzi())
    # 没说过话的周就别占行了，但最近一格永远留着（不然新库看不出"这周是空的"）
    shown = [w for w in weeks if w[1].get("n")]
    if not shown:
        shown = weeks[-1:]
    print("\n周      条数   每轮   单条   问句   句号   重复")
    for day, m in shown:
        print(_row(day, m))

    if len(shown) >= 2:
        d = metrics.diff(shown[-1][1], shown[-2][1])
        print()
        if d:
            print(f"比上周：每轮 {d['bubbles']:+.2f} 条，单条 {d['median_len']:+.1f} 字，"
                  f"问句 {d['ask_rate']:+.2f}，句号 {d['period_rate']:+.2f}，"
                  f"重复 {d['repeat']:+.2f}")
            tips = _hint(d)
            for t in tips:
                print(f"  · {t}")
            if not tips:
                print("  · 没有明显变化")
        else:
            print("（上周她没说过话，没法比）")

    # ---- 记忆写入/拒收的周趋势（veto 可见化）----
    # 过滤器拒收是无声的：误伤（"他不得已加班"被当设定口吻扔掉）不报错，
    # 只在 turn_log 里悄悄记一行。拒收数突然变大 = 免疫系统可能在误伤。
    # 这是"引擎不许悄悄决定她记得什么"唯一能被监控的形态。
    kinds = ("consolidate_done", "fact_rejected", "style_note_rejected",
             "impression_rejected", "facts_superseded", "open_question_archived")
    end_ts = max(float(m["ts"]) for m in hers)
    tzi = _tzi()
    print("\n记忆写入/拒收（每周）")
    print("周      整理  事实拒收  风格拒收  印象拒收  归档")
    for k in range(3, -1, -1):
        end = end_ts - k * metrics.WEEK
        start = end - metrics.WEEK
        c = dict.fromkeys(kinds, 0)
        for ts, kind in log_rows:
            if kind in c and start < float(ts or 0) <= end:
                c[kind] += 1
        day = metrics._day_str(end, tzi)
        archived = c["facts_superseded"] + c["open_question_archived"]
        print(f"{day:<7}{c['consolidate_done']:>4}{c['fact_rejected']:>10}"
              f"{c['style_note_rejected']:>10}{c['impression_rejected']:>10}"
              f"{archived:>8}")
        rej = (c["fact_rejected"] + c["style_note_rejected"]
               + c["impression_rejected"])
        if rej >= 6 and rej >= 2 * (c["consolidate_done"] + 1):
            print("  · 这周拒收偏多——过滤器可能在误伤她的真实记忆，"
                  "去 turn_log 抽查 fact_rejected 的理由")

    # ---- 记忆金字塔健康（审查 5-2）：静默停摆不许再来第二次 ----
    print("\n记忆金字塔（日记→周记→35记→进画像）")
    probs: list[str] = []
    try:
        if not pyr.get("has_journal"):
            print("  · 旧库没有记忆金字塔（2026-11-20 之前的记忆），跳过")
        else:
            first_msg = pyr.get("first_msg")
            if first_msg is None:
                print("  · 生活还没开始（库里没有消息），金字塔未启用")
            else:
                first = util.day_key(float(first_msg), _tzi(), _rollover())
                yesterday = pyr["yesterday"]
                cnt = pyr["actives"]
                print(f"  在役篇目  日记 {cnt['daily']}（>9 卡）  "
                      f"周记 {cnt['weekly']}（>6 卡）  35记 {cnt['arc']}（>3 卡）")
                if cnt["daily"] > 9 or cnt["weekly"] > 6 or cnt["arc"] > 3:
                    probs.append("在役篇目超过收拢阈值——收拢可能一直失败，"
                                 "查 turn_log 里 journal_rejected / journal_roll")
                if first < yesterday and not pyr["yesterday_has"]:
                    probs.append(f"昨天（{yesterday}）的日记还没写——补写中，"
                                 "或者卡住了（连续失败会越退越久）")

            streak = (pyr["kv"] or {}).get("journal_fail_streak") or 0
            stuck = (pyr["kv"] or {}).get("journal_stuck_days") or []
            stuck_b = (pyr["kv"] or {}).get("journal_stuck_batches") or []
            stuck_a = (pyr["kv"] or {}).get("journal_stuck_arcs") or []
            print(f"  连续失败退避  {int(streak)} 级    "
                  f"隔离  日子 {len(stuck)} / 批次 {len(stuck_b)} / 35记 {len(stuck_a)}")
            if int(streak) >= 3:
                probs.append("写日记连续失败在退避深处——模型/过滤器有问题，"
                             "查 turn_log 里 journal_rejected 的 reason")
            if stuck or stuck_b or stuck_a:
                probs.append(f"有隔离项（连拒多次）：日子 {'、'.join(stuck[:5])}"
                             f"{'；批次 ' + str(len(stuck_b)) + ' 个' if stuck_b else ''}"
                             f"{'；35记 ' + str(len(stuck_a)) + ' 篇' if stuck_a else ''}"
                             "——确认是误杀就跑 python run.py journal --unstick 解除重试")
            week_ago = util.now() - 7 * 86400
            rej = trunc = 0
            for ts, kind in log_rows:
                if float(ts or 0) > week_ago:
                    if kind == "journal_rejected":
                        rej += 1
                    elif kind in ("journal_too_long", "mem_field_truncated"):
                        trunc += 1
            print(f"  近一周  拒收 {rej} 次    超长/字段截断 {trunc} 次")
            if rej >= 10:
                probs.append("拒收偏多——过滤器可能在误伤长叙述（他的话在引号里"
                             "不该被拦），去 turn_log 抽 journal_rejected 的内容")
    except Exception as exc:
        probs.append(f"金字塔体检没跑完：{type(exc).__name__}: {exc}")
    for p in probs:
        print(f"  ⚠ {p}")
    if not probs:
        print("  ✓ 没有停摆迹象")

    print("\n（数字只是趋势。像不像她，最后还得你自己翻对话。）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
