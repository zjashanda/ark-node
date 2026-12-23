from __future__ import annotations

import io
import json
import unittest
from unittest import mock

from ark_node import util


class EmitTests(unittest.TestCase):
    def test_emoji_is_written_as_utf8_even_with_gbk_console(self):
        raw = io.BytesIO()
        stream = io.TextIOWrapper(raw, encoding="gbk")
        with mock.patch.object(util.sys, "stdout", stream):
            util.emit({"ok": True, "note": "🦸"})
        payload = json.loads(raw.getvalue().decode("utf-8"))
        self.assertEqual(payload["note"], "🦸")

    def test_non_buffer_stdout_still_works(self):
        stream = io.StringIO()
        with mock.patch.object(util.sys, "stdout", stream):
            util.emit({"ok": True})
        self.assertEqual(json.loads(stream.getvalue()), {"ok": True})


if __name__ == "__main__":
    unittest.main()