"""Offline replay checks. These tests never connect to the emulator."""
from pathlib import Path
from itertools import count
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase, main
from unittest.mock import patch, Mock
import json
import subprocess

import cv2 as cv
import numpy as np

from ui_fixtures import screen as synthetic_screen
from pcrscript.game_ui.navigation import data_download_confirm
from pcrscript.game_ui.screen import EventScreen, TextBox, EventUIError, EventUI
from pcrscript.tasks.event_battle import boss_cleared, boss_mode, quest_stars, EventBattles, EventCombat
from pcrscript.tasks.event_formation import EventFormation, count_stars, search_text_confirmed, search_input_confirmation
from pcrscript.tasks.event_strategy import MemberRequirement, CharacterStatus, readiness, load_parties
from pcrscript.tasks.task_story_event import CampaignClean
from pcrscript.tasks.event_sweep import HardSweep
from pcrscript.driver import DNDriver, ADBDriver
from pcrscript.simulator import DNSimulator
from pcrscript.tasks import CampaignClean, ClearCampaignFirstTime
from pcrscript.game_ui.avatars import AvatarIndex, search_card_rectangles, candidate_card_rectangles, face_crop
from pcrscript.game_ui.equipment import EquipmentBadges

FIXTURES = Path(__file__).parent / "fixtures/story_event"


def frame(*items):
    return EventScreen(np.zeros((540, 960, 3), np.uint8), [
        TextBox(t, 1, [[x-10, y-8], [x+10, y-8], [x+10, y+8], [x-10, y+8]])
        for t, x, y in items])


def fixture(name, crop=None):
    screen = EventScreen(np.zeros((540, 960, 3), np.uint8),
                        [TextBox(**i) for i in json.loads((FIXTURES/(name+".json")).read_text(encoding="utf-8"))])
    if crop:
        x1, y1, x2, y2 = crop
        screen.image[y1:y2, x1:x2] = cv.imread(str(FIXTURES/(name+"_crop.png")))
    return screen


class ReplayUI:
    def __init__(self, frames):
        self.frames = iter(frames)
        self.clicks = []
    def capture(self):
        return next(self.frames)
    def click(self, item, **kwargs):
        self.clicks.append(item.text if isinstance(item, TextBox) else item)
    def save(self, *args):
        pass
    def number(self, screen, roi):
        return screen.number(roi)
    def wait(self, predicate, *args, **kwargs):
        s = self.capture()
        assert predicate(s)
        return s


class EventRecognitionTests(TestCase):
    def test_entry_diamonds_against_marked_and_cleared_live_crops(self):
        for name in ("stories", "memoirs", "missions"):
            for kind in ("marked", "clear"):
                with self.subTest(entry=name, state=kind):
                    crop = cv.imread(str(FIXTURES/f"{name}_{kind}.png"))
                    h, w = crop.shape[:2]
                    self.assertEqual(EventScreen(crop, []).notification((0, 0, w, h)), kind == "marked")

    def test_rotating_star_frame_never_means_no_equipment(self):
        badges = EquipmentBadges()
        for i in range(5):
            self.assertIsNone(badges.read(cv.imread(str(FIXTURES/f"badge_0_{i}.png")), (0, 0, 100, 100)))

    def test_real_equipment_badges_include_mixed_colour(self):
        badges = EquipmentBadges()
        results = [badges.read(cv.imread(str(FIXTURES/f"badge_4_{i}.png")), (0, 0, 100, 100)) for i in range(5)]
        self.assertEqual(results, [(False, False), (True, False), (True, True), (True, False), (True, False)])
        self.assertEqual(badges.read(cv.imread(str(FIXTURES/"badge_none_nefi.png")), (0, 0, 100, 100)), (False, False))
        self.assertEqual(badges.read(cv.imread(str(FIXTURES/"badge_none_aira.png")), (0, 0, 100, 100)), (False, False))

    def test_padded_search_card_still_needs_two_equipment_frames(self):
        badges = EquipmentBadges()
        card = np.full((100,100,3),70,np.uint8)
        glyph = badges.swords[0]
        card[76:76+glyph.shape[0],2:2+glyph.shape[1]] = glyph
        image = np.full((110,110,3),240,np.uint8)
        image[:96,:97] = cv.resize(card,(97,96),interpolation=cv.INTER_AREA)
        observed = EventScreen(image,[])
        with patch('pcrscript.run_session.clock.sleep'):
            ui = Mock(capture=Mock(return_value=observed))
            self.assertIsNone(badges.observe(ui,(0,0,100,99),frames=1)[0])
            self.assertEqual(badges.observe(ui,(0,0,100,99),frames=2)[0],(True,False))
        star = np.full((100,100,3),70,np.uint8)
        cv.putText(star,'5',(4,97),cv.FONT_HERSHEY_SIMPLEX,.6,(20,200,250),2)
        image[:96,:97] = cv.resize(star,(97,96),interpolation=cv.INTER_AREA)
        self.assertIsNone(badges.read(image,(0,0,100,99)))

    def test_actual_home_and_stage_stars(self):
        self.assertTrue(fixture("event_home").event_home)
        s = fixture("event_levels", (490, 160, 580, 465))
        self.assertTrue(s.event_quests)
        rows = s.all(r"活动关卡[HN]-\d+", (580, 150, 850, 450))
        self.assertEqual(len(rows), 4)
        self.assertEqual([quest_stars(s, row) for row in rows], [3]*4)

    def test_actual_boss_clear_marks_are_per_row(self):
        s = fixture("boss_list")
        for label in ("剧本模式", "特别", r"特别战斗\+"):
            row = s.find(label, (740, 200, 930, 400), exact=True)
            self.assertIsNotNone(row)
            self.assertTrue(boss_cleared(s, row))
        # Losing one clear marker must not borrow the neighbouring row's mark.
        s.items = [i for i in s.items if not ("通关" in i.text and 275 < i.center[1] < 300)]
        self.assertFalse(boss_cleared(s, s.find("特别", exact=True)))

    def test_actual_special_plus_mode(self):
        self.assertEqual(boss_mode(fixture("boss_plus")), 1)

    def test_actual_character_stars(self):
        self.assertEqual(count_stars(fixture("own_character", (589, 103, 705, 129)).image), 5)

    def test_disabled_claim_button(self):
        s = frame(("全部收取", 843, 440))
        s.image[414:465, 740:947] = cv.imread(str(FIXTURES/"missions_crop.png"))
        self.assertFalse(s.blue_button(s.items[0]))

    def test_identity_recheck_uses_slot_portraits_before_detail_pages(self):
        formation = EventFormation(Mock())
        names = ['合成甲', '合成乙']
        with patch.object(formation, 'portrait_order', return_value=list(reversed(names))) as order, \
             patch.object(formation, 'inspect') as inspect:
            current = formation.inspect_current(full=False, expected_names=names)
        self.assertEqual([c.name for c in current], list(reversed(names)))
        self.assertTrue(all(c.identity_verified for c in current))
        inspect.assert_not_called()
        # A restored roster may not be settled from this selection's picks.
        self.assertFalse(order.call_args.kwargs['use_picks'])
        # An unclear slot falls back to reading each occupied detail page.
        with patch.object(formation, 'portrait_order', return_value=None), \
             patch.object(formation, 'occupied_slots', return_value=formation.slots[:2]), \
             patch.object(formation, 'inspect', side_effect=[CharacterStatus(n, identity_verified=True) for n in names]) as inspect:
            current = formation.inspect_current(full=False, expected_names=names)
        self.assertEqual(inspect.call_count, 2)
        # Full build audits never take the portrait shortcut.
        with patch.object(formation, 'portrait_order') as order, \
             patch.object(formation, 'occupied_slots', return_value=[]):
            formation.inspect_current(full=True, expected_names=names)
        order.assert_not_called()

    def test_portrait_trial_only_for_undeclared_found_unfailed_rosters(self):
        from pcrscript.tasks.event_strategy import EventParty
        from pcrscript.tasks.portrait_selection import portrait_trial
        def party(declared=None, rank=None):
            members = [MemberRequirement(n, None, rank, None, None, None, skill_level=None)
                       for n in ('合成甲', '合成乙')]
            return EventParty('合成', 'https://example.com/s', members, build_basis='local_trial',
                              assumptions=['来源假设'], declared_build=declared or {})
        formation = SimpleNamespace(unowned=set(), select_by_portrait=Mock(return_value=['合成乙', '合成甲']))
        audit = portrait_trial(formation, party())
        self.assertEqual(audit['order'], ['合成乙', '合成甲'])
        self.assertEqual(audit['build_basis'], 'portrait_trial')
        self.assertEqual(audit['assumptions'][0], '来源假设')
        # Event account-trial seeds: placeholder 1s with an empty per-member map.
        seed = EventParty('合成-trial', 'https://example.com/s',
                          [MemberRequirement(n, 1, 1, 1, None, None, True, 1) for n in ('合成甲', '合成乙')],
                          build_basis='local_trial', declared_build={'合成甲': {}, '合成乙': {}})
        self.assertIsNotNone(portrait_trial(formation, seed))
        formation.select_by_portrait.reset_mock()
        seed.declared_build['合成乙'] = {'rank': 20}
        for blocked in (party(rank=20), party(declared={'合成甲': {'rank': 20}}), seed):
            self.assertIsNone(portrait_trial(formation, blocked))
        self.assertIsNone(portrait_trial(formation, party(), failed=[['合成乙', '合成甲']]))
        formation.unowned = {'合成乙'}
        self.assertIsNone(portrait_trial(formation, party()))
        formation.select_by_portrait.assert_not_called()
        # An unclear portrait leaves the full audit in charge.
        formation.unowned = set()
        formation.select_by_portrait.return_value = None
        self.assertIsNone(portrait_trial(formation, party()))

    def test_recollection_portrait_loss_is_not_retried_while_its_cost_is_unconfirmed(self):
        from pcrscript.tasks.event_strategy import EventParty
        from pcrscript.tasks.task_recollection_first_clear import RecollectionFirstClear
        task = object.__new__(RecollectionFirstClear)
        task.report = {}
        task.state = dict(portrait_failed=[dict(scope=dict(area='合成领域', floor=3), members=['合成乙', '合成甲'])])
        task.select_floor = Mock(side_effect=RuntimeError('reached the floor'))
        party = EventParty('另一来源', 'https://example.com/other',
                           [MemberRequirement(n, None, None, None, None, None) for n in ('合成甲', '合成乙')])
        task.options = dict(retry_failed_parties=False)
        result = task._battle('合成领域', 3, party)
        self.assertEqual(result['outcome'], 'blocked')
        self.assertIn('失败代价未确认', result['reason'])
        self.assertFalse(task.report['audits'][-1]['ready'])
        task.select_floor.assert_not_called()
        # Another floor, or an explicit retry option, is not gated.
        with self.assertRaisesRegex(RuntimeError, 'reached the floor'):
            task._battle('合成领域', 4, party)
        task.options = dict(retry_failed_parties=True)
        with self.assertRaisesRegex(RuntimeError, 'reached the floor'):
            task._battle('合成领域', 3, party)

    def test_portrait_failures_and_audited_failures_both_gate_the_shortcut(self):
        from pcrscript.tasks.task_recollection_first_clear import RecollectionFirstClear
        from pcrscript.tasks.task_collaboration_raid import CollaborationRaid
        context = lambda scope: dict(target=dict(scope=scope), members=[dict(name='合成甲'), dict(name='合成乙')])
        task = object.__new__(RecollectionFirstClear)
        task.state = dict(failed_trials=[dict(context=context(dict(area='合成领域', floor=3)))],
                          portrait_failed=[dict(scope=dict(area='合成领域', floor=3), members=['合成丙']),
                                           dict(scope=dict(area='合成领域', floor=4), members=['合成丁'])])
        self.assertEqual(task.failed_rosters('合成领域', 3), [['合成甲', '合成乙'], ['合成丙']])
        from pcrscript.tasks import task_collaboration_raid as raid
        raid_task = object.__new__(CollaborationRaid)
        scope = dict(area=raid.TITLE, floor=raid.DIFFICULTIES.index('困难')+1)
        raid_task.state = dict(failed_trials=[dict(context=context(scope))],
                               portrait_failed=[dict(scope=scope, members=['合成丙'])])
        self.assertEqual(raid_task.failed_rosters('困难'), [['合成甲', '合成乙'], ['合成丙']])
        self.assertEqual(raid_task.failed_rosters('普通'), [])

    def test_unknown_number_is_not_zero(self):
        self.assertIsNone(frame().number((800, 420, 950, 470)))

    def test_isolated_one_retries_crop_when_full_frame_omits_it(self):
        ui = EventUI.__new__(EventUI)
        ui._ocr = Mock(return_value=SimpleNamespace(txts=["1"], scores=np.array([.99])))
        self.assertEqual(ui.number(frame(), (775, 395, 840, 436)), 1)

    def test_numeric_crop_keeps_upright_six_and_nine(self):
        ui = EventUI.__new__(EventUI)
        for value in (6, 9):
            def recognize(image, *, use_cls, **kwargs):
                return SimpleNamespace(txts=[str(15-value if use_cls else value)], scores=[.99])
            ui._ocr = Mock(side_effect=recognize)
            self.assertEqual(ui.number(frame(), (820, 365, 930, 410)), value)
            self.assertFalse(ui._ocr.call_args.kwargs['use_cls'])

    def test_full_frame_six_nine_is_rechecked_upright(self):
        ui = EventUI.__new__(EventUI)
        roi = (230, 372, 265, 396)
        # Full frame read the upright 9 as a classified 6.
        ui._ocr = Mock(return_value=SimpleNamespace(txts=["9"], scores=[.99]))
        self.assertEqual(ui.number(frame(("6", 247, 384)), roi), 9)
        self.assertFalse(ui._ocr.call_args.kwargs['use_cls'])
        # A crop that truncates a wide balance is not a 6/9 correction.
        ui._ocr = Mock(return_value=SimpleNamespace(txts=["3668"], scores=[.99]))
        self.assertEqual(ui.number(frame(("198668", 455, 395)), (400, 370, 510, 415)), 198668)
        # Digits without 6/9 keep the full-frame read and skip the crop.
        ui._ocr = Mock()
        self.assertEqual(ui.number(frame(("3", 247, 384)), roi), 3)
        ui._ocr.assert_not_called()

    def test_low_confidence_digit_detection_retries_recognition_without_lowering_threshold(self):
        ui = EventUI.__new__(EventUI)
        for score, expected in ((.99, 1), (.90, None)):
            ui._ocr = Mock(side_effect=[SimpleNamespace(txts=['1'],scores=[.89]),
                                       SimpleNamespace(txts=['1'],scores=[score])]*2)
            self.assertEqual(ui.number(frame(), (443,382,490,427)), expected)
            self.assertFalse(ui._ocr.call_args.kwargs['use_det'])
            self.assertFalse(ui._ocr.call_args.kwargs['use_cls'])

    def test_crop_does_not_guess_between_two_numeric_results(self):
        ui = EventUI.__new__(EventUI)
        ui._ocr = Mock(return_value=SimpleNamespace(txts=["1", "2"], scores=np.array([.99, .99])))
        self.assertIsNone(ui.number(frame(), (775, 395, 840, 436)))

    def test_real_ocr_reads_thin_one_and_isolated_zero(self):
        from pcrscript.game_ui.screen import ocr_engine
        ui = EventUI.__new__(EventUI)
        # The production engine configuration, so its thread limit is covered too.
        ui._ocr = ocr_engine()
        for filename, expected in (("sweep_count_one.png", 1), ("exchange_zero.png", 0)):
            picture = cv.imread(str(FIXTURES/filename))
            h, w = picture.shape[:2]
            self.assertEqual(ui.number(EventScreen(picture, []), (0, 0, w, h)), expected)


