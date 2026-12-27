"""Custom types without any definition: the layout has to come out of the bytes."""
import math
import random

import pytest
from bagkit import T0, Cdr, imu_like, make_db, random_bytes, read_csv


def column_of(rows, want, tol=0.0):
    """Name of the column that holds exactly these values, whatever it is called."""
    for name in rows[0]:
        try:
            got = [type(w)(r[name]) for r, w in zip(rows, want)]
        except ValueError:
            continue
        if all(g == w or (tol and abs(g - w) <= tol) for g, w in zip(got, want)):
            return name
    pytest.fail('no column holds %r ... in %r' % (want[:3], rows[0]))


def export_unknown(tmp_path, run, messages, *extra):
    bag = make_db(tmp_path / 'b.db3', [('/x', 'my_robot_msgs/msg/WheelState')], messages, schema=2)
    code, text = run('export', bag, '-o', tmp_path / 'out', *extra)
    return code, text, read_csv(tmp_path / 'out' / 'x.csv')


def test_mixed_fields_of_an_unknown_type_are_found(tmp_path, run):
    n = 200
    code, text, rows = export_unknown(tmp_path, run, [(0, T0 + i * 10**7, imu_like(i)) for i in range(n)])
    assert code == 0 and len(rows) == n
    assert rows[7]['header.frame_id'] == 'imu_link' and rows[7]['header.stamp.sec'] == '1700000000'
    column_of(rows, [math.sin(i / 50) * 3.1 for i in range(n)])
    column_of(rows, [9.81 + math.cos(i / 9) / 7 for i in range(n)])
    column_of(rows, [i % 3 for i in range(n)])
    column_of(rows, [24.5 - i * 0.01 for i in range(n)], tol=1e-5)
    column_of(rows, [i * 4 - 100 for i in range(n)])
    column_of(rows, ['RUN' if i % 5 else 'IDLE' for i in range(n)])


def test_guessed_layouts_are_clearly_marked(tmp_path, run):
    code, text, _ = export_unknown(tmp_path, run, [(0, T0 + i * 10**7, imu_like(i)) for i in range(50)])
    assert 'guess' in text.lower() and 'my_robot_msgs/msg/WheelState' in text


def test_draft_definition_can_be_renamed_and_used_again(tmp_path, run):
    msgs = [(0, T0 + i * 10**7, imu_like(i)) for i in range(60)]
    _, _, rows = export_unknown(tmp_path, run, msgs)
    draft = tmp_path / 'out' / 'message_definitions' / 'my_robot_msgs' / 'msg' / 'WheelState.msg'
    old = column_of(rows, [i * 4 - 100 for i in range(60)])
    text = draft.read_text()
    assert ' %s ' % old in text
    draft.write_text(text.replace(' %s ' % old, ' encoder_ticks '))
    bag = tmp_path / 'b.db3'
    assert run('export', bag, '-o', tmp_path / 'out2', '--msgs', tmp_path / 'out' / 'message_definitions')[0] == 0
    assert read_csv(tmp_path / 'out2' / 'x.csv')[5]['encoder_ticks'] == '-80'


def test_list_of_unknown_objects(tmp_path, run):
    rng = random.Random(1)
    want, msgs = [], []
    for i in range(80):
        cones = [(rng.uniform(-40, 40), rng.uniform(-9, 9), rng.randint(0, 4), rng.uniform(0, 1)) for _ in range(rng.randint(0, 6))]
        c = Cdr().header(T0 + i * 10**8, 'map').u32(len(cones))
        for x, y, color, p in cones:
            c.f64(x, y).u8(color).f32(p)
        msgs.append((0, T0 + i * 10**8, c.f32(i * 0.5).done()))
        want.append(cones)
    code, text, rows = export_unknown(tmp_path, run, msgs)
    assert code == 0
    k = next(i for i, w in enumerate(want) if len(w) >= 3)
    values = list(rows[k].values())
    for x, y, color, _ in want[k]:
        assert repr(x) in values and repr(y) in values and str(color) in values
    column_of(rows, [i * 0.5 for i in range(80)])


