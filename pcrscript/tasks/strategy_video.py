"""Formal video-to-strategy acquisition. No Agent files, prompts or labels required."""
from __future__ import annotations

from collections import defaultdict
from copy import deepcopy
from dataclasses import asdict
from hashlib import sha256
import json
from pathlib import Path
import re
import time

import cv2 as cv
import numpy as np
import requests

from ..extras.bilibili_api import BilibiliApi
from ..extras.guide_media import fetch_video
from ..game_ui.avatar_assets import ensure_avatar_index, read_json
from ..game_ui.screen import normalized
from ..run_session import atomic_json, offline_work
from ..game_ui.guide_vision import GuideText, combat_team, formation_team, wide_special_equipment_team, combat_set, combat_auto, combat_auto_labels, combat_boss_labels, battle_rectangles, match_portrait, read_text, requirement_cells, labeled_fields, formation_fields, stadium_formation_viewport, viewport_error, viewport_frame
from .strategy_document import Evidence, Fact, empty_member, finalize, export_document
from .strategy_sources import BORROW_PART, MANUAL_PART, UNVERIFIED_SETTING, discover_sources, get_source_rules, timed_switch_requirement, unparsed_switch_requirement
from .strategy_inputs import advisory_requirement, declared_region, preferred_sources, source_statements, video_metadata

PARSER_VERSION = 158
FRAME_OCR_VERSION = 1
COMBAT_AUDIT_SECONDS = 20
RECOLLECTION_UNSUPPORTED = re.compile(
    r'特别装备|特別裝備|特装|粉装|属性等级|属性技能|公主骑士|职能精通|職能精通|全职业|大师点|大師點|'
    r'(?<![A-Za-z0-9_.])MP\d+(?![A-Za-z0-9_])|突破|TP\s*\+\s*2|'
    r'(?:Rank|R)\s*\d+\s*[-－]\s*[0-6]|满装|穿\s*\d+\s*件', re.I)
ELEMENTS = {'火': 'fire', '水': 'water', '风': 'wind', '光': 'light', '暗': 'dark',
            '红焰': 'fire', '苍波': 'water', '翠岚': 'wind', '珀天': 'light', '紫冥': 'dark'}


def recollection_client_region(texts):
    """Fixed game controls, rather than creator captions, identify the client."""
    labels = [(t.text, t.rectangle[0]+t.rectangle[2]/2, t.rectangle[1]+t.rectangle[3]/2)
              for t in texts if t.score >= .95]
    for region, title, start, difficulty, first in (
            ('cn', '队伍编组', '战斗开始', '难度变更', '初次通关'),
            ('tw', '隊伍編組', '戰鬥開始', '難度變更', '初次通關')):
        formation = (any(text == title and 300 <= x <= 950 and y < 100 for text, x, y in labels)
                     and any(text == start and x > 850 and y > 530 for text, x, y in labels))
        detail = (any(text == difficulty and x > 900 and 60 < y < 180 for text, x, y in labels)
                  and any(text == first and 100 < x < 600 and 380 < y < 640 for text, x, y in labels))
        equipment = (region == 'cn'
                     and any(text == '特别装备设定' and 300 < x < 950 and y < 100 for text, x, y in labels)
                     and any(text == '装备确定' and x > 700 and y > 530 for text, x, y in labels)
                     and any(text == '可变更队伍角色的特别装备。' and y < 150 for text, x, y in labels))
        if formation or detail or equipment:
            return region
    return 'unknown'


def live_target_scope(texts, target, proof):
    """Match a combat HUD to a fresh account-trial target, with both proofs."""
    if isinstance(target, list):
        matches = [live_target_scope(texts, row, proof) for row in target if isinstance(row, dict)]
        matches = [match for match in matches if match[1]]
        return matches[0] if len(matches) == 1 else ({}, False, None)
    if not isinstance(target, dict) or not target.get('image'):
        return {}, False, None
    scope = target.get('scope', {})
    floor_scope = bool(scope.get('area') and type(scope.get('floor')) is int)
    boss_scope = (scope.get('kind') == 'boss' and scope.get('boss') == target.get('boss')
                  and scope.get('difficulty') in ('普通', '困难', '高难', '极难'))
    if (not (floor_scope or boss_scope)
            or not isinstance(target.get('boss'), str)
            or type(target.get('level')) is not int or type(target.get('maximum_hp')) is not int):
        return {}, False, None
    header = [t for t in texts if t.score >= .95 and t.center[1] < 115]
    labels = [t.text.replace(' ', '') for t in header]
    names = combat_boss_labels(texts)
    maxima = {int(m[2]) for t in labels if (m := re.fullmatch(r'(\d{7,11})/(\d{7,11})', t))
              and 0 <= int(m[1]) <= int(m[2])}
    timers = [t for t in labels if re.fullmatch(r'\d{1,2}:[0-5]\d', t)]
    if names != {(target['boss'], target['level'])} or maxima != {target['maximum_hp']} or len(timers) != 1:
        return {}, False, None
    return dict(scope), True, dict(proof, method='combat_matches_live_target',
        target=dict(target), text=f"{target['boss']} Lv{target['level']}; maximum HP {target['maximum_hp']}")


def live_target_key(target):
    """A fresh evidence path does not change the identity; missing proof does."""
    if isinstance(target, list):
        return [live_target_key(row) for row in target]
    if isinstance(target, dict):
        return dict(target, image=isinstance(target.get('image'), str) and bool(target['image']))
    return target


class RecollectionScopeContext:
    """Link a visible detail to its fight, requiring matching boss HP and time."""
    def __init__(self):
        self.reset()

    def reset(self):
        self.scope, self.maximum, self.proof = {}, None, None
        self.detail_at, self.timer = float('-inf'), None

    def resolve(self, scope, verified, texts, seconds, combat_scene, proof):
        labels = [t.text.replace(' ', '') for t in texts if t.score >= .94]
        maxima = {int(m[2]) for text in labels
                  if (m := re.fullmatch(r'(\d{7,11})/(\d{7,11})', text))
                  and 0 <= int(m[1]) <= int(m[2])}
        maximum = next(iter(maxima)) if len(maxima) == 1 else None
        timers = {int(m[1])*60+int(m[2]) for text in labels
                  if (m := re.fullmatch(r'(\d{1,2}):(\d{2})', text)) and int(m[2]) < 60}
        timer = next(iter(timers)) if len(timers) == 1 else None
        if scope:
            self.reset()
            if verified and not combat_scene and maximum and '难度变更' in labels:
                self.scope, self.maximum, self.proof = dict(scope), maximum, dict(proof)
                self.detail_at = seconds
            return scope, verified, None
        if any(re.search(r'WIN|战斗胜利|战斗失败|战斗结果|伤害报告', label, re.I) for label in labels):
            self.reset()
            return {}, False, None
        if combat_scene:
            if not maximum or timer is None:
                return {}, False, None
            if (not self.scope or maximum != self.maximum
                    or self.timer is None and seconds-self.detail_at > 15
                    or self.timer is not None and timer > self.timer):
                self.reset()
                return {}, False, None
            self.timer = timer
            evidence = dict(self.proof, method='detail_to_combat',
                            text=f'{self.scope}: boss HP {maximum}; continuous countdown')
            return dict(self.scope), True, evidence
        formation = ('队伍编组' in labels
                     and ('战斗开始' in labels or {'当前的成员', '取消'} <= set(labels)))
        if (formation and self.scope
                and self.timer is None and seconds-self.detail_at <= 15):
            return dict(self.scope), True, dict(self.proof, method='detail_to_formation')
        special_equipment = {'特别装备设定', '可变更队伍角色的特别装备。',
                             '取消', '装备确定'} <= set(labels)
        preparation = (('角色详情' in labels and '确认' in labels)
                       or ('★变更确认' in labels and '取消' in labels and '变更' in labels)
                       or special_equipment
                       or any(t.score >= .9 and t.text.startswith('加载中')
                              and t.rectangle[0] > 850 and t.rectangle[1] > 550 for t in texts))
        if preparation and self.scope and self.timer is None and seconds-self.detail_at <= 15:
            return {}, False, None
        if '正在进行数据连接' not in labels:
            self.reset()
        return {}, False, None


def texts_in_view(texts, raw_width: int, crop_left: int, crop_width: int,
                  *, raw_height=None, crop_top=0, crop_height=None):
    """Project OCR on the saved 1280x720 frame into the 960x540 combat view."""
    left = crop_left * 1280 / raw_width
    xscale = 960 * raw_width / (1280 * crop_width)
    top = crop_top * 720 / raw_height if raw_height else 0
    yscale = 540 * raw_height / (720 * crop_height) if raw_height and crop_height else .75
    result = []
    for item in texts:
        x, y, width, height = item.rectangle
        rectangle = (round((x-left)*xscale), round((y-top)*yscale),
                     round(width*xscale), round(height*yscale))
        if 0 <= rectangle[0]+rectangle[2]/2 <= 960:
            result.append(type(item)(item.text, item.score, rectangle))
    return result


def sample_seconds(duration: float, maximum: int, *, wide: bool = False, periodic: bool = False) -> list[float]:
    """Sample openings densely, or cover periodic round compilations evenly."""
    early = [s for s in ([.5, 1.5, 2.0, 3.5] if wide else [.5, 1.5]) if s < duration]
    regular_count = max(0, maximum-len(early))
    if periodic:
        # Round compilations repeat short detail/formation/battle segments
        # throughout the video. An opening-heavy schedule misses later rounds.
        if duration <= 3:
            return early[:maximum]
        if duration <= 90:
            regular_count = min(regular_count, int(np.ceil(duration-3)))
        return sorted(set(early[:maximum]+list(np.linspace(3, duration, regular_count, endpoint=False))))
    if duration > 90 and regular_count >= 20:
        front = min(60, duration*.4)
        opening = regular_count//2
        regular = list(np.linspace(3, front, opening, endpoint=False))
        regular += list(np.linspace(front, duration, regular_count-opening, endpoint=False))
        return sorted(set(early+regular))
    step = max(1, (duration-3)/max(1, regular_count))
    regular = list(np.arange(3, duration, step))[:regular_count]
    return sorted(set(early+regular))


def probe_stadium_transition(samples, seconds, duration):
    """Spend existing slots on the short sequence after a verified round."""
    position = samples.index(seconds)+1
    offsets = (.5, 1, 1.5, 2, 3, 4, 5, 6, 7)
    count = min(len(offsets), len(samples)-position)
    limit = samples[position+count] if position+count < len(samples) else duration
    probes = [seconds+delta for delta in offsets[:count]]
    if count and probes[-1] < limit:
        samples[position:position+count] = probes


def probe_stadium_combat(samples, seconds):
    """Use two remaining slots after a dim start, without raising the cap."""
    position = samples.index(seconds)+1
    if (position+1 < len(samples) and samples[position] > seconds+.6
            and samples[position+1] > seconds+.75):
        samples[position:position+2] = [seconds+.25, seconds+.75]


def frame_texts(frame: np.ndarray, image_path: Path, ocr) -> list[GuideText]:
    """Reuse OCR only for an identical decoded frame and OCR rule version."""
    digest = sha256(frame.tobytes()).hexdigest()
    text_path = image_path.with_suffix('.json')
    cached = read_json(text_path)
    if (image_path.is_file() and cached.get('frame_sha256') == digest
            and cached.get('ocr_version') == FRAME_OCR_VERSION
            and isinstance(cached.get('texts'), list)):
        try:
            if any(not isinstance(row, dict) or len(row['rectangle']) != 4
                   for row in cached['texts']):
                raise ValueError('OCR cache row shape changed')
            return [GuideText(str(row['text']), float(row['score']), tuple(row['rectangle']))
                    for row in cached['texts']]
        except (KeyError, TypeError, ValueError):
            pass
    texts = read_text(frame, ocr)
    cv.imencode('.jpg', frame, [cv.IMWRITE_JPEG_QUALITY, 95])[1].tofile(image_path)
    atomic_json(text_path, dict(frame_sha256=digest, ocr_version=FRAME_OCR_VERSION,
                                texts=[asdict(t) for t in texts]))
    return texts


