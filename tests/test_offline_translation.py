import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from backend import history, offline_compact, offline_packs, offline_review, offline_split, text_translation, workflow
from backend.extract import extract
from backend.glossary.loader import Glossary
from backend.models import GlossaryEntry
import test_checkpoint_process


class OfflinePacksTests(unittest.TestCase):
    def test_installing_one_standalone_pack_enables_only_its_four_directions(self):
        from hashlib import sha256
        from zipfile import ZipFile

        code = 'ja-JP'
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            archive = root / 'japanese.zip'
            with ZipFile(archive, 'w') as assets:
                for route in offline_split.route_dirs(code):
                    for name in offline_split.ROUTE_REQUIRED | {'model/source_vocabulary.json'}:
                        assets.writestr(f'{route}/{name}', b'fixture')
                assets.writestr(offline_split.NOTICES, 'test package')
            spec = {'filename': archive.name, 'bytes': archive.stat().st_size,
                    'sha256': sha256(archive.read_bytes()).hexdigest()}
            with (patch.dict(offline_split.SPECS, {code: spec}, clear=True),
                  patch.dict(os.environ, {'STAR_OFFLINE_ARCHIVES': ''}),
                  patch.object(offline_packs, 'local_root', return_value=root / 'profile'),
                  patch.object(offline_compact, 'installed', return_value=None),
                  patch.object(offline_packs, 'urlopen', side_effect=AssertionError('accessed network'))):
                before = next(row for row in offline_packs.status()['languages'] if row['code'] == code)
                self.assertFalse(before['ready'])
                self.assertFalse(before['local'])
                self.assertTrue(before['accepts_archive'])
                wrong_archive = root / 'wrong.zip'
                wrong_archive.write_bytes(b'incorrect package')
                with self.assertRaisesRegex(ValueError, '语言包校验失败'):
                    offline_packs.install(code, archive=str(wrong_archive))
                self.assertFalse((root / 'profile' / 'standalone-ja').exists())
                result = offline_packs.install(code, archive=str(archive))
                self.assertTrue(next(row for row in result['languages'] if row['code'] == code)['ready'])
                for src, dst, route in (('zh-CN','ja-JP','zh-ja'), ('ja-JP','zh-CN','ja-zh'),
                                        ('en-US','ja-JP','en-ja'), ('ja-JP','en-US','ja-en')):
                    self.assertEqual(offline_packs.route(src, dst), [root / 'profile' / 'standalone-ja' / route])
                with self.assertRaisesRegex(ValueError, '安装日语、韩语'):
                    offline_packs.route('zh-CN', 'ko')

                profile=root/'download-profile'
                events=[]
                def download(path,url,size,progress,*,resumable):
                    self.assertEqual(url,offline_split.RELEASE+archive.name+'?download=1')
                    self.assertEqual(size,spec['bytes'])
                    self.assertTrue(resumable)
                    self.assertEqual(offline_packs.status()['download']['phase'],'downloading')
                    path.write_bytes(archive.read_bytes())
                    progress(size,'downloading')
                    events.append(offline_packs.status()['download'])
                with (patch.object(offline_packs,'local_root',return_value=profile),
                      patch.object(offline_packs,'download_file',side_effect=download)):
                    downloaded=offline_packs.install(code)
                self.assertTrue(next(row for row in downloaded['languages'] if row['code']==code)['ready'])
                self.assertEqual(events[0]['downloaded_bytes'],spec['bytes'])
                self.assertFalse((profile/'.standalone-download'/archive.name).exists())

    def test_routes_have_exactly_one_source_to_target_step(self):
        from itertools import permutations

        pack = Path(offline_compact.PACK)
        with (patch.object(offline_compact, 'installed', return_value=pack) as shared,
              patch.object(offline_packs, 'find', side_effect=lambda src, dst: Path(f'{src}-{dst}')) as find):
            for source, target in permutations(offline_packs.CODES, 2):
                with self.subTest(source=source, target=target):
                    find.reset_mock()
                    if (source, target) in offline_packs.CHINESE_CONVERSION:
                        self.assertEqual(offline_packs.route(source, target), ())
                        find.assert_not_called()
                    elif (source in ('zh-CN','en-US') and target in ('ja-JP','ko')
                          or target in ('zh-CN','en-US') and source in ('ja-JP','ko')):
                        self.assertEqual(offline_packs.route(source, target), [pack])
                        find.assert_not_called()
                    elif 'en-US' in (source, target):
                        codes = offline_packs.CODES[source], offline_packs.CODES[target]
                        self.assertEqual(offline_packs.route(source, target), [Path('-'.join(codes))])
                        find.assert_called_once_with(*codes)
                    else:
                        with self.assertRaisesRegex(ValueError, '双向直译'):
                            offline_packs.route(source, target)
                        find.assert_not_called()
            shared.return_value = None
            find.reset_mock()
            with self.assertRaisesRegex(ValueError, '安装日语独立语言包'):
                offline_packs.route('zh-CN', 'ja-JP')
            find.assert_not_called()
            self.assertEqual(offline_packs.route('en-US', 'ja-JP'), [Path('en-ja')])

    def test_install_has_independent_sizes_progress_and_retry(self):
        available = set()
        events = []
        code = 'zh-Hant-TW'
        first, second = offline_packs.english_pairs(code)
        first_size, first_digest = offline_packs.OPTIONAL[first]
        second_size, _ = offline_packs.OPTIONAL[second]

        def find(src, dst):
            return Path(f'{src}-{dst}') if (src, dst) in available else None

        def fetch(root, src, dst, digest, *, expected_size, on_progress):
            pair = src, dst
            self.assertEqual((expected_size, digest), offline_packs.OPTIONAL[pair])
            self.assertEqual(root, Path('fixture'))
            if pair == second and len(events) == 3:
                events.append('failed')
                raise OSError('connection lost')
            for count, phase in ((4, 'downloading'), (expected_size, 'verifying'), (expected_size, 'installing')):
                on_progress(count, phase)
                events.append(offline_packs.status()['download'])
            available.add(pair)

        with (patch.object(offline_packs, 'find', side_effect=find),
              patch.object(offline_packs, 'local_root', return_value=Path('fixture')),
              patch.object(offline_compact, 'installed', return_value=None),
              patch.object(offline_packs, 'fetch', side_effect=fetch) as download):
            before = offline_packs.status()
            self.assertEqual([row['bytes'] for row in before['languages'][1:]],
                             [145241079, *(spec['bytes'] for spec in offline_split.SPECS.values())])
            with self.assertRaisesRegex(ValueError, '检查网络'):
                offline_packs.install(code)
            self.assertIsNone(offline_packs.status()['download'])
            after = offline_packs.install(code)
            self.assertIsNone(after['download'])
            self.assertTrue(next(row['ready'] for row in after['languages'] if row['code'] == code))
            self.assertFalse(any(row['ready'] for row in after['languages'] if row['code'] != code))
            self.assertEqual(events[0], {'code': code, 'downloaded_bytes': 4,
                                       'bytes': first_size + second_size, 'phase': 'downloading'})
            self.assertEqual(events[4]['downloaded_bytes'], first_size + 4)
            self.assertEqual(events[-1]['downloaded_bytes'], first_size + second_size)
            self.assertEqual(events[-1]['phase'], 'installing')
            self.assertEqual(download.call_count, 3)
            self.assertEqual(download.call_args_list[0].args, (Path('fixture'), *first, first_digest))
            self.assertEqual(offline_packs.install(code), after)
            self.assertEqual(download.call_count, 3)

    def test_one_compact_install_enables_all_eight_routes(self):
        root = Path('fixture')
        code = offline_compact.CODE
        with (patch.object(offline_packs, 'local_root', return_value=root),
              patch.object(offline_packs, 'find', return_value=None),
              patch.object(offline_compact, 'installed', return_value=None) as installed,
              patch.object(offline_compact, 'install') as download):
            def complete(path, progress, transfer):
                self.assertEqual(path, root)
                self.assertIs(transfer, offline_packs.download_file)
                self.assertEqual(offline_packs.status()['download']['code'], code)
                progress(offline_compact.DOWNLOAD_BYTES, 'installing')
                self.assertEqual(offline_packs.status()['download']['phase'], 'installing')
                installed.return_value = root / offline_compact.PACK
            download.side_effect = complete
            after = offline_packs.install(code)
            self.assertIsNone(after['download'])
            self.assertTrue(after['languages'][-1]['ready'])
            for source in ('zh-CN','en-US'):
                for target in ('ja-JP','ko'):
                    self.assertEqual(offline_packs.route(source,target), [installed.return_value])
                    self.assertEqual(offline_packs.route(target,source), [installed.return_value])

    def test_short_range_is_retried_and_archive_is_assembled_in_order(self):
        from threading import Lock

        payload = b'0123456789ABCDEF'
        attempts = []
        tracking = Lock()

        def download(request, **_):
            start, stop = map(int, request.get_header('Range').removeprefix('bytes=').split('-'))
            stop = min(stop, len(payload) - 1)
            with tracking:
                truncate = start == 4 and start not in attempts
                attempts.append(start)
            response = io.BytesIO(payload[start:stop if truncate else stop+1])
            response.status = 206
            response.headers = {'Content-Range': f'bytes {start}-{stop}/{len(payload)}'}
            return response

        with (tempfile.TemporaryDirectory() as folder,
              patch.object(offline_packs, 'RANGE_SIZE', 4),
              patch.object(offline_packs, 'urlopen', side_effect=download),
              patch.object(offline_packs, 'unpack', side_effect=lambda archive, *_, **kw: archive.read_bytes())):
            result = offline_packs.fetch(Path(folder), 'ja', 'en')
        self.assertEqual(result, payload)
        self.assertCountEqual(attempts, [0, 4, 4, 8, 12])


