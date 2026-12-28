#!/bin/sh
# Copyright (C) 2026 Geraldo Netto
# SPDX-License-Identifier: GPL-2.0-or-later
#
# Install (or with --uninstall, remove) cuemount and its Nemo extension for the
# current user.  Nemo only loads extensions at startup: run `nemo -q` afterwards
# and open a new file manager window.
#
# The cuemount package in src/ is packed into one executable file (a Python
# zipapp), so the installed copy does not depend on this source tree.
set -eu

here=$(cd "$(dirname "$0")" && pwd)
bin_dir="$HOME/.local/bin"
ext_dir="${XDG_DATA_HOME:-$HOME/.local/share}/nemo-python/extensions"

if [ "${1:-}" = "--uninstall" ]; then
    rm -f "$bin_dir/cuemount" "$ext_dir/nemo-cuemount.py"
    echo "Removed. Restart Nemo with: nemo -q"
    exit 0
fi

command -v fusermount3 >/dev/null 2>&1 || command -v fusermount >/dev/null 2>&1 ||
    echo "warning: fusermount3 not found; install it with: sudo apt install fuse3" >&2
ls /usr/lib/*/nemo/extensions-3.0/libnemo-python.so >/dev/null 2>&1 ||
    echo "warning: Nemo's Python support is missing; install it with: sudo apt install python-nemo" >&2

mkdir -p "$bin_dir" "$ext_dir"

build=$(mktemp -d)
trap 'rm -rf "$build"' EXIT
cp -r "$here/src/cuemount" "$build/cuemount"
find "$build" -name __pycache__ -prune -exec rm -rf {} +
# Our own entry point: the one zipapp generates would drop the exit status.
printf 'import sys\nfrom cuemount.cli import main\nsys.exit(main())\n' > "$build/__main__.py"
# Python keeps no compiled copy of what it loads from a zip and would compile
# everything again on every run, so the compiled files go in beside the
# sources.  Another Python version ignores them and uses the sources.
python3 -m compileall -q -b "$build" >/dev/null || true
python3 -m zipapp "$build" -p '/usr/bin/env python3' -o "$bin_dir/.cuemount.new"
mv -f "$bin_dir/.cuemount.new" "$bin_dir/cuemount"     # replace in one step

install -m 644 "$here/nemo-cuemount.py" "$ext_dir/nemo-cuemount.py"

echo "Installed:"
echo "  $bin_dir/cuemount"
echo "  $ext_dir/nemo-cuemount.py"
echo "Restart Nemo to load the extension: nemo -q"
