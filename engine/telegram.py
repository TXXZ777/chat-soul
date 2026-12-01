"""Telegram 适配层：裸 Bot API（长轮询），不依赖任何三方 SDK。

只做四件事：取更新、发消息、发"正在输入"、把 update 翻译成引擎的输入。
"""

from __future__ import annotations

import asyncio
import logging
import socket
import time
from typing import Any

import httpx

from .util import split_telegram
from .engine import COMMANDS

log = logging.getLogger("engine.telegram")

API_BASE = "https://api.telegram.org/bot{token}/{method}"

# 国内直连 api.telegram.org 基本不通。先看 .env 里有没有指定，
# 没有就扫一遍本机常见的代理端口（Clash Verge 默认 7897 是混合端口）。
PROXY_PORTS = (7897, 7890, 10809, 1080, 2080, 8889)


def detect_proxy() -> str:
    """扫本机代理端口。命中第一个就返回，都不通返回空串。"""
    for port in PROXY_PORTS:
        s = socket.socket()
        s.settimeout(0.15)
        try:
            if s.connect_ex(("127.0.0.1", port)) == 0:
                return f"http://127.0.0.1:{port}"
        except OSError:
            pass
        finally:
            s.close()
    return ""


class TelegramAPI:
    def __init__(self, token: str, timeout: float = 70.0, proxy: str = ""):
        self.token = token
        self.proxy = (proxy or "").strip() or detect_proxy()
        if self.proxy:
            log.info("Telegram 走代理：%s", self.proxy)
        else:
            log.warning("没找到可用代理，Telegram 直连（国内通常连不上）")
        self._client = httpx.AsyncClient(
            timeout=timeout,
            proxy=(self.proxy or None),
            # 已经显式指定代理时不再读环境变量：trust_env=True 会再叠一层
            # HTTP(S)_PROXY，本机任何一个进程占了代理端口都能把她的请求改道。
            trust_env=not bool(self.proxy),
        )

    async def call(self, method: str, **params: Any) -> dict:
        url = API_BASE.format(token=self.token, method=method)
        resp = await self._client.post(url, json=params)
        try:
            data = resp.json()
        except Exception:
            raise RuntimeError(f"Telegram 返回了非 JSON：{resp.text[:200]}")
        if not data.get("ok"):
            desc = data.get("description") or resp.text[:200]
            raise RuntimeError(f"Telegram {method} 失败：{desc}")
        return data.get("result") or {}

    async def get_updates(self, offset: int, timeout: int = 50) -> list[dict]:
        url = API_BASE.format(token=self.token, method="getUpdates")
        resp = await self._client.post(
            url,
            json={"offset": offset, "timeout": timeout,
                  "allowed_updates": ["message"]},
            timeout=timeout + 20,
        )
        data = resp.json()
        if not data.get("ok"):
            raise RuntimeError(f"getUpdates 失败：{data.get('description')}")
        return data.get("result") or []

    async def send_message(self, chat_id: int, text: str) -> None:
        await self.call("sendMessage", chat_id=chat_id, text=text,
                        disable_web_page_preview=True)

    async def send_action(self, chat_id: int, action: str = "typing") -> None:
        await self.call("sendChatAction", chat_id=chat_id, action=action)

    async def aclose(self) -> None:
        try:
            await self._client.aclose()
        except Exception:
            pass


class TelegramTransport:
    """引擎眼里的"手机屏幕"。"""

    def __init__(self, api: TelegramAPI, engine):
        self.api = api
        self.engine = engine

    def _chat_id(self) -> int | None:
        cid = self.engine.owner_chat_id or self.engine.store.kv_get("owner_chat_id")
        return int(cid) if cid else None

    async def send(self, text: str):
        from .util import SendResult
        cid = self._chat_id()
        if not cid:
            raise RuntimeError("还没有绑定聊天对象（owner_chat_id 为空）")
        chunks = split_telegram(text)
        sent: list[str] = []
        for i, chunk in enumerate(chunks):
            try:
                await self.api.send_message(cid, chunk)
            except Exception:
                if i == 0:
                    raise       # 一个字没发出去：整条重试没问题
                # 后段失败（C4）：以前整条抛出去重试，他把前几段又看一遍。
                # 现在告诉 outbox 实际送达进度，只重试没发出去的部分。
                return SendResult(delivered_text="\n".join(sent),
                                  complete=False,
                                  remainder="\n".join(chunks[i:]))
            sent.append(chunk)
        return SendResult(delivered_text=text, complete=True)

    async def typing(self) -> None:
        cid = self._chat_id()
        if not cid:
            return
        try:
            await self.api.send_action(cid, "typing")
        except Exception as exc:
            log.debug("typing 上报失败（忽略）：%s", exc)


