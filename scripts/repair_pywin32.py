# -*- coding: utf-8 -*-
"""Repair/check pywin32 for the repository-owned WeChat controller.

This script intentionally prints ASCII-only messages because it is called from
Run.bat on older Windows consoles.
"""

import argparse
import subprocess
import sys
import sysconfig
from pathlib import Path


def check_win32ui():
    try:
        import win32gui  # noqa: F401
        import win32ui  # noqa: F401
        return True, "ok"
    except Exception as exc:
        return False, str(exc)


def run_cmd(cmd):
    return subprocess.run(
        cmd,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        errors="replace",
    )


def print_output(label, result, quiet=False):
    if quiet:
        return
    print(f"[pywin32] {label}: exit={result.returncode}")
    output = (result.stdout or "").strip()
    if output:
        print(output[-2000:])


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--quiet", action="store_true")
    args = parser.parse_args()

    ok, error = check_win32ui()
    if ok:
        if not args.quiet:
            print("[pywin32] win32ui import ok")
        return 0

    root_dir = Path(__file__).resolve().parents[1]
    libs_dir = root_dir / "libs"
    tag = f"cp{sys.version_info.major}{sys.version_info.minor}"
    wheel_candidates = sorted(libs_dir.glob(f"pywin32-*-{tag}-*.whl"))

    if not args.quiet:
        print(f"[pywin32] win32ui import failed: {error}")
        print(f"[pywin32] python: {sys.executable}")
        print(f"[pywin32] version: {sys.version.split()[0]}")

    if wheel_candidates:
        wheel = str(wheel_candidates[-1])
        result = run_cmd([sys.executable, "-m", "pip", "install", wheel, "--force-reinstall"])
        print_output(f"install local wheel {Path(wheel).name}", result, args.quiet)
    else:
        result = run_cmd([sys.executable, "-m", "pip", "install", "--upgrade", "--force-reinstall", "pywin32"])
        print_output("force reinstall pywin32 from pip", result, args.quiet)

    postinstall_results = []
    result = run_cmd([sys.executable, "-m", "pywin32_postinstall", "-install"])
    postinstall_results.append(("module postinstall", result))

    scripts_path = sysconfig.get_path("scripts")
    if scripts_path:
        postinstall_path = Path(scripts_path) / "pywin32_postinstall.py"
        if postinstall_path.exists():
            result = run_cmd([sys.executable, str(postinstall_path), "-install"])
            postinstall_results.append(("scripts postinstall", result))

    for label, result in postinstall_results:
        print_output(label, result, args.quiet)

    ok, error = check_win32ui()
    if ok:
        if not args.quiet:
            print("[pywin32] repair succeeded")
        return 0

    print("[pywin32] repair failed")
    print(f"[pywin32] final error: {error}")
    print("[pywin32] Please install Microsoft Visual C++ 2015-2022 Redistributable x64,")
    print("[pywin32] then run: python scripts\\repair_pywin32.py")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
