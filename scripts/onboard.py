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
from integrity import tree_digest

UDEV_RULE = ROOT/'config/70-creality-pika.rules'
SDK_STOCK_REL = 'drive_c/Program Files/CrealityScan/CrealityScan_Data/Plugins/x86_64/OrbbecSDK-stock.dll'
SETTINGS_REL = Path('AppData/Local/Creality/CrealityScan/settings.dat')
MAX_SETTINGS_BYTES = 1024 * 1024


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


def detect_gpu(extra_env=None):
    """Detect with the system interpreter: its libraries match what the app uses
    (another Python's bundled libdrm can report a generic AMD board name)."""
    system = Path('/usr/bin/python3')
    if not system.exists():
        return gpuinfo.detect()
    env = {**os.environ, **extra_env} if extra_env else None
    out = subprocess.run([str(system), '-I', str(ROOT/'scripts/gpuinfo.py')],
                         capture_output=True, text=True, timeout=60, env=env)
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


def write_config(path, gpu_name, installer, allow_untested=False, extra_env=None):
    base = data_home()/'crealityscan-linux'
    runtime = base/'runtime'
    c = json.loads((ROOT/'config/config.example.json').read_text())
    c.update(runner=str(fetch.runner(runtime)), dxvk_dir=str(fetch.dxvk(runtime)),
             installer=str(installer), data_dir=str(base/'data'), exports_dir=str(default_dir()),
             gpu_name=gpu_name, allow_untested_version=allow_untested)
    env = dict(c.get('environment', {}))
    if extra_env:
        env.update(extra_env)
    if 'nvidia' in gpu_name.lower() and other_gpu_present():
        # On hybrid laptops apps render on the Intel/AMD GPU unless PRIME render
        # offload is requested for the NVIDIA one.
        env.update({'__NV_PRIME_RENDER_OFFLOAD': '1', '__GLX_VENDOR_LIBRARY_NAME': 'nvidia'})
    c['environment'] = env
    with open(path, 'x') as f:
        json.dump(c, f, indent=2); f.write('\n')
    print('Created', path, flush=True)


def _validate_installer(path, allow_untested=False):
    versions = ', '.join(r['version'] for r in LOCK['crealityscan_tested'])
    if not path.is_file():
        raise RuntimeError(f'Installer not found: {path}')
    release = tested('installer', digest(path))
    if not release and not allow_untested:
        raise RuntimeError(f'{path.name} is not a tested CrealityScan installer (tested: {versions}). '
                           'Rerun setup with --allow-untested to try it anyway.')
    return release


