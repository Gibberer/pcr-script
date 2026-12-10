"""Once-per-period full-star clear and reward collection, with live verification."""
from hashlib import sha256
import json
from pathlib import Path

from .base import EventNews, TimeLimitTask
from .options import validated_options
from .registry import register
from .stadium_strategy import StadiumFormation, source_options, parties_for_round
from .strategy_inputs import validate_urls
from ..constants import SERVER_TIMEZONE
from ..game_ui import battle_stadium as field
from ..game_ui.screen import EventUI, EventUIError, normalized
from ..run_session import atomic_json, checkpoint, RunCancelled, clock as time


def validate_options(options):
    value = validated_options(options, 'BattleStadium',
        integers=(('timeout', 7200, 14400), ('battle_timeout', 180, 600),
                  ('max_battles', 36, 100), ('max_attempts_per_round', 2, 5)),
        flags=(('claim_rewards', True), ('discover_sources', True),
               ('allow_local_trials', True), ('allow_divine_amulets', False)))
    value['source_urls'] = validate_urls(value.get('source_urls', []))
    if not isinstance(value.setdefault('sources', {}), dict):
        raise ValueError('BattleStadium.sources必须为对象')
    if type(value['sources'].get('refresh_media', False)) is not bool:
        raise ValueError('BattleStadium.sources.refresh_media必须为布尔值')
    from ..game_ui.special_equipment import validate_auto_priorities
    value['auto_equip_priorities'] = validate_auto_priorities(value.get('auto_equip_priorities', {}))
    key = value.setdefault('account_key', 'default')
    if not isinstance(key, str) or not key.strip():
        raise ValueError('BattleStadium.account_key必须是非空字符串')
    return value


def build_key(member):
    # Skill levels are read only when an avatar cannot prove the outfit or a
    # source declares one, so they cannot identify a repeated build.
    return {k: member.get(k) for k in ('name', 'level', 'rank', 'stars', 'unique', 'unique2',
                                         'unique_level', 'unique2_stars', 'equipment')}


# Label row under the Adventure menu's circular entries (960x540).
ENTRY_LABELS = (0, 380, 465, 460)
ABSENT_FRAMES = 3


class StadiumEntryAbsent(EventUIError):
    """The settled Adventure menu shows other circular entries but no stadium."""


