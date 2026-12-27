"""cuemount - mount CUE/BIN (raw CD-ROM) images read-only, without converting them.

A raw CD image stores 2352 bytes per sector (sync + header + 2048 bytes of user
data + error correction), so the kernel cannot loop-mount it the way it mounts a
plain .iso.  cuemount reads the filesystem straight out of the raw sectors and
serves it through FUSE.  Only the Python standard library and the `fusermount3`
helper (package "fuse3") are needed.

The layers and the contracts between them are described in cuemount.api.
"""