class SweepReplayTests(TestCase):
    def test_normal_settlement_without_stamina_stops_sweeping_without_raising(self):
        r = CampaignClean.__new__(CampaignClean)
        r.report = {"pending": []}
        bulk = frame(("关卡一览", 480, 40), ("活动关卡N-10", 112, 158), ("取消", 582, 480))
        r.ui = ReplayUI([self.confirm("活动关卡N-10", "20"), bulk, frame(("活动关卡·首领", 155, 30))])
        self.assertFalse(r.settle_sweep("活动关卡N-10", 2, 10))
        self.assertTrue(r.report["pending"])
        self.assertEqual(r.ui.clicks, ["挑战", "取消"])

    def run_replay(self, frames, name="活动关卡H-3", count=2, remaining=3):
        r = CampaignClean.__new__(CampaignClean)
        r.ui = ReplayUI(frames)
        with patch("pcrscript.tasks.task_story_event.time.sleep"):
            r.settle_sweep(name, count, 20, remaining, 58)
        return r.ui.clicks

    @staticmethod
    def confirm(name="活动关卡H-3", cost="40"):
        return frame(("一键扫荡确认", 480, 40), (name, 120, 118),
                     (cost, 245, 357), ("挑战", 590, 480))

    def test_return_to_bulk_requires_decreased_remaining(self):
        bulk = frame(("关卡一览", 480, 40), ("活动关卡H-3", 112, 158),
                     ("1/3", 471, 184), ("18", 319, 402), ("取消", 582, 480))
        final = frame(("活动关卡·首领", 155, 30))
        clicks = self.run_replay([self.confirm(), self.confirm(), bulk, final])
        self.assertEqual(clicks, ["挑战", "取消"])

    def test_stale_bulk_never_repeats_spending(self):
        bulk = frame(("关卡一览", 480, 40), ("活动关卡H-3", 112, 158), ("3/3", 471, 184))
        with self.assertRaisesRegex(EventUIError, "变化未能核实"):
            self.run_replay([self.confirm(), bulk])

    def test_missing_leading_one_in_confirmation_title_still_checks_cost(self):
        for cost in ("40", "60"):
            confirm = self.confirm(cost=cost)
            confirm.items[0].text = "键扫荡确认"
            if cost == "60":
                with self.assertRaisesRegex(EventUIError, "计划不一致"):
                    self.run_replay([confirm])
            else:
                bulk = frame(("关卡一览", 480, 40), ("活动关卡H-3", 112, 158),
                             ("1/3", 471, 184), ("取消", 582, 480))
                clicks = self.run_replay([confirm, bulk, frame(("活动关卡·首领", 155, 30))])
                self.assertEqual(clicks, ["挑战", "取消"])

    def test_connecting_overlay_waits_for_server_counter_update(self):
        loading = frame(("关卡一览", 480, 40), ("正在进行数据连接", 830, 35),
                        ("活动关卡H-3", 112, 158), ("3/3", 471, 184))
        settled = frame(("关卡一览", 480, 40), ("活动关卡H-3", 112, 158),
                        ("1/3", 471, 184), ("18", 319, 402), ("取消", 582, 480))
        clicks = self.run_replay([self.confirm(), loading, settled, frame(("活动关卡·首领", 155, 30))])
        self.assertEqual(clicks, ["挑战", "取消"])

    def test_resume_from_result_never_starts_another_sweep(self):
        result = frame(("扫荡结果", 480, 40), ("确认", 480, 480))
        settled = frame(("关卡一览", 480, 40), ("活动关卡H-3", 112, 158),
                        ("1/3", 471, 184), ("18", 319, 402), ("取消", 582, 480))
        clicks = self.run_replay([result, settled, frame(("活动关卡·首领", 155, 30))])
        self.assertEqual(clicks, ["确认", "取消"])

    def test_wrong_stage_or_cost_is_rejected_before_click(self):
        for name, cost in (("活动关卡N-3", "40"), ("活动关卡H-3", "60")):
            with self.subTest(name=name, cost=cost), self.assertRaisesRegex(EventUIError, "计划不一致"):
                self.run_replay([self.confirm(name, cost)])


class HardBulkTests(TestCase):
    @staticmethod
    def bulk(counts=(3, 3, 3), insufficient=False):
        items = [("关卡一览", 480, 40), ("全部勾选", 850, 110),
                 ("3", 808, 416), ("一键扫荡", 810, 480), ("取消", 585, 480)]
        for stage, y, count in zip((3, 2, 1), (158, 222, 286), counts):
            items += [(f"活动关卡H-{stage}", 112, y), (f"{count}/3", 470, y+26)]
        if insufficient:
            items.append(("体力不足", 105, 474))
        s = frame(*items)
        s.blue_button = lambda button: True
        return s

    @staticmethod
    def preview(plan, spend=None):
        items = [("一键扫荡确认", 480, 40), (str(spend if spend is not None else sum(plan.values())*20), 245, 357),
                 ("挑战", 590, 480)]
        for (name, count), y in zip(plan.items(), (118, 184, 250)):
            items += [(name, 120, y), (str(count), 880, y+25)]
        return frame(*items)

    def runner(self, frames):
        ui = ReplayUI(frames)
        ui.expect_click = Mock()
        return SimpleNamespace(ui=ui, quests=Mock(), check_deadline=Mock(), log=Mock(), report={"pending": []})

    def test_three_stages_are_selected_and_consumed_in_one_confirmation(self):
        plan = {f"活动关卡H-{i}": 3 for i in (1, 2, 3)}
        r = self.runner([self.bulk(), self.bulk(), self.preview(plan),
                         frame(("扫荡结果", 480, 40), ("确认", 480, 480)),
                         self.bulk((0, 0, 0)), frame(("活动关卡·首领", 155, 30))])
        HardSweep(r).run()
        self.assertEqual(r.ui.clicks, [(851, 174), (851, 238), (851, 302), "一键扫荡", "挑战", "确认"])
        r.quests.assert_called_once()
        self.assertEqual(r.report["pending"], [])  # No stamina digits in any frame.

    def test_exhausted_day_exits_without_selecting_or_scrolling(self):
        r = self.runner([self.bulk((0, 0, 0)), frame(("活动关卡·首领", 155, 30))])
        self.assertTrue(HardSweep(r).run())
        self.assertEqual(r.ui.clicks, [])

    def test_insufficient_stamina_stops_bulk_without_single_stage_retries(self):
        r = self.runner([self.bulk(), self.bulk(insufficient=True), frame(("活动关卡·首领", 155, 30))])
        self.assertFalse(HardSweep(r).run())
        self.assertEqual(len(r.ui.clicks), 3)
        self.assertTrue(any("体力不足" in text for text in r.report["pending"]))

    def test_normal_stage_wrong_count_or_cost_never_confirms_spending(self):
        plan = {f"活动关卡H-{i}": 3 for i in (1, 2, 3)}
        wrong_stage = {**plan, "活动关卡N-10": 3}
        wrong_count = {**plan, "活动关卡H-2": 2}
        for actual, cost in ((wrong_stage, 240), (wrong_count, 160), (plan, 200)):
            r = self.runner([self.preview(actual, cost)])
            with self.assertRaisesRegex(EventUIError, "未确认消费"):
                HardSweep(r).settle(plan)
            self.assertEqual(r.ui.clicks, [])

    def test_mixed_remaining_attempts_follow_exact_preview_and_settlement(self):
        plan = {"活动关卡H-1": 1, "活动关卡H-2": 2, "活动关卡H-3": 3}
        preview = self.preview(plan)
        r = self.runner([preview, preview, self.bulk((0, 0, 0)), frame(("活动关卡·首领", 155, 30))])
        with patch("pcrscript.tasks.event_sweep.time.sleep"):
            HardSweep(r).settle(plan)
        self.assertEqual(r.ui.clicks, ["挑战"])

    def test_stale_remaining_counts_never_trigger_another_consumption(self):
        plan = {f"活动关卡H-{i}": 3 for i in (1, 2, 3)}
        r = self.runner([self.preview(plan), *[self.bulk() for _ in range(39)]])
        with patch("pcrscript.tasks.event_sweep.time.sleep"), self.assertRaisesRegex(EventUIError, "停止重复消费"):
            HardSweep(r).settle(plan)
        self.assertEqual(r.ui.clicks, ["挑战"])

    def test_delayed_counters_and_receipt_over_old_list_are_reconciled_without_resubmission(self):
        plan = {f"活动关卡H-{i}": 3 for i in (1, 2, 3)}
        receipt = self.bulk()
        receipt.items.extend(frame(("扫荡结果", 480, 175), ("确认", 480, 400)).items)
        for intervening, expected in (([self.bulk(), self.bulk()], ["挑战"]),
                                      ([receipt, self.bulk()], ["挑战", "确认"])):
            with self.subTest(receipt=receipt in intervening):
                r = self.runner([self.preview(plan), *intervening, self.bulk((0, 0, 0)),
                                 frame(("活动关卡·首领", 155, 30))])
                with patch("pcrscript.tasks.event_sweep.time.sleep"):
                    HardSweep(r).settle(plan)
                self.assertEqual(r.ui.clicks, expected)
                self.assertEqual(r.report["pending"], [])

    def test_story_selector_exit_requires_page_evidence_and_rejects_foreground_modals(self):
        from pcrscript.game_ui.event_layout import navigation_exit
        observed = self.bulk()
        self.assertIsNone(navigation_exit(observed))
        observed.items.extend(frame(("1个关卡的使用券张数", 600, 415)).items)
        self.assertEqual(navigation_exit(observed).text, "取消")
        for title in ("一键扫荡确认", "扫荡券确认", "扫荡结果", "获得道具"):
            with self.subTest(title=title):
                overlay = self.bulk()
                overlay.items.extend(frame(("1个关卡的使用券张数", 600, 415), (title, 480, 175)).items)
                self.assertIsNone(navigation_exit(overlay))


