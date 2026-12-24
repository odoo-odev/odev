"""A module for connecting to the Github API and interacting with repositories."""

import re
import shutil
from collections.abc import Callable, Generator, Mapping, Sequence
from itertools import islice
from pathlib import Path
from types import FrameType
from typing import (
    TYPE_CHECKING,
    ClassVar,
    NamedTuple,
    cast,
)
from urllib.parse import urlparse

from git import Git, GitCommandError, InvalidGitRepositoryError, NoSuchPathError, Remote, RemoteReference, Repo

from odev.common import bash, progress, ssh_hosts, string
from odev.common.connectors.base import Connector
from odev.common.console import console
from odev.common.errors import ConnectorError
from odev.common.logging import logging, silence_loggers
from odev.common.progress import Progress, spinner
from odev.common.signal_handling import capture_signals


if TYPE_CHECKING:
    from github import Github
    from github.Repository import Repository


GITHUB_DOMAIN = "github.com"
"""The domain of GitHub, the host of every repository named without one."""

GIT_FETCH_REMOTE_ORIGIN_ALL = "+refs/heads/*:refs/remotes/origin/*"
"""The git config value to fetch all branches from the remote."""

GIT_EXPECTED_REPO_PARTS = 2
"""The number of parts in the name of a repository hosted on GitHub (organization/repository)."""

GIT_SCP_URL_PATTERN = ssh_hosts.SCP_URL_PATTERN
"""An SSH URL in the scp-like syntax git accepts, as in `git@github.com:organization/repository.git`."""

GIT_WEB_PATH_SEPARATOR = "-"
"""The path segment GitLab puts between a project and its pages, as in `group/project/-/tree/main`."""

GIT_LOCAL_PATH_PREFIXES = ("/", ".", "~")
"""What a remote URL starts with when it points to a directory rather than to a host."""

GITHUB_SEARCH_DEFAULT_LIMIT = 20
"""The default maximum number of repositories returned by a search on the GitHub API."""

# Git progress opcodes, used for progress reporting
GIT_OPCODE_DOWNLOAD = 33
GIT_OPCODE_RESOLVE = 65
GIT_OPCODE_DONE = 66


logger = logging.getLogger(__name__)


class RepositoryReference(NamedTuple):
    """What identifies a git repository: the host serving it and its path on that host."""

    host: str
    """The domain of the host, without port."""

    namespace: str
    """The organization or nested groups owning the repository, as in `group/subgroup`."""

    name: str
    """The name of the repository, without its namespace."""

    @property
    def full_name(self) -> str:
        """The name `parse` reads back to the same reference.

        Returns:
            `namespace/name` on GitHub, `host/namespace/name` anywhere else.
        """
        if self.host == GITHUB_DOMAIN:
            return f"{self.namespace}/{self.name}"

        return f"{self.host}/{self.namespace}/{self.name}"

    @classmethod
    def parse(cls, repository: str) -> "RepositoryReference | None":
        """Read a reference out of a repository name or git URL.

        A name of two parts is hosted on GitHub. GitHub has no nested namespaces, so a longer
        name starts with its host, a domain, as in `gitlab.com/group/subgroup/project`.

        Args:
            repository: A repository name or a git URL, over HTTPS or SSH.

        Returns:
            The reference, or None if the value does not identify a repository.
        """
        repository = repository.strip()
        host: str | None = None
        location = repository

        if "://" in repository:
            url = urlparse(repository)
            host, location = (url.hostname if url.scheme != "file" else None), url.path
        elif match := GIT_SCP_URL_PATTERN.match(repository):
            host, location = match["host"], match["path"]

        parts = [part for part in location.rstrip("/").removesuffix(".git").split("/") if part]

        if GIT_WEB_PATH_SEPARATOR in parts:
            parts = parts[: parts.index(GIT_WEB_PATH_SEPARATOR)]

        if host is None:
            if repository.startswith(GIT_LOCAL_PATH_PREFIXES) or "://" in repository:
                # A directory says nothing of the host, keep what GitHub would name it
                parts = parts[-GIT_EXPECTED_REPO_PARTS:]
            elif len(parts) > GIT_EXPECTED_REPO_PARTS and "." in parts[0]:
                host, *parts = parts

        host = (host or GITHUB_DOMAIN).lower()

        if host.endswith(f".{GITHUB_DOMAIN}"):
            # GitHub answers on subdomains too, as `ssh.github.com` does for SSH over port 443
            host = GITHUB_DOMAIN

        if len(parts) < GIT_EXPECTED_REPO_PARTS or (host == GITHUB_DOMAIN and len(parts) > GIT_EXPECTED_REPO_PARTS):
            return None

        return cls(host=host, namespace="/".join(parts[:-1]), name=parts[-1])


class Stash:
    """A context manager for stashing and popping changes in a git repository."""

    # --- Low-level methods ----------------------------------------------------

    def __init__(self, repository: Repo):
        """Initialize the Git stash context manager.

        :param repository: The repository to stash changes in.
        """
        self.repository: Repo = repository
        """The repository to stash changes in."""

        self.stashed: bool = False
        """Whether changes have been stashed in the repository."""

    def __enter__(self):
        """Stash changes in the repository."""
        if self.repository.is_dirty():
            logger.debug(f"Stashing changes in repository {self.repository.working_dir!r}")
            self.repository.git.stash("save")
            self.stashed = True

    def __exit__(self, exc_type, exc_val, exc_tb):
        """Pop changes from the repository stash."""
        if not self.stashed:
            return

        logger.debug(f"Restoring stashed changes in repository {self.repository.working_dir!r}")

        try:
            self.repository.git.stash("pop")
        except GitCommandError as pop_error:
            # A conflicting pop leaves conflict markers in the working tree while keeping the stash entry, which is
            # how a checkout ends up with unparsable python files. Restore the tree instead and let the developer
            # replay the stash by hand, where the conflicts can actually be resolved.
            if self.repository.index.unmerged_blobs():
                try:
                    self.repository.git.reset("--hard", "HEAD")
                except GitCommandError as reset_error:
                    logger.warning(f"Failed to clean up {self.repository.working_dir!r}: {reset_error}")

            logger.warning(
                f"Failed to restore stashed changes in {self.repository.working_dir!r}: {pop_error}\n"
                "Your changes are kept in the stash, restore them with 'git stash pop'"
            )


