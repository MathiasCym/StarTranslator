"""Fixed-page PDF adapter. Translation uses the common text-run API; PDFium owns the page objects."""
from collections import defaultdict
from contextlib import contextmanager
from contextvars import ContextVar
from ctypes import byref, c_float, c_long, c_uint, c_ubyte, c_ushort
from dataclasses import dataclass
from pathlib import Path
from threading import RLock
import os
import re
import unicodedata
from functools import lru_cache

from .document_languages import pair
from .pdf_reflow import LIST_ITEM, SENTENCE_END, join_lines

_scope = ContextVar('direct_pdf', default=None)
_legacy_image_review = ContextVar('legacy_image_review', default=True)
_lock = RLock()
_TAG = b'StarRegion'
# A slash-separated sequence of values is one fixed field, even if it wraps onto another line.
_SERIES = re.compile(r'(?<![A-Za-z0-9.])\d+(?:\.\d+)?(?:\s*/\s*\d+(?:\.\d+)?){2,}(?:[A-Za-z%]+)?(?![A-Za-z0-9])')
_VALUE = re.compile(r'\d+(?:[.,]\d+)?')


@contextmanager
def pdf_output(data):
    inputs = {os.path.abspath(p) for p in data.get('direct_pdf', ())}
    image_token = _legacy_image_review.set('include_images' not in data)
    token = _scope.set((inputs, pair(data.get('direction', 'zh-en'))[1], {}) if inputs else None)
    try:
        yield
    finally:
        _legacy_image_review.reset(image_token)
        _scope.reset(token)


def legacy_image_review():
    return _legacy_image_review.get()


def selected(path):
    scope = _scope.get()
    return bool(scope and os.path.abspath(path) in scope[0])


def track_output(path):
    scope = _scope.get()
    if scope and Path(path).suffix.lower() == '.pdf':
        scope[0].add(os.path.abspath(path))


@dataclass
class Span:
    index: int
    text: str
    left: float
    right: float
    baseline: float
    size: float
    color: tuple
    bold: bool
    tag: int | None


def _tag(raw, obj):
    for index in range(raw.FPDFPageObj_CountMarks(obj)):
        mark = raw.FPDFPageObj_GetMark(obj, index)
        value = c_long()
        if raw.FPDFPageObjMark_GetParamIntValue(mark, _TAG, byref(value)):
            return value.value
    return None


def _mark(raw, pdf, obj, number):
    mark = raw.FPDFPageObj_AddMark(obj, b'StarTranslator')
    if not mark or not raw.FPDFPageObjMark_SetIntParam(pdf, obj, mark, _TAG, number):
        raise ValueError('无法保存 PDF 文字区域标识。')


def _spans(page, raw):
    text = page.get_textpage()
    spans = []
    try:
        objects = list(page.get_objects(filter=[raw.FPDF_PAGEOBJ_TEXT], textpage=text))
        for index, obj in enumerate(objects):
            value = obj.extract()
            if not value.strip():
                continue
            x, _, right, _ = obj.get_bounds()
            matrix = obj.get_matrix()
            color = [c_uint() for _ in range(4)]
            raw.FPDFPageObj_GetFillColor(obj, *(byref(c) for c in color))
            size = obj.get_font_size() * abs(matrix.d)
            tag = _tag(raw, obj)
            if tag is not None:
                # PDFium recovers Unicode through the embedded font's glyph map.
                # A shared glyph may resolve to a canonically equivalent code point.
                value = unicodedata.normalize('NFC', value.replace('\xa0', ' ').replace('\xad', '-'))
            spans.append(Span(index, value, min(x, matrix.e), right, matrix.f, size, tuple(c.value for c in color),
                              obj.get_font().get_weight() >= 600, tag))
    finally:
        text.close()
    return spans, objects


def _rules(page, raw):
    return [obj.get_bounds() for obj in page.get_objects(filter=[raw.FPDF_PAGEOBJ_PATH])
            if obj.level == 0]


def _images(page, raw):
    return [obj.get_bounds() for obj in page.get_objects(filter=[raw.FPDF_PAGEOBJ_IMAGE])
            if obj.level == 0]


