"""Local HTTP failures and batched/serial document equivalence; no external service."""
import http.client
import io
import json
import os
import sys
import tempfile
import threading
import time
import unittest
from urllib.error import HTTPError, URLError
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch
from zipfile import ZipFile

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from docx import Document
from pptx import Presentation
from pptx.util import Inches, Pt
from backend.llm.client import LLMClient, LLMUnavailable, LLMRequestFailed
from backend.glossary.loader import Glossary
from backend.translation import translate_file
from backend.matcher import _judge_with_retry, check_segments
from backend.extract import extract
from backend.models import Segment


def reply(content):
    return io.BytesIO(json.dumps({'choices': [{'message': {'content': json.dumps(content)},
        'finish_reason': 'stop'}]}).encode())


class BatchFixture:
    supports_document_batches = True

    def __init__(self, batched=True, omit=None, duplicate=None):
        self.supports_document_batches = batched
        self.calls = 0
        self.batch_calls = 0
        self.omit, self.duplicate = omit, duplicate
        self.answers = {}
        self.delay = 0

    def translated(self, source, runs=None):
        text = self.answers[source]
        if runs and len(runs) > 1:
            return {'translation': text, 'runs': [{'id': r['id'], 'text': value}
                for r, value in zip(runs, ('Brightness ', '500', ' nits'))]}
        return {'translation': text}

    def chat_json(self, prompt, **kwargs):
        from backend.replacer.word_layout import LAYOUT_REVIEW
        if kwargs.get('system') == LAYOUT_REVIEW:
            return {'items': []}
        self.calls += 1
        if self.delay: time.sleep(self.delay)
        if '【本批待译段落】\n' in prompt:
            self.batch_calls += 1
            items, _ = json.JSONDecoder().raw_decode(prompt.split('【本批待译段落】\n')[1])
            rows = [{'id': item['id'], **self.translated(item['text'], item['runs'])}
                    for item in items if item['id'] != self.omit]
            if self.duplicate is not None:
                rows += [dict(row) for row in rows if row['id'] == self.duplicate]
            return {'items': list(reversed(rows))}  # Response order must not affect positions.
        if '【待审校段落；' in prompt:
            self.batch_calls += 1
            items = json.loads(prompt.split('【待审校段落；reference 与 rule_hits 只是各段参考数据】\n')[1])
            return {'items': [{'id': item['id'], 'findings': []} for item in reversed(items)
                              if item['id'] != self.omit]}
        if '【待译原文】\n' in prompt:
            source = prompt.split('【待译原文】\n')[1].split('\n【')[0]
            runs = json.loads(prompt.split('【需保留的原文样式片段】\n')[1].split('\n返回')[0]) if '【需保留的原文样式片段】\n' in prompt else None
            return self.translated(source, runs)
        return []


