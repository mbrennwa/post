# Mail I/O threading

Post keeps the GTK main loop free of blocking Camel / EDS work (#443).

**Shipped contract (#422 / Phase 3–4):** one Camel **helper process per account**,
always on in the product. Each helper uses **private** Camel data/cache under
`~/.cache/post/camel-helper/<account>/` so processes do not share
`~/.local/share/evolution` (shared-store mode caused mid-read exits; #439 / #445).
There is no supported helpers-off mode in the UI.

**First launch / new helper cache:** helper Camel caches start empty — message
bodies re-download into the per-account cache (no automatic copy from
`~/.cache/evolution`).

**Lanes (#435):** M365 background folder STATUS can run on Graph HTTP
(`post-graph-http`) without holding that account’s Camel. Inside one helper,
Camel work stays **serial**. Cross-account isolation (kill/respawn one helper
without taking the window or other accounts) is the Phase 3 win. True dual-Camel
overlap inside one Gmail process was deferred — not part of the shipped end state.

**Architecture:**

```
┌─────────────────────┐  MailService jobs         ┌──────────────────────────┐
│  GTK main thread    │  submit_job / *_async     │  helper acct A (Camel)   │
│  (UI only)          │ ─────────────────────────►│  private data+cache dirs │
│                     │                           ├──────────────────────────┤
│                     │ ─────────────────────────►│  helper acct B (Camel)   │
│                     │  M365 bg STATUS (HTTP)    ├──────────────────────────┤
│                     │ ─────────────────────────►│  post-graph-http (Soup)  │
│                     │ ◄── GLib.idle_add ─────── │                         │
└─────────────────────┘                           └──────────────────────────┘
```

## Architecture

- **`post.mail.camel_helper`** — per-account helper process (`python3 -m post.mail.camel_helper --account-uid …` / `post-camel-helper`). Owns **one** `MailSession` and a private mail I/O thread in that process. Sets private Camel dirs via `post.mail.camel_paths` before connect (#445). Bound to a single `--account-uid` on connect (#451). UI talks length-prefixed JSON on stdin/stdout (`camel_ipc.py`). **`camel_ipc.read_message` loops until the full frame arrives** — raw `Popen` pipes may short-read (~64 KiB); treating that as EOF desynced IPC and surfaced as `camel helper process exited` on larger bodies (#445).
- **`post.mail.camel_runtime`** — UI supervisor: spawn / call / watchdog timeout → **kill** / respawn; `CamelRuntimePool` keyed by account. Helpers set `POST_MAIL_CAMEL_HELPER_PROCESS=1` so they do not nest.
- **`post.mail.camel_paths`** — resolves Camel `user_data` / `user_cache`: helper env overrides → `~/.cache/post/camel-helper/<account>/{data,cache}`; otherwise system `~/.local/share/evolution` + `~/.cache/evolution` (non-helper / legacy).
- **`post.mail.io_thread`** — used **inside** each helper. The UI must not treat a shared `post-mail-io` as the place for Camel `*_sync`; account Camel work goes through helper IPC.
- **`MailService`** (`post.mail.eds`) — job facade (#425 / #435 / #437 / #445). Prefer `submit_job` with `account_uid`. Camel-backed methods (`read_message`, `list_folders`, `move_messages`, **`save_draft` / `empty_folder` / `delete_folder`**, **flag toggles / set seen**, offline downsync / arrival prefetch, …) proxy to the account helper — do **not** mix helper reads with in-process `run_on_mail_thread` writes (split-brain on private vs system Evolution dirs; #445 / #503). Intentional UI-process exceptions stay non-mutating (MIME classify / rare Graph STATUS). After helper flag mutations, **`_mirror_flag_result_to_folder_caches`** updates the UI RAM index and shared `folder_index_cache` so flagged/unread survives folder switches (the UI paints from disk cache first). M365 Graph STATUS stays in-process on `post-graph-http` (#435); OAuth tokens for Graph may be fetched via the helper. Startup uses `connect_async`; quit uses `shutdown_async` (#443).
- **Epic lanes (#422 / #435)** — `foreground` = folder you’re in, open, send; `background` = maintenance. Same `(account, folder)` stays one-at-a-time (`FolderJobLock`). Per-helper Camel stays serial; **cross-account** isolation is the Phase 3 win.
- **M365 background STATUS** — Graph folder counts on **`post-graph-http`** (Soup), not a second Camel `*_sync`.
- **Offline / Archive hold (#449 / #451)** — opening a heavy folder holds **that account’s** full-account offline body crawl while its header indexer runs; other accounts keep crawling. Offline downsync and arrival FETCH run via `MailService` on the account helper. See [offline-body-cache.md](offline-body-cache.md).
- **Kill / respawn** — `kill_account_camel_helper` / job watchdog timeout terminates that account’s helper; other accounts keep working. `invalidate_account_connection` stops the helper and clears UI caches. `shutdown_async` / `shutdown_sync` shuts down all helpers, in parallel (#561). A helper reads stdin **unbuffered**: its reader thread is still blocked when the process exits, and a buffered reader made that exit take about a second and abort.
- **Quit (#561)** — once the send / move gates and dialogs are done, the main window is hidden and mail shutdown continues on a worker. The hidden window stays registered to keep the application alive. Opening Post (or a `mailto:` link) during that time starts a fresh process after the old one finishes, instead of presenting the closing window.
- **UI / mail modules** — must not call `get_mail_io_thread()`. Queue work through `MailService`. `app.py` starts the UI mail thread at startup and connects EDS off GTK via `MailService.connect_async` (#443).

## Rules for contributors

1. **Never call `MailIoThread.run_sync()` / `run_on_mail_thread()` from the GTK thread** — it blocks the UI. From GTK use `MailService.submit_interactive` / `submit_front` / `submit_background` / `submit_job` or `*_async` (not `get_mail_io_thread()`). Fixed examples (#443): sidebar Archive “read and unflagged” count; quit uses `shutdown_async` (not `shutdown_sync` on GTK); Add-to-calendar lists EDS calendars off GTK; startup uses `MailService.connect_async`.
2. **Never call `Camel.*_sync` directly from UI or ad-hoc worker threads** — go through `MailService` (product path is helper IPC).
3. **One `MailSession` per process** — in a helper, that session is for one account; do not add a second in-process session in the UI process. Do not reintroduce legacy per-thread worker sessions in the UI.
4. **Password / OAuth prompts** — use `GLib.idle_add` to show dialogs on the GTK thread; mail thread waits on the result. Do **not** call GOA `EnsureCredentials` synchronously from the GTK thread (compose must not preflight on the UI thread; see #156). Nested `GLib.MainLoop` for password/folder dialogs is intentional (modal); do not use that pattern for Camel/EDS I/O.
5. **Outbound send** — compose persists to outbox first, then delivers via Camel `transport.send_to_sync` on the account helper. No `smtplib` send path. Send and draft save use a **finite** cancellable timeout; draft failures/timeouts fall back to the local draft queue.
6. **Offline body download** — `OfflineBodySyncCoordinator` schedules the crawl in the UI; Camel `downsync_sync` / arrival FETCH run through `MailService` APIs on the account helper (#451). Each folder downsync is bound by a **30s** per-folder timeout so one slow folder cannot pin that account’s Camel for minutes (#197); a folder timeout does **not** cancel the rest of the account pass (#208). Folders are ordered ordinary → Archive → Trash → Junk. Interactive work preempts between folders via yield. **Arrival prefetch (#372)** is a separate per-UID queue (15s timeout, 20-UID burst cap). It does **not** use full-account downsync and is **not** paused by the Archive hold. See [offline-body-cache.md](offline-body-cache.md).
7. **Sync watcher setup** — `MailSyncWatcher` store/folder signal wiring runs as **background** mail-I/O work so folder search can preempt it. Preempt also cancels in-flight sidebar folder lists.
8. **Search** — interactive work in the account helper: Camel folder search (`query_to_sexp` → `camel_folder_search_sync`, EDS ≥ 3.62) over that helper's summary (#513, #535). The UI does not filter a folder-index. Cancellable; preempts offline downsync. See [offline-body-cache.md](offline-body-cache.md).
9. **Correspondents / autocomplete** — build from cached folder tree + folder indexes only; never connect a store just for compose autocomplete (#156).
10. **GOA EnsureCredentials** — D-Bus call uses a finite timeout (not `-1`) so a wedged Online Accounts account cannot pin Camel forever.
11. **Per-account Take offline** — first connect / `set_online_sync` must honor `get_account_user_online`, not only global network availability. From GTK use `submit_front` (never `run_sync`).
12. **Network monitor reconnect (#400)** — `Gio.NetworkMonitor` callbacks run on GTK. `MailService.set_network_available` / `go_online_sync` must **`submit_front`** (never `run_sync` from GTK). Per-store `set_online_sync` uses a **15s** cancellable; one failed/expired OAuth account must not block the rest. Prefer a single offline→online pass (flag + clear folder indexes + timed sync); do not call `go_online_sync` after `set_network_available` from the window.
13. **Folder transfer / Archive (#189/#404/#462/#461/#503/#502/#499)** — Interactive Archive/Trash/move/seen/flagged are **local-first**: update the list from the Camel result immediately, persist a `QueuedOperation`, apply local Camel state via a short helper RPC, and return without waiting on Graph/IMAP MOVE. Sidebar bulk Archive (All / Read / Read+Unflagged) selects every UID in the helper summary (`get_folder_messages(..., full=True)`, not the on-screen page) then calls the same local-first `archive_messages` (#461/#513). Server work flushes **serially per account through the Camel helper**, **one queued operation per helper call** (`flush_next_account_operation`, #549) — never against the UI process Evolution dirs. The UI loops the calls, so the helper lock is free between operations, and it pauses while an interactive call is waiting (`has_interactive_work_pending`, bounded to 30 s) because the lock is not fair. An in-flight server MOVE is deliberately not cancelled to serve a read: it is a server write. Coalesce consecutive same-folder batches; never toast “try again” for a busy transfer. While a queue entry is flushing, the helper writes a disk **flush lease** (`.flushing`) so the UI process cannot coalesce new UIDs into that in-flight op (#503). Helper kill/timeout clears all flush leases and reschedules flush so durable ops resume after respawn. Hard flush failure keeps the queue entry, clears durable pending for those UIDs, and reloads the folder list so rows return (#503). `transfer_messages_to_sync` still uses a finite `Gio.Cancellable` timeout; soft-succeed when source UIDs are already gone — on **partial** soft-succeed, rewrite the queue entry to the **remaining** UIDs (do not delete the whole op). After move (including soft-succeed), prune Camel `FolderSummary` UIDs locally (Evolution-style). The openable row is the destination UID in that summary. Do **not** park Inbox RestIds as openable Archive rows. For a small interactive move, a **bounded** dest `refresh_info` (8s) plus per-UID `synchronize_message_sync` learns dest ids; do **not** block UI completion on unbounded Graph `refresh_info_sync` of a 29k Archive. For `microsoft365` / `ews` bulk, skip post-transfer full-folder `synchronize_sync` / `refresh_info_sync` (#189). Account transfer-busy / not-responding badges still escalate on timeout during flush; do **not** refuse new interactive commands — queue them. **Pending local removals** are durable under `~/.config/post/pending-removals/` (#503): every list path (`get_folder_messages`, `list_messages_page`) must subtract them; do **not** prune Camel `FolderSummary` before MOVE (transfer still needs those UIDs). Pending removals must not reappear on Inbox refresh until flush completes (#261/#502). **Undo (#499):** arm Undo immediately from source UIDs on local-first success (toast + Ctrl+Z). While still queued, Undo cancels those UIDs from the operation queue, clears pending removals, and restores the list from the Camel summary (it still has them). Flush returns `undo_events` with destination folder/UIDs; background flush notifies the UI so a pending undo upgrades to reverse-MOVE. Undo after flush (or while a flush lease is held) uses `move_messages_immediate` — a real transfer, not another local-first queue entry. **Quit** waits for in-flight Archive/move/trash, the operation queue, and outbound send via async gates + `shutdown_async` so the GTK loop keeps pumping (#443); do not call `shutdown_sync` from GTK. **If Graph ignores cancel:** terminate that account’s **helper process** (#437); do not add a second in-process Camel session in the UI.
14. **Folder stats / count refresh (#197 / #435)** — Non-M365: Camel STATUS via the account helper. **M365:** sidebar / STATUS-style counts prefer Graph HTTP on `post-graph-http`. Grow-only `folder-status` cache rules still apply.
15. **Heavy-folder refresh (#208 / #513)** — Archive / All Mail / Trash / Junk show a page of the helper Camel summary (newest `MESSAGE_LIST_UI_BIND_CAP` rows, plus the summary total). The list is not a folder-index. A chunked background `continue_heavy_folder_index` still refreshes Camel in the helper; each slice returns that summary page, not a second UID set. **Do not** call this indexer with server refresh from offline body sync. Opening a heavy folder: (1) show the local summary page immediately, (2) async `refresh_info` in the helper so interactive mail I/O can run during Graph fetch. While the refresh is in progress the list is whatever the summary currently contains. **Sidebar STATUS** for heavy folders: M365 prefers Graph `totalItemCount` (#435); otherwise store FolderInfo REFRESH, persisted as a **grow-only** high-water mark (`folder-status` cache). Camel local-summary sizes must never be labeled “on server.”
16. **EDS registry / calendars (#443)** — `SourceRegistry.new_sync` is blocking D-Bus. Startup connects via `MailService.connect_async`; Add-to-calendar lists writable calendars off GTK (`run_async` / worker thread). Do not call `list_writable_calendars()` or `MailService.connect()` from the GTK thread in new code.
17. **Cached reads and the helper lock (#549)** — The helper runs one `call` at a time (`_serial`), and inside it Camel work runs on one mail I/O thread. A message that is already on disk must not wait for either. `MailService.read_message` first asks the helper for a **side-channel** `read_cached` (same mechanism as `summary_page`; no `_serial`): the helper answers on its own short-lived thread with `read_cached_message`, which uses a folder this helper already opened (`_open_folders`, valid only while its store is the current one), Camel's on-disk copy (`_try_message_cached`), and the shared `_message_result_from_mime` — never `run_on_mail_thread`, never the server, never a state change. `None` (helper not running, folder not opened yet, no local copy, or no answer in 5 s) falls through to the serialized `read_message`, which can download. The fast path does not mark the message seen; it sets `needs_mark_seen` and the window marks it through the normal local-first flag path. A serialized read that waits for `_serial` gives up after 30 s with `CamelHelperBusy` (not `CamelHelperTimeout`; nothing was sent) and the reader says "Mail is still busy syncing this account", never "server did not respond". After 2 s of waiting the reader shows "Waiting for pending mail changes to sync…" (`set_message_wait_listener`). Do not add helper methods that hold `_serial` for a whole queue; split them into one bounded step per call. **Local lists** (`get_folder_messages(sync=False)`) wait at most 3 s for a busy helper; then they are answered without `_serial` from the helper's in-memory summary (side-channel `summary_page`) or, failing that, Post's on-disk folder index (source `disk_cache`), and the busy work is asked to stop if it is background work. Only when there is nothing local to show does the list wait for the helper. **Post-move cleanup** (dest UID learning, body prefetch, post-transfer sync/refresh) is best-effort and runs inside `_best_effort_scope`: one deadline (30 s sync, 15 s tail), registered as the helper's background cancellable so foreground work can preempt it, and every Camel call in it receives that cancellable — never `None`. The post-move commit (which expunges on IMAP) gets only the deadline, never preemption. A heavy destination (Archive etc.) is never refreshed to learn moved UIDs (`refresh_info_sync` ignored its cancellable in a stack dump), so Undo after the flush has no destination UID there unless the server reported it. Transfer code must get the backend from `_transfer_backend_unlocked` / `_backend_for_account`, never `_accounts_by_uid` (empty in a helper, which made Graph moves run the sync/refresh that is skipped for Graph). A pending-removal marker with no queued operation behind it and older than 2 minutes is dropped by `flush_operation_queue` (UI process, runs even when the queue is empty). The server MOVE itself stays uncancelled. For a wedged helper, `kill -USR1 <helper pid>` dumps every thread's Python stack into `post.log`.

## Debugging

Post always writes a rotating application log to
``$XDG_STATE_HOME/post/post.log`` (default ``~/.local/state/post/post.log``),
2 MiB × 3 backups. Default levels: **INFO+** to the file, **WARNING+** to
stderr/journal. Settings → About → **Open Log File** opens it for bug reports.

Set `POST_LOG_LEVEL=DEBUG` when launching Post to enable mail I/O task tracing
(`post.mail.io_thread`) and send-phase logs (`post.mail.eds`), and to raise both
file and stderr verbosity:

```bash
POST_LOG_LEVEL=DEBUG PYTHONPATH=src python3 -m post.main
# or
POST_LOG_LEVEL=DEBUG ./run.sh
```

Mail I/O tasks that run longer than **10s** also emit **WARNING** lines (`still running` / `slow finish`) with `func=` and elapsed time — useful for soft hangs where the UI sits on “Loading …” behind a Camel call (#197).

A helper RPC that waits more than **1s** behind another call on the same account logs `camel helper call blocked` (account, waiting `method`, in-flight `behind`, `busy_for`, `waited`), then repeats every **10s** until it runs. `camel helper call unblocked` records how long the wait lasted.

For folder search diagnostics (#120), also set `POST_DEBUG_SEARCH=1` (or use `POST_LOG_LEVEL=DEBUG`):

```bash
POST_DEBUG_SEARCH=1 PYTHONPATH=src python3 -m post.main
```

Search trace lines use the `post.search` logger and show load scheduling, mail-thread work, filter progress, and UI callback drops.

Without `POST_LOG_LEVEL`, stderr stays at WARNING+; the on-disk log still records INFO+.

## Unit tests

Mail-thread dispatcher behaviour is covered in `tests/test_io_thread.py`.  
`MailService` job facade and dispatch are covered in `tests/test_mail_job_api.py`, `tests/test_eds_*.py`, and `tests/test_send_background.py`.  
Epic lanes / folder lock / M365 Graph HTTP routing: `tests/test_lane_dispatch.py` (#435).  
Per-account Camel helpers / kill isolation: `tests/test_camel_helper_runtime.py` (#437).  
Helper Camel path isolation: `tests/test_camel_paths.py` (#445).  
Helper flag routing (no split-brain): `tests/test_helper_flag_routing.py` (#445).  
`tests/test_mail_threading_contract.py` forbids UI/mail modules from calling `get_mail_io_thread`.

Run the suite:

```bash
PYTHONPATH=src python3 -m pytest
```

## Manual soak — #422 acceptance

Run before closing epic [#422](https://github.com/mbrennwa/post/issues/422) (Phase 5 / [#453](https://github.com/mbrennwa/post/issues/453)). Confirm helper dirs under `~/.cache/post/camel-helper/`.

| Scenario | Pass criteria | Pass |
|----------|---------------|------|
| Two accounts active | Open/send on A while B does Archive or body crawl; A stays responsive | ☑ |
| Archive catch-up vs Inbox | Open Archive on one account; Inbox still usable; other accounts’ offline crawl not globally cancelled (#449) | ☑ |
| Send during sync | Compose/send while sync or heavy index runs; GTK stays live | ☑ |
| Kill / stuck account | Kill or wedge one helper; other account works; killed account recovers after respawn | ☑ |
| Quit | Quit with multiple helpers; clean exit, no Force Quit | ☑ |

Supporting evidence: automated helper soak 2026-09-18 (PR #447); Phase 5 automated acceptance soak 2026-09-19 (#453) — concurrent multi-account Inbox, Archive-vs-Inbox, account-scoped hold unit test, post-I/O ping, kill/respawn, multi-helper shutdown. GTK compose click-through not automated (helper responsiveness used as proxy for “send during sync”).

## Ongoing regression (optional)

Use after mail-threading, send, or shutdown changes. Not required to close #422.

### Send path

| Scenario | Account | Pass |
|----------|---------|------|
| SSL :465 SMTP send | Hoststar | ☐ |
| OAuth send | Gmail | ☐ |
| Send with attachment (HTML + file) | Hoststar | ☐ |
| Close compose during send → toast, deferred close | Any | ☐ |
| Sent folder copy after send | Any | ☐ |
| Offline → outbox queue → reconnect → flush | Any | ☐ |

### Read / UI responsiveness

| Scenario | Pass |
|----------|------|
| Folder switch + scroll while sync runs | ☐ |
| Search | ☐ |
| Reply / forward (loads source message) | ☐ |
| Open attachment | ☐ |
| Move / archive + undo | ☐ |
| Sidebar folder refresh / account reload | ☐ |
| Compose address autocomplete (correspondents) | ☐ |
| Edit draft with attachments → send | ☐ |

### Lifecycle

| Scenario | Pass |
|----------|------|
| Launch → sync → send (GTK stays responsive during EDS connect) | ☐ |
| Quit during active send → relaunch (no hang / Force Quit) | ☐ |
| Quit during Archive move → flush completes without GTK freeze | ☐ |
| Network off → on → folders reload | ☐ |
| Archive “read and unflagged” confirm while Archive index runs | ☐ |
| Add to calendar while mail I/O is busy | ☐ |
| Cold start: open bodies on two accounts | ☐ |
| Mark unread → leave folder → return (sticky; no split-brain) | ☐ |
| M365 STATUS via Graph HTTP while Inbox is open | ☐ |

Plain unencrypted SMTP: N/A if no test account (Hoststar covers SSL :465 + PLAIN auth).