def _regions(spans, rules=(), images=()):
    if any(s.tag is not None for s in spans):
        grouped = defaultdict(list)
        for s in spans:
            if s.tag is not None:
                grouped[s.tag].append(s)
        # Some PDF editors insert new objects without the original region marks.
        fresh = [s for s in spans if s.tag is None]
        if fresh:
            start = max(grouped) + 1
            grouped.update((start + n, group) for n, group in _regions(fresh, rules, images))
        return sorted(grouped.items())
    lines = []
    for span in sorted(spans, key=lambda s: (-s.baseline, s.left)):
        if lines and abs(span.baseline - lines[-1][0].baseline) < min(span.size, lines[-1][0].size) * .32:
            lines[-1].append(span)
        else:
            lines.append([span])
    groups = []
    for line in lines:
        current = []
        for span in sorted(line, key=lambda s: s.left):
            if current and _separate(current[-1], span, rules, images):
                groups.append(current)
                current = []
            current.append(span)
        if current:
            groups.append(current)
    return list(enumerate(_paragraphs(groups, rules)))


def _separate(left, right, rules, images=()):
    if any(unicodedata.category(c) == 'Co' for c in left.text + right.text):
        return True
    gap = right.left - left.right
    size = max(left.size, right.size)
    if gap > size:
        return True
    if gap > 0 and any(x < right.left and end > left.right and low <= left.baseline + size * .3 <= high
                       for x, low, end, high in images):
        return True
    if gap > 0 and any(x < right.left and end > left.right and low <= left.baseline + size * .3 <= high
                       and end - x < 2 for x, low, end, high in rules):
        return True
    return False


def _paragraphs(groups, rules):
    """Join physical lines only within the same text column and cell."""
    result = []
    for index, group in enumerate(groups):
        first = group[0]
        if index:
            marker = groups[index - 1][-1]
            if abs(marker.baseline - first.baseline) < first.size * .5 and 0 < first.left - marker.right < first.size * 1.4:
                result.append(group)
                continue
        previous = next((g for g in reversed(result)
                         if abs(g[0].left - first.left) < first.size * .5), None)
        if not previous:
            result.append(group)
            continue
        last = previous[-1]
        gap = last.baseline - first.baseline
        same_style = (last.bold == first.bold and last.color == first.color and
                      abs(last.size - first.size) < first.size * .08)
        if not same_style or not first.size * .85 < gap < first.size * 1.95:
            result.append(group)
            continue
        if any(left <= first.left <= right and first.baseline < top < last.baseline and top - bottom < 2
               for left, bottom, right, top in rules):
            result.append(group)
            continue
        if SENTENCE_END.search(last.text.rstrip()) or LIST_ITEM.match(first.text.lstrip()):
            result.append(group)
            continue
        previous.extend(group)
    return result


def _text(group):
    value = ''
    previous = None
    for s in group:
        if previous and s.baseline < previous.baseline - .5 * s.size:
            if value.endswith('/') or s.text.startswith('/'):
                value = value.rstrip() + s.text.lstrip()
            else:
                value = join_lines(value.rstrip(), s.text.lstrip())
        else:
            if previous and s.left - previous.right > .22 * s.size and not value.endswith(' ') and not s.text.startswith(' '):
                value += ' '
            value += s.text
        previous = s
    return value.strip()


def translate_fields(source, translate, target_language):
    """Translate prose around fixed lists without passing the numbers through machine translation."""
    parts = []
    start = 0
    for match in _SERIES.finditer(source):
        parts.extend((translate(source[start:match.start()]), match[0]))
        start = match.end()
    parts.append(translate(source[start:]))
    text = ''.join(parts)
    if target_language == 'en-US':
        text = text.replace('。', '.')
    return text


def restore_series(source, target):
    """Keep a structured parameter list intact without rejecting the surrounding translation."""
    matches = list(_SERIES.finditer(source))
    if len(matches) != 1 or matches[0][0] in target:
        return target
    field = matches[0]
    if _VALUE.search(source[:field.start()] + source[field.end():]):
        return target
    numbers = list(_VALUE.finditer(target))
    if len(numbers) < 2 or '/' not in target[numbers[0].start():numbers[-1].end()]:
        return target
    end = numbers[-1].end()
    unit = re.search(r'[A-Za-z%]+$', field[0])
    if unit and target[end:].lower().startswith(unit[0].lower()):
        end += len(unit[0])
    return target[:numbers[0].start()] + field[0] + target[end:]


def _read(path):
    import pypdfium2 as pdfium
    from pypdfium2 import raw
    pages = []
    with _lock, pdfium.PdfDocument(path) as pdf:
        for page in pdf:
            spans, _ = _spans(page, raw)
            pages.append(_regions(spans, _rules(page, raw), _images(page, raw)))
            page.close()
    return pages


