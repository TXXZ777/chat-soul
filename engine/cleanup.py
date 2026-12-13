"""reset 的文件清单。只在当前库目录内处理已识别的普通文件。"""

from __future__ import annotations

import sqlite3
import stat
import sys
from contextlib import closing
from dataclasses import dataclass, field
from pathlib import Path

from . import persona


def is_engine_db(path: Path, *, snapshot: bool = False) -> bool:
    # 备份只检查主文件，禁止 SQLite 创建、修改或回放旁边的 WAL/SHM。
    with path.open('rb') as stream:
        if stream.read(16) != b'SQLite format 3\x00':
            return False
    uri = path.resolve().as_uri() + '?mode=ro' + ('&immutable=1' if snapshot else '')
    with closing(sqlite3.connect(uri, uri=True)) as db:
        tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        required = {'persona', 'message', 'kv', 'relationship', 'user_model', 'turn_log'}
        if not required <= tables:
            return False
        for name, columns in [('persona', {'id', 'created', 'version', 'card'}),
                              ('message', {'id', 'ts', 'role', 'text', 'meta'}),
                              ('kv', {'k', 'v', 'updated'})]:
            if not columns <= {r[1] for r in db.execute(f'PRAGMA table_info({name})')}:
                return False
        return True


def _linked(info) -> bool:
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)


def _identity(path: Path) -> tuple:
    parent = path.parent.lstat()
    info = path.lstat()
    if (_linked(parent) or _linked(info) or not stat.S_ISREG(info.st_mode)
            or info.st_nlink != 1):
        raise OSError('链接、共享文件或非普通文件')
    return (parent.st_dev, parent.st_ino, info.st_dev, info.st_ino,
            info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def _has_sidecars(path: Path) -> bool:
    for ext in ('-wal', '-shm', '-journal'):
        try:
            Path(str(path) + ext).lstat()
        except FileNotFoundError:
            continue
        return True
    return False


@dataclass
class Plan:
    targets: dict[Path, tuple] = field(default_factory=dict)
    incomplete: bool = False

    def skipped(self, path: Path, reason, *, error: bool = False) -> None:
        self.incomplete |= error
        print(f'  保留 {path}（{reason}）', file=sys.stderr)

    def apply(self) -> bool:
        for path, identity in self.targets.items():
            try:
                if _identity(path) != identity or _has_sidecars(path):
                    raise OSError('列出清单后文件发生变化')
                path.unlink()
                print(f'  已删除 {path}')
            except OSError as exc:
                self.skipped(path, exc, error=True)
        return not self.incomplete


def plan(settings, purge: bool) -> Plan:
    db = Path(settings.db_path).resolve()
    result = Plan()
    protected = {db, persona.card_path(settings).resolve()}
    for name in ('engine.log', 'engine.log.1', 'engine.log.2', 'engine.log.3'):
        path = db.parent / name
        try:
            if path in protected:
                raise OSError('与数据库或人格路径冲突')
            result.targets[path] = _identity(path)
        except FileNotFoundError:
            continue
        except OSError as exc:
            result.skipped(path, exc, error=True)

    try:
        entries = sorted(db.parent.iterdir())
    except OSError as exc:
        result.skipped(db.parent, exc, error=purge)
        return result

    for entry in entries:
        if entry == db:
            continue
        if entry.name.startswith(('_u盘旧存档_', db.name + '-wal.old_', db.name + '-shm.old_')):
            result.skipped(entry, '旧存档或独立附属文件，请手动核对')
            continue
        backup = entry.name.startswith('backup_')
        if not backup and not entry.name.startswith(db.name + '.old_'):
            continue
        path = entry / db.name if backup else entry
        try:
            if backup:
                info = entry.lstat()
                if _linked(info) or not stat.S_ISDIR(info.st_mode):
                    result.skipped(entry, '非普通备份目录')
                    continue
            if path in protected:
                continue
            try:
                identity = _identity(path)
            except FileNotFoundError:
                result.skipped(entry, '未找到同名库文件')
                continue
            if not purge:
                result.skipped(path, '可能的历史副本，普通 reset 不删除')
                continue
            # 有附属文件时可能是活库或未合并的备份，整组留给用户处理。
            if _has_sidecars(path):
                result.skipped(path, '包含 SQLite 附属文件，请停用后手动核对', error=True)
                continue
            if not is_engine_db(path, snapshot=True):
                result.skipped(path, '表结构不匹配')
                continue
            result.targets[path] = identity
        except (OSError, sqlite3.Error) as exc:
            result.skipped(path, exc, error=purge)
    return result
