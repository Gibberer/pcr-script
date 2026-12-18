"""Character level limit break with a generic Astraea ring, then auto-enhance.

Observed 2026-12-10 (CN, LeiDian 960x540): the 等级强化 tab's
"角色等级界限突破" row opens the ring list; one generic 阿斯特莱亚戒指 lifts
the level and skill caps by 10, and the page's 自动强化 then levels the
character. See docs/game-knowledge/characters.md.
"""
from __future__ import annotations

import re

from .screen import EventUI, EventUIError, normalized
from ..run_session import clock as time

DETAIL_TITLE = (40, 0, 250, 65)
LEVEL_TAB = (530, 55, 625, 95)
BREAK_ROW = (560, 130, 760, 200)
BREAK_CONFIRM = (795, 135, 895, 195)
LEVEL_VALUE = (230, 410, 300, 442)
RING_TITLE = (300, 25, 660, 62)
RING_CARD = (470, 305, 810, 340)
RING_STOCK = (590, 355, 700, 385)
RING_STOCK_DIGITS = ((625, 354, 662, 386), (605, 354, 672, 386))
RING_PREVIEW = (40, 235, 440, 300)
USE_BUTTON = (490, 455, 690, 505)
CONFIRM_TITLE = (300, 20, 660, 65)
SUBMIT_BREAK = (490, 450, 690, 505)
AUTO_BUTTON = (305, 410, 440, 460)
AUTO_TITLE = (330, 20, 630, 65)


def detail_level(screen) -> int | None:
    item = screen.find(r'^\d{3}$', LEVEL_VALUE, exact=True)
    return int(normalized(item.text)) if item and item.score >= .9 else None


def _number(text: str) -> int | None:
    digits = re.sub(r'[^\d]', '', text)
    return int(digits) if digits else None


def _confirm_names(ui, screen, name):
    """The confirmation names the character beside a blue ornament; a short
    name (若菜, 2026-12-10) can be missed by the full-frame pass."""
    if normalized(name) in normalized(screen.text((250, 120, 710, 200))):
        return True
    region = ui.read_region(screen, (275, 128, 520, 160))
    return normalized(name) in normalized(''.join(t.text for t in region.items if t.score >= .9))


