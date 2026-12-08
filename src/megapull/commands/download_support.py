"""Per-transfer execution helpers behind `megapull download`.

Split out of `download_cmd.py`, which had grown past 800 lines. Everything here
runs AFTER Click has parsed the command line: it drives one file or folder
transfer, renders progress, and reports results. The Click command itself, its
options, and link expansion stay in `download_cmd.py`.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

import click
from rich.text import Text

from ..core.errors import MegaError, TransferQuotaError
from ..core.folder_downloader import MegaFolderDownloader
from ..ui.machine_output import MachineOutput, error_code_for
from ..ui.prompts import print_error, print_skip, print_success
from ..ui.theme import SYMBOL, make_console
from ..ui.transfer_progress import TransferProgress
from ..utils.helpers import format_bytes
from ..utils.hooks import run_post_transfer_command
from ..utils.redaction import redact_link
from ..utils.selection import SelectionCancelled, parse_selection_tokens

_console = make_console()


@dataclass
class RunTally:
    """What one `download` invocation saved, for its closing summary.

    Shared by the parallel slots, so every update takes the lock.
    """

    files: int = 0
    total_bytes: int = 0
    skipped: int = 0
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def add(self, size: int, files: int = 1) -> None:
        with self._lock:
            self.files += files
            self.total_bytes += max(0, int(size or 0))

    def add_skipped(self, count: int = 1) -> None:
        with self._lock:
            self.skipped += count


def _done_line(name: str, size: int, seconds: float | None = None) -> str:
    """`name · 1.20 GB · 12.3s`."""
    parts = [name, format_bytes(size)]
    if seconds is not None:
        parts.append(f"{seconds:.1f}s")
    return " · ".join(parts)


def _skip_line(name: str, size: int) -> str:
    """`name · 1.20 GB · already complete (verified)`."""
    return f"{name} · {format_bytes(size)} · already complete (verified)"


def _folder_complete_line(downloaded: int, skipped: int, total_bytes: int) -> str:
    if skipped:
        return (
            f"Folder complete · {downloaded} downloaded, {skipped} skipped"
            f" · {format_bytes(total_bytes)}"
        )
    return f"Folder complete · {downloaded} files · {format_bytes(total_bytes)}"


def _tally_results(results, tally: RunTally | None) -> tuple[list, list, int]:
    downloaded = [r for r in results if not r.skipped]
    skipped = [r for r in results if r.skipped]
    total_bytes = sum(r.size for r in downloaded)
    if tally is not None:
        if downloaded:
            tally.add(total_bytes, files=len(downloaded))
        if skipped:
            tally.add_skipped(len(skipped))
    return downloaded, skipped, total_bytes


def _folder_progress_callbacks(
    progress: TransferProgress,
    items: dict[str, list[str]],
    machine: MachineOutput,
    name_fn: Callable[[Path], str],
):
    """The per-file progress / done / failed callbacks the two folder-download
    entry points share verbatim. They differ only in how a path becomes a
    display name - relative to the output dir for the flat view, the bare
    filename for a node inside a folder - so that is the one thing passed in.

    `items` maps each planned destination path to a FIFO queue of progress item
    keys so duplicate filenames in one folder (and verified twin matches like
    `name (1).ext`) resolve back to their manifest entry instead of leaving a
    queued row orphaned and auto-canceled on close.
    """
    lock = threading.Lock()

    def _peek_item(path: Path) -> str:
        key = str(path)
        with lock:
            queue = items.get(key)
            if not queue:
                item_id = progress.add_item(name_fn(path))
                items[key] = [item_id]
                return item_id
            return queue[0]

    def _pop_item(requested: Path, actual: Path) -> str:
        key = str(requested)
        with lock:
            queue = items.get(key)
            if queue:
                item_id = queue.pop(0)
                if not queue:
                    items.pop(key, None)
                return item_id
        return progress.add_item(name_fn(actual))

    def on_file_progress(path: Path, p):
        progress.update_item(_peek_item(path), p.bytes_done, p.total_bytes)

    def on_file_done(result):
        requested = result.requested_path or result.path
        item_id = _pop_item(requested, result.path)
        if result.path != requested:
            progress.set_item_name(item_id, name_fn(result.path))
        if result.skipped:
            progress.finish_item(item_id, "skipped")
            machine.emit(
                event="result",
                type="download",
                status="skipped",
                name=result.path.name,
                path=str(result.path),
                size=result.size,
                integrity_ok=result.integrity_ok,
            )
            return
        progress.finish_item(item_id, "complete")
        machine.emit(
            event="result",
            type="download",
            status="success",
            name=result.path.name,
            path=str(result.path),
            size=result.size,
            elapsed_seconds=round(result.elapsed_seconds, 2),
            integrity_ok=result.integrity_ok,
        )

    def on_file_failed(path: Path, exc: Exception):
        progress.finish_item(_pop_item(path, path), "failed")
        machine.emit(
            event="result",
            type="download",
            status="failed",
            name=path.name,
            path=str(path),
            error_code=error_code_for(exc),
            error=str(exc),
            quota_resets_in_seconds=getattr(exc, "time_left", None),
        )

    return on_file_progress, on_file_done, on_file_failed


log = logging.getLogger(__name__)

# Exit status when every failed item was stopped by MEGA's transfer quota: the
# caller can retry the same command once the quota resets (`--json` records
# carry `quota_resets_in_seconds`). Any other failure in the batch exits 1.
EXIT_QUOTA_EXCEEDED = 3


def _note_quota_stop(exc: BaseException, quota_stops: list[str] | None, url: str) -> None:
    if quota_stops is not None and isinstance(exc, TransferQuotaError):
        quota_stops.append(redact_link(url))


def _interactive_file_picker(output_dir: Path):
    """Build a file_filter that lists the folder's files and asks what to keep."""

    def _pick(file_jobs):
        total_size = sum(int(node.size or 0) for node, _ in file_jobs)
        _console.print()
        _console.print(
            Text(
                f"{SYMBOL['group']} Folder contains {len(file_jobs)} file(s)"
                f" · {format_bytes(total_size)}",
                style="megapull.title",
            )
        )
        for index, (node, destination) in enumerate(file_jobs, 1):
            try:
                relative = destination.relative_to(output_dir).as_posix()
            except ValueError:
                relative = destination.name
            row = Text(f"  {index:3d}  ", style="megapull.muted")
            row.append(f"{format_bytes(int(node.size or 0)):>11}  ", style="megapull.value")
            row.append(relative)  # a MEGA filename: plain text, never markup
            _console.print(row)
        while True:
            try:
                answer = click.prompt(
                    "Files to download (e.g. 1,3-5 | all | none)",
                    default="all",
                    show_default=True,
                )
            except (click.Abort, EOFError) as exc:
                # End of input is an answer: there is nobody left to ask. The
                # prompt already offers "none", and taking it is a documented
                # clean skip, so EOF goes there. It used to escape as
                # `click.Abort` - whose message is the EMPTY STRING - past the
                # command's `except SelectionCancelled` / `except MegaError`
                # and into the catch-all, which reported "Unexpected error"
                # plus a raw traceback. Reached most easily by answering
                # something invalid first: the retry re-prompts a stdin that
                # is already exhausted.
                click.echo("No answer (end of input); treating as 'none'.")
                raise SelectionCancelled() from exc
            try:
                chosen = parse_selection_tokens(answer, len(file_jobs))
            except ValueError as exc:
                click.echo(f"Invalid selection: {exc}")
                continue
            if not chosen:
                raise SelectionCancelled()
            return [job for index, job in enumerate(file_jobs, 1) if index in chosen]

    return _pick