@register('battle_stadium')
class BattleStadium(TimeLimitTask):
    config_section = 'BattleStadium'

    @staticmethod
    def valid(event_news: EventNews, args=None):
        event = event_news.battleStadium
        return (BattleStadium, [event]) if BattleStadium.event_valid(event) else None

    @classmethod
    def prepare(cls, config, event=None):
        validate_options(config.get(cls.config_section, {}))
        if event is None:
            from ..news import fetch_event_news
            event = fetch_event_news().battleStadium
        return (event,), {}, None if cls.event_valid(event) else {'status': 'unavailable'}

    def __init__(self, robot):
        super().__init__(robot)
        self.options = validate_options(self.task_options())
        self.ui = EventUI(self.driver, self.options.get('output', 'cache/daily/battle_stadium'))
        self.formation = StadiumFormation(self.ui)
        self.deadline = time.monotonic()+self.options['timeout']
        self.report = dict(status='running', battles=0, history=[], audits=[], pending=[])
        self.state = {}
        self.state_path = None
        self.event = None

    def save(self):
        if self.state_path:
            atomic_json(self.state_path, self.state)
        atomic_json(self.ui.output/'report.json', self.report)

    def check(self):
        checkpoint()
        if time.monotonic() >= self.deadline:
            raise EventUIError('斗技场达到运行时限，保留未完成进度')
        if self.event and time.time() >= self.event.endTimestamp:
            raise EventUIError('斗技场报酬领取期已结束')

    def capture(self):
        self.check()
        return self.ui.capture()

    def wait(self, predicate, description, timeout=30):
        until = time.monotonic()+timeout
        while time.monotonic() < until:
            s = self.capture()
            if predicate(s):
                return s
            time.sleep(.4)
        raise EventUIError(description+'未确认，保留现场')

    def click(self, s, text, roi):
        button = s.find(text, roi, exact=True)
        if not button:
            raise EventUIError('未确认斗技场按钮：'+text)
        self.ui.click(button)

    def close_receipt(self, s):
        if not field.receipt(s):
            return False
        claim = self.state.get('pending_claim')
        if not claim:
            raise EventUIError('存在未归属的领奖回执，未继续操作')
        claim['receipt'] = str(self.ui.save('claim_receipt', s))
        self.save()
        self.click(s, '确认|关闭', (300, 425, 660, 525))
        return True

    def enter(self):
        absent = 0
        for _ in range(60):
            s = self.capture()
            if field.home(s):
                return s
            if self.close_receipt(s):
                continue
            if s.find('角色详情', (300, 0, 650, 70), exact=True):
                self.click(s, '确认', (320, 450, 650, 515))
            elif (field.formation(s) and s.find('确定', (800, 450, 940, 530), exact=True)
                  and not s.find('取消', (570, 410, 795, 510), exact=True)):
                self.ui.click((190, 390))
            elif field.detail(s) or field.formation(s):
                self.click(s, '取消', (570, 410, 795, 510))
            elif field.rewards(s):
                self.click(s, '取消', (250, 425, 470, 510))
            elif s.find('冒险', (30, 0, 175, 65), exact=True):
                entry = s.find('斗技场', (100, 350, 450, 470), exact=True)
                if not entry:
                    # The circular entry's decorative lettering is often
                    # missed by full-frame OCR. Re-read the entry label row.
                    crop = self.ui.read_region(s, ENTRY_LABELS)
                    entry = crop.find('斗技场', exact=True)
                    # Cards fade in, so one frame is not proof. Count only
                    # frames where the menu and other circular labels drew.
                    if not entry and s.find('主线关卡') and crop.find('.+'):
                        absent += 1
                        if absent >= ABSENT_FRAMES:
                            raise StadiumEntryAbsent('冒险页未见斗技场入口')
                if entry:
                    self.ui.click(entry)
                else:
                    time.sleep(.5)
            elif s.find('冒险', (475, 475, 595, 540), exact=True):
                self.click(s, '冒险', (475, 475, 595, 540))
            else:
                time.sleep(.5)
        raise EventUIError('斗技场入口或覆盖页面无法确认')

    def progress(self, s):
        value = field.progress(self.ui, s)
        if value is None:
            raise EventUIError('斗技场回合或累计星数未知')
        self.report['progress'] = value
        return value

    def page(self, direction, previous):
        self.ui.click((930 if direction > 0 else 30, 230))
        old = [r.number for r in field.rounds(previous)]
        return self.wait(lambda s: field.home(s) and field.rounds(s)
                         and [r.number for r in field.rounds(s)] != old, '斗技场翻页')

    def find_round(self, number=None, *, exclude_rounds=()):
        s = self.enter()
        p = self.progress(s)
        if number is not None:
            # A known round pages from the current map position instead of
            # rewinding; the map usually stays on the page of the last fight.
            for _ in range(34):
                rows = field.rounds(s)
                if not rows:
                    raise EventUIError('斗技场回合卡片未确认')
                row = next((r for r in rows if r.number == number), None)
                if row is not None:
                    if row.stars is None:
                        raise EventUIError('目标回合星级未知')
                    return s, row
                direction = -1 if number < rows[0].number else 1
                if rows[0].number == 1 and direction < 0 or rows[-1].number >= p['rounds'] and direction > 0:
                    return s, None
                s = self.page(direction, s)
            raise EventUIError('斗技场回合扫描达到上限')
        for _ in range(34):
            rows = field.rounds(s)
            if not rows:
                raise EventUIError('斗技场回合卡片未确认')
            if rows[0].number == 1:
                break
            s = self.page(-1, s)
        else:
            raise EventUIError('斗技场首页回合无法找回')
        seen = set()
        partial = None
        for _ in range(34):
            rows = field.rounds(s)
            if not rows or any(r.number in seen for r in rows):
                raise EventUIError('斗技场回合列表不完整或重复')
            for row in rows:
                seen.add(row.number)
                if row.number <= p['unlocked'] and row.number not in exclude_rounds:
                    if row.stars is None:
                        raise EventUIError('回合星级未知，未开战')
                    if row.stars == 0:
                        return s, row
                    if row.stars < 3 and partial is None:
                        partial = row
            if rows[-1].number >= p['unlocked']:
                if partial is not None:
                    # Clear untouched unlocked rounds before revisiting a
                    # partial win; later return to the earliest missing star.
                    if partial.number in {r.number for r in rows}:
                        return s, partial
                    return self.find_round(partial.number)
                return s, None
            s = self.page(1, s)
        raise EventUIError('斗技场回合扫描达到上限')

    def collect(self):
        self.report_progress('斗技场 · 核对累计星级报酬')
        s = self.enter()
        p = self.progress(s)
        self.click(s, '报酬', (850, 385, 950, 465))
        s = self.wait(field.rewards, '星级报酬列表')
        rows = {}
        expected = set(range(3, p['maximum_stars']+1, 3))
        def at_top(frame):
            bounds = EventUI.scrollbar_bounds(frame, field.REWARD_TRACK)
            return bounds is not None and bounds[0] <= field.REWARD_TRACK[1]+3
        def all_observed(frame):
            return field.rewards(frame) and expected <= set(rows) | {r['target'] for r in field.reward_rows(frame)}
        # The list can retain its position after closing. Start at its top.
        # Received rows move to the end, so neither target 3 nor 54 is an edge.
        for _ in range(30):
            if at_top(s):
                break
            if not self.ui.scrollbar(s, field.REWARD_TRACK, -1, reached=at_top,
                                     content_roi=(40, 65, 900, 408)):
                break
            s = self.capture()
        else:
            raise EventUIError('报酬列表无法回到顶部')
        for _ in range(30):
            if not field.rewards(s):
                raise EventUIError('报酬列表页面未知')
            visible = field.reward_rows(s)
            if not visible:
                raise EventUIError('报酬行与领取状态未知')
            # Disabled rows may retain blue fill. The actual cumulative
            # stars must meet the reward threshold before any claim.
            for reward in visible:
                reward['claimable'] = reward['claimable'] and reward['target'] <= p['stars']
            rows.update({r['target']: r for r in visible})
            if expected <= set(rows):
                break
            if not self.ui.scrollbar(s, field.REWARD_TRACK, 1, content_distance=150, reached=all_observed,
                                     content_roi=(40, 65, 900, 408)):
                break
            s = self.capture()
        else:
            raise EventUIError('报酬列表扫描达到上限')
        self.report['rewards'] = sorted(rows.values(), key=lambda r: r['target'])
        pending = self.state.get('pending_claim')
        if pending:
            if not all(rows.get(n, {}).get('received') for n in pending['targets']):
                raise EventUIError('上次领奖尚未核对，未重复收取')
            self.report['history'].append(dict(pending, outcome='claim_verified'))
            self.state.pop('pending_claim')
            self.save()
        targets = [r['target'] for r in rows.values() if r['claimable']]
        if targets and self.options['claim_rewards']:
            button = s.find('全部收取', (475, 435, 710, 510), exact=True)
            if not s.blue_button(button):
                raise EventUIError('全部收取按钮状态未知')
            self.state['pending_claim'] = dict(targets=targets, before=str(self.ui.save('claim_before', s)))
            self.save()
            self.ui.click(button)
            receipt = self.wait(field.receipt, '斗技场领奖回执')
            self.close_receipt(receipt)
            self.wait(field.rewards, '领奖后的任务列表')
            return self.collect()
        complete = (set(rows) == set(range(3, p['maximum_stars']+1, 3))
                    and all(r['received'] for r in rows.values())
                    and not s.blue_button(s.find('全部收取', (475, 435, 710, 510), exact=True)))
        self.click(s, '取消', (250, 425, 470, 510))
        self.wait(field.home, '斗技场地图')
        return complete

    def open_detail(self, row):
        s, current = self.find_round(row.number)
        if current is None or current.number > self.progress(s)['unlocked']:
            raise EventUIError('目标回合尚未解锁')
        if current.stars != row.stars or current.stars == 3:
            raise EventUIError('目标回合星级已变化，未提交旧方案')
        self.ui.click(current.position)
        return self.wait(lambda s: field.detail(s) and field.round_number(s, self.ui) == row.number, '目标回合详情')

    def portrait_eligible(self, row, party):
        """Stadium losses cost nothing, so an undeclared build is judged by
        live stars. Declared requirements, members this run could not find,
        and rosters that already lost this round take the full audit."""
        from .portrait_selection import declares_build
        names = frozenset(normalized(m.name) for m in party.members)
        if declares_build(party) or names & set(getattr(self.formation, 'unowned', ())):
            return False
        return not any(isinstance(old, dict) and old.get('round') == row.number
                       and frozenset(normalized(m['name']) for m in old.get('build', [])
                                     if isinstance(m, dict) and isinstance(m.get('name'), str)) == names
                       for old in self.state.get('failed', []))

    def lost_before(self, number, party):
        names = frozenset(normalized(m.name) for m in getattr(party, 'members', ()))
        return bool(names) and any(isinstance(old, dict) and old.get('round') == number
                   and frozenset(normalized(m['name']) for m in old.get('build', [])
                                 if isinstance(m, dict) and isinstance(m.get('name'), str)) == names
                   for old in self.state.get('failed', []))

    def raise_level_caps(self, row, party):
        """After a loss, cultivate the members before the retry: stars to
        five and a missing unique 1 (on demand), then lift each level cap with
        one generic ring and auto-enhance (level may be maxed). Done once per
        character per event; the changed build makes the retry differ from
        the recorded loss."""
        cultivated = self.state.setdefault('cultivated', [])
        fresh = [m for m in party.members if normalized(m.name) not in cultivated]
        if fresh:
            from .party_preparation import cultivate_on_demand
            from .task_home import ToHomePage
            self.report_progress(f'斗技场 · 回合{row.number}落败后按需升星与补专武')
            ToHomePage(self.robot).run(timeout=60)
            cultivate_on_demand(self.ui, fresh, report=self.report, save=self.save,
                                home=lambda: ToHomePage(self.robot).run(timeout=60),
                                allow_amulets=self.options['allow_divine_amulets'])
            cultivated.extend(normalized(m.name) for m in fresh)
            self.save()
        done = self.state.setdefault('level_broken', [])
        pending = [m.name for m in party.members if normalized(m.name) not in done]
        if not pending:
            return
        from ..game_ui.character_equipment import open_character_memory
        from ..game_ui.level_break import break_level_limit
        from .task_home import ToHomePage
        self.report_progress(f'斗技场 · 回合{row.number}落败后突破成员等级上限')
        results = []
        # Recorded as it goes: an interruption keeps what was already spent.
        self.report.setdefault('level_breaks', []).append(dict(round=row.number, members=results))
        ToHomePage(self.robot).run(timeout=60)
        for name in pending:
            self.check()
            if open_character_memory(self.ui, name) is None:
                results.append(dict(name=name, status='not_found'))
            else:
                result = break_level_limit(self.ui, name, check=self.check)
                results.append(result)
                if result['status'] == 'unavailable':
                    pass  # No break row yet (e.g. below five stars): check again later.
                elif result['status'] == 'no_ring':
                    self.report['pending'].append('阿斯特莱亚戒指不足，未能突破等级上限：'+name)
                else:
                    done.append(normalized(name))
            self.save()
            ToHomePage(self.robot).run(timeout=60)
        self.save()

    def select_party(self, row, party):
        ready, audit = self.formation.select(party)
        if ready or any('未在搜索结果中确认该版本的角色' in reason
                        for item in audit.get('unready', []) for reason in item.get('reasons', [])):
            return ready, audit
        unknown = [m.name for m in party.members
                   if (actual := self.formation.observed.get(normalized(m.name)))
                   and actual.identity_verified and actual.unique is None and actual.unique2 is None]
        from .party_preparation import numeric_equipment_unknown, read_numeric_equipment
        numeric = [name for name in numeric_equipment_unknown(party, self.formation.observed)
                   if (actual := self.formation.observed.get(normalized(name))) and actual.identity_verified]
        if not unknown and not numeric:
            return ready, audit
        from ..game_ui.character_equipment import inspect_unreleased_equipment
        from .task_home import ToHomePage
        self.click(self.capture(), '取消', (570, 410, 795, 510))
        ToHomePage(self.robot).run(timeout=60)
        self.report_progress(f'斗技场 · 回合{row.number}人物页核对专武')
        for name in unknown:
            self.check()
            proof = inspect_unreleased_equipment(self.ui, name)
            if proof:
                self.formation.unreleased[normalized(name)] = (time.time(), proof)
            ToHomePage(self.robot).run(timeout=60)
        for name in numeric:
            self.check()
            read_numeric_equipment(self.formation, name)
            ToHomePage(self.robot).run(timeout=60)
        s = self.open_detail(row)
        if field.challenge_goals(s) != self.report.get('goals', {}).get(str(row.number)):
            raise EventUIError('专武核对后挑战目标不一致，未开战')
        self.click(s, '挑战', (740, 410, 925, 505))
        self.wait(field.formation, '专武核对后重新编队')
        # Leaving an unstarted formation can restore its old saved roster.
        # Fresh full selection and inspection remain mandatory after the trip.
        self.report_progress(f'斗技场 · 专武核对后重新核验回合{row.number}队伍')
        return self.formation.select(party)

    def acquire(self, number, *, exclude_sources=()):
        from .strategy_video import acquire_strategies
        excluded = set(exclude_sources)
        options = source_options(self.options, self.event, number)
        budget = options.get('max_videos', 4)
        if type(budget) is not int or not 1 <= budget <= 30:
            raise ValueError('max_videos必须为1到30的整数')
        options['max_videos'] = budget-len(excluded)
        if options['max_videos'] <= 0:
            return []
        failed_members = {frozenset(normalized(m['name']) for m in old.get('build', [])
                          if isinstance(m, dict) and isinstance(m.get('name'), str))
                          for old in self.state.get('failed', [])
                          if isinstance(old, dict) and old.get('round') == number}
        def member_names(party):
            return frozenset(normalized(m.name) for m in getattr(party, 'members', ()))
        def tried(party):
            names = member_names(party)
            return bool(names) and names in failed_members
        def needs_reinspection(party):
            if not tried(party):
                return True
            priorities = self.options['auto_equip_priorities']
            if not priorities:
                return False
            previous = [old.get('special', {}).get('priorities')
                        for old in self.state.get('failed', []) if isinstance(old, dict)
                        and old.get('round') == number
                        and frozenset(normalized(m['name']) for m in old.get('build', [])
                                      if isinstance(m, dict) and isinstance(m.get('name'), str)) == member_names(party)]
            # A new requested allocation warrants inspection, not a battle.
            # The existing live same_loadout gate still rejects an unchanged
            # or previously unsuccessful actual allocation before starting.
            return bool(previous) and all(isinstance(p, dict) and p != priorities for p in previous)
        def candidates(report):
            values = [p for p in parties_for_round(report, number,
                      allow_local_trials=self.options['allow_local_trials']) if p.source not in excluded]
            return sorted(values, key=lambda p: (tried(p), not needs_reinspection(p)))
        fallback = []
        for report in self.report.get('sources', {}).values():
            values = candidates(report)
            if any(needs_reinspection(p) for p in values):
                return values
            fallback.extend(values)
        self.report_progress(f'斗技场 · 获取本期回合{number}攻略')
        result = acquire_strategies(options, exclude_sources=excluded,
                    check=self.check, accept=lambda r: any(needs_reinspection(p) for p in candidates(r)))
        self.report.setdefault('sources', {})[f'{number}:{len(excluded)}'] = result
        values = candidates(result)
        # History changes priority only. A previously unsuccessful roster can
        # still be retried after the existing live build/loadout checks.
        return values or fallback

    def battle(self, row, party):
        if time.time() >= self.event.extras['battle_end']:
            raise EventUIError('斗技场挑战期已结束，只可领取已达成奖励')
        if self.state.get('pending_battle'):
            raise EventUIError('上次战斗尚未核对，未重新开战')
        if self.lost_before(row.number, party):
            self.raise_level_caps(row, party)
        s = self.open_detail(row)
        goals = field.challenge_goals(s)
        if goals is None:
            raise EventUIError('本回合挑战目标布局未知')
        self.report.setdefault('goals', {})[str(row.number)] = goals
        self.click(s, '挑战', (740, 410, 925, 505))
        self.wait(field.formation, '斗技场队伍编组')
        if not getattr(self, '_avatars_loaded', False):
            # Load once per run. Faces proven by both ordinary skills during an
            # earlier round stay in memory, so the same card is not sent back
            # to the skill page every round; unknown faces still are.
            from ..game_ui.avatar_assets import ensure_avatar_index
            self.formation.avatars, _ = ensure_avatar_index(self.options['sources'].get('avatars'), check=self.check)
            self._avatars_loaded = True
        audit = None
        if self.portrait_eligible(row, party):
            from .portrait_selection import portrait_trial
            self.report_progress(f'斗技场 · 按头像选入回合{row.number}队伍')
            audit = portrait_trial(self.formation, party)
            ready = audit is not None
        if audit is None:
            self.report_progress(f'斗技场 · 核验回合{row.number}出战成员及装备')
            ready, audit = self.select_party(row, party)
        portrait = audit.get('build_basis') == 'portrait_trial'
        self.report['audits'].append(dict(round=row.number, source=party.source, ready=ready, details=audit))
        self.save()
        if not ready:
            self.enter()
            return False
        from ..game_ui.special_equipment import inspect_special_equipment, auto_equip_special
        special = inspect_special_equipment(self.ui, audit['order'])
        audit['special_equipment'] = special
        if special.get('unknown'):
            raise EventUIError('特别装备状态未知，未开战')
        # Special equipment is always assigned by the game's automatic
        # loadout before a battle; it is not a user option.
        audit['special_equipment_before'] = special
        self.report_progress(f'斗技场 · 回合{row.number}分配现有特别装备')
        special = auto_equip_special(self.ui, audit['order'], priorities=self.options['auto_equip_priorities'])
        audit['special_equipment'] = special
        self.save()
        if special.get('unknown'):
            raise EventUIError('特别装备分配后的状态未知，未开战')
        # A portrait trial read no build: record names only. A later attempt
        # with the same members takes the full audit (portrait_eligible).
        members = [dict(name=n) for n in audit['order']] if portrait else audit.get('observed', {}).values()
        build = sorted((build_key(a) for a in members), key=lambda a: str(a['name']))
        context = dict(round=row.number, build=build, special=special)
        signature = sha256(json.dumps([row.number, build], sort_keys=True).encode()).hexdigest()
        from ..game_ui.special_equipment import same_loadout
        if any(isinstance(old, dict) and old.get('round') == row.number
               and isinstance(old.get('build'), list) and all(isinstance(m, dict) for m in old['build'])
               and sorted(map(build_key, old['build']), key=lambda a: str(a['name'])) == build
               and same_loadout(old.get('special', {}), special)
               for old in self.state.get('failed', [])):
            self.enter()
            return False
        s = self.capture()
        if portrait:
            # The same slot portraits as the selection, without detail pages.
            current = self.formation.portrait_order(audit['order'])
            consistent = current == audit['order']
        else:
            current = self.formation.inspect_current(full=False, expected_names=audit['order'], verify_skills=False)
            consistent = ([normalized(a.name) for a in current] == audit['order']
                          and all(a.identity_verified for a in current))
        if not field.formation(s) or not consistent:
            raise EventUIError('开战前成员或页面不一致')
        button = s.find('战斗开始', (770, 410, 930, 500), exact=True)
        if not s.blue_button(button):
            raise EventUIError('斗技场战斗开始按钮不可用')
        self.check()
        if time.time() >= self.event.extras['battle_end']:
            raise EventUIError('斗技场挑战期已结束')
        record = dict(round=row.number, stars_before=row.stars, signature=signature, context=context, source=party.source,
                      before=str(self.ui.save('battle_before_'+str(self.report['battles']), s)))
        self.state['pending_battle'] = record
        self.report['battles'] += 1
        self.save()
        self.report_progress(f'斗技场 · 回合{row.number}自动战斗',
                             self.report['battles'], self.options['max_battles'])
        self.ui.click(button)
        self.finish_battle()
        return True

    def finish_battle(self, recovering=False):
        record = self.state['pending_battle']
        until = time.monotonic()+self.options['battle_timeout']
        while time.monotonic() < until:
            s = self.capture()
            if field.home(s):
                break
            # A rerun may start outside the stadium, or on the unstarted round
            # pages if the start tap never landed. Combat and result pages show
            # neither; find_round() navigates back to the map.
            if recovering and (s.find('冒险', (475, 475, 595, 540), exact=True)
                               or field.detail(s) or field.formation(s)):
                break
            if s.find('战斗胜利|战斗失败|WIN|LOSE', (0, 0, 960, 450)):
                results = record.setdefault('result_images', [])
                result = str(self.ui.save(f'battle_result_{record["round"]}_{self.report["battles"]}_{len(results)}', s))
                results.append(result)
                record.setdefault('result', result)
                self.save()
                button = s.find('前往斗技场|返回斗技场|下一步', (650, 425, 945, 535), exact=True)
                if button:
                    self.ui.click(button)
                    continue
            time.sleep(.5)
        else:
            raise EventUIError('战斗结算未知，保留待核对战斗')
        _, row = self.find_round(record['round'])
        if row is None or row.stars is None:
            raise EventUIError('战后星级未确认，未重放战斗')
        if row.stars <= record['stars_before'] and not record.get('result'):
            if not recovering:
                raise EventUIError('战后星级变化未确认，未重放战斗')
            # Stadium fights consume no resource. An interrupted fight with
            # no result and unchanged stars proves nothing about this team,
            # so it is released without a failure record.
            self.report['history'].append(dict(record, stars_after=row.stars, outcome='unverified_no_progress'))
            self.state.pop('pending_battle')
            self.save()
            return
        record['stars_after'] = row.stars
        if row.stars < 3:
            self.state.setdefault('failed', []).append(record.get('context', record['signature']))
        self.report['history'].append(dict(record, outcome='stars_verified'))
        self.state.pop('pending_battle')
        self.save()

    def run(self, event=None):
        try:
            if not self.event_valid(event):
                self.report['status'] = 'unavailable'
                return self.report
            if type(event.extras.get('schedule_id')) is not int or type(event.extras.get('battle_end')) not in (int, float):
                raise EventUIError('斗技场活动身份或挑战期未知')
            self.event = event
            identity = sha256((self.options['account_key']+':'+str(event.extras['schedule_id'])).encode()).hexdigest()[:24]
            self.state_path = Path(self.options.get('state_dir', 'cache/game/battle_stadium'))/(identity+'.json')
            if self.state_path.exists():
                self.state = json.loads(self.state_path.read_text(encoding='utf-8'))
                if not isinstance(self.state, dict):
                    raise EventUIError('斗技场恢复记录无效')
            self.report['event_id'] = event.extras['schedule_id']
            self.report_progress('斗技场 · 核对活动与已有星级')
            if self.state.get('pending_battle'):
                self.finish_battle(recovering=True)
            s = self.enter()
            # The event identity is never inferred from a cached completion.
            from datetime import datetime
            start = datetime.fromtimestamp(event.startTimestamp, SERVER_TIMEZONE)
            end = datetime.fromtimestamp(event.extras['battle_end'], SERVER_TIMEZONE)
            banner = normalized(s.text((30, 50, 425, 90)))
            if start.strftime('%m/%d%H:%M') not in banner or end.strftime('%m/%d%H:%M') not in banner:
                raise EventUIError('游戏举办时间与本期数据库不一致')
            self.progress(s)
            blocked_rounds = set()
            collected_stars = None
            while self.report['battles'] < self.options['max_battles']:
                p = self.progress(self.enter())
                # Rewards never gate a battle. Claim once on entry and again at
                # full stars or when no round remains, instead of rescanning
                # the whole list after every win; a timeout leaves new claims
                # for the next run's entry pass.
                if collected_stars is None or (p['stars'] != collected_stars
                                               and p['stars'] == p['maximum_stars']):
                    collected = self.collect()
                    collected_stars = self.report['progress']['stars']
                    p = self.report['progress']
                if p['stars'] == p['maximum_stars']:
                    if not collected:
                        raise EventUIError('星级已满，累计报酬尚未全部领取')
                    self.report['status'] = 'complete' if self.report['battles'] or self.report['history'] else 'already_complete'
                    return self.report
                if time.time() >= event.extras['battle_end']:
                    raise EventUIError('挑战期已结束，星级奖励尚未全部达成')
                _, row = self.find_round(exclude_rounds=blocked_rounds)
                if row is None:
                    if p['stars'] != collected_stars:
                        self.collect()
                    if blocked_rounds:
                        raise EventUIError('已解锁回合没有可核验的新方案，保留未满星回合：'
                                           + ','.join(map(str,sorted(blocked_rounds))))
                    raise EventUIError('已解锁回合均满星，后续回合待解锁')
                attempts = 0
                checked_sources = set()
                while attempts < self.options['max_attempts_per_round']:
                    candidates = self.acquire(row.number, exclude_sources=frozenset(checked_sources))
                    if not candidates:
                        break
                    for party in candidates:
                        self.check()
                        checked_sources.add(party.source)
                        if attempts >= self.options['max_attempts_per_round'] or self.report['battles'] >= self.options['max_battles']:
                            break
                        if self.battle(row, party):
                            attempts += 1
                            _, row = self.find_round(row.number)
                            if row.stars == 3:
                                break
                    # Include failed metadata/comment inspections: retrying
                    # those can otherwise hide later candidates behind them.
                    # All inspected sources share the same round's budget.
                    for key, report in self.report.get('sources', {}).items():
                        if key.split(':')[0] == str(row.number):
                            checked_sources.update(report.get('inspected_sources', []))
                            checked_sources.update(report.get('parsed_source_attempts', []))
                            checked_sources.update(p['source'] for p in report.get('parsed_sources', [])
                                                   if isinstance(p.get('source'), str))
                    if row.stars == 3 or self.report['battles'] >= self.options['max_battles']:
                        break
                if row.stars < 3:
                    blocked_rounds.add(row.number)
                    self.report['pending'].append(f'回合{row.number}尚未满星：没有已核验的可用新方案或达到尝试上限')
                    self.save()
            collected = self.collect()
            p = self.progress(self.enter())
            if p['stars'] == p['maximum_stars'] and collected:
                self.report['status'] = 'complete'
                return self.report
            raise EventUIError('斗技场达到本次战斗上限，保留进度')
        except RunCancelled:
            self.report['status'] = 'cancelled'
            raise
        except StadiumEntryAbsent as error:
            self.ui.save('entry_absent')
            if self.event and time.time() >= self.event.extras['battle_end']:
                # Observed 2026-11-14: the entry leaves Adventure once the
                # challenge period ends, so there is nothing left to drive.
                self.report['status'] = 'unavailable'
                self.report.setdefault('warnings', []).append(
                    '挑战期已结束，冒险页已无斗技场入口；未领取的报酬无法从此核对')
            else:
                self.report['status'] = 'partial'
                self.report['pending'].append(str(error))
            return self.report
        except EventUIError as error:
            self.report['status'] = 'partial'
            self.report['pending'].append(str(error))
            self.ui.save('blocked')
            return self.report
        finally:
            self.save()
