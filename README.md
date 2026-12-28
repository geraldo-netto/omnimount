# OmniMount

Mount CD, DVD and GD-ROM disc images read-only, from the command line or from
the right-click menu of the Nemo file manager, without converting them first.

A raw disc image stores 2352 bytes per sector: 2048 bytes of data wrapped in
sync, header and error-correction bytes. The kernel cannot loop-mount that the
way it mounts a plain `.iso`, so the usual answer is to convert the image.
`omnimount` reads the filesystem straight out of the raw sectors and serves it
through FUSE instead. The image is never modified and no root access is needed.

## What it reads

| Image format | Files |
| --- | --- |
| Cue sheet | `.cue` with its `.bin` files |
| CloneCD | `.ccd` with `.img` |
| Alcohol 120% | `.mds` with `.mdf`, also when split into `.mdf`, `.md1` ... |
| Dreamcast GD-ROM | `.gdi` with its track files, or a Redump `.cue` with its `.bin` files |
| cdrdao | `.toc` with its data file |
| Nero | `.nrg` |
| MAME CHD, holding a CD, GD-ROM or DVD | `.chd` |
| CSO, a compressed ISO | `.cso` |
| Bare image, no index | `.bin`, `.img`, `.iso`, `.mdf`, `.raw` |

You can name either the index file or one of its data files; both mean the same
image. So do two indexes of the same data file, such as a `.cue` and a `.ccd`
beside one `.img`.

Inside the image it reads ISO 9660 with the Joliet and Rock Ridge extensions,
and High Sierra, the older format found on early CD-ROMs.

It does not read audio tracks or discs that carry only a UDF filesystem.
Nothing can be written to a mounted image. Files that were compressed when the
disc was made (zisofs) are shown as they are stored, still compressed. The rare
files recorded with gaps between their blocks (interleaved) are listed, but
reading them gives an input/output error.

Of the compressed formats it reads what the current tools write: CHD version 5
that does not depend on a parent image, and CSO version 1. An older CHD is
brought up to date with `chdman copy -i old.chd -o new.chd`. A CHD packed with
Zstandard needs Python 3.14 or later. Files of uncompressed sound inside a CHD
are packed as FLAC, which is decoded slowly, a few megabytes a second.

## Requirements

- Linux with FUSE
- Python 3.5 or later (3.14 for CHD images packed with Zstandard); only the
  standard library is used
- `fusermount3`, from the `fuse3` package
- For the Nemo menu: Nemo's Python support, the `python-nemo` package

On Linux Mint, Debian or Ubuntu:

    sudo apt install fuse3 python-nemo

## Install

    ./install.sh
    nemo -q

This installs for the current user only:

- `~/.local/bin/omnimount`, the command, packed into one file
- `~/.local/share/nemo-python/extensions/nemo-omnimount.py`, the Nemo extension

Nemo loads extensions only when it starts, which is what `nemo -q` is for: it
quits Nemo, and the next window you open has the new menu. Make sure
`~/.local/bin` is on your `PATH` if you want to type `omnimount` in a terminal.

Run `./install.sh` again to update. It also removes the files of nemo-cuemount,
the name this project had before, so that Nemo does not show the menu entry
twice. To remove both files:

    ./install.sh --uninstall

To try it without installing, run `./omnimount` from this folder.

## Use it from Nemo

Right-click a disc image and choose **Mount Disc Image**. The image is mounted
and its contents open in a new window. Right-click the same file again and
choose **Unmount Disc Image** when you are done.

The menu entry appears only where it is of use. It is absent from an audio-only
image, from a `.bin` that is not a disc image, and from a plain `.iso`, which
the desktop can usually mount by itself (`omnimount mount` accepts one all the
same).

## Use it from a terminal

    $ omnimount mount Game.cue
    /home/you/Discs/Game

    $ omnimount list
    /home/you/Images/Game.cue	/home/you/Discs/Game

    $ omnimount unmount Game.cue

`mount` prints where the image was mounted. Mounting an image that is already
mounted prints the existing place instead of mounting it twice.

With `-f`, Ctrl-C unmounts the image. While files are open from it the command
goes on serving them until they are closed; a second Ctrl-C ends it at once.

    omnimount mount IMAGE [MOUNTPOINT]   mount an image
        -t N, --track N                  mount data track N, not the default
        -f, --foreground                 stay in the terminal until unmounted
        --open                           open the file manager on the result
    omnimount unmount TARGET             TARGET is the image, one of its files,
                                         or the mount point
        -z, --lazy                       detach even if files are still open
    omnimount list                       mounted images and where they are
    omnimount info IMAGE                 describe an image without mounting it
        -t N, --track N                  describe data track N, not the default

