#!/usr/bin/env python3
"""Verify local rebuild assets and restore the selected Irodori v5 weights from Hugging Face.

Default is read-only validation of every asset in config/rebuild/assets.json.
--download pulls the registered (selected) files from the private HF model repo into the
ignored cache .local/downloads/weights-v5; --install copies verified files to their
destination when absent; --restore does both. --character limits the run to one ship.
Credentials come from the logged-in `hf auth login` session or HF_TOKEN; nothing is
stored in the repository. Use --selftest for the offline path/hash self-check.
"""
import argparse
import hashlib
import json
import pathlib
import shutil
import tempfile

SCRIPT_ROOT = pathlib.Path(__file__).resolve().parents[1]
MANIFEST_PATH = SCRIPT_ROOT / 'config/rebuild/assets.json'


def digest(path):
    h = hashlib.sha256()
    with path.open('rb') as stream:
        for chunk in iter(lambda: stream.read(8 * 1024 * 1024), b''):
            h.update(chunk)
    return h.hexdigest()


def matches(path, item):
    return path.is_file() and path.stat().st_size == item['size'] and digest(path) == item['sha256']


def selected_assets(manifest, character=None):
    assets = manifest.get('assets', [])
    if character:
        known = sorted({item.get('character') for item in assets})
        assets = [item for item in assets if item.get('character') == character]
        if not assets:
            raise SystemExit(f'未知角色 {character!r}，assets.json 里登记的角色：{"、".join(known)}')
    return assets


def hf_fetch(item, repo, revision, cache):
    from huggingface_hub import hf_hub_download

    return hf_hub_download(
        repo_id=repo,
        filename=item['repo_path'],
        revision=revision,
        repo_type='model',
        local_dir=str(cache),
    )


def sync(manifest, root, cache, character=None, download=False, install=False, fetch=None):
    """Verify/restore registered weights; returns the counters used by the JSON report."""
    repo = manifest.get('hf_repo')
    revision = manifest.get('revision')
    stats = {'release_verified': 0, 'release_missing': 0, 'release_mismatch': 0, 'weights_installed': 0}
    if download and not repo:
        raise SystemExit('assets.json 缺 hf_repo，无法从 Hugging Face 拉取权重')
    for item in selected_assets(manifest, character):
        target = root / item['destination']
        if not target.resolve().is_relative_to(root):
            raise ValueError(f'Destination outside project: {item["destination"]}')
        cached = cache / item['repo_path']
        if matches(target, item):
            stats['release_verified'] += 1
            continue
        if target.is_file():
            print('HASH_MISMATCH ' + item['destination'])
            stats['release_mismatch'] += 1
            continue
        if not matches(cached, item):
            if download:
                try:
                    fetch(item, repo, revision, cache)
                except Exception as exc:  # network / auth / 404：报到输出，不中断其它条目
                    print(f'HF_ERROR {item["repo_path"]}: {type(exc).__name__}: {exc}')
            if not matches(cached, item):
                print('MISSING ' + item['destination'])
                stats['release_missing'] += 1
                continue
        stats['release_verified'] += 1
        if install:
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(cached, target)
            stats['weights_installed'] += 1
    return stats


def verify_external(manifest, root):
    stats = {'external_missing': 0, 'external_mismatch': 0}
    for item in manifest['local_assets']:
        path = root / item['path']
        if not path.is_file():
            print('EXTERNAL_MISSING ' + item['path'])
            stats['external_missing'] += 1
        elif not matches(path, item):
            print('EXTERNAL_HASH_MISMATCH ' + item['path'])
            stats['external_mismatch'] += 1
    return stats


