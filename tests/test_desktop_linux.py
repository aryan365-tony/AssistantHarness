"""Exercise the Linux backend without importing desktop libraries or opening windows."""
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from harness.tools.desktop import DesktopSession
from harness.tools.desktop_linux import LinuxDesktop


class States(set):
    contains = set.__contains__


class Element:
    def __init__(self, role, name, children=(), *, flags=(), actions=(), text=''):
        self.role, self.name, self.children = role, name, list(children)
        self.flags = States(['SHOWING', 'VISIBLE', 'ENABLED', *flags])
        self.actions, self.text = actions, text
        self.dispatched = []
        self.text_reads = 0
        self.parent = None
        for child in children:
            child.parent = self

    def get_role_name(self): return self.role
    def get_name(self): return self.name
    def get_state_set(self): return self.flags
    def get_child_count(self): return len(self.children)
    def get_child_at_index(self, index): return self.children[index]
    def get_process_id(self): return 42
    def get_action_iface(self): return self if self.actions else None
    def get_component_iface(self): return self
    def get_editable_text_iface(self): return self if 'EDITABLE' in self.flags else None
    def get_text_iface(self): return self
    def get_character_count(self): return len(self.text)
    def get_n_actions(self): return len(self.actions)
    def get_action_name(self, index): return self.actions[index]
    def get_parent(self): return self.parent
    def get_selection_iface(self): return self if self.role == 'list' else None
    def get_index_in_parent(self): return self.parent.children.index(self)

    def get_text(self, start, end):
        self.text_reads += 1
        return self.text[start:end]

    def set_text_contents(self, text):
        self.text = text
        return True

    def do_action(self, index):
        self.dispatched.append(self.actions[index])
        if self.role == 'check box':
            self.flags.symmetric_difference_update({'CHECKED'})
        if self.role == 'tree item':
            self.flags.symmetric_difference_update({'EXPANDED'})
        return True

    def grab_focus(self):
        self.flags.add('FOCUSED')
        if self.role == 'frame':
            for sibling in self.parent.children:
                sibling.flags.discard('ACTIVE')
            self.flags.add('ACTIVE')
        return True

    def select_child(self, index):
        self.children[index].flags.add('SELECTED')
        return True


class API:
    Action = Component = EditableText = Selection = Text = Element
    StateType = SimpleNamespace(**{name: name for name in (
        'ACTIVE', 'SHOWING', 'VISIBLE', 'FOCUSED', 'FOCUSABLE', 'ENABLED', 'SENSITIVE',
        'DEFUNCT', 'EDITABLE', 'PROTECTED', 'CHECKABLE', 'CHECKED', 'INDETERMINATE',
        'EXPANDABLE', 'EXPANDED', 'SELECTABLE', 'SELECTED')})

    def __init__(self, root):
        self.root = root

    def get_desktop(self, index):
        return self.root


