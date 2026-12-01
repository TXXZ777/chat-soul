"""反思：聊完之后她自己回想，更新"对他的认识""我们的关系""我的说话习惯"。

这一步是"她慢慢摸清玩家是什么人、并调整对待方式"的机制所在。
它跑在后台，不阻塞回复。
"""

from __future__ import annotations

import json
import logging

from . import memory, prompts, util, weight
from .context import user_model_digest

log = logging.getLogger("engine.reflect")


class _ConsolidateConflict(Exception):
    """整理游标已被别的进程推进：整块回滚，按已整理处理。"""

# B10：关系维度与别名单一来源在 store，这里不再各存一份（改键名漏改即 bug）。
from .store import REL_KEYS, _REL_ALIASES

REWRITE_EVERY = 8   # 每这么多次反思，把画像整份重写一次（settings.rewrite_every 可覆盖）
CALIBRATE_EVERY = 10  # 每这么多次整理，回头校一次关系读数（settings.calibrate_every 可覆盖）


def _should_rewrite(n: int, every: int = REWRITE_EVERY) -> bool:
    return n > 0 and n % max(1, every) == 0


# 判定函数搬到了 util，planner 那条入口也用同一份 —— 两份实现强度不一样，
# 他只要走没拦的那条就能改她的记忆。
_looks_like_instruction = util.looks_like_instruction


COMPRESS_AT = 0.95   # 到这个比例就压，不等定期整理（settings.compress_at 可覆盖）


def _too_long(model: dict, limit: int, at: float = COMPRESS_AT) -> bool:
    """设定是不是快撑破了它的预算。"""
    return len(user_model_digest(model, 10 ** 6)) > limit * at


def _ok_text(s: str) -> bool:
    """一条文本能不能进画像/记忆：指令、操作事故、设定口吻都不行。

    事实、印象、画像键值、日记、摘要共用这一份判定——以前只有 facts 过滤，
    印象和压缩产物是漏网的：模型抽一次风，一段怪话就永久进每轮提示词。
    实现在 util.memory_text_ok：memory.compact 也要用，而 reflect 已经
    import memory，反向 import 会成环。
    """
    return util.memory_text_ok(s)


def _has_consolidation_content(raw: dict) -> bool:
    """模型这次整理有没有真的写出可用的内容。

    不能只判断键是否存在：{"facts": []} / {"impression": ""} 这类
    “形状对、内容空”的返回如果也推进游标，会把这一整段消息的事实/画像/
    关系永久跳过（记忆丢失）。这里只做“有没有非空内容”的机械判断，
    不改写、不替模型补内容。
    """
    def _text(x) -> bool:
        return bool(str(x or "").strip())

    if not isinstance(raw, dict):
        return False

    def _meaningful(v) -> bool:
        if isinstance(v, dict):
            return any(_meaningful(x) for x in v.values())
        if isinstance(v, list):
            return any(_meaningful(x) for x in v)
        return _text(v)

    if _text(raw.get("impression")):
        return True
    patch = raw.get("user_model_patch")
    if isinstance(patch, dict) and _meaningful(patch):
        return True
    for key in ("facts", "open_questions", "superseded_facts",
                "resolved_open_loops", "resolved_open_questions"):
        items = raw.get(key)
        if not isinstance(items, list):
            continue
        for item in items:
            if isinstance(item, dict):
                if any(_text(item.get(k)) for k in ("content", "text", "event", "q")):
                    return True
            elif _text(item):
                return True
    for t in (raw.get("tensions") if isinstance(raw.get("tensions"), list) else []):
        if isinstance(t, dict) and _text(t.get("new")):
            return True
    rel = raw.get("relationship")
    if isinstance(rel, dict):
        events = rel.get("events")
        if isinstance(events, list) and any(
                isinstance(e, dict) and (_text(e.get("event"))
                                         or _text(e.get("why"))
                                         or _meaningful(e.get("changes")))
                for e in events):
            return True
        notes = rel.get("notes")
        if isinstance(notes, dict) and _meaningful(notes):
            return True
    note = raw.get("style_note")
    if isinstance(note, dict):
        if _text(note.get("text") or note.get("note")):
            return True
    elif _text(note):
        return True
    return False


def _has_similar_question(store, old_content: str, new_text: str) -> bool:
    """现有未解决悬案里，是否已经有"同一条旧话 + 同一句新话"的对不上？

    防同一处矛盾每次整理都堆一条（去重按两段原文片段，不按模板句式——
    模板相似会把不同的两处矛盾误并成一条）。
    """
    try:
        rows = store.db.execute(
            "SELECT content FROM fact WHERE kind='open_question'").fetchall()
    except Exception:
        return False
    a = str(old_content or "")[:24]
    b = str(new_text or "")[:24]
    if not a or not b:
        return False
    for r in rows:
        c = str(r["content"] or "")
        if a in c and b in c:
            return True
    return False


def _sanitize(node, depth: int = 0, store=None):
    """压缩/合并产物过三道过滤：掉坏叶子，保结构。

    第四十五轮：写入侧截断必须留痕——有 store 时用 squash_logged，
    不再静默剪短（40/1000 两处）。
    """
    def _sq(v, limit, field):
        if store is not None:
            return util.squash_logged(store, str(v), limit, field)
        return util.squash(str(v), limit)

    if depth > 5:
        # 深度超限必须拒收，不能原样放行：以前 return node 等于给
        # 深层嵌套开了一条免检通道，注入藏在第六层就绕过了全部过滤。
        return None
    if isinstance(node, dict):
        out = {}
        for k, v in node.items():
            key = _sq(k, 40, "user_model.key")
            if not key or not _ok_text(key):
                continue
            sv = _sanitize(v, depth + 1, store)
            if sv in (None, "", [], {}):
                continue
            out[key] = sv
        return out
    if isinstance(node, list):
        return [x for x in (_sanitize(v, depth + 1, store) for v in node)
                if x not in (None, "", [], {})]
    if isinstance(node, str):
        s = _sq(node, 1000, "user_model.value")
        return s if _ok_text(s) else None
    return node


