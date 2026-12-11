"""Plugin: desktop control — focus/type/press keys via XTEST (temporary disposable use only)."""
from __future__ import annotations
import sys
import time
from pydantic import BaseModel, Field
from langchain_core.tools import StructuredTool

class ArgsFocus(BaseModel):
    title_substring: str = Field(description="Substring of window title to focus, e.g. 'untitled'")

class ArgsType(BaseModel):
    text: str

class ArgsPress(BaseModel):
    key: str = Field(description="Key name e.g. Return, Escape, Tab, s")

def _find_windows(d, root, substring, out):
    try:
        res = root.get_wm_name()
        if res:
            t = res.decode('utf-8', 'ignore') if isinstance(res, bytes) else str(res)
            if substring.lower() in t.lower():
                out.append(root)
    except Exception:
        pass
    try:
        kids = root.query_tree().children
        for k in kids:
            _find_windows(d, k, substring, out)
    except Exception:
        pass

def run_focus(title_substring):
    from Xlib import display, X
    d = display.Display()
    targets = []
    _find_windows(d, d.screen().root, title_substring, targets)
    if not targets:
        return {"error": "window not found", "searched": title_substring}
    d.set_input_focus(targets[0], X.InputFocusReason.NotifyGrab)
    d.flush()
    time.sleep(0.3)
    return {"focused": title_substring, "found": len(targets)}

_KEYMAP = {
    ' ': 'space', '\n': 'Return', '\t': 'Tab',
    '-': 'minus', '_': 'minus', '.': 'period', ',': 'comma', ':': 'colon', ';': 'semicolon',
    '=': 'equal', '+': 'equal', '[': 'bracketleft', ']': 'bracketright', '{': 'bracketleft', '}': 'bracketright',
    "'": 'apostrophe', '"': 'quotedbl', '/': 'slash', '\\': 'backslash', '?': 'question',
    '!': 'exclam', '@': 'at', '#': 'numbersign', '$': 'dollar', '%': 'percent', '^': 'asciicircum',
    '&': 'ampersand', '*': 'asterisk', '(': 'parenleft', ')': 'parenright', '<': 'less', '>': 'greater',
    '|': 'bar', '~': 'asciitilde', '`': 'grave', ':': 'colon', '<': 'less', '>': 'greater',
    '[': 'bracketleft', ']': 'bracketright', '{': 'bracketleft', '}': 'bracketright',
}

def _keysym_for(d, ch):
    from Xlib import XK
    if ch in _KEYMAP:
        name = _KEYMAP[ch]
    elif ch.isalpha() or ch.isdigit():
        name = ch.lower()
    else:
        name = ch
    try:
        return XK.string_to_keysym(name)
    except Exception:
        return None

def run_type(text):
    from Xlib import display, X
    from Xlib.ext import xtest
    d = display.Display()
    typed = 0
    for ch in text:
        ksym = _keysym_for(d, ch)
        if not ksym:
            continue
        kcode = d.keysym_to_keycode(ksym)
        if not kcode:
            continue
        mods = X.ShiftMask if ch.isupper() else 0
        xtest.fake_input(d, X.KeyPress, kcode, mods)
        time.sleep(0.02)
        xtest.fake_input(d, X.KeyRelease, kcode, mods)
        time.sleep(0.02)
        typed += 1
    d.flush()
    return {"typed": typed}

def run_press(key):
    from Xlib import display, X, XK
    from Xlib.ext import xtest
    d = display.Display()
    try:
        ksym = XK.string_to_keysym(key)
    except Exception:
        return {"error": f"unknown key {key}"}
    kcode = d.keysym_to_keycode(ksym)
    if not kcode:
        return {"error": f"no keycode for {key}"}
    xtest.fake_input(d, X.KeyPress, kcode, 0)
    time.sleep(0.05)
    xtest.fake_input(d, X.KeyRelease, kcode, 0)
    d.flush()
    return {"pressed": key}

def register(registry, ctx):
    if sys.platform == 'win32':
        return
    registry.register(StructuredTool.from_function(func=run_focus, name="desktop_focus", description="Focus an X window whose WM_NAME contains the substring.", args_schema=ArgsFocus))
    registry.register(StructuredTool.from_function(func=run_type, name="desktop_type", description="Type text into the focused X window.", args_schema=ArgsType))
    registry.register(StructuredTool.from_function(func=run_press, name="desktop_press", description="Press a key in the focused X window (Return, Escape, Tab, s, ...).", args_schema=ArgsPress))
