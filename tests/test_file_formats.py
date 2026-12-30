"""Offline end-to-end format, structural preservation and reviewed export checks."""
import io
import json
import os
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from zipfile import ZipFile, ZIP_STORED
from unittest.mock import patch
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from docx import Document
from openpyxl import Workbook, load_workbook
from openpyxl.styles import Font
from pypdf import PdfWriter
from pypdf.generic import DictionaryObject, NameObject, NumberObject, ArrayObject, TextStringObject, DecodedStreamObject
from backend.extract import extract
from backend.extract.office import open_office
from backend.glossary.loader import Glossary
from backend.glossary import store
from backend.models import GlossaryEntry
from backend.translation import translate_file, Cancelled
from backend.matcher import check_segments
from backend import formats, workflow, comparison, document_preview, lan_service
from werkzeug.datastructures import FileStorage

SOURCE = '点间距为2.5mm。'
ENGLISH = 'The pixel pitch is 2.5 mm.'


class Model:
    def __init__(self, text=ENGLISH): self.text, self.calls = text, 0
    def chat_json(self, prompt, **kwargs): self.calls += 1; return {'translation':self.text}


def pdf_fixture(path, text=SOURCE):
    writer = PdfWriter(); page = writer.add_blank_page(600,800)
    font = DictionaryObject({NameObject('/Type'):NameObject('/Font'),NameObject('/Subtype'):NameObject('/Type0'),
        NameObject('/BaseFont'):NameObject('/STSong-Light'),NameObject('/Encoding'):NameObject('/UniGB-UCS2-H')})
    cid = DictionaryObject({NameObject('/Type'):NameObject('/Font'),NameObject('/Subtype'):NameObject('/CIDFontType0'),
        NameObject('/BaseFont'):NameObject('/STSong-Light'),NameObject('/CIDSystemInfo'):DictionaryObject({
            NameObject('/Registry'):TextStringObject('Adobe'),NameObject('/Ordering'):TextStringObject('GB1'),NameObject('/Supplement'):NumberObject(4)})})
    font[NameObject('/DescendantFonts')] = ArrayObject([writer._add_object(cid)])
    cmap = DecodedStreamObject(); pairs = '\n'.join(f'<{ord(c):04x}> <{ord(c):04x}>' for c in set(text))
    cmap.set_data(('/CIDInit /ProcSet findresource begin 12 dict begin begincmap /CIDSystemInfo << /Registry (Adobe) /Ordering (UCS) /Supplement 0 >> def /CMapName /Test def /CMapType 2 def 1 begincodespacerange <0000> <FFFF> endcodespacerange '+str(len(set(text)))+' beginbfchar '+pairs+' endbfchar endcmap CMapName currentdict /CMap defineresource pop end end').encode())
    font[NameObject('/ToUnicode')] = writer._add_object(cmap)
    page[NameObject('/Resources')] = DictionaryObject({NameObject('/Font'):DictionaryObject({NameObject('/F1'):writer._add_object(font)})})
    stream = DecodedStreamObject(); stream.set_data(('BT /F1 12 Tf 30 750 Td <'+text.encode('utf-16-be').hex()+'> Tj ET').encode())
    page[NameObject('/Contents')] = writer._add_object(stream)
    writer.write(path)


