"""The whole path in a fresh process: open the workbench, accept the default merge, run the result."""

import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

from workbench.__main__ import FIXTURES, ROOT

NEEDED = ("git", "Xvfb", "xdotool")
MISSING = [tool for tool in NEEDED if shutil.which(tool) is None]


@unittest.skipIf(MISSING, f"needs {', '.join(MISSING)} to drive a real window on a display of its own")
class ColdStart(unittest.TestCase):
    def start(self, command, **kwargs):
        process = subprocess.Popen(command, **kwargs)

        def stop():
            process.terminate()
            try:
                process.communicate(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.communicate()

        self.addCleanup(stop)
        return process

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.out = Path(self.tmp.name, "accepted")

        # A display of its own, so nothing here touches a desktop or another test's windows.
        read, write = os.pipe()
        self.addCleanup(os.close, read)
        command = ["Xvfb", "-displayfd", str(write), "-screen", "0", "1600x900x24", "-nolisten", "tcp"]
        self.start(command, pass_fds=[write], stderr=subprocess.DEVNULL)
        os.close(write)
        number = b""
        while not number.endswith(b"\n"):
            chunk = os.read(read, 16)
            self.assertTrue(chunk, "Xvfb did not start")
            number += chunk
        self.env = {**os.environ, "DISPLAY": f":{number.decode().strip()}"}
        self.env.pop("WAYLAND_DISPLAY", None)

    def xdotool(self, *arguments):
        return subprocess.run(
            ["xdotool", *arguments], env=self.env, capture_output=True, text=True, timeout=20, check=True
        ).stdout

    def test_default_merge_is_accepted_with_nothing_touched_first(self):
        command = [sys.executable, "-m", "workbench", "--out", str(self.out)]
        workbench = self.start(command, cwd=ROOT, env=self.env, stderr=subprocess.DEVNULL)
        window = self.xdotool("search", "--sync", "--onlyvisible", "--name", "^Merge workbench$").split()[0]
        geometry = dict(line.split("=") for line in self.xdotool("getwindowgeometry", "--shell", window).split())
        time.sleep(0.5)
        self.assertIsNone(workbench.poll())
        self.assertFalse(self.out.exists())

        # One action: Alt+A, the Accept merge button's own shortcut, with the pointer over the
        # window so the key reaches it. It only works if the button is live from the start,
        # which it is only when no flag is waiting.
        self.xdotool("mousemove", str(int(geometry["WIDTH"]) // 2), str(int(geometry["HEIGHT"]) // 2))
        self.xdotool("key", "alt+a")
        deadline = time.monotonic() + 10
        while not (self.out / "receipt.py").exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        time.sleep(0.2)

        self.assertEqual(sorted(path.name for path in self.out.iterdir()), ["pricing.py", "receipt.py"])
        pricing = (self.out / "pricing.py").read_text().splitlines()
        self.assertIn("def subtotal(prices):", pricing)
        self.assertIn('    return value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)', pricing)
        self.assertNotIn("def total(prices):", pricing)

        before = (FIXTURES / "receipt.py").read_text().splitlines()
        after = (self.out / "receipt.py").read_text().splitlines()
        self.assertEqual(
            [(old, new) for old, new in zip(before, after) if old != new],
            [
                ("from pricing import total", "from pricing import subtotal"),
                ("    return total(prices)", "    return subtotal(prices)"),
            ],
        )
        self.assertEqual(len(before), len(after))
        for untouched in (
            "def tally(prices):",
            '    total = Decimal("0")',
            "        total += price",
            "    require_charge(summary.count, total=summary.total)",
        ):
            self.assertIn(untouched, after)

        receipt = subprocess.run(
            [sys.executable, "receipt.py"], cwd=self.out, capture_output=True, text=True, timeout=20
        )
        self.assertEqual((receipt.returncode, receipt.stdout, receipt.stderr), (0, "3.51\n", ""))


if __name__ == "__main__":
    unittest.main()
