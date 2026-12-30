"""Bulk upgrade safety and dispatch checks; no live game access."""
import tempfile
from unittest import TestCase
from unittest.mock import Mock

import cv2 as cv
import numpy as np

from pcrscript.game_ui.screen import EventScreen, EventUIError, TextBox
from pcrscript.tasks.task_character_upgrade import (
    MODE_OPTIONS, UpgradeAllCharacters, selected_count, selected_modes)
from ui_fixtures import screen as synthetic_screen


def screen(count=None, enabled=False):
    items = [TextBox('一键强化', 1, [[400,30],[500,30],[500,50],[400,50]]),
             TextBox('自动选择', 1, [[790,100],[900,100],[900,120],[790,120]]),
             TextBox('确认', 1, [[550,470],[620,470],[620,490],[550,490]])]
    if count is not None:
        items.append(TextBox(f'{count}/20', 1, [[880,65],[930,65],[930,85],[880,85]]))
    s = EventScreen(np.zeros((540,960,3), dtype=np.uint8), items)
    s.blue_button = Mock(return_value=enabled)
    return s


def modes(*selected, options=MODE_OPTIONS):
    s = synthetic_screen(('一键强化对象设置',480,43), ('取消',370,479), ('确认',589,479),
                         *((label,360,y) for label,(_,y) in options.items()))
    for label in selected:
        cv.circle(s.image, MODE_OPTIONS[label], 13, (235,140,40), -1)
    return s


def page(mode):
    return synthetic_screen(('一键强化',480,43), (mode,99,414))


class CharacterUpgradeTests(TestCase):
    def task(self, root, observed):
        robot = Mock()
        robot.driver.get_screen_size.return_value = (960,540)
        task = UpgradeAllCharacters(robot, {'output':root, 'max_batches':2})
        task.ui = Mock()
        task.bulk = Mock(side_effect=observed)
        return task

    def test_equipment_return_notice_is_acknowledged_before_selection_page(self):
        notice = screen(20)
        notice.items += [TextBox('返还装备强化道具',1,[[400,35],[560,35],[560,55],[400,55]]),
                         TextBox('精炼结晶',1,[[350,120],[420,120],[420,140],[350,140]]),
                         TextBox('确认',1,[[450,468],[510,468],[510,488],[450,488]])]
        with tempfile.TemporaryDirectory() as root:
            robot = Mock()
            robot.driver.get_screen_size.return_value = (960,540)
            task = UpgradeAllCharacters(robot, {'output':root})
            task.ui = Mock()
            frames = iter([notice, screen(0)])
            def wait(predicate, description, timeout=None, handle=None):
                for s in frames:
                    if predicate(s):
                        return s
                    handle(s)
                raise EventUIError(description)
            task.ui.wait.side_effect = wait
            self.assertEqual(selected_count(task.bulk()), 0)
            task.ui.click.assert_called_once()
            self.assertEqual(task.ui.click.call_args.args[0].text, '确认')
            self.assertEqual(len(task.report['returned_items']), 1)

    def test_unknown_count_is_not_zero(self):
        self.assertIsNone(selected_count(screen()))
        self.assertEqual(selected_count(screen(0)), 0)
        self.assertEqual(selected_count(screen(20)), 20)

    def test_game_no_candidates_notice_skips_without_spending(self):
        s = screen()
        s.items += [TextBox('角色一览',1,[[40,10],[180,10],[180,50],[40,50]]),
                    TextBox('没有可一键强化的角色。',1,[[300,250],[650,250],[650,285],[300,285]])]
        with tempfile.TemporaryDirectory() as root:
            task = self.task(root, [])
            task.ui.capture.return_value = s
            self.assertFalse(task.enter())
            task.ui.click.assert_not_called()

    def test_zero_requires_second_read_and_disabled_confirmation(self):
        with tempfile.TemporaryDirectory() as root:
            task = self.task(root, [screen(0),screen(0),screen(0)])
            task.batches('auto')
            self.assertTrue(task.report['auto_exhausted'])
            self.assertFalse(task.report['history'])

    def test_zero_with_enabled_confirmation_stops(self):
        with tempfile.TemporaryDirectory() as root:
            task = self.task(root, [screen(0),screen(0),screen(0,True)])
            with self.assertRaises(EventUIError):
                task.batches('auto')
            self.assertNotIn('auto_exhausted',task.report)

    def test_disabled_nonempty_batch_never_confirms_spend(self):
        with tempfile.TemporaryDirectory() as root:
            task = self.task(root, [screen(20),screen(20)])
            with self.assertRaises(EventUIError):
                task.batches('auto')
            task.ui.click.assert_not_called()

    def test_no_completion_without_result_dialog(self):
        with tempfile.TemporaryDirectory() as root:
            task = self.task(root, [screen(20),screen(20,True)])
            task.ui.wait.side_effect = [screen(20),EventUIError('timeout')]
            with self.assertRaises(EventUIError):
                task.batches('auto')
            self.assertEqual(task.report['history'], [])

    def test_mode_popup_confirms_only_the_requested_mode(self):
        with tempfile.TemporaryDirectory() as root:
            task = self.task(root, [page('自动强化'), page('品级提升')])
            task.ui.capture.return_value = modes('品级提升')
            task.select_mode('rank')
            self.assertEqual([c.args[0] for c in task.ui.click.call_args_list],
                             [(110,414), MODE_OPTIONS['品级提升']])
            self.assertEqual(task.ui.expect_click.call_args.args[0], '确认')

    def test_mode_popup_never_confirms_unique_equipment_or_unknown_state(self):
        missing = {k: v for k, v in MODE_OPTIONS.items() if k != '专用装备强化'}
        self.assertIsNone(selected_modes(modes('品级提升', options=missing)))
        for observed in (modes('专用装备强化'), modes('品级提升','专用装备强化'), modes(), modes(options=missing)):
            with tempfile.TemporaryDirectory() as root:
                task = self.task(root, [page('自动强化')])
                task.ui.capture.return_value = observed
                with self.assertRaises(EventUIError):
                    task.select_mode('rank')
                self.assertEqual([c.args[0] for c in task.ui.expect_click.call_args_list], ['取消'])

    def test_current_mode_is_not_reopened(self):
        with tempfile.TemporaryDirectory() as root:
            task = self.task(root, [page('自动强化')])
            task.select_mode('auto')
            task.ui.click.assert_not_called()