def _update_existing_config(config, installer=None, gpu_name=None, allow_untested=False):
    raw = json.loads(Path(config).read_text())
    changed = False
    order = {r['installer_sha256']: i for i, r in enumerate(LOCK['crealityscan_tested'])}
    cur = Path(raw['installer']).expanduser() if raw.get('installer') else None
    cur_hash = digest(cur) if cur and cur.is_file() else None
    cur_rank = order.get(cur_hash) if cur_hash else None

    if installer:
        cand = Path(installer).expanduser().resolve()
        release = _validate_installer(cand, allow_untested)
        new_untested = bool(allow_untested and not release)
        if str(cand) != raw.get('installer') or new_untested != bool(raw.get('allow_untested_version', False)):
            print('Updating installer in', config, 'to', cand.name,
                  f'({release["version"]})' if release else '(UNTESTED)', flush=True)
            raw['installer'] = str(cand)
            raw['allow_untested_version'] = new_untested
            changed = True
    else:
        found = find_installer(allow_untested)
        if found:
            found_hash = digest(found)
            found_rank = order.get(found_hash)
            found_ver = installer_version(found) or ()
            cur_ver = installer_version(cur) if cur else None
            not_downgrade = cur_ver is None or found_ver >= cur_ver
            newer_tested = found_rank is not None and ((cur_rank is not None and found_rank < cur_rank) or
                                                       (cur_rank is None and not_downgrade))
            newer_untested = (allow_untested and found_rank is None and found_hash != cur_hash and
                              (not cur or not cur.is_file() or found_ver > (cur_ver or ())))
            if newer_tested or newer_untested:
                release = tested('installer', found_hash)
                print('Updating installer in', config, 'to', found.name,
                      f'({release["version"]})' if release else '(UNTESTED)', flush=True)
                raw['installer'] = str(found)
                raw['allow_untested_version'] = bool(allow_untested and not release)
                changed = True

    if gpu_name and gpu_name != raw.get('gpu_name'):
        raw['gpu_name'] = gpu_name
        changed = True

    runtime = data_home()/'crealityscan-linux'/'runtime'
    cur_runner = Path(raw['runner']).expanduser() if raw.get('runner') else None
    expected_runner = LOCK['runner_archive_url'].rsplit('/', 1)[-1].removesuffix('.tar.xz')
    if cur_runner and (cur_runner.parent == runtime or cur_runner.exists()) and (
            cur_runner.name != expected_runner or not cur_runner.exists()
            or tree_digest(cur_runner) != LOCK['runner_tree_sha256']):
        new_runner = str(fetch.runner(runtime))
        if new_runner != raw.get('runner'):
            print('Updating Wine runner in', config, 'to', LOCK['runner_version'], flush=True)
            raw['runner'] = new_runner
            changed = True

    cur_dxvk = Path(raw['dxvk_dir']).expanduser() if raw.get('dxvk_dir') else None
    dxvk_ok = cur_dxvk and cur_dxvk.is_dir() and all(
        (cur_dxvk/n).is_file() and digest(cur_dxvk/n) == h for n, h in LOCK['dxvk'].items())
    if cur_dxvk and (cur_dxvk.parent.parent == runtime or cur_dxvk.exists()) and not dxvk_ok:
        new_dxvk = str(fetch.dxvk(runtime))
        if new_dxvk != raw.get('dxvk_dir'):
            print('Updating DXVK in', config, 'to', LOCK['dxvk_version'], flush=True)
            raw['dxvk_dir'] = new_dxvk
            changed = True

    if changed:
        tmp = Path(config).with_suffix('.tmp')
        tmp.write_text(json.dumps(raw, indent=2) + '\n')
        tmp.replace(config)


def prepare(config, installer=None, gpu_name=None, allow_untested=False):
    """Return a loaded config, creating or updating it (and downloading pinned inputs) if needed."""
    if Path(config).exists():
        print('Using existing config', config, flush=True)
        _update_existing_config(config, installer, gpu_name, allow_untested)
        return load(config)
    installer = Path(installer).expanduser().resolve() if installer else find_installer(allow_untested)
    versions = ', '.join(r['version'] for r in LOCK['crealityscan_tested'])
    if not installer:
        raise RuntimeError(f'No CrealityScan installer found in Downloads. Download CrealityScan for Windows '
                           f'(tested: {versions}) from Creality, then rerun setup (or pass --installer PATH)')
    release = _validate_installer(installer, allow_untested)
    print('CrealityScan:', release['version'] + ' (tested)' if release else 'UNTESTED version', flush=True)
    extra_env = {k: os.environ[k] for k in ('RUSTICL_ENABLE', 'AMD_DEBUG') if os.environ.get(k)}
    gpu_name = gpu_name or detect_gpu()
    if not gpu_name:
        gpu_name = detect_gpu({'RUSTICL_ENABLE': 'radeonsi'})
        if gpu_name:
            extra_env['RUSTICL_ENABLE'] = 'radeonsi'
            if any(k in gpu_name.lower() for k in ('tahiti', 'hd 7900', 'r9 200')):
                extra_env.setdefault('AMD_DEBUG', 'usellvm')
            print('Enabled Mesa Rusticl for AMD OpenCL:', extra_env, flush=True)
    if not gpu_name:
        raise RuntimeError('No OpenCL GPU found. Install your GPU OpenCL driver (docs/SETUP.md), '
                           'or pass --gpu-name with your GPU model')
    print('GPU:', gpu_name, '| Installer:', installer, flush=True)
    write_config(config, gpu_name, installer, allow_untested and not release, extra_env=extra_env)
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
    """After a helper or CrealityScan version update, move an existing install aside
    together with its baseline (nothing is deleted) so setup installs fresh. Scans
    and projects live in the exports folder."""
    from integrity import installation_path
    baseline, data = installation_path(c), c['data_dir']
    manifest = ROOT/'build/manifest.json'
    if not baseline.is_file() or not manifest.is_file() or not data.is_dir() or data.is_symlink():
        return None
    meta = json.loads(baseline.read_text())
    helpers_changed = meta.get('build') != json.loads(manifest.read_text())
    version_changed = False
    target_version = None
    inst = c.get('installer')
    installed_sdk = (meta.get('files') or {}).get(SDK_STOCK_REL)
    if inst and Path(inst).is_file() and installed_sdk:
        target = tested('installer', digest(inst))
        if target:
            version_changed = installed_sdk != target['sdk_sha256']
            target_version = target['version']
        elif tested('sdk', installed_sdk):
            version_changed = True
            target_version = Path(inst).name
    if not helpers_changed and not version_changed:
        return None
    lock = owned(c)
    try:
        aside = data.with_name(f'{data.name}.previous-{datetime.datetime.now():%Y%m%d-%H%M%S}')
        os.rename(data, aside)
        os.rename(baseline, aside/'trusted-baseline.json')
    finally:
        lock.close()
    if version_changed and not helpers_changed:
        reason = f'Upgrading CrealityScan to {target_version}, so CrealityScan is reinstalled.'
    else:
        reason = 'This update changes the helper programs, so CrealityScan is reinstalled.'
    print(f'{reason} The previous install\n'
          f'was moved to {aside}; delete it once the new one works. Scans in {c["exports_dir"]} are untouched.', flush=True)
    return aside


