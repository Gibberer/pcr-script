"""Synthetic UI/game boundaries; no account data, screenshots or network."""
from datetime import datetime, timedelta
from dataclasses import asdict, replace
from contextlib import closing
from hashlib import sha256
import json
import sqlite3
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch

import cv2 as cv
import numpy as np

from pcrscript import Robot
from pcrscript.constants import SERVER_TIMEZONE
from pcrscript.game_ui import abyss_subjugation as field
from pcrscript.game_ui.screen import EventScreen, EventUIError, TextBox, normalized
from pcrscript.tasks import AbyssSubjugation, Event, EventNews
from pcrscript.tasks.event_battle import BattleResult
from pcrscript.tasks.event_strategy import CharacterStatus, EventParty, MemberRequirement
from pcrscript.tasks.subjugation_party import character_talents, require_event_talent
from pcrscript.tasks.party_preparation import party_fingerprint
from pcrscript.tasks.task_abyss_subjugation import validate_options, BossPartyUnavailable
from pcrscript.runtime import modify_task_list, run_task_with_config
from functools import partial
from ui_fixtures import screen as synthetic_screen

START = datetime(2026, 10, 2, 12, tzinfo=SERVER_TIMEZONE)
NOW = START+timedelta(hours=1)
EVENT = Event(START.timestamp(), datetime(2026, 10, 7, 4, 59, 59, tzinfo=SERVER_TIMEZONE).timestamp(),
              '深渊讨伐战', dict(abyss_id=1, boss_ticket_id=70001, talent_id=2, title='合成深渊'))

screen = partial(synthetic_screen, box_half_size=(24, 8), button_half_size=(50, 22))

def party():
    return EventParty('synthetic', '合成游戏保存队伍',
        [MemberRequirement('合成角色'+str(i), 100, 10, 5, True, False, True, 100) for i in range(5)],
        build_basis='local_trial', allow_deaths=5)


class BossSignatureTests(TestCase):
    def test_boss_name_drops_an_ocr_comma_before_the_level(self):
        self.assertEqual(field.boss_name(screen(('冰霜魔狼，等级：200', 400, 233))), '冰霜魔狼')

    def test_long_boss_name_keeps_adjacent_level_in_the_info_row(self):
        s=screen(('合成首领(多部位)',440,233),('等级.100',560,233),('弱点',630,233))
        ui=Mock()
        ui.read_region.return_value=screen()
        with patch.object(field,'boss_detail',return_value=True), \
             patch.object(field,'boss_health',return_value=(43747169,80000000)):
            self.assertEqual(field.boss_signature(ui,s),dict(
                boss='合成首领(多部位)',level=100,maximum_hp=80000000))
            s.items[1].score=.94
            self.assertIsNone(field.boss_signature(ui,s))
            ui.read_region.return_value=screen(('合成首领(多部位)等级.100',440,233))
            self.assertEqual(field.boss_signature(ui,s)['boss'],'合成首领(多部位)')

    def test_uncertain_level_label_needs_independent_matching_numeric_read(self):
        s=screen(('合成首领',440,233),('等级.100',495,233),('弱点',590,233))
        s.items[1].score=.92
        ui=Mock(number=Mock(return_value=100),read_region=Mock(return_value=screen()))
        with patch.object(field,'boss_detail',return_value=True), \
             patch.object(field,'boss_health',return_value=(43747169,80000000)):
            self.assertEqual(field.boss_signature(ui,s)['level'],100)
            for wrong in (None,90):
                ui.number.return_value=wrong
                self.assertIsNone(field.boss_signature(ui,s))

class Game:
    def __init__(self):
        self.page = 'adventure'
        self.kind, self.difficulty, self.index = 'outpost', '普通', 0
        self.mode = 'real'
        self.quantity = 1
        self.stamina = 1000
        self.tickets = 0
        self.attempts = {d: 4 for d in field.DIFFICULTIES}
        self.outpost_clears = set()
        self.boss_clears = set()
        self.normal_commits = 0
        self.real_battles = 0
        self.sweeps = []
        self.clicks = []
        self.simulation_wins = True
        self.simulation_damage = 0
        self.simulation_deaths = 0
        self.simulation_end = 1
        self.allowed_deaths = []
        self.real_damage = None
        self.health = {}
        self.damage_records = {}
        self.outpost_wins = True
        self.lose_receipt = False
        self.boss_settlement = False
        self.corrupt_counter = False
        self.confirmation_cost_delta = 0
        self.batch_outposts = False
        self.batch_quantities = {}
        self.batch_ticket_delta = 0
        self.batch_confirmation_delta = 0
        self.entry_loading_frames = 0
        self.selector_scroll = 0
        self.task = None

    def capture(self, **kwargs):
        if self.lose_receipt and self.page == 'receipt':
            self.lose_receipt = False
            self.page = 'home'
            raise EventUIError('合成截图连接中断')
        if self.page == 'adventure':
            if self.entry_loading_frames:
                self.entry_loading_frames -= 1
                return screen(('冒险', 100, 30))
            return screen(('冒险', 100, 30), ('深渊讨伐战', 600, 300))
        if self.page == 'home':
            return screen(('深渊讨伐战', 135, 30), ('合成深渊', 100, 70),
                ('举办时间:10/0212:00～10/0704:59', 156, 101), ('前哨关卡', 153, 138),
                ('讨伐委托证', 770, 405), (str(self.tickets), 850, 405),
                ('体力', 680, 24), (str(self.stamina)+'/413', 742, 24),
                *[(d, 154, y) for d, y in zip(field.DIFFICULTIES, field.OUTPOST_Y)],
                *[(str(self.attempts[d])+'/4', 222, y+26) for d, y in zip(field.DIFFICULTIES, field.OUTPOST_Y)],
                *((('一键扫荡', 164, 437),) if self.batch_outposts else ()),
                *[('首领', x, 340) for x in (440, 627, 803)])
        if self.page == 'outpost_batch':
            amounts = {d: n for d, n in self.batch_quantities.items() if n}
            rows = []
            for i, (difficulty, amount) in enumerate(reversed(list(amounts.items()))):
                y = 146+64*i
                rows.extend([('前哨关卡', 93, y-28), ('深渊讨伐战', 116, y),
                    (difficulty, 224, y), ('跳过次数', 832, y-27),
                    (str(self.attempts[difficulty])+'/4', 470, y), (str(amount), 878, y)])
            total = sum(amounts.values())
            return screen(('一键扫荡确认', 480, 42), *rows,
                ('消耗体力', 80, 361), (str(total*25+self.confirmation_cost_delta), 240, 360),
                ('体力', 280, 361), (str(self.stamina), 456, 360),
                ('消耗券', 84, 390), (str(total), 247, 390),
                ('合计扫荡次数', 842, 351), (str(total), 872, 381),
                (str(len(amounts))+'处', 730, 381), ('取消', 370, 480), ('挑战', 590, 480),
                blue=('挑战',))
        if self.page == 'normal':
            q = '使用'+str(self.quantity)+'张'
            return screen(('前哨关卡', 110, 52), (self.difficulty, 255, 52),
                ('剩余挑战次数', 397, 459), (str(self.attempts[self.difficulty])+'/4', 555, 459),
                (str(self.stamina), 190, 459), (str(self.stamina-self.quantity*25), 300, 459),
                (q, 756, 377), ('取消', 668, 459), ('挑战', 840, 459),
                blue=(('挑战',) if self.attempts[self.difficulty] else ())
                     +((q,) if self.difficulty in self.outpost_clears and self.attempts[self.difficulty] else ()))
        if self.page == 'selector':
            names = ('极难', *field.DIFFICULTIES) if (self.index, '高难') in self.boss_clears else field.DIFFICULTIES
            rows = [(d, 109+i*99-self.selector_scroll*90) for i, d in enumerate(names)]
            rows = [(d, y) for d, y in rows if 75 <= y <= 399]
            locked = [(d, y) for d, y in rows if d != '普通'
                      and (self.index, field.BOSS_DIFFICULTIES[field.BOSS_DIFFICULTIES.index(d)-1]) not in self.boss_clears]
            frame = screen(('首领难度选择', 480, 42), ('关闭', 480, 480),
                *[(d, 476, y) for d, y in rows],
                *[('通关', 306, y-30) for d, y in rows if (self.index, d) in self.boss_clears],
                ('讨伐委托证', 333, 430), (str(self.tickets), 683, 430),
                yellow=[(260, y-38, 299, y+5) for _, y in locked])
            for _, y in locked:
                frame.image[y-8:y+8, 536:544] = (164, 178, 197)
            return frame
        if self.page == 'boss':
            q = '使用'+str(self.quantity)+'张'
            cleared = (self.index, self.difficulty) in self.boss_clears
            return screen(('BOSS详情', 109, 52), (self.difficulty, 217, 52),
                ('模拟战', 748, 109), ('实战', 866, 109),
                ('现在的设定为模拟战。', 760, 375) if self.mode == 'simulation' else ('跳过伤害', 644, 333),
                ('合成首领'+str(self.index)+'等级.100', 398, 237),
                (str(self.health.get((self.index, self.difficulty), 80000000))+'/80000000', 610, 274),
                ('讨伐委托证张数', 670, 426), (str(self.tickets), 850, 426),
                (str(self.damage_records.get((self.index, self.difficulty), 80000000)) if cleared or (self.index, self.difficulty) in self.damage_records else '-', 875, 333),
                ('券', 627, 310), ('200', 802, 310),
                *((q, 756, 377),) if self.mode == 'real' else (),
                ('取消', 668, 469), ('挑战', 840, 469),
                blue=(('挑战',) if self.tickets or self.mode == 'simulation' else ())
                     +((q,) if cleared and self.mode == 'real' and self.tickets else ()),
                yellow=[(831, 94, 904, 118)] if self.mode == 'real' else [(711, 94, 785, 118)])
        if self.page == 'formation':
            return screen(('队伍编组', 480, 42), ('当前的成员', 110, 390),
                          ('取消', 715, 455), ('战斗开始', 855, 455), blue=('战斗开始',))
        if self.page in ('special', 'special_auto'):
            return screen(('自动特别装备设定' if self.page == 'special_auto' else '特别装备设定', 480, 42),
                          ('取消', 370 if self.page == 'special_auto' else 145, 479))
        if self.page == 'confirmation':
            cost_label = '消耗体力' if self.kind.startswith('outpost') else '消耗讨伐委托证'
            cost = self.quantity*25 if self.kind.startswith('outpost') else self.quantity
            if self.kind == 'outpost_batch':
                cost += self.batch_confirmation_delta
            return screen(('扫荡券确认', 480, 147), (cost_label, 300, 281),
                          (str(cost+self.confirmation_cost_delta), 466, 281), ('消耗券', 300, 307),
                          (str(self.quantity), 470, 307), ('取消', 370, 370), ('确认', 590, 370), blue=('确认',))
        if self.page == 'limited_shop':
            return screen(('限定商店', 480, 40), ('取消', 590, 475), ('一键购买', 800, 475))
        if self.page == 'failure':
            return screen(('战斗失败', 480, 42), ('前往深渊讨伐战', 810, 495))
        if self.page == 'receipt':
            return screen(('扫荡结果', 480, 42), ('关闭', 480, 480))
        if self.page == 'boss_settlement':
            return screen(('首领结算', 480, 42), ('跳过次数', 300, 91),
                          ('击破次数', 520, 91), ('关闭', 480, 480))
        raise AssertionError(self.page)

    def click(self, target, **kwargs):
        x, y = target.center if isinstance(target, TextBox) else target
        text = target.text if isinstance(target, TextBox) else ''
        self.clicks.append((self.page, text, x, y))
        if self.page == 'adventure':
            self.page = 'home'
        elif self.page == 'home':
            if text == '一键扫荡':
                self.kind, self.page = 'outpost_batch', 'outpost_batch'
                self.batch_quantities = {d: n for d, n in self.attempts.items() if d in self.outpost_clears and n}
            elif text in field.DIFFICULTIES:
                self.kind, self.difficulty, self.page = 'outpost', text, 'normal'
                self.quantity = self.attempts[text] if text in self.outpost_clears else 1
            elif text == '首领':
                self.index = min(range(3), key=lambda i: abs((440, 627, 803)[i]-x))
                self.kind, self.page = 'boss', 'selector'
                self.selector_scroll = 0
        elif self.page == 'selector':
            if text == '关闭':
                self.page = 'home'
            elif text in field.BOSS_DIFFICULTIES:
                self.difficulty, self.page, self.quantity = text, 'boss', 1
        elif self.page in ('normal', 'boss'):
            if text == '取消':
                self.page = 'home'
            elif text in ('模拟战', '实战'):
                self.mode = 'simulation' if text == '模拟战' else 'real'
            elif text == '挑战':
                self.page = 'formation'
            elif text.startswith('使用'):
                self.page = 'confirmation'
            elif x in (831, 880):
                self.quantity += 1
            elif x in (676, 630):
                self.quantity -= 1
        elif self.page == 'formation':
            if text == '取消':
                self.page = 'normal' if self.kind == 'outpost' else 'boss'
            elif text == '战斗开始':
                self.page = 'battle'
        elif self.page == 'outpost_batch':
            if text == '取消':
                self.page = 'home'
            elif text == '挑战':
                self.quantity = sum(self.batch_quantities.values())
                self.page = 'confirmation'
        elif self.page in ('special', 'special_auto'):
            if text != '取消':
                raise AssertionError('Uncommitted equipment must only be cancelled')
            self.page = 'special' if self.page == 'special_auto' else 'formation'
        elif self.page == 'confirmation':
            if text == '取消':
                self.page = 'outpost_batch' if self.kind == 'outpost_batch' else 'normal' if self.kind == 'outpost' else 'boss'
            else:
                plan = self.task.state['pending']
                if self.kind.startswith('outpost'):
                    self.normal_commits += 1
                    if not self.corrupt_counter:
                        amounts = self.batch_quantities if self.kind == 'outpost_batch' else {self.difficulty: self.quantity}
                        for difficulty, quantity in amounts.items():
                            self.attempts[difficulty] -= quantity
                    self.stamina -= plan['stamina_cost']
                    self.tickets += self.quantity+(self.batch_ticket_delta if self.kind == 'outpost_batch' else 0)
                else:
                    self.tickets -= self.quantity
                self.sweeps.append(('outpost_batch', dict(self.batch_quantities)) if self.kind == 'outpost_batch'
                                   else (self.kind, self.index, self.difficulty, self.quantity))
                self.page = 'receipt'
        elif self.page == 'receipt':
            self.page = 'boss_settlement' if self.kind == 'boss' and self.boss_settlement else 'home'
        elif self.page == 'boss_settlement':
            if text != '关闭':
                raise AssertionError('settlement must only be closed')
            self.page = 'home'
        elif self.page == 'limited_shop':
            if text != '取消':
                raise AssertionError('limited shop must only be dismissed')
            self.page = 'home'
        elif self.page == 'failure':
            self.page = 'home'

    def combat(self, selected, order):
        self.assert_party(selected, order)
        self.allowed_deaths.append(selected.allow_deaths)
        if self.page != 'formation':
            raise AssertionError('shared combat must own the single start click')
        self.click(self.capture().find('战斗开始'))
        if self.kind == 'outpost':
            won = self.outpost_wins
            if won:
                self.normal_commits += 1
                self.attempts[self.difficulty] -= 1
                self.stamina -= 25
                self.tickets += 1
                self.outpost_clears.add(self.difficulty)
        elif self.mode == 'simulation':
            won = self.simulation_wins
            self.task._battle_samples = [dict(seconds=self.simulation_end+i,
                hp=80000000-self.simulation_damage, max_hp=80000000,
                dark_portraits=self.simulation_deaths,
                living_portraits=5-self.simulation_deaths) for i in (4, 2, 0)]
        else:
            self.real_battles += 1
            self.tickets -= 1
            key = (self.index, self.difficulty)
            damage = self.real_damage if self.real_damage is not None else 80000000
            remaining = self.health.get(key, 80000000)-damage
            if damage > 0:
                self.damage_records[key] = max(damage, self.damage_records.get(key, 0))
            won = remaining <= 0
            if won:
                self.boss_clears.add(key)
                self.health.pop(key, None)
            else:
                self.health[key] = remaining
        if self.kind == 'boss' and self.mode == 'simulation' and self.simulation_damage:
            self.task.combat_result_button(screen(('伤害合计', 100, 20),
                (str(self.simulation_damage), 140, 55), ('TIMEUP', 480, 100), ('下一步', 840, 470)))
        else:
            self.task.combat_result_button(screen(('WIN' if won else '战斗失败', 480, 100), ('下一步', 840, 470)))
        self.page = 'home'
        return BattleResult('failed' if self.kind == 'outpost' and not won else 'settled')

    def scroll_selector(self, screen, roi, direction):
        if self.page != 'selector' or (self.index, '高难') not in self.boss_clears:
            return False
        wanted = 0 if direction < 0 else 1
        changed = wanted != self.selector_scroll
        self.selector_scroll = wanted
        return changed

    def assert_party(self, selected, order):
        if selected.name != 'synthetic' or len(set(order)) != 5 or set(order) != {m.name for m in selected.members}:
            raise AssertionError('wrong synthetic party')

