from collections.abc import MutableMapping
from typing import Any

from odev.common import args
from odev.common.commands import DatabaseCommand
from odev.common.databases import LocalDatabase, Repository


class QuickStartCommand(DatabaseCommand):
    """Dump, restore and neutralize an existing database so that it can be used
    as a starting point for new custom developments.
    If possible, clone the repository containing existing customizations for
    the selected database.
    """

    _name = "quickstart"
    _aliases = ["qs"]

    new_name = args.String(
        name="name",
        aliases=["-n", "--name"],
        description="The name of the database to create locally, defaults to the name of the database dumped.",
    )
    branch = args.String(
        description="""Branch to target for downloading a backup of PaaS (Odoo SH) instances.
        Also used as the branch to checkout after cloning the repository containing
        code customization for the selected database.
        """,
    )
    version = args.String(
        aliases=["-V", "--version"],
        description="""The Odoo version to use for the new database. If specified, a new database
        will be created from scratch instead of downloading and restoring a backup.
        """,
    )
    filestore = args.Flag(
        aliases=["-F", "--filestore"],
        description="Include the filestore when downloading a backup of the database.",
    )
    lang = args.String(
        aliases=["-l", "--lang"],
        description="""Set the language of every user to this code (e.g. 'en_gb', 'fr_BE') after the database has been
        restored or created. Users keep their language if omitted.
        """,
    )
    install_lang = args.Flag(
        aliases=["--install-lang"],
        description="If the given language in --lang is not installed then install it without prompting for confirmation.",
    )

    _database_allowed_platforms = []

    @property
    def _database_exists_required(self) -> bool:
        """Return True if a database has to exist for the command to work."""
        return False

    def run(self):
        if self.args.install_lang and not self.args.lang:
            raise self.error("--install-lang requires --lang")

        passthrough_args = ["--branch", self.args.branch] if self.args.branch else []
        language_args = (["--lang", self.args.lang] if self.args.lang else []) + (
            ["--install-lang"] if self.args.install_lang else []
        )

        if self.args.version:
            created = self.odev.run_command("create", "--version", self.args.version, database=self._database)

            if created and self.args.lang:
                language_set = self.odev.run_command(
                    "language",
                    self.args.lang,
                    *(["--install-lang"] if self.args.install_lang else []),
                    database=self._database,
                )

                if not language_set:
                    raise self.error(
                        f"Database {self._database.name!r} was created but the language of its users could not be set"
                    )
        else:
            self.odev.run_command("clone", *passthrough_args, database=self._database)
            dumped = self.odev.run_command(
                "dump",
                *(passthrough_args + (["--filestore"] if self.args.filestore else [])),
                database=self._database,
            )

            dump_file = self.odev.dumps_path / self._database._get_dump_filename(**self.get_dump_filename_kwargs())

            if not dumped or not dump_file.exists():
                raise self.error(f"Database {self._database.name!r} could not be restored")

            new_database = LocalDatabase(self.args.name or self._database.name)

            # Link the repository before restoring: `restore` neutralizes the database, and
            # neutralization looks for `data/neutralize.sql` scripts in the custom modules found
            # under the addons paths derived from the repository linked to the database.
            self.link_repository(new_database)
            restored = self.odev.run_command("restore", dump_file.as_posix(), *language_args, database=new_database)

            # `restore` drops and recreates the database, clearing its entry in the data store.
            self.link_repository(new_database)

            if self.args.lang and not restored:
                raise self.error(f"Database {new_database.name!r} could not be restored with the requested language")

    def link_repository(self, database: LocalDatabase) -> None:
        """Link the repository of the source database to the target local database.

        :param database: The database to link the repository to.
        """
        if not self._database.repository:
            return

        if isinstance(self._database.repository, Repository):
            database.repository = self._database.repository
        else:
            database.repository = Repository.parse(self._database.repository.name)

    def get_dump_filename_kwargs(self) -> MutableMapping[str, Any]:
        """Return the keyword arguments to pass to Database.get_dump_filename()."""
        return {
            "filestore": self.args.filestore,
            "suffix": self._database.platform.name,
            "extension": "zip",
        }
