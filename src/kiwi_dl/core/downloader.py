"""Multi-threaded MEGA file downloader with resume and integrity checking.

The downloader:
1. Resolves a public link (or owned file handle) to a CDN URL and file key.
2. Splits the file into MEGA-style variable-size chunks.
3. Spawns `max_workers` threads that pull chunks in parallel using HTTP Range.
4. Each thread decrypts its chunk with AES-CTR, computes the chunk CBC-MAC,
   writes the plaintext to the destination file with `pwrite`, and records
   completion in the state file.
5. After all chunks complete, the per-chunk MACs are combined into the file
   MAC and verified against the MAC embedded in the file key.

CDN URLs returned by MEGA are time-limited. If a chunk request fails with one
of the "URL expired" responses (403, 410), the downloader transparently
re-fetches a fresh URL via the supplied resolver and retries. HTTP 509 is not
one of them: it is the exit IP's transfer quota, raised as `TransferQuotaError`.

This module is the entry point and owns the orchestration: quota recovery, CDN
URL generation state, the destination claim, the worker pool, and the
completion gate. The pieces it drives live next door and are re-exported here
so the public surface is unchanged:

* `download_source`    - link -> CDN URL, key, destination, refresh resolver
* `download_transport` - one chunk over the wire (guards, decrypt, write, MAC)
* `download_verify`    - declared-size refusal, resume-state match, file MAC
"""

from __future__ import annotations

import logging
import math
import socket
import threading
import time
import weakref
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path

import requests

from ..proxy.quota_router import ChunkRouter, Route, RouteAgain, SmartProxyPolicy
from ..utils.helpers import available_disk_space, claim_destination, release_destination
from ..utils.speed import RollingSpeedMeter, make_limiter
from .api import default_user_agent, sever_inflight_api
from .chunks import Chunk, iter_chunks
from .download_source import resolve_download_source
from .download_transport import CdnUrlExpired, fetch_chunk
from .download_verify import (
    DeclaredSizeError,
    InsufficientDiskSpaceError,
    _validate_declared_size,
    _verify_file_on_disk,
    find_verified_existing,
    is_usable_download_state,
)
from .errors import (
    IntegrityError,
    QuotaError,
    RetryableTransferError,
    TransferCancelled,
    TransferError,
    TransferQuotaError,
    format_time_left,
)
from .inflight import InFlightRequests
from .progress_ticker import progress_ticker
from .state import (
    STATE_FORMAT_VERSION,
    TransferState,
    clear_state,
    load_state,
    save_state,
    snapshot_state,
    state_path_for,
    unrecognized_state_version,
)

log = logging.getLogger(__name__)

# While quota-blocked, a worker re-tries the direct route (one cheap request)
# at most this often, so a quota that comes back is noticed within a minute.
QUOTA_RECHECK_SECONDS = 60

# Bounded exponential backoff for transient chunk errors (2s, 4s, 8s, 16s, 30s...).
# `_chunk_retry_delay` is read at call time so tests can zero out sleeps cleanly.
CHUNK_RETRY_ATTEMPTS = 8


def _chunk_retry_delay(attempt: int) -> float:
    return min(30.0, float(2 * (2**attempt)))


__all__ = [
    "CdnUrlExpired",
    "DeclaredSizeError",
    "DownloadProgress",
    "DownloadResult",
    "InsufficientDiskSpaceError",
    "MegaDownloader",
]


@dataclass
class DownloadProgress:
    """Progress info passed to the progress callback."""

    bytes_done: int
    total_bytes: int
    chunks_done: int
    total_chunks: int
    speed_bps: float


@dataclass
class DownloadResult:
    """Outcome of a completed download."""

    path: Path
    size: int
    elapsed_seconds: float
    integrity_ok: bool
    skipped: bool = False
    requested_path: Path | None = None


def _is_transient_chunk_failure(exc: BaseException) -> bool:
    """An ALLOWLIST: retry only what a later attempt can plausibly survive.

    Two iterations of this predicate were denylists. The first matched the
    `TransferError` BASE class, so every deterministic refusal that subclasses
    it was replayed eight times with exponential backoff. The second excluded
    `NonRetryableTransferError` and then still matched the base - better, but
    it kept the wrong default: anything new is retryable until someone
    remembers to opt out, and a short read or a fixed 4xx never opted out.

    Naming what MAY be retried flips that. A deterministic failure has to be
    added here on purpose to be replayed, which is the safe direction: the
    cost of wrongly not retrying is one honest error, the cost of wrongly
    retrying is minutes of backoff hiding a settled answer.
    """
    return isinstance(
        exc,
        (
            requests.ConnectionError,
            requests.Timeout,
            # Mid-chunk TCP drops (urllib3 ProtocolError / IncompleteRead) are
            # raised as ChunkedEncodingError, which does not subclass
            # ConnectionError.
            requests.exceptions.ChunkedEncodingError,
            # The URL is refreshed and the chunk genuinely can succeed next try.
            CdnUrlExpired,
            # 5xx only; `download_transport` raises the non-retryable type
            # for a fixed 4xx and for length/protocol mismatches.
            RetryableTransferError,
        ),
    )