class StrategyTests(TestCase):
    def test_unknown_build_and_missing_unique_are_rejected(self):
        need = MemberRequirement("怜（新年）", 352, 38, 6, unique=True, skill_level=352)
        self.assertGreaterEqual(len(readiness(need, CharacterStatus(need.name))), 5)
        actual = CharacterStatus(need.name, 352, 38, 6, True, False, 352, identity_verified=True)
        self.assertEqual(readiness(need, actual), [])
        actual.unique = False
        self.assertTrue(any("专武1开启状态不符" in reason for reason in readiness(need, actual)))

    def test_six_star_and_both_unique_switches_are_exact_requirements(self):
        need = MemberRequirement("角色", 352, 38, 5)
        actual = CharacterStatus("角色", 352, 38, 5, False, False, 352, identity_verified=True)
        self.assertEqual(readiness(need, actual), [])
        for key, value in (("stars", 6), ("unique", True), ("unique2", True), ("unique2", None)):
            with self.subTest(key=key, value=value):
                changed = CharacterStatus(**{**vars(actual), key: value})
                self.assertTrue(readiness(need, changed))

    def test_source_rank_and_stars_are_exact_unless_marked_as_minimum(self):
        need = MemberRequirement("角色", 100, 30, 3)
        actual = CharacterStatus("角色", 110, 38, 5, False, False, 110, identity_verified=True)
        self.assertEqual(readiness(need, actual), ["装备Rank 38 / 必须为 30", "星级 5 / 必须为 3"])
        need.exact_rank = False
        need.exact_stars = False
        self.assertEqual(readiness(need, actual), [])

    def test_variant_is_not_interchangeable(self):
        self.assertTrue(readiness(MemberRequirement("怜（新年）", 1, 1, 1), CharacterStatus("怜", 352, 38, 6)))

    def test_unknown_event_never_reuses_party(self):
        # Synthetic schema fixture, independent of private runtime caches.
        with TemporaryDirectory() as root:
            path = Path(root)/'teams.json'
            self.assertEqual(load_parties(path, '测试活动', 'special_plus', 1), [])
            path.write_text(json.dumps({'events':[{'match':'测试活动','special_plus':[{
                'name':'测试队伍','source':'https://example.invalid/strategy','modes':[1],
                'members':[{'name':f'测试角色{i}','level':1,'rank':1,'stars':1,
                            'unique':False,'unique2':False} for i in range(5)]
            }]}]}),encoding='utf-8')
            self.assertEqual(load_parties(path, '另外一期活动', 'special_plus', 1), [])
            self.assertEqual(load_parties(path, '测试活动', 'special_plus', 2), [])
            parties = load_parties(path, '测试活动', 'special_plus', 1)
            self.assertTrue(parties)
            self.assertTrue(all(len(p.members) == 5 and p.source.startswith('https://') for p in parties))
        self.assertIsNone(MemberRequirement("synthetic", 1, 1, 1).unique_level)

    def test_stale_calendar_preserves_daily_and_first_clear_arguments(self):
        for cls in (CampaignClean, ClearCampaignFirstTime):
            self.assertEqual(cls.valid(SimpleNamespace(hatsune=None), [True, False]), (cls, [True, False]))


