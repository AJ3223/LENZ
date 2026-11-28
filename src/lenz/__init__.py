"""LENZ historian analysis tool."""

import sys


# DuckDB opportunistically imports PyArrow while binding ordinary Python
# parameters when the package is installed.  The Windows Arrow binary has
# produced unrecoverable access violations in LENZ, and none of the
# application paths require that optional bridge.  A None sentinel is the
# standard import-system signal that an optional module is unavailable.
sys.modules.setdefault("pyarrow", None)

__version__ = "1.2.0"
