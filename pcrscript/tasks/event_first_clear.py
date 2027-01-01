"""First clears through the list event's native, bounded auto-advance flow."""
import math
import re

import cv2 as cv
import numpy as np

from pcrscript.run_session import clock as time
from ..game_ui.screen import EventUIError, normalized
from ..game_ui.avatar_assets import ensure_avatar_index

# Boss guides from the hardest scope down. A party that clears an event boss
# also clears the N/H quests, so first clears reuse these instead of trying
# whatever team the account last saved.
STRATEGY_SCOPES = tuple((difficulty, mode) for difficulty in ('special_plus', 'special') for mode in (3, 2, 1))


def auto_advance_result(ui, s):
    """Read the native settlement, including after a process restart."""
    if not s.find('自动推进结束', (300, 100, 650, 185), exact=True):
        return None
    ui.save('first_clear_end', s)
    short = bool(s.find('体力不足')) and not s.find('战斗失败|挑战失败')
    if s.find('战斗失败|挑战失败') or not (short or s.find('由于是最终关卡|特别内容.*解锁|解锁.*特别内容')):
        raise EventUIError('自动推进提前停止：' + s.text())
    count = ui.number(s, (525, 180, 590, 220))
    spent = ui.number(s, (635, 290, 715, 335))
    if count is None or spent is None or count <= 0 or spent <= 0:
        raise EventUIError('自动推进结算关卡数或体力消耗未确认')
    return dict(cleared=count, spent=spent, final=bool(s.find('由于是最终关卡')), reason=s.text(),
                stamina_short=short)


def stop_advance_cancel(s):
    """Cancel of the native stop prompt: keeps the running advance going."""
    if not (s.find('自动推进停止', (300, 110, 660, 185), exact=True)
            and s.find('停止自动推进吗', (300, 215, 660, 260))):
        return None
    return s.find('取消', (265, 340, 475, 405), exact=True)


class StaminaShortage(EventUIError):
    """The auto-advance preview needs more stamina than the account holds."""


