# Copyright (C) 2026 Geraldo Netto
# SPDX-License-Identifier: GPL-2.0-or-later

"""A bare image file with no index beside it (.bin, .img, .iso, .mdf ...).

Treated as a single data track starting at the beginning of the file, with the
sector size worked out from the contents.
"""

import os

from ..api import ContainerFormat, ImageError
from .sectorimage import SectorContainer
from .sectors import SYNC, SectorTrack, detect_layout, open_readonly


class RawImageFormat(ContainerFormat):
    """Claims files that begin with a raw sector.  It is also the format of last
    resort: any file nobody claims is tried as a bare image when opened."""

    name = 'raw image'
    suffixes = ('.bin', '.img', '.iso', '.mdf', '.raw')

    def claim(self, path):
        try:
            with open(path, 'rb') as f:
                return path if f.read(12) == SYNC else None
        except OSError:
            return None

    def open(self, path):
        fd = open_readonly(path)
        try:
            layout = detect_layout(fd)
        except OSError as e:
            raise ImageError('cannot read %s: %s' % (path, e.strerror))
        finally:
            os.close(fd)
        if layout is None:
            raise ImageError('%s does not look like a CD image '
                             '(no raw sector sync and no ISO 9660 signature)'
                             % os.path.basename(path))
        sector_size, data_offset = layout
        return SectorContainer(path, [SectorTrack(
            number=1, kind='raw image', is_data=True, file=path, address=0,
            sector_size=sector_size, data_offset=data_offset, offset=0, blocks=None,
            session=1)])
