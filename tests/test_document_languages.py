"""Offline workflow contracts, not a substitute for native/model quality QA."""
import asyncio
import json
import os
import sys
import tempfile
import threading
import unittest
from zipfile import ZipFile,ZIP_STORED
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
sys.path.insert(0,str(Path(__file__).resolve().parent))
from backend import document_languages as languages, workflow, task_queue, history, comparison
from backend import multilingual_documents as documents
from backend.glossary.loader import Glossary
from backend.extract import extract
from backend.llm.client import LLMClient,LLMUnavailable
import test_checkpoint_process

SAMPLES={
 'zh-CN':'请勿关闭 A8 控制器。频率为 60 Hz。参见 https://example.com/中文',
 'zh-Hant-TW':'請勿關閉 A8 控制器。頻率為 60 Hz。參見 https://example.com/中文',
 'en-US':'Do not turn off the A8 controller. The frequency is 60 Hz. See https://example.com/中文',
 'ja-JP':'A8 コントローラーの電源を切らないでください。周波数は 60 Hz です。https://example.com/中文 を参照。',
 'ko':'A8 컨트롤러를 끄지 마세요. 주파수는 60 Hz입니다. https://example.com/中文 참조.'}


class Model(LLMClient):
 def __init__(self,target,cancel_after=None):
  self.provider='compatible';self.base_url='http://127.0.0.1:1/v1';self.model='multilingual-contract-fixture';self.api_format='openai'
  self.target=target;self.requests=[];self.translations=0;self.cancel_after=cancel_after
 def chat_json(self,prompt,system='',**options):
  from backend.replacer.word_layout import LAYOUT_REVIEW
  if system==LAYOUT_REVIEW:return {'items':[]}
  self.requests.append((prompt,system));payload=json.JSONDecoder().raw_decode(prompt)[0]
  if '待译段落' in payload:
   self.translations+=len(payload['待译段落'])
   return {'items':[{'id':item['id'],'translation':self.target} for item in payload['待译段落']]}
  if '本段待校对文字' in payload:
   return {'reviewed':True,'suggestions':[{'kind':'format','original':'TEST TEST','replacement':'TEST','reason':'删除重复单词'}] if 'TEST TEST' in payload['本段待校对文字'] else []}
  if '待译原文' in payload:
   if self.cancel_after is not None and self.translations>=self.cancel_after:
    self.cancel.set();raise workflow.Cancelled('offline fixture interruption')
   self.translations+=1;return {'translation':self.target}
  if '译文' in payload:return {'ok':True,'issues':[]}
  raise AssertionError('Unexpected model contract: '+prompt[:100])


