#!/usr/bin/env python3
"""Shim for the Daedalus CLI.

Daedalus is an installed tool (`daedalus` on PATH). This file forwards to it, so instructions and agents
that run `python .daedalus/scripts/daedalus.py ...` keep working. Install the CLI with:

    uv tool install --editable <path to the Daedalus repo>/cli
"""
import shutil
import subprocess
import sys
import time

exe = shutil.which("daedalus")
if not exe:
    sys.exit("The Daedalus CLI isn't installed. Install it with:\n"
             "  uv tool install --editable <path to the Daedalus repo>/cli\n"
             "then run `daedalus` from anywhere inside this repo.")
start = time.time()
code = subprocess.call([exe, *sys.argv[1:]])
if code != 0 and time.time() - start < 1.0:
    # A packaged (Microsoft Store / Python install manager) Python can't start uv's launcher.
    print("If you saw 'uv trampoline failed', run `daedalus` directly from your shell instead of through python.",
          file=sys.stderr)
sys.exit(code)
