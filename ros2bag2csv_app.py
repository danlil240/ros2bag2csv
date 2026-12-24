#!/usr/bin/env python3
"""ros2bag2csv as a desktop app: open a bag, look at it, repair it and export it.

  python3 ros2bag2csv_app.py               opens the app
  python3 ros2bag2csv_app.py my_bag        opens it with this bag
  python3 ros2bag2csv_app.py --install     adds it to the app menu, and to "Open with" for .db3 and .mcap files
"""
# The window shows the page of ros2bag2csv_ui.py, served inside this process. What belongs to the desktop is done here:
# title bar, file dialogs, dropped files, windows, and what was opened before.
import argparse
import contextlib
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
from pathlib import Path

HERE = Path(__file__).resolve().parent
try:
    import gi
    for name, version in {'Gtk': '3.0', 'Gdk': '3.0', 'WebKit2': '4.1', 'JavaScriptCore': '4.1'}.items():
        gi.require_version(name, version)
    from gi.repository import Gdk, Gio, GLib, Gtk, JavaScriptCore, WebKit2
    if not hasattr(WebKit2.UserContentManager, 'register_script_message_handler_with_reply'):
        raise ImportError('WebKitGTK 2.40 or newer is needed')
    try:
        from gi.repository import GLibUnix
        on_signal = GLibUnix.signal_add
    except ImportError:  # before GLib 2.80
        on_signal = GLib.unix_signal_add
except (ImportError, ValueError) as e:
    sys.exit('The app needs GTK and WebKit for this Python (%s).\n  On Ubuntu or Debian:  sudo apt install python3-gi gir1.2-gtk-3.0 gir1.2-webkit2-4.1\n'
             '  Without them, the same page opens in the browser:  python3 "%s"' % (e, HERE / 'ros2bag2csv_ui.py'))

import ros2bag2csv_ui as ui  # noqa: E402
from ros2bag2csv_ui import core  # noqa: E402

NAME = 'ros2bag2csv'
APP_ID = 'org.ros2bag2csv.App'
KINDS = {'application/x-ros2-bag': '*.db3', 'application/x-mcap': '*.mcap'}
ICON = HERE / 'ros2bag2csv.svg'
URI_LIST = 'text/uri-list'


# ---------------------------------------------------------------------------------------------
# What is remembered between starts
# ---------------------------------------------------------------------------------------------

def data_home():
    return Path(os.environ.get('XDG_DATA_HOME') or Path.home() / '.local' / 'share')


def state_file():
    return data_home() / NAME / 'app.json'


def load_state():
    """{recent: paths, size: [width, height], maximized, target: {on, folder}}. Anything strange in the file is ignored."""
    try:
        got = json.loads(state_file().read_text('utf-8'))
    except (OSError, ValueError):
        got = {}
    got = got if isinstance(got, dict) else {}
    recent, size, target = got.get('recent'), got.get('size'), got.get('target')
    target = target if isinstance(target, dict) else {}
    folder = target.get('folder') if isinstance(target.get('folder'), str) else ''
    good_size = isinstance(size, list) and len(size) == 2 and all(type(n) is int and 300 <= n <= 10000 for n in size)
    return {'recent': [p for p in recent if isinstance(p, str)][:8] if isinstance(recent, list) else [],
            'size': size if good_size else [1240, 820], 'maximized': got.get('maximized') is True,
            'target': {'on': target.get('on') is True and bool(folder), 'folder': folder}}  # where exports go; off: next to the bag


def save_state(**changes):
    path = state_file()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        part = path.with_name(path.name + '.part')
        part.write_text(json.dumps(dict(load_state(), **changes), indent=2, ensure_ascii=False) + '\n', 'utf-8')
        os.replace(str(part), str(path))
    except OSError as e:
        core.warn('The settings of the app could not be saved: %s' % e)


def whole_bag(path):
    """The folder of the bag if this is one of its files, else the path itself."""
    path = Path(os.path.abspath(path))
    if core.BAG_FILE.search(path.name) and path.is_file():
        with contextlib.suppress(core.BagError, OSError):
            parts = [p.name for p in core.bag_files(path.parent)[1]]  # a converted copy in the same folder is not part of the bag
            if ui.list_folder(str(path.parent))['is_bag'] and (path.name in parts or path.name.rsplit('.', 1)[0] in parts):
                return str(path.parent)
    return str(path)


