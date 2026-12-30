"""Synthetic first-entry and first-clear safety checks; no account data."""
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

from test_event import frame, fixture, ReplayUI
from pcrscript.tasks.task_story_event import CampaignClean
from pcrscript.tasks.event_first_clear import EventFirstClear
from pcrscript.tasks.event_battle import EventBattles, boss_locked
from pcrscript.game_ui.screen import EventUIError


class FirstEntryTests(TestCase):
    def test_in_battle_dialogue_uses_visible_overlay_before_background_menu(self):
        r = CampaignClean.__new__(CampaignClean)
        r.ui = ReplayUI([])
        s = frame(('测试角色', 280, 403), ('测试台词', 300, 435), ('菜单', 900, 25))
        self.assertFalse(s.battle_dialogue())
        s.image[393:412, 190:365] = (150, 70, 245)
        s.image[420:490, 185:790] = (240, 240, 240)
        self.assertTrue(s.battle_dialogue())
        self.assertTrue(r.story_dialog(s))
        self.assertEqual(r.ui.clicks, [(779, 493)])
        s.items.extend(frame(('跳过这个剧情', 480, 200)).items)
        self.assertFalse(s.battle_dialogue())
        # A one-character speaker name often gives no OCR box.
        unnamed = frame(('测试台词', 300, 435), ('菜单', 900, 25))
        unnamed.image[393:412, 190:365] = (150, 70, 245)
        unnamed.image[420:490, 185:790] = (240, 240, 240)
        self.assertTrue(unnamed.battle_dialogue())
        blank = frame(('菜单', 900, 25))
        blank.image[393:412, 190:365] = (150, 70, 245)
        blank.image[420:490, 185:790] = (240, 240, 240)
        self.assertFalse(blank.battle_dialogue())

    def test_equipment_navigation_reselects_source_party_before_battle(self):
        from pcrscript.tasks.event_strategy import CharacterStatus
        from dataclasses import replace
        b = EventBattles.__new__(EventBattles)
        b.ui = Mock()
        b.ui.wait.return_value = frame(('BOSS详情', 150, 30), ('模式1', 800, 50))
        b.r = Mock(report={})
        members = [CharacterStatus(f'角色{i}', level=100, rank=10, stars=5,
            unique=None if i == 0 else True, unique2=None if i == 0 else False,
            skill_level=100, identity_verified=True) for i in range(5)]
        refreshed = [replace(m) for m in members]
        b.formation = Mock(observed={m.name: m for m in members})
        order = [m.name for m in members]
        def reselect(party):
            b.formation.observed = {m.name: m for m in refreshed}
            return True, {'order': order}
        b.formation.select.side_effect = reselect
        b.formation.inspect_current.return_value = refreshed
        party = SimpleNamespace(name='synthetic', source='https://example.com', members=members)
        with patch('pcrscript.game_ui.character_equipment.inspect_unreleased_equipment', return_value='proof'), \
                patch('pcrscript.tasks.task_home.ToHomePage'):
            b.audit_source_trial(party, {'order': order}, '特别', 1)
        b.formation.select.assert_called_once_with(party)
        self.assertEqual(len(b.r.report['source_trial_audits']), 1)
        self.assertIs(b.r.report['source_trial_audits'][0]['observed'][0]['unique'], False)

    def test_unresolved_equipment_stops_before_remaining_audits_and_reselection(self):
        from pcrscript.tasks.event_strategy import CharacterStatus
        b=EventBattles.__new__(EventBattles);b.ui=Mock();b.r=Mock(report={})
        members=[CharacterStatus(f'角色{i}',identity_verified=True,unique=None,unique2=None) for i in range(5)]
        b.formation=Mock(observed={m.name:m for m in members})
        party=SimpleNamespace(name='synthetic',source='https://example.com',members=members)
        with patch('pcrscript.game_ui.character_equipment.inspect_unreleased_equipment',return_value=None) as inspect,                 patch('pcrscript.tasks.task_home.ToHomePage') as home:
            with self.assertRaisesRegex(EventUIError,'专武状态未确认'):
                b.audit_source_trial(party,{},'特别',1)
        inspect.assert_called_once_with(b.ui,'角色0')
        b.formation.select.assert_not_called()
        # Leave the strengthening page through the shared navigator, then back to the event.
        home.return_value.run.assert_called_once_with(timeout=60)
        b.r.enter.assert_called_once_with()
        b.r.quests.assert_not_called()

    def test_source_trial_audit_blocks_unknown_build_and_changed_lineup(self):
        from pcrscript.tasks.event_strategy import CharacterStatus
        b = EventBattles.__new__(EventBattles)
        b.ui = Mock()
        b.r = SimpleNamespace(report={})
        members = [CharacterStatus(f'角色{i}', level=100, rank=10, stars=5,
            unique=True, unique2=False, skill_level=100, identity_verified=True) for i in range(5)]
        b.formation = Mock()
        b.formation.observed = {m.name:m for m in members}
        b.formation.inspect_current.return_value = members
        party = SimpleNamespace(name='synthetic', source='https://example.com', members=members)
        selection = dict(order=[m.name for m in members])
        b.audit_source_trial(party, selection, '特别', 1)
        party.declared_build={members[0].name:dict(stars=3)}
        with self.assertRaisesRegex(EventUIError,'来源已声明stars'):
            b.audit_source_trial(party,selection,'特别',1)
        party.declared_build={}
        members[0].skill_level = None
        with self.assertRaisesRegex(EventUIError, '培养或专武'):
            b.audit_source_trial(party, selection, '特别', 1)
        members[0].skill_level = 100
        b.formation.inspect_current.return_value = members[::-1]
        with self.assertRaisesRegex(EventUIError, '编队'):
            b.audit_source_trial(party, selection, '特别', 1)
        b.ui.click.assert_not_called()

    def test_special_chapter_reads_new_then_returns_when_mark_clears(self):
        r = CampaignClean.__new__(CampaignClean)
        r.check_deadline = Mock()
        r.log = Mock()
        r.home = Mock()
        home = frame(('小沙月', 60, 322), ('敬启', 60, 337))
        home.notification = Mock(return_value=True)
        new = frame(('章节一览', 480, 40), ('小沙月敬启', 465, 165), ('新内容', 290, 130))
        read = frame(('章节一览', 480, 40), ('小沙月敬启', 465, 165))
        transition = frame(('活动剧情', 790, 380), ('报酬兑换', 280, 380))
        class LoadingUI(ReplayUI):
            def wait(self, predicate, *args, **kwargs):
                for _ in range(8):
                    s = self.capture()
                    if predicate(s):
                        return s
                raise AssertionError('chapter did not open')
        r.ui = LoadingUI([transition, frame(('章节一览', 480, 40)), new, read, read, read])
        r.ui.expect_click = Mock()
        with patch('pcrscript.tasks.task_story_event.time.sleep'):
            r.special_chapter(home)
        self.assertEqual(r.ui.clicks, ['小沙月', '小沙月敬启'])
        r.ui.expect_click.assert_called_once_with('关闭', (350, 440, 615, 515), exact=True)

    def test_counter_badge_is_visible_without_ocr_digits(self):
        s = frame(('任务', 785, 52))
        self.assertFalse(s.counter_badge((787, 3, 832, 30)))
        s.image[3:30, 787:832] = (150, 70, 245)
        self.assertTrue(s.counter_badge((787, 3, 832, 30)))

    def test_mission_receipt_is_closed_before_switching_tabs(self):
        class MissionUI(ReplayUI):
            def expect_click(self, pattern, roi, exact=False):
                self.click(pattern)
            def wait(self, predicate, *args, **kwargs):
                for s in self.frames:
                    if predicate(s):
                        return s
                raise AssertionError('expected reward state missing')
        r = CampaignClean.__new__(CampaignClean)
        r.home = Mock(return_value=frame(('任务', 785, 52), ('16', 806, 15)))
        r.log = Mock()
        ready = frame(('活动任务', 120, 30), ('全部收取', 840, 440))
        ready.image[420:460, 800:880] = (255, 150, 50)
        faded = frame(('活动任务', 120, 30), ('全部收取', 840, 440))
        receipt = frame(('收取报酬', 480, 40), ('收取了以下道具。', 480, 78), ('关闭', 480, 478))
        r.ui = MissionUI([ready, ready, faded, receipt, faded, faded, faded, faded])
        r.missions()
        self.assertEqual(r.ui.clicks, ['任务', '每日', '全部收取', '关闭', '普通', '特别', '称号'])

    def test_exchange_receipt_returns_without_resetting_rewards(self):
        r = CampaignClean.__new__(CampaignClean)
        r.ui = Mock()
        s = frame(('报酬交换', 130, 30), ('获得的报酬将会直接增加到持有道具中。', 480, 385),
                  ('取消', 370, 425), ('重置报酬', 590, 425))
        self.assertTrue(r.entry_dialog(s))
        r.ui.expect_click.assert_called_once_with('取消', (250, 390, 480, 470), exact=True)

    def test_numeric_mission_badge_opens_reward_tabs(self):
        r = CampaignClean.__new__(CampaignClean)
        r.home = Mock(return_value=frame(('任务', 785, 52), ('16', 806, 15)))
        r.ui = Mock()
        r.ui.capture.return_value = frame(('全部收取', 835, 440))
        r.log = Mock()
        r.missions()
        self.assertEqual(r.ui.click.call_args.args[0].text, '任务')
        self.assertEqual([call.args[0] for call in r.ui.expect_click.call_args_list],
                         ['每日', '普通', '特别', '称号'])

    def test_ending_movie_with_credits_needs_no_bottom_caption(self):
        r = CampaignClean.__new__(CampaignClean)
        r.ui = ReplayUI([])
        s = frame(('合成片尾字幕', 300, 90))
        s.image[50:490] = (90, 120, 160)
        self.assertTrue(r.story_dialog(s))
        self.assertEqual(r.ui.clicks, [(898, 45)])
        s.items.extend(frame(('帮助', 480, 40), ('关闭', 480, 478)).items)
        self.assertFalse(s.letterboxed_movie())

    def test_disabled_boss_story_skip_advances_visible_dialogue(self):
        r = CampaignClean.__new__(CampaignClean)
        r.ui = ReplayUI([])
        s = frame(('菜单', 918, 45), ('记录', 775, 140), ('跳过', 885, 140),
                  ('合成角色', 280, 403))
        s.image[110:155, 845:925] = (145, 140, 130)
        self.assertTrue(r.story_dialog(s))
        self.assertEqual(r.ui.clicks, ['菜单', (780, 488)])

    def test_loading_home_badges_are_not_movie_captions(self):
        r = CampaignClean.__new__(CampaignClean)
        r.ui = ReplayUI([])
        self.assertFalse(r.story_dialog(frame(('新内容', 400, 490))))
        self.assertEqual(r.ui.clicks, [])

    def test_interrupted_native_settlement_returns_to_list_without_replaying_battle(self):
        class SettlementUI(ReplayUI):
            def expect_click(self, pattern, roi, exact=False):
                s = self.capture()
                item = s.find(pattern, roi, exact=exact)
                assert item is not None
                self.click(item)
        r = CampaignClean.__new__(CampaignClean)
        r.report = {}
        r.check_deadline = Mock()
        r.log = Mock()
        end = frame(('自动推进结束', 480, 148), ('由于是最终关卡，自动推进停止。', 480, 238),
                    ('13', 555, 200), ('160', 677, 311), ('确认', 480, 370))
        loot = frame(('获得道具', 480, 150), ('初次通关', 120, 235), ('下一步', 840, 480))
        summary = frame(('自动推进报酬一览', 480, 40), ('关闭', 480, 480))
        unlock = frame(('自动推进解锁内容一览', 480, 148), ('关闭', 480, 370))
        quests = frame(('活动关卡·首领', 150, 30))
        summary.items.extend(quests.items)
        unlock.items.extend(quests.items)
        r.ui = SettlementUI([end, end, loot, summary, summary, unlock, unlock, quests])
        self.assertTrue(r.enter())
        self.assertEqual(r.ui.clicks, ['确认', '下一步', '关闭', '关闭'])
        self.assertEqual(r.report['recovered_first_clear']['spent'], 160)
        self.assertEqual(r.report['recovered_first_clear']['cleared'], 13)

    def test_live_event_identity_requires_consistent_title_and_dates(self):
        r = CampaignClean.__new__(CampaignClean)
        r.report = {}
        r.ui = Mock()
        def home(title):
            return frame((title, 470, 400), ('举办时间:09/29~10/22', 480, 446), ('帮助', 920, 50))
        help_screen = frame(('帮助', 480, 40), ('合成活动的标题名称', 320, 173))
        r.ui.capture.return_value = help_screen
        r.home = Mock(side_effect=[home('合成活动的标题名祢'), home('合成活动的标题名弥')]*3)
        with patch('pcrscript.tasks.task_story_event.time.sleep'):
            self.assertEqual(r.event_identity(), '合成活动的标题名称')
        r.home = Mock(side_effect=[home('合成活动的标题名称'), home('另一个合成活动名称')]*3)
        with patch('pcrscript.tasks.task_story_event.time.sleep'), self.assertRaisesRegex(EventUIError, '多帧'):
            r.event_identity()
        r.home = Mock(return_value=frame(('合成活动的标题名称', 470, 400)))
        with self.assertRaisesRegex(EventUIError, '举办时间'):
            r.event_identity()

    def test_title_frame_missing_low_score_main_title_is_reread(self):
        r = CampaignClean.__new__(CampaignClean)
        r.report, r.options = {}, {}
        r.ui = Mock()
        def home(main=True):
            s = frame(('甲衣v乙空的合成节大决战', 385, 379), ('举办时间:11/3011:00~12/2304:59', 480, 446), ('帮助', 920, 50))
            s.items.extend(frame(('合成冬未之夜', 370, 325)).items)
            s.items[-1].score = .9 if main else .81
            return s
        r.ui.capture.return_value = frame(('帮助', 480, 40), ('合成(终末)之夜 甲衣vs乙空的合成节大决战', 320, 173))
        r.home = Mock(side_effect=[home(False), home(), home()])
        with patch('pcrscript.tasks.task_story_event.time.sleep'),                 patch('pcrscript.news.fetch_event_news', side_effect=OSError):
            self.assertEqual(r.event_identity(), '合成(终末)之夜甲衣vs乙空的合成节大决战')
        self.assertEqual(r.home.call_count, 3)

    def test_help_heading_may_carry_parentheses(self):
        r = CampaignClean.__new__(CampaignClean)
        r.report, r.options = {}, {}
        r.ui = Mock()
        def home():
            return frame(('合成冬未之夜', 370, 325), ('甲衣v乙空的合成节大决战', 385, 379),
                         ('举办时间:11/3011:00~12/2304:59', 480, 446), ('帮助', 920, 50))
        r.ui.capture.return_value = frame(('帮助', 480, 40), ('合成(终末)之夜 甲衣vs乙空的合成节大决战', 320, 173))
        r.home = Mock(side_effect=[home(), home()])
        with patch('pcrscript.tasks.task_story_event.time.sleep'),                 patch('pcrscript.news.fetch_event_news', side_effect=OSError):
            self.assertEqual(r.event_identity(), '合成(终末)之夜甲衣vs乙空的合成节大决战')

    def test_boss_unlock_guide_dialogue_is_advanced(self):
        r = CampaignClean.__new__(CampaignClean)
        r.report, r.options = {}, {}
        r.ui = Mock()
        s = frame(('花凛', 263, 403), ('从这边可以挑战获得了更为强大力量的魔物。', 400, 433))
        s.items[0].score = .802
        s.image[394:413, 200:355] = (180, 120, 255)
        s.image[450:495, 220:740] = (250, 250, 250)
        self.assertTrue(r.entry_dialog(s))
        r.ui.click.assert_called_once_with((780, 488))
        story = frame(('菜单', 918, 60), ('从这边可以挑战获得了更为强大力量的魔物。', 400, 433))
        story.image[:] = s.image
        r.ui.click.reset_mock()
        with patch('pcrscript.tasks.event_first_clear.auto_advance_result', return_value=None):
            self.assertFalse(r.entry_dialog(story))
        r.ui.click.assert_not_called()

    def test_tutorials_precede_home_recognition_and_login_receipt(self):
        pages = [
            ('活动限定剧情登场！', '在活动中，可以观看特别的剧情。'),
            ('挑战剧情关卡和首领战吧！', '试试挑战活动关卡和首领战吧。'),
            ('在公会管理协会可以使用活动奖励券', '在奖励兑换处，可以使用活动奖励券交换各种道具。'),
            ('分为3种难度的首领战！', '首领战共设有三种难度。'),
        ]
        for method in ('enter', 'home'):
            r = CampaignClean.__new__(CampaignClean)
            r.check_deadline = Mock()
            r.log = Mock()
            screens = []
            for title, body in pages:
                s = frame((title, 340, 55), ('可可萝', 280, 403), (body, 460, 434))
                s.items.extend(fixture('event_home').items)
                screens.append(s)
            r.ui = ReplayUI(screens + [fixture('event_login_reward'), fixture('event_home'), fixture('event_home')])
            self.assertTrue(getattr(r, method)())
            self.assertEqual(r.ui.clicks, [(780, 488)] * 4 + ['关闭'])

    def test_incomplete_or_unrelated_tutorial_is_not_clicked(self):
        r = CampaignClean.__new__(CampaignClean)
        r.ui = ReplayUI([])
        for items in (
            [('活动限定剧情登场！', 340, 55)],
            [('可可萝', 280, 403), ('购买体力', 460, 434)],
            [('活动限定剧情登场！', 340, 55), ('可可萝', 280, 403)],
        ):
            self.assertFalse(r.entry_dialog(frame(*items)))
        self.assertEqual(r.ui.clicks, [])