class LinuxDesktopTests(unittest.TestCase):
    def setUp(self):
        self.environment = patch.dict('os.environ', {'XDG_SESSION_TYPE': 'wayland', 'WAYLAND_DISPLAY': 'wayland-0'})
        self.environment.start()
        self.addCleanup(self.environment.stop)
        self.entry = Element('entry', '', flags=['EDITABLE', 'FOCUSED', 'FOCUSABLE'])
        self.secret = Element('password text', 'secret-in-title', flags=['EDITABLE', 'FOCUSABLE'], text='secret-in-value')
        self.checkbox = Element('check box', 'Autosave', flags=['CHECKABLE', 'FOCUSABLE'], actions=['click'])
        self.tree_item = Element('tree item', 'Folder', flags=['EXPANDABLE', 'EXPANDED'], actions=['expand or contract'])
        self.list_item = Element('list item', 'Document', flags=['SELECTABLE'])
        self.window = Element('frame', 'Editor', [self.entry, self.secret, self.checkbox, self.tree_item,
            Element('list', 'Files', [self.list_item])], flags=['ACTIVE'])
        self.other = Element('frame', 'Calculator')
        root = Element('desktop frame', '', [Element('application', 'Test application', [self.window, self.other])])
        self.backend = LinuxDesktop(API(root))
        self.session = DesktopSession(self.backend, self.backend, Path('.'))
        self.addCleanup(self.session.close)

    def target(self, name):
        self.session.observe()
        node_id = next(key for key, node in self.session.nodes.items() if node['name'] == name)
        return self.session.snapshot_id, node_id

    def test_reads_foreground_tree_and_protects_password(self):
        tree = self.session.observe()
        self.assertIn('Editor', tree)
        self.assertNotIn('Calculator', tree)
        self.assertIn('[protected field]', tree)
        self.assertNotIn('secret-in-', tree)
        self.assertEqual(self.secret.text_reads, 0)

    def test_replaces_text_via_atspi_and_verifies_an_unnamed_entry(self):
        token, node = self.target('')
        text = 'नमस्ते Linux 😊'
        self.assertEqual(self.session.act(token, 'type', node, text)['status'], 'verified')
        self.assertEqual(self.entry.text, text)

    def test_native_click_verifies_toggle_and_collapse(self):
        token, node = self.target('Autosave')
        self.assertEqual(self.session.act(token, 'click', node)['status'], 'verified')
        self.assertEqual(self.checkbox.dispatched, ['click'])
        token, node = self.target('Folder')
        self.assertEqual(self.session.act(token, 'click', node)['verification'], 'collapse')
        self.assertNotIn('EXPANDED', self.tree_item.flags)

    def test_selects_through_the_parent_selection_interface(self):
        token, node = self.target('Document')
        self.assertEqual(self.session.act(token, 'select', node)['status'], 'verified')
        self.assertIn('SELECTED', self.list_item.flags)

    def test_lists_and_focuses_windows_then_rejects_old_element(self):
        token, node = self.target('Autosave')
        self.assertEqual(self.session.windows()['windows'], ['Editor', 'Calculator'])
        self.assertEqual(self.session.focus_window('calculator')['status'], 'verified')
        with self.assertRaisesRegex(ValueError, 'expired'):
            self.session.act(token, 'click', node)
        self.assertEqual(self.checkbox.dispatched, [])

    def test_blocks_an_element_that_changed_name(self):
        token, node = self.target('Autosave')
        self.checkbox.name = 'Changed'
        with self.assertRaisesRegex(RuntimeError, 'changed'):
            self.session.act(token, 'click', node)
        self.assertEqual(self.checkbox.dispatched, [])

    def test_reports_wayland_fallback_limit(self):
        with self.assertRaisesRegex(RuntimeError, 'X11'):
            self.backend.key(self.backend.foreground(), 'Ctrl+S')
        with self.assertRaisesRegex(RuntimeError, 'X11'):
            self.backend.screenshot(self.backend.foreground(), Path('.'))

    def test_x11_click_checks_active_process_and_window_under_pointer(self):
        window = self.backend.foreground()
        responses = ['52', '42', '', 'X=30\nY=40\nWINDOW=91']
        with patch.object(self.backend, 'bounds', return_value=(0, 0, 100, 100)), \
             patch.object(self.backend, '_xdotool', side_effect=responses) as xdo:
            with self.assertRaisesRegex(RuntimeError, 'outside the expected'):
                self.backend.click(window, 30, 40)
            self.assertEqual(xdo.call_count, 4)
        responses = ['52', '42', '', 'X=30\nY=40\nWINDOW=52', '52', '']
        with patch.object(self.backend, 'bounds', return_value=(0, 0, 100, 100)), \
             patch.object(self.backend, '_xdotool', side_effect=responses) as xdo:
            self.backend.click(window, 30, 40)
            xdo.assert_called_with('click', '1')


if __name__ == '__main__':
    unittest.main()
