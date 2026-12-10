"""Read party members in the real game and reject unverified builds."""
from __future__ import annotations
from typing import Sequence
from .base import Screenshot, Point, Region, TaskReport
from .event_strategy import EventParty
from ..game_ui.screen import EventUI, EventScreen
from dataclasses import asdict
import re
from uuid import uuid4
from ..run_session import atomic_json, clock as time

import cv2 as cv
import numpy as np

from .event_strategy import CharacterStatus, skill_names, readiness
from ..game_ui.screen import EventUIError, normalized
from ..game_ui.avatars import AvatarIndex, card_rectangles, search_card_rectangles, face_crop, feature
from ..game_ui.equipment import EquipmentBadges
from ..game_ui.character_search import search_character_candidates as search_character, search_text_confirmed, search_input_confirmation, search_reset_confirmed
from .portrait_selection import PortraitSelection


def count_stars(image: Screenshot) -> int | None:
    hsv = cv.cvtColor(image[103:129, 589:705], cv.COLOR_BGR2HSV)
    mask = ((hsv[:, :, 0] >= 12) & (hsv[:, :, 0] <= 40) | (hsv[:, :, 0] >= 140)) & (hsv[:, :, 1] > 90) & (hsv[:, :, 2] > 120)
    # Adjacent star outlines touch; connected-components merge them. Sample
    # each of the six fixed slots, including the pink sixth-star variant.
    stars = sum(float(np.mean(mask[2:23, x-6:x+7])) > .18 for x in (10, 28, 46, 64, 82, 100))
    return stars if 1 <= stars <= 6 else None


def skill_title_pattern(title: str) -> str:
    # Musical decoration is sometimes omitted by OCR. Keep every actual word
    # and the evolution '+' exact; only the decorative note is optional.
    return re.escape(normalized(title)).replace('♪', '[♪♫]?')


