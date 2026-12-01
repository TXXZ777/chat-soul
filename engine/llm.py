"""DeepSeek 客户端（OpenAI 兼容接口）+ 离线假模型。

真实模型与假模型实现同一个协议 `LLMProtocol.complete(...)`，
上层（人格、日程、决策、写作、反思）完全不感知底层差异。
"""

from __future__ import annotations

import asyncio
import json
import logging
import random
import re
from typing import Any, Protocol

import httpx

from .util import parse_json_loose, parse_tagged, unwrap_json_fence

log = logging.getLogger("engine.llm")

JSON_SUFFIX = "\n\n输出要求：JSON 尽量紧凑，不要缩进、不要多余换行、不要注释，第一个字符就是 {。"

class LLMError(RuntimeError):
    pass


def _flatten_content(content: Any) -> str:
    """把 content 统一成字符串。

    OpenAI 兼容接口里 content 有时是数组：
      [{"type": "text", "text": "…"}, …]
    直接 .strip() 会 AttributeError，被当成网络抖动重试三次然后整轮失败。
    """
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, dict):
                parts.append(str(item.get("text") or item.get("content") or ""))
            elif item:
                parts.append(str(item))
        return "".join(parts)
    return str(content or "")


def _reply_without_lines(parsed: dict) -> bool:
    """她"要回"却一句话都没写 —— 标签齐全也不算成功。

    <respond><action>reply</action><heard>…</heard></respond> 是合法的标签，
    但这样的话 engine 会拿到空 messages，走 abort，她一个字不说也不重试。
    这种情况要当成"格式缺字段"，让它走重写。
    """
    action = str(parsed.get("action") or "reply").strip().lower()
    return action == "reply" and not parsed.get("messages")


def _retry_budget(max_tokens: int | None) -> int:
    """截断/格式重试的预算：0/None = 不设上限，重试也保持不设。

    第四十二轮（外部复查）：旧写法 min(8192, max(8000, max_tokens * 2))
    会把"不设上限"的后台记忆调用（journal/reflect/weight 传 0）偷偷限成
    8000，违背 0=无上限的契约。
    """
    try:
        cur = int(max_tokens or 0)
    except (TypeError, ValueError):
        cur = 0
    if cur <= 0:
        return 0
    return min(8192, max(8000, cur * 2))


def _json_complete(text: str) -> bool:
    """这段 JSON 是"写完了"还是"被截断了"。

    不能只看结尾是不是 } / ]：中转站偶尔在 JSON 后面补一句「以上。」，
    那样会把好输出当成截断，白花一次双倍预算的调用。所以先从第一个
    结构符到最后一个结构符切出来，整段能严格解析就算完整。
    """
    s = (text or "").strip()
    if not s:
        return False
    if s.endswith(("}", "]")) and parse_json_loose(s) is not None:
        # 只看结尾不够：截断点刚好落在字符串里的花括号上时，结尾也是 }。
        # 解析得过才算完整；解析不过就落到下面按切片再判一次。
        return True
    starts = [i for i in (s.find("{"), s.find("[")) if i >= 0]
    start = min(starts) if starts else -1
    end = max(s.rfind("}"), s.rfind("]"))
    if start >= 0 and end > start:
        # 用宽松解析判：尾逗号、字符串外面的中文标点都会在这里修好，
        # 而 _repair 不会补括号/引号 —— 真被截断的那段仍然解析不出来，
        # 所以这个判断不会把半截 JSON 当成完整。
        return parse_json_loose(s[start:end + 1]) is not None
    return False


def _log_json_error(text: str) -> None:
    """解析彻底失败时，把 json 报错的字符位置和前后文打进日志。

    只记位置和 ±40 字，够判断是引号没转义、少逗号还是别的；
    不打印全文，免得日志里全是她的私房话。
    """
    try:
        json.loads(text)
    except json.JSONDecodeError as exc:
        lo = max(0, exc.pos - 40)
        hi = min(len(text), exc.pos + 40)
        log.warning("JSON 语法错误：%s（第 %d 字符）…%s…",
                    exc.msg, exc.pos,
                    text[lo:hi].replace("\n", "\\n"))
    except Exception:
        pass


