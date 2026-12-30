"""Recover PDF text and logical paragraphs for the Word export."""
import re
from collections import defaultdict, deque
from dataclasses import dataclass
from statistics import median
from math import hypot
from .text_integrity import IDENTIFIERS

REFLOW_VERSION = 'logical-paragraphs-1'

def compact(text):
    return re.sub(r'\s+', '', text)


def _spaces(text):
    positions, offset = set(), 0
    for char in text.strip():
        if char.isspace(): positions.add(offset)
        else: offset += 1
    return positions


def restore_spaces(plain, layout):
    """Merge proven word gaps while retaining all source characters and order."""
    candidates = defaultdict(deque)
    for line in layout.splitlines():
        if line.strip(): candidates[compact(line)].append(line)
    lines = []
    for original in plain.splitlines():
        key = compact(original)
        if not key or not candidates[key]:
            lines.append(original.strip()); continue
        positioned = candidates[key].popleft()
        existing, additional = _spaces(original), _spaces(positioned)
        # Neither addresses nor technical IDs may gain character-level gaps.
        protected = set()
        for match in IDENTIFIERS.finditer(original):
            a, b = len(compact(original[:match.start()])), len(compact(original[:match.end()]))
            # A PDF may omit the gap after an email's sentence-ending period,
            # making the regex consume the following sentence as a TLD. Only a
            # gap independently present in positioned extraction can split it.
            if '@' in match[0] and '://' not in match[0]:
                end = re.match(r'(.+?@[A-Za-z0-9.-]+?\.[A-Za-z]{2,12})\.(?=[A-Z])',match[0])
                if end and a+len(compact(end[0])) in additional:
                    b=a+len(compact(end[1]))
            protected.update(range(a+1, b))
        for match in re.finditer(r'[A-Za-z0-9]+(?:[-_/][A-Za-z0-9]+)*', original):
            token = match[0]
            if re.search(r'\d', token) and (token.upper() == token or
                    re.fullmatch(r'\d+(?:K|M|G)?[xX]\d+(?:K|M|G)?', token)):
                a,b=len(compact(original[:match.start()])),len(compact(original[:match.end()]))
                protected.update(range(a+1, b))
        gaps = existing | (additional - protected)
        # The plain extractor can already supply useful spaces absent from layout.
        lines.append(''.join((' ' if i and i in gaps else '')+c for i, c in enumerate(key)))
    return '\n'.join(lines)


def join_link_wraps(text, uris):
    """Only join physical URL wraps when an annotation proves the exact URI."""
    lines = text.splitlines()
    for i, line in enumerate(lines):
        match = re.search(r'https?://\S+$', line)
        if not match: continue
        value = match[0]
        options = [u for u in uris if u.startswith(value) and u != value]
        if not options: continue
        tail = ''
        for j in range(i+1, min(i+5, len(lines))):
            part = lines[j].strip()
            if not part or re.search(r'\s', part): break
            tail += part
            if value+tail in options:
                lines[i] = line+tail
                lines[i+1:j+1] = ['']*(j-i)
                break
            if not any(u.startswith(value+tail) for u in options): break
    return '\n'.join(lines)


@dataclass(frozen=True)
class Block:
    text: str
    kind: str = 'body'
    anchors: tuple = ()
    size: float = 0


FOOTER = re.compile(r'^[-–—]\s*\d+\s*[-–—]$')
TOC = re.compile(r'\.{4,}|…{2,}|·{4,}')
LIST_ITEM = re.compile(r'^(?:\d{1,3}[.)、](?!\d)|[•●▪◦]|[一二三四五六七八九十]+[、.])\s*\S')
SENTENCE_END = re.compile(r'[。！？.!?](?:\[\d+\])*[”」』"\')\]]?$')
CJK = re.compile(r'[\u3400-\u9fff\u3040-\u30ff]')
EAST_ASIAN = re.compile(r'[\u3400-\u9fff\u3040-\u30ff\uac00-\ud7af]')


@dataclass(frozen=True)
class LinePosition:
    x: float
    y: float
    size: float
    bold: bool
    table_row: bool = False


