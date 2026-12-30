"""Background jobs, progress, source identity and safe export of reviewed changes."""
import os
import threading
import uuid
import tempfile
import logging
import shutil
import re
from pathlib import Path
from .extract import extract
from .extract.office import open_office
from .glossary import store
from .matcher import check_segments
from .references import ReferenceIndex
from .translation import translate_file, Cancelled, check_cancel, output_path, OUTPUT_LOCK, TRANSLATION_MODES
from .replacer.run_utils import replace_spans,styled_edits
from .matcher.retriever import _form_pattern
from .models import RunInfo, Finding
from .replacer.pptx_package import save_office
from .replacer.pptx_layout import fit_document, capture_layout
from .replacer.pptx_style_manifest import capture_styles,verify_styles
from .replacer.text_runs import text_runs
from . import officecli_bridge
from .pptx_visual_review import review_pptx
from .document_input import validate_document_input
from . import history
from . import task_queue
from . import document_languages
from . import document_resume
from .llm.client import LLMClient
from .text_integrity import CHINESE, contains_chinese, prose
from .document_translation_core import IncompleteTranslation, verify_translation_delivery, publish_new_file

JOBS = {}
REPORTS = {}
LOCK = threading.Lock()
INITIAL_PENDING_NOTICE = '最终文件已保存，初稿尚未交付。可以继续任务补交初稿。'


def snapshot(job):
    value = {k:v for k,v in job.items() if k != 'cancel' and not k.startswith('_')}
    result = value.get('result')
    if result and (job.get('kind') == 'translate' or job.get('automatic_combined')):
        value['result'] = {**result, 'outputs':[output for output in result.get('outputs',[]) if not output.get('staged')]}
    return value


def output_needs_processing(output):
    return bool(output.get('draft_pending') or output.get('initial_pending') or output.get('untranslated') or output.get('review_error') or
        any(item.get('retryable') or item.get('kind') in ('untranslated', 'chinese', 'structure', 'text')
            for item in (output.get('output_audit') or {}).get('issues', [])) or
        any(item.get('service_unavailable') for item in output.get('review_items', [])))


def publish_translation_copy(output, directory, cancel, *, incomplete=False, expected_hash=None):
    draft = Path(output['path'])
    suffix=document_languages.SUFFIXES[document_languages.pair(output.get('direction','zh-en'))[1]]
    with OUTPUT_LOCK:
        destination = output_path(output['source'], directory, suffix+('_Draft' if incomplete else ''), extension=draft.suffix)
        fd, temporary = tempfile.mkstemp(prefix='.star-delivery-', suffix=draft.suffix, dir=destination.parent)
        os.close(fd)
        try:
            shutil.copyfile(draft, temporary)
            if expected_hash and store.fingerprint(temporary)!=expected_hash:
                raise ValueError('初稿在保存期间发生变化，请继续任务重试。')
            def guard():
                check_cancel(cancel)
                if output.get('source_fingerprint') and store.fingerprint(output['source']) != output['source_fingerprint']:
                    raise ValueError('原稿在处理期间发生变化，请重新开始。')
            publish_new_file(temporary, destination, guard)
        finally:
            Path(temporary).unlink(missing_ok=True)
    return str(destination)


def publish_usable_translation(result, cancel):
    direction = result.get('direction', 'zh-en')
    source = result['source']
    if Path(result['path']).suffix.lower() == '.pdf' and result.get('untranslated'):
        result.update(draft=True, draft_pending=True, translation_complete=False, status='needs_review')
    try:
        verify_translation_delivery(result['path'], direction, untranslated=result.get('untranslated', 0),
                                    audit=result.get('output_audit'), source=source)
    except IncompleteTranslation:
        if not (result.get('translated') or result.get('partially_translated')):
            raise
        verify_translation_delivery(result['path'], direction, source=source, allow_incomplete=True)
        result.update(draft=True, draft_pending=True, translation_complete=False, status='needs_review')
    result.update(path=publish_translation_copy(result, result['target_dir'], cancel,
                  incomplete=result.get('draft_pending', False)), staged=False)
    if result.get('comparison_id'):
        from . import comparison
        try:
            comparison.update(result['comparison_id'], result['path'])
        except Exception:
            result['comparison_id'] = None


def publish_initial_translation(output, draft, cancel, file_progress=None):
    output.update(translation_path=None,initial_pending=True)
    output['warnings']=[item for item in output.get('warnings',[]) if item.get('reason')!=INITIAL_PENDING_NOTICE]
    try:
        draft_hash=store.fingerprint(draft['path'])
        previous=document_resume.saved_stage(file_progress,'initial')
        if previous and previous['output']['draft_hash']==draft_hash:
            output['translation_path']=previous['output']['path']
        else:
            verify_translation_delivery(draft['path'],draft.get('direction','zh-en'),untranslated=draft.get('untranslated',0),
                                        audit=draft.get('output_audit'),source=draft['source'])
            output['translation_path']=publish_translation_copy(draft,output['target_dir'],cancel,expected_hash=draft_hash)
            document_resume.remember_stage(file_progress,'initial',{'path':output['translation_path'],'draft_hash':draft_hash})
        output['initial_pending']=False
    except Cancelled:
        raise
    except IncompleteTranslation:
        pass
    except Exception:
        logging.getLogger(__name__).exception('Could not publish the separately requested initial translation')
    if output['initial_pending']:
        output['status']='needs_review'
        output['warnings'].append({'reason':INITIAL_PENDING_NOTICE,'text':''})


def can_resume_processing(job, outcome):
    """Manual decisions and layout advice are not interrupted model work."""
    result = job.get('result') or {}
    stats = result.get('stats') or {}
    if outcome in ('failed', 'cancelled') or job.get('error') or result.get('errors'):
        return True
    if stats.get('errors') or stats.get('truncated'):
        return True
    processing = stats.get('review_processing_status', stats.get('model_status'))
    if processing in ('partial', 'unavailable', 'cancelled', 'not_started'):
        return True
    return any(output_needs_processing(output) for output in result.get('outputs', []))


def start(data, *, check_language=False):
    if data.get('kind') == 'text':
        from .text_translation import start as start_text
        return start_text(data)
    confirmed_language = data.get('confirm_source_language') is True
    resume_row=None
    if data.get('resume_from'):
        with LOCK:
            active=JOBS.get(data['resume_from'])
            if active and active['status'] in ('queued','running'):
                raise ValueError('该任务仍在处理中，请先查看当前进度。')
        resume_row=history.record(data['resume_from'])
        data=history.resume_options(data['resume_from'])
    if data.get('kind') not in ('check','translate','translate_review'):
        raise ValueError('任务类型不正确')
    data=document_languages.normalize(data)
    data.setdefault('include_ppt_notes',False)
    if type(data['include_ppt_notes']) is not bool:raise ValueError('处理演讲者备注选项应为开启或关闭。')
    if data.get('translation_mode','faithful') not in TRANSLATION_MODES:raise ValueError('翻译方式不正确')
    if data.get('combined_output', 'both') not in ('both', 'final'):
        raise ValueError('输出方式不正确')
    if type(data.get('workers',3)) is not int or data.get('workers',3) not in (1,3): raise ValueError('处理速度设置不正确')
    paths = data.get('paths')
    if not isinstance(paths,list) or not paths or len(paths)>100 or any(not isinstance(p,str) for p in paths):
        raise ValueError('请选择 1–100 个文档')
    from .image_translation import is_image
    if any(is_image(p) for p in paths) and (data['kind'] != 'translate' or not all(is_image(p) for p in paths)):
        raise ValueError('请在图片翻译中单独选择图片。')
    if type(data.get('include_images', False)) is not bool:
        raise ValueError('图片翻译选项应为开启或关闭。')
    if data['kind'] == 'check':
        data.pop('include_images', None)
    for path in paths + (data.get('references') or []) + (data.get('glossary_imports') or []):
        validate_document_input(path)
    data = dict(data)
    direct = data.get('direct_pdf', [])
    if not isinstance(direct, list) or any(not isinstance(p, str) or p not in paths or
            Path(p).suffix.lower() != '.pdf' for p in direct) or (direct and data['kind'] == 'check'):
        raise ValueError('PDF 输出设置与本次翻译文件不匹配。')
    if any(p in (data.get('document_fonts') or {}) for p in direct):
        raise ValueError('PDF 直出保留原版式，请在输出 Word 时设置译文字体。')
    pdf_modes = data.get('pdf_modes', {})
    if not isinstance(pdf_modes,dict) or any(p not in direct or value not in TRANSLATION_MODES
                                            for p,value in pdf_modes.items()):
        raise ValueError('PDF 翻译方式与本次直出文件不匹配。')
    if 'compressed' in pdf_modes.values() and data.get('translation_engine') == 'offline':
        raise ValueError('离线翻译不支持 PDF 文案压缩，请使用默认方式。')
    if data.get('document_fonts'):
        from .document_fonts import validate as validate_fonts
        if data['kind'] == 'check':
            raise ValueError('字体设置仅用于翻译任务。')
        active = validate_fonts(data.pop('document_fonts'), paths, document_languages.pair(data['direction'])[1])
        if active:
            data['document_fonts'] = active
    if check_language and data['kind'] != 'check' and not confirmed_language:
        mismatches = document_languages.source_mismatches(data)
        if mismatches:
            source, target = document_languages.pair(data['direction'])
            return {'language_prompt': {'source': document_languages.LANGUAGES[source],
                                        'target': document_languages.LANGUAGES[target], 'files': mismatches}}
    if data['kind'] != 'check' or data.get('use_llm', True):
        engine = data.get('translation_engine', 'configured')
        if engine == 'offline':
            if data['kind'] == 'check':
                raise ValueError('独立校对请使用「深度审校」选项。')
            from .offline_translation import ready
            ready(*document_languages.pair(data['direction']))
            data['use_llm'] = False
        elif engine == 'configured':
            data['_client'] = LLMClient()  # freeze this task's connection before enqueueing
        else:
            raise ValueError('请选择有效的翻译引擎。')
    with LOCK:
        if task_queue.MAINTENANCE:
            raise ValueError('正在校验安装文件，请稍后开始任务。')
        if sum(j['status'] in ('queued','running') for j in JOBS.values()) >= task_queue.MAX_ACTIVE:
            raise ValueError('待处理任务已满，请等待部分任务完成。')
        job = {'id':uuid.uuid4().hex,'kind':data['kind'],'status':'queued','done':0,'total':0,
               'message':'正在排队等待处理','phase':'preparing','percent':0,'result':None,'error':'','cancel':threading.Event(),
               '_history_data':{key:data[key] for key in history.RESUME_FIELDS if key in data}}
        data['_checkpoint_session']=resume_row.get('checkpoint_session') if resume_row else job['id']
        if resume_row:data['_resume_row']=resume_row
        job['_history_data']['_checkpoint_session']=data['_checkpoint_session']
        JOBS[job['id']] = job
        for key in list(JOBS):
            if len(JOBS) <= task_queue.MAX_RETAINED: break
            if JOBS[key]['status'] not in ('queued','running'):
                JOBS.pop(key); REPORTS.pop(key, None)
    try: history.begin(job['id'],data,'queued')
    except Exception: logging.getLogger(__name__).exception('Could not create queued task history')
    def scheduled():
        with LOCK:
            cancelled = job['cancel'].is_set()
            job['status'] = 'running'
        if cancelled:
            try: history.finish({**job,'status':'cancelled'},data)
            except Exception: logging.getLogger(__name__).exception('Could not save cancelled queued task')
            with LOCK:
                job.update(status='cancelled', phase='cancelled', message='已取消排队任务')
            return
        run(job, data)
    with LOCK:
        job['_future'] = task_queue.POOL.submit(scheduled)
    return snapshot(job)


