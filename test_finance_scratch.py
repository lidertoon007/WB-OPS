import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from app.services import finance_worker as worker


class FinanceScratchTest(unittest.TestCase):
    def test_disk_scratch_is_inherited_and_cleaned_on_success_and_failure(self):
        for exit_code in (0, 1):
            with self.subTest(exit_code=exit_code), tempfile.TemporaryDirectory() as root:
                project = Path(root) / "opiu"
                project.mkdir()
                marker = Path(root) / "scratch-path"
                # Real child and grandchild tempfile resolution, including SQLite
                # growth beyond the production container's 64 MiB /tmp budget.
                script = '''import os, pathlib, sqlite3, subprocess, sys, tempfile
p = pathlib.Path(tempfile.gettempdir())
assert all(os.environ[k] == str(p) for k in ('TMPDIR', 'TMP', 'TEMP'))
pathlib.Path(sys.argv[1]).write_text(str(p))
subprocess.run([sys.executable, '-c', 'import tempfile,sys; assert tempfile.gettempdir()==sys.argv[1]', str(p)], check=True)
db = sqlite3.connect(str(p / 'rows.sqlite'))
db.execute('create table rows(payload blob)')
db.execute('insert into rows values(zeroblob(65*1024*1024))')
db.commit()
db.close()
sys.exit(int(sys.argv[2]))
'''
                (project / "build.py").write_text(script, encoding="utf-8")
                with patch.object(worker, "check_resources", return_value=768), \
                        patch.object(worker, "lower_priority"), \
                        patch.object(worker, "stop_tree"), \
                        patch.object(worker, "publish") as publish:
                    result = worker.run(project, ["build.py", str(marker), str(exit_code)], worker.Limits())
                self.assertEqual(result, 0 if exit_code == 0 else 70)
                scratch = Path(marker.read_text())
                self.assertEqual(scratch.parent.parent, project.resolve())
                self.assertFalse(scratch.parent.exists())
                self.assertEqual(publish.call_count, 1 if exit_code == 0 else 0)
                self.assertEqual(list(project.iterdir()), [project / "build.py"])


if __name__ == "__main__":
    unittest.main()
