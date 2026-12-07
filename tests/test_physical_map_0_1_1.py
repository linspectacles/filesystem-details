"""Focused 0.1.1 Physical Map regression tests (no PyQt6 required).

Linux ioctl responses are simulated; these are not tests against a mounted
filesystem.  The presentation/export contracts are exercised from the actual
source functions using AST extraction because PyQt6 may not be installed.
"""
from __future__ import annotations

import ast
import csv
import errno
import importlib.util
import io
import json
import os
from pathlib import Path
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
BACKEND_PATH = ROOT / 'filesystem_details' / 'filesystem_details.py'
DIALOG_PATH = ROOT / 'filesystem_details' / 'filesystem_dialog.py'
SUPPORT_PATH = ROOT / 'filesystem_details' / '_support.py'

spec = importlib.util.spec_from_file_location('fsd_tested_backend', BACKEND_PATH)
backend = importlib.util.module_from_spec(spec)
spec.loader.exec_module(backend)


def _ioctl_responses(*batches):
    """Mock one or more GETFSMAP batches, then assert no accidental extra request."""
    pending = iter(batches)

    def ioctl(fd, command, buffer, mutate=True):
        assert command == backend.FS_IOC_GETFSMAP
        batch = next(pending)
        if isinstance(batch, BaseException):
            raise batch
        entries, oflags = batch
        head = backend.FsMapHead.from_buffer(buffer)
        head.fmh_oflags = oflags
        head.fmh_entries = len(entries)
        for index, definition in enumerate(entries):
            rec = backend.FsMap.from_buffer(
                buffer,
                backend.ctypes.sizeof(backend.FsMapHead) + index * backend.ctypes.sizeof(backend.FsMap),
            )
            for key, value in definition.items():
                setattr(rec, 'fmr_' + key, value)
        return 0

    return ioctl


def rec(*, flags=0, offset=77, device=None, physical=0, owner=41, length=4096):
    return dict(flags=flags, offset=offset, device=os.makedev(8, 1) if device is None else device,
                physical=physical, owner=owner, length=length)


