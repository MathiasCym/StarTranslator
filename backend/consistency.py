"""Document-scoped translation reuse and advisory consistency checks; no model calls."""
import re
import unicodedata
from collections import Counter, defaultdict
from concurrent.futures import Future, TimeoutError
from dataclasses import replace
from threading import Lock
from .models import Finding
from .document_context import DocumentContext
from .matcher.retriever import _form_pattern
from .translation_policy import validate_document_text
from .glossary.technical_usage import english_senses, sense_anchors, sense_uses

from .text_integrity import CHINESE
WORDS = re.compile(r'[A-Za-z0-9]+')
SHORT_LABEL = re.compile(r'[A-Za-z]+(?:[ -][A-Za-z]+){0,3}')
PERIOD_TITLE = re.compile(r'(?<![A-Za-z0-9])(?P<period>H[12]|[12]H|(?:first|second)[\s-]+half(?:\s+of\s+(?:the\s+)?year)?)\s+(?P<noun>strateg(?:y|ies)|plans?|outlook|review|summary|results?|performance|priorities|objectives?|goals?)(?![A-Za-z0-9])', re.I)


def signature(text):
    return tuple(WORDS.findall(unicodedata.normalize('NFKC', text).casefold()))


def ambiguous_sources(glossary):
    values = defaultdict(set)
    for entry in glossary.entries:
        values[entry.zh.strip()].add(signature(entry.en))
    return {zh for zh, forms in values.items() if zh and len(forms) > 1}


def reusable_source(text, ambiguous):
    text = text.strip()
    return bool(text and len(text) <= 300 and
        (len(CHINESE.findall(text)) >= 4 or text in ('上半年', '下半年', '第一季度', '第二季度', '第三季度', '第四季度')) and
        not any(zh in text for zh in ambiguous))


class DocumentTranslationMemory:
    """One request owns a repeated complete phrase; concurrent pages reuse its text.

    Only single-style phrases are reused. Run IDs and styles remain owned by the
    receiving paragraph; ambiguous short words and different counted objects
    never share a key. Failed requests are not kept as accepted translations.
    """
    def __init__(self, segments, glossary):
        self.context = DocumentContext(segments)
        self.ambiguous = ambiguous_sources(glossary)
        self.counts = Counter(self.key(seg, piece) for seg in segments if seg.editable
            for piece in re.split(r'[\v\n]', seg.text) if reusable_source(piece, self.ambiguous))
        self.lock, self.values = Lock(), {}

    def key(self, segment, piece):
        noun = self.context.object_name(segment)
        # An unresolved counted object must stay local rather than borrowing a
        # screen/cabinet translation from another page.
        scope = segment.locator if '块' in piece and not noun else noun
        return (segment.file_path or segment.file, segment.source, scope, piece.strip())

    def translate(self, segment, piece, groups, operation, check_cancel):
        key = self.key(segment, piece)
        if len(groups) != 1 or not reusable_source(piece, self.ambiguous) or self.counts[key] < 2:
            return operation()
        with self.lock:
            future = self.values.get(key)
            owner = future is None
            if owner: future = self.values[key] = Future()
        if owner:
            try:
                runs, warning = operation()
                future.set_result((''.join(run['text'] for run in runs), warning))
            except BaseException as error:
                future.set_exception(error)
                with self.lock:
                    if self.values.get(key) is future: self.values.pop(key)
                raise
        while True:
            check_cancel()
            try:
                text, warning = future.result(timeout=.1)
                return [{'id': groups[0]['id'], 'text': text}], warning
            except TimeoutError:
                if future.done(): raise  # A model timeout must not become an endless wait.


def _source_map(segments, references):
    if references is None: return {}
    if hasattr(references, 'aligned_sources'): return references.aligned_sources(segments)
    if hasattr(references, 'aligned_text'): return {seg.id: references.aligned_text(seg) for seg in segments}
    return {}


def _abbreviation(entry):
    return bool(re.fullmatch(r'[A-Z][A-Z0-9.+-]{1,10}', entry.en) and not re.fullmatch(r'H[12]|Q[1-4]', entry.en))


