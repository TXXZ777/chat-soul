# -*- coding: utf-8 -*-
"""看图：把一张图变成一段客观描述。

两条路径（B1），产物完全一样——一段客观描述贴回 [图片] 占位符，
随消息落库，之后压缩/日记/回忆看到的都是同一段文字，记忆保留一致：
    · 配了 VISION_MODEL：本地视觉模型转描述。一张 25KB 的图走云端
      多模态要 6~7K tokens；本地 qwen3.5:9b（6.6GB）只要 2~6 秒、
      零成本，描述质量实测基本一样（甚至能读出图里的文字）。
    · 没配：主模型直接看图（describe_main）。主模型须支持图片输入；
      不支持时调用失败，图片保持 [图片] 占位，不影响文字聊天。

为什么描述里不许有情绪：
    她看到这张图会怎么反应，是她自己的事。视觉模型只管"图里有什么"，
    不许替她先决定"这猫好可爱"。

为什么不许猜名字：
    小模型没有可靠的置信度判断（它会把李飞飞认成一位男性，把 OpenAI 的
    结环 logo 说成 Groq）。所以规则定成可机械执行的：图里写着名字才能写名字。
"""

from __future__ import annotations

import asyncio
import base64
import logging

import httpx

log = logging.getLogger("engine.vision")

PROMPT = (
    "你现在是一个看图输出图片内容和素材等的工具，不要带任何自主的情绪和emoji表情。\n\n"
    "把图里的内容说清楚。不要评价，不要猜测。\n\n"
    "【命名规则，最重要】\n"
    "人名、品牌、公司名、logo名、作品名：只有图中直接出现这个名字的文字时，才能写出名字。\n"
    "否则只描述外观，不写任何名字，禁止使用\"疑似\"\"可能是\"\"类似\"\"像是\"\n\n"
    "如果实在不知道说什么可以参考:\n"
    "以下分块输出，每块尽量写细\n"
    "1. 人物：人数、外观性别、大致年龄段、发型、表情、服装颜色与款式、配饰、动作姿态\n"
    "2. 文字：图中所有可读文字，原样照抄\n"
    "3. 物品与标志：形状、颜色、材质、位置\n"
    "4. 场景与构图：背景、光线、色调、视角、景别\n"
    "5. 素材用途：这张图适合用作什么素材"
)

# 单张大小、张数、总预算、来源白名单都不在这里管 —— 那些在
# onebot._attach_image_descriptions 里，因为要在"读取"那一刻就掐断，
# 等字节进到这个模块已经晚了。这里只负责：图已经拿到了，缩一下，问模型。
# 例外是像素上限：文件大小挡不住"30MB 的 20000×15000 全景图"，
# 解码它要几个 GB 内存，必须在 open 之后、解码之前就拒。

# 缩图规则：只缩到模型"看得见"的上限，不再多缩。
#
# 实测 qwen3.5:9b（Ollama）自己会把图缩到最长边约 2400px ——
#   2000px → 3863 tokens
#   2400px → 4115 tokens
#   3000px → 4115 tokens（到顶，再大也一样）
#   4000px → 4115 tokens
# 所以：
#   · 最长边 ≤ 2400 的图不缩。缩了是真的丢细节（1706px 的猫不缩 2329 tokens/422 字，
#     缩到 1078px 只剩 1059 tokens/181 字）。
#   · 超过 2400 才缩到 2400。这样 tokens 和输出跟原图完全一样，
#     但上传从 12MB 降到 3.7MB、快 1 秒。
SHRINK_MAX_SIDE = 2400
SHRINK_QUALITY = 92
# 像素上限：25M 像素（约 5000×5000）足够任何正常照片。
# 超过就拒收（返回 b""）——不能返回原图：那样 base64 照样上传、
# 模型侧照样解码，内存还是会炸。describe 见到空结果直接跳过。
MAX_IMAGE_PIXELS = 25_000_000


