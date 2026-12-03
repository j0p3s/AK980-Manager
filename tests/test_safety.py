# Ajazz AK980 V2 Manager - control software for the AJAZZ AK980 (V2) PRO keyboard
# Copyright (C) 2026 j0p3s. GPL-3.0-or-later (see LICENSE). Not affiliated with or endorsed by AJAZZ.
"""Tests for the guards around what the program sends and runs: bootloader refusal, packet layout, profile / backup validation,
PC-action checks and the schtasks calls."""
import datetime
import io
import json
import os
import sys
import tempfile
import unittest
import zipfile
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import ak980  # noqa: E402
import autostart  # noqa: E402
import backup  # noqa: E402
import pcactions  # noqa: E402
import profiles  # noqa: E402


def keymap(**actions):
    return {'top': {str(i): {'t': 5, 'a': 2, 'b': i, 'action': a} for i, a in enumerate(actions.values())}, 'fn': {}}


class Guard(unittest.TestCase):
    def test_refuses_bootloader_sequences_with_and_without_report_id(self):
        for seq in ak980._BOOTLOADER:
            for pkt in (seq, b'\x00' + seq, seq + bytes(56)):
                with self.assertRaises(ValueError):
                    ak980.guard(pkt)
        for rid in (0x01, 0x05, 0x07):
            with self.assertRaises(ValueError):
                ak980.guard(bytes([rid, 0xAA, 0x55]) + bytes(20))

    def test_lets_normal_packets_through_unchanged(self):
        pkt = bytes([0x07, 0x10, 0x00]) + bytes(14) + bytes([0xAA, 0x55])
        self.assertIs(ak980.guard(pkt), pkt)


class Calibration(unittest.TestCase):
    def tearDown(self):
        ak980.set_calibration()

    def test_identity_and_clamping(self):
        self.assertEqual(ak980.calibrate((10, 200, 255)), (10, 200, 255))
        ak980.set_calibration(1.5, 1.5, 1.5)
        self.assertEqual(ak980.calibrate((200, 100, 0)), (255, 150, 0))
        ak980.set_calibration(0.0, 9.0, 1.0)                       # gains are clamped to 0.3 .. 1.5
        self.assertEqual(ak980.CALIBRATION, [0.3, 1.5, 1.0])


class Packets(unittest.TestCase):
    def test_set_time_packet_layout(self):
        kb = object.__new__(ak980.DongleKeyboard)
        kb.lock = mock.MagicMock()
        sent = []
        kb._send = sent.append
        kb.set_time(datetime.datetime(2026, 12, 3, 14, 5, 9))      # a Thursday
        pkt = sent[0]
        self.assertEqual(pkt[:3], bytes([0x0C, 0x10, 0x00]))
        self.assertEqual(pkt[-2:], bytes([0xAA, 0x55]))
        self.assertEqual(pkt[3:9], bytes([0x00, 0x01, 0x5A, 26, 12, 3]))
        self.assertEqual(pkt[9:12], bytes([14, 5, 9]))
        self.assertEqual(len(pkt), 3 + 14 + 2)


class ProfileValidation(unittest.TestCase):
    def good(self):
        return {'format': profiles.FORMAT, 'keymap': {'top': {'4': {'t': 1, 'a': 2, 'b': 3}}, 'fn': {}}, 'macros': [], 'light': {}, 'perkey': {}}

    def test_good_profile(self):
        self.assertEqual(profiles.validate(self.good()), '')

    def test_rejects_damaged_profiles(self):
        d = self.good()
        d['format'] = 'other'
        self.assertTrue(profiles.validate(d))
        self.assertTrue(profiles.validate([]))
        d = self.good()
        d['keymap']['top']['x'] = {'t': 1, 'a': 2, 'b': 3}         # non-numeric key
        self.assertTrue(profiles.validate(d))
        d = self.good()
        d['keymap']['top']['4']['a'] = 'str'                       # non-int field
        self.assertTrue(profiles.validate(d))
        d = self.good()
        d['macros'] = [{'name': 'only name'}]
        self.assertTrue(profiles.validate(d))

    def test_safe_name_strips_path_characters(self):
        n = profiles.safe_name('..\\..\\evil/name:*')
        self.assertNotIn('\\', n)
        self.assertNotIn('/', n)
        self.assertNotIn(':', n)


class LaunchingActions(unittest.TestCase):
    def test_only_program_and_file_actions_are_reported(self):
        km = keymap(a={'type': 'Open program', 'value': 'calc.exe'}, b={'type': 'Open website', 'value': 'example.com'},
                    c={'type': 'Send text', 'value': 'hi'}, d={'type': 'Open file', 'value': 'C:\\x.txt'})
        self.assertEqual(pcactions.launching_actions(km), ['Open program: calc.exe', 'Open file: C:\\x.txt'])

    def test_tolerates_garbage(self):
        for bad in (None, [], 'x', {'top': 5}, {'top': {'1': 'str'}}, {'top': {'1': {'action': 'str'}}}):
            self.assertEqual(pcactions.launching_actions(bad), [])


