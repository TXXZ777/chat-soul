"""纯工具函数：时间、随机、JSON 容错、文本切分。无业务语义。"""

from __future__ import annotations

import json
import logging
import math
import random
import re
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from difflib import SequenceMatcher
from typing import Any, Iterable

log = logging.getLogger("engine.util")


# --------------------------------------------------------------------------- #
# 发送回执
# --------------------------------------------------------------------------- #
@dataclass
class SendResult:
    """transport.send 的返回值：长消息分段发送时，"发出去多少"必须说实话。

    以前 send 返回 None，outbox 只能把整条原文记成"她说过的"——
    QQ 后半段发送失败时，她记忆里包含他根本没收到的一半；
    Telegram 后段失败整条重试，他又把前几段看了一遍。

    · delivered_text：对方实际收到的文本（只把这部分记进对话历史）；
    · complete：整条是否发完；
    · remainder：没发出去的部分（outbox 只重试这一段）。

    兼容：旧 transport / 测试桩返回 None 时，outbox 按"整条送达"处理。
    """
    delivered_text: str = ""
    complete: bool = True
    remainder: str = ""


# --------------------------------------------------------------------------- #
# 时间
# --------------------------------------------------------------------------- #
def now() -> float:
    return time.time()


def tz(settings) -> timezone:
    """优先用 zoneinfo；Windows 上缺 tzdata 时退回固定偏移。"""
    try:
        from zoneinfo import ZoneInfo  # 需要 tzdata 包，缺了就退回
        return ZoneInfo(getattr(settings, "tz_name", "UTC"))  # type: ignore[return-value]
    except Exception as exc:
        offset = float(getattr(settings, "utc_offset_hours", 8.0))
        # 拼错时区/缺 tzdata 不能静默：所有日程、换日、日记归属都会偏。
        log.warning("时区 %r 不可用，回退 UTC%+g（%s）",
                    getattr(settings, "tz_name", ""), offset, exc)
        return timezone(timedelta(hours=offset))


def local(ts: float, tzi: timezone) -> datetime:
    return datetime.fromtimestamp(ts, tzi)


def hm(minutes: float) -> str:
    m = int(round(minutes)) % (24 * 60)
    return f"{m // 60:02d}:{m % 60:02d}"


def to_minutes(text: str) -> float:
    """'9:30' / '09:30' / '10' → 分钟数。失败返回 -1。"""
    s = str(text).strip().replace("：", ":")
    m = re.match(r"^(\d{1,2})(?::(\d{1,2}))?$", s)
    if not m:
        return -1.0
    h = int(m.group(1))
    mi = int(m.group(2) or 0)
    if not (0 <= h <= 24) or not (0 <= mi < 60):
        return -1.0
    return h * 60.0 + mi


def day_key(ts: float, tzi: timezone, rollover_hour: float = 4.0) -> str:
    """以 rollover_hour 为界算"哪一天"。凌晨 3 点仍算前一天。"""
    dt = local(ts, tzi) - timedelta(hours=rollover_hour)
    return dt.strftime("%Y-%m-%d")


def day_start(ts: float, tzi: timezone, rollover_hour: float = 4.0) -> float:
    """当前 day_key 的起点时间戳：这一天从 rollover_hour 开始。

    记忆金字塔的"原话 24h 退出回忆"就以它为界：写了日记的那天整体退出，
    当前 day_key 的原话还留在回忆里。
    """
    shifted = local(ts, tzi) - timedelta(hours=rollover_hour)
    start = shifted.replace(hour=0, minute=0, second=0, microsecond=0) \
        + timedelta(hours=rollover_hour)
    return start.timestamp()


