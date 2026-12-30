"""Help presentation for the root CLI and migration workflow."""

import argparse
from copy import copy
from typing import Optional

ROOT_DESCRIPTION = (
    "dblift: Database migration tool\n\nStart with a configured database:\n"
    "  dblift info                          # Inspect migration status\n"
    "  dblift migrate --dry-run --show-sql  # Preview pending SQL\n"
    "  dblift migrate                       # Apply pending migrations\n\n"
    "Check scripts with validate-sql and migration history with validate.\n"
    "Use dblift COMMAND --help for command options."
)


class HelpParser(argparse.ArgumentParser):
    """Use a short synopsis in help while keeping argparse's full usage on errors."""

    help_usage: Optional[str] = None

    def format_help(self) -> str:
        """Render the command reference with its help-only synopsis."""
        if self.usage is not None or self.help_usage is None:
            return super().format_help()
        parser = copy(self)
        parser.usage = self.help_usage
        return argparse.ArgumentParser.format_help(parser)