def test_variable_number_arrays_of_an_unknown_type(tmp_path, run):
    rng = random.Random(2)
    ranges = [[round(rng.uniform(0.2, 30), 3) for _ in range(rng.randint(3, 20))] for _ in range(60)]
    msgs = []
    for i, r in enumerate(ranges):
        c = Cdr().stamp(T0 + i * 10**8).u32(len(r))
        for v in r:
            c.f32(v)
        msgs.append((0, T0 + i * 10**8, c.i32(-i - 1).string('sector %d' % (i % 4)).done()))
    code, _, rows = export_unknown(tmp_path, run, msgs)
    assert code == 0
    cells = [v for v in rows[0].values()]
    assert all(str(v) in cells for v in ranges[0])
    column_of(rows, [-i - 1 for i in range(60)])


def test_bytes_without_structure_are_kept_as_raw_hex(tmp_path, run):
    rng = random.Random(3)
    data = [b'\0\1\0\0' + random_bytes(rng, rng.randint(30, 60)) for _ in range(40)]
    code, text, rows = export_unknown(tmp_path, run, [(0, T0 + i, d) for i, d in enumerate(data)])
    assert code == 3
    joined = [''.join(r.values()) for r in rows]
    assert all(d[4:].hex()[-40:] in j for d, j in zip(data, joined)), 'nothing may get lost'


def test_guessing_can_be_turned_off(tmp_path, run):
    code, _, rows = export_unknown(tmp_path, run, [(0, T0 + i, imu_like(i)) for i in range(20)], '--no-guess')
    assert code == 3
    assert rows[4]['raw_cdr_hex'] == imu_like(4).hex()


def test_wrong_user_definition_falls_back_to_a_guess(tmp_path, run):
    d = tmp_path / 'm' / 'my_robot_msgs' / 'msg'
    d.mkdir(parents=True)
    (d / 'WheelState.msg').write_text('int32 something\n')
    code, text, rows = export_unknown(tmp_path, run, [(0, T0 + i * 10**7, imu_like(i)) for i in range(50)], '--msgs', tmp_path / 'm')
    assert rows[3]['header.frame_id'] == 'imu_link'
    assert 'does not match' in text


def test_stamps_of_a_replayed_recording_are_recognized(tmp_path, run):
    """The message times are nine years older than the bag, but run at the same speed."""
    old = T0 - 9 * 365 * 86400 * 10**9 + 123_456_789
    msgs = [(0, T0 + i * 33_000_000, Cdr().header(old + i * 33_000_000 + i % 7 * 1000, 'map').f64(math.sin(i)).done()) for i in range(80)]
    _, _, rows = export_unknown(tmp_path, run, msgs)
    assert rows[3]['header.stamp.nanosec'] == str((old + 3 * 33_000_000 + 3000) % 10**9) and rows[3]['header.frame_id'] == 'map'


def test_simulation_time_is_recognized(tmp_path, run):
    msgs = [(0, T0 + i * 40_000_000, Cdr().header(i * 20_000_000 + 1_234_000_000, 'odom').f32(i / 7).done()) for i in range(80)]
    _, _, rows = export_unknown(tmp_path, run, msgs)
    assert rows[0]['header.stamp.sec'] == '1' and rows[0]['header.frame_id'] == 'odom'


def test_texts_that_differ_only_in_a_counter_stay_texts(tmp_path, run):
    msgs = [(0, T0 + i * 10**8, Cdr().string('Hello World: %d' % i).done()) for i in range(40)]
    _, _, rows = export_unknown(tmp_path, run, msgs)
    column_of(rows, ['Hello World: %d' % i for i in range(40)])


