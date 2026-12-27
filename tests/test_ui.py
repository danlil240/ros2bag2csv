"""The web interface, used over HTTP the way the page uses it."""
import contextlib
import http.client
import json
import math
import os
import signal
import sqlite3
import subprocess
import sys
import threading
import time
from pathlib import Path
from urllib.parse import urlencode

import pytest
from bagkit import command_words, make_mcap, pose_mcap, read_mcap, T0, Cdr, imu_like, make_db, pose, pose_bag, read_csv

SCRIPT = Path(__file__).resolve().parent.parent / 'ros2bag2csv_ui.py'
POSE, CHAT, WHEEL = (['/robot/pose', 'geometry_msgs/msg/PoseStamped'], ['/chatter', 'std_msgs/msg/String'],
                     ['/wheel', 'my_robot_msgs/msg/WheelState'])


class Page:
    """Talks to the server like the page in the browser."""

    def __init__(self, server):
        self.server, self.port, self.key = server, server.server_address[1], server.key

    def request(self, method, path, body=None, **headers):
        connection = http.client.HTTPConnection('127.0.0.1', self.port, timeout=30)
        headers = {**{'X-Key': self.key, 'Content-Type': 'application/json'}, **{k.replace('_', '-'): v for k, v in headers.items()}}
        connection.request(method, path, None if body is None else json.dumps(body), {k: v for k, v in headers.items() if v is not None})
        answer = connection.getresponse()
        data = answer.read()
        connection.close()
        return answer.status, dict(answer.getheaders()), data

    def get(self, what, expect=200, **query):
        status, _, data = self.request('GET', '/api/' + what + ('?' + urlencode(query) if query else ''))
        assert status == expect, data
        return json.loads(data)

    def post(self, what, expect=200, **body):
        status, _, data = self.request('POST', '/api/' + what, body)
        assert status == expect, data
        return json.loads(data)

    def wait(self, state='done', seconds=30):
        """Waits for the running job. Returns it."""
        end = time.time() + seconds
        while time.time() < end:
            job = self.get('job')
            if job['state'] != 'running':
                assert job['state'] == state, job
                return job
            time.sleep(0.01)
        pytest.fail('the job did not end: %s' % job)

    def open(self, path):
        self.post('open', path=str(path))
        self.wait()
        return self.get('bag')

    def export(self, topics, out, state='done', **options):
        self.post('export', **dict({'topics': topics, 'formats': ['csv'], 'out': str(out)}, **options))
        return self.wait(state)


@pytest.fixture
def page(tmp_path, ros2bag2csv, monkeypatch):
    import ros2bag2csv_ui
    monkeypatch.chdir(tmp_path)
    server = ros2bag2csv_ui.make_server(0)
    thread = threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True)
    thread.start()
    yield Page(server)
    server.shutdown()
    server.server_close()
    server.session.close()
    ros2bag2csv.Progress.watch = None


def mixed_bag(path, count=200):
    """Two known topics and one of a type nobody has the definition of."""
    messages = [m for i in range(count) for m in (
        (0, T0 + i * 10**7, pose(i)), (1, T0 + i * 10**7 + 5, Cdr().string('hello %d' % i).done()), (2, T0 + i * 10**7 + 9, imu_like(i)))]
    return make_db(path, [tuple(POSE), tuple(CHAT), tuple(WHEEL)], messages)


def tables(folder):
    return {p.relative_to(folder): p.read_bytes() for p in Path(folder).rglob('*') if p.is_file() and p.name != 'export_report.json'}


# Who may talk to the server

def test_the_page_works_offline_and_only_runs_its_own_script(page):
    status, headers, data = page.request('GET', '/', X_Key=None)
    text = data.decode()
    assert status == 200 and 'ros2bag2csv' in text
    policy = headers['Content-Security-Policy']
    nonce = policy.split("'nonce-")[1].split("'")[0]
    assert "default-src 'none'" in policy and '<script nonce="%s">' % nonce in text
    assert 'http://' not in text.replace('http://www.w3.org', '') and 'https://' not in text
    assert page.key not in text


@pytest.mark.parametrize('headers', [{'X_Key': None}, {'X_Key': 'guess'}, {'Host': 'evil.example:80'}])
def test_strangers_are_refused(page, headers):
    assert page.request('GET', '/api/folder', **headers)[0] == 403
    assert page.request('POST', '/api/open', {'path': '/'}, **headers)[0] == 403


def test_the_server_can_only_be_reached_from_this_computer(page):
    assert page.server.server_address[0] == '127.0.0.1'


def test_unknown_addresses_and_broken_requests_get_an_error(page):
    assert page.request('GET', '/api/nothing')[0] == 404
    assert page.request('GET', '/etc/passwd')[0] == 404
    assert page.request('POST', '/api/open', ['x'])[0] == 400
    assert page.request('POST', '/api/open', {})[0] == 400
    page.get('bag', expect=400)


# Finding and opening a bag

def test_folders_show_bags_and_subfolders(page, tmp_path):
    pose_bag(tmp_path / 'runs' / 'monday' / 'monday_0.db3')
    pose_bag(tmp_path / 'runs' / 'monday' / 'monday_1.db3')
    pose_bag(tmp_path / 'runs' / 'loose.db3')
    (tmp_path / 'runs' / 'notes').mkdir()
    (tmp_path / 'runs' / '.hidden').mkdir()
    (tmp_path / 'runs' / 'readme.txt').write_text('x')
    got = page.get('folder', path=str(tmp_path / 'runs'))
    assert got['path'] == str(tmp_path / 'runs') and got['parent'] == str(tmp_path) and not got['is_bag']
    assert {e['name']: (e['kind'], e.get('files')) for e in got['entries']} == {
        'monday': ('bag', 2), 'loose.db3': ('bag', 1), 'notes': ('folder', None)}
    assert next(e for e in got['entries'] if e['name'] == 'loose.db3')['size'] == (tmp_path / 'runs' / 'loose.db3').stat().st_size
    assert page.get('folder')['path'] == str(tmp_path)
    inside = page.get('folder', path=str(tmp_path / 'runs' / 'monday'))
    assert inside['is_bag'] and [e['name'] for e in inside['entries']] == ['monday_0.db3', 'monday_1.db3']
    assert 'does not exist' in page.get('folder', expect=400, path=str(tmp_path / 'nope'))['error']


def test_opening_a_bag_gives_an_overview(page, tmp_path):
    mixed_bag(tmp_path / 'run' / 'run_0.db3')
    bag = page.open(tmp_path / 'run')
    assert (bag['name'], bag['messages'], bag['distro'], bag['files']) == ('run', 600, 'humble', ['run_0.db3'])
    assert bag['start'].startswith('2023-11-14T22:13:20') and bag['seconds'] == pytest.approx(1.99, abs=0.001)
    topics = {t['name']: t for t in bag['topics']}
    assert [topics[n]['source'] for n in ('/robot/pose', '/chatter', '/wheel')] == ['built-in', 'built-in', 'unknown']
    assert topics['/robot/pose']['messages'] == 200 and topics['/robot/pose']['rate'] == pytest.approx(100)
    assert 'missing' in bag['metadata'][0] and not bag['repair']
    assert bag['out'] == str(tmp_path / 'run_export')


