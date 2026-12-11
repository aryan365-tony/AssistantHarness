import hashlib
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from harness.tools.desktop import DesktopSession, attach_desktop_image


def edit(value):
    return {'id': '1', 'identity': '10,20', 'role': 'Edit', 'name': 'Editor', 'value': value,
            'value_hash': hashlib.sha256(value.encode()).hexdigest(), 'state': {}, 'enabled': True,
            'focused': True, 'password': False, 'parent': '', 'patterns': ['ValuePattern']}


class FakeWorker:
    def __init__(self):
        self.calls = []
        self.node = edit('')
        self.fail = False

    def request(self, op, **args):
        if op == 'snapshot':
            return {'nodes': [self.node.copy()], 'truncated': False}
        self.calls.append(args)
        if self.fail:
            raise RuntimeError('Outcome unknown')
        if args['action'] == 'type':
            self.node = edit(args['value'])
        return {'method': args['action']}

    def close(self):
        pass


class FakePlatform:
    window = (41, 22)

    def __init__(self):
        self.clicks = []
        self.frame = (-200, 60, 400, 360)

    def foreground(self):
        return self.window

    def require_foreground(self, window):
        if self.window != window:
            raise RuntimeError('Foreground changed')

    def bounds(self, window):
        self.require_foreground(window)
        return self.frame

    def screenshot(self, window, directory):
        file = directory / 'sample.png'
        file.write_bytes(b'PNG')
        return file, self.bounds(window), (300, 150)

    def click(self, window, x, y):
        self.require_foreground(window)
        self.clicks.append((x, y))


class DesktopTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.platform = FakePlatform()
        self.worker = FakeWorker()
        self.session = DesktopSession(self.platform, self.worker, Path(directory.name), vision=True)
        self.addCleanup(self.session.close)

    def observe(self):
        reply = self.session.observe()
        token = self.session.snapshot_id
        self.assertIn(f'[{token}-1]', reply)
        return token

    def test_success_verifies_unicode_and_consumes_old_ids(self):
        token = self.observe()
        value = 'नमस्ते 😊\n' * 60
        result = self.session.act(token, 'type', token + '-1', value)
        self.assertEqual(result['status'], 'verified')
        with self.assertRaisesRegex(ValueError, 'expired'):
            self.session.act(token, 'type', token + '-1', 'wrong')
        self.assertEqual(len(self.worker.calls), 1)

    def test_focus_change_blocks_action(self):
        token = self.observe()
        self.platform.window = (42, 22)
        with self.assertRaisesRegex(RuntimeError, 'Foreground changed'):
            self.session.act(token, 'click', token + '-1')
        self.assertEqual(self.worker.calls, [])

    def test_failed_action_needs_a_new_observation(self):
        token = self.observe()
        self.worker.fail = True
        with self.assertRaisesRegex(RuntimeError, 'Outcome unknown'):
            self.session.act(token, 'click', token + '-1')
        with self.assertRaisesRegex(ValueError, 'expired'):
            self.session.act(token, 'click', token + '-1')
        self.assertEqual(len(self.worker.calls), 1)

    def test_ambiguous_dispatch_keeps_its_status(self):
        token = self.observe()
        with patch('harness.tools.desktop.time.monotonic', side_effect=[0, 2]):
            result = self.session.act(token, 'click', token + '-1')
        self.assertEqual(result['status'], 'dispatched_unverified')

    def test_screenshot_handle_mapping_and_invalidation(self):
        token = self.observe()
        image = self.session.screenshot(token)
        capture_id = self.session.capture['id']
        with self.assertRaisesRegex(ValueError, 'outside'):
            self.session.act(token, 'click_xy', x=300, y=149, screenshot_id=capture_id)
        with patch('harness.tools.desktop.time.monotonic', side_effect=[0, 2]):
            self.session.act(token, 'click_xy', x=75, y=25, screenshot_id=capture_id)
        self.assertEqual(self.platform.clicks, [(-50, 110)])
        self.assertFalse(image.path.exists())

    def test_screenshot_is_encoded_only_for_the_current_tool_batch(self):
        image = self.session.screenshot(self.observe())
        message = {'role': 'tool', 'tool_call_id': 'image', 'content': image.description,
                   '_desktop_image': str(image.path)}
        wire = attach_desktop_image([message])
        self.assertNotIn('_desktop_image', wire[0])
        self.assertEqual(wire[1]['content'][1]['image_url']['url'], 'data:image/png;base64,UE5H')
        history = attach_desktop_image([message, {'role': 'assistant', 'content': 'done'}])
        self.assertEqual(len(history), 2)

    def test_wait_uses_accessible_text(self):
        self.assertEqual(self.session.wait('editor')['status'], 'found')


if __name__ == '__main__':
    unittest.main()
