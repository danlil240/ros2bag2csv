"""Builds small rosbag2 .db3 bags for the tests.

The CDR writer and the table layout here are written from the rosbag2 / CDR
specifications and share no code with ros2bag2csv, so a decoding bug cannot
hide behind an identical encoding bug.
"""
import csv
import json
import sqlite3
import struct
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


def read_csv(path):
    with open(path, newline='', encoding='utf-8') as f:
        return list(csv.DictReader(f))


def read_jsonl(path):
    return [json.loads(line) for line in Path(path).read_text().splitlines()]
