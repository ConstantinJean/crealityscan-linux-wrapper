"""Setup helpers and pinned downloads, using local files instead of the network."""
import io
import json
import os
from pathlib import Path
import sys
import tarfile
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT/'scripts'))
import common
import fetch
import integrity
import onboard


def sha(path):
    return common.digest(path)


def tar(path, members):
    with tarfile.open(path, 'w:gz') as t:
        for name, data in members.items():
            info = tarfile.TarInfo(name)
            if data is None:
                info.type = tarfile.DIRTYPE
                t.addfile(info)
            elif isinstance(data, tuple):
                info.type = tarfile.SYMTYPE; info.linkname = data[1]
                t.addfile(info)
            else:
                info.size = len(data); t.addfile(info, io.BytesIO(data))
    return path


class FetchTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def test_download_checks_hash_before_keeping_file(self):
        src = self.root/'pkg.tar.gz'; src.write_bytes(b'archive')
        out = self.root/'downloads'
        with self.assertRaisesRegex(RuntimeError, 'Checksum'):
            fetch.download(src.as_uri(), '0'*64, out)
        self.assertEqual(list(out.iterdir()), [])
        self.assertEqual(fetch.download(src.as_uri(), sha(src), out).read_bytes(), b'archive')

    def test_unpack_refuses_escapes_and_unexpected_layout(self):
        for members in ({'top/../../evil': b'x'}, {'/abs': b'x'}, {'top/link': ('sym', '/etc/passwd')},
                        {'top/a': b'x', 'other/b': b'y'}):
            with self.subTest(members=list(members)):
                archive = tar(self.root/'a.tar.gz', members)
                with self.assertRaises(Exception):
                    fetch.unpack(archive, self.root, 'top')
                self.assertFalse((self.root/'top').exists())
        self.assertFalse((self.root.parent/'evil').exists())
        archive = tar(self.root/'a.tar.gz', {'top': None, 'top/a': b'x', 'top/l': ('sym', 'a')})
        self.assertEqual((fetch.unpack(archive, self.root, 'top')/'l').read_bytes(), b'x')

    def helper_archive(self, extra=None, tamper=False):
        files = {n: n.encode() for n in fetch.BUILD_NAMES}
        manifest = {n: common.hashlib.sha256(d).hexdigest() for n, d in files.items()}
        if tamper:
            files['mf.dll'] = b'changed'
        members = {'manifest.json': json.dumps(manifest).encode(), **files,
                   'licenses/libyuv-copyright': b'BSD', **(extra or {})}
        return tar(self.root/'helpers.tar.gz', members)

    def test_prebuilt_helpers_checked_against_pin_and_manifest(self):
        build = self.root/'build'
        for kwargs, error in (({'extra': {'evil.so': b'x'}}, 'Unexpected'), ({'extra': {'licenses/a/b': b'x'}}, 'Unexpected'),
                              ({'tamper': True}, 'manifest')):
            with self.subTest(error=error):
                archive = self.helper_archive(**kwargs)
                pin = {'url': archive.as_uri(), 'sha256': sha(archive), 'version': 'test'}
                with patch.dict(fetch.LOCK, {'helpers': pin}), self.assertRaisesRegex(RuntimeError, error):
                    fetch.helpers(self.root/f'runtime-{len(error)}-{kwargs!r:.12}', build)
                self.assertFalse(build.exists())
        archive = self.helper_archive()
        pin = {'url': archive.as_uri(), 'sha256': sha(archive), 'version': 'test'}
        with patch.dict(fetch.LOCK, {'helpers': pin}):
            with self.assertRaisesRegex(RuntimeError, 'Checksum'), \
                 patch.dict(fetch.LOCK, {'helpers': dict(pin, sha256='0'*64)}):
                fetch.helpers(self.root/'runtime-bad', build)
            fetch.helpers(self.root/'runtime', build)
        self.assertEqual((build/'mf.dll').read_bytes(), b'mf.dll')
        self.assertEqual((build/'licenses/libyuv-copyright').read_bytes(), b'BSD')
        self.assertEqual(sorted(json.loads((build/'manifest.json').read_text())), sorted(fetch.BUILD_NAMES))


class OnboardTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def tested(self, *paths):
        return patch.dict(onboard.LOCK, {'crealityscan_tested': [
            {'version': f'9.{i}', 'installer_sha256': sha(p), 'sdk_sha256': str(i)*64} for i, p in enumerate(paths)]})

    def test_installer_found_by_checksum_only(self):
        downloads = self.root/'Downloads'; downloads.mkdir()
        (downloads/'CrealityScan_win_4.3.3.exe').write_bytes(b'not the installer')
        real = downloads/'CrealityScan_win_4.3.3 (1).exe'; real.write_bytes(b'installer')
        with patch('onboard.downloads_dir', return_value=downloads), self.tested(real):
            self.assertEqual(onboard.find_installer(), real)
        with patch('onboard.downloads_dir', return_value=downloads), \
             patch.dict(onboard.LOCK, {'crealityscan_tested': []}), \
             patch.dict(os.environ, {'HOME': str(self.root/'home')}):
            self.assertIsNone(onboard.find_installer())

    def test_newest_tested_first_and_untested_only_on_request(self):
        downloads = self.root/'Downloads'; downloads.mkdir()
        old = downloads/'CrealityScan_win_4.3.2.exe'; old.write_bytes(b'old')
        new = downloads/'CrealityScan_win_4.3.3.exe'; new.write_bytes(b'new')
        future = downloads/'CrealityScan_win_4.10.0.exe'; future.write_bytes(b'future')
        with patch('onboard.downloads_dir', return_value=downloads), \
             patch.dict(os.environ, {'HOME': str(self.root/'home')}), self.tested(new, old):
            self.assertEqual(onboard.find_installer(), new)
            self.assertEqual(onboard.find_installer(allow_untested=True), future)
        self.assertEqual(onboard.installer_version('CrealityScan_win_4.10.0 (1).exe'), (4, 10, 0))
        self.assertIsNone(onboard.installer_version('setup.exe'))

    def test_desktop_entry_quotes_paths(self):
        self.assertEqual(onboard.desktop_quote('/plain/path'), '/plain/path')
        self.assertEqual(onboard.desktop_quote('/a b/100%'), '"/a b/100%%"')
        self.assertEqual(onboard.desktop_quote('/a $b'), '"/a \\\\$b"')
        config = self.root/'my config.json'
        entry = onboard.desktop_entry(config, self.root/'applications').read_text()
        exec_line = next(l for l in entry.splitlines() if l.startswith('Exec='))
        self.assertIn(f'"{config}" launch --mode usb', exec_line)
        self.assertIn('StartupNotify=true', entry)

    def test_missing_installer_and_gpu_explained(self):
        with patch('onboard.find_installer', return_value=None), \
             self.assertRaisesRegex(RuntimeError, 'Downloads'):
            onboard.prepare(self.root/'config.json')
        installer = self.root/'setup.exe'; installer.write_bytes(b'installer')
        with self.assertRaisesRegex(RuntimeError, '--allow-untested'):
            onboard.prepare(self.root/'config.json', installer)
        with self.tested(installer), \
             patch('onboard.detect_gpu', return_value=None), \
             self.assertRaisesRegex(RuntimeError, 'OpenCL'):
            onboard.prepare(self.root/'config.json', installer)
        self.assertFalse((self.root/'config.json').exists())

    def test_rusticl_fallback_enabled_for_amd_gpu(self):
        installer = self.root/'CrealityScan_win_4.3.5.exe'; installer.write_bytes(b'installer')
        cfg = self.root/'config.json'
        def fake_detect(extra_env=None):
            if extra_env and extra_env.get('RUSTICL_ENABLE') == 'radeonsi':
                return 'AMD Radeon R9 200 / HD 7900 Series'
            return None
        with self.tested(installer), \
             patch('onboard.detect_gpu', side_effect=fake_detect), \
             patch('onboard.fetch.runner', return_value=self.root/'runner'), \
             patch('onboard.fetch.dxvk', return_value=self.root/'dxvk'), \
             patch.dict(os.environ, {'XDG_DATA_HOME': str(self.root/'share')}, clear=False):
            os.environ.pop('RUSTICL_ENABLE', None)
            os.environ.pop('AMD_DEBUG', None)
            loaded = onboard.prepare(cfg, installer)
        self.assertEqual(loaded['gpu_name'], 'AMD Radeon R9 200 / HD 7900 Series')
        self.assertEqual(loaded['environment'], {'RUSTICL_ENABLE': 'radeonsi', 'AMD_DEBUG': 'usellvm'})


class NvidiaTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def test_nvidia_device_nodes_passed_to_sandbox(self):
        dev = self.root/'dev'
        for name in ('dri', 'nvidia-caps'):
            (dev/name).mkdir(parents=True)
        for name in ('nvidia0', 'nvidiactl', 'nvidia-uvm', 'video0', 'kfd-not'):
            (dev/name).write_text('')
        self.assertEqual([p.name for p in common.gpu_devices(dev)],
                         ['dri', 'nvidia-caps', 'nvidia-uvm', 'nvidia0', 'nvidiactl'])

    def drm(self, *vendors):
        drm = self.root/('drm-' + '-'.join(vendors))
        for i, vendor in enumerate(vendors):
            (drm/f'card{i}/device').mkdir(parents=True)
            (drm/f'card{i}/device/vendor').write_text(vendor + '\n')
            (drm/f'card{i}-eDP-1').mkdir()
        return drm

    def test_prime_offload_only_for_hybrid_nvidia(self):
        self.assertTrue(onboard.other_gpu_present(self.drm('0x10de', '0x8086')))
        self.assertFalse(onboard.other_gpu_present(self.drm('0x10de')))
        installer = self.root/'setup.exe'; installer.write_bytes(b'x')
        for gpu, hybrid, expected in (('NVIDIA T600 Laptop GPU', True, '1'), ('NVIDIA T600 Laptop GPU', False, None),
                                      ('AMD Radeon RX 6800 XT', True, None)):
            with self.subTest(gpu=gpu, hybrid=hybrid):
                config = self.root/f'{gpu}-{hybrid}.json'
                with patch('onboard.fetch.runner', return_value=self.root/'runner'), \
                     patch('onboard.fetch.dxvk', return_value=self.root/'dxvk'), \
                     patch('onboard.other_gpu_present', return_value=hybrid), \
                     patch.dict(os.environ, {'XDG_DATA_HOME': str(self.root/'share')}):
                    onboard.write_config(config, gpu, installer)
                env = json.loads(config.read_text())['environment']
                self.assertEqual(env.get('__NV_PRIME_RENDER_OFFLOAD'), expected)
                self.assertTrue(set(env) <= common.ENV_KEYS)


class RerunTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        for name, path in (('TRUST_ROOT', self.root/'trust'), ('LEGACY_TRUST_ROOT', self.root/'checkout/.local-trust')):
            patched = patch.object(integrity, name, path); patched.start(); self.addCleanup(patched.stop)

    def config(self):
        data = self.root/'share/data'
        return {'data_dir': data, 'prefix': data/'prefix', 'exports_dir': self.root/'Documents/CrealityScan'}

    def test_unfinished_install_moved_aside_not_deleted(self):
        c = self.config()
        common.owned(c, create=True).close()
        c['prefix'].mkdir(); (c['prefix']/'half-installed.txt').write_text('keep')
        aside = onboard.set_aside_incomplete(c)
        self.assertFalse(c['data_dir'].exists())
        self.assertEqual((aside/'prefix/half-installed.txt').read_text(), 'keep')
        self.assertTrue(aside.name.startswith('data.previous-'))
        self.assertIsNone(onboard.set_aside_incomplete(c))

    def test_finished_or_unowned_folders_left_alone(self):
        c = self.config()
        c['prefix'].mkdir(parents=True); (c['prefix']/'user-file').write_text('keep')
        self.assertIsNone(onboard.set_aside_incomplete(c))  # no ownership marker
        (c['data_dir']/'community-owner.json').write_text(json.dumps({'format': 1, 'owner': 'crealityscan-linux-community'}))
        baseline = integrity.installation_path(c); baseline.parent.mkdir(parents=True, exist_ok=True); baseline.write_text('{}')
        self.assertIsNone(onboard.set_aside_incomplete(c))  # finished install
        self.assertTrue((c['prefix']/'user-file').exists())

    def test_baseline_found_in_legacy_checkout_store(self):
        c = self.config()
        legacy = integrity.LEGACY_TRUST_ROOT/integrity.installation_path(c).name
        legacy.parent.mkdir(parents=True); legacy.write_text('{}')
        self.assertEqual(integrity.installation_path(c), legacy)
        current = integrity.TRUST_ROOT/legacy.name
        current.parent.mkdir(parents=True); current.write_text('{}')
        self.assertEqual(integrity.installation_path(c), current)

    def test_prepare_upgrades_existing_config_and_preserves_settings(self):
        downloads = self.root/'Downloads'; downloads.mkdir()
        old = downloads/'CrealityScan_win_4.3.4.exe'; old.write_bytes(b'old-installer')
        new = downloads/'CrealityScan_win_4.3.5.exe'; new.write_bytes(b'new-installer')
        untested = self.root/'CrealityScan_win_4.3.6.exe'; untested.write_bytes(b'untested-installer')
        cfg_path = self.root/'config.local.json'
        cfg = json.loads((ROOT/'config/config.example.json').read_text())
        cfg.update(
            runner=str(self.root/'runner'), dxvk_dir=str(self.root/'dxvk'),
            installer=str(old), data_dir=str(self.root/'share/data'),
            exports_dir=str(self.root/'Documents/CrealityScan'),
            gpu_name='Custom GPU', display='isolated',
            environment={'RUSTICL_ENABLE': 'radeonsi', 'AMD_DEBUG': 'usellvm'},
        )
        cfg_path.write_text(json.dumps(cfg))
        tested_list = [
            {'version': '4.3.5', 'installer_sha256': sha(new), 'sdk_sha256': '5'*64},
            {'version': '4.3.4', 'installer_sha256': sha(old), 'sdk_sha256': '4'*64},
        ]
        with patch.dict(onboard.LOCK, {'crealityscan_tested': tested_list}), \
             patch('onboard.downloads_dir', return_value=downloads), \
             patch.dict(os.environ, {'HOME': str(self.root/'home')}):
            loaded = onboard.prepare(cfg_path)
            self.assertEqual(loaded['installer'], new.resolve())
            self.assertEqual(loaded['gpu_name'], 'Custom GPU')
            self.assertEqual(loaded['display'], 'isolated')
            self.assertEqual(loaded['environment'], {'RUSTICL_ENABLE': 'radeonsi', 'AMD_DEBUG': 'usellvm'})
            # Does not downgrade when an older installer is also in Downloads.
            new.unlink()
            loaded2 = onboard.prepare(cfg_path)
            self.assertEqual(loaded2['installer'], new.resolve())
            # Explicit --installer refuses untested without --allow-untested, accepts with it.
            with self.assertRaisesRegex(RuntimeError, '--allow-untested'):
                onboard.prepare(cfg_path, installer=str(untested))
            loaded3 = onboard.prepare(cfg_path, installer=str(untested), allow_untested=True)
            self.assertEqual(loaded3['installer'], untested.resolve())
            self.assertTrue(loaded3['allow_untested_version'])

    def test_prepare_updates_runner_and_dxvk_when_lock_changes(self):
        runtime = self.root/'xdg/crealityscan-linux/runtime'
        old_runner = runtime/'wine-old'
        old_dxvk = runtime/'dxvk-old/x64'
        new_runner = runtime/'wine-new'
        new_dxvk = runtime/'dxvk-new/x64'
        old_runner.mkdir(parents=True); old_dxvk.mkdir(parents=True)
        new_runner.mkdir(parents=True); new_dxvk.mkdir(parents=True)
        installer = self.root/'CrealityScan_win_4.3.5.exe'; installer.write_bytes(b'inst')
        cfg_path = self.root/'config.local.json'
        cfg = json.loads((ROOT/'config/config.example.json').read_text())
        cfg.update(
            runner=str(old_runner), dxvk_dir=str(old_dxvk),
            installer=str(installer), data_dir=str(self.root/'share/data'),
            exports_dir=str(self.root/'Documents/CrealityScan'),
            gpu_name='Custom GPU',
        )
        cfg_path.write_text(json.dumps(cfg))
        lock_patch = {
            'runner_archive_url': 'https://example.invalid/wine-new.tar.xz',
            'runner_version': 'wine-new',
            'runner_tree_sha256': 'a'*64,
            'dxvk_version': 'v9.9.9',
            'dxvk': {'dxgi.dll': 'b'*64, 'd3d11.dll': 'c'*64},
            'crealityscan_tested': [{'version': '4.3.5', 'installer_sha256': sha(installer), 'sdk_sha256': '5'*64}],
        }
        with patch.dict(onboard.LOCK, lock_patch), \
             patch('onboard.data_home', return_value=self.root/'xdg'), \
             patch('onboard.fetch.runner', return_value=new_runner) as mock_runner, \
             patch('onboard.fetch.dxvk', return_value=new_dxvk) as mock_dxvk, \
             patch.dict(os.environ, {'HOME': str(self.root/'home')}):
            loaded = onboard.prepare(cfg_path)
        self.assertEqual(loaded['runner'], new_runner.resolve())
        self.assertEqual(loaded['dxvk_dir'], new_dxvk.resolve())
        mock_runner.assert_called_once_with(runtime)
        mock_dxvk.assert_called_once_with(runtime)

    def test_retire_stale_moves_aside_on_crealityscan_version_upgrade(self):
        old = self.root/'CrealityScan_win_4.3.4.exe'; old.write_bytes(b'old-installer')
        new = self.root/'CrealityScan_win_4.3.5.exe'; new.write_bytes(b'new-installer')
        tested_list = [
            {'version': '4.3.5', 'installer_sha256': sha(new), 'sdk_sha256': '5'*64},
            {'version': '4.3.4', 'installer_sha256': sha(old), 'sdk_sha256': '4'*64},
        ]
        c = self.config(); c['installer'] = old
        common.owned(c, create=True).close()
        c['prefix'].mkdir(); (c['prefix']/'marker.txt').write_text('4.3.4')
        manifest = json.loads((ROOT/'build/manifest.json').read_text())
        baseline = integrity.installation_path(c); baseline.parent.mkdir(parents=True, exist_ok=True)
        baseline.write_text(json.dumps({
            'schema': 2, 'build': manifest, 'files': {onboard.SDK_STOCK_REL: '4'*64}
        }))
        with patch.dict(onboard.LOCK, {'crealityscan_tested': tested_list}):
            # Same version: left alone.
            self.assertIsNone(onboard.retire_stale(c))
            self.assertTrue(c['data_dir'].exists())
            # Upgraded installer: moved aside together with baseline.
            c['installer'] = new
            aside = onboard.retire_stale(c)
            self.assertIsNotNone(aside)
            self.assertFalse(c['data_dir'].exists())
            self.assertFalse(baseline.exists())
            self.assertEqual((aside/'prefix/marker.txt').read_text(), '4.3.4')
            self.assertTrue((aside/'trusted-baseline.json').is_file())

    def test_migrate_settings_preserves_same_major_and_skips_major_or_corrupt(self):
        v44 = self.root/'CrealityScan_win_4.3.4.exe'; v44.write_bytes(b'v434')
        v45 = self.root/'CrealityScan_win_4.3.5.exe'; v45.write_bytes(b'v435')
        v50 = self.root/'CrealityScan_win_5.0.0.exe'; v50.write_bytes(b'v500')
        tested_list = [
            {'version': '4.3.5', 'installer_sha256': sha(v45), 'sdk_sha256': '5'*64},
            {'version': '4.3.4', 'installer_sha256': sha(v44), 'sdk_sha256': '4'*64},
        ]
        prev = self.root/'data.previous-20261213-190000'
        (prev/'trusted-baseline.json').parent.mkdir(parents=True, exist_ok=True)
        (prev/'trusted-baseline.json').write_text(json.dumps({
            'schema': 2, 'files': {onboard.SDK_STOCK_REL: '4'*64}
        }))
        prev_settings = prev/'prefix/drive_c/users/steamuser'/onboard.SETTINGS_REL
        prev_settings.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps({'ShowGetStart': False, 'Guide_FirstHomeGuide': False, 'AppLastLaunchVersion': '4.3.4'})
        prev_settings.write_text(payload)

        c = self.config(); c['installer'] = v45
        new_user = c['prefix']/'drive_c/users/steamuser'
        new_user.mkdir(parents=True, exist_ok=True)

        with patch.dict(onboard.LOCK, {'crealityscan_tested': tested_list}):
            # Same-major upgrade (4.3.4 -> 4.3.5): settings.dat preserved.
            self.assertEqual(onboard.migrate_settings(c, prev), ['steamuser'])
            self.assertEqual((new_user/onboard.SETTINGS_REL).read_text(), payload)
            # Re-running does not overwrite existing settings.dat.
            self.assertEqual(onboard.migrate_settings(c, prev), [])

            # Major version jump (4.3.4 -> 5.0.0): skipped.
            (new_user/onboard.SETTINGS_REL).unlink()
            c['installer'] = v50
            self.assertEqual(onboard.migrate_settings(c, prev), [])
            self.assertFalse((new_user/onboard.SETTINGS_REL).exists())

            # Corrupt JSON is skipped safely.
            c['installer'] = v45
            prev_settings.write_text('{not-json')
            self.assertEqual(onboard.migrate_settings(c, prev), [])
            self.assertFalse((new_user/onboard.SETTINGS_REL).exists())

            # Symlink settings.dat is refused.
            target = self.root/'outside.json'; target.write_text(payload)
            prev_settings.unlink(); prev_settings.symlink_to(target)
            self.assertEqual(onboard.migrate_settings(c, prev), [])
            self.assertFalse((new_user/onboard.SETTINGS_REL).exists())



class GpuNameTests(unittest.TestCase):
    def test_intel_reduced_to_vendor_others_kept(self):
        import gpuinfo
        self.assertEqual(gpuinfo.match_name('Intel(R) Arc(TM) Graphics'), 'Intel')
        self.assertEqual(gpuinfo.match_name('AMD Radeon RX 6800 XT'), 'AMD Radeon RX 6800 XT')
        self.assertEqual(gpuinfo.match_name('NVIDIA T600 Laptop GPU'), 'NVIDIA T600 Laptop GPU')
        self.assertIsNone(gpuinfo.match_name(None))


if __name__ == '__main__':
    unittest.main()
