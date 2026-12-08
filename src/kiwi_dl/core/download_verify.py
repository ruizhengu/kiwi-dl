"""Refusals and proofs for a download: size claims, resume state, file MAC.

Checks that answer "is this transfer allowed to proceed / already complete /
actually verified", kept apart from the transfer machinery that uses them:

* `_validate_declared_size` - the size the remote claims, checked BEFORE a
  chunk plan is built.
* `is_usable_download_state` - whether a state file on disk describes this
  exact transfer and may be resumed.
* `_verify_file_on_disk` - whether the bytes ON DISK combine to the MAC
  embedded in the file key.
* `find_verified_existing` - whether an already-finished file (or numbered
  twin) on disk already matches the node's size and MAC.

None of these touch the network, the thread pool, or the destination claim.
"""

from __future__ import annotations

import logging
import os
import re
import sys
from pathlib import Path

from ..utils.helpers import CLAIM_SUFFIX
from .chunks import (
    MAX_CHUNKS,
    MAX_FILE_SIZE,
    Chunk,
    chunk_count,
    chunk_mac,
    combine_chunk_macs,
    condense_mac,
)
from .errors import NonRetryableTransferError
from .state import TransferState, state_path_for

log = logging.getLogger(__name__)


class DeclaredSizeError(NonRetryableTransferError):
    """The remote declared a file size we refuse to plan a transfer around."""


class InsufficientDiskSpaceError(NonRetryableTransferError):
    """The destination filesystem cannot hold the file we are about to preallocate."""


def _validate_declared_size(file_size: object) -> int:
    """Return a size we are willing to allocate a chunk plan for, or raise.

    Called before ANY per-chunk work: the whole point is that the allocation
    loop never starts. `bool` is rejected explicitly because it is an `int`
    subclass and `True` would otherwise pass as a one-byte file.
    """
    if isinstance(file_size, bool) or not isinstance(file_size, int):
        raise DeclaredSizeError(message=f"Declared file size is not an integer: {file_size!r}")
    if file_size < 0:
        raise DeclaredSizeError(message=f"Declared file size is negative: {file_size}")
    if file_size > MAX_FILE_SIZE or chunk_count(file_size) > MAX_CHUNKS:
        raise DeclaredSizeError(
            message=(
                f"Declared file size {file_size} exceeds the supported maximum "
                f"{MAX_FILE_SIZE} bytes ({MAX_CHUNKS} chunks)"
            )
        )
    return file_size


def is_usable_download_state(
    *,
    auto_resume: bool,
    state: TransferState | None,
    destination: Path,
    source: str,
    file_size: int,
    aes_key: bytes,
    nonce: bytes,
    all_chunks: list[Chunk],
) -> bool:
    """Return True only when a resume state matches this exact transfer."""
    if not auto_resume:
        return False
    if state is None:
        return False
    if state.transfer_type != "download":
        return False
    if state.total_size != file_size:
        return False
    if state.source != source:
        return False
    if Path(state.destination) != destination:
        return False
    # A resumable state must RECORD the crypto it belongs to and have it match.
    # The old `metadata.get("aes_key") and ...` skipped the check when the key
    # was absent, so a state that simply omitted it was reused - its completed
    # chunks trusted without ever proving they were decrypted with this key. The
    # downloader has written aes_key/nonce since v1.1.0 (format version 1), so a
    # keyless state is tampered, not legacy; fail closed and start fresh.
    metadata = state.metadata or {}
    if metadata.get("aes_key") != aes_key.hex():
        return False
    if metadata.get("nonce") != nonce.hex():
        return False
    chunk_indexes = {c.index for c in all_chunks}
    completed = set(state.completed_chunks)
    if not completed:
        return True
    if not destination.exists() or destination.stat().st_size != file_size:
        return False
    if not completed.issubset(chunk_indexes):
        return False
    return all(state.get_chunk_mac(index) is not None for index in completed)


