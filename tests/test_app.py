"""The desktop app, on a virtual screen of its own (Xvfb), away from the desktop, the settings and the running apps of the user."""
import json
import os
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest
from bagkit import pose_bag, pose_mcap

pytestmark = pytest.mark.filterwarnings('ignore::DeprecationWarning')
SCRIPT = Path(__file__).resolve().parent.parent / 'ros2bag2csv_app.py'
gi = pytest.importorskip('gi')
try:
    gi.require_version('Gtk', '3.0')
    gi.require_version('WebKit2', '4.1')
except ValueError as e:
    pytest.skip(str(e), allow_module_level=True)
if not shutil.which('Xvfb'):
    pytest.skip('needs Xvfb', allow_module_level=True)


@pytest.fixture(scope='module')
def screen(tmp_path_factory):
    """Starts the virtual screen. Returns the module with the app."""
    home = tmp_path_factory.mktemp('home')
    read, write = os.pipe()
    x = subprocess.Popen(['Xvfb', '-displayfd', str(write), '-screen', '0', '1440x900x24', '-nolisten', 'tcp'], pass_fds=[write], stderr=subprocess.DEVNULL)
    os.close(write)
    number = os.read(read, 10).decode().strip()
    os.close(read)
    patch = pytest.MonkeyPatch()
    patch.delenv('WAYLAND_DISPLAY', raising=False)
    for name, value in {'DISPLAY': ':' + number, 'GDK_BACKEND': 'x11', 'DBUS_SESSION_BUS_ADDRESS': 'disabled:', 'NO_AT_BRIDGE': '1', 'GSETTINGS_BACKEND': 'memory',
                        'XDG_DATA_HOME': str(home / 'data'), 'XDG_CONFIG_HOME': str(home / 'config'), 'XDG_CACHE_HOME': str(home / 'cache')}.items():
        patch.setenv(name, value)
    import ros2bag2csv_app
    yield ros2bag2csv_app
    patch.undo()
    x.terminate()
    x.wait()


class Driver:
    """Runs the app inside the test, and clicks and reads through the page in its window."""

    def __init__(self, module):
        from gi.repository import GLib
        self.module, self.context, self.app = module, GLib.MainContext.default(), module.App()
        self.app.register(None)

    def until(self, what, seconds=8):
        end = time.time() + seconds
        while True:
            for _ in range(50):
                if not self.context.iteration(False):
                    break
            got = what()
            if got:
                return got
            assert time.time() < end, 'this did not happen in time'
            time.sleep(0.005)

    def js(self, script, window=None):
        """The value of the script in the page."""
        got = []

        def done(view, result):
            try:
                got.append(json.loads(view.evaluate_javascript_finish(result).to_string()))
            except Exception as e:
                got.append(e)
        (window or self.window).view.evaluate_javascript('JSON.stringify((() => { return %s; })() ?? null)' % script, -1, None, None, None, done)
        self.until(lambda: got)
        if isinstance(got[0], Exception):
            raise got[0]
        return got[0]

    def see(self, script, window=None):
        return self.until(lambda: self.js(script, window))

    @property
    def window(self):
        return self.app.get_windows()[0]  # the one used last

    def start(self, *paths):
        self.app.open_paths([str(p) for p in paths])
        self.until(lambda: self.window.ready)
        return self.window