class GitWorktree:
    """A dataclass for working with git worktrees."""

    # --- Attributes -----------------------------------------------------------

    connector: "GitConnector"
    """The connector to use to connect to the Github API."""

    path: Path
    """The path of the worktree."""

    ref: str
    """The ref of the worktree."""

    branch: str
    """The remote branch the worktree is attached to."""

    local_branch: str
    """The local branch the worktree is attached to."""

    commit: str
    """The commit the worktree is on."""

    bare: bool = False
    """Whether the worktree is bare."""

    detached: bool = False
    """Whether the worktree is detached."""

    locked: bool = False
    """Whether the worktree is locked.
    See https://git-scm.com/docs/git-worktree#Documentation/git-worktree.txt-lock
    """

    locked_reason: str | None = None
    """The reason why the worktree is locked."""

    prunable: bool = False
    """Whether the worktree is prunable.
    See https://git-scm.com/docs/git-prune
    """

    prunable_reason: str | None = None
    """The reason why the worktree is prunable."""

    _re_porcelain: ClassVar[re.Pattern[str]] = re.compile(
        r"""
        (?:
            (?:worktree\s)(?P<worktree>\/.+)?\n?
            (?:HEAD\s)(?P<commit>[a-f0-9]{40})?\n?
            (?:(?:branch\s)(?P<ref>refs\/heads\/(?P<branch>.+))\n?)?
            (?:(?P<detached>detached)\n?)?
            (?:(?P<bare>bare)\n?)?
            (?:(?P<locked>locked)\s?(?P<locked_reason>.+)?\n?)?
            (?:(?P<prunable>prunable)\s?(?P<prunable_reason>.+)?\n?)?
        )
        """,
        re.VERBOSE | re.MULTILINE,
    )
    """The regex to use to parse the output of `git worktree list --porcelain`."""

    def __init__(  # noqa: PLR0913
        self,
        connector: "GitConnector",
        worktree: str,
        ref: str,
        branch: str,
        commit: str,
        bare: bool = False,
        detached: bool = False,
        locked: bool = False,
        locked_reason: str | None = None,
        prunable: bool = False,
        prunable_reason: str | None = None,
    ):
        """Initialize the Git worktree.

        :param connector: The connector to use to connect to the Github API.
        :param worktree: The path of the worktree.
        :param branch: The branch of the worktree.
        :param commit: The commit of the worktree.
        """
        self.connector = connector
        self.path = Path(worktree)
        self.ref = ref
        self.local_branch = branch
        self.branch = branch.split("-odev-", 1)[0] if branch and "-odev-" in branch else branch
        self.commit = commit
        self.bare = bare
        self.detached = detached
        self.locked = locked
        self.locked_reason = locked_reason
        self.prunable = prunable
        self.prunable_reason = prunable_reason

    def __eq__(self, __o: object) -> bool:
        return isinstance(__o, GitWorktree) and self.path == __o.path

    def __hash__(self) -> int:
        return hash(self.path)

    def __repr__(self) -> str:
        return f"GitWorktree(name={self.name!r}, repository={self.connector.name!r}, revision='{self.branch or self.commit}')"

    @property
    def name(self):
        """The name of the worktree."""
        return self.path.parent.name if self.connector.odev.worktrees_path in self.path.parents else "master"

    @property
    def repository(self) -> Repo:
        """Get the repository object for the worktree.

        :return: The repository object.
        :rtype: Repo
        """
        return Repo(self.path)

    @classmethod
    def parse(cls, connector: "GitConnector", entry: str) -> "GitWorktree":
        """Parse an entry from `git worktree list --porcelain` Git worktree.

        :param entry: The entry to parse.
        :return: The Git worktree.
        :rtype: GitWorktree
        """
        matched_values = cast(re.Match[str], cls._re_porcelain.search(entry)).groupdict()
        values: Mapping[str, str | bool] = {
            key: bool(value) if key in ("bare", "detached", "locked", "prunable") else value
            for key, value in matched_values.items()
        }
        return cls(connector, **values)

    def pending_changes(self) -> tuple[int, int]:
        """Check for changes in the worktree and return a tuple of commits behind and ahead.

        :return: A tuple of commits behind and ahead.
        :rtype: Tuple[int, int]
        """
        if self.detached:
            return 0, 0
        repo = Repo(self.path)
        try:
            rev_list: str = repo.git.rev_list("--left-right", "--count", "@{u}...HEAD")
            commits_behind, commits_ahead = (int(commits) for commits in rev_list.split("\t"))
        except GitCommandError as e:
            if "no upstream configured" in str(e) or "does not point to a branch" in str(e):
                return 0, 0
            raise
        else:
            return commits_behind, commits_ahead


