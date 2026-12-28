#!/usr/bin/env python3
# Copyright (C) 2026 Geraldo Netto
# SPDX-License-Identifier: GPL-2.0-or-later

"""Run the tests side by side: the same ones as "python3 -m unittest discover -s
tests", in a fraction of the time.

    python3 tests/run.py                # all of them
    python3 tests/run.py Chd cue        # those with one of these in their name
    python3 tests/run.py -j 4           # in no more than four processes at once
    OMNIMOUNT_FUZZ=60 python3 tests/run.py fuzz         # look for trouble for a minute

The tests that mount look at what else is mounted and clear dead mounts away, so
two of them would get in each other's way.  Each therefore gets a mount table
of its own, in a user namespace.  Where the system does not allow that, they
run one after the other, next to all the rest.  In a namespace no setuid
program has its powers, so some also run without one, as for a user.
"""

import argparse
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

MOUNTING = ('Mounting', 'NemoExtension')        # the classes with tests that mount
SLOW = ('test_server_that_stopped_answering_holds_nobody_up', 'test_every_layout_mounts',
        'test_server_that_stopped_after_its_folder_was_looked_at_is_noticed')
OUTSIDE = ('test_mount_browse_unmount', 'test_given_mount_point_is_kept')
NAMESPACE = ['unshare', '--user', '--map-root-user', '--mount']
interrupted = threading.Event()
FUZZING = bool(os.environ.get('OMNIMOUNT_FUZZ'))


def tests_in(suite):
    for test in suite:
        if isinstance(test, unittest.TestSuite):
            for inner in tests_in(test):
                yield inner
        else:
            yield test.id()


def namespaces_work():
    """Whether a FUSE filesystem can be mounted in a namespace of its own."""
    folder = tempfile.mkdtemp(prefix='omnimount-probe-')
    try:
        return subprocess.call(
            NAMESPACE + ['sh', '-c', 'exec 9<>/dev/fuse && mount -i -t fuse '
                         '-o fd=9,rootmode=40000,user_id=0,group_id=0 probe "$0"', folder],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) == 0
    except OSError:
        return False
    finally:
        shutil.rmtree(folder, ignore_errors=True)


def plan(ids):
    """The processes to start: (what to call it, names of its tests, whether in
    a namespace), with those that take long first so that none is left at the end."""
    alone = namespaces_work()
    jobs, groups, outside = [], {}, []
    for name in ids:
        module, group, test = name.rsplit('.', 2) if name.count('.') >= 2 else ('', '', name)
        if group in MOUNTING:
            if alone:
                jobs.append((test, [name], True))
            if not alone or test in OUTSIDE:
                outside.append(name)
        elif module == 'test_fuzz' and FUZZING:
            jobs.append((test, [name], False))      # each takes the time it was given
        else:
            groups.setdefault('%s.%s' % (module, group), []).append(name)
    jobs.sort(key=lambda job: job[0] not in SLOW)
    if outside:
        jobs.insert(0, ('mounting without a namespace', outside, False))
    # A class is one process, as its tests take less time than the images they need.
    return jobs + [(name, tests, False) for name, tests in sorted(groups.items())]


def run(job):
    """(name, how many tests ran, skipped, seconds, output if it failed)."""
    name, tests, alone = job
    if interrupted.is_set():
        return name, 0, 0, 0, 'not run\n'
    own = tempfile.mkdtemp(prefix='omnimount-run-')     # for the lock, which is one per user
    env = dict(os.environ, XDG_RUNTIME_DIR=own) if alone else None
    start = time.monotonic()
    try:
        done = subprocess.run(
            (NAMESPACE if alone else []) + [sys.executable, '-m', 'unittest'] + tests,
            cwd=HERE, env=env, stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    finally:
        shutil.rmtree(own, ignore_errors=True)
    took = time.monotonic() - start
    output = done.stdout.decode('utf-8', 'replace')
    ran = re.search(r'^Ran (\d+) tests?', output, re.M)
    skipped = re.search(r'skipped=(\d+)', output)
    count = int(ran.group(1)) if ran else 0
    good = done.returncode == 0 and count == len(tests)     # none must get lost
    return name, count, int(skipped.group(1)) if skipped else 0, took, None if good else output


def main():
    parser = argparse.ArgumentParser(description='Run the tests side by side.')
    parser.add_argument('names', nargs='*',
                        help='run only the tests with one of these in their name')
    parser.add_argument('-j', '--jobs', type=int, default=min(os.cpu_count() or 1, 16),
                        help='how many processes at once (%(default)s)')
    parser.add_argument('-v', '--verbose', action='store_true', help='say how long each took')
    args = parser.parse_args()

    ids = [name for name in tests_in(unittest.defaultTestLoader.discover(HERE))
           if not args.names or any(part.lower() in name.lower() for part in args.names)]
    if not ids:
        parser.error('no test has that in its name')
    start = time.monotonic()
    count = skipped = 0
    failed = []
    with ThreadPoolExecutor(max(args.jobs, 1)) as pool:
        try:
            for name, ran, left_out, took, output in pool.map(run, plan(ids)):
                count, skipped = count + ran, skipped + left_out
                if output is not None:
                    failed.append(name)
                    print('=' * 70 + '\nFAILED: %s\n%s' % (name, output))
                elif args.verbose:
                    print('%6.2f s  %s' % (took, name))
        except KeyboardInterrupt:       # those running got it as well, and clear up
            interrupted.set()
            failed.append('interrupted')
    print('Ran %d tests in %.1f s%s' % (count, time.monotonic() - start,
                                        ', %d skipped' % skipped if skipped else ''))
    if failed:
        print('FAILED: ' + ', '.join(failed))
    return 1 if failed else 0


if __name__ == '__main__':
    sys.exit(main())
