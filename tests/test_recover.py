import json
import math
import random
import shutil
import sqlite3

import pytest
from bagkit import T0, Cdr, make_db, pose, pose_bag, random_bytes, read_csv

PAGE = 4096


def mixed_bag(path, count=300, **kw):
    """Small messages, plus every 10th message a 'camera image' that spans several pages."""
    msgs = []
    for i in range(count):
        msgs.append((0, T0 + i * 10**7, pose(i)))
        if i % 10 == 0:
            pixels = bytes((i + k) % 251 + 1 for k in range(20000))
            msgs.append((1, T0 + i * 10**7 + 1, Cdr().header(T0, 'cam').u32(100, 200).string('mono8').u8(0).u32(200).u32(20000)
                         .raw(pixels).done()))
    return make_db(path, [('/pose', 'geometry_msgs/msg/PoseStamped'), ('/cam', 'sensor_msgs/msg/Image')], msgs, **kw)


def rows(path):
    db = sqlite3.connect(str(path))
    try:
        assert db.execute('PRAGMA integrity_check').fetchone()[0] == 'ok'
        return dict((r[0], r[1:]) for r in db.execute('SELECT id,topic_id,timestamp,data FROM messages'))
    finally:
        db.close()


def topic_names(path):
    db = sqlite3.connect(str(path))
    try:
        return {r[0]: (r[1], r[2]) for r in db.execute('SELECT id,name,type FROM topics')}
    finally:
        db.close()


def patch(path, offset, data):
    with open(path, 'r+b') as f:
        f.seek(offset)
        f.write(data)


def root_page(path, table):
    db = sqlite3.connect(str(path))
    try:
        return db.execute('SELECT rootpage FROM sqlite_master WHERE name=?', (table,)).fetchone()[0]
    finally:
        db.close()


def check_recovered(run, bag, out, original, at_least):
    """Recovers the bag. Everything that comes back must be exactly what was recorded."""
    before = bag.read_bytes()
    code, text = run('recover', bag, '-o', out)
    assert code in (0, 3), text
    assert bag.read_bytes() == before, 'the damaged original must stay as it is'
    got = rows(out / bag.name)
    assert all(original[i] == row for i, row in got.items())
    assert len(got) >= at_least, text
    return got, text


def test_cut_off_file_gives_every_message_before_the_cut(tmp_path, run):
    bag = mixed_bag(tmp_path / 'b' / 'b_0.db3')
    original = rows(bag)
    with open(bag, 'r+b') as f:
        f.truncate(int(bag.stat().st_size * 0.6))
    got, text = check_recovered(run, bag, tmp_path / 'out', original, len(original) * 0.5)
    assert max(got) == len(got) or max(got) <= len(got) + 1, 'no holes before the cut'
    assert topic_names(tmp_path / 'out' / bag.name)[1] == ('/pose', 'geometry_msgs/msg/PoseStamped')
    assert run('export', tmp_path / 'out', '-o', tmp_path / 'csv')[0] == 0


@pytest.mark.parametrize('page_size', [1024, 4096, 65536])
def test_wiped_file_header(tmp_path, run, page_size):
    bag = mixed_bag(tmp_path / 'b_0.db3', pragmas=['page_size=%d' % page_size])
    original = rows(bag)
    patch(bag, 0, bytes(100))
    check_recovered(run, bag, tmp_path / 'out', original, len(original))


def test_wiped_root_page_of_the_message_table(tmp_path, run):
    bag = mixed_bag(tmp_path / 'b_0.db3')
    original = rows(bag)
    patch(bag, (root_page(bag, 'messages') - 1) * PAGE, bytes(PAGE))
    check_recovered(run, bag, tmp_path / 'out', original, len(original))