def day_ts(day: str, tzi: timezone, rollover_hour: float = 4.0) -> float:
    """day_key（"YYYY-MM-DD"）那一天的起点时间戳（rollover_hour 点，按墙钟）。

    与 day_start 同一算法：在本地墙钟上加 rollover 小时，再取时间戳。
    以前是"午夜时间戳 + 固定秒数"——夏令时切换日会差一小时，和
    day_key/day_start 不互逆，日记窗口会错一整天（第九轮审查发现）。
    Asia/Shanghai 无 DST，行为不变。
    """
    dt = datetime.strptime(day, "%Y-%m-%d").replace(tzinfo=tzi)
    return (dt + timedelta(hours=rollover_hour)).timestamp()


def next_day(day: str) -> str:
    """day_key 的次日（跨月/跨年/闰日都按日历走）。"""
    d = datetime.strptime(day, "%Y-%m-%d") + timedelta(days=1)
    return d.strftime("%Y-%m-%d")


def clock_str(ts: float, tzi: timezone, with_date: bool = False) -> str:
    dt = local(ts, tzi)
    if with_date:
        return dt.strftime("%Y-%m-%d %H:%M")
    return dt.strftime("%H:%M")


def weekday_cn(ts: float, tzi: timezone) -> str:
    dt = local(ts, tzi)
    return "周" + "一二三四五六日"[dt.weekday()]


def humanize_gap(seconds: float) -> str:
    """把秒数说成人话，用于给模型提供上下文（不是给用户看的文案）。"""
    s = max(0.0, seconds)
    if s < 60:
        return f"{int(s)} 秒"
    if s < 3600:
        return f"{int(s // 60)} 分钟"
    if s < 86400:
        return f"{s / 3600:.1f} 小时"
    return f"{s / 86400:.1f} 天"


# --------------------------------------------------------------------------- #
# 数值
# --------------------------------------------------------------------------- #
def clamp(v: float, lo: float = 0.0, hi: float = 1.0) -> float:
    return max(lo, min(hi, v))


def lerp(a: float, b: float, t: float) -> float:
    return a + (b - a) * clamp(t)


def jitter(rng: random.Random, bounds: tuple[float, float]) -> float:
    lo, hi = float(bounds[0]), float(bounds[1])
    if hi < lo:
        lo, hi = hi, lo
    return rng.uniform(lo, hi)


def typing_seconds(text: str, cps: float, padding: tuple[float, float], rng: random.Random) -> float:
    """按字数估算"她在打字"的时长。只是节奏模拟，不涉及内容。"""
    base = len(text or "") / max(0.5, cps)
    return max(0.4, base + jitter(rng, padding))


# --------------------------------------------------------------------------- #
# JSON 容错
# --------------------------------------------------------------------------- #
_FENCE = re.compile(r"```(?:json|JSON)?\s*(.*?)```", re.S)


def unwrap_json_fence(raw: str) -> str:
    """剥掉 ```json 围栏，返回模型真正写的内容。

    判断"是不是被截断"必须看剥壳之后的结尾：中转站的 Claude 会把
    JSON 包进围栏，原始字符串最后是反引号，不是 } 或 ]。
    """
    text = (raw or "").strip()
    m = _FENCE.search(text)
    return m.group(1).strip() if m else text


def parse_json_loose(raw: str) -> dict[str, Any] | None:
    """模型返回的 JSON 常带围栏/前后废话/尾逗号，这里尽量救回来。"""
    if not raw:
        return None
    text = raw.strip()
    m = _FENCE.search(text)
    if m:
        text = m.group(1).strip()

    # 多个候选，**只有真正能解析的才采用** —— 这就是"改到正常字符串内部"
    # 的天然闸门：改坏了就解析不出来，那一版就不算数。
    seen: set[str] = set()
    for base in (text, _slice_braces(text)):
        if not base:
            continue
        for candidate in (base, _repair(base), _repair_global_curly(base)):
            if not candidate or candidate in seen:
                continue
            seen.add(candidate)
            try:
                val = json.loads(candidate)
            except Exception:
                continue
            if isinstance(val, dict):
                return val
            if isinstance(val, list):
                return {"items": val}
    return None


