# Copyright (C) 2026 Geraldo Netto
# SPDX-License-Identifier: GPL-2.0-or-later

"""Opening an image: picks the container format, the track and the filesystem."""

import os

from . import containers, filesystems
from .api import BLOCK, ImageError


class OpenedImage:
    def __init__(self, key, names, track, source, volume):
        self.key = key              # canonical path identifying the image
        self.name = names[0]        # what a mount of it is listed under: see mount_name()
        self.names = names          # and what it may be, if mounted by another index
        self.track = track          # the Track that was opened
        self.source = source        # its BlockSource
        self.volume = volume        # the Volume found on it


def image_keys(path):
    """The canonical path of the image that the file at `path` belongs to, and
    those of any others that describe the same disc."""
    key = containers.identify(path)[1]
    return [key] + containers.same_images(key)


def mount_name(key, track_number=None):
    """What a mount of an image is listed under: the image's canonical path,
    followed by the track when that is not the one mounted by default, so
    that two tracks of one image can be mounted side by side."""
    return key if track_number is None else '%s (track %d)' % (key, track_number)


def find_mounted(names, mounts):
    """Where the first of `names` that is in `mounts` (name -> mount point) is
    mounted, or None."""
    return next((mounts[name] for name in names if name in mounts), None)


def track_mounts(key, mounts):
    """The mount points in `mounts` (name -> mount point) where tracks of the
    image other than the default one are mounted."""
    return [mountpoint for name, mountpoint in mounts.items()
            if name.startswith(key + ' (track ') and name.endswith(')')]


def candidates(container, number=None):
    """The data tracks to try in turn: the one asked for, or else those the
    container would have mounted."""
    if number is not None:
        chosen = [t for t in container.tracks if t.number == number]
        if not chosen:
            raise ImageError('the image has no track %d' % number)
        if not chosen[0].is_data:
            raise ImageError('track %d is %s, not a data track' % (number, chosen[0].kind))
        return chosen[:1]
    main = container.main_tracks()
    if not main:
        raise ImageError('the image has no data track (audio only?)')
    return main


def _open_volume(container, track):
    """(BlockSource, Volume) of a track.  Raises ImageError."""
    source = container.open_track(track)
    try:
        volume = filesystems.open_volume(source, track)
        if volume is None:
            try:                    # because the track cannot be read at all?
                source.read(16 * BLOCK, BLOCK)
            except OSError as e:
                raise ImageError('cannot read %s: %s'
                                 % (os.path.basename(track.file), e.strerror or e))
            known = ', '.join(f.name for f in filesystems.FORMATS)
            raise ImageError('no filesystem found in %s (track %d, %s); supported: %s'
                             % (os.path.basename(track.file), track.number, track.kind, known))
    except BaseException:
        source.close()
        raise
    return source, volume


def open_image(path, track_number=None):
    """Open the image at `path` down to its filesystem.  Raises ImageError."""
    with containers.remembering():
        fmt, key = containers.identify(path)
        if not os.path.isfile(key):
            raise ImageError(('not a file: %s' if os.path.exists(key) else 'no such file: %s')
                             % path)
        container = fmt.open(key)
        keys = [key] + containers.same_images(key)
    tracks = candidates(container, track_number)
    usual = track_number is None or tracks[0] == candidates(container)[0]
    refusal = None
    for track in tracks:
        try:
            source, volume = _open_volume(container, track)
            break
        except ImageError as e:
            refusal = refusal or e
    else:
        raise refusal
    names = [mount_name(each, None if usual else track.number) for each in keys]
    return OpenedImage(key, names, track, source, volume)
