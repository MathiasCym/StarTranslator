"""Two-stage checking: confirmed glossary rules, then optional model review."""
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from ..glossary.loader import Glossary
from ..llm.client import LLMClient, LLMUnavailable
from ..models import Finding, Segment
from ..extract.common import context_of
from .judge import judge_text, judge_text_ex, judge_segments
from .retriever import recall_terms
from .rules import check_rules
from ..document_context import DocumentContext

# 单段判决的重试次数与退避（秒）。模型网关偶发超时/被限流是间歇性的，
# 重试即可恢复；因此不该让一段失败终止整份文档的复核。
MAX_ATTEMPTS = 3
RETRY_BACKOFF = (1.5, 3.0)

# 报告里最多逐条列出的未复核段落数，避免长文档把提示撑爆。
MAX_UNREVIEWED_LISTED = 10


def _judge_with_retry(seg, glossary, client, reference, rule_hits, cancel):
    """对单段判决，失败有限重试；重试仍失败才抛最后一个错误。"""
    from ..review_format import context
    reference+=context(seg)
    last_error = None
    for attempt in range(MAX_ATTEMPTS):
        if cancel and cancel.is_set():
            raise LLMUnavailable('模型复核已取消。')
        try:
            return judge_text_ex(seg.text, glossary, client, reference=reference, rule_hits=rule_hits)
        except LLMUnavailable as error:
            last_error = error
            if getattr(error, 'retry_exhausted', False):
                raise
            if attempt < MAX_ATTEMPTS - 1:
                delay = RETRY_BACKOFF[min(attempt, len(RETRY_BACKOFF) - 1)]
                if cancel:
                    if cancel.wait(delay): raise LLMUnavailable('模型复核已取消。')
                else: time.sleep(delay)
    raise last_error


def _describe_unreviewed(unreviewed):
    """把未复核段落拼成可读的清单（只列前若干段）。"""
    parts = []
    for seg in unreviewed[:MAX_UNREVIEWED_LISTED]:
        where = f'第 {seg.slide} 页' if seg.slide else (f'段 {seg.para}' if seg.para else '')
        parts.append(f'{seg.file}{" " + where if where else ""}'.strip())
    listed = '、'.join(parts)
    if len(unreviewed) > MAX_UNREVIEWED_LISTED:
        listed += f' 等 {len(unreviewed)} 段'
    return listed