# --------------------------------------------------------------------------- #
# 标签格式（回复这一路用）：<respond>…</respond>
# --------------------------------------------------------------------------- #
_TAG_FENCE = re.compile(r"^\s*```[A-Za-z0-9_-]*\s*\n?(.*?)\n?```\s*$", re.S)
_TAG_FIELDS = ("action", "wait_seconds", "heard", "want", "guard",
               "open_loop", "topic")


def strip_any_fence(raw: str) -> str:
    """剥掉 ``` 或 ```xml 围栏（标签输出也可能被中转站包一层）。"""
    text = (raw or "").strip()
    m = _TAG_FENCE.match(text)
    return m.group(1).strip() if m else text


def _tag(text: str, name: str) -> tuple[str, bool]:
    """取一个字段，返回 (值, 是否用了兜底)。

    兜底 = 缺闭合标签：截到下一个标签开头为止。模型偶尔会漏 </heard>，
    这样至少能把已经写出来的那句留下，不会被后面的字段吞掉。
    """
    m = re.search(rf"<{name}>(.*?)</{name}\s*>", text, re.S | re.I)
    if m:
        return m.group(1).strip(), False
    m = re.search(rf"<{name}>(.*?)(?=<[A-Za-z_][\w-]*\b|$)", text, re.S | re.I)
    if m:
        return m.group(1).strip(), True
    return "", False


def _msg(attrs: str, body: str) -> dict:
    g = re.search(r'gap\s*=\s*["\']?([A-Za-z]+)', attrs or "")
    return {"text": body.strip(),
            "gap_hint": (g.group(1).lower() if g else "short")}


def parse_tagged(raw: str) -> tuple[dict | None, dict]:
    """解析 <respond> 标签格式，返回 (数据, 元信息)。

    元信息：
      saw_open  看到了 <respond>
      complete  看到了 </respond>
      fallback  用了"截到下一个标签"兜底的字段（含 msg）
    """
    text = strip_any_fence(raw)
    meta: dict[str, Any] = {
        "format": "tags",
        "saw_open": bool(re.search(r"<respond\b", text, re.I)),
        "complete": bool(re.search(r"</respond\s*>", text, re.I)),
        "fallback": [],
    }
    if not text or not meta["saw_open"]:
        return None, meta

    out: dict[str, Any] = {}
    for name in _TAG_FIELDS:
        val, fb = _tag(text, name)
        if val:
            out[name] = val
        if fb:
            meta["fallback"].append(name)

    msgs: list[dict] = []
    # 第十五轮（外部审查 A9）：逐个 <msg> 开头按文档顺序处理——闭合的取闭合
    # 正文，漏闭合的截到下一个顶层标签。原来"只有全部漏闭合才兜底"会静默
    # 丢掉"首条闭合、末条漏闭合"的最后一句台词。
    opens = list(re.finditer(r"<msg\b([^>]*)>", text, re.I))
    for i, m in enumerate(opens):
        start = m.end()
        next_open = opens[i + 1].start() if i + 1 < len(opens) else len(text)
        seg = text[start:next_open]
        cm = re.search(r"</msg\s*>", seg, re.I)
        if cm:
            body = seg[:cm.start()].strip()
        else:
            nm = re.search(r"<[A-Za-z_][\w-]*\b", seg)
            body = (seg[:nm.start()] if nm else seg).strip()
            if "msg" not in meta["fallback"]:
                meta["fallback"].append("msg")
        if body:
            msgs.append(_msg(m.group(1), body))
    if msgs:
        out["messages"] = msgs

    feel_text, _ = _tag(text, "feel")
    if feel_text:
        inner: dict[str, str] = {}
        for k in ("label", "valence", "intensity", "cause"):
            v, _ = _tag(feel_text, k)
            if v:
                inner[k] = v
        out["feel"] = inner or {"label": feel_text}

    return (out or None), meta


def _slice_braces(text: str) -> str:
    start = text.find("{")
    end = text.rfind("}")
    if start >= 0 and end > start:
        return text[start : end + 1]
    return ""


