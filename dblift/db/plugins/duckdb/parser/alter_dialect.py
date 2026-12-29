"""DuckDB ALTER TABLE syntax for statement facts."""

from sqlglot.dialects.duckdb import DuckDB
from sqlglot.parsers.duckdb import DuckDBParser


class DuckDBAlterDialect(DuckDB):
    """Accept a column drop with or without the COLUMN keyword."""

    class Parser(DuckDBParser):
        """Enable SQLGlot's existing short DROP grammar."""

        ALTER_DROP_REQUIRES_COLUMN = False
