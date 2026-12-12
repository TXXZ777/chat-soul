"""QQ 通道：OneBot 11 协议（NapCat / Lagrange / LLOneBot）。

NapCat 那边开"正向 WebSocket"（默认 ws://127.0.0.1:3001），这边连过去。
比官方 Bot API 好用的地方：能用普通 QQ 号、能发图片、没有严格限频。

只认一个人：第一个私聊她的人就是主人，之后别人的消息一律忽略。
群聊不理（除非 @ 她）。
"""

from __future__ import annotations

import asyncio
import ipaddress
import json
import logging
import socket
import ssl
import time
import uuid
from pathlib import Path
from urllib.parse import urlparse

import httpx

import websockets

from .engine import COMMANDS
from .util import SendResult

log = logging.getLogger("engine.onebot")

# QQ 单条消息上限约 4500 字，留点余量
MAX_CHUNK = 2000


def _check_reply(action: str, raw: dict) -> None:
    """看一眼回执。以前拿到就返回：发送失败也被当成成功——气泡记成 sent、
    内容还进了对话历史，他那边其实一个字都没收到。

    两个字段都没有时不做判断（非标准实现、或者离线测试桩可能只给 data）。
    """
    if not isinstance(raw, dict):
        raise RuntimeError(f"{action} 的回执不是对象：{raw!r}")
    status = str(raw.get("status") or "").strip().lower()
    retcode = raw.get("retcode")
    if retcode is None and not status:
        return
    # async：NapCat 受理了、还没真正发完，算成功
    if status in ("ok", "async") or retcode == 0:
        return
    detail = raw.get("message") or raw.get("wording") or raw.get("data") or ""
    raise RuntimeError(
        f"{action} 失败：status={status or '-'} retcode={retcode!r} "
        f"{str(detail)[:200]}")


# --------------------------------------------------------------------------- #
class OneBotClient:
    """一条到 NapCat 的 WebSocket 连接，可以收发 action。"""

    def __init__(self, url: str, token: str = "", self_id: int = 0) -> None:
        self.url = url
        self.token = token
        self.self_id = int(self_id or 0)
        self.ws = None
        self._seq = 0
        self._pending: dict[str, asyncio.Future] = {}

    async def connect(self) -> None:
        headers = {}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        try:
            # websockets >= 14 用 additional_headers；旧版叫 extra_headers
            # max_size=8MB（B8）：以前 None 取消了帧上限，一条畸形巨型帧
            # 就能把内存吃满。正常事件远小于此；图片走 url 不走帧。
            self.ws = await websockets.connect(
                self.url, additional_headers=headers, ping_interval=30,
                ping_timeout=30, max_size=8 * 1024 * 1024)
        except TypeError:
            self.ws = await websockets.connect(
                self.url, extra_headers=headers, ping_interval=30,
                ping_timeout=30, max_size=8 * 1024 * 1024)
        log.info("QQ 已连上：%s", self.url)

    async def close(self) -> None:
        # 第十五轮（外部审查 A4/A2）：断线时立即拒绝挂起的回执 Future，
        # 否则正在 send 的 outbox 协程会在已断开的连接上死等满 20s 超时，
        # 阻塞后续气泡。先排空 _pending 再关 ws。
        pending = list(self._pending.values())
        self._pending.clear()
        for fut in pending:
            if not fut.done():
                fut.set_exception(ConnectionError("QQ WebSocket 连接已关闭"))
        try:
            if self.ws:
                await self.ws.close()
        except Exception:
            pass
        self.ws = None

    async def call(self, action: str, params: dict | None = None,
                   timeout: float = 20.0) -> dict:
        if not self.ws:
            raise RuntimeError("QQ 还没连上")
        self._seq += 1
        echo = f"dsh-{self._seq}-{uuid.uuid4().hex[:6]}"
        payload = {"action": action, "params": params or {}, "echo": echo}
        fut: asyncio.Future = asyncio.get_running_loop().create_future()
        self._pending[echo] = fut
        try:
            await self.ws.send(json.dumps(payload, ensure_ascii=False))
            raw = await asyncio.wait_for(fut, timeout)
        finally:
            self._pending.pop(echo, None)
        _check_reply(action, raw)
        return raw

    def _resolve(self, raw: dict) -> None:
        echo = raw.get("echo")
        if echo and echo in self._pending:
            fut = self._pending[echo]
            if not fut.done():
                fut.set_result(raw)

    async def send_private(self, user_id: int, text: str) -> SendResult:
        return await self._send_chunks("send_private_msg",
                                       {"user_id": int(user_id)}, text)

    async def send_group(self, group_id: int, text: str) -> SendResult:
        return await self._send_chunks("send_group_msg",
                                       {"group_id": int(group_id)}, text)

    async def _send_chunks(self, action: str, base: dict,
                           text: str) -> SendResult:
        """分段发，返回实际送达进度（C4）。

        第一段失败照常抛出（一个字没发出去，队列整条重试没问题）；
        已经发出去几段之后再失败，不抛也不装成功——返回 SendResult
        告诉 outbox：前几段他收到了（只记这部分进对话历史），
        剩下的在 remainder 里（只重试那一段，不整条重发）。
        以前这里静默 return，outbox 把整条原文记成"她说过"，
        她的记忆里包含他根本没收到的后半句。
        """
        chunks = _split(text)
        sent: list[str] = []
        for i, chunk in enumerate(chunks):
            try:
                await self.call(action, {**base, "message": chunk})
            except Exception as exc:
                if i == 0:
                    raise
                # 只重试"这一段"，不整条重发——整条会让他把前几段再看一遍。
                # 以前这段失败直接放弃，她的后半句就没了。重试两次不行再放弃。
                ok = False
                for attempt in (1, 2):
                    await asyncio.sleep(2.0)
                    try:
                        await self.call(action, {**base, "message": chunk})
                        ok = True
                        break
                    except Exception as exc2:
                        exc = exc2
                if not ok:
                    log.warning("长消息第 %d/%d 段重试后仍没发出去（前 %d 段已经"
                                "发出去了，只重试剩余段）：%s",
                                i + 1, len(chunks), i, exc)
                    return SendResult(
                        delivered_text="\n".join(sent),
                        complete=False,
                        remainder="\n".join(chunks[i:]))
            sent.append(chunk)
        return SendResult(delivered_text=text, complete=True)