def desktop_settings():
    """The settings of the desktop with light or dark, if it has them."""
    schemas = Gio.SettingsSchemaSource.get_default()
    schema = schemas and schemas.lookup('org.gnome.desktop.interface', True)
    return Gio.Settings.new_full(schema, None, None) if schema and schema.has_key('color-scheme') else None


# ---------------------------------------------------------------------------------------------
# Windows
# ---------------------------------------------------------------------------------------------

class Window(Gtk.ApplicationWindow):
    """One bag, a list of bags to export, or the start page. Every window has its own server, on a port that only this computer can reach."""

    def __init__(self, app, path=None):
        super().__init__(application=app, title=NAME, icon_name=APP_ID)
        self.path, self.ready, self.closing, self.dialog = path, False, False, None
        self.server = ui.make_server(0)
        if path:
            self.server.session.start('open', self.server.session.open, path)
        self.origin = 'http://127.0.0.1:%d/' % self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, args=(0.1,), daemon=True).start()

        self.header = Gtk.HeaderBar(show_close_button=True, title=NAME)
        self.home = Gtk.Button.new_from_icon_name('go-previous-symbolic', Gtk.IconSize.BUTTON)
        self.home.set_tooltip_text('Back to the list of bags')
        self.home.connect('clicked', lambda _: self.run("document.getElementById('other').click()"))
        self.open_button = Gtk.Button(label='Open', tooltip_text='Open a .db3 or .mcap file (Ctrl+O)', action_name='win.open')
        menu = Gio.Menu()
        menu.append('New window', 'app.new')
        menu.append('About ' + NAME, 'app.about')
        menu_button = Gtk.MenuButton(menu_model=menu, use_popover=True, tooltip_text='Menu',
                                     image=Gtk.Image.new_from_icon_name('open-menu-symbolic', Gtk.IconSize.BUTTON))
        self.header.pack_start(self.home)
        self.header.pack_start(self.open_button)
        self.header.pack_end(menu_button)
        self.set_titlebar(self.header)

        for name, work in {'open': lambda: self.choose('file', 'Open a bag', self.start_folder(), lambda path: path and self.open(whole_bag(path))),
                           'close': self.close, 'zoom-in': lambda: self.zoom(1.1), 'zoom-out': lambda: self.zoom(1 / 1.1), 'zoom-reset': lambda: self.zoom(0)}.items():
            action = Gio.SimpleAction.new(name, None)
            action.connect('activate', lambda *_, work=work: work())
            self.add_action(action)

        self.view = self.make_view(app)
        self.add(self.view)
        self.connect('delete-event', self.on_close)
        state = load_state()
        self.set_default_size(*state['size'])
        if state['maximized']:
            self.maximize()
        self.show_all()
        self.home.hide()
        self.view.grab_focus()
        self.view.load_uri(self.origin + '#' + self.server.key)

    def make_view(self, app):
        page = WebKit2.UserContentManager()
        page.connect('script-message-with-reply-received::app', self.on_message)
        page.register_script_message_handler_with_reply('app', None)
        state = {'recent': load_state()['recent'], 'folder': self.start_folder()}
        page.add_script(WebKit2.UserScript.new('window.ros2bag2csv = %s;' % json.dumps(state), WebKit2.UserContentInjectedFrames.TOP_FRAME,
                                               WebKit2.UserScriptInjectionTime.START, None, None))
        view = WebKit2.WebView(web_context=app.web, user_content_manager=page)
        settings = view.get_settings()
        settings.set_hardware_acceleration_policy(WebKit2.HardwareAccelerationPolicy.NEVER)  # not needed here, and it fails with some NVIDIA drivers
        settings.set_javascript_can_access_clipboard(True)
        settings.set_enable_developer_extras(bool(os.environ.get('ROS2BAG2CSV_DEBUG')))
        background = Gdk.RGBA()
        background.parse('#12151a' if Gtk.Settings.get_default().get_property('gtk-application-prefer-dark-theme') else '#f3f5f7')
        view.set_background_color(background)
        view.connect('decide-policy', self.on_navigation)
        view.connect('load-changed', lambda _, event: event == WebKit2.LoadEvent.FINISHED and setattr(self, 'ready', True))
        view.connect('context-menu', lambda _, menu, event, hit: not (hit.context_is_editable() or hit.context_is_selection()))
        view.connect('web-process-terminated', lambda *_: view.reload())
        view.connect('drag-motion', self.on_drag)
        view.connect('drag-leave', lambda *_: self.run("document.body.classList.remove('drop')"))
        view.connect('drag-drop', self.on_drop)
        view.connect('drag-data-received', self.on_drop_data)
        return view

    # The page

    def run(self, script):
        self.view.evaluate_javascript(script, -1, None, None, None, None)

    def on_message(self, _, value, reply):
        """The page asks for a folder, or says which bag it shows."""
        message, answer = json.loads(value.to_json(0)), None

        def send(answer):
            reply.return_value(JavaScriptCore.Value.new_from_json(value.get_context(), json.dumps(answer)))
        if message['what'] == 'folder':
            self.choose('folder', message['title'], os.path.abspath(message['start']), send)
            return True
        if message['what'] == 'bag':
            self.path = message.get('path')
            name = message.get('name') or NAME
            self.set_title(name)
            self.header.set_title(name)
            self.header.set_subtitle(self.path)
            self.home.set_visible(bool(self.path))
        elif message['what'] == 'recent':
            save_state(recent=[message['path']] + [p for p in load_state()['recent'] if p != message['path']][:7])
        elif message['what'] == 'target':
            if 'target' in message:
                save_state(target=message['target'])
            answer = load_state()['target']
        elif message['what'] == 'open':  # a bag of the list, in a window of its own
            self.get_application().open_paths([message['path']])
        send(answer)
        return True

    def on_navigation(self, _, decision, kind):
        """The window shows this one page and nothing else."""
        if kind == WebKit2.PolicyDecisionType.RESPONSE:
            return False
        if kind == WebKit2.PolicyDecisionType.NAVIGATION_ACTION and decision.get_navigation_action().get_request().get_uri().startswith(self.origin):
            return False
        decision.ignore()
        return True

    def zoom(self, factor):
        self.view.set_zoom_level(min(3, max(.5, self.view.get_zoom_level() * factor)) if factor else 1)

    # Opening

    def busy(self):
        job = self.server.session.job
        return bool(job and job.state == 'running')

    def lists(self, path):
        """Does this window show a list with this bag in it? Then the bag itself is not open yet."""
        found = self.server.session.found
        return bool(found) and any(str(b.path) == str(path) for b in found.bags)

    def empty(self):
        return not self.server.session.bag and not self.server.session.found and not self.busy()

    def start_folder(self):
        """Where dialogs and the list of bags begin: beside the last bag, unless the app was started in some folder."""
        if self.path:
            return os.path.dirname(self.path)
        recent = [os.path.dirname(p) for p in load_state()['recent']]
        return recent[0] if recent and os.path.isdir(recent[0]) and Path.cwd() in (Path.home(), Path('/')) else str(Path.cwd())

    def open(self, path):
        if self.busy():
            self.get_application().open_paths([path])
            return
        self.path = path
        self.server.session.start('open', self.server.session.open, path)
        self.view.reload()  # the page finds the running work and shows it

    def choose(self, action, title, folder, done):
        """Asks with the file dialog of the desktop. Calls done(path), or done(None)."""
        file = action == 'file'
        dialog = Gtk.FileChooserNative.new(title, self, Gtk.FileChooserAction.OPEN if file else Gtk.FileChooserAction.SELECT_FOLDER, 'Open' if file else 'Choose', None)
        dialog.set_modal(True)
        dialog.set_current_folder(folder if os.path.isdir(folder) else str(Path.home()))
        if file:
            for name, patterns in (('ROS 2 bags (.db3, .mcap)', [k + z for k in KINDS.values() for z in ('', '.zst', '.zstd')]), ('All files', ('*',))):
                choice = Gtk.FileFilter()
                choice.set_name(name)
                for pattern in patterns:
                    choice.add_pattern(pattern)
                dialog.add_filter(choice)

        def answered(_, response):
            path = dialog.get_filename() if response == Gtk.ResponseType.ACCEPT else None
            self.dialog = None
            done(path)
        dialog.connect('response', answered)
        self.dialog = dialog  # it would vanish without a reference
        dialog.show()

    # Files dropped on the window. Text that is dragged inside the page is left to the page.

    def on_drag(self, view, context, x, y, time):
        if URI_LIST not in [t.name() for t in context.list_targets()]:
            return False
        Gdk.drag_status(context, Gdk.DragAction.COPY, time)
        self.run("document.body.classList.add('drop')")
        return True

    def on_drop(self, view, context, x, y, time):
        if URI_LIST not in [t.name() for t in context.list_targets()]:
            return False
        view.drag_get_data(context, Gdk.Atom.intern(URI_LIST, False), time)
        return True

    def on_drop_data(self, view, context, x, y, data, info, time):
        if data.get_target().name() != URI_LIST:
            return
        view.stop_emission_by_name('drag-data-received')
        Gtk.drag_finish(context, True, False, time)
        self.run("document.body.classList.remove('drop')")
        self.dropped(data.get_uris())

    def dropped(self, uris):
        paths = [path for path in (Gio.File.new_for_uri(uri).get_path() for uri in uris) if path]
        if paths:
            self.open(whole_bag(paths[0]))
            self.get_application().open_paths(paths[1:])

    # Closing

    def confirm(self):
        dialog = Gtk.MessageDialog(transient_for=self, modal=True, message_type=Gtk.MessageType.QUESTION, text='Stop and close?',
                                   secondary_text='The app is still working on %s. Files that are not complete end in .part.' % os.path.basename(self.path or NAME))
        dialog.add_button('Keep running', Gtk.ResponseType.CANCEL)
        dialog.add_button('Stop and close', Gtk.ResponseType.ACCEPT).get_style_context().add_class('destructive-action')
        dialog.set_default_response(Gtk.ResponseType.CANCEL)
        answer = dialog.run()
        dialog.destroy()
        return answer == Gtk.ResponseType.ACCEPT

    def on_close(self, *_):
        if not self.closing and self.busy() and not self.confirm():
            return True
        save_state(maximized=self.is_maximized(), **({} if self.is_maximized() else {'size': list(self.get_size())}))
        app = self.get_application()
        app.hold()  # until the temporary files are gone

        def clean():
            self.server.shutdown()
            self.server.server_close()
            self.server.session.close()
            GLib.idle_add(app.release)
        threading.Thread(target=clean).start()
        return False