class FormatTests(unittest.TestCase):
    def test_font_work_is_opt_in_per_file_and_defaults_do_not_scan(self):
        from backend import document_fonts as fonts
        from backend.extract.office import open_office
        source = str(self.root / 'source.pdf')
        other = str(self.root / 'other.pdf')
        pdf_fixture(source)
        pdf_fixture(other)
        defaults = {source: {'body': {'family': '', 'weight': ''}}}
        with patch.object(fonts, 'installed_fonts', return_value=('Arial',)) as installed, \
             patch.object(fonts, 'pdf_roles', wraps=fonts.pdf_roles) as roles, \
             patch.object(fonts, 'runs_by_role', wraps=fonts.runs_by_role) as runs:
            self.assertEqual(fonts.validate(defaults, [source], 'en-US'), {})
            doc, paragraphs, _ = open_office(source)
            fonts.apply(source, doc, [p[0] for p in paragraphs])
            installed.assert_not_called()
            roles.assert_not_called()
            runs.assert_not_called()
            fonts.scan([source], 'en-US')
            roles.assert_called_once()
            rules = fonts.validate({source: {'body': {'weight': 'bold'}}}, [source, other], 'en-US')
            installed.assert_called_once()
            with fonts.using_fonts(rules):
                open_office(other)
                roles.assert_called_once()
                doc, paragraphs, _ = open_office(source)
                fonts.apply(source, doc, [p[0] for p in paragraphs])
                self.assertTrue(doc.document.paragraphs[0].runs[0].bold)
            self.assertEqual(roles.call_count, 2)
            self.assertIsNone(fonts.selected_rules(source))

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(); self.root = Path(self.temp.name)
        self.env = patch.dict(os.environ,{'NOVATERM_DATA_DIR':str(self.root/'data')}); self.env.start()
        self.glossary = Glossary([GlossaryEntry('点间距','pixel pitch',wrong_variants=['dot spacing'],priority=1)])
    def tearDown(self): self.env.stop(); self.temp.cleanup()

    def file(self, extension, text=None):
        path = self.root/('sample'+extension)
        if extension == '.xlsx':
            book = Workbook(); sheet = book.active; sheet.title = '参数'
            sheet['A1'] = SOURCE; sheet['A1'].font = Font(bold=True,color='FF0000'); sheet['A1'].number_format = '@'
            sheet['B1'] = 2.5; sheet['C1'] = '=B1*2'; sheet['A2'] = 'dot spacing'
            sheet.merge_cells('A3:B3'); sheet['A3'] = 'unchanged'; sheet.column_dimensions['A'].width = 30
            book.save(path)
            with ZipFile(path,'a') as z: z.writestr('custom/untouched.bin',b'\x00\x01keep binary\xff')
        elif extension == '.epub':
            with ZipFile(path,'w') as z:
                z.writestr('mimetype','application/epub+zip',compress_type=ZIP_STORED)
                z.writestr('META-INF/container.xml','<container><rootfiles><rootfile full-path="OPS/book.opf"/></rootfiles></container>')
                z.writestr('OPS/book.opf','<package><manifest><item id="ch1" href="chapter.xhtml" media-type="application/xhtml+xml"/></manifest><spine><itemref idref="ch1"/></spine></package>')
                z.writestr('OPS/chapter.xhtml','<html xmlns="http://www.w3.org/1999/xhtml"><head><link href="style.css"/></head><body><p>'+SOURCE+'</p><p>dot spacing</p><img src="picture.png"/></body></html>')
                z.writestr('OPS/picture.png',b'untouched image'); z.writestr('OPS/style.css','body{color:blue}')
        elif extension == '.pdf': pdf_fixture(path)
        else:
            contents = {
                '.txt':SOURCE+'\r\n\r\ndot spacing\r\n',
                '.md':'---\ntitle: 原始元数据\n---\n# '+SOURCE+'\n\n[dot spacing](https://example.com/原始链接)\n```python\nx="不要翻译"\n```\n',
                '.html':'<!doctype html><html><head><style>body{color:blue}</style><script>const value="不执行";</script></head><body><p>'+SOURCE+'</p><a href="/原始地址">dot spacing</a><!-- 不执行 --></body></html>',
                '.json':json.dumps({'原始键':SOURCE,'text':'dot spacing','number':2.5,'flag':True,'url':'https://example.com/原始地址'},ensure_ascii=False,indent=2),
                '.srt':'1\r\n00:00:01,000 --> 00:00:03,000\r\n<i>'+SOURCE+'</i>\r\n\r\n2\r\n00:00:04,000 --> 00:00:06,000\r\ndot spacing\r\n',
                '.ass':'[Script Info]\nTitle: 原始标题\n[Events]\nFormat: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\nDialogue: 0,0:00:01.00,0:00:03.00,Default,,0,0,0,,{\\b1}'+SOURCE+'{\\b0}\\Ndot spacing\n'
            }
            path.write_bytes((contents[extension] if text is None else text).encode('utf-8'))
        return path

    def translate(self,path,**kwargs):
        return translate_file(str(path),self.glossary,None,client=Model(),**kwargs)

    def test_every_format_translates_and_supports_manual_reviewed_replacements(self):
        for extension in ['.txt','.md','.html','.json','.srt','.ass','.xlsx','.epub']:
            with self.subTest(extension=extension):
                source = self.file(extension); before = store.fingerprint(source)
                result = self.translate(source)
                self.assertEqual(before,store.fingerprint(source)); self.assertEqual(Path(result['path']).suffix,extension)
                self.assertEqual(result['untranslated'],0)
                self.assertTrue(result['comparison_id']); self.assertIn(ENGLISH,[s.text for s in extract(result['path'])])
                job = {'id':'format-'+extension,'cancel':threading.Event(),'status':'running'}
                with patch('backend.workflow.store.load_glossary',return_value=self.glossary):
                    workflow.run(job,{'kind':'check','paths':[result['path']],'use_llm':False})
                self.assertEqual(job['status'],'complete',job)
                finding = next(f for f in job['result']['findings'] if f['found_text']=='dot spacing')
                saved = workflow.apply_report({'report_id':job['id'],'path':result['path'],'selected':{finding['segment_id']:[['dot spacing','pixel pitch']]}})
                self.assertEqual(saved['applied_count'],1)
                self.assertNotIn('dot spacing',[s.text for s in extract(saved['output'])])
                self.assertIn('pixel pitch',[s.text for s in extract(saved['output'])])
                self.assertTrue(saved['finding_updates'][0]['finding']['applied'])

    def test_text_and_markup_structure_is_preserved(self):
        for extension in ['.txt','.md','.html','.json','.srt','.ass']:
            with self.subTest(extension=extension):
                source = self.file(extension); raw = source.read_bytes()
                output = Path(self.translate(source)['path']).read_bytes()
                self.assertEqual(output,raw.replace(SOURCE.encode(),ENGLISH.encode()))

    def test_excel_preserves_formulas_styles_links_and_untouched_package_parts(self):
        source = self.file('.xlsx'); output = self.translate(source)['path']
        book = load_workbook(output); sheet = book.active
        self.assertEqual(sheet['A1'].value,ENGLISH); self.assertTrue(sheet['A1'].font.bold)
        self.assertEqual(sheet['B1'].value,2.5); self.assertEqual(sheet['C1'].value,'=B1*2')
        self.assertEqual(str(sheet.merged_cells),'A3:B3'); self.assertEqual(sheet.column_dimensions['A'].width,30)
        with ZipFile(source) as a,ZipFile(output) as b:
            self.assertEqual(a.namelist(),b.namelist())
            for name in a.namelist():
                if name != 'xl/worksheets/sheet1.xml': self.assertEqual(a.read(name),b.read(name),name)

    def test_epub_retains_images_styles_manifest_and_mimetype_position(self):
        source = self.file('.epub'); output = self.translate(source)['path']
        with ZipFile(source) as a,ZipFile(output) as b:
            self.assertEqual(a.namelist(),b.namelist()); self.assertEqual(b.infolist()[0].compress_type,ZIP_STORED)
            for name in a.namelist():
                expected = a.read(name).replace(SOURCE.encode(),ENGLISH.encode()) if name.endswith('.xhtml') else a.read(name)
                self.assertEqual(b.read(name),expected)

    def test_direct_pdf_joins_wrapped_content_but_respects_cell_boundaries(self):
        from backend.pdf_direct import Span, _regions, _text, translate_fields
        spans = [Span(i, value, left, right, y, 10, (0, 0, 0, 255), False, None)
                 for i, (value, left, right, y) in enumerate([
                     ('支持的刷新率为', 20, 90, 650), ('24/29.97/50/', 20, 80, 635),
                     ('59.94Hz', 20, 60, 620), ('下一行', 20, 50, 605), ('其他列', 130, 160, 650)
                 ])]
        regions = _regions(spans, [(10, 612, 180, 612.5), (115, 590, 115.5, 680)])
        self.assertEqual([_text(group) for _, group in regions],
                         ['支持的刷新率为 24/29.97/50/59.94Hz', '其他列', '下一行'])
        source = _text(regions[0][1])
        result = translate_fields(source, lambda s: s.replace('支持的刷新率为', 'Refresh rates:'), 'en-US')
        self.assertEqual(result, 'Refresh rates: 24/29.97/50/59.94Hz')

    def test_direct_pdf_compression_is_per_file_and_uses_the_available_space(self):
        from backend import history
        first = self.root/'first.pdf'
        second = self.root/'second.pdf'
        third = self.root/'third.pdf'
        for source in (first,second,third):
            pdf_fixture(source)
        model = Model()
        calls = []
        def respond(prompt,**kwargs):
            calls.append((prompt,kwargs['system']))
            return {'translation':'Pixel pitch: 2.5 mm.' if '文案压缩' in kwargs['system'] else ENGLISH}
        model.chat_json = respond
        data = {'kind':'translate', 'paths':[str(first),str(second),str(third)], 'workers':1,
                'output_dir':str(self.root/'export'), 'direction':'zh-en', '_client':model,
                'direct_pdf':[str(first),str(second)], 'pdf_modes':{str(first):'compressed',str(second):'faithful'}}
        job = {'id':'pdf-modes','cancel':threading.Event(),'status':'running'}
        with patch('backend.workflow.store.load_glossary',return_value=self.glossary):
            workflow.run(job,data)
        self.assertEqual(job['status'],'complete',job.get('error') or job.get('result',{}).get('errors'))
        outputs = job['result']['outputs']
        self.assertEqual([o['translation_mode'] for o in outputs],['compressed','faithful','faithful'])
        self.assertEqual([Path(o['path']).suffix for o in outputs],['.pdf','.pdf','.docx'])
        self.assertIn('PDF 固定文字区域',calls[0][0])
        self.assertIn('文案压缩',calls[0][1])
        self.assertTrue(all('忠实翻译' in system and 'PDF 固定文字区域' not in prompt for prompt,system in calls[1:]))
        self.assertEqual(history.resume_options(job['id'])['pdf_modes'], data['pdf_modes'])

    def test_direct_pdf_compacts_overflow_before_reducing_font(self):
        from unittest.mock import Mock
        from backend import pdf_direct
        source = self.root / 'cell.pdf'
        pdf_fixture(source)
        with pdf_direct.pdf_output({'direct_pdf':[str(source)], 'direction':'zh-en'}):
            document = pdf_direct.open_direct(str(source))
            key, paragraph, *_ = document.paragraphs[0]
            group, _ = pdf_direct._layout(str(source))[key]
            area = pdf_direct.TextArea(100, 760, 747)
            model = Mock()
            long_copy = 'The pixel pitch is 2.5 mm.'
            short_copy = 'Pitch: 2.5 mm.'
            model.chat_json.side_effect = [
                {'translation':short_copy}, {'equivalent':False},
                {'translation':short_copy}, {'equivalent':True},
            ]
            with patch.object(pdf_direct, '_layout', return_value={key:(group, area)}):
                def compact():
                    pdf_direct.compact_to_fit(document, {key:paragraph}, [key], 'en-US', model, threading.Event())

                paragraph.text = long_copy
                compact()
                self.assertEqual(paragraph.text, long_copy)
                compact()
                self.assertEqual(paragraph.text, short_copy)
                compact()
                self.assertEqual(model.chat_json.call_count, 4)
                _, metrics = pdf_direct._font_path('en-US', group[0].bold, True)
                size, _ = pdf_direct._fit(paragraph.text, metrics, group[0].size, area.width, area.height)
                self.assertEqual(size, group[0].size)

    def test_image_text_rejoins_wrapped_prose_but_keeps_layout_boundaries(self):
        from backend.pdf_image_ocr import paragraphs
        lines = [
            {'text':'操作说明','box':(20,10,100,38)},
            {'text':'连接显示器后，请先打开电源开关并等待设备','box':(20,66,400,86)},
            {'text':'完成初始化。','box':(20,96,140,116)},
            {'text':'1. 选择输入源','box':(20,152,155,172)},
            {'text':'2. 确认信号','box':(20,182,140,202)},
            {'text':'参数 状态','box':(20,220,304,240),'words':[
                {'text':'参数','box':(20,220,60,240)}, {'text':'状态','box':(264,220,304,240)}]},
        ]
        self.assertEqual(paragraphs(lines, 'zh-CN').splitlines(), [
            '操作说明','连接显示器后，请先打开电源开关并等待设备完成初始化。',
            '1. 选择输入源','2. 确认信号','参数','状态'])
        self.assertEqual(paragraphs([
            {'text':'The display is connected to','box':(15,10,230,28)},
            {'text':'the controller.','box':(15,37,130,55)}], 'en-US'), 'The display is connected to the controller.')

    def test_image_translation_keeps_icon_pixels_and_original_file(self):
        from backend import image_translation
        from PIL import Image, ImageDraw
        from unittest.mock import Mock
        source = self.root / 'screen.png'
        image = Image.new('RGBA', (220, 60), '#222629')
        draw = ImageDraw.Draw(image)
        draw.ellipse((8, 18, 22, 32), fill='#06ad83')
        draw.rectangle((40, 18, 70, 32), fill='#ffffff')
        image.save(source)
        original = source.read_bytes()
        line = {'id': 0, 'text': '设置', 'box': (40,18,71,33)}
        model = Mock()
        model.chat_images_json.return_value = {'items':[{'id':0,'source':'设置','translation':'Settings'}]}
        job = {'id':'picture','status':'running','cancel':threading.Event()}
        with patch.object(image_translation, '_read_ocr', return_value=({'lines':[]}, image, 1)), \
             patch.object(image_translation, '_locate', return_value=([line], image)):
            workflow.run(job, {'kind':'translate','paths':[str(source)],'direction':'zh-en','_client':model})
        self.assertEqual(job['status'],'complete',job.get('result'))
        output, = job['result']['outputs']
        self.assertEqual(output['translated'],1)
        self.assertEqual(source.read_bytes(),original)
        with Image.open(output['path']) as result:
            self.assertEqual(result.size,image.size)
            self.assertEqual(result.crop((0,0,30,60)).tobytes(),image.crop((0,0,30,60)).tobytes())
            self.assertNotEqual(result.tobytes(),image.tobytes())

    def test_image_label_retries_only_the_missing_or_oversized_entry(self):
        from PIL import Image, ImageDraw
        from unittest.mock import Mock
        from backend import image_translation as pictures
        image = Image.new('RGBA', (260,120), (255,255,255,0))
        draw = ImageDraw.Draw(image)
        draw.rectangle((15,15,80,32),fill='#202122')
        draw.rectangle((15,75,80,92),fill='#202122')
        lines = [{'id':0,'text':'输入信号','box':(15,15,81,33)},
                 {'id':1,'text':'状态','box':(15,75,81,93)}]
        model = Mock()
        model.chat_images_json.side_effect = [
            {'items':[{'id':0,'translation':'Input source'}]},
            {'items':[{'id':1,'translation':'A very long phrase that cannot possibly fit into this limited display area'}]}]
        model.chat_json.return_value = {'translation':'Status'}
        with patch.object(pictures,'_read_ocr',return_value=({'lines':[]},image,1)), \
             patch.object(pictures,'_locate',return_value=(lines,image)):
            output, count, warnings = pictures.translate_image(image,'zh-en',model,threading.Event())
        self.assertEqual(count,2)
        self.assertEqual(warnings,[])
        self.assertEqual(model.chat_images_json.call_count,2)
        self.assertEqual(model.chat_json.call_count,1)
        self.assertEqual([v['id'] for v in json.loads(model.chat_images_json.call_args.args[0])['lines']],[1])
        for box in [(0,0,250,42),(0,60,250,110)]:
            self.assertGreater(output.crop(box).getextrema()[3][1],240)

    def test_image_batch_keeps_complete_items_after_truncation(self):
        from PIL import Image
        from unittest.mock import Mock
        from backend.image_translation import _image_batches
        from backend.llm.client import LLMTruncated
        image = Image.new('RGB', (220, 150), 'white')
        lines = [{'id':i, 'text':'标签', 'box':(10, 30*i, 55, 30*i+20)} for i in range(3)]
        model = Mock()
        model.chat_images_json.side_effect = [
            LLMTruncated('truncated', '{"items":[{"id":0,"translation":"Label"},{"id":1,'),
            {'items':[{'id':1,'translation':''}]},
            {'items':[{'id':2,'translation':'Status'}]}]
        result = _image_batches(model, {'lines':lines, 'dimensions':image.size},
                                image, 'translate', threading.Event())
        self.assertEqual({v['id']:v['translation'] for v in result}, {0:'Label',1:'',2:'Status'})
        requests = [json.loads(call.args[0]) for call in model.chat_images_json.call_args_list]
        self.assertEqual([[v['id'] for v in req['lines']] for req in requests], [[0,1,2],[1],[2]])

    def test_ocr_punctuation_does_not_split_one_label(self):
        from PIL import Image
        from backend.image_translation import _locate
        image = Image.new('RGBA', (200, 60), 'white')
        words = [{'text':'显', 'box':(10,10,27,30)}, {'text':'·', 'box':(30,23,32,25)},
                 {'text':'示', 'box':(35,10,51,30)}]
        ocr = {'lines':[{'box':(10,10,51,30),'text':'显·示','words':words}]}
        lines, _ = _locate(image, 'zh-CN', threading.Event(), read=(ocr,image,1))
        self.assertEqual([v['text'] for v in lines], ['显·示'])

    def test_vision_recovers_faint_wrapped_text_and_preserves_adjacent_control(self):
        from PIL import Image, ImageDraw
        from backend import image_translation as pictures
        image = Image.new('RGBA', (320,110), '#444444')
        draw = ImageDraw.Draw(image)
        draw.text((12,6), 'Display mode', fill='white', font=pictures._font('en-US',16,False))
        draw.ellipse((145,6,165,26),fill='green')
        draw.text((10,42), 'Changes take effect', fill='#858585', font=pictures._font('en-US',15,False))
        draw.text((10,62), 'after restarting.', fill='#858585', font=pictures._font('en-US',15,False))
        first = {'lines':[{'box':(12,9,113,24),'text':'Display mode',
                           'words':[{'box':(12,9,63,24),'text':'Display'},
                                    {'box':(70,9,113,24),'text':'mode'}]}]}
        second = {'lines':[{'box':(10,42,153,59),'text':'Changes take effect'},
                           {'box':(10,62,145,79),'text':'after restarting.'}]}
        with patch.object(pictures, '_read_ocr', return_value=(second, image, 1)):
            lines,_ = pictures._locate(image, 'en-US', threading.Event(),
                                       read=(first,image,1), vision=True)
        self.assertEqual(len(lines), 2)
        self.assertEqual(lines[0]['text'], 'Display mode')
        self.assertTrue(lines[1]['faint'])
        self.assertEqual(lines[1]['box'], (10,42,153,79))
        regions = [pictures._region(image, line, lines, value)
                   for line, value in zip(lines, ('表示モード','再起動後に反映されます。'))]
        out = pictures.render_image(image, regions, 'ja-JP')
        self.assertEqual(out.crop((145,6,166,27)).tobytes(), image.crop((145,6,166,27)).tobytes())
        self.assertNotEqual(out.crop((10,42,153,79)).tobytes(), image.crop((10,42,153,79)).tobytes())

    def test_rounded_screenshot_keeps_opaque_labels_and_panel_boundaries(self):
        from PIL import Image, ImageDraw
        from backend import image_translation as pictures
        image = Image.new('RGBA', (240,90), '#242628')
        draw = ImageDraw.Draw(image)
        draw.rectangle((0,0,6,6), fill=(0,0,0,0))
        draw.rectangle((130,0,239,89), fill='#202224')
        draw.rectangle((20,34,70,50), fill='white')
        word = {'box':(20,34,71,51),'text':'设置'}
        ocr = {'lines':[{**word,'words':[word]}]}
        lines, _ = pictures._locate(image,'zh-CN',threading.Event(),read=(ocr,image,1))
        self.assertEqual(len(lines), 1)
        region = pictures._region(image,lines[0],lines,'Settings')
        out = pictures.render_image(image,[region],'en-US')
        self.assertEqual(out.getchannel('A').tobytes(),image.getchannel('A').tobytes())
        self.assertEqual(out.crop((130,0,240,90)).tobytes(),image.crop((130,0,240,90)).tobytes())
        self.assertNotEqual(out.tobytes(), image.tobytes())

    def test_vision_leaves_confirmed_identifier_pixels_untouched(self):
        from PIL import Image, ImageDraw
        from unittest.mock import Mock
        from backend import image_translation as pictures
        image = Image.new('RGBA', (320,90), '#444444')
        ImageDraw.Draw(image).text((20,25), 'ABC-12345', font=pictures._font('en-US',18,False),fill='white')
        line = {'id':0, 'text':'BC', 'box':(32,29,65,43)}
        model = Mock()
        model.chat_images_json.return_value = {'items':[{'id':0,'source':'ABC-12345','translation':'ABC-12345'}]}
        with patch.object(pictures,'_read_ocr',return_value=({'lines':[],'position_only':True},image,1)), \
             patch.object(pictures,'_locate',return_value=([line],image)), \
             patch.object(pictures,'_unread_labels',return_value=[]):
            output,count,warnings=pictures.translate_image(image,'en-US>ja-JP',model,threading.Event())
        self.assertEqual((count,warnings),(0,[]))
        self.assertEqual(output.tobytes(),image.tobytes())
        payload = json.loads(model.chat_images_json.call_args.args[0])
        self.assertLess(payload['lines'][0]['box'][0],32)

    def test_transparent_image_uses_visible_ink_instead_of_hidden_rgb(self):
        from PIL import Image, ImageDraw
        from backend import image_translation as pictures
        image = Image.new('RGBA', (260, 120), (0, 0, 0, 0))
        draw = ImageDraw.Draw(image)
        draw.rectangle((12, 8, 64, 26), fill=(45, 43, 41, 255))
        draw.rectangle((15, 11, 22, 15), fill=(255, 255, 255, 0))
        draw.rectangle((12, 56, 66, 72), fill=(45, 43, 41, 255))
        line = {'id':0, 'text':'设置', 'box':(12, 8, 65, 27)}
        extra = pictures._unread_labels(image, [line])
        self.assertEqual([v['box'] for v in extra], [(12,56,67,73)])
        region = pictures._region(image, line, [line], 'Settings')
        result = pictures.render_image(image, [region], 'en-US')
        ink = result.crop(region.area)
        self.assertGreater(ink.getchannel('A').getextrema()[1], 240)
        self.assertIn((45,43,41,255), ink.getdata())
        self.assertEqual(result.crop((0,50,260,120)).tobytes(),image.crop((0,50,260,120)).tobytes())

    def test_pdf_image_translation_keeps_soft_mask_and_rotation_after_save(self):
        import pypdfium2 as pdfium
        from PIL import Image, ImageDraw
        from backend import image_translation
        source = self.root / 'masked.pdf'
        output = self.root / 'translated.pdf'
        picture = Image.new('RGBA', (80, 36), (0,0,0,0))
        ImageDraw.Draw(picture).rectangle((9, 7, 65, 20), fill=(35,40,55,180))
        matrix = pdfium.PdfMatrix(0, 80, -36, 0, 86, 10)
        with pdfium.PdfDocument.new() as pdf:
            page = pdf.new_page(120, 120)
            obj = pdfium.PdfImage.new(pdf)
            bitmap = pdfium.PdfBitmap.from_pil(picture)
            self.assertTrue(pdfium.raw.FPDFImageObj_SetBitmap(None, 0, obj, bitmap))
            obj.set_matrix(matrix)
            page.insert_obj(obj)
            page.gen_content()
            pdf.save(source)

        def translate(raw, label):
            image = Image.open(io.BytesIO(raw)).convert('RGBA')
            self.assertEqual(image.size, picture.size)
            self.assertEqual(image.getpixel((0,0))[3], 0)
            self.assertEqual(image.getpixel((12,12))[3], 180)
            ImageDraw.Draw(image).rectangle((11,9,26,16), fill=(255,0,0,255))
            return image

        image_translation._embedded_pdf(source, output, translate)
        with pdfium.PdfDocument(output) as pdf:
            page = pdf[0]
            obj, = page.get_objects(filter=[pdfium.raw.FPDF_PAGEOBJ_IMAGE])
            self.assertEqual(obj.get_matrix(), matrix)
            result = image_translation._pdf_bitmap(obj)
            self.assertEqual(result.getpixel((0,0))[3], 0)
            self.assertEqual(result.getpixel((12,12)), (255,0,0,255))
            self.assertEqual(result.getpixel((40,12))[3], 180)
            rendered = page.render().to_pil().convert('RGB')
            self.assertEqual(rendered.getpixel((60,100)), (99,103,113))
            self.assertEqual(rendered.getpixel((60,105)), (255,255,255))

    def test_direct_pdf_reserves_inline_images_on_both_sides_of_text(self):
        import pypdfium2 as pdfium
        from backend import pdf_direct
        from pypdf import PdfReader
        source = self.root / 'inline.pdf'
        pdf_fixture(source, '按钮')
        writer = PdfWriter()
        page = writer.add_page(PdfReader(source).pages[0])
        icon = DecodedStreamObject()
        icon.set_data(b'\x00')
        icon.update({NameObject('/'+key):NumberObject(value) for key,value in
                     [('Width',1),('Height',1),('BitsPerComponent',8)]})
        icon.update({NameObject('/Subtype'):NameObject('/Image'), NameObject('/Type'):NameObject('/XObject'),
                     NameObject('/ColorSpace'):NameObject('/DeviceGray')})
        page['/Resources'][NameObject('/XObject')] = DictionaryObject({NameObject('/Im'):writer._add_object(icon)})
        stream = DecodedStreamObject()
        stream.set_data(page.get_contents().get_data() +
                        b' q 12 0 0 12 100 750 cm /Im Do Q BT /F1 12 Tf 112 750 Td <6309> Tj ET')
        page[NameObject('/Contents')] = writer._add_object(stream)
        writer.write(source)
        output = self.root / 'output.pdf'
        with pdf_direct.pdf_output({'direct_pdf':[str(source)], 'direction':'zh-en'}):
            doc = pdf_direct.open_direct(str(source))
            self.assertEqual(len(doc.paragraphs), 2)
            doc.paragraphs[0][1].text = 'Select a playback control'
            doc.paragraphs[1][1].text = 'to play the selected file'
            doc.save(output)
        with pdfium.PdfDocument(output) as pdf:
            page = pdf[0]
            image, = pdf_direct._images(page, pdfium.raw)
            spans, objects = pdf_direct._spans(page, pdfium.raw)
            left, right = (pdf_direct._regions(spans))
            self.assertLess(max(objects[s.index].get_bounds()[2] for s in left[1]), image[0])
            self.assertGreater(min(objects[s.index].get_bounds()[0] for s in right[1]), image[2])

    def test_direct_pdf_and_word_are_independent_in_one_batch(self):
        from backend.pdf_direct import pdf_output
        from backend.formats import output_extension
        from backend.extract.office import open_office
        from backend.replacer.pptx_package import save_office
        from pypdf import PdfReader
        source = self.file('.pdf')
        other = self.root / 'other.pdf'
        pdf_fixture(other)
        before = store.fingerprint(source)
        with pdf_output({'direct_pdf': [str(source)], 'direction': 'zh-en'}):
            self.assertEqual(output_extension(other), '.docx')
            result = self.translate(source)
            output = Path(result['path'])
            self.assertEqual(output.suffix, '.pdf')
            self.assertEqual(len(PdfReader(output).pages), 1)
            self.assertEqual(extract(str(output))[0].text, ENGLISH)
            doc, rows, _ = open_office(output)
            rows[0][1].text = 'Updated pixel pitch; check the display.'
            corrected = self.root / 'corrected.pdf'
            save_office(output, doc, corrected, [rows[0][0]])
            self.assertEqual(extract(str(corrected))[0].text, 'Updated pixel pitch; check the display.')
        self.assertEqual(output_extension(source), '.docx')
        self.assertEqual(before, store.fingerprint(source))

    def test_direct_pdf_uses_page_integrity_instead_of_extracted_string_equality(self):
        from dataclasses import replace
        from backend import pdf_direct
        from backend.document_translation_core import verify_translation_delivery
        from backend.reverse_translation import audit_saved
        from backend.extract.office import open_office
        source = self.file('.pdf')
        with pdf_direct.pdf_output({'direct_pdf':[str(source)], 'direction':'zh-en'}):
            read = pdf_direct._read
            def alternate_reader(path):
                pages = read(path)
                if Path(path) != source:
                    group = pages[0][0][1]
                    group[0] = replace(group[0], text=group[0].text.replace(' ', ' ').replace('p', 'P'))
                return pages
            with patch.object(pdf_direct, '_read', side_effect=alternate_reader):
                result = self.translate(source)
            output = Path(result['path'])
            self.assertEqual(result['untranslated'], 0)
            self.assertTrue(output.is_file())
            _, rows, _ = open_office(source)
            rows[0][1].text = ENGLISH
            audit = audit_saved(output, {rows[0][0]: rows[0][1]})
            self.assertEqual(audit['issues'], [])
            verify_translation_delivery(output, 'zh-en', source=source)
            wrong_pages = self.root / 'wrong-pages.pdf'
            writer = PdfWriter()
            writer.add_blank_page(600, 800)
            writer.add_blank_page(600, 800)
            writer.write(wrong_pages)
            with self.assertRaisesRegex(ValueError, '页数'):
                pdf_direct.verify_delivery(wrong_pages, source)

    def test_direct_pdf_isolates_a_region_write_failure(self):
        from backend import pdf_direct
        from backend.extract.office import open_office
        from backend.replacer.pptx_package import save_office
        from pypdf import PdfReader
        source = self.file('.pdf')
        writer = PdfWriter()
        reader = PdfReader(source)
        for _ in range(2):
            writer.add_page(reader.pages[0])
        two_pages = self.root / 'two.pdf'
        writer.write(two_pages)
        dest = self.root / 'result.pdf'
        with pdf_direct.pdf_output({'direct_pdf':[str(two_pages)], 'direction':'zh-en'}):
            doc, rows, _ = open_office(two_pages)
            for _, paragraph, *_ in rows:
                paragraph.text = ENGLISH
            real = pdf_direct._prepare_text
            def fail_first_region(*args):
                if prepare.call_count == 1:
                    raise ValueError('font')
                return real(*args)
            with patch.object(pdf_direct, '_prepare_text', side_effect=fail_first_region) as prepare:
                save_office(two_pages, doc, dest, [row[0] for row in rows])
            self.assertEqual([s.text for s in extract(str(dest))], [SOURCE, ENGLISH])
            self.assertEqual(doc._star_pdf_layout_warnings[0]['slide'], 1)

    def test_pdf_text_layer_exports_real_word_and_rejects_overwrite(self):
        source = self.file('.pdf'); before = store.fingerprint(source)
        self.assertEqual(extract(str(source))[0].text,SOURCE)
        result = self.translate(source); output = Path(result['path'])
        self.assertEqual(output.suffix,'.docx'); self.assertEqual(Document(output).paragraphs[0].text,ENGLISH)
        self.assertIn('重新排版',result['layout_note']); self.assertTrue(result['warnings'])
        self.assertEqual(before,store.fingerprint(source)); self.assertTrue(result['comparison_id'])
        self.assertEqual(comparison.read(result['comparison_id'])['rows'][0]['translation'],ENGLISH)
        with self.assertRaisesRegex(ValueError,'不能覆盖'):
            workflow._apply_report({'path':str(source),'overwrite':True},{})

    def test_scan_and_encrypted_pdf_have_actionable_messages(self):
        source = self.root/'scan.pdf'; writer = PdfWriter(); writer.add_blank_page(600,800); writer.write(source)
        with self.assertRaisesRegex(ValueError,'OCR'): extract(str(source))
        writer.encrypt('test-password'); writer.write(source)
        with self.assertRaisesRegex(ValueError,'加密'): extract(str(source))

    def test_direct_pdf_proofreading_save_produces_word_even_without_changes(self):
        source = self.root/'english.pdf'; pdf_fixture(source,'The pixel pitch is 2.5 mm.')
        job = {'id':'pdf-check','cancel':threading.Event()}
        with patch('backend.workflow.store.load_glossary',return_value=self.glossary): workflow.run(job,{'kind':'check','paths':[str(source)],'use_llm':False})
        output = workflow.apply_report({'report_id':job['id'],'path':str(source),'selected':{},'save_unchanged':True})['output']
        self.assertEqual(Path(output).suffix,'.docx'); self.assertEqual(Document(output).paragraphs[0].text,'The pixel pitch is 2.5 mm.')

    def test_final_only_translation_and_review_keeps_structure_and_one_public_output(self):
        def rule_review(segments,glossary,*args,**kwargs):
            found,stats = check_segments(segments,glossary,False,cancel=kwargs.get('cancel'))
            stats['model_status'] = 'complete'; return found,stats
        for extension in ['.txt','.md','.html','.json','.srt','.ass','.xlsx','.epub','.pdf']:
            with self.subTest(extension=extension):
                source = self.file(extension); folder = self.root/('public-'+extension); folder.mkdir()
                job = {'id':'final-'+extension,'cancel':threading.Event(),'status':'running'}
                with patch('backend.workflow.store.load_glossary',return_value=self.glossary),patch('backend.workflow.check_segments',side_effect=rule_review):
                    workflow.run(job,{'kind':'translate_review','combined_output':'final','paths':[str(source)],'output_dir':str(folder),'_client':Model()})
                self.assertEqual(job['status'],'complete',job)
                result=job['result'];self.assertNotIn('report',result)
                self.assertTrue(result['outputs'][0]['auto_exported'])
                output=Path(result['outputs'][0]['path']);self.assertEqual(list(folder.iterdir()),[output])
                self.assertEqual(output.suffix,'.docx' if extension == '.pdf' else extension)
                self.assertIn(ENGLISH,[s.text for s in extract(str(output))])
                self.assertNotIn('_Draft',output.name)

    def test_cancel_does_not_create_partial_output(self):
        for extension in ['.txt','.xlsx','.pdf']:
            path = self.file(extension); cancel = threading.Event(); cancel.set(); folder = self.root/'cancel'
            with self.assertRaises(Cancelled): self.translate(path,output_dir=folder,cancel=cancel)
            self.assertFalse(folder.exists())

    def test_utf16_bom_and_gb18030_encoding_survive(self):
        for encoding in ['utf-8-sig','utf-16','gb18030']:
            source = self.file('.txt'); source.write_bytes((SOURCE+'\r\n').encode(encoding))
            output = Path(self.translate(source)['path']).read_bytes()
            self.assertEqual(output,(ENGLISH+'\r\n').encode(encoding))

    def test_html_entities_and_script_do_not_enter_translation(self):
        path = self.file('.html','<p>屏幕 &amp; 显示</p><script>window.secret="中文"</script><pre>保留代码</pre>')
        segments = extract(str(path)); self.assertEqual([s.text for s in segments],['屏幕 & 显示'])
        document,paras,_ = open_office(str(path)); paras[0][1].text = 'Screen & display <value>'
        destination = self.root/'safe.html'; document.save(destination)
        self.assertEqual(destination.read_text(encoding='utf-8'),'<p>Screen &amp; display &lt;value&gt;</p><script>window.secret="中文"</script><pre>保留代码</pre>')
        path.write_text('<p>屏幕 &copy 显示</p>',encoding='utf-8')
        document,paras,_ = open_office(str(path)); self.assertEqual(paras[0][1].text,'屏幕 © 显示')
        paras[0][1].text = 'Screen'; document.save(destination)
        self.assertEqual(destination.read_text(encoding='utf-8'),'<p>Screen</p>')

    def test_json_keys_and_paths_are_not_modified_and_duplicate_keys_rejected(self):
        path = self.file('.json','{"中文键":"中文值","path":"C:\\\\目录\\\\文件.txt","url":"https://example.com/中文"}')
        self.assertEqual([s.text for s in extract(str(path))],['中文值'])
        path.write_text('{"a":1,"a":2}')
        with self.assertRaisesRegex(ValueError,'重复键名'): extract(str(path))

    def test_invalid_subtitles_are_not_silently_corrupted(self):
        path = self.file('.srt','1\nnot a timestamp\n中文\n')
        with self.assertRaisesRegex(ValueError,'时间轴'): extract(str(path))
        path = self.file('.ass','[Events]\nFormat: Text, Start\nDialogue: 中文,0:00:01.00')
        with self.assertRaisesRegex(ValueError,'最后'): extract(str(path))

    def test_markdown_reference_targets_and_embedded_code_are_immutable(self):
        source = self.file('.md','[中文标题][中文标识]\n\n[中文标识]: https://example.com/中文\n<script>const value="保留代码";</script>')
        self.assertEqual([s.text for s in extract(str(source))],['中文标题'])

    def test_subtitle_model_line_breaks_cannot_create_new_cues_or_events(self):
        for kind in ['.srt','.ass']:
            source = self.file(kind); document,paragraphs,_ = open_office(str(source))
            paragraphs[0][1].text = 'New\r\ntext'
            output = self.root/('output'+kind); document.save(output)
            self.assertIn('New text',[s.text for s in extract(str(output))])
            self.assertEqual(len(extract(str(output))),len(extract(str(source))))

    def test_lan_accepts_the_same_formats_without_requiring_office_zip_for_text(self):
        for extension in ['.txt','.md','.html','.json','.srt','.ass','.xlsx','.epub','.pdf']:
            path = self.file(extension)
            saved = lan_service.save_upload(FileStorage(stream=io.BytesIO(path.read_bytes()),filename=path.name),self.root/'uploads')
            self.assertEqual(Path(saved).read_bytes(),path.read_bytes())
        with self.assertRaisesRegex(ValueError,'不支持'): lan_service.save_upload(FileStorage(stream=io.BytesIO(b'bad'),filename='bad.exe'),self.root/'uploads')

    def test_text_comparison_and_preview_are_escaped_and_keep_original_snapshot(self):
        source = self.file('.html','<p>'+SOURCE+'</p><script>evil()</script>')
        result = self.translate(source); source.unlink()
        preview = document_preview.preview(result['comparison_id'],'source')
        self.assertIn('正文阅读预览',preview); self.assertIn(SOURCE,preview); self.assertNotIn('evil()',preview)
        self.assertIn('不还原',preview)

    def test_frontend_supported_formats_match_backend(self):
        import re
        ui = (Path(__file__).resolve().parents[1]/'renderer/document-input.js').read_text(encoding='utf-8')
        names = re.search(r'const extensions = \[(.*?)\]',ui)[1]
        self.assertEqual({'.'+s for s in re.findall(r"'([^']+)'",names)},formats.SUPPORTED)


if __name__ == '__main__': unittest.main()