class LLMProtocol(Protocol):
    async def complete(
        self,
        *,
        system: str,
        user: str,
        temperature: float = 1.0,
        max_tokens: int = 800,
        json_mode: bool = False,
        model: str | None = None,
    ) -> str: ...

    async def json_call(
        self,
        *,
        system: str,
        user: str,
        temperature: float = 0.4,
        max_tokens: int | None = None,
        model: str | None = None,
        allow_repair: bool = True,
        tagged: bool = False,
    ) -> dict: ...

    async def aclose(self) -> None: ...


class DeepSeekLLM:
    """最小可用的 async 客户端：重试、超时、JSON 模式、用量统计。"""

    def __init__(self, settings):
        self.settings = settings
        self.base = settings.base_url.rstrip("/")
        self.timeout = httpx.Timeout(settings.request_timeout, connect=20.0)
        self._client = httpx.AsyncClient(timeout=self.timeout)
        self.calls = 0
        self.prompt_tokens = 0
        self.completion_tokens = 0
        # 兜底路径的触发次数：测试里打印，线上每 20 轮往 engine.log 写一次
        self.stats: dict[str, int] = {}
        self._tag_calls = 0

    def _bump(self, name: str) -> None:
        self.stats[name] = self.stats.get(name, 0) + 1

    # ---------------------------------------------------------------- #
    async def complete(
        self,
        *,
        system: str,
        user: str,
        temperature: float = 1.0,
        max_tokens: int | None = 800,
        json_mode: bool = False,
        model: str | None = None,
    ) -> str:
        if not self.settings.api_key:
            raise LLMError("缺少 DEEPSEEK_API_KEY：请把它写进 .env 或环境变量。")

        payload: dict[str, Any] = {
            "model": model or self.settings.model,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            "temperature": float(temperature),
            "stream": False,
        }
        # max_tokens 可选：None/0 = 不设上限，让模型（尤其思考模型）自然写完。
        # 思考链不再撞预算墙→正文空→放大重试，那条双倍请求的浪费路消失。
        # 上限只是防跑飞的保险丝，不是日常约束；后台记忆调用一律不设。
        if max_tokens is not None and int(max_tokens) > 0:
            payload["max_tokens"] = int(max_tokens)
        if json_mode and "11434" not in self.base:
            # 本地 ollama 不传 response_format：gemma4:12b 收到它会直接返回
            # 空正文（实测 finish_reason=length、content=""，思考链把预算吃光）。
            # 不传它照样能输出 JSON（偶尔带 ```json 包裹），parse_json_loose 认得。
            payload["response_format"] = {"type": "json_object"}
        # 注意：这里曾经加过 "think": False 想省掉本地模型的思考链。
        # qwen35 认（174 秒 → 63 秒），但 gemma4:12b 不认 ——
        # 它收到这个字段会直接返回空正文，反而把模型搞坏了。
        # 同一个开关在不同模型上行为相反，所以不加：让模型按自己的默认来。
        # 本地要快就换 gemma4:12b（100% GPU，4 秒），不要靠这个参数。

        last_err = ""
        bumped = False
        # +1：给"思考链吃掉正文"单独留一次。共用一个预算的话，
        # 思考链重试一次就把网络重试的机会吃掉了。
        total_attempts = max(1, self.settings.retries) + 1
        for attempt in range(total_attempts):
            try:
                resp = await self._client.post(
                    f"{self.base}/chat/completions",
                    headers={
                        "Authorization": f"Bearer {self.settings.api_key}",
                        "Content-Type": "application/json",
                    },
                    json=payload,
                )
                if resp.status_code == 200:
                    data = resp.json()
                    usage = data.get("usage") or {}
                    self.calls += 1
                    self.prompt_tokens += int(usage.get("prompt_tokens") or 0)
                    self.completion_tokens += int(usage.get("completion_tokens") or 0)
                    choices = data.get("choices") or []
                    if not choices:
                        raise LLMError("响应里没有 choices")
                    msg = choices[0].get("message") or {}
                    content = _flatten_content(msg.get("content")).strip()
                    if content:
                        return content
                    # 正文为空：中转站空回复是最高频的故障，以前没有思考链
                    # 就直接放弃，整轮变成哑巴（要等引擎 45 秒后才重试）。
                    # 现在一律进重试。带思考的模型另有一步"放大预算/降温"。
                    reasoning = (msg.get("reasoning_content") or "").strip()
                    if reasoning and not bumped:
                        bumped = True
                        cur = int(payload.get("max_tokens", 0))
                        if cur > 0 and min(8000, cur * 3) > cur:
                            payload["max_tokens"] = min(8000, cur * 3)
                            log.warning("正文为空但思考链有内容，预算放大到 %s 重试",
                                        payload["max_tokens"])
                        else:
                            # 无上限（或已到顶）：放大无意义，降温重试
                            old_t = float(payload.get("temperature") or 1.0)
                            payload["temperature"] = round(max(0.1, old_t * 0.5), 2)
                            log.warning(
                                "正文为空（预算%s），温度 %.2f -> %.2f 重试",
                                cur if cur > 0 else "无上限", old_t, payload["temperature"])
                        continue
                    last_err = "空回复（正文为空）"

                else:
                    last_err = f"HTTP {resp.status_code}: {resp.text[:300]}"
                    # 兼容端点不一定支持 response_format：400/422 且请求里
                    # 带着它时，去掉再试一次，不要直接判整轮失败。
                    if (resp.status_code in (400, 422)
                            and "response_format" in payload):
                        payload.pop("response_format", None)
                        log.warning("端点拒绝 response_format，去掉后重试")
                        continue
                    # 4xx（除限流）不重试
                    if 400 <= resp.status_code < 500 and resp.status_code != 429:
                        raise LLMError(last_err)
            except LLMError:
                raise
            except Exception as exc:  # 网络抖动
                last_err = f"{type(exc).__name__}: {exc}"

            if attempt + 1 >= total_attempts:
                break
            wait = min(20.0, 1.6 * (2 ** attempt)) + random.uniform(0, 0.7)
            log.warning("LLM 调用失败（第 %d 次）：%s，%.1fs 后重试", attempt + 1, last_err, wait)
            await asyncio.sleep(wait)

        raise LLMError(f"LLM 重试耗尽：{last_err}")

    async def json_call(
        self,
        *,
        system: str,
        user: str,
        temperature: float = 0.4,
        max_tokens: int | None = None,
        model: str | None = None,
        allow_repair: bool = True,
        tagged: bool = False,
    ) -> dict:
        # 默认跟着配置走：调用方不传就用 settings.max_tokens。
        # 以前这里写死 900 —— 换到思考模型（mimo）之后，900 全被推理吃掉，
        # 正文一个字没有，触发"放大预算"重试，一次多花二十秒。
        # 日计划 / 权重打分 / 摘要这几处都没传，全在踩这个坑。
        if max_tokens is None:
            max_tokens = int(getattr(self.settings, "max_tokens", 900) or 900)
        if tagged:
            return await self._tagged_call(
                system=system, user=user, temperature=temperature,
                max_tokens=max_tokens, model=model, allow_repair=allow_repair)
        sys_full = system + JSON_SUFFIX
        raw = await self.complete(
            system=sys_full, user=user, temperature=temperature,
            max_tokens=max_tokens, json_mode=True, model=model,
        )
        # 判断截断要看剥掉 ```json 围栏之后的内容：中转站的 Claude 会把
        # JSON 包进围栏，原始字符串最后是反引号，不是 } 或 ]。
        body = unwrap_json_fence(raw)
        complete_json = _json_complete(body)
        parsed = parse_json_loose(raw)
        if parsed is not None and complete_json:
            return parsed
        # 解析不出来，或者原文是半截（被修复器拼成了能解析的样子），才重试
        if not complete_json:
            log.warning("JSON 输出疑似被截断，放大预算重试一次")
            raw = await self.complete(
                system=sys_full, user=user, temperature=temperature,
                max_tokens=_retry_budget(max_tokens), json_mode=True, model=model,
            )
            parsed = parse_json_loose(raw)
            if parsed is not None:
                return parsed
            body = unwrap_json_fence(raw)
        _log_json_error(body)
        if not allow_repair:
            raise LLMError(f"JSON 解析失败：{raw[:300]}")
        # 把原文片段留下来：不然后面只看到"解析失败"四个字，不知道是截断、
        # 是多了废话、还是模型根本没按 JSON 回。存在 turn_log 里，回家能查。
        log.warning("JSON 解析失败（原文开头：%r），要求模型自我修复一次", raw[:120])
        _raw_full = str(raw or "")
        if len(_raw_full) > 20000:
            # 第四十五轮（外部复查）：修复器只能看到前 2 万字，修出来的
            # 只是残卷的合法 JSON，尾部字段会静默消失。宁可按系统性失败处理，
            # 让调用方退避重试，也不把残卷当完整结果。
            log.warning("JSON 修复输入 %d 字超 20000，拒绝修复残卷", len(_raw_full))
            raise LLMError("JSON 修复输入超长（拒绝修复残卷）")
        fix = await self.complete(
            system=(
                "你是 JSON 修复器。只输出一个合法的 JSON 对象，不要解释，不要代码围栏。\n"
                "只修语法：补/删结构上的引号、逗号、括号，必要时在字符串里加转义反斜杠。\n"
                "字符串里的内容一个字、一个标点都不许改——不要把中文标点换成半角，"
                "不要改引号样式，不要改换行，不要改措辞。"
            ),
            user=f"把下面的内容修成合法 JSON，只修语法，内容原样保留：\n\n{raw[:20000]}",
            temperature=0.0,
            # 第四十三轮（外部复查）：与 _retry_budget 同口径——0=不设上限的
            # 后台调用，修复分支也别偷偷限成 1500（思考模型会吃光）。
            max_tokens=(0 if int(max_tokens or 0) <= 0
                        else max(int(max_tokens), 1500)),
            json_mode=True,
            model=model,
        )
        parsed = parse_json_loose(fix)
        if parsed is None:
            raise LLMError(f"JSON 修复也失败：{fix[:300]}")
        return parsed

    async def _tagged_call(
        self,
        *,
        system: str,
        user: str,
        temperature: float,
        max_tokens: int,
        model: str | None,
        allow_repair: bool,
    ) -> dict:
        """标签格式的一次回合：<respond>…</respond>。

        完整的（有 </respond>）且能解析就直接用；缺闭合标签才当截断重试；
        模型压根没按标签写，就先试 JSON；还是没有，就带着完整人格重写一次。
        最后一层是重写而不是"修复器"：修复器得替她编 heard/feel/want，
        还可能把她的字换掉；同样一次调用，重写出来的才是她的。
        每一层都记进 self.stats，跑测试时能看清兜底触发了几次；
        线上则每 20 轮往 engine.log 写一次累计值，几十轮后回看就知道有没有触发。
        """
        self._tag_calls += 1
        if self._tag_calls % 20 == 0:
            log.info("标签统计（累计 %d 轮）：%s", self._tag_calls,
                     " ".join(f"{k}={v}" for k, v in sorted(self.stats.items())))
        raw = await self.complete(
            system=system, user=user, temperature=temperature,
            max_tokens=max_tokens, json_mode=False, model=model,
        )
        parsed, meta = parse_tagged(raw)
        # 标签齐全但 action=reply 却没有一句 <msg>：当成格式缺字段。
        # 这种输出"看起来完整"，直接用会让她这一轮一个字都不说。
        missing_lines = parsed is not None and _reply_without_lines(parsed)
        if missing_lines:
            self._bump("tag_no_messages")
            log.warning("标签完整但没写 <msg>（action=reply），按格式缺失处理")
        if parsed is not None and meta["complete"] and not missing_lines:
            return self._tagged_result(parsed, meta)

        if meta["saw_open"] and not missing_lines:
            self._bump("tag_truncated_retry")
            log.warning("标签输出缺 </respond>，放大预算重试一次")
            raw2 = await self.complete(
                system=system, user=user, temperature=temperature,
                max_tokens=_retry_budget(max_tokens), json_mode=False, model=model,
            )
            parsed2, meta2 = parse_tagged(raw2)
            if (parsed2 is not None and meta2["complete"]
                    and not _reply_without_lines(parsed2)):
                return self._tagged_result(parsed2, meta2)
            if parsed2 is not None:
                parsed, meta = parsed2, meta2
            raw = raw2
        elif not missing_lines:
            self._bump("tag_no_format")
            log.warning("输出里没有 <respond>（原文开头：%r）", raw[:100])

        # 没按标签写，但可能写成了 JSON —— 先救回来，别白花这次调用
        jparsed = parse_json_loose(raw)
        if jparsed is not None and not _reply_without_lines(jparsed):
            self._bump("tag_json_fallback")
            log.warning("没按标签写，但能当 JSON 解析，已兜底")
            jparsed["_meta"] = {"format": "json-fallback", "saw_open": False,
                                "complete": True, "fallback": ["json"]}
            return jparsed

        if parsed is not None and not _reply_without_lines(parsed):
            # 半截但能读：有台词就先发，不再多花一次调用
            self._bump("tag_partial")
            log.warning("标签不完整但能读，按半截发（缺：%s）",
                        "、".join(meta.get("fallback") or []) or "闭合")
            parsed["_meta"] = dict(meta)
            return parsed

        if not allow_repair:
            raise LLMError(f"标签解析失败：{raw[:300]}")

        # 到这一步：没按标签写、或者写了标签却一句台词都没有。
        # 不交给"修复器"：它得替她编 heard/feel/want，还可能把她的字换掉。
        # 同样一次调用，让原模型带着完整人格重写，写出来的才是她的。
        self._bump("tag_regenerate")
        if parsed is not None and _reply_without_lines(parsed):
            log.warning("标签完整但没有一句 <msg>，带原提示重写一次")
            nudge = ("上一版只写了标签、没有一句 <msg>。这一版必须至少写一条 "
                     "<msg>…</msg>，把你真正要说的话放进去。")
        else:
            log.warning("完全没按格式写（原文开头：%r），带原提示重写一次", raw[:120])
            nudge = ("上一版没有按格式写。这一版只输出 <respond>…</respond>："
                     "第一个字符是 <，最后一个字符是 >；不要解释，不要代码围栏。")
        raw = await self.complete(
            system=system,
            user=(user + "\n\n" + nudge),
            temperature=temperature,
            max_tokens=_retry_budget(max_tokens),
            json_mode=False,
            model=model,
        )
        parsed, meta = parse_tagged(raw)
        if parsed is not None and not _reply_without_lines(parsed):
            if meta["complete"]:
                return self._tagged_result(parsed, meta)
            self._bump("tag_partial")
            log.warning("重写后仍不完整，按半截发（缺：%s）",
                        "、".join(meta.get("fallback") or []) or "闭合")
            parsed["_meta"] = dict(meta)
            return parsed

        # 重写又写回 JSON（模型的旧习惯），也照样能用
        jparsed = parse_json_loose(raw)
        if jparsed is not None and not _reply_without_lines(jparsed):
            self._bump("tag_json_fallback")
            log.warning("重写后写成了 JSON，已兜底")
            jparsed["_meta"] = {"format": "json-fallback", "saw_open": False,
                                "complete": True, "fallback": ["json"]}
            return jparsed

        self._bump("tag_fail")
        raise LLMError(f"标签解析失败（已重写一次）：{raw[:300]}")

    def _tagged_result(self, parsed: dict, meta: dict) -> dict:
        if meta.get("fallback"):
            self._bump("tag_field_fallback")
            log.warning("标签字段漏了闭合，已截到下一个标签：%s",
                        "、".join(meta["fallback"]))
        else:
            self._bump("tag_ok")
        parsed["_meta"] = dict(meta)
        return parsed

    async def aclose(self) -> None:
        try:
            await self._client.aclose()
        except Exception:
            pass