def test_slowly_moving_doubles_are_not_split(tmp_path, run):
    rng = random.Random(5)
    lat, lon, track = 48.858, 2.2945, []
    for _ in range(120):
        lat, lon = lat + rng.gauss(0, 2e-6), lon + rng.gauss(0, 2e-6)
        track.append((lat, lon, 35.0 + rng.gauss(0, 0.2)))
    msgs = [(0, T0 + i * 10**9, Cdr().header(T0 + i * 10**9 - 1_500_000, 'gps').i8(-1).u16(1).f64(*p).done()) for i, p in enumerate(track)]
    _, _, rows = export_unknown(tmp_path, run, msgs)
    for k in range(3):
        column_of(rows, [p[k] for p in track])


def test_pose_with_covariance_gets_useful_names(tmp_path, run):
    cov = [0.0] * 36
    for k in range(6):
        cov[k * 7] = 0.01 * (k + 1)
    msgs = []
    for i in range(60):
        a = i / 40
        msgs.append((0, T0 + i * 10**8, Cdr().header(T0 + i * 10**8, 'map').f64(i * 0.1, 2 - i * 0.05, 0.3)
                     .f64(0, 0, math.sin(a), math.cos(a)).f64(*cov).f64(0.5, 0, 0).done()))
    _, _, rows = export_unknown(tmp_path, run, msgs)
    name = next(n for n in rows[0] if n.startswith('orientation') and n.endswith('.w'))
    assert float(rows[8][name]) == math.cos(8 / 40)
    assert [float(rows[8][n]) for n in rows[0] if n.startswith('covariance')] == cov


def test_objects_whose_inner_list_is_mostly_empty(tmp_path, run):
    """The first objects of all messages look like plain numbers; only a few later ones hold a trail."""
    rng = random.Random(8)
    msgs, want = [], []
    for i in range(60):
        tracks = []
        for k in range(rng.randint(6, 12)):
            trail = [round(rng.uniform(0, 9), 2) for _ in range(rng.randint(1, 4))] if k == 5 and i % 3 == 0 else []
            tracks.append((100 * i + k, rng.uniform(-40, 40), rng.uniform(-9, 9), trail, rng.uniform(1, 2)))
        c = Cdr().header(T0 + i * 10**8, 'map').u32(len(tracks))
        for ident, x, y, trail, size in tracks:
            c.i32(ident).f64(x, y).u32(len(trail))
            for v in trail:
                c.f32(v)
            c.f64(size)
        msgs.append((0, T0 + i * 10**8, c.done()))
        want.append(tracks)
    code, _, rows = export_unknown(tmp_path, run, msgs)
    assert code == 0
    for i in (0, 3, 4):
        values = list(rows[i].values())
        for ident, x, y, trail, size in want[i]:
            assert str(ident) in values and all(repr(v) in values for v in (x, y, size))
            assert all(str(v) in ' '.join(values) for v in trail)


def test_a_partly_guessed_draft_can_be_renamed_too(tmp_path, run):
    rng = random.Random(4)
    messages = [(0, T0 + i * 10**7, Cdr().header(T0 + i * 10**7, 'base').f64(math.sin(i / 20)).raw(
        bytes(rng.randrange(256) for _ in range(rng.randrange(30, 90)))).done()) for i in range(120)]
    code, text, rows = export_unknown(tmp_path, run, messages)
    assert code == 3 and 'stays raw hex' in text
    draft = tmp_path / 'out' / 'message_definitions' / 'my_robot_msgs' / 'msg' / 'WheelState.msg'
    column = column_of(rows, [math.sin(i / 20) for i in range(120)])
    draft.write_text(draft.read_text().replace(' %s ' % column, ' wave '))
    code, text = run('export', tmp_path / 'b.db3', '-o', tmp_path / 'named', '--msgs', tmp_path / 'out' / 'message_definitions')
    named = read_csv(tmp_path / 'named' / 'x.csv')
    assert [list(r.values()) for r in named] == [list(r.values()) for r in rows]
    assert 'wave' in named[0] and 'without a usable definition' not in text
