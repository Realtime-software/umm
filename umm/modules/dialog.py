"""
umm.modules.dialog
==================
umm_dialog - shows a window on this machine's screen: a message, with
buttons to press and, if asked, a box to type in.  An alert, as a message.

mtype = 25  (Dialog)

Receives:
    101  Alert   Char[text] the message, [Char[subject] a title],
                 [Char[button] ...] up to three buttons, the first the
                 default (none: one OK button),
                 [Char[box] a box to type in, with this text to start
                 with: "" for an empty box],
                 [Char[icon] info, warning or stop],
                 [Int[timeout] seconds before it gives up and closes]
Sends:
    102  Answer  Char[button] the button pressed ("" if none was),
                 Char[box] what was typed ("" if there was no box),
                 Int[index] which button, counting from 1 in the order
                 the Alert gave them (0: none was pressed),
                 Char[text] what happened: "pressed", "timed out", or
                 why the window could not be shown

    runumm start dialog
    Send: Dialog,Alert Char "The backup has finished"
          Dialog,Alert Char[subject] "Disk space" Char[text] "Only 900 MB left. Clear it now?"
                       Char[button] "Yes" Char[button] "No" Char[icon] "warning"
          Dialog,Alert Char[text] "Name for the new agent?" Char[box] ""
                       Char[button] "OK" Char[button] "Cancel"

Each window says when its Alert was sent, under the message (from the
message's own time, so a window that waited its turn says when it was
asked for, not when it appeared).

Every Alert is answered once its window closes, so a program can wait for
the button (U: Char[button] = ask Dialog,Alert ...) or just show it and go
on (U: send Dialog,Alert ...).  The Answer goes out on the channel the
Alert came on.

Windows wait their turn: one on the screen at a time, at most 20 waiting
(more are answered at once with index 0 and why).  On macOS the window is
the system's own (osascript's display dialog); on Linux, the Raspberry Pi
and Windows it is drawn with tkinter (Linux: sudo apt install python3-tk).
The agent has to run on the machine whose screen should show it, in the
desktop's session: a machine with no screen answers with why not.
"""

from __future__ import annotations

import collections
import os
import queue
import signal
import struct
import subprocess
import sys
import threading
import time
from typing import Callable, Deque, List, Optional

from ..agent import UMMAgent, UMMConnectionError
from ..capability import make_capability, SubtypeSpec, TLVSpec, register_capability_handler
from ..cli import standard_parser, parse_standard, apply_permanent
from ..core.messages import MType, UMMMsg
from ..core.meta import (CHAR_META_BOX, CHAR_META_BUTTON, CHAR_META_ICON,
                         CHAR_META_SUBJECT, CHAR_META_TEXT, INT_META_INDEX,
                         INT_META_TIMEOUT)
from ..core.tlv import TLV, TLV_INT, TLV_STRING, decode_all, split_source_router

ST_ALERT, ST_ANSWER = 101, 102

MAX_BUTTONS = 3           # the most macOS's own dialog can show
MAX_WAITING = 20
MAX_TEXT = 2000           # characters of message
MAX_TIMEOUT = 86400       # a day
ICONS = ('info', 'warning', 'stop')


class Alert:
    """One window to show: what an Alert asked for."""

    def __init__(self, text: str, title: str = '', buttons: Optional[List[str]] = None,
                 box: Optional[str] = None, icon: str = '', timeout: int = 0,
                 channel: int = 1, sent: Optional[float] = None) -> None:
        self.text, self.title = text, title
        self.buttons = list(buttons or [])
        self.box, self.icon, self.timeout, self.channel = box, icon, timeout, channel
        self.sent = sent          # when the Alert was sent (seconds), or None

    def shown_buttons(self) -> List[str]:
        return self.buttons or ['OK']

    def stamp(self) -> str:
        """When it was sent, as the window says it: Thu 17 Dec 2026, 16:31:05."""
        if not self.sent:
            return ''
        t = time.localtime(self.sent)
        return f"Sent {time.strftime('%a', t)} {t.tm_mday} {time.strftime('%b %Y, %H:%M:%S', t)}"

    def shown_text(self) -> str:
        """The message with, under it, when it was sent."""
        return f'{self.text}\n\n{self.stamp()}' if self.sent else self.text


