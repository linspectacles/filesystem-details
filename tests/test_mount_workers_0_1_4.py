"""0.1.4 M4/M7/L4 regressions without a Qt dependency or privileged mounts.

Exercises the shipped mount helpers, backend cancellation, the worker's actual
run method via AST, and the widget boundaries statically where PyQt is absent.
"""
import ast
import importlib.util
from pathlib import Path
from threading import Event
from unittest.mock import Mock, patch
import unittest

ROOT = Path(__file__).resolve().parents[1]
IMPL = ROOT / 'filesystem_details'


def load_file(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    obj = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(obj)
    return obj


mount = load_file('fs_details_014_mountinfo', IMPL / 'mountinfo.py')
backend = load_file('fs_details_014_backend', IMPL / 'filesystem_details.py')


def record(**changes):
    data = dict(mount_id='17', parent_id='1', major_minor='8:1', root='/',
                mount_point='/mnt/example', fstype='ext4', source='/dev/sda1')
    data.update(changes)
    return data


class MountChecks(unittest.TestCase):
    def test_identical_snapshot_is_valid(self):
        source = record()
        self.assertTrue(mount.validate_current_mount(source, current_records=[source],
                                                       current_namespace='mnt:[44]', expected_namespace='mnt:[44]'))

    def test_same_mount_id_replaced_with_new_source(self):
        original = record()
        changed = record(source='/dev/sdb1')
        with self.assertRaises(mount.MountChangedError):
            mount.validate_current_mount(original, current_records=[changed], current_namespace='mnt:[44]')

    def test_mounted_on_other_device_same_path_is_rejected(self):
        with self.assertRaises(mount.MountChangedError):
            mount.validate_current_mount(record(), current_records=[record(major_minor='8:2')],
                                         current_namespace='mnt:[44]')

    def test_mount_removed_is_rejected(self):
        with self.assertRaises(mount.MountChangedError):
            mount.validate_current_mount(record(), current_records=[], current_namespace='mnt:[44]')

    def test_namespace_change_is_rejected(self):
        with self.assertRaises(mount.MountChangedError):
            mount.validate_current_mount(record(), expected_namespace='mnt:[old]',
                                         current_records=[record()], current_namespace='mnt:[new]')

    def test_overmount_obscures_old_selection(self):
        overmount = record(mount_id='18', parent_id='17', source='/dev/sdb1')
        with self.assertRaises(mount.MountChangedError):
            mount.validate_current_mount(record(), current_records=[record(), overmount],
                                         current_namespace='mnt:[44]')

    def test_unique_mount_id_detects_reused_unchanged_mountinfo_tuple(self):
        with self.assertRaises(mount.MountChangedError):
            mount.validate_current_mount(record(), current_records=[record()],
                                         current_namespace='mnt:[44]', expected_unique=5001,
                                         current_unique=5002)

    def test_fdinfo_matches_correct_mount_id(self):
        self.assertTrue(mount.validate_mount_fd(99, record(), fdinfo_text='pos:\t0\nmnt_id:\t17\n'))

    def test_fdinfo_rejects_different_mount_and_missing_id(self):
        for content in ('mnt_id:\t18\n', 'pos: 0\n'):
            with self.subTest(content=content), self.assertRaises(mount.MountChangedError):
                mount.validate_mount_fd(99, record(), fdinfo_text=content)

    def test_unique_fd_token_validation(self):
        with self.assertRaises(mount.MountChangedError):
            mount.validate_mount_fd(99, record(), fdinfo_text='mnt_id:\t17\n',
                                    expected_unique=10, fd_unique=11)

    def test_unique_mount_id_optional_on_older_kernels(self):
        self.assertIsNone(mount.unique_mount_id('/not/a/path/that/exists'))


class CancellationAndCapability(unittest.TestCase):
    def test_ext4_cancelled_before_probing_procfs(self):
        with patch.object(backend, '_device_name', return_value='sda1'), \
             patch.object(backend, '_read_text') as reader:
            with self.assertRaises(backend.InspectionCancelled):
                backend.inspect_ext4(record(), cancel_check=lambda: True)
            reader.assert_not_called()

    def test_xfs_cancelled_after_open_always_closes_fd(self):
        with patch.object(backend, '_open_mountpoint', return_value=77), \
             patch.object(backend.os, 'close') as close, \
             patch.object(backend.fcntl, 'ioctl') as ioctl:
            with self.assertRaises(backend.InspectionCancelled):
                backend.inspect_xfs(record(fstype='xfs'), cancel_check=lambda: True)
            ioctl.assert_not_called()
            close.assert_called_once_with(77)

    def test_map_cancelled_after_open_always_closes_fd(self):
        with patch.object(backend, '_open_mountpoint', return_value=77), \
             patch.object(backend.os, 'close') as close, \
             patch.object(backend.fcntl, 'ioctl') as ioctl:
            with self.assertRaises(backend.InspectionCancelled):
                backend.filesystem_map(record(fstype='ext4'), cancel_check=lambda: True)
            ioctl.assert_not_called()
            close.assert_called_once_with(77)

    def test_map_of_btrfs_rejected_without_ioctl(self):
        with patch.object(backend, '_open_mountpoint') as op:
            rows, status = backend.filesystem_map(record(fstype='btrfs'))
            self.assertEqual(rows, [])
            self.assertEqual(status['state'], 'error')
            op.assert_not_called()

    def test_capability_check_is_type_based_not_assumed_kernel_support(self):
        tree = ast.parse((IMPL / 'filesystem_dialog.py').read_text())
        node = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == 'FilesystemDetailsView')
        func = next(n for n in node.body if isinstance(n, ast.FunctionDef) and n.name == '_can_map')
        func.decorator_list = []
        ast.fix_missing_locations(func)
        ns = {}
        exec(compile(ast.Module(body=[func], type_ignores=[]), '<widget>', 'exec'), ns)
        self.assertTrue(ns['_can_map'](record(fstype='ext4')))
        self.assertTrue(ns['_can_map'](record(fstype='xfs')))
        for name in ('btrfs', 'tmpfs', 'nfs', 'zfs', ''):
            self.assertFalse(ns['_can_map'](record(fstype=name)))