class AvatarTests(TestCase):
    def test_scrollbar_thumb_tolerates_touch_sparkles_and_rejects_stray_pixels(self):
        s = frame(('角色详情', 480, 42))
        colour = cv.cvtColor(np.uint8([[[105, 160, 240]]]), cv.COLOR_HSV2BGR)[0, 0]
        s.image[200:295, 903:912] = colour
        s.image[250:253, 903:912] = 0
        s.image[390:392, 903:912] = colour
        self.assertEqual(EventUI.scrollbar_bounds(s, (903, 190, 912, 414)), (200, 294))

    def test_scrollbar_fallback_requires_observed_movement_and_stops_at_the_end(self):
        roi = (903,190,912,414)
        def bar(top):
            screen = frame(('角色详情',480,42))
            screen.image[top:top+60,903:912] = cv.cvtColor(
                np.full((60,9,3),(105,160,240),np.uint8),cv.COLOR_HSV2BGR)
            return screen
        initial, advanced, bottom = bar(190), bar(250), bar(354)
        driver = Mock(supports_scrollbar_fallback=True)
        ui = EventUI(driver)
        ui.width, ui.height = 960,540
        ui.capture = Mock(side_effect=[initial,initial,advanced])
        with patch('pcrscript.game_ui.screen.time.monotonic', side_effect=[0,0,1,4,5,5]), \
                patch('pcrscript.game_ui.screen.time.sleep'):
            self.assertTrue(ui.scrollbar(initial,roi,1))
        self.assertTrue(driver.swipe.call_args.kwargs['fallback'])
        self.assertFalse(ui.scrollbar(bottom,roi,1))
        self.assertEqual(driver.swipe.call_count,2)
        ui.capture = Mock(return_value=advanced)
        with patch('pcrscript.game_ui.screen.time.monotonic', return_value=0), \
                patch('pcrscript.game_ui.screen.time.sleep'):
            self.assertTrue(ui.scrollbar(initial,roi,1))
        self.assertEqual(driver.swipe.call_count,3)
        self.assertFalse(driver.swipe.call_args.kwargs.get('fallback',False))
        driver.reset_mock()
        ui.capture = Mock(side_effect=[initial,initial,initial,advanced])
        with patch('pcrscript.game_ui.screen.time.monotonic', side_effect=[0,0,4,5,5,14,15,15]), \
                patch('pcrscript.game_ui.screen.time.sleep'):
            self.assertTrue(ui.scrollbar(initial,roi,1))
        self.assertEqual(driver.swipe.call_count,3)
        self.assertEqual([bool(call.kwargs.get('fallback')) for call in driver.swipe.call_args_list],
                         [False,True,False])

    def test_skill_audit_waits_for_tab_and_reads_both_ordinary_skills(self):
        detail = frame(('角色详情',480,42), ('合成角色',540,80), ('355',560,115),
                       ('38',790,115), ('技能',704,150), ('生命值',600,260))
        first = frame(('连结爆发',650,190), ('合成爆发',650,220), ('等级',815,220),
                      ('355',870,220), ('技能',638,312), ('误识的短标题',650,340), ('等级',815,340), ('355',870,340))
        second = frame(('技能',650,190), ('合成技能二',650,220), ('等级',815,220),
                       ('355',870,220), ('合成强化',650,340), ('等级',815,340), ('355',870,340))
        with TemporaryDirectory() as root:
            formation = EventFormation.__new__(EventFormation)
            formation.ui = Mock(output=Path(root))
            formation.ui.capture.side_effect = [detail, first, first, first, second, second]
            formation.ui.save.return_value = Path(root)/'evidence.png'
            formation.ui.read_region.return_value = frame(('合成技能一',650,340))
            formation.avatars = Mock(query=Mock(return_value=['合成角色']))
            formation.badges = Mock(observe=Mock(return_value=((True,False), first)))
            formation.observed = {}
            def wait(predicate, description, **kwargs):
                if description == '角色技能列表':
                    self.assertFalse(predicate(detail))
                    self.assertTrue(predicate(first))
                    return first
                screen = detail if description == '角色详情' else frame(('队伍编组',480,42))
                self.assertTrue(predicate(screen))
                return screen
            formation.ui.wait.side_effect = wait
            with patch('pcrscript.tasks.event_formation.count_stars', return_value=5), \
                    patch('pcrscript.tasks.event_formation.skill_names', return_value={
                        'main_skill_1':'合成技能一','main_skill_2':'合成技能二'}):
                actual = formation.inspect((96,452), rectangle=(48,405,96,96), expected_name='合成角色')
            self.assertTrue(actual.identity_verified)
            self.assertEqual(actual.skill_level, 355)
            self.assertEqual([call.args[2] for call in formation.ui.scrollbar.call_args_list], [-1,1])
            self.assertEqual(formation.ui.scrollbar.call_args.kwargs,
                             dict(content_distance=130,content_roi=(485,175,900,438)))
            formation.ui.read_region.assert_called_once_with(first,(570,322,785,358),classify=False)

    def test_skill_scroll_near_bottom_has_enough_travel_and_confirms_true_end(self):
        roi=(903,190,912,424)
        initial=frame(('角色详情',480,42),('合成技能甲',650,225))
        after=frame(('角色详情',480,42),('合成技能乙',650,225))
        colour=cv.cvtColor(np.uint8([[[105,160,240]]]),cv.COLOR_HSV2BGR)[0,0]
        initial.image[334:408,903:912]=colour
        after.image[350:424,903:912]=colour
        driver=Mock(supports_scrollbar_fallback=True)
        ui=EventUI(driver);ui.width,ui.height=960,540;ui.capture=Mock(return_value=after)
        with patch('pcrscript.game_ui.screen.time.monotonic',return_value=0), \
             patch('pcrscript.game_ui.screen.time.sleep'):
            self.assertTrue(ui.scrollbar(initial,roi,1))
        start,end,_=driver.swipe.call_args.args
        self.assertGreater(end[1]-start[1],40)
        self.assertFalse(ui.scrollbar(after,roi,1))
        self.assertEqual(driver.swipe.call_count,1)

    def test_recollection_known_avatar_still_requires_a_current_skill_audit(self):
        from pcrscript.tasks.recollection_strategy import RecollectionFormation
        detail=frame(('角色详情',480,42),('合成角色',540,80),('355',560,115),('38',790,115),('技能',704,150))
        skills=frame(('连结爆发',650,180),('合成爆发',650,205),('等级',815,205),('355',870,205),
                     ('技能',638,265),('合成技能一',650,290),('等级',815,290),('355',870,290),
                     ('技能',638,350),('合成技能二',650,375),('等级',815,375),('355',870,375))
        with TemporaryDirectory() as root:
            formation=RecollectionFormation.__new__(RecollectionFormation)
            formation.observed={};formation.unreleased={}
            formation.ui=Mock(output=Path(root),capture=Mock(side_effect=[detail,skills,skills,skills]))
            formation.ui.save.return_value=Path(root)/'evidence.png'
            formation.ui.wait.side_effect=lambda predicate,description,**kwargs: detail if description=='角色详情' else skills if description=='角色技能列表' else frame(('队伍编组',480,42))
            formation.avatars=Mock(query=Mock(return_value=['合成角色']))
            formation.badges=Mock(observe=Mock(return_value=((True,False),detail)))
            variant=dict(main_skill_1='合成技能一',main_skill_2='合成技能二')
            with patch('pcrscript.tasks.event_formation.count_stars',return_value=5), \
                 patch('pcrscript.tasks.event_formation.skill_names',return_value=variant), \
                 patch('pcrscript.tasks.event_strategy.costume_skills',return_value={'合成角色':variant}):
                actual=formation.inspect((96,452),rectangle=(48,405,96,96),expected_name='合成角色',verify_skills=False)
                self.assertTrue(actual.identity_verified)
                self.assertEqual(actual.skill_level,355)
                formation.ui.click.assert_called_once_with(detail.find('技能'))
                formation.ui.click.reset_mock()
                formation.ui.capture.side_effect=[detail]
                again=formation.inspect((96,452),rectangle=(48,405,96,96),expected_name='合成角色',verify_skills=False)
            self.assertEqual(again.skill_level,355)
            formation.ui.click.assert_not_called()

    def test_detail_name_hidden_by_ornament_glyph_is_reread_without_it(self):
        from pcrscript.tasks.stadium_strategy import StadiumFormation
        detail=frame(('角色详情',480,42),('371',560,115),('39',790,115),('技能',704,150))
        with TemporaryDirectory() as root:
            formation=StadiumFormation.__new__(StadiumFormation)
            formation.observed={};formation.unreleased={}
            formation.ui=Mock(output=Path(root),capture=Mock(return_value=detail))
            formation.ui.save.return_value=Path(root)/'evidence.png'
            formation.ui.wait.return_value=detail
            ornament=frame(('章',500,80)); ornament.items[0].score=.5
            formation.ui.read_region.side_effect=[ornament, frame(('合成角色',540,80))]
            formation.avatars=Mock(query=Mock(return_value=['合成角色']))
            formation.badges=Mock(observe=Mock(return_value=((True,False),detail)))
            with patch('pcrscript.tasks.event_formation.count_stars',return_value=5):
                actual=formation.inspect((96,452),rectangle=(48,405,96,96),expected_name='合成角色',verify_skills=False)
            self.assertEqual(actual.name,'合成角色')
            self.assertEqual([c.args[1] for c in formation.ui.read_region.call_args_list],
                             [(490,65,750,97),(500,65,750,97)])

    def test_stadium_known_avatar_skips_skill_page_unless_source_declares_level(self):
        from pcrscript.tasks.stadium_strategy import StadiumFormation
        detail=frame(('角色详情',480,42),('合成角色',540,80),('355',560,115),('38',790,115),('技能',704,150))
        with TemporaryDirectory() as root:
            formation=StadiumFormation.__new__(StadiumFormation)
            formation.observed={};formation.unreleased={}
            formation.ui=Mock(output=Path(root),capture=Mock(return_value=detail))
            formation.ui.save.return_value=Path(root)/'evidence.png'
            formation.ui.wait.return_value=detail
            formation.avatars=Mock(query=Mock(return_value=['合成角色']))
            formation.badges=Mock(observe=Mock(return_value=((True,False),detail)))
            with patch('pcrscript.tasks.event_formation.count_stars',return_value=5):
                actual=formation.inspect((96,452),rectangle=(48,405,96,96),expected_name='合成角色',verify_skills=False)
            self.assertTrue(actual.identity_verified)
            self.assertIsNone(actual.skill_level)
            formation.ui.click.assert_not_called()
            formation.use_current_build=True
            requirement=MemberRequirement('合成角色',None,None,None,None,None,True,None)
            self.assertNotIn('账号培养或装备未明确：skill_level',formation.member_readiness(requirement,actual))
            with patch('pcrscript.tasks.recollection_strategy.RecollectionFormation.select',return_value=(False,{})):
                formation.select(SimpleNamespace(members=[requirement]))
                self.assertFalse(formation.require_current_skills)
                formation.select(SimpleNamespace(members=[MemberRequirement('合成角色',1,1,1,skill_level=300)]))
                self.assertTrue(formation.require_current_skills)

    def test_requested_costume_cannot_relabel_another_costumes_verified_skills(self):
        detail=frame(('角色详情',480,42),('合成角色',540,80),('355',560,115),('38',790,115),('技能',704,150))
        skills=frame(('连结爆发',650,180),('合成爆发',650,205),('等级',815,205),('355',870,205),
                     ('技能',638,265),('冬日技能一',650,290),('等级',815,290),('355',870,290),
                     ('技能',638,350),('冬日技能二',650,375),('等级',815,375),('355',870,375))
        with TemporaryDirectory() as root:
            formation=EventFormation.__new__(EventFormation)
            formation.infer_costume_from_skills=True;formation.observed={}
            formation.ui=Mock(output=Path(root),capture=Mock(side_effect=[detail,skills,skills,skills]))
            formation.ui.save.return_value=Path(root)/'evidence.png'
            formation.ui.wait.side_effect=lambda predicate,description,**kwargs: detail if description=='角色详情' else skills if description=='角色技能列表' else frame(('队伍编组',480,42))
            formation.avatars=Mock(query=Mock(return_value=['合成角色(冬日)']))
            formation.badges=Mock(observe=Mock(return_value=((True,False),detail)))
            variants={'合成角色(冬日)':dict(main_skill_1='冬日技能一',main_skill_2='冬日技能二'),
                      '合成角色(夏日)':dict(main_skill_1='夏日技能一',main_skill_2='夏日技能二')}
            with patch('pcrscript.tasks.event_formation.count_stars',return_value=5), \
                 patch('pcrscript.tasks.event_formation.skill_names',return_value=variants['合成角色(夏日)']), \
                 patch('pcrscript.tasks.event_strategy.costume_skills',return_value=variants):
                actual=formation.inspect((96,452),rectangle=(48,405,96,96),expected_name='合成角色(夏日)',verify_skills=False)
            self.assertEqual(actual.name,'合成角色(冬日)')
            self.assertTrue(actual.identity_verified)
            self.assertNotIn('合成角色(夏日)',formation.observed)
            self.assertTrue(readiness(MemberRequirement('合成角色(夏日)',1,1,1),actual))

    def test_selection_waits_for_delayed_search_reset_before_reusing_cards(self):
        formation = EventFormation.__new__(EventFormation)
        formation.ui = Mock()
        formation.search_rectangles = Mock(return_value=[(60,177,100,99)])
        before = frame(('队伍编组',480,42), ('合成角色',470,135), ('合成角色',94,189))
        before.selected = 2
        unchanged = frame(('队伍编组',480,42), ('合成角色',470,135), ('合成角色',94,189))
        unchanged.selected = 3
        refreshed = frame(('队伍编组',480,42), ('用角色名搜索',470,135), ('另一个角色',94,189))
        refreshed.selected = 3
        noisy = frame(('队伍编组',480,42), ('用角色名搜索',470,135))
        noisy.selected = 3
        formation.occupied_slots = lambda screen: [None]*screen.selected
        formation.ui.capture.return_value = before
        decisions = []
        def wait(predicate, *args, **kwargs):
            for screen in (before, unchanged, refreshed, noisy):
                decisions.append(predicate(screen))
                if decisions[-1]:
                    return screen
            self.fail('selection never stabilized')
        formation.ui.wait.side_effect = wait
        formation.select_card((110,226))
        self.assertEqual(decisions, [False, False, False, True])
        formation.ui.click.assert_called_once_with((110,226))

    def test_search_submits_observed_android_edit_overlay_before_defocusing(self):
        formation = EventFormation.__new__(EventFormation)
        formation.ui = Mock()
        formation.requires_declared_build = False
        formation.occupied_slots = Mock(return_value=[])
        formation.search_rectangles = Mock(return_value=[(60,177,100,99)])
        actual = SimpleNamespace(name='合成角色', identity_verified=True)
        formation.avatars = Mock(query=Mock(return_value=[actual.name]))
        formation.inspect = Mock(return_value=actual)
        formation.inspect_current = Mock(return_value=[actual])
        formation.member_readiness = Mock(return_value=[])
        state = {'queued': False, 'committed': False}
        def capture(**kwargs):
            items = [('队伍编组',480,42), ('重置',690,135),
                     ('合成角色' if state['committed'] else '用角色名搜索',470,135)]
            if state['queued'] and not state['committed']:
                items.extend([('合成角色',65,488), ('确定',878,488)])
            return frame(*items)
        def click(position, **kwargs):
            if hasattr(position, 'text') and position.text == '确定':
                state['committed'] = True
            if position == formation.defocus:
                self.assertTrue(state['committed'])
        formation.ui.capture.side_effect = capture
        formation.ui.driver.input.side_effect = lambda value: state.update(queued=True)
        formation.ui.click.side_effect = click
        with patch('pcrscript.tasks.event_formation.time.sleep'):
            ready, _ = formation.select(SimpleNamespace(members=[SimpleNamespace(name=actual.name)]))
        self.assertTrue(ready)
        formation.ui.driver.input.assert_called_once_with(actual.name)

    def test_search_overlay_confirmation_requires_exact_term_and_formation(self):
        screen = frame(('队伍编组',480,42), ('合成角色',60,488), ('确定',878,488))
        self.assertIsNotNone(search_input_confirmation('合成角色', screen))
        self.assertIsNone(search_input_confirmation('其他角色', screen))
        self.assertIsNone(search_input_confirmation('合成角色',
            frame(('合成角色',60,488), ('确定',878,488))))
        self.assertIsNone(search_input_confirmation('合成角色',
            frame(('队伍编组',480,42), ('合成角色',470,135), ('确定',878,488))))

    def test_consecutive_outfits_reuse_a_confirmed_query_and_audit_each_identity(self):
        formation = EventFormation.__new__(EventFormation)
        formation.ui = Mock()
        formation.requires_declared_build = False
        formation.occupied_slots = Mock(return_value=[])
        formation.search_rectangles = Mock(return_value=[(60,177,100,99), (170,177,100,99)])
        names = ['合成角色(夏日)', '合成角色(冬日)']
        formation.avatars = Mock(query=Mock(return_value=names))
        observed = [SimpleNamespace(name=n, identity_verified=True) for n in names]
        formation.inspect = Mock(side_effect=lambda *a, expected_name, **k:
                                 next(m for m in observed if m.name == expected_name))
        formation.inspect_current = Mock(return_value=observed)
        formation.member_readiness = Mock(return_value=[])
        entered = ''
        def input_text(text):
            nonlocal entered
            if entered == text:
                raise AssertionError('identical text must not be sent twice')
            entered = text
        formation.ui.driver.input.side_effect = input_text
        formation.ui.capture.side_effect = lambda **k: frame(('队伍编组',480,42),
            ('重置',690,135), (entered or '用角色名搜索',470,135))
        with patch('pcrscript.tasks.event_formation.time.sleep'):
            ready, details = formation.select(SimpleNamespace(members=[SimpleNamespace(name=n) for n in names]))
        self.assertTrue(ready)
        self.assertEqual(details['order'], names)
        self.assertEqual([c.kwargs['expected_name'] for c in formation.inspect.call_args_list], names)
        formation.ui.driver.input.assert_called_once_with('合成角色')

    def test_member_read_earlier_this_run_is_reused_when_portrait_matches(self):
        formation = EventFormation.__new__(EventFormation)
        formation.ui = Mock()
        formation.requires_declared_build = False
        formation.occupied_slots = Mock(return_value=[])
        formation.search_rectangles = Mock(return_value=[(60,177,100,99), (170,177,100,99)])
        names = ['合成角色(夏日)', '合成角色(冬日)']
        formation.avatars = Mock(query=Mock(return_value=names))
        known = SimpleNamespace(name=names[0], identity_verified=True, observed_at=__import__('time').time())
        stale = SimpleNamespace(name=names[1], identity_verified=True, observed_at=0)
        formation.observed = {names[0]: known, names[1]: stale}
        fresh = SimpleNamespace(name=names[1], identity_verified=True)
        formation.inspect = Mock(return_value=fresh)
        formation.inspect_current = Mock(return_value=[known, fresh])
        formation.member_readiness = Mock(return_value=[])
        entered = ''
        def input_text(text):
            nonlocal entered
            entered = text
        formation.ui.driver.input.side_effect = input_text
        formation.ui.capture.side_effect = lambda **k: frame(('队伍编组',480,42),
            ('重置',690,135), (entered or '用角色名搜索',470,135))
        with patch('pcrscript.tasks.event_formation.time.sleep'):
            ready, _ = formation.select(SimpleNamespace(members=[SimpleNamespace(name=n) for n in names]))
        self.assertTrue(ready)
        self.assertEqual([c.kwargs['expected_name'] for c in formation.inspect.call_args_list], [names[1]])
        self.assertIs(formation.member_readiness.call_args_list[0].args[1], known)

    def test_missing_version_is_remembered_for_later_candidate_parties(self):
        from pcrscript.tasks.strategy_trial import TrialFormation
        formation = TrialFormation.__new__(TrialFormation)
        formation.ui = Mock()
        formation.use_current_build = True
        formation.occupied_slots = Mock(return_value=[])
        formation.search_rectangles = Mock(return_value=[(60,177,100,99)])
        formation.avatars = Mock(query=Mock(return_value=['合成角色']))
        formation.observed = {}
        formation.inspect = Mock(return_value=SimpleNamespace(name='合成角色', identity_verified=True))
        formation.member_readiness = Mock(return_value=[])
        formation.ui.capture.side_effect = lambda **k: frame(('队伍编组',480,42), ('重置',690,135), ('合成角色',470,135))
        members = [SimpleNamespace(name='合成角色(礼服)'), SimpleNamespace(name='其他角色')]
        with patch('pcrscript.tasks.event_formation.time.sleep'):
            ready, details = EventFormation.select(formation, SimpleNamespace(members=members))
        self.assertFalse(ready)
        self.assertEqual([f['character'] for f in details['unready']], ['合成角色(礼服)'])
        self.assertIn('合成角色(礼服)', formation.unowned)
        searches = formation.ui.driver.input.call_count
        inspections = formation.inspect.call_count
        ready, details = EventFormation.select(formation, SimpleNamespace(members=members))
        self.assertFalse(ready)
        self.assertIn('本次运行已确认', details['unready'][0]['reasons'][0])
        self.assertEqual((formation.ui.driver.input.call_count, formation.inspect.call_count), (searches, inspections))

    def test_partial_source_selection_never_opens_empty_member_slots(self):
        formation = EventFormation.__new__(EventFormation)
        current = frame(('队伍编组',480,42), ('重置',690,135))
        formation.ui = Mock(capture=Mock(return_value=current), wait=Mock(return_value=current))
        formation.requires_declared_build = False
        formation.search_rectangles = Mock(return_value=[(60,177,100,99)])
        formation.avatars = Mock(query=Mock(return_value=[None]))
        selected, inspected = [], []
        formation.occupied_slots = lambda s: formation.slots[-len(selected):] if selected else []
        def inspect(pos, **kwargs):
            if pos in formation.slots:
                occupied = formation.occupied_slots(current)
                self.assertIn(pos, occupied, 'empty slots have no character detail')
                name = selected[occupied.index(pos)]
                inspected.append(name)
            else:
                name = kwargs['expected_name']
            return SimpleNamespace(name=name, identity_verified=True)
        formation.inspect = inspect
        formation.member_readiness = Mock(return_value=[])
        def search(ui, name, **kwargs):
            formation.select_card = lambda pos: selected.append(name)
            return current
        names = ['合成角色甲', '合成角色乙', '合成角色丙']
        with patch('pcrscript.tasks.event_formation.search_character', side_effect=search):
            ready, details = formation.select(SimpleNamespace(members=[SimpleNamespace(name=n) for n in names]))
        self.assertTrue(ready)
        self.assertEqual(details['order'], names)
        self.assertEqual(inspected, names)

    def test_search_waits_for_queued_input_before_defocusing(self):
        formation = EventFormation.__new__(EventFormation)
        formation.ui = Mock()
        formation.requires_declared_build = False
        formation.occupied_slots = Mock(return_value=[])
        formation.search_rectangles = Mock(return_value=[(60, 177, 100, 99)])
        formation.avatars = Mock()
        formation.avatars.query.return_value = ['纯']
        actual = SimpleNamespace(name='纯', identity_verified=True)
        formation.inspect = Mock(return_value=actual)
        formation.inspect_current = Mock(return_value=[actual])
        formation.member_readiness = Mock(return_value=[])
        queued = False
        polls = 0
        def input_text(text):
            nonlocal queued
            queued = True
        def capture(**kwargs):
            nonlocal polls
            polls += int(queued)
            return frame(('队伍编组', 480, 42), ('重置', 690, 135),
                         ('纯' if polls >= 3 else '用角色名搜索', 470, 135))
        def click(position, **kwargs):
            if position == formation.defocus:
                self.assertGreaterEqual(polls, 3)
        formation.ui.driver.input.side_effect = input_text
        formation.ui.capture.side_effect = capture
        formation.ui.click.side_effect = click
        with patch('pcrscript.tasks.event_formation.time.sleep'):
            ready, _ = formation.select(SimpleNamespace(members=[SimpleNamespace(name='纯')]))
        self.assertTrue(ready)
        formation.ui.driver.input.assert_called_once_with('纯')

    def test_search_observes_delayed_reset_and_new_focus_before_input(self):
        from pcrscript.game_ui.character_search import search_character
        ui=Mock()
        state=dict(query='旧查询',reset=False,polls=0,focused=False,focus_observed=False)
        def capture(**kwargs):
            if state['reset']:
                state['polls']+=1
                if state['polls']>=2:
                    state.update(query='',reset=False)
            if state['focused']:
                state['focus_observed']=True
            return frame(('队伍编组',480,42),('重置',690,135),
                         (state['query'] or '用角色名搜索',470,135))
        def click(position,**kwargs):
            if position==(691,135):state['reset']=True
            if position==(480,136):state['focused']=True
        def wait(predicate,*args,**kwargs):
            for _ in range(3):
                screen=capture()
                if predicate(screen):return screen
            self.fail('reset did not settle')
        def input_text(value):
            self.assertFalse(state['reset'])
            self.assertEqual(state['query'],'')
            self.assertTrue(state['focus_observed'])
            state['query']=value
        ui.capture.side_effect=capture;ui.click.side_effect=click
        ui.wait.side_effect=wait;ui.driver.input.side_effect=input_text
        with patch('pcrscript.game_ui.character_search.time.sleep'):
            search_character(ui,'纯')
        ui.driver.input.assert_called_once_with('纯')

    def test_native_editor_closing_before_commit_never_clicks_old_confirm(self):
        from pcrscript.game_ui.character_search import search_character
        ui = Mock()
        blank = frame(('角色一览',120,30),('重置',690,90))
        typed = frame(('角色一览',120,30),('合成角色',400,480),('确定',875,490))
        typed.image[436:540] = 255
        delivered = frame(('角色一览',120,30),('重置',690,90),('合成角色',480,90))
        ui.capture.side_effect = [blank,blank,typed,delivered,delivered,delivered]
        with patch('pcrscript.game_ui.character_search.time.sleep'):
            self.assertIs(search_character(ui,'合成角色',page='角色一览',page_area=(40,0,250,65),
                field_area=(330,65,640,110),reset=(689,90),field=(480,90),defocus=(480,115)),delivered)
        self.assertTrue(any(c.kwargs.get('ocr') is False for c in ui.capture.call_args_list))
        self.assertTrue(all(c.args[0] is not typed.items[-1] for c in ui.click.call_args_list))
        ui.driver.input.assert_called_once_with('合成角色')

    def test_unchanged_native_editor_can_be_committed(self):
        from pcrscript.game_ui.character_search import commit_native_input
        ui = Mock()
        s = frame(('合成角色',400,480),('确定',875,490))
        s.image[436:540] = 255
        ui.capture.return_value = s
        self.assertTrue(commit_native_input(ui,s,s.items[-1]))
        ui.click.assert_called_once_with(s.items[-1])

    def test_unknown_search_page_never_resets_or_inputs(self):
        from pcrscript.game_ui.character_search import search_character
        ui = Mock()
        ui.capture.return_value = frame(('主菜单',120,30))
        with self.assertRaisesRegex(EventUIError,'角色搜索前未处于'):
            search_character(ui,'合成角色')
        ui.click.assert_not_called()
        ui.driver.input.assert_not_called()

    def test_failed_background_search_resets_before_verified_roster_fallback(self):
        formation = EventFormation.__new__(EventFormation)
        formation.ui = Mock()
        formation.ui.driver.supports_unicode_input = True
        formation.ui.driver.input.side_effect = subprocess.CalledProcessError(1, 'ldconsole')
        formation.ui.capture.return_value = frame(('队伍编组', 480, 42),
                                                  ('用角色名搜索', 470, 135), ('重置', 690, 135))
        formation.occupied_slots = Mock(return_value=[])
        formation._select_by_scrolling = Mock(return_value=(False, {'missing': ['似似花']}))
        formation.requires_declared_build = False
        party = SimpleNamespace(members=[SimpleNamespace(name='似似花')])
        ready, details = formation.select(party)
        self.assertFalse(ready)
        self.assertEqual(details, {'missing': ['似似花']})
        formation._select_by_scrolling.assert_called_once_with(party)
        self.assertEqual(formation.ui.driver.input.call_count, 3)
        self.assertEqual(sum(c.args == ((691, 135),) for c in formation.ui.click.call_args_list), 4)
        predicate = formation.ui.wait.call_args.args[0]
        self.assertTrue(predicate(formation.ui.capture.return_value))
        self.assertFalse(predicate(frame(('队伍编组',480,42),('重置',690,135),('旧查询',470,135))))
        self.assertFalse(predicate(frame(('队伍编组',480,42),('重置',690,135),('确定',850,490))))

    def test_search_recovery_blocks_unknown_page_and_unobserved_reset(self):
        formation = EventFormation.__new__(EventFormation)
        formation.ui = Mock()
        for screen in (frame(('角色详情',480,42),('重置',690,135)),
                       frame(('队伍编组',480,42))):
            formation.ui.capture.return_value = screen
            with self.assertRaisesRegex(EventUIError, '未确认编队搜索栏'):
                formation._reset_search_for_scan()
        formation.ui.click.assert_not_called()

    def test_fallback_roster_scan_drags_beside_cards(self):
        formation = EventFormation.__new__(EventFormation)
        formation.ui = Mock()
        formation.ui.capture.return_value = frame(('队伍编组', 480, 42))
        formation.avatars = SimpleNamespace(names=[], query=lambda patches: [])
        formation.occupied_slots = lambda screen: []
        party = SimpleNamespace(members=[SimpleNamespace(name='目标角色')])
        ready, details = formation._select_by_scrolling(party)
        self.assertFalse(ready)
        self.assertEqual(details['missing'], ['目标角色'])
        self.assertEqual(formation.ui.swipe.call_count, 11)
        self.assertTrue(all(call.args[0][0] == call.args[1][0] == 914
                            for call in formation.ui.swipe.call_args_list))

    def test_search_card_name_recovers_from_wrong_avatar_match(self):
        card = (60, 177, 100, 99)
        screen = frame(('双人角色', 94, 189), ('别的角色', 420, 189))
        self.assertTrue(EventFormation.search_identity_candidate(
            screen, card, '错误头像标签', '双人角色'))
        self.assertFalse(EventFormation.search_identity_candidate(
            screen, card, '错误头像标签', '别的角色'))
        self.assertTrue(EventFormation.search_identity_candidate(
            screen, card, '涅妃＝涅菈', '涅妃=涅菈'))
        shared_name = frame(('合成角色', 94, 189))
        self.assertTrue(EventFormation.search_identity_candidate(
            shared_name, card, '合成角色(夏日)', '合成角色(冬日)'))
        self.assertFalse(EventFormation.search_identity_candidate(
            shared_name, card, '合成角色(夏日)', '其他角色(冬日)'))

    def test_confirmed_empty_search_uses_bounded_prefixes_as_candidates_only(self):
        from pcrscript.game_ui.character_search import search_character_candidates
        empty=frame(('未搜索到该角色。',500,305))
        found=frame(('合成候选',350,230))
        options=dict(field_area=(300,180,640,235))
        with patch('pcrscript.game_ui.character_search.search_character',side_effect=[empty,found]) as search:
            self.assertIs(search_character_candidates('ui','合成姓名(夏日)',**options),found)
            self.assertEqual([c.args[1] for c in search.call_args_list],['合成姓名(夏日)','合成姓'])
            self.assertTrue(all(c.kwargs==options for c in search.call_args_list))
        with patch('pcrscript.game_ui.character_search.search_character',return_value=empty) as search:
            self.assertIs(search_character_candidates('ui','合成姓名(夏日)',**options),empty)
            self.assertEqual([c.args[1] for c in search.call_args_list],['合成姓名(夏日)','合成姓','合'])

    def test_shorter_search_needs_confirmed_empty_result_and_never_masks_input_failure(self):
        from pcrscript.game_ui.character_search import search_character_candidates
        found=frame(('合成角色',350,230))
        weak=EventScreen(found.image,[TextBox('未搜索到该角色。',.94,[[400,290],[600,290],[600,320],[400,320]])])
        for result in (found,weak,frame(('未搜索到该角色。',500,450))):
            with patch('pcrscript.game_ui.character_search.search_character',return_value=result) as search:
                self.assertIs(search_character_candidates('ui','合成角色'),result)
                search.assert_called_once()
        with patch('pcrscript.game_ui.character_search.search_character',side_effect=EventUIError('搜索词未确认写入')) as search:
            with self.assertRaisesRegex(EventUIError,'搜索词未确认写入'):
                search_character_candidates('ui','合成角色')
            search.assert_called_once()

    def test_search_field_accepts_only_observed_name_ocr_confusion(self):
        def field(text, score=.81049, x=350, y=135):
            return EventScreen(np.zeros((540, 960, 3), np.uint8), [
                TextBox(text, score, [[x-20, y-10], [x+20, y-10],
                                      [x+20, y+10], [x-20, y+10]])])
        # The saved run read 干歌 at 0.81049, below EventScreen.text's
        # general 0.82 threshold, although the input and result cards showed it.
        self.assertEqual(field('干歌').text((300, 110, 640, 165)), '')
        self.assertTrue(search_text_confirmed('千歌', field('干歌')))
        self.assertTrue(search_text_confirmed('千爱瑠', field('干爱瑠')))
        self.assertTrue(search_text_confirmed('菈比莉斯塔', field('莅比莉斯塔'), exact=True))
        self.assertFalse(search_text_confirmed('菈比莉斯塔', field('莉比莉斯塔'), exact=True))
        self.assertFalse(search_text_confirmed('千歌', field('干爱瑠')))
        self.assertFalse(search_text_confirmed('怜', field('干歌')))
        self.assertFalse(search_text_confirmed('千歌', field('干歌', score=.7)))
        self.assertFalse(search_text_confirmed('千歌', field('干歌', x=75, y=190)))

    def test_one_misread_field_glyph_is_confirmed_by_exact_result_card(self):
        # A field glyph read as an unrelated character needs the result card.
        live = frame(('队伍编组', 434, 40), ('薇奥莉持', 380, 135), ('重置', 692, 135), ('薇奥莉特', 95, 189))
        self.assertTrue(search_text_confirmed('薇奥莉特', live, exact=True))
        no_card = frame(('队伍编组', 434, 40), ('薇奥莉持', 380, 135))
        self.assertFalse(search_text_confirmed('薇奥莉特', no_card, exact=True))
        two_off = frame(('薇奥荊待', 380, 135), ('薇奥莉特', 95, 189))
        self.assertFalse(search_text_confirmed('薇奥莉特', two_off, exact=True))
        member_slot = frame(('薇奥莉持', 380, 135), ('薇奥莉特', 158, 406))
        self.assertFalse(search_text_confirmed('薇奥莉特', member_slot, exact=True))

    def test_traditional_field_glyph_confirms_without_a_named_card(self):
        # Live 2026-12-10: field and edit strip 薇奧莉特 (0.88); the result card
        # shows only 未编组, so a card cannot prove the query.
        field_only = frame(('队伍编组', 479, 42), ('薇奧莉特', 368, 139), ('未编组', 109, 294))
        self.assertTrue(search_text_confirmed('薇奥莉特', field_only, exact=True))
        strip = frame(('队伍编组', 479, 42), ('薇奧莉特', 70, 487), ('确定', 878, 487))
        self.assertEqual(search_input_confirmation('薇奥莉特', strip).text, '确定')

    def test_event_bonus_arrows_do_not_hide_cards(self):
        for number, count in ((0, 1), (2, 6)):
            image = np.zeros((540, 960, 3), np.uint8)
            image[170:285, 40:905] = cv.imread(str(FIXTURES/f"search_{number}_crop.png"))
            self.assertEqual(len(search_card_rectangles(image)), count)

    def test_formation_scan_recovers_occupied_cards_with_broken_outlines(self):
        image=np.full((540,960,3),230,np.uint8)
        image[194:263,707:781]=(180,40,80)
        anchors=[(58,176,103,103),(269,176,103,103),(58,178,98,99)]
        with patch('pcrscript.game_ui.avatars.card_rectangles',return_value=anchors):
            result=candidate_card_rectangles(image)
        self.assertIn((695,178,100,99),result)
        self.assertTrue(all(r in result for r in anchors))
        self.assertEqual(sum(r==(695,178,100,99) for r in result),1)
        with patch('pcrscript.game_ui.avatars.card_rectangles',return_value=[]):
            self.assertEqual(candidate_card_rectangles(image),[])

    def test_incremental_identity_and_unknown_rejection(self):
        rng = np.random.default_rng(3)
        pictures = [rng.integers(0, 256, (64, 64, 3), dtype=np.uint8) for _ in range(3)]
        with TemporaryDirectory() as folder:
            index = AvatarIndex(folder)
            index.add("角色A", pictures[0])
            index.add("角色A（新年）", pictures[1])
            self.assertEqual(index.query(pictures), ["角色A", "角色A（新年）", None])
            index.add("新增角色", pictures[2])
            reloaded = AvatarIndex(folder)
            self.assertEqual(reloaded.query(pictures)[2], "新增角色")