class MapTests(unittest.TestCase):
    def get_map(self, batches, *, fstype='ext4', max_records=20, batch_size=2):
        with patch.object(backend, '_open_mountpoint', return_value=88), \
             patch.object(backend.os, 'close'), \
             patch.object(backend.fcntl, 'ioctl', side_effect=_ioctl_responses(*batches)):
            return backend.filesystem_map(dict(mount_point='/dummy', fstype=fstype),
                                          max_records=max_records, batch_size=batch_size)

    def test_special_owner_has_no_logical_offset_but_raw_is_qualified(self):
        records, status = self.get_map([([rec(flags=backend.FMR_OF_SPECIAL_OWNER | backend.FMR_OF_LAST)], backend.FMH_OF_DEV_T)])
        self.assertEqual(status['state'], 'complete')
        self.assertIsNone(records[0]['logical_offset'])
        self.assertEqual(records[0]['logical_offset_raw'], 77)
        self.assertIn('Not meaningful', records[0]['logical_offset_reason'])
        self.assertEqual(records[0]['device_display'], '8:1')
        self.assertEqual(records[0]['device'], os.makedev(8, 1))
        self.assertEqual(records[0]['device_major'], 8)
        self.assertEqual(records[0]['device_minor'], 1)

    def test_extent_map_flag_makes_logical_offset_not_applicable(self):
        rows, _ = self.get_map([([rec(flags=backend.FMR_OF_EXTENT_MAP | backend.FMR_OF_LAST)], 0)])
        self.assertIsNone(rows[0]['logical_offset'])
        self.assertEqual(rows[0]['logical_offset_raw'], 77)

    def test_ordinary_extent_has_meaningful_logical_offset(self):
        rows, status = self.get_map([([rec(flags=backend.FMR_OF_LAST, offset=1234)], 0)])
        self.assertEqual(rows[0]['logical_offset'], 1234)
        self.assertNotIn('logical_offset_raw', rows[0])
        self.assertEqual(status['state'], 'complete')

    def test_exact_limit_and_last_is_complete_not_truncated(self):
        rows, status = self.get_map([([rec(flags=backend.FMR_OF_LAST)], 0)], max_records=1, batch_size=1)
        self.assertEqual(len(rows), 1)
        self.assertEqual(status['state'], 'complete')
        self.assertFalse(status['truncated'])

    def test_limit_without_last_is_truncated(self):
        rows, status = self.get_map([([rec()], 0)], max_records=1, batch_size=1)
        self.assertEqual(len(rows), 1)
        self.assertEqual(status['state'], 'truncated')
        self.assertTrue(status['truncated'])

    def test_later_ioctl_error_retains_valid_records_and_is_partial(self):
        rows, status = self.get_map([
            ([rec(physical=0), rec(physical=4096)], 0),
            OSError(errno.EIO, 'test io error'),
        ], max_records=5, batch_size=2)
        self.assertEqual(len(rows), 2)
        self.assertEqual(status['state'], 'partial')
        self.assertFalse(status['truncated'])
        self.assertIn('request failed', status['error'])

    def test_first_ioctl_error_is_error_not_empty_success(self):
        rows, status = self.get_map([OSError(errno.EIO, 'test error')])
        self.assertEqual(rows, [])
        self.assertEqual(status['state'], 'error')
        self.assertTrue(status['error'])

    def test_permission_denial_is_not_unsupported(self):
        _, status = self.get_map([OSError(errno.EACCES, 'access denied')])
        self.assertEqual(status['state'], 'error')
        self.assertIn('Permission denied', status['error'])

    def test_unsupported_after_records_is_partial_not_unavailable(self):
        rows, status = self.get_map([
            ([rec(physical=0), rec(physical=4096)], 0),
            OSError(errno.ENOTTY, 'ioctl unsupported'),
        ])
        self.assertEqual(len(rows), 2)
        self.assertEqual(status['state'], 'partial')

    def test_empty_success_is_complete(self):
        rows, status = self.get_map([([], backend.FMH_OF_DEV_T)])
        self.assertEqual(rows, [])
        self.assertEqual(status['state'], 'complete')

    def test_no_dev_t_flag_must_not_decode_to_major_minor(self):
        rows, status = self.get_map([([rec(flags=backend.FMR_OF_LAST, device=12345)], 0)])
        self.assertEqual(rows[0]['device_display'], '12345')
        self.assertNotIn('device_major', rows[0])
        self.assertFalse(status['device_values_are_dev_t'])

    def test_unsupported_btrfs_does_not_even_open_mount(self):
        with patch.object(backend, '_open_mountpoint') as mount:
            rows, status = backend.filesystem_map({'fstype': 'btrfs', 'mount_point': '/dummy'})
        self.assertEqual(rows, [])
        self.assertEqual(status['state'], 'error')
        mount.assert_not_called()

    def test_no_records_limit_reports_bounded_not_complete(self):
        with patch.object(backend, '_open_mountpoint', return_value=88), patch.object(backend.os, 'close'):
            rows, status = backend.filesystem_map({'fstype':'xfs', 'mount_point':'/dummy'}, max_records=0)
        self.assertEqual(rows, [])
        self.assertEqual(status['state'], 'truncated')


def extracted(source, function_names, *, class_name=None, namespace=None):
    tree = ast.parse(source.read_text(encoding='utf-8'))
    children = tree.body
    if class_name:
        children = next(n for n in children if isinstance(n, ast.ClassDef) and n.name == class_name).body
    nodes = [n for n in children if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name in function_names]
    assert len(nodes) == len(function_names), (source, function_names)
    module = ast.Module(body=nodes, type_ignores=[])
    ast.fix_missing_locations(module)
    ns = dict(namespace or {})
    exec(compile(module, str(source), 'exec'), ns)
    return ns


