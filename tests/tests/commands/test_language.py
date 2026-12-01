from argparse import Namespace
from subprocess import CompletedProcess
from unittest.mock import MagicMock

from odev.commands.database.language import LanguageCommand
from odev.commands.database.restore import RestoreCommand
from odev.common.databases import LocalDatabase
from odev.common.errors import CommandError

from tests.fixtures import OdevTestCase


class TestLanguageCommand(OdevTestCase):
    """`odev language` sets the language of every user, installing it first when needed."""

    def make_command(
        self,
        lang: str = "fr_BE",
        install_lang: bool = False,
        languages: dict[str, bool] | None = None,
        running: bool = False,
    ) -> LanguageCommand:
        command = LanguageCommand.__new__(LanguageCommand)
        command._framework = self.odev
        command.args = Namespace(lang=lang, install_lang=install_lang)

        database = MagicMock(spec=LocalDatabase)
        database.name = "language-target"
        database.is_odoo = True
        database.running = running
        database.languages.return_value = {"en_US": True, "fr_BE": True} if languages is None else languages
        database.process.run.return_value = CompletedProcess([], 0)
        database.process.is_running = False
        command._database = database
        return command

    def test_01_active_language_is_set(self):
        """An active language should be set on every user without installing anything."""
        command = self.make_command()

        with self.patch(command.console, "confirm") as confirm:
            command.run()

        command._database.set_users_language.assert_called_once_with("fr_BE")
        command._database.process.run.assert_not_called()
        confirm.assert_not_called()

    def test_02_unknown_language_fails(self):
        """A language unknown to the database should fail without prompting or changing the users."""
        command = self.make_command(lang="fr_XX")

        with self.patch(command.console, "confirm") as confirm, self.assertRaises(CommandError) as error:
            command.run()

        self.assertIn("Unknown language 'fr_XX'", str(error.exception))
        confirm.assert_not_called()
        command._database.process.run.assert_not_called()
        command._database.set_users_language.assert_not_called()

    def test_03_inactive_installed_with_flag(self):
        """With `--install-lang`, an inactive language should be installed without prompting."""
        command = self.make_command(install_lang=True)
        command._database.languages.side_effect = [
            {"en_US": True, "fr_BE": False},
            {"en_US": True, "fr_BE": True},
        ]

        with self.patch(command.console, "confirm") as confirm:
            command.run()

        command._database.process.run.assert_called_once_with(args=["--load-language=fr_BE", "--stop-after-init"])
        confirm.assert_not_called()
        command._database.set_users_language.assert_called_once_with("fr_BE")


