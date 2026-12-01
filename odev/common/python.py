"""Python and venv-related utilities."""

import re
import shlex
import shutil
import sys
from collections.abc import Callable, Generator, Mapping, MutableMapping
from functools import lru_cache
from pathlib import Path
from subprocess import CalledProcessError, CompletedProcess
from typing import ClassVar

from packaging.markers import default_environment
from packaging.requirements import InvalidRequirement, Requirement
from packaging.version import InvalidVersion, Version, parse as parse_version

from odev.common import bash, progress, string, system
from odev.common.cache import TTLCache
from odev.common.console import console
from odev.common.errors import OdevError
from odev.common.logging import logging, silence_loggers


__all__ = ["PythonEnv"]


logger = logging.getLogger(__name__)


RE_PACKAGE = re.compile(
    r"""
    (?:
        (?P<name>[\w_-]+)
        (?:
            (?P<op>[~<>=]+)
            (?P<version>[a-zA-Z\d.*+!_-]+)
        )?
        (?:
            \s*;\s*
            (?P<conditional>.*)
        )?
    )
    """,
    re.VERBOSE | re.IGNORECASE,
)

INSTALLABLE_PACKAGE_MANAGERS: frozenset[str] = frozenset({"apt-get", "dnf"})
"""Package managers odev installs packages with on its own. Anywhere else it only reports what is
missing and lets the user install it, as installing the wrong package under `sudo` on a system odev
has never been tested against is worse than saying nothing.
"""


@lru_cache
def get_python_version(path: Path | str) -> str:
    """Get the python version from a python interpreter.

    :param path: Path to the python interpreter.
    :return: The python version.
    :rtype: str
    """
    process = bash.execute(f"{path} --version")

    if process is None:
        raise OdevError(f"Failed to get python version from interpreter at {path}")

    return ".".join(re.sub(r"[^\d\.]", "", process.stdout.decode()).split(".")[:2])