def cancel(job_id):
    """Remove queued work immediately; active work exits through its usual cleanup."""
    with LOCK:
        job = JOBS.get(job_id)
        if job is None: raise ValueError('任务不存在')
        if job['status'] not in ('queued','running'): return snapshot(job)
        job['cancel'].set()
        pending = job.get('_future')
        removed = job['status'] == 'queued' and pending is not None and pending.cancel()
        if removed and not job.get('_cancel_finishing'):
            job['_cancel_finishing'] = True
        else:
            job['message'] = '正在结束任务…'
            return snapshot(job)
    try:
        if job['kind'] != 'text': history.finish({**job,'status':'cancelled'},job['_history_data'])
    except Exception: logging.getLogger(__name__).exception('Could not save cancelled queued task')
    with LOCK:
        job.update(status='cancelled', phase='cancelled', message='已取消排队任务')
        return snapshot(job)


def error_message(error):
    return str(error).strip() or f'任务遇到未提供说明的错误（{type(error).__name__}）。可导出错误日志排查。'


def predominantly_chinese(path):
    import re
    texts=[s.text for s in extract(path) if s.editable and s.text.strip()]
    chinese=sum(len(CHINESE.findall(prose(text))) for text in texts)
    latin=sum(len(re.findall('[A-Za-z]',text)) for text in texts)
    paragraphs=sum(contains_chinese(text) for text in texts)
    return chinese >= 8 and chinese > latin*.5 and paragraphs > len(texts)*.5


def run(job,data):
    from .task_resume import activate
    data=dict(data)
    if data['kind'] == 'check':
        data.pop('include_images', None)
    data['_automatic_combined']=data.get('kind')=='translate_review'
    job['automatic_combined']=data['_automatic_combined']
    if data['_automatic_combined'] and data.get('translation_engine')!='offline' and data.get('_client') is None:
        data['_client']=LLMClient()
    previous=data.get('_resume_row')
    if data.get('resume_from') and previous is None:previous=history.record(data['resume_from'])
    session=previous.get('checkpoint_session') if previous else data.get('_checkpoint_session',job['id'])
    data['_checkpoint_session']=session
    if previous:data['_resume_row']=previous
    job['resuming']=bool(previous)
    def resumed(stage):
        with LOCK:
            counts=job.setdefault('resume_counts',{})
            counts[stage]=counts.get(stage,0)+1
    from .speaker_notes import processing
    from .document_translation_policy import combined_processing
    from .document_fonts import using_fonts
    from .pdf_direct import pdf_output
    with activate(session,resumed),processing(data.get('include_ppt_notes',False)),combined_processing(data['_automatic_combined']),using_fonts(data.get('document_fonts')),pdf_output(data):
        _run(job,data)
        with LOCK:
            if job['id'] in REPORTS:REPORTS[job['id']]['include_ppt_notes']=data.get('include_ppt_notes',False)