class OfflineTranslationTests(unittest.TestCase):
    def setUp(self):
        if not any(row['default'] and row['ready'] for row in offline_packs.status()['languages']):
            self.skipTest('Bundled Argos fixtures require bootstrap-runtime.py')
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        for mock in (patch.dict(os.environ, {'STAR_DATA_DIR': str(self.root/'profile'),
                                             'NOVATERM_DATA_DIR': str(self.root/'profile')}),
                     patch('backend.workflow.LLMClient', side_effect=AssertionError('network model used')),
                     patch('backend.text_translation.LLMClient', side_effect=AssertionError('network model used')),
                     patch('urllib.request.urlopen', side_effect=AssertionError('network used'))):
            mock.start()
            self.addCleanup(mock.stop)

    def result(self, snapshot):
        job = workflow.JOBS[snapshot['id']]
        job['_future'].result(timeout=80)
        self.assertEqual(job['status'], 'complete', job.get('error') or job['result'])
        return job['result']

    def test_offline_documents_in_both_directions(self):
        sources = {
            'zh-en': '请检查控制器连接。每个箱体使用一张KS20C。刷新率为60Hz。',
            'en-zh': 'Please check the controller connection. Use one KS20C per cabinet. The refresh rate is 60 Hz.',
        }
        fixture = test_checkpoint_process.CheckpointProcessTests().source
        for direction, original in sources.items():
            for suffix in ('.docx', '.pptx', '.pdf', '.txt'):
                with self.subTest(direction=direction, format=suffix):
                    folder = self.root / (direction + suffix)
                    folder.mkdir()
                    source = fixture(folder, suffix, [original])
                    before = source.read_bytes()
                    result = self.result(workflow.start({'kind': 'translate', 'paths': [str(source)],
                        'direction': direction, 'translation_engine': 'offline'}))
                    output = result['outputs'][0]
                    self.assertTrue(output['translation_complete'], output['review_items'])
                    self.assertEqual(source.read_bytes(), before)
                    self.assertTrue(output['comparison_id'])
                    self.assertEqual(Path(output['path']).suffix, '.docx' if suffix == '.pdf' else suffix)
                    content = '\n'.join(segment.text for segment in extract(output['path']) if segment.editable)
                    self.assertIn('KS20C', content)
                    self.assertIn('60', content)
                    self.assertIn('connection' if direction == 'zh-en' else '连接', content.lower())

    def test_free_text_retains_model_and_link(self):
        original = '请检查控制器连接。每个箱体使用一张KS20C。详情见 https://example.com/中文'
        result = self.result(text_translation.start({'text': original, 'source_language': 'zh-CN',
            'target_language': 'en-US', 'translation_engine': 'offline'}))
        self.assertTrue(result['complete'])
        self.assertIn('KS20C', result['translation'])
        self.assertIn('https://example.com/中文', result['translation'])
        self.assertIn('connection', result['translation'].lower())

    def test_standalone_does_not_replace_text_with_only_punctuation(self):
        from threading import Event
        from backend import offline_translation

        pack = self.root / 'ja-zh'
        pack.mkdir()
        (pack / 'source.spm').touch()
        with patch.object(offline_translation, '_generate', return_value='。'):
            with self.assertRaisesRegex(ValueError, '未返回可用译文'):
                offline_translation.translate('ネットワーク接続を確認してください。', 'ja-JP', 'zh-CN', [pack], Event())

    def test_chinese_script_conversion_without_language_packs(self):
        from backend import offline_translation
        from threading import Event

        source = '每个箱体安装一张 KS20C。\r\n请检查网络连接，刷新率为 60 Hz。 https://example.com/简体 `网络`'
        expected = '每個箱體安裝一張 KS20C。\r\n請檢查網路連線，重新整理率為 60 Hz。 https://example.com/简体 `网络`'
        with patch.object(offline_packs, 'find', side_effect=AssertionError('searched for a downloadable pack')):
            for src, dst, original, target in (('zh-CN', 'zh-Hant-TW', source, expected),
                                                ('zh-Hant-TW', 'zh-CN', expected, source)):
                with self.subTest(src=src, dst=dst):
                    packs = offline_translation.ready(src, dst)
                    self.assertEqual(packs, ())
                    self.assertEqual(offline_translation.translate(original, src, dst, packs, Event()), target)
                    result = self.result(text_translation.start({'text': original, 'source_language': src,
                        'target_language': dst, 'translation_engine': 'offline'}))
                    self.assertTrue(result['complete'])
                    self.assertEqual(result['translation'].splitlines(), target.splitlines())

    def test_chinese_script_documents_accept_shared_characters_and_save(self):
        examples = [('zh-CN>zh-Hant-TW', '每个箱体安装一张 KS20C。', '每個箱體安裝一張 KS20C。'),
                    ('zh-Hant-TW>zh-CN', '每個箱體安裝一張 KS20C。', '每个箱体安装一张 KS20C。')]
        fixture = test_checkpoint_process.CheckpointProcessTests().source
        for index, (direction, original, expected) in enumerate(examples):
            for suffix in ('.docx', '.pptx', '.pdf', '.xlsx', '.txt'):
                with self.subTest(direction=direction, format=suffix):
                    folder = self.root / f'{index}{suffix}'
                    folder.mkdir()
                    source = fixture(folder, suffix, [original, '中央控制中心'])
                    before = source.read_bytes()
                    combined = suffix == '.docx'
                    snapshot = workflow.start({'kind': 'translate_review' if combined else 'translate', 'paths': [str(source)],
                        'combined_output': 'final', 'direction': direction, 'translation_engine': 'offline'})
                    output = self.result(snapshot)['outputs'][0]
                    self.assertTrue(output['translation_complete'], output['review_items'])
                    self.assertEqual(source.read_bytes(), before)
                    self.assertTrue(output['comparison_id'])
                    self.assertEqual(output['resumed_segments'], 0)
                    content = '\n'.join(segment.text for segment in extract(output['path']) if segment.editable)
                    self.assertIn(expected, content)
                    self.assertIn('中央控制中心', content)

    def test_chinese_script_pptx_retains_colored_terms(self):
        from pptx import Presentation
        from pptx.dml.color import RGBColor
        from pptx.util import Inches

        source = self.root / '颜色.pptx'
        deck = Presentation()
        slide = deck.slides.add_slide(deck.slide_layouts[6])
        box = slide.shapes.add_textbox(Inches(1), Inches(1), Inches(6), Inches(2))
        paragraph = box.text_frame.paragraphs[0]
        term = paragraph.add_run()
        term.text = '网络连接'
        term.font.color.rgb = RGBColor(255, 189, 0)
        term.hyperlink.address = 'https://example.com/简体'
        paragraph.add_run().text = '正常后再启动。'
        deck.save(source)

        result = self.result(workflow.start({'kind': 'translate', 'paths': [str(source)],
            'direction': 'zh-CN>zh-Hant-TW', 'translation_engine': 'offline'}))
        output = Presentation(result['outputs'][0]['path']).slides[0].shapes[0].text_frame.paragraphs[0]
        self.assertEqual(output.text, '網路連線正常後再啟動。')
        self.assertEqual(output.runs[0].text, '網路連線')
        self.assertEqual(output.runs[0].font.color.rgb, RGBColor(255, 189, 0))
        self.assertEqual(output.runs[0].hyperlink.address, 'https://example.com/简体')

    def test_combined_applies_local_terms_and_saves_final_document(self):
        glossary = Glossary([GlossaryEntry('控制器连接', 'controller link', priority=1,
                                           wrong_variants=['controller connection'])])
        fixture = test_checkpoint_process.CheckpointProcessTests().source
        with (patch('backend.workflow.store.load_glossary', return_value=glossary),
              patch('backend.workflow.review_pptx', side_effect=AssertionError('visual model review used'))):
            for suffix in ('.docx', '.pptx', '.pdf'):
                with self.subTest(format=suffix):
                    folder = self.root / suffix.lstrip('.')
                    folder.mkdir()
                    source = fixture(folder, suffix, ['请检查控制器连接。'])
                    before = source.read_bytes()
                    output_mode = 'both' if suffix == '.docx' else 'final'
                    snapshot = workflow.start({'kind': 'translate_review', 'paths': [str(source)],
                        'direction': 'zh-en', 'combined_output': output_mode, 'translation_engine': 'offline',
                        'use_llm': True})
                    result = self.result(snapshot)
                    output = result['outputs'][0]
                    self.assertTrue(output['auto_exported'])
                    self.assertTrue(output['comparison_id'])
                    self.assertEqual(result['automatic_summary']['applied'], 1)
                    self.assertEqual(result['stats']['model_status'], 'not_requested')
                    self.assertEqual(result['stats']['review_processing_status'], 'complete')
                    self.assertFalse(history.resume_options(snapshot['id'])['use_llm'])
                    self.assertEqual(source.read_bytes(), before)
                    text = '\n'.join(segment.text for segment in extract(output['path']))
                    self.assertIn('controller link', text)
                    if output_mode == 'both':
                        self.assertIn('controller connection', extract(output['translation_path'])[0].text)
                    else:
                        self.assertIsNone(output['translation_path'])

    def test_aligned_offline_terms_fix_unlisted_mistranslations_and_keep_parameters(self):
        glossary = Glossary([GlossaryEntry('网口','Ethernet port',priority=1),
            GlossaryEntry('箱体','cabinet',priority=1,variants=['enclosure']),
            GlossaryEntry('色域覆盖度','gamut coverage',priority=1),
            GlossaryEntry('色域','color gamut',priority=1,variants=['colour gamut'],note='显示技术')])
        originals=['LED箱体','色域覆盖度','网口','16×5Gbps网口','Typec/OPT/网口',
                   '箱体','其他设备','色域校准','网口地址','箱体编号']
        draft=['LED Boxes','Colour Overwrite','Net','16x5Gbps portal','Typec/OPT/Webport',
               'enclosure','Net','Colour domain calibration','Network address','KS20C']
        expected=['LED cabinet','gamut coverage','Ethernet port','16x5Gbps Ethernet port',
                  'Typec/OPT/Ethernet port','enclosure','Net','color gamut calibration','Network address','KS20C']
        for suffix in ('.pptx','.docx'):
            folder=self.root/suffix[1:];folder.mkdir()
            source=test_checkpoint_process.CheckpointProcessTests().source(folder,suffix,originals)
            def fixture(text, *args):
                if text in originals:
                    return draft[originals.index(text)]
                return '[ITEM_1] calibration' if text.endswith('校准') else 'unmatched'
            with (patch('backend.workflow.store.load_glossary',return_value=glossary),
                  patch('backend.offline_translation.translate',side_effect=fixture)):
                result=self.result(workflow.start({'kind':'translate_review','paths':[str(source)],
                    'direction':'zh-en','combined_output':'final','translation_engine':'offline'}))
            output=result['outputs'][0]
            self.assertEqual([s.text for s in extract(output['path']) if s.editable],expected)
            self.assertEqual(result['automatic_summary']['applied'],6)

    def test_confirmed_mistranslation_uses_source_label_scope(self):
        from backend.matcher.rules import check_rules
        from backend.models import Segment
        glossary=Glossary([GlossaryEntry('技术标签','technical label',priority=1,
            wrong_variants=['faulty tag'],machine_variants=['tag'])])
        segments=[Segment(id=str(i),file='test.docx',file_path='test.docx',source='text',text=text,
            locator='body/'+str(i),slide=None,para=i) for i,text in enumerate(
                ["It's a faulty tag.",'Check the faulty tag.','faulty tag','tag'])]
        originals={'0':'技术标签','1':'检查技术标签。','2':'其他标签','3':'其他标签'}
        findings=check_rules(segments,glossary,aligned_sources=originals)
        self.assertEqual([(f.segment_id,f.found_text,f.suggested) for f in findings],
            [('0',"It's a faulty tag.",'technical label'),('1','faulty tag','technical label')])
        self.assertEqual(check_rules(segments[-1:],glossary),[])

    def test_offline_alignment_keeps_context_and_reports_unreliable_slots(self):
        from backend.offline_terms import paired_terms
        from backend.models import Segment
        glossary = Glossary([GlossaryEntry('光学模组','optical module',priority=1),
                             GlossaryEntry('周','week',priority=1),
                             GlossaryEntry('场景','preset',priority=1)])
        original=['光学模组已连接','光学模组运行正常','测试周期','场景']
        current=['Vision block is connected','The vision block works','Test period','Scenario']
        segments=[Segment(id=str(i),file='test.docx',file_path='test.docx',source='text',text=value,
                          locator='body/'+str(i),slide=None,para=i) for i,value in enumerate(current)]
        paired={s.id:word for s,word in zip(segments,original)}
        def translate(source):
            return '[ITEM_1] is connected' if source.endswith('已连接') else '[ITEM_1] working normally'
        findings, pending=paired_terms(segments,paired,glossary,{},'zh-CN','en-US',[],translate)
        self.assertEqual([(f.found_text,f.suggested) for f in findings],[('Vision block','optical module')])
        self.assertEqual([item['locator'] for item in pending],['body/1'])
        for invalid in ('is connected','[ITEM_1] [ITEM_1] is connected','[ITEM_2] is connected'):
            findings,pending=paired_terms(segments[:1],paired,glossary,{},'zh-CN','en-US',[],lambda _:invalid)
            self.assertFalse(findings)
            self.assertEqual(len(pending),1)

    def test_combined_unifies_a_paired_short_label_in_word_ppt_and_pdf(self):
        glossary = Glossary([GlossaryEntry('场景','preset',priority=1)])
        fixture = test_checkpoint_process.CheckpointProcessTests().source
        for suffix in ('.docx','.pptx','.pdf'):
            with self.subTest(format=suffix):
                folder=self.root/suffix[1:];folder.mkdir()
                source=fixture(folder,suffix,['场景预设','应用场景','场景'])
                before=source.read_bytes()
                with (patch('backend.workflow.store.load_glossary',return_value=glossary),
                      patch('backend.offline_translation.translate',side_effect=['Preset','Scinario','Scenario'])):
                    result=self.result(workflow.start({'kind':'translate_review','paths':[str(source)],
                        'direction':'zh-en','combined_output':'final','translation_engine':'offline'}))
                self.assertEqual(result['stats']['consistency_hits'],1)
                self.assertEqual(result['automatic_summary']['applied'],1)
                segments=extract(result['outputs'][0]['path'])
                self.assertEqual([s.text for s in segments if s.editable],['Preset','Scenario','Scenario'])
                self.assertEqual(source.read_bytes(),before)

    def test_combined_retains_usable_translation_if_local_review_fails(self):
        source = self.root/'source.txt'
        source.write_text('请检查控制器连接。', encoding='utf-8')
        with patch.object(offline_review, 'review', side_effect=ValueError('测试的离线校对失败')):
            snapshot = workflow.start({'kind':'translate_review', 'paths':[str(source)],
                'direction':'zh-en', 'combined_output':'final', 'translation_engine':'offline'})
            job = workflow.JOBS[snapshot['id']]
            job['_future'].result(timeout=40)
        self.assertEqual(job['status'], 'partial')
        output = job['result']['outputs'][0]
        self.assertFalse(output['staged'])
        self.assertFalse(output.get('auto_exported',False))
        self.assertIn('controller connection', Path(output['path']).read_text(encoding='utf-8'))

    def test_combined_keeps_untranslated_passage_in_a_labelled_draft(self):
        from backend import offline_translation
        source = self.root/'source.txt'
        source.write_text('请检查控制器连接。\n测试未完成的段落。', encoding='utf-8')
        translate = offline_translation.translate

        def translate_with_failure(value, *args):
            if '测试未完成' in value:
                raise ValueError('测试的未译段落')
            return translate(value, *args)

        with patch.object(offline_translation, 'translate', side_effect=translate_with_failure):
            snapshot = workflow.start({'kind':'translate_review', 'paths':[str(source)],
                'direction':'zh-en', 'combined_output':'final', 'translation_engine':'offline'})
            job = workflow.JOBS[snapshot['id']]
            job['_future'].result(timeout=40)
        self.assertEqual(job['status'], 'partial')
        output = job['result']['outputs'][0]
        self.assertTrue(output['draft_pending'])
        self.assertTrue(job['can_resume'])
        self.assertEqual(output['untranslated'], 1)
        text = Path(output['path']).read_text(encoding='utf-8')
        self.assertIn('controller connection', text)
        self.assertIn('测试未完成的段落。', text)


class OfflineReviewTests(unittest.TestCase):
    def test_confirmed_local_multilingual_terms_are_applied_only_as_complete_fields(self):
        from threading import Event
        rows = {'entries': [{'terms': {'zh-CN':'处理器','ja-JP':'プロセッサー'}, 'maintenance': {
            'ja-JP': {'priority':1, 'variants':['プロセッサ'], 'wrong_variants':['処理器']}}}]}
        with (tempfile.TemporaryDirectory() as folder,
              patch.object(offline_review.catalog, 'effective', return_value=rows)):
            path = Path(folder)/'draft.txt'
            path.write_text('処理器\n処理器室\nプロセッサ', encoding='utf-8')
            report = offline_review.review({'path':str(path),'direction':'zh-CN>ja-JP'}, Glossary([]),
                                           Event(), lambda *_:None)
        self.assertEqual([(f.found_text, f.suggested) for f in report['local']['findings']], [('処理器','プロセッサー')])
