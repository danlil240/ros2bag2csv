import json
import math

import pytest
from bagkit import T0, Cdr, make_db, pose, pose_bag, read_csv


def test_each_topic_becomes_one_csv_with_a_column_per_field(tmp_path, run):
    bag = pose_bag(tmp_path / 'bag' / 'bag_0.db3', count=3)
    code, _ = run('export', bag, '-o', tmp_path / 'out')
    assert code == 0
    rows = read_csv(tmp_path / 'out' / 'robot__pose.csv')
    assert [r['pose.position.x'] for r in rows] == ['0.0', '1.0', '2.0']
    assert rows[1]['bag_time_ns'] == str(T0 + 10_000_000)
    assert rows[1]['bag_time_iso'] == '2023-11-14T22:13:20.010000000Z'
    assert rows[1]['elapsed_s'] == '0.010000000'
    assert rows[1]['header.stamp.sec'] == '1700000000'
    assert rows[1]['header.frame_id'] == 'map'
    assert rows[1]['pose.orientation.w'] == '1.0'
    assert [r['data'] for r in read_csv(tmp_path / 'out' / 'chatter.csv')] == ['hello 0', 'hello 1', 'hello 2']


@pytest.mark.parametrize('schema', [1, 2, 3, 4])
def test_every_rosbag2_table_layout_is_readable(tmp_path, run, schema):
    bag = pose_bag(tmp_path / 'b_0.db3', count=2, schema=schema)
    assert run('export', bag, '-o', tmp_path / 'out')[0] == 0
    assert len(read_csv(tmp_path / 'out' / 'robot__pose.csv')) == 2


def test_the_source_bag_folder_is_left_byte_identical(tmp_path, run):
    bag = pose_bag(tmp_path / 'bag' / 'bag_0.db3')
    before = {p.name: p.read_bytes() for p in bag.parent.iterdir()}
    run('export', bag.parent, '-o', tmp_path / 'out')
    run('info', bag.parent)
    assert {p.name: p.read_bytes() for p in bag.parent.iterdir()} == before


def test_definition_stored_in_the_bag_decodes_a_custom_type(tmp_path, run):
    text = ('# comment\nstd_msgs/Header header\nuint8 OK=0\nuint8 state 1\nWheel[] wheels\nfloat32[3] rpy\n'
            'string<=5 tag "x"\n' + '=' * 80 + '\nMSG: my_msgs/Wheel\nfloat64 speed\nstring name\n')
    data = (Cdr().header(T0, 'base').u8(7).u32(2).f64(1.5).string('left').f64(-2.5).string('right')
            .f32(0.1, 0.2, 0.3).string('abc').done())
    bag = make_db(tmp_path / 'b.db3', [('/w', 'my_msgs/msg/Car')], [(0, T0, data)], schema=4,
                  definitions=[('my_msgs/msg/Car', 'ros2msg', text)])
    assert run('export', bag, '-o', tmp_path / 'out')[0] == 0
    row, = read_csv(tmp_path / 'out' / 'w.csv')
    assert (row['state'], row['wheels[0].speed'], row['wheels[1].name'], row['tag']) == ('7', '1.5', 'right', 'abc')
    assert row['rpy[0]'] == '0.1', 'a float32 is shown as 0.1, not as 0.10000000149011612'


def test_idl_definition_stored_in_the_bag_decodes(tmp_path, run):
    text = '''================================================================================
IDL: my_msgs/msg/Blob
#include "other.idl"
module my_msgs { module msg {
  typedef double double__3[3];
  module Blob_Constants { const uint8 LIMIT = 4; };
  @verbatim (language="comment", text="a struct { with ; odd text")
  struct Blob {
    @unit (value="m")
    double__3 xyz;
    sequence<my_msgs::msg::Item, 4> items;
    boolean ok; string<8> label;
  };
}; };
================================================================================
IDL: my_msgs/msg/Item
module my_msgs { module msg { struct Item { int16 a; unsigned long b; }; }; };
'''
    data = Cdr().f64(1, 2, 3).u32(1).put('h', -4).u32(9).boolean(True).string('hey').done()
    bag = make_db(tmp_path / 'b.db3', [('/b', 'my_msgs/msg/Blob')], [(0, T0, data)], schema=4,
                  definitions=[('my_msgs/msg/Blob', 'ros2idl', text)])
    assert run('export', bag, '-o', tmp_path / 'out')[0] == 0
    row, = read_csv(tmp_path / 'out' / 'b.csv')
    assert (row['xyz[2]'], row['items[0].a'], row['items[0].b'], row['ok'], row['label']) == ('3.0', '-4', '9', 'True', 'hey')


