"""Daily team battle with a proven simulation before every real attack.

Low stages (A/B/C), where the roster far exceeds the boss, are kill-only:
one recommended team kills two bosses (normal kill, then extension). Stage D
and above run the separate damage-attack branch in ``team_battle_damage``.
"""
from __future__ import annotations

from hashlib import sha256
from datetime import datetime
from pathlib import Path

import cv2 as cv
import numpy as np

from .base import Event, EventNews, TimeLimitTask
from .options import validated_options
from .event_formation import EventFormation
from .registry import register
from ..game_ui.avatars import feature
from ..game_ui.avatar_assets import read_json
from ..constants import SERVER_TIMEZONE
from ..game_ui.screen import EventUI, EventUIError, normalized
from ..game_ui.special_equipment import auto_equip_special, cancel_special_equipment
from ..game_ui.team_battle import Boss, boss_detail, can_repeat, can_repeat_clear_time, damage_percent, map_bosses, map_stage, map_ready, meets_reference, normal_simulation_ready, parse_remaining_time, priority, recommendation_damage, recommendation_time, result_damage, validate_counter_transition
from ..run_session import clock as time, atomic_json


def validate_options(options: dict) -> dict:
    result = validated_options(options, 'TeamBattle',
        integers=(('timeout', 3600, 7200), ('battle_timeout', 220, 600),
                  ('max_real_attacks', 3, 3), ('damage_reference_percent', 70, 100),
                  ('damage_min_reference_percent', 5, 100), ('damage_candidates', 3, 10)),
        flags=(('simulation_only', False), ('rebuild_extension', False), ('damage_attacks', True)))
    limit = result.setdefault('max_simulations', 0)
    if type(limit) is not int or not 0 <= limit <= 400:
        raise ValueError('TeamBattle.max_simulations必须是0到400的整数；0表示仅受运行时限约束')
    failures = result.setdefault('max_boss_failures', 3)
    if type(failures) is not int or not 0 <= failures <= 100:
        raise ValueError('TeamBattle.max_boss_failures必须是0到100的整数；0表示不限制')
    return result


class BossChanged(EventUIError):
    """The guild changed the selected boss before its simulated plan was used."""


class AttackVoided(BossChanged):
    """Another member killed the boss first; the game refunds the attack."""


class TaskDeadline(EventUIError):
    """The task budget expired between safe actions."""


class StageAdvanced(TaskDeadline):
    """The guild entered stage D mid-run, before the next attack was sent."""


ORPHAN_EXTENSION = '__visible_extension_team__'
INCOMPLETE_TEAM = object()  # The real formation lost a member; try another team.
REBUILD_EXTENSION = '__rebuild_extension_team__'
MAX_RECOMMENDATION_SWIPES = 120
RECOMMENDATION_FACES = (224, 312, 402, 491, 581)


def centered_feature(picture):
    """Per-crop zero-mean portrait vector for cross-character comparisons.

    feature() subtracts a fixed 128, so shared card frames and overall
    brightness inflate the cosine between different characters. Removing
    each crop's own mean leaves the face pattern.
    """
    result = cv.resize(picture, (24, 24), interpolation=cv.INTER_AREA).astype(np.float32).reshape(-1)
    result -= result.mean()
    return result/max(float(np.linalg.norm(result)), 1e-6)


def portrait_features(crops):
    return dict(portraits=tuple(feature(crop) for crop in crops),
                centered=tuple(centered_feature(crop) for crop in crops))


def portrait_matches(face, centered, other_face, other_centered):
    """One identity rule for grouping, tried rows, and spent-member checks."""
    return float(face @ other_face) >= .92 and float(centered @ other_centered) >= .9


def portrait_groups_match(first, second):
    count = len(first['portraits'])
    if not count or not count == len(second['portraits']) == len(first.get('centered', ())) == len(second.get('centered', ())):
        return False
    return all(portrait_matches(a, ac, b, bc) for a, ac, b, bc in
               zip(first['portraits'], first['centered'], second['portraits'], second['centered']))


