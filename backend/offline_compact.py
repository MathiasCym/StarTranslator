"""Optional local machine-translation runtime for the Chinese/English–Japanese/Korean pairs."""
import hashlib
import json
import re
import shutil
import subprocess
import tempfile
from pathlib import Path
from zipfile import ZipFile

CODE = 'ja-ko'
PACK = 'hy-mt2-1.8b-q3'
MODEL = 'Hy-MT2-1.8B-Q3_K_S.gguf'
RUNTIME = 'llama-b12864-bin-win-cpu-x64.zip'
ASSETS = {
    MODEL: (
        'https://huggingface.co/unsloth/Hy-MT2-1.8B-GGUF/resolve/'
        '0378cc2780f462f0fd397d0cdd244d2f769de40e/' + MODEL,
        871855072, 'a8cb4c9b826c3f29da49a3b8657bcf9a18b50e437ec7a2d63bfeac2c4d3d6ebe',
    ),
    RUNTIME: (
        'https://github.com/ggml-org/llama.cpp/releases/download/b12864/' + RUNTIME,
        25421270, '758fc7c4e1d1e80e5657367c4327673045972b1d92687c6293889577c01261f0',
    ),
}
DOWNLOAD_BYTES = sum(size for _, size, _ in ASSETS.values())
EXECUTABLE = 'llama-completion.exe'
REQUIRED_RUNTIME = {
    EXECUTABLE, 'llama-completion-impl.dll', 'llama-common.dll', 'llama.dll',
    'ggml.dll', 'ggml-base.dll', 'ggml-cpu-x64.dll', 'libomp.dll', 'LICENSE-LLVM-OpenMP',
}
BASE = {'zh-CN', 'en-US'}
EXTRA = {'ja-JP', 'ko'}


def supports(source, target):
    return (source in BASE and target in EXTRA) or (source in EXTRA and target in BASE)


def runtime_file(name):
    return name in REQUIRED_RUNTIME or bool(re.fullmatch(r'ggml-cpu-[a-z0-9]+\.dll', name))


def installed(root):
    path = root / PACK
    try:
        receipt = json.loads((path / 'pack.json').read_text(encoding='utf-8'))
        files = receipt['runtime_files']
        if (receipt['assets'] == {name: digest for name, (_, _, digest) in ASSETS.items()}
                and (path / MODEL).stat().st_size == ASSETS[MODEL][1]
                and isinstance(files, dict) and REQUIRED_RUNTIME <= files.keys()
                and all(runtime_file(name) and type(size) is int and size > 0
                        and (path / 'runtime' / name).stat().st_size == size for name, size in files.items())):
            return path
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return None


def install(root, progress, download_file):
    if installed(root):
        return
    pending = root / ('.' + PACK + '.download')
    pending.mkdir(parents=True, exist_ok=True)
    completed = 0

    def update(count, phase):
        progress(completed + count, phase)

    for name, (url, size, expected) in ASSETS.items():
        path = pending / name
        download_file(path, url + '?download=true', size, update, resumable=True)
        update(size, 'verifying')
        with path.open('rb') as file:
            digest = hashlib.file_digest(file, 'sha256').hexdigest()
        if digest != expected:
            path.unlink()
            raise ValueError('语言包校验失败，请重新下载。')
        completed += size

    progress(completed, 'installing')
    with tempfile.TemporaryDirectory(prefix='.direct-', dir=root) as temporary:
        stage = Path(temporary)
        output = stage / PACK
        runtime = output / 'runtime'
        runtime.mkdir(parents=True)
        files = {}
        with ZipFile(pending / RUNTIME) as archive:
            for member in archive.infolist():
                name = Path(member.filename).name
                if not member.is_dir() and runtime_file(name):
                    with archive.open(member) as source, (runtime / name).open('wb') as target:
                        shutil.copyfileobj(source, target)
                    files[name] = member.file_size
        if not REQUIRED_RUNTIME <= files.keys():
            raise ValueError('离线语言包缺少 Windows 运行组件。')
        shutil.copyfile(pending / MODEL, output / MODEL)
        (output / 'pack.json').write_text(json.dumps({
            'assets': {name: digest for name, (_, _, digest) in ASSETS.items()}, 'runtime_files': files,
        }, sort_keys=True), encoding='utf-8')
        final = root / PACK
        backup = stage / 'previous'
        if final.exists():
            final.rename(backup)
        try:
            output.rename(final)
        except OSError:
            if backup.exists():
                backup.rename(final)
            raise
    for name in ASSETS:
        (pending / name).unlink(missing_ok=True)
    pending.rmdir()


def generate(text, path, source, target, cancel):
    from .document_languages import LANGUAGES
    from .translation import check_cancel
    prompt = (
        '保留原文的操作、条件、型号、数字、单位和链接。\n'
        f'将以下{LANGUAGES[source]}文本翻译为{LANGUAGES[target]}，只输出译文：\n'
        + text
    )
    runtime = path / 'runtime'
    try:
        with tempfile.TemporaryDirectory(prefix='star-offline-text-') as temporary:
            input_file = Path(temporary) / 'source.txt'
            input_file.write_text(prompt, encoding='utf-8')
            command = [
                str(runtime / EXECUTABLE), '--model', str(path / MODEL), '--file', str(input_file),
                '--conversation', '--single-turn', '--no-display-prompt', '--simple-io', '--no-warmup',
                '--threads', '4', '--ctx-size', '4096', '--n-gpu-layers', '0',
                '--predict', str(min(2048, max(160, len(text) * 3))),
                '--temp', '0', '--reasoning', 'off',
            ]
            with subprocess.Popen(command, cwd=runtime, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                  stdin=subprocess.DEVNULL, creationflags=subprocess.CREATE_NO_WINDOW) as worker:
                try:
                    for _ in range(120):
                        check_cancel(cancel)
                        try:
                            result, _ = worker.communicate(timeout=1)
                            break
                        except subprocess.TimeoutExpired:
                            continue
                    else:
                        raise ValueError('离线翻译等待超时。')
                    if worker.returncode:
                        raise ValueError('离线翻译组件无法运行，请在「语言包」中重新安装。')
                finally:
                    if worker.poll() is None:
                        worker.kill()
                        worker.communicate()
    except (OSError, UnicodeError) as error:
        raise ValueError('离线翻译组件无法运行，请在「语言包」中核对安装。') from error
    return result.decode('utf-8', errors='replace').rstrip().removesuffix('[end of text]').strip()
