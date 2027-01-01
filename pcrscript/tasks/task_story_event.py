"""List-layout story-event workflow, reusable for new and revival editions."""
from __future__ import annotations
from .registry import register
from difflib import SequenceMatcher
from typing import TYPE_CHECKING, Any
from .base import BaseTask, TimeLimitTask, EventNews, TaskOptions, TaskReport
from ..game_ui.navigation import data_download_confirm
from ..game_ui.screen import EventScreen
if TYPE_CHECKING:
    from pcrscript import Robot
import re
from ..run_session import atomic_json, clock as time, failure, checkpoint

from ..game_ui.screen import EventUI, EventUIError, normalized
from ..game_ui.dawn_labyrinth import navigation_exit as maze_navigation_exit
from ..game_ui.recollection import navigation_exit as recollection_navigation_exit
from ..game_ui.event_layout import auto_advance_cancel


# The help heading is plain text; 2026-11-30 CN titles carry （终末）-style
# parentheses, which OCR returns half-width.
HELP_TITLE = r'^[\u4e00-\u9fffA-Za-z·\s()（）\-]{6,60}$'


def catalogue_title_confirmed(canonical: str, heading: str, title_parts: list[list[str]]) -> bool:
    """A Latin logo OCR cannot read (2026-12-30 "Labyrinth -reboot") needs
    stronger proof: the live help heading equals the current catalogue title
    in full, and every home frame reads one of its Chinese parts exactly.
    Rules drawn beside the subtitle may be read as one leading or trailing 一."""
    known = {normalized(part) for part in canonical.split()
             if len(re.findall(r'[\u4e00-\u9fff]', part)) >= 4}
    return bool(known) and normalized(canonical) == heading and all(
        any(re.fullmatch(f'[一—-]?{re.escape(name)}[一—-]?', part) for name in known for part in parts)
        for parts in title_parts)


# OCR reads the exchange title 兑 as 党 on some frames (2026-12-10).
EXCHANGE_TITLE = "报酬[交兑党]换"

