"""Per-file Word typography, shared by native Word and reflowed PDF translations."""
from collections import Counter
from contextlib import contextmanager
from contextvars import ContextVar
from functools import lru_cache
from pathlib import Path
import os
import re

from docx.oxml.ns import qn
from .replacer.word_textboxes import _properties, _value, _on
from .replacer.text_runs import editable_paragraph, text_runs

_settings = ContextVar('document_fonts', default=None)
FORMATS = {'.docx', '.pdf'}
LABELS = {'title': '文档标题', 'body': '正文', 'body_bold': '正文加粗', 'table': '表格文字',
          'caption': '图表说明', 'toc': '目录', 'header': '页眉', 'footer': '页脚', 'notes': '脚注与尾注'}
LANGUAGE_SAMPLES = {'zh-CN': '简体中文', 'zh-Hant-TW': '繁體中文', 'ja-JP': '日本語かなカナ',
                    'ko': '한국어', 'en-US': 'English'}


@contextmanager
def using_fonts(settings):
    token = _settings.set(settings)
    try:
        yield
    finally:
        _settings.reset(token)


def selected_rules(path):
    settings = _settings.get()
    return settings.get(os.path.abspath(path)) if settings else None


@lru_cache(maxsize=5)
def installed_fonts(language):
    """Enumerate actual Windows font families, excluding symbol and vertical aliases."""
    if os.name != 'nt':
        return ()
    import ctypes
    from ctypes import wintypes
    from .replacer.pptx_layout import Metrics

    class LogFont(ctypes.Structure):
        _fields_ = [('metrics', wintypes.LONG * 5), ('flags', wintypes.BYTE * 8),
                    ('face', wintypes.WCHAR * 32)]

    callback = ctypes.WINFUNCTYPE(ctypes.c_int, ctypes.POINTER(LogFont), ctypes.c_void_p,
                                 wintypes.DWORD, wintypes.LPARAM)
    families = set()

    @callback
    def collect(font, metrics, kind, param):
        name = font.contents.face
        if name and not name.startswith('@') and font.contents.flags[3] != 2:
            families.add(name)
        return 1

    query = LogFont()
    query.flags[3] = 1
    with Metrics() as metrics:
        enum = metrics.gdi.EnumFontFamiliesExW
        enum.argtypes = [wintypes.HDC, ctypes.POINTER(LogFont), callback, wintypes.LPARAM, wintypes.DWORD]
        enum(metrics.dc, ctypes.byref(query), collect, 0, 0)
        sample = LANGUAGE_SAMPLES[language]
        available = []
        for name in sorted(families, key=str.casefold):
            try:
                if metrics.missing_glyphs(name, sample) is False:
                    available.append(name)
            except OSError:
                continue
        return tuple(available)


def _role(props, source, pdf_role):
    if pdf_role:
        return pdf_role
    if source in ('header', 'footer', 'notes'):
        return source
    style = _value(props, 'pStyle', default='').replace(' ', '').casefold()
    if style == 'title':
        return 'title'
    if style == 'caption':
        return 'caption'
    if style.startswith('toc'):
        return 'toc'
    level = _value(props, 'outlineLvl')
    if level is not None and level.isdigit() and int(level) < 9:
        return 'heading' + str(int(level) + 1)
    if re.fullmatch('heading[1-9]', style):
        return style
    return 'table' if source == 'table' else 'body'


def pdf_roles(reader, blocks_by_page):
    """Use bookmark levels when available and infer the remaining hierarchy from type size."""
    from .pdf_reflow import compact
    bookmarks = {}

    def visit(items, level):
        for item in items:
            if isinstance(item, list):
                visit(item, level + 1)
            else:
                page = reader.get_destination_page_number(item)
                if page is not None and page >= 0:
                    bookmarks[page, compact(item.title)] = min(level, 9)

    try:
        visit(reader.outline, 1)
    except (AttributeError, KeyError, TypeError, ValueError):
        bookmarks.clear()
    headings = [(page, block) for page, blocks in enumerate(blocks_by_page)
                for block in blocks if block.kind == 'heading']
    sizes = sorted({round(block.size) for _, block in headings if block.size > 0}, reverse=True)
    explicit = {round(block.size): bookmarks[page, compact(block.text)] for page, block in headings
                if (page, compact(block.text)) in bookmarks}
    level = 0
    levels = {}
    for size in sizes:
        if explicit and size > max(explicit):
            levels[size] = 'title'
        else:
            level = explicit.get(size, level + 1)
            levels[size] = 'heading' + str(min(level, 9))
    roles = {}
    for page, block in headings:
        key = (page, compact(block.text))
        if key in bookmarks:
            roles[key] = 'heading' + str(bookmarks[key])
        else:
            roles[key] = levels.get(round(block.size), 'heading1')
    return roles


