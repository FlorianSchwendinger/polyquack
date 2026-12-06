"""DB-API module attributes."""

import polyquack


def test_module_attributes() -> None:
    assert polyquack.apilevel == "2.0"
    assert polyquack.threadsafety == 1
    assert polyquack.paramstyle == "named"
    assert polyquack.__version__ == "0.1.0"