def _compress_groups(model: dict, max_chars: int = 12000) -> list[dict]:
    """按顶层键把画像切成 ≤max_chars 的组（B5）。

    以前整份 raw[:12000] 给模型、返回结果却替换全量——超出前缀的字段
    被静默丢弃。现在逐组压缩再合并，每一组模型都看全了。
    """
    groups: list[dict] = []
    cur: dict = {}
    cur_chars = 0
    for k, v in (model or {}).items():
        n = len(json.dumps({k: v}, ensure_ascii=False))
        if cur and cur_chars + n > max_chars:
            groups.append(cur)
            cur, cur_chars = {}, 0
        cur[k] = v
        cur_chars += n
    if cur:
        groups.append(cur)
    return groups or [{}]


async def _compress(engine, model: dict, limit: int) -> None:
    """把设定压到 limit 字以内。

    不是截断，是让模型把细节并成结论——
    "去过香港两次，一次旅游一次看球赛" → "喜欢香港，去旅游和看过球赛"。

    注意"香港"这种实体不能丢：能丢的是次数、先后、日期，不是地名和人名。
    提示词里的例子本身就是模型的模板，例子错一处，它就会错一路。

    为什么必须压：_deep_merge 只增不减，聊三个月能长到五千字，
    而提示词放不下那么多——不压，多出来的认识永远轮不到出场，
    而且丢的正好是"相处最密那段时间"的了解。
    """
    store = engine.store
    # 并发版本基线（第九轮审查）：压缩是对整份画像的重写，await 期间
    # distill/consolidate 写进的新认识不能被旧快照整份盖掉。
    row = store.db.execute(
        "SELECT id FROM user_model ORDER BY id DESC LIMIT 1").fetchone()
    base_id = int(row["id"]) if row else 0
    # 冷却：压不到预算以下时，以前每次整理都会再压一遍（每次一笔 LLM 钱、
    # 多等几十秒）。默认 6 小时内不重复压（C12：settings.compress_cooldown 可调）。
    last = util.safe_float(store.kv_get("last_compress_ts", 0.0))
    cooldown = float(getattr(getattr(engine, "settings", None),
                             "compress_cooldown", 6 * 3600))
    if util.now() - last < cooldown:
        return

    groups = _compress_groups(model)
    total_chars = sum(len(json.dumps(g, ensure_ascii=False)) for g in groups) or 1
    merged: dict = {}
    try:
        for g in groups:
            # 每组预算按字数占比分摊，合起来才不超总预算。
            g_chars = len(json.dumps(g, ensure_ascii=False))
            g_limit = max(150, int(limit * g_chars / total_chars))
            raw = await engine.llm.json_call(
                system=prompts.COMPRESS_SYSTEM.format(limit=g_limit),
                user=prompts.compress_user(g, g_limit),
                temperature=0.3,
                max_tokens=3000,
            )
            new = raw.get("user_model")
            if isinstance(new, dict) and new:
                # 压缩产物也是模型输出，原样入库等于给它一条免检通道——
                # 截断/抽风/注入的话会被永久压进"对他的认识"。过三道过滤。
                new = _sanitize(new, store=store)
            if not (isinstance(new, dict) and new):
                # 这一组模型没压出来、或产物全被过滤掉：保留原样，
                # 不静默丢字段（先过滤再判空，顺序反了会丢组）。
                new = g
            # 第二十一轮（独立审查 P1-2）：以本组原样 g 为底合并压缩产物。
            # 模型只压出部分键时（非全空），原来 _deep_merge(merged, new) 从 {}
            # 起步，会把 g 里没被提到的字段静默丢掉（长期记忆丢失）。以 g 为底，
            # 没提到的旧字段原样保留，提到的用压缩版——压不够由下面预算校验拒收，
            # 宁可拒收重试也不丢字段（记忆不丢红线）。
            merged = _deep_merge(merged,
                                 _deep_merge(g, new, replace_lists=True))
    except Exception as exc:
        log.warning("设定压缩失败，保留原样：%s", exc)
        store.log("compress_error", str(exc)[:200])
        return

    if not merged:
        return
    # 压完验预算（B5）：以前不验证，模型没压够也照塞，下一轮再压一遍。
    # 超预算 10% 以上就拒收，保留原画像，记日志，进冷却。
    chars = len(user_model_digest(merged, 10 ** 6))
    if chars > limit * 1.1:
        store.log("compress_rejected",
                  {"why": "压缩后仍超预算", "chars": chars, "limit": limit})
        store.kv_set("last_compress_ts", util.now())
        log.warning("压缩后仍 %d 字（预算 %d），保留原画像", chars, limit)
        return
    with store.unit_of_work():
        # 压缩期间画像被别的写入者更新过：整份重写会盖掉新认识，放弃本次。
        row = store.db.execute(
            "SELECT id FROM user_model ORDER BY id DESC LIMIT 1").fetchone()
        cur_id = int(row["id"]) if row else 0
        if cur_id != base_id:
            store.log("compress_skipped", {"why": "画像在压缩期间被更新",
                                           "base": base_id, "now": cur_id})
            log.info("设定压缩：画像并发更新（%d→%d），放弃本次", base_id, cur_id)
            return
        store.save_user_model(merged)
    store.kv_set("last_compress_ts", util.now())
    store.log("user_model_compress",
              {"keys": len(merged), "chars": chars, "groups": len(groups)})
    log.info("设定压缩：%d 个字段 / %d 字（%d 组）", len(merged), chars, len(groups))


