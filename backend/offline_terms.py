"""Source-aligned corrections for offline translation. Never infer a missing word's position."""
import re
from collections import Counter, defaultdict

from .glossary.technical_usage import english_senses, sense_anchors
from .terminology_review import occurrences, target_forms
from .models import Finding
from .text_integrity import CHINESE, IDENTIFIERS
from .translation_policy import removed_product_codes, validate_document_text


_SEPARATORS = re.compile(r'[,，、;；：:/／\r\n\v]')
_SLOT = re.compile(r'\[\s*ITEM_\s*(\d+)\s*\]', re.I)
_LIST_MARKER = re.compile(r'^(?:\([A-Za-z0-9]+\)|[•●▪]|\d+[.)])\s*')


def _standards(glossary, reference, src, dst):
    """A local decision takes precedence over the corresponding reference cell."""
    values = defaultdict(list)
    if {src, dst} == {'zh-CN', 'en-US'}:
        for entry in glossary.entries:
            if src == 'zh-CN':
                values[entry.zh].append((entry.en, entry.variants, entry.priority == 1))
            else:
                values[entry.en].append((entry.zh, [], entry.priority == 1))
    local = set(values)
    for row in reference.get('entries', []):
        terms = row['terms']
        source, target = terms.get(src), terms.get(dst)
        if not source or not target or source in local:
            continue
        info = row.get('maintenance', {}).get(dst, {})
        source_info = row.get('maintenance', {}).get(src, {})
        confirmed = all(not item or item.get('priority') == 1 for item in (source_info,info))
        values[source].append((target, info.get('variants', []), confirmed))
    result = {}
    for source, entries in values.items():
        if not all(confirmed for _, _, confirmed in entries):
            continue
        if len({target.casefold() for target, _, _ in entries}) != 1:
            continue
        result[source] = (entries[0][0], {v.casefold() for _, variants, _ in entries for v in variants})
    return result


def _index(standards, src):
    """Match the longest whole source term first; Latin words need word boundaries."""
    anchors = sorted(standards, key=len, reverse=True)
    if not anchors:
        return None
    patterns = []
    for term in anchors:
        pattern = re.escape(term)
        if src == 'en-US':
            pattern = r'(?<![A-Za-z0-9_])' + pattern + r'(?![A-Za-z0-9_])'
        patterns.append(pattern)
    return re.compile('|'.join(patterns))


def _aligned_fields(source, current, standards):
    """Match an entire label or a delimited field with a shared technical prefix."""
    original = _SEPARATORS.split(source)
    translated = _SEPARATORS.split(current)
    if len(original) != len(translated):
        return
    for part, output in zip(original, translated):
        label, value = part.strip(), _LIST_MARKER.sub('', output.strip())
        if label in standards:
            yield label, value
            continue
        # An unchanged model, unit or identifier can anchor a translated suffix.
        prefix = re.match(r'[A-Za-z0-9.+×*% -]+', label)
        if not prefix:
            continue
        prefix = prefix[0].strip()
        tail = label[len(prefix):].strip()
        if tail not in standards:
            continue
        leading = value[:len(prefix)]
        if leading.casefold().replace('×', 'x') == prefix.casefold().replace('×', 'x'):
            yield tail, value[len(prefix):].strip()


def _slot_edits(source, current, matches, translate):
    """Preserve source positions with numbered slots, independent of the model's wording."""
    parts = []
    start = 0
    for number, match in enumerate(matches, 1):
        parts.append(source[start:match.start()])
        parts.append(f'[ITEM_{number}]')
        start = match.end()
    parts.append(source[start:])
    masked = ''.join(parts)
    if _SLOT.search(source):
        return None
    result = translate(masked)
    if Counter(int(m[1]) for m in _SLOT.finditer(result)) != Counter(range(1, len(matches) + 1)):
        return None
    # Only a stable span between translated context anchors may be edited.
    # A different surrounding translation is never written back to the file.
    boundaries = list(_SLOT.finditer(result))
    candidates = []
    for i, marker in enumerate(boundaries):
        left = result[boundaries[i-1].end() if i else 0:marker.start()].strip()
        right = result[marker.end():boundaries[i+1].start() if i+1 < len(boundaries) else len(result)].strip()
        if (not left and i) or (not right and i+1 < len(boundaries)):
            continue
        before = list(re.finditer(re.escape(left), current, re.I)) if left else []
        after = list(re.finditer(re.escape(right), current, re.I)) if right else []
        if (left and len(before) != 1) or (right and len(after) != 1):
            continue
        start = before[0].end() if left else 0
        end = after[0].start() if right else len(current)
        if end <= start:
            continue
        value = current[start:end].strip()
        if not value or _SEPARATORS.search(value) or current.count(value) != 1:
            continue
        anchor = matches[int(marker[1])-1][0]
        if re.findall(r'\d+', value) != re.findall(r'\d+', anchor):
            continue
        candidates.append((anchor, value))
    return candidates


