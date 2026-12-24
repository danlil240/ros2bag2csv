"""The guided mode, used through a real (pseudo) terminal the way a person does."""
import json
import os
import re
import select
import shlex
import signal
import sys
import time
from pathlib import Path

import pytest
from bagkit import pose_mcap, T0, Cdr, imu_like, make_db, read_csv

pty = pytest.importorskip('pty')
SCRIPT = Path(__file__).resolve().parent.parent / 'ros2bag2csv.py'
UP, DOWN, LEFT, RIGHT, ENTER, ESC = '\x1b[A', '\x1b[B', '\x1b[D', '\x1b[C', '\r', '\x1b'


class Terminal:
    """Runs the script in a terminal of its own and talks to it."""

    def __init__(self, *args, cwd, rows=40, columns=140, **env):
        self.screen, self.raw, self.seen, self.code = '', '', 0, None
        self.pid, self.fd = pty.fork()
        if not self.pid:
            os.chdir(cwd)
            settings = {k: v for k, v in os.environ.items() if k not in ('AMENT_PREFIX_PATH', 'NO_COLOR', 'LINES', 'COLUMNS')}
            settings.update({'TERM': 'xterm-256color', 'PYTHONIOENCODING': 'utf-8'}, **env)
            os.execve(sys.executable, [sys.executable, str(SCRIPT)] + [str(a) for a in args], settings)
        import fcntl
        import struct
        import termios
        fcntl.ioctl(self.fd, termios.TIOCSWINSZ, struct.pack('HHHH', rows, columns, 0, 0))

    def _read(self, wait):
        if not select.select([self.fd], [], [], wait)[0]:
            return False
        try:
            data = os.read(self.fd, 65536)
        except OSError:
            return False
        text = data.decode('utf-8', 'replace')
        self.raw += text
        self.screen += re.sub(r'\x1b\[[0-9;?]*[A-Za-z]', '', text)
        return bool(data)

    def expect(self, text, seconds=15):
        """Waits until the text shows up after everything that was expected before. Returns what came in between."""
        end = time.time() + seconds
        while text not in self.screen[self.seen:]:
            if time.time() > end or not self._read(max(0.0, min(0.2, end - time.time()))) and self._ended():
                while self._read(0):
                    pass
                if text in self.screen[self.seen:]:
                    break
                pytest.fail('"%s" did not appear. The terminal shows:\n%s' % (text, self.screen[-3000:]))
        start = self.seen
        self.seen = self.screen.index(text, self.seen) + len(text)
        return self.screen[start:self.seen]

    def _ended(self):
        if self.code is None:
            pid, status = os.waitpid(self.pid, os.WNOHANG)
            if pid:
                self.code = os.waitstatus_to_exitcode(status) if hasattr(os, 'waitstatus_to_exitcode') else status >> 8
        return self.code is not None

    def send(self, *keys):
        for k in keys:
            os.write(self.fd, k.encode())
            time.sleep(0.03)

    def finish(self, seconds=10):
        """Waits for the end of the program. Returns its exit code."""
        end = time.time() + seconds
        while not self._ended():
            self._read(0.05)
            if time.time() > end:
                os.kill(self.pid, signal.SIGKILL)
                pytest.fail('the program did not end. The terminal shows:\n' + self.screen[-3000:])
        while self._read(0):
            pass
        assert 'Traceback' not in self.screen, self.screen
        return self.code


def small_bag(path, count=30, **extra):
    messages = []
    for i in range(count):
        messages.append((0, T0 + i * 10**8, Cdr().f64(i * 0.5).done()))
        messages.append((1, T0 + i * 10**8 + 5, Cdr().string('state %d' % i).done()))
        messages.append((2, T0 + i * 10**8 + 9, Cdr().i32(i * i).done()))
    return make_db(path, [('/speed', 'std_msgs/msg/Float64'), ('/state', 'std_msgs/msg/String'), ('/count', 'std_msgs/msg/Int32')],
                   messages, **extra)


