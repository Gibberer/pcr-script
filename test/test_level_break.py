"""Synthetic level limit break flows; no account data."""
from unittest import TestCase
from unittest.mock import patch

from test_event import frame, ReplayUI
from pcrscript.game_ui.level_break import break_level_limit
from pcrscript.game_ui.screen import EventUIError

NAME = '测试角色(圣诞节)'


class ScriptUI(ReplayUI):
    def expect_click(self, pattern, roi=(0, 0, 960, 540), exact=False):
        s = self.wait(lambda s: s.find(pattern, roi, exact))
        self.click(s.find(pattern, roi, exact))


def detail(level, *extra):
    return frame(('角色强化', 110, 30), ('等级强化', 581, 76), ('角色等级界限突破', 660, 155),
                 ('确认', 845, 165), ('自动强化', 370, 436), (str(level), 277, 426), *extra)


def rings(stock='14', *, preview=True, name=NAME):
    items = [('阿斯特莱亚戒指一览', 480, 43), (name, 200, 125), ('界限突破', 165, 181), ('无', 345, 181),
             ('阿斯特莱亚戒指', 545, 322), ('持有数', 517, 370), (stock, 640, 370),
             ('关闭', 370, 480), ('使用', 590, 480)]
    if preview:
        items += [('角色等级上限', 110, 252), ('361', 272, 252), ('371(+10)', 390, 252)]
    return frame(*items)


def break_confirm(name=NAME):
    return frame(('角色等级界限突破确认', 480, 43), (name, 345, 143), ('取消', 370, 479), ('界限突破', 589, 479))


def auto_confirm(cost='10,858,800', balance='989,830,990'):
    return frame(('自动强化确认', 480, 41), ('消耗玛那', 312, 125), (cost, 428, 124), (balance, 640, 124),
                 ('仅强化角色等级和技能等级', 520, 421), ('取消', 370, 479), ('确认', 589, 479))


class LevelBreakTests(TestCase):
    def run_flow(self, frames):
        ui = ScriptUI(frames)
        with patch('pcrscript.game_ui.level_break.time.sleep'):
            return break_level_limit(ui, NAME), ui

    def test_one_generic_ring_then_auto_enhance(self):
        result, ui = self.run_flow([
            detail(361), detail(361),            # tab click, tab page
            rings(preview=False),                 # ring list appears
            rings(preview=False), rings(),        # select card, preview
            rings(),                              # use
            break_confirm(), break_confirm(),     # confirm page, submit
            detail(361),                          # back on the page
            detail(361), auto_confirm(), auto_confirm(), detail(371)])
        self.assertEqual(result['status'], 'broken')
        self.assertEqual((result['before'], result['after']), (361, 371))
        self.assertEqual((result['cap_before'], result['cap_after']), (361, 371))
        self.assertEqual(ui.clicks, ['等级强化', '确认', '阿斯特莱亚戒指', '使用', '界限突破', '自动强化', '确认'])

    def test_auto_enhance_tap_swallowed_by_break_animation_is_retried(self):
        quiet = [detail(361)]*10
        result, ui = self.run_flow([
            detail(361), detail(361), rings(preview=False), rings(preview=False), rings(), rings(),
            break_confirm(), break_confirm(), detail(361),
            detail(361), *quiet, detail(361), auto_confirm(), auto_confirm(), detail(371)])
        self.assertEqual(result['after'], 371)
        self.assertEqual(ui.clicks.count('自动强化'), 2)

    def test_character_without_a_break_row_is_skipped(self):
        page = frame(('角色强化', 110, 30), ('等级强化', 581, 76), ('迷你经验药剂', 625, 130),
                     ('自动强化', 370, 436), ('361', 277, 426))
        result, ui = self.run_flow([page, page])
        self.assertEqual(result['status'], 'unavailable')
        self.assertEqual(ui.clicks, ['等级强化'])

    def test_capped_character_spends_nothing(self):
        result, ui = self.run_flow([
            detail(371), detail(371), detail(371, ('已到达上限，无法进行界限突破。', 480, 268)),
            detail(371), detail(371, ('没有可强化的部分。', 480, 268)), detail(371)])
        self.assertEqual(result['status'], 'already')
        self.assertNotIn('使用', ui.clicks)
        self.assertNotIn('界限突破', ui.clicks)

    def test_confirm_name_missed_by_full_frame_is_read_from_its_field(self):
        unnamed = frame(('角色等级界限突破确认', 480, 43), ('取消', 370, 479), ('界限突破', 589, 479))
        ui = ScriptUI([detail(361), detail(361), rings(preview=False), rings(preview=False), rings(),
                       rings(), unnamed, unnamed, detail(361),
                       detail(361), auto_confirm(), auto_confirm(), detail(371)])
        ui.read_region = lambda screen, roi, classify=True: frame((NAME, 330, 143))
        with patch('pcrscript.game_ui.level_break.time.sleep'):
            result = break_level_limit(ui, NAME)
        self.assertEqual(result['status'], 'broken')

    def test_single_digit_stock_missed_by_full_frame_is_read_from_a_crop(self):
        unread = rings(preview=False)
        unread.items = [t for t in unread.items if t.text != '14']
        ui = ScriptUI([detail(361), detail(361), unread, unread, unread])
        ui.read_region = lambda screen, roi, classify=True: frame(('0', 640, 370))
        with patch('pcrscript.game_ui.level_break.time.sleep'):
            result = break_level_limit(ui, NAME)
        self.assertEqual(result['status'], 'no_ring')

    def test_no_ring_closes_without_spending(self):
        result, ui = self.run_flow([detail(361), detail(361), rings('0', preview=False),
                                    rings('0', preview=False)])
        self.assertEqual(result['status'], 'no_ring')
        self.assertEqual(ui.clicks[-1], '关闭')

    def test_wrong_costume_or_preview_never_spends(self):
        with self.assertRaisesRegex(EventUIError, '角色与目标衣装不一致'):
            self.run_flow([detail(361), detail(361), rings(preview=False, name='别的角色')])
        bad = rings()
        bad.items = [t for t in bad.items if t.text != '371(+10)']
        bad.items += frame(('381(+20)', 390, 252)).items
        with self.assertRaisesRegex(EventUIError, '上限\\+10'):
            self.run_flow([detail(361), detail(361), rings(preview=False), rings(preview=False), bad])

    def test_auto_enhance_requires_a_mana_preview_within_balance(self):
        frames = [detail(361), detail(361), rings(preview=False), rings(preview=False), rings(), rings(),
                  break_confirm(), break_confirm(), detail(361), detail(361),
                  auto_confirm(cost='999,999,999,999')]
        with self.assertRaisesRegex(EventUIError, '玛那'):
            self.run_flow(frames)
