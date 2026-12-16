# Copyright (C) 2026 mbrennwa
# SPDX-License-Identifier: GPL-3.0-or-later AND LicenseRef-MIT-EvolutionMCP
#
# EDS/Camel glue derived from EvolutionMCP (MIT) — see LICENSES/LicenseRef-MIT-EvolutionMCP.txt

"""EDS SourceRegistry + Camel session.

Mail I/O threading
------------------
Blocking Camel calls must run on the dedicated mail I/O thread
(``post.mail.io_thread``).  :class:`MailService` is the facade: GTK must call
named job methods (``submit_interactive`` / ``submit_front`` /
``submit_background`` / ``submit_job`` / ``*_async``).  Internals still use
``get_mail_io_thread().run_sync`` / ``submit``.  UI code must not call
``get_mail_io_thread`` or ``run_sync`` from the GTK thread.

Phase 2 (#435): ``submit_job`` carries epic lane + optional same-folder lock.
M365 background STATUS may run on ``post-graph-http`` (Soup), not Camel.
"""

from __future__ import annotations

import logging
import os
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from collections.abc import Iterable, Iterator
from typing import Any, Literal, NoReturn, Sequence, Callable

FolderIndexSource = Literal["memory", "disk_cache", "local", "server"]

import gi

gi.require_version("Camel", "1.2")
gi.require_version("EDataServer", "1.2")
gi.require_version("Gio", "2.0")

from gi.repository import Camel, EDataServer, GLib, Gio

from . import correspondent_cache
from . import folder_index_cache
from . import folder_role_cache
from . import folder_role_registry
from . import folder_status_cache
from . import graph_folder_counts
from . import graph_messages
from .lane_dispatch import (
    EpicLane,
    default_queue_for_lane,
    folder_job_lock,
    gmail_camel_overlap_enabled,
    graph_http_worker,
)
from .camel_runtime import (
    AccountCamelRuntime,
    CamelHelperBusy,
    CamelHelperError,
    CamelHelperTimeout,
    CamelRuntimePool,
    camel_helpers_enabled,
)
from .account_cache_gc import drop_orphan_account_caches
from .evolution_cache_path import (
    cached_rfc822_candidates,
    first_nonempty_path,
)
from .helpers import (
    _folder_field,
    message_info_to_dict,
    message_is_read_unflagged,
    message_is_unread,
    paginate_messages,
    sort_messages_newest_first,
    walk_folder_info,
)
from .accounts import (
    BUILTIN_LOCAL_UID,
    EDS_LOCAL_DISPLAY_NAME,
    LOCAL_BACKENDS,
    MailAccount,
    POST_LOCAL_ACCOUNT_UID,
    compose_from_accounts,
    ensure_post_local_mail_transport,
    is_builtin_local_store_empty,
    read_local_mail_config,
    should_list_local_account,
)
from .camel_util import (
    camel_uid_is_binary,
    camel_uid_to_api,
    camel_uid_list,
    folder_get_message_info,
    folder_get_uids,
    folder_get_unread_count,
    folder_search_all_uids,
    folder_search_uids,
    normalize_camel_uid,
)
from .message_flags import (
    apply_message_flags as _apply_message_flags,
    apply_message_flagged as _apply_message_flagged,
    mark_message_seen as _mark_message_seen,
    message_info_is_flagged as _message_info_is_flagged,
    persist_folder_flags as _persist_folder_flags,
)
from .local_delivery import all_recipients_local, can_deliver_locally, deliver_local_message
from .io_thread import get_mail_io_thread, is_mail_io_thread, run_on_mail_thread
from .outbox_lock import OUTBOX_ITEM_BUSY, OutboxLock
from .queue_attachments import MissingQueuedAttachment
from .send_errors import (
    ACCOUNT_TURNED_OFF,
    MESSAGE_QUEUED,
    SENT_COPY_NOT_SAVED,
    SYSTEM_MAIL_EXTERNAL_RECIPIENTS,
    TIMEOUT_RETRY_LIMIT,
    AttachmentMissing,
    OutboxItemBusy,
    SendDeferred,
    SendError,
    SendQueued,
    SendRejected,
    SendTimedOut,
    SentCopyNotFiled,
    timed_out_too_often_error,
    format_outbox_failure_toast,
    format_sent_copy_failure_toast,
    is_permanent_send_error,
    POSTPONE_LIMIT_SECONDS,
    postponed_too_long_error,
    server_rejection_error,
    user_send_error_message,
)
from .draft_queue import (
    QueuedDraft,
    add_draft_removal,
    count_queued_drafts,
    enqueue_draft,
    is_queued_draft_id,
    list_draft_removals,
    list_queued_drafts,
    load_queued_draft,
    load_queued_draft_attachments,
    pending_draft_removal_uids,
    record_uploaded_draft,
    remove_draft_removal,
    remove_queued_draft,
    resolve_draft_uid,
)
from .operation_queue import (
    MAX_OPERATION_ATTEMPTS,
    OperationType,
    QueuedOperation,
    claim_queued_operation,
    coalesce_or_enqueue_operation,
    count_queued_operations,
    enqueue_operation,
    list_queued_operations,
    release_flush_lease,
    release_flush_leases_for_account,
    remove_queued_operation,
    remove_uids_from_queued_operations,
)
from . import pending_removals as pending_removals_store
from .network_errors import (
    HELPER_BUSY_MESSAGE,
    MESSAGE_NOT_CACHED_SIGN_IN,
    TOKEN_EXPIRED_FOLDER_MESSAGE,
    is_network_unavailable_error,
    is_queueable_network_error,
    is_sign_in_required_error,
    is_timeout_error,
    log_mail_error,
)
from .send_queue import (
    QueuedOutboundMessage,
    enqueue_outbound_message,
    is_outbound_due_for_retry,
    is_outbound_parked,
    is_outbound_ready_to_send,
    list_queued_outbound_messages,
    load_queued_attachments,
    load_queued_outbound_message,
    mark_outbound_submitted,
    park_outbound_message,
    queued_send_size,
    remember_outbound_mime_identifiers,
    set_outbound_postponed_since,
    set_outbound_retry_pending,
    set_outbound_timeout_count,
    remove_queued_outbound_message,
    set_outbound_sent_copy_error,
)
from post.preferences import get_show_evolution_local
from .account_status import AccountConnectHealth, AccountTransferState
from .auth import (
    GoaAttentionMonitor,
    GoaEnsureOutcome,
    PasswordPromptCallback,
    authenticate_service_sync,
    authentication_failed_error,
    ensure_goa_credentials,
    goa_account_ids,
    open_gnome_online_accounts,
    source_uses_goa,
)
from .compose import (
    ComposeAttachment,
    addresses_to_internet_address,
    build_draft_mime_message,
    build_plain_mime_message,
    OutboundMimeIdentifiers,
    new_outbound_mime_identifiers,
    normalize_references_header,
    read_compose_attachments_from_message,
)
from .correspondents import (
    Correspondent,
    aggregate_correspondents,
    collect_correspondents,
    folder_feeds_correspondents,
)
from .folders import (
    apply_folder_roles,
    configured_folder_roles,
    find_archive_folder,
    find_drafts_folder,
    find_folder_by_type,
    find_sent_folder,
    find_trash_folder,
    folder_can_contain_messages,
    folder_name_from_uri,
    folder_roles_from_setup,
    guess_inbox_name,
    is_post_local_folder,
    is_post_outbox_folder,
    is_sent_folder_name,
    is_virtual_folder,
    validate_folder_display_name,
)
from post.preferences import get_account_user_online
from .message_list_state import (
    HEAVY_FOLDER_INDEX_BATCH_SIZE,
    apply_folder_index_envelope_to_row,
    exclude_moved_provisional_messages,
    find_folder_index_sibling_uids,
    folder_index_covers_identities,
    folder_index_headers_disagree,
    MESSAGE_LIST_UI_BIND_CAP,
    is_heavy_folder_name,
    is_moved_provisional,
    is_trash_or_junk_folder_name,
    merge_folder_index_envelope,
    offline_folder_priority,
    prune_orphan_folder_index_uids,
    prune_stale_folder_index_uids,
    union_folder_index_messages,
    upsert_folder_index_by_identity,
)
from .fetch_policy import (
    background_fetch_allowed,
    BACKGROUND_FETCH_MAX_BYTES,
    fetch_timeout_seconds,
    format_size,
    MESSAGE_READ_MAX_SECONDS,
)
from .offline_settings import (
    account_is_user_offline,
    apply_offline_settings_to_store,
    apply_offline_sync_to_folder,
)
from .offline_sync import (
    OfflineBodySyncCoordinator,
    OfflineSyncProgress,
    sort_dates_for_uids,
    OFFLINE_DOWNSYNC_TIMEOUT_SECONDS,
    ARRIVAL_PREFETCH_TIMEOUT_SECONDS,
)
from .search import (
    MessageSearchQuery,
    SearchCompleteCallback,
    SearchErrorCallback,
    SearchFilterProgress,
    SearchMatchCallback,
    SearchIncompleteViewCallback,
    SearchPartialFailureCallback,
    SearchProgressCallback,
    SEARCH_MATCH_BATCH_SIZE,
    SearchTerm,
    annotate_search_match,
    query_requires_body_scan,
    query_to_sexp_part,
)
from .search_debug import search_trace, search_trace_timer

log = logging.getLogger(__name__)

# Delivery errors rebuilt from the account helper's reply (#580).
_HELPER_DELIVERY_ERRORS: dict[str, type[Exception]] = {
    cls.__name__: cls
    for cls in (
        SendError,
        SendQueued,
        SendDeferred,
        SendRejected,
        SendTimedOut,
        OutboxItemBusy,
        AttachmentMissing,
        SentCopyNotFiled,
        ValueError,
        FileNotFoundError,
    )
}

# EDS also lists RSS feeds, search folders, etc. as "Mail Account" sources.
_SKIP_BACKENDS = frozenset({"rss", "vfolder"})
DEFAULT_MESSAGE_PAGE_SIZE = 50
_SEND_TIMEOUT_SECONDS = 30
# The time a send may take grows with its size, so that a large attachment on
# a slow uplink is not cut off every time (#604). Post gets no progress
# reports from the send call, so the limit is a fixed budget for the size.
_SEND_TIMEOUT_BASE_SECONDS = 60
_SEND_MIN_BYTES_PER_SECOND = 16 * 1024
_SEND_TIMEOUT_MAX_SECONDS = 30 * 60
# Slack on top of a send for filing the Sent copy and the helper round trip.
_SEND_CALL_SLACK_SECONDS = _SEND_TIMEOUT_SECONDS + 30.0

# A folder downsync slower than this is logged with its timings (#623).
_SLOW_DOWNSYNC_SECONDS = 10.0


def send_timeout_seconds(size_bytes: int) -> float:
    """How long a send of *size_bytes* may take before it is given up (#604)."""
    return min(
        _SEND_TIMEOUT_MAX_SECONDS,
        _SEND_TIMEOUT_BASE_SECONDS + size_bytes / _SEND_MIN_BYTES_PER_SECOND,
    )
_DRAFT_TIMEOUT_SECONDS = 30
# Camel transfer_messages_to_sync can hang on M365 after Graph already moved
# the message. Bound the call and soft-succeed when source UIDs are gone.
_TRANSFER_TIMEOUT_SECONDS = 45
# Post-transfer synchronize/refresh must not pin the mail I/O thread forever
# after Camel has already moved messages (M365 Graph can hang here).
_TRANSFER_POST_TIMEOUT_SECONDS = 30
# Per-folder refresh_info_sync / store FolderInfo REFRESH for sidebar counts
# must not pin a Camel worker forever (#197, #210).
_FOLDER_STATS_TIMEOUT_SECONDS = 15
# A send whose copy the server files in Sent leaves the local Sent summary
# behind. Refresh it twice: the server may take a few seconds to file the copy
# (#622).
# Refresh one folder that is not open every so often, so list, search and
# counts do not fall behind the server (#624). The open folder is polled.
# A folder whose offline download hit the helper limit waits this long (#623).
_DOWNSYNC_COOLDOWN_SECONDS = 3600.0
# A server refresh while loading a folder stops after this long and the folder
# is shown from the local summary (#622). The helper call that runs it gets a
# longer limit, so the refresh ends on its own instead of the helper being killed.
_SERVER_REFRESH_LIMIT_SECONDS = 150.0
_SERVER_REFRESH_CALL_TIMEOUT_SECONDS = 210.0
_BACKGROUND_REFRESH_INTERVAL_SECONDS = 120.0
_BACKGROUND_REFRESH_TIMEOUT_SECONDS = 30
_SENT_REFRESH_DELAYS_SECONDS = (10.0, 60.0)
_SENT_REFRESH_TIMEOUT_SECONDS = 30
# Refreshes of one folder closer together than this are folded into one.
_SENT_REFRESH_MIN_GAP_SECONDS = 5.0
# Bound get_message_sync so revoked GOA tokens cannot leave the reader hung (#341).
_MESSAGE_READ_TIMEOUT_SECONDS = 30
# Helper cancel scopes / op kinds (#537). Reads register as ``read`` so that
# only another read (scope ``all``) can abort them, never an automatic folder
# load (scope ``background``).
HELPER_OP_BACKGROUND = "background"
HELPER_OP_READ = "read"
CANCEL_SCOPE_ALL = "all"
CANCEL_SCOPE_BACKGROUND = "background"
# Interactive read waits this long for the helper lock, then the reader shows
# an error. The call that holds the lock keeps running (#494). The holder is
# one queued operation at most (#549), so this matches a single body read.
_INTERACTIVE_HELPER_WAIT_SECONDS = float(_MESSAGE_READ_TIMEOUT_SECONDS)
# The folder count poll asks a helper for an OAuth token. It gives up after this
# long on a helper busy with a download instead of holding up the next accounts
# (#587).
_COUNT_POLL_HELPER_WAIT_SECONDS = 3.0
# The queue flush waits at most this long for interactive helper work before it
# takes the lock for its next operation (#549).
_FLUSH_YIELD_MAX_SECONDS = 30.0
_FLUSH_YIELD_POLL_SECONDS = 0.1
# A flush pass stops after this many hard-failed operations: one dead action is
# skipped (#605), but many failing in a row point at the server, not the queue.
_FLUSH_MAX_HARD_FAILURES_PER_PASS = 2
# Helper RPCs that must preempt offline downsync and count as interactive (#482).
# A local-only folder list waits this long for a busy helper before it is
# answered from the local copy (#549). Long enough that an idle helper answers
# normally, short enough that Loading never lingers.
_LOCAL_LIST_WAIT_SECONDS = 3.0
# A folder search cancelled by a message read is run again this often (#609).
_SEARCH_CANCEL_RETRIES = 2
_LOCAL_LIST_PEEK_SECONDS = 3.0
_INTERACTIVE_HELPER_METHODS = frozenset(
    {
        "read_message",
        "read_attachment_data",
        "read_compose_attachment_payloads",
    }
)
# Network reconnect set_online_sync per store (#400). Same order as GOA
# EnsureCredentials so one dead OAuth account cannot pin a Camel worker / GTK.
_NETWORK_RECONNECT_TIMEOUT_SECONDS = 15
# Stay below Camel IMAPx MAX_UIDSET_ITEMS (100) to avoid spurious uidset warnings
# in evolution-data-server 3.56 when batching UID MOVE/COPY commands.
_TRANSFER_MESSAGE_BATCH_SIZE = 50
# After Graph move, dest ``refresh_info`` can hang (#189). For a small
# interactive archive, a short dest refresh is enough to learn dest RestIds
# (#404). Bulk Archive All must not wait on a 29k-folder refresh.
_TRANSFER_DEST_REFRESH_TIMEOUT_SECONDS = 8
_TRANSFER_DEST_RESOLVE_MAX = 20
# Undo of a move that already reached the server refreshes the destination to
# find the messages again (#592). The user is waiting, so allow longer.
_UNDO_DEST_REFRESH_TIMEOUT_SECONDS = 30
_TRANSFER_DEST_SYNC_MAX = 20
# Everything after a successful move (summary prune, learning destination UIDs,
# fetching their bodies) is best-effort. It shares this one budget and is
# cancellable by foreground work, so a stalled server cannot hold the account
# helper long after the move itself finished (#549).
_TRANSFER_TAIL_TIMEOUT_SECONDS = 15
# A pending-removal marker with no queued operation behind it is dropped once
# it is this old (#549).
_ORPHAN_PENDING_MIN_AGE_SECONDS = 120.0


def _int_or_unknown(value: Any) -> int:
    """Return ``value`` as int, or -1 when it is missing or not a number."""
    try:
        return int(value)
    except (TypeError, ValueError):
        return -1


def _run_on_gtk_thread(callback: Callable[[], None]) -> bool:
    callback()
    return False


def _invoke_job_done(
    on_done: Callable[[Any, BaseException | None], Any],
    value: Any,
    error: BaseException | None,
) -> bool:
    """GTK idle wrapper for MailService async jobs (#425)."""
    on_done(value, error)
    return False


class MessageUnavailableReason:
    VANISHED = "vanished"
    NOT_CACHED_OFFLINE = "not_cached_offline"
    NOT_CACHED_SIGN_IN = "not_cached_sign_in"
    NOT_FETCHABLE_YET = "not_fetchable_yet"
    # The server did not deliver the body within the size-scaled limit (#537).
    # This is a slow or stalled transfer, not "no network".
    READ_TIMEOUT = "read_timeout"
    # A newer interactive read took over the helper; the result is stale.
    SUPERSEDED = "superseded"
    # The helper stayed busy with another call (for example a queue flush) for
    # the whole wait. The server was not contacted, so this is not a timeout (#549).
    HELPER_BUSY = "helper_busy"


class SearchCancelled(RuntimeError):
    """A folder search was cancelled before it finished (#609).

    Raised instead of returning an empty result, so a cancelled folder is not
    read as "no matches". The helper sends the class name as ``error_type``.
    """


class MessageNotAvailableError(LookupError):
    """Raised when Camel reports a listed UID is no longer fetchable."""

    def __init__(
        self,
        message_uid: str,
        folder_name: str | None = None,
        *,
        reason: str = MessageUnavailableReason.VANISHED,
        size_bytes: int | None = None,
    ) -> None:
        self.message_uid = message_uid
        self.folder_name = folder_name
        self.reason = reason
        self.size_bytes = size_bytes
        super().__init__(message_uid)

    def user_message(self) -> str:
        if self.reason == MessageUnavailableReason.READ_TIMEOUT:
            size = format_size(self.size_bytes)
            detail = f" ({size})" if size else ""
            return (
                f"The server did not deliver this message{detail} in time. "
                "Select it again to retry."
            )
        if self.reason == MessageUnavailableReason.HELPER_BUSY:
            return HELPER_BUSY_MESSAGE
        if self.reason == MessageUnavailableReason.SUPERSEDED:
            return "Loading was interrupted. Select the message again."
        if self.reason == MessageUnavailableReason.NOT_CACHED_OFFLINE:
            return (
                "This message isn't available offline yet. "
                "Connect to download it."
            )
        if self.reason == MessageUnavailableReason.NOT_CACHED_SIGN_IN:
            return MESSAGE_NOT_CACHED_SIGN_IN
        if self.reason == MessageUnavailableReason.NOT_FETCHABLE_YET:
            return (
                "This message's content hasn't finished downloading. "
                "Try opening it again in a moment."
            )
        return "This message is no longer available."


def _created_folder_full_name(
    info: Any, parent_folder_name: str | None, display_name: str
) -> str:
    """Full name of a folder that ``create_folder_sync`` has just created.

    CamelFolderInfo is a struct, so ``full_name`` is a field, not a method. On
    IMAP it can hold only the last part of the name (``Child`` instead of
    ``Parent/Child``), so it is used only if it lies under the parent (#572).
    """
    expected = f"{parent_folder_name}/{display_name}" if parent_folder_name else display_name
    reported = _folder_field(info, "get_full_name", "full_name")
    if not reported:
        return expected
    if parent_folder_name and not reported.startswith(f"{parent_folder_name}/"):
        return expected
    return reported


def _merge_heavy_folder_status_into_tree(
    account_uid: str, folders: list[dict]
) -> list[dict]:
    """Apply STATUS high-water; blank summary-sized heavy-folder totals (#208)."""
    merged: list[dict] = []
    for folder in folders:
        item = dict(folder)
        name = item.get("full_name")
        if isinstance(name, str) and is_heavy_folder_name(name):
            unread = int(item.get("unread", -1))
            total = int(item.get("total", -1))
            # list_folders without REFRESH is untrusted (often Camel summary).
            folder_status_cache.observe(
                account_uid, name, unread, total, trusted=False
            )
            kept_unread, kept_total = folder_status_cache.resolve_sidebar(
                account_uid, name, unread, total
            )
            item["unread"] = kept_unread
            item["total"] = kept_total
        merged.append(item)
    return merged


def _apply_heavy_status_high_water(
    account_uid: str, stats: dict[str, tuple[int, int]]
) -> dict[str, tuple[int, int]]:
    """Merge store FolderInfo REFRESH counts into grow-only STATUS high-water."""
    out: dict[str, tuple[int, int]] = {}
    for name, (unread, total) in stats.items():
        if is_heavy_folder_name(name):
            local_indexed: int | None = None
            cached = folder_index_cache.load(account_uid, name)
            if cached is not None:
                local_indexed = len(cached[0])
            # Scrub poisoned summary-echo high-water before merging.
            if local_indexed is not None:
                folder_status_cache.scrub_if_summary_echo(
                    account_uid, name, local_indexed
                )
            folder_status_cache.observe(
                account_uid,
                name,
                unread,
                total,
                trusted=True,
                local_indexed=local_indexed,
            )
            out[name] = folder_status_cache.resolve_sidebar(
                account_uid, name, unread, total
            )
        else:
            out[name] = (unread, total)
    return out


@dataclass
class _FolderMessageIndex:
    messages: list[dict]
    unread: int
    total: int
    # True only when the folder is known to hold no messages. An empty list on
    # its own may be a failed open or a summary that has not loaded yet.
    confirmed_empty: bool = False
    # False when a server refresh was asked for but did not finish, so the
    # index holds only the local summary (#622).
    refreshed: bool = True


def _heavy_progress_from_helper(raw: Any) -> "HeavyFolderIndexProgress":
    """Rebuild a progress value returned by the helper as a summary page."""
    if isinstance(raw, HeavyFolderIndexProgress):
        return raw
    if not isinstance(raw, dict):
        return HeavyFolderIndexProgress(
            messages=[], unread=-1, total=-1, done=True
        )
    messages = raw.get("messages") or []
    remaps = raw.get("uid_remaps") or {}
    cursor = raw.get("cursor") or {}
    indexed = raw.get("indexed")
    return HeavyFolderIndexProgress(
        messages=list(messages) if isinstance(messages, list) else [],
        unread=int(raw["unread"]) if raw.get("unread") is not None else -1,
        total=int(raw["total"]) if raw.get("total") is not None else -1,
        done=bool(raw.get("done")),
        cursor=dict(cursor) if isinstance(cursor, dict) else {},
        uid_remaps={
            str(key): str(value)
            for key, value in remaps.items()
        }
        if isinstance(remaps, dict)
        else {},
        indexed=int(indexed) if isinstance(indexed, int) else -1,
        warning=raw.get("warning") if isinstance(raw.get("warning"), str) else "",
    )


@dataclass
class HeavyFolderIndexProgress:
    """One slice of a preemptible heavy-folder header index (#208)."""

    messages: list[dict]
    unread: int
    total: int
    done: bool
    cursor: dict[str, Any] = field(default_factory=dict)
    # RestId remaps from identity upsert (old UID → new UID) for UI selection (#267).
    uid_remaps: dict[str, str] = field(default_factory=dict)
    # Summary rows known to Camel. ``messages`` may be only the newest page (#513).
    indexed: int = -1
    # Nonfatal discovery failure; cached rows and normal refresh remain usable.
    warning: str = ""


# Heavy-folder Graph refresh follows Evolution's model: run refresh_info to
# completion (full M365 delta). Soft-cancelling mid-flight often yields zero
# new UIDs. Cancel only when leaving the folder (#208).
# Log a heartbeat while waiting on Graph so post.log shows live progress (#208).
_HEAVY_FOLDER_REFRESH_HEARTBEAT_SECONDS = 2.0
# After a successful refresh that adds no new UIDs, retry with
# prepare_content_refresh this many times before giving up (#208).
_HEAVY_FOLDER_REFRESH_STALL_LIMIT = 8
# One completed refresh_info per slice, then materialize and return to the UI.
_HEAVY_FOLDER_REFRESH_PAGES_PER_SLICE = 1
_HEAVY_FOLDER_REFRESH_SLICE_BUDGET_SECONDS = 960.0
# One slice may use the whole budget, then materialize new headers. The
# default 120s helper watchdog kills that call and stops Archive growth.
_HEAVY_FOLDER_INDEX_IPC_TIMEOUT = (
    _HEAVY_FOLDER_REFRESH_SLICE_BUDGET_SECONDS + 180.0
)
# Skip prepare_content_refresh once the local index is already substantial —
# resetting M365 sync state throws away progress (#208).
_HEAVY_FOLDER_PREPARE_MIN_INDEXED = 500
# Camel summary clearly short of Graph/STATUS total → incomplete delta (#208).
# Mid-refresh ``new=0`` here is usually a full-delta rewalk of known UIDs, not a
# hang. Empty refresh finishes while still behind → force prepare + keep alive.
_HEAVY_FOLDER_INCOMPLETE_CAMEL_GAP = 100
# Cap how often we clear the M365 delta link while still behind (#208).
_HEAVY_FOLDER_INCOMPLETE_PREPARE_LIMIT = 3
# How often to re-publish Syncing progress during a silent rewalk (#208).
_HEAVY_FOLDER_REWALK_PROGRESS_SECONDS = 10.0
# Sparse INFO while a large Archive sync is healthy (#208) — not every heartbeat.
_HEAVY_FOLDER_INFO_PROGRESS_UID_STEP = 1000

# Monotonic id so request → arrive → index → list lines can be grepped together.
_heavy_pipeline_seq = 0


def _next_heavy_pipeline_id() -> str:
    global _heavy_pipeline_seq
    _heavy_pipeline_seq += 1
    return f"hf{_heavy_pipeline_seq}"


def _log_heavy_pipeline(
    stage: str,
    account_uid: str,
    folder_name: str,
    *,
    pipeline_id: str,
    level: int = logging.DEBUG,
    **fields: Any,
) -> None:
    """Structured Archive/Trash/Junk pipeline logs (#208).

    Default is DEBUG so normal runs do not flood ``post.log``. Callers pass
    ``level=logging.INFO`` for sparse milestones (request start, incomplete
    keep-alive). Stages:
      request — Post asked Camel/Graph for more headers (``refresh_info``)
      arrive  — Camel summary UID count grew (server data landed locally)
      index   — Post folder-index gained header rows
      list    — Gtk message list bind/append (see ``visible`` for UX expectation)
    """
    parts = [
        f"{key}={value}"
        for key, value in fields.items()
        if value is not None
    ]
    suffix = (" " + " ".join(parts)) if parts else ""
    log.log(
        level,
        "Heavy-folder pipeline stage=%s id=%s %s/%s%s",
        stage,
        pipeline_id,
        account_uid,
        folder_name,
        suffix,
    )


def _folder_index_is_cacheable(index: _FolderMessageIndex) -> bool:
    if index.total <= 0:
        return True
    return len(index.messages) >= index.total


_INBOX_FOLDER_ALIASES = ("INBOX", "Inbox", "inbox")


def _inbox_folder_name_aliases(folder_name: str) -> tuple[str, ...]:
    """Try the requested spelling first, then Inbox/INBOX variants.

    Preferring a larger alias count first can open a leftover ``INBOX``
    summary and hide the live M365 ``Inbox`` (#432).
    """
    if folder_name not in _INBOX_FOLDER_ALIASES:
        return (folder_name,)
    others = tuple(name for name in _INBOX_FOLDER_ALIASES if name != folder_name)
    return (folder_name,) + others


def _should_save_heavy_folder_index(
    messages: list[dict],
    existing: tuple[list[dict], int, int] | None,
) -> bool:
    """Grow-only: save incomplete heavy indexes when larger than disk (#208).

    Also allow a smaller list when it only collapses duplicate RestIds for the
    same logical messages (#267).
    """
    if existing is None:
        return bool(messages)
    if len(messages) > len(existing[0]):
        return True
    if len(messages) < len(existing[0]):
        return folder_index_covers_identities(messages, existing[0])
    return False


def _record_folder_index_uid_remap(
    uid_remaps: dict[str, str],
    replaced_uid: str | None,
    new_uid: str,
) -> None:
    if not replaced_uid or not new_uid or replaced_uid == new_uid:
        return
    for old_uid, current in list(uid_remaps.items()):
        if current == replaced_uid:
            uid_remaps[old_uid] = new_uid
    uid_remaps[replaced_uid] = new_uid


def _upsert_message_into_folder_index(
    by_uid: dict[str, dict],
    message: dict,
    *,
    prefer_uids: set[str] | None = None,
    uid_remaps: dict[str, str] | None = None,
    by_identity: dict[str, str] | None = None,
) -> str | None:
    """Identity-keyed upsert for heavy-folder ``by_uid`` (#267)."""
    replaced = upsert_folder_index_by_identity(
        by_uid,
        message,
        prefer_uids=prefer_uids,
        by_identity=by_identity,
    )
    if uid_remaps is not None:
        _record_folder_index_uid_remap(
            uid_remaps, replaced, str(message.get("uid") or "")
        )
    return replaced


def _heavy_folder_camel_behind_server(camel_uids: int, known_total: int) -> bool:
    """True when Camel summary is clearly short of server STATUS (#208).

    Interrupted M365 deltas leave Archive with thousands of local UIDs, an empty
    or stale delta link, and Graph ``totalItemCount`` still much larger. A full
    ``refresh_info`` then rewalks known headers with ``new=0`` for a long time
    before UID count grows again.

    An empty summary against any positive server total is always behind
    (#536). Trash/Junk with under 100 server messages sat below the gap, so the
    one-shot rebuild never ran and the list stayed empty. The gap only guards
    a non-empty summary from refreshing forever.
    """
    if known_total <= 0:
        return False
    if camel_uids <= 0:
        return True
    return (known_total - camel_uids) >= _HEAVY_FOLDER_INCOMPLETE_CAMEL_GAP


def _heavy_folder_catastrophic_camel_wipe(
    camel_uids_before: int, camel_uids_after: int
) -> bool:
    """True when refresh emptied a previously populated Camel summary.

    IMAP ``refresh_info`` / ``prepare_content_refresh`` can clear ``folders.db``
    and finish with ``camel_uids=0`` while folder-index + STATUS still show
    thousands of messages. Incomplete-delta keep-alive then force-prepares and
    re-refreshes every few hundred ms, which never rebuilds UIDs and blocks
    message reads (INVALID_UID / not-fetchable-yet).
    """
    return (
        camel_uids_before >= _HEAVY_FOLDER_INCOMPLETE_CAMEL_GAP
        and camel_uids_after <= 0
    )


def _read_unflagged_uids(index: _FolderMessageIndex) -> list[str]:
    return [
        message["uid"]
        for message in index.messages
        if message.get("uid") and message_is_read_unflagged(message)
    ]


# Camel providers that authenticate via session OAuth (not IMAP password).
_OAUTH_SERVICE_MECHANISMS = frozenset({"XOAUTH2", "Microsoft365"})


AuthOutcomeCallback = Callable[[str, bool], None]

# Filter types Camel asks for when new mail arrives (camel-folder.c).
_CAMEL_INBOX_FILTER_TYPES = frozenset({"incoming", "junktest"})


class MailSession(Camel.Session):
    """Camel session: OAuth via ESource, password auth for IMAP/SMTP."""

    __gtype_name__ = "PostMailSession"

    def __init__(
        self,
        registry: EDataServer.SourceRegistry,
        password_prompt: PasswordPromptCallback | None = None,
        on_auth_outcome: AuthOutcomeCallback | None = None,
        **kwargs,
    ):
        super().__init__(**kwargs)
        self._registry = registry
        self._password_prompt = password_prompt
        self._on_auth_outcome = on_auth_outcome

    def set_password_prompt(self, callback: PasswordPromptCallback | None) -> None:
        self._password_prompt = callback

    def set_auth_outcome_callback(
        self, callback: AuthOutcomeCallback | None
    ) -> None:
        self._on_auth_outcome = callback

    def do_get_filter_driver(self, type, for_folder=None):
        """Camel needs this method (a missing one crashed message reads).

        Post has no mail filters, so Camel's inbox filtering (``incoming``,
        ``junktest``) gets no driver. With one, Camel froze the folder for a
        filtering job that never finished in an account helper, and the
        Inbox reported no further changes (#659).
        """
        if type in _CAMEL_INBOX_FILTER_TYPES:
            return None
        return Camel.FilterDriver.new(self)

    def _credential_source(self, service) -> EDataServer.Source | None:
        """Account ESource for a Camel service (matches Evolution's EMailSession)."""
        return self._registry.ref_source(service.get_uid())

    def _report_auth_outcome(self, service_uid: str, success: bool) -> None:
        if self._on_auth_outcome is not None:
            self._on_auth_outcome(service_uid, success)

    def do_authenticate_sync(self, service, mechanism=None, cancellable=None):
        """Password auth for IMAP/SMTP; OAuth for XOAUTH2 / Microsoft 365 providers."""
        service_uid = service.get_uid()
        if mechanism in _OAUTH_SERVICE_MECHANISMS:
            result = service.authenticate_sync(mechanism, cancellable)
            ok = result == Camel.AuthenticationResult.ACCEPTED
            self._report_auth_outcome(service_uid, ok)
            if ok:
                return True
            raise authentication_failed_error(
                f"Authentication failed for {service_uid}"
            )

        source = self._credential_source(service)
        if source is None:
            self._report_auth_outcome(service_uid, False)
            raise authentication_failed_error(
                f"No credential source for {service_uid}"
            )

        try:
            accepted = authenticate_service_sync(
                service,
                source,
                self._registry,
                mechanism,
                cancellable,
                self._password_prompt,
            )
        except GLib.Error:
            # Cancelled background loads must not be recorded as sign-in failure.
            if cancellable is not None and cancellable.is_cancelled():
                raise
            self._report_auth_outcome(service_uid, False)
            raise

        if accepted:
            self._report_auth_outcome(service_uid, True)
            return True

        log.warning(
            "Authentication failed for %s (mechanism=%s)",
            source.get_display_name(),
            mechanism,
        )
        self._report_auth_outcome(service_uid, False)
        # Camel requires a GError when authenticate_sync fails; returning False
        # alone leaves the store half-connected and skips our offline badge (#168).
        raise authentication_failed_error(
            f"Authentication failed for {source.get_display_name() or service_uid}"
        )

    def do_get_oauth2_access_token_sync(self, service, cancellable):
        """OAuth2 for Gmail, Microsoft 365, etc. (via GOA / ESource)."""
        source = self._credential_source(service)
        if source is None:
            return False, "", 0
        try:
            ok, token, expires_in = source.get_oauth2_access_token_sync(cancellable)
            if ok and token:
                return True, token, expires_in or 0
        except Exception:
            log.exception("OAuth2 failed for %s", service.get_uid())
        return False, "", 0


@dataclass
class FlushSendQueueResult:
    """Outcome of flushing the local Outbox queue."""

    sent: int = 0
    error_message: str | None = None
    failed_account_uid: str | None = None
    parked_count: int = 0
    sign_in_required: bool = False


EDS_REGISTRY_CONNECT_ERROR = (
    "Could not connect to evolution-source-registry.\n\n"
    "Is Evolution Data Server installed and your session running?"
)
EDS_REGISTRY_RECONNECT_ERROR = (
    "Could not reconnect to evolution-source-registry."
)
EDS_REGISTRY_RECONNECT_AFTER_LOCAL_ERROR = (
    "Could not reconnect to evolution-source-registry after "
    "configuring local mail transport."
)


# Set only inside a Camel helper process: pushes progress events to the UI.
_helper_event_sink: Callable[[dict[str, Any]], None] | None = None


def set_helper_event_sink(sink: Callable[[dict[str, Any]], None] | None) -> None:
    global _helper_event_sink
    _helper_event_sink = sink


def source_registry_new_sync(
    *,
    failure_message: str = EDS_REGISTRY_CONNECT_ERROR,
) -> EDataServer.SourceRegistry:
    """Return a live SourceRegistry or raise RuntimeError with *failure_message*.

    ``SourceRegistry.new_sync`` may return ``None`` or raise ``GLib.Error``
    (e.g. D-Bus timeout). Both become the same user-facing RuntimeError (#390).
    """
    try:
        registry = EDataServer.SourceRegistry.new_sync(None)
    except GLib.Error as exc:
        log.warning(
            "SourceRegistry.new_sync failed: %s",
            getattr(exc, "message", None) or exc,
        )
        raise RuntimeError(failure_message) from exc
    if registry is None:
        raise RuntimeError(failure_message)
    return registry


def _compose_attachments_from_payloads(result: Any) -> list[ComposeAttachment]:
    """Rebuild compose attachments from the helper's JSON records (#533)."""
    if not isinstance(result, list):
        raise CamelHelperError(
            "read_compose_attachment_payloads: invalid helper result"
        )
    attachments: list[ComposeAttachment] = []
    for item in result:
        if not isinstance(item, dict):
            raise CamelHelperError(
                "read_compose_attachment_payloads: invalid helper result"
            )
        filename = item.get("filename")
        mime_type = item.get("mime_type")
        data = item.get("data")
        if (
            not isinstance(filename, str)
            or not isinstance(mime_type, str)
            or not isinstance(data, (bytes, bytearray))
        ):
            raise CamelHelperError(
                "read_compose_attachment_payloads: invalid helper result"
            )
        attachments.append(
            ComposeAttachment(
                filename=filename,
                mime_type=mime_type,
                data=bytes(data),
            )
        )
    return attachments


@dataclass
class _FlushStep:
    """Outcome of flushing one queued operation (#549).

    ``attempted_id`` is ``None`` when nothing was left to try. ``stop`` ends the
    pass (network deferred); ``skip_account`` leaves the rest of
    that account's queue for later (sign-in needed, cannot contact the server).
    """

    attempted_id: str | None = None
    account_uid: str | None = None
    flushed: int = 0
    hard_failures: list[dict[str, Any]] = field(default_factory=list)
    undo_events: list[dict[str, Any]] = field(default_factory=list)
    skip_account: bool = False
    stop: bool = False

    def as_payload(self) -> dict[str, Any]:
        return {
            "attempted_id": self.attempted_id,
            "account_uid": self.account_uid,
            "flushed": self.flushed,
            "hard_failures": self.hard_failures,
            "undo_events": self.undo_events,
            "skip_account": self.skip_account,
            "stop": self.stop,
        }


@dataclass
class MailService:
    """Facade around EDS + Camel; blocking I/O is routed to the mail I/O thread."""

    registry: EDataServer.SourceRegistry
    _session: Camel.Session | None = field(default=None, init=False)
    _stores: dict[str, Camel.Store] = field(default_factory=dict, init=False)
    _transports: dict[str, Camel.Transport] = field(default_factory=dict, init=False)
    _accounts_by_uid: dict[str, MailAccount] = field(default_factory=dict, init=False)
    _folder_indexes: dict[tuple[str, str], _FolderMessageIndex] = field(
        default_factory=dict, init=False
    )
    # Set when Graph RestId recovery fetches a live sibling UID (#294).
    _recovered_read_uid: str | None = field(default=None, init=False, repr=False)
    _correspondent_indexes: dict[str, list[Correspondent]] = field(
        default_factory=dict, init=False
    )
    # Per-folder correspondent contributions backing ``_correspondent_indexes``
    # (#544).
    _correspondent_folder_stats: dict[str, dict[str, list[Correspondent]]] = field(
        default_factory=dict, init=False
    )
    # Stamp of the cache file the two maps above were loaded from or last
    # written to (#547). The file is the source of truth (the helper writes it
    # too): memory is only valid while the file still has this stamp. A key
    # with value None means "the file did not exist".
    _correspondent_stamps: dict[str, correspondent_cache.Stamp | None] = field(
        default_factory=dict, init=False
    )
    _folder_tree_cache: dict[str, list[dict]] = field(default_factory=dict, init=False)
    # Folder roles Camel reported per account while connected (#564).
    _server_folder_roles: dict[str, dict[int, str]] = field(
        default_factory=dict, init=False, repr=False
    )
    _network_available: bool = field(default=True, init=False)
    _lock: threading.RLock = field(default_factory=threading.RLock, init=False, repr=False)
    _password_prompt: PasswordPromptCallback | None = field(default=None, init=False)
    _account_connect_health: dict[str, AccountConnectHealth] = field(
        default_factory=dict, init=False, repr=False
    )
    # Guards only _account_connect_health. Camel reports sign-in outcomes from
    # its own thread while a folder call may hold _lock across the server call
    # that triggered the sign-in, so this path must not need _lock (#650).
    _connect_health_lock: threading.Lock = field(
        default_factory=threading.Lock, init=False, repr=False
    )
    # Worst EnsureCredentials outcome during one helper IPC call (#478).
    # The helper process owns the probe; the UI adopts this value so the
    # sidebar badge is not stuck on the helper's private health.
    _helper_ipc_goa_outcome: GoaEnsureOutcome | None = field(
        default=None, init=False, repr=False
    )
    # In-flight / timed-out move state for sidebar badge + fail-fast (#189).
    _account_transfer_state: dict[str, AccountTransferState] = field(
        default_factory=dict, init=False, repr=False
    )
    _account_health_changed: Callable[[str], None] | None = field(
        default=None, init=False, repr=False
    )
    _visible_attachments_changed: Callable[[str, str, str, bool], None] | None = field(
        default=None, init=False, repr=False
    )
    # Hard flush failures from the last operation-queue flush (#503 Phase 2).
    _last_flush_hard_failures: list[dict[str, Any]] = field(
        default_factory=list, init=False, repr=False
    )
    # Successful transfer flush results for move undo upgrade (#499).
    _last_flush_undo_events: list[dict[str, Any]] = field(
        default_factory=list, init=False, repr=False
    )
    _operation_flush_done: (
        Callable[[int, list[dict[str, Any]], list[dict[str, Any]]], None] | None
    ) = field(default=None, init=False, repr=False)
    _pending_mail_ops: int = field(default=0, init=False)
    _pending_mail_ops_cond: threading.Condition = field(
        default_factory=threading.Condition, init=False, repr=False
    )
    _outbound_sends_in_progress: int = field(default=0, init=False)
    _outbound_sends_cond: threading.Condition = field(
        default_factory=threading.Condition, init=False, repr=False
    )
    # Archive/move/trash transfers submitted from the UI (#189 quit safety).
    _folder_transfers_in_progress: int = field(default=0, init=False)
    _folder_transfers_cond: threading.Condition = field(
        default_factory=threading.Condition, init=False, repr=False
    )
    _flushing_operation_queue: bool = field(default=False, init=False)
    _flushing_queue_ids: set[str] = field(default_factory=set, init=False, repr=False)
    _operation_flush_scheduled: bool = field(default=False, init=False)
    _operation_flush_lock: threading.Lock = field(
        default_factory=threading.Lock, init=False, repr=False
    )
    # UIDs removed locally while waiting for helper/server flush (#462).
    # Unlisted summary UIDs a local re-read last rebuilt the index for (#659).
    _summary_uids_rebuilt_for: dict[tuple[str, str], set[str]] = field(
        default_factory=dict, init=False, repr=False
    )
    _pending_local_removals: dict[tuple[str, str], set[str]] = field(
        default_factory=dict, init=False, repr=False
    )
    _flushing_draft_queue: bool = field(default=False, init=False)
    _offline_sync: OfflineBodySyncCoordinator | None = field(
        default=None, init=False, repr=False
    )
    _mail_io_callbacks_registered: bool = field(default=False, init=False, repr=False)
    _offline_body_sync_held_accounts: set[str] = field(
        default_factory=set, init=False, repr=False
    )
    _folder_search_cancellable: Gio.Cancellable | None = field(
        default=None, init=False, repr=False
    )
    _folder_search_state_lock: threading.Lock = field(
        default_factory=threading.Lock, init=False, repr=False
    )
    # Bumped by each helper search; an older search loop stops (#609).
    _helper_search_generation: int = field(default=0, init=False, repr=False)
    _sync_setup_cancel: Callable[[], None] | None = field(
        default=None, init=False, repr=False
    )
    _sync_setup_resume: Callable[[], None] | None = field(
        default=None, init=False, repr=False
    )
    # Concurrent sidebar folder-tree loads (one per account at startup).
    # Preempt may cancel these so interactive mail work can run; registering
    # must not cancel siblings. Do not share with refresh ops — message loads
    # cancel refresh only so tree loads are not thrash-cancelled into
    # permanent "Loading folders…".
    _folder_list_cancellables: set[Gio.Cancellable] = field(
        default_factory=set, init=False, repr=False
    )
    # Folder-info REFRESH / refresh_info_sync for counts and index sync.
    # Cancelled by message loads and preempt without aborting sidebar tree loads.
    _folder_refresh_cancellables: set[Gio.Cancellable] = field(
        default_factory=set, init=False, repr=False
    )
    # Heavy-folder Graph refresh_info while Archive/etc. is open. Not cancelled
    # by sidebar count polls (cancel_folder_refresh) — only by explicit
    # cancel_heavy_folder_index_refresh when leaving the folder (#208).
    _heavy_index_refresh_cancellables: set[Gio.Cancellable] = field(
        default_factory=set, init=False, repr=False
    )
    # Survives load_id / cursor resets so we do not keep calling
    # prepare_content_refresh (which wipes M365 sync progress) (#208).
    _heavy_index_sessions: dict[tuple[str, str], dict[str, Any]] = field(
        default_factory=dict, init=False, repr=False
    )
    _folder_list_state_lock: threading.Lock = field(
        default_factory=threading.Lock, init=False, repr=False
    )
    _camel_pool: CamelRuntimePool = field(
        default_factory=CamelRuntimePool, init=False, repr=False
    )
    # When set (Camel helper process), only this account may be listed/opened (#451).
    # Folders whose last offline download hit the helper limit, with the
    # monotonic time they may be tried again (#623).
    _downsync_cooldown_until: dict[tuple[str, str], float] = field(
        default_factory=dict, init=False, repr=False
    )
    _helper_bound_account_uid: str | None = field(
        default=None, init=False, repr=False
    )
    # Accounts whose helper is being discarded on purpose (#519). The died
    # callback must not mark them not_responding or flush the old session.
    _session_discard_uids: set[str] = field(
        default_factory=set, init=False, repr=False
    )
    _goa_attention: GoaAttentionMonitor | None = field(
        default=None, init=False, repr=False
    )
    # In-flight Camel op cancellable (offline downsync) for cancel_helper_op (#482).
    _helper_op_cancellable: Gio.Cancellable | None = field(
        default=None, init=False, repr=False
    )
    # "background" (downsync / prefetch) or "read" (user-requested body fetch).
    _helper_op_kind: str = field(default="background", init=False, repr=False)
    # UI: told when a message read has to download from the server (#537).
    _message_download_listener: Callable[[str, str, str, int | None], None] | None = (
        field(default=None, init=False, repr=False)
    )
    _message_wait_listener: Callable[[str, str, str], None] | None = field(
        default=None, init=False, repr=False
    )
    _outbound_activity_listener: Callable[[bool], None] | None = field(
        default=None, init=False, repr=False
    )
    _helper_op_lock: threading.Lock = field(
        default_factory=threading.Lock, init=False, repr=False
    )
    # Folders this process has opened, with the store that served them. The
    # lock-free cached read uses these instead of opening a folder through the
    # (possibly busy) mail I/O thread (#549).
    _open_folders: dict[tuple[str, str], tuple[Any, Camel.Folder]] = field(
        default_factory=dict, init=False, repr=False
    )
    _open_folders_lock: threading.Lock = field(
        default_factory=threading.Lock, init=False, repr=False
    )
    # When this process last finished refreshing a folder's Camel summary from
    # the server (wall-clock seconds). Missing means not refreshed since this
    # process started (#622).
    _folder_refreshed_at: dict[tuple[str, str], float] = field(
        default_factory=dict, init=False, repr=False
    )
    # UI-side count of interactive helper RPCs waiting on or holding _serial (#482).
    _helper_interactive_pending: int = field(default=0, init=False, repr=False)
    _helper_interactive_lock: threading.Lock = field(
        default_factory=threading.Lock, init=False, repr=False
    )

    @property
    def offline_sync(self) -> OfflineBodySyncCoordinator:
        if self._offline_sync is None:
            self._offline_sync = OfflineBodySyncCoordinator(self)
        return self._offline_sync

    def _ensure_mail_io_callbacks(self) -> None:
        if self._mail_io_callbacks_registered:
            return
        get_mail_io_thread().set_background_preempt_callbacks(
            self._preempt_background_work,
            self._on_background_resume,
        )
        self._mail_io_callbacks_registered = True

    def _on_background_resume(self) -> None:
        self.schedule_offline_body_sync()
        self.offline_sync.resume_arrival_prefetch()
        if self._sync_setup_resume is not None:
            self._sync_setup_resume()

    def _preempt_background_work(self) -> None:
        self.cancel_folder_search()
        self.cancel_folder_refresh()
        # Cancel in-flight sidebar tree loads so interactive work is not stuck
        # behind a slow M365 get_folder_info_sync; list_folders falls back to
        # cache when available.
        self.cancel_folder_list()
        self.offline_sync.cancel_all()
        self.offline_sync.cancel_arrival_in_flight()
        if self._sync_setup_cancel is not None:
            self._sync_setup_cancel()

    def cancel_folder_list(self) -> None:
        with self._folder_list_state_lock:
            cancellables = list(self._folder_list_cancellables)
            self._folder_list_cancellables.clear()
        if cancellables:
            search_trace("folder_list_cancel", count=len(cancellables))
            for cancellable in cancellables:
                cancellable.cancel()

    def cancel_folder_refresh(self) -> None:
        """Abort folder-info REFRESH / refresh_info_sync (not sidebar tree loads).

        Does not cancel an in-flight heavy-folder Archive refresh — that would
        freeze header growth at the local summary size (#208).
        """
        with self._folder_list_state_lock:
            cancellables = list(self._folder_refresh_cancellables)
            self._folder_refresh_cancellables.clear()
        if cancellables:
            search_trace("folder_refresh_cancel", count=len(cancellables))
            for cancellable in cancellables:
                cancellable.cancel()

    def cancel_heavy_folder_index_refresh(self) -> None:
        """Abort heavy-folder Graph refresh when leaving Archive/Trash/Junk."""
        with self._folder_list_state_lock:
            cancellables = list(self._heavy_index_refresh_cancellables)
            self._heavy_index_refresh_cancellables.clear()
        for cancellable in cancellables:
            cancellable.cancel()

    def clear_heavy_folder_index_session(
        self, account_uid: str, folder_name: str
    ) -> None:
        """Drop per-folder prepare/seed flags when navigating away (#208)."""
        self._heavy_index_sessions.pop((account_uid, folder_name), None)

    def _heavy_index_session(self, account_uid: str, folder_name: str) -> dict[str, Any]:
        key = (account_uid, folder_name)
        session = self._heavy_index_sessions.get(key)
        if session is None:
            session = {
                "did_prepare_content_refresh": False,
                "status_seeded": False,
                "did_server_uid_search": False,
            }
            self._heavy_index_sessions[key] = session
        return session

    def _register_heavy_index_refresh_cancellable(
        self, cancellable: Gio.Cancellable
    ) -> None:
        with self._folder_list_state_lock:
            self._heavy_index_refresh_cancellables.add(cancellable)

    def _unregister_heavy_index_refresh_cancellable(
        self, cancellable: Gio.Cancellable
    ) -> None:
        with self._folder_list_state_lock:
            self._heavy_index_refresh_cancellables.discard(cancellable)

    def _register_folder_list_cancellable(
        self, cancellable: Gio.Cancellable
    ) -> None:
        with self._folder_list_state_lock:
            self._folder_list_cancellables.add(cancellable)

    def _unregister_folder_list_cancellable(
        self, cancellable: Gio.Cancellable
    ) -> None:
        with self._folder_list_state_lock:
            self._folder_list_cancellables.discard(cancellable)

    def _register_folder_refresh_cancellable(
        self, cancellable: Gio.Cancellable
    ) -> None:
        with self._folder_list_state_lock:
            self._folder_refresh_cancellables.add(cancellable)

    def _unregister_folder_refresh_cancellable(
        self, cancellable: Gio.Cancellable
    ) -> None:
        with self._folder_list_state_lock:
            self._folder_refresh_cancellables.discard(cancellable)

    def set_sync_setup_cancel_callback(
        self, callback: Callable[[], None] | None
    ) -> None:
        self._sync_setup_cancel = callback

    def set_sync_setup_resume_callback(
        self, callback: Callable[[], None] | None
    ) -> None:
        self._sync_setup_resume = callback
        if self._mail_io_callbacks_registered:
            get_mail_io_thread().set_background_preempt_callbacks(
                self._preempt_background_work,
                self._on_background_resume,
            )

    def cancel_folder_search(self) -> None:
        """Abort an in-flight Camel folder search so interactive reads can proceed."""
        with self._folder_search_state_lock:
            cancellable = self._folder_search_cancellable
            self._folder_search_cancellable = None
        search_trace(
            "search_cancel",
            had_cancellable=cancellable is not None,
            was_cancelled=cancellable.is_cancelled() if cancellable is not None else None,
        )
        if cancellable is not None:
            cancellable.cancel()

    def _cancel_folder_search_unlocked(self) -> None:
        with self._folder_search_state_lock:
            cancellable = self._folder_search_cancellable
            self._folder_search_cancellable = None
        if cancellable is not None:
            cancellable.cancel()

    def _begin_folder_search_unlocked(self) -> Gio.Cancellable:
        self._cancel_folder_search_unlocked()
        cancellable = Gio.Cancellable()
        with self._folder_search_state_lock:
            self._folder_search_cancellable = cancellable
        return cancellable

    def _end_folder_search_unlocked(self, cancellable: Gio.Cancellable) -> None:
        with self._folder_search_state_lock:
            if self._folder_search_cancellable is cancellable:
                self._folder_search_cancellable = None

    def is_network_available(self) -> bool:
        return self._network_available

    def account_may_contact_server(self, account_uid: str) -> bool:
        """True when this account may open a server connection.

        False when the network is down, the user took the account offline,
        or sign-in is required. Reads then use the local MIME cache (#519).
        """
        if not self._network_available:
            return False
        if not get_account_user_online(account_uid):
            return False
        if self.get_account_connect_health(account_uid) == "needs_sign_in":
            return False
        return True

    def _running_helper(self, account_uid: str) -> AccountCamelRuntime | None:
        if not camel_helpers_enabled():
            return None
        pool = self._camel_pool
        if not isinstance(pool, CamelRuntimePool):
            return None
        runtime = pool.runtime_if_any(account_uid)
        if runtime is None or not runtime.is_running():
            return None
        return runtime

    def hold_offline_body_sync(self, hold: bool, *, account_uid: str) -> None:
        """Pause or resume full-account offline body caching for one account.

        While held, that account's folder open / Archive indexing owns its Camel
        I/O; only that account's full-account backfill is paused (#407 timing,
        #449 account scope — other accounts keep crawling).
        """
        if hold:
            self._offline_body_sync_held_accounts.add(account_uid)
            self.offline_sync.cancel_account(account_uid)
        else:
            self._offline_body_sync_held_accounts.discard(account_uid)
            self.schedule_offline_body_sync(account_uid)

    def offline_body_sync_is_held(self, account_uid: str) -> bool:
        """True while this account's heavy-folder work holds its downsync (#449)."""
        return account_uid in self._offline_body_sync_held_accounts

    def schedule_offline_body_sync(self, account_uid: str | None = None) -> None:
        if self._helper_bound_account_uid is not None:
            # In an account helper: the window drives offline body sync, one
            # folder per helper call with a hard limit (the helper is killed if
            # Camel ignores the cancel). A second coordinator here ran the same
            # downloads with no limit, so an ignored cancel blocked every later
            # call until a 120 s timeout killed the helper (#623).
            return
        if account_uid is not None:
            if account_uid in self._offline_body_sync_held_accounts:
                return
            self.offline_sync.schedule_account(account_uid)
            return
        for account in self.list_accounts():
            if account.uid in self._offline_body_sync_held_accounts:
                continue
            self.offline_sync.schedule_account(account.uid)

    def schedule_arrival_body_prefetch(
        self,
        account_uid: str,
        folder_name: str,
        uids: list[str],
        *,
        sort_dates: dict[str, int] | None = None,
    ) -> None:
        """Best-effort MIME fetch for newly arrived UIDs (#372).

        Runs even while full-account offline downsync is held.
        """
        self.offline_sync.schedule_arrival_prefetch(
            account_uid,
            folder_name,
            uids,
            sort_dates=sort_dates,
        )

    def schedule_signature_clip_prefetch(
        self,
        account_uid: str,
        folder_name: str,
        uids: list[str],
    ) -> None:
        """FETCH or classify cached MIME so the paperclip matches the reader (#417).

        Runs even when offline body-sync is Off. Cached bodies classify locally
        without a network FETCH.
        """
        self.offline_sync.schedule_arrival_prefetch(
            account_uid,
            folder_name,
            uids,
            force=True,
        )

    def classify_cached_visible_attachments(
        self,
        account_uid: str,
        folder_name: str,
        message_uid: str,
        folder: Camel.Folder | None = None,
    ) -> bool | None:
        """Set ``flags.attachments`` from cached RFC822 when a body is on disk."""
        import email
        import email.policy

        from .helpers import (
            extract_attachments_from_email_message,
            has_visible_attachments,
        )

        if folder is None:
            try:
                folder = self._open_folder_unlocked(account_uid, folder_name)
            except Exception:
                log.debug(
                    "Visible-attachment classify skipped open for %s/%s",
                    account_uid,
                    folder_name,
                    exc_info=True,
                )
                return None
        if folder is None:
            return None
        try:
            api_uid = camel_uid_to_api(message_uid)
        except TypeError:
            return None
        path = self._first_cached_rfc822_path(folder, api_uid)
        if path is None:
            return None
        try:
            with open(path, "rb") as handle:
                raw = handle.read()
        except OSError:
            return None
        if not raw:
            return None
        try:
            parsed = email.message_from_bytes(raw, policy=email.policy.default)
            visible = has_visible_attachments(
                extract_attachments_from_email_message(parsed)
            )
        except Exception:
            log.debug(
                "Visible-attachment classify failed for %s",
                api_uid,
                exc_info=True,
            )
            return None
        self._update_cached_message_flags(
            account_uid, folder_name, message_uid, attachments=visible
        )
        self._notify_visible_attachments_changed(
            account_uid, folder_name, message_uid, visible
        )
        return visible

    def cancel_offline_body_sync(self, account_uid: str) -> None:
        self.offline_sync.cancel_account(account_uid)

    def refresh_offline_settings(self, account_uid: str) -> None:
        """Re-apply offline Camel settings after preference changes."""
        if is_mail_io_thread():
            self._refresh_offline_settings_unlocked(account_uid)
        else:
            get_mail_io_thread().submit(
                self._refresh_offline_settings_unlocked, account_uid
            )

    def _refresh_offline_settings_unlocked(self, account_uid: str) -> None:
        try:
            store = self._get_store_unlocked(account_uid)
        except Exception:
            log.debug(
                "Cannot refresh offline settings for %s",
                account_uid,
                exc_info=True,
            )
            return
        apply_offline_settings_to_store(store, account_uid)
        self.schedule_offline_body_sync(account_uid)

    def list_offline_downsync_folders(self, account_uid: str) -> list[str]:
        """Return folder full_names for offline body crawl (#451)."""
        if camel_helpers_enabled():
            result = self._camel_helper_call(
                "list_offline_downsync_folders",
                account_uid,
                [account_uid],
            )
            if not isinstance(result, list):
                return []
            return [str(name) for name in result if isinstance(name, str) and name]
        return run_on_mail_thread(
            self._list_offline_downsync_folders_unlocked, account_uid
        )

    def offline_downsync_folder(
        self, account_uid: str, folder_name: str, expression: str
    ) -> dict[str, Any]:
        """Downsync one folder's bodies (30s bound). JSON-safe for helpers (#451)."""
        if camel_helpers_enabled():
            key = (account_uid, folder_name)
            resume_at = self._downsync_cooldown_until.get(key)
            if resume_at is not None and time.monotonic() < resume_at:
                # Its last download ignored the cancel and cost the helper;
                # leave it for a while instead of killing the helper each round
                # (#623). Opening a message still fetches it.
                return {"status": "skipped"}
            try:
                result = self._camel_helper_call(
                    "offline_downsync_folder",
                    account_uid,
                    [account_uid, folder_name, expression],
                    timeout=OFFLINE_DOWNSYNC_TIMEOUT_SECONDS + 15.0,
                )
            except CamelHelperTimeout:
                # The helper is killed on this timeout; say which folder it was
                # working on, so the cause can be found (#623).
                log.warning(
                    "Offline downsync hit the helper limit (%.0fs) account=%s "
                    "folder=%r; the helper was killed",
                    OFFLINE_DOWNSYNC_TIMEOUT_SECONDS + 15.0,
                    account_uid[:8],
                    folder_name,
                )
                self._downsync_cooldown_until[key] = (
                    time.monotonic() + _DOWNSYNC_COOLDOWN_SECONDS
                )
                raise
            return result if isinstance(result, dict) else {"status": "failed"}
        return run_on_mail_thread(
            self._offline_downsync_folder_unlocked,
            account_uid,
            folder_name,
            expression,
        )

    def synchronize_folder_message(
        self,
        account_uid: str,
        folder_name: str,
        message_uid: str,
        *,
        force: bool = False,
        mode: str | None = None,
    ) -> dict[str, Any]:
        """Fetch one message MIME for arrival prefetch (#372 / #451)."""
        if camel_helpers_enabled():
            result = self._camel_helper_call(
                "synchronize_folder_message",
                account_uid,
                [account_uid, folder_name, message_uid],
                {"force": force, "mode": mode},
                # Safety net above the helper's size-scaled limit; expiry kills
                # the helper, so it must never be the shorter one (#537).
                timeout=(
                    MESSAGE_READ_MAX_SECONDS + 30.0
                    if force
                    else fetch_timeout_seconds(
                        BACKGROUND_FETCH_MAX_BYTES,
                        base_seconds=float(ARRIVAL_PREFETCH_TIMEOUT_SECONDS),
                    )
                    + 10.0
                ),
            )
            if not isinstance(result, dict):
                return {"status": "failed"}
            attachments = result.get("has_visible_attachments")
            if isinstance(attachments, bool):
                self._update_cached_message_flags(
                    account_uid,
                    folder_name,
                    message_uid,
                    attachments=attachments,
                )
                self._notify_visible_attachments_changed(
                    account_uid, folder_name, message_uid, attachments
                )
            return result
        return run_on_mail_thread(
            self._synchronize_folder_message_unlocked,
            account_uid,
            folder_name,
            message_uid,
            force=force,
            mode=mode,
        )

    def _list_offline_downsync_folders_unlocked(
        self, account_uid: str
    ) -> list[str]:
        try:
            store = self._get_store_unlocked(account_uid)
        except Exception:
            log.debug(
                "Skipping offline body sync for unavailable account %s",
                account_uid,
                exc_info=True,
            )
            return []

        if not isinstance(store, Camel.OfflineStore):
            return []

        folders: list[Camel.Folder] = []
        try:
            listed = store.dup_downsync_folders()
            if listed:
                folders.extend(listed)
        except Exception:
            log.debug("dup_downsync_folders failed for %s", account_uid, exc_info=True)

        if not folders:
            try:
                for folder_info in self._list_folders_unlocked(account_uid):
                    full_name = folder_info.get("full_name")
                    if not isinstance(full_name, str) or not full_name:
                        continue
                    if not folder_can_contain_messages(folder_info):
                        continue
                    folder = store.get_folder_sync(full_name, 0, None)
                    if folder is not None:
                        folders.append(folder)
            except Exception:
                log.debug(
                    "Could not list folders for offline sync on %s",
                    account_uid,
                    exc_info=True,
                )
                return []

        names: list[str] = []
        for folder in folders:
            name = folder.get_full_name() or ""
            if not name:
                continue
            names.append(name)

        def sort_key(name: str) -> tuple[int, str]:
            return (
                offline_folder_priority(name, account_uid=account_uid),
                name.lower(),
            )

        return sorted(names, key=sort_key)

    def _offline_downsync_folder_unlocked(
        self, account_uid: str, folder_name: str, expression: str
    ) -> dict[str, Any]:
        from post.preferences import effective_offline_body_sync

        call_started = time.monotonic()
        try:
            folder = self._open_folder_unlocked(account_uid, folder_name)
        except Exception:
            log.debug(
                "Offline downsync open failed for %s/%s",
                account_uid,
                folder_name,
                exc_info=True,
            )
            return {"status": "failed"}
        if folder is None or not isinstance(folder, Camel.OfflineFolder):
            return {"status": "skipped"}
        mode = effective_offline_body_sync(account_uid)
        apply_offline_sync_to_folder(folder, mode)
        if not folder.can_downsync():
            return {"status": "skipped"}

        chunk_cancellable = Gio.Cancellable()
        self._register_helper_op_cancellable(chunk_cancellable)
        stop_watch = threading.Event()

        def _watch_timeout() -> None:
            deadline = time.monotonic() + OFFLINE_DOWNSYNC_TIMEOUT_SECONDS
            while not stop_watch.is_set():
                if time.monotonic() >= deadline:
                    # Camel may not honour this; the caller kills the helper
                    # 15 s later if it does not return (#623).
                    log.warning(
                        "Offline downsync cancel requested after %.0fs "
                        "account=%s folder=%r (folder opened in %.1fs)",
                        OFFLINE_DOWNSYNC_TIMEOUT_SECONDS,
                        account_uid[:8],
                        folder_name,
                        started - call_started,
                    )
                    chunk_cancellable.cancel()
                    return
                stop_watch.wait(0.05)

        watcher = threading.Thread(
            target=_watch_timeout,
            name="post-offline-downsync-watch",
            daemon=True,
        )
        started = time.monotonic()
        watcher.start()
        try:
            folder.downsync_sync(expression, chunk_cancellable)
        except GLib.Error as exc:
            if exc.matches(Gio.io_error_quark(), Gio.IOErrorEnum.CANCELLED):
                elapsed = time.monotonic() - started
                if elapsed >= OFFLINE_DOWNSYNC_TIMEOUT_SECONDS * 0.9:
                    log.warning(
                        "Offline downsync timed out after %.1fs for folder %r "
                        "(continuing with next folder)",
                        elapsed,
                        folder_name,
                    )
                    return {"status": "timeout"}
                log.debug(
                    "Offline downsync cancelled for folder %r after %.1fs",
                    folder_name,
                    elapsed,
                )
                return {"status": "cancelled"}
            log.debug(
                "Offline downsync failed for folder %r",
                folder_name,
                exc_info=True,
            )
            return {"status": "failed"}
        except Exception:
            log.debug(
                "Offline downsync failed for folder %r",
                folder_name,
                exc_info=True,
            )
            return {"status": "failed"}
        finally:
            stop_watch.set()
            watcher.join(timeout=1.0)
            self._clear_helper_op_cancellable(chunk_cancellable)
            downsync_elapsed = time.monotonic() - started
            if downsync_elapsed > _SLOW_DOWNSYNC_SECONDS:
                log.warning(
                    "Offline downsync slow account=%s folder=%r open=%.1fs "
                    "downsync=%.1fs",
                    account_uid[:8],
                    folder_name,
                    started - call_started,
                    downsync_elapsed,
                )
        return {"status": "ok"}

    def _synchronize_folder_message_unlocked(
        self,
        account_uid: str,
        folder_name: str,
        message_uid: str,
        *,
        force: bool = False,
        mode: str | None = None,
    ) -> dict[str, Any]:
        from post.preferences import (
            OFFLINE_BODY_SYNC_OFF,
            OfflineBodySyncMode,
            effective_offline_body_sync,
        )
        from post.mail.offline_settings import message_within_offline_age

        if camel_uid_is_binary(message_uid):
            return {"status": "skipped"}
        try:
            api_uid = camel_uid_to_api(message_uid)
        except TypeError:
            return {"status": "skipped"}

        try:
            folder = self._open_folder_unlocked(account_uid, folder_name)
        except Exception:
            log.debug(
                "Arrival prefetch skipped open for %s/%s",
                account_uid,
                folder_name,
                exc_info=True,
            )
            return {"status": "failed"}
        if folder is None:
            return {"status": "failed"}

        sync_mode: OfflineBodySyncMode
        if mode is None:
            sync_mode = effective_offline_body_sync(account_uid)
        else:
            sync_mode = mode  # type: ignore[assignment]

        if not force:
            if sync_mode == OFFLINE_BODY_SYNC_OFF:
                return {"status": "skipped"}
            apply_offline_sync_to_folder(folder, sync_mode)

        try:
            cached = self._first_cached_rfc822_path(folder, api_uid) is not None
        except Exception:
            cached = False
        if cached:
            visible = self.classify_cached_visible_attachments(
                account_uid, folder_name, message_uid, folder=folder
            )
            return {
                "status": "already_cached",
                "has_visible_attachments": visible,
            }

        if not force:
            info = folder_get_message_info(folder, message_uid)
            raw = None
            if info is not None:
                getter = getattr(info, "get_date_received", None)
                sent_getter = getattr(info, "get_date_sent", None)
                raw = getter() if callable(getter) else None
                if not isinstance(raw, (int, float)) or raw <= 0:
                    raw = sent_getter() if callable(sent_getter) else None
            if not message_within_offline_age(sync_mode, raw):
                return {"status": "skipped"}

        size_bytes = self._message_size_hint(folder, message_uid)
        if not force and not background_fetch_allowed(size_bytes):
            # Big bodies are fetched when the user opens them; a background
            # fetch would pin this account's single helper (#537).
            log.debug(
                "Arrival prefetch skipped for %s: %s exceeds background limit",
                api_uid,
                format_size(size_bytes),
            )
            return {"status": "skipped"}
        prefetch_limit = fetch_timeout_seconds(
            size_bytes, base_seconds=float(ARRIVAL_PREFETCH_TIMEOUT_SECONDS)
        )

        fetch_cancellable = Gio.Cancellable()
        self._register_helper_op_cancellable(fetch_cancellable)
        stop_watch = threading.Event()

        def _watch_timeout() -> None:
            deadline = time.monotonic() + prefetch_limit
            while not stop_watch.is_set():
                if time.monotonic() >= deadline:
                    fetch_cancellable.cancel()
                    return
                stop_watch.wait(0.05)

        watcher = threading.Thread(
            target=_watch_timeout,
            name="post-arrival-prefetch-watch",
            daemon=True,
        )
        started = time.monotonic()
        watcher.start()
        try:
            folder.synchronize_message_sync(api_uid, fetch_cancellable)
        except GLib.Error as exc:
            if exc.matches(Gio.io_error_quark(), Gio.IOErrorEnum.CANCELLED):
                elapsed = time.monotonic() - started
                if elapsed >= prefetch_limit * 0.9:
                    log.debug(
                        "Arrival prefetch timed out after %.1fs for %s",
                        elapsed,
                        api_uid,
                    )
                    return {"status": "timeout"}
                return {"status": "cancelled"}
            log.debug("Arrival prefetch failed for %s", api_uid, exc_info=True)
            return {"status": "failed"}
        except Exception:
            log.debug("Arrival prefetch failed for %s", api_uid, exc_info=True)
            return {"status": "failed"}
        finally:
            stop_watch.set()
            watcher.join(timeout=1.0)
            self._clear_helper_op_cancellable(fetch_cancellable)

        visible = self.classify_cached_visible_attachments(
            account_uid, folder_name, message_uid, folder=folder
        )
        return {"status": "fetched", "has_visible_attachments": visible}

    def _enter_mail_op(self) -> None:
        with self._pending_mail_ops_cond:
            self._pending_mail_ops += 1

    def _leave_mail_op(self) -> None:
        with self._pending_mail_ops_cond:
            self._pending_mail_ops -= 1
            if self._pending_mail_ops == 0:
                self._pending_mail_ops_cond.notify_all()

    def _with_mail_op(self, operation: Callable[[], Any]) -> Any:
        self._enter_mail_op()
        try:
            with self._lock:
                return operation()
        finally:
            self._leave_mail_op()

    def has_interactive_work_pending(self) -> bool:
        """True when interactive mail jobs are queued on the UI mail worker.

        With helpers on (product), Camel work runs in helper processes; this
        still reflects UI-side ``post-mail-io`` / job threads used for non-Camel
        or test in-process paths. Also true while an interactive helper RPC
        (read) is waiting on or holding account ``_serial`` (#482).
        """
        with self._helper_interactive_lock:
            if self._helper_interactive_pending > 0:
                return True
        return get_mail_io_thread().has_interactive_work_pending()

    def _enter_helper_interactive(self) -> None:
        with self._helper_interactive_lock:
            self._helper_interactive_pending += 1

    def _leave_helper_interactive(self) -> None:
        with self._helper_interactive_lock:
            self._helper_interactive_pending = max(
                0, self._helper_interactive_pending - 1
            )

    def _register_helper_op_cancellable(
        self,
        cancellable: Gio.Cancellable,
        kind: str = HELPER_OP_BACKGROUND,
    ) -> None:
        with self._helper_op_lock:
            self._helper_op_cancellable = cancellable
            self._helper_op_kind = kind

    @contextmanager
    def _best_effort_scope(
        self, timeout: float, *, preemptible: bool = True
    ) -> Iterator[Gio.Cancellable]:
        """A deadline-bounded cancellable, optionally preemptible by foreground work.

        With ``preemptible`` it is registered as the helper's cancellable
        (background kind), so foreground work that calls
        ``preempt_background_op`` cancels it. Use that only for work whose
        early stop is harmless, such as learning destination UIDs after a
        completed move. A step that must finish (the post-move commit that
        expunges on IMAP) gets only the deadline.
        """
        cancellable = Gio.Cancellable()
        timer = threading.Timer(timeout, cancellable.cancel)
        timer.daemon = True
        if preemptible:
            self._register_helper_op_cancellable(
                cancellable, HELPER_OP_BACKGROUND
            )
        timer.start()
        try:
            yield cancellable
        finally:
            timer.cancel()
            if preemptible:
                self._clear_helper_op_cancellable(cancellable)

    def _clear_helper_op_cancellable(
        self, cancellable: Gio.Cancellable | None = None
    ) -> None:
        with self._helper_op_lock:
            if cancellable is None or self._helper_op_cancellable is cancellable:
                self._helper_op_cancellable = None
                self._helper_op_kind = HELPER_OP_BACKGROUND

    def cancel_helper_op(self, scope: str = CANCEL_SCOPE_ALL) -> None:
        """Cancel the in-flight Camel op registered for this process (#482).

        ``scope="background"`` cancels only downsync / prefetch work, so an
        automatic folder load never aborts a message the user asked to read
        (#537). ``scope="all"`` also cancels an in-flight user read, for a
        newer read that supersedes it.
        """
        with self._helper_op_lock:
            cancellable = self._helper_op_cancellable
            kind = self._helper_op_kind
        if cancellable is None:
            return
        if scope == CANCEL_SCOPE_BACKGROUND and kind != HELPER_OP_BACKGROUND:
            return
        cancellable.cancel()

    def cancel_account_heavy_folder_index(self, account_uid: str) -> None:
        """Stop Archive/etc. header fetch for ``account_uid``.

        In-process, cancels the heavy-index ``Gio.Cancellable``. With helpers,
        that cancellable lives in the helper, so also send ``cancel_heavy_index``
        without waiting on the helper lock.
        """
        self.cancel_heavy_folder_index_refresh()
        if camel_helpers_enabled() and account_uid:
            self._camel_pool.request_cancel_heavy_index(account_uid)

    def preempt_account_helper_op(
        self, account_uid: str, scope: str = CANCEL_SCOPE_BACKGROUND
    ) -> None:
        """Cancel in-flight offline downsync for ``account_uid`` (#482).

        With helpers, sends a cancel IPC message without waiting on ``_serial``.
        In-process, cancels the registered chunk cancellable directly.

        Defaults to ``scope="background"``: only downsync / prefetch is
        cancelled, never a message read the user is waiting for (#537).
        """
        if camel_helpers_enabled():
            self._camel_pool.request_cancel(account_uid, scope=scope)
            return
        self.cancel_helper_op(scope)

    def preempt_background_op(self, account_uid: str | None) -> None:
        """Foreground work (open folder / list) must not queue behind downsync.

        The helper runs one call at a time, so a running background body
        download would otherwise delay a folder load by up to its whole
        timeout (#537). Safe to call at any time: with nothing running it is a
        no-op, and a user read is never cancelled by it.
        """
        if not account_uid:
            return
        try:
            self.preempt_account_helper_op(account_uid, CANCEL_SCOPE_BACKGROUND)
        except Exception:
            log.debug(
                "Could not preempt background op for %s", account_uid, exc_info=True
            )

    def preempt_interactive_read(self, account_uid: str) -> None:
        """Stop helper work that would leave a message read on Loading (#494).

        Cancels offline downsync, the Archive header fetch, and folder refresh.
        Sidebar polls and ``offline_sync.cancel_account`` stay on the narrower
        downsync cancel.
        """
        if camel_helpers_enabled() and account_uid:
            # A newer read supersedes an in-flight read too (scope "all").
            self.preempt_account_helper_op(account_uid, CANCEL_SCOPE_ALL)
            self.cancel_account_heavy_folder_index(account_uid)
            self._camel_pool.request_cancel_folder_refresh(account_uid)
            return
        self.cancel_helper_op(CANCEL_SCOPE_ALL)
        self.cancel_heavy_folder_index_refresh()
        self.cancel_folder_refresh()

    def submit_interactive(
        self, name: str, func: Callable[..., Any], /, *args: Any, **kwargs: Any
    ) -> None:
        """Queue named interactive mail work (today's ``submit`` queue)."""
        log.debug("Mail job queue=interactive name=%s", name)
        if camel_helpers_enabled():
            # Helper IPC must not share one UI Camel FIFO (#437).
            threading.Thread(
                target=func,
                args=args,
                kwargs=kwargs,
                name=f"mail-job-interactive-{name}",
                daemon=True,
            ).start()
            return
        get_mail_io_thread().submit(func, *args, **kwargs)

    def submit_front(
        self, name: str, func: Callable[..., Any], /, *args: Any, **kwargs: Any
    ) -> None:
        """Queue named interactive mail work ahead of other interactive jobs."""
        log.debug("Mail job queue=front name=%s", name)
        if camel_helpers_enabled():
            threading.Thread(
                target=func,
                args=args,
                kwargs=kwargs,
                name=f"mail-job-front-{name}",
                daemon=True,
            ).start()
            return
        get_mail_io_thread().submit_front(func, *args, **kwargs)

    def submit_background(
        self, name: str, func: Callable[..., Any], /, *args: Any, **kwargs: Any
    ) -> None:
        """Queue named background mail work (preempted by interactive jobs)."""
        log.debug("Mail job queue=background name=%s", name)
        if camel_helpers_enabled():
            threading.Thread(
                target=func,
                args=args,
                kwargs=kwargs,
                name=f"mail-job-background-{name}",
                daemon=True,
            ).start()
            return
        get_mail_io_thread().submit_background(func, *args, **kwargs)

    def submit_job(
        self,
        name: str,
        func: Callable[..., Any],
        /,
        *args: Any,
        epic_lane: EpicLane,
        account_uid: str | None = None,
        folder: str | None = None,
        preemptible: bool | None = None,
        queue: Literal["interactive", "front", "background"] | None = None,
        runner: Literal["auto", "camel", "graph_http"] = "auto",
        **kwargs: Any,
    ) -> None:
        """Dispatch a named job with epic lane + optional same-folder lock (#435).

        ``epic_lane`` is #422 foreground (open folder / open / send) vs background
        (maintenance). ``queue`` defaults from the lane; set ``preemptible=True``
        for open-folder refresh so it stays on today's background Camel queue.

        ``runner="graph_http"`` (or ``auto`` for M365 background count jobs) runs
        on ``post-graph-http`` so the account Camel helper is free. Account-scoped
        Camel work runs on that account's helper worker (#437 / #445). Gmail
        Camel overlap stays fail-closed (see ``gmail_camel_overlap_enabled``).
        """
        resolved_queue = queue or default_queue_for_lane(
            epic_lane, preemptible=preemptible
        )
        use_graph = runner == "graph_http" or (
            runner == "auto"
            and epic_lane == "background"
            and account_uid is not None
            and self._account_backend_is_microsoft365(account_uid)
            and name
            in {
                "poll_account_folder_counts",
                "refresh_inbox_counts",
                "refresh_folder_counts",
                "refresh_folder_row",
            }
        )
        if (
            epic_lane == "background"
            and account_uid is not None
            and self._account_backend_looks_gmail(account_uid)
            and gmail_camel_overlap_enabled()
        ):
            log.warning(
                "Gmail Camel overlap gate is on but same-session dual Camel is "
                "not enabled (#435 fail-closed); keeping serial Camel for "
                "name=%s",
                name,
            )

        def locked_worker() -> None:
            folder_job_lock().run(account_uid, folder, func, *args, **kwargs)

        if epic_lane == "foreground" and account_uid and not use_graph:
            # The account has one helper. Cancel an in-flight background
            # fetch (downsync / arrival prefetch) so this user-driven job is
            # not queued behind it (#537). Background work requeues itself.
            self.preempt_background_op(account_uid)

        log.debug(
            "Mail job epic_lane=%s queue=%s runner=%s name=%s account=%s folder=%s",
            epic_lane,
            resolved_queue,
            "graph_http"
            if use_graph
            else (
                "camel_helper"
                if (
                    camel_helpers_enabled()
                    and account_uid
                    and runner != "graph_http"
                    and not use_graph
                )
                else "camel"
            ),
            name,
            account_uid,
            folder,
        )
        if use_graph:
            graph_http_worker().submit(locked_worker)
            return
        if (
            camel_helpers_enabled()
            and account_uid
            and runner != "graph_http"
        ):
            self._camel_pool.submit_worker(account_uid, locked_worker)
            return
        if resolved_queue == "front":
            self.submit_front(name, locked_worker)
        elif resolved_queue == "background":
            self.submit_background(name, locked_worker)
        else:
            self.submit_interactive(name, locked_worker)

    def _camel_helper_call(
        self,
        method: str,
        account_uid: str,
        args: list[Any],
        kwargs: dict[str, Any] | None = None,
        *,
        timeout: float | None = 120.0,
        wait_timeout: float | None = None,
    ) -> Any:
        """Invoke ``method`` in the per-account Camel helper (#437).

        ``wait_timeout`` bounds the wait for the helper lock and raises
        ``CamelHelperBusy`` when it expires. Interactive reads always get a
        bound; other callers opt in when they have a local answer to fall back
        on.
        """
        interactive = method in _INTERACTIVE_HELPER_METHODS
        if interactive and wait_timeout is None:
            wait_timeout = _INTERACTIVE_HELPER_WAIT_SECONDS
        on_wait = None
        if method == "read_message" and len(args) >= 3:
            read_key = (str(args[0]), str(args[1]), str(args[2]))

            def on_wait(_busy_method: str | None, _busy_for: float) -> None:
                self._notify_message_wait(*read_key)

        if interactive:
            self._enter_helper_interactive()
            self.preempt_interactive_read(account_uid)
        try:
            return self._camel_helper_call_once(
                method,
                account_uid,
                args,
                kwargs,
                timeout=timeout,
                wait_timeout=wait_timeout,
                on_wait=on_wait,
            )
        finally:
            if interactive:
                self._leave_helper_interactive()

    def _camel_helper_call_once(
        self,
        method: str,
        account_uid: str,
        args: list[Any],
        kwargs: dict[str, Any] | None = None,
        *,
        timeout: float | None = 120.0,
        wait_timeout: float | None = None,
        on_wait: Callable[[str | None, float], None] | None = None,
    ) -> Any:
        goa_out: list[str] = []
        try:
            try:
                return self._camel_pool.call(
                    account_uid,
                    method,
                    args,
                    kwargs or {},
                    timeout=timeout,
                    wait_timeout=wait_timeout,
                    on_wait=on_wait,
                    goa_ensure_out=goa_out,
                )
            except CamelHelperBusy as exc:
                if method == "read_message" and len(args) >= 3:
                    # The server was never contacted; do not report a timeout.
                    raise MessageNotAvailableError(
                        str(args[2]),
                        str(args[1]),
                        reason=MessageUnavailableReason.HELPER_BUSY,
                    ) from exc
                raise
            except CamelHelperError as exc:
                text = str(exc)
                err_type = getattr(exc, "error_type", None) or ""
                details = getattr(exc, "details", None) or {}
                if (
                    err_type == "MessageNotAvailableError"
                    or text.startswith("MessageNotAvailableError:")
                ):
                    uid = str(
                        details.get("message_uid")
                        or (args[2] if len(args) >= 3 else text)
                    )
                    folder = details.get("folder_name")
                    if folder is None and len(args) >= 2:
                        folder = str(args[1])
                    reason = str(
                        details.get("reason") or MessageUnavailableReason.VANISHED
                    )
                    raw_size = details.get("size_bytes")
                    raise MessageNotAvailableError(
                        uid,
                        folder,
                        reason=reason,
                        size_bytes=(
                            int(raw_size) if isinstance(raw_size, (int, float)) else None
                        ),
                    ) from exc
                # One retry after a crashed helper. Do not kill_account first — the
                # process is already dead; an extra kill storms SIGKILL (-9) and
                # races concurrent callers (#445).
                if err_type in ("", "CamelHelperError") and (
                    "camel helper process exited" in text or "not running" in text
                ):
                    log.warning(
                        "Retrying camel helper call after exit account=%s method=%s",
                        account_uid,
                        method,
                    )
                    goa_out.clear()
                    return self._camel_pool.call(
                        account_uid,
                        method,
                        args,
                        kwargs or {},
                        timeout=timeout,
                        wait_timeout=wait_timeout,
                        on_wait=on_wait,
                        goa_ensure_out=goa_out,
                    )
                raise
        finally:
            self._adopt_helper_goa_ensure(account_uid, goa_out)

    def kill_account_camel_helper(self, account_uid: str) -> None:
        """Hard-kill the Camel helper for ``account_uid`` (wedged account)."""
        log.warning("Killing camel helper for account %s", account_uid)
        self._camel_pool.kill_account(account_uid)
        self.set_account_connect_health(account_uid, "not_responding")

    def _account_backend_is_microsoft365(self, account_uid: str) -> bool:
        try:
            account = self.get_account(account_uid)
        except Exception:
            return False
        return (account.backend or "").lower() == "microsoft365"

    def uses_graph_http_folder_counts(self, account_uid: str) -> bool:
        """True when background STATUS for this account uses Graph HTTP (#435)."""
        return self._account_backend_is_microsoft365(account_uid)

    def _account_backend_looks_gmail(self, account_uid: str) -> bool:
        try:
            account = self.get_account(account_uid)
        except Exception:
            return False
        backend = (account.backend or "").lower()
        if backend in {"gmail", "google"}:
            return True
        email = (account.email or account.from_address or "").lower()
        if email.endswith("@gmail.com") or email.endswith("@googlemail.com"):
            return True
        label = (account.name or "").lower()
        return "gmail" in label or "google mail" in label

    def get_oauth2_access_token_for_account(
        self, account_uid: str, *, wait_timeout: float | None = None
    ) -> str | None:
        """Return a Graph/OAuth access token (helper or mail I/O thread).

        ``wait_timeout`` bounds the wait for a busy account helper and raises
        ``CamelHelperBusy`` when it expires (#587).
        """
        if camel_helpers_enabled():
            return self._camel_helper_call(
                "get_oauth2_access_token_for_account",
                account_uid,
                [account_uid],
                wait_timeout=wait_timeout,
            )
        return run_on_mail_thread(
            self._get_oauth2_access_token_for_account_unlocked, account_uid
        )

    def _get_oauth2_access_token_for_account_unlocked(
        self, account_uid: str
    ) -> str | None:
        store = self._get_store_unlocked(account_uid)
        session = self._ensure_session()
        cancellable = Gio.Cancellable()
        try:
            ok, token, _expires = session.get_oauth2_access_token_sync(
                store, cancellable
            )
        except Exception:
            log.debug(
                "OAuth token failed for %s", account_uid, exc_info=True
            )
            return None
        if not ok or not token:
            return None
        return str(token)

    def _cached_account_folder_stats(
        self, account_uid: str
    ) -> dict[str, tuple[int, int]]:
        with self._lock:
            cached = list(self._folder_tree_cache.get(account_uid) or [])
        stats: dict[str, tuple[int, int]] = {}
        for folder in cached:
            full_name = folder.get("full_name")
            if not full_name:
                continue
            stats[str(full_name)] = (
                int(folder.get("unread", -1)),
                int(folder.get("total", -1)),
            )
        return stats

    def get_account_folder_stats_via_graph(
        self, account_uid: str, folder_names: list[str]
    ) -> dict[str, tuple[int, int]]:
        """STATUS-style counts via Graph HTTP (#435). Safe off the Camel helper.

        ``folder_names`` comes from the caller: the UI process holds no folder
        tree of its own (#587). Only top-level folders are matched; others are
        left out so their rows keep the counts they have.

        Obtains the OAuth token with a short mail-thread call, then performs
        Soup Graph requests on the caller thread (``post-graph-http``).

        A helper busy with a long download is not waited for: the poll walks
        the accounts one after another, so waiting would hold up every account
        behind it (#587). The rows keep their counts until the next poll.
        """
        if not self.account_may_contact_server(account_uid):
            return self._cached_account_folder_stats(account_uid)
        try:
            token = self.get_oauth2_access_token_for_account(
                account_uid, wait_timeout=_COUNT_POLL_HELPER_WAIT_SECONDS
            )
        except CamelHelperBusy:
            log.debug("Graph count poll skipped, helper busy: %s", account_uid)
            return {}
        if not token:
            # Dead GOA auth: badge via EnsureCredentials, then Camel fallback (#478).
            run_on_mail_thread(
                self._probe_goa_connect_health_unlocked, account_uid
            )
            return self.get_account_folder_stats(account_uid)
        by_display = graph_folder_counts.fetch_mail_folder_counts_by_display_name(
            token
        )
        if not by_display:
            return self.get_account_folder_stats(account_uid)
        stats: dict[str, tuple[int, int]] = {}
        for full_name in folder_names:
            if "/" in full_name:
                continue
            counts = by_display.get(full_name.strip().casefold())
            if counts is None:
                continue
            unread, total = counts
            if is_heavy_folder_name(full_name):
                folder_status_cache.observe(
                    account_uid,
                    full_name,
                    unread,
                    total,
                    trusted=True,
                    source=folder_status_cache.GRAPH_SOURCE,
                )
                stats[full_name] = folder_status_cache.resolve_sidebar(
                    account_uid, full_name, unread, total
                )
            else:
                stats[full_name] = (unread, total)
        return _apply_heavy_status_high_water(account_uid, stats)

    def get_folder_stats_via_graph(
        self, account_uid: str, folder_name: str
    ) -> tuple[int, int]:
        """Single-folder Graph STATUS (#435); falls back to Camel on failure."""
        token = self.get_oauth2_access_token_for_account(account_uid)
        if token:
            counts = graph_folder_counts.fetch_mail_folder_counts(
                token, folder_name
            )
            if counts is not None:
                unread, total = counts
                if is_heavy_folder_name(folder_name):
                    folder_status_cache.observe(
                        account_uid,
                        folder_name,
                        unread,
                        total,
                        trusted=True,
                        # Graph matches nested folders by their last name
                        # part, so only a top-level total is this folder's.
                        source=(
                            folder_status_cache.GRAPH_SOURCE
                            if "/" not in folder_name
                            else None
                        ),
                    )
                    return folder_status_cache.resolve_sidebar(
                        account_uid, folder_name, unread, total
                    )
                return unread, total
        else:
            # Dead GOA auth: badge via EnsureCredentials, then Camel fallback (#478).
            run_on_mail_thread(
                self._probe_goa_connect_health_unlocked, account_uid
            )
        return self.get_folder_stats(account_uid, folder_name)

    def run_job_async(
        self,
        name: str,
        func: Callable[..., Any],
        /,
        *args: Any,
        queue: Literal["interactive", "front", "background"] = "interactive",
        on_done: Callable[[Any, BaseException | None], Any],
        **kwargs: Any,
    ) -> None:
        """Run ``func`` on the mail thread; ``on_done(value, error)`` on GTK."""

        def worker() -> None:
            error: BaseException | None = None
            value: Any = None
            try:
                value = func(*args, **kwargs)
            except BaseException as exc:
                error = exc
            GLib.idle_add(_invoke_job_done, on_done, value, error)

        if queue == "front":
            self.submit_front(name, worker)
        elif queue == "background":
            self.submit_background(name, worker)
        else:
            self.submit_interactive(name, worker)

    def outbound_sends_pending(self) -> bool:
        with self._outbound_sends_cond:
            return self._outbound_sends_in_progress > 0

    def set_outbound_activity_listener(
        self, callback: Callable[[bool], None] | None
    ) -> None:
        """UI callback when sending starts (True) or stops (False), any thread (#618).

        Called when the count of sends in progress goes from 0 to 1 and back to
        0. The UI uses it to hold a suspend inhibitor while a message is sent.
        """
        self._outbound_activity_listener = callback

    def _notify_outbound_activity(self, active: bool) -> None:
        listener = self._outbound_activity_listener
        if listener is None:
            return
        try:
            listener(active)
        except Exception:
            log.debug("outbound activity listener failed", exc_info=True)

    def _begin_outbound_send(self) -> None:
        with self._outbound_sends_cond:
            self._outbound_sends_in_progress += 1
            started = self._outbound_sends_in_progress == 1
        if started:
            self._notify_outbound_activity(True)

    def _end_outbound_send(self) -> None:
        with self._outbound_sends_cond:
            if self._outbound_sends_in_progress > 0:
                self._outbound_sends_in_progress -= 1
            stopped = self._outbound_sends_in_progress == 0
            if stopped:
                self._outbound_sends_cond.notify_all()
        if stopped:
            self._notify_outbound_activity(False)

    def _reset_outbound_send_counter_after_timeout(self) -> None:
        with self._outbound_sends_cond:
            if self._outbound_sends_in_progress <= 0:
                return
            log.warning(
                "Resetting stuck outbound send counter (%d) after wait timeout",
                self._outbound_sends_in_progress,
            )
            self._outbound_sends_in_progress = 0
            self._outbound_sends_cond.notify_all()
        # A stuck counter must never keep the machine awake (#618).
        self._notify_outbound_activity(False)

    def begin_outbound_send(self) -> None:
        self._begin_outbound_send()

    def end_outbound_send(self) -> None:
        self._end_outbound_send()

    def wait_for_outbound_sends(self, timeout: float = 120.0) -> bool:
        deadline = time.monotonic() + timeout
        with self._outbound_sends_cond:
            while self._outbound_sends_in_progress > 0:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    log.warning(
                        "Timed out waiting for %d outbound send(s)",
                        self._outbound_sends_in_progress,
                    )
                    return False
                self._outbound_sends_cond.wait(timeout=remaining)
        return True

    def when_outbound_sends_complete(
        self,
        callback: Callable[[], None],
        *,
        timeout: float = 120.0,
    ) -> None:
        """Run callback on the GTK thread after outbound sends finish.

        Waits on a worker thread so the UI main loop is not blocked.
        """

        def worker() -> None:
            completed = self.wait_for_outbound_sends(timeout=timeout)
            if not completed:
                self._reset_outbound_send_counter_after_timeout()
            GLib.idle_add(_run_on_gtk_thread, callback)

        threading.Thread(target=worker, daemon=True, name="post-send-wait").start()

    def begin_folder_transfer(self) -> None:
        """Mark an Archive/move/trash worker as in flight (call before submit)."""
        with self._folder_transfers_cond:
            self._folder_transfers_in_progress += 1

    def end_folder_transfer(self) -> None:
        with self._folder_transfers_cond:
            if self._folder_transfers_in_progress > 0:
                self._folder_transfers_in_progress -= 1
            if self._folder_transfers_in_progress == 0:
                self._folder_transfers_cond.notify_all()

    def folder_transfers_pending(self) -> bool:
        with self._folder_transfers_cond:
            return self._folder_transfers_in_progress > 0

    def wait_for_folder_transfers(
        self,
        timeout: float = _TRANSFER_TIMEOUT_SECONDS + 15.0,
    ) -> bool:
        deadline = time.monotonic() + timeout
        with self._folder_transfers_cond:
            while self._folder_transfers_in_progress > 0:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    log.warning(
                        "Timed out waiting for %d folder transfer(s)",
                        self._folder_transfers_in_progress,
                    )
                    return False
                self._folder_transfers_cond.wait(timeout=remaining)
        return True

    def _reset_folder_transfer_counter_after_timeout(self) -> None:
        with self._folder_transfers_cond:
            if self._folder_transfers_in_progress <= 0:
                return
            log.warning(
                "Resetting stuck folder transfer counter (%d) after wait timeout",
                self._folder_transfers_in_progress,
            )
            self._folder_transfers_in_progress = 0
            self._folder_transfers_cond.notify_all()

    def when_folder_transfers_complete(
        self,
        callback: Callable[[], None],
        *,
        timeout: float = _TRANSFER_TIMEOUT_SECONDS + 15.0,
    ) -> None:
        """Run callback on the GTK thread after Archive/move/trash workers finish."""

        def worker() -> None:
            completed = self.wait_for_folder_transfers(timeout=timeout)
            if not completed:
                self._reset_folder_transfer_counter_after_timeout()
            GLib.idle_add(_run_on_gtk_thread, callback)

        threading.Thread(
            target=worker, daemon=True, name="post-transfer-wait"
        ).start()

    def wait_for_pending_mail_ops(self, timeout: float = 10.0) -> None:
        deadline = time.monotonic() + timeout
        with self._pending_mail_ops_cond:
            while self._pending_mail_ops > 0:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    log.warning(
                        "Timed out waiting for %d pending mail operation(s)",
                        self._pending_mail_ops,
                    )
                    return
                self._pending_mail_ops_cond.wait(timeout=remaining)

    def shutdown_sync(self) -> None:
        """Best-effort store flush before exit; never wait for offline body download.

        Must not be called from the GTK main thread (#443) — use
        :meth:`shutdown_async` from UI close paths.
        """
        self.wait_for_outbound_sends()
        # Finish in-flight Archive/move/trash before tearing down Camel (#189).
        self.wait_for_folder_transfers()
        # Brief wait only — remaining QueuedOperations stay on disk (#462/#443).
        self.wait_for_operation_queue(timeout=3.0)
        self.cancel_folder_search()
        offline_sync_active = self.offline_sync.is_active()
        self.offline_sync.cancel_all()
        self.offline_sync.cancel_arrival_in_flight()
        self.wait_for_pending_mail_ops(timeout=2.0 if offline_sync_active else 1.0)
        if camel_helpers_enabled():
            self._camel_pool.shutdown_all()
        # Never block GTK exit behind a long in-flight search or folder scan.
        get_mail_io_thread().submit_background(self._flush_stores_on_shutdown)

    def shutdown_async(self, callback: Callable[[], None]) -> None:
        """Run :meth:`shutdown_sync` off GTK; invoke *callback* on the main loop (#443)."""

        def worker() -> None:
            try:
                self.shutdown_sync()
            except Exception:
                log.exception("Mail shutdown failed")
            GLib.idle_add(_run_on_gtk_thread, callback)

        threading.Thread(
            target=worker, daemon=True, name="post-mail-shutdown"
        ).start()

    @classmethod
    def connect_async(
        cls,
        callback: Callable[[MailService | None, BaseException | None], None],
    ) -> None:
        """Build a :class:`MailService` off the GTK thread (#443).

        *callback* runs on the GTK idle loop as ``callback(service, error)``.
        """

        def worker() -> None:
            service: MailService | None = None
            error: BaseException | None = None
            try:
                service = cls.connect()
            except BaseException as exc:
                error = exc

            def done() -> bool:
                callback(service, error)
                return False

            GLib.idle_add(done)

        threading.Thread(
            target=worker, daemon=True, name="post-mail-connect"
        ).start()

    def _flush_stores_on_shutdown(self) -> None:
        with self._lock:
            for store in self._stores.values():
                if (
                    store.get_connection_status()
                    != Camel.ServiceConnectionStatus.CONNECTED
                ):
                    continue
                try:
                    store.synchronize_sync(False, None)
                except GLib.Error:
                    log.exception("Failed to flush mail store on shutdown")

    @classmethod
    def connect(cls, account_uid: str | None = None) -> MailService:
        registry = source_registry_new_sync(
            failure_message=EDS_REGISTRY_CONNECT_ERROR
        )
        ensure_post_local_mail_transport(registry)
        registry = source_registry_new_sync(
            failure_message=EDS_REGISTRY_RECONNECT_AFTER_LOCAL_ERROR
        )
        service = cls(registry=registry)
        if account_uid:
            service._helper_bound_account_uid = account_uid
            # The helper may check folder roles before it lists folders (#568).
            folder_role_registry.load_saved_server_roles(account_uid)
        service._ensure_mail_io_callbacks()
        service._drop_orphan_account_caches()
        service._reload_pending_local_removals_from_disk()
        if camel_helpers_enabled():
            def _on_helper_died(uid: str) -> None:
                # Mid-flush kill leaves ``*.flushing`` leases; clear them so
                # coalesce/resume can see the durable ops again (#503 Phase 4).
                # An intentional credential discard already released leases and
                # must not reopen the gate (#519).
                # Only the dead helper's account: other helpers may be
                # flushing right now (#605).
                if uid in service._session_discard_uids:
                    release_flush_leases_for_account(uid)
                    return
                release_flush_leases_for_account(uid)
                service.set_account_connect_health(uid, "not_responding")
                service.schedule_operation_queue_flush(uid)

            service._camel_pool.set_account_died_callback(_on_helper_died)
            service._camel_pool.set_helper_started_callback(
                service._seed_helper_contact_state
            )
            service._camel_pool.set_helper_event_callback(
                service._on_helper_event
            )
            service._camel_pool.set_password_prompt_callback(
                service._answer_helper_password_prompt
            )
        if camel_helpers_enabled():
            service._start_goa_attention_monitor()
        return service

    def set_message_download_listener(
        self,
        callback: Callable[[str, str, str, int | None], None] | None,
    ) -> None:
        """Call ``callback(account_uid, folder_name, message_uid, size_bytes)``
        when a read finds no local copy and starts downloading (#537).

        May run on a non-GTK thread.
        """
        self._message_download_listener = callback

    def _answer_helper_password_prompt(
        self, account_uid: str, event: dict[str, Any]
    ) -> str | None:
        """Show this process's password dialog for a helper's sign-in (#610)."""
        prompt = self._password_prompt
        if prompt is None:
            return None
        reason = event.get("reason")
        return prompt(
            str(event.get("account_label") or account_uid),
            event.get("mechanism") if isinstance(event.get("mechanism"), str) else None,
            reason if reason in ("check_mail", "send_mail") else None,  # type: ignore[arg-type]
            str(event.get("service_uid") or "") or None,
        )

    def _on_helper_event(self, account_uid: str, event: dict[str, Any]) -> None:
        if event.get("event") != "message_download":
            return
        raw_size = event.get("size_bytes")
        self._notify_message_download(
            account_uid,
            str(event.get("folder_name") or ""),
            str(event.get("message_uid") or ""),
            int(raw_size) if isinstance(raw_size, (int, float)) else None,
        )

    def set_message_wait_listener(
        self, callback: Callable[[str, str, str], None] | None
    ) -> None:
        """UI callback when a read has waited on a busy helper (any thread, #549)."""
        self._message_wait_listener = callback

    def _notify_message_wait(
        self, account_uid: str, folder_name: str, message_uid: str
    ) -> None:
        listener = self._message_wait_listener
        if listener is None:
            return
        try:
            listener(account_uid, folder_name, message_uid)
        except Exception:
            log.debug("message wait listener failed", exc_info=True)

    def _notify_message_download(
        self,
        account_uid: str,
        folder_name: str,
        message_uid: str,
        size_bytes: int | None,
    ) -> None:
        listener = self._message_download_listener
        if listener is None:
            return
        try:
            listener(account_uid, folder_name, message_uid, size_bytes)
        except Exception:
            log.debug("message download listener failed", exc_info=True)

    def _emit_message_download(
        self,
        account_uid: str,
        folder_name: str | None,
        message_uid: str | None,
        size_bytes: int | None,
    ) -> None:
        """Tell the UI a read is about to download (from the helper: over IPC)."""
        if not folder_name or not message_uid:
            return
        sink = _helper_event_sink
        if sink is not None:
            try:
                sink(
                    {
                        "type": "event",
                        "event": "message_download",
                        "account_uid": account_uid,
                        "folder_name": folder_name,
                        "message_uid": message_uid,
                        "size_bytes": size_bytes,
                    }
                )
            except Exception:
                log.debug("helper event emit failed", exc_info=True)
            return
        self._notify_message_download(
            account_uid, folder_name, message_uid, size_bytes
        )

    def set_password_prompt(self, callback: PasswordPromptCallback | None) -> None:
        self._password_prompt = callback
        if isinstance(self._session, MailSession):
            self._session.set_password_prompt(callback)

    def set_account_health_changed_callback(
        self, callback: Callable[[str], None] | None
    ) -> None:
        """UI callback invoked on the GTK idle loop when connect health changes."""
        self._account_health_changed = callback

    def set_visible_attachments_changed_callback(
        self, callback: Callable[[str, str, str, bool], None] | None
    ) -> None:
        """UI callback when MIME classify updates the paperclip flag (#417)."""
        self._visible_attachments_changed = callback

    def set_operation_flush_done_callback(
        self,
        callback: (
            Callable[[int, list[dict[str, Any]], list[dict[str, Any]]], None]
            | None
        ),
    ) -> None:
        """UI callback after an operation-queue flush (interactive or background, #499).

        Args are ``(flushed_count, hard_failures, undo_events)``.
        """
        self._operation_flush_done = callback

    def get_account_connect_health(self, account_uid: str) -> AccountConnectHealth:
        with self._connect_health_lock:
            return self._account_connect_health.get(account_uid, "ok")

    def get_account_transfer_state(self, account_uid: str) -> AccountTransferState:
        with self._lock:
            return self._account_transfer_state.get(account_uid, "idle")

    def set_account_transfer_state(
        self, account_uid: str, state: AccountTransferState
    ) -> None:
        """Update move/busy badge state and notify the sidebar (#189)."""
        notify = False
        with self._lock:
            current = self._account_transfer_state.get(account_uid, "idle")
            if state == "idle":
                if account_uid in self._account_transfer_state:
                    del self._account_transfer_state[account_uid]
                    notify = True
            elif current != state:
                self._account_transfer_state[account_uid] = state
                notify = True
        if notify:
            self._notify_account_health_changed(account_uid)

    def account_uses_goa(self, account_uid: str) -> bool:
        """Return True when this account authenticates via GNOME Online Accounts."""
        source = self.registry.ref_source(account_uid)
        if source is None:
            return False
        return source_uses_goa(self.registry, source)

    def open_online_accounts_settings(self) -> bool:
        """Open GNOME Settings → Online Accounts for re-authentication."""
        return open_gnome_online_accounts()

    def set_account_connect_health(
        self, account_uid: str, health: AccountConnectHealth
    ) -> None:
        notify = False
        became_needs_sign_in = False
        with self._connect_health_lock:
            current = self._account_connect_health.get(account_uid, "ok")
            if health == "needs_sign_in" and current != "needs_sign_in":
                became_needs_sign_in = True
            if health == "ok":
                if account_uid in self._account_connect_health:
                    del self._account_connect_health[account_uid]
                    notify = True
            else:
                if current != health:
                    self._account_connect_health[account_uid] = health
                # Always refresh UI for degraded state (sidebar icons may be rebuilt).
                notify = True
        if notify:
            self._notify_account_health_changed(account_uid)
        if became_needs_sign_in:
            self._discard_running_helper(account_uid)
        elif notify and health != "needs_sign_in":
            self._push_connect_health_to_helper(account_uid, health)

    def apply_account_connect_health(
        self, account_uid: str, health: str
    ) -> None:
        """Helper entry: record the UI process connect health (#519).

        Does not discard a session. The UI process owns that decision.
        """
        if health not in ("ok", "needs_sign_in", "not_connected"):
            return
        self.set_account_connect_health(account_uid, health)  # type: ignore[arg-type]

    def _discard_running_helper(self, account_uid: str) -> None:
        """Kill the helper that was built with credentials that no longer work."""
        if account_uid in self._session_discard_uids:
            return
        if self._running_helper(account_uid) is None:
            return
        self._session_discard_uids.add(account_uid)
        try:
            self.invalidate_account_connection(account_uid)
        finally:
            self._session_discard_uids.discard(account_uid)

    def _push_connect_health_to_helper(
        self, account_uid: str, health: str
    ) -> None:
        if self._running_helper(account_uid) is None:
            return
        try:
            self._camel_pool.call(
                account_uid,
                "apply_account_connect_health",
                [account_uid, health],
                {},
                timeout=30.0,
            )
        except Exception:
            log.debug(
                "Could not push connect health to helper %s",
                account_uid,
                exc_info=True,
            )

    def _seed_helper_contact_state(self, account_uid: str) -> None:
        """Give a new helper the UI gate before it accepts other calls (#519)."""
        network = self._network_available
        health = self.get_account_connect_health(account_uid)
        self._camel_pool.call(
            account_uid,
            "set_network_available",
            [network],
            {},
            timeout=30.0,
        )
        self._camel_pool.call(
            account_uid,
            "apply_account_connect_health",
            [account_uid, health],
            {},
            timeout=30.0,
        )

    def _push_network_to_running_helpers(self, available: bool) -> None:
        if not camel_helpers_enabled():
            return
        pool = self._camel_pool
        if not isinstance(pool, CamelRuntimePool):
            return
        for account_uid in pool.running_account_uids():
            try:
                pool.call(
                    account_uid,
                    "set_network_available",
                    [bool(available)],
                    {},
                    timeout=30.0,
                )
            except Exception:
                log.debug(
                    "Could not push network state to helper %s",
                    account_uid,
                    exc_info=True,
                )

    def _start_goa_attention_monitor(self) -> None:
        """Watch GOA for credential failure and replacement (#519)."""
        if not camel_helpers_enabled() or self._goa_attention is not None:
            return
        monitor = GoaAttentionMonitor(self._on_goa_attention_changed)
        try:
            monitor.start()
        except Exception:
            log.debug("Could not watch GOA AttentionNeeded", exc_info=True)
            return
        self._goa_attention = monitor
        try:
            accounts = self.list_accounts()
        except Exception:
            log.debug("Could not prime GOA attention watch", exc_info=True)
            return
        for account in accounts:
            source = self.registry.ref_source(account.uid)
            if source is None:
                continue
            for goa_id in goa_account_ids(self.registry, source):
                try:
                    monitor.note_account(goa_id)
                except Exception:
                    log.debug(
                        "GOA attention prime failed for %s", goa_id, exc_info=True
                    )

    def _on_goa_attention_changed(
        self, goa_account_id: str, attention_needed: bool
    ) -> None:
        def work() -> None:
            try:
                self.handle_goa_attention(goa_account_id, attention_needed)
            except Exception:
                log.exception(
                    "GOA attention confirmation failed for %s", goa_account_id
                )

        if is_mail_io_thread():
            work()
            return
        get_mail_io_thread().submit_front(work)

    def handle_goa_attention(
        self, goa_account_id: str, attention_needed: bool
    ) -> None:
        """Confirm a GOA attention change in this process, then keep or drop the session.

        ``EnsureCredentials`` runs here, not in the Camel helper. Failure voids
        the session. Success discards the helper, clears ``needs_sign_in``, and
        only then allows server work (#519).
        """
        log.info(
            "GOA AttentionNeeded=%s account_id=%s; confirming credentials",
            attention_needed,
            goa_account_id,
        )
        account_uid = self._account_uid_for_goa_id(goa_account_id)
        if account_uid is None:
            return
        source = self.registry.ref_source(account_uid)
        if source is None or not source_uses_goa(self.registry, source):
            return
        outcome = ensure_goa_credentials(self.registry, source, None)
        if outcome == "cancelled":
            return
        if outcome != "ok":
            self.set_account_connect_health(account_uid, "needs_sign_in")
            return
        self.invalidate_account_connection(account_uid)
        self.set_account_connect_health(account_uid, "ok")
        self.schedule_offline_body_sync(account_uid)
        self.schedule_operation_queue_flush(account_uid)

    def _account_uid_for_goa_id(self, goa_account_id: str) -> str | None:
        if not goa_account_id:
            return None
        try:
            accounts = self.list_accounts()
        except Exception:
            log.debug("Could not map GOA account %s", goa_account_id, exc_info=True)
            return None
        for account in accounts:
            source = self.registry.ref_source(account.uid)
            if source is None:
                continue
            try:
                ids = goa_account_ids(self.registry, source)
            except Exception:
                continue
            if goa_account_id in ids:
                return account.uid
        return None

    def _notify_account_health_changed(self, account_uid: str) -> None:
        callback = self._account_health_changed
        if callback is None:
            return
        GLib.idle_add(callback, account_uid)

    def _notify_visible_attachments_changed(
        self,
        account_uid: str,
        folder_name: str,
        message_uid: str,
        attachments: bool,
    ) -> None:
        callback = self._visible_attachments_changed
        if callback is None:
            return
        GLib.idle_add(callback, account_uid, folder_name, message_uid, attachments)

    def _account_uid_for_service(self, service_uid: str) -> str | None:
        if not service_uid:
            return None
        # No _lock: Camel calls this from its sign-in path while a folder
        # create/rename/delete holds _lock across that server call, which
        # deadlocked until the 120 s helper timeout (#650). list_accounts
        # replaces the dict whole, so a copy is a consistent snapshot.
        accounts_by_uid = dict(self._accounts_by_uid)
        if service_uid in accounts_by_uid:
            return service_uid
        for account in accounts_by_uid.values():
            if account.transport_uid == service_uid:
                return account.uid

        source = self.registry.ref_source(service_uid)
        if source is not None:
            if source.has_extension("Mail Account"):
                return service_uid
            if source.has_extension("Mail Transport"):
                parent_uid = source.get_parent()
                name = source.get_display_name()
                try:
                    for account in self.list_accounts():
                        if account.transport_uid == service_uid:
                            return account.uid
                        if name and account.name == name:
                            return account.uid
                        if parent_uid:
                            account_source = self.registry.ref_source(account.uid)
                            if (
                                account_source is not None
                                and account_source.get_parent() == parent_uid
                            ):
                                return account.uid
                except Exception:
                    log.debug(
                        "Could not resolve transport %s to account",
                        service_uid,
                        exc_info=True,
                    )
        try:
            for account in self.list_accounts():
                if account.uid == service_uid or account.transport_uid == service_uid:
                    return account.uid
        except Exception:
            log.debug(
                "Could not resolve account for service %s", service_uid, exc_info=True
            )
        return None

    def resolve_account_uid_for_service(self, service_uid: str) -> str | None:
        """Map a Camel store/transport UID to its mail account UID."""
        return self._account_uid_for_service(service_uid)

    def _on_service_auth_outcome(self, service_uid: str, success: bool) -> None:
        account_uid = self._account_uid_for_service(service_uid)
        if account_uid is None:
            log.warning(
                "Auth outcome for unknown service %s (success=%s)",
                service_uid,
                success,
            )
            return
        if success:
            self.set_account_connect_health(account_uid, "ok")
        else:
            self.set_account_connect_health(account_uid, "needs_sign_in")

    def set_network_available(
        self,
        available: bool,
        *,
        on_complete: Callable[[], None] | None = None,
    ) -> None:
        """Update Camel session/store online state from Gio.NetworkMonitor.

        Always dispatches to the mail I/O thread via ``submit_front`` (never
        ``run_sync``) so GTK stays responsive while GOA/OAuth reconnects (#400).
        Optional ``on_complete`` runs on the GTK thread after the pass finishes.

        Inside a Camel helper this only records the flag the UI pushed (#519).
        It does not schedule downsync; the UI process owns that.
        """
        if not camel_helpers_enabled():
            self._apply_network_available_sync(available)
            if on_complete is not None:
                GLib.idle_add(_run_on_gtk_thread, on_complete)
            return

        def work() -> None:
            try:
                self._set_network_available_unlocked(available)
            finally:
                if on_complete is not None:
                    GLib.idle_add(_run_on_gtk_thread, on_complete)

        if is_mail_io_thread():
            work()
            return
        get_mail_io_thread().submit_front(work)

    def _set_network_available_unlocked(self, available: bool) -> None:
        stores_to_sync: list[tuple[str, Camel.Store]] = []
        going_online = False
        with self._lock:
            if self._network_available == available:
                return
            going_online = bool(available)
            self._network_available = available
            if self._session is not None:
                self._session.set_online(available)
            # Former go_online_sync: drop stale indexes once on offline→online.
            if going_online:
                self._folder_indexes.clear()
            for account_uid, store in self._stores.items():
                if isinstance(store, Camel.OfflineStore):
                    stores_to_sync.append((account_uid, store))
        for account_uid, store in stores_to_sync:
            self._sync_store_online_with_timeout_unlocked(store, account_uid)
        self._push_network_to_running_helpers(available)
        if available:
            self.offline_sync.schedule_all_accounts()

    def _apply_network_available_sync(self, available: bool) -> None:
        """Record network state without scheduling server work."""
        with self._lock:
            self._network_available = bool(available)
            session = self._session
        if session is not None:
            try:
                session.set_online(bool(available))
            except Exception:
                log.debug("Could not set Camel session online", exc_info=True)

    def go_online_sync(
        self,
        *,
        on_complete: Callable[[], None] | None = None,
    ) -> None:
        """Bring offline stores back online and drop cached folder indexes.

        Non-blocking: submits to the mail I/O thread (#400). Prefer
        :meth:`set_network_available` from the network monitor; this remains for
        explicit reconnect callers.
        """

        def work() -> None:
            try:
                self._go_online_sync_unlocked()
            finally:
                if on_complete is not None:
                    GLib.idle_add(_run_on_gtk_thread, on_complete)

        if is_mail_io_thread():
            work()
            return
        get_mail_io_thread().submit_front(work)

    def set_account_user_online(self, account_uid: str, online: bool) -> None:
        """Persist and apply per-account user online/offline state.

        Preference is saved immediately. Camel ``set_online_sync`` runs on the
        mail I/O thread without blocking the GTK main loop (Take Offline from a
        context menu must stay responsive).
        """
        from post.preferences import set_account_user_online as save_pref

        save_pref(account_uid, online)
        if is_mail_io_thread():
            self._apply_account_user_online_unlocked(account_uid)
            return
        get_mail_io_thread().submit_front(
            self._apply_account_user_online_unlocked, account_uid
        )

    def _apply_account_user_online_unlocked(self, account_uid: str) -> None:
        online = get_account_user_online(account_uid)
        store: Camel.Store | None = None
        effective = False
        with self._lock:
            candidate = self._stores.get(account_uid)
            if isinstance(candidate, Camel.OfflineStore):
                store = candidate
                effective = self._network_available and online
        if store is not None:
            try:
                store.set_online_sync(effective, None)
            except GLib.Error:
                log.debug(
                    "Could not set account %s online=%s",
                    account_uid,
                    effective,
                    exc_info=True,
                )
        if online:
            self.schedule_offline_body_sync(account_uid)
        else:
            self.cancel_offline_body_sync(account_uid)

    def _go_online_sync_unlocked(self) -> None:
        stores_to_online: list[tuple[str, Camel.Store]] = []
        with self._lock:
            self._network_available = True
            if self._session is not None:
                self._session.set_online(True)
            self._folder_indexes.clear()
            for account_uid, store in self._stores.items():
                if not get_account_user_online(account_uid):
                    continue
                if isinstance(store, Camel.OfflineStore):
                    stores_to_online.append((account_uid, store))
        for account_uid, store in stores_to_online:
            self._sync_store_online_with_timeout_unlocked(store, account_uid)
        self._push_network_to_running_helpers(True)
        self.offline_sync.schedule_all_accounts()

    def _sync_store_online_with_timeout_unlocked(
        self,
        store: Camel.Store,
        account_uid: str,
    ) -> None:
        """Apply online/offline for one store with a finite cancellable (#400).

        Failures are logged and swallowed so one dead OAuth account does not
        block reconnect for the rest of the account list.
        """
        cancellable = Gio.Cancellable()
        timer = threading.Timer(
            _NETWORK_RECONNECT_TIMEOUT_SECONDS, cancellable.cancel
        )
        timer.daemon = True
        timer.start()
        try:
            self._sync_store_online_state_unlocked(
                store, account_uid, cancellable=cancellable
            )
        except GLib.Error as exc:
            log.warning(
                "Store online sync failed or timed out for %s: %s",
                account_uid,
                exc.message,
            )
        finally:
            timer.cancel()

    def reload_registry(self) -> None:
        """Reconnect to EDS and drop cached Camel services (after account changes)."""
        with self._lock:
            self._stores.clear()
            self._transports.clear()
            self._folder_indexes.clear()
            self._correspondent_indexes.clear()
            self._correspondent_folder_stats.clear()
            self._correspondent_stamps.clear()
            self._folder_tree_cache.clear()
            self._server_folder_roles.clear()
            self._accounts_by_uid.clear()
            self._session = None
            registry = source_registry_new_sync(
                failure_message=EDS_REGISTRY_RECONNECT_ERROR
            )
            ensure_post_local_mail_transport(registry)
            registry = source_registry_new_sync(
                failure_message=EDS_REGISTRY_RECONNECT_ERROR
            )
            self.registry = registry
        self._drop_orphan_account_caches()

    def _mail_account_uids_from_registry(self) -> set[str] | None:
        """Mail Account source uids (enabled and disabled). None if listing failed."""
        try:
            sources = self.registry.list_sources("Mail Account")
        except Exception:
            log.exception("Could not list Mail Account sources for cache GC")
            return None
        if sources is None:
            return None
        live: set[str] = set()
        for source in sources:
            uid = source.get_uid()
            if uid:
                live.add(uid)
        return live

    def _drop_orphan_account_caches(self) -> None:
        """Delete Post caches whose EDS Mail Account source is gone (#366)."""
        live = self._mail_account_uids_from_registry()
        if live is None:
            return
        drop_orphan_account_caches(live)

    def list_accounts(self) -> list[MailAccount]:
        accounts: list[MailAccount] = []
        evolution_local_pref = get_show_evolution_local()
        hide_empty_builtin_local = is_builtin_local_store_empty(self.registry)
        bound = self._helper_bound_account_uid
        for source in self.registry.list_enabled("Mail Account"):
            uid = source.get_uid()
            if bound is not None and uid != bound:
                continue
            if uid == BUILTIN_LOCAL_UID:
                if evolution_local_pref is False:
                    continue
                if evolution_local_pref is None and hide_empty_builtin_local:
                    continue
            mail_ext = source.get_extension("Mail Account")
            if mail_ext.get_backend_name() in _SKIP_BACKENDS:
                continue
            if not should_list_local_account(source):
                continue
            accounts.append(self._mail_account_from_source(source))
            # Roles the server reported last time, until folders are listed (#568).
            folder_role_registry.load_saved_server_roles(uid)

        order = {
            "microsoft365": 0,
            "ews": 1,
            "imapx": 2,
            "imap": 3,
            "pop3": 4,
            "spool": 5,
            "maildir": 6,
        }
        accounts.sort(key=lambda a: (order.get(a.backend or "", 99), a.name))
        self._accounts_by_uid = {account.uid: account for account in accounts}
        return accounts

    def _mail_account_from_source(self, source: Any) -> MailAccount:
        mail_ext = source.get_extension("Mail Account")
        email = None
        identity_uid = mail_ext.get_identity_uid()
        from_name = None
        from_address = None
        transport_uid = None
        if identity_uid:
            identity = self.registry.ref_source(identity_uid)
            if identity and identity.has_extension("Mail Identity"):
                ident = identity.get_extension("Mail Identity")
                from_name = ident.get_name()
                from_address = ident.get_address()
                email = from_address
                if identity.has_extension("Mail Submission"):
                    submission = identity.get_extension("Mail Submission")
                    transport_uid = submission.get_transport_uid()
        return MailAccount(
            uid=source.get_uid(),
            name=source.get_display_name(),
            email=email,
            backend=mail_ext.get_backend_name(),
            identity_uid=identity_uid,
            from_name=from_name,
            from_address=from_address,
            transport_uid=transport_uid,
        )

    def list_sendable_accounts(self) -> list[MailAccount]:
        return [account for account in self.list_accounts() if account.can_send]

    @staticmethod
    def compose_from_accounts(
        sendable: list[MailAccount], preferred: MailAccount | None
    ) -> list[MailAccount]:
        return compose_from_accounts(sendable, preferred)

    def get_account(self, account_uid: str) -> MailAccount:
        with self._lock:
            account = self._accounts_by_uid.get(account_uid)
        if account is not None:
            return account
        for candidate in self.list_accounts():
            if candidate.uid == account_uid:
                return candidate
        raise ValueError(f"Unknown mail account: {account_uid}")

    def account_label(self, account_uid: str) -> str | None:
        """The account's display name, also when the account is turned off."""
        try:
            try:
                return self.get_account(account_uid).display_label
            except ValueError:
                source = self.registry.ref_source(account_uid)
                if source is None or not source.has_extension("Mail Account"):
                    return None
                return self._mail_account_from_source(source).display_label
        except Exception:
            # The label only adds detail to a message that must still be shown.
            log.warning("Could not look up account %s", account_uid, exc_info=True)
            return None

    def account_is_turned_off(self, account_uid: str) -> bool:
        """True when the account still exists but is disabled."""
        source = self.registry.ref_source(account_uid)
        return source is not None and not self.registry.check_enabled(source)

    def account_labels(self, account_uids: Iterable[str]) -> str | None:
        """The distinct account names, joined for use in a sentence."""
        labels = [self.account_label(uid) for uid in dict.fromkeys(account_uids)]
        # Naming only some of the accounts would be misleading.
        if not labels or None in labels:
            return None
        if len(labels) == 1:
            return labels[0]
        return f"{', '.join(labels[:-1])} and {labels[-1]}"

    def _call_without_service_lock(self, func: Callable[..., Any], /, *args: Any, **kwargs: Any) -> Any:
        """Run ``func`` with ``_lock`` fully released (all re-entrant levels).

        Camel connect / set_online can prompt for a password via the GTK main
        loop. Holding ``_lock`` across that deadlocks when the UI also needs the
        lock (for example ``get_account`` during startup).
        """
        depth = self._lock._recursion_count()
        if depth <= 0:
            return func(*args, **kwargs)
        for _ in range(depth):
            self._lock.release()
        try:
            return func(*args, **kwargs)
        finally:
            for _ in range(depth):
                self._lock.acquire()

    def _ensure_session(self) -> Camel.Session:
        if self._session is not None:
            self._session.set_online(self._network_available)
            return self._session

        from post.mail.camel_paths import resolve_camel_dirs

        user_data, user_cache = resolve_camel_dirs()
        if not is_mail_io_thread():
            Camel.init(user_data, False)

        self._session = MailSession(
            self.registry,
            password_prompt=self._password_prompt,
            on_auth_outcome=self._on_service_auth_outcome,
            user_data_dir=user_data,
            user_cache_dir=user_cache,
            online=self._network_available,
        )
        return self._session

    def get_store(self, account_uid: str) -> Camel.Store:
        with self._lock:
            return self._get_store_unlocked(account_uid)

    def get_store_for_sync(self, account_uid: str) -> Camel.Store:
        """Return a connected store for sync signal wiring."""
        return self.get_store(account_uid)

    def get_store_for_sync_if_ready(self, account_uid: str) -> Camel.Store | None:
        """Return a connected store without opening a new connection."""
        with self._lock:
            store = self._stores.get(account_uid)
        if store is None:
            return None
        if (
            store.get_connection_status()
            != Camel.ServiceConnectionStatus.CONNECTED
        ):
            return None
        return store

    def seed_folder_index(
        self,
        account_uid: str,
        folder_name: str,
        messages: list[dict],
        unread: int,
        total: int,
    ) -> None:
        """Install a folder index from disk cache without touching Camel."""
        self._store_folder_index(
            account_uid,
            folder_name,
            _FolderMessageIndex(
                messages=list(messages),
                unread=unread,
                total=total,
            ),
        )

    def repair_folder_index_message_headers(
        self,
        account_uid: str,
        folder_name: str,
        message_uid: str,
        loaded: dict,
    ) -> dict | None:
        """Overwrite folder-index envelope for ``message_uid`` from ``loaded`` (#375).

        Updates the in-memory index and persists disk cache when the stored
        subject/from disagree with Camel/MIME headers. Returns the repaired
        row, or ``None`` when no change was needed / the UID is unknown.
        """
        return self._repair_folder_index_message_headers_unlocked(
            account_uid,
            folder_name,
            message_uid,
            loaded,
        )

    def _repair_folder_index_message_headers_unlocked(
        self,
        account_uid: str,
        folder_name: str,
        message_uid: str,
        loaded: dict,
    ) -> dict | None:
        if not message_uid or not loaded:
            return None
        messages = self._folder_index_messages(account_uid, folder_name)
        if not messages:
            return None
        target_index: int | None = None
        for index, message in enumerate(messages):
            if str(message.get("uid") or "") == message_uid:
                target_index = index
                break
        if target_index is None:
            return None
        current = dict(messages[target_index])
        if not folder_index_headers_disagree(current, loaded):
            return None
        repaired = merge_folder_index_envelope(current, loaded)
        repaired["uid"] = message_uid
        messages[target_index] = repaired
        key = (account_uid, folder_name)
        existing = self._folder_indexes.get(key)
        unread = existing.unread if existing is not None else 0
        total = existing.total if existing is not None else len(messages)
        self._store_folder_index(
            account_uid,
            folder_name,
            _FolderMessageIndex(
                messages=list(messages),
                unread=unread,
                total=total,
            ),
        )
        folder_index_cache.save(
            account_uid,
            folder_name,
            list(messages),
            unread,
            total,
            grow_only=is_heavy_folder_name(folder_name),
        )
        search_trace(
            "folder_index_header_repair",
            account=account_uid,
            folder=folder_name,
            uid=message_uid,
            index_subject=str(current.get("subject") or "")[:80],
            loaded_subject=str(loaded.get("subject") or "")[:80],
        )
        return repaired

    def get_folder_index_snapshot(
        self,
        account_uid: str,
        folder_name: str,
    ) -> tuple[list[dict], int, int] | None:
        """Return the in-memory folder index when already loaded."""
        return self._get_folder_index_snapshot_unlocked(
            account_uid, folder_name
        )

    def get_folder_index_for_search(
        self,
        account_uid: str,
        folder_name: str,
    ) -> tuple[list[dict], int, int] | None:
        """Return RAM ∪ disk folder-index rows for search (#363).

        Does not replace the in-memory list index.
        """
        prepared = self._folder_index_for_search_unlocked(
            account_uid, folder_name
        )
        if prepared is None:
            return None
        messages, unread, total, _source = prepared
        return messages, unread, total

    def _folder_index_for_search_unlocked(
        self,
        account_uid: str,
        folder_name: str,
    ) -> tuple[list[dict], int, int, FolderIndexSource] | None:
        memory_messages: list[dict] | None = None
        memory_unread = 0
        memory_total = 0
        with self._lock:
            index = self._folder_indexes.get((account_uid, folder_name))
            if index is not None:
                memory_messages = list(index.messages)
                memory_unread = index.unread
                memory_total = index.total
        cached = folder_index_cache.load(account_uid, folder_name)
        if cached is None:
            if memory_messages is None:
                return None
            return (
                exclude_moved_provisional_messages(memory_messages),
                memory_unread,
                memory_total,
                "memory",
            )
        disk_messages, disk_unread, disk_total = cached
        if not memory_messages:
            return (
                exclude_moved_provisional_messages(list(disk_messages)),
                disk_unread,
                disk_total,
                "disk_cache",
            )
        unioned = exclude_moved_provisional_messages(
            union_folder_index_messages(memory_messages, disk_messages)
        )
        if len(unioned) != len(memory_messages):
            search_trace(
                "search_index_union_disk",
                account=account_uid,
                folder=folder_name,
                memory=len(memory_messages),
                disk=len(disk_messages),
                union=len(unioned),
            )
        unread = max(memory_unread, disk_unread)
        total = max(memory_total, disk_total, len(unioned))
        source: FolderIndexSource = (
            "disk_cache" if len(unioned) > len(memory_messages) else "memory"
        )
        return unioned, unread, total, source

    def _get_folder_index_snapshot_unlocked(
        self,
        account_uid: str,
        folder_name: str,
    ) -> tuple[list[dict], int, int] | None:
        with self._lock:
            index = self._folder_indexes.get((account_uid, folder_name))
        if index is None:
            return None
        return list(index.messages), index.unread, index.total

    def invalidate_folder_index(self, account_uid: str, folder_name: str) -> None:
        with self._lock:
            self._invalidate_folder_index(account_uid, folder_name)

    def invalidate_correspondent_index(self, account_uid: str) -> None:
        self._forget_correspondent_index(account_uid)
        correspondent_cache.invalidate(account_uid)

    def _forget_correspondent_index(self, account_uid: str) -> None:
        """Drop the in-memory correspondent index and everything tied to it."""
        with self._lock:
            self._correspondent_indexes.pop(account_uid, None)
            self._correspondent_folder_stats.pop(account_uid, None)
            self._correspondent_stamps.pop(account_uid, None)

    def invalidate_account_connection(self, account_uid: str) -> None:
        """Drop cached Camel store/transport so the next open uses fresh credentials.

        A running helper is killed without the crash callback, so the old
        session is not flushed and is not marked ``not_responding`` (#519).
        """
        if camel_helpers_enabled():
            if self._running_helper(account_uid) is not None:
                self._session_discard_uids.add(account_uid)
                # Invalidate and kill under one helper lock: a call queued in
                # between used to be killed in flight and sit until its 120 s
                # timeout, e.g. the startup folder list (#644).
                self._camel_pool.invalidate_and_kill(
                    account_uid,
                    "invalidate_account_connection",
                    [account_uid],
                    timeout=30.0,
                    notify_died=False,
                )
                release_flush_leases_for_account(account_uid)
                self._session_discard_uids.discard(account_uid)
            # Clear UI-side caches even when Camel lives in the helper.
            with self._lock:
                self._folder_tree_cache.pop(account_uid, None)
                for key in list(self._folder_indexes):
                    if key[0] == account_uid:
                        self._folder_indexes.pop(key, None)
                self._forget_correspondent_index(account_uid)
            return
        run_on_mail_thread(self._invalidate_account_connection_unlocked, account_uid)

    def _invalidate_account_connection_unlocked(self, account_uid: str) -> None:
        session: Camel.Session | None
        transport_uid: str | None = None
        with self._lock:
            self._stores.pop(account_uid, None)
            account = self._accounts_by_uid.get(account_uid)
            if account is not None:
                transport_uid = account.transport_uid
            if not transport_uid:
                try:
                    looked_up = self.get_account(account_uid)
                    transport_uid = looked_up.transport_uid
                except Exception:
                    transport_uid = None
            if transport_uid:
                self._transports.pop(transport_uid, None)
            self._folder_tree_cache.pop(account_uid, None)
            self._server_folder_roles.pop(account_uid, None)
            for key in list(self._folder_indexes):
                if key[0] == account_uid:
                    self._folder_indexes.pop(key, None)
            self._forget_correspondent_index(account_uid)
            session = self._session

        if session is None:
            return
        for service_uid in (account_uid, transport_uid):
            if not service_uid:
                continue
            try:
                service = session.ref_service(service_uid)
            except Exception:
                service = None
            if service is None:
                continue
            try:
                session.remove_service(service)
            except Exception:
                log.debug(
                    "Could not remove Camel service %s after credential change",
                    service_uid,
                    exc_info=True,
                )

    def get_inbox_folder_name(self, account_uid: str) -> str | None:
        """Return INBOX folder name, using the cached folder tree when available."""
        with self._lock:
            cached = self._folder_tree_cache.get(account_uid)
        if cached is not None:
            return guess_inbox_name(cached)
        return guess_inbox_name(self.list_folders(account_uid))

    def get_inbox_folder_name_cached(self, account_uid: str) -> str | None:
        """Return INBOX from the folder-tree cache, or None if not loaded yet.

        Do not guess ``INBOX``: Microsoft 365 and other backends often use a
        different Camel folder name, and a hardcoded fallback causes sync-watch
        errors (#153).
        """
        with self._lock:
            cached = self._folder_tree_cache.get(account_uid)
        if cached is not None:
            return guess_inbox_name(cached)
        return None

    def guess_inbox_from_folder_index(self, account_uid: str) -> str | None:
        """Best Inbox name from persisted folder-index files (no Camel)."""
        names = folder_index_cache.cached_folder_names(account_uid)
        if not names:
            return None
        inbox_names = [
            name for name in names if name.upper() in ("INBOX", "INBOX/")
        ]
        if len(inbox_names) > 1:
            best_name: str | None = None
            best_sort = -1.0
            for name in inbox_names:
                cached = folder_index_cache.load(account_uid, name)
                if cached is None or not cached[0]:
                    continue
                newest = 0.0
                for message in cached[0]:
                    for key in (
                        "sort_date",
                        "date_received",
                        "date_sent",
                        "date",
                    ):
                        raw = message.get(key)
                        if isinstance(raw, (int, float)) and raw > newest:
                            newest = float(raw)
                            break
                if best_name is None or newest > best_sort:
                    best_name = name
                    best_sort = newest
            if best_name is not None:
                return best_name
        return guess_inbox_name(
            [{"full_name": name, "display_name": name} for name in names]
        )

    def prepare_account_credentials(self, account_uid: str) -> None:
        """Refresh GOA tokens before mail I/O (may show account sign-in UI)."""
        source = self.registry.ref_source(account_uid)
        if source is None:
            return
        # GOA extension is on the collection parent, not the Mail Account (#478).
        if not source_uses_goa(self.registry, source):
            return
        outcome = ensure_goa_credentials(self.registry, source, None)
        self._apply_goa_ensure_outcome(account_uid, outcome)

    def ensure_account_ready_to_send(self, account_uid: str) -> None:
        """Refuse send when the account needs sign-in or GOA auth is dead (#488).

        Raises ``SendError`` so compose can toast immediately — including before
        a send-delay timer starts. Non-GOA accounts only check connect health.
        """
        if is_mail_io_thread():
            self._ensure_account_ready_to_send_unlocked(account_uid)
            return
        get_mail_io_thread().run_sync(
            self._ensure_account_ready_to_send_unlocked, account_uid
        )

    def _ensure_account_ready_to_send_unlocked(self, account_uid: str) -> None:
        if self.get_account_connect_health(account_uid) == "needs_sign_in":
            raise SendError(TOKEN_EXPIRED_FOLDER_MESSAGE)
        outcome = self._probe_goa_connect_health_unlocked(account_uid)
        if outcome == "failed" or (
            self.get_account_connect_health(account_uid) == "needs_sign_in"
        ):
            raise SendError(TOKEN_EXPIRED_FOLDER_MESSAGE)

    def _prepare_account_credentials_unlocked(
        self,
        account_uid: str,
        cancellable: Gio.Cancellable | None = None,
    ) -> None:
        source = self.registry.ref_source(account_uid)
        if source is None:
            return
        if not source_uses_goa(self.registry, source):
            return
        outcome = ensure_goa_credentials(self.registry, source, cancellable)
        self._apply_goa_ensure_outcome(account_uid, outcome)

    def reset_helper_ipc_goa_outcome(self) -> None:
        """Drop any EnsureCredentials result from the previous helper call."""
        self._helper_ipc_goa_outcome = None

    def take_helper_ipc_goa_outcome(self) -> GoaEnsureOutcome | None:
        """Return and clear the worst EnsureCredentials result for this call."""
        outcome = self._helper_ipc_goa_outcome
        self._helper_ipc_goa_outcome = None
        return outcome

    def _note_helper_ipc_goa_outcome(self, outcome: GoaEnsureOutcome) -> None:
        """Remember a probe result so the helper can send it to the UI.

        ``failed`` wins over ``ok``. ``cancelled`` is ignored (#168).
        """
        if outcome == "cancelled":
            return
        if self._helper_ipc_goa_outcome == "failed":
            return
        self._helper_ipc_goa_outcome = outcome

    def _adopt_helper_goa_ensure(
        self, account_uid: str, goa_out: list[str]
    ) -> None:
        """Apply a helper EnsureCredentials result to UI connect health."""
        if not goa_out:
            return
        outcome = goa_out[-1]
        if outcome not in ("ok", "failed"):
            return
        self._apply_goa_ensure_outcome(account_uid, outcome)

    def _apply_goa_ensure_outcome(
        self, account_uid: str, outcome: GoaEnsureOutcome
    ) -> None:
        """Map EnsureCredentials result to connect health (#478).

        ``cancelled`` must not change health (folder-list preempt, #168).
        The same outcome is recorded for helper IPC so the UI process, which
        owns the sidebar badge, sees a probe that ran in the Camel helper.
        """
        self._note_helper_ipc_goa_outcome(outcome)
        if outcome == "failed":
            self.set_account_connect_health(account_uid, "needs_sign_in")
        elif outcome == "ok":
            self.set_account_connect_health(account_uid, "ok")

    def _probe_goa_connect_health_unlocked(
        self,
        account_uid: str,
        *,
        cancellable: Gio.Cancellable | None = None,
    ) -> GoaEnsureOutcome | None:
        """EnsureCredentials for GOA accounts; update health. None if not GOA."""
        source = self.registry.ref_source(account_uid)
        if source is None:
            return None
        # Walk parent/siblings: Mail Account sources do not carry the GOA
        # extension themselves (#478).
        if not source_uses_goa(self.registry, source):
            return None
        outcome = ensure_goa_credentials(self.registry, source, cancellable)
        self._apply_goa_ensure_outcome(account_uid, outcome)
        return outcome

    def _get_store_unlocked(
        self,
        account_uid: str,
        *,
        cancellable: Gio.Cancellable | None = None,
        allow_online: bool = True,
    ) -> Camel.Store:
        bound = self._helper_bound_account_uid
        if bound is not None and account_uid != bound:
            raise ValueError(
                f"Camel helper bound to {bound}; refused store for {account_uid}"
            )
        if account_uid in self._stores:
            store = self._stores[account_uid]
            if not allow_online:
                # Leave a CONNECTED store connected. set_online_sync(False) can
                # expose a leftover INBOX summary and hide the live Inbox (#432).
                if (
                    store.get_connection_status()
                    != Camel.ServiceConnectionStatus.CONNECTED
                ):
                    self._call_without_service_lock(
                        self._apply_local_only_store_state_unlocked,
                        store,
                        account_uid,
                        cancellable=cancellable,
                    )
                self._configure_store_settings_unlocked(store, account_uid)
                return store
            if store.get_connection_status() == Camel.ServiceConnectionStatus.CONNECTED:
                self._call_without_service_lock(
                    self._sync_store_online_state_unlocked,
                    store,
                    account_uid,
                    cancellable=cancellable,
                )
                self._configure_store_settings_unlocked(store, account_uid)
                return store
            del self._stores[account_uid]

        source = self.registry.ref_source(account_uid)
        if source is None:
            raise ValueError(f"Unknown mail account: {account_uid}")

        if allow_online:
            self._call_without_service_lock(
                self._prepare_account_credentials_unlocked,
                account_uid,
                cancellable,
            )
        session = self._ensure_session()
        mail_ext = source.get_extension("Mail Account")
        service = session.add_service(
            account_uid, mail_ext.get_backend_name(), Camel.ProviderType.STORE
        )
        if service is None:
            raise RuntimeError(f"Could not create mail store for {account_uid}")

        source.camel_configure_service(service)
        store = service
        self._stores[account_uid] = store

        if allow_online:
            self._call_without_service_lock(
                self._sync_store_online_state_unlocked,
                store,
                account_uid,
                cancellable=cancellable,
            )
        else:
            self._call_without_service_lock(
                self._apply_local_only_store_state_unlocked,
                store,
                account_uid,
                cancellable=cancellable,
            )

        self._configure_store_settings_unlocked(store, account_uid)
        return store

    def _apply_local_only_store_state_unlocked(
        self,
        store: Camel.Store,
        account_uid: str,
        *,
        cancellable: Gio.Cancellable | None = None,
    ) -> None:
        """Load Camel's on-disk summary without contacting the server."""
        if not isinstance(store, Camel.OfflineStore):
            return
        try:
            store.set_online_sync(False, cancellable)
        except GLib.Error:
            log.debug(
                "Could not set store offline for local cache (%s)",
                account_uid,
                exc_info=True,
            )

    def _sync_store_online_state_unlocked(
        self,
        store: Camel.Store,
        account_uid: str,
        *,
        cancellable: Gio.Cancellable | None = None,
    ) -> None:
        """Connect / set online. Must not run while ``_lock`` is held."""
        effective = self._network_available and get_account_user_online(account_uid)
        try:
            if isinstance(store, Camel.OfflineStore):
                store.set_online_sync(effective, cancellable)
            elif effective:
                store.connect_sync(cancellable)
        except GLib.Error as exc:
            log.debug(
                "Store connect/online failed for %s", account_uid, exc_info=True
            )
            if effective:
                if is_sign_in_required_error(exc):
                    self.set_account_connect_health(account_uid, "needs_sign_in")
                elif self.get_account_connect_health(account_uid) != "needs_sign_in":
                    self.set_account_connect_health(account_uid, "not_connected")
            raise
        if effective:
            # Auth failures already set needs_sign_in via MailSession; keep that
            # even when OfflineStore stays usable for cached folders.
            if self.get_account_connect_health(account_uid) != "needs_sign_in":
                self.set_account_connect_health(account_uid, "ok")
        elif not get_account_user_online(account_uid):
            # Intentional offline — clear runtime degraded so Take Offline wins.
            self.set_account_connect_health(account_uid, "ok")

    @staticmethod
    def _configure_store_settings_unlocked(
        store: Camel.Store, account_uid: str
    ) -> None:
        apply_offline_settings_to_store(store, account_uid)

    @staticmethod
    def _apply_store_settings_to_transport(
        store: Camel.Store, transport: Camel.Transport
    ) -> None:
        """Copy mailbox settings from the account store onto the transport.

        GOA Microsoft 365 transport ESources are stubs (backend name only).
        Without the store's ``user`` / OAuth settings, Camel probes Graph
        ``mailFolders`` and fails with ResourceNotFound (#151).
        """
        try:
            settings = store.get_property("settings")
        except Exception:
            log.debug(
                "Could not read store settings for transport",
                exc_info=True,
            )
            return
        if settings is None:
            return
        transport.set_settings(settings)

    def _get_transport_unlocked(
        self,
        account_uid: str,
        cancellable: Gio.Cancellable | None = None,
    ) -> Camel.Transport:
        account = self.get_account(account_uid)
        transport_uid = account.transport_uid
        if not transport_uid:
            raise ValueError("No mail transport configured for this account")

        transport_source = self.registry.ref_source(transport_uid)
        if transport_source is None:
            raise ValueError(f"Unknown mail transport: {transport_uid}")

        mail_transport = transport_source.get_extension("Mail Transport")
        expected_backend = mail_transport.get_backend_name()

        if transport_uid in self._transports:
            transport = self._transports[transport_uid]
            if (
                transport.get_connection_status()
                == Camel.ServiceConnectionStatus.CONNECTED
            ):
                return transport
            del self._transports[transport_uid]

        self._call_without_service_lock(
            self._prepare_account_credentials_unlocked, account_uid
        )
        session = self._ensure_session()
        backend = expected_backend

        service = session.ref_service(transport_uid)
        if service is None:
            service = session.add_service(
                transport_uid, backend, Camel.ProviderType.TRANSPORT
            )
        if service is None:
            raise RuntimeError(f"Could not create mail transport for {account_uid}")

        transport_source.camel_configure_service(service)
        transport = service
        self._transports[transport_uid] = transport

        if (backend or "").lower() == "microsoft365":
            store = self._get_store_unlocked(account_uid, cancellable=cancellable)
            self._apply_store_settings_to_transport(store, transport)

        def _connect_transport() -> None:
            try:
                if hasattr(Camel, "OfflineTransport") and isinstance(
                    transport, Camel.OfflineTransport
                ):
                    transport.set_online_sync(True, cancellable)
                else:
                    transport.connect_sync(cancellable)
            except GLib.Error:
                log.debug(
                    "Transport connect failed for account %s",
                    account_uid,
                    exc_info=True,
                )
                if self.get_account_connect_health(account_uid) != "needs_sign_in":
                    self.set_account_connect_health(account_uid, "not_connected")
                raise
            if self.get_account_connect_health(account_uid) != "needs_sign_in":
                self.set_account_connect_health(account_uid, "ok")

        self._call_without_service_lock(_connect_transport)
        return transport

    def flush_send_queue(
        self, *, force: bool = False, retry_only: bool = False
    ) -> FlushSendQueueResult:
        """Try to send queued outbox messages.

        ``retry_only`` limits the pass to items waiting for a timed retry.
        """
        if camel_helpers_enabled():
            return self._flush_send_queue_via_helpers(
                force=force, retry_only=retry_only
            )
        if is_mail_io_thread():
            return self._flush_send_queue_unlocked(
                force=force, retry_only=retry_only
            )
        return get_mail_io_thread().run_sync(
            self._flush_send_queue_unlocked, force=force, retry_only=retry_only
        )

    def flush_account_send_queue(
        self, account_uid: str, *, force: bool = False, retry_only: bool = False
    ) -> dict[str, Any]:
        """Flush one account's Outbox from inside its Camel helper."""
        if is_mail_io_thread():
            result = self._flush_send_queue_unlocked(
                force=force, account_uid=account_uid, retry_only=retry_only
            )
        else:
            result = get_mail_io_thread().run_sync(
                self._flush_send_queue_unlocked,
                force=force,
                account_uid=account_uid,
                retry_only=retry_only,
            )
        return {
            "sent": result.sent,
            "error_message": result.error_message,
            "failed_account_uid": result.failed_account_uid,
            "parked_count": result.parked_count,
            "sign_in_required": result.sign_in_required,
        }

    def _flush_send_queue_via_helpers(
        self, *, force: bool, retry_only: bool = False
    ) -> FlushSendQueueResult:
        budgets: dict[str, float] = {}
        for queue_id, message in list_queued_outbound_messages():
            if retry_only and not is_outbound_due_for_retry(message):
                continue
            budgets[message.account_uid] = budgets.get(
                message.account_uid, 0.0
            ) + self._outbound_call_budget(queue_id, message)
        sent = 0
        parked_count = 0
        error_message: str | None = None
        failed_account_uid: str | None = None
        sign_in_required = False
        for account_uid in sorted(budgets):
            if not self.account_may_contact_server(account_uid):
                continue
            if retry_only and self.account_is_turned_off(account_uid):
                continue
            timeout = max(120.0, budgets[account_uid])
            # The sends run in the helper. Count them here, so that quitting
            # waits for them instead of cutting a send off (#604).
            self._begin_outbound_send()
            try:
                payload = self._camel_helper_call(
                    "flush_account_send_queue",
                    account_uid,
                    [account_uid],
                    {"force": force, "retry_only": retry_only},
                    timeout=timeout,
                )
            except CamelHelperError as exc:
                if exc.error_type == "SentCopyNotFiled":
                    if error_message is None:
                        error_message = format_sent_copy_failure_toast(
                            account=self.account_label(account_uid)
                        )
                        failed_account_uid = account_uid
                    continue
                log.warning(
                    "Send queue flush failed for account %s: %s",
                    account_uid,
                    exc,
                )
                if error_message is None:
                    error_message = user_send_error_message(exc)
                    label = self.account_label(account_uid)
                    if label:
                        error_message = f"{label}: {error_message}"
                    failed_account_uid = account_uid
                continue
            finally:
                self._end_outbound_send()
            if not isinstance(payload, dict):
                continue
            sent += int(payload.get("sent") or 0)
            parked_count += int(payload.get("parked_count") or 0)
            if payload.get("sign_in_required"):
                sign_in_required = True
            helper_error = payload.get("error_message")
            if error_message is None and helper_error:
                error_message = str(helper_error)
                failed_account_uid = (
                    str(payload.get("failed_account_uid") or "") or account_uid
                )
        return FlushSendQueueResult(
            sent=sent,
            error_message=error_message,
            failed_account_uid=failed_account_uid,
            parked_count=parked_count,
            sign_in_required=sign_in_required,
        )

    def flush_operation_queue(self, *, helper_timeout: float = 180.0) -> int:
        """Flush durable message mutations to the server (#462).

        With per-account helpers, execution runs in the helper Camel tree — never
        against the UI process Evolution dirs.
        """
        self._last_flush_hard_failures = []
        self._last_flush_undo_events = []
        if camel_helpers_enabled():
            accounts = sorted(
                {
                    operation.account_uid
                    for _queue_id, operation in list_queued_operations()
                }
            )
            flushed = 0
            for account_uid in accounts:
                if not self.account_may_contact_server(account_uid):
                    log.info(
                        "Skipping operation flush for %s until it can contact the server",
                        account_uid,
                    )
                    continue
                flushed += self._flush_account_operations_via_helper(
                    account_uid, helper_timeout=helper_timeout
                )
            # Runs even with an empty queue: a marker left behind by an
            # operation that no longer exists is what hides messages (#549).
            self._prune_orphaned_pending_removals()
            # Helper cleared durable pending on disk; refresh UI RAM (#503).
            self._reload_pending_local_removals_from_disk()
            self._notify_operation_flush_done(flushed)
            return flushed
        if is_mail_io_thread():
            result = self._flush_operation_queue_unlocked()
        else:
            result = get_mail_io_thread().run_sync(self._flush_operation_queue_unlocked)
        self._prune_orphaned_pending_removals()
        count, failures, undo_events = self._normalize_flush_operation_result(result)
        self._last_flush_hard_failures.extend(failures)
        self._last_flush_undo_events.extend(undo_events)
        self._notify_operation_flush_done(count)
        return count

    def _flush_account_operations_via_helper(
        self, account_uid: str, *, helper_timeout: float
    ) -> int:
        """Flush one account's queue, one operation per helper call (#549).

        The helper runs one call at a time. Flushing the whole queue in one
        call held it for as long as the queue was long, so a message read had
        to wait for every queued move. One call per operation releases the
        lock in between, and the loop pauses while an interactive call waits.
        A failed call ends this account's pass; operations already flushed count.
        A hard-failed operation does not end the pass (#605) unless
        ``_FLUSH_MAX_HARD_FAILURES_PER_PASS`` operations failed (a systemic
        problem, not one dead action).
        """
        flushed = 0
        hard_failed_ops = 0
        attempted: list[str] = []
        while True:
            self._yield_to_interactive_helper_work()
            try:
                result = self._camel_helper_call(
                    "flush_next_account_operation",
                    account_uid,
                    [account_uid, list(attempted)],
                    timeout=helper_timeout,
                )
            except Exception:
                log.exception(
                    "Failed to flush operation queue via helper for %s",
                    account_uid,
                )
                break
            step = result if isinstance(result, dict) else {}
            attempted_id = step.get("attempted_id")
            if not attempted_id:
                break
            attempted.append(str(attempted_id))
            flushed += int(step.get("flushed") or 0)
            failures, undo_events = self._flush_step_events(step)
            self._last_flush_hard_failures.extend(failures)
            self._last_flush_undo_events.extend(undo_events)
            if step.get("stop") or step.get("skip_account"):
                break
            if failures:
                hard_failed_ops += 1
                if hard_failed_ops >= _FLUSH_MAX_HARD_FAILURES_PER_PASS:
                    break
        return flushed

    @staticmethod
    def _flush_step_events(
        step: dict[str, Any],
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        failures = step.get("hard_failures") or []
        undo_events = step.get("undo_events") or []
        return (
            [item for item in failures if isinstance(item, dict)],
            [item for item in undo_events if isinstance(item, dict)],
        )

    def _yield_to_interactive_helper_work(self) -> None:
        """Let a waiting read or list load take the helper before the next op.

        The helper lock is not fair: without this pause the flush would take it
        again before a reader polling for it. Bounded so a stuck interactive
        job cannot stall the flush forever.
        """
        deadline = time.monotonic() + _FLUSH_YIELD_MAX_SECONDS
        while self.has_interactive_work_pending():
            if time.monotonic() >= deadline:
                return
            time.sleep(_FLUSH_YIELD_POLL_SECONDS)

    def flush_next_account_operation(
        self, account_uid: str, exclude_queue_ids: list[str] | None = None
    ) -> dict[str, Any]:
        """Flush the next queued mutation for one account (helper entry point).

        Runs exactly one operation (#462, #549). ``attempted_id`` is ``None``
        when nothing was left to try.
        """
        excluded = list(exclude_queue_ids or [])
        if is_mail_io_thread():
            step = self._flush_next_operation_unlocked(
                account_uid, exclude_queue_ids=excluded
            )
        else:
            step = get_mail_io_thread().run_sync(
                self._flush_next_operation_unlocked,
                account_uid,
                exclude_queue_ids=excluded,
            )
        return step.as_payload()

    @staticmethod
    def _normalize_flush_operation_result(
        result: Any,
    ) -> tuple[int, list[dict[str, Any]], list[dict[str, Any]]]:
        if isinstance(result, dict):
            failures = result.get("hard_failures") or []
            if not isinstance(failures, list):
                failures = []
            undo_events = result.get("undo_events") or []
            if not isinstance(undo_events, list):
                undo_events = []
            return (
                int(result.get("flushed") or 0),
                [item for item in failures if isinstance(item, dict)],
                [item for item in undo_events if isinstance(item, dict)],
            )
        return int(result or 0), [], []

    def consume_operation_flush_hard_failures(self) -> list[dict[str, Any]]:
        """Return and clear hard failures from the last flush (#503)."""
        failures = list(self._last_flush_hard_failures)
        self._last_flush_hard_failures = []
        return failures

    def consume_operation_flush_undo_events(self) -> list[dict[str, Any]]:
        """Return and clear transfer undo events from the last flush (#499)."""
        events = list(self._last_flush_undo_events)
        self._last_flush_undo_events = []
        return events

    def _notify_operation_flush_done(self, flushed: int) -> None:
        callback = self._operation_flush_done
        if callback is None:
            return
        failures = list(self._last_flush_hard_failures)
        undo_events = list(self._last_flush_undo_events)
        try:
            from gi.repository import GLib

            GLib.idle_add(callback, flushed, failures, undo_events)
        except Exception:
            log.debug("operation flush done callback failed", exc_info=True)

    def schedule_operation_queue_flush(
        self, account_uid: str | None = None
    ) -> None:
        """Kick a background flush without blocking the caller (#462)."""
        del account_uid  # reserved for future per-account prioritization
        with self._operation_flush_lock:
            if self._operation_flush_scheduled:
                return
            self._operation_flush_scheduled = True

        def worker() -> None:
            flushed = 0
            had_hard_failures = False
            try:
                flushed = self.flush_operation_queue()
                # Read before the UI idle callback consumes the stash (#499).
                had_hard_failures = bool(self._last_flush_hard_failures)
            except Exception:
                log.exception("Background operation-queue flush failed")
            finally:
                with self._operation_flush_lock:
                    self._operation_flush_scheduled = False
                # Continue only after real progress. Immediate retry after a
                # hard failure or offline defer spammed error toasts once
                # background flush started notifying the UI (#499).
                if (
                    count_queued_operations() > 0
                    and flushed > 0
                    and not had_hard_failures
                ):
                    self.schedule_operation_queue_flush()

        self.submit_background("flush_operation_queue", worker)

    def wait_for_operation_queue(self, timeout: float = 3.0) -> bool:
        """Wait briefly for an in-flight flush; leave remaining ops on disk (#462).

        Must not start a new long helper MOVE during quit — that pinned the
        shutdown path and left the window open/unresponsive (#443).
        """
        deadline = time.monotonic() + timeout
        while count_queued_operations() > 0:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                log.warning(
                    "Timed out waiting for %d queued operation(s); "
                    "leaving on disk for next launch",
                    count_queued_operations(),
                )
                return False
            with self._operation_flush_lock:
                in_flight = self._operation_flush_scheduled
            if not in_flight:
                # Nothing flushing; do not kick a 180s MOVE from quit.
                return count_queued_operations() <= 0
            time.sleep(min(0.1, max(0.05, remaining)))
        return True

    def count_queued_operations(self) -> int:
        return count_queued_operations()

    def count_queued_drafts(self) -> int:
        return count_queued_drafts()

    def flush_draft_queue(self) -> int:
        """Append queued drafts to Drafts folders after reconnect."""
        if camel_helpers_enabled():
            flushed = self._flush_draft_queue_via_helpers()
        elif is_mail_io_thread():
            flushed = self._flush_draft_queue_unlocked()
        else:
            flushed = get_mail_io_thread().run_sync(self._flush_draft_queue_unlocked)
        self.process_draft_removals()
        return flushed

    def flush_account_draft_queue(self, account_uid: str) -> int:
        """Upload one account's queued drafts from inside its Camel helper."""
        if is_mail_io_thread():
            return self._flush_draft_queue_unlocked(account_uid)
        return get_mail_io_thread().run_sync(
            self._flush_draft_queue_unlocked, account_uid
        )

    def _flush_draft_queue_via_helpers(self) -> int:
        folders: dict[str, list[str]] = {}
        for _queue_id, queued in list_queued_drafts():
            folders.setdefault(queued.account_uid, []).append(
                queued.drafts_folder_name
            )
        flushed = 0
        for account_uid in sorted(folders):
            if not self.account_may_contact_server(account_uid):
                continue
            timeout = max(
                120.0, (_DRAFT_TIMEOUT_SECONDS + 30.0) * len(folders[account_uid])
            )
            try:
                flushed += int(
                    self._camel_helper_call(
                        "flush_account_draft_queue",
                        account_uid,
                        [account_uid],
                        timeout=timeout,
                    )
                    or 0
                )
            except CamelHelperError:
                log.warning(
                    "Failed to upload queued drafts for account %s",
                    account_uid,
                    exc_info=True,
                )
            # The helper owns the upload; drop this process's copy of the list.
            with self._lock:
                for folder_name in set(folders[account_uid]):
                    self._folder_indexes.pop((account_uid, folder_name), None)
        return flushed

    def send_message(
        self,
        account_uid: str,
        *,
        to: list[str],
        cc: list[str] | None = None,
        bcc: list[str] | None = None,
        subject: str,
        body: str,
        body_html: str | None = None,
        in_reply_to: str | None = None,
        references: str | None = None,
        attachments: Sequence[ComposeAttachment] | None = None,
    ) -> None:
        with self._lock:
            self._send_message_unlocked(
                account_uid,
                to=to,
                cc=cc,
                bcc=bcc,
                subject=subject,
                body=body,
                body_html=body_html,
                in_reply_to=in_reply_to,
                references=references,
                attachments=attachments,
                from_queue=False,
            )

    def deliver_outbound_queue_item(
        self, queue_id: str, *, lock_held: bool = False
    ) -> None:
        """SMTP-deliver a persisted outbox item and remove it once Sent is filed.

        The item's lock (``OutboxLock``) is needed. A caller that holds it for
        the whole call says so with *lock_held*; otherwise it is taken here and
        ``OutboxItemBusy`` is raised if someone else has the item (#604).
        """
        if camel_helpers_enabled():
            queued = load_queued_outbound_message(queue_id)
            try:
                self._camel_helper_call(
                    "deliver_outbound_queue_item",
                    queued.account_uid,
                    [queue_id],
                    {"lock_held": lock_held},
                    timeout=self._outbound_call_budget(queue_id, queued),
                )
            except CamelHelperError as exc:
                self._reraise_helper_delivery_error(exc)
            return
        if is_mail_io_thread():
            self._deliver_outbound_queue_item_impl(queue_id, lock_held=lock_held)
            return
        get_mail_io_thread().run_sync(
            self._deliver_outbound_queue_item_impl, queue_id, lock_held=lock_held
        )

    @staticmethod
    def _outbound_call_budget(queue_id: str, queued: QueuedOutboundMessage) -> float:
        """Seconds a helper call that sends this item may take."""
        return (
            send_timeout_seconds(queued_send_size(queue_id, queued))
            + _SEND_CALL_SLACK_SECONDS
        )

    @staticmethod
    def _load_attachments_for_send(
        queue_id: str, queued: QueuedOutboundMessage
    ) -> list[ComposeAttachment]:
        """Load the attachments, or hold the message if one is missing (#604)."""
        try:
            return load_queued_attachments(queue_id, queued, strict=True)
        except MissingQueuedAttachment as exc:
            raise AttachmentMissing(exc.filename) from exc

    def _reraise_helper_delivery_error(self, exc: CamelHelperError) -> None:
        """Raise the error type the helper raised, so callers can act on it."""
        error_class = _HELPER_DELIVERY_ERRORS.get(exc.error_type or "")
        if error_class is None:
            raise exc
        message = str(exc).removeprefix(f"{exc.error_type}: ")
        raise error_class(message) from exc

    def _deliver_outbound_queue_item_impl(
        self, queue_id: str, lock_held: bool = False
    ) -> None:
        lock: OutboxLock | None = None
        if not lock_held:
            lock = OutboxLock.try_acquire(queue_id)
            if lock is None:
                raise OutboxItemBusy(OUTBOX_ITEM_BUSY)
        try:
            self._deliver_locked_outbound_item(queue_id)
        finally:
            if lock is not None:
                lock.release()

    def _deliver_locked_outbound_item(self, queue_id: str) -> None:
        with self._lock:
            queued = load_queued_outbound_message(queue_id)
            attachments = self._load_attachments_for_send(queue_id, queued)
        self._send_message_unlocked(
            queued.account_uid,
            to=queued.to,
            cc=queued.cc,
            bcc=queued.bcc,
            subject=queued.subject,
            body=queued.body,
            body_html=queued.body_html,
            in_reply_to=queued.in_reply_to,
            references=queued.references,
            attachments=attachments,
            from_queue=True,
            queue_id=queue_id,
        )

    def send_outbound_queue_item(self, queue_id: str) -> None:
        """Send a persisted outbox item (flush / retry path)."""
        self._begin_outbound_send()
        try:
            self.deliver_outbound_queue_item(queue_id)
        finally:
            self._end_outbound_send()

    def _send_message_unlocked(
        self,
        account_uid: str,
        *,
        to: list[str],
        cc: list[str] | None,
        bcc: list[str] | None,
        subject: str,
        body: str,
        body_html: str | None = None,
        in_reply_to: str | None,
        references: str | None,
        attachments: Sequence[ComposeAttachment] | None = None,
        from_queue: bool = False,
        queue_id: str | None = None,
    ) -> None:
        send_start = time.monotonic()
        log.debug(
            "Sending message account=%s to=%d cc=%d bcc=%d subject=%r",
            account_uid,
            len(to),
            len(cc or []),
            len(bcc or []),
            subject or "",
        )
        log.debug("Recipients to=%s cc=%s bcc=%s", to, cc, bcc)
        if queue_id:
            log.debug("Sending outbox item %s", queue_id)

        if self.account_is_turned_off(account_uid):
            # Not a failure of the message: it goes out with a timed retry once
            # the account is on again (#642).
            self._set_outbound_retry(queue_id, True)
            raise SendDeferred(ACCOUNT_TURNED_OFF)
        account = self.get_account(account_uid)
        from_address = account.from_address or account.email
        if not from_address:
            raise ValueError("No From address configured for this account")

        compose_kwargs = {
            "from_name": account.from_name,
            "from_address": from_address,
            "to": to,
            "cc": cc,
            "bcc": bcc,
            "subject": subject,
            "body": body,
            "body_html": body_html,
            "in_reply_to": in_reply_to,
            "references": references,
            "attachments": attachments,
        }
        queued_item = None
        if queue_id:
            try:
                queued_item = load_queued_outbound_message(queue_id)
            except FileNotFoundError:
                queued_item = None
        if (
            queued_item is not None
            and queued_item.message_id
            and queued_item.message_date
        ):
            outbound_ids = OutboundMimeIdentifiers(
                message_id=queued_item.message_id,
                date=queued_item.message_date,
            )
        else:
            outbound_ids = new_outbound_mime_identifiers(from_address)
            if queue_id:
                try:
                    remember_outbound_mime_identifiers(
                        queue_id,
                        outbound_ids.message_id,
                        outbound_ids.date,
                    )
                except FileNotFoundError:
                    log.debug(
                        "Outbox item %s vanished before its Message-ID was stored",
                        queue_id,
                    )
        already_submitted = queued_item is not None and queued_item.submitted
        postponed_since = (
            queued_item.postponed_since if queued_item is not None else None
        )
        # Set again below only if this attempt also ends in a retry.
        self._set_outbound_retry(queue_id, False)

        message = build_plain_mime_message(
            **compose_kwargs,
            include_bcc_header=False,
            message_id=outbound_ids.message_id,
            date=outbound_ids.date,
        )
        sent_message = build_plain_mime_message(
            **compose_kwargs,
            message_id=outbound_ids.message_id,
            date=outbound_ids.date,
        )

        sender = Camel.InternetAddress.new()
        sender.add(account.from_name or "", from_address)

        recipients = Camel.InternetAddress.new()
        for group in (to, cc or [], bcc or []):
            addrs = addresses_to_internet_address(group)
            if addrs is not None:
                recipients.cat(addrs)
        if recipients.length() == 0:
            raise ValueError("At least one recipient is required")

        if already_submitted:
            log.debug(
                "Outbox item %s was already accepted; filing the Sent copy",
                queue_id,
            )
            self._append_sent_copy_and_finish_queue_item(
                account_uid,
                sent_message,
                queue_id,
                send_start=send_start,
                from_queue=from_queue,
                server_saved_copy=queued_item.server_saved_copy,
            )
            return

        if account_uid == POST_LOCAL_ACCOUNT_UID:
            local_config = read_local_mail_config(self.registry)
            if local_config is not None and local_config.enabled:
                if can_deliver_locally(
                    local_config,
                    to=to,
                    cc=cc,
                    bcc=bcc,
                ):
                    deliver_local_message(
                        local_config,
                        message,
                        envelope_from=from_address,
                    )
                    self._stores.pop(account_uid, None)
                    for key in list(self._folder_indexes):
                        if key[0] == account_uid:
                            self._folder_indexes.pop(key, None)
                    self._forget_correspondent_index(account_uid)
                    self._mark_outbound_submitted(queue_id)
                    self._append_sent_copy_and_finish_queue_item(
                        account_uid,
                        sent_message,
                        queue_id,
                        send_start=send_start,
                        from_queue=from_queue,
                    )
                    return
                if not all_recipients_local(
                    to=to,
                    cc=cc,
                    bcc=bcc,
                    local_address=local_config.from_address,
                ):
                    raise SendError(SYSTEM_MAIL_EXTERNAL_RECIPIENTS)

        cancellable = Gio.Cancellable()
        send_size = (
            len(body)
            + len(body_html or "")
            + sum(len(item.data) for item in attachments or ())
        )
        send_timeout = send_timeout_seconds(send_size)
        timer = threading.Timer(send_timeout, cancellable.cancel)
        timer.start()
        transport: Camel.Transport | None = None
        ok = False
        smtp_start = time.monotonic()
        transport_uid = ""
        try:
            with self._lock:
                transport = self._get_transport_unlocked(account_uid, cancellable)
            transport_uid = account.transport_uid or ""
            # Check the provider before sending so the result and the queue
            # submission marker can be recorded together after acceptance.
            transport_saves_copy = self._transport_saves_sent_copy(transport)
            ok, sent_copy_saved = transport.send_to_sync(
                message, sender, recipients, cancellable
            )
            server_saved_copy = sent_copy_saved or transport_saves_copy
            if ok:
                self._mark_outbound_submitted(
                    queue_id, server_saved_copy=server_saved_copy
                )
        except GLib.Error as exc:
            log.debug(
                "SMTP send finished in %.2fs cancelled=%s",
                time.monotonic() - smtp_start,
                cancellable.is_cancelled(),
            )
            network_exc: BaseException = (
                TimeoutError() if cancellable.is_cancelled() else exc
            )
            # Our own timer, or the socket's: either way the send ran out of
            # time (#604).
            timed_out = cancellable.is_cancelled() or exc.matches(
                Gio.io_error_quark(), Gio.IOErrorEnum.TIMED_OUT
            )
            rejection = None
            if not cancellable.is_cancelled() and exc.matches(
                Camel.error_quark(), Camel.Error.ERROR_GENERIC
            ):
                rejection = server_rejection_error(exc.message)
            if isinstance(rejection, SendDeferred) or (
                rejection is None and is_queueable_network_error(network_exc)
            ):
                log.warning(
                    "Send postponed account=%s: %s", account_uid, exc.message
                )
                if queue_id is None and not from_queue:
                    self._queue_outbound_message_unlocked(
                        account_uid=account_uid,
                        to=to,
                        cc=cc,
                        bcc=bcc,
                        subject=subject,
                        body=body,
                        in_reply_to=in_reply_to,
                        references=references,
                        attachments=attachments,
                    )
                if isinstance(rejection, SendDeferred):
                    now = time.time()
                    since = postponed_since if postponed_since is not None else now
                    if now - since >= POSTPONE_LIMIT_SECONDS:
                        # Wording may call a permanent refusal temporary; do
                        # not retry it forever (#583).
                        log.warning(
                            "Send postponed for over %ds; holding account=%s",
                            POSTPONE_LIMIT_SECONDS,
                            account_uid,
                        )
                        self._set_outbound_postponed_since(queue_id, None)
                        raise postponed_too_long_error(rejection) from exc
                    self._set_outbound_postponed_since(queue_id, since)
                if timed_out:
                    timeouts = self._count_outbound_timeout(queue_id)
                    if timeouts >= TIMEOUT_RETRY_LIMIT:
                        # Retrying forever re-uploads the message every few
                        # minutes and holds up the others (#604).
                        log.warning(
                            "Send timed out %d times; holding account=%s",
                            timeouts,
                            account_uid,
                        )
                        self._set_outbound_retry(queue_id, False)
                        raise timed_out_too_often_error(timeouts) from exc
                    self._set_outbound_retry(queue_id, True)
                    raise SendTimedOut(MESSAGE_QUEUED) from exc
                self._set_outbound_retry(queue_id, True)
                raise rejection or SendQueued(MESSAGE_QUEUED) from exc
            # Any other outcome ends a run of postponements.
            self._set_outbound_postponed_since(queue_id, None)
            self._set_outbound_timeout_count(queue_id, 0)
            if cancellable.is_cancelled():
                log.warning(
                    "Send timed out after %ds account=%s",
                    send_timeout,
                    account_uid,
                )
                raise SendError(user_send_error_message(TimeoutError())) from exc
            log.warning(
                "Send failed account=%s in %.2fs: %s",
                account_uid,
                time.monotonic() - send_start,
                exc.message,
            )
            raise rejection or SendError(user_send_error_message(exc)) from exc
        finally:
            timer.cancel()
            if transport is not None:
                try:
                    transport.disconnect_sync(True, cancellable)
                except Exception:
                    log.debug("Failed to disconnect transport after send", exc_info=True)
            if transport_uid:
                with self._lock:
                    self._transports.pop(transport_uid, None)

        log.debug("SMTP send finished in %.2fs ok=%s", time.monotonic() - smtp_start, ok)

        if not ok:
            log.warning(
                "Send failed account=%s in %.2fs: transport returned false",
                account_uid,
                time.monotonic() - send_start,
            )
            raise SendError(user_send_error_message(RuntimeError("Could not send message")))

        self._append_sent_copy_and_finish_queue_item(
            account_uid,
            sent_message,
            queue_id,
            send_start=send_start,
            from_queue=from_queue,
            server_saved_copy=server_saved_copy,
        )

    @staticmethod
    def _transport_saves_sent_copy(transport: Camel.Transport) -> bool:
        provider = transport.get_provider()
        if provider is None:
            return False
        if provider.protocol == "microsoft365":
            # Camel submits MIME through Graph sendMail, which saves to Sent Items.
            return True
        if provider.protocol != "smtp":
            return False
        settings = transport.ref_settings()
        if not isinstance(settings, Camel.NetworkSettings):
            return False
        # Gmail saves SMTP submissions even when Camel cannot report the copy.
        host = (settings.get_host() or "").lower().rstrip(".")
        return host in {"smtp.gmail.com", "smtp.googlemail.com"}

    def _set_outbound_postponed_since(
        self, queue_id: str | None, since: float | None
    ) -> None:
        if not queue_id:
            return
        try:
            set_outbound_postponed_since(queue_id, since)
        except FileNotFoundError:
            log.debug("Outbox item %s vanished before its postpone time", queue_id)

    def _count_outbound_timeout(self, queue_id: str | None) -> int:
        """Count one more timed-out send of this item; return the new count."""
        if not queue_id:
            return 1
        try:
            count = load_queued_outbound_message(queue_id).timeout_count + 1
            set_outbound_timeout_count(queue_id, count)
        except FileNotFoundError:
            log.debug("Outbox item %s vanished before its timeout count", queue_id)
            return 1
        return count

    def _set_outbound_timeout_count(self, queue_id: str | None, count: int) -> None:
        if not queue_id:
            return
        try:
            set_outbound_timeout_count(queue_id, count)
        except FileNotFoundError:
            log.debug("Outbox item %s vanished before its timeout count", queue_id)

    def _set_outbound_retry(self, queue_id: str | None, pending: bool) -> None:
        if not queue_id:
            return
        try:
            set_outbound_retry_pending(queue_id, pending)
        except FileNotFoundError:
            log.debug("Outbox item %s vanished before its retry state", queue_id)

    def _mark_outbound_submitted(
        self, queue_id: str | None, *, server_saved_copy: bool = False
    ) -> None:
        if not queue_id:
            return
        try:
            mark_outbound_submitted(queue_id, server_saved_copy=server_saved_copy)
        except FileNotFoundError:
            log.debug(
                "Outbox item %s vanished before it was marked submitted",
                queue_id,
            )

    def _append_sent_copy_and_finish_queue_item(
        self,
        account_uid: str,
        sent_message: Camel.MimeMessage,
        queue_id: str | None,
        *,
        send_start: float,
        from_queue: bool = False,
        server_saved_copy: bool = False,
    ) -> None:
        try:
            stored = self._append_to_sent_folder_unlocked(
                account_uid, sent_message, server_saved_copy=server_saved_copy
            )
        except Exception:
            log.exception(
                "Failed to save a copy to Sent for account %s", account_uid
            )
            stored = False
        if server_saved_copy:
            # The server filed its own copy. This process only learns of it
            # when the Sent summary is refreshed (#622).
            self._schedule_sent_refresh_after_send(account_uid)
        if queue_id and not stored:
            try:
                set_outbound_sent_copy_error(queue_id, SENT_COPY_NOT_SAVED)
            except FileNotFoundError:
                log.debug("Outbox item %s vanished before Sent filing failed", queue_id)
                return
            raise SentCopyNotFiled(SENT_COPY_NOT_SAVED)
        if queue_id:
            remove_queued_outbound_message(queue_id)
        log.debug(
            "Send finished account=%s in %.2fs",
            account_uid,
            time.monotonic() - send_start,
        )

    def _queue_outbound_message_unlocked(
        self,
        *,
        account_uid: str,
        to: list[str],
        cc: list[str] | None,
        bcc: list[str] | None,
        subject: str,
        body: str,
        in_reply_to: str | None,
        references: str | None,
        attachments: Sequence[ComposeAttachment] | None = None,
    ) -> None:
        enqueue_outbound_message(
            QueuedOutboundMessage(
                account_uid=account_uid,
                to=to,
                cc=cc,
                bcc=bcc,
                subject=subject,
                body=body,
                in_reply_to=in_reply_to,
                references=references,
            ),
            attachment_payloads=attachments,
        )

    @staticmethod
    def _is_outbound_due(
        message: QueuedOutboundMessage, *, force: bool, retry_only: bool
    ) -> bool:
        if retry_only and not is_outbound_due_for_retry(message):
            return False
        if not force and is_outbound_parked(message):
            return False
        return force or is_outbound_ready_to_send(message)

    def _flush_send_queue_unlocked(
        self,
        *,
        force: bool = False,
        account_uid: str | None = None,
        retry_only: bool = False,
    ) -> FlushSendQueueResult:
        sent = 0
        error_message: str | None = None
        failed_account_uid: str | None = None
        parked_count = 0
        first_park_reason: str | None = None
        first_park_subject: str | None = None
        first_park_to: list[str] | None = None
        parked_account_uids: list[str] = []
        sign_in_required = False
        skip_accounts: set[str] = set()
        timed_out_by_account: dict[str, int] = {}
        for queue_id, listed in list_queued_outbound_messages():
            if account_uid is not None and listed.account_uid != account_uid:
                continue
            if listed.account_uid in skip_accounts:
                continue
            if not self._is_outbound_due(
                listed, force=force, retry_only=retry_only
            ):
                continue
            # Busy means a composer, another flush or a delete has the item.
            lock = OutboxLock.try_acquire(queue_id)
            if lock is None:
                continue
            # The list was read before the lock: the item may have been
            # deleted, edited or sent since, so look at it again (#604).
            try:
                queued = load_queued_outbound_message(queue_id)
            except FileNotFoundError:
                lock.release()
                continue
            except (OSError, ValueError, KeyError, TypeError):
                lock.release()
                log.warning("Skipping unreadable Outbox item %s", queue_id)
                continue
            if not self._is_outbound_due(
                queued, force=force, retry_only=retry_only
            ):
                lock.release()
                continue
            self._begin_outbound_send()
            try:
                try:
                    self._send_message_unlocked(
                        queued.account_uid,
                        to=queued.to,
                        cc=queued.cc,
                        bcc=queued.bcc,
                        subject=queued.subject,
                        body=queued.body,
                        body_html=queued.body_html,
                        in_reply_to=queued.in_reply_to,
                        references=queued.references,
                        attachments=self._load_attachments_for_send(
                            queue_id, queued
                        ),
                        from_queue=True,
                        queue_id=queue_id,
                    )
                except SentCopyNotFiled:
                    log.warning(
                        "Sent copy was not saved for outbox item %s",
                        queue_id,
                    )
                    if error_message is None:
                        error_message = format_sent_copy_failure_toast(
                            subject=queued.subject,
                            to=queued.to,
                            account=self.account_label(queued.account_uid),
                        )
                        failed_account_uid = queued.account_uid
                    continue
                except SendDeferred:
                    # The server answered, so later messages may still go out.
                    # (Or the account is off, and each message is marked for a
                    # retry.)
                    continue
                except SendTimedOut:
                    # A large message can time out where smaller ones do not,
                    # so go on; stop for this account after two in a row (#604).
                    timeouts = timed_out_by_account.get(queued.account_uid, 0) + 1
                    timed_out_by_account[queued.account_uid] = timeouts
                    if timeouts >= 2:
                        skip_accounts.add(queued.account_uid)
                    continue
                except SendQueued:
                    # Offline or unreachable: the rest of this account would
                    # fail the same way. Other accounts may still go out.
                    skip_accounts.add(queued.account_uid)
                    continue
                except SendError as exc:
                    if is_sign_in_required_error(exc):
                        log.warning(
                            "Queued message %s was not sent: %s",
                            queue_id,
                            exc.user_message,
                        )
                        skip_accounts.add(queued.account_uid)
                        sign_in_required = True
                        failed_account_uid = queued.account_uid
                        continue
                    if is_permanent_send_error(exc):
                        reason = user_send_error_message(exc)
                        try:
                            park_outbound_message(queue_id, reason)
                        except FileNotFoundError:
                            log.debug(
                                "Outbox item %s vanished before park", queue_id
                            )
                            continue
                        log.warning(
                            "Queued message %s was not sent: %s",
                            queue_id,
                            reason,
                        )
                        parked_count += 1
                        parked_account_uids.append(queued.account_uid)
                        if first_park_reason is None:
                            first_park_reason = reason
                            first_park_subject = queued.subject
                            first_park_to = queued.to
                        if failed_account_uid is None:
                            failed_account_uid = queued.account_uid
                        continue
                    log.warning(
                        "Queued message %s was not sent: %s",
                        queue_id,
                        exc.user_message,
                    )
                    continue
                except Exception as exc:
                    if is_sign_in_required_error(exc):
                        log.warning(
                            "Queued message %s was not sent: %s",
                            queue_id,
                            user_send_error_message(exc),
                        )
                        skip_accounts.add(queued.account_uid)
                        sign_in_required = True
                        failed_account_uid = queued.account_uid
                        continue
                    if is_permanent_send_error(exc):
                        reason = user_send_error_message(exc)
                        try:
                            park_outbound_message(queue_id, reason)
                        except FileNotFoundError:
                            continue
                        log.warning(
                            "Queued message %s was not sent: %s",
                            queue_id,
                            reason,
                        )
                        parked_count += 1
                        parked_account_uids.append(queued.account_uid)
                        if first_park_reason is None:
                            first_park_reason = reason
                            first_park_subject = queued.subject
                            first_park_to = queued.to
                        if failed_account_uid is None:
                            failed_account_uid = queued.account_uid
                        continue
                    log.exception("Failed to send queued message %s", queue_id)
                    continue
                else:
                    sent += 1
            finally:
                self._end_outbound_send()
                lock.release()
        if parked_count and first_park_reason:
            error_message = format_outbox_failure_toast(
                first_park_reason,
                count=parked_count,
                subject=first_park_subject,
                to=first_park_to,
                account=self.account_labels(parked_account_uids),
            )
        return FlushSendQueueResult(
            sent=sent,
            error_message=error_message,
            failed_account_uid=failed_account_uid,
            parked_count=parked_count,
            sign_in_required=sign_in_required,
        )

    def _flush_operation_queue_unlocked(
        self, account_uid: str | None = None
    ) -> dict[str, Any]:
        """Flush every queued operation, one at a time (in-process path).

        With helpers the UI drives the same single-operation step through
        ``flush_next_account_operation`` so the helper lock is released
        between operations (#549).
        """
        flushed = 0
        hard_failures: list[dict[str, Any]] = []
        undo_events: list[dict[str, Any]] = []
        attempted: set[str] = set()
        skipped_accounts: set[str] = set()
        hard_failed_ops = 0
        while True:
            step = self._flush_next_operation_unlocked(
                account_uid,
                exclude_queue_ids=attempted,
                exclude_account_uids=skipped_accounts,
            )
            if step.attempted_id is None:
                break
            attempted.add(step.attempted_id)
            flushed += step.flushed
            hard_failures.extend(step.hard_failures)
            undo_events.extend(step.undo_events)
            if step.skip_account and step.account_uid is not None:
                skipped_accounts.add(step.account_uid)
            if step.stop:
                break
            if step.hard_failures:
                hard_failed_ops += 1
                if hard_failed_ops >= _FLUSH_MAX_HARD_FAILURES_PER_PASS:
                    break
        return {
            "flushed": flushed,
            "hard_failures": hard_failures,
            "undo_events": undo_events,
        }

    def _flush_next_operation_unlocked(
        self,
        account_uid: str | None,
        *,
        exclude_queue_ids: Iterable[str] = (),
        exclude_account_uids: Iterable[str] = (),
    ) -> _FlushStep:
        """Run the first queued operation that was not tried yet in this pass."""
        step = _FlushStep()
        excluded_ids = set(exclude_queue_ids)
        excluded_accounts = set(exclude_account_uids)
        for queue_id, operation in list_queued_operations():
            if account_uid is not None and operation.account_uid != account_uid:
                continue
            if queue_id in excluded_ids or operation.account_uid in excluded_accounts:
                continue
            step.attempted_id = queue_id
            step.account_uid = operation.account_uid
            self._flushing_operation_queue = True
            try:
                self._flush_queued_operation_unlocked(queue_id, operation, step)
            finally:
                self._flushing_operation_queue = False
            break
        return step

    def _prune_orphaned_pending_removals(
        self,
        account_uid: str | None = None,
        *,
        min_age_seconds: float = _ORPHAN_PENDING_MIN_AGE_SECONDS,
    ) -> None:
        """Un-hide messages whose queued move no longer exists (#549).

        Pure file work, so it runs in the UI process and does not need the
        helper. ``account_uid=None`` covers every account.

        A pending-removal marker hides UIDs until their queued MOVE finishes.
        If the queue holds nothing for those UIDs, the marker can only hide
        messages that are still where they were. Markers younger than
        ``min_age_seconds`` are left alone: one may have been written an
        instant before its operation was queued.
        """
        queued: dict[tuple[str, str], set[str]] = {}
        for _queue_id, operation in list_queued_operations():
            queued.setdefault(
                (operation.account_uid, operation.folder_name), set()
            ).update(str(uid) for uid in operation.message_uids if uid)
        for (account, folder_name), uids in (
            pending_removals_store.load_all_pending_removals().items()
        ):
            if account_uid is not None and account != account_uid:
                continue
            orphans = uids - queued.get((account, folder_name), set())
            if not orphans:
                continue
            age = pending_removals_store.pending_age_seconds(account, folder_name)
            if age is None or age < min_age_seconds:
                continue
            log.warning(
                "Dropping %d orphaned pending removal(s) in %s/%s: no queued "
                "operation covers them (#549)",
                len(orphans),
                account,
                folder_name,
            )
            self._clear_pending_local_removals(
                account, folder_name, sorted(orphans)
            )

    def _flush_queued_operation_unlocked(
        self, queue_id: str, operation: QueuedOperation, step: _FlushStep
    ) -> None:
        """Execute one queued operation and record the outcome in *step*."""
        if not self.account_may_contact_server(operation.account_uid):
            log.warning(
                "Queued operation %s (%s) deferred: account cannot "
                "contact the server (%s)",
                queue_id,
                operation.op_type,
                operation.account_uid,
            )
            step.skip_account = True
            step.stop = not self._network_available
            return
        self._flushing_queue_ids.add(queue_id)
        # Lease and re-read under the queue lock: the window may have merged
        # UIDs into this operation since it was listed, and those must run
        # too, not be removed with it unexecuted (#605).
        claimed = claim_queued_operation(queue_id, operation.account_uid)
        if claimed is None:
            # Undone or flushed elsewhere since it was listed.
            self._flushing_queue_ids.discard(queue_id)
            return
        operation = claimed
        try:
            result = self._execute_queued_operation_unlocked(operation)
        except Exception as exc:
            if is_sign_in_required_error(exc):
                self.set_account_connect_health(
                    operation.account_uid, "needs_sign_in"
                )
                log.warning(
                    "Queued operation %s (%s) waiting for sign-in (%s)",
                    queue_id,
                    operation.op_type,
                    operation.account_uid,
                )
                step.skip_account = True
                return
            if is_queueable_network_error(exc):
                log.warning(
                    "Queued operation %s (%s) deferred: network unavailable",
                    queue_id,
                    operation.op_type,
                )
                step.stop = True
                return
            # Stale UID already gone from Graph/Camel — drop and continue
            # so one dead set_seen does not block Archive flush (#503).
            if isinstance(exc, GLib.Error) and (
                self._is_missing_message_error(exc)
                or self._is_graph_item_not_found_error(exc)
            ):
                log.info(
                    "Queued operation %s (%s): message already gone; "
                    "dropping (#503)",
                    queue_id,
                    operation.op_type,
                )
                if operation.op_type in {
                    "archive",
                    "move_to_trash",
                    "move_to_folder",
                }:
                    self._clear_pending_local_removals(
                        operation.account_uid,
                        operation.folder_name,
                        list(operation.message_uids),
                    )
                remove_queued_operation(queue_id)
                step.flushed += 1
                return
            log.exception(
                "Failed to flush queued operation %s (%s)",
                queue_id,
                operation.op_type,
            )
            # Hard failure: clear pending so the list can show the rows
            # again and tell the UI to reload (#503). Count the attempt and
            # keep the op for a retry; after MAX_OPERATION_ATTEMPTS drop it
            # with a visible reason. The pass carries on with the next
            # operation, so one dead action cannot block the queue (#605).
            if operation.op_type in {
                "archive",
                "move_to_trash",
                "move_to_folder",
            }:
                self._clear_pending_local_removals(
                    operation.account_uid,
                    operation.folder_name,
                    list(operation.message_uids),
                )
            operation.attempts += 1
            dropped = operation.attempts >= MAX_OPERATION_ATTEMPTS
            error_text = str(exc)
            if dropped:
                log.warning(
                    "Queued operation %s (%s) dropped after %d failed attempts",
                    queue_id,
                    operation.op_type,
                    operation.attempts,
                )
                remove_queued_operation(queue_id)
                error_text = (
                    f"{operation.op_type} in {operation.folder_name} gave up "
                    f"after {operation.attempts} attempts: {error_text}"
                )
            else:
                try:
                    enqueue_operation(operation, queue_id=queue_id)
                except OSError:
                    log.warning(
                        "Could not record failed attempt for %s",
                        queue_id,
                        exc_info=True,
                    )
            step.hard_failures.append(
                {
                    "account_uid": operation.account_uid,
                    "folder_name": operation.folder_name,
                    "message_uids": list(operation.message_uids),
                    "op_type": operation.op_type,
                    "error": error_text,
                    "attempts": operation.attempts,
                    "dropped": dropped,
                }
            )
            return
        else:
            if operation.op_type in {
                "archive",
                "move_to_trash",
                "move_to_folder",
            }:
                requested = [str(uid) for uid in operation.message_uids if uid]
                moved = [
                    str(uid)
                    for uid in (result or {}).get("moved_uids") or requested
                    if uid
                ]
                moved_set = set(moved)
                remaining = [
                    uid for uid in requested if uid not in moved_set
                ]
                if moved:
                    self._clear_pending_local_removals(
                        operation.account_uid,
                        operation.folder_name,
                        moved,
                    )
                    dest_folder = (result or {}).get("destination_folder")
                    dest_uids = [
                        str(uid)
                        for uid in (result or {}).get("destination_uids")
                        or []
                        if uid
                    ]
                    step.undo_events.append(
                        {
                            "account_uid": operation.account_uid,
                            "source_folder": operation.folder_name,
                            "moved_uids": moved,
                            "destination_folder": dest_folder,
                            "destination_uids": dest_uids,
                            "op_type": operation.op_type,
                        }
                    )
                if remaining:
                    # Partial soft-succeed: keep the remainder queued (#503).
                    log.warning(
                        "Queued operation %s partially flushed "
                        "(%d moved, %d remaining)",
                        queue_id,
                        len(moved),
                        len(remaining),
                    )
                    operation.message_uids = remaining
                    enqueue_operation(operation, queue_id=queue_id)
                else:
                    remove_queued_operation(queue_id)
                    step.flushed += 1
            else:
                remove_queued_operation(queue_id)
                step.flushed += 1
        finally:
            self._flushing_queue_ids.discard(queue_id)
            release_flush_lease(queue_id)

    def _flush_draft_queue_unlocked(self, account_uid: str | None = None) -> int:
        flushed = 0
        self._flushing_draft_queue = True
        try:
            for queue_id, queued in list_queued_drafts():
                if account_uid is not None and queued.account_uid != account_uid:
                    continue
                try:
                    attachments = load_queued_draft_attachments(queue_id, queued)
                    folder_name, uploaded_uid = self._save_draft_unlocked(
                        queued.account_uid,
                        to=queued.to,
                        cc=queued.cc,
                        bcc=queued.bcc,
                        subject=queued.subject,
                        body=queued.body,
                        body_html=queued.body_html,
                        in_reply_to=queued.in_reply_to,
                        references=queued.references,
                        existing_uid=queued.existing_uid,
                        drafts_folder_name=queued.drafts_folder_name,
                        attachments=attachments,
                        replaces=queued.replaces,
                    )
                except Exception:
                    log.exception(
                        "Failed to flush queued draft %s for account %s",
                        queue_id,
                        queued.account_uid,
                    )
                    continue
                else:
                    if is_queued_draft_id(queue_id):
                        record_uploaded_draft(
                            queue_id, queued.account_uid, folder_name, uploaded_uid
                        )
                        remove_queued_draft(queue_id)
                    elif uploaded_uid:
                        # Sent or discarded while it was uploading.
                        self._delete_replaced_draft_unlocked(
                            queued.account_uid, folder_name, uploaded_uid
                        )
                    flushed += 1
        finally:
            self._flushing_draft_queue = False
        return flushed

    def _execute_queued_operation_unlocked(
        self, operation: QueuedOperation
    ) -> dict[str, Any]:
        if operation.op_type == "move_to_trash":
            return self._move_messages_to_trash_unlocked(
                operation.account_uid,
                operation.folder_name,
                list(operation.message_uids),
            )
        if operation.op_type == "archive":
            return self._archive_messages_unlocked(
                operation.account_uid,
                operation.folder_name,
                list(operation.message_uids),
            )
        if operation.op_type == "move_to_folder":
            if not operation.destination_folder:
                raise ValueError("Queued move is missing destination folder")
            return self._move_messages_unlocked(
                operation.account_uid,
                operation.folder_name,
                operation.destination_folder,
                list(operation.message_uids),
            )
        if operation.op_type == "set_seen":
            if operation.seen is None:
                raise ValueError("Queued seen update is missing seen flag")
            return self._set_messages_seen_unlocked(
                operation.account_uid,
                operation.folder_name,
                list(operation.message_uids),
                seen=operation.seen,
            )
        if operation.op_type == "set_flagged":
            if operation.flagged is None:
                raise ValueError("Queued flagged update is missing flagged flag")
            return self._set_messages_flagged_unlocked(
                operation.account_uid,
                operation.folder_name,
                list(operation.message_uids),
                flagged=operation.flagged,
            )
        raise ValueError(f"Unknown queued operation: {operation.op_type}")

    def _sent_folder_name_unlocked(
        self, account_uid: str, *, server_saved_copy: bool = False
    ) -> str | None:
        account = self.get_account(account_uid)
        if not account.identity_uid:
            return None

        identity = self.registry.ref_source(account.identity_uid)
        if identity is None or not identity.has_extension("Mail Submission"):
            return None

        submission = identity.get_extension("Mail Submission")
        if not submission.get_use_sent_folder():
            return None

        uri = submission.get_sent_folder()
        configured = folder_name_from_uri(uri, store_uid=account_uid)
        if not configured and (
            account_uid == POST_LOCAL_ACCOUNT_UID or account.backend in LOCAL_BACKENDS
        ):
            configured = folder_name_from_uri(uri, store_uid=BUILTIN_LOCAL_UID)

        if configured and not server_saved_copy:
            return configured
        if server_saved_copy and not configured:
            return None

        # A cached name match can be the legacy Sent folder. Look for the
        # server role in an updated tree before falling back to a name.
        with self._lock:
            cached = self._folder_tree_cache.get(account_uid) or []
        sent_info = find_sent_folder(cached, allow_name_fallback=False)
        if sent_info is None:
            sent_info = find_sent_folder(self._list_folders_unlocked(account_uid))
        server_folder = sent_info["full_name"] if sent_info is not None else None
        if server_saved_copy:
            return configured if configured != server_folder else None
        return server_folder

    def _append_to_sent_folder_unlocked(
        self,
        account_uid: str,
        message: Camel.MimeMessage,
        *,
        server_saved_copy: bool = False,
    ) -> bool:
        """Return True when the Sent copy is stored, or when none is required."""
        folder_name = self._sent_folder_name_unlocked(
            account_uid, server_saved_copy=server_saved_copy
        )
        if not folder_name:
            return True

        folder = self._open_folder_unlocked(account_uid, folder_name)
        if folder is None:
            log.warning(
                "Sent folder %r is not available for account %s",
                folder_name,
                account_uid,
            )
            return False

        cancellable = Gio.Cancellable()
        timer = threading.Timer(_SEND_TIMEOUT_SECONDS, cancellable.cancel)
        timer.start()
        append_start = time.monotonic()
        info = self._sent_message_info()
        try:
            ok, appended_uid = folder.append_message_sync(message, info, cancellable)
        except GLib.Error as exc:
            if cancellable.is_cancelled():
                log.warning(
                    "Sent folder append timed out after %ds folder=%r",
                    _SEND_TIMEOUT_SECONDS,
                    folder_name,
                )
            else:
                log.warning(
                    "Failed to save a copy to Sent folder %r: %s",
                    folder_name,
                    exc.message,
                )
            return False
        finally:
            timer.cancel()

        if not ok:
            log.warning("Could not append message to Sent folder %r", folder_name)
            return False

        if appended_uid:
            message_uid = str(appended_uid)
            info_after = folder_get_message_info(folder, message_uid)
            if info_after is not None and not (
                info_after.get_flags() & Camel.MessageFlags.SEEN
            ):
                try:
                    self._mark_message_seen_unlocked(
                        folder, account_uid, folder_name, message_uid
                    )
                except Exception:
                    log.debug(
                        "Failed to mark appended sent message as read",
                        exc_info=True,
                    )

        log.debug(
            "Sent folder append finished in %.2fs folder=%r",
            time.monotonic() - append_start,
            folder_name,
        )

        try:
            folder.refresh_info_sync(None)
        except GLib.Error:
            log.debug("Failed to refresh Sent folder after append", exc_info=True)
        self._invalidate_folder_index(account_uid, folder_name)
        return True

    def folder_refreshed_at(
        self, account_uid: str, folder_name: str
    ) -> float | None:
        """Wall-clock time this process last refreshed the folder, if it did (#622)."""
        return self._folder_refreshed_at.get((account_uid, folder_name))

    def _note_folder_refreshed(self, account_uid: str, folder_name: str) -> None:
        self._folder_refreshed_at[(account_uid, folder_name)] = time.time()

    def _server_sent_folder_name_unlocked(self, account_uid: str) -> str | None:
        """The folder the account's server files sent mail in, by role."""
        with self._lock:
            cached = self._folder_tree_cache.get(account_uid) or []
        sent_info = find_sent_folder(cached, allow_name_fallback=False)
        if sent_info is None:
            sent_info = find_sent_folder(self._list_folders_unlocked(account_uid))
        return sent_info["full_name"] if sent_info is not None else None

    def start_background_folder_refresh(self, account_uid: str) -> None:
        """Keep folders that are not open current, one at a time (#624).

        Runs in the account helper. Every interval it queues one background
        job that refreshes the least recently refreshed folder. Background
        jobs wait for interactive ones, and foreground work cancels a running
        refresh (preemptible scope), so reading and searching are not slowed.
        """

        queued = threading.Event()

        def run_one() -> None:
            queued.clear()
            self._refresh_one_stale_folder(account_uid)

        def loop() -> None:
            while True:
                time.sleep(_BACKGROUND_REFRESH_INTERVAL_SECONDS)
                if queued.is_set():
                    # The last one has not run yet (the mail thread was busy);
                    # do not stack them up.
                    continue
                try:
                    queued.set()
                    get_mail_io_thread().submit_background(run_one)
                except Exception:
                    queued.clear()
                    log.debug("Could not queue a background refresh", exc_info=True)

        threading.Thread(
            target=loop, name="background-folder-refresh", daemon=True
        ).start()

    def _stale_folder_to_refresh(self, account_uid: str) -> str | None:
        """The folder to refresh next, or None (#624).

        Real folders only, not Archive/Trash/Junk (they have their own
        indexer, #208). Never refreshed first, then the oldest refresh. A
        folder refreshed within the interval is left alone; that covers the
        open folder, which the window polls.
        """
        with self._lock:
            tree = list(self._folder_tree_cache.get(account_uid) or [])
        now = time.time()
        candidates: list[tuple[float, int, str]] = []
        for position, folder in enumerate(tree):
            name = folder.get("full_name")
            if not isinstance(name, str) or not name:
                continue
            if is_post_local_folder(name) or not folder_can_contain_messages(folder):
                continue
            if is_heavy_folder_name(name, account_uid):
                continue
            last = self._folder_refreshed_at.get((account_uid, name))
            if last is not None and now - last < _BACKGROUND_REFRESH_INTERVAL_SECONDS:
                continue
            candidates.append((last or 0.0, position, name))
        if not candidates:
            return None
        return min(candidates)[2]

    def _refresh_one_stale_folder(self, account_uid: str) -> None:
        """Refresh one folder that is not open, as preemptible background work."""
        try:
            if account_is_user_offline(account_uid):
                return
            if not self.account_may_contact_server(account_uid):
                return
            folder_name = self._stale_folder_to_refresh(account_uid)
            if folder_name is None:
                return
            folder = self._open_folder_unlocked(
                account_uid, folder_name, allow_online=False
            )
            if folder is None:
                return
            with self._best_effort_scope(
                _BACKGROUND_REFRESH_TIMEOUT_SECONDS
            ) as cancellable:
                folder.refresh_info_sync(cancellable)
            self._note_folder_refreshed(account_uid, folder_name)
            self._update_index_after_background_refresh(account_uid, folder_name)
            log.debug("Background refresh of %s/%s done", account_uid, folder_name)
        except GLib.Error as exc:
            log.info(
                "Background folder refresh did not finish for %s: %s",
                account_uid,
                exc.message,
            )
        except Exception:
            log.info(
                "Background folder refresh failed for %s", account_uid, exc_info=True
            )

    def _update_index_after_background_refresh(
        self, account_uid: str, folder_name: str
    ) -> None:
        """Rebuild a refreshed folder's list from its local summary (#601).

        Invalidating instead dropped the saved list on disk every few
        minutes, which the window falls back to while the helper is busy.
        Only a folder that already had a list is rebuilt; no server call.
        """
        had_index = (account_uid, folder_name) in self._folder_indexes or (
            folder_index_cache.load(account_uid, folder_name) is not None
        )
        if not had_index:
            return
        index = self._build_folder_index_unlocked(account_uid, folder_name, sync=False)
        index = self._store_folder_index(account_uid, folder_name, index)
        if index.messages:
            folder_index_cache.save(
                account_uid,
                folder_name,
                index.messages,
                index.unread,
                index.total,
            )

    def _schedule_sent_refresh_after_send(self, account_uid: str) -> None:
        """Refresh the server's Sent folder soon after a send it filed itself.

        Never blocks the send and never fails it: the Outbox item is already
        done (#604). The refresh runs later as preemptible background work.
        """
        for delay in _SENT_REFRESH_DELAYS_SECONDS:
            timer = threading.Timer(
                delay, self._queue_sent_refresh, args=(account_uid,)
            )
            timer.daemon = True
            timer.start()

    def _queue_sent_refresh(self, account_uid: str) -> None:
        try:
            get_mail_io_thread().submit_background(
                self._refresh_server_sent_folder, account_uid
            )
        except Exception:
            log.debug("Could not queue the Sent refresh", exc_info=True)

    def _refresh_server_sent_folder(self, account_uid: str) -> None:
        """Pull messages the server filed in Sent into the local summary (#622)."""
        try:
            if not self._network_available:
                return
            folder_name = self._server_sent_folder_name_unlocked(account_uid)
            if not folder_name:
                return
            last = self._folder_refreshed_at.get((account_uid, folder_name))
            if (
                last is not None
                and time.time() - last < _SENT_REFRESH_MIN_GAP_SECONDS
            ):
                return
            folder = self._open_folder_unlocked(
                account_uid, folder_name, allow_online=False
            )
            if folder is None:
                return
            with self._best_effort_scope(
                _SENT_REFRESH_TIMEOUT_SECONDS
            ) as cancellable:
                folder.refresh_info_sync(cancellable)
            self._note_folder_refreshed(account_uid, folder_name)
            self._invalidate_folder_index(account_uid, folder_name)
        except GLib.Error as exc:
            log.info(
                "Sent refresh after send did not finish for %s: %s",
                account_uid,
                exc.message,
            )
        except Exception:
            log.info(
                "Sent refresh after send failed for %s", account_uid, exc_info=True
            )

    def _drafts_folder_name_unlocked(
        self,
        account_uid: str,
        *,
        cancellable: Gio.Cancellable | None = None,
    ) -> str | None:
        with self._lock:
            cached = self._folder_tree_cache.get(account_uid)
        folders = (
            cached
            if cached is not None
            else self._list_folders_unlocked(account_uid, cancellable=cancellable)
        )
        drafts_info = find_drafts_folder(folders)
        if drafts_info is None:
            return None
        return drafts_info.get("full_name")

    def _sent_message_info(self) -> Camel.MessageInfo | None:
        seen_flag = getattr(Camel.MessageFlags, "SEEN", None)
        if seen_flag is None:
            return None
        info = Camel.MessageInfo.new()
        info.set_flags(seen_flag, seen_flag)
        return info

    def _draft_message_info(self) -> Camel.MessageInfo | None:
        draft_flag = getattr(Camel.MessageFlags, "DRAFT", None)
        if draft_flag is None:
            return None
        info = Camel.MessageInfo.new()
        info.set_flags(draft_flag, draft_flag)
        return info

    def _delete_message_unlocked(
        self, account_uid: str, folder_name: str, message_uid: str
    ) -> None:
        folder = self._require_folder_unlocked(account_uid, folder_name)
        if folder_get_message_info(folder, message_uid) is None:
            # Setting flags on a message the summary lacks would do nothing.
            folder.refresh_info_sync(None)
        deleted = Camel.MessageFlags.DELETED
        folder.set_message_flags(camel_uid_to_api(message_uid), deleted, deleted)
        folder.expunge_sync(None)
        try:
            folder.refresh_info_sync(None)
        except GLib.Error:
            log.debug("Failed to refresh folder after delete", exc_info=True)
        self._invalidate_folder_index(account_uid, folder_name)

    def _delete_replaced_draft_unlocked(
        self, account_uid: str, folder_name: str, message_uid: str
    ) -> None:
        """Remove the copy a newly uploaded draft replaces; keep both on failure."""
        try:
            self._delete_message_unlocked(account_uid, folder_name, message_uid)
        except Exception:
            log.warning(
                "Could not delete the replaced draft %s in %r",
                message_uid,
                folder_name,
                exc_info=True,
            )

    def _append_draft_unlocked(
        self,
        account_uid: str,
        folder_name: str,
        message: Camel.MimeMessage,
        *,
        cancellable: Gio.Cancellable | None = None,
    ) -> str | None:
        folder = self._open_folder_unlocked(
            account_uid, folder_name, cancellable=cancellable
        )
        if folder is None:
            raise RuntimeError(f"Drafts folder {folder_name!r} is not available")

        info = self._draft_message_info()
        uids_before = set(folder_get_uids(folder) or ())
        try:
            result = folder.append_message_sync(message, info, cancellable)
            if isinstance(result, tuple):
                ok, appended_uid = result
            else:
                ok = bool(result)
                appended_uid = None
        except GLib.Error as exc:
            raise RuntimeError(f"Could not save draft: {exc.message}") from exc

        if not ok:
            raise RuntimeError("Could not append message to Drafts folder")

        try:
            folder.refresh_info_sync(cancellable)
        except GLib.Error:
            log.debug("Failed to refresh Drafts folder after append", exc_info=True)
        self._invalidate_folder_index(account_uid, folder_name)

        if appended_uid:
            return str(appended_uid)
        # Never guess: a wrong ID deletes another draft on the next save.
        added = [u for u in folder_get_uids(folder) or () if u not in uids_before]
        return str(added[0]) if len(added) == 1 else None

    def _queue_draft_unlocked(
        self,
        account_uid: str,
        folder_name: str,
        *,
        to: list[str] | None,
        cc: list[str] | None,
        bcc: list[str] | None,
        subject: str,
        body: str,
        body_html: str | None,
        in_reply_to: str | None,
        references: str | None,
        existing_uid: str | None,
        attachments: Sequence[ComposeAttachment] | None,
        queue_id: str | None = None,
        replaces: dict[str, str] | None = None,
    ) -> tuple[str, str]:
        replace_uid: str | None = None
        if existing_uid and is_queued_draft_id(existing_uid):
            # A queued edit may already be due to replace a server draft.
            previous = load_queued_draft(existing_uid)
            replace_uid = previous.existing_uid
            replaces = replaces or previous.replaces
            remove_queued_draft(existing_uid)
            queue_id = existing_uid
        elif existing_uid:
            replace_uid = existing_uid

        queue_id = enqueue_draft(
            QueuedDraft(
                account_uid=account_uid,
                drafts_folder_name=folder_name,
                to=to,
                cc=cc,
                bcc=bcc,
                subject=subject,
                body=body,
                body_html=body_html,
                in_reply_to=in_reply_to,
                references=references,
                existing_uid=replace_uid,
                replaces=replaces,
            ),
            attachment_payloads=attachments,
            queue_id=queue_id,
        )
        return folder_name, queue_id

    def save_draft(
        self,
        account_uid: str,
        *,
        to: list[str] | None = None,
        cc: list[str] | None = None,
        bcc: list[str] | None = None,
        subject: str,
        body: str,
        body_html: str | None = None,
        in_reply_to: str | None = None,
        references: str | None = None,
        existing_uid: str | None = None,
        drafts_folder_name: str | None = None,
        attachments: Sequence[ComposeAttachment] | None = None,
        cancellable: Gio.Cancellable | None = None,
        replaces: dict[str, str] | None = None,
    ) -> tuple[str, str]:
        """Save or update a draft. Returns (drafts_folder_name, message_uid).

        ``existing_uid`` is a draft of the same account. ``replaces`` names a
        draft of another account to remove once this one is on the server.
        """
        attachments = self._coerce_compose_attachments(attachments)
        if camel_helpers_enabled():
            attachment_payload = None
            if attachments:
                attachment_payload = [
                    {
                        "filename": item.filename,
                        "mime_type": item.mime_type,
                        "data": item.data,
                    }
                    for item in attachments
                ]
            result = self._camel_helper_call(
                "save_draft",
                account_uid,
                [account_uid],
                {
                    "to": to,
                    "cc": cc,
                    "bcc": bcc,
                    "subject": subject,
                    "body": body,
                    "body_html": body_html,
                    "in_reply_to": in_reply_to,
                    "references": references,
                    "existing_uid": existing_uid,
                    "drafts_folder_name": drafts_folder_name,
                    "attachments": attachment_payload,
                    "replaces": replaces,
                },
                timeout=max(120.0, _DRAFT_TIMEOUT_SECONDS + 30.0),
            )
            if not (isinstance(result, (list, tuple)) and len(result) == 2):
                raise RuntimeError("Helper save_draft returned an invalid result")
            if replaces or existing_uid:
                self.process_draft_removals()
            return str(result[0]), str(result[1])
        saved = run_on_mail_thread(
            self._save_draft_unlocked,
            account_uid,
            to=to,
            cc=cc,
            bcc=bcc,
            subject=subject,
            body=body,
            body_html=body_html,
            in_reply_to=in_reply_to,
            references=references,
            existing_uid=existing_uid,
            drafts_folder_name=drafts_folder_name,
            attachments=attachments,
            cancellable=cancellable,
            replaces=replaces,
        )
        if replaces or existing_uid:
            self.process_draft_removals()
        return saved

    @staticmethod
    def _coerce_compose_attachments(
        attachments: Sequence[Any] | None,
    ) -> list[ComposeAttachment] | None:
        if not attachments:
            return None
        coerced: list[ComposeAttachment] = []
        for item in attachments:
            if isinstance(item, ComposeAttachment):
                coerced.append(item)
                continue
            if isinstance(item, dict):
                data = item.get("data")
                if isinstance(data, bytearray):
                    data = bytes(data)
                if not isinstance(data, bytes):
                    data = b""
                coerced.append(
                    ComposeAttachment(
                        filename=str(item.get("filename") or "attachment"),
                        mime_type=str(
                            item.get("mime_type") or "application/octet-stream"
                        ),
                        data=data,
                    )
                )
                continue
            raise TypeError(f"Unsupported draft attachment type: {type(item)!r}")
        return coerced

    def _save_draft_unlocked(
        self,
        account_uid: str,
        *,
        to: list[str] | None,
        cc: list[str] | None,
        bcc: list[str] | None,
        subject: str,
        body: str,
        body_html: str | None,
        in_reply_to: str | None,
        references: str | None,
        existing_uid: str | None,
        drafts_folder_name: str | None,
        attachments: Sequence[ComposeAttachment] | None = None,
        cancellable: Gio.Cancellable | None = None,
        replaces: dict[str, str] | None = None,
    ) -> tuple[str, str]:
        attachments = self._coerce_compose_attachments(attachments)
        if existing_uid:
            if is_queued_draft_id(existing_uid):
                replaces = replaces or load_queued_draft(existing_uid).replaces
            else:
                existing_uid = resolve_draft_uid(account_uid, existing_uid)
        account = self.get_account(account_uid)
        from_address = account.from_address or account.email
        if not from_address:
            raise ValueError("No From address configured for this account")

        message = build_draft_mime_message(
            from_name=account.from_name,
            from_address=from_address,
            to=to,
            cc=cc,
            bcc=bcc,
            subject=subject,
            body=body,
            body_html=body_html,
            in_reply_to=in_reply_to,
            references=references,
            attachments=attachments,
        )

        own_cancellable = cancellable is None
        if cancellable is None:
            cancellable = Gio.Cancellable()
        timer = threading.Timer(_DRAFT_TIMEOUT_SECONDS, cancellable.cancel)
        timer.start()

        def _queue_local() -> tuple[str, str]:
            folder = drafts_folder_name
            if not folder:
                with self._lock:
                    cached_tree = self._folder_tree_cache.get(account_uid)
                if cached_tree:
                    drafts_info = find_drafts_folder(cached_tree)
                    if drafts_info is not None:
                        folder = drafts_info.get("full_name")
            if not folder:
                folder = "Drafts"
            return self._queue_draft_unlocked(
                account_uid,
                folder,
                to=to,
                cc=cc,
                bcc=bcc,
                subject=subject,
                body=body,
                body_html=body_html,
                in_reply_to=in_reply_to,
                references=references,
                existing_uid=existing_uid,
                attachments=attachments,
                replaces=replaces,
            )

        try:
            folder_name = drafts_folder_name or self._drafts_folder_name_unlocked(
                account_uid, cancellable=cancellable
            )
            if not folder_name:
                if cancellable.is_cancelled():
                    if self._flushing_draft_queue:
                        raise RuntimeError("Draft save timed out")
                    return _queue_local()
                raise RuntimeError("No Drafts folder is configured for this account")

            if not self._network_available and not self._flushing_draft_queue:
                return self._queue_draft_unlocked(
                    account_uid,
                    folder_name,
                    to=to,
                    cc=cc,
                    bcc=bcc,
                    subject=subject,
                    body=body,
                    body_html=body_html,
                    in_reply_to=in_reply_to,
                    references=references,
                    existing_uid=existing_uid,
                    attachments=attachments,
                    replaces=replaces,
                )

            # The old copy goes only after the new one is on the server.
            queued_id: str | None = None
            replaced_uid = existing_uid
            if existing_uid and is_queued_draft_id(existing_uid):
                queued_id = existing_uid
                replaced_uid = load_queued_draft(existing_uid).existing_uid

            try:
                appended_uid = self._append_draft_unlocked(
                    account_uid,
                    folder_name,
                    message,
                    cancellable=cancellable,
                )
            except RuntimeError as exc:
                if self._flushing_draft_queue:
                    raise
                cause = exc.__cause__
                offline = is_network_unavailable_error(exc) or (
                    isinstance(cause, BaseException)
                    and is_network_unavailable_error(cause)
                )
                needs_sign_in = is_sign_in_required_error(exc) or (
                    isinstance(cause, BaseException)
                    and is_sign_in_required_error(cause)
                )
                cancelled = cancellable.is_cancelled()
                if (
                    offline
                    or needs_sign_in
                    or cancelled
                    or "working online" in str(exc).lower()
                    or "timed out" in str(exc).lower()
                ):
                    if needs_sign_in:
                        self.set_account_connect_health(account_uid, "needs_sign_in")
                    return self._queue_draft_unlocked(
                        account_uid,
                        folder_name,
                        to=to,
                        cc=cc,
                        bcc=bcc,
                        subject=subject,
                        body=body,
                        body_html=body_html,
                        in_reply_to=in_reply_to,
                        references=references,
                        existing_uid=existing_uid,
                        attachments=attachments,
                        replaces=replaces,
                    )
                raise

            if cancellable.is_cancelled() and not appended_uid:
                if self._flushing_draft_queue:
                    raise RuntimeError("Draft save timed out")
                return self._queue_draft_unlocked(
                    account_uid,
                    folder_name,
                    to=to,
                    cc=cc,
                    bcc=bcc,
                    subject=subject,
                    body=body,
                    body_html=body_html,
                    in_reply_to=in_reply_to,
                    references=references,
                    existing_uid=existing_uid,
                    attachments=attachments,
                    replaces=replaces,
                )

            if replaces:
                add_draft_removal(**replaces)
            if appended_uid == replaced_uid:
                appended_uid = None
            if queued_id:
                remove_queued_draft(queued_id)
            if replaced_uid:
                self._delete_replaced_draft_unlocked(
                    account_uid, folder_name, replaced_uid
                )

            # The upload worked even without an ID, so it is not an error.
            return folder_name, appended_uid or ""
        except GLib.Error as exc:
            if self._flushing_draft_queue:
                raise
            if (
                cancellable.is_cancelled()
                or is_network_unavailable_error(exc)
                or is_sign_in_required_error(exc)
            ):
                if is_sign_in_required_error(exc):
                    self.set_account_connect_health(account_uid, "needs_sign_in")
                return _queue_local()
            raise
        finally:
            timer.cancel()
            if own_cancellable and cancellable.is_cancelled():
                log.debug(
                    "Draft save cancelled or timed out after %ds account=%s",
                    _DRAFT_TIMEOUT_SECONDS,
                    account_uid,
                )

    def delete_draft(
        self, account_uid: str, folder_name: str, message_uid: str
    ) -> None:
        """Delete one draft. The account helper calls this by name."""
        self._delete_draft(account_uid, folder_name, message_uid)

    def _delete_draft(
        self, account_uid: str, folder_name: str, message_uid: str
    ) -> None:
        if camel_helpers_enabled():
            if is_queued_draft_id(message_uid):
                self._discard_queued_draft(message_uid)
                return
            self._camel_helper_call(
                "delete_draft",
                account_uid,
                [account_uid, folder_name, message_uid],
            )
            with self._lock:
                self._folder_indexes.pop((account_uid, folder_name), None)
            return
        run_on_mail_thread(
            self._delete_draft_unlocked,
            account_uid,
            folder_name,
            message_uid,
        )

    @staticmethod
    def _discard_queued_draft(queue_id: str) -> None:
        """Drop a queued draft and note the server copies it was to replace."""
        queued = load_queued_draft(queue_id)
        if queued.existing_uid:
            add_draft_removal(
                queued.account_uid, queued.drafts_folder_name, queued.existing_uid
            )
        if queued.replaces:
            add_draft_removal(**queued.replaces)
        remove_queued_draft(queue_id)

    def _delete_draft_unlocked(
        self, account_uid: str, folder_name: str, message_uid: str
    ) -> None:
        if is_queued_draft_id(message_uid):
            self._discard_queued_draft(message_uid)
            return
        server_uid = resolve_draft_uid(account_uid, message_uid)
        if server_uid is None:
            return
        with self._lock:
            self._delete_message_unlocked(account_uid, folder_name, server_uid)

    def process_draft_removals(self) -> None:
        """Remove replaced and sent drafts; failures are retried later."""
        if self._helper_bound_account_uid is not None:
            return  # The window process owns this: it spans accounts.
        attempted: set[str] = set()
        while True:
            pending = [
                item for item in list_draft_removals() if item[0] not in attempted
            ]
            if not pending:
                return
            for removal_id, draft in pending:
                attempted.add(removal_id)
                if not is_queued_draft_id(
                    draft["uid"]
                ) and not self.account_may_contact_server(draft["account_uid"]):
                    continue
                try:
                    self._delete_draft(
                        draft["account_uid"], draft["folder"], draft["uid"]
                    )
                except Exception:
                    log.warning(
                        "Could not remove the draft %s in %r",
                        draft["uid"],
                        draft["folder"],
                        exc_info=True,
                    )
                    continue
                remove_draft_removal(removal_id)

    def get_correspondents(self, account_uid: str) -> list[Correspondent]:
        return run_on_mail_thread(self._get_correspondents_unlocked, account_uid)

    def get_correspondents_cached(self, account_uid: str) -> list[Correspondent]:
        """Return in-memory correspondents without joining the mail thread."""
        with self._lock:
            cached = self._correspondent_indexes.get(account_uid)
            if cached is None:
                return []
            return list(cached)

    def correspondents_stamp(
        self, account_uid: str
    ) -> correspondent_cache.Stamp | None:
        """Change token of the correspondent cache file (a single ``stat``).

        The composer compares it with the token it last loaded at to decide
        whether a reload can bring anything new (#547).
        """
        return correspondent_cache.stamp(account_uid)

    def _get_correspondents_unlocked(self, account_uid: str) -> list[Correspondent]:
        """Return the correspondents, re-reading the cache file if it changed.

        The cache file is the source of truth (#547): the camel helper keeps
        writing it, so the in-memory index is only trusted while the file still
        has the stamp it was loaded at. An unchanged file costs one ``stat``.
        """
        current = correspondent_cache.stamp(account_uid)
        with self._lock:
            cached = self._correspondent_indexes.get(account_uid)
            if cached is not None and self._correspondent_stamps.get(
                account_uid, False
            ) == current:
                return list(cached)
        snapshot = correspondent_cache.load_snapshot(account_uid)
        if snapshot is None:
            # No usable file yet: build from local folder indexes and persist,
            # unless another process wrote the file in the meantime (its file
            # wins). An empty result is not remembered, so a file that appears
            # later is picked up by the next call.
            folders = self._build_correspondent_folders_unlocked(account_uid)
            correspondents = aggregate_correspondents(folders.values())
            if not correspondents:
                return []
            correspondent_cache.save(
                account_uid, correspondents, folders=folders, if_absent=True
            )
            snapshot = correspondent_cache.load_snapshot(account_uid)
            if snapshot is None:
                # The file could not be written: keep the built index in memory.
                self._remember_correspondents(
                    account_uid,
                    correspondents,
                    folders=folders,
                    file_stamp=correspondent_cache.stamp(account_uid),
                )
                return list(correspondents)
        self._remember_correspondents(
            account_uid,
            snapshot.correspondents,
            folders=snapshot.folders,
            file_stamp=snapshot.stamp,
        )
        return list(snapshot.correspondents)

    def _store_folder_index(
        self,
        account_uid: str,
        folder_name: str,
        index: _FolderMessageIndex,
    ) -> _FolderMessageIndex:
        """Install a folder index and merge correspondents (#313).

        Drops durable pending-removal UIDs so Camel rebuilds do not resurrect
        locally archived rows onto disk (#503/#502).
        """
        index = self._index_without_pending_removals(account_uid, folder_name, index)
        with self._lock:
            self._folder_indexes[(account_uid, folder_name)] = index
        self._merge_correspondents_from_folder(
            account_uid,
            folder_name,
            index.messages,
            confirmed_empty=index.confirmed_empty,
        )
        return index

    def _remember_correspondents(
        self,
        account_uid: str,
        correspondents: list[Correspondent],
        *,
        folders: dict[str, list[Correspondent]] | None,
        file_stamp: correspondent_cache.Stamp | None,
    ) -> None:
        """Keep an index in memory, tagged with the file stamp it matches."""
        with self._lock:
            self._correspondent_indexes[account_uid] = correspondents
            self._correspondent_stamps[account_uid] = file_stamp
            if folders is not None:
                self._correspondent_folder_stats[account_uid] = folders
            else:
                self._correspondent_folder_stats.pop(account_uid, None)

    def _is_sent_folder_for_correspondents(
        self, account_uid: str, folder_name: str
    ) -> bool:
        with self._lock:
            tree = list(self._folder_tree_cache.get(account_uid) or [])
        return is_sent_folder_name(tree, folder_name)

    def _merge_correspondents_from_folder(
        self,
        account_uid: str,
        folder_name: str,
        messages: list[dict],
        *,
        confirmed_empty: bool = False,
    ) -> None:
        """Replace one folder's correspondent contribution and re-aggregate.

        ``messages`` must be the folder's full message list: counts are
        recomputed from it and replace the previous contribution, so repeated
        stores of the same folder never inflate counts (#544). An empty list
        clears the contribution only with ``confirmed_empty``; otherwise the
        previous contribution is kept.
        """
        if not folder_feeds_correspondents(folder_name, account_uid):
            return
        if not messages and not confirmed_empty:
            return
        items = collect_correspondents(
            messages,
            is_sent_folder=self._is_sent_folder_for_correspondents(
                account_uid, folder_name
            ),
        )
        # The write is based on the cache file, not on this process's memory:
        # the helper writes the same file, and a stale in-memory map would
        # overwrite its contributions (#547). An account's first folder starts
        # the file from scratch; contributions are per folder, so a partial
        # index is exact for the folders it covers and other folders join as
        # they are stored (#544). Memory only saves re-parsing the file, and
        # only while the file still has the stamp memory was derived from.
        with self._lock:
            known = None
            if account_uid in self._correspondent_stamps:
                known_folders = self._correspondent_folder_stats.get(account_uid)
                if known_folders is not None:
                    known = (self._correspondent_stamps[account_uid], known_folders)
        merged, folders, file_stamp = correspondent_cache.update_folder(
            account_uid,
            folder_name,
            items,
            aggregate_correspondents,
            known=known,
        )
        self._remember_correspondents(
            account_uid, merged, folders=folders, file_stamp=file_stamp
        )

    def _correspondent_folder_names_unlocked(self, account_uid: str) -> list[str]:
        """Folder names that may feed autocomplete (cached tree / indexes only)."""
        names: set[str] = set()
        with self._lock:
            for folder in self._folder_tree_cache.get(account_uid) or []:
                full_name = folder.get("full_name")
                if full_name:
                    names.add(full_name)
            for key_account, folder_name in self._folder_indexes:
                if key_account == account_uid:
                    names.add(folder_name)
        for folder_name in folder_index_cache.cached_folder_names(account_uid):
            names.add(folder_name)
        return [
            name for name in names if folder_feeds_correspondents(name, account_uid)
        ]

    def _messages_for_correspondent_folder(
        self, account_uid: str, folder_name: str
    ) -> list[dict]:
        with self._lock:
            index = self._folder_indexes.get((account_uid, folder_name))
        if index is not None:
            return list(index.messages)
        cached = folder_index_cache.load(account_uid, folder_name)
        if cached is None:
            return []
        return list(cached[0])

    def _build_correspondent_folders_unlocked(
        self, account_uid: str
    ) -> dict[str, list[Correspondent]]:
        """Per-folder contributions from in-memory / disk folder indexes only."""
        folders: dict[str, list[Correspondent]] = {}
        for folder_name in self._correspondent_folder_names_unlocked(account_uid):
            messages = self._messages_for_correspondent_folder(
                account_uid, folder_name
            )
            if not messages:
                continue
            folders[folder_name] = collect_correspondents(
                messages,
                is_sent_folder=self._is_sent_folder_for_correspondents(
                    account_uid, folder_name
                ),
            )
        return folders

    def _build_correspondents_index_unlocked(
        self, account_uid: str
    ) -> list[Correspondent]:
        """Build autocomplete from in-memory / disk folder indexes only (#156, #240, #313)."""
        return aggregate_correspondents(
            self._build_correspondent_folders_unlocked(account_uid).values()
        )

    def list_folders(
        self,
        account_uid: str,
        *,
        cancellable: Gio.Cancellable | None = None,
    ) -> list[dict]:
        if camel_helpers_enabled():
            # Cancellable is local to the helper process; UI passes None over IPC.
            result = self._camel_helper_call(
                "list_folders", account_uid, [account_uid], {}
            )
        elif is_mail_io_thread():
            result = self._list_folders_unlocked(
                account_uid, cancellable=cancellable
            )
        else:
            result = run_on_mail_thread(
                self._list_folders_unlocked,
                account_uid,
                cancellable=cancellable,
            )
        # Name-only checks (heavy folders, counts, styling) use these roles,
        # so a translated Trash or Archive is handled as one (#568).
        folder_role_registry.note_folder_tree(account_uid, result)
        return result

    def _server_folder_roles_unlocked(
        self,
        account_uid: str,
        store: Camel.Store,
        *,
        cancellable: Gio.Cancellable | None = None,
    ) -> dict[int, str]:
        """Return the IMAP folders the server uses for special roles.

        Camel's folder list does not carry the server's markers (#564), but its
        initial-setup call reports them while connected. Offline it guesses by
        name instead, so Post then reuses the last connected answer.
        """
        backend = str(self._backend_for_account(account_uid) or "").lower()
        if backend not in {"imap", "imapx"}:
            return {}
        with self._lock:
            known = self._server_folder_roles.get(account_uid)
        if known is not None:
            return known
        connected = (
            self._network_available
            and store.get_connection_status()
            == Camel.ServiceConnectionStatus.CONNECTED
            and store.get_online()
        )
        if connected:
            try:
                ok, setup = store.initial_setup_sync(cancellable)
            except GLib.Error as exc:
                log.warning(
                    "Could not read the special folders of account %s: %s",
                    account_uid,
                    exc.message,
                )
                ok, setup = False, None
            roles = folder_roles_from_setup(setup or {}) if ok else {}
            if roles:
                with self._lock:
                    self._server_folder_roles[account_uid] = roles
                folder_role_cache.save(account_uid, roles)
                folder_role_registry.note_server_roles(account_uid, roles)
                return roles
        saved = folder_role_cache.load(account_uid)
        folder_role_registry.note_server_roles(account_uid, saved)
        return saved

    def _configured_folder_roles(self, account_uid: str) -> dict[int, str]:
        """Drafts and Archive folders chosen in the account settings."""
        try:
            account = self.get_account(account_uid)
        except Exception:
            # Folder listing must still work without the account settings.
            log.warning(
                "Could not read the folder settings of account %s",
                account_uid,
                exc_info=True,
            )
            return {}

        def _folder_name(uri: str | None) -> str | None:
            name = folder_name_from_uri(uri, store_uid=account_uid)
            if not name and (
                account_uid == POST_LOCAL_ACCOUNT_UID
                or account.backend in LOCAL_BACKENDS
            ):
                name = folder_name_from_uri(uri, store_uid=BUILTIN_LOCAL_UID)
            return name

        drafts: str | None = None
        archive: str | None = None
        source = self.registry.ref_source(account_uid)
        if source is not None and source.has_extension("Mail Account"):
            extension = source.get_extension("Mail Account")
            archive = _folder_name(extension.dup_archive_folder())
        identity = (
            self.registry.ref_source(account.identity_uid)
            if account.identity_uid
            else None
        )
        if identity is not None and identity.has_extension("Mail Composition"):
            extension = identity.get_extension("Mail Composition")
            drafts = _folder_name(extension.dup_drafts_folder())
        return configured_folder_roles(drafts=drafts, archive=archive)

    def _apply_folder_roles_unlocked(
        self,
        account_uid: str,
        store: Camel.Store,
        folders: list[dict],
        *,
        cancellable: Gio.Cancellable | None = None,
    ) -> list[dict]:
        return apply_folder_roles(
            folders,
            configured=self._configured_folder_roles(account_uid),
            server=self._server_folder_roles_unlocked(
                account_uid, store, cancellable=cancellable
            ),
        )

    def _list_folders_from_local_store_unlocked(
        self, account_uid: str
    ) -> list[dict]:
        """Build a folder tree from Camel's on-disk cache when the server is unreachable."""
        store = self._get_store_unlocked(account_uid, allow_online=False)

        folders: list[dict] = []
        try:
            root = store.get_folder_info_sync(
                None, Camel.StoreGetFolderInfoFlags.RECURSIVE, None
            )
            if root is not None:
                walk_folder_info(root, folders)
                result = [folder for folder in folders if folder.get("full_name")]
                if result:
                    return self._apply_folder_roles_unlocked(
                        account_uid, store, result
                    )
        except GLib.Error as exc:
            if not is_network_unavailable_error(exc):
                log.debug(
                    "Local folder info unavailable for account %s",
                    account_uid,
                    exc_info=True,
                )

        if isinstance(store, Camel.OfflineStore):
            try:
                listed = store.dup_downsync_folders()
            except Exception:
                log.debug(
                    "dup_downsync_folders failed for account %s",
                    account_uid,
                    exc_info=True,
                )
                listed = []
            if listed:
                seen: set[str] = set()
                local_folders: list[dict] = []
                for folder in listed:
                    full_name = folder.get_full_name()
                    if not isinstance(full_name, str) or not full_name:
                        continue
                    if full_name in seen:
                        continue
                    seen.add(full_name)
                    display_name = folder.get_display_name()
                    local_folders.append(
                        {
                            "full_name": full_name,
                            "display_name": display_name or full_name,
                            "unread": -1,
                            "total": -1,
                            "flags": 0,
                        }
                    )
                if local_folders:
                    return self._apply_folder_roles_unlocked(
                        account_uid, store, local_folders
                    )

        for inbox_candidate in ("INBOX", "Inbox", "inbox"):
            try:
                folder = store.get_folder_sync(inbox_candidate, 0, None)
            except GLib.Error:
                continue
            if folder is None:
                continue
            full_name = folder.get_full_name() or inbox_candidate
            display_name = folder.get_display_name() or full_name
            return [
                {
                    "full_name": full_name,
                    "display_name": display_name,
                    "unread": -1,
                    "total": -1,
                    "flags": int(Camel.FolderInfoFlags.TYPE_INBOX),
                }
            ]

        return []

    def _list_folders_unlocked(
        self,
        account_uid: str,
        *,
        cancellable: Gio.Cancellable | None = None,
    ) -> list[dict]:
        if cancellable is not None and cancellable.is_cancelled():
            search_trace("folder_list_cancelled", account=account_uid)
            with self._lock:
                cached_early = self._folder_tree_cache.get(account_uid)
            if cached_early is not None:
                search_trace(
                    "folder_list_cancelled_using_cache", account=account_uid
                )
                return list(cached_early)
            raise GLib.Error.new_literal(
                Gio.io_error_quark(),
                "Operation was cancelled",
                Gio.IOErrorEnum.CANCELLED,
            )

        with self._lock:
            cached = self._folder_tree_cache.get(account_uid)

        if not self._network_available:
            if cached is not None:
                return cached
            result = self._list_folders_from_local_store_unlocked(account_uid)
            if result:
                with self._lock:
                    self._folder_tree_cache[account_uid] = _merge_heavy_folder_status_into_tree(account_uid, result)
            return result

        # Probe GOA even when Camel returns a warm local summary (#478).
        self._probe_goa_connect_health_unlocked(
            account_uid, cancellable=cancellable
        )

        try:
            with self._lock:
                store = self._get_store_unlocked(account_uid, cancellable=cancellable)
            root = store.get_folder_info_sync(
                None,
                Camel.StoreGetFolderInfoFlags.RECURSIVE,
                cancellable,
            )
            if cancellable is not None and cancellable.is_cancelled():
                search_trace("folder_list_cancelled", account=account_uid)
                if cached is not None:
                    search_trace(
                        "folder_list_cancelled_using_cache", account=account_uid
                    )
                    return list(cached)
                raise GLib.Error.new_literal(
                    Gio.io_error_quark(),
                    "Operation was cancelled",
                    Gio.IOErrorEnum.CANCELLED,
                )
            # Camel M365 can fail without setting GError (#156); do not cache [].
            if root is None:
                log.warning(
                    "Folder list failed for account %s without GError; "
                    "keeping prior cache if any",
                    account_uid,
                )
                if cached is not None:
                    return list(cached)
                result = self._list_folders_from_local_store_unlocked(account_uid)
                if result:
                    with self._lock:
                        self._folder_tree_cache[account_uid] = _merge_heavy_folder_status_into_tree(account_uid, result)
                    return result
                raise RuntimeError(
                    "Could not list folders for this account"
                )
            folders: list[dict] = []
            walk_folder_info(root, folders)
            result = [f for f in folders if f.get("full_name")]
            result = self._apply_folder_roles_unlocked(
                account_uid, store, result, cancellable=cancellable
            )
            if cancellable is not None and cancellable.is_cancelled():
                # The roles may be incomplete, so do not cache this tree.
                search_trace("folder_list_cancelled", account=account_uid)
                return list(cached) if cached is not None else result
            result = _merge_heavy_folder_status_into_tree(account_uid, result)
            with self._lock:
                self._folder_tree_cache[account_uid] = _merge_heavy_folder_status_into_tree(account_uid, result)
            return result
        except GLib.Error as exc:
            if cancellable is not None and exc.matches(
                Gio.io_error_quark(), Gio.IOErrorEnum.CANCELLED
            ):
                search_trace("folder_list_cancelled", account=account_uid)
                if cached is not None:
                    search_trace(
                        "folder_list_cancelled_using_cache", account=account_uid
                    )
                    return list(cached)
                raise
            if cached is not None and (
                is_network_unavailable_error(exc) or is_sign_in_required_error(exc)
            ):
                if is_sign_in_required_error(exc):
                    self.set_account_connect_health(account_uid, "needs_sign_in")
                log.debug(
                    "Using cached folder list for account %s after %s",
                    account_uid,
                    "sign-in error" if is_sign_in_required_error(exc) else "offline",
                )
                return cached
            if is_network_unavailable_error(exc) or is_sign_in_required_error(exc):
                if is_sign_in_required_error(exc):
                    self.set_account_connect_health(account_uid, "needs_sign_in")
                result = self._list_folders_from_local_store_unlocked(account_uid)
                if result:
                    with self._lock:
                        self._folder_tree_cache[account_uid] = _merge_heavy_folder_status_into_tree(account_uid, result)
                    return result
            raise

    def get_folder_stats(
        self, account_uid: str, folder_name: str
    ) -> tuple[int, int]:
        """Return live (unread, total) counts by opening the folder."""
        if camel_helpers_enabled():
            result = self._camel_helper_call(
                "get_folder_stats",
                account_uid,
                [account_uid, folder_name],
            )
            if isinstance(result, (list, tuple)) and len(result) == 2:
                return int(result[0]), int(result[1])
            return (-1, -1)
        return run_on_mail_thread(
            self._get_folder_stats_unlocked, account_uid, folder_name
        )

    def get_account_folder_stats(
        self, account_uid: str
    ) -> dict[str, tuple[int, int]]:
        """Return unread/total for all folders via store folder-info REFRESH.

        Uses IMAP STATUS-style folder info instead of opening each Camel.Folder
        (avoids Folder::changed storms and heavy per-folder refresh_info_sync).
        """
        if camel_helpers_enabled():
            result = self._camel_helper_call(
                "get_account_folder_stats", account_uid, [account_uid]
            )
            if not isinstance(result, dict):
                return {}
            out: dict[str, tuple[int, int]] = {}
            for key, value in result.items():
                if isinstance(value, (list, tuple)) and len(value) == 2:
                    out[str(key)] = (int(value[0]), int(value[1]))
            return out
        return run_on_mail_thread(
            self._get_account_folder_stats_unlocked, account_uid
        )

    def create_folder(
        self,
        account_uid: str,
        parent_folder_name: str | None,
        display_name: str,
    ) -> str:
        # The window process has no listed folders, so its Camel store does not
        # know the parent and creates the folder at the top level (#572).
        if camel_helpers_enabled():
            self._preempt_for_folder_operation(account_uid)
            result = self._camel_helper_call(
                "create_folder",
                account_uid,
                [account_uid, parent_folder_name, display_name],
            )
            self._forget_folder_tree_here(account_uid)
            return str(result)
        with self._lock:
            return self._create_folder_unlocked(
                account_uid, parent_folder_name, display_name
            )

    def rename_folder(
        self, account_uid: str, folder_name: str, new_display_name: str
    ) -> str:
        # Same as create_folder: only the helper's store knows the folder (#572).
        if camel_helpers_enabled():
            self._preempt_for_folder_operation(account_uid)
            result = self._camel_helper_call(
                "rename_folder",
                account_uid,
                [account_uid, folder_name, new_display_name],
            )
            self._forget_folder_tree_here(account_uid, folder_name)
            return str(result)
        with self._lock:
            return self._rename_folder_unlocked(
                account_uid, folder_name, new_display_name
            )

    def _preempt_for_folder_operation(self, account_uid: str) -> None:
        """Stop background body downloads so a folder operation need not wait.

        The helper runs one call at a time (#572). Only the background scope
        is cancelled. A running folder refresh is left to finish: cancelling
        it drops the IMAP connection, and the reconnect and sign-in usually
        take longer than letting the refresh end. (The 120 s hang first seen
        here was a sign-in callback deadlock, fixed in #650.)
        """
        self.preempt_background_op(account_uid)

    def _forget_folder_tree_here(
        self, account_uid: str, *old_folder_names: str
    ) -> None:
        """Drop this process's folder caches after the helper changed the tree."""
        with self._lock:
            self._invalidate_account_folder_tree(account_uid, *old_folder_names)

    def delete_folder(self, account_uid: str, folder_name: str) -> None:
        if camel_helpers_enabled():
            self._preempt_for_folder_operation(account_uid)
            self._camel_helper_call(
                "delete_folder", account_uid, [account_uid, folder_name]
            )
            self._forget_folder_tree_here(account_uid, folder_name)
            return
        with self._lock:
            self._delete_folder_unlocked(account_uid, folder_name)

    def empty_folder(self, account_uid: str, folder_name: str) -> dict[str, Any]:
        if camel_helpers_enabled():
            result = self._camel_helper_call(
                "empty_folder", account_uid, [account_uid, folder_name]
            )
            # The helper owns the correspondent update; drop this process's
            # copy so it cannot be stored again.
            with self._lock:
                self._folder_indexes.pop((account_uid, folder_name), None)
            return result if isinstance(result, dict) else {}
        with self._lock:
            return self._empty_folder_unlocked(account_uid, folder_name)

    def _helper_folder_messages_for_bulk(
        self, account_uid: str, folder_name: str
    ) -> tuple[list[dict], int, int]:
        """Helper Camel summary for bulk Archive selection (#461).

        Never select from UI-only folder-index cache alone — that can invent
        UIDs and over-archive. Drop pending local removals so we do not
        re-queue UIDs already on the local-first path.
        """
        messages, unread, total, _source = self.get_folder_messages(
            account_uid, folder_name, sync=False, full=True
        )
        filtered = self._filter_pending_local_removals(
            account_uid, folder_name, list(messages or [])
        )
        return filtered, int(unread), int(total)

    def _bulk_archive_via_local_first(
        self,
        account_uid: str,
        folder_name: str,
        message_uids: list[str],
        *,
        source_folder_unread: int,
        source_folder_total: int,
        message_rows: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        if not message_uids:
            return {
                "archived_count": 0,
                "source_folder_unread": source_folder_unread,
                "source_folder_total": source_folder_total,
            }
        result = self.archive_messages(
            account_uid, folder_name, message_uids, message_rows=message_rows
        )
        result["archived_count"] = len(result.get("moved_uids") or [])
        return result

    def archive_read_messages(
        self, account_uid: str, folder_name: str
    ) -> dict[str, Any]:
        if camel_helpers_enabled():
            messages, unread, total = self._helper_folder_messages_for_bulk(
                account_uid, folder_name
            )
            read_uids = [
                message["uid"]
                for message in messages
                if message.get("uid") and not message_is_unread(message)
            ]
            return self._bulk_archive_via_local_first(
                account_uid,
                folder_name,
                read_uids,
                source_folder_unread=unread,
                source_folder_total=total,
                message_rows=messages,
            )
        return run_on_mail_thread(
            self._archive_read_messages_unlocked, account_uid, folder_name
        )

    def count_read_unflagged_messages(
        self, account_uid: str, folder_name: str
    ) -> int:
        if camel_helpers_enabled():
            messages, _unread, _total = self._helper_folder_messages_for_bulk(
                account_uid, folder_name
            )
            return sum(
                1
                for message in messages
                if message.get("uid") and message_is_read_unflagged(message)
            )
        return run_on_mail_thread(
            self._count_read_unflagged_messages_unlocked,
            account_uid,
            folder_name,
        )

    def archive_read_unflagged_messages(
        self, account_uid: str, folder_name: str
    ) -> dict[str, Any]:
        if camel_helpers_enabled():
            messages, unread, total = self._helper_folder_messages_for_bulk(
                account_uid, folder_name
            )
            uids = [
                message["uid"]
                for message in messages
                if message.get("uid") and message_is_read_unflagged(message)
            ]
            return self._bulk_archive_via_local_first(
                account_uid,
                folder_name,
                uids,
                source_folder_unread=unread,
                source_folder_total=total,
                message_rows=messages,
            )
        return run_on_mail_thread(
            self._archive_read_unflagged_messages_unlocked,
            account_uid,
            folder_name,
        )

    def archive_all_messages(
        self, account_uid: str, folder_name: str
    ) -> dict[str, Any]:
        if camel_helpers_enabled():
            messages, unread, total = self._helper_folder_messages_for_bulk(
                account_uid, folder_name
            )
            all_uids = [
                message["uid"] for message in messages if message.get("uid")
            ]
            return self._bulk_archive_via_local_first(
                account_uid,
                folder_name,
                all_uids,
                source_folder_unread=unread,
                source_folder_total=total,
                message_rows=messages,
            )
        return run_on_mail_thread(
            self._archive_all_messages_unlocked, account_uid, folder_name
        )

    def _create_folder_unlocked(
        self,
        account_uid: str,
        parent_folder_name: str | None,
        display_name: str,
    ) -> str:
        account = self.get_account(account_uid)
        if account.backend == "spool":
            raise ValueError("Folder creation is not supported for spool accounts")
        cleaned = validate_folder_display_name(display_name)
        store = self._get_store_unlocked(account_uid)
        info = store.create_folder_sync(parent_folder_name, cleaned, None)
        if info is None:
            raise RuntimeError("Could not create folder")
        self._invalidate_account_folder_tree(account_uid)
        return _created_folder_full_name(info, parent_folder_name, cleaned)

    def _rename_folder_unlocked(
        self, account_uid: str, folder_name: str, new_display_name: str
    ) -> str:
        account = self.get_account(account_uid)
        if account.backend == "spool":
            raise ValueError("Folder rename is not supported for spool accounts")
        cleaned = validate_folder_display_name(new_display_name)
        if folder_name == cleaned or folder_name.endswith(f"/{cleaned}"):
            return folder_name
        parent = folder_name.rsplit("/", 1)[0] if "/" in folder_name else None
        new_full_name = f"{parent}/{cleaned}" if parent else cleaned
        store = self._get_store_unlocked(account_uid)
        result = store.rename_folder_sync(folder_name, new_full_name, None)
        if result is None:
            raise RuntimeError("Could not rename folder")
        self._invalidate_account_folder_tree(account_uid, folder_name, new_full_name)
        return new_full_name

    def _delete_folder_unlocked(self, account_uid: str, folder_name: str) -> None:
        account = self.get_account(account_uid)
        if account.backend == "spool":
            raise ValueError("Folder deletion is not supported for spool accounts")
        store = self._get_store_unlocked(account_uid)
        if not store.delete_folder_sync(folder_name, None):
            raise RuntimeError("Could not delete folder")
        self._invalidate_account_folder_tree(account_uid, folder_name)

    def _empty_folder_unlocked(
        self, account_uid: str, folder_name: str
    ) -> dict[str, Any]:
        folder = self._require_folder_unlocked(account_uid, folder_name)
        uids = folder_get_uids(folder)
        deleted = Camel.MessageFlags.DELETED
        batch_size = 50
        for offset in range(0, len(uids), batch_size):
            batch = uids[offset : offset + batch_size]
            for message_uid in batch:
                folder.set_message_flags(camel_uid_to_api(message_uid), deleted, deleted)
            if batch:
                folder.expunge_sync(None)
        folder.refresh_info_sync(None)
        self._invalidate_folder_index(account_uid, folder_name)
        unread = folder_get_unread_count(folder)
        total = folder.get_message_count()
        if total == 0 and not folder_get_uids(folder):
            # Heavy folders survive invalidation, so replace the index here or
            # a later refresh would count the deleted messages again (#544).
            self._store_folder_index(
                account_uid,
                folder_name,
                _FolderMessageIndex(
                    messages=[], unread=0, total=0, confirmed_empty=True
                ),
            )
        self._update_cached_folder_counts(account_uid, folder_name, unread, total)
        return {
            "removed_count": len(uids),
            "folder_unread": unread,
            "folder_total": total,
        }

    def _archive_read_messages_unlocked(
        self, account_uid: str, folder_name: str
    ) -> dict[str, Any]:
        index = self._build_folder_index_unlocked(
            account_uid, folder_name, sync=False
        )
        read_uids = [
            message["uid"]
            for message in index.messages
            if message.get("uid") and not message_is_unread(message)
        ]
        if not read_uids:
            return {
                "archived_count": 0,
                "source_folder_unread": index.unread,
                "source_folder_total": index.total,
            }
        result = self._archive_messages_unlocked(
            account_uid, folder_name, read_uids
        )
        result["archived_count"] = len(result.get("moved_uids") or [])
        return result

    def _count_read_unflagged_messages_unlocked(
        self, account_uid: str, folder_name: str
    ) -> int:
        index = self._build_folder_index_unlocked(
            account_uid, folder_name, sync=False
        )
        return len(_read_unflagged_uids(index))

    def _archive_read_unflagged_messages_unlocked(
        self, account_uid: str, folder_name: str
    ) -> dict[str, Any]:
        index = self._build_folder_index_unlocked(
            account_uid, folder_name, sync=False
        )
        uids = _read_unflagged_uids(index)
        if not uids:
            return {
                "archived_count": 0,
                "source_folder_unread": index.unread,
                "source_folder_total": index.total,
            }
        result = self._archive_messages_unlocked(account_uid, folder_name, uids)
        result["archived_count"] = len(result.get("moved_uids") or [])
        return result

    def _archive_all_messages_unlocked(
        self, account_uid: str, folder_name: str
    ) -> dict[str, Any]:
        index = self._build_folder_index_unlocked(
            account_uid, folder_name, sync=False
        )
        all_uids = [
            message["uid"]
            for message in index.messages
            if message.get("uid")
        ]
        if not all_uids:
            return {
                "archived_count": 0,
                "source_folder_unread": index.unread,
                "source_folder_total": index.total,
            }
        result = self._archive_messages_unlocked(
            account_uid, folder_name, all_uids
        )
        result["archived_count"] = len(result.get("moved_uids") or [])
        return result

    def _invalidate_account_folder_tree(
        self,
        account_uid: str,
        *old_folder_names: str,
    ) -> None:
        for key in list(self._folder_indexes):
            if key[0] == account_uid:
                self._folder_indexes.pop(key, None)
        for old_name in old_folder_names:
            self._folder_indexes.pop((account_uid, old_name), None)
        self._server_folder_roles.pop(account_uid, None)
        self._forget_correspondent_index(account_uid)
        folder_index_cache.invalidate_account(account_uid)
        correspondent_cache.invalidate(account_uid)

    def _cached_folder_stats_unlocked(
        self, account_uid: str, folder_name: str
    ) -> tuple[int, int] | None:
        """STATUS-style counts from the folder tree cache (not folder-index)."""
        for folder in self._folder_tree_cache.get(account_uid) or []:
            if folder.get("full_name") == folder_name:
                unread = int(folder.get("unread", -1))
                total = int(folder.get("total", -1))
                if is_heavy_folder_name(folder_name):
                    return folder_status_cache.resolve_sidebar(
                        account_uid, folder_name, unread, total
                    )
                return unread, total
        if is_heavy_folder_name(folder_name):
            cached = folder_status_cache.load(account_uid, folder_name)
            if cached is not None:
                return cached
            return -1, -1
        return None

    def _folder_index_stats_unlocked(
        self, account_uid: str, folder_name: str
    ) -> tuple[int, int] | None:
        key = (account_uid, folder_name)
        index = self._folder_indexes.get(key)
        if index is not None:
            return index.unread, index.total
        cached = folder_index_cache.load(account_uid, folder_name)
        if cached is not None:
            _messages, unread, total = cached
            return unread, total
        return None

    def get_folder_status_totals(
        self, account_uid: str, folder_name: str
    ) -> tuple[int, int] | None:
        """Return sidebar STATUS unread/total (high-water for heavy folders)."""
        with self._lock:
            return self._cached_folder_stats_unlocked(account_uid, folder_name)

    def _seed_heavy_folder_status_from_graph_unlocked(
        self,
        account_uid: str,
        folder_name: str,
        *,
        local_indexed: int = 0,
    ) -> None:
        """Lock in Graph totalItemCount as STATUS for M365 heavy folders (#208)."""
        try:
            account = self.get_account(account_uid)
        except Exception:
            return
        if (account.backend or "").lower() != "microsoft365":
            return
        try:
            store = self._get_store_unlocked(account_uid)
            session = self._ensure_session()
        except Exception:
            log.debug(
                "Graph STATUS seed: no store/session for %s",
                account_uid,
                exc_info=True,
            )
            return
        cancellable = Gio.Cancellable()
        try:
            ok, token, _expires = session.get_oauth2_access_token_sync(
                store, cancellable
            )
        except Exception:
            log.debug(
                "Graph STATUS seed: OAuth token failed for %s",
                account_uid,
                exc_info=True,
            )
            return
        if not ok or not token:
            return
        counts = graph_folder_counts.fetch_mail_folder_counts(
            token, folder_name, cancellable=cancellable
        )
        if counts is None:
            log.info(
                "Graph STATUS seed: no counts for %s/%s",
                account_uid,
                folder_name,
            )
            return
        unread, total = counts
        # Graph matches a nested folder by its last name part, so only a
        # top-level total is known to belong to this folder.
        if "/" not in folder_name:
            self._heavy_index_session(account_uid, folder_name)[
                "graph_total"
            ] = total
        # Graph matches a nested folder by its last name part, so only a
        # top-level total is the server's count for this folder (#588).
        folder_status_cache.observe(
            account_uid,
            folder_name,
            unread,
            total,
            trusted=True,
            local_indexed=local_indexed,
            source=folder_status_cache.GRAPH_SOURCE if "/" not in folder_name else None,
        )
        loaded = folder_status_cache.load(account_uid, folder_name)
        if loaded is not None:
            log.info(
                "Graph STATUS seed for %s/%s: unread=%d total=%d",
                account_uid,
                folder_name,
                loaded[0],
                loaded[1],
            )
            # Keep sidebar tree cache in sync with the real server total.
            with self._lock:
                cached = self._folder_tree_cache.get(account_uid)
                if cached is not None:
                    self._folder_tree_cache[account_uid] = (
                        _merge_heavy_folder_status_into_tree(account_uid, cached)
                    )

    def _get_folder_stats_unlocked(
        self, account_uid: str, folder_name: str
    ) -> tuple[int, int]:
        # Heavy folders: never use Camel summary / folder-index as STATUS (#208).
        # Partial local summaries (hundreds) were overwriting real server totals
        # (tens of thousands) in the sidebar.
        if is_heavy_folder_name(folder_name):
            with self._lock:
                status = self._cached_folder_stats_unlocked(
                    account_uid, folder_name
                )
            if status is not None and status[1] >= 0:
                return status
            # Store FolderInfo REFRESH — STATUS-style, not open-folder summary.
            stats = self._get_account_folder_stats_unlocked(account_uid)
            if folder_name in stats:
                return stats[folder_name]
            return (-1, -1)

        # Never hold MailService._lock across Camel network I/O (#210): GTK and
        # other mail-thread helpers that need the lock would freeze for the
        # full refresh_info_sync duration (or until cancel is honored).
        with self._lock:
            store = self._get_store_unlocked(account_uid)
            if not self._network_available:
                cached = self._cached_folder_stats_unlocked(
                    account_uid, folder_name
                )
                if cached is not None:
                    return cached
                indexed = self._folder_index_stats_unlocked(
                    account_uid, folder_name
                )
                if indexed is not None:
                    return indexed

        cancellable = Gio.Cancellable()
        self._register_folder_refresh_cancellable(cancellable)
        timer = threading.Timer(
            _FOLDER_STATS_TIMEOUT_SECONDS, cancellable.cancel
        )
        timer.start()
        try:
            if cancellable.is_cancelled():
                with self._lock:
                    cached = self._cached_folder_stats_unlocked(
                        account_uid, folder_name
                    )
                if cached is not None:
                    return cached
                raise GLib.Error.new_literal(
                    Gio.io_error_quark(),
                    "Operation was cancelled",
                    Gio.IOErrorEnum.CANCELLED,
                )
            folder = store.get_folder_sync(folder_name, 0, cancellable)
            if folder is None:
                raise ValueError(f"Folder not found: {folder_name}")
            try:
                folder.refresh_info_sync(cancellable)
                self._note_folder_refreshed(account_uid, folder_name)
            except GLib.Error as exc:
                if exc.matches(
                    Gio.io_error_quark(), Gio.IOErrorEnum.CANCELLED
                ) or is_network_unavailable_error(exc):
                    with self._lock:
                        cached = self._cached_folder_stats_unlocked(
                            account_uid, folder_name
                        )
                        if cached is None:
                            cached = self._folder_index_stats_unlocked(
                                account_uid, folder_name
                            )
                    if cached is not None:
                        return cached
                    if exc.matches(
                        Gio.io_error_quark(), Gio.IOErrorEnum.CANCELLED
                    ):
                        return (-1, -1)
                raise
            return folder_get_unread_count(folder), folder.get_message_count()
        finally:
            timer.cancel()
            self._unregister_folder_refresh_cancellable(cancellable)

    def _get_account_folder_stats_unlocked(
        self, account_uid: str
    ) -> dict[str, tuple[int, int]]:
        def _stats_from_cached_tree() -> dict[str, tuple[int, int]]:
            with self._lock:
                cached = self._folder_tree_cache.get(account_uid) or []
            out: dict[str, tuple[int, int]] = {}
            for folder in cached:
                name = folder.get("full_name")
                if not name:
                    continue
                unread = int(folder.get("unread", -1))
                total = int(folder.get("total", -1))
                if is_heavy_folder_name(name):
                    out[name] = folder_status_cache.resolve_sidebar(
                        account_uid, name, unread, total
                    )
                else:
                    out[name] = (unread, total)
            return out

        with self._lock:
            store = self._get_store_unlocked(account_uid)
        if not self._network_available:
            return _stats_from_cached_tree()
        flags = (
            Camel.StoreGetFolderInfoFlags.RECURSIVE
            | Camel.StoreGetFolderInfoFlags.REFRESH
        )
        cancellable = Gio.Cancellable()
        self._register_folder_refresh_cancellable(cancellable)
        # Bound store FolderInfo REFRESH the same way as per-folder stats (#210).
        # Heavy-folder get_folder_stats falls into this path on cache miss.
        timer = threading.Timer(
            _FOLDER_STATS_TIMEOUT_SECONDS, cancellable.cancel
        )
        timer.start()
        try:
            if cancellable.is_cancelled():
                return _stats_from_cached_tree()
            root = store.get_folder_info_sync(None, flags, cancellable)
        except GLib.Error as exc:
            if exc.matches(Gio.io_error_quark(), Gio.IOErrorEnum.CANCELLED):
                return _stats_from_cached_tree()
            if is_network_unavailable_error(exc):
                return _stats_from_cached_tree()
            raise
        finally:
            timer.cancel()
            self._unregister_folder_refresh_cancellable(cancellable)
        # Camel M365 can fail without setting GError (#156); keep prior counts.
        if root is None:
            log.warning(
                "Folder stats refresh failed for account %s without GError; "
                "keeping prior cache if any",
                account_uid,
            )
            return _stats_from_cached_tree()
        folders: list[dict] = []
        walk_folder_info(root, folders)
        stats: dict[str, tuple[int, int]] = {}
        for folder in folders:
            full_name = folder.get("full_name")
            if not full_name:
                continue
            stats[full_name] = (
                int(folder.get("unread", -1)),
                int(folder.get("total", -1)),
            )
        stats = _apply_heavy_status_high_water(account_uid, stats)
        # Keep tree cache in sync with STATUS high-water for heavy folders.
        with self._lock:
            cached = self._folder_tree_cache.get(account_uid)
            if cached is not None:
                self._folder_tree_cache[account_uid] = (
                    _merge_heavy_folder_status_into_tree(account_uid, cached)
                )
        return stats

    @staticmethod
    def pick_default_account(accounts: list[MailAccount]) -> MailAccount | None:
        preferred = ("microsoft365", "ews", "imapx", "imap", "pop3")
        for backend in preferred:
            for account in accounts:
                if account.backend == backend:
                    return account
        return accounts[0] if accounts else None

    def list_messages(
        self,
        account_uid: str,
        folder_name: str,
        limit: int = DEFAULT_MESSAGE_PAGE_SIZE,
    ) -> list[dict]:
        messages, _unread, _total, _has_more = self.list_messages_page(
            account_uid, folder_name, offset=0, limit=limit
        )
        return messages

    def list_messages_page(
        self,
        account_uid: str,
        folder_name: str,
        *,
        offset: int = 0,
        limit: int = DEFAULT_MESSAGE_PAGE_SIZE,
        sync: bool = True,
    ) -> tuple[list[dict], int, int, bool]:
        if camel_helpers_enabled():
            result = self._camel_helper_call(
                "list_messages_page",
                account_uid,
                [account_uid, folder_name],
                {"offset": offset, "limit": limit, "sync": sync},
                timeout=_SERVER_REFRESH_CALL_TIMEOUT_SECONDS if sync else 120.0,
            )
            if isinstance(result, (list, tuple)) and len(result) == 4:
                messages, unread, total, has_more = result
                filtered = self._filter_pending_local_removals(
                    account_uid, folder_name, list(messages or [])
                )
                return filtered, int(unread), int(total), bool(has_more)
            return [], -1, -1, False
        if is_mail_io_thread():
            return self._list_messages_page_unlocked(
                account_uid,
                folder_name,
                offset=offset,
                limit=limit,
                sync=sync,
            )
        return get_mail_io_thread().run_sync(
            self._list_messages_page_unlocked,
            account_uid,
            folder_name,
            offset=offset,
            limit=limit,
            sync=sync,
        )

    def _get_folder_messages_unlocked(
        self,
        account_uid: str,
        folder_name: str,
        *,
        sync: bool,
        full: bool = False,
        offset: int = 0,
        limit: int | None = None,
    ) -> tuple[list[dict], int, int, FolderIndexSource]:
        """Return this folder's Camel summary (#513).

        The message list asks for a page. The next page is ``offset`` rows
        further into the same newest-first summary, so scrolling Archive does
        not stop after the first 500. Bulk actions pass ``full`` so they
        select every UID in the summary. A heavy folder is not rebuilt here
        when that summary is already in memory; its refresh runs separately.
        """
        heavy = is_heavy_folder_name(folder_name)
        stored = self._folder_indexes.get((account_uid, folder_name))
        if (
            stored is not None
            and stored.messages
            and not heavy
            and not sync
            and self._local_summary_has_new_uids(account_uid, folder_name, stored)
        ):
            # Camel's local summary got new messages without a refresh (IMAP
            # IDLE push in the account helper, #659): rebuild the index from
            # that summary, without asking the server.
            stored = None
        if stored is not None and stored.messages and (heavy or not sync):
            index = stored
            source: FolderIndexSource = "memory"
        else:
            index = self._build_folder_index_unlocked(
                account_uid,
                folder_name,
                sync=sync and not heavy,
            )
            refreshed = index.refreshed
            index = self._store_folder_index(account_uid, folder_name, index)
            source = "server" if sync and not heavy and refreshed else "local"
        messages = exclude_moved_provisional_messages(list(index.messages))
        messages = self._filter_pending_local_removals(
            account_uid, folder_name, messages
        )
        summary_count = len(messages)
        if full:
            page = messages
        else:
            start = max(0, int(offset))
            size = (
                MESSAGE_LIST_UI_BIND_CAP
                if limit is None
                else max(0, int(limit))
            )
            page = messages[start : start + size]
        total = index.total if index.total >= summary_count else summary_count
        return page, index.unread, total, source

    def peek_folder_summary_page(
        self,
        account_uid: str,
        folder_name: str,
        *,
        offset: int = 0,
        limit: int = MESSAGE_LIST_UI_BIND_CAP,
    ) -> tuple[list[dict], int, int, FolderIndexSource]:
        """Return a summary page already in memory.

        Safe while a heavy-folder refresh holds this helper. It does not open
        the folder or take the helper call lock.
        """
        start = max(0, int(offset))
        size = max(0, int(limit))
        with self._lock:
            index = self._folder_indexes.get((account_uid, folder_name))
            if index is None or not index.messages:
                stored: list[dict] = []
                unread = -1
                total = -1
            else:
                stored = list(index.messages[start : start + size])
                summary_count = len(index.messages)
                total = (
                    index.total if index.total >= summary_count else summary_count
                )
                unread = index.unread
        stored = self._filter_pending_local_removals(
            account_uid, folder_name, stored
        )
        return stored, unread, total, "memory"

    def folder_summary_page(
        self,
        account_uid: str,
        folder_name: str,
        *,
        offset: int = 0,
        limit: int = MESSAGE_LIST_UI_BIND_CAP,
    ) -> tuple[list[dict], int, int, FolderIndexSource]:
        """Next Archive page for the message list.

        With a helper, this is answered while a header fetch is still running.
        """
        if camel_helpers_enabled():
            result = self._camel_pool.peek_summary_page(
                account_uid,
                folder_name,
                offset=offset,
                limit=limit,
            )
            if isinstance(result, (list, tuple)) and len(result) == 4:
                messages, unread, total, source = result
                filtered = self._filter_pending_local_removals(
                    account_uid, folder_name, list(messages or [])
                )
                return (
                    filtered,
                    int(unread),
                    int(total),
                    source,  # type: ignore[return-value]
                )
            return [], -1, -1, "memory"
        return self.peek_folder_summary_page(
            account_uid, folder_name, offset=offset, limit=limit
        )

    def get_folder_messages(
        self,
        account_uid: str,
        folder_name: str,
        *,
        sync: bool = True,
        full: bool = False,
        offset: int = 0,
        limit: int | None = None,
    ) -> tuple[list[dict], int, int, FolderIndexSource]:
        if camel_helpers_enabled():
            kwargs: dict[str, Any] = {
                "sync": sync,
                "full": full,
                "offset": offset,
            }
            if limit is not None:
                kwargs["limit"] = limit
            # A local-only list (``sync=False``) asks for what this machine
            # already has. If the helper is tied up in something long, answer
            # from the local copy instead of showing Loading for minutes (#549).
            # A full list selects messages for a bulk action (Archive read
            # messages, ...). It must come from the helper's summary, never from
            # Post's on-disk index, which may hold messages no longer there
            # (#461, #609).
            local_only = not sync and not full
            try:
                result = self._camel_helper_call(
                    "get_folder_messages",
                    account_uid,
                    [account_uid, folder_name],
                    kwargs,
                    wait_timeout=(
                        _LOCAL_LIST_WAIT_SECONDS if local_only else None
                    ),
                    # A server refresh stops by itself after
                    # _SERVER_REFRESH_LIMIT_SECONDS; do not kill it first (#622).
                    timeout=(
                        _SERVER_REFRESH_CALL_TIMEOUT_SECONDS if sync else 120.0
                    ),
                )
            except CamelHelperBusy:
                # Whatever holds the helper may be cancellable background work
                # (downsync, post-move cleanup); ask it to stop so the next
                # call finds the helper free.
                log.warning(
                    "Helper busy; serving local list from local copy "
                    "account=%s folder=%s",
                    account_uid,
                    folder_name,
                )
                self.preempt_background_op(account_uid)
                result = self._local_folder_page_while_busy(
                    account_uid,
                    folder_name,
                    full=full,
                    offset=offset,
                    limit=limit,
                )
                if result is None:
                    # Nothing local to show; wait for the helper as before.
                    result = self._camel_helper_call(
                        "get_folder_messages",
                        account_uid,
                        [account_uid, folder_name],
                        kwargs,
                        timeout=(
                            _SERVER_REFRESH_CALL_TIMEOUT_SECONDS if sync else 120.0
                        ),
                    )
            if isinstance(result, (list, tuple)) and len(result) == 4:
                messages, unread, total, source = result
                filtered = self._filter_pending_local_removals(
                    account_uid, folder_name, list(messages or [])
                )
                return (
                    filtered,
                    int(unread),
                    int(total),
                    source,  # type: ignore[return-value]
                )
            return [], -1, -1, "local"
        if is_mail_io_thread():
            return self._get_folder_messages_unlocked(
                account_uid,
                folder_name,
                sync=sync,
                full=full,
                offset=offset,
                limit=limit,
            )
        return get_mail_io_thread().run_sync(
            self._get_folder_messages_unlocked,
            account_uid,
            folder_name,
            sync=sync,
            full=full,
            offset=offset,
            limit=limit,
        )

    def _local_folder_page_while_busy(
        self,
        account_uid: str,
        folder_name: str,
        *,
        full: bool,
        offset: int,
        limit: int | None,
    ) -> tuple[list[dict], int, int, FolderIndexSource] | None:
        """Serve a local-only list page without taking the helper lock (#549).

        Prefer the helper's in-memory summary (answered on the side channel
        while another call runs); otherwise use Post's on-disk folder index.
        Returns ``None`` when neither has rows, so the caller waits for the
        helper instead of showing an empty folder.
        """
        size = MESSAGE_LIST_UI_BIND_CAP if limit is None else max(0, int(limit))
        try:
            peeked = self._camel_pool.peek_summary_page(
                account_uid,
                folder_name,
                offset=max(0, int(offset)),
                limit=size if not full else MESSAGE_LIST_UI_BIND_CAP,
                timeout=_LOCAL_LIST_PEEK_SECONDS,
            )
        except Exception:
            log.debug("Side-channel summary peek failed", exc_info=True)
            peeked = None
        if (
            not full
            and isinstance(peeked, (list, tuple))
            and len(peeked) == 4
            and peeked[0]
        ):
            messages, unread, total, _source = peeked
            return list(messages), int(unread), int(total), "memory"

        cached = folder_index_cache.load(account_uid, folder_name)
        if cached is None:
            return None
        messages, unread, total = cached
        messages = exclude_moved_provisional_messages(list(messages))
        if not messages:
            return None
        summary_count = len(messages)
        if full:
            page = messages
        else:
            start = max(0, int(offset))
            page = messages[start : start + size]
        return (
            page,
            unread,
            total if total >= summary_count else summary_count,
            "disk_cache",
        )

    def _ordered_searchable_folders_unlocked(self, account_uid: str) -> list[dict]:
        folders = self._list_folders_unlocked(account_uid)
        searchable = [
            folder
            for folder in folders
            if folder_can_contain_messages(folder)
            and not is_post_outbox_folder(folder.get("full_name"))
        ]
        priority: list[dict] = []
        seen: set[str] = set()
        for folder_type, fallbacks in (
            (Camel.FolderInfoFlags.TYPE_INBOX, frozenset({"inbox"})),
            (
                Camel.FolderInfoFlags.TYPE_SENT,
                frozenset({"sent", "sent mail", "sent messages"}),
            ),
        ):
            info = find_folder_by_type(
                searchable,
                folder_type,
                type_mask=Camel.FOLDER_TYPE_MASK,
                name_fallbacks=fallbacks,
            )
            if info is None:
                continue
            full_name = info.get("full_name")
            if not full_name or full_name in seen:
                continue
            seen.add(full_name)
            priority.append(info)
        remaining = sorted(
            (
                folder
                for folder in searchable
                if (folder.get("full_name") or "") not in seen
            ),
            key=lambda folder: str(folder.get("full_name") or ""),
        )
        return priority + remaining

    def _prepare_single_folder_search_unlocked(
        self,
        account_uid: str,
        folder_name: str,
        query: MessageSearchQuery,
    ) -> tuple[list[dict], int, FolderIndexSource, Any | None, bool]:
        prepared = self._folder_index_for_search_unlocked(
            account_uid, folder_name
        )
        if prepared is not None:
            messages, unread, _total, source = prepared
        else:
            search_trace(
                "search_index_load",
                account=account_uid,
                folder=folder_name,
                source="missing_memory",
            )
            with self._lock:
                index, source = self._get_folder_index_unlocked(
                    account_uid, folder_name, sync=False
                )
                messages = list(index.messages)
                unread = index.unread

        needs_body = query_requires_body_scan(query)
        folder = (
            self._try_get_folder_for_search_unlocked(account_uid, folder_name)
            if needs_body
            else None
        )
        return messages, unread, source, folder, needs_body

    def _body_text_for_uid_loader(
        self,
        folder: Any | None,
        *,
        account_uid: str,
        folder_name: str,
        messages_by_uid: dict[str, dict],
        needs_body: bool,
        cancellable: Gio.Cancellable,
    ) -> Callable[[str], str | None] | None:
        if not needs_body:
            return None
        from .helpers import (
            envelope_dict_from_mime,
            extract_message_bodies,
            searchable_body_text,
        )

        def body_text_for_uid(uid: str) -> str | None:
            if folder is None or cancellable.is_cancelled():
                return None
            try:
                api_uid = camel_uid_to_api(uid)
                mime = folder.get_message_cached(api_uid, None)
                if mime is None:
                    return None
            except Exception:
                search_trace(
                    "search_body_cache_error",
                    uid=str(uid),
                )
                return None
            envelope = envelope_dict_from_mime(mime)
            envelope["uid"] = str(uid)
            row = messages_by_uid.get(str(uid))
            repaired = self.repair_folder_index_message_headers(
                account_uid,
                folder_name,
                str(uid),
                envelope,
            )
            if repaired is not None and row is not None:
                apply_folder_index_envelope_to_row(row, repaired)
            elif row is not None:
                apply_folder_index_envelope_to_row(row, envelope)
            bodies = extract_message_bodies(mime)
            text = searchable_body_text(
                plain=bodies.get("plain"),
                html=bodies.get("html"),
            )
            # Only log hits — misses are the common case on heavy folders.
            search_trace(
                "search_body_cache_hit",
                uid=str(uid),
                body_len=len(text or ""),
            )
            return text

        return body_text_for_uid

    def _coerce_search_query(
        self,
        query: MessageSearchQuery | list[dict] | None,
        terms: list[dict] | None = None,
    ) -> MessageSearchQuery:
        if isinstance(query, MessageSearchQuery):
            return query
        raw = terms if isinstance(terms, list) else query if isinstance(query, list) else []
        built: list[SearchTerm] = []
        for item in raw:
            if isinstance(item, SearchTerm):
                built.append(item)
            elif isinstance(item, dict):
                value = item.get("value")
                built.append(
                    SearchTerm(
                        field=str(item.get("field") or "text"),
                        value=None if value is None else str(value),
                        negated=bool(item.get("negated")),
                    )
                )
        return MessageSearchQuery(terms=tuple(built))

    def _search_single_folder_index_unlocked(
        self,
        account_uid: str,
        folder_name: str,
        query: MessageSearchQuery,
        *,
        cancellable: Gio.Cancellable,
        on_progress: SearchProgressCallback | None = None,
        on_matches: SearchMatchCallback | None = None,
        part: str = "all",
        coverage: dict[str, int] | None = None,
    ) -> tuple[list[dict], int, FolderIndexSource]:
        """Search this folder's Camel summary. The summary is the only UID set.

        ``coverage`` receives ``summary_count``: how many messages the local
        summary held, so the caller can tell a search over an incomplete local
        view from a search with no hits (#621).
        """
        if cancellable.is_cancelled():
            return [], 0, "local"
        folder = self._open_folder_unlocked(
            account_uid, folder_name, allow_online=False
        )
        if folder is None:
            if coverage is not None:
                coverage["summary_count"] = 0
            return [], 0, "local"
        uids = [str(uid) for uid in folder_get_uids(folder) if uid]
        if coverage is not None:
            coverage["summary_count"] = len(uids)
        unread = folder_get_unread_count(folder)
        expression = query_to_sexp_part(query, part)
        if not expression:
            return [], unread, "local"
        search_trace(
            "search_filter_begin",
            account=account_uid,
            folder=folder_name,
            message_count=len(uids),
            needs_body=query_requires_body_scan(query),
            has_folder=True,
            source="local",
        )
        if on_progress is not None:
            on_progress(
                SearchFilterProgress(0, len(uids), 0)
            )
        if not uids or cancellable.is_cancelled():
            return [], unread, "local"
        matched_uids = self._folder_search_uids_unlocked(
            folder, expression, uids, cancellable
        )
        if cancellable.is_cancelled():
            search_trace(
                "search_filter_cancelled",
                account=account_uid,
                folder=folder_name,
            )
            return [], unread, "local"
        backend = self._backend_for_account(account_uid)
        messages: list[dict] = []
        skipped = 0
        for uid in matched_uids:
            info = folder_get_message_info(folder, uid)
            if info is None:
                skipped += 1
                continue
            try:
                messages.append(
                    message_info_to_dict(info, uid=uid, backend=backend)
                )
            except (OSError, OverflowError, ValueError):
                skipped += 1
                log.debug(
                    "Skipping search hit %s in %r", uid, folder_name, exc_info=True
                )
        if skipped:
            # Never drop hits silently (#621).
            log.warning(
                "Search skipped %d hit(s) in %s/%s without usable message info",
                skipped,
                account_uid[:8],
                folder_name,
            )
        messages = sort_messages_newest_first(messages)
        if on_matches is not None and messages:
            for start in range(0, len(messages), SEARCH_MATCH_BATCH_SIZE):
                on_matches(messages[start : start + SEARCH_MATCH_BATCH_SIZE])
        if on_progress is not None:
            on_progress(
                SearchFilterProgress(len(uids), len(uids), len(messages))
            )
        search_trace(
            "search_filter_result",
            account=account_uid,
            folder=folder_name,
            match_count=len(messages),
        )
        return messages, unread, "local"

    def _search_folder_messages_unlocked(
        self,
        account_uid: str,
        folder_name: str,
        query: MessageSearchQuery,
        *,
        sync: bool,
        on_progress: SearchProgressCallback | None = None,
        on_matches: SearchMatchCallback | None = None,
        part: str = "all",
        with_coverage: bool = False,
    ) -> tuple:
        """Search one folder. ``with_coverage`` appends the local summary size.

        The default result is ``(messages, unread, total, source)``. With
        ``with_coverage`` a fifth item is the number of messages the local
        summary held when it was searched (#621).
        """
        cancellable = self._begin_folder_search_unlocked()
        self._register_helper_op_cancellable(cancellable)
        coverage: dict[str, int] = {}
        try:
            with search_trace_timer(
                "search_folder",
                account=account_uid,
                folder=folder_name,
                terms=len(query.terms),
            ):
                filtered, unread, source = self._search_single_folder_index_unlocked(
                    account_uid,
                    folder_name,
                    query,
                    cancellable=cancellable,
                    on_progress=on_progress,
                    on_matches=on_matches,
                    part=part,
                    coverage=coverage,
                )
                extra = (
                    (int(coverage.get("summary_count", -1)),)
                    if with_coverage
                    else ()
                )
                if cancellable.is_cancelled():
                    # e.g. a message read preempted the helper. An empty list
                    # here would read as "no matches" in this folder (#609).
                    raise SearchCancelled(
                        f"Search of {folder_name} was cancelled"
                    )
                return (filtered, unread, len(filtered), source, *extra)
        finally:
            self._clear_helper_op_cancellable(cancellable)
            self._end_folder_search_unlocked(cancellable)

    def _search_folder_jobs_unlocked(
        self,
        folder_jobs: list[tuple[str, str, str]],
        query: MessageSearchQuery,
        *,
        cancellable: Gio.Cancellable,
        on_progress: SearchProgressCallback | None = None,
        on_matches: SearchMatchCallback | None = None,
    ) -> tuple[list[dict], int, int, FolderIndexSource]:
        folders_total = len(folder_jobs)
        matched: list[dict] = []

        def report_folder_progress(
            progress: SearchFilterProgress,
            *,
            account_label: str,
            folder_label: str,
            folders_done: int,
            matched_before_folder: int,
        ) -> None:
            if on_progress is None:
                return
            on_progress(
                SearchFilterProgress(
                    progress.scanned,
                    progress.message_count,
                    matched_before_folder + progress.matches,
                    account_label=account_label,
                    folder_label=folder_label,
                    folders_done=folders_done,
                    folders_total=folders_total,
                )
            )

        for folders_done, (account_uid, folder_name, folder_label) in enumerate(
            folder_jobs, start=1
        ):
            if cancellable.is_cancelled():
                break
            account_label = self.get_account(account_uid).display_label
            matched_before_folder = len(matched)

            def folder_on_matches(
                batch: list[dict],
                *,
                _account_uid: str = account_uid,
                _folder_name: str = folder_name,
            ) -> None:
                if not batch or on_matches is None:
                    return
                annotated = [
                    annotate_search_match(
                        message,
                        account_uid=_account_uid,
                        folder_name=_folder_name,
                    )
                    for message in batch
                ]
                matched.extend(annotated)
                on_matches(annotated)

            filtered, _unread, _source = self._search_single_folder_index_unlocked(
                account_uid,
                folder_name,
                query,
                cancellable=cancellable,
                on_progress=lambda progress, al=account_label, fl=folder_label, fd=folders_done, mbf=matched_before_folder: report_folder_progress(
                    progress,
                    account_label=al,
                    folder_label=fl,
                    folders_done=fd,
                    matched_before_folder=mbf,
                ),
                on_matches=folder_on_matches,
            )
            if cancellable.is_cancelled():
                break
            if on_matches is None:
                matched.extend(
                    annotate_search_match(
                        message,
                        account_uid=account_uid,
                        folder_name=folder_name,
                    )
                    for message in filtered
                )

        if cancellable.is_cancelled():
            return [], 0, 0, "memory"

        sorted_matches = sort_messages_newest_first(matched)
        match_count = len(sorted_matches)
        return sorted_matches, 0, match_count, "memory"

    def _folder_jobs_for_all_unlocked(self) -> list[tuple[str, str, str]]:
        folder_jobs: list[tuple[str, str, str]] = []
        for account in self.list_accounts():
            for folder in self._ordered_searchable_folders_unlocked(account.uid):
                full_name = folder.get("full_name")
                if not full_name:
                    continue
                display = folder.get("display_name") or full_name
                folder_jobs.append((account.uid, full_name, display))
        return folder_jobs

    def _folder_jobs_for_account_unlocked(
        self, account_uid: str
    ) -> list[tuple[str, str, str]]:
        folder_jobs: list[tuple[str, str, str]] = []
        for folder in self._ordered_searchable_folders_unlocked(account_uid):
            full_name = folder.get("full_name")
            if not full_name:
                continue
            display = folder.get("display_name") or full_name
            folder_jobs.append((account_uid, full_name, display))
        return folder_jobs

    def _start_search_folder_jobs(
        self,
        folder_jobs: list[tuple[str, str, str]],
        query: MessageSearchQuery,
        *,
        on_progress: SearchProgressCallback | None = None,
        on_matches: SearchMatchCallback | None = None,
        on_complete: SearchCompleteCallback | None = None,
        on_error: SearchErrorCallback | None = None,
    ) -> None:
        """Search one folder per mail-I/O task so interactive reads can interleave.

        A folder search that fails ends the search with ``on_error``; it is
        never reported as an empty result (#535).
        """
        cancellable = self._begin_folder_search_unlocked()
        matched: list[dict] = []
        folders_total = len(folder_jobs)
        state: dict[str, Any] = {
            "index": 0,
            "folder_ctx": None,
            "scan_cursor": None,
        }

        def finish(*, cancelled: bool = False) -> None:
            try:
                if cancelled or cancellable.is_cancelled():
                    if on_complete is not None:
                        on_complete(([], 0, 0, "memory"))
                    return
                sorted_matches = sort_messages_newest_first(matched)
                match_count = len(sorted_matches)
                if on_complete is not None:
                    on_complete((sorted_matches, 0, match_count, "memory"))
            finally:
                self._end_folder_search_unlocked(cancellable)

        def report_folder_progress(
            progress: SearchFilterProgress,
            *,
            account_label: str,
            folder_label: str,
            folders_done: int,
            matched_before_folder: int,
        ) -> None:
            if on_progress is None:
                return
            on_progress(
                SearchFilterProgress(
                    progress.scanned,
                    progress.message_count,
                    matched_before_folder + progress.matches,
                    account_label=account_label,
                    folder_label=folder_label,
                    folders_done=folders_done,
                    folders_total=folders_total,
                )
            )

        def run_folder() -> None:
            if cancellable.is_cancelled():
                finish(cancelled=True)
                return
            folder_index = state["index"]
            if folder_index >= len(folder_jobs):
                finish()
                return

            account_uid, folder_name, folder_label = folder_jobs[folder_index]
            account_label = self.get_account(account_uid).display_label
            folders_done = folder_index + 1
            matched_before_folder = len(matched)

            def folder_on_matches(
                batch: list[dict],
                *,
                _account_uid: str = account_uid,
                _folder_name: str = folder_name,
            ) -> None:
                if not batch or on_matches is None:
                    return
                annotated = [
                    annotate_search_match(
                        message,
                        account_uid=_account_uid,
                        folder_name=_folder_name,
                    )
                    for message in batch
                ]
                matched.extend(annotated)
                on_matches(annotated)

            try:
                _filtered, _unread, _source = (
                    self._search_single_folder_index_unlocked(
                        account_uid,
                        folder_name,
                        query,
                        cancellable=cancellable,
                        on_progress=lambda progress, al=account_label, fl=folder_label, fd=folders_done, mbf=matched_before_folder: report_folder_progress(
                            progress,
                            account_label=al,
                            folder_label=fl,
                            folders_done=fd,
                            matched_before_folder=mbf,
                        ),
                        on_matches=folder_on_matches,
                    )
                )
            except Exception as exc:
                log.warning(
                    "Search failed for %s/%s: %s", account_uid, folder_name, exc
                )
                log.debug("Search failure detail", exc_info=True)
                try:
                    if on_error is None:
                        raise
                    if not cancellable.is_cancelled():
                        on_error(exc)
                finally:
                    self._end_folder_search_unlocked(cancellable)
                return
            if cancellable.is_cancelled():
                finish(cancelled=True)
                return

            state["index"] = folder_index + 1
            get_mail_io_thread().submit(run_folder)

        if is_mail_io_thread():
            run_folder()
        else:
            get_mail_io_thread().submit_front(run_folder)

    def _search_terms_payload(self, query: MessageSearchQuery) -> list[dict]:
        return [
            {"field": term.field, "value": term.value, "negated": term.negated}
            for term in query.terms
        ]

    def _helper_search_folder_jobs(
        self,
        account_uids: list[str],
        failures: list[Exception] | None = None,
    ) -> list[tuple[str, str, str]]:
        """Folders to search, from the helper folder list. No folder-index.

        A folder list that fails is appended to ``failures`` so the search
        reports it instead of finishing with nothing to search (#535).
        """
        jobs: list[tuple[str, str, str]] = []
        for account_uid in account_uids:
            try:
                folders = self.list_folders(account_uid)
            except Exception as exc:
                log.warning(
                    "Could not list folders for search on %s: %s",
                    account_uid,
                    exc,
                )
                log.debug("Folder list failure detail", exc_info=True)
                if failures is not None:
                    failures.append(exc)
                continue
            searchable = [
                folder
                for folder in folders
                if folder_can_contain_messages(folder)
                and not is_post_outbox_folder(folder.get("full_name"))
            ]
            ordered = sorted(
                searchable,
                key=lambda folder: (
                    0
                    if str(folder.get("full_name") or "").upper()
                    in {"INBOX", "INBOX/"}
                    else 1
                    if str(folder.get("full_name") or "").lower()
                    in {"sent", "sent mail", "sent messages"}
                    else 2,
                    str(folder.get("full_name") or ""),
                ),
            )
            for folder in ordered:
                full_name = folder.get("full_name")
                if not full_name:
                    continue
                jobs.append(
                    (
                        account_uid,
                        str(full_name),
                        str(folder.get("display_name") or full_name),
                    )
                )
        return jobs

    def _known_server_total(self, account_uid: str, folder_name: str) -> int:
        """Best known server message count, or -1. Takes no service lock."""
        if is_heavy_folder_name(folder_name):
            cached = folder_status_cache.load(account_uid, folder_name)
            return cached[1] if cached is not None else -1
        for folder in self._folder_tree_cache.get(account_uid) or []:
            if folder.get("full_name") == folder_name:
                try:
                    return int(folder.get("total", -1))
                except (TypeError, ValueError):
                    return -1
        return -1

    def _local_view_incomplete(
        self, account_uid: str, folder_name: str, summary_count: int
    ) -> bool:
        try:
            return folder_status_cache.local_view_incomplete(
                folder_name,
                summary_count,
                self._known_server_total(account_uid, folder_name),
            )
        except Exception:
            log.debug("Could not judge search coverage", exc_info=True)
            return False

    def _start_helper_search(
        self,
        account_uids: list[str],
        query: MessageSearchQuery,
        *,
        folder_name: str | None = None,
        on_progress: SearchProgressCallback | None = None,
        on_matches: SearchMatchCallback | None = None,
        on_complete: SearchCompleteCallback | None = None,
        on_error: SearchErrorCallback | None = None,
        on_partial_failure: SearchPartialFailureCallback | None = None,
        on_incomplete_view: SearchIncompleteViewCallback | None = None,
    ) -> None:
        """Run Camel folder search in each account helper and stream hits.

        A helper call that fails is never read as "no matches" (#535). If
        every call failed, ``on_error`` gets the first failure and
        ``on_complete`` is not called. If only some failed, their hits are
        kept, ``on_partial_failure`` is told, and ``on_complete`` runs.

        A search only sees the helper's local summary. When a folder's summary
        is clearly smaller than the known server total (or an Archive-like
        folder has nothing local), ``on_incomplete_view`` gets a note before
        ``on_complete`` so "no results" is not read as "nothing there" (#621).
        """
        terms = self._search_terms_payload(query)
        with self._folder_search_state_lock:
            self._helper_search_generation += 1
            generation = self._helper_search_generation

        def superseded() -> bool:
            # A newer search started: stop calling the helpers, so later work
            # does not queue behind a search nobody waits for (#609).
            return self._helper_search_generation != generation

        def run() -> None:
            failures: list[Exception] = []
            # Header fetch holds this account's helper. Search has to take
            # the lock, including when the folder being searched is the one
            # still fetching headers.
            for account_uid in account_uids:
                try:
                    self.cancel_account_heavy_folder_index(account_uid)
                except Exception:
                    log.debug(
                        "Could not stop header fetch before search on %s",
                        account_uid,
                        exc_info=True,
                    )
            # A known folder is searched directly. Listing every folder first
            # waits on the helper, so a selected-folder search never starts
            # while another folder refresh holds that account.
            if folder_name is not None and len(account_uids) == 1:
                jobs = [(account_uids[0], folder_name, folder_name)]
            else:
                jobs = self._helper_search_folder_jobs(account_uids, failures)
                if folder_name is not None:
                    jobs = [job for job in jobs if job[1] == folder_name]
                    if not jobs and account_uids:
                        jobs = [(account_uids[0], folder_name, folder_name)]
            # Header hits first. A body scan that fails or runs long must
            # not throw those hits away.
            parts = ["header"]
            if query_requires_body_scan(query):
                parts.append("body")
            matched: list[dict] = []
            seen: set[tuple[str, str, str]] = set()
            calls_ok = 0
            incomplete_labels: list[str] = []
            folders_total = len(jobs)
            for index, (job_account, job_folder, folder_label) in enumerate(
                jobs, start=1
            ):
                summary_count: int | None = None
                for part in parts:
                    if superseded():
                        return
                    try:
                        result = self._helper_search_part(
                            job_account, job_folder, terms, part, superseded
                        )
                    except Exception as exc:
                        if superseded():
                            return
                        log.warning(
                            "Helper search failed for %s/%s part=%s: %s",
                            job_account,
                            job_folder,
                            part,
                            exc,
                        )
                        log.debug("Helper search failure detail", exc_info=True)
                        failures.append(exc)
                        continue
                    if superseded():
                        return
                    calls_ok += 1
                    messages: list[dict] = []
                    if isinstance(result, (list, tuple)) and result:
                        raw_messages = result[0]
                        if isinstance(raw_messages, list):
                            messages = raw_messages
                        if (
                            len(result) > 4
                            and isinstance(result[4], int)
                            and not isinstance(result[4], bool)
                        ):
                            summary_count = result[4]
                    annotated = []
                    for message in messages:
                        if not isinstance(message, dict):
                            continue
                        hit = annotate_search_match(
                            message,
                            account_uid=job_account,
                            folder_name=job_folder,
                        )
                        key = (
                            job_account,
                            job_folder,
                            str(hit.get("uid") or ""),
                        )
                        if key in seen:
                            continue
                        seen.add(key)
                        annotated.append(hit)
                    if annotated and on_matches is not None:
                        on_matches(annotated)
                    matched.extend(annotated)
                if summary_count is not None and self._local_view_incomplete(
                    job_account, job_folder, summary_count
                ):
                    incomplete_labels.append(folder_label)
                if on_progress is not None:
                    account_label = ""
                    try:
                        account_label = self.get_account(job_account).display_label
                    except Exception:
                        account_label = job_account
                    on_progress(
                        SearchFilterProgress(
                            index,
                            folders_total,
                            len(matched),
                            account_label=account_label,
                            folder_label=folder_label,
                            folders_done=index,
                            folders_total=folders_total,
                        )
                    )
            if superseded():
                return
            if failures and calls_ok == 0:
                # Nothing could be searched. Report the failure; an empty
                # result list would read as "No Matches".
                if on_error is not None:
                    on_error(failures[0])
                return
            if failures and on_partial_failure is not None:
                on_partial_failure(
                    f"Search incomplete: {len(failures)} search "
                    f"{'step' if len(failures) == 1 else 'steps'} failed."
                )
            if incomplete_labels and on_incomplete_view is not None:
                on_incomplete_view(
                    folder_status_cache.incomplete_view_message(
                        incomplete_labels
                    )
                )
            if on_complete is not None:
                ordered = sort_messages_newest_first(matched)
                on_complete((ordered, 0, len(ordered), "local"))

        # Do not run this on the single mail I/O thread. A helper call there
        # blocks every later search until that call returns (#513).
        if is_mail_io_thread():
            threading.Thread(
                target=run, name="mail-job-front-search", daemon=True
            ).start()
        else:
            run()

    def _helper_search_part(
        self,
        account_uid: str,
        folder_name: str,
        terms: list[dict],
        part: str,
        superseded: Callable[[], bool],
    ) -> Any:
        """Search one folder part in the helper; retry if a read cancelled it.

        Opening a message preempts the helper and cancels a running search
        (#494). That folder is searched again rather than dropped (#609).
        """
        attempt = 0
        while True:
            try:
                return self._camel_helper_call(
                    "search_folder_messages",
                    account_uid,
                    [account_uid, folder_name],
                    {
                        "terms": terms,
                        "sync": False,
                        "part": part,
                        "with_coverage": True,
                    },
                )
            except CamelHelperError as exc:
                cancelled = getattr(exc, "error_type", "") == "SearchCancelled"
                attempt += 1
                if not cancelled or attempt > _SEARCH_CANCEL_RETRIES or superseded():
                    raise
                log.info(
                    "Search of %s/%s was cancelled; searching it again (%d)",
                    account_uid,
                    folder_name,
                    attempt,
                )

    def start_search_all_messages(
        self,
        query: MessageSearchQuery,
        *,
        on_progress: SearchProgressCallback | None = None,
        on_matches: SearchMatchCallback | None = None,
        on_complete: SearchCompleteCallback | None = None,
        on_error: SearchErrorCallback | None = None,
        on_partial_failure: SearchPartialFailureCallback | None = None,
        on_incomplete_view: SearchIncompleteViewCallback | None = None,
    ) -> None:
        if camel_helpers_enabled():
            self._start_helper_search(
                [account.uid for account in self.list_accounts()],
                query,
                on_progress=on_progress,
                on_matches=on_matches,
                on_complete=on_complete,
                on_error=on_error,
                on_partial_failure=on_partial_failure,
                on_incomplete_view=on_incomplete_view,
            )
            return
        if is_mail_io_thread():
            folder_jobs = self._folder_jobs_for_all_unlocked()
            self._start_search_folder_jobs(
                folder_jobs,
                query,
                on_progress=on_progress,
                on_matches=on_matches,
                on_complete=on_complete,
                on_error=on_error,
            )
            return
        get_mail_io_thread().submit_front(
            self.start_search_all_messages,
            query,
            on_progress=on_progress,
            on_matches=on_matches,
            on_complete=on_complete,
            on_error=on_error,
            on_partial_failure=on_partial_failure,
            on_incomplete_view=on_incomplete_view,
        )

    def start_search_account_messages(
        self,
        account_uid: str,
        query: MessageSearchQuery,
        *,
        on_progress: SearchProgressCallback | None = None,
        on_matches: SearchMatchCallback | None = None,
        on_complete: SearchCompleteCallback | None = None,
        on_error: SearchErrorCallback | None = None,
        on_partial_failure: SearchPartialFailureCallback | None = None,
        on_incomplete_view: SearchIncompleteViewCallback | None = None,
    ) -> None:
        if camel_helpers_enabled():
            self._start_helper_search(
                [account_uid],
                query,
                on_progress=on_progress,
                on_matches=on_matches,
                on_complete=on_complete,
                on_error=on_error,
                on_partial_failure=on_partial_failure,
                on_incomplete_view=on_incomplete_view,
            )
            return
        if is_mail_io_thread():
            folder_jobs = self._folder_jobs_for_account_unlocked(account_uid)
            self._start_search_folder_jobs(
                folder_jobs,
                query,
                on_progress=on_progress,
                on_matches=on_matches,
                on_complete=on_complete,
                on_error=on_error,
            )
            return
        get_mail_io_thread().submit_front(
            self.start_search_account_messages,
            account_uid,
            query,
            on_progress=on_progress,
            on_matches=on_matches,
            on_complete=on_complete,
            on_error=on_error,
            on_partial_failure=on_partial_failure,
            on_incomplete_view=on_incomplete_view,
        )

    def start_search_folder_messages(
        self,
        account_uid: str,
        folder_name: str,
        query: MessageSearchQuery,
        *,
        on_progress: SearchProgressCallback | None = None,
        on_matches: SearchMatchCallback | None = None,
        on_complete: SearchCompleteCallback | None = None,
        on_error: SearchErrorCallback | None = None,
        on_partial_failure: SearchPartialFailureCallback | None = None,
        on_incomplete_view: SearchIncompleteViewCallback | None = None,
    ) -> None:
        if camel_helpers_enabled():
            self._start_helper_search(
                [account_uid],
                query,
                folder_name=folder_name,
                on_progress=on_progress,
                on_matches=on_matches,
                on_complete=on_complete,
                on_error=on_error,
                on_partial_failure=on_partial_failure,
                on_incomplete_view=on_incomplete_view,
            )
            return
        if is_mail_io_thread():
            display = folder_name
            for folder in self._ordered_searchable_folders_unlocked(account_uid):
                if folder.get("full_name") == folder_name:
                    display = folder.get("display_name") or folder_name
                    break
            self._start_search_folder_jobs(
                [(account_uid, folder_name, display)],
                query,
                on_progress=on_progress,
                on_matches=on_matches,
                on_complete=on_complete,
                on_error=on_error,
            )
            return
        get_mail_io_thread().submit_front(
            self.start_search_folder_messages,
            account_uid,
            folder_name,
            query,
            on_progress=on_progress,
            on_matches=on_matches,
            on_complete=on_complete,
            on_error=on_error,
            on_partial_failure=on_partial_failure,
            on_incomplete_view=on_incomplete_view,
        )

    def _search_all_messages_unlocked(
        self,
        query: MessageSearchQuery,
        *,
        on_progress: SearchProgressCallback | None = None,
        on_matches: SearchMatchCallback | None = None,
    ) -> tuple[list[dict], int, int, FolderIndexSource]:
        cancellable = self._begin_folder_search_unlocked()
        try:
            with search_trace_timer("search_all", terms=len(query.terms)):
                folder_jobs = self._folder_jobs_for_all_unlocked()
                return self._search_folder_jobs_unlocked(
                    folder_jobs,
                    query,
                    cancellable=cancellable,
                    on_progress=on_progress,
                    on_matches=on_matches,
                )
        finally:
            self._end_folder_search_unlocked(cancellable)

    def _search_account_messages_unlocked(
        self,
        account_uid: str,
        query: MessageSearchQuery,
        *,
        on_progress: SearchProgressCallback | None = None,
        on_matches: SearchMatchCallback | None = None,
    ) -> tuple[list[dict], int, int, FolderIndexSource]:
        cancellable = self._begin_folder_search_unlocked()
        try:
            with search_trace_timer(
                "search_account",
                account=account_uid,
                terms=len(query.terms),
            ):
                folder_jobs = self._folder_jobs_for_account_unlocked(account_uid)
                return self._search_folder_jobs_unlocked(
                    folder_jobs,
                    query,
                    cancellable=cancellable,
                    on_progress=on_progress,
                    on_matches=on_matches,
                )
        finally:
            self._end_folder_search_unlocked(cancellable)

    def search_all_messages(
        self,
        query: MessageSearchQuery,
        *,
        on_progress: SearchProgressCallback | None = None,
        on_matches: SearchMatchCallback | None = None,
    ) -> tuple[list[dict], int, int, FolderIndexSource]:
        if is_mail_io_thread():
            return self._search_all_messages_unlocked(
                query,
                on_progress=on_progress,
                on_matches=on_matches,
            )
        return get_mail_io_thread().run_sync(
            self._search_all_messages_unlocked,
            query,
            on_progress=on_progress,
            on_matches=on_matches,
        )

    def search_account_messages(
        self,
        account_uid: str,
        query: MessageSearchQuery,
        *,
        on_progress: SearchProgressCallback | None = None,
        on_matches: SearchMatchCallback | None = None,
    ) -> tuple[list[dict], int, int, FolderIndexSource]:
        if is_mail_io_thread():
            return self._search_account_messages_unlocked(
                account_uid,
                query,
                on_progress=on_progress,
                on_matches=on_matches,
            )
        return get_mail_io_thread().run_sync(
            self._search_account_messages_unlocked,
            account_uid,
            query,
            on_progress=on_progress,
            on_matches=on_matches,
        )

    def search_folder_messages(
        self,
        account_uid: str,
        folder_name: str,
        query: MessageSearchQuery | list[dict] | None = None,
        *,
        sync: bool = False,
        terms: list[dict] | None = None,
        part: str = "all",
        on_progress: SearchProgressCallback | None = None,
        on_matches: SearchMatchCallback | None = None,
        with_coverage: bool = False,
    ) -> tuple:
        parsed = self._coerce_search_query(query, terms)
        if is_mail_io_thread():
            return self._search_folder_messages_unlocked(
                account_uid,
                folder_name,
                parsed,
                sync=sync,
                on_progress=on_progress,
                on_matches=on_matches,
                part=part,
                with_coverage=with_coverage,
            )
        return get_mail_io_thread().run_sync(
            self._search_folder_messages_unlocked,
            account_uid,
            folder_name,
            parsed,
            sync=sync,
            on_progress=on_progress,
            on_matches=on_matches,
            part=part,
            with_coverage=with_coverage,
        )

    def list_messages_with_stats(
        self,
        account_uid: str,
        folder_name: str,
        limit: int = DEFAULT_MESSAGE_PAGE_SIZE,
    ) -> tuple[list[dict], int, int]:
        messages, unread, total, _has_more = self.list_messages_page(
            account_uid, folder_name, offset=0, limit=limit
        )
        return messages, unread, total

    def _list_messages_page_unlocked(
        self,
        account_uid: str,
        folder_name: str,
        *,
        offset: int,
        limit: int,
        sync: bool,
    ) -> tuple[list[dict], int, int, bool]:
        with self._lock:
            index, _source = self._get_folder_index_unlocked(
                account_uid, folder_name, sync=sync
            )
            filtered = self._filter_pending_local_removals(
                account_uid, folder_name, list(index.messages)
            )
            page, has_more = paginate_messages(filtered, offset, limit)
            return page, index.unread, index.total, has_more

    def _prefer_nonempty_folder_index(
        self,
        account_uid: str,
        folder_name: str,
        index: _FolderMessageIndex,
    ) -> tuple[_FolderMessageIndex, FolderIndexSource | None]:
        """Keep RAM/disk when Camel's summary is empty or a stale other-folder set.

        For IMAP, Camel's summary after sync is authoritative: an empty summary
        drops ghost folder-index rows (#441); a non-empty summary that does not
        cover every RAM/disk identity still wins so new UIDs appear and ghosts
        drop (#463). Heavy Graph/M365 folders keep uncovered RAM/disk so a
        partial summary cannot wipe Archive (#208). Other folders union Camel
        into that saved list so new Inbox/Sent/Drafts messages appear (#479).
        """
        key = (account_uid, folder_name)
        ram = self._folder_indexes.get(key)
        cached = folder_index_cache.load(account_uid, folder_name)
        backend = (self._backend_for_account(account_uid) or "").lower()
        imap_authoritative = backend in {"imap", "imapx"}
        imap_empty_is_authoritative = imap_authoritative and (
            not index.messages
        )

        def _from_cache() -> _FolderMessageIndex | None:
            if cached is None or not cached[0]:
                return None
            messages, unread, total = cached
            return _FolderMessageIndex(
                messages=messages, unread=unread, total=total
            )

        if not index.messages:
            if imap_empty_is_authoritative:
                # Drop ghosts so Drafts/Sent/etc. don't list dead UIDs (#441).
                if (ram is not None and ram.messages) or (
                    cached is not None and cached[0]
                ):
                    log.info(
                        "Dropping ghost folder-index for IMAP %s/%s after "
                        "empty Camel summary (memory=%d disk=%d)",
                        account_uid,
                        folder_name,
                        len(ram.messages) if ram is not None else 0,
                        len(cached[0]) if cached is not None else 0,
                    )
                    folder_index_cache.invalidate(account_uid, folder_name)
                    folder_status_cache.clear(account_uid, folder_name)
                return index, None
            if ram is not None and ram.messages:
                log.warning(
                    "Keeping in-memory folder index for %s/%s after empty Camel summary "
                    "(memory=%d)",
                    account_uid,
                    folder_name,
                    len(ram.messages),
                )
                return ram, "memory"
            disk = _from_cache()
            if disk is not None:
                log.warning(
                    "Keeping on-disk folder index for %s/%s after empty Camel summary "
                    "(disk=%d)",
                    account_uid,
                    folder_name,
                    len(disk.messages),
                )
                return disk, "disk_cache"
            return index, None

        disk = _from_cache()
        uncovered: list[tuple[str, _FolderMessageIndex]] = []
        for source, other in (("memory", ram), ("disk_cache", disk)):
            if other is None or not other.messages:
                continue
            if folder_index_covers_identities(index.messages, other.messages):
                continue
            if imap_authoritative:
                # Ghosts in RAM/disk make Camel look uncovered; keep Camel so
                # new UIDs are not discarded (#463).
                log.info(
                    "Accepting Camel folder index for IMAP %s/%s over uncovered "
                    "%s index (camel=%d, discarded=%d) (#463)",
                    account_uid,
                    folder_name,
                    source,
                    len(index.messages),
                    len(other.messages),
                )
                return index, None
            uncovered.append((source, other))
        if not uncovered:
            return index, None
        if not is_heavy_folder_name(folder_name):
            # Camel is primary so a matching Message-ID keeps the live UID.
            # Saved rows Camel did not return stay (#479).
            merged_messages = list(index.messages)
            saved_count = 0
            for _source, other in uncovered:
                saved_count = max(saved_count, len(other.messages))
                merged_messages = union_folder_index_messages(
                    merged_messages, other.messages
                )
            merged_messages = sort_messages_newest_first(merged_messages)
            log.info(
                "Merging Camel folder index for %s/%s after uncovered summary "
                "(camel=%d, saved=%d, merged=%d) (#479)",
                account_uid,
                folder_name,
                len(index.messages),
                saved_count,
                len(merged_messages),
            )
            return (
                _FolderMessageIndex(
                    messages=merged_messages,
                    unread=index.unread,
                    total=max(index.total, len(merged_messages)),
                ),
                "server",
            )
        source, other = uncovered[0]
        log.warning(
            "Keeping %s folder index for %s/%s after uncovered Camel summary "
            "(camel=%d, kept=%d)",
            source,
            account_uid,
            folder_name,
            len(index.messages),
            len(other.messages),
        )
        return other, source

    def _clear_ghost_folder_index_after_empty_camel(
        self,
        account_uid: str,
        folder_name: str,
        by_uid: dict[str, dict] | None = None,
        by_identity: dict[str, str] | None = None,
    ) -> None:
        """Remove Post folder-index + STATUS when Camel summary is confirmed empty (#441).

        Bypasses heavy-folder invalidate skip — those ghosts are exactly what
        block readable state after an IMAP summary wipe.
        """
        if by_uid is not None:
            by_uid.clear()
        if by_identity is not None:
            by_identity.clear()
        empty = _FolderMessageIndex(messages=[], unread=0, total=0)
        with self._lock:
            self._store_folder_index(account_uid, folder_name, empty)
        folder_index_cache.invalidate(account_uid, folder_name)
        folder_status_cache.clear(account_uid, folder_name)
        log.warning(
            "Cleared ghost folder-index/STATUS for %s/%s after empty Camel "
            "summary (#441)",
            account_uid,
            folder_name,
        )

    def _get_folder_index_unlocked(
        self,
        account_uid: str,
        folder_name: str,
        *,
        sync: bool,
    ) -> tuple[_FolderMessageIndex, FolderIndexSource]:
        key = (account_uid, folder_name)
        heavy = is_heavy_folder_name(folder_name)
        if sync and heavy:
            # Archive/Trash/Junk are grown by continue_heavy_folder_index.
            # A full Camel refresh_info rebuild here collapses a multi-thousand
            # progressive index back to the local summary (~1.3k) and wipes
            # disk (#208). Prefer memory/disk; seed from local summary only
            # when nothing is cached yet.
            existing = self._folder_indexes.get(key)
            source: FolderIndexSource = "memory"
            if existing is None:
                cached = folder_index_cache.load(account_uid, folder_name)
                if cached is not None:
                    messages, unread, total = cached
                    existing = _FolderMessageIndex(
                        messages=messages,
                        unread=unread,
                        total=total,
                    )
                    self._store_folder_index(account_uid, folder_name, existing)
                    source = "disk_cache"
            if existing is not None:
                existing, source = self._union_heavy_index_with_disk_unlocked(
                    account_uid, folder_name, existing, source
                )
            if existing is not None and existing.messages:
                log.debug(
                    "Heavy-folder skip sync rebuild for %s/%s "
                    "(keeping %d indexed headers)",
                    account_uid,
                    folder_name,
                    len(existing.messages),
                )
                return existing, source
            index = self._build_folder_index_unlocked(
                account_uid, folder_name, sync=False
            )
            index = self._store_folder_index(account_uid, folder_name, index)
            if index.messages:
                folder_index_cache.save(
                    account_uid,
                    folder_name,
                    index.messages,
                    index.unread,
                    index.total,
                    grow_only=True,
                )
            return index, "local"

        if sync:
            index = self._build_folder_index_unlocked(
                account_uid, folder_name, sync=True
            )
            kept, kept_source = self._prefer_nonempty_folder_index(
                account_uid, folder_name, index
            )
            if kept_source in ("memory", "disk_cache"):
                kept = self._store_folder_index(account_uid, folder_name, kept)
                return kept, kept_source
            # "server" is a non-heavy union of Camel plus saved rows (#479).
            # Persist it; returning before save left the next open on the old list.
            to_save = kept if kept_source == "server" else index
            to_save = self._store_folder_index(account_uid, folder_name, to_save)
            should_save = kept_source == "server" or (
                _folder_index_is_cacheable(to_save)
                and (
                    to_save.messages
                    or folder_index_cache.load(account_uid, folder_name) is None
                )
            )
            if should_save:
                folder_index_cache.save(
                    account_uid,
                    folder_name,
                    to_save.messages,
                    to_save.unread,
                    to_save.total,
                    grow_only=heavy,
                )
            return to_save, "server"

        index = self._folder_indexes.get(key)
        if index is not None:
            if heavy:
                return self._union_heavy_index_with_disk_unlocked(
                    account_uid, folder_name, index, "memory"
                )
            return index, "memory"

        cached = folder_index_cache.load(account_uid, folder_name)
        if cached is not None:
            messages, unread, total = cached
            index = _FolderMessageIndex(
                messages=messages,
                unread=unread,
                total=total,
            )
            index = self._store_folder_index(account_uid, folder_name, index)
            return index, "disk_cache"

        index = self._build_folder_index_unlocked(
            account_uid, folder_name, sync=False
        )
        index = self._store_folder_index(account_uid, folder_name, index)
        if index.messages or index.total:
            if _folder_index_is_cacheable(index):
                existing = folder_index_cache.load(account_uid, folder_name)
                # Never replace a larger on-disk index with a partial Camel
                # summary (common for M365 Archive before refresh_info) (#189).
                if existing is not None and len(existing[0]) > len(index.messages):
                    log.debug(
                        "Keeping larger disk cache for %s/%s "
                        "(disk=%d, camel=%d)",
                        account_uid,
                        folder_name,
                        len(existing[0]),
                        len(index.messages),
                    )
                    messages, unread, total = existing
                    index = _FolderMessageIndex(
                        messages=messages,
                        unread=unread,
                        total=total,
                    )
                    index = self._store_folder_index(account_uid, folder_name, index)
                    return index, "disk_cache"
                folder_index_cache.save(
                    account_uid,
                    folder_name,
                    index.messages,
                    index.unread,
                    index.total,
                    grow_only=heavy,
                )
            elif heavy:
                existing = folder_index_cache.load(account_uid, folder_name)
                if existing is not None and len(existing[0]) > len(index.messages):
                    messages, unread, total = existing
                    index = _FolderMessageIndex(
                        messages=messages,
                        unread=unread,
                        total=total,
                    )
                    index = self._store_folder_index(account_uid, folder_name, index)
                    return index, "disk_cache"
                if _should_save_heavy_folder_index(index.messages, existing):
                    folder_index_cache.save(
                        account_uid,
                        folder_name,
                        index.messages,
                        index.unread,
                        max(index.total, len(index.messages)),
                        grow_only=True,
                    )
        return index, "local"

    def _union_heavy_index_with_disk_unlocked(
        self,
        account_uid: str,
        folder_name: str,
        existing: _FolderMessageIndex,
        source: FolderIndexSource,
    ) -> tuple[_FolderMessageIndex, FolderIndexSource]:
        """Keep disk-only headers in RAM so the list can scroll to them (#365)."""
        cached = folder_index_cache.load(account_uid, folder_name)
        if cached is None or not cached[0]:
            return existing, source
        disk_messages, disk_unread, disk_total = cached
        unioned = union_folder_index_messages(
            list(existing.messages), list(disk_messages)
        )
        if len(unioned) <= len(existing.messages):
            return existing, source
        index = _FolderMessageIndex(
            messages=sort_messages_newest_first(unioned),
            unread=max(existing.unread, disk_unread),
            total=max(existing.total, disk_total, len(unioned)),
        )
        index = self._store_folder_index(account_uid, folder_name, index)
        return index, "disk_cache"

    def _is_missing_folder_error(self, exc: GLib.Error) -> bool:
        return exc.matches(Camel.store_error_quark(), Camel.StoreError.NO_FOLDER)

    def _is_missing_message_error(self, exc: GLib.Error) -> bool:
        return exc.matches(
            Camel.folder_error_quark(), Camel.FolderError.INVALID_UID
        )

    @staticmethod
    def _is_graph_item_not_found_error(exc: BaseException) -> bool:
        """True when Graph says this RestId is gone (stale folder-index UID)."""
        if not isinstance(exc, GLib.Error):
            return False
        text = f"{exc.message or ''} {exc}"
        lowered = text.lower()
        return (
            "ErrorItemNotFound" in text
            or "not found in the store" in lowered
        )

    def _folder_search_uids_unlocked(
        self,
        folder: Camel.Folder,
        expression: str,
        uids: list[str],
        cancellable: Gio.Cancellable | None = None,
    ) -> set[str]:
        if not uids:
            return set()
        if cancellable is not None and cancellable.is_cancelled():
            return set()
        matches = folder_search_uids(
            folder,
            expression,
            uids,
            cancellable=cancellable,
        )
        return set(matches)

    @staticmethod
    def _index_message_uids(index: _FolderMessageIndex) -> list[str]:
        return [str(msg["uid"]) for msg in index.messages if msg.get("uid")]

    def _folder_index_messages(
        self,
        account_uid: str,
        folder_name: str,
    ) -> list[dict]:
        with self._lock:
            index = self._folder_indexes.get((account_uid, folder_name))
            if index is not None and index.messages:
                return list(index.messages)
        cached = folder_index_cache.load(account_uid, folder_name)
        if cached is None:
            return []
        messages, unread, total = cached
        with self._lock:
            # Seed memory so later recovery sees the same rows.
            existing = self._folder_indexes.get((account_uid, folder_name))
            if existing is None or not existing.messages:
                self._store_folder_index(
                    account_uid,
                    folder_name,
                    _FolderMessageIndex(
                        messages=list(messages),
                        unread=unread,
                        total=total,
                    ),
                )
        return list(messages)

    def _folder_index_has_uid(
        self,
        account_uid: str,
        folder_name: str,
        message_uid: str,
    ) -> bool:
        return any(
            str(msg.get("uid") or "") == message_uid
            for msg in self._folder_index_messages(account_uid, folder_name)
        )

    def _try_message_cached(
        self,
        folder: Camel.Folder,
        api_uid: str,
    ) -> Any | None:
        file_mime = self._try_message_from_cache_file(folder, api_uid)
        if file_mime is not None:
            return file_mime
        try:
            return folder.get_message_cached(api_uid, None)
        except Exception:
            log.debug("get_message_cached failed for %s", api_uid, exc_info=True)
            return None

    def _first_cached_rfc822_path(
        self,
        folder: Camel.Folder,
        api_uid: str,
    ) -> str | None:
        getter = getattr(folder, "get_filename", None)
        if callable(getter):
            try:
                filename = getter(api_uid)
            except Exception:
                log.debug("get_filename failed for %s", api_uid, exc_info=True)
                filename = None
            if isinstance(filename, str) and filename:
                found = first_nonempty_path(cached_rfc822_candidates(filename))
                if found is not None:
                    return found
        # Camel's own filename is the cache lookup. Do not probe
        # ~/.cache/evolution or MD5(uid) names (#513).
        return None

    def _construct_mime_from_rfc822_path(self, filename: str) -> Any | None:
        try:
            with open(filename, "rb") as handle:
                data = handle.read()
        except OSError:
            return None
        if not data:
            return None
        try:
            message = Camel.MimeMessage()
            stream = Gio.MemoryInputStream.new_from_bytes(GLib.Bytes.new(data))
            try:
                message.construct_from_input_stream_sync(stream, None)
            finally:
                stream.close()
            return message
        except Exception:
            log.debug(
                "Could not parse cached MIME file %s", filename, exc_info=True
            )
            return None

    def _try_message_from_cache_file(
        self,
        folder: Camel.Folder,
        api_uid: str,
    ) -> Any | None:
        """Load MIME from Camel's on-disk cache file when get_message_cached is empty."""
        path = self._first_cached_rfc822_path(folder, api_uid)
        if path is None:
            return None
        return self._construct_mime_from_rfc822_path(path)

    def _try_fetch_message_uid(
        self,
        folder: Camel.Folder,
        message_uid: str,
    ) -> Any | None:
        """Fetch MIME for ``message_uid`` without recursive recovery (#294)."""
        if camel_uid_is_binary(message_uid):
            return self._try_message_cached(folder, message_uid)
        api_uid = camel_uid_to_api(message_uid)
        cached = self._try_message_cached(folder, api_uid)
        if cached is not None:
            return cached
        try:
            mime = folder.get_message_sync(api_uid, None)
        except GLib.Error as exc:
            if not self._is_missing_message_error(exc):
                raise
            mime = None
            if self._is_graph_item_not_found_error(exc):
                return None
        if mime is not None:
            return mime
        try:
            folder.synchronize_message_sync(api_uid, None)
        except Exception as sync_exc:
            if self._is_graph_item_not_found_error(sync_exc):
                return None
            log.debug(
                "synchronize_message_sync failed for alternate UID %s",
                message_uid,
                exc_info=True,
            )
        try:
            mime = folder.get_message_sync(api_uid, None)
        except GLib.Error as retry_exc:
            if not self._is_missing_message_error(retry_exc):
                raise
            return self._try_message_cached(folder, api_uid)
        if mime is not None:
            return mime
        return self._try_message_cached(folder, api_uid)

    def _folder_index_row(
        self,
        account_uid: str,
        folder_name: str,
        message_uid: str,
    ) -> dict | None:
        for message in self._folder_index_messages(account_uid, folder_name):
            if str(message.get("uid") or "") == message_uid:
                return message
        return None

    def _remap_folder_index_uid(
        self,
        account_uid: str,
        folder_name: str,
        old_uid: str,
        new_uid: str,
    ) -> None:
        """Replace RestId ``old_uid`` with ``new_uid`` in the folder-index (#294)."""
        if not old_uid or not new_uid or old_uid == new_uid:
            return
        messages = self._folder_index_messages(account_uid, folder_name)
        by_uid: dict[str, dict] = {}
        for message in messages:
            uid = str(message.get("uid") or "")
            if uid:
                by_uid[uid] = dict(message)
        old_row = by_uid.get(old_uid)
        incoming = dict(old_row) if old_row is not None else {"uid": new_uid}
        incoming["uid"] = new_uid
        incoming.pop("moved_provisional", None)
        upsert_folder_index_by_identity(
            by_uid,
            incoming,
            prefer_uids={new_uid},
        )
        by_uid.pop(old_uid, None)
        sorted_messages = self._sorted_folder_messages(by_uid)
        key = (account_uid, folder_name)
        existing = self._folder_indexes.get(key)
        unread = existing.unread if existing is not None else 0
        total = existing.total if existing is not None else len(sorted_messages)
        if existing is not None:
            existing.messages = sorted_messages
            self._merge_correspondents_from_folder(
                account_uid, folder_name, sorted_messages
            )
        else:
            self._store_folder_index(
                account_uid,
                folder_name,
                _FolderMessageIndex(
                    messages=sorted_messages,
                    unread=unread,
                    total=total,
                ),
            )
        folder_index_cache.save(
            account_uid,
            folder_name,
            sorted_messages,
            unread,
            total,
            grow_only=is_heavy_folder_name(folder_name),
        )

    def _drop_stale_folder_index_uid(
        self,
        account_uid: str,
        folder_name: str,
        message_uid: str,
    ) -> None:
        """Remove a confirmed-dead UID from the folder-index (#294/#451)."""
        messages = self._folder_index_messages(account_uid, folder_name)
        row = next(
            (
                message
                for message in messages
                if str(message.get("uid") or "") == message_uid
            ),
            None,
        )
        key = (account_uid, folder_name)
        existing = self._folder_indexes.get(key)
        unread = existing.unread if existing is not None else 0
        total = existing.total if existing is not None else len(messages)
        if (
            row is not None
            and unread >= 0
            and not (row.get("flags") or {}).get("seen", False)
        ):
            unread = max(0, unread - 1)
        if total >= 0:
            total = max(0, total - 1)
        else:
            total = max(0, len(messages) - 1)
        self._remove_messages_from_cache(
            account_uid, folder_name, [message_uid], unread, total
        )

    def _reconcile_folder_index_after_confirmed_miss(
        self,
        folder: Camel.Folder,
        account_uid: str,
        folder_name: str,
        message_uid: str,
    ) -> list[str]:
        """After INVALID_UID, drop the miss and investigate other ghosts (#451).

        Graph/EWS summaries are often partial — only remove the confirmed UID.
        IMAP: Camel's current UID set is treated as authoritative; also drop
        identity remaps and orphan index rows Camel no longer knows.
        """
        backend = (self._backend_for_account(account_uid) or "").lower()
        if backend not in {"imap", "imapx"}:
            if self._folder_index_has_uid(account_uid, folder_name, message_uid):
                self._drop_stale_folder_index_uid(
                    account_uid, folder_name, message_uid
                )
                return [message_uid]
            return []

        camel_uids = {str(uid) for uid in folder_get_uids(folder) if uid}
        if not camel_uids:
            if self._folder_index_has_uid(account_uid, folder_name, message_uid):
                self._drop_stale_folder_index_uid(
                    account_uid, folder_name, message_uid
                )
                return [message_uid]
            return []

        messages = self._folder_index_messages(account_uid, folder_name)
        if not messages:
            return []
        by_uid: dict[str, dict] = {}
        for message in messages:
            uid = str(message.get("uid") or "")
            if not uid:
                continue
            by_uid[uid] = dict(message)

        remapped = prune_stale_folder_index_uids(by_uid, camel_uids)
        orphans = prune_orphan_folder_index_uids(by_uid, camel_uids)
        # Always ensure the confirmed miss is gone even if Camel UIDs raced.
        if message_uid in by_uid and message_uid not in camel_uids:
            by_uid.pop(message_uid, None)
            if message_uid not in remapped and message_uid not in orphans:
                orphans.append(message_uid)

        removed = remapped + orphans
        if not removed:
            return []

        sorted_messages = self._sorted_folder_messages(by_uid)
        key = (account_uid, folder_name)
        existing = self._folder_indexes.get(key)
        unread = existing.unread if existing is not None else 0
        total = existing.total if existing is not None else len(messages)
        if unread >= 0:
            for uid in removed:
                row = next(
                    (m for m in messages if str(m.get("uid") or "") == uid),
                    None,
                )
                if row is not None and not (row.get("flags") or {}).get(
                    "seen", False
                ):
                    unread = max(0, unread - 1)
        if total >= 0:
            total = max(0, total - len(removed))
        else:
            total = len(sorted_messages)

        self._store_folder_index(
            account_uid,
            folder_name,
            _FolderMessageIndex(
                messages=sorted_messages,
                unread=unread,
                total=total,
            ),
        )
        folder_index_cache.save(
            account_uid,
            folder_name,
            sorted_messages,
            unread,
            total,
            grow_only=False,
        )
        log.info(
            "Reconciled folder-index for IMAP %s/%s after confirmed miss %s "
            "(remapped=%d orphans=%d remaining=%d)",
            account_uid,
            folder_name,
            message_uid,
            len(remapped),
            len(orphans),
            len(sorted_messages),
        )
        return removed

    def _recover_stale_graph_restid(
        self,
        folder: Camel.Folder,
        account_uid: str,
        folder_name: str,
        message_uid: str,
    ) -> Any | None:
        """Fetch a live sibling / dest UID after Graph ErrorItemNotFound (#294)."""
        index_messages = self._folder_index_messages(account_uid, folder_name)
        prefer: set[str] = set()
        try:
            prefer = set(folder_get_uids(folder))
        except Exception:
            log.debug("Could not list Camel UIDs while recovering %s", message_uid)
        siblings = find_folder_index_sibling_uids(
            index_messages,
            message_uid,
            prefer_uids=prefer,
        )
        for sibling in siblings:
            mime = self._try_fetch_message_uid(folder, sibling)
            if mime is None:
                continue
            log.info(
                "Recovered message %s in %r via live RestId %s",
                message_uid,
                folder_name,
                sibling,
            )
            self._remap_folder_index_uid(
                account_uid, folder_name, message_uid, sibling
            )
            self._recovered_read_uid = sibling
            return mime

        row = self._folder_index_row(account_uid, folder_name, message_uid)
        if row is None:
            return None
        backend = self._backend_for_account(account_uid)
        try:
            dest_uids = self._find_moved_uids_in_folder_unlocked(
                folder,
                [row],
                uid_limit=None,
                backend=backend,
            )
        except Exception:
            log.debug(
                "Could not resolve destination UID for %s in %r",
                message_uid,
                folder_name,
                exc_info=True,
            )
            dest_uids = []
        for dest_uid in dest_uids:
            if not dest_uid or dest_uid == message_uid:
                continue
            mime = self._try_fetch_message_uid(folder, dest_uid)
            if mime is None:
                continue
            log.info(
                "Recovered message %s in %r as dest RestId %s",
                message_uid,
                folder_name,
                dest_uid,
            )
            self._remap_folder_index_uid(
                account_uid, folder_name, message_uid, dest_uid
            )
            self._recovered_read_uid = dest_uid
            return mime
        return None

    def _recover_online_message_mime(
        self,
        folder: Camel.Folder,
        account_uid: str,
        folder_name: str,
        message_uid: str,
        api_uid: str,
        *,
        cause: BaseException | None = None,
    ) -> Any:
        """Recover from online INVALID_UID before treating the message as vanished.

        Camel may report INVALID_UID when the folder summary is mid-refresh even
        though the body is cached or the UID is still in Camel (#265). A UID
        in this summary with no body is downloaded, or reported as not ready.
        Vanished means a refresh of this summary no longer has the UID (#513).

        Graph ``ErrorItemNotFound`` means that RestId is not in this folder
        (#294/#404). Remap to a same-identity live UID. If the row is still
        listed and dest is unresolved, keep it — do not call the message gone.
        """
        cached = self._try_message_cached(folder, api_uid)
        if cached is not None:
            log.info(
                "Recovered message %s in %r from local Camel cache after "
                "get_message_sync miss",
                message_uid,
                folder_name,
            )
            return cached

        graph_gone = bool(
            cause is not None and self._is_graph_item_not_found_error(cause)
        )
        camel_known = folder_get_message_info(folder, message_uid) is not None
        if not camel_known:
            try:
                folder.refresh_info_sync(None)
            except Exception:
                log.info(
                    "Summary refresh before vanish check failed for %s in %r",
                    message_uid,
                    folder_name,
                )
            camel_known = folder_get_message_info(folder, message_uid) is not None
            if not camel_known:
                raise MessageNotAvailableError(
                    message_uid,
                    folder_name,
                    reason=MessageUnavailableReason.VANISHED,
                ) from cause
        known = camel_known
        if known and not camel_uid_is_binary(message_uid):
            log.info(
                "Message %s still known in %r but MIME not ready; "
                "synchronizing and retrying",
                message_uid,
                folder_name,
            )
            try:
                folder.synchronize_message_sync(api_uid, None)
            except Exception as sync_exc:
                if self._is_graph_item_not_found_error(sync_exc):
                    log.info(
                        "synchronize_message_sync: Graph item not found for "
                        "%s in %r (stale folder-index UID)",
                        message_uid,
                        folder_name,
                    )
                    graph_gone = True
                    cause = sync_exc
                elif (
                    isinstance(sync_exc, GLib.Error)
                    and self._is_missing_message_error(sync_exc)
                    and not camel_known
                ):
                    log.info(
                        "UID %s in %r is not in the summary after sync",
                        message_uid,
                        folder_name,
                    )
                    raise MessageNotAvailableError(
                        message_uid,
                        folder_name,
                        reason=MessageUnavailableReason.VANISHED,
                    ) from sync_exc
                elif is_sign_in_required_error(sync_exc):
                    cached = self._try_message_cached(folder, api_uid)
                    if cached is not None:
                        self.set_account_connect_health(
                            account_uid, "needs_sign_in"
                        )
                        return cached
                    self._raise_uncached_sign_in(
                        account_uid, folder_name, message_uid, cause=sync_exc
                    )
                else:
                    log_mail_error(
                        log,
                        f"synchronize_message_sync failed for {message_uid} in {folder_name!r}",
                        sync_exc,
                    )
        elif known:
            log.info(
                "Message %s still known in %r but MIME not ready; retrying",
                message_uid,
                folder_name,
            )

        if known:
            try:
                mime = folder.get_message_sync(api_uid, None)
            except GLib.Error as retry_exc:
                if is_sign_in_required_error(retry_exc):
                    cached = self._try_message_cached(folder, api_uid)
                    if cached is not None:
                        self.set_account_connect_health(
                            account_uid, "needs_sign_in"
                        )
                        return cached
                    self._raise_uncached_sign_in(
                        account_uid, folder_name, message_uid, cause=retry_exc
                    )
                if not self._is_missing_message_error(retry_exc):
                    raise
                mime = None
                if self._is_graph_item_not_found_error(retry_exc):
                    graph_gone = True
                cause = retry_exc
            if mime is not None:
                return mime
            cached = self._try_message_cached(folder, api_uid)
            if cached is not None:
                return cached

            if graph_gone:
                recovered = self._recover_stale_graph_restid(
                    folder, account_uid, folder_name, message_uid
                )
                if recovered is not None:
                    return recovered
                log.info(
                    "Keeping listed RestId %s in %r after Graph miss "
                    "(dest not resolved; not treating as vanished)",
                    message_uid,
                    folder_name,
                )
                err = MessageNotAvailableError(
                    message_uid,
                    folder_name,
                    reason=MessageUnavailableReason.NOT_FETCHABLE_YET,
                )
                if cause is not None:
                    raise err from cause
                raise err

            # Still listed / known but Camel cannot serve MIME yet (common while
            # Archive heavy-folder refresh has folder-index rows and
            # ``camel_uids=0`` / incomplete Graph delta). Soft-fail so the row
            # stays and the user can retry — not a hard "Could not read" (#265).
            err = MessageNotAvailableError(
                message_uid,
                folder_name,
                reason=MessageUnavailableReason.NOT_FETCHABLE_YET,
            )
            if cause is not None:
                raise err from cause
            raise err

        # Not in Camel summary / folder-index: still prefer sign-in over
        # "vanished" when GOA/Graph auth is the failure (keeps the list row).
        if cause is not None and is_sign_in_required_error(cause):
            cached = self._try_message_cached(folder, api_uid)
            if cached is not None:
                self.set_account_connect_health(account_uid, "needs_sign_in")
                return cached
            self._raise_uncached_sign_in(
                account_uid, folder_name, message_uid, cause=cause
            )
        if cause is not None:
            raise MessageNotAvailableError(message_uid, folder_name) from cause
        raise MessageNotAvailableError(message_uid, folder_name)

    @staticmethod
    def _message_size_hint(folder: Camel.Folder, message_uid: str) -> int | None:
        """Server-reported size of *message_uid* from Camel's summary, if known."""
        try:
            info = folder_get_message_info(folder, message_uid)
            size = info.get_size() if info is not None else None
        except Exception:
            return None
        if isinstance(size, int) and size > 0:
            return size
        return None

    def _get_message_sync_with_timeout(
        self,
        folder: Camel.Folder,
        api_uid: str,
        *,
        account_uid: str = "",
        message_uid: str | None = None,
        folder_name: str | None = None,
        size_bytes: int | None = None,
    ) -> Any:
        """``get_message_sync`` bounded by a limit that scales with the size.

        Camel fetches a body in one piece and drops a fetch that is cancelled
        part-way, so a fixed 30 s cap made a ~34 MB message impossible to
        read: every attempt restarted from zero (#537). The limit is
        ``fetch_timeout_seconds(size_bytes)``.

        The read registers as the helper's ``read`` op: a newer read cancels
        it (the UI discards that stale result), an automatic folder load does
        not.
        """
        limit = fetch_timeout_seconds(
            size_bytes, base_seconds=float(_MESSAGE_READ_TIMEOUT_SECONDS)
        )
        cancellable = Gio.Cancellable()
        timed_out = threading.Event()

        def _expire() -> None:
            timed_out.set()
            cancellable.cancel()

        timer = threading.Timer(limit, _expire)
        timer.daemon = True
        timer.start()
        self._register_helper_op_cancellable(cancellable, HELPER_OP_READ)
        # Callers reach here only after the local-copy check missed, so this
        # is a real server download; let the reader say so (#537).
        self._emit_message_download(
            account_uid, folder_name, message_uid, size_bytes
        )
        try:
            return folder.get_message_sync(api_uid, cancellable)
        except GLib.Error as exc:
            if exc.matches(Gio.io_error_quark(), Gio.IOErrorEnum.CANCELLED):
                cached = self._try_message_cached(folder, api_uid)
                if cached is not None:
                    return cached
                uid = message_uid if message_uid is not None else api_uid
                if timed_out.is_set():
                    log.warning(
                        "Message %s not delivered within %.0fs (size=%s)",
                        api_uid,
                        limit,
                        format_size(size_bytes) or "unknown",
                    )
                    raise MessageNotAvailableError(
                        uid,
                        folder_name,
                        reason=MessageUnavailableReason.READ_TIMEOUT,
                        size_bytes=size_bytes,
                    ) from exc
                # Cancelled by a newer read that took over the helper.
                raise MessageNotAvailableError(
                    uid,
                    folder_name,
                    reason=MessageUnavailableReason.SUPERSEDED,
                    size_bytes=size_bytes,
                ) from exc
            raise
        finally:
            timer.cancel()
            self._clear_helper_op_cancellable(cancellable)

    def _raise_uncached_sign_in(
        self,
        account_uid: str,
        folder_name: str,
        message_uid: str,
        *,
        cause: BaseException | None = None,
    ) -> NoReturn:
        self.set_account_connect_health(account_uid, "needs_sign_in")
        error = MessageNotAvailableError(
            message_uid,
            folder_name,
            reason=MessageUnavailableReason.NOT_CACHED_SIGN_IN,
        )
        if cause is not None:
            raise error from cause
        raise error

    def _raise_local_message_unavailable(
        self,
        account_uid: str,
        folder_name: str,
        message_uid: str,
        *,
        offline: bool,
        cause: BaseException | None = None,
    ) -> NoReturn:
        if offline:
            error = MessageNotAvailableError(
                message_uid,
                folder_name,
                reason=MessageUnavailableReason.NOT_CACHED_OFFLINE,
            )
            if cause is not None:
                raise error from cause
            raise error
        self._raise_uncached_sign_in(
            account_uid, folder_name, message_uid, cause=cause
        )

    def _get_message_mime_from_local_store(
        self,
        folder: Camel.Folder,
        account_uid: str,
        folder_name: str,
        message_uid: str,
        api_uid: str,
        *,
        offline: bool,
    ) -> Any:
        """Read MIME without Graph: RFC822 / get_message_cached only (#432).

        Camel M365 ``get_message_sync`` calls ``ensure_connected`` before the
        data cache. Taking the store offline then calling it fails with
        "must be working online" and a failed Graph write can leave a 0-byte
        cache stub. Never call it (or synchronize_message_sync) here.
        """
        mime = self._try_message_cached(folder, api_uid)
        if mime is not None:
            return mime
        self._raise_local_message_unavailable(
            account_uid, folder_name, message_uid, offline=offline
        )

    def _get_message_mime_sync(
        self,
        folder: Camel.Folder,
        account_uid: str,
        folder_name: str,
        message_uid: str,
        *,
        allow_network: bool = True,
    ) -> Any:
        offline = not self._network_available or not get_account_user_online(
            account_uid
        )
        mime = None
        self._recovered_read_uid = None
        api_uid = camel_uid_to_api(message_uid)
        if not allow_network:
            return self._get_message_mime_from_local_store(
                folder,
                account_uid,
                folder_name,
                message_uid,
                api_uid,
                offline=offline,
            )
        # Nonempty on-disk MIME wins for first paint; do not wait on Graph (#482).
        cached = self._try_message_cached(folder, api_uid)
        if cached is not None:
            return cached
        try:
            mime = self._get_message_sync_with_timeout(
                folder,
                api_uid,
                account_uid=account_uid,
                message_uid=message_uid,
                folder_name=folder_name,
                size_bytes=self._message_size_hint(folder, message_uid),
            )
        except TimeoutError:
            # A slow body read is not a dead sign-in (#519).
            mime = self._try_message_cached(folder, api_uid)
            if mime is not None:
                return mime
            raise
        except GLib.Error as exc:
            if self._is_missing_message_error(exc):
                if offline:
                    mime = self._try_message_cached(folder, api_uid)
                    if mime is not None:
                        return mime
                    raise MessageNotAvailableError(
                        message_uid,
                        folder_name,
                        reason=MessageUnavailableReason.NOT_CACHED_OFFLINE,
                    ) from exc
                return self._recover_online_message_mime(
                    folder,
                    account_uid,
                    folder_name,
                    message_uid,
                    api_uid,
                    cause=exc,
                )
            if is_sign_in_required_error(exc):
                self.set_account_connect_health(account_uid, "needs_sign_in")
                mime = self._try_message_cached(folder, api_uid)
                if mime is not None:
                    return mime
                self._raise_uncached_sign_in(
                    account_uid, folder_name, message_uid, cause=exc
                )
            raise
        if mime is None:
            if offline:
                mime = self._try_message_cached(folder, api_uid)
                if mime is not None:
                    return mime
                raise MessageNotAvailableError(
                    message_uid,
                    folder_name,
                    reason=MessageUnavailableReason.NOT_CACHED_OFFLINE,
                )
            return self._recover_online_message_mime(
                folder,
                account_uid,
                folder_name,
                message_uid,
                api_uid,
            )
        return mime

    def _sorted_folder_messages(
        self,
        by_uid: dict[str, dict],
    ) -> list[dict]:
        """Newest-first list from the identity-keyed ``by_uid`` map (#267)."""
        return sort_messages_newest_first(list(by_uid.values()))

    def _try_get_folder_sync_unlocked(
        self,
        store: Camel.Store,
        folder_name: str,
        cancellable: Gio.Cancellable | None = None,
    ) -> Camel.Folder | None:
        try:
            return store.get_folder_sync(folder_name, 0, cancellable)
        except GLib.Error as exc:
            if self._is_missing_folder_error(exc):
                log.debug(
                    "Skipping unavailable folder %r",
                    folder_name,
                )
                return None
            raise

    def _get_named_folder_unlocked(
        self,
        store: Camel.Store,
        folder_name: str,
        cancellable: Gio.Cancellable | None = None,
    ) -> Camel.Folder | None:
        """Open ``folder_name``, trying Inbox/INBOX aliases when the summary is empty."""
        names = _inbox_folder_name_aliases(folder_name)
        chosen: Camel.Folder | None = None
        chosen_count = -1
        for name in names:
            folder = self._try_get_folder_sync_unlocked(store, name, cancellable)
            if folder is None:
                continue
            try:
                count = int(folder.get_message_count())
            except Exception:
                count = 0
            if chosen is None or count > chosen_count:
                chosen = folder
                chosen_count = count
                if count > 0 and name == folder_name:
                    return folder
        return chosen

    def _open_folder_unlocked(
        self,
        account_uid: str,
        folder_name: str,
        *,
        cancellable: Gio.Cancellable | None = None,
        allow_online: bool = True,
    ) -> Camel.Folder | None:
        try:
            store = self._get_store_unlocked(
                account_uid, cancellable=cancellable, allow_online=allow_online
            )
        except Exception as exc:
            if not (allow_online and is_sign_in_required_error(exc)):
                raise
            store = self._get_store_unlocked(
                account_uid, cancellable=cancellable, allow_online=False
            )
        try:
            folder = self._get_named_folder_unlocked(
                store, folder_name, cancellable
            )
        except GLib.Error as exc:
            if not (allow_online and is_sign_in_required_error(exc)):
                raise
            self.set_account_connect_health(account_uid, "needs_sign_in")
            store = self._get_store_unlocked(
                account_uid, cancellable=cancellable, allow_online=False
            )
            folder = self._get_named_folder_unlocked(
                store, folder_name, cancellable
            )
        if folder is not None:
            with self._open_folders_lock:
                self._open_folders[(account_uid, folder_name)] = (store, folder)
        return folder

    def _local_summary_has_new_uids(
        self, account_uid: str, folder_name: str, index: _FolderMessageIndex
    ) -> bool:
        """True when an already open IMAP folder's summary holds unlisted UIDs.

        Only folders this process has open: no folder is opened and the server
        is not asked. IMAP UIDs are stable, so a UID the index lacks is new.
        """
        backend = str(self._backend_for_account(account_uid) or "").lower()
        if backend not in {"imap", "imapx"}:
            return False
        folder = self._registered_open_folder(account_uid, folder_name)
        if folder is None:
            return False
        try:
            summary_uids = {str(uid) for uid in folder_get_uids(folder) if uid}
        except Exception:
            log.debug("Could not read the local summary of %s", folder_name, exc_info=True)
            return False
        listed = {str(m.get("uid") or "") for m in index.messages}
        pending = self._pending_local_removals.get((account_uid, folder_name), set())
        unlisted = summary_uids - listed - set(pending)
        # A UID the index builder skips (no or bad message info) would look
        # new on every re-read; rebuild once per new set, not every 5 s.
        key = (account_uid, folder_name)
        if not unlisted or unlisted <= self._summary_uids_rebuilt_for.get(key, set()):
            return False
        self._summary_uids_rebuilt_for[key] = unlisted
        return True

    def _registered_open_folder(
        self, account_uid: str, folder_name: str
    ) -> Camel.Folder | None:
        """A folder opened earlier by this process, if its store is still current."""
        with self._open_folders_lock:
            entry = self._open_folders.get((account_uid, folder_name))
        if entry is None:
            return None
        store, folder = entry
        if self._stores.get(account_uid) is not store:
            with self._open_folders_lock:
                if self._open_folders.get((account_uid, folder_name)) is entry:
                    del self._open_folders[(account_uid, folder_name)]
            return None
        return folder

    def _open_folder_for_message_read_unlocked(
        self,
        account_uid: str,
        folder_name: str,
        message_uid: str,
        *,
        allow_online: bool,
    ) -> Camel.Folder:
        """Open a folder for reading, retrying local-only before sign-in (#432)."""
        folder = None
        open_error: BaseException | None = None
        try:
            folder = self._open_folder_unlocked(
                account_uid, folder_name, allow_online=allow_online
            )
        except Exception as extra:
            open_error = extra
        if folder is None:
            try:
                folder = self._open_folder_unlocked(
                    account_uid, folder_name, allow_online=False
                )
            except Exception as retry_exc:
                open_error = retry_exc
        if folder is None:
            blocked = open_error is not None and (
                is_sign_in_required_error(open_error)
                or is_network_unavailable_error(open_error)
            )
            if not allow_online or blocked:
                self._raise_local_message_unavailable(
                    account_uid,
                    folder_name,
                    message_uid,
                    offline=not self._network_available,
                    cause=open_error,
                )
            if open_error is not None:
                raise open_error
            raise ValueError(f"Folder not found: {folder_name}")
        return folder

    def _try_get_folder_for_search_unlocked(
        self, account_uid: str, folder_name: str
    ) -> Camel.Folder | None:
        """Open a folder only when its store is already connected (no connect_sync)."""
        with self._lock:
            store = self._stores.get(account_uid)
        if store is None:
            search_trace(
                "search_folder_skip",
                account=account_uid,
                folder=folder_name,
                reason="store_not_open",
            )
            return None
        if (
            store.get_connection_status()
            != Camel.ServiceConnectionStatus.CONNECTED
        ):
            search_trace(
                "search_folder_skip",
                account=account_uid,
                folder=folder_name,
                reason="store_not_connected",
            )
            return None
        try:
            return store.get_folder_sync(folder_name, 0, None)
        except GLib.Error as exc:
            if self._is_missing_folder_error(exc):
                return None
            raise

    def _require_folder_unlocked(
        self, account_uid: str, folder_name: str
    ) -> Camel.Folder:
        folder = self._open_folder_unlocked(
            account_uid,
            folder_name,
            allow_online=self._allow_online_store_unlocked(account_uid),
        )
        if folder is None:
            raise ValueError(f"Folder not found: {folder_name}")
        from post.preferences import effective_offline_body_sync

        apply_offline_sync_to_folder(folder, effective_offline_body_sync(account_uid))
        return folder

    def _build_folder_index_unlocked(
        self, account_uid: str, folder_name: str, *, sync: bool = True
    ) -> _FolderMessageIndex:
        folder = self._open_folder_unlocked(account_uid, folder_name)
        if folder is None:
            return _FolderMessageIndex(messages=[], unread=0, total=0)

        try:
            uids_before: set[str] | None = None
            refresh_ok = False
            if sync:
                cancellable = Gio.Cancellable()
                self._register_folder_refresh_cancellable(cancellable)
                # A server refresh may run long (a first Microsoft 365 sync of a
                # few thousand messages takes several ~90 s passes). Stop it here,
                # well inside the helper call limit: a killed helper loses the
                # pass, so the folder never caught up (#622).
                deadline_hit = threading.Event()

                def _deadline() -> None:
                    deadline_hit.set()
                    cancellable.cancel()

                deadline = threading.Timer(_SERVER_REFRESH_LIMIT_SECONDS, _deadline)
                deadline.daemon = True
                deadline.start()
                try:
                    if cancellable.is_cancelled():
                        raise GLib.Error.new_literal(
                            Gio.io_error_quark(),
                            "Operation was cancelled",
                            Gio.IOErrorEnum.CANCELLED,
                        )
                    uids_before = set(folder_get_uids(folder))
                    folder.refresh_info_sync(cancellable)
                    refresh_ok = True
                    self._note_folder_refreshed(account_uid, folder_name)
                except GLib.Error as refresh_exc:
                    cancelled = refresh_exc.matches(
                        Gio.io_error_quark(), Gio.IOErrorEnum.CANCELLED
                    )
                    if (cancelled and deadline_hit.is_set()) or (
                        not cancelled and is_timeout_error(refresh_exc)
                    ):
                        # Show what the local summary has; the next refresh
                        # (open-folder poll, background refresh) goes on (#622).
                        log.warning(
                            "refresh_info of %s/%s did not finish (%s); "
                            "using the local Camel summary",
                            account_uid,
                            folder_name,
                            "time limit" if cancelled else refresh_exc.message,
                        )
                    elif cancelled:
                        raise
                    elif is_sign_in_required_error(refresh_exc):
                        self.set_account_connect_health(
                            account_uid, "needs_sign_in"
                        )
                        log.warning(
                            "refresh_info failed for %s/%s (sign-in required); "
                            "using local Camel summary",
                            account_uid,
                            folder_name,
                        )
                    else:
                        raise
                finally:
                    deadline.cancel()
                    self._unregister_folder_refresh_cancellable(cancellable)
            unread = folder_get_unread_count(folder)
            total = folder.get_message_count()

            uids = folder_get_uids(folder)
            if refresh_ok and uids_before is not None:
                added = [uid for uid in uids if uid not in uids_before]
                if added:
                    self.schedule_arrival_body_prefetch(
                        account_uid,
                        folder_name,
                        added,
                        sort_dates=sort_dates_for_uids(folder, added),
                    )
            if not uids:
                return _FolderMessageIndex(
                    messages=[],
                    unread=unread,
                    total=total,
                    confirmed_empty=refresh_ok and total == 0,
                    refreshed=refresh_ok or not sync,
                )

            messages: list[dict] = []
            backend = self._backend_for_account(account_uid)
            for uid in uids:
                info = folder_get_message_info(folder, uid)
                if info is None:
                    continue
                try:
                    messages.append(
                        message_info_to_dict(info, uid=uid, backend=backend)
                    )
                except (OSError, OverflowError, ValueError):
                    log.debug(
                        "Skipping message %r in %r due to invalid metadata",
                        uid,
                        folder_name,
                        exc_info=True,
                    )

            return _FolderMessageIndex(
                messages=sort_messages_newest_first(messages),
                unread=unread,
                total=total,
                refreshed=refresh_ok or not sync,
            )
        except GLib.Error as exc:
            if exc.matches(Gio.io_error_quark(), Gio.IOErrorEnum.CANCELLED):
                raise
            if self._is_missing_folder_error(exc):
                log.debug(
                    "Skipping unavailable folder %r for account %s",
                    folder_name,
                    account_uid,
                )
                return _FolderMessageIndex(messages=[], unread=0, total=0)
            raise

    def continue_heavy_folder_index(
        self,
        account_uid: str,
        folder_name: str,
        *,
        cursor: dict[str, Any] | None = None,
        allow_refresh: bool = True,
        on_progress: Callable[[HeavyFolderIndexProgress], None] | None = None,
    ) -> HeavyFolderIndexProgress:
        """Advance one preemptible slice of a heavy-folder header index (#208).

        ``allow_refresh=False`` skips ``refresh_info_sync`` and only materializes
        headers already present in the local Camel summary (used when a prior
        refresh timed out, or from callers that must not pin mail I/O).

        ``on_progress`` is invoked from the mail I/O thread when headers grow
        mid-``refresh_info`` (Evolution adds summary rows as Graph delta pages
        arrive; Post mirrors that so the UI is not frozen for minutes).

        The UI receives a page of the Camel summary, not the folder-index (#513).
        """
        if camel_helpers_enabled():
            raw = self._camel_helper_call(
                "continue_heavy_folder_index",
                account_uid,
                [account_uid, folder_name],
                {"cursor": cursor, "allow_refresh": allow_refresh},
                timeout=_HEAVY_FOLDER_INDEX_IPC_TIMEOUT,
            )
            progress = _heavy_progress_from_helper(raw)
            if on_progress is not None:
                on_progress(progress)
            return progress
        def advance() -> HeavyFolderIndexProgress:
            progress = self._continue_heavy_folder_index_unlocked(
                account_uid,
                folder_name,
                cursor=cursor,
                allow_refresh=allow_refresh,
                on_progress=on_progress,
            )
            session = self._heavy_index_sessions.get((account_uid, folder_name), {})
            progress.warning = session.pop("uid_search_warning", "")
            return progress

        return run_on_mail_thread(advance)

    def _heavy_folder_imap_extra_uids(
        self,
        folder: Any,
        account_uid: str,
        folder_name: str,
        by_uid: dict[str, dict],
        *,
        known_total: int,
        session: dict[str, Any],
        already_tried: bool,
    ) -> list[str]:
        """IMAP UID SEARCH for headers Camel has not summarized yet (#365).

        Microsoft 365 / EWS keep using Graph ``refresh_info``. One attempt per
        folder-open session. Returns only UIDs missing from the grow-only index.
        """
        if already_tried or session.get("did_server_uid_search"):
            return []
        backend = (self._backend_for_account(account_uid) or "").lower()
        if backend not in {"imap", "imapx"}:
            return []
        camel_n = len(folder_get_uids(folder))
        cached = folder_status_cache.load(account_uid, folder_name)
        status_total = cached[1] if cached is not None else known_total
        # Skip SEARCH only when a *trusted* STATUS says we have caught up.
        # After ghost STATUS/index clear, known_total collapses to the few
        # Camel UIDs (Archive stuck at 4) and the old gate skipped SEARCH
        # forever even though server UIDs go to ~19k (#441).
        if folder_status_cache.status_total_is_trusted(
            folder_name, status_total
        ):
            if (
                not _heavy_folder_camel_behind_server(camel_n, status_total)
                and folder_status_cache.index_caught_up(
                    len(by_uid), status_total, folder_name
                )
            ):
                return []
            if camel_n >= status_total and len(by_uid) >= status_total:
                return []
        try:
            session["did_server_uid_search"] = True
            found = folder_search_all_uids(
                folder,
                "(match-all #t)",
            )
        except Exception as exc:
            session["did_server_uid_search"] = True
            cancelled = isinstance(exc, GLib.Error) and exc.matches(
                Gio.io_error_quark(), Gio.IOErrorEnum.CANCELLED
            )
            if cancelled or is_network_unavailable_error(exc):
                return []
            # Keep cached rows and normal refresh fallback, but let the UI
            # distinguish failed discovery from finding no additional UIDs.
            session["uid_search_warning"] = "Folder refresh incomplete"
            log.warning(
                "Heavy-folder UID search failed for %s/%s: %s",
                account_uid,
                folder_name,
                exc,
            )
            log.debug("Heavy-folder UID search failure detail", exc_info=True)
            return []
        found_n = len([uid for uid in found if uid])
        # Lock in server size from SEARCH when STATUS was wiped (#441).
        min_trusted = getattr(
            folder_status_cache, "MIN_TRUSTED_STATUS_TOTAL", 1000
        )
        if isinstance(min_trusted, int) and found_n >= min_trusted:
            folder_status_cache.observe(
                account_uid,
                folder_name,
                -1,
                found_n,
                trusted=True,
                local_indexed=len(by_uid),
            )
        extra = [
            str(uid)
            for uid in found
            if uid and str(uid) not in by_uid
        ]
        return extra

    def _continue_heavy_folder_index_unlocked(
        self,
        account_uid: str,
        folder_name: str,
        *,
        cursor: dict[str, Any] | None = None,
        allow_refresh: bool = True,
        on_progress: Callable[[HeavyFolderIndexProgress], None] | None = None,
    ) -> HeavyFolderIndexProgress:
        state = dict(cursor or {})
        key = (account_uid, folder_name)
        backend = self._backend_for_account(account_uid)
        # Correlation id for request → arrive → index → list (#208 debug).
        active_pipeline_id = str(state.get("pipeline_id") or "") or None
        log.debug(
            "Heavy-folder slice start %s/%s allow_refresh=%s cursor_keys=%s "
            "pending_server_refresh=%s refresh_done=%s uid_offset=%s "
            "uid_pending=%s pipeline_id=%s",
            account_uid,
            folder_name,
            allow_refresh,
            sorted(state.keys()),
            state.get("pending_server_refresh"),
            state.get("refresh_done"),
            state.get("uid_offset"),
            len(state["uids"]) if isinstance(state.get("uids"), list) else None,
            active_pipeline_id,
        )

        def _cursor_with_pipeline(payload: dict[str, Any]) -> dict[str, Any]:
            if not active_pipeline_id:
                return payload
            out = dict(payload)
            out.setdefault("pipeline_id", active_pipeline_id)
            return out

        folder = self._open_folder_unlocked(account_uid, folder_name)
        if folder is None:
            log.warning(
                "Heavy-folder slice abort %s/%s: folder not open",
                account_uid,
                folder_name,
            )
            return HeavyFolderIndexProgress(
                messages=[], unread=0, total=0, done=True, cursor={}
            )

        existing_disk = folder_index_cache.load(account_uid, folder_name)
        with self._lock:
            memory = self._folder_indexes.get(key)

        memory_messages = list(memory.messages) if memory is not None else []
        disk_messages = (
            list(existing_disk[0]) if existing_disk is not None else []
        )
        if memory is not None and existing_disk is not None:
            known_messages = union_folder_index_messages(
                memory_messages, disk_messages
            )
            unread = max(memory.unread, existing_disk[1])
            total = max(memory.total, existing_disk[2], len(known_messages))
        elif memory is not None:
            known_messages = memory_messages
            unread = memory.unread
            total = memory.total
        elif existing_disk is not None:
            known_messages, unread, total = existing_disk
            known_messages = list(known_messages)
        else:
            known_messages = []
            unread = 0
            total = 0

        # Prefer sidebar STATUS totals when larger than a partial local summary.
        status = self._cached_folder_stats_unlocked(account_uid, folder_name)
        if status is not None:
            status_unread, status_total = status
            if status_total > total:
                total = status_total
                if status_unread >= 0:
                    unread = status_unread

        known_unread = unread
        known_total = total

        # Collapse already-duplicated disk/memory rows on open (#267).
        # Keep by_identity for O(1) upserts — scanning by_uid is O(n²) on Archive.
        prefer_uids = set(folder_get_uids(folder))
        by_uid: dict[str, dict] = {}
        by_identity: dict[str, str] = {}
        uid_remaps: dict[str, str] = {}
        for msg in known_messages:
            if msg.get("uid"):
                _upsert_message_into_folder_index(
                    by_uid,
                    msg,
                    prefer_uids=prefer_uids,
                    uid_remaps=uid_remaps,
                    by_identity=by_identity,
                )
        if uid_remaps:
            known_messages = self._sorted_folder_messages(by_uid)

        refresh_done = bool(state.get("refresh_done"))
        refresh_attempts = int(state.get("refresh_attempts") or 0)
        refresh_stalls = int(state.get("refresh_stalls") or 0)
        prev_uid_count = int(state.get("uid_count_after_refresh") or 0)
        prev_indexed = int(state.get("indexed_after_refresh") or 0)
        status_seeded = bool(state.get("status_seeded"))
        did_prepare = bool(state.get("did_prepare_content_refresh"))
        did_server_uid_search = bool(state.get("did_server_uid_search"))
        session = self._heavy_index_session(account_uid, folder_name)
        status_seeded = status_seeded or bool(session.get("status_seeded"))
        did_prepare = did_prepare or bool(
            session.get("did_prepare_content_refresh")
        )
        did_server_uid_search = did_server_uid_search or bool(
            session.get("did_server_uid_search")
        )
        if state.get("incomplete_delta_abandoned") or session.get(
            "incomplete_delta_abandoned"
        ):
            session["incomplete_delta_abandoned"] = True
            session["force_prepare_incomplete_delta"] = False
        uids: list[str] | None = state.get("uids")
        if uids is not None and not isinstance(uids, list):
            uids = None
        uid_offset = int(state.get("uid_offset") or 0)
        pending_server_refresh = bool(state.get("pending_server_refresh"))
        # Offline / explicit skip: local Camel summary only (no Graph refresh).
        local_only = (not allow_refresh) or bool(state.get("refresh_skipped"))

        # IMAP: first open with empty/tiny Camel and no trusted STATUS used to
        # finish in one slice (attempts=0) without refresh_info — so a Hoststar
        # Archive restore never appeared in Post (#441). Force one server
        # refresh so FolderInfo can seed STATUS and Camel can rebuild.
        if (
            not pending_server_refresh
            and not local_only
            and allow_refresh
            and not refresh_done
            and is_heavy_folder_name(folder_name)
            and (backend or "").lower() in {"imap", "imapx"}
            and not session.get("imap_status_refresh_forced")
        ):
            cached_st = folder_status_cache.load(account_uid, folder_name)
            seed_total = cached_st[1] if cached_st is not None else -1
            camel_n = len(folder_get_uids(folder))
            if camel_n == 0 or not folder_status_cache.status_total_is_trusted(
                folder_name, seed_total
            ):
                session["imap_status_refresh_forced"] = True
                pending_server_refresh = True
                log.info(
                    "Heavy-folder IMAP forcing refresh_info %s/%s "
                    "camel_uids=%d status_total=%d",
                    account_uid,
                    folder_name,
                    camel_n,
                    seed_total,
                )

        # Microsoft 365: an empty summary with no trusted STATUS finished here
        # without ever asking the server, and the Graph STATUS seed below runs
        # only for a pending refresh (#587). The folder stays owed one refresh
        # until a refresh completes, so a cancelled one runs again.
        first_refresh_owed = (
            allow_refresh
            and not local_only
            and is_heavy_folder_name(folder_name)
            and (backend or "").lower() == "microsoft365"
            and not session.get("server_refresh_completed")
            and not folder_get_uids(folder)
        )
        if first_refresh_owed and not pending_server_refresh and not refresh_done:
            pending_server_refresh = True
            log.info(
                "Heavy-folder first refresh_info for empty %s/%s",
                account_uid,
                folder_name,
            )

        # Seed STATUS from Microsoft Graph totalItemCount (real ~28k), not Camel
        # summary (~1.3k). Scrub any poisoned high-water that only echoes the
        # local index. Deferred until the refresh phase so local UID indexing
        # can update the list first.
        if (
            allow_refresh
            and not local_only
            and not status_seeded
            and pending_server_refresh
            and is_heavy_folder_name(folder_name)
        ):
            status_seeded = True
            session["status_seeded"] = True
            folder_status_cache.scrub_if_summary_echo(
                account_uid, folder_name, len(known_messages)
            )
            self._seed_heavy_folder_status_from_graph_unlocked(
                account_uid, folder_name, local_indexed=len(known_messages)
            )
            if folder_status_cache.load(account_uid, folder_name) is None:
                try:
                    self._get_account_folder_stats_unlocked(account_uid)
                except Exception:
                    log.debug(
                        "Heavy-folder STATUS seed failed for %s/%s",
                        account_uid,
                        folder_name,
                        exc_info=True,
                    )
                seeded = folder_status_cache.load(account_uid, folder_name)
                if seeded is not None:
                    log.info(
                        "Heavy-folder IMAP STATUS seeded from FolderInfo "
                        "%s/%s unread=%d total=%d",
                        account_uid,
                        folder_name,
                        seeded[0],
                        seeded[1],
                    )
            status = self._cached_folder_stats_unlocked(account_uid, folder_name)
            if status is not None:
                status_unread, status_total = status
                if status_total > total:
                    total = status_total
                    if status_unread >= 0:
                        unread = status_unread
                known_total = total
                known_unread = unread

        if not refresh_done:
            if local_only:
                all_uids = folder_get_uids(folder)
                uids = [u for u in all_uids if str(u) not in by_uid]
                uid_offset = 0
                refresh_done = True
            elif get_mail_io_thread().has_interactive_work_pending():
                # Yield without claiming refresh_done — retry next slice (#208).
                log.debug(
                    "Heavy-folder yield for interactive %s/%s indexed=%d",
                    account_uid,
                    folder_name,
                    len(by_uid),
                )
                return HeavyFolderIndexProgress(
                    messages=known_messages,
                    unread=known_unread,
                    total=known_total,
                    done=False,
                    cursor=_cursor_with_pipeline(
                        {
                            "refresh_done": False,
                            "pending_server_refresh": pending_server_refresh,
                            "refresh_attempts": refresh_attempts,
                            "refresh_stalls": refresh_stalls,
                            "uid_count_after_refresh": prev_uid_count,
                            "indexed_after_refresh": prev_indexed,
                            "status_seeded": status_seeded,
                            "did_prepare_content_refresh": did_prepare,
                            "did_server_uid_search": did_server_uid_search,
                            "uids": uids,
                            "uid_offset": uid_offset,
                            "yield_for_interactive": True,
                        }
                    ),
                    uid_remaps=dict(uid_remaps),
                )
            elif not pending_server_refresh:
                # Phase 1: index any local UIDs not already in the grow-only index.
                if uids is None:
                    all_uids = folder_get_uids(folder)
                    uids = [u for u in all_uids if str(u) not in by_uid]
                    uid_offset = 0
            else:
                # Phase 2: pull one or more Graph pages, materialize only NEW UIDs.
                # Re-scanning the whole folder after every +25 page was O(n²) (#208).
                slice_deadline = (
                    time.monotonic() + _HEAVY_FOLDER_REFRESH_SLICE_BUDGET_SECONDS
                )
                pages = 0
                camel_uid_count = prev_uid_count
                while pages < _HEAVY_FOLDER_REFRESH_PAGES_PER_SLICE:
                    if get_mail_io_thread().has_interactive_work_pending():
                        log.debug(
                            "Heavy-folder page loop yield for interactive "
                            "%s/%s pages=%d indexed=%d",
                            account_uid,
                            folder_name,
                            pages,
                            len(by_uid),
                        )
                        break
                    if pages > 0 and time.monotonic() >= slice_deadline:
                        log.debug(
                            "Heavy-folder page loop slice budget exhausted "
                            "%s/%s pages=%d indexed=%d",
                            account_uid,
                            folder_name,
                            pages,
                            len(by_uid),
                        )
                        break
                    cancellable = Gio.Cancellable()
                    self._register_heavy_index_refresh_cancellable(cancellable)
                    started = time.monotonic()
                    refresh_error: BaseException | None = None
                    page_grew = False
                    try:
                        if cancellable.is_cancelled():
                            raise GLib.Error.new_literal(
                                Gio.io_error_quark(),
                                "Operation was cancelled",
                                Gio.IOErrorEnum.CANCELLED,
                            )
                        # Full re-check when forced after an incomplete delta, or
                        # at most once per open while the local index is still
                        # small — prepare_content_refresh resets M365 sync state
                        # and undoes header progress (#208).
                        # Use max(memory, disk): Folder::changed used to wipe
                        # memory while disk still held the progressive index.
                        disk_indexed = (
                            len(existing_disk[0])
                            if existing_disk is not None
                            else 0
                        )
                        indexed_for_prepare = max(len(by_uid), disk_indexed)
                        force_prepare = bool(
                            (
                                state.get("force_prepare_incomplete_delta")
                                or session.get("force_prepare_incomplete_delta")
                            )
                            and not session.get("incomplete_delta_abandoned")
                        )
                        backend_l = (backend or "").lower()
                        is_imap = backend_l in {"imap", "imapx"}
                        # Stall-triggered prepare was meant for small M365
                        # indexes. On IMAP it re-runs every 2 empty refreshes
                        # (even after did_prepare), wiping the few UIDs that
                        # arrived and resetting stalls — Archive stuck at ~4
                        # forever (#441). IMAP rebuilds via refresh_info only
                        # (plus one wipe-recovery prepare); never thrash-prepare.
                        stall_prepare = (
                            not is_imap
                            and not force_prepare
                            and not did_prepare
                            and refresh_stalls >= 2
                            and indexed_for_prepare
                            < _HEAVY_FOLDER_PREPARE_MIN_INDEXED
                        )
                        initial_prepare = (
                            not is_imap
                            and not did_prepare
                            and pages == 0
                            and indexed_for_prepare
                            < _HEAVY_FOLDER_PREPARE_MIN_INDEXED
                        )
                        should_prepare = (
                            force_prepare or initial_prepare or stall_prepare
                        )
                        if should_prepare:
                            prepare = getattr(
                                folder, "prepare_content_refresh", None
                            )
                            if callable(prepare):
                                log.info(
                                    "Heavy-folder prepare_content_refresh for "
                                    "%s/%s (attempt=%d stalls=%d page=%d "
                                    "indexed=%d disk=%d force_incomplete=%s)",
                                    account_uid,
                                    folder_name,
                                    refresh_attempts + 1,
                                    refresh_stalls,
                                    pages,
                                    len(by_uid),
                                    disk_indexed,
                                    force_prepare,
                                )
                                prepare()
                                did_prepare = True
                                session["did_prepare_content_refresh"] = True
                                session["force_prepare_incomplete_delta"] = False
                                refresh_stalls = 0
                        elif pages == 0 and not did_prepare:
                            # Mark prepared-skipped so retries do not keep
                            # trying a destructive full re-check.
                            did_prepare = True
                            session["did_prepare_content_refresh"] = True
                            log.info(
                                "Heavy-folder skip prepare_content_refresh for "
                                "%s/%s (indexed=%d disk=%d) — continue delta "
                                "sync",
                                account_uid,
                                folder_name,
                                len(by_uid),
                                disk_indexed,
                            )
                        done_event = threading.Event()
                        finish_error: list[BaseException] = []

                        def _on_refresh_ready(
                            _obj: object | None,
                            result: Gio.AsyncResult,
                            _data: object | None = None,
                        ) -> None:
                            try:
                                folder.refresh_info_finish(result)
                            except BaseException as exc:  # noqa: BLE001
                                finish_error.append(exc)
                            finally:
                                done_event.set()

                        pipeline_id = _next_heavy_pipeline_id()
                        active_pipeline_id = pipeline_id
                        camel_uids_before = len(folder_get_uids(folder))
                        indexed_before = len(by_uid)
                        _log_heavy_pipeline(
                            "request",
                            account_uid,
                            folder_name,
                            pipeline_id=pipeline_id,
                            level=logging.INFO,
                            action="refresh_info",
                            attempt=refresh_attempts + 1,
                            page=pages,
                            indexed=indexed_before,
                            camel_uids=camel_uids_before,
                            did_prepare=did_prepare,
                            stalls=refresh_stalls,
                        )
                        log.debug(
                            "Heavy-folder refresh_info start %s/%s "
                            "id=%s attempt=%d page=%d indexed=%d "
                            "did_prepare=%s stalls=%d (no soft timeout; "
                            "cancel on leave)",
                            account_uid,
                            folder_name,
                            pipeline_id,
                            refresh_attempts + 1,
                            pages,
                            indexed_before,
                            did_prepare,
                            refresh_stalls,
                        )
                        folder.refresh_info(
                            GLib.PRIORITY_DEFAULT,
                            cancellable,
                            _on_refresh_ready,
                            None,
                        )

                        def _persist_and_publish_mid_progress(
                            *, reason: str, arrived: int = 0
                        ) -> None:
                            nonlocal existing_disk, unread, total
                            messages_mid = self._sorted_folder_messages(by_uid)
                            pub_total = max(
                                known_total, total, len(messages_mid)
                            )
                            pub_unread = (
                                known_unread
                                if known_unread >= 0
                                else unread
                            )
                            index_mid = _FolderMessageIndex(
                                messages=messages_mid,
                                unread=pub_unread,
                                total=pub_total,
                            )
                            with self._lock:
                                existing_mem = self._folder_indexes.get(key)
                                if existing_mem is not None:
                                    prefer_mem = set(folder_get_uids(folder))
                                    for msg in existing_mem.messages:
                                        _upsert_message_into_folder_index(
                                            by_uid,
                                            msg,
                                            prefer_uids=prefer_mem,
                                            uid_remaps=uid_remaps,
                                            by_identity=by_identity,
                                        )
                                    messages_mid = (
                                        self._sorted_folder_messages(by_uid)
                                    )
                                    pub_unread = max(
                                        pub_unread, existing_mem.unread
                                    )
                                    pub_total = max(
                                        existing_mem.total,
                                        pub_total,
                                        len(messages_mid),
                                    )
                                    index_mid = _FolderMessageIndex(
                                        messages=messages_mid,
                                        unread=pub_unread,
                                        total=pub_total,
                                    )
                                self._store_folder_index(
                                    account_uid, folder_name, index_mid
                                )
                            if _should_save_heavy_folder_index(
                                messages_mid, existing_disk
                            ):
                                folder_index_cache.save(
                                    account_uid,
                                    folder_name,
                                    messages_mid,
                                    pub_unread,
                                    pub_total,
                                    grow_only=True,
                                )
                                existing_disk = (
                                    messages_mid,
                                    pub_unread,
                                    pub_total,
                                )
                            _log_heavy_pipeline(
                                "index",
                                account_uid,
                                folder_name,
                                pipeline_id=pipeline_id,
                                reason=reason,
                                indexed=len(messages_mid),
                                indexed_delta=max(
                                    0, len(messages_mid) - indexed_before
                                ),
                                arrived_since_request=arrived,
                            )
                            if on_progress is None:
                                return
                            try:
                                on_progress(
                                    HeavyFolderIndexProgress(
                                        messages=messages_mid,
                                        unread=pub_unread,
                                        total=pub_total,
                                        done=False,
                                        cursor={
                                            "refresh_done": False,
                                            "pending_server_refresh": True,
                                            "status_seeded": status_seeded,
                                            "did_prepare_content_refresh": (
                                                did_prepare
                                            ),
                                            "pipeline_id": pipeline_id,
                                        },
                                        uid_remaps=dict(uid_remaps),
                                    )
                                )
                            except Exception:
                                log.debug(
                                    "Heavy-folder mid-refresh progress "
                                    "callback failed",
                                    exc_info=True,
                                )

                        last_camel_uids = camel_uids_before
                        last_rewalk_progress = 0.0
                        last_info_progress_uids = camel_uids_before

                        def _refresh_heartbeat(elapsed: float) -> None:
                            nonlocal last_camel_uids, last_rewalk_progress
                            nonlocal last_info_progress_uids
                            # Evolution adds Camel summary rows as each Graph
                            # delta page arrives inside refresh_info. Poll for
                            # new UIDs here so the message list grows during
                            # the long wait (#208).
                            all_uids_hb = folder_get_uids(folder)
                            camel_now = len(all_uids_hb)
                            arrived_delta = max(0, camel_now - last_camel_uids)
                            behind = _heavy_folder_camel_behind_server(
                                camel_now, known_total
                            )
                            camel_gap = max(0, known_total - camel_now)
                            if arrived_delta:
                                _log_heavy_pipeline(
                                    "arrive",
                                    account_uid,
                                    folder_name,
                                    pipeline_id=pipeline_id,
                                    camel_uids=camel_now,
                                    camel_uids_delta=arrived_delta,
                                    elapsed_s=round(elapsed, 1),
                                    source="camel_summary_during_refresh",
                                )
                                step = _HEAVY_FOLDER_INFO_PROGRESS_UID_STEP
                                if (
                                    camel_now // step
                                    > last_info_progress_uids // step
                                ):
                                    last_info_progress_uids = camel_now
                                    log.info(
                                        "Heavy-folder sync progress %s/%s "
                                        "id=%s camel_uids=%d known_total=%d "
                                        "indexed=%d elapsed=%.0fs",
                                        account_uid,
                                        folder_name,
                                        pipeline_id,
                                        camel_now,
                                        known_total,
                                        len(by_uid),
                                        elapsed,
                                    )
                                last_camel_uids = camel_now
                            elif behind and (
                                elapsed - last_rewalk_progress
                                >= _HEAVY_FOLDER_REWALK_PROGRESS_SECONDS
                                or last_rewalk_progress == 0.0
                            ):
                                # Full delta with partial local summary rewalks
                                # known UIDs first — count stays flat (#208).
                                last_rewalk_progress = elapsed
                                _log_heavy_pipeline(
                                    "arrive",
                                    account_uid,
                                    folder_name,
                                    pipeline_id=pipeline_id,
                                    camel_uids=camel_now,
                                    camel_uids_delta=0,
                                    known_total=known_total,
                                    camel_gap=camel_gap,
                                    elapsed_s=round(elapsed, 1),
                                    note="rewalking_or_waiting_graph",
                                )
                            pending_hb = [
                                u
                                for u in all_uids_hb
                                if str(u) not in by_uid
                            ]
                            materialized_hb = 0
                            for uid in pending_hb:
                                if (
                                    materialized_hb
                                    >= HEAVY_FOLDER_INDEX_BATCH_SIZE
                                ):
                                    break
                                info = folder_get_message_info(folder, uid)
                                if info is None:
                                    continue
                                try:
                                    _upsert_message_into_folder_index(
                                        by_uid,
                                        message_info_to_dict(info, uid=uid, backend=backend),
                                        prefer_uids=set(all_uids_hb),
                                        uid_remaps=uid_remaps,
                                        by_identity=by_identity,
                                    )
                                    materialized_hb += 1
                                except (OSError, OverflowError, ValueError):
                                    continue
                            rewalk_note = (
                                " rewalk_gap=%d" % camel_gap
                                if behind and not arrived_delta
                                else ""
                            )
                            log.debug(
                                "Heavy-folder refresh_info waiting %s/%s "
                                "id=%s elapsed=%.1fs indexed=%d camel_uids=%d "
                                "new=%d page=%d%s",
                                account_uid,
                                folder_name,
                                pipeline_id,
                                elapsed,
                                len(by_uid),
                                camel_now,
                                materialized_hb,
                                pages,
                                rewalk_note,
                            )
                            if materialized_hb:
                                _persist_and_publish_mid_progress(
                                    reason="heartbeat",
                                    arrived=camel_now - camel_uids_before,
                                )
                            elif behind and (
                                last_rewalk_progress == elapsed
                            ):
                                # Keep UI in Syncing without disk churn (#208).
                                if on_progress is not None:
                                    try:
                                        messages_rw = (
                                            self._sorted_folder_messages(by_uid)
                                        )
                                        on_progress(
                                            HeavyFolderIndexProgress(
                                                messages=messages_rw,
                                                unread=(
                                                    known_unread
                                                    if known_unread >= 0
                                                    else unread
                                                ),
                                                total=max(
                                                    known_total,
                                                    len(messages_rw),
                                                ),
                                                done=False,
                                                cursor={
                                                    "refresh_done": False,
                                                    "pending_server_refresh": True,
                                                    "status_seeded": (
                                                        status_seeded
                                                    ),
                                                    "did_prepare_content_refresh": (
                                                        did_prepare
                                                    ),
                                                    "pipeline_id": pipeline_id,
                                                    "incomplete_delta": True,
                                                    "camel_uids": camel_now,
                                                    "camel_gap": camel_gap,
                                                },
                                            )
                                        )
                                    except Exception:
                                        log.debug(
                                            "Heavy-folder rewalk progress "
                                            "callback failed",
                                            exc_info=True,
                                        )

                        finished = get_mail_io_thread().pump_until(
                            done_event,
                            timeout_seconds=None,
                            run_interactive=True,
                            on_timeout_cancel=None,
                            on_heartbeat=_refresh_heartbeat,
                            heartbeat_seconds=_HEAVY_FOLDER_REFRESH_HEARTBEAT_SECONDS,
                        )
                        if finish_error:
                            raise finish_error[0]
                        if not finished:
                            # Only reached if cancelled while waiting (leave folder).
                            raise GLib.Error.new_literal(
                                Gio.io_error_quark(),
                                "Heavy-folder refresh cancelled",
                                Gio.IOErrorEnum.CANCELLED,
                            )
                        refresh_attempts += 1
                        pages += 1
                        session["server_refresh_completed"] = True
                        camel_unread = folder_get_unread_count(folder)
                        camel_total_raw = folder.get_message_count()
                        camel_total = (
                            camel_total_raw
                            if isinstance(camel_total_raw, int)
                            else -1
                        )
                        if not (
                            known_total > 0
                            and camel_total >= 0
                            and camel_total < known_total
                        ):
                            unread = camel_unread
                            total = camel_total if camel_total >= 0 else total
                        if is_heavy_folder_name(folder_name) and total >= 0:
                            folder_status_cache.observe(
                                account_uid,
                                folder_name,
                                unread,
                                total,
                                trusted=False,
                            )
                            status_after = folder_status_cache.load(
                                account_uid, folder_name
                            )
                            if status_after is not None:
                                unread, total = (
                                    status_after[0],
                                    max(total, status_after[1]),
                                )
                        all_uids = folder_get_uids(folder)
                        camel_uid_count = len(all_uids)
                        pending = [
                            u for u in all_uids if str(u) not in by_uid
                        ]
                        arrived_total = max(
                            0, camel_uid_count - camel_uids_before
                        )
                        if arrived_total:
                            _log_heavy_pipeline(
                                "arrive",
                                account_uid,
                                folder_name,
                                pipeline_id=pipeline_id,
                                camel_uids=camel_uid_count,
                                camel_uids_delta=arrived_total,
                                source="refresh_info_finished",
                            )
                        log.debug(
                            "Heavy-folder refresh page for %s/%s id=%s: "
                            "%d UIDs (%d new, indexed=%d, camel_total=%d)",
                            account_uid,
                            folder_name,
                            pipeline_id,
                            camel_uid_count,
                            len(pending),
                            len(by_uid),
                            camel_total,
                        )
                        if not pending:
                            refresh_done = True
                            uids = []
                            uid_offset = 0
                            if _heavy_folder_camel_behind_server(
                                camel_uid_count, known_total
                            ):
                                # Graph refresh finished with no new local UIDs
                                # while STATUS still says we are far behind —
                                # incomplete/stale delta. Force prepare a few
                                # times, then keep retrying refresh (#208).
                                # Cap: catastrophic wipe (N→0), IMAP empty
                                # summary, or prepare limit with still-empty
                                # Camel must abandon — otherwise Archive spins
                                # forever and bodies stay unreadable (#441).
                                prepares_done = int(
                                    session.get("incomplete_prepare_count")
                                    or 0
                                )
                                wiped = _heavy_folder_catastrophic_camel_wipe(
                                    camel_uids_before, camel_uid_count
                                )
                                already_abandoned = bool(
                                    session.get("incomplete_delta_abandoned")
                                )
                                backend_l = (backend or "").lower()
                                is_imap = backend_l in {"imap", "imapx"}
                                imap_empty_summary = False
                                empty_after_prepares = False
                                run_graph_incomplete = True
                                # IMAP with a partial summary is not a Graph
                                # incomplete-delta. Keep-alive would refresh
                                # forever at camel_uids=4 (#441). Use stalls +
                                # one deep recovery instead.
                                if (
                                    is_imap
                                    and camel_uid_count > 0
                                    and not wiped
                                ):
                                    run_graph_incomplete = False
                                    refresh_stalls += 1
                                    _log_heavy_pipeline(
                                        "arrive",
                                        account_uid,
                                        folder_name,
                                        pipeline_id=pipeline_id,
                                        camel_uids=camel_uid_count,
                                        camel_uids_delta=0,
                                        known_total=known_total,
                                        pending_new=0,
                                        note="imap_partial_stall",
                                    )
                                    if (
                                        refresh_stalls
                                        < _HEAVY_FOLDER_REFRESH_STALL_LIMIT
                                    ):
                                        continue
                                    if not session.get(
                                        "imap_deep_recovery_done"
                                    ):
                                        session[
                                            "imap_deep_recovery_done"
                                        ] = True
                                        deep_prepare = getattr(
                                            folder,
                                            "prepare_content_refresh",
                                            None,
                                        )
                                        if callable(deep_prepare):
                                            try:
                                                log.info(
                                                    "Heavy-folder IMAP deep "
                                                    "recovery prepare %s/%s "
                                                    "camel_uids=%d "
                                                    "(partial stall)",
                                                    account_uid,
                                                    folder_name,
                                                    camel_uid_count,
                                                )
                                                deep_prepare()
                                            except Exception:
                                                log.debug(
                                                    "IMAP deep recovery "
                                                    "prepare failed for %s/%s",
                                                    account_uid,
                                                    folder_name,
                                                    exc_info=True,
                                                )
                                        deep_sync = getattr(
                                            folder, "refresh_info_sync", None
                                        )
                                        if callable(deep_sync):
                                            try:
                                                deep_sync(None)
                                            except Exception:
                                                log.warning(
                                                    "IMAP deep recovery "
                                                    "refresh failed for %s/%s",
                                                    account_uid,
                                                    folder_name,
                                                    exc_info=True,
                                                )
                                        all_uids = folder_get_uids(folder)
                                        camel_uid_count = len(all_uids)
                                        log.info(
                                            "Heavy-folder IMAP deep recovery "
                                            "result %s/%s camel_uids=%d",
                                            account_uid,
                                            folder_name,
                                            camel_uid_count,
                                        )
                                        pending = [
                                            u
                                            for u in all_uids
                                            if str(u) not in by_uid
                                        ]
                                        if pending:
                                            refresh_stalls = 0
                                            page_grew = True
                                            _log_heavy_pipeline(
                                                "arrive",
                                                account_uid,
                                                folder_name,
                                                pipeline_id=pipeline_id,
                                                level=logging.INFO,
                                                camel_uids=camel_uid_count,
                                                pending_new=len(pending),
                                                note="imap_deep_recovery",
                                            )
                                            # Fall through to materialize.
                                        else:
                                            break
                                    else:
                                        break
                                if run_graph_incomplete:
                                    imap_empty_summary = (
                                        is_imap and camel_uid_count <= 0
                                    )
                                    empty_after_prepares = (
                                        camel_uid_count <= 0
                                        and prepares_done
                                        >= _HEAVY_FOLDER_INCOMPLETE_PREPARE_LIMIT
                                    )
                                    if (
                                        wiped
                                        or already_abandoned
                                        or empty_after_prepares
                                        or imap_empty_summary
                                    ):
                                        session[
                                            "incomplete_delta_abandoned"
                                        ] = True
                                        session[
                                            "force_prepare_incomplete_delta"
                                        ] = False
                                        session[
                                            "did_prepare_content_refresh"
                                        ] = True
                                        did_prepare = True
                                        force_again = False
                                        note = "incomplete_delta_abandoned"
                                        if wiped and not already_abandoned:
                                            log.warning(
                                                "Heavy-folder catastrophic "
                                                "Camel summary wipe %s/%s "
                                                "before=%d after=%d — "
                                                "abandoning incomplete "
                                                "keep-alive",
                                                account_uid,
                                                folder_name,
                                                camel_uids_before,
                                                camel_uid_count,
                                            )
                                        elif (
                                            imap_empty_summary
                                            and not already_abandoned
                                            and not wiped
                                        ):
                                            log.info(
                                                "Heavy-folder IMAP empty "
                                                "Camel summary %s/%s — "
                                                "abandoning Graph-style "
                                                "prepare keep-alive (#441)",
                                                account_uid,
                                                folder_name,
                                            )
                                        else:
                                            log.info(
                                                "Heavy-folder incomplete "
                                                "delta abandoned %s/%s "
                                                "camel_uids=%d "
                                                "known_total=%d prepares=%d",
                                                account_uid,
                                                folder_name,
                                                camel_uid_count,
                                                known_total,
                                                prepares_done,
                                            )
                                        # One uninterrupted rebuild. Rapid
                                        # async refresh_info keep-alive leaves
                                        # IMAP summaries empty and blocks body
                                        # fetches.
                                        if (
                                            camel_uid_count <= 0
                                            and not session.get(
                                                "camel_wipe_recovery_done"
                                            )
                                        ):
                                            session[
                                                "camel_wipe_recovery_done"
                                            ] = True
                                            recover_prepare = getattr(
                                                folder,
                                                "prepare_content_refresh",
                                                None,
                                            )
                                            if callable(recover_prepare):
                                                try:
                                                    recover_prepare()
                                                except Exception:
                                                    log.debug(
                                                        "Wipe-recovery "
                                                        "prepare failed for "
                                                        "%s/%s",
                                                        account_uid,
                                                        folder_name,
                                                        exc_info=True,
                                                    )
                                            recover_sync = getattr(
                                                folder,
                                                "refresh_info_sync",
                                                None,
                                            )
                                            if callable(recover_sync):
                                                try:
                                                    log.info(
                                                        "Heavy-folder wipe "
                                                        "recovery "
                                                        "refresh_info_sync "
                                                        "%s/%s",
                                                        account_uid,
                                                        folder_name,
                                                    )
                                                    recover_sync(None)
                                                except Exception:
                                                    log.warning(
                                                        "Heavy-folder wipe "
                                                        "recovery refresh "
                                                        "failed for %s/%s",
                                                        account_uid,
                                                        folder_name,
                                                        exc_info=True,
                                                    )
                                            all_uids = folder_get_uids(folder)
                                            camel_uid_count = len(all_uids)
                                            log.info(
                                                "Heavy-folder wipe recovery "
                                                "result %s/%s camel_uids=%d",
                                                account_uid,
                                                folder_name,
                                                camel_uid_count,
                                            )
                                            if camel_uid_count > 0:
                                                session[
                                                    "incomplete_delta_"
                                                    "abandoned"
                                                ] = False
                                                session[
                                                    "incomplete_prepare_count"
                                                ] = 0
                                                pending = [
                                                    u
                                                    for u in all_uids
                                                    if str(u) not in by_uid
                                                ]
                                                note = (
                                                    "wipe_recovery_rebuilt"
                                                    if pending
                                                    else (
                                                        "wipe_recovery_"
                                                        "caught_up"
                                                    )
                                                )
                                    else:
                                        # M365: force prepare a few times.
                                        # IMAP with some local UIDs still
                                        # behind STATUS keeps refreshing
                                        # without prepare (#208/#441).
                                        force_again = (
                                            not is_imap
                                            and prepares_done
                                            < _HEAVY_FOLDER_INCOMPLETE_PREPARE_LIMIT
                                        )
                                        if force_again:
                                            session[
                                                "force_prepare_incomplete_"
                                                "delta"
                                            ] = True
                                            session[
                                                "did_prepare_content_refresh"
                                            ] = False
                                            session[
                                                "incomplete_prepare_count"
                                            ] = prepares_done + 1
                                            did_prepare = False
                                            note = (
                                                "incomplete_delta_keep_alive"
                                            )
                                        else:
                                            session[
                                                "force_prepare_incomplete_"
                                                "delta"
                                            ] = False
                                            note = (
                                                "incomplete_delta_keep_alive"
                                            )
                                    if note == "wipe_recovery_rebuilt":
                                        _log_heavy_pipeline(
                                            "arrive",
                                            account_uid,
                                            folder_name,
                                            pipeline_id=pipeline_id,
                                            level=logging.INFO,
                                            camel_uids=camel_uid_count,
                                            camel_uids_delta=(
                                                camel_uid_count
                                                - camel_uids_before
                                            ),
                                            known_total=known_total,
                                            pending_new=len(pending),
                                            note=note,
                                        )
                                        # Fall through to materialize pending.
                                        refresh_stalls = 0
                                        page_grew = True
                                    else:
                                        _log_heavy_pipeline(
                                            "arrive",
                                            account_uid,
                                            folder_name,
                                            pipeline_id=pipeline_id,
                                            level=logging.INFO,
                                            camel_uids=camel_uid_count,
                                            camel_uids_delta=0,
                                            known_total=known_total,
                                            camel_gap=max(
                                                0,
                                                known_total - camel_uid_count,
                                            ),
                                            pending_new=0,
                                            force_prepare=force_again,
                                            incomplete_prepares=prepares_done
                                            + (1 if force_again else 0),
                                            note=note,
                                        )
                                        if (
                                            note
                                            == "incomplete_delta_keep_alive"
                                        ):
                                            log.info(
                                                "Heavy-folder incomplete "
                                                "delta keep-alive %s/%s "
                                                "camel_uids=%d "
                                                "known_total=%d gap=%d "
                                                "force_prepare=%s prepares=%d",
                                                account_uid,
                                                folder_name,
                                                camel_uid_count,
                                                known_total,
                                                max(
                                                    0,
                                                    known_total
                                                    - camel_uid_count,
                                                ),
                                                force_again,
                                                prepares_done
                                                + (1 if force_again else 0),
                                            )
                                        break
                                    # wipe_recovery_rebuilt continues into
                                    # materialize below (pending non-empty).
                            else:
                                refresh_stalls += 1
                                _log_heavy_pipeline(
                                    "arrive",
                                    account_uid,
                                    folder_name,
                                    pipeline_id=pipeline_id,
                                    camel_uids=camel_uid_count,
                                    camel_uids_delta=0,
                                    pending_new=0,
                                    note="refresh_finished_no_new_uids",
                                )
                                if (
                                    refresh_stalls
                                    >= _HEAVY_FOLDER_REFRESH_STALL_LIMIT
                                ):
                                    # IMAP summary stuck tiny after wipe: one
                                    # uninterrupted prepare+sync before we stop
                                    # spinning empty refresh_info (#441).
                                    backend_stall = (backend or "").lower()
                                    if (
                                        backend_stall in {"imap", "imapx"}
                                        and camel_uid_count
                                        < _HEAVY_FOLDER_PREPARE_MIN_INDEXED
                                        and not session.get(
                                            "imap_deep_recovery_done"
                                        )
                                    ):
                                        session[
                                            "imap_deep_recovery_done"
                                        ] = True
                                        deep_prepare = getattr(
                                            folder,
                                            "prepare_content_refresh",
                                            None,
                                        )
                                        if callable(deep_prepare):
                                            try:
                                                log.info(
                                                    "Heavy-folder IMAP deep "
                                                    "recovery prepare %s/%s "
                                                    "camel_uids=%d",
                                                    account_uid,
                                                    folder_name,
                                                    camel_uid_count,
                                                )
                                                deep_prepare()
                                            except Exception:
                                                log.debug(
                                                    "IMAP deep recovery "
                                                    "prepare failed for %s/%s",
                                                    account_uid,
                                                    folder_name,
                                                    exc_info=True,
                                                )
                                        deep_sync = getattr(
                                            folder, "refresh_info_sync", None
                                        )
                                        if callable(deep_sync):
                                            try:
                                                deep_sync(None)
                                            except Exception:
                                                log.warning(
                                                    "IMAP deep recovery "
                                                    "refresh failed for %s/%s",
                                                    account_uid,
                                                    folder_name,
                                                    exc_info=True,
                                                )
                                        all_uids = folder_get_uids(folder)
                                        camel_uid_count = len(all_uids)
                                        log.info(
                                            "Heavy-folder IMAP deep recovery "
                                            "result %s/%s camel_uids=%d",
                                            account_uid,
                                            folder_name,
                                            camel_uid_count,
                                        )
                                        pending = [
                                            u
                                            for u in all_uids
                                            if str(u) not in by_uid
                                        ]
                                        if pending:
                                            refresh_stalls = 0
                                            page_grew = True
                                            _log_heavy_pipeline(
                                                "arrive",
                                                account_uid,
                                                folder_name,
                                                pipeline_id=pipeline_id,
                                                level=logging.INFO,
                                                camel_uids=camel_uid_count,
                                                pending_new=len(pending),
                                                note="imap_deep_recovery",
                                            )
                                            # Fall through to materialize.
                                        else:
                                            break
                                    else:
                                        break
                                else:
                                    # Stall under limit — retry refresh.
                                    continue
                            # Growth after refresh, wipe recovery, or IMAP deep
                            # recovery — materialize pending UIDs below.
                        if pending:
                            refresh_stalls = 0
                            page_grew = True
                            # Growth means the delta is moving again (#208).
                            if session.get("force_prepare_incomplete_delta") or (
                                session.get("incomplete_prepare_count")
                            ):
                                session["force_prepare_incomplete_delta"] = False
                                session["incomplete_prepare_count"] = 0
                            # Materialize every new UID from this page now (usually
                            # tens, not thousands) so the next refresh can run soon.
                            materialized_page = 0
                            for uid in pending:
                                if get_mail_io_thread().has_interactive_work_pending():
                                    uids = [
                                        u
                                        for u in pending
                                        if str(u) not in by_uid
                                    ]
                                    uid_offset = 0
                                    refresh_done = True
                                    break
                                info = folder_get_message_info(folder, uid)
                                if info is None:
                                    continue
                                try:
                                    _upsert_message_into_folder_index(
                                        by_uid,
                                        message_info_to_dict(
                                            info, uid=uid, backend=backend
                                        ),
                                        prefer_uids={str(u) for u in all_uids},
                                        uid_remaps=uid_remaps,
                                        by_identity=by_identity,
                                    )
                                    materialized_page += 1
                                except (OSError, OverflowError, ValueError):
                                    log.debug(
                                        "Skipping message %r in %r due to invalid "
                                        "metadata",
                                        uid,
                                        folder_name,
                                        exc_info=True,
                                    )
                        else:
                            uids = []
                            uid_offset = 0
                            refresh_done = True
                            if materialized_page:
                                _log_heavy_pipeline(
                                    "index",
                                    account_uid,
                                    folder_name,
                                    pipeline_id=pipeline_id,
                                    reason="refresh_page",
                                    indexed=len(by_uid),
                                    indexed_delta=materialized_page,
                                    pending_left=0,
                                )
                            # More Graph pages while this slice has budget.
                            continue
                        if materialized_page:
                            _log_heavy_pipeline(
                                "index",
                                account_uid,
                                folder_name,
                                pipeline_id=pipeline_id,
                                reason="refresh_page_partial",
                                indexed=len(by_uid),
                                indexed_delta=materialized_page,
                                pending_left=len(uids) if uids else 0,
                            )
                        break
                    except GLib.Error as exc:
                        refresh_error = exc
                        if exc.matches(
                            Gio.io_error_quark(), Gio.IOErrorEnum.CANCELLED
                        ):
                            elapsed = time.monotonic() - started
                            refresh_attempts += 1
                            pid = locals().get("pipeline_id") or "unknown"
                            log.warning(
                                "Heavy-folder refresh cancelled after %.1fs "
                                "for %s/%s id=%s (attempt %d); will retry "
                                "while folder stays open (%d known headers)",
                                elapsed,
                                account_uid,
                                folder_name,
                                pid,
                                refresh_attempts,
                                len(by_uid),
                            )
                            unread = known_unread
                            total = known_total
                            all_uids = folder_get_uids(folder)
                            camel_uid_count = len(all_uids)
                            pending = [
                                u for u in all_uids if str(u) not in by_uid
                            ]
                            camel_before = locals().get("camel_uids_before")
                            if isinstance(camel_before, int) and (
                                camel_uid_count > camel_before
                            ):
                                _log_heavy_pipeline(
                                    "arrive",
                                    account_uid,
                                    folder_name,
                                    pipeline_id=pid,
                                    camel_uids=camel_uid_count,
                                    camel_uids_delta=(
                                        camel_uid_count - camel_before
                                    ),
                                    source="cancelled_but_camel_grew",
                                )
                            # Materialize a batch of any UIDs Camel already has
                            # so soft-timeout yields move the indexed count (#208).
                            materialized = 0
                            camel_prefer = {str(u) for u in all_uids}
                            for uid in pending:
                                if materialized >= HEAVY_FOLDER_INDEX_BATCH_SIZE:
                                    break
                                if get_mail_io_thread().has_interactive_work_pending():
                                    break
                                info = folder_get_message_info(folder, uid)
                                if info is None:
                                    continue
                                try:
                                    _upsert_message_into_folder_index(
                                        by_uid,
                                        message_info_to_dict(info, uid=uid, backend=backend),
                                        prefer_uids=camel_prefer,
                                        uid_remaps=uid_remaps,
                                        by_identity=by_identity,
                                    )
                                    materialized += 1
                                except (OSError, OverflowError, ValueError):
                                    log.debug(
                                        "Skipping message %r in %r due to "
                                        "invalid metadata",
                                        uid,
                                        folder_name,
                                        exc_info=True,
                                    )
                            uids = [
                                u for u in all_uids if str(u) not in by_uid
                            ]
                            uid_offset = 0
                            refresh_done = bool(uids)
                            pending_server_refresh = True
                            if materialized:
                                _log_heavy_pipeline(
                                    "index",
                                    account_uid,
                                    folder_name,
                                    pipeline_id=pid,
                                    reason="cancel_yield",
                                    indexed=len(by_uid),
                                    indexed_delta=materialized,
                                )
                                log.debug(
                                    "Heavy-folder soft-yield materialized %d "
                                    "headers for %s/%s (indexed=%d)",
                                    materialized,
                                    account_uid,
                                    folder_name,
                                    len(by_uid),
                                )
                        elif self._is_missing_folder_error(exc):
                            return HeavyFolderIndexProgress(
                                messages=[],
                                unread=0,
                                total=0,
                                done=True,
                                cursor={},
                            )
                        else:
                            raise
                        break
                    finally:
                        self._unregister_heavy_index_refresh_cancellable(
                            cancellable
                        )
                        if refresh_error is not None:
                            log.debug(
                                "Heavy-folder refresh ended for %s/%s: %s",
                                account_uid,
                                folder_name,
                                refresh_error,
                            )
                    if not page_grew and refresh_error is not None:
                        break

                prev_uid_count = camel_uid_count
                prev_indexed = len(by_uid)

        if uids is None:
            uids = []
        if (
            not uids
            and allow_refresh
            and not local_only
            and not session.get("incomplete_delta_abandoned")
            and not state.get("incomplete_delta_abandoned")
        ):
            extra_uids = self._heavy_folder_imap_extra_uids(
                folder,
                account_uid,
                folder_name,
                by_uid,
                known_total=max(known_total, total, len(by_uid)),
                session=session,
                already_tried=did_server_uid_search,
            )
            did_server_uid_search = did_server_uid_search or bool(
                session.get("did_server_uid_search")
            )
            if extra_uids:
                uids = extra_uids
                uid_offset = 0
                log.info(
                    "Heavy-folder IMAP SEARCH queued %d extra UIDs for "
                    "%s/%s (indexed=%d)",
                    len(extra_uids),
                    account_uid,
                    folder_name,
                    len(by_uid),
                )
        if not uids and local_only:
            # allow_refresh=False still indexes headers Camel already has.
            # Offline downsync calls this once and drops the cursor (#500).
            pending = [
                uid
                for uid in folder_get_uids(folder)
                if uid and str(uid) not in by_uid
            ]
            if pending:
                uids = pending
                uid_offset = 0
                log.info(
                    "Heavy-folder local summary queued %d UIDs for "
                    "%s/%s (indexed=%d)",
                    len(pending),
                    account_uid,
                    folder_name,
                    len(by_uid),
                )
        if not uids:
            # No pending UIDs to materialize — persist and decide whether to
            # refresh again.
            messages = self._sorted_folder_messages(by_uid)
            if known_total > total:
                total = known_total
                unread = known_unread
            # Safe prune when Camel summary matches trusted STATUS (#267).
            if is_heavy_folder_name(folder_name):
                camel_prefer = {str(u) for u in folder_get_uids(folder)}
                status_for_prune = status[1] if status is not None else known_total
                cached_for_prune = folder_status_cache.load(
                    account_uid, folder_name
                )
                if cached_for_prune is not None:
                    status_for_prune = max(
                        status_for_prune, cached_for_prune[1]
                    )
                if (
                    folder_status_cache.index_caught_up(
                        len(camel_prefer),
                        status_for_prune,
                        folder_name,
                        graph=folder_status_cache.is_graph_total(
                            account_uid, folder_name, status_for_prune
                        ),
                    )
                    and not _heavy_folder_camel_behind_server(
                        len(camel_prefer), known_total
                    )
                ):
                    if prune_stale_folder_index_uids(by_uid, camel_prefer, by_identity=by_identity):
                        messages = self._sorted_folder_messages(by_uid)
            index = _FolderMessageIndex(
                messages=messages, unread=unread, total=total
            )
            with self._lock:
                existing_mem = self._folder_indexes.get(key)
                if existing_mem is not None:
                    prefer_mem = set(folder_get_uids(folder))
                    for msg in existing_mem.messages:
                        _upsert_message_into_folder_index(
                            by_uid,
                            msg,
                            prefer_uids=prefer_mem,
                            uid_remaps=uid_remaps,
                            by_identity=by_identity,
                        )
                    messages = self._sorted_folder_messages(by_uid)
                    unread = max(unread, existing_mem.unread)
                    total = max(existing_mem.total, total, len(messages))
                    index = _FolderMessageIndex(
                        messages=messages, unread=unread, total=total
                    )
                self._store_folder_index(account_uid, folder_name, index)
            if is_heavy_folder_name(folder_name):
                if _should_save_heavy_folder_index(messages, existing_disk):
                    save_total = max(total, len(messages))
                    save_unread = (
                        unread if total >= save_total else known_unread
                    )
                    folder_index_cache.save(
                        account_uid,
                        folder_name,
                        messages,
                        save_unread,
                        save_total,
                        grow_only=True,
                    )
            elif existing_disk is None or len(messages) >= len(existing_disk[0]):
                if _folder_index_is_cacheable(index):
                    save_total = max(total, len(messages))
                    save_unread = unread if total >= save_total else known_unread
                    folder_index_cache.save(
                        account_uid,
                        folder_name,
                        messages,
                        save_unread,
                        save_total,
                    )
            status_total = status[1] if status is not None else total
            if is_heavy_folder_name(folder_name):
                cached_status = folder_status_cache.load(account_uid, folder_name)
                if cached_status is not None:
                    status_total = max(status_total, cached_status[1])
                    total = max(total, cached_status[1])
            status_is_graph = folder_status_cache.is_graph_total(
                account_uid, folder_name, status_total
            )
            status_trusted = folder_status_cache.status_total_is_trusted(
                folder_name, status_total, graph=status_is_graph
            )
            # Unknown STATUS (-1 after ghost clear) must not count as "behind" —
            # that spun refresh_info forever with camel stuck at a handful of
            # UIDs (#441 Archive).
            behind_status = status_trusted and (
                not folder_status_cache.index_caught_up(
                    len(messages), status_total, folder_name, graph=status_is_graph
                )
            )
            # Holding as many messages as Graph and the saved STATUS report is
            # complete (#587).
            graph_total = session.get("graph_total")
            if (
                (behind_status or status_is_graph)
                and graph_total is None
                and allow_refresh
                and not local_only
                and (backend or "").lower() == "microsoft365"
                and "/" not in folder_name
                and not session.get("graph_total_asked")
            ):
                # Leaving the folder drops the session, so a reopened folder has
                # no Graph total yet. Ask once: before starting a refresh that
                # may only re-walk what is already held (#587), and to see new
                # server mail when the saved Graph total says complete (#588).
                session["graph_total_asked"] = True
                self._seed_heavy_folder_status_from_graph_unlocked(
                    account_uid, folder_name, local_indexed=len(messages)
                )
                graph_total = session.get("graph_total")
                if graph_total is not None:
                    # The fresh count replaces the saved one; it may be lower.
                    status_total = graph_total
                    status_is_graph = status_trusted = True
                    behind_status = not folder_status_cache.index_caught_up(
                        len(messages), status_total, folder_name, graph=True
                    )
                elif status_is_graph:
                    # The saved count could not be confirmed: refresh (#587).
                    behind_status = True
            server_total_reached = graph_total is not None and len(
                folder_get_uids(folder)
            ) >= max(graph_total, status_total if status_trusted else 0)
            if server_total_reached:
                behind_status = False
            # Spam/Trash/Junk are often <1000 messages. Without a locked STATUS
            # total, the indexer never finishes (status flickers). After several
            # no-growth refreshes, lock STATUS from the local index (#208).
            if (
                not status_trusted
                and is_trash_or_junk_folder_name(folder_name)
                and refresh_stalls >= 2
            ):
                folder_status_cache.observe(
                    account_uid,
                    folder_name,
                    unread if unread >= 0 else 0,
                    len(messages),
                    trusted=True,
                )
                status_total = len(messages)
                total = max(total, status_total)
                behind_status = False
                log.info(
                    "Heavy-folder Trash/Junk STATUS locked from local index "
                    "%s/%s indexed=%d stalls=%d",
                    account_uid,
                    folder_name,
                    len(messages),
                    refresh_stalls,
                )
            # Keep chasing while behind STATUS or incomplete-delta keep-alive.
            # Do not continue solely because stalls < limit — that left caught-up
            # folders refreshing and flickering status forever (#208 Spam).
            # Stop when incomplete-delta was abandoned after a Camel wipe or
            # empty summary — further refresh_info thrash prevents rebuild.
            force_incomplete = bool(
                session.get("force_prepare_incomplete_delta")
            )
            abandoned_incomplete = bool(
                session.get("incomplete_delta_abandoned")
            )
            if (
                allow_refresh
                and not local_only
                and not abandoned_incomplete
                and (
                    behind_status
                    or force_incomplete
                    or (
                        first_refresh_owed
                        and not session.get("server_refresh_completed")
                    )
                )
            ):
                # Prefer materializing Camel UIDs already present over another
                # refresh_info. Hoststar Archive was stuck in refresh_info×40
                # with camel_uids=18914 / indexed=18315 while the GUI froze (#441).
                camel_pending = [
                    u
                    for u in folder_get_uids(folder)
                    if str(u) not in by_uid
                ]
                if camel_pending:
                    log.info(
                        "Heavy-folder materialize %d pending Camel UIDs "
                        "before refresh %s/%s indexed=%d",
                        len(camel_pending),
                        account_uid,
                        folder_name,
                        len(messages),
                    )
                    return HeavyFolderIndexProgress(
                        messages=messages,
                        unread=unread,
                        total=max(total, status_total, len(messages)),
                        done=False,
                        cursor=_cursor_with_pipeline(
                            {
                                "refresh_done": True,
                                "pending_server_refresh": False,
                                "refresh_attempts": refresh_attempts,
                                "refresh_stalls": refresh_stalls,
                                "uid_count_after_refresh": prev_uid_count,
                                "indexed_after_refresh": len(messages),
                                "status_seeded": status_seeded,
                                "did_prepare_content_refresh": did_prepare,
                                "did_server_uid_search": did_server_uid_search,
                                "uids": camel_pending,
                                "uid_offset": 0,
                                "incomplete_delta_abandoned": False,
                            }
                        ),
                        uid_remaps=dict(uid_remaps),
                    )
                backend_l = (backend or "").lower()
                is_imap = backend_l in {"imap", "imapx"}
                camel_n = len(folder_get_uids(folder))
                # IMAP: Camel already matches STATUS but headers failed to
                # materialize (info=None). Further refresh_info only pins mail
                # I/O and freezes interactive folder opens.
                imap_camel_caught = (
                    is_imap
                    and status_trusted
                    and folder_status_cache.index_caught_up(
                        camel_n, status_total, folder_name
                    )
                )
                imap_no_growth = (
                    is_imap
                    and refresh_stalls >= _HEAVY_FOLDER_REFRESH_STALL_LIMIT
                    and len(messages) <= max(int(prev_indexed or 0), 0)
                )
                if not imap_camel_caught and not imap_no_growth:
                    log.debug(
                        "Heavy-folder slice continue refresh %s/%s indexed=%d "
                        "status_total=%d behind=%s stalls=%d attempts=%d "
                        "force_incomplete=%s",
                        account_uid,
                        folder_name,
                        len(messages),
                        status_total,
                        behind_status,
                        refresh_stalls,
                        refresh_attempts,
                        force_incomplete,
                    )
                    return HeavyFolderIndexProgress(
                        messages=messages,
                        unread=unread,
                        total=max(total, status_total, len(messages)),
                        done=False,
                        cursor=_cursor_with_pipeline(
                            {
                                "refresh_done": False,
                                "pending_server_refresh": True,
                                "refresh_attempts": refresh_attempts,
                                "refresh_stalls": refresh_stalls,
                                "uid_count_after_refresh": prev_uid_count,
                                "indexed_after_refresh": len(messages),
                                "status_seeded": status_seeded,
                                "did_prepare_content_refresh": did_prepare,
                                "did_server_uid_search": did_server_uid_search,
                                "force_prepare_incomplete_delta": force_incomplete,
                                "incomplete_delta": force_incomplete
                                or behind_status,
                                "incomplete_delta_abandoned": False,
                            }
                        ),
                        uid_remaps=dict(uid_remaps),
                    )
                log.info(
                    "Heavy-folder IMAP stop refresh chase %s/%s indexed=%d "
                    "camel_uids=%d status_total=%d stalls=%d attempts=%d "
                    "camel_caught=%s no_growth=%s",
                    account_uid,
                    folder_name,
                    len(messages),
                    camel_n,
                    status_total,
                    refresh_stalls,
                    refresh_attempts,
                    imap_camel_caught,
                    imap_no_growth,
                )
                # Tell the UI not to 2s-retry refresh_info (#441 Archive freeze).
                session["incomplete_delta_abandoned"] = True
                abandoned_incomplete = True
            if abandoned_incomplete:
                camel_now = len(folder_get_uids(folder))
                if camel_now <= 0 and messages:
                    self._clear_ghost_folder_index_after_empty_camel(
                        account_uid,
                        folder_name,
                        by_uid,
                        by_identity,
                    )
                    messages = []
                    unread = 0
                    total = 0
                    status_total = 0
                log.info(
                    "Heavy-folder slice done (incomplete delta abandoned) "
                    "%s/%s indexed=%d camel_uids=%d status_total=%d "
                    "attempts=%d",
                    account_uid,
                    folder_name,
                    len(messages),
                    camel_now,
                    status_total,
                    refresh_attempts,
                )
            else:
                log.info(
                    "Heavy-folder slice done %s/%s indexed=%d status_total=%d "
                    "stalls=%d attempts=%d",
                    account_uid,
                    folder_name,
                    len(messages),
                    status_total,
                    refresh_stalls,
                    refresh_attempts,
                )
            return HeavyFolderIndexProgress(
                messages=messages,
                unread=unread,
                total=total,
                done=True,
                cursor=_cursor_with_pipeline(
                    {
                        **(
                            {"incomplete_delta_abandoned": True}
                            if abandoned_incomplete
                            else {}
                        ),
                        **(
                            {"server_total_reached": True}
                            if server_total_reached
                            else {}
                        ),
                    }
                ),
                uid_remaps=dict(uid_remaps),
            )

        end = min(uid_offset + HEAVY_FOLDER_INDEX_BATCH_SIZE, len(uids))
        processed = 0
        camel_prefer = {str(u) for u in folder_get_uids(folder)}
        for uid in uids[uid_offset:end]:
            if get_mail_io_thread().has_interactive_work_pending():
                break
            if str(uid) in by_uid:
                processed += 1
                continue
            info = folder_get_message_info(folder, uid)
            if info is None:
                processed += 1
                continue
            try:
                _upsert_message_into_folder_index(
                    by_uid,
                    message_info_to_dict(info, uid=uid, backend=backend),
                    prefer_uids=camel_prefer,
                    uid_remaps=uid_remaps,
                    by_identity=by_identity,
                )
            except (OSError, OverflowError, ValueError):
                log.debug(
                    "Skipping message %r in %r due to invalid metadata",
                    uid,
                    folder_name,
                    exc_info=True,
                )
            processed += 1
        uid_offset += processed

        # Drop stale RestIds only when Camel is caught up vs trusted STATUS (#267).
        if is_heavy_folder_name(folder_name):
            status_for_prune = status[1] if status is not None else known_total
            cached_for_prune = folder_status_cache.load(account_uid, folder_name)
            if cached_for_prune is not None:
                status_for_prune = max(status_for_prune, cached_for_prune[1])
            if (
                folder_status_cache.index_caught_up(
                    len(camel_prefer),
                    status_for_prune,
                    folder_name,
                    graph=folder_status_cache.is_graph_total(
                        account_uid, folder_name, status_for_prune
                    ),
                )
                and not _heavy_folder_camel_behind_server(
                    len(camel_prefer), known_total
                )
            ):
                prune_stale_folder_index_uids(by_uid, camel_prefer, by_identity=by_identity)

        messages = self._sorted_folder_messages(by_uid)
        # Prefer larger known totals when Camel summary is still partial.
        if known_total > total:
            total = known_total
            unread = known_unread
        index = _FolderMessageIndex(messages=messages, unread=unread, total=total)
        with self._lock:
            existing_mem = self._folder_indexes.get(key)
            if existing_mem is not None:
                prefer_mem = set(folder_get_uids(folder))
                for msg in existing_mem.messages:
                    _upsert_message_into_folder_index(
                        by_uid,
                        msg,
                        prefer_uids=prefer_mem,
                        uid_remaps=uid_remaps,
                        by_identity=by_identity,
                    )
                messages = self._sorted_folder_messages(by_uid)
                unread = max(unread, existing_mem.unread)
                total = max(existing_mem.total, total, len(messages))
                index = _FolderMessageIndex(
                    messages=messages, unread=unread, total=total
                )
            self._store_folder_index(account_uid, folder_name, index)

        if is_heavy_folder_name(folder_name):
            if _should_save_heavy_folder_index(messages, existing_disk):
                save_total = max(total, len(messages))
                save_unread = (
                    unread if total >= save_total else known_unread
                )
                folder_index_cache.save(
                    account_uid,
                    folder_name,
                    messages,
                    save_unread,
                    save_total,
                    grow_only=True,
                )
        elif existing_disk is None or len(messages) >= len(existing_disk[0]):
            if _folder_index_is_cacheable(index):
                # Persist message rows; keep max(total, len) so partial Camel
                # counts cannot shrink a prior STATUS-sized total on disk.
                save_total = max(total, len(messages))
                save_unread = unread if total >= save_total else known_unread
                folder_index_cache.save(
                    account_uid,
                    folder_name,
                    messages,
                    save_unread,
                    save_total,
                )

        batch_complete = uid_offset >= len(uids)
        next_cursor: dict[str, Any] = {}
        done = False
        status_total = status[1] if status is not None else total
        if is_heavy_folder_name(folder_name):
            cached_status = folder_status_cache.load(account_uid, folder_name)
            if cached_status is not None:
                status_total = max(status_total, cached_status[1])
                total = max(total, cached_status[1])
                unread = cached_status[0] if cached_status[1] >= total else unread

        def _cursor_base(**extra: Any) -> dict[str, Any]:
            base = {
                "refresh_attempts": refresh_attempts,
                "refresh_stalls": refresh_stalls,
                "uid_count_after_refresh": prev_uid_count,
                "indexed_after_refresh": prev_indexed,
                "status_seeded": status_seeded,
                "did_prepare_content_refresh": did_prepare,
                "did_server_uid_search": did_server_uid_search,
            }
            base.update(extra)
            return _cursor_with_pipeline(base)

        if not batch_complete:
            next_cursor = _cursor_base(
                refresh_done=refresh_done,
                pending_server_refresh=False,
                uids=uids,
                uid_offset=uid_offset,
            )
        elif allow_refresh and not local_only:
            extra_uids = self._heavy_folder_imap_extra_uids(
                folder,
                account_uid,
                folder_name,
                by_uid,
                known_total=max(known_total, total, len(messages)),
                session=session,
                already_tried=did_server_uid_search,
            )
            did_server_uid_search = did_server_uid_search or bool(
                session.get("did_server_uid_search")
            )
            if extra_uids:
                log.info(
                    "Heavy-folder IMAP SEARCH queued %d extra UIDs for "
                    "%s/%s (indexed=%d)",
                    len(extra_uids),
                    account_uid,
                    folder_name,
                    len(messages),
                )
                next_cursor = _cursor_base(
                    refresh_done=False,
                    pending_server_refresh=False,
                    uids=extra_uids,
                    uid_offset=0,
                )
            else:
                # Local/new UIDs indexed — fetch more server headers (#208).
                next_cursor = _cursor_base(
                    refresh_done=False,
                    pending_server_refresh=True,
                    indexed_after_refresh=len(messages),
                )
        else:
            done = True

        log.debug(
            "Heavy-folder slice materialize %s/%s indexed=%d processed=%d "
            "uid_offset=%d/%d batch_complete=%s done=%s "
            "pending_server_refresh=%s",
            account_uid,
            folder_name,
            len(messages),
            processed,
            uid_offset,
            len(uids),
            batch_complete,
            done,
            bool(next_cursor.get("pending_server_refresh")),
        )
        if processed:
            _log_heavy_pipeline(
                "index",
                account_uid,
                folder_name,
                pipeline_id=str(active_pipeline_id or "batch"),
                reason="uid_batch",
                indexed=len(messages),
                indexed_delta=processed,
                uid_offset=uid_offset,
                uid_pending=len(uids),
                batch_complete=batch_complete,
            )
        return HeavyFolderIndexProgress(
            messages=messages,
            unread=unread,
            total=total,
            done=done,
            cursor=next_cursor,
            uid_remaps=dict(uid_remaps),
        )

    def read_message(
        self,
        account_uid: str,
        folder_name: str,
        message_uid: str,
        *,
        mark_seen: bool = True,
    ) -> dict:
        def _once() -> dict:
            if camel_helpers_enabled():
                cached = self._read_cached_in_helper(
                    account_uid, folder_name, message_uid, mark_seen=mark_seen
                )
                if cached is not None:
                    return cached
                return self._camel_helper_call(
                    "read_message",
                    account_uid,
                    [account_uid, folder_name, message_uid],
                    {"mark_seen": mark_seen},
                    # The helper enforces the size-scaled read limit itself;
                    # this is only a safety net above its longest limit (#537).
                    timeout=MESSAGE_READ_MAX_SECONDS + 60.0,
                )
            self.preempt_interactive_read(account_uid)
            return run_on_mail_thread(
                self._read_message_unlocked,
                account_uid,
                folder_name,
                message_uid,
                mark_seen=mark_seen,
            )

        try:
            return _once()
        except MessageNotAvailableError as exc:
            if exc.reason != MessageUnavailableReason.NOT_FETCHABLE_YET:
                raise
            # Listed header without MIME yet — force-fetch this UID and retry once
            # so the reader is not stuck on a soft error (#451).
            log.info(
                "Message body not ready for %s in %r; downloading then retrying",
                message_uid,
                folder_name,
            )
            try:
                self.synchronize_folder_message(
                    account_uid,
                    folder_name,
                    message_uid,
                    force=True,
                )
            except Exception:
                log.debug(
                    "Forced body fetch failed for %s in %r",
                    message_uid,
                    folder_name,
                    exc_info=True,
                )
            return _once()

    def _read_cached_in_helper(
        self,
        account_uid: str,
        folder_name: str,
        message_uid: str,
        *,
        mark_seen: bool,
    ) -> dict | None:
        """Ask the helper for a locally cached message without taking its lock.

        ``None`` means "not available this way" (no helper yet, folder not open
        in the helper, no local copy, or the helper did not answer); the caller
        then does the serialized read, which can also download (#549).
        """
        try:
            result = self._camel_pool.peek_cached_message(
                account_uid, folder_name, message_uid, mark_seen=mark_seen
            )
        except CamelHelperError:
            log.debug(
                "Cached read via helper unavailable for %s in %r",
                message_uid,
                folder_name,
                exc_info=True,
            )
            return None
        return result if isinstance(result, dict) else None

    def read_attachment_data(
        self,
        account_uid: str,
        folder_name: str,
        message_uid: str,
        attachment_index: int,
    ) -> tuple[str, bytes]:
        if camel_helpers_enabled():
            result = self._camel_helper_call(
                "read_attachment_data",
                account_uid,
                [account_uid, folder_name, message_uid, attachment_index],
            )
            if isinstance(result, (list, tuple)) and len(result) == 2:
                return str(result[0]), bytes(result[1])
            raise CamelHelperError("read_attachment_data: invalid helper result")
        self.preempt_interactive_read(account_uid)
        return run_on_mail_thread(
            self._read_attachment_data_unlocked,
            account_uid,
            folder_name,
            message_uid,
            attachment_index,
        )

    def read_compose_attachments(
        self,
        account_uid: str,
        folder_name: str,
        message_uid: str,
    ) -> list[ComposeAttachment]:
        """Load all attachment payloads for compose (e.g. forward) in one MIME fetch.

        The folder lives in the account helper (#533). The helper returns plain
        records; ComposeAttachment cannot cross the IPC pipe.
        """
        if camel_helpers_enabled():
            result = self._camel_helper_call(
                "read_compose_attachment_payloads",
                account_uid,
                [account_uid, folder_name, message_uid],
                timeout=MESSAGE_READ_MAX_SECONDS + 60.0,
            )
            return _compose_attachments_from_payloads(result)
        return run_on_mail_thread(
            self._read_compose_attachments_unlocked,
            account_uid,
            folder_name,
            message_uid,
        )

    def read_compose_attachment_payloads(
        self,
        account_uid: str,
        folder_name: str,
        message_uid: str,
    ) -> list[dict[str, Any]]:
        """JSON-safe attachment bytes for the helper pipe (#533).

        Called inside the helper, where helpers are off, so this runs the
        unlocked read on the helper mail thread and does not call back out.
        """
        attachments = run_on_mail_thread(
            self._read_compose_attachments_unlocked,
            account_uid,
            folder_name,
            message_uid,
        )
        return [
            {
                "filename": item.filename,
                "mime_type": item.mime_type,
                "data": item.data,
            }
            for item in attachments
        ]

    def toggle_message_seen(
        self, account_uid: str, folder_name: str, message_uid: str
    ) -> dict[str, Any]:
        if camel_helpers_enabled():
            return self._local_first_toggle_flag(
                account_uid, folder_name, message_uid, flag_name="seen"
            )
        return run_on_mail_thread(
            self._toggle_message_seen_unlocked,
            account_uid,
            folder_name,
            message_uid,
        )

    def toggle_message_flagged(
        self, account_uid: str, folder_name: str, message_uid: str
    ) -> dict[str, Any]:
        if camel_helpers_enabled():
            return self._local_first_toggle_flag(
                account_uid, folder_name, message_uid, flag_name="flagged"
            )
        return run_on_mail_thread(
            self._toggle_message_flagged_unlocked,
            account_uid,
            folder_name,
            message_uid,
        )

    def set_messages_seen(
        self,
        account_uid: str,
        folder_name: str,
        message_uids: list[str],
        *,
        seen: bool,
    ) -> dict[str, Any]:
        if camel_helpers_enabled():
            return self._local_first_set_flags(
                account_uid,
                folder_name,
                message_uids,
                op_type="set_seen",
                seen=seen,
            )
        return run_on_mail_thread(
            self._set_messages_seen_unlocked,
            account_uid,
            folder_name,
            message_uids,
            seen=seen,
        )

    def set_messages_flagged(
        self,
        account_uid: str,
        folder_name: str,
        message_uids: list[str],
        *,
        flagged: bool,
    ) -> dict[str, Any]:
        if camel_helpers_enabled():
            return self._local_first_set_flags(
                account_uid,
                folder_name,
                message_uids,
                op_type="set_flagged",
                flagged=flagged,
            )
        return run_on_mail_thread(
            self._set_messages_flagged_unlocked,
            account_uid,
            folder_name,
            message_uids,
            flagged=flagged,
        )

    def toggle_messages_seen(
        self, account_uid: str, folder_name: str, message_uids: list[str]
    ) -> dict[str, Any]:
        if camel_helpers_enabled():
            return self._local_first_toggle_flags(
                account_uid, folder_name, message_uids, flag_name="seen"
            )
        return run_on_mail_thread(
            self._toggle_messages_seen_unlocked,
            account_uid,
            folder_name,
            message_uids,
        )

    def toggle_messages_flagged(
        self, account_uid: str, folder_name: str, message_uids: list[str]
    ) -> dict[str, Any]:
        if camel_helpers_enabled():
            return self._local_first_toggle_flags(
                account_uid, folder_name, message_uids, flag_name="flagged"
            )
        return run_on_mail_thread(
            self._toggle_messages_flagged_unlocked,
            account_uid,
            folder_name,
            message_uids,
        )

    def move_messages_to_trash(
        self,
        account_uid: str,
        folder_name: str,
        message_uids: list[str],
        *,
        message_rows: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        if camel_helpers_enabled():
            return self._local_first_transfer(
                account_uid,
                folder_name,
                message_uids,
                op_type="move_to_trash",
                destination_folder=None,
                message_rows=message_rows,
            )
        return run_on_mail_thread(
            self._move_messages_to_trash_unlocked,
            account_uid,
            folder_name,
            message_uids,
        )

    def archive_messages(
        self,
        account_uid: str,
        folder_name: str,
        message_uids: list[str],
        *,
        message_rows: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """Archive ``message_uids``.

        ``message_rows`` are the caller's list rows for these messages; Undo
        uses them to find the messages again after the move reached the
        server (#592). The UI process keeps no folder index with helpers on.
        """
        if camel_helpers_enabled():
            return self._local_first_transfer(
                account_uid,
                folder_name,
                message_uids,
                op_type="archive",
                destination_folder=None,
                message_rows=message_rows,
            )
        return run_on_mail_thread(
            self._archive_messages_unlocked,
            account_uid,
            folder_name,
            message_uids,
        )

    def move_messages(
        self,
        account_uid: str,
        source_folder: str,
        destination_folder: str,
        message_uids: list[str],
        *,
        message_rows: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        if camel_helpers_enabled():
            return self._local_first_transfer(
                account_uid,
                source_folder,
                message_uids,
                op_type="move_to_folder",
                destination_folder=destination_folder,
                message_rows=message_rows,
            )
        return run_on_mail_thread(
            self._move_messages_unlocked,
            account_uid,
            source_folder,
            destination_folder,
            message_uids,
        )

    def move_messages_immediate(
        self,
        account_uid: str,
        source_folder: str,
        destination_folder: str,
        message_uids: list[str],
    ) -> dict[str, Any]:
        """Execute a real MOVE without local-first queueing (#499 undo)."""
        if camel_helpers_enabled():
            result = self._camel_helper_call(
                "move_messages_immediate",
                account_uid,
                [account_uid, source_folder, destination_folder, message_uids],
                timeout=180.0,
            )
            return result if isinstance(result, dict) else {}
        return run_on_mail_thread(
            self._move_messages_unlocked,
            account_uid,
            source_folder,
            destination_folder,
            message_uids,
        )

    def cancel_queued_transfers(
        self,
        account_uid: str,
        folder_name: str,
        message_uids: list[str],
    ) -> dict[str, Any]:
        """Cancel unflushed transfer UIDs and restore them to the folder index (#499)."""
        uids = [str(uid) for uid in message_uids if uid]
        if not uids:
            return {
                "cancelled_uids": [],
                "in_flight_uids": [],
                "source_folder_unread": -1,
                "source_folder_total": -1,
            }
        stripped = remove_uids_from_queued_operations(
            account_uid,
            folder_name,
            uids,
            skip_ids=set(self._flushing_queue_ids),
        )
        cancelled = list(stripped.get("cancelled_uids") or [])
        in_flight = list(stripped.get("in_flight_uids") or [])
        if not cancelled:
            return {
                "cancelled_uids": [],
                "in_flight_uids": in_flight,
                "source_folder_unread": -1,
                "source_folder_total": -1,
            }
        self._clear_pending_local_removals(account_uid, folder_name, cancelled)
        if camel_helpers_enabled():
            result = self._camel_helper_call(
                "restore_cancelled_transfer_messages",
                account_uid,
                [account_uid, folder_name, cancelled],
                timeout=60.0,
            )
            restored = result if isinstance(result, dict) else {}
            # Mirror helper folder-index onto this process so list reload works.
            messages = list(restored.get("messages") or [])
            unread = int(restored.get("source_folder_unread") or -1)
            total = int(restored.get("source_folder_total") or -1)
            if messages or unread >= 0 or total >= 0:
                self._apply_restored_folder_messages(
                    account_uid, folder_name, messages, unread=unread, total=total
                )
            return {
                "cancelled_uids": cancelled,
                "in_flight_uids": in_flight,
                "source_folder_unread": unread,
                "source_folder_total": total,
            }
        restored = run_on_mail_thread(
            self._restore_cancelled_transfer_messages_unlocked,
            account_uid,
            folder_name,
            cancelled,
        )
        return {
            "cancelled_uids": cancelled,
            "in_flight_uids": in_flight,
            "source_folder_unread": int(
                (restored or {}).get("source_folder_unread") or -1
            ),
            "source_folder_total": int(
                (restored or {}).get("source_folder_total") or -1
            ),
        }

    def restore_cancelled_transfer_messages(
        self,
        account_uid: str,
        folder_name: str,
        message_uids: list[str],
    ) -> dict[str, Any]:
        """Helper entry: rebuild cancelled UIDs into the folder index from Camel."""
        if is_mail_io_thread():
            return self._restore_cancelled_transfer_messages_unlocked(
                account_uid, folder_name, message_uids
            )
        return get_mail_io_thread().run_sync(
            self._restore_cancelled_transfer_messages_unlocked,
            account_uid,
            folder_name,
            message_uids,
        )

    def restore_moved_messages(
        self,
        account_uid: str,
        source_folder: str,
        destination_folder: str,
        messages: list[dict[str, Any]],
    ) -> dict[str, Any]:
        """Move already-moved messages back when their new UIDs are unknown (#592).

        ``messages`` are the folder-index rows captured at move time. The
        messages are found again in ``destination_folder`` and moved back to
        ``source_folder``. The result is shaped like a reverse move (source is
        ``destination_folder``) plus ``restored_count`` and ``missing_count``.
        """
        if camel_helpers_enabled():
            result = self._camel_helper_call(
                "restore_moved_messages",
                account_uid,
                [account_uid, source_folder, destination_folder, list(messages)],
                timeout=180.0,
            )
            restored = result if isinstance(result, dict) else {}
            rows = list(restored.get("messages") or [])
            unread = _int_or_unknown(restored.get("destination_folder_unread"))
            total = _int_or_unknown(restored.get("destination_folder_total"))
            if rows or unread >= 0 or total >= 0:
                # Mirror the helper's folder-index so the list shows them.
                self._apply_restored_folder_messages(
                    account_uid, source_folder, rows, unread=unread, total=total
                )
            return restored
        return run_on_mail_thread(
            self._restore_moved_messages_unlocked,
            account_uid,
            source_folder,
            destination_folder,
            messages,
        )

    def _restore_moved_messages_unlocked(
        self,
        account_uid: str,
        source_folder: str,
        destination_folder: str,
        messages: list[dict[str, Any]],
    ) -> dict[str, Any]:
        rows = [dict(message) for message in messages if isinstance(message, dict)]
        if self._transfer_backend_unlocked(account_uid) == "microsoft365":
            return self._restore_moved_messages_graph_unlocked(
                account_uid, source_folder, destination_folder, rows
            )
        return self._restore_moved_messages_camel_unlocked(
            account_uid, source_folder, destination_folder, rows
        )

    def _restore_moved_messages_graph_unlocked(
        self,
        account_uid: str,
        source_folder: str,
        destination_folder: str,
        rows: list[dict[str, Any]],
    ) -> dict[str, Any]:
        """Find the messages with Graph and move them back with Graph (#592).

        Camel would have to refresh the destination (often a large Archive) to
        learn the new ids, which hangs the helper (#549).
        """
        token = self._get_oauth2_access_token_for_account_unlocked(account_uid)
        if not token:
            raise RuntimeError("Could not undo: not signed in to the server")
        send = graph_messages.make_graph_sender(token)
        dest_id = graph_messages.resolve_folder_id(send, destination_folder)
        source_id = graph_messages.resolve_folder_id(send, source_folder)
        found = graph_messages.find_messages(send, dest_id, rows)
        restored_rows: list[dict[str, Any]] = []
        removed_dest_ids: list[str] = []
        for offset in sorted(found):
            dest_graph_id = found[offset]
            try:
                new_id = graph_messages.move_message(send, dest_graph_id, source_id)
            except graph_messages.GraphRequestError:
                log.warning("Graph move back failed during Undo", exc_info=True)
                continue
            row = dict(rows[offset])
            row["uid"] = new_id
            row.pop("moved_provisional", None)
            restored_rows.append(row)
            removed_dest_ids.append(dest_graph_id)
        if restored_rows and not is_heavy_folder_name(source_folder):
            # Let Camel learn the new ids so the restored rows open normally.
            try:
                folder = self._require_folder_unlocked(account_uid, source_folder)
            except Exception:
                log.debug("Could not open %s after Undo", source_folder, exc_info=True)
            else:
                self._refresh_destination_folder_bounded_unlocked(
                    folder, timeout=_TRANSFER_DEST_REFRESH_TIMEOUT_SECONDS
                )
        return self._finish_restore_unlocked(
            account_uid,
            source_folder,
            destination_folder,
            restored_rows,
            removed_dest_ids,
            requested=len(rows),
        )

    def _restore_moved_messages_camel_unlocked(
        self,
        account_uid: str,
        source_folder: str,
        destination_folder: str,
        rows: list[dict[str, Any]],
    ) -> dict[str, Any]:
        """Find the messages in the destination summary and MOVE them back (#592)."""
        if not rows:
            return self._finish_restore_unlocked(
                account_uid, source_folder, destination_folder, [], [], requested=0
            )
        backend = self._transfer_backend_unlocked(account_uid)
        dest = self._require_folder_unlocked(account_uid, destination_folder)
        # The moved messages must be in the local summary to be found.
        self._refresh_destination_folder_bounded_unlocked(
            dest, timeout=_UNDO_DEST_REFRESH_TIMEOUT_SECONDS
        )
        dest_uids = self._find_moved_uids_in_folder_unlocked(
            dest, rows, uid_limit=None, backend=backend or None
        )
        if not dest_uids:
            return self._finish_restore_unlocked(
                account_uid,
                source_folder,
                destination_folder,
                [],
                [],
                requested=len(rows),
            )
        result = self._move_messages_unlocked(
            account_uid, destination_folder, source_folder, dest_uids
        )
        moved = len(result.get("moved_uids") or [])
        result = dict(result)
        result["restored_count"] = moved
        result["missing_count"] = max(0, len(rows) - moved)
        return result

    def _finish_restore_unlocked(
        self,
        account_uid: str,
        source_folder: str,
        destination_folder: str,
        restored_rows: list[dict[str, Any]],
        removed_dest_uids: list[str],
        *,
        requested: int,
    ) -> dict[str, Any]:
        """Patch both folder indexes after a Graph restore; build the result."""
        unread, total = self._merge_restored_messages_into_folder_cache_unlocked(
            account_uid, source_folder, restored_rows
        )
        dest_unread = dest_total = -1
        if removed_dest_uids:
            cached = self._folder_indexes.get((account_uid, destination_folder))
            if cached is None:
                disk = folder_index_cache.load(account_uid, destination_folder)
                if disk is not None:
                    dest_unread, dest_total = int(disk[1]), int(disk[2])
            else:
                dest_unread, dest_total = cached.unread, cached.total
            restored_unread = sum(
                1
                for row in restored_rows
                if not (row.get("flags") or {}).get("seen", False)
            )
            if dest_unread >= 0:
                dest_unread = max(0, dest_unread - restored_unread)
            if dest_total >= 0:
                dest_total = max(0, dest_total - len(removed_dest_uids))
            self._remove_messages_from_cache(
                account_uid,
                destination_folder,
                removed_dest_uids,
                dest_unread,
                dest_total,
            )
        restored_uids = [str(row.get("uid") or "") for row in restored_rows]

        def known(count: int) -> int | None:
            # None: the UI leaves the sidebar count alone.
            return count if count >= 0 else None

        return {
            "moved_uids": list(removed_dest_uids),
            "destination_uids": restored_uids,
            "messages": restored_rows,
            "source_folder": destination_folder,
            "source_folder_unread": known(dest_unread),
            "source_folder_total": known(dest_total),
            "destination_folder": source_folder,
            "destination_folder_unread": known(unread),
            "destination_folder_total": known(total),
            "restored_count": len(restored_rows),
            "missing_count": max(0, requested - len(restored_rows)),
        }

    def mark_message_read(
        self, account_uid: str, folder_name: str, message_uid: str
    ) -> tuple[int, int]:
        if camel_helpers_enabled():
            result = self._camel_helper_call(
                "mark_message_read",
                account_uid,
                [account_uid, folder_name, message_uid],
            )
            if isinstance(result, (list, tuple)) and len(result) == 2:
                return int(result[0]), int(result[1])
            return (-1, -1)
        return run_on_mail_thread(
            self._mark_message_read_unlocked,
            account_uid,
            folder_name,
            message_uid,
        )

    def read_message_async(
        self,
        account_uid: str,
        folder_name: str,
        message_uid: str,
        *,
        mark_seen: bool = True,
        on_done: Callable[[Any, BaseException | None], Any],
        queue: Literal["interactive", "front", "background"] = "front",
    ) -> None:
        self.run_job_async(
            "read_message",
            self.read_message,
            account_uid,
            folder_name,
            message_uid,
            mark_seen=mark_seen,
            queue=queue,
            on_done=on_done,
        )

    def read_attachment_data_async(
        self,
        account_uid: str,
        folder_name: str,
        message_uid: str,
        attachment_index: int,
        *,
        on_done: Callable[[Any, BaseException | None], Any],
    ) -> None:
        self.run_job_async(
            "read_attachment_data",
            self.read_attachment_data,
            account_uid,
            folder_name,
            message_uid,
            attachment_index,
            on_done=on_done,
        )

    def read_compose_attachments_async(
        self,
        account_uid: str,
        folder_name: str,
        message_uid: str,
        *,
        on_done: Callable[[Any, BaseException | None], Any],
    ) -> None:
        self.run_job_async(
            "read_compose_attachments",
            self.read_compose_attachments,
            account_uid,
            folder_name,
            message_uid,
            on_done=on_done,
        )

    def save_draft_async(
        self,
        *args: Any,
        on_done: Callable[[Any, BaseException | None], Any],
        **kwargs: Any,
    ) -> None:
        self.run_job_async(
            "save_draft", self.save_draft, *args, on_done=on_done, **kwargs
        )

    def move_messages_async(
        self,
        account_uid: str,
        source_folder: str,
        destination_folder: str,
        message_uids: list[str],
        *,
        on_done: Callable[[Any, BaseException | None], Any],
    ) -> None:
        self.run_job_async(
            "move_messages",
            self.move_messages,
            account_uid,
            source_folder,
            destination_folder,
            message_uids,
            on_done=on_done,
        )

    def archive_messages_async(
        self,
        account_uid: str,
        folder_name: str,
        message_uids: list[str],
        *,
        on_done: Callable[[Any, BaseException | None], Any],
    ) -> None:
        self.run_job_async(
            "archive_messages",
            self.archive_messages,
            account_uid,
            folder_name,
            message_uids,
            on_done=on_done,
        )

    def move_messages_to_trash_async(
        self,
        account_uid: str,
        folder_name: str,
        message_uids: list[str],
        *,
        on_done: Callable[[Any, BaseException | None], Any],
    ) -> None:
        self.run_job_async(
            "move_messages_to_trash",
            self.move_messages_to_trash,
            account_uid,
            folder_name,
            message_uids,
            on_done=on_done,
        )

    def get_folder_stats_async(
        self,
        account_uid: str,
        folder_name: str,
        *,
        on_done: Callable[[Any, BaseException | None], Any],
    ) -> None:
        self.run_job_async(
            "get_folder_stats",
            self.get_folder_stats,
            account_uid,
            folder_name,
            on_done=on_done,
        )

    def get_account_folder_stats_async(
        self,
        account_uid: str,
        *,
        on_done: Callable[[Any, BaseException | None], Any],
        queue: Literal["interactive", "front", "background"] = "interactive",
    ) -> None:
        self.run_job_async(
            "get_account_folder_stats",
            self.get_account_folder_stats,
            account_uid,
            queue=queue,
            on_done=on_done,
        )

    def flush_send_queue_async(
        self,
        *,
        force: bool = False,
        on_done: Callable[[Any, BaseException | None], Any],
    ) -> None:
        self.run_job_async(
            "flush_send_queue",
            self.flush_send_queue,
            force=force,
            on_done=on_done,
        )

    def toggle_message_seen_async(
        self,
        account_uid: str,
        folder_name: str,
        message_uid: str,
        *,
        on_done: Callable[[Any, BaseException | None], Any],
    ) -> None:
        self.run_job_async(
            "toggle_message_seen",
            self.toggle_message_seen,
            account_uid,
            folder_name,
            message_uid,
            on_done=on_done,
        )

    def toggle_message_flagged_async(
        self,
        account_uid: str,
        folder_name: str,
        message_uid: str,
        *,
        on_done: Callable[[Any, BaseException | None], Any],
    ) -> None:
        self.run_job_async(
            "toggle_message_flagged",
            self.toggle_message_flagged,
            account_uid,
            folder_name,
            message_uid,
            on_done=on_done,
        )

    def set_messages_seen_async(
        self,
        account_uid: str,
        folder_name: str,
        message_uids: list[str],
        *,
        seen: bool,
        on_done: Callable[[Any, BaseException | None], Any],
    ) -> None:
        self.run_job_async(
            "set_messages_seen",
            self.set_messages_seen,
            account_uid,
            folder_name,
            message_uids,
            seen=seen,
            on_done=on_done,
        )

    def set_messages_flagged_async(
        self,
        account_uid: str,
        folder_name: str,
        message_uids: list[str],
        *,
        flagged: bool,
        on_done: Callable[[Any, BaseException | None], Any],
    ) -> None:
        self.run_job_async(
            "set_messages_flagged",
            self.set_messages_flagged,
            account_uid,
            folder_name,
            message_uids,
            flagged=flagged,
            on_done=on_done,
        )

    def list_folders_async(
        self,
        account_uid: str,
        *,
        cancellable: Gio.Cancellable | None = None,
        on_done: Callable[[Any, BaseException | None], Any],
        queue: Literal["interactive", "front", "background"] = "background",
    ) -> None:
        self.run_job_async(
            "list_folders",
            self.list_folders,
            account_uid,
            cancellable=cancellable,
            queue=queue,
            on_done=on_done,
        )

    def list_messages_async(
        self,
        account_uid: str,
        folder_name: str,
        limit: int = DEFAULT_MESSAGE_PAGE_SIZE,
        *,
        on_done: Callable[[Any, BaseException | None], Any],
        queue: Literal["interactive", "front", "background"] = "interactive",
    ) -> None:
        self.run_job_async(
            "list_messages",
            self.list_messages,
            account_uid,
            folder_name,
            limit,
            queue=queue,
            on_done=on_done,
        )

    def continue_heavy_folder_index_async(
        self,
        account_uid: str,
        folder_name: str,
        *,
        cursor: dict[str, Any] | None = None,
        allow_refresh: bool = True,
        on_progress: Callable[[Any], None] | None = None,
        on_done: Callable[[Any, BaseException | None], Any],
        queue: Literal["interactive", "front", "background"] = "background",
    ) -> None:
        self.run_job_async(
            "continue_heavy_folder_index",
            self.continue_heavy_folder_index,
            account_uid,
            folder_name,
            cursor=cursor,
            allow_refresh=allow_refresh,
            on_progress=on_progress,
            queue=queue,
            on_done=on_done,
        )

    def _move_messages_unlocked(
        self,
        account_uid: str,
        source_folder: str,
        destination_folder: str,
        message_uids: list[str],
    ) -> dict[str, Any]:
        store = self._store_for_transfer_unlocked(account_uid)
        dest = store.get_folder_sync(destination_folder, 0, None)
        if dest is None:
            raise ValueError(f"Folder not found: {destination_folder}")
        return self._transfer_messages_unlocked(
            account_uid, source_folder, message_uids, dest, op_type="move_to_folder"
        )

    def _goa_credentials_ready_for_read_unlocked(self, account_uid: str) -> bool:
        """Return False when GOA cannot mint a token (skip Graph, try cache)."""
        source = self.registry.ref_source(account_uid)
        if source is None:
            return True
        # GOA extension is on the collection parent, not the Mail Account (#478).
        if not source_uses_goa(self.registry, source):
            return True
        outcome = ensure_goa_credentials(self.registry, source, None)
        if outcome == "ok":
            self._apply_goa_ensure_outcome(account_uid, outcome)
            return True
        if outcome == "failed":
            self._apply_goa_ensure_outcome(account_uid, outcome)
            return False
        # cancelled: do not treat as auth-dead (#168 / #478)
        return False

    def _allow_network_unlocked(self, account_uid: str) -> bool:
        """Return False when Graph must not be contacted (airplane, offline, or dead GOA)."""
        if not self.account_may_contact_server(account_uid):
            return False
        return self._goa_credentials_ready_for_read_unlocked(account_uid)

    def _allow_online_store_unlocked(self, account_uid: str) -> bool:
        """Like ``_allow_network_unlocked``, but Graph is allowed while flushing."""
        if self._flushing_operation_queue:
            return True
        return self._allow_network_unlocked(account_uid)

    def _store_for_transfer_unlocked(self, account_uid: str) -> Camel.Store:
        return self._get_store_unlocked(
            account_uid,
            allow_online=self._allow_online_store_unlocked(account_uid),
        )

    def _folders_for_transfer_unlocked(self, account_uid: str) -> list[dict]:
        if self._allow_online_store_unlocked(account_uid):
            return self._list_folders_unlocked(account_uid)
        with self._lock:
            cached = self._folder_tree_cache.get(account_uid)
        if cached is not None:
            return list(cached)
        return self._list_folders_from_local_store_unlocked(account_uid) or []

    def _message_result_from_mime(
        self,
        account_uid: str,
        folder_name: str,
        folder: Camel.Folder,
        mime: Any,
        *,
        actual_uid: str,
        requested_uid: str,
        info: Any,
    ) -> dict:
        """Reader result dict for *mime*: headers, bodies, attachments, invite.

        Shared by the serialized read and the lock-free cached read (#549), so
        both produce the same dict for the same message. Reads local state
        only; it never contacts the server.
        """
        from .helpers import (
            enrich_message_dict_from_mime,
            extract_attachments,
            extract_inline_images,
            extract_message_bodies,
            has_visible_attachments,
        )

        if info:
            result = message_info_to_dict(
                info, backend=self._backend_for_account(account_uid)
            )
        else:
            index_row = self._folder_index_row(
                account_uid, folder_name, actual_uid
            )
            if index_row is None and actual_uid != requested_uid:
                index_row = self._folder_index_row(
                    account_uid, folder_name, requested_uid
                )
            result = (
                dict(index_row) if index_row is not None else {"uid": actual_uid}
            )
        result["uid"] = actual_uid
        if actual_uid != requested_uid:
            result["_previous_uid"] = requested_uid
        enrich_message_dict_from_mime(result, mime)
        bodies = extract_message_bodies(mime)
        if not (bodies.get("plain") or bodies.get("html")):
            file_mime = self._try_message_from_cache_file(
                folder, camel_uid_to_api(actual_uid)
            )
            if file_mime is not None:
                mime = file_mime
                enrich_message_dict_from_mime(result, mime)
                bodies = extract_message_bodies(mime)
        if not (bodies.get("plain") or bodies.get("html")):
            path = self._first_cached_rfc822_path(
                folder, camel_uid_to_api(actual_uid)
            )
            if path:
                try:
                    with open(path, "rb") as handle:
                        raw = handle.read()
                except OSError:
                    raw = b""
                if raw:
                    from .helpers import extract_message_bodies_from_bytes

                    bodies = extract_message_bodies_from_bytes(raw)
        # Empty extracted body still displays (#377); local MIME is not "uncached" (#432).
        result["body_plain"] = bodies["plain"]
        result["body_html"] = bodies["html"]
        attachments = extract_attachments(mime)
        result["attachments"] = attachments
        visible = has_visible_attachments(attachments)
        result.setdefault("flags", {})["attachments"] = visible
        self._update_cached_message_flags(
            account_uid, folder_name, actual_uid, attachments=visible
        )
        result["inline_images"] = extract_inline_images(mime)
        invite = self._calendar_invite_for_mime(
            mime,
            attachments=result["attachments"],
            bodies=bodies,
            subject=result.get("subject"),
        )
        if invite is not None:
            result["calendar_invite"] = invite
        if not result.get("message_id") and hasattr(mime, "get_message_id"):
            result["message_id"] = mime.get_message_id()
        if hasattr(mime, "get_header"):
            in_reply_to = mime.get_header("In-Reply-To")
            if in_reply_to:
                result["in_reply_to"] = normalize_references_header(in_reply_to)
            references = mime.get_header("References")
            if references:
                result["references"] = normalize_references_header(references)
        return result

    def read_cached_message(
        self,
        account_uid: str,
        folder_name: str,
        message_uid: str,
        *,
        mark_seen: bool = True,
    ) -> dict | None:
        """Read a message from the local cache only, or ``None`` (#549).

        Runs in the helper on a side-channel request, without the helper's
        call lock and without the mail I/O thread, so a cached message opens
        while a long server call (queue flush, folder refresh) is running. It
        needs a folder this process already opened, uses Camel's on-disk copy
        only, never contacts the server, and never changes state: when the
        message is unread it sets ``needs_mark_seen`` and the UI marks it
        through the normal local-first flag path.
        """
        folder = self._registered_open_folder(account_uid, folder_name)
        if folder is None:
            return None
        mime = self._try_message_cached(folder, camel_uid_to_api(message_uid))
        if mime is None:
            return None
        info = folder_get_message_info(folder, message_uid)
        was_unread = info is not None and not (
            info.get_flags() & Camel.MessageFlags.SEEN
        )
        result = self._message_result_from_mime(
            account_uid,
            folder_name,
            folder,
            mime,
            actual_uid=message_uid,
            requested_uid=message_uid,
            info=info,
        )
        if was_unread and mark_seen:
            result["needs_mark_seen"] = True
        return result

    def _read_message_unlocked(
        self,
        account_uid: str,
        folder_name: str,
        message_uid: str,
        *,
        mark_seen: bool = True,
    ) -> dict:
        allow_network = self._allow_network_unlocked(account_uid)
        folder = self._open_folder_for_message_read_unlocked(
            account_uid,
            folder_name,
            message_uid,
            allow_online=allow_network,
        )
        if not self.account_may_contact_server(account_uid):
            allow_network = False

        info = folder_get_message_info(folder,message_uid)
        was_unread = info is not None and not (
            info.get_flags() & Camel.MessageFlags.SEEN
        )

        mime = self._get_message_mime_sync(
            folder,
            account_uid,
            folder_name,
            message_uid,
            allow_network=allow_network,
        )
        actual_uid = self._recovered_read_uid or message_uid
        if actual_uid != message_uid:
            remapped_info = folder_get_message_info(folder, actual_uid)
            if remapped_info is not None:
                info = remapped_info
                was_unread = not (
                    info.get_flags() & Camel.MessageFlags.SEEN
                )

        result = self._message_result_from_mime(
            account_uid,
            folder_name,
            folder,
            mime,
            actual_uid=actual_uid,
            requested_uid=message_uid,
            info=info,
        )

        # Empty extracted body still displays in the reader (#377); #341 stubs already raised.
        # Flag persistence queues instead of calling the server while the gate
        # is closed (_allow_online_store_unlocked, #519).
        if was_unread and mark_seen:
            try:
                unread, total = self._mark_message_seen_unlocked(
                    folder, account_uid, folder_name, actual_uid
                )
                result.setdefault("flags", {})["seen"] = True
                result["folder_unread"] = unread
                result["folder_total"] = total
            except Exception as exc:
                if is_sign_in_required_error(exc):
                    self.set_account_connect_health(account_uid, "needs_sign_in")
                log_mail_error(log, "Mark-seen sync failed", exc)
                # Local \\Seen may already be set; do not discard the read result.
                result.setdefault("flags", {})["seen"] = True
                result["folder_unread"] = folder_get_unread_count(folder)
                result["folder_total"] = folder.get_message_count()

        return result

    @staticmethod
    def _calendar_invite_for_mime(
        mime: Any,
        *,
        attachments: list[dict],
        bodies: dict[str, str | None],
        subject: str | None,
    ) -> dict | None:
        from .calendar_invite import looks_like_calendar_attachment, merge_invite_details
        from .helpers import get_attachment_data

        ics_text = None
        attachment_index = None
        preferred_index = None
        for meta in attachments:
            mime_type = meta.get("mime_type")
            filename = meta.get("filename")
            if not looks_like_calendar_attachment(
                mime_type if isinstance(mime_type, str) else None,
                filename if isinstance(filename, str) else None,
            ):
                continue
            index = meta.get("index")
            if not isinstance(index, int):
                continue
            try:
                _name, data = get_attachment_data(mime, index)
            except Exception:
                continue
            if not data:
                continue
            text = data.decode("utf-8", errors="replace")
            method = str(meta.get("calendar_method") or "")
            if preferred_index is None:
                ics_text = text
                attachment_index = index
                preferred_index = index
            if method.upper() == "REQUEST" or "METHOD:REQUEST" in text.upper():
                ics_text = text
                attachment_index = index
                break
        return merge_invite_details(
            subject=subject if isinstance(subject, str) else None,
            ics_text=ics_text,
            body_plain=bodies.get("plain"),
            body_html=bodies.get("html"),
            attachment_index=attachment_index,
        )

    def _read_attachment_data_unlocked(
        self,
        account_uid: str,
        folder_name: str,
        message_uid: str,
        attachment_index: int,
    ) -> tuple[str, bytes]:
        from .helpers import get_attachment_data

        allow_network = self._allow_network_unlocked(account_uid)
        folder = self._open_folder_unlocked(
            account_uid, folder_name, allow_online=allow_network
        )
        if folder is None:
            raise ValueError(f"Folder not found: {folder_name}")

        mime = self._get_message_mime_sync(
            folder,
            account_uid,
            folder_name,
            message_uid,
            allow_network=allow_network,
        )

        return get_attachment_data(mime, attachment_index)

    def _read_compose_attachments_unlocked(
        self,
        account_uid: str,
        folder_name: str,
        message_uid: str,
    ) -> list[ComposeAttachment]:
        allow_network = self._allow_network_unlocked(account_uid)
        folder = self._open_folder_unlocked(
            account_uid, folder_name, allow_online=allow_network
        )
        if folder is None:
            raise ValueError(f"Folder not found: {folder_name}")

        mime = self._get_message_mime_sync(
            folder,
            account_uid,
            folder_name,
            message_uid,
            allow_network=allow_network,
        )
        return read_compose_attachments_from_message(mime)

    def _mark_message_read_unlocked(
        self, account_uid: str, folder_name: str, message_uid: str
    ) -> tuple[int, int]:
        folder = self._require_folder_unlocked(account_uid, folder_name)

        info = folder_get_message_info(folder,message_uid)
        if info is None:
            raise ValueError(f"Message not found: {message_uid}")

        if info.get_flags() & Camel.MessageFlags.SEEN:
            return folder_get_unread_count(folder), folder.get_message_count()

        return self._mark_message_seen_unlocked(
            folder, account_uid, folder_name, message_uid
        )

    def _mark_message_seen_unlocked(
        self,
        folder: Camel.Folder,
        account_uid: str,
        folder_name: str,
        message_uid: str,
    ) -> tuple[int, int]:
        return _mark_message_seen(
            folder,
            message_uid,
            on_seen_changed=lambda seen: self._update_cached_message_flags(
                account_uid, folder_name, message_uid, seen=seen
            ),
            update_folder_counts=lambda unread, total: (
                self._update_cached_folder_counts(
                    account_uid, folder_name, unread, total
                )
            ),
            persist_uids=lambda uids: self._persist_message_flag_changes_unlocked(
                account_uid, folder, uids, op_type="set_seen", seen=True
            ),
        )

    def _toggle_message_seen_unlocked(
        self, account_uid: str, folder_name: str, message_uid: str
    ) -> dict[str, Any]:
        folder = self._require_folder_unlocked(account_uid, folder_name)
        info = folder_get_message_info(folder,message_uid)
        if info is None:
            raise ValueError(f"Message not found: {message_uid}")

        currently_seen = bool(info.get_flags() & Camel.MessageFlags.SEEN)
        new_seen = not currently_seen
        flag_value = Camel.MessageFlags.SEEN if new_seen else 0
        changed = self._apply_message_flags_unlocked(
            folder,
            account_uid,
            folder_name,
            message_uid,
            Camel.MessageFlags.SEEN,
            flag_value,
        )
        unread = folder_get_unread_count(folder)
        total = folder.get_message_count()
        self._update_cached_folder_counts(account_uid, folder_name, unread, total)
        queued = False
        if changed:
            queued = self._persist_message_flag_changes_unlocked(
                account_uid,
                folder,
                [message_uid],
                op_type="set_seen",
                seen=new_seen,
            )
        result = {
            "flags": {"seen": new_seen},
            "folder_unread": unread,
            "folder_total": total,
            "queued": queued,
        }
        self._mirror_flag_result_to_folder_caches(
            account_uid, folder_name, result, message_uid=message_uid
        )
        return result

    def _toggle_message_flagged_unlocked(
        self, account_uid: str, folder_name: str, message_uid: str
    ) -> dict[str, Any]:
        folder = self._require_folder_unlocked(account_uid, folder_name)
        info = folder_get_message_info(folder,message_uid)
        if info is None:
            raise ValueError(f"Message not found: {message_uid}")

        backend = self._backend_for_account(account_uid)
        currently_flagged = _message_info_is_flagged(info, backend=backend)
        new_flagged = not currently_flagged
        changed = self._apply_message_flagged_unlocked(
            folder,
            account_uid,
            folder_name,
            message_uid,
            new_flagged,
            backend=backend,
        )
        queued = False
        if changed:
            queued = self._persist_message_flag_changes_unlocked(
                account_uid,
                folder,
                [message_uid],
                op_type="set_flagged",
                flagged=new_flagged,
            )
        result = {"flags": {"flagged": new_flagged}, "queued": queued}
        self._mirror_flag_result_to_folder_caches(
            account_uid, folder_name, result, message_uid=message_uid
        )
        return result

    def _set_messages_seen_unlocked(
        self,
        account_uid: str,
        folder_name: str,
        message_uids: list[str],
        *,
        seen: bool,
    ) -> dict[str, Any]:
        folder = self._require_folder_unlocked(account_uid, folder_name)
        updates: list[dict[str, Any]] = []
        changed_uids: list[str] = []
        for message_uid in message_uids:
            info = folder_get_message_info(folder,message_uid)
            if info is None:
                continue
            currently_seen = bool(info.get_flags() & Camel.MessageFlags.SEEN)
            if currently_seen == seen:
                updates.append({"uid": message_uid, "flags": {"seen": seen}})
                continue
            flag_value = Camel.MessageFlags.SEEN if seen else 0
            if self._apply_message_flags_unlocked(
                folder,
                account_uid,
                folder_name,
                message_uid,
                Camel.MessageFlags.SEEN,
                flag_value,
            ):
                changed_uids.append(message_uid)
            updates.append({"uid": message_uid, "flags": {"seen": seen}})
        queued = False
        if changed_uids:
            queued = self._persist_message_flag_changes_unlocked(
                account_uid,
                folder,
                changed_uids,
                op_type="set_seen",
                seen=seen,
            )
        unread = folder_get_unread_count(folder)
        total = folder.get_message_count()
        self._update_cached_folder_counts(account_uid, folder_name, unread, total)
        result = {
            "updates": updates,
            "folder_unread": unread,
            "folder_total": total,
            "queued": queued,
        }
        # Local-first may have already applied flags; still STORE on flush (#462).
        # Skip UIDs Camel no longer has — force-STORE on vanished RestIds
        # ErrorItemNotFound-spams and stalls the whole queue (#503).
        if (
            self._flushing_operation_queue
            and message_uids
            and not changed_uids
        ):
            present = [
                uid
                for uid in message_uids
                if folder_get_message_info(folder, uid) is not None
            ]
            if present:
                self._persist_message_flag_changes_unlocked(
                    account_uid,
                    folder,
                    present,
                    op_type="set_seen",
                    seen=seen,
                )
            result["queued"] = False
        self._mirror_flag_result_to_folder_caches(account_uid, folder_name, result)
        return result

    def _set_messages_flagged_unlocked(
        self,
        account_uid: str,
        folder_name: str,
        message_uids: list[str],
        *,
        flagged: bool,
    ) -> dict[str, Any]:
        folder = self._require_folder_unlocked(account_uid, folder_name)
        backend = self._backend_for_account(account_uid)
        updates: list[dict[str, Any]] = []
        changed_uids: list[str] = []
        for message_uid in message_uids:
            info = folder_get_message_info(folder,message_uid)
            if info is None:
                continue
            currently_flagged = _message_info_is_flagged(info, backend=backend)
            if currently_flagged == flagged:
                updates.append({"uid": message_uid, "flags": {"flagged": flagged}})
                continue
            if self._apply_message_flagged_unlocked(
                folder,
                account_uid,
                folder_name,
                message_uid,
                flagged,
                backend=backend,
            ):
                changed_uids.append(message_uid)
            updates.append({"uid": message_uid, "flags": {"flagged": flagged}})
        queued = False
        if changed_uids:
            queued = self._persist_message_flag_changes_unlocked(
                account_uid,
                folder,
                changed_uids,
                op_type="set_flagged",
                flagged=flagged,
            )
        result = {"updates": updates, "queued": queued}
        if (
            self._flushing_operation_queue
            and message_uids
            and not changed_uids
        ):
            present = [
                uid
                for uid in message_uids
                if folder_get_message_info(folder, uid) is not None
            ]
            if present:
                self._persist_message_flag_changes_unlocked(
                    account_uid,
                    folder,
                    present,
                    op_type="set_flagged",
                    flagged=flagged,
                )
            result["queued"] = False
        self._mirror_flag_result_to_folder_caches(account_uid, folder_name, result)
        return result

    def _toggle_messages_seen_unlocked(
        self, account_uid: str, folder_name: str, message_uids: list[str]
    ) -> dict[str, Any]:
        folder = self._require_folder_unlocked(account_uid, folder_name)
        updates: list[dict[str, Any]] = []
        changed_uids: list[str] = []
        for message_uid in message_uids:
            info = folder_get_message_info(folder,message_uid)
            if info is None:
                continue
            currently_seen = bool(info.get_flags() & Camel.MessageFlags.SEEN)
            new_seen = not currently_seen
            flag_value = Camel.MessageFlags.SEEN if new_seen else 0
            if self._apply_message_flags_unlocked(
                folder,
                account_uid,
                folder_name,
                message_uid,
                Camel.MessageFlags.SEEN,
                flag_value,
            ):
                changed_uids.append(message_uid)
            updates.append({"uid": message_uid, "flags": {"seen": new_seen}})
        queued = False
        if changed_uids:
            if not self._allow_online_store_unlocked(account_uid):
                for item in updates:
                    uid = item.get("uid")
                    if uid not in changed_uids:
                        continue
                    flags = item.get("flags") or {}
                    if "seen" not in flags:
                        continue
                    self._queue_flag_operation_unlocked(
                        account_uid,
                        folder_name,
                        [str(uid)],
                        op_type="set_seen",
                        seen=bool(flags["seen"]),
                    )
                queued = True
            else:
                queued = self._persist_message_flag_changes_unlocked(
                    account_uid,
                    folder,
                    changed_uids,
                    op_type="set_seen",
                    seen=bool(updates[0].get("flags", {}).get("seen"))
                    if updates
                    else True,
                )
        unread = folder_get_unread_count(folder)
        total = folder.get_message_count()
        self._update_cached_folder_counts(account_uid, folder_name, unread, total)
        result = {
            "updates": updates,
            "folder_unread": unread,
            "folder_total": total,
            "queued": queued,
        }
        self._mirror_flag_result_to_folder_caches(account_uid, folder_name, result)
        return result

    def _toggle_messages_flagged_unlocked(
        self, account_uid: str, folder_name: str, message_uids: list[str]
    ) -> dict[str, Any]:
        folder = self._require_folder_unlocked(account_uid, folder_name)
        backend = self._backend_for_account(account_uid)
        updates: list[dict[str, Any]] = []
        changed_uids: list[str] = []
        for message_uid in message_uids:
            info = folder_get_message_info(folder,message_uid)
            if info is None:
                continue
            currently_flagged = _message_info_is_flagged(info, backend=backend)
            new_flagged = not currently_flagged
            if self._apply_message_flagged_unlocked(
                folder,
                account_uid,
                folder_name,
                message_uid,
                new_flagged,
                backend=backend,
            ):
                changed_uids.append(message_uid)
            updates.append({"uid": message_uid, "flags": {"flagged": new_flagged}})
        queued = False
        if changed_uids:
            if not self._allow_online_store_unlocked(account_uid):
                for item in updates:
                    uid = item.get("uid")
                    if uid not in changed_uids:
                        continue
                    flags = item.get("flags") or {}
                    if "flagged" not in flags:
                        continue
                    self._queue_flag_operation_unlocked(
                        account_uid,
                        folder_name,
                        [str(uid)],
                        op_type="set_flagged",
                        flagged=bool(flags["flagged"]),
                    )
                queued = True
            else:
                queued = self._persist_message_flag_changes_unlocked(
                    account_uid,
                    folder,
                    changed_uids,
                    op_type="set_flagged",
                    flagged=bool(updates[0].get("flags", {}).get("flagged"))
                    if updates
                    else True,
                )
        result = {"updates": updates, "queued": queued}
        self._mirror_flag_result_to_folder_caches(account_uid, folder_name, result)
        return result

    def _move_messages_to_trash_unlocked(
        self, account_uid: str, folder_name: str, message_uids: list[str]
    ) -> dict[str, Any]:
        account = self.get_account(account_uid)
        if account.backend == "spool":
            return self._spool_trash_messages_unlocked(
                account_uid, folder_name, message_uids
            )

        store = self._store_for_transfer_unlocked(account_uid)
        folders = self._folders_for_transfer_unlocked(account_uid)
        trash_info = find_trash_folder(
            folders,
            trash_type=Camel.FolderInfoFlags.TYPE_TRASH,
            type_mask=Camel.FOLDER_TYPE_MASK,
        )
        if trash_info is None:
            raise ValueError("Trash folder not found for this account")
        trash_folder = store.get_folder_sync(trash_info["full_name"], 0, None)
        if trash_folder is None:
            raise ValueError("Trash folder not found for this account")

        return self._transfer_messages_unlocked(
            account_uid, folder_name, message_uids, trash_folder, op_type="move_to_trash"
        )

    def _spool_trash_messages_unlocked(
        self, account_uid: str, folder_name: str, message_uids: list[str]
    ) -> dict[str, Any]:
        """Permanently delete messages from an mbox spool inbox.

        Camel crashes when moving from CamelSpoolStore to VTrashFolder, so spool
        accounts remove messages via DELETED + expunge instead. The spool is a
        single mbox with no Trash folder: nothing is kept, so the result does
        not name a destination and the window asks before deleting (#610).
        """
        if not message_uids:
            return {"moved_uids": []}

        source_folder = self._open_folder_unlocked(account_uid, folder_name)
        deleted_mask = Camel.MessageFlags.DELETED
        for message_uid in message_uids:
            source_folder.set_message_flags(
                camel_uid_to_api(message_uid), deleted_mask, deleted_mask
            )
        source_folder.expunge_sync(None)
        source_folder.refresh_info_sync(None)

        moved_uids = list(message_uids)
        source_unread = folder_get_unread_count(source_folder)
        source_total = source_folder.get_message_count()
        self._remove_messages_from_cache(
            account_uid, folder_name, moved_uids, source_unread, source_total
        )

        return {
            "moved_uids": moved_uids,
            "destination_uids": [],
            "source_folder": folder_name,
            "source_folder_unread": source_unread,
            "source_folder_total": source_total,
            "destination_folder": None,
            "permanently_deleted": True,
        }

    def trash_is_permanent(self, account_uid: str) -> bool:
        """True when "move to Trash" deletes for good (System Mail spool, #610)."""
        try:
            return self.get_account(account_uid).backend == "spool"
        except ValueError:
            return False

    def _archive_messages_unlocked(
        self, account_uid: str, folder_name: str, message_uids: list[str]
    ) -> dict[str, Any]:
        store = self._store_for_transfer_unlocked(account_uid)
        folders = self._folders_for_transfer_unlocked(account_uid)
        archive_info = find_archive_folder(folders)
        if archive_info is None:
            raise ValueError("Archive folder not found for this account")

        archive_folder = store.get_folder_sync(archive_info["full_name"], 0, None)
        if archive_folder is None:
            raise ValueError("Archive folder not found for this account")

        return self._transfer_messages_unlocked(
            account_uid, folder_name, message_uids, archive_folder, op_type="archive"
        )

    @staticmethod
    def _transfer_uids_in_folder(
        folder: Camel.Folder, message_uids: list[str]
    ) -> list[str]:
        seen: set[str] = set()
        transfer_uids: list[str] = []
        for raw_uid in message_uids:
            uid = normalize_camel_uid(raw_uid)
            if uid is None or uid in seen:
                continue
            if folder_get_message_info(folder,uid) is None:
                continue
            seen.add(uid)
            transfer_uids.append(uid)
        return transfer_uids

    def _optimistic_remove_messages_from_cache_unlocked(
        self,
        account_uid: str,
        folder_name: str,
        message_uids: list[str],
    ) -> tuple[int, int]:
        index = self._folder_indexes.get((account_uid, folder_name))
        if index is None:
            # No RAM index in this process — still patch shared disk cache so a
            # later folder open does not resurrect locally-archived rows (#462).
            cached = folder_index_cache.load(account_uid, folder_name)
            if cached is None:
                return -1, -1
            messages, unread, total = cached
            uid_set = set(message_uids)
            removed_unread = sum(
                1
                for message in messages
                if message.get("uid") in uid_set
                and not (message.get("flags") or {}).get("seen", False)
            )
            kept = [
                message
                for message in messages
                if message.get("uid") not in uid_set
            ]
            new_unread = max(0, unread - removed_unread) if unread >= 0 else unread
            new_total = (
                max(0, total - len(message_uids)) if total >= 0 else len(kept)
            )
            folder_index_cache.save(
                account_uid,
                folder_name,
                kept,
                new_unread,
                new_total,
            )
            return new_unread, new_total
        uid_set = set(message_uids)
        removed_unread = sum(
            1
            for message in index.messages
            if message.get("uid") in uid_set
            and not (message.get("flags") or {}).get("seen", False)
        )
        index.messages = [
            message
            for message in index.messages
            if message.get("uid") not in uid_set
        ]
        if index.unread >= 0:
            index.unread = max(0, index.unread - removed_unread)
        if index.total >= 0:
            index.total = max(0, index.total - len(message_uids))
        else:
            index.total = len(index.messages)
        folder_index_cache.save(
            account_uid,
            folder_name,
            index.messages,
            index.unread,
            index.total,
        )
        return index.unread, index.total

    def _reload_pending_local_removals_from_disk(self) -> None:
        """Refresh RAM pending-removal set from durable store (#503)."""
        loaded = pending_removals_store.load_all_pending_removals()
        self._pending_local_removals = {
            key: set(uids) for key, uids in loaded.items() if uids
        }

    def folder_has_pending_local_removals(
        self, account_uid: str, folder_name: str
    ) -> bool:
        """True when local-first MOVE UIDs are still hidden pending flush (#503)."""
        key = (account_uid, folder_name)
        if self._pending_local_removals.get(key):
            return True
        return bool(
            pending_removals_store.load_pending_uids(account_uid, folder_name)
        )

    def _pending_uids_for_folder(
        self, account_uid: str, folder_name: str
    ) -> set[str]:
        key = (account_uid, folder_name)
        pending_map = getattr(self, "_pending_local_removals", None) or {}
        pending = set(pending_map.get(key) or ())
        pending.update(
            pending_removals_store.load_pending_uids(account_uid, folder_name)
        )
        pending.update(pending_draft_removal_uids(account_uid, folder_name))
        return pending

    def _index_without_pending_removals(
        self,
        account_uid: str,
        folder_name: str,
        index: _FolderMessageIndex,
    ) -> _FolderMessageIndex:
        pending = self._pending_uids_for_folder(account_uid, folder_name)
        if not pending or not index.messages:
            return index
        kept: list[dict] = []
        removed_unread = 0
        for message in index.messages:
            uid = str(message.get("uid") or "")
            if uid and uid in pending:
                if not (message.get("flags") or {}).get("seen", False):
                    removed_unread += 1
                continue
            kept.append(message)
        if len(kept) == len(index.messages):
            return index
        unread = index.unread
        total = index.total
        removed = len(index.messages) - len(kept)
        if unread >= 0:
            unread = max(0, unread - removed_unread)
        if total >= 0:
            total = max(0, total - removed)
        else:
            total = len(kept)
        return _FolderMessageIndex(messages=kept, unread=unread, total=total)

    def _note_pending_local_removals(
        self,
        account_uid: str,
        folder_name: str,
        message_uids: list[str],
    ) -> None:
        durable = pending_removals_store.note_pending_uids(
            account_uid, folder_name, message_uids
        )
        key = (account_uid, folder_name)
        self._pending_local_removals[key] = set(durable)

    def _clear_pending_local_removals(
        self,
        account_uid: str,
        folder_name: str,
        message_uids: list[str],
    ) -> None:
        remaining = pending_removals_store.clear_pending_uids(
            account_uid, folder_name, message_uids
        )
        key = (account_uid, folder_name)
        if remaining:
            self._pending_local_removals[key] = set(remaining)
        else:
            self._pending_local_removals.pop(key, None)

    def _restore_cancelled_transfer_messages_unlocked(
        self,
        account_uid: str,
        folder_name: str,
        message_uids: list[str],
    ) -> dict[str, Any]:
        """Re-insert cancelled UIDs into the folder index from Camel (#499)."""
        self._reload_pending_local_removals_from_disk()
        uids = [str(uid) for uid in message_uids if uid]
        if not uids:
            return {
                "messages": [],
                "source_folder_unread": -1,
                "source_folder_total": -1,
            }
        folder = self._require_folder_unlocked(account_uid, folder_name)
        backend = self._backend_for_account(account_uid)
        restored = self._message_dicts_for_uids_unlocked(
            folder, uids, backend=backend or None
        )
        unread, total = self._merge_restored_messages_into_folder_cache_unlocked(
            account_uid, folder_name, restored
        )
        return {
            "messages": restored,
            "source_folder_unread": unread,
            "source_folder_total": total,
        }

    def _merge_restored_messages_into_folder_cache_unlocked(
        self,
        account_uid: str,
        folder_name: str,
        messages: list[dict[str, Any]],
    ) -> tuple[int, int]:
        if not messages:
            index = self._folder_indexes.get((account_uid, folder_name))
            if index is None:
                cached = folder_index_cache.load(account_uid, folder_name)
                if cached is None:
                    return -1, -1
                return int(cached[1]), int(cached[2])
            return index.unread, index.total

        key = (account_uid, folder_name)
        index = self._folder_indexes.get(key)
        if index is None:
            cached = folder_index_cache.load(account_uid, folder_name)
            if cached is None:
                # No index to patch. One made of the restored rows alone would
                # be taken for the folder's contents (#609).
                return -1, -1
            existing, unread, total = cached
            index = _FolderMessageIndex(
                messages=list(existing),
                unread=unread,
                total=total,
            )
            self._store_folder_index(account_uid, folder_name, index)

        existing_uids = {
            str(message.get("uid") or "")
            for message in index.messages
            if message.get("uid")
        }
        added = [
            message
            for message in messages
            if str(message.get("uid") or "")
            and str(message.get("uid") or "") not in existing_uids
        ]
        if added:
            index.messages = list(added) + list(index.messages)
            added_unread = sum(
                1
                for message in added
                if not (message.get("flags") or {}).get("seen", False)
            )
            if index.unread >= 0:
                index.unread += added_unread
            if index.total >= 0:
                index.total += len(added)
            else:
                index.total = len(index.messages)
        folder_index_cache.save(
            account_uid,
            folder_name,
            index.messages,
            index.unread,
            index.total,
        )
        return index.unread, index.total

    def _apply_restored_folder_messages(
        self,
        account_uid: str,
        folder_name: str,
        messages: list[dict[str, Any]],
        *,
        unread: int,
        total: int,
    ) -> None:
        """Apply helper-restored rows onto the UI-process folder index (#499)."""
        key = (account_uid, folder_name)
        index = self._folder_indexes.get(key)
        if index is None:
            cached = folder_index_cache.load(account_uid, folder_name)
            if cached is not None:
                existing, cached_unread, cached_total = cached
                index = _FolderMessageIndex(
                    messages=list(existing),
                    unread=cached_unread,
                    total=cached_total,
                )
            else:
                index = _FolderMessageIndex(messages=[], unread=0, total=0)
        existing_uids = {
            str(message.get("uid") or "")
            for message in index.messages
            if message.get("uid")
        }
        added = [
            message
            for message in messages
            if str(message.get("uid") or "")
            and str(message.get("uid") or "") not in existing_uids
        ]
        if added:
            index.messages = list(added) + list(index.messages)
        if unread >= 0:
            index.unread = unread
        elif added:
            index.unread = max(
                0,
                (index.unread if index.unread >= 0 else 0)
                + sum(
                    1
                    for message in added
                    if not (message.get("flags") or {}).get("seen", False)
                ),
            )
        if total >= 0:
            index.total = total
        else:
            index.total = len(index.messages)
        self._store_folder_index(account_uid, folder_name, index)
        folder_index_cache.save(
            account_uid,
            folder_name,
            index.messages,
            index.unread,
            index.total,
        )

    def _filter_pending_local_removals(
        self,
        account_uid: str,
        folder_name: str,
        messages: list[dict],
    ) -> list[dict]:
        pending = self._pending_uids_for_folder(account_uid, folder_name)
        if not pending:
            return messages
        return [
            message
            for message in messages
            if str(message.get("uid") or "") not in pending
        ]

    def apply_local_mutation(
        self,
        account_uid: str,
        op_type: str,
        folder_name: str,
        message_uids: list[str],
        destination_folder: str | None = None,
        seen: bool | None = None,
        flagged: bool | None = None,
    ) -> dict[str, Any]:
        """Apply a mutation locally in Camel without server I/O (#462)."""
        if camel_helpers_enabled():
            result = self._camel_helper_call(
                "apply_local_mutation",
                account_uid,
                [account_uid, op_type, folder_name, message_uids],
                {
                    "destination_folder": destination_folder,
                    "seen": seen,
                    "flagged": flagged,
                },
                timeout=30.0,
            )
            return result if isinstance(result, dict) else {}
        return run_on_mail_thread(
            self._apply_local_mutation_unlocked,
            account_uid,
            op_type,
            folder_name,
            message_uids,
            destination_folder=destination_folder,
            seen=seen,
            flagged=flagged,
        )

    def _apply_local_mutation_unlocked(
        self,
        account_uid: str,
        op_type: str,
        folder_name: str,
        message_uids: list[str],
        *,
        destination_folder: str | None = None,
        seen: bool | None = None,
        flagged: bool | None = None,
    ) -> dict[str, Any]:
        uids = [str(uid) for uid in message_uids if uid]
        if op_type in {"archive", "move_to_trash", "move_to_folder"}:
            self._note_pending_local_removals(account_uid, folder_name, uids)
            source_unread, source_total = (
                self._optimistic_remove_messages_from_cache_unlocked(
                    account_uid, folder_name, uids
                )
            )
            # Keep FolderSummary intact until flush MOVE so Camel can still
            # transfer; pending-removal filter hides UIDs from list/index (#462).
            return {
                "moved_uids": list(uids),
                "destination_uids": [],
                "source_folder": folder_name,
                "source_folder_unread": source_unread,
                "source_folder_total": source_total,
                "destination_folder": destination_folder,
                "destination_folder_unread": -1,
                "destination_folder_total": -1,
                "queued": True,
            }
        if op_type == "set_seen":
            if seen is None:
                raise ValueError("apply_local_mutation set_seen requires seen=")
            return self._apply_local_seen_unlocked(
                account_uid, folder_name, uids, seen=seen
            )
        if op_type == "set_flagged":
            if flagged is None:
                raise ValueError(
                    "apply_local_mutation set_flagged requires flagged="
                )
            return self._apply_local_flagged_unlocked(
                account_uid, folder_name, uids, flagged=flagged
            )
        if op_type == "toggle_seen":
            return self._apply_local_toggle_seen_unlocked(
                account_uid, folder_name, uids
            )
        if op_type == "toggle_flagged":
            return self._apply_local_toggle_flagged_unlocked(
                account_uid, folder_name, uids
            )
        raise ValueError(f"Unknown local mutation: {op_type}")

    def _apply_local_seen_unlocked(
        self,
        account_uid: str,
        folder_name: str,
        message_uids: list[str],
        *,
        seen: bool,
    ) -> dict[str, Any]:
        folder = self._require_folder_unlocked(account_uid, folder_name)
        updates: list[dict[str, Any]] = []
        for message_uid in message_uids:
            info = folder_get_message_info(folder, message_uid)
            if info is None:
                updates.append({"uid": message_uid, "flags": {"seen": seen}})
                continue
            currently_seen = bool(info.get_flags() & Camel.MessageFlags.SEEN)
            if currently_seen != seen:
                flag_value = Camel.MessageFlags.SEEN if seen else 0
                self._apply_message_flags_unlocked(
                    folder,
                    account_uid,
                    folder_name,
                    message_uid,
                    Camel.MessageFlags.SEEN,
                    flag_value,
                )
            updates.append({"uid": message_uid, "flags": {"seen": seen}})
        unread = folder_get_unread_count(folder)
        total = folder.get_message_count()
        self._update_cached_folder_counts(account_uid, folder_name, unread, total)
        result = {
            "updates": updates,
            "folder_unread": unread,
            "folder_total": total,
            "queued": True,
        }
        self._mirror_flag_result_to_folder_caches(account_uid, folder_name, result)
        return result

    def _apply_local_flagged_unlocked(
        self,
        account_uid: str,
        folder_name: str,
        message_uids: list[str],
        *,
        flagged: bool,
    ) -> dict[str, Any]:
        folder = self._require_folder_unlocked(account_uid, folder_name)
        backend = self._backend_for_account(account_uid)
        updates: list[dict[str, Any]] = []
        for message_uid in message_uids:
            info = folder_get_message_info(folder, message_uid)
            if info is None:
                updates.append({"uid": message_uid, "flags": {"flagged": flagged}})
                continue
            currently_flagged = _message_info_is_flagged(info, backend=backend)
            if currently_flagged != flagged:
                self._apply_message_flagged_unlocked(
                    folder,
                    account_uid,
                    folder_name,
                    message_uid,
                    flagged,
                    backend=backend,
                )
            updates.append({"uid": message_uid, "flags": {"flagged": flagged}})
        result = {"updates": updates, "queued": True}
        self._mirror_flag_result_to_folder_caches(account_uid, folder_name, result)
        return result

    def _apply_local_toggle_seen_unlocked(
        self,
        account_uid: str,
        folder_name: str,
        message_uids: list[str],
    ) -> dict[str, Any]:
        folder = self._require_folder_unlocked(account_uid, folder_name)
        updates: list[dict[str, Any]] = []
        for message_uid in message_uids:
            info = folder_get_message_info(folder, message_uid)
            if info is None:
                continue
            currently_seen = bool(info.get_flags() & Camel.MessageFlags.SEEN)
            new_seen = not currently_seen
            flag_value = Camel.MessageFlags.SEEN if new_seen else 0
            self._apply_message_flags_unlocked(
                folder,
                account_uid,
                folder_name,
                message_uid,
                Camel.MessageFlags.SEEN,
                flag_value,
            )
            updates.append({"uid": message_uid, "flags": {"seen": new_seen}})
        unread = folder_get_unread_count(folder)
        total = folder.get_message_count()
        self._update_cached_folder_counts(account_uid, folder_name, unread, total)
        result = {
            "updates": updates,
            "folder_unread": unread,
            "folder_total": total,
            "queued": True,
        }
        self._mirror_flag_result_to_folder_caches(account_uid, folder_name, result)
        return result

    def _apply_local_toggle_flagged_unlocked(
        self,
        account_uid: str,
        folder_name: str,
        message_uids: list[str],
    ) -> dict[str, Any]:
        folder = self._require_folder_unlocked(account_uid, folder_name)
        backend = self._backend_for_account(account_uid)
        updates: list[dict[str, Any]] = []
        for message_uid in message_uids:
            info = folder_get_message_info(folder, message_uid)
            if info is None:
                continue
            currently_flagged = _message_info_is_flagged(info, backend=backend)
            new_flagged = not currently_flagged
            self._apply_message_flagged_unlocked(
                folder,
                account_uid,
                folder_name,
                message_uid,
                new_flagged,
                backend=backend,
            )
            updates.append({"uid": message_uid, "flags": {"flagged": new_flagged}})
        result = {"updates": updates, "queued": True}
        self._mirror_flag_result_to_folder_caches(account_uid, folder_name, result)
        return result

    def _kick_local_apply_and_flush(
        self,
        account_uid: str,
        op_type: str,
        folder_name: str,
        message_uids: list[str],
        *,
        destination_folder: str | None = None,
        seen: bool | None = None,
        flagged: bool | None = None,
    ) -> None:
        """Apply helper-local state then flush without blocking the caller (#462).

        Must not wait on helper ``_serial`` — a background MOVE flush can hold
        that lock for tens of seconds and would freeze interactive Archive/quit.
        """

        def worker() -> None:
            try:
                self.apply_local_mutation(
                    account_uid,
                    op_type,
                    folder_name,
                    message_uids,
                    destination_folder=destination_folder,
                    seen=seen,
                    flagged=flagged,
                )
            except Exception:
                log.exception(
                    "Local apply failed for %s on %s; queued for flush anyway",
                    op_type,
                    account_uid,
                )
            self.schedule_operation_queue_flush(account_uid)

        self.submit_background(f"local_apply_{op_type}", worker)

    def _local_first_transfer(
        self,
        account_uid: str,
        folder_name: str,
        message_uids: list[str],
        *,
        op_type: OperationType,
        destination_folder: str | None,
        message_rows: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        uids = [str(uid) for uid in message_uids if uid]
        if not uids:
            return {"moved_uids": [], "queued": True}
        # Rows for Undo: once the move reaches the server the destination UIDs
        # are often unknown, so Undo finds the messages again from these (#592).
        moved_messages = self._moved_message_rows(
            account_uid, folder_name, uids, message_rows
        )
        self._note_pending_local_removals(account_uid, folder_name, uids)
        source_unread, source_total = (
            self._optimistic_remove_messages_from_cache_unlocked(
                account_uid, folder_name, uids
            )
        )
        coalesce_or_enqueue_operation(
            QueuedOperation(
                op_type=op_type,
                account_uid=account_uid,
                folder_name=folder_name,
                message_uids=list(uids),
                destination_folder=destination_folder,
            ),
            skip_ids=set(self._flushing_queue_ids),
        )
        self._kick_local_apply_and_flush(
            account_uid,
            op_type,
            folder_name,
            uids,
            destination_folder=destination_folder,
        )
        return {
            "moved_uids": list(uids),
            "moved_messages": moved_messages,
            "destination_uids": [],
            "source_folder": folder_name,
            "source_folder_unread": source_unread,
            "source_folder_total": source_total,
            "destination_folder": destination_folder,
            "destination_folder_unread": -1,
            "destination_folder_total": -1,
            "queued": True,
        }

    def _moved_message_rows(
        self,
        account_uid: str,
        folder_name: str,
        message_uids: list[str],
        given_rows: list[dict[str, Any]] | None = None,
    ) -> list[dict[str, Any]]:
        """Rows for ``message_uids``, in that order (#592).

        Prefers the caller's rows. With helpers on, this process keeps no
        folder index, so the index is only a fallback (in-process mode).
        """
        wanted = {str(uid) for uid in message_uids if uid}
        if not wanted:
            return []
        rows: dict[str, dict[str, Any]] = {}
        sources: list[list[dict[str, Any]]] = [list(given_rows or [])]
        if not wanted.issubset(
            {str(row.get("uid") or "") for row in given_rows or [] if isinstance(row, dict)}
        ):
            sources.append(self._folder_index_messages(account_uid, folder_name))
        for source in sources:
            for message in source:
                if not isinstance(message, dict):
                    continue
                uid = str(message.get("uid") or "")
                if uid in wanted and uid not in rows:
                    rows[uid] = dict(message)
        missing = len(wanted) - len(rows)
        if missing:
            log.warning(
                "No list row for %d of %d moved message(s) in %s/%s; "
                "Undo cannot find those after the move reaches the server",
                missing,
                len(wanted),
                account_uid,
                folder_name,
            )
        return [rows[str(uid)] for uid in message_uids if str(uid) in rows]

    def _local_first_set_flags(
        self,
        account_uid: str,
        folder_name: str,
        message_uids: list[str],
        *,
        op_type: OperationType,
        seen: bool | None = None,
        flagged: bool | None = None,
    ) -> dict[str, Any]:
        uids = [str(uid) for uid in message_uids if uid]
        if not uids:
            return {"updates": [], "queued": True}
        coalesce_or_enqueue_operation(
            QueuedOperation(
                op_type=op_type,
                account_uid=account_uid,
                folder_name=folder_name,
                message_uids=list(uids),
                seen=seen,
                flagged=flagged,
            ),
            skip_ids=set(self._flushing_queue_ids),
        )
        updates: list[dict[str, Any]] = []
        for uid in uids:
            flags: dict[str, Any] = {}
            if seen is not None:
                flags["seen"] = seen
            if flagged is not None:
                flags["flagged"] = flagged
            updates.append({"uid": uid, "flags": flags})
        result: dict[str, Any] = {"updates": updates, "queued": True}
        self._mirror_flag_result_to_folder_caches(account_uid, folder_name, result)
        self._kick_local_apply_and_flush(
            account_uid,
            op_type,
            folder_name,
            uids,
            seen=seen,
            flagged=flagged,
        )
        return result

    def _flag_from_folder_index(
        self,
        account_uid: str,
        folder_name: str,
        message_uid: str,
        flag_name: str,
    ) -> bool | None:
        index = self._folder_indexes.get((account_uid, folder_name))
        messages = index.messages if index is not None else None
        if messages is None:
            cached = folder_index_cache.load(account_uid, folder_name)
            if cached is None:
                return None
            messages = cached[0]
        for message in messages:
            if str(message.get("uid") or "") != str(message_uid):
                continue
            flags = message.get("flags") or {}
            if flag_name not in flags:
                return None
            return bool(flags[flag_name])
        return None

    def _local_first_toggle_flag(
        self,
        account_uid: str,
        folder_name: str,
        message_uid: str,
        *,
        flag_name: str,
    ) -> dict[str, Any]:
        return self._local_first_toggle_flags(
            account_uid, folder_name, [message_uid], flag_name=flag_name
        )

    def _local_first_toggle_flags(
        self,
        account_uid: str,
        folder_name: str,
        message_uids: list[str],
        *,
        flag_name: str,
    ) -> dict[str, Any]:
        # Flip from folder-index when possible so toggle never waits on helper
        # ``_serial`` held by a background MOVE flush (#462).
        updates: list[dict[str, Any]] = []
        for uid in message_uids:
            current = self._flag_from_folder_index(
                account_uid, folder_name, str(uid), flag_name
            )
            if current is None:
                # Unknown — assume unread/unflagged → mark seen/flagged.
                current = False
            new_value = not current
            flags = {flag_name: new_value}
            updates.append({"uid": str(uid), "flags": flags})
            if flag_name == "seen":
                coalesce_or_enqueue_operation(
                    QueuedOperation(
                        op_type="set_seen",
                        account_uid=account_uid,
                        folder_name=folder_name,
                        message_uids=[str(uid)],
                        seen=new_value,
                    ),
                    skip_ids=set(self._flushing_queue_ids),
                )
            else:
                coalesce_or_enqueue_operation(
                    QueuedOperation(
                        op_type="set_flagged",
                        account_uid=account_uid,
                        folder_name=folder_name,
                        message_uids=[str(uid)],
                        flagged=new_value,
                    ),
                    skip_ids=set(self._flushing_queue_ids),
                )
        result: dict[str, Any] = {"updates": updates, "queued": True}
        self._mirror_flag_result_to_folder_caches(account_uid, folder_name, result)
        # Folder-index already updated; helper Camel flags catch up on flush.
        self.schedule_operation_queue_flush(account_uid)
        return result

    def _queue_transfer_operation_unlocked(
        self,
        account_uid: str,
        source_folder_name: str,
        message_uids: list[str],
        *,
        op_type: OperationType,
        destination_folder: str | None,
    ) -> dict[str, Any]:
        source_unread, source_total = self._optimistic_remove_messages_from_cache_unlocked(
            account_uid, source_folder_name, message_uids
        )
        self._note_pending_local_removals(
            account_uid, source_folder_name, message_uids
        )
        coalesce_or_enqueue_operation(
            QueuedOperation(
                op_type=op_type,
                account_uid=account_uid,
                folder_name=source_folder_name,
                message_uids=list(message_uids),
                destination_folder=destination_folder,
            ),
            skip_ids=set(self._flushing_queue_ids),
        )
        return {
            "moved_uids": list(message_uids),
            "destination_uids": [],
            "source_folder": source_folder_name,
            "source_folder_unread": source_unread,
            "source_folder_total": source_total,
            "destination_folder": destination_folder,
            "destination_folder_unread": -1,
            "destination_folder_total": -1,
            "queued": True,
        }

    def _queue_flag_operation_unlocked(
        self,
        account_uid: str,
        folder_name: str,
        message_uids: list[str],
        *,
        op_type: OperationType,
        seen: bool | None = None,
        flagged: bool | None = None,
    ) -> None:
        coalesce_or_enqueue_operation(
            QueuedOperation(
                op_type=op_type,
                account_uid=account_uid,
                folder_name=folder_name,
                message_uids=list(message_uids),
                seen=seen,
                flagged=flagged,
            ),
            skip_ids=set(self._flushing_queue_ids),
        )

    def _transfer_messages_unlocked(
        self,
        account_uid: str,
        source_folder_name: str,
        message_uids: list[str],
        destination_folder: Camel.Folder,
        *,
        op_type: OperationType = "move_to_folder",
    ) -> dict[str, Any]:
        if not message_uids:
            return {"moved_uids": []}

        source_folder = self._open_folder_unlocked(
            account_uid,
            source_folder_name,
            allow_online=self._allow_online_store_unlocked(account_uid),
        )
        dest_name = destination_folder.get_full_name()
        if dest_name and dest_name == source_folder_name:
            raise ValueError("Messages are already in that folder")

        transfer_uids = self._transfer_uids_in_folder(source_folder, message_uids)
        if not transfer_uids:
            # UIDs already absent from Camel summary (prior soft-succeed, server
            # move, or stale queue). During flush, treat as done so the op and
            # pending removals clear instead of ERROR-spamming forever (#503).
            if self._flushing_operation_queue:
                log.info(
                    "Flush %s: %d UID(s) already absent from %s/%s; "
                    "treating as done (#503)",
                    op_type,
                    len(message_uids),
                    account_uid,
                    source_folder_name,
                )
                source_unread = folder_get_unread_count(source_folder)
                source_total = source_folder.get_message_count()
                self._remove_messages_from_cache(
                    account_uid,
                    source_folder_name,
                    list(message_uids),
                    source_unread,
                    source_total,
                )
                return {
                    "moved_uids": list(message_uids),
                    "destination_uids": [],
                    "source_folder": source_folder_name,
                    "source_folder_unread": source_unread,
                    "source_folder_total": source_total,
                    "destination_folder": dest_name,
                    "destination_folder_unread": -1,
                    "destination_folder_total": -1,
                }
            raise ValueError("No matching messages to move")

        if not self._allow_online_store_unlocked(account_uid):
            return self._queue_transfer_operation_unlocked(
                account_uid,
                source_folder_name,
                transfer_uids,
                op_type=op_type,
                destination_folder=dest_name,
            )

        backend = self._transfer_backend_unlocked(account_uid)
        # Fail-fast while a previous Graph move is still pinning the mail thread
        # or the UI already marked the account not-responding (#189).
        if backend in {"microsoft365", "ews"}:
            transfer_state = self.get_account_transfer_state(account_uid)
            if transfer_state != "idle":
                raise RuntimeError(
                    "A previous move is still in progress or the server is not "
                    "responding; try again in a moment"
                )

        source_messages = self._message_dicts_for_uids_unlocked(
            source_folder,
            transfer_uids,
            backend=backend or None,
        )

        destination_uids: list[str] = []
        moved_uids = list(transfer_uids)
        cancellable = Gio.Cancellable()

        def _on_transfer_timeout() -> None:
            cancellable.cancel()
            # Escalate badge even if Camel has not returned yet (#189).
            if self.get_account_transfer_state(account_uid) == "busy":
                self.set_account_transfer_state(account_uid, "not_responding")

        timer = threading.Timer(_TRANSFER_TIMEOUT_SECONDS, _on_transfer_timeout)
        self.set_account_transfer_state(account_uid, "busy")
        timer.start()
        transfer_start = time.monotonic()
        # O365 transfer_messages_to_sync refreshes the destination unless it is
        # frozen — that refresh often hangs after Graph already moved the mail.
        # Evolution freezes folders around bulk transfers for the same reason.
        source_folder.freeze()
        destination_folder.freeze()
        try:
            try:
                log.debug(
                    "transfer_messages_to_sync start account=%s %s → %s uids=%d",
                    account_uid,
                    source_folder_name,
                    dest_name,
                    len(transfer_uids),
                )
                for offset in range(0, len(transfer_uids), _TRANSFER_MESSAGE_BATCH_SIZE):
                    batch = transfer_uids[offset : offset + _TRANSFER_MESSAGE_BATCH_SIZE]
                    ok, transferred = source_folder.transfer_messages_to_sync(
                        batch, destination_folder, True, cancellable
                    )
                    if not ok:
                        raise RuntimeError("Could not move messages")
                    destination_uids.extend(camel_uid_list(transferred))
                log.debug(
                    "transfer_messages_to_sync done account=%s in %.2fs",
                    account_uid,
                    time.monotonic() - transfer_start,
                )
            except Exception as exc:
                timed_out = cancellable.is_cancelled() or (
                    isinstance(exc, GLib.Error)
                    and exc.matches(Gio.io_error_quark(), Gio.IOErrorEnum.CANCELLED)
                )
                if timed_out:
                    gone = self._uids_missing_from_folder_unlocked(
                        source_folder, transfer_uids
                    )
                    if gone:
                        log.warning(
                            "Transfer timed out after %.1fs for %s (%s → %s) but "
                            "%d/%d message(s) left the source; treating as moved",
                            time.monotonic() - transfer_start,
                            account_uid,
                            source_folder_name,
                            dest_name,
                            len(gone),
                            len(transfer_uids),
                        )
                        moved_uids = gone
                        # Keep destination_uids from batches that already returned
                        # them — clearing here disabled Undo after Archive All on
                        # M365 when a later batch hangs (#189/#261).
                    else:
                        log.warning(
                            "Transfer timed out after %.1fs for %s (%s → %s); "
                            "messages still in source",
                            time.monotonic() - transfer_start,
                            account_uid,
                            source_folder_name,
                            dest_name,
                        )
                        raise TimeoutError(
                            f"Move timed out after {_TRANSFER_TIMEOUT_SECONDS}s"
                        ) from exc
                elif (
                    (
                        is_queueable_network_error(exc)
                        or is_sign_in_required_error(exc)
                    )
                    and not self._flushing_operation_queue
                ):
                    if is_sign_in_required_error(exc):
                        self.set_account_connect_health(account_uid, "needs_sign_in")
                    return self._queue_transfer_operation_unlocked(
                        account_uid,
                        source_folder_name,
                        transfer_uids,
                        op_type=op_type,
                        destination_folder=dest_name,
                    )
                else:
                    raise
            finally:
                timer.cancel()
                try:
                    destination_folder.thaw()
                except Exception:
                    log.debug("destination thaw failed", exc_info=True)
                try:
                    source_folder.thaw()
                except Exception:
                    log.debug("source thaw failed", exc_info=True)

            # Commit + refresh can hang indefinitely on M365 after a successful
            # Graph move. Bound them so the UI can complete; cache is updated below.
            self._finalize_folder_transfer_unlocked(
                account_uid,
                source_folder,
                destination_folder,
                source_folder_name=source_folder_name,
                dest_name=dest_name,
            )

            # Evolution-style: drop moved UIDs from Camel's local summary so the
            # folder matches Post's cache without a hung Graph refresh (#189).
            self._prune_folder_summary_uids_unlocked(source_folder, moved_uids)

            # Learning destination UIDs and prefetching their bodies is
            # best-effort: the move is done. One shared, preemptible budget
            # keeps it from holding the account helper (#549).
            with self._best_effort_scope(_TRANSFER_TAIL_TIMEOUT_SECONDS) as tail:
                if not destination_uids:
                    # Full Archive fingerprint scans are costly / can hang on
                    # Graph. For a small interactive move, bound dest refresh so
                    # Camel can learn dest RestIds without a 29k-folder sync
                    # (#404).
                    destination_uids = (
                        self._resolve_and_sync_moved_destination_uids_unlocked(
                            destination_folder,
                            source_messages,
                            destination_uids,
                            moved_count=len(moved_uids),
                            backend=backend or "",
                            cancellable=tail,
                        )
                    )
                else:
                    destination_uids = self._sync_moved_destination_uids_unlocked(
                        destination_folder,
                        destination_uids,
                        tail,
                    )

            source_unread = folder_get_unread_count(source_folder)
            source_total = source_folder.get_message_count()
            self._remove_messages_from_cache(
                account_uid, source_folder_name, moved_uids, source_unread, source_total
            )
            # Never wipe the destination disk index after a move. Invalidating
            # Archive then rebuilding from an incomplete Camel summary was saving
            # ~50 messages as the full folder and OOMing on the next startup
            # background reindex (#189).
            dest_unread, dest_total = self._merge_moved_messages_into_dest_cache_unlocked(
                account_uid,
                dest_name,
                source_messages=source_messages,
                destination_uids=destination_uids,
                moved_count=len(moved_uids),
            )

            moved_set = set(moved_uids)
            return {
                "moved_uids": moved_uids,
                "moved_messages": [
                    message
                    for message in source_messages
                    if str(message.get("uid") or "") in moved_set
                ],
                "destination_uids": destination_uids,
                "source_folder": source_folder_name,
                "source_folder_unread": source_unread,
                "source_folder_total": source_total,
                "destination_folder": dest_name,
                "destination_folder_unread": dest_unread,
                "destination_folder_total": dest_total,
            }
        finally:
            self.set_account_transfer_state(account_uid, "idle")

    @staticmethod
    def _prune_folder_summary_uids_unlocked(
        folder: Camel.Folder,
        message_uids: list[str],
    ) -> None:
        """Remove UIDs from Camel's local FolderSummary (Evolution-style, #189).

        Best-effort: never fails the move if summary mutation is unavailable.
        """
        if not message_uids:
            return
        try:
            summary = folder.get_folder_summary()
        except Exception:
            log.debug("Could not get folder summary for prune", exc_info=True)
            return
        if summary is None:
            return

        api_uids = [camel_uid_to_api(uid) for uid in message_uids]
        try:
            removed = False
            remove_uids = getattr(summary, "remove_uids", None)
            if callable(remove_uids):
                try:
                    removed = bool(remove_uids(api_uids))
                except Exception:
                    log.debug("summary.remove_uids failed; falling back", exc_info=True)
            if not removed:
                for uid in api_uids:
                    try:
                        if summary.remove_uid(uid):
                            removed = True
                    except Exception:
                        log.debug(
                            "summary.remove_uid failed for %r",
                            uid,
                            exc_info=True,
                        )
            if removed:
                summary.touch()
                summary.save()
        except Exception:
            log.debug("Folder summary prune failed", exc_info=True)
            return

        try:
            changes = Camel.FolderChangeInfo.new()
            for uid in api_uids:
                changes.remove_uid(uid)
            folder.changed(changes)
        except Exception:
            log.debug("folder.changed after summary prune failed", exc_info=True)

    @staticmethod
    def _uids_missing_from_folder_unlocked(
        folder: Camel.Folder, message_uids: list[str]
    ) -> list[str]:
        """Return UIDs that are no longer present in ``folder``."""
        missing: list[str] = []
        for uid in message_uids:
            try:
                if folder_get_message_info(folder, uid) is None:
                    missing.append(uid)
            except Exception:
                # Treat lookup failures as still-present; caller may time out.
                log.debug(
                    "Could not probe UID %r after transfer timeout",
                    uid,
                    exc_info=True,
                )
        return missing

    def _persist_message_flag_changes_unlocked(
        self,
        account_uid: str,
        folder: Camel.Folder,
        message_uids: list[str],
        *,
        op_type: OperationType | None = None,
        seen: bool | None = None,
        flagged: bool | None = None,
    ) -> bool:
        if not message_uids:
            return False
        if not self._allow_online_store_unlocked(account_uid):
            if op_type is None:
                raise RuntimeError("Offline flag sync requires operation type")
            folder_name = folder.get_full_name()
            if not folder_name:
                raise RuntimeError("Could not determine folder for queued flag change")
            self._queue_flag_operation_unlocked(
                account_uid,
                folder_name,
                message_uids,
                op_type=op_type,
                seen=seen,
                flagged=flagged,
            )
            return True
        try:
            store = self._get_store_unlocked(account_uid)
            self._persist_folder_flags_unlocked(store, folder, message_uids)
        except Exception as exc:
            if not self._flushing_operation_queue and op_type is not None and (
                is_queueable_network_error(exc)
                or is_sign_in_required_error(exc)
            ):
                if is_sign_in_required_error(exc):
                    self.set_account_connect_health(account_uid, "needs_sign_in")
                folder_name = folder.get_full_name()
                if folder_name:
                    self._queue_flag_operation_unlocked(
                        account_uid,
                        folder_name,
                        message_uids,
                        op_type=op_type,
                        seen=seen,
                        flagged=flagged,
                    )
                    return True
            raise
        return False

    @staticmethod
    def _persist_folder_flags_unlocked(
        store: Camel.Store,
        folder: Camel.Folder,
        message_uids: list[str],
    ) -> None:
        _persist_folder_flags(store, folder, message_uids)

    @staticmethod
    def _camel_uid_list(value: Any) -> list[str]:
        return camel_uid_list(value)

    @staticmethod
    def _commit_folder_transfer_unlocked(
        source_folder: Camel.Folder,
        destination_folder: Camel.Folder,
        cancellable: Gio.Cancellable | None = None,
    ) -> None:
        """Push a folder transfer to the mail store (required for IMAP)."""
        if not source_folder.synchronize_sync(True, cancellable):
            raise RuntimeError("Could not synchronize source folder after move")
        destination_folder.synchronize_sync(False, cancellable)

    def _finalize_folder_transfer_unlocked(
        self,
        account_uid: str,
        source_folder: Camel.Folder,
        destination_folder: Camel.Folder,
        *,
        source_folder_name: str,
        dest_name: str | None,
    ) -> None:
        """Best-effort post-move sync/refresh with a hard timeout.

        Graph/M365 often completes ``transfer_messages_to_sync`` then hangs in
        synchronize/refresh. The move already succeeded; do not block the UI.
        """
        backend = self._transfer_backend_unlocked(account_uid)
        # Graph/EWS already applied the move server-side. Local summary is
        # updated via cache; synchronize/refresh_info often hang (#189).
        if backend in {"microsoft365", "ews"}:
            log.debug(
                "Skipping post-transfer sync/refresh for %s backend=%s (%s → %s)",
                account_uid,
                backend,
                source_folder_name,
                dest_name,
            )
            return

        # Deadline only: foreground work must not cancel the commit, which
        # expunges the moved messages on IMAP.
        with self._best_effort_scope(
            _TRANSFER_POST_TIMEOUT_SECONDS, preemptible=False
        ) as cancellable:
            self._finalize_folder_transfer_in_scope_unlocked(
                account_uid,
                source_folder,
                destination_folder,
                cancellable,
                source_folder_name=source_folder_name,
                dest_name=dest_name,
            )

    def _finalize_folder_transfer_in_scope_unlocked(
        self,
        account_uid: str,
        source_folder: Camel.Folder,
        destination_folder: Camel.Folder,
        cancellable: Gio.Cancellable,
        *,
        source_folder_name: str,
        dest_name: str | None,
    ) -> None:
        try:
            self._commit_folder_transfer_unlocked(
                source_folder, destination_folder, cancellable
            )
            if cancellable.is_cancelled():
                log.warning(
                    "Post-transfer sync timed out for %s (%s → %s)",
                    account_uid,
                    source_folder_name,
                    dest_name,
                )
                return
            source_folder.refresh_info_sync(cancellable)
            if cancellable.is_cancelled():
                log.warning(
                    "Post-transfer source refresh timed out for %s/%s",
                    account_uid,
                    source_folder_name,
                )
                return
            destination_folder.refresh_info_sync(cancellable)
            if cancellable.is_cancelled():
                log.warning(
                    "Post-transfer destination refresh timed out for %s/%s",
                    account_uid,
                    dest_name,
                )
        except GLib.Error as exc:
            if (
                cancellable.is_cancelled()
                or exc.matches(Gio.io_error_quark(), Gio.IOErrorEnum.CANCELLED)
                or is_network_unavailable_error(exc)
            ):
                log.warning(
                    "Post-transfer sync/refresh incomplete for %s (%s → %s): %s",
                    account_uid,
                    source_folder_name,
                    dest_name,
                    exc.message,
                )
                return
            raise
        except RuntimeError as exc:
            if cancellable.is_cancelled():
                log.warning(
                    "Post-transfer sync incomplete for %s (%s → %s): %s",
                    account_uid,
                    source_folder_name,
                    dest_name,
                    exc,
                )
                return
            raise

    def _message_dicts_for_uids_unlocked(
        self,
        folder: Camel.Folder,
        message_uids: list[str],
        *,
        backend: str | None = None,
    ) -> list[dict[str, Any]]:
        messages: list[dict[str, Any]] = []
        for message_uid in message_uids:
            info = folder_get_message_info(folder,message_uid)
            if info is not None:
                messages.append(message_info_to_dict(info, backend=backend))
        return messages

    def _refresh_destination_folder_bounded_unlocked(
        self,
        destination_folder: Camel.Folder,
        *,
        timeout: float,
        parent: Gio.Cancellable | None = None,
    ) -> None:
        """Best-effort dest ``refresh_info`` after a small move (#404).

        Must not pin the mail thread the way unbounded Graph Archive refresh
        does (#189). Also stops when ``parent`` is cancelled.
        """
        cancellable = Gio.Cancellable()
        timer = threading.Timer(timeout, cancellable.cancel)
        timer.daemon = True
        handler = (
            parent.connect(lambda *_args: cancellable.cancel())
            if parent is not None
            else None
        )
        timer.start()
        try:
            if parent is not None and parent.is_cancelled():
                return
            destination_folder.refresh_info_sync(cancellable)
        except Exception:
            log.debug(
                "Bounded dest refresh after move failed or timed out",
                exc_info=True,
            )
        finally:
            timer.cancel()
            if parent is not None and handler:
                parent.disconnect(handler)

    def _sync_moved_destination_uids_unlocked(
        self,
        destination_folder: Camel.Folder,
        destination_uids: list[str],
        cancellable: Gio.Cancellable | None = None,
    ) -> list[str]:
        """Fetch MIME for dest RestIds after a move (#404). Failures are ignored.

        Stops early when ``cancellable`` fires; the UIDs are still returned,
        because they are already known and only the body prefetch is skipped.
        """
        dest_uids = [uid for uid in destination_uids if uid]
        for uid in dest_uids[:_TRANSFER_DEST_SYNC_MAX]:
            if cancellable is not None and cancellable.is_cancelled():
                log.warning(
                    "Skipping remaining destination body prefetch after move "
                    "(cancelled or out of time)"
                )
                break
            try:
                destination_folder.synchronize_message_sync(
                    camel_uid_to_api(uid), cancellable
                )
            except Exception:
                log.debug(
                    "synchronize_message_sync failed for dest UID %s after move",
                    uid,
                    exc_info=True,
                )
        return dest_uids

    def _resolve_and_sync_moved_destination_uids_unlocked(
        self,
        destination_folder: Camel.Folder,
        source_messages: list[dict],
        destination_uids: list[str],
        *,
        moved_count: int,
        backend: str,
        cancellable: Gio.Cancellable | None = None,
    ) -> list[str]:
        """Learn dest RestIds after Graph omitted ``transferred_uids`` (#404)."""
        dest_uids = [uid for uid in destination_uids if uid]
        graph_like = backend in {"microsoft365", "ews"}
        if not dest_uids and is_heavy_folder_name(destination_folder.get_full_name()):
            # ``refresh_info_sync`` of a large folder ignores its cancellable
            # when the connection is stalled (seen in a stack dump: the helper
            # sat in it for minutes after an Inbox → Archive move, #549). Its
            # only purpose here is to learn destination UIDs for a later
            # reverse-MOVE Undo, which is not worth wedging the account
            # helper. The server did not report the UIDs, so Undo falls back to
            # the queued-op path only.
            log.info(
                "Not refreshing heavy destination %s to learn moved UIDs",
                destination_folder.get_full_name(),
            )
            return []
        if not dest_uids and 0 < moved_count <= _TRANSFER_DEST_RESOLVE_MAX:
            self._refresh_destination_folder_bounded_unlocked(
                destination_folder,
                timeout=_TRANSFER_DEST_REFRESH_TIMEOUT_SECONDS,
                parent=cancellable,
            )
            try:
                dest_uids = self._find_moved_uids_in_folder_unlocked(
                    destination_folder,
                    source_messages,
                    uid_limit=None if not graph_like else max(moved_count * 25, 100),
                    backend=backend or None,
                    cancellable=cancellable,
                )
            except Exception:
                log.debug(
                    "Could not resolve destination UIDs after bounded dest refresh",
                    exc_info=True,
                )
                dest_uids = []
        elif not dest_uids:
            try:
                dest_uids = self._find_moved_uids_in_folder_unlocked(
                    destination_folder,
                    source_messages,
                    uid_limit=(500 if graph_like else None),
                    backend=backend or None,
                    cancellable=cancellable,
                )
            except Exception:
                log.debug(
                    "Could not resolve destination UIDs after move",
                    exc_info=True,
                )
                dest_uids = []
        return self._sync_moved_destination_uids_unlocked(
            destination_folder, dest_uids, cancellable
        )

    def _find_moved_uids_in_folder_unlocked(
        self,
        folder: Camel.Folder,
        source_messages: list[dict[str, Any]],
        *,
        uid_limit: int | None = None,
        backend: str | None = None,
        cancellable: Gio.Cancellable | None = None,
    ) -> list[str]:
        if not source_messages:
            return []

        fingerprints = {
            (
                message.get("subject") or "",
                message.get("from") or "",
                message.get("sort_date") or 0,
            )
            for message in source_messages
        }
        found: list[str] = []
        uids = folder_get_uids(folder)
        if not uids:
            return []

        def stopped() -> bool:
            return cancellable is not None and cancellable.is_cancelled()

        if uid_limit is None:
            for uid in uids:
                if stopped():
                    break
                info = folder_get_message_info(folder, uid)
                if info is None:
                    continue
                message = message_info_to_dict(info, uid=uid, backend=backend)
                fingerprint = (
                    message.get("subject") or "",
                    message.get("from") or "",
                    message.get("sort_date") or 0,
                )
                if fingerprint in fingerprints:
                    found.append(str(uid))
                    if len(found) >= len(fingerprints):
                        break
            return found

        # Graph/EWS: Camel UID order is not newest-first. Score by date, then
        # match only among the newest *uid_limit* headers (#189/#261).
        dated: list[tuple[float, str, dict[str, Any]]] = []
        for uid in uids:
            if stopped():
                return []
            info = folder_get_message_info(folder, uid)
            if info is None:
                continue
            message = message_info_to_dict(info, uid=uid, backend=backend)
            dated.append(
                (float(message.get("sort_date") or 0), str(uid), message)
            )
        dated.sort(key=lambda item: item[0], reverse=True)
        for _sort_date, uid, message in dated[:uid_limit]:
            fingerprint = (
                message.get("subject") or "",
                message.get("from") or "",
                message.get("sort_date") or 0,
            )
            if fingerprint in fingerprints:
                found.append(uid)
                if len(found) >= len(fingerprints):
                    break
        return found

    def _transfer_backend_unlocked(self, account_uid: str) -> str:
        """Lower-case backend name for transfer decisions.

        Must use ``_backend_for_account``: a helper process never lists accounts,
        so ``_accounts_by_uid`` is empty there and an empty backend would make a
        Microsoft 365 move run the post-transfer sync/refresh that is skipped
        for Graph because it hangs (#189, #549).
        """
        resolved = self._backend_for_account(account_uid)
        return resolved.lower() if isinstance(resolved, str) else ""

    def _backend_for_account(self, account_uid: str) -> str | None:
        """Return Camel/EDS backend name for ``account_uid``.

        Helpers often never call ``list_accounts()``, so ``_accounts_by_uid``
        can be empty while folder sync still runs — fall back to the Mail
        Account source on the registry (#463).
        """
        account = self._accounts_by_uid.get(account_uid)
        if account is not None:
            return account.backend
        registry = getattr(self, "registry", None)
        if registry is None:
            return None
        try:
            source = registry.ref_source(account_uid)
        except Exception:
            return None
        if source is None or not source.has_extension("Mail Account"):
            return None
        try:
            return source.get_extension("Mail Account").get_backend_name()
        except Exception:
            return None

    def _apply_message_flagged_unlocked(
        self,
        folder: Camel.Folder,
        account_uid: str,
        folder_name: str,
        message_uid: str,
        flagged: bool,
        *,
        backend: str | None = None,
    ) -> bool:
        if backend is None:
            backend = self._backend_for_account(account_uid)
        return _apply_message_flagged(
            folder,
            message_uid,
            flagged,
            backend=backend,
            on_flagged_changed=lambda value: self._update_cached_message_flags(
                account_uid, folder_name, message_uid, flagged=value
            ),
        )

    def _apply_message_flags_unlocked(
        self,
        folder: Camel.Folder,
        account_uid: str,
        folder_name: str,
        message_uid: str,
        mask: int,
        value: int,
    ) -> bool:
        return _apply_message_flags(
            folder,
            message_uid,
            mask,
            value,
            on_seen_changed=(
                lambda seen: self._update_cached_message_flags(
                    account_uid, folder_name, message_uid, seen=seen
                )
                if mask & Camel.MessageFlags.SEEN
                else None
            ),
            on_flagged_changed=(
                lambda flagged: self._update_cached_message_flags(
                    account_uid, folder_name, message_uid, flagged=flagged
                )
                if mask & Camel.MessageFlags.FLAGGED
                else None
            ),
        )

    def _update_cached_message_flags(
        self,
        account_uid: str,
        folder_name: str,
        message_uid: str,
        *,
        seen: bool | None = None,
        flagged: bool | None = None,
        attachments: bool | None = None,
    ) -> None:
        # Copy-on-write: never mutate flags dicts that may still be referenced by
        # MessageListItem rows. In-place updates make the context menu read the
        # new value while the list flag icon stays stale until rebind (#289).
        index = self._folder_indexes.get((account_uid, folder_name))
        if index is None:
            return
        for position, message in enumerate(index.messages):
            if message.get("uid") == message_uid:
                merged = dict(message.get("flags") or {})
                if seen is not None:
                    merged["seen"] = seen
                if flagged is not None:
                    merged["flagged"] = flagged
                if attachments is not None:
                    merged["attachments"] = attachments
                updated = dict(message)
                updated["flags"] = merged
                index.messages[position] = updated
                break

    def _mirror_flag_result_to_folder_caches(
        self,
        account_uid: str,
        folder_name: str,
        result: dict[str, Any],
        *,
        message_uid: str | None = None,
    ) -> None:
        """Apply flag mutation results to RAM + on-disk folder index (#445).

        Helper processes update Camel and their own ``_folder_indexes``, but the
        UI paints folder switches from ``folder_index_cache`` first. Without
        mirroring here, flagged/unread flips look sticky in the current list
        then vanish when switching inbox and back.
        """
        updates = list(result.get("updates") or [])
        flags_only = result.get("flags")
        if not updates and message_uid and isinstance(flags_only, dict):
            updates = [{"uid": message_uid, "flags": flags_only}]
        if not updates and not (
            result.get("folder_unread") is not None
            and result.get("folder_total") is not None
        ):
            return

        for item in updates:
            uid = item.get("uid")
            flags = item.get("flags") or {}
            if not uid or not isinstance(flags, dict):
                continue
            self._update_cached_message_flags(
                account_uid,
                folder_name,
                str(uid),
                seen=flags["seen"] if "seen" in flags else None,
                flagged=flags["flagged"] if "flagged" in flags else None,
            )

        unread = result.get("folder_unread")
        total = result.get("folder_total")
        if unread is not None and total is not None:
            self._update_cached_folder_counts(
                account_uid, folder_name, int(unread), int(total)
            )

        index = self._folder_indexes.get((account_uid, folder_name))
        if index is not None:
            if _folder_index_is_cacheable(index) or index.messages:
                folder_index_cache.save(
                    account_uid,
                    folder_name,
                    index.messages,
                    index.unread,
                    index.total,
                    grow_only=is_heavy_folder_name(folder_name),
                )
            return

        # No RAM index in this process (UI process: helpers own Camel):
        # patch the shared disk cache so the next folder open is not stale.
        cached = folder_index_cache.load(account_uid, folder_name)
        if cached is None or not updates:
            return
        messages, cached_unread, cached_total = cached
        by_uid = {
            str(item["uid"]): dict(item.get("flags") or {})
            for item in updates
            if item.get("uid")
        }
        patched: list[dict] = []
        changed = False
        for message in messages:
            uid = str(message.get("uid") or "")
            flag_patch = by_uid.get(uid)
            if flag_patch is None:
                patched.append(message)
                continue
            merged = dict(message.get("flags") or {})
            merged.update(flag_patch)
            updated = dict(message)
            updated["flags"] = merged
            patched.append(updated)
            changed = True
        if not changed and unread is None:
            return
        folder_index_cache.save(
            account_uid,
            folder_name,
            patched,
            int(unread) if unread is not None else cached_unread,
            int(total) if total is not None else cached_total,
            grow_only=is_heavy_folder_name(folder_name),
        )

    def _update_cached_folder_counts(
        self, account_uid: str, folder_name: str, unread: int, total: int
    ) -> None:
        index = self._folder_indexes.get((account_uid, folder_name))
        if index is not None:
            index.unread = unread
            index.total = total

    def _merge_moved_messages_into_dest_cache_unlocked(
        self,
        account_uid: str,
        dest_name: str | None,
        *,
        source_messages: list[dict],
        destination_uids: list[str],
        moved_count: int,
    ) -> tuple[int, int]:
        """Update destination folder cache after a move without wiping it.

        Returns ``(unread, total)`` for sidebar badges. Prepend dest-UID rows
        when Graph/Camel returned them. If dest RestIds are unknown, bump
        counts only — do not park source Inbox UIDs as openable Archive rows
        (#404).
        """
        if not dest_name:
            return -1, -1

        key = (account_uid, dest_name)
        index = self._folder_indexes.get(key)
        if index is None:
            cached = folder_index_cache.load(account_uid, dest_name)
            if cached is not None:
                messages, unread, total = cached
                index = _FolderMessageIndex(
                    messages=list(messages),
                    unread=unread,
                    total=total,
                )
                self._store_folder_index(account_uid, dest_name, index)

        if index is None:
            # No prior cache. Do not create one from the moved messages alone:
            # it would be taken for the folder's contents, and the folder would
            # list only those until a refresh (#609). Opening the folder builds
            # its index from Camel; counts come from the next poll.
            return -1, -1

        by_order = list(source_messages)
        new_messages: list[dict] = []
        if destination_uids:
            for offset, dest_uid in enumerate(destination_uids):
                base = dict(by_order[offset]) if offset < len(by_order) else {}
                base["uid"] = dest_uid
                base.pop("moved_provisional", None)
                new_messages.append(base)

        if not new_messages:
            if moved_count > 0:
                added_unread = sum(
                    1
                    for message in by_order
                    if not (message.get("flags") or {}).get("seen", False)
                )
                if index.unread >= 0:
                    index.unread += added_unread
                if index.total >= 0:
                    index.total += max(0, moved_count)
                else:
                    index.total = len(index.messages)
                folder_index_cache.save(
                    account_uid,
                    dest_name,
                    index.messages,
                    index.unread,
                    index.total,
                )
            return index.unread, index.total

        def _fingerprint(message: dict) -> tuple[str, str, int | float]:
            return (
                message.get("subject") or "",
                message.get("from") or "",
                message.get("sort_date") or 0,
            )

        existing_uids = {
            message.get("uid") for message in index.messages if message.get("uid")
        }
        prepend: list[dict] = []
        added_unread = 0
        for message in new_messages:
            uid = message.get("uid")
            fingerprint = _fingerprint(message)
            if uid and uid in existing_uids:
                continue

            replaced = False
            if fingerprint != ("", "", 0):
                for offset, existing in enumerate(index.messages):
                    if _fingerprint(existing) != fingerprint:
                        continue
                    if is_moved_provisional(existing) and not is_moved_provisional(
                        message
                    ):
                        index.messages[offset] = message
                        existing_uids.add(uid)
                        replaced = True
                    else:
                        replaced = True
                    break
            if replaced:
                continue

            prepend.append(message)
            if uid:
                existing_uids.add(uid)
            if not (message.get("flags") or {}).get("seen", False):
                added_unread += 1

        if prepend:
            index.messages = prepend + index.messages
            if index.unread >= 0:
                index.unread += added_unread
            if index.total >= 0:
                index.total += len(prepend)
            else:
                index.total = len(index.messages)
            # Full list, not just ``prepend``: the merge replaces the folder's
            # contribution so counts stay idempotent (#544).
            self._merge_correspondents_from_folder(
                account_uid, dest_name, index.messages
            )

        folder_index_cache.save(
            account_uid,
            dest_name,
            index.messages,
            index.unread,
            index.total,
        )
        return index.unread, index.total

    def _remove_messages_from_cache(
        self,
        account_uid: str,
        folder_name: str,
        message_uids: list[str],
        unread: int,
        total: int,
    ) -> None:
        uid_set = set(message_uids)
        index = self._folder_indexes.get((account_uid, folder_name))
        if index is None:
            # Still drop from disk so a later cache seed cannot resurrect UIDs.
            cached = folder_index_cache.load(account_uid, folder_name)
            if cached is None:
                return
            messages, _cached_unread, _cached_total = cached
            messages = [
                message
                for message in messages
                if message.get("uid") not in uid_set
            ]
            folder_index_cache.save(
                account_uid, folder_name, messages, unread, total
            )
            return
        index.messages = [
            message
            for message in index.messages
            if message.get("uid") not in uid_set
        ]
        index.unread = unread
        index.total = total
        folder_index_cache.save(
            account_uid,
            folder_name,
            index.messages,
            index.unread,
            index.total,
        )

    def _invalidate_folder_index(
        self, account_uid: str, folder_name: str | None
    ) -> None:
        if not folder_name:
            return
        # Archive/Trash/Junk indexes are grown progressively across Graph pages.
        # Folder::changed during refresh/cancel must not delete that work — a
        # follow-up Camel summary rebuild collapses thousands of headers and
        # then prepare_content_refresh forces a full delta reset (#208).
        if is_heavy_folder_name(folder_name):
            existing = self._folder_indexes.get((account_uid, folder_name))
            disk = folder_index_cache.load(account_uid, folder_name)
            kept = max(
                len(existing.messages) if existing is not None else 0,
                len(disk[0]) if disk is not None else 0,
            )
            log.info(
                "Heavy-folder skip index invalidate for %s/%s "
                "(keeping %d indexed headers)",
                account_uid,
                folder_name,
                kept,
            )
            return
        self._folder_indexes.pop((account_uid, folder_name), None)
        folder_index_cache.invalidate(account_uid, folder_name)

    @staticmethod
    def guess_inbox(folders: list[dict]) -> str | None:
        return guess_inbox_name(folders)