def _run(job,data):
    from .image_translation import is_image
    reviews = []
    outcome = 'failed'
    job.setdefault('kind', data['kind'])
    if data.get('_client') is not None: data['_client'].cancel = job['cancel']
    if data['kind']=='check' and data.get('use_llm',True) and data.get('direction','zh-en')=='zh-en':
        try:
            check_cancel(job['cancel'])
            if all(predominantly_chinese(path) for path in data['paths']):
                data={**data,'kind':'translate_review'}
                with LOCK:
                    job.update(kind='translate_review',routing_notice='检测到中文原稿，先完成翻译，再进入英文校对。')
                    job.setdefault('_history_data',{})['kind']='translate_review'
        except Cancelled: pass
        except Exception: pass  # Normal read errors are recorded per file below.
    from .work_progress import WorkProgress,format_callback
    paths = list(dict.fromkeys(os.path.abspath(p) for p in data['paths']))
    pdf_modes = {os.path.abspath(p): mode for p, mode in data.get('pdf_modes', {}).items()}
    offline = data.get('translation_engine') == 'offline' and data['kind'] != 'check'
    work=WorkProgress(data['kind'],paths,offline=offline)
    def progress(done,total,message,phase='check',detail=''):
        import time
        with LOCK:
            if job.get('resuming'):
                counts=job.get('resume_counts',{})
                reused=sum(counts.get(stage,0) for stage in (('translation','translation-zh','translation-multi','offline-translation') if phase=='translate' else ('review','review-zh','review-multi') if phase=='check' else ()))
                detail=('正在恢复原任务；'+(f'已复用 {reused} 处断点；' if reused else (job.get('resume_notice','')+'；' if job.get('resume_notice') else ''))+(detail or message))
            job.update(done=done,total=total,message=message,phase=phase,detail=detail or message,activity_at=time.time())
            job.update(work.update(job.get('file_index',1)-1,phase,done,total,detail or message))
    progress.stage=lambda phase,n,t,message:progress(n,t,job.get('message','正在校对'),phase,detail=message)
    try: history.begin(job['id'], data)
    except Exception: logging.getLogger(__name__).exception('Could not create local task history')
    try:
        glossary = store.load_glossary(data.get('glossary_imports'))
        references = ReferenceIndex(data.get('references',[]),glossary,data.get('pairs'))
        from . import task_resume
        current_context=task_resume.context(data,glossary,references,data.get('_client'))
        previous=data.get('_resume_row')
        if previous:
            if previous.get('resume_context'):task_resume.guard(previous['resume_context'],current_context)
            elif previous.get('model_identity'):
                task_resume.guard({'model':previous['model_identity']},{'model':current_context['model']})
            elif data.get('_checkpoint_session') is None:
                job['resume_notice']=task_resume.guard_legacy(data,glossary,references,data.get('_client'))
        try:history.save_resume_context(job['id'],current_context)
        except Exception:logging.getLogger(__name__).exception('Could not save task resume context')
        if data['kind'] in ('translate','translate_review'):
            outputs, errors = [], []
            job['result'] = {'outputs':outputs,'errors':errors,'completed_paths':[]}
            for index,path in enumerate(paths):
                check_cancel(job['cancel'])
                job.update(file_index=index+1,file_total=len(paths))
                combined = data['kind'] == 'translate_review'
                progress(0,0,f'翻译 {index+1}/{len(paths)}：{Path(path).name}','preparing')
                try:
                    final_only = combined and data.get('combined_output') == 'final'
                    private_delivery = not combined or data.get('_automatic_combined')
                    folder = store.data_dir() / 'translation-drafts' / job['id'] if final_only or private_delivery else data.get('output_dir')
                    file_progress = document_resume.open_progress(path,data,current_context)
                    saved = document_resume.saved_stage(file_progress,'delivered') if previous else None
                    draft = document_resume.saved_stage(file_progress,'translated') if previous and not saved else None
                    retry_initial = False
                    if not saved and draft and not draft['output'].get('untranslated'):
                        saved = document_resume.saved_stage(file_progress,'final')
                        retry_initial = saved is not None
                    if saved and (not combined or data.get('_automatic_combined')):
                        output=saved['output']
                        output['resumed_segments']=output.get('translated',0)+output.get('partially_translated',0)
                        outputs.append(output)
                        if combined:
                            stats=saved['stats']
                            stats['resumed_segments']=stats.get('judged',0)
                            reviews.append({'output':output,'stats':stats})
                        if retry_initial:
                            progress(0,0,f'补交初稿 {index+1}/{len(paths)}：{Path(path).name}','export')
                            publish_initial_translation(output,draft['output'],job['cancel'],file_progress)
                            if not output['initial_pending']:
                                document_resume.remember_stage(file_progress,'delivered',output,stats)
                        if not output_needs_processing(output):
                            job['result']['completed_paths'].append(path)
                            progress(1,1,f'复用已完成文件 {index+1}/{len(paths)}：{Path(path).name}','export')
                        continue
                    def activity(phase,message,done=0,total=0):
                        if phase=='translate' and job.get('phase')=='translate':done,total=job.get('done',0),job.get('total',0)
                        progress(done,total,f'处理 {index+1}/{len(paths)}：{Path(path).name}',phase,detail=message)
                    def translated_progress(n,t):
                        progress(n,t,f'翻译 {index+1}/{len(paths)}：{Path(path).name}',
                            'translate',detail=job.get('detail','正在翻译'))
                    result = (document_resume.restore_translation(draft,folder)
                              if document_resume.reusable_translation(draft,data.get('_automatic_combined'),offline) else None)
                    reused_draft = result is not None
                    if reused_draft:
                        progress(0,0,f'继续处理 {index+1}/{len(paths)}：{Path(path).name}',
                                 'preparing',detail='已载入原译稿，继续处理剩余部分')
                    elif is_image(path):
                        from .image_translation import translate_file as translate_picture
                        activity('translate','正在识别图片文字并翻译')
                        result = translate_picture(path, folder, data['direction'], data.get('_client'), job['cancel'])
                    elif offline:
                        from .offline_translation import translate_document
                        result=translate_document(path,folder,data['direction'],job['cancel'],
                            progress=translated_progress,activity=activity)
                    else:
                        mode = pdf_modes.get(path, data.get('translation_mode','faithful'))
                        result = translate_file(path,glossary,references,folder,client=data.get('_client'),cancel=job['cancel'],workers=data.get('workers',3),translation_mode=mode,
                            activity=activity,defer_visual=combined,**({'direction':data['direction']} if data.get('direction','zh-en')!='zh-en' else {}),
                            progress=translated_progress)
                    if not reused_draft and not combined and data.get('include_images') and not result.get('image_translation'):
                        _process_images(result['path'], data, job['cancel'], activity, result)
                    if not reused_draft and (not combined or data.get('_automatic_combined')):
                        document_resume.remember_stage(file_progress,'translated',result)
                    result.setdefault('direction', data.get('direction', 'zh-en'))
                    if Path(result['path']).suffix.lower() == '.pdf':
                        from .pdf_direct import track_output
                        track_output(result['path'])
                    result.update(staged=final_only, output_mode=data.get('combined_output', 'both'),
                                  target_dir=str(Path(data.get('output_dir') or Path(path).parent).absolute()))
                    if private_delivery:
                        result['staged'] = True
                    outputs.append(result)
                    repaired_locations = ()
                    repair_before_review = (reused_draft and combined and data.get('_automatic_combined')
                                            and not offline and not result.get('translation_complete'))
                    if combined:
                        def review_progress(n,t,*message):
                            progress(n,t,f'校对 {index+1}/{len(paths)}：{Path(path).name}','check',detail=str(message[0]) if message else '正在检查术语与格式')
                        review_progress.stage=lambda phase,n,t,message:progress(n,t,f'校对 {index+1}/{len(paths)}：{Path(path).name}',phase,detail=message)
                        if repair_before_review:
                            result,repaired_locations=repair_resumed_draft(job,data,result,file_progress,review_progress)
                            outputs[-1]=result
                        # A failed recovery probe prevents further calls on this client.
                        # Keep the translation checkpoint and defer review to the next session.
                        exhausted = getattr(data.get('_client'), 'transport_exhausted', None)
                        if (data.get('_automatic_combined') and not offline and result.get('untranslated')
                                and callable(exhausted) and exhausted() is True):
                            check_cancel(job['cancel'])
                            job['result']['connection_interrupted'] = True
                            result.update(review_status='unavailable', status='needs_review',
                                          draft=True, draft_pending=True)
                            if result.get('translated') or result.get('partially_translated'):
                                publish_usable_translation(result, job['cancel'])
                            reviews.append({'output': result, 'stats': {
                                'model_status': 'unavailable', 'warnings': [],
                                'segments': result.get('total', 0), 'unreviewed': result.get('total', 0)
                            }})
                            continue
                        progress(0,0,f'校对 {index+1}/{len(paths)}：{Path(result["path"]).name}', 'check')
                        if offline:
                            from .offline_review import review as review_offline
                            review = review_offline(result, glossary, job['cancel'], review_progress)
                        else:
                            review = auto_review(result, glossary, references, job['cancel'],
                                review_progress,
                                repaired_locations=repaired_locations,
                                on_finding=None if data.get('_automatic_combined') else lambda items: job.setdefault('partial_findings', []).extend(items),
                                format_progress=format_callback(activity),
                                client=data.get('_client'), workers=data.get('workers',3),on_export=None if data.get('_automatic_combined') else lambda:progress(0,0,f'保存校对结果 {index+1}/{len(paths)}：{Path(path).name}','export'))
                        reviews.append(review)
                        if data.get('_automatic_combined') and not job['cancel'].is_set():
                            remaining=result.get('untranslated',0)
                            if not offline and not repair_before_review:
                                repair_pending_in_review(review,data.get('_client'),job['cancel'],review_progress)
                            automatic_export(job,review,data,progress,file_progress=file_progress)
                            if (final_only and result.get('draft_pending') and 0<result.get('untranslated',0)<remaining
                                    and document_resume.reusable_translation({'output':result},True,offline)):
                                result['carried_corrections']=result['corrected']
                                document_resume.remember_stage(file_progress,'translated',result)
                            if offline and result.get('staged'):
                                publish_usable_translation(result, job['cancel'])
                        review_complete = result['review_status'] == 'complete'
                        if data.get('_automatic_combined'):
                            processing = review['stats'].get('review_processing_status', result['review_status'])
                            review_complete = processing == 'complete' and result.get('auto_exported') and not output_needs_processing(result)
                        if review_complete and not job['cancel'].is_set():
                            job['result']['completed_paths'].append(path)
                            if data.get('_automatic_combined'):
                                document_resume.remember_stage(file_progress,'delivered',result,review['stats'])
                    else:
                        publish_usable_translation(result, job['cancel'])
                        if not output_needs_processing(result):
                            job['result']['completed_paths'].append(path)
                            document_resume.remember_stage(file_progress,'delivered',result)
                    check_cancel(job['cancel'])
                    progress(1,1,f'已完成 {index+1}/{len(paths)} 个文件','export')
                except Cancelled:
                    raise
                except IncompleteTranslation as error:
                    logging.getLogger(__name__).warning('Document delivery deferred: %s',error)
                    if outputs and outputs[-1].get('source') == path:
                        blocked=outputs.pop()
                        from .document_translation_core import interruption_summary
                        if interruption_summary([blocked]):
                            job['result']['connection_interrupted']=True
                    job['result']['delivery_deferred'] = True
                    errors.append({'path':path,'error':'暂未生成可交付文件。处理进度已保存，可继续任务。'})
                except Exception as error:
                    logging.getLogger(__name__).exception('Translation failed: %s', Path(path).name)
                    if data['kind'] == 'translate_review' and outputs and outputs[-1].get('source') == path:
                        outputs[-1].update(auto_reviewed=True, review_status='incomplete', status='needs_review')
                        outputs[-1]['needs_review'] = max(1, outputs[-1].get('needs_review', 0))
                        outputs[-1]['warnings'].append({'reason': '自动校对未完成，已保留译文：' + error_message(error), 'text': ''})
                        if offline and outputs[-1].get('staged'):
                            try:
                                publish_usable_translation(outputs[-1], job['cancel'])
                            except Cancelled:
                                raise
                            except Exception:
                                logging.getLogger(__name__).warning('Could not publish the available offline translation', exc_info=True)
                    errors.append({'path':path,'error':error_message(error)})
            job['message'] = ('翻译并校对完成' if data['kind']=='translate_review' else '翻译完成') if not errors else '部分文件未完成'
        else:
            all_segments, files, errors, hashes = [], [], [], {}
            for path in paths:
                check_cancel(job['cancel'])
                try:
                    validate_document_input(path)
                    before = store.fingerprint(path)
                    segments = extract(path)
                    if store.fingerprint(path) != before:
                        raise ValueError('读取期间文件发生变化，请重试')
                    all_segments.extend(segments)
                    hashes[path] = before
                    files.append({'path':path,'name':Path(path).name,'segments':len(segments)})
                except Exception as error:
                    logging.getLogger(__name__).exception('Document read failed: %s', Path(path).name)
                    errors.append({'path':path,'error':error_message(error)})
            if not all_segments:
                raise ValueError('没有可检验的内容。'+'；'.join(e['error'] for e in errors))
            # 发现项随复核进度即时挂到 job 上，前端可在进度条下方陆续展示。
            # 这些同时是任务因故中断时仍可用的部分结果。
            partial = []
            def on_finding(items):
                with LOCK:
                    partial.extend(items)
                    job['partial_findings'] = partial
            checker = check_segments
            checker_options={}
            if data.get('direction')=='en-zh':
                from .reverse_translation import check_segments as checker
            elif document_languages.extended(data.get('direction','zh-en')):
                from .multilingual_documents import check_segments as checker
                src,dst=document_languages.pair(data['direction'])
                checker_options={'source_language':src,'target_language':dst}
            findings, stats = checker(all_segments,glossary,bool(data.get('use_llm',True)),
                client=data.get('_client'),references=references,progress=progress,cancel=job['cancel'],on_finding=on_finding,workers=data.get('workers',3),expect_english=True,**checker_options)
            result = {'report_id':job['id'],'files':files,'errors':errors,'stats':stats,
                      'findings':[f.to_dict() for f in findings],
                      'segments':[s.to_dict() for s in all_segments], 'completed_paths':stats['completed_files']}
            with LOCK:
                REPORTS[job['id']] = {'segments':all_segments,'hashes':hashes,'findings':findings,
                    'use_llm':bool(data.get('use_llm',True)),'_quality_client':data.get('_client'),'direction':data.get('direction','zh-en')}
                job['result'] = result
                job.pop('partial_findings',None)
            job['message'] = '校对完成' if stats['model_status'] in ('complete','not_requested') else '规则检查已完成，模型复核未完成'
        translating = data['kind'] in ('translate', 'translate_review')
        if job['cancel'].is_set():
            outcome = 'cancelled'
        elif translating and not outputs and errors:
            outcome = 'partial' if job['result'].get('delivery_deferred') else 'failed'
        elif data.get('_automatic_combined'):
            outcome = 'complete' if len(job['result']['completed_paths']) == len(paths) and not errors else 'partial'
        elif errors or (translating and any(output_needs_processing(o) for o in outputs)):
            outcome = 'partial'
        else:
            outcome = 'complete'
    except Cancelled as error:
        outcome = 'cancelled'
        job.update(message=str(error))
    except Exception as error:
        logging.getLogger(__name__).exception('Task failed: %s', job['id'])
        with LOCK:
            partial = job.get('partial_findings') or []
        job.update(error=error_message(error),message='任务未完成')
        if partial and data['kind'] == 'check':
            # 任务中断前已陆续发现问题，保留下来供前端展示。
            job['result'] = {'report_id':job['id'],'files':[],'errors':[],
                             'stats':{'findings':len(partial)},'findings':partial,'segments':[]}
            job['message'] = f'任务未完成，已保留中断前发现的 {len(partial)} 项'
    finally:
        if data['kind'] == 'translate_review' and job.get('result'):
            if data.get('_automatic_combined'):
                stats=combined_stats(job,reviews,outcome)
                job['result'].update(automatic_combined=True,stats=stats)
                if offline:job['result']['translation_engine']='offline'
                job['result']['automatic_summary']={'applied':sum(o.get('corrected',0) for o in job['result'].get('outputs',[])),
                    'unapplied':sum(len(o.get('unapplied_changes',[])) for o in job['result'].get('outputs',[])),
                    'warnings':sum(len(o.get('warnings',[]))+len(o.get('layout_warnings',[])) for o in job['result'].get('outputs',[]))}
                job['result'].pop('report',None);job.pop('partial_findings',None)
                if outcome=='complete':
                    job['message']='离线翻译并校对完成，最终文件已保存' if offline else '高精度翻译完成，最终文件已保存'
                elif outcome=='partial' and any(o.get('auto_exported') or o.get('draft_pending') for o in job['result']['outputs']):
                    job['message']='可用译文已保存，仍有内容待处理'
            else:publish_combined_report(job, reviews, outcome)
        from .document_translation_core import interruption_summary
        private_delivery = data['kind']=='translate' or data.get('_automatic_combined')
        interruption=interruption_summary((job.get('result') or {}).get('outputs',[])) if not private_delivery else None
        if interruption:
            job['result']['transport_interruption']=interruption
            if job['result'].get('report') is not None:job['result']['report']['transport_interruption']=interruption
            job['message']=interruption['message']
        if job.get('result') and private_delivery:
            job['result']['outputs']=[output for output in job['result']['outputs'] if not output.get('staged')]
            if job['result'].get('connection_interrupted'):
                job['message']='模型请求未完成，已保存处理进度，可继续任务。'
        job['can_resume'] = can_resume_processing(job, outcome)
        try: history.finish({**job,'status':outcome}, data)
        except Exception:
            logging.getLogger(__name__).exception('Could not save local task history')
        # A final status is observable only after the report and outputs exist.
        with LOCK:
            if job['id'] in REPORTS:REPORTS[job['id']]['_checkpoint_session']=data['_checkpoint_session']
            job.update(status=outcome,phase=outcome)
            if outcome=='complete': job['percent'] = 100


