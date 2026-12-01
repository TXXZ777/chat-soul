"""人格：她是固定的那个人。

优先级
------
1. `persona.json`（如果存在）—— 这就是她，永远不随机。
   引擎不会重新生成、不会"换一个人"，改这个文件才会变。
2. 数据库里已有的卡（第一次跑过之后）。
3. 都没有，才请模型造一个，并把结果写回 `persona.json` 固化。

所以：同一个 `persona.json`，跑一百次都是同一个人。
"""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path

from . import prompts
from .util import squash

log = logging.getLogger("engine.persona")

ROOT = Path(__file__).resolve().parent.parent


def _normalize(raw: dict) -> dict:
    card = dict(raw)
    if not str(card.get("name") or "").strip():
        card["name"] = "她"
    card["name"] = str(card["name"]).strip()[:24]
    # 只做结构兜底，不补任何"性格内容"
    for key in ("self", "voice", "one_line"):
        card[key] = squash(str(card.get(key) or ""), 4000)
    if not isinstance(card.get("tastes"), dict):
        card["tastes"] = {}
    if not isinstance(card.get("edges"), dict):
        card["edges"] = {}
    if isinstance(card.get("rules"), str):
        card["rules"] = [card["rules"]]
    if not isinstance(card.get("rules"), list):
        card["rules"] = []
    return card


def card_path(settings) -> Path:
    name = str(getattr(settings, "persona_json", "persona.json") or "persona.json")
    p = Path(name)
    return p if p.is_absolute() else (ROOT / p)


def read_fixed(settings) -> dict | None:
    """读固定人格文件。读不到或坏掉就返回 None（不抛异常，不阻断启动）。"""
    path = card_path(settings)
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except Exception as exc:
        log.warning("persona.json 读不了：%s", exc)
        return None
    if not isinstance(data, dict) or not str(data.get("name") or "").strip():
        log.warning("persona.json 结构不对，忽略")
        return None
    return _normalize(data)


def _looks_valid(card: dict) -> bool:
    """这份生成出来的人格值不值得固化。

    防的是最伤的一种坏结果：模型返回垃圾（或者根本没 key、走了 mock），
    _normalize 把它兜成 name="她"、self="" —— 然后 save_persona + write_fixed
    把这张空白卡永久写进 persona.json，而 persona.json 永远盖过 persona.md。

    判据刻意放松：**只要有名字、有自述的两三句话就算数**。
    以前要求 self>=80 字、voice>=20 字 —— 你要是故意让模型写一个"话很少的人"，
    会被自己这张卡拒掉（RuntimeError），而那不是坏输出，是你想要的人。
    """
    name = str(card.get("name") or "").strip()
    self_text = str(card.get("self") or "").strip()
    if not name or name == "她":         # "她"是 _normalize 的兜底值
        return False
    if len(self_text) < 4:               # 连一句话都没有 —— 空卡 / 垃圾
        return False
    return True


def write_fixed(settings, card: dict) -> None:
    path = card_path(settings)
    try:
        # 第十七轮补遗（C21/B18）：原子写——先写临时文件再 os.replace，避免
        # 写入中途断电/崩溃留下半截 persona.json（固定人格是最高优先级）。
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(json.dumps(card, ensure_ascii=False, indent=1) + "\n",
                       encoding="utf-8")
        os.replace(tmp, path)
        log.info("人格已固化到 %s", path.name)
    except Exception as exc:
        log.warning("写 persona.json 失败：%s", exc)


async def ensure(llm, store, seed: str = "", hint: str = "", force: bool = False,
                 settings=None) -> dict:
    """返回她。固定文件优先，绝不因为"重新跑一次"就换人。"""
    fixed = read_fixed(settings) if settings is not None else None
    if fixed is not None:
        current = store.persona()
        if force or current != fixed:
            store.save_persona(fixed, version=int(fixed.get("version") or 2))
            store.log("persona", f"载入固定人格：{fixed.get('name')}")
        return fixed

    if not force:
        existing = store.persona()
        if existing:
            return existing

    # persona.json 在、但读不了/结构不对：不许自作主张生成新人覆盖它。
    # "换人"必须是用户亲手删文件这个动作，不能是坏运气——静默覆盖等于
    # 她悄悄变成另一个人，原卡（可能还能修）也永远没了。
    # 【收紧 2026-11-17】force 也不豁免这条（reset 时 force=True 也一样）。
    if settings is not None and card_path(settings).exists():
        raise RuntimeError(
            f"persona.json 存在但读不了或结构不对：{card_path(settings)}\n"
            "  不会自动生成新人覆盖它——那等于她悄悄换了一个人。\n"
            "  处理方式二选一：\n"
            "    ① 修好这个文件（或从备份恢复），重跑；\n"
            "    ② 确认要重新造人：删掉这个文件，再跑 python run.py init")

    log.info("没有 persona.json，正在生成一个人……")
    raw = await llm.json_call(
        system=prompts.GENESIS_SYSTEM,
        user=prompts.genesis_user(seed, hint),
        temperature=1.05,
        max_tokens=5000,
    )
    for wrapper in ("card", "persona", "character", "data"):
        inner = raw.get(wrapper)
        if isinstance(inner, dict) and (inner.get("name") or inner.get("self")):
            raw = inner
            break

    card = _normalize(raw)

    # 假模型生成的东西不落库、也不落文件：落库之后 ensure 会一直吃
    # 库里的那张卡（if existing: return existing），填上 key 重启也换不回真人，
    # 除非用户自己想到 python run.py reset。
    if settings is not None and getattr(settings, "mock", False):
        store.log("persona", "mock 生成（不落库、不写文件）")
        log.warning("现在是离线假模型：这张人格不会保存，填上 key 重启会重新生成")
        return card

    if not _looks_valid(card):
        store.log("persona_rejected", {
            "why": "生成结果不像一份完整人格",
            "name": card.get("name"),
            "self_len": len(str(card.get("self") or "")),
            "raw": str(raw)[:300],
        })
        raise RuntimeError(
            "人格生成失败：模型返回的不像一份完整设定"
            f"（名字={card.get('name')!r}，自述 {len(str(card.get('self') or ''))} 字）。\n"
            "  大概率是 key 没填好、或者模型返回了报错文本。\n"
            "  修好之后重跑：python run.py init"
        )

    store.save_persona(card)
    store.log("persona", f"生成人格：{card.get('name')}")
    if settings is not None:
        write_fixed(settings, card)
    return card


def summary_line(card: dict) -> str:
    return f"{card.get('name', '她')}｜{squash(str(card.get('one_line') or ''), 60)}"