def test_definitions_given_as_a_folder_decode_a_custom_type(tmp_path, run):
    src = tmp_path / 'ws' / 'src' / 'my_msgs' / 'msg'
    src.mkdir(parents=True)
    (src / 'Pair.msg').write_text('int32 a\nfloat64 b\n')
    bag = make_db(tmp_path / 'b.db3', [('/p', 'my_msgs/msg/Pair')], [(0, T0, Cdr().i32(5).f64(0.5).done())])
    assert run('export', bag, '-o', tmp_path / 'out', '--msgs', tmp_path / 'ws')[0] == 0
    row, = read_csv(tmp_path / 'out' / 'p.csv')
    assert (row['a'], row['b']) == ('5', '0.5')


def test_wrong_definition_in_the_bag_is_not_trusted(tmp_path, run):
    """Seen in ros2/rosbag2's own talker bag: PoseStamped described as a single string."""
    bag = make_db(tmp_path / 'b.db3', [('/pose', 'geometry_msgs/msg/PoseStamped')],
                  [(0, T0 + i, pose(i)) for i in range(4)], schema=4,
                  definitions=[('geometry_msgs/msg/PoseStamped', 'ros2msg', 'string data')])
    assert run('export', bag, '-o', tmp_path / 'out')[0] == 0
    assert read_csv(tmp_path / 'out' / 'pose.csv')[3]['pose.position.x'] == '3.0'


def test_marker_from_an_older_ros_release_is_decoded_with_the_older_layout(tmp_path, run):
    data = (Cdr().header(T0, 'map').string('ns').i32(1, 2, 0).f64(1, 2, 3, 0, 0, 0, 1).f64(1, 1, 1).f32(1, 0, 0, 1)
            .i32(0).u32(0).boolean(False).u32(0).u32(0).string('label').string('').boolean(False).done())
    bag = make_db(tmp_path / 'b.db3', [('/m', 'visualization_msgs/msg/Marker')], [(0, T0, data)], schema=2)
    assert run('export', bag, '-o', tmp_path / 'out')[0] == 0
    row, = read_csv(tmp_path / 'out' / 'm.csv')
    assert (row['text'], row['pose.position.z']) == ('label', '3.0')
    assert 'texture_resource' not in row


def test_big_endian_messages_decode(tmp_path, run):
    bag = make_db(tmp_path / 'b.db3', [('/v', 'geometry_msgs/msg/Vector3')],
                  [(0, T0, Cdr(big=True).f64(1.25, 2.5, -3).done())])
    assert run('export', bag, '-o', tmp_path / 'out')[0] == 0
    assert read_csv(tmp_path / 'out' / 'v.csv')[0]['z'] == '-3.0'


def test_service_event_and_action_feedback_topics_decode(tmp_path, run):
    event = (Cdr().u8(1).stamp(T0).raw(bytes(range(16))).i64(42).u32(1).i64(3, 4).u32(0).done())
    feedback = Cdr().raw(bytes(range(16))).u32(3).i32(1, 1, 2).done()
    bag = make_db(tmp_path / 'b.db3', [('/add/_service_event', 'example_interfaces/srv/AddTwoInts_Event'),
                                       ('/fib/_action/feedback', 'example_interfaces/action/Fibonacci_FeedbackMessage')],
                  [(0, T0, event), (1, T0, feedback)], schema=4, definitions=[
                      ('example_interfaces/srv/AddTwoInts', 'unknown', ''), ('example_interfaces/action/Fibonacci', '', '')])
    assert run('export', bag, '-o', tmp_path / 'out')[0] == 0
    row, = read_csv(tmp_path / 'out' / 'add___service_event.csv')
    assert (row['info.sequence_number'], row['request[0].a'], row['request[0].b']) == ('42', '3', '4')
    row, = read_csv(tmp_path / 'out' / 'fib___action__feedback.csv')
    assert row['goal_id.uuid'] == '000102030405060708090a0b0c0d0e0f'
    assert row['feedback.sequence[2]'] == '2'


def scan_bag(tmp_path, lengths):
    msgs = []
    for i, n in enumerate(lengths):
        c = Cdr().header(T0, 'laser').f32(0, 1, .1, 0, .05, .1, 30).u32(n)
        for k in range(n):
            c.f32(k + 0.5)
        msgs.append((0, T0 + i, c.u32(0).done()))
    return make_db(tmp_path / 'b.db3', [('/scan', 'sensor_msgs/msg/LaserScan')], msgs)