def _verify_file_on_disk(
    all_chunks: list[Chunk],
    aes_key: bytes,
    nonce: bytes,
    mac_iv_a32: list[int],
    destination: Path,
) -> bool:
    """Re-MAC the file ON DISK and compare against the MAC in the file key.

    The per-chunk MACs kept in the resume state are computed from each chunk's
    plaintext in memory as it downloads, so combining THOSE only proves the
    transfer decoded correctly - not that the bytes the user is left with match.
    A chunk written by an earlier run against a destination that was replaced
    since, or a silent disk write fault, leaves a stored MAC describing bytes
    the file no longer holds, and the check passed regardless.

    The destination file IS the decrypted plaintext (`fetch_chunk` writes each
    chunk's plaintext at its offset), so reading it back and re-MACing is a true
    check of the file that exists. It runs only when `verify_integrity` is on,
    which is the point of that flag; the cost is one sequential read pass, small
    beside the download it follows. Any read short of a chunk's length -
    truncation, a missing file - fails closed.
    """
    macs: list[bytes] = []
    try:
        with open(destination, "rb") as f:
            for c in all_chunks:
                f.seek(c.offset)
                data = f.read(c.size)
                if len(data) != c.size:
                    log.error(
                        "Integrity check: chunk %d reads %d bytes from disk, expected %d "
                        "(file size on disk: %d, transfer total: %d)",
                        c.index,
                        len(data),
                        c.size,
                        os.fstat(f.fileno()).st_size,
                        all_chunks[-1].offset + all_chunks[-1].size,
                    )
                    return False
                macs.append(chunk_mac(data, aes_key, nonce))
    except OSError as exc:
        log.error("Integrity check could not read the destination: %s", exc)
        return False
    condensed = condense_mac(combine_chunk_macs(macs, aes_key))
    return condensed[0] == mac_iv_a32[0] and condensed[1] == mac_iv_a32[1]


# Cap how many numbered twins (`name (1).ext`, ...) we scan in one directory so
# a folder with thousands of unrelated numbered files cannot stall a check.
_MAX_EXISTING_CANDIDATES = 100


def _existing_candidates(destination: Path) -> list[Path]:
    """Return existing regular files matching `destination` or `stem (N).ext`."""
    parent = destination.parent
    if not parent.is_dir():
        return []
    case_insensitive = sys.platform in ("darwin", "win32")
    flags = re.IGNORECASE if case_insensitive else 0
    pattern = re.compile(
        rf"{re.escape(destination.stem)} \((\d+)\){re.escape(destination.suffix)}",
        flags,
    )
    target_folded = destination.name.casefold()
    found: list[tuple[int, int, Path]] = []
    try:
        with os.scandir(parent) as entries:
            for entry in entries:
                if entry.name == destination.name:
                    found.append((0, 0, Path(entry.path)))
                    continue
                if case_insensitive and entry.name.casefold() == target_folded:
                    found.append((0, 1, Path(entry.path)))
                    continue
                m = pattern.fullmatch(entry.name)
                if m is not None:
                    found.append((1, int(m.group(1)), Path(entry.path)))
    except OSError:
        return []
    found.sort(key=lambda item: (item[0], item[1]))
    return [path for _, _, path in found[:_MAX_EXISTING_CANDIDATES]]


def find_verified_existing(
    destination: Path,
    file_size: int,
    aes_key: bytes,
    nonce: bytes,
    mac_iv_a32: list[int],
    all_chunks: list[Chunk],
) -> Path | None:
    """Return an already-finished file matching the node's size and MAC, or None.

    Checks `destination` and any numbered siblings (`name (1).ext`, ...) so
    re-running a folder share with duplicate filenames skips finished twins too.
    Files with a `.mbstate` or `.mbclaim` sidecar are ignored so in-flight or
    resumable transfers still take the normal resume path.
    """
    for candidate in _existing_candidates(destination):
        if candidate.is_symlink() or not candidate.is_file():
            continue
        if state_path_for(candidate).exists():
            continue
        if (candidate.parent / (candidate.name + CLAIM_SUFFIX)).exists():
            continue
        try:
            if candidate.stat().st_size != file_size:
                continue
        except OSError:
            continue
        if _verify_file_on_disk(all_chunks, aes_key, nonce, mac_iv_a32, candidate):
            return candidate
    return None