def test_a_bag_that_cannot_be_opened_explains_why(page, tmp_path):
    (tmp_path / 'empty').mkdir()
    page.post('open', path=str(tmp_path / 'empty'))
    assert 'No .db3 files' in page.wait('failed')['error']
    bag = page.open(pose_bag(tmp_path / 'good.db3'))
    page.post('open', path=str(tmp_path / 'nope'))
    assert 'does not exist' in page.wait('failed')['error']
    assert page.get('bag')['name'] == bag['name']  # the open bag stays open


def test_activity_shows_when_each_topic_was_recorded(page, tmp_path):
    messages = [(0, T0 + i * 10**8, pose(i)) for i in range(100)] + [(1, T0 + i * 10**8, Cdr().string('x').done()) for i in range(50, 60)]
    page.open(make_db(tmp_path / 'b.db3', [tuple(POSE), tuple(CHAT)], messages))
    got = page.get('activity')
    assert [sum(t) for t in got['topics']] == [100, 10]
    busy = [i / got['bins'] for i, n in enumerate(got['topics'][1]) if n]
    assert 0.49 < busy[0] < 0.52 and 0.58 < busy[-1] < 0.61


def test_topics_with_one_message_or_none(page, tmp_path):
    bag = page.open(make_db(tmp_path / 'b.db3', [tuple(POSE), tuple(CHAT)], [(0, T0, pose(0))]))
    assert bag['seconds'] == 0 and [t['messages'] for t in bag['topics']] == [1, 0]
    assert [sum(t) for t in page.get('activity')['topics']] == [1, 0]
    assert page.export([POSE], tmp_path / 'out')['result']['messages'] == 1


# Exporting

def test_the_shown_command_does_the_same_export(page, tmp_path, run):
    page.open(mixed_bag(tmp_path / 'my run' / 'run_0.db3'))
    done = page.export([POSE, WHEEL], tmp_path / 'from page', formats=['csv', 'jsonl'], start='0.5', end='1.25', binary='skip')['result']
    assert done['messages'] == 151 and done['out'] == str(tmp_path / 'from page') and done['guessed'] == ['/wheel']
    assert {t['topic']: t['exported'] for t in done['topics']} == {'/robot/pose': 76, '/wheel': 75}
    words = command_words(done['command'])
    assert words[1].endswith('ros2bag2csv.py')
    words[words.index('-o') + 1] = str(tmp_path / 'from command')
    run(*words[2:])
    made = tables(tmp_path / 'from page')
    assert len(made) == 5 and made == tables(tmp_path / 'from command')


def test_the_command_can_be_seen_before_the_export(page, tmp_path):
    page.open(mixed_bag(tmp_path / 'b.db3', 60))
    body = {'topics': [CHAT], 'formats': ['jsonl'], 'out': str(tmp_path / 'out')}
    seen = page.post('command', **body)['command']
    assert '-t /chatter' in seen and not (tmp_path / 'out').exists()
    assert page.export(out=body.pop('out'), **body)['result']['command'] == seen


@pytest.mark.parametrize('options', [
    {}, {'formats': ['jsonl']}, {'guess': False}, {'binary': 'hex'}, {'array_columns': 2}, {'topics': [CHAT]}, {'topics': [POSE, CHAT, WHEEL]}])
def test_every_option_reaches_the_command(page, tmp_path, run, options):
    page.open(mixed_bag(tmp_path / 'b.db3', 60))
    done = page.export(options.pop('topics', [POSE, WHEEL]), tmp_path / 'a', **options)['result']
    words = command_words(done['command'])
    words[words.index('-o') + 1] = str(tmp_path / 'b')
    run(*words[2:])
    assert tables(tmp_path / 'a') == tables(tmp_path / 'b')


@pytest.mark.parametrize('names', [['/a', '/b', '/c'], ['/a', '/b'], ['/a']])
def test_topics_without_messages_are_reported_as_by_the_command(page, tmp_path, run, names):
    text = 'std_msgs/msg/String'
    page.open(make_db(tmp_path / 'b.db3', [(n, text) for n in ('/a', '/b', '/c', '/silent')], [(i % 3, T0 + i, Cdr().string('x').done()) for i in range(9)]))
    words = command_words(page.export([[n, text] for n in names], tmp_path / 'a')['result']['command'])
    words[words.index('-o') + 1] = str(tmp_path / 'b')
    run(*words[2:])
    reports = [json.loads((tmp_path / x / 'export_report.json').read_text())['topics'] for x in 'ab']
    assert reports[0] == reports[1]


def test_folders_with_files_are_not_touched_unless_asked(page, tmp_path):
    bag = page.open(mixed_bag(tmp_path / 'b.db3', 60))
    page.export([CHAT], bag['out'])
    assert page.get('bag')['out'] == str(tmp_path / 'b_export_2')
    refused = page.export([CHAT], bag['out'], state='failed')
    assert refused['taken'] and 'already has files' in refused['error'] and '--force' not in refused['error']
    assert page.export([CHAT], bag['out'], force=True)['result']['messages'] == 60


@pytest.mark.parametrize('options, reason', [
    ({'topics': []}, 'topic'), ({'topics': [['/nope', 'x/msg/Y']]}, '/nope'), ({'formats': []}, 'format'), ({'formats': ['exe']}, 'format'),
    ({'start': 'soon'}, 'soon'), ({'start': '1', 'end': '0.5'}, 'before'), ({'binary': 'x'}, 'binary'), ({'array_columns': 'x'}, 'array')])
def test_impossible_exports_are_explained(page, tmp_path, options, reason):
    page.open(mixed_bag(tmp_path / 'b.db3', 60))
    body = dict({'topics': [CHAT], 'formats': ['csv'], 'out': str(tmp_path / 'out')}, **options)
    assert reason in page.post('export', expect=400, **body)['error']
    assert not (tmp_path / 'out').exists()


def test_a_running_export_can_be_stopped(page, tmp_path, ros2bag2csv, monkeypatch):
    monkeypatch.setattr(ros2bag2csv.Progress, 'pause', 0)
    bag = page.open(mixed_bag(tmp_path / 'b.db3', 40000))
    page.post('export', topics=[POSE, CHAT], formats=['csv', 'jsonl'], out=bag['out'])
    page.post('open', expect=409, path=str(tmp_path / 'b.db3'))
    end = time.time() + 20
    while page.get('job')['label'] != 'Exporting' and time.time() < end:
        time.sleep(0.01)
    job = page.get('job')
    assert job['state'] == 'running' and 0 <= job['done'] <= job['total'] == 80000
    page.post('stop')
    page.wait('stopped')
    assert not list(Path(bag['out']).glob('*.csv'))
    again = page.get('bag')['out']
    assert again != bag['out']
    assert page.export([CHAT], again)['result']['messages'] == 40000