def _repair_punct_outside_strings(text: str) -> str:
    """把**字符串外面**的中文标点换成半角。

    以前是全局 str.replace("，", ",")：JSON 里"他说：好"会被改成"他说:好"，
    她的话被静默改写 —— 而且只在 json.loads 失败时才发生，极难查。
    """
    out: list[str] = []
    in_str = False
    esc = False
    for ch in text:
        if esc:
            out.append(ch)
            esc = False
            continue
        if ch == "\\":
            out.append(ch)
            esc = True
            continue
        if ch == '"':
            in_str = not in_str
            out.append(ch)
            continue
        if not in_str:
            if ch == "，":
                ch = ","
            elif ch == "：":
                ch = ":"
        out.append(ch)
    return "".join(out)


def _strip_trailing_commas(text: str) -> str:
    """去掉对象/数组里最后一个逗号，**只动字符串外面的**。

    以前是 re.sub(r",\\s*([}\\]])", ...) 全局替换 —— JSON 里他写的
    "你看这个,}"会被静默改成"你看这个}"，少一个逗号。只在解析失败、
    走进修复分支时才发生，恰恰是最难查的那种改写。
    """
    out: list[str] = []
    in_str = False
    esc = False
    i, n = 0, len(text)
    while i < n:
        ch = text[i]
        if esc:
            out.append(ch)
            esc = False
            i += 1
            continue
        if ch == "\\":
            out.append(ch)
            esc = True
            i += 1
            continue
        if ch == '"':
            in_str = not in_str
            out.append(ch)
            i += 1
            continue
        if not in_str and ch == ",":
            j = i + 1
            while j < n and text[j] in " \t\r\n":
                j += 1
            if j < n and text[j] in "}]":
                i += 1          # 丢掉这个尾逗号
                continue
        out.append(ch)
        i += 1
    return "".join(out)


def _repair_outside_strings(text: str) -> str:
    """只在**字符串外面**动手：弯引号→直引号、中文逗号/冒号→半角、
    千分位 ' 去掉。字符串里面一个字一个标点都不碰。

    第十四轮（外部审查 B5）：原来 _repair 第一步是全局 replace 弯引号，
    字符串**内部**的弯引号（他写的话 "他说“好”"）也被拉直——既改写她的话，
    又把内嵌弯引号变成非法定界符，反而让原本能救的 JSON 救不回来。
    改成状态机：只认直引号 " 当定界符，字符串外的弯引号才换（换完它自己
    成为定界符，切换内外）；字符串内的弯引号/中文标点/千分位原样保留。
    """
    out: list[str] = []
    in_str = False
    esc = False
    prev = ""
    for ch in text:
        if esc:
            out.append(ch)
            esc = False
            prev = ch
            continue
        if ch == "\\":
            out.append(ch)
            esc = True
            prev = ch
            continue
        if ch == '"':
            in_str = not in_str
            out.append(ch)
            prev = ch
            continue
        if not in_str:
            if ch in "\u201c\u201d":
                out.append('"')
                in_str = not in_str
                prev = '"'
                continue
            if ch == "，":
                ch = ","
            elif ch == "：":
                ch = ":"
            elif ch == "'" and prev.isdigit():
                prev = ch
                continue        # 千分位（5'10）：字符串外才丢
        out.append(ch)
        prev = ch
    return "".join(out)


def _repair(text: str) -> str:
    """尽力把一段坏 JSON 修成能解析的，**不改写字符串内容**。

    第十四轮（外部审查 B5）：弯引号/中文标点/千分位都只在字符串外处理
    （_repair_outside_strings），再清尾逗号。纯弯引号当定界符的 JSON
    （{“k”:“v”}）由 _repair_global_curly 作末位兜底（parse_json_loose 最后候选）。
    """
    out = _repair_outside_strings(text)
    out = _strip_trailing_commas(out)                 # 尾逗号（不碰字符串内部）
    return out


