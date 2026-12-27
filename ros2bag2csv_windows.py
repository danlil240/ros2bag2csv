"""ros2bag2csv as a desktop app for Windows, and the command that install.ps1 adds there.

  py ros2bag2csv_windows.py               opens the app
  py ros2bag2csv_windows.py my_bag        opens it with this bag

The window needs the package pywebview. Without it, the same page opens in the browser.
"""
# The window shows the page of ros2bag2csv_ui.py, served inside this process. The page asks for what belongs to the desktop
# with POST /api/window: file dialogs, the title, other windows, and what was opened before. Every window is a process of its own.
import argparse
import ctypes
import os
import subprocess
import sys
import threading
import traceback
from pathlib import Path

NO_CONSOLE = Path(sys.executable).stem.lower().startswith('pythonw')  # nobody would see a text
if sys.stdout is None or sys.stderr is None:
    sys.stdout = sys.stderr = open(os.devnull, 'w', encoding='utf-8')  # nothing may fail because there is no place for a text

import ros2bag2csv_ui as ui  # noqa: E402
from ros2bag2csv_ui import NAME, core, load_state, save_state, start_folder, whole_bag  # noqa: E402

APP_ID = 'org.ros2bag2csv.App'
ICON = Path(__file__).resolve().with_name('ros2bag2csv.ico')
BAGS = ('ROS 2 bags (*.db3;*.mcap;*.zst;*.zstd)', 'All files (*.*)')
PATIENCE = 30  # seconds until the page must be there. After that it opens in the browser

USAGE = """\
ros2bag2csv - look into ROS 2 bags, repair them and export them to CSV or JSON Lines

  ros2bag2csv [BAG ...]        opens the desktop app
  ros2bag2csv browser [BAG]    opens the same view in the browser
  ros2bag2csv guided [BAG]     asks what to do, in the terminal

  ros2bag2csv info BAG         what is in the bag, and is it healthy
  ros2bag2csv export BAG       one CSV (or JSONL) file per topic
  ros2bag2csv export --all DIR every bag in a folder and its subfolders
  ros2bag2csv recover BAG      writes a clean copy of a damaged bag
  ros2bag2csv metadata BAG     rebuilds a missing or broken metadata.yaml

BAG is a bag folder, or a .db3, .mcap, .db3.zstd or .mcap.zstd file. The bag itself is never changed.
Options of a command:  ros2bag2csv export --help
"""


def message_box(text, owner=None, question=False):
    """Shows a text. True if it was a question and the answer is yes. No is the default."""
    return ctypes.windll.user32.MessageBoxW(ctypes.c_void_p(owner), text, NAME, 0x124 if question else 0x10) == 6


def library():
    """pywebview, if it can show the page. Without WebView2 it would take the old Internet Explorer, which cannot."""
    import webview
    from webview.platforms import winforms
    if winforms.renderer != 'edgechromium':
        raise ImportError('the WebView2 Runtime of Microsoft Edge is missing')
    return webview


def dark():
    import winreg
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r'Software\Microsoft\Windows\CurrentVersion\Themes\Personalize') as key:
            return not winreg.QueryValueEx(key, 'AppsUseLightTheme')[0]
    except OSError:
        return False


