# -*- coding: utf-8 -*-
"""记忆权重：这一句值不值得留。

只给"摘要排序"用，不进主链路。
误判的代价是多留一句废话，不是她回错话——所以这里宁可粗，也不要慢：
纯正则、零调用、毫秒级。

为什么需要它
------------
以前压缩记忆是"最近 60 条无差别压成一段"。结果：
    · "嗯""哦""哈哈哈" 占了同样的分量；
    · 三个月后只记得流水账，不记得"他爸住院了"。

权重的作用是让摘要优先吸收有信息量的句子，
让"没什么可记"的闲聊自己沉下去——就像人一样。
"""

from __future__ import annotations

import logging
import re
import time

log = logging.getLogger("engine.weight")

# --------------------------------------------------------------------------- #
# 三路信号
# --------------------------------------------------------------------------- #
# 1) 情绪强度：他在动感情，就该被记住
EMO = [
    (r"啊啊+|呜呜+|哇+|天哪|卧槽|我靠|救命|要死|完蛋", 0.30),
    (r"[！!]{1,}", 0.12),
    (r"[？?]{2,}", 0.10),
    (r"\.{3,}|。{2,}|…", 0.10),
    (r"难受|委屈|烦死|崩溃|想哭|哭了|心疼|害怕|慌|焦虑|压力|睡不着", 0.28),
    (r"开心|高兴|太好了|笑死|哈哈+|嘿嘿|爽|棒|喜欢|爱", 0.20),
    (r"生气|火大|讨厌|气死|过分|凭什么", 0.22),
    (r"累|忙|加班|熬夜|通宵|压力大", 0.24),
]

# 2) 他这个人：具体的人、事、时间
PERSON = [
    (r"我爸|我妈|家里|老家|亲戚|生日", 0.26),
    (r"工作|公司|老板|同事|辞职|面试|加班|出差", 0.24),
    (r"考试|成绩|学校|大学|专业|毕业", 0.22),
    (r"生病|住院|医院|体检|发烧|感冒|吃药", 0.24),
    (r"答应|约好|说好|下次|以后|去年|小时候|以前|记得", 0.20),
    (r"你(喜欢|讨厌|害怕|想要|打算|觉得|觉得)", 0.18),
]

# 3) 骨架词：丢了以后她就不认识这个人了。命中就保底。
# 第十四轮（外部审查 B1）：原来裸子串"家/以后"误伤面太大——"大家晚安"
# "我回家了""国家""人家""专家""以后再说"全命中保底 0.55，正好卡在超 2 月
# 清理档阈值（prune_low_old2=0.55，weight<阈值才删）上永不清理，长期 storage
# 被架空。"家"改成家庭语义的双字词（大家/国家/人家/X家 不再命中）；
# "以后"移出骨架词（它本就是 PERSON 里 0.20 的时间信号，不该单独保底）。
PRIORITY = re.compile(
    r"爸|妈|家人|家里|老家|全家|他家|我家|你家|家庭|想家|"
    r"生日|考试|成绩|生病|住院|医院|答应|约好|"
    r"喜欢|讨厌|害怕|梦想|秘密|分手|结婚|孩子"
)

FLOOR = 0.12          # 底噪：再平淡的闲聊也有一点分量，但不多
PRIORITY_FLOOR = 0.55  # 骨架词保底，模型看走眼也不丢


def _len_damp(n: int) -> float:
    """一两个字是敷衍；长消息很少是敷衍。"""
    if n <= 0:
        return 0.0
    if n <= 3:
        return 0.45
    if n <= 6:
        return 0.75
    if n <= 12:
        return 1.0
    return 1.2


def _poke(pats, text: str) -> tuple[float, int]:
    """命中就加分，但收益递减——免得塞满关键词就封顶。"""
    total = 0.0
    hits = 0
    for pat, w in pats:
        if re.search(pat, text):
            hits += 1
            total += w / (1.0 + 0.6 * (hits - 1))
    return total, hits


def score(text: str) -> float:
    """0~1。0.12 是"没什么可记的闲聊"，0.55 以上是"别忘"。"""
    t = (text or "").strip()
    if not t:
        return 0.0

    total = 0.0
    for pats in (EMO, PERSON):
        sub, _ = _poke(pats, t)
        total += sub

    # 长度阻尼连底噪一起压：一句"好"和一个句子，分量不该一样
    w = (total + FLOOR) * _len_damp(len(t))
    if len(t) > 3 and PRIORITY.search(t):
        w = max(w, PRIORITY_FLOOR)
    return round(min(1.0, w), 2)