class FirstClearTests(TestCase):
    def test_receipt_budget_survives_natural_and_level_up_stamina_recovery(self):
        for remaining, recovered in [(40, 0), (41, 1), (453, 413)]:
            with self.subTest(remaining=remaining):
                run = self.make_runner()
                run.b.quest_catalog.side_effect = [{'活动关卡N-1': 0}, {'活动关卡N-1': 3, '活动关卡H-3': 3}]
                run.r.quests = Mock(return_value=frame((f'{remaining}/413', 720, 25)))
                plan = {'stamina_before': 200, 'max_cost': 160, 'result': {'spent': 160}}
                with patch.object(run, 'open_formation'), patch.object(run, 'advance', return_value=plan) as advance:
                    run.run()
                advance.assert_called_once()
                self.assertEqual(run.spent, 160)
                self.assertEqual(plan['stamina_recovered_inferred'], recovered)
                with self.assertRaisesRegex(EventUIError, '上限'):
                    run.plan(self.plan_frame(cost='50', stamina='500'))

    def test_extra_stamina_loss_or_receipt_over_preview_stops_continuation(self):
        for remaining, receipt in [(39, 160), (40, 161), (40, 0)]:
            run = self.make_runner()
            run.b.quest_catalog.return_value = {'活动关卡N-1': 0}
            run.r.quests = Mock(return_value=frame((f'{remaining}/413', 720, 25)))
            with patch.object(run, 'open_formation'), patch.object(run, 'advance', return_value={
                    'stamina_before': 200, 'max_cost': 160, 'result': {'spent': receipt}}) as advance:
                with self.assertRaises(EventUIError):
                    run.run()
            advance.assert_called_once()

    def test_stamina_shortage_collects_guild_house_once_then_retries(self):
        from pcrscript.tasks.event_first_clear import StaminaShortage
        for collected, calls in [(True, 2), (False, 2)]:
            with self.subTest(collected=collected):
                run = self.make_runner()
                run.b.quest_catalog.return_value = {'活动关卡N-1': 0}
                shortage = StaminaShortage('自动推进体力不足')
                with patch.object(run, 'open_formation'),                         patch.object(run, 'advance', side_effect=[shortage, shortage]) as advance,                         patch.object(run, 'collect_house_stamina', return_value=collected) as house:
                    with self.assertRaises(StaminaShortage):
                        run.run()
                house.assert_called_once()
                self.assertEqual(advance.call_count, calls)

    def test_opt_in_starts_without_recovery_once_after_guild_house(self):
        from pcrscript.tasks.event_first_clear import StaminaShortage
        run = self.make_runner()
        run.without_recovery = True
        run.r.report['pending'] = []
        run.b.quest_catalog.side_effect = [{'活动关卡N-1': 0}, {'活动关卡N-1': 0}, {'活动关卡N-1': 3}]
        run.r.quests = Mock(return_value=frame(('4/413', 720, 25)))
        plan = {'stamina_before': 134, 'max_cost': 160, 'result': {'spent': 130, 'cleared': 9, 'stamina_short': True}}
        with patch.object(run, 'open_formation'),                 patch.object(run, 'advance', side_effect=[StaminaShortage('短'), plan]) as advance,                 patch.object(run, 'collect_house_stamina', return_value=False):
            run.run()
        self.assertEqual([c.kwargs for c in advance.call_args_list],
                         [{'without_recovery': False}, {'without_recovery': True}])
        self.assertIn('体力用尽', run.r.report['pending'][-1])
        self.assertEqual(run.spent, 130)

    def test_settlement_after_running_out_of_stamina_is_partial(self):
        from pcrscript.tasks.event_first_clear import auto_advance_result
        end = frame(('自动推进结束', 480, 148), ('体力不足，自动推进结束', 480, 238), ('确认', 480, 370),
                    ('9', 555, 200), ('130', 677, 311))
        result = auto_advance_result(ReplayUI([]), end)
        self.assertTrue(result['stamina_short'])
        self.assertEqual((result['cleared'], result['spent']), (9, 130))
        lost = frame(('自动推进结束', 480, 148), ('战斗失败，体力不足', 480, 238), ('9', 555, 200), ('130', 677, 311))
        with self.assertRaises(EventUIError):
            auto_advance_result(ReplayUI([]), lost)

    def test_shortage_preview_is_cancelled_without_refill(self):
        run = self.make_runner()
        run.ui = ReplayUI([self.plan_frame(cost='160', stamina='130'), frame(('队伍编组', 480, 40))])
        run.ui.expect_click = Mock()
        from pcrscript.tasks.event_first_clear import StaminaShortage
        with patch.object(run, 'select_strategy_party', return_value=True):
            run.ui.expect_click.side_effect = lambda *a, **k: None
            run.ui.frames = iter([self.plan_frame(cost='160', stamina='130'), frame(('队伍编组', 480, 40))])
            with self.assertRaises(StaminaShortage):
                run.advance()
        labels = [c.args[0] for c in run.ui.expect_click.call_args_list]
        self.assertEqual(labels, ['下一步', '取消'])

    def strategy_runner(self, pools):
        run = self.make_runner()
        run.area = '测试活动'
        searched = []
        def acquire(key, area, difficulty, mode):
            searched.append((difficulty, mode))
            run.b.source_pools[key] = pools.get((difficulty, mode), [])
        run.b.source_pools = {}
        run.b.acquire_boss_pool = acquire
        run.b.formation = SimpleNamespace(observed={}, select=Mock(), avatars=None)
        run.assets = {'cache_hit': True}
        return run, searched

    @staticmethod
    def party(name, basis='source'):
        return SimpleNamespace(name=name, source='https://example.invalid/'+name, build_basis=basis,
                               members=[SimpleNamespace(name='角色'+name)], assumptions=[], declared_build={})

    def test_first_clear_without_any_guide_party_never_uses_saved_team(self):
        run, searched = self.strategy_runner({})
        with self.assertRaisesRegex(EventUIError, '未找到可编成的本期首领攻略队伍'):
            run.advance()
        self.assertEqual(searched, list(__import__('pcrscript.tasks.event_first_clear', fromlist=['x']).STRATEGY_SCOPES))
        self.assertEqual(run.ui.clicks, [])

    def test_first_clear_uses_hardest_fieldable_guide_and_stops_searching(self):
        hard, easier, lower = self.party('SP+'), self.party('SP+备选'), self.party('SP')
        run, searched = self.strategy_runner({('special_plus', 3): [hard, easier], ('special', 3): [lower]})
        run.b.formation.select.side_effect = [(False, {'unready': ['缺少角色']}), (True, {'order': ['角色SP+备选']})]
        with patch('pcrscript.tasks.portrait_selection.portrait_trial', return_value=None):
            self.assertTrue(run.select_strategy_party())
        self.assertEqual(searched, [('special_plus', 3)])
        basis = run.r.report['first_clear_basis']
        self.assertEqual((basis['party'], basis['scope']['difficulty'], basis['scope']['mode']), ('SP+备选', 'special_plus', 3))
        self.assertEqual(run.rejected, {'SP+'})

    def test_auto_advance_leaves_combat_controls_to_game_and_checks_end_reason(self):
        for reason, succeeds in [('由于是最终关卡，自动推进结束', True), ('战斗失败，自动推进结束', False)]:
            run = self.make_runner()
            settings = self.plan_frame()
            settings.items.extend(frame(('立即发动', 365, 293), ('战斗开始', 590, 480)).items)
            settings.image[279:306, 274:301] = (255, 150, 50)
            settings.image[460:501, 540:641] = (255, 150, 50)
            battle = frame(('菜单', 900, 30), ('1:20', 800, 30))
            end = frame(('自动推进结束', 480, 148), (reason, 480, 238), ('确认', 480, 370),
                        ('13', 555, 200), ('160', 677, 311))
            # Effects hid the clock and menu glyph; the prompt is recoverable.
            hidden = frame(('菜单', 900, 30), ('正在自动进行', 98, 72), ('98140年', 800, 30))
            prompt = frame(('自动推进停止', 480, 147), ('停止自动推进吗？', 478, 239),
                           ('取消', 370, 371), ('确认', 590, 371))
            run.ui = ReplayUI([settings, settings, battle, hidden, prompt, end])
            run.ui.expect_click = Mock()
            run.b.combat = SimpleNamespace(match=lambda key, screen: screen is battle)
            run.r.entry_dialog = Mock(return_value=False)
            run.r.story_dialog = Mock(return_value=False)
            with patch.object(run, 'select_strategy_party', return_value=True),                     patch('pcrscript.tasks.event_first_clear.time.sleep'):
                if succeeds:
                    self.assertIn('最终关卡', run.advance()['end_reason'])
                else:
                    with self.assertRaisesRegex(EventUIError, '提前停止'):
                        run.advance()
            self.assertEqual(run.ui.clicks, ['立即发动', '战斗开始', '取消'])
            run.r.story_dialog.assert_not_called()

    def make_runner(self, budget=200):
        r = SimpleNamespace(options={'max_first_clear_stamina': budget}, report={},
                            check_deadline=Mock(), report_progress=Mock(), log=Mock(), home=Mock())
        ui = ReplayUI([])
        b = SimpleNamespace(r=r, ui=ui, quest_catalog=Mock(), strategy_area=Mock(return_value=None))
        return EventFirstClear(b)

    def plan_frame(self, cost='160', stamina='834', target='H-3'):
        return frame(('自动推进设定', 480, 40),
                     (f'自动推进至活动关卡{target}时，最多消耗以下的体力。', 400, 125),
                     (cost, 455, 157), (stamina, 685, 157))

    def test_plan_checks_endpoint_and_remaining_budget(self):
        run = self.make_runner()
        self.assertEqual(run.plan(self.plan_frame()), {'target': 'H-3', 'max_cost': 160, 'stamina_before': 834})
        run.spent = 50
        with self.assertRaisesRegex(EventUIError, '上限'):
            run.plan(self.plan_frame())
        run.spent = 0
        with self.assertRaisesRegex(EventUIError, '终点发生变化'):
            run.plan(self.plan_frame(target='H-4'))

    def test_recovered_partial_receipt_counts_toward_budget(self):
        run = self.make_runner()
        run.r.report['recovered_first_clear'] = {'spent': 60, 'cleared': 6, 'final': False}
        recovered = EventFirstClear(run.b)
        with self.assertRaisesRegex(EventUIError, '上限'):
            recovered.plan(self.plan_frame())
        self.assertEqual(recovered.ui.clicks, [])

    def test_missing_numbers_or_insufficient_stamina_never_click(self):
        for cost, stamina in [('?', '834'), ('160', '?'), ('160', '100'), ('0', '834')]:
            run = self.make_runner()
            with self.assertRaises(EventUIError):
                run.plan(self.plan_frame(cost, stamina))
            self.assertEqual(run.ui.clicks, [])

    def test_already_cleared_catalog_never_starts_battle(self):
        run = self.make_runner()
        run.b.quest_catalog.return_value = {'活动关卡N-1': 3, '活动关卡H-3': 3}
        run.run()
        self.assertEqual(run.ui.clicks, [])

    def test_no_progress_never_starts_second_attempt(self):
        run = self.make_runner()
        run.b.quest_catalog.return_value = {'活动关卡N-1': 0, '活动关卡N-2': 0}
        run.r.quests = Mock(return_value=frame(('824/413', 720, 25)))
        with patch.object(run, 'open_formation'), patch.object(run, 'advance', return_value={
                'stamina_before': 834, 'max_cost': 160, 'result': {'spent': 10}}) as advance:
            with self.assertRaisesRegex(EventUIError, '进度未变化'):
                run.run()
            advance.assert_called_once()

    def test_missing_final_stage_is_not_complete(self):
        run = self.make_runner()
        run.target = 'H-3'
        run.b.quest_catalog.return_value = {'活动关卡N-1': 3, '活动关卡H-1': 3}
        with self.assertRaisesRegex(EventUIError, '最终关卡'):
            run.run()