class App(Gtk.Application):
    def __init__(self):
        super().__init__(application_id=APP_ID, flags=Gio.ApplicationFlags.HANDLES_OPEN)
        self.web = self.settings = None

    def do_startup(self):
        Gtk.Application.do_startup(self)
        self.web = WebKit2.WebContext.new_ephemeral()
        self.settings = desktop_settings()
        if self.settings:
            def follow(*_):
                Gtk.Settings.get_default().set_property('gtk-application-prefer-dark-theme', self.settings.get_string('color-scheme') == 'prefer-dark')
            self.settings.connect('changed::color-scheme', follow)
            follow()
        for name, work in {'new': lambda: Window(self), 'about': self.about, 'quit': self.close_all}.items():
            action = Gio.SimpleAction.new(name, None)
            action.connect('activate', lambda *_, work=work: work())
            self.add_action(action)
        for name, keys in {'win.open': ['<Primary>o'], 'win.close': ['<Primary>w'], 'app.new': ['<Primary>n'], 'app.quit': ['<Primary>q'],
                           'win.zoom-in': ['<Primary>plus', '<Primary>equal', '<Primary>KP_Add'], 'win.zoom-out': ['<Primary>minus', '<Primary>KP_Subtract'],
                           'win.zoom-reset': ['<Primary>0', '<Primary>KP_0']}.items():
            self.set_accels_for_action(name, keys)

    def do_activate(self):
        if self.get_windows():
            self.get_windows()[0].present()
        else:
            Window(self)

    def do_open(self, files, *_):
        self.open_paths([f.get_path() for f in files if f.get_path()] or None)

    def open_paths(self, paths):
        """Shows each bag in a window of its own. An empty window is used first."""
        if not paths and paths is not None and self.get_windows():
            return
        for path in [whole_bag(p) for p in paths or []]:
            there = next((w for w in self.get_windows() if w.path == path and not w.empty() and not w.lists(path)), None)
            empty = next((w for w in self.get_windows() if w.empty()), None)
            if there:
                there.present()
            elif empty:
                empty.open(path)
                empty.present()
            else:
                Window(self, path)
        if not self.get_windows():
            Window(self)

    def close_all(self, ask=True):
        for window in self.get_windows():
            window.closing = not ask
            window.close()

    def about(self):
        dialog = Gtk.AboutDialog(transient_for=self.get_active_window(), modal=True, program_name=NAME, logo_icon_name=APP_ID, version=core.__version__,
                                 comments='Looks into ROS 2 bags, repairs them and exports them to CSV or JSON Lines.')
        dialog.run()
        dialog.destroy()