def runs_by_role(document, paragraphs, selected=None):
    """Classify inherited paragraph and run styles without exposing the source text."""
    native = getattr(document, 'document', document)
    pdf_roles = getattr(document, '_star_font_roles', {})
    styles = {s.get(qn('w:styleId')):s for s in native.styles.element.findall(qn('w:style'))}
    for locator, paragraph, source, *_ in paragraphs:
        if selected is not None and locator not in selected:
            continue
        if source == 'comments' or getattr(paragraph, 'not_editable_reason', ''):
            continue
        node = getattr(paragraph, '_p', None)
        if node is None or node.tag != qn('w:p') or not editable_paragraph(paragraph):
            continue
        for run in text_runs(paragraph):
            if not run.text.strip():
                continue
            pp, rp = _properties(native, node, run._r, styles)
            role = _role(pp, source, pdf_roles.get(locator))
            if role == 'body' and _on(rp, 'b'):
                role = 'body_bold'
            yield role, run


def scan(paths, language):
    from .extract.office import open_office
    from .document_input import validate_document_input
    if not isinstance(language, str) or language not in LANGUAGE_SAMPLES or not isinstance(paths, list) or not 1 <= len(paths) <= 100:
        raise ValueError('请选择有效的文档和目标语言。')
    files = []
    for path in paths:
        if not isinstance(path, str) or Path(path).suffix.lower() not in FORMATS:
            continue
        validate_document_input(path)
        document, paragraphs, _ = open_office(path, font_scan=True)
        counts = Counter(role for role, _ in runs_by_role(document, paragraphs))
        roles = []
        for role in ['title', *(f'heading{i}' for i in range(1, 10)), *list(LABELS)[1:]]:
            if counts[role]:
                label = LABELS.get(role) or f'{role[-1]} 级标题'
                roles.append({'id': role, 'label': label, 'count': counts[role]})
        files.append({'path': path, 'pdf': Path(path).suffix.lower() == '.pdf', 'roles': roles})
    return {'files': files, 'fonts': installed_fonts(language)}


def validate(settings, paths, language):
    if not isinstance(settings, dict):
        raise ValueError('译文字体设置格式不正确。')
    active = {}
    available = None
    for path, roles in settings.items():
        if path not in paths or Path(path).suffix.lower() not in FORMATS or not isinstance(roles, dict):
            raise ValueError('字体设置与本次文件不匹配。')
        for role, rule in roles.items():
            if role not in LABELS and not re.fullmatch('heading[1-9]', role):
                raise ValueError('未识别的文字类型。')
            if not isinstance(rule, dict) or rule.get('weight', '') not in ('', 'bold', 'normal'):
                raise ValueError('字体粗细选项无效。')
            family = rule.get('family', '')
            if family and available is None:
                available = set(installed_fonts(language))
            if not isinstance(family, str) or family and family not in available:
                raise ValueError('所选字体不可用，请重新选择。')
            if family or rule.get('weight'):
                active.setdefault(os.path.abspath(path), {})[role] = rule
    return active


def apply(path, document, changed):
    selected = selected_rules(path)
    if not selected or Path(path).suffix.lower() not in FORMATS:
        return
    paragraphs = document.paragraphs if Path(path).suffix.lower() == '.pdf' else document._star_word_layout_paragraphs
    for role, run in runs_by_role(document, paragraphs, set(changed)):
        rule = selected.get(role)
        if not rule:
            continue
        props = run._r.get_or_add_rPr()
        family = rule.get('family')
        if family:
            fonts = props.get_or_add_rFonts()
            for name in ('asciiTheme', 'hAnsiTheme', 'eastAsiaTheme', 'cstheme'):
                fonts.attrib.pop(qn('w:' + name), None)
            for name in ('ascii', 'hAnsi', 'eastAsia', 'cs'):
                fonts.set(qn('w:' + name), family)
        if rule.get('weight'):
            run.font.bold = rule['weight'] == 'bold'
