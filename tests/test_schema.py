"""Pins the vendored protocol schema byte-for-byte.

command.schema.json is vendored from the wow-ai-assistant contract (private
repository, commit 7e7917a2eddaf02fba4ef1d474c6c73c89c6a081) and must only change
together with that upstream file. Editing the copy here without syncing upstream
fails this test.
"""

import hashlib
import unittest
from pathlib import Path

from boardhid.gateway import SCHEMA_PATH

GIT_BLOB_SHA1 = "666c1bd52d0ba63f46634cb0e14d22785c8cda82"
CONTENT_SHA256 = "2ccfd87a50d78654ed46c3ea76902005eb261ac9511eb78cf1155a396b0b903a"


class VendoredSchemaHashTest(unittest.TestCase):
    def test_schema_bytes_match_the_pinned_hashes(self):
        data = Path(SCHEMA_PATH).read_bytes()
        self.assertNotIn(b"\r", data)  # stored with LF line endings only
        self.assertEqual(hashlib.sha256(data).hexdigest(), CONTENT_SHA256)
        blob = b"blob %d\x00" % len(data) + data
        self.assertEqual(hashlib.sha1(blob).hexdigest(), GIT_BLOB_SHA1)


if __name__ == "__main__":
    unittest.main()
