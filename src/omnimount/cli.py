# Copyright (C) 2026 Geraldo Netto
# SPDX-License-Identifier: GPL-2.0-or-later

"""The `omnimount` command."""

import argparse
import codecs
import io
import os
import shutil
import subprocess
import sys

from . import mounting, mountpoints, mounts
from .api import BLOCK, ImageError
from .images import image_key, open_image, track_mounts


def _any_character(error):
    """What to print for a character the terminal's encoding does not have: the
    byte it stands for when it comes from a file name that is not valid text,
    else a question mark."""
    if not isinstance(error, UnicodeEncodeError):
        raise error
    code = ord(error.object[error.start])
    return (bytes([code - 0xdc00]) if 0xdc80 <= code <= 0xdcff else '?'), error.start + 1


def print_any_name():
    """Let print() take every file name, and give it as the bytes it consists of."""
    out = sys.stdout
    if isinstance(out, io.TextIOWrapper):       # neither closed nor replaced by a caller
        codecs.register_error('omnimount', _any_character)
        encoding, line_buffering = out.encoding, out.line_buffering
        sys.stdout = io.TextIOWrapper(out.detach(), encoding, 'omnimount',
                                      line_buffering=line_buffering)


def open_folder(path):
    opener = shutil.which('xdg-open')
    if opener:
        # Through a shell that does not wait for it: the opener is then nobody's
        # child, and no zombie is left to an omnimount that stays in the foreground.
        subprocess.call(['/bin/sh', '-c', '"$0" "$1" &', opener, path],
                        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL, start_new_session=True)


def cmd_mount(args):
    strays = mounting.inherited_descriptors()
    image = open_image(args.image, args.track)
    lock = mountpoints.Lock()      # until it is mounted, so that no two pick the same place
    try:
        stuck = mountpoints.sweep()
        existing = mounts.mounted_images().get(image.name)
        if existing:
            image.source.close()
            if existing in stuck:
                raise ImageError('%s is mounted at %s but does not answer; detach it with: '
                                 'omnimount unmount -z %s' % (args.image, existing, args.image))
            if args.mountpoint and os.path.realpath(args.mountpoint) != existing:
                raise ImageError('%s is already mounted at %s' % (args.image, existing))
            mountpoint = existing
        else:
            if args.mountpoint:
                mountpoint, created_root = os.path.realpath(args.mountpoint), None
                if not os.path.isdir(mountpoint):
                    raise ImageError('mount point is not a directory: %s' % args.mountpoint)
                if os.listdir(mountpoint):
                    raise ImageError('mount point is not empty: %s' % args.mountpoint)
            else:
                mountpoint, created_root = mountpoints.pick_mountpoint(
                    image.key, image.name[len(image.key):])
            unused = strays + lock.descriptors()
            if args.foreground:
                def mounted(error):
                    lock.release()
                    if error:
                        print('omnimount: ' + error, file=sys.stderr, flush=True)
                    else:
                        print(mountpoint, flush=True)
                        if args.open:
                            open_folder(mountpoint)

                return mounting.run_mount(image, image.name, mountpoint, created_root,
                                          mounted, unused)
            mounting.run_mount_detached(image, image.name, mountpoint, created_root, unused)
    finally:
        lock.release()

    print(mountpoint)
    if args.open:
        open_folder(mountpoint)
    return 0


def find_mount(target):
    """The mount point that `target`, an image or a mount point, stands for."""
    images = mounts.mounted_images()
    # A mount point is recognised by its name alone: looking at it would wait
    # for its server, and one that no longer answers is what -z is there for.
    folder, name = os.path.split(target.rstrip(os.sep))
    place = os.path.join(os.path.realpath(folder), name)
    if place in images.values():
        return place
    key = image_key(target)
    mountpoint = images.get(key)
    if mountpoint is None and os.path.realpath(target) in images.values():
        mountpoint = os.path.realpath(target)
    if mountpoint is None:                  # only another track of it is mounted?
        others = track_mounts(key, images)
        if len(others) > 1:
            raise ImageError('several tracks of %s are mounted; name the mount point: %s'
                             % (target, ', '.join(others)))
        mountpoint = others[0] if others else None
    if mountpoint is None:
        raise ImageError('%s is not mounted by omnimount' % target)
    return mountpoint


def cmd_unmount(args):
    mounts.unmount(find_mount(args.target), args.lazy)
    with mountpoints.Lock():       # its guardian removes the mount point, if it is still there
        mountpoints.sweep()
    return 0


def cmd_list(args):
    # image, mount point and, only when something is wrong with it, what
    notes = {'dead': '\tdead: its server is gone, unmount it',
             'stuck': '\tnot answering'}
    for name, mountpoint in mounts.mounted_images().items():
        print('%s\t%s%s' % (name, mountpoint, notes.get(mounts.probe(mountpoint), '')))
    return 0


def cmd_info(args):
    image = open_image(args.image, args.track)
    image.source.close()        # everything shown below was read on opening
    track, volume = image.track, image.volume
    print('image:       %s' % image.key)
    if track.file != image.key:
        print('data file:   %s' % track.file)
    print('layout:      track %d, %s (%s)' % (track.number, track.kind, image.source.layout))
    print('filesystem:  %s' % volume.filesystem)
    print('volume:      %s' % (volume.label or '(unnamed)'))
    if volume.system_id:
        print('system:      %s' % volume.system_id)
    print('size:        %d blocks (%.1f MiB)'
          % (volume.block_count, volume.block_count * BLOCK / 2 ** 20))
    print('names from:  %s' % volume.naming)
    print('mounted at:  %s' % (mounts.mounted_images().get(image.name) or '(not mounted)'))
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog='omnimount',
        description='Mount disc images (CUE/BIN, CloneCD, Alcohol 120%, GD-ROM, cdrdao, Nero, '
                    'CHD, CSO and bare raw images) read-only, without converting them.')
    sub = parser.add_subparsers(dest='command', metavar='COMMAND')
    sub.required = True         # as an argument, add_subparsers() only takes it from 3.7

    p = sub.add_parser('mount', help='mount an image')
    p.add_argument('image', help='the index of an image (.cue, .ccd, .mds, .gdi, .toc), one of '
                                 'its data files, or a .nrg/.chd/.cso/.bin/.img/.iso image')
    p.add_argument('mountpoint', nargs='?',
                   help='existing empty directory (default: ~/Discs/<image name>)')
    p.add_argument('-t', '--track', type=int,
                   help="data track to mount (default: the first, or a GD-ROM's game area)")
    p.add_argument('-f', '--foreground', action='store_true',
                   help='stay attached to the terminal until unmounted')
    p.add_argument('--open', action='store_true', help='open the file manager on the result')
    p.set_defaults(func=cmd_mount)

    p = sub.add_parser('unmount', aliases=['umount'], help='unmount an image')
    p.add_argument('target', help='the image, one of its files, or its mount point')
    p.add_argument('-z', '--lazy', action='store_true',
                   help='detach now even if files are still open')
    p.set_defaults(func=cmd_unmount)

    p = sub.add_parser('list', help='list mounted images')
    p.set_defaults(func=cmd_list)

    p = sub.add_parser('info', help='describe an image')
    p.add_argument('image')
    p.add_argument('-t', '--track', type=int)
    p.set_defaults(func=cmd_info)

    args = parser.parse_args(argv)
    print_any_name()
    try:
        return args.func(args)
    except (ImageError, OSError) as e:
        print('omnimount: %s' % e, file=sys.stderr)
        return 1


if __name__ == '__main__':
    sys.exit(main())
