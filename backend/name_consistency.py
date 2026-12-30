"""Keep translated names in the requested script and preserve explicit brand casing."""
import re

from .text_integrity import CHINESE, IDENTIFIERS, command_literal


_BRAND = re.compile(r'(?<![A-Za-z0-9_])[A-Za-z]+(?![A-Za-z0-9_])')
_LITERAL = re.compile(r'(?i:' + IDENTIFIERS.pattern + r')|`+[^\r\n`]+`+')
_SCRIPT = {'zh-CN': 't2s', 'zh-Hant-TW': 's2t'}


def brand_spellings(sources):
    """Only use explicit mixed-case names, never infer a brand from an ordinary word."""
    forms = {}
    for source in sources:
        for word in _BRAND.findall(_LITERAL.sub(' ', source)):
            forms.setdefault(word.lower(), set()).add(word)
    return {word.lower(): word for values in forms.values() if len(values) == 1
            for word in values if re.search('[a-z][A-Z]', word)}


def canonical_text(value, target, brands=None):
    if command_literal(value):
        return value
    if target in _SCRIPT and CHINESE.search(value):
        from .offline_translation import _convert_chinese
        value = _convert_chinese(value, _SCRIPT[target])
    if not brands:
        return value

    def restore(chunk):
        return _BRAND.sub(lambda match: brands.get(match[0].lower(), match[0]), chunk)

    parts = []
    start = 0
    for literal in _LITERAL.finditer(value):
        parts.extend((restore(value[start:literal.start()]), literal[0]))
        start = literal.end()
    return ''.join(parts) + restore(value[start:])


def normalize_document(paragraphs, locations, target, sources):
    """Change only the affected glyphs, retaining native breaks and run formatting."""
    from .replacer.run_utils import replace_spans, styled_edits
    from .replacer.text_runs import editable_paragraph, text_runs

    brands = brand_spellings(sources)
    corrected = []
    for locator in dict.fromkeys(locations):
        paragraph = paragraphs.get(locator)
        if paragraph is None:
            continue
        before = paragraph.text
        after = canonical_text(before, target, brands)
        if before != after and editable_paragraph(paragraph):
            replace_spans(text_runs(paragraph), styled_edits(before, after))
            corrected.append(locator)
    return corrected
