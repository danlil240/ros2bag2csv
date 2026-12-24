"""Finding all bags below a folder and exporting them in one go."""
import errno
import json
import os

import pytest
from bagkit import T0, Cdr, imu_like, make_db, pose_bag, read_csv


def field(tmp_path):
    """A day of recording: folders with one bag each, a split bag, and loose files."""
    root = tmp_path / 'field'
    pose_bag(root / 'monday' / 'run_1' / 'run_1_0.db3', 5)
    pose_bag(root / 'monday' / 'run_1' / 'run_1_1.db3', 5)
    pose_bag(root / 'tuesday' / 'run_1' / 'run_1_0.db3', 7)
    pose_bag(root / 'loose' / 'a.db3', 3)
    pose_bag(root / 'loose' / 'b.db3', 3)
    return root


def titles(search):
    return [b.title for b in search.bags]


def export_all(tool, root, target=None, force=False, **choices):
    """{title: result}, the way the command line and the page do it."""
    search = tool.find_bags(root)
    return {b.title: tool.export_found(b, out, tool.Choices(**choices), force) for b, out in zip(search.bags, tool.export_places(search, target))}


# Finding bags

def test_bags_are_found_in_all_subfolders(ros2bag2csv, tmp_path):
    search = ros2bag2csv.find_bags(field(tmp_path))
    assert titles(search) == ['loose/a.db3', 'loose/b.db3', 'monday/run_1', 'tuesday/run_1']
    split = search.bags[2]
    assert split.path == tmp_path / 'field' / 'monday' / 'run_1' and split.files == 2
    assert split.size == sum(p.stat().st_size for p in split.path.iterdir())
    assert not search.unsupported and not search.unreadable


@pytest.mark.parametrize('names, found', [
    (['run/run_0.db3'], ['run']), (['run/other.db3'], ['run/other.db3']), (['run/other.db3', 'run/metadata.yaml'], ['run']),
    (['run/x_0.db3', 'run/x_1.db3'], ['run']), (['run/x_0.db3', 'run/y_0.db3'], ['run/x_0.db3', 'run/y_0.db3']),
    (['a.db3', 'deep/er/run/run_0.db3'], ['a.db3', 'deep/er/run']), (['run/run_0.db3.zstd'], ['run']),
    (['a.db3', 'a.db3.zstd', 'b.db3'], ['a.db3', 'b.db3']),  # the unpacked file is used, as when opening it
    (['.hidden/run/run_0.db3', 'run/notes.txt'], []), (['run_2/run_2_0.db3', 'run_10/run_10_0.db3'], ['run_2', 'run_10'])])
def test_what_counts_as_a_bag(ros2bag2csv, tmp_path, names, found):
    for name in names:
        (tmp_path / 'x' / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / 'x' / name).write_text('')
    assert titles(ros2bag2csv.find_bags(tmp_path / 'x')) == found


def test_the_folder_itself_can_be_the_bag(ros2bag2csv, tmp_path):
    pose_bag(tmp_path / 'run' / 'run_0.db3')
    search = ros2bag2csv.find_bags(tmp_path / 'run')
    assert titles(search) == ['run']
    assert ros2bag2csv.export_places(search) == [tmp_path / 'run_export']
    assert ros2bag2csv.export_places(search, tmp_path / 'out') == [tmp_path / 'out' / 'run_export']


def test_a_bag_folder_that_is_called_like_a_file(ros2bag2csv, tmp_path):
    pose_bag(tmp_path / 'x' / 'run.db3' / 'run.db3_0.db3')  # ros2 bag record -o run.db3
    search = ros2bag2csv.find_bags(tmp_path / 'x')
    assert titles(search) == ['run.db3'] and ros2bag2csv.export_places(search) == [tmp_path / 'x' / 'run.db3_export']


def test_links_do_not_lead_in_circles(ros2bag2csv, tmp_path):
    root = field(tmp_path)
    (root / 'monday' / 'again').symlink_to(root)
    assert len(ros2bag2csv.find_bags(root).bags) == 4


