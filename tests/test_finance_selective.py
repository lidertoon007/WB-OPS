import importlib.util
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

spec = importlib.util.spec_from_file_location('opiu_selective', Path(__file__).resolve().parent.parent / 'opiu/opiu_all.py')
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)

class SelectiveSnapshotTest(unittest.TestCase):
    def test_reuse_preserves_all_cabinets_without_running_loader(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(m, 'HERE', Path(folder)):
            mp = {'key':'wb', 'name':'Wildberries', 'script':'WB/build.py', 'config':'WB/accounts.json'}
            root=Path(folder)/'WB'; root.mkdir(); (root/'build.py').touch(); (root/'accounts.json').write_text('{"accounts":[{"name":"one"},{"name":"two"}]}')
            data={'marketplace':'Wildberries','months':['2026-01'], 'cabinets':{'one':{'x':1},'two':{'x':2}}}
            m.save_snapshot(mp,'month',data)
            args=SimpleNamespace(cache_for='wb',from_cache=False,grain='month')
            with patch.object(m,'run_script',side_effect=AssertionError('unselected loader called')):
                result,_,_=m.run_marketplace(mp,args,folder)
            self.assertEqual(result,data)
            # Changed source cache invalidates a previously normalized snapshot.
            (root/'cache').mkdir(); (root/'cache/data.json').write_text('{}')
            with self.assertRaisesRegex(ValueError,'Собрать из кэша'):
                m.read_snapshot(mp,'month')

    def test_missing_or_changed_period_cannot_replace_report(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(m,'HERE',Path(folder)):
            mp={'key':'ozon','name':'Ozon','script':'build.py','config':'accounts.json'}
            Path(folder,'accounts.json').write_text('{}')
            with self.assertRaises(ValueError): m.read_snapshot(mp,'month')
            data={'cabinets':{'oz':{}},'months':['2026-01']}
            m.save_snapshot(mp,'month',data)
            path=m._snapshot_path(mp,'month'); saved=json.loads(path.read_text()); saved['signature']['month']='2000-01';path.write_text(json.dumps(saved))
            with self.assertRaises(ValueError): m.read_snapshot(mp,'month')

if __name__=='__main__': unittest.main()

class MarketplaceScopeTest(unittest.TestCase):
    def test_explicit_ozon_ignores_stale_wb_cabinet(self):
        import ast
        from types import SimpleNamespace
        from unittest.mock import Mock
        source=Path(__file__).resolve().parent.parent.joinpath('app/main.py').read_text(encoding='utf-8')
        tree=ast.parse(source)
        fn=next(n for n in tree.body if isinstance(n,ast.AsyncFunctionDef) and n.name=='finance_update')
        fn.decorator_list=[]
        call=Mock(return_value={'status':'running'})
        ns={'Request':object,'configured_cabinets':lambda:[SimpleNamespace(id='wb1',name='WB shop',marketplace='wildberries')],
            'finance_project':lambda:Path('.'),'start_finance_report':call,'finance':SimpleNamespace(FinanceError=RuntimeError),
            'draft_store':SimpleNamespace(audit=Mock())}
        exec(compile(ast.Module(body=[fn],type_ignores=[]),'main.py','exec'),ns)
        class Request:
            async def body(self): return b'yes'
            async def json(self): return {'mode':'full','marketplace':'ozon','cabinet':'wb1'}
        with self.assertRaises(StopIteration):
            ns['finance_update'](Request()).send(None)
        self.assertEqual(call.call_args.args[-2:],('ozon',None))


class BootstrapTest(unittest.TestCase):
    def test_bootstrap_reads_only_wb_and_ym_cache_and_preserves_report(self):
        import os
        import shutil
        import subprocess
        import sys
        with tempfile.TemporaryDirectory() as folder:
            root=Path(folder)
            shutil.copy2(Path(__file__).resolve().parent.parent/'opiu/opiu_all.py',root/'opiu_all.py')
            report=root/'opiu_all_existing.xlsx'; report.write_bytes(b'previous report')
            for mp in m.MARKETPLACES:
                script=root/mp['script']; script.parent.mkdir()
                (root/mp['config']).write_text(json.dumps({'accounts':[{'name':'shop'}]}))
                script.write_text("import sys,json,pathlib\nassert '--from-cache' in sys.argv\nassert 'Ozon' not in str(pathlib.Path(__file__))\npathlib.Path(sys.argv[sys.argv.index('--dump')+1]).write_text(json.dumps({'marketplace':'stub','months':['2026-01'],'cabinets':{'shop':{'rows':[]}}}))\n")
            env=dict(os.environ,PYTHONIOENCODING='utf-8')
            result=subprocess.run([sys.executable,str(Path(__file__).resolve().parent.parent/'scripts/bootstrap_finance_snapshots.py')],cwd=root,env=env,capture_output=True,text=True,encoding='utf-8')
            self.assertEqual(result.returncode,0,result.stdout+result.stderr)
            self.assertEqual(report.read_bytes(),b'previous report')
            self.assertEqual({p.name for p in (root/'cache/normalized').glob('*.json')},{'wb_month.json','wb_day.json','ym_month.json','ym_day.json'})
