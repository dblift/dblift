"""SQLite ALTER TABLE syntax for statement facts."""

from sqlglot.dialects.sqlite import SQLite
from sqlglot.parsers.sqlite import SQLiteParser


class SQLiteAlterDialect(SQLite):
    """Accept a column drop with or without the COLUMN keyword."""

    class Parser(SQLiteParser):
        """Enable SQLGlot's existing short DROP grammar."""

        ALTER_DROP_REQUIRES_COLUMN = False
