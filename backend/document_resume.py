"""Durable per-file progress for explicitly resumed document tasks."""
import logging
import shutil
from pathlib import Path

from .checkpoints import Checkpoint, policy
from .glossary import store
from .llm.client import LLMClient


def open_progress(path, data, context):
    if not data.get('_checkpoint_session'):
        return None
    offline = data.get('translation_engine') == 'offline'
    if not offline and not isinstance(data.get('_client'), LLMClient):
        return None
    direction = data.get('direction', 'zh-en')
    stage = 'offline-translation' if offline else {'zh-en':'translation', 'en-zh':'translation-zh'}.get(direction,'translation-multi')
    review_policy = {'zh-en':'review', 'en-zh':'review-zh'}.get(direction,'review-multi')
    identity = {'source':str(Path(path).resolve()), 'context':context,
        'translation_policy':policy(stage), 'review_policy':policy(review_policy),
        'engine':data.get('translation_engine','online'),
        'kind':data['kind'], 'combined_output':data.get('combined_output','both'),
        'automatic_combined':data.get('_automatic_combined',False)}
    if Path(path).suffix.lower()=='.pdf':
        from .pdf_reflow import REFLOW_VERSION
        identity['pdf_reflow'] = REFLOW_VERSION
    return Checkpoint('document-progress', identity)


def saved_stage(progress, name):
    if progress is None:
        return None
    stage = progress.get(name)
    if not stage:
        return None
    try:
        if all(store.fingerprint(path)==digest for path,digest in stage['files'].items()):
            return stage
    except (OSError, KeyError):
        pass
    return None


def remember_stage(progress, name, output, stats=None):
    if progress is None:
        return
    from . import comparison
    try:
        files = {output['path']:store.fingerprint(output['path'])}
        if name == 'delivered' and output.get('auto_exported') and output.get('output_mode') == 'both':
            initial = output.get('translation_path')
            if not initial:
                return
            files[initial] = store.fingerprint(initial)
        stage = {'output':output, 'files':files}
        if stats is not None:
            stage['stats'] = stats
        if name == 'translated' and output.get('comparison_id'):
            try:
                pair = comparison.read(output['comparison_id'])
                if pair['output_path'] == output['path'] and not pair['output_changed']:
                    stage['comparison'] = pair
            except (OSError, ValueError):
                pass
        progress.put(name,stage)
    except (OSError, ValueError, TypeError):
        logging.getLogger(__name__).warning('Could not save document phase checkpoint')


def reusable_translation(stage, automatic, offline):
    if not stage:
        return False
    output = stage['output']
    if output.get('translation_complete'):
        return Path(output['source']).suffix.lower() != '.pdf' or 'comparison' in stage
    # Consolidated review already has a targeted correction writer for these
    # unfinished paragraphs. PDF/OCR and partially repaired fragments still
    # require their format-specific recovery and audit on the translation path.
    pending = output.get('review_items', [])
    return (automatic and not offline and Path(output['source']).suffix.lower() in ('.docx','.pptx')
            and (output.get('translated') or output.get('partially_translated')) and pending
            and all(item.get('source_text') and item.get('locator') and item.get('retained_source')
                    and not item.get('unresolved_fragments') and not item.get('image') for item in pending))


def restore_translation(stage, folder):
    output = stage['output']
    old = Path(output['path'])
    from .translation import output_path
    destination = output_path(output['source'],folder,'Resume',extension=old.suffix)
    created = False
    try:
        with old.open('rb') as reader, destination.open('xb') as writer:
            created = True
            shutil.copyfileobj(reader,writer)
        if store.fingerprint(destination)!=stage['files'][output['path']]:
            raise ValueError('Draft content changed during copy')
    except (OSError,ValueError):
        if created:destination.unlink(missing_ok=True)
        return None
    output['path'] = str(destination)
    output['resumed_segments'] = output.get('translated',0) + output.get('partially_translated',0)
    # The old request epoch belongs to the previous model client. An explicit
    # resume authorizes these locations again on the newly configured client.
    for item in output.get('review_items', []):
        item.pop('transport_epoch',None)
        item.pop('service_unavailable',None)
    from . import comparison
    output['comparison_id'] = comparison.restore(stage.get('comparison'),output['source'],output['path'])
    return output
