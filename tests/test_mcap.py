"""Reading, repairing and copying .mcap bags."""
import contextlib
import json
import os
import random
import struct

import pytest
from bagkit import (MAGIC, T0, Cdr, imu_like, make_db, make_mcap, pose, pose_bag, pose_mcap, random_bytes, read_csv, read_jsonl, read_mcap,
                    record, records, text)

WHEEL = ('my_robot_msgs/msg/WheelState', 'ros2msg',
         'std_msgs/Header header\nfloat64 speed\nfloat64 gravity\nuint8 mode\nfloat32 volt\nint32 ticks\nstring state\n'
         '================================================================================\nMSG: std_msgs/Header\n'
         'builtin_interfaces/Time stamp\nstring frame_id\n'
         '================================================================================\nMSG: builtin_interfaces/Time\nint32 sec\nuint32 nanosec\n')
POSE, IMAGE, STRING = 'geometry_msgs/msg/PoseStamped', 'sensor_msgs/msg/Image', 'std_msgs/msg/String'
SHAPES = [{}, {'chunk': 0}, {'chunk': 0, 'index': False}, {'index': False}, {'crc': True}, {'compression': 'zstd'}, {'compression': 'zstd', 'index': False, 'crc': True},
          {'compression': 'lz4'}]


def need(how):
    if how:
        pytest.importorskip({'zstd': 'compression.zstd', 'lz4': 'lz4.frame'}[how])


def exported(folder):
    """Every file of an export with its content. Of the report, only what does not depend on the place and the time."""
    files = {p.relative_to(folder).as_posix(): p.read_bytes() for p in folder.rglob('*') if p.is_file()}
    report = json.loads(files.pop('export_report.json'))
    return files, report['topics'], report['repaired'], report['start_ns'], report['end_ns']


# ---------------------------------------------------------------------------------------------
# Reading
# ---------------------------------------------------------------------------------------------

@pytest.mark.parametrize('shape', SHAPES, ids=str)
def test_an_mcap_bag_gives_the_same_export_as_a_db3_bag(tmp_path, run, shape):
    need(shape.get('compression'))
    topics = [('/pose', POSE), ('/wheel', WHEEL[0]), ('/cam', IMAGE), ('/silent', STRING)]
    messages = []
    for i in range(60):
        messages += [(0, T0 + i * 10**7, pose(i)), (1, T0 + i * 10**7 + 3, imu_like(i))]
        if i % 10 == 0:
            messages.append((2, T0 + i * 10**7 + 5, Cdr().header(T0, 'cam').u32(20, 30).string('mono8').u8(0).u32(30).u32(600).raw(bytes(range(200)) * 3).done()))
    messages[7], messages[8] = messages[8], messages[7]  # recorded out of order
    make_db(tmp_path / 'a' / 'a_0.db3', topics, messages, schema=4, definitions=[WHEEL], distro='jazzy')
    make_mcap(tmp_path / 'b' / 'b_0.mcap', topics, messages, definitions=[WHEEL], **shape)
    for name in 'a', 'b':
        code, said = run('export', tmp_path / name, '-o', tmp_path / (name + '_out'), '-f', 'both')
        assert code == 0, said
    a, b = exported(tmp_path / 'a_out'), exported(tmp_path / 'b_out')
    b[1].append({'topic': '/silent', 'type': STRING, 'messages': 0, 'exported': 0, 'undecoded': 0, 'files': [], 'binary_files': 0,
                 'layout_source': 'no messages', 'note': ''})  # the test bag declares a topic with its first message
    assert a == b


def test_info_describes_an_mcap_bag(tmp_path, run):
    bag = pose_mcap(tmp_path / 'b' / 'b_0.mcap', count=30)
    code, said = run('info', bag, '--check')
    assert code == 0 and 'healthy' in said and '60 messages' in said and 'ROS 2 jazzy' in said
    assert '/robot/pose' in said and POSE in said and 'built-in' in said


def test_the_recording_is_left_byte_identical(tmp_path, run):
    bag = pose_mcap(tmp_path / 'b' / 'b_0.mcap', end=False, count=100)
    before = bag.read_bytes()
    assert run('export', bag, '-o', tmp_path / 'out')[0] == 3
    assert run('recover', bag, '-o', tmp_path / 'fixed')[0] == 3
    assert bag.read_bytes() == before and [p.name for p in bag.parent.iterdir()] == [bag.name]


def test_definitions_in_the_file_decode_a_custom_type(tmp_path, run):
    bag = make_mcap(tmp_path / 'b_0.mcap', [('/wheel', WHEEL[0])], [(0, T0 + i, imu_like(i)) for i in range(5)], definitions=[WHEEL])
    assert run('export', bag, '-o', tmp_path / 'out')[0] == 0
    assert [r['ticks'] for r in read_csv(tmp_path / 'out' / 'wheel.csv')] == ['-100', '-96', '-92', '-88', '-84']


def test_idl_definitions_in_the_file_decode(tmp_path, run):
    idl = ('=' * 80 + '\nIDL: my_msgs/msg/Pair\nmodule my_msgs {\n  module msg {\n    struct Pair {\n      double left;\n      double right;\n    };\n  };\n};\n')
    bag = make_mcap(tmp_path / 'b_0.mcap', [('/pair', 'my_msgs/msg/Pair')], [(0, T0 + i, Cdr().f64(i, -i).done()) for i in range(5)],
                    definitions=[('my_msgs/msg/Pair', 'ros2idl', idl)])
    assert run('export', bag, '-o', tmp_path / 'out')[0] == 0
    assert read_csv(tmp_path / 'out' / 'pair.csv')[3]['right'] == '-3.0'


def two_channels(path, **kw):
    """Two publishers with different quality of service give two channels for one topic."""
    return make_mcap(path, [('/chatter', STRING), ('/chatter', STRING, '[]')],
                     [(i % 2, T0 + i * 10**8, Cdr().string('n%d' % i).done()) for i in range(40)], **kw)


@pytest.mark.parametrize('shape', [{}, {'chunk': 0}, {'end': False, 'chunk': 100}])
def test_two_channels_of_one_topic_become_one_topic(tmp_path, run, ros2bag2csv, shape):
    bag = two_channels(tmp_path / 'b_0.mcap', **shape)
    run('export', bag, '-o', tmp_path / 'out')
    got = [r['data'] for r in read_csv(tmp_path / 'out' / 'chatter.csv')]
    assert got == ['n%d' % i for i in range(len(got))] and len(got) >= 36
    with ros2bag2csv.Bag(bag) as opened:
        assert [t.count for t in opened.topics.values()] == [len(got)]


def split_names(style):
    return ['run_0.mcap', 'run_1.mcap', 'run_2.mcap'] if style == 'old' else ['%d_run_2026_12_24-15_1%d_58.mcap' % (i, i) for i in range(3)]