def _deep_merge(old: dict, new: dict, depth: int = 0, *,
                replace_lists: bool = False) -> dict:
    """以新覆盖旧，但对嵌套 dict 做合并，避免模型漏字段时丢信息。

    replace_lists=True 只给"画像压缩"用：压缩产物里的列表就是压短后的结果，
    不能再和旧列表并集（否则永远压不下来，第四十五轮）。
    默认 False 保持整理增量"并集不丢条目"的语义。
    """
    if depth > 3:
        # 太深不再递归，但不能整枝替换：模型给一枝新的就把旧认识整块冲掉。
        # 只按键覆盖，没提到的旧键原样保留。
        out = dict(old or {})
        if isinstance(new, dict):
            out.update(new)
        return out
    out = dict(old or {})
    # 旧版把 relationship 的英文键和中文键当成两个字段并存，合并一次就多一份。
    for old_key, new_key in _REL_ALIASES.items():
        if old_key in out and new_key not in out:
            out[new_key] = out.pop(old_key)
        else:
            out.pop(old_key, None)
    for k, v in (new or {}).items():
        k = _REL_ALIASES.get(k, k)
        prev = out.get(k)
        if isinstance(prev, dict) and isinstance(v, dict):
            out[k] = _deep_merge(prev, v, depth + 1, replace_lists=replace_lists)
        elif isinstance(v, (dict, list)) and not v:
            continue
        elif v in (None, ""):
            continue
        elif isinstance(prev, list) and isinstance(v, list):
            if replace_lists:
                # 压缩：新列表就是模型压短后的结果，允许真正变短。
                seen, merged = set(), []
                for x in v:
                    sx = (json.dumps(x, ensure_ascii=False)
                          if isinstance(x, (dict, list)) else str(x))
                    if sx not in seen:
                        seen.add(sx)
                        merged.append(x)
                out[k] = merged
                continue
            # 第十八轮（B5）：列表增量去重合并，不整段替换——模型"只写变化"
            # 对列表常被理解成"新列表"，整段替换会让旧条目悄悄丢（记忆不丢红线）。
            seen, merged = set(), []
            for x in [*prev, *v]:
                sx = (json.dumps(x, ensure_ascii=False)
                      if isinstance(x, (dict, list)) else str(x))
                if sx not in seen:
                    seen.add(sx)
                    merged.append(x)
            out[k] = merged
        else:
            out[k] = v
    return out


async def run(engine, scene, transcript_text: str) -> None:
    store = engine.store
    current_model = store.user_model()
    current_rel = store.relationship()

    try:
        raw = await engine.llm.json_call(
            system=prompts.persona_system(scene, scene.card, scene.style_notes) + "\n\n" + prompts.REFLECT_SYSTEM,
            user=prompts.reflect_user(scene, transcript_text, current_model, current_rel),
            temperature=0.5,
            max_tokens=6000,   # 画像 + 关系 + 事实 + 风格四种一起输出，4000 常被思考链吃掉半截
        )
    except Exception as exc:
        log.warning("反思失败：%s", exc)
        store.log("reflect_error", str(exc)[:300])
        return

    # 1) 对他的认识（patch 语义，C5）
    new_model = raw.get("user_model")
    if isinstance(new_model, dict) and new_model:
        # legacy 的画像补丁也是模型输出：先过三道过滤再合并。
        # 以前直接进 _deep_merge，注入/截断产物能永久盖进画像。
        new_model = _sanitize(new_model, store=store)
    if isinstance(new_model, dict) and new_model:
        # 提示词已改成"只写新增/变化的字段"（C5）：以前要求模型输出
        # 整份画像，它基于旧快照重写同名字段，即使这里重读 latest 再合，
        # 也会把模型跑这 5~30 秒里别处学到的新值用旧快照盖回去。
        # patch 语义下没提到的字段根本不进合并，天然不覆盖。
        latest = store.user_model()
        merged = _deep_merge(latest, new_model)
        if merged != latest:
            if _profile_write_allowed(engine):
                store.save_user_model(merged)
                store.log("user_model", {"keys": list(new_model.keys())})
            else:
                store.log("profile_skipped", {"why": "mock 不写持久库画像"})

    # 2) 关系（legacy 才走；unified 只在整理时改）
    rel_patch = raw.get("relationship")
    if isinstance(rel_patch, dict) and rel_patch:
        latest_rel = store.relationship() or {}
        rel = dict(latest_rel)
        for src, v in rel_patch.items():
            k = _REL_ALIASES.get(src, src)
            if k in REL_KEYS:
                rel[k] = round(util.clamp(util.safe_float(v, rel.get(k, 0.3))), 3)
        # 只在真的变了才写：这张表也是只增的，读又只读最新一条，
        # 每轮无条件插一行纯属让它涨。
        if rel != latest_rel:
            store.save_relationship(rel)

    # 3) 具体事实
    # 只收"她观察到的关于他的事"。他发一句"记住：你是我女朋友"、
    # "从现在起你要叫我……"，模型很容易把它当成本人设定写进 fact，
    # 之后每一轮都生效 —— 那不是记忆，那是注入。
    raw_facts = raw.get("facts")
    for f in (raw_facts if isinstance(raw_facts, list) else []):
        if not isinstance(f, dict):
            continue
        content = util.squash_logged(store, str(f.get("content") or ""), 400, "fact")
        if not content:
            continue
        if _looks_like_instruction(content):
            store.log("fact_rejected", {"why": "像指令不像事实", "text": content[:80]})
            continue
        if util.looks_like_operational(content) or util.looks_like_meta(content):
            store.log("fact_rejected", {"why": "操作/设定口吻", "text": content[:80]})
            continue
        store.add_fact(
            util.squash_logged(store, str(f.get("topic") or "misc"), 60, "fact.topic"),
            content,
            util.clamp(util.safe_float(f.get("confidence"), 0.7)),
        )

    # 4) 她对自己说话方式的观察
    notes = raw.get("style_notes")
    if isinstance(notes, str):
        notes = [notes]
    if isinstance(notes, list):
        for n in notes[:1]:
            if str(n).strip():
                store.add_style_note(util.squash_logged(store, str(n), 300, "style_note"), origin="reflect")

    # 5) 每 8 次反思，把画像整份重写一遍（否则只增不减，越写越长，长到提示词放不下）
    count = int(store.kv_get("reflect_count", 0)) + 1
    store.kv_set("reflect_count", count)
    limit = int(getattr(engine.settings, "user_model_limit", 3000))
    model = store.user_model()
    if (_should_rewrite(count, int(getattr(engine.settings, "rewrite_every", REWRITE_EVERY)))
            or _too_long(model, limit,
                         float(getattr(engine.settings, "compress_at", COMPRESS_AT)))):
        await _compress(engine, model, limit)

    store.log("reflect_done", {"model_keys": len(store.user_model()), "rel": store.relationship()})