class DocumentLanguageTests(unittest.TestCase):
 def setUp(self):
  self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup);self.root=Path(self.temp.name)
  env=patch.dict(os.environ,{'NOVATERM_DATA_DIR':str(self.root/'profile')});env.start();self.addCleanup(env.stop)
  self.jobs=dict(workflow.JOBS);self.reports=dict(workflow.REPORTS);workflow.JOBS.clear();workflow.REPORTS.clear()
  self.addCleanup(self.restore)
  self.stubs=ExitStack();self.addCleanup(self.stubs.close)
  for name,value in [('backend.workflow.store.load_glossary',Glossary([])),('backend.officecli_bridge.inspect',{}),
      ('backend.terminology_review.catalog.read',{'entries':[]}),
      ('backend.officecli_bridge.compare',[]),('backend.pptx_visual_review.review_pptx',([],[])),
      ('backend.workflow.review_pptx',([],[]))]:self.stubs.enter_context(patch(name,return_value=value))
 def restore(self):
  workflow.JOBS.clear();workflow.JOBS.update(self.jobs);workflow.REPORTS.clear();workflow.REPORTS.update(self.reports)
 def source(self,suffix,source,sub=''):
  folder=self.root/sub;folder.mkdir(parents=True,exist_ok=True)
  return test_checkpoint_process.CheckpointProcessTests.source(self,folder,suffix,[source])
 def job(self,data,client):
  with patch('backend.workflow.LLMClient',return_value=client):
   job=workflow.start(data);return asyncio.run(task_queue.wait(job['id'],.005))
 def options(self,path,src,dst,kind='translate_review'):
  return {'kind':kind,'paths':[str(path)],'source_language':src,'target_language':dst,'workers':1,
      'combined_output':'final','output_dir':str(self.root/'output')}

 def test_five_languages_twenty_pairs_and_independent_targets_are_canonical(self):
  seen=set()
  for src in languages.LANGUAGES:
   for dst in languages.LANGUAGES:
    if src==dst:continue
    value=languages.normalize({'kind':'translate','source_language':src,'target_language':dst})
    self.assertEqual(languages.pair(value['direction']),(src,dst));seen.add(value['direction'])
  self.assertEqual(len(seen),20)
  for dst in languages.LANGUAGES:
   self.assertEqual(languages.pair(languages.normalize({'kind':'check','target_language':dst})['direction'])[1],dst)
  self.assertEqual(languages.pair('en-US>zh-TW'),('en-US','zh-Hant-TW'))
  for value in (None,{},'x','en-US>en-US','en-US>fr-FR'):
   with self.assertRaises(ValueError):languages.pair(value)

 def test_all_document_directions_share_word_layout_review(self):
  from itertools import permutations
  from docx import Document
  from backend.translation import translate_file
  from backend.replacer.word_layout import LAYOUT_REVIEW
  samples={'en-US':('Connect the cable. ','Check the indicator.'),
           'zh-CN':('连接线缆。','检查指示灯。'),
           'zh-Hant-TW':('連接纜線。','檢查指示燈。'),
           'ja-JP':('ケーブルを接続します。','ランプを確認します。'),
           'ko':('케이블을 연결합니다. ','표시등을 확인합니다.')}
  class LayoutModel(Model):
   def chat_json(self,prompt,system='',**options):
    if system==LAYOUT_REVIEW:
     self.requests.append((prompt,system))
     return {'items':[{'id':0,'break_before':[samples[dst][1]]}]}
    if 'people' in system:return {'people':[]}
    if '【待译原文】' in prompt:return {'text':self.target,'translation':self.target}
    return super().chat_json(prompt,system,**options)
  for src,dst in permutations(samples,2):
   with self.subTest(src=src,dst=dst):
    path=self.source('.docx',''.join(samples[src]),src+'_'+dst)
    model=LayoutModel(''.join(samples[dst]))
    result=translate_file(path,Glossary([]),None,str(self.root/'output'),client=model,
                          workers=1,direction=languages.direction(src,dst))
    self.assertEqual(sum(system==LAYOUT_REVIEW for _,system in model.requests),1)
    self.assertEqual(Document(result['path']).paragraphs[0].text.splitlines(),list(samples[dst]))

 def test_japanese_report_and_ppt_use_consistent_prose_and_preserve_short_fields(self):
  from docx import Document
  from pptx import Presentation
  from pptx.util import Inches
  body='设备检测到异常时会发出告警。';plain='本装置は、異常を検知するとアラームを出す。'
  polite='本装置は、異常を検知するとアラームを出します。'
  sentences={body:plain,'信号状态':'信号状態'}
  word=self.root/'运行报告.docx';document=Document()
  document.add_paragraph(body);document.add_table(rows=1,cols=1).cell(0,0).text='信号状态';document.save(word)
  ppt=self.root/'产品说明.pptx';deck=Presentation();slide=deck.slides.add_slide(deck.slide_layouts[6])
  slide.shapes.add_textbox(Inches(1),Inches(1),Inches(6),Inches(1)).text=body
  slide.shapes.add_table(1,1,Inches(1),Inches(3),Inches(3),Inches(1)).table.cell(0,0).text='信号状态';deck.save(ppt)

  class RegisterModel(Model):
   def chat_json(self,prompt,system='',**options):
    payload=json.loads(prompt)
    if '待译原文' not in payload:return super().chat_json(prompt,system,**options)
    self.requests.append((payload,system))
    translation=sentences[payload['待译原文']]
    return {'translation':translation.replace('出す。','出します。') if 'です・ます調' in system else translation}

  for source,register,marker in ((word,'plain','だ・である調'),(ppt,'polite','です・ます調')):
   with self.subTest(source=source.suffix):
    before=source.read_bytes();model=RegisterModel('')
    result=documents.translate_file(str(source),Glossary([]),None,str(self.root/'output'),client=model,workers=1,direction='zh-CN>ja-JP')
    self.assertEqual(result['japanese_register'],register)
    self.assertEqual(result['untranslated'],0)
    self.assertEqual(len(model.requests),2)
    self.assertTrue(all(marker in system and '【日语文体】' in system for _,system in model.requests))
    self.assertTrue(any(payload['待译原文']=='信号状态' and '不加句尾敬语' in system for payload,system in model.requests))
    actual=[s.text for s in extract(result['path']) if s.editable]
    self.assertEqual(actual,[polite if register=='polite' else plain,'信号状態'])
    self.assertEqual(source.read_bytes(),before)

 def test_pptx_fixed_parameter_labels_keep_entire_original_text_format(self):
  from lxml import etree
  from pptx import Presentation
  from pptx.util import Inches,Pt
  from backend.translation import translate_file
  path=self.source('.pptx',SAMPLES['zh-CN'])
  deck=Presentation(path);slide=deck.slides[0]
  specs=[('B','it'),('HZ',),('30000+Hz',),('10bit / 12bit',),
         ('P0.78 / P0.94 / P1.56；','4K / FHD'),('CVHA、CVCA；LASA / LASB',)]
  for pieces in specs:
   box=slide.shapes.add_textbox(Inches(2),Inches(2),Inches(4),Inches(2))
   for index,piece in enumerate(pieces):
    run=box.text_frame.paragraphs[0].add_run()
    run.text=piece;run.font.size=Pt(166 if len(piece)<4 else 18);run.font.bold=index==0
  originals=[etree.tostring(box._element,method='c14n') for box in list(slide.shapes)[-len(specs):]]
  deck.save(path)
  class EnglishModel(Model):
   def chat_json(self,prompt,**options):
    return {'translation':self.target}
  for language in ('en-US','zh-Hant-TW','ja-JP','ko'):
   with self.subTest(language=language):
    fixture=EnglishModel if language=='en-US' else Model
    result=translate_file(path,Glossary([]),None,output_dir=self.root,
        direction=languages.direction('zh-CN',language),client=fixture(SAMPLES[language]),workers=1,defer_visual=True)
    self.assertEqual(result['untranslated'],0)
    boxes=list(Presentation(result['path']).slides[0].shapes)[-len(specs):]
    self.assertEqual([etree.tostring(box._element,method='c14n') for box in boxes],originals)

 def test_model_lists_are_not_untranslated_clauses_or_prose(self):
  from backend.parameter_notation import is_model_list
  from backend.text_languages import validate
  for label in ('P0.78 / P0.94 / P1.56；4K / FHD','CVHA、CVCA；LASA / LASB',
                'CVT8-5GS / CVT8-5GM','IP50 / IP20','LSCB、LSGA、LSBE'):
   self.assertTrue(is_model_list(label))
   for dst in ('zh-Hant-TW','en-US','ja-JP','ko'):
    validate(label,label,'zh-CN',dst,document=True)
  for prose in ('P0.78 / P0.94 / P1.25；HDR','P0.78 / P0.94；建议选用4K',
                'CVHA、CVCA；适用于室内','POWER / INPUT / OUTPUT','ON / OFF',
                'Use CVHA; select LASA','4K / FHD；설정','CVHA、CVCA；画面設定'):
   self.assertFalse(is_model_list(prose))
  with self.assertRaises(ValueError):
   validate('建议选用4K；支持HDR','建议选用4K；支持HDR','zh-CN','zh-Hant-TW',document=True)

 def test_chinese_style_alignment_uses_exact_model_text_or_falls_back(self):
  from backend.offline_translation import aligned_chinese_runs
  for src,dst,first,second,expected in [
    ('zh-CN','zh-Hant-TW','控制器','参数','控制器引數'),
    ('zh-Hant-TW','zh-CN','控制器','參數','控制器参数')]:
   groups=[{'id':0,'text':first},{'id':1,'text':second}]
   model=Model(expected)
   runs=documents.mapped(model,first+second,groups,{},src,dst,threading.Event(),'','faithful')
   self.assertEqual(''.join(r['text'] for r in runs),expected)
   self.assertEqual([r['id'] for r in runs],[0,1])
   self.assertEqual(len(model.requests),1)
  split=[{'id':0,'text':'软'},{'id':1,'text':'件'}]
  self.assertIsNone(aligned_chinese_runs(split,'軟體','zh-CN','zh-Hant-TW'))
  self.assertIsNone(aligned_chinese_runs(groups,'控制器參數','zh-CN','zh-Hant-TW'))
  self.assertIsNone(aligned_chinese_runs(groups,expected,'zh-Hant-TW','ja-JP'))

 def test_chinese_workflow_keeps_context_even_for_whole_labels(self):
  ref={'entries':[{'terms':{'zh-CN':'视频源','zh-Hant-TW':'視訊來源'}}]}
  with patch('backend.glossary.catalog.effective',return_value=ref):
   for mode,source,expected,requests in [
    ('translate_review','视频源','視訊來源',1),
    ('translate_review','视频源已连接。','視訊來源已連接。',1),
    ('translate','视频源','影片源',1)]:
    path=self.source('.docx',source,mode+str(requests)+str(len(source)))
    model=Model(expected)
    job=self.job(self.options(path,'zh-CN','zh-Hant-TW',mode),model)
    self.assertEqual(job['status'],'complete',job.get('error'))
    self.assertEqual(model.translations,requests)
    self.assertIn(expected,[s.text for s in extract(job['result']['outputs'][0]['path'])])

 def test_chinese_batch_preserves_context_and_retries_only_bad_items(self):
  class BatchModel(Model):
   def chat_json(inner,prompt,system='',**options):
    data=json.JSONDecoder().raw_decode(prompt)[0]
    if '待译段落' not in data:return super().chat_json(prompt,system,**options)
    inner.requests.append((prompt,system))
    items=data['待译段落']
    self.assertEqual([row['待译原文'] for row in items],['项目','时间','培训内容','视频源'])
    context=data['语境'][items[0]['语境编号']]
    self.assertIn('培训内容',context)
    self.assertNotIn('项目',context)
    return {'items':[{'id':'3','translation':'視訊來源'},{'id':'0','translation':'項目'},
                     {'id':'1','translation':'時間'},{'id':'2','translation':'培訓內容'},
                     {'id':'2','translation':'訓練內容'}]}
  path=test_checkpoint_process.CheckpointProcessTests.source(self,self.root,'.docx',['项目','时间','培训内容','视频源'])
  model=BatchModel('培訓內容')
  job=self.job(self.options(path,'zh-CN','zh-Hant-TW','translate'),model)
  self.assertEqual(job['status'],'complete',job.get('error'))
  self.assertEqual(len(model.requests),2)
  self.assertEqual(model.translations,1)
  self.assertEqual([s.text for s in extract(job['result']['outputs'][0]['path']) if s.editable],
                   ['項目','時間','培訓內容','視訊來源'])

 def test_chinese_brand_script_survives_review_and_final_export(self):
  class BrandModel(Model):
   def chat_json(self,prompt,system='',**options):
    if '本段待校对文字' in prompt:
     return {'reviewed':True,'suggestions':[{'kind':'term','original':'光远','replacement':'光遠','reason':'保留品牌原文'}]}
    return super().chat_json(prompt,system,**options)
  path=self.source('.pptx','光遠與錼創科技 (PlayNitride) 合作。')
  model=BrandModel('光远与錼创科技 (Playnitride) 合作。')
  job=self.job(self.options(path,'zh-Hant-TW','zh-CN'),model)
  self.assertEqual(job['status'],'complete',job.get('error'))
  output=job['result']['outputs'][0]
  self.assertTrue(output['auto_exported'])
  self.assertEqual(output['review_items'],[])
  self.assertIn('光远与镎创科技 (PlayNitride) 合作。',[s.text for s in extract(output['path'])])

 def test_brand_spelling_and_protected_literals(self):
  from backend.name_consistency import brand_spellings, canonical_text
  brands=brand_spellings(['PlayNitride NovaStar','NOVASTAR'])
  for dst in languages.LANGUAGES:
   self.assertEqual(canonical_text('playnitride NOVASTAR',dst,brands),'PlayNitride NOVASTAR')
  protected=' https://example.com/光遠/playnitride `光遠`'
  self.assertEqual(canonical_text('光遠'+protected,'zh-CN',brands),'光远'+protected)
  self.assertEqual(canonical_text('光远','zh-Hant-TW'),'光遠')
  self.assertEqual(canonical_text('光遠','ja-JP'),'光遠')

 def test_extended_eighteen_pairs_six_formats_combined_review_final_save(self):
  for src,source in SAMPLES.items():
   for dst,target in SAMPLES.items():
    if src==dst or languages.direction(src,dst) in languages.LEGACY:continue
    for suffix in ('.docx','.pptx','.pdf','.xlsx','.txt','.md'):
     with self.subTest(src=src,dst=dst,format=suffix):
      # Markdown autolinks are immutable syntax and intentionally absent from
      # editable segments. Their inline mapping has a separate link test.
      local_source=source.replace('https://example.com/中文','') if suffix=='.md' else source
      local_target=target.replace('https://example.com/中文','').strip() if suffix=='.md' else target
      path=self.source(suffix,local_source,f'{src}-{dst}-{suffix[1:]}');before=path.read_bytes();model=Model(local_target)
      job=self.job(self.options(path,src,dst),model)
      self.assertEqual(job['status'],'complete',job.get('error') or job.get('result'))
      output=job['result']['outputs'][0]
      self.assertTrue(output['translation_complete'],output['review_items'])
      self.assertEqual(output['target_language'],dst);self.assertEqual(output['resumed_segments'],0)
      self.assertEqual(output['review_status'],'complete');self.assertGreater(job['result']['stats']['judged'],0)
      self.assertEqual(output['output_audit']['status'],'complete')
      self.assertTrue(output['auto_exported']);self.assertNotIn('report',job['result'])
      self.assertEqual(output['remaining_chinese'],[])
      self.assertIn(local_target,'\n'.join(s.text for s in extract(output['path'])))
      self.assertEqual(path.read_bytes(),before)
      self.assertEqual(comparison.read(output['comparison_id'])['direction'],languages.direction(src,dst))
      self.assertEqual(comparison.read(output['comparison_id'])['output_path'],output['path'])

 def test_independent_review_apply_and_save_all_three_new_languages(self):
  for dst in ('zh-Hant-TW','ja-JP','ko'):
   for suffix in ('.docx','.pptx','.pdf','.xlsx','.txt','.md'):
    with self.subTest(language=dst,format=suffix):
     path=self.source(suffix,SAMPLES[dst]+' TEST TEST',dst+suffix);model=Model(SAMPLES[dst])
     job=self.job({'kind':'check','paths':[str(path)],'target_language':dst,'workers':1},model)
     self.assertEqual(job['status'],'complete',job)
     result=job['result'];self.assertEqual(result['stats']['target_language'],dst)
     findings=result['findings'];self.assertEqual(len(findings),1,findings)
     saved=workflow.apply_report({'report_id':result['report_id'],'path':str(path),
      'edits':[{'index':0,'text':'TEST'}],'output_dir':str(self.root/'reviewed')},client=model)
     self.assertEqual(saved['applied_count'],1,saved);self.assertEqual(saved['output_audit']['status'],'complete')
     output='\n'.join(s.text for s in extract(saved['output']))
     self.assertNotIn('TEST TEST',output)
     self.assertIn(SAMPLES[dst],Path(saved['output']).read_text('utf-8') if suffix=='.md' else output)
     self.assertIn('TEST TEST','\n'.join(s.text for s in extract(path)))

 def test_pending_source_not_marked_complete_or_silently_repaired_by_english_policy(self):
  path=self.source('.docx',SAMPLES['en-US']);model=Model('')
  job=self.job(self.options(path,'en-US','ja-JP'),model)
  self.assertEqual(job['status'],'partial',job)
  self.assertEqual(job['result']['outputs'],[]);self.assertTrue(job['result']['delivery_deferred'])
  self.assertFalse(list((self.root/'output').glob('*.docx')))
  self.assertTrue(job['can_resume'])
  attempts = [json.JSONDecoder().raw_decode(prompt)[0].get('待译原文') for prompt,_ in model.requests]
  self.assertGreaterEqual(attempts.count(SAMPLES['en-US']),2)
  self.assertTrue(any(piece and piece!=SAMPLES['en-US'] for piece in attempts))
  self.assertNotIn('report',job['result'])

 def test_new_language_resume_is_explicit_and_restores_original_language(self):
  from docx import Document
  path=self.root/'two.docx';doc=Document();doc.add_paragraph(SAMPLES['en-US']);doc.add_paragraph(SAMPLES['en-US']+' ');doc.save(path)
  data=self.options(path,'en-US','ko','translate');first=self.job(data,Model(SAMPLES['ko'],cancel_after=1))
  self.assertEqual(first['status'],'cancelled',first)
  fresh_model=Model(SAMPLES['ko']);fresh=self.job(data,fresh_model)
  self.assertEqual(fresh['status'],'complete');self.assertEqual(fresh_model.translations,2)
  self.assertEqual(fresh['result']['outputs'][0]['resumed_segments'],0)
  resumed_model=Model(SAMPLES['ko']);resumed=self.job({'resume_from':first['id']},resumed_model)
  self.assertEqual(resumed['status'],'complete',resumed)
  self.assertEqual(resumed_model.translations,1);self.assertEqual(resumed['result']['outputs'][0]['resumed_segments'],1)
  restored=history.resume_options(resumed['id']);self.assertEqual(restored['target_language'],'ko')

 def test_factual_and_script_guards_preserve_identifiers(self):
  for dst,target in SAMPLES.items():
   if dst=='en-US':continue
   documents.content_validate(SAMPLES['en-US'],target,'en-US',dst)
   for different_quantity in (target.replace('60','61'),target.replace('Hz','mm')):
    documents.content_validate(SAMPLES['en-US'],different_quantity,'en-US',dst)  # Model reviews factual differences.
   for bad in (target.replace('/中文','/changed'),):
    with self.assertRaises(ValueError):documents.content_validate(SAMPLES['en-US'],bad,'en-US',dst)
  with self.assertRaises(ValueError):documents.content_validate(SAMPLES['ko'],SAMPLES['ja-JP'],'ko','en-US')

 def test_visual_policy_explicitly_preserves_each_target_language(self):
  from backend.pptx_visual_review import review_system,SYSTEM
  self.assertEqual(review_system('en'),SYSTEM)
  for dst in ('zh-Hant-TW','ja-JP','ko'):
   system=review_system(dst);self.assertIn(languages.LANGUAGES[dst],system);self.assertNotIn('中文原稿',system)
   self.assertIn('不得翻译或重写正文',system)

 def test_api_lists_complete_document_workflows(self):
  from backend.server import app
  metadata=app.test_client().get('/api/document/languages').get_json()
  self.assertEqual(len(metadata['languages']),5);self.assertIn('apply',metadata['workflows'])

 def test_new_languages_preserve_semantic_emphasis_links_media_and_bookmarks(self):
  from docx import Document
  from docx.oxml import OxmlElement
  from docx.oxml.ns import qn
  from docx.shared import Pt,RGBColor
  from pptx import Presentation
  from pptx.util import Inches
  negative={'zh-Hant-TW':'請勿','ja-JP':'ないでください','ko':'지 마세요'}
  class StyledModel(Model):
   def chat_json(self,prompt,system='',**options):
    payload=json.JSONDecoder().raw_decode(prompt)[0]
    if '译文样式片段' in payload:return {'ok':True,'issues':[]}
    if '已复核的完整译文' in payload:
     first,last=self.target.split(self.negative)
     return {'runs':[{'id':1,'text':first},{'id':0,'text':self.negative},{'id':1,'text':last}]}
    return super().chat_json(prompt,system,**options)
  for dst in negative:
   for suffix in ('.docx','.pptx'):
    with self.subTest(language=dst,format=suffix):
     path=self.root/(dst+suffix);target=SAMPLES[dst]
     if suffix=='.docx':
      doc=Document();paragraph=doc.add_paragraph()
      mark=OxmlElement('w:bookmarkStart');mark.set(qn('w:id'),'7');mark.set(qn('w:name'),'Safety');paragraph._p.append(mark)
      red=paragraph.add_run('Do not');red.bold=True;red.font.color.rgb=RGBColor(255,0,0);red.font.size=Pt(18)
      rest=paragraph.add_run(SAMPLES['en-US'][6:]);rest.font.name='Arial';rest.font.size=Pt(18)
      rest._r.get_or_add_rPr().find(qn('w:rFonts')).set(qn('w:eastAsiaTheme'),'minorEastAsia')
      end=OxmlElement('w:bookmarkEnd');end.set(qn('w:id'),'7');paragraph._p.append(end)
      link=doc.add_paragraph();relationship=doc.part.relate_to('https://example.com/中文','http://schemas.openxmlformats.org/officeDocument/2006/relationships/hyperlink',is_external=True)
      hyperlink=OxmlElement('w:hyperlink');hyperlink.set(qn('r:id'),relationship)
      run=OxmlElement('w:r');literal=OxmlElement('w:t');literal.text='https://example.com/中文';run.append(literal);hyperlink.append(run);link._p.append(hyperlink)
      table=doc.add_table(rows=1,cols=2);table.cell(0,0).text=SAMPLES['en-US'];table.cell(0,1).text='42'
      doc.add_picture(str(Path(__file__).resolve().parents[1]/'renderer/assets/normal.png'),width=Inches(.4));doc.save(path)
     else:
      doc=Presentation();slide=doc.slides.add_slide(doc.slide_layouts[6]);box=slide.shapes.add_textbox(Inches(1),Inches(1),Inches(8),Inches(3))
      paragraph=box.text_frame.paragraphs[0];red=paragraph.add_run();red.text='Do not';red.font.bold=True
      from pptx.dml.color import RGBColor as PptColor
      red.font.color.rgb=PptColor(255,0,0);red.font.size=Pt(18)
      rest=paragraph.add_run();rest.text=SAMPLES['en-US'][6:];rest.font.name='Arial';rest.font.size=Pt(18)
      from pptx.oxml.xmlchemy import OxmlElement as PptElement
      family=PptElement('a:ea');family.set('typeface','+mn-ea');rest._r.get_or_add_rPr().append(family)
      rest.hyperlink.address='https://example.com/中文'
      slide.shapes.add_picture(str(Path(__file__).resolve().parents[1]/'renderer/assets/normal.png'),Inches(9),Inches(1),height=Inches(.4));doc.save(path)
     model=StyledModel(target);model.negative=negative[dst]
     job=self.job(self.options(path,'en-US',dst,'translate'),model)
     self.assertEqual(job['status'],'complete',job)
     result=job['result']['outputs'][0];self.assertFalse(result['review_items']);self.assertFalse(result['layout_warnings'],result['layout_warnings'])
     output=Path(result['path'])
     with ZipFile(path) as before,ZipFile(output) as after:
      for name in before.namelist():
       if '/media/' in name or name.endswith('.rels'):self.assertEqual(before.read(name),after.read(name),name)
      main='word/document.xml' if suffix=='.docx' else 'ppt/slides/slide1.xml'
      from lxml import etree
      tree=etree.fromstring(after.read(main));runs=tree.xpath('//*[local-name()="r"]')
      emphasized=[r for r in runs if r.xpath('./*[local-name()="rPr"]/*[local-name()="b"]') or r.xpath('./*[local-name()="rPr"][@b="1"]')]
      self.assertEqual(''.join(''.join(r.itertext()) for r in emphasized),negative[dst])
      self.assertIn(b'minorEastAsia' if suffix=='.docx' else b'+mn-ea',after.read(main))
      if suffix=='.docx':
       self.assertEqual(len(tree.xpath('//*[local-name()="bookmarkStart"]')),1)
       self.assertEqual(len(tree.xpath('//*[local-name()="bookmarkEnd"]')),1)

 def test_other_existing_adapters_support_each_new_language_without_rebuilding_syntax(self):
  source=SAMPLES['en-US'].replace('https://example.com/中文','').strip()
  for dst in ('zh-Hant-TW','ja-JP','ko'):
   target=SAMPLES[dst].replace('https://example.com/中文','').strip()
   for suffix in ('.html','.json','.epub','.srt','.ass'):
    with self.subTest(language=dst,format=suffix):
     folder=self.root/(dst+suffix);folder.mkdir();path=folder/('source'+suffix)
     if suffix=='.html':path.write_text('<html><body><p>'+source+'</p><a href="https://example.com/中文">https://example.com/中文</a></body></html>','utf-8')
     elif suffix=='.json':path.write_text(json.dumps({'id':'A8','description':source,'count':60},ensure_ascii=False),'utf-8')
     elif suffix=='.epub':
      with ZipFile(path,'w') as archive:
       archive.writestr('mimetype','application/epub+zip',compress_type=ZIP_STORED)
       archive.writestr('META-INF/container.xml','<container><rootfiles><rootfile full-path="OPS/book.opf"/></rootfiles></container>')
       archive.writestr('OPS/book.opf','<package><manifest><item id="ch1" href="chapter.xhtml" media-type="application/xhtml+xml"/></manifest><spine><itemref idref="ch1"/></spine></package>')
       archive.writestr('OPS/chapter.xhtml','<html xmlns="http://www.w3.org/1999/xhtml"><body><p>'+source+'</p></body></html>')
     elif suffix=='.srt':path.write_text('1\n00:00:01,000 --> 00:00:04,000\n'+source+'\n','utf-8')
     else:path.write_text('[Script Info]\nTitle: fixture\n[Events]\nFormat: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\nDialogue: 0,0:00:01.00,0:00:04.00,Default,,0,0,0,,'+source+'\n','utf-8')
     model=Model(target)
     # Immutable identifier strings do not require expansion into prose.
     original=model.chat_json
     def chat(prompt,system='',**options):
      data=json.JSONDecoder().raw_decode(prompt)[0]
      if data.get('待译原文')=='A8':return {'translation':'A8'}
      return original(prompt,system,**options)
     model.chat_json=chat
     job=self.job(self.options(path,'en-US',dst),model)
     self.assertEqual(job['status'],'complete',job.get('error') or job.get('result'))
     result=job['result']['outputs'][0];self.assertFalse(result['review_items'])
     self.assertTrue(result['auto_exported']);saved=result['path']
     self.assertIn(target,'\n'.join(s.text for s in extract(saved)))
     if suffix=='.html':self.assertIn('href="https://example.com/中文"',Path(saved).read_text('utf-8'))
     if suffix=='.srt':self.assertIn('00:00:01,000 --> 00:00:04,000',Path(saved).read_text('utf-8'))
     if suffix=='.json':self.assertEqual(json.loads(Path(saved).read_text('utf-8'))['id'],'A8')

 def test_failed_pdf_source_is_not_sent_to_target_proofreading(self):
  path=self.source('.pdf',SAMPLES['en-US']);model=Model('invalid 99 Hz')
  job=self.job(self.options(path,'en-US','ko'),model)
  self.assertEqual(job['status'],'partial');self.assertEqual(job['result']['stats']['judged'],0)
  self.assertFalse(any('本段待校对文字' in p for p,_ in model.requests))

 def emphasis_source(self,name):
  from docx import Document
  from docx.shared import RGBColor
  path=self.root/name;doc=Document();paragraph=doc.add_paragraph()
  red=paragraph.add_run('Do not');red.bold=True;red.font.color.rgb=RGBColor(255,0,0)
  paragraph.add_run(SAMPLES['en-US'][6:]);doc.save(path);return path

 def test_anchor_only_semantic_repair_recovers_japanese_red_negation(self):
  class Anchors(Model):
   def chat_json(self,prompt,system='',**options):
    data=json.JSONDecoder().raw_decode(prompt)[0]
    if '译文样式片段' in data:return {'ok':True,'issues':[]}
    if '已复核的完整译文' in data:
     if '"anchors"' in system:return {'anchors':[{'id':0,'text':'ないでください'}]}
     return {'runs':[{'id':1,'text':self.target}]}  # Invalid omission of emphasis.
    return super().chat_json(prompt,system,**options)
  path=self.emphasis_source('anchor.docx');model=Anchors(SAMPLES['ja-JP'])
  job=self.job(self.options(path,'en-US','ja-JP'),model)
  self.assertEqual(job['status'],'complete',job)
  output=job['result']['outputs'][0];self.assertFalse(output['style_warnings']);self.assertFalse(output['review_items'])
  from docx import Document
  red=[run.text for p in Document(output['path']).paragraphs for run in p.runs if run.font.color.rgb is not None]
  self.assertEqual(''.join(red),'ないでください')

 def test_unresolved_emphasis_warning_remains_visible_after_final_save(self):
  class InterruptedStyle(Model):
   def chat_json(self,prompt,system='',**options):
    data=json.JSONDecoder().raw_decode(prompt)[0]
    if '已复核的完整译文' in data:raise LLMUnavailable('fixture style mapping disconnect')
    return super().chat_json(prompt,system,**options)
  path=self.emphasis_source('style-disconnect.docx');model=InterruptedStyle(SAMPLES['ja-JP'])
  job=self.job(self.options(path,'en-US','ja-JP'),model)
  self.assertEqual(job['status'],'complete',job)
  output=job['result']['outputs'][0];self.assertFalse(output['review_items']);self.assertTrue(output['style_warnings'])
  self.assertTrue(output['auto_exported'])
  self.assertTrue(any('局部强调' in warning['reason'] for warning in output['layout_warnings']))
  self.assertIn(SAMPLES['ja-JP'],'\n'.join(s.text for s in extract(output['path'])))

 def test_ppt_keeps_verified_translation_when_style_mapping_is_unavailable(self):
  from pptx import Presentation
  from pptx.util import Inches
  class InterruptedStyle(Model):
   def chat_json(self,prompt,system='',**options):
    data=json.JSONDecoder().raw_decode(prompt)[0]
    if '已复核的完整译文' in data:raise LLMUnavailable('fixture style mapping disconnect')
    return super().chat_json(prompt,system,**options)
  for target in ('ja-JP','ko','zh-Hant-TW'):
   with self.subTest(target=target):
    deck=Presentation();slide=deck.slides.add_slide(deck.slide_layouts[6])
    paragraph=slide.shapes.add_textbox(Inches(1),Inches(1),Inches(8),Inches(2)).text_frame.paragraphs[0]
    emphasis=paragraph.add_run();emphasis.text='Do not';emphasis.font.bold=True
    paragraph.add_run().text=SAMPLES['en-US'][6:]
    path=self.root/(target+'-style.pptx');deck.save(path);model=InterruptedStyle(SAMPLES[target])
    result=documents.translate_file(str(path),Glossary([]),None,str(self.root/'output'),client=model,workers=1,direction='en-US>'+target)
    self.assertEqual(model.translations,1);self.assertEqual(result['untranslated'],0)
    self.assertTrue(result['style_warnings']);self.assertIn(SAMPLES[target],'\n'.join(s.text for s in extract(result['path'])))

 def test_multilingual_ppt_final_recovery_rechecks_only_unfinished_content(self):
  for target in ('ja-JP','ko','zh-Hant-TW'):
   with self.subTest(target=target):
    path=self.source('.pptx',SAMPLES['en-US'],target+'-recovery');attempts=[]
    def recover(client,source,groups,reference,src,dst,cancel,context,mode,fixed,warnings,activity,quality,**kwargs):
     attempts.append(source)
     if len(attempts)==1:raise ValueError('temporary translation failure')
     return [{'id':g['id'],'text':SAMPLES[target] if i==0 else ''} for i,g in enumerate(groups)]
    with patch.object(documents,'mapped',side_effect=recover):
     # Empty candidate proof for this English source/target pairing is valid.
     result=documents.translate_file(str(path),Glossary([]),None,str(self.root/'output'),client=Model(SAMPLES[target]),workers=1,direction='en-US>'+target)
    self.assertEqual(len(attempts),2);self.assertEqual(result['untranslated'],0)
    self.assertTrue(result['translation_complete']);self.assertIn(SAMPLES[target],'\n'.join(s.text for s in extract(result['path'])))

 def test_multilingual_recovery_preserves_source_when_all_attempts_fail(self):
  for target in ('ja-JP','ko','zh-Hant-TW'):
   with self.subTest(target=target):
    path=self.source('.pptx',SAMPLES['en-US'],target+'-persistent');before=path.read_bytes()
    with patch.object(documents,'mapped',side_effect=ValueError('persistent failure')) as translate:
     result=documents.translate_file(str(path),Glossary([]),None,str(self.root/'output'),client=Model(SAMPLES[target]),workers=1,direction='en-US>'+target)
    self.assertEqual(sum(call.args[1]==SAMPLES['en-US'] for call in translate.call_args_list),2)
    self.assertEqual(result['untranslated'],1)
    self.assertFalse(result['translation_complete']);self.assertTrue(result['review_items'])
    self.assertIn(SAMPLES['en-US'],'\n'.join(s.text for s in extract(result['path'])))
    self.assertEqual(path.read_bytes(),before)

 def test_combined_review_retranslates_unfinished_ppt_and_saves_it(self):
  cases=[('en-US',target,SAMPLES['en-US'],SAMPLES[target]) for target in ('ja-JP','ko','zh-Hant-TW')]
  cases.append(('zh-CN','ko','为影院打造的一套LED控制系统','영화관용 LED 제어 시스템'))
  for src,target,source,translation in cases:
   with self.subTest(source=src,target=target):
    path=self.source('.pptx',source,src+'-'+target+'-review-repair');before=path.read_bytes()
    model=Model(translation)
    with patch.object(documents,'mapped',side_effect=ValueError('translation temporarily failed')):
     job=self.job(self.options(path,src,target),model)
    output=job['result']['outputs'][0]
    self.assertTrue(output['auto_exported'],output)
    self.assertEqual(output['untranslated'],0);self.assertTrue(output['translation_complete'])
    self.assertIn(translation,'\n'.join(s.text for s in extract(output['path'])))
    repair_prompts=[system for _,system in model.requests if system.startswith('补译一段')]
    self.assertTrue(repair_prompts)
    self.assertTrue(all(('【日语文体】' in system)==(target=='ja-JP') for system in repair_prompts))
    self.assertEqual(path.read_bytes(),before)

 def test_saved_specifications_clear_only_proven_stale_markers_on_resume(self):
  from backend.glossary.store import fingerprint
  from backend.document_translation_core import reconcile_preserved_fields
  from copy import deepcopy
  labels=['P0.78 / P0.94 / P1.56；4K / FHD','CVHA、CVCA；LASA / LASB','设备尚未连接。']
  path=test_checkpoint_process.CheckpointProcessTests.source(self,self.root,'.pptx',labels)
  segments=[s for s in extract(str(path)) if s.editable]
  items=[{'locator':s.locator,'source_text':s.text,'translation':s.text,'retained_source':True,
          'reason':'模型返回了原文'} for s in segments]
  draft={'path':str(path),'source':str(path),'total':3,'translated':0,'untranslated':3,'needs_review':3,
         'review_items':items,'status':'needs_review','translation_complete':False,
         'output_audit':{'status':'partial','issues':[{'locator':s.locator,'kind':'untranslated'} for s in segments]}}
  original=fingerprint(path)
  _,paragraphs,_=documents.open_office(str(path))
  by_locator={loc:p for loc,p,*_ in paragraphs}
  audit=documents.audit_saved(str(path),by_locator,pending=items[:1],repaired=items[1:])
  self.assertEqual([i['locator'] for i in audit['issues']],[segments[2].locator])
  with patch('backend.workflow.repair_pending_in_review') as repair:
   updated,cleared=workflow.repair_resumed_draft({'cancel':threading.Event()},{},deepcopy(draft),None,None)
   self.assertEqual([f.found_text for f in repair.call_args.args[0]['local']['findings']],[labels[2]])
  self.assertEqual(cleared,{s.locator for s in segments[:2]})
  self.assertEqual(updated['untranslated'],1)
  self.assertFalse(updated['translation_complete'])
  self.assertEqual(updated['output_audit']['status'],'partial')
  self.assertEqual(fingerprint(path),original)
  for change in [{'source_text':'CVHA、CVCA；LASA / LASC'},{'translation':''},{'image':True},
                 {'partial_translation':True},{'unresolved_fragments':[{}]},{'locator':'slide99/shape0/p0'}]:
   with self.subTest(change=change):
    old={**draft,'review_items':[{**items[1],**change}]}
    self.assertFalse(reconcile_preserved_fields(old,segments))
  draft['review_items']=items[:2]
  draft['output_audit']['issues']=draft['output_audit']['issues'][:2]
  draft.update(total=2,untranslated=2,needs_review=2)
  with patch('backend.workflow.repair_pending_in_review') as repair:
   updated,cleared=workflow.repair_resumed_draft({'cancel':threading.Event()},{},draft,None,None)
   repair.assert_not_called()
  self.assertTrue(updated['translation_complete'])
  self.assertEqual(updated['status'],'complete')
  self.assertEqual(updated['output_audit']['issues'],[])
  self.assertEqual(updated['translated'],0)

 def test_saved_ppt_audit_keeps_an_unchanged_repair_location_pending(self):
  source='设备已经连接，但系统仍未成功启动。'
  path=self.source('.pptx',source,'unchanged-repair')
  segment=next(s for s in extract(str(path)) if s.editable)
  _,paragraphs,_=documents.open_office(str(path))
  by_locator={locator:paragraph for locator,paragraph,*_ in paragraphs}
  audit=documents.audit_saved(str(path),by_locator,repaired=[{'locator':segment.locator,'translation':source}])
  self.assertEqual(audit['status'],'partial')
  self.assertEqual([item['locator'] for item in audit['issues'] if item['kind']=='untranslated'],[segment.locator])

 def test_review_retranslation_covers_all_maintained_targets_without_factual_gate(self):
  from backend.models import Finding,Segment
  source=SAMPLES['zh-CN']
  class WrongNumberModel(Model):
   def chat_json(self,prompt,system='',**options):
    if '译文' in json.JSONDecoder().raw_decode(prompt)[0]:
     return {'ok':False,'issues':['The translation changes 60 Hz to 99 Hz.'],'severity':'critical'}
    return super().chat_json(prompt,system,**options)

  for target in ('en-US','ja-JP','ko','zh-Hant-TW'):
   with self.subTest(target=target):
    segment=Segment(id='one',file='a.pptx',file_path='a.pptx',text=source,locator='slide1/shape1/p0')
    finding=Finding(segment_id='one',file='a.pptx',file_path='a.pptx',slide=1,para=1,source='translation',found_text=source)
    review={'output':{'direction':languages.direction('zh-CN',target),'review_items':[{'locator':segment.locator,'source_text':source,'translation':source}]},'local':{'segments':[segment],'findings':[finding]}}
    workflow.repair_pending_in_review(review,WrongNumberModel(SAMPLES[target].replace('60 Hz','99 Hz')),threading.Event())
    self.assertEqual(finding.suggested,SAMPLES[target].replace('60 Hz','99 Hz'))

 def test_style_review_uses_actual_original_format_not_invented_id_colors(self):
  from backend.replacer.styled_text import style_groups,slice_groups
  negative={'zh-Hant-TW':'請勿','ja-JP':'ないでください','ko':'지 마세요'}
  for target,phrase in negative.items():
   with self.subTest(target=target):
    path=self.emphasis_source(target+'-format-evidence.docx')
    from docx import Document
    paragraph=Document(path).paragraphs[0];groups=style_groups(paragraph)
    seen=[]
    class EvidenceModel(Model):
     def chat_json(inner,prompt,system='',**options):
      data=json.JSONDecoder().raw_decode(prompt)[0]
      if '译文样式片段' in data:
       seen.append(data['原文样式片段'])
       if not all('original_style' in group for group in data['原文样式片段']):
        return {'ok':False,'issues':['Cannot distinguish actual red emphasis from ordinary style; ID1 might be colored.']}
       return {'ok':True,'issues':[]}
      if '已复核的完整译文' in data:
       first,last=inner.target.split(phrase)
       return {'runs':[{'id':1,'text':first},{'id':0,'text':phrase},{'id':1,'text':last}]}
      return super().chat_json(prompt,system,**options)
    model=EvidenceModel(SAMPLES[target])
    runs=documents.mapped(model,SAMPLES['en-US'],slice_groups(groups,0,len(paragraph.text),visual_keys=True),{},'en-US',target,threading.Event(),'','faithful')
    self.assertEqual(''.join(r['text'] for r in runs),SAMPLES[target]);self.assertEqual(''.join(r['text'] for r in runs if r['id']==0),phrase)
    self.assertEqual(len(seen),1)
    self.assertIn('FF0000',json.dumps(seen[0][0]['original_style']))
    self.assertNotIn('FF0000',json.dumps(seen[0][1]['original_style']))

 def test_korean_review_repairs_prose_without_gluing_particle_to_url(self):
  url='https://example.com/中文'
  source='A8 컨트롤러를 끄지 마세요. 주파수는 60 Hz입니다. '+url+' 을(를) 참조하십시오.'
  path=self.source('.docx',source);seen=[]
  class BoundaryModel(Model):
   def chat_json(inner,prompt,system='',**options):
    data=json.JSONDecoder().raw_decode(prompt)[0]
    if '本段待校对文字' not in data:return super().chat_json(prompt,system,**options)
    seen.append(data)
    if len(seen)==1 or data.get('必须逐字保留的地址')!=[url]:
     return {'reviewed':True,'suggestions':[{'kind':'format','original':url+' 을(를)','replacement':url+'/changed 을(를)','reason':'Invalid address edit must still be rejected.'}]}
    return {'reviewed':True,'suggestions':[{'kind':'format','original':'을(를)','replacement':'을','reason':'Use the correct particle outside the protected address.'}]}
  job=self.job(self.options(path,'ja-JP','ko','check'),BoundaryModel(source))
  self.assertEqual(job['status'],'complete',job)
  report=job['result'];self.assertEqual(report['stats']['errors'],0);self.assertEqual(report['stats']['judged'],1)
  self.assertEqual(len(seen),2);self.assertIn('网址',seen[1]['上次检查'])
  self.assertEqual(report['findings'][0]['found_text'],'을(를)')
  saved=workflow.apply_report({'report_id':report['report_id'],'path':str(path),'edits':[{'index':0,'text':'을'}]})
  self.assertFalse(saved['failed']);self.assertEqual('\n'.join(s.text for s in extract(saved['output'])),source.replace('을(를)','을'))
  self.assertEqual('\n'.join(s.text for s in extract(path)),source)

 def test_address_boundary_only_suggestions_are_safely_ignored_not_failed(self):
  url='https://example.com/中文';source='A8 컨트롤러를 끄지 마세요. '+url+' 을(를) 참조하십시오.'
  path=self.source('.docx',source)
  class BoundaryOnly(Model):
   def chat_json(inner,prompt,system='',**options):
    data=json.JSONDecoder().raw_decode(prompt)[0]
    if '本段待校对文字' in data:return {'reviewed':True,'suggestions':[{'kind':'format','original':url+' 을(를)','replacement':url+'을(를)','reason':'Remove separating whitespace.'}]}
    return super().chat_json(prompt,system,**options)
  job=self.job(self.options(path,'ja-JP','ko','check'),BoundaryOnly(source))
  self.assertEqual(job['result']['stats']['errors'],0);self.assertEqual(job['result']['stats']['judged'],1)
  self.assertFalse(job['result']['findings'])
  saved=workflow.apply_report({'report_id':job['id'],'path':str(path),'save_unchanged':True})
  self.assertFalse(saved['failed']);self.assertEqual('\n'.join(s.text for s in extract(saved['output'])),source)

 def test_address_boundary_restoration_never_guesses_changed_or_repeated_urls(self):
  url='https://example.com/中文';source=url+' 을(를) 참조하십시오.'
  self.assertEqual(documents.preserve_address_boundaries(source,url+'을(를) 참조하십시오.'),source)
  self.assertEqual(documents.preserve_address_boundaries(source,url+'을(를) 안전하게 참조하십시오.'),url+' 을(를) 안전하게 참조하십시오.')
  for target in [url+'/other 을(를) 참조하십시오.',url+'을(를)/evil 참조하십시오.',url+'에게 참조하십시오.','https://evil.example/中文 을(를) 참조하십시오.']:
   self.assertEqual(documents.preserve_address_boundaries(source,target),target)
   with self.assertRaises(ValueError):documents.content_validate(source,target,'ko','ko')
  repeated=url+' 을(를) 참조. '+url+' 을(를) 참조.'
  self.assertEqual(documents.preserve_address_boundaries(repeated,repeated.replace(' 을(를)','을(를)')),repeated.replace(' 을(를)','을(를)'))


if __name__=='__main__':unittest.main()
