"""A local translation engine for installed language packs."""
import re
from functools import lru_cache
from importlib.metadata import version
from pathlib import Path

from . import offline_compact, offline_packs
from .text_integrity import CHINESE, HANGUL, KANA, IDENTIFIERS, command_literal, prose

_SCRIPTS = {'zh-CN': CHINESE, 'zh-Hant-TW': CHINESE, 'ja-JP': re.compile('['+KANA+CHINESE.pattern[1:-1]+']'),
            'ko': re.compile('['+HANGUL+']'), 'en-US': re.compile(r'[A-Za-z]')}
_OPAQUE = re.compile(r'(?i:'+IDENTIFIERS.pattern+r')|`+[^`\r\n]+`+|'
    r'(?<![A-Za-z0-9])[A-Z][A-Z0-9-]*[0-9][A-Z0-9-]*(?![A-Za-z0-9])')
_SENTENCE = re.compile(r'(?<=[。！？])(?=\s*\S)|(?<=[.!?])(?=[ \t]+[A-Z])')


@lru_cache(maxsize=4)
def _engine(path):
    try:
        import ctranslate2
        import sentencepiece
        source = path / 'source.spm'
        if source.is_file():
            tokenizer = sentencepiece.SentencePieceProcessor(model_file=str(source))
            decoder = sentencepiece.SentencePieceProcessor(model_file=str(path / 'target.spm'))
        else:
            tokenizer = decoder = sentencepiece.SentencePieceProcessor(model_file=str(path / 'sentencepiece.model'))
        engine = ctranslate2.Translator(str(path / 'model'), device='cpu', inter_threads=1, intra_threads=2)
        return tokenizer, decoder, engine
    except (ImportError, OSError, RuntimeError, ValueError) as error:
        raise ValueError('离线语言包或运行库不可用，请在翻译界面的「语言包」中核对安装。') from error


@lru_cache(maxsize=2)
def _chinese_converter(config):
    try:
        from opencc import OpenCC
        return OpenCC(config)
    except (ImportError, OSError, RuntimeError, ValueError) as error:
        raise ValueError('简繁转换组件不可用，请修复星译官运行组件后重试。') from error


def ready(src, dst):
    paths = offline_packs.route(src, dst)
    config = offline_packs.CHINESE_CONVERSION.get((src, dst))
    if config:
        _chinese_converter(config)
    for path in paths:
        if path.name != offline_compact.PACK:
            _engine(path)
    return paths


def has_prose(text, language):
    from .parameter_notation import is_pptx_field
    return not command_literal(text) and not is_pptx_field(text) and bool(_SCRIPTS[language].search(_OPAQUE.sub(' ', text)))


def _generate(text, path):
    tokenizer, decoder, engine = _engine(path)
    from .translation import chunks
    pieces = list(chunks(text, limit=550))
    values = tokenizer.encode(pieces, out_type=str)
    results = engine.translate_batch(values, beam_size=4, replace_unknowns=True,
                                     max_input_length=800, max_decoding_length=1050)
    return ' '.join(decoder.decode(result.hypotheses[0]).replace('▁',' ').strip() for result in results).strip()


def _convert_chinese(text, config):
    convert = _chinese_converter(config).convert
    parts = []
    end = 0
    for literal in _OPAQUE.finditer(text):
        parts.extend((convert(text[end:literal.start()]), literal[0]))
        end = literal.end()
    parts.append(convert(text[end:]))
    return ''.join(parts)


def aligned_chinese_runs(groups, target, src, dst):
    """An exact match to the approved paragraph proves the local style split."""
    config = offline_packs.CHINESE_CONVERSION.get((src, dst))
    if not config:
        return None
    source = ''.join(group['text'] for group in groups)
    if _convert_chinese(source, config) != target:
        return None
    runs = [{'id': group['id'], 'text': _convert_chinese(group['text'], config)} for group in groups]
    if ''.join(run['text'] for run in runs) == target:
        return runs
    return None