class EventFirstClear:
    def __init__(self, battles):
        self.b = battles
        self.r, self.ui = battles.r, battles.ui
        self.budget = self.r.options.get('max_first_clear_stamina', 200)
        if type(self.budget) is not int or self.budget <= 0:
            raise ValueError('max_first_clear_stamina必须为正整数')
        self.segment_timeout = self.r.options.get('first_clear_timeout', 900)
        if (type(self.segment_timeout) not in (int, float)
                or not math.isfinite(self.segment_timeout) or self.segment_timeout <= 0):
            raise ValueError('first_clear_timeout必须为有限正数')
        # A restart may enter through a native partial settlement. Charge that
        # receipt to this recovery run before authorizing any further stages.
        self.spent = self.r.report.get('recovered_first_clear', {}).get('spent', 0)
        self.target = None
        self.current = None
        self.area = None
        self.rejected = set()
        self.assets = None
        self.house_tried = False
        # Spend only stamina already held once the Guild House is empty.
        self.without_recovery = True

    def plan(self, s, allow_short=False):
        if not s.find('自动推进设定', (200, 0, 750, 80), exact=True):
            raise EventUIError('未确认列表式活动自动推进设定')
        endpoint = s.find(r'自动推进至活动关卡[HN]-\d+时.*最多消耗', (30, 100, 920, 145))
        if endpoint is None:
            raise EventUIError('自动推进终点未确认')
        target = re.search(r'[HN]-\d+', normalized(endpoint.text))[0]
        cost = self.ui.number(s, (410, 140, 480, 180))
        stamina = self.ui.number(s, (635, 140, 725, 180))
        if cost is None or stamina is None or cost <= 0:
            raise EventUIError('自动推进体力消耗或余额未确认')
        if self.spent + cost > self.budget:
            raise EventUIError('自动推进超出首通体力上限，未开战')
        if cost > stamina and not allow_short:
            raise StaminaShortage(f'自动推进体力不足（需要{cost}，现有{stamina}），未开战；未购买体力')
        if self.target is not None and self.target != target:
            raise EventUIError('自动推进终点发生变化，停止追加挑战')
        self.target = target
        return {'target': target, 'max_cost': cost, 'stamina_before': stamina}

    def strategy_candidates(self):
        """Yield boss-guide parties, searching a lower scope only when needed."""
        if self.area is None:
            return
        for difficulty, mode in STRATEGY_SCOPES:
            self.r.check_deadline()
            key = (self.area, difficulty, mode)
            if key not in self.b.source_pools:
                self.r.report_progress(f'活动首通 · 搜索{self.area} {difficulty} 模式{mode}作业')
                self.b.acquire_boss_pool(key, self.area, difficulty, mode)
            for party in self.b.source_pools[key]:
                yield difficulty, mode, party

    def select_strategy_party(self):
        """Field the hardest guide party the account can build; False when none."""
        from .portrait_selection import portrait_trial
        from .strategy_trial import declared_trial_issues
        formation = self.b.formation
        if self.assets is None:
            formation.avatars, self.assets = ensure_avatar_index(
                self.r.options.get('sources', {}).get('avatars'), check=self.r.check_deadline)
        for difficulty, mode, party in self.strategy_candidates():
            if party.name in self.rejected:
                continue
            self.r.report_progress('活动首通 · 编入攻略队伍 ' + party.name)
            selection = portrait_trial(formation, party)
            if selection is None:
                ready, selection = formation.select(party)
                declared = getattr(party, 'declared_build', {}) or {}
                if ready and party.build_basis == 'local_trial' and declared:
                    issues = {}
                    for member in party.members:
                        actual = formation.observed.get(normalized(member.name))
                        found = (declared_trial_issues(declared.get(normalized(member.name), {}), actual)
                                 if actual is not None else ['实时培养未读取'])
                        if found:
                            issues[member.name] = found
                    if issues:
                        ready, selection = False, dict(selection, unready=issues)
                if not ready:
                    self.rejected.add(party.name)
                    self.r.report.setdefault('first_clear_rejected', []).append(dict(
                        party=party.name, source=party.source, difficulty=difficulty, mode=mode,
                        unready=selection))
                    continue
            self.r.report['first_clear_basis'] = {
                'build_basis': selection.get('build_basis', party.build_basis),
                'party': party.name, 'source': party.source,
                'scope': {'area': self.area, 'difficulty': difficulty, 'mode': mode},
                'order': selection.get('order'),
                'avatar_cache_hit': self.assets.get('cache_hit', False),
                'assumptions': list(selection.get('assumptions') or party.assumptions or [])
                               + ['首领攻略队伍兼容普通/困难关卡', '全员立即发动连结爆发'],
            }
            return True
        return False

    def collect_house_stamina(self):
        """Collect produced Guild House stamina once; True when any arrived."""
        from ..game_ui.guild_house import collect_produced_stamina
        from .task_home import ToHomePage
        self.r.report_progress('活动首通 · 领取公会之家体力')
        page = self.r.home()
        try:
            receipt = collect_produced_stamina(self.ui, page)
        except EventUIError as error:
            self.r.report['pending'].append('公会之家免费体力：' + str(error))
            receipt = None
        ToHomePage(self.r.robot).run(timeout=60)
        self.r.enter()
        if receipt is not None:
            self.r.report.setdefault('house_stamina', []).append(receipt)
        return bool(receipt) and not receipt.get('empty')

    def advance(self, without_recovery=False):
        if not self.select_strategy_party():
            if self.area is None:
                raise EventUIError('当前活动名称未核实，未搜索攻略队伍，首通未开战')
            raise EventUIError('未找到可编成的本期首领攻略队伍，首通未开战')
        self.ui.expect_click('下一步', (740, 420, 940, 510), exact=True)
        s = self.ui.wait(lambda f: f.find('自动推进设定', (200, 0, 750, 80)), '自动推进设定')
        try:
            plan = self.plan(s, allow_short=without_recovery)
        except StaminaShortage:
            # Leave the preview without its refill or start-anyway buttons.
            self.ui.save('first_clear_stamina_shortage', s)
            self.ui.expect_click('取消', (160, 450, 365, 515), exact=True)
            self.ui.wait(lambda f: not f.find('自动推进设定', (200, 0, 750, 80)), '关闭自动推进设定')
            raise
        self.ui.save('first_clear_plan', s)
        setting = s.find('立即发动', (300, 265, 440, 320), exact=True)
        if setting is None:
            raise EventUIError('自动推进立即发动选项无法识别')
        self.ui.click(setting)
        s = self.ui.capture()
        # The radio circle must visibly be selected before committing stamina.
        hsv = cv.cvtColor(s.image[279:306, 274:301], cv.COLOR_BGR2HSV)
        if np.mean((hsv[:, :, 0] > 85) & (hsv[:, :, 0] < 125)
                   & (hsv[:, :, 1] > 80)) < .3:
            raise EventUIError('自动推进立即发动选项未确认')
        if self.plan(s, allow_short=without_recovery) != plan:
            raise EventUIError('自动推进确认前体力或终点发生变化')
        if plan['max_cost'] > plan['stamina_before']:
            # Spend only stamina already held; never the refill button.
            start = s.find('不回复直接开始', (380, 445, 585, 515), exact=True)
            plan['without_recovery'] = True
        else:
            start = s.find('战斗开始', (480, 440, 710, 520), exact=True)
        if not s.blue_button(start):
            raise EventUIError('自动推进开始按钮不可用')
        self.r.report.setdefault('first_clear_runs', []).append(plan)
        self.r.report_progress('活动首通 · 自动推进至 ' + plan['target'])
        self.ui.click(start)
        end = time.monotonic() + self.segment_timeout
        while time.monotonic() < end:
            self.r.check_deadline()
            s = self.ui.capture()
            result = auto_advance_result(self.ui, s)
            if result:
                if result['spent'] > plan['max_cost']:
                    raise EventUIError('自动推进结算消耗超出预览')
                plan['result'] = result
                plan['end_reason'] = result['reason']
                self.ui.expect_click('确认', (350, 340, 615, 410), exact=True)
                return plan
            if s.find('体力回复|体力恢复|购买体力|战斗失败|挑战失败'):
                raise EventUIError('自动推进受阻，未追加消费：' + s.text())
            # Native auto-advance owns battle/result buttons. Only known story
            # interruptions are handled here; no replay on an uncertain result.
            if self.b.combat.match('btn_menu_text', s) or s.find(r'\d:\d{2}', (750, 0, 850, 55)):
                time.sleep(1)
                continue
            if resume := stop_advance_cancel(s):
                self.ui.save('first_clear_stop_prompt', s)
                self.ui.click(resume)
                continue
            if self.r.entry_dialog(s):
                continue
            # Skill effects can hide the clock and menu glyph while OCR still
            # reads 菜单; opening it there interrupts the advance (2026-12-30).
            running = s.find('正在自动进行', (0, 40, 200, 110)) and not s.find('剧情梗概|跳过|全文显示')
            if not running and self.r.story_dialog(s):
                continue
            time.sleep(1)
        self.ui.save('first_clear_timeout')
        raise EventUIError('自动推进超时，保留当前状态，禁止重复开战')

    def open_formation(self, name):
        self.r.quests()
        for _ in range(12):
            s = self.ui.capture()
            row = s.find(re.escape(name), (580, 150, 850, 450), exact=True)
            if row:
                self.ui.click(row)
                break
            self.ui.swipe((840, 180), (840, 430))
        else:
            raise EventUIError('找不到待首通关卡 ' + name)
        s = self.ui.wait(lambda f: f.find(re.escape(name), (30, 20, 570, 85), exact=True), '首通关卡详情')
        if not s.find('自动推进下一个关卡', (640, 265, 940, 320)):
            raise EventUIError('首通关卡未显示已适配的自动推进选项')
        hsv = cv.cvtColor(s.image[316:351, 695:735], cv.COLOR_BGR2HSV)
        if np.mean((hsv[:, :, 0] > 85) & (hsv[:, :, 0] < 125)
                   & (hsv[:, :, 1] > 80)) < .15:
            self.ui.click((715, 334))
        self.ui.expect_click('挑战', (740, 420, 945, 510), exact=True)
        self.ui.wait(lambda f: f.find('队伍编组', (250, 0, 730, 70)), '首通编队')

    def run(self):
        previous = None
        for _ in range(15):
            self.r.check_deadline()
            catalog = self.b.quest_catalog()
            self.r.report['first_clear_catalog'] = catalog
            missing = [name for name, stars in catalog.items() if stars == 0]
            if not missing:
                if not any('H-' in name for name in catalog):
                    raise EventUIError('尚未观察到困难关卡，不能确认全部首通')
                if self.target and '活动关卡' + self.target not in catalog:
                    raise EventUIError('最终关卡未在通关复核列表中找到')
                recovered = self.r.report.get('recovered_first_clear')
                if recovered and recovered['final'] and len(catalog) < recovered['cleared']:
                    raise EventUIError('首通复核关卡数量少于结算回执')
                self.r.log(f'已核对 {len(catalog)} 个活动关卡全部通关')
                self.r.home()
                return
            signature = tuple(sorted(catalog.items()))
            if signature == previous:
                raise EventUIError('首通后关卡进度未变化，停止重复消费')
            previous = signature
            name = min(missing, key=lambda n: ('H-' in n, int(n.split('-')[-1])))
            self.current = name
            if self.area is None:
                # Resolve before the formation page: the help page navigates.
                self.area = self.b.strategy_area()
            self.r.report_progress('活动首通 · ' + name)
            self.open_formation(name)
            try:
                plan = self.advance(without_recovery=self.house_tried and self.without_recovery)
            except StaminaShortage:
                if self.house_tried:
                    raise
                self.house_tried = True
                collected = (self.r.options.get('collect_house_stamina', True)
                             and self.collect_house_stamina())
                if not collected and not self.without_recovery:
                    raise
                previous = None
                continue
            self.r.home()
            s = self.r.quests()
            balance = s.find(r'\d+/\d+', (650, 0, 785, 45))
            if balance is None:
                raise EventUIError('首通后体力余额无法核对')
            remaining = int(re.search(r'(\d+)/\d+', normalized(balance.text))[1])
            spent = plan['result']['spent']
            if not 0 < spent <= plan['max_cost'] or self.spent + spent > self.budget:
                raise EventUIError('首通结算消耗超出预览或首通体力上限')
            recovered = remaining - (plan['stamina_before'] - spent)
            if recovered < 0:
                raise EventUIError('首通体力余额低于结算预期，存在未解释的额外消耗')
            # Natural/level-up recovery changes the balance, not the amount
            # consumed. Keep its inferred delta separate from the budget.
            self.spent += spent
            plan.update(stamina_after=remaining, spent=spent,
                        stamina_recovered_inferred=recovered)
            if plan['result'].get('stamina_short'):
                self.r.report['pending'].append(
                    f'体力用尽，本次首通推进 {plan["result"]["cleared"]} 关、消耗 {spent} 体力；未购买体力，待恢复后接续')
                self.r.home()
                return
        raise EventUIError('首次过图达到步骤上限')