`info` shows what was found in the image:

    $ omnimount info Game.cue
    image:       /home/you/Images/Game.cue
    data file:   /home/you/Images/Game.bin
    layout:      track 1, MODE1/2352 (2352 bytes/sector, user data at +16)
    filesystem:  ISO 9660
    volume:      MYGAME
    system:      LINUX
    size:        185 blocks (0.4 MiB)
    names from:  Rock Ridge
    mounted at:  (not mounted)

### Where images are mounted

Without a mount point, an image is mounted in a new folder named after it under
`~/Discs`. The folder is removed again on unmount, and so is `~/Discs` itself
once it is empty, if omnimount made it. Folders that you made yourself are used
as they are and stay. Set `OMNIMOUNT_ROOT` to use another folder than `~/Discs`.

A mount point you name yourself must be an existing, empty directory. It is
left in place on unmount.

### Tracks

By default the first data track is mounted, or for a GD-ROM the game area. Of a
disc that was written in several sessions it is that of the last session, as
Linux does with the disc itself: it shows the files of the earlier ones too.
Should that session hold no filesystem, the one before it is tried.
`--track N` picks another one. Different tracks of one image can be mounted at
the same time; each gets its own folder, such as `~/Discs/Game (track 3)`.

## When something goes wrong

- **`omnimount list` marks a mount as `dead`**: the process serving it is gone.
  Unmount it with `omnimount unmount`.
- **`omnimount list` marks a mount as `not answering`**, or unmounting fails
  because files are still open: detach it with `omnimount unmount -z`.
- **`fusermount3 not found`**: install the `fuse3` package.
- **A file gives an input/output error**: that part of the image is damaged or
  missing, or the file is an interleaved one (see [What it reads](#what-it-reads)).
  `chdman verify -i image.chd` checks a CHD as a whole.
- **Permission denied on a mount point you chose**: where AppArmor confines
  `fusermount3`, the mount point has to be under your home directory, `/tmp`,
  `/mnt` or `/media`.
- **No menu entry in Nemo**: check that `python-nemo` is installed and that
  Nemo was restarted with `nemo -q` after installing.

## Development

The code is in `src/omnimount`. Mounting is a chain of three steps, each behind
an interface described in `src/omnimount/api.py`:

- `containers/` turns an image format into tracks of 2048-byte blocks,
  unpacking them where the format is a compressed one
- `filesystems/` turns those blocks into files and directories
- `fuse.py` presents the result as a mounted directory, speaking the FUSE
  kernel protocol directly, so no FUSE library is needed

A new image format or filesystem is one new module in its folder, added to
that folder's `FORMATS` list.

Around that chain, `images.py` finds the format, track and filesystem of an
image, `mounts.py` knows what is mounted, `mountpoints.py` looks after the
folders, `mounting.py` runs the processes behind a mount, and `cli.py` is the
command.

Run the tests with:

    python3 tests/run.py

This runs them side by side, in seconds; add part of a name, such as `Chd`, to
run only the tests with that in theirs. The tests that mount are kept apart by
user namespaces, and run one after the other where the system does not allow
those. `python3 -m unittest discover -s tests` runs all tests in the usual way,
one by one. With `OMNIMOUNT_BIN=~/.local/bin/omnimount` set, those that mount use
the installed command instead of the one in this folder.

They build their test images with `genisoimage` (`sudo apt install
genisoimage`). The tests that really mount are skipped where `fusermount3` or
`/dev/fuse` is missing, and the Nemo tests where Nemo's Python bindings are.
The CHD images in `tests/fixtures` were made by `chdman`, MAME's own tool, so
that the reader is held to what that really writes.

`tests/test_fuzz.py` tries damaged images of every format, reads at and beyond
every limit, odd requests from the kernel, and strange names. It is part of the
run above with the same few thousand cases each time. To look for new trouble,
give it more time and it makes up new ones, here for a minute per test:

    OMNIMOUNT_FUZZ=60 python3 tests/run.py fuzz

A failure states the number of its case; `OMNIMOUNT_FUZZ_CASE=<number>` along
with the name of the test runs just that one again.

## Licence

Copyright (C) 2026 Geraldo Netto

This program is free software; you can redistribute it and/or modify it under
the terms of the GNU General Public License as published by the Free Software
Foundation; either version 2 of the License, or (at your option) any later
version. This is the licence Nemo itself is under.

It is distributed in the hope that it will be useful, but WITHOUT ANY WARRANTY;
without even the implied warranty of MERCHANTABILITY or FITNESS FOR A
PARTICULAR PURPOSE. See [COPYING](COPYING) for the full text.