def line_positions(page, text, layout=''):
    """Match original lines to PDF baselines without using geometry to reorder text."""
    fragments = []
    def visit(value, cm, tm, font, size):
        value = compact(value)
        if not value or not font:
            return
        x = tm[4]*cm[0]+tm[5]*cm[2]+cm[4]
        y = tm[4]*cm[1]+tm[5]*cm[3]+cm[5]
        size = abs(size)*hypot(tm[0]*cm[0]+tm[1]*cm[2], tm[0]*cm[1]+tm[1]*cm[3])
        bold = bool(re.search(r'bold|black|demi|heavy', str(font.get('/BaseFont','')), re.I))
        if fragments and abs(fragments[-1][1].y-y)<1 and x>=fragments[-1][1].x:
            words, previous = fragments[-1]
            fragments[-1] = (words+value, LinePosition(previous.x, previous.y, max(previous.size,size), previous.bold and bold))
        else:
            fragments.append((value, LinePosition(x,y,size,bold)))
    try:
        page.extract_text(visitor_text=visit)
    except Exception:
        return [None]*len(text.splitlines())
    candidates = defaultdict(deque)
    for value, position in fragments:
        candidates[value].append(position)
    # Multiple large, internal horizontal gaps indicate a row of separate
    # fields. Match it to the original text before using that evidence.
    layout_lines = layout.splitlines()
    boundaries = [tuple(m.end() for m in re.finditer(r'(?<=\S) {6,}(?=\S)',line))
                  for line in layout_lines]
    rows = {compact(line) for i,line in enumerate(layout_lines)
            if len(boundaries[i])>=2 and any(
                sum(any(abs(x-y)<=2 for y in neighbor) for x in boundaries[i])>=2
                for neighbor in boundaries[max(0,i-1):i]+boundaries[i+1:i+2])}
    positions = []
    for line in text.splitlines():
        key = compact(line)
        position = candidates[key].popleft() if candidates[key] else None
        if position and key in rows:
            position = LinePosition(position.x,position.y,position.size,position.bold,True)
        positions.append(position)
    return positions


def join_lines(left, right):
    """Remove a physical line break while keeping source characters and technical tokens."""
    if not left:return right
    if not right:return left
    adjacent = left[-1]+right[0]
    if (left.endswith(('-', '‐')) and right[0].isalnum()) or (
            CJK.search(adjacent) and not re.search(r'[a-zA-Z0-9]',adjacent)):
        return left+right
    return left+' '+right


def printed_page_number(page, text, positions, number, total):
    """Recognize a printed page counter at a physical page margin."""
    lines = text.splitlines()
    if not lines:return None
    for index,line in enumerate(lines):
        location = positions[index]
        if location is None:
            continue
        label = re.fullmatch(r'\s*Page\s+'+str(number)+r'\s*/\s*'+str(total)+r'\s*',line,re.I)
        bare = index in {0,len(lines)-1} and re.fullmatch(r'\s*[-–—]?\s*'+str(number)+r'\s*[-–—]?\s*',line)
        if not (label or bare):continue
        height = float(page.mediabox.height)
        bottom = float(page.mediabox.bottom)
        if min(abs(location.y-bottom),abs(bottom+height-location.y)) < height*.1:
            return index
    return None


def page_blocks(text, repeated_headers=(), positions=None):
    """Recover logical paragraphs from verified layout boundaries, not PDF line wraps."""
    lines = text.splitlines()
    if positions is None:
        positions = [None]*len(lines)
    body_sizes = [p.size for p in positions if p and p.size>0 and not p.bold]
    body_size = median(body_sizes) if body_sizes else 11
    gaps = [abs(a.y-b.y) for a,b in zip(positions,positions[1:])
            if a and b and abs(a.x-b.x)<body_size and body_size*.8<abs(a.y-b.y)<body_size*2]
    line_gap = median(gaps) if gaps else body_size*1.3
    lengths = sorted(len(compact(line)) for line in lines if len(compact(line))>=12)
    full_length = lengths[int((len(lengths)-1)*.8)] if lengths else 60
    blocks, current, kind = [], '', 'body'
    previous = None
    previous_line = ''
    def flush():
        nonlocal current, kind
        if current:blocks.append(Block(current,kind))
        current,kind = '', 'body'
    for index, raw in enumerate(lines):
        line = raw.strip()
        position = positions[index]
        if not line:
            flush();previous=None;previous_line='';continue
        key=compact(line)
        heading = len(line)<=75 and (key in {'目录','摘要','参考资料','参考文献'} or
            position and (position.size>body_size*1.2 or position.bold) and not SENTENCE_END.search(line))
        special = ('header' if key in repeated_headers and index<4 else
            'footer' if FOOTER.fullmatch(line) else 'toc' if TOC.search(line) else
            'row' if position and position.table_row else
            'heading' if heading else None)
        if special:
            flush();blocks.append(Block(line,special,size=position.size if position else 0))
        else:
            reference = bool(re.match(r'^\[\d+\]',line))
            list_item = bool(LIST_ITEM.match(line))
            gap = previous and position and abs(previous.y-position.y)>line_gap*1.23
            indent = previous and position and position.x-previous.x>body_size*.8
            short_sentence = SENTENCE_END.search(previous_line) and len(compact(previous_line))<full_length*.8
            continued = previous_line and not SENTENCE_END.search(previous_line) and re.match(r'^[a-z]',line)
            if reference or list_item or (current and kind!='reference' and
                    (short_sentence or (gap or indent) and not continued)):
                flush()
            if reference:kind='reference'
            elif list_item:kind='list'
            current=join_lines(current,line)
        previous,previous_line=position,line
    flush()
    return blocks