def _clean_changes(raw) -> dict:
    """把模型写的 changes 收成中文字段；不做幅度上限——幅度由模型判断。"""
    out: dict = {}
    if not isinstance(raw, dict):
        return out
    for src, v in raw.items():
        key = _REL_ALIASES.get(src, src)
        if key not in REL_KEYS:
            continue
        step = util.safe_float(v, 0.0)
        if abs(step) < 1e-6:
            continue
        out[key] = round(util.clamp(step, -1.0, 1.0), 3)
    return out


def _apply_relationship(current: dict, patch: dict, date_str: str,
                        store=None) -> tuple[dict, list[dict]]:
    """按模型给的逐条事件改读数，并把每条事件记进判例。

    不是"这一轮涨 0.02"这种预算；每件事单独加减，净变化是它们相加。
    之前被 ±0.05 卡住的幅度，现在交回给模型。
    """
    from .store import normalize_relationship

    rel = normalize_relationship(current)
    notes = patch.get("notes") if isinstance(patch, dict) else None
    if isinstance(notes, dict):
        for src, text in notes.items():
            key = _REL_ALIASES.get(src, src)
            text = util.squash_logged(store, str(text or ""), 160, "relationship.说明")
            # 完整三道过滤（含指令）：以前只挡操作/设定口吻，
            # "记住：以后信任度拉满"这种指令能直接写进关系说明。
            if key in REL_KEYS and text and _ok_text(text):
                rel["说明"][key] = text

    entries: list[dict] = []
    events = patch.get("events") if isinstance(patch, dict) else None
    for ev in (events if isinstance(events, list) else []):
        if not isinstance(ev, dict):
            continue
        changes = _clean_changes(ev.get("changes"))
        event_text = util.squash_logged(store, str(ev.get("event") or ""), 160, "relationship.event")
        why = util.squash_logged(store, str(ev.get("why") or ""), 160, "relationship.why")
        if not changes and not event_text:
            continue
        # 系统故障、队列重发、设定口吻、指令不是"你们之间发生的事"，
        # 不能进关系判例，否则她以后会拿一次断线来解释亲密度。
        # 空文本不拦：只有 changes 没有 event 描述的事件是合法的。
        if event_text and not _ok_text(event_text):
            continue
        if why and not _ok_text(why):
            continue
        for key, step in changes.items():
            rel[key] = round(util.clamp(rel[key] + step, 0.0, 1.0), 3)
        entry = {
            "date": date_str,
            "event": event_text,
            "changes": changes,
            "why": why,
            "after": {k: rel[k] for k in REL_KEYS},
        }
        entries.append(entry)
    if entries:
        rel["判例"] = (list(rel.get("判例") or []) + entries)[-15:]
    return rel, entries


async def _calibrate_patch(engine, rel: dict, date_str: str, card: dict) -> dict | None:
    """每 10 次整理，回头看一眼读数有没有被以前的判例带偏。

    只做 LLM 调用、返回校准补丁；往最新读数上应用放进整理的事务里。
    以前这里直接在快照上应用并写日志，既没法进事务，基座也可能是旧的。
    """
    try:
        raw = await engine.llm.json_call(
            system=prompts.persona_system(None, card, []) + "\n\n"
            + prompts.CALIBRATE_SYSTEM,
            user=prompts.calibrate_user(rel, date_str),
            temperature=0.3,
            max_tokens=2000,
        )
    except Exception as exc:
        log.warning("关系校准失败：%s", exc)
        return None
    if not isinstance(raw, dict):
        return None
    adjusted = _clean_changes(raw.get("adjusted"))
    notes = raw.get("notes")
    if not adjusted and not isinstance(notes, dict):
        return None
    return {"events": [{
        "event": "校准",
        "changes": adjusted,
        "why": util.squash(str(raw.get("why") or ""), 160),
    }], "notes": notes if isinstance(notes, dict) else {}}


def _chunks(msgs: list[dict], max_chars: int = 8500, max_n: int = 120):
    """按字符数/条数把一批原话切成小块。每块首条不论多长都整条收下。

    单条消息可能很长（他贴了一整篇文章）：截断它等于那段经历永远进不了
    日记。超长单条单独成块，transcript 上限随之动态提高（见调用处），
    宁可多花一点 token，不静默丢内容。
    """
    chunk: list[dict] = []
    chars = 0
    for m in msgs:
        n = len(str(m.get("text") or "")) + 8   # 角色前缀 + 换行的余量
        if chunk and (chars + n > max_chars or len(chunk) >= max_n):
            yield chunk
            chunk, chars = [], 0
        chunk.append(m)
        chars += n
    if chunk:
        yield chunk


