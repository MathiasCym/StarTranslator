"""Protect standalone technical fields while keeping surrounding prose editable."""
import re
import unicodedata
from collections import Counter

PART=r'\d+(?:\.\d+)?[ \t]*-?[ \t]*bits?'
FIELD=re.compile(r'\s*'+PART+r'(?:\s*[/／,，;；]\s*'+PART+r')*\s*',re.I)
TOKEN=re.compile(r'(\d+(?:\.\d+)?)[ \t]*-?[ \t]*bits?',re.I)
PPT_UNIT=r'(?:bits?|[kmg]?hz)'
PPT_VALUE=rf'(?:[≈~≥≤<>]?\s*\d+(?:[.,]\d+)*\+?[ \t]*-?[ \t]*)?{PPT_UNIT}\+?'
PPT_FIELD=re.compile(rf'\s*{PPT_VALUE}(?:\s*[/／,，;；]\s*{PPT_VALUE})*\s*',re.I)
_MODEL_SEPARATOR = re.compile(r'\s*[/,、;|\r\n\v]+\s*')
_MODEL_TOKEN = re.compile(r'(?:[A-Z]{1,8}\d[A-Z0-9]*(?:[.-][A-Z0-9]+)*|\d+[A-Z]{1,4}|[A-Z]{2,6})')
INSTRUCTION=('参数表、公式中的 8bit、10bit / 12bit 等数值单位保留拉丁 bit（英文修饰语可为 8-bit），'
    '不能局部改成ビット、비트、位元。正文术语和解释正常翻译；bit/s、型号、代码及每通道/每像素的区别保持原样。')

def is_field(value):
    return isinstance(value,str) and FIELD.fullmatch(value) is not None

def is_model_list(value):
    """Recognize model series and spec lists, including decimal pixel pitches."""
    if not isinstance(value, str):
        return False
    value = unicodedata.normalize('NFKC', value.strip())
    tokens = _MODEL_SEPARATOR.split(value)
    if len(tokens) < 2 or not all(_MODEL_TOKEN.fullmatch(token) for token in tokens):
        return False
    # A separate single acronym can be an explanatory label, e.g. “; HDR”.
    if any(any(c.isdigit() for c in token) for token in tokens):
        return all(_MODEL_SEPARATOR.search(group) or any(c.isdigit() for c in group)
                   for group in value.split(';'))
    # Plain uppercase words are not sufficient evidence. Letter-only model
    # series share prefixes, e.g. CVHA/CVCA and LASA/LASB.
    return (all(3 <= len(t) <= 4 for t in tokens) and len(set(tokens)) > 1
            and len({t[:2] for t in tokens}) < len(tokens)
            and all(_MODEL_SEPARATOR.search(group) for group in value.split(';')))


def is_pptx_field(value):
    """Fixed unit labels and parameter cells; never match surrounding prose."""
    return PPT_FIELD.fullmatch(value) is not None or is_model_list(value)

def is_fixed_pptx_parameter(segment):
    if segment.file_path.lower().endswith('.pptx'):
        return is_pptx_field(segment.text)
    return is_model_list(segment.text)


def preserved_fields(items, segments):
    """Only clear a stale pending marker with matching source and saved text at the same locator."""
    actual = {s.locator: s for s in segments if s.editable}
    counts = Counter(item.get('locator') for item in items)
    locations = set()
    for item in items:
        if item.get('image') or item.get('partial_translation') or item.get('unresolved_fragments'):
            continue
        segment = actual.get(item.get('locator'))
        if (segment is not None and counts[segment.locator] == 1
                and segment.text == item.get('source_text') == item.get('translation')
                and is_fixed_pptx_parameter(segment)):
            locations.add(segment.locator)
    return locations

def validate(source,target):
    if not is_field(source):return
    if not is_field(target) or TOKEN.findall(source)!=TOKEN.findall(target):
        raise ValueError('位深参数字段应保留原数值和拉丁 bit 单位；不能部分改成其他语种或改为 byte。')