def auto_review(result, glossary, references, cancel, progress, on_finding=None, on_export=None, client=None, workers=3, format_progress=None, *, repaired_locations=()):
    """Produce suggestions; applying any review change requires a user action."""
    if document_languages.extended(result.get('direction','zh-en')):
        from .multilingual_documents import auto_review as multilingual_review
        return multilingual_review(result,glossary,references,cancel,progress,on_finding,on_export,client,workers,format_progress)
    if result.get('direction')=='en-zh':
        from .reverse_translation import auto_review as reverse_review
        return reverse_review(result,glossary,references,cancel,progress,on_finding,on_export,client,workers,format_progress)
    check_cancel(cancel)
    def guard_source():
        if result.get('source_fingerprint') and store.fingerprint(result['source'])!=result['source_fingerprint']:
            raise ValueError('原稿在翻译完成后发生变化，已保留译文，请重新核对文件后继续。')
    guard_source()
    translated_path = result['path']
    before = store.fingerprint(translated_path)
    segments = extract(translated_path)
    if store.fingerprint(translated_path) != before:
        raise ValueError('读取期间译文文件发生变化，请重试')
    refs = ReferenceIndex(list(dict.fromkeys([result['source'], *references.by_path])) if references else [result['source']], glossary, {translated_path: result['source']})
    # Local translation failures do not block reviewing the usable English or
    # saving a valid file. Do not turn English proofreading into bulk Chinese
    # translation: known unfinished paragraphs become explicit manual items.
    pending={}
    for item in result.get('review_items',[]):
        expected=item.get('translation') or item.get('source_text')
        matches=[s for s in segments if s.locator==item.get('locator') and (not expected or s.text==expected)]
        # Numeric-only chart labels can disappear from text extraction after
        # translation. Match an unfinished label by its unchanged text instead
        # of attaching its old ordinal to a different label.
        if not matches and expected:matches=[s for s in segments if s.text==expected]
        for segment in matches:pending[segment.locator]=item
    if result.get('translation_complete') is False:
        for segment in segments:
            if segment.editable and contains_chinese(segment.text):
                pending.setdefault(segment.locator,{'reason':'自动翻译未完成，已保留原文。'})
    unchecked={s.locator for s in segments if s.locator in pending and s.editable}
    aligned_sources = None
    if Path(result['source']).suffix.lower()=='.pdf' and result.get('comparison_id'):
        from . import comparison
        aligned_sources = comparison.aligned_sources(result['comparison_id'],segments,translated_path,before) or None
    findings, stats = check_segments([s for s in segments if s.locator not in unchecked], glossary, True,
        client=client, references=refs, cancel=cancel, progress=progress, on_finding=on_finding,
        workers=workers,expect_english=True,checkpoint_origin=result['source'],aligned_sources=aligned_sources,
        repaired_locations=repaired_locations if aligned_sources is None else None)
    stats['review_processing_status'] = stats['model_status']
    manual=[]
    for segment in segments:
        if segment.locator not in unchecked:continue
        issue=pending[segment.locator]
        manual.append(Finding(segment_id=segment.id,file=segment.file,file_path=segment.file_path,
            slide=segment.slide,para=segment.para,source=segment.source,found_text=segment.text,
            reason='翻译待核对：'+issue.get('reason','自动修复未完成，已保留原文。')+' 其余内容已继续处理；可保存文件，也可填写确认后的英文再替换。',
            kind='grammar',method='rule',editable=segment.editable,context=segment.text))
    # Image issues have no editable Word paragraph. Show them explicitly rather
    # than silently dropping them or asking English proofreading to translate them.
    for issue in (result.get('image_review') or {}).get('issues',[]):
        retained=('原 PDF 与可用译文已保留；该图未能写入当前译文。' if issue.get('missing_image') else
            '原 PDF 与可用译文已保留；该页内容未能完整写入当前译文。' if issue.get('unreadable_page') else '原图与可用译文已保留。')
        manual.append(Finding(segment_id='image:'+issue['locator'],file=Path(translated_path).name,file_path=translated_path,
            slide=issue.get('slide'),para=None,source='image',found_text=issue.get('source_text') or '[PDF image not verified]',
            reason='图片文字检查未完成：'+issue['reason']+' '+retained,
            kind='grammar',method='rule',editable=False,context=issue.get('source_text') or ''))
    for index,issue in enumerate((result.get('output_audit') or {}).get('issues',[])):
        if issue['kind']=='source' and any(i['reason']==issue['reason'] for i in (result.get('image_review') or {}).get('issues',[])):continue
        manual.append(Finding(segment_id=f'quality:{index}',file=Path(translated_path).name,file_path=translated_path,
            slide=issue.get('slide'),para=None,source='quality',found_text=issue.get('text') or '[Output check incomplete]',
            reason='输出复查：'+issue['reason']+' 当前文件可正常保存；再次保存时会自动重新核实。',
            kind='grammar',method='rule',editable=False,context=issue.get('text') or ''))
    stats['manual_review'] = len(manual)
    if manual:
        findings.extend(manual)
        stats['segments']+=len(manual);stats['unreviewed']+=len(manual)
        stats['residual_chinese']=stats.get('residual_chinese',0)+sum(contains_chinese(f.found_text) for f in manual)
        pending_files={f.file_path for f in manual}
        stats['completed_files']=[path for path in stats.get('completed_files',[]) if path not in pending_files]
        stats['findings']=len(findings);stats['model_status']='partial' if stats['model_status']=='complete' else stats['model_status']
        stats['translation_pending_notice']=f'{len(manual)} 处翻译或输出检查仍待核对，已在报告逐条标出；文件可正常保存，已完成部分可继续使用。'
        stats['warnings'].insert(0,stats['translation_pending_notice'])
        if on_finding:on_finding([f.to_dict() for f in manual])
    guard_source()
    if store.fingerprint(translated_path)!=before:raise ValueError('译文在校对期间被外部修改，已停止写入以保留修改。')
    from .document_translation_policy import automatic
    if result.get('format_review_deferred') and not cancel.is_set() and not automatic():
        if format_progress:format_progress('英文审校已结束，正在准备原稿与译稿的逐页格式对照',0,0)
        original,original_paragraphs,_=open_office(result['source'])
        document,_,_=open_office(translated_path)
        changed=[s.locator for s in segments if s.editable]
        audit={}
        warnings,adjustments=review_pptx(translated_path,translated_path,document,changed,
            capture_layout(original,[loc for loc,*_ in original_paragraphs]),client,cancel,
            reference=result['source'],workers=workers,progress=format_progress,audit=audit)
        result.setdefault('layout_warnings',[]).extend(warnings)
        result.setdefault('layout_adjustments',[]).extend(adjustments)
        result.update(layout_checked=not warnings,format_review=audit,format_review_deferred=False)
        stats['format_pages']=audit.get('pages',0)
        stats['format_image_pages']=audit.get('image_pages',0)
    result.update(auto_reviewed=True, review_status=stats['model_status'], corrected=0, translation_path=translated_path)
    result['review_exported'] = False
    if on_export and not cancel.is_set(): on_export()
    for issue in result.get('reference_warnings',[]):
        if issue['reason'] not in stats['warnings']:stats['warnings'].append(issue['reason'])
    result['warnings'] += [{'reason': warning, 'text': ''} for warning in stats['warnings']]
    result['needs_review'] = len(result['review_items']) + len(result.get('layout_warnings',[])) + (1 if stats['model_status'] != 'complete' else 0)
    result['status'] = 'needs_review' if result['needs_review'] else 'complete'
    # Continue manual edits against the final English output, never the Chinese source.
    final = result['path']
    for segment in segments: segment.file_path = final; segment.file = Path(final).name
    for finding in findings: finding.file_path = final; finding.file = Path(final).name
    return {'_quality_client':client,'local': {'segments':segments,'hashes':{final:store.fingerprint(final)},'findings':findings},
            'stats':stats,'output':result}


def combined_stats(job, reviews, outcome):
    result = job['result']
    stats = {key:sum(r['stats'].get(key,0) for r in reviews) for key in
             ('segments','rule_hits','consistency_hits','llm_hits','judged','errors','unreviewed','manual_review','truncated','unsupported','residual_chinese','resumed_segments','format_pages','format_image_pages')}
    errors = result.get('errors',[]) + [{'path':r['output']['source'],'error':r['output']['review_error']}
        for r in reviews if r['output'].get('review_error')]
    if job.get('error'): errors.append({'error':job['error']})
    states = [r['stats']['model_status'] for r in reviews]
    stats['model_status'] = 'cancelled' if outcome=='cancelled' else (
        'not_started' if not reviews else 'not_requested' if all(s=='not_requested' for s in states)
        else 'unavailable' if all(s=='unavailable' for s in states) else 'partial' if errors or any(s!='complete' for s in states) else 'complete')
    processing_states = [r['stats'].get('review_processing_status', r['stats']['model_status']) for r in reviews]
    stats['review_processing_status'] = 'cancelled' if outcome=='cancelled' else (
        'not_started' if not reviews else 'unavailable' if all(s=='unavailable' for s in processing_states)
        else 'partial' if errors or any(s!='complete' for s in processing_states) else 'complete')
    stats['warnings'] = [warning for r in reviews for warning in r['stats']['warnings']]
    stats['findings'] = sum(len(r['local']['findings']) if 'local' in r else r['stats'].get('findings',0) for r in reviews)
    if result.get('outputs') and all(o.get('direction')=='en-zh' for o in result['outputs']):stats['target_language']='zh'
    elif result.get('outputs') and all(o.get('target_language') for o in result['outputs']):
        stats['target_language']=result['outputs'][0]['target_language']
    return stats


def combined_report_data(outputs, reviews):
    local = {'segments':[],'hashes':{},'findings':[], 'output_options':{}}
    for review in reviews:
        block, output = review['local'], review['output']
        local['segments'].extend(block['segments']); local['findings'].extend(block['findings']); local['hashes'].update(block['hashes'])
    for output in outputs:
        if output['path'] not in local['hashes']:
            local['hashes'][output['path']]=store.fingerprint(output['path'])
        local['output_options'][output['path']] = {'mode':output.get('output_mode','both'),
            'translation_complete':output.get('translation_complete',True),
            'comparison_id':output.get('comparison_id'),
            'reference_warnings':output.get('reference_warnings',[]),
            'source':output['source'], 'target_dir':output['target_dir'], 'staged':output.get('staged',False),
            'translation_mode':output.get('translation_mode','faithful')}
        if output.get('translation_engine') == 'offline':
            local['output_options'][output['path']]['translation_engine'] = 'offline'
        if output.get('direction','zh-en')!='zh-en' or output.get('translation_engine')=='offline':
            local['output_options'][output['path']].update(direction=output['direction'],translation_pending=[
                item for item in output.get('review_items',[]) if item.get('locator') and not item.get('image')])
        for key in ('source_language','target_language'):
            if key in output:local['output_options'][output['path']][key]=output[key]
        if output.get('image_review') is not None:local['output_options'][output['path']]['image_review']=output['image_review']
        if output.get('style_warnings'):local['output_options'][output['path']]['style_warnings']=output['style_warnings']
        if Path(output['path']).suffix.lower() == '.pdf':
            local['output_options'][output['path']]['layout_warnings'] = output.get('layout_warnings', [])
        if output.get('pdf_manifest') is not None:
            local['output_options'][output['path']].update(pdf_manifest=output['pdf_manifest'],output_audit=output.get('output_audit'))
            local['_quality_client']=next((r.get('_quality_client') for r in reviews if r['output']['path']==output['path']),None)
    return local


def publish_combined_report(job, reviews, outcome):
    result = job['result']
    stats = combined_stats(job,reviews,outcome)
    errors = result.get('errors',[]) + [{'path':r['output']['source'],'error':r['output']['review_error']}
        for r in reviews if r['output'].get('review_error')]
    if job.get('error'):errors.append({'error':job['error']})
    local = combined_report_data(result.get('outputs',[]),reviews)
    checked = {r['output']['path']:len(r['local']['segments']) for r in reviews}
    files = [{'path':o['path'],'name':Path(o['path']).name,'source':o['source'],'segments':checked.get(o['path'],0),'review_available':o['path'] in checked}
             for o in result.get('outputs',[])]
    public = {'kind':'translate_review','report_id':job['id'],'files':files,'errors':errors,'stats':stats,
        'output_mode':next((o.get('output_mode') for o in result.get('outputs',[])), 'both'),
        'findings':[f.to_dict() for f in local['findings']], 'segments':[s.to_dict() for s in local['segments']]}
    with LOCK:
        REPORTS[job['id']] = local
        result.update(report=public,stats=stats)
    job.pop('partial_findings',None)
    if errors or stats['model_status']!='complete':
        job['message'] = '文件已保留，翻译并校对已结束 · 部分内容待核对'