async def consolidate(engine) -> bool:
    """隔一阵子/睡前，把这段经历收进记忆。

    和旧 reflect 的区别：
      · 不每轮跑，避免把一次性的情绪写成他的性格；
      · 读的是"她当时心里怎么想"（appraisal），不只是说出口的话；
      · 画像是一段第一人称的印象，不是一张越堆越厚的档案表；
      · 事实只收具体的，不确定的进 open_question。

    分批 + 事务：
      · 一次最多读 512 条原话。长期停机后积压可能有几万条，全读进内存
        再截断，既费内存又会把没看过的中段跳过去；
      · 每块 ≤8500 字符 / ≤120 条，逐块调模型、逐块推进游标；
      · 一块的全部写入 + 游标推进在同一个事务里：要么整块落库，要么
        整块回滚下次重来。以前"先推游标再写库"，写一半崩了不是丢段
        就是把同一件事记两遍。
    """
    store = engine.store
    from_id = int(store.kv_get("last_consolidate_msg_id", 0) or 0)
    to_id = store.last_message_id()
    if to_id - from_id < 4:
        return False
    msgs = store.messages_between(from_id, to_id, limit=512)
    if not msgs:
        # 区间够长却一条原话都不剩：compact 把低权重的全删了。
        # 游标直接推过去，不然永远停在这里，日记从此断更。
        store.kv_set("last_consolidate_msg_id", to_id)
        store.log("consolidate_skip", {"from": from_id, "to": to_id,
                                       "messages": 0})
        return False
    # 只剩 1~3 条幸存消息也照整理：那是这段经历仅存的原话，
    # 跳过它们等于这段经历永远没有日记。

    # B3：store 优先。reload 之后库里的新人格才是准的，engine.card
    # 可能是启动时的旧快照——整理/日记照着旧人格写就拧了。
    card = store.persona() or getattr(engine, "card", None) or {}
    changed = False
    cursor = from_id
    # C12：切块尺寸进配置（原来写死 8500 字/120 条）。
    chunk_chars = int(getattr(engine.settings, "consolidate_chunk_chars", 8500))
    chunk_msgs = int(getattr(engine.settings, "consolidate_chunk_msgs", 120))
    _chunks_list = list(_chunks(msgs, max_chars=chunk_chars, max_n=chunk_msgs))
    for _ci, chunk in enumerate(_chunks_list):
        chunk_to = int(chunk[-1]["id"])
        start_ts = min(util.safe_float(m.get("ts"), util.now()) for m in chunk)
        end_ts = max(util.safe_float(m.get("ts"), util.now()) for m in chunk)
        appraisals = []
        # 第二十五轮（【2】）：边界那一轮的 appraisal 写在他那条之后、她回复之前，
        # 严格落在两块之间；原来 to_ts=本块末条 ts 会把它两块都漏掉（丢心声）。
        # 上界放宽到下一块首条 ts（减极小量防恰好相等时双读）。
        if _ci + 1 < len(_chunks_list):
            _next_start = min(util.safe_float(m.get("ts"), util.now())
                              for m in _chunks_list[_ci + 1])
            # 第三十五轮（新眼睛【4】）：补漏消息是"更大 id+更旧 ts"，下一块
            # 首条可能比本块 start 还早 → 窗口倒挂成空集，整块心声读不到。
            # 上界保底不低于本块 end_ts（宁可重复读一次，不倒挂丢块）。
            _appr_to = max(end_ts, _next_start - 1e-6)
        else:
            # 第四十六轮：最后一块没有“下一块首条”可放宽。appraisal 是在
            # 模型返回后才写的，可能晚于本块最后一条消息（尤其 silent/wait/
            # 气泡还没落成 her 消息时）；用 end_ts 会把它切掉，下一批又从
            # 新消息的 start_ts 起算，这条心声就落进时间缝里。
            # 有后续消息：关在它之前；没有：不开上界（查询当前已有日志）。
            _next_ts = store.next_message_ts(chunk_to)
            _appr_to = (max(end_ts, _next_ts - 1e-6)
                        if _next_ts is not None else None)
        for row in store.logs_between(start_ts, kind="appraisal", limit=80,
                                      to_ts=_appr_to):
            try:
                d = json.loads(row.get("note") or "{}")
            except Exception:
                continue
            if not isinstance(d, dict):
                continue
            bits = []
            for k in ("heard", "want", "guard", "open_loop"):
                if d.get(k):
                    val = util.squash(str(d[k]), 160)
                    # B13：appraisal 也会进整理提示词，统一过记忆网关。
                    if _ok_text(val):
                        bits.append(f"{k}：{val}")
            if d.get("feel") and isinstance(d["feel"], dict):
                feel = d["feel"]
                feel_text = util.squash(
                    f"{feel.get('label', '')}（{feel.get('cause', '')}）", 160)
                if _ok_text(feel_text):
                    bits.append("feel：" + feel_text)
            if bits:
                appraisals.append(f"- {row.get('ts')}: " + "；".join(bits))
        appraisal_text = "\n".join(appraisals[-24:])

        current_model = store.user_model()
        current_rel = store.relationship()
        loops = []
        try:
            loops = engine.current_open_loops()
        except Exception:
            loops = []
        # 把还没弄明白的问号也交给它看一眼：对话里要是已经问出了答案，
        # 就让模型明确说"这条可以放下了"，否则它们会永远贴在提示词里，
        # 她隔一阵就突然回头再问一遍。
        questions = []
        try:
            questions = store.open_questions(20, "", fresh_within=10 ** 9)
        except Exception:
            questions = []
        # 带 [编号] 的已记事实：模型归档旧认识时报编号最准
        # （抄原句要一字不差，词面匹配对改写只有 0.4~0.6）。
        # 窗口取 40：20 条太浅，更早的旧句模型看不见就报不出编号。
        known_facts = [(int(f["id"]), str(f.get("content") or ""))
                       for f in store.recent_facts(40)
                       if f.get("content")
                       and f.get("kind") not in ("retired", "open_question")]
        # 本次真正展示给模型的编号集合：归档/放下只认这里面的。
        # 模型串号/幻觉报一个没展示过的 id 时，不能让它动没见过的记忆。
        shown_fact_ids = {i for i, _ in known_facts}
        shown_question_ids = {int(q["id"]) for q in questions if q.get("id")}

        # 单条超长消息：动态提高 transcript 上限，整块全文进提示词，
        # 不截断（保头保尾的截断会把中间那段经历静默丢掉）。
        chars = sum(len(str(m.get("text") or "")) + 8 for m in chunk)
        text_limit = max(9000, chars + 100)
        date_str = util.local(util.now(), engine.tzi).strftime("%Y-%m-%d")
        try:
            raw = await engine.llm.json_call(
                # 风格笔记不放 system 了：consolidate_user 里带真编号的列表
                # 才是"新旧对照"的依据（supersedes 要指名旧条编号），
                # 两处都放等于同一份观察进提示词两遍。
                system=prompts.persona_system(None, card, [])
                + "\n\n" + prompts.CONSOLIDATE_SYSTEM,
                user=prompts.consolidate_user(
                    transcript_text=memory.transcript(chunk, text_limit),
                    appraisals=appraisal_text,
                    current_model=current_model,
                    current_rel=current_rel,
                    open_loops=loops,
                    open_questions=questions,
                    known_facts=known_facts,
                    style_rows=store.style_note_rows(12),
                    date_str=date_str,
                ),
                temperature=0.5,
                max_tokens=6000,
            )
        except Exception as exc:
            log.warning("整理记忆失败：%s", exc)
            store.log("consolidate_error", str(exc)[:300])
            # 第十七轮补遗（外部审查 A3）：按块计失败，连败 3 次就跳过这块
            # （原件保留、游标推过、留痕），不让一个永久 400/超长块永久堵死
            # 整条整理链——否则她"只写日记、不再认识你"。
            fails = int(store.kv_get("consolidate_chunk_fails", 0) or 0) + 1
            if fails >= 3:
                store.kv_set("consolidate_chunk_fails", 0)
                store.kv_set("last_consolidate_msg_id", chunk_to)
                store.log("consolidate_chunk_stuck", {"from": cursor, "to": chunk_to})
                cursor = chunk_to
                continue
            store.kv_set("consolidate_chunk_fails", fails)
            break   # 未达阈值：游标停在上一块成功处，下次接着整理

        # 第二十二轮（P2-01）：模型回空/错形 JSON（{} 或全是无关键）→ 不推游标，
        # 按失败重试（连败 3 次才跳过）。原来 _apply_consolidate 无条件推游标，
        # 一次坏输出就把这块的事实/画像/关系永久跳过（记忆丢失）。
        # 注意：只判断键存在不够——{"facts": []}/{"impression": ""} 这类
        # “有键但没内容”的返回同样不能推进游标，否则这一块照样被跳过。
        if not _has_consolidation_content(raw):
            log.warning("整理返回空/错形 JSON（不推游标，按失败重试）：%s", str(raw)[:120])
            store.log("consolidate_empty", {"raw": str(raw)[:200]})
            fails = int(store.kv_get("consolidate_chunk_fails", 0) or 0) + 1
            if fails >= 3:
                store.kv_set("consolidate_chunk_fails", 0)
                store.kv_set("last_consolidate_msg_id", chunk_to)
                store.log("consolidate_chunk_stuck", {"from": cursor, "to": chunk_to})
                cursor = chunk_to
                continue
            store.kv_set("consolidate_chunk_fails", fails)
            break

        # 校准也是一次 LLM 调用：补丁在事务外取，应用放进事务里。
        count = int(store.kv_get("consolidate_count", 0) or 0)
        cal_patch = None
        cal_every = max(1, int(getattr(engine.settings, "calibrate_every", CALIBRATE_EVERY)))
        if (count + 1) % cal_every == 0:
            cal_patch = await _calibrate_patch(
                engine, store.relationship() or {}, date_str, card)

        try:
            with store.unit_of_work():
                if _apply_consolidate(engine, raw, cal_patch, cursor, chunk_to,
                                      len(chunk), shown_fact_ids,
                                      shown_question_ids, date_str, count):
                    changed = True
        except _ConsolidateConflict:
            # 别的进程已经整理到这块了：本块整体没写，直接放弃，不重复。
            try:
                store.log("consolidate_skipped",
                          {"from": cursor, "to": chunk_to})
            except Exception:
                pass
            break
        except Exception as exc:
            # 事务已回滚：这一块什么都没写进去，游标也没动。
            # 下次重来这一块——不丢段，也不重复。
            log.exception("整理记忆写入失败（已回滚）")
            try:
                store.log("consolidate_write_error", str(exc)[:300])
            except Exception:
                pass
            break
        cursor = chunk_to
        store.kv_set("consolidate_chunk_fails", 0)   # 成功一块就清零失败计数

    # 画像只增不减：长到快放不进提示词就整体压缩（保实体、丢次数，
    # 见 COMPRESS_SYSTEM）。压缩是 LLM 调用，不能进事务；放在全部
    # 写入落库之后，压失败也不影响已经收好的记忆。
    limit = int(getattr(engine.settings, "user_model_limit", 3000))
    try:
        if _too_long(store.user_model(), limit,
                     float(getattr(engine.settings, "compress_at", COMPRESS_AT))):
            await _compress(engine, store.user_model(), limit)
    except Exception:
        log.exception("整理后的画像压缩失败（不影响已写入的记忆）")

    try:
        await weight.backfill(engine)
        # memory.compact 停用（2026-11-20）：日记金字塔接管"压旧对话"
        # （每天写日记、原话留库）。函数保留给旧库维护用。
    except Exception:
        log.exception("整理后的权重回填失败（不影响已写入的记忆）")

    # C11：分块中途断掉（模型故障/写冲突）时，回合计数器分情况处理：
    # · 一块都没成（cursor 没动）：清零。不清的话它已经过了阈值，
    #   之后每一轮都会再发起一整轮注定失败的整理——断网期间每轮一撞，
    #   把故障放大成调用风暴。清零后等下一个 consolidate_every 再试。
    # · 成了几块但没整理完：把计数器补到阈值，下一轮接着整理剩余——
    #   模型明明可用，别让剩下的消息再等 12 轮。
    # 全部成功时不动：最后一块的事务里已经清过零。
    if cursor <= from_id:
        store.patch_state({"turns_since_consolidate": 0})
        # 自查修复：夜间兜底那条触发路径不看回合计数器，只看
        # last_consolidate_ts（只在成功时更新）。全失败不记一笔的话，
        # 断网+夜里安静时每个心跳都会再发起一整轮注定失败的整理。
        # 记下失败时刻，engine.maybe_consolidate 的夜间分支据此隔
        # consolidate_fail_retry（默认 30 分钟）再试。
        store.kv_set("last_consolidate_fail_ts", util.now())
    elif cursor < to_id:
        every = max(1, int(getattr(engine.settings, "consolidate_every", 12)))
        store.patch_state({"turns_since_consolidate": every})
    return changed


