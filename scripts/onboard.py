"""One-command setup for new users: fetch, configure, install, check, add a menu entry."""
import datetime
import json
import re
import os
from pathlib import Path
import subprocess
import sys
from common import LOCK, ROOT, digest, load, owned, tested
from exports import default_dir
import fetch
import gpuinfo

UDEV_RULE = ROOT/'config/70-creality-pika.rules'


def data_home():
    return Path(os.environ.get('XDG_DATA_HOME') or Path.home()/'.local/share')


def downloads_dir():
    try:
        out = subprocess.run(['xdg-user-dir', 'DOWNLOAD'], capture_output=True, text=True, timeout=5).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        out = ''
    return Path(out) if out and Path(out).is_absolute() else Path.home()/'Downloads'


def installer_version(path):
    """Version from a CrealityScan_win_<version>.exe name, as a sortable tuple (or None)."""
    m = re.search(r'crealityscan[_ -]win[_ -]v?(\d+(?:\.\d+)*)', Path(path).name, re.I)
    return tuple(int(x) for x in m[1].split('.')) if m else None


def find_installer(allow_untested=False):
    """The newest tested CrealityScan installer in Downloads or home (matched by checksum);
    with allow_untested, the newest installer by version in its file name."""
    found = []
    # xdg-user-dir answers $HOME when no Downloads folder is configured.
    for folder in dict.fromkeys((downloads_dir(), Path.home()/'Downloads', Path.home())):
        try:
            found += [p for p in folder.iterdir() if p.suffix.lower() == '.exe'
                      and 'crealityscan' in p.name.lower() and p.is_file()]
        except OSError:
            continue
    order = {r['installer_sha256']: i for i, r in enumerate(LOCK['crealityscan_tested'])}
    known = sorted(((order[h], p) for p in sorted(found) if (h := digest(p)) in order), key=lambda x: x[0])
    if known and not allow_untested:
        return known[0][1]
    versioned = sorted((v, p) for p in found if (v := installer_version(p)))
    if allow_untested and versioned:
        return versioned[-1][1]
    return known[0][1] if known else None


def detect_gpu():
    """Detect with the system interpreter: its libraries match what the app uses
    (another Python's bundled libdrm can report a generic AMD board name)."""
    system = Path('/usr/bin/python3')
    if not system.exists():
        return gpuinfo.detect()
    out = subprocess.run([str(system), '-I', str(ROOT/'scripts/gpuinfo.py')], capture_output=True, text=True, timeout=60)
    return out.stdout.strip() or None


def desktop_quote(arg):
    """Quote one Exec argument per the Desktop Entry specification."""
    arg = str(arg).replace('%', '%%')
    if not any(ch in arg for ch in ' \t\n"\'\\><~|&;$*?#()`'):
        return arg
    inner = ''.join('\\'+ch if ch in '"`$\\' else ch for ch in arg)
    return '"' + inner.replace('\\', '\\\\') + '"'


def app_icon(config):
    """Extract CrealityScan's own icon from the user's installed CrealityScan.exe into
    the data folder (no vendor artwork is stored in this repository). 'scanner' if none."""
    import pe_exports
    try:
        c = load(config)
        exe = c['prefix']/'drive_c/Program Files/CrealityScan/CrealityScan.exe'
        png = pe_exports.largest_icon_png(exe.read_bytes())
        if not png:
            return 'scanner'
        icon = data_home()/'crealityscan-linux/crealityscan.png'
        icon.parent.mkdir(parents=True, exist_ok=True)
        tmp = icon.with_suffix('.tmp'); tmp.write_bytes(png); tmp.replace(icon)
        return str(icon)
    except (OSError, ValueError, KeyError, RuntimeError):
        return 'scanner'


def desktop_entry(config, folder=None, icon='scanner'):
    folder = Path(folder or data_home()/'applications'); folder.mkdir(parents=True, exist_ok=True)
    path = folder/'crealityscan-linux.desktop'
    python = '/usr/bin/python3' if Path('/usr/bin/python3').exists() else sys.executable
    command = [python, ROOT/'scripts/creality.py', '--config', Path(config).resolve(), 'launch', '--mode', 'usb']
    path.write_text('\n'.join([
        '[Desktop Entry]', 'Type=Application', 'Name=CrealityScan',
        'Comment=3D scanning with supported Creality scanners (CrealityScan in a Linux sandbox)',
        'Exec=' + ' '.join(desktop_quote(a) for a in command),
        'Icon=' + str(icon), 'Terminal=false', 'StartupNotify=true', 'StartupWMClass=crealityscan.exe', 'SingleMainWindow=true',
        'Categories=Graphics;3DGraphics;', 'Actions=offline;', '',
        '[Desktop Action offline]', 'Name=Open offline (no internet access)',
        'Exec=' + ' '.join(desktop_quote(a) for a in [*command, '--offline']), '']))
    return path


def udev_rule_installed():
    for folder in (Path('/etc/udev/rules.d'), Path('/usr/lib/udev/rules.d'), Path('/lib/udev/rules.d')):
        try:
            for p in folder.glob('*.rules'):
                txt = p.read_text(errors='replace')
                if '2bc5' in txt and ('0c0b' in txt or '069c' in txt):
                    return True
        except OSError:
            continue
    return False


def other_gpu_present(drm=Path('/sys/class/drm')):
    """True when an Intel or AMD GPU is also present, e.g. a hybrid laptop."""
    for card in drm.glob('card*'):
        try:
            if card.name[4:].isdigit() and (card/'device/vendor').read_text().strip() in ('0x8086', '0x1002'):
                return True
        except OSError:
            continue
    return False