def test_short_arrays_become_columns_wide_enough_for_the_longest_message(tmp_path, run):
    bag = scan_bag(tmp_path, [1, 3, 2])
    run('export', bag, '-o', tmp_path / 'out')
    rows = read_csv(tmp_path / 'out' / 'scan.csv')
    assert [[r['ranges[%d]' % k] for k in range(3)] for r in rows] == [
        ['0.5', '', ''], ['0.5', '1.5', '2.5'], ['0.5', '1.5', '']]


def test_long_arrays_stay_in_one_json_cell(tmp_path, run):
    bag = scan_bag(tmp_path, [500])
    run('export', bag, '-o', tmp_path / 'out')
    row, = read_csv(tmp_path / 'out' / 'scan.csv')
    assert json.loads(row['ranges'])[499] == 499.5
    assert 'ranges[0]' not in row


def test_jsonl_keeps_the_message_structure_and_stays_valid_json(tmp_path, run):
    data = Cdr().header(T0, 'map').f64(1, math.nan, math.inf).f64(0, 0, 0, 1).done()
    bag = make_db(tmp_path / 'b.db3', [('/pose', 'geometry_msgs/msg/PoseStamped')], [(0, T0, data)])
    assert run('export', bag, '-o', tmp_path / 'out', '--format', 'jsonl')[0] == 0
    line = (tmp_path / 'out' / 'pose.jsonl').read_text()
    row = json.loads(line, parse_constant=lambda c: pytest.fail('bare %s is not valid JSON' % c))
    assert row['bag_time_ns'] == T0
    assert row['msg']['pose']['position'] == {'x': 1.0, 'y': 'NaN', 'z': 'Infinity'}
    assert not (tmp_path / 'out' / 'pose.csv').exists()


def test_topics_can_be_chosen_by_pattern_and_excluded(tmp_path, run):
    bag = make_db(tmp_path / 'b.db3', [(n, 'std_msgs/msg/String') for n in ('/a/one', '/a/two', '/b')],
                  [(i, T0, Cdr().string('x').done()) for i in range(3)])
    run('export', bag, '-o', tmp_path / 'out', '--topics', '/a/*', '--exclude', '*two')
    assert sorted(p.name for p in (tmp_path / 'out').glob('*.csv')) == ['a__one.csv']


def test_unknown_topic_name_is_an_error_that_names_the_available_topics(tmp_path, run):
    code, text = run('export', pose_bag(tmp_path / 'b.db3'), '-o', tmp_path / 'out', '--topics', '/robot/poze')
    assert code == 1
    assert '/robot/pose' in text
    assert not (tmp_path / 'out').exists()


def test_time_range_in_seconds_from_the_start(tmp_path, run):
    bag = pose_bag(tmp_path / 'b.db3', count=20)
    run('export', bag, '-o', tmp_path / 'out', '--start', '0.05', '--end', '0.08')
    assert [r['pose.position.x'] for r in read_csv(tmp_path / 'out' / 'robot__pose.csv')] == ['5.0', '6.0', '7.0', '8.0']


def test_messages_written_out_of_order_are_exported_in_time_order(tmp_path, run):
    bag = make_db(tmp_path / 'b.db3', [('/s', 'std_msgs/msg/Int32')],
                  [(0, T0 + t, Cdr().i32(t).done()) for t in (3, 1, 2)])
    run('export', bag, '-o', tmp_path / 'out')
    assert [r['data'] for r in read_csv(tmp_path / 'out' / 's.csv')] == ['1', '2', '3']


def test_split_bag_is_exported_as_one_even_when_topic_ids_differ(tmp_path, run):
    d = tmp_path / 'split'
    a, b = ('/a', 'std_msgs/msg/Int32'), ('/b', 'std_msgs/msg/Int32')
    make_db(d / 'split_2.db3', [b, a], [(1, T0 + 2, Cdr().i32(2).done())])
    make_db(d / 'split_10.db3', [a, b], [(0, T0 + 10, Cdr().i32(10).done())])
    make_db(d / 'split_1.db3', [a, b], [(0, T0 + 1, Cdr().i32(1).done()), (1, T0 + 1, Cdr().i32(-1).done())])
    run('export', d, '-o', tmp_path / 'out')
    assert [r['data'] for r in read_csv(tmp_path / 'out' / 'a.csv')] == ['1', '2', '10']
    assert [r['data'] for r in read_csv(tmp_path / 'out' / 'b.csv')] == ['-1']