class EchoLLM:
    """离线假模型：只为验证管道、调度、持久化，不承担任何产品文案。

    它返回的内容全部是测试替身，明确标注 [mock]，绝不会进入正式对话。
    """

    MOCK_TAG = "[mock]"

    def __init__(self, seed: int = 7):
        self.rng = random.Random(seed)
        self.calls = 0
        self.prompt_tokens = 0
        self.completion_tokens = 0

    async def complete(
        self,
        *,
        system: str,
        user: str,
        temperature: float = 1.0,
        max_tokens: int = 800,
        json_mode: bool = False,
        model: str | None = None,
    ) -> str:
        self.calls += 1
        await asyncio.sleep(0.01)
        task = self._detect_task(system, user)
        data = self._build(task, system, user)
        if json_mode or isinstance(data, dict):
            return json.dumps(data, ensure_ascii=False)
        return str(data)

    async def json_call(
        self,
        *,
        system: str,
        user: str,
        temperature: float = 0.4,
        max_tokens: int = 900,
        model: str | None = None,
        allow_repair: bool = True,
        tagged: bool = False,
    ) -> dict:
        # mock 直接返回结构化测试数据即可；tagged 只约束真实模型的文本格式。
        # 签名必须与 DeepSeekLLM 一致，否则 unified responder 会在离线路径崩掉。
        raw = await self.complete(
            system=system, user=user, temperature=temperature,
            max_tokens=max_tokens, json_mode=True, model=model,
        )
        return json.loads(raw)

    async def aclose(self) -> None:
        return None

    # ---------------------------------------------------------------- #
    @staticmethod
    def _detect_task(system: str, user: str) -> str:
        blob = (system or "") + "\n" + (user or "")
        tags = re.findall(r"#task:([a-z_]+)", blob)
        return tags[-1] if tags else "unknown"

    def _build(self, task: str, system: str, user: str) -> Any:
        tag = self.MOCK_TAG
        if task == "persona":
            return {
                "name": "测试替身",
                "age": 27,
                "city": "某处",
                "one_line": f"{tag} 离线假人格，用于验证管道。",
                "self": f"{tag} 我是这个引擎的占位人格，接上真实 key 之后我会被换掉。",
                "voice": f"{tag} 我说话很短，句子经常不完整。",
                "tastes": {"喜欢": [f"{tag} 占位"]},
                "edges": {"不能碰的": [f"{tag} 占位"]},
            }
        if task == "dayplan":
            return {
                "intent": f"{tag} 平淡的一天，留些空。",
                "wake": "09:00",
                "sleep": "01:00",
                "blocks": [
                    {"start": "00:00", "end": "09:00", "activity": f"{tag} 睡觉",
                     "place": "床上", "asleep": True},
                    {"start": "09:00", "end": "10:00", "activity": f"{tag} 起床、收拾",
                     "place": "家", "note": "刚醒，话少", "asleep": False},
                    {"start": "10:00", "end": "12:00", "activity": f"{tag} 看电影",
                     "place": "家", "note": "电影放到一半", "asleep": False},
                    {"start": "12:00", "end": "13:00", "activity": f"{tag} 做饭吃饭",
                     "place": "家", "asleep": False},
                    {"start": "14:00", "end": "18:00", "activity": f"{tag} 处理事情",
                     "place": "外面", "asleep": False},
                    {"start": "20:00", "end": "23:30", "activity": f"{tag} 闲下来",
                     "place": "家", "asleep": False},
                ],
                "beats": [
                    {"at": "11:20", "text": f"{tag} 电影里有个镜头让人走神"},
                    {"at": "15:40", "text": f"{tag} 路上碰到一点小麻烦"},
                ],
            }
        if task == "decide":
            r = self.rng.random()
            if r < 0.15:
                action, wait, bubbles = "silent", 0, 0
            elif r < 0.32:
                action, wait, bubbles = "wait", 90, 0
            else:
                action, wait, bubbles = "reply", 0, self.rng.choice([1, 1, 2])
            return {
                "action": action,
                "wait_seconds": wait,
                "bubble_count": bubbles,
                "mood": f"{tag} 平静",
                "state_patch": {"energy": round(self.rng.uniform(0.4, 0.8), 2)},
                "memory_writes": [],
                "self_note": "",
                "why": f"{tag} 离线决策 {action}",
            }
        if task == "speak":
            return {
                "messages": [
                    {"text": f"{tag} 收到，这是第 {i + 1} 条测试回复。"}
                    for i in range(self.rng.choice([1, 2]))
                ],
                "mood": f"{tag} 正常",
            }
        if task == "respond":
            r = self.rng.random()
            if r < 0.12:
                action, wait, n = "silent", 0, 0
            elif r < 0.28:
                action, wait, n = "wait", 90, 0
            else:
                action, wait, n = "reply", 0, self.rng.choice([1, 1, 2])
            return {
                "heard": f"{tag} 听见了这句话",
                "feel": {
                    "label": f"{tag} 平静", "valence": 0.1,
                    "intensity": 0.5, "cause": f"{tag} 离线测试",
                },
                "want": f"{tag} 想接一句" if action == "reply" else f"{tag} 先不说",
                "guard": "",
                "open_loop": f"{tag} 还有一点没问完" if self.rng.random() < 0.25 else "",
                "topic": f"{tag} 测试话题",
                "action": action,
                "wait_seconds": wait,
                "messages": [
                    {"text": f"{tag} 收到，这是第 {i + 1} 条测试回复。",
                     "gap_hint": "short"}
                    for i in range(n)
                ],
            }
        if task == "consolidate":
            return {
                "impression": f"{tag} 他说话不算多，但会记得我上一句。",
                # 画像补丁（第九轮补）：以前假模型漏了这个字段，导致离线测试
                # 里"把认识写进画像"这条路从来没被执行过——写坏了也测不出来。
                "user_model_patch": {
                    f"{tag} 他这个人": "说话不多，但会记住你说过的上一句。",
                },
                "facts": [{"topic": "test", "content": f"{tag} 一条整理出来的具体事",
                           "kind": "fact", "confidence": 0.75}],
                "open_questions": [f"{tag} 他那天为什么突然不说了"],
                "resolved_open_loops": [],
                "relationship": {"events": [], "notes": {}},
                "style_note": "",
            }
        if task == "reflect":
            return {
                "user_model": {
                    "观察": [f"{tag} 他问过几次你在不在"],
                    "备注": {"聊过": self.calls},
                },
                "relationship": {"亲近": 0.42, "信任": 0.38},
                "facts": [{"topic": "test", "content": f"{tag} 一条测试事实", "confidence": 0.8}],
                "style_notes": [f"{tag} 我发现自己回复前会先停顿一下"],
            }
        if task == "summarize":
            return {"summary": f"{tag} 一段被压缩的测试对话。"}
        if task == "journal":
            # 记忆金字塔的离线替身（第八轮）：以前落到 unknown 分支返回
            # {"note": ...} 的 JSON 串，靠引号豁免混过过滤——引文校验上线
            # 后会被拒收，sim 的日记链路就断了。给正常的内心生活式日记。
            return (f"{tag} 他好几天没找我了，在忙他的小项目吗，还是把我忘了。"
                    "今天看电影走了神，薯条也不好吃，有点倒霉。")
        if task in ("weekly", "arc"):
            return f"{tag} 这一段日子收好了，人和事都记得。"
        if task == "distill":
            return {"user_model_patch": {f"{tag} 沉淀": "他是个普通人"}}
        if task == "score":
            # 权重回填的离线替身（B12）：以前没有这个分支，返回
            # {"note": ...}，backfill 拿不到 scores 静默空转，
            # 离线模拟里"她回头掂量这些话"这条链路从来没被验过。
            ids = [int(x) for x in re.findall(r"(?m)^(\d+)\.", user)]
            return {"scores": [{"id": mid, "w": 0.5} for mid in ids]}
        return {"note": f"{tag} 未识别任务"}