class ScenarioSupportTests(TestCase):
    def test_unknown_trial_equipment_skips_party_without_battle(self):
        from pcrscript.tasks.event_strategy import EventParty
        b = EventBattles.__new__(EventBattles)
        b.ui = Mock()
        b.r = SimpleNamespace(options=dict(require_source_settings=True),
            report=dict(battles=[],pending=[]), check_deadline=Mock(), report_progress=Mock(), log=Mock())
        b.r.home = Mock(return_value=frame(('合成活动',400,200)))
        b.r.quests = Mock(return_value=frame(('剧本模式',825,230),('特别',825,302),('特别战斗+',825,371)))
        b.open_boss_detail = Mock(return_value=frame(('特别战斗/模式1',260,45)))
        party = EventParty('synthetic','https://example.com/source',[],build_basis='local_trial')
        b.source_pools = {('合成活动','special',1):[party]}
        b.formation = Mock()
        b.formation.select.return_value = (True,dict(order=[]))
        b.audit_source_trial = Mock(side_effect=EventUIError('专武状态未确认，未开战'))
        b.can_search_more = Mock(return_value=False)
        b.combat = Mock()
        with patch('pcrscript.news.fetch_event_news',return_value=SimpleNamespace(hatsune=SimpleNamespace(name='合成活动'))), \
                patch('pcrscript.tasks.portrait_selection.portrait_trial',return_value=None), \
                patch('pcrscript.tasks.event_battle.next_boss_party',side_effect=[party,None]), \
                patch('pcrscript.tasks.event_battle.boss_cleared',side_effect=lambda s,row: row.text=='剧本模式'), \
                patch('pcrscript.tasks.event_battle.boss_locked',side_effect=lambda s,row: row.text=='特别战斗+'):
            b.bosses()
        b.combat.run.assert_not_called()
        self.assertIn('专武状态未确认',b.r.report['battles'][0]['unready']['reason'])
        self.assertTrue(any('无可用' in reason for reason in b.r.report['pending']))

    def test_lost_roster_is_not_refought_under_another_source_name(self):
        from pcrscript.tasks.event_strategy import EventParty, MemberRequirement
        from pcrscript.tasks.event_battle import BattleResult
        b = EventBattles.__new__(EventBattles)
        b.ui = Mock()
        b.r = SimpleNamespace(options=dict(require_source_settings=True),
            report=dict(battles=[],pending=[]), check_deadline=Mock(), report_progress=Mock(), log=Mock())
        b.r.home = Mock(return_value=frame(('合成活动',400,200)))
        b.r.quests = Mock(return_value=frame(('剧本模式',825,230),('特别',825,302),('特别战斗+',825,371)))
        b.open_boss_detail = Mock(return_value=frame(('特别战斗/模式1',260,45)))
        members = lambda: [MemberRequirement(n, None, None, None, None, None) for n in ('合成甲','合成乙')]
        first = EventParty('来源一','https://example.com/1',members(),build_basis='local_trial')
        second = EventParty('来源二','https://example.com/2',list(reversed(members())),build_basis='local_trial')
        b.source_pools = {('合成活动','special',1):[first, second]}
        b.formation = Mock()
        b.formation.select.return_value = (True,dict(order=['合成甲','合成乙']))
        b.audit_source_trial = Mock()
        b.can_search_more = Mock(return_value=False)
        b.combat = Mock()
        b.combat.run.return_value = BattleResult('failed', '战斗失败')
        with patch('pcrscript.news.fetch_event_news',return_value=SimpleNamespace(hatsune=SimpleNamespace(name='合成活动'))), \
                patch('pcrscript.tasks.portrait_selection.portrait_trial',return_value=None), \
                patch('pcrscript.tasks.event_battle.next_boss_party',side_effect=[first,second,None]), \
                patch('pcrscript.tasks.event_battle.boss_cleared',side_effect=lambda s,row: row.text=='剧本模式'), \
                patch('pcrscript.tasks.event_battle.boss_locked',side_effect=lambda s,row: row.text=='特别战斗+'):
            b.bosses()
        b.combat.run.assert_called_once()
        skipped = [row for row in b.r.report['battles'] if row.get('party') == '来源二']
        self.assertIn('未重复开战', skipped[0]['unready']['reason'])

    def test_source_retries_share_budget_and_exclude_unusable_sources(self):
        b = EventBattles.__new__(EventBattles)
        b.r = SimpleNamespace(options=dict(sources=dict(max_videos=3)), report={}, check_deadline=Mock())
        b.source_pools, b.source_exclusions, b.source_search_progress = {}, {}, {}
        key = ('合成活动', 'special', 1)
        with patch('pcrscript.tasks.event_battle.boss_parties', side_effect=[
                ([], dict(inspected_sources=['https://example.com/one'])),
                ([], dict(inspected_sources=['https://example.com/two', 'https://example.com/three']))]) as acquire:
            b.acquire_boss_pool(key, *key)
            self.assertTrue(b.can_search_more(key))
            b.acquire_boss_pool(key, *key)
            self.assertFalse(b.can_search_more(key))
        self.assertEqual(acquire.call_args_list[0].args[0]['sources']['max_videos'], 3)
        self.assertEqual(acquire.call_args_list[1].args[0]['sources']['max_videos'], 2)
        self.assertEqual(acquire.call_args_list[1].kwargs['exclude_sources'], frozenset(['https://example.com/one']))

    def test_gold_artwork_does_not_block_reading_available_boss_detail(self):
        s = frame(('特别', 825, 302), ('特别战斗+', 825, 371))
        s.image[272:302, 730:760] = (30, 180, 230)
        self.assertFalse(boss_locked(s, s.items[0]))
        detail = frame(('BOSS详情', 130, 40), ('特别战斗/模式1', 260, 45))
        b = EventBattles.__new__(EventBattles)
        b.ui = ReplayUI([detail])
        self.assertIs(b.open_boss_detail(s.items[0]), detail)
        self.assertEqual(b.ui.clicks, ['特别'])

    def test_padlock_glyph_is_associated_only_with_its_own_row(self):
        import cv2 as cv
        from pathlib import Path
        s = frame(('特别', 825, 302), ('特别战斗+', 825, 371))
        glyph = cv.imread(str(Path(__file__).parents[1]/'images/symbol_luna_tower_lock.png'))
        s.image[353:353+glyph.shape[0], 732:732+glyph.shape[1]] = glyph
        self.assertFalse(boss_locked(s, s.items[0]))
        self.assertTrue(boss_locked(s, s.items[1]))

    def test_fixed_support_requires_two_matching_identifications(self):
        initial = frame(('队伍编组', 480, 40), ('支援', 585, 88))
        screen = frame(('队伍编组', 480, 40), ('在首领战（剧本模式）中，最多可编入5名', 780, 490),
                       ('支援角色。此外，也不会消耗玛那。', 780, 505))
        for second, valid in [(['角色甲', '角色乙', '角色丙', '角色丁', '角色戊'], True),
                              (['角色甲', '角色乙', '角色丙', '角色丁', None], False),
                              (['角色甲', '角色乙', '角色丙', '角色丁', '角色己'], False)]:
            b = EventBattles.__new__(EventBattles)
            b.r = SimpleNamespace(options={}, report={}, check_deadline=Mock())
            b.ui = ReplayUI([initial, screen, screen, screen])
            b.formation = SimpleNamespace(occupied_slots=lambda s: list(range(5)),
                                          slots=[(96+109*i, 452) for i in range(5)], slot_top=405)
            index = Mock()
            index.query.side_effect = [['角色甲', '角色乙', '角色丙', '角色丁', '角色戊'], second]
            with patch('pcrscript.game_ui.avatar_assets.ensure_avatar_index', return_value=(index, {})), \
                    patch('pcrscript.tasks.event_battle.time.sleep'):
                if valid:
                    party, selection = b.scenario_support()
                    self.assertEqual(party.build_basis, 'fixed_support')
                    self.assertEqual(selection['order'], second)
                else:
                    with self.assertRaises(EventUIError):
                        b.scenario_support()
            self.assertEqual(b.ui.clicks, ['支援'])