def test_exported_folders_can_be_shown_but_no_others(page, tmp_path, monkeypatch):
    import ros2bag2csv_ui
    shown = []
    monkeypatch.setattr(ros2bag2csv_ui, 'show_folder', lambda path: shown.append(path))
    page.open(mixed_bag(tmp_path / 'b.db3', 60))
    page.post('show', expect=400, path=str(tmp_path))
    page.export([CHAT], tmp_path / 'out')
    page.post('show', path=str(tmp_path / 'out'))
    assert shown == [str(tmp_path / 'out')]


# Damaged bags

def test_a_damaged_bag_is_repaired_on_opening(page, tmp_path):
    path = mixed_bag(tmp_path / 'crash.db3', 2000)
    raw = path.read_bytes()
    path.write_bytes(raw[:len(raw) * 2 // 3])
    bag = page.open(path)
    assert 'cut off' in bag['damage'][0] and any('recovered' in line for line in bag['repair']) and bag['lost']
    assert 1000 < bag['messages'] < 6000 and bag['repaired_out'] == str(tmp_path / 'crash_recovered')
    page.post('recover', out=bag['repaired_out'])
    done = page.wait()['result']
    assert done['messages'] == bag['messages'] and done['out'] == bag['repaired_out']
    assert page.export([POSE], tmp_path / 'out')['result']['messages'] > 100
    assert path.read_bytes() == raw[:len(raw) * 2 // 3]
    healthy = page.open(tmp_path / 'crash_recovered')
    assert healthy['messages'] == bag['messages'] and not healthy['damage'] and not healthy['metadata']


def test_damage_that_shows_up_later_is_repaired_too(page, tmp_path):
    path = mixed_bag(tmp_path / 'b.db3', 3000)
    db = sqlite3.connect(str(path))
    size = db.execute('PRAGMA page_size').fetchone()[0]
    db.close()
    raw = bytearray(path.read_bytes())
    at = raw.index(b'hello 1500\0') // size * size
    raw[at:at + size] = os.urandom(size)
    path.write_bytes(raw)
    page.open(path)
    page.post('check')
    page.wait()
    bag = page.get('bag')
    assert bag['checked'] and bag['damage'] and bag['lost'] and bag['messages'] < 9000


def test_checking_a_healthy_bag(page, tmp_path):
    assert not page.open(mixed_bag(tmp_path / 'b.db3', 60))['checked']
    page.post('check')
    page.wait()
    bag = page.get('bag')
    assert bag['checked'] and not bag['damage']


def test_a_repaired_copy_never_replaces_the_recording(page, tmp_path):
    (tmp_path / 'run').mkdir()
    path = pose_bag(tmp_path / 'run' / 'run_0.db3', 3000)
    path.write_bytes(path.read_bytes()[:200000])
    before = path.read_bytes()
    page.open(tmp_path / 'run')
    for out in (tmp_path / 'run', tmp_path / 'run' / '..' / 'run'):
        error = page.post('recover', expect=400, out=str(out))['error']
        assert 'already has files' in error and '--force' not in error
    assert path.read_bytes() == before and os.listdir(tmp_path / 'run') == ['run_0.db3']


def test_metadata_can_be_rebuilt(page, tmp_path):
    pose_bag(tmp_path / 'run' / 'run_0.db3')
    assert page.open(tmp_path / 'run')['metadata']
    page.post('metadata')
    assert page.wait()['result']['file'] == str(tmp_path / 'run' / 'metadata.yaml')
    assert not page.get('bag')['metadata'] and (tmp_path / 'run' / 'metadata.yaml').exists()


# Looking at messages

def look(page, topic):
    return page.get('topic', name=topic[0], type=topic[1])


def message(page, topic, **where):
    return page.get('message', name=topic[0], type=topic[1], **where)


def test_a_topic_shows_its_fields_over_time(page, tmp_path):
    page.open(mixed_bag(tmp_path / 'b.db3'))
    view = look(page, POSE)
    fields = {f['path']: f for f in view['fields']}
    y = fields['pose.position.y']
    assert y['type'] == 'float64' and (y['low'], y['high']) == (-99.5, 0) and len(y['values']) == len(view['times']) == 200
    assert view['times'][:2] == [0, 0.01] and y['values'][:3] == [0, -0.5, -1]
    assert fields['header.frame_id']['values'] is None and view['source'] == 'built-in' and not view['names']


def test_stepping_through_the_messages(page, tmp_path):
    make_db(tmp_path / 'run' / 'run_0.db3', [tuple(CHAT), tuple(POSE)], [(i % 2, T0 + i * 10**7, pose(i) if i % 2 else Cdr().string('n%d' % i).done()) for i in range(20)])
    make_db(tmp_path / 'run' / 'run_1.db3', [tuple(POSE), tuple(CHAT)], [(1, T0 + i * 10**7, Cdr().string('n%d' % i).done()) for i in range(20, 24)])
    page.open(tmp_path / 'run')
    seen, m = [], message(page, CHAT, at=0)
    assert m['first'] and m['time'] == 0
    while True:
        seen.append(m['values'][0]['text'])
        if m['last']:
            break
        m = message(page, CHAT, file=m['file'], id=m['id'], step='next')
    assert seen == ['n%d' % i for i in list(range(0, 20, 2)) + [20, 21, 22, 23]]
    assert m['time'] == pytest.approx(0.23)
    back = message(page, CHAT, file=m['file'], id=m['id'], step='previous')
    assert back['values'][0]['text'] == 'n22' and not back['last']
    assert message(page, CHAT, at=1)['last'] and message(page, CHAT, at=0.5)['values'][0]['text'] in ('n12', 'n14', 'n16')


def test_values_are_shown_exactly(page, tmp_path):
    (tmp_path / 'defs' / 'my_msgs' / 'msg').mkdir(parents=True)
    (tmp_path / 'defs' / 'my_msgs' / 'msg' / 'All.msg').write_text(
        'uint64 id\nfloat64 bad\nfloat32 short\nstring text\nfloat64[] few\nfloat64[] many\nuint8[] blob\ngeometry_msgs/Point[] points\nfloat64[36] cov\n')

    def one(i):
        return (Cdr().u64(2**63 + i).f64(math.nan if i else math.inf).f32(0.1).string('<b>"é%d"</b>' % i).u32(3).f64(1, 2, i).u32(60).f64(*range(60))
                .u32(400).raw(bytes(400)).u32(2).f64(1, 2, 3, 4, 5, i).f64(*[0.0] * 35, 7.0).done())
    page.open(make_db(tmp_path / 'b.db3', [('/all', 'my_msgs/msg/All')], [(0, T0 + i, one(i)) for i in range(8)]))
    page.post('definitions', path=str(tmp_path / 'defs'))
    page.wait()
    topic = ['/all', 'my_msgs/msg/All']
    fields = look(page, topic)['fields']
    values = dict(zip([f['path'] for f in fields], message(page, topic, at=1)['values']))
    assert values['id']['text'] == str(2**63 + 7) and values['bad']['text'] == 'NaN' and values['short']['text'] == '0.1'
    assert values['text']['text'] == '<b>"é7"</b>'
    assert [values['few[%d]' % i]['text'] for i in range(3)] == ['1.0', '2.0', '7.0']
    assert values['many']['text'].startswith('60 elements') and values['blob']['text'] == '400 bytes'
    assert values['points']['text'] == '2 elements' and 'z 7.0' in values['points']['block']
    assert values['cov']['text'].startswith('36 elements') and '7.0' in values['cov']['block']


def test_a_list_that_changes_its_length_is_shown_completely(page, tmp_path):
    names = [('/j', 'std_msgs/msg/Float64MultiArray')]
    sizes = [3] * 1000
    sizes[501] = 5
    page.open(make_db(tmp_path / 'b.db3', names, [
        (0, T0 + i * 1000, Cdr().u32(0).u32(0).u32(n).f64(*range(n)).done()) for i, n in enumerate(sizes)]))
    assert 'data[2]' in [f['path'] for f in look(page, names[0])['fields']]
    m = message(page, names[0], file=0, id=501, step='next')
    assert m['fields_changed']
    fields = look(page, names[0])['fields']
    assert dict(zip([f['path'] for f in fields], message(page, names[0], file=0, id=501, step='next')['values']))['data']['text'].startswith('5 elements')


def test_images_are_shown(page, tmp_path):
    image = Cdr().header(T0, 'cam').u32(2, 3).string('rgb8').u8(0).u32(9).u32(18).raw(bytes(range(18))).done()
    topic = ['/cam', 'sensor_msgs/msg/Image']
    page.open(make_db(tmp_path / 'b.db3', [tuple(topic)], [(0, T0, image)]))
    m = message(page, topic, at=0)
    assert m['image']
    status, headers, data = page.request('GET', '/api/image?' + urlencode({'name': topic[0], 'type': topic[1], 'file': m['file'], 'id': m['id']}))
    assert status == 200 and headers['Content-Type'] == 'image/png' and data.startswith(b'\x89PNG')


def test_messages_that_do_not_decode_show_their_bytes(page, tmp_path):
    messages = [(0, T0 + i, pose(i) if i != 5 else pose(i)[:30]) for i in range(40)]
    page.open(make_db(tmp_path / 'b.db3', [tuple(POSE)], messages))
    m = message(page, POSE, file=0, id=5, step='next')
    assert 'shorter' in m['error'] and m['hex'] == pose(5)[:30].hex()


# Types without a definition

def test_guessed_fields_can_be_named(page, tmp_path, run):
    bag = page.open(mixed_bag(tmp_path / 'b.db3'))
    view = look(page, WHEEL)
    assert view['source'] == 'guessed'
    state = next(n for n in view['names'] if '"RUN"' in n['note'])
    assert 'header' not in [n['field'] for n in view['names']]
    names = {'my_robot_msgs/msg/WheelState': {state['field']: 'drive_state'}}
    page.post('names', name=WHEEL[0], type=WHEEL[1], names=names)
    page.wait()
    view = look(page, WHEEL)
    assert 'drive_state' in [f['path'] for f in view['fields']] and 'drive_state' in [n['field'] for n in view['names']]
    done = page.export([WHEEL], bag['out'])['result']
    assert read_csv(Path(bag['out']) / 'wheel.csv')[0]['drive_state'] == 'IDLE' and not done['guessed']
    words = command_words(done['command'])
    words[words.index('-o') + 1] = str(tmp_path / 'again')
    run(*words[2:])
    assert (tmp_path / 'again' / 'wheel.csv').read_bytes() == (Path(bag['out']) / 'wheel.csv').read_bytes()
    # the names are still there the next time, and can be changed again
    assert next(t for t in page.open(tmp_path / 'b.db3')['topics'] if t['name'] == '/wheel')['source'] == 'your files'
    page.post('names', name=WHEEL[0], type=WHEEL[1], names={'my_robot_msgs/msg/WheelState': {'drive_state': 'mode'}})
    page.wait()
    assert 'mode' in [f['path'] for f in look(page, WHEEL)['fields']]


@pytest.mark.parametrize('name, reason', [('Drive State', 'lower case'), ('9x', 'lower case'), ('header', 'twice'), ('a__b', 'lower case'), ('', 'lower case'), ('bool', 'reserved')])
def test_bad_field_names_are_refused(page, tmp_path, name, reason):
    page.open(mixed_bag(tmp_path / 'b.db3'))
    field = look(page, WHEEL)['names'][-1]['field']
    got = page.post('names', expect=400, name=WHEEL[0], type=WHEEL[1], names={'my_robot_msgs/msg/WheelState': {field: name}})
    assert reason in got['error'] and not (tmp_path / 'b_definitions').exists()


def test_names_never_replace_a_file_somebody_wrote(page, tmp_path):
    mine = tmp_path / 'b_definitions' / 'my_robot_msgs' / 'msg' / 'WheelState.msg'
    mine.parent.mkdir(parents=True)
    mine.write_text('float64 something_else\n')
    page.open(mixed_bag(tmp_path / 'b.db3'))
    field = look(page, WHEEL)['names'][-1]['field']
    got = page.post('names', expect=400, name=WHEEL[0], type=WHEEL[1], names={'my_robot_msgs/msg/WheelState': {field: 'speed'}})
    assert 'WheelState.msg' in got['error'] and mine.read_text() == 'float64 something_else\n'


def test_a_folder_with_definitions_can_be_added(page, tmp_path):
    folder = tmp_path / 'ws' / 'src' / 'my_robot_msgs' / 'msg'
    folder.mkdir(parents=True)
    (folder / 'WheelState.msg').write_text('std_msgs/Header header\nfloat64 angle\nfloat64 speed\nuint8 gear\nfloat32 volts\nint32 ticks\nstring state\n')
    (tmp_path / 'empty').mkdir()
    page.open(mixed_bag(tmp_path / 'b.db3'))
    page.post('definitions', path=str(tmp_path / 'empty'))
    assert 'No .msg' in page.wait('failed')['error']
    page.post('definitions', path=str(tmp_path / 'ws'))
    assert page.wait()['result'] == {'found': ['my_robot_msgs/msg/WheelState'], 'missing': []}
    bag = page.get('bag')
    assert bag['definitions'] == [str(tmp_path / 'ws')] and next(t for t in bag['topics'] if t['name'] == '/wheel')['source'] == 'your files'
    assert 'speed' in [f['path'] for f in look(page, WHEEL)['fields']]


# The program

def test_the_program_prints_its_address_and_cleans_up(tmp_path):
    path = mixed_bag(tmp_path / 'crash.db3', 2000)
    path.write_bytes(path.read_bytes()[:100000])
    (tmp_path / 'tmp').mkdir()
    env = dict(os.environ, TMPDIR=str(tmp_path / 'tmp'), PYTHONDONTWRITEBYTECODE='1')
    p = subprocess.Popen([sys.executable, str(SCRIPT), str(path), '--no-browser', '--port', '0'], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, env=env, text=True,
                         creationflags=getattr(subprocess, 'CREATE_NEW_PROCESS_GROUP', 0))
    try:
        line = next(line for line in p.stdout if 'http://' in line)
        address, key = line.split('http://127.0.0.1:')[1].split()[0].split('/#')
        connection = http.client.HTTPConnection('127.0.0.1', int(address), timeout=10)
        end, state = time.time() + 20, None
        while time.time() < end and not (state and state['bag']):
            connection.request('GET', '/api/state', headers={'X-Key': key})
            state = json.loads(connection.getresponse().read())
            time.sleep(0.05)
        assert state['bag']['damage'] and list((tmp_path / 'tmp').iterdir())
    finally:
        p.send_signal(getattr(signal, 'CTRL_BREAK_EVENT', signal.SIGTERM))
        rest = p.communicate(timeout=10)[0]
    assert p.returncode == 0 and 'Traceback' not in rest
    assert not list((tmp_path / 'tmp').iterdir())


def test_a_busy_port_is_no_problem(ros2bag2csv):
    import ros2bag2csv_ui
    first = ros2bag2csv_ui.make_server(0)
    second = ros2bag2csv_ui.make_server(first.server_address[1])
    assert second.server_address[1] != first.server_address[1]
    for server in (first, second):
        server.server_close()
        server.session.close()
    ros2bag2csv.Progress.watch = None


def test_a_constant_covariance_takes_one_row(page, tmp_path):
    def imu(i, moving):
        return Cdr().header(T0 + i, 'imu').f64(0, 0, 0, 1).f64(*[0.5] * 9).f64(i, 0, 0).f64(*[float(moving * i)] * 9).f64(0, 0, 9.81).f64(*[0.0] * 9).done()
    topic = ['/imu', 'sensor_msgs/msg/Imu']
    page.open(make_db(tmp_path / 'b.db3', [tuple(topic)], [(0, T0 + i, imu(i, 1)) for i in range(30)]))
    paths = [f['path'] for f in look(page, topic)['fields']]
    assert 'orientation_covariance' in paths and 'angular_velocity_covariance[8]' in paths and 'angular_velocity.x' in paths


def test_rebuilt_metadata_keeps_the_check_and_the_definitions(page, tmp_path):
    folder = tmp_path / 'msgs' / 'my_pkg' / 'msg'
    folder.mkdir(parents=True)
    (folder / 'Level.msg').write_text('float64 level\n')
    (tmp_path / 'bag').mkdir()
    page.open(make_db(tmp_path / 'bag' / 'b.db3', [('/level', 'my_pkg/msg/Level')], [(0, T0 + i, Cdr().f64(i).done()) for i in range(30)]))
    for what, body in (('check', {}), ('definitions', {'path': str(tmp_path / 'msgs')}), ('metadata', {})):
        page.post(what, **body)
        page.wait()
    bag = page.get('bag')
    assert bag['checked'] and bag['definitions'] and not bag['metadata']
    assert look(page, ['/level', 'my_pkg/msg/Level'])['fields'][0]['path'] == 'level'


@pytest.mark.parametrize('missing', ['ros2bag2csv.py', 'ros2bag2csv_ui.html'])
def test_a_missing_file_is_named(tmp_path, missing):
    for name in {'ros2bag2csv.py', 'ros2bag2csv_ui.py', 'ros2bag2csv_ui.html'} - {missing}:
        (tmp_path / name).write_bytes(SCRIPT.with_name(name).read_bytes())
    p = subprocess.run([sys.executable, str(tmp_path / 'ros2bag2csv_ui.py'), '--no-browser', '--port', '0'], stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                       universal_newlines=True, timeout=5)
    assert p.returncode == 1 and missing in p.stdout and str(tmp_path) in p.stdout and 'Traceback' not in p.stdout


# .mcap bags

def test_folders_show_mcap_bags(page, tmp_path):
    pose_mcap(tmp_path / 'runs' / 'new' / '0_new_2026_12_24-15_10_58.mcap')
    pose_mcap(tmp_path / 'runs' / 'new' / '1_new_2026_12_24-15_11_58.mcap')
    pose_mcap(tmp_path / 'runs' / 'loose.mcap')
    got = page.get('folder', path=str(tmp_path / 'runs'))
    assert {e['name']: (e['kind'], e['files']) for e in got['entries']} == {'new': ('bag', 2), 'loose.mcap': ('bag', 1)}
    assert page.get('folder', path=str(tmp_path / 'runs' / 'new'))['is_bag']


def test_an_mcap_bag_can_be_looked_at_like_any_other(page, tmp_path, run):
    messages = [m for i in range(200) for m in (
        (0, T0 + i * 10**7, pose(i)), (1, T0 + i * 10**7 + 5, Cdr().string('hello %d' % i).done()), (2, T0 + i * 10**7 + 9, imu_like(i)))]
    topics = [tuple(POSE), tuple(CHAT), tuple(WHEEL)]
    seen = []
    for path in make_db(tmp_path / 'a' / 'run_0.db3', topics, messages), make_mcap(tmp_path / 'b' / 'run_0.mcap', topics, messages, compression=''):
        bag = page.open(path)
        activity = page.get('activity')
        topic = page.get('topic', name=POSE[0], type=POSE[1])
        steps, at = [], page.get('message', name=CHAT[0], type=CHAT[1], at=0)
        while len(steps) < 5:
            steps.append((at['id'], at['iso'], at['values'], at['first'], at['last']))
            at = page.get('message', name=CHAT[0], type=CHAT[1], file=at['file'], id=at['id'], step='next')
        result = page.export([POSE, CHAT, WHEEL], tmp_path / (path.parent.name + '_out'))['result']
        seen.append((bag['messages'], bag['start'], bag['seconds'], bag['topics'], activity, topic, steps, result['messages'], result['guessed']))
    assert seen[0] == seen[1]
    assert tables(tmp_path / 'a_out') == tables(tmp_path / 'b_out')


def test_stepping_through_a_topic_with_two_channels_follows_the_time(page, tmp_path):
    page.open(make_mcap(tmp_path / 'b_0.mcap', [tuple(CHAT), tuple(CHAT)], [(i % 2, T0 + i * 10**8, Cdr().string('n%d' % i).done()) for i in range(12)]))
    at = page.get('message', name=CHAT[0], type=CHAT[1], at=0)
    seen = [at['time']]
    while not at['last']:
        at = page.get('message', name=CHAT[0], type=CHAT[1], file=at['file'], id=at['id'], step='next')
        seen.append(at['time'])
    assert seen == pytest.approx([i / 10 for i in range(12)])


@pytest.mark.parametrize('compression', ['', 'zstd'])
def test_a_damaged_mcap_bag_is_repaired_on_opening_and_can_be_saved(page, tmp_path, compression):
    if compression:
        pytest.importorskip('compression.zstd')
    path = pose_mcap(tmp_path / 'crash.mcap', count=500, compression=compression)
    raw = path.read_bytes()
    path.write_bytes(raw[:len(raw) * 2 // 3])
    bag = page.open(path)
    assert 'end of the file is missing' in bag['damage'][0] and any('recovered' in line for line in bag['repair']) and bag['lost']
    page.post('recover', out=bag['repaired_out'])
    assert page.wait()['result']['messages'] == bag['messages'] == len(read_mcap(tmp_path / 'crash_recovered' / 'crash.mcap'))
    assert page.export([POSE], tmp_path / 'out')['result']['messages'] > 200
    assert path.read_bytes() == raw[:len(raw) * 2 // 3]
    healthy = page.open(tmp_path / 'crash_recovered')
    assert healthy['messages'] == bag['messages'] and not healthy['damage'] and not healthy['metadata'] and not healthy['notes']


def test_damage_in_an_mcap_bag_that_shows_up_later_is_repaired_too(page, tmp_path):
    path = pose_mcap(tmp_path / 'b.mcap', count=500)
    raw = bytearray(path.read_bytes())
    at = raw.index(b'hello 250\0')
    raw[at - 60:at + 200] = os.urandom(260)
    path.write_bytes(raw)
    page.open(path)
    page.post('check')
    page.wait()
    bag = page.get('bag')
    assert bag['checked'] and bag['damage'] and bag['lost'] and 990 < bag['messages'] < 1000


def test_topics_that_are_not_ros_2_data_are_named(page, tmp_path, run):
    path = make_mcap(tmp_path / 'b.mcap', [tuple(POSE), ('/status', 'Status')], [(0, T0, pose(0)), (1, T0 + 5, b'{}')], encodings={1: 'json'})
    bag = page.open(path)
    assert any('/status (json)' in line for line in bag['remarks']) and not bag['notes'] and not bag['damage']
    assert [t['name'] for t in bag['topics']] == [POSE[0]]
    page.export([POSE], tmp_path / 'one')
    run('export', path, '-o', tmp_path / 'two')
    one, two = (json.loads((tmp_path / n / 'export_report.json').read_text())['left_out'] for n in ('one', 'two'))
    assert one == two == [{'topic': '/status', 'encoding': 'json'}]


# A folder for all exports

def test_exports_can_go_to_a_folder_of_their_own(page, tmp_path):
    page.open(pose_bag(tmp_path / 'run.db3'))
    target = tmp_path / 'all exports' / 'csv'
    assert page.get('bag', target=str(target))['out'] == str(target / 'run_export')
    page.export([POSE, CHAT], target / 'run_export')
    assert page.get('bag', target=str(target))['out'] == str(target / 'run_export_2')
    assert page.get('bag')['out'] == str(tmp_path / 'run_export')  # nothing is kept on this side
    assert page.get('bag', target='')['out'] == str(tmp_path / 'run_export')


# Many bags

def field(tmp_path, count=5):
    for name in ('monday/run_1/run_1_0.db3', 'monday/run_1/run_1_1.db3', 'tuesday/run_1/run_1_0.db3', 'loose.db3'):
        pose_bag(tmp_path / 'field' / name, count)
    return tmp_path / 'field'


def batch(page, root, bags=None, **options):
    page.post('find', path=str(root))
    found = page.wait()['result']['found']
    paths = [b['path'] for b in found['bags'] if bags is None or b['title'] in bags]
    return dict({'bags': paths, 'target': None, 'formats': ['csv']}, **options)


def states(job):
    return {r['title']: r['state'] for r in job['result']['bags']}


@pytest.mark.parametrize('what', ['find', 'open'])
def test_a_folder_with_bags_below_it_gives_a_list(page, tmp_path, what):
    root = field(tmp_path)
    page.post(what, path=str(root))
    found = page.wait()['result']['found']
    assert found['root'] == str(root) and not found['left_out']
    assert [b['title'] for b in found['bags']] == ['loose.db3', 'monday/run_1', 'tuesday/run_1']
    assert found['bags'][-2]['files'] == 2 and found['bags'][-1]['size'] == (root / 'tuesday' / 'run_1' / 'run_1_0.db3').stat().st_size
    assert page.get('state')['found'] == found and page.get('state')['bag'] is None
    page.open(root / 'monday' / 'run_1')
    assert page.get('state')['found'] is None


def test_a_folder_with_loose_files_only_still_opens_as_one_bag(page, tmp_path):
    for name in ('morning.db3', 'evening.db3'):
        pose_bag(tmp_path / 'day' / name, 5)
    (tmp_path / 'day' / 'notes').mkdir()
    assert page.open(tmp_path / 'day')['messages'] == 20 and page.get('state')['found'] is None


def test_a_folder_without_bags(page, tmp_path):
    (tmp_path / 'x' / 'new').mkdir(parents=True)
    page.post('find', path=str(tmp_path / 'x'))
    assert 'No .db3 or .mcap bags' in page.wait('failed')['error']
    page.post('open', path=str(tmp_path / 'x'))
    assert 'no .mcap files' in page.wait('failed')['error']
    page.post('batch', expect=400, bags=['/x'], target=None, formats=['csv'])


def test_many_bags_are_exported_with_a_line_for_each(page, tmp_path):
    root = field(tmp_path)
    (root / 'broken.db3').write_text('nothing useful')
    page.post('batch', **batch(page, root, target=str(tmp_path / 'out')))
    job = page.wait()
    assert states(job) == {'broken.db3': 'failed', 'loose.db3': 'done', 'monday/run_1': 'done', 'tuesday/run_1': 'done'}
    line = job['result']['bags'][2]
    assert line['out'] == str(tmp_path / 'out' / 'monday' / 'run_1_export') and line['messages'] == 20 and line['complete'] and Path(line['out'], 'chatter.csv').exists()
    assert job['result']['bags'][0]['notes'] and job['result']['folder'] == str(tmp_path / 'out') and job['result']['count'] == 4


def test_mcap_bags_are_in_the_list_too(page, tmp_path, run):
    root = field(tmp_path)
    pose_mcap(root / 'new' / '0_new_2026_12_24-15_10_58.mcap', 5)
    make_mcap(root / 'mixed.mcap', [tuple(POSE), ('/status', 'Status')], [(0, T0, pose(0)), (1, T0 + 5, b'{}')], encodings={1: 'json'})
    page.post('open', path=str(root))
    assert [b['title'] for b in page.wait()['result']['found']['bags']] == ['loose.db3', 'mixed.mcap', 'monday/run_1', 'new', 'tuesday/run_1']
    body = batch(page, root, target=str(tmp_path / 'out'))
    page.post('batch', **body)
    job = page.wait()
    assert states(job) == {'loose.db3': 'done', 'mixed.mcap': 'incomplete', 'monday/run_1': 'done', 'new': 'done', 'tuesday/run_1': 'done'}
    assert (tmp_path / 'out' / 'new_export' / 'chatter.csv').exists()
    got = page.post('batch-command', **body)
    assert {e[0] for e in got['earlier'].values()} == {'same'} and '/status (json)' in got['earlier'][str(root / 'mixed.mcap')][1]
    assert run(*command_words(got['command'])[2:])[0] == 3  # the same command finds the same exports


def test_an_mcap_export_in_the_window_counts_as_done(page, tmp_path):
    path = make_mcap(tmp_path / 'x' / 'mixed.mcap', [tuple(POSE), tuple(CHAT), ('/status', 'Status')],
                     [(0, T0, pose(0)), (1, T0 + 5, Cdr().string('hi').done()), (2, T0 + 9, b'{}')], encodings={2: 'json'})
    page.open(path)
    page.export([POSE, CHAT], tmp_path / 'x' / 'mixed_export')
    earlier = page.post('batch-command', **batch(page, tmp_path / 'x'))['earlier']
    assert earlier[str(path)][0] == 'same' and '/status (json)' in earlier[str(path)][1]


def test_only_chosen_bags_are_exported_next_to_themselves(page, tmp_path):
    root = field(tmp_path)
    page.post('batch', **batch(page, root, ['loose.db3', 'monday/run_1']))
    assert states(page.wait()) == {'loose.db3': 'done', 'monday/run_1': 'done'}
    assert (root / 'loose_export').is_dir() and (root / 'monday' / 'run_1_export').is_dir() and not (root / 'tuesday' / 'run_1_export').exists()


def test_earlier_exports_are_known_before_the_start(page, tmp_path):
    root = field(tmp_path)
    page.post('batch', **batch(page, root, ['loose.db3']))
    page.wait()
    (root / 'monday' / 'run_1_export').mkdir()
    (root / 'monday' / 'run_1_export' / 'mine.txt').write_text('x')
    body = batch(page, root)
    earlier = page.post('batch-command', **body)['earlier']
    assert {Path(p).name: e[0] for p, e in earlier.items()} == {'loose.db3': 'same', 'run_1': 'taken'}
    assert {e[0] for e in page.post('batch-command', **dict(body, formats=['jsonl']))['earlier'].values()} == {'taken'}
    assert not page.post('batch-command', **dict(body, target=str(tmp_path / 'elsewhere')))['earlier']
    page.post('batch', **body)
    assert states(page.wait()) == {'loose.db3': 'before', 'monday/run_1': 'taken', 'tuesday/run_1': 'done'}
    page.post('batch', **dict(body, force=True))
    assert set(states(page.wait()).values()) == {'done'}


def test_an_earlier_export_with_something_missing_says_so(page, tmp_path):
    path = pose_bag(tmp_path / 'x' / 'crash.db3', 3000)
    path.write_bytes(path.read_bytes()[:-60000])
    body = batch(page, tmp_path / 'x')
    page.post('batch', **body)
    assert states(page.wait()) == {'crash.db3': 'incomplete'}
    kind, why, complete = page.post('batch-command', **body)['earlier'][str(path)]
    assert kind == 'same' and 'repaired copy' in why and not complete


def test_an_earlier_export_with_a_guessed_layout_still_says_so(page, tmp_path):
    path = make_db(tmp_path / 'x' / 'w.db3', [tuple(WHEEL)], [(0, T0 + i * 10**7, imu_like(i)) for i in range(60)])
    body = batch(page, tmp_path / 'x')
    page.post('batch', **body)
    page.wait()
    kind, why, complete = page.post('batch-command', **body)['earlier'][str(path)]
    assert kind == 'same' and 'check the values' in why and complete


def test_the_list_says_where_an_export_goes(page, tmp_path):
    pose_mcap(tmp_path / 'x' / 'monday' / 'run' / 'run_0.mcap', 3)
    pose_bag(tmp_path / 'x' / 'monday' / 'run' / 'run_0.db3', 3)
    (tmp_path / 'x' / 'monday' / 'run' / 'metadata.yaml').write_text('rosbag2_bagfile_information:\n  relative_file_paths:\n    - run_0.mcap\n')
    page.post('find', path=str(tmp_path / 'x'))
    bags = page.wait()['result']['found']['bags']
    assert {b['title']: b['place'] for b in bags} == {'monday/run': 'monday/run_export', 'monday/run/run_0.db3': 'monday/run_0_export'}
    body = batch(page, tmp_path / 'x', target=str(tmp_path / 'out'))
    page.post('batch', **body)
    assert {r['title']: r['out'] for r in page.wait()['result']['bags']} == {b['title']: str(tmp_path / 'out' / b['place']) for b in bags}


def test_a_folder_that_lost_its_recording_is_named(page, tmp_path):
    (tmp_path / 'x' / 'run').mkdir(parents=True)
    (tmp_path / 'x' / 'run' / 'metadata.yaml').write_text('rosbag2_bagfile_information:\n  relative_file_paths:\n    - run_0.mcap\n')
    page.post('open', path=str(tmp_path / 'x'))
    assert 'no recording: run' in page.wait('failed')['error']
    pose_bag(tmp_path / 'x' / 'ok.db3', 3)
    page.post('find', path=str(tmp_path / 'x'))
    assert 'no recording: run' in page.wait()['result']['found']['left_out'][0]


@pytest.mark.skipif(os.name == 'nt', reason='Windows does not move a file that is open')
def test_the_list_opens_after_the_open_bag_was_moved(page, tmp_path):
    path = pose_bag(tmp_path / 'inbox' / 'run.db3', 5)
    page.open(path)
    (tmp_path / 'day').mkdir()
    path.rename(tmp_path / 'day' / 'run.db3')
    body = batch(page, tmp_path / 'day')
    assert page.get('state')['bag'] is None
    page.post('batch', **body)
    assert states(page.wait()) == {'run.db3': 'done'}


def test_a_bag_that_grows_while_the_list_is_shown(page, tmp_path):
    folder = tmp_path / 'x' / 'run'
    pose_bag(folder / 'run_0.db3', 5)
    body = batch(page, tmp_path / 'x')

    def known():
        return page.post('batch-command', **body)['earlier'].get(str(folder), ['nothing'])[0]
    page.post('batch', **body)
    page.wait()
    assert known() == 'same'
    pose_bag(folder / 'run_1.db3', 5)
    assert known() == 'taken'
    page.post('batch', **body)
    assert states(page.wait()) == {'run': 'taken'}
    page.post('batch', **dict(body, force=True))
    assert page.wait()['result']['bags'][0]['messages'] == 20 and known() == 'same'


@pytest.mark.skipif(not getattr(os, 'getuid', lambda: 0)(), reason='root may read everything')
def test_a_closed_folder_does_not_hide_the_others(page, tmp_path):
    root = field(tmp_path)
    body = batch(page, root)
    page.post('batch', **body)
    page.wait()
    closed = root / 'loose_export'
    closed.chmod(0)
    try:
        got = page.post('batch-command', **body)
    finally:
        closed.chmod(0o755)
    kinds = {Path(p).name if 'loose' in p else p.split(os.sep)[-2]: e for p, e in got['earlier'].items()}
    assert kinds['loose.db3'][0] == 'taken' and str(closed) in kinds['loose.db3'][1]
    assert kinds['monday'][0] == kinds['tuesday'][0] == 'same' and got['command']


def test_the_result_says_for_which_settings_it_is(page, tmp_path):
    body = batch(page, field(tmp_path), binary='skip')
    page.post('batch', **body)
    assert page.wait()['result']['settings'] == {k: v for k, v in body.items() if k not in ('bags', 'force')}


def test_definitions_that_change_on_the_disk_later_are_not_claimed(page, tmp_path):
    make_db(tmp_path / 'x' / 'w.db3', [tuple(WHEEL)], [(0, T0 + i * 10**7, imu_like(i)) for i in range(60)])
    names = tmp_path / 'x' / 'w_definitions' / 'my_robot_msgs' / 'msg' / 'WheelState.msg'
    names.parent.mkdir(parents=True)
    text = 'std_msgs/Header header\nfloat64 angle\nfloat64 weight\nuint8 mode\nfloat32 volts\nint32 ticks\nstring drive_state\n'
    names.write_text(text)
    page.open(tmp_path / 'x' / 'w.db3')
    names.write_text(text.replace('angle', 'heading'))  # the window still uses the old names
    page.export([WHEEL], tmp_path / 'x' / 'w_export')
    earlier = page.post('batch-command', **batch(page, tmp_path / 'x'))['earlier']
    assert [e[0] for e in earlier.values()] == ['taken']


def test_names_that_are_not_text_or_look_like_an_option(page, tmp_path, run):
    names = ['-x.db3', 'b.db3']
    with contextlib.suppress(OSError, UnicodeError):  # some disks only take UTF-8
        pose_bag(tmp_path / 'x' / os.fsdecode(b'caf\xe9.db3'), 5)
        names.append(os.fsdecode(b'caf\xe9.db3'))
    for name in names[:2]:
        pose_bag(tmp_path / 'x' / name, 5)
    body = batch(page, tmp_path / 'x')
    assert len(body['bags']) == len(names)
    page.post('batch', **body)
    assert states(page.wait()) == dict.fromkeys(names, 'done')
    command = page.post('batch-command', **batch(page, tmp_path / 'x', names[1:], target=str(tmp_path / 'out')))['command']
    assert run(*command_words(command)[2:])[0] == 0
    assert not (tmp_path / 'out' / '-x_export').exists() and (tmp_path / 'out' / 'b_export').exists()


def test_an_export_of_all_topics_in_the_window_counts_as_done(page, tmp_path):
    root = field(tmp_path)
    page.open(root / 'loose.db3')
    page.export([POSE, CHAT], root / 'loose_export')
    page.open(root / 'tuesday' / 'run_1')
    page.export([CHAT], root / 'tuesday' / 'run_1_export')
    earlier = page.post('batch-command', **batch(page, root))['earlier']
    assert {Path(p).name: e[0] for p, e in earlier.items()} == {'loose.db3': 'same', 'run_1': 'taken'}


@pytest.mark.parametrize('options', [{}, {'formats': ['csv', 'jsonl']}, {'binary': 'skip', 'array_columns': 3, 'guess': False}, {'bags': ['tuesday/run_1']}])
def test_the_shown_command_exports_the_same_bags(page, tmp_path, run, options):
    root = field(tmp_path)
    body = batch(page, root, options.pop('bags', None), target=str(tmp_path / 'from page'), **options)
    command = page.post('batch-command', **body)['command']
    page.post('batch', **body)
    assert page.wait()['result']['command'] == command
    words = command_words(command)[2:]
    words[words.index('-o') + 1] = str(tmp_path / 'from command')
    assert run(*words)[0] == 0
    assert tables(tmp_path / 'from page') == tables(tmp_path / 'from command') != {}


@pytest.mark.parametrize('options, reason', [({'bags': []}, 'at least one bag'), ({'formats': []}, 'format'), ({'target': ' '}, 'folder'), ({'binary': 'x'}, 'binary'),
                                             ({'array_columns': 'x'}, 'number'), ({'bags': ['/etc']}, 'at least one bag')])
def test_impossible_batches_are_explained(page, tmp_path, options, reason):
    body = dict(batch(page, field(tmp_path)), **options)
    for what in ('batch-command', 'batch'):
        assert reason in page.post(what, expect=400, **body)['error']


def test_definitions_for_all_bags(page, tmp_path):
    make_db(tmp_path / 'x' / 'w.db3', [tuple(WHEEL)], [(0, T0 + i * 10**7, imu_like(i)) for i in range(60)])
    (tmp_path / 'x' / 'v').mkdir()
    body = batch(page, tmp_path / 'x', msgs=[str(tmp_path / 'x' / 'v')])
    page.post('batch', **body)
    assert 'No .msg' in page.wait('failed')['error']
    (tmp_path / 'x' / 'v' / 'WheelState.msg').write_text(
        'std_msgs/Header header\nfloat64 angle\nfloat64 weight\nuint8 mode\nfloat32 volts\nint32 ticks\nstring drive_state\n')
    page.post('batch', **body)
    page.wait()
    assert read_csv(tmp_path / 'x' / 'w_export' / 'wheel.csv')[0]['drive_state'] == 'IDLE'


def test_a_batch_can_be_stopped_and_continued(page, tmp_path, ros2bag2csv, monkeypatch):
    monkeypatch.setattr(ros2bag2csv.Progress, 'pause', 0)
    root = field(tmp_path)
    pose_bag(root / 'monday' / 'run_9' / 'run_9_0.db3', 60000)
    body = batch(page, root)
    page.post('batch', **body)
    end = time.time() + 20
    while not (page.get('job')['step'] or {}).get('title') == 'monday/run_9':
        assert time.time() < end
    job = page.get('job')
    assert job['step']['number'] == 3 and job['step']['count'] == 4 and 0 < job['step']['before'] < job['step']['all']
    assert states(job) == {'loose.db3': 'done', 'monday/run_1': 'done'}  # known while it runs
    page.post('stop')
    assert states(page.wait('stopped')) == {'loose.db3': 'done', 'monday/run_1': 'done'}
    page.post('batch', **body)
    assert states(page.wait()) == {'loose.db3': 'before', 'monday/run_1': 'before', 'monday/run_9': 'done', 'tuesday/run_1': 'done'}


def test_a_full_disk_ends_the_batch(page, tmp_path, ros2bag2csv, monkeypatch):
    def full(*_):
        raise OSError(28, 'No space left on device')
    body = batch(page, field(tmp_path))
    monkeypatch.setattr(ros2bag2csv, 'export', full)
    page.post('batch', **body)
    job = page.wait()
    assert states(job) == {'loose.db3': 'failed'} and job['result']['full'] and job['result']['count'] == 3


def test_exported_folders_of_a_batch_can_be_shown(page, tmp_path, monkeypatch):
    import ros2bag2csv_ui
    shown = []
    monkeypatch.setattr(ros2bag2csv_ui, 'show_folder', shown.append)
    root = field(tmp_path)
    page.post('batch', **batch(page, root))
    page.wait()
    for path in (root / 'loose_export', root):
        page.post('show', path=str(path))
    page.post('show', expect=400, path=str(root / 'monday'))
    assert shown == [str(root / 'loose_export'), str(root)]


def test_two_windows_do_not_take_each_others_progress(page, tmp_path, ros2bag2csv, monkeypatch):
    import ros2bag2csv_ui
    monkeypatch.setattr(ros2bag2csv.Progress, 'pause', 0)
    page.open(pose_bag(tmp_path / 'long.db3', 60000))
    second = ros2bag2csv_ui.make_server(0)  # the app has a server for each window
    try:
        page.post('export', topics=[POSE, CHAT], formats=['csv'], out=str(tmp_path / 'out'))
        end = time.time() + 20
        while not page.get('job')['done']:
            assert page.get('job')['state'] == 'running' and time.time() < end
        page.post('stop')
        page.wait('stopped')
    finally:
        second.server_close()