def break_level_limit(ui: EventUI, name: str, *, check=lambda: None) -> dict:
    """On an open 角色强化 page of the confirmed costume, spend one generic
    ring if the cap can still be lifted, then auto-enhance level and skills.

    Returns dict(status=already|broken|no_ring, before=..., after=...).
    Every spend is preceded by its own preview: the ring list must name this
    costume and show "+10" for one ring; auto-enhance must show a mana cost
    within the visible balance."""
    check()
    ui.expect_click('等级强化', LEVEL_TAB, exact=True)
    s = ui.wait(lambda f: f.find('角色强化', DETAIL_TITLE) and f.find('迷你经验药剂|角色等级界限突破', (470, 105, 925, 300))
                and detail_level(f) is not None, '等级强化页签')
    before = detail_level(s)
    result = dict(name=name, before=before)
    if not s.find('角色等级界限突破', BREAK_ROW):
        # Some characters have no break row at all (矛依未(新年), 2026-12-10;
        # the condition is unknown). Nothing can be spent here.
        result['status'] = 'unavailable'
        return result
    ui.click(s.find('确认', BREAK_CONFIRM, exact=True) or (843, 165))
    # A capped character only flashes "已到达上限，无法进行界限突破。" for
    # about two seconds; watch several frames for it or the ring list.
    for _ in range(8):
        s = ui.capture()
        if s.find('阿斯特莱亚戒指一览', RING_TITLE) or s.find('已到达上限'):
            break
        time.sleep(.3)
    if not s.find('阿斯特莱亚戒指一览', RING_TITLE):
        if not s.find('已到达上限'):
            raise EventUIError('界限突破入口状态未知')
        result['status'] = 'already'
    else:
        compact = normalized(s.text((40, 100, 440, 200)))
        if normalized(name) not in compact:
            raise EventUIError('戒指一览中的角色与目标衣装不一致')
        stock_item = s.find(r'^\d+$', RING_STOCK, exact=True)
        stock = _number(stock_item.text) if stock_item else None
        if stock is None:
            # A single digit ("9", 2026-12-10) can be missed by the full-frame
            # pass; a tight crop around the right-aligned count reads it.
            for roi in RING_STOCK_DIGITS:
                region = ui.read_region(s, roi, classify=False)
                digits = [t for t in sorted(region.items, key=lambda t: t.box[0][0])
                          if re.fullmatch(r'\d+', normalized(t.text)) and t.score >= .9]
                if digits:
                    stock = _number(''.join(t.text for t in digits))
                    break
        if stock is None:
            raise EventUIError('阿斯特莱亚戒指持有数未知')
        if stock < 1:
            ui.expect_click('关闭', (270, 455, 470, 505), exact=True)
            result['status'] = 'no_ring'
            return result
        ui.expect_click('阿斯特莱亚戒指', RING_CARD, exact=True)
        s = ui.wait(lambda f: f.find('角色等级上限', RING_PREVIEW), '界限突破预览', timeout=10)
        preview = normalized(s.text(RING_PREVIEW))
        match = re.search(r'角色等级上限(\d{3})\D*?(\d{3})\(\+10\)', preview)
        if not match or int(match[2]) != int(match[1])+10:
            raise EventUIError('界限突破预览不是等级上限+10')
        result['cap_before'], result['cap_after'] = int(match[1]), int(match[2])
        result['ring_stock_before'] = stock
        result['preview'] = str(ui.save('level_break_preview_'+normalized(name), s))
        ui.expect_click('使用', USE_BUTTON, exact=True)
        s = ui.wait(lambda f: f.find('角色等级界限突破确认', CONFIRM_TITLE), '界限突破确认')
        if not _confirm_names(ui, s, name):
            raise EventUIError('界限突破确认页角色不一致')
        check()
        ui.expect_click('界限突破', SUBMIT_BREAK, exact=True)
        ui.wait(lambda f: f.find('角色强化', DETAIL_TITLE) and not f.find('角色等级界限突破确认', CONFIRM_TITLE)
                and detail_level(f) is not None, '界限突破完成', timeout=15)
        result['status'] = 'broken'
    s = auto_enhance(ui, name, check=check)
    result['after'] = detail_level(s)
    if result['status'] == 'broken' and (result['after'] is None or result['after'] <= before):
        raise EventUIError('界限突破后自动强化未提升等级')
    return result


def auto_enhance(ui: EventUI, name: str, *, check=lambda: None):
    """The detail page's own auto-enhance, limited to level and skills."""
    check()
    # Nothing left to raise only flashes "没有可强化的部分。" (2026-12-10).
    # Right after a break the "等级上限+10" animation can swallow the tap
    # (2026-12-10, 真步(探索者)), so tap again when nothing answered.
    for _ in range(3):
        s = ui.capture()
        ui.click(s.find('自动强化', AUTO_BUTTON) or (370, 435))
        for _ in range(10):
            s = ui.capture()
            if s.find('自动强化确认', AUTO_TITLE) or s.find('没有可强化'):
                break
            time.sleep(.4)
        else:
            continue
        break
    if not s.find('自动强化确认', AUTO_TITLE):
        if not s.find('没有可强化'):
            raise EventUIError('自动强化结果未知')
        return ui.capture()
    if not s.find('仅强化角色等级和技能等级', (360, 395, 680, 445)):
        raise EventUIError('自动强化确认页布局未知')
    cost = s.find(r'^[\d,]+$', (370, 105, 480, 140), exact=True)
    balance = s.find(r'^[\d,]+$', (560, 105, 700, 140), exact=True)
    if not cost or not balance or _number(cost.text) > _number(balance.text):
        raise EventUIError('自动强化玛那预览未知或不足')
    ui.save('level_auto_enhance_'+normalized(name), s)
    check()
    ui.expect_click('确认', (490, 450, 690, 505), exact=True)
    return ui.wait(lambda f: f.find('角色强化', DETAIL_TITLE) and not f.find('自动强化确认', AUTO_TITLE)
                   and detail_level(f) is not None, '自动强化完成', timeout=20)
