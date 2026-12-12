"""Synthetic source/media evidence; no real guide or account fixtures."""
from dataclasses import asdict
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

import cv2 as cv
import numpy as np

from pcrscript.game_ui.avatars import AvatarIndex, face_crop
from pcrscript.game_ui.avatar_assets import ensure_avatar_index
from pcrscript.game_ui.guide_vision import GuideText, battle_rectangles, combat_team, formation_team, wide_special_equipment_team, combat_set, combat_auto, labeled_fields, formation_fields
from pcrscript.tasks.strategy_document import Evidence, empty_member, finalize, to_event_party, abyss_candidate, event_parties, event_trial_parties, dungeon_plan
from pcrscript.tasks.strategy_video import choose_pages, observed_scope, parse_video_source, acquire_strategies, task_source_options, texts_in_view, sample_seconds, probe_stadium_transition, frame_texts, combat_button_texts, unread_active_set_badge, combat_hud_visible, combat_caption_signature, text_constraints, static_thumbnail, same_static_page
from pcrscript.tasks.strategy_party_pool import boss_parties, next_boss_party
from pcrscript.tasks.strategy_trial import TrialFormation
from pcrscript.tasks.event_strategy import CharacterStatus, EventParty, MemberRequirement
from pcrscript.tasks.task_abyss import AbyssPush, source_for_stage
from pcrscript.tasks.abyss_party import AbyssFormation
from pcrscript.tasks.task_dungeon import DungeonFirstClear
from pcrscript.game_ui.abyss import AbyssStage


def complete_party():
    members = [empty_member('角色'+str(i)) for i in range(5)]
    for member in members:
        for key, value in dict(level=100, rank=10, stars=5, unique=True, unique2=False,
                               skill_level=100, instant=True).items():
            member[key].add(value, Evidence('https://example.com/synthetic', method='synthetic'))
    return finalize(dict(source='https://example.com/synthetic', scope=dict(element='fire', stage='4-1', chapters=[4,4]),
                         scope_verified=True, region='cn', target_region='cn', members=members,
                         auto=dict(value=True,evidence=[dict(method='synthetic')],conflicts=[])))


