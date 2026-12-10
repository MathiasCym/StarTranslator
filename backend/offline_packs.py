"""Language data for offline CPU translation, independent of model profiles."""
import hashlib
import json
import os
import re
import shutil
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPException
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from zipfile import ZipFile, BadZipFile

from . import offline_compact, offline_split
from .glossary.store import data_dir

ROOT = Path(__file__).resolve().parents[1]
SOURCE = 'https://argos-net.com/v1/'
DOWNLOAD_AGENT = 'StarTranslator (offline language packs)'
RANGE_SIZE = 4 * 1024 * 1024
MAX_ARCHIVE_BYTES = 200_000_000
CODES = {'zh-CN': 'zh', 'en-US': 'en', 'zh-Hant-TW': 'zt', 'ja-JP': 'ja', 'ko': 'ko'}
OPTIONAL_LANGUAGES = ('zh-Hant-TW',)
CHINESE_CONVERSION = {('zh-CN', 'zh-Hant-TW'): 's2twp', ('zh-Hant-TW', 'zh-CN'): 'tw2sp'}
VERSIONS = {'zh': '1_9', 'zt': '1_9', 'ja': '1_1', 'ko': '1_1'}
DEFAULTS = {
    ('zh', 'en'): '62e7af5a3a48b530e47b7b3e5c78c2de79073ecd815750d2bf3ab35b4a67da2d',
    ('en', 'zh'): '433e7c4f034d87fbe2353161e05f18646d7999452f801a4e1f0378522b9850ab',
}
OPTIONAL = {
    ('en', 'zt'): (70743045, 'b97b6532196c4421240c0788cb711cc1fe5e5ecbde553c937193d13e5c67826c'),
    ('zt', 'en'): (74498034, 'a9ea826d801f059dd47f1f47b6c1dc9d762519a80ea3afd2a982130a42a25486'),
    ('en', 'ja'): (120470284, '16300cc4eaa85320520cabcf433b63d01be40ef6966251de72043a083408f716'),
    ('ja', 'en'): (117155716, '623e3477959a815eb0a5ef53e09079ae8f1f9d3bbcd230473baf28c03fb83335'),
    ('en', 'ko'): (120789009, 'e03d8e65e6d44525ec5808c3409fcf8728c76c2c76925372b6d3dc3278de17fc'),
    ('ko', 'en'): (118852077, '6da8f3db6ca40f42b1875570a1c06856f6e17c7ef62845d85de217ba548c1471'),
}
REQUIRED = {'sentencepiece.model', 'model/model.bin'}
VOCABULARIES = {f'model/{kind}_vocabulary.{extension}'
                for kind in ('shared', 'source', 'target') for extension in ('json', 'txt')}
MODEL_FILES = REQUIRED | VOCABULARIES | {'model/config.json'}
LOCK = threading.Lock()
_progress = None


def name(src, dst):
    if 'en' not in (src, dst) or src == dst or any(code not in CODES.values() for code in (src, dst)):
        raise ValueError('不支持此离线语言包。')
    other = dst if src == 'en' else src
    return f'translate-{src}_{dst}-{VERSIONS[other]}'


def bundled_root():
    resources = os.environ.get('STAR_RESOURCE_DIR')
    return (Path(resources) / 'offline-translation') if resources and (Path(resources) / 'offline-translation').is_dir() else ROOT / 'vendor/offline-translation'


def local_root():
    return data_dir() / 'offline-language-packs'


def installed(root, src, dst):
    path = root / name(src, dst)
    try:
        receipt = json.loads((path / 'pack.json').read_text(encoding='utf-8'))
        expected = DEFAULTS.get((src, dst)) or OPTIONAL[src, dst][1]
        if receipt['from'] != src or receipt['to'] != dst or receipt.get('sha256') != expected:
            return None
        files = receipt['files']
        if (isinstance(files, dict) and REQUIRED <= files.keys() <= MODEL_FILES
                and any(key in files for key in VOCABULARIES)
                and all(type(size) is int and size > 0 and (path / file).stat().st_size == size
                        for file, size in files.items())):
            return path
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return None


def find(src, dst):
    return installed(bundled_root(), src, dst) or installed(local_root(), src, dst)


def route(src, dst):
    if src == dst:
        raise ValueError('请选择不同的离线源语言和目标语言。')
    if src not in CODES or dst not in CODES:
        raise ValueError('离线翻译支持简体中文、英语、繁体中文、日语和韩语。')
    if (src, dst) in CHINESE_CONVERSION:
        return ()  # The bundled converter needs no downloadable model.
    if offline_compact.supports(src, dst):
        language = dst if dst in offline_compact.EXTRA else src
        if language in offline_split.SPECS:
            independent = offline_split.installed(local_root(), language)
            if independent:
                return [independent / f'{CODES[src]}-{CODES[dst]}']
        path = offline_compact.installed(local_root())
        if path:
            return [path]
        if 'en-US' in (src, dst):
            legacy = find(CODES[src], CODES[dst])
            if legacy:
                return [legacy]
        if language in offline_split.SPECS:
            from .document_languages import LANGUAGES
            raise ValueError(f'请在「语言包」中安装{LANGUAGES[language]}独立语言包。')
        raise ValueError('请在「语言包」中安装日语、韩语离线直译包。')
    if 'en-US' not in (src, dst):
        raise ValueError('日语和韩语离线支持与简体中文、英语分别双向直译。')
    path = find(CODES[src], CODES[dst])
    if path:
        return [path]
    raise ValueError('该方向的离线语言包未安装。请在「语言包」中安装所需语言后再开始。')


