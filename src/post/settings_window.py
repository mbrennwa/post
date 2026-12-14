# Copyright (C) 2026 mbrennwa
# SPDX-License-Identifier: GPL-3.0-or-later

"""Application settings."""

from __future__ import annotations

import logging
import os
import threading
from collections.abc import Callable

import gi

gi.require_version("Adw", "1")
gi.require_version("Gtk", "4.0")
gi.require_version("Gio", "2.0")

from gi.repository import Adw, GLib, Gio, Gtk

from post import _ISSUE_TRACKER_URL, _PROJECT_HOMEPAGE, get_app_description, get_version
from post.logging_setup import log_file_path, open_log_file_uri

from post.mail import MailService
from post.mail.accounts import (
    EDS_LOCAL_DISPLAY_NAME,
    LocalMailConfig,
    apply_local_mail_config,
    default_local_mail_config,
    default_spool_path,
    is_builtin_local_store_empty,
    read_local_mail_config,
    validate_local_mail_config,
)
from post.preferences import (
    MESSAGE_APPEARANCE_ACCEPT_SENDER,
    MESSAGE_APPEARANCE_ADAPT_BACKGROUND,
    MESSAGE_APPEARANCE_ADAPT_TEXT,
    SEND_DELAY_PRESETS,
    MessageAppearance,
    OFFLINE_BODY_SYNC_ALL,
    OFFLINE_BODY_SYNC_LAST_MONTH,
    OFFLINE_BODY_SYNC_LAST_YEAR,
    OFFLINE_BODY_SYNC_OFF,
    OfflineBodySyncMode,
    get_account_offline_body_sync,
    get_account_signature,
    get_load_remote_content,
    get_message_appearance,
    get_send_delay_seconds,
    get_show_evolution_local,
    is_account_offline_body_sync_unset,
    send_delay_label,
    set_account_offline_body_sync,
    set_account_signature,
    set_load_remote_content,
    set_message_appearance,
    set_send_delay_seconds,
    set_show_evolution_local,
)
from post.toast import show_error_toast

log = logging.getLogger(__name__)

_SIGNATURE_EDITOR_MIN_HEIGHT = 120

SetStatus = Callable[[str], None]
OnSaved = Callable[[], None]
OnLoadRemoteContentChanged = Callable[[bool], None]
OnMessageAppearanceChanged = Callable[[MessageAppearance], None]
OnOfflineBodySyncChanged = Callable[[str, OfflineBodySyncMode], None]

_MESSAGE_APPEARANCE_LABELS = (
    "Adapt text",
    "Adapt background",
    "Accept sender format",
)
_MESSAGE_APPEARANCE_VALUES: tuple[MessageAppearance, ...] = (
    MESSAGE_APPEARANCE_ADAPT_TEXT,
    MESSAGE_APPEARANCE_ADAPT_BACKGROUND,
    MESSAGE_APPEARANCE_ACCEPT_SENDER,
)

_OFFLINE_SYNC_LABELS = ("Off", "Last month", "Last year", "Everything")
_OFFLINE_SYNC_VALUES: tuple[OfflineBodySyncMode, ...] = (
    OFFLINE_BODY_SYNC_OFF,
    OFFLINE_BODY_SYNC_LAST_MONTH,
    OFFLINE_BODY_SYNC_LAST_YEAR,
    OFFLINE_BODY_SYNC_ALL,
)
_REMOTE_OFFLINE_BACKENDS = frozenset(
    {"imap", "imapx", "ews", "microsoft365", "pop3"}
)