class SubjugationTests(TestCase):
    def test_character_story_after_win_is_skipped_by_its_icon(self):
        task = object.__new__(AbyssSubjugation)
        task.ui = Mock()
        icon = cv.imread('images/btn_skip.png')
        story = screen(('真没想到还能再次来到这个世界呢', 400, 430))
        story.image[:] = 0
        story.image[19:19+icon.shape[0], 865:865+icon.shape[1]] = icon
        self.assertTrue(task.story_dialog(story))
        self.assertEqual(task.ui.click.call_args.args[0], (898.5, 42.0))
        task.ui.reset_mock()
        paused = screen(('真没想到还能再次来到这个世界呢', 400, 430), ('进行中战斗', 320, 130))
        paused.image[:] = story.image
        self.assertFalse(task.story_dialog(paused))
        task.ui.click.assert_not_called()

    def test_boss_sweep_costs_accept_the_upper_row_and_sweep_ticket_label(self):
        for label, query, y in (('消耗讨伐委托证', '消耗讨伐委托证', 243),
                                ('消耗扫荡券', '消耗券', 270)):
            with self.subTest(label=label):
                observed = screen((label, 325, y))
                cv.rectangle(observed.image, (463, y-6), (474, y+6), (60, 60, 60), -1)
                local = screen(('5', 469, y))
                ui = Mock(number=Mock(return_value=None), read_region=Mock(return_value=local))
                self.assertEqual(field.sweep_cost(ui, observed, query), 5)
                crop = ui.read_region.call_args.args[1]
                self.assertLessEqual(crop[0], 463)
                self.assertGreaterEqual(crop[2], 475)

    def test_single_sweep_cost_recovers_only_one_high_confidence_glyph(self):
        for extra_glyph, confidence, expected in ((False, .99, 1), (False, .90, None), (True, .99, None)):
            with self.subTest(extra_glyph=extra_glyph, confidence=confidence):
                observed = screen(('消耗券', 300, 307))
                cv.rectangle(observed.image, (470, 302), (473, 312), (60, 60, 60), -1)
                if extra_glyph:
                    cv.rectangle(observed.image, (452, 302), (456, 312), (60, 60, 60), -1)
                local = screen(('1', 471, 307))
                local.items[0].score = confidence
                ui = Mock(number=Mock(return_value=None), read_region=Mock(return_value=local))
                self.assertEqual(field.sweep_cost(ui, observed, '消耗券'), expected)
                if extra_glyph:
                    ui.read_region.assert_not_called()

    def test_sweep_cost_preserves_disconnected_strokes_and_rejects_multiple_digits(self):
        for text, expected in (('5', 5), ('15', None)):
            with self.subTest(text=text):
                observed = screen(('消耗券', 306, 270))
                cv.rectangle(observed.image, (467, 264), (473, 270), (60, 60, 60), -1)
                cv.rectangle(observed.image, (467, 272), (469, 274), (60, 60, 60), -1)
                local = screen((text, 470, 269))
                ui = Mock(number=Mock(return_value=None), read_region=Mock(return_value=local))
                self.assertEqual(field.sweep_cost(ui, observed, '消耗券'), expected)
                crop = ui.read_region.call_args.args[1]
                self.assertLessEqual(crop[1], 264)
                self.assertGreaterEqual(crop[3], 275)

    def test_one_remaining_outpost_sweeps_after_thin_digit_recovery(self):
        game = Game()
        game.attempts = dict(普通=1, 困难=0, 高难=0)
        game.outpost_clears.update(field.DIFFICULTIES)
        original = game.capture
        def capture(**kwargs):
            observed = original(**kwargs)
            if game.page == 'confirmation':
                observed.items = [t for t in observed.items if tuple(t.center) != (470, 307)]
                cv.rectangle(observed.image, (470, 302), (473, 312), (60, 60, 60), -1)
            return observed
        game.capture = capture
        task = self.task(game, first_clear=False)
        def digit_crop(roi):
            return roi[0] <= 470 and roi[1] <= 302 and roi[2] >= 474 and roi[3] >= 313 and roi[2]-roi[0] < 32
        task.ui.read_region = Mock(side_effect=lambda s, roi, **kwargs:
            screen(('1', 471, 307)) if digit_crop(roi) else s)
        report = task.run(EVENT)
        self.assertEqual(report['stamina_spent'], 25, report)
        self.assertEqual(game.attempts['普通'], 0)
        self.assertEqual(game.tickets, 1)
        self.assertEqual(len(report['history']), 1)
        self.assertTrue(any(digit_crop(call.args[1]) for call in task.ui.read_region.call_args_list))

    def test_navigation_cancel_requires_detail_controls_without_overlay(self):
        game = Game()
        for page in ('normal', 'boss'):
            with self.subTest(page=page):
                game.page = page
                observed = game.capture()
                self.assertEqual(field.detail_cancel(observed).text, '取消')
                observed.items.extend(screen(('确认', 588, 373)).items)
                self.assertIsNone(field.detail_cancel(observed))

    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.addCleanup(patch.stopall)
        patch('pcrscript.tasks.task_abyss_subjugation.time.time', return_value=NOW.timestamp()).start()
        patch('pcrscript.tasks.task_abyss_subjugation.time.sleep').start()

    def task(self, game, **options):
        robot = Robot(Mock(get_screen_size=Mock(return_value=(960, 540))), show_progress=False)
        options.setdefault('auto_collect_house_stamina', False)
        options.setdefault('on_demand_cultivation', False)
        options.setdefault('discover_sources', False)
        options.setdefault('account_key', 'synthetic')
        robot.configure({'AbyssSubjugation': dict(output=str(self.root/'output'), state_dir=str(self.root/'state'),
                          **options)})
        task = AbyssSubjugation(robot)
        task.avatars_ready = True
        task.event = EVENT
        task.character_talents = {'合成角色'+str(i): 2 for i in range(5)}
        game.task = task
        task.ui.capture = game.capture
        task.ui.click = game.click
        task.ui.swipe = lambda *args: None
        task.ui.scrollbar = game.scroll_selector
        task.ui.number = lambda s, roi: s.number(roi)
        task.ui.read_region = lambda s, roi, **kwargs: s
        task.ui.save = lambda name, s=None: self.root/(name+'.png')
        task.source_parties = Mock(side_effect=lambda *args, **kwargs: [party()])
        task.formation.owned_candidates = Mock(return_value=[m.name for m in party().members])
        task.prepare_party = Mock(return_value={'slots': [[True]*3 for _ in range(5)], 'empty': 0, 'unknown': 0})
        task.formation.select = Mock(side_effect=lambda selected: (True, dict(order=[m.name for m in selected.members])))
        task.combat.run = game.combat
        patch('pcrscript.tasks.task_abyss_subjugation.guide_party',
              side_effect=lambda task, seed, reopen, **kwargs: (seed, [m.name for m in seed.members])).start()
        return task

    def referenced_task(self, game, damage=40000000, **options):
        options.setdefault('boss_max_attacks', dict.fromkeys(field.BOSS_DIFFICULTIES, 2))
        task = self.task(game, **options)
        def sources(kind, boss='', boss_number=None, **kwargs):
            if kind != 'boss':
                return []
            seed = party()
            seed.damage_reference = dict(damage=damage, scope=dict(kind='boss', boss=boss, difficulty='极难'),
                evidence=[dict(source='https://example.com/synthetic', method='part_title', text='合成参考伤害')])
            return [seed]
        task.source_parties = sources
        patch('pcrscript.tasks.task_abyss_subjugation.guide_party',
              side_effect=lambda task, seed, reopen, **kwargs: (seed, [m.name for m in seed.members])).start()
        return task

    def test_first_run_clears_one_team_and_sweeps_all_outposts_then_bosses(self):
        game = Game()
        game.tickets = 3
        task = self.task(game)
        report = task.run(EVENT)
        self.assertEqual(report['status'], 'complete', report['pending'])
        self.assertEqual(game.normal_commits, 6)  # one first-clear + one remaining sweep per difficulty
        self.assertEqual(game.attempts, dict.fromkeys(field.DIFFICULTIES, 0))
        self.assertEqual(report['stamina_spent'], 300)
        self.assertEqual(game.real_battles, 12)
        self.assertEqual([(h['difficulty'], h['index']) for h in report['history'] if h['kind'] == 'boss_battle'],
                         [(d, i) for d in field.BOSS_DIFFICULTIES for i in range(3)])
        self.assertEqual(game.tickets, 0)
        self.assertEqual(game.sweeps[-1], ('boss', 0, '极难', 3))
        self.assertEqual(set(report['outpost_parties']), set(field.DIFFICULTIES))
        self.assertEqual(task.source_parties.call_count, 15)
        self.assertNotIn('pending', task.state)

    def test_completed_outposts_use_one_batch_then_sweep_boss_tickets(self):
        for counts in (dict.fromkeys(field.DIFFICULTIES, 4), dict(普通=1, 困难=2, 高难=4)):
            with self.subTest(counts=counts):
                # Separate account keys keep each replay's consumption state independent.
                game = Game()
                game.batch_outposts = True
                game.attempts = dict(counts)
                game.outpost_clears = set(field.DIFFICULTIES)
                game.boss_clears = {(i, d) for i in range(3) for d in field.BOSS_DIFFICULTIES}
                task = self.task(game, account_key=str(counts))
                report = task.run(EVENT)
                self.assertEqual(report['status'], 'complete', report['pending'])
                self.assertEqual(game.normal_commits, 1)
                self.assertEqual(report['stamina_spent'], sum(counts.values())*25)
                self.assertEqual(game.attempts, dict.fromkeys(field.DIFFICULTIES, 0))
                self.assertEqual(game.sweeps[0], ('outpost_batch', counts))
                self.assertEqual(report['history'][0]['quantities'], counts)
                self.assertEqual(game.tickets, 0)
                self.assertFalse(any(page == 'normal' for page, *_ in game.clicks))

    def test_batch_falls_back_when_budget_stamina_or_first_clears_limit_selection(self):
        for reason in ('budget', 'stamina', 'first_clear'):
            with self.subTest(reason=reason):
                game = Game()
                game.batch_outposts = True
                game.outpost_clears = {'普通'} if reason == 'first_clear' else set(field.DIFFICULTIES)
                game.boss_clears = {(i, d) for i in range(3) for d in field.BOSS_DIFFICULTIES}
                if reason == 'stamina':
                    game.stamina = 100
                task = self.task(game, account_key=reason, first_clear=False,
                                 max_stamina=100 if reason == 'budget' else 400)
                report = task.run(EVENT)
                self.assertEqual(report['stamina_spent'], 100, report['pending'])
                self.assertEqual(game.attempts, dict(普通=0, 困难=4, 高难=4))
                self.assertEqual(game.normal_commits, 1)
                self.assertFalse(any(sweep[0] == 'outpost_batch' for sweep in game.sweeps))
                self.assertIn(('outpost_batch', '取消', 370, 480), game.clicks)

    def test_batch_confirmation_accepts_stylized_title_but_not_weak_buttons(self):
        game = Game()
        game.page = 'outpost_batch'
        game.batch_quantities = dict(game.attempts)
        observed = game.capture()
        observed.find('一键扫荡确认', (300, 15, 665, 75), exact=True).score = .93
        self.assertTrue(field.outpost_batch_confirmation(observed))
        observed.find(r'[1-3]处', (670, 365, 785, 405), exact=True).score = .915
        ui = self.task(game).ui
        self.assertIsNotNone(field.outpost_batch_preview(ui, observed))
        observed.items = [t for t in observed.items if not (215 <= t.center[0] <= 262 and 374 <= t.center[1] <= 405)]
        with patch.object(ui, '_ocr', return_value=Mock(txts=None, scores=None)):
            self.assertIsNotNone(field.outpost_batch_preview(ui, observed))
        observed.find('挑战', (520, 450, 665, 515), exact=True).score = .93
        self.assertFalse(field.outpost_batch_confirmation(observed))

    def test_unknown_batch_preview_never_commits(self):
        for unknown in ('total', 'identity', 'cost'):
            with self.subTest(unknown=unknown):
                game = Game()
                game.batch_outposts = True
                game.outpost_clears = set(field.DIFFICULTIES)
                game.boss_clears = {(i, d) for i in range(3) for d in field.BOSS_DIFFICULTIES}
                original = game.capture
                def capture(**kwargs):
                    observed = original(**kwargs)
                    if game.page == 'outpost_batch':
                        if unknown == 'total':
                            observed.find('12', (840, 365, 905, 405), exact=True).text = '11'
                        else:
                            observed.items = [t for t in observed.items if t.text !=
                                              ('深渊讨伐战' if unknown == 'identity' else '消耗体力')]
                    return observed
                game.capture = capture
                task = self.task(game, account_key=unknown)
                report = task.run(EVENT)
                self.assertIn('前哨批量次数或消费未知', ' '.join(report['pending']))
                self.assertEqual(game.normal_commits, 0)
                self.assertNotIn('pending', task.state)

    def test_batch_final_confirmation_rechecks_cost_before_persisting_consumption(self):
        game = Game()
        game.batch_outposts = True
        game.outpost_clears = set(field.DIFFICULTIES)
        game.boss_clears = {(i, d) for i in range(3) for d in field.BOSS_DIFFICULTIES}
        game.batch_confirmation_delta = 1
        task = self.task(game)
        report = task.run(EVENT)
        self.assertIn('扫荡最终体力消费不符', ' '.join(report['pending']))
        self.assertEqual(game.normal_commits, 0)
        self.assertEqual(game.stamina, 1000)
        self.assertNotIn('pending', task.state)

    def test_batch_navigation_does_not_click_through_the_final_confirmation(self):
        game = Game()
        game.page = 'outpost_batch'
        game.batch_quantities = dict(game.attempts)
        observed = game.capture()
        self.assertEqual(field.navigation_exit(observed).text, '取消')
        game.page = 'confirmation'
        observed.items.extend(game.capture().items)
        self.assertIsNone(field.navigation_exit(observed))

    def test_batch_lost_receipt_recovers_all_counters_without_replaying(self):
        game = Game()
        game.batch_outposts = game.lose_receipt = True
        game.outpost_clears = set(field.DIFFICULTIES)
        game.boss_clears = {(i, d) for i in range(3) for d in field.BOSS_DIFFICULTIES}
        first = self.task(game)
        self.assertEqual(first.run(EVENT)['status'], 'blocked')
        self.assertEqual(game.normal_commits, 1)
        self.assertIn('pending', first.state)
        second = self.task(game)
        report = second.run(EVENT)
        self.assertEqual(report['status'], 'complete', report['pending'])
        self.assertEqual(report['stamina_spent'], 300)
        self.assertEqual(game.normal_commits, 1)
        self.assertEqual(game.tickets, 0)
        self.assertNotIn('pending', second.state)

    def test_batch_counter_or_reward_mismatch_preserves_pending(self):
        for reason in ('attempts', 'tickets'):
            with self.subTest(reason=reason):
                game = Game()
                game.batch_outposts = True
                game.outpost_clears = set(field.DIFFICULTIES)
                game.boss_clears = {(i, d) for i in range(3) for d in field.BOSS_DIFFICULTIES}
                game.corrupt_counter = reason == 'attempts'
                game.batch_ticket_delta = 1 if reason == 'tickets' else 0
                first = self.task(game, account_key=reason)
                self.assertEqual(first.run(EVENT)['status'], 'blocked')
                self.assertIn('pending', first.state)
                second = self.task(game, account_key=reason)
                self.assertEqual(second.run(EVENT)['status'], 'blocked')
                self.assertEqual(game.normal_commits, 1)

    def test_batch_unsubmitted_confirmation_is_cancelled_then_replanned(self):
        game = Game()
        game.batch_outposts = True
        game.page, game.kind = 'outpost_batch', 'outpost_batch'
        game.batch_quantities = dict(game.attempts)
        game.outpost_clears = set(field.DIFFICULTIES)
        game.boss_clears = {(i, d) for i in range(3) for d in field.BOSS_DIFFICULTIES}
        task = self.task(game)
        task.state['pending'] = dict(kind='outpost_batch_sweep', quantity=12, quantities=dict(game.attempts),
            stamina_cost=300, attempts=dict(game.attempts), tickets_before=0, day=task.day())
        task.state_path = self.root/'state'/(sha256(b'synthetic|1').hexdigest()[:24]+'.json')
        task.save()
        report = task.run(EVENT)
        self.assertEqual(report['status'], 'complete', report['pending'])
        self.assertEqual(len(report['unspent_actions']), 1)
        self.assertEqual(game.normal_commits, 1)
        self.assertEqual(report['stamina_spent'], 300)

    def test_batch_pending_across_server_reset_never_replays(self):
        game = Game()
        game.batch_outposts = game.lose_receipt = True
        game.outpost_clears = set(field.DIFFICULTIES)
        first = self.task(game)
        self.assertEqual(first.run(EVENT)['status'], 'blocked')
        second = self.task(game)
        with patch('pcrscript.tasks.task_abyss_subjugation.time.time', return_value=(NOW+timedelta(days=1)).timestamp()):
            report = second.run(EVENT)
        self.assertEqual(report['status'], 'blocked', report['pending'])
        self.assertIn('跨05:00刷新', ' '.join(report['pending']))
        self.assertEqual(game.normal_commits, 1)
        self.assertIn('pending', second.state)

    def test_resume_cancels_equipment_settings_and_preview_without_committing(self):
        for page in ('special_auto', 'special'):
            with self.subTest(page=page):
                game = Game()
                game.page = page
                task = self.task(game, preview_only=True)
                report = task.run(EVENT)
                self.assertEqual(report['status'], 'preview', report['pending'])
                self.assertEqual(game.page, 'home')
                self.assertEqual(game.normal_commits+game.real_battles, 0)
                equipment_clicks = [c for c in game.clicks if c[0] in ('special_auto', 'special')]
                self.assertEqual([c[1] for c in equipment_clicks], ['取消']*(2 if page == 'special_auto' else 1))

    def test_second_run_targets_remaining_first_clears_before_sweeping(self):
        game = Game()
        game.outpost_clears = set(field.DIFFICULTIES)
        game.boss_clears = {(i, d) for i in range(2) for d in field.BOSS_DIFFICULTIES}
        task = self.task(game)
        report = task.run(EVENT)
        self.assertEqual(report['status'], 'complete', report['pending'])
        self.assertEqual(game.real_battles, 4)
        self.assertTrue(all(h['index'] == 2 for h in report['history'] if h['kind'] == 'boss_battle'))
        self.assertEqual(game.sweeps[-1], ('boss', 0, '极难', 8))
        for index in range(3):
            observed = task.source_targets[('boss', '普通', '合成首领'+str(index))]
            self.assertEqual(observed['scope']['difficulty'], '普通')
            self.assertEqual(observed['maximum_hp'], 80000000)
            self.assertTrue(observed['image'])

    def test_adventure_header_before_activity_entry_does_not_imply_unavailable(self):
        game = Game()
        game.entry_loading_frames = 3
        report = self.task(game, preview_only=True).run(EVENT)
        self.assertEqual(report['status'], 'preview', report['pending'])
        self.assertEqual(game.normal_commits+game.real_battles, 0)

        game.page = 'home'
        ready = game.capture()
        task = self.task(game)
        loading = screen(('冒险', 540, 526))
        entry = screen(('冒险', 100, 30), ('深渊讨伐战', 600, 300), ('冒险', 540, 526))
        task.ui.capture = Mock(side_effect=[loading, loading, entry, loading, loading, ready])
        task.ui.click = Mock()
        self.assertIs(task.enter(), ready)
        self.assertEqual(task.ui.click.call_count, 2)

    def test_cancel_waits_for_the_detail_to_close_without_repeating_the_tap(self):
        game = Game()
        game.page = 'boss'
        detail = game.capture()
        fading = game.capture()
        fading.find('取消').score = .8
        game.page = 'home'
        ready = game.capture()
        task = self.task(game)
        task.ui.capture = Mock(side_effect=[detail, fading, ready, ready])
        task.ui.click = Mock()
        self.assertIs(task.enter(), ready)
        task.ui.click.assert_called_once()
        self.assertEqual(task.ui.click.call_args.args[0].text, '取消')

    def test_reopened_selector_of_the_same_boss_is_reused_without_a_card_tap(self):
        game = Game()
        game.page, game.kind, game.index, game.selector_scroll = 'selector', 'boss', 1, 0
        task = self.task(game)
        task._selector_index = 1
        detail = task.boss_detail(1, '普通')
        self.assertTrue(field.boss_detail(detail))
        self.assertEqual([c[1] for c in game.clicks], ['普通'])

    def test_blurred_quantity_after_a_tap_is_reread_without_another_tap(self):
        game = Game()
        game.page, game.kind, game.tickets = 'boss', 'boss', 12
        task = self.task(game)
        clear = game.capture()
        blurred = game.capture()
        for item in blurred.items:
            if item.text.startswith('使用'):
                item.score = .876
        self.assertIsNone(field.quantity(blurred))
        task.ui.capture = Mock(side_effect=[blurred, clear])
        task.ui.click = Mock()
        task.ui.read_region = Mock(return_value=synthetic_screen())
        with patch('pcrscript.run_session.clock.sleep'):
            self.assertIs(task.adjust_quantity(blurred, field.quantity(clear), boss=True), clear)
        task.ui.click.assert_not_called()

    def test_quantity_label_is_reread_locally_only_with_confident_parts(self):
        s = synthetic_screen()
        ui = Mock(read_region=Mock(return_value=synthetic_screen(('使用', 735, 375), ('4张', 785, 375))))
        self.assertEqual(field.quantity_reread(ui, s), 4)
        weak = synthetic_screen(('使用', 735, 375), ('1张', 785, 375))
        weak.items[1].score = .844
        ui.read_region.return_value = weak
        self.assertIsNone(field.quantity_reread(ui, s))
        ui.read_region.return_value = synthetic_screen(('使用', 735, 375), ('月1张', 785, 375))
        self.assertIsNone(field.quantity_reread(ui, s))

    def test_detail_returned_to_after_a_battle_is_reused_only_for_the_recorded_boss(self):
        game = Game()
        game.page, game.kind, game.index, game.difficulty, game.tickets = 'boss', 'boss', 1, '普通', 3
        task = self.task(game)
        task._selector_index = 1
        name = field.boss_name(game.capture())
        self.assertIsNotNone(name)
        task.report['bosses']['1:普通'] = dict(name=name)
        self.assertTrue(field.boss_detail(task.boss_detail(1, '普通')))
        self.assertNotIn('首领', [c[1] for c in game.clicks])
        self.assertNotIn('取消', [c[1] for c in game.clicks])
        # A different recorded identity must leave through the activity home.
        task.report['bosses']['1:普通'] = dict(name='其他首领')
        task.boss_detail(1, '普通')
        self.assertIn('取消', [c[1] for c in game.clicks])

    def test_selector_lock_needs_a_dimmed_row_not_only_gold_artwork(self):
        game = Game()
        game.page = 'selector'
        frame = game.capture()
        normal = field.selector_difficulty(frame, '普通')
        hard = field.selector_difficulty(frame, '困难')
        y = normal.center[1]
        # Sunset artwork in the padlock corner of the open Normal row.
        frame.image[y-38:y+5, 260:300] = (40, 200, 250)
        self.assertFalse(field.selector_locked(frame, normal))
        self.assertTrue(field.selector_locked(frame, hard))

    def test_selector_reopened_after_first_clear_retries_its_ignored_close(self):
        game = Game()
        game.page = 'selector'
        selector = game.capture()
        game.page = 'home'
        ready = game.capture()
        task = self.task(game)
        task.ui.click = Mock()
        # The first tap lands during the opening animation and is ignored.
        task.ui.capture = Mock(side_effect=lambda: selector if task.ui.click.call_count < 2 else ready)
        clock = [0.0]
        with patch('pcrscript.tasks.task_abyss_subjugation.time') as fake:
            fake.monotonic.side_effect = lambda: clock[0]
            fake.sleep.side_effect = lambda seconds: clock.__setitem__(0, clock[0]+seconds+1)
            fake.time.return_value = NOW.timestamp()
            self.assertIs(task.enter(), ready)
        self.assertEqual([c.args[0].text for c in task.ui.click.call_args_list], ['关闭', '关闭'])

    def test_daily_entry_leaves_expedition_or_maze_before_subjugation(self):
        from dawn_labyrinth_fixtures import catalogue, guild, home
        expedition = screen(('探险',90,30),('菜单',852,53),
                            ('冒险目的地',95,451),('冒险',538,526))
        maze_home = home()
        maze_home.items.extend(screen(('冒险',538,526)).items)
        story_list = screen(('关卡一览',480,40),('活动关卡H-3',120,158),
                            ('1个关卡的使用券张数',600,415),('取消',585,480))
        story_quests = screen(('活动关卡·首领',155,30),('活动关卡',575,75),('首领战',790,75))
        story_home = screen(('活动剧情',800,400),('报酬交换',200,400),('冒险',538,526))
        for pages, expected in (([expedition], ['冒险']),
                                ([catalogue(),guild(),maze_home], ['取消',(30,30),'冒险']),
                                ([story_list,story_quests,story_home], ['取消',(32,30),'冒险'])):
            with self.subTest(start=pages[0].text()):
                game = Game()
                game.page = 'home'
                ready = game.capture()
                task = self.task(game)
                task.ui.capture = Mock(side_effect=[*pages,
                    screen(('冒险',100,30),('深渊讨伐战',600,300)), ready])
                task.ui.click = Mock()
                self.assertIs(task.enter(), ready)
                self.assertEqual([getattr(c.args[0],'text',c.args[0]) for c in task.ui.click.call_args_list],
                                 [*expected,'深渊讨伐战'])

    def test_blue_challenge_with_negative_preview_collects_existing_stamina_then_finishes(self):
        game = Game()
        game.stamina = 25
        game.boss_clears = {(i, d) for i in range(3) for d in field.BOSS_DIFFICULTIES}
        task = self.task(game, auto_collect_house_stamina=True)
        def collect(ui, before):
            previous = game.stamina
            game.stamina += 300
            game.page = 'home'
            return dict(before=previous, after=game.stamina, received=300)
        with patch('pcrscript.game_ui.guild_house.collect_produced_stamina', side_effect=collect) as house:
            report = task.run(EVENT)
        self.assertEqual(report['status'], 'complete', report['pending'])
        house.assert_called_once()
        self.assertEqual(report['house_stamina']['before'], 0)
        self.assertEqual(report['stamina_spent'], 300)
        self.assertEqual(game.stamina, 25)
        self.assertEqual(game.real_battles, 0)
        self.assertNotIn('normal_party', task.state)

    def test_partly_affordable_outposts_collect_the_house_before_stopping(self):
        for batch in (False, True):
            with self.subTest(batch=batch):
                game = Game()
                game.batch_outposts = batch
                game.stamina = 100
                game.outpost_clears = set(field.DIFFICULTIES)
                game.boss_clears = {(i, d) for i in range(3) for d in field.BOSS_DIFFICULTIES}
                task = self.task(game, account_key='house'+str(batch), first_clear=False, auto_collect_house_stamina=True)
                def collect(ui, before):
                    previous = game.stamina
                    game.stamina += 400
                    game.page = 'home'
                    return dict(before=previous, after=game.stamina)
                with patch('pcrscript.game_ui.guild_house.collect_produced_stamina', side_effect=collect) as house:
                    report = task.run(EVENT)
                house.assert_called_once()
                self.assertEqual(report['stamina_spent'], 300, report['pending'])
                self.assertEqual(game.attempts, dict(普通=0, 困难=0, 高难=0))

    def test_empty_or_unread_house_still_spends_the_affordable_stamina(self):
        for outcome in (dict(before=100, after=100, empty=True), EventUIError('公会之家领取回执没有可确认的体力')):
            with self.subTest(outcome=outcome):
                game = Game()
                game.stamina = 100
                game.outpost_clears = set(field.DIFFICULTIES)
                game.boss_clears = {(i, d) for i in range(3) for d in field.BOSS_DIFFICULTIES}
                task = self.task(game, account_key='empty'+type(outcome).__name__, first_clear=False, auto_collect_house_stamina=True)
                def collect(ui, before):
                    game.page = 'home'
                    if isinstance(outcome, Exception):
                        raise outcome
                    return outcome
                with patch('pcrscript.game_ui.guild_house.collect_produced_stamina', side_effect=collect) as house, \
                     patch.object(task, 'normal_detail', wraps=task.normal_detail) as detail:
                    report = task.run(EVENT)
                house.assert_called_once()
                self.assertEqual(report['stamina_spent'], 100, report['pending'])
                # The visit left the detail page, so the sweep must come from a fresh read.
                self.assertGreaterEqual(detail.call_count, 2)

    def test_blue_challenge_without_enough_stamina_never_starts_battle(self):
        game = Game()
        game.stamina = 20
        report = self.task(game).run(EVENT)
        self.assertEqual(report['status'], 'partial')
        self.assertEqual(game.normal_commits+game.real_battles, 0)
        self.assertEqual(game.stamina, 20)
        self.assertIn('现有体力不足', ' '.join(report['pending']))

    def test_ticket_preview_requires_merged_preview_box_and_unambiguous_arithmetic(self):
        game = Game()
        game.page = 'boss'
        game.tickets = 10
        s = game.capture()
        ui = Mock(number=lambda s, roi: s.number(roi))
        self.assertEqual(field.tickets(ui, s), 10)
        s.items = [i for i in s.items if i.text != '10']
        s.items.append(TextBox('54', .999, [[843, 416], [920, 416], [920, 436], [843, 436]]))
        self.assertEqual(field.tickets(ui, s), 5)
        self.assertEqual(field.preview_balance('100', 1), None)
        self.assertEqual(field.preview_balance('10→9', 1), 10)

    def test_damage_record_before_first_kill_does_not_imply_clear(self):
        game = Game()
        game.page, game.tickets = 'boss', 7
        game.damage_records[(0, '普通')] = 33000000
        game.health[(0, '普通')] = 47000000
        task = self.task(game)
        self.assertFalse(field.cleared_boss(task.ui, game.capture()))
        task.event = EVENT
        self.assertFalse(task.boss_cleared(game.capture(), 0, '普通'))
        self.assertNotIn('boss_clears', task.state)

    def test_partial_health_is_uncleared_only_under_an_unclaimed_first_clear_badge(self):
        game = Game()
        game.page, game.tickets = 'boss', 1
        game.damage_records[(0, '普通')] = 33000000
        game.health[(0, '普通')] = 47000000
        detail = game.capture()
        detail.items = [i for i in detail.items if i.text != '1']
        cv.rectangle(detail.image, (680, 350), (842, 403), (190, 123, 65), -1)
        ui = Mock(number=lambda s, roi: None if roi == (816, 414, 880, 439) else s.number(roi),
                  number_crop=Mock(return_value=None), read_region=lambda s, roi, classify=True: s)
        self.assertIsNone(field.tickets(ui, detail))
        # Without the first-clear badge the partial HP may be a cleared
        # tier's sweep, so the field stays unknown.
        self.assertIsNone(field.cleared_boss(ui, detail))
        badge = TextBox('初次通关', 1, [[160, 410], [220, 410], [220, 428], [160, 428]])
        detail.items.append(badge)
        self.assertFalse(field.cleared_boss(ui, detail))
        detail.items[-1] = TextBox('已完成', 1, [[160, 442], [220, 442], [220, 460], [160, 460]])
        self.assertIsNone(field.cleared_boss(ui, detail))

    def test_lone_ticket_digit_is_reread_from_a_crop_fitted_to_its_pixels(self):
        image = np.full((540, 960, 3), 255, np.uint8)
        image[421:432, 867:870] = 60
        ui = Mock(number=Mock(return_value=None), number_crop=Mock(return_value=1))
        s = EventScreen(image, [])
        self.assertEqual(field.tight_number(ui, s, (816, 414, 880, 439)), 1)
        ui.number_crop.assert_called_once_with(s, (859, 414, 878, 439))
        self.assertIsNone(field.tight_number(ui, EventScreen(np.full((540, 960, 3), 255, np.uint8), []),
                                             (816, 414, 880, 439)))

    def test_dark_blue_disabled_boss_sweep_cannot_authorize_a_clear(self):
        game = Game()
        game.page, game.tickets = 'boss', 7
        game.damage_records[(0, '普通')] = 33000000
        game.health[(0, '普通')] = 47000000
        task = self.task(game)
        detail = game.capture()
        cv.rectangle(detail.image, (680, 350), (842, 403), (190, 123, 65), -1)
        self.assertTrue(detail.blue_button(field.sweep_button(detail)))
        self.assertFalse(field.sweep_enabled(detail))
        self.assertFalse(field.cleared_boss(task.ui, detail))
        cv.rectangle(detail.image, (680, 350), (842, 403), (230, 155, 25), -1)
        self.assertTrue(field.sweep_enabled(detail))

    def test_legacy_clear_hint_is_rebuilt_from_live_progress_before_using_a_ticket(self):
        game = Game()
        game.attempts = dict.fromkeys(field.DIFFICULTIES, 0)
        game.outpost_clears = set(field.DIFFICULTIES)
        game.boss_clears = {(0, '普通'), (0, '困难')} | {(i, d) for i in (1, 2) for d in field.DIFFICULTIES}
        game.health[(0, '高难')] = 47000000
        game.damage_records[(0, '高难')] = 33000000
        game.tickets = 1
        task = self.task(game)
        key = sha256(('synthetic|'+str(EVENT.extras['abyss_id'])).encode()).hexdigest()[:24]
        state_path = Path(task.options['state_dir'])/(key+'.json')
        state_path.parent.mkdir(parents=True, exist_ok=True)
        state_path.write_text(json.dumps(dict(boss_clears={'0:高难':dict(name='合成首领0',maximum=80000000)})), encoding='utf-8')
        report = task.run(EVENT)
        self.assertEqual(report['status'], 'complete', report['pending'])
        self.assertEqual(game.real_battles, 1)
        self.assertTrue(report['bosses']['0:高难']['cleared'])
        self.assertEqual(task.state['clear_proof_version'], 1)

    def test_new_boss_tier_waits_for_the_previous_detail_to_finish_loading(self):
        game = Game()
        game.boss_clears = {(0, '普通')}
        task = self.task(game)
        task.event = EVENT
        capture = game.capture
        stale = [2]
        def loading(**kwargs):
            value = capture(**kwargs)
            if game.page == 'boss' and game.difficulty == '困难' and stale[0]:
                stale[0] -= 1
                for item in value.items:
                    if item.text == '困难':
                        item.text = '普通'
            return value
        task.ui.capture = loading
        detail = task.boss_detail(0, '困难')
        self.assertEqual(field.difficulty(detail), '困难')
        self.assertEqual(stale[0], 0)
        self.assertEqual(game.real_battles, 0)

    def test_high_clear_reorders_selector_and_requires_scroll_to_its_original_row(self):
        for missed_label in (False, True):
            with self.subTest(missed_label=missed_label):
                game = Game()
                game.boss_clears = {(0, d) for d in field.DIFFICULTIES}
                game.page = 'selector'
                task = self.task(game)
                initial = game.capture()
                self.assertTrue(field.boss_selector(initial))
                self.assertEqual(field.selector_difficulty(initial, '极难').center[1], 109)
                self.assertIsNone(field.selector_difficulty(initial, '高难'))
                if missed_label:
                    def observed(**kwargs):
                        s = game.capture(**kwargs)
                        if game.page == 'selector':
                            s.items = [row for row in s.items if row.text != '高难']
                        return s
                    task.ui.capture = observed
                    task.ui.read_region = lambda s, roi, **kwargs: game.capture() if game.page == 'selector' else s
                detail = task.boss_detail(0, '高难')
                self.assertEqual(field.difficulty(detail), '高难')
                self.assertEqual(game.selector_scroll, 1)
                extreme = task.boss_detail(0, '极难')
                self.assertEqual(field.difficulty(extreme), '极难')
                self.assertEqual(game.selector_scroll, 0)
                self.assertEqual(game.real_battles, 0)

    def test_unreleased_extreme_needs_a_complete_unscrolled_three_tier_list(self):
        for condition in ('locked', 'missing_row', 'live_clear', 'saved_clear', 'scrollbar'):
            with self.subTest(condition=condition):
                game = Game()
                task = self.task(game)
                capture = game.capture
                def observed(**kwargs):
                    s = capture(**kwargs)
                    if game.page == 'selector':
                        if condition == 'missing_row':
                            s.items = [item for item in s.items if item.text != '普通']
                        if condition == 'live_clear':
                            s.items.extend(screen(('通关', 306, 277)).items)
                    return s
                task.ui.capture = observed
                task.ui.scrollbar = Mock(return_value=False)
                if condition == 'saved_clear':
                    task.state['boss_clears'] = {'0:高难': dict(name='合成首领0',maximum=80000000)}
                if condition == 'scrollbar':
                    task.ui.scrollbar_bounds = Mock(return_value=(100, 200))
                if condition == 'locked':
                    self.assertIsNone(task.boss_detail(0, '极难'))
                    task.ui.scrollbar.assert_not_called()
                else:
                    with self.assertRaisesRegex(EventUIError, '目标首领难度未完整显示'):
                        task.boss_detail(0, '极难')
                self.assertEqual(game.real_battles, 0)
        self.assertEqual(game.real_battles, 0)

    def test_scarce_tickets_finish_other_normal_bosses_before_newly_unlocked_extreme(self):
        game = Game()
        game.outpost_clears = set(field.DIFFICULTIES)
        game.attempts = dict.fromkeys(field.DIFFICULTIES, 0)
        game.boss_clears = {(0, d) for d in field.DIFFICULTIES}
        game.tickets = 2
        report = self.task(game).run(EVENT)
        self.assertEqual(report['status'], 'complete', report['pending'])
        self.assertFalse(report['all_bosses_cleared'])
        self.assertEqual([(h['index'], h['difficulty']) for h in report['history']], [(1, '普通'), (2, '普通')])
        self.assertNotIn((0, '极难'), game.boss_clears)

    def test_exhausted_guide_for_one_boss_does_not_skip_other_uncleared_bosses(self):
        game = Game()
        game.outpost_clears = set(field.DIFFICULTIES)
        game.attempts = dict.fromkeys(field.DIFFICULTIES, 0)
        game.tickets = 2
        task = self.task(game)
        task.source_parties = Mock(side_effect=lambda kind, boss='', *args, **kwargs:
                                   [] if boss == '合成首领0' else [party()])
        report = task.run(EVENT)
        self.assertEqual([(h['index'], h['difficulty']) for h in report['history']], [(1, '普通'), (2, '普通')])
        self.assertTrue(any('首领1 普通' in reason for reason in report['pending']))
        self.assertFalse(report['all_bosses_cleared'])
        self.assertEqual(game.tickets, 0)

    def test_independent_boss_progress_never_continues_uncertain_consumption_or_ui(self):
        for error, pending in ((BossPartyUnavailable('合成无队伍'), True), (EventUIError('合成未知页面'), False)):
            with self.subTest(error=type(error).__name__):
                task = self.task(Game())
                if pending:
                    task.state['pending'] = dict(kind='boss_battle')
                task.clear_boss = Mock(side_effect=error)
                with self.assertRaises(EventUIError):
                    task.bosses()
                self.assertEqual(task.clear_boss.call_count, 1)

    def test_uncleared_high_tier_continues_other_high_bosses_but_defers_extreme(self):
        game = Game()
        game.outpost_clears = set(field.DIFFICULTIES)
        game.attempts = dict.fromkeys(field.DIFFICULTIES, 0)
        game.boss_clears = {(i, d) for i in range(3) for d in ('普通', '困难')} | {(0, '高难')}
        game.tickets = 10
        task = self.task(game)
        task.source_parties = Mock(side_effect=lambda kind, boss='', *args, **kwargs:
                                   [] if boss == '合成首领1' else [party()])
        report = task.run(EVENT)
        self.assertEqual([(h['index'], h['difficulty']) for h in report['history']], [(2, '高难')])
        self.assertTrue(any('高难尚未全部首通' in reason for reason in report['pending']))
        self.assertFalse(report['all_bosses_cleared'])
        self.assertFalse(any(d == '极难' for _, d in game.boss_clears))
        self.assertEqual(game.tickets, 9)

    def test_boss_entry_can_return_the_requested_detail_directly(self):
        game = Game()
        game.difficulty = '困难'
        task = self.task(game)
        click = game.click
        def direct(target, **kwargs):
            click(target, **kwargs)
            if game.page == 'selector':
                game.page = 'boss'
        task.ui.click = direct
        detail = task.boss_detail(0, '困难')
        self.assertEqual(field.difficulty(detail), '困难')
        self.assertEqual(field.boss_name(detail), '合成首领0')
        self.assertEqual(game.real_battles, 0)

    def test_small_tier_label_uses_cropped_evidence_without_guessing(self):
        detail = screen(('BOSS详情', 110, 52), ('模拟战', 748, 109), ('实战', 866, 109))
        ui = Mock()
        ui.read_region.return_value = screen(('困难', 219, 51))
        self.assertIsNone(field.difficulty(detail))
        self.assertEqual(field.difficulty(detail, ui), '困难')
        ui.read_region.return_value.items[0].score = .8
        self.assertIsNone(field.difficulty(detail, ui))
        ui.read_region.return_value = screen(('普通', 219, 51), ('困难', 230, 51))
        self.assertIsNone(field.difficulty(detail, ui))

    def test_final_ticket_partial_high_boss_progress_completes_daily_resource_use(self):
        game = Game()
        game.outpost_clears = set(field.DIFFICULTIES)
        game.attempts = dict.fromkeys(field.DIFFICULTIES, 0)
        game.boss_clears = {(0, '普通'), (0, '困难')}
        game.tickets = 1
        game.simulation_wins = False
        game.simulation_damage = game.real_damage = 40000000
        report = self.referenced_task(game).run(EVENT)
        self.assertEqual(report['status'], 'complete', report['pending'])
        self.assertFalse(report['all_bosses_cleared'])
        self.assertEqual(game.tickets, 0)
        self.assertEqual(game.real_battles, 1)
        self.assertNotIn((0, '高难'), game.boss_clears)
        self.assertFalse(game.task.state.get('pending'))

    def test_subsequent_day_uses_only_sweeps_and_needs_no_avatar_audit(self):
        # The first pass writes complete clear proofs. The following daily
        # keeps first_clear enabled but only needs the three live Extreme rows.
        for first_clear in (False, True):
            with self.subTest(first_clear=first_clear):
                game = Game()
                game.outpost_clears = set(field.DIFFICULTIES)
                game.boss_clears = {(i, d) for i in range(3) for d in field.BOSS_DIFFICULTIES}
                task = self.task(game, first_clear=first_clear)
                report = task.run(EVENT)
                self.assertEqual(report['status'], 'complete', report['pending'])
                self.assertEqual(game.real_battles, 0)
                self.assertEqual(game.sweeps[-1], ('boss', 0, '极难', 12))
                task.source_parties.assert_not_called()
                task.formation.select.assert_not_called()
                self.assertEqual([text for page,text,*_ in game.clicks if page == 'home' and text in field.DIFFICULTIES],
                                 list(field.DIFFICULTIES))
                self.assertEqual([text for page,text,*_ in game.clicks if page == 'normal'], ['使用4张']*3)
                if first_clear:
                    self.assertTrue(all(text in ('关闭', '极难') for page,text,*_ in game.clicks if page == 'selector'))
        empty = Game()
        empty.attempts = dict.fromkeys(field.DIFFICULTIES, 0)
        empty.boss_clears = {(i, d) for i in range(3) for d in field.BOSS_DIFFICULTIES}
        report = self.task(empty).run(EVENT)
        self.assertTrue(report['all_bosses_cleared'])
        self.assertEqual(empty.sweeps, [])
        # A live conflict must still prevent spending with the cached shortcut.
        game = Game()
        game.tickets = 7
        game.outpost_clears = set(field.DIFFICULTIES)
        game.attempts = dict.fromkeys(field.DIFFICULTIES, 0)
        game.boss_clears = {(i, d) for i in range(3) for d in field.BOSS_DIFFICULTIES} - {(1, '极难')}
        report = self.task(game).run(EVENT)
        self.assertEqual(report['status'], 'blocked')
        self.assertTrue(any('首通记录与当前页面冲突' in reason for reason in report['pending']))
        self.assertEqual(game.sweeps, [])
        self.assertEqual(game.real_battles, 0)
        self.assertEqual(game.tickets, 7)

    def test_cleared_outpost_sweep_still_obeys_stamina_and_budget_caps(self):
        for stamina, budget in ((1000,50),(60,400)):
            with self.subTest(stamina=stamina,budget=budget):
                game = Game()
                game.stamina = stamina
                game.outpost_clears = set(field.DIFFICULTIES)
                report = self.task(game,first_clear=False,max_stamina=budget).run(EVENT)
                self.assertEqual((report['stamina_spent'],game.stamina,game.tickets),(50,stamina-50,2))
                self.assertEqual(game.attempts['普通'],2)
                self.assertEqual(game.sweeps,[('outpost',0,'普通',2)])
                self.assertEqual(game.real_battles,0)

    def test_failed_simulation_does_not_spend_boss_tickets(self):
        game = Game()
        game.outpost_clears = set(field.DIFFICULTIES)
        game.simulation_wins = False
        report = self.task(game).run(EVENT)
        self.assertEqual(report['status'], 'partial')
        self.assertEqual(game.tickets, 12)
        self.assertEqual(game.real_battles, 0)

    def test_rotated_win_banner_is_rechecked_before_real_first_clear(self):
        game = Game()
        game.outpost_clears = set(field.DIFFICULTIES)
        game.attempts = dict.fromkeys(field.DIFFICULTIES, 0)
        game.tickets = 1
        task = self.task(game)
        read_result = task.combat_result_button
        def misread(screen):
            for item in screen.items:
                if item.text == 'WIN':
                    item.text = 'NIM'
            screen.items.extend(synthetic_screen(('伤害报告', 870, 35)).items)
            return read_result(screen)
        task.combat_result_button = misread
        task.ui.read_region = lambda s, roi, **kw: (
            screen(('WIN!', 480, 150)) if roi == (275, 70, 685, 250) else s)
        report = task.run(EVENT)
        self.assertEqual(report['status'], 'complete', report['pending'])
        self.assertEqual(game.real_battles, 1)
        self.assertEqual(game.tickets, 0)
        self.assertIn((0, '普通'), game.boss_clears)
        self.assertTrue(report['simulations'][0]['readiness']['accepted'])

    def test_win_requires_confident_banner_on_a_battle_result(self):
        for label, confidence, x, expected in (
                ('WIN!', .99, 480, True), ('WIN!', .94, 480, True), ('WIN!', .85, 480, False),
                ('胜利', .94, 480, False), ('TIMEUP', .99, 480, False), ('NIM', .99, 480, False),
                ('WIN!', .99, 800, False)):
            with self.subTest(label=label, confidence=confidence, x=x):
                local = screen((label, x, 150))
                local.items[0].score = confidence
                ui = Mock(read_region=Mock(return_value=local))
                result = screen(('伤害报告', 870, 35), ('下一步', 840, 470))
                self.assertEqual(field.result_win(ui, result), expected)
                ui.read_region.assert_called_once_with(result, (275, 70, 685, 250), classify=False)
                for other in (screen(('WIN!', 480, 150)),
                              screen(('扫荡结果', 480, 50), ('WIN!', 480, 150), ('关闭', 840, 470))):
                    self.assertFalse(field.result_win(ui, other))

    def test_damage_reaching_remaining_hp_is_a_kill_when_the_banner_is_missed(self):
        task = self.task(Game())
        reference = dict(index=1, difficulty='普通', boss='合成首领', health=(80000000, 80000000))
        settled = BattleResult('settled', '战斗结算')
        for damage, health, accepted in ((80000000, (80000000, 80000000), True),
                                         (79999999, (80000000, 80000000), False),
                                         (90000000, (80000000, 80000000), False),
                                         (None, (80000000, 80000000), False),
                                         (30000000, (30000000, 80000000), True)):
            with self.subTest(damage=damage, health=health):
                task.last_result = dict(win=False, damage=damage, samples=[], retry=dict(action='change_damage'))
                verdict = task.boss_trial_readiness(party(), dict(reference, health=health), settled)
                self.assertEqual(verdict['accepted'], accepted)

    def test_positive_damage_without_a_source_reference_preserves_the_ticket(self):
        game = Game()
        game.outpost_clears = set(field.DIFFICULTIES)
        game.attempts = dict.fromkeys(field.DIFFICULTIES, 0)
        game.tickets = 1
        game.boss_clears = {(i, d) for i in (1, 2) for d in field.BOSS_DIFFICULTIES}
        game.simulation_wins = False
        game.simulation_damage = 40000000
        task = self.task(game)
        report = task.run(EVENT)
        self.assertEqual(report['status'], 'blocked')
        self.assertEqual(game.tickets, 1)
        self.assertEqual(game.real_battles, 0)
        self.assertEqual(task.simulation_count, 1)  # Duplicate guide trials are not replayed.
        self.assertFalse(report['simulations'][0]['readiness']['accepted'])
        self.assertTrue(all(d == 4 for d in game.allowed_deaths))

    def test_surviving_trial_uses_tier_budget_without_inventing_source_damage(self):
        for difficulty, damage, cuts in (('普通', 70000000, 0), ('困难', 70000000, 0),
                                         ('高难', 40000000, 2), ('极难', 14000000, 6),
                                         ('极难', 12000000, 0)):
            with self.subTest(difficulty=difficulty, damage=damage):
                game = Game()
                game.attempts = dict.fromkeys(field.DIFFICULTIES, 0)
                game.outpost_clears = set(field.DIFFICULTIES)
                game.boss_clears = {(i, d) for i in (1, 2) for d in field.BOSS_DIFFICULTIES}
                game.boss_clears.update((0, d) for d in field.BOSS_DIFFICULTIES[:field.BOSS_DIFFICULTIES.index(difficulty)])
                game.tickets = max(cuts, 1)
                game.simulation_wins = False
                game.simulation_damage = game.real_damage = damage
                task = self.task(game)
                task.options['state_dir'] = str(self.root/f'{difficulty}-{damage}')
                report = task.run(EVENT)
                self.assertEqual(game.real_battles, cuts, report['pending'])
                self.assertEqual(game.tickets, 0 if cuts else 1)
                trial = report['simulations'][0]['readiness']
                self.assertEqual(trial['accepted'], bool(cuts))
                self.assertEqual(trial['source_reference'], {})
                if cuts:
                    self.assertEqual(trial['estimated_attacks'], cuts)
                    self.assertIn((0, difficulty), game.boss_clears)
                    self.assertEqual(task.state['boss_attacks']['0:'+difficulty]['spent'], cuts)

    def test_last_remaining_attack_uses_partial_hp_after_restart(self):
        game = Game()
        game.attempts = dict.fromkeys(field.DIFFICULTIES, 0)
        game.outpost_clears = set(field.DIFFICULTIES)
        game.boss_clears = {(i, d) for i in (1, 2) for d in field.BOSS_DIFFICULTIES}
        game.boss_clears.update({(0, '普通'), (0, '困难')})
        game.simulation_wins = False
        game.simulation_damage = game.real_damage = 40000000
        estimates = []
        for _ in range(2):
            game.tickets = 1
            task = self.task(game)
            report = task.run(EVENT)
            self.assertEqual(game.tickets, 0, report['pending'])
            estimates.append(report['simulations'][0]['readiness']['estimated_attacks'])
        self.assertEqual(estimates, [2, 1])
        self.assertEqual(game.real_battles, 2)
        self.assertIn((0, '高难'), game.boss_clears)
        self.assertEqual(task.state['boss_attacks']['0:高难']['spent'], 2)

    def test_attack_cap_is_not_reset_by_restarting_or_changing_candidates(self):
        game = Game()
        game.attempts = dict.fromkeys(field.DIFFICULTIES, 0)
        game.outpost_clears = set(field.DIFFICULTIES)
        game.boss_clears = {(i, d) for i in (1, 2) for d in field.BOSS_DIFFICULTIES}
        game.boss_clears.update({(0, '普通'), (0, '困难')})
        game.tickets, game.real_damage = 3, 40000000
        for _ in range(2):
            task = self.task(game, boss_max_attacks={'高难': 1})
            report = task.run(EVENT)
            self.assertEqual(game.real_battles, 1)
            self.assertEqual(game.tickets, 2)
            self.assertIn('达到1刀上限', str(report['pending']))
        self.assertEqual(task.simulation_count, 0)
        self.assertEqual(game.health[(0, '高难')], 40000000)

    def test_pending_boss_attack_is_counted_once_before_new_budget_checks(self):
        for receipt_failure in (False, True):
            with self.subTest(receipt_failure=receipt_failure):
                game = Game()
                game.attempts = dict.fromkeys(field.DIFFICULTIES, 0)
                game.boss_clears = {(0, '普通'), (0, '困难')}
                game.health[(0, '高难')] = 40000000
                game.tickets = 2
                task = self.task(game, preview_only=True)
                folder = self.root/str(receipt_failure)
                task.options['state_dir'] = str(folder)
                task.state['pending'] = dict(kind='boss_battle', index=0, difficulty='高难', quantity=1,
                    tickets_before=3, boss='合成首领0', health=[80000000, 80000000], day=task.day())
                task.state_path = folder/(sha256(b'synthetic|1').hexdigest()[:24]+'.json')
                task.save()
                if receipt_failure:
                    save = task.ui.save
                    def fail_receipt(name, s=None):
                        if name.startswith('after_'):
                            raise OSError('synthetic receipt failure')
                        return save(name, s)
                    task.ui.save = fail_receipt
                    with self.assertRaisesRegex(OSError, 'synthetic receipt failure'):
                        task.run(EVENT)
                    self.assertEqual(task.state['boss_attacks']['0:高难']['spent'], 1)
                    self.assertEqual(task.state['pending']['attack_budget']['spent'], 0)
                else:
                    self.assertEqual(task.run(EVENT)['tickets_spent'], 1)
                next_task = self.task(game, preview_only=True)
                next_task.options['state_dir'] = str(folder)
                self.assertEqual(next_task.run(EVENT)['tickets_spent'], int(receipt_failure))
                self.assertEqual(next_task.state['boss_attacks']['0:高难']['spent'], 1)
                self.assertNotIn('pending', next_task.state)
                self.assertEqual(game.real_battles, 0)

    def test_changed_special_equipment_after_simulation_blocks_real_ticket(self):
        from pcrscript.game_ui.special_equipment import loadout_items
        game = Game()
        game.outpost_clears = set(field.DIFFICULTIES)
        game.attempts = dict.fromkeys(field.DIFFICULTIES, 0)
        game.tickets = 1
        task = self.task(game)
        task.prepare_party = lambda *args, **kw: AbyssSubjugation.prepare_party(task, *args, **kw)
        team = party()
        task.formation.inspect_current = Mock(return_value=[CharacterStatus(m.name, identity_verified=True) for m in team.members])
        before = dict(order=[m.name for m in team.members], slots=[[True]*3 for _ in range(5)],
                      empty=0, unknown=0, items=loadout_items(np.full((540, 960, 3), 80, np.uint8)))
        after = dict(before, items=loadout_items(np.full((540, 960, 3), 180, np.uint8)))
        with patch('pcrscript.tasks.party_preparation.auto_equip_special', return_value=before) as equip, \
             patch('pcrscript.tasks.party_preparation.inspect_special_equipment', return_value=after):
            report = task.run(EVENT)
        self.assertEqual(report['status'], 'blocked')
        self.assertIn('必须重新模拟', str(report['pending']))
        self.assertEqual(game.real_battles, 0)
        self.assertEqual(game.tickets, 1)
        self.assertEqual(equip.call_count, 1)

    def test_later_source_is_tried_before_weakening_an_earlier_roster(self):
        task = self.task(Game())
        first, second = party(), party()
        first.name, second.name = 'first', 'second'
        second.members[0].instant = False
        task.source_parties = Mock(side_effect=[[first], [second]])
        calls = []
        def audit(runner, seed, reopen, *, allow_substitutions,outpost=False):
            self.assertTrue(outpost)
            calls.append((seed.name, allow_substitutions))
            if seed.name == 'first':
                raise EventUIError('合成攻略缺员')
            return seed, [m.name for m in seed.members]
        with patch('pcrscript.tasks.task_abyss_subjugation.guide_party', side_effect=audit):
            result, _, declared = task.choose_normal_party('普通', Mock(), set())
        self.assertIs(result, second)
        self.assertIs(declared, second.members)
        self.assertEqual(calls, [('first', False), ('second', False)])
        self.assertEqual(task.source_parties.call_count, 2)

    def test_casualties_do_not_decide_a_trial_its_settled_damage_does(self):
        for damage, spends in ((70000000, True), (10000000, False)):
            with self.subTest(damage=damage):
                game = Game()
                game.outpost_clears = set(field.DIFFICULTIES)
                game.attempts = dict.fromkeys(field.DIFFICULTIES, 0)
                game.tickets = 1
                game.boss_clears = {(i, d) for i in (1, 2) for d in field.BOSS_DIFFICULTIES}
                game.simulation_wins = False
                game.simulation_damage = damage
                game.simulation_deaths = 5
                report = self.referenced_task(game, account_key='casualty'+str(damage)).run(EVENT)
                self.assertEqual(game.real_battles > 0, spends, report['pending'])
                self.assertEqual(any(r['readiness']['accepted'] for r in report['simulations']), spends)
                self.assertTrue(all(deaths == 4 for deaths in game.allowed_deaths))

    def test_damage_shortfall_preserves_resources_but_early_settlement_alone_does_not(self):
        for damage, end, spends in ((18000000, 1, False), (40000000, 40, True)):
            with self.subTest(damage=damage, end=end):
                game = Game()
                game.outpost_clears = set(field.DIFFICULTIES)
                game.attempts = dict.fromkeys(field.DIFFICULTIES, 0)
                game.tickets = 1
                game.simulation_wins = False
                game.simulation_damage, game.simulation_end = damage, end
                self.referenced_task(game, account_key='early'+str(damage)).run(EVENT)
                self.assertEqual(game.real_battles > 0, spends)

    def test_reference_above_lower_boss_hp_requires_simulated_kill(self):
        game = Game()
        game.outpost_clears = set(field.DIFFICULTIES)
        game.attempts = dict.fromkeys(field.DIFFICULTIES, 0)
        game.tickets = 1
        game.simulation_wins = False
        game.simulation_damage = 70000000
        report = self.referenced_task(game, damage=370000000, boss_max_attacks={'普通': 1}).run(EVENT)
        self.assertEqual(report['status'], 'blocked')
        self.assertEqual(report['simulations'][0]['readiness']['expected_damage'], 80000000)
        self.assertEqual(game.tickets, 1)

    def test_actual_shortfall_does_not_repeat_the_same_party_with_more_tickets(self):
        game = Game()
        game.outpost_clears = set(field.DIFFICULTIES)
        game.attempts = dict.fromkeys(field.DIFFICULTIES, 0)
        game.tickets = 3
        game.boss_clears = {(i, d) for i in (1, 2) for d in field.BOSS_DIFFICULTIES}
        game.simulation_wins = False
        game.simulation_damage = 40000000
        game.real_damage = 10000000
        report = self.referenced_task(game).run(EVENT)
        self.assertEqual(report['status'], 'partial')
        self.assertEqual(game.real_battles, 1)
        self.assertEqual(game.tickets, 2)
        self.assertEqual(len(report['real_rejections']), 1)
        self.assertFalse(game.task.state.get('pending'))

    def test_partial_damage_uses_all_tickets_and_continues_remaining_bosses_next_day(self):
        game = Game()
        game.outpost_clears = set(field.DIFFICULTIES)
        game.simulation_wins = False
        game.simulation_damage = game.real_damage = 40000000
        first = self.referenced_task(game).run(EVENT)
        self.assertEqual(first['status'], 'complete', first['pending'])
        self.assertFalse(first['all_bosses_cleared'])
        self.assertEqual(game.real_battles, 12)
        self.assertEqual(len(game.boss_clears), 6)
        game.attempts = dict.fromkeys(field.DIFFICULTIES, 4)
        with patch('pcrscript.tasks.task_abyss_subjugation.time.time', return_value=(NOW+timedelta(days=1)).timestamp()):
            second = self.referenced_task(game).run(EVENT)
        self.assertEqual(second['status'], 'complete', second['pending'])
        self.assertTrue(second['all_bosses_cleared'])
        self.assertEqual(game.real_battles, 24)
        self.assertTrue(all(h['difficulty'] in ('高难', '极难') for h in second['history'] if h['kind'] == 'boss_battle'))
        self.assertFalse(any(h['kind'] == 'boss_sweep' for h in second['history']))
        game.attempts = dict.fromkeys(field.DIFFICULTIES, 4)
        with patch('pcrscript.tasks.task_abyss_subjugation.time.time', return_value=(NOW+timedelta(days=2)).timestamp()):
            third = self.task(game).run(EVENT)
        self.assertEqual(third['status'], 'complete', third['pending'])
        self.assertEqual(game.real_battles, 24)
        self.assertEqual(game.sweeps[-1], ('boss', 0, '极难', 12))

    def test_spent_ticket_without_verified_progress_blocks_further_attacks(self):
        game = Game()
        game.outpost_clears = set(field.DIFFICULTIES)
        game.real_damage = 0
        first = self.task(game)
        first.run(EVENT)
        self.assertIn('pending', first.state)
        self.assertEqual(game.real_battles, 1)
        second = self.task(game)
        self.assertEqual(second.run(EVENT)['status'], 'blocked')
        self.assertEqual(game.real_battles, 1)

    def test_real_party_mismatch_does_not_spend_after_simulation(self):
        game = Game()
        game.outpost_clears = set(field.DIFFICULTIES)
        task = self.task(game)
        task.formation.select.side_effect = None
        task.formation.select.return_value = (False, dict(order=[]))
        task.run(EVENT)
        self.assertEqual(game.real_battles, 0)
        self.assertEqual(game.tickets, 12)

    def test_known_outpost_failure_clears_only_unchanged_resources(self):
        game = Game()
        game.outpost_wins = False
        task = self.task(game)
        report = task.run(EVENT)
        self.assertNotEqual(report['status'], 'complete')
        self.assertEqual(game.normal_commits, 0)
        self.assertEqual(game.tickets, 0)
        self.assertEqual(game.attempts, dict.fromkeys(field.DIFFICULTIES, 4))
        self.assertNotIn('pending', task.state)
        self.assertEqual(len(report['unspent_actions']), 1)
        # A casualty never forfeits an outpost; only the settled loss counts.
        self.assertTrue(game.allowed_deaths and all(d == 4 for d in game.allowed_deaths))

    def test_missing_damage_and_disabled_sweep_never_imply_clear_or_strategy(self):
        game = Game()
        task = self.task(game)
        empty = screen(('跳过伤害', 644, 333), ('使用1张', 756, 377))
        self.assertIsNone(field.cleared_boss(task.ui, empty))
        cv.rectangle(empty.image, (903, 332), (910, 334), (60, 60, 60), -1)
        cv.line(empty.image, (921, 321), (921, 347), (60, 60, 60), 1)
        self.assertFalse(field.cleared_boss(task.ui, empty))
        bonus = screen(('初次通关额外分数', 100, 20), ('500000000', 140, 55))
        self.assertIsNone(field.result_damage(task.ui, bonus))

    def test_lost_receipt_recovers_counters_without_replaying_consumption(self):
        game = Game()
        game.outpost_clears = set(field.DIFFICULTIES)
        game.boss_clears = {(i, d) for i in range(3) for d in field.BOSS_DIFFICULTIES}
        game.attempts.update(困难=0, 高难=0)
        game.lose_receipt = True
        first = self.task(game)
        self.assertEqual(first.run(EVENT)['status'], 'blocked')
        self.assertEqual(game.normal_commits, 1)
        self.assertIn('pending', first.state)
        second = self.task(game)
        report = second.run(EVENT)
        self.assertEqual(report['status'], 'complete', report['pending'])
        self.assertEqual(game.normal_commits, 1)
        self.assertEqual(game.tickets, 0)

    def test_boss_sweep_closes_the_secondary_settlement_and_reconciles_tickets(self):
        game = Game()
        game.attempts = dict.fromkeys(field.DIFFICULTIES, 0)
        game.boss_clears = {(i, d) for i in range(3) for d in field.BOSS_DIFFICULTIES}
        game.tickets = 5
        game.boss_settlement = True
        task = self.task(game)
        report = task.run(EVENT)
        self.assertEqual(report['status'], 'complete', report['pending'])
        self.assertEqual(report['tickets_spent'], 5)
        self.assertEqual(game.tickets, 0)
        self.assertEqual(game.sweeps, [('boss', 0, '极难', 5)])
        self.assertNotIn('pending', task.state)
        self.assertIn(('boss_settlement', '关闭', 480, 480), game.clicks)

    def test_resumed_boss_settlement_reconciles_without_a_second_sweep(self):
        game = Game()
        game.page, game.kind = 'boss_settlement', 'boss'
        game.difficulty = '极难'
        game.attempts = dict.fromkeys(field.DIFFICULTIES, 0)
        game.boss_clears = {(i, d) for i in range(3) for d in field.BOSS_DIFFICULTIES}
        task = self.task(game, preview_only=True)
        task.state.update(clear_proof_version=1,
            boss_clears={'0:极难': dict(name='合成首领0', maximum=80000000)})
        task.state['pending'] = dict(kind='boss_sweep', index=0, difficulty='极难', quantity=5,
            tickets_before=5, boss='合成首领0', health=[80000000, 80000000], day=task.day())
        task.state_path = self.root/'state'/(sha256(b'synthetic|1').hexdigest()[:24]+'.json')
        task.save()
        report = task.run(EVENT)
        self.assertEqual(report['status'], 'preview', report['pending'])
        self.assertEqual(report['tickets_spent'], 5)
        self.assertEqual(game.sweeps, [])
        self.assertNotIn('pending', task.state)

    def test_unknown_counter_keeps_pending_and_prevents_second_spend(self):
        game = Game()
        game.outpost_clears = set(field.DIFFICULTIES)
        game.corrupt_counter = True
        first = self.task(game)
        first.run(EVENT)
        self.assertEqual(game.normal_commits, 1)
        self.assertIn('pending', first.state)
        second = self.task(game)
        self.assertEqual(second.run(EVENT)['status'], 'blocked')
        self.assertEqual(game.normal_commits, 1)

    def test_cancelled_preview_recovers_without_charging_or_replaying_it(self):
        game = Game()
        game.page, game.quantity = 'confirmation', 3
        game.attempts.update(普通=3, 困难=0, 高难=0)
        game.outpost_clears = set(field.DIFFICULTIES)
        game.boss_clears = {(i, d) for i in range(3) for d in field.BOSS_DIFFICULTIES}
        task = self.task(game)
        task.event = EVENT
        task.state['pending'] = dict(kind='outpost_sweep', difficulty='普通', quantity=3,
            stamina_cost=75, attempts=dict(game.attempts), tickets_before=0, day=task.day())
        task.state_path = self.root/'state'/(sha256(b'synthetic|1').hexdigest()[:24]+'.json')
        task.save()
        report = task.run(EVENT)
        self.assertEqual(report['status'], 'complete', report['pending'])
        self.assertEqual(len(report['unspent_actions']), 1)
        self.assertEqual(game.normal_commits, 1)
        self.assertEqual(report['stamina_spent'], 75)

    def test_final_sweep_cost_mismatch_never_submits(self):
        game = Game()
        game.outpost_clears = set(field.DIFFICULTIES)
        game.confirmation_cost_delta = 1
        task = self.task(game)
        report = task.run(EVENT)
        self.assertEqual(game.normal_commits, 0)
        self.assertNotIn('pending', task.state)
        self.assertIn('扫荡最终体力消费不符', ' '.join(report['pending']))

    def test_resumed_failure_requires_unchanged_resources_before_clearing(self):
        game = Game()
        game.page = 'failure'
        task = self.task(game, preview_only=True)
        task.state['pending'] = dict(kind='outpost_battle', difficulty='困难', quantity=1,
            stamina_cost=25, attempts=dict(game.attempts), tickets_before=0, day=task.day())
        task.state_path = self.root/'state'/(sha256(b'synthetic|1').hexdigest()[:24]+'.json')
        task.save()
        report = task.run(EVENT)
        self.assertEqual(report['status'], 'preview', report['pending'])
        self.assertEqual(report['stamina_spent'], 0)
        self.assertEqual(len(report['unspent_actions']), 1)
        self.assertNotIn('pending', task.state)

    def test_pending_paused_battle_resumes_without_starting_another(self):
        game = Game()
        game.page = 'home'
        ready = game.capture()
        task = self.task(game)
        task.state['pending'] = dict(kind='outpost_battle')
        panel = screen(('进行中战斗', 310, 134), ('主菜单', 480, 85), ('返回', 335, 433))
        combat = screen(('1:10', 800, 25), ('菜单', 900, 25))
        task.ui.capture = Mock(side_effect=[panel, panel, combat, combat, ready, ready])
        task.ui.click = Mock()
        self.assertIs(task.enter(), ready)
        task.ui.click.assert_called_once()
        self.assertEqual(task.ui.click.call_args.args[0].text, '返回')

        task.state.clear()
        task.ui.capture = Mock(return_value=panel)
        task.ui.click.reset_mock()
        with self.assertRaisesRegex(EventUIError, '未知的暂停战斗'):
            task.enter()
        task.ui.click.assert_not_called()

    def test_resumed_first_clear_reconciles_resources_without_restoring_an_old_party(self):
        game = Game()
        game.page, game.tickets = 'home', 1
        before = dict(game.attempts)
        game.attempts['普通'] = 3
        game.outpost_clears.add('普通')
        task = self.task(game, preview_only=True)
        winner = asdict(party())
        older = asdict(party())
        older['members'][0]['name'] = '旧合成角色'
        task.state.update(normal_party=older, pending=dict(kind='outpost_battle',
            difficulty='普通', quantity=1, stamina_cost=25, attempts=before,
            tickets_before=0, day=task.day(), normal_party=winner))
        task.state_path = self.root/'state'/(sha256(b'synthetic|1').hexdigest()[:24]+'.json')
        task.save()
        report = task.run(EVENT)
        self.assertEqual(report['status'], 'preview', report['pending'])
        self.assertNotIn('normal_party', task.state)
        self.assertEqual(report['stamina_spent'], 25)
        self.assertNotIn('pending', task.state)
        self.assertEqual(game.normal_commits+game.real_battles, 0)

    def test_pending_outpost_across_server_reset_is_never_replayed(self):
        game = Game()
        game.attempts['普通'] = 3
        game.tickets = 1
        task = self.task(game)
        task.state['pending'] = dict(kind='outpost_battle', difficulty='普通', quantity=1,
            stamina_cost=25, attempts=dict.fromkeys(field.DIFFICULTIES, 4), tickets_before=0,
            day=(NOW-timedelta(days=1, hours=5)).date().isoformat())
        task.state_path = self.root/'state'/(sha256(b'synthetic|1').hexdigest()[:24]+'.json')
        task.save()
        self.assertEqual(task.run(EVENT)['status'], 'blocked')
        self.assertIn('pending', task.state)
        self.assertEqual(game.normal_commits+game.real_battles, 0)

    def test_known_limited_shop_is_cancelled_before_resuming(self):
        game = Game()
        game.page = 'limited_shop'
        report = self.task(game, preview_only=True).run(EVENT)
        self.assertEqual(report['status'], 'preview')
        self.assertEqual(game.clicks[0][1], '取消')

    def test_date_mismatch_and_expiry_do_not_consume(self):
        game = Game()
        task = self.task(game)
        different = Event(EVENT.startTimestamp, EVENT.endTimestamp, EVENT.name, dict(EVENT.extras, title='别的活动'))
        self.assertEqual(task.run(different)['status'], 'blocked')
        self.assertEqual(game.normal_commits+game.real_battles, 0)
        with patch('pcrscript.tasks.task_abyss_subjugation.time.time', return_value=EVENT.endTimestamp):
            self.assertEqual(self.task(game).run(EVENT)['status'], 'unavailable')

    def test_preview_and_stamina_budget_are_enforced(self):
        game = Game()
        task = self.task(game, preview_only=True)
        self.assertEqual(task.run(EVENT)['status'], 'preview')
        self.assertEqual(game.normal_commits+game.real_battles, 0)
        task = self.task(game, max_stamina=50)
        report = task.run(EVENT)
        self.assertEqual(report['stamina_spent'], 50)
        self.assertEqual(game.attempts['普通'], 2)
        self.assertEqual(report['status'], 'partial')

    def test_full_costume_talent_must_match_even_when_prefilter_identity_is_unknown(self):
        database = self.root/'synthetic.db'
        with closing(sqlite3.connect(database)) as c:
            c.executescript('CREATE TABLE unit_profile(unit_id INTEGER,unit_name TEXT);'
                            'CREATE TABLE unit_talent(setting_id INTEGER,unit_id INTEGER,talent_id INTEGER);')
            c.executemany('INSERT INTO unit_profile VALUES (?,?)', [(i, '合成角色'+str(i)) for i in range(5)])
            c.executemany('INSERT INTO unit_talent VALUES (?,?,?)', [(i, i, 2) for i in range(5)])
            c.execute('INSERT INTO unit_profile VALUES (100,"合成角色0（礼服）")')
            c.execute('INSERT INTO unit_talent VALUES (100,100,1)')
            c.commit()
        self.assertEqual(character_talents(database)['合成角色0(礼服)'], 1)
        game = Game()
        game.page = 'formation'
        task = self.task(game, avatars=dict(database=str(database)))
        task.event, task.avatars_ready = EVENT, True
        del task.character_talents
        task.formation.occupied_slots = Mock(return_value=[(1, 1)]*5)
        task.formation.avatars.query = Mock(return_value=[None]*5)
        require_event_talent(task, party())
        wrong = party()
        wrong.members[0].name = '合成角色0(礼服)'
        with self.assertRaises(EventUIError):
            require_event_talent(task, wrong)
        require_event_talent(task,wrong,allow_mixed=True)
        wrong.members[0].name = '未知角色'
        with self.assertRaises(EventUIError):
            require_event_talent(task, wrong)
        with self.assertRaises(EventUIError):
            require_event_talent(task, wrong,allow_mixed=True)

    def test_all_prepared_builds_are_pinned_between_simulation_and_real_selection(self):
        task = self.task(Game())
        formation = task.formation
        formation.select = type(formation).select.__get__(formation)
        selected = party()
        required = selected.members[0]
        changed = CharacterStatus(required.name, level=80, rank=8, stars=3,
                                  skill_level=80, unique=False, unique2=False, identity_verified=True)
        def inspect(party):
            resolved = formation.resolve_requirement(required, changed)
            self.assertIs(resolved, required)
            self.assertTrue(formation.member_readiness(resolved, changed))
            return False, {}
        for basis in ('source', 'local_trial'):
            selected.build_basis = basis
            with self.subTest(basis=basis), \
                 patch.object(formation, 'quick_current', return_value=None), \
                 patch('pcrscript.tasks.event_formation.EventFormation.select', side_effect=inspect):
                self.assertFalse(formation.select(selected)[0])
                self.assertFalse(formation.pin_build)
        self.assertFalse(formation.member_readiness(required, changed))

    def undeclared_seed(self):
        return EventParty('synthetic', 'https://example.com/synthetic',
            [MemberRequirement('合成角色'+str(i), None, None, None, None, None, i != 0, None) for i in range(5)],
            max_attempts=1, build_basis='local_trial', auto=False)

    def test_undeclared_roster_skips_detail_audit_and_keeps_source_switches(self):
        from pcrscript.tasks.subjugation_party import guide_party
        task = self.task(Game())
        seed = self.undeclared_seed()
        order = [normalized(m.name) for m in seed.members]
        with patch.object(task.formation, 'select_by_portrait', return_value=order) as select, \
             patch.object(task.formation, 'source_trial') as audit:
            selected, actual = guide_party(task, seed, Mock(), allow_substitutions=False, outpost=True)
        select.assert_called_once()
        audit.assert_not_called()
        self.assertEqual(actual, order)
        self.assertEqual(selected.build_basis, 'portrait_trial')
        self.assertFalse(selected.auto)
        self.assertEqual([m.instant for m in selected.members], [False, True, True, True, True])
        self.assertEqual(selected.allow_deaths, 0)

    def test_declared_build_unmatched_portrait_and_substitution_keep_full_audit(self):
        from pcrscript.tasks.subjugation_party import guide_party
        task = self.task(Game())
        declared = self.undeclared_seed()
        declared.members[2].rank = 20
        unmatched = self.undeclared_seed()
        for seed, options, portrait in ((declared, dict(allow_substitutions=False), None),
                                        (unmatched, dict(allow_substitutions=False), None),
                                        (unmatched, dict(allow_substitutions=True), ['不应调用'])):
            with self.subTest(options=options, declared=seed is declared), \
                 patch.object(task.formation, 'select_by_portrait', return_value=portrait) as select, \
                 patch.object(task.formation, 'source_trial', return_value=(None, dict(unready=['合成拒绝']))) as audit:
                with self.assertRaisesRegex(EventUIError, '共享编队核验'):
                    guide_party(task, seed, Mock(), outpost=True, **options)
                audit.assert_called_once()
                self.assertEqual(select.call_count, 1 if seed is unmatched and not options['allow_substitutions'] else 0)

    def test_member_known_unowned_rejects_later_candidates_without_selecting(self):
        from pcrscript.tasks.subjugation_party import guide_party
        task = self.task(Game())
        seed = self.undeclared_seed()
        task.formation.note_unowned(['合成角色1'])
        with patch.object(task.formation, 'select_by_portrait') as portrait, \
             patch.object(task.formation, 'select_source_members') as select, \
             self.assertRaisesRegex(EventUIError, '来源阵容缺员'):
            guide_party(task, seed, Mock(), allow_substitutions=False, outpost=True)
        portrait.assert_not_called()
        select.assert_not_called()

    def test_substitute_round_uses_portraits_and_drops_the_source_damage(self):
        from pcrscript.tasks.subjugation_party import guide_party
        task = self.task(Game())
        seed = self.undeclared_seed()
        seed.damage_reference = dict(damage=100)
        task.formation.note_unowned(['合成角色1'])
        names = [normalized(m.name) for m in seed.members]
        names[1] = '替补'
        adapted = dict(names=names, adaptations=[dict(missing='合成角色1', replacement='替补')])
        with patch.object(task.formation, 'adapted_source', return_value=(adapted, None)), \
             patch('pcrscript.tasks.subjugation_party.require_event_talent'), \
             patch.object(task.formation, 'select_by_portrait', return_value=names) as select, \
             patch.object(task.formation, 'source_trial') as audit:
            party, order = guide_party(task, seed, Mock(), allow_substitutions=True, outpost=True)
        select.assert_called_once_with(names)
        audit.assert_not_called()
        self.assertEqual(order, names)
        self.assertEqual((party.build_basis, party.damage_reference), ('portrait_trial', {}))
        self.assertEqual(party.members[1].name, '替补')
        self.assertEqual([m.instant for m in party.members], [False, True, True, True, True])
        self.assertTrue(any('合成角色1 → 替补' in text for text in party.assumptions))

    def test_portrait_selection_requires_exact_matches_and_reuses_the_live_roster(self):
        from pcrscript.tasks.subjugation_party import SubjugationFormation
        formation = SubjugationFormation(Mock())
        formation.ui.driver.supports_unicode_input = True
        names = ['合成角色'+str(i) for i in range(5)]
        wanted = [normalized(name) for name in names]
        with patch.object(formation, 'portrait_order', return_value=list(reversed(wanted))), \
             patch.object(formation, 'prepare_search') as prepare:
            self.assertEqual(formation.select_by_portrait(names), list(reversed(wanted)))
            prepare.assert_not_called()
        self.assertEqual(formation.portrait_roster, set(wanted))

        formation = SubjugationFormation(Mock())
        formation.ui.driver.supports_unicode_input = True
        card = (100, 100, 96, 96)
        formation.avatars = Mock(query=Mock(side_effect=[[None], [normalized('合成其他角色')]]),
                                 expected_identity=Mock(side_effect=[None, wanted[0], None, None]),
                                 best=Mock(return_value=('合成其他角色', .5)))
        formation.inspect = Mock(return_value=CharacterStatus(wanted[1], identity_verified=True))
        with patch.object(formation, 'portrait_order', return_value=None), \
             patch.object(formation, 'prepare_search', return_value=True), \
             patch.object(formation, 'search_rectangles', side_effect=[[(0, 0, 96, 96), card], [card], [card]]), \
             patch.object(formation, 'select_card') as select, \
             patch('pcrscript.tasks.portrait_selection.search_character', return_value=Mock(image=np.zeros((540, 960, 3), np.uint8), text=Mock(return_value=''))), \
             patch('pcrscript.tasks.portrait_selection.face_crop', return_value=None):
            self.assertIsNone(formation.select_by_portrait(names))
        self.assertEqual(select.call_count, 2)
        formation.inspect.assert_called_once()
        self.assertFalse(hasattr(formation, 'portrait_roster'))

    def test_expected_identity_ignores_strangers_margin_but_needs_the_closest_face(self):
        from pcrscript.game_ui.avatars import AvatarIndex, feature
        rng = np.random.default_rng(7)
        wanted = rng.integers(0, 255, (24, 24, 3), dtype=np.uint8)
        close = np.clip(wanted.astype(int)+rng.integers(-40, 40, (24, 24, 3)), 0, 255).astype(np.uint8)
        index = AvatarIndex(load_existing=False)
        index.read_only = True
        index.names = ['合成(魔法)', '合成路人']
        index.matrix = np.stack((feature(wanted), feature(close)))
        self.assertIsNone(index.query([wanted], margin=.5)[0])
        self.assertEqual(index.expected_identity(wanted, ['合成(魔法)']), '合成(魔法)')
        self.assertIsNone(index.expected_identity(close, ['合成(魔法)']))
        self.assertIsNone(index.expected_identity(wanted, ['不存在']))
        index.names = ['合成(魔法)', '合成别名']
        index.matrix = np.stack((feature(wanted), feature(wanted)))
        self.assertEqual(index.expected_identity(wanted, ['合成别名']), '合成别名')

    def test_two_unread_slots_are_paired_only_when_the_swap_scores_clearly_worse(self):
        from pcrscript.game_ui.avatars import AvatarIndex, feature
        rng = np.random.default_rng(11)
        first, second = (rng.integers(0, 255, (24, 24, 3), dtype=np.uint8) for _ in range(2))
        index = AvatarIndex(load_existing=False)
        index.read_only = True
        index.names = ['合成甲', '合成乙']
        index.matrix = np.stack((feature(first), feature(second)))
        self.assertEqual(index.assign_expected([second, first], ['合成甲', '合成乙']), ['合成乙', '合成甲'])
        self.assertIsNone(index.assign_expected([first, first], ['合成甲', '合成乙']))
        noise = rng.integers(0, 255, (24, 24, 3), dtype=np.uint8)
        self.assertIsNone(index.assign_expected([noise, second], ['合成甲', '合成乙']))

    def test_slot_gaps_are_filled_only_from_members_picked_by_search(self):
        from pcrscript.tasks.subjugation_party import SubjugationFormation
        wanted = [normalized('合成角色'+str(i)) for i in range(5)]
        for picked, order in ((set(wanted[3:]), wanted), (set(wanted[4:]), None)):
            with self.subTest(picked=picked):
                formation = SubjugationFormation(Mock())
                formation.ui.capture.return_value = Mock(image=np.zeros((540, 960, 3), np.uint8))
                formation.portrait_selected = picked
                formation.avatars = Mock()
                formation.avatars.query.return_value = wanted[:3]+[None, None]
                formation.avatars.expected_identity.return_value = None
                formation.avatars.assign_expected.return_value = wanted[3:]
                with patch.object(formation, 'occupied_slots', return_value=formation.slots):
                    self.assertEqual(formation.portrait_order(wanted), order)

    def test_entry_closes_a_leftover_boss_settlement(self):
        task = self.task(Game())
        settlement = synthetic_screen(('首领结算', 480, 42), ('造成的伤害', 320, 90), ('关闭', 478, 479))
        ready = synthetic_screen(('深渊讨伐战', 120, 30))
        task.event = EVENT
        with patch.object(task, 'capture', side_effect=[settlement, ready]), \
             patch.object(task, 'click') as click, \
             patch.object(task, 'wait', return_value=ready), \
             patch.object(task, 'verify_home', return_value='home'), \
             patch('pcrscript.tasks.task_abyss_subjugation.field.home', side_effect=lambda s: s is ready):
            self.assertEqual(task.enter(), 'home')
        self.assertEqual(click.call_args.args[1], '关闭')

    def test_detail_attempts_accept_the_observed_score_but_not_a_weak_read(self):
        page = synthetic_screen(('2/4', 555, 459))
        page.find(r'\d+/\d+', (495, 440, 580, 480), exact=True).score = .927
        self.assertEqual(field.detail_attempts(page), 2)
        page.find(r'\d+/\d+', (495, 440, 580, 480), exact=True).score = .85
        self.assertIsNone(field.detail_attempts(page))

    def test_clear_read_of_another_costume_rules_out_the_card_without_a_detail_page(self):
        from pcrscript.tasks.subjugation_party import SubjugationFormation
        from pcrscript.tasks.event_strategy import CharacterStatus
        names = ['合成(甲)', '合成二', '合成三', '合成四', '合成五']
        # query() separates the other costume clearly, or returns None for a near tie.
        for identity, inspected in (('合成(乙)', False), (None, True)):
            with self.subTest(identity=identity):
                formation = SubjugationFormation(Mock())
                formation.ui.driver.supports_unicode_input = True
                formation.avatars = Mock(query=Mock(return_value=[identity]), expected_identity=Mock(return_value=None),
                                         best=Mock(return_value=('合成(乙)', .94)))
                formation.inspect = Mock(return_value=CharacterStatus('合成(乙)', identity_verified=True))
                with patch.object(formation, 'portrait_order', return_value=None),                      patch.object(formation, 'prepare_search', return_value=True),                      patch.object(formation, 'search_rectangles', return_value=[(0, 0, 96, 96)]),                      patch('pcrscript.tasks.portrait_selection.search_character', return_value=Mock(image=np.zeros((540, 960, 3), np.uint8), text=Mock(return_value='合成'))),                      patch('pcrscript.tasks.portrait_selection.face_crop', return_value=None):
                    self.assertIsNone(formation.select_by_portrait(names))
                self.assertEqual(formation.inspect.called, inspected)
                self.assertIn('合成(甲)', formation.unowned)

    def test_single_slot_portrait_gap_is_filled_only_for_a_member_picked_by_search(self):
        from pcrscript.tasks.subjugation_party import SubjugationFormation
        formation = SubjugationFormation(Mock())
        wanted = [normalized('合成角色'+str(i)) for i in range(5)]
        formation.ui.capture.return_value = Mock(image=np.zeros((540, 960, 3), np.uint8))
        formation.avatars = Mock()
        formation.avatars.query.return_value = wanted[:4]+[None]
        formation.avatars.expected_identity.return_value = None
        formation.avatars.assign_expected.return_value = None
        with patch.object(formation, 'occupied_slots', return_value=formation.slots), \
             patch('pcrscript.tasks.portrait_selection.face_crop', return_value=None):
            self.assertIsNone(formation.portrait_order(wanted))
            formation.portrait_selected = set(wanted)
            self.assertEqual(formation.portrait_order(wanted), wanted)
            self.assertIsNone(formation.portrait_order())
            formation.avatars.query.return_value = wanted[:3]+[None, None]
            self.assertIsNone(formation.portrait_order(wanted))
            formation.avatars.query.return_value = wanted[:3]+[normalized('合成其他角色'), None]
            self.assertIsNone(formation.portrait_order(wanted))

    def test_near_tie_portrait_only_settles_members_picked_by_this_selection(self):
        from pcrscript.tasks.subjugation_party import SubjugationFormation
        formation = SubjugationFormation(Mock())
        wanted = [normalized('合成角色'+str(i)) for i in range(5)]
        formation.ui.capture.return_value = Mock(image=np.zeros((540, 960, 3), np.uint8))
        formation.avatars = Mock()
        formation.avatars.query.return_value = wanted[:4]+[None]
        formation.avatars.expected_identity.side_effect = lambda crop, names: next(iter(names), None)
        formation.avatars.assign_expected.return_value = None
        with patch.object(formation, 'occupied_slots', return_value=formation.slots),              patch('pcrscript.tasks.portrait_selection.face_crop', return_value=None):
            # A saved formation's unread slot is not filled from a near-tie.
            self.assertIsNone(formation.portrait_order(wanted))
            formation.avatars.expected_identity.assert_not_called()
            formation.portrait_selected = {wanted[4]}
            self.assertEqual(formation.portrait_order(wanted), wanted)
            formation.avatars.expected_identity.assert_called_once_with(None, {wanted[4]})
            # A new selection discards earlier picks before reading the live formation.
            formation.ui.driver.supports_unicode_input = True
            with patch.object(formation, 'prepare_search', return_value=False):
                self.assertIsNone(formation.select_by_portrait(wanted))
            self.assertEqual(formation.portrait_selected, set())

    def test_real_battle_reselection_of_portrait_trial_stays_on_portraits(self):
        task = self.task(Game())
        trial = self.undeclared_seed()
        trial.build_basis = 'portrait_trial'
        order = [normalized(m.name) for m in trial.members]
        with patch.object(task.formation, 'select_by_portrait', return_value=order), \
             patch.object(task.formation, 'select') as audit:
            self.assertEqual(task.select_verified_party(trial, Mock()), (trial, order))
        audit.assert_not_called()
        with patch.object(task.formation, 'select_by_portrait', return_value=None), \
             self.assertRaisesRegex(Exception, '头像复核失败'):
            task.select_verified_party(trial, Mock())

    def test_outpost_tiers_reuse_a_parsed_report_without_new_acquisition(self):
        task = self.task(Game())
        task.event.extras.setdefault('abyss_id', 1)
        task.options['discover_sources'] = True
        pool = [self.undeclared_seed()]
        with patch('pcrscript.tasks.subjugation_guides.parties_for_target', return_value=pool), \
             patch('pcrscript.tasks.subjugation_guides.source_options', return_value=dict(parse_timeout=1)), \
             patch('pcrscript.tasks.strategy_video.acquire_strategies',
                   return_value=dict(inspected_sources=['https://example.com/a'])) as acquire:
            source_parties = AbyssSubjugation.source_parties.__get__(task)
            self.assertEqual(source_parties('outpost', difficulty='普通'), pool)
            self.assertEqual(source_parties('outpost', difficulty='困难'), pool)
            self.assertEqual(acquire.call_count, 1)
            self.assertEqual(task.inspected_sources[('outpost', '困难', '')], {'https://example.com/a'})
            source_parties('outpost', difficulty='困难', advance=True)
            self.assertEqual(acquire.call_count, 2)

    def test_missing_public_database_does_not_create_an_empty_account_catalog(self):
        missing = self.root/'missing.db'
        with self.assertRaisesRegex(EventUIError, '角色属性资料不可用'):
            character_talents(missing)
        self.assertFalse(missing.exists())

    def test_source_recovery_skips_missing_members_without_pinning_partial_build(self):
        from pcrscript.tasks.subjugation_party import SubjugationFormation
        formation = SubjugationFormation(Mock())
        selected = party()
        missing = selected.members[0].name
        def inspect(partial):
            self.assertFalse(formation.pin_build)
            self.assertEqual(len(partial.members), 4)
            self.assertNotIn(missing, [m.name for m in partial.members])
            return True, dict(order=[m.name for m in partial.members])
        with patch('pcrscript.tasks.event_formation.EventFormation.select', side_effect=inspect):
            ready, details = formation.select_source_members(selected, known_missing=[missing])
        self.assertFalse(ready)
        self.assertEqual(details['unready'][0]['character'], missing)

    def test_recent_audit_requires_same_equipment_before_reuse(self):
        game = Game()
        game.page = 'formation'
        task = self.task(game)
        task.formation.select = type(task.formation).select.__get__(task.formation)
        selected = party()
        actual = [CharacterStatus(m.name, level=m.level, rank=m.rank, stars=m.stars,
                                  unique=m.unique, unique2=m.unique2, skill_level=m.skill_level,
                                  identity_verified=True) for m in selected.members]
        with patch('pcrscript.tasks.abyss_party.AbyssFormation.quick_current', return_value=actual):
            self.assertTrue(task.formation.select(selected)[0])
            actual[0].unique = False
            with patch('pcrscript.tasks.event_formation.EventFormation.select', return_value=(False, {})) as inspect:
                self.assertFalse(task.formation.select(selected)[0])
                inspect.assert_called_once()

    def test_daily_filter_and_single_preflight_share_the_schedule(self):
        plan = [['abyss_subjugation'], ['schedule']]
        modify_task_list(EventNews(abyssSubjugation=EVENT), plan)
        self.assertEqual(plan, [['abyss_subjugation', EVENT], ['schedule']])
        modify_task_list(EventNews(), plan)
        self.assertEqual(plan, [['schedule']])
        with patch('pcrscript.news.fetch_event_news', return_value=EventNews()), \
                patch('pcrscript.runtime.robot_from_config') as connect:
            self.assertEqual(run_task_with_config({}, 'abyss_subjugation')['status'], 'unavailable')
            connect.assert_not_called()

    def test_missing_guides_never_fall_back_to_current_saved_or_cached_parties(self):
        game = Game()
        game.tickets = 1
        task = self.task(game, normal_team=[1, 1], boss_teams=[[1, 1]])
        task.source_parties = Mock(return_value=[])
        task.state.update(normal_party=asdict(party()))
        task.state_path = self.root/'state'/(sha256(b'synthetic|1').hexdigest()[:24]+'.json')
        task.save()
        report = task.run(EVENT)
        self.assertEqual(report['status'], 'blocked')
        self.assertEqual(game.normal_commits+game.real_battles, 0)
        self.assertEqual(task.simulation_count, 0)
        self.assertEqual(game.tickets, 1)
        self.assertNotIn('normal_party', task.state)
        self.assertNotIn('normal_team', task.options)
        self.assertNotIn('boss_teams', task.options)
        task.formation.select.assert_not_called()
        task.formation.owned_candidates.assert_not_called()
        self.assertEqual(sum('首领' in reason and '攻略' in reason for reason in report['pending']), 3)

    def test_complete_guides_can_clear_without_allowing_account_trial_adaptations(self):
        game = Game()
        task = self.task(game, first_clear=True, allow_local_trials=False)
        seed = party()
        seed.build_basis = 'source'
        task.source_parties = Mock(return_value=[seed])
        with patch('pcrscript.tasks.task_abyss_subjugation.guide_party',
                   side_effect=lambda runner, seed, reopen, **kw: (seed, [m.name for m in seed.members])) as audit:
            report = task.run(EVENT)
        self.assertEqual(report['status'], 'complete', report['pending'])
        self.assertEqual(game.normal_commits, 6)
        self.assertGreater(game.real_battles, 0)
        self.assertTrue(all(not c.kwargs['allow_substitutions'] for c in audit.call_args_list))

    def test_first_clear_switch_blocks_new_battles_independently_of_source_trials(self):
        game = Game()
        game.tickets = 1
        task = self.task(game, first_clear=False, allow_local_trials=True)
        report = task.run(EVENT)
        self.assertEqual(report['status'], 'blocked')
        self.assertEqual(game.normal_commits+game.real_battles, 0)
        self.assertEqual(task.simulation_count, 0)
        task.source_parties.assert_not_called()

    def test_legacy_sweep_only_configuration_does_not_enable_new_source_battles(self):
        game = Game()
        game.tickets = 1
        task = self.task(game, normal_team=[1, 1], first_clear=False)
        report = task.run(EVENT)
        self.assertIs(task.options['first_clear'], False)
        self.assertEqual(report['status'], 'blocked')
        self.assertEqual(game.normal_commits+game.real_battles, 0)
        task.source_parties.assert_not_called()

    def test_first_clear_defaults_on_and_explicit_sweep_only_stays_off(self):
        self.assertIs(validate_options({})['first_clear'], True)
        self.assertIs(validate_options(dict(first_clear=False))['first_clear'], False)

    def test_failure_keeps_different_source_switches_eligible_and_resumes_the_same_stream(self):
        game = Game()
        game.outpost_wins = False
        game.boss_clears = {(i, d) for i in range(3) for d in field.BOSS_DIFFICULTIES}
        task = self.task(game)
        first, second = party(), party()
        second.members[0].instant = not first.members[0].instant
        task.source_parties = Mock(return_value=[first, second])
        calls = []
        def audit(runner, seed, reopen, **kwargs):
            calls.append((game.difficulty, seed.members[0].instant))
            if seed is second:
                game.outpost_wins = True
            return seed, [m.name for m in seed.members]
        with patch('pcrscript.tasks.task_abyss_subjugation.guide_party', side_effect=audit):
            report = task.run(EVENT)
        self.assertEqual(report['status'], 'complete', report['pending'])
        self.assertEqual(len(report['normal_trials']), 1)
        self.assertEqual(task.source_parties.call_count, 3)  # One catalog for each target, including retries.
        self.assertEqual(task.state['failed_outpost_teams']['difficulties']['普通'], [party_fingerprint(first)])
        self.assertNotEqual(party_fingerprint(first), party_fingerprint(second))
        self.assertEqual(game.normal_commits, 6)
        self.assertEqual(report['stamina_spent'], 300)

    def test_source_batch_budget_is_retained_when_all_candidates_are_rejected(self):
        task = self.task(Game(), max_source_batches=2)
        task.source_parties = Mock(return_value=[])
        for _ in range(2):
            with self.assertRaisesRegex(EventUIError, '本期前哨攻略'):
                task.choose_normal_party('普通', Mock(), set())
        self.assertEqual(task.source_parties.call_count, 2)
        self.assertEqual([c.kwargs['advance'] for c in task.source_parties.call_args_list], [False, True])

    def test_simulation_failure_tries_next_guide_without_creating_an_unrelated_team(self):
        game = Game()
        game.tickets = 1
        game.simulation_wins = False
        task = self.task(game)
        first, second = party(), party()
        second.members[0].instant = not first.members[0].instant
        task.source_parties = Mock(return_value=[first, second])
        task.formation.alternative_trial = Mock(side_effect=AssertionError('No unscoped role-based team'))
        def audit(runner, seed, reopen, **kwargs):
            if seed is second:
                game.simulation_wins = True
            return seed, [m.name for m in seed.members]
        with patch('pcrscript.tasks.task_abyss_subjugation.guide_party', side_effect=audit):
            selected, _ = task.simulate_boss(0, '普通', dict(
                boss='合成首领0', health=(80000000, 80000000), tickets_before=1))
        self.assertIs(selected, second)
        self.assertEqual(task.simulation_count, 2)
        self.assertEqual(game.tickets, 1)
        self.assertEqual(game.real_battles, 0)
        task.formation.alternative_trial.assert_not_called()

    def test_poor_simulation_cultivates_then_retests_the_same_guide_before_the_next(self):
        game = Game()
        game.tickets = 1
        game.simulation_wins = False
        task = self.task(game, on_demand_cultivation=True)
        first, second = party(), party()
        second.members[0].instant = not first.members[0].instant
        task.source_parties = Mock(return_value=[first, second])
        seeds = []
        def audit(runner, seed, reopen, **kwargs):
            seeds.append(seed)
            return seed, [m.name for m in seed.members]
        def cultivate(selected, declared=None):
            game.simulation_wins = True
            return True
        with patch('pcrscript.tasks.task_abyss_subjugation.guide_party', side_effect=audit), \
             patch.object(task, 'cultivate', side_effect=cultivate) as raised:
            selected, _ = task.simulate_boss(0, '普通', dict(
                boss='合成首领0', health=(80000000, 80000000), tickets_before=1))
        self.assertIs(selected, first)
        self.assertEqual(seeds, [first, first])
        raised.assert_called_once()
        self.assertEqual(game.real_battles, 0)

    def test_cultivation_limits_come_from_the_guide_not_the_pinned_account_build(self):
        task = self.task(Game(), on_demand_cultivation=True)
        pinned = party()
        pinned.members = [replace(m, stars=3, unique=False) for m in pinned.members]
        seed = party()
        seed.members = [replace(seed.members[0], stars=None, unique=None),
                        replace(seed.members[1], stars=3, unique=False)]
        with patch.object(task, 'enter'), patch('pcrscript.tasks.task_home.ToHomePage'), \
             patch('pcrscript.tasks.task_abyss_subjugation.cultivate_on_demand', return_value=[]) as raised:
            task.cultivate(pinned, seed.members)
        members = raised.call_args.args[1]
        self.assertEqual((members[0].stars, members[0].unique), (None, None))
        self.assertEqual((members[1].stars, members[1].unique), (3, False))
        self.assertEqual((members[2].stars, members[2].unique), (None, None))

    def test_cultivation_runs_once_per_character_and_respects_preview_and_switch(self):
        task = self.task(Game(), on_demand_cultivation=True)
        selected = party()
        changed = [m.name for m in selected.members]
        with patch.object(task, 'enter'), \
             patch('pcrscript.tasks.task_home.ToHomePage'), \
             patch('pcrscript.tasks.task_abyss_subjugation.cultivate_on_demand', return_value=changed) as raised:
            self.assertTrue(task.cultivate(selected))
            self.assertFalse(task.cultivate(selected))
            raised.assert_called_once()
            for options in (dict(on_demand_cultivation=False), dict(on_demand_cultivation=True, preview_only=True)):
                other = self.task(Game(), **options)
                self.assertFalse(other.cultivate(party()))
            raised.assert_called_once()

    def test_equipment_recovery_retains_the_simulated_build_and_cannot_train(self):
        task = self.task(Game(), allow_five_star_upgrade=True)
        selected = party()
        order = [m.name for m in selected.members]
        for basis in ('source', 'local_trial'):
            selected.build_basis = basis
            task.formation.select.side_effect = [
                (False, dict(unready=['专武状态未知'])),
                (False, dict(unready=['装备Rank不符']))]
            with patch('pcrscript.tasks.task_abyss_subjugation.recover_equipment') as recover, \
                 patch('pcrscript.tasks.task_abyss_subjugation.guide_party') as source_audit:
                with self.assertRaisesRegex(EventUIError, '装备Rank不符'):
                    task.select_verified_party(selected, Mock())
                recover.assert_called_once_with(task, order)
                source_audit.assert_not_called()
        self.assertEqual(task.simulation_count, 0)