def translate(text, src, dst, paths, cancel):
    from collections import Counter
    from .translation import check_cancel
    from .translation_policy import validate_document_text
    check_cancel(cancel)
    if not has_prose(text, src):
        return text
    config = offline_packs.CHINESE_CONVERSION.get((src, dst))
    if config:
        target = _convert_chinese(text, config)
        validate_document_text(text, target, preserve_paragraph=True)
        return target
    path, = paths
    compact = path.name == offline_compact.PACK
    standalone = (path / 'source.spm').is_file()

    def clause(piece):
        check_cancel(cancel)
        if not has_prose(piece, src):return piece
        core = piece.strip()
        if compact:
            from .translation import chunks
            target = ' '.join(offline_compact.generate(part, path, src, dst, cancel)
                              for part in chunks(core, limit=650))
        else:
            target = _generate(core, path)
        if not target or (standalone and not any(char.isalnum() for char in target)):
            raise ValueError('离线引擎未返回可用译文。')
        return piece[:len(piece)-len(piece.lstrip())]+target+piece[len(piece.rstrip()):]
    def line(value):
        result = clause(value)
        literals = _OPAQUE.findall(value)
        if Counter(literals) == Counter(_OPAQUE.findall(result)):
            return result
        # Preserve the whole sentence as context on the retry. Fragmenting
        # before/after the identifier changes attachment and can invent prose.
        if not literals:
            raise ValueError('离线译文加入了原文没有的型号或地址。')
        for prefix,start in (('XQZ',10009),('ITEM_',1)):
            serial = iter(range(start,start+len(literals)))
            masked = _OPAQUE.sub(lambda match: '['+prefix+str(next(serial))+']',value)
            result = clause(masked)
            for index,literal in enumerate(literals,start):
                pattern = r'\[\s*'+prefix+r'\s*'+str(index)+r'\s*\]'
                match = re.search(pattern,result,re.I)
                if not match or len(re.findall(pattern,result,re.I)) != 1:
                    break
                end = match.end()
                # Keep translated punctuation outside the original URL token.
                gap = ' ' if IDENTIFIERS.fullmatch(literal) and result[end:end+1] in {'.',',',':',';','!','?'} else ''
                result = result[:match.start()] + literal + gap + result[end:]
            else:
                if Counter(literals) == Counter(_OPAQUE.findall(result)):
                    return result
        raise ValueError('离线译文未能保留这处型号、代码或地址。')
    def paragraph(value):
        if compact:
            return line(value)
        result = ''
        for sentence in _SENTENCE.split(value):
            translated = line(sentence)
            if dst == 'en-US' and re.search(r'[A-Za-z0-9.!?]$',result) and re.match(r'[A-Za-z0-9]',translated):
                result += ' '
            result += translated
        return result
    target = ''.join(paragraph(value) for value in re.split(r'(\r\n|\r|\n|\v)',text))
    validate_document_text(text, target, preserve_paragraph=True)
    if dst == 'en-US' and CHINESE.search(prose(target)):
        raise ValueError('离线译文仍有未转换的原文。')
    return target


