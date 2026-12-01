"""离线模拟：不用 key、不开 Telegram，跑一整天看她会不会崩。

把 time.time 与 asyncio.sleep 换成一个可以快进的假时钟，
然后用一段脚本化的"他"去戳她，观察决策、延迟、主动消息是否自洽。
"""

from __future__ import annotations

import asyncio
import time as _time

from . import util
from .config import Settings
from .engine import Engine
from .llm import EchoLLM
from .store import Store


class FakeClock:
    def __init__(self, start: float):
        self.t = start

    def now(self) -> float:
        return self.t

    async def sleep(self, delay: float, *args, **kwargs) -> None:
        self.t += max(0.0, float(delay or 0))
        await _REAL_SLEEP(0)


_REAL_SLEEP = asyncio.sleep
_REAL_TIME = _time.time


async def run_simulation(settings: Settings, hours: float = 14.0) -> int:
    settings = Settings(**{**settings.__dict__})
    settings.mock = True
    settings.db_path = ":memory:"
    settings.heartbeat_tick = 300.0

    tzi = util.tz(settings)
    base_dt = util.local(_REAL_TIME(), tzi).replace(hour=8, minute=0, second=0, microsecond=0)
    start = base_dt.timestamp()

    clock = FakeClock(start)
    _time.time = clock.now  # type: ignore[assignment]
    asyncio.sleep = clock.sleep  # type: ignore[assignment]

    store = Store(":memory:")
    llm = EchoLLM(seed=11)
    engine = Engine(settings, store, llm, _SilentTransport(), tzi)

    script = [
        (0.30, "在吗"),
        (0.40, "问你个事"),
        (0.45, "算了 你先忙"),
        (2.10, "在干嘛"),
        (2.20, "人呢"),
        (5.30, "今天怎么样"),
        (9.00, "我要睡了"),
    ]
    sent_script = 0
    events: list[str] = []

    try:
        await engine.boot(seed="模拟用的人格", background=False)
        events.append(f"启动：{engine.card.get('name')}")

        step = 0.25  # 小时
        total = max(1, int(hours / step))
        for i in range(total):
            elapsed = i * step
            while sent_script < len(script) and script[sent_script][0] <= elapsed:
                text = script[sent_script][1]
                events.append(f"[他] {util.clock_str(clock.now(), tzi)} {text}")
                await engine.on_user_text(text)
                sent_script += 1
                await _REAL_SLEEP(0)

            clock.t += step * 3600
            await engine.heartbeat.tick()
            await engine.outbox.pump()
            await _REAL_SLEEP(0)

        # 收尾：把队列里剩的发完
        for _ in range(120):
            clock.t += 60
            await engine.outbox.pump()
            await _REAL_SLEEP(0)

        report = _report(store, engine, events, engine.schedule.day(clock.now()))
        # said 必须在 shutdown 之前算：shutdown 会关库（A12），
        # 放到 finally 后面读就是 "Cannot operate on a closed database"。
        said = sum(1 for m in store.recent_messages(500) if m["role"] == "her")
    finally:
        _time.time = _REAL_TIME  # type: ignore[assignment]
        asyncio.sleep = _REAL_SLEEP  # type: ignore[assignment]
        # 异常路径也要收尾（B12）：以前 finally 只恢复时钟，boot/循环
        # 中途炸了就不 shutdown，后台任务和连接全悬着。shutdown 幂等
        # （A12），收尾只在这里做一次。
        engine.running = False
        try:
            await engine.shutdown()
        except Exception:
            pass

    print(report)
    if said == 0:
        print("\n!! 一整天她一句话都没发出来——管道断了，看上面的决策分布。")
        return 1
    return 0


def _report(store: Store, engine: Engine, events: list[str], day: str) -> str:
    lines = ["=" * 66, "离线模拟结束", "=" * 66]
    lines += events[:40]

    lines.append("\n--- 她的消息 ---")
    for m in store.recent_messages(200):
        if m["role"] != "her":
            continue
        lines.append(f"  {util.clock_str(m['ts'], engine.tzi)}  {m['text'][:80]}")

    lines.append("\n--- 决策分布 ---")
    kinds: dict[str, int] = {}
    for row in store.recent_logs(500):
        kinds[row["kind"]] = kinds.get(row["kind"], 0) + 1
    for k, v in sorted(kinds.items(), key=lambda x: -x[1]):
        lines.append(f"  {k:<16}{v}")

    lines.append("\n--- 未生效的后续 ---")
    lines.append(f"  待发队列剩余：{store.pending_count()}")
    lines.append(f"  今日事件：{len(store.events_today(day))}")
    lines.append(f"  用户画像键数：{len(store.user_model())}")
    lines.append(f"  事实条数：{len(store.recent_facts(100))}")
    lines.append("=" * 66)
    return "\n".join(lines)


class _SilentTransport:
    async def send(self, text: str) -> None:
        return None

    async def typing(self) -> None:
        return None