def _major_version(ver):
    if isinstance(ver, tuple) and ver:
        return ver[0]
    if isinstance(ver, str):
        m = re.match(r'\s*v?(\d+)', ver)
        if m:
            return int(m[1])
    return None


def _previous_major(previous_data):
    baseline = Path(previous_data)/'trusted-baseline.json'
    if baseline.is_file() and not baseline.is_symlink():
        try:
            meta = json.loads(baseline.read_text())
            old_sdk = (meta.get('files') or {}).get(SDK_STOCK_REL)
            release = tested('sdk', old_sdk) if old_sdk else None
            if release:
                return _major_version(release.get('version'))
        except (OSError, ValueError, TypeError):
            pass
    return None


def _target_major(c):
    inst = c.get('installer')
    if inst and Path(inst).is_file():
        release = tested('installer', digest(inst))
        if release:
            return _major_version(release.get('version'))
        return _major_version(installer_version(inst))
    return None


def migrate_settings(c, previous_data):
    """Carry CrealityScan's user settings.dat across same-major upgrades and
    helper updates so onboarding dialogs and preferences do not reset."""
    if not previous_data:
        return []
    prev_users = Path(previous_data)/'prefix/drive_c/users'
    new_users = Path(c['prefix'])/'drive_c/users'
    if prev_users.is_symlink() or not prev_users.is_dir() or new_users.is_symlink() or not new_users.is_dir():
        return []
    old_major = _previous_major(previous_data)
    new_major = _target_major(c)
    if old_major is not None and new_major is not None and old_major != new_major:
        print(f'Major CrealityScan version changed ({old_major}.x -> {new_major}.x); starting with fresh settings.', flush=True)
        return []
    migrated = []
    for entry in sorted(prev_users.iterdir()):
        if entry.name == 'Public' or entry.is_symlink() or not entry.is_dir():
            continue
        dst_user = new_users/entry.name
        if dst_user.is_symlink() or not dst_user.is_dir():
            continue
        src = entry/SETTINGS_REL
        if src.is_symlink() or not src.is_file():
            continue
        try:
            if src.lstat().st_size > MAX_SETTINGS_BYTES:
                continue
            raw = src.read_bytes()
            parsed = json.loads(raw.decode('utf-8'))
            if not isinstance(parsed, dict):
                continue
            if old_major is None and new_major is not None:
                app_major = _major_version(parsed.get('AppLastLaunchVersion'))
                if app_major is not None and app_major != new_major:
                    print(f'Major CrealityScan version changed ({app_major}.x -> {new_major}.x); starting with fresh settings.', flush=True)
                    return []
            dst = dst_user/SETTINGS_REL
            if dst.exists() or dst.is_symlink():
                continue
            dst.parent.mkdir(parents=True, exist_ok=True)
            dst.write_bytes(raw)
            migrated.append(entry.name)
        except (OSError, ValueError, TypeError):
            continue
    if migrated:
        print('Preserved CrealityScan settings from previous install.', flush=True)
    return migrated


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
