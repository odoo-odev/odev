"""Set the language of every user of a local database."""

from odev.common import args, progress
from odev.common.commands import LocalDatabaseCommand
from odev.common.logging import logging


logger = logging.getLogger(__name__)


class LanguageCommand(LocalDatabaseCommand):
    """Set the language of every user of a local Odoo database.
    If the language is not active in the database, it can be installed with odoo-bin.
    """

    _name = "language"
    _aliases = ["lang"]

    lang = args.String(
        description="Code of the language to set for all users, case insensitive (e.g. 'en_gb', 'fr_BE')."
    )
    install_lang = args.Flag(
        aliases=["--install-lang"],
        description="Install the language with odoo-bin without asking if it is not active in the database",
    )

    def run(self):
        name = self._database.name
        code = self.args.lang

        if not self._database.is_odoo:
            raise self.error(f"Database {name!r} is not an Odoo database")

        stopped = self.stop_database()
        languages = self._database.languages()

        code = next((known for known in languages if known.lower() == code.lower()), None)

        if code is None:
            raise self.error(f"Unknown language {self.args.lang!r} in database {name!r}")

        if not languages[code]:
            self.install_language(code)

        self._database.set_users_language(code)
        logger.info(f"Set language {code!r} for all users of database {name!r}")

        if stopped:
            logger.info(f"Database {name!r} was stopped, start it again with 'odev run {name}'")

    def stop_database(self) -> bool:
        """Stop the database if it is running after asking the user.

        :return: True if the database was stopped by this command, False if it was not running.
        :rtype: bool
        """
        name = self._database.name

        if not self._database.running:
            return False

        logger.warning(f"Database {name!r} is running")

        if not self.console.confirm("Stop it to change the language of its users?", default=False):
            raise self.error("Language change aborted, the database is running")

        self.odev.run_command("kill", database=self._database)

        if self._database.process is not None and self._database.process.is_running:
            raise self.error(f"Database {name!r} could not be stopped")

        return True

    def install_language(self, code: str):
        """Install a language with odoo-bin after asking the user unless `--install-lang` is set.

        :param code: Code of the language to install, as stored in the database (e.g. 'en_GB').
        """
        name = self._database.name

        logger.warning(f"Language {code!r} is not active in database {name!r}")

        if not self.args.install_lang and not self.console.confirm(
            f"Install language {code!r} with odoo-bin?", default=False
        ):
            raise self.error(f"Language {code!r} is not installed, users were not changed")

        process = self._database.process
        if process is None:
            raise self.error(f"Failed to install language {code!r} in database {name!r}")

        with progress.spinner(f"Installing language {code!r} in database {name!r}"):
            result = process.run(args=[f"--load-language={code}", "--stop-after-init"], stream=False)

        if result is None or result.returncode:
            raise self.error(f"Failed to install language {code!r} in database {name!r}")

        if not self._database.languages().get(code):
            raise self.error(f"Language {code!r} is still not active in database {name!r} after installation")

        logger.info(f"Installed language {code!r} in database {name!r}")