class WorkflowTests(TestCase):
    def test_entry_cancels_recollection_catalogue_with_its_own_layout(self):
        from recollection_fixtures import sweep_selector
        runner = CampaignClean.__new__(CampaignClean)
        runner.check_deadline = Mock()
        runner.ui = ReplayUI([sweep_selector(True), sweep_selector(),
                             frame(('冒险', 538, 526)),
                             frame(('主线关卡', 610, 200), ('剧情活动', 240, 330)),
                             frame(('活动关卡·首领', 150, 30))])
        self.assertTrue(runner.enter())
        self.assertEqual(runner.ui.clicks, ['取消', '取消', '冒险', '剧情活动'])

    def test_daily_entry_leaves_maze_selection_before_story_navigation(self):
        from dawn_labyrinth_fixtures import catalogue, guild, home
        maze_home = home()
        maze_home.items.extend(frame(('冒险', 538, 526)).items)
        ready = frame(('活动关卡·首领', 150, 30))
        runner = CampaignClean.__new__(CampaignClean)
        runner.check_deadline = Mock()
        runner.ui = ReplayUI([catalogue(), guild(), maze_home,
                             frame(('主线关卡', 610, 200), ('剧情活动', 240, 330)), ready])
        self.assertTrue(runner.enter())
        self.assertEqual(runner.ui.clicks, ['取消', (30, 30), '冒险', '剧情活动'])

    def test_cleared_story_memoir_and_mission_entries_never_open_pages(self):
        r = CampaignClean.__new__(CampaignClean)
        s = fixture("event_home")
        for name, (x1, y1, x2, y2) in (("stories", (692, 355, 738, 402)),
                                      ("memoirs", (78, 253, 120, 301)), ("missions", (787, 3, 832, 45))):
            s.image[y1:y2, x1:x2] = cv.imread(str(FIXTURES/f"{name}_clear.png"))
        r.home = Mock(return_value=s)
        r.log = Mock()
        r.ui = Mock()
        r.stories()
        r.memoirs()
        r.missions()
        r.ui.click.assert_not_called()
        r.ui.wait.assert_not_called()
        r.ui.swipe.assert_not_called()

    def test_zero_tickets_on_home_never_opens_exchange(self):
        r = CampaignClean.__new__(CampaignClean)
        r.home = Mock(return_value=frame(("0", 295, 357)))
        r.ui = Mock()
        r.log = Mock()
        r.exchange()
        r.ui.click.assert_not_called()

    def test_exchange_closes_untitled_item_receipt_with_misread_page_title(self):
        # Live 2026-12-10: after 一键交换完毕 an item list opens with only
        # 获得的报酬将会直接增加到持有道具中; OCR read the page title 报酬党换.
        r = CampaignClean.__new__(CampaignClean)
        r.check_deadline = Mock()
        r.log = Mock()
        r.entry_dialog = Mock(return_value=False)
        r.home = Mock(return_value=frame(("155", 295, 357), ("报酬兑换", 265, 380)))
        page = lambda n: frame(("报酬兑换", 120, 30), ("一键交换", 825, 365), (f"消耗{n}张", 825, 400),
                               ("奖励券", 775, 444), (str(n), 910, 444))
        done = frame(("一键交换完毕", 480, 147), ("确认", 480, 430))
        items = frame(("报酬党换", 110, 30), ("宝石x25", 220, 124),
                      ("获得的报酬将会直接增加到持有道具中。", 475, 385), ("确认", 479, 427))
        r.ui = ReplayUI([page(155), page(155), done, items, page(0)])
        r.ui.expect_click = lambda pattern, roi, exact=False: r.ui.clicks.append(pattern)
        r.exchange()
        self.assertEqual(r.ui.clicks, ["报酬兑换", "一键交换", "确认|确定|关闭", "确认|确定|关闭"])

    def test_main_quest_map_returns_to_adventure_before_checking_event(self):
        r = CampaignClean.__new__(CampaignClean)
        r.check_deadline = Mock()
        r.log = Mock()
        r.ui = ReplayUI([frame(("主线关卡", 110, 30)),
                         frame(("主线关卡", 700, 240), ("剧情活动", 411, 420)),
                         fixture("event_home")])
        self.assertTrue(r.enter())
        self.assertEqual(r.ui.clicks, [(32, 30), "剧情活动"])

    def test_new_event_data_download_is_confirmed_only_without_voice_choice(self):
        base = (('数据下载', 480, 147), ('即将下载新增数据。', 480, 248), ('(19.86 MB)', 480, 270),
                ('取消', 370, 371), ('确认', 589, 371))
        prompt = synthetic_screen(*base, blue=('确认',))
        self.assertEqual(data_download_confirm(prompt).center, (589, 371))
        self.assertIsNone(data_download_confirm(synthetic_screen(*base)))
        self.assertIsNone(data_download_confirm(
            synthetic_screen(*base, ('是否播放语音？', 480, 300), blue=('确认',))))
        self.assertIsNone(data_download_confirm(
            synthetic_screen(('购买体力', 480, 147), *base[1:], blue=('确认',))))
        r = object.__new__(CampaignClean)
        r.ui = Mock()
        self.assertTrue(r.entry_dialog(prompt))
        self.assertEqual(r.ui.click.call_args.args[0].center, (589, 371))

    def test_daily_login_receipt_is_closed_before_enter_or_home(self):
        for method in ("enter", "home"):
            with self.subTest(method=method):
                r = CampaignClean.__new__(CampaignClean)
                r.check_deadline = Mock()
                r.log = Mock()
                receipt = fixture("event_login_reward")
                # OCR may also see labels behind the modal. Its close action
                # must take priority over accepting that background as home.
                receipt.items.extend(fixture("event_home").items)
                r.ui = ReplayUI([receipt, fixture("event_home"), fixture("event_home")])
                self.assertTrue(getattr(r, method)())
                self.assertEqual(r.ui.clicks, ["关闭"])

    def test_login_handler_does_not_accept_unrelated_dialogs(self):
        r = CampaignClean.__new__(CampaignClean)
        r.ui = ReplayUI([])
        self.assertFalse(r.entry_dialog(frame(("购买体力", 480, 148), ("关闭", 480, 372))))
        self.assertEqual(r.ui.clicks, [])

    def test_story_boss_unlock_receipt_is_closed_without_challenging(self):
        r = CampaignClean.__new__(CampaignClean)
        r.ui = Mock()
        receipt = frame(('解锁首领战', 480, 148), ('首领战（剧本模式）', 500, 260),
                        ('已解锁。', 455, 280), ('关闭', 480, 372))
        self.assertTrue(r.entry_dialog(receipt))
        r.ui.expect_click.assert_called_once_with('关闭', (350, 340, 615, 410), exact=True)
        r.ui.click.assert_not_called()
        r.ui.reset_mock()
        self.assertFalse(r.entry_dialog(frame(('解锁首领战', 480, 148), ('是否解锁？', 480, 280))))
        r.ui.expect_click.assert_not_called()

    def test_branched_story_list_can_return_home_but_not_through_unlock_modal(self):
        from pcrscript.game_ui.event_layout import navigation_exit
        listing = frame(('活动剧情', 110, 30), ('第6话', 60, 135), ('新内容', 170, 85))
        self.assertEqual(navigation_exit(listing), (32, 30))
        listing.items.extend(frame(('解锁首领战', 480, 148), ('关闭', 480, 372)).items)
        self.assertIsNone(navigation_exit(listing))
        preview = frame(('自动推进设定', 480, 42), ('取消', 260, 480), ('不回复直接开始', 480, 480), ('回复', 700, 480))
        self.assertEqual(navigation_exit(preview).text, '取消')
        self.assertIsNone(navigation_exit(frame(('自动推进设定', 480, 42), ('回复', 700, 480))))
        right_cards = frame(('活动剧情', 110, 30), ('终章', 526, 169), ('第6话', 526, 330))
        self.assertEqual(navigation_exit(right_cards), (32, 30))
        right_cards.items.extend(frame(('报酬确认', 480, 88), ('关闭', 480, 434)).items)
        self.assertIsNone(navigation_exit(right_cards))

    def test_entry_cancels_leftover_auto_advance_preview(self):
        r = CampaignClean.__new__(CampaignClean)
        r.check_deadline = Mock()
        r.entry_dialog = Mock(return_value=False)
        r.story_dialog = Mock(return_value=False)
        preview = frame(('自动推进设定', 480, 42), ('取消', 260, 480), ('不回复直接开始', 480, 480), ('回复', 700, 480))
        quests = frame(('活动关卡·首领', 150, 30), ('活动关卡N-1', 700, 220))
        detail = frame(('活动关卡N-1', 57, 45), ('自动推进下一个关卡！', 688, 293), ('取消', 642, 455), ('挑战', 814, 455))
        quests = frame(('活动关卡·首领', 150, 30), ('活动关卡N-1', 700, 220))
        r.ui = ReplayUI([preview, detail, quests])
        with patch.object(EventScreen, 'event_quests', property(lambda s: bool(s.find('活动关卡·首领')))):
            self.assertTrue(r.enter())
        self.assertEqual(r.ui.clicks, ['取消', '取消'])

    def test_quest_tab_is_reselected_when_entry_tutorial_switches_to_bosses(self):
        r = CampaignClean.__new__(CampaignClean)
        boss = frame(('活动关卡·首领', 150, 30), ('活动关卡', 575, 76),
                     ('首领战', 825, 76), ('剧本模式', 825, 233))
        levels = frame(('活动关卡·首领', 150, 30), ('活动关卡N-1', 700, 220))
        r.entry_dialog = Mock(return_value=False)
        r.ui = Mock(capture=Mock(return_value=boss))
        def wait(predicate, description):
            self.assertFalse(predicate(boss))
            self.assertTrue(predicate(levels))
            return levels
        r.ui.wait.side_effect = wait
        self.assertIs(r.quests(), levels)
        self.assertEqual(r.ui.click.call_args.args[0].text, '活动关卡')

    def test_home_reobserves_detail_transition_before_reward_summary(self):
        r = CampaignClean.__new__(CampaignClean)
        r.check_deadline = Mock()
        r.ui = ReplayUI([frame(('活动关卡H-3', 130, 40)),
                         frame(('自动推进报酬一览', 480, 40), ('关闭', 480, 480)),
                         fixture('event_home')])
        r.ui.expect_click = lambda pattern, *a, **kw: r.ui.clicks.append(pattern)
        with patch('pcrscript.tasks.task_story_event.time.sleep'):
            self.assertTrue(r.home().event_home)
        self.assertEqual(r.ui.clicks, ['关闭'])

    def test_hard_sweep_collects_only_produced_stamina_then_rereads_plan(self):
        r = CampaignClean.__new__(CampaignClean)
        reason = '体力不足以完成困难批量扫荡，继续领奖；未购买体力'
        r.report = dict(pending=[reason])
        r.options = {}
        r.robot = Mock()
        r.ui = Mock()
        r.home = Mock()
        r.enter = Mock()
        with patch.object(HardSweep, 'run', side_effect=[False, True]) as sweep, \
                patch('pcrscript.game_ui.guild_house.collect_produced_stamina', return_value=dict(before=90, after=300)) as house, \
                patch('pcrscript.tasks.task_home.ToHomePage.run'):
            self.assertTrue(r.sweep())
        self.assertEqual(sweep.call_count, 2)
        house.assert_called_once_with(r.ui, r.home.return_value)
        self.assertEqual(r.report['pending'], [])
        self.assertEqual(r.report['house_stamina'], [dict(before=90, after=300)])

    def test_house_collection_switch_rejects_non_boolean_before_ui(self):
        with patch('pcrscript.tasks.task_story_event.EventUI') as ui:
            with self.assertRaisesRegex(ValueError, 'collect_house_stamina'):
                CampaignClean(SimpleNamespace(driver=Mock()), dict(collect_house_stamina='false'))
        ui.assert_not_called()

    def test_source_deadline_callback_observes_cooperative_stop(self):
        from pcrscript.run_session import RunCancelled
        r = CampaignClean.__new__(CampaignClean)
        r.deadline = float('inf')
        with patch('pcrscript.tasks.task_story_event.checkpoint', side_effect=RunCancelled):
            with self.assertRaises(RunCancelled):
                r.check_deadline()

    def test_two_line_event_title_with_latin_letter_is_checked_against_help(self):
        r = CampaignClean.__new__(CampaignClean)
        home = frame(('炼狱的名侦探', 480, 310), ('全部成为', 480, 370),
                     ('举办时间:10/30 11:00～11/22 04:59', 480, 445), ('帮助', 920, 50))
        help_page = frame(('帮助', 480, 40), ('炼狱的名侦探全部成为W', 480, 175),('关闭',480,480))
        r.home = Mock(return_value=home)
        r.options = {}
        r.ui = Mock(capture=Mock(return_value=help_page), wait=Mock(return_value=help_page))
        r.report = {}
        with patch('pcrscript.tasks.task_story_event.time.sleep'), \
                patch('pcrscript.news.fetch_event_news', return_value=SimpleNamespace(
                    hatsune=SimpleNamespace(name='剧情活动：炼狱的名侦探　全部成为W'))):
            self.assertEqual(r.event_identity(), '炼狱的名侦探全部成为W')
        self.assertEqual(r.report['event_identity']['basis'], 'live_help_and_home')
        self.assertEqual(r.options['sources']['aliases'], ['炼狱的名侦探', '全部成为W'])

    def test_unreadable_latin_logo_needs_full_catalogue_help_and_exact_subtitle(self):
        catalogue = '剧情活动：Synthetic -retake\u3000 合成的黎明之标'
        cases = (('合成的黎明之标', 'Synthetic -retake 合成的黎明之标', catalogue, True),
                 ('一合成的黎明之标', 'Synthetic -retake 合成的黎明之标', catalogue, True),
                 ('新合成的黎明之标', 'Synthetic -retake 合成的黎明之标', catalogue, False),
                 ('合成的黄昏之标', 'Synthetic -retake 合成的黎明之标', catalogue, False),
                 ('合成的黎明之标', 'Synthetic -retake 合成的黎明之标', '剧情活动：另一个 合成的黎明之标', False),
                 ('合成的黎明之标', 'Synthetic -retake 合成的黎明之标', None, False))
        for subtitle, heading, name, valid in cases:
            home = frame(('Sgmfhctjk', 480, 336), (subtitle, 480, 411),
                         ('举办时间:12/30', 480, 445), ('帮助', 920, 50))
            help_page = frame(('帮助', 480, 40), (heading, 480, 173), ('关闭', 480, 480))
            r = CampaignClean.__new__(CampaignClean)
            r.home = Mock(return_value=home); r.options = {}; r.report = {}
            r.ui = Mock(capture=Mock(return_value=help_page), wait=Mock(return_value=help_page))
            with self.subTest(subtitle=subtitle, name=name), \
                    patch('pcrscript.tasks.task_story_event.time.sleep'), \
                    patch('pcrscript.news.fetch_event_news', return_value=SimpleNamespace(
                        hatsune=name and SimpleNamespace(name=name))):
                if valid:
                    self.assertEqual(r.event_identity(), 'Synthetic-retake合成的黎明之标')
                    self.assertEqual(r.options['sources']['aliases'], ['合成的黎明之标'])
                else:
                    with self.assertRaisesRegex(EventUIError, '帮助标题与首页不一致'):
                        r.event_identity()

    def test_event_identity_rereads_frames_missing_help_or_with_extra_logo_line(self):
        def home(*extra, helped=True):
            rows = [('合成主标题', 480, 310), ('合成副标题', 480, 400), ('举办时间:12/30', 480, 445), *extra]
            return frame(*rows, *([('帮助', 920, 50)] if helped else []))
        help_page = frame(('帮助', 480, 40), ('合成主标题合成副标题', 480, 175), ('关闭', 480, 480))
        noisy = home(('Ceboo', 478, 360))
        for frames, message in (([noisy, home(), home(helped=False), home()], None),
                                ([noisy] * 8, '中文标题未能唯一确认'),
                                ([home(helped=False)] * 7, '帮助入口未确认')):
            r = CampaignClean.__new__(CampaignClean)
            r.home = Mock(side_effect=frames); r.options = {}; r.report = {}
            r.ui = Mock(capture=Mock(return_value=help_page), wait=Mock(return_value=help_page))
            with self.subTest(message), patch('pcrscript.tasks.task_story_event.time.sleep'), \
                    patch('pcrscript.news.fetch_event_news', return_value=SimpleNamespace(hatsune=None)):
                if message:
                    with self.assertRaisesRegex(EventUIError, message):
                        r.event_identity()
                else:
                    self.assertEqual(r.event_identity(), '合成主标题合成副标题')

    def test_event_identity_accepts_help_already_closed(self):
        r = CampaignClean.__new__(CampaignClean)
        home = frame(('合成主标题',480,310),('合成副标题',480,370),
                     ('举办时间:10/30',480,445),('帮助',920,50),
                     ('活动剧情',800,420),('报酬兑换',260,420))
        help_page = frame(('帮助',480,40),('合成主标题合成副标题',480,175))
        r.home=Mock(return_value=home);r.options={};r.report={}
        r.ui=Mock(capture=Mock(return_value=help_page),wait=Mock(side_effect=[help_page,home]))
        with patch('pcrscript.tasks.task_story_event.time.sleep'), \
                patch('pcrscript.news.fetch_event_news',return_value=SimpleNamespace(hatsune=None)):
            self.assertEqual(r.event_identity(),'合成主标题合成副标题')
        r.ui.click.assert_called_once_with(home.find('帮助',(850,0,960,85),exact=True))

    def test_title_line_order_needs_matching_plain_help_in_both_frames(self):
        r=CampaignClean.__new__(CampaignClean)
        reversed_title=frame(('合成副标题W',480,310),('合成主标题',480,370),
            ('举办时间:10/30',480,445),('帮助',920,50))
        normal=frame(('合成主标题',480,310),('合成副标题W',480,370),
            ('举办时间:10/30',480,445),('帮助',920,50))
        help_page=frame(('帮助',480,40),('合成主标题合成副标题W',480,175),('关闭',480,480))
        for heading,valid in ((help_page,True),(frame(('帮助',480,40),('另一个完全不同的活动',480,175)),False)):
            r.home=Mock(side_effect=[reversed_title,normal]);r.options={};r.report={}
            r.ui=Mock(capture=Mock(return_value=heading),wait=Mock(return_value=heading))
            with patch('pcrscript.tasks.task_story_event.time.sleep'), \
                 patch('pcrscript.news.fetch_event_news',return_value=SimpleNamespace(hatsune=None)):
                if valid:
                    self.assertEqual(r.event_identity(),'合成主标题合成副标题W')
                    self.assertEqual(r.report['event_identity']['home_title'],'合成主标题合成副标题W')
                else:
                    with self.assertRaisesRegex(EventUIError,'帮助标题与首页不一致'):
                        r.event_identity()

    def test_login_receipt_missing_close_stops_without_blind_clicks(self):
        r = CampaignClean.__new__(CampaignClean)
        r.ui = ReplayUI([])
        with self.assertRaisesRegex(EventUIError, "关闭按钮"):
            r.entry_dialog(frame(("获得活动登录奖励", 480, 148)))
        self.assertEqual(r.ui.clicks, [])

    def test_retreat_uses_battle_menu_and_stops_at_boss_details(self):
        ui = ReplayUI([frame(("btn_menu_text", 900, 25)), frame(("btn_giveup", 480, 300)),
                       frame(("btn_giveup_blue", 590, 390)), fixture("boss_plus")])
        combat = EventCombat.__new__(EventCombat)
        combat.ui = ui
        combat.r = SimpleNamespace(log=Mock(), story_dialog=Mock(return_value=False))
        combat.match = lambda key, screen: key if screen.find(key) else None
        result = combat.retreat("测试减员")
        self.assertEqual(result.outcome, "retreated")
        self.assertEqual(ui.clicks, ["btn_menu_text", "btn_giveup", "btn_giveup_blue"])

    def test_global_navigation_leaves_settled_results_only_by_next(self):
        from pcrscript.game_ui.navigation import battle_result_exit
        phase = frame(('阶段3', 50, 33), ('伤害报告', 850, 37), ('再次挑战', 700, 489), ('下一步', 830, 485))
        self.assertEqual(battle_result_exit(phase).text, '下一步')
        total = frame(('伤害合计', 90, 20), ('伤害报告', 850, 37), ('下一步', 830, 485))
        self.assertEqual(battle_result_exit(total).text, '下一步')
        bottom = frame(('输出总伤害', 167, 492), ('伤害报告', 853, 38), ('下一步', 809, 492))
        self.assertEqual(battle_result_exit(bottom).text, '下一步')
        drops = frame(('WIN', 480, 70), ('获得道具', 480, 148), ('初次通关', 237, 200), ('下一步', 830, 492))
        self.assertEqual(battle_result_exit(drops).text, '下一步')
        advance = frame(('获得道具', 480, 148), ('初次通关', 237, 201), ('下一步', 830, 492))
        self.assertEqual(battle_result_exit(advance).text, '下一步')
        self.assertIsNone(battle_result_exit(frame(('获得道具', 480, 148), ('下一步', 830, 492))))
        self.assertIsNone(battle_result_exit(frame(('WIN', 480, 70), ('获得道具', 480, 148),
                                                   ('再次挑战', 700, 489), ('下一步', 830, 492))))
        self.assertIsNone(battle_result_exit(frame(('伤害报告', 850, 37), ('下一步', 830, 485))))
        self.assertIsNone(battle_result_exit(frame(('阶段3', 50, 33), ('再次挑战', 700, 489), ('下一步', 830, 485))))

    def test_home_steps_off_phase_result_without_rechallenge(self):
        r = CampaignClean.__new__(CampaignClean)
        r.entry_dialog = Mock(return_value=False)
        r.story_dialog = Mock(return_value=False)
        result_page = frame(('阶段3', 50, 33), ('伤害报告', 850, 37), ('再次挑战', 700, 489), ('下一步', 845, 485))
        r.ui = ReplayUI([result_page, fixture('event_home')])
        with patch('pcrscript.tasks.task_story_event.time.sleep'):
            self.assertTrue(r.home().event_home)
        self.assertEqual(r.ui.clicks, ['下一步'])

    def test_time_up_and_boss_kill_frames_are_not_casualties(self):
        ending = EventCombat.battle_ending
        self.assertTrue(ending(frame(('0:01', 800, 25), ('菜单', 900, 25), ('204167062/640000000', 607, 49))))
        self.assertTrue(ending(frame(('80:00', 800, 25), ('菜单', 900, 25))))
        self.assertTrue(ending(frame(('80:30', 800, 25), ('菜单', 900, 25), ('0/640000000', 637, 49))))
        self.assertFalse(ending(frame(('0:30', 800, 25), ('菜单', 900, 25), ('583160/640000000', 637, 49))))
        self.assertFalse(ending(frame(('1:25', 800, 25), ('菜单', 900, 25))))
        # A damage tally or level must not read as an empty HP bar.
        self.assertFalse(ending(frame(('0:45', 800, 25), ('0/3', 637, 49))))

    def test_retreat_waits_for_menu_hidden_by_combat_animation(self):
        ui = ReplayUI([frame(("0:21",900,25)), frame(("0:20",900,25)),
                       frame(("btn_menu_text",900,25)), frame(("btn_giveup",480,300)),
                       fixture("boss_plus")])
        combat = EventCombat.__new__(EventCombat)
        combat.ui = ui
        combat.r = SimpleNamespace(log=Mock(), story_dialog=Mock(return_value=False))
        combat.match = lambda key, screen: key if screen.find(key) else None
        with patch('pcrscript.tasks.event_battle.time.sleep'):
            result = combat.retreat('测试动画遮挡')
        self.assertEqual(result.outcome, 'retreated')
        self.assertEqual(ui.clicks, ['btn_menu_text', 'btn_giveup'])

    def test_retreat_simulation_confirmation_precedes_parent_menu_template(self):
        modal=frame(('放弃模拟战',480,160),('放弃',575,359),('放弃',625,434))
        modal.blue_button=Mock(return_value=True)
        ui=ReplayUI([modal,fixture('boss_plus')])
        ui.click=Mock(wraps=ui.click)
        combat=EventCombat.__new__(EventCombat);combat.ui=ui
        combat.r=SimpleNamespace(log=Mock(),story_dialog=Mock(return_value=False))
        combat.match=Mock(return_value=None)
        result=combat.retreat('模拟失败')
        self.assertEqual(result.outcome,'retreated')
        self.assertEqual(len(ui.clicks),1)
        self.assertEqual(ui.click.call_args.args[0].center,(575,359))

    def test_pause_does_not_toggle_menu_while_panel_ocr_settles(self):
        combat = EventCombat.__new__(EventCombat)
        panel = frame(('进行中战斗',480,45),('主菜单',480,85),('返回',335,438))
        combat.ui = Mock()
        combat.ui.capture.side_effect = [frame(('菜单',900,25)),
            frame(('菜单',900,25)),frame(('菜单',900,25)),panel,panel,panel]
        combat.ui.wait.return_value = frame(('AUTO开启',480,355))
        combat.r = SimpleNamespace(check_deadline=Mock(),story_dialog=Mock(return_value=False))
        combat.match = Mock(return_value=None)
        with patch('pcrscript.tasks.event_battle.time.sleep'):
            self.assertTrue(combat.configure_paused(None,None))
        self.assertEqual(combat.ui.click.call_count,1)
        self.assertEqual(combat.ui.click.call_args.args[0].text,'菜单')
        closed = combat.ui.wait.call_args.args[0]
        self.assertFalse(closed(panel))
        self.assertTrue(closed(frame(('1:10',800,25),('菜单',900,25))))

    def test_source_auto_off_is_preserved_in_pause_menu(self):
        combat = EventCombat.__new__(EventCombat)
        panel = frame(('进行中战斗',480,45),('主菜单',480,85),('返回',335,438),('AUTO开启',480,355))
        combat.ui = Mock()
        combat.ui.capture.return_value = panel
        off = frame(('AUTO关闭',480,355))
        combat.ui.wait.side_effect = lambda predicate, *a, **k: off if predicate(off) else self.fail('wrong AUTO target')
        combat.r = SimpleNamespace(check_deadline=Mock())
        combat.paused_defeated = Mock(return_value=False)
        combat.paused_instant = Mock(return_value=True)
        members = [SimpleNamespace(name=f'角色{i}', instant=True) for i in range(5)]
        party = SimpleNamespace(auto=False, members=members, allow_deaths=0)
        with patch('pcrscript.tasks.event_battle.time.sleep'):
            self.assertTrue(combat.configure_paused(party, [m.name for m in members]))
        combat.ui.click.assert_called_once_with((480,358))

    def test_initial_menu_observation_is_used_before_another_capture(self):
        combat = EventCombat.__new__(EventCombat)
        initial = frame(('菜单',900,25))
        panel = frame(('进行中战斗',480,45),('主菜单',480,85),('返回',335,438))
        combat.ui = Mock()
        combat.ui.capture.return_value = panel
        combat.ui.wait.return_value = frame(('AUTO开启',480,355))
        combat.r = SimpleNamespace(check_deadline=Mock(),story_dialog=Mock(return_value=False))
        combat.match = Mock(return_value=None)
        def click(button, **kwargs):
            self.assertEqual(button.text, '菜单')
            combat.ui.capture.assert_not_called()
        combat.ui.click.side_effect = click
        with patch('pcrscript.tasks.event_battle.time.sleep'):
            self.assertTrue(combat.configure_paused(None,None,screen=initial))
        combat.ui.click.assert_called_once()

    def test_pause_retries_ignored_menu_tap_before_settings(self):
        combat = EventCombat.__new__(EventCombat)
        menu = frame(('菜单',900,25))
        panel = frame(('进行中战斗',480,45),('主菜单',480,85),('返回',335,438))
        combat.ui = Mock()
        combat.ui.capture.side_effect = [menu]*5+[panel]*3
        combat.ui.wait.return_value = frame(('AUTO开启',480,355))
        combat.r = SimpleNamespace(check_deadline=Mock(),story_dialog=Mock(return_value=False))
        combat.match = Mock(return_value=None)
        ticks = count(0,1.5)
        with patch('pcrscript.tasks.event_battle.time.monotonic', side_effect=lambda: next(ticks)), \
                patch('pcrscript.tasks.event_battle.time.sleep'):
            self.assertTrue(combat.configure_paused(None,None))
        self.assertEqual([call.args[0].text for call in combat.ui.click.call_args_list],
                         ['菜单']*3)

    def test_disabled_battle_start_is_not_clicked(self):
        combat = EventCombat.__new__(EventCombat)
        combat.ui = ReplayUI([frame(("战斗开始", 847, 452))])
        self.assertEqual(combat.run().outcome, "blocked")
        self.assertEqual(combat.ui.clicks, [])

    def test_boss_detail_cancel_uses_the_left_aligned_title(self):
        r = CampaignClean.__new__(CampaignClean)
        r.ui = ReplayUI([fixture("boss_plus"), fixture("event_home")])
        r.ui.expect_click = Mock()
        self.assertTrue(r.home().event_home)
        self.assertEqual(r.ui.clicks, ['取消'])
        r.ui.expect_click.assert_not_called()

    def test_old_event_layout_is_skipped_without_new_layout_clicks(self):
        r = CampaignClean.__new__(CampaignClean)
        r.check_deadline = Mock()
        r.log = Mock()
        r.ui = ReplayUI([frame(("活动剧情", 810, 430), ("报酬交换", 270, 415))])
        self.assertFalse(r.enter())
        self.assertEqual(r.ui.clicks, [])

    def test_absent_event_entry_is_checked_on_three_frames(self):
        r = CampaignClean.__new__(CampaignClean)
        r.check_deadline = Mock()
        r.log = Mock()
        r.ui = ReplayUI([frame(("主线关卡", 700, 240)) for _ in range(3)])
        with patch("pcrscript.tasks.task_story_event.time.sleep"):
            self.assertFalse(r.enter())
        self.assertEqual(r.ui.clicks, [])

    def test_bosses_are_on_by_default_after_unlocking_stories(self):
        r = CampaignClean.__new__(CampaignClean)
        r.options = {}
        r.report = {"pending": [], "steps": [], "battles": []}
        r.enter = Mock(return_value=True)
        sequence = []
        for name in ("sweep", "stories", "memoirs", "missions", "exchange"):
            setattr(r, name, Mock(side_effect=lambda name=name: sequence.append(name)))
        with TemporaryDirectory() as folder, patch("pcrscript.tasks.event_battle.EventBattles") as battles:
            battles.return_value.bosses.side_effect = lambda: sequence.append("bosses")
            r.ui = SimpleNamespace(output=Path(folder), save=Mock())
            self.assertEqual(r.run()["status"], "complete")
        self.assertEqual(sequence, ["stories", "bosses", "sweep", "memoirs", "missions", "exchange"])

    def test_daily_missions_precede_exchange_and_follow_sweep(self):
        r = CampaignClean.__new__(CampaignClean)
        r.options = {'bosses': False}
        r.report = {"pending": [], "steps": [], "battles": []}
        r.enter = Mock(return_value=True)
        r.home = Mock()
        sequence = []
        for name in ("sweep", "stories", "memoirs", "missions", "exchange"):
            setattr(r, name, Mock(side_effect=lambda name=name: sequence.append(name)))
        with TemporaryDirectory() as folder, patch("pcrscript.tasks.event_battle.EventBattles") as battles:
            battles.return_value.first_clear.side_effect = lambda: sequence.append("first_clear")
            battles.return_value.bosses.side_effect = lambda: sequence.append("bosses")
            r.ui = SimpleNamespace(output=Path(folder), save=Mock())
            self.assertEqual(r.run()["status"], "complete")
            self.assertEqual(json.loads((Path(folder)/'report.json').read_text(encoding='utf-8')), r.report)
            battles.assert_not_called()
        self.assertEqual(sequence, ["sweep", "stories", "memoirs", "missions", "exchange"])

    def test_cleared_bosses_never_start_a_replay(self):
        battles = EventBattles.__new__(EventBattles)
        battles.ui = Mock()
        battles.r = SimpleNamespace(home=Mock(return_value=fixture("event_home")),
                                    quests=Mock(return_value=fixture("boss_list")),
                                    report={}, options={}, log=Mock())
        battles.bosses()
        battles.ui.click.assert_not_called()
        battles.ui.expect_click.assert_not_called()

    def test_special_plus_search_also_uses_ex_label(self):
        from pcrscript.tasks.strategy_sources import source_queries
        queries = source_queries(['甲活动', '甲'], '', 'normal', kind='event', difficulty='special_plus')
        self.assertTrue(any('EX+' in q for q in queries))
        self.assertFalse(any('EX+' in q for q in source_queries(['甲活动', '甲'], '', 'normal', kind='event', difficulty='special')))

    def test_captionless_story_movie_is_skipped_instead_of_unknown_branch(self):
        rng = np.random.default_rng(3)
        def movie(*items):
            s = frame(*items)
            s.image[:] = rng.integers(0, 255, s.image.shape, dtype=np.uint8)
            return s
        r = CampaignClean.__new__(CampaignClean)
        r.check_deadline = Mock()
        r.log = Mock()
        r.entry_dialog = Mock(return_value=False)
        r.story_dialog = Mock(side_effect=lambda s: bool(s.find('跳过这个视频')))
        home = frame(('活动剧情', 800, 380))
        home_without_marker = frame(('活动剧情', 800, 380))
        r.home = Mock(return_value=home)
        listing = frame(('活动剧情', 110, 30), ('第6话', 60, 135))
        playing = [movie(('_', 480, 270)) for _ in range(20)]
        r.ui = ReplayUI([listing, *playing, frame(('确定跳过这个视频吗', 480, 260)), home_without_marker])
        with patch.object(EventScreen, 'notification', side_effect=[True, False]), \
                patch.object(EventScreen, 'story_list', property(lambda s: bool(s.find('第6话')))), \
                patch.object(EventScreen, 'event_home', property(lambda s: bool(s.find('活动剧情', (650, 280, 960, 465))))), \
                patch('pcrscript.tasks.task_story_event.time.sleep'):
            r.stories()
        self.assertEqual(r.ui.clicks[0], (r.home().find('活动剧情').text))
        self.assertIn((898, 45), r.ui.clicks)
        self.assertLessEqual(r.ui.clicks.count((898, 45)), 6)

    def test_still_textless_frames_are_not_movies(self):
        s = frame()
        self.assertFalse(s.silent_movie(None))
        self.assertFalse(s.silent_movie(s.image.copy()))
        moving = frame(('剧情梗概', 480, 140))
        moving.image[:] = 200
        self.assertFalse(moving.silent_movie(s.image))

    def test_complete_event_reads_unlocking_stories_before_bosses(self):
        r = CampaignClean.__new__(CampaignClean)
        r.options = dict(first_clear=True, bosses=True)
        r.report = dict(status='running', pending=[])
        r.enter = Mock(return_value=True)
        r.report_progress = Mock()
        sequence = []
        for name in ('sweep', 'stories', 'memoirs', 'missions', 'exchange'):
            setattr(r, name, lambda name=name: sequence.append(name))
        with TemporaryDirectory() as folder, patch('pcrscript.tasks.event_battle.EventBattles') as battles:
            r.ui = SimpleNamespace(output=Path(folder), save=Mock())
            battles.return_value.first_clear.side_effect = lambda: sequence.append('first_clear')
            battles.return_value.bosses.side_effect = lambda: sequence.append('bosses')
            self.assertEqual(r.run()['status'], 'complete')
        self.assertEqual(sequence, ['first_clear', 'stories', 'bosses', 'sweep', 'memoirs', 'missions', 'exchange'])

    def test_bosses_leave_time_for_rewards_before_starting_a_battle(self):
        from pcrscript.tasks import event_battle
        for remaining, enough in ((event_battle.REWARD_RESERVE + 219, False), (event_battle.REWARD_RESERVE + 230, True)):
            b = event_battle.EventBattles.__new__(event_battle.EventBattles)
            b.r = SimpleNamespace(deadline=1000.0 + remaining, options=dict(battle_timeout=220),
                                  report=dict(pending=[]))
            with self.subTest(remaining), patch.object(event_battle.time, 'monotonic', return_value=1000.0):
                self.assertEqual(b.battle_time_left(), enough)
                self.assertEqual(bool(b.r.report['pending']), not enough)

    def test_task_deadline_never_abandons_a_running_battle(self):
        combat = EventCombat.__new__(EventCombat)
        combat.r = SimpleNamespace(options=dict(battle_timeout=220), story_dialog=Mock(return_value=False),
                                   check_deadline=Mock(side_effect=EventUIError('活动任务达到总运行时间上限')))
        combat.ui = Mock(capture=Mock(return_value=frame(('体力恢复', 480, 200), ('取消', 370, 480))))
        combat.match = lambda key, screen: None
        self.assertEqual(combat.run(resume=True).outcome, 'blocked')
        combat.r.check_deadline.assert_not_called()

    def test_first_clear_stop_keeps_other_steps_only_without_battle_doubt(self):
        from pcrscript.tasks.event_first_clear import StaminaShortage
        cases = (('no party', [], EventUIError('没有可编队伍'), True),
                 ('stamina after settled run', [{'result': {}}], StaminaShortage('体力不足'), True),
                 ('unsettled run', [{}], EventUIError('自动推进超时'), False),
                 ('unexplained balance', [{'result': {}}], EventUIError('余额低于预期'), False))
        for label, runs, error, continues in cases:
            r = CampaignClean.__new__(CampaignClean)
            r.options = dict(first_clear=True, bosses=False)
            r.report = dict(status='running', pending=[], first_clear_runs=runs)
            r.robot = Mock(); r.log = Mock(); r.report_progress = Mock(); r.unreconciled = Mock()
            r.enter = Mock(return_value=True)
            for name in ('sweep', 'stories', 'memoirs', 'missions', 'exchange'):
                setattr(r, name, Mock())
            with self.subTest(label), TemporaryDirectory() as folder, \
                    patch('pcrscript.tasks.event_battle.EventBattles') as battles, \
                    patch('pcrscript.tasks.task_home.ToHomePage'):
                r.ui = SimpleNamespace(output=Path(folder), save=Mock())
                battles.return_value.first_clear.side_effect = error
                if continues:
                    self.assertEqual(r.run()['status'], 'partial')
                    r.missions.assert_called_once()
                    self.assertIn('首通未完成', r.report['pending'][0])
                else:
                    with self.assertRaises(EventUIError):
                        r.run()
                    r.sweep.assert_not_called()



class DriverTests(TestCase):
    def test_leidian_background_input_advertises_chinese_search(self):
        with patch.object(DNDriver, '_init_window_info'):
            driver = DNDriver('0', 'D:/synthetic-leidian', 0, click_by_mouse=True)
        self.assertTrue(driver.supports_unicode_input)
        self.assertFalse(ADBDriver('synthetic-adb').supports_unicode_input)

    def test_no_adb_fallback_for_both_screenshot_formats(self):
        d = DNDriver.__new__(DNDriver)
        d.click_by_mouse = True
        with patch("pcrscript.driver.subprocess.Popen") as popen:
            for png in (True, False):
                with patch.object(ADBDriver, "png", png), self.assertRaises(RuntimeError):
                    ADBDriver.screenshot(d)
            popen.assert_not_called()

    def test_no_adb_fallback_when_ldconsole_fails(self):
        with patch("pcrscript.simulator.subprocess.check_output", side_effect=OSError("missing")), \
                patch("pcrscript.simulator.GeneralSimulator.get_devices") as adb:
            self.assertIsNone(DNSimulator("missing", useADB=False).get_devices())
            adb.assert_not_called()


if __name__ == "__main__":
    main()