@pytest.fixture
def app(screen, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    shutil.rmtree(screen.state_file().parent, ignore_errors=True)
    driver = Driver(screen)
    yield driver
    monkeypatch.setattr(screen.Window, 'confirm', lambda *_: True)
    for window in driver.app.get_windows():
        window.close()
    driver.until(lambda: not driver.app.get_windows())


def bag(folder, name='run', count=20, files=1):
    (folder / name).mkdir(parents=True)
    for i in range(files):
        pose_bag(folder / name / ('%s_%d.db3' % (name, i)), count)
    return folder / name


CLICK = "[...document.querySelectorAll('button')].find(b => b.textContent.trim() === '%s').click()"


# Copying

def test_the_copy_button_fills_the_clipboard(app, tmp_path):
    from gi.repository import Gdk, Gtk
    path = bag(tmp_path)
    clipboard = Gtk.Clipboard.get(Gdk.SELECTION_CLIPBOARD)
    clipboard.set_text('something older', -1)
    app.start(path)
    app.see("!!document.querySelector('details summary')")
    app.js("document.querySelector('details summary').click()")
    app.see("!!document.querySelector('.command button')")
    app.js("document.querySelector('.command button').click()")
    said = []
    clipboard.request_text(lambda _, text: said.append(text))
    app.until(lambda: said and (said[-1] != 'something older' or clipboard.request_text(lambda _, text: said.append(text))))
    assert 'ros2bag2csv.py export' in said[-1] and str(path) in said[-1]


def test_no_scroll_bar_covers_the_copy_button(app, tmp_path):
    deep = tmp_path.joinpath(*['a_folder_with_a_long_name_%d' % i for i in range(9)])
    app.start(bag(deep))
    app.see("!!document.querySelector('details summary')")
    app.js("document.querySelector('details summary').click()")
    app.see("!!document.querySelector('.command button')")
    # an element that scrolls draws its scroll bar over everything inside it
    assert app.js('''(() => { for (let e = document.querySelector('.command button').parentElement; e.id !== 'command'; e = e.parentElement)
                                 if (e.scrollHeight > e.clientHeight && getComputedStyle(e).overflowY !== 'visible') return e.className;
                               return 'none'; })()''') == 'none'
    assert app.js("[...document.querySelectorAll('.command, .command *')].some(e => e.scrollHeight > e.clientHeight + 1 && getComputedStyle(e).overflowY === 'auto')")


# Opening

def test_a_bag_opens_in_a_native_window(app, tmp_path):
    path = bag(tmp_path)
    window = app.start(path)
    app.until(lambda: window.header.get_title() == 'run')
    assert window.header.get_subtitle() == str(path) and window.get_title() == 'run'
    assert app.see("document.querySelectorAll('.row.topic').length") == 2
    assert app.js("getComputedStyle(document.querySelector('.top')).display") == 'none'  # the window has a title bar already


def test_an_mcap_bag_opens_in_a_native_window(app, tmp_path):
    pose_mcap(tmp_path / 'run' / '0_run_2026_12_24-15_10_58.mcap', count=30)
    window = app.start(tmp_path / 'run' / '0_run_2026_12_24-15_10_58.mcap')
    app.until(lambda: window.header.get_title() == 'run')
    assert '60 messages' in app.see("document.querySelector('.facts').innerText") and '/robot/pose' in app.see("document.querySelector('main').innerText")


def test_without_a_bag_the_start_page_is_shown(app):
    window = app.start()
    assert app.see("document.querySelector('.start h1')?.textContent") == 'Open a bag'
    assert window.header.get_title() == 'ros2bag2csv' and not window.home.get_visible()


def test_bags_opened_before_are_remembered(app, screen, tmp_path):
    path = bag(tmp_path / 'trips')
    app.start(path)
    app.until(lambda: screen.load_state()['recent'] == [str(path)])
    app.window.close()
    app.until(lambda: not app.app.get_windows())
    app.start()
    assert app.see("document.querySelector('.recent')?.innerText").split('\n', 1)[1].strip() == str(path)
    app.js("document.querySelector('.recent button').click()")
    app.until(lambda: app.window.header.get_title() == 'run')


def test_back_to_the_start_page(app, tmp_path):
    window = app.start(bag(tmp_path))
    app.until(lambda: window.home.get_visible())
    window.home.clicked()
    assert app.see("document.querySelector('.start h1')?.textContent")
    app.until(lambda: window.header.get_title() == 'ros2bag2csv' and not window.home.get_visible())


def test_a_bag_that_cannot_be_opened_is_explained(app, tmp_path):
    (tmp_path / 'x.db3').write_text('nothing useful')
    app.start(tmp_path / 'x.db3')
    assert 'x.db3' in app.see("document.querySelector('.notice.bad')?.innerText")


@pytest.mark.parametrize('names, given, opened', [
    (['run/run_0.db3', 'run/metadata.yaml'], 'run/run_0.db3', 'run'), (['run/run_0.db3', 'run/run_1.db3'], 'run/run_1.db3', 'run'),
    (['run/run_0.db3'], 'run/run_0.db3', 'run'), (['run/run_0.db3'], 'run', 'run'), (['all/a.db3', 'all/b.db3'], 'all/b.db3', 'all/b.db3'),
    (['all/a.db3'], 'all/a.db3', 'all/a.db3'), ([], 'gone.db3', 'gone.db3'),
    (['run/0_run_2026_12_24-15_10_58.mcap'], 'run/0_run_2026_12_24-15_10_58.mcap', 'run'), (['run/run_0.mcap', 'run/metadata.yaml'], 'run/run_0.mcap', 'run'),
    (['run/0_x_2026_12_24-15_10_58.mcap', 'run/1_x_2026_12_24-15_11_58.mcap'], 'run/1_x_2026_12_24-15_11_58.mcap', 'run'),
    (['all/a.mcap', 'all/b.mcap'], 'all/a.mcap', 'all/a.mcap')])
def test_a_file_of_a_bag_opens_the_whole_bag(screen, tmp_path, names, given, opened):
    for name in names:
        (tmp_path / name).parent.mkdir(exist_ok=True)
        (tmp_path / name).write_text('')
    assert screen.whole_bag(str(tmp_path / given)) == str(tmp_path / opened)


def test_a_file_next_to_the_bag_in_its_folder_is_opened_itself(screen, tmp_path):
    folder = bag(tmp_path)
    copy = pose_mcap(folder / 'run_0.mcap', 20)
    (folder / 'metadata.yaml').write_text('rosbag2_bagfile_information:\n  relative_file_paths:\n    - run_0.db3\n')
    assert screen.whole_bag(str(folder / 'run_0.db3')) == str(folder) and screen.whole_bag(str(copy)) == str(copy)
    (folder / 'metadata.yaml').write_text('rosbag2_bagfile_information:\n  message_count: 5\n')  # nothing says which one is the bag
    assert screen.whole_bag(str(folder / 'run_0.db3')) == str(folder / 'run_0.db3')


def test_the_open_button_uses_the_file_dialog_of_the_system(app, tmp_path, monkeypatch):
    path = bag(tmp_path, files=2)
    window = app.start()
    asked = []
    monkeypatch.setattr(type(window), 'choose', lambda self, action, title, folder, done: (asked.append(folder), done(str(path / 'run_1.db3'))))
    window.open_button.clicked()
    app.until(lambda: window.header.get_title() == 'run')
    assert len(asked) == 1 and window.server.session.overview['files'] == ['run_0.db3', 'run_1.db3']


def test_a_dropped_bag_is_opened(app, tmp_path):
    window = app.start()
    path = bag(tmp_path, 'with space é')
    window.dropped(['https://example.org/x', path.as_uri()])
    app.until(lambda: window.header.get_title() == 'with space é')


def test_another_bag_gets_its_own_window(app, tmp_path, monkeypatch):
    first, second = bag(tmp_path, 'first'), bag(tmp_path, 'second')
    empty = app.start()
    app.app.open_paths([str(first)])
    app.until(lambda: empty.header.get_title() == 'first')  # the empty window is used
    app.app.open_paths([str(second)])
    app.until(lambda: {w.header.get_title() for w in app.app.get_windows()} == {'first', 'second'})
    shown = []
    monkeypatch.setattr(type(empty), 'present', lambda window: shown.append(window))
    app.app.open_paths([str(first)])
    assert shown == [empty] and len(app.app.get_windows()) == 2  # already open, so its window comes to the front


def test_the_window_stays_on_its_page(app, tmp_path):
    window = app.start(bag(tmp_path))
    app.see("!!document.querySelector('.row.topic')")
    address = window.view.get_uri()
    for elsewhere in ('http://127.0.0.1:9/', 'file:///etc/hostname', 'https://example.org/'):
        app.js("location.assign('%s')" % elsewhere)
        time.sleep(0.1)
        assert app.js('location.href') == address


# Dialogs and exports

def test_folders_are_chosen_with_the_dialog_of_the_system(app, tmp_path, monkeypatch):
    window = app.start(bag(tmp_path))
    answers, asked = [None, str(tmp_path / 'elsewhere')], []
    monkeypatch.setattr(type(window), 'choose', lambda self, action, title, folder, done: (asked.append((title, folder)), done(answers.pop(0))))
    before = app.see("document.getElementById('out')?.value")
    press = "document.querySelector('#out').parentNode.querySelector('button').click()"
    app.js(press)
    app.until(lambda: len(asked) == 1)
    assert app.js("document.getElementById('out').value") == before and app.js("document.querySelectorAll('dialog').length") == 0
    app.js(press)
    app.see("document.getElementById('out').value === '%s'" % (tmp_path / 'elsewhere' / 'run_export'))
    assert 'run_export' in asked[0][0] and asked[0][1] == str(tmp_path)


def test_an_export_from_the_window(app, tmp_path):
    app.start(bag(tmp_path))
    app.see("document.getElementById('go') && !document.getElementById('go').disabled")
    app.js("document.getElementById('go').click()")
    assert 'Exported 40 messages' in app.see("document.querySelector('.result')?.innerText")
    assert (tmp_path / 'run_export' / 'chatter.csv').exists()


# A folder for all exports

def press(app, script):
    app.see('!!' + script)
    app.js(script + '.click()')


def test_the_folder_for_exports_is_remembered(app, screen, tmp_path, monkeypatch):
    first, second = bag(tmp_path, 'first'), bag(tmp_path, 'second')
    window = app.start(first)
    assert app.see("document.getElementById('out')?.value") == str(tmp_path / 'first_export')  # the default: next to the bag
    monkeypatch.setattr(type(window), 'choose', lambda self, action, title, folder, done: done(str(tmp_path / 'all')))
    press(app, "document.querySelector('#out').parentNode.querySelector('button')")
    app.see("document.getElementById('out').value === '%s'" % (tmp_path / 'all' / 'first_export'))
    assert app.js("document.querySelector('[name=place]:checked').value") == 'folder'
    app.until(lambda: screen.load_state()['target'] == {'on': True, 'folder': str(tmp_path / 'all')})
    window.open(str(second))  # the next bag in the same window
    app.see("document.getElementById('out')?.value === '%s'" % (tmp_path / 'all' / 'second_export'))
    window.close()
    app.until(lambda: not app.app.get_windows())
    app.start(first)  # after a new start
    app.see("document.getElementById('out')?.value === '%s'" % (tmp_path / 'all' / 'first_export'))
    app.see("!document.getElementById('go').disabled")
    press(app, "document.getElementById('go')")
    assert 'Exported 40 messages' in app.see("document.querySelector('.result')?.innerText")
    assert (tmp_path / 'all' / 'first_export' / 'chatter.csv').exists()
    press(app, "document.querySelector('[name=place][value=bag]')")
    app.see("document.getElementById('out').value === '%s'" % (tmp_path / 'first_export'))
    app.until(lambda: screen.load_state()['target']['on'] is False)


def test_a_typed_folder_is_for_one_export_only(app, screen, tmp_path):
    app.start(bag(tmp_path))
    app.see("!!document.getElementById('out')")
    app.js("(() => { const i = document.getElementById('out'); i.value = '%s'; i.dispatchEvent(new Event('input')); })()" % (tmp_path / 'once'))
    app.see("!document.getElementById('go').disabled")
    press(app, "document.getElementById('go')")
    assert str(tmp_path / 'once') in app.see("document.querySelector('.result')?.innerText")
    app.see("document.getElementById('out').value === '%s'" % (tmp_path / 'run_export'))
    assert screen.load_state()['target']['on'] is False and not (tmp_path / 'run_export').exists()


# Many bags

def field(tmp_path):
    for day in ('monday', 'tuesday'):
        bag(tmp_path / 'field' / day, 'run_1')
    (tmp_path / 'field' / 'broken.db3').write_text('nothing useful')
    return tmp_path / 'field'


ROWS = "[...document.querySelectorAll('#bags .bagrow')].map(r => [r.querySelector('.open').textContent, r.querySelector('.state').textContent, r.querySelector('.why').textContent])"


def test_all_bags_below_a_folder_are_exported_from_the_start_page(app, tmp_path, monkeypatch):
    root = field(tmp_path)
    monkeypatch.chdir(root)
    window = app.start()
    app.see("[...document.querySelectorAll('.entry')].some(e => e.textContent.includes('monday'))")
    press(app, "document.getElementById('find')")
    assert [r[0] for r in app.see("document.querySelectorAll('#bags .bagrow').length === 3 && " + ROWS)] == ['broken.db3', 'monday/run_1', 'tuesday/run_1']
    app.until(lambda: window.header.get_title() == 'field' and window.home.get_visible())
    app.see("document.getElementById('go').textContent === 'Export 3 bags' && !document.getElementById('go').disabled")
    press(app, "document.getElementById('go')")
    assert 'Exported 2 of 3 bags' in app.see("document.querySelector('.result')?.innerText")
    rows = app.js(ROWS)
    assert [r[1][1:] for r in rows] == ['failed', 'done', 'done'] and 'nothing left to recover' in rows[0][2]
    assert (root / 'monday' / 'run_1_export' / 'chatter.csv').exists()
    window.home.clicked()
    app.see("document.querySelector('.start h1')?.textContent")
    app.until(lambda: window.header.get_title() == 'ros2bag2csv')


def test_mcap_bags_are_exported_from_the_list(app, tmp_path):
    pose_mcap(tmp_path / 'field' / 'monday' / 'run_1' / '0_run_1_2026_12_24-15_10_58.mcap', 20)
    bag(tmp_path / 'field' / 'tuesday', 'run_2')
    app.start(tmp_path / 'field')
    app.see("document.getElementById('go')?.textContent === 'Export 2 bags' && !document.getElementById('go').disabled")
    press(app, "document.getElementById('go')")
    assert 'Exported 2 of 2 bags' in app.see("document.querySelector('.result')?.innerText")
    days = [tmp_path / 'field' / name / 'chatter.csv' for name in ('monday/run_1_export', 'tuesday/run_2_export')]
    assert days[0].read_bytes() == days[1].read_bytes()
    press(app, "document.querySelector('#bags .open')")
    app.until(lambda: {w.header.get_title() for w in app.app.get_windows()} == {'field', 'run_1'})


def test_a_dropped_folder_with_bags_shows_the_list(app, tmp_path):
    root = field(tmp_path)
    (root / 'broken.db3').unlink()
    window = app.start()
    window.dropped([root.as_uri()])
    app.until(lambda: window.header.get_title() == 'field')
    app.see("document.querySelectorAll('#bags .bagrow').length === 2")
    app.app.open_paths([str(tmp_path / 'field' / 'monday' / 'run_1')])  # the list stays, the bag gets a window of its own
    app.until(lambda: {w.header.get_title() for w in app.app.get_windows()} == {'field', 'run_1'})


def test_a_bag_of_the_list_opens_in_a_window_of_its_own(app, tmp_path):
    window = app.start(field(tmp_path) / 'monday')
    press(app, "document.querySelector('#bags .open')")
    app.until(lambda: {w.header.get_title() for w in app.app.get_windows()} == {'monday', 'run_1'})
    assert window.header.get_title() == 'monday'


def test_a_bag_opens_from_a_list_that_was_made_from_its_own_folder(app, tmp_path):
    path = bag(tmp_path / 'field', 'run_1')
    folder = path if path.is_dir() else path.parent
    window = app.start()
    app.see("!!document.getElementById('find')")
    window.server.session.start('find', window.server.session.find, str(folder))
    app.until(lambda: window.server.session.job.state == 'done')
    window.path = str(folder)
    app.app.open_paths([str(window.server.session.found.bags[0].path)])
    app.until(lambda: len(app.app.get_windows()) == 2)


def test_the_lines_belong_to_the_settings_of_the_export(app, tmp_path):
    root = field(tmp_path)
    (root / 'broken.db3').unlink()
    app.start(root)
    app.see("document.querySelectorAll('#bags .bagrow').length === 2 && !document.getElementById('go').disabled")
    press(app, "document.getElementById('go')")
    app.see("document.querySelector('.result')?.innerText.includes('Exported 2 of 2 bags')")
    both = ROWS + ".every(r => r[1].endsWith('%s'))"
    assert app.js(both % 'done')
    press(app, "document.querySelector('[name=format][value=jsonl]')")
    app.see(both % 'not replaced')
    press(app, "document.querySelector('[name=format][value=csv]')")
    app.see(both % 'done')
    app.see("!document.getElementById('f-force').hidden")
    press(app, "document.getElementById('force')")
    app.see(both % 'will be replaced')
    press(app, "document.getElementById('force')")
    press(app, "document.querySelector('[name=place][value=folder]')")
    app.js("(() => { const i = document.getElementById('target'); i.value = '%s'; i.dispatchEvent(new Event('input')); })()" % (tmp_path / 'elsewhere'))
    app.see(ROWS + ".every(r => r[1] === '')")


def test_the_filter_limits_what_the_box_for_all_changes(app, tmp_path):
    app.start(field(tmp_path))
    app.see("document.querySelectorAll('#bags .bagrow').length === 3")
    typed = "(() => { const i = document.querySelector('.tools input'); i.value = '%s'; i.dispatchEvent(new Event('input')); const a = document.getElementById('all'); return [a.checked, a.indeterminate]; })()"
    assert app.js(typed % 'day') == [True, False]
    app.js("document.getElementById('all').click()")
    assert app.js(typed % '') == [False, True] and app.js("document.getElementById('chosen').textContent") == '1 of 3 bags chosen'
    assert app.js(typed % 'broken') == [True, False]


def test_chosen_bags_go_to_one_folder_and_are_skipped_the_next_time(app, tmp_path, screen):
    root = field(tmp_path)
    (root / 'broken.db3').unlink()
    screen.save_state(target={'on': True, 'folder': str(tmp_path / 'all')})
    app.start(root)
    press(app, "document.querySelector('#bags .bagrow input')")
    app.see("document.getElementById('go').textContent === 'Export 1 bag' && !document.getElementById('go').disabled")
    press(app, "document.getElementById('go')")
    assert 'Exported 1 of 1 bag' in app.see("document.querySelector('.result')?.innerText")
    assert (tmp_path / 'all' / 'tuesday' / 'run_1_export' / 'chatter.csv').exists() and not (tmp_path / 'all' / 'monday').exists()
    press(app, "document.getElementById('all')")
    app.see("document.getElementById('amount').textContent.includes('1 of them has an export already')")
    assert app.js("document.getElementById('f-force').hidden") is False
    press(app, "document.getElementById('go')")
    app.see("document.querySelector('.result')?.innerText.includes('Exported 2 of 2 bags')")
    assert [r[1][1:] for r in app.js(ROWS)] == ['done', 'already exported']
    app.js("window.before = true")
    app.window.view.reload()
    app.see("!window.before && document.querySelector('.result')?.innerText.includes('Exported 2 of 2 bags')")  # nothing is lost with the page
    app.see("!document.getElementById('f-force').hidden && !document.getElementById('go').disabled")
    press(app, "document.getElementById('force')")
    press(app, "document.getElementById('go')")
    app.see(ROWS + ".every(r => r[1].endsWith('done'))")
    app.see("!document.getElementById('force').checked")


def test_closing_while_an_export_runs_asks_first(app, tmp_path, monkeypatch, ros2bag2csv):
    monkeypatch.setattr(ros2bag2csv.Progress, 'pause', 0)
    window = app.start(bag(tmp_path, count=60000))
    session, port = window.server.session, window.server.server_address[1]
    app.see("document.getElementById('go') && !document.getElementById('go').disabled")
    app.js("document.getElementById('go').click()")
    app.until(lambda: session.job.kind == 'export')
    answers = [False, True]
    monkeypatch.setattr(type(window), 'confirm', lambda *_: answers.pop(0))
    window.close()
    app.until(lambda: len(answers) == 1)
    assert app.app.get_windows() == [window] and session.job.state == 'running'
    window.close()
    app.until(lambda: not app.app.get_windows())
    app.until(lambda: session.job.state == 'stopped' and session.bag is None)
    with pytest.raises(OSError):
        __import__('socket').create_connection(('127.0.0.1', port), 1)


def test_the_size_of_the_window_is_remembered(app, screen):
    window = app.start()
    window.resize(1010, 705)
    app.until(lambda: tuple(window.get_size()) == (1010, 705))
    window.close()
    app.until(lambda: not app.app.get_windows())
    assert tuple(app.start().get_default_size()) == (1010, 705)


@pytest.mark.parametrize('text', ['', '[]', '{"recent": 3, "size": ["a", null]}', '{"recent": [1, "/x"], "size": [-5, 99999999]}',
                                  '{"target": 3}', '{"target": {"on": true, "folder": 7}}', '{"target": {"on": true}}'])
def test_a_broken_state_file_does_no_harm(app, screen, text):
    screen.state_file().parent.mkdir(parents=True, exist_ok=True)
    screen.state_file().write_text(text)
    app.start()
    assert app.see("document.querySelector('.start h1')?.textContent")


def test_the_page_follows_the_theme_of_the_desktop(app, screen):
    settings = screen.desktop_settings()
    if not settings:
        pytest.skip('no GNOME settings here')
    app.start()
    for value, theme in (('prefer-dark', 'dark'), ('default', 'light')):
        settings.set_string('color-scheme', value)
        app.see("document.documentElement.dataset.theme === '%s'" % theme)


# The app menu, and starting

def test_the_app_menu_entry(screen, tmp_path):
    from gi.repository import Gio, GLib
    written = screen.install(tmp_path)
    entry = next(p for p in written if p.suffix == '.desktop')
    if shutil.which('desktop-file-validate'):
        assert subprocess.run(['desktop-file-validate', str(entry)], stdout=subprocess.PIPE).stdout == b''
    info = Gio.DesktopAppInfo.new_from_filename(str(entry))
    words = GLib.shell_parse_argv(info.get_commandline())[1]
    assert words == [sys.executable, str(SCRIPT), '%F'] and info.get_name() == 'ros2bag2csv'
    assert 'inode/directory' not in info.get_supported_types()  # it must never become the app that opens folders
    kinds = next(p for p in written if p.suffix == '.xml').read_text()
    assert all(kind in kinds for kind in info.get_supported_types()) and '*.db3' in kinds and '*.mcap' in kinds
    assert info.get_icon().to_string() + '.svg' in [p.name for p in written]
    screen.install(tmp_path)  # again does no harm
    assert sorted(screen.uninstall(tmp_path)) == sorted(written)
    assert not [p for p in written if p.exists()] and screen.uninstall(tmp_path) == []


def test_missing_packages_are_named():
    code = "import sys, runpy; sys.modules['gi'] = None; sys.argv = [%r]; runpy.run_path(%r, run_name='__main__')" % (str(SCRIPT), str(SCRIPT))
    p = subprocess.run([sys.executable, '-c', code], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, universal_newlines=True, timeout=10)
    assert p.returncode == 1 and 'gir1.2-webkit2-4.1' in p.stdout and 'ros2bag2csv_ui.py' in p.stdout and 'Traceback' not in p.stdout


def test_the_app_loads_without_warnings():
    p = subprocess.run([sys.executable, str(SCRIPT), '--help'], stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True, timeout=10)
    assert p.returncode == 0 and p.stderr == ''


@pytest.mark.skipif(not shutil.which('dbus-run-session'), reason='needs dbus-run-session')
def test_a_second_start_uses_the_running_app(screen, tmp_path):
    first, second = bag(tmp_path, 'first'), bag(tmp_path, 'second')
    env = dict(os.environ, XDG_DATA_HOME=str(tmp_path / 'data'))
    env.pop('DBUS_SESSION_BUS_ADDRESS')
    state = tmp_path / 'data' / 'ros2bag2csv' / 'app.json'
    steps = '''
        saved() { for i in $(seq 200); do grep -q "/$1\\"" "$state" 2>/dev/null && return; sleep .05; done; }
        "$python" "$app" first & saved first
        "$python" "$app" second; echo "second start ended: $?"; saved second
        kill $!; wait $!; echo "ended: $?"'''
    p = subprocess.Popen(['dbus-run-session', '--', 'sh', '-c', steps], cwd=str(tmp_path), env=dict(env, python=sys.executable, app=str(SCRIPT), state=str(state)),
                         stdout=subprocess.PIPE, stderr=subprocess.STDOUT, universal_newlines=True, preexec_fn=os.setsid)
    try:
        said = p.communicate(timeout=30)[0]
    finally:
        try:
            os.killpg(p.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    assert 'second start ended: 0' in said and 'ended: 0' in said.split('second start')[1], said
    assert json.loads(state.read_text())['recent'] == [str(second), str(first)]


def test_long_folder_names_do_not_push_the_export_panel_out_of_the_window(app, tmp_path):
    root = tmp_path / 'Compressed'
    bag(root / '2026-12-23 - Field' / '1' / '2026_12_23_13_05_34_mission_0', 'a_recording_with_a_long_name_mission0')
    bag(root / '2026-12-23 - Field' / '2' / '2026_12_23_16_03_13_mission_0', 'a_recording_with_a_long_name_mission0')
    window = app.start(root)
    app.see("document.querySelectorAll('#bags .bagrow').length === 2 && document.querySelector('.form').innerText.includes('For example')")
    for width in (1200, 1000, 600):
        window.resize(width, 800)
        app.see('Math.abs(innerWidth - %d) < 80' % width)
        wide = app.js("[...document.querySelectorAll('.form, .form *')].filter(e => e.getBoundingClientRect().right > document.documentElement.clientWidth)"
                      ".map(e => e.tagName + ' ' + e.className + ' ' + e.textContent.slice(0, 60))")
        assert not wide and app.js('document.documentElement.scrollWidth <= document.documentElement.clientWidth'), width
