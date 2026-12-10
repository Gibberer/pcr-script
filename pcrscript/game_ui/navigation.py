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


def exploration_list_exit(screen):
    title = screen.find('探险队伍一览', (250, 15, 710, 65), exact=True)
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


def battle_result_exit(screen):
    """A task stopped on a settled result; the battle cost is already decided."""
    total = screen.find('伤害合计', (35, 0, 160, 42), exact=True)
    # Event multi-phase bosses label the corner with the phase and attempts
    # left instead (2026-11-30 special+). Only 下一步 is pressed; 再次挑战
    # beside it would spend another attempt.
    total = total or screen.find(r'阶段\d+', (0, 0, 90, 50), exact=True)
    report = screen.find('伤害报告', (790, 15, 945, 65), exact=True)
    following = screen.find('下一步', (740, 455, 920, 525), exact=True)
    return following if total and report and following and min(total.score, report.score, following.score) >= .95 else None
