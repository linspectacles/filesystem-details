"""0.1.2 provider evidence regression suite; mocks Linux ioctls and procfs.

The real ext4/XFS/Btrfs acquisition code is exercised with simulated responses.
No mutation, privilege, device access or PyQt6 is required.
"""
from __future__ import annotations

import ast
import ctypes
import errno
import importlib.util
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
BACKEND = ROOT / 'filesystem_details' / 'filesystem_details.py'
DIALOG = ROOT / 'filesystem_details' / 'filesystem_dialog.py'
_spec = importlib.util.spec_from_file_location('fsd_012_backend', BACKEND)
backend = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(backend)


class Ext4CompletenessTests(unittest.TestCase):
    GOOD = '#group: free frags first pa [ 2^0 2^1 ]\n# 0: 5 1 0 0 [ 0 2 ]\n# 1: 9 1 0 0 [ 1 1 ]'

    def run_ext4(self, text, *, truncated=False, read_state='ok'):
        with patch.object(backend, '_device_name', return_value='test-device'), \
             patch.object(backend, '_read_text', return_value=('', 'unavailable')), \
             patch.object(backend, '_read_text_with_limit', return_value=(text, read_state, truncated)):
            return backend.inspect_ext4({'fstype':'ext4', 'source':'/dev/test-device'})

    def test_bounded_reader_exact_boundary_is_not_truncated(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / 'mb_groups'
            p.write_bytes(b'1234')
            self.assertEqual(backend._read_text_with_limit(p, 4), ('1234', 'ok', False))
            p.write_bytes(b'12345')
            self.assertEqual(backend._read_text_with_limit(p, 4), ('1234', 'ok', True))

    def test_normal_complete_and_parser_compatibility(self):
        rows = backend._parse_ext4_mb_groups(self.GOOD)
        self.assertEqual(len(rows), 2)
        out = self.run_ext4(self.GOOD)
        self.assertEqual(out['acquisition']['allocation']['state'], 'complete')
        self.assertEqual(out['acquisition']['allocation']['acquired'], 2)
        self.assertEqual(out['acquisition']['allocation']['failed'], 0)
        self.assertEqual(out['summary']['Allocator Input Truncated'], 'No')

    def test_malformed_line_after_good_record_is_partial(self):
        out = self.run_ext4(self.GOOD + '\ncorrupted row')
        self.assertEqual(out['acquisition']['allocation']['state'], 'partial')
        self.assertEqual(out['acquisition']['allocation']['failed'], 1)
        self.assertEqual(len(out['allocation']), 2)
        self.assertIn('partial', next(v for k,v in out['source_status'].items() if 'mb_groups' in k))

    def test_only_bad_line_is_error_not_complete(self):
        out = self.run_ext4('#group: free frags first [ 2^0 ]\nnot a valid group')
        self.assertEqual(out['acquisition']['allocation']['state'], 'error')
        self.assertEqual(out['allocation'], [])

    def test_truncated_with_valid_rows_preserves_rows(self):
        out = self.run_ext4(self.GOOD, truncated=True)
        self.assertEqual(out['acquisition']['allocation']['state'], 'truncated')
        self.assertEqual(len(out['allocation']), 2)
        self.assertTrue(out['acquisition']['allocation']['input_truncated'])
        self.assertIn('32', out['acquisition']['allocation']['reason'])

    def test_matching_shape_without_numeric_fields_is_not_parsed(self):
        out = self.run_ext4('#group: free frags first [ 2^0 ]\n# 2: invalid [not digits]')
        self.assertEqual(out['acquisition']['allocation']['state'], 'error')
        self.assertEqual(out['acquisition']['allocation']['failed'], 1)

    def test_readable_header_only_is_not_complete(self):
        out = self.run_ext4('#group: free frags first pa [ 2^0 ]')
        self.assertEqual(out['acquisition']['allocation']['state'], 'error')

    def test_unavailable_and_read_error_are_distinct(self):
        unavailable = self.run_ext4('', read_state='access denied')
        self.assertEqual(unavailable['acquisition']['allocation']['state'], 'unavailable')
        bad = self.run_ext4('', read_state='read error: EIO')
        self.assertEqual(bad['acquisition']['allocation']['state'], 'error')


class XfsCompletenessTests(unittest.TestCase):
    def run_xfs(self, missing=(), *, geometry_error=False, groups=3):
        missing = set(missing)
        def fake_ioctl(fd, command, raw, mutate=True):
            if command == backend.XFS_IOC_FSGEOMETRY:
                if geometry_error:
                    raise OSError(errno.ENOTTY, 'not supported')
                geom = backend.XfsFsopGeom.from_buffer(raw)
                geom.agcount = groups
                geom.blocksize = 4096
                return 0
            self.assertEqual(command, backend.XFS_IOC_AG_GEOMETRY)
            ag = backend.XfsAgGeometry.from_buffer(raw)
            if ag.ag_number in missing:
                raise OSError(errno.EIO, 'simulated AG read error')
            ag.ag_freeblks = 5 + ag.ag_number
            ag.ag_length = 4096
            return 0
        with patch.object(backend, '_open_mountpoint', return_value=55), \
             patch.object(backend.os, 'close'), \
             patch.object(backend.fcntl, 'ioctl', side_effect=fake_ioctl):
            return backend.inspect_xfs({'fstype':'xfs', 'mount_point':'/test'})

    def test_all_ag_queries_complete(self):
        out = self.run_xfs()
        r = out['acquisition']['allocation']
        self.assertEqual((r['state'],r['acquired'],r['expected'],r['failed']), ('complete',3,3,0))
        self.assertEqual(out['summary']['AG Geometry Acquired'], 3)

    def test_one_failure_preserves_placeholder_and_partial_status(self):
        out = self.run_xfs({1})
        r = out['acquisition']['allocation']
        self.assertEqual((r['state'],r['acquired'],r['expected'],r['failed']), ('partial',2,3,1))
        self.assertEqual(len(out['allocation']),3)
        self.assertIn('Unavailable:',out['allocation'][1]['state'])
        self.assertIn('partial:',out['source_status']['XFS_IOC_AG_GEOMETRY'])

    def test_all_ag_fail_is_error_even_with_placeholder_rows(self):
        out = self.run_xfs({0,1,2})
        self.assertEqual(len(out['allocation']), 3)
        self.assertEqual(out['acquisition']['allocation']['state'], 'error')
        self.assertEqual(out['summary']['AG Geometry Acquired'], 0)

    def test_failed_geometry_is_unavailable(self):
        out = self.run_xfs(geometry_error=True)
        self.assertEqual(out['acquisition']['allocation']['state'], 'unavailable')


class BtrfsCompletenessTests(unittest.TestCase):
    def space_ioctl(self, initial, final, *, fail_second=False, recheck=None):
        calls = 0
        def respond(buffer):
            nonlocal calls
            calls += 1
            base = backend.BtrfsSpaceArgsBase.from_buffer(buffer)
            if calls == 1:
                self.assertEqual(base.space_slots, 0)
                base.total_spaces = initial
                return
            if calls == 3:
                self.assertEqual(base.space_slots, 0)
                base.total_spaces = initial if recheck is None else recheck
                return
            if fail_second:
                raise OSError(errno.EIO, 'simulated info failure')
            slots = int(base.space_slots)
            self.assertEqual(slots, min(initial,4096))
            base.total_spaces = final
            count = min(slots,final)
            for j in range(count):
                r = backend.BtrfsSpaceInfo.from_buffer(
                    buffer, ctypes.sizeof(backend.BtrfsSpaceArgsBase)+j*ctypes.sizeof(backend.BtrfsSpaceInfo))
                r.flags = 1
                r.total_bytes = 100
                r.used_bytes = 60
        return respond

    def test_space_normal_and_unused_in_allocated_class(self):
        response = self.space_ioctl(2,2)
        with patch.object(backend.fcntl, 'ioctl', side_effect=lambda fd,cmd,buf,mutate=True: response(buf)):
            rows,state = backend._btrfs_space_info(55, include_status=True)
        self.assertEqual((state['state'],state['acquired'],state['expected']),('complete',2,2))
        self.assertEqual(rows[0]['free_bytes'],40)

    def test_space_safety_limit_is_not_hidden(self):
        response = self.space_ioctl(5000,5000)
        with patch.object(backend.fcntl, 'ioctl', side_effect=lambda fd,cmd,buf,mutate=True: response(buf)):
            rows,state = backend._btrfs_space_info(55, include_status=True)
        self.assertEqual(len(rows),4096)
        self.assertEqual(state['state'],'truncated')
        self.assertEqual(state['reported_initial'],5000)
        self.assertEqual(state['limit_entries'],4096)

    def test_space_increase_between_calls_is_partial_not_complete(self):
        response = self.space_ioctl(2,3)
        with patch.object(backend.fcntl, 'ioctl', side_effect=lambda fd,cmd,buf,mutate=True: response(buf)):
            rows,state = backend._btrfs_space_info(55, include_status=True)
        self.assertEqual(len(rows),2)
        self.assertEqual(state['state'],'partial')
        self.assertEqual(state['reported_final'],3)

    def test_second_full_buffer_with_later_growth_is_partial(self):
        # Kernel may cap total_spaces of the second ioctl at space_slots.
        response = self.space_ioctl(2,2,recheck=3)
        with patch.object(backend.fcntl,'ioctl',side_effect=lambda fd,cmd,buf,mutate=True: response(buf)):
            rows,state=backend._btrfs_space_info(55,include_status=True)
        self.assertEqual(len(rows),2)
        self.assertEqual(state['state'],'partial')
        self.assertEqual(state['reported_recheck'],3)

    def test_space_decrease_between_calls_is_partial(self):
        response = self.space_ioctl(3,2)
        with patch.object(backend.fcntl, 'ioctl', side_effect=lambda fd,cmd,buf,mutate=True: response(buf)):
            rows,state = backend._btrfs_space_info(55, include_status=True)
        self.assertEqual(len(rows),2)
        self.assertEqual(state['state'],'partial')

    def test_saturated_count_recheck_error_is_partial(self):
        response = self.space_ioctl(2,2)
        def fake(fd,cmd,buf,mutate=True):
            if not len(buf) > ctypes.sizeof(backend.BtrfsSpaceArgsBase) and fake.calls == 2:
                raise OSError(errno.EIO,'recheck denied')
            fake.calls += 1
            response(buf)
        fake.calls = 0
        with patch.object(backend.fcntl,'ioctl',side_effect=fake):
            rows,state=backend._btrfs_space_info(55,include_status=True)
        self.assertEqual(len(rows),2)
        self.assertEqual(state['state'],'partial')

    def test_space_second_ioctl_failure_is_not_complete(self):
        response = self.space_ioctl(2,2,fail_second=True)
        with patch.object(backend.fcntl,'ioctl',side_effect=lambda fd,cmd,buf,mutate=True: response(buf)):
            with self.assertRaises(OSError):
                backend._btrfs_space_info(55,include_status=True)

    def run_btrfs(self, *, expected_devices=2, max_id=3, found_ids=(1,3), errors=(),
                  space_initial=2, space_final=2, fail_space=False):
        found_ids = set(found_ids)
        errors = set(errors)
        space = self.space_ioctl(space_initial,space_final, fail_second=fail_space)
        def ioctl(fd,cmd,buf,mutate=True):
            if cmd == backend.BTRFS_IOC_FS_INFO:
                info = backend.BtrfsFsInfo.from_buffer(buf)
                info.max_id = max_id
                info.num_devices = expected_devices
                info.nodesize = 16384
                info.sectorsize = 4096
            elif cmd == backend.BTRFS_IOC_DEV_INFO:
                dev=backend.BtrfsDevInfo.from_buffer(buf)
                if dev.devid in errors:
                    raise OSError(errno.EIO,'device query failed')
                if dev.devid not in found_ids:
                    raise OSError(errno.ENODEV,'sparse device id')
                dev.total_bytes=200
                dev.bytes_used=90
            else:
                self.assertEqual(cmd,backend.BTRFS_IOC_SPACE_INFO)
                space(buf)
        with patch.object(backend,'_open_mountpoint',return_value=55), \
             patch.object(backend.os,'close'), \
             patch.object(backend.fcntl,'ioctl',side_effect=ioctl):
            return backend.inspect_btrfs({'fstype':'btrfs','mount_point':'/test'})

    def test_sparse_devices_complete_with_matching_count(self):
        out=self.run_btrfs()
        r=out['acquisition']['devices']
        self.assertEqual((r['state'],r['acquired'],r['expected']),('complete',2,2))
        self.assertEqual([x['device_id'] for x in out['devices']],[1,3])
        self.assertEqual(out['acquisition']['allocation']['state'],'complete')
        self.assertEqual(next(label for key,label in out['allocation_columns'] if key=='free_bytes'),
                         'Unused in Allocated Class Space')
        self.assertIn('not free device capacity',out['summary']['Space Class Unused Meaning'])

    def test_fewer_devices_partial(self):
        out=self.run_btrfs(found_ids=(1,))
        self.assertEqual(out['acquisition']['devices']['state'],'partial')
        self.assertEqual(out['summary']['Member Devices Acquired'],1)
        self.assertEqual(out['summary']['Member Devices Expected'],2)

    def test_non_missing_device_error_is_visible(self):
        out=self.run_btrfs(found_ids=(1,3),errors=(2,))
        self.assertEqual(out['acquisition']['devices']['state'],'partial')
        self.assertEqual(out['acquisition']['devices']['failed'],1)

    def test_device_id_bound_is_disclosed(self):
        out=self.run_btrfs(expected_devices=2,max_id=65537,found_ids=(1,),space_initial=0)
        self.assertEqual(out['acquisition']['devices']['state'],'truncated')
        self.assertEqual(out['acquisition']['devices']['id_limit'],65536)
        self.assertEqual(out['summary']['Member Devices Acquired'],1)

    def test_btrfs_space_error_does_not_erase_device_results(self):
        out=self.run_btrfs(fail_space=True)
        self.assertEqual(out['acquisition']['allocation']['state'],'unavailable')
        self.assertEqual(out['acquisition']['devices']['state'],'complete')
        self.assertEqual(len(out['devices']),2)

    def test_summary_has_source_status_and_counts(self):
        out=self.run_btrfs(found_ids=(1,),space_initial=2,space_final=3)
        self.assertIn('partial',out['source_status']['BTRFS_IOC_SPACE_INFO'])
        self.assertEqual(out['summary']['Space Entries Initially Reported'],2)
        self.assertEqual(out['summary']['Space Entries Returned'],3)


class ExportAndPreservationTests(unittest.TestCase):
    def test_allocation_completeness_flattening(self):
        tree=ast.parse(DIALOG.read_text())
        cls=next(n for n in tree.body if isinstance(n,ast.ClassDef) and n.name=='FilesystemDetailsView')
        fn=next(n for n in cls.body if isinstance(n,ast.FunctionDef) and n.name=='_append_acquisition')
        mod=ast.Module(body=[fn],type_ignores=[])
        ast.fix_missing_locations(mod)
        ns={'_display_value':lambda k,v: str(v)}
        exec(compile(mod,str(DIALOG),'exec'),ns)
        rows=[]
        ns['_append_acquisition'](rows,'Allocation',
            {'state':'partial','expected':8,'acquired':6,'failed':2,'reason':'2 AGs unavailable'})
        self.assertIn({'view':'Allocation','record':'','field':'Acquisition State','value':'partial'},rows)
        self.assertIn({'view':'Allocation','record':'','field':'Expected / Reported Records','value':'8'},rows)
        self.assertIn({'view':'Allocation','record':'','field':'Acquisition Explanation','value':'2 AGs unavailable'},rows)

    def test_metadata_terminology_is_consistent(self):
        source = DIALOG.read_text(encoding='utf-8')
        self.assertIn('if key == "free_bytes" and self.deep.get("provider") == "Btrfs"', source)
        self.assertIn('Unused in Allocated Class Space', source)


if __name__=='__main__':
    unittest.main()
