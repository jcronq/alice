"""The status page's React, kept for the browser tests."""

import json

from tests import esm_sh


def test_what_the_page_imports_is_kept():
    assert esm_sh.imported() and set(esm_sh.imported()) <= set(json.loads(esm_sh.KEPT.read_text())), "python tests/esm_sh.py"