def _run_hook_for(path: Path, run_command: str | None) -> None:
    """Run the post-transfer hook for a finished file.

    `run_command` is passed in DELIBERATELY. This used to read
    `click.get_current_context()`, which is thread-local: in a parallel
    download (`-P N`) every transfer runs on a worker thread, the context was
    None there, and the user's configured hook silently never ran.
    """
    if run_command:
        run_post_transfer_command(run_command, path)


def _download_file(
    downloader,
    url,
    output_dir,
    progress: TransferProgress,
    password=None,
    rename_to=None,
    machine: MachineOutput | None = None,
    run_command: str | None = None,
    quota_stops: list[str] | None = None,
    tally: RunTally | None = None,
) -> bool:
    machine = machine or MachineOutput(False)
    item = progress.add_item(redact_link(url), status="active")

    def on_progress(p):
        progress.update_item(item, p.bytes_done, p.total_bytes)

    try:
        result = downloader.download_link(
            url,
            output_dir,
            password=password,
            rename_to=rename_to,
            on_progress=on_progress,
        )
        progress.set_item_name(item, result.path.name)
        if result.skipped:
            progress.finish_item(item, "skipped")
            if tally is not None:
                tally.add_skipped()
            print_skip(_skip_line(result.path.name, result.size))
            machine.emit(
                event="result",
                type="download",
                status="skipped",
                name=result.path.name,
                path=str(result.path),
                size=result.size,
                integrity_ok=result.integrity_ok,
            )
            return True
        progress.update_item(item, result.size, result.size)
        progress.finish_item(item, "complete")
        if tally is not None:
            tally.add(result.size)
        print_success(_done_line(result.path.name, result.size, result.elapsed_seconds))
        machine.emit(
            event="result",
            type="download",
            status="success",
            name=result.path.name,
            path=str(result.path),
            size=result.size,
            elapsed_seconds=round(result.elapsed_seconds, 2),
            integrity_ok=result.integrity_ok,
        )
        _run_hook_for(result.path, run_command)
        return True
    except MegaError as e:
        _note_quota_stop(e, quota_stops, url)
        progress.finish_item(item, "failed")
        print_error(f"Download failed: {e}")
        machine.emit(
            event="result",
            type="download",
            status="failed",
            source=redact_link(url),
            error_code=error_code_for(e),
            error=str(e),
            quota_resets_in_seconds=getattr(e, "time_left", None),
        )
        return False
    except Exception as e:
        log.exception("Unexpected error during download")
        progress.finish_item(item, "failed")
        print_error(f"Unexpected error: {e}")
        machine.emit(
            event="result",
            type="download",
            status="failed",
            source=redact_link(url),
            error_code=error_code_for(e),
            error=str(e),
        )
        return False
    finally:
        if downloader.api is not None:
            downloader.api.close()