def status():
    from .document_languages import LANGUAGES
    from importlib.util import find_spec
    runtime = bool(find_spec('ctranslate2') and find_spec('sentencepiece'))
    chinese_conversion = bool(find_spec('opencc'))

    bundled = (find('zh', 'en'), find('en', 'zh')) if runtime else ()
    bundled_size = 0
    for path in filter(None, bundled):
        try:
            receipt = json.loads((path / 'pack.json').read_text(encoding='utf-8'))
            bundled_size += sum(receipt['files'].values())
        except (OSError, ValueError, TypeError, KeyError):
            pass
    languages = [{'code': 'zh-CN', 'name': LANGUAGES['zh-CN'], 'default': True,
                  'ready': bool(bundled and all(bundled)), 'bytes': bundled_size}]
    for code in OPTIONAL_LANGUAGES:
        pairs = english_pairs(code)
        ready = runtime and all(find(*pair) for pair in pairs)
        languages.append({'code': code, 'name': LANGUAGES[code], 'ready': ready, 'directions': '与英语双向直译',
                          'bytes': sum(OPTIONAL[pair][0] for pair in pairs)})
    root = local_root()
    shared_ready = runtime and bool(offline_compact.installed(root))
    for code, spec in offline_split.SPECS.items():
        ready = shared_ready or (runtime and bool(offline_split.installed(root, code)))
        languages.append({'code': code, 'name': LANGUAGES[code], 'ready': ready,
                          'directions': '与简体中文、英语双向直译', 'bytes': spec['bytes'],
                          'local': not ready and offline_split.available(code), 'accepts_archive': True})
    return {'chinese_conversion': chinese_conversion, 'languages': languages,
            'download': _progress}


def english_pairs(code):
    language = CODES[code]
    return (('en', language), (language, 'en'))


def unpack(archive, root, src, dst, expected=None, *, on_progress=None, size=None):
    """Stage only the files the application reads. Stanza data is unnecessary."""
    prefix = name(src, dst)
    root.mkdir(parents=True,exist_ok=True)
    output = root / prefix
    if installed(root, src, dst):
        return output
    with Path(archive).open('rb') as file:
        digest = hashlib.file_digest(file, 'sha256').hexdigest()
    if expected and digest != expected:
        raise ValueError('语言包校验失败。')
    if on_progress:
        on_progress(size, 'installing')
    try:
        with ZipFile(archive) as package, tempfile.TemporaryDirectory(prefix='.language-', dir=root) as temporary:
            target = Path(temporary) / prefix
            target.mkdir()
            target.joinpath('model').mkdir()
            entries = set(package.namelist())
            metadata_paths = [f'{archive_root}/metadata.json' for archive_root in (prefix, f'{src}_{dst}')
                              if f'{archive_root}/metadata.json' in entries]
            if len(metadata_paths) != 1:
                raise ValueError('无法确认语言包目录。')
            metadata_path = metadata_paths[0]
            archive_root = metadata_path.rsplit('/', 1)[0]
            metadata = json.loads(package.read(metadata_path))
            if (metadata.get('from_code'), metadata.get('to_code')) != (src, dst):
                raise ValueError('语言包的翻译方向不符。')
            members = {key for key in MODEL_FILES if f'{archive_root}/{key}' in entries}
            if not REQUIRED <= members or not members & VOCABULARIES:
                raise ValueError('语言包缺少词表。')
            for key in sorted(members):
                info = package.getinfo(f'{archive_root}/{key}')
                if not 0 < info.file_size <= 200_000_000:
                    raise ValueError('语言包文件超出允许大小。')
                with package.open(info) as source, (target / key).open('wb') as file:
                    shutil.copyfileobj(source, file)
            for extra in ('README.md', 'LICENSE', 'LICENSE.txt'):
                if f'{archive_root}/{extra}' in entries:
                    (target / extra).write_bytes(package.read(f'{archive_root}/{extra}'))
            (target / 'pack.json').write_text(json.dumps({'from': src, 'to': dst, 'sha256': digest,
                'files': {key: (target / key).stat().st_size for key in sorted(members)}}), encoding='utf-8')
            if output.exists():
                output.rename(Path(temporary) / 'previous')
                try:
                    target.rename(output)
                except OSError:
                    (Path(temporary) / 'previous').rename(output)
                    raise
            else:
                target.rename(output)
    except (BadZipFile, KeyError, json.JSONDecodeError) as error:
        raise ValueError('无法读取完整的官方语言包。') from error
    return output


