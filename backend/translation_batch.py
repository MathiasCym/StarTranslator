"""Bounded same-page requests; each returned paragraph is still validated separately."""
import json
from .llm.client import LLMUnavailable, LLMResponseInvalid, LLMTruncated
from .matcher.judge import _build_glossary_text
from .matcher.retriever import select_relevant_terms

MAX_ITEMS = 8
MAX_CHARACTERS = 1800


def batch_candidates(items, start, prepared, memory, cached=()):
    selected, size = [], 0
    for index, segment in items[start:]:
        text = segment.text
        if segment.locator in cached: break
        # Manual breaks/long paragraphs keep the established chunking path.
        if len(text) > 600 or any(c in text for c in '\n\v'):
            break
        if memory.counts[memory.key(segment, text)] > 1:
            break  # Let document memory own shared phrases, including failures.
        if len(selected) >= MAX_ITEMS or size + len(text) > MAX_CHARACTERS:
            break
        selected.append((index, segment, prepared[segment.locator]))
        size += len(text)
    return selected if len(selected) > 1 else []


def translate_batch(client, entries, glossary, references, segments, page_context, system):
    from .translation import check_cancel
    check_cancel(getattr(client, 'cancel', None))
    refs, terms, contexts, items = [], [], [], []
    def index_of(values,text):
        if text not in values:values.append(text)
        return values.index(text)
    for index,segment,groups in entries:
        # Preserve exactly the individual paragraph's glossary/reference recall.
        # Shared indexes remove duplicates without cutting later items' context.
        term=index_of(terms,_build_glossary_text(select_relevant_terms(segment.text,glossary,limit=24)))
        reference=index_of(refs,references.context(segment,segments.index(segment)) if references else '')
        context=index_of(contexts,page_context.prompt(segment))
        items.append({'id':str(index),'text':segment.text,'glossary_id':term,'reference_id':reference,'context_id':context,
            'runs':[{'id':group['id'],'text':group['text']} for group in groups]})
    prompt = ('【术语数据索引，从0开始】\n'+json.dumps(terms,ensure_ascii=False)+
        '\n【参考材料索引，从0开始】\n'+json.dumps(refs,ensure_ascii=False)+'\n'+
        '【各段版面语境索引，从0开始】\n'+json.dumps(contexts,ensure_ascii=False)+'\n【本批待译段落】\n'+json.dumps(items, ensure_ascii=False)+
        '\n每段 glossary_id、reference_id、context_id 对应上面的资料索引；量词与当前文本框关系只适用于对应段落。每个 id 必须独立翻译，不得合并、遗漏、交换或重复相邻段落的信息；保留各自的数字和样式。')
    if len(prompt)+len(system)>36000:return {}  # Keep the original individual path; never trim its data.
    instruction = ('\n【本次为批量请求，输出格式以此为准】只返回 '
        '{"items":[{"id":"原段落id","translation":"完整英文",'
        '"runs":[{"id":"原样式id","text":"对应英文片段"}]}]}。'
        '所有段落 id 各出现一次；每段 runs 拼接等于该段 translation。')
    try:
        result = client.chat_json(prompt, system=system+instruction, max_tokens=8000)
    except (LLMResponseInvalid, LLMTruncated):
        return {}  # Regenerate separately; partial batch JSON is never accepted.
    except LLMUnavailable as error:
        return {index: error for index, _, _ in entries}
    return indexed_rows(result, [index for index, _, _ in entries])


def indexed_rows(result, indices):
    rows = result.get('items') if isinstance(result, dict) else None
    if not isinstance(rows, list):
        return {}
    expected = {str(index): index for index in indices}
    found, duplicates = {}, set()
    for row in rows:
        if not isinstance(row, dict): continue
        key = row.get('id')
        if not isinstance(key, str) or key not in expected: continue
        if key in found: duplicates.add(key)
        found[key] = row
    # Missing/duplicate IDs fall back only at those paragraphs. Every accepted
    # item still passes residual/numeric/style checks in mapped_translation.
    return {expected[key]: row for key, row in found.items() if key not in duplicates}


def translate_chinese_page(page, compute, client, cancel, src, dst, mode, context, checkpoint, tracker):
    """Group complete paragraphs, retaining each paragraph's original prompt and validation."""
    from . import text_languages as text
    from .checkpoints import translation_key
    from .multilingual_quality import script_positions
    from .replacer.styled_text import slice_groups
    from .text_integrity import command_literal
    from .translation import check_cancel
    from .translation_activity import RequestActivity

    results = []
    pending = []
    size = 0

    def flush():
        nonlocal size
        if len(pending) == 1:
            results.append(compute(pending[0][0]))
        elif pending:
            systems = list(dict.fromkeys(system for _, _, system in pending))
            contexts = list(dict.fromkeys(payload['相邻原文（仅供理解）'] for _, payload, _ in pending))
            items = []
            for i, (_, payload, system) in enumerate(pending):
                row = dict(payload, id=str(i), 规则编号=systems.index(system))
                row['语境编号'] = contexts.index(row.pop('相邻原文（仅供理解）'))
                items.append(row)
            prompt = json.dumps({'规则': systems, '语境': contexts, '待译段落': items}, ensure_ascii=False)
            rows = {}
            if len(prompt) <= 36000:
                check_cancel(cancel)
                request = RequestActivity(client, lambda msg: tracker.update(pending[0][0][0].id, msg))
                try:
                    answer = request.chat_json(prompt, system='每个段落独立翻译，规则编号和语境编号均从0开始。'
                        '结合各自上下文选词，保留每段边界，严禁合并或交换。只返回 '
                        '{"items":[{"id":"原编号","translation":"该段完整译文"}]}。每个编号只出现一次。',
                        max_tokens=8000)
                    rows = indexed_rows(answer, range(len(items)))
                except (LLMResponseInvalid, LLMTruncated, ValueError):
                    pass
                except LLMUnavailable as error:
                    results.extend((item, None, [], error) for item, _, _ in pending)
                    pending.clear()
                    size = 0
                    return
            for i, (item, _, _) in enumerate(pending):
                results.append(compute(item, batch_target=rows.get(i, {}).get('translation')))
        pending.clear()
        size = 0

    for item in page:
        check_cancel(cancel)
        segment, members, groups = item
        source = segment.text
        if (len(members) != 1 or not groups or len(source) > 600 or
                any(c in source for c in '\r\n\v') or command_literal(source) or
                not text.CHINESE.search(text.prose(source))):
            flush()
            results.append(compute(item))
            continue
        sliced = slice_groups(groups, 0, len(source), visual_keys=True)
        if checkpoint and checkpoint.get(translation_key(segment, source, sliced)) is not None:
            flush()
            results.append(compute(item))
            continue
        if len(pending) == MAX_ITEMS or size + len(source) > MAX_CHARACTERS:
            flush()
        payload, system, _, _ = text.translation_request(source, {}, src, dst, context=context(segment, members),
            mode=mode, humanize=text.natural_expression(source), source_scripts=script_positions(sliced), terminology=False)
        pending.append((item, payload, system))
        size += len(source)
    flush()
    return results
