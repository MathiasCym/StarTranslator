"""Confirmed local terminology rules for offline translation and proofreading."""
from dataclasses import replace
from pathlib import Path

from . import comparison, document_languages
from .consistency import check_consistency
from .extract import extract
from .glossary import catalog, store
from .glossary.loader import Glossary
from .matcher.rules import check_rules
from .models import GlossaryEntry
from .parameter_notation import is_fixed_pptx_parameter
from .text_integrity import command_literal
from .translation import check_cancel


def target_glossary(glossary, language, reference=None):
    if language == 'en-US':
        # Keep all known valid forms for ambiguity detection. Only confirmed
        # standards may be applied without a user's review.
        return Glossary([entry if entry.priority == 1 else replace(entry, wrong_variants=[])
                         for entry in glossary.entries])
    entries = []
    for row in (reference if reference is not None else catalog.effective())['entries']:
        terms = row['terms']
        target = terms.get(language)
        if not target:
            continue
        maintained = row.get('maintenance', {}).get(language, {})
        entries.append(GlossaryEntry(terms.get('zh-CN') or target, target,
            variants=maintained.get('variants', []), priority=1,
            wrong_variants=maintained.get('wrong_variants', []) if maintained.get('priority') == 1 else []))
    return Glossary(entries)


def review(output, glossary, cancel, progress):
    path = output['path']
    before = store.fingerprint(path)
    segments = extract(path)
    if store.fingerprint(path) != before:
        raise ValueError('读取期间译文发生变化，请重试。')
    source, target = document_languages.pair(output['direction'])
    unfinished = {item['locator'] for item in output.get('review_items', []) if item.get('locator')}
    eligible = [s for s in segments if s.editable and s.locator not in unfinished
                and not command_literal(s.text) and not is_fixed_pptx_parameter(s)]
    check_cancel(cancel)
    progress(0, len(eligible), '正在对照原文核对本机术语')
    warnings = []
    try:
        reference = catalog.effective()
    except ValueError as error:
        warnings.append(str(error))
        reference = {}
    terms = target_glossary(glossary, target, reference)
    consistency = []
    sources = {}
    if output.get('comparison_id'):
        sources = comparison.aligned_sources(output['comparison_id'],eligible,path,before)
    findings = check_rules(eligible, terms, aligned_sources=sources if (source, target) == ('zh-CN','en-US') else None)
    if sources and (source, target) == ('zh-CN','en-US'):
        reviewed = {(f.segment_id,f.found_text.casefold()) for f in findings}
        consistency = [f for f in check_consistency(eligible,terms,aligned_sources=sources,confirmed_short_only=True)
                       if (f.segment_id,f.found_text.casefold()) not in reviewed]
    if target != 'en-US':
        # A matched substring in CJK prose may be part of a different term.
        # A complete field can be corrected without guessing a word boundary.
        fields = {segment.id: segment.text.strip().casefold() for segment in eligible}
        findings = [finding for finding in findings
                    if fields[finding.segment_id] == finding.found_text.casefold()]
    unresolved = []
    if sources:
        from .offline_terms import paired_terms
        from .offline_translation import translate, ready
        packs = ready(source, target)
        paired, unresolved = paired_terms(eligible, sources, glossary, reference, source, target,
            findings+consistency, lambda value: translate(value, source, target, packs, cancel))
        findings.extend(paired)
        output['terminology_pending'] = unresolved
    check_cancel(cancel)
    progress(len(eligible), len(eligible), '离线术语校对完成')
    status = 'partial' if warnings else 'complete'
    stats = {'segments': len(eligible), 'rule_hits': len(findings), 'consistency_hits': len(consistency), 'warnings': warnings,
             'model_status': 'not_requested', 'review_processing_status': status, 'target_language': target}
    output.update(auto_reviewed=True, review_status=status, target_language=target)
    output.setdefault('warnings', []).extend({'reason': message, 'text': ''} for message in warnings)
    return {'local': {'segments': segments, 'hashes': {path: before}, 'findings': findings+consistency},
            'stats': stats, 'output': output}
