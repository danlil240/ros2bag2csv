"""Installs ros2bag2csv for this user on Windows. Run install.ps1, which finds a Python for it.

Everything goes to %LOCALAPPDATA%\\ros2bag2csv: a Python environment with the program and the package that makes its window (venv), and the
command (bin). Outside of it there are an entry in the PATH of the user, one in the Start menu, one under "Open with", and the skill for AI agents.
"""
import argparse
import base64
import contextlib
import ctypes
import hashlib
import os
import re
import shutil
import subprocess
import sys
import tempfile
import uuid
import zipfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
FILES = ['ros2bag2csv.py', 'ros2bag2csv_ui.py', 'ros2bag2csv_ui.html', 'ros2bag2csv_windows.py', 'ros2bag2csv.ico']
SKILL = Path('skills', 'ros2bag2csv', 'SKILL.md')
WINDOW = 'pywebview==6.2.1'  # its version is fixed because the app also uses parts of it that may change
NAME, APP, KIND = 'ros2bag2csv', 'ros2bag2csv-app', 'ros2bag2csv.bag'
ENDINGS = ('.db3', '.mcap')
APP_ID = 'org.ros2bag2csv.App'  # as in ros2bag2csv_windows.py, so that the task bar knows that the window belongs to the entry
START = {'console_scripts': (NAME, 'command'), 'gui_scripts': (APP, 'main')}  # pip makes an .exe of each


class Problem(Exception):
    """Something the user can act on."""


def quiet(*words, **more):
    """Runs a program without a window. Returns (exit code, what it said)."""
    p = subprocess.run([str(w) for w in words], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, creationflags=0x08000000, **more)
    return p.returncode, p.stdout.decode('utf-8', 'replace').strip()


def package(folder):
    """Builds the package that pip installs. Returns its path."""
    version = re.search(r"^__version__ = '(.+)'", (HERE / FILES[0]).read_text('utf-8'), re.M).group(1)
    info = '%s-%s.dist-info/' % (NAME, version)
    parts = {name: (HERE / name).read_bytes() for name in FILES}
    parts[info + 'METADATA'] = ('Metadata-Version: 2.1\nName: %s\nVersion: %s\n' % (NAME, version)).encode()
    parts[info + 'WHEEL'] = b'Wheel-Version: 1.0\nGenerator: install_windows\nRoot-Is-Purelib: true\nTag: py3-none-any\n'
    parts[info + 'entry_points.txt'] = ''.join('[%s]\n%s = ros2bag2csv_windows:%s\n' % (kind, name, function) for kind, (name, function) in START.items()).encode()
    record = ['%s,sha256=%s,%d' % (name, base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b'=').decode(), len(data)) for name, data in parts.items()]
    parts[info + 'RECORD'] = '\n'.join(record + [info + 'RECORD,,', '']).encode()
    path = Path(folder, '%s-%s-py3-none-any.whl' % (NAME, version))
    with zipfile.ZipFile(str(path), 'w', zipfile.ZIP_DEFLATED) as z:
        for name, data in parts.items():
            z.writestr(name, data)
    return path


def shortcut(path, target, icon, folder, about):
    """Writes a .lnk file. This way it also works with names in other alphabets, which the scripting object of Windows cannot do."""
    ole = ctypes.OleDLL('ole32')

    def guid(text):
        return ctypes.create_string_buffer(uuid.UUID(text).bytes_le, 16)

    def call(thing, number, *args):
        table = ctypes.cast(thing, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
        kinds = [ctypes.c_wchar_p if isinstance(a, str) else ctypes.c_int if isinstance(a, int) else ctypes.c_void_p for a in args]
        result = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, *kinds)(table[number])(thing, *args)
        if number != 2 and result < 0:
            raise OSError('The entry %s could not be written (0x%08x).' % (path, result & 0xffffffff))
    with contextlib.suppress(OSError):  # it was done before, in another way
        ole.CoInitialize(None)
    link, file, store = ctypes.c_void_p(), ctypes.c_void_p(), ctypes.c_void_p()

    class Text(ctypes.Structure):  # a PROPVARIANT with a text in it
        _fields_ = [('kind', ctypes.c_ushort), ('unused', ctypes.c_ushort * 3), ('text', ctypes.c_wchar_p), ('more', ctypes.c_void_p)]
    ole.CoCreateInstance(guid('00021401-0000-0000-c000-000000000046'), None, 1, guid('000214f9-0000-0000-c000-000000000046'), ctypes.byref(link))  # IShellLinkW
    try:
        call(link, 7, about)
        call(link, 9, str(folder))
        call(link, 17, str(icon), 0)
        call(link, 20, str(target))
        call(link, 0, guid('886d8eeb-8cf2-4446-8d02-cdba1dbdcf99'), ctypes.byref(store))  # IPropertyStore
        try:
            app_id = ctypes.create_string_buffer(uuid.UUID('9f4c2855-9f79-4b39-a8d0-e1d42de1d5f3').bytes_le + b'\5\0\0\0', 20)
            call(store, 6, app_id, ctypes.byref(Text(31, (0, 0, 0), APP_ID, None)))
            call(store, 7)
        finally:
            call(store, 2)
        call(link, 0, guid('0000010b-0000-0000-c000-000000000046'), ctypes.byref(file))  # IPersistFile
        try:
            call(file, 6, str(path), 1)
        finally:
            call(file, 2)
    finally:
        call(link, 2)