@register('team_battle')
class TeamBattle(TimeLimitTask):
    config_section = 'TeamBattle'
    # Stage D and above: normal attacks may deal damage instead of killing.
    damage_mode = False
    # Words that bar a recommended member. A stage D rehearsal only needs
    # owned members: today's real-attack restriction does not stop simulations.
    restricted_words = '未持有|限制实战|已参加团队'

    @staticmethod
    def map_clear(screen):
        # Reward chest animation leaves the map OCR visible behind a dark veil.
        return bool(map_ready(screen) and np.mean(screen.image[395:455, 300:665]) > 110)

    @staticmethod
    def valid(event_news: EventNews, args=None):
        if TeamBattle.event_valid(event_news.clanBattle):
            return TeamBattle, [event_news.clanBattle]
        return None

    @classmethod
    def prepare(cls, config, event: Event | None = None):
        validate_options(config.get(cls.config_section, {}))
        if event is None:
            from ..news import fetch_event_news
            event = fetch_event_news().clanBattle
        return (event,), {}, None if cls.event_valid(event) else {'status': 'unavailable'}

    def __init__(self, robot):
        super().__init__(robot)
        self.options = validate_options(self.task_options())
        self.ui = EventUI(self.driver, self.options.get('output', 'cache/daily/team_battle'))
        self.deadline = time.monotonic() + self.options['timeout']
        self.report = dict(status='running', battles=[], pending=[], simulations=[], attempts=0,
                           normal_attacks=0, extension_attacks=0)
        self.formation = EventFormation(self.ui)
        self.teams = {}
        self.recommendation_rows = []
        self.tried = set()
        self.tried_teams = set()
        self.spent = set()
        self.carry = None
        self.hint_path = None
        self.extension_target = None

    def load_extension_target(self, event):
        # This is only an ordering hint; never restore a simulated result or
        # authorize an attack from disk. Scope it to the server's 05:00 day.
        day = datetime.fromtimestamp(time.time()-5*3600, SERVER_TIMEZONE).date().isoformat()
        account = self.options.get('account_key', self.driver.device_name)
        key = sha256(f'{account}|{event.startTimestamp}|{event.endTimestamp}|{day}'.encode()).hexdigest()[:24]
        self.hint_path = Path(self.options.get('state_dir', 'cache/daily/team_battle_state'))/(key+'.json')
        hint = read_json(self.hint_path)
        if (isinstance(hint, dict) and type(hint.get('lane')) is int and 0 <= hint['lane'] < 5
                and type(hint.get('lap')) is int and hint['lap'] > 0):
            self.extension_target = hint

    def remember_extension_target(self, boss=None):
        self.extension_target = (dict(lane=boss.lane, lap=boss.lap, name=boss.name)
                                 if boss is not None else None)
        path = getattr(self, 'hint_path', None)
        if path is not None:
            atomic_json(path, self.extension_target or {})

    def extension_candidates(self, bosses, target=None):
        target = target or getattr(self, 'extension_target', None) or {}
        minimum = min(b.lap for b in bosses)
        return sorted((b for b in bosses if b.current_hp is not None and b.current_hp > 0),
                      key=lambda b: (b.lane == target.get('lane') and b.lap > target.get('lap', 0),
                                     priority(b, minimum)), reverse=True)

    def save_report(self):
        atomic_json(self.ui.output/'report.json', self.report)

    def log(self, message: str) -> None:
        print('[团队战] '+message, flush=True)

    def check_deadline(self):
        if time.monotonic() >= self.deadline:
            raise TaskDeadline('团队战任务达到运行时限，剩余挑战待下次运行')

    def reject_recommendation(self, reason, **details):
        from ..run_session import emit
        counts = self.report.setdefault('candidate_rejections', {})
        counts[reason] = counts.get(reason, 0)+1
        emit('team_battle.recommendation', decision='rejected', reason=reason, **details)

    def popup(self, screen) -> bool:
        """Dismiss only a visible modal button, including the two first-entry dialogs."""
        if self.recover_defeated_boss(screen):
            return True
        if screen.find('报酬确认', (300, 0, 655, 85), exact=True):
            button = screen.find('确认', (365, 440, 590, 520), exact=True)
            if button:
                self.ui.click(button)
                return True
        if screen.find('首领魔物等级.*提升', (240, 110, 720, 180)):
            button = screen.find('关闭', (350, 335, 610, 410), exact=True)
            if button:
                self.ui.click(button)
                return True
        if screen.find('剩余时间返还通知', (300, 110, 655, 190), exact=True):
            button = screen.find('关闭', (365, 335, 590, 415), exact=True)
            if button:
                self.ui.click(button)
                return True
        button = screen.find('关闭|确认|我知道了', (320, 390, 680, 525), exact=True)
        if self.map_clear(screen) and (button is None or normalized(button.text) != '关闭'):
            return False
        if button and (screen.find('团队战|行会模式|CP|挑战次数|玩法说明')
                       or screen.find('关闭', (320, 390, 680, 525), exact=True)):
            self.ui.save('team_battle_entry_dialog', screen)
            self.ui.click(button)
            return True
        if not map_ready(screen) and screen.find('团队战|玩法说明|行会模式'):
            close = screen.find('关闭|×|X', (780, 15, 955, 130), exact=True)
            if close:
                self.ui.save('team_battle_entry_dialog', screen)
                self.ui.click(close)
                return True
        return False

    def recover_defeated_boss(self, screen):
        title = screen.find('错误提示', (300, 115, 660, 175), exact=True)
        body = screen.find('该怪物已被讨伐[。.]?', (300, 235, 660, 295), exact=True)
        confirm = screen.find('确认', (370, 340, 590, 405), exact=True)
        if not (title and body and confirm and min(title.score, body.score, confirm.score) >= .95):
            return False
        self.ui.save('team_battle_boss_defeated', screen)
        self.ui.click(confirm)
        for _ in range(20):
            current = self.ui.capture()
            if self.map_clear(current):
                return True
            if self.recommendation_list(current):
                self.ui.expect_click('关闭', (375, 445, 585, 510), exact=True)
            elif current.find('魔物详情', (25, 15, 245, 78), exact=True):
                self.ui.expect_click('取消', (560, 425, 755, 505), exact=True)
            else:
                time.sleep(.5)
        raise EventUIError('首领已被讨伐提示关闭后未返回地图')

    def enter(self):
        for _ in range(50):
            self.check_deadline()
            screen = self.ui.capture()
            if cancel_special_equipment(self.ui, screen):
                continue
            if self.popup(screen):
                continue
            if self.map_clear(screen):
                return screen
            button = self.settled_result_next(screen)
            if button is not None:
                # A finished battle's count is already spent; leaving the
                # result page never replays it. Reconcile on the map.
                self.ui.save('team_battle_recovered_result', screen)
                self.ui.click(button)
                time.sleep(1)
                continue
            if self.recommendation_list(screen):
                self.ui.expect_click('关闭', (375, 445, 585, 510), exact=True)
            elif self.formation_ready(screen):
                self.ui.expect_click('取消', (630, 425, 775, 500), exact=True)
            elif screen.find('魔物详情', (25, 15, 245, 78), exact=True):
                self.ui.expect_click('取消', (560, 425, 755, 505), exact=True)
            elif screen.find('冒险', (30, 0, 175, 65), exact=True):
                entry = screen.find('团队战', (790, 210, 950, 355), exact=True)
                if not entry:
                    return None
                self.ui.click(entry)
            elif screen.find('冒险', (475, 475, 595, 535), exact=True):
                self.ui.click(screen.find('冒险', (475, 475, 595, 535), exact=True))
            elif (screen.find('点击屏幕开始游戏', (260, 450, 710, 535), exact=True)
                  and screen.find('主菜单', (0, 460, 200, 540), exact=True)):
                # A standalone run can start on the title screen; login and
                # its announcements are shared home navigation.
                from .task_home import ToHomePage
                ToHomePage(self.robot).run(timeout=180)
            else:
                time.sleep(.6)
        raise EventUIError('团队战入口或首次弹窗无法确认')

    def map(self):
        for _ in range(35):
            self.check_deadline()
            screen = self.ui.capture()
            if self.map_clear(screen):
                return screen
            if self.popup(screen):
                continue
            time.sleep(.5)
        raise EventUIError('团队战地图未恢复')

    def count(self, screen, roi):
        value = self.ui.number(screen, roi)
        if value is None or not 0 <= value <= 3:
            raise EventUIError('团队战次数无法确认')
        return value

    def counts(self, screen):
        # Exclude the label edge and dotted underline from both numeric crops;
        # they can turn a visible 0 or 1 into a low-confidence glyph.
        return self.count(screen, (408, 396, 430, 415)), self.count(screen, (562, 396, 583, 415))

    def open_boss(self, boss: Boss, *, screen=None):
        if screen is None:
            screen = self.map()
        elif not self.map_clear(screen):
            raise EventUIError('首领扫描起始地图未确认')
        visible = next((b for b in map_bosses(screen) if b.lane == boss.lane and b.lap == boss.lap), None)
        if visible is None:
            raise BossChanged('目标首领已变化，停止使用旧模拟战结果')
        def refresh_after_popup(s):
            if self.popup(s):
                raise BossChanged('打开首领期间行会奖励或阶段刷新，重新读取地图')
        loading = '正在进行数据连接|加载中'
        if screen.find(loading):
            # A tap during the data connection is dropped (2026-11-29).
            screen = self.ui.wait(lambda s: self.map_clear(s) and not s.find(loading),
                                  '团队战地图加载完成', handle=refresh_after_popup)
        detail_page = None
        for _ in range(3):
            self.ui.click((visible.x, visible.y))
            idle_since = None
            end = time.monotonic() + 15
            while time.monotonic() < end:
                self.check_deadline()
                observed = self.ui.capture()
                if observed.find('魔物详情', (25, 15, 245, 78), exact=True):
                    detail_page = observed
                    break
                refresh_after_popup(observed)
                if self.map_clear(observed) and not observed.find(loading):
                    # Only a settled map with no detail means the tap was lost.
                    idle_since = idle_since or time.monotonic()
                    if time.monotonic() - idle_since >= 3:
                        break
                else:
                    idle_since = None
                time.sleep(.5)
            if detail_page is not None:
                break
        if detail_page is None:
            self.ui.save('team_battle_boss_tap_lost')
            raise EventUIError('团队战魔物详情未打开：点击首领三次均无响应')
        screen = detail_page
        detail = boss_detail(screen, visible, self.ui)
        from ..run_session import emit
        emit('team_battle.boss', lane=detail.lane, lap=detail.lap,
             current_hp=detail.current_hp, maximum_hp=detail.maximum_hp)
        return detail, screen

    def all_bosses(self, screen):
        for _ in range(3):
            result = []
            try:
                for boss in map_bosses(screen):
                    detail, observed = self.open_boss(boss, screen=screen)
                    result.append(detail)
                    cancel = observed.find('取消', (560, 425, 755, 505), exact=True)
                    if cancel is not None and cancel.score >= .95:
                        self.ui.click(cancel)
                    else:
                        self.ui.expect_click('取消', (560, 425, 755, 505), exact=True)
                    # Reuse only the map just observed after this navigation;
                    # later preparation still captures and verifies fresh HP.
                    screen = self.map()
                return result
            except BossChanged:
                screen = self.map()
        raise EventUIError('首领列表连续刷新，未能取得一致的地图状态')

    def wait_bosses(self, screen):
        bosses = self.all_bosses(screen)
        if bosses:
            return screen, bosses
        # Other guild members can defeat all five bosses while this task is
        # entering. The map briefly has only chests, then reward/stage dialogs,
        # before the next lap becomes visible.
        defeated = len(screen.all('已击败', (0, 170, 960, 360)))
        limit = min(self.deadline, time.monotonic() + (300 if defeated >= 3 else 20))
        while time.monotonic() < limit:
            time.sleep(2)
            screen = self.map()
            bosses = self.all_bosses(screen)
            if bosses:
                return screen, bosses
        return screen, []

    def mode(self, screen, simulate: bool):
        is_simulation = bool(screen.find('设定为模拟战|模拟战无法获得报酬', (245, 395, 900, 480)))
        if is_simulation != simulate:
            target = '模拟战' if simulate else '实战'
            button = screen.find(target, (690, 84, 925, 132), exact=True)
            if not button:
                raise EventUIError('团队战模式切换按钮未知')
            self.ui.click(button)
            screen = self.ui.capture()
        is_simulation = bool(screen.find('设定为模拟战|模拟战无法获得报酬', (245, 395, 900, 480)))
        if is_simulation != simulate:
            raise EventUIError('团队战模拟/实战模式未核对')
        return screen

    def team(self, screen):
        if not screen.find('队伍编组', (300, 0, 650, 70), exact=True):
            raise EventUIError('推荐队伍未进入编队页面')
        if (screen.find('未编组', (35, 420, 590, 490), exact=True)
                or len(self.formation.occupied_slots(screen)) != 5):
            return None
        # The in-game recommendation selects the members. The five observed
        # portraits bind that selection to simulation/real formation; OCR names
        # are report annotations, never the identity or occupancy gate.
        labels = tuple(normalized(screen.text((x-48, 399, x+47, 426))) or None
                       for x, _ in self.formation.slots)
        crops = [screen.image[428:470, x-30:x+32] for x, _ in self.formation.slots]
        observed = portrait_features(crops)
        for key, prior in self.teams.items():
            if portrait_groups_match(observed, prior):
                prior['labels'] = tuple(old or new for old, new in zip(prior['labels'], labels))
                return key
        key = f'team-{1 + max((int(old[5:]) for old in self.teams if old.startswith("team-")
                                 and old[5:].isdigit()), default=0)}'
        self.teams[key] = dict(labels=labels, **observed)
        return key

    def unavailable_team(self, key):
        """Reject a team sharing a portrait with a team spent in this run.

        Cross-character pairs must also match after removing each crop's
        mean; the fixed-offset cosine alone can match similar card frames or
        costumes of different characters. In-game participation marks remain
        the authority for members spent by another process.
        """
        chosen = self.teams[key]
        for old_key in self.spent:
            old = self.teams[old_key]
            if any(len(row.get('centered', ())) != len(row['portraits']) for row in (chosen, old)):
                raise EventUIError('参战头像身份特征不完整，停止沿用旧头像判断')
            for i, face in enumerate(chosen['portraits']):
                for j, old_face in enumerate(old['portraits']):
                    if portrait_matches(face, chosen['centered'][i], old_face, old['centered'][j]):
                        return True
        return False

    def used_member_marked(self, screen):
        roi = (35, 465, 585, 515)
        if screen.find('参加团队|限制实战', roi):
            return True
        # Participation banners can be yellow or green. Red portraits and fire
        # attribute icons are not evidence of prior participation.
        enlarged = self.ui.read_region(screen, roi)
        return bool(enlarged.find('参加团队|限制实战', roi))

    def known_short(self, names, reference, seconds=None) -> bool:
        """This run already simulated these five below the damage standard."""
        best = getattr(self, 'damage_results', {}).get(names)
        if best is None:
            return False
        return best*100 < reference*damage_percent(
            self.options.get('damage_reference_percent', 70), seconds)

    def recommendation_signature(self, screen, button):
        center = button.center[1]-33
        if center-24 < 185 or center+24 > 421:
            return None
        faces = portrait_features([screen.image[center-20:center+20, x-22:x+22]
                                   for x in RECOMMENDATION_FACES])
        for index, prior in enumerate(self.recommendation_rows):
            if portrait_groups_match(faces, prior):
                return index
        self.recommendation_rows.append(faces)
        return len(self.recommendation_rows)-1

    @classmethod
    def recommendation_text_restricted(cls, screen, button, words=None):
        center = button.center[1]-33
        return screen.find(words or cls.restricted_words, (175, center-50, 625, center+50))

    @staticmethod
    def recommendation_gray_slots(screen, button):
        """Indexes of low-colour portraits; empty slots are gray, but so can
        be white or silver characters inside a silver frame."""
        center = button.center[1]-33
        if center-24 < 185 or center+24 > 421:
            return None
        gray = []
        for index, x in enumerate(RECOMMENDATION_FACES):
            patch = cv.cvtColor(screen.image[center-24:center+24, x-22:x+22], cv.COLOR_BGR2HSV)
            if float(np.mean((patch[:, :, 1] > 55) & (patch[:, :, 2] > 80))) < .15:
                gray.append(index)
        return gray

    @classmethod
    def recommendation_owned(cls, screen, button):
        """A missing character is an empty gray portrait in the recommendation row."""
        gray = cls.recommendation_gray_slots(screen, button)
        return gray == [] and not cls.recommendation_text_restricted(screen, button)

    def recommendation_restricted(self, screen, button):
        # The portrait badges are too small for reliable full-frame OCR.
        center = button.center[1]-33
        roi = (175, center-35, 625, center+35)
        enlarged = self.ui.read_region(screen, roi)
        return enlarged.find(self.restricted_words, roi)

    @staticmethod
    def recommendation_list(screen):
        return bool(screen.find('推荐编组', (380, 15, 570, 70), exact=True)
                    and screen.find('高级', (520, 145, 745, 180), exact=True))

    @staticmethod
    def recommendation_save_state(screen, button):
        """Locate this row's save checkbox and read its blue check mark."""
        y = button.center[1]
        label = screen.find('保存队伍', (810, max(185, y-70), 910, y-25), exact=True)
        if label is None:
            raise EventUIError('推荐队伍保存开关无法定位')
        x, check_y = round(label.center[0]), round(label.center[1]+39)
        if not (835 <= x <= 880 and 220 <= check_y <= 420):
            raise EventUIError('推荐队伍保存开关位置异常')
        patch = cv.cvtColor(screen.image[check_y-8:check_y+8, x-8:x+8], cv.COLOR_BGR2HSV)
        blue = float(np.mean((patch[:, :, 0] > 90) & (patch[:, :, 0] < 130)
                             & (patch[:, :, 1] > 100) & (patch[:, :, 2] > 60)))
        if blue >= .25:
            return (x, check_y), True
        if blue <= .08:
            return (x, check_y), False
        raise EventUIError('推荐队伍保存开关状态无法确认')

    def ensure_recommendation_unsaved(self, screen, button):
        position, saved = self.recommendation_save_state(screen, button)
        if saved:
            self.ui.click(position)
            self.ui.wait(lambda s: self.recommendation_list(s)
                         and self.recommendation_save_state(s, button)[1] is False,
                         '取消保存推荐队伍', timeout=8)

    @staticmethod
    def recommendation_scroll_position(screen):
        # The blue thumb is fixed at x=922 on the tested 960x540 layout.
        column = cv.cvtColor(screen.image[190:414, 920:925], cv.COLOR_BGR2HSV)
        blue = ((column[:, :, 0] > 90) & (column[:, :, 0] < 130)
                & (column[:, :, 1] > 80) & (column[:, :, 2] > 80))
        rows = np.flatnonzero(np.count_nonzero(blue, axis=1) >= 3)
        if len(rows) < 5:
            return None
        return int(rows[0]+190), int(rows[-1]+190)

    @classmethod
    def recommendation_at_end(cls, screen, *, up: bool) -> bool:
        position = cls.recommendation_scroll_position(screen)
        return bool(position and (position[1] >= 409 if up else position[0] <= 196))

    def scroll_recommendations(self, *, up: bool) -> bool:
        before = self.ui.capture()
        if not self.recommendation_list(before):
            raise EventUIError('推荐编组列表已离开，停止滑动')
        old_position = self.recommendation_scroll_position(before)
        old = sha256(before.image[185:425, 35:915].tobytes()).digest()
        # The damage column has no portrait hit target. Portraits may open a
        # character page when held by a swipe.
        start, end = ((120, 395), (120, 210)) if up else ((120, 210), (120, 395))
        for _ in range(2):
            self.check_deadline()
            self.ui.swipe(start, end, duration=450)
            time.sleep(.8)
            after = self.ui.wait(lambda s: self.recommendation_list(s)
                                 or s.find('角色强化', (30, 0, 195, 65), exact=True),
                                 '推荐列表滑动后页面', timeout=8)
            if not self.recommendation_list(after):
                raise EventUIError('推荐列表滑动进入角色页面，停止后续输入')
            new_position = self.recommendation_scroll_position(after)
            if old_position is not None and new_position is not None:
                if new_position != old_position:
                    return True
            elif sha256(after.image[185:425, 35:915].tobytes()).digest() != old:
                return True
            if self.recommendation_at_end(after, up=up):
                return False
        raise EventUIError('推荐列表滑动未生效且未确认到达边界，未按候选耗尽处理')

    def recommendation(self, wanted=None, boss_hp=None, *, use_extension=False, returned_time=None,
                       boss_full=False, boss_max=None):
        """Use advanced recommendations; a missing or occupied member rejects the row."""
        self.ui.expect_click('推荐编组', (770, 20, 925, 70), exact=True)
        screen = self.ui.wait(lambda s: s.find('推荐编组', (380, 15, 570, 70), exact=True), '团队战推荐编组')
        advanced = screen.find('高级', (520, 145, 745, 180), exact=True)
        if not advanced:
            raise EventUIError('推荐编组高级标签未知')
        self.ui.click(advanced)
        for refresh_pass in range(2):
            still_count = 0
            for _ in range(MAX_RECOMMENDATION_SWIPES):
                self.check_deadline()
                screen = self.ui.capture()
                if not self.recommendation_list(screen):
                    raise EventUIError('推荐编组列表已离开，停止滑动')
                buttons = sorted(screen.all('使用', (625, 195, 800, 425)),
                                 key=lambda button: recommendation_time(screen, button.center[1]) or 10_000)
                for button in buttons:
                    signature = self.recommendation_signature(screen, button)
                    if signature is None:
                        continue
                    estimate = recommendation_time(screen, button.center[1], self.ui)
                    reference = recommendation_damage(screen, button.center[1], self.ui)
                    # A row at the bottom can show "使用" while its damage or time
                    # is clipped. Revisit it after a short scroll instead of
                    # recording it as a rejected recommendation. Stage D rows
                    # show only the reference damage, never a clear time.
                    if reference is None or (estimate is None and not self.damage_mode):
                        # Stage D rows keep their damage beside fully visible
                        # portraits, so this is an unread number, not clipping.
                        # It used to vanish without a trace (2026-11-28): keep
                        # one frame per row so wrongly skipped teams are checkable.
                        logged = self.__dict__.setdefault('unreadable_rows', set())
                        if self.damage_mode and signature not in logged:
                            logged.add(signature)
                            from ..run_session import emit
                            emit('team_battle.recommendation', decision='unreadable',
                                 reason='推荐行参考伤害或讨伐时间未读出', row=signature,
                                 evidence=str(self.ui.save(f'team_battle_unreadable_{signature}', screen)))
                        continue
                    if (self.damage_mode and wanted is None
                            and (estimate is not None or (boss_max and reference*2 > boss_max))):
                        # Stage D rows show only damage; a clear time marks
                        # another account's kill record, no damage reference.
                        # Rows near full HP without a time are kills as well:
                        # their teams dealt under 1M in simulation (2026-11-28).
                        self.reject_recommendation('D阶段击杀记录行', reference_damage=reference,
                                                   estimated_seconds=estimate)
                        self.tried.add(f'{signature}-{reference}-{estimate}')
                        continue
                    # Damage/time belong to the source record. Rejecting that
                    # record must not blacklist every row with the same portraits.
                    signature = f'{signature}-{reference}-{estimate}'
                    if signature in self.tried and wanted is None:
                        continue
                    if boss_hp is not None and reference > boss_hp and not self.damage_mode:
                        self.reject_recommendation('参考伤害超过当前血量', reference_damage=reference,
                                                   current_hp=boss_hp, estimated_seconds=estimate)
                        self.tried.add(signature)
                        continue
                    # The damage-sorted list ends in low-level records: passing
                    # 70% of a tiny reference must not spend an attack.
                    if (self.damage_mode and boss_max
                            and reference*100 < boss_max*self.options.get('damage_min_reference_percent', 5)):
                        self.reject_recommendation('参考伤害低于首领最大血量下限', reference_damage=reference,
                                                   maximum_hp=boss_max)
                        self.tried.add(signature)
                        continue
                    # A/B/C normal attacks are kill-only: a killing row exists
                    # and earns the extension. Stage D accepts damage rows.
                    if (not use_extension and not self.damage_mode
                            and boss_hp is not None and reference < boss_hp):
                        self.reject_recommendation('参考伤害不足以击杀', reference_damage=reference,
                                                   current_hp=boss_hp, estimated_seconds=estimate)
                        self.tried.add(signature)
                        continue
                    if (boss_hp is not None and reference == boss_hp and not self.damage_mode
                            and not can_repeat_clear_time(estimate)):
                        self.reject_recommendation('参考耗时不满足双刀预算', reference_damage=reference,
                                                   current_hp=boss_hp, estimated_seconds=estimate)
                        self.tried.add(signature)
                        continue
                    gray = self.recommendation_gray_slots(screen, button)
                    if gray is None:
                        continue
                    hit = (self.recommendation_text_restricted(screen, button, self.restricted_words)
                           or self.recommendation_restricted(screen, button))
                    if hit:
                        # Keep the frame and the matched words: the banner
                        # blinks, so the decision must be checkable later.
                        evidence = str(self.ui.save(f'team_battle_restricted_{signature}', screen))
                        self.reject_recommendation('推荐缺员或角色受限', reference_damage=reference,
                                                   matched=hit.text, at=[int(v) for v in hit.center],
                                                   evidence=evidence)
                        self.tried.add(signature)
                        continue
                    if gray:
                        # Colour alone is not proof of a missing member. The
                        # formation page counts occupied slots and reads the
                        # participation banner before any simulation starts.
                        from ..run_session import emit
                        emit('team_battle.recommendation', decision='verify_in_formation',
                             reason='推荐头像低饱和度但无缺员文字', gray_slots=gray,
                             reference_damage=reference)
                        counts = self.report.setdefault('gray_portrait_checks', {})
                        counts['formation_checked'] = counts.get('formation_checked', 0)+1
                    self.ensure_recommendation_unsaved(screen, button)
                    self.ui.click(button)
                    time.sleep(1.5)
                    formation = self.ui.wait(lambda s: self.formation_ready(s)
                                             or s.find('确认使用延长时间', (300, 0, 650, 75), exact=True)
                                             or (s.find('未持有|无法使用|无法编组', (250, 135, 750, 395))
                                                 and s.find('关闭|确认|取消', (250, 370, 720, 525), exact=True)
                                                 and not s.find('队伍编组', (300, 0, 650, 70), exact=True)),
                                             '推荐队伍使用', timeout=15)
                    if use_extension or formation.find('确认使用延长时间', (300, 0, 650, 75), exact=True):
                        formation = self.confirm_challenge(formation, use_extension=use_extension,
                            returned_time=returned_time, preserve_team=use_extension)
                    if not self.formation_ready(formation):
                        self.tried.add(signature)
                        close = formation.find('关闭|确认|取消', (250, 370, 720, 525), exact=True)
                        if not close:
                            raise EventUIError('推荐队伍不可用弹窗缺少可识别关闭按钮')
                        self.ui.click(close)
                        self.back_to_recommendations('推荐队伍不可用返回')
                        continue
                    names = self.team(formation)
                    reason = None
                    if names is None:
                        reason = '编队实际不足五人'
                    elif wanted is not None and names != wanted:
                        reason = '五头像与目标队伍不符'
                    elif wanted is None and names in self.tried_teams:
                        reason = '同一五头像队伍已经模拟'
                    elif self.unavailable_team(names):
                        reason = '头像与本次已参战成员重复'
                    elif self.damage_mode and self.known_short(
                            names, reference, self.extension_time if use_extension else None):
                        # A simulation is ~90 s: never repeat one that fell short.
                        reason = '本次运行已模拟且伤害不足'
                    elif self.restricted_words != '未持有' and self.used_member_marked(formation):
                        reason = '编队显示已参战或限制实战文字'
                    if reason is None:
                        self.teams[names]['estimated_seconds'] = estimate
                        self.teams[names]['reference_damage'] = reference
                        self.tried.add(signature)
                        self.tried_teams.add(names)
                        return names
                    evidence = str(self.ui.save(f'team_battle_rejected_{signature}', formation))
                    self.reject_recommendation(reason, team=names, evidence=evidence)
                    self.log('推荐队伍跳过：'+reason)
                    self.tried.add(signature)
                    self.ui.expect_click('取消', (630, 425, 775, 500), exact=True)
                    screen = self.back_to_recommendations('返回推荐编组')
                if self.recommendation_at_end(self.ui.capture(), up=True):
                    break
                if self.scroll_recommendations(up=True):
                    still_count = 0
                else:
                    still_count += 1
                    if still_count >= 2:
                        break
            else:
                raise EventUIError('推荐列表超过翻页上限，未确认已检查到底部')
            if refresh_pass == 0:
                self.check_deadline()
                self.ui.expect_click('列表更新', (780, 445, 925, 510), exact=True)
                time.sleep(.8)
                self.ui.wait(self.recommendation_list, '推荐列表更新后页面', timeout=10)
                # Updating may leave the list at its old position. Return to
                # the first row before scanning the new queue.
                still_count = 0
                for _ in range(MAX_RECOMMENDATION_SWIPES):
                    self.check_deadline()
                    if self.recommendation_at_end(self.ui.capture(), up=False):
                        break
                    if self.scroll_recommendations(up=False):
                        still_count = 0
                    else:
                        still_count += 1
                        if still_count >= 2:
                            break
                else:
                    raise EventUIError('更新后推荐列表超过回顶部上限')
        self.ui.expect_click('关闭', (375, 445, 585, 510), exact=True)
        return None

    def back_to_recommendations(self, description):
        """Return to the list after leaving a recommended formation.

        While an extension is held, 「取消」 goes back to the challenge choice
        that opened the formation (2026-12-29), covering the list title."""
        listed = lambda s: s.find('推荐编组', (380, 15, 570, 70), exact=True)
        choice = lambda s: s.find('确认使用延长时间', (300, 0, 650, 75), exact=True)
        screen = self.ui.wait(lambda s: listed(s) or choice(s), description)
        if choice(screen):
            self.ui.expect_click('关闭', (375, 445, 585, 510), exact=True)
            screen = self.ui.wait(listed, description)
        return screen

    def equipped(self, names):
        result = auto_equip_special(self.ui, list(self.teams[names]['labels']))
        if result['unknown']:
            raise EventUIError('推荐队伍的特别装备槽位无法核对')
        return result

    @staticmethod
    def formation_ready(screen):
        return bool(screen.find('队伍编组', (300, 0, 650, 70), exact=True)
                    and not screen.find('魔物详情', (25, 15, 245, 78), exact=True)
                    and not screen.find('确认使用延长时间', (300, 0, 650, 75), exact=True))

    def reject_incomplete_real_team(self, screen):
        occupied = len(self.formation.occupied_slots(screen))
        blank = screen.find('未编组', (35, 420, 590, 490), exact=True)
        missing = screen.find('编组成员不足5名角色[。.]?', (580, 395, 930, 435), exact=True)
        empty = (occupied == 0 and screen.find('总战力', (390, 370, 485, 410), exact=True)
                 and self.ui.number(screen, (565, 378, 588, 401)) == 0)
        if not self.formation_ready(screen) or not (empty or ((blank or missing) and (occupied < 5 or blank))):
            return False
        self.ui.save('team_battle_incomplete_real_team_'+str(len(self.report['simulations'])), screen)
        self.log('模拟队伍在实战编队缺员，未开战；跳过该队伍')
        self.ui.expect_click('取消', (630, 425, 775, 500), exact=True)
        self.ui.wait(lambda s: s.find('魔物详情', (25, 15, 245, 78), exact=True),
                     '缺员编队返回首领详情')
        self.ui.expect_click('取消', (560, 425, 755, 505), exact=True)
        self.map()
        return True

    def open_formation(self, *, use_extension: bool = False, returned_time: int | None = None,
                       preserve_team: bool = False):
        self.ui.expect_click('挑战', (755, 420, 920, 500), exact=True)
        screen = self.ui.wait(lambda s: self.formation_ready(s)
                              or s.find('确认使用延长时间', (300, 0, 650, 75), exact=True),
                              '团队战挑战方式')
        return self.confirm_challenge(screen, use_extension=use_extension, returned_time=returned_time,
                                      preserve_team=preserve_team)

    def confirm_challenge(self, screen, *, use_extension=False, returned_time=None, preserve_team=False):
        if screen.find('确认使用延长时间', (300, 0, 650, 75), exact=True):
            if use_extension:
                value = screen.find(r'\d:\d{2}', (300, 178, 360, 215), exact=True)
                if value is None:
                    raise EventUIError('延长挑战的可用时间无法确认')
                minutes, seconds = map(int, normalized(value.text).split(':'))
                if seconds >= 60 or not 0 < minutes*60+seconds <= 90:
                    raise EventUIError('延长挑战时间无效')
                self.extension_time = minutes*60+seconds
                if returned_time is not None and self.extension_time != returned_time:
                    raise EventUIError('延长挑战时间与上次实战回执不一致')
                patch = cv.cvtColor(screen.image[379:410, 346:381], cv.COLOR_BGR2HSV)
                checked = float(np.mean((patch[:, :, 0] > 85) & (patch[:, :, 0] < 120)
                                        & (patch[:, :, 1] > 90) & (patch[:, :, 2] > 100))) > .12
                if checked == preserve_team:
                    self.ui.click((363, 393))
                self.ui.expect_click('挑战', (590, 145, 700, 215), exact=True)
            else:
                self.ui.expect_click('挑战', (590, 260, 700, 330), exact=True)
            screen = self.ui.wait(self.formation_ready,
                                  '团队战编队')
        elif use_extension:
            raise EventUIError('额外挑战没有显示延长时间选择')
        time.sleep(1.5)
        screen = self.ui.capture()
        if not self.formation_ready(screen):
            screen = self.ui.wait(self.formation_ready, '团队战编队过渡完成')
        return screen

    def battle(self, simulate: bool, names, *, use_extension: bool = False,
               reference_damage: int | None = None, boss_hp: int | None = None):
        screen = self.ui.capture()
        label = '模拟战开始' if simulate else '战斗开始'
        button = screen.find(label, (775, 415, 940, 495), exact=True)
        if not screen.blue_button(button):
            raise EventUIError('团队战开战按钮不可用；未确认可用五人队伍')
        self.ui.save('team_battle_before_'+('simulation' if simulate else 'real'), screen)
        self.ui.click(button)
        started_at = time.monotonic()
        deadline = time.monotonic() + self.options['battle_timeout']
        started = False
        while time.monotonic() < deadline:
            screen = self.ui.capture()
            if simulate and self.recover_defeated_boss(screen):
                raise BossChanged('模拟目标已被讨伐，刷新地图并丢弃旧队伍结果')
            text = normalized(screen.text())
            if screen.find('团队战开始确认', (300, 0, 650, 75), exact=True):
                if simulate or not use_extension or not screen.find('要使用返还时间进行团队战吗', (285, 65, 690, 115)):
                    raise EventUIError('团队战开战确认与选定的挑战方式不符')
                confirm = screen.find('战斗', (475, 445, 705, 520), exact=True)
                if confirm is None:
                    patch = cv.cvtColor(screen.image[458:495, 545:645], cv.COLOR_BGR2HSV)
                    if float(np.mean((patch[:, :, 0] > 85) & (patch[:, :, 0] < 120)
                                     & (patch[:, :, 1] > 90) & (patch[:, :, 2] > 180))) < .5:
                        raise EventUIError('延长挑战最终确认按钮不可用')
                    confirm = (590, 478)
                elif not screen.blue_button(confirm):
                    raise EventUIError('延长挑战最终确认按钮不可用')
                self.ui.save('team_battle_extension_confirm', screen)
                self.ui.click(confirm)
                started_at = time.monotonic()
                continue
            if not simulate and self.voided_attack(screen):
                self.map_after_battle()
                raise AttackVoided('其他成员先击败了首领，本次实战未消耗挑战次数；刷新地图重新选择')
            if not simulate and screen.find('获得挑战报酬', (300, 95, 720, 215)):
                self.ui.save('team_battle_reward', screen)
                self.ui.click((480, 390))
                continue
            if ('模拟战中' if simulate else '伤害合计') in text and screen.find('菜单', (840, 0, 960, 60), exact=True):
                started = True
            settled_win = bool(screen.find('WIN|战斗胜利', (275, 70, 685, 250))
                               or (screen.find('伤害比例', (330, 430, 545, 510))
                                   and screen.find('100[.]00%', (450, 440, 575, 510))
                                   and screen.find('返还时间', (685, 420, 850, 475))))
            if settled_win:
                if simulate and '模拟战的战斗结果' not in text:
                    time.sleep(.4)
                    continue
                remaining = parse_remaining_time(screen, self.ui) if not use_extension else None
                if remaining is None and not use_extension:
                    time.sleep(.4)
                    continue
                next_button = screen.find('下一步', (700, 445, 920, 520), exact=True)
                if next_button is None:
                    time.sleep(.4)
                    continue
                evidence = str(self.ui.save('team_battle_win_'+str(len(self.report['simulations'])+len(self.report['battles'])), screen))
                elapsed_wall = time.monotonic() - started_at
                self.ui.click(next_button)
                self.map_after_battle()
                return dict(win=True, remaining=remaining, elapsed_wall=round(elapsed_wall, 1),
                            reference_met=meets_reference(None, reference_damage, boss_hp, True),
                            evidence=evidence)
            if (screen.find('RESULT', (300, 0, 680, 140), exact=True)
                    and screen.find('伤害比例', (330, 430, 545, 510))
                    and (not simulate or screen.find('模拟战的战斗结果', (300, 425, 690, 475)))):
                ratio = screen.find(r'\d{1,3}(?:\.\d+)?%', (450, 440, 575, 510), exact=True)
                next_button = screen.find('下一步', (690, 435, 935, 520), exact=True)
                if ratio and next_button:
                    damage_ratio = float(normalized(ratio.text)[:-1])
                    if 0 <= damage_ratio < 100:
                        actual_damage = result_damage(screen)
                        if actual_damage is None:
                            # The result stays up: read the next frame. The
                            # battle deadline still bounds an unreadable one.
                            time.sleep(.4)
                            continue
                        evidence = str(self.ui.save('team_battle_'+('simulation' if simulate else 'real')
                                                    +'_partial_'+str(len(self.report['simulations'])
                                                                     +len(self.report['battles'])), screen))
                        self.ui.click(next_button)
                        self.map_after_battle()
                        return dict(win=False, damage_ratio=damage_ratio,
                                    actual_damage=actual_damage,
                                    reference_met=meets_reference(actual_damage, reference_damage,
                                                                  boss_hp, False), evidence=evidence)
            if (screen.find('LOSE|战斗失败|TIMEUP|时间到', (230, 50, 740, 360), exact=True)
                    and screen.find('下一步', (690, 435, 935, 520), exact=True)
                    and not screen.find('菜单', (840, 0, 960, 60), exact=True)):
                evidence = str(self.ui.save('team_battle_loss', screen))
                next_button = screen.find('下一步', (690, 435, 935, 520), exact=True)
                if next_button:
                    self.ui.click(next_button)
                    self.map_after_battle()
                return dict(win=False, evidence=evidence)
            if started and self.map_clear(screen):
                raise EventUIError('战斗返回地图但结算未确认')
            time.sleep(.4)
        raise EventUIError('团队战战斗结果超时；实战不得自动撤退')

    def voided_attack(self, screen) -> bool:
        """Observed 2026-11-26: a finished real attack on a boss another member
        killed first ends in 「战斗结果确认」 instead of a result screen."""
        title = screen.find('战斗结果确认', (300, 100, 660, 185), exact=True)
        body = screen.find('其他成员已经击败了这个魔物', (300, 225, 660, 280))
        refund = screen.find('不会消耗挑战次数', (300, 255, 660, 300))
        confirm = screen.find('确认', (370, 335, 590, 410), exact=True)
        if not (title and body and refund and confirm):
            return False
        self.ui.save('team_battle_attack_voided', screen)
        self.ui.click(confirm)
        return True

    @staticmethod
    def settled_result_next(screen):
        """「下一步」 of a settled battle result (real or simulated), never a
        running battle, which shows its menu button."""
        if screen.find('菜单', (840, 0, 960, 60), exact=True):
            return None
        if not (screen.find('RESULT|WIN[!！]?', (275, 30, 685, 250), exact=True)
                and (screen.find('伤害比例', (330, 430, 545, 510))
                     or screen.find('模拟战的战斗结果', (300, 425, 690, 475)))):
            return None
        return screen.find('下一步', (690, 435, 935, 520), exact=True)

    def map_after_battle(self):
        """Reward and returned-time dialogs may appear after the map first renders."""
        end = time.monotonic() + 35
        latest = None
        while time.monotonic() < end:
            screen = self.ui.capture()
            if screen.find('获得挑战报酬', (300, 95, 720, 215)):
                # Observed 2026-11-28: after a partial real result's 「下一步」
                # the reward overlay covers the result; a tap closes it.
                self.ui.save('team_battle_reward', screen)
                self.ui.click((480, 390))
                continue
            button = self.settled_result_next(screen)
            if button is not None:
                # The game can drop the first 「下一步」 tap.
                time.sleep(1)
                if self.settled_result_next(self.ui.capture()) is not None:
                    self.ui.click(button)
                continue
            if self.popup(screen):
                latest = None
                continue
            if self.map_clear(screen):
                latest = screen
                if map_bosses(screen):
                    return screen
            time.sleep(.6)
        if latest is not None:
            return latest
        raise EventUIError('团队战战后地图与奖励弹窗未结算')

    def prepare_boss(self, boss: Boss, simulate: bool):
        current, screen = self.open_boss(boss)
        if (current.current_hp, current.maximum_hp) != (boss.current_hp, boss.maximum_hp):
            self.ui.expect_click('取消', (560, 425, 755, 505), exact=True)
            raise BossChanged('首领血量已变化，旧模拟战无效')
        self.require_low_stage(screen)
        return self.mode(screen, simulate)

    def require_low_stage(self, screen):
        import re
        roi = (30, 110, 180, 150)
        stage = screen.find(r'第[1-9]\d*阶段|[A-Z]阶段|阶段[A-Z]', roi, exact=True)
        if stage is None or stage.score < .95:
            stage = self.ui.read_region(screen, roi, classify=False).find(
                r'第[1-9]\d*阶段|[A-Z]阶段|阶段[A-Z]', roi, exact=True)
        if stage is None or stage.score < .95:
            raise TaskDeadline('首领阶段无法确认；仅支持A/B/C低难度，停止开战')
        value = normalized(stage.text)
        match = re.fullmatch(r'第(\d+)阶段', value)
        number = int(match[1]) if match else ord(re.search('[A-Z]', value)[0])-ord('A')+1
        self.report['stage'] = value
        if number > 3 and not self.damage_mode:
            # The guild crossed into stage D mid-run: the kill-only plan is
            # void and run() continues with the damage-attack branch.
            raise StageAdvanced(f'{value}超出A/B/C低难度范围，停止击杀刀流程')
        if number <= 3 and self.damage_mode:
            raise TaskDeadline(f'{value}不是D阶段，停止伤害刀')

    def try_boss(self, boss: Boss, cp_before: int, extension_before: int, wanted=None,
                 available_time: int | None = None, *, simulation_only: bool = False):
        orphan_extension = wanted == ORPHAN_EXTENSION
        rebuild_extension = wanted == REBUILD_EXTENSION
        if wanted is None or rebuild_extension:
            self.tried = set()
            self.tried_teams = set()
        failures = 0
        while True:
            self.check_deadline()
            limit = self.options['max_simulations']
            if limit and len(self.report['simulations']) >= limit:
                raise TaskDeadline('达到程序设置的模拟搜索轮数上限；游戏模拟次数不限，剩余挑战可继续搜索')
            self.report_progress(f"团队战 · {boss.name} · 查找第 {len(self.report['simulations'])+1} 支模拟队伍")
            self.prepare_boss(boss, True)
            if wanted is None:
                names = self.recommendation(boss_hp=boss.current_hp, boss_full=boss.full,
                                            boss_max=boss.maximum_hp)
            elif rebuild_extension:
                names = self.recommendation(boss_hp=boss.current_hp, use_extension=True,
                                            returned_time=available_time)
                if names is not None:
                    available_time = self.extension_time
            else:
                formation = self.open_formation(use_extension=True, returned_time=available_time)
                if orphan_extension:
                    available_time = self.extension_time
                    names = self.team(formation)
                    if names is None:
                        raise EventUIError('延长挑战未显示可核验的五人队伍')
                else:
                    names = None
                    for _ in range(5):
                        names = self.team(formation)
                        if names == wanted:
                            break
                        time.sleep(.6)
                        formation = self.ui.capture()
                    else:
                        raise EventUIError('追击未保留首次挑战的五人编队')
            if names is None:
                self.ui.expect_click('取消', (560, 425, 755, 505), exact=True)
                self.map()
                return None
            gear = self.equipped(names)
            mode = '延长' if wanted is not None else '普通'
            self.report_progress(f"团队战 · {boss.name} · {mode}模拟第 {len(self.report['simulations'])+1} 队")
            reference = self.teams[names].get('reference_damage') if wanted is None else None
            simulation = self.battle(True, names, use_extension=wanted is not None,
                                     reference_damage=reference, boss_hp=boss.current_hp)
            self.report['simulations'].append(dict(boss=boss.name, lane=boss.lane, lap=boss.lap,
                                                   team_key=names, team=self.teams[names]['labels'],
                                                   estimated_seconds=self.teams[names].get('estimated_seconds'),
                                                   reference_damage=reference,
                                                   equipment=gear, **simulation))
            self.save_report()
            passed = (normal_simulation_ready(boss, simulation) if wanted is None
                      else simulation['win'] or simulation.get('reference_met'))
            if simulation_only and passed:
                # Rehearsal: the passing team stands in for a real attack.
                return dict(boss=boss.name, lane=boss.lane, lap=boss.lap, team_key=names,
                            team=self.teams[names]['labels'], simulation=simulation, **simulation)
            if not passed:
                if wanted is not None and not rebuild_extension:
                    return None
                if wanted is None:
                    self.reject_recommendation('模拟未通过击杀或双刀校验', current_hp=boss.current_hp,
                                               won=simulation.get('win'), returned_seconds=simulation.get('remaining'))
                failures += 1
                cap = self.options.get('max_boss_failures', 3)
                if cap and failures >= cap:
                    self.reject_recommendation('超出低难度前提的连续模拟失败', current_hp=boss.current_hp,
                                               failures=failures)
                    self.log(f'{boss.name}连续{failures}队模拟未通过，超出A/B/C低难度前提；换其他首领')
                    return None
                continue
            # The extension simulation runs with the verified in-game returned
            # time. Wall time also includes loading, cut-ins and OCR; it cannot
            # be compared to the battle timer after a successful simulation.
            if wanted is not None and available_time is None:
                return None
            row = self.real_attack(boss, names, gear, simulation, reference, cp_before, extension_before,
                                   wanted=wanted, available_time=available_time)
            if row is INCOMPLETE_TEAM:
                continue
            return row

    def real_attack(self, boss: Boss, names, gear, simulation, reference, cp_before: int,
                    extension_before: int, *, wanted=None, available_time: int | None = None,
                    current=None):
        """Re-check the simulated five and their gear, attack once and
        reconcile both counters. ``current`` is an already open real formation."""
        mode = '延长' if wanted is not None else '普通'
        if time.monotonic() + self.options['battle_timeout'] + 60 >= self.deadline:
            raise TaskDeadline('团队战剩余运行时间不足以安全完成实战，待下次运行')
        self.report_progress(f'团队战 · {boss.name} · {mode}实战前复核')
        if current is None:
            self.prepare_boss(boss, False)
            current = self.open_formation(use_extension=wanted is not None,
                                          returned_time=available_time,
                                          **({'preserve_team': True} if wanted == REBUILD_EXTENSION else {}))
        for _ in range(5):
            if self.team(current) == names:
                break
            time.sleep(.6)
            current = self.ui.capture()
        else:
            if wanted is None and self.reject_incomplete_real_team(current):
                return INCOMPLETE_TEAM
            raise EventUIError('实战未保留模拟战的五人编队，停止开战')
        if wanted is None and self.used_member_marked(current):
            raise EventUIError('实战编队包含已参加团队战的角色，停止开战')
        real_gear = self.equipped(names)
        if real_gear['slots'] != gear['slots']:
            raise EventUIError('实战与模拟战的特别装备不同，停止开战')
        current = self.ui.capture()
        if self.team(current) != names:
            raise EventUIError('实战编队与模拟战五人不一致')
        self.report['in_flight'] = dict(boss=boss.name, lane=boss.lane, lap=boss.lap,
                                        team_key=names, team=self.teams[names]['labels'], cp_before=cp_before)
        self.save_report()
        self.report_progress(f'团队战 · {boss.name} · {mode}实战')
        if wanted is None:
            self.remember_extension_target(boss)
        try:
            real = self.battle(False, names, use_extension=wanted is not None,
                               reference_damage=reference, boss_hp=boss.current_hp)
        except AttackVoided:
            # Trust the refund only when the map counters prove it.
            if self.counts(self.map()) != (cp_before, extension_before):
                raise EventUIError('首领被他人先击败后挑战次数变化，无法对账')
            self.report.setdefault('voided_attacks', []).append(self.report.pop('in_flight'))
            self.save_report()
            raise
        # Preserve the settled result even if the following small map
        # counters cannot yet be read. Never replay that submitted attack.
        self.report['in_flight']['result'] = real
        self.save_report()
        after = self.map()
        cp_after, extension_after = self.counts(after)
        validate_counter_transition((cp_before, extension_before), (cp_after, extension_after),
                                    extension=wanted is not None, won=real['win'], returned=real.get('remaining'))
        row = dict(boss=boss.name, lane=boss.lane, lap=boss.lap,
                   team_key=names, team=self.teams[names]['labels'],
                   cp_before=cp_before, cp_after=cp_after, extension_after=extension_after,
                   simulation=simulation, equipment=real_gear, **real)
        self.report['battles'].append(row)
        self.report['attempts'] += 1
        self.report['remaining_normal'] = cp_after
        self.report['remaining_extension'] = extension_after
        self.report.pop('in_flight', None)
        self.save_report()
        return row

    def rehearse(self):
        """Free normal-attack chain: each passing team is treated as spent.

        Boss HP never changes, so every round repeats the same kill and
        double-kill budget with members distinct from earlier rounds. No real
        formation is opened and no challenge count is used.
        """
        screen = self.map()
        cp, extension = self.counts(screen)
        self.report['remaining_normal'] = cp
        self.report['remaining_extension'] = extension
        self.report['rehearsal'] = []
        _, bosses = self.wait_bosses(screen)
        if not bosses:
            self.report['pending'].append('未找到可模拟的首领与高级推荐队伍')
        rounds = self.options['max_real_attacks']
        minimum = min((boss.lap for boss in bosses), default=0)
        ordered = sorted(bosses, key=lambda b: priority(b, minimum), reverse=True)
        for index in range(rounds if bosses else 0):
            selected = None
            for boss in ordered:
                if boss.full and boss.lap+1 > minimum+2:
                    continue
                self.report_progress(f'模拟预演第 {index+1}/{rounds} 刀 · {boss.name}', index, rounds)
                selected = self.try_boss(boss, cp, extension, simulation_only=True)
                if selected:
                    break
            if selected is None:
                counts = self.report.get('candidate_rejections', {})
                detail = '；累计淘汰：'+'、'.join(f'{k}{v}条' for k, v in sorted(counts.items())) if counts else ''
                self.report['pending'].append(f'模拟预演第{index+1}刀未找到可击杀且满足双刀预算的新队伍'+detail)
                break
            self.spent.add(selected['team_key'])
            self.report['rehearsal'].append(dict(
                (key, selected.get(key)) for key in ('boss', 'lane', 'lap', 'team_key', 'team', 'remaining')))
            self.save_report()
        self.report['status'] = 'complete' if not self.report['pending'] else 'partial'
        return self.report

    def kill_attacks(self):
        """A/B/C stages: normal kills, each followed by its extension."""
        changed_retries = 0
        remaining_counts = None
        for _ in range(self.options['max_real_attacks']*2+3):
            self.check_deadline()
            self.report_progress(f"团队战 · 已完成 {self.report['attempts']} 次实战",
                                 self.report['attempts'], self.options['max_real_attacks']*2)
            screen = self.map()
            cp, extension = self.counts(screen)
            self.report['remaining_normal'] = cp
            self.report['remaining_extension'] = extension
            remaining_counts = (cp, extension)
            if extension == 0:
                self.remember_extension_target()
            if cp == 0 and extension == 0:
                break
            if self.report['attempts'] >= self.options['max_real_attacks']*2:
                break
            screen, bosses = self.wait_bosses(screen)
            if not bosses:
                self.report['pending'].append('地图未出现可识别的首领轮次，可能仍在等待行会进度刷新')
                break
            cp, extension = self.counts(screen)
            self.report['remaining_normal'] = cp
            self.report['remaining_extension'] = extension
            remaining_counts = (cp, extension)
            if cp == 0 and extension == 0:
                break
            if self.carry:
                candidates = self.extension_candidates(bosses, self.carry)
                changed = False
                for boss in candidates:
                    if extension == 0:
                        break
                    try:
                        row = self.try_boss(boss, cp, extension, self.carry['team_key'],
                                            self.carry['remaining'])
                    except BossChanged:
                        changed = True
                        break
                    if row:
                        self.report['extension_attacks'] += 1
                        self.spent.add(self.carry['team_key'])
                        self.carry = None
                        if not row['win']:
                            self.report['pending'].append('延长挑战实战未击败首领；已对账消耗，继续核对剩余普通次数')
                        break
                if changed:
                    changed_retries += 1
                    if changed_retries > 3:
                        self.report['pending'].append('行会进度连续改变首领，已停止使用过期模拟结果')
                        break
                    continue
                if self.carry is None:
                    continue
                self.report['pending'].append('延长挑战未找到同队伍可安全击杀的首领')
                break
            if extension:
                if extension != 1:
                    self.report['pending'].append('延长挑战队伍不唯一，无法安全接续')
                    break
                changed = False
                selected = None
                for boss in self.extension_candidates(bosses):
                    try:
                        wanted = REBUILD_EXTENSION if self.options.get('rebuild_extension') else ORPHAN_EXTENSION
                        selected = self.try_boss(boss, cp, extension, wanted)
                    except BossChanged:
                        changed = True
                        break
                    if selected:
                        break
                if changed:
                    changed_retries += 1
                    if changed_retries > 3:
                        self.report['pending'].append('行会进度连续改变首领，已停止使用过期模拟结果')
                        break
                    continue
                if selected:
                    self.report['extension_attacks'] += 1
                    self.spent.add(selected['team_key'])
                    if not selected['win']:
                        self.report['pending'].append('延长挑战实战未击败首领；已对账消耗，继续核对剩余普通次数')
                    continue
                self.report['pending'].append('延长挑战未找到可安全完成的首领；已参战队伍保留在游戏内')
                break
            if cp == 0 or self.report['normal_attacks'] >= self.options['max_real_attacks']:
                break
            minimum = min(b.lap for b in bosses)
            ordered = sorted(bosses, key=lambda b: priority(b, minimum), reverse=True)
            selected = None
            changed = False
            for boss in ordered:
                if boss.full and boss.lap+1 > minimum+2:
                    continue
                try:
                    selected = self.try_boss(boss, cp, extension)
                except BossChanged:
                    changed = True
                    break
                if selected:
                    break
            if changed:
                changed_retries += 1
                if changed_retries > 3:
                    self.report['pending'].append('行会进度连续改变首领，已停止使用过期模拟结果')
                    break
                continue
            if selected is None:
                counts = self.report.get('candidate_rejections', {})
                detail = '；累计淘汰：'+ '、'.join(f'{k}{v}条' for k, v in sorted(counts.items())) if counts else ''
                self.report['pending'].append('当前首领均无可核验的击杀队伍；A/B/C阶段阵容远超首领时通常有解，'
                                              '请先排查识别或页面异常'+detail)
                break
            self.report['normal_attacks'] += 1
            if not selected['win']:
                self.spent.add(selected['team_key'])
                continue
            if selected['extension_after'] > extension and can_repeat(selected['simulation']['remaining']):
                self.carry = selected
            else:
                self.spent.add(selected['team_key'])
        else:
            self.report['pending'].append('团队战达到安全战斗上限')
        if remaining_counts != (0, 0) and not self.report['pending']:
            self.report['pending'].append('仍有未完成挑战次数')
        self.report['status'] = 'complete' if not self.report['pending'] else 'partial'
        return self.report

    def continue_with_damage(self):
        """Stage D began mid-run: keep the counts already reconciled and use
        the remaining attempts in the damage branch."""
        from .team_battle_damage import DamageAttacks
        self.log('行会已进入D阶段，剩余次数改按伤害刀处理')
        if self.carry:
            # The kill is settled, so its members are used even though the
            # returned time has not been played.
            self.spent.add(self.carry['team_key'])
            self.carry = None
        # The stage is read on a boss detail page; walk back to the map.
        if self.enter() is None:
            raise EventUIError('阶段变化后未能返回团队战地图')
        return DamageAttacks(self).run()

    def run(self, event: Event | None = None):
        try:
            self.report_progress('检查团队战开放状态与地图')
            if event is None:
                from ..news import fetch_event_news
                event = fetch_event_news().clanBattle
            if not self.event_valid(event):
                self.report['status'] = 'unavailable'
                return self.report
            if isinstance(event, Event):
                self.load_extension_target(event)
            screen = self.enter()
            if screen is None:
                self.report['status'] = 'unavailable'
                return self.report
            stage = map_stage(screen)
            if stage is not None and stage > 3:
                if not self.options.get('damage_attacks', True):
                    self.report['status'] = 'partial'
                    self.report['pending'].append(f'第{stage}阶段超出A/B/C低难度范围，已关闭伤害刀'
                                                  '（TeamBattle.damage_attacks），需人工出刀')
                    return self.report
                from .team_battle_damage import DamageAttacks
                return DamageAttacks(self).run()
            if self.options['simulation_only']:
                return self.rehearse()
            try:
                return self.kill_attacks()
            except StageAdvanced:
                if not self.options.get('damage_attacks', True):
                    raise
            return self.continue_with_damage()
        except TaskDeadline as error:
            self.settle_on_map()
            if self.report.get('in_flight'):
                self.report['status'] = 'error'
                self.report['pending'].append('实战结果尚未与地图次数对账：'+str(error))
                raise
            self.report['status'] = 'partial'
            self.report['pending'].append(str(error))
            return self.report
        except Exception as error:
            self.report['status'] = 'error'
            self.report['pending'].append(str(error))
            self.ui.save('team_battle_error')
            if isinstance(error, EventUIError):
                self.settle_on_map()
            raise
        finally:
            self.save_report()

    def settle_on_map(self):
        """After the task stops itself, leave the game on the team-battle map
        so later tasks start from a page home navigation knows. Uses its own
        short budget; a running battle is never touched. User stops and
        unsafe resumes are BaseExceptions and never reach here."""
        self.deadline = time.monotonic()+90
        try:
            self.enter()
        except Exception as error:
            self.log('停止后未能回到团队战地图：'+str(error))