class VideoStrategyTests(TestCase):
    def test_event_records_continuous_phase_without_relabeling_start(self):
        with TemporaryDirectory() as folder:
            members = [dict(name=f'角色{i}',rectangle=[100+120*i,405,96,96],score=.99) for i in range(5)]
            source = dict(bvid='BVSYNTHETIC',url='https://example.com/guide',title='国服合成活动SP',
                          pages=[dict(cid=1,part='SP',duration=4)])
            index = SimpleNamespace(names=[m['name'] for m in members],matrix=np.ones((5,1728),np.float32))
            capture = Mock()
            capture.read.side_effect = [(True,np.full((720,1280,3),v,np.uint8)) for v in (40,80,120)]
            with patch('pcrscript.tasks.strategy_video.cv.VideoCapture',return_value=capture), \
                 patch('pcrscript.tasks.strategy_video.sample_seconds',return_value=[1,2,3]), \
                 patch('pcrscript.tasks.strategy_video.frame_texts',side_effect=[
                     [GuideText('阶段1',1,(390,10,60,25))], [GuideText('阶段2',1,(390,10,60,25))],
                     [GuideText('阶段2',1,(390,10,60,25))]]), \
                 patch('pcrscript.tasks.strategy_video.battle_rectangles',return_value=[m['rectangle'] for m in members]), \
                 patch('pcrscript.tasks.strategy_video.combat_team',return_value=members), \
                 patch('pcrscript.tasks.strategy_video.formation_fields',return_value=[]), \
                 patch('pcrscript.tasks.strategy_video.combat_button_texts',return_value=([],[])), \
                 patch('pcrscript.tasks.strategy_video.combat_set',return_value=True), \
                 patch('pcrscript.tasks.strategy_video.combat_auto',return_value=True):
                report = parse_video_source(source,dict(task_type='event',area='合成活动',difficulty='special',
                    mode=2,parsed_dir=folder),index,api=Mock(),ocr=Mock(),
                    media_fetcher=lambda *a,**k:(Path(folder)/'synthetic.avi',dict(duration=4)))
            self.assertEqual([p['scope']['mode'] for p in report['parties']],[1])
            self.assertEqual(event_trial_parties(report,'合成活动','special',2,require_settings=True),[])
            trials = event_trial_parties(report,'合成活动','special',2,require_settings=True,allow_phase_continuation=True)
            self.assertEqual(len(trials),1)
            self.assertIn('起始TP',trials[0].assumptions[-1])
            self.assertEqual(trials[0].max_attempts,3)
            party = report['parties'][0]
            for field,value in [('phase_coverage',party['phase_coverage'][:2]), ('region','unknown'),
                                ('manual_actions',[{'text':'手动操作'}]), ('global_requirements',[{'text':'未知要求'}])]:
                rejected = dict(party,**{field:value})
                self.assertEqual(event_trial_parties(dict(parties=[rejected]),'合成活动','special',2,
                    allow_phase_continuation=True),[])
            self.assertEqual(event_trial_parties(report,'合成活动','special_plus',2,allow_phase_continuation=True),[])

    def test_stadium_letterbox_projects_ocr_into_active_view(self):
        text = GuideText('合成标记',1,(719,522,102,115))
        projected = texts_in_view([text],1280,128,1024,
                                  raw_height=640,crop_top=32,crop_height=576)
        self.assertEqual(projected[0].rectangle,(554,405,96,96))

    def test_stadium_letterboxed_combat_writes_original_frame_identity_evidence(self):
        with TemporaryDirectory() as folder:
            members = [dict(name=f'合成角色{i}',rectangle=[554+120*i,405,96,96],score=.99) for i in range(2)]
            source = dict(bvid='BVSYNTHETIC',url='https://example.com/synthetic',
                          title='国服斗技场',pages=[dict(cid=1,part='R1',duration=4)])
            index = SimpleNamespace(names=[m['name'] for m in members],matrix=np.ones((2,1728),np.float32))
            frames = []
            for value in (40,80):
                raw = np.zeros((640,1280,3),np.uint8)
                raw[32:608] = value
                frames.append((True,raw))
            capture = Mock()
            capture.read.side_effect = frames
            with patch('pcrscript.tasks.strategy_video.cv.VideoCapture',return_value=capture), \
                 patch('pcrscript.tasks.strategy_video.sample_seconds',return_value=[1,2]), \
                 patch('pcrscript.tasks.strategy_video.frame_texts',return_value=[]), \
                 patch('pcrscript.tasks.strategy_video.battle_rectangles',return_value=[m['rectangle'] for m in members]), \
                 patch('pcrscript.tasks.strategy_video.combat_team',return_value=members), \
                 patch('pcrscript.tasks.strategy_video.formation_fields',return_value=[]):
                report = parse_video_source(source,dict(task_type='stadium',stage='1',parsed_dir=folder),index,
                    api=Mock(),ocr=Mock(),media_fetcher=lambda *a,**k:(Path(folder)/'synthetic.avi',dict(duration=4)))
            self.assertEqual(len(report['parties']),1)
            evidence = report['parties'][0]['identity_evidence'][0]
            self.assertEqual(evidence['rectangle'],[719,522,102,115])

    def test_stadium_letterbox_preserves_game_slot_geometry(self):
        from pcrscript.game_ui.guide_vision import stadium_video_frame
        game = np.full((576,1024,3),190,np.uint8)
        cv.rectangle(game,(70,440),(150,530),(10,140,220),-1)
        raw = np.zeros((640,1280,3),np.uint8)
        raw[32:608] = 190
        raw[32:608,128:1152] = game
        # A corner watermark does not alter the central border measurement.
        raw[15:28,1160:1220] = 255
        actual, wide = stadium_video_frame(raw)
        self.assertTrue(wide)
        np.testing.assert_array_equal(actual,cv.resize(game,(960,540)))

    def test_stadium_formation_anchors_calibrate_unequally_scaled_viewport(self):
        from pcrscript.game_ui.guide_vision import (GuideText, STADIUM_FORMATION_ANCHORS,
            stadium_formation_viewport, viewport_error, viewport_frame)
        def texts(sx, ox, sy, oy, skip=()):
            return [GuideText(label, .99, (round(x*sx+ox-20), round(y*sy+oy-10), 40, 20))
                    for label,(x,y) in STADIUM_FORMATION_ANCHORS.items() if label not in skip]
        observed = texts(1.042, 139, 1.167, 28)
        view = stadium_formation_viewport(observed)
        np.testing.assert_allclose(view, (1.042, 139, 1.167, 28), atol=.02*139)
        self.assertGreater(viewport_error(observed, (4/3, 0, 4/3, 0)), 8)
        self.assertLessEqual(viewport_error(texts(4/3, 0, 4/3, 0), (4/3, 0, 4/3, 0)), 1)
        # Too few anchors, or anchors that disagree on one map, never calibrate.
        self.assertIsNone(stadium_formation_viewport(texts(1.042, 139, 1.167, 28, skip=('取消','战斗开始'))))
        moved = observed[:-1]+[GuideText('战斗开始', .99, (900, 300, 40, 20))]
        self.assertIsNone(stadium_formation_viewport(moved))
        game = np.full((540,960,3),190,np.uint8)
        cv.rectangle(game,(50,405),(146,501),(10,140,220),-1)
        frame = cv.warpAffine(game, np.float32([[1.042,0,139],[0,1.167,28]]), (1280,720))
        actual = viewport_frame(frame, (1.042, 139, 1.167, 28))
        self.assertLess(float(np.mean(np.abs(actual[410:495,55:140].astype(int)-game[410:495,55:140]))), 2)

    def test_stadium_round_badge_rereads_only_confirmed_detail_digits(self):
        from pcrscript.tasks.strategy_video import stadium_round_badge
        from pcrscript.game_ui.guide_vision import GuideText
        frame = np.zeros((720,1280,3),np.uint8)
        page = [GuideText('编组详情',1,(185,73,110,35)),GuideText('挑战目标',.98,(248,392,73,25))]
        badge = GuideText('厨合18',.9,(320,76,70,28))
        def reread(text, score):
            return patch('pcrscript.tasks.strategy_video.read_text',
                         return_value=[GuideText(text,score,(0,0,10,10))])
        with reread('18',.99):
            self.assertEqual(stadium_round_badge(frame,page+[badge],Mock())[-1].text,'回合18')
            # Without the confirmed detail page nothing is rewritten.
            self.assertEqual(stadium_round_badge(frame,page[:1]+[badge],Mock())[-1].text,'厨合18')
            far = GuideText('回合18',.8,(320,300,70,28))
            self.assertEqual(stadium_round_badge(frame,page+[far],Mock())[-1].score,.8)
        for text, score in (('16',.99),('18',.9)):
            with reread(text,score):
                self.assertEqual(stadium_round_badge(frame,page+[badge],Mock())[-1].text,'厨合18')

    def test_stadium_dark_and_asymmetric_scenes_keep_existing_viewport(self):
        from pcrscript.game_ui.guide_vision import stadium_video_frame
        for black in (True,False):
            raw = np.zeros((640,1280,3),np.uint8)
            if not black:
                raw[32:] = 180
            actual,_ = stadium_video_frame(raw)
            expected = cv.resize(raw[:,71:1209],(960,540))
            np.testing.assert_array_equal(actual,expected)

    def test_stadium_r_parts_and_ranges_only_select_the_requested_round(self):
        source = dict(title='国服斗技场',pages=[dict(cid=i+1,part=title)
            for i,title in enumerate(('R1-15','R11b','R16','R17','R18'))])
        self.assertEqual([p['part'] for p in choose_pages(source,dict(task_type='stadium',stage='10'))],['R1-15'])
        self.assertEqual([p['part'] for p in choose_pages(source,dict(task_type='stadium',stage='17'))],['R17'])

    def test_stadium_round_collection_part_is_not_a_rank_gear_requirement(self):
        for title, blocked in (('R1-15',False),('R38-4',True),('R1-6',True)):
            with self.subTest(title=title), TemporaryDirectory() as folder:
                source = dict(bvid='BVSYNTHETIC',url='https://example.com/synthetic',
                    title='公主连结 国服 合成斗技场',pages=[dict(cid=1,part=title,duration=1)])
                def unavailable(*args,**kwargs):
                    raise RuntimeError('synthetic unavailable media')
                result = parse_video_source(source,dict(task_type='stadium',stage='10',
                    parsed_dir=folder),SimpleNamespace(names=[],matrix=np.empty((0,1728),np.float32)),api=Mock(),ocr=Mock(),
                    media_fetcher=unavailable)
                requirements = [r for r in result['global_requirements']
                                if r['evidence']['method']=='part_requirements']
                self.assertEqual(bool(requirements),blocked)
                self.assertEqual(result['parties'],[])

    def test_dense_stadium_budget_still_probes_brief_transition(self):
        samples = sample_seconds(437, 600, periodic=True)
        before = list(samples)
        detail = samples[120]
        probe_stadium_transition(samples, detail, 437)
        self.assertEqual(samples[121:124], [detail+.5, detail+1, detail+1.5])
        self.assertEqual(samples[130:], before[130:])
        self.assertEqual(len(samples), 600)
        self.assertEqual(samples, sorted(set(samples)))

    def test_loading_comic_body_is_not_a_creator_requirement(self):
        image = np.zeros((720, 1280, 3), np.uint8)
        image[65:525, 345:955] = 210
        image[125:495, 395:885] = (90, 110, 150)
        labels = [GuideText('加载中...', .99, (1030, 640, 180, 35)),
                  GuideText('需要借用力量', .99, (840, 170, 30, 220)),
                  GuideText('需要借用角色', .99, (25, 200, 200, 25)),
                  GuideText('必须手动', .99, (30, 560, 150, 25))]
        proof = Evidence('https://example.com/synthetic', method='video_ocr')
        self.assertEqual([r['text'] for r in text_constraints(labels, proof, frame=image)[1]],
                         ['需要借用角色', '必须手动'])
        labels[0] = GuideText('加载...', .99, labels[0].rectangle)
        self.assertEqual(len(text_constraints(labels, proof, frame=image)[1]), 2)
        # Missing loading label or an ordinary bright page cannot hide advice.
        self.assertEqual(len(text_constraints(labels[1:], proof, frame=image)[1]), 3)
        image[:] = 210
        self.assertEqual(len(text_constraints(labels, proof, frame=image)[1]), 3)

    def test_whole_frame_ocr_missing_active_set_requests_local_read_without_inventing_a_switch(self):
        image = np.zeros((540,960,3),np.uint8)
        box = (190,392,100,100)
        image[378:417,267:321] = (255,220,0)
        self.assertTrue(unread_active_set_badge(image, [box], []))
        labels = [GuideText('立即',.99,(277,382,27,15)), GuideText('发动',.99,(277,397,27,15))]
        self.assertFalse(unread_active_set_badge(image, [box], labels))
        uncertain = [GuideText(t.text,.94,t.rectangle) for t in labels]
        self.assertTrue(unread_active_set_badge(image, [box], uncertain))
        self.assertIsNone(combat_set(image, {'rectangle':box}, []))
        # A grey or occluded badge supplies no on/off evidence and no color fallback.
        image[378:417,267:321] = (180,180,180)
        self.assertFalse(unread_active_set_badge(image, [box], []))

    def test_fixed_hud_switch_status_does_not_discard_creator_operations(self):
        proof = Evidence('https://example.com/synthetic', method='video_ocr')
        label = '连结爆发立即发动开启'
        for character in ('爆', '螺', '煤'):
            self.assertEqual(text_constraints([GuideText(label.replace('爆', character), .99, (1080, 70, 180, 20))],
                             proof, unparsed_settings=True), ([], []))
        self.assertEqual(text_constraints([GuideText('连热爆发立即发动开启', .99, (1100, 68, 105, 23))],
                         proof, unparsed_settings=True), ([], []))
        for text, rectangle in ((label, (10, 170, 200, 20)),
                                (label.replace('爆', '煤'), (10, 170, 200, 20)),
                                ('连结爆发立即发动关闭', (1080, 70, 180, 20)),
                                ('需手动连结爆发立即发动开启', (1080, 70, 180, 20))):
            with self.subTest(text=text, rectangle=rectangle):
                self.assertTrue(text_constraints([GuideText(text, .99, rectangle)],
                                proof, unparsed_settings=True)[1])

        # Compact timestamps and O/X orders still describe a manual axis.
        for text in ('104角色XXOOO', '001角色OXOOO', '1:04角色全SET',
                     'Boss1 OXOOO开自动，0:40 全SET', 'Boss1 OXOOO开自动,104角色XXOOO',
                     'Boss1 OXOOO开自动；Boss1 0:40全SET'):
            self.assertTrue(text_constraints([GuideText(text, .99, (10, 170, 200, 20))],
                            proof, unparsed_settings=True)[1])

    def test_event_starting_mode_caption_can_coexist_with_later_hud_phase(self):
        labels = [GuideText('SP模式1', 1, (10, 180, 150, 25)),
                  GuideText('阶段2', 1, (60, 50, 100, 25))]
        self.assertEqual(observed_scope(labels, {'part': 'SP模式1'}, 'event'),
                         ({'difficulty': 'special', 'mode': 1}, True))
        self.assertEqual(observed_scope(labels, {'part': 'SP模式3'}, 'event'),
                         ({'conflict': True}, False))

    def test_event_cross_phase_settings_remain_in_starting_challenge(self):
        for kind in ('event', 'revival'):
            for part in ('SP模式1', 'SP'):
                for changed in (None, 'auto', 'instant'):
                    with self.subTest(kind=kind, part=part, changed=changed), TemporaryDirectory() as folder:
                        boxes = [(190+i*120, 390, 100, 100) for i in range(5)]
                        members = [dict(name=f'角色{i}', rectangle=list(box), score=.99)
                                   for i, box in enumerate(boxes)]
                        fields = [GuideText(m['name']+':5星Lv100Rank10技能100专武1有专武2无',
                                            1, (0, 150+i*30, 500, 20)) for i, m in enumerate(members)]
                        texts = [fields+[GuideText(f'阶段{phase}', 1, (60, 50, 100, 25))]
                                 for phase in (1, 1, 2, 2)]
                        capture = Mock()
                        capture.read.side_effect = [(True, np.full((540,960,3), value, np.uint8))
                                                    for value in (30, 50, 70, 90)]
                        source = dict(bvid='BVSYNTHETIC', url='https://example.com/synthetic',
                            title='公主连结 国服 合成活动', pages=[dict(cid=1, part=part, duration=4)])
                        index = SimpleNamespace(names=[m['name'] for m in members], matrix=np.ones((5,1728),np.float32))
                        auto = [True, True, changed != 'auto', changed != 'auto']
                        sets = [True]*10+[changed != 'instant']*10
                        with patch('pcrscript.tasks.strategy_video.cv.VideoCapture', return_value=capture), \
                             patch('pcrscript.tasks.strategy_video.sample_seconds', return_value=[.5,1.5,2.5,3.5]), \
                             patch('pcrscript.tasks.strategy_video.COMBAT_AUDIT_SECONDS', 0), \
                             patch('pcrscript.tasks.strategy_video.frame_texts', side_effect=texts), \
                             patch('pcrscript.tasks.strategy_video.battle_rectangles', return_value=boxes), \
                             patch('pcrscript.tasks.strategy_video.combat_team', return_value=members), \
                             patch('pcrscript.tasks.strategy_video.combat_auto', side_effect=auto) as read_auto, \
                             patch('pcrscript.tasks.strategy_video.combat_set', side_effect=sets) as read_set:
                            report = parse_video_source(source, dict(task_type=kind, area='合成活动',
                                difficulty='special', mode=1, parsed_dir=folder), index, api=Mock(), ocr=Mock(),
                                media_fetcher=lambda *a, **k: (Path(folder)/'synthetic.avi', dict(duration=4)))
                        self.assertEqual(read_auto.call_count, 4)
                        self.assertEqual(read_set.call_count, 20)
                        self.assertEqual(len(report['parties']), 1)
                        party = report['parties'][0]
                        self.assertEqual(party['scope']['mode'], 1)
                        self.assertEqual(len(party['frames']), 4)
                        expected = 0 if changed else 1
                        self.assertEqual(len(event_parties(report, '合成活动', 'special', 1)), expected)
                        self.assertEqual(len(event_trial_parties(report, '合成活动', 'special', 1,
                                                                require_settings=True)), expected)
                        if changed:
                            fact = party['auto'] if changed == 'auto' else party['members'][0]['instant']
                            self.assertTrue(fact['conflicts'])
                        self.assertEqual(event_trial_parties(report, '合成活动', 'special', 2,
                                                            require_settings=True), [])

    def test_event_retry_scope_requires_phase_remaining_count_and_retry_button(self):
        labels = [GuideText('阶段2',1,(80,55,90,25)),
                  GuideText('【剩余挑战次数9/10】',1,(200,55,210,25)),
                  GuideText('再次挑战',1,(840,610,150,35))]
        self.assertEqual(observed_scope(labels,dict(part='EX'),'event'),
                         (dict(difficulty='special_plus',mode=2),True))
        for missing in range(3):
            self.assertFalse(observed_scope(labels[:missing]+labels[missing+1:],dict(part='EX'),'event')[1])
        self.assertEqual(observed_scope(labels,dict(part='SP模式1'),'event'),({'conflict':True},False))

    def test_event_record_requires_mode_heading_and_five_verified_portraits(self):
        from pcrscript.tasks.strategy_video import event_record_rows
        with TemporaryDirectory() as directory:
            index = AvatarIndex(directory, load_existing=False)
            image = np.zeros((720,1280,3),dtype=np.uint8)
            names = [f'合成角色{i}' for i in range(5)]
            for i,name in enumerate(names):
                x,y,w,h = 602+108*i,230,96,96
                patch = np.random.default_rng(i+101).integers(0,256,(48,62,3),dtype=np.uint8)
                image[y+round(h*.23):y+round(h*.73), x+round(w*.18):x+round(w*.82)] = patch
                index.add(name,patch,persist=False)
            labels = [GuideText('特别战斗+战斗记录',1,(500,40,280,30)),
                      GuideText('MODE3',1,(120,225,90,30)),GuideText('挑战第2次',1,(260,225,140,30))]
            rows=event_record_rows(image,labels,index)
            self.assertEqual([(r['mode'],[m['name'] for m in r['members']]) for r in rows],[(3,names)])
            self.assertEqual(event_record_rows(image,labels[1:],index),[])
            image[230:326,1034:1130]=0
            self.assertEqual(event_record_rows(image,labels,index),[])

    def test_event_difficulty_filters_parts_without_inventing_mode(self):
        source=dict(title='公主连结 合成活动',pages=[dict(cid=1,part='Sce'),
            dict(cid=2,part='SP全SET一刀'),dict(cid=3,part='SP+全SET两刀')])
        options=dict(task_type='event',difficulty='special',mode=1,max_pages_per_video=1)
        self.assertEqual([p['cid'] for p in choose_pages(source,options)],[2])
        self.assertEqual([p['cid'] for p in choose_pages(source,dict(options,difficulty='special_plus'))],[3])
        self.assertFalse(observed_scope([], source['pages'][1], 'event')[1])
        scope, verified=observed_scope([GuideText('阶段1',1,(60,80,100,25))],source['pages'][1],'event')
        self.assertTrue(verified)
        self.assertEqual(scope,dict(difficulty='special',mode=1))

    def test_event_skips_explicit_noncombat_parts_but_keeps_notes(self):
        pages = [dict(cid=1, part='sp'), dict(cid=2, part='sp+'),
                 dict(cid=3, part='抽大蜘蛛'), dict(cid=4, part='第6话 后续'),
                 dict(cid=5, part='前言'), dict(cid=6, part='抽卡角色培养要求'),
                 dict(cid=7, part='抽卡阵容SP打法说明')]
        selected = choose_pages(dict(title='合成活动', pages=pages),
            dict(task_type='event', difficulty='special', mode=1, max_pages_per_video=8))
        self.assertEqual({p['cid'] for p in selected}, {1,5,6,7})
        source = dict(title='合成活动SP/EX', pages=[dict(cid=1,part='SP auto作业'),
            dict(cid=2,part='EX auto作业'),dict(cid=3,part='SC 固定支援'),
            dict(cid=4,part='EX培养要求'),dict(cid=5,part='EXTRA说明')])
        selected = choose_pages(source, dict(task_type='event',difficulty='special',mode=1,max_pages_per_video=8))
        self.assertEqual({p['cid'] for p in selected}, {1,4,5})
        plus = dict(title='合成活动SP+/EX',pages=[dict(cid=1,part='SP+ auto作业'),
            dict(cid=2,part='EX auto作业'),dict(cid=3,part='SC 固定支援')])
        self.assertEqual([p['cid'] for p in choose_pages(plus,
            dict(task_type='event',difficulty='special_plus',mode=1,max_pages_per_video=8))],[1])

    def test_guild_advert_does_not_override_video_server(self):
        from pcrscript.tasks.strategy_video import declared_region
        self.assertEqual(declared_region('日服公会招募 国服公会招募'), 'unknown')
        self.assertEqual(declared_region('公主连结国服活动攻略 日服公会招募'), 'cn')
        self.assertEqual(declared_region('国服及日服活动攻略'), 'conflict')

    def test_source_trial_requires_known_settings_and_no_unsupported_actions(self):
        from copy import deepcopy
        party = complete_party()
        party['scope'] = dict(area='合成活动', difficulty='special', mode=1)
        party['members'][0]['rank']['value'] = None
        def candidates(p):
            return event_trial_parties(dict(parties=[p]), '合成活动', 'special', 1, require_settings=True)
        self.assertEqual(len(candidates(party)), 1)
        for key, value in [('region', 'unknown'), ('manual_actions', [{'text':'手动'}]),
                           ('global_requirements', [{'text':'未核验要求'}])]:
            self.assertEqual(candidates(dict(party, **{key:value})), [])
        changed = deepcopy(party)
        changed['members'][0]['instant']['value'] = None
        self.assertEqual(candidates(changed), [])
        changed = deepcopy(party)
        changed['auto']['conflicts'] = [{'value':False}]
        self.assertEqual(candidates(changed), [])
        changed = deepcopy(party)
        changed['auto']['value'] = False
        self.assertFalse(candidates(changed)[0].auto)

    def test_source_only_trial_pool_does_not_substitute_members(self):
        party = complete_party()
        party['scope'] = dict(area='合成活动', difficulty='special', mode=1)
        party['members'][0]['rank']['value'] = None
        with patch('pcrscript.tasks.strategy_party_pool.acquire_strategies', return_value=dict(parties=[party])), \
             patch('pcrscript.tasks.strategy_party_pool.alternatives') as variants:
            found, _ = boss_parties(dict(allow_party_variants=False, require_source_settings=True),
                kind='event', area='合成活动', difficulty='special', mode=1, default_path='unused.yml')
        self.assertEqual(len(found), 1)
        self.assertEqual([m.name for m in found[0].members], [m['name'] for m in party['members']])
        variants.assert_not_called()

    def test_decorated_element_part_selects_exact_abyss_stage(self):
        source=dict(title='公主连结 5属性深域4~5图自动作业合集',pages=[
            dict(cid=1,part='个人公主骑士练度参考'),
            dict(cid=2,part='火4图'),
            dict(cid=3,part='【风】5-6'),
            dict(cid=4,part='【火】5-6'),
            dict(cid=5,part='【水】5-6')])
        options=task_source_options('abyss',dict(search_effort='high'),stage=AbyssStage('fire',5,6))
        self.assertEqual([p['cid'] for p in choose_pages(source,options)],[1,4])

    def test_stage_part_with_training_note_is_decoded_once(self):
        source=dict(title='暗深域4-6',pages=[dict(cid=7,part='暗4-6 练度参考',duration=80)])
        options=dict(task_type='abyss',stage='4-6',element='dark')
        self.assertEqual([p['cid'] for p in choose_pages(source,options)],[7])

    def test_high_abyss_effort_expands_bounded_source_budget(self):
        stage=AbyssStage('water',4,6)
        normal=task_source_options('abyss',dict(sources=dict(max_videos=4)),stage=stage)
        high=task_source_options('abyss',dict(search_effort='high',
            sources=dict(max_videos=4,max_video_seconds=240)),stage=stage)
        self.assertEqual(normal['max_videos'],4)
        self.assertEqual(high['max_videos'],12)
        self.assertEqual(high['max_video_seconds'],600)
        self.assertEqual(high['max_pages_per_video'],8)
        self.assertEqual(high['max_frames_per_page'],96)
        self.assertEqual(high['max_download_seconds'],420)
        self.assertEqual(high['parse_timeout'],3600)
        self.assertTrue(high['skip_manual_media'])
        self.assertTrue(high['skip_long_media'])
        with self.assertRaisesRegex(ValueError,'sources.max_videos'):
            task_source_options('abyss',dict(search_effort='high',
                sources=dict(max_videos='4')),stage=stage)

    def test_single_domain_collection_keeps_unscoped_overview_for_frame_verification(self):
        source=dict(title='米洛克1-5层参考作业',pages=[
            dict(cid=1,part='参考作业'),dict(cid=2,part='米洛克4层通关记录'),
            dict(cid=3,part='米洛克5层通关记录')])
        options=dict(task_type='recollection',area='米洛克的领域',stage=1)
        self.assertEqual([p['cid'] for p in choose_pages(source,options)],[1])
        self.assertEqual(choose_pages(dict(source,title='米洛克2-5层参考作业'),options),[])
        self.assertEqual(choose_pages(dict(source,title='米洛克/泽恩1-5层合集'),options),[])

    def test_combat_row_verifies_inferred_cards_with_connected_set_bubbles(self):
        image=np.zeros((540,960,3),np.uint8)
        cyan=(255,200,0)
        for i in range(5):
            x=190+119*i
            cv.rectangle(image,(x,390),(x+99,489),cyan,-1 if i in (1,4) else 4)
            if i in (1,4):
                cv.rectangle(image,(x+70,380),(x+116,410),cyan,-1)
        self.assertEqual(len(battle_rectangles(image)),5)
        cv.rectangle(image,(662,376),(785,495),(0,0,0),-1)
        self.assertEqual(battle_rectangles(image),[])

    def test_combat_bottom_stripes_recover_several_merged_card_bodies(self):
        image=np.full((540,960,3),245,np.uint8)
        cyan=(255,200,0)
        for i in range(5):
            x,y=194+120*i,394
            cv.rectangle(image,(x,y),(x+94,y+94),cyan,5)
            cv.circle(image,(x+96,y-1),15,cyan,-1)
            if i<4:
                image[y+30:y+36,x+88:x+100]=245
        boxes=battle_rectangles(image)
        self.assertEqual(len(boxes),5)
        self.assertTrue(all(abs(x+w/2-(241+120*i))<8 for i,(x,y,w,h) in enumerate(boxes)))
        bars=np.full_like(image,245)
        for i in range(5):
            cv.rectangle(bars,(194+120*i,483),(288+120*i,489),cyan,-1)
        self.assertEqual(battle_rectangles(bars),[])
        image[370:495,550:670]=245
        self.assertEqual(battle_rectangles(image),[])

    def test_vertical_combat_card_borders_are_recognized(self):
        image=np.zeros((540,960,3),np.uint8)
        for i in range(5):
            x=258+93*i
            cv.rectangle(image,(x,377),(x+70,460),(255,200,0),4)
        self.assertEqual(len(battle_rectangles(image)),5)

    def test_compressed_card_widths_do_not_accumulate_spacing_error(self):
        image=np.zeros((540,960,3),np.uint8)
        for i,(x,w) in enumerate([(196,97),(317,87),(437,90),(556,90),(677,89)]):
            cv.rectangle(image,(x,396),(x+w,485),(255,200,0),-1 if i==2 else 4)
            if i==2:
                cv.rectangle(image,(x+70,379),(x+116,410),(255,200,0),-1)
        boxes=battle_rectangles(image)
        self.assertEqual(len(boxes),5)
        self.assertTrue(all(abs((x+w/2)-(244+120*i))<8 for i,(x,y,w,h) in enumerate(boxes)))

    def test_codec_gaps_in_five_cyan_cards_do_not_invent_a_missing_border(self):
        image=np.full((540,960,3),245,np.uint8)
        for i in range(5):
            x,y,w,h=196+120*i,398,86,86
            cv.rectangle(image,(x,y),(x+w,y+h),(255,200,0),4)
            cv.circle(image,(x+w-4,y+4),15,(255,200,0),-1)
            image[y+30:y+32,x-3:x+w+4]=245
        boxes=battle_rectangles(image)
        self.assertEqual(len(boxes),5)
        self.assertTrue(all(abs(x+w/2-(239+120*i))<8 for i,(x,y,w,h) in enumerate(boxes)))
        image[370:495,552:666]=245
        self.assertEqual(battle_rectangles(image),[])

    def test_ub_orange_cards_need_real_borders_between_cyan_anchors(self):
        image = np.full((540,960,3),245,np.uint8)
        for i in range(5):
            color = (255,200,0) if i % 2 == 0 else (0,180,255)
            cv.rectangle(image,(197+120*i,397),(285+120*i,485),color,4)
        self.assertEqual(len(battle_rectangles(image,relaxed=True)),5)
        image[390:495,550:666] = 245
        self.assertEqual(battle_rectangles(image,relaxed=True),[])

    def test_combat_button_regions_use_recognition_without_text_detection(self):
        frame=np.zeros((720,1280,3),np.uint8)
        small=np.zeros((540,960,3),np.uint8)
        boxes=[(258+93*i,377,71,84) for i in range(5)]
        for x,y,w,h in boxes:
            small[y-10:y+20,x+55:x+92]=(255,200,0)
        frame[505:550,1110:1175]=(255,200,0)
        recognized=[SimpleNamespace(txts=(text,),scores=(.99,))
                    for _ in boxes for text in ('立即','发动')]
        recognized.append(SimpleNamespace(txts=('自动',),scores=(.99,)))
        ocr=Mock(side_effect=recognized)
        sets,autos=combat_button_texts(frame,small,boxes,ocr,1280,0,1280)
        self.assertEqual(len(sets),5)
        self.assertTrue(all(combat_set(small,{'rectangle':box},sets) for box in boxes))
        self.assertTrue(combat_auto(frame,autos))
        self.assertEqual(ocr.call_count,11)
        self.assertTrue(all(call.kwargs['use_det'] is False for call in ocr.call_args_list))

    def test_combat_hud_bridge_requires_visible_cyan_area(self):
        image=np.zeros((540,960,3),np.uint8)
        self.assertFalse(combat_hud_visible(image))
        image[380:480,250:750]=(255,200,0)
        self.assertTrue(combat_hud_visible(image))

    def test_colored_guide_caption_triggers_audit_candidate(self):
        frame=np.zeros((720,1280,3),np.uint8)
        self.assertFalse(combat_caption_signature(frame))
        for i in range(5):
            cv.rectangle(frame,(120+55*i,170),(145+55*i,205),(0,220,255),-1)
        self.assertTrue(combat_caption_signature(frame))

    def test_periodic_sampling_covers_later_short_rounds_within_frame_budget(self):
        samples = sample_seconds(437, 300, periodic=True)
        self.assertLessEqual(len(samples), 300)
        self.assertLess(sum(s < 60 for s in samples), 50)
        self.assertLess(max(b-a for a, b in zip(samples, samples[1:])), 2)
        self.assertGreater(samples[-1], 435)
        self.assertEqual(len(sample_seconds(437, 1, periodic=True)), 1)
        self.assertTrue(all(s < 2 for s in sample_seconds(2, 300, periodic=True)))
        full_rounds = sample_seconds(437, 600, periodic=True)
        self.assertLessEqual(len(full_rounds), 600)
        self.assertLess(max(b-a for a, b in zip(full_rounds[2:], full_rounds[3:])), 1)

    def test_round_probes_keep_budget_and_cover_short_formation_then_combat(self):
        samples = sample_seconds(437, 300, periodic=True)
        original_count = len(samples)
        detail_time = samples[41]
        probe_stadium_transition(samples, detail_time, 437)
        self.assertEqual(len(samples), original_count)
        self.assertEqual(samples, sorted(set(samples)))
        self.assertIn(detail_time+1, samples)
        self.assertIn(detail_time+4, samples)
        # No extra or out-of-range samples at a video's end.
        before = list(samples)
        probe_stadium_transition(samples, samples[-2], 437)
        self.assertEqual(len(samples), len(before))
        self.assertLess(samples[-1], 437)

    def test_wide_video_samples_brief_formation_and_equipment_screens(self):
        samples = sample_seconds(96, 50, wide=True)
        self.assertIn(2.0, samples)
        self.assertIn(3.5, samples)
        self.assertLessEqual(len(samples), 50)
        self.assertNotIn(2.0, sample_seconds(96, 50))

    def test_long_video_samples_opening_battle_more_densely(self):
        samples = sample_seconds(232, 50)
        self.assertLessEqual(len(samples), 50)
        self.assertGreaterEqual(sum(3 <= s < 60 for s in samples), 24)
        self.assertTrue(any(s > 200 for s in samples))

    def test_static_page_ignores_codec_noise_but_not_a_changed_portrait(self):
        rng = np.random.default_rng(3)
        page = rng.integers(40, 216, (720, 1280, 3), dtype=np.uint8)
        noisy = np.clip(page.astype(np.int16)+rng.integers(-2, 3, page.shape), 0, 255).astype(np.uint8)
        self.assertTrue(same_static_page(static_thumbnail(page), static_thumbnail(noisy)))
        changed = page.copy()
        # One formation-slot-sized card (about 100px at 720p) changed.
        changed[540:640, 500:600] = 255 - changed[540:640, 500:600]
        self.assertFalse(same_static_page(static_thumbnail(page), static_thumbnail(changed)))
        small = page.copy()
        # A short number change on a plain table cell is still a new page.
        small[360:380, 250:290] = 0
        plain = page.copy()
        plain[340:400, 220:320] = 200
        small[340:400, 220:320] = 200
        small[360:380, 250:290] = 20
        self.assertFalse(same_static_page(static_thumbnail(plain), static_thumbnail(small)))

    def test_identical_frame_reuses_ocr_only_with_saved_image(self):
        with TemporaryDirectory() as folder,patch('pcrscript.tasks.strategy_video.read_text',
                return_value=[GuideText('队伍编组',1,(1,2,3,4))]) as read:
            image=Path(folder)/'frame.jpg'
            frame=np.zeros((720,1280,3),np.uint8)
            self.assertEqual(frame_texts(frame,image,Mock())[0].text,'队伍编组')
            self.assertEqual(frame_texts(frame,image,Mock())[0].text,'队伍编组')
            self.assertEqual(read.call_count,1)
            frame[0,0]=255
            frame_texts(frame,image,Mock())
            self.assertEqual(read.call_count,2)
            image.unlink()
            frame_texts(frame,image,Mock())
            self.assertEqual(read.call_count,3)

    def test_wide_combat_projects_set_labels_into_cropped_view(self):
        labels = [GuideText('立即', 1, (413, 514, 33, 17)),
                  GuideText('发动', 1, (413, 528, 34, 23))]
        projected = texts_in_view(labels, 1280, 115, 1049)
        view = np.zeros((540, 960, 3), np.uint8)
        view[382:418, 270:314] = (255, 180, 0)
        self.assertTrue(combat_set(view, {'rectangle': (196, 396, 89, 89)}, projected))
        self.assertIsNone(combat_set(view, {'rectangle': (316, 396, 89, 89)}, projected))

    def test_formation_roster_requires_page_labels_and_five_distinct_portraits(self):
        with TemporaryDirectory() as directory:
            index = AvatarIndex(directory, load_existing=False)
            image = np.zeros((540, 960, 3), dtype=np.uint8)
            expected = [f'合成角色{i}' for i in range(5)]
            for i, name in enumerate(expected):
                box = (96+109*i-48, 405, 96, 96)
                patch = np.random.default_rng(i+1).integers(0, 256, (48, 62, 3), dtype=np.uint8)
                x, y, w, h = box
                image[y+round(h*.23):y+round(h*.73), x+round(w*.18):x+round(w*.82)] = patch
                index.add(name, patch, persist=False)
            labels = [GuideText('队伍编组', .99, (0, 0, 80, 20)),
                      GuideText('当前的成员', .99, (0, 0, 80, 20))]
            self.assertEqual([row['name'] for row in formation_team(image, labels, index)], expected)
            self.assertEqual(formation_team(image, labels[:1], index), [])
            image[427:475, 501:563] = image[427:475, 392:454]
            self.assertEqual(formation_team(image, labels, index), [])

    def test_wide_special_equipment_roster_requires_dialog_and_distinct_portraits(self):
        with TemporaryDirectory() as directory:
            index = AvatarIndex(directory, load_existing=False)
            image = np.zeros((540, 960, 3), dtype=np.uint8)
            expected = [f'合成角色{i}' for i in range(5)]
            boxes = [(round(88+178.5*i), 108, 72, 72) for i in range(5)]
            for i, (name, (x, y, w, h)) in enumerate(zip(expected, boxes)):
                patch = np.random.default_rng(i+51).integers(0, 256, (36, 46, 3), dtype=np.uint8)
                image[y+round(h*.23):y+round(h*.73), x+round(w*.18):x+round(w*.82)] = patch
                index.add(name, patch, persist=False)
            labels = [GuideText('特别装备设定', .99, (0, 0, 80, 20)),
                      GuideText('可变更队伍角色的特别装备。', .99, (0, 0, 160, 20))]
            self.assertEqual([row['name'] for row in wide_special_equipment_team(image, labels, index)], expected)
            self.assertEqual(wide_special_equipment_team(image, labels[:1], index), [])
            x, y, w, h = boxes[-1]
            x0, y0, _, _ = boxes[-2]
            image[y+round(h*.23):y+round(h*.73), x+round(w*.18):x+round(w*.82)] = image[y0+round(h*.23):y0+round(h*.73), x0+round(w*.18):x0+round(w*.82)]
            self.assertEqual(wide_special_equipment_team(image, labels, index), [])

    def test_fields_never_default_and_weapon_stars_are_not_rarity(self):
        self.assertEqual(labeled_fields(''), {})
        self.assertEqual(labeled_fields('专310'), {'unique': True, 'unique_level': 310})
        self.assertEqual(labeled_fields('专武2:5星'), {'unique2': True, 'unique2_stars': 5})
        self.assertEqual(labeled_fields('5星 Lv100 Rank10 技能100 专武1有 专武2无 SET关'),
                         dict(stars=5, level=100, rank=10, skill_level=100, unique=True, unique2=False, instant=False))
        self.assertNotIn('level', labeled_fields('属性等级180'))

    def test_conflict_survives_later_repeated_observations(self):
        member = empty_member('角色')
        for value in (True, False, True):
            member['unique'].add(value, Evidence('synthetic', seconds=float(value)))
        self.assertIsNone(member['unique'].value)
        self.assertEqual(len(member['unique'].conflicts), 3)
        party = complete_party()
        party['members'][0]['unique'] = asdict(member['unique'])
        with self.assertRaises(ValueError): to_event_party(party)

    def test_ready_conversion_preserves_source_and_exact_stage(self):
        party = complete_party()
        self.assertEqual(to_event_party(party).members[0].unique2, False)
        candidate = abyss_candidate(party)
        self.assertIs(source_for_stage([candidate], AbyssStage('fire',4,1),set(),[]), candidate)
        self.assertIsNone(source_for_stage([candidate], AbyssStage('fire',4,2),set(),[]))
        alias=dict(party,members=[dict(party['members'][0],name='涅妃＝涅菈'),*party['members'][1:]])
        self.assertEqual(abyss_candidate(alias)['names'][0],'涅妃=涅菈')
        for key, value in [('global_requirements', [{'text':'属性等级99'}]), ('manual_actions',[{'text':'手动'}]), ('region','jp')]:
            with self.subTest(key=key), self.assertRaises(ValueError): to_event_party(dict(party, **{key:value}))

    def test_exact_incomplete_abyss_roster_only_seeds_authorized_auto_trial(self):
        stage = AbyssStage('fire', 5, 2)
        members=[empty_member('角色'+str(i)) for i in range(5)]
        for member in members:
            member['instant'].add(True,Evidence('https://example.com/5-2',method='video_title_full_set'))
        document = finalize(dict(source='https://example.com/5-2',
            scope=dict(element='fire', stage='5-2', chapters=[5, 5]),
            scope_verified=True, region='unknown', target_region='cn',
            members=members,
            identity_evidence=[dict(name='角色'+str(i), cid=1, seconds=second)
                               for i in range(5) for second in (1.0, 2.0)],
            auto=dict(value=True, evidence=[dict(method='combat_auto_button')], conflicts=[]),
            manual_actions=[], global_requirements=[]))
        candidate = abyss_candidate(document)
        self.assertIsNone(source_for_stage([candidate], stage, set(), []))
        self.assertIs(source_for_stage([candidate], stage, set(), [], allow_local_trials=True), candidate)
        unknown=dict(document,members=[dict(document['members'][0],instant=dict(value=None,evidence=[],conflicts=[])),*document['members'][1:]])
        self.assertIsNone(source_for_stage([abyss_candidate(unknown)],stage,set(),[],allow_local_trials=True))
        self.assertIsNone(source_for_stage([abyss_candidate(dict(document,identity_evidence=[]))],
                                           stage, set(), [], allow_local_trials=True))
        for change in (dict(manual_actions=[{'text':'半自动'}]),
                       dict(global_requirements=[{'text':'属性等级750'}]),
                       dict(scope_verified=False), dict(region='jp'),
                       dict(auto=dict(value=False, evidence=[], conflicts=[]))):
            with self.subTest(change=change):
                rejected = abyss_candidate(dict(document, **change))
                self.assertIsNone(source_for_stage([rejected], stage, set(), [], allow_local_trials=True))

        class TrialStub(AbyssFormation):
            def source_trial(self, stage, source, *, recover=True):
                if not source.get('document'):
                    self.trial_source = source
                    actual = [CharacterStatus(n, 100, 10, 5, True, False, 100, identity_verified=True) for n in source['names']]
                    party = EventParty('synthetic', 'local', [MemberRequirement(a.name, 100, 10, 5, True, False) for a in actual])
                    return party, {'order': source['names'], 'observed': [asdict(a) for a in actual]}
                return super().source_trial(stage, source, recover=recover)

        stub = object.__new__(TrialStub)
        stub.observed = {}
        party, audit = stub.source_trial(stage, candidate)
        self.assertIsNotNone(party)
        self.assertEqual(stub.trial_source['instant'], [True]*5)
        self.assertEqual(audit['build_basis'], 'local_trial_source_roster')
        self.assertFalse(any('SET未知' in a for a in audit['assumptions']))

    def test_part_selection_and_contradictory_stage(self):
        source = dict(title='测试', pages=[dict(cid=1,part='练度要求'),dict(cid=2,part='水4-1'),dict(cid=3,part='火4-1')])
        self.assertEqual([p['cid'] for p in choose_pages(source,dict(task_type='abyss',stage='4-1',element='fire',max_pages_per_video=2))],[1,3])
        self.assertFalse(observed_scope([GuideText('火4-2',1,(0,0,10,10))], source['pages'][2], 'abyss')[1])

    def test_abyss_compilation_pages_require_visible_target_scope(self):
        source = dict(title='公主连结 国服深域1-7图合集', pages=[
            dict(cid=1,part='国服深域1-7图合集'), dict(cid=2,part='风7-10 全自动')])
        options = dict(task_type='abyss',stage='5-1',element='fire')
        self.assertEqual([p['cid'] for p in choose_pages(source,options)],[1])
        self.assertEqual(observed_scope([GuideText('火5-1',.99,(0,0,10,10))],source['pages'][0],'abyss'),
                         (dict(element='fire',stage='5-1',chapters=[5,5]),True))
        self.assertEqual(observed_scope([],source['pages'][0],'abyss'),({},False))
        self.assertEqual(choose_pages(dict(source,title='公主连结 水深域1-7图'),options),[])
        exact=dict(title='公主连结 红焰深域 火5-1至5-10',pages=[dict(cid=3,part='5-1'),dict(cid=4,part='5-2')])
        chosen=choose_pages(exact,options)
        self.assertEqual([p['cid'] for p in chosen],[3])
        self.assertEqual(chosen[0]['original_part'],'5-1')
        cut=dict(exact,pages=[dict(cid=3,part='5-1'),dict(cid=4,part='5-6（改星')])
        cut_options=dict(options,stage='5-6')
        self.assertEqual([p['cid'] for p in choose_pages(cut,cut_options)],[4])
        self.assertEqual(observed_scope([],chosen[0],'abyss'),
                         (dict(element='fire',stage='5-1',chapters=[5,5]),True))
        manual=dict(exact,pages=[dict(cid=5,part='5-1（半自动）')])
        self.assertEqual(choose_pages(manual,options)[0]['original_part'],'5-1（半自动）')

    def test_chapter_range_parts_are_not_mistaken_for_exact_stages(self):
        source=dict(title='公主连结 水深域1-7图作业一图流',pages=[
            dict(cid=1,part='6-7'),dict(cid=2,part='1-5')])
        options=dict(task_type='abyss',element='water',stage='3-6')
        self.assertEqual([p['cid'] for p in choose_pages(source,options)],[2])
        self.assertEqual([p['cid'] for p in choose_pages(source,dict(options,stage='6-7'))],[1])
        self.assertEqual([p['cid'] for p in choose_pages(source,dict(options,stage='1-5'))],[2])
        self.assertEqual(choose_pages(source,dict(options,stage='8-1')),[])
        self.assertEqual(observed_scope([],source['pages'][1],'abyss'),({},False))
        self.assertEqual(observed_scope([GuideText('公主连结简中服水深域1-5图参考作业',1,(0,0,200,25))],
                                        source['pages'][1],'abyss'),({},False))

    def test_event_scope_rejects_other_modes_and_incomplete_build(self):
        collection = dict(cid=99, part='国服合成活动 SP&SP+&EX一队通用作业')
        self.assertEqual(choose_pages(dict(title=collection['part'], pages=[collection]),
            dict(task_type='event', area='合成活动', difficulty='special', mode=1)), [collection])
        self.assertEqual(observed_scope([], collection, 'event'), ({}, False))
        parts = [dict(cid=1, part='【SC】固定支援'), dict(cid=2, part='【SP】一刀'), dict(cid=3, part='【EX】两刀')]
        self.assertEqual(choose_pages(dict(title='合成活动', pages=parts),
            dict(task_type='event', area='合成活动', difficulty='special', mode=1)), [parts[1]])
        aliases = ['合成主标题', '合成副标题W']
        queried = task_source_options('event', dict(sources=dict(aliases=aliases)),
            area='合成主标题合成副标题W', difficulty='special', mode=1)
        self.assertEqual(queried['aliases'], aliases)
        self.assertEqual(queried['area'], '合成主标题合成副标题W')
        self.assertTrue(queried['skip_manual_media'])
        self.assertTrue(queried['skip_long_media'])
        self.assertEqual(queried['minimum_media_quality'], 64)
        from pcrscript.tasks.strategy_sources import source_queries
        self.assertIn('SP 作业', source_queries([queried['area']], '', 'normal', kind='event')[0])
        options = task_source_options('revival', {'source_urls': []},
            area='合成活动', difficulty='special', mode=2)
        self.assertEqual((options['area'], options['difficulty'], options['mode']),
                         ('合成活动', 'special', 2))
        pages = [dict(cid=1, part='特别战斗 模式1'), dict(cid=2, part='特别战斗 模式2'),
                 dict(cid=3, part='高难 模式2')]
        self.assertEqual([p['cid'] for p in choose_pages(dict(title='合成活动', pages=pages),
                         dict(options, max_pages_per_video=2))], [2])
        self.assertFalse(observed_scope([GuideText('特别战斗 模式1', 1, (0,0,10,10))],
            pages[1], 'revival')[1])
        party = complete_party()
        party['scope'] = dict(area='合成活动', difficulty='special', mode=2)
        report = dict(parties=[party])
        self.assertEqual(len(event_parties(report, '合成活动', 'special', 2)), 1)
        self.assertEqual(event_parties(report, '合成活动', 'special', 1), [])
        party['members'][0]['unique']['value'] = None
        self.assertEqual(event_parties(report, '合成活动', 'special', 2), [])
        trials = event_trial_parties(report, '合成活动', 'special', 2)
        self.assertEqual(len(trials), 1)
        self.assertEqual(trials[0].build_basis, 'local_trial')
        self.assertEqual(trials[0].max_attempts, 1)
        self.assertEqual(event_trial_parties(report, '合成活动', 'special', 1), [])
        formation = object.__new__(TrialFormation)
        formation.use_current_build = True
        self.assertEqual(formation.member_readiness(trials[0].members[0],
            CharacterStatus(trials[0].members[0].name, identity_verified=True)), [])
        self.assertTrue(formation.member_readiness(trials[0].members[0],
            CharacterStatus('别的角色', identity_verified=False)))

    def test_boss_pool_searches_by_default_and_local_requires_opt_in(self):
        party = complete_party()
        party['scope'] = dict(area='合成活动', difficulty='special', mode=2)
        with patch('pcrscript.tasks.strategy_party_pool.load_parties', return_value=[to_event_party(party)]) as local, \
             patch('pcrscript.tasks.strategy_party_pool.acquire_strategies', return_value=dict(parties=[party])) as acquire:
            found, report = boss_parties({'discover_sources': False, 'use_local_teams': True}, kind='revival', area='合成活动', difficulty='special',
                mode=2, default_path='unused.yml')
            self.assertEqual(len(found), 1)
            self.assertIsNone(report)
            acquire.assert_not_called()
            attempts = {(2, found[0].name): found[0].max_attempts}
            self.assertIsNone(next_boss_party(found, attempts, 2))
            found, report = boss_parties({}, kind='revival', area='合成活动', difficulty='special',
                mode=2, default_path='unused.yml')
            self.assertGreaterEqual(len(found), 2)
            self.assertEqual(found[0].build_basis, 'source')
            self.assertEqual(found[1].build_basis, 'local_trial')
            self.assertIsNotNone(report)
            acquire.assert_called_once()
            accept = acquire.call_args.kwargs['accept']
            self.assertTrue(accept(dict(parties=[party])))
            self.assertFalse(accept(dict(parties=[])))
            local.assert_called_once()

    def test_boss_pool_merges_configured_and_current_run_exclusions(self):
        with patch('pcrscript.tasks.strategy_party_pool.acquire_strategies', return_value=dict(parties=[])) as acquire:
            boss_parties(dict(sources=dict(exclude_sources=['https://example.com/failed'])),
                kind='event', area='合成活动', difficulty='special', mode=1,
                default_path='unused.yml', exclude_sources=['https://example.com/current'])
        self.assertEqual(acquire.call_args.kwargs['exclude_sources'],
            frozenset(['https://example.com/failed', 'https://example.com/current']))
        for invalid in ('https://example.com/failed', [None], ['']):
            with self.assertRaises(ValueError):
                boss_parties(dict(sources=dict(exclude_sources=invalid)), kind='event',
                    area='合成活动', difficulty='special', mode=1, default_path='unused.yml')

    def test_event_trial_retains_known_build_and_rejects_conflicting_facts(self):
        from pcrscript.tasks.strategy_trial import declared_trial_issues
        party=complete_party()
        party['scope']=dict(area='合成活动',difficulty='special_plus',mode=1)
        party['members'][0]['unique']['value']=None
        trials=event_trial_parties(dict(parties=[party]),'合成活动','special_plus',1)
        self.assertEqual(trials[0].declared_build['角色0']['stars'],5)
        self.assertNotIn('unique',trials[0].declared_build['角色0'])
        actual=CharacterStatus('角色0',level=100,rank=10,stars=5,skill_level=100,
                               unique=None,unique2=False,identity_verified=True)
        self.assertEqual(declared_trial_issues(trials[0].declared_build['角色0'],actual),[])
        actual.stars=6
        self.assertTrue(declared_trial_issues(trials[0].declared_build['角色0'],actual))
        self.assertEqual(declared_trial_issues(dict(unique=True),actual,defer_unknown_equipment=True),[])
        self.assertTrue(declared_trial_issues(dict(unique=True),actual))
        party['members'][0]['rank']['conflicts']=[dict(value=11)]
        self.assertEqual(event_trial_parties(dict(parties=[party]),'合成活动','special_plus',1),[])

    def test_limited_continuation_requires_separate_opt_in_and_same_difficulty(self):
        party=complete_party()
        party['scope']=dict(area='合成活动',difficulty='special_plus',mode=1)
        party['phase_coverage']=[dict(mode=3,evidence=dict(source=party['source'],cid=1,seconds=t,
            confidence=.99,method='combat_phase')) for t in (30,31)]
        report=dict(parties=[party])
        self.assertEqual(event_trial_parties(report,'合成活动','special_plus',3,allow_phase_continuation=True),[])
        trials=event_trial_parties(report,'合成活动','special_plus',3,allow_limited_phase_continuation=True)
        self.assertEqual(len(trials),1)
        self.assertEqual(trials[0].max_attempts,3)
        self.assertIn('起始TP',trials[0].assumptions[-1])
        self.assertEqual(event_trial_parties(report,'合成活动','special',3,allow_limited_phase_continuation=True),[])
        self.assertEqual(event_trial_parties(report,'合成活动','special_plus',2,allow_limited_phase_continuation=True),[])
        party['manual_actions']=[dict(text='手动开关')]
        self.assertEqual(event_trial_parties(report,'合成活动','special_plus',3,allow_limited_phase_continuation=True),[])

    def test_trial_pool_adds_role_substitution_without_claiming_ownership(self):
        party = complete_party()
        party['scope'] = dict(area='合成活动', difficulty='special', mode=2)
        party['members'][0]['unique']['value'] = None
        alternate = dict(order=['替补']+[m['name'] for m in party['members'][1:]],
                         outgoing='角色0', incoming='替补', reason='技能职责替补')
        with patch('pcrscript.tasks.strategy_party_pool.acquire_strategies', return_value=dict(parties=[party])), \
             patch('pcrscript.tasks.strategy_party_pool.AvatarIndex', return_value=SimpleNamespace(names=['替补'])), \
             patch('pcrscript.tasks.strategy_party_pool.character_roles', return_value={'替补': {}}), \
             patch('pcrscript.tasks.strategy_party_pool.alternatives', return_value=[alternate]):
            found, _ = boss_parties({}, kind='event', area='合成活动', difficulty='special',
                                    mode=2, default_path='unused.yml')
        self.assertEqual(len(found), 2)
        self.assertEqual(found[0].build_basis, 'local_trial')
        self.assertEqual(found[1].members[0].name, '替补')
        self.assertIn('账号实时核验可用性', found[1].assumptions[-1])

    def test_dungeon_can_build_same_source_trial_route_from_partial_video(self):
        parties = []
        for group, (floor, phase) in enumerate([(1,''),(2,''),(3,''),(4,''),
                                                  (5,'春'),(5,'夏'),(5,'秋'),(5,'冬')]):
            members = [empty_member(f'角色{group}-{i}') for i in range(5)]
            parties.append(finalize(dict(source='https://example.com/synthetic',
                scope=dict(area='四彩的灵峰', floor=floor, phase=phase), scope_verified=True,
                region='unknown', target_region='cn', members=members, auto={})))
        self.assertEqual(dungeon_plan(dict(parties=parties), '四彩的灵峰'), [])
        route = dungeon_plan(dict(parties=parties), '四彩的灵峰', allow_local_trials=True)
        self.assertEqual(len(route), 8)
        self.assertTrue(all(entry.use_current_build for entry in route))
        parties[-1]['scope_verified'] = False
        self.assertEqual(dungeon_plan(dict(parties=parties), '四彩的灵峰',
                                      allow_local_trials=True), [])

    def test_dungeon_part_titles_support_textless_multi_page_route(self):
        options = task_source_options('dungeon', {})
        self.assertGreaterEqual(options['max_pages_per_video'], 8)
        pages = [dict(cid=i+1, part=title) for i, title in enumerate(
            ['第1层','第2层','第3层','第4层','四色妖狐·春',
             '四色妖狐·夏','四色妖狐·秋','四色妖狐·冬'])]
        self.assertEqual(len(choose_pages(dict(pages=pages), options)), 8)
        self.assertEqual(observed_scope([], pages[0], 'dungeon'),
                         (dict(floor=1, phase=''), True))
        self.assertEqual(observed_scope([], pages[4], 'dungeon'),
                         (dict(floor=5, phase='四色妖狐·春'), True))

    def test_synthetic_combat_identity_and_blank_rejection(self):
        with TemporaryDirectory() as folder:
            index = AvatarIndex(folder)
            frame = np.zeros((540,960,3),np.uint8)
            rng = np.random.default_rng(51)
            for i in range(5):
                x,y=191+i*120,392
                card = cv.resize(rng.integers(0,256,(12,12,3),np.uint8),(100,100),interpolation=cv.INTER_NEAREST)
                frame[y:y+100,x:x+100]=card
                cv.rectangle(frame,(x,y),(x+99,y+99),(255,255,0),3)
                index.add('角色'+str(i),face_crop(frame,(x,y,100,100)),persist=False)
            self.assertEqual([m['name'] for m in combat_team(frame,index)],['角色'+str(i) for i in range(5)])
            self.assertEqual(combat_team(np.zeros_like(frame),index),[])
            self.assertEqual(formation_fields(frame,[],index,Mock()),[])

    def test_split_set_label_and_no_absence_inference(self):
        image = np.zeros((540,960,3),np.uint8)
        image[378:420,270:310]=(255,220,0)
        member=dict(rectangle=[190,392,100,100])
        texts=[GuideText('立即',.99,(277,382,27,15)),GuideText('发动',.99,(277,397,27,15))]
        self.assertTrue(combat_set(image,member,texts))
        self.assertIsNone(combat_set(image,member,[]))
        labels=[GuideText('自动',1,(897,405,40,24))]
        image[400:435,890:945]=(255,220,0)
        self.assertTrue(combat_auto(image,labels))
        image[400:435,890:945]=255
        self.assertFalse(combat_auto(image,labels))
        self.assertIsNone(combat_auto(image,[]))

    def test_full_set_title_requires_exact_single_stage(self):
        from pcrscript.tasks.strategy_video import exact_full_set_claim
        source=dict(title='［公主连结］深域风 2-10 银莲版本，全 set',
                    pages=[dict(cid=1,part='recording')])
        scope=dict(element='wind',stage='2-10',chapters=[2,2])
        self.assertTrue(exact_full_set_claim(source,scope,'abyss'))
        self.assertFalse(exact_full_set_claim(source,dict(element='wind',stage='3-10'),'abyss'))
        self.assertFalse(exact_full_set_claim(dict(source,pages=[dict(cid=1),dict(cid=2)]),scope,'abyss'))
        self.assertFalse(exact_full_set_claim(dict(source,title=source['title']+' 半自动'),scope,'abyss'))

    def test_empty_avatar_bootstrap_cache_and_expired_revalidation(self):
        with TemporaryDirectory() as folder:
            http=Mock()
            image=np.random.default_rng(5).integers(0,255,(100,100,3),np.uint8)
            raw=cv.imencode('.webp',image)[1].tobytes()
            listing=Mock(text='100111.webp 100131.webp 100211.webp',status_code=200)
            def get(url,**kwargs):
                if url.endswith('/'):return listing
                return Mock(content=raw,status_code=200,headers={'ETag':'v1'})
            http.get.side_effect=get
            options=dict(directory=folder,database=str(Path(folder)/'test.db'))
            with patch('pcrscript.game_ui.avatar_assets.ensure_database',return_value={'version':1}), patch('pcrscript.game_ui.avatar_assets.identities',return_value={1001:'角色A',1002:'角色B'}):
                index,report=ensure_avatar_index(options,http=http)
                self.assertTrue(report['complete']);self.assertEqual(set(index.names),{'角色A','角色B'})
                calls=http.get.call_count
                self.assertTrue(ensure_avatar_index(options,http=http)[1]['cache_hit'])
                self.assertEqual(http.get.call_count,calls)
                ensure_avatar_index(dict(options,max_age_hours=0),http=http)
                self.assertEqual(http.get.call_args.kwargs['headers'],{'If-None-Match':'v1'})
                # Expired revalidation keeps the complete library on any
                # failure, so it stops at the first timeout instead of
                # waiting for every remaining icon.
                import requests, time
                ids=[f'1{n:03d}11.webp' for n in range(1,41)]
                listing.text=' '.join(ids)
                icons=[]
                def slow(url,**kwargs):
                    if url.endswith('/'):return listing
                    icons.append(url)
                    if url.endswith(ids[0]):raise requests.ReadTimeout()
                    time.sleep(.05)
                    return Mock(content=raw,status_code=200,headers={'ETag':'v1'})
                http.get.side_effect=slow
                kept,report=ensure_avatar_index(dict(options,max_age_hours=0),http=http)
                self.assertTrue(report['stale']);self.assertEqual(set(kept.names),{'角色A','角色B'})
                self.assertLess(len(icons),len(ids))

    def test_formal_prepare_does_not_create_robot(self):
        report=dict(status='partial',parties=[],pending=['缺失培养'])
        with patch('pcrscript.tasks.task_abyss.acquire_strategies',return_value=report):
            self.assertIs(AbyssPush.prepare(dict(Abyss=dict(prepare_only=True,sources=dict(stage='4-1'))))[2],report)
        with patch('pcrscript.tasks.strategy_video.acquire_strategies',return_value=report):
            self.assertIs(DungeonFirstClear.prepare(dict(Dungeon=dict(prepare_only=True)))[2],report)

    def test_search_candidates_are_parsed_not_just_preferred_urls(self):
        with TemporaryDirectory() as folder:
            api=Mock();api.getVideoInfo.return_value=dict(code=0,data=dict(bvid='BV0000000000',title='公主连结 火4-1',pages=[dict(cid=1,part='火4-1')]))
            index=SimpleNamespace(names=['角色'],matrix=np.ones((1,1728),np.float32))
            with patch('pcrscript.tasks.strategy_video.discover_sources',return_value=dict(candidates=[dict(bvid='BV0000000000')])), patch('pcrscript.tasks.strategy_video.parse_video_source',return_value=dict(parties=[complete_party()],errors=[])) as parse:
                result=acquire_strategies(dict(task_type='abyss',area='测试',stage='4-1',element='fire',parsed_dir=folder),api=api,index=index)
                self.assertEqual(result['status'],'complete');parse.assert_called_once()
                self.assertTrue(Path(result['document']).is_file())

    def test_stadium_failed_preferred_metadata_consumes_the_round_source_budget(self):
        from pcrscript.tasks.strategy_sources import SourceRules
        with TemporaryDirectory() as folder:
            api = Mock()
            api.getVideoInfo.side_effect = ValueError('synthetic metadata unavailable')
            index = SimpleNamespace(names=['合成角色'],matrix=np.ones((1,1728),np.float32))
            preferred = [dict(bvid=f'BVSYNTH{i}',user_provided=True) for i in range(5)]
            with patch('pcrscript.tasks.strategy_video.preferred_sources',return_value=(preferred,[])), \
                 patch('pcrscript.tasks.strategy_video.discover_sources') as search, \
                 patch('pcrscript.tasks.strategy_video.parse_video_source') as parse:
                report = acquire_strategies(dict(task_type='stadium',stage='1',max_videos=2,
                    source_urls=['https://example.com/synthetic'],parsed_dir=folder),
                    api=api,index=index,rules=SourceRules('synthetic-stadium:1'))
            self.assertEqual(api.getVideoInfo.call_count,2)
            self.assertEqual(len(report['inspected_sources']),2)
            self.assertEqual(len(report['errors']),2)
            self.assertEqual(report['parties'],[])
            search.assert_not_called()
            parse.assert_not_called()

    def test_task_source_rules_apply_to_supplied_and_searched_links_before_parse_budget(self):
        from pcrscript.tasks.strategy_sources import SourceRules
        with TemporaryDirectory() as folder:
            api=Mock()
            api.getVideoInfo.side_effect=lambda bvid:dict(code=0,data=dict(bvid=bvid,
                title=('其他游戏' if bvid=='BVOTHER' else '公主连结')+' 火4-1',
                desc='不适用' if bvid=='BVPREFERRED' else '适用',
                pages=[dict(cid=1,part='火4-1')]))
            rejected=[]
            def reject(source,options):
                rejected.append(source)
                return '任务要求不符' if source['description']=='不适用' else None
            rules=SourceRules('synthetic:1',reject=reject,scope_keys=('variant',))
            index=SimpleNamespace(names=['角色'],matrix=np.ones((1,1728),np.float32))
            with patch('pcrscript.tasks.strategy_video.preferred_sources',return_value=([
                    dict(bvid='BVOTHER'),dict(bvid='BVPREFERRED')],[])), \
                 patch('pcrscript.tasks.strategy_video.discover_sources',
                       return_value=dict(candidates=[dict(bvid='BVSEARCHED')])) as search, \
                 patch('pcrscript.tasks.strategy_video.parse_video_source',
                       return_value=dict(parties=[complete_party()],errors=[])) as parse:
                report=acquire_strategies(dict(task_type='abyss',stage='4-1',element='fire',
                    variant='A',source_urls=['https://example.com/synthetic'],max_videos=1,
                    parsed_dir=folder),api=api,index=index,rules=rules)
            self.assertEqual(report['status'],'complete')
            self.assertEqual([source['bvid'] for source in rejected],['BVPREFERRED','BVSEARCHED'])
            self.assertTrue(all(source['provider']=='bilibili' and source['pages'][0]['part']=='火4-1'
                                for source in rejected))
            self.assertEqual(parse.call_count,1)
            self.assertEqual(parse.call_args.args[0]['bvid'],'BVSEARCHED')
            self.assertIs(search.call_args.kwargs['rules'],rules)
            self.assertEqual(report['skipped_sources'][0]['reason'],'任务要求不符')

    def test_irrelevant_preferred_video_does_not_exhaust_parse_budget(self):
        with TemporaryDirectory() as folder:
            api=Mock()
            api.getVideoInfo.side_effect=lambda bvid: dict(code=0,data=dict(bvid=bvid,
                title='公主连结 水深域' if bvid=='BVWATER' else '公主连结 火4-1',
                pages=[dict(cid=1,part='水4-1' if bvid=='BVWATER' else '火4-1')]))
            index=SimpleNamespace(names=['角色'],matrix=np.ones((1,1728),np.float32))
            with patch('pcrscript.tasks.strategy_video.preferred_sources',return_value=([
                    dict(bvid='BVWATER',user_provided=True),dict(bvid='BVLINKED',user_provided=False)],[])), \
                 patch('pcrscript.tasks.strategy_video.discover_sources',return_value=dict(candidates=[dict(bvid='BVFIRE')])), \
                 patch('pcrscript.tasks.strategy_video.parse_video_source',return_value=dict(parties=[complete_party()],errors=[])) as parse:
                result=acquire_strategies(dict(task_type='abyss',area='红焰深域',stage='4-1',element='fire',
                    source_urls=['https://example.com/synthetic'],max_videos=1,parsed_dir=folder),api=api,index=index)
            self.assertEqual(result['status'],'complete')
            self.assertEqual(result['skipped_sources'][0]['bvid'],'BVWATER')
            self.assertEqual(parse.call_count,1)
            self.assertEqual(parse.call_args.args[0]['bvid'],'BVFIRE')

    def test_accepted_preferred_source_does_not_depend_on_search_availability(self):
        with TemporaryDirectory() as folder:
            api=Mock()
            api.getVideoInfo.return_value=dict(code=0,data=dict(bvid='BVPREFERRED',
                title='公主连结 火4-1',pages=[dict(cid=1,part='火4-1')]))
            index=SimpleNamespace(names=['角色'],matrix=np.ones((1,1728),np.float32))
            with patch('pcrscript.tasks.strategy_video.preferred_sources',
                       return_value=([dict(bvid='BVPREFERRED',user_provided=True)],[])), \
                 patch('pcrscript.tasks.strategy_video.discover_sources',
                       side_effect=RuntimeError('synthetic search failure')) as search, \
                 patch('pcrscript.tasks.strategy_video.parse_video_source',
                       return_value=dict(parties=[complete_party()],errors=[])):
                result=acquire_strategies(dict(task_type='abyss',stage='4-1',element='fire',
                    source_urls=['https://example.com/synthetic'],parsed_dir=folder),api=api,index=index,
                    accept=lambda report:bool(report['parties']))
            self.assertEqual(result['status'],'complete')
            search.assert_not_called()

    def test_video_to_document_with_synthetic_frames_and_explicit_fields(self):
        with TemporaryDirectory() as folder:
            path=Path(folder)/'sample.avi'
            writer=cv.VideoWriter(str(path),cv.VideoWriter_fourcc(*'MJPG'),2,(960,540))
            for i in range(10):writer.write(np.full((540,960,3),30+i,np.uint8))
            writer.release()
            members=[dict(name='角色'+str(i),rectangle=[190+i*120,390,100,100],score=.99) for i in range(5)]
            texts=[GuideText('角色'+str(i)+':5星Lv100Rank10技能100专武1有专武2无SET开',1,(0,0,100,20)) for i in range(5)]
            source=dict(bvid='BV0000000000',url='https://example.com/synthetic',title='公主连结 国服',pages=[dict(cid=1,part='火4-1',duration=5)])
            index=SimpleNamespace(names=[m['name'] for m in members],matrix=np.ones((5,1728),np.float32))
            with patch('pcrscript.tasks.strategy_video.read_text',return_value=texts),patch('pcrscript.tasks.strategy_video.combat_team',return_value=members),patch('pcrscript.tasks.strategy_video.combat_auto',return_value=True):
                report=parse_video_source(source,dict(task_type='abyss',stage='4-1',element='fire',parsed_dir=folder),index,api=Mock(),ocr=Mock(),media_fetcher=lambda *a,**k:(path,dict(duration=5)))
            self.assertEqual(report['status'],'complete')
            self.assertEqual(len(to_event_party(report['parties'][0]).members),5)
            self.assertEqual(report['parties'][0]['identity_evidence'][0]['rectangle'],[253,520,133,133])

    def test_combat_frames_skip_full_ocr_after_initial_audit(self):
        with TemporaryDirectory() as folder:
            path=Path(folder)/'battle.avi'
            writer=cv.VideoWriter(str(path),cv.VideoWriter_fourcc(*'MJPG'),2,(960,540))
            for i in range(12):
                writer.write(np.full((540,960,3),30+i*8,np.uint8))
            writer.release()
            boxes=[(258+93*i,377,71,84) for i in range(5)]
            found=[dict(name=f'角色{i}',rectangle=list(box),score=.99)
                   for i,box in enumerate(boxes)]
            source=dict(bvid='BV0000000009',url='https://example.com/synthetic',
                        title='公主连结 国服',pages=[dict(cid=9,part='火4-1',duration=5)])
            index=SimpleNamespace(names=[m['name'] for m in found],
                                  matrix=np.ones((5,1728),np.float32))
            with patch('pcrscript.tasks.strategy_video.read_text',return_value=[]) as full, \
                 patch('pcrscript.tasks.strategy_video.combat_team',return_value=found), \
                 patch('pcrscript.tasks.strategy_video.battle_rectangles',return_value=boxes), \
                 patch('pcrscript.tasks.strategy_video.combat_caption_signature',return_value=frozenset()), \
                 patch('pcrscript.tasks.strategy_video.combat_button_texts',return_value=([],[])) as buttons:
                report=parse_video_source(source,dict(task_type='abyss',stage='4-1',element='fire',
                    parsed_dir=folder),index,api=Mock(),ocr=Mock(),
                    media_fetcher=lambda *a,**k:(path,dict(duration=5)))
            page=report['pages'][0]
            self.assertGreater(page['frames'],2)
            self.assertEqual(page['full_ocr_frames'],2)
            self.assertEqual(page['combat_fast_frames'],page['frames']-2)
            self.assertEqual(page['button_ocr_frames'],page['frames']-2)
            self.assertEqual(full.call_count,2)
            self.assertEqual(buttons.call_count,page['frames']-2)

    def parse_targeted_auto_source(self, folder, kind, wide, *, auto_on=True,
                                   existing='missing', local_label='AUTO', target_difficulty='普通'):
        boxes = [(190+i*120, 390, 100, 100) for i in range(5)]
        members = [dict(name=f'合成角色{i}', rectangle=list(box), score=.99)
                   for i, box in enumerate(boxes)]
        raw_width, raw_height = (1280, 590) if wide else (960, 540)
        crop_width = round(raw_height*16/9) if wide else raw_width
        crop_left = (raw_width-crop_width)//2 if wide else 0
        frame = np.full((720, 1280, 3), 35, np.uint8)
        for x, y, w, h in boxes:
            left = round((crop_left+(x+.76*w)*crop_width/960)*1280/raw_width)
            right = round((crop_left+(x+1.32*w)*crop_width/960)*1280/raw_width)
            frame[round((y-.16*h)*4/3):round((y+.24*h)*4/3), left:right] = (255, 220, 0)
        auto_rect = (1110, 505, 65, 45)
        color = (255, 220, 0) if auto_on is True else (230, 230, 230) if auto_on is False else (120, 120, 120)
        frame[501:554, 1106:1179] = color
        labels = [GuideText(text, .99, (100, 10, 250, 20))
                  for text in ('合成首领等级.100', '79000000/80000000', '1:25')]
        if existing in ('known', 'ambiguous', 'low_confidence'):
            labels.append(GuideText('AUTO', .94 if existing == 'low_confidence' else .99, auto_rect))
        if existing == 'ambiguous':
            labels.append(GuideText('自动', .99, (1200, 530, 65, 45)))
        if existing == 'off_button':
            labels.append(GuideText('AUTO', .99, (20, 150, 65, 45)))
        scope = (dict(area='米洛克的领域', floor=1) if kind == 'recollection'
                 else dict(kind='boss', difficulty='普通', boss='合成首领'))
        target = dict(scope=scope, boss='合成首领', level=100,
                      maximum_hp=80000000, image='synthetic_live_target.png')
        source = dict(bvid='BVSYNTHETIC', url='https://example.com/synthetic',
                      title=('公主连结 国服 米洛克1～3层自动参考' if kind == 'recollection'
                             else '公主连结 国服 深渊讨伐战 合成合集'),
                      pages=[dict(cid=1, part='合成合集', duration=1)])
        options = dict(task_type=kind, area='米洛克的领域', stage='1', parsed_dir=folder,
                       kind='boss', difficulty=target_difficulty, boss='合成首领', observed_target=target)
        if target_difficulty != '普通':
            options['observed_target'] = [dict(target, scope=dict(scope, difficulty=target_difficulty),
                level=200, maximum_hp=150000000, image='synthetic_current_target.png'), target]
        capture = Mock()
        raw = cv.resize(frame, (raw_width, raw_height))
        capture.read.side_effect = [(True, raw), (True, raw.copy())]
        recognized = (['立即', '发动']*5 + ([local_label] if local_label else ['未知']*4))*2
        ocr = Mock(side_effect=[SimpleNamespace(txts=(text,), scores=(.99,)) for text in recognized])
        def full_texts(image, image_path, *args):
            cv.imwrite(str(image_path), image)
            return list(labels)
        index = SimpleNamespace(names=[m['name'] for m in members], matrix=np.ones((5,1728),np.float32))
        with patch('pcrscript.tasks.strategy_video.cv.VideoCapture', return_value=capture), \
             patch('pcrscript.tasks.strategy_video.sample_seconds', return_value=[0, .5]), \
             patch('pcrscript.tasks.strategy_video.frame_texts', side_effect=full_texts), \
             patch('pcrscript.tasks.strategy_video.battle_rectangles', return_value=boxes), \
             patch('pcrscript.tasks.strategy_video.combat_team', return_value=members):
            report = parse_video_source(source, options, index, api=Mock(), ocr=ocr,
                media_fetcher=lambda *a, **k: (Path(folder)/'synthetic.avi', dict(duration=1)))
        self.assertEqual(report['pages'][0]['full_ocr_frames'], 2)
        self.assertEqual(report['pages'][0]['button_ocr_frames'], 2)
        self.assertTrue(all(m['instant']['value'] is True for m in report['parties'][0]['members']))
        from pcrscript.tasks.recollection_strategy import parties_for_floor
        from pcrscript.tasks.subjugation_guides import parties_for_target
        candidates = (parties_for_floor(report, '米洛克的领域', 1, allow_local_trials=True)
                      if kind == 'recollection' else parties_for_target(report, options, allow_local_trials=True))
        return report['parties'][0], candidates

    def test_higher_boss_target_can_parse_a_freshly_verified_lower_tier_trial(self):
        with TemporaryDirectory() as folder:
            raw, candidates = self.parse_targeted_auto_source(folder, 'subjugation', True,
                                                              target_difficulty='困难')
        self.assertEqual(raw['scope']['difficulty'], '普通')
        self.assertEqual(raw['scope_evidence'][0]['target']['maximum_hp'], 80000000)
        self.assertEqual(len(candidates), 1)
        self.assertEqual(candidates[0].damage_reference, {})
        self.assertTrue(any('普通' in note and '困难' in note for note in candidates[0].assumptions))

    def test_full_ocr_local_trials_retain_targeted_auto(self):
        for kind in ('recollection', 'subjugation'):
            for wide in (False, True):
                for existing in ('missing', 'low_confidence', 'off_button'):
                    for auto_on in (False, True):
                        with self.subTest(kind=kind, wide=wide, existing=existing, auto_on=auto_on), TemporaryDirectory() as folder:
                            party, candidates = self.parse_targeted_auto_source(
                                folder, kind, wide, existing=existing, auto_on=auto_on)
                            self.assertIs(party['auto']['value'], auto_on)
                            self.assertEqual(len(party['auto']['evidence']), 2)
                            self.assertTrue(all(e['method'] == 'combat_auto_button' for e in party['auto']['evidence']))
                            self.assertEqual(len(candidates), 1)
                            self.assertEqual(candidates[0].build_basis, 'local_trial')
                            self.assertIs(candidates[0].auto, auto_on)

    def test_full_ocr_keeps_existing_and_ambiguous_auto_labels(self):
        for wide in (False, True):
            for existing in ('known', 'ambiguous'):
                with self.subTest(wide=wide, existing=existing), TemporaryDirectory() as folder:
                    party, candidates = self.parse_targeted_auto_source(folder, 'recollection', wide, existing=existing)
                    self.assertIs(party['auto']['value'], True if existing == 'known' else None)
                    self.assertEqual(len(candidates), 1 if existing == 'known' else 0)

    def test_targeted_auto_needs_both_label_and_known_button_state(self):
        for wide in (False, True):
            for options in (dict(local_label=None), dict(auto_on=None)):
                with self.subTest(wide=wide, options=options), TemporaryDirectory() as folder:
                    party, candidates = self.parse_targeted_auto_source(folder, 'recollection', wide, **options)
                    self.assertIsNone(party['auto']['value'])
                    self.assertEqual(candidates, [])

    def test_compilation_table_retains_members_without_claiming_stage(self):
        with TemporaryDirectory() as folder:
            path=Path(folder)/'table.avi'
            writer=cv.VideoWriter(str(path),cv.VideoWriter_fourcc(*'MJPG'),2,(960,540))
            for i in range(10):writer.write(np.full((540,960,3),30+i,np.uint8))
            writer.release()
            names=['角色'+str(i) for i in range(5)]
            row=dict(element='fire',names=names,required_stars=[None]*5,
                confidence=[[(n,.99)] for n in names],instant=[True]*5,chapters=None)
            source=dict(bvid='BV0000000000',url='https://example.com/synthetic',
                title='公主连结 国服深域1-7图合集',pages=[dict(cid=1,part='深域合集',duration=5)])
            index=SimpleNamespace(names=names,matrix=np.ones((5,1728),np.float32))
            with patch('pcrscript.tasks.strategy_video.read_text',return_value=[GuideText('一队通用',1,(0,0,100,20))]), \
                 patch('pcrscript.tasks.strategy_video.combat_team',return_value=[]), \
                 patch('pcrscript.tasks.strategy_tables.universal_row',return_value=row):
                report=parse_video_source(source,dict(task_type='abyss',stage='5-1',element='fire',parsed_dir=folder),
                    index,api=Mock(),ocr=Mock(),media_fetcher=lambda *a,**k:(path,dict(duration=5)))
            self.assertEqual([m['name'] for m in report['parties'][0]['members']],names)
            self.assertFalse(report['parties'][0]['scope_verified'])
            self.assertEqual(report['parties'][0]['readiness'],'incomplete')

    def test_chapter_table_keeps_roster_and_exception_notes(self):
        with TemporaryDirectory() as folder:
            path=Path(folder)/'table.avi'
            writer=cv.VideoWriter(str(path),cv.VideoWriter_fourcc(*'MJPG'),2,(960,540))
            for i in range(10):writer.write(np.full((540,960,3),30+i,np.uint8))
            writer.release()
            names=['角色'+str(i) for i in range(5)]
            row=dict(element='water',names=names,required_stars=[None]*5,
                     confidence=[[(n,.99)] for n in names],instant=[True]*5,
                     chapters=[1,3],notes='3-10替换角色',excluded_stages=['3-10'])
            source=dict(bvid='BV0000000000',url='https://example.com/synthetic',
                        title='公主连结 水深域1-7图作业一图流',pages=[
                            dict(cid=1,part='6-7',duration=5),dict(cid=2,part='1-5',duration=5)])
            index=SimpleNamespace(names=names,matrix=np.ones((5,1728),np.float32))
            texts=[GuideText('前三章',1,(0,0,100,20)),
                   GuideText('公主连结简中服水深域1-5图参考作业',1,(0,0,200,20))]
            with patch('pcrscript.tasks.strategy_video.read_text',return_value=texts), \
                 patch('pcrscript.tasks.strategy_video.combat_team',return_value=[]), \
                 patch('pcrscript.tasks.strategy_tables.universal_row',return_value=row):
                report=parse_video_source(source,dict(task_type='abyss',stage='3-6',element='water',parsed_dir=folder),
                    index,api=Mock(),ocr=Mock(),media_fetcher=lambda *a,**k:(path,dict(duration=5)))
            self.assertEqual([p['cid'] for p in report['pages']],[2])
            party=report['parties'][0]
            self.assertEqual([m['name'] for m in party['members']],names)
            self.assertEqual(party['scope'],{'element':'water','chapters':[1,3]})
            self.assertEqual(abyss_candidate(party)['excluded_stages'],['3-10'])
            self.assertIsNone(source_for_stage([abyss_candidate(party)],AbyssStage('water',3,6),set(),[],allow_local_trials=True))

    def test_wide_combat_crop_retains_identity_but_not_auto_claim(self):
        with TemporaryDirectory() as folder:
            path=Path(folder)/'wide.avi'
            writer=cv.VideoWriter(str(path),cv.VideoWriter_fourcc(*'MJPG'),2,(1280,590))
            for i in range(10):writer.write(np.full((590,1280,3),30+i,np.uint8))
            writer.release()
            names=['角色'+str(i) for i in range(5)]
            found=[dict(name=n,rectangle=[190+i*120,390,100,100],score=.99) for i,n in enumerate(names)]
            source=dict(bvid='BV0000000000',url='https://example.com/synthetic',
                title='公主连结 红焰深域 火5-1至5-10',pages=[dict(cid=1,part='5-1',duration=5)])
            index=SimpleNamespace(names=names,matrix=np.ones((5,1728),np.float32))
            with patch('pcrscript.tasks.strategy_video.read_text',return_value=[]), \
                 patch('pcrscript.tasks.strategy_video.combat_team',return_value=found) as combat:
                report=parse_video_source(source,dict(task_type='abyss',stage='5-1',element='fire',parsed_dir=folder),
                    index,api=Mock(),ocr=Mock(),media_fetcher=lambda *a,**k:(path,dict(duration=5)))
            self.assertTrue(combat.call_args.kwargs['relaxed'])
            party=report['parties'][0]
            self.assertEqual([m['name'] for m in party['members']],names)
            self.assertIsNone(party['auto']['value'])
            self.assertEqual(party['readiness'],'incomplete')
            self.assertGreater(party['identity_evidence'][0]['rectangle'][0],300)
            source['pages'][0]['part']='5-1（半自动）'
            with patch('pcrscript.tasks.strategy_video.read_text',return_value=[]), \
                 patch('pcrscript.tasks.strategy_video.combat_team',return_value=found):
                manual=parse_video_source(source,dict(task_type='abyss',stage='5-1',element='fire',parsed_dir=folder),
                    index,api=Mock(),ocr=Mock(),media_fetcher=lambda *a,**k:(path,dict(duration=5)))
            self.assertEqual(manual['parties'][0]['manual_actions'][0]['text'],'5-1（半自动）')
            self.assertTrue(any('手动' in reason for reason in manual['parties'][0]['pending']))

    def test_wide_combat_reads_auto_on_uncropped_edge(self):
        with TemporaryDirectory() as folder:
            path=Path(folder)/'wide-auto.avi'
            writer=cv.VideoWriter(str(path),cv.VideoWriter_fourcc(*'MJPG'),2,(1280,590))
            frame=np.full((590,1280,3),35,np.uint8)
            frame[437:468,1205:1255]=(255,220,0)
            for _ in range(10):writer.write(frame)
            writer.release()
            names=['角色'+str(i) for i in range(5)]
            found=[dict(name=n,rectangle=[190+i*120,390,100,100],score=.99) for i,n in enumerate(names)]
            source=dict(bvid='BV0000000001',url='https://example.com/synthetic',
                title='公主连结 红焰深域 火5-1至5-10',pages=[dict(cid=2,part='5-4',duration=5)])
            index=SimpleNamespace(names=names,matrix=np.ones((5,1728),np.float32))
            labels=[GuideText('自动',.99,(1209,539,45,31))]
            with patch('pcrscript.tasks.strategy_video.read_text',return_value=labels), \
                 patch('pcrscript.tasks.strategy_video.combat_team',return_value=found):
                report=parse_video_source(source,dict(task_type='abyss',stage='5-4',element='fire',parsed_dir=folder),
                    index,api=Mock(),ocr=Mock(),media_fetcher=lambda *a,**k:(path,dict(duration=5)))
            self.assertTrue(report['parties'][0]['auto']['value'])
            self.assertEqual(len(report['parties'][0]['auto']['evidence'])>=2,True)

    def test_manual_part_metadata_survives_video_download_failure(self):
        with TemporaryDirectory() as folder:
            source=dict(bvid='BV0000000000',url='https://example.com/synthetic',
                title='公主连结 红焰深域 火5-3至5-10',pages=[dict(cid=1,part='5-3（半自动）',duration=5)])
            index=SimpleNamespace(names=['角色'],matrix=np.ones((1,1728),np.float32))
            report=parse_video_source(source,dict(task_type='abyss',stage='5-3',element='fire',parsed_dir=folder),
                index,api=Mock(),ocr=Mock(),media_fetcher=Mock(side_effect=RuntimeError('下载中断')))
            self.assertEqual(report['manual_actions'][0]['text'],'5-3（半自动）')
            self.assertEqual(report['manual_actions'][0]['evidence']['method'],'part_title')
            self.assertEqual(len(report['errors']),1)
            source['pages'][0]['part']='5-3（改星'
            report=parse_video_source(source,dict(task_type='abyss',stage='5-3',element='fire',parsed_dir=folder),
                index,api=Mock(),ocr=Mock(),media_fetcher=Mock(side_effect=RuntimeError('下载中断')))
            self.assertEqual(report['manual_actions'][0]['text'],'5-3（改星')

    def test_automatic_abyss_skips_download_for_explicit_manual_part(self):
        self.assertTrue(task_source_options('abyss',dict(elements=['wind'],sources=dict(stage='2-10')))
                        ['skip_manual_media'])
        self.assertFalse(task_source_options('abyss',dict(elements=['wind'],prepare_only=True,
                         sources=dict(stage='2-10')))['skip_manual_media'])
        with TemporaryDirectory() as folder:
            source=dict(bvid='BV0000000000',url='https://example.com/synthetic',
                title='公主连结 翠岚深域 风2-1至2-10',
                pages=[dict(cid=1,part='2-10（半自动剩80万血）',duration=120)])
            index=SimpleNamespace(names=['角色'],matrix=np.ones((1,1728),np.float32))
            fetch=Mock(side_effect=AssertionError('manual media must not download'))
            report=parse_video_source(source,dict(task_type='abyss',stage='2-10',element='wind',
                parsed_dir=folder,skip_manual_media=True),index,api=Mock(),ocr=Mock(),media_fetcher=fetch)
            fetch.assert_not_called()
            self.assertEqual(report['manual_actions'][0]['text'],'2-10（半自动剩80万血）')
            self.assertEqual(report['pages'][0]['skipped'],'标题要求手动操作、借角或未核实TP+2，自动任务不下载此分P')
            source['pages'][0]['part']='2-10（有TP+2，稳轴）'
            report=parse_video_source(source,dict(task_type='abyss',stage='2-10',element='wind',
                parsed_dir=folder,skip_manual_media=True),index,api=Mock(),ocr=Mock(),media_fetcher=fetch)
            fetch.assert_not_called()
            self.assertEqual(report['manual_actions'][0]['text'],'2-10（有TP+2，稳轴）')
            source['pages'][0]['part']='2-10（简易1押）'
            report=parse_video_source(source,dict(task_type='abyss',stage='2-10',element='wind',
                parsed_dir=folder,skip_manual_media=True),index,api=Mock(),ocr=Mock(),media_fetcher=fetch)
            fetch.assert_not_called()
            self.assertEqual(report['manual_actions'][0]['text'],'2-10（简易1押）')
            source['pages'][0]['part']='风2-10 借els'
            report=parse_video_source(source,dict(task_type='abyss',stage='2-10',element='wind',
                parsed_dir=folder,skip_manual_media=True),index,api=Mock(),ocr=Mock(),media_fetcher=fetch)
            fetch.assert_not_called()
            self.assertEqual(report['manual_actions'][0]['text'],'风2-10 借els')

    def test_automatic_abyss_skips_long_media_before_download(self):
        self.assertTrue(task_source_options('abyss',dict(elements=['wind'],sources=dict(stage='2-10')))
                        ['skip_long_media'])
        self.assertFalse(task_source_options('abyss',dict(elements=['wind'],prepare_only=True,
                         sources=dict(stage='2-10')))['skip_long_media'])
        with TemporaryDirectory() as folder:
            source=dict(bvid='BV0000000000',url='https://example.com/synthetic',
                title='公主连结 翠岚深域 风2-1至2-10',
                pages=[dict(cid=1,part='深域合集',duration=1183)])
            index=SimpleNamespace(names=['角色'],matrix=np.ones((1,1728),np.float32))
            fetch=Mock(side_effect=AssertionError('long media must not download'))
            report=parse_video_source(source,dict(task_type='abyss',stage='2-10',element='wind',
                parsed_dir=folder,skip_long_media=True,max_video_seconds=240),
                index,api=Mock(),ocr=Mock(),media_fetcher=fetch)
            fetch.assert_not_called()
            self.assertEqual(report['pages'][0]['skipped'],'分P时长超出自动解析上限，未下载')
            self.assertEqual(report['pages'][0]['duration'],1183)
            self.assertEqual(report['pages'][0]['max_video_seconds'],240)

    def test_download_window_can_be_extended_for_long_target_part(self):
        with TemporaryDirectory() as folder:
            source=dict(bvid='BV0000000000',url='https://example.com/synthetic',
                        title='公主连结 红焰深域',
                        pages=[dict(cid=1,part='火5-6',duration=240)])
            index=SimpleNamespace(names=['角色'],matrix=np.ones((1,1728),np.float32))
            fetch=Mock(side_effect=RuntimeError('synthetic download failure'))
            parse_video_source(source,dict(task_type='abyss',stage='5-6',element='fire',
                parsed_dir=folder,max_video_seconds=600,max_download_seconds=420),
                index,api=Mock(),ocr=Mock(),media_fetcher=fetch)
            self.assertEqual(fetch.call_args.kwargs['max_seconds'],420)

    def test_automatic_abyss_preserves_description_tp_requirement(self):
        with TemporaryDirectory() as folder:
            source=dict(bvid='BV0000000000',url='https://example.com/synthetic',
                title='公主连结 翠岚深域 风2-10',
                description='2-10的轴刚需TP+2大师点',
                pages=[dict(cid=1,part='风2-10',duration=120)])
            index=SimpleNamespace(names=['角色'],matrix=np.ones((1,1728),np.float32))
            fetch=Mock(side_effect=AssertionError('unverified setting must not download'))
            report=parse_video_source(source,dict(task_type='abyss',stage='2-10',element='wind',
                parsed_dir=folder,skip_manual_media=True),index,api=Mock(),ocr=Mock(),media_fetcher=fetch)
            fetch.assert_not_called()
            self.assertEqual(report['manual_actions'][0]['evidence']['method'],'source_description')
            self.assertIn('TP+2',report['pages'][0]['skipped'])
            source['description']=''
            source['title']='公主连结 翠岚深域 风2-10 TP+2'
            report=parse_video_source(source,dict(task_type='abyss',stage='2-10',element='wind',
                parsed_dir=folder,skip_manual_media=True),index,api=Mock(),ocr=Mock(),media_fetcher=fetch)
            fetch.assert_not_called()
            self.assertEqual(report['manual_actions'][0]['evidence']['method'],'source_title')

    def test_event_video_requires_matching_event_and_mode(self):
        with TemporaryDirectory() as folder:
            path = Path(folder)/'event.avi'
            writer = cv.VideoWriter(str(path), cv.VideoWriter_fourcc(*'MJPG'), 2, (960,540))
            for i in range(10):
                writer.write(np.full((540,960,3), 30+i, np.uint8))
            writer.release()
            members = [dict(name='角色'+str(i), rectangle=[190+i*120,390,100,100], score=.99)
                       for i in range(5)]
            texts = [GuideText('角色'+str(i)+':5星Lv100Rank10技能100专武1有专武2无SET开',
                               1,(0,0,100,20)) for i in range(5)]
            texts += [GuideText('队伍编组', 1, (450, 20, 200, 40)),
                      GuideText('战斗开始', 1, (1050, 600, 140, 40))]
            source = dict(bvid='BV0000000000', url='https://example.com/synthetic',
                title='公主连结 合成 活动', pages=[dict(cid=1,part='特别战斗 模式2',duration=5)])
            index = SimpleNamespace(names=[m['name'] for m in members], matrix=np.ones((5,1728),np.float32))
            with patch('pcrscript.tasks.strategy_video.read_text',return_value=texts), \
                 patch('pcrscript.tasks.strategy_video.combat_team',return_value=members), \
                 patch('pcrscript.tasks.strategy_video.combat_auto',return_value=True):
                report = parse_video_source(source, dict(task_type='event', area='合成活动',
                    difficulty='special', mode=2, parsed_dir=folder), index, api=Mock(),
                    ocr=Mock(), media_fetcher=lambda *a,**k:(path,dict(duration=5)))
            self.assertEqual(len(event_parties(report, '合成活动', 'special', 2)), 1)
            self.assertEqual(event_parties(report, '合成活动', 'special', 1), [])

    def test_video_without_frame_text_can_seed_marked_trial_from_avatars(self):
        with TemporaryDirectory() as folder:
            path = Path(folder)/'silent.avi'
            writer = cv.VideoWriter(str(path), cv.VideoWriter_fourcc(*'MJPG'), 2, (960,540))
            for i in range(10):
                writer.write(np.full((540,960,3), 30+i, np.uint8))
            writer.release()
            members = [dict(name='角色'+str(i), rectangle=[190+i*120,390,100,100], score=.99)
                       for i in range(5)]
            source = dict(bvid='BV0000000000', url='https://example.com/synthetic',
                title='公主连结 国服 合成活动', pages=[dict(cid=1,part='特别战斗 模式2',duration=5)])
            index = SimpleNamespace(names=[m['name'] for m in members], matrix=np.ones((5,1728),np.float32))
            with patch('pcrscript.tasks.strategy_video.read_text',return_value=[]), \
                 patch('pcrscript.tasks.strategy_video.combat_team',return_value=members):
                report = parse_video_source(source, dict(task_type='event', area='合成活动',
                    difficulty='special', mode=2, parsed_dir=folder), index, api=Mock(),
                    ocr=Mock(), media_fetcher=lambda *a,**k:(path,dict(duration=5)))
            self.assertEqual(event_parties(report, '合成活动', 'special', 2), [])
            trials = event_trial_parties(report, '合成活动', 'special', 2)
            self.assertEqual(len(trials), 1)
            self.assertTrue(all(member.instant for member in trials[0].members))
            self.assertTrue(any('SET未知' in note for note in trials[0].assumptions))