def repair_pending_in_review(review,client,cancel,progress=None):
    """Recover only located passages that failed in the translation stage."""
    if client is None:return
    from . import document_languages, text_languages
    from .multilingual_quality import LanguageReview
    from .multilingual_documents import content_validate, recover_paragraph
    from .parameter_notation import is_field
    from .translation import translation_chunks
    output=review['output'];direction=output.get('direction','zh-en')
    src,dst=document_languages.pair(direction)
    pending=output.get('review_items',[])
    segments={s.id:s for s in review['local']['segments']}
    candidates=[]
    from .document_translation_core import transport_recovered
    for finding in review['local']['findings']:
        if (finding.source!='translation' and not finding.reason.startswith('翻译待核对：')) or not finding.editable or finding.suggested:continue
        segment=segments.get(finding.segment_id)
        if not segment:continue
        matches=[item for item in pending if not item.get('image') and item.get('locator')==segment.locator
                 and item.get('translation')==finding.found_text
                 and (not item.get('service_unavailable') or transport_recovered(client,item.get('transport_epoch')))
                 and not item.get('unresolved_fragments')]
        if len(matches)==1 and matches[0].get('source_text'):
            candidates.append((finding,matches[0]))
    original_context=None
    original_segments={}
    originals=[]
    if candidates and output.get('source'):
        from .document_context import DocumentContext
        try:
            originals=[segment for segment in extract(output['source']) if segment.editable]
            original_context=DocumentContext(originals)
            original_segments={segment.locator:segment for segment in originals}
        except Exception:
            logging.getLogger(__name__).warning('Original context unavailable for review-stage repair')
    japanese_register=output.get('japanese_register')
    if candidates and dst=='ja-JP' and not japanese_register:
        from .japanese_style import document_register
        japanese_register=document_register(output.get('source'),originals)
    for index,(finding,item) in enumerate(candidates):
        check_cancel(cancel)
        if progress:progress(index,len(candidates),'正在对未完成位置自动补译并复核')
        source_text=item['source_text']
        context='校对阶段补译此前未完成的原文。只翻译本段，保留全部事实和格式边界。'
        try:
            quality=LanguageReview(src,dst)
            original=original_segments.get(item['locator'])
            if original_context and original:
                context+='\n'+ '\n'.join(s.text for s in original_context.neighbors(original))[:5000]
            previous=item.get('reason','')[:600]
            translated=''.join(piece if is_field(piece) or not any(c.isalpha() for c in text_languages.prose(piece))
                else recover_paragraph(client,piece,src,dst,cancel,context=context,quality=quality,previous=previous,
                    japanese_register=japanese_register)
                for piece in translation_chunks(source_text,1500))
            content_validate(source_text,translated,src,dst,
                allow_identical=quality.review_identical_formula(source_text,translated))
            finding.suggested=translated
            finding.source='translation'
            finding._translation_source=source_text
        except Cancelled:raise
        except Exception as error:
            logging.getLogger(__name__).warning('Targeted translation recovery did not complete: %s',type(error).__name__)


def reconcile_saved_translation(output, saved, report, path, stats=None):
    """Update translation state only from a successfully saved document."""
    unresolved={item.get('locator') for item in (saved.get('output_audit') or {}).get('issues',[])
                if item['kind']=='untranslated'}
    unresolved.update(item['locator'] for item in saved.get('remaining_chinese',[]))
    applied={f.segment_id for f in report['findings'] if f.source=='translation' and f.applied and f.file_path==path}
    repaired={s.locator:s.text for s in report['segments'] if s.id in applied and s.file_path==path and s.locator not in unresolved}
    pending=output.get('review_items',[])
    repaired_items={item['locator']:item for item in pending if item.get('locator') in repaired and not item.get('image')}
    partial=sum(bool(item.get('partial_translation')) for item in repaired_items.values())
    newly_translated=sum(bool(item.get('partial_translation')) or item['translation']==item.get('source_text')
                         for item in repaired_items.values())
    output['translated']=output.get('translated',0)+newly_translated
    output['partially_translated']=max(0,output.get('partially_translated',0)-partial)
    output['review_items']=[item for item in pending if item.get('locator') not in repaired_items or item.get('image')]
    if 'source_alignment' in output and repaired_items:
        alignment=[item for item in output['source_alignment'] if item['locator'] not in repaired_items]
        alignment.extend({'locator':locator,'translation':repaired[locator],'source':item['source_text']}
                         for locator,item in repaired_items.items() if item.get('source_text'))
        output['source_alignment']=alignment
    if saved.get('output_audit') is not None:
        prior_audit_notes={'输出复查：'+item['reason'] for item in (output.get('output_audit') or {}).get('issues',[])}
        output['warnings']=[item for item in output.get('warnings',[]) if item.get('reason') not in prior_audit_notes]
        output['output_audit']=saved['output_audit']
    if 'remaining_chinese' in output:
        output['remaining_chinese']=saved.get('remaining_chinese',[])
    output['untranslated']=saved['untranslated']
    output['translation_complete']=not saved.get('draft_pending') and not saved['untranslated'] and not any(
        item.get('image') or item.get('service_unavailable') for item in output['review_items'])
    if stats is not None:
        obsolete=stats.pop('translation_pending_notice',None)
        stats['warnings']=[message for message in stats.get('warnings',[]) if message!=obsolete]
        output['warnings']=[item for item in output.get('warnings',[])
                            if item.get('reason')!=obsolete and item.get('stage')!='save_audit']
        stats['unreviewed']=max(0,stats.get('unreviewed',0)-len(repaired_items))
        stats['manual_review']=max(0,stats.get('manual_review',0)-len(repaired_items))
        if output.get('direction','zh-en')=='zh-en' and 'remaining_chinese' in saved:
            stats['residual_chinese']=len(saved['remaining_chinese'])
        if (repaired_items and not output['review_items'] and not stats['unreviewed']
                and not stats.get('errors') and not stats.get('truncated') and stats.get('model_status')!='cancelled'):
            stats.update(model_status='complete',review_processing_status='complete')
            output['review_status']='complete'
    return len(repaired_items)


def save_repaired_draft(job, data, draft, report, edits, stats, file_progress):
    """Persist validated translation repairs before applying any proofreading edits."""
    from copy import deepcopy
    from . import comparison
    path=draft['path']
    repair_edits=[edit for edit in edits if report['findings'][edit['index']].source=='translation']
    if not repair_edits:
        return draft
    option={**report['output_options'][path], 'target_dir':str(Path(path).parent), 'comparison_id':None}
    private_report={**report, '_private_translation':True, 'segments':deepcopy(report['segments']),
        'hashes':dict(report['hashes']), 'findings':deepcopy(report['findings']), 'output_options':{path:option}}
    try:
        saved=apply_report({'report_id':job['id'],'path':path,'edits':repair_edits,'save_unchanged':True},
                           client=data.get('_client'),internal_report=private_report)
        updated={**draft}
        if not reconcile_saved_translation(updated,saved,private_report,path,dict(stats or {})):
            return draft
        updated.update(path=saved['output'], draft=saved['draft_pending'],draft_pending=saved['draft_pending'],
                       carried_corrections=draft.get('carried_corrections',0)+saved['applied_count'])
        if draft.get('comparison_id'):
            try:
                paired=comparison.read(draft['comparison_id'])
                updated['comparison_id']=comparison.restore(paired,draft['source'],updated['path'])
                if updated['comparison_id']:comparison.update(updated['comparison_id'],updated['path'])
            except (OSError,ValueError):
                updated['comparison_id']=None
        document_resume.remember_stage(file_progress,'translated',updated)
        return updated
    except Cancelled:
        raise
    except Exception:
        logging.getLogger(__name__).exception('Could not save verified translation repairs')
        return draft


def repair_resumed_draft(job, data, draft, file_progress, progress):
    """Finish located translations before building proofreading request context."""
    path=draft['path']
    before=store.fingerprint(path)
    segments=extract(path)
    from .document_translation_core import reconcile_preserved_fields
    preserved = reconcile_preserved_fields(draft, segments)
    if preserved:
        document_resume.remember_stage(file_progress,'translated',draft)
    pending={item.get('locator'):item for item in draft.get('review_items',[]) if not item.get('image')}
    if not pending:
        return draft,preserved
    findings=[]
    for segment in segments:
        item=pending.get(segment.locator)
        if item and segment.editable and segment.text==item.get('translation'):
            findings.append(Finding(segment_id=segment.id,file=segment.file,file_path=path,
                slide=segment.slide,para=segment.para,source='translation',found_text=segment.text,
                reason='翻译待核对：'+item['reason'],kind='grammar',method='rule',editable=True))
    review={'output':draft,'local':{'segments':segments,'findings':findings,'hashes':{path:before}}}
    repair_pending_in_review(review,data.get('_client'),job['cancel'],progress)
    edits=[{'index':index,'text':finding.suggested} for index,finding in enumerate(findings) if finding.suggested]
    if not edits:
        return draft,preserved
    report=combined_report_data([draft],[review])
    report.update(include_ppt_notes=data.get('include_ppt_notes',False),_checkpoint_session=data['_checkpoint_session'],
                  _cancel=job['cancel'])
    report['output_options'][path].update(verify_delivery=True,origin_fingerprint=draft.get('source_fingerprint'),
                                        can_save_draft=True)
    updated=save_repaired_draft(job,data,draft,report,edits,None,file_progress)
    remaining={item.get('locator') for item in updated.get('review_items',[])}
    return updated,preserved | (pending.keys()-remaining)


def _process_images(path, data, cancel, activity, result):
    from .image_translation import translate_embedded
    from .translation import Cancelled
    try:
        stats = translate_embedded(path, data.get('direction','zh-en'), data.get('_client'), cancel,
            lambda n,label: activity('image_text', f'正在处理图片 {n}：{label}'), data.get('_image_cache'),
            origin=data.get('_ui_origin'))
    except Cancelled:
        raise
    except (ValueError, OSError, RuntimeError) as error:
        stats = {'images':0, 'translated':0, 'warnings':[{'reason':str(error), 'text':''}]}
    result['image_translation'] = stats
    result.setdefault('warnings', []).extend(stats['warnings'])
    result['needs_review'] = result.get('needs_review', 0) + len(stats['warnings'])


