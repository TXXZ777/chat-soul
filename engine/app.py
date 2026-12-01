"""组装与命令行入口。"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import shutil
import sys
import time
from logging.handlers import RotatingFileHandler
from pathlib import Path

from . import config, console, memory, persona, util, weight
from .config import ROOT, Settings, describe
from .engine import Engine
from .llm import build_llm
from .onebot import OneBotClient, OneBotTransport, run_loop as qq_loop
from .schedule import LifeSchedule
from .store import Store, normalize_relationship
from .telegram import TelegramAPI, TelegramTransport, poll_loop

log = logging.getLogger("engine")


# --------------------------------------------------------------------------- #
def setup_logging(settings: Settings) -> None:
    fmt = logging.Formatter("%(asctime)s %(levelname)-7s %(name)s | %(message)s", "%m-%d %H:%M:%S")

    root = logging.getLogger()
    root.setLevel(getattr(logging, str(settings.log_level).upper(), logging.INFO))
    # 第十七轮补遗（C19）：关闭旧 handler 再清，避免重复调用泄漏文件句柄。
    for h in list(root.handlers):
        root.removeHandler(h)
        try:
            h.close()
        except Exception:
            pass

    stream = logging.StreamHandler(sys.stdout)
    stream.setFormatter(fmt)
    root.addHandler(stream)

    try:
        path = Path(settings.db_path).parent
        path.mkdir(parents=True, exist_ok=True)
        file = RotatingFileHandler(path / "engine.log", maxBytes=2_000_000,
                                   backupCount=3, encoding="utf-8")
        file.setFormatter(fmt)
        root.addHandler(file)
    except Exception:
        # 写不了日志文件不算致命，控制台照常输出
        pass

    # httpx 的 INFO 会把完整请求 URL 打出来 —— 而 Telegram 的 URL 里带着
    # bot token（https://api.telegram.org/bot<token>/getUpdates），
    # 等于把密钥明文写进 engine.log。实测 1185 行日志里 904 行带 token。
    for noisy in ("httpx", "httpcore", "websockets", "asyncio"):
        logging.getLogger(noisy).setLevel(logging.WARNING)


def _scrub_engine_log(settings: Settings) -> None:
    """第二十二轮（#6）：reset 同时擦掉 engine.log（含"发出/回合"原文）+ 轮转备份。

    原来 reset 只清库表，engine.log 里仍躺着历史对话原文（"scrub"承诺不成立）。
    先关文件 handler 释放句柄（Windows 下开着删不掉），删不掉就清空内容，
    再重建一个新 handler 让后续日志继续记。
    """
    path = Path(settings.db_path).parent
    root = logging.getLogger()
    for h in list(root.handlers):
        if isinstance(h, RotatingFileHandler):
            root.removeHandler(h)
            try:
                h.close()
            except Exception:
                pass
    targets = [path / "engine.log"] + list(path.glob("engine.log.*"))
    _scrub_failed = []
    for p in targets:
        try:
            if p.exists():
                p.unlink()
        except OSError:
            try:
                with open(p, "w", encoding="utf-8"):
                    pass
            except OSError:
                # 第二十二轮（P3-20）：删不掉也清不掉（外部进程拒绝写/删占用）→
                # 不再静默，留痕告警（日志原文可能残留）。
                _scrub_failed.append(str(p))
    if _scrub_failed:
        log.warning("reset 擦日志不净（被占用，原文可能残留）：%s", _scrub_failed)
    try:
        path.mkdir(parents=True, exist_ok=True)
        fh = RotatingFileHandler(path / "engine.log", maxBytes=2_000_000,
                                 backupCount=3, encoding="utf-8")
        fh.setFormatter(logging.Formatter(
            "%(asctime)s %(levelname)-7s %(name)s | %(message)s", "%m-%d %H:%M:%S"))
        root.addHandler(fh)
    except Exception:
        pass


def _open(settings: Settings, *, readonly: bool = False):
    db_path = settings.db_path
    # 第二十一轮（独立审查 P2-4）：只读命令（status/memory/preview）遇上还没初始化
    # 的库——mode=ro 打不开不存在的文件会直接 traceback，用户以为项目坏了。
    # 改用空内存库优雅显示"还没有数据"，不在磁盘建文件（只读语义不变）。
    if readonly and db_path != ":memory:":
        p = Path(db_path)
        # B16：只读命令遇到“存在但零字节/还没建表”的库，mode=ro 下查询
        # 会 no such table。空库按“还没有数据”处理，不为了看一眼建文件。
        try:
            empty = (not p.exists()) or p.stat().st_size == 0
        except OSError:
            empty = False
        if empty:
            db_path = ":memory:"
    store = Store(db_path, readonly=readonly)
    # 各表的保留上限从配置来（.env 里 STYLE_NOTE_CAP / LIFE_EVENT_CAP / TURN_LOG_CAP）
    try:
        store.caps["style_note"] = int(settings.style_note_cap)
        store.caps["life_event"] = int(settings.life_event_cap)
        store.caps["turn_log"] = int(settings.turn_log_cap)
        store.caps["fact"] = int(getattr(settings, "fact_cap", 150))
    except Exception:
        pass
    llm = build_llm(settings)
    tzi = util.tz(settings)
    try:
        store.set_timezone(tzi, getattr(settings, "day_rollover_hour", 4.0))
    except Exception:
        pass
    return store, llm, tzi


# --------------------------------------------------------------------------- #
async def cmd_init(settings: Settings) -> int:
    store, llm, tzi = _open(settings)
    try:
        try:
            card = await persona.ensure(llm, store, settings.seed, settings.hint,
                                        settings=settings)
        except RuntimeError as exc:
            # 人格生成失败（模型返回了垃圾）—— 给一段人话，而不是 traceback
            print(f"\n{exc}\n", file=sys.stderr)
            return 4
        print("\n她就是这个人了：")
        print(f"  名字   {card.get('name')}  {card.get('age')} 岁  {card.get('city')}")
        print(f"  一句话 {card.get('one_line')}")
        print(f"\n  自述   {str(card.get('self'))[:600]}")
        print(f"\n  语气   {str(card.get('voice'))[:600]}")
        print(f"\n  规则   " + "；".join(str(r) for r in (card.get("rules") or [])[:5]))
        print()

        sched = LifeSchedule(store, settings, tzi)
        plan = await sched.ensure(llm, card)
        print("今天的安排：")
        print(console._dump_day(plan))
        return 0
    finally:
        await llm.aclose()
        store.close()


async def cmd_reload(settings: Settings) -> int:
    """改完 persona.json 跑这个：让新的人格盖掉数据库里的旧卡，记忆不动。

    允许在她运行中执行（README 的热重载承诺）：只写 persona 表，引擎下一次
    ensure_day/assemble 会从库里读到新卡。SQLite 事务保证单行写入原子。
    """
    store, llm, tzi = _open(settings)
    try:
        fixed = persona.read_fixed(settings)
        if fixed is None:
            print(f"没找到可用的 {settings.persona_json}，无法重载。", file=sys.stderr)
            return 2
        # 第十八轮（B18）：与 init 同口径——不像完整人格的卡不重载，
        # 免得手工编辑半截/兜底卡盖掉库里的好人格。
        if not persona._looks_valid(fixed):
            print("这张卡不像一份完整人格（名字是兜底「她」或自述为空），不重载。",
                  file=sys.stderr)
            return 2
        store.save_persona(fixed, version=int(fixed.get("version") or 2))
        print(f"已重载：{persona.summary_line(fixed)}（记忆保留）")
        return 0
    finally:
        await llm.aclose()
        store.close()


def _looks_like_db_backup(p: Path) -> bool:
    """是不是"她"的库备份：目录里得有 engine.db*，文件本身得是 engine.db*。

    第三十九轮（外部复查 #8b）：--purge 原来把库目录/项目 data 下所有
    backup_* 整个 rmtree，一个无关的 backup_photos/ 也会被误删。
    """
    try:
        if p.is_dir():
            return any((p / n).exists() for n in
                       ("engine.db", "engine.db-wal", "engine.db-shm"))
        return p.name.startswith("engine.db")
    except OSError:
        return False


def _stale_copies(settings: Settings) -> list[Path]:
    """reset 只清"正在用的那个库"。磁盘上通常还躺着几份副本：

      · 手动备份（backup_YYYYMMDD/）—— 里面是一整个完整的旧库，连 wal 一起
      · 迁移残留（engine.db.old_*、engine.db-wal.old_*）
      · 从 U 盘拷进来的旧存档（_u盘旧存档_*，旧格式的 history/save_data）

    这些都不归 reset 管，但如果只清主库却不提它们，人很容易以为"她忘了"，
    实际上磁盘上还留着完整的对话。所以这里把它们找出来，默认只报告，
    加 --purge 才真删。
    """
    db = Path(settings.db_path)
    base = db.parent
    out: list[Path] = []
    # 只在两个确定的根目录里找：库所在目录、项目里的 data/。
    # 以前还扫了 Path.cwd() 和它的上一级 —— 那样在别的目录执行
    # `python 路径\run.py reset --purge` 时，那个目录里同名的
    # backup_* / _u盘旧存档_* 会被整个 rmtree 掉。
    for root in dict.fromkeys([base, ROOT / "data"]):
        for pat in ("backup_*", "engine.db.old_*", "engine.db-shm.old_*",
                    "engine.db-wal.old_*"):
            try:
                for p in sorted(root.glob(pat)):
                    # 第三十九轮（外部复查 #8b）：backup_* 只收真库备份，
                    # 同名无关目录（如 backup_photos/）不进 purge 清单。
                    if pat == "backup_*" and not _looks_like_db_backup(p):
                        continue
                    out.append(p)
            except OSError:
                pass
    for root in dict.fromkeys([base, ROOT / "data", ROOT]):
        try:
            for p in sorted(root.glob("_u盘旧存档_*")):
                if p not in out:
                    out.append(p)
        except OSError:
            pass
    return [p for p in out if p != db and p.exists()]


async def cmd_reset(settings: Settings, purge: bool = False) -> int:
    """清空两个人的全部经历，人格仍然来自 persona.json，不重新生成。"""
    # B12：QQ 在线时拒绝 reset——wipe 与引擎写入并发会留下残影。
    lock = _acquire_instance_lock(settings)
    if lock is None:
        print("她正在 QQ 上运行：先关掉窗口再 reset。", file=sys.stderr)
        return 6
    # 第十五轮（外部审查 A2）：内存库上 reset 无意义（清的是空内存库），而
    # --purge 会按 Path(":memory:").parent="." 去删项目根/data 下的真实历史
    # 备份——"备份被删了，主记忆还在"。缺 key 自动 mock 会把 db 切成 :memory:，
    # 这里直接拒绝，要求修好 DB_PATH/key 再来。
    if settings.db_path == ":memory:":
        _release_instance_lock(lock)
        print("reset 需要持久库：当前是内存库（多半缺 API key 被自动 mock）。",
              file=sys.stderr)
        print("  修好 DB_PATH 或 DEEPSEEK_API_KEY 后重跑；这次什么都没删。",
              file=sys.stderr)
        return 7
    store, llm, tzi = _open(settings)
    try:
        n = store.message_count()
        try:
            store.wipe_memory()
            # 第十六轮补遗（B11）：记忆清空，"这段关系"从今天重新算起。
            store.kv_set("known_since", time.time())
        except RuntimeError as exc:
            # 删到一半就回滚了：内存库和磁盘库都还是原来的，重跑一次就行。
            print(f"\n{exc}\n", file=sys.stderr)
            print("  这次什么都没删。等一会儿重跑一次 reset 就好。", file=sys.stderr)
            return 5
        # 第二十二轮（#6）：擦掉 engine.log（含历史对话原文）+ 轮转备份。
        _scrub_engine_log(settings)
        if not getattr(store, "_vacuum_ok", True):
            print("\n[!] 清空时有其他程序开着库（DB 浏览器/status/体检等），物理擦除可能不净："
                  "\n    旧数据页可能仍残留在 .db 文件里。关闭那些连接后重跑 reset 可彻底擦除。",
                  file=sys.stderr)
        try:
            card = await persona.ensure(llm, store, settings.seed, settings.hint,
                                        force=True, settings=settings)
        except RuntimeError as exc:
            # 记忆已经清了，人格又生成失败 —— 至少给一段人话，
            # 别让用户在一屏 traceback 里猜"我是不是把她清没了"。
            print(f"\n记忆已清空，但人格没重新生成成功：\n{exc}\n", file=sys.stderr)
            print("  persona.json 还在的话她还是原来那个人；不在的话修好 key 再跑 "
                  "python run.py init。", file=sys.stderr)
            return 4
        print(f"已清空 {n} 条消息与全部记忆。")
        print(f"她还是：{persona.summary_line(card)}（人格来自 {settings.persona_json}，没有变）")

        stale = _stale_copies(settings)
        if stale and purge:
            print("\n清理磁盘上的历史副本：")
            for p in stale:
                try:
                    if p.is_dir():
                        shutil.rmtree(p)
                    else:
                        p.unlink()
                    print(f"  已删除  {p}")
                except OSError as exc:
                    print(f"  删不掉  {p}（{exc}）")
        elif stale:
            print("\n注意：下面这些地方还有她的历史，reset 不会动它们：")
            for p in stale:
                kind = "目录" if p.is_dir() else "文件"
                try:
                    size = (sum(f.stat().st_size for f in p.rglob("*") if f.is_file())
                            if p.is_dir() else p.stat().st_size)
                except OSError:
                    size = 0
                print(f"  [{kind}] {p}  ({size / 1024 / 1024:.1f} MB)")
            print("\n  想连这些一起删：python run.py reset --purge")
            print("  只想删其中一部分：手动删上面的路径就行，reset 之后删也不会影响她。")
        return 0
    finally:
        await llm.aclose()
        store.close()
        _release_instance_lock(lock)


async def cmd_status(settings: Settings) -> int:
    # 第十九轮（A7 最小只读化）：状态页纯读，readonly 打开——不建表/不迁移/
    # 不重建 day_index，QQ 在线时跑 status 不会跨进程写。
    store, llm, _ = _open(settings, readonly=True)
    try:
        # 空库还没 boot 过时 persona 表是空的，但 persona.json 里已经有她；
        # 状态页不该显示"还没生成"，否则看着像换了个人。
        card = store.persona() or persona.read_fixed(settings)
        print(describe(settings))
        print("-" * 50)
        print(f"人格      {persona.summary_line(card) if card else '（还没生成）'}")
        print(f"消息条数  {store.message_count()}")
        # 空库也把她实际会用的初始读数显示出来，别让 {} 看着像关系没接上。
        print(f"关系      {store.relationship() or normalize_relationship({})}")
        print(f"运行状态  {store.state()}")
        print(f"待发队列  {store.pending_count()}")
        for row in store.recent_logs(12):
            print(f"  {util.clock_str(row['ts'], util.tz(settings))} [{row['kind']}] {row['note'][:120]}")
        return 0
    finally:
        await llm.aclose()
        store.close()


async def cmd_console(settings: Settings) -> int:
    # A1 / A7-console：先拿实例锁，再决定用可写库还是只读观察者。
    # 以前先 _open() 建 Store、Engine 构造里 set_timezone() 还可能重建
    # day_index，锁却还没拿——QQ 在线时 console 仍会跨进程写共享库。
    lock = _acquire_instance_lock(settings)
    standalone = lock is not None
    try:
        store, llm, tzi = _open(settings, readonly=not standalone)
    except BaseException:
        if lock is not None:
            _release_instance_lock(lock)
        raise
    engine = Engine(settings, store, llm, console.ConsoleTransport(), tzi)
    engine.standalone = standalone
    if not standalone:
        print("\n[!] QQ 正在运行：本终端只观察（只读库），不回收/不抢话/不主动开口。\n",
              file=sys.stderr)
    try:
        await console.run_console(engine)
    except (KeyboardInterrupt, asyncio.CancelledError):
        pass
    finally:
        # 不管怎么退出（正常 /quit、Ctrl+C、异常），都要关掉她 ——
        # 只接 KeyboardInterrupt 的话，别的异常会让 store/llm 一直开着。
        try:
            await asyncio.shield(engine.shutdown())
        except BaseException:
            pass
        if lock is not None:
            _release_instance_lock(lock)
    return 0


async def cmd_bot(settings: Settings) -> int:
    """Telegram 入口：和 qq 一样先拿单实例锁（A2）。

    bot 和 qq 不会同时跑，但以前只有 qq 拿锁：两个 bot 进程、或 bot 与
    qq 各开一个窗口，都会抢消息、把同一句话发两遍、互相覆盖状态。
    共用同一把锁，谁先起谁持有。
    """
    lock = _acquire_instance_lock(settings)
    if lock is None:
        print("已经有一个她在跑了（单实例锁被占用）。\n"
              "  bot 和 qq 共用一把锁：两个进程会抢消息、把同一句话发两遍。\n"
              "  先关掉另一个窗口，再启动这个。", file=sys.stderr)
        return 6
    try:
        return await _cmd_bot_locked(settings)
    finally:
        _release_instance_lock(lock)


async def _cmd_bot_locked(settings: Settings) -> int:
    if not settings.bot_token:
        print("缺少 TELEGRAM_BOT_TOKEN。请写进 .env 或环境变量后重试。", file=sys.stderr)
        return 2

    try:
        store, llm, tzi = _open(settings)
    except Exception as exc:
        print(f"数据库打不开：{exc}\n  路径：{settings.db_path}", file=sys.stderr)
        return 3

    api = TelegramAPI(settings.bot_token, proxy=settings.telegram_proxy)
    transport = TelegramTransport(api, None)  # type: ignore[arg-type]
    engine = Engine(settings, store, llm, transport, tzi)
    transport.engine = engine

    print("\n正在启动……她得先给自己排今天的事，第一次大概二三十秒，别关窗口。\n")
    try:
        await engine.boot(settings.seed, settings.hint)
    except Exception as exc:
        print(f"\n启动失败：{type(exc).__name__}: {exc}", file=sys.stderr)
        print("  · 如果是 key / 网络问题，先跑：python run.py check", file=sys.stderr)
        await api.aclose()
        await llm.aclose()
        store.close()
        return 4

    print("\n" + "=" * 62)
    print(f"她在线了：{persona.summary_line(engine.card)}")
    print(describe(settings))
    print("  去 Telegram 找你的 bot，发条消息。第一条发的人就是「他」。")
    print("=" * 62 + "\n")
    log.info("开始轮询 Telegram")

    poll = asyncio.create_task(poll_loop(engine, api))
    try:
        await poll
    except KeyboardInterrupt:
        pass
    finally:
        poll.cancel()
        # 先等它真的停下来再关 api/engine：只 cancel 不 await 的话，
        # 它还在跑，关闭后醒来会撞上已关闭的连接（异常还发不出去）。
        # Ctrl-C 时主任务已经被取消，await 会立刻再抛 CancelledError
        # （BaseException，下面的 except Exception 抓不住），engine.shutdown()
        # 就永远轮不到。所以每一步都单独兜住。
        try:
            await asyncio.shield(asyncio.gather(poll, return_exceptions=True))
        except BaseException:
            pass
        for step in (api.aclose(), engine.shutdown()):
            try:
                await asyncio.shield(step)
            except BaseException:
                pass
    return 0


def _acquire_instance_lock(settings: Settings):
    """单实例锁（qq / bot / compact 共用）。

    两个进程接同一个 NapCat（或同一个 Telegram bot）、写同一个库：会抢消息、
    把同一句话发两遍、互相覆盖状态。SQLite 的写锁只保证"不写坏"，
    不保证"只有一个她在线"。compact 这类会删原话的维护命令也必须拿它——
    和在线的她同时跑会互相踩（A1）。

    用操作系统文件锁（Windows msvcrt / POSIX fcntl）：进程崩溃或被杀时
    锁由系统自动释放，不会留下要手动删的死锁文件。锁文件本身不删——
    删文件反而会给两个进程各自新建一把锁的竞态窗口。
    返回持有的文件对象（要一直拿到进程退出）；拿不到返回 None。
    """
    if settings.db_path == ":memory:":
        path = ROOT / ".her-qq.lock"
    else:
        path = Path(settings.db_path).parent / ".her-qq.lock"
    fh = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fh = open(path, "a+")
        fh.seek(0)
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        return fh
    except OSError:
        if fh is not None:
            try:
                fh.close()
            except Exception:
                pass
        return None


def _release_instance_lock(fh) -> None:
    if fh is None:
        return
    try:
        fh.seek(0)
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
    except OSError:
        pass
    finally:
        try:
            fh.close()
        except Exception:
            pass


async def cmd_qq(settings: Settings) -> int:
    """QQ 入口：先拿单实例锁，再走真正的启动流程。

    锁必须在开库之前拿：Engine.boot 会回收在途消息（recover_sending），
    两个进程同时开库会抢这一步，把同一条话认领两遍。
    """
    lock = _acquire_instance_lock(settings)
    if lock is None:
        print("已经有一个她在接 QQ 了（单实例锁被占用）。\n"
              "  两个进程接同一个 NapCat 会抢消息、把同一句话发两遍。\n"
              "  先关掉另一个窗口，再启动这个。", file=sys.stderr)
        return 6
    try:
        return await _cmd_qq_locked(settings)
    finally:
        _release_instance_lock(lock)


async def _cmd_qq_locked(settings: Settings) -> int:
    """接 QQ：OneBot 11（NapCat）。

    NapCat 那边要开"正向 WebSocket"，默认 ws://127.0.0.1:3001。
    这里连过去，收私聊消息，用她的引擎回。
    """
    try:
        store, llm, tzi = _open(settings)
    except Exception as exc:
        print(f"数据库打不开：{exc}\n  路径：{settings.db_path}", file=sys.stderr)
        return 3

    client = OneBotClient(settings.qq_ws, settings.qq_token, settings.qq_self_id)
    transport = OneBotTransport(client, None)  # type: ignore[arg-type]
    engine = Engine(settings, store, llm, transport, tzi)
    transport.engine = engine

    print("\n正在启动……她得先给自己排今天的事，第一次大概二三十秒，别关窗口。\n")
    try:
        await engine.boot(settings.seed, settings.hint)
    except Exception as exc:
        print(f"\n启动失败：{type(exc).__name__}: {exc}", file=sys.stderr)
        print("  · 如果是 key / 网络问题，先跑：python run.py check", file=sys.stderr)
        await client.close()
        await llm.aclose()
        store.close()
        return 4

    print("\n" + "=" * 62)
    print(f"她在线了：{persona.summary_line(engine.card)}")
    print(describe(settings))
    print(f"  QQ 通道：{settings.qq_ws}")
    print("  去 QQ 找她发消息。第一条发的人就是「他」。")
    print("=" * 62 + "\n")

    task = asyncio.create_task(qq_loop(engine, client))
    try:
        await task
    except KeyboardInterrupt:
        pass
    finally:
        task.cancel()
        # 同 cmd_bot：先等被取消的循环任务真的停下来，再关连接和引擎。
        try:
            await asyncio.shield(asyncio.gather(task, return_exceptions=True))
        except BaseException:
            pass
        for step in (client.close(), engine.shutdown()):
            try:
                await asyncio.shield(step)
            except BaseException:
                pass
    return 0


async def cmd_preview(settings: Settings, which: str = "turn") -> int:
    """把这一刻真正发给模型的提示词原样打印出来。

    想确认"到底有没有写死台词"，看这个最直接。
    """
    from . import memory, prompts
    from .engine import Engine

    # 真只读（B11）：mode=ro 开库 + dry boot 不写人格，
    # "preview 不改库"不再是口头承诺。库文件还不存在时退到内存库——
    # 反正没记忆可看，不能为了"看一眼"先建一个库。
    try:
        store, llm, tzi = _open(settings, readonly=True)
    except Exception:
        store, llm, tzi = _open(Settings(**{**settings.__dict__,
                                            "db_path": ":memory:"}))
    eng = Engine(settings, store, llm, _NullTransport(), tzi)
    try:
        await eng.boot(background=False, dry=True)
        scene = memory.assemble(eng, trigger="user", burst=["（示例）你现在在干嘛"])
        system = prompts.persona_system(scene, scene.card, scene.style_notes)
        unified = str(getattr(settings, "pipeline", "legacy")).lower() == "unified"
        if which == "proactive":
            if unified:
                system += "\n\n" + prompts.PROACTIVE_RESPOND_SYSTEM
                user = prompts.respond_user(scene, proactive=True)
            else:
                system += "\n\n" + prompts.PROACTIVE_SYSTEM
                user = prompts.proactive_user(scene)
        elif which == "speak":
            system += "\n\n" + prompts.SPEAK_SYSTEM
            user = prompts.speak_user(scene, {
                "bubble_count": 2, "mood": "", "inner_thought": ""})
        elif which == "day":
            from . import prompts as _p
            system = _p.DAYPLAN_SYSTEM
            user = _p.dayplan_user(scene.card, scene.date_str, scene.weekday, "", "")
        elif which == "respond" or (unified and which == "turn"):
            system += "\n\n" + prompts.RESPOND_SYSTEM
            user = prompts.respond_user(scene)
        else:
            system += "\n\n" + prompts.DECIDE_SYSTEM
            user = prompts.decide_user(scene)

        print("=" * 70)
        print("【SYSTEM】")
        print("=" * 70)
        print(system)
        print()
        print("=" * 70)
        print("【USER】")
        print("=" * 70)
        print(user)
        print()
        print("=" * 70)
        print(f"字符数：system {len(system)}，user {len(user)}")
        return 0
    finally:
        await llm.aclose()
        store.close()


class _NullTransport:
    async def send(self, text: str) -> None:
        return None

    async def typing(self) -> None:
        return None


async def cmd_check(settings: Settings) -> int:
    """填完 key 之后先跑这个，确认两条链路都通。"""
    print("检查配置……")
    # A7-check：她在线时只读检查，不写 check_at / 不跨进程迁移。
    lock = _acquire_instance_lock(settings)
    try:
        store, llm, tzi = _open(settings, readonly=lock is None)
    except BaseException:
        if lock is not None:
            _release_instance_lock(lock)
        raise
    ok = True
    try:
        return await _check_body(settings, store, llm, ok)
    finally:
        # 中途抛异常也要把连接关掉，不然进程挂在那儿不退
        try:
            await llm.aclose()
        except Exception:
            pass
        try:
            store.close()
        except Exception:
            pass
        if lock is not None:
            _release_instance_lock(lock)


async def _check_body(settings: Settings, store, llm, ok: bool) -> int:
    if settings.mock:
        print("  [-] 离线假模型（mock），跳过 API 检查；真实对话需要 DEEPSEEK_API_KEY")
    elif not settings.api_key:
        print("  [x] DEEPSEEK_API_KEY 没填")
        ok = False
    else:
        try:
            reply = await llm.complete(
                system="只回一个字，不要别的。", user="ping",
                temperature=0.0,
                # 第十六轮补遗（外部审查 B4）：思考模型 600 会被思考链吃光正文，
                # 把"其实通"误报成失败。用配置预算且至少 2000。
                max_tokens=max(2000, int(getattr(settings, "max_tokens", 900))),
            )
            print(f"  [v] DeepSeek 通（{settings.model}）：{reply[:40]}")
        except Exception as exc:
            print(f"  [x] DeepSeek 调用失败：{exc}")
            ok = False

    # Telegram 按通道区分（B9）：没配 token 就跳过，不让 QQ-only 的
    # 检查整体失败。配了才查，查不通才算失败。
    if not settings.bot_token:
        print("  [-] Telegram 未配置（仅 bot 通道需要，跳过）")
    else:
        api = TelegramAPI(settings.bot_token, proxy=settings.telegram_proxy)
        try:
            me = await api.call("getMe")
            print(f"  [v] Telegram 通：@{me.get('username')}（{me.get('first_name', '')}）")
        except Exception as exc:
            print(f"  [x] Telegram 失败：{exc}")
            ok = False
        finally:
            await api.aclose()

    # QQ 通道（B9）：QQ 是主要阵地，以前 check 却完全不查它。
    # NapCat 没起不算致命错误（可能只想跑 bot/console），标 [-] 提示。
    qq_ok = True
    client = OneBotClient(settings.qq_ws, settings.qq_token, settings.qq_self_id)
    try:
        await asyncio.wait_for(client.connect(), 10.0)
        info = await client.call("get_login_info", timeout=10.0)
        data = info.get("data") or {}
        print(f"  [v] NapCat 通，QQ 已登录：{data.get('nickname')}"
              f"（{data.get('user_id')}）")
    except Exception as exc:
        qq_ok = False
        print(f"  [-] QQ 通道未通（仅 qq 通道需要；NapCat 起了吗？）：{exc}")
    finally:
        try:
            await client.close()
        except Exception:
            pass

    vision = (getattr(settings, "vision_model", "") or "").strip()
    if vision:
        print(f"  [v] 视觉模型已配置：{vision}"
              f"（{getattr(settings, 'vision_base', '')}）")
    else:
        print("  [v] 未配本地视觉模型：图片交给主模型直接看（B1）"
              "（主模型需支持图片输入；不支持时图片保持 [图片] 占位）")

    if getattr(store, "readonly", False):
        print(f"  [v] 数据库可读（她正在运行，本次只读检查）：{settings.db_path}")
    elif not getattr(store, "persistent", True) and settings.db_path != ":memory:":
        # 第二十二轮（P3-05）：配置库不存在/空 → 只读检查退到临时内存库，
        # 不是真实库可写，别误报"数据库可写"。
        print(f"  [-] 配置库不存在或为空（{settings.db_path}），本次用临时内存库检查，未写真实库")
    else:
        try:
            store.kv_set("check_at", util.now())
            print(f"  [v] 数据库可写：{settings.db_path}")
        except Exception as exc:
            print(f"  [x] 数据库不可写：{exc}")
            ok = False

    card = store.persona() or persona.read_fixed(settings)
    print(f"  {'[v]' if card else '[-]'} 人格：{persona.summary_line(card) if card else '还没有，跑一次 init'}")

    # 结论分通道说（2026-11-20）：QQ 非致命是设计，但"都通了"不能在 QQ 没通时
    # 还说——QQ 是主要阵地，那句话会把人骗去 python run.py qq 然后干瞪眼。
    if not ok:
        print("\n上面有没通的，先修掉。")
    elif not qq_ok:
        print("\n文字链路都通了，可以 python run.py bot（或 console）。")
        print("QQ 通道没通——想跑 python run.py qq，先把 NapCat 起来（一键启动.bat）。")
    else:
        print("\n都通了，可以 python run.py qq（或 bot）。")
    return 0 if ok else 1


async def cmd_memory(settings: Settings) -> int:
    """把她脑子里现在存着的东西摊开给你看。"""
    # 第十九轮（A7 最小只读化）：memory 纯读，readonly 打开，不跨进程写。
    store, llm, tzi = _open(settings, readonly=True)
    try:
        card = store.persona() or persona.read_fixed(settings)
        bar = "─" * 60
        print(f"\n{bar}\n她是：{persona.summary_line(card) if card else '（没找到）'}\n{bar}")

        msgs = store.recent_messages(20)
        print(f"\n【原话】最近 {len(msgs)} 条（逐字保留，超出预算就压成片段）")
        for m in msgs:
            who = "他" if m["role"] == "user" else "她"
            print(f"  {util.clock_str(m['ts'], tzi)} {who}  {m['text'][:60]}")

        eps = store.recent_episodes(5)
        print(f"\n【片段记忆】{len(eps)} 段（旧对话压缩成的，第一人称）")
        for ep in eps:
            print(f"  · {ep[:180]}")

        # 第十六轮补遗（外部审查 B9）：compact 停用后主记忆是日记金字塔，
        # 原来 memory 命令完全不显示它，用户会误以为她没有长期记忆。
        jp = store.prompt_journals()
        print("\n【记忆金字塔】（日记→周记→35记，第一人称）")
        for label, key in (("日记", "diaries"), ("周记", "weekly"), ("35记", "arcs")):
            rows = jp.get(key) or []
            print(f"  {label} {len(rows)} 篇")
            for r in rows[-3:]:
                print(f"    [{r.get('span_start')}~{r.get('span_end')}] "
                      f"{str(r.get('content') or '')[:120]}")

        facts = store.recent_facts(20)
        print(f"\n【事实】{len(facts)} 条（单独记住的具体事）")
        for f in facts:
            print(f"  · [{f['topic']}] {f['content'][:70]}")

        print("\n【对他的认识】（自由结构，她怎么组织都行）")
        model = store.user_model()
        if model:
            print(util.squash(json.dumps(model, ensure_ascii=False, indent=1), 1800))
        else:
            print("  （还空着——刚认识）")

        print(f"\n【关系】{json.dumps(store.relationship() or {}, ensure_ascii=False)}")

        notes = store.style_notes(12)
        print(f"\n【她对自己说话方式的观察】{len(notes)} 条")
        for n in notes:
            print(f"  · {n}")

        st = store.state()
        print(f"\n【此刻】{json.dumps({k: v for k, v in st.items() if k in ('energy','mood','focus','pending_turn_at','turn_attempts','llm_retry_count')}, ensure_ascii=False)}")
        print()
        return 0
    finally:
        await llm.aclose()
        store.close()


async def cmd_sim(settings: Settings, hours: float) -> int:
    from .sim import run_simulation

    return await run_simulation(settings, hours)


async def cmd_compact(settings: Settings) -> int:
    """C5：旧库维护入口——把旧对话压成片段记忆（生产链路已交给日记金字塔，
    compact 保留给旧库，这里给它一个 CLI，不再是测试专属死代码）。

    A1：先拿单实例锁再开库。compact 会写摘要、推进游标、删低权重原话，
    和在线的她（qq/bot）同时跑会互相踩：她刚要引用的原话被这边删掉。
    """
    lock = _acquire_instance_lock(settings)
    if lock is None:
        print("她正在运行（单实例锁被占用），现在不能压缩记忆。\n"
              "  compact 会删低权重原话，和在线的她同时跑会互相踩。\n"
              "  先关掉 qq/bot 窗口，再跑这个命令。", file=sys.stderr)
        return 6
    try:
        store, llm, tzi = _open(settings)
        engine = Engine(settings, store, llm, _NullTransport(), tzi)
        try:
            # C15 自查修复：先让她把旧原话复称完，再压缩。prune 只删
            # 模型复称过的（weight_src='ai'）；旧库的消息大多还是本地
            # 占位分，不先 backfill，compact 会写了摘要却一条原话都清不掉，
            # 维护命令空转。backfill 返回 0 = 没有可称的（或攒不满批/
            # 模型不可用），循环自然终止；每轮至少称一条或停下，不死循环。
            try:
                weighed = 0
                while True:
                    n = await weight.backfill(engine)
                    if not n:
                        break
                    weighed += n
                if weighed:
                    log.info("compact 前先复称旧原话：%d 条", weighed)
            except Exception:
                log.exception("compact 前的权重回填失败（继续尝试压缩）")
            ok = await memory.compact(engine)
            print("已压缩旧对话为片段记忆。" if ok else "没有需要压缩的旧对话。")
            return 0
        finally:
            await llm.aclose()
            store.close()
    finally:
        _release_instance_lock(lock)


async def cmd_journal(settings: Settings, unstick: bool = False) -> int:
    """记忆金字塔维护：看被隔离的日子/批次/35记，--unstick 全部解除。

    隔离 = 模型对那一天/那一批/那一篇连续 3 次产出坏内容（被过滤拒收），
    暂时跳过它、不让它挡住别的记忆。原件全在库里；解除后下一拍自动重试，
    模型还坏就再隔离——不会造成丢失，也不会无限重试烧调用。
    """
    # B8：--unstick 会写共享 kv，必须拿实例锁；只查看时若 QQ 在线则只读开库。
    lock = _acquire_instance_lock(settings)
    if unstick and lock is None:
        print("她正在运行：--unstick 会写共享状态，先关掉 QQ/bot 再执行。",
              file=sys.stderr)
        return 6
    try:
        store, llm, tzi = _open(settings, readonly=lock is None)
    except Exception as exc:
        if lock is not None:
            _release_instance_lock(lock)
        print(f"数据库打不开：{exc}\n  路径：{settings.db_path}", file=sys.stderr)
        return 3
    try:
        days = store.kv_get("journal_stuck_days", []) or []
        batches = store.kv_get("journal_stuck_batches", []) or []
        arcs = store.kv_get("journal_stuck_arcs", []) or []
        if not (days or batches or arcs):
            print("没有隔离项：记忆金字塔照常运转。")
            return 0
        print("被隔离的项（模型连续产出坏内容，暂时跳过；原件都在库里）：")
        for d in days:
            print(f"  日子 {d}（写日记）")
        for b in batches:
            print(f"  批次 {b}（收拢）")
        for a in arcs:
            print(f"  35记 id={a}（沉淀进画像）")
        if not unstick:
            print("\n解除隔离：python run.py journal --unstick"
                  "（解除后下一拍自动重试）")
            return 0
        for key in ("journal_stuck_days", "journal_stuck_batches",
                    "journal_stuck_arcs"):
            store.kv_set(key, [])
        for key in ("journal_day_fails", "journal_batch_fails",
                    "journal_arc_fails", "journal_day_none_fails"):
            store.kv_set(key, {})
        store.kv_set("journal_fail_streak", 0)
        store.kv_set("journal_next_try", 0)
        store.log("journal_unstick", {"days": len(days),
                                      "batches": len(batches),
                                      "arcs": len(arcs)})
        print("\n已解除。下一拍心跳自动重试（模型还产出坏内容会再次隔离）。")
        return 0
    finally:
        await llm.aclose()
        store.close()
        _release_instance_lock(lock)


def _apply_mock_memory_guard(settings: Settings, command: str) -> bool:
    """mock（假模型）不写真实记忆：console/init/reset/compact 强制切到内存库。

    以前 console --mock 会打开真实持久库：假模型写的 [mock] 日记一旦落库，
    真模型之后不会重写（journal_days 认为写过），那天永久是假记忆；旧的低
    权重原话还会被 prune 删掉——"本地测试污染真实记忆"就这么发生。
    init/reset 也一样（漏洞修复 2026-11-20）：init --mock 会把假人格写进
    真实库（persona.json 不在时真生成），reset --mock 会真删记忆。
    compact 同理（A1）：假摘要落库 + 真原话被删，比日记污染更狠。
    这里一刀切：mock 只在内存里发生。sim 本来就是内存库、preview 只读，
    status/memory 只读命令不拦。True=确实切了。
    """
    if command not in ("console", "init", "reset", "compact") or not getattr(settings, "mock", False):
        return False
    if settings.db_path == ":memory:":
        return False
    settings.db_path = ":memory:"
    return True


# --------------------------------------------------------------------------- #
def main(argv: list[str] | None = None) -> int:
    # 控制台编码兜底：宁可显示成问号，也不要因为个别字符把进程搞崩
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="replace")  # type: ignore[union-attr]
        except Exception:
            pass

    parser = argparse.ArgumentParser(description="她 —— 住在聊天软件里的一个网友")
    parser.add_argument("command", nargs="?", default="console",
                        choices=["console", "bot", "qq", "init", "reset", "reload",
                                 "status", "memory", "sim", "preview", "check",
                                 "journal", "compact"],
                        help="console=终端对话；bot=接 Telegram；qq=接 QQ；init=看她是哪个人；"
                             "reload=应用 persona.json 的修改；reset=清空记忆；status=看她的此刻状态；"
                             "memory=看她的记忆；sim=离线模拟；preview=打印提示词；check=检查 key 与 token；"
                             "journal=看/解除记忆金字塔的隔离项；compact=旧库维护：压旧对话为片段记忆")
    parser.add_argument("--hours", type=float, default=14.0, help="sim 模式模拟多少小时")
    parser.add_argument("--which", type=str, default="turn",
                        help="preview 打印哪一种：turn / respond / speak / proactive / day")
    parser.add_argument("--mock", action="store_true", help="强制使用离线假模型")
    parser.add_argument("--purge", action="store_true",
                        help="reset 时连磁盘上的历史副本一起删（备份目录、.old_ 迁移残留、U 盘旧存档）")
    parser.add_argument("--unstick", action="store_true",
                        help="journal 命令：解除全部隔离项（下一拍自动重试）")
    parser.add_argument("--env", type=str, default="", help="指定 .env 路径")
    args = parser.parse_args(argv)

    try:
        settings = config.load(Path(args.env) if args.env else None)
    except ValueError as exc:
        # .env 编码无法识别时 _parse_env_file 明确报错（不再 replace 静默乱码）。
        # 这是配置错误，不退内存库、不换新库；给一句人话后停。
        print(f"\n配置文件读不了：\n{exc}\n", file=sys.stderr)
        print("  请把 .env 另存为 UTF-8（或 UTF-16/GBK 的整份文件）后重试。\n",
              file=sys.stderr)
        return 5
    except RuntimeError as exc:
        # 最典型的是"找到旧库但目录写不进去" —— 正式跑宁可停下也不换新库。
        # 但 sim / preview / check 不写记忆，用内存库跑就行。
        if args.command in {"sim", "preview"}:
            settings = config.load(Path(args.env) if args.env else None,
                                   force_memory=True)
            print(f"\n[!] {exc}\n[!] 这个命令不需要持久化，这次用内存库跑。\n",
                  file=sys.stderr)
        else:
            # status / memory / check 不能退到内存库：它们会显示"0 条消息、
            # 人格还没生成"，人当场以为她没了。让问题直接暴露出来。
            print(f"\n启动失败：\n{exc}\n", file=sys.stderr)
            print("  只想看数据（不改库）：python 体检.py --db <那个 engine.db 的路径>\n",
                  file=sys.stderr)
            return 5
    if args.mock:
        settings.mock = True
    setup_logging(settings)

    if settings.data_note:
        print(f"\n[!] {settings.data_note}\n", file=sys.stderr)

    # 真实外部通道绝不隐式使用 Echo：否则缺 key 时会把 [mock] 测试文本
    # 发给真实联系人。mock 只允许本地 console / sim / preview 等命令。
    if args.command in {"bot", "qq"} and (settings.mock or not settings.api_key):
        print(f"{args.command} 是真实外部通道，不能使用 mock；请配置 DEEPSEEK_API_KEY。",
              file=sys.stderr)
        return 2

    if not settings.mock and not settings.api_key:
        print("还没有 DEEPSEEK_API_KEY。现在可以先用离线假模型跑通：加 --mock 参数。", file=sys.stderr)
        print("真实对话请把 key 写进 .env。", file=sys.stderr)
        # 以前这里静默降级，人还以为是真人在回。明说一句。
        print("（这次是离线假模型：她说的话是模板，不是真回复。）", file=sys.stderr)
        settings.mock = True

    if _apply_mock_memory_guard(settings, args.command):
        print("\n[mock] 离线假模型不写真实记忆：这次用内存库跑。", file=sys.stderr)

    try:
        if args.command == "init":
            return asyncio.run(cmd_init(settings))
        if args.command == "reset":
            return asyncio.run(cmd_reset(settings, purge=args.purge))
        if args.command == "reload":
            return asyncio.run(cmd_reload(settings))
        if args.command == "memory":
            return asyncio.run(cmd_memory(settings))
        if args.command == "status":
            return asyncio.run(cmd_status(settings))
        if args.command == "sim":
            return asyncio.run(cmd_sim(settings, args.hours))
        if args.command == "compact":
            return asyncio.run(cmd_compact(settings))
        if args.command == "preview":
            return asyncio.run(cmd_preview(settings, args.which))
        if args.command == "check":
            return asyncio.run(cmd_check(settings))
        if args.command == "journal":
            return asyncio.run(cmd_journal(settings, unstick=args.unstick))
        if args.command == "bot":
            return asyncio.run(cmd_bot(settings))
        if args.command == "qq":
            return asyncio.run(cmd_qq(settings))
        if args.command == "console":
            # 输入改成专用 daemon 线程 + 队列之后（B6），Ctrl+C 的
            # CancelledError 能正常抛进主协程，cmd_console 的 finally
            # 会走完 shutdown——不再需要 os._exit 硬退绕过收尾。
            return asyncio.run(cmd_console(settings))
        return 0
    except KeyboardInterrupt:
        print("\n已停止。")
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
