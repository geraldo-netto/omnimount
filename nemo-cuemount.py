"""Nemo extension: mount CUE/BIN (raw CD-ROM) images from the right-click menu.

Adds "Mount Disc Image" / "Unmount Disc Image" to .cue sheets and to raw CD
images (.bin, .img, ...).  The work is done by the `cuemount` helper, which
serves the image's filesystem through FUSE without converting it.
"""

import os
import re
import shutil

import gi
gi.require_version('Gtk', '3.0')
gi.require_version('Nemo', '3.0')
from gi.repository import Gio, GLib, GObject, Gtk, Nemo

HELPER = 'cuemount'
FSTYPE = 'fuse.cuemount'
RAW_EXTENSIONS = ('.bin', '.img', '.iso', '.mdf', '.raw')
SYNC = b'\x00' + b'\xff' * 10 + b'\x00'      # start of every raw CD data sector


def find_helper():
    here = os.path.dirname(os.path.realpath(__file__))
    for candidate in (os.path.join(here, HELPER), shutil.which(HELPER),
                      os.path.expanduser('~/.local/bin/' + HELPER)):
        if candidate and os.access(candidate, os.X_OK):
            return candidate
    return None


def sibling_cue(path):
    stem = os.path.splitext(path)[0]
    for ext in ('.cue', '.CUE', '.Cue'):
        if os.path.isfile(stem + ext):
            return stem + ext
    return None


def is_disc_image(path):
    """Cue sheets, and raw images that the stock disk image mounter cannot open."""
    lower = path.lower()
    if lower.endswith('.cue'):
        return True
    if not lower.endswith(RAW_EXTENSIONS):
        return False
    try:
        with open(path, 'rb') as f:
            if f.read(12) == SYNC:
                return True
    except OSError:
        return False
    return not lower.endswith('.iso') and sibling_cue(path) is not None


def mounted_images():
    """Return {image path: mount point} for every cuemount filesystem."""
    def unescape(field):
        return re.sub(r'\\([0-7]{3})', lambda m: chr(int(m.group(1), 8)), field)

    found = {}
    try:
        with open('/proc/self/mountinfo', encoding='utf-8', errors='surrogateescape') as f:
            for line in f:
                left, _, right = line.partition(' - ')
                fields, tail = left.split(' '), right.split(' ')
                if len(fields) > 4 and len(tail) > 1 and tail[0] == FSTYPE:
                    found[unescape(tail[1])] = unescape(fields[4])
    except OSError:
        pass
    return found


def mount_point_of(path):
    """Where `path` is mounted, or None.  A .bin counts through its cue sheet."""
    mounts = mounted_images()
    if not mounts:
        return None
    real = os.path.realpath(path)
    if real in mounts:
        return mounts[real]
    if not real.lower().endswith('.cue'):
        cue = sibling_cue(real)
        if cue:
            return mounts.get(os.path.realpath(cue))
    return None


class CueMountExtension(GObject.GObject, Nemo.MenuProvider, Nemo.NameAndDescProvider):

    def get_name_and_desc(self):
        return ['Cue/Bin Mounter:::Mount CUE/BIN disc images from the context menu']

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
        if not path or not is_disc_image(path):
            return []

        if mount_point_of(path):
            item = Nemo.MenuItem(name='CueMount::unmount', label='Unmount Disc Image',
                                 tip='Unmount this disc image',
                                 icon='media-eject-symbolic')
            item.connect('activate', self.on_unmount, window, path)
        else:
            item = Nemo.MenuItem(name='CueMount::mount', label='Mount Disc Image',
                                 tip='Browse the contents of this CD image without converting it',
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
                            'The "cuemount" helper is not installed (expected in ~/.local/bin).')
            return
        try:
            process = Gio.Subprocess.new(
                [helper] + arguments,
                Gio.SubprocessFlags.STDOUT_PIPE | Gio.SubprocessFlags.STDERR_PIPE)
        except GLib.Error as e:
            self.show_error(window, failure, e.message)
            return
        process.communicate_utf8_async(None, None, self.on_finished, window, failure, on_success)

    def on_finished(self, process, result, window, failure, on_success):
        try:
            _, out, err = process.communicate_utf8_finish(result)
        except GLib.Error as e:
            self.show_error(window, failure, e.message)
            return
        if not process.get_if_exited() or process.get_exit_status() != 0:
            message = (err or '').strip()
            if message.startswith('cuemount: '):
                message = message[len('cuemount: '):]
            message = message or 'cuemount ended unexpectedly.'
            self.show_error(window, failure, message[0].upper() + message[1:])
        elif on_success:
            on_success((out or '').strip())

    def show_error(self, window, title, detail):
        parent = window if isinstance(window, Gtk.Window) else None
        dialog = Gtk.MessageDialog(transient_for=parent, modal=True,
                                   message_type=Gtk.MessageType.ERROR,
                                   buttons=Gtk.ButtonsType.CLOSE, text=title)
        dialog.format_secondary_text(detail)
        dialog.connect('response', lambda d, response: d.destroy())
        dialog.show()