# --------------------------------------------------------------------------- #
# 让她自己掂量
#
# 为什么是"批量回头打分"，不是"每句实时打分"：
#   · "重要"本来就是个相对判断 —— 单独看"嗯"只能猜，放进 20 句里立刻知道
#     哪一句是重点；
#   · 一次调用打 20 条，比逐条便宜二十倍；
#   · 攒够 8 条才打一次，失败也不影响任何对话，本地分继续顶着。
# 代价是"最多 20 轮后才修正"，而这恰好落在 60 条才压缩的记忆窗口之内。
# --------------------------------------------------------------------------- #
# 带 #task: 标签：EchoLLM（mock）按这个分派假响应，没标签的话
# mock 模式下权重回填会静默空转，而自检用 _FakeLLM 绕过了这里，测不出来。
STARVE_DAYS = 3.0   # 攒不满一批时，最旧的等够这么多天就先称（防复称饿死）

SCORE_SYSTEM = "#task:score\n你在一段聊天记录里挑出哪些句子值得被记住。只输出 JSON，不要解释。"

SCORE_USER = """下面是一段聊天记录，每行开头是编号和说话人。

给每一行打一个"值不值得记住"的分，0 到 1：

  0.1 左右 —— 语气词、寒暄、没什么信息（"嗯""在吗""哈哈哈"）
  0.4 左右 —— 有点内容，但只是日常琐事（吃了什么、天气、几点睡）
  0.7 左右 —— 关于他这个人：工作、家里、情绪、在意的和讨厌的
  0.9 左右 —— 他说过的重话：家人、健康、约定、后悔、秘密

判断标准是"三个月后还该不该记得"，不是"这句话精不精彩"。

只输出：{{"scores": [{{"id": 12, "w": 0.2}}, ...]}}

记录：
{lines}
"""


async def backfill(engine, limit: int = 20, min_batch: int = 8) -> int:
    """让她回头掂量最近这些话的分量。返回改了几条。"""
    store = engine.store
    # 第二十七轮（新眼睛2【2】）：FIFO 批次游标。ASC 最老一批若模型一条都没称到
    # （空 scores/编号全不对），下次还是同一批 → 整条复称链永久钉死。游标让批次
    # 前进（空批也前进），到底回绕从头再试坏批，不替模型猜分。
    cursor = int(store.kv_get("weight_cursor", 0) or 0)
    msgs = store.pending_weight_msgs(limit, after_id=cursor)
    if not msgs and cursor > 0:
        cursor = 0
        store.kv_set("weight_cursor", 0)
        msgs = store.pending_weight_msgs(limit, after_id=0)
    if not msgs:
        return 0
    if len(msgs) < min_batch:
        # 饿死保护（漏洞修复 2026-11-20）：攒不满一批、但最旧的已经等了
        # 3 天，就先称这些。否则低流量时期永远攒不满 8 条、模型永远不复称，
        # prune 只能按本地分清记忆——"她掂量"整个被绕过（删得快称得慢）。
        oldest = min(float(m.get("ts") or 0.0) for m in msgs)
        if time.time() - oldest < STARVE_DAYS * 86400.0:
            return 0            # 还在攒批，本地分继续顶着

    lines = []
    truncated_ids: set[int] = set()
    for m in msgs:
        who = "他" if m.get("role") == "user" else "你"
        # 压平换行（与 memory.transcript 的防伪造处理一致），长消息保头保尾：
        # 以前只给前 80 字，后缀才出现的重要事件（"……其实我爸住院了"）
        # 模型根本看不见，却拿这个片面分数覆盖基于全文的本地权重（B5）。
        body = " ".join(str(m.get("text") or "").split())
        if len(body) > 800:
            truncated_ids.add(int(m["id"]))
            body = body[:300] + " …（中间省略）… " + body[-480:]
        lines.append(f"{m['id']}. {who}：{body}")

    try:
        raw = await engine.llm.json_call(
            system=SCORE_SYSTEM,
            user=SCORE_USER.format(lines="\n".join(lines)),
            temperature=0.2,
            max_tokens=0,   # 不设上限：思考模型自然写完，不撞预算墙→空正文→双倍重试
        )
    except Exception as exc:
        log.warning("权重回填失败：%s", exc)
        return 0

    # 拿到响应就前进游标（哪怕 scores 空/全不对）：坏批留到回绕再试，不钉死整链。
    store.kv_set("weight_cursor", max(int(m["id"]) for m in msgs))
    valid = {int(m["id"]) for m in msgs}
    changed = 0
    raw_scores = (raw or {}).get("scores")
    for item in (raw_scores if isinstance(raw_scores, list) else []):
        if not isinstance(item, dict):
            continue
        try:
            mid = int(item.get("id"))
            w = float(item.get("w"))
        except (TypeError, ValueError):
            continue
        if mid not in valid or not (0.0 <= w <= 1.0):
            continue          # 模型编了个不存在的编号：丢掉，别写坏别人的分
        if mid in truncated_ids:
            # 只看到部分文本时，不允许降低原有的删除保护权重（B5）：
            # 模型没读到的后缀里可能正是该记住的事。取两者较大值。
            old_w = next((float(m.get("weight") or 0.0) for m in msgs
                          if int(m["id"]) == mid), 0.0)
            w = max(old_w, w)
        store.set_weight(mid, w, "ai")
        changed += 1

    if changed:
        log.info("权重回填：%d 条由她重新掂量", changed)
    return changed