class Result:
    """What happened to a window: the button, what was typed, and how."""

    def __init__(self, button: str = '', box: str = '', index: int = 0,
                 text: str = 'pressed') -> None:
        self.button, self.box, self.index, self.text = button, box, index, text


def _plain(t: TLV) -> str:
    return t.value.rstrip(b'\x00').decode('utf-8', 'replace')


def alert_fields(msg: UMMMsg) -> Alert:
    """An Alert from its fields, by meta word; with no Char[text], the first
    Char with no meta word is the message.  Raises ValueError, saying why,
    for an Alert that cannot be shown."""
    tlvs = decode_all(msg.tdata.value) if msg.tdata and msg.tdata.value else []
    tlvs, _ = split_source_router(tlvs)
    text = title = icon = None
    box: Optional[str] = None
    buttons: List[str] = []
    plain: List[str] = []
    timeout = 0
    for t in tlvs:
        if t.type_id == TLV_STRING:
            v = _plain(t)
            if t.meta == CHAR_META_TEXT and text is None:
                text = v
            elif t.meta == CHAR_META_SUBJECT and title is None:
                title = v
            elif t.meta == CHAR_META_BUTTON:
                if v.strip():
                    buttons.append(v.strip())
            elif t.meta == CHAR_META_BOX and box is None:
                box = v
            elif t.meta == CHAR_META_ICON and icon is None:
                icon = v.strip().lower()
            elif t.meta == 0:
                plain.append(v)
        elif t.type_id == TLV_INT and len(t.value) >= 4 and t.meta == INT_META_TIMEOUT:
            timeout = struct.unpack('!i', t.value[:4])[0]
    if text is None and plain:
        text = plain.pop(0)
    if not text:
        raise ValueError('an Alert needs Char[text], the message to show')
    if len(text) > MAX_TEXT:
        raise ValueError(f'the message is longer than {MAX_TEXT} characters')
    if len(buttons) > MAX_BUTTONS:
        raise ValueError(f'at most {MAX_BUTTONS} buttons, not {len(buttons)}')
    if len(set(b.lower() for b in buttons)) != len(buttons):
        raise ValueError('two buttons have the same label')
    if icon and icon not in ICONS:
        raise ValueError(f'Char[icon] is info, warning or stop, not "{icon}"')
    if not 0 <= timeout <= MAX_TIMEOUT:
        raise ValueError(f'Int[timeout] is 0 (none) to {MAX_TIMEOUT} seconds')
    return Alert(text, title or '', buttons, box, icon or '', timeout,
                 channel=getattr(msg, 'channel', 1) or 1, sent=sent_time(msg))


def sent_time(msg: UMMMsg) -> float:
    """When *msg* was sent, from its header's time; now if it has none."""
    tm = getattr(msg, 'tm', None)
    secs = getattr(tm, 'secs', 0) or 0
    if secs <= 0:
        return time.time()
    return secs + (getattr(tm, 'ms', 0) or 0) / 1000.0


# -- macOS: the system's own dialog, through osascript -------------------------

_MAC_ICONS = {'info': 'note', 'warning': 'caution', 'stop': 'stop'}


