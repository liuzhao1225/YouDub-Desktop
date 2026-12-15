from types import SimpleNamespace as NS

import pytest

from backend.app import accelerators as a


@pytest.mark.parametrize('system,arch,gpus,extra,backend,index', [
    ('Windows', 'amd64', [], {}, 'cpu', 'cpu'),
    ('Darwin', 'arm64', [], {}, 'mps', 'simple'),
    ('Windows', 'amd64', [{'vendor': 'nvidia', 'name': 'GTX 1080 Ti', 'driver': '536.99', 'capability': '6.1'}], {}, 'cuda', 'cu126'),
    ('Windows', 'amd64', [{'vendor': 'nvidia', 'name': 'RTX 5090', 'driver': '576.52', 'capability': '12.0'}], {}, 'cuda', 'cu128'),
    ('Windows', 'amd64', [{'vendor': 'nvidia', 'name': 'GTX', 'driver': '470.0', 'capability': '6.1'}], {}, 'cpu', 'cpu'),
    ('Linux', 'x86_64', [{'vendor': 'amd', 'name': 'Radeon'}], {'rocm': '6.4.3'}, 'rocm', 'rocm6.4'),
    ('Windows', 'amd64', [{'vendor': 'amd', 'name': 'AMD Radeon RX 9070 XT'}], {'build': 26100}, 'rocm', 'simple'),
    ('Windows', 'amd64', [{'vendor': 'amd', 'name': 'AMD Radeon RX 9070 XT'}], {'build': 19045}, 'cpu', 'cpu'),
    ('Windows', 'amd64', [{'vendor': 'amd', 'name': 'AMD Radeon RX 580'}], {'build': 26100}, 'cpu', 'cpu'),
])
def test_installation_policy(system, arch, gpus, extra, backend, index):
    plan = a.installation_plan(dict(system=system, arch=arch, gpus=gpus, **extra))
    assert plan['backend'] == backend
    assert (plan['findLinks'].rstrip('/').endswith('/' + index) if index != 'simple' else not plan['findLinks'])
    if plan['findLinks']:
        assert plan['findLinks'] == f"https://download.pytorch.org/whl/{plan['variant']}/"
    if backend == 'rocm' and system == 'Windows':
        assert len(plan['prerequisites']) == 4 and len(plan['packages']) == 2
        assert all(url.startswith('https://repo.radeon.com/') for url in plan['packages'])


def fake_torch(*, hip=None, cuda=False, mps=False):
    return NS(version=NS(hip=hip), cuda=NS(is_available=lambda: cuda, device_count=lambda: 2,
        get_device_name=lambda index: f'GPU {index}'), backends=NS(mps=NS(is_built=lambda: mps, is_available=lambda: mps)))


def test_rocm_uses_torch_cuda_namespace_and_validates_each_device(monkeypatch):
    calls = []
    def exercise(torch, device):
        calls.append(device)
        if device == 'cuda:0':
            raise RuntimeError('unsupported kernel')
    monkeypatch.setattr(a, '_exercise', exercise)
    devices = a.torch_devices(fake_torch(hip='6.4', cuda=True))
    assert calls == ['cuda:0', 'cuda:1']
    assert not devices[0]['available'] and 'unsupported kernel' in devices[0]['unavailable_reason']
    assert devices[1]['backend'] == 'rocm' and devices[1]['available']
    assert devices[-1]['id'] == 'cpu' and devices[-1]['available']


@pytest.mark.parametrize('failed', [False, True])
def test_mps_executes_work_before_becoming_selectable(monkeypatch, failed):
    def exercise(torch, device):
        assert device == 'mps'
        if failed:
            raise RuntimeError('MPS unavailable')
    monkeypatch.setattr(a, '_exercise', exercise)
    devices = a.torch_devices(fake_torch(mps=True))
    assert devices[0]['id'] == 'mps' and devices[0]['available'] is not failed
    assert devices[-1]['id'] == 'cpu'