def automatic_export(job,review,data,progress,*,file_progress=None):
    """Compose the existing review and guarded export, without a second writer."""
    output=review['output'];path=output['path']
    offline = output.get('translation_engine') == 'offline'
    report=combined_report_data([output],[review])
    report.update(include_images=data.get('include_images',False),include_ppt_notes=data.get('include_ppt_notes',False),_checkpoint_session=data['_checkpoint_session'],
                  use_llm=not offline,_quality_client=data.get('_client'),_cancel=job['cancel'])
    if report['include_images']:
        report['_image_cache'] = {}
    option=report.get('output_options',{}).get(path)
    if option is not None:
        option.update(verify_delivery=True,origin_fingerprint=output.get('source_fingerprint'),
                      can_save_draft=bool(output.get('translated') or output.get('partially_translated')))
    edits=[]
    report['skipped_edits']=[]
    from .name_consistency import canonical_text, brand_spellings
    target = document_languages.pair(output.get('direction','zh-en'))[1]
    brands = brand_spellings(row['source'] for row in output.get('source_alignment', []))
    for index,finding in enumerate(report['findings']):
        if not finding.editable or finding.applied or not finding.suggested or finding.source in ('quality','image'):
            continue
        try:
            replacement=checked_replacement(path,finding.suggested)
            replacement=canonical_text(replacement, target, brands)
            if replacement == finding.found_text and finding.source != 'translation':
                finding.review_status = 'superseded'
                finding.editable = False
                finding.not_editable_reason = '现有写法已符合目标语言和品牌拼写。'
                continue
        except ValueError as error:
            report['skipped_edits'].append({'segment_id':finding.segment_id,'index':index,'reason':str(error)})
            continue
        edits.append({'index':index,'text':replacement})
    try:
        check_cancel(job['cancel'])
        initial_draft=(save_repaired_draft(job,data,output,report,edits,review['stats'],file_progress)
                       if output.get('output_mode')=='both' else None)
        if initial_draft is output:
            initial_draft=dict(output)
        saved=apply_report({'report_id':job['id'],'path':path,'edits':edits,'save_unchanged':True},client=data.get('_client'),internal_report=report,
            progress=lambda phase,n=0,t=0,message='':progress(n,t,f'正在完成：{Path(output["source"]).name}',phase,detail=message))
        pending_draft=saved.get('draft_pending',False)
        reconcile_saved_translation(output,saved,report,path,review['stats'])
        output.update(path=saved['output'],comparison_id=saved.get('comparison_id') or output.get('comparison_id'),
            translation_path=None,initial_pending=False,
            corrected=output.get('carried_corrections',0)+saved['applied_count'],auto_exported=not pending_draft,review_exported=True,staged=False,
            draft=pending_draft,draft_pending=pending_draft,
            format_review_deferred=False,layout_warnings=saved.get('layout_warnings',[]),
            layout_adjustments=[*output.get('layout_adjustments',[]),*saved.get('layout_adjustments',[])],
            layout_checked=saved.get('layout_checked',False),unapplied_changes=saved.get('failed',[]))
        if saved.get('image_translation'):
            output['image_translation'] = saved['image_translation']
        if saved.get('format_review'):
            output['format_review']=saved['format_review']
            review['stats'].update(format_pages=saved['format_review'].get('pages',0),format_image_pages=saved['format_review'].get('image_pages',0))
        output.setdefault('warnings',[]).extend({'reason':s,'text':'','stage':'save_audit'} for s in saved.get('content_warnings',[]))
        remaining=[f for f in report['findings'] if f.suggested and not f.applied and f.review_status!='superseded'
                   and f.source not in ('translation','quality','image')]
        output.setdefault('review_items',[]).extend({'slide':f.slide,'para':f.para,'reason':f.reason,
            'source_text':f.found_text,'translation':f.context} for f in remaining)
        processing = review['stats'].get('review_processing_status', review['stats']['model_status'])
        term_count=sum(item.get('count',1) for item in output.get('terminology_pending',[]))
        output['needs_review']=len(output['review_items'])+term_count+saved.get('needs_review',0)+(1 if processing!='complete' else 0)
        output['consistency_hits']=0
        output['status']='needs_review' if pending_draft or output['needs_review'] or saved['failed'] else 'complete'
        if saved['failed']:
            output['warnings'].append({'reason':f'{len(saved["failed"])} 项修改未通过安全检查，已保留原文和可用文件。','text':''})
        if initial_draft is not None and not pending_draft:
            if report.get('include_images'):
                _process_images(initial_draft['path'], {**data, '_image_cache':report['_image_cache'], '_ui_origin':output['source']},
                                job['cancel'], lambda phase,msg: progress(0,0,msg,'final_image_text'), initial_draft)
            # Preserve the finished final if the initial save is interrupted.
            if processing=='complete' and not output_needs_processing(output):
                document_resume.remember_stage(file_progress,'final',output,review['stats'])
            publish_initial_translation(output,initial_draft,job['cancel'],file_progress)
    except (Cancelled, IncompleteTranslation):raise
    except Exception as error:
        logging.getLogger(__name__).exception('Automatic final export unfinished')
        output.update(auto_exported=False,status='needs_review',needs_review=max(1,output.get('needs_review',0)))
        output.setdefault('warnings',[]).append({'reason':'最终保存未完成，已保留可用译稿：'+error_message(error),'text':''})
        job['result'].setdefault('errors',[]).append({'path':output['source'],'error':'最终保存未完成：'+error_message(error)})


def apply_report(data, progress=None, client=None, *, internal_report=None):
    with LOCK:
        if task_queue.MAINTENANCE: raise ValueError('正在校验安装文件，请稍后保存。')
        report = internal_report if internal_report is not None else REPORTS.get(data.get('report_id'))
        if report:
            export_lock = report.setdefault('export_lock', threading.Lock())
    if not report:
        raise ValueError('报告已过期，请重新校对。')
    with LOCK:
        if task_queue.MAINTENANCE: raise ValueError('正在校验安装文件，请稍后保存。')
        task_queue.ACTIVE_EXPORTS += 1
    try:
        from .task_resume import activate
        from .speaker_notes import processing
        from contextlib import nullcontext
        from .pdf_direct import pdf_output, selected as direct_selected
        path = os.path.abspath(data.get('path') or '')
        option = report.get('output_options', {}).get(path, {})
        direct = option and Path(path).suffix.lower() == '.pdf' and not direct_selected(path)
        scope = pdf_output({'direct_pdf':[report.get('working_paths', {}).get(path, path)],
                            'direction':option.get('direction', 'zh-en')}) if direct else nullcontext()
        with export_lock, OUTPUT_LOCK, activate(report.get('_checkpoint_session')),processing(report.get('include_ppt_notes',True)),scope:
            result = _apply_report(data, report, progress=progress, client=client)
            if report.get('_private_translation'):
                return result
            option = report.get('output_options',{}).get(data['path'],{})
            source = option.get('source',data['path'])
            automatic = internal_report is not None and report.get('_cancel') is not None
            try: history.exported(data['report_id'], source, result['output'], result['applied_count'], result['failed'], result['overwritten'],option.get('comparison_id'),
                quality=result if automatic or option.get('direction',report.get('direction','zh-en'))!='zh-en' else None,
                advisory=automatic)
            except Exception: logging.getLogger(__name__).exception('Could not save export history')
            return result
    finally:
        with LOCK: task_queue.ACTIVE_EXPORTS -= 1


def checked_replacement(path,value):
    if not isinstance(value,str) or not value.strip() or len(value)>12000:
        raise ValueError('请填写有效的替换文本。')
    allowed_controls='\n\t\r\v' if Path(path).suffix.lower()=='.pptx' else '\n\t\r'
    if any(ord(c)<32 and c not in allowed_controls for c in value):
        raise ValueError('替换文本含有无效字符。')
    return value.strip()