def _shrink(raw: bytes) -> bytes:
    """缩小到模型看得见的上限以内。本来就够小、或者缩不了，原样返回。

    像素超限返回 b""（拒收）；其它异常维持原样返回（宁可让模型看一眼
    缩不了的图，也不因为缩图这一步把整张图丢掉）。
    """
    try:
        import io

        from PIL import Image, ImageOps

        with Image.open(io.BytesIO(raw)) as opened:
            # open 是懒加载：这里只读头信息，还没解码。像素检查必须
            # 在 exif_transpose/convert 之前——那些步骤会真的解码。
            w, h = opened.size
            if w * h > MAX_IMAGE_PIXELS:
                log.warning("图片像素过大（%dx%d），拒收", w, h)
                return b""
            # 手机竖着拍的图，文件里通常是横的 + 一个 EXIF 方向标记。
            try:
                src = ImageOps.exif_transpose(opened) or opened
            except Exception:
                src = opened
            if src.mode not in ("RGB", "L"):
                src = src.convert("RGB")

            longest = max(src.size)
            if longest <= SHRINK_MAX_SIDE:
                return raw          # 没超过模型上限，原样给它

            im = src.copy()
        im.thumbnail((SHRINK_MAX_SIDE, SHRINK_MAX_SIDE))
        buf = io.BytesIO()
        im.save(buf, format="JPEG", quality=SHRINK_QUALITY, optimize=True)
        out = buf.getvalue()
        # 压完反而更大就别压（已经压得很狠的图会这样）
        return out if out and len(out) < len(raw) else raw
    except ImportError:
        # Pillow 是正式依赖（requirements 已列，B9）。真缺了不能静默：
        # 不缩图意味着大图原样上传，像素防线也失效。喊一次就好。
        global _PIL_WARNED
        if not _PIL_WARNED:
            _PIL_WARNED = True
            log.warning("没装 Pillow：图片不会缩小、像素防线失效。"
                        "pip install Pillow")
        return raw
    except Exception as exc:
        # 第十五轮（外部审查 A7）：Pillow 解压炸弹（像素远超上限）在 Image.open
        # 阶段就抛 DecompressionBombError，绕过上面的像素检查落到这里。原样
        # 返回会把几亿像素的巨图送进模型→内存暴涨/OOM。按类名拒收（b""）。
        if type(exc).__name__ == "DecompressionBombError":
            log.warning("图片解压后像素过大（解压炸弹），拒收")
            return b""
        return raw


_PIL_WARNED = False


def _shrink_and_encode(raw: bytes) -> tuple[bytes, str]:
    """缩图 + base64（在 to_thread 里跑，B7）。

    Pillow 解码/缩放和 base64 都是 CPU 密集活，放在事件循环线程里
    会把 heartbeat/outbox/QQ 消费一起卡住。
    """
    shrunk = _shrink(raw)
    if not shrunk:
        return b"", ""
    return shrunk, base64.b64encode(shrunk).decode()


async def describe(settings, images: list[bytes]) -> list[str]:
    """把几张图变成几句描述。失败的那张留空串，不抛异常。

    返回列表必须和 images 等长、同序：调用方按下标把描述贴回每一个
    [图片] 占位符。以前失败就跳过、列表变短，前面的图失败时后面的描述
    会整体前移——她对着错误的图说话。
    """
    model = (getattr(settings, "vision_model", "") or "").strip()
    if not model or not images:
        return ["" for _ in images]
    base = (getattr(settings, "vision_base", "") or "http://127.0.0.1:11434").rstrip("/")

    out: list[str] = []
    # 本地视觉模型默认在 127.0.0.1；不能继承系统 HTTP(S)_PROXY，否则
    # “文字聊天正常、看图全超时”。VISION_BASE 若指向公网，用户仍可通过
    # 系统环境显式配置代理（这里只对本地/环回地址关闭）。
    try:
        from urllib.parse import urlparse
        _host = (urlparse(base).hostname or "").lower()
    except Exception:
        _host = ""
    _local = _host in {"127.0.0.1", "localhost", "::1"} or _host.startswith("127.")
    async with httpx.AsyncClient(timeout=60.0, trust_env=not _local) as client:
        for raw in images:
            desc = ""
            if not raw:
                out.append(desc)
                continue
            shrunk, b64 = await asyncio.to_thread(_shrink_and_encode, raw)
            if not shrunk:
                # 像素超限被拒收：不上传，这张留空串占位。
                out.append(desc)
                continue
            if len(shrunk) < len(raw):
                log.debug("图 %.0f KB → %.0f KB", len(raw) / 1024, len(shrunk) / 1024)
            body = {
                "model": model,
                "messages": [{
                    "role": "user",
                    "content": PROMPT,
                    "images": [b64],
                }],
                "stream": False,
                "think": False,
                "options": {
                    "num_predict": 1200,
                    "temperature": 0.3,
                    # 默认 num_ctx=4096 装不下一张大图（2400px 的图就要 4300 tokens），
                    # 会直接 400。8192 够一张 2400px 的图 + 描述。
                    "num_ctx": 8192,
                },
            }
            try:
                resp = await client.post(f"{base}/api/chat", json=body)
                text = ""
                if resp.status_code == 200:
                    text = ((resp.json().get("message") or {}).get("content") or "").strip()
                # B2：think:false 不是所有模型/构建都认——有的直接 400，
                # 有的思考链把正文吃光（200 空正文）。去掉 think 字段
                # 重试一次，让模型按自己的默认来。只重试一次，不循环。
                if "think" in body and (
                        resp.status_code == 400
                        or (resp.status_code == 200 and not text)):
                    body.pop("think")
                    resp = await client.post(f"{base}/api/chat", json=body)
                    if resp.status_code == 200:
                        text = ((resp.json().get("message") or {}).get("content") or "").strip()
                if resp.status_code != 200:
                    log.warning("看图返回 %s：%s", resp.status_code, resp.text[:120])
                elif text:
                    desc = text
            except Exception as exc:
                log.warning("看图失败：%s: %s", type(exc).__name__, exc)
            # 每张图都占一个位置，成功失败都要 append —— 见函数开头的注释
            out.append(desc)
    return out