class GithubConnector(Connector):
    """A class for connecting to the Github API, without any repository context."""

    _token: str | None = None
    """The Github API token for the current session."""

    _connection: "Github | None" = None
    """The connection to the Github API."""

    @property
    def url(self) -> str:
        """The URL to the Github API."""
        return f"https://api.{GITHUB_DOMAIN}"

    @property
    def authenticated(self) -> bool:
        """Whether the current session is authenticated."""
        if self._connection is None:
            return False

        from github import GithubException  # noqa: PLC0415 - importing the GitHub API client is expensive

        try:
            self._connection.get_user().login  # noqa: B018 - login is a property
        except GithubException:
            return False
        else:
            return True

    def connect(self):
        """Connect to the Github API."""
        from github import Auth as GithubAuth, Github  # noqa: PLC0415 - importing the GitHub API client is expensive

        if self._token is None:

            def get_token(prompt: bool) -> str | None:
                return self.store.secrets.get(
                    GITHUB_DOMAIN,
                    scope="api",
                    fields=["password"],
                    prompt_format="GitHub API token:",
                    ask_missing=prompt,
                ).password

            token = get_token(prompt=False)

            if not token:
                logger.info(
                    """Connection to your GitHub account is necessary to pursue this operation, please configure a
                    Personal Access Token (classic) on https://github.com/settings/tokens with the following permissions:
                    - repo (all)
                    - user:
                        - read:user
                        - user:email
                    """
                )
                token = get_token(prompt=True)

            self._token = token

        if not self.connected:
            self._connection = Github(auth=GithubAuth.Token(self._token))  # type: ignore [assignment]

        if not self.authenticated:
            logger.warning("Failed to connect to Github API, please check your token is valid")
            self.store.secrets.invalidate(GITHUB_DOMAIN, scope="api")
            self._disconnect()
            self.connect()
            return

        logger.debug("Connected to Github API")

    def disconnect(self):
        """Disconnect from the Github API."""
        self._disconnect()
        logger.debug("Disconnected from Github API")

    def _disconnect(self):
        """Disconnect from the Github API."""
        self._token = None
        del self._connection

    def search_repositories(
        self,
        query: str,
        limit: int = GITHUB_SEARCH_DEFAULT_LIMIT,
        sort: str | None = None,
        order: str = "desc",
    ) -> "list[Repository]":
        """Search for repositories on GitHub.

        :param query: The search query, using the GitHub search syntax.
        :param limit: The maximum number of repositories to return.
        :param sort: How to sort the results, one of `stars`, `forks` or `updated`; defaults to best match.
        :param order: The direction of the sort, one of `asc` or `desc`.
        :return: The repositories matching the search query.
        """
        if limit <= 0:
            return []

        with self:
            results = cast("Github", self._connection).search_repositories(
                query,
                **({"sort": sort, "order": order} if sort else {}),
            )

            return list(islice(results, limit))

    def get_repository(self, name: str) -> "Repository | None":
        """Fetch a repository from GitHub by its full name, without cloning it.

        :param name: The full name of the repository, in the format `organization/repository`.
        :return: The repository, or `None` if it does not exist or cannot be accessed.
        """
        from github import GithubException, UnknownObjectException  # noqa: PLC0415 - the GitHub client is expensive

        with self:
            try:
                return cast("Github", self._connection).get_repo(name)
            except UnknownObjectException:
                return None
            except GithubException as error:
                logger.debug(f"Failed to fetch repository {name!r}: {error}")
                return None

    @staticmethod
    def get_repository_file(repository: "Repository", path: str, ref: str | None = None) -> str | None:
        """Fetch the content of a file inside a remote repository, without cloning it.

        :param repository: The remote repository to fetch the file from.
        :param path: The path to the file, relative to the root of the repository.
        :param ref: The branch, tag or commit to fetch the file from; defaults to the default branch.
        :return: The decoded content of the file, or `None` if it does not exist or cannot be read.
        """
        from github import GithubException, UnknownObjectException  # noqa: PLC0415 - the GitHub client is expensive

        try:
            contents = repository.get_contents(path, **({"ref": ref} if ref else {}))
        except UnknownObjectException:
            return None
        except GithubException as error:
            logger.debug(f"Failed to fetch {path!r} from repository {repository.full_name!r}: {error}")
            return None

        if isinstance(contents, list):
            return None

        try:
            return contents.decoded_content.decode("utf-8")
        except (AssertionError, UnicodeDecodeError):
            # Contents are not base64-encoded for files bigger than 1 MB, which `decoded_content` asserts
            logger.debug(f"Could not decode {path!r} from repository {repository.full_name!r}")
            return None