def test_everything_is_exported_with_the_enter_key_alone(tmp_path):
    small_bag(tmp_path / 'drive.db3')
    t = Terminal(cwd=tmp_path)
    t.expect('drive.db3')
    t.send(ENTER)
    t.expect('/speed')
    t.expect('What do you want to do?')
    t.send(ENTER)
    t.expect('Everything')
    t.send(ENTER)
    t.expect('Exported 90 messages from 3 topics')
    t.expect('What do you want to do?')
    t.send('q')
    assert t.finish() == 0
    assert [float(r['data']) for r in read_csv(tmp_path / 'drive_export' / 'speed.csv')] == [i * 0.5 for i in range(30)]


def test_topics_format_and_time_can_be_chosen_and_the_shown_command_does_the_same(tmp_path, run):
    small_bag(tmp_path / 'my drive.db3')
    t = Terminal('my drive.db3', cwd=tmp_path)
    t.expect('What do you want to do?')
    t.send(ENTER)
    t.expect('Everything')
    t.send(DOWN, ENTER)
    t.expect('Which topics?')
    t.send(DOWN, ' ', ENTER)  # everything is ticked at first, this leaves out /state
    t.expect('Which format?')
    t.send(DOWN, ENTER)
    t.expect('Which part of the recording?')
    t.send(DOWN, ENTER)
    t.expect('From')
    t.send('1', ENTER)
    t.expect('To')
    t.send('2', ENTER)
    t.expect('Output folder')
    t.send(ENTER)
    t.expect('Exported 21 messages from 2 topics')
    t.expect('ros2bag2csv.py export')
    t.expect('What do you want to do?')
    line = next(s for s in t.screen.splitlines() if 'ros2bag2csv.py export' in s)
    t.send('q')
    assert t.finish() == 0
    out = tmp_path / 'my drive_export'
    first = {p.name: p.read_bytes() for p in out.glob('*.jsonl')}
    assert sorted(first) == ['count.jsonl', 'speed.jsonl']
    assert json.loads(first['speed.jsonl'].splitlines()[0])['msg']['data'] == 5.0
    words = shlex.split(line.strip())
    argv = words[words.index('export'):]
    for p in out.iterdir():
        p.unlink()
    out.rmdir()
    os.chdir(tmp_path)
    assert run(*argv)[0] == 0
    assert {p.name: p.read_bytes() for p in out.glob('*.jsonl')} == first


def test_a_dropped_path_is_understood(tmp_path):
    (tmp_path / 'empty').mkdir()
    small_bag(tmp_path / 'data' / "field test 1.db3")
    t = Terminal(cwd=tmp_path / 'empty')
    t.expect('Path')
    t.send("'%s' " % (tmp_path / 'data' / 'nothing here.db3'), ENTER)
    t.expect('does not exist')
    t.expect('Path')
    t.send("'%s' " % (tmp_path / 'data' / 'field test 1.db3'), ENTER)
    t.expect('What do you want to do?')
    t.send('q')
    assert t.finish() == 0


@pytest.mark.parametrize('typed, meant', [
    ("'/data/my bag'", '/data/my bag'), ('"/data/my bag" ', '/data/my bag'), ('/data/my\\ bag', '/data/my bag'),
    ('file:///data/my%20bag', '/data/my bag'), ('/data/bag/', '/data/bag'), ('/data/bag/metadata.yaml', '/data/bag')])
def test_ways_a_terminal_writes_a_dropped_path(typed, meant):
    import ros2bag2csv
    assert ros2bag2csv.typed_path(typed) == Path(meant)


