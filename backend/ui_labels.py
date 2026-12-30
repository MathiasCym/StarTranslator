"""Match complete interface names across document runs and embedded screenshots."""
from collections import defaultdict
import json
from pathlib import Path

from .models import Finding
from .terminology_review import normal
from .text_integrity import IDENTIFIERS, command_literal
from .glossary import store


def key(value):
    return normal(' '.join(value.split()))


def standards(glossary, reference, source, target, *, aliases=None):
    """Only a unique, confirmed whole label can override a translation."""
    from .offline_terms import _standards
    choices = defaultdict(set)
    for name, (value, variants) in _standards(glossary, reference, source, target).items():
        choices[key(name)].add(value)
        if aliases is not None:
            aliases[key(name)].update(key(v) for v in variants)
    return {name: next(iter(values)) for name, values in choices.items() if len(values) == 1}


def bold_names(paragraph):
    from .replacer.text_runs import text_runs
    names = []
    run_text = ''
    for run in text_runs(paragraph):
        if getattr(getattr(run, 'font', None), 'bold', False):
            run_text += run.text
        elif run_text:
            if run_text.strip():
                names.append(run_text.strip())
            run_text = ''
    if run_text.strip():
        names.append(run_text.strip())
    return names


def memory_path(origin, src, dst):
    from .checkpoints import digest
    scope = digest([str(store.active_path()), store.fingerprint(origin), src, dst])
    return store.data_dir() / 'ui-labels' / (scope + '.json')


def remembered(origin, src, dst):
    if not origin or Path(origin).suffix.lower() not in ('.docx', '.pptx'):
        return {}
    try:
        values = json.loads(memory_path(origin, src, dst).read_text('utf-8'))
        return {k:v for k,v in values.items() if isinstance(v,str) and v.strip()} if isinstance(values,dict) else {}
    except (OSError, ValueError):
        return {}


def resolve_names(origin, src, dst, candidates, client, cancel):
    """Keep a model-confirmed UI name local to this source and language pair."""
    from .llm.client import LLMUnavailable
    from .translation import check_cancel
    from .translation_policy import validate_document_text, removed_product_codes
    known = remembered(origin, src, dst)
    pending = {name:examples for name,examples in candidates.items() if name not in known}
    if not pending or client is None:
        return known
    check_cancel(cancel)
    try:
        answer = client.chat_json(json.dumps({'源语言':src, '目标语言':dst, '待确认界面名称':pending},
            ensure_ascii=False), system='只确认原文中的完整软件功能名、菜单名和按钮名。先根据上下文判断是否确实是界面名称。'
            '只返回可以确定的名称，普通加粗强调、标题、品牌、型号、缩写和无法确定的用法跳过。'
            '同一功能在正文和截图使用同一简洁译名。保留原有名称键，返回 {"labels":{"名称键":"完整界面译名"}}。',
            max_tokens=1800)
    except LLMUnavailable:
        return known
    check_cancel(cancel)
    values = answer.get('labels') if isinstance(answer,dict) else None
    if not isinstance(values,dict):
        return known
    added = {}
    for name, value in values.items():
        if name not in pending or not isinstance(value,str) or not value.strip() or len(value)>80:
            continue
        original = pending[name][0]['原名']
        try:
            validate_document_text(original, value, preserve_paragraph=True)
        except ValueError:
            continue
        if not removed_product_codes(original, value):
            added[name] = value.strip()
    if not added:
        return known
    try:
        path = memory_path(origin, src, dst)
        path.parent.mkdir(parents=True, exist_ok=True)
        with store.edit_lock(path):
            known = {**added, **remembered(origin, src, dst)}
            store.atomic_json(path, known)
    except (OSError, store.Conflict):
        return {**added, **known}
    return known


def document_labels(segments, sources, origin, glossary, reference, src, dst, client=None, cancel=None):
    """Use the same aligned source occurrence, even if a verb also appears nearby."""
    if not origin or not sources or Path(origin).suffix.lower() not in ('.docx', '.pptx') or not Path(origin).is_file():
        return []
    if any(not Path(seg.file_path).is_file() for seg in segments):
        return []
    from .extract.office import open_office
    aliases = defaultdict(set)
    labels = standards(glossary, reference, src, dst, aliases=aliases)
    try:
        original = {loc: p for loc, p, *_ in open_office(origin)[1]}
        drafts = {path: {loc: p for loc, p, *_ in open_office(path)[1]}
                  for path in {seg.file_path for seg in segments}}
    except (OSError, ValueError):
        return []
    pairs = []
    candidates = defaultdict(list)
    for seg in segments:
        source = sources.get(seg.id)
        before = original.get(seg.locator)
        after = drafts[seg.file_path].get(seg.locator)
        if not seg.editable or not before or not after or source != before.text or after.text != seg.text:
            continue
        names = bold_names(before)
        targets = bold_names(after)
        if len(names) != len(targets):
            continue
        for name, current in zip(names, targets):
            if seg.text.count(current) != 1 or IDENTIFIERS.search(name) or command_literal(name):
                continue
            pairs.append((seg,name,current))
            if key(name) in labels or len(name)>48 or name==source.strip() or name.isupper():
                continue
            if len(candidates[key(name)])<2:
                candidates[key(name)].append({'原名':name,'原文':source[:240],'译名':current})
    # A confirmed inline label supplies evidence that the document describes
    # an interface. A standalone heading alone cannot establish that context.
    if candidates and (any(len({item['原文'] for item in items})>1 for items in candidates.values()) or
                       any(key(name) in labels and name != sources[seg.id].strip() for seg,name,_ in pairs)):
        memory = resolve_names(origin, src, dst, candidates, client, cancel)
    else:
        memory = {}
    findings = []
    for seg, name, current in pairs:
        standard = labels.get(key(name)) or memory.get(key(name))
        if not standard or current == standard:
            continue
        if key(name) in labels and key(name) != key(current) and key(current) not in aliases[key(name)]:
            continue
        findings.append(Finding(segment_id=seg.id, file=seg.file, file_path=seg.file_path,
            slide=seg.slide, para=seg.para, source=seg.source, context=seg.text,
            found_text=current, suggested=standard, concept_zh=name, kind='term',
            method='llm', terminology_standard=True, reason='原稿与译稿的加粗名称对应，按已确认的完整术语统一。'))
    return findings
