"""Synthetic free ten-draw recognition; no account frames."""
from unittest import TestCase, main
from unittest.mock import Mock, patch

import numpy as np

from ui_fixtures import screen as synthetic_screen
from pcrscript.game_ui.screen import EventScreen, TextBox
from pcrscript.tasks import task_gacha as gacha


def box(text, x, y, score=.99):
    return TextBox(text, score, [[x-10, y-8], [x+10, y-8], [x+10, y+8], [x-10, y+8]])


def screen(*items):
    return EventScreen(np.zeros((540, 960, 3), np.uint8), list(items))


TEN = box('10次抽取', 878, 387)
FREE = box('免费', 876, 421)
PAID = [box('1天1次限定', 579, 388), box('付费50', 586, 422), box('免费', 707, 28)]
BADGE = [box('10连', 736, 483), box('免费', 736, 497)]


class FreeGachaTests(TestCase):
    def test_only_the_free_ten_draw_button_is_a_target(self):
        self.assertEqual(gacha.free_draw_button(screen(TEN, FREE, *PAID, *BADGE)), (878, 387))
        for items in ([TEN, box('1500', 876, 421)], [FREE], [TEN], [TEN, box('付费免费', 876, 421)],
                      [TEN, box('免费', 876, 421, .5)], PAID, BADGE):
            self.assertIsNone(gacha.free_draw_button(screen(*items, *PAID)))

    def test_confirmation_must_state_a_free_ten_draw(self):
        def dialog(text, blue=('确认',)):
            return synthetic_screen((text, 477, 122), ('取消', 370, 479), ('确认', 589, 479), blue=blue)
        self.assertIsNotNone(gacha.free_draw_confirmation(dialog('免费抽取10次扭蛋。')))
        for value in (dialog('消耗1500宝石抽取10次扭蛋。'), dialog('消耗50付费宝石抽取1次扭蛋。'),
                      dialog('免费抽取10次扭蛋。', blue=())):
            self.assertIsNone(gacha.free_draw_confirmation(value))

    def test_unconfirmed_dialog_stops_before_the_draw(self):
        with self.assertRaisesRegex(gacha.EventUIError, '未确认抽取'):
            self.run_task(screen(TEN, FREE), confirmed=False)
        self.assertEqual(self.actions.call_count, 2)  # Navigation and opening the dialog.

    def run_task(self, *frames, multi=False, confirmed=True):
        robot = Mock()
        task = gacha.FreeGacha(robot)
        self.actions = task.action_squential = Mock()
        ui = Mock()
        ui.capture.side_effect = list(frames)
        if not confirmed:
            ui.wait.side_effect = gacha.EventUIError('timeout')
        with patch.object(gacha, 'EventUI', return_value=ui), \
                patch.object(task, 'find_free_draw',
                             side_effect=lambda ui: (lambda s: (gacha.free_draw_button(s), s))(ui.capture())):
            return task.run(multi), task.action_squential

    def test_unrecognized_button_with_badge_is_not_reported_finished(self):
        report, actions = self.run_task(screen(*PAID, *BADGE))
        self.assertEqual(report['status'], 'partial')
        self.assertEqual(actions.call_count, 1)  # Navigation only; nothing drawn.

    def test_no_remaining_free_draw_is_already_complete(self):
        report, actions = self.run_task(screen(*PAID))
        self.assertEqual(report['status'], 'already_complete')
        self.assertEqual(actions.call_count, 1)

    def test_draw_requires_the_free_state_to_disappear(self):
        before = screen(TEN, FREE, *BADGE)
        self.assertEqual(self.run_task(before, screen(TEN))[0]['status'], 'complete')
        self.assertEqual(self.run_task(before, before)[0]['status'], 'partial')


if __name__ == '__main__':
    main()
