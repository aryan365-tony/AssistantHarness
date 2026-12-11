"""AT-SPI computer use in the signed-in Linux desktop session."""
from __future__ import annotations

from collections import deque
import hashlib
import os
from pathlib import Path
import re
import shutil
import subprocess
from tempfile import NamedTemporaryFile
import time


WINDOW_ROLES = {'Window', 'Frame', 'Dialog', 'Alert'}
TEXT_ROLES = {'Label', 'Text', 'Heading', 'Paragraph', 'Static'}
X11_KEY_NAMES = {
    'ctrl': 'Control_L', 'shift': 'Shift_L', 'alt': 'Alt_L', 'win': 'Super_L',
    'enter': 'Return', 'esc': 'Escape', 'escape': 'Escape', 'tab': 'Tab',
    'space': 'space', 'backspace': 'BackSpace', 'delete': 'Delete', 'home': 'Home',
    'end': 'End', 'pageup': 'Page_Up', 'pagedown': 'Page_Down', 'left': 'Left',
    'up': 'Up', 'right': 'Right', 'down': 'Down',
}


class LinuxDesktop:
    def __init__(self, api=None, remote_error=RuntimeError):
        self.api = api
        self.remote_error = remote_error
        self.targets = {}
        self._focused_handle = None
        self.observed_window = None
        self.observed_key = None

    def close(self):
        self.targets.clear()
        self.observed_window = None
        self.observed_key = None

    def _atspi(self):
        if self.api is None:
            try:
                import gi
                gi.require_version('Atspi', '2.0')
                from gi.repository import Atspi, GLib
            except (ImportError, ValueError) as exc:
                raise RuntimeError('Install the Linux AT-SPI packages and use a Python environment with system-site packages. See the README.') from exc
            if Atspi.init() not in (0, 1):
                raise RuntimeError('Could not connect to the AT-SPI accessibility bus.')
            Atspi.set_timeout(1000, 1500)
            self.api, self.remote_error = Atspi, GLib.Error
        return self.api

    def _role(self, element, states):
        role = element.get_role_name().replace('-', ' ').title().replace(' ', '')
        if role in ('Entry', 'PasswordText') or (role == 'Text' and self._has(states, 'EDITABLE')):
            return 'Edit'
        if role in ('DocumentText', 'DocumentWeb', 'DocumentFrame'):
            return 'Document'
        return role

    def _has(self, states, state):
        member = getattr(self.api.StateType, state, None)
        return states is not None and member is not None and states.contains(member)

    @staticmethod
    def _states(element):
        clear = getattr(element, 'clear_cache_single', None)
        if clear is not None:
            clear()
        return element.get_state_set()

    @staticmethod
    def _children(element, limit=None):
        count = element.get_child_count()
        if limit is not None:
            count = min(count, limit)
        for index in range(count):
            child = element.get_child_at_index(index)
            if child is not None:
                yield child

    def _windows(self):
        api = self._atspi()
        root = api.get_desktop(0)
        if root is None:
            raise RuntimeError('AT-SPI did not expose a desktop. Run from the signed-in graphical session.')
        deadline = time.monotonic() + 3
        for app in self._children(root):
            if time.monotonic() >= deadline:
                raise TimeoutError('AT-SPI window discovery exceeded its deadline.')
            try:
                pid = app.get_process_id()
                for node in self._children(app):
                    if time.monotonic() >= deadline:
                        raise TimeoutError('AT-SPI window discovery exceeded its deadline.')
                    state = self._states(node)
                    if self._role(node, state) not in WINDOW_ROLES or self._has(state, 'DEFUNCT'):
                        continue
                    if not any(self._has(state, flag) for flag in ('SHOWING', 'VISIBLE', 'ACTIVE')):
                        continue
                    yield (hash(node), pid), node, state
            except self.remote_error:
                # An application can disappear from the desktop while AT-SPI enumerates it.
                continue

    def _foreground_window(self):
        all_wins = list(self._windows())
        matches = [(key, node) for key, node, state in all_wins if self._has(state, 'ACTIVE')]
        if len(matches) == 1:
            return matches[0]
        if not matches and self._focused_handle is not None:
            for key, node, _ in all_wins:
                if key[0] == self._focused_handle:
                    return (key, node)
        raise RuntimeError('AT-SPI could not identify one active window. Bring the target app forward and observe again.')

    def foreground(self):
        return self._foreground_window()[0]

    def require_foreground(self, window):
        if self.foreground() != window:
            raise RuntimeError('The foreground window changed. Observe it again before acting.')

    def windows(self):
        return [(key[0], node.get_name() or '(untitled window)') for key, node, _ in self._windows()]

    def focus(self, handle):
        for key, node, state in self._windows():
            if key[0] == handle:
                self._focused_handle = handle
                if self._has(state, 'ACTIVE'):
                    return
                component = node.get_component_iface()
                if component is not None:
                    self.api.Component.grab_focus(component)
                return
        raise RuntimeError('That Linux window is no longer available.')

    def _actions(self, element):
        interface = element.get_action_iface()
        if interface is None:
            return None, {}
        names = {}
        for index in range(min(self.api.Action.get_n_actions(interface), 24)):
            name = self.api.Action.get_action_name(interface, index)
            if name:
                names[name.casefold().replace('_', ' ').replace('-', ' ')] = index
        return interface, names

    def _bounds(self, element):
        component = element.get_component_iface()
        if component is not None:
            r = self.api.Component.get_extents(component, self.api.CoordType.SCREEN)
            if r is not None and r.width > 0 and r.height > 0 and r.x > -2**30 and r.y > -2**30:
                return {'x': r.x, 'y': r.y, 'width': r.width, 'height': r.height}
        return None

    def _describe(self, element, states, role, name, node_id, parent):
        editable = self._has(states, 'EDITABLE')
        protected = self._has(states, 'PROTECTED') or element.get_role_name().casefold() == 'password text'
        value = None
        if protected:
            value = '[protected]'
            name = '[protected field]'
        elif editable:
            text = element.get_text_iface()
            if text is not None:
                count = self.api.Text.get_character_count(text)
                if count >= 0:
                    value = self.api.Text.get_text(text, 0, min(count, 4001))
                if value is not None:
                    value = value.replace('\r\n', '\n').replace('\r', '\n')
        state = {}
        for flag, key, positive, negative in (
            ('CHECKABLE', 'checked', 'CHECKED', 'Indeterminate' if self._has(states, 'INDETERMINATE') else 'Off'),
            ('EXPANDABLE', 'expanded', 'EXPANDED', 'Collapsed'),
            ('SELECTABLE', 'selected', 'SELECTED', False),
        ):
            if self._has(states, flag) or self._has(states, positive):
                state[key] = ({'checked': 'On', 'expanded': 'Expanded', 'selected': True}[key]
                              if self._has(states, positive) else negative)
        _, actions = self._actions(element)
        patterns = list(actions)[:8]
        if editable:
            patterns.append('EditableText')
        if self._has(states, 'FOCUSABLE'):
            patterns.append('Focus')
        return {
            'id': node_id, 'parent': parent, 'identity': str(hash(element)), 'role': role, 'name': name[:220],
            'enabled': self._has(states, 'ENABLED') or self._has(states, 'SENSITIVE'),
            'focused': self._has(states, 'FOCUSED'), 'editable': editable, 'password': protected,
            'value': (value or '')[:300],
            'value_hash': hashlib.sha256(value.encode()).hexdigest()
            if value is not None and not protected and len(value) <= 4000 else None,
            'state': state, 'patterns': patterns,
            'bounds': self._bounds(element) if self._x11_display() else None,
        }

    def _snapshot(self, handle, limit):
        key, root = self._foreground_window()
        if key[0] != handle:
            raise RuntimeError('The foreground window changed during inspection.')
        self.targets = {}
        self.observed_key, self.observed_window = key, root
        pending = deque([(root, '', 0)])
        deadline = time.monotonic() + 2.5
        nodes = []
        visited = 0
        truncated = False
        while pending and visited < 180 and len(nodes) < limit and time.monotonic() < deadline:
            node, parent, depth = pending.popleft()
            visited += 1
            try:
                states = self._states(node)
                if self._has(states, 'DEFUNCT'):
                    continue
                role = self._role(node, states)
                name = node.get_name() or ''
                showing = self._has(states, 'SHOWING') or self._has(states, 'FOCUSED')
                useful = name or role in TEXT_ROLES or self._has(states, 'FOCUSABLE') or node.get_action_iface() is not None
                if depth == 0 or (showing and useful):
                    node_id = str(len(nodes) + 1)
                    nodes.append(self._describe(node, states, role, name, node_id, parent))
                    self.targets[node_id] = (node, name, role)
                    parent = node_id
                if depth < 18:
                    room = max(0, 180 - visited - len(pending))
                    if node.get_child_count() > room:
                        truncated = True
                    pending.extend((child, parent, depth + 1) for child in self._children(node, room))
                elif node.get_child_count():
                    truncated = True
            except self.remote_error:
                continue
        return {'nodes': nodes, 'truncated': truncated or bool(pending)}

    def _activate(self, node, action, states):
        interface, actions = self._actions(node)
        allow_pointer_fallback = action == 'click'
        checked = self._has(states, 'CHECKABLE') or self._has(states, 'CHECKED')
        if action == 'click' and checked:
            action = 'toggle'
        if action == 'click' and self._has(states, 'EXPANDABLE'):
            action = 'collapse' if self._has(states, 'EXPANDED') else 'expand'
        if action == 'select':
            parent = node.get_parent()
            selection = parent.get_selection_iface() if parent is not None else None
            if selection is not None:
                index = node.get_index_in_parent()
                if index < 0 or not self.api.Selection.select_child(selection, index):
                    raise RuntimeError('The application declined the native selection action.')
                return {'method': action}
        if action in ('expand', 'collapse') and self._has(states, 'EXPANDABLE'):
            if self._has(states, 'EXPANDED') == (action == 'expand'):
                return {'method': action}
        choices = {
            'click': ('click', 'press', 'activate', 'open', 'jump', 'show menu'),
            'toggle': ('toggle', 'click', 'press'), 'select': ('select',),
            'expand': ('expand', 'expand or contract', 'expand or collapse'),
            'collapse': ('collapse', 'expand or contract', 'expand or collapse'),
        }[action]
        selected = next((name for name in choices if name in actions), None)
        if selected is not None:
            if not self.api.Action.do_action(interface, actions[selected]):
                raise RuntimeError('The application declined the native accessibility action.')
            return {'method': action}
        if allow_pointer_fallback and self._x11_display():
            r = self._bounds(node)
            if r is not None:
                return {'method': 'point', 'x': r['x'] + r['width'] / 2, 'y': r['y'] + r['height'] / 2}
        return {'method': 'unsupported'}

    def request(self, op, **data):
        self._atspi()
        if op == 'snapshot':
            return self._snapshot(data['hwnd'], data['limit'])
        if self.observed_key is None:
            raise RuntimeError('Observe the Linux window before acting.')
        self.require_foreground(self.observed_key)
        target = self.targets.get(data['id'])
        if target is None:
            raise RuntimeError('That element is stale. Observe the foreground window again.')
        node, name, role = target
        states = self._states(node)
        if op == 'focus_check':
            return {'focused': self._has(states, 'FOCUSED')}
        action = data['action']
        if (self._has(states, 'DEFUNCT') or (node.get_name() or '') != name or self._role(node, states) != role
                or (not self._has(states, 'SHOWING') and action != 'scroll_into_view')):
            raise RuntimeError('The element changed or is no longer visible. Observe again before acting.')
        if not (self._has(states, 'ENABLED') or self._has(states, 'SENSITIVE')):
            raise RuntimeError('The target element is disabled.')
        if action == 'type':
            editable = node.get_editable_text_iface()
            if editable is None or not self._has(states, 'EDITABLE'):
                return {'method': 'unsupported'}
            if not self.api.EditableText.set_text_contents(editable, data['value']):
                raise RuntimeError('The application declined text replacement.')
        elif action in ('focus', 'scroll_into_view'):
            component = node.get_component_iface()
            if component is None:
                return {'method': 'unsupported'}
            accepted = (self.api.Component.grab_focus(component) if action == 'focus'
                        else self.api.Component.scroll_to(component, self.api.ScrollType.ANYWHERE))
            if not accepted:
                raise RuntimeError('The application declined the native component action.')
        elif action in ('scroll_up', 'scroll_down'):
            r = self._bounds(node) if self._x11_display() else None
            if r is None:
                return {'method': 'unsupported'}
            self._pointer(self.observed_key, r['x'] + r['width'] // 2, r['y'] + r['height'] // 2,
                          button=4 if action == 'scroll_up' else 5)
        else:
            return self._activate(node, action, states)
        return {'method': action}

    @staticmethod
    def _x11_display():
        return (os.environ.get('XDG_SESSION_TYPE', '').lower() != 'wayland'
                and not os.environ.get('WAYLAND_DISPLAY') and os.environ.get('DISPLAY'))

    def _xdotool(self, *args):
        executable = shutil.which('xdotool') if self._x11_display() else None
        if executable is None:
            raise RuntimeError('This input fallback requires a native X11 session and xdotool. Use native AT-SPI actions on Wayland.')
        try:
            proc = subprocess.run([executable, *args], capture_output=True, text=True, timeout=3, check=True)
        except (subprocess.SubprocessError, OSError) as exc:
            raise RuntimeError('The X11 input operation did not complete. Observe again before retrying.') from exc
        return proc.stdout.strip()

    def bounds(self, window):
        current, root = self._foreground_window()
        if current != window:
            raise RuntimeError('The foreground window changed.')
        r = self._bounds(root)
        if r is None:
            raise RuntimeError('AT-SPI did not provide usable screen bounds for the active window.')
        return r['x'], r['y'], r['x'] + r['width'], r['y'] + r['height']

    def key(self, window, chord):
        keys = []
        for part in chord.casefold().split('+'):
            part = part.strip()
            if part in X11_KEY_NAMES:
                keys.append(X11_KEY_NAMES[part])
            elif re.fullmatch(r'[a-z0-9]|f(?:[1-9]|1[0-2])', part):
                keys.append(part.upper() if len(part) > 1 else part)
            else:
                raise ValueError('Use a supported key chord such as Ctrl+S, Enter, or Escape.')
        if len(keys) > 5 or len(keys) != len(set(keys)):
            raise ValueError('Use at most five distinct keys in a chord.')
        self._active_xid(window)
        self._xdotool('key', '+'.join(keys))

    def type_text(self, window, value, *, replace=False):
        self._active_xid(window)
        prefix = ['key', 'Control_L+a'] if replace else []
        if replace and not value:
            self._xdotool(*prefix, 'key', 'BackSpace')
        elif value:
            self._xdotool(*prefix, 'type', '--delay', '0', '--', value)

    def _pointer(self, window, x, y, *, button=1):
        left, top, right, bottom = self.bounds(window)
        if not (left <= x < right and top <= y < bottom):
            raise RuntimeError('The point is outside the active window.')
        xid = self._active_xid(window)
        self._xdotool('mousemove', str(x), str(y))
        location = dict(line.split('=', 1) for line in self._xdotool('getmouselocation', '--shell').splitlines() if '=' in line)
        if (location.get('X'), location.get('Y'), location.get('WINDOW')) != (str(x), str(y), xid):
            raise RuntimeError('The pointer is outside the expected X11 window or the target is covered.')
        self.require_foreground(window)
        if self._xdotool('getactivewindow') != xid:
            raise RuntimeError('The active X11 window changed.')
        self._xdotool('click', str(button))

    def click(self, window, x, y):
        self._pointer(window, x, y)

    def _active_xid(self, window):
        self.require_foreground(window)
        xid = self._xdotool('getactivewindow')
        if self._xdotool('getwindowpid', xid) != str(window[1]):
            raise RuntimeError('The active X11 window does not match the observed AT-SPI process.')
        return xid

    def apps(self):
        api = self._atspi()
        root = api.get_desktop(0)
        if root is None:
            return []
        out = []
        for app in self._children(root):
            try:
                out.append((app.get_process_id(), app.get_name() or '(unnamed app)'))
            except self.remote_error:
                continue
        return out

    def screenshot(self, window, directory):
        if not self._x11_display():
            grim = shutil.which('grim') if os.environ.get('WAYLAND_DISPLAY') else None
            if grim:
                directory.mkdir(parents=True, exist_ok=True)
                file = NamedTemporaryFile(dir=directory, prefix='desktop-', suffix='.png', delete=False)
                path = Path(file.name)
                file.close()
                try:
                    proc = subprocess.run([grim, str(path)], capture_output=True, text=True, timeout=4)
                    if proc.returncode != 0:
                        raise RuntimeError(f'Wayland grim screenshot failed (portal/compositor permission required): {proc.stderr.strip()}')
                    from PIL import Image
                    with Image.open(path) as im:
                        im.thumbnail((1600, 1200))
                        im.save(path, format='PNG')
                        size = im.size
                    return path, (0, 0, size[0], size[1]), size
                except Exception:
                    path.unlink(missing_ok=True)
                    raise
            raise RuntimeError('Screenshot fallback is available on X11. Native AT-SPI actions remain available on Wayland.')
        try:
            from PIL import ImageGrab
        except ImportError as exc:
            raise RuntimeError('Install the desktop extra with python -m pip install -e ".[desktop]".') from exc
        bounds = self.bounds(window)
        left, top, right, bottom = bounds
        if min(left, top) < 0 or right <= left or bottom <= top or (right - left) * (bottom - top) > 35_000_000:
            raise RuntimeError('The window has invalid or excessive X11 screen bounds.')
        with ImageGrab.grab(bbox=bounds, xdisplay=os.environ['DISPLAY']) as image:
            if self.bounds(window) != bounds:
                raise RuntimeError('The window moved during capture. Take a new screenshot.')
            image.thumbnail((1600, 1200))
            directory.mkdir(parents=True, exist_ok=True)
            file = NamedTemporaryFile(dir=directory, prefix='desktop-', suffix='.png', delete=False)
            path = Path(file.name)
            try:
                with file:
                    image.save(file, format='PNG')
            except Exception:
                path.unlink(missing_ok=True)
                raise
            return path, bounds, image.size