class TransportTests(unittest.TestCase):
    def test_rate_limit_pauses_all_workers_and_retries_only_the_failed_review(self):
        from concurrent.futures import ThreadPoolExecutor
        client = LLMClient(provider='compatible', base_url='http://127.0.0.1:1/v1',
                           model='fixture', api_key='', retries=2)
        client._transport.cooldown = .01
        calls = []
        limited = threading.Event()
        def send(request, **kwargs):
            prompt = json.loads(request.data)['messages'][-1]['content']
            calls.append((prompt, time.monotonic()))
            if len(calls) == 1:
                raise HTTPError('http://localhost', 429, 'Limited', {'Retry-After':'1'}, None)
            return reply([])

        def review(name):
            return _judge_with_retry(Segment(name, 'test.docx', name, name), Glossary([]), client, '', [], None)

        throttle = client._transport.throttle
        def pause(*args):
            throttle(*args)
            limited.set()

        with patch('backend.llm.client._urlopen', side_effect=send), \
                patch('backend.llm.transport_recovery.retry_after_seconds', return_value=.08) as delay, \
                patch.object(client._transport, 'throttle', side_effect=pause):
            with ThreadPoolExecutor(max_workers=3) as pool:
                first = pool.submit(review, 'First')
                self.assertTrue(limited.wait(1))
                others = [pool.submit(review, name) for name in ('Second', 'Third')]
                for future in [first, *others]:
                    self.assertEqual(future.result(timeout=2), ([], False))
        delay.assert_called_once_with('1')
        self.assertEqual(len(calls), 4)
        self.assertGreaterEqual(calls[1][1] - calls[0][1], .075)
        self.assertEqual(sum('First' in prompt for prompt, _ in calls), 2)

    def test_persistent_rate_limit_is_bounded_and_keeps_retry_after(self):
        client = LLMClient(provider='intranet', api_key='', retries=2)
        client._transport.cooldown = 0
        with patch('backend.llm.client._urlopen', side_effect=HTTPError(
                'http://localhost', 429, 'Limited', {}, None)) as send:
            with self.assertRaises(LLMRequestFailed):
                client.chat_json('fixture')
            self.assertEqual(send.call_count, 3)
            self.assertTrue(client.transport_exhausted())
        client = LLMClient(provider='intranet', api_key='', retries=2)
        with patch('backend.llm.client._urlopen', side_effect=HTTPError(
                'http://localhost', 429, 'Limited', {'Retry-After':'300'}, None)) as send:
            with self.assertRaises(LLMRequestFailed):
                client.chat_json('fixture')
            self.assertEqual(send.call_count, 1)

    def test_response_timeouts_do_not_resend_and_recovery_keeps_the_reason(self):
        client = LLMClient(provider='intranet', api_key='')
        client._transport.cooldown = 0
        with patch('backend.llm.client._urlopen', side_effect=TimeoutError('private detail')) as send:
            for _ in range(3):
                with self.assertRaisesRegex(LLMRequestFailed, '模型响应超时') as failure:
                    client.chat_json('synthetic fixture')
                self.assertEqual(failure.exception.failure_kind, 'response_timeout')
                self.assertNotIn('private', str(failure.exception))
            self.assertEqual(send.call_count, 2)  # one timed-out request and one cooldown probe

    def test_read_timeout_and_unreachable_network_are_distinct(self):
        client = LLMClient(provider='intranet', api_key='', retries=0)
        stream = io.BytesIO()
        with patch.object(stream, 'read', side_effect=TimeoutError), patch('backend.llm.client._urlopen', return_value=stream), \
                self.assertLogs('backend.llm.client') as logs, self.assertRaisesRegex(LLMRequestFailed, '模型响应超时'):
            client.chat_json('synthetic fixture')
        self.assertIn('phase=response_body', logs.output[0])
        for error, message in ((URLError(TimeoutError()), '发送请求超时'), (URLError('unreachable'), '检查 VPN')):
            client = LLMClient(provider='intranet', api_key='', retries=0)
            with patch('backend.llm.client._urlopen', side_effect=error), self.assertRaisesRegex(LLMRequestFailed, message):
                client.chat_json('synthetic fixture')

    def test_real_chunked_disconnect_retries_without_accepting_partial_json(self):
        calls = []
        class Handler(BaseHTTPRequestHandler):
            protocol_version = 'HTTP/1.1'
            def log_message(self, *args): pass
            def do_POST(self):
                self.rfile.read(int(self.headers['Content-Length']))
                calls.append(1)
                self.send_response(200)
                if len(calls) == 1:
                    self.send_header('Transfer-Encoding', 'chunked'); self.end_headers()
                    # A complete-looking body without the terminating chunk is
                    # still incomplete and must be regenerated.
                    data = reply({'translation': 'discard this'}).getvalue()
                    self.wfile.write(('%x\r\n' % len(data)).encode()+data+b'\r\n')
                    self.wfile.flush(); self.close_connection = True
                else:
                    data = reply({'translation': 'Valid English'}).getvalue()
                    self.send_header('Content-Length', str(len(data))); self.end_headers()
                    self.wfile.write(data)
        server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True); thread.start()
        try:
            client = LLMClient(provider='compatible', base_url=f'http://127.0.0.1:{server.server_port}/v1',
                model='fixture', api_key='', retries=1, timeout=2)
            with patch('backend.llm.client.time.sleep'):
                self.assertEqual(client.chat_json('synthetic fixture'), {'translation': 'Valid English'})
            self.assertEqual(len(calls), 2)
        finally: server.shutdown(); server.server_close(); thread.join()

    def test_exhausted_transport_does_not_multiply_review_retries(self):
        client = LLMClient(provider='compatible', base_url='http://127.0.0.1:1/v1', model='fixture', api_key='', retries=1)
        seg = Segment('a', 'test.docx', 'Test text', 'body/0')
        with patch('backend.llm.client._urlopen', side_effect=http.client.IncompleteRead(b'private payload')) as send, \
                patch('backend.llm.client.time.sleep'), self.assertRaises(LLMRequestFailed) as error:
            _judge_with_retry(seg, Glossary([]), client, '', [], None)
        self.assertEqual(send.call_count, 2)
        self.assertNotIn('private', str(error.exception))
        self.assertIn('传输中断', str(error.exception))

    def test_cancel_interrupts_backoff_and_prevents_another_send(self):
        client = LLMClient(provider='compatible', base_url='http://127.0.0.1:1/v1', model='fixture', api_key='')
        client.cancel = threading.Event()
        def broken(*args, **kwargs):
            client.cancel.set(); raise http.client.IncompleteRead(b'')
        with patch('backend.llm.client._urlopen', side_effect=broken) as send, self.assertRaisesRegex(LLMRequestFailed, '取消'):
            client.chat_json('fixture')
        self.assertEqual(send.call_count, 1)

    def test_persistent_disconnect_keeps_completed_translation(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {'NOVATERM_DATA_DIR': tmp}):
            source = Path(tmp)/'source.docx'; doc = Document()
            doc.add_paragraph('亮度500尼特'); doc.add_paragraph('支持图像处理'); doc.save(source)
            original = source.read_bytes()
            client = LLMClient(provider='compatible', base_url='http://127.0.0.1:1/v1', model='fixture', api_key='', retries=1)
            client._transport.cooldown=0;calls=[]
            def send(*args,**kwargs):
                calls.append(1)
                if len(calls)==1:return reply({'translation': 'Brightness 500 nits'})
                raise http.client.IncompleteRead(b'')
            with patch('backend.llm.client._urlopen', side_effect=send), patch('backend.llm.client.time.sleep'):
                result = translate_file(str(source), Glossary([]), None, client=client, workers=1)
            self.assertEqual([p.text for p in Document(result['path']).paragraphs], ['Brightness 500 nits', '支持图像处理'])
            self.assertEqual(result['status'], 'needs_review')
            self.assertEqual(result['needs_review'], 1)
            self.assertEqual(source.read_bytes(), original)
            self.assertEqual(len(calls),5)  # initial success, two tries, one bounded two-try recovery


class BatchTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.root = Path(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)
        self.environment = patch.dict(os.environ, {'NOVATERM_DATA_DIR': str(self.root/'profile')})
        self.environment.start(); self.addCleanup(self.environment.stop)
        for target in ('backend.translation.review_pptx', 'backend.workflow.review_pptx'):
            stub = patch(target, return_value=([], [])); stub.start(); self.addCleanup(stub.stop)

    def document(self, count=8):
        doc = Document(); answers = {}
        for i in range(count):
            text = f'技术说明第{i+1}项'; doc.add_paragraph(text); answers[text] = f'Technical item {i+1}'
        source = self.root/'source.docx'; doc.save(source)
        return source, answers

    def test_quality_translation_uses_individually_validated_paragraphs_even_if_batch_is_supported(self):
        source, answers = self.document()
        for option in ({'omit': '2'}, {'duplicate': '2'}):
            model = BatchFixture(**option); model.answers = answers
            result = translate_file(str(source), Glossary([]), None, client=model)
            self.assertEqual(model.calls, len(answers))
            self.assertEqual(model.batch_calls, 0)
            self.assertEqual([p.text for p in Document(result['path']).paragraphs], list(answers.values()))
            self.assertEqual(result['needs_review'], 0)

    def test_batch_and_serial_pptx_parts_match_including_styles_geometry_and_images(self):
        deck = Presentation(); answers = {}
        from PIL import Image
        image = self.root/'picture.png'; Image.new('RGB', (80, 60), 'blue').save(image)
        for page in range(2):
            slide = deck.slides.add_slide(deck.slide_layouts[6])
            slide.shapes.add_picture(str(image), Inches(7), Inches(1), width=Inches(1))
            for i in range(8):
                box = slide.shapes.add_textbox(Inches(.2), Inches(.2+i*.7), Inches(6), Inches(.6))
                paragraph = box.text_frame.paragraphs[0]
                if i == 0:
                    for text, bold in [('亮度', False), ('500', True), ('尼特', False)]:
                        run = paragraph.add_run(); run.text = text; run.font.bold = bold
                        run.font.name = 'Arial'; run.font.size = Pt(18)
                    answers['亮度500尼特'] = 'Brightness 500 nits'
                else:
                    text = f'技术说明第{page*8+i}项'; paragraph.text = text
                    answers[text] = f'Technical item {page*8+i}'
        source = self.root/'source.pptx'; deck.save(source); original = source.read_bytes()
        outputs, calls = [], []
        for enabled in (False, True):
            model = BatchFixture(enabled); model.answers = answers
            result = translate_file(str(source), Glossary([]), None, self.root/str(enabled), client=model)
            outputs.append(result['path']); calls.append(model.calls)
            self.assertEqual(result['remaining_chinese'], [])
            self.assertEqual(result['needs_review'], 0)
        with ZipFile(outputs[0]) as serial, ZipFile(outputs[1]) as batch:
            self.assertEqual(set(serial.namelist()), set(batch.namelist()))
            self.assertTrue(all(serial.read(name) == batch.read(name) for name in serial.namelist()))
        self.assertEqual(source.read_bytes(), original)
        self.assertEqual(calls[1], calls[0])

    def test_review_uses_independent_paragraph_requests_even_if_batches_are_supported(self):
        source, answers = self.document()
        doc = Document(source)
        for paragraph, text in zip(doc.paragraphs, answers.values()): paragraph.text = text
        doc.save(source); segments = extract(str(source))
        model = BatchFixture(omit=segments[2].id)
        findings, stats = check_segments(segments, Glossary([]), client=model)
        self.assertEqual(model.calls, len(segments))
        self.assertEqual(model.batch_calls, 0)
        self.assertEqual(stats['judged'], len(segments))
        self.assertEqual(stats['model_status'], 'complete')
        self.assertEqual(findings, [])

    def test_combined_batches_retry_only_missing_id_and_skip_protected_addresses(self):
        from backend.document_translation_policy import combined_processing
        source, answers = self.document()
        doc = Document(source)
        for paragraph, text in zip(doc.paragraphs, answers.values()):
            paragraph.text = text
        doc.add_paragraph('https://example.org/docs')
        doc.save(source)
        segments = extract(str(source))
        model = BatchFixture(omit=segments[2].id)
        progress = []
        with combined_processing(True):
            findings, stats = check_segments(segments, Glossary([]), client=model,
                                             progress=lambda done,total,*_:progress.append(done))
        self.assertEqual(model.batch_calls, 2)
        self.assertEqual(model.calls, 3)
        self.assertEqual(stats['judged'], len(answers))
        self.assertEqual(stats['model_status'], 'complete')
        self.assertEqual(progress, list(range(len(answers)+1)))
        self.assertEqual(findings, [])

    def test_batch_review_cannot_move_a_finding_to_another_paragraph(self):
        from backend.matcher.batch import review_batch
        segments = [Segment(str(i), 'test.pptx', text, f'slide1/shape{i}/p0', slide=1)
                    for i, text in enumerate(['Correct heading', 'pythsical output'])]
        class Model:
            def chat_json(self, *args, **kwargs):
                finding = {'found': 'pythsical', 'suggested': 'physical', 'kind': 'format'}
                return {'items': [{'id': '0', 'findings': [finding]}, {'id': '1', 'findings': [finding]}]}
        values = review_batch([(seg, '', []) for seg in segments], Glossary([]), Model(), '')
        self.assertNotIn('0', values)  # Invalid paragraph coverage must be retried, not marked clean.
        self.assertEqual(values['1'][0][0]['suggested'], 'physical')

    def test_thinking_is_used_only_for_failed_ppt_repairs(self):
        from backend.translation import mapped_translation
        group=[{'id':0,'text':'分辨率3840×2160'}]
        segment=Segment('p','fixture.pptx',group[0]['text'],'slide1/shape1/p0',slide=1)
        class Repair:
            supports_thinking_mode=True
            def __init__(self):self.calls=[]
            def chat_json(self,prompt,system='',**kwargs):
                if system.startswith('只核对当前段落'):
                    self.calls.append(kwargs)
                    return {'severity':'critical','source_evidence':'3840×2160',
                            'target_evidence':'1920 x 1080','reason':'分辨率改变'}
                self.calls.append(kwargs)
                return {'translation':'' if len(self.calls)==1 else 'Resolution 3840 x 2160'}
        client=Repair()
        result,_=mapped_translation(client,'fixture',group[0]['text'],group,None,segment=segment)
        self.assertEqual(''.join(r['text'] for r in result),'Resolution 3840 x 2160')
        self.assertNotIn('thinking',client.calls[0])
        self.assertTrue(client.calls[1]['thinking'])
        segment.file='fixture.docx';client=Repair()
        mapped_translation(client,'fixture',group[0]['text'],group,None,segment=segment)
        self.assertTrue(all('thinking' not in call for call in client.calls))

    def test_batch_keeps_each_paragraphs_full_reference_and_glossary(self):
        from backend.translation_batch import translate_batch
        from backend.matcher.batch import review_batch
        from backend.document_context import DocumentContext
        segments=[Segment(str(i),'fixture.pptx','技术说明'+str(i),'slide1/shape'+str(i)+'/p0',slide=1) for i in range(2)]
        class References:
            def context(self,seg,ordinal):return ('reference-'+str(ordinal)+' ')*750
        class Recorder:
            def __init__(self):self.prompts=[]
            def chat_json(self,prompt,**kwargs):self.prompts.append(prompt);return {'items':[]}
        entries=[(i,seg,[{'id':0,'text':seg.text}]) for i,seg in enumerate(segments)]
        references=References();client=Recorder()
        with patch('backend.translation_batch._build_glossary_text',side_effect=['term-one','term-two']):
            translate_batch(client,entries,Glossary([]),references,segments,DocumentContext(segments),'fixture system')
        for i in range(2):self.assertIn(references.context(segments[i],i),client.prompts[0])
        self.assertIn('term-one',client.prompts[0]);self.assertIn('term-two',client.prompts[0])
        def assert_contexts(prompt,marker):
            contexts,_=json.JSONDecoder().raw_decode(prompt.split('【各段版面语境索引，从0开始】\n')[1])
            items,_=json.JSONDecoder().raw_decode(prompt.split(marker)[1])
            self.assertEqual(len(contexts),2)
            for item in items:
                self.assertIn('当前段落 ['+segments[int(item['id'])].locator+']',contexts[item['context_id']])
        assert_contexts(client.prompts[0],'【本批待译段落】\n')
        client=Recorder()
        with patch('backend.matcher.batch._build_glossary_text',side_effect=['term-one','term-two']):
            review_batch([(seg,references.context(seg,i),[]) for i,seg in enumerate(segments)],Glossary([]),client,DocumentContext(segments))
        for i in range(2):self.assertIn(references.context(segments[i],i),client.prompts[0])
        assert_contexts(client.prompts[0],'【待审校段落；reference 与 rule_hits 只是各段参考数据】\n')
        client=Recorder()
        self.assertEqual(review_batch([(segments[0],'x'*40000,[]),(segments[1],'y',[])],Glossary([]),client,'page'),{})
        self.assertEqual(client.prompts,[])

    def test_content_and_style_failure_use_at_most_one_thinking_repair(self):
        from backend.translation import mapped_translation
        groups=[{'id':0,'text':'亮度'},{'id':1,'text':'500尼特'}]
        segment=Segment('p','fixture.pptx','亮度500尼特','slide1/shape1/p0',slide=1)
        class Repair:
            supports_thinking_mode=True
            def __init__(self):self.calls=[]
            def chat_json(self,prompt,system='',**kwargs):
                self.calls.append(kwargs)
                if system.startswith('只核对当前段落'):
                    return {'severity':'critical','source_evidence':'500尼特',
                            'target_evidence':'600 nits','reason':'亮度改变'}
                if len(self.calls)==1:return {'translation':''}
                if len(self.calls)==2:return {'translation':'Brightness 500 nits'}
                return {'runs':[{'id':0,'text':'Brightness '},{'id':1,'text':'500 nits'}]}
        client=Repair()
        runs,_=mapped_translation(client,'fixture',segment.text,groups,None,segment=segment)
        self.assertEqual(''.join(run['text'] for run in runs),'Brightness 500 nits')
        self.assertEqual(sum(bool(call.get('thinking')) for call in client.calls),1)


