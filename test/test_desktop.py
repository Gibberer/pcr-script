"""Desktop protocol regression tests; no emulator or account data."""
import json
from contextlib import nullcontext
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch, Mock

import yaml

from pcrscript import desktop
from pcrscript.run_session import RunSession, RunCancelled, atomic_json, clock


class DesktopTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        (self.root / 'runtime_defaults.yml').write_bytes((Path(__file__).parents[1] / 'runtime_defaults.yml').read_bytes())
        self.root_patch = patch.object(desktop, 'ROOT', self.root)
        self.root_patch.start()
        self.state_patch = patch.object(desktop, 'desktop_state_dir', return_value=self.root / 'gui-state')
        self.state_patch.start()
        self.config = self.root / 'daily_config.yml'
        self.original = {
            'Accounts': [{'account': 'synthetic', 'password': 'synthetic-only'}],
            'Extra': {'dnpath': 'C:/synthetic'}, 'Unrecognized': {'future': 7},
            'Task': {1: [['get_gift', True], ['shop_buy', {1: [-1], '1_settings': {'time': 1}}]], 2: [['normal_gacha']]},
        }
        self.config.write_text(yaml.safe_dump(self.original), encoding='utf-8')

    def tearDown(self):
        self.state_patch.stop()
        self.root_patch.stop()
        self.temp.cleanup()

    def test_config_roundtrip_preserves_accounts_other_groups_and_numeric_keys(self):
        view = json.loads(json.dumps(desktop.config_view(self.config)))
        self.assertNotIn('Accounts', view['options'])
        view['plan'][0]['enabled'] = False
        result = desktop.save_config(self.config, view)
        saved = desktop.read_config(self.config)
        self.assertEqual(saved['Accounts'], self.original['Accounts'])
        self.assertEqual(saved['Task'][2], self.original['Task'][2])
        self.assertEqual(saved['Task'][1][0][1], self.original['Task'][1][1][1])
        self.assertEqual(saved['Unrecognized'], self.original['Unrecognized'])
        self.assertNotIn('Desktop', saved)
        state = json.loads(desktop.plan_state_path(self.config).read_text(encoding='utf-8'))
        self.assertEqual(state['disabled'], [{'index': 0, 'name': 'get_gift', 'args': [True]}])
        self.assertFalse(result['plan'][0]['enabled'])
        self.assertEqual(desktop.read_config(self.config.with_suffix('.yml.bak')), self.original)

    def test_disabled_rows_keep_order_without_copying_active_plan(self):
        view = desktop.config_view(self.config)
        view['plan'].insert(1, dict(enabled=False, name='schedule', args=[]))
        view['plan'].append(dict(enabled=False, name='get_gift', args=[False]))
        desktop.save_config(self.config, view)
        saved = desktop.read_config(self.config)
        self.assertEqual(saved['Task'][1], self.original['Task'][1])
        self.assertNotIn('Desktop', saved)
        state = json.loads(desktop.plan_state_path(self.config).read_text(encoding='utf-8'))
        self.assertEqual(state['disabled'], [
            {'index': 1, 'name': 'schedule', 'args': []},
            {'index': 3, 'name': 'get_gift', 'args': [False]},
        ])
        self.assertEqual(desktop.config_view(self.config)['plan'], view['plan'])

    def test_embedded_desktop_plan_is_ignored_and_removed_on_save(self):
        original = desktop.read_config(self.config)
        original['Desktop'] = {'plan': [
            dict(enabled=False, name='schedule', args=[]),
            dict(enabled=True, name='get_gift', args=[True]),
            dict(enabled=True, name='shop_buy', args=[{1: [-1], '1_settings': {'time': 1}}]),
        ]}
        self.config.write_text(yaml.safe_dump(original, allow_unicode=True), encoding='utf-8')
        view = desktop.config_view(self.config)
        self.assertEqual([row['name'] for row in view['plan']], ['get_gift', 'shop_buy'])
        desktop.save_config(self.config, view)
        saved = desktop.read_config(self.config)
        self.assertNotIn('Desktop', saved)
        self.assertFalse(desktop.plan_state_path(self.config).exists())
        self.assertEqual(desktop.config_view(self.config)['plan'], view['plan'])

    def test_no_desktop_section_when_all_tasks_enabled(self):
        view = desktop.config_view(self.config)
        view['plan'][0]['enabled'] = False
        desktop.save_config(self.config, view)
        self.assertTrue(desktop.plan_state_path(self.config).exists())
        view = desktop.config_view(self.config)
        view['plan'][0]['enabled'] = True
        desktop.save_config(self.config, view)
        self.assertNotIn('Desktop', desktop.read_config(self.config))
        self.assertFalse(desktop.plan_state_path(self.config).exists())

    def test_conflict_does_not_overwrite_external_edits(self):
        view = desktop.config_view(self.config)
        self.config.write_text(self.config.read_text(encoding='utf-8') + '\n# external edit\n', encoding='utf-8')
        with self.assertRaisesRegex(ValueError, '其他程序'):
            desktop.save_config(self.config, view)
        self.assertIn('# external edit', self.config.read_text(encoding='utf-8'))

    def test_invalid_task_and_arguments_do_not_write(self):
        for name, args in [('missing', []), ('get_gift', ['false']), ('shop_buy', []), ('shop_buy', [None])]:
            view = desktop.config_view(self.config)
            view['plan'] = [dict(enabled=True, name=name, args=args)]
            with self.assertRaises((ValueError, TypeError)):
                desktop.save_config(self.config, view)
        self.assertEqual(desktop.read_config(self.config), self.original)

    def test_saved_plan_yields_to_external_task_changes(self):
        view = desktop.config_view(self.config)
        view['plan'][0]['enabled'] = False
        desktop.save_config(self.config, view)
        config = desktop.read_config(self.config)
        config['Task'][1] = [['caravan']]
        self.config.write_text(yaml.safe_dump(config), encoding='utf-8')
        self.assertEqual(desktop.config_view(self.config)['plan'], [dict(enabled=True, name='caravan', args=[])])

    def test_metadata_excludes_internal_event_and_supports_typed_defaults(self):
        by_name = {item['name']: item for item in desktop.catalog()}
        self.assertEqual(by_name['revival_event_once']['parameters'], [])
        self.assertEqual(by_name['get_gift']['parameters'][0]['type'], 'boolean')
        self.assertTrue(by_name['get_gift']['parameters'][0]['default'])

    def test_workspace_categories_and_internal_source_search(self):
        catalog = {item['name']: item for item in desktop.catalog()}
        for name in ('clear_story', 'dungeon_first_clear', 'max_character_bonds', 'abyss_push'):
            self.assertEqual(catalog[name]['category'], 'special')
        for name in ('get_gift', 'clear_campaign_first_time'):
            self.assertEqual(catalog[name]['category'], 'daily')
        for name in ('revival_event_once', 'collaboration_raid'):
            self.assertEqual(catalog[name]['category'], 'compatibility')
        self.assertNotIn('dungeon_sources', catalog)
        self.assertNotIn('strategy_sources',catalog)
        self.assertTrue(catalog['abyss_push']['requires_device'])

    def test_only_one_registered_gift_task_and_labels_distinguish_reward_pages(self):
        entries = desktop.catalog()
        self.assertEqual([t['name'] for t in entries if 'gift' in t['name']], ['get_gift'])
        labels = {t['name']: t['label'] for t in entries}
        self.assertIn('礼物箱', labels['get_gift'])
        self.assertIn('首页任务', labels['get_quest_reward'])
        self.assertNotIn('campaign_reward_exchange', labels)
        with self.assertRaisesRegex(ValueError, '已并入'):
            desktop.validate_plan([dict(enabled=True, name='campaign_reward_exchange', args=[])])

    def test_dependency_check_allows_installed_version_differences(self):
        import importlib.metadata
        (self.root / 'requirements.txt').write_text('present==1.0\nmissing==2.0\nwrong==3.0\n', encoding='utf-8')
        def version(name):
            if name == 'missing':
                raise importlib.metadata.PackageNotFoundError(name)
            return '1.0'
        with patch('importlib.metadata.version', side_effect=version):
            report = desktop.environment_report()
        self.assertFalse(report['ready'])
        self.assertEqual(report['missing'], ['missing==2.0'])
        (self.root / 'requirements.txt').write_text('present==1.0\nwrong==3.0\n', encoding='utf-8')
        with patch('importlib.metadata.version', side_effect=version):
            report = desktop.environment_report()
        self.assertTrue(report['ready'])
        self.assertEqual(report['missing'], [])

    def test_subjugation_options_remove_saved_positions_and_retired_source_gates(self):
        from pcrscript.tasks.task_abyss_subjugation import validate_options
        defaults = desktop.new_config()['options']['AbyssSubjugation']
        self.assertIs(defaults['first_clear'], True)
        self.assertNotIn('normal_team', defaults)
        self.assertNotIn('boss_teams', defaults)
        legacy = dict(normal_team=[1, 1], boss_teams=[[1, 1]], first_clear=False, allow_local_trials=False)
        view = desktop.config_data(dict(AbyssSubjugation=legacy), 'synthetic')
        migrated = view['options']['AbyssSubjugation']
        self.assertIs(migrated['first_clear'], False)
        self.assertNotIn('allow_local_trials', migrated)
        self.assertIn('normal_team', legacy)  # Reading the editor does not mutate the account config.
        self.assertNotIn('normal_team', migrated)
        self.assertNotIn('boss_teams', migrated)

    def test_standalone_desktop_entry_loads_migrated_task_options(self):
        self.config.write_text(yaml.safe_dump(dict(AbyssSubjugation=dict(
            normal_team=[1, 1], first_clear=False, allow_local_trials=False))), encoding='utf-8')
        result = subprocess.run([sys.executable, '-X', 'utf8', desktop.__file__,
            'load', '--config', str(self.config)], capture_output=True, text=True,
            encoding='utf-8', timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        options = json.loads(result.stdout)['options']['AbyssSubjugation']
        self.assertIs(options['first_clear'], False)
        self.assertNotIn('normal_team', options)
        self.assertNotIn('allow_local_trials', options)

    def test_labyrinth_available_to_add_with_shared_resource_limits(self):
        entry = next(row for row in desktop.catalog() if row['name'] == 'dawn_labyrinth')
        self.assertEqual(entry['category'], 'daily')
        self.assertEqual(entry['config_section'], 'DawnLabyrinth')
        self.assertIn('黎明界迷宫', entry['label'])
        self.assertEqual(entry['parameters'], [])
        view = desktop.new_config()
        self.assertEqual(view['options']['DawnLabyrinth'], {'timeout': 600, 'max_passes': 99})
        view['plan'] = [dict(enabled=True, name='dawn_labyrinth', args=[])]
        desktop.validate_plan(view['plan'])

    def test_labyrinth_first_clear_is_separate_optional_task(self):
        entry = next(row for row in desktop.catalog() if row['name'] == 'dawn_labyrinth_first_clear')
        self.assertEqual(entry['category'], 'special')
        self.assertEqual(entry['config_section'], 'DawnLabyrinthFirstClear')
        view = desktop.new_config()
        self.assertEqual(view['options']['DawnLabyrinthFirstClear'], {'timeout': 1800, 'max_battles': 30, 'retry_failed_boss': False})
        self.assertNotIn('dawn_labyrinth_first_clear', [row['name'] for row in view['plan']])
        desktop.validate_plan([dict(enabled=True, name='dawn_labyrinth_first_clear', args=[]),
                               dict(enabled=True, name='dawn_labyrinth', args=[])])

    def test_action_status_preserves_chinese_text(self):
        with RunSession('unicode-test', root=self.root / 'cache/daily/runs') as session:
            session.event('action', name='领取礼物', target='收取确认')
            session.status()
            state = json.loads((session.path / 'status.json').read_text(encoding='utf-8'))
            self.assertIn('领取礼物', state['current_step'][1])
            self.assertNotIn('\\u', state['current_step'][1])

    def test_device_check_reports_adb_states_without_game_operations(self):
        cases = [
            ('', '', False, '未发现可用'),
            ('phone unauthorized\n', '', False, '手机尚未授权'),
            ('phone offline\n', '', False, '设备离线'),
            ('phone device\n', '', True, 'ADB 连接正常'),
            ('phone device\nsecond device\n', '', False, '多个'),
            ('phone device\nsecond unauthorized\n', 'second', False, '手机尚未授权'),
            ('phone device\nsecond device\n', 'phone', True, 'ADB 连接正常'),
            ('phone device\n', 'absent', False, '未找到指定'),
            ('phone recovery\n', '', False, '未发现可用'),
        ]
        for output, serial, ready, message in cases:
            with self.subTest(output=output, serial=serial), \
                 patch('pcrscript.simulator.subprocess.run', return_value=Mock(stdout='List of devices attached\n' + output)) as run:
                result = desktop.device_report({'adb_path': 'synthetic-adb.exe', 'adb_serial': serial})
                self.assertEqual(result['ready'], ready)
                self.assertIn(message, result['message'])
                run.assert_called_once_with(['synthetic-adb.exe', 'devices'], capture_output=True, text=True, check=True, timeout=15)

    def test_device_check_respects_busy_workspace(self):
        with patch.object(desktop, 'ensure_idle', side_effect=ValueError('有任务仍在运行')), \
             patch('pcrscript.simulator.subprocess.run') as run:
            with self.assertRaisesRegex(ValueError, '仍在运行'):
                desktop.device_report({})
            run.assert_not_called()

    def test_device_check_uses_leidian_without_adb_fallback(self):
        emulator = self.root / 'emulator'
        emulator.mkdir()
        (emulator / 'ldconsole.exe').touch()
        with patch('pcrscript.simulator.subprocess.check_output', return_value='0,synthetic,100,200,1,300,400,960,540\n') as run, \
             patch('pcrscript.simulator.GeneralSimulator.get_device_states') as adb:
            result = desktop.device_report({'dnpath': str(emulator)})
            self.assertTrue(result['ready'])
            self.assertIn('在线实例：0', result['message'])
            self.assertEqual(run.call_args.args[0], [str(emulator / 'ldconsole.exe'), 'list2'])
            adb.assert_not_called()
        with patch('pcrscript.simulator.subprocess.check_output', side_effect=OSError('synthetic failure')), \
             patch('pcrscript.simulator.GeneralSimulator.get_device_states') as adb:
            result = desktop.device_report({'dnpath': str(emulator)})
            self.assertFalse(result['ready'])
            self.assertIn('OSError', result['message'])
            self.assertEqual(result['discovery']['status'], 'query_failed')
            self.assertIn('不能证明模拟器未启动', result['message'])
            adb.assert_not_called()

    def test_run_id_cannot_escape_run_root(self):
        with self.assertRaises(ValueError):
            desktop.run_folder('../outside')

    def test_single_task_uses_memory_options_without_reading_or_saving_config(self):
        before = {p: p.read_bytes() for p in self.root.glob('*') if p.is_file()}
        options = {'Extra': {'dnpath': 'C:/synthetic'}, 'Gift': {'timeout': 30}}
        with patch.object(desktop, 'read_config', side_effect=AssertionError('must not read YAML')), \
             patch('pcrscript.run_session.RunSession', return_value=nullcontext()), \
             patch('pcrscript.runtime.run_task_with_config', return_value={'status': 'complete'}) as dispatch:
            desktop.execute(self.root / 'does-not-exist.yml', dict(task='get_gift', args=[False], options=options), '00000000-0000-0000-0000-000000000001')
        dispatch.assert_called_once_with(options, 'get_gift', False)
        after = {p: p.read_bytes() for p in self.root.glob('*') if p.is_file()}
        self.assertEqual(before, after)

    def test_single_task_without_runtime_path_stops_before_device_connection(self):
        with patch('pcrscript.runtime.robot_from_config') as connect, patch.object(desktop, 'read_config', side_effect=AssertionError('must not read YAML')):
            with self.assertRaisesRegex(ValueError, 'Extra'):
                desktop.execute(self.root / 'absent.yml', dict(task='caravan', options={}), '00000000-0000-0000-0000-000000000001')
            connect.assert_not_called()

    def test_daily_dispatch_uses_core_runtime(self):
        with (patch('pcrscript.run_session.RunSession', return_value=nullcontext()),
             patch('pcrscript.runtime.open_leidian_emulator', return_value=0) as start,
             patch('pcrscript.runtime.run_script') as run):
            desktop.execute(self.config, dict(task='daily'), '00000000-0000-0000-0000-000000000001')
        start.assert_called_once_with('C:/synthetic')
        run.assert_called_once_with(self.original)

    def test_gui_daily_adb_uses_selected_serial_without_leidian_start(self):
        config = {'Extra': {'dnpath': '', 'adb_serial': 'phone-1'}, 'Task': {1: [['get_gift']]}}
        self.config.write_text(yaml.safe_dump(config), encoding='utf-8')
        from pcrscript.driver import ADBDriver
        with (patch('pcrscript.run_session.RunSession', return_value=nullcontext()),
              patch('pcrscript.runtime.open_leidian_emulator') as start,
              patch('pcrscript.runtime.select_driver', return_value=ADBDriver('phone-1')),
              patch('subprocess.run') as adb,
              patch('pcrscript.run_session.clock.sleep'),
              patch('pcrscript.runtime.run_script') as run):
            desktop.execute(self.config, dict(task='daily'), '00000000-0000-0000-0000-000000000001')
        start.assert_not_called()
        adb.assert_called_once_with(['adb', '-s', 'phone-1', 'shell', 'monkey', '-p', 'com.bilibili.priconne', '1'], check=True)
        run.assert_called_once_with(config)

    def test_memory_dispatch_keeps_callers_options_unchanged(self):
        from pcrscript.runtime import run_task_with_config
        options = {'Extra': {'dnpath': 'C:/synthetic'}, 'Caravan': {'timeout': 10}}
        with patch('pcrscript.runtime.robot_from_config') as connect:
            run_task_with_config(options, 'caravan', option_overrides={'timeout': 20})
        self.assertEqual(options['Caravan']['timeout'], 10)
        self.assertEqual(connect.call_args.args[0]['Caravan']['timeout'], 20)
        connect.return_value.run_task.assert_called_once_with('caravan')

    def test_new_config_starts_empty_and_generates_independent_file(self):
        view = desktop.new_config()
        self.assertEqual(desktop.runtime_defaults_path(), self.root / 'runtime_defaults.yml')
        self.assertEqual(view['plan'], [])
        self.assertNotIn('Accounts', view['options'])
        view['plan'] = [dict(enabled=True, name='caravan', args=[])]
        view['new'] = True
        destination = self.root / 'created.yml'
        desktop.save_config(destination, view)
        self.assertEqual(desktop.read_config(destination)['Task'], {1: [['caravan']]})
        self.assertEqual(desktop.read_config(destination)['Accounts'], [])
        self.assertEqual(desktop.read_config(self.config), self.original)

    def test_fresh_workspace_loads_runnable_daily_plan(self):
        defaults = self.root / 'runtime_defaults.yml'
        view = desktop.config_view(defaults)
        enabled = [row for row in view['plan'] if row['enabled']]
        self.assertTrue(enabled)
        desktop.validate_plan(enabled)
        categories = {task['name']: task['category'] for task in view['catalog']}
        self.assertTrue(all(categories[row['name']] == 'daily' for row in enabled))
        self.assertEqual(desktop.read_config(defaults)['Accounts'], [])
        saved = desktop.save_config(defaults, view)
        self.assertEqual([row['name'] for row in saved['plan']], [row['name'] for row in enabled])

    def test_save_as_copies_private_fields_without_modifying_source(self):
        request = desktop.config_view(self.config)
        request.update(source=str(self.config), source_revision=request['revision'], revision='')
        request['plan'] = [dict(enabled=True, name='normal_gacha', args=[])]
        destination = self.root / 'copy.yml'
        desktop.save_config(destination, request)
        copied = desktop.read_config(destination)
        self.assertEqual(copied['Accounts'], self.original['Accounts'])
        self.assertEqual(copied['Task'][1], [['normal_gacha']])
        self.assertEqual(copied['Task'][2], self.original['Task'][2])
        self.assertEqual(desktop.read_config(self.config), self.original)
        with self.assertRaises(ValueError):
            desktop.save_config(destination, request)

    def test_every_task_has_description_and_entry_requirement(self):
        entries = desktop.catalog()
        self.assertTrue(all(len(t['description']) > 15 and t['entry'] for t in entries))
        self.assertEqual({t['name'] for t in entries}, set(desktop.DESCRIPTIONS))

    def test_gui_removes_only_default_home_separators(self):
        config = {'Task': {1: [['tohomepage'], ['schedule'], ['tohomepage', [90, 500], 30]]}}
        view = desktop.config_data(config, '')
        self.assertEqual([row['name'] for row in view['plan']], ['schedule', 'tohomepage'])

    def test_dispatch_returns_home_before_task_and_blocks_task_on_failure(self):
        from pcrscript import Robot
        from pcrscript.tasks import Schedule
        robot = Robot(Mock(get_screen_size=Mock(return_value=(960, 540))), show_progress=False)
        calls = []
        with patch('pcrscript.robot.ToHomePage.run', side_effect=lambda **kw: calls.append('home')) as home, \
             patch.object(Schedule, 'run', side_effect=lambda: calls.append('task')) as task:
            robot.run_task('schedule')
            self.assertEqual(calls, ['home', 'task'])
            home.assert_called_once_with(timeout=60)
            home.side_effect = RuntimeError('navigation timed out')
            with self.assertRaisesRegex(RuntimeError, 'timed out'):
                robot.run_task('schedule')
            self.assertEqual(task.call_count, 1)

    def test_progress_bar_only_uses_interactive_terminal(self):
        from pcrscript import Robot
        from pcrscript.actions import Action
        robot = Robot(Mock(get_screen_size=Mock(return_value=(960, 540))), show_progress=True)

        class Progress:
            def __init__(self, actions):
                self.actions = actions
            def set_description(self, _description):
                pass
            def __iter__(self):
                return iter(self.actions)

        with patch('pcrscript.robot.sys') as system, patch('pcrscript.robot.tqdm', side_effect=lambda actions, **_: Progress(actions)) as bar:
            system.stderr.isatty.return_value = False
            robot.action_squential(Action(), show_progress=True, delay=0, net_error_check=False)
            bar.assert_not_called()
            system.stderr.isatty.return_value = True
            robot.action_squential(Action(), show_progress=True, delay=0, net_error_check=False)
            bar.assert_called_once()

    def test_dispatch_preserves_current_map_and_ocr_navigation(self):
        from pcrscript import Robot
        from pcrscript.tasks import CommonAdventure, Caravan
        robot = Robot(Mock(get_screen_size=Mock(return_value=(960, 540))), show_progress=False)
        with patch('pcrscript.robot.ToHomePage.run') as home, patch.object(CommonAdventure, 'run'), patch.object(Caravan, 'run'):
            robot.run_task('common_adventure')
            robot.run_task('caravan')
            home.assert_not_called()

    def test_daily_ignores_old_default_home_rows_but_keeps_custom_requests(self):
        from pcrscript import Robot
        robot = Robot(Mock(get_screen_size=Mock(return_value=(960, 540))), show_progress=False)
        with patch.object(robot, '_first_enter_check'), patch.object(robot, '_run_task') as dispatch:
            robot.work([['tohomepage'], ['schedule'], ['tohomepage'], ['tohomepage', [90, 500], 10]])
        self.assertEqual([call.args for call in dispatch.call_args_list], [('schedule', []), ('tohomepage', [[90, 500], 10])])

    def test_stop_exits_paused_session_and_releases_lock(self):
        root = self.root / 'cache/daily/runs'
        run_id = '00000000-0000-0000-0000-000000000001'
        with RunSession('synthetic', root=root, run_id=run_id) as session:
            with self.assertRaisesRegex(ValueError, '仍在运行'):
                desktop.ensure_idle()
            atomic_json(session.path / 'control.json', dict(id='pause-test', action='pause'))

            def send_stop():
                deadline = time.monotonic() + 3
                while session.state != 'paused' and time.monotonic() < deadline:
                    time.sleep(.01)
                desktop.control(run_id, 'stop')

            worker = threading.Thread(target=send_stop)
            worker.start()
            try:
                session.checkpoint()
                self.fail('停止应退出任务')
            finally:
                worker.join(timeout=4)
        state = json.loads((session.path / 'status.json').read_text(encoding='utf-8'))
        self.assertEqual(state['state'], 'cancelled')
        self.assertEqual(state['errors'], 0)
        desktop.ensure_idle()

    def test_stop_interrupts_cooperative_sleep(self):
        with RunSession('sleep-test', root=self.root / 'cache/daily/runs') as session:
            atomic_json(session.path / 'control.json', dict(id='stop-test', action='stop'))
            started = time.monotonic()
            clock.sleep(20)
            self.fail('停止不应等待完整 sleep')
        self.assertLess(time.monotonic() - started, 2)
        self.assertEqual(session.state, 'cancelled')

    def test_cancelled_task_report_is_not_left_running(self):
        from pcrscript import Robot
        driver = Mock(get_screen_size=Mock(return_value=(960, 540)))
        with RunSession('cancel-task', root=self.root / 'cache/daily/runs') as session:
            robot = Robot(driver, show_progress=False)
            task = Mock()
            task.return_value.run.side_effect = RunCancelled('synthetic cancel')
            with patch('pcrscript.robot.find_taskclass', return_value=task):
                robot.run_task('synthetic')
        self.assertEqual(robot.task_results[0]['status'], 'cancelled')
        report = json.loads(next(session.path.glob('tasks/*/result.json')).read_text(encoding='utf-8'))
        self.assertEqual(report['status'], 'cancelled')
        self.assertEqual(session.errors, 0)

    def test_control_rejects_stale_heartbeat(self):
        run_id = '00000000-0000-0000-0000-000000000002'
        folder = desktop.run_folder(run_id)
        folder.mkdir(parents=True)
        atomic_json(folder / 'status.json', dict(state='running', heartbeat=time.time()-30))
        with self.assertRaisesRegex(ValueError, '心跳失联'):
            desktop.control(run_id, 'resume')
        self.assertFalse((folder / 'control.json').exists())

    def test_control_retries_transient_status_access_and_keeps_failure_bounded(self):
        run_id = '00000000-0000-0000-0000-000000000003'
        folder = desktop.run_folder(run_id)
        folder.mkdir(parents=True)
        state = json.dumps(dict(state='paused', heartbeat=time.time()))
        with patch.object(Path, 'read_text', side_effect=[PermissionError('synthetic'), state]) as read, \
             patch.object(desktop.time, 'sleep') as sleep:
            self.assertTrue(desktop.control(run_id, 'stop')['requested'])
        self.assertEqual(read.call_count, 2)
        sleep.assert_called_once_with(.05)
        command = json.loads((folder/'control.json').read_text(encoding='utf-8'))
        self.assertEqual(command['action'], 'stop')
        (folder/'control.json').unlink()
        with patch.object(Path, 'read_text', side_effect=PermissionError('synthetic')) as read, \
             patch.object(desktop.time, 'sleep') as sleep:
            with self.assertRaises(PermissionError):
                desktop.control(run_id, 'stop')
        self.assertEqual(read.call_count, 5)
        self.assertEqual(sleep.call_count, 4)
        self.assertFalse((folder/'control.json').exists())


if __name__ == '__main__':
    unittest.main()
