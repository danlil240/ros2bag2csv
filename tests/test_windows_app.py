"""The desktop app for Windows. What the page asks of its window is checked on any system, the real window only on Windows."""
import faulthandler
import json
import os
import re
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest
from bagkit import pose_bag, pose_mcap
from test_ui import CHAT, Page

import ros2bag2csv_ui as ui
import ros2bag2csv_windows as win

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    """The app remembers things in a folder of the test. Other windows are only noted down."""
    monkeypatch.setenv('LOCALAPPDATA', str(tmp_path / 'home'))
    monkeypatch.setenv('XDG_DATA_HOME', str(tmp_path / 'home'))
    monkeypatch.chdir(tmp_path)
    started = []
    monkeypatch.setattr(win, 'start_app', lambda *bags: started.append([str(b) for b in bags]))
    return started


# A stand-in for the window

class Note:
    def __init__(self):
        self.handlers = []

    def __iadd__(self, handler):
        self.handlers.append(handler)
        return self


class FakeWebview:
    """What the app uses of pywebview."""

    class FileDialog:
        OPEN, FOLDER = 10, 20

    def create_window(self, title, url, **options):
        self.title, self.url, self.options, self.asked, self.answer, self.scripts, self.closed = title, url, options, [], None, [], 0
        self.events = type('Events', (), {'before_show': Note(), 'closing': Note()})()
        return self

    def create_file_dialog(self, kind, folder, file_types=()):
        self.asked.append((kind, folder))
        return self.answer and (str(self.answer),)

    def set_title(self, title):
        self.title = title

    def run_js(self, script):
        self.scripts.append(script)

    def destroy(self):
        self.closed += 1


@pytest.fixture
def fake(monkeypatch):
    monkeypatch.setattr(win, 'dark', lambda: False)
    monkeypatch.setattr(win.Window, 'on_gui', lambda self, work: work())
    windows = []

    def make(path=None):
        windows.append(win.Window(FakeWebview(), path and str(path)))
        windows[-1].page = Page(windows[-1].server)
        return windows[-1]
    yield make
    for window in windows:
        window.end()


def in_window(page):
    """Does the page know that it is in a window? Everybody on this computer can read it, so nothing else may be in it."""
    html = page.request('GET', '/', X_Key=None)[2].decode('utf-8')
    return bool(re.search(r'<script nonce="[^"]+">window\.ros2bag2csv = \{\};\n', html))


def ask(window, **message):
    status, _, data = window.page.request('POST', '/api/window', message)
    assert status == 200, data
    return json.loads(data)


def test_without_the_window_the_page_is_as_before():
    server = ui.make_server(0)
    threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True).start()
    page = Page(server)
    assert not in_window(page) and page.get('state')['given'] is None
    assert page.request('POST', '/api/window', {'what': 'new'})[0] == 404
    server.shutdown()
    server.server_close()


def test_only_the_page_can_use_the_window(fake, home):
    window = fake()
    assert window.page.request('POST', '/api/window', {'what': 'new'}, X_Key='wrong')[0] == 403 and not home


def test_the_page_gets_what_is_remembered(fake, tmp_path):
    odd = str(tmp_path / 'secret' / 'run')
    ui.save_state(recent=[odd], size=[900, 700], maximized=True)
    window = fake()
    assert in_window(window.page) and 'secret' not in window.page.request('GET', '/', X_Key=None)[2].decode('utf-8')
    assert window.page.get('state')['given'] == {'recent': [odd], 'folder': str(tmp_path)}
    assert (window.window.options['width'], window.window.options['height'], window.window.options['maximized']) == (900, 700, True)
    ask(window, what='recent', path='/other')
    assert ui.load_state()['recent'] == ['/other', odd]
    assert ask(window, what='target') == {'on': False, 'folder': ''}
    assert ask(window, what='target', target={'on': True, 'folder': str(tmp_path)}) == {'on': True, 'folder': str(tmp_path)}


