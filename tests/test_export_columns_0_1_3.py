"""0.1.3 export and column-visibility regressions without a GUI dependency.

Extracts the shipped methods via AST so failures exercise the actual applet
logic on a platform without PyQt6 or mounted test filesystems.
"""
import ast
import csv
import io
import json
import unittest
from pathlib import Path

BASE = Path(__file__).resolve().parents[1] / 'filesystem_details'


def _extract_function(file, name, globs):
    mod = ast.parse((BASE / file).read_text())
    node = next(n for n in mod.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == name)
    code = compile(ast.Module(body=[node], type_ignores=[]), str(BASE / file), 'exec')
    exec(code, globs)
    return globs[name]


def _extract_methods(file, classname, names, globs):
    mod = ast.parse((BASE / file).read_text())
    cls = next(n for n in mod.body if isinstance(n, ast.ClassDef) and n.name == classname)
    selected = [n for n in cls.body if isinstance(n, ast.FunctionDef) and n.name in names]
    cls = ast.ClassDef(name=classname, bases=[], keywords=[], body=selected, decorator_list=[])
    ast.fix_missing_locations(cls)
    exec(compile(ast.Module(body=[cls], type_ignores=[]), str(BASE / file), 'exec'), globs)
    return globs[classname]


class TestExport(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        globs = {'io': io, 'csv': csv, 'json': json, '_friendly_label': lambda s: s.replace('_', ' ').title()}
        for name in ('_safe_scalar', '_export_schema', '_plain_text_export', '_csv_export', '_markdown_export'):
            _extract_function('_support.py', name, globs)
        _extract_function('filesystem_dialog.py', '_display_value', globs)
        # No actual UI loading; export helper is the one in shipped Qt view.
        view = _extract_methods('filesystem_dialog.py', 'FilesystemDetailsView', ('_append_fields',), globs)
        cls.append = staticmethod(view._append_fields)
        cls.g = globs

    def test_ext4_buddy_counts_and_undeclared_fields(self):
        flat = []
        self.append(flat, 'Allocation', [{
            'group': 1, 'buddy_counts': [0, 3, 12, 5],
            'unexpected': {'inner': [4, {'leaf': 8}]},
            'raw_fields': {'free_blocks': 10, 'feature': 'present'},
        }], [('group', 'Group')])
        fields = [(r['field'], r['value']) for r in flat]
        self.assertIn(('Buddy Counts / 2^0', '0'), fields)
        self.assertIn(('Buddy Counts / 2^1', '3'), fields)
        self.assertIn(('Buddy Counts / 2^2', '12'), fields)
        self.assertIn(('Buddy Counts / 2^3', '5'), fields)
        self.assertIn(('Unexpected / inner / 1 / leaf', '8'), fields)
        self.assertIn(('Raw: free_blocks', '10'), fields)
        self.assertEqual(fields.count(('Group', '1')), 1)
        self.assertEqual(len(fields), len(set(field for field, _ in fields)))

    def test_nested_empty_dict_list_and_boolean(self):
        flat = []
        self.append(flat, 'Allocation', [{'root': {'empty': {}, 'list': [], 'truth': True}}], [])
        self.assertIn('Root / empty', [r['field'] for r in flat])
        self.assertIn('Root / list', [r['field'] for r in flat])
        self.assertIn('Root / truth', [r['field'] for r in flat])

    def test_declared_fields_export_only_once(self):
        flat = []
        self.append(flat, 'Map', [{'owner': 'ext4', 'owner_raw': '0x4', 'flags': 'last'}],
                    [('owner', 'Owner'), ('flags', 'Flags')])
        self.assertEqual([r['field'] for r in flat], ['Owner', 'Flags', 'Owner Raw'])

    def test_no_record_status(self):
        flat = []
        self.append(flat, 'Map', [], [('device', 'Device')])
        self.assertEqual(flat[0]['value'], 'No collected records.')

    def test_fidelity_across_all_four_formats(self):
        flat = []
        self.append(flat, 'Allocation', [{
            'group': 1, 'buddy_counts': [0, 3, 12], 'detail': 'a|b\nc',
            'extra': {'name': '雪'}
        }], [('group', 'Group')])
        order, labels, clean = self.g['_export_schema'](flat, [('view','View'),('record','Record'),('field','Field'),('value','Value')])
        text = self.g['_plain_text_export']('Filesystem Details',order,labels,clean,{})
        csv_text = self.g['_csv_export'](order,labels,clean)
        js_text = json.dumps({'items': clean}, ensure_ascii=False)
        md = self.g['_markdown_export']('Filesystem Details',order,labels,clean,{})
        for payload in (text,csv_text,js_text,md):
            self.assertIn('Buddy Counts / 2^2',payload)
            self.assertIn('雪',payload)
        parsed=list(csv.DictReader(io.StringIO(csv_text)))
        self.assertEqual(len(parsed),len(flat))
        self.assertEqual(len(json.loads(js_text)['items']), len(flat))
        self.assertIn('a\\|b',md)

    def test_json_preserves_native_values_without_breaking_flat_items(self):
        import tempfile
        from pathlib import Path
        with tempfile.TemporaryDirectory() as folder:
            dest = Path(folder) / 'test.json'
            class FileDialog:
                @staticmethod
                def getSaveFileName(*_args):
                    return str(dest), 'JSON (*.json)'
            g = dict(self.g)
            g.update({'QFileDialog': FileDialog, 'Path': Path,
                      '_slug': lambda text: 'filesystem-details'})
            exporter = _extract_function('_support.py', 'export_records_dialog', g)
            raw = [{'group': 1, 'buddy_counts': [0, 3, 12],
                    'loaded': True, 'missing': None}]
            flattened = []
            self.append(flattened, 'Allocation', raw, [('group', 'Group')])
            exported = exporter(None, 'Filesystem Details', flattened,
                                columns=[('view','View'),('record','Record'),
                                         ('field','Field'),('value','Value')],
                                json_source_data={'allocation': raw})
            self.assertEqual(exported, dest)
            payload = json.loads(dest.read_text())
            self.assertIn('items', payload)
            self.assertEqual(payload['raw_views']['allocation'][0]['buddy_counts'], [0, 3, 12])
            self.assertIs(payload['raw_views']['allocation'][0]['loaded'], True)
            self.assertIsNone(payload['raw_views']['allocation'][0]['missing'])

    def test_json_does_not_add_unselected_views(self):
        text = (BASE / 'filesystem_dialog.py').read_text()
        self.assertIn('if "allocation" in selected:', text)
        self.assertIn('if "map" in selected:', text)
        self.assertIn('if "summary" in selected:', text)
        self.assertIn('json_source_data=json_source_data', text)

    def test_no_hidden_columns_affect_export(self):
        # Export works from backend record dictionaries; it never checks Qt column visibility.
        flat=[]
        self.append(flat,'Allocation',[{'group':1,'hidden_value':'still exported'}],[('group','Group')])
        self.assertIn('Hidden Value',[r['field'] for r in flat])


class FakeHeader:
    def __init__(self): self.resize={}; self.stretch_last = True
    def setStretchLastSection(self, b): self.stretch_last=b
    def setSectionResizeMode(self, i, mode): self.resize[i]=mode


class FakeTable:
    def __init__(self, n): self.n=n; self.hidden=set(); self.header=FakeHeader()
    def columnCount(self): return self.n
    def isColumnHidden(self, i): return i in self.hidden
    def setColumnHidden(self, i, hidden):
        if hidden: self.hidden.add(i)
        else: self.hidden.discard(i)
    def horizontalHeader(self): return self.header


class FakeSettings:
    def __init__(self): self.values={}
    def setValue(self, k, v): self.values[k]=v
    def value(self, k, default=None): return self.values.get(k,default)


class QHeaderViewStub:
    class ResizeMode:
        Stretch='stretch'
        Interactive='interactive'


class TestColumnVisibility(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.g={'QHeaderView':QHeaderViewStub}
        cls.View=_extract_methods('filesystem_dialog.py', 'FilesystemDetailsView', (
            '_column_identity', '_apply_column_visibility', '_resize_visible_columns',
            '_set_column_visible', 'refresh_column_visibility'),cls.g)
        cls.Applet=_extract_methods('applet.py','FilesystemDetailsApplet',(
            '_column_visibility_changed','apply_host_settings'),cls.g)

    def make(self, provider='ext4'):
        owner=self.Applet(); owner.settings=FakeSettings(); owner._hidden_columns=set(); owner._host_column_callback=None
        view=self.View(); view.deep={'provider':provider}; view.owner=owner
        view._column_specs={
            'allocation':[('group','Group'),('free_blocks','Free Blocks'),('buddy_counts','Buddy Counts')],
            'map':[('device_display','Device'),('owner','Owner'),('flags','Flags')],
        }
        view.allocation_table=FakeTable(3); view.map_table=FakeTable(3)
        owner.details_view=view
        view.apply_host_font=lambda _:None
        return owner,view

    def test_per_provider_ids(self):
        o,v=self.make()
        self.assertEqual(v._column_identity('allocation','group'),'allocation.ext4.group')
        v.deep={'provider':'XFS'}
        self.assertEqual(v._column_identity('allocation','group'),'allocation.xfs.group')
        self.assertEqual(v._column_identity('map','owner'),'map.owner')

    def test_hide_and_callback(self):
        o,v=self.make(); calls=[]
        o._host_column_callback=lambda hidden:calls.append(hidden)
        self.assertTrue(v._set_column_visible('allocation',1,False))
        self.assertTrue(v.allocation_table.isColumnHidden(1))
        self.assertEqual(calls[-1],['allocation.ext4.free_blocks'])
        self.assertEqual(o.settings.value('columns/hidden'), calls[-1])
        self.assertFalse(v.map_table.isColumnHidden(1))

    def test_cannot_hide_last(self):
        o,v=self.make()
        self.assertTrue(v._set_column_visible('map',0,False))
        self.assertTrue(v._set_column_visible('map',1,False))
        self.assertFalse(v._set_column_visible('map',2,False))
        self.assertFalse(v.map_table.isColumnHidden(2))

    def test_host_preferences_and_switching(self):
        o,v=self.make(); calls=[]
        o.apply_host_settings({'metadata_font':'', 'hidden_columns':['allocation.ext4.group','map.flags']}, calls.append)
        self.assertTrue(v.allocation_table.isColumnHidden(0))
        self.assertTrue(v.map_table.isColumnHidden(2))
        v.deep={'provider':'Btrfs'}; v.refresh_column_visibility()
        self.assertFalse(v.allocation_table.isColumnHidden(0))
        self.assertTrue(v.map_table.isColumnHidden(2))
        v.deep={'provider':'ext4'}; v.refresh_column_visibility()
        self.assertTrue(v.allocation_table.isColumnHidden(0))
        self.assertEqual(calls,[])   # Loading settings must not notify host

    def test_invalid_all_hidden_recovery(self):
        o,v=self.make()
        o._hidden_columns={'map.device_display','map.owner','map.flags'}
        v.refresh_column_visibility()
        self.assertFalse(v.map_table.isColumnHidden(0))
        self.assertTrue(v.map_table.isColumnHidden(1))
        self.assertTrue(v.map_table.isColumnHidden(2))

    def test_rightmost_visible_stretches(self):
        o,v=self.make()
        v.refresh_column_visibility()
        self.assertEqual(v.map_table.header.resize[2],'stretch')
        v._set_column_visible('map',2,False)
        self.assertEqual(v.map_table.header.resize[1],'stretch')
        self.assertFalse(v.map_table.header.stretch_last)

    def test_standalone_saved_list(self):
        o,v=self.make();v._set_column_visible('allocation',1,False)
        persisted=o.settings.value('columns/hidden')
        o2,v2=self.make();o2._hidden_columns=set(persisted)
        v2.refresh_column_visibility()
        self.assertTrue(v2.allocation_table.isColumnHidden(1))

    def test_visibility_restored_on_refresh(self):
        o,v=self.make();v._set_column_visible('allocation',1,False)
        v.allocation_table=FakeTable(3)
        v.refresh_column_visibility()
        self.assertTrue(v.allocation_table.isColumnHidden(1))

    def test_callback_unhide(self):
        o,v=self.make();calls=[];o._host_column_callback=calls.append
        v._set_column_visible('map',1,False)
        v._set_column_visible('map',1,True)
        self.assertEqual(calls[-1],[])

    def test_filter_uses_all_columns(self):
        # Existing search's col loop is over columnCount() and not visible columns.
        src=(BASE/'filesystem_dialog.py').read_text()
        self.assertIn('for col in range(table.columnCount())',src)


if __name__ == '__main__':
    unittest.main()