def mac_script(alert: Alert) -> List[str]:
    """The AppleScript for *alert*, as -e lines.  No text from the Alert is
    in the script: it arrives as arguments (item 1 is the message, 2 the
    title, 3 the box's starting text, 4 the timeout, then the buttons), so
    nothing in a message can be run.  The buttons are shown in reverse, so
    the first the Alert gave is on the right, macOS's place for the default."""
    n = len(alert.shown_buttons())
    dd = ('display dialog (item 1 of argv) buttons theButtons '
          'default button (item 1 of theButtons)')
    if alert.title:
        dd += ' with title (item 2 of argv)'
    if alert.box is not None:
        dd += ' default answer (item 3 of argv)'
    if alert.icon:
        dd += f' with icon {_MAC_ICONS[alert.icon]}'
    if alert.timeout:
        dd += ' giving up after ((item 4 of argv) as integer)'
    lines = ['on run argv',
             'set theButtons to {}',
             f'repeat with i from 5 to {4 + n}',
             'set beginning of theButtons to item i of argv',
             'end repeat',
             'set theButtons to reverse of theButtons',
             'activate',
             'try',
             f'set r to {dd}',
             'on error number -128',
             'return "-128" & linefeed & "false" & linefeed & ""',
             'end try',
             'set typed to ""']
    if alert.box is not None:
        lines.append('set typed to text returned of r')
    lines.append('set gaveUp to "false"')
    if alert.timeout:
        lines.append('if gave up of r then set gaveUp to "true"')
    lines += ['return (button returned of r) & linefeed & gaveUp & linefeed & typed',
              'end run']
    return lines


def mac_args(alert: Alert) -> List[str]:
    return ([alert.shown_text(), alert.title, alert.box or '', str(alert.timeout)]
            + alert.shown_buttons())


def mac_result(alert: Alert, out: str) -> Result:
    """The Result from what the script printed: the button, whether it gave
    up, and what was typed."""
    parts = out.rstrip('\n').split('\n', 2)
    while len(parts) < 3:
        parts.append('')
    button, gave_up, typed = parts
    shown = alert.shown_buttons()
    if gave_up == 'true':
        return Result('', typed if alert.box is not None else '', 0, 'timed out')
    if button == '-128':         # a button called Cancel, or Escape
        button = next((b for b in shown if b.lower() == 'cancel'), '')
        if not button:
            return Result('', '', 0, 'closed')
    index = shown.index(button) + 1 if button in shown else 0
    return Result(button, typed if alert.box is not None else '', index, 'pressed')


def show_mac(alert: Alert) -> Result:
    argv = ['osascript']
    for line in mac_script(alert):
        argv += ['-e', line]
    wait = alert.timeout + 30 if alert.timeout else None
    try:
        p = subprocess.run(argv + mac_args(alert), capture_output=True, text=True,
                           timeout=wait)
    except subprocess.TimeoutExpired:
        return Result('', '', 0, 'the window did not close')
    except OSError as exc:
        return Result('', '', 0, f'osascript could not run: {exc}')
    if p.returncode != 0:
        why = p.stderr.strip().splitlines()
        return Result('', '', 0, f"could not show the window: {why[-1] if why else p.returncode}")
    return mac_result(alert, p.stdout)


# -- Linux, the Pi and Windows: tkinter ---------------------------------------

def no_screen() -> str:
    """Why a window cannot be shown here, or ''."""
    if sys.platform.startswith('linux') and not (os.environ.get('DISPLAY')
                                                  or os.environ.get('WAYLAND_DISPLAY')):
        return 'no screen here: start umm_dialog from the desktop, not over ssh'
    return ''


