"""A bare image file with no index beside it (.bin, .img, .iso, .mdf ...).

Treated as a single data track starting at the beginning of the file, with the
sector size worked out from the contents.
"""

import os

from ..api import Container, ContainerFormat, ImageError, Track
from .sectors import SectorFileSource, detect_layout, open_readonly


class RawImage(Container):

    def __init__(self, path, sector_size, data_offset):
        self.path = path
        self.sector_size, self.data_offset = sector_size, data_offset
        self.tracks = [Track(number=1, kind='raw image', is_data=True, file=path, address=0)]

    def open_track(self, track):
        return SectorFileSource(open_readonly(self.path), 0, self.sector_size, self.data_offset)


class RawImageFormat(ContainerFormat):
    """The fallback: claims any file, and finds out on opening whether it is one."""

    name = 'raw image'

    def claim(self, path):
        return path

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
        return RawImage(path, *layout)