# ---------------------------------------------------------------------------------------------
# The app menu
# ---------------------------------------------------------------------------------------------

ENTRY = '''[Desktop Entry]
Type=Application
Name=%(name)s
Comment=Look into ROS 2 bags, repair them and export them to CSV
Exec=%(command)s %%F
Icon=%(id)s
Terminal=false
Categories=Development;
Keywords=ros;ros2;rosbag;bag;db3;mcap;csv;export;
MimeType=%(mime)s;
StartupNotify=true
StartupWMClass=%(id)s
'''
KIND = '''<?xml version="1.0" encoding="UTF-8"?>
<mime-info xmlns="http://www.freedesktop.org/standards/shared-mime-info">
  <mime-type type="application/x-ros2-bag">
    <comment>ROS 2 bag</comment>
    <sub-class-of type="application/vnd.sqlite3"/>
    <glob pattern="*.db3"/>
  </mime-type>
  <mime-type type="application/x-mcap">
    <comment>MCAP recording</comment>
    <magic priority="60"><match type="string" offset="0" value="\\x89MCAP0\\r\\n"/></magic>
    <glob pattern="*.mcap"/>
  </mime-type>
</mime-info>
'''


def menu_files(root):
    def quoted(word):  # two layers of escaping: for the command, and for the text in the file
        return '"%s"' % re.sub(r'(["`$\\])', r'\\\1', word).replace('\\', '\\\\').replace('%', '%%')
    command = ' '.join(quoted(w) for w in (sys.executable, str(Path(__file__).resolve())))
    return {root / 'applications' / (APP_ID + '.desktop'): ENTRY % {'name': NAME, 'command': command, 'id': APP_ID, 'mime': ';'.join(KINDS)},
            root / 'icons' / 'hicolor' / 'scalable' / 'apps' / (APP_ID + '.svg'): ICON.read_text('utf-8') if ICON.is_file() else '',
            root / 'mime' / 'packages' / (APP_ID + '.xml'): KIND}