def continues_paragraph(left, right, left_page, right_page, left_positions, right_positions):
    """Join cross-page sentence continuations with explicit textual evidence."""
    if left.kind!='body' or right.kind!='body' or SENTENCE_END.search(left.text):
        return False
    if left.text.endswith((':','：')):
        return False
    end = left_positions[-1] if left_positions else None
    start = right_positions[0] if right_positions else None
    if not end or not start:
        return False
    # Independent pages (such as slides or cards) often contain short labels
    # without punctuation. Only join a paragraph that reaches the page bottom.
    if end.y-float(left_page.mediabox.bottom)>float(left_page.mediabox.height)*.25:
        return False
    if float(right_page.mediabox.top)-start.y>float(right_page.mediabox.height)*.25:
        return False
    return bool(re.match(r'^[a-z]',right.text) or
                EAST_ASIAN.search(left.text[-1:]) and EAST_ASIAN.search(right.text[:1]) or
                left.text.endswith((',', '，', '、', '-', '‐')))


def plain_text_page(page):
    """Only merge across a page when no separately preserved objects intervene."""
    try:
        return not page.get('/Annots') and not page.images.keys()
    except Exception:
        return False


def extract_page(page, *, with_layout=False):
    plain = page.extract_text() or ''
    if not plain.strip(): return (plain,'') if with_layout else plain
    try:
        positioned = page.extract_text(extraction_mode='layout', layout_mode_space_vertically=False) or ''
    except Exception:
        # Position recovery is optional; plain text remains the authoritative
        # fallback for unsupported fonts/operators or broken positioning data.
        return (plain,'') if with_layout else plain
    restored = restore_spaces(plain, positioned)
    return (restored,positioned) if with_layout else restored


def fit_contents(document, paragraphs):
    """Replace extracted dot runs with Word leaders, preserving labels/numbers."""
    from docx.shared import Pt
    from docx.enum.text import WD_TAB_ALIGNMENT, WD_TAB_LEADER
    from .replacer.text_runs import text_runs
    from .replacer.run_utils import replace_spans
    section=document.sections[0]
    width=(section.page_width-section.left_margin-section.right_margin)/12700
    for paragraph in paragraphs:
        matches=list(re.finditer(r'\s*(?:\.{4,}|…{2,}|·{4,})\s*',paragraph.text))
        if len(matches)!=1:continue
        match=matches[0]
        replace_spans(text_runs(paragraph),[(match.start(),match.end(),'\t')])
        stops=paragraph.paragraph_format.tab_stops
        stops.clear_all();stops.add_tab_stop(Pt(width),WD_TAB_ALIGNMENT.RIGHT,WD_TAB_LEADER.DOTS)


def recover_chinese(client, source, groups, glossary, check_cancel):
    """A rejected English rewrite must not roll a Chinese header back with it."""
    from .translation_residual import repair_residual
    from .translation_policy import validate_document_text
    from .text_integrity import contains_chinese
    from .replacer.styled_text import response_runs
    result = repair_residual(client, source, {'translation':source}, glossary,
        allow_source=True, check_cancel=check_cancel)
    target = result['translation']
    mappings=result.get('_residual_replacements',{})
    if mappings:
        # Chinese normally touches model IDs/quantities without spaces. English
        # fragments need boundaries; opaque URLs and paths remain untouched.
        pattern=re.compile('|'.join(re.escape(k) for k in sorted(mappings,key=len,reverse=True)))
        def patch_prose(value,offset):
            def replace(match):
                text=mappings[match[0]]
                a,b=offset+match.start(),offset+match.end()
                if a and source[a-1].isascii() and source[a-1].isalnum() and text[0].isalnum():text=' '+text
                if b<len(source) and source[b].isascii() and source[b].isalnum() and text[-1].isalnum():text+=' '
                return text
            return pattern.sub(replace,value)
        parts=[];offset=0
        for match in IDENTIFIERS.finditer(source):
            parts.extend([patch_prose(source[offset:match.start()],offset),match[0]]);offset=match.end()
        target=''.join(parts)+patch_prose(source[offset:],offset)
        result={**result,'translation':target}
    if contains_chinese(target): raise ValueError('PDF 局部补译仍有未译中文。')
    validate_document_text(source,target)
    return result, response_runs(result, target, groups)
