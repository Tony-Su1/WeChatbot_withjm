import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


@unittest.skipUnless(os.name == "nt", "Run.bat is Windows-only")
class StartupBatchTests(unittest.TestCase):
    def test_all_called_labels_exist(self):
        source = (ROOT / "Run.bat").read_text(encoding="ascii")
        labels = set(re.findall(r"(?im)^:([a-z0-9_]+)\s*$", source))
        references = set(
            re.findall(r"(?im)\b(?:call|goto)\s+:([a-z0-9_]+)\b", source)
        )
        self.assertEqual(sorted(references - labels), [])

    def test_prepare_only_flow_parses_in_cmd(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            sitecustomize = Path(temp_dir) / "sitecustomize.py"
            sitecustomize.write_text(
                "import sys, types\n"
                "names = 'flask flask_cors comtypes PIL typing_extensions "
                "win32api win32clipboard win32con win32gui win32process openai "
                "werkzeug psutil filelock requests bs4 lxml docx fitz "
                "pypdf openpyxl rapidocr_onnxruntime'.split()\n"
                "for name in names:\n"
                "    sys.modules.setdefault(name, types.ModuleType(name))\n"
                "client = types.ModuleType('comtypes.client')\n"
                "client.GetModule = lambda name: object()\n"
                "sys.modules['comtypes.client'] = client\n",
                encoding="ascii",
            )
            env = os.environ.copy()
            system_root = env.get("SystemRoot", r"C:\Windows")
            env["PATH"] = os.pathsep.join(
                (str(Path(sys.executable).parent), str(Path(system_root) / "System32"))
            )
            env["PYTHONPATH"] = temp_dir
            env["WECHATBOT_PREPARE_ONLY"] = "1"
            result = subprocess.run(
                [str(Path(system_root) / "System32" / "cmd.exe"), "/d", "/c", "call Run.bat"],
                cwd=ROOT,
                env=env,
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                errors="replace",
                timeout=30,
            )

        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertIn("[OK] Startup preparation check completed.", result.stdout)
        self.assertNotIn("[FAILED]", result.stdout)

    def test_standard_python_install_paths_are_supported(self):
        for filename in ("Run.bat", "TestNativeWechat.bat"):
            source = (ROOT / filename).read_text(encoding="ascii")
            self.assertIn(r"%LocalAppData%\Programs\Python\Python312\python.exe", source)
            self.assertIn(r"%ProgramFiles%\Python39\python.exe", source)


if __name__ == "__main__":
    unittest.main()