class Installer:
    """The places can be changed, so that the tests do not touch those of the user."""

    def __init__(self, home=None, programs=None, profile=None, classes=r'Software\Classes', environment='Environment', say=print):
        self.profile = Path(profile or Path.home())
        self.home = Path(home or Path(os.environ.get('LOCALAPPDATA') or self.profile / 'AppData' / 'Local') / NAME)
        self.programs = Path(programs or Path(os.environ.get('APPDATA') or self.profile / 'AppData' / 'Roaming') / 'Microsoft' / 'Windows' / 'Start Menu' / 'Programs')
        self.classes, self.environment, self.say = classes, environment, say
        self.venv, self.bin = self.home / 'venv', self.home / 'bin'
        self.scripts = self.venv / 'Scripts'
        self.python, self.app, self.command = self.scripts / 'python.exe', self.scripts / (APP + '.exe'), self.bin / (NAME + '.exe')
        self.entry = self.programs / (NAME + '.lnk')
        claude = os.environ.get('CLAUDE_CONFIG_DIR') if profile is None else None
        self.skills = [self.profile / '.agents' / 'skills' / NAME, Path(claude or self.profile / '.claude') / 'skills' / NAME]

    # Steps

    def check_not_running(self):
        """Windows does not let go of the files of a running program, so nothing is started that could only be done by half."""
        for path in [self.command, self.app, self.scripts / (NAME + '.exe'), self.python, self.scripts / 'pythonw.exe']:
            try:
                with contextlib.suppress(FileNotFoundError):
                    open(str(path), 'r+b').close()
            except PermissionError:
                raise Problem('ros2bag2csv is still running. Close its windows and terminals, and run this again. Nothing was changed.') from None

    def make_environment(self):
        """An environment that works and has the same Python stays, so that an update needs no internet connection."""
        if self.python.is_file():
            with contextlib.suppress(OSError):
                if quiet(self.python, '-I', '-c', 'import sys, pip; print(*sys.version_info[:2])') == (0, '%d %d' % sys.version_info[:2]):
                    return
        if self.venv.exists():
            shutil.rmtree(str(self.venv))
        code, said = quiet(sys.executable, '-I', '-m', 'venv', self.venv)
        if code:
            raise Problem('The Python environment could not be made in %s:\n%s' % (self.venv, said))

    def pip(self, *words):
        env = {k: v for k, v in os.environ.items() if k not in ('PYTHONHOME', 'PYTHONPATH', 'PIP_TARGET', 'PIP_PREFIX', 'PIP_REQUIRE_VIRTUALENV')}
        return quiet(self.python, '-m', 'pip', '--disable-pip-version-check', '--no-input', 'install', *words, env=dict(env, PYTHONUTF8='1', PIP_USER='0'), cwd=str(self.home))

    def add_program(self):
        with tempfile.TemporaryDirectory() as folder:
            code, said = self.pip('--no-index', '--no-deps', '--force-reinstall', package(folder))
        if code:
            raise Problem('The program could not be installed:\n' + said)
        self.bin.mkdir(exist_ok=True)
        shutil.copyfile(str(self.scripts / (NAME + '.exe')), str(self.command))  # alone in its folder, so that the PATH does not get this Python too

    def add_window(self):
        """Returns why the app has no window, or None."""
        code, said = self.pip(WINDOW)
        if code:
            errors = [line for line in said.splitlines() if line.startswith('ERROR')]
            return (errors or said.splitlines() or ['pip failed'])[-1]
        return None

    # The registry

    def path_entries(self):
        """(the PATH of the user as it is written, its type)"""
        import winreg
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, self.environment) as key:
                return winreg.QueryValueEx(key, 'Path')
        except FileNotFoundError:
            return '', winreg.REG_EXPAND_SZ

    def set_path(self, add):
        """Adds the folder of the command to the PATH of the user, or takes it out. Nothing else in it changes."""
        import winreg

        def ours(entry):
            return os.path.normcase(os.path.expandvars(entry.strip().strip('"')).rstrip('\\/')) == os.path.normcase(str(self.bin))
        text, kind = self.path_entries()
        entries = text.split(';')
        if any(map(ours, entries)) == add:
            return
        new = text + (';' if text and not text.endswith(';') else '') + str(self.bin) if add else ';'.join(e for e in entries if not ours(e))
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, self.environment) as key:
            winreg.SetValueEx(key, 'Path', 0, kind, new)
        ctypes.windll.user32.SendMessageTimeoutW(ctypes.c_void_p(0xffff), 0x1a, None, ctypes.c_wchar_p('Environment'), 2, 2000, None)  # new terminals see it

    def set_open_with(self, add):
        """Offers the app under "Open with". Which program a double-click starts is left to the user."""
        import winreg
        kind = self.classes + '\\' + KIND
        icon = str(self.venv / 'Lib' / 'site-packages' / 'ros2bag2csv.ico')
        for ending in ENDINGS:
            key = '%s\\%s\\OpenWithProgids' % (self.classes, ending)
            if add:
                with winreg.CreateKey(winreg.HKEY_CURRENT_USER, key) as k:
                    winreg.SetValueEx(k, KIND, 0, winreg.REG_SZ, '')
            else:
                with contextlib.suppress(FileNotFoundError), winreg.OpenKey(winreg.HKEY_CURRENT_USER, key, 0, winreg.KEY_SET_VALUE) as k:
                    winreg.DeleteValue(k, KIND)
        keys = {'': {'': 'ROS 2 bag'}, r'\Application': {'ApplicationName': NAME, 'ApplicationIcon': icon}, r'\DefaultIcon': {'': icon}, r'\shell': {},
                r'\shell\open': {'FriendlyAppName': NAME}, r'\shell\open\command': {'': '"%s" "%%1"' % self.app}}
        for name, values in keys.items() if add else ():
            with winreg.CreateKey(winreg.HKEY_CURRENT_USER, kind + name) as k:
                for value, text in values.items():
                    winreg.SetValueEx(k, value, 0, winreg.REG_SZ, text)
        for name in () if add else reversed(list(keys)):
            with contextlib.suppress(FileNotFoundError):
                winreg.DeleteKey(winreg.HKEY_CURRENT_USER, kind + name)
        ctypes.windll.shell32.SHChangeNotify(0x08000000, 0, None, None)  # the Explorer reads it again

    # All of it

    def install(self):
        for name in FILES + [str(SKILL)]:
            if not (HERE / name).is_file():
                raise Problem('%s is missing. Run install.ps1 from a complete copy of the project.' % (HERE / name))
        if 'windowsapps' in sys.base_prefix.lower():
            raise Problem('The Python from the Microsoft Store cannot be used for this. Get it from https://www.python.org/downloads/')
        self.check_not_running()
        self.home.mkdir(parents=True, exist_ok=True)
        self.say('Installing with Python %d.%d. The first time this takes about a minute.' % sys.version_info[:2])
        self.make_environment()
        self.add_program()
        missing = self.add_window()
        self.set_path(True)
        self.programs.mkdir(parents=True, exist_ok=True)
        shortcut(self.entry, self.app, self.venv / 'Lib' / 'site-packages' / 'ros2bag2csv.ico', self.profile, 'Look into ROS 2 bags, repair them and export them to CSV')
        self.set_open_with(True)
        self.say('Installed:\n  Command      %s\n  Start menu   %s\n  Open with    %s files' % (self.command, NAME, ' and '.join(ENDINGS)))
        for folder in self.skills:
            folder.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(str(HERE / SKILL), str(folder / 'SKILL.md'))
            self.say('  Agent skill  %s' % (folder / 'SKILL.md'))
        if missing:
            self.say('\nThe window of the app could not be installed, so the app opens in the browser for now:\n  %s\nRun install.ps1 again to try once more.' % missing)
        other = shutil.which(NAME)
        if other and os.path.normcase(other) != os.path.normcase(str(self.command)):
            self.say('\nAnother command with this name may come first: %s' % other)
        self.say('\nOpen a new terminal and type:  ros2bag2csv --help')

    def uninstall(self):
        self.check_not_running()
        there = [p for p in (self.command, self.entry) if p.exists()]
        self.set_path(False)
        self.set_open_with(False)
        with contextlib.suppress(FileNotFoundError):
            self.entry.unlink()
        for folder in (self.venv, self.bin):
            if folder.exists():
                shutil.rmtree(str(folder))
        for folder in self.skills:
            if (folder / 'SKILL.md').is_file():
                (folder / 'SKILL.md').unlink()
                there.append(folder)
                with contextlib.suppress(OSError):  # stays if the user keeps other files there
                    folder.rmdir()
        with contextlib.suppress(OSError):  # stays because of the settings
            self.home.rmdir()
        self.say('\n  '.join(['Removed:'] + [str(p) for p in there]) if there else 'It is not installed.')
        if (self.home / 'app.json').is_file():
            self.say('What the app remembers is still there: %s' % (self.home / 'app.json'))


def main(argv=None):
    parser = argparse.ArgumentParser(prog='install.ps1', description='Installs ros2bag2csv for this user.')
    parser.add_argument('--uninstall', action='store_true', help='remove it')
    args = parser.parse_args(argv)
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, 'reconfigure'):
            stream.reconfigure(errors='replace')  # a name in another alphabet must not stop the installation
    if os.name != 'nt':
        print('This is for Windows. On Linux, run install.sh.')
        return 1
    try:
        Installer().uninstall() if args.uninstall else Installer().install()
    except (Problem, OSError) as e:
        print('install.ps1: %s' % e, file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