# Every downloader alive in this process, for `MegaDownloader.stop_all`.
_live_downloaders: weakref.WeakSet[MegaDownloader] = weakref.WeakSet()
_live_lock = threading.Lock()


def _local_route_fingerprint() -> str | None:
    """The local address the OS would use to reach the internet, or None.

    `connect()` on a DATAGRAM socket transmits nothing: it only asks the kernel
    to pick a route and bind a source address. The destination is 192.0.2.0/24
    (TEST-NET-1, the documentation range), which is never routed anywhere. So
    this costs no packet, no DNS lookup and no third party - unlike a "what is
    my IP" service, which would answer more precisely at the price of telling a
    host the user never chose that they are downloading right now. This project
    already refuses to contact link-supplied hosts for that same class of
    reason, so one is not added here.

    The trade is deliberate and one-sided in the safe direction: this sees the
    LOCAL end of the route, so a change is proof the route changed, but the
    absence of a change proves nothing. A VPN reconnect, a redial or an
    interface swap is caught; a public IP that changes behind NAT (router
    reboot) stays invisible and waits the backoff out exactly as before.
    """
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
            probe.connect(("192.0.2.1", 9))
            return str(probe.getsockname()[0])
    except OSError:
        return None


class MegaDownloader:
    """Multi-threaded downloader for one MEGA file."""

    def __init__(
        self,
        api,  # MegaAPIClient
        max_workers: int = 8,
        speed_limit_kbps: float = 0,
        verify_integrity: bool = True,
        timeout: int = 60,
        proxies: dict[str, str] | None = None,
        proxy_pool=None,  # SmartProxyPool | None
        force_proxy: bool = False,
        quota_wait_seconds: int = 0,
        quota_max_wait_loops: int = 0,
        keep_state_files_on_error: bool = True,
        overwrite: bool = False,
        skip_existing: bool = True,
        limiter=None,  # Shared TokenBucket for aggregate command caps
        auto_resume: bool = True,
        user_agent: str | None = None,
        smart_proxy: SmartProxyPolicy | None = None,
    ):
        self.api = api
        self.max_workers = max(1, max_workers)
        self.verify_integrity = verify_integrity
        self.timeout = timeout
        self.proxies = proxies
        # Smart proxy pool: if set, each chunk request picks a proxy from
        # the pool (preferring healthy ones) and reports success/failure
        # back so the pool can cool down or promote entries.
        self.proxy_pool = proxy_pool
        self.force_proxy = force_proxy
        # Chunk routing (see proxy/quota_router.py): direct first, the pool
        # once a 509 opens the command's proxy window. One policy is shared
        # by every download of a command; the router's per-worker state is
        # this download's own.
        self.smart_proxy = (
            smart_proxy
            if smart_proxy is not None
            else SmartProxyPolicy(proxy_pool, strict=force_proxy)
        )
        self._router = ChunkRouter(self.smart_proxy, static=proxies)
        # When a shared limiter is supplied, all downloaders of one command
        # drain the same bucket, so `speed_limit_kbps` acts as an aggregate
        # cap instead of multiplying per parallel file.
        self.limiter = limiter if limiter is not None else make_limiter(speed_limit_kbps)
        self.auto_resume = auto_resume
        self.user_agent = user_agent or default_user_agent()
        # Quota recovery: when the upstream returns -17/-24, the wrapper around
        # download_link sleeps up to quota_max_wait_loops × quota_wait_seconds.
        self.quota_wait_seconds = quota_wait_seconds
        self.quota_max_wait_loops = quota_max_wait_loops
        self.keep_state_files_on_error = keep_state_files_on_error
        # When False (default), an existing destination that is NOT a resumable
        # continuation of this exact transfer is never truncated; a unique name
        # is chosen instead. --overwrite forces in-place replacement.
        self.overwrite = overwrite
        self.skip_existing = skip_existing
        self._stop_event = threading.Event()
        # The chunk requests on the wire, which `stop` cuts off: a slow proxy
        # otherwise held a stopped worker for up to its read timeout.
        self._inflight = InFlightRequests(self._stop_event)
        self._lock = threading.Lock()
        self._url_refresh_lock = threading.Lock()
        self._bytes_done = 0
        self._chunks_done = 0
        self._start_time = 0.0
        # Rolling window meter: reports the CURRENT transfer rate (recent
        # bytes over a short window), not the lifetime average. Re-seeded at
        # the start of every download so resumed bytes never inflate it.
        self._speed_meter = RollingSpeedMeter(window=5.0)

        # CDN URL state (shared across workers; refreshed on expiry)
        self._cdn_url_lock = threading.Lock()
        self._cdn_url: str = ""
        # Bumped each time the URL is refreshed or a new download starts, never
        # reset: the router, which outlives one download, compares them.
        self._url_generation = 0
        self._url_resolver: Callable[[], str] | None = None

        with _live_lock:
            _live_downloaders.add(self)

    def clone(self, *, api=None) -> MegaDownloader:
        """Return an independent downloader sharing policy, pool, and limiter."""
        return MegaDownloader(
            api=api if api is not None else self.api,
            max_workers=self.max_workers,
            verify_integrity=self.verify_integrity,
            timeout=self.timeout,
            proxies=self.proxies,
            proxy_pool=self.proxy_pool,
            force_proxy=self.force_proxy,
            quota_wait_seconds=self.quota_wait_seconds,
            quota_max_wait_loops=self.quota_max_wait_loops,
            keep_state_files_on_error=self.keep_state_files_on_error,
            overwrite=self.overwrite,
            skip_existing=self.skip_existing,
            limiter=self.limiter,
            auto_resume=self.auto_resume,
            user_agent=self.user_agent,
            smart_proxy=self.smart_proxy,
        )

    def stop(self) -> None:
        """Signal all worker threads to stop, and cut off the requests they wait on.

        Every stop goes through here, the download's own included, so no
        worker is left waiting on a response after the download has stopped.
        """
        self._stop_event.set()
        self._inflight.cut_off()

    @classmethod
    def stop_all(cls) -> None:
        """Stop every download in this process - what Ctrl-C means.

        The interrupt itself reaches only the main thread. A parallel or folder
        download runs each file on a worker thread whose own chunk workers
        never see it, so without this they carried on to the end of the file
        while the main thread waited for them.
        """
        with _live_lock:
            live = list(_live_downloaders)
        for downloader in live:
            downloader.stop()
        # API calls are shared, not per-download: a worker refreshing a CDN
        # URL, or a folder walk listing its files, sits in a blocked read on
        # the session that only severing ends.
        sever_inflight_api()

    # ------------------------------------------------------------------
    # Quota recovery
    # ------------------------------------------------------------------
    def _get_with_quota_wait(self, fn):
        """Call `fn()` retrying on EOVERQUOTA, cutting the wait short when the
        route can change.

        A quota block belongs to the exit IP that hit it, not to the clock, so
        sleeping the full backoff on a route that is known to be blocked is the
        one thing that cannot help. Two cheap local signals shorten it:

        * a configured proxy pool with an available entry is worth ONE
          immediate retry - the next request re-selects through
          `ProxySelector`, so it can leave the blocked route. Exactly one, so a
          single-proxy pool cannot burn the whole attempt budget in a blink;
        * the local route changing during the wait (see `_wait_out_quota`).

        Neither adds an attempt or a second of sleep: both only ever REMOVE
        waiting from the same bounded `quota_max_wait_loops x
        quota_wait_seconds` budget.
        """
        attempts = max(1, self.quota_max_wait_loops or 1)
        escalated = False
        for i in range(attempts):
            try:
                return fn()
            except QuotaError as exc:
                wait = self.quota_wait_seconds
                if wait <= 0 or i == attempts - 1 or self._stop_event.is_set():
                    raise
                if not escalated and self._pool_route_available():
                    escalated = True
                    log.warning(
                        "MEGA quota exceeded (%s); retrying through the proxy pool "
                        "instead of waiting %ds (%d/%d)",
                        exc,
                        wait,
                        i + 1,
                        attempts,
                    )
                    continue
                log.warning(
                    "MEGA quota exceeded (%s); waiting %ds before retry (%d/%d)",
                    exc,
                    wait,
                    i + 1,
                    attempts,
                )
                self._wait_out_quota(wait)
                if self._stop_event.is_set():
                    raise
        # Unreachable but keeps type checkers happy
        raise QuotaError(message="Quota recovery exhausted")

    def _pool_route_available(self) -> bool:
        """True when the pool still holds an entry it could hand the next try."""
        pool = self.proxy_pool
        return pool is not None and any(entry.is_available for entry in pool.list())

    def _wait_out_quota(self, wait: float) -> bool:
        """Sleep up to `wait` seconds, waking early on cancel or a route change.

        Returns True when it woke because the local route changed.

        The route is re-read on the tick the stop event already needs, so
        detection costs one local syscall every second and no extra wakeups. A
        probe that fails mid-wait returns None and is NOT treated as a change;
        no baseline at all disables detection entirely.
        """
        route = _local_route_fingerprint()
        slept = 0
        while slept < wait and not self._stop_event.is_set():
            time.sleep(min(1.0, wait - slept))
            slept += 1
            if route is not None and _local_route_fingerprint() not in (None, route):
                log.info("Local route changed during the quota wait; retrying now")
                return True
        return False

    def _on_direct_quota(self, route: Route, time_left: int | None, generation: int) -> None:
        """A chunk sent direct got 509. Return to retry it; raise to stop.

        The first 509 on the direct route opens the command's proxy window, and
        the retry goes through the pool. A 509 that no proxy can take over - no
        pool, or this request went direct because the pool had nothing left -
        is a quota block: it is waited out a minute at a time, for as long as
        it takes or until the command's quota budget is spent, when the
        download stops with the reset time. A route change during the wait
        ends it and closes the window.

        Either way the URL is replaced first: the one that got the 509 answers
        403 from then on (observed live), and letting each retry find that out
        would spend the chunk's retry attempts on refreshes.
        """
        policy = self.smart_proxy
        if policy.pool is not None and not route.fallback:
            policy.open_window(time_left)
            self._replace_quota_burned_url(generation)
            return

        left = policy.budget_left()
        if left <= 0 or self._stop_event.is_set():
            if policy.pool is None:
                why = "no proxy pool is configured to take over"
            else:
                why = "every proxy in the pool is banned or failing"
            if policy.budget_seconds:
                why += (
                    f", and the quota budget of {format_time_left(policy.budget_seconds)} is spent"
                )
            # The quota is the exit IP's: every other chunk of this download
            # would only collect the same 509, so stop them before they ask.
            self.stop()
            raise TransferQuotaError(
                time_left=time_left, message=f"{TransferQuotaError(time_left)}; {why}"
            )

        self._replace_quota_burned_url(generation)
        wait = min(left, QUOTA_RECHECK_SECONDS, time_left or QUOTA_RECHECK_SECONDS)
        if policy.wait_notice_due():
            resets = (
                f"MEGA says it resets in about {format_time_left(time_left)}"
                if time_left is not None
                else "MEGA did not say when it resets"
            )
            limit = "" if math.isinf(left) else f" up to {format_time_left(round(left))} more"
            log.warning(
                "MEGA transfer quota exceeded and no proxy can take over; waiting%s for it "
                "to come back, retrying every minute (%s). Ctrl-C stops; the same command "
                "resumes.",
                limit,
                resets,
            )
        else:
            log.debug("Still waiting for MEGA's transfer quota; retrying in %ds", round(wait))
        with policy.blocked():
            if self._wait_out_quota(wait):
                policy.close_window()

    # ------------------------------------------------------------------
    # URL refresh helpers
    # ------------------------------------------------------------------
    def _replace_quota_burned_url(self, generation: int) -> None:
        if self._url_resolver is not None:
            self._refresh_url(generation, why="the URL that got the 509 is refused from now on")

    def _current_url(self) -> tuple[str, int]:
        with self._cdn_url_lock:
            return self._cdn_url, self._url_generation

    def _refresh_url(self, seen_generation: int, why: str = "CDN URL expired") -> str:
        """Refresh the CDN URL if no other worker has already done so."""
        with self._cdn_url_lock:
            if self._url_generation != seen_generation:
                return self._cdn_url
            if not self._url_resolver:
                raise TransferError(message="CDN URL expired and no resolver available")
            resolver = self._url_resolver

        with self._url_refresh_lock:
            with self._cdn_url_lock:
                if self._url_generation != seen_generation:
                    return self._cdn_url

            log.info("%s; refreshing via resolver", why)
            fresh_url = resolver()
            with self._cdn_url_lock:
                if self._url_generation == seen_generation:
                    self._cdn_url = fresh_url
                    self._url_generation += 1
                return self._cdn_url

    # ------------------------------------------------------------------
    # Public entry point: download from a public link
    # ------------------------------------------------------------------
    def download_link(
        self,
        url: str,
        output_dir: Path,
        password: str | None = None,
        rename_to: str | None = None,
        on_progress: Callable[[DownloadProgress], None] | None = None,
    ) -> DownloadResult:
        """Download a single MEGA public file link to `output_dir`."""
        resolved = resolve_download_source(self, url, output_dir, password, rename_to)
        return self._run_download(
            cdn_url=resolved.cdn_url,
            file_size=resolved.file_size,
            aes_key=resolved.aes_key,
            nonce=resolved.nonce,
            mac_iv_a32=resolved.mac_iv_a32,
            destination=resolved.destination,
            source=url,
            on_progress=on_progress,
            url_resolver=resolved.url_resolver,
        )

    # ------------------------------------------------------------------
    # Core download loop
    # ------------------------------------------------------------------
    def _try_skip_existing(
        self,
        destination: Path,
        file_size: int,
        aes_key: bytes,
        nonce: bytes,
        mac_iv_a32: list[int],
        all_chunks: list[Chunk] | None = None,
    ) -> DownloadResult | None:
        """Return a skipped DownloadResult if a MAC-verified copy already exists."""
        if not (self.skip_existing and self.verify_integrity and not self.overwrite):
            return None
        chunks = all_chunks if all_chunks is not None else list(iter_chunks(file_size))
        existing = find_verified_existing(
            destination, file_size, aes_key, nonce, mac_iv_a32, chunks
        )
        if existing is None:
            return None
        log.info("Skipping %s: already complete and MAC-verified on disk", existing.name)
        return DownloadResult(
            path=existing,
            size=file_size,
            elapsed_seconds=0.0,
            integrity_ok=True,
            skipped=True,
            requested_path=destination,
        )

    def _run_download(
        self,
        cdn_url: str,
        # `object`, not `int`: this is the size the REMOTE claims, and the
        # first statement below is what turns it into a trusted int. Declaring
        # it `int` here asserted the very thing the validation exists to prove.
        file_size: object,
        aes_key: bytes,
        nonce: bytes,
        mac_iv_a32: list[int],
        destination: Path,
        source: str,
        on_progress: Callable[[DownloadProgress], None] | None,
        url_resolver: Callable[[], str] | None = None,
        check_existing: bool = True,
    ) -> DownloadResult:
        # Every download path funnels through here, so the size claim is checked
        # once, at the only place that is guaranteed to run before the chunk
        # plan is built.
        file_size = _validate_declared_size(file_size)

        # Configure the URL state for workers
        with self._cdn_url_lock:
            self._cdn_url = cdn_url
            self._url_generation += 1
            self._url_resolver = url_resolver

        all_chunks = list(iter_chunks(file_size))

        if check_existing:
            skipped = self._try_skip_existing(
                destination, file_size, aes_key, nonce, mac_iv_a32, all_chunks
            )
            if skipped is not None:
                return skipped

        # Atomically reserve the final destination before any worker starts:
        # one reserved path (and therefore one state file) belongs to exactly
        # one transfer, even when parallel links carry identical or
        # sanitization/truncation-colliding names. An existing file is reused
        # only when it is a resumable continuation of this exact transfer;
        # otherwise a unique name inside the already-contained directory is
        # claimed (or the file is replaced under --overwrite).
        requested = destination
        destination = claim_destination(
            requested,
            overwrite=self.overwrite,
            is_resumable=lambda p: self._is_usable_download_state(
                state=load_state(p),
                destination=p,
                source=source,
                file_size=file_size,
                aes_key=aes_key,
                nonce=nonce,
                all_chunks=all_chunks,
            ),
        )
        if destination != requested:
            log.info(
                "Destination already exists or is in use; writing to unique path %s instead",
                destination.name,
            )
        finished = False
        try:
            result = self._run_claimed_download(
                file_size=file_size,
                aes_key=aes_key,
                nonce=nonce,
                mac_iv_a32=mac_iv_a32,
                destination=destination,
                source=source,
                on_progress=on_progress,
                all_chunks=all_chunks,
            )
            result.requested_path = requested
            finished = True
            return result
        finally:
            # A finished download leaves only its file. Anything else keeps
            # the `.mbclaim` for the resume that will claim this name again.
            release_destination(destination, remove_claim=finished)

    def _run_claimed_download(
        self,
        file_size: int,
        aes_key: bytes,
        nonce: bytes,
        mac_iv_a32: list[int],
        destination: Path,
        source: str,
        on_progress: Callable[[DownloadProgress], None] | None,
        all_chunks: list[Chunk],
    ) -> DownloadResult:
        # Load existing state for resume
        # Written as resume-or-fresh rather than assign-then-maybe-replace so
        # `state` is a TransferState from here on: the old shape left it
        # Optional for the whole function and every later use had to be
        # re-proven, which the type checker could not do and a reader had to.
        loaded = load_state(destination) if self.auto_resume else None
        if loaded is not None and self._is_usable_download_state(
            state=loaded,
            destination=destination,
            source=source,
            file_size=file_size,
            aes_key=aes_key,
            nonce=nonce,
            all_chunks=all_chunks,
        ):
            state = loaded
        else:
            # A state file from a version we do not understand is left ALONE:
            # deleting it would lose a newer client's resume progress, so refuse
            # rather than clear. `load_state` already declined to resume it.
            other_version = unrecognized_state_version(destination)
            if other_version is not None:
                raise TransferError(
                    message=(
                        f"Resume state for this file is format version {other_version}, but this "
                        f"client uses {STATE_FORMAT_VERSION}. Refusing to delete it. Move "
                        f"{state_path_for(destination).name} aside or download to another path."
                    )
                )
            # Whatever is on disk lost: it is unloadable, unusable, or resume is
            # off. Leaving it there let its `revision` outrank every snapshot of
            # the fresh state below (which starts at 0), so `save_state` dropped
            # them all at debug level and the download persisted no resume state.
            clear_state(destination)
            state = TransferState(
                transfer_type="download",
                source=source,
                destination=str(destination),
                total_size=file_size,
                metadata={
                    "aes_key": aes_key.hex(),
                    "nonce": nonce.hex(),
                },
            )

        # Pre-allocate the destination file with the final size. Ask the
        # filesystem first: `truncate` to a size that does not fit either fails
        # with a bare ENOSPC deep inside a worker or (on a sparse filesystem)
        # succeeds and fails much later, mid-transfer, with the disk full.
        # `not destination.exists()` is in the condition even when the sizes
        # agree (a zero-byte download must still be CREATED).
        already = destination.stat().st_size if destination.exists() else 0
        if already != file_size or not destination.exists():
            needed = max(0, file_size - already)
            free = available_disk_space(destination.parent)
            if free < needed:
                raise InsufficientDiskSpaceError(
                    message=(
                        f"Not enough free space for {destination.name}: need {needed} bytes, "
                        f"{free} available on {destination.parent}"
                    )
                )
            # Append mode extends a partial file to the final size WITHOUT
            # destroying the bytes the resume state vouches for - an `wb` open
            # here zeroed them on every resume and only the MAC-check re-fetch
            # of the whole transfer ever masked it. A file larger than the
            # transfer is trimmed to it, keeping the bytes a chunk may skip.
            with open(destination, "ab") as f:
                f.truncate(file_size)

        pending = [c for c in all_chunks if not state.is_chunk_done(c.index)]
        self._bytes_done = sum(c.size for c in all_chunks if state.is_chunk_done(c.index))
        self._chunks_done = len(all_chunks) - len(pending)
        self._start_time = time.monotonic()
        self._stop_event.clear()
        # Fresh meter per download; the baseline sample is the resumed byte
        # count, so the reported speed measures only NEW bytes this session.
        self._speed_meter = RollingSpeedMeter(window=5.0)
        self._speed_meter.update(self._bytes_done)

        log.info(
            "Downloading %s (%d bytes, %d chunks, %d already done)",
            destination.name,
            file_size,
            len(all_chunks),
            self._chunks_done,
        )

        # Progress ticker: report progress on a steady clock instead of once
        # per completed future in submission order. fut.result() below blocks
        # on the FIRST unfinished future, so submission-order callbacks arrive
        # in late bursts; a timed reporter keeps bytes/speed/ETA flowing the
        # moment chunks land, and the rolling meter reports the CURRENT rate
        # (the old ``bytes_done / total_elapsed`` was a lifetime average that
        # also counted resumed bytes, wildly overstating speed after resume).
        def _emit_progress() -> None:
            if on_progress is None:
                return
            bytes_done, chunks_done = self._progress_snapshot()
            on_progress(
                DownloadProgress(
                    bytes_done=bytes_done,
                    total_bytes=file_size,
                    chunks_done=chunks_done,
                    total_chunks=len(all_chunks),
                    speed_bps=self._speed_meter.current(),
                )
            )

        self._fetch_chunks(
            pending,
            aes_key,
            nonce,
            destination,
            state,
            all_chunks,
            _emit_progress if on_progress else None,
        )

        # Integrity check
        integrity_ok = True
        if self.verify_integrity:
            integrity_ok = self._verify_integrity(
                all_chunks, aes_key, nonce, mac_iv_a32, destination
            )
            if not integrity_ok and self._refetch_proxied_chunks(
                all_chunks,
                aes_key,
                nonce,
                destination,
                state,
                _emit_progress if on_progress else None,
            ):
                integrity_ok = self._verify_integrity(
                    all_chunks, aes_key, nonce, mac_iv_a32, destination
                )
            if not integrity_ok:
                state_path = state_path_for(destination)
                if self.keep_state_files_on_error:
                    message = (
                        "File MAC verification failed. Delete the resume state file and retry: "
                        f"{state_path}"
                    )
                else:
                    clear_state(destination)
                    message = "File MAC verification failed; resume state was removed."
                raise IntegrityError(message=message)

        # Every chunk is committed and the MAC checked out (when verifying):
        # nothing will resume this, so its state lock goes with the state.
        clear_state(destination, remove_lock=True)
        # Elapsed covers the whole operation including integrity verification.
        elapsed = time.monotonic() - self._start_time
        return DownloadResult(
            path=destination, size=file_size, elapsed_seconds=elapsed, integrity_ok=integrity_ok
        )

    def _fetch_chunks(
        self,
        chunks: list[Chunk],
        aes_key: bytes,
        nonce: bytes,
        destination: Path,
        state: TransferState,
        all_chunks: list[Chunk],
        emit_progress: Callable[[], None] | None,
    ) -> None:
        """Fetch `chunks` on the worker pool and save what committed.

        Raises unless every chunk of `all_chunks` is committed afterwards.
        """
        # Spawn workers. The pool exits (joining every worker) before the
        # ticker does, so the ticker's final emit reports 100% of the bytes.
        try:
            with (
                progress_ticker(emit_progress, "mega-progress"),
                ThreadPoolExecutor(max_workers=self.max_workers) as pool,
            ):
                futures = []
                try:
                    for chunk in chunks:
                        if self._stop_event.is_set():
                            break
                        fut = pool.submit(
                            self._download_chunk,
                            chunk,
                            aes_key,
                            nonce,
                            destination,
                            state,
                        )
                        futures.append((chunk, fut))

                    for chunk, fut in futures:
                        try:
                            fut.result()
                        except Exception as e:
                            if self._stop_event.is_set() and not isinstance(e, TransferQuotaError):
                                # Stopped from outside: an attempt cut short is
                                # not a chunk failure. The coverage check below
                                # reports the cancellation. (A quota stop sets
                                # the event itself and is reported as such.)
                                continue
                            self.stop()
                            if self.keep_state_files_on_error:
                                with self._lock:
                                    state_to_save = snapshot_state(state)
                                save_state(state_to_save)
                            else:
                                clear_state(destination)
                            log.error("Chunk %d failed: %s", chunk.index, e)
                            if isinstance(e, TransferQuotaError):
                                # Keep the type: it carries the reset time, and
                                # callers tell a quota stop from a failure by it.
                                raise
                            raise TransferError(message=f"Chunk {chunk.index} failed: {e}") from e
                except KeyboardInterrupt:
                    # Ctrl-C lands on this thread. Leaving the `with` joins the
                    # pool, and an executor runs EVERY queued task before it
                    # lets go - so a "cancelled" download used to fetch the
                    # whole rest of the file first. Stop the workers (their
                    # requests are cut off, and they wake from retry backoff)
                    # and drop the chunks that have not started.
                    self.stop()
                    for _chunk, fut in futures:
                        fut.cancel()
                    raise
        except KeyboardInterrupt:
            # The pool has joined, so `state` holds every chunk that committed;
            # without this the last few since the periodic save were lost.
            interrupted = snapshot_state(state)
            if self.keep_state_files_on_error:
                save_state(interrupted)
            else:
                clear_state(destination)
            raise
        committed = snapshot_state(state)
        save_state(committed)

        # Completion is proven by CHUNK COVERAGE, not by reaching this line.
        # Cancellation breaks out of the submission loop above, so without this
        # check a cancelled transfer fell through to clear_state() and returned
        # a successful DownloadResult - and with verify_integrity=False nothing
        # else would ever have noticed. The snapshot gives one consistent view
        # of what workers actually committed.
        missing = [c.index for c in all_chunks if not committed.is_chunk_done(c.index)]
        if missing:
            if self.keep_state_files_on_error:
                save_state(committed)  # keep what was committed
            else:
                clear_state(destination)
            if self._stop_event.is_set():
                raise TransferCancelled(
                    message=(
                        f"Download cancelled with {len(missing)} of {len(all_chunks)} "
                        "chunks still missing; resume state was kept."
                    )
                )
            raise TransferError(
                message=(
                    f"Download is incomplete: {len(missing)} of {len(all_chunks)} chunks "
                    "were never committed."
                )
            )

    def _refetch_proxied_chunks(
        self,
        all_chunks: list[Chunk],
        aes_key: bytes,
        nonce: bytes,
        destination: Path,
        state: TransferState,
        emit_progress: Callable[[], None] | None,
    ) -> bool:
        """After a failed MAC check, fetch the proxied chunks again; False if there were none.

        CDN URLs are plain http, so a proxy can hand back altered bytes and only
        the whole-file MAC will notice - with no way to tell which chunk. Direct
        chunks are trusted, so only the ones that came through proxies are
        fetched again, after every proxy that served one is banned. One round:
        the caller checks the MAC again and gives up if it still fails.
        """
        proxied = state.proxied_chunks()
        if not proxied:
            return False
        self._router.ban_fingerprints(
            set(proxied.values()), why="served chunks of a file that failed its MAC check"
        )
        redo = [c for c in all_chunks if c.index in proxied]
        log.warning(
            "File MAC check failed; fetching the %d chunk(s) that came through proxies again",
            len(redo),
        )
        with self._lock:
            state.forget_chunks(c.index for c in redo)
            self._bytes_done -= sum(c.size for c in redo)
            self._chunks_done -= len(redo)
            snapshot = snapshot_state(state)
        save_state(snapshot)
        self._fetch_chunks(redo, aes_key, nonce, destination, state, all_chunks, emit_progress)
        return True

    def _is_usable_download_state(
        self,
        state: TransferState | None,
        destination: Path,
        source: str,
        file_size: int,
        aes_key: bytes,
        nonce: bytes,
        all_chunks: list[Chunk],
    ) -> bool:
        """Return True only when a resume state matches this exact transfer."""
        return is_usable_download_state(
            auto_resume=self.auto_resume,
            state=state,
            destination=destination,
            source=source,
            file_size=file_size,
            aes_key=aes_key,
            nonce=nonce,
            all_chunks=all_chunks,
        )

    def _download_chunk(
        self,
        chunk: Chunk,
        aes_key: bytes,
        nonce: bytes,
        destination: Path,
        state: TransferState,
    ) -> None:
        """Download one chunk, decrypt, write, MAC, update state.

        The retry policy is declared here; the per-attempt body lives in
        `download_transport.fetch_chunk`.
        """
        for attempt in range(CHUNK_RETRY_ATTEMPTS):
            try:
                # Changing route is not a fault: a proxy that failed is benched
                # by the router and the chunk retried at once, outside the retry
                # budget. The loop ends because every proxy a worker gives up on
                # is banned or excluded, an exhausted pool sends it direct, and
                # a refused direct attempt either waits for the quota or raises.
                while True:
                    try:
                        fetch_chunk(self, chunk, aes_key, nonce, destination, state)
                        return
                    except RouteAgain:
                        if self._stop_event.is_set():
                            return
            except Exception as exc:
                if (
                    not _is_transient_chunk_failure(exc)
                    or self._stop_event.is_set()
                    or attempt + 1 >= CHUNK_RETRY_ATTEMPTS
                ):
                    raise
                delay = _chunk_retry_delay(attempt)
                if delay > 0:
                    self._stop_event.wait(delay)
                if self._stop_event.is_set():
                    return

    def _verify_integrity(
        self,
        all_chunks: list[Chunk],
        aes_key: bytes,
        nonce: bytes,
        mac_iv_a32: list[int],
        destination: Path,
    ) -> bool:
        """Re-MAC the file on disk and compare against the expected file MAC."""
        return _verify_file_on_disk(all_chunks, aes_key, nonce, mac_iv_a32, destination)

    def _progress_snapshot(self) -> tuple[int, int]:
        with self._lock:
            return self._bytes_done, self._chunks_done