# --------------------------------------------------------------------------- #
async def poll_loop(engine, api: TelegramAPI) -> None:
    """长轮询。只认一个人：第一条消息的发送者即主人。"""
    store = engine.store
    offset = int(store.kv_get("tg_offset", 0) or 0)

    while engine.running:
        try:
            updates = await api.get_updates(offset, timeout=50)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            msg = str(exc)
            if "409" in msg or "Conflict" in msg:
                log.error("同一个 bot token 已经有别的实例在轮询了，本进程停止。")
                return
            log.warning("取更新失败：%s", exc)
            await asyncio.sleep(4)
            continue

        for upd in updates:
            # 一整条的 id 先记下来，处理完（或失败）才推进 offset。
            # 先存进度再处理的话，一旦处理抛异常，这条消息就永久丢了。
            update_id = int(upd.get("update_id", 0) or 0)
            msg0 = upd.get("message") or {}
            if not isinstance(msg0, dict):
                msg0 = {}
            try:
                msg_id = int(msg0.get("message_id", 0) or 0)
            except (TypeError, ValueError):
                msg_id = 0
            # 第二十二轮（B4）：Telegram 没有 message_id/update_id 持久去重。
            # 进程在“消息已入库、tg_offset 未推进”之间崩溃，重启会重投同一条。
            # 与 QQ 的 qq_seen_ids 同思路，保留最近 300 个 id。
            seen_keys = store.kv_get("tg_seen_ids", []) or []
            # 第二十二轮补遗（F2）：update_id 与 message_id 是两套编号，绝不能混进
            # 同一个集合判重——否则新 update_id 撞上旧 message_id 会把新消息静默丢掉。
            # 用 u/m 前缀分开存、分开判。
            seen_u: set = set()
            seen_m: set = set()
            for x in seen_keys:
                s = str(x)
                try:
                    if s.startswith("u"):
                        seen_u.add(int(s[1:]))
                    elif s.startswith("m"):
                        seen_m.add(int(s[1:]))
                except (TypeError, ValueError):
                    pass
            if update_id in seen_u or (msg_id and msg_id in seen_m):
                # 已处理过。仍要推进 offset，否则重启后会反复取到同一条。
                offset = max(offset, update_id + 1)
                store.kv_set("tg_offset", offset)
                continue
            text = ""
            cancelled = False
            try:
                msg = upd.get("message") or {}   # B6：编辑消息不重复入库（只认 message）
                text = (msg.get("text") or msg.get("caption") or "").strip()
                # 第三十八轮（外部复查）：贴纸/语音/视频/文件/纯图片图以前
                # 全部静默跳过——他发了东西她那边毫无反应。给个占位，至少落库。
                if not text:
                    if msg.get("sticker"):
                        text = "[贴纸]"
                    elif msg.get("voice") or msg.get("audio"):
                        text = "[语音]"
                    elif msg.get("video_note") or msg.get("video"):
                        text = "[视频]"
                    elif msg.get("animation"):
                        text = "[动图]"
                    elif msg.get("document"):
                        text = "[文件]"
                    elif msg.get("photo"):
                        text = "[图片]"
                if text and msg.get("reply_to_message"):
                    text = "[引用] " + text
                chat = msg.get("chat") or {}
                chat_id = chat.get("id")
                if not chat_id or not text:
                    if chat_id:
                        store.log("tg_message_empty", {
                            "update_id": update_id,
                            "keys": [k for k in ("sticker", "voice", "video",
                                                 "document", "photo", "animation",
                                                 "location", "contact", "poll")
                                     if msg.get(k)]})
                    continue
                if chat.get("type") != "private":
                    continue

                owner = engine.owner_chat_id or store.kv_get("owner_chat_id")
                if owner and int(owner) != int(chat_id):
                    log.info("忽略非主人会话 %s", chat_id)
                    continue
                if not owner:
                    engine.owner_chat_id = int(chat_id)
                    store.kv_set("owner_chat_id", int(chat_id))
                    log.info("已绑定主人 chat_id=%s", chat_id)

                if text.startswith("/"):
                    cmd = text.split()[0].lower()
                    if cmd in COMMANDS:
                        await engine.handle_command(text, int(chat_id))
                        continue
                    # 认不出的 "/xxx" 当普通消息处理：他手滑发一句
                    # "/我明天去面试"，以前会记一行 cmd unknown 就把这句咽了，
                    # 消息连库都进不去。
                    log.info("不认识的命令 %s，当普通消息处理", cmd[:20])

                # 第十六轮补遗（外部审查 B3）：带原始时间——停机补回的消息
                # 不能被当成"刚发的"（与 QQ _catch_up 同口径）。
                ts = float(msg.get("date") or time.time())
                await engine.on_user_text(text, ts=ts)

            except asyncio.CancelledError:
                # 第三十七轮（外部复查）：关停取消可能打断在 on_user_text
                # 落库之前——此时不能把这条标成"已处理"，否则重启拉不回来。
                # （普通异常仍按原逻辑推进 offset，防同一条无限重推。）
                cancelled = True
                raise
            except Exception:
                # 一条消息处理失败不能拖垮长轮询 —— 那会变成"她再也不理你"。
                # offset 还是会推进（不然同一条会被无限重推），但这里补一次：
                # 30 秒后让心跳再看一遍这条，别让它就这么没了。
                log.exception("处理一条消息失败（30 秒后她会再看一眼）")
                try:
                    # 第二十二轮（A4）：pending_burst 只是内存态，不能替代落库。
                    # 如果 on_user_text 在 add_message 之前就炸了，必须在这里补
                    # 一条持久消息；已经落过库的不重复插（按角色+文本+时间近似判）。
                    if text and not text.startswith("/"):
                        fail_ts = float(msg.get("date") or time.time())
                        last = store.last_message() or {}
                        already = (
                            str(last.get("role")) == "user"
                            and str(last.get("text") or "") == str(text)
                            and abs(float(last.get("ts") or 0) - fail_ts) < 1.0
                        )
                        if not already:
                            store.add_message("user", text, ts=fail_ts)
                    store.patch_state({"pending_turn_at": time.time() + 30,
                                       "pending_burst": [text] if text else [],
                                       "pending_proactive": False,
                                       # 第十八轮（B20）：显式标 retry + 清残键。
                                       "pending_reason": "retry",
                                       "pending_turn_id": None, "pending_base_id": None,
                                       "proactive_wait_attempts": 0})
                except Exception:
                    pass
            finally:
                # 第二十二轮补遗（F2）：先持久化 seen，再推进 offset。这样"消息已入库、
                # offset 未推进"之间崩溃，重启重投同一条时 seen 已能拦住（原来 seen 写在
                # offset 之后，那个窗口实际防不住）。u/m 各留最近 150 个。
                # 第三十七轮：被取消时两样都不写——宁重启重拉一次（可能重复入库一条），
                # 也不把还没落库的那句话吞掉。
                if not cancelled:
                    try:
                        if update_id:
                            seen_u.add(update_id)
                        if msg_id:
                            seen_m.add(msg_id)
                        merged = (["u%d" % i for i in sorted(seen_u)[-150:]]
                                  + ["m%d" % i for i in sorted(seen_m)[-150:]])
                        store.kv_set("tg_seen_ids", merged)
                    except Exception:
                        pass
                    offset = max(offset, update_id + 1)
                    store.kv_set("tg_offset", offset)
