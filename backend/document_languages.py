"""Canonical document-language identities; legacy Chinese/English policies stay intact."""

LANGUAGES = {'zh-CN':'简体中文', 'en-US':'英语', 'zh-Hant-TW':'繁体中文', 'ja-JP':'日语', 'ko':'韩语'}
LEGACY = {'zh-en':('zh-CN','en-US'), 'en-zh':('en-US','zh-CN')}
ALIASES = {'zh-TW':'zh-Hant-TW', 'zh-Hant':'zh-Hant-TW', 'ko-KR':'ko', 'zh':'zh-CN', 'en':'en-US'}
SUFFIXES = {'zh-CN':'Chinese', 'en-US':'English', 'zh-Hant-TW':'Traditional_Chinese', 'ja-JP':'Japanese', 'ko':'Korean'}


def canonical(code):
    return ALIASES.get(code,code) if isinstance(code,str) else code


def direction(src,dst):
    src,dst=canonical(src),canonical(dst)
    if not isinstance(src,str) or not isinstance(dst,str) or src not in LANGUAGES or dst not in LANGUAGES or src==dst:
        raise ValueError('请选择不同的文档源语言和目标语言。')
    return next((key for key,pair in LEGACY.items() if pair==(src,dst)),src+'>'+dst)


def pair(value='zh-en'):
    if not isinstance(value,str):raise ValueError('文档翻译方向不正确。')
    if value in LEGACY:return LEGACY[value]
    parts=value.split('>')
    if len(parts)!=2:raise ValueError('文档翻译方向不正确。')
    src,dst=map(canonical,parts);direction(src,dst)
    return src,dst


def normalize(data):
    """Accept old requests, explicit pairs and independent proofreading targets."""
    value=dict(data)
    if value.get('kind')=='check' and 'target_language' in value and 'source_language' not in value:
        dst=canonical(value['target_language'])
        if not isinstance(dst,str) or dst not in LANGUAGES:raise ValueError('请选择支持的校对语言。')
        src='en-US' if dst=='zh-CN' else 'zh-CN'
    elif 'source_language' in value or 'target_language' in value:
        src,dst=canonical(value.get('source_language')),canonical(value.get('target_language'))
    else:src,dst=pair(value.get('direction','zh-en'))
    value['direction']=direction(src,dst)
    # New language identity is already losslessly in direction. Retain old
    # history/cache shape for the two mature document policies.
    if value['direction'] not in LEGACY:
        value.update(source_language=src,target_language=dst)
    return value


def extended(value):
    return isinstance(value,str) and value not in LEGACY


def primary_language(segments):
    """Report only a clear majority in editable prose. Mixed or short inputs stay undecided."""
    import re
    from .text_integrity import CHINESE, HANGUL, KANA, prose

    text = '\n'.join(prose(s.text) for s in segments if s.editable and s.source not in ('image', 'group'))
    han = len(CHINESE.findall(text))
    kana = len(re.findall(f'[{KANA}]', text))
    hangul = len(re.findall(f'[{HANGUL}]', text))
    latin = len(re.findall(r'[A-Za-z]', text))
    total = han + kana + hangul + latin
    if total < 16:
        return None
    if hangul > total * .6:
        return 'ko'
    if latin > total * .6 and len(re.findall(r'[A-Za-z]{2,}', text)) >= 4:
        return 'en-US'
    if han + kana <= total * .6:
        return None
    if kana >= 4 and kana >= (han + kana) * .08:
        return 'ja-JP'
    if kana:
        return None
    # Han-only text can be shared across languages. Compare script variants
    # only when there are enough distinguishing characters.
    from .multilingual_quality import chinese_script
    simplified = chinese_script(text, 'zh-CN')
    traditional = chinese_script(text, 'zh-Hant-TW')
    if not simplified or not traditional:
        return 'zh'
    like_traditional = sum(a != b for a,b in zip(text, simplified))
    like_simplified = sum(a != b for a,b in zip(text, traditional))
    if like_traditional >= 3 and like_traditional > 2 * like_simplified:
        return 'zh-Hant-TW'
    if like_simplified >= 3 and like_simplified > 2 * like_traditional:
        return 'zh-CN'
    return 'zh'


def source_mismatches(data):
    from pathlib import Path
    from .extract import extract
    from .pdf_direct import pdf_output
    from .speaker_notes import processing
    source, _ = pair(data['direction'])
    mismatches = []
    with processing(data.get('include_ppt_notes', False)), pdf_output(data):
        for path in dict.fromkeys(data['paths']):
            from .image_translation import is_image
            if is_image(path):
                continue
            try:
                language = primary_language(extract(path))
            except (ValueError, OSError):
                # File-specific read errors are handled by the normal task.
                continue
            if not language or language == source:
                continue
            if language == 'zh' and source in ('zh-CN', 'zh-Hant-TW', 'ja-JP'):
                continue
            mismatches.append({'file': Path(path).name, 'language': LANGUAGES.get(language, '中文')})
    return mismatches


def metadata():
    return {'languages':[{'code':code,'name':name} for code,name in LANGUAGES.items()],
            'workflows':['translate','check','translate_review','apply','save']}


def reference_identity():
    from .glossary.catalog import read
    from .checkpoints import digest
    return digest(read())
