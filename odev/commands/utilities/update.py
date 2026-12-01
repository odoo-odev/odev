import sys
from collections.abc import Generator
from datetime import datetime

from packaging import version

from odev.common import progress, string
from odev.common.commands import Command
from odev.common.config import DATETIME_FORMAT
from odev.common.logging import logging
from odev.common.python import PythonEnv


logger = logging.getLogger(__name__)


class UpdateCommand(Command):
    """Force updating Odev and the currently enabled plugins, and upgrade pip in the virtual environments."""

    _name = "update"
    _aliases = ["u"]

    def run(self):
        from_version = self.odev.version
        logger.info(f"Current version: {string.stylize(from_version, 'repr.version')}")
        update_mode = self.odev.config.update.mode
        self.odev.config.update.mode = "always"
        self.odev.config.update.date = datetime.strptime("1995-12-21 00:00:00", DATETIME_FORMAT)
        updated = self.odev.update(restart=False, upgrade=True)
        self.odev.config.update.mode = update_mode

        if updated and version.parse(from_version) < version.parse(self.odev.version):
            logger.info(f"Updated to {string.stylize(self.odev.version, 'repr.version')}!")
        else:
            logger.info("Odev is up to date")

        self.upgrade_pip()

    def upgrade_pip(self):
        failed = []

        for venv in self.iter_venvs():
            with progress.spinner(f"Upgrading pip in virtual environment {venv.name!r}"):
                if not venv.upgrade_pip():
                    failed.append(venv.name)

        if failed:
            logger.warning(f"Failed to upgrade pip in virtual environments:\n{string.join_bullet(failed)}")
        else:
            logger.info("Pip is up to date in all virtual environments")

    def iter_venvs(self) -> Generator[PythonEnv, None, None]:
        # The system interpreter is left alone: odev only manages pip in environments it owns
        if sys.prefix != sys.base_prefix:
            yield PythonEnv(sys.prefix)

        if not self.odev.venvs_path.is_dir():
            return

        for path in sorted(self.odev.venvs_path.iterdir()):
            if path.is_dir():
                yield PythonEnv(path)
