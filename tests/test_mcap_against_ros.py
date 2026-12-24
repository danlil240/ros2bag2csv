"""Exchanges .mcap bags with ROS 2 itself: files that rosbag2 writes must be read completely, and it must open what this tool writes.

Runs only in a sourced ROS 2 environment:
    source /opt/ros/<distro>/setup.bash && python3 -m pytest tests/test_mcap_against_ros.py
"""
import os

import pytest
from bagkit import T0, read_csv, read_mcap

rosbag2_py = pytest.importorskip('rosbag2_py', reason='needs a sourced ROS 2')
from geometry_msgs.msg import PoseStamped  # noqa: E402
from rclpy.serialization import deserialize_message, serialize_message  # noqa: E402
from std_msgs.msg import String  # noqa: E402

if 'mcap' not in rosbag2_py.get_registered_writers():
    pytest.skip('needs rosbag2_storage_mcap', allow_module_level=True)

CONFIGS = {  # what a storage config file can ask for
    'lz4': 'noChunkCRC: false\nchunkSize: 65536\ncompression: "Lz4"\n',
    'nothing repeated': 'noRepeatedSchemas: true\nnoRepeatedChannels: true\n',
    'whole checksum': 'noChunking: true\nenableDataCRC: true\n'}
PRESETS = ['none', 'fastwrite', 'zstd_fast', 'zstd_small', *CONFIGS]
COUNT = 9000  # enough for several chunks
PLACES = os.environ.get('AMENT_PREFIX_PATH', '')


@pytest.fixture(autouse=True)
def no_ros_installed(monkeypatch):
    """Unlike in the other tests, ROS 2 must be found here."""
    monkeypatch.setenv('AMENT_PREFIX_PATH', PLACES)


def write(folder, preset, writer=None):
    options = rosbag2_py.StorageOptions(uri=str(folder), storage_id='mcap')
    if preset in CONFIGS:
        config = folder.with_suffix('.yaml')
        config.write_text(CONFIGS[preset])
        options.storage_config_uri = str(config)
    else:
        options.storage_preset_profile = preset
    writer = writer or rosbag2_py.SequentialWriter()
    writer.open(options, rosbag2_py.ConverterOptions('cdr', 'cdr'))
    for i, (name, kind) in enumerate((('/robot/pose', 'geometry_msgs/msg/PoseStamped'), ('/chatter', 'std_msgs/msg/String'))):
        writer.create_topic(rosbag2_py.TopicMetadata(id=i, name=name, type=kind, serialization_format='cdr'))
    for i in range(COUNT):
        pose = PoseStamped()
        pose.header.frame_id, pose.pose.position.x = 'map', float(i)
        writer.write('/robot/pose', serialize_message(pose), T0 + i * 10**7)
        writer.write('/chatter', serialize_message(String(data='hello %d' % i)), T0 + i * 10**7 + 5)
    del writer
    return next(folder.glob('*.mcap*'))


def read(uri):
    """What rosbag2 finds in a bag: [(topic, time, value)]"""
    reader = rosbag2_py.SequentialReader()
    reader.open(rosbag2_py.StorageOptions(uri=str(uri), storage_id='mcap'), rosbag2_py.ConverterOptions('cdr', 'cdr'))
    kinds = {t.name: t.type for t in reader.get_all_topics_and_types()}
    assert kinds == {'/robot/pose': 'geometry_msgs/msg/PoseStamped', '/chatter': 'std_msgs/msg/String'}
    found = []
    while reader.has_next():
        name, data, ts = reader.read_next()[:3]
        found.append((name, ts, deserialize_message(data, PoseStamped).pose.position.x if name == '/robot/pose' else deserialize_message(data, String).data))
    return found


@pytest.mark.parametrize('preset', PRESETS)
def test_bags_go_both_ways(tmp_path, run, preset):
    if preset in ('zstd_fast', 'zstd_small', 'lz4'):
        pytest.importorskip('lz4.frame' if preset == 'lz4' else 'compression.zstd')
    bag = write(tmp_path / 'bag', preset)
    recorded = read(bag.parent)
    assert len(recorded) == 2 * COUNT

    code, said = run('info', bag.parent, '--check')
    assert code == 0 and 'healthy' in said and 'metadata' not in said, said
    code, said = run('export', bag.parent, '-o', tmp_path / 'csv')
    assert code == 0, said
    assert [float(r['pose.position.x']) for r in read_csv(tmp_path / 'csv' / 'robot__pose.csv')] == list(range(COUNT))
    assert [r['data'] for r in read_csv(tmp_path / 'csv' / 'chatter.csv')] == ['hello %d' % i for i in range(COUNT)]

    if preset == 'whole checksum':
        whole = bytearray(bag.read_bytes())
        whole[whole.index(b'hello 777') + 6] ^= 1
        (tmp_path / 'changed.mcap').write_bytes(whole)
        assert run('info', tmp_path / 'changed.mcap', '--check')[0] == 3

    # metadata.yaml that this tool writes
    (bag.parent / 'metadata.yaml').unlink()
    assert run('metadata', bag.parent)[0] == 0
    assert read(bag.parent) == recorded

    # a copy of a file that lost its end, as a folder and as a single file
    whole = bag.read_bytes()
    bag.write_bytes(whole[:int(len(whole) * 0.7)])
    code, said = run('recover', bag, '-o', tmp_path / 'fixed')
    assert code == 3, said
    saved = len(read_mcap(tmp_path / 'fixed' / bag.name))
    assert saved > COUNT * 0.7
    for uri in tmp_path / 'fixed', tmp_path / 'fixed' / bag.name:
        assert read(uri) == recorded[:saved]
        info = rosbag2_py.Info().read_metadata(str(uri), 'mcap')
        assert info.message_count == saved and info.storage_identifier == 'mcap'


@pytest.mark.parametrize('mode', [rosbag2_py.CompressionMode.MESSAGE, rosbag2_py.CompressionMode.FILE])
def test_bags_compressed_by_rosbag2(tmp_path, run, mode):
    pytest.importorskip('compression.zstd')
    # no queue limit and one thread, so that rosbag2 drops nothing
    options = rosbag2_py.CompressionOptions(compression_format='zstd', compression_mode=mode, compression_queue_size=0, compression_threads=1)
    write(tmp_path / 'bag', 'none', rosbag2_py.SequentialCompressionWriter(options))
    before = (tmp_path / 'bag' / 'metadata.yaml').read_text()
    code, said = run('export', tmp_path / 'bag', '-o', tmp_path / 'csv')
    assert code == 0, said
    assert sorted(float(r['pose.position.x']) for r in read_csv(tmp_path / 'csv' / 'robot__pose.csv')) == list(range(COUNT))

    (tmp_path / 'bag' / 'metadata.yaml').unlink()
    assert run('metadata', tmp_path / 'bag')[0] == 0
    after = (tmp_path / 'bag' / 'metadata.yaml').read_text()
    for word in 'compression_mode', 'compression_format':
        value = [next(line.split(':')[1].strip().lower() for line in text.splitlines() if word in line) for text in (before, after)]
        assert value[0] == value[1]
    reader = rosbag2_py.SequentialCompressionReader()
    reader.open(rosbag2_py.StorageOptions(uri=str(tmp_path / 'bag'), storage_id='mcap'), rosbag2_py.ConverterOptions('cdr', 'cdr'))
    found = 0
    while reader.has_next():
        name, data = reader.read_next()[:2]
        found += deserialize_message(data, PoseStamped if name == '/robot/pose' else String) is not None
    assert found == 2 * COUNT