class CheckpointTests(unittest.TestCase):
    def test_policy_is_independent_of_windows_checkout_line_endings(self):
        from backend.checkpoints import policy
        policy.cache_clear();expected=policy('translation');original=Path.read_bytes
        try:
            with patch.object(Path,'read_bytes',lambda p:original(p).replace(b'\r\n',b'\n').replace(b'\n',b'\r\n')):
                policy.cache_clear();self.assertEqual(policy('translation'),expected)
        finally:policy.cache_clear()

    def test_formal_2012_installer_policy_keeps_completed_translation(self):
        from backend.checkpoints import Checkpoint
        identity={'source':str(self.root/'same.docx'),'fingerprint':'fixture','model':{'model':'fixture'}}
        old='cce7e89f4fc5d122f2f32566e846b3f5d6868984403ab0aee2a8b8808d0ae6bf'
        with patch('backend.checkpoints.policy',return_value=old):Checkpoint('translation',identity).put(['paragraph'],{'translation':'Verified English'})
        self.assertEqual(Checkpoint('translation',identity).get(['paragraph'])['translation'],'Verified English')
    def test_shipped_2012_checkpoints_are_revalidated_without_losing_identity(self):
        from backend.checkpoints import Checkpoint
        identity={'source':str(self.root/'same.docx'),'fingerprint':'fixture','model':{'model':'fixture'}}
        old='20631795cfac42022cdebcb50c6f52e8d44cdf72d7dfbc51129d27399cd58c47'
        with patch('backend.checkpoints.policy',return_value=old):Checkpoint('translation',identity).put(['paragraph'],{'translation':'Verified English'})
        self.assertEqual(Checkpoint('translation',identity).get(['paragraph'])['translation'],'Verified English')
        self.assertIsNone(Checkpoint('translation',{**identity,'fingerprint':'changed'}).get(['paragraph']))
        self.assertIsNone(Checkpoint('translation',{**identity,'model':{'model':'other'}}).get(['paragraph']))
    def test_shipped_2011_checkpoints_keep_connection_and_source_identity(self):
        from backend.checkpoints import Checkpoint
        identity={'source':str(self.root/'same.docx'),'fingerprint':'fixture','model':{'model':'fixture'}}
        old='e70d058be4e421fe6cc5ed3f7fee27bdd31e342576ce3d47145039279f088bf5'
        with patch('backend.checkpoints.policy',return_value=old):Checkpoint('translation',identity).put(['paragraph'],{'translation':'Verified English'})
        self.assertEqual(Checkpoint('translation',identity).get(['paragraph'])['translation'],'Verified English')
        self.assertIsNone(Checkpoint('translation',{**identity,'fingerprint':'changed'}).get(['paragraph']))
    def test_shipped_2013_checkpoints_survive_calendar_validation_improvements(self):
        from backend.checkpoints import Checkpoint
        identity={'source':str(self.root/'same.docx'),'fingerprint':'fixture','model':{'model':'fixture'}}
        old='e3803df46fe2e75c773fb753ac815277ea9bdf6d9fcba0df316833dc855671ad'
        with patch('backend.checkpoints.policy',return_value=old):Checkpoint('translation',identity).put(['paragraph'],{'translation':'Verified English'})
        self.assertEqual(Checkpoint('translation',identity).get(['paragraph'])['translation'],'Verified English')
        self.assertIsNone(Checkpoint('translation',{**identity,'fingerprint':'changed'}).get(['paragraph']))
        self.assertIsNone(Checkpoint('translation',{**identity,'model':{'model':'other'}}).get(['paragraph']))
    def test_shipped_2014_checkpoints_survive_unit_validation_improvements(self):
        from backend.checkpoints import Checkpoint
        identity={'source':str(self.root/'same.docx'),'fingerprint':'fixture','model':{'model':'fixture'}}
        old='d52442f83508e6b572652942e65ca8199efeed7f0cd2e8555df75a01c21b15fa'
        with patch('backend.checkpoints.policy',return_value=old):Checkpoint('translation',identity).put(['paragraph'],{'translation':'Verified English'})
        self.assertEqual(Checkpoint('translation',identity).get(['paragraph'])['translation'],'Verified English')
        self.assertIsNone(Checkpoint('translation',{**identity,'fingerprint':'changed'}).get(['paragraph']))
    def test_full_paragraph_repair_checkpoint_is_used_before_splitting_soft_breaks(self):
        from backend.checkpoints import open_checkpoint,translation_key
        from backend.glossary.store import fingerprint
        from backend.extract.office import open_office
        from backend.replacer.styled_text import style_groups,slice_groups
        doc=Document();doc.add_paragraph('亮度500尼特\n支持图像处理');doc.save(self.source)
        client=self.client();segment=extract(str(self.source))[0];_,paragraphs,_=open_office(str(self.source))
        groups=slice_groups(style_groups(paragraphs[0][1]),0,len(segment.text),visual_keys=True)
        checkpoint=open_checkpoint('translation',{'source':os.path.normcase(os.path.abspath(self.source)),
            'fingerprint':fingerprint(self.source),'mode':'faithful'},self.glossary,None,client)
        text='Brightness 500 nits\nSupports image processing'
        checkpoint.put(translation_key(segment,segment.text,groups),{'translation':text,'runs':[{'id':groups[0]['id'],'text':text}],'needs_style':False})
        with patch('backend.llm.client._urlopen',side_effect=AssertionError('Completed paragraph must not be retransmitted')):
            result=self.translate(client)
        self.assertTrue(result['translation_complete']);self.assertEqual(result['resumed_segments'],1)
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.root=Path(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)
        env=patch.dict(os.environ,{'NOVATERM_DATA_DIR':str(self.root/'profile')})
        env.start();self.addCleanup(env.stop)
        self.source=self.root/'original.docx';doc=Document()
        doc.add_paragraph('亮度500尼特');doc.add_paragraph('支持图像处理');doc.save(self.source)
        self.glossary=Glossary([])

    def client(self,model='fixture'):
        client = LLMClient(provider='compatible',base_url='http://127.0.0.1:1/v1',model=model,api_key='',retries=0)
        # These fixtures count translation and proofreading calls only. A
        # batch-capable client also submits a separate Word layout request.
        client.supports_document_batches = False
        return client

    def translate(self,client):
        return translate_file(str(self.source),self.glossary,None,client=client,workers=1,cancel=getattr(client,'cancel',None))

    def interrupted(self,cancel=False):
        client=self.client();client.cancel=threading.Event()
        def send(*args,**kwargs):
            if not getattr(send,'done',False):
                send.done=True
                if cancel:client.cancel.set()
                return reply({'translation':'Brightness 500 nits'})
            raise http.client.IncompleteRead(b'')
        with patch('backend.llm.client._urlopen',side_effect=send):
            if cancel:
                from backend.translation import Cancelled
                with self.assertRaises(Cancelled):self.translate(client)
            else:self.translate(client)

    def test_new_client_restores_successful_translation_after_disconnect_or_cancel(self):
        for cancelled in (False,True):
            with self.subTest(cancelled=cancelled):
                # Separate profiles make both cases exercise their first request.
                with patch.dict(os.environ,{'NOVATERM_DATA_DIR':str(self.root/str(cancelled))}):
                    self.interrupted(cancelled)
                    with patch('backend.llm.client._urlopen',return_value=reply({'translation':'Supports image processing'})) as send:
                        result=self.translate(self.client())
                    self.assertEqual(send.call_count,1)
                    self.assertEqual(result['resumed_segments'],1)
                    self.assertEqual(result['needs_review'],0)
                    self.assertEqual([p.text for p in Document(result['path']).paragraphs],['Brightness 500 nits','Supports image processing'])

    def test_changed_source_glossary_or_model_invalidates_old_translation(self):
        from backend.models import GlossaryEntry
        for change in ('source','glossary','model'):
            with self.subTest(change=change),patch.dict(os.environ,{'NOVATERM_DATA_DIR':str(self.root/change)}):
                self.glossary=Glossary([]);self.interrupted()
                if change=='source':
                    doc=Document(self.source);doc.paragraphs[0].text='亮度600尼特';doc.save(self.source)
                if change=='glossary':self.glossary=Glossary([GlossaryEntry('图像处理','image processing',priority=1)])
                brightness='600' if change=='source' else '500'
                with patch('backend.llm.client._urlopen',side_effect=[reply({'translation':'Brightness '+brightness+' nits'}),
                        reply({'translation':'Supports image processing'})]) as send:
                    result=self.translate(self.client('new-model' if change=='model' else 'fixture'))
                self.assertEqual(send.call_count,2)
                self.assertEqual(result['resumed_segments'],0)
                if change=='source':
                    doc=Document(self.source);doc.paragraphs[0].text='亮度500尼特';doc.save(self.source)

    def test_review_resumes_confirmed_hits_and_clean_paragraphs_without_applying_suggestions(self):
        doc=Document(self.source);doc.paragraphs[0].text='pythsical output';doc.paragraphs[1].text='Image processing';doc.save(self.source)
        segments=extract(str(self.source))
        finding={'found':'pythsical','suggested':'physical','kind':'format','reason':'拼写错误'}
        with patch('backend.llm.client._urlopen',side_effect=[reply([finding]),http.client.IncompleteRead(b'')]):
            hits,stats=check_segments(segments,self.glossary,client=self.client(),workers=1)
        self.assertEqual(stats['model_status'],'partial')
        self.assertEqual(stats['judged'],1)
        with patch('backend.llm.client._urlopen',return_value=reply([])) as send:
            hits,stats=check_segments(segments,self.glossary,client=self.client(),workers=1)
        self.assertEqual(send.call_count,1)
        self.assertEqual(stats['resumed_segments'],1)
        self.assertEqual(stats['model_status'],'complete')
        self.assertEqual(hits[0].suggested,'physical');self.assertFalse(hits[0].applied)
        with patch('backend.llm.client._urlopen') as send:
            _,stats=check_segments(segments,self.glossary,client=self.client(),workers=1)
        send.assert_not_called();self.assertEqual(stats['resumed_segments'],2)
        self.assertEqual(Document(self.source).paragraphs[0].text,'pythsical output')

    def test_repaired_ppt_draft_rechecks_changed_page_without_resending_other_pages(self):
        from backend.task_resume import activate
        paths = []
        for texts in (('HDMI link latency', 'Distributed link'), ('HDMI latency and stability', 'Distributed link')):
            deck = Presentation()
            for text in texts:
                slide = deck.slides.add_slide(deck.slide_layouts[6])
                slide.shapes.add_textbox(Inches(1), Inches(1), Inches(5), Inches(1)).text = text
            path = self.root / f'draft-{len(paths)}.pptx'
            deck.save(path); paths.append(path)
        with activate('explicit-resume'):
            with patch('backend.llm.client._urlopen', side_effect=[reply([]), reply([])]) as send:
                check_segments(extract(str(paths[0])), self.glossary, client=self.client(), workers=1, checkpoint_origin='source.pptx')
            self.assertEqual(send.call_count, 2)
            with patch('backend.llm.client._urlopen', side_effect=[reply([])]) as send:
                _, stats = check_segments(extract(str(paths[1])), self.glossary, client=self.client(), workers=1, checkpoint_origin='source.pptx')
            self.assertEqual(send.call_count, 1)
            self.assertEqual(stats['resumed_segments'], 1)
            self.assertEqual(stats['model_status'], 'complete')

    def test_repaired_word_draft_keeps_review_after_the_affected_neighborhood(self):
        from backend.references import ReferenceIndex
        from backend.task_resume import activate

        originals=Document()
        draft=Document()
        for position in range(24):
            originals.add_paragraph(f'关于实验样品的原始记录 {position}')
            draft.add_paragraph(f'Sample description {position}')
        originals.save(self.source)
        path=self.root/'word-review.docx'
        draft.save(path)
        segments=extract(str(path))
        repaired=segments[3]
        references=ReferenceIndex([str(self.source)],self.glossary,{str(path):str(self.source)})
        requests=[]

        def send(request,**kwargs):
            prompt=json.loads(request.data)['messages'][-1]['content']
            requests.append(prompt.split('【待审校段落】\n',1)[1].split('\n',1)[0])
            return reply([])

        with activate('resume-word-neighborhood'),patch('backend.llm.client._urlopen',side_effect=send):
            # Populate the previous preview's ordinal-based request keys.
            check_segments([segment for segment in segments if segment is not repaired],self.glossary,
                client=self.client(),workers=1,references=references,checkpoint_origin=str(self.source))
            self.assertEqual(len(requests),23)
            requests.clear()
            _,stats=check_segments(segments,self.glossary,client=self.client(),workers=1,references=references,
                checkpoint_origin=str(self.source),repaired_locations={repaired.locator})
        self.assertEqual(requests,[segment.text for segment in segments[:12]])
        self.assertEqual(stats['resumed_segments'],12)
        self.assertEqual(stats['model_status'],'complete')

    def test_previous_preview_draft_survives_a_changed_review_policy(self):
        from backend import checkpoints,document_resume
        from backend.task_resume import activate

        context={'files':'verified-source'}
        current_policy=checkpoints.policy
        earlier_versions=(('zh-en',checkpoints.PREVIEW_BEFORE_SCOPED_REVIEW),('zh-CN>ja-JP',checkpoints.SHIPPED_255))
        for direction,earlier in earlier_versions:
            with self.subTest(direction=direction),activate(direction):
                options={'kind':'translate_review','_checkpoint_session':direction,'direction':direction,
                         '_automatic_combined':True,'_client':self.client()}

                def earlier_policy(stage):
                    return earlier.get(stage) or current_policy(stage)

                with patch('backend.checkpoints.policy',side_effect=earlier_policy), \
                        patch('backend.document_resume.policy',side_effect=earlier_policy):
                    previous=document_resume.open_progress(self.source,options,context)
                    output={'path':str(self.source),'translation_complete':False}
                    document_resume.remember_stage(previous,'translated',output)
                resumed=document_resume.open_progress(self.source,options,context)
                self.assertEqual(document_resume.saved_stage(resumed,'translated')['output'],output)

    def test_history_restores_settings_but_never_credentials(self):
        from backend import history
        data={'kind':'translate_review','paths':[str(self.source)],'references':[],
              'pairs':{},'combined_output':'final','workers':3,'translation_mode':'faithful',
              '_client':self.client(),'api_key':'must-not-persist'}
        history.begin('resume-fixture',data)
        restored=history.resume_options('resume-fixture')
        self.assertEqual(restored['combined_output'],'final');self.assertEqual(restored['workers'],3)
        self.assertNotIn('must-not-persist',json.dumps(history.query()))
        self.assertNotIn('_client',restored)

    def test_combined_final_only_resume_reuses_translation_and_review_in_new_job(self):
        from backend import workflow
        before=self.source.read_bytes()
        def run(ident,client):
            job={'id':ident,'kind':'translate_review','status':'running','percent':0,'error':'','cancel':threading.Event()}
            data={'kind':'translate_review','paths':[str(self.source)],'references':[],
                'output_dir':str(self.root/'output'),'combined_output':'final','workers':1,'_client':client}
            if ident=='resume-attempt':
                from backend import history
                data={**history.resume_options('first-attempt'),'_client':client}
            with patch('backend.workflow.store.load_glossary',return_value=self.glossary):workflow.run(job,data)
            return job
        responses=[reply({'translation':'Brightness 500 nits'}),reply({'translation':'Supports image processing'}),reply([]),http.client.IncompleteRead(b'')]
        with patch('backend.llm.client._urlopen',side_effect=responses):first=run('first-attempt',self.client())
        self.assertEqual(first['result']['stats']['model_status'],'partial')
        self.assertTrue(first['result']['outputs'][0]['auto_exported'])
        with patch('backend.llm.client._urlopen',return_value=reply([])) as send, \
                patch('backend.workflow.translate_file',side_effect=AssertionError('Do not replay completed translation')):
            second=run('resume-attempt',self.client())
        self.assertEqual(send.call_count,1)
        self.assertEqual(second['result']['outputs'][0]['resumed_segments'],2)
        self.assertEqual(second['result']['stats']['resumed_segments'],1)
        self.assertEqual(second['result']['stats']['model_status'],'complete')
        self.assertNotEqual(first['result']['outputs'][0]['path'],second['result']['outputs'][0]['path'])
        self.assertEqual(self.source.read_bytes(),before)
        self.assertEqual(len(list((self.root/'output').glob('*.docx'))),2)

    def test_combined_stops_before_review_when_recovery_probe_fails(self):
        from backend import workflow
        client = self.client()
        client._transport.cooldown = 0
        job = {'id':'offline-probe', 'kind':'translate_review', 'status':'running',
               'percent':0, 'error':'', 'cancel':threading.Event()}
        options = {'kind':'translate_review', 'paths':[str(self.source)], 'workers':1,
                   'combined_output':'final', '_automatic_combined':True, '_client':client}
        def send(*args, **kwargs):
            if not client._transport.epoch:
                return reply({'translation':'Brightness 500 nits'})
            raise HTTPError('http://localhost', 503, 'Unavailable', {}, None)

        with patch('backend.workflow.store.load_glossary', return_value=self.glossary), \
                patch('backend.llm.client._urlopen', side_effect=send), \
                patch('backend.workflow.auto_review') as review:
            workflow.run(job, options)
        review.assert_not_called()
        self.assertEqual(job['status'], 'partial')
        self.assertTrue(job['can_resume'])
        output = job['result']['outputs'][0]
        self.assertTrue(output['draft_pending'])
        self.assertEqual([p.text for p in Document(output['path']).paragraphs],
                         ['Brightness 500 nits', '支持图像处理'])

    def test_combined_resume_repairs_only_remaining_text_in_the_saved_draft(self):
        from backend import history, workflow
        def run(job_id, options):
            job={'id':job_id,'kind':'translate_review','status':'running','percent':0,'error':'','cancel':threading.Event()}
            client=self.client();client._transport.cooldown=0
            with patch('backend.workflow.store.load_glossary',return_value=self.glossary):
                workflow.run(job,{**options,'_client':client})
            return job
        def first_reply(request,**kwargs):
            prompt=json.loads(request.data)['messages'][-1]['content']
            if '【待审校段落】' in prompt:
                return reply([])
            if '【待译原文】\n亮度500尼特' in prompt:
                return reply({'translation':'Brightness 500 nits'})
            return reply({'translation':'支持图像处理'})
        ppt=self.root/'fixture.pptx';deck=Presentation()
        for text in ('亮度500尼特','支持图像处理'):
            slide=deck.slides.add_slide(deck.slide_layouts[6])
            slide.shapes.add_textbox(Inches(1), Inches(1), Inches(5), Inches(1)).text=text
        deck.save(ppt)
        for source in (self.source,ppt):
            with self.subTest(source=source.suffix),patch('backend.workflow.review_pptx',return_value=([],[])):
                before=source.read_bytes();ident='first'+source.suffix
                options={'kind':'translate_review','paths':[str(source)],'references':[],
                         'output_dir':str(self.root/'output'),'combined_output':'final','workers':1}
                with patch('backend.llm.client._urlopen',side_effect=first_reply):first=run(ident,options)
                self.assertTrue(first['result']['outputs'][0]['draft_pending'])
                self.assertEqual(first['result']['stats']['judged'],1)
                calls=[]
                def resume_reply(request,**kwargs):
                    prompt=json.loads(request.data)['messages'][-1]['content']
                    if '【待审校段落】' in prompt:
                        calls.append(('review',prompt.split('【待审校段落】\n',1)[1].split('\n',1)[0]))
                        return reply([])
                    calls.append(('translate',json.loads(prompt)['待译原文']))
                    return reply({'translation':'Supports image processing'})
                with patch('backend.workflow.translate_file',side_effect=AssertionError('Do not rebuild the source draft')), \
                        patch('backend.llm.client._urlopen',side_effect=resume_reply):
                    second=run('resume'+source.suffix,history.resume_options(ident))
                self.assertEqual(second['status'],'complete',second.get('error'))
                expected=[('translate','支持图像处理')]
                if source==self.source:expected.append(('review','Brightness 500 nits'))
                self.assertEqual(calls,expected+[('review','Supports image processing')])
                output=second['result']['outputs'][0]
                self.assertEqual(output['translated'],2)
                self.assertFalse(any('待核对' in w['reason'] for w in output['warnings']))
                final=output['path']
                self.assertEqual([segment.text for segment in extract(final) if segment.editable],
                    ['Brightness 500 nits','Supports image processing'])
                if source==ppt:
                    partial=first['result']['outputs'][0]['path']
                    with ZipFile(partial) as previous, ZipFile(final) as current:
                        self.assertEqual(previous.read('ppt/slides/slide1.xml'),current.read('ppt/slides/slide1.xml'))
                self.assertEqual(source.read_bytes(),before)

    def test_dual_output_keeps_each_repair_and_only_retries_a_missing_initial_save(self):
        translations={'亮度500尼特':'Brightness 500 nits','支持图像处理':'Supports image processing',
                      '支持信号备份':'Supports signal backup'}
        document=Document(self.source)
        document.add_paragraph('支持信号备份');document.save(self.source)
        ppt=self.root/'dual.pptx';deck=Presentation()
        for text in translations:
            slide=deck.slides.add_slide(deck.slide_layouts[6])
            slide.shapes.add_textbox(Inches(1),Inches(1),Inches(6),Inches(1)).text=text
        deck.save(ppt)
        for source in (self.source,ppt):
            with self.subTest(format=source.suffix),patch('backend.workflow.review_pptx',return_value=([],[])):
                self.check_dual_resume(source,translations)

    def check_dual_resume(self, source, translations):
        from backend import history, workflow
        before=source.read_bytes()
        options={'kind':'translate_review','paths':[str(source)],'references':[],
                 'output_dir':str(self.root/'output'),'combined_output':'both','workers':1}

        def run(ident, opts, *, failing=()):
            job={'id':ident+source.suffix,'kind':'translate_review','status':'running','percent':0,'error':'','cancel':threading.Event()}
            client=self.client();client._transport.cooldown=0
            calls=[]
            def send(request,**_):
                prompt=json.loads(request.data)['messages'][-1]['content']
                if '【待审校段落】' in prompt:
                    text=prompt.split('【待审校段落】\n',1)[1].split('\n',1)[0]
                    calls.append(('review',text))
                    return reply([{'kind':'term','found':'Brightness','suggested':'Luminance','reason':'标准术语'}]
                                 if text=='Brightness 500 nits' else [])
                text=(json.loads(prompt)['待译原文'] if prompt.startswith('{') else
                      prompt.split('【待译原文】\n',1)[1].split('\n【',1)[0])
                calls.append(('translate',text))
                if text in failing:raise TimeoutError()
                return reply({'translation':translations[text]})
            with patch('backend.workflow.store.load_glossary',return_value=self.glossary), \
                    patch('backend.llm.client._urlopen',side_effect=send):
                workflow.run(job,{**opts,'_client':client})
            return job,calls

        first,_=run('dual-first',options,failing=('支持图像处理','支持信号备份'))
        self.assertEqual(first['status'],'partial')
        second,_=run('dual-first-resume',history.resume_options(first['id']),failing=('支持信号备份',))
        self.assertEqual(second['result']['outputs'][0]['untranslated'],1)
        with patch('backend.workflow.publish_translation_copy',side_effect=OSError('Synthetic save failure')):
            third,calls=run('dual-second-resume',history.resume_options(second['id']))
        self.assertEqual([text for stage,text in calls if stage=='translate'],['支持信号备份'])
        output=third['result']['outputs'][0];final=Path(output['path']);final_bytes=final.read_bytes()
        self.assertTrue(output['initial_pending']);self.assertTrue(third['can_resume'])
        self.assertEqual(output['translated'],3)
        self.assertEqual([segment.text for segment in extract(final) if segment.editable],
                         ['Luminance 500 nits','Supports image processing','Supports signal backup'])

        fourth,calls=run('dual-only-initial',history.resume_options(third['id']))
        repaired=fourth['result']['outputs'][0]
        self.assertEqual(calls,[])
        self.assertEqual(fourth['status'],'complete');self.assertFalse(fourth['can_resume'])
        self.assertEqual(repaired['path'],str(final));self.assertEqual(final.read_bytes(),final_bytes)
        self.assertEqual([segment.text for segment in extract(repaired['translation_path']) if segment.editable],
                         list(translations.values()))
        self.assertEqual(repaired['resumed_segments'],3)
        self.assertFalse(any('待核对' in w['reason'] or '初稿尚未交付' in w['reason'] for w in repaired['warnings']))
        self.assertEqual(history.record(fourth['id'])['counts']['replaced'],fourth['result']['automatic_summary']['applied'])
        self.assertEqual(source.read_bytes(),before)

    def test_dual_output_reuses_published_initial_while_finishing_proofreading(self):
        from backend import history, workflow

        def run(ident, opts):
            job={'id':ident,'kind':'translate_review','status':'running','percent':0,'error':'','cancel':threading.Event()}
            with patch('backend.workflow.store.load_glossary',return_value=self.glossary):
                workflow.run(job,{**opts,'_client':self.client()})
            return job

        options={'kind':'translate_review','paths':[str(self.source)],'references':[],
                 'output_dir':str(self.root/'output'),'combined_output':'both','workers':1}
        responses=[reply({'translation':'Brightness 500 nits'}),reply({'translation':'Supports image processing'}),
                   reply([]),http.client.IncompleteRead(b'')]
        with patch('backend.llm.client._urlopen',side_effect=responses):
            first=run('dual-review-first',options)
        self.assertEqual(first['status'],'partial')
        initial=first['result']['outputs'][0]['translation_path']
        self.assertTrue(Path(initial).is_file())
        with patch('backend.llm.client._urlopen',side_effect=[reply([])]) as send, \
                patch('backend.workflow.publish_translation_copy',side_effect=AssertionError('Initial already saved')):
            resumed=run('dual-review-resumed',history.resume_options(first['id']))
        self.assertEqual(resumed['status'],'complete')
        self.assertEqual(send.call_count,1)
        self.assertEqual(resumed['result']['outputs'][0]['translation_path'],initial)

    def test_swapping_reference_pairs_invalidates_cache_but_new_draft_path_does_not(self):
        from backend.checkpoints import context_identity
        from types import SimpleNamespace
        a,b,r1,r2=[str(self.root/name) for name in ('a.docx','b.docx','r1.docx','r2.docx')]
        first=SimpleNamespace(by_path={},pairs={a:r1,b:r2})
        swapped=SimpleNamespace(by_path={},pairs={a:r2,b:r1})
        self.assertNotEqual(context_identity(self.glossary,first,self.client()),context_identity(self.glossary,swapped,self.client()))
        one=SimpleNamespace(by_path={},pairs={a:r1})
        two=SimpleNamespace(by_path={},pairs={b:r1})
        self.assertEqual(context_identity(self.glossary,one,self.client(),a),context_identity(self.glossary,two,self.client(),b))


if __name__ == '__main__': unittest.main()
