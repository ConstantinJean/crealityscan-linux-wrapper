#!/usr/bin/env python3
"""Check upstream DXVK and Wine-Proton releases and refresh config/versions.lock.json."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sys
import tarfile
import tempfile
import urllib.request

ROOT = Path(__file__).resolve().parents[1]
LOCK_PATH = ROOT / 'config' / 'versions.lock.json'
sys.path.insert(0, str(ROOT / 'scripts'))
from integrity import tree_digest  # noqa: E402

USER_AGENT = 'crealityscan-linux-wrapper-dep-updater/1.0'
DXVK_REPO = 'doitsujin/dxvk'
WINE_REPO = 'Kron4ek/Wine-Builds'
DXVK_ASSET_RE = re.compile(r'^dxvk-(\d+\.\d+(?:\.\d+)?)\.tar\.gz$')
WINE_ASSET_RE = re.compile(r'^wine-proton-exp-(.+)-amd64\.tar\.xz$')


def api_json(url):
    req = urllib.request.Request(url, headers={'User-Agent': USER_AGENT, 'Accept': 'application/vnd.github+json'})
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.load(resp)


def download_and_hash(url, dest):
    h = hashlib.sha256()
    req = urllib.request.Request(url, headers={'User-Agent': USER_AGENT})
    with urllib.request.urlopen(req, timeout=120) as resp, dest.open('wb') as out:
        while chunk := resp.read(1 << 20):
            h.update(chunk)
            out.write(chunk)
    return h.hexdigest()


def file_sha256(path):
    with path.open('rb') as f:
        return hashlib.file_digest(f, 'sha256').hexdigest()


def extract_single_root(archive, workdir):
    out = workdir / 'unpacked'
    out.mkdir()
    with tarfile.open(archive) as tar:
        tar.extractall(out, filter='data')
    entries = list(out.iterdir())
    if len(entries) != 1 or not entries[0].is_dir():
        raise RuntimeError(f'Unexpected archive layout in {archive.name}')
    return entries[0]


def latest_dxvk():
    rel = api_json(f'https://api.github.com/repos/{DXVK_REPO}/releases/latest')
    tag = rel['tag_name']
    for asset in rel.get('assets', []):
        if DXVK_ASSET_RE.match(asset['name']):
            return tag, asset['name'], asset['browser_download_url']
    return None


def latest_wine_proton():
    releases = api_json(f'https://api.github.com/repos/{WINE_REPO}/releases?per_page=30')
    for rel in releases:
        if rel.get('draft') or rel.get('prerelease'):
            continue
        for asset in rel.get('assets', []):
            if WINE_ASSET_RE.match(asset['name']):
                return rel['tag_name'], asset['name'], asset['browser_download_url']
    return None


def update_dxvk(lock, workdir):
    found = latest_dxvk()
    if not found:
        return None
    tag, name, url = found
    if lock.get('dxvk_archive_url') == url:
        return None

    archive = workdir / name
    archive_sha = download_and_hash(url, archive)
    root = extract_single_root(archive, workdir)
    new_hashes = {
        'dxgi.dll': file_sha256(root / 'x64' / 'dxgi.dll'),
        'd3d11.dll': file_sha256(root / 'x64' / 'd3d11.dll'),
    }

    # Keep the previously pinned DXVK hashes accepted so existing installs keep working.
    old_entry = {
        'version': lock['dxvk_version'],
        'dxgi.dll': lock['dxvk']['dxgi.dll'],
        'd3d11.dll': lock['dxvk']['d3d11.dll'],
    }
    accepted = [a for a in lock.get('dxvk_also_accepted', []) if a['dxgi.dll'] != old_entry['dxgi.dll']]
    if old_entry['dxgi.dll'] != new_hashes['dxgi.dll']:
        accepted.insert(0, old_entry)

    lock['dxvk_version'] = f'{tag} (official release)'
    lock['dxvk_archive_url'] = url
    lock['dxvk_archive_sha256'] = archive_sha
    lock['dxvk'] = new_hashes
    lock['dxvk_also_accepted'] = accepted
    return f'DXVK {tag}'


def update_wine(lock, workdir):
    found = latest_wine_proton()
    if not found:
        return None
    tag, name, url = found
    cur_name = lock.get('runner_archive_url', '').rsplit('/', 1)[-1]
    if cur_name == name:
        return None

    archive = workdir / name
    archive_sha = download_and_hash(url, archive)
    root = extract_single_root(archive, workdir)

    lock['runner_version'] = f'wine-{tag} (Kron4ek Proton)'
    lock['runner_archive_url'] = url
    lock['runner_archive_sha256'] = archive_sha
    lock['wine_sha256'] = file_sha256(root / 'bin' / 'wine')
    lock['wineserver_sha256'] = file_sha256(root / 'bin' / 'wineserver')
    lock['mf_sha256'] = file_sha256(root / 'lib' / 'wine' / 'x86_64-windows' / 'mf.dll')
    lock['runner_tree_sha256'] = tree_digest(root)
    return f'Wine-Proton {tag}'


def main():
    parser = argparse.ArgumentParser(description='Update pinned DXVK and Wine-Proton hashes in versions.lock.json')
    parser.add_argument('--dxvk', action='store_true', help='Check/update DXVK')
    parser.add_argument('--wine', action='store_true', help='Check/update Wine-Proton')
    parser.add_argument('--check-only', action='store_true', help='Only report available updates without writing')
    args = parser.parse_args()

    want_dxvk = args.dxvk or not (args.dxvk or args.wine)
    want_wine = args.wine or not (args.dxvk or args.wine)
    lock = json.loads(LOCK_PATH.read_text())

    if args.check_only:
        if want_dxvk:
            found = latest_dxvk()
            print('dxvk:', found[0] if found else 'none', 'current:', lock['dxvk_version'])
        if want_wine:
            found = latest_wine_proton()
            print('wine-proton:', found[0] if found else 'none', 'current:', lock['runner_version'])
        return 0

    changes = []
    with tempfile.TemporaryDirectory(prefix='dep-update-') as tmp:
        tmp_path = Path(tmp)
        if want_dxvk:
            sub = tmp_path / 'dxvk'
            sub.mkdir()
            msg = update_dxvk(lock, sub)
            if msg:
                changes.append(msg)
        if want_wine:
            sub = tmp_path / 'wine'
            sub.mkdir()
            msg = update_wine(lock, sub)
            if msg:
                changes.append(msg)

    if not changes:
        print('No updates available.')
        return 0

    LOCK_PATH.write_text(json.dumps(lock, indent=2) + '\n')
    summary = ', '.join(changes)
    print(f'Updated versions.lock.json: {summary}')
    if os.environ.get('GITHUB_OUTPUT'):
        with open(os.environ['GITHUB_OUTPUT'], 'a') as f:
            f.write(f'summary={summary}\n')
            f.write('updated=true\n')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
