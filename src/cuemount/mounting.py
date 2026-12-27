"""Mount points and the processes behind them: everything that touches the
host system's mount machinery (fusermount, /proc/self/mountinfo)."""

import errno
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import traceback

from .api import ImageError
from .fuse import FuseServer

FSTYPE = 'cuemount'       # shows up as "fuse.cuemount" in /proc/mounts


def fusermount():
    exe = shutil.which('fusermount3') or shutil.which('fusermount')
    if not exe:
        raise ImageError('fusermount3 not found; install the "fuse3" package')
    return exe


def _unescape(field):
    return re.sub(r'\\([0-7]{3})', lambda m: chr(int(m.group(1), 8)), field)


def mounted_images():
    """Return {image key: mount point} for every cuemount filesystem."""
    found = {}
    try:
        with open('/proc/self/mountinfo', encoding='utf-8', errors='surrogateescape') as f:
            for line in f:
                left, _, right = line.partition(' - ')
                fields, tail = left.split(' '), right.split(' ')
                if len(fields) > 4 and len(tail) > 1 and tail[0] == 'fuse.' + FSTYPE:
                    found[_unescape(tail[1])] = _unescape(fields[4])
    except OSError:
        pass
    return found


def live_mount(key):
    """Where the image is mounted, or None.  A mount whose server has died is
    detached on the way, so that the image can be mounted afresh."""
    mountpoint = mounted_images().get(key)
    if mountpoint:
        try:
            os.stat(mountpoint)
        except OSError:
            lazy_unmount(mountpoint)
            return None
    return mountpoint


def mount_root():
    return os.environ.get('CUEMOUNT_ROOT') or os.path.join(os.path.expanduser('~'), 'Discs')


def pick_mountpoint(key):
    """Create ~/Discs/<image name>; returns (path, the root directory)."""
    root = mount_root()
    os.makedirs(root, exist_ok=True)
    base = os.path.splitext(os.path.basename(key))[0].lstrip('.') or 'disc'
    for n in range(1, 100):
        path = os.path.join(root, base if n == 1 else '%s (%d)' % (base, n))
        try:
            os.mkdir(path)
            return path, root
        except FileExistsError:
            try:                              # reuse an empty leftover directory
                if not os.path.ismount(path) and not os.listdir(path):
                    return path, root
            except OSError:
                pass
    raise ImageError('no free mount point under %s' % root)


def fuse_mount(mountpoint, key):
    """Have fusermount mount `mountpoint` and return the /dev/fuse descriptor."""
    ours, theirs = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
    source = key.replace('\\', '\\\\').replace(',', '\\,')
    options = 'ro,nosuid,nodev,subtype=%s,fsname=%s' % (FSTYPE, source)
    with ours, tempfile.TemporaryFile() as errors:
        proc = subprocess.Popen(
            [fusermount(), '-o', options, '--', mountpoint],
            env=dict(os.environ, _FUSE_COMMFD=str(theirs.fileno())),
            pass_fds=[theirs.fileno()], stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL, stderr=errors)
        theirs.close()
        try:
            _, fds, _, _ = socket.recv_fds(ours, 1, 1)
        except OSError:
            fds = []
        proc.wait()
        if not fds:
            errors.seek(0)
            reason = errors.read().decode('utf-8', 'replace').strip()
            reason = reason or 'fusermount failed to mount %s' % mountpoint
            if 'permission denied' in reason.lower():
                reason += ('\nOn systems that confine fusermount with AppArmor the mount '
                           'point must be under your home directory, /tmp, /mnt or /media.')
            raise ImageError(reason)
    return fds[0]


def lazy_unmount(mountpoint):
    subprocess.run([fusermount(), '-u', '-z', '--', mountpoint],
                   stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                   stderr=subprocess.DEVNULL)