def open_direct(path):
    from .formats import TextDocument
    from .extract.common import is_meaningful
    scope = _scope.get()
    key = os.path.abspath(path)
    cache = scope[2]
    if key not in cache:
        cache[key] = _read(path)
    pages = cache[key]
    doc = TextDocument(path)
    doc._star_direct_pdf = True
    doc.note = 'PDF 原页文字已替换，图片与图形保留。图片内文字不参与直译。'
    for page, regions in enumerate(pages, 1):
        if not regions:
            doc.blocked.append((f'pdf/{page}/image', '无文字层', 'image', page, '该页没有可编辑文字层，已保留原页。'))
        for number, group in regions:
            value = _text(group)
            if is_meaningful(value):
                doc.add(f'pdf/{page}/{number}', value, 'text', page)
    if not doc.paragraphs:
        raise ValueError('PDF 没有可读取的文字层，请先识别扫描件。')
    doc._star_pdf_layout_warnings = []
    doc._star_pdf_layout_source = path
    doc.writer = lambda destination, values: _write(path, destination, pages, values, scope,
                                                    doc._star_pdf_layout_warnings, doc._star_pdf_layout_source)
    return doc


@lru_cache(maxsize=20)
def _font_path(language, bold, ascii_only):
    from PIL import ImageFont
    root = Path(os.environ.get('WINDIR', 'C:/Windows')) / 'Fonts'
    choices = {'ja-JP': ('YuGothB.ttc' if bold else 'YuGothR.ttc', 'msgothic.ttc'),
               'ko': ('malgunbd.ttf' if bold else 'malgun.ttf',),
               'zh-CN': ('msyhbd.ttc' if bold else 'msyh.ttc', 'simhei.ttf'),
               'zh-Hant-TW': ('msjhbd.ttc' if bold else 'msjh.ttc', 'msyh.ttc')}
    latin = 'arialbd.ttf' if bold else 'arial.ttf'
    candidates = choices.get(language, ()) if not ascii_only else ()
    for name in (*candidates, latin, 'msyh.ttc', 'NotoSansSC-VF.ttf'):
        path = root / name
        if path.exists():
            return path, ImageFont.truetype(str(path), 100)
    raise ValueError('缺少可用于 PDF 直出的系统字体。')


@dataclass(frozen=True)
class TextArea:
    width: float
    top: float
    bottom: float
    left_slack: float = 0
    right_shift: float = 0

    @property
    def height(self):
        return self.top - self.bottom


def _space(page, regions, group, lines, images=()):
    """Intersect the source line with neighbouring text and the actual cell rules."""
    first = group[0]
    x, y, size = first.left, first.baseline, first.size
    _, page_bottom, page_right, page_top = page.get_bbox()
    limit = page_right - min(30, x)
    left_limit = x
    bottom = min(page_bottom + 12, y - size * .25)
    top = min(page_top, y + size * 1.5)
    for left, low, end, high in lines:
        if low <= y + size * .35 <= high and left > x and end - left < 2:
            limit = min(limit, left - 2)
        if low <= y + size * .35 <= high and end <= x and end - left < 2:
            if x - end <= size:
                left_limit = min(left_limit, end + 2)
        if left <= x <= end and high < y and high - low < 2:
            bottom = max(bottom, high + 1)
        if left <= x <= end and low > y and high - low < 2:
            top = min(top, low - 1)
    last_y = min(s.baseline for s in group)
    # Embedded pictures can occupy the gap between two text runs, including
    # the space between two icons with a punctuation mark in the middle.
    anchor = x
    source_right = max(s.right for s in group)
    for left, low, right, high in images:
        if high <= last_y - size * .25 or low >= y + size:
            continue
        if left > x and left >= source_right - .5:
            limit = min(limit, left - 1)
        elif right <= x + .5:
            anchor = max(anchor, right + 1.5)
            left_limit = max(left_limit, right + 1.5)
    for _, other in regions:
        if other is group:
            continue
        start = other[0]
        if start.left < x and last_y - size * .8 < start.baseline < y + size * .8:
            left_limit = min(anchor, max(left_limit, max(s.right for s in other) + size * .3))
        if start.left > x and last_y - size * .8 < start.baseline < y + size * .8:
            limit = min(limit, start.left - size * .3)
    for _, other in regions:
        start = other[0]
        if start.left >= limit or max(s.right for s in other) <= x:
            continue
        # Adjacent rows share one boundary. Reserving the full gap for both
        # allows two independently wrapped paragraphs to occupy the same line.
        if start.baseline < last_y - size * .8:
            split = (last_y + start.baseline) / 2 + (size + start.size) / 8
            bottom = max(bottom, split + .5)
        elif min(s.baseline for s in other) > y + size * .8:
            last = min(other, key=lambda s: s.baseline)
            split = (last.baseline + y) / 2 + (last.size + size) / 8
            top = min(top, split - .5)
    for left, low, right, high in images:
        if right <= left_limit or left >= limit:
            continue
        if high <= last_y:
            bottom = max(bottom, high + 1)
        elif low >= y + size:
            top = min(top, low - 1)
    if top <= bottom:
        top, bottom = y + size, y - size * .25
    return TextArea(max(1, limit - anchor), top, bottom, anchor - left_limit, anchor - x)