def test_zeroed_blocks_lose_only_the_messages_stored_there(tmp_path, run):
    bag = mixed_bag(tmp_path / 'b_0.db3')
    original = rows(bag)
    pages = bag.stat().st_size // PAGE
    for page in (pages // 3, pages // 2, pages * 3 // 4):
        patch(bag, page * PAGE, bytes(PAGE))
    got, text = check_recovered(run, bag, tmp_path / 'out', original, len(original) - 3 * 30)
    assert len(got) < len(original)
    assert format(len(original) - len(got)) in text, 'the user is told how many messages are gone'


def test_random_garbage_never_produces_wrong_messages(tmp_path, run):
    import random
    rng = random.Random(4)
    bag = mixed_bag(tmp_path / 'b_0.db3')
    original = rows(bag)
    data = bytearray(bag.read_bytes())
    topics = root_page(bag, 'topics')
    for _ in range(12):
        page = rng.randrange(4, len(data) // PAGE)
        if page + 1 != topics:
            data[page * PAGE:page * PAGE + 300] = random_bytes(rng, 300)
    bag.write_bytes(data)
    out = tmp_path / 'out'
    assert run('recover', bag, '-o', out)[0] in (0, 3)
    got = rows(out / bag.name)
    assert len(got) > len(original) * 0.6
    # blob content that was overwritten in place cannot be told apart, but ids, topics and sizes must be right
    assert all(original[i][:2] == r[:2] and len(original[i][2]) == len(r[2]) for i, r in got.items())


def crashed_recording(path, committed, unsaved):
    """What a power cut leaves behind: rosbag2 writes with synchronous=OFF and the journal in memory only."""
    make_db(path, [('/pose', 'geometry_msgs/msg/PoseStamped')], [(0, T0 + i, pose(i)) for i in range(committed)])
    live = path.with_suffix('.live')
    shutil.copy(path, live)
    db = sqlite3.connect(str(live), isolation_level=None)
    for p in ('journal_mode=MEMORY', 'synchronous=OFF', 'cache_size=10', 'cache_spill=ON'):
        db.execute('PRAGMA ' + p)
    db.execute('BEGIN')
    for i in range(committed, committed + unsaved):
        db.execute('INSERT INTO messages(timestamp,topic_id,data) VALUES(?,1,?)', (T0 + i, pose(i)))
    shutil.copy(live, path)
    db.close()
    live.unlink()
    return path


def test_messages_of_an_unfinished_write_are_found(tmp_path, run):
    bag = crashed_recording(tmp_path / 'b' / 'b_0.db3', 200, 2000)
    code, text = run('recover', bag, '-o', tmp_path / 'out')
    got = rows(tmp_path / 'out' / 'b_0.db3')
    assert len(got) > 1800, text
    assert all(row[2] == pose(i - 1) for i, row in got.items())


def test_leftover_wal_is_included_and_the_source_not_touched(tmp_path, run):
    live = make_db(tmp_path / 'live.db3', [('/pose', 'geometry_msgs/msg/PoseStamped')], [(0, T0, pose(0))],
                   pragmas=['journal_mode=WAL'])
    db = sqlite3.connect(str(live), isolation_level=None)
    db.execute('PRAGMA wal_autocheckpoint=0')
    for i in range(1, 50):
        db.execute('INSERT INTO messages(timestamp,topic_id,data) VALUES(?,1,?)', (T0 + i, pose(i)))
    bag = tmp_path / 'bag'
    bag.mkdir()
    shutil.copy(live, bag / 'bag_0.db3')
    shutil.copy(str(live) + '-wal', bag / 'bag_0.db3-wal')
    db.close()
    before = {p.name: p.read_bytes() for p in bag.iterdir()}
    code, text = run('export', bag, '-o', tmp_path / 'out')
    assert code == 0 and '-wal' in text
    assert len(read_csv(tmp_path / 'out' / 'pose.csv')) == 50
    assert {p.name: p.read_bytes() for p in bag.iterdir()} == before


def test_wal_is_used_when_the_main_file_is_damaged_too(tmp_path, run):
    live = make_db(tmp_path / 'live.db3', [('/pose', 'geometry_msgs/msg/PoseStamped')], [(0, T0 + i, pose(i)) for i in range(100)],
                   pragmas=['journal_mode=WAL'])
    db = sqlite3.connect(str(live), isolation_level=None)
    db.execute('PRAGMA wal_autocheckpoint=0')
    for i in range(100, 300):
        db.execute('INSERT INTO messages(timestamp,topic_id,data) VALUES(?,1,?)', (T0 + i, pose(i)))
    bag = tmp_path / 'bag' / 'bag_0.db3'
    bag.parent.mkdir()
    shutil.copy(live, bag)
    shutil.copy(str(live) + '-wal', str(bag) + '-wal')
    db.close()
    patch(bag, 0, b'garbage!' * 20)
    code, text = run('recover', bag, '-o', tmp_path / 'out')
    got = rows(tmp_path / 'out' / 'bag_0.db3')
    assert len(got) == 300 and all(row[2] == pose(i - 1) for i, row in got.items()), text


def test_damaged_time_index_does_not_matter(tmp_path, run):
    bag = mixed_bag(tmp_path / 'b_0.db3', count=600)
    patch(bag, (root_page(bag, 'timestamp_idx') - 1) * PAGE, b'\xff' * PAGE)
    assert run('export', bag, '-o', tmp_path / 'out')[0] == 0
    assert len(read_csv(tmp_path / 'out' / 'pose.csv')) == 600


def test_lost_topic_table_is_rebuilt_from_metadata_yaml(tmp_path, run):
    bag = tmp_path / 'b' / 'b_0.db3'
    msgs = [(0, T0 + i, pose(i)) for i in range(30)] + [(1, T0 + 100 + i, pose(i)) for i in range(20)] + [
        (2, T0 + 200 + i, Cdr().string('text %d' % i).done()) for i in range(25)]
    make_db(bag, [('/truth', 'geometry_msgs/msg/PoseStamped'), ('/estimate', 'geometry_msgs/msg/PoseStamped'),
                  ('/log', 'std_msgs/msg/String')], msgs)
    assert run('metadata', bag.parent)[0] == 0
    patch(bag, (root_page(bag, 'topics') - 1) * PAGE, bytes(PAGE))
    code, text = run('recover', bag.parent, '-o', tmp_path / 'out')
    assert topic_names(tmp_path / 'out' / 'b_0.db3') == {
        1: ('/truth', 'geometry_msgs/msg/PoseStamped'), 2: ('/estimate', 'geometry_msgs/msg/PoseStamped'), 3: ('/log', 'std_msgs/msg/String')}


def test_lost_topic_table_without_metadata_gives_types_and_placeholder_names(tmp_path, run):
    bag = pose_bag(tmp_path / 'b_0.db3', count=30)
    patch(bag, (root_page(bag, 'topics') - 1) * PAGE, bytes(PAGE))
    code, text = run('recover', bag, '-o', tmp_path / 'out')
    assert topic_names(tmp_path / 'out' / 'b_0.db3') == {
        1: ('/unknown_topic_1', 'geometry_msgs/msg/PoseStamped'), 2: ('/unknown_topic_2', 'std_msgs/msg/String')}
    assert '/unknown_topic_1' in text


def test_export_of_a_damaged_bag_repairs_a_copy_first(tmp_path, run):
    bag = mixed_bag(tmp_path / 'b_0.db3')
    before = len(rows(bag))
    patch(bag, (root_page(bag, 'messages') - 1) * PAGE, bytes(PAGE))
    code, text = run('export', bag, '-o', tmp_path / 'out')
    assert code == 3 and 'damaged' in text
    assert len(read_csv(tmp_path / 'out' / 'pose.csv')) == 300 and before == 330


def test_export_of_a_bag_with_a_wiped_start_has_its_topics(tmp_path, run):
    bag = pose_bag(tmp_path / 'b_0.db3', count=200)
    patch(bag, 0, bytes(100))  # nothing can be read before the repair, not even the names of the topics
    code, text = run('export', bag, '-o', tmp_path / 'all')
    assert code == 3 and 'Exported 400 messages from 2 topics' in text
    code, text = run('export', bag, '-t', '/robot/*', '--start', '0.5', '--end', '1', '-o', tmp_path / 'part')
    assert code == 3 and [r['pose.position.x'] for r in read_csv(tmp_path / 'part' / 'robot__pose.csv')] == ['%d.0' % i for i in range(50, 101)]
    assert not (tmp_path / 'part' / 'chatter.csv').exists()
    code, text = run('export', bag, '-t', '/nope', '-o', tmp_path / 'none')
    assert code == 1 and '/robot/pose' in text and not (tmp_path / 'none').exists()
    code, text = run('export', bag, '-o', tmp_path / 'all')
    assert code == 1 and 'already has files' in text and 'recovered' not in text  # said at once, not after a long repair


def test_export_of_a_split_bag_uses_what_only_the_damaged_file_has(tmp_path, run):
    d = tmp_path / 's'
    make_db(d / 's_0.db3', [('/pose', 'geometry_msgs/msg/PoseStamped'), ('/log', 'std_msgs/msg/String')],
            [m for i in range(100) for m in ((0, T0 + i * 10**7, pose(i)), (1, T0 + i * 10**7, Cdr().string('text %d' % i).done()))])
    make_db(d / 's_1.db3', [('/pose', 'geometry_msgs/msg/PoseStamped')], [(0, T0 + i * 10**7, pose(i)) for i in range(100, 200)])
    patch(d / 's_0.db3', 0, bytes(100))
    code, text = run('export', d, '--start', '0.5', '--end', '1.5', '-o', tmp_path / 'out')  # counted from the start of the damaged file
    assert code == 3 and [r['pose.position.x'] for r in read_csv(tmp_path / 'out' / 'pose.csv')] == ['%d.0' % i for i in range(50, 151)]
    assert len(read_csv(tmp_path / 'out' / 'log.csv')) == 50


def test_damage_that_only_shows_while_reading_is_repaired_too(tmp_path, run):
    bag = mixed_bag(tmp_path / 'b_0.db3')
    data = bag.read_bytes()
    pixels = bytes(k % 251 + 1 for k in range(6000, 6100))
    pages = [data[i:i + PAGE] for i in range(0, len(data), PAGE)]
    inside = next(i for i, page in enumerate(pages) if page[0] == 0 and pixels in page)  # an overflow page of an image. Some versions of SQLite leave old pixels in other pages too
    patch(bag, inside * PAGE, bytes(PAGE))
    code, text = run('export', bag, '-o', tmp_path / 'out')
    assert code == 3
    assert len(read_csv(tmp_path / 'out' / 'pose.csv')) == 300
    assert len(read_csv(tmp_path / 'out' / 'cam.csv')) == 29


def test_info_reports_damage_and_what_to_do(tmp_path, run):
    bag = mixed_bag(tmp_path / 'b_0.db3')
    assert 'damaged' not in run('info', bag)[1]
    with open(bag, 'r+b') as f:
        f.truncate(bag.stat().st_size // 2)
    code, text = run('info', bag)
    assert code == 3 and 'damaged' in text and 'recover' in text


def test_healthy_bag_is_not_rewritten(tmp_path, run):
    bag = pose_bag(tmp_path / 'b_0.db3')
    code, text = run('recover', bag, '-o', tmp_path / 'out')
    assert code == 0 and 'healthy' in text and not (tmp_path / 'out').exists()


def test_file_without_any_data_is_a_clear_error(tmp_path, run):
    bag = tmp_path / 'b_0.db3'
    bag.write_bytes(b'')
    code, text = run('recover', bag, '-o', tmp_path / 'out')
    assert code == 1 and 'empty' in text
    bag.write_bytes(b'\x17\x99' * 40000)
    code, text = run('recover', bag, '-o', tmp_path / 'out')
    assert code == 1 and 'nothing' in text.lower()
    assert not (tmp_path / 'out').exists()


def test_one_damaged_file_of_a_split_bag(tmp_path, run):
    d = tmp_path / 's'
    for k in range(3):
        make_db(d / ('s_%d.db3' % k), [('/pose', 'geometry_msgs/msg/PoseStamped')], [(0, T0 + k * 1000 + i, pose(k * 1000 + i)) for i in range(200)])
    patch(d / 's_1.db3', 0, bytes(100))
    code, text = run('recover', d, '-o', tmp_path / 'out')
    assert [len(rows(tmp_path / 'out' / ('s_%d.db3' % k))) for k in range(3)] == [200, 200, 200]
    assert (tmp_path / 'out' / 'metadata.yaml').exists()
    assert run('export', d, '-o', tmp_path / 'csv')[0] == 3
    assert len(read_csv(tmp_path / 'csv' / 'pose.csv')) == 600


# --- metadata.yaml ---

def load(path):
    return pytest.importorskip('yaml').safe_load(path.read_text())['rosbag2_bagfile_information']


def test_metadata_is_rebuilt_from_the_database(tmp_path, run):
    d = tmp_path / 'b'
    pose_bag(d / 'b_0.db3', count=20)
    make_db(d / 'b_1.db3', [('/chatter', 'std_msgs/msg/String')], [(0, T0 + 10**10, Cdr().string('x').done())])
    assert run('metadata', d)[0] == 0
    meta = load(d / 'metadata.yaml')
    assert meta['storage_identifier'] == 'sqlite3'
    assert meta['relative_file_paths'] == ['b_0.db3', 'b_1.db3']
    assert meta['message_count'] == 41
    assert meta['starting_time']['nanoseconds_since_epoch'] == T0
    assert meta['duration']['nanoseconds'] == 10**10
    assert {t['topic_metadata']['name']: t['message_count'] for t in meta['topics_with_message_count']} == {'/robot/pose': 20, '/chatter': 21}
    assert [f['message_count'] for f in meta['files']] == [40, 1]
    qos = pytest.importorskip('yaml').safe_load(meta['topics_with_message_count'][0]['topic_metadata']['offered_qos_profiles'])
    assert qos[0]['depth'] == 10 and qos[0]['durability'] == 2


def test_broken_metadata_is_kept_as_a_backup(tmp_path, run):
    d = tmp_path / 'b'
    pose_bag(d / 'b_0.db3')
    (d / 'metadata.yaml').write_text('rosbag2_bagfile_information:\n  version: 5\n  storage_ident')
    assert run('metadata', d)[0] == 0
    assert (d / 'metadata.yaml.bak').read_text().endswith('storage_ident')
    assert load(d / 'metadata.yaml')['message_count'] == 40


def test_correct_metadata_is_left_alone(tmp_path, run):
    d = tmp_path / 'b'
    pose_bag(d / 'b_0.db3')
    run('metadata', d)
    before = (d / 'metadata.yaml').stat().st_mtime_ns
    code, text = run('metadata', d)
    assert code == 0 and 'already correct' in text
    assert (d / 'metadata.yaml').stat().st_mtime_ns == before and not (d / 'metadata.yaml.bak').exists()


def test_metadata_that_disagrees_with_the_data_is_reported_by_info(tmp_path, run):
    d = tmp_path / 'b'
    pose_bag(d / 'b_0.db3')
    run('metadata', d)
    text = (d / 'metadata.yaml').read_text()
    (d / 'metadata.yaml').write_text(text.replace('message_count: 40', 'message_count: 0'))
    assert 'metadata' in run('info', d)[1]
    (d / 'metadata.yaml').unlink()
    assert 'metadata.yaml is missing' in run('info', d)[1]


def test_missing_split_file_is_reported(tmp_path, run):
    d = tmp_path / 'b'
    pose_bag(d / 'b_0.db3')
    pose_bag(d / 'b_1.db3')
    run('metadata', d)
    (d / 'b_1.db3').unlink()
    assert 'b_1.db3' in run('info', d)[1]


def test_a_cut_without_gaps_is_still_reported_as_a_loss(tmp_path, run):
    bag = make_db(tmp_path / 'b_0.db3', [('/n', 'std_msgs/msg/Int32')], [(0, T0 + i, Cdr().i32(i).done()) for i in range(5000)])
    size = bag.stat().st_size
    with open(bag, 'r+b') as f:
        f.truncate(size // 2 + 77)
    assert 'cut off' in run('info', bag)[1]
    code, text = run('recover', bag, '-o', tmp_path / 'out')
    assert code == 3
    assert 'the end of the file is missing' in text
    assert json.loads((tmp_path / 'out' / 'recovery_report.json').read_text())['files'][0]['cut_bytes'] > size * 0.4


def lost_table_types(tmp_path, run, messages):
    """The types that are recognized when the topic table is gone: {topic id: type}"""
    topics = [('/t%d' % i, 'x/msg/T%d' % i) for i in range(1 + max(m[0] for m in messages))]
    bag = make_db(tmp_path / 'b_0.db3', topics, messages)
    patch(bag, (root_page(bag, 'topics') - 1) * PAGE, bytes(PAGE))
    run('recover', bag, '-o', tmp_path / 'out')
    return {i: t for i, (_, t) in topic_names(tmp_path / 'out' / 'b_0.db3').items()}


def test_common_types_are_recognized_from_the_data(tmp_path, run):
    rng, msgs = random.Random(3), []
    nan, old = float('nan'), T0 - 9 * 365 * 86400 * 10**9
    for i in range(40):
        t = T0 + i * 10**8
        msgs.append((0, t, Cdr().f64(0.5 + i / 100, 0, 0, 0, 0, math.sin(i / 9)).done()))
        msgs.append((1, t, Cdr().header(t, 'gps').i8(-1).u16(1).f64(nan, nan, nan).f64(1e16, 0, 0, 0, 1e16, 0, 0, 0, 4e16).u8(0).done()))
        msgs.append((2, t, Cdr().header(old + i * 10**8, 'world').f64(i * 0.1, 2 - i * 0.05, 0.3).f64(0, 0, math.sin(i / 40), math.cos(i / 40)).done()))
        msgs.append((3, t, Cdr().header(t, 'imu').f64(0, 0, 0, 1).f64(*[0.0] * 9).f64(*[rng.gauss(0, 0.02) for _ in range(3)])
                     .f64(*[0.0] * 9).f64(rng.gauss(0, 0.1), rng.gauss(0, 0.1), 9.81).f64(*[0.0] * 9).done()))
        msgs.append((4, t, Cdr().string('driving, step %d' % i).done()))
    assert lost_table_types(tmp_path, run, msgs) == {
        1: 'geometry_msgs/msg/Twist', 2: 'sensor_msgs/msg/NavSatFix', 3: 'geometry_msgs/msg/PoseStamped', 4: 'sensor_msgs/msg/Imu',
        5: 'std_msgs/msg/String'}


def test_metadata_of_old_bags_lets_ros_find_the_files(tmp_path, run):
    """Up to version 3, ROS takes the file paths relative to the folder above the bag, so a renamed folder breaks the bag."""
    bag = pose_bag(tmp_path / 'old' / 'old_0.db3', schema=1)
    assert run('metadata', bag.parent)[0] == 0
    text = (bag.parent / 'metadata.yaml').read_text()
    assert 'version: 4' in text and '- old_0.db3' in text and 'offered_qos_profiles: ""' in text


def test_garbage_in_a_time_stamp_does_not_stretch_the_recording(tmp_path, run):
    start = 5 * 10**9  # the clock of the robot was wrong at first: this jump is real and has to stay
    times = [start + i * 10**8 for i in range(50)] + [T0 + i * 10**8 for i in range(250)]
    messages = [(0, t, Cdr().i32(i).done()) for i, t in enumerate(times)]
    for i, wrong in ((100, -4943835648819816520), (150, T0 - 4890 * 10**9), (151, T0 + 7 * 10**17), (299, 2**62)):
        messages[i] = (0, wrong, messages[i][2])
    bag = make_db(tmp_path / 'b_0.db3', [('/n', 'std_msgs/msg/Int32')], messages)
    patch(bag, 0, bytes(100))
    code, text = run('recover', bag, '-o', tmp_path / 'out')
    got = rows(tmp_path / 'out' / 'b_0.db3')
    assert code == 3 and '4 messages could not be recovered' in text
    assert {i + 1: t for i, t in enumerate(times) if i not in (100, 150, 151, 299)} == {i: r[1] for i, r in got.items()}


def test_damaged_qos_text_is_not_passed_on(tmp_path, run):
    bag = pose_bag(tmp_path / 'b_0.db3')
    raw = bag.read_bytes()
    at = raw.index(b'conventions: false')
    patch(bag, at, b'conventions: falsm')
    patch(bag, 0, bytes(100))
    assert run('recover', bag, '-o', tmp_path / 'out')[0] == 0
    text = (tmp_path / 'out' / 'metadata.yaml').read_text()
    assert 'falsm' not in text and 'conventions: false' in text, 'the other topic keeps its settings'


@pytest.mark.parametrize('change', [
    "UPDATE messages SET timestamp=x'00ff' WHERE id=7", 'UPDATE messages SET timestamp=-5 WHERE id=7',
    "UPDATE messages SET topic_id=x'01' WHERE id=7", "UPDATE topics SET type=x'ff00' WHERE id=2"])
def test_values_of_the_wrong_kind_count_as_damage(tmp_path, run, change):
    bag = pose_bag(tmp_path / 'b_0.db3')
    db = sqlite3.connect(str(bag))
    db.execute(change)
    db.commit()
    db.close()
    assert 'damaged' in run('info', bag)[1]
    assert run('export', bag, '-o', tmp_path / 'csv')[0] == 3
    assert run('recover', bag, '-o', tmp_path / 'out')[0] in (0, 3)
    assert run('info', tmp_path / 'out')[0] == 0


def test_export_says_so_when_nothing_is_left(tmp_path, run):
    bag = pose_bag(tmp_path / 'b_0.db3')
    with open(bag, 'r+b') as f:
        f.truncate(PAGE + 10)
    code, text = run('export', bag, '-o', tmp_path / 'out')
    assert code == 1 and 'nothing left to recover' in text
    assert not (tmp_path / 'out').exists()


def test_the_bag_stays_usable_after_writing_a_repaired_copy(tmp_path, ros2bag2csv):
    bag = pose_bag(tmp_path / 'b_0.db3', 400)
    raw = bag.read_bytes()
    bag.write_bytes(bytes(100) + raw[100:])
    with ros2bag2csv.Bag(bag) as b:
        ros2bag2csv.recover_bag(b, tmp_path / 'fixed')
        report = ros2bag2csv.export(b, ros2bag2csv.Options(tmp_path / 'csv'))
    assert [t['exported'] for t in report['topics']] == [400, 400]


def test_progress_can_be_watched_and_stopped(tmp_path, ros2bag2csv, monkeypatch):
    class Stop(Exception):
        pass
    seen = []

    def watch(label, done, total, unit):
        seen.append((label, total, unit))
        if label == 'Exporting':
            raise Stop
    monkeypatch.setattr(ros2bag2csv.Progress, 'watch', staticmethod(watch))
    monkeypatch.setattr(ros2bag2csv.Progress, 'pause', 0)
    with ros2bag2csv.Bag(pose_bag(tmp_path / 'b_0.db3', 400)) as b, pytest.raises(Stop):
        ros2bag2csv.export(b, ros2bag2csv.Options(tmp_path / 'csv'))
    assert ('Reading layouts', 2, 'topics') in seen and ('Exporting', 800, 'messages') in seen
    assert not list((tmp_path / 'csv').glob('*.csv'))


def test_rebuilding_metadata_says_what_it_wrote(tmp_path, ros2bag2csv):
    pose_bag(tmp_path / 'run' / 'b_0.db3')
    target = tmp_path / 'run' / 'metadata.yaml'
    with ros2bag2csv.Bag(tmp_path / 'run') as b:
        assert ros2bag2csv.rebuild_metadata(b) == (target, None)
    with ros2bag2csv.Bag(tmp_path / 'run') as b:
        assert ros2bag2csv.rebuild_metadata(b) is None