def unmount(mountpoint, lazy=False):
    """Unmount, refusing while files are open unless `lazy`.  Raises ImageError."""
    cmd = [fusermount(), '-u'] + (['-z'] if lazy else []) + ['--', mountpoint]
    result = subprocess.run(cmd, stdin=subprocess.DEVNULL, stderr=subprocess.PIPE)
    if result.returncode != 0:
        reason = result.stderr.decode('utf-8', 'replace').strip()
        if 'busy' in reason.lower():
            reason = '%s is in use; close the files and folders opened from it first' \
                % mountpoint
        raise ImageError(reason or 'could not unmount %s' % mountpoint)


def _rmdir_quietly(path, tries=1):
    for attempt in range(tries):
        try:
            os.rmdir(path)
            return
        except OSError as e:
            if e.errno != errno.EBUSY or attempt == tries - 1:
                return
            time.sleep(0.1)


def _syslog(message):
    try:
        import syslog
        syslog.syslog(syslog.LOG_WARNING, 'cuemount: ' + message)
    except Exception:
        pass


def _serve(volume, key, mountpoint, announce):
    """Mount and answer requests until unmounted.  Runs in its own process."""
    try:
        fd = fuse_mount(mountpoint, key)
    except (ImageError, OSError) as e:
        announce(str(e))
        return 1
    server = FuseServer(volume, fd, _syslog)
    stopping = []

    def stop(signum, frame):
        if not stopping:
            stopping.append(signum)
            lazy_unmount(mountpoint)

    for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(sig, stop)
    server.serve()
    announce(None)
    server.done.wait()
    return 0


def run_mount(image, mountpoint, created_root, status_fd=None):
    """Serve `image` at `mountpoint` from a child process; tidy up when it ends.

    The caller becomes a guardian that only waits: however the server ends,
    even killed outright, the mount point is detached and removed instead of
    being left behind as a dead "Transport endpoint is not connected" folder.
    The outcome of mounting is written to `status_fd` (empty on success), or
    printed when there is none.  Returns the server's exit status.
    """
    def announce(error):
        if status_fd is not None:
            os.write(status_fd, (error or '').encode('utf-8', 'replace') or b'\0')
            os.close(status_fd)
        elif error:
            print('cuemount: ' + error, file=sys.stderr, flush=True)
        else:
            print(mountpoint, flush=True)

    sys.stdout.flush()
    sys.stderr.flush()
    child = os.fork()
    if child == 0:
        code = 1
        try:
            code = _serve(image.volume, image.key, mountpoint, announce)
        except BaseException:
            _syslog(traceback.format_exc())
        finally:
            os._exit(code)

    if status_fd is not None:
        os.close(status_fd)
    image.source.close()
    waiting = [True]

    def forward(signum, frame):
        if waiting:
            try:
                os.kill(child, signal.SIGTERM)
            except OSError:
                pass

    for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(sig, forward)
    _, status = os.waitpid(child, 0)
    waiting.clear()

    if mountpoint in mounted_images().values():
        lazy_unmount(mountpoint)
    if created_root:
        _rmdir_quietly(mountpoint, tries=30)
        _rmdir_quietly(created_root)
    return os.waitstatus_to_exitcode(status) if os.WIFEXITED(status) else 1


def run_mount_detached(image, mountpoint, created_root):
    """Like run_mount, but in the background.  Returns once the image is
    mounted; raises ImageError if it could not be."""
    rd, wr = os.pipe()
    sys.stdout.flush()
    sys.stderr.flush()
    if os.fork() == 0:
        code = 1
        try:
            os.close(rd)
            os.setsid()
            os.chdir('/')
            null = os.open(os.devnull, os.O_RDWR)
            for std in (0, 1, 2):
                os.dup2(null, std)
            code = run_mount(image, mountpoint, created_root, wr)
        except BaseException:
            _syslog(traceback.format_exc())
        finally:
            os._exit(code)

    os.close(wr)
    with os.fdopen(rd, 'rb') as pipe:
        status = pipe.read()
    if status != b'\0':
        raise ImageError(status.decode('utf-8', 'replace') or 'the mount helper died')
