# Ajazz AK980 V2 Manager - control software for the AJAZZ AK980 (V2) PRO keyboard
# Copyright (C) 2026 j0p3s. GPL-3.0-or-later (see LICENSE). Not affiliated with or endorsed by AJAZZ.
import hashlib
import io
import os
import sys
import tempfile
import unittest
import zipfile
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import bootstrap  # noqa: E402


class SafeMember(unittest.TestCase):
    def test_accepts_plain_relative_paths(self):
        for n in ('ak980.py', 'docs/PROTOCOL.md', 'a/b/c.txt', 'dir/'):
            self.assertTrue(bootstrap.safe_member(n), n)

    def test_rejects_traversal_absolute_and_odd_names(self):
        for n in ('', '../x.py', 'a/../../x.py', '/etc/x', 'C:/x.py', 'C:\\x.py', '..\\x.py', 'a\\b.py', '\\\\host\\share\\x', 'a/./b', 'x\x00.py'):
            self.assertFalse(bootstrap.safe_member(n), repr(n))


class ConfinedPath(unittest.TestCase):
    def test_inside_ok_outside_refused(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertTrue(bootstrap.confined_path(d, 'sub/x.py').startswith(os.path.realpath(d)))
            with self.assertRaises(ValueError):
                bootstrap.confined_path(d, '../escape.py')


def _zip(entries):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, 'w') as z:
        for name, data in entries.items():
            z.writestr(name, data)
    return buf.getvalue()


class _Resp(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class ExeUpdateFailsClosed(unittest.TestCase):
    """_update_exe must refuse the download unless its published sha256 matches."""

    def _run(self, assets, files, sha_text=None):
        data = _zip(files)
        urls = {'zip': data, 'sha': (sha_text if sha_text is not None else hashlib.sha256(data).hexdigest()).encode()}
        rel = {'tag_name': 'v99.0.0', 'assets': [{'name': n, 'browser_download_url': u} for n, u in assets.items()]}

        def fake_open(url, timeout=8):
            if url.endswith('/releases/latest'):
                import json
                return _Resp(json.dumps(rel).encode())
            return _Resp(urls['sha'] if url == 'sha' else urls['zip'])

        with mock.patch.object(bootstrap, '_open', fake_open), mock.patch.object(bootstrap, 'subprocess') as sp, \
                mock.patch.object(bootstrap, 'APP_DIR', tempfile.gettempdir()), mock.patch.object(bootstrap.sys, 'executable', 'AK980 Manager.exe'), \
                mock.patch.object(bootstrap, '_save_state'), mock.patch.dict(sys.modules, {'version': mock.Mock(VERSION='1.0.0')}):
            return bootstrap._update_exe({}, lambda m: None), sp

    def test_missing_checksum_asset_refuses(self):
        res, sp = self._run({'AK980-windows.zip': 'zip'}, {'AK980 Manager.exe': b'x'})
        self.assertEqual(res, 'offline')
        sp.Popen.assert_not_called()

    def test_wrong_checksum_refuses(self):
        res, sp = self._run({'AK980-windows.zip': 'zip', 'AK980-windows.zip.sha256': 'sha'}, {'AK980 Manager.exe': b'x'}, sha_text='0' * 64)
        self.assertEqual(res, 'offline')
        sp.Popen.assert_not_called()

    def test_traversal_entry_refuses_even_with_valid_checksum(self):
        res, sp = self._run({'AK980-windows.zip': 'zip', 'AK980-windows.zip.sha256': 'sha'}, {'AK980 Manager.exe': b'x', '../evil.txt': b'y'})
        self.assertEqual(res, 'offline')
        sp.Popen.assert_not_called()

    def test_valid_download_is_staged(self):
        res, sp = self._run({'AK980-windows.zip': 'zip', 'AK980-windows.zip.sha256': 'sha'}, {'AK980 Manager.exe': b'x'})
        self.assertEqual(res, 'staged')
        sp.Popen.assert_called_once()


class Relaunch(unittest.TestCase):
    def test_source_passes_arguments_as_a_list_without_a_shell(self):
        argv = [sys.executable, 'my app & calc.py', '--x=%PATH%']
        with mock.patch.object(bootstrap, 'FROZEN', False), mock.patch.object(bootstrap.subprocess, 'Popen') as popen:
            bootstrap.relaunch_later(argv)
        cmd = popen.call_args[0][0]
        self.assertIsInstance(cmd, list)
        self.assertEqual(cmd[3:], argv)
        self.assertNotIn('shell', popen.call_args[1])

    def test_frozen_keeps_the_path_out_of_the_command_text(self):
        exe = 'C:\\Tools & More\\AK980 Manager.exe'
        with mock.patch.object(bootstrap, 'FROZEN', True), mock.patch.object(bootstrap.subprocess, 'Popen') as popen:
            bootstrap.relaunch_later([exe])
        cmd = popen.call_args[0][0]
        self.assertTrue(all(exe not in part for part in cmd))
        self.assertEqual(popen.call_args[1]['env']['AK980_RELAUNCH'], exe)


class PackageSpecs(unittest.TestCase):
    def test_every_package_has_a_bounded_spec(self):
        self.assertEqual(set(bootstrap.PACKAGES), set(bootstrap.PACKAGE_SPECS))
        for spec in bootstrap.PACKAGE_SPECS.values():
            self.assertIn('<', spec)

    def test_no_timed_upgrade(self):
        with mock.patch.object(bootstrap, 'FROZEN', False), mock.patch.object(bootstrap, '_have', return_value=True), \
                mock.patch.object(bootstrap, '_pip') as pip, mock.patch.object(bootstrap, '_state', return_value={}):
            bootstrap.ensure_dependencies()
        pip.assert_not_called()


class ReleaseNotes(unittest.TestCase):
    BODY = '## Title\n- uses `code` and **bold**\n<!-- lang: Português -->\n- em português\n'

    def test_picks_language_and_strips_markdown(self):
        self.assertEqual(bootstrap.notes_for_language(self.BODY, 'Português'), '- em português')
        self.assertEqual(bootstrap.notes_for_language(self.BODY, 'English'), 'Title\n- uses code and bold')

    def test_unknown_language_falls_back_to_english(self):
        self.assertIn('Title', bootstrap.notes_for_language(self.BODY, 'Türkçe'))


if __name__ == '__main__':
    unittest.main()