def _layout(path):
    """Measure the source layout, including the original baselines and cell boundaries."""
    import pypdfium2 as pdfium
    from pypdfium2 import raw
    cache = _scope.get()[2]
    key = os.path.abspath(path)
    if key not in cache:
        cache[key] = _read(path)
    pages = cache[key]
    layout = {}
    with _lock, pdfium.PdfDocument(path) as pdf:
        for page_num, regions in enumerate(pages, 1):
            page = pdf[page_num - 1]
            lines = _rules(page, raw)
            images = _images(page, raw)
            for number, group in regions:
                layout[f'pdf/{page_num}/{number}'] = (group, _space(page, regions, group, lines, images))
            page.close()
    return layout


def compression_hints(path, mode):
    if mode != 'compressed' or not selected(path):
        return {}
    return {key: (
        f'\n【PDF 固定文字区域】宽 {area.width:.1f} 磅，高 {area.height:.1f} 磅，原字号 {group[0].size:.1f} 磅。'
        '优先用简洁自然的译法适应该区域，保留全部事实和限定，不添加解释或换行。')
        for key, (group, area) in _layout(path).items()}


def _fit(value, metrics, size, width, height):
    """Prefer wrapping within the cell before reducing type size."""
    length = metrics.getlength(value) / 100
    if length * size <= width and size <= height:
        return size, [value]
    units = re.findall(r'[A-Za-z0-9]+(?:[.\-/,][A-Za-z0-9]+)*|.', value)
    for ratio in (1, .95, .9, .85, .8, .75, .7, .65, .6, .55, .5):
        pt = size * ratio
        capacity = width * 100 / pt
        lines = []
        line = ''
        for word in units:
            if '/' in word and metrics.getlength(word) > capacity:
                pieces = re.findall(r'[^/]+/?', word)
            else:
                pieces = [word]
            for piece in pieces:
                if line.strip() and metrics.getlength(line + piece) > capacity:
                    lines.append(line.rstrip())
                    line = piece.lstrip()
                else:
                    line += piece
        if line:
            lines.append(line.rstrip())
        if (len(lines) - 1) * pt * 1.15 + pt <= height and all(metrics.getlength(s) <= capacity for s in lines):
            return pt, lines
    return min(size, height, width / max(length, .01)), [value]


def _fit_area(value, metrics, size, area):
    """Use the original anchor first, then spare padding inside the same cell."""
    pt, lines = _fit(value, metrics, size, area.width, area.height)
    if pt < size and area.left_slack:
        wider, wrapped = _fit(value, metrics, size, area.width + area.left_slack, area.height)
        if wider > pt:
            needed = max(metrics.getlength(line) for line in wrapped) * wider / 100
            return wider, wrapped, max(0, needed - area.width)
    return pt, lines, 0