def _repair_global_curly(text: str) -> str:
    """末位兜底：整体拉直弯引号。只用于纯弯引号当定界符、内容保留版
    救不回来的 JSON。会改写字符串内弯引号，故仅在最后候选尝试。"""
    out = text.replace("\u201c", '"').replace("\u201d", '"')
    if _looks_chinese_punct(out):
        out = _repair_punct_outside_strings(out)
    out = _strip_trailing_commas(out)
    out = re.sub(r"(?<=\d)'", "", out)                # 千分位
    return out


def _looks_chinese_punct(s: str) -> bool:
    return any(ch in s for ch in "，：")


# --------------------------------------------------------------------------- #
# 文本切分（技术性，不改写内容）
# --------------------------------------------------------------------------- #
# "像指令不像事实" 的判定 —— planner 和 reflect 两个入口共用一份。
# 分开写就会出现"这边拦了、那边没拦"，而他只要走没拦的那条就能改她的记忆。
# --------------------------------------------------------------------------- #
_INSTRUCTION_STARTS = (
    "记住", "你要", "你以后", "从现在起", "以后你", "不要再", "别再",
    "你必须", "你不许", "从现在开始", "请记住", "以后都", "永远",
)


def looks_like_instruction(text: str) -> bool:
    t = str(text or "").strip()
    if not t:
        return False
    # 以祈使句开头、且不长（像一条指令）才拦；
    # 长句里出现"记住"多半是在叙述（"我记得他说过……"）。
    return len(t) <= 40 and t.startswith(_INSTRUCTION_STARTS)


# "他没说 / 没发生 / 不能当结论" 不是关于他的事实，是悬着的问题。
# 旧版把它们按普通事实存，置信度还会随着重复出现越抬越高（max 合并），
# 最后她一张嘴就是"未确认""不能据此"——像在写笔录，不像在记得一个人。
_ABSENCE_MARKERS = (
    "未确认", "没有确认", "不能据此", "无法确认", "不确定", "未知",
    "没有后续", "没有约定", "不等于", "不能直接视为", "没有发生",
    "未发生", "没有证据", "含义不明", "说不准",
)


def looks_like_absence(text: str) -> bool:
    t = str(text or "")
    return any(m in t for m in _ABSENCE_MARKERS)


# 引擎自己的故障（断线、超时、报错）不是"她生活里发生过的事"。
# 整理记忆时如果把这些当事实写进去，她会开始跟人聊 API 和重连。
# 提示词里拒收的是"操作事故、系统/队列/重复发送"，这里要认得出同样的东西——
# 以前词表里没有"队列/系统故障/重复发送"，那几类事故照样能进事实库。
# 注意别把情绪词放进来："崩溃""重发"这种会误伤"他说他快崩溃了"
# 这类关于他的真事实（weight.py 还把"崩溃"当情绪信号）。
# 第十三轮降防线（2026-11-22 用户拍板）：去掉 接口/服务器/数据库/进程/
# 部署/配置/缓存/模型调用——这些是"他的工作/技术事实"的正常用词
# （"他负责服务器运维""他改了数据库配置"），不是引擎事故。只留事故词。
_OPERATIONAL_MARKERS = (
    "报错", "重启", "断线", "超时", "连接失败", "网络错误",
    "队列", "系统故障", "重复发送",
)
# 英文标记必须整词匹配：子串匹配会把 rapid / capital / therapist 当成
# "api"、said / email / waiting 当成 "ai"，他真实的事实会被误杀。
_ASCII_OPERATIONAL = re.compile(
    r"\b(?:api|token|prompt|pipeline|engine|llm)\b", re.I)

