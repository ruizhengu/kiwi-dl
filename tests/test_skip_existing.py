"""Tests for skipping already-finished files that verify against the node's MAC."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from megapull.core.chunks import chunk_mac, combine_chunk_macs, condense_mac, iter_chunks
from megapull.core.download_verify import find_verified_existing
from megapull.core.downloader import MegaDownloader
from megapull.core.folder_downloader import FolderNode, MegaFolderDownloader
from megapull.core.state import TransferState, save_state
from megapull.utils.helpers import CLAIM_SUFFIX
from tests.fake_mega import FakeCdn, pack_file_key

AES_KEY = bytes(range(16))
NONCE = bytes(range(8))


def _mac_iv_for(plaintext: bytes) -> list[int]:
    macs = [
        chunk_mac(plaintext[c.offset : c.offset + c.size], AES_KEY, NONCE)
        for c in iter_chunks(len(plaintext))
    ]
    return condense_mac(combine_chunk_macs(macs, AES_KEY))


def _make_node(
    handle: str, name: str, plaintext: bytes, *, key: bytes = AES_KEY, nonce: bytes = NONCE
) -> tuple[FolderNode, list[int]]:
    macs = [
        chunk_mac(plaintext[c.offset : c.offset + c.size], key, nonce)
        for c in iter_chunks(len(plaintext))
    ]
    mac_iv = condense_mac(combine_chunk_macs(macs, key))
    raw_key_a32 = pack_file_key(key, nonce, mac_iv)
    node = FolderNode(
        handle=handle,
        parent="root0000",
        name=name,
        size=len(plaintext),
        node_type=0,
        key=key,
        raw_key_a32=raw_key_a32,
    )
    return node, mac_iv


# ---------------------------------------------------------------------------
# find_verified_existing unit tests
# ---------------------------------------------------------------------------


def test_find_verified_existing_matches_exact_file(tmp_path):
    data = b"hello verified world" * 100
    dest = tmp_path / "doc.txt"
    dest.write_bytes(data)

    hit = find_verified_existing(
        dest, len(data), AES_KEY, NONCE, _mac_iv_for(data), list(iter_chunks(len(data)))
    )
    assert hit == dest


def test_find_verified_existing_matches_numbered_twin_across_gap(tmp_path):
    data_a = b"A" * 4096
    data_b = b"B" * 4096
    dest = tmp_path / "photo.jpg"
    dest.write_bytes(data_a)
    # Leave a gap: photo (1).jpg deleted, photo (2).jpg holds data_b.
    twin2 = tmp_path / "photo (2).jpg"
    twin2.write_bytes(data_b)

    hit = find_verified_existing(
        dest, len(data_b), AES_KEY, NONCE, _mac_iv_for(data_b), list(iter_chunks(len(data_b)))
    )
    assert hit == twin2


def test_find_verified_existing_rejects_same_size_different_bytes(tmp_path):
    original = b"X" * 4096
    modified = b"Y" * 4096
    dest = tmp_path / "same_size.bin"
    dest.write_bytes(modified)

    hit = find_verified_existing(
        dest,
        len(original),
        AES_KEY,
        NONCE,
        _mac_iv_for(original),
        list(iter_chunks(len(original))),
    )
    assert hit is None


def test_find_verified_existing_ignores_files_with_mpstate_or_mpclaim(tmp_path):
    data = b"in-flight bytes" * 64
    chunks = list(iter_chunks(len(data)))
    mac_iv = _mac_iv_for(data)

    # With .mpstate
    with_state = tmp_path / "a.bin"
    with_state.write_bytes(data)
    save_state(
        TransferState(
            transfer_type="download",
            source="s",
            destination=str(with_state),
            total_size=len(data),
            metadata={"aes_key": AES_KEY.hex(), "nonce": NONCE.hex()},
        )
    )
    assert find_verified_existing(with_state, len(data), AES_KEY, NONCE, mac_iv, chunks) is None

    # With .mpclaim
    with_claim = tmp_path / "b.bin"
    with_claim.write_bytes(data)
    (tmp_path / ("b.bin" + CLAIM_SUFFIX)).write_text("lock", encoding="utf-8")
    assert find_verified_existing(with_claim, len(data), AES_KEY, NONCE, mac_iv, chunks) is None


@pytest.mark.skipif(os.name == "nt", reason="symlinks require elevated privileges on Windows")
def test_find_verified_existing_ignores_symlinks(tmp_path):
    data = b"real target" * 50
    real = tmp_path / "real.bin"
    real.write_bytes(data)
    link = tmp_path / "link.bin"
    link.symlink_to(real)

    hit = find_verified_existing(
        link, len(data), AES_KEY, NONCE, _mac_iv_for(data), list(iter_chunks(len(data)))
    )
    assert hit is None


# ---------------------------------------------------------------------------
# MegaDownloader._run_download integration
# ---------------------------------------------------------------------------


def _run_fake_download(monkeypatch, tmp_path, cdn: FakeCdn, **dl_kwargs):
    monkeypatch.setattr("megapull.core.inflight.requests.get", cdn.get)
    dl = MegaDownloader(api=None, max_workers=2, **dl_kwargs)
    return dl._run_download(
        cdn_url="https://cdn.test/dl",
        file_size=len(cdn.plaintext),
        aes_key=cdn.aes_key,
        nonce=cdn.nonce,
        mac_iv_a32=cdn.mac_iv_a32,
        destination=tmp_path / "file.bin",
        source="https://mega.nz/file/ID#KEY",
        on_progress=None,
    )


def test_single_file_rerun_skips_when_verified(monkeypatch, tmp_path):
    cdn = FakeCdn(size=200_000)
    first = _run_fake_download(monkeypatch, tmp_path, cdn)
    assert first.skipped is False
    assert first.path == tmp_path / "file.bin"
    reqs_after_first = len(cdn.requests)

    second = _run_fake_download(monkeypatch, tmp_path, cdn)
    assert second.skipped is True
    assert second.path == tmp_path / "file.bin"
    assert second.integrity_ok is True
    assert len(cdn.requests) == reqs_after_first, "skipped file must not hit CDN"
    assert not (tmp_path / "file (1).bin").exists()


def test_single_file_modified_on_disk_is_not_skipped(monkeypatch, tmp_path):
    cdn = FakeCdn(size=64_000)
    dest = tmp_path / "file.bin"
    # Same length, different bytes.
    dest.write_bytes(bytes([cdn.plaintext[0] ^ 0xFF]) + cdn.plaintext[1:])

    result = _run_fake_download(monkeypatch, tmp_path, cdn)
    assert result.skipped is False
    assert result.path == tmp_path / "file (1).bin"
    assert dest.read_bytes()[0] == cdn.plaintext[0] ^ 0xFF


def test_single_file_no_skip_existing_downloads_duplicate(monkeypatch, tmp_path):
    cdn = FakeCdn(size=64_000)
    _run_fake_download(monkeypatch, tmp_path, cdn)
    second = _run_fake_download(monkeypatch, tmp_path, cdn, skip_existing=False)
    assert second.skipped is False
    assert second.path == tmp_path / "file (1).bin"


def test_single_file_no_verify_disables_skip(monkeypatch, tmp_path):
    cdn = FakeCdn(size=64_000)
    _run_fake_download(monkeypatch, tmp_path, cdn)
    second = _run_fake_download(monkeypatch, tmp_path, cdn, verify_integrity=False)
    assert second.skipped is False
    assert second.path == tmp_path / "file (1).bin"


def test_single_file_overwrite_replaces_instead_of_skipping(monkeypatch, tmp_path):
    cdn = FakeCdn(size=64_000)
    _run_fake_download(monkeypatch, tmp_path, cdn)
    reqs_before = len(cdn.requests)
    second = _run_fake_download(monkeypatch, tmp_path, cdn, overwrite=True)
    assert second.skipped is False
    assert second.path == tmp_path / "file.bin"
    assert len(cdn.requests) > reqs_before


# ---------------------------------------------------------------------------
# Folder download: skips BEFORE `a: g` API call, including twin names
# ---------------------------------------------------------------------------


def test_folder_skip_makes_no_download_url_api_call(tmp_path):
    data_a = b"alpha file bytes" * 100
    data_b = b"beta twin bytes!" * 100
    node_a, _ = _make_node("hA", "dup.txt", data_a, key=bytes(range(16)), nonce=bytes(range(8)))
    node_b, _ = _make_node(
        "hB", "dup.txt", data_b, key=bytes(range(16, 32)), nonce=bytes(range(8, 16))
    )

    (tmp_path / "dup.txt").write_bytes(data_a)
    (tmp_path / "dup (1).txt").write_bytes(data_b)

    class _NoApiAllowed:
        def request(self, *args, **kwargs):
            raise AssertionError(f"API should not be called for verified existing files: {args}")

    dl = MegaDownloader(api=_NoApiAllowed(), verify_integrity=True, skip_existing=True)
    folder_dl = MegaFolderDownloader(dl)

    res_a = folder_dl._download_owned_file("folder00", node_a, tmp_path / "dup.txt", None)
    res_b = folder_dl._download_owned_file("folder00", node_b, tmp_path / "dup.txt", None)

    assert res_a.skipped is True and res_a.path == tmp_path / "dup.txt"
    assert res_b.skipped is True and res_b.path == tmp_path / "dup (1).txt"
    assert not (tmp_path / "dup (2).txt").exists()


# ---------------------------------------------------------------------------
# CLI / download_support reporting: --json + RunTally + hook suppression
# ---------------------------------------------------------------------------


def test_download_file_reports_skip_in_json_and_does_not_run_hook(monkeypatch, tmp_path):
    from megapull.commands.download_support import RunTally, _download_file
    from megapull.core.downloader import DownloadResult
    from megapull.ui.machine_output import MachineOutput
    from megapull.ui.transfer_progress import TransferProgress

    emitted: list[dict] = []
    machine = MachineOutput(True)
    monkeypatch.setattr(machine, "emit", lambda **rec: emitted.append(rec))

    hook_calls: list[Path] = []
    monkeypatch.setattr(
        "megapull.commands.download_support.run_post_transfer_command",
        lambda cmd, path: hook_calls.append(path),
    )

    class _FakeDownloader:
        api = None

        def download_link(self, *args, **kwargs):
            return DownloadResult(
                path=tmp_path / "already.bin",
                size=1024,
                elapsed_seconds=0.0,
                integrity_ok=True,
                skipped=True,
            )

    tally = RunTally()
    with TransferProgress(title="", quiet=True) as progress:
        ok = _download_file(
            _FakeDownloader(),
            "https://mega.nz/file/ID#KEY",
            tmp_path,
            progress,
            machine=machine,
            run_command="echo done",
            tally=tally,
        )

    assert ok is True
    assert tally.files == 0
    assert tally.skipped == 1
    assert hook_calls == [], "run_command hook must not fire for skipped files"
    assert emitted and emitted[0]["status"] == "skipped"
    assert json.dumps(emitted[0])


def test_folder_progress_handles_twin_and_duplicate_name_skips(tmp_path):
    """Manifest entries for duplicate/twin names must resolve as skipped, never auto-canceled."""
    from megapull.commands.download_support import _folder_progress_callbacks
    from megapull.core.downloader import DownloadResult
    from megapull.ui.machine_output import MachineOutput
    from megapull.ui.transfer_progress import TransferProgress

    planned = tmp_path / "dup.txt"
    twin = tmp_path / "dup (1).txt"
    items: dict[str, list[str]] = {}
    machine = MachineOutput(False)

    with TransferProgress(title="Folder", quiet=True) as progress:
        for _ in range(2):
            items.setdefault(str(planned), []).append(progress.add_item("dup.txt", 100))
        _on_prog, on_done, _on_fail = _folder_progress_callbacks(
            progress, items, machine, lambda p: p.name
        )
        on_done(
            DownloadResult(
                path=planned,
                size=100,
                elapsed_seconds=0.0,
                integrity_ok=True,
                skipped=True,
                requested_path=planned,
            )
        )
        on_done(
            DownloadResult(
                path=twin,
                size=100,
                elapsed_seconds=0.0,
                integrity_ok=True,
                skipped=True,
                requested_path=planned,
            )
        )

    assert progress.final_success() is True
    assert list(progress.statuses().values()) == ["skipped", "skipped"]


def test_find_verified_existing_zero_byte_and_edge_filenames(tmp_path):
    # Zero-byte file
    empty = tmp_path / "empty.dat"
    empty.write_bytes(b"")
    assert find_verified_existing(empty, 0, AES_KEY, NONCE, _mac_iv_for(b""), []) == empty

    # No extension and multi-dot twin
    data = b"edge filename" * 32
    chunks = list(iter_chunks(len(data)))
    mac_iv = _mac_iv_for(data)

    no_ext_twin = tmp_path / "README (1)"
    no_ext_twin.write_bytes(data)
    assert (
        find_verified_existing(tmp_path / "README", len(data), AES_KEY, NONCE, mac_iv, chunks)
        == no_ext_twin
    )

    multi_dot_twin = tmp_path / "archive.tar (1).gz"
    multi_dot_twin.write_bytes(data)
    assert (
        find_verified_existing(
            tmp_path / "archive.tar.gz", len(data), AES_KEY, NONCE, mac_iv, chunks
        )
        == multi_dot_twin
    )


def test_find_verified_existing_case_insensitive_on_mac_and_windows(monkeypatch, tmp_path):
    from megapull.core import download_verify as dv

    monkeypatch.setattr(dv.sys, "platform", "darwin")
    data = b"case check" * 64
    chunks = list(iter_chunks(len(data)))
    mac_iv = _mac_iv_for(data)

    actual = tmp_path / "Photo (1).JPG"
    actual.write_bytes(data)
    hit = find_verified_existing(tmp_path / "photo.jpg", len(data), AES_KEY, NONCE, mac_iv, chunks)
    assert hit == actual


def test_folder_non_matching_same_size_is_not_hashed_twice(monkeypatch, tmp_path):
    from megapull.core import download_verify as dv

    cdn = FakeCdn(size=64_000)
    dest = tmp_path / "movie.bin"
    dest.write_bytes(bytes([cdn.plaintext[0] ^ 0xFF]) + cdn.plaintext[1:])

    verify_calls = 0
    real_verify = dv._verify_file_on_disk

    def counting_verify(*args, **kwargs):
        nonlocal verify_calls
        verify_calls += 1
        return real_verify(*args, **kwargs)

    monkeypatch.setattr(dv, "_verify_file_on_disk", counting_verify)
    monkeypatch.setattr("megapull.core.inflight.requests.get", cdn.get)

    class _StubApi:
        def request(self, *args, **kwargs):
            return {"g": "https://cdn.test/dl", "s": len(cdn.plaintext)}

    node, _ = _make_node("h1", "movie.bin", cdn.plaintext, key=cdn.aes_key, nonce=cdn.nonce)
    dl = MegaDownloader(api=_StubApi(), max_workers=2, verify_integrity=True, skip_existing=True)
    result = MegaFolderDownloader(dl)._download_owned_file("folder00", node, dest, None)

    assert result.skipped is False
    assert result.path == tmp_path / "movie (1).bin"
    # `find_verified_existing` runs once before `a: g` and is NOT repeated in `_run_download`.
    assert verify_calls == 1
