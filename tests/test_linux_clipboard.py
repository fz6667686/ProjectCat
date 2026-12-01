from __future__ import annotations

import unittest
from unittest.mock import patch

from pcat.terminal import _get_clipboard_text


class LinuxClipboardTests(unittest.TestCase):
    @patch("pcat.terminal.subprocess.run")
    @patch("pcat.terminal.shutil.which", return_value="wl-paste")
    @patch("pcat.terminal.platform.system", return_value="Linux")
    def test_uses_wl_paste_when_available(self, _system, _which, run) -> None:
        run.return_value.returncode = 0
        run.return_value.stdout = b"clipboard text"

        self.assertEqual(_get_clipboard_text(), "clipboard text")
        run.assert_called_once()
        self.assertEqual(run.call_args.args[0][0], "wl-paste")


if __name__ == "__main__":
    unittest.main()