def write_config(path, gpu_name, installer, allow_untested=False):
    base = data_home()/'crealityscan-linux'
    runtime = base/'runtime'
    c = json.loads((ROOT/'config/config.example.json').read_text())
    c.update(runner=str(fetch.runner(runtime)), dxvk_dir=str(fetch.dxvk(runtime)),
             installer=str(installer), data_dir=str(base/'data'), exports_dir=str(default_dir()),
             gpu_name=gpu_name, allow_untested_version=allow_untested)
    if 'nvidia' in gpu_name.lower() and other_gpu_present():
        # On hybrid laptops apps render on the Intel/AMD GPU unless PRIME render
        # offload is requested for the NVIDIA one.
        c['environment'] = {'__NV_PRIME_RENDER_OFFLOAD': '1', '__GLX_VENDOR_LIBRARY_NAME': 'nvidia'}
    with open(path, 'x') as f:
        json.dump(c, f, indent=2); f.write('\n')
    print('Created', path, flush=True)


def prepare(config, installer=None, gpu_name=None, allow_untested=False):
    """Return a loaded config, creating it (and downloading pinned inputs) if needed."""
    if Path(config).exists():
        print('Using existing config', config, flush=True)
        return load(config)
    installer = Path(installer).expanduser().resolve() if installer else find_installer(allow_untested)
    versions = ', '.join(r['version'] for r in LOCK['crealityscan_tested'])
    if not installer:
        raise RuntimeError(f'No CrealityScan installer found in Downloads. Download CrealityScan for Windows '
                           f'(tested: {versions}) from Creality, then rerun setup (or pass --installer PATH)')
    release = tested('installer', digest(installer))
    if not release and not allow_untested:
        raise RuntimeError(f'{installer.name} is not a tested CrealityScan installer (tested: {versions}). '
                           'Rerun setup with --allow-untested to try it anyway.')
    print('CrealityScan:', release['version'] + ' (tested)' if release else 'UNTESTED version', flush=True)
    gpu_name = gpu_name or detect_gpu()
    if not gpu_name:
        raise RuntimeError('No OpenCL GPU found. Install your GPU OpenCL driver (docs/SETUP.md), '
                           'or pass --gpu-name with your GPU model')
    print('GPU:', gpu_name, '| Installer:', installer, flush=True)
    write_config(config, gpu_name, installer, allow_untested and not release)
    return load(config)


def set_aside_incomplete(c):
    """Move aside an install setup cannot use: a populated prefix with no saved
    baseline (a failed earlier attempt, or one made from another copy of this
    project). Only folders carrying this project's ownership marker are moved;
    nothing is deleted. Scans and projects live in the exports folder."""
    from integrity import installation_path
    data, prefix = c['data_dir'], c['prefix']
    if installation_path(c).exists() or not (data/'community-owner.json').is_file() \
            or prefix.is_symlink() or not prefix.is_dir() or not any(prefix.iterdir()):
        return None
    lock = owned(c)  # refuses while another session holds this install
    try:
        aside = data.with_name(f'{data.name}.previous-{datetime.datetime.now():%Y%m%d-%H%M%S}')
        os.rename(data, aside)
    finally:
        lock.close()
    print(f'An earlier install that setup could not verify (unfinished, or made from another copy of\n'
          f'this project) was moved aside to {aside}.\n'
          f'Your scans in {c["exports_dir"]} are not affected. Delete it once setup has finished.', flush=True)
    return aside


def retire_stale(c):
    """After an update with different helpers, an existing install no longer matches
    its trusted baseline. Move it aside together with its baseline (nothing is
    deleted) so setup installs fresh. Scans and projects live in the exports folder."""
    from integrity import installation_path
    baseline, data = installation_path(c), c['data_dir']
    manifest = ROOT/'build/manifest.json'
    if not baseline.is_file() or not manifest.is_file() or not data.is_dir() or data.is_symlink():
        return None
    if json.loads(baseline.read_text()).get('build') == json.loads(manifest.read_text()):
        return None
    lock = owned(c)
    try:
        aside = data.with_name(f'{data.name}.previous-{datetime.datetime.now():%Y%m%d-%H%M%S}')
        os.rename(data, aside)
        os.rename(baseline, aside/'trusted-baseline.json')
    finally:
        lock.close()
    print(f'This update changes the helper programs, so CrealityScan is reinstalled. The previous install\n'
          f'was moved to {aside}; delete it once the new one works. Scans in {c["exports_dir"]} are untouched.', flush=True)
    return aside


def helpers(c, build):
    """Use built or prebuilt helpers already in build/, else fetch pinned ones, else build."""
    manifest = ROOT/'build/manifest.json'
    if manifest.exists() and all(digest(ROOT/'build'/n) == h for n, h in json.loads(manifest.read_text()).items()):
        return
    if LOCK.get('helpers'):
        fetch.helpers(data_home()/'crealityscan-linux/runtime')
    else:
        print('No prebuilt helpers are pinned yet; building from source', flush=True)
        build(c)


def finish(config):
    entry = desktop_entry(config, icon=app_icon(config))
    print('Menu entry:', entry, flush=True)
    if not udev_rule_installed():
        print('\nOne step needs your password: let your user access the scanner, then replug it:\n'
              f'  sudo cp {UDEV_RULE} /etc/udev/rules.d/ && sudo udevadm control --reload', flush=True)
    print('\nDone. Open "CrealityScan" from your app menu with the scanner connected.', flush=True)
