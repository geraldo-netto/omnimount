"""The `cuemount` command."""

import argparse
import os
import shutil
import subprocess
import sys

from . import mounting
from .api import BLOCK, ImageError
from .images import image_key, open_image


def open_folder(path):
    opener = shutil.which('xdg-open')
    if opener:
        subprocess.Popen([opener, path], stdin=subprocess.DEVNULL,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         start_new_session=True)


def cmd_mount(args):
    image = open_image(args.image, args.track)

    existing = mounting.live_mount(image.key)
    if existing:
        image.source.close()
        print(existing)
        if args.open:
            open_folder(existing)
        return 0

    if args.mountpoint:
        mountpoint, created_root = os.path.realpath(args.mountpoint), None
        if not os.path.isdir(mountpoint):
            raise ImageError('mount point is not a directory: %s' % args.mountpoint)
    else:
        mountpoint, created_root = mounting.pick_mountpoint(image.key)

    if args.foreground:
        return mounting.run_mount(image, mountpoint, created_root)

    mounting.run_mount_detached(image, mountpoint, created_root)
    print(mountpoint)
    if args.open:
        open_folder(mountpoint)
    return 0


def cmd_unmount(args):
    mounts = mounting.mounted_images()
    target = os.path.realpath(args.target)
    mountpoint = mounts.get(image_key(args.target))
    if mountpoint is None and target in mounts.values():
        mountpoint = target
    if mountpoint is None:
        raise ImageError('%s is not mounted by cuemount' % args.target)
    mounting.unmount(mountpoint, args.lazy)
    return 0


def cmd_list(args):
    for key, mountpoint in mounting.mounted_images().items():
        print('%s\t%s' % (key, mountpoint))
    return 0


def cmd_info(args):
    image = open_image(args.image, args.track)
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
    print('mounted at:  %s' % (mounting.mounted_images().get(image.key) or '(not mounted)'))
    image.source.close()
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog='cuemount',
        description='Mount CUE/BIN (raw CD-ROM) images read-only without converting them.')
    sub = parser.add_subparsers(dest='command', metavar='COMMAND', required=True)

    p = sub.add_parser('mount', help='mount an image')
    p.add_argument('image', help='.cue sheet, or a .bin/.img/.iso image')
    p.add_argument('mountpoint', nargs='?',
                   help='existing empty directory (default: ~/Discs/<image name>)')
    p.add_argument('-t', '--track', type=int, help='data track to mount (default: the first)')
    p.add_argument('-f', '--foreground', action='store_true',
                   help='stay attached to the terminal until unmounted')
    p.add_argument('--open', action='store_true', help='open the file manager on the result')
    p.set_defaults(func=cmd_mount)

    p = sub.add_parser('unmount', aliases=['umount'], help='unmount an image')
    p.add_argument('target', help='the image or its mount point')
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
    try:
        return args.func(args)
    except (ImageError, OSError) as e:
        print('cuemount: %s' % e, file=sys.stderr)
        return 1


if __name__ == '__main__':
    sys.exit(main())