class CampaignClean(TimeLimitTask):
    name = 'story'
    config_section = 'StoryEvent'
    config_attribute = 'story_event_options'

    def __init__(self, robot: Robot, options: TaskOptions | None = None) -> None:
        super().__init__(robot)
        self.robot = robot
        self.options = self.task_options() if options is None else options
        if type(self.options.get('collect_house_stamina', True)) is not bool:
            raise ValueError('collect_house_stamina必须为布尔值')
        self.ui = EventUI(robot.driver, self.options.get("output", "cache/daily/story_event"))
        self.report: TaskReport = {"status": "running", "steps": [], "pending": [], "battles": []}
        self.deadline = time.monotonic() + self.options.get("timeout", 1800)

    @staticmethod
    def valid(event_news: EventNews, args: list[Any] | None = None) -> tuple[type[BaseTask], list[Any] | None] | None:
        return CampaignClean, args

    def log(self, message: str) -> None:
        print(f"[剧情活动] {message}", flush=True)
        self.report["steps"].append(message)

    def check_deadline(self) -> None:
        checkpoint()
        if time.monotonic() > self.deadline:
            raise EventUIError("活动任务达到总运行时间上限")

    def entry_dialog(self, s: EventScreen) -> bool:
        """Advance verified event tutorials or dismiss the daily login receipt."""
        if button := data_download_confirm(s):
            self.ui.save('data_download', s)
            self.ui.click(button, delay=2)
            return True
        if (s.find('解锁首领战', (300, 110, 660, 185), exact=True)
                and s.find(r'首领战[（(](?:剧本模式|特别|特别战斗\+)[）)]', (410, 225, 690, 285), exact=True)
                and s.find('已解锁。?', (410, 265, 620, 310), exact=True)):
            self.ui.save('boss_unlocked', s)
            self.ui.expect_click('关闭', (350, 340, 615, 410), exact=True)
            return True
        if s.find('帮助', (300, 0, 700, 70), exact=True) and s.find('剧情活动', (50, 90, 250, 150)):
            self.ui.expect_click('关闭', (350, 440, 615, 515), exact=True)
            return True
        if (s.find('收取报酬', (300, 0, 700, 70), exact=True)
                and s.find('收取了以下道具', (250, 55, 730, 105))):
            self.ui.save('mission_receipt', s)
            self.ui.expect_click('关闭', (350, 440, 615, 515), exact=True)
            return True
        if (s.find('章节一览', (300, 0, 700, 70), exact=True)
                and s.find('小沙月敬启', (350, 100, 700, 250), exact=True)):
            self.ui.expect_click('关闭', (350, 440, 615, 515), exact=True)
            return True
        if (s.find('报酬[交兑党]换', (0, 0, 300, 65))
                and s.find('获得的报酬将会直接增加到持有道具中', (250, 360, 780, 410))
                and s.find('重置报酬', (480, 390, 720, 470), exact=True)):
            self.ui.save('exchange_receipt', s)
            self.ui.expect_click('取消', (250, 390, 480, 470), exact=True)
            return True
        from .event_first_clear import auto_advance_result
        result = auto_advance_result(self.ui, s)
        if result:
            self.report['recovered_first_clear'] = result
            self.ui.expect_click('确认', (350, 340, 615, 410), exact=True)
            self.log('已读取中断前的自动推进结算，重新核对关卡，不重复开战')
            return True
        if s.find('获得道具', (0, 0, 960, 220)) and s.find('初次通关', (0, 80, 960, 400)):
            button = s.find('下一步', (730, 420, 950, 525), exact=True)
            if button:
                self.ui.save('first_clear_rewards', s)
                self.ui.click(button)
                return True
        if s.find('自动推进报酬一览|自动推进解锁内容一览', (250, 0, 710, 185), exact=True):
            self.ui.save('first_clear_reward_summary', s)
            self.ui.expect_click('关闭', (350, 340, 615, 515), exact=True)
            return True
        if s.find('首领战解锁确认', (300, 100, 650, 185), exact=True):
            if not s.find('活动剧情的剧透|自动解锁首领战'):
                raise EventUIError('首领解锁确认内容未核实')
            label, roi = ('解锁', (410, 340, 550, 410)) if self.options.get('bosses', True) else ('取消', (260, 340, 410, 410))
            self.ui.expect_click(label, roi, exact=True)
            self.ui.wait(lambda f: not f.find('首领战解锁确认', (300, 100, 650, 185), exact=True), '首领解锁确认结束')
            return True
        tutorials = (
            ("活动限定剧情登场[!！]?", "在活动中.*可以观看特别的剧情"),
            ("挑战剧情关卡和首领战吧[!！]?", "试试挑战活动关卡和首领战吧"),
            ("在公会管理协会可以使用活动奖励券", "在奖励兑换处.*活动奖励券.*交换各种道具"),
            ("分为3种难度的首领战[!！]?", "首领战共设有三种难度"),
        )
        if s.find("可可萝", (180, 380, 400, 430), exact=True):
            for title, description in tutorials:
                if (s.find(title, (25, 20, 670, 90), exact=True)
                        and s.find(description, (180, 420, 780, 505))):
                    self.ui.save("event_entry_tutorial", s)
                    self.ui.click((780, 488))
                    return True
        from ..game_ui.event_layout import map_dialogue
        if (not s.find('菜单', (840, 0, 960, 100)) and map_dialogue(s)
                and s.find('挑战|首领|魔物', (180, 415, 800, 505))):
            # 花凛 introduces a newly unlocked boss over the dimmed quest
            # page (2026-11-30 special+). Her name plate reads below the OCR
            # floor, so the plate/panel shape and boss wording identify it.
            self.ui.save("event_boss_tutorial", s)
            self.ui.click((780, 488))
            return True
        title_roi = (240, 110, 720, 185)
        if not s.find("获得活动登录奖励", title_roi, exact=True):
            return False
        close = s.find("关闭", (350, 330, 615, 410), exact=True)
        if close is None:
            raise EventUIError("活动登录奖励弹窗的关闭按钮无法识别")
        self.ui.save("event_login_reward", s)
        self.ui.click(close)
        self.ui.wait(lambda frame: not frame.find("获得活动登录奖励", title_roi, exact=True), "关闭活动登录奖励")
        self.log("已关闭活动每日登录奖励弹窗")
        return True

    def story_dialog(self, s: EventScreen) -> bool:
        """Only story-specific controls, never a global 'OK' clicker."""
        if s.find("剧情梗概|跳过这个剧情|跳过剧情吗|跳过这个视频"):
            item = s.find("跳过", (460, 300, 720, 500), exact=True)
        elif s.find("语音|声音数据"):
            item = s.find("不下载|无语音|不含语音")
        elif s.battle_dialogue():
            # Some boss lines keep the skip icon visible but ignore it.
            # The dialogue panel's next arrow remains usable on those lines.
            self.ui.click((779, 493))
            return True
        elif s.find("全文显示|快进|记录", (680, 70, 960, 380)):
            item = s.find("跳过", (700, 70, 960, 220), exact=True)
            if s.gray_story_control(item):
                menu = s.find('菜单', (840, 0, 960, 100), exact=True)
                if menu and s.find('.+', (180, 380, 780, 505)):
                    # Scenario-boss dialogue can disable skip. Close the
                    # menu and advance its visible dialogue, not the gray item.
                    self.ui.click(menu)
                    self.ui.click((780, 488))
                    return True
                return False
        elif s.find("菜单", (840, 0, 960, 100)) and not s.find("主菜单"):
            item = s.find("菜单", (840, 0, 960, 100), exact=True)
        elif s.find("报酬确认|获得报酬|获得奖励|剧情解锁|解锁了|新剧情"):
            item = s.find("确认|确定|关闭|跳过", (200, 300, 800, 525), exact=True)
        else:
            item = None
        if item:
            self.ui.click(item)
            return True
        if s.letterboxed_movie() or s.find("Cygames|アニメーション|エンディング") or (len(s.items) < 8 and s.find(".+", (250, 440, 860, 525))
                and not s.find("加载中|下载中|连接|取消|确认|关闭|获得|报酬|确定|新内容")
                and not s.find(".+", (0, 0, 960, 100))):
            # Movie captions with no page chrome. The game's top-right skip
            # hotspot opens a confirmation even while its overlay is hidden.
            self.ui.click((898, 45))
            return True
        return False

    def enter(self) -> bool:
        """Use live navigation even if the downloaded calendar is outdated."""
        missing_entry = 0
        for _ in range(90):
            self.check_deadline()
            s = self.ui.capture()
            if (cancel := maze_navigation_exit(s) or recollection_navigation_exit(s)) is not None:
                self.ui.click(cancel)
                continue
            if cancel := auto_advance_cancel(s):
                self.ui.click(cancel)
                continue
            if (s.find(r'活动关卡[HN]-\d+', (30, 20, 570, 85), exact=True)
                    and s.find('挑战', (740, 420, 945, 510), exact=True)):
                # A stage detail left open under an interrupted first clear.
                # Its cancel only closes the detail; nothing is spent.
                cancel = s.find('取消', (540, 420, 740, 510), exact=True)
                if cancel and cancel.score >= .95:
                    self.ui.click(cancel)
                    continue
            if self.entry_dialog(s):
                continue
            if s.find("角色详情", (300, 0, 700, 70)):
                self.ui.expect_click("确认", (320, 450, 650, 515), exact=True)
                continue
            if self.story_dialog(s):
                continue
            if s.event_home and not s.find("关卡.*首领", (0, 300, 260, 460)):
                self.ui.save("unsupported_event", s)
                self.log("当前为旧版或未适配的活动首页，跳过新版活动任务")
                return False
            if s.event_home or s.event_quests or s.find("报酬[交兑党]换|回忆录|艾拉的世界|诗夏的世界", (0, 0, 300, 65)) or s.find("BOSS详情|队伍编组", (0, 0, 730, 70)):
                self.ui.save("event_entry", s)
                return True
            if s.find("关卡一览", (300, 0, 700, 70)):
                self.ui.expect_click("取消", (460, 440, 710, 520), exact=True)
            elif s.find("一?键扫荡确认", (250, 0, 710, 70)):
                # A previous run stopped before confirming a spend. Cancel it
                # and rebuild the plan from current counts, never blindly resume.
                self.ui.expect_click("取消", (250, 440, 480, 520), exact=True)
            elif s.story_list or s.find("活动任务", (0, 0, 280, 65)):
                self.ui.click((32, 30))
            elif s.find("主线关卡", (45, 0, 240, 65), exact=True):
                # The main-quest map has the same words as the adventure-menu
                # card. Its missing event button does not mean no event exists.
                self.ui.click((32, 30))
            elif s.find("主线关卡"):
                entry = s.find("剧情活动", (0, 250, 500, 465))
                if entry:
                    missing_entry = 0
                    self.ui.click(entry)
                else:
                    missing_entry += 1
                    if missing_entry >= 3:
                        self.log("冒险页面没有可见剧情活动入口，本轮跳过")
                        return False
                    time.sleep(1)
            elif s.find("冒险", (460, 470, 600, 540), exact=True):
                self.ui.click(s.find("冒险", (460, 470, 600, 540), exact=True))
            elif s.find("活动举办的通知"):
                self.ui.click(s.find("关闭", (300, 420, 650, 530), exact=True))
            elif s.find("活动尚未|活动未开放|活动已结束"):
                self.log("当前活动未开放")
                return False
            else:
                time.sleep(1)
        self.ui.save("unrecognized_entry")
        raise EventUIError("无法进入列表式剧情活动；地图布局不使用列表坐标")

    def home(self) -> EventScreen:
        for _ in range(45):
            s = self.ui.capture()
            if self.entry_dialog(s):
                continue
            if s.event_home:
                return s
            if s.find("角色详情", (300, 0, 700, 70)):
                self.ui.expect_click("确认", (320, 450, 650, 515), exact=True)
                continue
            if s.event_quests or s.story_list or s.find("活动任务|报酬[交兑党]换|回忆录|艾拉的世界|诗夏的世界", (0, 0, 350, 70)):
                self.ui.click((32, 30))
            elif s.find("关卡一览", (300, 0, 700, 70)):
                self.ui.expect_click("取消", (460, 440, 710, 520), exact=True)
            elif s.find('自动推进设定', (200, 0, 750, 80), exact=True):
                self.ui.expect_click('取消', (250, 420, 480, 520), exact=True)
            elif s.find('伤害报告', (760, 0, 960, 60)) and s.find('下一步', (760, 440, 930, 510), exact=True):
                # A multi-phase boss result (2026-11-30 special+). 再次挑战
                # beside it would spend another attempt; only step on.
                self.ui.click(s.find('下一步', (760, 440, 930, 510), exact=True))
            elif s.find(r"BOSS详情|关卡详情|队伍编组|活动关卡[HN]-\d+", (0, 0, 730, 85)):
                cancel = s.find('取消', (550, 420, 950, 520), exact=True)
                if cancel:
                    self.ui.click(cancel)
                else:
                    # A native settlement can replace the old detail while
                    # its cancel button has already disappeared. Re-observe
                    # so entry_dialog can handle the arriving reward modal.
                    time.sleep(.7)
            elif not self.story_dialog(s):
                time.sleep(.7)
        raise EventUIError("未能返回活动首页")

    def quests(self, bosses: bool = False) -> EventScreen:
        s = self.ui.capture()
        if not s.event_quests:
            s = self.home()
            item = s.find("关卡.*首领", (0, 300, 260, 460))
            if not item:
                raise EventUIError("检测到旧版或未知活动布局，停止使用新版流程")
            self.ui.click(item)
            self.ui.wait(lambda s: s.event_quests, "活动关卡入口")
        self.ui.expect_click("首领战" if bosses else "活动关卡", (450, 55, 950, 95), exact=True)
        tab_retries = 0
        def ready(frame):
            nonlocal tab_retries
            if self.entry_dialog(frame):
                return False
            levels = bool(frame.find(r"活动关卡[HN]-\d", (460, 140, 920, 465)))
            boss_rows = bool(frame.find("剧本模式|特别", (700, 150, 940, 440)))
            if (levels if bosses else boss_rows) and tab_retries < 2:
                target = frame.find('首领战' if bosses else '活动关卡', (450, 55, 950, 95), exact=True)
                if target and target.score >= .95:
                    self.ui.click(target)
                    tab_retries += 1
                return False
            return boss_rows if bosses else levels
        return self.ui.wait(ready, "关卡列表")

    @staticmethod
    def catalogue_event_name() -> str:
        try:
            from ..news import fetch_event_news
            current = fetch_event_news().hatsune
            return re.sub(r'^剧情活动[：:]\s*', '', current.name) if current else ''
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            return ''

    def event_identity(self) -> str:
        """Read the list-layout event's own title when calendars lag behind."""
        readings = []
        for _ in range(8):
            s = self.home()
            if not s.find(r'举办时间.*\d+/\d+', (300, 420, 680, 465)):
                raise EventUIError('当前活动举办时间未确认')
            lines = s.all(r'^[\u4e00-\u9fffA-Za-z·]{4,50}$', (300, 280, 680, 425))
            if not 1 <= len(lines) <= 2:
                # An animated logo passes the score floor as an extra line in
                # single frames (2026-12-30); such a frame proves nothing.
                time.sleep(.5)
                continue
            readings.append([normalized(line.text) for line in sorted(lines, key=lambda line: line.center[1])])
            self.ui.save('event_identity_' + str(len(readings)), s)
            # A decorative main title can fall just under the OCR score floor
            # in one frame (2026-11-30). Compare two frames that both read the
            # most lines instead of a full title against a subtitle alone.
            if sum(len(parts) == 2 for parts in readings) >= 2 or len(readings) == 5:
                break
            time.sleep(.5)
        if not readings:
            raise EventUIError('当前活动中文标题未能唯一确认')
        most = max(map(len, readings))
        title_parts = [parts for parts in readings if len(parts) == most][-2:]
        if len(title_parts) < 2:
            raise EventUIError('当前活动标题多帧不一致')
        names = [''.join(parts) for parts in title_parts]
        # Decorative main/subtitle boxes can overlap vertically, making OCR
        # reverse their center order. Keep both orders as candidates; the
        # independently read plain help heading must still validate each.
        variants = [[parts, parts[::-1]] if len(parts) == 2 else [parts] for parts in title_parts]
        if max(SequenceMatcher(None, ''.join(a), ''.join(b)).ratio()
               for a in variants[0] for b in variants[1]) < .8:
            raise EventUIError('当前活动标题多帧不一致')
        # Decorative title fonts can produce the same wrong OCR twice. Read
        # the plain heading in this event's help and cross-check the two views.
        help_button = s.find('帮助', (850, 0, 960, 85), exact=True)
        for _ in range(5):
            if help_button:
                break
            # The small label is missed in single frames (2026-12-30).
            time.sleep(.5)
            help_button = self.home().find('帮助', (850, 0, 960, 85), exact=True)
        if not help_button:
            raise EventUIError('当前活动帮助入口未确认')
        self.ui.click(help_button)
        help_attempts = 0
        def retry_help(frame):
            nonlocal help_attempts
            button = frame.find('帮助', (850, 0, 960, 85), exact=True)
            if frame.event_home and button and help_attempts < 2:
                help_attempts += 1
                self.ui.click((button.center[0], max(20, button.center[1]-25)), delay=1.5)
        self.ui.wait(lambda f: f.find('帮助', (300, 0, 700, 70), exact=True)
                     and len(f.all(HELP_TITLE, (180, 145, 820, 205))) == 1,
                     '活动帮助标题加载', handle=retry_help)
        headings = []
        for _ in range(2):
            help_screen = self.ui.capture()
            titles = help_screen.all(HELP_TITLE, (180, 145, 820, 205))
            if len(titles) != 1:
                raise EventUIError('活动帮助中的当前标题未能唯一确认')
            headings.append(normalized(titles[0].text))
            self.ui.save('event_help_identity_' + str(len(headings)), help_screen)
            time.sleep(.5)
        title_parts = [max(orders, key=lambda parts: SequenceMatcher(None,headings[0],''.join(parts)).ratio())
                       for orders in variants]
        names = [''.join(parts) for parts in title_parts]
        canonical = self.catalogue_event_name()
        if headings[0] != headings[1] or (
                any(SequenceMatcher(None, headings[0], name).ratio() < .8 for name in names)
                and not catalogue_title_confirmed(canonical, headings[0], title_parts)):
            raise EventUIError('当前活动帮助标题与首页不一致')
        closing = self.ui.wait(lambda frame: frame.event_home or (
            frame.find('帮助',(300,0,700,70),exact=True)
            and frame.find('关闭',(350,440,615,515),exact=True)), '活动帮助返回入口')
        if not closing.event_home:
            self.ui.click(closing.find('关闭',(350,440,615,515),exact=True))
            self.ui.wait(lambda frame: frame.event_home, '返回活动首页')
        self.report['event_identity'] = {'name': headings[0], 'home_title': names[0], 'basis': 'live_help_and_home'}
        aliases = []
        parts = canonical.split()
        if normalized(canonical) == headings[0] and len(parts) > 1 and all(len(p) >= 3 for p in parts):
            # A bare Latin fragment such as "-reboot" is too generic to search.
            aliases = [p for p in parts if re.search(r'[\u4e00-\u9fff]{2}', p)]
            if aliases:
                self.report['event_identity']['alias_basis'] = 'catalogue_matches_live_help'
        # Preserve the game's title/subtitle boundaries for public searches.
        # Correct decorative-font OCR using the cross-checked plain heading;
        # never turn an unverified arbitrary substring into an event alias.
        if (not aliases and len(title_parts[0]) > 1 and [len(p) for p in title_parts[0]] == [len(p) for p in title_parts[1]]
                and sum(map(len, title_parts[0])) == len(headings[0])):
            aliases, offset = [], 0
            for part in title_parts[0]:
                aliases.append(headings[0][offset:offset+len(part)])
                offset += len(part)
        if aliases:
            self.options.setdefault('sources', {})['aliases'] = aliases
            self.report['event_identity']['title_parts'] = aliases
        return headings[0]

    def stories(self) -> None:
        s = self.home()
        if not s.notification((692, 355, 738, 402)):
            self.log("活动剧情入口无未领取提示，跳过")
            return
        self.ui.click(s.find("活动剧情", (650, 280, 960, 465)))
        self.ui.wait(lambda s: s.story_list, "活动剧情列表")
        read_count = 0
        idle = 0
        unchanged = None
        previous = None
        movie_frames = movie_taps = 0
        for _ in range(300):
            self.check_deadline()
            s = self.ui.capture()
            moving, previous = s.silent_movie(previous), s.image
            if moving:
                # A captionless anime cut keeps moving with no chrome. Its
                # top-right hotspot opens the skip confirmation handled by
                # story_dialog; never count playback as an unknown branch.
                movie_frames += 1
                idle = 0
                if movie_frames >= 3 and movie_taps < 6:
                    self.ui.save(f"story_movie_{movie_taps:02d}", s)
                    self.ui.click((898, 45))
                    movie_taps += 1
                    movie_frames = 0
                time.sleep(1)
                continue
            movie_frames = 0
            if self.entry_dialog(s) or self.story_dialog(s):
                idle = 0
                continue
            if s.find("加载中|下载中|数据连接"):
                # Event movies can download hundreds of MB. The task-wide
                # deadline still bounds a stalled transfer.
                time.sleep(1)
                continue
            if s.story_list:
                new = s.find("新内容|NEW|未读", (100, 55, 920, 490))
                if new:
                    self.ui.save(f"story_{read_count:02d}", s)
                    self.log(f"打开未读剧情：{s.text((100, 70, 900, 460))}")
                    self.ui.click((new.center[0] + 70, new.center[1] + 40))
                    read_count += 1
                    idle = 0
                    unchanged = None
                    continue
                signature = s.text((0, 55, 940, 490))
                idle = idle+1 if signature == unchanged else 0
                unchanged = signature
                if idle >= 2:
                    self.ui.click((32, 30))
                    self.log(f"活动剧情本轮打开 {read_count} 篇，未再发现可读新剧情")
                    return
                self.ui.swipe((830, 150), (830, 435))
            elif s.event_home:
                # Some events return home and unlock the next story there.
                if not s.notification((692, 355, 738, 402)):
                    self.log("活动剧情入口提示已清除")
                    return
                self.ui.click(s.find("活动剧情", (650, 280, 960, 465)))
            elif s.find("下载", (200, 300, 750, 480)) and s.find("剧情|语音"):
                self.ui.expect_click("不下载|无语音|不含语音")
            else:
                idle += 1
                if idle > 12:
                    self.ui.save("story_unknown")
                    raise EventUIError("剧情出现未知分支，已保存截图")
                time.sleep(1)
        raise EventUIError("剧情读取达到步骤上限")

    def missions(self) -> None:
        s = self.home()
        if not (s.notification((787, 3, 832, 45))
                or s.counter_badge((787, 3, 832, 30))
                or s.find(r'[1-9]\d*', (787, 0, 832, 35), exact=True)):
            self.log("活动任务入口无可领取提示，跳过")
            return
        self.ui.click(s.find("任务", (700, 0, 840, 85), exact=True))
        attempts = 0
        def open_missions(frame):
            nonlocal attempts
            if self.entry_dialog(frame):
                return
            button = frame.find('任务', (700, 0, 840, 85), exact=True)
            if frame.event_home and button and attempts < 2:
                attempts += 1
                self.ui.click((button.center[0], max(20, button.center[1]-25)), delay=1.5)
        self.ui.wait(lambda s: s.find("活动任务", (0, 0, 280, 65)), "活动任务", handle=open_missions)
        for tab in ("每日", "普通", "特别", "称号"):
            self.ui.expect_click(tab, (300, 0, 950, 50), exact=True)
            s = self.ui.capture()
            item = s.find("全部收取", (700, 405, 955, 475), exact=True)
            if not s.blue_button(item):
                continue
            self.ui.click(item)
            receipt = self.ui.wait(lambda frame: frame.find('收取报酬', (300, 0, 700, 70), exact=True)
                                   and frame.find('收取了以下道具', (250, 55, 730, 105)),
                                   '活动任务领取回执')
            self.entry_dialog(receipt)
            self.ui.wait(lambda s: s.find("活动任务", (0, 0, 280, 65))
                         and not s.find('收取报酬', (300, 0, 700, 70), exact=True)
                         and not s.blue_button(s.find("全部收取", (700, 405, 955, 475))),
                         "领取活动任务")
        self.home()
        self.log("已检查四类活动任务奖励")

    def memoirs(self) -> None:
        """This event's optional side stories; other mini-games stay untouched."""
        s = self.home()
        if s.find('小沙月', (0, 250, 170, 355)) and s.find('敬启', (0, 250, 170, 355)):
            return self.special_chapter(s)
        entry = s.find("回忆录", (0, 220, 170, 355))
        if not entry:
            return
        if not s.notification((78, 253, 120, 301)):
            self.log("回忆录入口无未领取提示，跳过")
            return
        self.ui.click(entry)
        idle = 0
        previous = None
        opened = 0
        for _ in range(360):
            self.check_deadline()
            s = self.ui.capture()
            if self.story_dialog(s):
                idle = 0
                continue
            if s.find("复制世界回忆录", (0, 0, 350, 70)):
                if not s.find("艾拉的世界|诗夏的世界", (0, 420, 960, 520)):
                    time.sleep(.6)
                    continue
                new = s.find("新内容|NEW", (0, 55, 960, 140))
                if new:
                    self.ui.click((245 if new.center[0] < 480 else 725, 235))
                    idle = 0
                elif s.find(r"[×xX].*30", (855, 0, 960, 65)):
                    # The epilogue advertises its unclaimed gem reward instead
                    # of showing the two world buttons' NEW marker.
                    self.ui.click((893, 30))
                    opened += 1
                else:
                    self.ui.save("memoirs_checked", s)
                    self.home()
                    self.log(f"回忆录本轮打开 {opened} 篇剧情")
                    return
            elif s.find("艾拉的世界|诗夏的世界", (0, 0, 320, 65)):
                new = s.find("新内容|NEW", (280, 35, 930, 510))
                if new:
                    vertical = s.find("诗夏的世界", (0, 0, 320, 65))
                    self.ui.click((new.center[0] if vertical else new.center[0]+90, new.center[1]+50 if vertical else new.center[1]+28))
                    opened += 1
                    idle = 0
                    previous = None
                else:
                    text = s.text((280, 60, 930, 520))
                    idle = idle+1 if text == previous else 0
                    previous = text
                    if idle >= 2:
                        self.ui.click((32, 30))
                        idle = 0
                    else:
                        self.ui.swipe((850, 435), (850, 185))
            else:
                time.sleep(.6)
        raise EventUIError("回忆录达到步骤上限，已保存当前进度")

    def special_chapter(self, home: EventScreen) -> None:
        """Read the verified letter-style extra chapter without mini-game inputs."""
        self.ui.click(home.find('小沙月', (0, 250, 170, 355)))
        self.ui.wait(lambda s: s.find('章节一览', (300, 0, 700, 70), exact=True), '特别章节入口加载')
        opened = 0
        idle = 0
        for _ in range(180):
            self.check_deadline()
            s = self.ui.capture()
            if s.find('章节一览', (300, 0, 700, 70), exact=True):
                chapter = s.find('小沙月敬启', (350, 100, 700, 250), exact=True)
                if not chapter:
                    s = self.ui.wait(lambda f: f.find('章节一览', (300, 0, 700, 70), exact=True)
                                     and f.find('小沙月敬启', (350, 100, 700, 250), exact=True),
                                     '特别章节列表加载')
                    chapter = s.find('小沙月敬启', (350, 100, 700, 250), exact=True)
                if s.find('新内容|NEW', (240, 100, 360, 175)):
                    if opened >= 2:
                        raise EventUIError('特别章节阅读后仍标为未读')
                    self.ui.click(chapter)
                    opened += 1
                else:
                    idle += 1
                    if idle < 3:
                        time.sleep(.7)
                        continue
                    self.ui.expect_click('关闭', (350, 440, 615, 515), exact=True)
                    self.home()
                    self.log('特别章节已核对读完')
                    return
                idle = 0
            elif self.story_dialog(s) or s.find('加载中|下载中|数据连接'):
                idle = 0
            elif s.event_home and not s.notification((78, 253, 120, 301)):
                self.log('特别章节提示已清除')
                return
            else:
                idle += 1
                if idle > 12:
                    raise EventUIError('特别章节出现未知页面')
            time.sleep(.7)
        raise EventUIError('特别章节读取达到步骤上限')

    def sweep(self, hard: bool = True) -> None:
        from .event_sweep import HardSweep
        attempt = HardSweep(self).run if hard else self.sweep_normal
        result = attempt()
        shortages = ('体力不足以完成困难批量扫荡，继续领奖；未购买体力',
                     '体力不足，尚有普通关卡可扫荡', '系统扫荡体力不足；未购买体力')
        insufficient = next((text for text in shortages if text in self.report['pending']), None)
        if (insufficient and (result is False or not hard)
                and self.options.get('collect_house_stamina', True)):
            from ..game_ui.guild_house import collect_produced_stamina
            from .task_home import ToHomePage
            page = self.home()
            try:
                receipt = collect_produced_stamina(self.ui, page)
            except EventUIError as error:
                self.report['pending'].append('公会之家免费体力：' + str(error))
                ToHomePage(self.robot).run(timeout=60)
                self.enter()
                return False
            self.report.setdefault('house_stamina', []).append(receipt)
            ToHomePage(self.robot).run(timeout=60)
            self.enter()
            if receipt.get('empty'):
                return False
            self.report['pending'].remove(insufficient)
            return attempt()
        return result

    def sweep_normal(self) -> None:
        """Optional normal-stage sweeps using the player's remaining stamina."""
        kind, cost = "N", 10
        finished = set()
        for batch in range(30):
            self.check_deadline()
            self.quests()
            self.ui.expect_click("扫荡", (790, 95, 940, 150), exact=True)
            s = self.ui.wait(lambda s: s.find("关卡一览", (300, 0, 700, 70)), "系统扫荡")
            clear = s.find("解除所有勾选", (740, 75, 920, 140), exact=True)
            if clear:
                self.ui.click(clear)
            elif not s.find("全部勾选|勾选全部", (740, 75, 920, 140)):
                raise EventUIError("无法确认扫荡列表已解除之前的选项")
            selected = None
            for page in range(10):
                # Clearing an already empty selection emits a toast over H-2's
                # remaining-attempts field. Wait for it, never OCR through it.
                s = self.ui.wait(lambda s: s.find("关卡一览", (300, 0, 700, 70))
                                 and not s.find("未勾选任何关卡|正在进行数据连接"), "扫荡列表稳定")
                for row in s.all(rf"活动关卡{kind}-\d+", (35, 135, 350, 375)):
                    name = normalized(row.text)
                    if name in finished:
                        continue
                    y = row.center[1]
                    attempts = s.find(r"\d+/\d+", (435, y, 495, min(y+48, 378)))
                    remaining = int(normalized(attempts.text).split("/")[0]) if attempts else None
                    if remaining == 0:
                        finished.add(name)
                        continue
                    selected = (name, y, remaining)
                    break
                if selected:
                    break
                self.ui.swipe((700, 340), (700, 150))
            if not selected:
                self.ui.expect_click("取消", (460, 440, 710, 520), exact=True)
                self.log("未找到可扫荡普通关卡")
                return
            # Stamina is optional batching information, never a prerequisite.
            # If its digits are missing, request one sweep and let the game
            # decide affordability. Do not spend time retrying stamina OCR.
            stamina = s.number((270, 386, 335, 416))
            count = min(99, stamina // cost) if stamina is not None else 1
            if count < 1:
                self.ui.expect_click("取消", (460, 440, 710, 520), exact=True)
                self.report["pending"].append("体力不足，尚有普通关卡可扫荡")
                return
            self.ui.click((851, selected[1]+16))
            for _ in range(100):
                s = self.ui.capture()
                current = self.ui.number(s, (775, 395, 840, 436))
                if current is None:
                    raise EventUIError("扫荡次数无法识别")
                if current == count:
                    break
                self.ui.click((885 if current < count else 733, 413), delay=.1)
            else:
                raise EventUIError("设置扫荡次数超出上限")
            s = self.ui.capture()
            if s.find("体力不足", (35, 440, 470, 500)):
                self.ui.expect_click("取消", (460, 440, 710, 520), exact=True)
                self.report["pending"].append("系统扫荡体力不足；未购买体力")
                return
            button = s.find("一键扫荡", (700, 440, 920, 520), exact=True)
            if button is None or not s.blue_button(button):
                self.ui.expect_click("取消", (460, 440, 710, 520), exact=True)
                self.report["pending"].append("扫荡按钮不可用，停止扫荡并继续活动领奖")
                return
            self.ui.save(f"sweep_{batch:02d}_plan", s)
            self.ui.click(button)
            if self.settle_sweep(selected[0], count, cost, selected[2], stamina) is False:
                return
            self.log(f"系统扫荡 {selected[0]} × {count}")
        raise EventUIError("扫荡批次数达到上限")

    def settle_sweep(self, expected_name: str, expected_count: int, cost: int, remaining_before: int | None = None, stamina_before: int | None = None) -> bool | None:
        seen_result = False
        confirmed = False
        for _ in range(35):
            s = self.ui.capture()
            self.ui.save("sweep_transition", s)
            if s.find("正在.*连接|数据连接|加载中|下载中", (0, 0, 960, 100)):
                # The confirmation closes before the server updates counters.
                # This dimmed bulk list is not the final settlement state.
                time.sleep(.6)
                continue
            if s.find("体力回复|体力恢复|购买体力"):
                item = s.find("取消", (200, 300, 800, 520), exact=True)
                if item:
                    self.ui.click(item)
                raise EventUIError("扫荡意外请求补充体力，已取消")
            if s.event_quests and seen_result:
                return
            if (confirmed or seen_result) and s.find("关卡一览", (300, 0, 700, 70)):
                row = s.find(re.escape(expected_name), (35, 135, 350, 375), exact=True)
                left = s.find(r"\d+/\d+", (435, row.center[1], 495, row.center[1]+48)) if row else None
                remaining = int(normalized(left.text).split("/")[0]) if left else None
                stamina = s.number((270, 386, 335, 416))
                verified = (remaining_before is not None and remaining == remaining_before-expected_count)
                if remaining_before is None:
                    verified = seen_result or (stamina_before is not None and stamina is not None
                                               and 0 <= stamina-(stamina_before-expected_count*cost) <= 1)
                    if not verified:
                        self.report["pending"].append("普通扫荡结算未能核实，停止追加扫荡并继续活动领奖")
                        self.ui.click(s.find("取消", (460, 440, 710, 520), exact=True))
                        self.ui.wait(lambda s: s.event_quests, "停止普通扫荡")
                        return False
                if not verified:
                    raise EventUIError("扫荡后次数/体力变化未能核实，停止重复消耗")
                self.ui.click(s.find("取消", (460, 440, 710, 520), exact=True))
                self.ui.wait(lambda s: s.event_quests, "扫荡完成返回关卡")
                return
            if s.find("一?键扫荡确认", (250, 0, 710, 70)):
                if confirmed:
                    time.sleep(.5)
                    continue
                rows = s.all(r"活动关卡[HN]-\d+", (35, 90, 360, 330))
                spend = s.number((225, 340, 265, 375))
                if (len(rows) != 1 or normalized(rows[0].text) != expected_name
                        or spend != expected_count*cost):
                    raise EventUIError("最终扫荡确认与计划不一致，未确认消耗")
                item = s.find("挑战", (460, 445, 720, 520), exact=True)
                confirmed = item is not None
            elif s.find("扫荡确认|使用扫荡券|消耗扫荡券|进行扫荡"):
                item = s.find("确认|确定|OK", (450, 300, 920, 525), exact=True)
            elif s.find("扫荡结果|获得道具|获得报酬|扫荡完成|扫荡券使用结果"):
                seen_result = True
                item = s.find("全部跳过|跳过|确认|确定|关闭|OK", (200, 300, 950, 535), exact=True)
            elif s.find("限定商店|限时商店"):
                item = s.find("取消|关闭", (200, 300, 800, 525), exact=True)
            else:
                item = None
            if item:
                self.ui.click(item)
            else:
                time.sleep(.7)
        raise EventUIError("系统扫荡结果未确认，停止重复消耗并保存截图")

    def exchange(self) -> None:
        s = self.home()
        if s.number((260, 340, 315, 377)) == 0:
            self.log("活动首页券余额为 0，跳过兑换")
            return
        self.ui.click(s.find("报酬[交兑]换", (180, 300, 350, 460)))
        self.ui.wait(lambda s: s.find(EXCHANGE_TITLE, (0, 0, 300, 65)), "活动兑换")
        before = None
        total = 0
        for _ in range(80):
            self.check_deadline()
            s = self.ui.capture()
            if self.entry_dialog(s):
                continue
            if (s.find("一键交换完毕|交换结果|获得报酬", (200, 100, 780, 250))
                    # The second receipt lists the items over the page and
                    # names no title (2026-12-10).
                    or s.find("获得的报酬将会直接增加到持有道具中", (200, 340, 760, 410))):
                self.ui.expect_click("确认|确定|关闭", (250, 300, 730, 480), exact=True)
                continue
            if s.find(EXCHANGE_TITLE, (0, 0, 300, 65)) and s.find("奖励券", (710, 420, 940, 470)):
                current = self.ui.number(s, (855, 423, 945, 465))
                if current is None:
                    raise EventUIError("活动奖励券余额无法确认")
                if before is not None:
                    if current >= before:
                        raise EventUIError("一键兑换后券数未减少，停止重复点击")
                    total += before-current
                if current == 0:
                    self.ui.save("exchange_empty", s)
                    self.log(f"本轮兑换 {total} 张活动奖励券，余额已确认 0")
                    self.home()
                    return
                button = s.find("一键交换", (710, 325, 940, 390), exact=True)
                consume = s.find(r"消耗\d+张", (710, 385, 940, 420))
                if not button or not consume or int(re.search(r"\d+", consume.text)[0]) != current:
                    raise EventUIError("一键兑换消耗与活动券余额不一致")
                before = current
                self.ui.save("exchange_plan", s)
                self.ui.click(button, delay=1.5)
            elif s.find(EXCHANGE_TITLE, (0, 0, 300, 65)):
                item = s.find("确认|确定|关闭", (250, 350, 730, 480), exact=True)
                if item:
                    self.ui.click(item)
                else:
                    time.sleep(.5)
            else:
                time.sleep(.5)
        raise EventUIError("活动券兑换达到步骤上限")

    def unreconciled(self, entered: bool, error: Exception) -> None:
        # No per-click journal: past the entrance an error may sit between a
        # sweep, battle or exchange and its balance check.
        if entered:
            self.report['pending_unreconciled'] = '剧情活动中途中断，消费或战斗结果未核实：'+str(error)

    def run_only(self, step: str) -> TaskReport:
        if step not in ('stories', 'memoirs', 'missions', 'sweep', 'exchange'):
            raise ValueError(f'未知活动步骤: {step}')
        entered = False
        try:
            self.report_progress(f'进入活动 · {step}')
            if entered := self.enter():
                self.report_progress(f'处理活动步骤 · {step}', 0, 1)
                getattr(self, step)()
                self.report_progress(f'活动步骤已处理 · {step}', 1, 1)
                self.report['status'] = 'partial' if self.report['pending'] else 'complete'
            else:
                self.report['status'] = 'unavailable'
            return self.report
        except Exception as error:
            self.report['status'] = 'error'
            self.report['pending'].append(str(error))
            self.unreconciled(entered, error)
            self.ui.save('error')
            raise
        finally:
            atomic_json(self.ui.output / 'report.json', self.report)

    def first_clear(self, battles) -> None:
        """A first clear without a usable party must not cost the day's stories,
        missions and exchange. Any other doubt after an advance still stops."""
        try:
            battles.first_clear()
        except EventUIError as error:
            from .event_first_clear import StaminaShortage
            from .task_home import ToHomePage
            if self.report.get('first_clear_runs') and not isinstance(error, StaminaShortage):
                raise
            self.ui.save('first_clear_stopped')
            self.report['pending'].append('首通未完成：' + str(error))
            self.log('首通未完成，继续其余活动步骤：' + str(error))
            ToHomePage(self.robot).run(timeout=60)
            if not self.enter():
                raise EventUIError('首通停止后无法返回活动首页') from error

    def run(self, hard_chapter: bool = True, exhaust_power: bool = False, *, only: str = 'all') -> TaskReport:
        if only != 'all':
            return self.run_only(only)
        entered = False
        try:
            self.report_progress('进入剧情活动')
            if not self.enter():
                self.report["status"] = "unavailable"
                return self.report
            entered = True
            if self.options.get("first_clear", False) or self.options.get("bosses", True):
                from .event_battle import EventBattles
                battles = EventBattles(self)
            stages = []
            if self.options.get("first_clear", False):
                stages.append(('首次过关', lambda: self.first_clear(battles)))
            if self.options.get('bosses', True) and self.options.get('stories', True):
                stages.append(('剧情', self.stories))
            if self.options.get("bosses", True):
                stages.append(('首领', battles.bosses))
            if hard_chapter:
                stages.append(('困难扫荡', self.sweep))
            if exhaust_power:
                stages.append(('普通扫荡', lambda: self.sweep(hard=False)))
            if self.options.get("stories", True) and not self.options.get('bosses', True):
                stages.append(('剧情', self.stories))
            if self.options.get("memoirs", True):
                stages.append(('回忆录', self.memoirs))
            if self.options.get("missions", True):
                stages.append(('任务奖励', self.missions))
            if self.options.get("exchange", True):
                stages.append(('兑换', self.exchange))
            for index, (label, action) in enumerate(stages):
                self.report_progress(f'剧情活动 · {label}', index, len(stages))
                action()
            if stages:
                self.report_progress('剧情活动步骤已处理', len(stages), len(stages))
            self.report["status"] = "complete" if not self.report["pending"] else "partial"
            return self.report
        except Exception as error:
            failure(error)
            self.report["status"] = "error"
            self.report["pending"].append(str(error))
            self.unreconciled(entered, error)
            self.ui.save("error")
            raise
        finally:
            atomic_json(self.ui.output / "report.json", self.report)

@register("clear_campaign_first_time")
class ClearCampaignFirstTime(TimeLimitTask):
    """兼容旧任务名；以关卡实际进度恢复首次过图。"""
    @staticmethod
    def valid(event_news: EventNews, args: list[Any] | None = None) -> tuple[type[BaseTask], list[Any] | None] | None:
        return ClearCampaignFirstTime, args

    def run(self, exhaust_power: bool = False) -> TaskReport:
        runner = CampaignClean(self.robot)
        runner.options['first_clear'] = True
        return runner.run(True, exhaust_power)
