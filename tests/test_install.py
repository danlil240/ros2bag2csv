"""install.sh and the ros2bag2csv command, in a home folder of their own."""
import os
import re
import shutil
import subprocess
import xml.etree.ElementTree as ElementTree
from pathlib import Path

import pytest
from bagkit import pose_bag

ROOT = Path(__file__).resolve().parent.parent
pytestmark = pytest.mark.skipif(os.name == 'nt' or not shutil.which('sh'), reason='needs a Unix shell')


@pytest.fixture
def home(tmp_path):
    folder = tmp_path / 'my home'  # with a space, to find missing quotes
    folder.mkdir()
    return folder


def sh(home, *words, **more):
    env = {k: v for k, v in os.environ.items() if k not in ('XDG_DATA_HOME', 'CLAUDE_CONFIG_DIR', 'SUDO_USER', 'DISPLAY', 'WAYLAND_DISPLAY')}
    env.update(HOME=str(home), NO_AT_BRIDGE='1', **more)
    p = subprocess.run([str(w) for w in words], env=env, cwd=str(home), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                       universal_newlines=True, timeout=60)
    return p.returncode, p.stdout


def files(home):
    return {str(p.relative_to(home)) for p in home.rglob('*') if (p.is_file() or p.is_symlink()) and '__pycache__' not in p.parts}


def test_install_use_update_and_uninstall(home, tmp_path):
    code, said = sh(home, ROOT / 'install.sh')
    assert code == 0, said
    command = home / '.local' / 'bin' / 'ros2bag2csv'
    skills = [home / '.agents' / 'skills' / 'ros2bag2csv' / 'SKILL.md', home / '.claude' / 'skills' / 'ros2bag2csv' / 'SKILL.md']
    for skill in skills:
        assert skill.read_text('utf-8') == (ROOT / 'skills' / 'ros2bag2csv' / 'SKILL.md').read_text('utf-8') and str(skill) in said
    if 'not added' not in said:
        entry = (home / '.local' / 'share' / 'applications' / 'org.ros2bag2csv.App.desktop').read_text('utf-8')
        assert str(home / '.local' / 'share' / 'ros2bag2csv' / 'app' / 'ros2bag2csv_app.py') in entry
        icon = home / '.local' / 'share' / 'icons' / 'hicolor' / 'scalable' / 'apps' / 'org.ros2bag2csv.App.svg'
        assert icon.read_text('utf-8') == (ROOT / 'ros2bag2csv.svg').read_text('utf-8')

    bag = pose_bag(tmp_path / 'run' / 'run_0.db3').parent
    assert sh(home, command, '--version')[1].startswith('ros2bag2csv ')
    code, said = sh(home, command, 'export', bag, '-t', '/robot/*', '-o', 'out')
    assert code == 0 and (home / 'out' / 'robot__pose.csv').is_file(), said
    shutil.rmtree(str(home / 'out'))

    before = files(home)
    (home / '.local' / 'share' / 'ros2bag2csv' / 'app' / 'old.py').write_text('')
    assert sh(home, ROOT / 'install.sh')[0] == 0 and files(home) == before  # an update leaves nothing old behind

    other = skills[0].with_name('notes.md')
    other.write_text('mine')
    settings = home / '.local' / 'share' / 'ros2bag2csv' / 'app.json'
    settings.write_text('{}')
    code, said = sh(home, ROOT / 'install.sh', '--uninstall')
    assert code == 0 and str(settings) in said
    left = {f for f in files(home) if 'ros2bag2csv' in f}
    assert left == {str(other.relative_to(home)), str(settings.relative_to(home))}


def test_a_command_of_someone_else_is_kept(home):
    command = home / '.local' / 'bin' / 'ros2bag2csv'
    command.parent.mkdir(parents=True)
    command.write_text('mine')
    code, said = sh(home, ROOT / 'install.sh')
    assert code == 1 and str(command) in said and files(home) == {'.local/bin/ros2bag2csv'}
    assert sh(home, ROOT / 'install.sh', '--uninstall')[0] == 0 and command.read_text() == 'mine'


def test_strange_options_change_nothing(home):
    code, said = sh(home, ROOT / 'install.sh', '--prefix')
    assert code == 1 and '--prefix' in said and files(home) == set()


def test_the_icon_is_valid_xml():
    # The loader of newer desktops refuses the whole icon otherwise, for example for two hyphens inside a comment.
    assert ElementTree.parse(str(ROOT / 'ros2bag2csv.svg')).getroot().tag == '{http://www.w3.org/2000/svg}svg'


def test_the_command_finds_its_parts(home, tmp_path):
    command = ROOT / 'ros2bag2csv'
    bag = pose_bag(tmp_path / 'run' / 'run_0.db3').parent
    code, said = sh(home, command, '--help')
    assert code == 0 and 'recover' in said and 'browser' in said
    assert '/robot/pose' in sh(home, command, 'info', bag)[1]
    assert '/robot/pose' in sh(home, command, 'guided', bag)[1]  # without a terminal it cannot ask, so it only shows the bag
    assert '--no-browser' in sh(home, command, 'browser', '--help')[1]
    code, said = sh(home, command, 'exprot', bag)
    assert code == 1 and '"exprot"' in said


def helps(home):
    """{command: its help}. The empty name stands for the options of the program itself."""
    said = {name: sh(home, ROOT / 'ros2bag2csv', name, '--help')[1] for name in ('info', 'export', 'recover', 'metadata', 'browser')}
    return dict(said, guided='', **{'': sh(home, 'python3', ROOT / 'ros2bag2csv.py', '--help')[1]})


def test_the_skill_names_only_options_that_exist(home):
    text = (ROOT / 'skills' / 'ros2bag2csv' / 'SKILL.md').read_text('utf-8')
    head = text.split('---')[1]
    description = head.split('description: ')[1].strip()
    assert 'name: ros2bag2csv\n' in head and len(description) <= 1024 and ': ' not in description  # a colon would break the YAML
    known = ''.join(helps(home).values())
    options = set(re.findall(r'--[a-z][a-z-]+', text)) | {' ' + o for o in re.findall(r'`(-[a-z])\b', text)}
    assert len(options) > 8 and not [o for o in options if o not in known]


def test_the_skill_names_every_command_and_option(home):
    text = (ROOT / 'skills' / 'ros2bag2csv' / 'SKILL.md').read_text('utf-8')
    missing = []
    for command, said in helps(home).items():
        lines = [line for line in text.splitlines() if re.search(r'ros2bag2csv %s\b' % command, line)] if command else [text]
        missing += [] if lines else [command]
        for short, name in re.findall(r'(?m)^  (?:(-\w), )?(--[a-z][a-z-]+)', said):
            named = r'(?<![\w-])(%s)(?![\w-])' % '|'.join(filter(None, (short, name)))
            where = text if command == 'export' else '\n'.join(lines)  # export has a table of its own for its options
            missing += [] if name == '--help' or re.search(named, where) else ['%s %s' % (command, name)]
    assert not missing
