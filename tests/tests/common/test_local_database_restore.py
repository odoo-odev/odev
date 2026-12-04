from io import BytesIO
from unittest.mock import MagicMock

from packaging.version import Version

from odev.common.databases import LocalDatabase
from odev.common.errors import OdevError
from odev.common.odoobin import OdoobinProcess

from tests.fixtures import OdevTestCase


LOCAL_MODULE = "odev.common.databases.local"


class TestRestoreErrorReport(OdevTestCase):
    """A restore that fails should report why instead of crashing."""

    def setUp(self):
        super().setUp()
        self.database = LocalDatabase("test-restore-report")

    def make_process(self, errors: str = "", exit_code: int = 0) -> MagicMock:
        """Build a restore process that reads its whole input.

        :param errors: What the process wrote on its error output.
        :param exit_code: The exit code of the process.
        :return: The process.
        """
        process = MagicMock(returncode=exit_code)
        process.wait.return_value = exit_code
        process.stderr.read.return_value = errors.encode()
        process.stdout.readline.return_value = b""

        return process

    def restore(self, process: MagicMock, content: bytes, fast_mode: bool = True) -> MagicMock:
        """Restore a dump with a process built by the test.

        :param process: The restore process.
        :param content: The content of the dump.
        :param fast_mode: Whether to run the restore in fast mode.
        :return: The patched logger.
        """
        with (
            self.patch(LOCAL_MODULE, "Popen", process),
            self.patch(LOCAL_MODULE, "logger") as logger,
            self.patch(f"{LOCAL_MODULE}.os", "dup2"),
            self.patch(LocalDatabase, "unaccent"),
            self.patch(OdoobinProcess, "get_psql_version", Version("16.0")),
        ):
            self.logger = logger
            self.database._restore_buffered_sql(MagicMock(), BytesIO(content), len(content), fast_mode=fast_mode)

        return logger

    def restore_broken(self, content: bytes) -> str:
        """Restore a dump in degraded mode with a process that exits early.

        :param content: The content of the dump.
        :return: The warnings logged.
        """
        process = self.make_process("ERROR:  failure")
        process.stdin.write.side_effect = BrokenPipeError

        with self.assertRaisesRegex(OdevError, "Restore aborted"):
            self.restore(process, content, fast_mode=False)

        return "\n".join(call.args[0] for call in self.logger.warning.call_args_list)

    def test_01_failure_after_reading_everything(self):
        """A non-zero exit code should be reported with the errors, or without any."""
        for errors in ("ERROR:  failure", ""):
            with self.subTest(errors=errors):
                logger = self.restore(self.make_process(errors, 3), b"SELECT 1;\n")
                message = logger.error.call_args.args[0]
                self.assertIn("exit code 3", message)
                self.assertIn(errors, message)

    def test_02_success_reports_nothing(self):
        """A successful restore should not log any error."""
        self.restore(self.make_process(), b"SELECT 1;\n").error.assert_not_called()

    def test_03_degraded_failure_compares_versions(self):
        """The version of the dump should be found although the dump was partially read."""
        warnings = self.restore_broken(b"-- Dumped from database version 17.2\nSELECT 1;\n")
        self.assertIn("17.2", warnings)
        self.assertIn("Consider upgrading", warnings)

    def test_04_degraded_failure_without_version(self):
        """A dump that does not tell its version should still abort cleanly."""
        self.assertEqual(self.restore_broken(b"SELECT 1;\n"), "")

    def test_05_degraded_failure_with_split_character(self):
        """A multi-byte character cut by the end of the header should not prevent the report."""
        header = b"-- Dumped from database version 17.2\n"
        dump = header + b"-" * (3999 - len(header)) + "é\n".encode()

        with self.patch(LocalDatabase, "_buffered_sql_check_restrict"):
            self.assertIn("17.2", self.restore_broken(dump))
