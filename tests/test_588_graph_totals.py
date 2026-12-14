# Copyright (C) 2026 mbrennwa
# SPDX-License-Identifier: GPL-3.0-or-later

"""#588: Graph totals are the server's own count and are trusted at any size."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest import mock

from post.mail import folder_status_cache as cache

GRAPH = cache.GRAPH_SOURCE
ACCOUNT = "acct-m365"


class GraphTotalTests(unittest.TestCase):
    def setUp(self) -> None:
        self._dir = tempfile.TemporaryDirectory()
        patcher = mock.patch.object(cache, "_CACHE_ROOT", Path(self._dir.name))
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(self._dir.cleanup)

    def test_graph_totals_of_any_size(self) -> None:
        for total in (0, 500, 1500, 9999, 30442):
            with self.subTest(total=total):
                cache.clear(ACCOUNT, "Archive")
                cache.observe(
                    ACCOUNT, "Archive", 0, total, trusted=True,
                    local_indexed=total, source=GRAPH,
                )
                # Saved at first.
                self.assertEqual(cache.load(ACCOUNT, "Archive"), (0, total))
                self.assertTrue(cache.is_graph_total(ACCOUNT, "Archive", total))
                # Complete when the local index has caught up.
                self.assertTrue(cache.status_total_is_trusted("Archive", total, graph=True))
                self.assertTrue(cache.index_caught_up(total, total, "Archive", graph=True))
                if total:
                    self.assertFalse(
                        cache.index_caught_up(total - 1, total, "Archive", graph=True)
                    )
                # Survives the summary-echo cleanup.
                cache.scrub_if_summary_echo(ACCOUNT, "Archive", total)
                self.assertEqual(cache.load(ACCOUNT, "Archive"), (0, total))
                self.assertEqual(
                    cache.resolve_sidebar(ACCOUNT, "Archive", -1, -1), (0, total)
                )

    def test_graph_total_can_decrease(self) -> None:
        cache.observe(ACCOUNT, "Archive", 0, 30442, trusted=True, source=GRAPH)
        cache.observe(ACCOUNT, "Archive", 0, 30100, trusted=True, source=GRAPH)
        self.assertEqual(cache.load(ACCOUNT, "Archive"), (0, 30100))

    def test_camel_numbers_do_not_override_a_graph_total(self) -> None:
        cache.observe(ACCOUNT, "Archive", 2, 4000, trusted=True, source=GRAPH)
        cache.observe(ACCOUNT, "Archive", 5, 4800, trusted=False)
        cache.observe(ACCOUNT, "Archive", 5, 4800, trusted=True)
        self.assertEqual(cache.load(ACCOUNT, "Archive"), (2, 4000))
        self.assertEqual(
            cache.resolve_sidebar(ACCOUNT, "Archive", 5, 4800), (2, 4000)
        )
        self.assertEqual(cache.best(ACCOUNT, "Archive", 5, 4800), (2, 4000))

    def test_borrowed_total_is_not_graph(self) -> None:
        cache.observe(ACCOUNT, "Archive", 0, 4000, trusted=True, source=GRAPH)
        self.assertFalse(cache.is_graph_total(ACCOUNT, "Archive", 4100))
        self.assertFalse(cache.is_graph_total(ACCOUNT, "Other"))

    def test_camel_totals_keep_the_size_checks(self) -> None:
        """#208: a summary-sized Camel total is still not trusted."""
        cache.observe(ACCOUNT, "Archive", 0, 500, trusted=True, local_indexed=500)
        self.assertIsNone(cache.load(ACCOUNT, "Archive"))
        self.assertFalse(cache.status_total_is_trusted("Archive", 500))
        cache.observe(ACCOUNT, "Archive", 0, 5000, trusted=True)
        self.assertFalse(cache.index_caught_up(5000, 5000, "Archive"))
        cache.scrub_if_summary_echo(ACCOUNT, "Archive", 5000)
        self.assertIsNone(cache.load(ACCOUNT, "Archive"))

    def test_entries_saved_before_this_change_read_as_camel(self) -> None:
        cache._save(ACCOUNT, "Archive", 0, 30442)
        self.assertEqual(cache.load_entry(ACCOUNT, "Archive"), (0, 30442, None))
        self.assertFalse(cache.is_graph_total(ACCOUNT, "Archive"))


if __name__ == "__main__":
    unittest.main()