def _mime(raw: bytes) -> str:
    """按魔数认图片格式（data URL 要用）。认不出就当 jpeg。"""
    if raw.startswith(b"\x89PNG"):
        return "image/png"
    if raw.startswith(b"GIF8"):
        return "image/gif"
    if raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        return "image/webp"
    return "image/jpeg"


async def _main_ollama(client, native: str, model: str, b64: str,
                       keep_alive: str) -> str:
    """主模型是本地 Ollama：走原生 /api/chat 的 images 字段。

    keep_alive 必须跟着主聊天的口径（OllamaLLM.KEEP_ALIVE=8h）：Ollama 每次
    请求都会重设驻留计时，不带这个字段就按默认 5m 算——她看完一张图，
    主模型 5 分钟后就被卸载，下一句聊天要等 40 秒重新加载（自查修复）。
    单张 60s 上限与本地视觉路径同口径，不继承主客户端的 180s。
    """
    body = {
        "model": model,
        "messages": [{"role": "user", "content": PROMPT, "images": [b64]}],
        "stream": False,
        "think": False,
        "keep_alive": keep_alive,
        "options": {"num_predict": 1200, "temperature": 0.3, "num_ctx": 8192},
    }
    resp = await client.post(f"{native}/api/chat", json=body, timeout=60.0)
    text = ""
    if resp.status_code == 200:
        text = ((resp.json().get("message") or {}).get("content") or "").strip()
    # B2 同款兜底：think 字段不被认（400）或正文被思考吃光时，去掉重试一次。
    if resp.status_code == 400 or (resp.status_code == 200 and not text):
        body.pop("think", None)
        resp = await client.post(f"{native}/api/chat", json=body, timeout=60.0)
        if resp.status_code == 200:
            text = ((resp.json().get("message") or {}).get("content") or "").strip()
    if resp.status_code != 200:
        log.warning("主模型看图返回 %s：%s", resp.status_code, resp.text[:120])
    return text


async def _main_openai(llm, client, model: str, b64: str, mime: str) -> str:
    """主模型是 OpenAI 兼容端点：/chat/completions 的多模态 content。"""
    base = str(getattr(llm, "base", "") or "").rstrip("/")
    key = str(getattr(getattr(llm, "settings", None), "api_key", "") or "")
    payload = {
        "model": model,
        "messages": [{"role": "user", "content": [
            {"type": "text", "text": PROMPT},
            {"type": "image_url",
             "image_url": {"url": f"data:{mime};base64,{b64}"}},
        ]}],
        "temperature": 0.3,
        # 第四十一轮（作者要求）：不设 max_tokens——思考型主模型（MiMo）的
        # 思考链算在输出预算里，给 700 会被吃光、正文空（实测 900 也空）。
        "stream": False,
    }
    resp = await client.post(
        f"{base}/chat/completions",
        headers={"Authorization": f"Bearer {key}",
                 "Content-Type": "application/json"},
        json=payload,
        timeout=60.0)
    if resp.status_code != 200:
        log.warning("主模型看图返回 %s：%s", resp.status_code, resp.text[:120])
        return ""
    choices = resp.json().get("choices") or []
    if not choices:
        return ""
    content = (choices[0].get("message") or {}).get("content")
    # 有的中转把正文返回成分段数组 [{type:text,text:...}]，拼起来。
    if isinstance(content, list):
        content = "".join(str(p.get("text") or "")
                          for p in content if isinstance(p, dict))
    return str(content or "").strip()


async def describe_main(llm, settings, images: list[bytes]) -> list[str]:
    """B1：没配本地视觉模型时，主模型直接看图。

    契约与 describe 完全一致：返回列表和 images 等长、同序，失败的那张
    留空串。描述用同一份 PROMPT（客观、不带情绪、不猜名字），调用方
    用同一种方式贴回 [图片] 占位符——描述随消息落库，记忆保留与本地
    视觉路径一模一样。

    mock / 没有真实客户端（EchoLLM、None）：返回全空串，保持 [图片]
    占位——假模型不许编造图片内容。
    """
    if not images:
        return []
    client = getattr(llm, "_client", None)
    if client is None or getattr(settings, "mock", False):
        return ["" for _ in images]
    model = str(getattr(settings, "model", "") or "")
    native = str(getattr(llm, "_native", "") or "")   # OllamaLLM 才有
    out: list[str] = []
    for raw in images:
        desc = ""
        if not raw:
            out.append(desc)
            continue
        shrunk, b64 = await asyncio.to_thread(_shrink_and_encode, raw)
        if not shrunk:
            # 像素超限被拒收：不上传，这张留空串占位。
            out.append(desc)
            continue
        try:
            if native:
                desc = await _main_ollama(
                    client, native, model, b64,
                    str(getattr(llm, "KEEP_ALIVE", "8h")))
            else:
                desc = await _main_openai(llm, client, model, b64, _mime(shrunk))
        except Exception as exc:
            log.warning("主模型看图失败：%s: %s", type(exc).__name__, exc)
        out.append(desc)
    return out