def show_tk(alert: Alert) -> Result:
    why = no_screen()
    if why:
        return Result('', '', 0, why)
    try:
        import tkinter as tk
    except ImportError:
        return Result('', '', 0, 'tkinter is not installed: on Linux and the Pi, '
                                 'sudo apt install python3-tk, then restart umm_dialog')
    shown = alert.shown_buttons()
    out = {'r': Result('', '', 0, 'closed')}
    try:
        root = tk.Tk()
    except tk.TclError as exc:
        return Result('', '', 0, f'could not open a window: {exc}')
    root.title(alert.title or 'UMM')
    root.resizable(False, False)
    root.attributes('-topmost', True)
    body = tk.Frame(root, padx=18, pady=14)
    body.pack(fill='both', expand=True)
    if alert.icon:
        tk.Label(body, bitmap={'info': 'info', 'warning': 'warning',
                               'stop': 'error'}[alert.icon]).grid(row=0, column=0,
                                                                  sticky='n', padx=(0, 12))
    words = tk.Frame(body)
    words.grid(row=0, column=1, sticky='w')
    tk.Label(words, text=alert.text, justify='left', wraplength=420).pack(anchor='w')
    if alert.stamp():
        tk.Label(words, text=alert.stamp(), justify='left', fg='gray40').pack(
            anchor='w', pady=(8, 0))
    entry = None
    if alert.box is not None:
        entry = tk.Entry(body, width=40)
        entry.insert(0, alert.box)
        entry.grid(row=1, column=1, sticky='we', pady=(10, 0))
    row = tk.Frame(body)
    row.grid(row=2, column=0, columnspan=2, sticky='e', pady=(14, 0))

    def press(i: int) -> None:
        typed = entry.get() if entry is not None else ''
        out['r'] = Result(shown[i], typed, i + 1, 'pressed')
        root.destroy()

    for i, label in enumerate(shown):      # the first, the default, on the right
        b = tk.Button(row, text=label, width=8, command=lambda i=i: press(i),
                      default='active' if i == 0 else 'normal')
        b.pack(side='right', padx=(6, 0))
    root.bind('<Return>', lambda _e: press(0))
    cancel = next((i for i, b in enumerate(shown) if b.lower() == 'cancel'), None)
    if cancel is not None:
        root.bind('<Escape>', lambda _e: press(cancel))
    if alert.timeout:
        def give_up():
            typed = entry.get() if entry is not None else ''
            out['r'] = Result('', typed, 0, 'timed out')
            root.destroy()
        root.after(alert.timeout * 1000, give_up)
    root.lift()
    (entry or root).focus_force()
    root.mainloop()
    return out['r']


def default_shower() -> Callable[[Alert], Result]:
    return show_mac if sys.platform == 'darwin' else show_tk


# -- the agent ----------------------------------------------------------------

def _int(v: int, meta: int = 0) -> TLV:
    return TLV(type_id=TLV_INT, value=struct.pack('!i', v), meta=meta)


def _text(s: str, meta: int) -> TLV:
    return TLV(type_id=TLV_STRING, value=s.encode('utf-8', 'replace') + b'\x00', meta=meta)


def answer_tlvs(r: Result) -> List[TLV]:
    return [_text(r.button, CHAR_META_BUTTON), _text(r.box, CHAR_META_BOX),
            _int(r.index, INT_META_INDEX), _text(r.text, CHAR_META_TEXT)]


def capability(mtype: int, name: str):
    T = TLVSpec
    return make_capability(
        what='Dialog', instance=name, mtype=mtype,
        description="Shows a window on this machine's screen: a message, up to three "
                    "buttons and, if asked, a box to type in. Answers with the button "
                    "pressed and what was typed.",
        subtypes=[
            SubtypeSpec(ST_ALERT, 'Alert', 'Show a window, and answer when it closes.', 'in',
                        input_tlvs=[
                T(8, 'Char', 'The message.', meta=CHAR_META_TEXT),
                T(8, 'Char', 'A title.', meta=CHAR_META_SUBJECT, required=False),
                T(8, 'Char', 'A button: up to three, one per box, the first the default '
                             '(none: OK).', meta=CHAR_META_BUTTON, required=False,
                  repeated=True, most=MAX_BUTTONS),
                T(8, 'Char', 'A box to type in, starting with this text ("" for empty).',
                  meta=CHAR_META_BOX, required=False),
                T(8, 'Char', 'An icon: info, warning or stop.', meta=CHAR_META_ICON,
                  required=False, choices=['info', 'warning', 'stop']),
                T(2, 'Int', 'Seconds before it gives up and closes (0: never).',
                  meta=INT_META_TIMEOUT, required=False, minimum=0, maximum=MAX_TIMEOUT)],
                        response_subtype=ST_ANSWER),
            SubtypeSpec(ST_ANSWER, 'Answer', 'The window has closed: the button pressed '
                        'and what was typed.', 'out', responds_to=ST_ALERT,
                        output_tlvs=[
                T(8, 'Char', 'The button pressed ("" if none was).', meta=CHAR_META_BUTTON),
                T(8, 'Char', 'What was typed in the box.', meta=CHAR_META_BOX),
                T(2, 'Int', 'Which button, from 1 in the Alert\'s order (0: none).',
                  meta=INT_META_INDEX),
                T(8, 'Char', 'pressed, timed out, closed, or why it could not be shown.',
                  meta=CHAR_META_TEXT)]),
        ])