def test_dialogs_and_the_title(fake, tmp_path):
    window = fake()
    path = pose_bag(tmp_path / 'run' / 'run_0.db3', 5)
    window.window.answer = tmp_path
    assert ask(window, what='folder', title='x', start=str(tmp_path / 'not there')) == str(tmp_path)
    window.window.answer = None
    assert ask(window, what='folder', title='x', start=str(tmp_path)) is None
    assert window.window.asked == [(20, str(Path.home())), (20, str(tmp_path))]
    window.window.answer = path
    ask(window, what='choose')
    assert window.page.wait()['kind'] == 'open' and window.path == str(tmp_path / 'run') and window.window.scripts == ['location.reload()']
    ask(window, what='bag', name='run', path=window.path)
    assert window.window.title == 'run - ros2bag2csv'
    ask(window, what='bag')
    assert window.window.title == 'ros2bag2csv'


def test_other_bags_get_windows_of_their_own(fake, home, tmp_path, monkeypatch):
    window = fake()
    a, b = pose_bag(tmp_path / 'a.db3', 5), pose_mcap(tmp_path / 'b.mcap', 5)
    ask(window, what='open', path=str(a))
    ask(window, what='new')
    assert home == [[str(a)], []]
    window.dropped([str(a), str(b)])
    window.page.wait()
    assert window.path == str(a) and home[2:] == [[str(b)]]
    monkeypatch.setattr(win.Window, 'busy', lambda _: True)
    window.dropped([str(b)])
    assert window.path == str(a) and home[3:] == [[str(b)]]


def test_only_dropped_files_are_taken_from_the_page(fake, monkeypatch):
    window, seen = fake(), []
    monkeypatch.setattr(window, 'dropped', seen.append)

    class Args:
        WebMessageAsJson, AdditionalObjects = '"something"', None
    window.on_drop(None, Args)
    Args.WebMessageAsJson = '"FilesDropped"'
    window.on_drop(None, Args)
    Args.AdditionalObjects = [type('File', (), {'Path': 'x'}), object()]
    window.on_drop(None, Args)
    end = time.time() + 5
    while len(seen) < 2 and time.time() < end:
        time.sleep(0.01)
    assert sorted(seen) == [[], ['x']]


def test_a_page_that_never_comes_is_opened_in_the_browser(fake, monkeypatch):
    monkeypatch.setattr(win, 'PATIENCE', 0.05)
    window = fake()
    end = time.time() + 5
    while not window.window.closed and time.time() < end:
        time.sleep(0.01)
    assert window.failed and window.window.closed == 1


def test_without_pywebview_the_browser_is_used(monkeypatch, tmp_path):
    asked = []

    def missing():
        raise ImportError('no webview')
    monkeypatch.setattr(win, 'library', missing)
    monkeypatch.setattr(win, 'start_browser', lambda bags, why: asked.append((bags, str(why))))
    path = pose_bag(tmp_path / 'a.db3', 5)
    assert win.main([str(path)]) == 0 and asked == [([str(path)], 'no webview')]


def save_many(n):
    for i in range(15):
        ui.remember_bag('/bag/%d/%d' % (n, i))
        ui.load_state()


