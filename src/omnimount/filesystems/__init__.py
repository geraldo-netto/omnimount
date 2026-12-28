# Copyright (C) 2026 Geraldo Netto
# SPDX-License-Identifier: GPL-2.0-or-later

"""Filesystems.  To support a new one, implement omnimount.api.FilesystemFormat
in a module here and add it to FORMATS."""

from .highsierra import HighSierra
from .iso9660 import Iso9660

FORMATS = (Iso9660(), HighSierra())      # tried in this order


def open_volume(source, track):
    """Return the first Volume any filesystem recognises on `source`, or None."""
    for fmt in FORMATS:
        volume = fmt.open(source, track)
        if volume is not None:
            return volume
    return None