def _download_folder(
    downloader,
    url,
    output_dir,
    parallel_files: int = 1,
    file_filter=None,
    quiet: bool = False,
    machine: MachineOutput | None = None,
    run_command: str | None = None,
    quota_stops: list[str] | None = None,
    tally: RunTally | None = None,
) -> bool:
    machine = machine or MachineOutput(False)
    folder_dl = MegaFolderDownloader(downloader)
    items: dict[str, list[str]] = {}  # planned destination str -> FIFO progress item keys
    progress = TransferProgress(
        title=f"Folder {redact_link(url)}",
        quiet=quiet,
    )

    def _relative_name(path: Path) -> str:
        try:
            return str(path.relative_to(output_dir))
        except ValueError:
            return path.name

    def on_manifest(file_jobs):
        for node, destination in file_jobs:
            item_id = progress.add_item(_relative_name(destination), int(node.size or 0))
            items.setdefault(str(destination), []).append(item_id)

    on_file_progress, on_file_done, on_file_failed = _folder_progress_callbacks(
        progress, items, machine, _relative_name
    )

    try:
        with progress:
            results = folder_dl.download_folder(
                url,
                output_dir,
                on_file_done=on_file_done,
                on_folder_manifest=on_manifest,
                on_file_progress=on_file_progress,
                parallel_files=parallel_files,
                file_filter=file_filter,
                on_file_failed=on_file_failed,
            )
        downloaded, skipped, total_bytes = _tally_results(results, tally)
        print_success(_folder_complete_line(len(downloaded), len(skipped), total_bytes))
        machine.emit(
            event="summary",
            type="download",
            status="success",
            source=redact_link(url),
            files=len(downloaded),
            skipped=len(skipped) if skipped else None,
            total_bytes=total_bytes,
        )
        for result in downloaded:
            _run_hook_for(result.path, run_command)
        return True
    except SelectionCancelled:
        # Documented behavior: answering "none" skips the folder and is NOT a
        # failure (exit stays zero if nothing else failed).
        print_skip(f"Selection cancelled; skipped folder: {redact_link(url)}")
        machine.emit(event="result", type="download", status="skipped", source=redact_link(url))
        return True
    except MegaError as e:
        _note_quota_stop(e, quota_stops, url)
        print_error(f"Folder download failed: {e}")
        machine.emit(
            event="summary",
            type="download",
            status="failed",
            source=redact_link(url),
            error_code=error_code_for(e),
            error=str(e),
            quota_resets_in_seconds=getattr(e, "time_left", None),
        )
        return False
    except Exception as e:
        log.exception("Unexpected error during folder download")
        print_error(f"Unexpected error: {e}")
        machine.emit(
            event="summary",
            type="download",
            status="failed",
            source=redact_link(url),
            error_code=error_code_for(e),
            error=str(e),
        )
        return False
    finally:
        if downloader.api is not None:
            downloader.api.close()