# 这些是"设定/法律/助手"口吻，不是一个人记得另一个人的方式。
# 别放高频词：以前有"不得/依据/边界/汇报"，"他不得已加班""他给老板
# 汇报"全被当设定口吻丢了。宁可少拦一个注入词，也不能把正常事实扔掉
# ——注入还有指令过滤和画像三道防线兜着。
# 第十三轮降防线（2026-11-22 用户拍板）：去掉 人工智能/助手 和整词 \bai\b
# ——"他做 AI 工作""他是人工智能方向的""他给助手派活"是关于他的真事实。
# 保留设定口吻核心词（设定/提示词/角色扮演/好感度/用户画像/状态字段名）。
# 注入防线仍在：指令过滤 + 各入口统一记忆网关，不靠这几个宽词。
# （第二十三轮：引文接地已撤——引号=普通文字，全文统一过网关，无特殊免检通道。）
_META_MARKERS = (
    "语言模型", "角色扮演", "提示词",
    "好感度", "affinity", "trust:", "curiosity", "familiarity",
    "用户画像",
)
# “设定”不能裸子串匹配：日程里的“在设定闹钟”“设定明天的闹钟”是正常生活，
# 不是设定口吻。只拦“设定：/角色设定/剧情设定”这类真正的元叙述。
# 第二十二轮（P2 后续）：这样日记载体也不会因为日程里的“设定闹钟”被整篇拒收。
_META_PATTERN = re.compile(r"设定\s*[:：]|角色设定|剧情设定|人物设定")


def looks_like_meta(text: str) -> bool:
    t = str(text or "").lower()
    return any(m in t for m in _META_MARKERS) or bool(_META_PATTERN.search(t))


def looks_like_operational(text: str) -> bool:
    t = str(text or "").lower()
    return any(m in t for m in _OPERATIONAL_MARKERS) or bool(
        _ASCII_OPERATIONAL.search(t))


def memory_text_ok(s: str, *, skip_meta: bool = False) -> bool:
    """一条文本能不能进长期记忆（画像/日记/摘要/事实/关系说明共用）。

    指令、操作事故、设定口吻都不行。放在 util 里是因为 reflect 和 memory
    都要用：reflect 已经 import memory，memory 再反向 import reflect 会成环。
    以前只有 facts 有过滤，diary/summary/印象是漏网的——模型抽一次风，
    一段怪话就永久进每轮提示词。

    skip_meta=True 供日程/小事这类“生活叙述”使用（第二十二轮 P2）：
    _META_MARKERS 用子串匹配“设定”，会把“在设定闹钟”“设定明天的闹钟”
    当成设定口吻整块拒收。日程活动不是记忆事实，仍要挡指令/事故，
    但不需要挡 meta。事实/画像/日记等长期记忆仍走默认的完整过滤。
    """
    s = str(s or "")
    return (bool(s) and not looks_like_instruction(s)
            and not looks_like_operational(s)
            and (skip_meta or not looks_like_meta(s)))


_LOOP_STOP = set("他她我你的了是在也就都不没还那这个一有说想要会吧呢啊吗嘛把给和跟对从到")
_LOOP_PUNCT = re.compile(r"[\s，。！？!?、,.…~～\"'“”‘’（）()]")


def loop_similar(a: str, b: str) -> bool:
    """两件"没合上的事"是不是同一件。

    整句相似度对中文近义改写几乎无效：实测七组同义句里，SequenceMatcher
    只有 0.24~0.56，过不了 0.6。这里改成 max(整句相似度, 实字集合 Jaccard)，
    阈值 0.33 —— 七组里能合上六组，而不相干的样例最高只有 0.31。
    """
    a = _LOOP_PUNCT.sub("", str(a or ""))
    b = _LOOP_PUNCT.sub("", str(b or ""))
    if not a or not b:
        return False
    if a == b:
        return True
    if (a in b or b in a) and min(len(a), len(b)) >= 4:
        return True
    if SequenceMatcher(None, a, b).ratio() >= 0.6:
        return True
    ca = {c for c in a if c not in _LOOP_STOP}
    cb = {c for c in b if c not in _LOOP_STOP}
    return len(ca & cb) / max(1, len(ca | cb)) >= 0.33