def download_range(url, start, stop, expected_size=None, *, maximum=MAX_ARCHIVE_BYTES, attempts=3):
    request = Request(url, headers={'User-Agent': DOWNLOAD_AGENT, 'Accept-Encoding': 'identity',
                                    'Range': f'bytes={start}-{stop}'})
    for attempt in range(attempts):
        try:
            with urlopen(request, timeout=30) as response:
                bounds = re.fullmatch(r'bytes (\d+)-(\d+)/(\d+)', response.headers.get('Content-Range', ''))
                if response.status != 206 or not bounds:
                    raise ValueError('语言包服务器未返回所请求的文件分段。')
                first, last, size = map(int, bounds.groups())
                if not 0 < size <= maximum:
                    raise ValueError('语言包超出允许大小。')
                if (first != start or last != min(stop, size - 1) or last < first
                        or (expected_size is not None and size != expected_size)):
                    raise ValueError('语言包服务器返回的文件分段不一致。')
                chunk = response.read(last - first + 2)
                if len(chunk) != last - first + 1:
                    raise OSError('语言包分段下载不完整。')
                return chunk, size
        except (OSError, HTTPException) as error:
            if attempt == attempts - 1 or (isinstance(error, HTTPError) and error.code not in (408, 429, 500, 502, 503, 504)):
                raise


def download_file(path, url, expected_size, on_progress=None, *, resumable=False):
    block = 16 * 1024 * 1024 if resumable else RANGE_SIZE
    maximum = expected_size if resumable else MAX_ARCHIVE_BYTES
    offset = path.stat().st_size if resumable and path.exists() else 0
    if expected_size is not None and offset > expected_size:
        path.unlink()
        offset = 0
    if offset and offset == expected_size:
        return expected_size

    def get(start, size):
        # A range-specific URL keeps CDN/proxy caches from returning another range.
        source = f'{url}&star_range={start}' if resumable else url
        return download_range(source, start, start + block - 1, size, maximum=maximum)

    first, size = get(offset, expected_size)
    with path.open('ab' if offset else 'wb') as file, ThreadPoolExecutor(max_workers=4) as downloads:
        file.write(first)
        if on_progress:
            on_progress(file.tell(), 'downloading')
        batch = 4 * block
        for start in range(offset + block, size, batch):
            pieces = [downloads.submit(get, position, size)
                      for position in range(start, min(start + batch, size), block)]
            for piece in pieces:
                chunk, _ = piece.result()
                file.write(chunk)
                if on_progress:
                    on_progress(file.tell(), 'downloading')
    return size


def fetch(root, src, dst, expected=None, *, expected_size=None, on_progress=None):
    root.mkdir(parents=True, exist_ok=True)
    if installed(root, src, dst):
        return root / name(src, dst)
    url = SOURCE + name(src, dst) + '.argosmodel'
    with tempfile.TemporaryDirectory(prefix='star-language-', dir=root) as temporary:
        archive = Path(temporary) / 'download.argosmodel'
        size = download_file(archive, url, expected_size, on_progress)
        if on_progress:
            on_progress(size, 'verifying')
        return unpack(archive, root, src, dst, expected, on_progress=on_progress, size=size)


def install(code, archive=None):
    global _progress
    if code not in (*OPTIONAL_LANGUAGES, offline_compact.CODE, *offline_split.SPECS):
        raise ValueError('请选择一个可选离线语言包。')
    if archive is not None and (code not in offline_split.SPECS or not isinstance(archive, str)):
        raise ValueError('请选择对应语种的 ZIP 安装包。')
    if not LOCK.acquire(blocking=False):
        raise ValueError('正在安装另一个语言包。')

    try:
        compact = code == offline_compact.CODE
        standalone = offline_split.SPECS.get(code)
        pairs = () if compact or standalone else english_pairs(code)
        total = offline_compact.DOWNLOAD_BYTES if compact else sum(OPTIONAL[pair][0] for pair in pairs)
        if standalone:
            total = standalone['bytes']
        completed = sum(OPTIONAL[pair][0] for pair in pairs if find(*pair))

        def update(count, phase):
            global _progress
            _progress = {'code': code, 'bytes': total, 'downloaded_bytes': completed + count, 'phase': phase}

        if compact:
            update(0, 'downloading')
            offline_compact.install(local_root(), update, download_file)
        if standalone and not offline_split.installed(local_root(), code):
            if archive or offline_split.available(code):
                offline_split.install(local_root(), code, update, archive)
            else:
                offline_split.download_and_install(local_root(), code, update, download_file)
        for pair in pairs:
            if find(*pair):
                continue
            size, digest = OPTIONAL[pair]
            update(0, 'downloading')
            fetch(local_root(), *pair, digest, expected_size=size, on_progress=update)
            completed += size
    except HTTPError as error:
        raise ValueError(f'语言包服务器返回 HTTP {error.code}，请稍后重试。') from error
    except (OSError, HTTPException) as error:
        if standalone and (_progress or {}).get('phase') != 'downloading':
            raise ValueError('安装语言包失败，请检查 ZIP 文件是否可读取，以及磁盘空间是否充足。') from error
        raise ValueError('下载语言包失败，请检查网络后重试。') from error
    finally:
        _progress = None
        LOCK.release()
    return status()