@pytest.mark.parametrize('style', ['old', 'new'])
def test_a_split_recording_is_read_as_one(tmp_path, run, ros2bag2csv, style):
    names = split_names(style)
    for part, name in enumerate(names):
        make_mcap(tmp_path / 'run' / name, [('/pose', POSE)], [(0, T0 + i * 10**7, pose(i)) for i in range(part * 10, part * 10 + 10)])
    assert run('export', tmp_path / 'run', '-o', tmp_path / 'out')[0] == 0
    assert [float(r['pose.position.x']) for r in read_csv(tmp_path / 'out' / 'pose.csv')] == list(range(30))
    assert ros2bag2csv.one_recording(names)


def test_files_that_only_look_alike_are_not_one_recording(ros2bag2csv):
    assert not ros2bag2csv.one_recording(['0_run_2026_12_24-15_10_58.mcap', '0_test_2026_12_24-15_11_58.mcap'])
    assert not ros2bag2csv.one_recording(['run.mcap', 'other.mcap'])
    assert ros2bag2csv.one_recording(['run_0.db3', 'run_1.db3.zstd'])


def test_other_encodings_are_left_out_and_named(tmp_path, run):
    bag = make_mcap(tmp_path / 'b_0.mcap', [('/pose', POSE), ('/status', 'Status')],
                    [m for i in range(10) for m in ((0, T0 + i, pose(i)), (1, T0 + i, b'{"ok": true}'))], encodings={1: 'json'})
    code, said = run('info', bag)
    assert '/status (json)' in said and '10 messages' in said and code == 0
    code, said = run('export', bag, '-o', tmp_path / 'out')
    assert code == 3 and '/status (json)' in said
    assert len(read_csv(tmp_path / 'out' / 'pose.csv')) == 10 and not (tmp_path / 'out' / 'status.csv').exists()
    assert json.loads((tmp_path / 'out' / 'export_report.json').read_text())['left_out'] == [{'topic': '/status', 'encoding': 'json'}]


def test_leaving_the_other_encodings_out_on_purpose_is_complete(tmp_path, run):
    bag = make_mcap(tmp_path / 'b_0.mcap', [('/pose', POSE), ('/status', 'Status')], [(0, T0, pose(0)), (1, T0, b'{}')], encodings={1: 'json'})
    assert run('export', bag, '-t', '/pose', '-o', tmp_path / 'out')[0] == 0


def test_a_file_without_ros_2_data_is_refused(tmp_path, run):
    bag = make_mcap(tmp_path / 'b_0.mcap', [('/status', 'Status')], [(0, T0, b'{}')], encodings={0: 'protobuf'})
    code, said = run('info', bag)
    assert code == 1 and 'protobuf' in said and 'ROS 2' in said


def test_a_folder_with_both_kinds_needs_metadata(tmp_path, run):
    pose_bag(tmp_path / 'b' / 'b_0.db3', count=3)
    pose_mcap(tmp_path / 'b' / 'b_0.mcap', count=5)
    code, said = run('info', tmp_path / 'b')
    assert code == 1 and 'b_0.db3' in said and 'b_0.mcap' in said
    for name, count in ('b_0.db3', 6), ('b_0.mcap', 10):
        (tmp_path / 'b' / 'metadata.yaml').write_text('rosbag2_bagfile_information:\n  relative_file_paths:\n    - %s\n  message_count: %d\n' % (name, count))
        assert '%d messages' % count in run('info', tmp_path / 'b')[1]


def test_a_compressed_file_is_read(tmp_path, run):
    zstd = pytest.importorskip('compression.zstd')
    bag = pose_mcap(tmp_path / 'b' / 'b_0.mcap')
    packed = bag.with_name('b_0.mcap.zstd')
    packed.write_bytes(zstd.compress(bag.read_bytes()))
    bag.unlink()
    assert run('export', packed.parent, '-o', tmp_path / 'out')[0] == 0
    assert len(read_csv(tmp_path / 'out' / 'robot__pose.csv')) == 20
    code, said = run('recover', packed, '-o', tmp_path / 'copy', '--force')
    assert code == 0 and len(read_mcap(tmp_path / 'copy' / 'b_0.mcap')) == 40, said


def test_a_missing_lz4_says_what_to_install(tmp_path, run, ros2bag2csv, monkeypatch):
    need('lz4')
    bag = pose_mcap(tmp_path / 'b_0.mcap', compression='lz4')
    monkeypatch.setattr(ros2bag2csv.Lz4, 'modules', ())
    monkeypatch.setattr(ros2bag2csv.Lz4, 'program', 'no-such-program')
    monkeypatch.setattr(ros2bag2csv.Lz4, '_open', None)
    code, said = run('export', bag, '-o', tmp_path / 'out')
    assert code == 1 and 'pip install lz4' in said