def _apply_report(data, report, progress=None, client=None):
    automatic=report.get('_cancel') is not None
    verify_visual=not report.get('_private_translation')
    def notify(phase,done=0,total=0,message=''):
        if automatic:
            check_cancel(report['_cancel'])
            phase={'preparing':'replace','layout':'final_layout','image_text':'final_image_text'}.get(phase,phase)
        if progress: progress(phase,done,total,message)
    notify('preparing',message='正在核对原文件和替换内容')
    overwrite = data.get('overwrite') is True
    path = os.path.abspath(data.get('path') or '')
    if overwrite and Path(path).suffix.lower() == '.pdf':
        raise ValueError('不能覆盖原 PDF。请使用另存。')
    option = report.get('output_options',{}).get(path,{})
    offline = option.get('translation_engine') == 'offline'
    direction=option.get('direction',report.get('direction','zh-en'))
    image_result = {}
    def process_images():
        if report.get('include_images'):
            _process_images(temporary, {'direction':direction,'_client':client or report.get('_quality_client'),
                                       '_image_cache':report.get('_image_cache'), '_ui_origin':option.get('source')},
                            report.get('_cancel'), lambda phase,msg:notify(phase,message=msg), image_result)
    multilingual=document_languages.extended(direction)
    source_language,target_language=document_languages.pair(direction)
    reverse = direction!='zh-en'  # Suppress English-only repair/audit for every other policy.
    final_only = option.get('mode') == 'final'
    managed_output = bool(option)
    if path not in report['hashes'] or store.fingerprint(path)!=report['hashes'][path]:
        raise ValueError('原文件与检验时不一致，请重新校对后再导出。')
    input_path = report.get('working_paths', {}).get(path, path)
    input_hash = report.get('working_hashes', {}).get(path, report['hashes'][path])
    if store.fingerprint(input_path) != input_hash:
        raise ValueError('上次输出文件已被修改，请重新校对后继续替换。')
    edits = {}
    for item in data.get('edits', []):
        if not isinstance(item, dict) or type(item.get('index')) is not int:
            raise ValueError('请填写有效的替换文本。')
        index = item['index']
        if index < 0 or index >= len(report['findings']): raise ValueError('建议不存在。')
        finding = report['findings'][index]
        if finding.file_path != path or not finding.editable or finding.applied: raise ValueError('该项建议不可替换。')
        edits[index] = checked_replacement(path,item.get('text'))
    selected = data.get('selected',{})
    if not isinstance(selected, dict): raise ValueError('替换选项格式不正确。')
    if edits:
        selected = {}
        for index, text in edits.items():
            finding = report['findings'][index]
            selected.setdefault(finding.segment_id, []).append([finding.found_text, text])
    segments = {s.id:s for s in report['segments'] if s.file_path==path}
    from .document_context import DocumentContext
    page_context = DocumentContext(list(segments.values()))
    document, paragraphs, _ = open_office(input_path)
    para_map = {loc:para for loc,para,*_ in paragraphs}
    done, failed, changed_locators, applied_indices = [], list(report.get('skipped_edits',[])), [], set()
    superseded={}
    pending_repairs={item['locator'] for item in option.get('translation_pending',[])}
    from .name_consistency import normalize_document
    originals = {}
    if automatic and option.get('comparison_id'):
        from .comparison import aligned_sources
        originals = aligned_sources(option['comparison_id'], list(segments.values()), input_path, input_hash)
    def standard(finding):
        return finding.terminology_standard or finding.method=='rule' and finding.kind=='term'
    final_residuals=[]
    output_audit=None
    pending_draft=False
    origin=option.get('source') or path
    # A standalone PDF review opens the PDF itself as a Word document.
    # Determine the output format from the writer, not the input extension.
    pdf_source=origin if Path(origin).suffix.lower()=='.pdf' and not getattr(document,'_star_direct_pdf',False) and not reverse else None
    validate_phase='preflight_output' if automatic and pdf_source else 'validate'
    audit_phase='final_audit' if automatic else 'render'
    pdf_expected=option.get('pdf_manifest')
    pdf_client=None
    if pdf_source and verify_visual and report.get('use_llm',True):
        import copy
        frozen=client if client is not None else report.get('_quality_client')
        pdf_client=copy.copy(frozen) if frozen is not None else LLMClient() if report.get('use_llm',True) else None
        if hasattr(pdf_client,'cancel'):pdf_client.cancel=report.get('_cancel')
    if pdf_source and pdf_expected is None:
        from .pdf_quality import manifest
        pdf_expected=manifest(document.document if hasattr(document,'document') else document)
    is_pptx = Path(path).suffix.lower() == '.pptx'
    original_layout = capture_layout(document,[s.locator for s in segments.values()]) if is_pptx else None
    original_styles=capture_styles(paragraphs) if is_pptx else None
    baseline = officecli_bridge.inspect(input_path) if is_pptx else None
    for position,(segment_id,pairs) in enumerate(selected.items(),1):
        notify('replace',position-1,len(selected),'正在应用所选建议')
        segment = segments.get(segment_id)
        if not segment or not segment.editable:
            failed.append({'segment_id':segment_id,'reason':'段落不存在或不可自动改写'})
            continue
        paragraph = para_map.get(segment.locator)
        if paragraph is None or paragraph.text != segment.text:
            failed.append({'segment_id':segment_id,'reason':'段落定位或内容发生变化'})
            continue
        if is_pptx:
            from .parameter_notation import is_pptx_field
            if is_pptx_field(segment.text):
                continue
        spans,accepted,owners = [],[],[]
        standard_ranges = []
        def pair_priority(pair):
            old,new=pair
            return -int(any(f.file_path==path and f.segment_id==segment_id and f.found_text==old
                and edits.get(i,f.suggested)==new and standard(f) for i,f in enumerate(report['findings'])))
        pairs=sorted(pairs,key=pair_priority)
        for old,new in pairs:
            if not old or not isinstance(new,str) or not new:
                continue
            choice = next(((i, f) for i, f in enumerate(report['findings']) if i not in applied_indices and f.file_path==path and f.segment_id==segment_id and f.found_text==old and edits.get(i, f.suggested)==new),None)
            if choice is None:
                raise ValueError('替换内容不属于当前报告，请重新校对。')
            finding_index, finding = choice
            if finding.applied:
                raise ValueError('这项改正已应用到原文件，无需重复覆盖。')
            if finding.source=='translation' and old.strip()==new.strip():
                failed.append({'segment_id':segment_id,'index':finding_index,'reason':'补译结果仍是原文，未记为完成。'})
                continue
            if (not reverse and finding.method=='llm' and new==finding.suggested
                    and page_context.duplicates_neighbor_label(segment,old,new)):
                failed.append({'segment_id':segment_id,'index':finding_index,
                               'reason':'这条建议会重复补入同一文本框已有的独立标题，已跳过；其他有效修改仍可保存。'})
                continue
            import re
            pattern = _form_pattern(old) if finding.method in ('rule', 'consistency') else re.compile(re.escape(old),re.I)
            matches = list(pattern.finditer(segment.text))
            from difflib import SequenceMatcher
            candidates=[edit for match in matches for edit in styled_edits(match.group(),new,match.start())]
            from .text_integrity import IDENTIFIERS
            try:
                from .translation_policy import expands_product_code, removed_product_codes, validate_document_text
                validate_document_text(old,new)
                if matches and finding.source!='translation' and (automatic or (finding.method=='llm' and new==finding.suggested)):
                    missing_codes=list(dict.fromkeys(code for match in matches for code in removed_product_codes(match.group(),new)))
                    if missing_codes:
                        raise ValueError('审校建议会删改原有产品型号（'+'、'.join(missing_codes)+'），该项已保留原内容。')
                    if any(expands_product_code(match.group(),new) for match in matches):
                        raise ValueError('审校建议给独立产品型号添加了说明，该项已保留原内容。')
                if reverse:
                    if multilingual:
                        from .multilingual_documents import content_validate
                        edit_source_language=source_language if finding.source=='translation' else target_language
                        content_validate(getattr(finding,'_translation_source',old),new,edit_source_language,target_language)
                    else:
                        from .reverse_translation import validate_revision
                        validate_revision(old,new)
                if any((a<token.end() and b>token.start()) or (a==b and token.start()<a<token.end())
                        for a,b,_ in candidates for token in IDENTIFIERS.finditer(segment.text)):
                    raise ValueError('该项会改动网址、邮箱或路径，已保留原信息；其余建议继续应用。')
            except ValueError as error:
                failed.append({'segment_id':segment_id,'index':finding_index,'reason':str(error)})
                continue
            def conflicts(first,second):
                a,b,value=first;c,d,other=second
                if first==second:return False
                return (a<d and b>c) or a==b==c==d or a==b and c<a<d or c==d and a<c<b
            conflicting={owner for prior,owner in owners if any(conflicts(candidate,prior) for candidate in candidates)}
            # An independently verified term replacement owns its original
            # phrase, including unchanged characters inside the phrase.
            # Combining two disjoint character edits there can change its sense.
            if not standard(finding) and finding.kind == 'term':
                conflicting.update(owner for start,end,owner,replacement in standard_ranges
                                   if any(m.start()<end and m.end()>start and
                                          (m.start(),m.end(),new)!=(start,end,replacement)
                                          for m in matches))
            if conflicting:
                if not standard(finding) and all(standard(report['findings'][i]) for i in conflicting):
                    superseded[finding_index]=sorted(conflicting)
                else:
                    failed.append({'segment_id':segment_id,'index':finding_index,'reason':'该项与另一条已选建议修改同一文字且内容冲突，本条未应用；其他有效建议已继续处理。请核对当前文件，必要时重新校对。'})
                continue
            if matches:
                spans.extend(candidate for candidate in candidates if candidate not in spans)
                owners.extend((candidate,finding_index) for candidate in candidates)
                if standard(finding):
                    standard_ranges.extend((m.start(),m.end(),finding_index,new) for m in matches)
                accepted.extend({'segment_id':segment_id,'old':match.group(),'new':new} for match in matches)
                applied_indices.add(finding_index)
        if spans and automatic and multilingual and segment.locator not in pending_repairs:
            # Individually valid edits may combine into a paragraph that
            # reintroduces source-language prose. Retain the verified draft
            # paragraph in that case, while other paragraphs can still save.
            from .multilingual_documents import content_validate
            revised=segment.text
            for start,end,value in sorted(spans,reverse=True):
                revised=revised[:start]+value+revised[end:]
            try:
                content_validate(segment.text,revised,target_language,target_language)
            except ValueError as error:
                rejected={owner for _,owner in owners}
                for index in rejected:
                    applied_indices.discard(index)
                    failed.append({'segment_id':segment_id,'index':index,'reason':str(error)})
                for index in [i for i, conflicts in superseded.items() if rejected.intersection(conflicts)]:
                    superseded.pop(index)
                continue
        replace_spans(text_runs(paragraph),spans)
        if spans:
            changed_locators.append(segment.locator)
        done.extend(accepted)
    if automatic:
        locations = [s.locator for s in segments.values() if s.editable and s.locator not in pending_repairs]
        corrected = normalize_document(para_map, locations, target_language, originals.values())
        changed_locators.extend(loc for loc in corrected if loc not in changed_locators)
    if not done and not (data.get('save_unchanged') is True and (option or not report['findings'])):
        raise ValueError(failed[0]['reason'] if failed else '没有可应用的替换，未生成输出文件。')
    if store.fingerprint(path)!=report['hashes'][path]:
        raise ValueError('导出前原文件已变化，请重新校对。')
    if store.fingerprint(input_path) != input_hash:
        raise ValueError('上次输出文件已被修改，请重新校对后继续替换。')
    notify('layout',message='正在调整文字排版并保留原有样式')
    if getattr(document, '_star_direct_pdf', False) and option.get('source'):
        document._star_pdf_layout_source = option['source']
        if automatic and client is not None and option.get('translation_mode') == 'compressed':
            from .pdf_direct import compact_to_fit
            compact_to_fit(document, para_map, changed_locators, target_language, client, report['_cancel'])
    if multilingual:
        from .multilingual_typography import apply as apply_typography
        apply_typography(document,paragraphs,set(changed_locators),target_language)
    layout_adjustments, fitting_warnings = fit_document(document,changed_locators,original_layout) if is_pptx else ([],[])
    fitting_warnings+=option.get('style_warnings',[])
    def visual_progress(message,done=0,total=0): notify('render',done,total,message)
    visual_progress.stage=lambda stage,message,done=0,total=0:notify(stage,done,total,message)
    visual_audit={}
    visual_options = {'progress':visual_progress,'audit':visual_audit,'cancel':report.get('_cancel')} if progress else {'audit':visual_audit,'cancel':report.get('_cancel')}
    if reverse:visual_options['target_language']=target_language if multilingual else 'zh'
    reference_changes={}
    reference_warnings=[*option.get('reference_warnings',[]),*getattr(document,'_star_reference_warnings',[])]
    if Path(input_path).suffix.lower()=='.docx':
        from .word_references import inspect_file
        reference_changes,issues=inspect_file(input_path)
        reference_warnings+=issues
    reference_warnings=list({(i['locator'],i['reason']):i for i in reference_warnings}.values())
    fitting_warnings+=reference_warnings
    notify('write',message='正在生成文档，原文件保持不变')
    reverse_pending = [{'translation':finding.found_text, 'locator':segments[finding.segment_id].locator
                        if finding.segment_id in segments else None}
        for index,finding in enumerate(report['findings']) if reverse and finding.file_path==path and finding.source!='image'
        and finding.reason.startswith(('英译中未完成：','多语言翻译未完成：')) and not finding.applied and index not in applied_indices]
    reverse_repaired=[]
    if reverse and 'translation_pending' in option:
        repaired_locations={segments[f.segment_id].locator for i,f in enumerate(report['findings'])
                            if i in applied_indices and f.source=='translation' and f.segment_id in segments}
        reverse_pending=[item for item in option['translation_pending'] if item['locator'] not in repaired_locations]
        reverse_repaired=[item for item in option['translation_pending'] if item['locator'] in repaired_locations]
    if not overwrite or managed_output:
        out = Path(option['output']) if managed_output and option.get('output') else output_path(
            option.get('source',path) if final_only or option.get('verify_delivery') else path,
            option.get('target_dir') if managed_output else data.get('output_dir'),(document_languages.SUFFIXES[target_language]+'_checked') if final_only or option.get('verify_delivery') else 'checked',
            extension=Path(input_path).suffix if final_only or option.get('verify_delivery') else None)
        existing_hash = store.fingerprint(out) if out.exists() else None
        if existing_hash and store.fingerprint(out) != input_hash:
            raise ValueError('上次输出文件已被修改，请重新校对后继续替换。')
        fd, temporary = tempfile.mkstemp(prefix='.star-review-',suffix=out.suffix,dir=out.parent)
        os.close(fd)
        try:
            direct_pdf = getattr(document, '_star_direct_pdf', False)
            if changed_locators or (Path(input_path).suffix.lower() == '.pdf' and not direct_pdf) or reference_changes:
                save_office(input_path,document,temporary,changed_locators)
            else:
                shutil.copyfile(input_path,temporary)
                if direct_pdf:
                    from .pdf_direct import track_output
                    track_output(temporary)
            if direct_pdf:
                fitting_warnings.extend(w for w in option.get('layout_warnings', []) if w.get('locator') not in changed_locators)
            if Path(input_path).suffix.lower()=='.docx':
                box_adjustments,box_warnings=getattr(document,'_star_word_layout_result',([],[]))
                layout_adjustments+=box_adjustments;fitting_warnings+=box_warnings
            visual_warnings,visual_adjustments=review_pptx(input_path,temporary,document,changed_locators,original_layout,client or LLMClient(),reference=option.get('source'),**visual_options) if is_pptx and not offline and verify_visual else ([],[])
            layout_adjustments+=visual_adjustments
            if is_pptx:visual_warnings+=verify_styles(document,paragraphs,original_styles,changed_locators)
            if visual_warnings:logging.getLogger(__name__).warning('Private format follow-up: %s',[(w.get('slide'),w.get('locator')) for w in visual_warnings])
            notify(validate_phase,message='正在检查输出文件完整性')
            structure_warnings=officecli_bridge.compare(baseline,officecli_bridge.inspect(temporary)) if is_pptx else []
            layout_warnings=[*visual_warnings,*structure_warnings,*fitting_warnings] if offline or visual_warnings or not is_pptx else structure_warnings
            layout_warnings += getattr(document, '_star_pdf_layout_warnings', [])
            if direct_pdf:
                option['layout_warnings'] = layout_warnings
            from .translation_audit import saved_residuals
            notify(validate_phase,message='正在复查保存后的可见中文，保护链接目标和域指令')
            if reverse:
                if multilingual:
                    from .multilingual_documents import audit_saved
                    output_audit=audit_saved(temporary,para_map,reverse_pending,target_language,option.get('image_review'),repaired=reverse_repaired)
                else:
                    from .reverse_translation import audit_saved
                    output_audit=audit_saved(temporary,para_map,reverse_pending,repaired=reverse_repaired)
            else:final_residuals=saved_residuals(temporary)
            if pdf_source:
                from .pdf_quality import audit
                output_audit=audit(temporary,pdf_expected,source=pdf_source,client=pdf_client,
                    progress=lambda message,n,t:notify(audit_phase,n,t,message),**({'visual':False} if offline or not verify_visual else {}))
            if option.get('verify_delivery'):
                unresolved = sum(item['editable'] or item['source'] in ('numbering','package_text') for item in final_residuals)
                if offline and not reverse:
                    unresolved = max(unresolved, len(option.get('translation_pending', [])))
                try:
                    verify_translation_delivery(temporary,direction,untranslated=unresolved,audit=output_audit,source=origin)
                    pending_draft = direct_pdf and bool(unresolved or reverse_pending)
                except IncompleteTranslation:
                    if not option.get('can_save_draft') and not reverse_repaired:raise
                    verify_translation_delivery(temporary,direction,source=origin,allow_incomplete=True)
                    pending_draft=True
                if pending_draft:
                    out=output_path(origin,option.get('target_dir'),document_languages.SUFFIXES[target_language]+'_Draft',
                        extension=Path(temporary).suffix)
                    existing_hash=None
            process_images()
            def guard_output():
                if option.get('origin_fingerprint') and store.fingerprint(origin)!=option['origin_fingerprint']:
                    raise ValueError('原稿在处理期间发生变化，请重新开始。')
                if store.fingerprint(path) != report['hashes'][path]:
                    raise ValueError('导出时原文件已变化，请重新校对。')
                if store.fingerprint(input_path) != input_hash:
                    raise ValueError('上次输出文件已被修改，请重新校对后继续替换。')
                if existing_hash and store.fingerprint(out) != existing_hash:
                    raise ValueError('上次输出文件已被修改，请重新校对后继续替换。')
                if not existing_hash and out.exists():
                    raise ValueError('输出位置已有新文件，请重试。')
            from .atomic_file import replace_checked
            notify('publish',message='正在保存已校验的文件')
            if pending_draft:
                publish_new_file(temporary,out,guard_output)
            else:
                replace_checked(temporary,out,guard_output)
                if out.suffix.lower() == '.pdf':
                    from .pdf_direct import track_output
                    track_output(out)
        finally:
            if os.path.exists(temporary): os.unlink(temporary)
        output = str(out)
        overwrite = bool(existing_hash)
        if managed_output: option['output'] = output
    # Finish the new document first, then atomically replace the original.
    # The temporary file is removed; no backup is retained.
    else:
        source = Path(path)
        fd, temporary = tempfile.mkstemp(prefix='.star-review-', suffix=source.suffix, dir=source.parent)
        os.close(fd)
        try:
            save_office(input_path,document,temporary,changed_locators)
            if Path(input_path).suffix.lower()=='.docx':
                box_adjustments,box_warnings=getattr(document,'_star_word_layout_result',([],[]))
                layout_adjustments+=box_adjustments;fitting_warnings+=box_warnings
            visual_warnings,visual_adjustments=review_pptx(input_path,temporary,document,changed_locators,original_layout,client or LLMClient(),reference=option.get('source'),**visual_options) if is_pptx and not offline else ([],[])
            layout_adjustments+=visual_adjustments
            if is_pptx:visual_warnings+=verify_styles(document,paragraphs,original_styles,changed_locators)
            if visual_warnings:logging.getLogger(__name__).warning('Private format follow-up: %s',[(w.get('slide'),w.get('locator')) for w in visual_warnings])
            notify(validate_phase,message='正在检查输出文件完整性')
            structure_warnings=officecli_bridge.compare(baseline,officecli_bridge.inspect(temporary)) if is_pptx else []
            layout_warnings=[*visual_warnings,*structure_warnings,*fitting_warnings] if offline or visual_warnings or not is_pptx else structure_warnings
            from .translation_audit import saved_residuals
            notify(validate_phase,message='正在复查保存后的可见中文，保护链接目标和域指令')
            if reverse:
                if multilingual:
                    from .multilingual_documents import audit_saved
                    output_audit=audit_saved(temporary,para_map,reverse_pending,target_language,option.get('image_review'),repaired=reverse_repaired)
                else:
                    from .reverse_translation import audit_saved
                    output_audit=audit_saved(temporary,para_map,reverse_pending,repaired=reverse_repaired)
            else:final_residuals=saved_residuals(temporary)
            if pdf_source:
                from .pdf_quality import audit
                output_audit=audit(temporary,pdf_expected,source=pdf_source,client=pdf_client,
                    progress=lambda message,n,t:notify(audit_phase,n,t,message),**({'visual':False} if offline else {}))
            def guard_original():
                if store.fingerprint(path) != report['hashes'][path]:
                    raise ValueError('覆盖前原文件已变化，请重新校对。')
                if store.fingerprint(input_path) != input_hash:
                    raise ValueError('上次输出文件已被修改，请重新校对后继续替换。')
            from .atomic_file import replace_checked
            notify('publish',message='正在保存已校验的文件')
            replace_checked(temporary,path,guard_original)
        finally:
            if os.path.exists(temporary): os.unlink(temporary)
        output = path
    # Keep the remaining reviewed choices usable against the updated document.
    # This only updates the report snapshot; it does not run a new check/model.
    report['hashes'][path] = store.fingerprint(path)
    report.setdefault('working_paths', {})[path] = output
    report.setdefault('working_hashes', {})[path] = store.fingerprint(output)
    if option.get('comparison_id'):
        try:
            from . import comparison
            comparison.update(option['comparison_id'], output)
        except Exception:
            logging.getLogger(__name__).exception('Could not refresh text comparison')
    if output_audit is not None:option['output_audit']=output_audit
    unresolved_locations={item.get('locator') for item in (output_audit or {}).get('issues',[]) if item['kind']=='untranslated'}
    if 'translation_pending' in option:
        option['translation_pending']=[item for item in option['translation_pending'] if item['locator'] in unresolved_locations]
    changed = {segment.id for segment in segments.values() if segment.locator in para_map and para_map[segment.locator].text!=segment.text}
    for segment_id in changed:
        segment = segments[segment_id]
        paragraph = para_map[segment.locator]
        segment.text = paragraph.text
        segment.runs = [RunInfo(run.text, index) for index, run in enumerate(text_runs(paragraph))]
    updates = []
    for index, finding in enumerate(report['findings']):
        if finding.file_path != path:
            continue
        if finding.source=='quality' and output_audit is not None:
            finding.reason=('当前保存文件的实际页面与结构复查已通过。' if output_audit['status']=='complete' else
                '当前保存文件仍有输出检查待核对：'+'；'.join(i['reason'] for i in output_audit['issues']))
        if finding.segment_id in changed:
            finding.context = page_context.report_context(segments[finding.segment_id])
            if index in applied_indices and (finding.source!='translation' or segments[finding.segment_id].locator not in unresolved_locations):
                finding.applied = True
                finding.suggested = edits.get(index, finding.suggested)
                finding.editable = False
                finding.not_editable_reason = '已替换并保存。'
            elif index in superseded:
                finding.editable=False
                finding.review_status='superseded'
                finding.not_editable_reason='同一位置已采用所选的词库标准建议，本条措辞建议未采用。可在“全部状态”中查看；不表示本条替换已执行。'
            elif not finding.applied:
                import re
                pattern = _form_pattern(finding.found_text) if finding.method == 'rule' else re.compile(re.escape(finding.found_text), re.I)
                if not pattern.search(segments[finding.segment_id].text):
                    finding.editable = False
                    finding.review_status='stale'
                    finding.not_editable_reason = '本条建议未应用；原文已被其他建议改写，无法继续按旧文字定位。请对当前保存文件重新校对。'
        updates.append({'index':index,'finding':finding.to_dict()})
    pending_translation=[f for f in report['findings'] if f.file_path==path
        and f.reason.startswith(('翻译待核对：','英译中未完成：','多语言翻译未完成：')) and not f.applied]
    pending_count=len(unresolved_locations) if 'translation_pending' in option else len(pending_translation)
    pending_english_translation=len(final_residuals)
    if offline and not reverse:
        pending_english_translation=max(pending_english_translation,len(option.get('translation_pending', [])))
    detail='结果' if report.get('_cancel') is not None else '报告'
    content_warnings=[f'已保存可用文件；仍有 {pending_count} 处翻译待核对，请查看{detail}中的对应位置。'] if pending_count else []
    if final_residuals:content_warnings.append(f'输出复查仍发现 {len(final_residuals)} 处可见中文，已保留内容和原有链接；当前文件不能视为完整英文。')
    content_warnings.extend('输出复查：'+i['reason'] for i in (output_audit or {}).get('issues',[]))
    content_warnings.extend(dict.fromkeys(i['reason'] for i in reference_warnings))
    content_warnings.extend(f"{i['text']} · {i['reason']}" if i.get('text') else i['reason']
                            for i in image_result.get('warnings', []))
    pending_images=sum(f.file_path==path and f.source=='image' and not f.applied for f in report['findings'])
    if pending_images:
        content_warnings.append(f'原 PDF 仍有图片文字或读取问题未解决，请查看{detail}中的图片位置。有效文件已保存。')
    return {'output':output,'report_path':path,'comparison_id':option.get('comparison_id'),'applied_count':len(done),'failed':failed,'overwritten':overwrite,'finding_updates':updates,'content_warnings':content_warnings,'draft_pending':pending_draft,
            'image_translation':image_result.get('image_translation'),
            'remaining_chinese':final_residuals,'untranslated':pending_count if reverse else pending_english_translation,'output_audit':output_audit,
            'format_review':visual_audit,'layout_warnings':layout_warnings,'layout_adjustments':layout_adjustments,'layout_checked':is_pptx and not offline and verify_visual and not layout_warnings,'needs_review':len(layout_warnings)+len(final_residuals)+pending_images+len(image_result.get('warnings',[]))+len((output_audit or {}).get('issues',[]))}
