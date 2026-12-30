"""Non-consuming exits shared by independent task entry flows."""


def character_story_skip(ui, screen) -> bool:
    """Skip a character story that a clear or win opens before the result.

    Observed after deep-area clears and an abyss-subjugation outpost win
    (2026-12-03 CN, love-plaza scene). Require the dialogue text with the
    top-right skip icon, or a named skip confirmation; never dismiss an
    arbitrary popup by its button color."""
    from ..templates import ImageTemplate
    if screen.find('剧情梗概|跳过这个剧情|跳过剧情吗|跳过这个视频'):
        button = screen.find('跳过', (460, 300, 720, 500), exact=True)
        if button:
            ui.click(button)
            return True
        return False
    if (screen.find('.+', (190, 395, 770, 500))
            and not screen.find('进行中战斗|战斗胜利|战斗失败|深域关卡|队伍编组')
            and (button := ImageTemplate('btn_skip', threshold=.93,
                                         roi=(850, 0, 950, 80)).match(screen.image))):
        ui.click(button)
        return True
    return False


def data_download_confirm(screen):
    """Client 12.6.1 asks before fetching an activity's in-game data
    (2026-12-30 story event). It only downloads game resources; a story
    prompt that also offers voice data keeps its own voiceless choice."""
    title = screen.find('数据下载', (300, 110, 660, 175), exact=True)
    if (title is None or title.score < .95
            or not screen.find('即将下载新增数据', (240, 180, 720, 300))
            or screen.find('语音', (240, 110, 720, 420))):
        return None
    button = screen.find('确认', (485, 340, 700, 405), exact=True)
    return button if button and button.score >= .95 and screen.blue_button(button) else None


def exploration_list_exit(screen):
    # Read-only list dialogs whose 关闭 spends nothing: the exploration party
    # list and a level-break ring list left open by an interrupted run.
    title = screen.find('探险队伍一览|阿斯特莱亚戒指一览', (250, 15, 710, 65), exact=True)
    close = screen.find('关闭', (350, 440, 615, 520), exact=True)
    return close if title and close and min(title.score, close.score) >= .95 else None


def native_input_exit(screen):
    """Android's edit strip left open by a stopped name search hides the
    page's own buttons (2026-12-10 Luna Tower formation). Its 确定 only
    commits the search text; afterwards the page's own exit is visible."""
    confirm = screen.find('确定', (800, 450, 940, 530), exact=True)
    if confirm is None or confirm.score < .95:
        return None
    strip = screen.image[440:540].reshape(-1, 3)
    return confirm if float(strip.mean()) > 235 and float(strip.std()) < 40 else None


def character_page_exit(screen):
    """角色强化 has a blue 确认 (level break) that a generic blue-button
    click would press, reopening the ring list; leave by the 我的主页 tab."""
    title = screen.find('角色强化', (55, 15, 200, 50), exact=True)
    home = screen.find('我的主页', (20, 500, 135, 535), exact=True)
    return home if title and home and min(title.score, home.score) >= .9 else None


def battle_result_exit(screen):
    """A task stopped on a settled result; the battle cost is already decided."""
    total = screen.find('伤害合计', (35, 0, 160, 42), exact=True)
    # Event multi-phase bosses label the corner with the phase and attempts
    # left instead (2026-11-30 special+). Only 下一步 is pressed; 再次挑战
    # beside it would spend another attempt.
    total = total or screen.find(r'阶段\d+', (0, 0, 90, 50), exact=True)
    # A revival boss WIN puts its total in the bottom panel instead
    # (输出总伤害, observed 2026-12-09) with an empty top-left corner.
    total = total or screen.find('输出总伤害', (110, 465, 270, 515), exact=True)
    report = screen.find('伤害报告', (790, 15, 945, 65), exact=True)
    following = screen.find('下一步', (740, 455, 920, 525), exact=True)
    if following and following.score >= .95 and not screen.find('再次挑战', exact=True):
        # The following page lists the drops under WIN (observed 2026-12-09).
        # An auto-advance leaves 战斗胜利 there; its artwork is often unread,
        # and the 初次通关 ribbon proves the same settlement (2026-12-30).
        win = (screen.find('WIN|战斗胜利', (330, 0, 630, 130), exact=True)
               or screen.find('初次通关', (180, 185, 295, 215), exact=True))
        items = screen.find('获得道具', (380, 125, 580, 170), exact=True)
        if win and items and min(win.score, items.score) >= .95:
            return following
    return following if total and report and following and min(total.score, report.score, following.score) >= .95 else None