def test_damaged_bag_offers_the_repair_first(tmp_path):
    path = small_bag(tmp_path / 'crash.db3', 3000)
    raw = path.read_bytes()
    path.write_bytes(raw[:len(raw) * 2 // 3])
    t = Terminal('crash.db3', cwd=tmp_path)
    t.expect('damaged')
    t.expect('What do you want to do?')
    t.expect('repaired copy')
    t.send(ENTER)
    t.expect('Output folder')
    t.send(ENTER)
    t.expect('Wrote a clean bag')
    t.expect('What do you want to do?')
    t.expect('Quit')
    t.send(DOWN, ENTER)  # the bag must still be usable after that
    t.expect('What should be exported?')
    t.send(ENTER)
    t.expect('Exported ')
    t.expect('What do you want to do?')
    t.send('q')
    assert t.finish() == 0
    assert (tmp_path / 'crash_recovered' / 'metadata.yaml').exists()
    assert path.read_bytes() == raw[:len(raw) * 2 // 3]


def test_missing_metadata_can_be_rebuilt(tmp_path):
    small_bag(tmp_path / 'run' / 'run_0.db3')
    t = Terminal('run', cwd=tmp_path)
    t.expect('What do you want to do?')
    menu = t.expect('Quit')
    assert 'metadata.yaml' in menu
    t.send(DOWN, DOWN, ENTER)
    t.expect('Wrote ')
    menu = t.expect('Quit')
    assert 'metadata.yaml' not in menu.split('What do you want to do?')[1], 'nothing left to rebuild'
    t.send('q')
    assert t.finish() == 0
    assert 'message_count: 90' in (tmp_path / 'run' / 'metadata.yaml').read_text()


def unknown_bag(path):
    return make_db(path, [('/wheel', 'my_robot_msgs/msg/WheelState')], [(0, T0 + i * 10**7, imu_like(i)) for i in range(60)], schema=2)


def test_unknown_types_are_guessed_after_a_question(tmp_path):
    unknown_bag(tmp_path / 'w.db3')
    t = Terminal('w.db3', cwd=tmp_path)
    t.expect('What do you want to do?')
    t.send(ENTER)
    t.expect('my_robot_msgs/msg/WheelState')
    t.expect('Guess')
    t.send(ENTER)
    t.expect('Everything')
    t.send(ENTER)
    t.expect('Exported 60 messages')
    t.expect('What do you want to do?')
    t.send('q')
    assert t.finish() == 0
    assert read_csv(tmp_path / 'w_export' / 'wheel.csv')[0]['header.frame_id'] == 'imu_link'


def test_definitions_can_be_added_on_the_way(tmp_path):
    unknown_bag(tmp_path / 'w.db3')
    d = tmp_path / 'src' / 'my_robot_msgs' / 'msg'
    d.mkdir(parents=True)
    (d / 'WheelState.msg').write_text('std_msgs/Header header\nfloat64 a\nfloat64 b\nuint8 mode\nfloat32 volts\nint32 ticks\nstring state\n')
    t = Terminal('w.db3', cwd=tmp_path)
    t.expect('What do you want to do?')
    t.send(ENTER)
    t.expect('Guess')
    t.send(DOWN, ENTER)
    t.expect('Folder')
    t.send(str(tmp_path / 'src'), ENTER)
    t.expect('Everything')
    t.send(ENTER)
    t.expect('Exported 60 messages')
    assert '--msgs' in t.expect('What do you want to do?')
    t.send('q')
    assert t.finish() == 0
    assert read_csv(tmp_path / 'w_export' / 'wheel.csv')[5]['ticks'] == '-80'


def test_messages_can_be_looked_at(tmp_path):
    small_bag(tmp_path / 'b.db3')
    t = Terminal('b.db3', cwd=tmp_path)
    t.expect('What do you want to do?')
    t.send(DOWN, ENTER)
    t.expect('Which topic?')
    t.send(DOWN, ENTER)
    t.expect('state 0')
    t.send(RIGHT)
    t.expect('state 1')
    t.send(LEFT)
    t.expect('state 0')
    t.send('q')
    t.expect('Which topic?')
    t.send(ESC)
    t.expect('What do you want to do?')
    t.send('q')
    assert t.finish() == 0


def test_a_simple_terminal_gets_numbered_questions(tmp_path):
    small_bag(tmp_path / 'b.db3')
    t = Terminal('b.db3', cwd=tmp_path, TERM='dumb')
    t.expect('What do you want to do?')
    t.expect('1')
    t.expect('Number')
    t.send('9', '9', ENTER)
    t.expect('Number')
    t.send('1', ENTER)
    t.expect('Everything')
    t.expect('Number')
    t.send('2', ENTER)
    t.expect('Which topics?')
    t.expect('Numbers')
    t.send('1,3', ENTER)
    t.expect('Which format?')
    t.send(ENTER)
    t.expect('Which part')
    t.send(ENTER)
    t.expect('Output folder')
    t.send('out', ENTER)
    t.expect('Exported 60 messages from 2 topics')
    t.expect('Number')
    t.send('q', ENTER)
    assert t.finish() == 0
    assert '\x1b' not in t.raw
    assert sorted(p.name for p in (tmp_path / 'out').glob('*.csv')) == ['count.csv', 'speed.csv']


def test_ctrl_c_leaves_quietly_and_restores_the_terminal(tmp_path):
    small_bag(tmp_path / 'b.db3')
    t = Terminal('b.db3', cwd=tmp_path)
    t.expect('What do you want to do?')
    t.expect('Quit')
    time.sleep(0.2)
    import termios
    assert not termios.tcgetattr(t.fd)[3] & termios.ECHO
    t.send('\x03')
    assert t.finish() == 130


def test_the_menu_fits_a_small_terminal(tmp_path):
    topics = [('/sensor_%02d/value' % i, 'std_msgs/msg/Int32') for i in range(40)]
    make_db(tmp_path / 'many.db3', topics, [(i % 40, T0 + i, Cdr().i32(i).done()) for i in range(400)])
    t = Terminal('many.db3', cwd=tmp_path, rows=16, columns=60)
    t.expect('What do you want to do?')
    t.send(ENTER)
    t.expect('Everything')
    t.send(DOWN, ENTER)
    t.expect('Which topics?')
    t.send('a', UP, ' ', ENTER)  # none, then only the last one
    t.expect('Which format?')
    t.send(ENTER)
    t.expect('Which part')
    t.send(ENTER)
    t.expect('Output folder')
    t.send(ENTER)
    t.expect('Exported 10 messages from 1 topic')
    t.expect('What do you want to do?')
    t.send('q')
    assert t.finish() == 0
    assert [p.name for p in (tmp_path / 'many_export').glob('*.csv')] == ['sensor_39__value.csv']


def test_an_existing_export_is_not_overwritten(tmp_path):
    small_bag(tmp_path / 'b.db3')
    (tmp_path / 'b_export').mkdir()
    (tmp_path / 'b_export' / 'speed.csv').write_text('mine')
    t = Terminal('b.db3', cwd=tmp_path)
    t.expect('What do you want to do?')
    t.send(ENTER)
    t.expect('Everything')
    t.send(ENTER)
    t.expect('Exported 90 messages')
    t.expect('What do you want to do?')
    t.send('q')
    assert t.finish() == 0
    assert (tmp_path / 'b_export' / 'speed.csv').read_text() == 'mine'
    assert (tmp_path / 'b_export_2' / 'speed.csv').exists()


def test_without_a_terminal_there_are_no_questions(tmp_path, run):
    code, text = run()
    assert code == 1 and 'export' in text
    code, text = run(small_bag(tmp_path / 'b.db3'))
    assert code == 0 and '/speed' in text and 'What do you want' not in text


def test_a_mistyped_command_is_explained(tmp_path, run, capsys):
    with pytest.raises(SystemExit):
        run('exprot', tmp_path)
    assert 'exprot' in capsys.readouterr().err


def test_mcap_bags_are_found_and_exported(tmp_path):
    pose_mcap(tmp_path / 'run' / 'run_0.mcap')
    t = Terminal(cwd=tmp_path)
    t.expect('Which bag?')
    t.expect('run/')
    t.send(ENTER)
    t.expect('What do you want to do?')
    t.send(ENTER)
    t.expect('What should be exported?')
    t.send(ENTER)
    t.expect('Exported 40 messages from 2 topics')
    t.expect('What do you want to do?')
    t.send('q')
    assert t.finish() == 0
    assert (tmp_path / 'run_export' / 'robot__pose.csv').exists()