def _download_folder_file(
    downloader,
    url,
    output_dir,
    progress: TransferProgress,
    file_filter=None,
    machine: MachineOutput | None = None,
    run_command: str | None = None,
    quota_stops: list[str] | None = None,
    tally: RunTally | None = None,
) -> bool:
    machine = machine or MachineOutput(False)
    folder_dl = MegaFolderDownloader(downloader)
    items: dict[str, list[str]] = {}

    on_file_progress, on_file_done, on_file_failed = _folder_progress_callbacks(
        progress, items, machine, lambda path: path.name
    )

    try:
        results = folder_dl.download_node_in_folder(
            url,
            output_dir,
            on_file_progress=on_file_progress,
            on_file_done=on_file_done,
            on_file_failed=on_file_failed,
            file_filter=file_filter,
        )
        result = results[0] if results else None
        if result is None:
            print_success("Folder complete · 0 files")
            return True
        downloaded, skipped, total_bytes = _tally_results(results, tally)
        if len(results) == 1:
            if result.skipped:
                print_skip(_skip_line(result.path.name, result.size))
            else:
                print_success(_done_line(result.path.name, result.size, result.elapsed_seconds))
        else:
            print_success(_folder_complete_line(len(downloaded), len(skipped), total_bytes))
        for item in downloaded:
            _run_hook_for(item.path, run_command)
        return True
    except SelectionCancelled:
        print_skip(f"Selection cancelled; skipped folder node: {redact_link(url)}")
        machine.emit(event="result", type="download", status="skipped", source=redact_link(url))
        return True
    except MegaError as e:
        _note_quota_stop(e, quota_stops, url)
        print_error(f"Download failed: {e}")
        machine.emit(
            event="result",
            type="download",
            status="failed",
            source=redact_link(url),
            error_code=error_code_for(e),
            error=str(e),
            quota_resets_in_seconds=getattr(e, "time_left", None),
        )
        return False
    except Exception as e:
        log.exception("Unexpected error during folder-file download")
        print_error(f"Unexpected error: {e}")
        machine.emit(
            event="result",
            type="download",
            status="failed",
            source=redact_link(url),
            error_code=error_code_for(e),
            error=str(e),
        )
        return False
    finally:
        if downloader.api is not None:
            downloader.api.close()