class PresentationExportTests(unittest.TestCase):
    """Exercise actual presentation and export functions without a Qt display."""

    def setUp(self):
        ns = extracted(DIALOG_PATH, ['_display_value'], namespace={'format_bytes':lambda n:f'{n} B'})
        self.display = ns['_display_value']
        self.assertEqual(self.display('logical_offset', None), 'Not applicable')
        self.assertEqual(self.display('length', None), 'Unavailable')

        self.exports = []
        def capture(parent, title, records, columns=None, sections=None, json_source_data=None):
            self.exports.append((title, records, columns, sections))
        ns = extracted(
            DIALOG_PATH,
            ['_export_context', '_append_fields', 'export_selected_views'],
            class_name='FilesystemDetailsView',
            namespace={'_display_value':self.display, 'export_records_dialog':capture},
        )
        self.view = type('TestView', (), ns)()
        self.view.record = {'mount_point':'/boot','fstype':'ext4'}
        self.view.deep = {'provider':'ext4','allocation':[]}
        self.view._summary_text = '--- MOUNT ---\nMount Point: /boot\n'
        self.view._allocation_columns = []
        self.view.map_status = {'state':'partial', 'source':'FS_IOC_GETFSMAP', 'truncated':False,
                                'error':'request failed', 'device_values_are_dev_t':True}
        self.view.map_rows = [{
            'device': os.makedev(8,1), 'device_display':'8:1', 'device_major':8, 'device_minor':1,
            'physical_start':0, 'physical_end':4095, 'length':4096,
            'owner':'Filesystem Metadata','owner_raw':3,'logical_offset':None,
            'logical_offset_raw':77,
            'logical_offset_reason':'Not meaningful for special-owner or extent-map records',
            'flags':'Special Owner','flags_raw':backend.FMR_OF_SPECIAL_OWNER,
        }]
        self.view.export_selected_views(['map'])
        self.assertEqual(len(self.exports), 1)
        _, self.rows, self.columns, self.sections = self.exports[0]
        self.assertIn({'view':'Physical Map', 'record':'', 'field':'Map Status: state', 'value':'partial'}, self.rows)
        self.assertIn({'view':'Physical Map', 'record':'1', 'field':'Device', 'value':'8:1'}, self.rows)
        self.assertIn({'view':'Physical Map', 'record':'1', 'field':'Device Raw Identifier', 'value':f'{os.makedev(8,1):,}'}, self.rows)
        self.assertIn({'view':'Physical Map', 'record':'1', 'field':'Logical Offset', 'value':'Not applicable'}, self.rows)
        self.assertIn({'view':'Physical Map', 'record':'1', 'field':'Raw Offset (not meaningful for this record)', 'value':'77'}, self.rows)

    def test_all_four_formats_retain_status_and_qualified_offset(self):
        support = extracted(SUPPORT_PATH, ['_safe_scalar','_friendly_label','_export_schema',
                                           '_plain_text_export','_csv_export','_markdown_export'],
                            namespace={'csv':csv,'io':io})
        # The test uses exactly the flattened records and columns created by the view.
        order, labels, clean = support['_export_schema'](self.rows, self.columns)
        plain = support['_plain_text_export']('Filesystem Details',order,labels,clean,self.sections)
        comma = support['_csv_export'](order,labels,clean)
        markdown = support['_markdown_export']('Filesystem Details',order,labels,clean,self.sections)
        encoded = json.dumps({'applet':'Filesystem Details','items':clean,'sections':self.sections})
        for output in (plain,comma,markdown,encoded):
            self.assertIn('Not applicable',output)
            self.assertIn('8:1',output)
            self.assertIn('partial',output)
            self.assertIn('not meaningful', output.lower())
        self.assertEqual(json.loads(encoded)['items'][0]['field'], 'Map Status: state')

    def test_map_status_presentation_is_not_relabelled_unavailable(self):
        source = DIALOG_PATH.read_text(encoding='utf-8')
        self.assertIn('Partial physical map:', source)
        self.assertIn('state == "truncated"',source)
        self.assertIn('state == "error"',source)


if __name__ == '__main__':
    unittest.main()