class _FakeSignal:
    def __init__(self, *_):
        self.received = []
    def emit(self, value):
        self.received.append(value)


class _QObject:
    def __init__(self, *_):
        pass


def get_worker(ns):
    tree = ast.parse((IMPL / '_acquisition_worker.py').read_text())
    cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == 'FilesystemAcquisitionWorker')
    ast.fix_missing_locations(cls)
    exec(compile(ast.Module(body=[cls], type_ignores=[]), '<worker>', 'exec'), ns)
    return ns['FilesystemAcquisitionWorker']


class WorkerTests(unittest.TestCase):
    def setUp(self):
        self.validate = Mock(return_value=True)
        self.inspect = Mock(return_value={'provider': 'ext4', 'allocation': [1]})
        self.map = Mock(return_value=([{'owner': 'metadata'}], {'state': 'complete'}))
        self.env = {'QObject': _QObject, 'pyqtSignal': lambda *_: _FakeSignal(),
                    'pyqtSlot': lambda *_: lambda f: f, 'Event': Event,
                    'validate_current_mount': self.validate,
                    'inspect_filesystem': self.inspect, 'filesystem_map': self.map,
                    'InspectionCancelled': backend.InspectionCancelled,
                    'MountChangedError': mount.MountChangedError}
        self.Worker = get_worker(self.env)
        self.Worker.result.received.clear()

    def run_worker(self, kind='inspection', cancel=None):
        worker = self.Worker(kind, 9, record(), 'mnt:[44]', 100, cancel)
        worker.run()
        return self.Worker.result.received[-1]

    def test_worker_checks_mount_before_and_after(self):
        result = self.run_worker()
        self.assertEqual(result['state'], 'ok')
        self.assertEqual(self.validate.call_count, 2)
        self.inspect.assert_called_once()
        self.assertTrue(self.inspect.call_args.kwargs['verify_fd'])
        self.assertEqual(self.inspect.call_args.kwargs['expected_unique'], 100)

    def test_worker_explicit_map_path(self):
        out = self.run_worker('map')
        self.assertEqual(out['state'], 'ok')
        self.assertEqual(len(out['data'][0]), 1)
        self.map.assert_called_once()
        self.inspect.assert_not_called()

    def test_worker_cancellation_before_start(self):
        token = Event();token.set()
        out = self.run_worker(cancel=token)
        self.assertEqual(out['state'], 'cancelled')
        self.inspect.assert_not_called()

    def test_mount_replaced_after_acquisition_discards_data(self):
        self.validate.side_effect = [True, mount.MountChangedError('different mount')]
        out = self.run_worker()
        self.assertEqual(out['state'], 'stale')
        self.assertIsNone(out['data'])

    def test_worker_failure_cannot_look_complete(self):
        self.inspect.side_effect = OSError('unreadable')
        out = self.run_worker()
        self.assertEqual(out['state'], 'error')
        self.assertIsNone(out['data'])
        self.assertIn('OSError', out['reason'])

    def test_ui_acquisition_is_signal_driven_no_synchronous_backend_in_request_handlers(self):
        source = (IMPL / 'filesystem_dialog.py').read_text()
        tree = ast.parse(source)
        cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == 'FilesystemDetailsView')
        for name in ('refresh_details', 'acquire_map'):
            method = next(n for n in cls.body if isinstance(n, ast.FunctionDef) and n.name == name)
            called = [n.func.id for n in ast.walk(method) if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)]
            self.assertNotIn('inspect_filesystem', called)
            self.assertNotIn('filesystem_map', called)
        self.assertIn('self._render_timer.start(0)', source)
        self.assertIn('self._filter_timer.start(0)', source)
        self.assertIn('worker.result.connect(self._handle_acquisition_result)', source)


if __name__ == '__main__':
    unittest.main()