class OllamaLLM(DeepSeekLLM):
    """本地 Ollama：走原生 /api/chat，可以传 think:false 关掉思考链。

    为什么不用 /v1：qwen3.5:9b 这类思考模型在 OpenAI 兼容端点上关不掉思考，
    预算会被推理吃光、正文返回空（实测 finish_reason=length、content=""）。
    同一个模型换原生接口带 think:false，3 秒就能出完整 JSON。

    模型的驻留和进程绑定：
      · 跑着的时候 keep_alive 给一个很长的值 —— 35G 的模型重新加载要 40 秒，
        聊到一半被卸载是不能接受的；
      · 她退出时（aclose）发 keep_alive=0，让它立刻从显存里走。
        进程被强杀的话这段跑不到，那种要等 KEEP_ALIVE 到期自己卸。
    """

    KEEP_ALIVE = "8h"

    def __init__(self, settings):
        super().__init__(settings)
        root = settings.base_url.rstrip("/")
        if root.endswith("/v1"):
            root = root[:-3]
        self._native = root.rstrip("/")

    async def complete(
        self,
        *,
        system: str,
        user: str,
        temperature: float = 1.0,
        max_tokens: int | None = 800,
        json_mode: bool = False,
        model: str | None = None,
    ) -> str:
        # 第三十七轮（外部复查）：max_tokens 0/None = 不设上限（第二十三轮 #2
        # 后台记忆调用都传 0）。旧代码无条件 int(max_tokens) → num_predict: 0
        # （只生成 0 token，空回复）；None 直接 TypeError。Ollama 原生协议里
        # -1 表示不限，比省略字段更稳（不受 Modelfile 默认上限截断）。
        _opts: dict[str, Any] = {"temperature": float(temperature)}
        if max_tokens is not None and int(max_tokens) > 0:
            _opts["num_predict"] = int(max_tokens)
        else:
            _opts["num_predict"] = -1
        payload: dict[str, Any] = {
            "model": model or self.settings.model,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            "stream": False,
            "think": False,
            "keep_alive": self.KEEP_ALIVE,
            "options": _opts,
        }

        last_err = ""
        # B2：think:false 不是所有模型/构建都认（有的 400，有的思考链
        # 把正文吃光）。留一次"去掉 think 重试"的机会。自查修复：这次
        # 适配在内层立即重发，不占外层网络重试预算——RETRIES=0 时
        # 外层只有一次机会，旧写法 continue 直接跳过了适配重试。
        no_think_retried = False
        total_attempts = max(1, self.settings.retries) + 1
        for attempt in range(total_attempts):
            try:
                while True:
                    resp = await self._client.post(f"{self._native}/api/chat", json=payload)
                    if resp.status_code == 200:
                        data = resp.json()
                        msg = data.get("message") or {}
                        content = _flatten_content(msg.get("content")).strip()
                        self.calls += 1
                        self.prompt_tokens += int(data.get("prompt_eval_count") or 0)
                        self.completion_tokens += int(data.get("eval_count") or 0)
                        if content:
                            return content
                        # 空正文：把 done_reason 记下来，这是排查本地模型唯一有用的信息
                        last_err = f"空回复（done_reason={data.get('done_reason')}）"
                        if not no_think_retried and "think" in payload:
                            no_think_retried = True
                            payload.pop("think")
                            log.warning("正文为空，去掉 think 字段重试（让模型按默认来）")
                            continue        # 内层立即重发，不耗网络重试预算
                        break               # 适配机会用尽 → 外层退避重试
                    else:
                        last_err = f"HTTP {resp.status_code}: {resp.text[:200]}"
                        if resp.status_code == 400 and not no_think_retried and "think" in payload:
                            no_think_retried = True
                            payload.pop("think")
                            log.warning("400 可能是 think 字段不被认，去掉重试")
                            continue        # 内层立即重发
                        if 400 <= resp.status_code < 500:
                            raise LLMError(last_err)
                        break               # 5xx → 外层退避重试
            except LLMError:
                raise
            except Exception as exc:
                last_err = f"{type(exc).__name__}: {exc}"

            if attempt + 1 >= total_attempts:
                break
            wait = min(10.0, 1.5 * (2 ** attempt)) + random.uniform(0, 0.5)
            log.warning("Ollama 调用失败（第 %d 次）：%s，%.1fs 后重试",
                        attempt + 1, last_err, wait)
            await asyncio.sleep(wait)

        raise LLMError(f"Ollama 重试耗尽：{last_err}")

    async def aclose(self) -> None:
        """她退出时把模型一起卸掉，别让它占着显存。

        用 /api/generate 带 keep_alive=0，Ollama 收到就立刻 unload。
        进程被强杀时这段跑不到，那种情况要等 KEEP_ALIVE 到期。
        """
        try:
            await self._client.post(
                f"{self._native}/api/generate",
                json={"model": self.settings.model, "keep_alive": 0, "stream": False},
                timeout=10.0,
            )
            log.info("已让 Ollama 卸载模型：%s", self.settings.model)
        except Exception as exc:
            log.debug("卸载 Ollama 模型失败（不影响退出）：%s", exc)
        await super().aclose()


def build_llm(settings) -> LLMProtocol:
    if settings.mock or not settings.api_key:
        log.warning("使用离线假模型（mock）。真实对话需要配置 DEEPSEEK_API_KEY。")
        return EchoLLM()
    # 本地 Ollama（11434）走原生接口：/v1 上关不掉思考链，正文会一直是空的。
    if "11434" in (settings.base_url or ""):
        return OllamaLLM(settings)
    return DeepSeekLLM(settings)