class PythonEnv:
    """Object representation of a local python environment, this could be the global python interpreter or
    a virtual environment.
    """

    pip_freeze_cache: ClassVar[TTLCache] = TTLCache(ttl=60)
    """Cache for pip freeze output."""

    installed_packages_cache: ClassVar[TTLCache] = TTLCache(ttl=60)
    """Cache for parsed installed packages."""

    def __init__(self, path: Path | str | None = None, version: str | None = None):
        """Initialize a python environment.

        :param path: Path to the python environment containing the interpreter to use in the current context. If omitted, defaults to the global python interpreter.
        :param version: The python version to use. If omitted, defaults to the version of the current python interpreter.
        """
        self._global = path is None
        """Whether the python environment is using the global interpreter (no virtualenv)."""

        path = Path(path or sys.prefix)

        if len(path.parts) == 1:
            from odev.common.odev import (  # noqa: PLC0415 - avoid circular import at the top level
                HOME_PATH,
                VENVS_DIRNAME,
            )

            path = HOME_PATH / VENVS_DIRNAME / path

        self.path: Path = path.resolve()
        """Path to the current environment."""

        self._version: str = version or (".".join(sys.version.split(".")[:2]))
        """Python version used in the current environment."""

        if not self.exists and self._global:
            raise FileNotFoundError(f"Python interpreter not found at {self.python}")

    def __str__(self) -> str:
        if self._global:
            return "Global Interpreter"

        return f"{self.name}" if self.exists else ""

    def __repr__(self) -> str:
        return f"PythonEnv(name={self.name!r}, version={self.version})"

    def __key(self) -> tuple[str, str, bool]:
        return (self.path.resolve().as_posix(), self._version, self._global)

    def __hash__(self) -> int:
        return hash(self.__key())

    def __eq__(self, __o) -> bool:
        return isinstance(__o, PythonEnv) and __o.__key() == self.__key()

    @property
    def name(self) -> str:
        """The name of the python environment."""
        return "GLOBAL" if self._global else self.path.name

    @property
    def python(self) -> Path:
        """The path to the python interpreter in the current environment."""
        path = self.path / "bin" / "python"

        if not path.exists():
            path = Path(f"{path}{self._version}")

        return path

    @property
    def pip(self) -> str:
        """Base command to run pip in the current environment."""
        return f"{self.python} -m pip"

    @property
    def version(self) -> str:
        """The python version used in the current environment."""
        if self.exists:
            version = self.get_version()
            self._version = version

        return self._version

    @property
    def exists(self) -> bool:
        """Whether the python environment exists."""
        return self.python.is_file()

    def get_version(self) -> str:
        """Get the python version used in the current environment."""
        return get_python_version(self.python)

    def create(self) -> None:
        """Create a new virtual environment."""
        if self._global:
            raise OdevError("Cannot create a virtual environment from the global python interpreter")

        venv_description = f"virtual environment {self.name!r} with python version {self.version}"

        with progress.spinner(f"Creating {venv_description}"):
            try:
                # Imported here as it is only needed to create an environment, and costs every odev command
                # the import of a file locking library and of asyncio otherwise.
                import virtualenv  # noqa: PLC0415

                with silence_loggers("distlib.util", "filelock", "virtualenv"):
                    virtualenv.cli_run(["--python", self.version, self.path.as_posix()], setup_logging=False)
            except RuntimeError as error:
                if str(error).startswith("failed to find interpreter") and not self._global:
                    logger.warning(f"Missing interpreter for python {self.version}")

                    if not console.confirm(
                        "Do you want to attempt to install missing system packages automatically?",
                        default=False,
                    ):
                        raise OdevError("Failed to create virtual environment") from error

                    # Only retry if something was actually installed, otherwise the same question
                    # would be asked over and over on a system odev cannot install packages on
                    if not self.install_system_packages():
                        raise OdevError("Failed to create virtual environment") from error

                    return self.create()

                raise OdevError("Failed to create virtual environment") from error

        return logger.info(f"Created {venv_description}")

    def remove(self) -> None:
        """Remove the current virtual environment."""
        if self._global:
            return logger.error("Cannot remove the global python interpreter")

        venv_description = f"virtual environment {self.name!r}"

        with progress.spinner(f"Removing {venv_description}"):
            shutil.rmtree(self.path, ignore_errors=True)

        return logger.info(f"Removed {venv_description}")

    def install_system_packages(self) -> bool:
        """Install the system packages needed to run and build against the current python version.

        Odev only installs packages on the systems it has been tested against; on any other one it
        reports what is missing and how to install it, and leaves it to the user.

        :return: Whether packages were installed, so that callers know a retry is worth it.
        :rtype: bool
        """
        if self._global:
            raise OdevError("Cannot install system packages for the global python interpreter")

        package_manager = system.package_manager()

        if package_manager not in INSTALLABLE_PACKAGE_MANAGERS:
            logger.warning(
                f"Odev cannot install packages on this system, python {self.version} and the packages "
                "needed to build Odoo's dependencies have to be installed manually:\n"
                + system.install_instructions(system.ODOO_SYSTEM_DEPENDENCIES, version=self.version)
            )
            return False

        with progress.spinner("Installing system packages"):
            packages = " ".join(
                package
                for dependency in system.ODOO_SYSTEM_DEPENDENCIES
                if (package := dependency.package(package_manager, version=self.version))
            )
            logger.info(
                f"The following packages will be installed using {package_manager}:\n"
                + string.join_bullet(packages.split())
            )

            if not console.confirm("Continue?", default=True):
                logger.warning("Aborting system package installation")
                return False

            try:
                bash.execute(f"{package_manager} install -y {packages}", sudo=True)
            except CalledProcessError as error:
                if "Unable to locate package python3" in error.stderr.decode():
                    logger.error(f"Python {self.version} is not available in the system package manager")
                    logger.warning("Have you enabled all required repositories (e.g. ppa:deadsnakes/ppa)?")

                raise OdevError("Failed to install system packages, please do it manually") from error

            if package_manager == "dnf":
                lldap_r = Path("/usr/lib64/libldap_r.so")
                lldap = Path("/usr/lib64/libldap.so")

                if not lldap_r.exists() and lldap.exists():
                    logger.debug(f"Creating symlink {lldap} -> {lldap_r}")
                    bash.execute(f"ln -s {lldap} {lldap_r}", sudo=True)

        logger.info(f"Installed system packages for python {self.version}")
        return True

    @property
    def has_development_headers(self) -> bool:
        """Whether the C headers needed to build python extensions are available for this interpreter.

        `INCLUDEPY` points to the headers of the interpreter this environment was created from, which
        most distributions ship in a separate package (`python3.10-dev`, `python3.10-devel`). Building
        `gevent` or `python-ldap` from source fails without them, with an error naming a missing
        `Python.h` rather than the package that provides it.
        """
        headers = bash.execute(
            f"{self.python} -c 'import sysconfig; print(sysconfig.get_config_var(\"INCLUDEPY\"))'",
            raise_on_error=False,
        )

        if headers is None:
            # Never warn on a guess: an interpreter that cannot be questioned is assumed complete
            return True

        return Path(headers.stdout.decode().strip(), "Python.h").is_file()

    def install_packages(self, packages: list[str], options: list[str] | None = None) -> None:
        """Install python packages.
        :param packages: a list of package specs to install.
        """
        self.__pip_install_progress(
            options=" ".join([*(options or []), *[shlex.quote(package) for package in packages]]),
            message=f"Installing python packages:\n{string.join_bullet(self.__format_packages(packages))}",
        )

    def upgrade_pip(self) -> bool:
        """Upgrade pip to its latest version.
        :return: Whether the upgrade succeeded.
        """
        return bash.execute(f"{self.pip} install --upgrade pip --quiet --no-color", raise_on_error=False) is not None

    def install_requirements(self, path: Path | str):
        """Install packages from a requirements.txt file.
        :param path: Path to the requirements.txt file or the containing directory.
        """
        if not any(self.missing_requirements(path, raise_if_error=False)):
            return

        requirements_path = self.__check_requirements_path(path)
        self.__pip_install_progress(
            options=f"-r '{requirements_path}'",
            message=f"Installing missing packages from {requirements_path}",
        )

    def __format_packages(self, packages: list[str]) -> list[str]:
        """Format a list of package specs for display."""
        formatted_packages = []

        for package in packages:
            match = RE_PACKAGE.search(package)

            if match is None:
                continue

            formatted_packages.append(
                f"{string.stylize(match.group('name'), 'color.purple')} "
                f"{match.group('op') or ''} {string.stylize(match.group('version') or '', 'color.cyan')}"
            )

        return formatted_packages

    def __pip_install_progress(self, options: str, message: str = "Installing packages"):
        """Run pip install with a progress spinner.
        :param options: The options to pass to `pip install` (packages or requirements file).
        :param message: The initial message to display in the progress spinner.
        """
        logger.info(message)

        with progress.spinner("Installing packages") as spinner:
            buffer: list[str] = []
            entire_buffer: list[str] = []
            packages: list[str] = []
            installed_packages: list[str] = []
            collected_packages_count = 0

            for line in bash.stream(f"{self.pip} install {options} --no-color"):
                if not line.strip() or line.startswith(" "):
                    buffer.append(line.strip())
                    entire_buffer.append(line)

                if line.startswith("Collecting"):
                    buffer.clear()
                    collected_packages_count += 1
                    spinner.update(f"Collecting {collected_packages_count} python packages")

                elif line.startswith("Building wheels for collected packages:"):
                    buffer.clear()
                    packages = line.replace(",", "").split(" ")[5:]
                    spinner.update(f"Building wheels for {len(packages)} python packages")

                elif line.strip().startswith("Building wheel for"):
                    buffer.clear()
                    package = line.strip().split(" ")[3]
                    spinner.update(f"Building wheels for {len(packages)} python packages ({package})")

                elif line.startswith("Failed to build"):
                    spinner.stop()
                    logger.error("Failed to build python packages:\n" + "\n".join(buffer))
                    break

                elif line.startswith("Installing collected packages:"):
                    buffer.clear()
                    packages = line.replace(",", "").split(" ")[3:]
                    spinner.update(f"Installing {len(packages)} python packages")

                elif line.startswith("Successfully installed"):
                    buffer.clear()
                    installed_packages = line.split(" ")[2:]

        if installed_packages:
            installed_packages = [
                f"{string.stylize(name, 'color.purple')} == {string.stylize(version, 'color.cyan')}"
                for name, version in (package.rsplit("-", 1) for package in installed_packages)
            ]
            logger.info(
                f"Successfully installed {len(packages)} python packages:\n{string.join_bullet(installed_packages)}"
            )
        elif any("ERROR:" in line for line in entire_buffer):
            logger.error("Failed to install python packages:")
            console.print()
            console.print("\n".join(entire_buffer), highlight=False)
        else:
            logger.info("All python packages are already installed and up-to-date")

    def __pip_freeze_all(self) -> CompletedProcess:
        """Run pip freeze to list all installed packages."""
        if (packages := self.pip_freeze_cache.get("pip freeze")) is not None:
            return packages

        packages = bash.execute(f"{self.pip} freeze --all")

        if packages is None:
            raise OdevError("Failed to run pip freeze")

        self.pip_freeze_cache.set("pip freeze", packages)
        return packages

    def __package_spec(self, package: str) -> tuple[str, str]:
        """Get the name and version of a package spec.
        :param package: The package spec to parse.
        :return: A tuple with the package name and version.
        """
        if "==" in package:
            package_name, package_version = package.split("==")
        elif " @ " in package or package.startswith("git+"):
            # With a line in requirements.txt as follows:
            #   odoo_upgrade @ git+https://github.com/odoo/upgrade-util@aaa1f0fee6870075e25cb5e6744e4c589bb32b46
            # Consider:
            #   - Package name:   odoo_upgrade
            #   - Version:        aaa1f0fee6870075e25cb5e6744e4c589bb32b46
            package_name, package_url = package.split(" @ ") if " @ " in package else (package, package)
            package_version = package_url.split("@")[-1] if "@" in package_url else "1.0.0"
        else:
            raise ValueError(f"Invalid package specification {package!r}")

        return package_name.strip().lower(), package_version.strip()

    def installed_packages(self) -> Mapping[str, Version | str]:
        """Run pip freeze.

        :return: The result of the pip command execution.
        :rtype: CompletedProcess
        """
        if (installed := self.installed_packages_cache.get(self.path.as_posix())) is not None:
            return installed

        freeze = self.__pip_freeze_all()
        packages = freeze.stdout.decode().splitlines()
        installed: MutableMapping[str, Version | str] = {}

        for package in packages:
            package_name, package_version = self.__package_spec(package)

            try:
                package_version = parse_version(package_version.strip())
            except InvalidVersion:
                logger.debug(f"Invalid version number format for python package {package_name!r}: {package_version!r}")

            installed[package_name.strip().lower()] = package_version

        self.installed_packages_cache.set(self.path.as_posix(), installed)
        return installed

    def missing_requirements(self, path: Path | str, raise_if_error: bool = True) -> Generator[str, None, None]:  # noqa: PLR0912
        """Check for missing packages in a requirements.txt file.
        Useful to ensure all packages have the correct version even if the user already installed some packages
        manually.

        :param path: Path to the requirements.txt file or the containing directory.
        :return: A list of missing packages.
        :rtype: List[str]
        """
        try:
            requirements_path = self.__check_requirements_path(path)
        except FileNotFoundError as error:
            if raise_if_error:
                raise error from error
            return

        logger.debug(f"Checking missing python packages from {requirements_path}")
        installed_packages = self.installed_packages()
        required_packages = requirements_path.read_text().splitlines()

        for line_ in required_packages:
            line = line_.split("#", 1)[0].strip()

            if not line.strip():
                continue

            if "git+" in line:
                if " @ " not in line:
                    logger.warning(
                        f"Git requirement {line!r} is not named. "
                        "Please use the format 'package_name @ git+url@version' to avoid issues."
                    )
                package_name, package_version = self.__package_spec(line)
                installed_version = installed_packages.get(package_name)

                if installed_version is None:
                    logger.debug(f"Missing git python package {package_name!r}")
                    yield line

                # A branch or tag cannot be compared with the commit pip freeze reports, only a commit can
                elif re.fullmatch(r"[0-9a-f]{7,40}", package_version) and not str(installed_version).startswith(
                    package_version
                ):
                    logger.debug(
                        f"Incorrect git python package version {package_name!r} "
                        f"({installed_version!r} != {package_version!r})"
                    )
                    yield line

                continue

            try:
                requirement = Requirement(line)
            except InvalidRequirement:
                logger.debug(f"Ignoring unparsable requirement {line!r}")
                continue

            if requirement.marker is not None and not requirement.marker.evaluate(self.marker_environment):
                continue

            installed_version = installed_packages.get(requirement.name.lower())

            if installed_version is None:
                logger.debug(f"Missing python package {requirement.name}")
                yield line
                continue

            if not isinstance(installed_version, Version):
                raise TypeError(f"Invalid version {installed_version!r} for python package {requirement.name}")

            if not requirement.specifier:
                continue

            if not requirement.specifier.contains(installed_version, prereleases=True):
                logger.debug(
                    f"Incorrect python package version {requirement.name} "
                    f"({installed_version} does not satisfy {requirement.specifier})"
                )
                yield line

    def __check_requirements_path(self, path: Path | str) -> Path:
        requirements_path = Path(path).resolve()

        if requirements_path.is_dir():
            requirements_path = requirements_path / "requirements.txt"

        if not requirements_path.exists():
            raise FileNotFoundError(f"No requirements.txt found under {path}")

        return requirements_path

    def satisfies(self, specification: str) -> bool:
        """Check whether a package installed in this environment satisfies a requirement.

        :param specification: The requirement to check, e.g. `setuptools>=69.0.0,<82`.
        :return: True if the package is installed and its version satisfies the requirement.
        :rtype: bool
        """
        requirement = Requirement(specification)
        installed_version = self.installed_packages().get(requirement.name.lower())

        if not isinstance(installed_version, Version):
            return False

        return requirement.specifier.contains(installed_version, prereleases=True)

    @property
    def marker_environment(self) -> MutableMapping[str, str]:
        """Environment against which the markers of a requirement are evaluated.

        Requirements are evaluated for the python of *this* environment, not for the one odev
        itself runs under, so that a requirement conditioned on the python version is resolved
        for the Odoo installation it is going to be installed in.
        """
        version = self.version
        return {
            **default_environment(),
            "python_version": version,
            "python_full_version": version,
            "implementation_version": version,
        }

    def run_script(
        self,
        script: Path | str,
        args: list[str] | None = None,
        stream: bool = False,
        stream_filter: Callable[[str], str | None] | None = None,
        script_input: str | None = None,
    ) -> CompletedProcess:
        """Run a python script.

        :param script: Path to the python script to run.
        :param args: A list of arguments to pass to the script.
        :param stream: Whether to stream the output of the script to stdout.
        :param stream_filter: A callback function to filter/process lines. Return None to skip a line.
        :param script_input: A string to pass to the script as stdin.
        :return: The result of the script execution.
        :rtype: CompletedProcess
        """
        script_path = Path(script).resolve()
        args = args or []

        if not script_path.exists():
            raise FileNotFoundError(f"Python script not found at {script_path}")

        logger.debug(f"Running python script {script_path}")
        quoted_args = " ".join(shlex.quote(arg) for arg in args)
        command = f"{self.python} {script_path} {quoted_args}"

        if not stream:
            return bash.execute(command, input_data=script_input)

        if stream_filter is None:
            return bash.run(command, input_data=script_input)

        output = []
        returncode = 0
        try:
            for line in bash.stream(command, input_data=script_input):
                processed_line = stream_filter(line)
                if processed_line is not None:
                    output.append(processed_line)
        except CalledProcessError as error:
            returncode = error.returncode

        # Note: bash.stream mixes stdout and stderr via PTY, so we return the combined output as stdout.
        return CompletedProcess(command, returncode, stdout="\n".join(output).encode())

    def run(self, command: str) -> CompletedProcess | None:
        """Run a python command.

        :param command: The command to run.
        :return: The result of the command execution.
        :rtype: CompletedProcess
        """
        command = command.strip()

        if command.startswith("pip"):
            command = f"{self.python} -m {command}"
        elif command.startswith("-"):
            command = f"{self.python} {command}"
        else:
            command = f"{self.python} -c {shlex.quote(command)}"

        logger.info(f"Running {command!r} in virtual environment {self.path.name!r}:")
        console.print()
        return bash.run(command)