def test_windows_that_save_at_the_same_time_lose_nothing():
    ui.save_state(size=[700, 500])
    threads = [threading.Thread(target=save_many, args=(n,)) for n in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    state = ui.load_state()
    assert state['size'] == [700, 500] and len(set(state['recent'])) == 8 and not list(ui.state_file().parent.glob('*.part'))


def test_a_question_is_asked_once_and_not_for_a_dead_window(fake, monkeypatch):
    window, asked = fake(), []
    monkeypatch.setattr(window, 'busy', lambda: True)

    def confirm():
        asked.append(window.on_close())  # closed again while the question is there
        return False
    monkeypatch.setattr(window, 'confirm', confirm)
    assert window.on_close() is False and asked == [False]


# The command

def test_the_command_leads_to_each_part(home, tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(sys, 'argv', ['ros2bag2csv.exe'])
    path = pose_bag(tmp_path / 'a.db3', 5)
    assert win.command(['info', str(path)]) == 0 and '/robot/pose' in capsys.readouterr().out
    assert sys.argv[0].endswith('ros2bag2csv.py')
    assert win.command([str(path)]) == 0 and win.command([]) == 0 and home == [[str(path)], []]
    assert win.command(['exprot', str(path)]) == 1 and '"exprot"' in capsys.readouterr().err
    with pytest.raises(SystemExit):
        win.command(['browser', '--help'])
    assert '--no-browser' in capsys.readouterr().out


def test_the_help_is_the_same_on_both_systems(capsys):
    assert win.command(['--help']) == 0
    text = (ROOT / 'ros2bag2csv').read_text('utf-8')
    assert capsys.readouterr().out == text.split("<<'TEXT'\n")[1].split('TEXT\n')[0]


# The real window

def real():
    if os.name != 'nt':
        return 'needs Windows'
    try:
        win.library()
    except Exception as e:
        return str(e) or type(e).__name__


needs_window = pytest.mark.skipif(bool(real()), reason=str(real()))


class Driver:
    """Clicks and reads through the page in the real window, from a thread. The window itself runs in the main thread, as it must."""

    def __init__(self, path=None):
        self.webview = win.library()
        self.app = win.Window(self.webview, path and str(path))
        self.window, self.page, self.error = self.app.window, Page(self.app.server), None

    def run(self, steps):
        def work():
            try:
                self.see("!!document.querySelector('main *')")
                steps(self)
            except BaseException as e:
                self.error = e
            finally:
                self.app.confirm = lambda: True
                if self.webview.windows:
                    self.window.destroy()
        thread = threading.Thread(target=work, daemon=True)
        thread.start()
        faulthandler.dump_traceback_later(20, exit=True)  # a window that hangs must not stay on the screen
        try:
            self.webview.start(icon=str(win.ICON))
        finally:
            faulthandler.cancel_dump_traceback_later()
            self.app.end()
        thread.join(10)
        if self.error:
            raise self.error

    def ask(self, what):
        """Reads from the window, in its own thread. From another one, Python's lock would block both."""
        got = []
        self.app.on_gui(lambda: got.append(what(self.window.native)))
        return got[0]

    def title(self):
        return self.ask(lambda native: str(native.Text))

    def zoomed(self):
        return self.ask(lambda native: native.browser.webview.ZoomFactor)

    def js(self, script):
        return self.window.run_js('(() => { const got = %s; return got === undefined ? null : got; })()' % script)

    def until(self, what, seconds=15):
        end = time.time() + seconds
        while True:
            got = what()
            if got:
                return got
            assert time.time() < end, 'this did not happen in time'
            time.sleep(0.02)

    def see(self, script):
        return self.until(lambda: self.js(script))


CLICK = "[...document.querySelectorAll('button')].find(b => b.textContent.trim() === '%s').click()"


@needs_window
def test_a_bag_opens_and_is_exported_in_the_window(tmp_path):
    path = pose_bag(tmp_path / 'my run' / 'my run_0.db3', 20).parent
    ui.save_state(size=[900, 600])

    def steps(d):
        d.until(lambda: d.title() == 'my run - ros2bag2csv')
        assert d.js("getComputedStyle(document.querySelector('.top')).display") != 'none' and not d.js("document.getElementById('choose').hidden")
        assert ui.load_state()['recent'] == [str(path)]
        d.page.export([CHAT], tmp_path / 'out')
    Driver(path).run(steps)
    assert (tmp_path / 'out' / 'chatter.csv').is_file()
    assert ui.load_state()['size'] == [900, 600]


@needs_window
def test_dropping_a_bag_opens_it(tmp_path, home):
    a, b = pose_bag(tmp_path / 'a.db3', 5), pose_bag(tmp_path / 'b.db3', 5)

    def steps(d):
        for kind in ('dragEnter', 'dragOver', 'drop'):  # as the mouse does it, with real files
            event = json.dumps({'type': kind, 'x': 200, 'y': 200, 'data': {'items': [], 'files': [str(a), str(b)], 'dragOperationsMask': 1}})
            d.app.on_gui(lambda: d.window.native.browser.webview.CoreWebView2.CallDevToolsProtocolMethodAsync('Input.dispatchDragEvent', event))
            time.sleep(0.2)
            if kind == 'dragOver':
                assert d.js("document.body.classList.contains('drop')")
        d.until(lambda: d.app.path == str(a) and d.title().startswith('a'))
        d.until(lambda: home == [[str(b)]])
    Driver().run(steps)


@needs_window
def test_the_chosen_folder_reaches_the_page(tmp_path):
    path = pose_bag(tmp_path / 'run.db3', 5)

    def steps(d):
        d.window.create_file_dialog = lambda *_, **__: (str(tmp_path / 'chosen'),)
        d.see('!!app.bag')
        d.js("askFolder('x', '', %s, 'ok', true).then(p => { window.answer = p; }) && 1" % json.dumps(str(tmp_path / 'run_export')))
        assert d.see('window.answer') == str(tmp_path / 'chosen' / 'run_export')
    Driver(path).run(steps)


@needs_window
def test_zoom_and_shortcuts(home):
    def press(d, key):
        d.js("dispatchEvent(new KeyboardEvent('keydown', {key: '%s', ctrlKey: true, cancelable: true}))" % key)

    def steps(d):
        press(d, '+')
        d.until(lambda: d.zoomed() > 1.05)
        press(d, '0')
        d.until(lambda: d.zoomed() == 1)
        d.js("dispatchEvent(new KeyboardEvent('keydown', {key: '\\u05de', code: 'KeyN', ctrlKey: true}))")  # with a Hebrew keyboard
        d.until(lambda: home == [[]])
        press(d, 'w')
        d.until(lambda: not d.webview.windows)
    Driver().run(steps)


@needs_window
def test_closing_while_an_export_runs_asks_first(tmp_path, monkeypatch, ros2bag2csv):
    path, go, asked = pose_bag(tmp_path / 'run.db3', 5), threading.Event(), []
    monkeypatch.setattr(ros2bag2csv, 'export', lambda *_: go.wait(20))

    def steps(d):
        d.see('!!app.bag')
        d.page.post('export', topics=[CHAT], out=str(tmp_path / 'out'), formats=['csv'])
        d.app.confirm = lambda: asked.append(1)  # no
        d.window.destroy()
        time.sleep(0.3)
        assert asked == [1] and d.webview.windows and d.js('1 + 1') == 2
        go.set()
    Driver(path).run(steps)


@needs_window
def test_the_app_runs_without_a_console(tmp_path):
    """As from the Start menu: pythonw has no sys.stdout."""
    path = pose_bag(tmp_path / 'run.db3', 5)
    code = ('import sys, threading, time; sys.path.insert(0, %r); assert sys.stdout is None; import ros2bag2csv_windows as w\n'
            'def end():\n    w_ = made[0]\n    while not (w_.server.shown.is_set() and w_.server.session.bag): time.sleep(.05)\n    time.sleep(.5); w_.window.destroy()\n'
            'made = []; old = w.Window.__init__\n'
            'def new(self, *a):\n    old(self, *a); made.append(self); threading.Thread(target=end, daemon=True).start()\n'
            'w.Window.__init__ = new\nsys.exit(w.main([%r]))') % (str(ROOT), str(path))
    p = subprocess.run([str(Path(sys.executable).with_name('pythonw.exe')), '-c', code], timeout=60)
    assert p.returncode == 0 and ui.load_state()['recent'] == [str(path)]