class PcActionRun(unittest.TestCase):
    def test_empty_value_and_unknown_type(self):
        self.assertTrue(pcactions.run({'type': 'Open website', 'value': '  '}))
        self.assertEqual(pcactions.run({'type': 'Nope', 'value': 'x'}), 'Unknown action.')

    def test_website_scheme_whitelist(self):
        with mock.patch.object(pcactions.webbrowser, 'open') as op, mock.patch.object(pcactions, '_is_admin', return_value=False):
            self.assertIn('Only http', pcactions.run({'type': 'Open website', 'value': 'file:///C:/Windows/system32/calc.exe'}))
            self.assertIn('Only http', pcactions.run({'type': 'Open website', 'value': 'javascript://x'}))
            op.assert_not_called()
            self.assertEqual(pcactions.run({'type': 'Open website', 'value': 'example.com'}), '')
            op.assert_called_once_with('https://example.com')


class BackupRoundTrip(unittest.TestCase):
    def test_make_check_restore(self):
        with tempfile.TemporaryDirectory() as src, tempfile.TemporaryDirectory() as dst, tempfile.TemporaryDirectory() as tmp:
            os.makedirs(os.path.join(src, 'profiles'))
            with open(os.path.join(src, 'keymap.json'), 'w') as f:
                json.dump(keymap(a={'type': 'Open program', 'value': 'calc.exe'}), f)
            with open(os.path.join(src, 'profiles', 'p.json'), 'w') as f:
                json.dump({'keymap': keymap(a={'type': 'Open file', 'value': 'a.txt'})}, f)
            with open(os.path.join(src, 'ignored.exe'), 'w') as f:
                f.write('x')
            z = os.path.join(tmp, 'b.zip')
            self.assertEqual(backup.make(z, root=src), 2)
            self.assertEqual(sorted(backup.check(z)), ['keymap.json', 'profiles/p.json'])
            self.assertEqual(sorted(backup.launching_actions(z)), ['Open file: a.txt', 'Open program: calc.exe'])
            self.assertEqual(backup.restore(z, root=dst), 2)
            self.assertTrue(os.path.exists(os.path.join(dst, 'profiles', 'p.json')))

    def test_check_refuses_foreign_and_oversized_archives(self):
        with tempfile.TemporaryDirectory() as tmp:
            for name, entries in (('evil.zip', {'../x.json': b'{}'}), ('exe.zip', {'run.exe': b'MZ'}), ('empty.zip', {})):
                p = os.path.join(tmp, name)
                with zipfile.ZipFile(p, 'w') as z:
                    for n, b in entries.items():
                        z.writestr(n, b)
                with self.assertRaises(ValueError):
                    backup.check(p)
            notzip = os.path.join(tmp, 'n.zip')
            with open(notzip, 'wb') as f:
                f.write(b'not a zip')
            with self.assertRaises(ValueError):
                backup.check(notzip)

    def test_launching_actions_on_unreadable_file_is_empty(self):
        self.assertEqual(backup.launching_actions(os.path.join(tempfile.gettempdir(), 'does-not-exist-ak980.zip')), [])


class Autostart(unittest.TestCase):
    def test_schtasks_receives_a_list_when_admin(self):
        with mock.patch.object(autostart, 'is_admin', return_value=True), mock.patch.object(autostart.subprocess, 'run') as run:
            run.return_value = mock.Mock(returncode=0)
            code = autostart._run_elevated(['/Delete', '/TN', 'A "b" & c', '/F'])
        self.assertEqual(code, 0)
        self.assertEqual(run.call_args[0][0], ['schtasks', '/Delete', '/TN', 'A "b" & c', '/F'])

    def test_elevated_prompt_quotes_arguments(self):
        with mock.patch.object(autostart, 'is_admin', return_value=False), mock.patch.object(autostart.subprocess, 'run') as run:
            run.return_value = mock.Mock(returncode=0, stdout='0\n')
            self.assertEqual(autostart._run_elevated(['/Create', '/TN', "it's", '/XML', 'C:\\a b\\x.xml']), 0)
        ps = run.call_args[0][0][-1]
        self.assertIn("it''s", ps)                                  # single quote doubled for the PowerShell literal
        self.assertIn('"C:\\a b\\x.xml"', ps)                       # path with a space stays one argument


if __name__ == '__main__':
    unittest.main()
