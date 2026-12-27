"""What is different on Windows in the parts that need only Python. Most of it can be checked on any system."""
import json
import os
import shutil
import subprocess
import sys

import pytest
from bagkit import pose_bag

WORDS = ['plain', '/camera/*', r'C:\data\run_1', r'C:\my data\run 1', r'C:\R&D\run', '$HOME', "Daniel's run", 'a,b', '-x', '--without=-a b', '-a.b', '@x', '#1', '(a)', 'a;b', '100%',
         '\u201cquoted\u201d', '\u05e9\u05dc\u05d5\u05dd', '~', 'a`b', '{a}', '10', '1e3', "it's $5 & more"]


def test_words_reach_the_program_as_they_are(ros2bag2csv):
    quoted = ros2bag2csv.quoted_for_powershell
    assert [quoted(w) for w in ('plain', '/camera/*', r'C:\data\run_1', '-x', '--start', '10')] == ['plain', '/camera/*', r'C:\data\run_1', '-x', '--start', '10']
    assert quoted(r'C:\my data\run 1') == r'"C:\my data\run 1"'  # works in the old command prompt too
    assert quoted('$HOME') == "'$HOME'" and quoted("Daniel's $1") == "'Daniel''s $1'"


@pytest.mark.skipif(os.name != 'nt', reason='needs Windows')
@pytest.mark.parametrize('shell', ['powershell', 'pwsh'])
def test_powershell_reads_the_words_like_that(ros2bag2csv, tmp_path, shell):
    if not shutil.which(shell):
        pytest.skip('needs ' + shell)
    echo = tmp_path / 'echo.py'
    echo.write_text('import json, sys; print(json.dumps(sys.argv[1:]))')
    script = tmp_path / 'run.ps1'
    script.write_text('& "%s" "%s" %s' % (sys.executable, echo, ' '.join(map(ros2bag2csv.quoted_for_powershell, WORDS))), 'utf-8-sig')
    got = subprocess.run([shell, '-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', str(script)], stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60)
    assert json.loads(got.stdout or 'null') == WORDS, got.stderr


def test_the_folder_of_a_running_export_is_claimed(ros2bag2csv, tmp_path):
    out = tmp_path / 'My out'
    others = [out, tmp_path / 'more' / '..' / 'My out'] + ([type(out)(str(out).upper()), type(out)(str(out) + '\\')] if os.name == 'nt' else [])
    (tmp_path / 'more').mkdir()
    with ros2bag2csv.claimed(out):
        for same in others:
            with pytest.raises(ros2bag2csv.BagError, match='Another export is writing'):
                with ros2bag2csv.claimed(same):
                    pass
        with ros2bag2csv.claimed(tmp_path / 'other'):
            (out / 'x').write_text('')
    with ros2bag2csv.claimed(out):
        pass


def test_another_program_sees_the_claim_and_its_end(ros2bag2csv, tmp_path):
    out = tmp_path / 'out'
    code = 'import sys; sys.path.insert(0, %r); import ros2bag2csv as r, pathlib\nwith r.claimed(pathlib.Path(%r)):\n    print("mine", flush=True); sys.stdin.read()'
    p = subprocess.Popen([sys.executable, '-c', code % (os.path.dirname(ros2bag2csv.__file__), str(out))], stdin=subprocess.PIPE, stdout=subprocess.PIPE)
    try:
        assert p.stdout.readline().strip() == b'mine'
        with pytest.raises(ros2bag2csv.BagError, match='Another export is writing'):
            with ros2bag2csv.claimed(out):
                pass
    finally:
        p.kill()  # as after a crash
        p.communicate()
    with ros2bag2csv.claimed(out):
        pass


def test_bags_are_named_with_slashes_and_left_out_by_them(run, ros2bag2csv, tmp_path):
    for name in ('run_1', 'run_2', 'test_1'):
        pose_bag(tmp_path / 'field' / 'monday' / name / (name + '_0.db3'))
    assert [b.title for b in ros2bag2csv.find_bags(tmp_path / 'field').bags] == ['monday/run_1', 'monday/run_2', 'monday/test_1']
    for n, pattern in enumerate(['monday/run_*'] + ([r'monday\run_*'] if os.name == 'nt' else [])):
        out = tmp_path / ('out%d' % n)
        code, said = run('export', '--all', tmp_path / 'field', '-o', out, '--without', pattern)
        assert code == 0 and [p.name for p in (out / 'monday').iterdir()] == ['test_1_export'], said


@pytest.mark.skipif(os.name != 'nt', reason='needs Windows')
def test_a_dropped_address_of_a_file(ros2bag2csv):
    assert str(ros2bag2csv.typed_path('file:///C:/my%20data/run')) == r'C:\my data\run'
    assert str(ros2bag2csv.typed_path("& 'C:\\my data\\run'")) == r'C:\my data\run'