def test_topic_names_that_would_share_a_file_name_get_separate_files(tmp_path, run):
    bag = make_db(tmp_path / 'b.db3', [(n, 'std_msgs/msg/Int32') for n in ('/a__b', '/a/b', '/A/b')],
                  [(i, T0, Cdr().i32(i).done()) for i in range(3)])
    run('export', bag, '-o', tmp_path / 'out')
    files = sorted((tmp_path / 'out').glob('*.csv'))
    assert sorted(read_csv(f)[0]['data'] for f in files) == ['0', '1', '2']
    assert len({f.name.lower() for f in files}) == 3


def test_a_message_that_does_not_decode_is_reported_and_the_rest_exported(tmp_path, run):
    msgs = [(0, T0 + i, pose(i)) for i in range(30)]
    msgs[7] = (0, T0 + 7, pose(7)[:50])
    bag = make_db(tmp_path / 'b.db3', [('/pose', 'geometry_msgs/msg/PoseStamped')], msgs)
    code, text = run('export', bag, '-o', tmp_path / 'out')
    assert code == 3, 'finished, but not everything could be exported'
    assert len(read_csv(tmp_path / 'out' / 'pose.csv')) == 29
    bad, = read_csv(tmp_path / 'out' / 'undecoded_messages.csv')
    assert (bad['topic'], bad['raw_cdr_hex']) == ('/pose', pose(7)[:50].hex())
    assert '1 message' in text


def test_existing_output_is_not_overwritten_without_force(tmp_path, run):
    bag = pose_bag(tmp_path / 'b.db3')
    out = tmp_path / 'out'
    run('export', bag, '-o', out)
    (out / 'chatter.csv').write_text('my notes')
    code, text = run('export', bag, '-o', out)
    assert code == 1 and '--force' in text
    assert (out / 'chatter.csv').read_text() == 'my notes'
    assert run('export', bag, '-o', out, '--force')[0] == 0
    assert (out / 'chatter.csv').read_text() != 'my notes'


def test_report_says_where_each_layout_came_from(tmp_path, run):
    run('export', pose_bag(tmp_path / 'b.db3'), '-o', tmp_path / 'out')
    report = json.loads((tmp_path / 'out' / 'export_report.json').read_text())
    topic = {t['topic']: t for t in report['topics']}['/robot/pose']
    assert (topic['messages'], topic['exported'], topic['layout_source']) == (20, 20, 'built-in')


def test_images_and_point_clouds_are_saved_as_files(tmp_path, run):
    import struct
    import zlib
    img = (Cdr().header(T0, 'cam').u32(2, 200).string('bgr8').u8(0).u32(600).u32(1200)
           .raw(bytes([1, 2, 3]) * 400).done())
    jpg = b'\xff\xd8\xff\xe0' + bytes(400) + b'\xff\xd9'
    comp = Cdr().header(T0, 'cam').string('jpeg').u32(len(jpg)).raw(jpg).done()
    cloud = Cdr().header(T0, 'lidar').u32(1, 40).u32(3)
    for k, name in enumerate('xyz'):
        cloud.string(name).u32(4 * k).u8(7).u32(1)
    pts = struct.pack('<120f', *range(120))
    cloud = cloud.boolean(False).u32(12, 480).u32(480).raw(pts).boolean(True).done()
    bag = make_db(tmp_path / 'b.db3', [('/img', 'sensor_msgs/msg/Image'), ('/jpg', 'sensor_msgs/msg/CompressedImage'),
                                       ('/pts', 'sensor_msgs/msg/PointCloud2')], [(0, T0, img), (1, T0, comp), (2, T0, cloud)])
    out = tmp_path / 'out'
    assert run('export', bag, '-o', out)[0] == 0
    png = (out / read_csv(out / 'img.csv')[0]['data']).read_bytes()
    assert png[:8] == b'\x89PNG\r\n\x1a\n' and struct.unpack('>II', png[16:24]) == (200, 2)
    n = struct.unpack('>I', png[33:37])[0]
    assert zlib.decompress(png[41:41 + n])[:4] == bytes([0, 3, 2, 1]), 'bgr8 is stored as red, green, blue'
    assert (out / read_csv(out / 'jpg.csv')[0]['data']).read_bytes() == jpg
    pcd = (out / read_csv(out / 'pts.csv')[0]['data']).read_bytes()
    head, body = pcd.split(b'DATA binary\n')
    assert b'FIELDS x y z\nSIZE 4 4 4\nTYPE F F F\nCOUNT 1 1 1\nWIDTH 40\nHEIGHT 1\n' in head and body == pts


