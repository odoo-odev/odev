import subprocess
import sys
from configparser import RawConfigParser
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

from odev.common.config import Config

from tests.fixtures import OdevTestCase


class TestConfig(OdevTestCase):
    """Tests for the persistence of the configuration file, which concurrent odev processes share."""

    def test_save_replaces_the_file_atomically(self):
        config = self.odev.config
        config.save()

        self.assertEqual(config.path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(list(config.path.parent.glob(f".{config.path.name}.*")), [])

    def test_loading_a_complete_file_does_not_rewrite_it(self):
        path = self.odev.config.path
        content = path.read_text()
        modified = path.stat().st_mtime_ns

        Config(self.odev.config.name)

        self.assertEqual(path.read_text(), content)
        self.assertEqual(path.stat().st_mtime_ns, modified)

    def test_failed_save_keeps_the_previous_file(self):
        config = self.odev.config
        content = config.path.read_text()

        with patch.object(RawConfigParser, "write", side_effect=OSError("disk full")), self.assertRaises(OSError):
            config.save()

        self.assertEqual(config.path.read_text(), content)
        self.assertEqual(list(config.path.parent.glob(f".{config.path.name}.*")), [])

    def edit_from_another_process(self, before: str, after: str):
        """Change the file without this process knowing, as another odev process would."""
        path = self.odev.config.path
        content = path.read_text()
        self.assertIn(before, content)
        path.write_text(content.replace(before, after, 1))

    def test_save_keeps_the_options_saved_by_another_process(self):
        """A process open for hours must not undo what others saved since it read the file."""
        config = self.odev.config
        config.repositories.interval = 7
        self.edit_from_another_process("[repositories]\n", "[repositories]\ndate_19.0 = 2100-01-01 00:00:00\n")

        config.update.date = datetime(2020, 1, 1)

        self.assertIn("date_19.0 = 2100-01-01 00:00:00", config.path.read_text())
        self.assertIn("date = 2020-01-01 00:00:00", config.path.read_text())
        self.assertFalse(config.repositories.is_pull_needed("19.0"))

    def test_save_overrides_the_options_changed_by_this_process(self):
        config = self.odev.config
        config.repositories.interval = 7
        self.edit_from_another_process("interval = 7", "interval = 3")

        config.repositories.interval = 5

        self.assertEqual(config.repositories.interval, 5)
        self.assertNotIn("interval = 3", config.path.read_text())

    def test_save_does_not_restore_an_option_removed_by_another_process(self):
        config = self.odev.config
        config.repositories.set("date_1.0", "2020-01-01 00:00:00")
        self.edit_from_another_process("date_1.0 = 2020-01-01 00:00:00\n", "")

        config.update.date = datetime(2020, 1, 1)

        self.assertNotIn("date_1.0", config.path.read_text())
        self.assertIsNone(config.repositories.get("date_1.0"))

    def test_deleted_option_is_removed_from_the_file(self):
        config = self.odev.config
        config.repositories.set("date_1.0", "2020-01-01 00:00:00")
        config.repositories.delete("date_1.0")
        self.assertNotIn("date_1.0", config.path.read_text())

    def test_save_restores_a_file_left_empty(self):
        """Older versions of odev empty the file before writing it, saving then must not lose the other options."""
        config = self.odev.config
        config.repositories.interval = 7
        paths = config.paths.repositories
        config.path.write_text("")

        config.update.date = datetime(2020, 1, 1)

        self.assertEqual(config.paths.repositories, paths)
        self.assertIn("[paths]", config.path.read_text())

    def test_concurrent_saves_all_reach_the_file(self):
        config = self.odev.config
        script = (
            "import sys\n"
            "from pathlib import Path\n"
            "from odev.common import config\n"
            "config.CONFIG_DIR = Path(sys.argv[1])\n"
            "config = config.Config(sys.argv[2])\n"
            "for index in range(20): config.repositories.set(f'date_{sys.argv[3]}_{index}', 'x')\n"
        )
        processes = [
            subprocess.Popen(  # noqa: S603
                [sys.executable, "-c", script, str(config.path.parent), config.name, str(number)],
                cwd=Path(__file__).parents[3],
            )
            for number in range(4)
        ]

        self.assertEqual([process.wait(60) for process in processes], [0] * 4)
        self.assertEqual(config.path.read_text().count(" = x\n"), 80)
