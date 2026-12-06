"""
DB2 LUW support (experimental): a sqlglot dialect of polyquack's own and its rewrites.

Everything DB2-specific lives in this package. The rest of polyquack refers to it only
in `translate` (the dialect registry, `data_change`, `rewrite` and the shared integer
division and date rules) and in `Connection._catalog_schema`.
"""

from polyquack.db2.dialect import DB2, DataChangeTable
from polyquack.db2.rewrites import data_change, rewrite

__all__ = ["DB2", "DataChangeTable", "data_change", "rewrite"]
