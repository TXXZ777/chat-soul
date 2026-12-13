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
import sys
import uuid
from pathlib import Path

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
    """读固定人格文件；结构和有效性均使用统一的人格校验。"""
    path = card_path(settings)
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        return None
    except Exception as exc:
        log.warning("persona.json 读不了：%s", exc)
        return None
    if not _looks_valid(data):
        log.warning("%s 人格不完整，忽略", path)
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
    if not isinstance(card, dict) or not all(isinstance(card.get(k), str) for k in ('name', 'self')):
        return False
    version = str(card.get('version', 2))
    if not version.isdecimal() or len(version) > 9:
        return False
    name = card['name'].strip()
    self_text = squash(card['self'], 4000)
    if not name or name == "她":         # "她"是 _normalize 的兜底值
        return False
    if len(self_text) < 4:               # 连一句话都没有 —— 空卡 / 垃圾
        return False
    return True


def write_fixed(settings, card: dict) -> bool:
    path = card_path(settings)
    if not _looks_valid(card):
        return False
    tmp = None
    try:
        # 第十七轮补遗（C21/B18）：原子写——先写临时文件再 os.replace，避免
        # 写入中途断电/崩溃留下半截 persona.json（固定人格是最高优先级）。
        candidate = path.with_name(f'.{uuid.uuid4().hex}.tmp')
        with candidate.open('x', encoding='utf-8') as f:
            tmp = candidate
            json.dump(card, f, ensure_ascii=False, indent=1)
            f.write('\n')
        os.replace(tmp, path)
        log.info("人格已固化到 %s", path.name)
        return True
    except Exception as exc:
        log.warning("写 %s 失败：%s", path, exc)
        if tmp is not None:
            try:
                tmp.unlink(missing_ok=True)
            except OSError as err:
                log.warning("人格临时文件未清理：%s", err)
        return False


def missing(settings) -> bool:
    """只有确认不存在才允许生成，读权限不足或断链都按已有文件处理。"""
    try:
        card_path(settings).lstat()
    except FileNotFoundError:
        return True
    except OSError:
        pass
    return False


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
            if settings is not None and not missing(settings):
                print(f"[!] {card_path(settings)} 不可用，沿用数据库人格，原文件已保留。", file=sys.stderr)
            return existing
        if store.has_persona():
            raise RuntimeError("数据库人格损坏，请恢复有效角色卡或使用 init --new 明确换人。")

    # persona.json 在、但读不了/结构不对：不许自作主张生成新人覆盖它。
    if settings is not None and not missing(settings):
        raise RuntimeError(
            f"persona.json 存在但读不了或结构不对：{card_path(settings)}\n"
            "  不会自动生成新人覆盖它——那等于她悄悄换了一个人。\n"
            "  处理方式二选一：\n"
            "    ① 修好这个文件（或从备份恢复），重跑；\n"
            "    ② 确认要重新造人：移走这个文件，再跑 python run.py init --new")

    from . import prompts
    log.info("没有 persona.json，正在生成一个人……")
    raw = await llm.json_call(
        system=prompts.GENESIS_SYSTEM,
        user=prompts.genesis_user(seed, hint),
        temperature=1.05,
        max_tokens=5000,
    )
    if not isinstance(raw, dict):
        raise RuntimeError("人格生成失败，模型没有返回角色卡。")
    for wrapper in ("card", "persona", "character", "data"):
        inner = raw.get(wrapper)
        if isinstance(inner, dict) and (inner.get("name") or inner.get("self")):
            raw = inner
            break

    if not _looks_valid(raw):
        store.log("persona_rejected", {
            "why": "生成结果不像一份完整人格",
            "self_len": len(str(raw.get("self") or "")),
        })
        raise RuntimeError(
            "人格生成失败：模型返回的不像一份完整设定"
            "（请检查名字、自述和版本字段）。\n"
            "  大概率是 key 没填好、或者模型返回了报错文本。\n"
            "  修好之后重跑：python run.py init"
        )

    card = _normalize(raw)
    if settings is not None and getattr(settings, "mock", False):
        log.warning("离线假模型生成的人格不会保存。")
        return card
    if settings is not None and not missing(settings):
        raise RuntimeError("生成期间角色卡文件发生变化，已停止保存。")
    store.save_persona(card, version=int(card.get('version', 2)))
    store.log("persona", f"生成人格：{card.get('name')}")
    if settings is not None and not write_fixed(settings, card):
        print(f"\n[!] 人格仅保存在 {store.path}，写入固定人格文件失败：{card_path(settings)}",
              file=sys.stderr)
        print("    请检查目录权限，保留该数据库并重跑 init 补写角色卡。",
              file=sys.stderr)
    return card


def summary_line(card: dict) -> str:
    return f"{card.get('name', '她')}｜{squash(str(card.get('one_line') or ''), 60)}"