def compact_to_fit(document, paragraphs, locations, language, client, cancel, checkpoint=None):
    """Rephrase only text that cannot fit at the original font size."""
    from .llm.client import LLMUnavailable
    from .text_integrity import foreign_script_fragments
    from .translation import check_cancel
    from .translation_policy import removed_product_codes, validate_document_text
    import json

    layout = _layout(document._star_pdf_layout_source)
    for key in dict.fromkeys(locations):
        check_cancel(cancel)
        if key not in layout or key not in paragraphs:
            continue
        group, area = layout[key]
        first = group[0]
        original = _text(group)
        text = paragraphs[key].text
        if not text.strip() or original == text or foreign_script_fragments(text, language):
            continue
        _, metrics = _font_path(language, first.bold, text.isascii())
        size, _, _ = _fit_area(text, metrics, first.size, area)
        if size >= first.size:
            continue
        request = {'原文':original, '已确认译文':text, '目标语言':language,
                   '原字号':round(first.size, 2), '试排字号':round(size, 2),
                   '可用宽度':round(area.width + area.left_slack, 2), '可用高度':round(area.height, 2)}
        identity = ['pdf-copy-fit-v1', key, request]
        candidate = checkpoint.get(identity) if checkpoint else None
        cached = candidate is not None
        if not cached:
            try:
                response = client.chat_json(json.dumps(request, ensure_ascii=False),
                    system='只精简当前译文的措辞，使它尽可能在原字号下排入固定区域。'
                           '保留全部信息、条件、数值、否定、产品名及已校对术语。'
                           '优先删去冗余词或采用同义短语，禁止省略事实、改变指代、增加换行或解释。'
                           '不能进一步精简时保留原译文。只返回 {"translation":"完整译文"}。', max_tokens=1800)
                candidate = response.get('translation') if isinstance(response, dict) else None
            except LLMUnavailable:
                break
        if not isinstance(candidate, str) or not candidate.strip() or candidate.strip() == text.strip():
            continue
        candidate = candidate.strip()
        try:
            validate_document_text(text, candidate, preserve_paragraph=True)
            if removed_product_codes(text, candidate) or sorted(_VALUE.findall(text)) != sorted(_VALUE.findall(candidate)):
                continue
            if foreign_script_fragments(candidate, language):
                continue
            _, new_metrics = _font_path(language, first.bold, candidate.isascii())
            new_size, _, _ = _fit_area(candidate, new_metrics, first.size, area)
            if new_size <= size:
                continue
            if not cached:
                verdict = client.chat_json(json.dumps({**request, '精简稿':candidate}, ensure_ascii=False),
                    system='独立核对精简稿与原文、已确认译文。逐项确认信息、条件、数字、否定、术语和目标语言均保持。'
                           '有任何遗漏、歧义或语义变化返回 false。仅返回 {"equivalent":true或false}。', max_tokens=500)
                if not isinstance(verdict, dict) or verdict.get('equivalent') is not True:
                    continue
                if checkpoint:
                    checkpoint.put(identity, candidate)
            check_cancel(cancel)
            paragraphs[key].text = candidate
        except ValueError:
            continue
        except LLMUnavailable:
            break