def test_the_programs_unpack_as_well_as_the_modules(tmp_path, ros2bag2csv, monkeypatch):
    zstd = pytest.importorskip('compression.zstd')
    if not ros2bag2csv.shutil.which('zstd'):
        pytest.skip('needs the zstd program')
    monkeypatch.setattr(ros2bag2csv.Zstd, 'modules', ())
    monkeypatch.setattr(ros2bag2csv.Zstd, '_open', None)
    raw = random_bytes(random.Random(1), 300_000)
    packed = zstd.compress(raw)
    assert ros2bag2csv.Zstd.partly(packed) == (raw, None)
    part, problem = ros2bag2csv.Zstd.partly(packed[:len(packed) // 2])
    assert problem and raw.startswith(part)


def test_an_unknown_compression_is_named(tmp_path, run):
    bag = pose_mcap(tmp_path / 'b_0.mcap')
    data = bytearray(bag.read_bytes())
    # chunks that name a compression nobody knows, with everything else in order
    out, moved = bytearray(MAGIC), records(bytes(data), 8, len(data) - 8)
    for op, pos, at, stop in moved:
        if op == 6:
            out += record(6, bytes(data[at:at + 28]) + text('brotli') + bytes(data[at + 32:stop]))
        elif op in (1, 12):
            out += data[pos:stop]
    bag.write_bytes(out + record(15, bytes(4)) + record(2, bytes(20)) + MAGIC)
    code, said = run('info', bag)
    assert code == 1 and 'brotli' in said


# ---------------------------------------------------------------------------------------------
# Damage
# ---------------------------------------------------------------------------------------------

def mixed(path, count=300, **kw):
    """Small messages, plus every 10th message an image that is larger than a chunk."""
    messages = []
    for i in range(count):
        messages.append((0, T0 + i * 10**7, pose(i)))
        if i % 10 == 0:
            pixels = bytes((i + k) % 251 + 1 for k in range(5000))
            messages.append((1, T0 + i * 10**7 + 1, Cdr().header(T0, 'cam').u32(50, 100).string('mono8').u8(0).u32(100).u32(5000).raw(pixels).done()))
    return make_mcap(path, [('/pose', POSE), ('/cam', IMAGE)], messages, **kw)


def chunks(path):
    return [r for r in records(path.read_bytes(), 8, path.stat().st_size - 8) if r[0] == 6]


def patch(path, offset, data):
    with open(path, 'r+b') as f:
        f.seek(offset)
        f.write(data)


def message_ends(path):
    """For every message, in file order, where it ends in the file. In a compressed chunk that is the end of the chunk."""
    data, ends = path.read_bytes(), []
    for op, pos, at, stop in records(data, 8, len(data) - 8):
        if op == 15:
            return ends
        if op == 5:
            ends.append(stop)
        elif op == 6:
            size = struct.unpack_from('<I', data, at + 28)[0]
            if size:
                how = data[at + 32:at + 32 + size].decode()
                raw = {'zstd': 'compression.zstd', 'lz4': 'lz4.frame'}[how]
                raw = __import__(raw, fromlist=['x']).decompress(data[at + 40 + size:stop])
                ends += [stop] * sum(r[0] == 5 for r in records(raw))
            else:
                ends += [r[3] for r in records(data, at + 40, stop) if r[0] == 5]


def recovered(run, bag, out, original, at_least, codes=(3,)):
    """Recovers the bag. Everything that comes back must be exactly what was recorded, in the same order."""
    before = bag.read_bytes()
    code, said = run('recover', bag, '-o', out)
    assert code in codes, said
    assert bag.read_bytes() == before, 'the damaged original must stay as it is'
    got = read_mcap(out / bag.name)
    left = iter(original)
    assert all(m in left for m in got), 'nothing invented, nothing moved'
    assert len(got) >= at_least, said
    code, again = run('info', out, '--check')
    assert code == 0 and 'healthy' in again and 'metadata.yaml' not in again, again
    return got, said


@pytest.mark.parametrize('shape', [{}, {'chunk': 0}, {'compression': 'zstd'}, {'compression': 'lz4'}], ids=str)
def test_a_file_cut_off_anywhere_gives_every_complete_message(tmp_path, run, shape):
    need(shape.get('compression'))
    bag = mixed(tmp_path / 'b' / 'b_0.mcap', **shape)
    original, whole, ends = read_mcap(bag), bag.read_bytes(), message_ends(bag)
    data_ends = next(r[1] for r in records(whole, 8, len(whole) - 8) if r[0] == 15)
    for n, share in enumerate((0.2, 0.55, 0.83, 0.999)):
        cut = int(data_ends * share)
        bag.write_bytes(whole[:cut])
        got, said = recovered(run, bag, tmp_path / ('out%d' % n), original, sum(end <= cut for end in ends))
        assert got == original[:len(got)], 'no holes before the cut'
        assert 'not known' in said


def test_a_crashed_recording_says_that_the_end_was_never_saved(tmp_path, run):
    bag = mixed(tmp_path / 'b' / 'b_0.mcap', end=False)
    saved = sum(r[0] == 5 for r in (x for op, pos, at, stop in records(bag.read_bytes(), 8) if op == 6
                                    for x in records(bag.read_bytes(), at + 28 + 4 + 8, stop)))
    code, said = run('info', bag)
    assert code == 3 and 'the end of the file is missing' in said
    code, said = run('export', bag, '-o', tmp_path / 'out')
    assert code == 3 and 'not known' in said
    assert sum(t['exported'] for t in json.loads((tmp_path / 'out' / 'export_report.json').read_text())['topics']) == saved


@pytest.mark.parametrize('content', [b'', MAGIC, 'started'], ids=['empty', 'only the magic', 'no chunk finished'])
def test_a_recording_that_never_saved_a_message_is_explained(tmp_path, run, content):
    bag = mixed(tmp_path / 'b_0.mcap', count=5, chunk=10**6, end=False)
    if content != 'started':
        bag.write_bytes(content)
    for command in ('export', 'recover'):
        code, said = run(command, bag, '-o', tmp_path / command)
        assert code == 1 and ('before' in said or 'empty' in said) and 'Traceback' not in said


def test_an_empty_last_file_does_not_stop_the_others(tmp_path, run):
    for part in range(2):
        make_mcap(tmp_path / 'run' / ('run_%d.mcap' % part), [('/pose', POSE)], [(0, T0 + i * 10**7, pose(i)) for i in range(part * 10, part * 10 + 10)])
    for last in (b'', 'started'):
        if last:
            mixed(tmp_path / 'run' / 'run_2.mcap', count=5, chunk=10**6, end=False)
        else:
            (tmp_path / 'run' / 'run_2.mcap').write_bytes(last)
        out = tmp_path / ('out%d' % len(last))
        assert run('export', tmp_path / 'run', '-o', out)[0] == 3
        assert len(read_csv(out / 'pose.csv')) == 20
    code, said = run('recover', tmp_path / 'run', '-o', tmp_path / 'fixed')
    assert code == 3 and run('info', tmp_path / 'fixed')[0] == 0, said


@pytest.mark.parametrize('which', [0, 5, -1], ids=['first', 'middle', 'last'])
@pytest.mark.parametrize('junk', ['zeros', 'random'])
@pytest.mark.parametrize('compression', ['', 'zstd'])
def test_a_damaged_chunk_loses_only_its_own_messages(tmp_path, run, which, junk, compression):
    need(compression)
    bag = make_mcap(tmp_path / 'b' / 'b_0.mcap', [('/pose', POSE)], [(0, T0 + i * 10**7, pose(i)) for i in range(300)], compression=compression, chunk=3000)
    original = read_mcap(bag)
    _, pos, _, stop = chunks(bag)[which]
    size = (stop - pos) // 3
    patch(bag, pos + size, bytes(size) if junk == 'zeros' else random_bytes(random.Random(which), size))
    code, said = run('info', bag, '--check')
    assert code == 3 and 'damaged' in said
    code, said = run('recover', bag, '-o', tmp_path / 'out')
    assert code == 3
    got = {(m[0], m[3]): m[4] for m in read_mcap(tmp_path / 'out' / bag.name)}
    wanted = {(m[0], m[3]): m[4] for m in original}
    assert set(got) <= set(wanted) and len(got) >= len(wanted) - 45
    # what lies inside the bytes of one message cannot be recognized without a checksum, everything around it can
    assert sum(got[k] != wanted[k] for k in got) <= (3 if not compression else 45)
    assert '%d message' % (len(wanted) - len(got)) in said or len(wanted) == len(got)


def test_a_garbage_chunk_length_does_not_swallow_the_rest(tmp_path, run):
    for n, compression in enumerate(['', 'zstd']):
        need(compression)
        bag = mixed(tmp_path / str(n) / 'b_0.mcap', compression=compression)
        original = read_mcap(bag)
        patch(bag, chunks(bag)[4][1] + 1, struct.pack('<Q', 10**7))
        recovered(run, bag, tmp_path / ('out%d' % n), original, len(original) - (45 if compression else 0), codes=(3,) if compression else (0,))


def test_a_wiped_start_of_the_file(tmp_path, run):
    bag = mixed(tmp_path / 'b' / 'b_0.mcap')
    original = read_mcap(bag)
    patch(bag, 0, bytes(100))
    code, said = run('info', bag)
    assert code == 3 and 'start of the file' in said
    recovered(run, bag, tmp_path / 'out', original, len(original))


def test_a_wrong_checksum_is_reported(tmp_path, run):
    bag = make_mcap(tmp_path / 'b' / 'b_0.mcap', [('/pose', POSE)], [(0, T0 + i * 10**7, pose(i)) for i in range(100)], crc=True)
    first = records(bag.read_bytes(), chunks(bag)[2][2] + 28 + 4 + 8, chunks(bag)[2][3])[0]
    patch(bag, first[3] - 20, b'\x55')  # one byte inside the data of one message
    code, said = run('info', bag, '--check')
    assert code == 3 and 'checksum' in said
    code, said = run('export', bag, '-o', tmp_path / 'csv')
    assert code == 3 and 'may be wrong' in said and 'Exported 100 messages' in said
    code, said = run('recover', bag, '-o', tmp_path / 'out')
    assert code == 3 and 'checksum' in said and 'may be wrong' in said
    assert len(read_mcap(tmp_path / 'out' / bag.name)) == 100


def test_a_damaged_index_does_not_matter(tmp_path, run):
    whole = mixed(tmp_path / 'b' / 'b_0.mcap').read_bytes()
    bag = tmp_path / 'b' / 'b_0.mcap'
    original = read_mcap(bag)
    top = records(whole, 8, len(whole) - 8)
    message_index = [r for r in top if r[0] == 7][3]
    summary = next(r for r in top if r[0] == 8)
    for n, (at, junk) in enumerate([(message_index[2] + 12, b'\xff' * 30), (message_index[2] + 14, b'\7'), (summary[2] + 16, b'\7\7'), (len(whole) - 40, bytes(20))]):
        bag.write_bytes(whole)
        patch(bag, at, junk)
        recovered(run, bag, tmp_path / ('out%d' % n), original, len(original), codes=(0, 3))
        assert run('export', bag, '-o', tmp_path / ('csv%d' % n))[0] == 3
        assert len(read_csv(tmp_path / ('csv%d' % n) / 'pose.csv')) == 300


def test_damage_that_only_shows_while_reading_is_repaired_too(tmp_path, run):
    need('zstd')
    bag = mixed(tmp_path / 'b' / 'b_0.mcap', compression='zstd')
    patch(bag, chunks(bag)[8][1] + 100, bytes(60))
    code, said = run('export', bag, '-o', tmp_path / 'out')
    assert code == 3 and ('could not be recovered' in said or 'may be wrong' in said)
    assert len(read_csv(tmp_path / 'out' / 'pose.csv')) >= 250


def lost_names(path):
    """A crashed recording whose first chunk, the only place with the names, is gone."""
    messages = [m for i in range(200) for m in ((0, T0 + i * 10**7, pose(i)), (1, T0 + i * 10**7 + 5, Cdr().string('hello %d' % i).done()))]
    bag = make_mcap(path, [('/robot/pose', POSE), ('/chatter', STRING)], messages)
    original, first = read_mcap(bag), chunks(bag)[0]
    data = bag.read_bytes()
    end = next(r[1] for r in records(data, 8, len(data) - 8) if r[0] == 15)
    bag.write_bytes(data[:first[1]] + bytes(first[3] - first[1]) + data[first[3]:end - 700])
    return bag, original


def test_lost_topic_names_come_from_metadata_yaml(tmp_path, run):
    bag, original = lost_names(tmp_path / 'b' / 'b_0.mcap')
    entry = ('    - topic_metadata:\n        name: %s\n        type: %s\n        serialization_format: cdr\n        offered_qos_profiles: ""\n      message_count: 200\n')
    (bag.parent / 'metadata.yaml').write_text(
        'rosbag2_bagfile_information:\n  version: 9\n  storage_identifier: mcap\n  message_count: 400\n  topics_with_message_count:\n'
        + entry % ('/robot/pose', POSE) + entry % ('/chatter', STRING) + '  relative_file_paths:\n    - b_0.mcap\n')
    assert run('recover', bag.parent, '-o', tmp_path / 'out')[0] == 3
    got = read_mcap(tmp_path / 'out' / 'b_0.mcap')
    assert len(got) > 350 and all(m in original for m in got)


def test_lost_topic_names_without_metadata_give_types_and_placeholders(tmp_path, run):
    bag, original = lost_names(tmp_path / 'b' / 'b_0.mcap')
    code, said = run('recover', bag, '-o', tmp_path / 'out')
    assert code == 3 and 'name of a topic was lost' in said
    got = read_mcap(tmp_path / 'out' / 'b_0.mcap')
    assert {m[1] for m in got} == {POSE, STRING} and all(m[0].startswith('/unknown_topic_') for m in got)
    assert {m[3:] for m in got} <= {m[3:] for m in original}
    assert run('export', tmp_path / 'out', '-o', tmp_path / 'csv')[0] == 0


@pytest.mark.parametrize('chunk', [0, 5000])
def test_message_data_that_looks_like_records_is_not_taken_for_some(tmp_path, run, chunk):
    """Zeros and small numbers in the data, and even a whole .mcap file inside of a message."""
    inside = pose_mcap(tmp_path / 'small.mcap', count=2).read_bytes()
    blobs = [bytes(4000), struct.pack('<1000I', *(i % 6 for i in range(1000))), struct.pack('<500Q', *(5 for _ in range(500))), b'\5' + bytes(8) * 300]
    messages = [(0, T0 + i * 10**7, Cdr().u32(0, 0).u32(len(blobs[i % 4])).raw(blobs[i % 4]).done()) for i in range(40)]
    bag = make_mcap(tmp_path / 'b' / 'b_0.mcap', [('/blob', 'std_msgs/msg/UInt8MultiArray')], messages, chunk=chunk)
    original, whole = read_mcap(bag), bag.read_bytes()
    rng = random.Random(7)
    for n in range(6):
        damaged = bytearray(whole[:int(len(whole) * 0.8)])
        at = rng.randrange(1000, len(damaged) - 3000)
        damaged[at:at + 1500] = bytes(1500) if n % 2 else random_bytes(rng, 1500)
        bag.write_bytes(damaged)
        assert run('recover', bag, '-o', tmp_path / ('out%d' % n))[0] == 3
        got = read_mcap(tmp_path / ('out%d' % n) / bag.name)
        assert len(got) >= 25 and {m[3] for m in got} <= {m[3] for m in original}
        assert sum(m not in original for m in got) <= 2
    make_mcap(bag, [('/blob', 'std_msgs/msg/UInt8MultiArray')], [(0, T0, Cdr().u32(0, 0).u32(len(inside)).raw(inside).done())] * 5, chunk=chunk)
    original = read_mcap(bag)
    bag.write_bytes(bag.read_bytes()[:-60])
    assert run('recover', bag, '-o', tmp_path / 'nested')[0] == 0 and read_mcap(tmp_path / 'nested' / bag.name) == original


def test_garbage_in_a_time_does_not_stretch_the_recording(tmp_path, run):
    for n, chunk in enumerate((0, 2000)):
        bag = make_mcap(tmp_path / str(n) / 'b_0.mcap', [('/pose', POSE)], [(0, T0 + i * 10**7, pose(i)) for i in range(100)], chunk=chunk, index=False)
        data = bag.read_bytes()
        at = data.index(struct.pack('<Q', T0 + 50 * 10**7))
        patch(bag, at, struct.pack('<Q', T0 + 9 * 10**17))
        bag.write_bytes(bag.read_bytes()[:-30])
        run('recover', bag, '-o', tmp_path / ('out%d' % n))
        got = read_mcap(tmp_path / ('out%d' % n) / 'b_0.mcap')
        assert len(got) == 99 and max(m[3] for m in got) == T0 + 99 * 10**7


def test_random_damage_never_crashes_and_never_invents(tmp_path, run):
    whole = mixed(tmp_path / 'b' / 'b_0.mcap', count=120, chunk=3000).read_bytes()
    bag = tmp_path / 'b' / 'b_0.mcap'
    places = {(m[0], m[3]) for m in read_mcap(bag)}
    for seed in range(25):
        rng = random.Random(seed)
        data = bytearray(whole)
        for _ in range(rng.randint(1, 6)):
            at, size = rng.randrange(len(data)), rng.choice([1, 4, 40, 700])
            data[at:at + size] = rng.choice([bytes(size), random_bytes(rng, size), b''])
        bag.write_bytes(data)
        out = tmp_path / ('out%d' % seed)
        code, said = run('recover', bag, '-o', out)
        assert code in (0, 3), said
        if code == 3:
            got = read_mcap(out / bag.name)
            assert len(got) > 60, said
            known = [m for m in got if not m[0].startswith('/unknown')]
            assert sum((m[0], m[3]) not in places for m in known) <= 2


# ---------------------------------------------------------------------------------------------
# Writing: recover and metadata
# ---------------------------------------------------------------------------------------------

def test_sound_chunks_stay_as_they_are(tmp_path, run):
    need('zstd')
    bag = mixed(tmp_path / 'b' / 'b_0.mcap', compression='zstd', end=False)
    recorded = [bag.read_bytes()[r[1]:r[3]] for r in records(bag.read_bytes(), 8) if r[0] == 6]
    assert run('recover', bag, '-o', tmp_path / 'out')[0] == 3
    copy = tmp_path / 'out' / bag.name
    assert [copy.read_bytes()[r[1]:r[3]] for r in chunks(copy)] == recorded


def test_a_copy_keeps_topics_that_are_not_ros_2_data(tmp_path, run):
    extra = (record(9, struct.pack('<QQ', T0, T0) + text('notes.txt') + text('text/plain') + struct.pack('<Q', 5) + b'hello' + bytes(4))
             + record(12, text('robot') + struct.pack('<I', 18) + text('serial') + text('0042')))
    bag = make_mcap(tmp_path / 'b' / 'b_0.mcap', [('/pose', POSE), ('/status', 'Status')],
                    [m for i in range(50) for m in ((0, T0 + i, pose(i)), (1, T0 + i, b'{"n": %d}' % i))], encodings={1: 'json'}, extra=extra)
    original = read_mcap(bag)
    code, said = run('recover', bag, '-o', tmp_path / 'none')
    assert code == 0 and not (tmp_path / 'none').exists(), 'a healthy bag needs no copy'
    patch(bag, bag.stat().st_size - 8, bytes(8))
    code, said = run('info', bag)
    assert '1 attachment' in said
    assert run('recover', bag, '-o', tmp_path / 'out')[0] == 0  # only the end mark was missing
    assert read_mcap(tmp_path / 'out' / bag.name) == original
    copy = (tmp_path / 'out' / bag.name).read_bytes()
    kept = [copy[r[1]:r[3]] for r in records(copy, 8, len(copy) - 8) if r[0] in (9, 12)]
    assert extra in b''.join(kept) and sum(r[0] == 10 for r in records(copy, 8, len(copy) - 8)) == 1


def test_metadata_is_rebuilt_for_an_mcap_bag(tmp_path, run, ros2bag2csv):
    for version, wanted in (9, 9), (8, 8), (12, 9):
        bag = pose_mcap(tmp_path / str(version) / 'b_0.mcap', version=version)
        assert run('metadata', bag.parent)[0] == 0
        info = ros2bag2csv.read_metadata((bag.parent / 'metadata.yaml').read_text())
        assert info['version'] == wanted and info['storage_identifier'] == 'mcap' and info['message_count'] == 40
        assert info['relative_file_paths'] == ['b_0.mcap'] and info['ros_distro'] == 'jazzy'
        assert info['files'][0]['message_count'] == 40
        assert run('info', bag.parent)[1].count('metadata') == 0
        assert 'already correct' in run('metadata', bag.parent)[1]


def test_the_copy_describes_itself(tmp_path, run, ros2bag2csv):
    bag = mixed(tmp_path / 'b' / 'b_0.mcap', end=False)
    assert run('recover', bag, '-o', tmp_path / 'out')[0] == 3
    count = len(read_mcap(tmp_path / 'out' / bag.name))
    with ros2bag2csv.Bag(tmp_path / 'out' / bag.name) as copy:
        inside = ros2bag2csv.read_metadata(copy.files[0].metadata_text)
        assert copy.count == count == inside['message_count'] and inside['relative_file_paths'] == [bag.name] and copy.distro == 'jazzy'


def test_one_damaged_file_of_a_split_bag(tmp_path, run):
    for part in range(3):
        make_mcap(tmp_path / 'run' / ('run_%d.mcap' % part), [('/pose', POSE)], [(0, T0 + i * 10**7, pose(i)) for i in range(part * 50, part * 50 + 50)])
    healthy = (tmp_path / 'run' / 'run_0.mcap').read_bytes()
    middle = tmp_path / 'run' / 'run_1.mcap'
    middle.write_bytes(middle.read_bytes()[:3000])
    code, said = run('recover', tmp_path / 'run', '-o', tmp_path / 'out')
    assert code == 3 and (tmp_path / 'out' / 'run_0.mcap').read_bytes() == healthy, said
    assert run('export', tmp_path / 'out', '-o', tmp_path / 'csv')[0] == 0
    assert len(read_csv(tmp_path / 'csv' / 'pose.csv')) > 100


def test_jsonl_and_time_range(tmp_path, run):
    bag = pose_mcap(tmp_path / 'b_0.mcap', count=100)
    assert run('export', bag, '-t', '/chatter', '-f', 'jsonl', '--start', '0.2', '--end', '0.3', '-o', tmp_path / 'out')[0] == 0
    assert [r['msg']['data'] for r in read_jsonl(tmp_path / 'out' / 'chatter.jsonl')] == ['hello %d' % i for i in range(20, 30)]


def test_records_that_a_newer_version_may_add_are_ignored(tmp_path, run):
    """Private kinds of records, and fields at the end of known ones. The specification asks readers to ignore both."""
    bag = pose_mcap(tmp_path / 'b_0.mcap', chunk=0)
    data = bag.read_bytes()
    out = bytearray(MAGIC)
    for op, pos, at, stop in records(data, 8, len(data) - 8):
        if op == 15:
            break
        out += record(op, data[at:stop] + (b'new' if op in (1, 3, 4, 12) else b'')) + record(0x90, b'private')
    bag.write_bytes(out + record(15, bytes(4)) + record(2, bytes(20)) + MAGIC)
    code, said = run('info', bag, '--check')
    assert code == 0 and '40 messages' in said and 'ROS 2 jazzy' in said


@pytest.mark.parametrize('make, name, extra', [(make_db, 'b_0.db3', {'schema': 4}), (make_mcap, 'b_0.mcap', {})])
def test_an_empty_definition_means_that_there_is_none(tmp_path, ros2bag2csv, make, name, extra):
    """This is what rosbag2 writes for a type whose package is not installed where it records."""
    kind = 'my_robot_msgs/msg/WheelState'
    path = make(tmp_path / name, [('/wheel', kind)], [(0, T0 + i * 10**7, imu_like(i)) for i in range(50)], definitions=[(kind, '', '')], **extra)
    with contextlib.closing(ros2bag2csv.Bag(path)) as bag:
        topic = next(iter(bag.topics.values()))
        assert ros2bag2csv.resolve(bag, topic, ros2bag2csv.Library([], bag.definitions())).note == 'no definition of ' + kind


@pytest.mark.parametrize('end', [True, False])
def test_an_index_with_impossible_numbers_is_not_used(tmp_path, run, end):
    bag = pose_mcap(tmp_path / 'b_0.mcap', end=end)
    original, data = read_mcap(pose_mcap(tmp_path / 'whole.mcap')), bytearray(bag.read_bytes())
    _, _, at, _ = next(r for r in records(bytes(data), 8, len(data) - (8 if end else 0)) if r[0] == 7)
    data[at + 14:at + 22] = b'\xff' * 8  # where the first message is
    bag.write_bytes(data)
    code, said = run('recover', bag, '-o', tmp_path / 'out')
    assert code in (0, 3) and 'recovered' in said, said
    got = read_mcap(tmp_path / 'out' / 'b_0.mcap')
    assert got == original[:len(got)] and len(got) == (40 if end else 15)


def test_a_topic_without_a_type_gets_one_in_the_copy(tmp_path, run):
    """Schema 0 means that there is none. ROS 2 does not open a file with such a topic."""
    bag = pose_mcap(tmp_path / 'b_0.mcap')
    data = bytearray(bag.read_bytes())
    for _, pos, at, stop in [r for r in records(bytes(data), 8, len(data) - 8) if r[0] in (4, 6)]:
        for place in [at] if data[pos] == 4 else [r[2] for r in records(bytes(data), at + 40, stop) if r[0] == 4]:
            if data[place:place + 2] == b'\x02\0':
                data[place + 2:place + 4] = bytes(2)
    bag.write_bytes(data[:len(data) - 100])
    code, said = run('recover', bag, '-o', tmp_path / 'out')
    got = read_mcap(tmp_path / 'out' / 'b_0.mcap')
    assert len(got) == 40 and {m[:2] for m in got} == {('/robot/pose', POSE), ('/chatter', 'unknown_msgs/msg/Topic0')}, said


def test_messages_that_are_not_ros_2_data_are_counted_apart(tmp_path, run):
    bag = make_mcap(tmp_path / 'b_0.mcap', [('/pose', POSE), ('/status', 'Status')], [m for i in range(100) for m in ((0, T0 + i * 10**7, pose(i)), (1, T0 + i * 10**7 + 5, b'{}'))],
                    encodings={1: 'json'}, chunk=0)
    bag.write_bytes(bag.read_bytes()[:-1500])
    code, said = run('recover', bag, '-o', tmp_path / 'out')
    assert code == 3 and 'recovered 100 messages, and 100 that are not ROS 2 data.' in said and 'made no sense' not in said, said
    assert len(read_mcap(tmp_path / 'out' / 'b_0.mcap')) == 200


@pytest.mark.parametrize('make, name', [(make_db, 'b_0.db3'), (make_mcap, 'b_0.mcap')])
@pytest.mark.parametrize('topic, kind', [('/pose', 'a\0b/msg/Pose'), ('/pose', '../../msg/Pose'), ('/pose', '../../x'), ('/pose', '/tmp/x'), ('/pose', ''),
                                         ('/pose', 'x' * 300 + '/msg/' + 'y' * 300), ('/a\0b', 'my_msgs/msg/Pose'), ('/../../x', 'my_msgs/msg/Pose'),
                                         ('', 'my_msgs/msg/Pose'), ('/' + 'x' * 400, 'my_msgs/msg/Pose')], ids=range(10))
def test_garbage_in_the_names_does_no_harm(tmp_path, run, make, name, topic, kind):
    bag = make(tmp_path / 'in' / 'bag' / name, [(topic, kind)], [(0, T0 + i * 10**7, imu_like(i)) for i in range(40)])
    before = {p for p in tmp_path.rglob('*')}
    assert run('info', bag)[0] == 0
    code, said = run('export', bag, '-o', tmp_path / 'in' / 'out', '-f', 'both')
    assert code in (0, 3) and 'Exported 40 messages' in said, said
    assert all((tmp_path / 'in' / 'out') in (p, *p.parents) for p in set(tmp_path.rglob('*')) - before), 'files outside of the folder'


@pytest.mark.parametrize('index', [True, False])
def test_a_message_that_became_another_kind_of_record_is_missed(tmp_path, run, index):
    bag = pose_mcap(tmp_path / 'b_0.mcap', index=index)
    data = bytearray(bag.read_bytes())
    _, _, at, stop = next(r for r in records(bytes(data), 8, len(data) - 8) if r[0] == 6)
    data[[r[1] for r in records(bytes(data), at + 40, stop) if r[0] == 5][4]] = 0x90
    bag.write_bytes(data)
    assert run('info', bag, '--check')[0] == 3
    code, said = run('recover', bag, '-o', tmp_path / 'out')
    assert code == 3 and '1 message could not be recovered' in said and len(read_mcap(tmp_path / 'out' / 'b_0.mcap')) == 39


# What a review found

FOO = 'my_msgs/msg/Foo'


@pytest.mark.parametrize('without', [(3,), (4,), (3, 4), (3, 4, 11), (3, 4, 8, 11, 12)])
@pytest.mark.parametrize('compression', ['', 'zstd'])
def test_descriptions_that_the_end_does_not_repeat_come_from_the_chunks(tmp_path, run, compression, without):
    """rosbag2 can be told to write such files: noRepeatedSchemas, noRepeatedChannels."""
    need(compression)
    messages = [m for i in range(200) for m in ((0, T0 + i * 10**7, pose(i)), (1, T0 + i * 10**7 + 3, imu_like(i)))] + [(2, T0 + 10**10, imu_like(1))]
    bag = make_mcap(tmp_path / 'b_0.mcap', [('/pose', POSE), ('/wheel', WHEEL[0]), ('/late', WHEEL[0])], messages, definitions=[WHEEL], without=without, compression=compression)
    code, said = run('info', bag, '--check')
    assert code == 0 and said.count(WHEEL[0]) == 2 and 'unknown' not in said and '401 messages' in said, said
    code, said = run('export', bag, '-o', tmp_path / 'out')
    assert code == 0 and 'speed' in read_csv(tmp_path / 'out' / 'wheel.csv')[0] and 'speed' in read_csv(tmp_path / 'out' / 'late.csv')[0]


@pytest.mark.parametrize('cut', [0, 40])
def test_messages_that_are_compressed_one_by_one(tmp_path, run, ros2bag2csv, cut):
    zstd = pytest.importorskip('compression.zstd')
    bag = make_mcap(tmp_path / 'b' / 'b_0.mcap', [('/pose', POSE)], [(0, T0 + i * 10**7, zstd.compress(pose(i))) for i in range(50)])
    if cut:
        bag.write_bytes(bag.read_bytes()[:-cut])
        run('recover', bag, '-o', tmp_path / 'fixed')
    else:
        run('metadata', bag.parent)
    meta = ros2bag2csv.read_metadata((tmp_path / ('fixed' if cut else 'b') / 'metadata.yaml').read_text())
    assert (meta['compression_format'], meta['compression_mode'], meta['message_count']) == ('zstd', 'MESSAGE', 50)


@pytest.mark.parametrize('place', ['message', '_message'])
def test_ctrl_c_while_a_message_is_read_stops_the_export(tmp_path, run, ros2bag2csv, monkeypatch, place):
    """SQLite reports it as an error of its own, which must not be taken for damage."""
    bag = pose_mcap(tmp_path / 'b_0.mcap', count=300)
    owner = ros2bag2csv.McapReader if place == 'message' else ros2bag2csv.McapFile
    real, calls = getattr(owner, place), []

    def interrupted(self, *args):
        calls.append(1)
        if len(calls) == 400:
            raise KeyboardInterrupt
        return real(self, *args)
    monkeypatch.setattr(owner, place, interrupted)
    assert run('export', bag, '-o', tmp_path / 'out')[0] == 130
    assert len(calls) == 400


@pytest.mark.parametrize('compression', ['', 'zstd'])
def test_an_export_checks_the_checksums(tmp_path, run, compression):
    need(compression)
    bag = pose_mcap(tmp_path / 'b_0.mcap', count=2000, crc=True, compression=compression)
    _, pos, at, _ = chunks(bag)[30]
    patch(bag, pos + 9 + 24, b'\x01\x02\x03\x04')  # the checksum itself, so nothing else shows it
    code, said = run('export', bag, '-o', tmp_path / 'out')
    assert code == 3 and 'may be wrong' in said and 'Exported 4,000 messages' in said


def test_a_checksum_of_the_whole_recording_is_checked(tmp_path, run):
    bag = pose_mcap(tmp_path / 'b_0.mcap', chunk=0, data_crc=True)
    assert run('info', bag, '--check')[0] == 0
    data = bytearray(bag.read_bytes())
    data[data.index(b'hello 7') + 6] ^= 1
    bag.write_bytes(data)
    code, said = run('info', bag, '--check')
    assert code == 3 and 'checksum' in said


@pytest.mark.parametrize('split', [False, True])
def test_two_definitions_of_one_type_give_a_warning(tmp_path, run, split):
    one, two = [(FOO, 'ros2msg', 'float32 %s\nfloat32 %s\n' % names) for names in (('x', 'y'), ('y', 'x'))]
    values = Cdr().f32(1.5, 2.5).done()
    if split:
        for n, definition in enumerate((one, two)):
            make_mcap(tmp_path / 'b' / ('b_%d.mcap' % n), [('/foo', FOO)], [(0, T0 + n * 10**9 + i, values) for i in range(9)], definitions=[definition])
    else:
        bag = make_mcap(tmp_path / 'b' / 'b_0.mcap', [('/foo', FOO), ('/foo', 'my_msgs/msg/Fop')], [(i % 2, T0 + i, values) for i in range(18)],
                        definitions=[one, ('my_msgs/msg/Fop',) + two[1:]])
        bag.write_bytes(bag.read_bytes().replace(b'msg/Fop', b'msg/Foo'))
    assert 'different definitions of my_msgs/msg/Foo' in run('info', tmp_path / 'b')[1]
    code, said = run('export', tmp_path / 'b', '-o', tmp_path / 'out')
    assert code == 3 and 'different definitions of my_msgs/msg/Foo' in said and 'Exported 18 messages' in said


def test_a_conflict_in_a_topic_that_is_not_exported_does_not_matter(tmp_path, run):
    for n, text in enumerate(('float32 x\nfloat32 y\n', 'float32 y\nfloat32 x\n')):
        make_mcap(tmp_path / 'b' / ('b_%d.mcap' % n), [('/foo', FOO), ('/chatter', 'std_msgs/msg/String')],
                  [(i % 2, T0 + n * 10**9 + i, Cdr().string('hi').done() if i % 2 else Cdr().f32(1.5, 2.5).done()) for i in range(18)], definitions=[(FOO, 'ros2msg', text)])
    assert run('export', tmp_path / 'b', '-o', tmp_path / 'one', '-t', '/chatter')[0] == 0
    assert run('export', tmp_path / 'b', '-o', tmp_path / 'two', '-x', '/chatter')[0] == 3


def test_definitions_that_differ_only_in_comments_are_no_conflict(tmp_path, run):
    for n in range(2):
        make_mcap(tmp_path / 'b' / ('b_%d.mcap' % n), [('/foo', FOO)], [(0, T0 + n * 10**9 + i, Cdr().f32(1.5).done()) for i in range(9)],
                  definitions=[(FOO, 'ros2msg', '# version %d\nfloat32 x\n' % n)])
    assert run('export', tmp_path / 'b', '-o', tmp_path / 'out')[0] == 0


def test_definitions_of_other_formats_need_not_be_text(tmp_path, run):
    binary = b'\n\xf7\x01\n\x0cstatus.proto\xff\xfe'
    bag = make_mcap(tmp_path / 'b_0.mcap', [('/pose', POSE), ('/status', 'demo.Status')], [m for i in range(30) for m in ((0, T0 + i, pose(i)), (1, T0 + i, b'\x08\x01'))],
                    definitions=[('demo.Status', 'protobuf', binary)], encodings={1: 'protobuf'})
    code, said = run('info', bag, '--check')
    assert code == 0 and '/status (protobuf)' in said, said
    original = read_mcap(bag)
    bag.write_bytes(bag.read_bytes()[:-30])
    run('recover', bag, '-o', tmp_path / 'out')
    assert read_mcap(tmp_path / 'out' / 'b_0.mcap') == original and binary in (tmp_path / 'out' / 'b_0.mcap').read_bytes()


def test_files_of_a_split_bag_share_the_memory_for_unpacked_data(tmp_path, ros2bag2csv, monkeypatch):
    need('zstd')
    monkeypatch.setattr(ros2bag2csv, 'UNPACKED_BYTES', 10_000)
    for n in range(8):
        make_mcap(tmp_path / 'b' / ('b_%d.mcap' % n), [('/pose', POSE)], [(0, T0 + n * 10**10 + i * 10**7, pose(i)) for i in range(100)], compression='zstd')
    with contextlib.closing(ros2bag2csv.Bag(tmp_path / 'b')) as bag:
        assert sum(1 for _ in bag.messages(list(bag.topics.values()))) == 800
        assert 0 < sum(map(len, bag.workspace.unpacked.values())) <= 10_000
    assert not bag.workspace.unpacked


@pytest.mark.skipif(not os.path.isdir('/proc/self/fd'), reason='needs /proc')
def test_a_bag_keeps_one_file_open_for_each_of_its_files_and_closes_them(tmp_path, ros2bag2csv):
    for n in range(10):
        pose_mcap(tmp_path / 'b' / ('b_%d.mcap' % n))
    before = len(os.listdir('/proc/self/fd'))
    bag = ros2bag2csv.Bag(tmp_path / 'b')
    assert len(os.listdir('/proc/self/fd')) <= before + 10
    bag.close()
    assert len(os.listdir('/proc/self/fd')) == before


def test_one_file_of_a_split_bag_may_hold_only_other_data(tmp_path, run):
    pose_mcap(tmp_path / 'b' / 'b_0.mcap')
    make_mcap(tmp_path / 'b' / 'b_1.mcap', [('/status', 'Status')], [(0, T0 + 10**12, b'{}')], encodings={0: 'json'})
    code, said = run('export', tmp_path / 'b', '-o', tmp_path / 'out')
    assert code == 3 and 'Exported 40 messages' in said and '/status (json)' in said
    code, said = run('info', tmp_path / 'b' / 'b_1.mcap')
    assert code == 1 and 'no ROS 2 messages' in said and 'json' in said


def test_a_lost_part_that_nothing_can_count_is_a_loss(tmp_path, run):
    need('zstd')
    bag = pose_mcap(tmp_path / 'b_0.mcap', count=300, compression='zstd', index=False, without=(11, 12))
    patch(bag, chunks(bag)[5][1] + 9 + 28 + 8 + 8 + 12, bytes(200))
    code, said = run('recover', bag, '-o', tmp_path / 'out')
    assert code == 3 and '1 block could not be read to the end' in said, said


@pytest.mark.parametrize('listed, agrees', [((50, 50), True), ((50, 0), True), ((50, 49), False), ((49, 50), False)])
def test_metadata_may_count_messages_that_are_not_ros_2_data(tmp_path, run, listed, agrees):
    make_mcap(tmp_path / 'b' / 'b_0.mcap', [('/pose', POSE), ('/status', 'Status')], [m for i in range(50) for m in ((0, T0 + i, pose(i)), (1, T0 + i, b'{}'))], encodings={1: 'json'})
    topics = ''.join('    - topic_metadata:\n        name: %s\n        type: %s\n        serialization_format: %s\n        offered_qos_profiles: ""\n      message_count: %d\n' % t
                     for t in (('/pose', POSE, 'cdr', listed[0]), ('/status', 'Status', 'json', listed[1])) if t[3])
    (tmp_path / 'b' / 'metadata.yaml').write_text('rosbag2_bagfile_information:\n  version: 9\n  storage_identifier: mcap\n  message_count: %d\n'
                                                  '  topics_with_message_count:\n%s  relative_file_paths:\n    - b_0.mcap\n' % (sum(listed), topics))
    assert ('does not agree' not in run('info', tmp_path / 'b')[1]) == agrees


def test_only_the_damaged_file_of_a_split_bag_is_called_damaged(tmp_path, run):
    for n in range(3):
        pose_mcap(tmp_path / 'b' / ('b_%d.mcap' % n))
    bag = tmp_path / 'b' / 'b_1.mcap'
    data = bytearray(bag.read_bytes())
    for op, pos, at, stop in records(bytes(data), 8, len(data) - 8):
        if op == 6:
            data[at + 40:stop] = bytes(stop - at - 40)
    bag.write_bytes(data)
    code, said = run('info', tmp_path / 'b')
    assert code == 3 and 'b_1.mcap is damaged' in said and 'b_0.mcap is damaged' not in said and 'b_2.mcap is damaged' not in said


def test_a_folder_that_cannot_be_written_gives_a_message(tmp_path, run):
    pose_mcap(tmp_path / 'b_0.mcap')
    (tmp_path / 'file').write_text('x')
    code, said = run('export', tmp_path / 'b_0.mcap', '-o', tmp_path / 'file' / 'out')
    assert code == 1 and '%s is a file, not a folder' % (tmp_path / 'file') in said
