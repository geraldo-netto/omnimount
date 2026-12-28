# Copyright (C) 2026 Geraldo Netto
# SPDX-License-Identifier: GPL-2.0-or-later

"""Nemo extension: mount disc images (CUE/BIN and friends) from the right-click menu.

Adds "Mount Disc Image" / "Unmount Disc Image" to the files of disc images
that the `omnimount` helper can read.  The helper does the work: it serves the
image's filesystem through FUSE without converting it.  Which files count as
images, and whether one is mounted, is asked of the helper's own code, so the
menu and the helper always agree.
"""

import os
import shutil
import sys

import gi
gi.require_version('Gtk', '3.0')
gi.require_version('Nemo', '3.0')
from gi.repository import Gio, GLib, GObject, Gtk, Nemo

HELPER = 'omnimount'


def find_helper():
    here = os.path.dirname(os.path.realpath(__file__))
    for candidate in (os.path.join(here, HELPER), shutil.which(HELPER),
                      os.path.expanduser('~/.local/bin/' + HELPER)):
        if candidate and os.access(candidate, os.X_OK):
            return candidate
    return None


def load_omnimount():
    """Import the omnimount package the helper is made of.

    The installed helper is a zip application, which Python can import from
    directly; in a source tree the package sits in src/ beside the launcher.
    """
    helper = find_helper()
    if helper is None:
        return None
    helper = os.path.realpath(helper)
    source = os.path.join(os.path.dirname(helper), 'src')
    location = source if os.path.isdir(os.path.join(source, HELPER)) else helper
    if location not in sys.path:
        sys.path.insert(0, location)
    try:
        from omnimount import containers, mounts
    except Exception as e:                # never let a broken helper break the file manager
        print('nemo-omnimount: cannot load %s: %s' % (location, e), file=sys.stderr)
        return None
    return containers, mounts


OMNIMOUNT = load_omnimount()


def image_state(path):
    """(is it a disc image, where it is mounted or None) for a local file."""
    if OMNIMOUNT is None:
        return False, None
    containers, mounts = OMNIMOUNT
    try:
        key = containers.image_of(path)
        if key is None:
            return False, None
        mounted = mounts.mounted_images()
        if mounted and key not in mounted:      # perhaps by another index of the same disc?
            key = next((same for same in containers.same_images(key) if same in mounted), key)
        return True, mounted.get(key)
    except Exception:
        return False, None


class OmniMountExtension(GObject.GObject, Nemo.MenuProvider, Nemo.NameAndDescProvider):

    def get_name_and_desc(self):
        return ['OmniMount:::Mount CUE/BIN and other disc images from the context menu']

    def get_background_items(self, window, current_folder):
        return []

    def get_file_items(self, window, files):
        if len(files) != 1:
            return []
        info = files[0]
        if info.get_uri_scheme() != 'file' or info.is_directory():
            return []
        location = info.get_location()
        path = location.get_path() if location else None
        if not path:
            return []
        is_image, mountpoint = image_state(path)
        if not is_image:
            return []

        if mountpoint:
            item = Nemo.MenuItem(name='OmniMount::unmount', label='Unmount Disc Image',
                                 tip='Unmount this disc image',
                                 icon='media-eject-symbolic')
            item.connect('activate', self.on_unmount, window, path)
        else:
            item = Nemo.MenuItem(name='OmniMount::mount', label='Mount Disc Image',
                                 tip='Browse the contents of this disc image without converting it',
                                 icon='media-optical-symbolic')
            item.connect('activate', self.on_mount, window, path)
        return [item]

    # -- actions --------------------------------------------------------------

    def on_mount(self, item, window, path):
        self.run(['mount', path], window, 'Could not mount the disc image', self.show_folder)

    def on_unmount(self, item, window, path):
        self.run(['unmount', path], window, 'Could not unmount the disc image', None)

    def show_folder(self, mountpoint):
        if not mountpoint:
            return
        try:
            Gio.AppInfo.launch_default_for_uri(Gio.File.new_for_path(mountpoint).get_uri(), None)
        except GLib.Error:
            pass

    def run(self, arguments, window, failure, on_success):
        helper = find_helper()
        if helper is None:
            self.show_error(window, failure,
                            'The "omnimount" helper is not installed (expected in ~/.local/bin).')
            return
        try:
            process = Gio.Subprocess.new(
                [helper] + arguments,
                Gio.SubprocessFlags.STDOUT_PIPE | Gio.SubprocessFlags.STDERR_PIPE)
        except GLib.Error as e:
            self.show_error(window, failure, e.message)
            return
        process.communicate_async(None, None, self.on_finished, window, failure, on_success)

    def on_finished(self, process, result, window, failure, on_success):
        try:
            _, out, err = process.communicate_finish(result)
        except GLib.Error as e:
            self.show_error(window, failure, e.message)
            return
        # Bytes: what is printed is a file name, which need not be valid text.
        out, err = out.get_data() or b'', err.get_data() or b''
        if not process.get_if_exited() or process.get_exit_status() != 0:
            message = err.decode('utf-8', 'replace').strip()
            if message.startswith('omnimount: '):
                message = message[len('omnimount: '):]
            message = message or 'omnimount ended unexpectedly.'
            self.show_error(window, failure, message[0].upper() + message[1:])
        elif on_success:
            # Only the end of the line goes: the name itself may end in a space.
            on_success(os.fsdecode(out[:-1] if out.endswith(b'\n') else out))

    def show_error(self, window, title, detail):
        parent = window if isinstance(window, Gtk.Window) else None
        dialog = Gtk.MessageDialog(transient_for=parent, modal=True,
                                   message_type=Gtk.MessageType.ERROR,
                                   buttons=Gtk.ButtonsType.CLOSE, text=title)
        dialog.format_secondary_text(detail)
        dialog.connect('response', lambda d, response: d.destroy())
        dialog.show()