def _prepare_text(pdf, raw, group, number, value, space, language, fonts):
    first = group[0]
    path, metrics = _font_path(language, first.bold, value.isascii())
    if path not in fonts:
        data = path.read_bytes()
        font = raw.FPDFText_LoadFont(pdf, (c_ubyte * len(data)).from_buffer_copy(data),
                                     len(data), raw.FPDF_FONT_TRUETYPE, True)
        if not font:
            raise ValueError('无法加载 PDF 字体。')
        fonts[path] = font
    size, lines, shift = _fit_area(value, metrics, first.size, space)
    objects = []
    try:
        for index, line in enumerate(lines):
            obj = raw.FPDFPageObj_CreateTextObj(pdf, fonts[path], size)
            if not obj:
                raise ValueError('无法创建 PDF 文字对象。')
            objects.append(obj)
            text = (line + '\0').encode('utf-16-le')
            if not raw.FPDFText_SetText(obj, (c_ushort * (len(text) // 2)).from_buffer_copy(text)):
                raise ValueError('无法写入 PDF 译文。')
            raw.FPDFPageObj_SetFillColor(obj, *first.color)
            raw.FPDFPageObj_Transform(obj, 1, 0, 0, 1, first.left + space.right_shift - shift,
                                      first.baseline - index * size * 1.15)
            _mark(raw, pdf, obj, number)
        # PDF coordinates anchor text at its baseline. The actual descenders
        # must clear the lower cell rule even when the nominal size fits.
        bounds = []
        for obj in objects:
            left, low, right, high = c_float(), c_float(), c_float(), c_float()
            if not raw.FPDFPageObj_GetBounds(obj, left, low, right, high):
                raise ValueError('无法核对 PDF 文字边界。')
            bounds.append((low.value, high.value))
        bottom = min(low for low, _ in bounds)
        top = max(high for _, high in bounds)
        offset = max(space.bottom - bottom, min(0, space.top - top))
        if offset:
            for obj in objects:
                raw.FPDFPageObj_Transform(obj, 1, 0, 0, 1, 0, offset)
    except (ValueError, OSError):
        for obj in objects:
            raw.FPDFPageObj_Destroy(obj)
        raise
    return size, objects


def _verify_pages(destination, pages, values, warnings):
    """Verify the saved container and region coverage, not the reader's Unicode choices."""
    saved = _read(destination)
    if len(saved) != len(pages):
        raise ValueError('PDF 输出页数与原稿不一致。')
    for index, regions in enumerate(saved, 1):
        present = {number for number, _ in regions}
        for number, _ in pages[index - 1]:
            key = f'pdf/{index}/{number}'
            if key in values and number not in present:
                warnings.append({'slide':index, 'locator':key, 'text':values[key][:100],
                                 'reason':'该区域的文字层未能定位，请在原译对照中查看。'})
    return saved


def _verify_image_clearance(destination, layout, values, warnings):
    """Check the written glyph bounds against pictures that were clear in the source."""
    import pypdfium2 as pdfium
    from pypdfium2 import raw

    with _lock, pdfium.PdfDocument(destination) as pdf:
        for page_num, page in enumerate(pdf, 1):
            images = _images(page, raw)
            if not images:
                page.close()
                continue
            spans, objects = _spans(page, raw)
            checked = set()
            for span in spans:
                key = f'pdf/{page_num}/{span.tag}'
                if key in checked or key not in values or key not in layout:
                    continue
                x, y, right, top = objects[span.index].get_bounds()
                for left, low, end, high in images:
                    if min(right, end) <= max(x, left) or min(top, high) <= max(y, low):
                        continue
                    # A source label printed on a picture is intentional.
                    if any(s.left < end and s.right > left and low < s.baseline + s.size * .7
                           and high > s.baseline for s in layout[key][0]):
                        continue
                    warnings.append({'slide':page_num, 'locator':key, 'text':values[key][:100],
                                     'reason':'译文与图片区域相交，请检查版面。'})
                    checked.add(key)
                    break
            page.close()


def verify_delivery(path, source):
    """Reopen the actual artifact, including a copied or resumed draft."""
    import pypdfium2 as pdfium
    with _lock, pdfium.PdfDocument(path) as output:
        if not len(output):
            raise ValueError('PDF 输出没有有效页面。')
        if source and Path(source).suffix.lower() == '.pdf':
            with pdfium.PdfDocument(source) as original:
                if len(original) != len(output):
                    raise ValueError('PDF 输出页数与原稿不一致。')
        for page in output:
            page.get_bbox()
            page.close()


def _write(path, destination, pages, values, scope, warnings, layout_source):
    import pypdfium2 as pdfium
    from pypdfium2 import raw
    fonts = {}
    warnings.clear()
    layout = _layout(layout_source)
    with _lock, pdfium.PdfDocument(path) as pdf:
        for page_num, regions in enumerate(pages, 1):
            page = pdf[page_num - 1]
            _, objects = _spans(page, raw)
            for number, group in regions:
                key = f'pdf/{page_num}/{number}'
                value = values.get(key)
                replacements = []
                if value and value != _text(group):
                    try:
                        if key not in layout:
                            layout.update(_layout(path))
                        original, space = layout[key]
                        size, replacements = _prepare_text(pdf, raw, original, number, value, space, scope[1], fonts)
                    except (OSError, ValueError) as error:
                        warnings.append({'slide':page_num, 'locator':key, 'text':value[:100],
                                         'reason':f'此处保留原文，写入译文时遇到问题。{error}'})
                if not replacements:
                    for span in group:
                        if span.tag is None:
                            _mark(raw, pdf, objects[span.index], number)
                    continue
                for span in group:
                    obj = objects[span.index]
                    page.remove_obj(obj)
                    obj.close()
                for obj in replacements:
                    raw.FPDFPage_InsertObject(page, obj)
                if size < min(7, original[0].size) or size < original[0].size * .7:
                    warnings.append({'slide':page_num, 'locator':f'pdf/{page_num}/{number}', 'text':value[:100],
                                     'reason':f'原区域空间有限，译文字号为 {size:.1f} 磅，请检查可读性。'})
            page.gen_content()
            page.close()
        pdf.save(destination)
        for font in fonts.values():
            raw.FPDFFont_Close(font)
    scope[2][os.path.abspath(destination)] = _verify_pages(destination, pages, values, warnings)
    _verify_image_clearance(destination, layout, values, warnings)
    track_output(destination)