def _split(text: str) -> list[str]:
    text = (text or "").strip()
    if not text:
        return []
    if len(text) <= MAX_CHUNK:
        return [text]
    parts, buf = [], ""
    for line in text.split("\n"):
        while len(line) > MAX_CHUNK:
            parts.append(line[:MAX_CHUNK])
            line = line[MAX_CHUNK:]
        if len(buf) + len(line) + 1 > MAX_CHUNK:
            if buf:
                parts.append(buf)
            buf = line
        else:
            buf = f"{buf}\n{line}" if buf else line
    if buf:
        parts.append(buf)
    return [p for p in parts if p.strip()]


# 看图的三道限制：路径白名单、禁内网、单张上限。
# url/file 完全由消息事件提供（3001 没鉴权），不设限就等于开了个任意文件读取。
#
# 本地路径有两个合法来源：
#   · NapCat 的图片缓存（napcat/cache）
#   · QQ 自己的图片目录（<dataPath>/<QQ号>/nt_qq/nt_data/Pic/...）
#     —— 补漏走 get_friend_msg_history 时，disable_get_url 一旦是 True，
#        NapCat 就拿本地路径填 url（实测这一版更是给空串 + 裸文件名）。
#        现在 _catch_up 已经改成要 http 链接（False），这条只做兜底。
_ALLOWED_FILE_ROOTS = (
    Path(__file__).resolve().parent.parent / "qq" / "napcat-dist" / "napcat" / "cache",
)
_MAX_IMAGE_BYTES = 30 * 1024 * 1024   # 单张 30MB，超过就断流


