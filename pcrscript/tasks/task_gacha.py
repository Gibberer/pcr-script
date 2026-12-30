from .image import ImageTask
from typing import TYPE_CHECKING

from ..constants import *
from pcrscript.actions import *

if TYPE_CHECKING:
    from pcrscript import Robot

from .base import TimeLimitTask, EventNews, TaskReport
from .registry import register
from ..game_ui.screen import EventScreen, EventUI, EventUIError
from ..run_session import clock as time

# 右下角的十连按钮；左侧相邻的是付费宝石单抽和用券抽取，不得纳入。
FREE_DRAW_BUTTON = (815, 345, 940, 440)
# 底栏扭蛋图标上的「10连免费」角标，仅在仍有免费十连时显示。
FREE_DRAW_BADGE = (710, 470, 765, 510)


def free_draw_button(screen: EventScreen):
    """The ten-draw button itself must say it is free; a limit ribbon is not proof."""
    if (screen.find('10次抽取', FREE_DRAW_BUTTON, exact=True)
            and screen.find('免费', FREE_DRAW_BUTTON, exact=True)):
        return screen.find('10次抽取', FREE_DRAW_BUTTON, exact=True).center
    return None


def free_draw_confirmation(screen: EventScreen):
    """The confirm dialog states the price; only an explicitly free ten-draw passes."""
    button = screen.find('确认', (485, 440, 700, 515), exact=True)
    if screen.find('免费抽取10次扭蛋[。.]?', (240, 90, 720, 150), exact=True) and screen.blue_button(button):
        return button
    return None


def free_draw_badge(screen: EventScreen) -> bool:
    return bool(screen.find('10连', FREE_DRAW_BADGE) and screen.find('免费', FREE_DRAW_BADGE))

@register("free_gacha", requires_home=True)
class FreeGacha(ImageTask, TimeLimitTask):
    '''
    抽取免费十连
    '''
    @staticmethod
    def valid(event_news:EventNews, args=None):
        if FreeGacha.event_valid(event_news.freeGacha):
            return FreeGacha, args

    def find_free_draw(self, ui: EventUI, timeout: float = 8):
        """Wait out the banner transition before deciding the button is absent."""
        deadline = time.monotonic() + timeout
        while True:
            screen = ui.capture()
            target = free_draw_button(screen)
            if target or time.monotonic() >= deadline:
                return target, screen
            time.sleep(.5)

    def run(self, multi=False) -> TaskReport:
        draw_actions = [
            SleepAction(0.5),
            ClickAction(template='btn_ok_blue'),
            MatchAction('btn_skip', matched_actions=[ClickAction()], unmatch_actions=[
                        ClickAction(pos=(50, 300))])
        ]
        self.action_squential(
            ClickAction(template='icon_gacha'),
            MatchAction('btn_setting_blue', matched_actions=[ClickAction()], unmatch_actions=[
                        ClickAction(template='btn_close')], timeout=5),
            MatchAction('btn_role_detail', unmatch_actions=[
                        ClickAction(template='btn_close'),ClickAction(template='icon_gacha')]),
        )
        ui = EventUI(self.driver)
        target, screen = self.find_free_draw(ui)
        if target is None:
            if free_draw_badge(screen):
                ui.save('free_gacha_unrecognized', screen)
                return dict(status='partial', reason='仍显示10连免费，但当前扭蛋页未确认免费十连按钮，未抽取')
            return dict(status='already_complete', reason='没有剩余的免费十连')
        self.action_squential(
                ClickAction(pos=target),
                SleepAction(0.5),
                IfCondition("symbol_reward_select", meet_actions=[
                    ClickAction(pos=(600, 265)),
                    SleepAction(0.5),
                    ClickAction(template="btn_ok_blue", timeout=5),
                    SleepAction(0.5),
                    ClickAction(template="btn_close"),
                    SleepAction(0.5),
                    ClickAction(pos=target),
                ]), # 处理附奖扭蛋必须选择的情况
        )
        try:
            ui.wait(free_draw_confirmation, '免费十连确认弹窗', timeout=10)
        except EventUIError:
            ui.save('free_gacha_confirmation')
            raise EventUIError('确认弹窗未写明免费抽取10次，未确认抽取')
        self.action_squential(
                *draw_actions,
                MatchAction('btn_ok', matched_actions=[ClickAction()],
                            unmatch_actions=[
                            ClickAction(pos=(50, 300)),
                            IfCondition('btn_draw_again', meet_actions=[
                                ClickAction(template='btn_draw_again'),
                                *draw_actions
                            ]) if multi else IfCondition('btn_cancel', meet_actions=[
                                ClickAction(template='btn_cancel'),
                                SkipAction()
                            ])
                            ]),
                MatchAction('btn_setting_blue', matched_actions=[
                            ClickAction()], timeout=5),
        )
        target, screen = self.find_free_draw(ui)
        if target is None and not free_draw_badge(screen):
            return dict(status='complete')
        ui.save('free_gacha_after', screen)
        return dict(status='partial', reason='抽取流程结束后仍显示免费十连')


@register("normal_gacha", requires_home=True)
class NormalGacha(ImageTask):
    '''
    普通扭蛋
    '''

    def run(self):
        self.action_squential(
            ClickAction(template='icon_gacha'),
            MatchAction('btn_setting_blue', matched_actions=[ClickAction()], unmatch_actions=[
                        ClickAction(template='btn_close')], timeout=3),
            MatchAction('btn_role_detail', unmatch_actions=[
                        ClickAction(template='btn_close')]),
            ClickAction(pos=(877, 72)),
            MatchAction('btn_ok_blue',
                        matched_actions=[ClickAction()],
                        unmatch_actions=[ClickAction(pos=(722, 347))]),
            MatchAction('btn_ok',
                        matched_actions=[ClickAction()],
                        unmatch_actions=[ClickAction(pos=(50, 300)),]),
            MatchAction('btn_setting_blue', matched_actions=[
                        ClickAction()], timeout=5),
        )