def refresh_menus(root):
    for program, folder in (('update-mime-database', 'mime'), ('update-desktop-database', 'applications')):
        if shutil.which(program) and (root / folder).is_dir():
            subprocess.run([program, str(root / folder)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    icons = root / 'icons' / 'hicolor'
    if (icons / 'icon-theme.cache').exists() and shutil.which('gtk-update-icon-cache'):  # an old cache hides new icons
        subprocess.run(['gtk-update-icon-cache', '-f', '-t', str(icons)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def install(root=None):
    """Adds the app to the app menu of this user. Returns the files it wrote."""
    root = root or data_home()
    files = menu_files(root)
    for path, text in files.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, 'utf-8')
    refresh_menus(root)
    return list(files)


def uninstall(root=None):
    root = root or data_home()
    gone = [p for p in menu_files(root) if p.exists()]
    for path in gone:
        path.unlink()
    refresh_menus(root)
    return gone


def main(argv=None):
    parser = argparse.ArgumentParser(prog='ros2bag2csv_app.py', description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('bags', nargs='*', metavar='BAG', help='bag folder, .db3 file or .mcap file to open')
    parser.add_argument('--install', action='store_true', help='add the app to the app menu of this user')
    parser.add_argument('--uninstall', action='store_true', help='remove it from there')
    args = parser.parse_args(argv)
    if args.install and not ICON.is_file():
        sys.exit('%s is missing. Keep it in the same folder as the app.' % ICON)
    if args.install or args.uninstall:
        files = install() if args.install else uninstall()
        core.say(('%s is in the app menu now. Written:' % NAME if args.install else 'Removed from the app menu:') if files else 'It is not in the app menu.')
        for path in files:
            core.say('  %s' % path)
        return 0
    if not Gdk.Display.get_default():
        sys.exit('There is no screen to open a window on. Over SSH, use the page in the browser:  python3 "%s"' % (HERE / 'ros2bag2csv_ui.py'))
    GLib.set_prgname(APP_ID)  # this is how the desktop finds the icon of the window
    GLib.set_application_name(NAME)
    app = App()
    for number in (signal.SIGINT, signal.SIGTERM):
        on_signal(GLib.PRIORITY_HIGH, number, lambda: app.close_all(ask=False) or True)
    return app.run([NAME] + [os.path.abspath(b) for b in args.bags])


if __name__ == '__main__':
    sys.exit(main())