class Dialog:
    def __init__(self, agent: UMMAgent, mtype: int,
                 shower: Optional[Callable[[Alert], Result]] = None) -> None:
        self.agent, self.mtype = agent, mtype
        self.shower = shower or default_shower()
        self.waiting: 'queue.Queue[Optional[Alert]]' = queue.Queue()
        self.lock = threading.Lock()
        self.count = 0                       # waiting or showing
        self.worker = threading.Thread(target=self._worker, daemon=True, name='dialog')
        self.worker.start()

    def answer(self, r: Result, channel: int) -> None:
        self.agent.send(self.mtype, ST_ANSWER, answer_tlvs(r), channel=channel)

    def on_alert(self, msg: UMMMsg) -> None:
        ch = getattr(msg, 'channel', 1) or 1
        try:
            alert = alert_fields(msg)
        except ValueError as exc:
            self.answer(Result('', '', 0, str(exc)), ch)
            return
        with self.lock:
            if self.count >= MAX_WAITING:
                busy = True
            else:
                busy = False
                self.count += 1
        if busy:
            self.answer(Result('', '', 0, f'{MAX_WAITING} windows already waiting: '
                                          'not this one'), ch)
            return
        self.waiting.put(alert)

    def _worker(self) -> None:
        while True:
            alert = self.waiting.get()
            if alert is None:
                return
            try:
                r = self.shower(alert)
            except Exception as exc:                # never a silent death
                r = Result('', '', 0, f'could not show the window: {exc}')
            with self.lock:
                self.count -= 1
            try:
                self.answer(r, alert.channel)
            except Exception:
                pass

    def stop(self) -> None:
        self.waiting.put(None)


def main(argv=None) -> None:
    p = standard_parser("umm_dialog: shows a window on this machine's screen, with "
                        "buttons and a box to type in",
                        default_type=int(MType.DIALOG), default_name='umm_dialog')
    args = parse_standard(p, argv)
    agent = UMMAgent(host=args.host, port=args.port, process_name=args.name,
                     agent_mtype=args.type, reconnect=True)
    apply_permanent(agent, args)
    dialog = Dialog(agent, args.type)

    def stop(*_):
        try:
            agent.disconnect()
        finally:
            sys.exit(0)

    signal.signal(signal.SIGTERM, stop)
    try:
        agent.connect()
    except UMMConnectionError as exc:
        print(f"umm_dialog: {exc}", file=sys.stderr)
        sys.exit(1)
    register_capability_handler(agent, capability(args.type, args.name))
    agent.register(mtype=args.type, subtype=ST_ALERT, callback=dialog.on_alert)
    why = '' if sys.platform == 'darwin' else no_screen()
    how = "macOS's own dialogs" if sys.platform == 'darwin' else 'tkinter'
    print(f"[DIALOG] {args.name} (mtype {args.type}): ready, windows by {how}"
          + (f" - but {why}" if why else ''), flush=True)
    try:
        agent.run()
    except KeyboardInterrupt:
        pass


if __name__ == '__main__':
    main()
