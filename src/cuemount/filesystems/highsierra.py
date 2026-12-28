# Copyright (C) 2026 Geraldo Netto
# SPDX-License-Identifier: GPL-2.0-or-later

"""High Sierra: the 1986 format that ISO 9660 was made from, found on early CD-ROMs.

The structures are those of ISO 9660 with a few fields elsewhere: volume
descriptors start with their own block number, pushing the signature (here
"CDROM") and what follows it 8 bytes on; directory records have a 6-byte
timestamp without a time zone, so the flags come one byte earlier.  Joliet
and Rock Ridge came later and do not occur.
"""

from .iso9660 import Iso9660, IsoVolume


class HighSierraVolume(IsoVolume):
    filesystem = 'High Sierra'
    SIGNATURE = b'CDROM'
    SIGNATURE_AT = 9
    ROOT_RECORD_AT = 180
    CREATED_AT = None
    FLAGS_AT = 24
    DATE_BYTES = 6
    EXTENSIONS = False


class HighSierra(Iso9660):
    name = 'High Sierra'
    volume_class = HighSierraVolume