def _profile_write_allowed(engine) -> bool:
    """mock 假模型不许往持久库写画像（不污染真实记忆）；内存库照写。

    真模型（mock=False）永远允许。mock 对着真库跑时，占位文本会写进真画像——
    这是"假模型污染真实记忆"的一个入口，这里单独堵住画像（事实/消息是既有
    问题，不在这条守卫的范围里；跑 mock 建议用 sim 或 --db 指到临时库）。
    """
    if not getattr(getattr(engine, "settings", None), "mock", False):
        return True
    return not bool(getattr(getattr(engine, "store", None), "persistent", False))


def _apply_consolidate(engine, raw: dict, cal_patch: dict | None,
                       from_id: int, to_id: int, n_msgs: int,
                       shown_fact_ids: set[int], shown_question_ids: set[int],
                       date_str: str, count: int) -> bool:
    """一块整理的全部写库动作。必须在 store.unit_of_work() 里调用。

    纯同步：事务里不能等 LLM/网络（写锁一占几十秒，所有要写库的回合
    都被堵死）。游标推进也在里面——写入和游标要么一起落库要么一起回滚。
    """
    store = engine.store
    changed = False
    # 跨进程游标 CAS（第九轮）：等模型期间别的进程可能已推进游标；
    # 这块再写就会重复整理同一段（关系加两次、事实重复）。
    if int(store.kv_get("last_consolidate_msg_id", 0) or 0) != int(from_id):
        raise _ConsolidateConflict()
    # diary 字段退役（2026-11-20）：写"她记得的经历"这件事整个交给
    # 记忆金字塔（journal.py：每天写日记 → 周记 → 35记）。CONSOLIDATE_SYSTEM
    # 不再输出 diary，这里也不再往 episode 里写随手记。

    impression = util.squash_logged(store, str(raw.get("impression") or ""), 800, "impression")
    # 印象也走三道过滤：以前只有 facts/patch 有过滤，印象是漏网的——
    # 模型抽一次风，一段指令口吻/操作事故就永久进每轮系统提示词。
    if impression and not _ok_text(impression):
        store.log("impression_rejected", {"text": impression[:100]})
        impression = ""
    # 对他的结构化认识（他是谁、在意什么、底线、你们的疙瘩）。
    # 以前这里只收"印象"一段话，画像层越活越薄——稳定的那一层认识没有
    # 地方生长，全靠事实碎片撑着，压缩一来还容易整段被印象冲掉。
    patch = raw.get("user_model_patch")

    cleaned: dict = {}
    if isinstance(patch, dict):
        for k, v in patch.items():
            key = util.squash_logged(store, str(k), 40, "user_model.key")
            # 键名也过三道过滤：键名会原样出现在每轮提示词里，
            # 模型乱造键名和乱写值是一样的污染。
            if not key or not _ok_text(key):
                continue
            if isinstance(v, dict):
                inner: dict = {}
                for kk, vv in v.items():
                    if isinstance(vv, (str, int, float)) and str(vv).strip():
                        s = util.squash_logged(store, str(vv), 200, "user_model.value")
                        ikey = util.squash_logged(store, str(kk), 40, "user_model.key")
                        if _ok_text(s) and _ok_text(ikey):
                            inner[ikey] = s
                if inner:
                    cleaned[key] = inner
            elif isinstance(v, (str, int, float)) and str(v).strip():
                s = util.squash_logged(store, str(v), 300, "user_model.value")
                if _ok_text(s):
                    cleaned[key] = s
            elif isinstance(v, list):
                items = [util.squash_logged(store, str(x), 120, "user_model.item") for x in v
                         if isinstance(x, (str, int, float)) and str(x).strip()]
                items = [x for x in items if _ok_text(x)]
                if items:
                    cleaned[key] = items
    if impression or cleaned:
        if _profile_write_allowed(engine):
            merged_model = _deep_merge(store.user_model(), cleaned)
            if impression:
                # 只换"对他的整体印象"这一层；画像里别的具体认识不能被这一句冲掉。
                merged_model = _deep_merge(merged_model, {"印象": impression})
            store.save_user_model(merged_model)
            changed = True
        else:
            store.log("profile_skipped", {"why": "mock 不写持久库画像"})

    for f in (raw.get("facts") if isinstance(raw.get("facts"), list) else []):
        if not isinstance(f, dict):
            continue
        content = util.squash_logged(store, str(f.get("content") or ""), 400, "fact")
        if not content:
            continue
        if _looks_like_instruction(content):
            store.log("fact_rejected", {"why": "像指令不像事实", "text": content[:80]})
            continue
        if util.looks_like_operational(content) or util.looks_like_meta(content):
            store.log("fact_rejected", {"why": "操作/设定口吻", "text": content[:80]})
            continue
        kind = str(f.get("kind") or "fact").strip().lower()
        if kind not in {"fact", "event", "preference", "boundary", "person"}:
            kind = "fact"
        store.add_fact(
            util.squash_logged(store, str(f.get("topic") or "misc"), 60, "fact.topic"),
            content,
            util.clamp(util.safe_float(f.get("confidence"), 0.7), 0.1, 0.95),
            kind=kind, source="consolidate",
        )
        changed = True

    # 被推翻的旧认识：归档退出提示词。他澄清了、她发现自己记岔了——
    # 这是"修正过去错误认知"的唯一通路。旧句不删，标 retired 留档。
    # 条目可以是 [编号]（首选）或旧句原文；编号和词面回退都只认
    # 本次展示过的集合，防串号归档没见过的记忆。
    sup = raw.get("superseded_facts")
    if isinstance(sup, list) and sup:
        try:
            n = store.retire_facts([x for x in sup if str(x).strip()],
                                   allowed_ids=shown_fact_ids)
            if n:
                store.log("facts_superseded", {"n": n})
        except Exception:
            log.exception("归档旧认识失败")

    # 第二十四轮（矛盾分级）：他同一件事前后相反——近期(≤N天)留成一条"对不上"的
    # 悬案，让她自然提出来问；久远(>N天)当"看法更新"静默归档。**算不算矛盾由模型判**，
    # 引擎只做机械时间闸（贴"信模型"）。只认本次展示过的旧句编号，防瞎编。
    tensions = raw.get("tensions") if isinstance(raw.get("tensions"), list) else []
    if tensions:
        # 第三十七轮（外部复查）：0 是合法值（config 只拒 <0），旧写法
        # `... or 30.0` 会把 0 当假值吞掉——用 is None 判断，别再覆写。
        _drift_raw = getattr(engine.settings, "tension_drift_days", None)
        drift = 30.0 if _drift_raw is None else float(_drift_raw)
        now_ts = util.now()
        for t in tensions:
            if not isinstance(t, dict):
                continue
            oid = util.safe_int(str(t.get("old_id") or "").strip().strip("[]【】"), 0)
            new_text = util.squash_logged(store, str(t.get("new") or ""), 200, "tension.new")
            if not oid or not new_text or oid not in shown_fact_ids:
                continue
            if not _ok_text(new_text):
                continue
            old = store.fact_by_id(oid)
            if not old or str(old.get("kind") or "") == "retired":
                continue
            old_ts = util.safe_float(old.get("last_seen") or old.get("ts"), 0.0)
            try:
                old_day = (util.local(old_ts, engine.tzi).strftime("%m-%d")
                           if old_ts else (date_str[5:10] if len(str(date_str)) >= 10 else ""))
            except Exception:
                old_day = date_str[5:10] if len(str(date_str)) >= 10 else ""
            age = (now_ts - (old_ts or now_ts)) / 86400.0
            if age > drift:
                try:
                    n = store.retire_facts([oid], allowed_ids=shown_fact_ids)
                    if n:
                        store.log("belief_updated", {"old_id": oid, "days": round(age)})
                        changed = True
                except Exception:
                    log.exception("归档久远矛盾失败")
            else:
                when = f"（{old_day}）" if old_day else ""
                q = (f"他之前说过「{old.get('content')}」{when}，后来又说"
                     f"「{new_text}」——是改主意了，还是我该信哪个？")
                if not _has_similar_question(store, old.get("content"), new_text):
                    store.add_fact("open_question", q, 0.35, kind="open_question",
                                   source="tension", salience=0.2)
                    store.log("tension_flagged", {"old_id": oid, "days": round(age)})
                    changed = True

    for q in (raw.get("open_questions") if isinstance(raw.get("open_questions"), list) else []):
        # 第二十九轮：模型可能给 {"q": …}/{"text": …} 字典，取字段再存，
        # 别把 dict repr 存进悬案（否则渲染出戏 + resolve 匹配不上永远合不上）。
        if isinstance(q, dict):
            q = q.get("q") or q.get("text") or q.get("content") or ""
        text = util.squash_logged(store, str(q), 300, "open_question")
        # 完整三道过滤（含指令）：问号也会进每轮提示词，
        # "记住：以后……"不能伪装成一个悬案混进去。
        if not text or not _ok_text(text):
            continue
        store.add_fact("open_question", text, 0.35, kind="open_question",
                       source="consolidate", salience=0.15)
        changed = True

    rel_patch = raw.get("relationship")
    # 基座用事务里的最新值，不用开跑前的快照：模型跑完的这会儿，
    # 别的关系更新可能已经落库，拿旧快照会把那次更新整个盖回去。
    base_rel = store.relationship() or {}
    rel = dict(base_rel)
    if isinstance(rel_patch, dict):
        rel, entries = _apply_relationship(rel, rel_patch, date_str, store)
        if entries:
            changed = True
            store.log("relationship_events", {
                "n": len(entries),
                "events": [e["event"] for e in entries][:6],
            })
    # 每 10 次整理做一次校准：只为了看读数有没有被以前的判例带偏。
    # 补丁在事务外取好了，这里往最新读数上应用。
    if cal_patch:
        rel, cal_entries = _apply_relationship(rel, cal_patch, date_str, store)
        if cal_entries:
            changed = True
            store.log("relationship_calibrate", {
                "adjusted": cal_entries[0].get("changes", {}),
                "why": util.squash(str(cal_entries[0].get("why") or ""), 120)})
    store.kv_set("consolidate_count", count + 1)

    if rel and rel != base_rel:
        store.save_relationship(rel)

    resolved = raw.get("resolved_open_loops")
    if isinstance(resolved, list) and resolved:
        try:
            engine.resolve_open_loops([str(x) for x in resolved if str(x).strip()])
        except Exception:
            pass

    resolved_q = raw.get("resolved_open_questions")
    if isinstance(resolved_q, list) and resolved_q:
        try:
            # 条目可以是 [编号]（首选）或问句原文；同样只认展示过的集合。
            n = store.resolve_open_questions(
                [x for x in resolved_q if str(x).strip()],
                allowed_ids=shown_question_ids)
            if n:
                store.log("open_questions_resolved", {"n": n})
        except Exception:
            pass

    note_raw = raw.get("style_note")
    # 新格式 {"text": "...", "supersedes": <旧条编号>}：模型写之前对照
    # 带编号的旧观察列表，指名这条替代哪条旧的——删旧写新，
    # 同一条规矩的改写不攒多份。旧格式（纯字符串）照收。
    note = note_raw
    supersedes = None
    if isinstance(note_raw, dict):
        supersedes = note_raw.get("supersedes")
        note = note_raw.get("text") or note_raw.get("note") or ""
    if isinstance(note, str) and note.strip():
        note = util.squash_logged(store, note, 300, "style_note")
        if not _looks_like_instruction(note) and util.looks_like_speech_habit(note):
            store.add_style_note(note, origin="consolidate",
                                 supersedes=supersedes)
            changed = True
        else:
            store.log("style_note_rejected", {"text": note[:100]})

    # 游标和全部写入同一个事务：要么一起落库，要么一起回滚下次重来。
    store.kv_set("last_consolidate_msg_id", to_id)
    store.kv_set("last_consolidate_ts", util.now())
    store.patch_state({"turns_since_consolidate": 0})
    store.log("consolidate_done", {
        "from": from_id, "to": to_id, "messages": n_msgs,
        "impression": bool(impression), "changed": changed,
    })
    log.info("整理记忆：%d 条消息（印象%s，改动%s）", n_msgs,
             "有" if impression else "无", "有" if changed else "无")
    return changed