def test_large_binary_can_be_left_out(tmp_path, run):
    img = Cdr().header(T0, 'cam').u32(1, 900).string('mono8').u8(0).u32(900).u32(900).raw(bytes(900)).done()
    bag = make_db(tmp_path / 'b.db3', [('/img', 'sensor_msgs/msg/Image')], [(0, T0, img)])
    run('export', bag, '-o', tmp_path / 'out', '--binary', 'skip')
    assert read_csv(tmp_path / 'out' / 'img.csv')[0]['data'] == '<900 bytes>'
    assert not [p for p in (tmp_path / 'out').iterdir() if p.is_dir()]


def test_mcap_and_missing_paths_get_a_clear_message(tmp_path, run):
    (tmp_path / 'm').mkdir()
    (tmp_path / 'm' / 'x.mcap').write_bytes(b'\x89MCAP0\r\n')
    code, text = run('info', tmp_path / 'm')
    assert code == 1 and 'MCAP' in text
    code, text = run('info', tmp_path / 'nope')
    assert code == 1 and 'does not exist' in text


def test_info_lists_topics_types_counts_and_layout_source(tmp_path, run):
    code, text = run('info', pose_bag(tmp_path / 'b.db3', count=20))
    assert code == 0
    line, = [l for l in text.splitlines() if '/robot/pose' in l]
    assert 'geometry_msgs/msg/PoseStamped' in line and ' 20 ' in line and 'built-in' in line


def test_compressed_bags_are_read(tmp_path, run):
    zstd = pytest.importorskip('compression.zstd')
    raw = pose_bag(tmp_path / 'x.db3', count=4).read_bytes()
    d = tmp_path / 'bag'
    d.mkdir()
    (d / 'bag_0.db3.zstd').write_bytes(zstd.compress(raw))
    assert run('export', d, '-o', tmp_path / 'out')[0] == 0
    assert len(read_csv(tmp_path / 'out' / 'robot__pose.csv')) == 4
    per_message = make_db(tmp_path / 'm.db3', [('/pose', 'geometry_msgs/msg/PoseStamped')],
                          [(0, T0 + i, zstd.compress(pose(i))) for i in range(3)])
    assert run('export', per_message, '-o', tmp_path / 'out2')[0] == 0
    assert read_csv(tmp_path / 'out2' / 'pose.csv')[2]['pose.position.x'] == '2.0'


def test_leftover_bytes_that_ros_itself_writes_are_accepted(tmp_path, run):
    """rclpy.serialize_message() reserves room for empty float64 arrays and pads to 4 bytes; both occur in real bags."""
    joint = Cdr().header(0, '').u32(1).string('a').u32(0).u32(0).u32(0).done() + b'\x2e\x73\x6f\x00\xf0\x1c\x00\x01'
    bag = make_db(tmp_path / 'b.db3', [('/j', 'sensor_msgs/msg/JointState'), ('/b', 'std_msgs/msg/Bool')],
                  [(0, T0, joint), (1, T0, Cdr().boolean(True).raw(b'\0\0\0').done())])
    assert run('export', bag, '-o', tmp_path / 'out')[0] == 0
    assert read_csv(tmp_path / 'out' / 'j.csv')[0]['name[0]'] == 'a'
    assert read_csv(tmp_path / 'out' / 'b.csv')[0]['data'] == 'True'


def test_a_definition_that_lacks_the_last_field_loses_to_one_that_has_it(tmp_path, run):
    old, new = tmp_path / 'old' / 'my_msgs' / 'msg', tmp_path / 'new' / 'my_msgs' / 'msg'
    for d, text in ((old, 'float32 a\n'), (new, 'float32 a\nuint8 b\nuint8 c\nuint8 d\nuint8 e\n')):
        d.mkdir(parents=True)
        (d / 'T.msg').write_text(text)
    short = tmp_path / 'short' / 'my_msgs' / 'msg'
    short.mkdir(parents=True)
    (short / 'T.msg').write_text('float32 a\nuint8 b\n')
    bag = make_db(tmp_path / 'b.db3', [('/t', 'my_msgs/msg/T')], [(0, T0 + i, Cdr().f32(1.5).u8(1, 2, 3, 4).done()) for i in range(3)])
    run('export', bag, '-o', tmp_path / 'out', *sum((['--msgs', tmp_path / d] for d in ('old', 'short', 'new')), []))
    assert read_csv(tmp_path / 'out' / 't.csv')[0]['e'] == '4'