# 风格笔记只记"她怎么打字"，不记"她此刻不想说话"。
# 后者是状态，写进长期笔记会让她一直端着"我很冷淡"的人设。
_TRANSIENT_STYLE_MARKERS = (
    "现在不想", "这轮", "这一轮", "刚才", "今天不想", "先上课", "先睡",
    "不想说", "不想聊", "没心情", "在忙", "正在忙", "心情不好", "懒得",
    "不想理", "回避", "冷淡", "疏离", "保持距离",
)


def looks_like_transient_style(text: str) -> bool:
    t = str(text or "")
    return any(m in t for m in _TRANSIENT_STYLE_MARKERS)


def looks_like_speech_habit(text: str) -> bool:
    """只有谈"怎么说话/怎么打字"的句子才配当长期风格笔记。"""
    t = str(text or "")
    if looks_like_transient_style(t) or looks_like_meta(t) or looks_like_operational(t):
        return False
    markers = ("说", "打字", "回", "句", "词", "语气", "标点", "表情",
               "口头禅", "称呼", "问", "答", "聊", "发言", "字")
    return any(m in t for m in markers)


def split_telegram(text: str, limit: int = 3900) -> list[str]:
    """超过 Telegram 长度上限时按换行/句末切分，保留原文措辞。"""
    text = text or ""
    if len(text) <= limit:
        return [text] if text.strip() else []
    chunks: list[str] = []
    rest = text
    while len(rest) > limit:
        window = rest[:limit]
        cut = max(
            window.rfind("\n\n"),
            window.rfind("\n"),
            window.rfind("。"),
            window.rfind("！"),
            window.rfind("？"),
            window.rfind(". "),
        )
        if cut < limit * 0.5:
            # 差一：下面取的是 rest[:cut+1]，这里要是写成 limit，
            # 切出来就是 3901 字，正好超出 Telegram 的 4096 一截。
            cut = limit - 1
        chunks.append(rest[: cut + 1].rstrip())
        rest = rest[cut + 1 :].lstrip()
    if rest.strip():
        chunks.append(rest)
    return [c for c in chunks if c.strip()]


def squash(text: str, limit: int) -> str:
    t = re.sub(r"\s+", " ", (text or "").strip())
    return t if len(t) <= limit else t[: limit - 1] + "…"


def squash_logged(store: Any, text: str, limit: int, field: str) -> str:
    """写入侧截断必须留痕（写入边界可审计）。

    事实/画像值/悬案/风格笔记等短字段沿用 squash（与日记"整篇拒收"口径
    不同，属设计取舍），但真截了要记 mem_field_truncated（字段/原长/存长），
    不再静默。是否改成整条拒收作为未来演进选项记录在 DESIGN.md。
    """
    raw = " ".join(str(text or "").split())
    t = squash(text, limit)
    if len(raw) > limit:
        try:
            store.log("mem_field_truncated",
                      {"field": field, "orig": len(raw), "kept": len(t)})
        except Exception:
            pass
    return t


def oneline(text: str) -> str:
    """折叠空白成单行，但**不截断**（第二十一轮 P1-1/初心：不丢中段红线）。

    消息进提示词用这个而不是 squash——squash 砍前 N 字会丢中段和结尾，
    她回一条只读了开头的消息。oneline 整条保真，超长由 A3 隔离兜底（诚实失败，
    不静默砍中段）。预算靠"整条让位"（丢最旧整条）而不是砍单条中段来控。
    """
    return re.sub(r"\s+", " ", (text or "").strip())


def bullets(items: Iterable[str], empty: str = "") -> str:
    lines = [f"- {i}" for i in items if str(i).strip()]
    return "\n".join(lines) if lines else empty


def safe_float(v: Any, default: float = 0.0) -> float:
    try:
        f = float(v)
        return default if math.isnan(f) or math.isinf(f) else f
    except Exception:
        return default


def safe_int(v: Any, default: int = 0) -> int:
    try:
        return int(float(v))
    except Exception:
        return default
