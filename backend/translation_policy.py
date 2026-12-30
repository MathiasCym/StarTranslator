"""Protect document literals, notation and paragraph structure during writeback."""
import re
from collections import Counter
from .text_integrity import command_literal, prose, validate_identifiers


PRODUCT_REFERENCE_INSTRUCTION = (
    '逐处保留原文明确写出的产品型号。原文只写型号时保留型号，'
    '不要根据邻段、术语表或设备组合猜测它代表哪类设备，也不要把重复出现的型号替换成设备类别。'
    '同一品牌在全文采用一致的目标语写法。中文品牌名随目标语使用简体或繁体，'
    '不要以专名为由还原源文字形。保留品牌的拉丁字母大小写。'
)
PARAGRAPH_INSTRUCTION = (
    '只翻译当前待译片段，邻段和参考资料只用来理解。'
    '不把其他段落的文字写进当前片段，也不新增原文没有的换行。'
) + PRODUCT_REFERENCE_INSTRUCTION
_LINE_BREAK = re.compile(r'\r\n|[\r\n\v]')
# Letter-number-letter labels are clear identifier literals, unlike versions,
# dimensions, rates and other quantities with a unit attached.
_PRODUCT_CODE = re.compile(r'(?<![A-Za-z0-9])([A-Z]+[0-9]+[A-Z][A-Z0-9]*)(?:s)?(?![A-Za-z0-9])')


def removed_product_codes(before, after):
    """Find definite product-code losses in a proofreading replacement."""
    expected = Counter(_PRODUCT_CODE.findall(prose(before)))
    edited = prose(after)
    return [code for code, count in expected.items() if
            len(re.findall(r'(?<![A-Za-z0-9])'+re.escape(code)+r's?(?![A-Za-z0-9])', edited, re.I)) < count]


def expands_product_code(before, after):
    """A suggestion targeting only a code cannot attach an inferred label."""
    return _PRODUCT_CODE.fullmatch(before.strip()) is not None and _PRODUCT_CODE.fullmatch(after.strip().upper()) is None


class ParagraphBoundaryError(ValueError):
    message = '译文新增了原文没有的换行，需只按当前原文重译这一段。'

    def __init__(self):
        super().__init__(self.message)


def validate_paragraph_boundaries(source, target):
    if len(_LINE_BREAK.findall(target.strip())) > len(_LINE_BREAK.findall(source.strip())):
        raise ParagraphBoundaryError()


def validate_document_text(source, target, *, preserve_paragraph=False):
    from .parameter_notation import validate
    from .text_languages import INLINE_CODE
    if not isinstance(target,str) or not target.strip():
        raise ValueError('模型未返回有效译文。')
    if preserve_paragraph:
        validate_paragraph_boundaries(source,target)
    if ('```' in target and '```' not in source) or '\0' in target:
        raise ValueError('译文包含无法直接写入的包装或控制字符。')
    validate_identifiers(source,target)
    if command_literal(source) and source.strip()!=target.strip():
        raise ValueError('命令和搜索表达式必须原样保留。')
    if Counter(m[0] for m in INLINE_CODE.finditer(source)) != Counter(m[0] for m in INLINE_CODE.finditer(target)):
        raise ValueError('译文改变了行内代码，代码必须原样保留。')
    validate(source,target)