def test_cuda_reports_memory_gb_and_voxcpm_hardware_guidance(monkeypatch):
    monkeypatch.setattr(a, '_exercise', lambda torch, device: None)
    torch_with_mem = NS(
        version=NS(hip=None),
        cuda=NS(
            is_available=lambda: True,
            device_count=lambda: 1,
            get_device_name=lambda _idx: 'NVIDIA GeForce RTX 4070 Laptop GPU',
            get_device_properties=lambda _idx: NS(total_memory=8 * 1024 ** 3),
        ),
        backends=NS(mps=None),
    )
    devices = a.torch_devices(torch_with_mem)
    assert devices[0]['memory_gb'] == 8.0
    assert a.voxcpm_hardware_guidance(devices[0]) == {
        'backend': 'cuda',
        'deviceName': 'NVIDIA GeForce RTX 4070 Laptop GPU',
        'memoryGb': 8.0,
        'tier': 'tight',
    }
    assert a.voxcpm_hardware_guidance({'backend': 'cuda', 'name': 'RTX 4090', 'memory_gb': 24.0})['tier'] == 'recommended'
    assert a.voxcpm_hardware_guidance({'backend': 'cuda', 'name': 'RTX 3050', 'memory_gb': 6.0})['tier'] == 'low'
    assert a.voxcpm_hardware_guidance({'backend': 'mps', 'name': 'Apple MPS', 'memory_gb': 32.0})['tier'] == 'recommended'
    assert a.voxcpm_hardware_guidance({'backend': 'mps', 'name': 'Apple MPS', 'memory_gb': 16.0})['tier'] == 'tight'
    assert a.voxcpm_hardware_guidance({'backend': 'mlx', 'name': 'Apple MLX', 'memory_gb': 16.0})['tier'] == 'recommended'
    assert a.voxcpm_hardware_guidance({'backend': 'mlx', 'name': 'Apple MLX', 'memory_gb': 8.0})['tier'] == 'tight'
    assert a.voxcpm_hardware_guidance({'backend': 'mlx', 'name': 'Apple MLX', 'memory_gb': 6.0})['tier'] == 'low'
    assert a.voxcpm_hardware_guidance({'backend': 'cpu', 'name': 'CPU'})['tier'] == 'cpu'


@pytest.mark.parametrize('failed', [False, True])
def test_mlx_devices_exercises_apple_silicon_runtime(monkeypatch, failed):
    import sys

    monkeypatch.setattr(a.platform, 'system', lambda: 'Darwin')
    monkeypatch.setattr(a.platform, 'machine', lambda: 'arm64')
    monkeypatch.setattr(a.importlib.util, 'find_spec', lambda name: object() if name in {'mlx', 'mlx_audio'} else None)
    monkeypatch.setattr(a, '_apple_unified_memory_gb', lambda: 16.0)
    monkeypatch.setitem(sys.modules, 'mlx', NS(core=NS()))
    monkeypatch.setitem(sys.modules, 'mlx.core', NS())

    def exercise_mlx(_mx):
        if failed:
            raise RuntimeError('Metal kernel failed')

    monkeypatch.setattr(a, '_exercise_mlx', exercise_mlx)
    devices = a.mlx_devices()
    assert len(devices) == 1
    assert devices[0]['id'] == 'mlx'
    assert devices[0]['backend'] == 'mlx'
    assert devices[0]['memory_gb'] == 16.0
    assert devices[0]['available'] is (not failed)
    if failed:
        assert 'Metal kernel failed' in devices[0]['unavailable_reason']


def test_detect_devices_inserts_mlx_before_cpu_preserving_torch_order(monkeypatch):
    import sys

    a.detect_devices.cache_clear()
    try:
        monkeypatch.setattr(a.importlib.util, 'find_spec', lambda name: object() if name == 'torch' else None)
        monkeypatch.setitem(sys.modules, 'torch', fake_torch(mps=True))
        monkeypatch.setattr(a, '_exercise', lambda _t, _d: None)
        monkeypatch.setattr(a, 'mlx_devices', lambda: [{'id': 'mlx', 'name': 'Apple MLX', 'backend': 'mlx', 'available': True, 'unavailable_reason': None}])
        devices = a.detect_devices()
        assert [d['id'] for d in devices] == ['mps', 'mlx', 'cpu']
    finally:
        a.detect_devices.cache_clear()
