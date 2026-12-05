import pytest

from rap.read_capacity import ByteBudget, HostCapacity, MIB, ReadCapacity, auto_or_positive
from rap.model import RapError
from rap.server import build_parser


def test_automatic_profile_uses_cpu_and_memory_but_stays_bounded():
    small = ReadCapacity.resolve(host=HostCapacity(1, 128 * MIB))
    large = ReadCapacity.resolve(host=HostCapacity(32, 64 * 1024 * MIB))
    restricted = ReadCapacity.resolve(host=HostCapacity(32, 128 * MIB))
    assert small.max_subscribers > 16
    assert large.max_subscribers > small.max_subscribers
    assert large.max_sources > small.max_sources
    assert large.buffer_bytes > small.buffer_bytes
    assert restricted.max_subscribers < large.max_subscribers
    assert large.native_workers == 4  # Reader fanout is independent of SDK parallelism.
    assert large.maximum_concurrent_rpcs > large.max_subscribers + large.operation_reserve


def test_explicit_profile_is_not_silently_clamped():
    value = ReadCapacity.resolve(host=HostCapacity(1, 128 * MIB), max_subscribers=1024,
                                 max_sources=128, buffer_mib=256, native_workers=2)
    assert (value.max_subscribers, value.max_sources, value.buffer_bytes, value.native_workers) == (
        1024, 128, 256 * MIB, 2)


@pytest.mark.parametrize('value', [0, -1, True, 1.5, '1.5', 'unlimited', '0', '-4'])
def test_capacity_parser_rejects_unbounded_or_invalid_values(value):
    with pytest.raises((ValueError, TypeError)):
        auto_or_positive(value)


@pytest.mark.parametrize('field,value', [('max_subscribers', 0), ('max_sources', -1),
    ('buffer_bytes', True), ('native_workers', 0), ('operation_reserve', 0),
    ('rpc_reserve', -2), ('send_timeout_s', float('inf')), ('send_timeout_s', float('nan'))])
def test_invalid_programmatic_capacity_is_rejected(field, value):
    values = dict(max_subscribers=32, max_sources=4, buffer_bytes=16 * MIB)
    values[field] = value
    with pytest.raises(ValueError):
        ReadCapacity(**values)


def test_cli_and_environment_share_the_profile(monkeypatch):
    monkeypatch.setenv('RAP_READ_MAX_SUBSCRIBERS', '128')
    monkeypatch.setenv('RAP_READ_BUFFER_MIB', '96')
    args = build_parser().parse_args(['--read-max-sources', '12', '--read-native-workers', '2'])
    assert (args.read_max_subscribers, args.read_max_sources, args.read_buffer_mib,
            args.read_native_workers) == (128, 12, 96, 2)
    assert ReadCapacity.resolve(max_subscribers=args.read_max_subscribers).max_subscribers == 128


def test_cgroup_limits_and_affinity_are_effective(monkeypatch):
    from rap import read_capacity as module
    files = {'/sys/fs/cgroup/cpu.max': '150000 100000',
             '/sys/fs/cgroup/memory.max': str(256 * MIB)}
    def read(path):
        if str(path) not in files:
            raise FileNotFoundError(path)
        return files[str(path)]
    monkeypatch.setattr(module.Path, 'read_text', read)
    monkeypatch.setattr(module.os, 'cpu_count', lambda: 64)
    monkeypatch.setattr(module.os, 'sched_getaffinity', lambda pid: set(range(8)), raising=False)
    monkeypatch.setattr(module.os, 'sysconf', lambda key: 4096 if key == 'SC_PAGE_SIZE' else 1024 * 1024)
    assert HostCapacity.detect() == HostCapacity(2, 256 * MIB)
    files['/sys/fs/cgroup/cpu.max'] = 'max 100000'
    assert HostCapacity.detect().cpus == 8


def test_byte_budget_releases_on_error_and_does_not_overcommit():
    budget = ByteBudget(100)
    with pytest.raises(RuntimeError):
        with budget.hold(60):
            with pytest.raises(RapError):
                budget.replace(0, 50)
            assert budget.used == 60
            raise RuntimeError('cancel sender')
    assert budget.used == 0 and budget.peak == 60


def test_reserved_sender_partition_borrows_idle_capacity_without_overcommit():
    parent = ByteBudget(100)
    data, progress = ByteBudget(80, parent=parent), ByteBudget(100, parent=parent)
    with progress.hold(90):
        with pytest.raises(RapError):
            with data.hold(20):
                pass
    with data.hold(80), progress.hold(20):
        assert parent.used == 100
    assert parent.used == data.used == progress.used == 0