def _ip_is_internal(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    # is_global 对私有/环回/链路本地/保留/多播/未指定，以及 100.64.0.0/10
    # 那个运营商级 NAT 段，全都返回 False —— 比逐个 is_private 更严。
    return not ip.is_global


def _pinned_target(u: str) -> tuple[str, dict, dict] | None:
    """校验图片地址，并返回"钉在已验证 IP 上"的连接目标（B7）。

    返回 (fetch_url, headers, extensions)；不合法返回 None。

    别用字符串前缀判断 —— x:y@127.0.0.1、[::1]、2130706433、0x7f000001、
    172.16.0.1、100.64.0.1、nas.local、evil.127.0.0.1.nip.io 全都能穿过去。
    这里用 urlparse 拿到真正的 hostname（自动剥 userinfo 和方括号），
    再用 ipaddress 判网段；域名还要解析一次，防止 DNS 指向内网。

    防 DNS rebinding（TOCTOU）：以前校验时解析一次 DNS、httpx 连接时
    再独立解析一次——两次之间域名可以切到内网 IP。现在只解析一次，
    全部结果都校验，然后直接用验证过的 IP 建连：
      · Host 头保留原域名（虚拟主机路由不变）；
      · https 用 sni_hostname 扩展保留原域名的 SNI 和证书校验。
    """
    try:
        p = urlparse(u)
    except Exception:
        return None
    if p.scheme not in ("http", "https"):
        return None
    host = (p.hostname or "").strip().strip("[]").lower()
    if not host:
        return None

    # 能直接当 IP 解析的（包括十进制/十六进制写法，ipaddress 都认）
    try:
        ip = ipaddress.ip_address(host)
        if _ip_is_internal(ip):
            return None
        ips = [ip]
    except ValueError:
        # 域名形态的明显坏事：localhost、.local、没有点的主机名。
        # 放在 IP 解析之后：IPv6 字面量没有点，不能拿"无点"误杀它；
        # 而 2130706433 / 0x7f000001 这类写法 ipaddress 不认，落到这里
        # 照样被"无点"挡掉。
        if host == "localhost" or host.endswith(".local") or "." not in host:
            return None
        # DNS 解析出来如果指向内网，同样拒绝（防 nip.io 这类）。
        # 所有结果都要公网：混着一条内网就不能用（httpx 可能挑中它）。
        try:
            infos = socket.getaddrinfo(host, None)
        except OSError:
            return None
        ips = []
        for info in infos:
            try:
                ip = ipaddress.ip_address(info[4][0])
            except ValueError:
                continue
            if _ip_is_internal(ip):
                return None
            ips.append(ip)
        if not ips:
            return None

    # 钉 IPv4 优先：双栈域名 getaddrinfo 常把 AAAA 排前面，可本机未必
    # 有 IPv6 路由——钉死第一个结果可能连不上。v4 几乎处处可达。
    ips.sort(key=lambda a: a.version)
    ip = ips[0]
    port = p.port or (443 if p.scheme == "https" else 80)
    netloc = f"[{ip}]:{port}" if ip.version == 6 else f"{ip}:{port}"
    path = p.path or "/"
    fetch_url = f"{p.scheme}://{netloc}{path}"
    if p.query:
        fetch_url += f"?{p.query}"
    default_port = 443 if p.scheme == "https" else 80
    # IPv6 的 Host 头要带方括号（RFC 3986），裸地址有些服务器不认。
    host_lit = f"[{host}]" if ":" in host else host
    host_header = host_lit if port == default_port else f"{host_lit}:{port}"
    headers = {"Host": host_header}
    extensions = {"sni_hostname": host} if p.scheme == "https" else {}
    return fetch_url, headers, extensions


def _read_limited_file(p: Path) -> bytes | None:
    """本地图片读取（在 to_thread 里跑，B7）：白名单 + 大小 + 读盘。"""
    if not _file_allowed(p):
        log.warning("拒绝读取缓存目录以外的文件：%s", str(p)[:80])
        return None
    if not p.is_file():
        return None
    if p.stat().st_size > _MAX_IMAGE_BYTES:
        log.warning("图片太大（%.1f MB），跳过", p.stat().st_size / 1048576)
        return None
    return p.read_bytes()


def _file_allowed(p: Path) -> bool:
    """本地路径只允许两种：NapCat 的图片缓存，QQ 自己的图片目录。

    为什么还要放行 QQ 的目录：补漏走 get_friend_msg_history，NapCat 那边是
    `url: i ? e.filePath : await getImageUrl(e)` —— disable_get_url 是 True 时，
    url 可能被填成本地 filePath（<dataPath>/<QQ号>/nt_qq/nt_data/Pic/），
    跟 napcat/cache 不是一个地方。实测这一版更干脆：url 直接是空串、
    file 只有裸文件名，根本没法读。所以 _catch_up 现在要 http 链接（False），
    这条只做兜底：万一哪版 NapCat 又给本地路径，图还能看。
    """
    try:
        rp = p.resolve()
    except Exception:
        return False
    if any(rp.is_relative_to(root) for root in _ALLOWED_FILE_ROOTS):
        return True
    parts = [x.lower() for x in rp.parts]
    try:
        i = parts.index("nt_data")
    except ValueError:
        return False
    # 必须是 .../nt_qq/nt_data/Pic/<至少一层>/<文件>：
    #   · nt_qq 紧挨在 nt_data 前面（防 x\nt_qq_old\nt_data 这类拼出来的路径）
    #   · Pic 后面还有东西（防 .../nt_data/Pic 这个目录本身）
    return (i >= 1 and parts[i - 1] == "nt_qq"
            and i + 2 < len(parts) and parts[i + 1] == "pic")


async def _fetch_limited(client, u: str, headers: dict | None = None,
                         extensions: dict | None = None) -> bytes | None:
    """边下边数，超过上限立刻断流。

    不能等 client.get() 读完再判大小 —— 那时候整个响应体已经在内存里了，
    "30MB 上限"只挡得住送进视觉模型，挡不住把内存吃满。

    u 是 _pinned_target 钉好的 IP 地址；headers/extensions 保留原域名
    的 Host 和 TLS SNI（B7）。
    """
    try:
        async with client.stream("GET", u, headers=headers,
                                 extensions=extensions) as r:
            if r.status_code != 200:
                log.info("取图 HTTP %s：%s", r.status_code, u[:60])
                return None
            limit = _MAX_IMAGE_BYTES
            try:
                cl = int(r.headers.get("content-length") or 0)
                if cl > limit:
                    log.warning("图片太大（声明 %.1f MB），跳过", cl / 1048576)
                    return None
            except ValueError:
                pass
            # bytearray 原地追加：chunks 列表 + join 会在峰值时同时持有
            # 所有分块和拼好的整图两份内存。
            buf = bytearray()
            async for chunk in r.aiter_bytes(65536):
                if len(buf) + len(chunk) > limit:
                    log.warning("图片超过 %d MB，断流", limit // 1048576)
                    return None
                buf.extend(chunk)
            return bytes(buf) if buf else None
    except Exception as exc:
        log.info("取图失败 %s：%s", u[:60], exc)
        return None


# 张数上限：4 张。以前是 20 张整批下载进内存再批量推理，最坏 20×30MB =
# 600MB 峰值，一条 999 段的畸形消息能把进程顶掉。现在逐张处理
# （下载→缩图→推理→释放），峰值只有一张的量；4 张对正常聊天足够，
# 多出来的保持 [图片] 占位。
MAX_IMAGE_COUNT = 4
# 单条消息的图片总预算：64MB。单张 30MB 只挡单张，不限总量的话
# 4×30MB 照样能堆到 120MB。
MAX_IMAGE_TOTAL_BYTES = 64 * 1024 * 1024


def _image_urls(message) -> list[str]:
    """取消息段里的图片地址，最多 MAX_IMAGE_COUNT 个。

    NapCat 给的图片段长这样：
        {"type": "image", "data": {"file": "xxx.jpg", "url": "https://...", "file_size": 123}}

    取不到的也留占位（空串）——顺序必须跟文本里的 [图片] 一一对齐，
    否则第 1 张失败、第 2 张成功时，描述会贴到第 1 个 [图片] 上。
    """
    if not isinstance(message, list):
        return []
    urls: list[str] = []
    for seg in message:
        if not isinstance(seg, dict) or seg.get("type") != "image":
            continue
        data = seg.get("data") or {}
        u = str(data.get("url") or data.get("file") or "").strip()
        urls.append(u)
    return urls[:MAX_IMAGE_COUNT]


_IP_IMAGE_SSL: ssl.SSLContext | None = None


def _is_ip_literal(host: str) -> bool:
    """URL 的 host 是不是 IP 字面量（域名解析出来的不算）。"""
    try:
        ipaddress.ip_address((host or "").strip().strip("[]"))
        return True
    except ValueError:
        return False


def _image_ip_ssl_context() -> ssl.SSLContext:
    """QQ/NapCat 的图片 CDN 常给 IP 链接，证书却签给域名。

    这里只放宽“主机名必须等于这个 IP”，证书链仍然按系统 CA 校验
    （CERT_REQUIRED）——不是 verify=False。域名链接照旧走严格校验。
    """
    global _IP_IMAGE_SSL
    if _IP_IMAGE_SSL is None:
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_REQUIRED
        _IP_IMAGE_SSL = ctx
    return _IP_IMAGE_SSL


async def _fetch_image(client, u: str) -> bytes | None:
    """取一张图（下载或读本地文件）。三道限制都在这一步：

    url/file 完全由消息事件提供（3001 没有鉴权，本机任何进程都能构造事件）：
      · 本地路径只允许 NapCat 缓存和 QQ 的 nt_data/Pic —— 否则事件里写
        什么路径就能读什么文件，读出来还会被视觉模型转述成文字；
      · 只走 http(s)，且拒绝内网/回环地址 —— 否则一个 url 能把她带到
        127.0.0.1:6099 那个 NapCat WebUI 或者路由器管理页；
      · 单张上限 30MB —— 不限的话一个 4GB 文件会被整体读进内存再 base64。
    """
    if not u:
        return None
    try:
        if u.startswith(("http://", "https://")):
            # DNS 解析 + 校验是阻塞调用，移出事件循环（B7）；
            # 返回的目标钉在已验证 IP 上，httpx 不再独立解析第二次。
            target = await asyncio.to_thread(_pinned_target, u)
            if target is None:
                log.warning("拒绝内网/非法图片地址：%s", u[:80])
                return None
            fetch_url, headers, extensions = target
            # NapCat 的图片 URL 有时是 https://<CDN IP>:443/download?...，
            # 证书却是签给域名的。IP 字面量只放宽 hostname 校验，
            # 证书链仍验证；域名仍走上面传入的严格 client。
            p = urlparse(u)
            host = (p.hostname or "").strip().strip("[]")
            if p.scheme == "https":
                if _is_ip_literal(host):
                    async with httpx.AsyncClient(
                            timeout=30.0, follow_redirects=False,
                            verify=_image_ip_ssl_context()) as ip_client:
                        return await _fetch_limited(ip_client, fetch_url, headers, extensions)
                # 域名 HTTPS 不能把 URL 改写成 IP：httpcore 的主机名校验认
                # URL host，sni_hostname 扩展只改 SNI、不改校验名；改写后
                # 证书必然对不上（实测多媒体 CDN 就是这样）。_pinned_target
                # 已经校验过解析结果全是公网 IP，这里用原始域名取图。
                # 代价：校验与连接之间有一次 DNS 窗口，图片场景接受。
                return await _fetch_limited(client, u)
            return await _fetch_limited(client, fetch_url, headers, extensions)
        # 本地 stat/read_bytes 也是阻塞 IO，同样移出事件循环（B7）。
        return await asyncio.to_thread(_read_limited_file, Path(u))
    except Exception as exc:
        log.info("取图失败 %s：%s", u[:60], exc)
    return None


def _text_of(message) -> str:
    """OneBot 的 message 可能是字符串（CQ 码）或段数组。"""
    if isinstance(message, str):
        return message.strip()
    if isinstance(message, list):
        out = []
        for seg in message:
            if not isinstance(seg, dict):
                continue
            t = seg.get("type")
            data = seg.get("data") or {}
            if t == "text":
                out.append(str(data.get("text") or ""))
            elif t == "image":
                out.append("[图片]")
            elif t == "face":
                out.append("[表情]")
            elif t in ("mface", "bface"):
                out.append("[动画表情]")
            elif t == "record":
                out.append("[语音]")
            elif t == "video":
                out.append("[视频]")
            elif t == "file":
                out.append("[文件]")
            elif t == "forward":
                out.append("[转发记录]")
            elif t in ("json", "xml"):
                out.append("[分享卡片]")
            elif t == "reply":
                # 第三十八轮（外部复查）：引用段以前直接跳过，她只看到正文
                # 看不到回的是哪条，容易答非所问。至少让她知道这是引用回复。
                out.append("[引用]")
            elif t == "poke":
                out.append("[戳一戳]")
            elif t == "at":
                out.append(f"@{data.get('qq')}")
        return "".join(out).strip()
    return ""


# --------------------------------------------------------------------------- #
# 消息去重：重连那一刻，_catch_up 从 QQ 历史补回来的那条，
# 同时也会作为实时事件出现在队列里 —— 不去重她会看到这句话两遍。
# 用 message_id，不用时间戳：同一秒里发两条是正常的。
_SEEN_KEY = "qq_seen_ids"
_SEEN_MAX = 60


def _seen(store, mid: int) -> bool:
    try:
        raw = store.kv_get(_SEEN_KEY, "[]") or "[]"
        ids = json.loads(raw) if isinstance(raw, str) else list(raw)
        return int(mid) in [int(x) for x in ids]
    except Exception:
        return False


def _remember(store, mid: int) -> None:
    if not mid:
        return
    try:
        raw = store.kv_get(_SEEN_KEY, "[]") or "[]"
        ids = json.loads(raw) if isinstance(raw, str) else list(raw)
        ids = [int(x) for x in ids] + [int(mid)]
    except Exception:
        ids = [int(mid)]
    try:
        store.kv_set(_SEEN_KEY, json.dumps(ids[-_SEEN_MAX:]))
    except Exception:
        pass


def _catchup_landed(store, mid: int) -> bool:
    """第二十二轮补遗（3.2）：重试前查这条是否已落库（上次在入库后才失败）。

    防重试重复入库：on_user_text 可能先 add_message 成功、再在排回合时失败，
    这时消息已在库里，重试不能再加一遍。
    按 QQ 原始 message_id 认身份（mid 落在 meta，与全项目去重约定一致）。
    原来按 ts+文本前 50 字猜：同秒、前缀相同但全文不同的两条会误判成同一条
    →当前消息被跳过、水位照推→永久漏处理。LIKE 缩候选后解析 meta 精确比对，
    防 mid 前缀碰撞（123 误配 1234）。
    """
    if not mid:
        return False
    try:
        rows = store.db.execute(
            "SELECT meta FROM message WHERE role='user' AND meta LIKE ?",
            (f'%"mid":{mid}%',)).fetchall()
    except Exception:
        return False
    for r in rows:
        try:
            m = json.loads(r["meta"] or "{}")
        except Exception:
            continue
        if int(m.get("mid") or 0) == int(mid):
            return True
    return False


# --------------------------------------------------------------------------- #
class OneBotTransport:
    """引擎眼里的"手机屏幕"——发的每句话都进 QQ。"""

    def __init__(self, client: OneBotClient, engine):
        self.client = client
        self.engine = engine

    def _uid(self) -> int | None:
        # 只认 kv 里的 qq_owner，不读 engine.owner_chat_id。
        # 那个字段是 Telegram 的聊天 id；哪天有人把 OWNER_CHAT_ID 填成 TG 的号，
        # 这里就会把话发给一个同号乃至不存在的 QQ。
        uid = self.engine.store.kv_get("qq_owner")
        return int(uid) if uid else None

    async def send(self, text: str) -> SendResult:
        uid = self._uid()
        if not uid:
            raise RuntimeError("还没有绑定 QQ 主人（qq_owner 为空）")
        return await self.client.send_private(uid, text)

    async def typing(self) -> None:
        # QQ 没有"正在输入"接口，安静跳过。
        return None

    def show_inner_thought(self, response) -> None:
        """显示她的内心想法（只在本地终端日志，不发给对方）"""
        if not response:
            return

        parts = []
        if response.heard:
            parts.append(f"💬 听到：{response.heard}")
        if response.feel and isinstance(response.feel, dict):
            feel_label = response.feel.get("label", "")
            feel_cause = response.feel.get("cause", "")
            if feel_label:
                parts.append(f"❤️  感受：{feel_label}" + (f" ({feel_cause})" if feel_cause else ""))
        if response.want:
            parts.append(f"💭 想法：{response.want}")
        if response.guard:
            parts.append(f"⚠️  顾虑：{response.guard}")
        if response.open_loop:
            parts.append(f"🔄 未完：{response.open_loop}")

        if parts:
            log.info("=" * 60)
            for p in parts:
                log.info("  %s", p)
            log.info("=" * 60)


# --------------------------------------------------------------------------- #
async def _reader(client: OneBotClient, queue: asyncio.Queue) -> None:
    """只负责读：回执 resolve 掉，事件丢进队列。

    读写必须分开——启动时要先 get_friend_msg_history 补漏掉的消息，
    那也是一个 call，得等回执；如果读循环还在同一个任务里，回执永远等不到。

    **退出时必须往队列丢一个 None 哨兵。**
    否则主循环在 await queue.get() 上永远卡着：连接断了它不知道，
    不重连、不报错、日志一片空白，她就那样"在线着"却收不到任何消息。
    NapCat 重启、QQ 掉线、网络中断、ping 超时都会走到这里。
    """
    try:
        async for raw in client.ws:
            try:
                data = json.loads(raw)
            except Exception:
                continue
            # 合法 JSON 不一定是事件（B8）：数组/标量也解析得动，
            # 不挡的话 data.get 抛 AttributeError，被当成"连接断了"。
            if not isinstance(data, dict):
                continue
            if data.get("echo"):
                client._resolve(data)
                continue
            try:
                queue.put_nowait(data)
            except asyncio.QueueFull:
                # 不静默丢（B8）：队列满说明消费跟不上（图片处理慢、
                # 无关事件刷屏）。丢一条可能丢的就是他的消息，而不断线
                # 就不会走补漏。主动抛错 → 重连 → _catch_up 把漏的补回来。
                raise RuntimeError("QQ 事件队列溢出，主动重连并走补漏")
    finally:
        # 读循环结束（连接没了）必须放哨兵，否则主循环永远卡在 queue.get()。
        # 队列刚好满的时候哨兵不能掉在地上——丢一条旧事件也要腾出这个位置，
        # 不然那一条"连接断了"就永远传不出去。
        # 自检里有一条断言专门钉这个：拆掉它自检会红。
        try:
            queue.put_nowait(None)
        except asyncio.QueueFull:
            try:
                queue.get_nowait()
            except asyncio.QueueEmpty:
                pass
            try:
                queue.put_nowait(None)
            except asyncio.QueueFull:
                pass


async def _attach_image_descriptions(engine, text: str, message) -> str:
    """把 text 里的 [图片] 换成实际描述；取不到的那张保持原样。

    _handle 和 _catch_up 都走这里 —— 补漏的消息如果只写 [图片] 就记住 mid，
    实时事件到达时会被去重丢掉，那张图的描述就永远轮不到生成了。

    逐张处理：下载 → 缩图 → 推理 → 释放，再轮到下一张。以前是把所有图
    整批下载进列表再批量推理——原图、缩图、base64 几份内存同时驻留，
    一条多图消息能吃掉几百 MB。现在任何时刻只持有一张的量。
    """
    if "[图片]" not in text:
        return text
    # B1：两条看图路径——配了本地视觉模型走本地；没配则主模型直接看图
    # （describe_main），描述用同一种方式贴回占位符、随消息落库，
    # 记忆保留与本地路径完全一致。mock（假模型）不看图：不能让它
    # 编造图片内容，保持 [图片] 占位。
    has_local = bool((getattr(engine.settings, "vision_model", "") or "").strip())
    if not has_local and (getattr(engine.settings, "mock", False)
                          or getattr(engine, "llm", None) is None):
        return text
    from . import util as _util
    from . import vision

    urls = _image_urls(message)
    pieces = text.split("[图片]")
    rebuilt: list[str] = [pieces[0]]
    total = 0
    seen = 0
    # 图片 URL 可能是公网；本地缓存路径不走网络。这里保留 redirect 关闭，
    # 但 trust_env 不关（公网图片用户可能确实需要代理）。
    async with httpx.AsyncClient(timeout=30.0, follow_redirects=False) as client:
        for i in range(len(pieces) - 1):
            raw = None
            if i < len(urls) and total < MAX_IMAGE_TOTAL_BYTES:
                raw = await _fetch_image(client, urls[i])
                if raw and total + len(raw) > MAX_IMAGE_TOTAL_BYTES:
                    log.warning("图片总量超过 %d MB，这张不看了",
                                MAX_IMAGE_TOTAL_BYTES // 1048576)
                    raw = None
                elif raw:
                    total += len(raw)
            d = ""
            if raw:
                if has_local:
                    descs = await vision.describe(engine.settings, [raw])
                else:
                    descs = await vision.describe_main(
                        engine.llm, engine.settings, [raw])
                d = descs[0] if descs else ""
                del raw     # 这张用完就放掉，不拿着它等下一张下载
            if d:
                seen += 1
                # 不截断：整段描述都进上下文。846 字约 600 tokens，
                # 相对每轮 22K 的固定开销可以忽略。渲染侧第二十一轮起整条
                # 保真（util.oneline，不丢中段），描述不会被拦腰截断；
                # 这里 4000 字只是描述本身的生成上限。
                rebuilt.append(f"[图片：{_util.squash(d, 4000)}]")
            else:
                rebuilt.append("[图片]")      # 这张没认出来，保持原样
            rebuilt.append(pieces[i + 1])
    log.info("看了 %d 张图（共 %d 张）", seen, len(pieces) - 1)
    return "".join(rebuilt)


async def _catch_up(engine, client: OneBotClient) -> bool:
    """重连之后补上断线期间他发的消息。

    NapCat 断线不补发，那几分钟他说的话她本来永远看不到。
    这里靠 QQ 的历史记录捞回来——只捞他自己发的、比上次处理时间新的。

    返回补漏是否正常走完（C9 自查修复）：历史接口失败返回 False。
    以前失败被吞成正常返回，run_loop 照样把退避打回 2 秒——NapCat 起了
    但 QQ 没登录时，每次"连接成功"都重置退避，故障期间变成高频重连风暴。
    """
    store = engine.store
    # QQ 的补漏只认 QQ 自己绑定的人。engine.owner_chat_id 属于 Telegram，
    # 两个 ID 数字上可能碰巧相同，但绝不是同一个命名空间。
    owner = store.kv_get("qq_owner")
    if not owner:
        return True
    owner = int(owner)
    last = float(store.kv_get("qq_last_ts", 0) or 0)
    if last <= 0:
        store.kv_set("qq_last_ts", time.time())
        return True
    try:
        raw = await client.call("get_friend_msg_history", {
            "user_id": str(int(owner)), "count": 30,
            # 这里必须是 False：True 时 NapCat 不给 http 链接，只给本地
            # filePath（<dataPath>/<QQ号>/nt_qq/nt_data/Pic/...），
            # 那种路径要单独放行才能读（见 _file_allowed）。
            # 要了链接两条路都能走，哪条断了还有另一条。
            "reverse_order": False, "disable_get_url": False,
            "parse_mult_msg": False, "quick_reply": False, "reverseOrder": False,
        }, timeout=20.0)
    except Exception as exc:
        log.warning("断线补消息失败（不影响正常收发）：%s", exc)
        return False
    msgs = (raw.get("data") or {}).get("messages") or []
    # B7：count=30 是 API 取回上限。离线太久时，比这 30 条更早的消息
    # 取不回来——"没取到"不等于"没说过"。留痕让丢失可查（分页能力取决于
    # NapCat，若支持可后续改分页捞全）。
    if len(msgs) >= 30:
        log.warning("断线补漏只取回最近 %d 条，更早的消息可能未取回", len(msgs))
        store.log("catchup_gap", {"fetched": len(msgs), "cap": 30})
    missed = []
    # 第二十二轮（审查 A3）：历史接口可能重复返回同一个 message_id。
    # 以前只在进入循环时查 _seen，处理中不更新，重复 id 会两条都进 missed，
    # 于是同一句话落库两遍、甚至回两遍。这里先做批次内去重。
    seen_mids: set[int] = set()
    for m in msgs:
        if not isinstance(m, dict):
            continue
        try:
            ts = float(m.get("time") or 0)
            sender = int((m.get("sender") or {}).get("user_id") or 0)
            mid = int(m.get("message_id") or 0)
        except Exception:
            continue
        if mid:
            if mid in seen_mids:
                continue
            seen_mids.add(mid)
        # 用 >= 而不是 >：qq_last_ts 是秒级的，断线前一秒他发的最后一条
        # 和 last 同一秒时会被 > 漏掉。同一秒里已经处理过的那条靠 message_id
        # 去重（_seen），不会补两遍。
        if ts >= last and sender == int(owner) and not _seen(store, mid):
            text = _text_of(m.get("message"))
            if text:
                missed.append((ts, text, mid, m.get("message")))
    if not missed:
        return True
    # 第十四轮（外部审查 B8）：按 (ts, mid) 排序。原来裸 sort() 在前
    # 三项 (ts, text, mid) 全同时落到第四项 msg（dict），dict<dict 抛
    # TypeError，被 run_loop 外层当成"断线"→重连+退避翻倍。NapCat 历史
    # 偶发重复 message_id 时触发，补漏场景本就在重连时，易叠成小风暴。
    missed.sort(key=lambda x: (x[0], x[2]))
    # 只补最新的 5 条。
    # 断线半小时回来二十条，一次全灌进去她会答非所问（20 条并成一轮，
    # 她只会挑一句回）。更早的那十几条就让它过去——那些是他半小时前说的，
    # 现在回也没意义了。
    picked = missed[-5:]
    log.info("断线期间漏了 %d 条（只补最新的 %d 条）", len(missed), len(picked))
    picked_keys = {(t, x, m) for t, x, m, _ in picked}
    # 更早的那些也要入库（只入库、不触发回复）：跳过不等于删掉——
    # 以前它们根本进不了消息表，她永远不知道他说过那十几句话。
    # 入了库，她在这一轮的处境里就看得见全貌，要不要提由她自己决定。
    for ts, text, mid, msg in missed:
        if (ts, text, mid) in picked_keys:
            continue
        try:
            # 第二十二轮（B5）：这些旧消息可能属于已经写过日记的日子，
            # recall_boundary_ts 会把它们挡在 recent 之外。打标留痕，让
            # memory.assemble 用独立块把它们补进本轮处境（只补最近 5 条）。
            store.add_message("user", text,
                              {"late_catchup": True, "catchup_at": time.time(),
                               "mid": mid}, ts=ts)
            _remember(store, mid)
            store.log("catchup_archived", {"ts": ts, "text": text[:60]})
        except Exception:
            log.exception("断线补漏的旧消息入库失败（跳过）")
    for ts, orig_text, mid, msg in picked:
        # 第二十二轮补遗（3.2 简单版）：单条失败原地限次重试（3 次，小退避）。
        # 日常补漏失败多是瞬时的（看图超时/DB 瞬时锁/模型抖），重试一两次就好；
        # 毒消息重试 3 次仍失败才丢——有界，不无限重放、不叠重连风暴。
        for attempt in range(3):
            try:
                # 幂等守卫：重试前若这条已落库（上次入库后才失败），不重复加。
                if attempt > 0 and _catchup_landed(store, mid):
                    break
                # 第四十五轮（外部复查）：补漏里也可能有图文连发；和前一条
                # 纯文字一样，图片解析期间把合并窗口往后推，别拆成两轮。
                _hold_for_images(engine, msg)
                text = await _attach_image_descriptions(engine, orig_text, msg)
                # 带上原始时间：不然凌晨那句会被当成"刚发的"。
                # 第三十五轮（新眼睛【3】）：选中的补漏条也打 late_catchup 标——
                # 落在已写日记的日子时，recent 挡它、日记不补它，至少 24h
                # 在"断线期间旧消息"块可见可查；并留痕让丢失可审计。
                try:
                    _bnd = store.recall_boundary_ts(
                        engine.tzi,
                        getattr(engine.settings, "day_rollover_hour", 4.0))
                    if ts < _bnd:
                        store.log("catchup_after_diary",
                                  {"ts": ts, "text": str(orig_text)[:60]})
                except Exception:
                    pass
                await engine.on_user_text(
                    text, ts=ts, mid=mid,
                    meta={"late_catchup": True, "catchup_at": time.time()})
                break
            except asyncio.CancelledError:
                raise
            except Exception:
                if attempt < 2:
                    bk = float(getattr(engine.settings, "catchup_retry_backoff", 0.5))
                    log.warning("断线补漏一条处理失败，%.1fs 后重试（%d/3）",
                                bk * (attempt + 1), attempt + 1)
                    await asyncio.sleep(bk * (attempt + 1))
                else:
                    log.exception("断线补漏的一条消息重试 3 次仍失败（跳过，需人工补）")
                    store.log("catchup_item_failed",
                              {"mid": mid, "text": str(orig_text)[:60], "tries": 3,
                               "note": "限次重试耗尽，水位推进，不无限重放"})
        # 无论成败都记住并推进进度：限次重试已防风暴，宁可毒条走丢也不整批无限重放。
        if mid:
            _remember(store, mid)
        # 第三十七轮（外部复查）：与 _handle 同口径单调推进——乱序/时钟回拨
        # 时旧代码直接把水位写回更早的 ts，下次重连会重复补漏。
        store.kv_set("qq_last_ts",
                     max(float(store.kv_get("qq_last_ts", 0) or 0), ts))
    return True


async def run_loop(engine, client: OneBotClient) -> None:
    """常驻：连上、收消息、断了就重连，重连后补漏。"""
    store = engine.store
    backoff = 2.0

    while engine.running:
        queue: asyncio.Queue = asyncio.Queue(maxsize=1000)
        reader: asyncio.Task | None = None
        try:
            await client.connect()
            reader = asyncio.create_task(_reader(client, queue), name="qq-reader")
            # 每次都补：_catch_up 自己看 qq_last_ts 决定要不要补。
            # 以前这里用 first 跳过第一次，结果"关窗口两小时再开"那两小时
            # 他发的消息永远丢——qq_last_ts 明明已经持久化了。
            # C9（自查修复）：补漏**正常走完**才重置退避。_catch_up 现在
            # 把历史接口失败报成 False（以前吞掉异常假装成功）——NapCat
            # 起了但 QQ 没登录/历史接口持续失败时，退避继续翻倍，
            # 不再每次"连接成功"就把退避打回 2 秒酿成重连风暴。
            if await _catch_up(engine, client):
                backoff = 2.0
            while True:
                data = await queue.get()
                if data is None:
                    # reader 退出 = 连接没了。必须自己抛出去走重连，
                    # 否则这里会一直等一条永远不会来的消息（P0）。
                    raise RuntimeError("QQ 读循环结束（连接断了）")
                if data.get("post_type") == "notice":
                    # 一条畸形 notice 不能让整个连接断掉：这里出错就直接忽略。
                    # 以前没有这层，一个 user_id 是字符串的事件会把异常抛到外层
                    # except，被当成"连接断了"，于是重连 + backoff 翻倍。
                    try:
                        _on_notice(engine, data)
                    except Exception:
                        log.debug("notice 处理出错，忽略：%r", data, exc_info=True)
                    continue
                if data.get("post_type") != "message":
                    continue
                await _handle(engine, client, data)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.warning("QQ 连接断开（%s 秒后重连）：%s", int(backoff), exc)
            # 第四十二轮（外部复查）：先断开、再退避。旧写法把 close 放在
            # finally，退避 2~60 秒期间 ws 还是"非空"，OutboxPump 照发 →
            # 没有读协程收回执 → 每条约等满 20 秒超时才失败（第十五轮
            # A4/A2 的"立刻置 ConnectionError"被这个顺序架空了）。
            if reader:
                reader.cancel()
                try:
                    await reader
                except BaseException:
                    pass
                reader = None
            await client.close()
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, 60.0)
        finally:
            if reader:
                reader.cancel()
                try:
                    await reader
                except BaseException:
                    pass
            await client.close()


def _on_notice(engine, data: dict) -> None:
    """NapCat 把"对方正在输入"当 notice 推过来，这是判断"他还没说完"
    唯一靠得住的信号（比"多久没新消息"准得多）。

    真实事件（napcat.mjs:81498 的 gAe 类）：
        post_type   = "notice"
        notice_type = "notify"          ← 注意：不是 input_status
        sub_type    = "input_status"    ← 这个才是
        status_text = "对方正在输入..."
        event_type  = 1
        user_id     = 对方 QQ

    两个坑：
    1. 不能只读 notice_type —— 它是 "notify"，永远不含 input；
    2. status_text 为空**不代表他停了**——他打字/删除时 NapCat 会持续推
       "空状态"（实测：连着打字、删了再打，空流一直来）。所以空也算"还在打"，
       续住 hold、让它靠 typing_note_seconds 自然过期；他真停手（事件断了）
       6 秒后才开跑。以前把空当成"停了"直接清零，正好在窗口睡醒那一刻清空，
       连发就被拆成"插话"。
    """
    try:
        self_id = int(data.get("self_id") or 0)
        user_id = int(data.get("user_id") or 0)
        group_id = int(data.get("group_id") or 0)
    except (TypeError, ValueError):
        return
    if self_id and user_id and user_id == self_id:
        return                       # 自己这边打的，不算
    if group_id:
        # 群里的输入状态跟她的私聊节奏无关。她只跟他一个人聊，
        # 群里随便谁打一行字不该让她的回复卡住。
        return
    # 陌生人的输入状态也不算（B8）：只认 qq_owner。不过滤的话，
    # 随便谁在打字都能把她的回复节奏卡住。
    try:
        owner = engine.store.kv_get("qq_owner")
        if owner and user_id != int(owner):
            return
    except (TypeError, ValueError):
        pass

    status = str(data.get("status_text") or data.get("status") or "")
    # 两个字段拼一起看，notice_type 和 sub_type 谁带 input 都算
    kind = f"{data.get('notice_type') or ''} {data.get('sub_type') or ''}".lower()
    marker = "正在输入" in status
    if not (marker or "input" in kind):
        return
    # 空 status_text 也是"他还在打字"（打字/删除都会推），不是"停了"——
    # 统一当 typing=True 续 hold，靠自然过期收尾，窗口才不会在他打字时开跑。
    engine.note_typing(True)


def _hold_for_images(engine, message) -> None:
    """图片解析前把 4~5 秒合并窗口往后推（第四十五轮：实时与补漏共用）。"""
    try:
        if isinstance(message, list) and any(
                isinstance(s, dict) and s.get("type") == "image"
                for s in message):
            engine.hold_debounce(float(getattr(
                getattr(engine, "settings", None),
                "debounce_image_hold", 30.0)))
    except Exception:
        pass


async def _handle(engine, client: OneBotClient, data: dict) -> None:
    store = engine.store
    try:
        self_id = int(data.get("self_id") or client.self_id or 0)
        user_id = int(data.get("user_id") or 0)
    except (TypeError, ValueError):
        log.debug("畸形消息事件（self_id/user_id 非数字），忽略：%r", data)
        return
    if not user_id or user_id == self_id:
        return            # 自己发的，忽略

    text = _text_of(data.get("message"))
    if not text:
        # 第三十八轮（外部复查）：认不出的消息段以前静默丢——他发了东西
        # 像石沉大海，日志里也查不到。补了占位符仍为空时至少留痕。
        try:
            _types = ([s.get("type") for s in (data.get("message") or [])
                       if isinstance(s, dict)]
                      if isinstance(data.get("message"), list) else [])
        except Exception:
            _types = []
        log.info("空文本消息被跳过（message_id=%s 段类型=%s）",
                 data.get("message_id"), _types)
        store.log("qq_message_empty", {"mid": data.get("message_id"),
                                       "types": _types[:8]})
        return

    # 看图挪到所有校验之后了（见下面 owner 那段之后）——以前排在这儿，
    # 群聊和陌生人的图也会先被下载、解码、跑一遍本地视觉模型，白烧 CPU。

    message_type = data.get("message_type")
    is_private = message_type == "private"

    # 群聊一律不处理。
    # 她只在私聊里说话——transport.send 走的是 send_private_msg，
    # 群里 @ 她一句，她私下回你，这在群里看就是"她没理人"，
    # 而且会把群消息混进你们两个人的对话里。
    if not is_private:
        log.info("群聊消息不处理（她只私聊）")
        return

    # 去重：重连那一刻，_catch_up 会从 QQ 历史里补回他刚发的那条，
    # 而它同时也躺在实时事件队列里 —— 同一句会进引擎两次，
    # 她在提示词里看到两遍【他这轮连着发的】，会回一句"你发了两遍？"。
    # 用 message_id 而不是时间戳：同一秒里发两条是完全可能的。
    try:
        mid = int(data.get("message_id") or 0)
    except (TypeError, ValueError):
        log.debug("畸形消息事件（message_id 非数字），忽略：%r", data)
        return
    if mid and _seen(store, mid):
        log.info("重复消息（补漏和实时撞了），跳过 message_id=%s", mid)
        return
    # 注意：mid 的"已处理"标记挪到处理成功之后才写（见下面 else 分支）。
    # 以前先写标记再处理——处理到一半崩掉，补漏机制因 _seen 跳过这条，
    # 它就永久丢了。后移之后，崩了还能靠重连补漏捞回来。

    owner = store.kv_get("qq_owner")
    # 第十四轮（外部审查 B6）：预设主人 QQ_OWNER_ID 优先于"先到先得"。
    # 第二十一轮（独立审查 P2-5）：预设真正优先——配了它就以它为准，覆盖任何
    # 旧绑定（原来 `if not owner and preset` 只在空库生效，已被陌生人绑定就覆盖
    # 不了，与"预设优先"的注释不符）。默认 0 时行为不变（第一个私聊的人绑定为主人）。
    preset = int(getattr(getattr(engine, "settings", None), "qq_owner_id", 0) or 0)
    if preset and int(owner or 0) != preset:
        owner = preset
        store.kv_set("qq_owner", preset)
        log.info("按预设 QQ_OWNER_ID 绑定主人 QQ=%s", preset)
    if owner and int(owner) != user_id:
        log.info("忽略非主人 QQ %s", user_id)
        return
    if not owner:
        store.kv_set("qq_owner", user_id)
        log.info("已绑定主人 QQ=%s", user_id)
    if engine.owner_chat_id is None:
        # 让 handle_command / 心跳那些看 engine.owner_chat_id 的地方也知道绑了。
        # 注意只写不读：_uid 和上面的 owner 判断一律以 kv.qq_owner 为准，
        # 免得被 Telegram 的 chat id 污染（同号发错人）。
        engine.owner_chat_id = user_id if not owner else int(owner)

    # 看图：到这里才是"确认私聊 + 确认主人 + 确认不是重复"之后。
    # 放在校验前面的话，群里任何人发一张图都会触发下载 + 本地推理。
    # 具体逻辑和 _catch_up 共用 _attach_image_descriptions，避免两份实现走偏。
    # 第三十八轮（外部复查）：图片下载+缩图+推理要 4~15 秒，先到的文字会
    # 先触发 4~5 秒合并窗口 → 图文被拆成两轮。解析期间把窗口往后推（有上限），
    # 让同一串图文并成一轮。（第四十五轮抽成 _hold_for_images，补漏共用。）
    _hold_for_images(engine, data.get("message"))
    text = await _attach_image_descriptions(engine, text, data.get("message"))

    if text.startswith("/"):
        cmd = text.split()[0].lower()
        if cmd in COMMANDS:
            await engine.handle_command(text, None)
            if mid:
                _remember(store, mid)
            return
        log.info("不认识的命令 %s，当普通消息处理", cmd[:20])

    try:
        # 第四十四轮（外部复查）：实时消息也把 mid 落进 meta——补漏的
        # _catchup_landed 按 meta 里的 mid 认"这条是否已入库"；不传的话，
        # 崩溃重启后补漏认不出它，会重复入库、重复回复。
        await engine.on_user_text(text, mid=mid)
    except asyncio.CancelledError:
        raise
    except Exception:
        log.exception("处理一条 QQ 消息失败（30 秒后她会再看一眼）")
        try:
            # 第二十二轮（A4）：同 Telegram——异常兜底必须保证消息真的在库里，
            # 不能只把文本挂在内存 pending_burst 上。
            if text and not text.startswith("/"):
                fail_ts = float(data.get("time") or time.time())
                last = store.last_message() or {}
                already = (
                    str(last.get("role")) == "user"
                    and str(last.get("text") or "") == str(text)
                    and abs(float(last.get("ts") or 0) - fail_ts) < 1.0
                )
                if not already:
                    store.add_message("user", text,
                                      {"mid": mid} if mid else None,
                                      ts=fail_ts)
            store.patch_state({"pending_turn_at": time.time() + 30,
                               "pending_burst": [text],
                               "pending_proactive": False,
                               # 第十八轮（B20）：显式标 retry，免得残留的 wait
                               # reason 让续跑误注入"接着你自己刚才的话"。
                               "pending_reason": "retry",
                               "pending_turn_id": None, "pending_base_id": None,
                               "proactive_wait_attempts": 0})
        except Exception:
            pass
    else:
        # 处理成功才算"这条过掉了"：进度和去重标记在这里写。
        # 第四十四轮（外部复查）：先记 seen 再推水位——若崩在两行之间，
        # 宁可 seen 拦住（不重复），也不让水位先走、补漏再捞一次。
        if mid:
            _remember(store, mid)
        try:
            # 第十七轮补遗（C18）：水位单调推进，乱序/时钟回拨不让进度倒退致补漏重复。
            msg_ts = float(data.get("time") or time.time())
            prev_ts = float(store.kv_get("qq_last_ts", 0) or 0)
            store.kv_set("qq_last_ts", max(prev_ts, msg_ts))
        except Exception:
            pass
