"""在独立的中文空格路径中运行，不加载项目配置或正式库。"""
import asyncio
import io
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing, redirect_stderr, redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from engine import app, cleanup, config, console, onebot, persona
from engine.store import Store

OLD = {'name': '小雨', 'self': '我喜欢看云。'}
NEW = {'name': '小雪', 'self': '我喜欢滑雪。'}


class Release(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix='她 发布 ')
        self.addCleanup(tmp.cleanup)
        # Windows TEMP 可能使用 8.3 短路径，和清理清单统一使用解析后的路径。
        self.root = Path(tmp.name).resolve()
        self.card = self.root / '固定 角色.json'
        self.db = self.root / 'engine.db'
        self.settings = config.Settings(db_path=str(self.db), persona_json=str(self.card))
        self.output = io.StringIO()
        with self.store() as st:
            st.save_persona(OLD)
            st.add_message('user', '原文')
            st.kv_set('qq_owner', 123)
            st.kv_set('owner_chat_id', 456)
            st.kv_set('tg_offset', 78)
            st.kv_set('known_since', 1)

    def store(self):
        return closing(Store(str(self.db)))

    def test_qq_preset_applies_before_boot_and_catchup(self):
        self.settings.api_key = 'offline-fixture'
        self.settings.qq_owner_id = 789
        for reset_first in (False, True):
            if reset_first:
                self.assertEqual(self.reset(), 0)
            with self.store() as st:
                st.kv_set('qq_last_ts', 1)
            model = AsyncMock()
            client = AsyncMock()
            client.call.return_value = {'data': {'messages': []}}

            async def boot(engine, *_):
                self.assertEqual(engine.transport._uid(), 789)

            with (patch.object(app, 'build_llm', return_value=model),
                  patch.object(app, 'OneBotClient', return_value=client),
                  patch.object(app.Engine, 'boot', boot),
                  patch.object(app, 'qq_loop', onebot._catch_up),
                  redirect_stdout(self.output)):
                self.assertEqual(asyncio.run(app.cmd_qq(self.settings)), 0)
            self.assertEqual(client.call.await_args.args[1]['user_id'], '789')

    def test_console_controls_respect_observer_mode(self):
        commands = ['/pause', '/resume', '/clearq', '/status']
        for standalone in (True, False):
            engine = SimpleNamespace(settings=self.settings, standalone=standalone,
                                     running=True, boot=AsyncMock(), handle_command=AsyncMock())
            with (patch.object(console, '_readline', AsyncMock(side_effect=[*commands, '/quit'])),
                  redirect_stdout(self.output)):
                asyncio.run(console.run_console(engine))
            self.assertEqual([call.args for call in engine.handle_command.await_args_list],
                             [(cmd, None) for cmd in commands] if standalone else [])
        self.assertNotIn('未知命令', self.output.getvalue())

    def test_check_requires_key_and_reports_only_verified_channels(self):
        with (patch.object(config, 'load', return_value=self.settings),
              patch.object(app, 'setup_logging'), patch.object(app, 'build_llm') as build,
              redirect_stdout(self.output), redirect_stderr(self.output)):
            self.assertEqual(app.main(['check']), 1)
            build.assert_not_called()
        self.settings.api_key = 'offline-fixture'
        model = AsyncMock()
        model.complete.return_value = '好'
        with (patch.object(app, 'build_llm', return_value=model),
              patch.object(app.OneBotClient, 'connect', side_effect=ConnectionError('offline')),
              redirect_stdout(self.output)):
            self.assertEqual(asyncio.run(app.cmd_check(self.settings)), 0)
        self.assertIn('[v] 主模型通', self.output.getvalue())
        self.assertNotIn('python run.py bot', self.output.getvalue())
        self.assertNotIn('python run.py qq', self.output.getvalue())

    def test_preview_uses_previous_schedule_without_model(self):
        self.settings.api_key = 'offline-fixture'
        self.settings.base_url = 'http://127.0.0.1:11434'
        with self.store() as st:
            st.save_schedule('2000-01-01', {'blocks': [{'activity': '去图书馆'}]})
        with (patch.object(app, 'build_llm', side_effect=AssertionError('preview 创建模型')),
              redirect_stdout(self.output)):
            self.assertEqual(asyncio.run(app.cmd_preview(self.settings)), 0)
            self.assertEqual(asyncio.run(app.cmd_preview(self.settings, 'day')), 0)
        self.assertIn('你现在在干嘛', self.output.getvalue())
        self.assertIn('去图书馆', self.output.getvalue())

    def reset(self, **options):
        with (patch.object(app, 'build_llm', side_effect=AssertionError('reset 创建模型')),
              redirect_stdout(self.output), redirect_stderr(self.output)):
            return asyncio.run(app.cmd_reset(self.settings, **options))

    def init(self, *, new=False, result=NEW):
        self.settings.api_key = 'offline-fixture'
        model = AsyncMock()
        model.json_call.return_value = result
        with (patch.object(app, 'build_llm', return_value=model),
              patch.object(app.LifeSchedule, 'ensure', return_value={}),
              patch.object(app.console, '_dump_day', return_value=''),
              redirect_stdout(self.output), redirect_stderr(self.output)):
            rc = asyncio.run(app.cmd_init(self.settings, new=new))
        return rc, model.json_call.await_count

    def test_init_recovers_then_explicitly_switches(self):
        self.assertEqual(self.init(), (0, 0))
        self.assertEqual(json.loads(self.card.read_text('utf-8')), OLD)
        self.assertEqual(self.init(new=True), (4, 0))
        self.card.unlink()
        self.assertEqual(self.init(new=True), (0, 1))
        with self.store() as st:
            self.assertEqual(st.persona()['name'], NEW['name'])
            self.assertEqual(st.persona(), persona.read_fixed(self.settings))
            self.assertEqual(st.message_count(), 1)

    def test_invalid_generation_preserves_database(self):
        for bad in [None, {'name': '她', 'self': '我是占位符'}, dict(NEW, self=[]),
                    dict(NEW, version='bad'), dict(NEW, self='短')]:
            self.assertEqual(self.init(new=True, result=bad), (4, 1))
            self.assertFalse(self.card.exists())
            with self.store() as st:
                self.assertEqual(st.persona(), OLD)

    def test_atomic_write_failure_and_retry(self):
        with patch.object(persona.os, 'replace', side_effect=PermissionError('denied')):
            self.assertEqual(self.init(new=True), (8, 1))
        self.assertIn(str(self.db), self.output.getvalue())
        self.assertIn(str(self.card), self.output.getvalue())
        self.assertFalse(list(self.root.glob('*.tmp')))
        self.assertEqual(self.init(), (0, 0))
        self.assertEqual(persona.read_fixed(self.settings)['name'], NEW['name'])

    def test_invalid_file_boot_reload_and_reset(self):
        self.card.write_text(json.dumps(dict(NEW, self='')), encoding='utf-8')
        with self.store() as st:
            self.assertEqual(asyncio.run(persona.ensure(None, st, settings=self.settings)), OLD)
            with self.assertRaises(ValueError):
                st.save_persona({'name': '坏卡'})
        self.assertEqual(asyncio.run(app.cmd_reload(self.settings)), 2)
        self.assertEqual(self.reset(), 0)
        self.assertEqual(json.loads(self.card.read_text('utf-8'))['self'], '')
        with self.store() as st:
            self.assertEqual(st.persona(), OLD)

    def test_database_only_without_key(self):
        with patch.object(config, 'load', return_value=self.settings):
            self.assertEqual(app.main(['reset']), 0)
        with self.store() as st:
            self.assertEqual(st.persona(), OLD)
            self.assertEqual(st.message_count(), 0)
            self.assertIsNone(st.kv_get('qq_owner'))
            self.assertIsNone(st.kv_get('owner_chat_id'))
            self.assertEqual(st.kv_get('tg_offset'), 78)
            self.assertGreater(st.kv_get('known_since'), 1)
        self.assertFalse(self.card.exists())

    def test_invalid_database_stops_before_deletion_then_recovers_from_file(self):
        with self.store() as st:
            st.db.execute("UPDATE persona SET card='{' ")
            with self.assertRaises(RuntimeError):
                asyncio.run(persona.ensure(None, st, settings=self.settings))
        log = self.root / 'engine.log'
        log.write_bytes(b'log')
        self.assertEqual(self.reset(purge=True), 4)
        self.assertTrue(log.exists())
        with self.store() as st:
            self.assertEqual(st.message_count(), 1)
        persona.write_fixed(self.settings, OLD)
        self.assertEqual(self.reset(), 0)
        with self.store() as st:
            self.assertEqual(st.persona()['name'], OLD['name'])

    def test_conflicting_cards(self):
        persona.write_fixed(self.settings, NEW)
        self.assertEqual(self.reset(), 4)
        with self.store() as st:
            self.assertEqual(st.message_count(), 1)
            self.assertEqual(st.persona(), OLD)
        self.assertEqual(asyncio.run(app.cmd_reload(self.settings)), 0)
        self.assertEqual(self.reset(), 0)

    def test_reload_between_preview_and_commit(self):
        with self.store() as st:
            st.save_persona(NEW)
            with self.assertRaises(RuntimeError):
                st.wipe_memory(expected_card=OLD)
            self.assertEqual(st.message_count(), 1)
            self.assertEqual(st.persona(), NEW)

    def test_no_fallback_and_no_log_rotation(self):
        log = self.root / 'engine.log'
        log.write_bytes(b'history')
        with (patch.object(config, 'load', return_value=self.settings) as load,
              patch.object(app, 'setup_logging', side_effect=AssertionError('预览打开日志'))):
            self.assertEqual(app.main(['reset', '--dry-run']), 0)
            self.assertFalse(load.call_args.kwargs['resolve_db'])
        self.assertEqual(log.read_bytes(), b'history')
        with self.store() as st:
            self.assertEqual(st.kv_get('qq_owner'), 123)
            self.assertEqual(st.kv_get('owner_chat_id'), 456)

    def test_foreign_database_untouched(self):
        path = self.root / 'foreign.db'
        with closing(sqlite3.connect(str(path))) as other:
            other.execute('CREATE TABLE message(text)')
            other.commit()
        saved = path.read_bytes()
        self.settings.db_path = str(path)
        self.assertEqual(self.reset(purge=True), 7)
        self.assertEqual(path.read_bytes(), saved)

    def test_transaction_and_lock_release(self):
        log = self.root / 'engine.log'
        log.touch()
        with self.store() as st:
            st.db.execute("CREATE TRIGGER fail BEFORE INSERT ON kv WHEN new.k='known_since' "
                          "BEGIN SELECT RAISE(ABORT, 'full'); END")
        self.assertEqual(self.reset(), 5)
        self.assertTrue(log.exists())
        with self.store() as st:
            self.assertEqual(st.message_count(), 1)
            self.assertEqual(st.kv_get('known_since'), 1)
            self.assertEqual(st.kv_get('qq_owner'), 123)
            self.assertEqual(st.kv_get('owner_chat_id'), 456)
            st.db.execute('DROP TRIGGER fail')
        self.assertEqual(self.reset(), 0)

    def test_purge_preview_and_scope(self):
        copy = self.root / 'backup_资料' / self.db.name
        old = self.root / 'engine.db.old_1'
        for path in (copy, old):
            Store(str(path)).close()
        keep = [copy.parent / '笔记.txt', self.root / 'engine.log.keep',
                self.root / '_u盘旧存档_1' / 'engine.db', self.root / 'backup_other' / 'engine.db']
        for path in keep:
            path.parent.mkdir(exist_ok=True)
            path.write_bytes(b'data')
        self.assertEqual(self.reset(purge=True, dry_run=True), 0)
        self.assertIn(str(copy), self.output.getvalue())
        with self.store() as st:
            self.assertEqual(st.message_count(), 1)
        self.assertEqual(self.reset(), 0)
        self.assertTrue(copy.exists() and old.exists())
        self.assertEqual(self.reset(purge=True), 0)
        self.assertFalse(copy.exists() or old.exists())
        self.assertTrue(all(p.read_bytes() == b'data' for p in keep))

    def test_unmerged_backup_is_preserved(self):
        path = self.root / 'backup_1' / 'engine.db'
        Store(str(path)).close()
        wal = path.with_name('engine.db-wal')
        wal.write_bytes(b'wal')
        self.assertEqual(self.reset(purge=True), 8)
        self.assertTrue(path.exists() and wal.exists())

    def test_replaced_files_are_not_deleted(self):
        path = self.root / 'engine.log'
        path.touch()
        files = cleanup.plan(self.settings, False)
        path.write_bytes(b'changed')
        self.assertFalse(files.apply())
        self.assertTrue(path.exists())

    def test_partial_file_errors(self):
        log = self.root / 'engine.log.1'
        log.touch()
        old = self.root / 'engine.db.old_2'
        Store(str(old)).close()
        with patch.object(Path, 'unlink', side_effect=PermissionError('busy')):
            self.assertEqual(self.reset(purge=True), 8)
        for path in (log, old):
            self.assertIn(str(path), self.output.getvalue())
            self.assertTrue(path.exists())
        with self.store() as st:
            self.assertEqual(st.message_count(), 0)

    def test_partial_vacuum(self):
        original = Store.wipe_memory

        def blocked(st, **kw):
            st.db.set_authorizer(lambda op, *_: sqlite3.SQLITE_DENY if op == sqlite3.SQLITE_ATTACH
                                 else sqlite3.SQLITE_OK)
            original(st, **kw)

        with patch.object(Store, 'wipe_memory', blocked):
            self.assertEqual(self.reset(), 8)
        self.assertIn('VACUUM', self.output.getvalue())

    def test_mock_and_missing_db(self):
        self.settings.mock = True
        self.assertEqual(self.reset(purge=True), 7)
        self.settings.mock = False
        missing_dir = self.root / 'missing'
        self.settings.db_path = str(missing_dir / 'engine.db')
        self.assertEqual(self.reset(purge=True, dry_run=True), 7)
        self.assertEqual(self.reset(purge=True), 7)
        self.assertFalse(missing_dir.exists())

    @unittest.skipUnless(os.name == 'nt', 'Windows 批处理')
    def test_windows_scripts(self):
        for name in ['清空记忆.bat', 'console.bat']:
            shutil.copyfile(Path(__file__).with_name(name), self.root / name)
        (self.root / 'run.py').write_text(
            "import sys,os\nprint('command='+sys.argv[1])\nsys.exit(int(os.environ['CODE']))",
            encoding='utf-8')
        env = dict(os.environ, LOCALAPPDATA=str(self.root),
                   PATH=str(Path(sys.executable).parent) + os.pathsep + os.environ['PATH'])
        for code, marker in [(0, 'SUCCESS'), (8, 'PARTIAL'), (5, 'FAILED'), (6, 'NOT RUN'),
                             (7, 'cancelled'), (0, 'command=console')]:
            name = 'console.bat' if marker == 'command=console' else '清空记忆.bat'
            # 无中文代码页的 Windows 主机也要能在解析脚本名之前切到 UTF-8。
            run = subprocess.run(['cmd.exe', '/d', '/c', 'chcp 65001 >nul && ' + name], cwd=self.root,
                                 input=b'NO\r\n' if code == 7 else b'YES\r\n',
                                 capture_output=True, timeout=15, env=dict(env, CODE=str(code)))
            self.assertIn(marker.encode(), run.stdout, (run.stdout, run.stderr))
            self.assertEqual(run.returncode, code)
            if code:
                self.assertNotIn(b'SUCCESS', run.stdout)


class ReleaseResult(unittest.TextTestResult):
    def _annotate(self, test, err):
        if os.environ.get('GITHUB_ACTIONS') != 'true':
            return
        tb = err[2]
        line = 1
        while tb:
            if tb.tb_frame.f_code.co_filename == __file__:
                line = tb.tb_lineno
            tb = tb.tb_next
        print(f'::error file=发布专项测试.py,line={line}::{test.id()} {err[0].__name__}')

    def addError(self, test, err):
        self._annotate(test, err)
        super().addError(test, err)

    def addFailure(self, test, err):
        self._annotate(test, err)
        super().addFailure(test, err)


if __name__ == '__main__':
    unittest.main(testRunner=unittest.TextTestRunner(verbosity=2, resultclass=ReleaseResult))
