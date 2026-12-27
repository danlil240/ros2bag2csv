"""Builds small rosbag2 .db3 and .mcap bags for the tests.

The CDR writer, the table layout and the MCAP records here are written from the
rosbag2 / CDR / MCAP specifications and share no code with ros2bag2csv, so a decoding bug cannot
hide behind an identical encoding bug.
"""
import csv
import json
import os
import re
import shlex
import sqlite3
import struct
import zlib
from pathlib import Path

T0 = 1_700_000_000_000_000_000  # 2023-11-14T22:13:20Z

QOS_V8 = ("- history: 1\n  depth: 10\n  reliability: 1\n  durability: 2\n  deadline:\n    sec: 9223372036\n"
          "    nsec: 854775807\n  lifespan:\n    sec: 9223372036\n    nsec: 854775807\n  liveliness: 1\n"
          "  liveliness_lease_duration:\n    sec: 9223372036\n    nsec: 854775807\n"
          "  avoid_ros_namespace_conventions: false")


class Cdr:
    """Plain CDR (XCDR1) writer. Little endian unless told otherwise."""

    def __init__(self, big=False):
        self.big = big
        self.b = bytearray()

    def put(self, fmt, *values):
        for v in values:
            size = struct.calcsize('<' + fmt)
            self.b += b'\0' * (-len(self.b) % size)
            self.b += struct.pack(('>' if self.big else '<') + fmt, v)
        return self

    def f64(self, *v): return self.put('d', *v)
    def f32(self, *v): return self.put('f', *v)
    def u8(self, *v): return self.put('B', *v)
    def i8(self, *v): return self.put('b', *v)
    def boolean(self, *v): return self.put('?', *v)
    def u16(self, *v): return self.put('H', *v)
    def i32(self, *v): return self.put('i', *v)
    def u32(self, *v): return self.put('I', *v)
    def i64(self, *v): return self.put('q', *v)
    def u64(self, *v): return self.put('Q', *v)

    def string(self, *values):
        for v in values:
            raw = v.encode() + b'\0'
            self.u32(len(raw))
            self.b += raw
        return self

    def raw(self, data):
        self.b += data
        return self

    def stamp(self, ns): return self.i32(ns // 10**9).u32(ns % 10**9)
    def header(self, ns, frame): return self.stamp(ns).string(frame)

    def done(self):
        return bytes([0, 0 if self.big else 1, 0, 0]) + bytes(self.b)


def make_db(path, topics, messages, schema=3, definitions=(), pragmas=(), distro='humble', index=True):
    """topics: [(name, type)] or [(name, type, qos)], messages: [(topic_index, ns, cdr_bytes)]"""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(str(path), isolation_level=None)
    for p in pragmas:
        db.execute('PRAGMA ' + p)
    db.execute('BEGIN')
    if schema >= 3:
        db.execute('CREATE TABLE schema(schema_version INTEGER PRIMARY KEY,ros_distro TEXT NOT NULL)')
        db.execute('CREATE TABLE metadata(id INTEGER PRIMARY KEY,metadata_version INTEGER NOT NULL,metadata TEXT NOT NULL)')
        db.execute('INSERT INTO schema VALUES(?,?)', (schema, distro))
    cols = 'id INTEGER PRIMARY KEY,name TEXT NOT NULL,type TEXT NOT NULL,serialization_format TEXT NOT NULL'
    if schema >= 2:
        cols += ',offered_qos_profiles TEXT NOT NULL'
    if schema >= 4:
        cols += ',type_description_hash TEXT NOT NULL'
        db.execute('CREATE TABLE message_definitions(id INTEGER PRIMARY KEY,topic_type TEXT NOT NULL,encoding TEXT '
                   'NOT NULL,encoded_message_definition TEXT NOT NULL,type_description_hash TEXT NOT NULL)')
        for name, encoding, text in definitions:
            db.execute('INSERT INTO message_definitions(topic_type,encoding,encoded_message_definition,'
                       'type_description_hash) VALUES(?,?,?,?)', (name, encoding, text, 'RIHS01_00'))
    db.execute('CREATE TABLE topics(%s)' % cols)
    db.execute('CREATE TABLE messages(id INTEGER PRIMARY KEY,topic_id INTEGER NOT NULL,timestamp INTEGER NOT NULL, '
               'data BLOB NOT NULL)')
    if index:
        db.execute('CREATE INDEX timestamp_idx ON messages (timestamp ASC)')
    for t in topics:
        row = [t[0], t[1], 'cdr']
        if schema >= 2:
            row.append(t[2] if len(t) > 2 else QOS_V8)
        if schema >= 4:
            row.append('RIHS01_00')
        names = ['name', 'type', 'serialization_format', 'offered_qos_profiles', 'type_description_hash'][:len(row)]
        db.execute('INSERT INTO topics(%s) VALUES(%s)' % (','.join(names), ','.join('?' * len(row))), row)
    db.execute('COMMIT')
    db.execute('BEGIN')
    db.executemany('INSERT INTO messages(timestamp,topic_id,data) VALUES(?,?,?)',
                   [(ns, i + 1, data) for i, ns, data in messages])
    db.execute('COMMIT')
    db.close()
    return path


MAGIC = b'\x89MCAP0\r\n'


def text(value):
    raw = value if isinstance(value, bytes) else value.encode()
    return struct.pack('<I', len(raw)) + raw


def record(op, content):
    return struct.pack('<BQ', op, len(content)) + content


def pack(data, how):
    if how == 'zstd':
        from compression import zstd
        return zstd.compress(data)
    if how == 'lz4':
        import lz4.frame
        return lz4.frame.compress(data)
    return data


def channel_record(number, name, encoding='cdr', qos=QOS_V8, schema=None):
    pairs = b''.join(text(k) + text(v) for k, v in (('offered_qos_profiles', qos), ('topic_type_hash', 'RIHS01_00')))
    return record(4, struct.pack('<HH', number, number if schema is None else schema) + text(name) + text(encoding) + struct.pack('<I', len(pairs)) + pairs)


def make_mcap(path, topics, messages, chunk=2000, compression='', index=True, crc=False, end=True, definitions=(), encodings=(), distro='jazzy',
              version=9, extra=b'', without=(), data_crc=False):
    """The same topics and messages as for make_db(), written the way rosbag2 and libmcap do it.

    chunk: a chunk is closed when it has this many bytes, 0 writes no chunks. index: message and chunk indexes.
    end=False leaves out what a recorder that crashes does not write. encodings: {topic index: message encoding}.
    extra: records to add before the end. without: kinds of records that the summary leaves out, 12 also leaves out the metadata.
    data_crc: a checksum of everything before the summary.
    """
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    known, encodings = {name: (encoding, body) for name, encoding, body in definitions}, dict(encodings)
    out, declared = bytearray(MAGIC + record(1, text('ros2') + text('bagkit'))), {}
    chunks, notes, inner, places = [], [], bytearray(), []

    def note(count, start, length):
        listed = ''.join('  - topic_metadata:\n      name: %s\n      type: %s\n      serialization_format: %s\n      offered_qos_profiles: ""\n'
                         '    message_count: %d\n' % (t[0], t[1], encodings.get(i, 'cdr'), sum(m[0] == i for m in messages))
                         for i, t in enumerate(topics)) if count else '  []\n'
        body = ('version: %d\nstorage_identifier: mcap\nduration:\n  nanoseconds: %d\nstarting_time:\n  nanoseconds_since_epoch: %d\n'
                'message_count: %d\ntopics_with_message_count:\n%scompression_format: ""\ncompression_mode: ""\nrelative_file_paths:\n  - %s\n'
                'custom_data: ~\nros_distro: %s' % (version, length, start, count, listed, path.name, distro))
        pair = text('serialized_metadata') + text(body)
        if 12 in without:
            return
        made = record(12, text('rosbag2') + struct.pack('<I', len(pair)) + pair)
        notes.append((len(out), len(made)))
        out.extend(made)

    def flush():
        if not inner:
            return
        times, raw = [t for _, t, _ in places], bytes(inner)
        packed = pack(raw, compression)
        at = len(out)
        out.extend(record(6, struct.pack('<QQQI', min(times, default=0), max(times, default=0), len(raw), zlib.crc32(raw) if crc else 0)
                          + text(compression) + struct.pack('<Q', len(packed)) + packed))
        length, offsets = len(out) - at, {}
        for number in sorted({n for n, _, _ in places}) if index else ():
            entries = b''.join(struct.pack('<QQ', t, o) for n, t, o in places if n == number)
            offsets[number] = len(out)
            out.extend(record(7, struct.pack('<HI', number, len(entries)) + entries))
        chunks.append((min(times, default=0), max(times, default=0), at, length, offsets, len(out) - at - length, len(packed), len(raw)))
        inner.clear()
        places.clear()
    note(0, 2 ** 63 - 1, 0)
    for i, ns, data in messages:
        target, number = inner if chunk else out, i + 1
        if number not in declared:
            encoding, body = known.get(topics[i][1], ('', ''))
            declared[number] = (record(3, struct.pack('<H', number) + text(topics[i][1]) + text(encoding) + text(body)),
                                channel_record(number, topics[i][0], encodings.get(i, 'cdr'), topics[i][2] if len(topics[i]) > 2 else QOS_V8))
            target.extend(b''.join(declared[number]))
        places.append((number, ns, len(target)))
        target.extend(record(5, struct.pack('<HIQQ', number, 0, ns, ns) + data))
        if chunk and len(inner) >= chunk:
            flush()
    if not end:
        path.write_bytes(out)  # the chunk that was being filled is lost
        return path
    flush()
    out.extend(extra)
    times = [ns for _, ns, _ in messages]
    note(len(messages), min(times, default=0), max(times, default=0) - min(times, default=0))
    out.extend(record(15, struct.pack('<I', zlib.crc32(out) if data_crc else 0)))
    summary, groups = len(out), []

    def group(op, records):
        if records and op not in without:
            groups.append((op, len(out), sum(map(len, records))))
            out.extend(b''.join(records))
    group(3, [d[0] for d in declared.values()])
    group(4, [d[1] for d in declared.values()])
    totals = b''.join(struct.pack('<HQ', n, sum(m[0] + 1 == n for m in messages)) for n in declared)
    group(11, [record(11, struct.pack('<QHIIIIQQI', len(messages), len(declared), len(declared), 0, len(notes), len(chunks), min(times, default=0),
                                      max(times, default=0), len(totals)) + totals)])
    if index:
        group(8, [record(8, struct.pack('<QQQQI', start, last, at, length, 10 * len(offsets)) + b''.join(struct.pack('<HQ', *o) for o in offsets.items())
                         + struct.pack('<Q', size) + text(compression) + struct.pack('<QQ', packed, raw))
                  for start, last, at, length, offsets, size, packed, raw in chunks])
    group(13, [record(13, struct.pack('<QQ', *n) + text('rosbag2')) for n in notes])
    offsets_at = len(out)
    out.extend(b''.join(record(14, struct.pack('<BQQ', *g)) for g in groups))
    out.extend(struct.pack('<BQQQ', 2, 20, summary, offsets_at))
    out.extend(struct.pack('<I', zlib.crc32(out[summary:])) + MAGIC)
    path.write_bytes(out)
    return path


def records(data, pos=0, end=None):
    """[(op, start of the record, start of the content, end)], strictly: anything odd is an error."""
    found, end = [], len(data) if end is None else end
    while pos < end:
        op, size = struct.unpack_from('<BQ', data, pos)
        assert 1 <= op <= 15 and pos + 9 + size <= end, 'no record at %d' % pos
        found.append((op, pos, pos + 9, pos + 9 + size))
        pos += 9 + size
    return found


def read_mcap(path):
    """Reads a complete file and checks every index in it: [(topic, type, encoding, time, data)] in file order."""
    data = Path(path).read_bytes()
    assert data[:8] == MAGIC and data[-8:] == MAGIC

    def words(at):
        size, = struct.unpack_from('<I', data, at)
        return data[at + 4:at + 4 + size].decode(), at + 4 + size
    top, schemas, channels, got, indexed, chunks, stats = records(data, 8, len(data) - 8), {}, {}, [], {}, {}, None
    assert [r[0] for r in top][0] == 1 and top[-1][0] == 2 and sum(r[0] == 15 for r in top) == 1

    def take(buf, found, chunk):
        for op, pos, at, stop in found:
            if op == 3:
                number, size = struct.unpack_from('<HI', buf, at)
                schemas[number] = buf[at + 6:at + 6 + size].decode()
            elif op == 4:
                number, schema, size = struct.unpack_from('<HHI', buf, at)
                name = buf[at + 8:at + 8 + size].decode()
                more, = struct.unpack_from('<I', buf, at + 8 + size)
                encoding = buf[at + 12 + size:at + 12 + size + more].decode()
                assert schema or encoding != 'cdr', 'ROS 2 needs a type for %s' % name
                channels[number] = (name, schemas[schema] if schema else '', encoding)
            elif op == 5:
                number, _, ns, _ = struct.unpack_from('<HIQQ', buf, at)
                got.append(channels[number] + (ns, bytes(buf[at + 22:stop])))
                if chunk is not None:
                    indexed.setdefault((chunk, number), []).append((ns, pos))
    ended = False
    for op, pos, at, stop in top:
        ended = ended or op == 15
        if op in (3, 4, 5) and not ended:
            take(data, [(op, pos, at, stop)], None)
        elif op == 6:
            start, last, raw, crc = struct.unpack_from('<QQQI', data, at)
            how, more = words(at + 28)
            packed = data[more + 8:stop]
            assert struct.unpack_from('<Q', data, more)[0] == len(packed)
            if how == 'zstd':
                from compression import zstd
                packed = zstd.decompress(packed)
            elif how == 'lz4':
                import lz4.frame
                packed = lz4.frame.decompress(packed)
            assert len(packed) == raw and crc in (0, zlib.crc32(packed))
            before = len(got)
            take(packed, records(packed), pos)
            times = [m[3] for m in got[before:]]
            assert (start, last) == (min(times), max(times))
            chunks[pos] = [stop - pos, how, len(data[more + 8:stop]), raw, {}, 0]
            latest = pos
        elif op == 7:
            number, size = struct.unpack_from('<HI', data, at)
            assert sorted(struct.iter_unpack('<QQ', data[at + 6:at + 6 + size])) == sorted(indexed.pop((latest, number)))
            chunks[latest][4][number] = pos
            chunks[latest][5] += stop - pos
        elif op == 8:
            start, last, where, length, size = struct.unpack_from('<QQQQI', data, at)
            offsets = dict(struct.iter_unpack('<HQ', data[at + 36:at + 36 + size]))
            total, = struct.unpack_from('<Q', data, at + 36 + size)
            how, more = words(at + 44 + size)
            assert chunks.pop(where) == [length, how, *struct.unpack_from('<QQ', data, more), offsets, total]
        elif op == 11:
            stats = struct.unpack_from('<QHIIIIQQ', data, at)
    times = [m[3] for m in got]
    assert not indexed and not chunks, 'every message and chunk is indexed'
    assert stats[0] == len(got) and stats[6:] == (min(times, default=0), max(times, default=0))
    summary, offsets, crc = struct.unpack_from('<QQI', data, top[-1][2])
    assert crc in (0, zlib.crc32(data[summary:-12])) and any(r[1] == summary for r in top) and any(r[1] == offsets and r[0] == 14 for r in top)
    for op, pos, at, stop in top:
        if op == 14:
            kind, where, length = struct.unpack_from('<BQQ', data, at)
            assert {r[0] for r in records(data, where, where + length)} == {kind}
        elif op == 13:
            where, length = struct.unpack_from('<QQ', data, at)
            assert data[where] == 12 and records(data, where, where + length)
    return got


def imu_like(i, frame='imu_link'):
    """my_robot_msgs/WheelState: a custom type nobody has the source of."""
    ns = T0 + i * 10_000_000
    import math
    return (Cdr().header(ns, frame).f64(math.sin(i / 50) * 3.1, 9.81 + math.cos(i / 9) / 7)
            .u8(i % 3).f32(24.5 - i * 0.01).i32(i * 4 - 100).string('RUN' if i % 5 else 'IDLE').done())


def pose(i, x=None):
    ns = T0 + i * 10_000_000
    return (Cdr().header(ns, 'map').f64(float(i) if x is None else x, -0.5 * i, 0.25)
            .f64(0.0, 0.0, 0.0, 1.0).done())


def pose_bag(path, count=20, **kw):
    return make_db(path, [('/robot/pose', 'geometry_msgs/msg/PoseStamped'), ('/chatter', 'std_msgs/msg/String')],
                   [m for i in range(count) for m in (
                       (0, T0 + i * 10_000_000, pose(i)),
                       (1, T0 + i * 10_000_000 + 5, Cdr().string('hello %d' % i).done()))], **kw)


def pose_mcap(path, count=20, **kw):
    return make_mcap(path, [('/robot/pose', 'geometry_msgs/msg/PoseStamped'), ('/chatter', 'std_msgs/msg/String')],
                     [m for i in range(count) for m in (
                         (0, T0 + i * 10_000_000, pose(i)),
                         (1, T0 + i * 10_000_000 + 5, Cdr().string('hello %d' % i).done()))], **kw)


def read_csv(path):
    with open(path, newline='', encoding='utf-8') as f:
        return list(csv.DictReader(f))


def read_jsonl(path):
    return [json.loads(line) for line in Path(path).read_text().splitlines()]


def folder_link(link, target):
    """A link to a folder. On Windows a junction, because symbolic links need special rights there."""
    if os.name == 'nt':
        import _winapi
        _winapi.CreateJunction(str(target), str(link))
    else:
        link.symlink_to(target)


def command_words(command):
    """The words of a shown command, as the shell of this system reads them."""
    if os.name != 'nt':
        return shlex.split(command)
    return [double or single.replace("''", "'") or plain for double, single, plain in re.findall(r"""(?:"([^"]*)"|'((?:[^']|'')*)'|(\S+))(?:\s+|$)""", command)]


def random_bytes(rng, count):
    """rng.randbytes(), which came with Python 3.9."""
    return rng.getrandbits(count * 8).to_bytes(count, 'little')
