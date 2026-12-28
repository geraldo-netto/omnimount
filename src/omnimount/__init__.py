# Copyright (C) 2026 Geraldo Netto
# SPDX-License-Identifier: GPL-2.0-or-later

"""omnimount - mount disc images read-only, without converting them.

A raw CD image stores 2352 bytes per sector (sync + header + 2048 bytes of user
data + error correction), so the kernel cannot loop-mount it the way it mounts a
plain .iso.  omnimount reads the filesystem straight out of the raw sectors and
serves it through FUSE.  It understands cue sheets, CloneCD, Alcohol 120%,
GD-ROM, cdrdao and Nero images, the compressed CHD and CSO, and bare image
files.

Needs Python 3.5 or later, with nothing beyond its standard library, and the
`fusermount3` helper (package "fuse3").  Only CHD images packed with Zstandard
need more: Python 3.14.

The layers and the contracts between them are described in omnimount.api.
"""