def stadium_round_badge(frame: np.ndarray, texts: list[GuideText], ocr) -> list[GuideText]:
    """Re-read a small, low-confidence round badge on a confirmed detail page.

    Only enlarged crops of its digits are read. Each must repeat the original
    number with high confidence; the decorative 回合 glyphs are never trusted.
    """
    labels = {t.text for t in texts if t.score >= .95}
    title = next((t for t in texts if t.score >= .95 and t.text == '编组详情'), None)
    if title is None or not labels & {'挑战目标', '战斗效果'}:
        return texts
    result = []
    for t in texts:
        # The 回 glyph is often dropped or misread at small sizes.
        match = re.fullmatch(r'.?合([1-9]\d?)', t.text)
        x, y, w, h = t.rectangle
        if (match and .7 <= t.score and not (t.score >= .95 and t.text.startswith('回合'))
                and abs(t.center[1]-title.center[1]) <= title.rectangle[3]
                and 0 <= x-title.rectangle[0]-title.rectangle[2] <= 3*title.rectangle[2]):
            digits = len(match[1])
            for share in ((len(t.text)-digits)*2/((len(t.text)-digits)*2+digits), .6, .75):
                left = x+round(w*share)-4
                crop = frame[max(0, y-4):y+h+4, max(0, left):x+w+6]
                if crop.size == 0:
                    continue
                read = read_text(cv.resize(crop, None, fx=3, fy=3, interpolation=cv.INTER_CUBIC), ocr)
                if len(read) == 1 and read[0].text == match[1] and read[0].score >= .95:
                    t = GuideText('回合'+match[1], read[0].score, t.rectangle)
                    break
        result.append(t)
    return result


def unread_active_set_badge(small: np.ndarray, boxes, texts) -> bool:
    """A whole-frame OCR pass can miss small text on a visible active badge."""
    for x, y, w, h in boxes:
        labels = [t for t in texts if t.score >= .9
                  and x+w*.65 < t.center[0] < x+w*1.35
                  and y-h*.3 < t.center[1] < y+h*.35]
        split = {t.text for t in labels if t.score >= .95}
        if (any(t.text.upper() in ('SET', '立即发动') for t in labels)
                or '立即' in split and '发动' in split):
            continue
        badge = small[max(0,round(y-.16*h)):round(y+.24*h),
                      round(x+.76*w):min(960,round(x+1.32*w))]
        if not badge.size:
            continue
        hsv = cv.cvtColor(badge, cv.COLOR_BGR2HSV)
        cyan = ((hsv[:,:,0] >= 75) & (hsv[:,:,0] <= 115)
                & (hsv[:,:,1] > 100) & (hsv[:,:,2] > 140))
        if float(np.mean(cyan)) >= .20:
            return True
    return False


def combat_button_texts(frame: np.ndarray, small: np.ndarray, boxes, ocr,
                        raw_width: int, crop_left: int, crop_width: int):
    """Recognize only the two-line SET badges and the AUTO button in combat."""
    def recognize(rectangle):
        x, y, w, h = rectangle
        patch = frame[max(0,y):min(720,y+h), max(0,x):min(1280,x+w)]
        if patch.size == 0:
            return '', 0.0
        result = ocr(patch, use_det=False, use_cls=False, use_rec=True)
        if not result.txts or not result.scores:
            return '', 0.0
        return re.sub(r'\s+', '', result.txts[0]), float(result.scores[0])

    def full_rect(x0, y0, x1, y1):
        project_x = lambda x: round((crop_left+x*crop_width/960)*1280/raw_width)
        x0, x1 = project_x(x0), project_x(x1)
        y0, y1 = round(y0*4/3), round(y1*4/3)
        return x0, y0, x1-x0, y1-y0

    set_labels = []
    for x, y, w, h in boxes:
        # An inactive grey badge cannot establish SET=off. Skip its OCR.
        badge = small[max(0,round(y-.16*h)):round(y+.24*h),
                      round(x+.76*w):min(960,round(x+1.32*w))]
        if not badge.size:
            continue
        hsv = cv.cvtColor(badge, cv.COLOR_BGR2HSV)
        cyan = ((hsv[:,:,0] >= 75) & (hsv[:,:,0] <= 115)
                & (hsv[:,:,1] > 100) & (hsv[:,:,2] > 140))
        if float(np.mean(cyan)) < .20:
            continue
        x0, x1 = x+.8*w, x+1.28*w
        top, top_score = recognize(full_rect(x0, y-.13*h, x1, y+.06*h))
        if top != '立即' or top_score < .9:
            continue
        bottom, bottom_score = recognize(full_rect(x0, y+.04*h, x1, y+.22*h))
        if bottom == '发动' and bottom_score >= .95:
            set_labels.append(GuideText('SET', min(top_score, bottom_score),
                              (round(x0), round(y-.13*h), round(x1-x0), round(.35*h))))

    auto_labels = []
    # The uncropped right edge also works for the supported wide layout.
    for x0 in (1110, 1200):
        for y0, y1 in ((505, 550), (530, 575)):
            rectangle = (x0, y0, 65, y1-y0)
            label, score = recognize(rectangle)
            if label.upper() in ('自动', 'AUTO') and score >= .95:
                auto_labels.append(GuideText(label, score, rectangle))
                break
        if auto_labels:
            break
    return set_labels, auto_labels


STATIC_PAGE_TOLERANCE = 1.0


def static_thumbnail(frame: np.ndarray) -> np.ndarray:
    gray = frame if frame.ndim == 2 else cv.cvtColor(frame, cv.COLOR_BGR2GRAY)
    return cv.resize(gray, (160, 90), interpolation=cv.INTER_AREA).astype(np.int16)


def same_static_page(reference: np.ndarray, thumbnail: np.ndarray) -> bool:
    """Equal up to codec noise in every 16x10 block of a 160x90 thumbnail.

    A single changed portrait, number or caption moves its block's mean far
    beyond the tolerance; comparing with the run's first frame also stops
    a slow fade from drifting through unnoticed."""
    blocks = np.abs(reference-thumbnail).reshape(9, 10, 10, 16).mean(axis=(1, 3))
    return float(blocks.max()) < STATIC_PAGE_TOLERANCE


