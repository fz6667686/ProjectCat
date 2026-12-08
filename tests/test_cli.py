from __future__ import annotations

import contextlib
import io
import unittest

from pcat import cli


class CliBannerTests(unittest.TestCase):
    def test_banner_precedes_version_and_help(self) -> None:
        for arguments, expected in (([], "v"), (["-h"], "Usage:")):
            with self.subTest(arguments=arguments):
                output = io.StringIO()
                with contextlib.redirect_stdout(output):
                    self.assertEqual(cli.main(arguments), 0)
                self.assertTrue(output.getvalue().startswith(cli.ASCII_ART))
                self.assertIn(expected, output.getvalue())


if __name__ == "__main__":
    unittest.main()
