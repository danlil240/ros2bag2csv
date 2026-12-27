"""Finding all bags below a folder and exporting them in one go."""
import errno
import json
import os
import sqlite3
import tempfile

import pytest
from bagkit import T0, Cdr, folder_link, imu_like, make_db, make_mcap, pose, pose_bag, pose_mcap, read_csv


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
    assert not search.unreadable


@pytest.mark.parametrize('names, found', [
    (['run/run_0.db3'], ['run']), (['run/other.db3'], ['run/other.db3']), (['run/other.db3', 'run/metadata.yaml'], ['run']),
    (['run/x_0.db3', 'run/x_1.db3'], ['run']), (['run/x_0.db3', 'run/y_0.db3'], ['run/x_0.db3', 'run/y_0.db3']),
    (['a.db3', 'deep/er/run/run_0.db3'], ['a.db3', 'deep/er/run']), (['run/run_0.db3.zstd'], ['run']),
    (['a.db3', 'a.db3.zstd', 'b.db3'], ['a.db3', 'b.db3']),  # the unpacked file is used, as when opening it
    (['run/run_0.mcap'], ['run']), (['run/0_run_2026_12_24-15_10_58.mcap'], ['run']), (['run/other.mcap', 'run/metadata.yaml'], ['run']),
    (['run/0_x_2026_12_24-15_10_58.mcap', 'run/1_x_2026_12_24-15_11_58.mcap'], ['run']), (['a.mcap', 'b.mcap.zstd', 'c.db3'], ['a.mcap', 'b.mcap.zstd', 'c.db3']),
    (['run/run_0.db3', 'run/run_0.mcap'], ['run/run_0.db3', 'run/run_0.mcap']),  # nothing says which one is the bag
    (['run/run_0.db3', 'run/run_0.mcap', 'run/metadata.yaml'], ['run/run_0.db3', 'run/run_0.mcap']),  # the metadata neither
    (['x/flight_1.mcap', 'x/flight_2.mcap', 'x/flight_7.mcap'], ['x/flight_1.mcap', 'x/flight_2.mcap', 'x/flight_7.mcap']),  # ROS 2 counts from 0
    (['x/log_2026_12_24.db3', 'x/log_2026_12_25.db3'], ['x/log_2026_12_24.db3', 'x/log_2026_12_25.db3']),
    (['x/0_run_2026_12_24-10_00_00.mcap', 'x/0_run_2026_12_24-11_00_00.mcap'], ['x/0_run_2026_12_24-10_00_00.mcap', 'x/0_run_2026_12_24-11_00_00.mcap']),
    (['run/run_3.db3', 'run/run_4.db3'], ['run']),  # the first parts were deleted, but the folder has the name
    (['run/run_0.db3', 'run/run_0.db3.zstd', 'run/run_1.db3'], ['run']),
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
    folder_link(root / 'monday' / 'again', root)
    assert len(ros2bag2csv.find_bags(root).bags) == 4


def test_a_converted_copy_in_the_bag_folder_is_listed_too(ros2bag2csv, tmp_path):
    folder = tmp_path / 'x' / 'run'
    pose_mcap(folder / 'run_0.mcap', 3)
    pose_bag(folder / 'run_0.db3', 4)
    (folder / 'metadata.yaml').write_text('rosbag2_bagfile_information:\n  version: 9\n  storage_identifier: mcap\n  relative_file_paths:\n    - run_0.mcap\n  message_count: 6\n')
    search = ros2bag2csv.find_bags(tmp_path / 'x')
    assert titles(search) == ['run', 'run/run_0.db3'] and search.bags[0].size == (folder / 'run_0.mcap').stat().st_size
    assert {t: (r['state'], r['messages']) for t, r in export_all(ros2bag2csv, tmp_path / 'x').items()} == {'run': ('done', 6), 'run/run_0.db3': ('done', 8)}
    assert {r['state'] for r in export_all(ros2bag2csv, tmp_path / 'x').values()} == {'before'}


def test_a_folder_that_lost_its_recording_is_named(ros2bag2csv, tmp_path, run):
    pose_bag(tmp_path / 'x' / 'run_1' / 'run_1_0.db3', 5)
    pose_bag(tmp_path / 'x' / 'run_2' / 'run_2_0.db3', 5)
    run('metadata', tmp_path / 'x' / 'run_2')
    (tmp_path / 'x' / 'run_2' / 'run_2_0.db3').unlink()
    (tmp_path / 'x' / 'other').mkdir()
    (tmp_path / 'x' / 'other' / 'metadata.yaml').write_text('title: of another program\n')
    code, text = run('export', '--all', tmp_path / 'x')
    assert code == 3 and lines(text) == {'run_1': 'done 10'} and 'no recording: run_2\n' in text
    code, text = run('export', '--all', tmp_path / 'x' / 'run_2')
    assert code == 1 and 'no recording: run_2' in text


def test_closed_folders_are_named(ros2bag2csv, tmp_path):
    root = field(tmp_path)
    pose_bag(root / 'half' / 'half_0.db3')
    (root / 'closed').mkdir()
    (root / 'closed').chmod(0)
    (root / 'half').chmod(0o444)  # its names can be listed, but not its files
    try:
        search = ros2bag2csv.find_bags(root)
    finally:
        (root / 'closed').chmod(0o755)
        (root / 'half').chmod(0o755)
    assert search.unreadable == (['closed', 'half'] if getattr(os, 'getuid', int)() else [])  # Windows has no such permissions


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
    expected = {'run_1': 10, 'run_1.db3': 14}
    if not (tmp_path / 'x' / 'RUN_1.db3').exists():  # the same name on some disks, such as those of Windows
        pose_bag(tmp_path / 'x' / 'RUN_1.db3', 9)
        expected['RUN_1.db3'] = 18
    done = export_all(ros2bag2csv, tmp_path / 'x')
    assert len({str(r['out']).lower() for r in done.values()}) == len(expected)
    assert {t: r['messages'] for t, r in done.items()} == expected
    assert {r['state'] for r in export_all(ros2bag2csv, tmp_path / 'x').values()} == {'before'}


def test_the_other_files_in_a_bag_folder_go_next_to_it(ros2bag2csv, tmp_path):
    folder = tmp_path / 'x' / 'run'
    pose_mcap(folder / 'run_0.mcap', 3)
    make_db(folder / 'run_0.db3', [('/wheel', 'my_robot_msgs/msg/WheelState')], [(0, T0 + i * 10**7, imu_like(i)) for i in range(60)])
    (folder / 'metadata.yaml').write_text('rosbag2_bagfile_information:\n  relative_file_paths:\n    - run_0.mcap\n  message_count: 6\n')
    names = tmp_path / 'x' / 'run_0_definitions' / 'my_robot_msgs' / 'msg' / 'WheelState.msg'  # where the window puts it
    names.parent.mkdir(parents=True)
    names.write_text(NAMES)
    for root, target, place in ((tmp_path / 'x', None, tmp_path / 'x'), (folder, None, tmp_path / 'x'), (tmp_path / 'x', tmp_path / 'a', tmp_path / 'a'), (folder, tmp_path / 'b', tmp_path / 'b')):
        done = export_all(ros2bag2csv, root, target)
        assert sorted(r['out'] for r in done.values()) == [place / 'run_0_export', place / 'run_export'] and {r['complete'] for r in done.values()} == {True}
        assert 'angle' in read_csv(place / 'run_0_export' / 'wheel.csv')[0]
    assert {p.name for p in folder.iterdir()} == {'run_0.mcap', 'run_0.db3', 'metadata.yaml'}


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


@pytest.mark.parametrize('make, ending', [(pose_bag, '.db3'), (pose_mcap, '.mcap')])
def test_a_recording_with_missing_files_is_incomplete(ros2bag2csv, tmp_path, run, make, ending):
    folder = tmp_path / 'x' / 'run'
    for n in range(3):
        make(folder / ('run_%d%s' % (n, ending)), 5)
    run('metadata', folder)
    assert export_all(ros2bag2csv, tmp_path / 'x', tmp_path / 'all')['run']['state'] == 'done'
    (folder / ('run_1' + ending)).unlink()
    for state in ('incomplete', 'before'):
        result = export_all(ros2bag2csv, tmp_path / 'x')['run']
        assert result['state'] == state and not result['complete'] and result['messages'] == 20 and 'missing: run_1' + ending in ' '.join(result['notes'])
    code, text = run('export', folder, '-o', tmp_path / 'single')
    assert code == 3 and 'missing: run_1' + ending in text


def test_a_renamed_or_unpacked_file_is_not_missing(ros2bag2csv, tmp_path, run):
    for name in ('renamed', 'unpacked'):
        pose_bag(tmp_path / 'x' / name / (name + '_0.db3'), 5)
        run('metadata', tmp_path / 'x' / name)
    (tmp_path / 'x' / 'renamed' / 'renamed_0.db3').rename(tmp_path / 'x' / 'renamed' / 'flight.db3')
    text = (tmp_path / 'x' / 'unpacked' / 'metadata.yaml')
    text.write_text(text.read_text().replace('unpacked_0.db3', 'unpacked_0.db3.zstd').replace('message_count: 10', 'message_count: 11'))
    assert {t: r['state'] for t, r in export_all(ros2bag2csv, tmp_path / 'x').items()} == {'renamed': 'done', 'unpacked': 'done'}


def test_a_bag_that_cannot_be_opened_leaves_no_copies(ros2bag2csv, tmp_path, monkeypatch):
    (tmp_path / 'tmp').mkdir()
    monkeypatch.setattr(tempfile, 'tempdir', str(tmp_path / 'tmp'))
    folder = tmp_path / 'x' / 'run'
    pose_bag(folder / 'run_0.db3', 5)
    (folder / 'run_0.db3-wal').write_bytes(b'x' * 100)  # read from a copy
    with sqlite3.connect(str(folder / 'run_1.db3')) as db:
        db.execute('CREATE TABLE songs(title)')
    db.close()
    assert export_all(ros2bag2csv, tmp_path / 'x')['run']['state'] == 'failed'
    assert not list((tmp_path / 'tmp').iterdir())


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


# .mcap bags

def test_both_kinds_of_bags_are_exported_alike(ros2bag2csv, tmp_path):
    root = tmp_path / 'field'
    pose_bag(root / 'old' / 'run_1' / 'run_1_0.db3', 7)
    for part in ('0_run_1_2026_12_24-15_10_58.mcap', '1_run_1_2026_12_24-15_11_58.mcap'):
        pose_mcap(root / 'new' / 'run_1' / part, 7)
    pose_mcap(root / 'loose.mcap', 7)
    done = export_all(ros2bag2csv, root, tmp_path / 'out')
    assert {t: (r['state'], r['messages'], r['out'].relative_to(tmp_path / 'out').as_posix()) for t, r in done.items()} == {
        'loose.mcap': ('done', 14, 'loose_export'), 'new/run_1': ('done', 28, 'new/run_1_export'), 'old/run_1': ('done', 14, 'old/run_1_export')}
    assert (done['loose.mcap']['out'] / 'chatter.csv').read_bytes() == (done['old/run_1']['out'] / 'chatter.csv').read_bytes()
    assert {r['state'] for r in export_all(ros2bag2csv, root, tmp_path / 'out').values()} == {'before'}
    pose_mcap(root / 'new' / 'run_1' / '2_run_1_2026_12_24-15_12_58.mcap', 7)
    assert {t: r['state'] for t, r in export_all(ros2bag2csv, root, tmp_path / 'out').items()} == {'loose.mcap': 'before', 'new/run_1': 'taken', 'old/run_1': 'before'}


def test_the_same_name_in_both_kinds(ros2bag2csv, tmp_path):
    pose_bag(tmp_path / 'x' / 'run.db3', 3)
    pose_mcap(tmp_path / 'x' / 'run.mcap', 4)
    for state in ('done', 'before'):
        assert {t: (r['state'], r['messages'], r['out'].name) for t, r in export_all(ros2bag2csv, tmp_path / 'x').items()} == {
            'run.db3': (state, 6, 'run_export'), 'run.mcap': (state, 8, 'run_export_2')}


def test_a_crashed_mcap_recording_is_incomplete(ros2bag2csv, tmp_path):
    path = pose_mcap(tmp_path / 'x' / 'crash.mcap', 500)
    path.write_bytes(path.read_bytes()[:-20000])
    result = export_all(ros2bag2csv, tmp_path / 'x')['crash.mcap']
    assert result['state'] == 'incomplete' and 'damaged' in ' '.join(result['notes']) and 0 < result['messages'] < 1000
    again = export_all(ros2bag2csv, tmp_path / 'x')['crash.mcap']
    assert again['state'] == 'before' and not again['complete'] and 'damaged' in again['notes'][0]


def mixed(path):
    """ROS 2 messages and a topic with JSON, as other programs write them into one file."""
    return make_mcap(path, [('/robot/pose', 'geometry_msgs/msg/PoseStamped'), ('/status', 'Status')], [(0, T0, pose(0)), (1, T0 + 5, b'{}')], encodings={1: 'json'})


def test_topics_that_are_not_ros_2_data_make_an_export_incomplete(ros2bag2csv, tmp_path):
    mixed(tmp_path / 'x' / 'mixed.mcap')
    result = export_all(ros2bag2csv, tmp_path / 'x')['mixed.mcap']
    assert result['state'] == 'incomplete' and result['messages'] == 1
    assert ' '.join(result['notes']).count('/status (json)') == 1  # said once
    again = export_all(ros2bag2csv, tmp_path / 'x')['mixed.mcap']
    assert again['state'] == 'before' and not again['complete'] and '/status (json)' in again['notes'][0]


@pytest.mark.parametrize('choices, state, complete, note', [
    ({'topics': ['/robot/pose']}, 'done', True, ''), ({'exclude': ['/status']}, 'done', True, ''), ({'topics': ['/status']}, 'nothing', False, '/status (json)'),
    ({'topics': ['status', 'robot/pose']}, 'incomplete', False, '/status (json)'), ({'topics': ['/gone']}, 'nothing', True, 'None of the chosen')])
def test_chosen_topics_that_are_not_ros_2_data(ros2bag2csv, tmp_path, choices, state, complete, note):
    mixed(tmp_path / 'x' / 'mixed.mcap')
    result = export_all(ros2bag2csv, tmp_path / 'x', **choices)['mixed.mcap']
    assert (result['state'], result['complete']) == (state, complete)
    assert note in ' '.join(result['notes']) and 'No topic matches' not in ' '.join(result['notes'])


def test_a_recording_of_another_program_does_not_stop_the_rest(ros2bag2csv, tmp_path):
    make_mcap(tmp_path / 'x' / 'other.mcap', [('/status', 'Status')], [(0, T0, b'{}')], encodings={0: 'json'})
    pose_mcap(tmp_path / 'x' / 'run.mcap', 3)
    done = export_all(ros2bag2csv, tmp_path / 'x')
    assert {t: r['state'] for t, r in done.items()} == {'other.mcap': 'failed', 'run.mcap': 'done'} and 'no ROS 2 messages' in done['other.mcap']['notes'][0]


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
    folder_link(tmp_path / 'link', root)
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


def test_an_export_that_still_runs_is_left_alone(ros2bag2csv, tmp_path, run, monkeypatch):
    root, seen = tmp_path / 'x', []
    path = pose_bag(root / 'run.db3', 50)
    real = ros2bag2csv.scan_arrays

    def meanwhile(*a):
        monkeypatch.setattr(ros2bag2csv, 'scan_arrays', real)
        seen.append(export_all(ros2bag2csv, root, end='0.1')['run.db3'])
        seen.append(export_all(ros2bag2csv, root, force=True)['run.db3'])
        seen.append(run('export', path, '-o', root / 'run_export', '--force'))
        return real(*a)
    monkeypatch.setattr(ros2bag2csv, 'scan_arrays', meanwhile)
    result = export_all(ros2bag2csv, root)['run.db3']
    assert [s['state'] for s in seen[:2]] == ['failed'] * 2 and all('Another export' in s['notes'][0] for s in seen[:2])
    assert seen[2][0] == 1 and 'Another export' in seen[2][1]
    assert result['state'] == 'done' and len(read_csv(result['out'] / 'chatter.csv')) == 50
    assert export_all(ros2bag2csv, root)['run.db3']['state'] == 'before'


@pytest.mark.parametrize('before, force', [('nothing', False), ('a stopped one', False), ('a stopped one', True), ('a finished one', True)])
def test_an_export_that_another_program_just_finished_is_not_replaced(ros2bag2csv, tmp_path, monkeypatch, before, force):
    root, real = tmp_path / 'x', ros2bag2csv.Bag
    pose_bag(root / 'run.db3', 50)
    if before == 'a stopped one':
        with monkeypatch.context() as m:
            m.setattr(ros2bag2csv, 'scan_arrays', stop)
            with pytest.raises(ros2bag2csv.Stopped):
                export_all(ros2bag2csv, root)
    if before == 'a finished one':
        export_all(ros2bag2csv, root)

    def slow(path):
        monkeypatch.setattr(ros2bag2csv, 'Bag', real)
        assert export_all(ros2bag2csv, root, force=True, end='0.1')['run.db3']['state'] == 'done'
        return real(path)
    monkeypatch.setattr(ros2bag2csv, 'Bag', slow)
    result = export_all(ros2bag2csv, root, force=force)['run.db3']
    assert result['state'] == 'failed' and str(result['out']) in result['notes'][0]
    assert len(read_csv(result['out'] / 'chatter.csv')) == 10 and export_all(ros2bag2csv, root, end='0.1')['run.db3']['state'] == 'before'


def test_a_failed_export_leaves_no_empty_folder(ros2bag2csv, tmp_path, monkeypatch):
    pose_bag(tmp_path / 'x' / 'run.db3')
    monkeypatch.setattr(ros2bag2csv, 'resolve', stop)
    with pytest.raises(ros2bag2csv.Stopped):
        export_all(ros2bag2csv, tmp_path / 'x')
    assert [p.name for p in (tmp_path / 'x').iterdir()] == ['run.db3']


# Definitions that turn up later

NAMES = 'std_msgs/Header header\nfloat64 angle\nfloat64 weight\nuint8 mode\nfloat32 volts\nint32 ticks\nstring drive_state\n'


def install(tmp_path, monkeypatch, text):
    """A sourced workspace with this definition."""
    path = tmp_path / 'ws' / 'share' / 'my_robot_msgs' / 'msg' / 'WheelState.msg'
    path.parent.mkdir(parents=True)
    path.write_text(text)
    monkeypatch.setenv('AMENT_PREFIX_PATH', str(tmp_path / 'ws'))


@pytest.mark.parametrize('guess', [True, False])
def test_an_export_without_a_definition_is_not_final(ros2bag2csv, tmp_path, monkeypatch, guess):
    make_db(tmp_path / 'x' / 'w.db3', [('/wheel', 'my_robot_msgs/msg/WheelState')], [(0, T0 + i * 10**7, imu_like(i)) for i in range(60)])
    first, again = (export_all(ros2bag2csv, tmp_path / 'x', guess=guess)['w.db3'] for _ in range(2))
    assert (first['state'], again['state']) == ('done' if guess else 'incomplete', 'before') and again['complete'] == guess
    assert '/wheel' in ' '.join(first['notes']) and again['notes'] == first['notes']
    install(tmp_path, monkeypatch, NAMES)
    result = export_all(ros2bag2csv, tmp_path / 'x', guess=guess)['w.db3']
    assert result['state'] == 'taken' and 'my_robot_msgs/msg/WheelState' in result['notes'][0]
    result = export_all(ros2bag2csv, tmp_path / 'x', guess=guess, force=True)['w.db3']
    assert result['state'] == 'done' and not result['notes'] and 'angle' in read_csv(result['out'] / 'wheel.csv')[0]
    assert export_all(ros2bag2csv, tmp_path / 'x', guess=guess)['w.db3']['state'] == 'before'


def test_a_definition_that_does_not_fit_changes_nothing(ros2bag2csv, tmp_path, monkeypatch):
    make_db(tmp_path / 'x' / 'w.db3', [('/wheel', 'my_robot_msgs/msg/WheelState')], [(0, T0 + i * 10**7, imu_like(i)) for i in range(60)])
    install(tmp_path, monkeypatch, 'string name\n')
    assert [export_all(ros2bag2csv, tmp_path / 'x')['w.db3']['state'] for _ in range(2)] == ['done', 'before']


def test_definitions_may_be_moved(ros2bag2csv, tmp_path):
    make_db(tmp_path / 'x' / 'w.db3', [('/wheel', 'my_robot_msgs/msg/WheelState')], [(0, T0 + i * 10**7, imu_like(i)) for i in range(60)])
    for n, folder in enumerate(('names', 'other/place', 'pkg/my_robot_msgs/msg')):
        path = tmp_path / folder / 'WheelState.msg'
        path.parent.mkdir(parents=True)
        path.write_text(NAMES)
        result = export_all(ros2bag2csv, tmp_path / 'x', msgs=[str(tmp_path / folder)])['w.db3']
        assert result['state'] == ('before' if n == 1 else 'taken' if n else 'done')  # a package gives the type another name


# Replacing an earlier export

def picture(path, topics, count):
    """A bag with some topics, and one with pictures."""
    image = Cdr().header(T0, 'cam').string('jpeg').u32(600).raw(b'\xff\xd8\xff' + b'x' * 597).done()
    return make_db(path, [(t, 'std_msgs/msg/String') for t in topics] + [('/cam', 'sensor_msgs/msg/CompressedImage')],
                   [(n, T0 + i * 10**7, Cdr().string('hi').done() if n < len(topics) else image) for i in range(count) for n in range(len(topics) + 1)])


@pytest.mark.parametrize('stopped', [False, True])
def test_replacing_leaves_nothing_of_the_old_export(ros2bag2csv, tmp_path, monkeypatch, stopped):
    path = tmp_path / 'x' / 'run.db3'
    picture(path, ['/old', '/both'], 9)
    out = export_all(ros2bag2csv, tmp_path / 'x', formats=('csv', 'jsonl'))['run.db3']['out']
    mine = [out / 'notes.txt', out / 'cam' / 'best.jpg', out / 'message_definitions' / 'a' / 'msg' / 'B.msg', out / 'mine.csv']
    for p in mine:
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text('mine')
    path.unlink()
    picture(path, ['/new', '/both'], 4)
    if stopped:
        with monkeypatch.context() as m:
            m.setattr(ros2bag2csv, 'scan_arrays', stop)
            with pytest.raises(ros2bag2csv.Stopped):
                export_all(ros2bag2csv, tmp_path / 'x', force=True, formats=('jsonl',))
        assert (out / 'old.csv').exists()  # nothing is removed before there is something new
    result = export_all(ros2bag2csv, tmp_path / 'x', force=not stopped)['run.db3']
    assert result['state'] == 'done' and len(read_csv(out / 'cam.csv')) == 4
    left = {p.relative_to(out).as_posix() for p in out.rglob('*') if p.is_file()}
    pictures = {r['data'] for r in read_csv(out / 'cam.csv')}
    assert len(pictures) == 4 and left == {'export_report.json', 'new.csv', 'both.csv', 'cam.csv'} | pictures | {p.relative_to(out).as_posix() for p in mine}


def test_what_could_not_be_decoded_earlier_goes_too(ros2bag2csv, tmp_path):
    path = tmp_path / 'x' / 'run.db3'
    make_db(path, [('/chatter', 'std_msgs/msg/String')], [(0, T0 + i, Cdr().string('hi').done() if i % 5 else b'\0\1\0\0\xff\xff') for i in range(20)])
    result = export_all(ros2bag2csv, tmp_path / 'x')['run.db3']
    assert result['state'] == 'incomplete' and (result['out'] / 'undecoded_messages.csv').exists()
    path.unlink()
    pose_bag(path)
    assert export_all(ros2bag2csv, tmp_path / 'x', force=True)['run.db3']['state'] == 'done' and not (result['out'] / 'undecoded_messages.csv').exists()


def test_a_single_export_only_replaces_files_of_the_same_name(ros2bag2csv, tmp_path, run):
    path = pose_bag(tmp_path / 'run.db3')
    for topic in ('/robot/pose', '/chatter'):
        assert run('export', path, '-t', topic, '-o', tmp_path / 'out', '--force')[0] == 0
    assert (tmp_path / 'out' / 'robot__pose.csv').exists() and (tmp_path / 'out' / 'chatter.csv').exists()


def test_a_report_cannot_name_files_elsewhere(ros2bag2csv, tmp_path):
    pose_bag(tmp_path / 'x' / 'run.db3')
    out = export_all(ros2bag2csv, tmp_path / 'x')['run.db3']['out']
    report = json.loads((out / 'export_report.json').read_text())
    report['topics'][0]['files'] = ['../run.db3', str(tmp_path / 'x' / 'run.db3'), '..', '', 5]
    (out / 'export_report.json').write_text(json.dumps(report))
    assert export_all(ros2bag2csv, tmp_path / 'x', force=True)['run.db3']['state'] == 'done' and (tmp_path / 'x' / 'run.db3').exists()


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


def test_mcap_bags_from_the_command_line(tmp_path, run):
    root = field(tmp_path)
    pose_mcap(root / 'new' / 'new_0.mcap', 3)
    code, text = run('export', '--all', root, '-o', tmp_path / 'out')
    assert code == 0 and lines(text)['new'] == 'done 6' and (tmp_path / 'out' / 'new_export' / 'chatter.csv').exists()
    mixed(root / 'mixed.mcap')
    code, text = run('export', '--all', root, '-o', tmp_path / 'out')
    assert code == 3 and lines(text)['mixed.mcap'].startswith('incomplete') and '/status (json)' in text


@pytest.mark.parametrize('words, reason', [(['gone'], 'does not exist'), (['field/loose/a.db3'], 'not a folder'), (['field', '-m', 'gone'], 'definitions path'),
                                           (['field', '-o', 'field/loose/a.db3'], 'is a file'), (['empty'], 'No .db3 or .mcap bags')])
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
