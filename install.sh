#!/bin/sh
# Copyright (C) 2026 Geraldo Netto
# SPDX-License-Identifier: GPL-2.0-or-later
#
# Install (or with --uninstall, remove) omnimount and its Nemo extension for the
# current user.  Nemo only loads extensions at startup: run `nemo -q` afterwards
# and open a new file manager window.
#
# The omnimount package in src/ is packed into one executable file (a Python
# zipapp), so the installed copy does not depend on this source tree.
set -eu

here=$(cd "$(dirname "$0")" && pwd)
bin_dir="$HOME/.local/bin"
ext_dir="${XDG_DATA_HOME:-$HOME/.local/share}/nemo-python/extensions"

# This was called nemo-cuemount before.  What an install under that name left
# goes, or Nemo would load both extensions and show the menu entry twice.  The
# command only when it is that one: a zip names the files packed into it.
remove_old_name() {
    rm -f "$ext_dir/nemo-cuemount.py"
    if grep -q 'cuemount/cli\.py' "$bin_dir/cuemount" 2>/dev/null; then
        rm -f "$bin_dir/cuemount"
    fi
}

if [ "${1:-}" = "--uninstall" ]; then
    rm -f "$bin_dir/omnimount" "$ext_dir/nemo-omnimount.py"
    remove_old_name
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
cp -r "$here/src/omnimount" "$build/omnimount"
find "$build" -name __pycache__ -prune -exec rm -rf {} +
# Our own entry point: the one zipapp generates would drop the exit status.
printf 'import sys\nfrom omnimount.cli import main\nsys.exit(main())\n' > "$build/__main__.py"
# Python keeps no compiled copy of what it loads from a zip and would compile
# everything again on every run, so the compiled files go in beside the
# sources.  Another Python version ignores them and uses the sources.
python3 -m compileall -q -b "$build" >/dev/null || true
python3 -m zipapp "$build" -p '/usr/bin/env python3' -o "$bin_dir/.omnimount.new"
mv -f "$bin_dir/.omnimount.new" "$bin_dir/omnimount"     # replace in one step

install -m 644 "$here/nemo-omnimount.py" "$ext_dir/nemo-omnimount.py"
remove_old_name

echo "Installed:"
echo "  $bin_dir/omnimount"
echo "  $ext_dir/nemo-omnimount.py"
echo "Restart Nemo to load the extension: nemo -q"