def _source_matches(index, source, src, defined):
    """An isolated label is strong evidence. Embedded short Chinese words need a technical definition."""
    for match in index.finditer(source):
        anchor = match[0]
        if any(char.isdigit() for char in anchor):
            # Numeric labels are checked by the notation rules, independently of term alignment.
            continue
        if src in ('zh-CN', 'zh-Hant-TW') and CHINESE.search(anchor):
            before = source[match.start()-1:match.start()] if match.start() else ''
            after = source[match.end():match.end()+1]
            if (CHINESE.search(before) or CHINESE.search(after)) and anchor not in defined and len(anchor) < 3:
                continue
        yield match


def paired_terms(segments, sources, glossary, reference, src, dst, existing, translate):
    standards = _standards(glossary, reference, src, dst)
    if dst == 'en-US':
        for sense in english_senses():
            for anchor in sense_anchors(sense):
                standards.pop(anchor, None)
            for use in sense['uses']:
                for anchor in use['anchors']:
                    standards[anchor] = (use['target'], set())
    index = _index(standards, src)
    if index is None:
        return [], []
    occupied = defaultdict(list)
    for finding in existing:
        occupied[finding.segment_id].append(finding)
    defined = {entry.zh for entry in glossary.entries if entry.note or entry.category == 'person'}
    defined.update(row['terms'].get(src) for row in reference.get('entries', []) if row.get('guidance'))
    findings, unresolved = [], []
    for segment in segments:
        source = sources.get(segment.id, '')
        current = segment.text
        if (not source or IDENTIFIERS.search(source)
                or IDENTIFIERS.search(current) or '`' in source or '`' in current):
            continue
        matches = list(_source_matches(index, source, src, defined))
        if not matches:
            continue
        missing = Counter()
        prior = occupied.get(segment.id, [])
        revised = current
        for finding in prior:
            if finding.editable and finding.suggested:
                revised = revised.replace(finding.found_text, finding.suggested)
        for anchor, count in Counter(m[0] for m in matches).items():
            standard, aliases = standards[anchor]
            actual = occurrences(revised, target_forms([standard, *aliases], dst))
            if actual < count:
                missing[anchor] = count - actual
        if not missing:
            continue
        fields = list(_aligned_fields(source, current, standards))
        if not fields:
            try:
                fields = _slot_edits(source, current, matches, translate) or []
            except ValueError:
                fields = []
        used = [m.span() for finding in prior if finding.found_text
                for m in re.finditer(re.escape(finding.found_text), current, re.I)]
        for anchor, found in fields:
            if not missing[anchor] or not found or current.count(found) != 1:
                continue
            start = current.index(found)
            end = start + len(found)
            if any(start < right and end > left for left, right in used):
                continue
            standard, aliases = standards[anchor]
            if (found.casefold() in aliases | {standard.casefold()} or removed_product_codes(found, standard)
                    or re.findall(r'\d+', found) != re.findall(r'\d+', standard)):
                continue
            try:
                validate_document_text(found, standard)
            except ValueError:
                continue
            findings.append(Finding(segment_id=segment.id, file=segment.file, file_path=segment.file_path,
                slide=segment.slide, para=segment.para, source=segment.source, found_text=found,
                suggested=standard, concept_zh=anchor, confidence='high', method='rule', kind='term',
                reason='已按原文对应位置核对本机术语。', context=current, terminology_standard=True))
            used.append((start, end))
            missing[anchor] -= 1
        for anchor, count in missing.items():
            if count:
                unresolved.append({'locator':segment.locator,'slide':segment.slide,'source':anchor,
                                   'standard':standards[anchor][0], 'count':count})
    return findings, unresolved