def translate_document(path, output_dir, direction, cancel, progress=None, activity=None):
    """Use the existing Office reader, style writer, package saver and history."""
    import tempfile
    from . import document_languages, comparison
    from .checkpoints import Checkpoint
    from .document_translation_core import ensure_coverage, publish_new_file
    from .extract import extract
    from .extract.office import open_office
    from .formats import output_extension
    from .glossary.store import fingerprint
    from .replacer.pptx_layout import capture_layout, fit_document
    from .replacer.pptx_package import save_office
    from .replacer.styled_text import style_groups, anchored_runs, write_styled
    from .translation import check_cancel, output_path, OUTPUT_LOCK
    from .translation_policy import validate_document_text
    src, dst = document_languages.pair(direction)
    packs = ready(src, dst)
    before = fingerprint(path)
    scope = {'source': str(path), 'fingerprint': before, 'direction': direction,
             'packs': [((pack.parent if (pack / 'source.spm').is_file() else pack) / 'pack.json')
                       .read_text(encoding='utf-8') for pack in packs]}
    config = offline_packs.CHINESE_CONVERSION.get((src, dst))
    if config:
        scope['converter'] = f'OpenCC {version("OpenCC")} {config}'
    checkpoint = Checkpoint('offline-translation', scope)
    segments = extract(path)
    document, paragraphs, _ = open_office(path)
    by_locator = {key: paragraph for key, paragraph, *_ in paragraphs}
    todo = [s for s in segments if s.editable and has_prose(s.text, src)]
    if not todo:
        raise ValueError('未找到可离线翻译的源语言文字。图片内文字需要先提取。')
    is_ppt = Path(path).suffix.lower() == '.pptx'
    layout = capture_layout(document, list(by_locator)) if is_ppt else None
    warnings = [{'slide': None, 'text': '', 'reason': '已使用离线翻译，未运行模型术语审校或图像版式复核。'}]
    warnings += [{'slide': s.slide, 'text': s.text[:100], 'reason': s.not_editable_reason}
                 for s in segments if not s.editable]
    if Path(path).suffix.lower() == '.pdf' and not getattr(document, '_star_direct_pdf', False):
        warnings.append({'slide': None, 'text': '', 'reason': 'PDF 使用文字层，输出为可编辑 Word。图片内文字未翻译。'})
    changed, unchanged, pending, style_warnings = [], [], [], []
    for index, segment in enumerate(todo, 1):
        check_cancel(cancel)
        paragraph = by_locator[segment.locator]
        try:
            key = [segment.locator,segment.text]
            previous = checkpoint.get(key)
            if isinstance(previous, str):
                try:
                    validate_document_text(segment.text, previous, preserve_paragraph=True)
                except ValueError:
                    previous = None
            if not isinstance(previous, str):
                if getattr(document, '_star_direct_pdf', False):
                    from .pdf_direct import translate_fields
                    target = translate_fields(segment.text, lambda text: translate(text, src, dst, packs, cancel), dst)
                else:
                    target = translate(segment.text, src, dst, packs, cancel)
            else:
                target = previous
                checkpoint.used()
            if config and target == segment.text:
                # Identical wording can already be valid in both script variants.
                unchanged.append(segment.locator)
            elif target.strip() == segment.text.strip():
                raise ValueError('离线引擎未转换该段。')
            else:
                groups = style_groups(paragraph)
                runs = aligned_chinese_runs(groups, target, src, dst)
                if not runs:
                    # If a phrase crosses style boundaries, retain the full-context conversion.
                    runs, uncertain = anchored_runs(target, groups)
                else:
                    uncertain = False
                write_styled(paragraph, groups, runs)
                changed.append(segment.locator)
                if uncertain:
                    style_warnings.append({'slide': segment.slide, 'locator': segment.locator,
                        'reason': '已保留主要样式，部分强调的对应位置待核对。'})
            if previous is None:checkpoint.put(key,target)
        except ValueError as error:
            pending.append({'locator': segment.locator, 'slide': segment.slide, 'para': segment.para,
                'source_text': segment.text, 'translation': paragraph.text, 'reason': str(error), 'retained_source': True})
        if progress:progress(index, len(todo))
    pending = ensure_coverage(todo, [*changed, *unchanged], pending, by_locator)
    from .document_translation_core import finalize_document_text
    style_warnings.extend(finalize_document_text(path,document,by_locator,segments,changed,
        dst,None,checkpoint,cancel))
    translated = len(changed) + len(unchanged)
    from .multilingual_typography import apply as apply_typography
    apply_typography(document, paragraphs, set(changed), dst)
    if dst in ('en-US','ko') and Path(path).suffix.lower()=='.docx':
        from .extract.word_numbering import english_numbering
        english_numbering(document)
    adjustments, fitting = fit_document(document, changed, layout) if is_ppt else ([],[])
    if activity:activity('layout', '正在保存离线译稿', 0, 0)
    with OUTPUT_LOCK:
        destination = output_path(path, output_dir, document_languages.SUFFIXES[dst]+('_Draft' if pending else ''))
        with tempfile.TemporaryDirectory(prefix='star-offline-',dir=destination.parent) as folder:
            staged = Path(folder) / ('offline'+output_extension(path))
            save_office(path, document, staged, changed)
            fitting += getattr(document, '_star_pdf_layout_warnings', [])
            def guard():
                check_cancel(cancel)
                if fingerprint(path) != before:
                    raise ValueError('原稿在处理期间发生变化，请重新开始。')
            publish_new_file(staged, destination, guard)
    return {'path':str(destination), 'source':str(path), 'source_fingerprint':before, 'direction':direction,
            'translation_engine':'offline', 'translated':translated, 'untranslated':len(pending), 'total':len(todo),
            'resumed_segments':checkpoint.resumed,
            'translation_complete':not pending, 'review_items':pending, 'needs_review':len(pending),
            'status':'needs_review' if pending else 'complete', 'warnings':warnings,
            'layout_adjustments':adjustments, 'layout_warnings':[*fitting,*style_warnings], 'layout_checked':False,
            'comparison_id':comparison.safe_create(segments, by_locator, path, destination, direction)}
