"""One-time normalized cache bootstrap. Run only inside finance_worker staging."""
import importlib.util
import sys
import tempfile
from argparse import Namespace
from pathlib import Path

root = Path.cwd()
spec = importlib.util.spec_from_file_location('opiu_bootstrap', root / 'opiu_all.py')
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)
args = Namespace(from_cache=True, cache_for='', cabinet=None, fill_missing=False,
                 grain='month', only='wb,ym')
configured = [mp for mp in m.MARKETPLACES if mp['key'] in ('wb', 'ym')
              and (root / mp['config']).exists() and m.enabled_accounts(mp)]
with tempfile.TemporaryDirectory() as tmp:
    for mp in configured:
        data, note, errors = m.run_marketplace(mp, args, tmp)
        if not data or not data.get('cabinets'):
            raise RuntimeError(mp['name'] + ': no cached data; report unchanged')
m.load_daily_dumps(args, '2026-01-01')
for mp in configured:
    m.read_snapshot(mp, 'month')
    m.read_snapshot(mp, 'day')
print('Normalized snapshots prepared; report unchanged', flush=True)