def check_segments(segments, glossary, use_llm=True, client=None, progress=None,
                   references=None, cancel=None, on_finding=None, workers=3, expect_english=False, checkpoint_origin=None,
                   aligned_sources=None, repaired_locations=None):
    from ..parameter_notation import is_fixed_pptx_parameter
    from ..text_integrity import prose
    from ..document_translation_policy import automatic
    checked = [s for s in segments if s.source not in ('image','group') and s.text.strip()
               and prose(s.text).strip() and not is_fixed_pptx_parameter(s)]
    from ..review_format import attach,normalize_suggestion
    if use_llm:attach(checked)
    findings = check_rules(checked, glossary, aligned_sources=aligned_sources)
    from ..consistency import check_consistency
    consistency = check_consistency(checked, glossary, references=references, aligned_sources=aligned_sources)
    rule_count = len(findings)
    findings.extend(consistency)
    consistency_by_segment = {}
    for finding in consistency:
        consistency_by_segment.setdefault(finding.segment_id, []).append(finding)
    stats = {'segments':len(checked),'rule_hits':rule_count,'consistency_hits':len(consistency),'llm_hits':0,'judged':0,
             'errors':0,'unreviewed':0,'truncated':0,'model_status':'not_requested','warnings':[],
             'unsupported':sum(not s.editable for s in segments), 'discarded_context_hits':0}
    file_totals, file_judged, incomplete_files = {}, {}, set()
    for segment in checked:
        file_totals[segment.file_path] = file_totals.get(segment.file_path, 0) + 1
    if progress:
        progress(0,len(checked),'术语规则检查完成，正在准备模型复核' if use_llm else '术语规则检查完成')
    if use_llm:
        page_context = DocumentContext(segments)
        from ..glossary.technical_usage import english_guidance
        client = client or LLMClient()
        from ..checkpoints import open_checkpoint
        from ..review_format import hints
        from .judge import _clean_hits
        checkpoints = {}
        legacy_checkpoints = {}
        for segment in checked:
            if segment.file_path in checkpoints: continue
            same_file = [s for s in checked if s.file_path==segment.file_path]
            aligned = []
            if aligned_sources is not None:
                aligned = [(s.locator,aligned_sources.get(s.id,'')) for s in same_file]
            elif references and hasattr(references,'aligned_text'):
                aligned = [(s.locator,references.aligned_text(s)) for s in same_file]
            identity = {'schema':'format-terminology','source':checkpoint_origin or segment.file_path or segment.file}
            checkpoints[segment.file_path] = open_checkpoint('review', {**identity, 'schema':'format-terminology-request'},
                glossary,references,client,reference_path=segment.file_path)
            legacy_identity = {**identity,
                'segments':[(s.locator,s.text,s.source,s.layout) for s in same_file],
                'aligned':aligned}
            legacy_checkpoints[segment.file_path] = open_checkpoint('review',legacy_identity,
                glossary,references,client,reference_path=segment.file_path)
        def cached_review(seg,key,prior_key=None):
            checkpoint = checkpoints[seg.file_path]
            value = checkpoint.get(key) if checkpoint else None
            if value is None and checkpoint and prior_key is not None:
                value = checkpoint.get(prior_key)
                if isinstance(value,dict) and value.get('complete') is True and isinstance(value.get('hits'),list):
                    checkpoint.put(key,value)
            if isinstance(value,dict) and value.get('complete') is True and isinstance(value.get('hits'),list):
                checkpoint.used()
                return _clean_hits(value['hits'],seg.text),False
            legacy = legacy_checkpoints[seg.file_path]
            value = legacy.get([seg.locator,seg.text]) if legacy else None
            if isinstance(value,dict) and value.get('complete') is True and isinstance(value.get('hits'),list):
                checkpoint.put(key,value)
                checkpoint.used()
                return _clean_hits(value['hits'],seg.text),False
        def remember_review(seg,key,value):
            checkpoint = checkpoints[seg.file_path]
            if checkpoint and not isinstance(value,Exception) and not value[1]:
                checkpoint.put(key,{'complete':True,'hits':value[0]})
        stats['model_status'] = 'complete'
        file_counts = {}
        unreviewed = []
        def review_reference(seg, ordinal, *, stable=False):
            reference = references.context(seg,ordinal,prefer_locator=True) if stable else (
                references.context(seg,ordinal) if references else '')
            original=(aligned_sources or {}).get(seg.id,'')
            if original:
                reference += '\n【已对齐的中文原文】\n' + original
            elif references and hasattr(references,'aligned_text'):
                original=references.aligned_text(seg)
            usage=english_guidance(original,seg.text)
            if usage:
                reference += '\n【按词义区分的术语说明】\n'+usage
            reference += '\n' + page_context.prompt(seg,include_ids=False)
            advice = consistency_by_segment.get(seg.id, [])
            if advice:
                reference += '\n【全文用语统一建议；仅供风格参考，不代表原写法错误】\n' + '\n'.join(f'{f.found_text} → {f.suggested}' for f in advice[:6])[:1800]
            return reference
        completed_requests = 0
        progress_lock = threading.Lock()
        def mark_processed(message):
            nonlocal completed_requests
            with progress_lock:
                completed_requests += 1
                if progress and not (cancel and cancel.is_set()):
                    progress(completed_requests, len(checked), message)

        def review_group(group):
            from .batch import review_batch
            from ..review_format import context
            results = {}
            if len(group) > 1 and not (cancel and cancel.is_set()):
                entries = [(seg, reference + context(seg), rules) for seg, _, reference, rules in group]
                # The reference already contains each paragraph's page context.
                results = review_batch(entries, glossary, client, '', shared_lines=True)
            for seg, key, reference, rules in group:
                try:
                    if seg.id not in results:
                        results[seg.id] = _judge_with_retry(seg,glossary,client,reference,rules,cancel)
                    remember_review(seg,key,results[seg.id])
                except Exception as error:
                    results[seg.id] = error
                finally:
                    mark_processed('模型复核中')
            return results
        # Build page flow caches before threads start; only the merger writes findings.
        for seg in checked: page_context.prompt(seg)
        rules_by_segment = {}
        for finding in findings:
            if finding.method == 'rule': rules_by_segment.setdefault(finding.segment_id, []).append(finding)
        with ThreadPoolExecutor(max_workers=workers, thread_name_prefix='star-review') as pool:
            pending, restored = {}, {}
            batch_size = 4 if automatic() and getattr(client, 'supports_document_batches', False) else 1
            group = []
            def submit_group():
                if not group:
                    return
                future = pool.submit(review_group, tuple(group))
                for item, _, _, _ in group:
                    pending[item.id] = future
                group.clear()

            repaired_before = 0
            for seg in checked:
                ordinal = file_counts.get(seg.file_path,0)
                file_counts[seg.file_path] = ordinal + 1
                stable = repaired_locations is not None and references is not None and seg.slide is None
                reference=review_reference(seg,ordinal,stable=stable)
                rule_hits=rules_by_segment.get(seg.id,[])
                # The verdict depends on this segment's actual review context,
                # not on unrelated paragraphs elsewhere in the draft.
                key=[seg.locator,seg.text,reference,hints(seg),[(f.found_text,f.suggested) for f in rule_hits]]
                prior_key = None
                if repaired_locations and seg.locator in repaired_locations:
                    repaired_before += 1
                elif stable:
                    previous_reference=review_reference(seg,ordinal-repaired_before)
                    if previous_reference!=reference:
                        prior_key=[seg.locator,seg.text,previous_reference,*key[3:]]
                cached = cached_review(seg,key,prior_key)
                if cached is not None:
                    restored[seg.id]=cached
                    mark_processed('已载入完成的校对结果')
                else:
                    if group and (seg.file_path, seg.slide) != (group[0][0].file_path, group[0][0].slide):
                        submit_group()
                    group.append((seg, key, reference, rule_hits))
                    if len(group) == batch_size:
                        submit_group()
            submit_group()
            for seg in checked:
                if cancel and cancel.is_set():
                    for future in pending.values(): future.cancel()
                    stats['model_status'] = 'cancelled'
                    stats['warnings'].append('模型复核已取消；以下仅包含已完成部分。')
                    break
                new_hits = []
                try:
                    value = restored[seg.id] if seg.id in restored else pending[seg.id].result()[seg.id]
                    if isinstance(value, Exception):
                        raise value
                    hits, truncated = value
                    stats['judged'] += 1
                    file_judged[seg.file_path] = file_judged.get(seg.file_path, 0) + 1
                    if truncated:
                        stats['truncated'] += 1
                        incomplete_files.add(seg.file_path)
                    for hit in hits:
                        original,replacement=normalize_suggestion(seg,hit['found'],hit['suggested'])
                        if original==replacement:continue
                        hit={**hit,'found':original,'suggested':replacement}
                        if page_context.duplicates_neighbor_label(seg,hit['found'],hit['suggested']):
                            stats['discarded_context_hits'] += 1
                            continue
                        if any(f.segment_id==seg.id and f.found_text.casefold()==hit['found'].casefold() for f in findings):
                            continue
                        finding = Finding(segment_id=seg.id,file=seg.file,file_path=seg.file_path,
                            slide=seg.slide,para=seg.para,source=seg.source,found_text=hit['found'],
                            suggested=hit['suggested'],concept_zh=hit.get('concept_zh',''),
                            confidence=hit.get('confidence','medium'),method='llm',kind=hit.get('kind','term'),
                            reason=hit.get('reason',''),editable=seg.editable,not_editable_reason=seg.not_editable_reason,
                            context=page_context.report_context(seg),
                            occurrences=len(list(re.finditer(re.escape(hit['found']),seg.text,re.I))))
                        findings.append(finding)
                        new_hits.append(finding)
                        stats['llm_hits'] += 1
                except Exception as error:
                    # 单段失败不再终止整份文档：记下来，跳过，继续下一段。
                    stats['errors'] += 1
                    incomplete_files.add(seg.file_path)
                    unreviewed.append(seg)
                    failure_kind=getattr(error,'failure_kind',None)
                    if failure_kind:
                        message=f'{seg.file}：{error}'
                        if message not in stats['warnings']:stats['warnings'].append(message)
                    else:
                        stats['warnings'].append(f'{seg.file} 有 1 段未能完成模型复核（{error}）。')
                if on_finding and new_hits:
                    on_finding([f.to_dict() for f in new_hits])
        if stats['model_status'] == 'complete':
            stats['unreviewed'] = len(unreviewed)
            if stats['judged'] == 0 and stats['errors']:
                # 一段都没跑通，说明多半是模型/网络整体不可用，而非个别段落。
                stats['model_status'] = 'unavailable'
            elif unreviewed or stats['truncated']:
                stats['model_status'] = 'partial'
        stats['resumed_segments'] = sum(cp.resumed for cp in checkpoints.values() if cp)
        stats['warnings'].extend(cp.warning for cp in checkpoints.values() if cp and cp.warning)
        if stats['model_status'] in ('partial','unavailable'):
            summary = '模型复核未完成或部分未完成；已保留术语规则结果与已完成部分，不能视为全文校对通过。'
            if unreviewed:
                summary += f'未复核段落：{_describe_unreviewed(unreviewed)}。请对上述段落人工复核。'
            stats['warnings'].insert(0,summary)
    if expect_english:
        from .residual import residual_findings
        from ..text_integrity import CHINESE, contains_chinese
        candidates=[seg for seg in checked if contains_chinese(seg.text)]
        active=client if use_llm and stats['model_status'] not in ('unavailable','cancelled') else None
        with ThreadPoolExecutor(max_workers=workers,thread_name_prefix='star-residual') as pool:
            pending=[pool.submit(residual_findings,seg,glossary,active,
                [f for f in findings if f.segment_id==seg.id],cancel) for seg in candidates]
            for seg,future in zip(candidates,pending):
                items,incomplete=future.result()
                findings.extend(items)
                stats['llm_hits']+=sum(f.method=='llm' for f in items)
                if on_finding and items:on_finding([f.to_dict() for f in items])
                if incomplete:
                    incomplete_files.add(seg.file_path)
                    if use_llm and stats['model_status']=='complete':stats['model_status']='partial'
                    stats['warnings'].append(f'{seg.file}：仍有未译中文，补译未完成，不能视为完整英文。')
        stats['residual_chinese']=sum(CHINESE.search(f.found_text) is not None for f in findings)
    stats['findings'] = len(findings)
    stats['completed_files'] = [path for path, count in file_totals.items()
        if not use_llm or (file_judged.get(path, 0) == count and path not in incomplete_files)]
    from ..terminology_review import augment
    return augment(checked,glossary,findings,stats,source_language='zh-CN',target_language='en-US',
        references=references,aligned_sources=aligned_sources,client=client,cancel=cancel,workers=workers,
        use_llm=use_llm and stats['model_status'] not in ('unavailable','cancelled'),
        checkpoint_origin=checkpoint_origin,on_finding=on_finding,progress=progress)


def dedupe_findings(findings):
    seen, result = set(), []
    for finding in findings:
        key = (finding.segment_id,finding.found_text.casefold(),finding.suggested.casefold())
        if key not in seen:
            seen.add(key)
            result.append(finding)
    return result