def start_app(*bags):
    """Starts the app again, in a window of its own and without a console."""
    python = Path(sys.executable)
    windowed = python.with_name('pythonw.exe')
    subprocess.Popen([str(windowed if windowed.is_file() else python), str(Path(__file__).resolve())] + [os.path.abspath(b) for b in bags],
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def start_browser(bags, why):
    """Shows the page in the browser. The program gets a console, where it can be stopped."""
    core.warn('The window of the app cannot be shown (%s). The page opens in the browser instead.' % why)
    for bag in bags or [None]:
        subprocess.Popen([core.python_with_console(), str(Path(ui.__file__).resolve())] + ([bag] if bag else []), creationflags=subprocess.CREATE_NEW_CONSOLE)


class Window:
    """One bag, a list of bags to export, or the start page, with a server on a port that only this computer can reach."""

    def __init__(self, webview, path=None):
        self.webview, self.path, self.failed, self.asking = webview, path, False, False
        self.server = ui.make_server(0)
        self.server.window = self
        if path:
            self.server.session.start('open', self.server.session.open, path)
        threading.Thread(target=self.server.serve_forever, args=(0.1,), daemon=True).start()
        state = load_state()
        self.window = webview.create_window(
            NAME, 'http://127.0.0.1:%d/#%s' % (self.server.server_address[1], self.server.key), width=state['size'][0], height=state['size'][1],
            maximized=state['maximized'], min_size=(480, 360), text_select=True, zoomable=True, background_color='#12151a' if dark() else '#f3f5f7')
        self.window.events.before_show += self.on_made
        self.window.events.closing += self.on_close
        threading.Thread(target=self.wait_for_page, daemon=True).start()

    def wait_for_page(self):
        if not self.server.shown.wait(PATIENCE):
            self.failed = True
            self.window.destroy()

    def end(self):
        """Stops the work and removes the temporary files."""
        self.server.shutdown()
        self.server.server_close()
        self.server.session.close()

    def busy(self):
        job = self.server.session.job
        return bool(job and job.state == 'running')

    # What the page asks for. This runs in a thread of the server.

    def given(self):
        return {'recent': load_state()['recent'], 'folder': start_folder(self.path)}

    def message(self, q):
        what = q['what']
        if what == 'folder':
            return self.choose(self.webview.FileDialog.FOLDER, os.path.abspath(q['start']))
        if what == 'choose':
            path = self.choose(self.webview.FileDialog.OPEN, start_folder(self.path), BAGS)
            if path:
                self.open(whole_bag(path))
        elif what == 'bag':
            self.path = q.get('path')
            self.window.set_title('%s - %s' % (q['name'], NAME) if q.get('name') else NAME)
        elif what == 'recent':
            ui.remember_bag(q['path'] + '')
        elif what == 'target':
            if 'target' in q:
                save_state(target=q['target'])
            return load_state()['target']
        elif what == 'open':  # a bag of the list, in a window of its own
            start_app(q['path'])
        elif what == 'new':
            start_app()
        elif what == 'close':
            threading.Thread(target=self.window.destroy, daemon=True).start()  # after the answer to the page
        elif what == 'zoom':
            self.zoom(q['factor'])
        return None

    def on_gui(self, work):
        """Runs the work in the thread of the window, and waits for it."""
        from System import Action
        self.window.native.Invoke(Action(work))

    def choose(self, kind, folder, types=()):
        """Asks with a dialog of Windows. Returns a path or None."""
        got = []
        self.on_gui(lambda: got.append(self.window.create_file_dialog(kind, folder if os.path.isdir(folder) else str(Path.home()), file_types=types)))
        return got[0][0] if got and got[0] else None

    def zoom(self, factor):
        def work():
            view = self.window.native.browser.webview
            view.ZoomFactor = min(3.0, max(.5, view.ZoomFactor * factor)) if factor else 1.0
        self.on_gui(work)

    def open(self, path):
        if self.busy():
            start_app(path)
            return
        self.path = path
        self.server.session.start('open', self.server.session.open, path)
        self.window.run_js('location.reload()')  # the page finds the running work and shows it

    # What the window tells. This runs in the thread of the window, so nothing here may wait for the page.

    def on_made(self):
        self.window.native.browser.webview.WebMessageReceived += self.on_drop

    def on_drop(self, _, args):
        """The page hands over dropped files, because it cannot see their paths itself."""
        if args.WebMessageAsJson == '"FilesDropped"':
            paths = [str(f.Path) for f in args.AdditionalObjects or () if getattr(f, 'Path', None)]
            threading.Thread(target=self.dropped, args=(paths,), daemon=True).start()

    def dropped(self, paths):
        if paths:
            self.open(whole_bag(paths[0]))
        for path in paths[1:]:
            start_app(whole_bag(path))

    def confirm(self):
        return message_box('The app is still working on %s. Files that are not complete end in .part.\n\nStop and close?' % os.path.basename(self.path or NAME),
                           self.window.native.Handle.ToInt64(), question=True)

    def on_close(self):
        """False keeps the window open."""
        if self.asking:
            return False
        if self.busy() and not self.failed:
            self.asking = True
            try:
                if not self.confirm():
                    return False
            finally:
                self.asking = False
        native = self.window.native
        state = str(native.WindowState)
        if state != 'Minimized':
            scale = ctypes.windll.user32.GetDpiForWindow(ctypes.c_void_p(native.Handle.ToInt64())) / 96 or 1
            save_state(maximized=state == 'Maximized', **({'size': [round(native.Width / scale), round(native.Height / scale)]} if state == 'Normal' else {}))
        return True


def run(bags):
    paths = [whole_bag(b) for b in bags]
    try:
        webview = library()
    except Exception as e:  # each part of it has its own error class
        start_browser(paths, e)
        return 0
    for path in paths[1:]:
        start_app(path)
    ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(APP_ID)  # its own group in the task bar, not that of Python
    window = Window(webview, *paths[:1])
    try:
        webview.start(icon=str(ICON))
    finally:
        window.end()
    if window.failed:
        start_browser(paths[:1], 'WebView2 did not start')
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(prog='ros2bag2csv_windows.py', description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('bags', nargs='*', metavar='BAG', help='bag folder, .db3 file or .mcap file to open')
    args = parser.parse_args(argv)
    try:
        return run(args.bags)
    except Exception:
        if not NO_CONSOLE:
            raise
        message_box('The app has stopped because of a problem:\n\n' + traceback.format_exc()[-1500:])
        return 1


def command(argv=None):
    """The command ros2bag2csv: the app, the page in the browser and the terminal."""
    argv = sys.argv[1:] if argv is None else argv
    sys.argv[0] = str(Path(core.__file__).resolve())  # for the commands that are shown
    first = argv[0] if argv else ''
    if first in ('info', 'export', 'recover', 'metadata', '--version'):
        return core.main(argv)
    if first == 'guided':
        return core.main(argv[1:])
    if first == 'browser':
        return ui.main(argv[1:])
    if first in ('-h', '--help', 'help'):
        print(USAGE, end='')
        return 0
    for bag in argv:
        if not os.path.exists(bag):
            print('ros2bag2csv: there is no command and no bag called "%s". See: ros2bag2csv --help' % bag, file=sys.stderr)
            return 1
    start_app(*argv)
    return 0


if __name__ == '__main__':
    sys.exit(main())
