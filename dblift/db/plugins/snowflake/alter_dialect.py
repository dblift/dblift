"""Snowflake ALTER TABLE syntax for statement facts."""

from sqlglot.dialects.snowflake import Snowflake
from sqlglot.parsers.snowflake import SnowflakeParser


class SnowflakeAlterDialect(Snowflake):
    """Accept a column drop with or without the COLUMN keyword."""

    class Parser(SnowflakeParser):
        """Enable SQLGlot's existing short DROP grammar."""

        ALTER_DROP_REQUIRES_COLUMN = False