def _acronym_forms(entry):
    short = signature(entry.en)
    forms = {signature(f) for f in [entry.en, *entry.variants]}
    return forms | {short + form for form in forms} | {form + short for form in forms}


def _safe(source, target):
    if CHINESE.search(target) or not WORDS.search(target): return False
    try: validate_document_text(source, target)
    except ValueError: return False
    return True


def check_consistency(segments, glossary, references=None, aligned_sources=None, *, confirmed_short_only=False):
    sources = aligned_sources if aligned_sources is not None else _source_map(segments, references)
    ambiguous = ambiguous_sources(glossary)
    by_zh = defaultdict(list)
    for entry in glossary.entries: by_zh[entry.zh.strip()].append(entry)
    form_owners = defaultdict(set)
    for entry in glossary.entries:
        for form in [entry.en, *entry.variants]: form_owners[signature(form)].add(entry.zh)
    findings, occupied = [], defaultdict(list)
    original_context = DocumentContext([replace(seg, text=sources.get(seg.id) or seg.text) for seg in segments])

    def add(seg, found, preferred, zh, reason, matches, *, standard=False):
        if signature(found) == signature(preferred): return
        matches = [m for m in matches if not any(m.start() < end and m.end() > start for start, end in occupied[seg.id])]
        if not matches: return
        occupied[seg.id].extend((m.start(), m.end()) for m in matches)
        findings.append(Finding(segment_id=seg.id, file=seg.file, file_path=seg.file_path,
            slide=seg.slide, para=seg.para, source=seg.source, found_text=matches[0].group(), suggested=preferred,
            concept_zh=zh, confidence='medium', method='consistency', kind='consistency',
            reason=reason+'这是全文用语统一建议，不代表原写法一定错误，请确认后应用。',
            editable=seg.editable, not_editable_reason=seg.not_editable_reason,
            context=(('对应原稿：'+sources[seg.id]+'\n') if sources.get(seg.id) else '')+seg.text,
            occurrences=len(matches), terminology_standard=standard))

    # Exact paired glossary terms can be made consistent across the file.
    senses = english_senses()
    contextual = {anchor for entry in senses for anchor in sense_anchors(entry)}
    for seg in segments:
        source = sources.get(seg.id) or ''
        found = seg.text.strip()
        for entry in senses:
            uses = sense_uses(entry,source)
            if len(uses)!=1:
                continue
            preferred, anchor = uses[0]
            alternates = {use['target'] for use in entry['uses']} | set(entry['misspellings'])
            spelling = found.casefold()
            if spelling.removesuffix('s') not in alternates or spelling.removesuffix('s')==preferred or not _safe(source,seg.text):
                continue
            if spelling.endswith('s'):
                preferred += 's'
            preferred = preferred.upper() if found.isupper() else preferred.capitalize() if found.istitle() else preferred
            add(seg,found,preferred,anchor,'原稿明确了术语所指；使用本处词义对应的英文。',
                list(re.finditer(re.escape(found),seg.text)),standard=True)

    short_standards = {zh: next((e.en for e in by_zh[zh] if e.priority == 1 and _safe(zh, e.en)), '')
                       for zh in {source.strip() for source in sources.values() if source}
                       if zh in by_zh and zh not in ambiguous and zh not in contextual and 2 <= len(zh) <= 3
                       and all(CHINESE.fullmatch(char) for char in zh)}
    repeated = defaultdict(list)
    for seg in segments:
        source = sources.get(seg.id, '').strip()
        if source in contextual: continue
        original = replace(seg, text=source)
        noun = original_context.object_name(original)
        if '块' in source and not noun: continue
        short_label = short_standards.get(source) and SHORT_LABEL.fullmatch(seg.text.strip())
        if source in by_zh and (short_label or (not confirmed_short_only and reusable_source(source, ambiguous))) and len(seg.text) <= 900 and _safe(source, seg.text):
            repeated[(seg.file_path or seg.file, seg.source, noun, source)].append(seg)
    for (_, _, _, source), group in repeated.items():
        if len({signature(seg.text) for seg in group}) < 2: continue
        entries = by_zh.get(source, [])
        if any(_abbreviation(e) and all(signature(seg.text) in _acronym_forms(e) for seg in group) for e in entries):
            continue  # First-use expansions and the acronym itself are both legitimate.
        standard = next((e.en for e in entries if e.priority == 1 and _safe(source, e.en)), '')
        short_label = bool(short_standards.get(source))
        if short_label:
            # A repeated label needs an actual use of the confirmed term in this
            # document. A draft's first occurrence alone is no evidence.
            witness = next((seg for seg in group if seg.editable and signature(seg.text) == signature(standard)), None)
            if witness is None:
                continue
            preferred = witness.text.strip()
        else:
            preferred = standard or group[0].text
        where = f'第 {group[0].slide} 页' if group[0].slide else f'段 {group[0].para}'
        for seg in group:
            found = seg.text.strip() if short_label else seg.text
            owners = form_owners.get(signature(found)) if short_label else None
            if owners and source not in owners:
                continue  # A spelling that is a different known term needs contextual review.
            add(seg, found, preferred, source, '同一中文原文出现不同译法；'+('优先采用已确认的词库标准。' if standard else f'参考本文件{where}已经采用的译法。'),
                list(re.finditer(re.escape(found), seg.text)), standard=short_label)

    if confirmed_short_only:
        return findings

    # Index forms by their first token instead of scanning every glossary form for every paragraph.
    indexed = defaultdict(list)
    for index, entry in enumerate(glossary.entries):
        if entry.zh in ambiguous or entry.zh in contextual or _abbreviation(entry) or '块' in entry.zh: continue
        for form in dict.fromkeys([entry.en, *entry.variants]):
            words = WORDS.findall(form.casefold())
            if words and len(form) >= 3 and len(form_owners[signature(form)]) == 1:
                indexed[words[0]].append((index, entry, _form_pattern(form)))
    hits = defaultdict(list)
    for seg in segments:
        source = sources.get(seg.id, '')
        if not source: continue  # Without a paired original, don't guess a technical concept.
        candidates = [value for token in set(WORDS.findall(seg.text.casefold())) for value in indexed.get(token, [])]
        local = defaultdict(list)
        for index, entry, pattern in candidates:
            if entry.zh not in source: continue
            local[index].extend((entry, match) for match in pattern.finditer(seg.text))
        for index, matches in local.items():
            accepted, spans = [], []
            for entry, match in sorted(matches, key=lambda value: -(value[1].end()-value[1].start())):
                if any(match.start() < end and match.end() > start for start, end in spans): continue
                spans.append((match.start(), match.end()))
                accepted.append((entry, match))
            by_form = defaultdict(list)
            for entry, match in accepted: by_form[signature(match.group())].append(match)
            for matches in by_form.values():
                hits[(seg.file_path or seg.file, index)].append((seg, entry, matches))
    for values in hits.values():
        forms = {signature(matches[0].group()) for _, _, matches in values}
        if len(forms) < 2 or len({seg.id for seg, _, _ in values}) < 2: continue
        entry = values[0][1]
        preferred = entry.en if entry.priority == 1 else values[0][2][0].group()
        for seg, _, matches in values:
            if not _safe(entry.zh, preferred): continue
            add(seg, matches[0].group(), preferred, entry.zh, '对应同一中文术语的已认可写法在本文件中混用；建议统一。', matches)

    # Business-period titles provide a narrow, explicit equivalence even without a Chinese reference.
    periods = defaultdict(list)
    for seg in segments:
        for match in PERIOD_TITLE.finditer(seg.text):
            if any(match.start() < end and match.end() > start for start, end in occupied[seg.id]): continue
            label = match['period'].casefold()
            half = 1 if label in ('h1', '1h') or label.startswith('first') else 2
            periods[(seg.file_path or seg.file, half, match['noun'].casefold())].append((seg, match))
    for (_, half, _), values in periods.items():
        if len({signature(match.group()) for _, match in values}) < 2: continue
        preferred = values[0][1].group()
        for seg, match in values:
            add(seg, match.group(), preferred, '上半年' if half == 1 else '下半年',
                '同一时期和业务标题混用了时间简称与完整写法；建议沿用本文件首先采用的写法。', [match])
    return findings