class EventFormation(PortraitSelection):
    requires_declared_build = True
    infer_costume_from_skills = False
    detail_close_pattern = '确认'
    formation_title_pattern = '队伍编组'
    slots = [(96+109*i, 452) for i in range(5)]
    slot_top = 405
    search_top = 177
    defocus = (190, 390)
    all_filter_area = (30, 65, 115, 108)
    search_field_area = (300, 110, 640, 165)
    search_reset_area = (640, 105, 755, 165)
    search_reset = (691, 135)
    search_field = (480, 136)
    search_reveal = ((480, 170), (480, 350))
    roster_scroll = ((914, 340), (914, 200))

    def occupied_slots(self, screen: EventScreen) -> list[Point]:
        top = self.slot_top
        return [pos for pos in self.slots if float(np.mean(cv.cvtColor(
            screen.image[top+10:top+89, pos[0]-38:pos[0]+38], cv.COLOR_BGR2HSV)[:, :, 1] > 70)) > .15]

    def search_rectangles(self, image: Screenshot) -> list[Region]:
        return search_card_rectangles(image, top=self.search_top)

    def select_card(self, pos):
        """Wait for selection and delayed search-result refresh together."""
        expected_count = len(self.occupied_slots(self.ui.capture(ocr=False)))+1
        self.ui.click(pos)
        previous = None
        def settled(screen):
            nonlocal previous
            if len(self.occupied_slots(screen)) != expected_count:
                previous = None
                return False
            # Roster-name OCR can omit an unchanged short label between frames.
            # The search field's reset plus the selected-member count is the
            # refresh boundary; noisy labels must not prevent it from settling.
            stamp = normalized(screen.text(self.search_field_area))
            stable = stamp == previous
            previous = stamp
            return stable
        self.ui.wait(settled, '选人后搜索结果稳定', timeout=15)

    @staticmethod
    def search_identity_candidate(screen, rectangle, identity, wanted):
        identity = normalized(identity) if identity is not None else None
        if identity is None or identity == wanted:
            return True
        x, y, w, _ = rectangle
        # A stale or mistaken avatar match must not hide a card whose own
        # visible name is exact. inspect() still verifies its skills before
        # the character can join the party.
        displayed = normalized(screen.text((x, y-4, x+w, y+26)))
        # Cards often omit outfit suffixes. A same-base label nominates a
        # candidate for inspection, where mismatched avatar identities force
        # both ordinary skill names to prove the requested outfit.
        return displayed in (wanted, wanted.split('(')[0])

    def resolve_requirement(self, requirement, actual):
        return requirement

    def member_readiness(self, requirement, actual):
        return readiness(self.resolve_requirement(requirement, actual), actual)

    def __init__(self, ui: EventUI) -> None:
        self.ui = ui
        self.observed = {}
        self.equipment_details = {}
        self.database = 'cache/redive_cn.db'
        self.avatars = AvatarIndex()
        self.badges = EquipmentBadges()

    def inspect(self, pos: Point, full: bool = True, rectangle: Region | None = None, expected_name: str | None = None,
                verify_skills: bool = True) -> CharacterStatus:
        evidence_suffix = '_'+uuid4().hex[:8] if self.infer_costume_from_skills else ''
        before = self.ui.capture(ocr=False)
        rect = rectangle or next((r for r in card_rectangles(before.image)
                     if r[0] <= pos[0] <= r[0]+r[2] and r[1] <= pos[1] <= r[1]+r[3]), None)
        face = face_crop(before.image, rect).copy() if rect else None
        identity = self.avatars.query([face])[0] if face is not None else None
        identity = normalized(identity) if identity is not None else None
        equipment, evidence = self.badges.observe(self.ui, rect) if full and rect else (None, None)
        self.ui.swipe(pos, pos, 900)
        try:
            s = self.ui.wait(lambda s: s.find("角色详情", (300, 0, 650, 70)), "角色详情", timeout=10)
        except EventUIError:
            # A long press occasionally registers as nothing (2026-11-30).
            # Retry only while the same formation card list is still shown.
            if not self.ui.capture().find("队伍编组", (300, 0, 650, 70)):
                raise
            self.ui.swipe(pos, pos, 900)
            s = self.ui.wait(lambda s: s.find("角色详情", (300, 0, 650, 70)), "角色详情")
        if s.find('检测到手柄'):
            # Android's connection toast can temporarily cover the name and
            # level. Wait for this observed overlay; never infer hidden text.
            s = self.ui.wait(lambda frame: not frame.find('检测到手柄'), '手柄连接提示消失', timeout=8)
        names = s.all(".+", (488, 65, 750, 97))
        expected_base = normalized(expected_name or identity or '').split('(')[0]
        detected_base = normalized(''.join(i.text for i in names)).split('(')[0]
        if not names or (expected_base and detected_base != expected_base):
            # The full-frame detector can misread short names beside the blue
            # ornament. Retry the known name field at 3x; still require skills
            # to establish the costume instead of trusting the requested name.
            local = self.ui.read_region(s, (490, 65, 750, 97))
            local_names = [i for i in local.all('.+', (488, 65, 750, 97)) if i.score >= .6]
            if not local_names:
                # The ornament can read as a weak glyph ("章" 0.5) and hide a
                # short name such as 真步 (2026-12-10); skip it and reread.
                local = self.ui.read_region(s, (500, 65, 750, 97))
                local_names = [i for i in local.all('.+', (488, 65, 750, 97)) if i.score >= .6]
            if local_names:
                names = local_names
        if not names:
            raise EventUIError("角色全名无法识别")
        displayed = normalized("".join(i.text for i in names))
        # Verified glyph confusion in the name field (2026-09-22). This only
        # repairs the base name; the two skill names still prove the costume.
        if displayed.split('(')[0] == '干爱瑠':
            displayed = '千爱瑠' + displayed[len('干爱瑠'):]
        if displayed.split('(')[0] == '干歌':
            displayed = '千歌' + displayed[len('干歌'):]
        candidate = normalized(expected_name or identity or displayed)
        same_base = candidate.split("(")[0] == displayed.split("(")[0]
        name = candidate if same_base else displayed
        prior = self.observed.get(normalized(name))
        reusable_skill = (prior is not None and prior.identity_verified and prior.skill_level is not None
                          and prior.observed_at is not None and 0 <= time.time()-prior.observed_at < 3600)
        actual = CharacterStatus(name=name, level=s.number((535, 100, 585, 130)),
                                 rank=s.number((775, 100, 810, 130)), stars=count_stars(s.image))
        actual.identity_verified = bool(identity == name and same_base)
        actual.observed_at = time.time()
        if full and evidence is not None:
            actual.equipment_evidence = str(self.ui.save("equipment_"+name+evidence_suffix, evidence))
        if equipment is not None:
            actual.unique, actual.unique2 = equipment
        details = getattr(self, 'equipment_details', {}).get(normalized(name))
        if (actual.identity_verified and details and
                0 <= time.time()-details.get('observed_at', 0) < 300):
            values = details['values']
            for flag, stat in (('unique', 'unique_level'), ('unique2', 'unique2_stars')):
                # A positive live badge must agree with the inspected slot.
                # Numeric levels cannot transfer to another slot or empty gear.
                live = getattr(actual, flag)
                if live is None and type(values.get(flag)) is bool:
                    setattr(actual, flag, values[flag])
                if getattr(actual, flag) is True and values.get(flag) is True:
                    setattr(actual, stat, values.get(stat))
        actual.evidence = str(self.ui.save("character_"+normalized(name)+evidence_suffix, s))
        if full and (verify_skills or not actual.identity_verified
                     or (not reusable_skill and (not self.infer_costume_from_skills
                         or getattr(self, 'require_current_skills', False)))):
            self.ui.click(s.find("技能", (620, 132, 770, 170), exact=True))
            self.ui.wait(lambda frame: frame.find("连结爆发|技能|EX技能", (485, 175, 900, 438), exact=True),
                         "角色技能列表", timeout=15)
            # The detail dialog retains its last skill-list scroll position.
            # Read the top first so a long UB description cannot hide one of
            # the ordinary skills or leave fewer than three audited levels.
            previous = None
            for _ in range(6):
                top = self.ui.capture()
                text = normalized(top.text((485, 175, 900, 438)))
                if text == previous:
                    break
                previous = text
                self.ui.scrollbar(top, (903, 190, 912, 424), -1)
            candidates = None
            if self.infer_costume_from_skills:
                from .event_strategy import costume_skills
                candidates = costume_skills(displayed, getattr(self, 'database', 'cache/redive_cn.db'))
            wanted = skill_names(name, getattr(self, 'database', 'cache/redive_cn.db'))
            search_skills = {value for skills in candidates.values() for value in skills.values()} if candidates else set(wanted.values())
            found_names = set()
            levels = {}
            previous = None
            for page in range(8):
                s = self.ui.capture()
                self.ui.save(f"skills_{normalized(name)}{evidence_suffix}_{page}", s)
                text = normalized(s.text((485, 175, 900, 438)))
                for value in search_skills:
                    if s.find(skill_title_pattern(value), (580, 175, 800, 438), exact=True):
                        found_names.add(value)
                for label in s.all("等级", (790, 180, 840, 435)):
                    y = label.center[1]
                    value = s.number((842, y-14, 897, y+14))
                    roi = (570, y-18, 785, y+18)
                    skill = normalized(s.text(roi))
                    if (value is not None and s.find('技能', (575, y-50, 800, y-12), exact=True)
                            and not any(re.fullmatch(skill_title_pattern(v), skill) for v in search_skills)):
                        local = self.ui.read_region(s, roi, classify=False)
                        for title in search_skills:
                            if local.find(skill_title_pattern(title), roi, exact=True):
                                found_names.add(title)
                                skill = title
                                break
                    if value is not None and skill:
                        levels[skill] = value
                versions = candidates.values() if candidates else (wanted,)
                if len(levels) >= 3 and any(all(
                        any(skills.get(key) in found_names for key in
                            (f'main_skill_{i}', f'main_skill_evolution_{i}'))
                        for i in (1, 2)) for skills in versions):
                    break
                if text == previous:
                    break
                previous = text
                # Thumb travel scales with total content height; long UB
                # descriptions can make it jump over an ordinary skill title.
                # Keep overlapping body pages so titles and levels stay visible.
                if not self.ui.scrollbar(s, (903, 190, 912, 424), 1,
                                         content_distance=130, content_roi=(485, 175, 900, 438)):
                    break
            actual.skill_level = min(levels.values()) if len(levels) >= 3 else None
            # The UI omits costume suffixes. The two ordinary skill names
            # independently establish the variant, even if OCR only says 怜.
            if candidates:
                matches = [candidate for candidate, skills in candidates.items() if all(
                    any(skills.get(key) in found_names for key in (f'main_skill_{i}', f'main_skill_evolution_{i}'))
                    for i in (1, 2))]
                if len(matches) == 1:
                    name = actual.name = matches[0]
                    wanted = candidates[name]
                    same_base = True
                else:
                    same_base = False
            skill_identity = all(any(wanted.get(key) in found_names for key in
                                 (f"main_skill_{i}", f"main_skill_evolution_{i}")) for i in (1, 2))
            actual.identity_verified = bool(same_base and skill_identity)
            if actual.identity_verified and face is not None:
                self.avatars.add(normalized(name), face)
        elif full and reusable_skill:
            actual.skill_level = prior.skill_level
        if full:
            self.observed[normalized(name)] = actual
            atomic_json(self.ui.output / "roster.json", {k: asdict(v) for k, v in self.observed.items()})
        self.ui.expect_click(self.detail_close_pattern, (320, 450, 650, 515), exact=True)
        close_attempts = 0
        def close_remaining_dialog(screen):
            nonlocal close_attempts
            if close_attempts >= 3 or not screen.find('角色详情', (300, 0, 650, 70), exact=True):
                return
            button = screen.find(self.detail_close_pattern, (320, 450, 650, 515), exact=True)
            if button:
                close_attempts += 1
                self.ui.click(button)
        self.ui.wait(lambda s: s.find(self.formation_title_pattern, (300, 0, 650, 70), exact=True), "返回编队",
                     handle=close_remaining_dialog)
        return actual

    def inspect_current(self, full: bool = True, expected_names: Sequence[str] = (), *, verify_skills: bool = True) -> list[CharacterStatus]:
        """Inspect occupied slots; callers still validate the required roster."""
        if not full and expected_names:
            # An identity-only recheck: unambiguous slot portraits suffice.
            # Any unclear slot falls back to the detail pages below.
            order = self.portrait_order(expected_names, use_picks=False)
            if order is not None and set(order) == set(map(normalized, expected_names)):
                return [CharacterStatus(name, identity_verified=True) for name in order]
        results = []
        for pos in self.occupied_slots(self.ui.capture(ocr=False)):
            rect = (pos[0]-48, self.slot_top, 96, 96)
            actual = self.inspect(pos, full=full, rectangle=rect, verify_skills=verify_skills)
            if not actual.identity_verified:
                for name in expected_names:
                    if normalized(name).split("(")[0] == normalized(actual.name).split("(")[0]:
                        candidate = self.inspect(pos, rectangle=rect, expected_name=name)
                        if candidate.identity_verified:
                            actual = candidate
                            break
            results.append(actual)
        return results

    def prepare_search(self) -> bool:
        """Reveal the search bar and empty the slots; False when it stays hidden."""
        self.ui.wait(lambda s: s.find("队伍编组", (300, 0, 650, 70)), "队伍编组")
        self.ui.expect_click("全部", self.all_filter_area, exact=True)
        for _ in range(10):
            s = self.ui.capture()
            search = s.find("用角色名搜索|角色名", self.search_field_area) or s.find("重置", self.search_reset_area, exact=True)
            if search:
                break
            self.ui.swipe(*self.search_reveal)
        else:
            return False
        for _ in range(10):
            s = self.ui.capture(ocr=False)
            occupied = self.occupied_slots(s)
            if not occupied:
                return True
            self.ui.click(occupied[-1], delay=.3)
        raise EventUIError("当前队伍未能清空")

    def select(self, party: EventParty) -> tuple[bool, TaskReport]:
        """Use the game's hidden search bar, then one batch avatar query."""
        unspecified = [{"character": member.name, "reasons": ["攻略尚未明确专武开启状态"]}
                       for member in party.members if self.requires_declared_build
                       and (member.unique is None or member.unique2 is None)]
        if unspecified:
            return False, {"unready": unspecified}
        if (not getattr(self.ui.driver, 'supports_unicode_input', True)
                and any(not member.name.isascii() for member in party.members)):
            # Android's `input text` rejects Chinese on some emulators. The
            # existing full-roster scan verifies costumes without text input.
            return self._select_by_scrolling(party)
        absent = [m.name for m in party.members if normalized(m.name) in getattr(self, 'unowned', ())]
        if absent:
            # Candidate parties share members; a version already proven
            # missing this run cannot appear for the next candidate.
            return False, {"unready": [{"character": name, "reasons": ["本次运行已确认账号没有该版本的角色"]}
                                       for name in absent]}
        if not self.prepare_search():
            return self._select_by_scrolling(party)
        failures = []
        for member in party.members:
            print(f"[编队] 搜索并核对 {member.name}", flush=True)
            try:
                s = search_character(self.ui, member.name, defocus=self.defocus,
                                     field_area=self.search_field_area, reset=self.search_reset, field=self.search_field)
            except EventUIError as error:
                if not str(error).startswith(('后台角色搜索输入失败', '搜索词未确认写入')):
                    raise
                self._reset_search_for_scan()
                print('[编队] 搜索输入未确认，改为核验完整角色列表', flush=True)
                return self._select_by_scrolling(party)
            self.ui.save("search_"+normalized(member.name), s)
            if not s.find("队伍编组", (300, 0, 650, 70)):
                raise EventUIError("角色搜索后未处于编队页面")
            rects = self.search_rectangles(s.image)
            pictures = [face_crop(s.image, rect) for rect in rects]
            identities = [normalized(name) if name is not None else None for name in self.avatars.query(pictures)]
            wanted = normalized(member.name)
            scores = [0]*len(rects)
            matrix = getattr(self.avatars, 'matrix', None)
            if isinstance(matrix, np.ndarray):
                rows = [i for i, name in enumerate(self.avatars.names) if normalized(name) == wanted]
                if rows and pictures:
                    scores = (np.stack([feature(p) for p in pictures]) @ matrix[rows].T).max(axis=1)
            # Similarity only orders candidates. A low-confidence portrait
            # still needs both ordinary skills to establish the full costume.
            ranked = sorted(zip(rects, identities, scores), key=lambda pair: (pair[1] != wanted, -pair[2]))
            found = False
            for rect, identity, _ in ranked:
                if not self.search_identity_candidate(s, rect, identity, wanted):
                    continue
                x, y, w, h = rect
                pos = (x+w//2, y+h//2)
                prior = getattr(self, 'observed', {}).get(wanted)
                if (identity == wanted and prior is not None and prior.identity_verified
                        and prior.observed_at is not None and 0 <= time.time()-prior.observed_at < 3600):
                    # The portrait proves who this card is, and this run already
                    # read the member's build. Candidate parties share members;
                    # reopening the same detail page per party only costs time.
                    actual = prior
                else:
                    # A matching public avatar already proves the full costume.
                    # Unknown or ambiguous matches still enter the skill page.
                    actual = self.inspect(pos, rectangle=rect, expected_name=member.name,
                                          verify_skills=False)
                if not actual.identity_verified or normalized(actual.name) != wanted:
                    continue
                found = True
                reasons = self.member_readiness(member, actual)
                if reasons:
                    failures.append({"character": member.name, "reasons": reasons})
                else:
                    self.select_card(pos)
                break
            if not found:
                failures.append({"character": member.name, "reasons": ["未在搜索结果中确认该版本的角色"]})
                if hasattr(self, 'note_unowned'):
                    self.note_unowned([member.name])
                # The party cannot be fielded; skip auditing its other members.
                break
        self.ui.click(self.search_reset)
        if failures:
            return False, {"unready": failures}
        actual_party = self.inspect_current(full=False, expected_names=[m.name for m in party.members])
        order = [normalized(a.name) for a in actual_party]
        if set(order) != {normalized(m.name) for m in party.members} or not all(a.identity_verified for a in actual_party):
            return False, {"errors": ["最终编队与作业不一致"], "order": order}
        return True, {"order": order}

    def _reset_search_for_scan(self):
        screen = self.ui.capture()
        if (not screen.find('队伍编组', (300, 0, 650, 70))
                or not screen.find('重置', self.search_reset_area, exact=True)):
            raise EventUIError('角色列表恢复前未确认编队搜索栏')
        self.ui.click(self.defocus)
        self.ui.click(self.search_reset)
        self.ui.wait(lambda s: search_reset_confirmed(s, page='队伍编组',
                     page_area=(300, 0, 650, 70), field_area=self.search_field_area)
                     and s.find('重置', self.search_reset_area, exact=True)
                     and not s.find('确定', (800, 450, 940, 530), exact=True),
                     '角色列表恢复前清空搜索', timeout=5)

    def _select_by_scrolling(self, party: EventParty) -> tuple[bool, TaskReport]:
        """Scan actual owned cards; inspect the full name to disambiguate variants.

        No avatar downloads, OCR guesses, upgrades, or automatic resource use.
        The selected party is verified again before starting a battle.
        """
        self.ui.wait(lambda s: s.find("队伍编组", (300, 0, 650, 70)), "队伍编组")
        # Empty only visibly occupied slots, starting from the right.
        for _ in range(10):
            s = self.ui.capture()
            occupied = self.occupied_slots(s)
            if not occupied:
                break
            self.ui.click(occupied[-1], delay=.3)
        else:
            raise EventUIError("当前队伍未能清空")
        self.ui.expect_click("全部", self.all_filter_area, exact=True)
        # Hiding search moves the first stadium row from 247 back to 177.
        # Keep that row while excluding the enemy strip above the filters.
        roster_top = max(115, self.all_filter_area[1]+30)
        for _ in range(10):
            # Drag beside the cards. A drag starting on a portrait can open
            # character details instead of scrolling the roster.
            self.ui.swipe(self.roster_scroll[1], self.roster_scroll[0])
        # Formations that opt out of current skill audits (stadium) keep the
        # search path's avatar-first rule; others still read every skill page.
        scan_skills = getattr(self, 'require_current_skills', True)
        pending = {normalized(m.name): m for m in party.members}
        scanned = set()
        previous = None
        failures = []
        for page in range(90):
            s = self.ui.capture(ocr=False)
            rectangles = [r for r in card_rectangles(s.image) if r[1] >= roster_top]
            # Once the target avatars are indexed (JP assets or verified local
            # samples), scrolling needs no full-frame OCR at all.
            if any(name not in self.avatars.names for name in pending) or not rectangles:
                s = self.ui.capture()
            if page % 10 == 0:
                print(f"[剧情活动] 扫描角色第 {page+1} 页，待查：{', '.join(pending)}", flush=True)
            signature = cv.resize(s.image[roster_top:372, 40:905], (24, 12)).tobytes()
            identities = self.avatars.query([face_crop(s.image, r) for r in rectangles])
            candidates = []
            for rect, identity in zip(rectangles, identities):
                if identity in pending:
                    x, y, w, h = rect
                    candidates.append((x+w//2, y+h//2))
            # Grid labels omit outfit names. Long press each matching base name.
            for item in s.all(".+", (45, roster_top, 900, 350)):
                short = normalized(item.text)
                if not any(name.startswith(short) and len(short) >= 1 for name in pending):
                    continue
                x, y = item.center
                column = max(0, min(7, round((x-86)/106)))
                pos = (108+106*column, y+39)
                if pos[1] > 350:
                    continue
                cached = next((identity for rect, identity in zip(rectangles, identities)
                               if rect[0] <= pos[0] <= rect[0]+rect[2] and rect[1] <= pos[1] <= rect[1]+rect[3]), None)
                if cached and cached not in pending:
                    continue
                if not any(abs(pos[0]-p[0]) < 15 and abs(pos[1]-p[1]) < 15 for p in candidates):
                    candidates.append(pos)
            for pos in candidates:
                x, y = pos
                column = round((x-108)/106)
                key = (signature, column, int(y//20))
                if key in scanned:
                    continue
                scanned.add(key)
                actual = self.inspect(pos, full=False)
                name = normalized(actual.name)
                if name not in pending:
                    continue
                actual = self.inspect(pos, full=True, verify_skills=scan_skills)
                reasons = self.member_readiness(pending[name], actual)
                if reasons:
                    failures.append({"character": actual.name, "reasons": reasons})
                    del pending[name]
                    continue
                self.ui.click(pos)
                del pending[name]
            if not pending or signature == previous:
                break
            previous = signature
            self.ui.swipe(*self.roster_scroll)
        if pending or failures:
            return False, {"missing": list(pending), "unready": failures}
        actual_party = self.inspect_current(expected_names=[m.name for m in party.members], verify_skills=scan_skills)
        required = {normalized(m.name): m for m in party.members}
        errors = []
        for actual in actual_party:
            need = required.get(normalized(actual.name))
            errors.extend(self.member_readiness(need, actual) if need else [f"误选角色 {actual.name}"])
        if {normalized(a.name) for a in actual_party} != set(required):
            errors.append("编队角色不完整或重复")
        return not errors, {"errors": errors, "order": [a.name for a in actual_party]}
