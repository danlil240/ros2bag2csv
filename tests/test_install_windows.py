"""install.ps1 and install_windows.py, in folders and registry keys of their own. The places of the user are not touched."""
import contextlib
import os
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest
from bagkit import pose_bag

import install_windows

ROOT = Path(__file__).resolve().parent.parent
KEY = r'Software\ros2bag2csv-test-%d' % os.getpid()  # tests may run at the same time
only_windows = pytest.mark.skipif(os.name != 'nt', reason='needs Windows')


def test_the_package_has_all_parts(tmp_path):
    path = install_windows.package(tmp_path)
    names = zipfile.ZipFile(str(path)).namelist()
    assert set(install_windows.FILES) < set(names) and [n.split('/')[-1] for n in names if '/' in n] == ['METADATA', 'WHEEL', 'entry_points.txt', 'RECORD']


def test_on_other_systems_it_only_says_so(monkeypatch, capsys):
    monkeypatch.setattr(install_windows.os, 'name', 'posix')
    assert install_windows.main([]) == 1 and 'install.sh' in capsys.readouterr().out


def delete_key(name):
    import winreg
    with contextlib.suppress(FileNotFoundError):
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, name, 0, winreg.KEY_ALL_ACCESS) as key:
            for child in [winreg.EnumKey(key, i) for i in range(winreg.QueryInfoKey(key)[0])]:
                delete_key(name + '\\' + child)
        winreg.DeleteKey(winreg.HKEY_CURRENT_USER, name)


def value(name, what=''):
    import winreg
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, KEY + '\\' + name) as key:
        return winreg.QueryValueEx(key, what)


def set_path(text):
    import winreg
    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, KEY + r'\Environment') as key:
        winreg.SetValueEx(key, 'Path', 0, winreg.REG_EXPAND_SZ, text)


@pytest.fixture
def make(tmp_path):
    """Makes an installer for a user with a difficult name."""
    user = tmp_path / 'R&D \u05d3\u05e0\u05d9\u05d0\u05dc'
    said = []
    delete_key(KEY)

    def new():
        got = install_windows.Installer(home=user / 'Local' / 'ros2bag2csv', programs=user / 'Programs', profile=user, classes=KEY + r'\Classes',
                                        environment=KEY + r'\Environment', say=lambda text: said.append(str(text)))
        got.said = said
        return got
    yield new
    delete_key(KEY)


def run(*words, **more):
    p = subprocess.run([str(w) for w in words], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=90, **more)
    return p.returncode, p.stdout.decode('utf-8', 'replace')


def files(folder):
    return {p.relative_to(folder).as_posix() for p in folder.rglob('*') if p.is_file() and '__pycache__' not in p.parts}


@only_windows
def test_install_use_update_and_uninstall(make, tmp_path, monkeypatch):
    monkeypatch.setenv('PIP_NO_INDEX', '1')  # as without an internet connection
    before = r'%USERPROFILE%\bin;C:\Some Tools\;'
    set_path(before)
    installer = make()
    installer.install()
    assert any('opens in the browser for now' in text for text in installer.said)
    assert value('Environment', 'Path') == (before + str(installer.bin), 2)
    assert value(r'Classes\ros2bag2csv.bag\shell\open\command')[0] == '"%s" "%%1"' % installer.app
    assert value(r'Classes\.mcap\OpenWithProgids', 'ros2bag2csv.bag')[0] == value(r'Classes\.db3\OpenWithProgids', 'ros2bag2csv.bag')[0] == ''
    assert [p.name for p in installer.bin.iterdir()] == ['ros2bag2csv.exe'] and installer.app.is_file()
    assert all((s / 'SKILL.md').read_bytes() == (ROOT / 'skills' / 'ros2bag2csv' / 'SKILL.md').read_bytes() for s in installer.skills)

    bag = pose_bag(tmp_path / 'my & bags' / 'run' / 'run_0.db3', 5).parent
    out = tmp_path / 'the & out'
    code, said = run(installer.command, 'export', bag, '-t', '/robot/*', '-o', out)
    assert code == 0 and (out / 'robot__pose.csv').is_file(), said
    assert '--no-browser' in run(installer.command, 'browser', '--help')[1] and 'recover' in run(installer.command, '--help')[1]
    code, said = run(installer.command, 'exprot', bag)
    assert code == 1 and '"exprot"' in said

    # the entry in the Start menu, as Windows reads it
    ps = 'Add-Type -AssemblyName System.Core; $s = (New-Object -ComObject Shell.Application).Namespace($env:L_DIR).ParseName("ros2bag2csv.lnk").GetLink; [Console]::OutputEncoding = [Text.Encoding]::UTF8; $s.Path; $s.WorkingDirectory'
    code, said = run('powershell', '-NoProfile', '-Command', ps, env=dict(os.environ, L_DIR=str(installer.programs)))
    assert [os.path.normcase(line) for line in said.split('\r\n')[:2]] == [os.path.normcase(str(installer.app)), os.path.normcase(str(installer.profile))], said

    was = files(installer.home)
    odd = installer.venv / 'keep.txt'
    odd.write_text('the environment is used again')
    make().install()
    assert files(installer.home) - {'venv/keep.txt'} == was and odd.is_file() and value('Environment', 'Path')[0] == before + str(installer.bin)

    (installer.home / 'app.json').write_text('{}')
    mine = installer.skills[0] / 'notes.md'
    mine.write_text('mine')
    installer.said.clear()
    make().uninstall()
    assert files(installer.profile) == {'Local/ros2bag2csv/app.json', '.agents/skills/ros2bag2csv/notes.md'} and 'app.json' in installer.said[-1]
    assert value('Environment', 'Path') == (before.rstrip(';'), 2)
    for name in (r'Classes\ros2bag2csv.bag',):
        with pytest.raises(FileNotFoundError):
            value(name)
    installer.said.clear()
    make().uninstall()
    assert installer.said[0] == 'It is not installed.'


@only_windows
def test_nothing_changes_while_it_is_running(make, monkeypatch):
    monkeypatch.setenv('PIP_NO_INDEX', '1')
    installer = make()
    installer.install()
    was = files(installer.profile)
    p = subprocess.Popen([str(installer.scripts / 'pythonw.exe'), '-c', 'import time; time.sleep(60)'])
    try:
        for work in (make().install, make().uninstall):
            with pytest.raises(install_windows.Problem, match='still running'):
                work()
        assert files(installer.profile) == was and value('Environment', 'Path')[0] == str(installer.bin)
    finally:
        run('taskkill', '/F', '/T', '/PID', p.pid)
        p.wait()


@only_windows
def test_a_broken_environment_is_made_again(make, monkeypatch):
    monkeypatch.setenv('PIP_NO_INDEX', '1')
    installer = make()
    (installer.scripts).mkdir(parents=True)
    installer.python.write_text('half')
    installer.install()
    assert run(installer.command, '--version')[0] == 0


@only_windows
def test_the_script_finds_a_python(tmp_path):
    """install.ps1 with an installer that only tells how it was called."""
    folder = tmp_path / 'a copy'
    folder.mkdir()
    shutil.copy(str(ROOT / 'install.ps1'), str(folder))
    (folder / 'install_windows.py').write_text('import sys; print(sys.argv[1:], sys.base_prefix, sys.version_info >= (3, 8)); sys.exit(7)')
    for options, words in (((), '[]'), (('-Uninstall',), "['--uninstall']")):
        code, said = run('powershell', '-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', folder / 'install.ps1', *options)
        assert code == 7 and said.startswith(words) and 'WindowsApps' not in said and said.strip().endswith('True'), said
    assert sys.version_info >= (3, 8)
