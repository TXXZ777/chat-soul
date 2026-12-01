"""持久化层：一切状态都落 sqlite，进程重启后能接着过"她的生活"。

表设计对应：人格、自我风格笔记、对话、日程、当天小事件、
用户画像、关系指标、事实、片段记忆、待发队列、内部决策日志。
"""

from __future__ import annotations

import difflib
import json
import logging
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from . import util
from . import weight as weight_mod

log = logging.getLogger("engine.store")

# 原话分级清理常量集中（C16：原来散在函数体里，调遗忘节奏要翻代码）。
# 第十三轮：加"超 2 个月"档优化存储；五个常量都进了 config（PRUNE_*），
# 这里是默认值，journal.ensure_daily 按配置传入。
PRUNE_RECENT_DAYS = 14.0   # 第一档窗口（天）：期内用较松阈值
PRUNE_LOW_RECENT = 0.30    # 期内：模型称过且低于此分才删（46轮：0.35→0.30，留更多）
PRUNE_LOW_OLD = 0.40       # 超第一档：低于此分才删（46轮：0.5→0.40）
PRUNE_OLD2_DAYS = 60.0     # 第二档窗口（天）：超过用更严阈值（存储优化）
PRUNE_LOW_OLD2 = 0.45      # 超第二档：低于此分才删（46轮：0.55→0.45；三档必须递增）

REL_KEYS = ("亲近", "信任", "舒服", "好奇", "熟悉")
_REL_ALIASES = {
    "affinity": "亲近", "trust": "信任", "comfort": "舒服",
    "curiosity": "好奇", "familiarity": "熟悉",
}
_REL_DEFAULTS = {"亲近": 0.20, "信任": 0.20, "舒服": 0.35,
                 "好奇": 0.50, "熟悉": 0.15}
_REL_DEFAULT_NOTES = {
    "亲近": "会说一些日常的事；要麻烦他之前，会先掂量一下。",
    "信任": "他说的话你大多会信，但还没到什么都告诉他的程度。",
    "舒服": "聊天不用太费劲，偶尔冷场也不至于慌。",
    "好奇": "你想知道他是个什么样的人，会问，但不会追着问。",
    "熟悉": "你知道他大概的作息和说话方式，细节还对不上。",
}


def normalize_relationship(metrics: dict | None) -> dict:
    """把旧英文键、缺键、越界值收成统一的五维读数。

    关系是模型写的参考读数，不是权限表；这里只保证格式稳定，
    不替模型判断"该不该更亲近"。
    """
    m = dict(metrics or {})
    for old, new in _REL_ALIASES.items():
        if old in m and new not in m:
            m[new] = m.pop(old)
        else:
            m.pop(old, None)
    # 紧张/别扭已经挪到 affect，不再混进关系读数。
    m.pop("tension", None)
    out: dict = {}
    for key in REL_KEYS:
        out[key] = round(util.clamp(
            util.safe_float(m.get(key), _REL_DEFAULTS[key])), 3)
    notes = m.get("说明")
    merged_notes = dict(_REL_DEFAULT_NOTES)
    if isinstance(notes, dict):
        for src, v in notes.items():
            key = _REL_ALIASES.get(src, src)
            if key in REL_KEYS and str(v).strip():
                merged_notes[key] = str(v).strip()
    out["说明"] = merged_notes
    cases = m.get("判例")
    out_cases: list = []
    if isinstance(cases, list):
        for c in cases[-15:]:
            if not isinstance(c, dict):
                if isinstance(c, str):
                    out_cases.append(c)
                continue
            item = dict(c)
            changes = item.get("changes")
            if isinstance(changes, dict):
                fixed: dict = {}
                for src, v in changes.items():
                    key = _REL_ALIASES.get(src, src)
                    if key in REL_KEYS:
                        fixed[key] = v
                item["changes"] = fixed
            out_cases.append(item)
    out["判例"] = out_cases
    return out

SCHEMA = """
PRAGMA journal_mode=WAL;
-- 两个进程同时开（或者后台反思和前台的写入撞一起）时，别让它立刻抛
-- "database is locked"，等 5 秒再说。
PRAGMA busy_timeout=5000;

CREATE TABLE IF NOT EXISTS kv (
    k TEXT PRIMARY KEY,
    v TEXT NOT NULL,
    updated REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS persona (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    created REAL NOT NULL,
    version INTEGER NOT NULL DEFAULT 1,
    card TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS style_note (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    created REAL NOT NULL,
    note TEXT NOT NULL,
    origin TEXT
);

CREATE TABLE IF NOT EXISTS message (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    role TEXT NOT NULL,              -- user | her | event | note
    text TEXT NOT NULL,
    meta TEXT,
    weight REAL NOT NULL DEFAULT 0.35,   -- 记忆权重：压缩时按它排序
    weight_src TEXT NOT NULL DEFAULT 'local'  -- local=本地正则先顶着，ai=她后来自己掂量过
);
CREATE INDEX IF NOT EXISTS idx_message_ts ON message(ts);

CREATE TABLE IF NOT EXISTS schedule (
    day TEXT PRIMARY KEY,
    created REAL NOT NULL,
    plan TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS life_event (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    day TEXT NOT NULL,
    kind TEXT NOT NULL,
    text TEXT NOT NULL,
    used INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS user_model (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    model TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS relationship (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    metrics TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS fact (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    topic TEXT NOT NULL,
    content TEXT NOT NULL,
    confidence REAL NOT NULL DEFAULT 0.6,
    kind TEXT NOT NULL DEFAULT 'fact',      -- fact | open_question
    hits INTEGER NOT NULL DEFAULT 1,
    last_seen REAL,
    salience REAL NOT NULL DEFAULT 0.5,
    source TEXT
);

CREATE TABLE IF NOT EXISTS episode (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    from_id INTEGER NOT NULL,
    to_id INTEGER NOT NULL,
    summary TEXT NOT NULL
);

-- 记忆金字塔（2026-11-20）：日记(daily) → 周记(weekly) → 35记(arc)。
-- 每一级都是模型写的第一人称叙述；被压掉的低级记录 archived=1 退出回忆
-- 但行还在（归档不删，压坏了能重压）。span 用 day_key（4 点换日）。
CREATE TABLE IF NOT EXISTS journal (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    level TEXT NOT NULL,              -- daily | weekly | arc
    span_start TEXT NOT NULL,
    span_end TEXT NOT NULL,
    created REAL NOT NULL,
    content TEXT NOT NULL,
    archived INTEGER NOT NULL DEFAULT 0,
    source_ids TEXT,                  -- JSON：并进来的低级 journal id（留痕可查）
    max_msg_id INTEGER NOT NULL DEFAULT 0  -- 写日记时的最大消息 id（迟到消息保护）
);
CREATE INDEX IF NOT EXISTS idx_journal_level ON journal(level, archived, id);

-- 她活过的日子（有消息/日程/小事的 day_key）：待写清单和回忆边界用它，
-- 免得每轮全表扫 message（第九轮性能修复）。
CREATE TABLE IF NOT EXISTS day_index (
    day TEXT PRIMARY KEY
);

CREATE TABLE IF NOT EXISTS outbox (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    due REAL NOT NULL,
    kind TEXT NOT NULL,              -- bubble | turn | proactive
    payload TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',  -- pending | sent | dropped
    created REAL NOT NULL,
    tries INTEGER NOT NULL DEFAULT 0,
    turn_id TEXT NOT NULL DEFAULT ''  -- 回合提列（审查架构项）：不再逐条 json.loads
);
CREATE INDEX IF NOT EXISTS idx_outbox_due ON outbox(status, due);

CREATE TABLE IF NOT EXISTS turn_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    kind TEXT NOT NULL,
    note TEXT NOT NULL
);

"""