class GitConnector(GithubConnector):
    """A class for connecting to a git repository, hosted on GitHub unless it names another host."""

    _host: str
    """The domain of the host serving the repository."""

    _organization: str
    """The organization or nested groups to which the repository belongs."""

    _repository: str
    """The name of repository to connect to."""

    _ssh_url: str | None = None
    """The `ssh://` URL the connector was created with: it may carry a port or a user the name cannot."""

    _requirements_changed: bool = False
    """Whether the requirements.txt file has been modified since the last pull."""

    def __init__(self, repo: str, path: Path | None = None):
        """Initialize the git connector.
        :param repo: The repository to connect to, as a name, a git URL or the path to a local clone.
            A name is `organization/repository` on GitHub, `host/group/.../project` on another host.
        :param path: The path to the repository, inferred from the Odev config if omitted.
        """
        super().__init__()

        # If repo looks like an absolute path, use it as the path
        if not path and repo and Path(repo).is_absolute():
            path = Path(repo)

        self._path: Path | None = path
        reference: RepositoryReference | None = None

        if path is not None and path.joinpath(".git").exists():
            reference = self._name_from_remote(path)

        if repo.strip().startswith("ssh://"):
            self._ssh_url = repo.strip()

        self._host, self._organization, self._repository = reference or self._name_from_string(
            self._fallback_name(repo, path)
        )

    @staticmethod
    def _fallback_name(repo: str, path: Path | None) -> str:
        """Best guess of the repository name when it cannot be read from a git remote.
        :param repo: The repository as passed to the connector.
        :param path: The path to the repository, if any.
        :return: The repository name in the format `organization/repository`.
        """
        if path is not None and (not repo or Path(repo).is_absolute()):
            return f"{path.parent.name}/{path.name}"

        return repo

    @classmethod
    def _name_from_remote(cls, path: Path) -> RepositoryReference | None:
        """Read the host and name of a local git repository from its remote.
        The remote is the only reliable source of truth: the directory a repository is cloned to
        may not follow the `<repositories>/<organization>/<repository>` convention.
        :param path: The path to the local repository.
        :return: The reference to the repository, or None if it cannot be determined.
        """
        try:
            remotes = list(Repo(path).remotes)
        except (GitCommandError, InvalidGitRepositoryError, NoSuchPathError, ValueError) as error:
            logger.debug(f"Could not read the git repository at {path.as_posix()}: {error}")
            return None

        remote = next((remote for remote in remotes if remote.name == "origin"), None) or next(iter(remotes), None)

        if remote is None:
            logger.debug(f"No git remote configured for the repository at {path.as_posix()}")
            return None

        reference = RepositoryReference.parse(remote.url)

        if reference is None:
            logger.debug(f"Unexpected git remote URL {remote.url!r} for the repository at {path.as_posix()}")
            return None

        layout = (reference.host, *reference.namespace.split("/"), reference.name)

        if reference.host != GITHUB_DOMAIN and path.parts[-len(layout) :] != layout:
            # The host of a remote may be an alias of GitHub set in the SSH config. Only a clone
            # stored as `<host>/<group>/.../<project>` is known to belong to another host.
            return RepositoryReference(GITHUB_DOMAIN, reference.namespace.rsplit("/", 1)[-1], reference.name)

        return reference

    def _name_from_string(self, repo: str) -> RepositoryReference:
        """Parse the host and name of a repository out of a repository name or git URL.
        :param repo: The repository name or a valid git URL.
        :return: The reference to the repository.
        """
        reference = RepositoryReference.parse(repo)

        if reference is None:
            raise ConnectorError(
                "Invalid repository format: expected a valid git URL or repository name in one of the formats:\n"
                + string.join_bullet(
                    [
                        string.stylize(url, "color.purple")
                        for url in (
                            "organization/repository",
                            "https://github.com/organization/repository",
                            "git@github.com:organization/repository.git",
                            "gitlab.com/group/subgroup/project",
                            "https://gitlab.com/group/subgroup/project",
                            "git@gitlab.com:group/subgroup/project.git",
                        )
                    ],
                ),
                self,
            )

        return reference

    def __repr__(self) -> str:
        return f"GitConnector({self.name!r})"

    def __eq__(self, __o) -> bool:
        return isinstance(__o, GitConnector) and self.name == __o.name

    def __hash__(self) -> int:
        return hash(self.name)

    @property
    def host(self) -> str:
        """The domain of the host serving the repository."""
        return self._host

    @property
    def name(self) -> str:
        """The name of the repository, starting with its host unless it is hosted on GitHub."""
        return RepositoryReference(self._host, self._organization, self._repository).full_name

    @property
    def path(self) -> Path:
        """The path to the repository."""
        return self._path or self.config.paths.repositories / self.name

    @property
    def exists(self) -> bool:
        """Whether the repository exists locally."""
        return self.path.is_dir() and self.path / ".git" in self.path.iterdir()

    @property
    def url(self) -> str:
        """The URL to the repository."""
        return f"https://{self._host}/{self._organization}/{self._repository}"

    @property
    def ssh_url(self) -> str:
        """The SSH URL to the repository."""
        return f"git@{self._host}:{self._organization}/{self._repository}.git"

    @property
    def remote_url(self) -> str:
        """The URL git reaches the repository at: its remote once cloned, an SSH URL before that."""
        if self.remote is not None:
            return self.remote.url

        return self._ssh_url or self.ssh_url

    @property
    def repository(self) -> Repo | None:
        """The repository object."""
        try:
            if self.path.is_dir() and (self.path / ".git").exists():
                return Repo(self.path)
        except (GitCommandError, InvalidGitRepositoryError, NoSuchPathError) as e:
            logger.debug(f"Failed to load repository at {self.path}: {e}")

        return None

    @property
    def remote(self) -> Remote | None:
        """The reference to the remote of the local repository."""
        if self.repository is None:
            return None

        if hasattr(self.repository.remotes, "origin"):
            return self.repository.remotes.origin

        if self.repository.remotes:
            return self.repository.remotes[0]

        return None

    @property
    def remote_branch(self) -> RemoteReference | None:
        """Reference to the tracked branch on the remote."""
        if self.repository is None or self.remote is None:
            return None

        return self.repository.active_branch.tracking_branch()

    @property
    def default_branch(self) -> str | None:
        """The main branch of the repository."""
        if self.repository is None:
            return None

        if self.remote is None:
            if not self.repository.heads:
                return None

            return self.repository.heads[0].name.split("/")[-1]

        return self._remote_default_branch(self.repository, self.remote.name)

    def _remote_default_branch(self, repository: Repo, remote: str) -> str | None:
        """Read the branch a remote points its HEAD to, from the local references when they record it.

        Args:
            repository: The local repository.
            remote: The name of the remote.

        Returns:
            The name of the branch, or None if the remote cannot tell.
        """
        try:
            reference: str = repository.git.symbolic_ref(f"refs/remotes/{remote}/HEAD")
            # The local HEAD of a remote outlives the branch it points to when that branch is renamed
            repository.git.rev_parse("--verify", "--quiet", reference)
        except GitCommandError:
            logger.debug(f"No default branch known locally for repository {self.name!r}, asking the remote")
        else:
            return reference.removeprefix(f"refs/remotes/{remote}/")

        try:
            references = cast(str, repository.git.ls_remote("--symref", remote, "HEAD"))
        except GitCommandError as error:
            logger.debug(f"Failed to read the default branch of repository {self.name!r}: {error}")
            return None

        match = re.search(r"^ref: refs/heads/(?P<branch>\S+)\s+HEAD$", references, re.MULTILINE)

        return match["branch"] if match else None

    @property
    def branch(self) -> str | None:
        """The current branch of the repository."""
        if self.repository is None or self.repository.head.is_detached:
            return None

        return self.repository.active_branch.name.split("/")[-1]

    @property
    def is_dirty(self) -> bool:
        """Whether the repository has uncommitted changes."""
        return self.repository.is_dirty(untracked_files=True) if self.exists and self.repository else False

    @property
    def is_protected_branch(self) -> bool:
        """Whether the current branch is a protected branch (main or master)."""
        return self.branch in ("main", "master")

    @property
    def requirements_path(self) -> Path:
        """Path to the requirements.txt path of the repo, if present."""
        return self.path / "requirements.txt"

    @property
    def worktrees_path(self) -> Path:
        """Path to the worktrees directory."""
        return self.odev.home_path / "worktrees"

    def update(self):
        """Update the repository."""
        if self.repository and self.remote:
            self.prune_worktrees()
            self.pull()
            self.fetch()
            self.fetch_worktrees()

    def _check_repository(self, force_clone: bool = False):
        """Check whether the repository exists locally."""
        if self.repository is None:
            logger.error(f"Repository {self.name!r} does not exist")

            if force_clone or console.confirm("Do you want to clone it now?", default=True):
                self.clone("master")
                return

            raise ConnectorError("Repository does not exist", self)

    def fetch(self, detached: bool = True):
        """Fetch changes from the remote in a detached process.
        If detached is `True`, doesn't wait for the fetch to end so pulling right after calling this method
        may result in changes not being downloaded.
        Attention: Do not call right before `pull` as both git processes might enter into conflict.

        :param detached: Whether to run the fetch in a detached process.
        """
        if detached:
            bash.detached(f"cd {self.path} && git fetch")
        else:
            self._ensure_host_trusted()

            with progress.spinner(f"Fetching changes in repository {self.name!r}"):
                self.repository.git.fetch("--all")

            logger.info(f"Fetched changes in repository {self.name!r}")

    def fetch_worktrees_branches(self, worktrees: Sequence[GitWorktree]) -> None:
        """Fetch only the remote branches tracked by the given worktrees, and wait for the fetch to end.

        :param worktrees: The worktrees of this repository to fetch the changes of. Those tracking no remote branch
            are skipped, having nothing to compare to.
        """
        branches: dict[str, set[str]] = {}

        for worktree in worktrees:
            if worktree.detached:
                continue

            tracked = worktree.repository.active_branch.tracking_branch()

            if tracked is not None:
                branches.setdefault(tracked.remote_name, set()).add(tracked.remote_head)

        if not branches:
            return

        self._ensure_host_trusted()

        with progress.spinner(f"Fetching changes in repository {self.name!r}"):
            for remote, names in branches.items():
                try:
                    self.repository.git.fetch(remote, *sorted(names))
                except GitCommandError as error:
                    if "couldn't find remote ref" not in str(error):
                        raise

                    # One of the branches was deleted from the remote, which must not hold back the other ones
                    self.repository.git.fetch(remote)

        logger.info(f"Fetched changes in repository {self.name!r}")

    def _get_clone_options(self, revision: str | None = None) -> list[str]:
        """Get the options to use when cloning the repository, passed through to git.
        :param revision: The revision to checkout when cloning the repository.
        """
        options = ["--recurse-submodules"]

        if self.config.repositories.blobless:
            options.append("--filter=blob:none")

        if revision is not None:
            options.extend(["--branch", revision])

        return options

    def clone(self, revision: str | None = None):
        """Clone the repository locally.
        :param revision: The revision to checkout when cloning the repository.
        """
        if self.path.exists():
            if revision is not None and self.exists:
                self.checkout(revision)

            return logger.debug(f"Repository {self.name!r} already cloned to {self.path.as_posix()}")

        logger.debug(
            f"Cloning repository {self.name!r} to {self.path}" + (f" on revision {revision!r}" if revision else "")
        )

        self._ensure_host_trusted()

        try:
            self._git_progress(
                Repo.clone_from,
                self.remote_url,
                self.path,
                multi_options=self._get_clone_options(revision),
            )
        except GitCommandError as error:
            if revision and "fatal: Remote branch" in str(error) and "not found" in str(error):
                logger.warning(f"Branch {revision!r} not found for {self.name!r}, falling back to default branch")
                return self.clone(revision=None)

            message: str = f"Failed to clone repository {self.name!r} to {self.path}"

            if error.stderr:
                message += f": {error.stderr}"

            raise ConnectorError(message, self) from error
        else:
            logger.info(
                f"Cloned repository {self.name!r} to {self.path.as_posix()}"
                + (f" on revision {revision!r}" if revision else "")
            )

    def pull(self, force: bool = False) -> None:
        """Pull the latest modifications from the remote repository.
        :param force: Whether to force the pull operation.
        """
        if self.repository is None or self.remote is None or not self.has_pending_changes():
            return

        logger.info(f"Repository {self.name!r} has pending changes on revision {self.branch!r}")
        self.check_requirements()

        if force or console.confirm("Pull changes now?", default=True):
            self._ensure_host_trusted()

            try:
                with Stash(self.repository):
                    self._git_progress(self.remote.pull, ff_only=True)
            except GitCommandError as error:
                message: str = f"Failed to pull changes in repository {self.name!r}"

                if error.stderr:
                    message += f": {error.stderr}"

                raise ConnectorError(message, self) from error

    def checkout(self, revision: str | None = None, quiet: bool = False) -> None:
        """Checkout a branch in the repository.
        :param revision: The revision to checkout. Defaults to the main branch of the repository.
        :param quiet: Do not log checkout status.
        """
        self._check_repository()

        if self.repository is None:
            raise ConnectorError("Repository does not exist", self)

        if revision is None:
            revision = self.default_branch

        if revision == self.branch:
            return logger.debug(f"Revision {revision!r} already checked out in repository {self.name!r}")

        logger.debug(f"Checking out revision {revision!r} in repository {self.name!r}")

        try:
            self.repository.git.checkout(revision, quiet=True)
        except GitCommandError as error:
            message: str = f"Failed to checkout revision {revision!r} in repository {self.name!r}"

            if error.stderr:
                if "error: pathspec" in error.stderr:
                    logger.warning(f"Git ref {revision!r} not found in repository {self.name!r}")

                    self._ensure_host_trusted()

                    with progress.spinner(f"Fetching revision {revision!r} from remote, this might take a while"):
                        self._set_remote_origin_fetch_config()
                        self.repository.git.fetch("origin", revision)

                    return self.checkout(revision, quiet=quiet)

                message += f": {error.stderr}"

            raise ConnectorError(message, self) from error
        else:
            if not quiet:
                logger.info(f"Checked out revision {revision!r} in repository {self.name!r}")

    def pending_changes(self) -> tuple[int, int]:
        """Get the number of pending commits to be pulled and pushed.

        :return: A tuple of the number of commits behind and the number of commits ahead.
        :rtype: Tuple[int, int]
        """
        if self.repository is None or self.remote_branch is None:
            return 0, 0

        rev_list: str = self.repository.git.rev_list("--left-right", "--count", "@{u}...HEAD")
        commits_behind, commits_ahead = (int(commits_count) for commits_count in rev_list.split("\t"))
        return commits_behind, commits_ahead

    def has_pending_changes(self):
        """Check whether the current branch in the repository has pending changes ready to be pulled."""
        if self.remote_branch is None or self.remote is None:
            return False

        commits_behind, commits_ahead = self.pending_changes()
        message_behind = f"{commits_behind} commit{'s' if commits_behind > 1 else ''} behind"
        message_ahead = f"{commits_ahead} commit{'s' if commits_ahead > 1 else ''} ahead of"
        message_repo = f"Repository {self.name!r}"

        if commits_behind and commits_ahead:
            logger.debug(f"{message_repo} is {message_behind} and {message_ahead} {self.remote.name}")
        elif commits_behind:
            logger.debug(f"{message_repo} is {message_behind} {self.remote.name}")
        elif commits_ahead:
            logger.debug(f"{message_repo} is {message_ahead} {self.remote.name}")
        else:
            logger.debug(f"{message_repo} is up-to-date with {self.remote.name}")

        if commits_ahead:
            return False

        return bool(commits_behind)

    def check_requirements(self):
        """Check whether a requirements.txt file exists in the current repository and if has been modified
        since the last pull.
        """
        if self.repository is None:
            self._requirements_changed = False
            return

        requirements_file = self.path / "requirements.txt"

        diff = self.repository.git.diff("--name-only", "HEAD", "--", requirements_file).strip()

        if diff == requirements_file.as_posix():
            logger.debug(f"Repository {self.name!r} requirements have changed since last version")

        self._requirements_changed = bool(diff)

    def _transport_url(self) -> str | None:
        """Read the URL git connects to, once it has applied the `insteadOf` rewrites of its configuration.

        Returns:
            The URL, or None if git runs its own ssh command, whose options odev cannot see.
        """
        git = self.repository.git if self.repository is not None else Git()

        try:
            if git.config("--get", "core.sshCommand"):
                return None
        except GitCommandError:
            logger.debug("No ssh command set in the configuration of git")

        try:
            return cast(str, git.ls_remote("--get-url", self.remote_url)).strip()
        except GitCommandError:
            return self.remote_url

    def _ensure_host_trusted(self) -> None:
        """Settle whether to trust the SSH host of the remote while the terminal is still free to ask."""
        if (url := self._transport_url()) is None:
            return

        try:
            ssh_hosts.ensure_trusted(url)
        except ssh_hosts.UntrustedHostError as error:
            raise ConnectorError(
                f"Cannot reach repository {self.name!r}: {error}, add it to your known hosts to proceed",
                self,
            ) from error

    def _git_progress(self, operation: Callable, *args, **kwargs):
        """Display a progress bar when performing time-consuming git operations."""
        progress = Progress()
        task_description_clone = f"Downloading repository {self.name!r}"
        task_description_delta = f"Resolving deltas in {self.name!r}"
        task = progress.add_task(task_description_clone, total=None, start=False)

        def update_progress(
            operation_code: int, current_count: int, max_count: int | None = None, message: str | None = None
        ):
            if operation_code == GIT_OPCODE_DONE:
                progress.stop_task(task)
                progress.stop()
                logger.debug(f"Cloned repository {self.name!r}")
                return
            if operation_code == GIT_OPCODE_DOWNLOAD:
                progress.start_task(task)
            elif operation_code == GIT_OPCODE_RESOLVE:
                progress.update(task, description=task_description_delta)

            progress.update(task, total=max_count, completed=current_count)

        def signal_handler_progress(signal_number: int, frame: FrameType | None = None, message: str | None = None):
            progress.stop_task(task)
            progress.stop()
            logger.warning(f"{task_description_clone}: task interrupted by user")
            raise KeyboardInterrupt

        progress.start()

        with capture_signals(handler=signal_handler_progress):
            try:
                result = operation(*args, **kwargs, progress=update_progress)
            except GitCommandError as error:
                progress.stop_task(task)
                progress.stop()
                raise error from error
            else:
                progress.stop_task(task)
                progress.stop()
                return result

    def worktrees(self) -> Generator[GitWorktree, None, None]:
        """Iterate over the working trees of the git repository."""
        if self.repository is None:
            return

        tree_list: str = self.repository.git.worktree("list", "--porcelain")

        for worktree in [tree.strip() for tree in tree_list.split("\n" * 2) if tree and tree.startswith("worktree ")]:
            yield GitWorktree.parse(self, worktree)

    def _resolve_worktree_path(self, path: Path | str) -> Path:
        """Resolve the path of a worktree.
        :param path: Path to the worktree.
        """
        if isinstance(path, str):
            path = Path(path)

        if not path.is_absolute():
            path = (self.worktrees_path / path).resolve()

        return path

    def _set_remote_origin_fetch_config(self):
        """Ensure the remote.origin.fetch config is set to fetch all branches."""
        fetch_config = self.repository.git.config("--get", "remote.origin.fetch").strip()

        if fetch_config != GIT_FETCH_REMOTE_ORIGIN_ALL:
            logger.debug(
                f"Setting remote.origin.fetch config to fetch all branches in repository {self.name!r} "
                f"(was {fetch_config!r})"
            )
            self.repository.git.config("remote.origin.fetch", GIT_FETCH_REMOTE_ORIGIN_ALL)

    def _has_local_revision(self, revision: str) -> bool:
        """Whether the clone already holds a revision to create a worktree from, without fetching it.

        :param revision: Branch (tracked from the remote) or commit SHA.
        """
        reference = revision if re.match("^[a-f0-9]{40}$", revision) else f"origin/{revision}"

        try:
            self.repository.git.rev_parse("--verify", "--quiet", f"{reference}^{{commit}}")
        except GitCommandError:
            return False

        return True

    def create_worktree(self, path: Path | str, revision: str | None = None):
        """Create a new worktree for the repository based on a specific revision or the default branch
        of the repository.

        :param path: Path to the worktree.
        :param revision: Revision to create the worktree from (branch or commit SHA). Defaults to the main branch
        of the repository.
        """
        self._check_repository()
        path = self._resolve_worktree_path(path)
        revision = (revision or self.default_branch or self.branch).replace("origin/", "")

        if path.exists():
            logger.debug(f"Old worktree {path!s} for repository {self.name!r} exists, removing it")

            try:
                self.repository.git.worktree("remove", path, "--force")
            except GitCommandError:
                logger.debug(
                    f"Failed to remove worktree {path!s} for repository {self.name!r}: "
                    "directory exists but is not registered as a worktree"
                )

            shutil.rmtree(path, ignore_errors=True)

        message = f"worktree {path.parent.name!r} for {self.name!r} in version {revision!r}"
        # Without anyone to answer the SSH prompts, nor always a key to authenticate with (agents run sandboxed),
        # build from what the clone already holds, the same way the weekly pull of the worktrees is skipped.
        offline = console.non_interactive and self._has_local_revision(revision)

        if offline:
            logger.debug(f"Non-interactive mode, creating {message} from the local clone without fetching")
        else:
            self._ensure_host_trusted()

        with spinner(f"Creating {message}"):
            logger.debug(f"Creating worktree {path!s} for repository {self.name!r} on branch {revision!r}")
            self.worktrees_path.mkdir(parents=True, exist_ok=True)

            try:
                name = path.parent.name
                local_revision = revision

                if not offline:
                    self.repository.git.fetch("origin", revision)

                if name != revision and not re.match("^[a-f0-9]{40}$", revision):
                    local_revision = f"{revision}-odev-{name}"
                    remote_revision = f"origin/{revision}"
                    self.repository.git.branch(local_revision, remote_revision, "--force")
                    self.repository.git.branch(local_revision, "--set-upstream-to", remote_revision, "--force")

                self.repository.git.worktree("add", path, local_revision, "--force")

            except GitCommandError as error:
                if "fatal: invalid reference" in error.stderr:
                    logger.debug(f"Revision {revision!r} does not exist in local repository {self.name!r}")
                    self._set_remote_origin_fetch_config()
                    self.create_worktree(path, revision)
                    return

                if "fatal: couldn't find remote ref" in error.stderr:
                    raise ConnectorError(
                        f"Revision {revision!r} does not exist in remote repository {self.name!r}",
                        self,
                    ) from error

                logger.error(f"Failed to create {message}:\n{error.stderr.strip()}")

                if console.confirm(
                    f"Repository {self.name!r} seems corrupted, try to fix by re-cloning the repository?", default=False
                ):
                    self.fix_corrupted(path, revision)
                    return

                raise ConnectorError("Aborted", self) from error

        logger.info(f"Created {message} in {path.as_posix()}")

    def remove_worktree(self, path: Path | str):
        """Remove a worktree from the repository.

        :param path: Path to the worktree.
        """
        self._check_repository()

        if self.repository is None:
            raise ConnectorError("Repository does not exist", self)

        path = self._resolve_worktree_path(path)

        if not path.exists():
            logger.debug(f"Worktree {path!s} for repository {self.name!r} does not exist")
            return

        message = f"worktree {path.parent.name!r} for {self.name!r}"

        with spinner(f"Removing {message}"):
            logger.debug(f"Removing worktree {path!s} for repository {self.name!r}")
            worktree = next((worktree for worktree in self.worktrees() if worktree.name == path.parent.name), None)

            if worktree is None:
                logger.debug(f"Worktree {path.parent.name!r} for repository {self.name!r} is not registered")
            else:
                self.repository.git.worktree("remove", path, "--force")
                shutil.rmtree(path, ignore_errors=True)

                if worktree.local_branch != worktree.branch:
                    self.repository.git.branch("-D", worktree.local_branch)

        logger.info(f"Removed {message} in {path.as_posix()}")

    def checkout_worktree(self, path: Path | str, revision: str | None = None):
        """Checkout a specific revision in an existing worktree.

        :param path: Path to the worktree.
        :param revision: Revision to checkout in the worktree (branch or commit SHA). Defaults to the default branch
        of the repository.
        """
        self._check_repository()

        if self.repository is None:
            raise ConnectorError("Repository does not exist", self)

        path = self._resolve_worktree_path(path)

        if not path.exists():
            logger.debug(f"Worktree {path!s} for repository {self.name!r} does not exist")
            return

        worktree = next((worktree for worktree in self.worktrees() if worktree.name == path.parent.name), None)

        if worktree is None:
            raise ConnectorError(f"Worktree {path.parent.name!r} for repository {self.name!r} does not exist", self)

        if revision in (worktree.branch, worktree.commit):
            logger.info(
                f"Worktree {path.parent.name!r} in repository {self.name!r} is already on revision {revision!r}"
            )
            return

        message = f"revision {revision!r} in worktree {path.parent.name!r} for {self.name!r}"

        with spinner(f"Checking out {message}"), silence_loggers("odev.common.connectors.git"):
            worktree.connector.remove_worktree(path)
            worktree.connector.create_worktree(path, revision)

        logger.info(f"Checked out {message} in {path.as_posix()}")

    def prune_worktrees(self):
        """Prune worktrees marked as prunable by git."""
        self._check_repository()

        if self.repository is None:
            raise ConnectorError("Repository does not exist", self)

        if any(worktree.prunable for worktree in self.worktrees()):
            prunable = [
                f"{self.name!r} on branch {worktree.branch!r}: {worktree.prunable_reason or 'unknown reason'}"
                for worktree in self.worktrees()
                if worktree.prunable
            ]

            logger.warning(f"Pruning worktrees for repository {self.name!r}:\n{string.join_bullet(prunable)}")
            self.repository.git.worktree("prune")

    def _filter_worktrees(self, worktrees: Sequence[GitWorktree]) -> list[GitWorktree]:
        """Filter a list of worktrees based on the current repository.

        :param worktrees: A list of worktrees to filter.
        :return: A list of worktrees that belong to the current repository, filtered.
        :rtype: List[GitWorktree]
        """
        if worktrees is None:
            return list(self.worktrees())

        return [worktree for worktree in self.worktrees() if worktree in worktrees]

    def _get_worktree(self, branch: str) -> GitWorktree | None:
        """Find a worktree based on a branch.

        :param branch: Branch to find a worktree for.
        :return: A worktree that belongs to the current repository and is based on the specified branch.
        :rtype: Optional[GitWorktree]
        """
        for worktree in self.worktrees():
            if worktree.branch == branch:
                return worktree
            if worktree.path.parent.name == branch:
                message = f"Worktree {self.name!r} for version {branch!r} "

                if worktree.detached:
                    message += f"is detached and points to commit {worktree.commit!r}"
                else:
                    message += f"is targeting another branch {worktree.branch!r}"

                logger.warning(message)
                return worktree

        return None

    def get_worktree(self, branch: str, create: bool = True) -> GitWorktree | None:
        """Find a worktree based on a branch and create it if needed.

        :param branch: Branch to find a worktree for.
        :param create: Whether to create the worktree if it does not exist.
        :return: A worktree that belongs to the current repository and is based on the specified branch.
        :rtype: Optional[GitWorktree]
        """
        self._check_repository()

        if self.repository is None:
            raise ConnectorError("Repository does not exist", self)

        worktree = self._get_worktree(branch)

        if not worktree and create:
            self.create_worktree(f"{branch}/{self._repository}", branch)
            return self.get_worktree(branch, create=create)

        return worktree

    def fetch_worktrees(self, worktrees: Sequence[GitWorktree] | None = None):
        """Fetch all worktrees of the repository.
        Attention: Do not call right before `pull_worktrees` as both git processes might enter into conflict.

        :param worktrees: A list of worktrees to fetch. If not specified, all worktrees will be fetched.
        """
        for worktree in self._filter_worktrees(worktrees or []):
            logger.debug(f"Fetching changes in worktree {worktree.path!s}")
            bash.detached(f"cd {worktree.path!s} && git fetch")

    def pull_worktrees(self, worktrees: Sequence[GitWorktree] | None = None, force: bool = False):
        """Pull all worktrees of the repository.

        :param worktrees: A list of worktrees to pull. If not specified, all worktrees will be pulled.
        """
        for worktree in self._filter_worktrees(worktrees or []):
            commits_behind, _ = worktree.pending_changes()
            logger.debug(f"Worktree at {worktree.path!s} is {commits_behind} commits behind 'origin/{worktree.branch}'")

            if commits_behind:
                if not force:
                    logger.info(f"Repository {self.name!r} on version {worktree.branch!r} has pending changes")

                    if not console.confirm("Pull changes now?", default=True):
                        continue

                self._ensure_host_trusted()

                with Stash(worktree.repository), progress.spinner(f"Pulling changes in worktree {worktree.path!s}"):
                    logger.debug(f"Pulling changes in worktree {worktree.path!s}")

                    try:
                        worktree.repository.git.pull("origin", worktree.branch, ff_only=True, quiet=True)
                    except GitCommandError as error:
                        logger.error(f"Failed to pull changes in worktree {worktree.path!s}:\n{error.args[2].decode()}")

    def list_remote_branches(self) -> list[str]:
        """List all remote branches of the repository, as they are on the remote now.

        Asked of git rather than of the GitHub API: the API hands back a hundred
        branches per request, which is forty round trips and a minute and a half on a
        repository the size of `odoo-ps/psbe-custom`, where `ls-remote` answers with all
        four thousand of them in under two seconds. Over the same URL the clone uses,
        and without needing one - the repository does not have to be local to be listed.

        :return: A list of all remote branches of the repository.
        :rtype: List[str]
        """
        self._ensure_host_trusted()
        references = Git().ls_remote("--heads", self.remote_url).splitlines()

        return [reference.split("refs/heads/", 1)[1] for reference in references if "refs/heads/" in reference]

    def fix_corrupted(self, path: Path | str | None = None, revision: str | None = None):
        """Fix a corrupted worktree by re-cloning the repository and creating a new worktree.

        :param path: Path to the worktree.
        :param revision: Revision to create the worktree from (branch or commit SHA). Defaults to the main branch
        of the repository.
        """
        self._check_repository()

        if self.repository is None:
            raise ConnectorError("Repository does not exist", self)

        worktrees: list[tuple[Path, str]] = []

        if path:
            path = self._resolve_worktree_path(path)
            revision = revision or self.default_branch or self.branch
            worktrees += [(path, revision)]

        for worktree in self.worktrees():
            if worktree.path == self.path:
                continue

            worktrees += [(worktree.path, worktree.branch)]
            self.remove_worktree(worktree.path)

        shutil.rmtree(self.path, ignore_errors=True)
        self.clone(revision)

        for worktree_info in worktrees:
            self.create_worktree(worktree_info[0], worktree_info[1])