class SettingsDialog(Adw.PreferencesWindow):
    def __init__(
        self,
        *,
        parent: Gtk.Window,
        mail: MailService,
        set_status: SetStatus,
        on_saved: OnSaved,
        on_load_remote_content_changed: OnLoadRemoteContentChanged | None = None,
        on_message_appearance_changed: OnMessageAppearanceChanged | None = None,
        on_offline_body_sync_changed: OnOfflineBodySyncChanged | None = None,
    ) -> None:
        super().__init__(transient_for=parent, modal=True)
        self.set_title("Settings")
        self.set_default_size(760, 520)
        # #235: hiding and re-presenting this window leaves close broken after the
        # next About-link open. Destroy on close so each open is a fresh instance.
        self.set_hide_on_close(False)
        application = parent.get_application()
        if application is not None:
            self.set_application(application)
        self._parent = parent
        self._mail = mail
        self._set_status = set_status
        self._on_saved = on_saved
        self._remote_content_changed_callback = on_load_remote_content_changed
        self._message_appearance_changed_callback = on_message_appearance_changed
        self._offline_body_sync_changed_callback = on_offline_body_sync_changed
        self._saving = False
        self._save_again = False
        self._loading_settings = True
        self._local_mail_save_id: int | None = None

        existing = read_local_mail_config(mail.registry)
        self._config = existing or default_local_mail_config()

        self.add(self._build_reading_page())
        self.add(self._build_composing_page())
        self.add(self._build_offline_mail_page())
        self.add(self._build_local_mail_page())
        self.add(self._build_about_page())
        self._loading_settings = False
        self.connect("destroy", self._on_signature_dialog_closed)

    def _build_reading_page(self) -> Adw.PreferencesPage:
        page = Adw.PreferencesPage()
        page.set_title("Display")
        page.set_icon_name("mail-read-symbolic")

        group = Adw.PreferencesGroup()

        self._remote_content_row = Adw.SwitchRow(title="Load Remote Content")
        self._remote_content_row.set_subtitle(
            "Show remote images and linked resources in HTML messages"
        )
        self._remote_content_row.set_active(get_load_remote_content())
        self._remote_content_row.connect(
            "notify::active", self._on_remote_content_row_changed
        )
        group.add(self._remote_content_row)

        self._message_appearance_row = Adw.ComboRow(title="Message Appearance")
        self._message_appearance_row.set_subtitle(
            "How HTML messages adapt to Post's light or dark style"
        )
        appearance_model = Gtk.StringList.new(list(_MESSAGE_APPEARANCE_LABELS))
        self._message_appearance_row.set_model(appearance_model)
        current_appearance = get_message_appearance()
        try:
            appearance_index = _MESSAGE_APPEARANCE_VALUES.index(current_appearance)
        except ValueError:
            appearance_index = 0
        self._message_appearance_row.set_selected(appearance_index)
        self._message_appearance_row.connect(
            "notify::selected", self._on_message_appearance_row_changed
        )
        group.add(self._message_appearance_row)
        page.add(group)
        return page

    def _build_offline_mail_page(self) -> Adw.PreferencesPage:
        page = Adw.PreferencesPage()
        page.set_title("Offline")
        page.set_icon_name("network-offline-symbolic")

        group = Adw.PreferencesGroup()
        group.set_title("Download Message Bodies")
        group.set_description(
            "Downloads copies of message bodies so you can read mail and "
            "search message text while offline. Header search uses the folder "
            "index and does not need this."
        )

        self._offline_accounts = [
            account
            for account in self._mail.list_accounts()
            if account.backend in _REMOTE_OFFLINE_BACKENDS
            and not is_account_offline_body_sync_unset(account.uid)
        ]
        self._offline_mode_rows: dict[str, Adw.ComboRow] = {}

        if not self._offline_accounts:
            empty_row = Adw.ActionRow(title="No Configured Accounts")
            empty_row.set_subtitle(
                "Choose Offline Mail for each account when Post asks, "
                "then change it here"
            )
            group.add(empty_row)
            page.add(group)
            return page

        mode_model = Gtk.StringList.new(list(_OFFLINE_SYNC_LABELS))
        for account in self._offline_accounts:
            row = Adw.ComboRow(title=account.display_label)
            row.set_model(mode_model)
            mode = get_account_offline_body_sync(account.uid)
            if mode is None:
                continue
            try:
                index = _OFFLINE_SYNC_VALUES.index(mode)
            except ValueError:
                index = 0
            row.set_selected(index)
            row.connect(
                "notify::selected",
                self._on_offline_mode_changed,
                account.uid,
            )
            group.add(row)
            self._offline_mode_rows[account.uid] = row

        page.add(group)
        return page

    def _on_offline_mode_changed(
        self, row: Adw.ComboRow, _pspec, account_uid: str
    ) -> None:
        if self._loading_settings:
            return
        index = row.get_selected()
        if index < 0 or index >= len(_OFFLINE_SYNC_VALUES):
            return
        mode = _OFFLINE_SYNC_VALUES[index]
        set_account_offline_body_sync(account_uid, mode)
        if self._offline_body_sync_changed_callback is not None:
            self._offline_body_sync_changed_callback(account_uid, mode)

    def _build_composing_page(self) -> Adw.PreferencesPage:
        page = Adw.PreferencesPage()
        page.set_title("Outgoing")
        page.set_icon_name("mail-message-new-symbolic")

        group = Adw.PreferencesGroup()
        group.set_title("Signatures")

        self._signature_accounts = self._mail.list_sendable_accounts()
        self._signature_account_uid: str | None = None
        self._signature_loading = False

        if not self._signature_accounts:
            empty_row = Adw.ActionRow(title="No Sendable Accounts")
            empty_row.set_subtitle(
                "Configure a mail account with outgoing mail to set signatures"
            )
            group.add(empty_row)
            page.add(group)
            self._signature_buffer = None
            self._signature_view = None
            self._signature_account_dropdown = None
        else:
            editor_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
            editor_box.set_margin_start(12)
            editor_box.set_margin_end(12)
            editor_box.set_margin_top(6)
            editor_box.set_margin_bottom(12)

            account_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
            account_label = Gtk.Label(
                label="Account",
                xalign=0,
            )
            account_label.add_css_class("heading")
            account_label.set_valign(Gtk.Align.CENTER)
            account_row.append(account_label)

            labels = [account.from_label for account in self._signature_accounts]
            self._signature_account_dropdown = Gtk.DropDown.new_from_strings(labels)
            self._signature_account_dropdown.set_selected(0)
            self._signature_account_dropdown.set_hexpand(True)
            self._signature_account_dropdown.connect(
                "notify::selected", self._on_signature_account_changed
            )
            account_row.append(self._signature_account_dropdown)
            editor_box.append(account_row)

            editor_frame = Gtk.Frame()
            editor_frame.add_css_class("view")
            editor_scroll = Gtk.ScrolledWindow()
            editor_scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
            editor_scroll.set_propagate_natural_height(False)
            editor_scroll.set_size_request(-1, _SIGNATURE_EDITOR_MIN_HEIGHT)
            self._signature_view = Gtk.TextView()
            self._signature_view.set_wrap_mode(Gtk.WrapMode.WORD_CHAR)
            self._signature_view.set_left_margin(8)
            self._signature_view.set_right_margin(8)
            self._signature_view.set_top_margin(8)
            self._signature_view.set_bottom_margin(8)
            editor_scroll.set_child(self._signature_view)
            editor_frame.set_child(editor_scroll)
            editor_box.append(editor_frame)

            group.add(editor_box)
            page.add(group)

            self._signature_buffer = self._signature_view.get_buffer()
            self._signature_buffer.connect("changed", self._on_signature_buffer_changed)
            self._load_signature_for_selected_account()

        delay_group = Adw.PreferencesGroup()
        delay_group.set_title("Sending")
        self._send_delay_row = Adw.ComboRow(title="Send Delay")
        self._send_delay_row.set_subtitle(
            "Hold messages in Outbox before delivery so you can undo a send"
        )
        delay_labels = [send_delay_label(seconds) for seconds in SEND_DELAY_PRESETS]
        self._send_delay_row.set_model(Gtk.StringList.new(delay_labels))
        current_delay = get_send_delay_seconds()
        try:
            delay_index = SEND_DELAY_PRESETS.index(current_delay)
        except ValueError:
            delay_index = 0
        self._send_delay_row.set_selected(delay_index)
        self._send_delay_row.connect("notify::selected", self._on_send_delay_changed)
        delay_group.add(self._send_delay_row)
        page.add(delay_group)
        return page

    def _on_send_delay_changed(self, *_args) -> None:
        if self._loading_settings:
            return
        index = self._send_delay_row.get_selected()
        if index < 0 or index >= len(SEND_DELAY_PRESETS):
            return
        set_send_delay_seconds(SEND_DELAY_PRESETS[index])

    def _selected_signature_account_uid(self) -> str | None:
        if self._signature_account_dropdown is None:
            return None
        index = self._signature_account_dropdown.get_selected()
        if index == Gtk.INVALID_LIST_POSITION:
            return None
        return self._signature_accounts[index].uid

    def _load_signature_for_selected_account(self) -> None:
        if self._signature_buffer is None:
            return
        self._signature_loading = True
        uid = self._selected_signature_account_uid()
        self._signature_account_uid = uid
        text = get_account_signature(uid) if uid else ""
        self._signature_buffer.set_text(text)
        self._signature_loading = False

    def _persist_current_signature(self) -> None:
        if self._signature_buffer is None or self._signature_account_uid is None:
            return
        start, end = self._signature_buffer.get_bounds()
        text = self._signature_buffer.get_text(start, end, False)
        set_account_signature(self._signature_account_uid, text)

    def _on_signature_account_changed(self, *_args) -> None:
        if self._signature_loading:
            return
        self._persist_current_signature()
        self._load_signature_for_selected_account()

    def _on_signature_buffer_changed(self, *_args) -> None:
        if self._signature_loading:
            return
        self._persist_current_signature()

    def _on_signature_dialog_closed(self, *_args) -> None:
        self._persist_current_signature()

    def _build_local_mail_page(self) -> Adw.PreferencesPage:
        page = Adw.PreferencesPage()
        page.set_title("Local Mail")
        page.set_icon_name("computer-symbolic")

        spool_group = Adw.PreferencesGroup()
        spool_group.set_title("System Mail")

        self._enable_row = Adw.SwitchRow(title="Enable System Mail")
        self._enable_row.set_active(self._config.enabled)
        self._enable_row.connect("notify::active", self._on_system_mail_changed)
        spool_group.add(self._enable_row)

        self._type_row = Adw.ComboRow(title="Storage")
        types = Gtk.StringList.new(["Single mail file", "Folder of messages"])
        self._type_row.set_model(types)
        self._type_row.set_selected(0 if self._config.mail_type == "spool" else 1)
        self._type_row.connect("notify::selected", self._on_system_mail_changed)
        spool_group.add(self._type_row)

        self._path_entry = Adw.EntryRow(title="Path")
        self._path_entry.set_text(self._config.path)
        self._path_entry.connect("changed", self._on_system_mail_entry_changed)
        self._path_entry.connect("apply", self._on_system_mail_apply)
        browse_btn = Gtk.Button(label="Browse…")
        browse_btn.connect("clicked", self._on_browse_clicked)
        self._path_entry.add_suffix(browse_btn)
        spool_group.add(self._path_entry)

        self._name_row = Adw.EntryRow(title="From Name")
        self._name_row.set_text(self._config.from_name)
        self._name_row.connect("changed", self._on_system_mail_entry_changed)
        self._name_row.connect("apply", self._on_system_mail_apply)
        spool_group.add(self._name_row)

        self._address_row = Adw.EntryRow(title="From Address")
        self._address_row.set_text(self._config.from_address)
        self._address_row.connect("changed", self._on_system_mail_entry_changed)
        self._address_row.connect("apply", self._on_system_mail_apply)
        spool_group.add(self._address_row)
        page.add(spool_group)

        evolution_group = Adw.PreferencesGroup()
        evolution_group.set_title(EDS_LOCAL_DISPLAY_NAME)

        self._evolution_local_row = Adw.SwitchRow(
            title="Enable mail at ~/.local/share/evolution/mail/local"
        )
        pref = get_show_evolution_local()
        if pref is None:
            self._evolution_local_row.set_active(
                not is_builtin_local_store_empty(self._mail.registry)
            )
        else:
            self._evolution_local_row.set_active(pref)
        self._evolution_local_row.connect(
            "notify::active", self._on_evolution_local_changed
        )
        evolution_group.add(self._evolution_local_row)
        page.add(evolution_group)

        self._type_row.connect("notify::selected", self._on_type_changed)
        self._on_type_changed()
        return page

    def _build_about_page(self) -> Adw.PreferencesPage:
        page = Adw.PreferencesPage()
        page.set_title("About")
        page.set_icon_name("help-about-symbolic")

        info_group = Adw.PreferencesGroup()
        app_row = Adw.ActionRow(title="Post")
        app_row.set_subtitle(get_app_description())
        info_group.add(app_row)

        version_row = Adw.ActionRow(title="Version")
        version_row.set_subtitle(get_version())
        info_group.add(version_row)

        license_row = Adw.ActionRow(title="License")
        license_row.set_subtitle("GPL-3.0-or-later")
        info_group.add(license_row)

        website_row = Adw.ActionRow(title="Website")
        website_row.set_subtitle("mbrennwa.github.io/post")
        website_row.set_activatable(True)
        website_row.connect(
            "activated",
            lambda *_args: self._open_uri_externally(_PROJECT_HOMEPAGE),
        )
        info_group.add(website_row)
        page.add(info_group)

        bugs_group = Adw.PreferencesGroup()
        bugs_group.set_title("Report Bugs")
        issues_row = Adw.ActionRow(title="Issue Tracker")
        issues_row.set_subtitle(
            "Report bugs on GitHub. Include the Post version, your OS or distro, "
            "steps to reproduce, and attach post.log when relevant. "
            "Screenshots help too."
        )
        issues_row.set_activatable(True)
        issues_row.connect(
            "activated",
            lambda *_args: self._open_uri_externally(_ISSUE_TRACKER_URL),
        )
        bugs_group.add(issues_row)

        log_row = Adw.ActionRow(title="Open Log File")
        log_row.set_subtitle(str(log_file_path()))
        log_row.set_activatable(True)
        log_row.connect("activated", lambda *_args: self._open_log_file())
        bugs_group.add(log_row)
        page.add(bugs_group)
        return page

    def _open_log_file(self) -> None:
        path = log_file_path()
        try:
            if path.is_file():
                uri = open_log_file_uri()
            else:
                path.parent.mkdir(parents=True, exist_ok=True)
                uri = path.parent.resolve().as_uri()
            Gio.AppInfo.launch_default_for_uri(uri, None)
        except GLib.Error as exc:
            log.warning("Could not open log file %s: %s", path, exc.message)
        except OSError as exc:
            log.warning("Could not open log file %s: %s", path, exc)

    @staticmethod
    def _open_uri_externally(uri: str) -> None:
        try:
            Gio.AppInfo.launch_default_for_uri(uri, None)
        except GLib.Error as exc:
            log.warning("Could not open link %s: %s", uri, exc.message)

    def _on_type_changed(self, *_args) -> None:
        is_spool = self._type_row.get_selected() == 0
        subtitle = (
            "All messages in one file (e.g. /var/spool/mail/yourname)"
            if is_spool
            else "Each message stored as its own file in a folder"
        )
        self._path_entry.set_title("Path")
        self._type_row.set_subtitle(subtitle)

    def _on_system_mail_changed(self, *_args) -> None:
        if self._loading_settings:
            return
        self._save_local_mail_config()

    def _on_system_mail_entry_changed(self, *_args) -> None:
        if self._loading_settings:
            return
        self._schedule_local_mail_save()

    def _on_system_mail_apply(self, *_args) -> None:
        if self._loading_settings:
            return
        self._cancel_local_mail_save()
        self._save_local_mail_config()

    def _schedule_local_mail_save(self) -> None:
        self._cancel_local_mail_save()

        def fire() -> bool:
            self._local_mail_save_id = None
            self._save_local_mail_config()
            return False

        self._local_mail_save_id = GLib.timeout_add(500, fire)

    def _cancel_local_mail_save(self) -> None:
        if self._local_mail_save_id is not None:
            GLib.source_remove(self._local_mail_save_id)
            self._local_mail_save_id = None

    def _on_evolution_local_changed(self, *_args) -> None:
        if self._loading_settings:
            return
        set_show_evolution_local(self._evolution_local_row.get_active())
        self._on_saved()

    def _on_remote_content_row_changed(self, *_args) -> None:
        if self._loading_settings:
            return
        enabled = self._remote_content_row.get_active()
        set_load_remote_content(enabled)
        if self._remote_content_changed_callback is not None:
            self._remote_content_changed_callback(enabled)

    def _on_message_appearance_row_changed(self, *_args) -> None:
        if self._loading_settings:
            return
        index = self._message_appearance_row.get_selected()
        if index < 0 or index >= len(_MESSAGE_APPEARANCE_VALUES):
            return
        appearance = _MESSAGE_APPEARANCE_VALUES[index]
        set_message_appearance(appearance)
        if self._message_appearance_changed_callback is not None:
            self._message_appearance_changed_callback(appearance)

    def _current_config(self) -> LocalMailConfig:
        return LocalMailConfig(
            enabled=self._enable_row.get_active(),
            mail_type="spool" if self._type_row.get_selected() == 0 else "maildir",
            path=self._path_entry.get_text().strip(),
            from_name=self._name_row.get_text().strip(),
            from_address=self._address_row.get_text().strip(),
        )

    def _browse_start_path(self, *, for_spool: bool) -> str:
        current = self._path_entry.get_text().strip()
        if current:
            return current
        if for_spool:
            return default_spool_path()
        return os.path.expanduser("~/Maildir")

    @staticmethod
    def _configure_file_dialog_start(
        dialog: Gtk.FileDialog, path: str, *, pick_file: bool
    ) -> None:
        if pick_file and os.path.isfile(path):
            dialog.set_initial_file(Gio.File.new_for_path(path))
            return

        folder_path = path if os.path.isdir(path) else os.path.dirname(path)
        if folder_path and os.path.isdir(folder_path):
            dialog.set_initial_folder(Gio.File.new_for_path(folder_path))
            if pick_file:
                name = os.path.basename(path)
                if name:
                    dialog.set_initial_name(name)
            return

        fallback = "/var/spool/mail" if pick_file else os.path.expanduser("~")
        if os.path.isdir(fallback):
            dialog.set_initial_folder(Gio.File.new_for_path(fallback))

    def _on_browse_clicked(self, _button: Gtk.Button) -> None:
        is_spool = self._type_row.get_selected() == 0
        dialog = Gtk.FileDialog(
            title="Choose mail file" if is_spool else "Choose mail folder"
        )
        self._configure_file_dialog_start(
            dialog, self._browse_start_path(for_spool=is_spool), pick_file=is_spool
        )

        def on_selected(_dialog: Gtk.FileDialog, result: Gio.AsyncResult) -> None:
            try:
                file = _dialog.open_finish(result)
            except GLib.Error:
                return
            if file is None:
                return
            path = file.get_path()
            if path:
                self._path_entry.set_text(path)
                self._save_local_mail_config()

        def on_folder_selected(_dialog: Gtk.FileDialog, result: Gio.AsyncResult) -> None:
            try:
                file = _dialog.select_folder_finish(result)
            except GLib.Error:
                return
            if file is None:
                return
            path = file.get_path()
            if path:
                self._path_entry.set_text(path)
                self._save_local_mail_config()

        if is_spool:
            dialog.open(self._parent, None, on_selected)
        else:
            dialog.select_folder(self._parent, None, on_folder_selected)

    def _save_local_mail_config(self) -> None:
        if self._loading_settings:
            return
        if self._saving:
            # Save again once the running save ends, with the values then in
            # the form, so the last edit is not lost (#610).
            self._save_again = True
            return

        config = self._current_config()
        if config.enabled:
            error = validate_local_mail_config(config)
            if error:
                self._show_error(error)
                return

        self._saving = True
        self._set_status("Saving settings…")

        def worker() -> None:
            save_error: Exception | None = None
            try:
                apply_local_mail_config(config)
                self._mail.reload_registry()
            except Exception as exc:
                log.exception("Failed to save system mail settings")
                save_error = exc
            GLib.idle_add(self._on_local_mail_save_finished, save_error)

        threading.Thread(target=worker, daemon=True).start()

    def _on_local_mail_save_finished(self, error: Exception | None) -> bool:
        self._saving = False
        if self._save_again:
            self._save_again = False
            self._save_local_mail_config()
            return False
        if error is not None:
            self._show_error(str(error))
            return False

        self._set_status("Settings saved")
        self._on_saved()
        return False

    def _show_error(self, message: str) -> None:
        show_error_toast(self._parent, message, heading="Could not save settings")