def _dumps(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"))


def _loads(raw: str | None, default: Any = None) -> Any:
    if not raw:
        return default
    try:
        return json.loads(raw)
    except Exception:
        return default


def _one_line(model: dict, limit: int = 220) -> str:
    """把画像压成一行"以前的样子"。

    画像由模型自由组织，经常会写成全嵌套的 {"他": [...], "在意什么": {...}}。
    以前遇到 dict/list 整条跳过，结果这一行经常是空的——
    "她会记得自己变过"这个设计就等于没接上。现在降一层取叶子。
    """
    parts: list[str] = []
    for k, v in (model or {}).items():
        if isinstance(v, dict):
            inner = "，".join(f"{kk}：{vv}" for kk, vv in list(v.items())[:2]
                             if not isinstance(vv, (dict, list)))
            s = f"{k}：{inner}" if inner else ""
        elif isinstance(v, list):
            inner = "、".join(str(x) for x in v[:3] if not isinstance(x, (dict, list)))
            s = f"{k}：{inner}" if inner else ""
        else:
            s = f"{k}：{v}"
        if not s:
            continue
        if len(s) > 60:
            s = s[:57] + "…"
        parts.append(s)
    return "；".join(parts)[:limit]


def _similar(a: str, b: str) -> float:
    """两句话有多像（0~1）。记忆去重用，纯本地计算。"""
    a = " ".join((a or "").split())
    b = " ".join((b or "").split())
    if not a or not b:
        return 0.0
    if a == b:
        return 1.0
    if a in b or b in a:
        return min(len(a), len(b)) / max(len(a), len(b)) + 0.15
    return difflib.SequenceMatcher(None, a, b).ratio()


def _overlap(a: str, b: str) -> float:
    """字符二元组 Jaccard：中文短句按词切不开，按相邻两字比更稳。"""
    a = "".join((a or "").split())
    b = "".join((b or "").split())
    if not a or not b:
        return 0.0
    ga = {a[i:i + 2] for i in range(max(1, len(a) - 1))}
    gb = {b[i:i + 2] for i in range(max(1, len(b) - 1))}
    if not ga or not gb:
        return 0.0
    return len(ga & gb) / max(1, len(ga | gb))


_NEG_MARKS = ("不", "没", "无", "别", "未", "非", "莫", "勿")
# 第三十五轮（新眼睛【8】）：含否定字但不是否定的复合词，先剔掉再判——
# 不然"非常喜欢猫"vs"喜欢猫"被当反义不合并（重复建档撞 cap），
# 文本回退的 retire/resolve 也永远匹配不上。保守方向：少误判、不多删。
_NEG_FALSE_COMPOUNDS = ("非常", "未来", "无论", "别人", "非但", "无比",
                        "无疑", "无妨", "别致", "莫非")

# 悬空词尾：截断产物（"他说我"）几乎都停在代词/虚词上，真事实（"他怕黑"）不会。
_FRAGMENT_TAILS = set("我的了说就也都在吗呢吧被把和跟对从到给他她它你")


def _query_window(query: str, limit: int = 2000) -> str:
    """相关性打分用的 query 取样：头部也保留，别只留尾部。

    只取 `query[-N:]` 会让长消息开头的相关事实永远召不回（如“他爸住院”
    在开头、后面 900 字闲聊）。取头 30% + 尾 70%，兼顾长消息首尾；
    这不是渲染截断，用户原话在提示词里仍完整。
    """
    q = str(query or "")
    if len(q) <= limit:
        return q
    head = max(1, int(limit * 0.3))
    tail = max(1, limit - head - 1)
    return q[:head] + " " + q[-tail:]


def _neg_flip(a: str, b: str) -> bool:
    """一方带否定、另一方不带：意思可能正好相反，不能当同一条处理。

    "他在上海"和"他不在上海"只差一个字，词面相似度 ~0.9，
    但归档/删问号时把它们当同一条就是错杀。宁可不认，不可错删。
    """
    sa, sb = str(a or ""), str(b or "")
    for w in _NEG_FALSE_COMPOUNDS:
        sa = sa.replace(w, "")
        sb = sb.replace(w, "")
    na = any(m in sa for m in _NEG_MARKS)
    nb = any(m in sb for m in _NEG_MARKS)
    return na != nb


def _entry_id(x) -> int:
    """条目是不是纯编号（"[3]"、"3"、3 都算）。是就返回 id，否则 0。"""
    s = str(x).strip().strip("[]【】").strip()
    if s.isdigit():
        return int(s)
    return 0


class JournalRollConflict(Exception):
    """收拢时原件已被别的进程归档：整事务回滚，调用方按"已收拢"处理。"""


class Store:
    """单连接同步封装。所有调用都发生在同一事件循环线程里，量级很小。"""

    def __init__(self, path: str, *, readonly: bool = False):
        self.path = path
        # 持久库 vs 内存库：mock 假模型不许往持久库写画像（不污染真实记忆），
        # 内存库照写（sim/离线测试要能验到画像写入这条路）。
        self.persistent = path != ":memory:"
        self.tzi = None
        self.rollover = 4.0
        self._day_index_ok = False
        self._has_day_index = False
        self.readonly = bool(readonly) and path != ":memory:"
        # unit_of_work 的嵌套深度。>0 时各写方法只写不提交，
        # 由最外层事务统一 commit/rollback（见 _commit/unit_of_work）。
        self._tx_depth = 0
        self._logs_since_trim = 0
        if self.readonly:
            # 真只读（preview 这类"只看一眼"的命令）：不建目录、不建表、
            # 不迁移。mode=ro 打开，任何写入都会被 SQLite 直接拒绝——
            # "dry 不改库"不再是口头承诺。
            uri = Path(path).resolve().as_uri() + "?mode=ro"
            self.db = sqlite3.connect(uri, uri=True, check_same_thread=False)
            self.db.row_factory = sqlite3.Row
            self.caps = {"style_note": 120, "life_event": 500, "turn_log": 20000,
                     "fact": 150}
            # 旧库（journal 功能之前）没有 journal 表，只读路径又不建表：
            # 探一下，查询侧缺表时退回"没有金字塔"，不许 preview 崩在
            # "no such table"上（第八轮）。
            self._has_journal = bool(self.db.execute(
                "SELECT name FROM sqlite_master WHERE type='table' "
                "AND name='journal'").fetchone())
            self._has_day_index = bool(self.db.execute(
                "SELECT name FROM sqlite_master WHERE type='table' "
                "AND name='day_index'").fetchone())
            return
        if path != ":memory:":
            parent = Path(path).parent
            try:
                parent.mkdir(parents=True, exist_ok=True)
            except Exception as exc:
                raise RuntimeError(
                    f"数据库目录建不出来：{parent}\n  {type(exc).__name__}: {exc}\n"
                    f"  这个文件夹不允许程序写入，换一个位置（.env 里的 DB_PATH）。"
                ) from exc
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(SCHEMA)
        self._commit()
        self._migrate()
        # B8：role+weight 索引必须在迁移之后建——旧库迁移会重建 message
        # （drop column），放在 SCHEMA 里会撞 "no such column: weight"。
        try:
            self.db.execute(
                "CREATE INDEX IF NOT EXISTS idx_message_role_weight "
                "ON message(role, weight, id)")
            self._commit()
        except Exception:
            log.warning("message role+weight 索引没建上（不影响正确性，只慢一点）")
        # outbox turn_id 索引同样必须在迁移后建（旧库 outbox 先无 turn_id 列）。
        try:
            self.db.execute(
                "CREATE INDEX IF NOT EXISTS idx_outbox_turn "
                "ON outbox(turn_id, status)")
            self._commit()
        except Exception:
            log.warning("outbox turn_id 索引没建上（不影响正确性，只慢一点）")
        # 同一天的在役日记只许一篇（审查 2-3）：互斥/写前复查之外的
        # 最后一道防线。老库万一已有重复行，索引建不上只告警不炸启动。
        try:
            self.db.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS idx_journal_daily_uniq "
                "ON journal(level, span_start) "
                "WHERE level='daily' AND archived=0")
            self._commit()
        except Exception:
            log.warning("journal 日记唯一索引没建上（库里可能有重复日记行）")
        # 各表的保留上限（.env 可覆盖，见 config 的 *_CAP）。
        # 不治理会一路涨到几十万行；但也不能裁太狠 ——
        # "她记得很久以前的事"是这个项目的核心。
        self.caps = {"style_note": 120, "life_event": 500, "turn_log": 20000,
                     "fact": 150}
        self._has_journal = True    # 正常路径 SCHEMA 已建表
        self._has_day_index = True

    # ---------------- 活过的日子索引 ---------------- #
    def set_timezone(self, tzi, rollover_hour: float = 4.0) -> None:
        """记下时区并启用 day_index（她活过的日子）。

        只读库不建索引；没设时区（测试里直接构造 Store）时
        journal_active_days 退回全表扫描——语义不变，只是慢一点。
        """
        self.tzi = tzi
        self.rollover = float(rollover_hour)
        if self.readonly:
            self._day_index_ok = self._has_day_index
            return
        if not self._has_day_index or self.tzi is None:
            return
        try:
            # 第十四轮（外部审查 B1）：标记改"签名"。原来 day_index_built=1
            # 是一次性永久标记——改 TZ/DAY_ROLLOVER_HOUR 后旧索引按旧日界、
            # 新消息按新日界，索引成两套日界的混合体，日记归属/回忆边界静默
            # 错乱。签名不匹配就清空重建（_build_day_index 本就是全量回填）。
            sig = f"{self.tzi}|{self.rollover}"
            if self.kv_get("day_index_sig") != sig:
                self.db.execute("DELETE FROM day_index")
                self._build_day_index()
                self.kv_set("day_index_sig", sig)
            self._day_index_ok = True
        except Exception:
            self._day_index_ok = False

    def _build_day_index(self) -> None:
        """一次性回填老库：日程/小事/消息覆盖到的日子。"""
        days: set[str] = set()
        for r in self.db.execute("SELECT day FROM schedule"):
            days.add(str(r["day"]))
        for r in self.db.execute("SELECT day FROM life_event"):
            days.add(str(r["day"]))
        for r in self.db.execute("SELECT ts FROM message"):
            days.add(util.day_key(float(r["ts"]), self.tzi, self.rollover))
        days.discard("")
        self.db.executemany("INSERT OR IGNORE INTO day_index(day) VALUES(?)",
                            [(d,) for d in days])
        self._commit()

    def _index_ts(self, ts: float) -> None:
        if self._day_index_ok and self.tzi is not None:
            try:
                self.db.execute(
                    "INSERT OR IGNORE INTO day_index(day) VALUES(?)",
                    (util.day_key(float(ts), self.tzi, self.rollover),))
            except Exception:
                pass

    def _index_day(self, day: str) -> None:
        if self._day_index_ok and day:
            try:
                self.db.execute(
                    "INSERT OR IGNORE INTO day_index(day) VALUES(?)", (str(day),))
            except Exception:
                pass

    # ---------------- 事务 ---------------- #
    def _commit(self) -> None:
        """统一提交出口：事务里只写不提交，事务外照常立即提交。

        以前每个写方法自己 commit()，上层没法把"写日记 + 写画像 + 推游标"
        组成一个业务事务——中间任何一步失败，要么丢段要么重复。
        """
        if self._tx_depth <= 0:
            self.db.commit()

    @contextmanager
    def unit_of_work(self):
        """业务事务：里面的所有写入要么全部落库，要么全部回滚。

        LLM / 网络调用必须放在事务外面（事务里等网络会把写锁占几十秒）。
        嵌套使用时只有最外层真正 commit/rollback。
        """
        if self._tx_depth > 0:
            # 嵌套：外层已经开着事务，这里只管写，提交/回滚归外层。
            self._tx_depth += 1
            try:
                yield
            finally:
                self._tx_depth -= 1
            return
        if not self.db.in_transaction:
            # IMMEDIATE：立刻拿写锁，别等写到一半才发现锁冲突。
            self.db.execute("BEGIN IMMEDIATE")
        self._tx_depth = 1
        try:
            yield
        except BaseException:
            self._tx_depth = 0
            try:
                self.db.rollback()
            except Exception:
                pass
            raise
        else:
            self._tx_depth = 0
            try:
                self._commit()
            except BaseException:
                try:
                    self.db.rollback()
                except Exception:
                    pass
                raise

    def _migrate(self) -> None:
        """老库补列。只加不删，跑多少次都安全。"""
        cols = {r["name"] for r in self.db.execute("PRAGMA table_info(message)")}
        if "weight" not in cols:
            self.db.execute(
                "ALTER TABLE message ADD COLUMN weight REAL NOT NULL DEFAULT 0.35")
        if "weight_src" not in cols:
            self.db.execute(
                "ALTER TABLE message ADD COLUMN weight_src TEXT NOT NULL DEFAULT 'local'")

        # journal 补列：写日记时的最大消息 id（迟到/补漏消息保护，第九轮）
        try:
            jcols = {r["name"] for r in self.db.execute("PRAGMA table_info(journal)")}
            if "max_msg_id" not in jcols:
                self.db.execute(
                    "ALTER TABLE journal ADD COLUMN max_msg_id INTEGER NOT NULL DEFAULT 0")
        except Exception:
            pass

        # outbox 回合提列（审查架构项）：老库补列并从 payload 回填，
        # 之后 _turn_rows 走索引，不再逐条 json.loads 扫 7 天终态行。
        ocols = {r["name"] for r in self.db.execute("PRAGMA table_info(outbox)")}
        if "turn_id" not in ocols:
            self.db.execute(
                "ALTER TABLE outbox ADD COLUMN turn_id TEXT NOT NULL DEFAULT ''")
            for r in self.db.execute("SELECT id, payload FROM outbox").fetchall():
                try:
                    tid = str((json.loads(r["payload"] or "{}")).get("turn_id") or "")
                except Exception:
                    tid = ""
                if tid:
                    self.db.execute(
                        "UPDATE outbox SET turn_id=? WHERE id=?", (tid, r["id"]))

        # 事实从"一句话+置信度"升级成"有种类、有出现次数、有显著性"。
        # 旧行保留，只补默认值；然后把"未确认/没有发生"这类悬案降级，
        # 不再让它们以高置信度占着 prompt 的热席位。
        fcols = {r["name"] for r in self.db.execute("PRAGMA table_info(fact)")}
        for name, ddl in (
            ("kind", "TEXT NOT NULL DEFAULT 'fact'"),
            ("hits", "INTEGER NOT NULL DEFAULT 1"),
            ("last_seen", "REAL"),
            ("salience", "REAL NOT NULL DEFAULT 0.5"),
            ("source", "TEXT"),
        ):
            if name not in fcols:
                self.db.execute(f"ALTER TABLE fact ADD COLUMN {name} {ddl}")
        self.db.execute("UPDATE fact SET last_seen=ts WHERE last_seen IS NULL")
        # salience 是新列，有 NOT NULL DEFAULT 0.5；旧行的 source 一定是 NULL。
        # 用它们原本的 confidence 当显著性，而不是一刀切 0.5。
        self.db.execute(
            "UPDATE fact SET salience=confidence WHERE source IS NULL")
        self.db.execute("UPDATE fact SET kind='fact' WHERE kind IS NULL OR kind=''")

        # 旧的 self_note（一次性念头）被当成长期风格笔记存了下来。
        # 不删行，只标记成 transient，读取时排除；新的"自我观察"走 self_style。
        self.db.execute(
            "UPDATE style_note SET origin='transient' WHERE origin='self'")

        rows = self.db.execute(
            "SELECT id, content, confidence, salience FROM fact WHERE kind='fact'"
        ).fetchall()
        for r in rows:
            if util.looks_like_absence(r["content"]):
                self.db.execute(
                    "UPDATE fact SET kind='open_question', confidence=MIN(?, 0.4), "
                    "salience=MIN(?, 0.2) WHERE id=?",
                    (float(r["confidence"] or 0.4), float(r["salience"] or 0.5), r["id"]),
                )
        # 标记成旧数据：下次打开时不会再拿 confidence 覆盖已经降过级的 salience。
        self.db.execute("UPDATE fact SET source='legacy' WHERE source IS NULL")
        self._commit()

        # 片段记忆分两种来路：consolidate 的日记（diary）和 compact 的摘要
        # （summary）。老行不知道来路，标 legacy；读取时按区间去重，
        # 同一段经历不管哪来的都只进提示词一份。
        ecols = {r["name"] for r in self.db.execute("PRAGMA table_info(episode)")}
        if "source" not in ecols:
            self.db.execute("ALTER TABLE episode ADD COLUMN source TEXT")
            self.db.execute("UPDATE episode SET source='legacy' WHERE source IS NULL")
            self._commit()

    def set_weight(self, msg_id: int, weight: float, src: str = "ai") -> None:
        """她后来重新掂量了某句话的分量。"""
        self.db.execute(
            "UPDATE message SET weight=?, weight_src=? WHERE id=?",
            (max(0.0, min(1.0, float(weight))), src, int(msg_id)),
        )
        self._commit()

    def pending_weight_msgs(self, limit: int = 20, after_id: int = 0) -> list[dict]:
        """还没被她自己掂量过的消息（本地分先顶着）。FIFO：after_id 之后最老的先称。"""
        rows = self.db.execute(
            "SELECT * FROM message WHERE weight_src!='ai' AND id>? "
            "ORDER BY id ASC LIMIT ?",
            (int(after_id), limit),
        ).fetchall()
        return [dict(r) for r in rows]

    def close(self) -> None:
        try:
            # 收尾必须真提交，不受事务深度影响（进程都要退了）。
            self.db.commit()
            self.db.close()
        except Exception:
            pass

    # ---------------- kv / 运行时状态 ---------------- #
    def kv_get(self, key: str, default: Any = None) -> Any:
        row = self.db.execute("SELECT v FROM kv WHERE k=?", (key,)).fetchone()
        return _loads(row["v"], default) if row else default

    def kv_set(self, key: str, value: Any) -> None:
        self.db.execute(
            "INSERT INTO kv(k, v, updated) VALUES(?,?,?) "
            "ON CONFLICT(k) DO UPDATE SET v=excluded.v, updated=excluded.updated",
            (key, _dumps(value), time.time()),
        )
        self._commit()

    def state(self) -> dict:
        st = self.kv_get("state", {}) or {}
        # 第十七轮补遗（C11）：旧库/手改可能让 state 非 dict，兜底空 dict 防 AttributeError。
        return st if isinstance(st, dict) else {}

    def patch_state(self, patch: dict) -> dict:
        """合并运行时状态。值为 None 表示把这个键删掉（用于清掉一次性标记）。"""
        st = self.state()
        for k, v in (patch or {}).items():
            if v is None:
                st.pop(k, None)
            else:
                st[k] = v
        self.kv_set("state", st)
        return st

    # ---------------- 人格 ---------------- #
    def persona(self) -> dict | None:
        row = self.db.execute("SELECT card FROM persona WHERE id=1").fetchone()
        return _loads(row["card"]) if row else None

    def save_persona(self, card: dict, version: int = 1) -> None:
        self.db.execute(
            "INSERT INTO persona(id, created, version, card) VALUES(1,?,?,?) "
            "ON CONFLICT(id) DO UPDATE SET card=excluded.card, version=excluded.version",
            (time.time(), version, _dumps(card)),
        )
        self._commit()

    # ---------------- 自我风格笔记 ---------------- #
    def add_style_note(self, note: str, origin: str = "reflect",
                       supersedes: int | None = None) -> None:
        note = " ".join((note or "").split())
        if not note:
            return
        # 长期笔记只收"她怎么打字/怎么说话"；"现在不想聊"是状态，不是风格。
        if not util.looks_like_speech_habit(note):
            return
        # gateway：风格笔记同样在存储边界拦指令/操作/设定口吻。
        if not util.memory_text_ok(note):
            self.log("style_note_rejected",
                     {"why": "指令/操作/设定口吻(gateway)", "text": note[:80]})
            return
        # 模型指名了这条替代哪条旧观察：软删旧条（标 superseded，退出读取）
        # 写新条。同一条规矩的改写不许攒多份——真实库里"逼一下就收、不追
        # 第二遍"被记了五个改写，等于给自己立了五遍规矩，行为被配方化。
        # 词面判重（下面 0.62）原理上抓不住改写（中文近义改写相似度只有
        # 0.24~0.56），只能靠写入时"新旧对照"这个结构动作。
        # 软删不是硬删：指错编号时旧条还在库里（origin='superseded'），
        # 把 origin 改回去就能恢复；日志也记全文，不截 60 字。
        if supersedes:
            # 用 _entry_id 认编号：模型可能照其他字段的习惯写 "[3]"，
            # int("[3]") 会抛异常被吞成 0，替换就静默失效了。
            sid = _entry_id(supersedes)
            row = self.db.execute(
                "SELECT id, note FROM style_note WHERE id=?", (sid,)).fetchone()
            if row:
                self.db.execute(
                    "UPDATE style_note SET origin='superseded' WHERE id=?", (sid,))
                self.db.execute(
                    "INSERT INTO style_note(created, note, origin) VALUES(?,?,?)",
                    (time.time(), note, origin or "consolidate"),
                )
                self._trim_style_notes()
                self._commit()
                self.log("style_note_superseded",
                         {"old_id": sid, "old": str(row["note"]),
                          "new": note[:300]})
                return
        # 意思差不多的就不重复记了——人会自我观察，但不会把同一句写十遍。
        # 但"重复出现"本身就是一次印证，要把时间续上；否则 60 天后她
        # 会把自己一直在遵守的观察也淡出掉。
        for old in self.style_notes(14):
            if _similar(old, note) >= 0.62:
                self.db.execute(
                    "UPDATE style_note SET created=? WHERE note=?", (time.time(), old))
                self._commit()
                return
        self.db.execute(
            "INSERT INTO style_note(created, note, origin) VALUES(?,?,?)",
            (time.time(), note, origin),
        )
        self._trim_style_notes()
        self._commit()

    def _trim_style_notes(self) -> None:
        """只留最近 caps["style_note"] 条：读的时候只取 12 条，老行纯占地方。

        软删（superseded）之后 supersedes 路径是净 +1 行，裁剪两条插入
        路径都得跑——只在普通插入跑的话，一直走替换的表会无限涨。
        """
        self.db.execute(
            "DELETE FROM style_note WHERE id NOT IN "
            "(SELECT id FROM style_note ORDER BY id DESC LIMIT ?)",
            (int(self.caps["style_note"]),),
        )

    def style_notes(self, limit: int = 14, max_age_days: float = 60) -> list[str]:
        """她对自己的观察。

        太久没被新行为印证的，就淡出——否则 12 条满了以后，
        她的腔调会永远停在某一版，"慢慢变化"这件事就停了。
        """
        # transient 是旧版误存的"这一轮的想法"，superseded 是被新观察替代的
        # 旧条（软删留档），都不进提示词。
        rows = self.db.execute(
            "SELECT note, created FROM style_note "
            "WHERE COALESCE(origin,'') NOT IN ('transient','superseded') "
            "ORDER BY id DESC LIMIT ?", (limit * 3,)
        ).fetchall()
        cutoff = time.time() - max_age_days * 86400
        notes = [r["note"] for r in rows if util.looks_like_speech_habit(r["note"])]
        fresh = [r["note"] for r in rows
                 if float(r["created"] or 0) >= cutoff
                 and util.looks_like_speech_habit(r["note"])]
        if len(fresh) < 3:                      # 全是旧的就别清空，留最近三条兜底
            fresh = notes[:3]
        # rows 是"新→旧"；反成"旧→新"之后只取尾部最近 limit 条。
        # 旧实现是 reverse 完取头部，等于永远读最老的那几条，新观察进不来。
        return list(reversed(fresh))[-limit:]

    def style_note_rows(self, limit: int = 12) -> list[tuple[int, str]]:
        """带库里编号的风格笔记，旧→新。

        给 consolidate 的"新旧对照"用：模型写新观察时要能指名
        它替代哪条旧的（supersedes），编号必须是真编号，不能是行号。
        """
        rows = self.db.execute(
            "SELECT id, note FROM style_note "
            "WHERE COALESCE(origin,'') NOT IN ('transient','superseded') "
            "ORDER BY id DESC LIMIT ?", (max(1, limit) * 2,)
        ).fetchall()
        out = [(int(r["id"]), str(r["note"])) for r in rows
               if util.looks_like_speech_habit(r["note"])]
        out.reverse()
        return out[-max(1, limit):]

    # ---------------- 对话 ---------------- #
    def add_message(self, role: str, text: str, meta: dict | None = None,
                    weight: float | None = None, ts: float | None = None) -> int:
        """ts 是他真正发这条消息的时间。

        断线补漏进来的消息比现在早好几个小时，如果一律用 time.time()，
        她会把凌晨三点那句当成刚发的——"你昨天半夜没睡"这种感觉就没了，
        而且以后的高亮/片段日期全错。
        """
        if weight is None:
            weight = self._weigh(text)
        ts_val = float(ts) if ts else time.time()
        cur = self.db.execute(
            "INSERT INTO message(ts, role, text, meta, weight) VALUES(?,?,?,?,?)",
            (ts_val, role, text, _dumps(meta) if meta else None, float(weight)),
        )
        self._index_ts(ts_val)
        self._commit()
        return int(cur.lastrowid or 0)

    @staticmethod
    def _weigh(text: str) -> float:
        """算记忆权重。算不出来也要有个数，不能因为打分失败丢消息。"""
        try:
            return weight_mod.score(text)
        except Exception:
            return 0.35

    def recent_messages(self, limit: int | None = 48,
                        since_ts: float | None = None) -> list[dict]:
        """最近的原话（旧→新）。limit=None = 不限条数（单日全读）。

        since_ts：记忆金字塔的原话边界——只取"还没写日记的这一天"的，
        写了日记的那天原话退出回忆（由日记接管），库里原文一字不动。
        """
        if since_ts is None:
            if limit is None:
                rows = self.db.execute(
                    "SELECT * FROM message ORDER BY id DESC").fetchall()
            else:
                rows = self.db.execute(
                    "SELECT * FROM message ORDER BY id DESC LIMIT ?", (limit,)
                ).fetchall()
        else:
            if limit is None:
                rows = self.db.execute(
                    "SELECT * FROM message WHERE ts >= ? ORDER BY id DESC",
                    (float(since_ts),)).fetchall()
            else:
                rows = self.db.execute(
                    "SELECT * FROM message WHERE ts >= ? ORDER BY id DESC LIMIT ?",
                    (float(since_ts), limit)).fetchall()
        return [dict(r) for r in reversed(rows)]

    def recent_late_catchup(self, limit: int = 5,
                            exclude_texts: Any = None) -> list[dict]:
        """断线补漏进来的旧消息（已打 late_catchup 标）。

        这些消息的 ts 可能落在已经写过日记的旧日子，recent_messages 的
        recall_boundary_ts 会把它们排除；这里单独取出来给 memory.assemble
        渲染成“断线期间的旧消息”。只做展示，不触发回复。
        第二十二轮补遗（F3）：只展示“补回后 24 小时内”的（按 catchup_at，不是原始 ts，
        否则断线几天的旧消息一补回就超窗、永远不显示）；过期淡出，不永久污染上下文。
        第三十六轮（外部复查）：exclude_texts（本轮 burst）必须在**取窗口之前**
        就排除——补漏选中的 5 条 id 最大，先取 5 条再过滤会被它们占满又清空，
        更早的 older 永远进不来。候选窗口按 len(exclude_texts)+limit 加宽。
        """
        ex = {str(t) for t in (exclude_texts or ())}
        rows = self.db.execute(
            "SELECT * FROM message WHERE role='user' "
            "AND meta LIKE '%\"late_catchup\":true%' "
            "ORDER BY id DESC LIMIT ?",
            (max(1, int(limit) * 4 + len(ex)),)
        ).fetchall()
        now = time.time()
        out: list[dict] = []
        for r in reversed(rows):
            d = dict(r)
            try:
                meta = json.loads(d.get("meta") or "{}")
            except Exception:
                meta = {}
            if ex and str(d.get("text") or "") in ex:
                continue
            ca = float(meta.get("catchup_at") or 0)
            if ca and now - ca <= 86400:
                out.append(d)
        return out[-max(1, int(limit)):]

    def messages_between(self, from_id: int, to_id: int,
                         limit: int | None = None) -> list[dict]:
        """(from_id, to_id] 区间的原话，旧→新。

        limit 给分批整理用：长期停机后积压可能有几万条，
        一次全读进内存再截断，既费内存又会把没看过的中段跳过去。
        """
        if limit is not None:
            rows = self.db.execute(
                "SELECT * FROM message WHERE id>? AND id<=? ORDER BY id LIMIT ?",
                (from_id, to_id, int(limit)),
            ).fetchall()
        else:
            rows = self.db.execute(
                "SELECT * FROM message WHERE id>? AND id<=? ORDER BY id",
                (from_id, to_id),
            ).fetchall()
        return [dict(r) for r in rows]

    def prompt_highlights(self, limit: int = 3, min_weight: float = 0.75,
                          exclude: set[int] | None = None) -> list[dict]:
        """他亲口说过的、分量很重的话。

        不给它们固定位置，就会被 60 条原话窗口冲走——"我爸住院了"这种，
        如果没赶上压缩那一轮，原话就只剩片段里的转述了。

        注意：这里只取"他说的"，且渲染时带日期、独立成块。
        不能直接插进最近对话里——那会造成时间错觉（三天前的话看着像刚说的）。

        排除条件下推到 SQL：以前先 LIMIT limit*3（默认 9 条）再在 Python
        里排除 recent——那 9 条全在 recent 里时，更老的高亮永远没有候选
        资格，"我爸住院了"这种重话就这么被挤没了。
        """
        excl = {int(x) for x in (exclude or set())}
        marks = ",".join("?" for _ in excl)
        sql = ("SELECT * FROM message WHERE role='user' AND weight>=? "
               + (f"AND id NOT IN ({marks}) " if excl else "")
               + "ORDER BY id DESC LIMIT ?")
        params = [min_weight, *sorted(excl), max(1, limit)]
        rows = self.db.execute(sql, params).fetchall()
        return [dict(r) for r in rows]

    def last_message_id(self) -> int:
        row = self.db.execute("SELECT COALESCE(MAX(id),0) AS m FROM message").fetchone()
        return int(row["m"])

    def next_message_ts(self, after_id: int) -> float | None:
        """id > after_id 的下一条消息时间；没有返回 None。

        第四十六轮：整理最后一块时，appraisal 可能写在这块最后一条消息之后；
        用它把窗口关在“下一条消息之前”，而不是关在 end_ts 上。
        """
        row = self.db.execute(
            "SELECT ts FROM message WHERE id>? ORDER BY id LIMIT 1",
            (int(after_id),)).fetchone()
        return float(row["ts"]) if row else None

    def message_count(self) -> int:
        # 第十六轮补遗（外部审查 B19）：真实条数（COUNT），不是 MAX(id)——
        # prune/compact 删行后 MAX(id) 会虚高，status/reset 用它误导用户。
        row = self.db.execute("SELECT COUNT(*) AS c FROM message").fetchone()
        return int(row["c"])

    def last_role_ts(self, role: str) -> float:
        row = self.db.execute(
            "SELECT ts FROM message WHERE role=? ORDER BY id DESC LIMIT 1", (role,)
        ).fetchone()
        return float(row["ts"]) if row else 0.0

    def last_message(self) -> dict | None:
        row = self.db.execute("SELECT * FROM message ORDER BY id DESC LIMIT 1").fetchone()
        return dict(row) if row else None

    def last_is_holding(self) -> bool:
        """最后一条是不是她的垫场话（holding）。第十七轮补遗（A1 闭环）：
        垫场不算回答——最后一条是垫场时，他的问题仍算"没被接"，恢复路径要认它。"""
        last = self.last_message()
        if not last or str(last.get("role")) != "her":
            return False
        try:
            meta = json.loads(last.get("meta") or "{}")
        except Exception:
            meta = {}
        return bool(meta.get("holding"))

    def user_message_after(self, msg_id: int,
                           since_ts: float | None = None) -> bool:
        """这条消息之后他有没有"再"说话（B1：id+ts 双条件）。

        不能只看最后一条是谁：他发完新消息、新回合已经回完之后，
        最后一条会变成"她"，但旧回合答的仍是他上一句，照样是过期的。
        也不能只看 id：断线补漏的消息带旧 ts、新 id，若只按 id 判，
        补漏会把一条针对最新上下文的有效回合整轮作废。故要求
        id 更大 **且** ts 不早于 base 消息的 ts（补漏的旧话不算"再说话"）。
        """
        mid = int(msg_id)
        if since_ts is None:
            base = self.db.execute(
                "SELECT ts FROM message WHERE id=?", (mid,)).fetchone()
            since_ts = float(base["ts"]) if base else None
        if since_ts is None:
            row = self.db.execute(
                "SELECT 1 FROM message WHERE id>? AND role='user' LIMIT 1",
                (mid,)).fetchone()
        else:
            row = self.db.execute(
                "SELECT 1 FROM message WHERE id>? AND role='user' AND ts>=? "
                "LIMIT 1", (mid, float(since_ts))).fetchone()
        return bool(row)

    def recent_her_texts(self, limit: int = 12, since: float | None = None) -> list[str]:
        """最近她说过的原话（新→旧），给跨回合判重用。"""
        if since is None:
            since = time.time() - 1800
        rows = self.db.execute(
            "SELECT text FROM message WHERE role='her' AND ts>=? "
            "ORDER BY id DESC LIMIT ?", (float(since), max(1, limit))
        ).fetchall()
        return [str(r["text"] or "") for r in rows]

    def count_role_since(self, role: str, since: float) -> int:
        row = self.db.execute(
            "SELECT COUNT(*) AS c FROM message WHERE role=? AND ts>=?", (role, since)
        ).fetchone()
        return int(row["c"])

    # ---------------- 日程 ---------------- #
    def schedule(self, day: str) -> dict | None:
        row = self.db.execute("SELECT plan FROM schedule WHERE day=?", (day,)).fetchone()
        return _loads(row["plan"]) if row else None

    def save_schedule(self, day: str, plan: dict) -> None:
        self.db.execute(
            "INSERT INTO schedule(day, created, plan) VALUES(?,?,?) "
            "ON CONFLICT(day) DO UPDATE SET plan=excluded.plan",
            (day, time.time(), _dumps(plan)),
        )
        # 机械保留：一年多的日程够回看了，更早的没有检索入口（B4）。
        self.db.execute(
            "DELETE FROM schedule WHERE created < ?",
            (time.time() - 400 * 86400,),
        )
        self._index_day(day)
        self._commit()

    # ---------------- 当天小事件 ---------------- #
    def add_life_event(self, day: str, kind: str, text: str, ts: float | None = None) -> None:
        self.db.execute(
            "INSERT INTO life_event(ts, day, kind, text, used) VALUES(?,?,?,?,0)",
            (ts if ts is not None else time.time(), day, kind, text.strip()),
        )
        # 只留最近 200 条：读的时候只取几条"还没用过的"，剩下全是旧账。
        self.db.execute(
            "DELETE FROM life_event WHERE id NOT IN "
            "(SELECT id FROM life_event ORDER BY id DESC LIMIT ?)",
            (int(self.caps["life_event"]),),
        )
        self._index_day(day)
        self._commit()

    def mark_event_used(self, eid: int) -> None:
        self.db.execute("UPDATE life_event SET used=1 WHERE id=?", (eid,))
        self._commit()

    def events_today(self, day: str) -> list[dict]:
        rows = self.db.execute(
            "SELECT * FROM life_event WHERE day=? ORDER BY id", (day,)
        ).fetchall()
        return [dict(r) for r in rows]

    # ---------------- 用户画像 / 关系 ---------------- #
    def user_model(self) -> dict:
        row = self.db.execute(
            "SELECT model FROM user_model ORDER BY id DESC LIMIT 1"
        ).fetchone()
        return _loads(row["model"], {}) if row else {}

    def save_user_model(self, model: dict) -> None:
        # 第二十五轮（A1/P3-08）：入口自带网关。任一字符串叶子没过就整份拒收
        # （拒收不改写，不挑掉坏字段留下好字段——那是改写）。调用方 reflect 已
        # 逐值过滤，这里兜底防未来新调用方走旁路。
        # 第三十七轮（外部复查）：只审**新增/变更**的叶子——旧库若残留历史
        # 脏值，整份重查会让之后每次干净保存都被拒：画像冻结、_distill 却
        # 照常归档 35记、consolidate 照常推进游标 → 新认识静默丢失。
        # 存量（和上一版完全相同的值）原样保留不改写；新写入的必须干净。
        old = self.user_model() or {}
        _missing = object()

        def _old_at(path):
            cur = old
            for p in path:
                if isinstance(p, int):
                    if not isinstance(cur, list) or p >= len(cur):
                        return _missing
                    cur = cur[p]
                elif isinstance(cur, dict) and p in cur:
                    cur = cur[p]
                else:
                    return _missing
            return cur

        def _walk(node, path=()):
            if isinstance(node, dict):
                for k, v in node.items():
                    yield from _walk(v, path + (str(k),))
            elif isinstance(node, list):
                for v in node:
                    if isinstance(v, (dict, list)):
                        yield from _walk(v, path)
                    else:
                        yield ("list", path, v)
            else:
                yield ("leaf", path, node)

        for kind, path, val in _walk(model):
            if not isinstance(val, str) or not val.strip():
                continue
            # 列表按"同一位置的旧列表里是否已有该值"判断（下标会因挤掉/插入
            # 移位，按下标比会把老脏元素当新增重查，冻结复发）。
            # 第三十九轮：按**列表路径**比，不用全画像并集——同一句从 A 列表
            # 搬到 B 列表算新增，该过网关就得过。
            if kind == "leaf" and _old_at(path) == val:
                continue
            if kind == "list":
                _ol = _old_at(path)
                if isinstance(_ol, list) and val in _ol:
                    continue
            if not util.memory_text_ok(val):
                self.log("user_model_rejected",
                         {"why": "入口网关", "text": val[:80]})
                return
        # 覆盖之前，先把"她以前对他的印象"压成一行留档。
        # 人会记得自己以前怎么看一个人——"我以前觉得他挺冷的"。
        if old:
            self.kv_set("user_model_prev", _one_line(old))
        self.db.execute(
            "INSERT INTO user_model(ts, model) VALUES(?,?)",
            (time.time(), _dumps(model)),
        )
        # 只留最近 20 版：每次都插一行的话，聊三个月能攒出几千行，
        # 而代码永远只读最新一条 —— 老行纯占地方。
        self.db.execute(
            "DELETE FROM user_model WHERE id NOT IN "
            "(SELECT id FROM user_model ORDER BY id DESC LIMIT 20)"
        )
        self._commit()

    def prune_messages(self, from_id: int, to_id: int,
                       keep_weight: float = 0.35,
                       require_ai: bool = False) -> int:
        """压成片段之后，把这段里不值得留的原话删掉。

        高权重的留着（高亮、事实还要靠它们），低权重的已经进摘要了，
        留着只会让库一路涨。

        require_ai=True（C15，compact 用）：只删模型复称过的
        （weight_src='ai'）——和 prune_settled_messages 同一道门禁。
        本地正则分只是排队期的临时占位，没称过的低分句可能藏着
        具体事实，不能按本地分删。默认 False 保持旧调用方语义。
        """
        # 第十七轮补遗（C13）：与 prune_settled 同口径，保每角色最后一条，
        # 免得 compact 维护把某角色末条删了导致 last_message 角色翻转。
        keep_last = "AND id NOT IN (SELECT MAX(id) FROM message GROUP BY role)"
        if require_ai:
            cur = self.db.execute(
                "DELETE FROM message WHERE id > ? AND id <= ? "
                "AND COALESCE(weight, 0) < ? AND weight_src = 'ai' " + keep_last,
                (from_id, to_id, keep_weight),
            )
        else:
            cur = self.db.execute(
                "DELETE FROM message WHERE id > ? AND id <= ? "
                "AND COALESCE(weight, 0) < ? " + keep_last,
                (from_id, to_id, keep_weight),
            )
        self._commit()
        return cur.rowcount

    def user_model_prev(self) -> str:
        return str(self.kv_get("user_model_prev", "") or "")

    def relationship(self) -> dict:
        row = self.db.execute(
            "SELECT metrics FROM relationship ORDER BY id DESC LIMIT 1"
        ).fetchone()
        if not row:
            return {}
        return normalize_relationship(_loads(row["metrics"], {}))

    def save_relationship(self, metrics: dict) -> None:
        metrics = normalize_relationship(metrics)
        # 第三十五轮（新眼睛【7】）：六个长期记忆入口的最后一个也兜底网关。
        # 第三十六轮（外部复查）：只审**新增/变更**的条目——旧判例里若有历史
        # 脏句，整份重查会让以后每次保存都被拒、关系永久冻住。老条目原样保留
        # （不改写，记忆主权），新写进来的必须干净。
        prev: dict = {}
        row = self.db.execute(
            "SELECT metrics FROM relationship ORDER BY id DESC LIMIT 1"
        ).fetchone()
        if row:
            try:
                prev = normalize_relationship(_loads(row["metrics"], {}))
            except Exception:
                prev = {}
        prev_notes = prev.get("说明") or {}
        for k, v in (metrics.get("说明") or {}).items():
            if k in prev_notes and str(v) == str(prev_notes[k]):
                continue        # 没变：不重查（旧数据不自锁）
            if not util.memory_text_ok(str(v)):
                self.log("relationship_rejected",
                         {"why": "入口网关", "text": str(v)[:80]})
                return
        prev_cases = prev.get("判例") or []
        for c in (metrics.get("判例") or []):
            if c in prev_cases:
                continue        # 老判例：不重查
            texts = ([str(c)] if isinstance(c, str)
                     else [str(c.get(k) or "") for k in ("event", "why")]
                     if isinstance(c, dict) else [])
            for t in texts:
                if t and not util.memory_text_ok(t):
                    self.log("relationship_rejected",
                             {"why": "入口网关", "text": t[:80]})
                    return
        # 和上一行完全一样就别插了：这张表读只读最新一条，
        # 每轮无条件插一行纯属让它涨。
        if row and row["metrics"] == _dumps(metrics):
            return
        self.db.execute(
            "INSERT INTO relationship(ts, metrics) VALUES(?,?)",
            (time.time(), _dumps(metrics)),
        )
        # 机械保留：只留最近 100 版。读只读最新一条，旧版本只有考古价值；
        # 不设上限的话这张表跟着每轮变化永久涨（B4）。
        self.db.execute(
            "DELETE FROM relationship WHERE id NOT IN "
            "(SELECT id FROM relationship ORDER BY id DESC LIMIT 100)")
        self._commit()

    # ---------------- 事实 ---------------- #
    def add_fact(self, topic: str, content: str, confidence: float = 0.6, *,
                 kind: str = "fact", source: str = "reflect",
                 salience: float | None = None) -> None:
        content = " ".join((content or "").split())
        if not content:
            return
        # 残句不入库："他说我"这种半截话（模型 JSON 被截断的产物）没有
        # 信息量，还会在下面的合并里顶掉一条完整事实。但一刀切"<4 字"把
        # "他怕黑""他抽烟"这种真事实也扔了——按"悬空词尾"判半截话：
        # 截断产物几乎都停在代词/虚词上，真事实不会。
        if len(content) < 3 or (len(content) < 4 and content[-1] in _FRAGMENT_TAILS):
            self.log("fact_rejected", {"why": "太短像残句", "text": content})
            return
        # 引擎自己的故障不是关于他的记忆。
        if util.looks_like_operational(content):
            return
        # 记忆写入 gateway：指令/操作/设定口吻在存储边界统一拦截。
        # 以前靠各入口"记得调过滤"，历史上发生过"这边拦了那边没拦"；
        # 下沉到 add_fact 后，任何现在/将来的调用方都自动被护住。
        if not util.memory_text_ok(content):
            self.log("fact_rejected",
                     {"why": "指令/操作/设定口吻(gateway)", "text": content[:80]})
            return
        if kind not in {"fact", "event", "preference", "boundary", "person",
                        "open_question"}:
            kind = "fact"
        # "没确认/没发生/不能据此"是悬着的问题，不是关于他的事实。
        # 旧版把它按事实存，还会用 max() 把置信度越叠越高，最后 prompt
        # 里全是些"未确认"的笔录。这里统一降级，不删除。
        if util.looks_like_absence(content):
            kind = "open_question"
            confidence = min(confidence, 0.4)
            salience = min(0.2 if salience is None else salience, 0.4)
        confidence = util.clamp(util.safe_float(confidence, 0.6), 0.1, 0.95)
        salience = util.clamp(
            util.safe_float(salience, confidence), 0.05, 1.0)
        now = time.time()
        topic = (topic or "").strip() or "misc"

        # 和已有的某条差不多：并进旧行，而不是再插一条近义句。
        # 旧版每看到一次就 max(confidence, old)，一句"他可能没睡"重复三遍
        # 就变成 1.0 的铁事实。现在只做加权平均，并记 hits。
        # 候选扫全部活跃行（按最近活跃排序，上限 500）：以前只看最新 ID
        # 的 80 行，可合并并不提高 ID——活跃的老事实掉出窗口后，同一件事
        # 会被重新建档（C5）。事实表正常就一两百行，全扫得起。
        for old in self._active_facts(500):
            old_kind = str(old.get("kind") or "fact")
            # 事实和问号是两个物种，不能互相改写。以前只挡了一个方向
            # （新事实不并进旧问号），反方向漏着：整理时从别的话里抽出
            # "他是不是在上海上班"，和已有的"他在上海上班，做后端的"
            # 相似度够高就并进去——旧行的 content/kind 被整条替换，
            # 已经知道的事变成悬案，从 prompt_facts 里消失，她下次又问一遍。
            # 同类才合并；跨类各存一条（问号被回答时由
            # resolve_open_questions 收掉）。
            if old_kind == "retired":
                # 已被推翻归档的旧认识不吸收新句：新认识另立一条，
                # 不能借合并把它复活。
                continue
            if _neg_flip(old["content"], content):
                # "他在上海"和"他不在上海"只差一字、词面相似 ~0.9，
                # 但意思相反——不是同一条，合并会把旧句整条改写成反义句。
                continue
            if (old_kind == "open_question") != (kind == "open_question"):
                continue
            sim = _similar(old["content"], content)
            # 第十五轮（外部审查 A1）：悬案不适用"同话题 24h 降阈值合并"。
            # 所有 open_question 共用 topic="open_question"，若降阈值，24h 内
            # 两条无关悬案 sim≥0.5 就被原地覆写/静默丢弃。悬案只按严格 0.72 合并。
            same_topic_recent = (
                kind != "open_question"
                and str(old.get("topic") or "") == topic
                and abs(now - util.safe_float(old.get("ts"), now)) <= 86400
            )
            if sim >= 0.72 or (same_topic_recent and sim >= 0.5):
                # 第二十五轮（【1】）：只有"互相包含"才是真补充/细化，才许覆写内容。
                # 相似但不包含（猫→狗 / 上海→北京 / 住院→出院 / 香菜→葱花）是换实体
                # 的更正或新增，_neg_flip 认不出（它只认否定词）。引擎不猜哪句对——
                # 不合并、另立一条，交模型 superseded_facts / tensions 裁决（记忆主权）。
                _old_c = str(old.get("content") or "")
                if not (_old_c in content or content in _old_c):
                    continue
                old_conf = util.safe_float(old.get("confidence"), 0.5)
                if kind == "open_question":
                    new_conf = min(old_conf, confidence)
                else:
                    # 慢收敛：重复提及只是"又出现一次"，不是新的强证据。
                    # 每见一次只向新值走 25%——老公式 0.5/0.5 三五次就把
                    # 0.6 的事实顶到 0.9+，人人都进高置信席位，"固定席位"
                    # 的区分度归零（真实库 119 条里 90 条 ≥0.75 就是这么来的）。
                    new_conf = old_conf + (confidence - old_conf) * 0.25
                new_conf = util.clamp(new_conf, 0.1, 0.95)
                hits = int(old.get("hits") or 1) + 1
                new_sal = max(util.safe_float(old.get("salience"), new_conf),
                              salience)
                # 新句明显比旧句短时保留旧文：那是残句/片段，不能让它把一条
                # 完整事实顶成半截话（库里"他说我"就是这么来的）。
                # 计数、置信度照常更新——它确实又出现了一次。
                old_text = str(old.get("content") or "")
                # 走到这里必是互相包含（上面的门）：留更长的那条（superset），
                # 短残句不会顶掉完整事实，完整细化也不会被残句截短。
                # 换实体的更正/新增已在上面另立一条，不在此覆写。
                kept_text = (content
                             if len(content) >= len(old_text)
                             else old_text)
                self.db.execute(
                    "UPDATE fact SET ts=?, content=?, confidence=?, kind=?, "
                    "hits=?, last_seen=?, salience=?, source=? WHERE id=?",
                    (now, kept_text, new_conf, kind, hits, now,
                     util.clamp(new_sal, 0.05, 1.0), source, old["id"]),
                )
                self._commit()
                return

        self.db.execute(
            "INSERT INTO fact(ts, topic, content, confidence, kind, hits, "
            "last_seen, salience, source) VALUES(?,?,?,?,?,?,?,?,?)",
            (now, topic, content, confidence, kind, 1, now, salience, source),
        )
        # 上限：悬案、低显著性、低命中、太老的先走；常被印证的留久一点。
        # 第三十五轮（新眼睛【1】）：新插入行 hits=1 正好落淘汰组——表满且
        # 老事实都复称过 3 次时，刚插的那条会被同一条 SQL 当场删掉且无留痕。
        # 修：24h 保命期（last_seen 新的不淘汰）+ 淘汰必须留痕；没有候选
        # 就宁可不淘汰（表暂超 cap，下次再清），不静默丢新认识。
        row = self.db.execute("SELECT COUNT(*) AS c FROM fact").fetchone()
        extra = int(row["c"]) - int(self.caps.get("fact", 150))
        if extra > 0:
            victims = self.db.execute(
                "SELECT id, content, kind, hits, salience FROM fact "
                "WHERE last_seen < ? ORDER BY "
                " CASE WHEN kind IN ('open_question','retired') THEN 0 ELSE 1 END, "
                " CASE WHEN hits>=3 THEN 1 ELSE 0 END, "
                " salience ASC, last_seen ASC LIMIT ?",
                (now - 86400.0, extra)).fetchall()
            if victims:
                self.db.execute(
                    "DELETE FROM fact WHERE id IN (%s)"
                    % ",".join("?" * len(victims)),
                    [int(v["id"]) for v in victims])
                for v in victims:
                    self.log("fact_evicted",
                             {"id": int(v["id"]), "kind": str(v["kind"]),
                              "hits": int(v["hits"] or 0),
                              "salience": float(v["salience"] or 0),
                              "text": str(v["content"])[:80]})
            else:
                self.log("fact_cap_grace", {"extra": extra,
                                            "why": "全在24h保命期，宁超不丢新"})
        self._commit()

    def fact_by_id(self, fid: int) -> dict | None:
        """按编号取一条事实（含 last_seen，供矛盾分级算它多久以前说的）。"""
        try:
            row = self.db.execute(
                "SELECT id, ts, topic, content, kind, last_seen FROM fact WHERE id=?",
                (int(fid),)).fetchone()
        except Exception:
            return None
        return dict(row) if row else None

    def recent_facts(self, limit: int = 40) -> list[dict]:
        # 第二十二轮（#3）：按最近活跃（last_seen/ts）取，不按 id。B9 当时只改了
        # prompt_facts/_active_facts，reflect 的 known_facts 仍走这里——按 id 取
        # 会让"很早建档、最近又被重新确认"的老事实掉出整理窗口，模型看不到它、
        # superseded_facts 的 allowed_ids 也不含它，等他澄清时旧认识归档不掉，
        # 留下互相矛盾的两条。改按 last_seen 与 B9 同口径。
        rows = self.db.execute(
            "SELECT * FROM fact ORDER BY COALESCE(last_seen, ts) DESC, id DESC LIMIT ?",
            (limit,)
        ).fetchall()
        return [dict(r) for r in rows]

    def _active_facts(self, limit: int = 500) -> list[dict]:
        """去重候选：全部活跃事实，按最近活跃排序（C5）。

        不按 ID 取窗口：合并只更新旧行、不产生新 ID，按 ID 取"最新 N 条"
        会让常被提起的老事实慢慢掉出窗口，然后被当成新事实重新建档。
        """
        rows = self.db.execute(
            "SELECT * FROM fact WHERE kind NOT IN ('retired') "
            "ORDER BY COALESCE(last_seen, ts) DESC, id DESC LIMIT ?", (limit,)
        ).fetchall()
        return [dict(r) for r in rows]

    def prompt_facts(self, limit: int = 24, hot_min: float = 0.75,
                     hot_slots: int = 8) -> list[dict]:
        """进提示词的事实：最近的 + 几条"很重要但已经旧了"的。

        纯按时间取，她早期记住的重要事会被"今天吃了什么"挤出去，再也回不来。
        所以高置信度的事实走单独一条查询，占固定席位，不受新消息挤压。
        悬案不进这块（它们会单独渲染成"还没弄明白的事"）。
        """
        # 第二十二轮（B9）：合并只更新旧行、不产生新 id；按 id 取“最近”
        # 会让今天又被提起的老事实掉出窗口。改按 last_seen/ts 取。
        recent = self.db.execute(
            "SELECT * FROM fact WHERE kind NOT IN ('open_question','retired') "
            "ORDER BY COALESCE(last_seen, ts) DESC, id DESC LIMIT ?", (limit,)
        ).fetchall()
        hot = self.db.execute(
            "SELECT * FROM fact WHERE kind NOT IN ('open_question','retired') AND confidence >= ? "
            "ORDER BY salience DESC, last_seen DESC, id DESC LIMIT ?",
            (hot_min, hot_slots * 3),
        ).fetchall()
        seen = {r["id"] for r in recent}
        extra = [r for r in hot if r["id"] not in seen][:hot_slots]
        merged = sorted(list(recent) + extra, key=lambda r: r["id"])
        return [dict(r) for r in merged]

    def recall_facts(self, query: str, limit: int = 6) -> list[dict]:
        """按"和眼前这句话的相关度 + 显著性 + 新鲜度"取事实。

        为什么不再固定取最近 24 条：最近的 24 条里有一半是今天吃了什么，
        而"他爸在住院"这种旧事会被挤出去。她需要的是能想起来的那几条，
        不是一份按时间排的流水账。
        """
        rows = self.db.execute(
            "SELECT * FROM fact WHERE kind NOT IN ('open_question','retired') "
            "ORDER BY id DESC LIMIT 500"
        ).fetchall()
        if not rows:
            return []
        # 第二十二轮（P2-02 纠偏）：粗筛 top50 在"长 query + 高显著噪声"下会漏掉
        # 相关事实（相关短事实字面重叠极低，被高 salience 噪声挤出 top50，独立复查
        # 实证召回损失）。fact_cap=150 规模下全量精排足够快，改回**全量精排**保证
        # 召回不劣于暴力排序；query 取头 30% + 尾 70%（约 2000 字）界定最坏开销。
        # 只取尾部会让长消息开头的相关事实永远召不回；头尾都保留，兼顾两端。
        query = _query_window(query, 2000)
        now = time.time()
        scored: list[tuple[float, dict]] = []
        for r in rows:
            d = dict(r)
            content = d.get("content", "")
            sim = max(_similar(content, query), _overlap(content, query)) if query else 0.0
            last = util.safe_float(d.get("last_seen"), d.get("ts") or now)
            recency = 1.0 / (1.0 + max(0.0, now - last) / (7 * 86400))
            sal = util.safe_float(d.get("salience"), 0.5)
            scored.append((0.45 * sim + 0.33 * sal + 0.22 * recency, d))
        scored.sort(key=lambda x: (x[0], x[1].get("id", 0)), reverse=True)
        return [d for _, d in scored[:max(1, limit)]]

    def open_questions(self, limit: int = 2, query: str = "",
                       fresh_within: float = 1200.0) -> list[dict]:
        """她心里还没弄明白的事。

        以前是无条件取"最近更新的两条"：一个半小时前问过、话题早就走远了的
        问号会一直贴在提示词里，她就可能在聊别的时突然回头再问一遍
        （线上 23:30 那次"那你想让我叫你什么"就是这么来的）。

        现在只挑"跟眼前这句搭得上"或者"刚挂上没多久（20 分钟）"的；
        两个条件都不占就先不给她看 —— 问题还在库里，等话头真带到时再浮上来。
        """
        rows = self.db.execute(
            "SELECT * FROM fact WHERE kind='open_question' "
            # 扫全部活跃问号（上限 500 兜底），不再"先取最新 40 条再过滤"：
            # 挂得久但跟眼前这句搭得上的问号，以前掉出 40 条窗口就永远
            # 浮不上来（B4）。问号表本身很小，全扫没有性能问题。
            "ORDER BY last_seen DESC, id DESC LIMIT 500"
        ).fetchall()
        if not rows:
            return []
        query = _query_window(query, 2000)  # B14：宽松防御上限（问号表小，全扫得起）
        now = time.time()
        scored: list[tuple[float, dict]] = []
        for r in rows:
            d = dict(r)
            text = str(d.get("content") or "")
            last = util.safe_float(d.get("last_seen"),
                                   util.safe_float(d.get("ts"), 0.0))
            sim = 0.0
            if query:
                sim = max(_similar(text, query), _overlap(text, query))
            fresh = (now - last) <= float(fresh_within)
            if not fresh and sim < 0.18:
                continue
            recency = 1.0 / (1.0 + max(0.0, now - last) / 86400.0)
            score = 0.6 * sim + 0.3 * (1.0 if fresh else 0.0) + 0.1 * recency
            scored.append((score, d))
        scored.sort(key=lambda x: (x[0], int(x[1].get("id") or 0)), reverse=True)
        return [d for _, d in scored[:max(1, int(limit))]]

    def resolve_open_questions(self, entries, allowed_ids: set[int] | None = None) -> int:
        """这些问号已经有答案了：从库里去掉，别下次又翻出来问一遍。

        entries 里可以是编号（【你还没弄明白的事】里的 [n]，首选——
        词面匹配对中文近义改写只有 0.4~0.6，编号才是精确的），
        也可以是问句原文：按相似度 ≥0.55 对一下，且一方带否定词
        另一方不带时不认（"他是不是不回了"和"他是不是回了"只差一字，
        意思相反）。对不上就留着 —— 宁可多留一个，不要误删。

        allowed_ids：本次真正展示给模型的编号集合。模型串号/幻觉报一个
        没展示过的 id 时，不能让它把没见过的记忆归档——编号和词面回退
        都只在这个集合里认。None 表示不限（测试/人工维护用）。
        """
        ids: set[int] = set()
        wanted: list[str] = []
        for e in (entries or []):
            if not str(e).strip():
                continue
            eid = _entry_id(e)
            if eid:
                ids.add(eid)
            else:
                wanted.append(str(e).strip())
        rows = self.db.execute(
            "SELECT id, content FROM fact WHERE kind='open_question'"
        ).fetchall()
        gone = []
        for r in rows:
            rid = int(r["id"])
            if allowed_ids is not None and rid not in allowed_ids:
                continue
            content = str(r["content"] or "")
            if rid in ids:
                gone.append(rid)
                continue
            if any(_similar(content, t) >= 0.55 and not _neg_flip(content, t)
                   for t in wanted):
                gone.append(rid)
        if gone:
            # 软解决不硬删：标 retired 退出读取——与"被推翻的旧认识"共用
            # 同一归档态，四处过滤口径早已存在，不新增 kind 取值、不碰过滤面。
            # 模型报错编号时把 kind 改回 'open_question' 就能恢复。
            # 留痕记全文：串号误删的问句要能一句不差地找回来。
            texts = [str(r["content"] or "") for r in rows
                     if int(r["id"]) in set(gone)]
            self.db.execute(
                "UPDATE fact SET kind='retired' WHERE id IN (%s)"
                % ",".join("?" * len(gone)),
                gone,
            )
            self._commit()
            self.log("open_question_archived", {"ids": list(gone), "texts": texts})
        return len(gone)

    def retire_facts(self, entries, allowed_ids: set[int] | None = None) -> int:
        """这几条旧认识被后来的事推翻了：标成 retired，退出提示词和合并。

        entries 里可以是编号（facts 块里的 [n]，首选，精确）或旧句原文
        （词面 ≥0.55 匹配，且一方带否定词另一方不带时不认——
        "他在上海"和"他不在上海"只差一字意思相反，不能一起归档）。
        不删行，留给人工查证；但要清楚：fact 表满 150 时 retired 和悬案
        是最先被裁剪的——"留档"是尽力的不是永久的，她自己也从不看这些行
        （提示词所有通路都已排除 retired），留档只为出问题时能翻旧账。
        宁可少 retire 不误删：对不上就留着。

        allowed_ids：本次真正展示给模型的编号集合（同 resolve_open_questions）：
        编号和词面回退都只在展示过的条目里认，防串号归档没见过的记忆。
        """
        ids: set[int] = set()
        wanted: list[str] = []
        for e in (entries or []):
            if not str(e).strip():
                continue
            eid = _entry_id(e)
            if eid:
                ids.add(eid)
            else:
                wanted.append(str(e).strip())
        rows = self.db.execute(
            "SELECT id, content FROM fact "
            "WHERE kind NOT IN ('open_question','retired')"
        ).fetchall()
        gone = []
        for r in rows:
            rid = int(r["id"])
            if allowed_ids is not None and rid not in allowed_ids:
                continue
            content = str(r["content"] or "")
            if rid in ids:
                gone.append(rid)
                continue
            if any(_similar(content, t) >= 0.55 and not _neg_flip(content, t)
                   for t in wanted):
                gone.append(rid)
        if gone:
            self.db.execute(
                "UPDATE fact SET kind='retired' WHERE id IN (%s)"
                % ",".join("?" * len(gone)),
                gone,
            )
            self._commit()
        return len(gone)

    def recall_episodes(self, query: str, limit: int = 3) -> list[str]:
        """按相关度取片段记忆，而不是永远取最近 8 条。

        同一段经历只取一条：日记（diary）和摘要（summary）会覆盖同一段
        消息区间，两份记忆的细节常有出入（一个说"打岔接住"、一个说
        "删掉打了一半的"），两份都进提示词只会让她越记越乱。
        按分数从高到低贪心取，区间撞车的后来者跳过。
        """
        rows = self.db.execute(
            "SELECT id, from_id, to_id, summary FROM episode "
            # 扫描窗口放宽到 600：episode 是长期记忆，只扫最新 200 条时，
            # 更早的片段无论多相关都想不起来（B4）。表本身有幂等写入挡重复，
            # 增长可控；真要再大就上 FTS 索引，那是另一档工程。
            "ORDER BY id DESC LIMIT 600"
        ).fetchall()
        if not rows:
            return []
        query = _query_window(query, 2000)  # B14：宽松防御上限（本路径只用 overlap，便宜）
        items = [dict(r) for r in rows]
        for d in items:
            d["score"] = _overlap(d.get("summary", ""), query)
        # 分数相同取新的（id 大的在前）
        items.sort(key=lambda d: (d["score"], d.get("id", 0)), reverse=True)
        picked: list[dict] = []
        seen_text: set[str] = set()
        for d in items:
            text = str(d.get("summary") or "")
            if text in seen_text:
                continue
            if any(self._ranges_overlap(d, k) for k in picked):
                continue
            picked.append(d)
            seen_text.add(text)
            if len(picked) >= max(1, limit):
                break
        return [str(d.get("summary") or "") for d in picked]

    @staticmethod
    def _ranges_overlap(a: dict, b: dict) -> bool:
        """两条片段记忆覆盖的消息区间有没有重叠（端点相接不算）。"""
        try:
            return (int(a["to_id"]) > int(b["from_id"])
                    and int(b["to_id"]) > int(a["from_id"]))
        except (TypeError, ValueError, KeyError):
            return False

    def episode_covers(self, from_id: int, to_id: int) -> bool:
        """(from_id, to_id] 这段是不是已经被片段记忆收进去了（多条拼起来也算）。

        生产链路不调用（读取侧按区间去重，不靠覆盖判断）；保留给
        修复验证/自检当断言工具（C1 审查过：不是误删对象）。

        这是区间查询的**工具函数**，当前生产链路没有调用它挡写入——
        防重复的设计在读取侧：recall_episodes/recent_episodes 按区间去重，
        同一段经历（日记/摘要两份镜头）只进提示词一份。
        写入侧故意不挡：日记只记一个瞬间，整段压缩回忆只有 compact 产出，
        跳过摘要等于削掉半个片段层还照删原话（见 memory.compact 注释）。
        """
        lo, hi = int(from_id), int(to_id)
        if hi <= lo:
            return True
        rows = self.db.execute(
            "SELECT from_id, to_id FROM episode "
            "WHERE to_id>? AND from_id<? ORDER BY from_id",
            (lo, hi),
        ).fetchall()
        cursor = lo
        for r in rows:
            f, t = int(r["from_id"]), int(r["to_id"])
            if f > cursor:
                break
            cursor = max(cursor, t)
            if cursor >= hi:
                return True
        return cursor >= hi

    # ---------------- 片段记忆 ---------------- #
    def add_episode(self, from_id: int, to_id: int, summary: str,
                    source: str = "", *, idempotent: bool = False) -> None:
        """idempotent=True：同一区间同一来源已经收过就不再插（B4）。

        compact/consolidate 用这个挡"两个任务压同一段"的重复；默认 False
        保留给测试和特殊场景（同区间多份重叠记忆是检索去重的测试素材）。
        """
        if idempotent:
            row = self.db.execute(
                "SELECT id FROM episode WHERE from_id=? AND to_id=? "
                "AND COALESCE(source,'')=? LIMIT 1",
                (from_id, to_id, source or ""),
            ).fetchone()
            if row:
                return
        # 第二十五轮（A1/P3-08）：入口自带网关，不再只靠调用方自觉先过滤。
        # 整篇拒收不改写（记忆主权）；调用方已过滤的这里只是兜底防线。
        if not util.memory_text_ok(summary):
            self.log("episode_rejected", {"why": "入口网关", "text": summary[:80]})
            return
        self.db.execute(
            "INSERT INTO episode(ts, from_id, to_id, summary, source) "
            "VALUES(?,?,?,?,?)",
            (time.time(), from_id, to_id, summary.strip(), source or None),
        )
        self._commit()

    def last_summary_boundary(self) -> int:
        """只认 compact 产出的整段摘要（source='summary'）压到了哪里。

        压缩游标迁移不能看 diary：日记只记一个瞬间，拿它的末尾当边界，
        日记之前那整段原话就永远没有摘要、低权重原话也永远不清理。
        legacy 老行来源不明，宁可从 0 重压（读取侧有区间去重兜着）。
        """
        row = self.db.execute(
            "SELECT COALESCE(MAX(to_id),0) AS m FROM episode WHERE source='summary'"
        ).fetchone()
        return int(row["m"])

    def recent_episodes(self, limit: int = 8) -> list[str]:
        """最近的片段，旧→新。区间撞车的（同一件事的两份记忆）只留新的。

        退场/只读兼容：compact 停用后新库 episode=0，这表主要给旧库
        legacy 片段读；在线主记忆是日记金字塔（prompt_journals）。
        """
        rows = self.db.execute(
            "SELECT id, from_id, to_id, summary FROM episode "
            # 扫描窗口要比取的条数大得多：区间去重会把重叠的跳过，
            # limit*3 太窄时重叠一多就取不满，提示词里的片段记忆会变薄。
            "ORDER BY id DESC LIMIT ?", (max(30, limit * 8),)
        ).fetchall()
        picked: list[dict] = []
        for r in rows:
            d = dict(r)
            if any(self._ranges_overlap(d, k) for k in picked):
                continue
            picked.append(d)
            if len(picked) >= max(1, limit):
                break
        return [str(d.get("summary") or "") for d in reversed(picked)]

    # ---------------- 记忆金字塔：日记 / 周记 / 35记 ---------------- #
    def add_journal(self, level: str, span_start: str, span_end: str,
                    content: str, source_ids: Any = (),
                    max_msg_id: int = 0) -> int:
        """写一篇记忆（日记 daily / 周记 weekly / 35记 arc）。

        content 是模型写的第一人称叙述（重话以嵌引保留原话）；
        source_ids 是被并进来的低级篇目 id，留痕可查；max_msg_id 是写这篇
        日记时那天已有的最大消息 id——之后迟到/补漏进来的旧消息（id 更大）
        不会被 prune 删掉（第九轮）。
        """
        content = " ".join(str(content or "").split())
        if not content:
            return 0
        # 第二十五轮（A1/P3-08）：入口自带网关，整篇拒收不改写（记忆主权）。
        if not util.memory_text_ok(content):
            self.log("journal_rejected", {"why": "入口网关", "text": content[:80]})
            return 0
        if level not in ("daily", "weekly", "arc"):
            level = "daily"
        cur = self.db.execute(
            "INSERT INTO journal(level, span_start, span_end, created, content,"
            " archived, source_ids, max_msg_id) VALUES(?,?,?,?,?,0,?,?)",
            (level, span_start, span_end, time.time(), content,
             _dumps([int(i) for i in (source_ids or [])]), int(max_msg_id)),
        )
        self._commit()
        return int(cur.lastrowid or 0)

    def active_journals(self, level: str) -> list[dict]:
        """还没退出回忆的这一级，按时间从旧到新。"""
        rows = self.db.execute(
            "SELECT * FROM journal WHERE level=? AND archived=0 "
            "ORDER BY span_end, id", (level,)
        ).fetchall()
        return [dict(r) for r in rows]

    def archive_journals(self, ids: Any) -> None:
        """归档：退出回忆范围，但行还在——"忘了"不等于删了，压坏了能重压。"""
        ids = [int(i) for i in (ids or []) if i]
        if not ids:
            return
        marks = ",".join("?" for _ in ids)
        self.db.execute(
            f"UPDATE journal SET archived=1 WHERE id IN ({marks})", ids)
        self._commit()

    def prompt_journals(self, diaries: int | None = None,
                        weeklies: int | None = None,
                        arcs: int | None = None) -> dict:
        """进提示词的记忆：**全部在役篇目**（在役=可回忆，归档=忘，审查 1-3）。

        以前只取最近 2 篇日记/1 篇周记：3~8 天前的在役日记、更早的在役
        周记既不进提示词也不被检索——"存着但永远想不起来"的盲区。
        参数只留给测试/维护做截断，默认全量。
        """
        def _texts(level: str, limit: int | None) -> list[dict]:
            if not self._has_journal:
                return []   # 只读开旧库：没有金字塔，回忆退回老片段
            rows = self.db.execute(
                "SELECT * FROM journal WHERE level=? AND archived=0 "
                "ORDER BY span_end, id", (level,)
            ).fetchall()
            out = [dict(r) for r in rows]
            return out if not limit else out[-int(limit):]
        return {"diaries": _texts("daily", diaries),
                "weekly": _texts("weekly", weeklies),
                "arcs": _texts("arc", arcs)}

    def journal_days(self) -> set[str]:
        """已经写过日记的日子（含已归档的——写过就不重写）。"""
        if not self._has_journal:
            return set()    # 只读开旧库（journal 功能前的库没有这张表）
        rows = self.db.execute(
            "SELECT DISTINCT span_start FROM journal WHERE level='daily'"
        ).fetchall()
        return {str(r["span_start"]) for r in rows}

    def journal_active_days(self, tzi, rollover_hour: float = 4.0) -> set[str]:
        """她活过的日子：有日程、有生活小事、或有消息的日子（第九轮）。

        软件没开的日子（封存期）没日程没消息——她那天没活，不该编假日记。
        待写清单和回忆边界都只认活过的日子：封存 100 天回来不补 100 篇
        假日记，边界也不会被没活过的日子永久钉住。没聊天但有日程的日子
        照样算活过——那天她有自己的内心生活，日记写那个，不是记录表。
        """
        if self._has_day_index and (self._day_index_ok or self.readonly):
            try:
                indexed = {str(r["day"]) for r in
                           self.db.execute("SELECT day FROM day_index")}
                if indexed:
                    return indexed
                # 索引为空但库里有生活痕迹（消息/日程/小事）→ 退回扫描。
                # 只查消息会漏"有日程零消息"的库（漏洞修复 2026-11-20）：
                # 那些日子她活过（有自己的内心生活），不许判成没活过。
                has_life = (
                    self.db.execute("SELECT 1 FROM message LIMIT 1").fetchone()
                    or self.db.execute("SELECT 1 FROM schedule LIMIT 1").fetchone()
                    or self.db.execute("SELECT 1 FROM life_event LIMIT 1").fetchone())
                if not has_life:
                    return indexed      # 真空库：确实没活过
            except Exception:
                pass
        days = {str(r["d"]) for r in
                self.db.execute("SELECT DISTINCT day AS d FROM schedule")}
        days |= {str(r["d"]) for r in
                 self.db.execute("SELECT DISTINCT day AS d FROM life_event")}
        for r in self.db.execute("SELECT ts FROM message"):
            days.add(util.day_key(float(r["ts"]), tzi, rollover_hour))
        days.discard("")
        return days

    def journal_pending_days(self, tzi, rollover_hour: float = 4.0,
                             max_days: int = 3,
                             exclude: set | None = None) -> list[str]:
        """该写、还没写日记的**活过的**日子（旧→新，第九轮）。

        只认她活过的日子（journal_active_days）：没聊天但有日程/小事的日子
        也要写（写她的内心）；软件没开、没活过的日子不编假日记。扫描不设
        日历上限（审查 1-1），max_days 只限"一次收几个"。exclude：隔离日。
        """
        cur = util.day_key(time.time(), tzi, rollover_hour)
        done = self.journal_days()
        skip = {str(x) for x in (exclude or ())}
        out: list[str] = []
        for k in sorted(self.journal_active_days(tzi, rollover_hour)):
            if k >= cur:
                break
            if k not in done and k not in skip:
                out.append(k)
                if len(out) >= max(1, max_days):
                    break
        return out

    def _life_first_day(self, tzi, rollover_hour: float = 4.0) -> str | None:
        """生活从哪天开始：库里最早的消息或日程的 day_key。什么都没有→None。"""
        first = None
        row = self.db.execute("SELECT MIN(ts) AS m FROM message").fetchone()
        if row and row["m"] is not None:
            first = util.day_key(float(row["m"]), tzi, rollover_hour)
        row = self.db.execute("SELECT MIN(day) AS d FROM schedule").fetchone()
        if row and row["d"]:
            first = min(first, str(row["d"])) if first else str(row["d"])
        return first

    def recall_boundary_ts(self, tzi, rollover_hour: float = 4.0) -> float:
        """原话退出回忆的边界：第一个"该有日记却没有"的那天的起点。

        原话只有在那天的日记写成之后才退出回忆（由日记接管）——日记没写成
        （压着没补、模型失败）那天的原话就一直留在回忆里兜底。不能让
        4 点一到就凭空失忆：他 3:50 还在说的那句话，4:05 不许消失（审查 1-1）。
        """
        first = self._life_first_day(tzi, rollover_hour)
        if not first:
            return util.day_start(time.time(), tzi, rollover_hour)
        done = self.journal_days()
        # 隔离日视为已处理（第八轮）：连拒 3 次的日子不再补写，边界若
        # 永远停在它那里，"原话退出回忆"就永久失效。代价：隔离日原话退出
        # 回忆（库里一字不动，体检会报，run.py journal --unstick 可摘）。
        stuck = {str(x) for x in (self.kv_get("journal_stuck_days", []) or [])}
        cur = util.day_key(time.time(), tzi, rollover_hour)
        # 只认活过的日子（第九轮）：软件没开的日子不需要日记，也不该
        # 钉住边界。第一个"活过、却没日记、也没被隔离"的日子持有边界，
        # 它之前的原话退出回忆，它和它之后的原话留着兜底（宁多勿丢）。
        for k in sorted(self.journal_active_days(tzi, rollover_hour)):
            if k >= cur:
                break
            if k not in done and k not in stuck:
                return util.day_ts(k, tzi, rollover_hour)
        return util.day_start(time.time(), tzi, rollover_hour)

    def last_role_ts_before(self, role: str, ts: float) -> float | None:
        """某角色在 ts 之前最后一条消息的时间（算"截至那天他几天没找你"）。"""
        row = self.db.execute(
            "SELECT MAX(ts) AS m FROM message WHERE role=? AND ts < ?",
            (role, ts)).fetchone()
        return float(row["m"]) if row and row["m"] is not None else None

    def prune_settled_messages(self, tzi, rollover_hour: float = 4.0,
                               now: float | None = None, *,
                               recent_days: float = PRUNE_RECENT_DAYS,
                               low_recent: float = PRUNE_LOW_RECENT,
                               low_old: float = PRUNE_LOW_OLD,
                               old2_days: float = PRUNE_OLD2_DAYS,
                               low_old2: float = PRUNE_LOW_OLD2) -> int:
        """日记写成后清理低权重闲聊，保高权重原话（第九轮分级；第十三轮三档）。

        2 周内：权重 <0.30 的删；2 周~2 个月：<0.40 的删；超 2 个月：<0.45
        的删（越久越只留重话；第三档为存储优化，低于"别忘"线；三档必须递增）。阈值可由 config 的 PRUNE_* 覆盖
        （journal.ensure_daily 传入）；默认值即上方模块常量。
        门禁（第九轮审查后，防误删）：
        - 只删 consolidate **已处理过**的（id ≤ last_consolidate_msg_id）；
          "我对花生过敏"这类具体事实本地权重也很低，没抽成 fact 之前不能删。
        - 只删**已退出回忆**的（ts < 回忆边界）；还在最近窗口里的不动。
        - 只删**模型已复称过**的（weight_src='ai'）且分量低的；本地分不作数，
          没称过的留着等复称（漏洞修复：删得快称得慢的竞态）。
        - 每角色最后一条永远保留（last_message 不能因删除翻转角色）。
        - 只删"写日记时已存在"的消息（id ≤ 那篇日记的 max_msg_id）；
          迟到/断线补漏的旧消息不删。
        高权重原话永久留：highlights 全表按权重读它逐字保真，也是重写底稿。
        """
        if not self._has_journal:
            return 0
        done = self.journal_days()
        if not done:
            return 0
        now = time.time() if now is None else now
        cursor = int(self.kv_get("last_consolidate_msg_id", 0) or 0)
        if cursor <= 0:
            return 0    # consolidate 还没跑过：没有"已结算"的消息
        boundary = self.recall_boundary_ts(tzi, rollover_hour)
        keep_ids: set[int] = set()
        for role in ("user", "her"):
            r = self.db.execute(
                "SELECT MAX(id) AS m FROM message WHERE role=?", (role,)).fetchone()
            if r and r["m"] is not None:
                keep_ids.add(int(r["m"]))
        day_max: dict[str, int] = {}
        for r in self.db.execute(
                "SELECT span_start, MAX(max_msg_id) AS m FROM journal "
                "WHERE level='daily' GROUP BY span_start"):
            day_max[str(r["span_start"])] = int(r["m"] or 0)
        cutoff = now - recent_days * 86400.0
        cutoff2 = now - old2_days * 86400.0
        ids: list[int] = []
        # C8：把恒定的门禁下推到 SQL。以前全表 SELECT 进 Python 再逐行
        # 过滤——message 表几十万行时每次清理都全表扫描进内存。
        # 下推的是"任何情况下都不删"的超集条件（id/ts/来源/最严阈值）；
        # 分级阈值（三档）和日记覆盖检查仍在 Python 里做，
        # 语义不变：weight < upper 是三档阈值的并集上界。
        upper = max(low_recent, low_old, low_old2)
        for r in self.db.execute(
                "SELECT id, ts, weight, weight_src FROM message "
                "WHERE id <= ? AND ts < ? AND weight_src = 'ai' "
                "AND COALESCE(weight, 0) < ?",
                (cursor, boundary, upper)):
            mid = int(r["id"])
            ts = float(r["ts"])
            if mid in keep_ids:
                continue
            d = util.day_key(ts, tzi, rollover_hour)
            if d not in done:
                continue
            mx = day_max.get(d, 0)
            if mx <= 0 or mid > mx:
                continue    # 旧日记没记 max_msg_id / 迟到消息：保守不删
            if ts >= cutoff:
                threshold = low_recent
            elif ts >= cutoff2:
                threshold = low_old
            else:
                threshold = low_old2
            if float(r["weight"] or 0.0) < threshold:
                ids.append(mid)
        if not ids:
            return 0
        for i in range(0, len(ids), 500):
            chunk = ids[i:i + 500]
            marks = ",".join("?" for _ in chunk)
            self.db.execute(f"DELETE FROM message WHERE id IN ({marks})", chunk)
        self._commit()
        return len(ids)

    def messages_for_day(self, day: str, tzi,
                         rollover_hour: float = 4.0) -> list[dict]:
        """写日记的原料：那一天的原话（精确日界查询：当天 rollover 点到次日）。

        不用"now - N 天"的滚动下界：那会漏掉最旧待写日当天 4 点之后、
        滚动线之前的原话，日记在不完整的原料上写成（审查 3-2）。
        """
        start = util.day_ts(day, tzi, rollover_hour)
        # 次日按日历算（+1 天再取起点）：夏令时日不是 86400 秒，
        # 固定 +86400 会把窗口切错（第九轮）。
        end = util.day_ts(util.next_day(day), tzi, rollover_hour)
        rows = self.db.execute(
            "SELECT id, ts, role, text FROM message WHERE ts >= ? AND ts < ? "
            "ORDER BY ts", (start, end),
        ).fetchall()
        return [dict(r) for r in rows]

    def events_for_day(self, day: str) -> list[dict]:
        rows = self.db.execute(
            "SELECT * FROM life_event WHERE day=? ORDER BY ts", (day,)
        ).fetchall()
        return [dict(r) for r in rows]

    def roll_journal(self, level: str, span_start: str, span_end: str,
                     content: str, source_ids: Any = ()) -> int:
        """收拢一步到位：插入高级篇 + 归档原件，同一个事务（审查 1-4）。

        两步分开提交的话，中间崩溃会留下"高级篇在、原件还在役"，
        下次收拢把同一批再压一遍——重复记忆就是这么来的。

        跨进程 CAS（第八轮）：先条件归档（只认还在役的原件），归档行数
        不等于批次数就说明别的进程已经收拢过这批——整体回滚、抛
        JournalRollConflict。console 不拿单实例锁，和 QQ 同开一个库时
        靠这道防线保证同一批日记不会被压成两篇周记。
        """
        content = " ".join(str(content or "").split())
        if not content:
            return 0
        # 第四十三轮（外部复查）：journal 表的另一处直写入口也要过统一网关
        # （与 add_journal 同口径）：整篇拒收+留痕，不改写。
        if not util.memory_text_ok(content):
            self.log("journal_rejected",
                     {"why": "入口网关", "text": content[:80]})
            return 0
        ids = [int(i) for i in (source_ids or []) if i]
        with self.unit_of_work():
            if ids:
                marks = ",".join("?" for _ in ids)
                cur_a = self.db.execute(
                    f"UPDATE journal SET archived=1 WHERE id IN ({marks}) "
                    "AND archived=0", ids)
                if cur_a.rowcount != len(ids):
                    raise JournalRollConflict(
                        f"这批原件已被别的进程收拢（{cur_a.rowcount}/{len(ids)}）")
            cur = self.db.execute(
                "INSERT INTO journal(level, span_start, span_end, created,"
                " content, archived, source_ids) VALUES(?,?,?,?,?,0,?)",
                (level, span_start, span_end, time.time(), content,
                 _dumps(ids)),
            )
        return int(cur.lastrowid or 0)

    def journal_merged_before(self, ids: Any) -> bool:
        """这批原件是不是已经被并进**在役**的上级篇目（自愈防重复压缩）。

        只认在役上级（审查 1-4）：上级被归档/被恢复重压时，"曾经并过"
        不再作数——否则 unarchive 之后想重压，会被这里拦回去，
        "可重压"就成了空话。
        """
        ids = {int(i) for i in (ids or []) if i}
        if not ids:
            return False
        rows = self.db.execute(
            "SELECT source_ids FROM journal WHERE archived=0").fetchall()
        for r in rows:
            try:
                src = set(json.loads(r["source_ids"] or "[]"))
            except Exception:
                continue
            if ids <= {int(x) for x in src}:
                # 子集才算"并过"（第八轮）：交集会把"只有一部分被收录"
                # 的批次整批补归档——没被收录的那几天等于没压就忘了。
                return True
        return False

    def unarchive_journals(self, ids: Any) -> None:
        """恢复归档（"可重压"的另一半，审查 1-8）：归档不该是单行道。"""
        ids = [int(i) for i in (ids or []) if i]
        if not ids:
            return
        marks = ",".join("?" for _ in ids)
        self.db.execute(
            f"UPDATE journal SET archived=0 WHERE id IN ({marks})", ids)
        self._commit()

    # ---------------- 待发队列 ---------------- #
    def enqueue(self, due: float, kind: str, payload: dict) -> int:
        cur = self.db.execute(
            "INSERT INTO outbox(due, kind, payload, status, created, turn_id) "
            "VALUES(?,?,?,'pending',?,?)",
            (due, kind, _dumps(payload), time.time(),
             str(payload.get("turn_id") or "")),
        )
        self._commit()
        return int(cur.lastrowid or 0)

    def head_pending_id(self) -> int | None:
        """队首那条 pending 的 id（入队最早的一条）。

        发送顺序必须按入队顺序，不能按 due：一条失败后它的 due 会被推后，
        按 due 排的话后面的气泡就插队了 —— 她说出来就成了"刚才在上课"
        "老师拖堂了"……八秒后 ——"在"。
        """
        row = self.db.execute(
            "SELECT id FROM outbox WHERE status='pending' ORDER BY id LIMIT 1"
        ).fetchone()
        return int(row["id"]) if row else None

    def due_items(self, at: float | None = None) -> list[dict]:
        at = at if at is not None else time.time()
        rows = self.db.execute(
            "SELECT * FROM outbox WHERE status='pending' AND due<=? ORDER BY due, id",
            (at,),
        ).fetchall()
        return [dict(r) for r in rows]

    def stale_items(self, limit: int = 200) -> list[dict]:
        """被 stale_pending_before 标废、泵还没收尾的行。

        第三十九轮（外部复查 #7）：泵以前只看 pending，整轮在发送前被标 stale 的
        永远轮不到 _turn_terminal → 主动冷却不落地、_proactive_meta 只能等 1 小时
        扫描。这里单独取出来给 OutboxPump 收尾。
        """
        rows = self.db.execute(
            "SELECT * FROM outbox WHERE status='stale' ORDER BY id LIMIT ?",
            (max(1, int(limit)),)).fetchall()
        return [dict(r) for r in rows]

    def pending_count(self) -> int:
        """还没发完的条数。sending 必须算进去：那是"正在网络上发"的，
        不算的话心跳会以为队列空了，在她打字打到一半时又开一轮。"""
        row = self.db.execute(
            "SELECT COUNT(*) AS c FROM outbox WHERE status IN ('pending','sending')"
        ).fetchone()
        return int(row["c"])

    def _turn_rows(self, turn_id: str, statuses: tuple[str, ...]) -> list[dict]:
        if not turn_id:
            return []
        marks = ",".join("?" for _ in statuses)
        # 回合提列后走 idx_outbox_turn 索引，不再扫全部终态行逐条 json.loads
        # 比对 turn_id（审查架构项）。payload 仍解析一次供调用方用。
        rows = self.db.execute(
            f"SELECT id, payload FROM outbox WHERE turn_id=? AND status IN ({marks})",
            (turn_id, *statuses),
        ).fetchall()
        out = []
        for r in rows:
            try:
                payload = json.loads(r["payload"] or "{}")
            except Exception:
                continue
            out.append({"id": int(r["id"]), "payload": payload})
        return out

    def turn_has_sent(self, turn_id: str, *, include_sending: bool = True) -> bool:
        """这一轮是不是已经发出去至少一条了。

        include_sending=False 只认真正确认送达的 sent：
        给"首次送达才提交主动计数"用——sending 还不确定对方收没收到。
        """
        statuses = ("sent", "sending") if include_sending else ("sent",)
        return bool(self._turn_rows(turn_id, statuses))

    def drop_turn_pending(self, turn_id: str, status: str = "stale") -> int:
        """把这一轮还没发出去的气泡一次性作废（不删，留痕）。"""
        rows = self._turn_rows(turn_id, ("pending",))
        ids = [r["id"] for r in rows]
        if not ids:
            return 0
        marks = ",".join("?" for _ in ids)
        self.db.execute(
            f"UPDATE outbox SET status=? WHERE id IN ({marks})", (status, *ids))
        self._commit()
        return len(ids)

    def pending_speech(self, limit: int = 8) -> list[dict]:
        """已经决定、但还没真正发出去的气泡。

        outbox 里的内容以前对 Scene 完全不可见：她刚排好三条，第二条还没发，
        他先补了一句，她下一轮看历史时看不到那两条——于是把同一件事再说一遍。
        """
        # 不取 'stale'：那是已经被新消息作废的话，不会再发出去。
        # 还挂着的话，她会在下一轮把它们当成"自己刚要说、还没说"的，
        # 于是把作废的那句补说一遍。
        rows = self.db.execute(
            "SELECT id, status, due, created, payload FROM outbox "
            "WHERE status IN ('pending','sending') AND created >= ? "
            "ORDER BY id LIMIT ?",
            (time.time() - 3600, max(1, limit)),
        ).fetchall()
        out = []
        for r in rows:
            try:
                payload = json.loads(r["payload"] or "{}")
            except Exception:
                payload = {}
            text = str(payload.get("text") or "").strip()
            if not text:
                continue
            out.append({
                "id": int(r["id"]), "text": text, "status": str(r["status"]),
                "due": float(r["due"] or 0), "created": float(r["created"] or 0),
                "turn_id": str(payload.get("turn_id") or ""),
            })
        return out

    def stale_pending_before(self, ts: float, *, keep_started: bool = True) -> int:
        """把上一轮还没发出去的气泡标成过时。

        他已经在说新的话了，那些旧气泡就不再是"她此刻想说"的东西；
        留着它们会和新回合撞车。不删行，保留可追溯性。

        但"已经开口"的那一轮不能整轮作废：她第一条已经发出去了，
        剩下两条是她正在接着说的同一段话。以前一刀切全标过时，
        连续测试里 12 条没发出去的气泡被丢掉，她看起来话只说一半、
        下一轮又从头解释同一件事。所以默认只作废"一条都还没发出去"的回合。
        """
        rows = self.db.execute(
            "SELECT id, payload FROM outbox "
            "WHERE status='pending' AND created < ?", (float(ts),)
        ).fetchall()
        if not rows:
            return 0
        active_turns: set[str] = set()
        if keep_started:
            # 只看最近一小时：待发气泡不会等那么久，查全表只会越来越慢。
            for r in self.db.execute(
                "SELECT payload FROM outbox "
                "WHERE status IN ('sent','sending') AND created >= ?",
                (time.time() - 3600,),
            ).fetchall():
                try:
                    payload = json.loads(r["payload"] or "{}")
                except Exception:
                    continue
                tid = str(payload.get("turn_id") or "")
                if tid:
                    active_turns.add(tid)
        ids: list[int] = []
        for r in rows:
            try:
                payload = json.loads(r["payload"] or "{}")
            except Exception:
                payload = {}
            tid = str(payload.get("turn_id") or "")
            if keep_started and tid and tid in active_turns:
                continue
            ids.append(int(r["id"]))
        if not ids:
            return 0
        marks = ",".join("?" for _ in ids)
        cur = self.db.execute(
            f"UPDATE outbox SET status='stale' WHERE id IN ({marks})", ids)
        self._commit()
        return int(cur.rowcount or 0)

    def item_status(self, oid: int) -> str:
        row = self.db.execute(
            "SELECT status FROM outbox WHERE id=?", (oid,)).fetchone()
        return str(row["status"]) if row else ""

    def finish_item(self, oid: int, status: str = "sent") -> None:
        self.db.execute("UPDATE outbox SET status=? WHERE id=?", (status, oid))
        # 发完的记录也删掉一批：这张表以前只增不删，跑三个月能攒出几万行
        # 已发送的废话。留 7 天够排查了。
        self.db.execute(
            "DELETE FROM outbox WHERE status!='pending' AND due < ?",
            (time.time() - 7 * 86400,),
        )
        self._commit()

    def update_payload(self, oid: int, payload: dict) -> None:
        """改写队列里这条的内容（长消息部分送达后，只留未发的后半段）。"""
        # 第十六轮补遗（外部审查 B13）：只改 sending 行——/clearq 已标 dropped
        # 的不许被改写复活。
        self.db.execute("UPDATE outbox SET payload=? WHERE id=? AND status='sending'",
                        (_dumps(payload), oid))
        self._commit()

    def bump_item(self, oid: int, delay: float = 0.0) -> int:
        # due 用 now + delay，不是 due + delay：对一条已经过期很久的记录，
        # 在旧 due 上累加等于"立刻又到点"，3 次重试会在同一秒里烧完。
        #
        # status 必须改回 pending：发送前标了 sending，失败后不改回来，
        # due_items()（只取 pending）就永远选不中它 —— 那句话静默消失。
        # 第十六轮补遗（外部审查 B13）：只从 sending 改回 pending——若 /clearq
        # 在 send await 期间已标 dropped，这里 rowcount=0，调用方据此不复活。
        cur = self.db.execute(
            "UPDATE outbox SET tries=tries+1, due=?, status='pending' "
            "WHERE id=? AND status='sending'",
            (time.time() + delay, oid),
        )
        self._commit()
        return int(cur.rowcount or 0)

    def mark_sending(self, oid: int) -> bool:
        """发送前认领这条：只有仍是 pending 的才能改成 sending。

        这样进程在"已经发出去、但还没记账"的瞬间被杀掉时，重启能认出来
        （不能确定发没发出去）—— 而不是当成 pending 再发一遍。

        必须是条件更新：typing 那几秒到二十几秒里，他插话会把这条标成
        stale、/reset 会标成 dropped。无条件 UPDATE 会把作废的话复活发出去。
        认领失败（返回 False）就放弃这条，调用方直接退出。
        """
        cur = self.db.execute(
            "UPDATE outbox SET status='sending' WHERE id=? AND status='pending'",
            (oid,))
        self._commit()
        return int(cur.rowcount or 0) == 1

    def recover_sending(self) -> int:
        """启动时回收上次残留的 sending。

        这些是"发到一半进程没了"的：不能确定对方收到没有。
        保守做法是当作已丢弃 —— 宁可少一条，也别让她重复说同一句话。

        但要留凭据：正常失败有 send_retry / send_dropped 进 turn_log，
        崩溃丢掉的那句也得有 —— 不然"少了一句"在库里查不到，
        跟"少了一句要能查"这个原则只做了一半。
        """
        rows = self.db.execute(
            "SELECT id, payload FROM outbox WHERE status='sending'"
        ).fetchall()
        self.db.execute("UPDATE outbox SET status='dropped' WHERE status='sending'")
        self._commit()
        for row in rows:
            text = ""
            try:
                payload = json.loads(row["payload"] or "{}")
                text = str(payload.get("text") or "")[:80]
            except Exception:
                pass
            self.log("send_lost", {"why": "进程死在发送中途，不确定发没发出去",
                                   "text": text})
        return len(rows)

    def drop_all_pending(self) -> int:
        # 连 sending 一起清：那是"发到一半"的残留，不清的话
        # 返回的条数会少算一条，而且它要等下次启动才被回收。
        cur = self.db.execute(
            "UPDATE outbox SET status='dropped' "
            "WHERE status IN ('pending','sending','stale')"
        )
        self._commit()
        return int(cur.rowcount or 0)

    # ---------------- 决策日志 ---------------- #
    def log(self, kind: str, note: Any) -> None:
        text = note if isinstance(note, str) else _dumps(note)
        self.db.execute(
            "INSERT INTO turn_log(ts, kind, note) VALUES(?,?,?)",
            (time.time(), kind, text),
        )
        # 保留最近 turn_log_cap 行（默认 20000，约两三个月）。
        # 这张表是排查"她为什么不说话"的唯一凭据，别裁太狠。
        # 每 200 条确定性裁一次（B4）：以前 2% 概率抽样，运气不好时
        # 上限形同虚设；现在最坏也就 cap+200 行，且不用每条都 COUNT。
        self._logs_since_trim += 1
        if self._logs_since_trim >= 200:
            self._logs_since_trim = 0
            self.db.execute(
                "DELETE FROM turn_log WHERE id NOT IN "
                "(SELECT id FROM turn_log ORDER BY id DESC LIMIT ?)",
                (int(self.caps["turn_log"]),),
            )
        self._commit()

    def recent_logs(self, limit: int = 40, kind: str | None = None) -> list[dict]:
        if kind:
            rows = self.db.execute(
                "SELECT * FROM turn_log WHERE kind=? ORDER BY id DESC LIMIT ?",
                (kind, limit),
            ).fetchall()
        else:
            rows = self.db.execute(
                "SELECT * FROM turn_log ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()
        return [dict(r) for r in reversed(rows)]

    def logs_between(self, from_ts: float, kind: str | None = None,
                     limit: int = 200, to_ts: float | None = None) -> list[dict]:
        """按时间取日志（整理记忆时要读她每一轮的"心里怎么想"）。

        取的是这一段时间里最近的 limit 条。以前是 ASC + LIMIT，超了就把
        最新的那批截掉，整理记忆时读到的反而是开头一段。先倒序截断再翻回来，
        返回顺序仍然是旧→新。

        to_ts 给分批整理用：只取本批消息时间范围内的心里话，
        不然下一批的 appraisal 会被这一批提前读走、混进日记。
        """
        cond = "ts>=?"
        params: list = [float(from_ts)]
        if to_ts is not None:
            cond += " AND ts<=?"
            params.append(float(to_ts))
        if kind:
            cond += " AND kind=?"
            params.append(kind)
        params.append(int(limit))
        rows = self.db.execute(
            f"SELECT * FROM turn_log WHERE {cond} ORDER BY id DESC LIMIT ?",
            params,
        ).fetchall()
        return [dict(r) for r in reversed(rows)]

    def drop_turn_appraisals(self, turn_id: str) -> int:
        """B2：删掉某一轮的心里话（appraisal），整轮作废时整理记忆读不到它。

        只删 kind='appraisal' 且 note.turn_id 命中的行；别的日志一律不动。
        """
        tid = str(turn_id or "")
        if not tid:
            return 0
        rows = self.db.execute(
            "SELECT id, note FROM turn_log WHERE kind='appraisal'").fetchall()
        ids = []
        for r in rows:
            note = _loads(r["note"], {})
            if isinstance(note, dict) and str(note.get("turn_id") or "") == tid:
                ids.append(r["id"])
        if ids:
            self.db.executemany("DELETE FROM turn_log WHERE id=?",
                                [(i,) for i in ids])
            self._commit()
        return len(ids)

    # ---------------- 重置 ---------------- #
    def wipe_memory(self) -> None:
        """把她和他的全部经历清空，只留人格。用于"重新认识一次"。

        不只是 DELETE：SQLite 的 DELETE 只把页标成空闲，原文还留在文件里
        （用 strings 就能捞出来）。所以这里开 secure_delete、删完再 VACUUM，
        文件也会缩回原来的大小 —— "清空记忆"要对得起这两个字。
        """
        try:
            self.db.execute("PRAGMA secure_delete=ON")
        except Exception:
            pass     # 某些精简编译的 sqlite 没有这个 pragma，不影响功能

        failed: list[str] = []
        for table in ("message", "fact", "episode", "user_model", "relationship",
                      "style_note", "outbox", "turn_log", "life_event", "schedule",
                      "journal", "day_index"):
            try:
                self.db.execute(f"DELETE FROM {table}")
            except Exception as exc:
                failed.append(f"{table}（{type(exc).__name__}: {exc}）")
        # kv 里除了"绑定了谁"和"拉到哪了"，其余都是记忆的残影：
        # state（心情/体力）、user_model_prev（以前的样子）、reflect_count、
        # ever_her（"她说过话"这个标记也得清 —— 不清的话 reset 之后
        # "第一次照面不许装死"那条兜底会失效，第一条消息可能石沉大海）。
        # journal_* 也必须清：不清的话旧日记/周记/35记 会在 reset 后继续
        # 渲染进提示词（"清空全部记忆"成了假话），旧 35记 还会通过沉淀
        # 把旧认识一点点喂回崭新的画像；旧的退避/隔离名单也会拖累新生活。
        for key in ("state", "user_model_prev", "reflect_count", "ever_her",
                    "last_consolidate_msg_id", "last_consolidate_ts",
                    "last_consolidate_fail_ts",
                    "last_compress_ts", "last_compact_msg_id",
                    "consolidate_count", "last_prune_ts",
                    "journal_next_try", "journal_fail_streak",
                    "journal_day_fails", "journal_stuck_days",
                    "journal_day_none_fails",
                    "consolidate_chunk_fails",
                    "journal_batch_fails", "journal_stuck_batches",
                    "journal_arc_fails", "journal_stuck_arcs",
                    "known_since",
                    # 第二十一轮（独立审查 P2-5）：reset 也清主人绑定，否则旧 owner
                    # 残留，预设 QQ_OWNER_ID 永远覆盖不了（只能手改库）。
                    "qq_owner",
                    # 第二十二轮（B11）：Telegram 的 owner_chat_id 也属于身份绑定，
                    # 与 qq_owner 对称清掉；否则重置后第一个发消息的人绑不上。
                    "owner_chat_id",
                    "day_index_built", "day_index_sig"):
            try:
                self.db.execute("DELETE FROM kv WHERE k=?", (key,))
            except Exception as exc:
                failed.append(f"kv.{key}（{type(exc).__name__}: {exc}）")
        if failed:
            # 一张表没删掉就整体回滚：宁可"什么都没清"，也不能留下删了一半的
            # 库——后面那步 VACUUM 会把这个半清状态压实，再也回不去了。
            # （锁/IO 抖动时重跑一次 reset 就行，数据还是原来的。）
            try:
                self.db.rollback()
            except Exception:
                pass
            log.error("清空记忆失败，已回滚：%s", "；".join(failed))
            raise RuntimeError("清空记忆失败（已回滚，数据还是原来的）："
                               + "；".join(failed))
        # wipe 自己管理 rollback/commit/VACUUM，不走 _commit（VACUUM 不能在事务里）。
        self.db.commit()

        # VACUUM 会把空页真正还给文件系统 —— 不压这一步，db 文件还是那么大，
        # 原文也还躺在里面。
        # 第二十二轮（#6）：标记 VACUUM 是否成功。有并发读连接（DB 浏览器/status/
        # 体检）或文件占用时 VACUUM 被挡，旧页可能仍残留→"scrub"承诺不成立，
        # 让 cmd_reset 据此明确告警，不假装擦净。
        self._vacuum_ok = True
        try:
            self.db.execute("VACUUM")
            self.db.commit()
        except Exception as exc:
            self._vacuum_ok = False
            log.warning("VACUUM 没跑成（可能有并发读连接/文件占用）：数据已删，但旧页可能"
                        "仍残留在文件里，物理擦除不净。关闭其他连接后重跑 reset 可彻底擦除：%s", exc)
        # 第二十二轮（#2）：VACUUM 成功≠擦净——WAL 模式下旧页要 checkpoint 才清，
        # 并发读连接会挡住 checkpoint（VACUUM 不抛错但旧页仍在主文件）。强制 TRUNCATE
        # checkpoint 并查返回 (busy, log, checkpointed)：busy≠0 或没清完 → 标记不净。
        if self._vacuum_ok:
            try:
                row = self.db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
                busy = int(row[0]) if row else 0
                log_pages = int(row[1]) if row else 0
                ckpt = int(row[2]) if row else 0
                if busy != 0 or log_pages != ckpt:
                    self._vacuum_ok = False
                    log.warning("WAL checkpoint 被挡/未清完（busy=%s log=%s checkpointed=%s）："
                                "旧页可能仍残留在主文件，关闭其他读连接后重跑 reset 可彻底擦除",
                                busy, log_pages, ckpt)
            except Exception as exc:
                self._vacuum_ok = False
                log.warning("WAL checkpoint 失败（旧页可能残留，擦除不净）：%s", exc)

