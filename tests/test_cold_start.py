"""The whole path in a fresh process: open the workbench, accept a merge with the keyboard, run the result."""

import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

from test_merge import CARRIED, CONFLICT_SET, changed_lines, pricing, run_label, run_receipt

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

    def open_workbench(self, *arguments):
        """Start the workbench and put the pointer over its window, so keys reach it."""
        command = [sys.executable, "-m", "workbench", *arguments, "--out", str(self.out)]
        workbench = self.start(command, cwd=ROOT, env=self.env, stderr=subprocess.DEVNULL)
        window = self.xdotool("search", "--sync", "--onlyvisible", "--name", "^Merge workbench$").split()[0]
        geometry = dict(line.split("=") for line in self.xdotool("getwindowgeometry", "--shell", window).split())
        time.sleep(0.5)
        self.assertIsNone(workbench.poll())
        self.assertFalse(self.out.exists())
        self.xdotool("mousemove", str(int(geometry["WIDTH"]) // 2), str(int(geometry["HEIGHT"]) // 2))
        return workbench

    def wait_for(self, path):
        deadline = time.monotonic() + 10
        while not path.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        time.sleep(0.2)

    def test_default_merge_is_accepted_with_nothing_touched_first(self):
        self.open_workbench()

        # One action: Alt+A, the Accept merge button's own shortcut. It only works if the button
        # is live from the start, which it is only when no flag is waiting.
        self.xdotool("key", "alt+a")
        self.wait_for(self.out / "receipt.py")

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

    def test_conflict_set_is_accepted_only_after_both_conflicts_are_decided(self):
        workbench = self.open_workbench("--fixtures", str(FIXTURES / "conflict"))

        # Accept merge is off while a conflict is undecided, so its shortcut does nothing:
        # not at the start, and not after Alt+C has taken the candidate for the first of the two.
        for key in ("alt+a", "alt+c", "alt+a"):
            self.xdotool("key", key)
        time.sleep(0.7)
        self.assertIsNone(workbench.poll())
        self.assertFalse(self.out.exists())

        # Alt+R is now Take right on the second conflict; nothing else has to be touched.
        self.xdotool("key", "alt+r")
        self.xdotool("key", "alt+a")
        self.wait_for(self.out / "receipt.py")
        self.assertEqual(sorted(path.name for path in self.out.iterdir()), ["pricing.py", "receipt.py"])
        self.assertEqual((self.out / "pricing.py").read_text(), pricing("candidate", "right"))
        before, after = (CONFLICT_SET / "receipt.py").read_text(), (self.out / "receipt.py").read_text()
        self.assertEqual(changed_lines(before, after), CARRIED)
        self.assertEqual(run_receipt(self.out), (0, "3.11", ""))
        self.assertEqual(run_label(self.out), (0, "USD 1", ""))


if __name__ == "__main__":
    unittest.main()
