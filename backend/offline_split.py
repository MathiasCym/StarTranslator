"""Standalone, hash-pinned Japanese and Korean language packs."""
import hashlib
import json
import os
import shutil
import tempfile
from pathlib import Path
from zipfile import BadZipFile, ZipFile

SPECS = {
    'ja-JP': {
        'filename': 'StarTranslator-ja-offline.zip',
        'bytes': 508381180,
        'sha256': 'd1d3726786b136e0ac0f3f9c2d6a952821cd67ce3171c8f2defc4b2e0419f4cc',
    },
    'ko': {
        'filename': 'StarTranslator-ko-offline.zip',
        'bytes': 384360882,
        'sha256': '88a89ce2317632bdfe556d04c7e4fb8754f2830d4dda0ba43f0d4f2f4e24dd8e',
    },
}
LANGUAGE_CODES = {'ja-JP': 'ja', 'ko': 'ko'}
ROUTE_REQUIRED = {'source.spm', 'target.spm', 'model/model.bin'}
VOCABULARIES = {f'model/{scope}_vocabulary.{extension}'
                for scope in ('source', 'target', 'shared') for extension in ('json', 'txt')}
ROUTE_FILES = ROUTE_REQUIRED | VOCABULARIES | {'model/config.json'}
NOTICES = 'THIRD_PARTY_NOTICES.txt'
RELEASE = 'https://github.com/MathiasCym/StarTranslator/releases/download/v2.5.3/'


def archive_dir():
    directory = os.environ.get('STAR_OFFLINE_ARCHIVES')
    return Path(directory) if directory else None


def archive_path(code):
    directory = archive_dir()
    return directory / SPECS[code]['filename'] if directory else None


def pack_path(root, code):
    return root / ('standalone-' + LANGUAGE_CODES[code])


def route_dirs(code):
    language = LANGUAGE_CODES[code]
    return (f'zh-{language}', f'{language}-zh', f'en-{language}', f'{language}-en')


def available(code):
    path = archive_path(code)
    try:
        return path is not None and path.stat().st_size == SPECS[code]['bytes']
    except OSError:
        return False


def installed(root, code):
    output = pack_path(root, code)
    try:
        manifest = json.loads((output / 'pack.json').read_text(encoding='utf-8'))
        files = manifest['files']
        if manifest['sha256'] != SPECS[code]['sha256'] or not isinstance(files, dict):
            return None
        if all((output / name).stat().st_size == size for name, size in files.items()
               if _allowed_name(code, name)) and _complete(code, set(files)):
            return output
    except (OSError, KeyError, ValueError, TypeError):
        pass
    return None


def _allowed_name(code, name):
    directory, _, leaf = name.partition('/')
    return name == NOTICES or (directory in route_dirs(code) and leaf in ROUTE_FILES)


def _complete(code, names):
    if NOTICES not in names or any(not _allowed_name(code, name) for name in names):
        return False
    return all(
        all(f'{route}/{leaf}' in names for leaf in ROUTE_REQUIRED)
        and any(f'{route}/{leaf}' in names for leaf in VOCABULARIES)
        for route in route_dirs(code)
    )


def install(root, code, progress, archive_path_override=None):
    if installed(root, code):
        return
    path = Path(archive_path_override) if archive_path_override else archive_path(code)
    if path is None or not path.is_file():
        raise ValueError('找不到此语言的独立安装包。')
    size = SPECS[code]['bytes']
    root.mkdir(parents=True, exist_ok=True)
    try:
        with path.open('rb') as file:
            progress(size, 'verifying')
            if (os.fstat(file.fileno()).st_size != size
                    or hashlib.file_digest(file, 'sha256').hexdigest() != SPECS[code]['sha256']):
                raise ValueError('语言包校验失败，请选择对应语种的完整 ZIP 文件。')
            file.seek(0)
            _extract_verified(file, root, code, progress, size)
    except BadZipFile as error:
        raise ValueError('无法读取完整的独立语言包。') from error


def download_and_install(root, code, progress, download):
    spec = SPECS[code]
    pending = root / '.standalone-download'
    pending.mkdir(parents=True, exist_ok=True)
    archive = pending / spec['filename']
    progress(min(archive.stat().st_size, spec['bytes']) if archive.is_file() else 0, 'downloading')
    download(archive, RELEASE + spec['filename'] + '?download=1', spec['bytes'], progress, resumable=True)
    try:
        install(root, code, progress, archive)
    except ValueError as error:
        archive.unlink(missing_ok=True)
        raise ValueError('下载的语言包校验或解包失败，请重新下载。') from error
    archive.unlink(missing_ok=True)


def _extract_verified(file, root, code, progress, size):
    with tempfile.TemporaryDirectory(prefix='.standalone-', dir=root) as temporary, ZipFile(file) as archive:
        stage = Path(temporary) / 'pack'
        stage.mkdir()
        infos = [member for member in archive.infolist() if not member.is_dir()]
        names = {member.filename for member in infos}
        if len(names) != len(infos) or not _complete(code, names):
            raise ValueError('独立语言包缺少完整的直译资源。')
        progress(size, 'installing')
        for member in infos:
            target = stage / member.filename
            target.parent.mkdir(parents=True, exist_ok=True)
            with archive.open(member) as source, target.open('wb') as output:
                shutil.copyfileobj(source, output)
        (stage / 'pack.json').write_text(json.dumps({
            'sha256': SPECS[code]['sha256'],
            'files': {member.filename: member.file_size for member in infos},
        }, sort_keys=True), encoding='utf-8')
        final = pack_path(root, code)
        backup = Path(temporary) / 'previous'
        if final.exists():
            final.rename(backup)
        try:
            stage.rename(final)
        except OSError:
            if backup.exists():
                backup.rename(final)
            raise
