"""Restore a backup of a database."""

from odev.common import args, progress
from odev.common.commands import DatabaseCommand
from odev.common.databases import LocalDatabase
from odev.common.logging import logging


logger = logging.getLogger(__name__)


class RestoreCommand(DatabaseCommand):
    """Restore a dump file on the local filesystem to a database.
    This will effectively replace all data in the target database.
    With `--lang`, the language of every user is set once the database has been restored and neutralized.
    """

    _name = "restore"

    backup = args.Path(description="Path to the backup file to restore.")
    neutralize = args.Flag(
        aliases=["--no-neutralize"],
        default=True,
        description="""Do not neutralize the database after the dump has been restored.
        Only used on local databases.
        """,
    )
    lang = args.String(
        aliases=["-l", "--lang"],
        description="""Set the language of every user to this code (e.g. 'en_GB', 'fr_BE') after the database has been
        restored or created. Users keep their language if omitted.
        """,
    )
    install_lang = args.Flag(
        aliases=["--install-lang"],
        description="If the given language in --lang is not installed then install it without prompting for confirmation.",
    )

    _database_allowed_platforms = ["local"]

    @property
    def _database_exists_required(self) -> bool:
        """Return True if a database has to exist for the command to work."""
        return False

    def run(self):
        if self.args.install_lang and not self.args.lang:
            raise self.error("--install-lang requires --lang")

        file = self.args.backup
        if not file.is_file():
            logger.error(f"Invalid dump file {file}")
            return

        self.check_database()
        self.restore_backup(file)
        self.neutralize_backup()
        self.set_language()

    def neutralize_backup(self):
        """Neutralize the database after the dump has been restored."""
        if isinstance(self._database, LocalDatabase) and self.args.neutralize:
            self.odev.run_command("neutralize", database=self._database, history=False)

    def restore_backup(self, file):
        """Restore the backup to the selected database."""
        action: str = f"file {file.name!r} to local database {self._database.name!r}"

        with progress.spinner(f"Restoring {action}"):
            self._database.restore(file)

        logger.info(f"Restored {action}")

    def check_database(self):
        """Check the target database to ensure a dump can be restored over it."""
        if isinstance(self._database, LocalDatabase):
            if self._database.exists:
                logger.warning(f"{self._database.platform.display} database {self._database.name!r} already exists")

                if not self.console.confirm("Do you want to overwrite it?", default=True, destructive=True):
                    raise self.error("Dump restoration aborted")

                if self._database.process and self._database.process.is_running:
                    with progress.spinner(f"Stopping database {self._database.process.pid}"):
                        self._database.process.kill()

                with progress.spinner(f"Removing database {self._database.name!r}"):
                    self._database.drop()

                logger.info(f"Removed database {self._database.name!r}")

            with progress.spinner(f"Creating empty database {self._database.name!r}"):
                self._database.create()

            logger.info(f"Created empty database {self._database.name!r}")

    def set_language(self):
        """Set the language of every user."""
        if not self.args.lang:
            return

        succeeded = self.odev.run_command(
            "language",
            self.args.lang,
            *(["--install-lang"] if self.args.install_lang else []),
            database=self._database,
            history=False,
        )

        if not succeeded:
            raise self.error(
                f"Database {self._database.name!r} was restored but the language of its users could not be set"
            )