def combat_caption_signature(frame: np.ndarray) -> frozenset[tuple[int, int]]:
    """Spot changed colored guide captions without recognizing battle scenery."""
    region = frame[round(frame.shape[0]*.14):round(frame.shape[0]*.56),
                   round(frame.shape[1]*.06):round(frame.shape[1]*.37)]
    hsv = cv.cvtColor(region, cv.COLOR_BGR2HSV)
    mask = (((hsv[:,:,0] >= 10) & (hsv[:,:,0] <= 40)
             & (hsv[:,:,1] >= 90) & (hsv[:,:,2] >= 180))*255).astype(np.uint8)
    _, _, stats, _ = cv.connectedComponentsWithStats(mask)
    letters = [(x, y, w, h) for x, y, w, h, area in stats[1:]
               if 80 <= area <= 3000 and 18 <= h <= 100 and 12 <= w <= 200]
    if not any(sum(abs(other[1]-y) <= 25 and abs(other[3]-h) <= 25
                   for other in letters) >= 5 for _, y, _, h in letters):
        return frozenset()
    return frozenset(((x+w//2)//30, (y+h//2)//30) for x, y, w, h in letters)


def combat_hud_visible(image: np.ndarray) -> bool:
    """Keep a confirmed battle scene through brief card contour occlusion."""
    region = image[round(image.shape[0]*.67):round(image.shape[0]*.91),
                   round(image.shape[1]*.18):round(image.shape[1]*.82)]
    hsv = cv.cvtColor(region, cv.COLOR_BGR2HSV)
    cyan = ((hsv[:,:,0] >= 75) & (hsv[:,:,0] <= 105)
            & (hsv[:,:,1] > 100) & (hsv[:,:,2] > 150))
    return int(np.count_nonzero(cyan)) >= 6000


def declared_abyss_element(title: str) -> str | None:
    matches = {ELEMENTS[m] for m in re.findall(r'(红焰|苍波|翠岚|珀天|紫冥|火|水|风|光|暗)(?:属性)?(?:深域|\s*\d+\s*[-－])', title)}
    return next(iter(matches)) if len(matches) == 1 else None


def matches_abyss_request(party: dict, element: str, stage: str) -> bool:
    scope = party['scope']
    if scope.get('element') != element:
        return False
    if scope.get('stage'):
        return scope['stage'] == stage
    chapters = scope.get('chapters')
    if chapters:
        chapter = int(stage.split('-')[0])
        return chapters[0] <= chapter <= chapters[1]
    # Retain an unscoped table for review, never as an executable source.
    return not party.get('scope_verified')


def task_source_options(kind: str, options: dict, *, stage=None,
                        area: str | None = None, difficulty: str | None = None,
                        mode: int | None = None) -> dict:
    from ..game_ui.abyss import AREAS
    result = dict(options.get('sources', {}))
    result.pop('observed_target', None)
    result.update(task_type=kind, region='cn')
    result['source_urls'] = options.get('source_urls') or result.get('source_urls', [])
    if kind == 'abyss':
        effort = options.get('search_effort', 'normal')
        if effort not in ('normal', 'high'):
            raise ValueError('Abyss.search_effort必须为normal或high')
        result['search_effort'] = effort
        if effort == 'high':
            # Floors also work when a saved GUI configuration still contains
            # the normal preset's explicit source limits.
            for key, minimum in [('max_videos', 12), ('max_pages_per_video', 8),
                                 ('max_frames_per_page', 96), ('max_video_seconds', 600),
                                 ('max_download_seconds', 420), ('parse_timeout', 3600)]:
                configured = result.get(key, minimum)
                if type(configured) is not int or configured < 1:
                    raise ValueError(f'sources.{key}必须为正整数')
                result[key] = max(configured, minimum)
        result['skip_manual_media'] = not options.get('prepare_only', False)
        result['skip_long_media'] = not options.get('prepare_only', False)
        if stage is not None:
            result.update(element=stage.element, stage=stage.key)
        element = result.get('element', options.get('elements', ['fire'])[0])
        if element not in AREAS:
            raise ValueError('来源目标属性无效')
        result.update(element=element, area=AREAS[element][0], category_terms=['深域'],
                      aliases=['深域 '+AREAS[element][1][0], AREAS[element][1][0]])
        if not result.get('stage'):
            raise ValueError('仅解析攻略时请在sources.stage指定目标关卡，如4-1')
    elif kind == 'dungeon':
        result['area'] = options.get('area', '四彩的灵峰')
        result.setdefault('aliases', ['极难7', 'EX7'] if result['area'] == '四彩的灵峰' else [])
        result.setdefault('max_pages_per_video', 12)
    elif kind in ('event', 'revival'):
        if not area or difficulty not in ('special', 'special_plus', 'very_hard') or mode not in (1, 2, 3):
            raise ValueError('活动攻略必须明确活动名称、首领难度与模式')
        result.pop('stage', None)
        result.pop('element', None)
        result.update(area=area, difficulty=difficulty, mode=mode,
                      category_terms=[], aliases=result.get('aliases', []))
        result.setdefault('skip_manual_media', not options.get('prepare_only', False))
        result.setdefault('skip_long_media', not options.get('prepare_only', False))
        result.setdefault('max_video_seconds', 300)
        result.setdefault('minimum_media_quality', 64)
        result.setdefault('max_download_seconds', 600)
        result.setdefault('parse_timeout', 1200)
    elif kind == 'recollection':
        from ..game_ui.recollection import AREAS, ALIASES
        if area not in AREAS.values() or type(stage) is not int or not 1 <= stage <= 99:
            raise ValueError('追忆战攻略必须明确领域与层数')
        key = next(key for key, name in AREAS.items() if name == area)
        result.update(area=area, stage=str(stage), category_terms=['追忆', '追憶'],
                      aliases=list(ALIASES[key]), search=options.get('discover_sources', True))
        result.pop('element', None)
        result.setdefault('max_video_seconds', 600)
        result.setdefault('max_frames_per_page', 96)
        result.setdefault('max_pages_per_video', 8)
    else:
        raise ValueError('未知攻略任务类型')
    return result


def event_page_difficulty(title: str) -> str | None:
    if (re.search(r'(?<![a-z0-9])SP\s*[＋+]', title, re.I)
            and re.search(r'(?<![a-z0-9])SP(?![a-z0-9]|\s*[＋+])', title, re.I)):
        # A multi-difficulty compilation only nominates the page. Its frames
        # must establish the exact difficulty and mode before using a team.
        return None
    if re.search(r'特别(?:战斗)?\s*[＋+]|SP\s*[＋+]', title, re.I):
        return 'special_plus'
    if re.search(r'特别(?:战斗)?(?!装备)|(?<![a-z0-9])SP(?![a-z0-9＋+])', title, re.I):
        return 'special'
    if re.search(r'高难|VERY\s*HARD|(?<![a-z0-9])VH(?![a-z0-9])', title, re.I):
        return 'very_hard'
    if re.search(r'剧本模式|SCENARIO|^Sce$', title, re.I):
        return 'scenario'
    return None


def page_scope(page: dict, kind: str) -> dict:
    title = page.get('part', page.get('title', ''))
    if kind == 'collaboration':
        from .collaboration_strategy import difficulty_scope
        return difficulty_scope(title)
    if kind == 'stadium':
        from .stadium_strategy import round_scope
        return round_scope(title,part_title=True)
    if kind == 'recollection':
        from ..game_ui.recollection import text_scope
        return text_scope(title)
    if kind == 'abyss':
        match = re.search(r'(红焰|苍波|翠岚|珀天|紫冥|火|水|风|光|暗)(?:属性|深域)?[】\]）)]?\s*(\d+)\s*[-－]\s*(\d+)(?!\d|图)', title)
        if match:
            return dict(element=ELEMENTS[match[1]], stage=f'{int(match[2])}-{int(match[3])}',
                        chapters=[int(match[2]), int(match[2])])
    if kind == 'dungeon':
        floor = re.search(r'(?:第|现在的阶数)?\s*([1-5])(?:/5)?\s*(?:层|阶层)', title)
        phase = re.search(r'四色妖狐[·・]?([春夏秋冬][^\s\n]{0,2})', title)
        if floor:
            value = int(floor[1])
            if value < 5 or phase:
                return dict(floor=value, phase=phase[0] if phase else '')
        if phase:
            return dict(floor=5, phase=phase[0])
    if kind in ('event', 'revival'):
        difficulty = event_page_difficulty(title)
        phase = re.search(r'(?:模式|MODE|阶段)\s*([123])', title, re.I)
        if difficulty and phase:
            return dict(difficulty=difficulty, mode=int(phase[1]))
    return {}


def exact_full_set_claim(source: dict, scope: dict, kind: str) -> bool:
    """Use an explicit single-stage video title as SET evidence."""
    if kind == 'collaboration':
        from .collaboration_strategy import BOSS
        title = source.get('title', '')
        return (scope.get('boss') == BOSS and bool(re.search(r'全\s*SET', title, re.I))
                and not MANUAL_PART.search(title) and not BORROW_PART.search(title))
    if kind != 'abyss' or len(source.get('pages', [])) != 1:
        return False
    title = source.get('title', '')
    declared = page_scope({'part': title}, kind)
    return (bool(re.search(r'全\s*SET', title, re.I))
            and not MANUAL_PART.search(title) and not BORROW_PART.search(title)
            and declared.get('element') == scope.get('element')
            and declared.get('stage') == scope.get('stage'))


def choose_pages(source: dict, options: dict) -> list[dict]:
    """Requirements plus the requested stage, not just the first three parts."""
    kind = options['task_type']
    stage, element = options.get('stage'), options.get('element')
    pages = source.get('pages', [])
    requirements = [p for p in pages if re.search(r'练度|培养|角色需求|配置要求', p.get('part', p.get('title', '')))]
    if kind == 'collaboration':
        # Every part may carry required build/operation notes. Never truncate
        # them merely because another part already contains a usable party.
        limit = options.get('max_pages_per_video', 12)
        if type(limit) is not int or not 1 <= limit <= 30 or len(pages) > limit:
            raise ValueError('联动攻略说明与战斗页超出完整解析预算')
        if len(pages) == 1 and not page_scope(pages[0], kind) and page_scope({'part': source['title']}, kind):
            return [dict(pages[0], original_part=pages[0].get('part', ''), part=source['title'])]
        return pages
    if kind == 'stadium':
        from .stadium_strategy import round_collection_title
        wanted = dict(round=int(stage))
        targets = [p for p in pages if page_scope(p, kind) == wanted]
        if not targets and len(pages) == 1 and page_scope({'part': source['title']}, kind) == wanted:
            targets = [dict(pages[0], part=source['title'])]
        cids = {p['cid'] for p in targets}
        targets += [p for p in pages if p not in requirements and p['cid'] not in cids
                    and not page_scope(p, kind)
                    and (not round_collection_title(p.get('part',p.get('title','')))
                         or round_collection_title(p.get('part',p.get('title','')),number=stage))]
    elif kind == 'abyss' and stage:
        source_element = declared_abyss_element(source.get('title', ''))
        if source_element and element and source_element != element:
            return []
        targets = [p for p in pages if (scope := page_scope(p, kind)).get('stage') == stage
                   and (not element or scope.get('element') == element)]
        # In a title such as "水深域1-7图", parts "1-5"/"6-7" divide
        # chapters. They are not exact stages 1-5 and 6-7. Only parse the
        # range containing the requested chapter; visible frames still have
        # to prove the exact stage before any roster is applicable.
        chapter_title = re.search(r'(\d+)\s*[-－]\s*(\d+)图',source.get('title',''))
        combat_pages = [p for p in pages if p not in requirements]
        chapter_parts = [(p,re.fullmatch(r'(\d+)\s*[-－]\s*(\d+)(?:图)?',
                                         p.get('part',p.get('title','')).strip())) for p in combat_pages]
        range_collection = bool(chapter_title and chapter_parts and
                                all(match and int(chapter_title[1]) <= int(match[1]) <= int(match[2]) <= int(chapter_title[2])
                                    for _,match in chapter_parts))
        if range_collection:
            chapter=int(stage.split('-')[0])
            targets=[p for p,match in chapter_parts if int(match[1])<=chapter<=int(match[2])]
            if not targets:
                return []
        if not targets and not range_collection and element and source_element == element:
            # A single-element collection often calls each part only "5-1".
            # The source title supplies the element and the part supplies the
            # stage; retain both original labels as metadata evidence.
            target_label = {'fire':'火','water':'水','wind':'风','light':'光','dark':'暗'}[element]
            targets = [dict(p, original_part=p.get('part', p.get('title', '')), part=target_label+stage)
                       for p in pages if re.fullmatch(re.escape(stage)+r'(?:[（(][^）)]*[）)]?)?',
                                                        p.get('part', p.get('title', '')).strip())]
        if not targets and not range_collection and len(pages) == 1:
            # Single-part uploads often put the stage in the main title.
            scope = page_scope({'part': source['title']}, kind)
            targets = [dict(pages[0], part=source['title'])] if scope.get('stage') == stage and (not element or scope.get('element') == element) else []
        if not targets and not range_collection:
            # A compilation may label only its chapter range. Inspect its
            # frames, but never infer the requested stage from that label.
            targets = [p for p in pages if not page_scope(p, kind)
                       and (not element or declared_abyss_element(p.get('part', p.get('title', ''))) in (None, element))]
    elif kind == 'recollection':
        from ..game_ui.recollection import AREAS, ALIASES
        area = options.get('area')
        from .strategy_sources import recollection_ranges
        names = ALIASES[next(key for key, value in AREAS.items() if value == area)]
        wanted = dict(area=area, floor=int(options['stage']))
        def declared_areas(label):
            # "追忆战·霸" names the mode, not the ordinary memory domain.
            areas = {AREAS[key] for key, aliases in ALIASES.items()
                     if any(name in label for name in aliases if name != '追忆战')}
            if re.search(r'追忆战\s*(?:第)?[1-9]\d?(?!\d)', label):
                areas.add(AREAS['memory'])
            return areas
        source_areas = declared_areas(source.get('title', ''))
        def bare_ranges(label):
            return [(int(a), int(b)) for a, b in re.findall(
                r'(?<!\d)([1-9]\d?)(?:层)?\s*[~～至到\-－]\s*(?:第)?([1-9]\d?)(?:层)?(?!\d)', label)]
        def relevant_requirement(page):
            label = page.get('part', page.get('title', ''))
            scope = page_scope(page, kind)
            if scope:
                return scope == wanted
            labeled_areas = declared_areas(label)
            if labeled_areas and area not in labeled_areas:
                return False
            ranges = recollection_ranges(label, area)
            # Preserve the existing exclusion for a leading floor range.
            # Additional prefixed ranges are reviewed only within a title
            # naming exactly one domain; they never establish battle scope.
            leading = re.match(r'^(?:第)?([1-9]\d?)(?:层)?\s*[~～至到\-－]\s*(?:第)?([1-9]\d?)', label)
            if leading:
                ranges.append((int(leading[1]), int(leading[2])))
            if not labeled_areas and source_areas == {area}:
                ranges.extend(bare_ranges(label))
            return not ranges or any(a <= wanted['floor'] <= b for a, b in ranges)
        requirements = [p for p in requirements if relevant_requirement(p)]
        targets = [p for p in pages if page_scope(p, kind) == wanted]
        if not targets and len(pages) == 1 and page_scope({'part': source.get('title', '')}, kind) == wanted:
            targets = [dict(pages[0], part=source['title'])]
        if (not targets and len(pages) == 1 and any(a <= wanted['floor'] <= b
                for a, b in recollection_ranges(source.get('title', ''), area))):
            # A timestamp-like part name cannot discard a same-domain
            # collection. Its unchanged label still needs exact frame scope.
            targets = [pages[0]]
        # A range/collection is only a candidate: frames must establish an exact floor.
        targets += [p for p in pages if p not in requirements and p not in targets
                    and not page_scope(p, kind)
                    and (any(name in p.get('part', p.get('title', '')) for name in names)
                         or (source_areas == {area}
                             and (re.fullmatch(r'(?:第)?'+str(wanted['floor'])+r'层(?:\s.*)?',
                                               p.get('part', p.get('title', '')))
                                  or (re.fullmatch(r'(?:参考作业|通关记录|作业|攻略|录像)',
                                                  p.get('part', p.get('title', '')).strip())
                                      and any(a <= wanted['floor'] <= b for a,b in
                                              recollection_ranges(source.get('title',''), area)))
                                  or any(a <= wanted['floor'] <= b for a, b in
                                         bare_ranges(p.get('part', p.get('title', '')))))))
                    and relevant_requirement(p)
                    and (not (ranges := recollection_ranges(p.get('part', p.get('title', '')), area))
                         or any(a <= wanted['floor'] <= b for a, b in ranges))]
    elif kind == 'subjugation':
        from .subjugation_guides import choose_pages as subjugation_pages, requirement_pages
        requirements = requirement_pages(source, options)
        required_cids = {p['cid'] for p in requirements}
        targets = [p for p in subjugation_pages(source, options) if p['cid'] in required_cids]
    elif kind in ('event', 'revival'):
        wanted = {'difficulty': options.get('difficulty'), 'mode': options.get('mode')}
        has_difficulty_part = any(event_page_difficulty(p.get('part', p.get('title', ''))) == wanted['difficulty']
                                  for p in pages)
        targets = [p for p in pages if (scope := page_scope(p, kind)) == wanted]
        if not targets and len(pages) == 1 and page_scope({'part': source.get('title', '')}, kind) == wanted:
            targets = [dict(pages[0], part=source['title'])]
        # An unlabeled page can still prove its scope from visible battle text.
        chosen_cids = {p.get('cid') for p in targets}
        targets += [p for p in pages if p not in requirements and p.get('cid') not in chosen_cids
                    and not page_scope(p, kind)
                    and not (re.match(r'^\s*(?:抽|扭蛋|ガチャ|序幕|终幕|第\s*[0-9一二三四五六七八九十]+\s*[话話])',
                                      p.get('part', p.get('title', '')))
                             and not re.search(r'攻略|作业|打法|说明|必看|要求|需求|练度|培养|SP|EX|模式',
                                               p.get('part', p.get('title', '')), re.I))
                    and not (has_difficulty_part
                             and re.match(r'^\s*(?:[【\[]\s*)?(?:SC|EX)\s*[＋+]?(?:\s*[】\]]|\s|$)', p.get('part', p.get('title', '')), re.I))
                    and event_page_difficulty(p.get('part', p.get('title', ''))) in (None, wanted['difficulty'])]
    else:
        targets = [p for p in pages if p not in requirements]
    limit = options.get('max_pages_per_video', 4)
    if type(limit) is not int or not 1 <= limit <= 30:
        raise ValueError('max_pages_per_video必须为1到30')
    if kind == 'subjugation':
        target_cids = {p['cid'] for p in targets}
        # Parse all potentially relevant parts, including blank/unknown titles.
        # A budget cannot turn an unread condition into permission to fight.
        ordered = [p for p in requirements if p['cid'] not in target_cids] + targets
        selected = list({p['cid']: p for p in ordered}.values())
        if len(selected) > limit:
            raise ValueError(f'攻略说明页与候选关卡无法在 max_pages_per_video={limit} 上限内完整解析，拒绝该来源')
        return selected
    # Reserve a combat slot; a stage part mentioning training uses one CID.
    selected = list({p['cid']: p for p in requirements[:max(0, limit-1)]}.values())
    for page in targets:
        duplicate = next((i for i, saved in enumerate(selected) if saved['cid'] == page['cid']), None)
        if duplicate is not None:
            selected[duplicate] = page
        elif len(selected) < limit:
            selected.append(page)
    return selected


def observed_scope(texts, page: dict, kind: str, *, battle_scope: dict | None = None) -> tuple[dict, bool]:
    metadata = page_scope(page, kind)
    if kind == 'collaboration':
        from .collaboration_strategy import BOSS, difficulty_scope, combat_scope, detail_scope
        explicit = detail_scope(texts)
        if explicit:
            if metadata and any(explicit.get(k) != v for k, v in metadata.items()):
                return {'conflict': True}, False
            return explicit, True
        labels = [t for t in texts if t.score >= .95]
        # Exact author part labels can state difficulty; the game's boss
        # identity must still occur in this frame. A title alone is no team.
        detail = any(t.text == 'BOSS详情' for t in labels)
        names = combat_boss_labels(texts)
        boss_visible = (any(BOSS in t.text for t in labels) if detail
                        else any(name == BOSS for name, _ in names))
        scopes = [difficulty_scope(t.text) for t in labels
                  if detail and t.center[0] < 450 and t.center[1] < 120]
        scopes = [s for s in scopes if s]
        if scopes and (any(s != scopes[0] for s in scopes) or metadata and metadata != scopes[0]):
            return {'conflict': True}, False
        value = scopes[0] if scopes else metadata
        observed = combat_scope(texts)
        if observed and value:
            return dict(value, **{k: observed[k] for k in ('level', 'maximum_hp')}), True
        return (value, True) if value and boss_visible else (observed, bool(observed))
    if kind == 'stadium':
        from .stadium_strategy import round_scope
        # R17 is an exact author part label; inside a frame it may be Rank.
        scopes = [round_scope(t.text) for t in texts if t.score >= .95]
        scopes = [scope for scope in scopes if scope]
        if scopes and (any(scope != scopes[0] for scope in scopes)
                       or metadata and metadata != scopes[0]):
            return {'conflict': True}, False
        return (scopes[0], True) if scopes else (metadata, bool(metadata))
    if kind == 'recollection':
        scopes = [page_scope({'part': t.text}, kind) for t in texts if t.score >= .94]
        scopes = [s for s in scopes if s]
        if ((metadata and any(s != metadata for s in scopes))
                or scopes and any(s != scopes[0] for s in scopes)):
            return {'conflict': True}, False
        return (scopes[0], True) if scopes else (metadata, bool(metadata))
    if kind == 'abyss':
        scopes = [page_scope({'part': t.text}, kind) for t in texts if t.score >= .94]
        scopes = [s for s in scopes if s]
        if metadata and any(s != metadata for s in scopes):
            return metadata, False
        if scopes and any(s != scopes[0] for s in scopes):
            return {'conflict': True}, False
        return (scopes[0], True) if scopes and all(s == scopes[0] for s in scopes) else (metadata, bool(metadata))
    if kind == 'dungeon':
        text = '\n'.join(t.text for t in texts if t.score >= .94)
        floor = re.search(r'(?:现在的阶数|第?)\s*([1-5])(?:/5)?[阶层]', text)
        phase = re.search(r'四色妖狐[·・]?([春夏秋冬][^\s\n]{0,2})', text)
        if floor:
            if int(floor[1]) == 5 and not phase and metadata.get('floor') == 5:
                return metadata, True
            scope = dict(floor=int(floor[1]), phase=phase[0] if phase else '')
            if metadata and scope != metadata:
                return {'conflict': True}, False
            return scope, int(floor[1]) < 5 or bool(phase)
        if phase:
            scope = dict(floor=5, phase=phase[0])
            return ({'conflict': True}, False) if metadata and scope != metadata else (scope, True)
        if metadata:
            return metadata, True
    if kind in ('event', 'revival'):
        scopes = [page_scope({'part': t.text}, kind) for t in texts if t.score >= .94]
        scopes.append(page_scope({'part': '\n'.join(t.text for t in texts if t.score >= .94)}, kind))
        # SP+ result pages explicitly pair the current phase with remaining
        # run attempts. Regular SP shows a challenge ordinal instead. This
        # establishes the scope of a following retry in the same video part.
        remaining = [t for t in texts if t.score >= .94 and t.center[1] < 130
                     and re.search(r'剩余挑战次数\s*\d+\s*/\s*\d+', t.text)]
        result_phases = {int(m[1]) for t in texts if t.score >= .94 and t.center[1] < 130
                         for m in re.finditer(r'阶段\s*([123])', t.text)}
        if remaining and len(result_phases) == 1 and any(
                t.score >= .94 and '再次挑战' in t.text for t in texts):
            if event_page_difficulty(page.get('part', page.get('title', ''))) not in (None, 'special_plus'):
                return {'conflict': True}, False
            scopes.append(dict(difficulty='special_plus', mode=next(iter(result_phases))))
        difficulty = event_page_difficulty(page.get('part', page.get('title', '')))
        if difficulty in ('special', 'special_plus', 'very_hard'):
            # A HUD phase may advance within one challenge. Its settings
            # still belong to the challenge's starting mode, not a new party.
            phases = {int(m[1]) for t in texts if t.score >= .94
                      and not page_scope({'part': t.text}, kind)
                      for m in re.finditer(r'(?:模式|MODE|阶段)\s*([123])', t.text, re.I)}
            if len(phases) > 1:
                return {'conflict': True}, False
            if phases:
                phase = next(iter(phases))
                start = metadata or battle_scope or {}
                if start.get('difficulty') == difficulty and start.get('mode'):
                    if phase < start['mode']:
                        return {'conflict': True}, False
                    phase = start['mode']
                scopes.append(dict(difficulty=difficulty, mode=phase))
        scopes = [s for s in scopes if s]
        if metadata and any(s != metadata for s in scopes):
            return {'conflict': True}, False
        if scopes and any(s != scopes[0] for s in scopes):
            return {'conflict': True}, False
        return (scopes[0], True) if scopes else (metadata, bool(metadata))
    return {}, False


def requirement_scope(texts) -> list[int] | None:
    values = []
    for t in texts:
        if t.score < .95:
            continue
        match = re.search(r'\(?([1-9]\d?)[-－][Xx](?:首通|\))', t.text)
        if match:
            values.append(int(match[1]))
    return [values[0], values[0]] if values and len(set(values)) == 1 else None


def manual_requirement(text, *, unparsed_settings=False):
    return bool(unparsed_settings and unparsed_switch_requirement(text)
        or MANUAL_PART.search(text) or BORROW_PART.search(text) or timed_switch_requirement(text) or re.search(
        r'手动|目押|卡[秒帧]|连点|关闭自动|关AUTO|轴[:：]|改星|调星|切星|降星|星级变更|\d[:：]\d{2}.*(?:开|关|点|放)',
        text, re.I))


def loading_comic_bounds(frame, texts):
    """Identify the game's bordered loading comic, leaving creator overlays."""
    if frame is None:
        return None
    height, width = frame.shape[:2]
    if not any(t.score >= .95 and re.fullmatch(r'加载(?:中)?[.。…]*', t.text)
               and t.center[0] > width*.7 and t.center[1] > height*.75 for t in texts):
        return None
    pixels = frame.astype(np.int16)
    light = ((pixels.min(axis=2) > 160)
             & (pixels.max(axis=2)-pixels.min(axis=2) < 35)).astype(np.uint8)*255
    contours, _ = cv.findContours(light, cv.RETR_EXTERNAL, cv.CHAIN_APPROX_SIMPLE)
    cards = []
    for contour in contours:
        x, y, w, h = cv.boundingRect(contour)
        if (width*.35 < w < width*.6 and height*.5 < h < height*.8
                and abs(x+w/2-width/2) < width*.1 and y < height*.15
                and cv.contourArea(contour) > w*h*.75):
            outside = np.concatenate((frame[y:y+h, :round(width*.2)].reshape(-1, 3),
                                      frame[y:y+h, round(width*.8):].reshape(-1, 3)))
            if float(np.mean(outside.max(axis=1) < 30)) > .9:
                cards.append((x, y, w, h))
    return cards[0] if len(cards) == 1 else None


def stadium_equipment_chrome(texts, item):
    labels = {normalized(t.text) for t in texts if t.score >= .95}
    known = ({'选择装备','取消','装备确定'} <= labels
             or {'选择装备','特别装备替换确认','替换特别装备。','关闭','确认'} <= labels
             or {'选择装备','特别装备替换确认','替换特别装备。','关闭','装备确定'} <= labels
             or {'选择装备','特别装备替换详情','取消','全部卸下','稀有度','降序'} <= labels
             or {'特别装备设定','可变更队伍角色的特别装备。','取消','自动装备'} <= labels)
    if not known:
        return False
    x,y = item.center
    text = normalized(item.text)
    return bool((text in ('特别装备替换详情','特别装备替换确认','替换特别装备。')
                 and 300 <= x <= 850 and 50 <= y <= 230)
                or (re.fullmatch(r'0?已选择其他角色装备中的特别装备。',text)
                    and 400 <= x <= 900 and 520 <= y <= 620))


def text_constraints(texts, proof: Evidence, *, unparsed_settings=False,
                     unsupported_builds=False, stadium=False, frame=None) -> tuple[list[dict], list[dict]]:
    global_requirements, manual = [], []
    comic = loading_comic_bounds(frame, texts)
    for t in texts:
        if t.score < .94:
            continue
        if comic:
            x, y, w, h = comic
            tx, ty, tw, th = t.rectangle
            if x <= tx and y <= ty and tx+tw <= x+w and ty+th <= y+h:
                continue
        row = dict(text=t.text, evidence=asdict(Evidence(**{**asdict(proof), 'text': t.text,
                                                          'rectangle': list(t.rectangle), 'confidence': t.score})))
        unsupported = (RECOLLECTION_UNSUPPORTED.search(t.text) if unsupported_builds else re.search(
            r'属性等级|属性技能|公主骑士|(?<![A-Za-z0-9_.])MP\d+(?![A-Za-z0-9_])|突破', t.text, re.I))
        # The formation panel's own labels; OCR can drop the subtitle's full stop.
        if (unsupported and t.text not in ('特别装备设定', '可变更队伍角色的特别装备。', '可变更队伍角色的特别装备')
                and not (stadium and stadium_equipment_chrome(texts,t))):
            row['advisory'] = advisory_requirement(t.text)
            global_requirements.append(row)
        # This fixed combat HUD label describes the current switch. SET and
        # AUTO are independently read from their buttons, not inferred here.
        hud_status = (re.fullmatch(r'连.{2}发立即发动开启', t.text)
                      and t.rectangle[0] > 1000 and 40 <= t.center[1] <= 130)
        if not hud_status and manual_requirement(t.text, unparsed_settings=unparsed_settings):
            manual.append(row)
    return global_requirements, manual


def event_record_rows(frame, texts, index):
    """Read explicit starting modes and five portraits from battle records."""
    headings = [t for t in texts if t.score >= .95 and '战斗记录' in t.text
                and t.center[1] < 110]
    if len(headings) != 1:
        return []
    difficulty = event_page_difficulty(headings[0].text)
    if difficulty not in ('special', 'special_plus'):
        return []
    rows = []
    for label in texts:
        mode = re.fullmatch(r'MODE([123])', label.text, re.I)
        if not mode or label.score < .95 or not (label.center[0] < 250 and 180 < label.center[1] < 540):
            continue
        if not any(t.score >= .95 and re.fullmatch(r'挑战第\d+次', t.text)
                   and 240 < t.center[0] < 450 and abs(t.center[1]-label.center[1]) < 25 for t in texts):
            continue
        top = round(label.center[1]-10)
        matches = [match_portrait(frame, (602+108*i, top, 96, 96), index, margin=.04) for i in range(5)]
        if all(matches) and len({m['name'] for m in matches}) == 5:
            rows.append(dict(difficulty=difficulty, mode=int(mode[1]), members=matches))
    return rows


def parse_video_source(source: dict, options: dict, index, *, api=None, ocr=None,
                       media_fetcher=fetch_video, check=lambda: None) -> dict:
    """Return candidates plus field evidence, including incomplete/contradictory ones."""
    if type(options.get('refresh_media', False)) is not bool:
        raise ValueError('refresh_media必须为布尔值')
    if options['task_type'] in ('subjugation', 'collaboration'):
        if source.get('comment_pending') or source.get('comment_complete') is False:
            raise ValueError('作者评论补充未读取完成：'+str(source.get('comment_pending') or '仅取得部分评论'))
        # A boss's free simulation can still judge the roster; anything else needs the image read.
        for comment in source.get('author_comments', []):
            if (comment.get('images') and not options.get('roster_trials')
                    and options['task_type'] != 'stadium'):
                raise ValueError(f'作者评论{comment.get("reply_id")}含未解析图片，不能确认攻略要求完整')
    from ..game_ui.screen import ocr_engine
    from .strategy_tables import board_hint, board_reference_cell, guide_board_rows, universal_row
    from ..game_ui.screen import normalized
    api = api or BilibiliApi(timeout=options.get('request_timeout', 20), browser_session=True)
    root = Path(options.get('parsed_dir', 'cache/game/strategies/parsed'))/source['bvid']
    root.mkdir(parents=True, exist_ok=True)
    pages = choose_pages(source, options)
    target = options.get('observed_target')
    target_key = live_target_key(target)
    # A stadium compilation yields every round it proves; the requested round
    # only selects pages, which the fingerprint already includes. Keying on
    # it re-parsed the same compilation for each of the 18 rounds.
    scope_keys = tuple(k for k in ('task_type', 'stage', 'element', 'area', 'aliases', 'difficulty', 'mode', 'region', 'minimum_media_quality', 'max_frames_per_page', 'max_video_seconds', 'skip_manual_media', 'skip_long_media')
                       if not (k == 'stage' and options['task_type'] == 'stadium'))
    fingerprint = sha256(json.dumps(dict(version=PARSER_VERSION, source=source, pages=pages,
                         scope={k: options.get(k) for k in scope_keys},
                         observed_target=target_key,
                         event={k: options.get(k) for k in ('kind', 'boss', 'boss_number', 'event_id', 'period_start', 'period_end')}
                               if options['task_type'] in ('subjugation', 'stadium', 'collaboration') else {},
                         index=sha256(index.matrix.tobytes()+json.dumps(index.names, ensure_ascii=False).encode()).hexdigest()), ensure_ascii=False, sort_keys=True).encode()).hexdigest()
    cache = root/(fingerprint[:24]+'.json')
    saved = read_json(cache) if not options.get('refresh_media', False) else {}
    if (saved.get('fingerprint') == fingerprint and not saved.get('errors')
            and (saved.get('parties') or options['task_type'] == 'subjugation')
            and 0 <= time.time()-saved.get('parsed_at', 0) < options.get('max_age_hours', 24)*3600):
        paths = [e.get('image') for p in saved.get('parties', []) for m in p['members']
                 for key in ('stars', 'unique', 'unique2', 'instant') for e in m[key].get('evidence', []) if e.get('image')]
        if all(Path(p).is_file() for p in paths):
            cached = deepcopy(saved)
            targets = target if isinstance(target, list) else [target]
            for party in cached.get('parties', []):
                for proof in party.get('scope_evidence', []):
                    if proof.get('method') == 'combat_matches_live_target':
                        current = next((row for row in targets if isinstance(row, dict)
                            and row.get('image') and live_target_key(row) == live_target_key(proof.get('target'))), None)
                        if current is not None:
                            proof['target'] = dict(current)
            return dict(cached, cache_hit=True)
    # Match the game's OCR worker limits. Default ONNX sessions can otherwise
    # spin a full thread pool for each engine throughout multi-page parsing.
    ocr = ocr or ocr_engine()
    from ..game_ui.equipment import EquipmentBadges
    badges = EquipmentBadges()
    names = sorted({str(n) for n in index.names if not str(n).startswith('unit:')}, key=len, reverse=True)
    teams = {}
    stadium_confirmed = set()
    character_facts = defaultdict(list)
    globals_, manual = [], []
    metadata_build = []
    records = []
    errors, pages_report = [], []
    metadata = source_statements(source)
    source_region = declared_region('\n'.join(statement for statement, _ in metadata))
    text_source = '\n'.join(statement for statement, _ in metadata[1:])
    if options['task_type'] in ('recollection', 'subjugation', 'stadium', 'collaboration'):
        from .subjugation_guides import relevant_statements
        for statement, method in metadata:
            clauses = (relevant_statements(statement, options).splitlines()
                       if options['task_type'] == 'subjugation' else re.split(r'[\r\n;；。!?！？|｜]+', statement))
            for clause in clauses:
                clause = clause.strip()
                if RECOLLECTION_UNSUPPORTED.search(clause):
                    globals_.append(dict(text=clause, advisory=advisory_requirement(clause),
                        evidence=asdict(Evidence(source['url'], method=method, text=clause))))
    if options['task_type'] == 'subjugation':
        from .subjugation_guides import metadata_build_requirements, metadata_set_requirements
        metadata_build = metadata_build_requirements(metadata, options, names)
        metadata_switches = metadata_set_requirements(metadata, options)
        for statement, method in metadata:
            for line in relevant_statements(statement, options).splitlines():
                if manual_requirement(line, unparsed_settings=True):
                    manual.append(dict(text=line, evidence=asdict(Evidence(
                        source['url'], method=method, text=line))))
        source_setting = bool(manual)
    else:
        title_setting = UNVERIFIED_SETTING.search(source.get('title') or '')
        source_setting = title_setting or UNVERIFIED_SETTING.search(source.get('description') or '')
        if source_setting:
            setting_text = (source.get('title') if title_setting else source.get('description')) or ''
            manual.append(dict(text=setting_text[:240], evidence=asdict(Evidence(
                source['url'], int(pages[0]['cid']) if pages else 0,
                method='source_title' if title_setting else 'source_description', text=setting_text[:240]))))
        if options['task_type'] == 'collaboration':
            for statement, method in metadata:
                for clause in re.split(r'[\r\n;；。!?！？|｜]+', statement):
                    if manual_requirement(clause, unparsed_settings=True):
                        manual.append(dict(text=clause, evidence=asdict(Evidence(source['url'], method=method, text=clause))))
            source_setting = bool(source_setting or manual)
    # These metadata constraints apply to every candidate in this source.
    # Freeze them before page-specific conditions, which may belong to another plan.
    unsupported_source = (options['task_type'] in ('subjugation', 'collaboration')
                          and any(not row['advisory'] for row in globals_))
    # Roster trials still read a manual source's frames, never an unsupported build's.
    roster_trials = options.get('roster_trials')
    blocked_source = bool(unsupported_source if roster_trials else source_setting or unsupported_source)
    board_cids = set()
    for page in pages:
        check()
        page_name = page.get('part', page.get('title', ''))
        round_collection = False
        if options['task_type'] == 'stadium':
            from .stadium_strategy import round_collection_title
            round_collection = round_collection_title(page_name)
        if (options['task_type'] in ('recollection', 'subjugation', 'stadium', 'collaboration')
                and RECOLLECTION_UNSUPPORTED.search(page_name) and not round_collection):
            globals_.append(dict(text=page_name, advisory=advisory_requirement(page_name), evidence=asdict(Evidence(
                source['url'], int(page['cid']), method='part_requirements', text=page_name))))
        requirements_page = bool(re.search(r'练度|培养|角色需求|配置要求', page_name))
        original_part = page.get('original_part', page_name)
        manual_part = manual_requirement(original_part, unparsed_settings=options['task_type'] == 'subjugation')
        if manual_part:
            manual.append(dict(text=original_part, evidence=asdict(Evidence(
                source['url'], int(page['cid']), method='part_title', text=original_part))))
            if options.get('skip_manual_media'):
                pages_report.append(dict(cid=page['cid'], title=page_name,
                                         skipped='标题要求手动操作、借角或未核实TP+2，自动任务不下载此分P'))
                continue
        if blocked_source and (options.get('skip_manual_media') or roster_trials):
            pages_report.append(dict(cid=page['cid'], title=page_name,
                                     skipped=('来源声明手动、借角或未核实TP+2/大师点条件，自动任务不下载此分P'
                                              if source_setting and not roster_trials else
                                              '来源声明尚未支持的培养或装备条件，自动任务不下载此分P')))
            continue
        page_duration = float(page.get('duration') or 0)
        if (options.get('skip_long_media') and page_duration > 0
                and page_duration > float(options.get('max_video_seconds', 180))):
            pages_report.append(dict(cid=page['cid'], title=page_name,
                                     skipped='分P时长超出自动解析上限，未下载',
                                     duration=page_duration,
                                     max_video_seconds=float(options.get('max_video_seconds', 180))))
            continue
        try:
            video, media = media_fetcher(api, source['bvid'], page,
                                       Path(options.get('media_dir', 'cache/game/strategies/media')),
                                       timeout=options.get('request_timeout', 20),
                                       max_seconds=options.get('max_download_seconds', 180), check=check,
                                       **({'preferred_quality': options['media_quality']} if 'media_quality' in options else {}),
                                       **({'minimum_quality': options['minimum_media_quality']} if 'minimum_media_quality' in options else {}),
                                       **({'refresh': True} if options.get('refresh_media', False) else {}))
        except (requests.RequestException, RuntimeError, ValueError, OSError) as error:
            errors.append(dict(cid=page['cid'], error=str(error)))
            continue
        capture = cv.VideoCapture(str(video))
        page_record = dict(cid=page['cid'], title=page_name, media=media, frames=0, recognized_teams=0)
        pages_report.append(page_record)
        duration = min(float(page.get('duration') or media['duration']), float(options.get('max_video_seconds', 180)))
        if float(page.get('duration') or media['duration']) > duration:
            page_record['truncated'] = True
        wide = media.get('height', 0) > 0 and 1.9 < media.get('width', 0)/media['height'] <= 2.4
        seconds_list = sample_seconds(duration, options.get('max_frames_per_page', 50), wide=wide,
                                      periodic=options['task_type'] == 'stadium')
        if options['task_type'] in ('event', 'revival') and duration > 5 and len(seconds_list) >= 4:
            # Results often appear only in the final seconds. Retain two
            # observations within the existing frame budget for mode evidence.
            seconds_list = sorted(set(seconds_list[:-2]+[duration-1.5, duration-.5]))
        previous = None
        last_scope = ({}, False)
        recollection_scope = RecollectionScopeContext()
        from ..game_ui.battle_stadium import SourceScope, SourceOutcome
        stadium_scope = SourceScope()
        stadium_outcome = SourceOutcome()
        from .subjugation_guides import ScopeContext
        subjugation_scope = ScopeContext()
        from .collaboration_strategy import ScopeContext as CollaborationScope
        collaboration_scope = CollaborationScope()
        combat_seen = 0
        last_combat_audit = float('-inf')
        last_combat_box = float('-inf')
        last_caption = frozenset()
        confirmation_rows = set()
        board_reads = {}
        board_thinned = False
        stadium_detail_rows = set()
        stadium_combat_probes = set()
        # A formation page can recalibrate a recording whose game viewport
        # is smaller or unequally scaled; it then applies to later frames.
        stadium_view = None
        try:
            for seconds in seconds_list:
                check()
                capture.set(cv.CAP_PROP_POS_MSEC, float(seconds)*1000)
                ok, raw = capture.read()
                if not ok:
                    page_record['unread_frames'] = page_record.get('unread_frames', 0)+1
                    continue
                aspect = raw.shape[1]/raw.shape[0]
                wide_crop = 1.9 < aspect <= 2.4
                if not 1.6 <= aspect <= 1.9 and not wide_crop:
                    page_record['unsupported_aspect'] = True
                    continue
                # OCR retains 720p detail; combat recognition uses the shared 960x540 design space.
                frame = cv.resize(raw, (1280, 720))
                crop_left, crop_top, crop_width, crop_height = 0, 0, raw.shape[1], raw.shape[0]
                if options['task_type'] == 'stadium':
                    from ..game_ui.guide_vision import stadium_video_frame
                    small, wide_crop, (crop_left, crop_top, crop_width, crop_height) = stadium_video_frame(raw, with_bounds=True)
                    default_small = small
                    if stadium_view:
                        small = viewport_frame(frame, stadium_view)
                elif wide_crop:
                    crop_width = round(raw.shape[0]*16/9)
                    crop_left = (raw.shape[1]-crop_width)//2
                    small = cv.resize(raw[:,crop_left:crop_left+crop_width], (960, 540))
                else:
                    small = cv.resize(raw, (960, 540))
                thumbnail = static_thumbnail(frame)
                # Still sample static pages twice to confirm numeric OCR.
                # Codec noise defeats exact hashes, so a slideshow or table
                # video was otherwise fully OCRed at every sample.
                if previous and previous[1] >= 2 and same_static_page(previous[0], thumbnail):
                    continue
                previous = ((previous[0], previous[1]+1) if previous and same_static_page(previous[0], thumbnail)
                            else (thumbnail, 1))
                image_path = root/f'{page["cid"]}_{seconds:.3f}.jpg'
                # Five verified cyan card borders distinguish combat from
                # formation/table pages even when an avatar is still unknown.
                combat_boxes = battle_rectangles(small, relaxed=wide_crop)
                found = combat_team(small, index, relaxed=wide_crop)
                if options['task_type'] == 'stadium' and stadium_view and not found:
                    # A viewport fitted on a formation page of a low-resolution
                    # recording can misplace every portrait (BV13FCvzGE1s,
                    # 640x360, 2026-12-10): retry combat on the default crop.
                    from ..game_ui.battle_stadium import combat_rectangles
                    alternative = battle_rectangles(default_small, relaxed=wide_crop)
                    alternative_found = combat_team(default_small, index, relaxed=wide_crop)
                    if not alternative_found:
                        short_boxes = combat_rectangles(default_small, len(stadium_scope.names) or 5)
                        short_found = [match_portrait(default_small, box, index) for box in short_boxes]
                        if short_found and all(short_found):
                            alternative, alternative_found = short_boxes, short_found
                        elif short_boxes and not alternative:
                            alternative = short_boxes
                    if alternative_found or (alternative and not combat_boxes):
                        small, combat_boxes, found = default_small, alternative, alternative_found
                if options['task_type'] == 'stadium' and not found and stadium_scope.names:
                    from ..game_ui.battle_stadium import combat_rectangles
                    short_boxes = combat_rectangles(small, len(stadium_scope.names))
                    if short_boxes:
                        combat_boxes = short_boxes
                    short_found = [match_portrait(small, box, index) for box in short_boxes]
                    if (short_found and all(short_found)
                            and [normalized(m['name']) for m in short_found] == stadium_scope.names):
                        combat_boxes, found = short_boxes, short_found
                combat_scene = bool(combat_boxes) or (
                    seconds-last_combat_box <= 8 and combat_hud_visible(small))
                if combat_boxes:
                    if options['task_type'] == 'stadium' and stadium_scope.names and not found:
                        start_key = (stadium_scope.at, stadium_scope.formation_at,
                                     tuple(stadium_scope.names))
                        if start_key not in stadium_combat_probes:
                            stadium_combat_probes.add(start_key)
                            probe_stadium_combat(seconds_list, seconds)
                    if seconds-last_combat_box > 8:
                        combat_seen = 0
                    last_combat_box = seconds
                if combat_scene:
                    combat_seen += 1
                else:
                    combat_seen = 0
                    last_caption = frozenset()
                caption = combat_caption_signature(frame) if combat_scene else frozenset()
                if not caption:
                    last_caption = frozenset()
                caption_changed = bool(caption) and (
                    len(caption & last_caption)/max(1, len(caption | last_caption)) < .5)
                full_ocr = (options['task_type'] in ('subjugation', 'stadium', 'collaboration', 'event', 'revival') or options.get('observed_target')
                            or not combat_scene or combat_seen <= 2
                            or seconds-last_combat_audit >= COMBAT_AUDIT_SECONDS
                            or caption_changed)
                if full_ocr:
                    texts = frame_texts(frame, image_path, ocr)
                    page_record['full_ocr_frames'] = page_record.get('full_ocr_frames', 0)+1
                    if any(t.score >= .94 and t.text.strip() for t in texts):
                        page_record['readable_text_frames'] = page_record.get('readable_text_frames', 0)+1
                    view = None
                    if options['task_type'] == 'stadium':
                        texts = stadium_round_badge(frame, texts, ocr)
                        view = stadium_formation_viewport(texts)
                    if view:
                        default_view = (crop_width/960*1280/raw.shape[1], crop_left*1280/raw.shape[1],
                                        crop_height/540*720/raw.shape[0], crop_top*720/raw.shape[0])
                        # Keep the established crop unless it misplaces the
                        # page's own controls; the fit then covers the page.
                        stadium_view = view if viewport_error(texts, default_view) > 8 else None
                        if stadium_view:
                            small = viewport_frame(frame, stadium_view)
                            page_record['viewport'] = [round(v, 3) for v in stadium_view]
                    if combat_scene:
                        last_combat_audit = seconds
                        last_caption = caption
                else:
                    texts = []
                    cv.imencode('.jpg', frame, [cv.IMWRITE_JPEG_QUALITY, 95])[1].tofile(image_path)
                    page_record['combat_fast_frames'] = page_record.get('combat_fast_frames', 0)+1
                if options['task_type'] == 'stadium' and stadium_scope.names and not combat_scene:
                    from ..game_ui.battle_stadium import source_combat_hud
                    combat_scene = source_combat_hud(small, texts)
                    if not combat_scene and stadium_view:
                        # Same misfit-viewport fallback as the portrait rows.
                        combat_scene = source_combat_hud(default_small, texts)
                page_record['frames'] += 1
                proof = Evidence(source['url'], int(page['cid']), float(seconds), str(image_path), method='video_ocr')
                if options['task_type'] == 'stadium':
                    result = stadium_outcome.observe(texts, seconds, asdict(proof))
                    if result and result[0] in teams:
                        teams[result[0]].setdefault('source_results', []).append(result[1])
                if options['task_type'] in ('event', 'revival') and not wide_crop:
                    records.extend(dict(row, evidence=asdict(proof)) for row in event_record_rows(frame, texts, index))
                detected_region = declared_region('\n'.join(t.text for t in texts if t.score >= .95))
                if options['task_type'] == 'collaboration':
                    # Recruitment banners can mention several servers. Only
                    # the client's fixed controls establish its region here.
                    detected_region = recollection_client_region(texts)
                if options['task_type'] in ('recollection', 'subjugation', 'stadium', 'collaboration', 'event', 'revival') and detected_region == 'unknown':
                    detected_region = recollection_client_region(texts)
                if detected_region != 'unknown':
                    source_region = detected_region if source_region == 'unknown' else source_region if source_region == detected_region else 'conflict'
                global_rows, manual_rows = text_constraints(texts, proof,
                    unparsed_settings=options['task_type'] == 'subjugation',
                    unsupported_builds=options['task_type'] in ('recollection', 'subjugation', 'stadium', 'collaboration'),
                    stadium=options['task_type'] == 'stadium',
                    frame=frame)
                if options['task_type'] == 'subjugation':
                    from .subjugation_guides import combat_constraint_scope, SHARED_REQUIREMENTS
                    action_scope = combat_constraint_scope(texts, combat_scene)
                    if action_scope:
                        for row in manual_rows:
                            if not SHARED_REQUIREMENTS.search(row['text']):
                                row['scope'] = action_scope
                if options['task_type'] != 'stadium':
                    globals_.extend(global_rows)
                    manual.extend(manual_rows)
                if (options['task_type'] != 'subjugation' and not wide_crop
                        and (requirements_page or any('角色需求' in t.text or '练度' in t.text for t in texts))):
                    chapter_scope = requirement_scope(texts)
                    for row in requirement_cells(frame, texts, index):
                        evidence = Evidence(**{**asdict(proof), 'text': row['text'], 'rectangle': row['rectangle'],
                                               'confidence': row['confidence'], 'method': 'avatar_labeled_cell'})
                        character_facts[row['name']].append((row['field'], row['value'], evidence, chapter_scope))
                scope, verified = observed_scope(texts, page, options['task_type'],
                    battle_scope=last_scope[0] if combat_scene and combat_seen > 1 else None)
                if options['task_type'] == 'stadium' and scope.get('conflict'):
                    stadium_outcome.clear()
                scope_evidence = None
                if options['task_type'] == 'collaboration':
                    scope, verified, scope_evidence = collaboration_scope.resolve(
                        scope, verified, texts, seconds, combat_scene, asdict(proof),
                        loading=float(np.mean(np.max(frame[90:550, 120:1120], axis=2) < 20)) > .95)
                if options['task_type'] == 'stadium':
                    stadium_before = dict(stadium_scope.scope)
                    scope, verified, scope_evidence = stadium_scope.resolve(
                        scope, verified, texts, seconds, asdict(proof),
                        combat_names=[m['name'] for m in found], combat_scene=combat_scene,
                        loading_scene=float(np.mean(np.max(small[90:450, 90:850], axis=2) < 20)) > .95)
                    if (verified and set(scope) == {'round'} and stadium_scope.at == seconds
                            and scope['round'] not in stadium_detail_rows):
                        stadium_detail_rows.add(scope['round'])
                        probe_stadium_transition(seconds_list, seconds, duration)
                    for row in global_rows+manual_rows:
                        if scope and verified:
                            row['scope'] = dict(scope)
                    globals_.extend(global_rows)
                    manual.extend(manual_rows)
                if options['task_type'] == 'subjugation':
                    from .subjugation_guides import visible_scope
                    scope, verified = visible_scope(texts, page, options)
                    scope, verified, scope_evidence = subjugation_scope.resolve(
                        scope, verified, texts, seconds, combat_scene, asdict(proof))
                    if not scope and combat_scene:
                        scope, verified, scope_evidence = live_target_scope(
                            texts, options.get('observed_target'), asdict(proof))
                if options['task_type'] == 'recollection' and not page_scope(page, 'recollection'):
                    scope, verified, scope_evidence = recollection_scope.resolve(
                        scope, verified, texts, seconds, combat_scene, asdict(proof))
                    if not scope and combat_scene:
                        scope, verified, scope_evidence = live_target_scope(
                            texts, options.get('observed_target'), asdict(proof))
                if scope and not verified:
                    # Conflicting visible stage labels must invalidate the frame.
                    last_scope = ({}, False)
                    continue
                if verified:
                    last_scope = scope, verified
                elif options['task_type'] in ('recollection', 'subjugation', 'stadium', 'collaboration'):
                    # Unlinked compilation frames cannot inherit a floor.
                    scope, verified = {}, False
                elif options['task_type'] != 'abyss' or page_scope(page, options['task_type']):
                    scope, verified = last_scope
                if options['task_type'] == 'dungeon':
                    area = options.get('area', '')
                    description = source.get('title', '')+' '+source.get('description', '')+' '+page_name
                    area_verified = bool(area) and area in description
                    scope = dict(scope, area=area) if scope else {}
                    verified = verified and area_verified
                elif options['task_type'] == 'abyss' and scope and options.get('stage'):
                    if (scope.get('element') != options.get('element')
                            or scope.get('stage') not in (None, options['stage'])):
                        continue
                elif options['task_type'] == 'recollection':
                    if scope != dict(area=options.get('area'), floor=int(options['stage'])):
                        continue
                elif options['task_type'] in ('event', 'revival'):
                    area = options.get('area', '')
                    description = source.get('title', '')+' '+source.get('description', '')+' '+page_name
                    terms = [area] + options.get('aliases', [])
                    verified = verified and bool(area) and any(normalized(term) in normalized(description) for term in terms if term)
                    scope = dict(scope, area=area) if scope else {}
                # Full-name text rows and formation badges also occur outside battle.
                field_scope = scope if verified else {'chapters': requirement_scope(texts)}
                if options['task_type'] == 'subjugation':
                    if not verified:
                        field_scope = {'subjugation_cid': int(page['cid'])}
                    if not wide_crop and not combat_scene:
                        for row in requirement_cells(frame, texts, index):
                            evidence = Evidence(**{**asdict(proof), 'text': row['text'], 'rectangle': row['rectangle'],
                                                   'confidence': row['confidence'], 'method': 'avatar_labeled_cell'})
                            character_facts[row['name']].append((row['field'], row['value'], evidence, field_scope))
                for t in texts:
                    if t.score < .95:
                        continue
                    name = next((n for n in names if re.match(re.escape(n)+r'(?=[:：,，;；]|等级|Lv|LV|[1-6]星)', t.text)), None)
                    if name:
                        for field, value in labeled_fields(t.text[len(name):]).items():
                            evidence = Evidence(**{**asdict(proof), 'text': t.text, 'rectangle': list(t.rectangle), 'method': 'named_field', 'confidence': t.score})
                            character_facts[name].append((field, value, evidence, field_scope))
                for row in (formation_fields(frame, texts, index, badges) if not wide_crop else []):
                    evidence = Evidence(**{**asdict(proof), 'text': row['text'], 'rectangle': row['rectangle'], 'method': 'formation_badge', 'confidence': row['confidence']})
                    character_facts[row['name']].append((row['field'], row['value'], evidence, field_scope))
                if options['task_type'] == 'subjugation':
                    from .subjugation_guides import applicable_scope
                    if not applicable_scope(scope, options, allow_higher=True, allow_lower=True):
                        continue
                formation_found = False
                if not found:
                    found = (formation_team(small, texts, index, allow_partial=True)
                             if options['task_type'] == 'stadium' else formation_team(small, texts, index))
                    if options['task_type'] == 'stadium' and stadium_view:
                        # The same misfit viewport can hide formation portraits.
                        alternative = formation_team(default_small, texts, index, allow_partial=True)
                        if len(alternative or []) > len(found or []):
                            found = alternative
                    formation_found = bool(found)
                if options['task_type'] == 'stadium':
                    stadium_scope.observe_formation(found if formation_found else [], seconds)
                    page_record.setdefault('stadium_observations', []).append(dict(
                        seconds=float(seconds), image=str(image_path), before=stadium_before,
                        scope=dict(scope), verified=verified,
                        formation=[m['name'] for m in found] if formation_found else [],
                        combat=[m['name'] for m in found] if combat_scene and not formation_found else [],
                        combat_geometry=bool(combat_boxes),
                        bound=dict(stadium_scope.scope), bound_members=list(stadium_scope.names)))
                if not found and wide_crop:
                    found = wide_special_equipment_team(small, texts, index)
                    formation_found = bool(found)
                if not found and wide_crop and len(page_record.get('partial_card_rows', [])) < 2:
                    boxes = battle_rectangles(small, relaxed=True)
                    if len(boxes) == 5:
                        observed = [match_portrait(small, box, index) for box in boxes]
                        page_record.setdefault('partial_card_rows', []).append(dict(
                            image=str(image_path), slots=[dict(name=m['name'], score=m['score']) if m else None
                                                         for m in observed]))
                row = None
                if not found and not wide_crop and (requirements_page or any('一队通用' in t.text or '前三章' in t.text for t in texts)):
                    # Reuse the supported universal-table layout without calling OCR a second time.
                    from types import SimpleNamespace
                    result = SimpleNamespace(txts=[t.text for t in texts], scores=[t.score for t in texts],
                        boxes=np.asarray([[[x, y], [x+w, y], [x+w, y+h], [x, y+h]] for x, y, w, h in [t.rectangle for t in texts]]))
                    row = universal_row(frame, lambda _: result, index)
                    if row:
                        found = [dict(name=name, rectangle=[], score=proofs[0][1]) for name, proofs in zip(row['names'], row['confidence'])]
                        scope = dict(element=row['element'], chapters=row.get('chapters'))
                        verified = bool(scope['chapters'])
                if (not found and options.get('roster_trials') and verified and not wide_crop
                        and not combat_scene and board_hint(texts)):
                    # A static board lists several teams per frame. Its cells nominate
                    # rosters only; the account's free simulation still decides.
                    # Corner animations defeat the static-frame digest. Boards in one part
                    # can share every label and SET text, so repetition is keyed on the
                    # rosters actually read; a changed board is always parsed.
                    boards = guide_board_rows(frame, texts, index)
                    board_key = (frozenset(normalized(t.text) for t in texts if board_hint([t])),
                                 frozenset(tuple(board['names']) for board in boards))
                    board_reads[board_key] = board_reads.get(board_key, 0)+1
                    if board_reads[board_key] > 4:
                        continue
                    if board_reads[board_key] == 4 and not board_thinned:
                        # Thin the rest of the part once; later boards keep this sampling rate.
                        board_thinned = True
                        position = seconds_list.index(seconds)+1
                        seconds_list[position:] = seconds_list[position::6]
                    for board in boards:
                        board_cids.add(page['cid'])
                        key = json.dumps([scope, board['names']], ensure_ascii=False, sort_keys=True)
                        team = teams.setdefault(key, dict(task_type=options['task_type'], source=source['url'], scope=scope,
                            scope_verified=verified, members=[empty_member(name) for name in board['names']], frames=[],
                            observations=defaultdict(list), identity_evidence=[], auto=Fact(), auto_observations=[],
                            notes=text_source, excluded_stages=[], global_requirements=[], manual_actions=[]))
                        team['frames'].append(asdict(proof))
                        for position, (member, cell) in enumerate(zip(team['members'], board['members'])):
                            evidence = Evidence(**{**asdict(proof), 'rectangle': cell['rectangle'],
                                                   'method': 'avatar_feature_board', 'confidence': cell['score']})
                            team['identity_evidence'].append(dict(name=member['name'], **asdict(evidence)))
                            if board['instant'] is not None:
                                team['observations'][member['name']].append(('instant', board['instant'][position], evidence))
                    continue
                if not found:
                    continue
                if verified and (options.get('observed_target') or options['task_type'] == 'stadium'):
                    # Short compilation fights can fall between regular
                    # samples. Spend two existing sample slots confirming
                    # a newly observed roster, retaining the cap.
                    row_key = (json.dumps(scope, sort_keys=True), tuple(m['name'] for m in found))
                    if row_key not in confirmation_rows:
                        confirmation_rows.add(row_key)
                        position = seconds_list.index(seconds)+1
                        if (position+1 < len(seconds_list)
                                and seconds_list[position] > seconds+.6):
                            seconds_list[position:position+2] = [seconds+.25, seconds+.5]
                page_record['recognized_teams'] += 1
                key = json.dumps([scope, [m['name'] for m in found]], ensure_ascii=False, sort_keys=True)
                if options['task_type'] == 'stadium' and verified and combat_scene and not formation_found:
                    stadium_confirmed.add(key)
                    stadium_outcome.bind(key, seconds)
                if key not in teams:
                    teams[key] = dict(task_type=options['task_type'], source=source['url'], scope=scope, scope_verified=verified,
                                      members=[empty_member(m['name']) for m in found], frames=[], observations=defaultdict(list),
                                      identity_evidence=[],
                                      auto=Fact(), auto_observations=[],
                                      notes=text_source, excluded_stages=[],
                                      global_requirements=[], manual_actions=[])
                team = teams[key]
                if (options['task_type'] in ('event', 'revival') and combat_scene
                        and not formation_found and verified):
                    phases = [t for t in texts if t.score >= .97 and t.center[1] < 160
                              and re.fullmatch(r'(?:阶段|模式|MODE)\s*[123]', t.text, re.I)]
                    modes = {int(re.search(r'[123]', t.text)[0]) for t in phases}
                    if len(modes) == 1:
                        phase = phases[0]
                        team.setdefault('phase_coverage', []).append(dict(mode=next(iter(modes)),
                            evidence=asdict(Evidence(**{**asdict(proof), 'method':'combat_phase',
                                'text':phase.text, 'rectangle':list(phase.rectangle), 'confidence':phase.score}))))
                if options['task_type'] == 'subjugation' and verified:
                    from .subjugation_guides import damage_reference
                    reference = damage_reference(page, scope, subjugation_scope.maximum, source['url'])
                    if reference:
                        previous_reference = team.get('damage_reference')
                        if previous_reference and previous_reference['damage'] != reference['damage']:
                            team['damage_reference_conflict'] = True
                            team.pop('damage_reference', None)
                        elif not team.get('damage_reference_conflict'):
                            team['damage_reference'] = reference
                if scope_evidence and scope_evidence not in team.setdefault('scope_evidence', []):
                    team['scope_evidence'].append(scope_evidence)
                if row:
                    team['notes'] = '\n'.join(filter(None,(text_source,row.get('notes',''))))
                    team['excluded_stages'] = sorted(set(team['excluded_stages']) | set(row.get('excluded_stages',[])))
                team['frames'].append(asdict(proof))
                scaled_texts = texts_in_view(texts, raw.shape[1], crop_left, crop_width,
                                             raw_height=raw.shape[0], crop_top=crop_top, crop_height=crop_height)
                button_auto_texts = texts
                if options['task_type'] != 'stadium' and combat_boxes and (not full_ocr
                        or unread_active_set_badge(small, combat_boxes, scaled_texts)):
                    set_labels, auto_labels = combat_button_texts(
                        frame, small, combat_boxes, ocr, raw.shape[1],
                        crop_left if wide_crop else 0,
                        crop_width if wide_crop else raw.shape[1])
                    page_record['button_ocr_frames'] = page_record.get('button_ocr_frames', 0)+1
                    scaled_texts += set_labels
                    # Recover missing labels without duplicating existing ones
                    # or replacing ambiguous full-frame evidence.
                    if not combat_auto_labels(frame, button_auto_texts):
                        button_auto_texts = texts + auto_labels
                    if not wide_crop and not combat_auto_labels(small, scaled_texts):
                        scaled_texts += texts_in_view(auto_labels, raw.shape[1], 0, raw.shape[1])
                if not row and options['task_type'] != 'stadium':
                    # The wide video's combat cards need a central 16:9 crop,
                    # but its AUTO button remains visible on the uncropped edge.
                    team['auto_observations'].append((combat_auto(frame, button_auto_texts) if wide_crop
                                                      else combat_auto(small, scaled_texts),
                        Evidence(**{**asdict(proof), 'method':'combat_auto_button'})))
                for member, match in zip(team['members'], found):
                    rect = match['rectangle']
                    if len(rect) != 4:
                        rectangle = [round(v*4/3) for v in rect]
                    else:
                        sx, ox, sy, oy = stadium_view or (crop_width/960*1280/raw.shape[1], crop_left*1280/raw.shape[1],
                                                          crop_height/540*720/raw.shape[0], crop_top*720/raw.shape[0])
                        rectangle = [round(ox+rect[0]*sx), round(oy+rect[1]*sy), round(rect[2]*sx), round(rect[3]*sy)]
                    p = Evidence(**{**asdict(proof), 'rectangle': rectangle,
                                    'method': 'avatar_feature_formation' if formation_found else 'avatar_feature',
                                    'confidence': match['score']})
                    team['identity_evidence'].append(dict(name=member['name'], **asdict(p)))
                    observations = team['observations'][member['name']]
                    if row:
                        i = row['names'].index(member['name'])
                        observations.extend([('instant', row['instant'][i], p), ('stars', row['required_stars'][i], p)])
                    elif not formation_found and options['task_type'] != 'stadium':
                        # Combat cards do not use the formation page's alternating
                        # sword/orb layout. Never infer UE absence from this view.
                        observations.append(('instant', combat_set(small, match, scaled_texts),
                            Evidence(**{**asdict(p), 'method':'combat_set_button'})))
        finally:
            capture.release()
    if options['task_type'] in ('subjugation', 'collaboration'):
        inspected = {p['cid']: p for p in pages_report}
        # A selected page with an unfamiliar title may still hold common
        # conditions. The later CID filter isolates only explicit other plans.
        for page in pages:
            record = inspected.get(page['cid'], {})
            if (record.get('readable_text_frames', 0) == 0 or record.get('skipped') or record.get('truncated')
                    or record.get('unread_frames') or record.get('unsupported_aspect')):
                title = page.get('part', page.get('title', ''))
                reason = '来源页面未完整解析：'+title
                globals_.append(dict(text=reason, advisory=False, evidence=asdict(Evidence(
                    source['url'], int(page['cid']), method='unread_requirements', text=reason))))
    # Named author statements can supply fields omitted by combat footage.
    # Only full, unambiguous names are accepted; base names never identify outfits.
    statements = []
    if options['task_type'] != 'subjugation':
        statements = [(source.get('description', ''), 'video_description')]
        statements.extend((r.get('text', ''), 'author_comment:'+str(r.get('reply_id'))) for r in source.get('author_comments', []))
    parties = []
    for team_key, team in teams.items():
        if options['task_type'] == 'stadium' and team_key not in stadium_confirmed:
            continue
        if len({(p['cid'], p['seconds']) for p in team['frames']}) < 2:
            continue
        if any(not any(row['name'] == member['name'] and (row['confidence'] >= .92 or row['method'] == 'avatar_feature_board')
                       for row in team['identity_evidence']) for member in team['members']):
            continue
        if options['task_type'] == 'subjugation':
            from .subjugation_guides import constraint_cids, plan_number
            cids = constraint_cids(pages, team['frames'])
            frame_cids = {frame['cid'] for frame in team['frames']}
            numbers = {plan_number(page) for page in pages if page['cid'] in frame_cids}
            def matching_rows(rows):
                return [r for r in rows if (r['plan'] is None or not numbers
                        or None in numbers or r['plan'] in numbers)
                        and r['difficulty'] in (None, team['scope'].get('difficulty'))]
            build_rows = matching_rows(metadata_build)
            switch_rows = matching_rows(metadata_switches)
        chapter = team['scope'].get('chapters')
        auto_proofs = defaultdict(list)
        for value, proof in team.pop('auto_observations'):
            if value is not None:
                auto_proofs[value].append(proof)
        for value, proofs in auto_proofs.items():
            if len({(p.cid,p.seconds) for p in proofs}) >= 2:
                for proof in proofs:
                    team['auto'].add(value, proof)
        # Even one opposite button observation disqualifies a constant-AUTO
        # assumption; it remains evidence for Agent review, not a guessed axis.
        if len(auto_proofs) > 1:
            team['auto'] = Fact(conflicts=[dict(value=value, evidence=[asdict(p) for p in proofs])
                                          for value, proofs in auto_proofs.items()])
        for position, member in enumerate(team['members']):
            observations = team['observations'][member['name']]
            for field, value, evidence, chapters in character_facts[member['name']]:
                if options['task_type'] == 'subjugation' and evidence.cid not in cids:
                    continue
                if options['task_type'] == 'subjugation' and isinstance(chapters, dict) and 'subjugation_cid' in chapters:
                    exact, chapters = chapters['subjugation_cid'] in cids, None
                elif isinstance(chapters, dict):
                    exact = bool(chapters) and all(team['scope'].get(k) == v for k, v in chapters.items())
                    chapters = chapters.get('chapters') if set(chapters) == {'chapters'} else None
                else:
                    exact = False
                if exact or (chapters and chapter and chapters[0] <= chapter[0] <= chapter[1] <= chapters[1]):
                    observations.append((field, value, evidence))
            # Confirmation is per value on distinct frames, never multiple crops of one frame.
            groups = defaultdict(list)
            for field, value, evidence in observations:
                if value is not None:
                    groups[(field, type(value).__name__, value)].append(evidence)
            for (field, _, value), proofs in groups.items():
                if len({(p.cid, p.seconds) for p in proofs}) >= 2:
                    for evidence in proofs:
                        member[field].add(value, evidence)
            for statement, method in statements:
                statement_scope = page_scope(source['pages'][0], options['task_type']) if len(source.get('pages', [])) == 1 else {}
                for line in statement.splitlines():
                    line = re.sub(r'\s+', '', line).replace('（', '(').replace('）', ')')
                    header_scope = page_scope({'part': line}, options['task_type'])
                    if header_scope:
                        statement_scope = header_scope
                    if not statement_scope or any(team['scope'].get(k) != v for k, v in statement_scope.items()):
                        continue
                    if re.match(re.escape(member['name'])+r'(?=[:：,，;；]|等级|Lv|LV|[1-6]星)', line):
                        for field, value in labeled_fields(line[len(member['name']):]).items():
                            member[field].add(value, Evidence(source['url'], method=method, text=line))
            if options['task_type'] == 'subjugation':
                for row in switch_rows:
                    member['instant'].add(row['flags'][position], Evidence(
                        source['url'], method='fixed_set_'+row['method'], text=row['text']))
                for row in build_rows:
                    if row['name'] == member['name']:
                        for field, value in row['fields']:
                            member[field].add(value, Evidence(source['url'], method=row['method'], text=row['text']))
        team.pop('observations')
        team['region'] = source_region
        team['target_region'] = options.get('region', 'cn')
        if options['task_type'] == 'stadium':
            # This mode has mandatory automatic combat; there are no per-unit
            # SET controls. Keep any contrary observed fact as a conflict.
            proof = Evidence(source['url'], method='stadium_mandatory_auto',
                             text='斗技场战斗全程自动；技能值为零、满生命值开场')
            team['auto'].add(True, proof)
            for member in team['members']:
                member['instant'].add(True, proof)
        if exact_full_set_claim(source, team['scope'], options['task_type']):
            proof = Evidence(source['url'], method='video_title_full_set', text=source['title'])
            for member in team['members']:
                member['instant'].add(True, proof)
        relevant_globals, relevant_manual = globals_, manual
        if options['task_type'] == 'stadium':
            relevant_globals = [r for r in globals_ if not r.get('scope') or r['scope'] == team['scope']]
            relevant_manual = [r for r in manual if not r.get('scope') or r['scope'] == team['scope']]
        if options['task_type'] == 'subjugation':
            # Keep every selected notes page unless it explicitly belongs to
            # a different numbered plan. Absence of a recognized notes title
            # cannot remove an observed preparation or manual requirement.
            def applicable(row):
                evidence = row.get('evidence', {})
                action_boss = row.get('scope', {}).get('boss')
                # A board's level and Rank cells record the author's account, not a requirement.
                if evidence.get('cid') in board_cids and board_reference_cell(row.get('text', '')):
                    return False
                return ((not action_boss or action_boss == team['scope'].get('boss'))
                        and (evidence.get('cid') is None or evidence.get('cid') in cids
                             or evidence.get('method') in ('source_title', 'source_description', 'source_requirements')))
            relevant_globals = [r for r in globals_ if applicable(r)]
            relevant_manual = [r for r in manual if applicable(r)]
            relevant_globals.extend(dict(text=row['text'], advisory=row['advisory'], evidence=asdict(Evidence(
                source['url'], method='unresolved_'+row['method'], text=row['text'])))
                for row in build_rows if row['name'] is None)
        team['global_requirements'] = list({r['text']: r for r in relevant_globals if not r['advisory']}.values())
        team['recommendations'] = list({r['text']: r for r in relevant_globals if r['advisory']}.values())
        team['manual_actions'] = list({r['text']: r for r in relevant_manual}.values())
        if options['task_type'] == 'collaboration' and (errors or any(p.get('skipped') or p.get('truncated') for p in pages_report)):
            team['manual_actions'].append(dict(text='来源未完整解析，不能确认全部要求'))
        if any(comment.get('images') for comment in source.get('author_comments', [])):
            team['manual_actions'].append(dict(text='作者评论含未解析图片，不能确认攻略要求完整'))
        parties.append(finalize(team))
    for party in list(parties):
        if not party.get('scope_verified'):
            continue
        scope = party['scope']
        names = [normalized(m['name']) for m in party['members']]
        proofs = defaultdict(list)
        for row in records:
            if (row['difficulty'] == scope.get('difficulty')
                    and [normalized(m['name']) for m in row['members']] == names
                    and row['evidence']['cid'] in {p['cid'] for p in party['frames']}):
                proofs[row['mode']].append(row['evidence'])
        for mode, evidence in proofs.items():
            if mode != scope.get('mode') and len({(p['cid'], p['seconds']) for p in evidence}) >= 2:
                parties.append(finalize(dict(party, scope=dict(scope, mode=mode), mode_evidence=evidence)))
    report = dict(parser_version=PARSER_VERSION, fingerprint=fingerprint, parsed_at=time.time(),
                  source=source['url'], source_metadata=source, cache_hit=False, pages=pages_report, parties=parties,
                  character_requirements={name: [dict(field=k, value=v, evidence=asdict(p), chapters=c)
                                          for k, v, p, c in rows] for name, rows in character_facts.items()},
                  global_requirements=globals_, manual_actions=manual, errors=errors,
                  pending=[] if parties else ['未提取到至少两帧确认的出战阵容' if options['task_type'] == 'stadium'
                                             else '未提取到至少两帧确认的五人阵容'],
                  status='complete' if parties and all(p['readiness'] == 'ready' for p in parties) and not errors else 'partial' if parties else 'blocked')
    atomic_json(cache, report)
    return report


def acquire_strategies(options: dict, **kwargs) -> dict:
    """The shared GUI/CLI task path from public sources to evidence-backed files.

    Download and parsing never touch the device; the run watchdog expects
    per-frame checkpoints instead of driver calls during this work."""
    with offline_work():
        return _acquire_strategies(options, **kwargs)


def _acquire_strategies(options: dict, *, api=None, index=None, ocr=None, check=lambda: None,
                        accept=None, exclude_sources=(), rules=None) -> dict:
    options = dict(options)
    rules = rules or get_source_rules(options)
    exclude_sources = frozenset(exclude_sources)
    if options.get('task_type') not in ('abyss', 'dungeon', 'event', 'revival', 'recollection', 'subjugation', 'stadium', 'collaboration'):
        raise ValueError('未知视频解析task_type')
    frame_limit = 600 if options.get('task_type') == 'stadium' else 300
    for key, default, upper in [('max_videos', 4, 30), ('max_frames_per_page', 50, frame_limit),
                                ('max_video_seconds', 180, 3600),
                                ('max_download_seconds', 180, 900),
                                ('parse_timeout', 900, 7200)]:
        value = options.setdefault(key, default)
        if type(value) is not int or not 1 <= value <= upper:
            raise ValueError(f'{key}必须为1到{upper}的整数')
    api = api or BilibiliApi(timeout=options.get('request_timeout', 20), browser_session=options.get('browser_session', True))
    report = dict(status='running', parties=[], parsed_sources=[], pending=[], errors=[])
    directory = Path(options.get('parsed_dir', 'cache/game/strategies/parsed'))
    scope = {k: options.get(k) for k in ('task_type', 'area', 'aliases', 'stage', 'element', 'difficulty', 'mode', 'region', 'minimum_media_quality', 'source_urls', 'search_effort')}
    scope['source_rules'] = rules.cache_scope(options)
    scope['search_queries'] = options.get('search_queries', [])
    if exclude_sources:
        scope['exclude_sources'] = sorted(exclude_sources)
    output = directory/('catalog-'+sha256(json.dumps(scope, sort_keys=True).encode()).hexdigest()[:20]+'.json')
    started = time.monotonic()
    max_seconds = options.get('parse_timeout', 900)
    def bounded_check():
        check()
        if time.monotonic()-started > max_seconds:
            raise TimeoutError('攻略解析达到本次时间边界')
    try:
        if index is None:
            index, assets = ensure_avatar_index(options.get('avatars'), check=bounded_check)
            report['avatar_assets'] = {k: v for k, v in assets.items() if k != 'assets'}
        preferred = []
        if options.get('source_urls'):
            preferred, errors = preferred_sources(options['source_urls'], api,
                        directory=options.get('source_cache_dir', 'cache/game/strategies/user_sources'),
                        timeout=options.get('request_timeout', 20), check=bounded_check,
                        require_complete_comments=rules.require_complete_comments,
                        max_comment_pages=options.get('max_comment_pages', 10))
            report['errors'].extend(errors)
        seen = set()
        parsed_count = 0
        def candidates():
            yield from (p for p in preferred if p.get('user_provided', True))
            if options.get('search', True) and parsed_count < options['max_videos']:
                catalog = discover_sources(options, api=api, check=bounded_check,
                                           exclude_sources=exclude_sources, rules=rules)
                report['search'] = catalog
                yield from catalog.get('candidates', [])
                yield from (p for p in preferred if not p.get('user_provided', True))
                yield from catalog.get('preferred_sources', [])
        for candidate in candidates():
            bounded_check()
            bvid = candidate.get('bvid')
            if not bvid or bvid in seen:
                continue
            url = f'https://www.bilibili.com/video/{bvid}/'
            if url in exclude_sources:
                continue
            if parsed_count >= options.get('max_videos', 4):
                break
            seen.add(bvid)
            report.setdefault('inspected_sources', []).append(url)
            if options['task_type'] == 'stadium':
                # Stadium's per-round budget includes failed metadata and
                # author-comment checks, including preferred URLs.
                parsed_count += 1
            try:
                # Both searched and supplied sources use the same canonical metadata schema.
                response = api.getVideoInfo(bvid=bvid)
                data = response.get('data', {})
                if response.get('code') != 0 or data.get('bvid') != bvid:
                    raise ValueError('视频身份不符')
                title, description = data.get('title', ''), data.get('desc', '')
                if not re.search(r'公主连[结接]|公主連[結接]|プリコネ|princess\s*connect|\bpcr\b', title+' '+description, re.I):
                    raise ValueError('来源未确认游戏身份')
                source = video_metadata(data)
                source['author_comments'] = candidate.get('author_comments', [])
                if rules.require_complete_comments:
                    # Search hits use the same author-only supplement lookup
                    # as explicitly supplied links; never drop known conditions.
                    supplements, errors = preferred_sources([source['url']], api,
                        directory=options.get('source_cache_dir', 'cache/game/strategies/user_sources'),
                        timeout=options.get('request_timeout', 20), follow_comments=False,
                        require_complete_comments=True,max_comment_pages=options.get('max_comment_pages', 10),
                        check=bounded_check)
                    report['errors'].extend(errors)
                    if not supplements:
                        raise ValueError('作者评论补充未读取完成：没有来源返回')
                    supplement = supplements[0]
                    if (supplement.get('comment_pending') or supplement.get('comment_complete') is not True
                            or not supplement.get('comment_scope')
                            or not isinstance(supplement.get('author_comments'), list)):
                        raise ValueError('作者评论补充未读取完成：'+str(supplement.get('comment_pending') or '读取状态未知'))
                    source['author_comments'] = supplement['author_comments']
                    source['comment_scope'] = supplement['comment_scope']
                    source['comment_complete'] = True
                    source['comment_scan'] = supplement.get('comment_scan')
                if rules.reject:
                    reason = rules.reject(source, options)
                    if reason:
                        report.setdefault('skipped_sources', []).append(dict(bvid=bvid, reason=reason))
                        continue
                if not choose_pages(source, options):
                    report.setdefault('skipped_sources', []).append(dict(bvid=bvid, reason='没有目标关卡候选分P'))
                    continue
                if options['task_type'] != 'stadium':
                    parsed_count += 1
                report.setdefault('parsed_source_attempts', []).append(url)
                parsed = parse_video_source(source, options, index, api=api, ocr=ocr, check=bounded_check)
                report['parsed_sources'].append(parsed)
                if options['task_type'] == 'abyss' and options.get('stage'):
                    report['parties'].extend(p for p in parsed['parties']
                        if matches_abyss_request(p, options.get('element'), options['stage']))
                else:
                    report['parties'].extend(parsed['parties'])
                report['errors'].extend(parsed['errors'])
                if accept is not None and accept(report):
                    break
            except (requests.RequestException, RuntimeError, ValueError, OSError) as error:
                report['errors'].append(dict(bvid=bvid, error=str(error)))
        report['status'] = 'complete' if any(p['readiness'] == 'ready' for p in report['parties']) else 'partial' if report['parties'] else 'blocked'
        if report['status'] != 'complete':
            report['pending'].append('没有字段与适用范围全部明确的来源方案；详见逐角色pending，未用账号当前培养填补来源缺失')
    except (requests.RequestException, RuntimeError, ValueError, OSError) as error:
        report['status'] = 'blocked'
        report['errors'].append(dict(error=str(error)))
    report['document'] = str(output)
    export_document(output, report)
    return report
