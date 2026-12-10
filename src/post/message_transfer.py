# Copyright (C) 2026 mbrennwa
# SPDX-License-Identifier: GPL-3.0-or-later

"""GObject carrier for dragging messages from the list to a sidebar folder (#607).

``Gtk.DropTarget`` matches on a GType. A target built from a content format
(MIME type) never matches, so a dragged message was never accepted. The payload
travels as a GObject value instead. It stays inside Post, so other applications
cannot receive it and nothing is offered as text.
"""

from __future__ import annotations

import gi

gi.require_version("GObject", "2.0")

from gi.repository import GObject

from post.mail.dnd import MessageTransferPayload


class MessageTransfer(GObject.Object):
    __gtype_name__ = "PostMessageTransfer"

    def __init__(self, payload: MessageTransferPayload) -> None:
        super().__init__()
        self.payload = payload
