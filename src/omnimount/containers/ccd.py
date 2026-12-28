# Copyright (C) 2026 Geraldo Netto
# SPDX-License-Identifier: GPL-2.0-or-later

"""CloneCD: a .ccd index, an .img of raw 2352-byte sectors and a .sub of
subchannel data (which is not needed for reading files)."""

import os
import re

from ..api import ImageError
from .indexed import IndexFormat, find_data_file, peek_text, read_text
from .sectorimage import SectorContainer
from .sectors import SectorTrack

LEAD_OUT = 0xA2


class CloneCdFormat(IndexFormat):
    name = 'CloneCD'
    index_suffix = '.ccd'
    data_suffixes = ('.img',)

    def is_index(self, path):
        if not path.lower().endswith(self.index_suffix):
            return False
        return '[clonecd]' in peek_text(path, 4096).lower()

    def parse(self, path):
        # The index is an INI file: [Entry N] sections hold the table of
        # contents, [TRACK N] sections the indexes within each track.
        entries, sections, current = [], {}, None
        for line in read_text(path).splitlines():
            m = re.match(r'\s*\[\s*(\w+)\s*(\d+)?\s*\]', line)
            if m:
                kind = m.group(1).upper()
                current = {}
                if kind == 'ENTRY':
                    entries.append(current)
                elif kind == 'TRACK' and m.group(2):
                    sections[int(m.group(2))] = current
                continue
            m = re.match(r'\s*([^=]+?)\s*=\s*(\S+)', line)
            if m and current is not None:
                try:
                    current[' '.join(m.group(1).upper().split())] = int(m.group(2), 0)
                except ValueError:
                    pass

        # Tracks in disc order, each session closed by its lead-out.
        toc = [e for e in entries if 'POINT' in e and 'PLBA' in e and
               (1 <= e['POINT'] <= 99 or e['POINT'] == LEAD_OUT)]
        toc.sort(key=lambda e: (e.get('SESSION', 1), e['POINT']))
        if not any(e['POINT'] != LEAD_OUT for e in toc):
            raise ImageError('%s lists no tracks' % os.path.basename(path))

        def pregap(entry, first):
            index = sections.get(entry['POINT'], {})
            index0, index1 = index.get('INDEX 0', 0), index.get('INDEX 1', 0)
            return index1 - index0 if (first and index1) or (index0 and index1) else 0

        image = find_data_file(path, os.path.splitext(os.path.basename(path))[0] + '.img')
        tracks = []
        position = 0        # sectors of the .img used so far: sessions follow each
                            # other in the file without the gap they have on disc
        for i, entry in enumerate(toc):
            if entry['POINT'] == LEAD_OUT:
                continue
            gap = pregap(entry, not tracks)
            length = None
            if i + 1 < len(toc):
                following = toc[i + 1]
                next_gap = 0 if following['POINT'] == LEAD_OUT else pregap(following, False)
                length = following['PLBA'] - next_gap - (entry['PLBA'] - gap)
            mode = sections.get(entry['POINT'], {}).get('MODE')
            if 'CONTROL' in entry:
                is_data = bool(entry['CONTROL'] & 4)
            else:
                is_data = mode != 0
            tracks.append(SectorTrack(
                number=entry['POINT'],
                kind=('MODE%d/2352' % mode if mode in (1, 2) else 'DATA/2352') if is_data
                else 'AUDIO',
                is_data=is_data, file=image, address=entry['PLBA'], sector_size=2352,
                data_offset=(24 if mode == 2 else 16) if is_data else None,
                offset=(position + gap) * 2352,
                blocks=None if length is None else max(0, length - gap),
                session=entry.get('SESSION', 1)))
            if length is None:
                break
            position += length
        return SectorContainer(path, tracks)