def self_test():
    """Offline check: manifest path mapping, SHA/size gate, install and character filter."""
    checks = 0
    payload = b'fake-adapter-weights' * 64
    bad_payload = b'other-bytes' * 64
    with tempfile.TemporaryDirectory() as tmp:
        tmp = pathlib.Path(tmp)
        root = tmp / 'root'
        cache = tmp / 'cache'
        repo_dir = tmp / 'fake-repo'
        item = {
            'character': 'albion',
            'repo_path': 'albion/v5-20261218/albion_lora/checkpoint_0000100/adapter_model.safetensors',
            'destination': 'tts/irodori-v5/outputs/albion_lora/checkpoint_0000100/adapter_model.safetensors',
            'size': len(payload),
            'sha256': hashlib.sha256(payload).hexdigest(),
        }
        other = {
            'character': 'jinshi',
            'repo_path': 'jinshi/v5-v2-20261219/jinshi_v2_lora/checkpoint_0000200/adapter_model.safetensors',
            'destination': 'tts/irodori-v5/outputs/jinshi_v2_lora/checkpoint_0000200/adapter_model.safetensors',
            'size': len(payload),
            'sha256': hashlib.sha256(payload).hexdigest(),
        }
        manifest = {'hf_repo': 'fake/repo', 'revision': 'main', 'assets': [item, other], 'local_assets': []}
        target = root / item['destination']
        (repo_dir / item['repo_path']).parent.mkdir(parents=True)
        (repo_dir / item['repo_path']).write_bytes(payload)

        def fake_fetch(entry, repo, revision, cache_dir):
            assert repo == 'fake/repo' and revision == 'main', (repo, revision)
            out = cache_dir / entry['repo_path']
            out.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(repo_dir / entry['repo_path'], out)
            return str(out)

        # 1. 本地与缓存都没有 → MISSING
        stats = sync(manifest, root, cache, character='albion')
        assert stats == {'release_verified': 0, 'release_missing': 1, 'release_mismatch': 0, 'weights_installed': 0}, stats
        checks += 1
        assert not target.exists(), 'MISSING 条目不该写盘'
        checks += 1

        # 2. 只拉不装：缓存按 repo_path 落位，本地不动
        stats = sync(manifest, root, cache, character='albion', download=True, fetch=fake_fetch)
        assert stats['release_verified'] == 1 and stats['weights_installed'] == 0, stats
        assert (cache / item['repo_path']).is_file(), '下载路径应等于 repo_path'
        checks += 3
        assert not target.exists(), '--download 不该装到 destination'
        checks += 1

        # 3. 装到 destination，内容一致
        stats = sync(manifest, root, cache, character='albion', download=True, install=True, fetch=fake_fetch)
        assert stats['release_verified'] == 1 and stats['weights_installed'] == 1, stats
        assert matches(target, item), '装好的文件应通过 SHA 校验'
        checks += 2

        # 4. 重复运行幂等：已一致就不再复制
        stats = sync(manifest, root, cache, character='albion', download=True, install=True, fetch=fake_fetch)
        assert stats['release_verified'] == 1 and stats['weights_installed'] == 0, stats
        checks += 1

        # 5. 本地文件被改坏 → HASH_MISMATCH，且不覆盖
        target.write_bytes(bad_payload)
        stats = sync(manifest, root, cache, character='albion', install=True)
        assert stats['release_mismatch'] == 1 and stats['release_verified'] == 0, stats
        assert target.read_bytes() == bad_payload, '哈希不符时不该覆盖本地文件'
        checks += 2

        # 6. 按角色过滤：只跑 albion 时 jinshi 的条目既不校验也不计数
        stats = sync(manifest, root, cache, character='jinshi')
        assert stats['release_missing'] == 1, stats
        checks += 1

        # 7. 缓存文件大小不符 → 仍算 MISSING（size 先于哈希拦）
        (cache / item['repo_path']).write_bytes(payload[:10])
        target.unlink()
        stats = sync(manifest, root, cache, character='albion')
        assert stats['release_missing'] == 1, stats
        checks += 1

        # 8. destination 逃出项目根 → 直接报错，不落盘
        escaped = dict(item, destination='../evil.safetensors')
        try:
            sync({'assets': [escaped], 'local_assets': []}, root, cache, character='albion')
        except ValueError:
            checks += 1
        else:
            raise AssertionError('destination 逃出 root 时应报错')
    print(f'SELFTEST OK ({checks} checks)')


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--download', action='store_true', help='从 HF 私有库拉取登记的文件到缓存')
    parser.add_argument('--install', action='store_true', help='把校验过的文件装回 destination（已存在不覆盖）')
    parser.add_argument('--restore', action='store_true', help='= --download --install，新机器一条命令恢复选中权重')
    parser.add_argument('--character', default=None, help='只处理某个角色，如 albion / jinshi / velina / aemeath')
    parser.add_argument('--root', type=pathlib.Path, default=SCRIPT_ROOT)
    parser.add_argument('--cache', type=pathlib.Path, default=None)
    parser.add_argument('--selftest', action='store_true', help='跑不联网的路径映射与 SHA 校验自检')
    args = parser.parse_args()
    if args.selftest:
        self_test()
        return 0
    root = args.root.resolve()
    cache = args.cache if args.cache is not None else root / '.local/downloads/weights-v5'
    manifest = json.loads(MANIFEST_PATH.read_text(encoding='utf-8'))
    download = args.download or args.restore
    install = args.install or args.restore
    stats = sync(manifest, root, cache, character=args.character, download=download, install=install, fetch=hf_fetch)
    stats.update(verify_external(manifest, root))
    print(json.dumps(stats))
    failed = (stats['release_missing'] or stats['release_mismatch']
              or stats['external_missing'] or stats['external_mismatch'])
    return 1 if failed else 0


if __name__ == '__main__':
    raise SystemExit(main())