def test_mcap_bags_and_closed_folders_are_named(ros2bag2csv, tmp_path):
    root = field(tmp_path)
    for name in ('new/new_0.mcap', 'new/new_1.mcap', 'single.mcap'):
        (root / name).parent.mkdir(exist_ok=True)
        (root / name).write_bytes(b'\x89MCAP')
    pose_bag(root / 'half' / 'half_0.db3')
    (root / 'closed').mkdir()
    (root / 'closed').chmod(0)
    (root / 'half').chmod(0o444)  # its names can be listed, but not its files
    try:
        search = ros2bag2csv.find_bags(root)
    finally:
        (root / 'closed').chmod(0o755)
        (root / 'half').chmod(0o755)
    assert search.unsupported == ['new', 'single.mcap']
    assert search.unreadable == (['closed', 'half'] if os.getuid() else [])


def test_a_folder_that_is_not_there(ros2bag2csv, tmp_path):
    with pytest.raises(ros2bag2csv.BagError, match='does not exist'):
        ros2bag2csv.find_bags(tmp_path / 'gone')
    (tmp_path / 'file').write_text('')
    with pytest.raises(ros2bag2csv.BagError, match='not a folder'):
        ros2bag2csv.find_bags(tmp_path / 'file')


# Where the exports go

def test_exports_go_next_to_each_bag_or_keep_the_subfolders(ros2bag2csv, tmp_path):
    root = field(tmp_path)
    search = ros2bag2csv.find_bags(root)
    names = ['loose/a_export', 'loose/b_export', 'monday/run_1_export', 'tuesday/run_1_export']
    assert ros2bag2csv.export_places(search) == [root / n for n in names]
    assert ros2bag2csv.export_places(search, tmp_path / 'out') == [tmp_path / 'out' / n for n in names]


def test_bags_with_the_same_name_do_not_share_a_folder(ros2bag2csv, tmp_path):
    pose_bag(tmp_path / 'x' / 'run_1' / 'run_1_0.db3', 5)
    pose_bag(tmp_path / 'x' / 'run_1.db3', 7)
    pose_bag(tmp_path / 'x' / 'RUN_1.db3', 9)  # the same name on some disks
    done = export_all(ros2bag2csv, tmp_path / 'x')
    assert len({str(r['out']).lower() for r in done.values()}) == 3
    assert {t: r['messages'] for t, r in done.items()} == {'run_1': 10, 'run_1.db3': 14, 'RUN_1.db3': 18}
    assert {r['state'] for r in export_all(ros2bag2csv, tmp_path / 'x').values()} == {'before'}


# Exporting

def test_every_bag_is_exported_as_by_a_single_export(ros2bag2csv, tmp_path, run):
    root = field(tmp_path)
    done = export_all(ros2bag2csv, root, tmp_path / 'out')
    assert [(r['state'], r['complete'], r['messages']) for r in done.values()] == [('done', True, 6), ('done', True, 6), ('done', True, 20), ('done', True, 14)]
    assert run('export', root / 'monday' / 'run_1', '-o', tmp_path / 'single')[0] == 0
    for name in ('robot__pose.csv', 'chatter.csv'):
        assert (tmp_path / 'out' / 'monday' / 'run_1_export' / name).read_bytes() == (tmp_path / 'single' / name).read_bytes()


def test_a_bag_that_cannot_be_read_does_not_stop_the_rest(ros2bag2csv, tmp_path):
    root = field(tmp_path)
    (root / 'loose' / 'a.db3').write_text('nothing useful')
    (root / 'loose' / 'b.db3').write_bytes(b'')
    done = export_all(ros2bag2csv, root)
    assert [r['state'] for r in done.values()] == ['failed', 'failed', 'done', 'done']
    assert done['loose/a.db3']['notes'] and '0 bytes' in done['loose/b.db3']['notes'][0]
    assert not done['loose/a.db3']['complete']


def test_a_damaged_bag_is_incomplete_and_says_what_is_missing(ros2bag2csv, tmp_path):
    path = pose_bag(tmp_path / 'x' / 'crash.db3', 3000)
    data = path.read_bytes()
    path.write_bytes(data[:len(data) * 2 // 3])
    result = export_all(ros2bag2csv, tmp_path / 'x')['crash.db3']
    assert result['state'] == 'incomplete' and not result['complete'] and result['messages'] > 1000
    assert any('the end of the file is missing' in n for n in result['notes'])
    again = export_all(ros2bag2csv, tmp_path / 'x')['crash.db3']
    assert again['state'] == 'before' and not again['complete'] and again['notes']  # still true the second time


def test_a_bug_in_one_bag_does_not_stop_the_rest(ros2bag2csv, tmp_path, monkeypatch, capsys):
    root, real = field(tmp_path), ros2bag2csv.export

    def odd(bag, options):
        if bag.name == 'a':
            raise ZeroDivisionError('odd')
        return real(bag, options)
    monkeypatch.setattr(ros2bag2csv, 'export', odd)
    done = export_all(ros2bag2csv, root)
    assert [r['state'] for r in done.values()] == ['failed', 'done', 'done', 'done']
    assert 'ZeroDivisionError' in done['loose/a.db3']['notes'][0] and 'Traceback' in capsys.readouterr().err


def test_a_full_disk_is_marked(ros2bag2csv, tmp_path, monkeypatch):
    def full(*_):
        raise OSError(errno.ENOSPC, 'No space left on device')
    root = field(tmp_path)
    monkeypatch.setattr(ros2bag2csv, 'export', full)
    done = export_all(ros2bag2csv, root)
    assert all(r['full'] and r['state'] == 'failed' for r in done.values())


def test_a_guessed_layout_is_noted(ros2bag2csv, tmp_path):
    make_db(tmp_path / 'x' / 'w.db3', [('/wheel', 'my_robot_msgs/msg/WheelState')], [(0, T0 + i * 10**7, imu_like(i)) for i in range(60)])
    result = export_all(ros2bag2csv, tmp_path / 'x')['w.db3']
    assert result['state'] == 'done' and result['complete'] and '/wheel' in ' '.join(result['notes'])


def test_names_given_to_guessed_fields_are_used(ros2bag2csv, tmp_path):
    make_db(tmp_path / 'x' / 'w.db3', [('/wheel', 'my_robot_msgs/msg/WheelState')], [(0, T0 + i * 10**7, imu_like(i)) for i in range(60)])
    names = tmp_path / 'x' / 'w_definitions' / 'my_robot_msgs' / 'msg' / 'WheelState.msg'
    names.parent.mkdir(parents=True)
    names.write_text('std_msgs/Header header\nfloat64 angle\nfloat64 weight\nuint8 mode\nfloat32 volts\nint32 ticks\nstring drive_state\n')
    result = export_all(ros2bag2csv, tmp_path / 'x')['w.db3']
    assert read_csv(result['out'] / 'wheel.csv')[0]['drive_state'] == 'IDLE'
    empty = tmp_path / 'y' / 'v_definitions'
    empty.mkdir(parents=True)
    pose_bag(tmp_path / 'y' / 'v.db3')
    assert export_all(ros2bag2csv, tmp_path / 'y')['v.db3']['state'] == 'done'


def test_topics_that_only_some_bags_have(ros2bag2csv, tmp_path):
    pose_bag(tmp_path / 'x' / 'both.db3')
    make_db(tmp_path / 'x' / 'chat.db3', [('/chatter', 'std_msgs/msg/String')], [(0, T0, Cdr().string('hi').done())])
    make_db(tmp_path / 'x' / 'other.db3', [('/other', 'std_msgs/msg/String')], [(0, T0, Cdr().string('hi').done())])
    done = export_all(ros2bag2csv, tmp_path / 'x', topics=['/chatter', '/robot/*'])
    assert {t: r['state'] for t, r in done.items()} == {'both.db3': 'done', 'chat.db3': 'done', 'other.db3': 'nothing'}
    assert '/robot/*' in done['chat.db3']['notes'][0] and not (tmp_path / 'x' / 'other_export').exists()


# Exporting again

def test_finished_exports_are_skipped(ros2bag2csv, tmp_path):
    root = field(tmp_path)
    export_all(ros2bag2csv, root)
    table = root / 'loose' / 'a_export' / 'chatter.csv'
    table.write_text('mine now')
    pose_bag(root / 'new.db3')
    done = export_all(ros2bag2csv, root)
    assert {t: r['state'] for t, r in done.items()} == {'loose/a.db3': 'before', 'loose/b.db3': 'before', 'monday/run_1': 'before', 'new.db3': 'done', 'tuesday/run_1': 'before'}
    assert table.read_text() == 'mine now' and done['loose/a.db3']['complete']
    assert {r['state'] for r in export_all(ros2bag2csv, root, force=True).values()} == {'done'}
    assert len(read_csv(table)) == 3


@pytest.mark.parametrize('choices', [{'formats': ('jsonl',)}, {'topics': ['/chatter']}, {'start': '1'}, {'binary': 'skip'}, {'guess': False}, {'array_columns': 3}])
def test_an_export_with_other_settings_is_not_taken_for_this_one(ros2bag2csv, tmp_path, choices):
    root = field(tmp_path)
    export_all(ros2bag2csv, root, **choices)
    done = export_all(ros2bag2csv, root)
    assert {r['state'] for r in done.values()} == {'taken'} and not any(r['complete'] for r in done.values())
    assert 'other settings' in done['monday/run_1']['notes'][0]
    assert {r['state'] for r in export_all(ros2bag2csv, root, force=True).values()} == {'done'}
    assert {r['state'] for r in export_all(ros2bag2csv, root).values()} == {'before'}


def test_a_partial_export_of_a_single_bag_is_not_taken_for_all_of_it(ros2bag2csv, tmp_path, run, monkeypatch):
    root = field(tmp_path)
    monkeypatch.chdir(root / 'monday')
    assert run('export', 'run_1', '-t', '/chatter')[0] == 0
    monkeypatch.chdir(root / 'tuesday')
    assert run('export', 'run_1')[0] == 0
    done = export_all(ros2bag2csv, root)
    assert done['monday/run_1']['state'] == 'taken' and done['tuesday/run_1']['state'] == 'before'


def test_a_bag_that_grew_is_not_taken_for_exported(ros2bag2csv, tmp_path):
    pose_bag(tmp_path / 'x' / 'run' / 'run_0.db3')
    export_all(ros2bag2csv, tmp_path / 'x')
    pose_bag(tmp_path / 'x' / 'run' / 'run_1.db3')
    result = export_all(ros2bag2csv, tmp_path / 'x')['run']
    assert result['state'] == 'taken' and 'changed' in result['notes'][0]


def test_an_export_that_was_stopped_is_done_again(ros2bag2csv, tmp_path, monkeypatch):
    root, real = tmp_path / 'x', ros2bag2csv.Bag.messages
    pose_bag(root / 'run.db3')
    export_all(ros2bag2csv, root)

    def stopped(self, *a, **k):
        for n, m in enumerate(real(self, *a, **k)):
            if n == 5:
                raise ros2bag2csv.Stopped
            yield m
    monkeypatch.setattr(ros2bag2csv.Bag, 'messages', stopped)
    with pytest.raises(ros2bag2csv.Stopped):
        export_all(ros2bag2csv, root, force=True)
    monkeypatch.setattr(ros2bag2csv.Bag, 'messages', real)
    assert list((root / 'run_export').glob('*.part'))
    result = export_all(ros2bag2csv, root)['run.db3']  # the old report would have said that all is well
    assert result['state'] == 'done' and not list((root / 'run_export').glob('*.part'))


def two_days(tmp_path):
    """Two bags with the same name and the same size, but other messages."""
    a, b = (pose_bag(tmp_path / day / 'run_1' / 'run_1_0.db3', count) for day, count in (('monday', 5), ('tuesday', 6)))
    assert a.stat().st_size == b.stat().st_size
    return tmp_path / 'monday', tmp_path / 'tuesday'


@pytest.mark.parametrize('force', [False, True])
def test_a_bag_with_the_same_name_does_not_get_the_export_of_another(ros2bag2csv, tmp_path, force):
    monday, tuesday = two_days(tmp_path)
    first = export_all(ros2bag2csv, monday, tmp_path / 'all')['run_1']
    second = export_all(ros2bag2csv, tuesday, tmp_path / 'all', force)['run_1']
    assert (first['state'], second['state']) == ('done', 'done')
    assert (first['out'].name, second['out'].name) == ('run_1_export', 'run_1_export_2')
    assert [len(read_csv(r['out'] / 'chatter.csv')) for r in (first, second)] == [5, 6]
    for day, out in ((monday, first['out']), (tuesday, second['out'])):  # and each finds its own again
        again = export_all(ros2bag2csv, day, tmp_path / 'all')['run_1']
        assert (again['state'], again['out']) == ('before', out)


def test_an_unfinished_export_of_another_bag_is_not_replaced(ros2bag2csv, tmp_path, monkeypatch):
    monday, tuesday = two_days(tmp_path)
    with monkeypatch.context() as m:
        m.setattr(ros2bag2csv, 'scan_arrays', stop)
        with pytest.raises(ros2bag2csv.Stopped):
            export_all(ros2bag2csv, monday, tmp_path / 'all')
    assert export_all(ros2bag2csv, tuesday, tmp_path / 'all')['run_1']['out'].name == 'run_1_export_2'
    assert export_all(ros2bag2csv, monday, tmp_path / 'all')['run_1']['out'].name == 'run_1_export'


def test_a_moved_or_linked_folder_keeps_its_exports(ros2bag2csv, tmp_path):
    root = field(tmp_path)
    export_all(ros2bag2csv, root)
    (tmp_path / 'link').symlink_to(root)
    assert {r['state'] for r in export_all(ros2bag2csv, tmp_path / 'link').values()} == {'before'}
    (tmp_path / 'link').unlink()
    root.rename(tmp_path / 'archive')
    assert {r['state'] for r in export_all(ros2bag2csv, tmp_path / 'archive').values()} == {'before'}


def test_a_new_recording_in_the_same_place_is_noticed(ros2bag2csv, tmp_path):
    path = pose_bag(tmp_path / 'x' / 'run.db3', 5)
    size = path.stat().st_size
    export_all(ros2bag2csv, tmp_path / 'x')
    path.unlink()
    assert pose_bag(path, 6).stat().st_size == size
    os.utime(str(path), (path.stat().st_atime, path.stat().st_mtime + 60))
    result = export_all(ros2bag2csv, tmp_path / 'x')['run.db3']
    assert result['state'] == 'taken' and 'changed' in result['notes'][0]


def test_an_export_from_inside_the_bag_folder_is_recognised(ros2bag2csv, tmp_path, run, monkeypatch):
    root = field(tmp_path)
    monkeypatch.chdir(root / 'monday' / 'run_1')
    assert run('export', '.', '-o', '../run_1_export')[0] == 0
    assert export_all(ros2bag2csv, root)['monday/run_1']['state'] == 'before'


def stop(*_, **__):
    from ros2bag2csv import Stopped
    raise Stopped


def full(*_, **__):
    raise OSError(errno.ENOSPC, 'No space left on device')


@pytest.mark.parametrize('replace', [False, True])
@pytest.mark.parametrize('when', ['before the first message', 'between two groups of topics', 'at the report'])
def test_an_export_can_be_stopped_at_any_moment(ros2bag2csv, tmp_path, monkeypatch, when, replace):
    root, real, groups = tmp_path / 'x', ros2bag2csv.scan_arrays, []
    pose_bag(root / 'run.db3')
    if replace:
        export_all(ros2bag2csv, root, formats=('jsonl',))

    def second_group(*a):
        groups.append(1)
        return stop() if len(groups) == 2 else real(*a)
    with monkeypatch.context() as m:
        if when == 'at the report':
            whole = ros2bag2csv.write_whole
            m.setattr(ros2bag2csv, 'write_whole', lambda path, text: full() if path.name == 'export_report.json' else whole(path, text))
            assert export_all(ros2bag2csv, root, force=replace)['run.db3']['full']
        else:
            m.setattr(ros2bag2csv, 'BATCH', 1)
            m.setattr(ros2bag2csv, 'scan_arrays', stop if when == 'before the first message' else second_group)
            with pytest.raises(ros2bag2csv.Stopped):
                export_all(ros2bag2csv, root, force=replace)
    result = export_all(ros2bag2csv, root)['run.db3']
    assert result['state'] == 'done' and len(read_csv(result['out'] / 'chatter.csv')) == 20
    assert not list(result['out'].glob('*.part'))
    assert export_all(ros2bag2csv, root)['run.db3']['state'] == 'before'


def test_changed_field_names_are_exported_again(ros2bag2csv, tmp_path):
    make_db(tmp_path / 'x' / 'w.db3', [('/wheel', 'my_robot_msgs/msg/WheelState')], [(0, T0 + i * 10**7, imu_like(i)) for i in range(60)])
    names = tmp_path / 'x' / 'w_definitions' / 'my_robot_msgs' / 'msg' / 'WheelState.msg'
    names.parent.mkdir(parents=True)
    text = 'std_msgs/Header header\nfloat64 angle\nfloat64 weight\nuint8 mode\nfloat32 volts\nint32 ticks\nstring drive_state\n'
    names.write_text(text)
    assert [export_all(ros2bag2csv, tmp_path / 'x')['w.db3']['state'] for _ in range(2)] == ['done', 'before']
    names.write_text(text.replace('angle', 'heading'))
    result = export_all(ros2bag2csv, tmp_path / 'x')['w.db3']
    assert result['state'] == 'taken' and 'definitions' in result['notes'][0]
    assert 'heading' in read_csv(export_all(ros2bag2csv, tmp_path / 'x', force=True)['w.db3']['out'] / 'wheel.csv')[0]


def test_a_name_that_is_not_text(ros2bag2csv, tmp_path):
    try:
        pose_bag(tmp_path / 'x' / os.fsdecode(b'caf\xe9.db3'))
    except (OSError, UnicodeError):
        pytest.skip('this disk only takes UTF-8 names')
    assert [[r['state'] for r in export_all(ros2bag2csv, tmp_path / 'x').values()] for _ in range(2)] == [['done'], ['before']]


@pytest.mark.parametrize('name, text', [('notes.txt', 'mine'), ('export_report.json', '{"topics": 3'), ('export_report.json', '[]'), ('export_report.json', '{"bag": 3}')])
def test_folders_with_other_files_are_left_alone(ros2bag2csv, tmp_path, name, text):
    root = field(tmp_path)
    mine = root / 'loose' / 'a_export' / name
    mine.parent.mkdir()
    mine.write_text(text)
    (root / 'loose' / 'b_export').write_text('a file')
    done = export_all(ros2bag2csv, root)
    assert [r['state'] for r in done.values()] == ['taken', 'failed', 'done', 'done']
    assert mine.read_text() == text and len(list(mine.parent.iterdir())) == 1


def test_the_report_says_how_it_was_made(ros2bag2csv, tmp_path, run):
    path = pose_bag(tmp_path / 'b.db3')
    assert run('export', path, '-o', tmp_path / 'out', '-t', '/chatter', '-f', 'both', '--start', '0.05')[0] == 0
    report = json.loads((tmp_path / 'out' / 'export_report.json').read_text())
    assert report['bag'] == str(path) and report['bag_bytes'] == path.stat().st_size
    assert report['settings'] == {'topics': ['/chatter'], 'exclude': [], 'formats': ['csv', 'jsonl'], 'start': '0.05', 'end': None, 'binary': 'files',
                                  'array_columns': 32, 'guess': True, 'definitions': {}}


# The command line

def lines(text):
    """The table at the end: {bag: the rest of its line}"""
    rows = text.split('Bag ')[-1].splitlines()[1:]
    return {r.split()[0]: ' '.join(r.split()[1:]) for r in rows if r.startswith('  ')}


def test_export_all_from_the_command_line(tmp_path, run):
    root = field(tmp_path)
    code, text = run('export', '--all', root, '-o', tmp_path / 'out', '-f', 'both')
    assert code == 0, text
    assert lines(text) == {'loose/a.db3': 'done 6', 'loose/b.db3': 'done 6', 'monday/run_1': 'done 20', 'tuesday/run_1': 'done 14'}
    assert (tmp_path / 'out' / 'monday' / 'run_1_export' / 'chatter.jsonl').exists()
    code, text = run('export', '--all', root, '-o', tmp_path / 'out', '-f', 'both')
    assert code == 0 and set(lines(text).values()) == {'done before 6', 'done before 20', 'done before 14'}
    code, text = run('export', '--all', root, '-o', tmp_path / 'out')
    assert code == 1 and 'not replaced' in text and '--force' in text and 'other settings' in text
    assert run('export', '--all', root, '-o', tmp_path / 'out', '--force')[0] == 0


def test_without_a_target_the_exports_go_next_to_the_bags(tmp_path, run, monkeypatch):
    root = field(tmp_path)
    monkeypatch.chdir(tmp_path)
    assert run('export', '--all', 'field')[0] == 0
    assert (root / 'monday' / 'run_1_export' / 'chatter.csv').exists() and os.listdir(str(tmp_path)) == ['field']


def test_a_relative_target_and_the_current_folder(tmp_path, run, monkeypatch):
    monkeypatch.chdir(field(tmp_path))
    assert run('export', '--all', '.', '-o', '../out')[0] == 0
    assert (tmp_path / 'out' / 'loose' / 'a_export' / 'chatter.csv').exists()


def test_the_exit_code_says_whether_something_is_missing(tmp_path, run):
    root = field(tmp_path)
    (root / 'loose' / 'a.db3').write_text('nothing useful')
    code, text = run('export', '--all', root)
    assert code == 3 and lines(text)['loose/a.db3'].startswith('failed') and lines(text)['tuesday/run_1'] == 'done 14'
    assert run('export', '--all', root / 'loose', '--without', 'b.db3')[0] == 1  # nothing was written


def test_bags_can_be_left_out(tmp_path, run):
    root = field(tmp_path)
    code, text = run('export', '--all', root, '--without', 'loose/*', 'monday/run_1')
    assert code == 0 and list(lines(text)) == ['tuesday/run_1']
    code, text = run('export', '--all', root, '--without', 'munday/*')
    assert code == 1 and 'No bag matches "munday/*"' in text
    assert 'needs --all' in run('export', root / 'loose' / 'a.db3', '--without', 'x')[1]


def test_a_bag_whose_name_starts_with_a_dash_can_be_left_out(tmp_path, run):
    for name in ('-x.db3', 'b.db3', 'c.db3'):
        pose_bag(tmp_path / 'x' / name, 3)
    assert run('export', '--all', tmp_path / 'x', '--without=-x.db3', '--without', 'b.db3')[0] == 0
    assert [p.name for p in (tmp_path / 'x').iterdir() if p.is_dir()] == ['c_export']


def test_topics_and_times_work_for_all_bags(tmp_path, run):
    root = field(tmp_path)
    make_db(root / 'other.db3', [('/other', 'std_msgs/msg/String')], [(0, T0, Cdr().string('hi').done())])
    code, text = run('export', '--all', root, '-t', '/chatter', '--end', '0.015')
    assert code == 0 and lines(text)['monday/run_1'] == 'done 4' and lines(text)['other.db3'].startswith('left out')
    assert run('export', '--all', root, '-t', '/typo', '-o', tmp_path / 'out')[0] == 1


def test_bags_that_cannot_be_exported_here_are_named(tmp_path, run):
    root = field(tmp_path)
    (root / 'new').mkdir()
    (root / 'new' / 'new_0.mcap').write_bytes(b'\x89MCAP')
    code, text = run('export', '--all', root)
    assert code == 3 and 'new/new_0.mcap' in text and '.mcap' in text
    code, text = run('export', '--all', root / 'new')
    assert code == 1 and 'No .db3 bags' in text and '1 .mcap bag' in text


@pytest.mark.parametrize('words, reason', [(['gone'], 'does not exist'), (['field/loose/a.db3'], 'not a folder'), (['field', '-m', 'gone'], 'definitions path'),
                                           (['field', '-o', 'field/loose/a.db3'], 'is a file'), (['empty'], 'No .db3 bags')])
def test_mistakes_are_explained_once(tmp_path, run, monkeypatch, words, reason):
    field(tmp_path)
    (tmp_path / 'empty').mkdir()
    monkeypatch.chdir(tmp_path)
    code, text = run('export', '--all', *words)
    assert code == 1 and text.count(reason) == 1 and 'Traceback' not in text


def test_a_full_disk_ends_the_run(ros2bag2csv, tmp_path, run, monkeypatch):
    def full(*_):
        raise OSError(errno.ENOSPC, 'No space left on device')
    monkeypatch.setattr(ros2bag2csv, 'export', full)
    code, text = run('export', '--all', field(tmp_path))
    assert code == 1 and list(lines(text)) == ['loose/a.db3'] and '3 bags were not exported' in text


def test_a_folder_of_bags_points_to_the_option(tmp_path, run):
    code, text = run('export', field(tmp_path) / 'monday')
    assert code == 1 and 'export --all' in text


def test_ctrl_c_says_how_to_go_on(ros2bag2csv, tmp_path, run, monkeypatch):
    real = ros2bag2csv.export

    def stop_at_monday(bag, options):
        if bag.name == 'run_1':
            raise KeyboardInterrupt
        return real(bag, options)
    monkeypatch.setattr(ros2bag2csv, 'export', stop_at_monday)
    code, text = run('export', '--all', field(tmp_path))
    assert code == 130 and '2 of 4 bags are finished' in text and 'goes on with the rest' in text
    code, text = run('export', '--all', tmp_path / 'field', '--force')
    assert code == 130 and 'goes on with the rest' not in text  # it would start from the first bag
