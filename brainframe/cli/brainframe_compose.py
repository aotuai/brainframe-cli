import json
import os
import stat
import subprocess
import sys
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Dict
from typing import List
from typing import Optional
from typing import Tuple

import i18n
import requests
import yaml
from packaging.version import InvalidVersion
from packaging.version import Version

from . import certs
from . import config
from . import frozen_utils
from . import os_utils
from . import print_utils
from .network import HTTP_TIMEOUT

# The URL to the docker-compose.yml
BRAINFRAME_DOCKER_COMPOSE_URL = "https://{subdomain}aotu.ai/releases/brainframe/{version}/docker-compose.yml"
# The URL to the latest tag, which is just a file containing the latest version
# as a string
BRAINFRAME_LATEST_TAG_URL = (
    "https://{subdomain}aotu.ai/releases/brainframe/latest"
)


def assert_installed(install_path: Path) -> None:
    compose_path = install_path / "docker-compose.yml"

    if not compose_path.is_file():
        print_utils.fail_translate(
            "general.brainframe-must-be-installed",
            install_env_var=config.install_path.name,
        )


def get_docker_compose_command():
    failure = None
    for command in (["docker", "compose"], ["docker-compose"]):
        try:
            compose_version = subprocess.check_output(
                command + ["version", "--short"],
                stderr=subprocess.DEVNULL,
            )
            return command, compose_version
        except FileNotFoundError:
            continue
        except (OSError, subprocess.CalledProcessError) as error:
            failure = "{}: {}".format(" ".join(command), error)
    if failure is not None:
        print_utils.fail_translate(
            "install.compose-command-failed", error=failure
        )
    print_utils.fail_translate(
        "install.install-dependency-manually", dependency="Docker Compose"
    )


def _base_command(install_path: Path) -> List[str]:
    """`docker compose` with the files of this installation"""
    full_command, _ = get_docker_compose_command()

    full_command += [
        "--file",
        str(install_path / "docker-compose.yml"),
    ]

    # Provide the override file if it exists
    compose_override_path = install_path / "docker-compose.override.yml"
    if compose_override_path.is_file():
        full_command += ["--file", str(compose_override_path)]

    # Provide the .env file if it exists
    env_path = install_path / ".env"
    if env_path.is_file():
        full_command += ["--env-file", str(env_path)]

    return full_command


def run(install_path: Path, commands: List[str]) -> None:
    assert_has_docker_permissions()

    full_command = _base_command(install_path)

    # Don't mutate the caller's list
    commands = list(commands)

    additional_help = None
    if "down" in commands:
        # "down" removes volumes by default, since the compose file's named
        # volumes are disposable (locks, packaging scratch space)
        if "--except-volumes" in commands:
            commands.remove("--except-volumes")
        elif "--volumes" not in commands and "-v" not in commands:
            commands.append("--volumes")
        if "--help" in commands:
            additional_help = (
                "    --except-volumes        Do not add --volumes to "
                '"brainframe compose down" (volumes are removed by default)'
            )

    if "up" in commands and not any(c in commands for c in ("--help", "-h")):
        # The web servers serve https with the certificate of this installation (made here when it is missing or when
        # the addresses of the computer changed). Containers that run with the old one are started again first,
        # since they keep the file they started with (and `up` does not touch a container whose settings are the same).
        # A new certificate: the services that run are started again. Otherwise only those that do not use the files of
        # this installation yet (started by an older CLI, with the empty placeholder volumes of docker-compose.yml).
        recreate_https_services(install_path, only_stale=not certs.ensure(install_path))

    # docker-compose.yml mounts the certificates from the install path that is in use, which may not be the default one
    os_utils.run(full_command + commands, env=compose_environment(install_path))

    if additional_help is not None:
        print_utils.print_color(
            additional_help, color=print_utils.Color.MAGENTA, file=sys.stderr
        )


def compose_environment(install_path: Path) -> dict:
    """The environment of docker compose: BRAINFRAME_INSTALL_PATH is the install path that is in use, and the variables of
    the https certificate files that exist (see certs.compose_variables). The same for every command, so that `down`, `ps`
    and `restart` see the configuration that `up` made the containers with. It wins over a value of the .env file."""
    env = dict(os.environ)
    # (absolute: docker compose resolves a relative path from the directory of the compose file, the CLI from its own
    # working directory)
    env[config.install_path.env_var_name] = str(Path(install_path).resolve())
    for name in certs.COMPOSE_VARIABLES:
        env.pop(name, None)  # (not the ones of the environment of the user: only the files of this installation)
    env.update(certs.compose_variables(install_path))
    return env


# The services of docker-compose.yml that serve https with the certificates of the installation
HTTPS_SERVICES = ["http-proxy", "devices"]


def _docker(arguments: List[str]) -> str:
    return subprocess.run(
        ["docker"] + arguments,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        universal_newlines=True,
    ).stdout


def _running_containers(install_path: Path, services: List[str]) -> Dict[str, str]:
    """The id of the running container of each of the services that has one"""
    command = _base_command(install_path)
    running = {}
    for service in services:
        try:
            ids = subprocess.run(
                command + ["ps", "-q", service],
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                universal_newlines=True,
                env=compose_environment(install_path),
            ).stdout.split()
            for container_id in ids:
                if _docker(["inspect", "-f", "{{.State.Running}}", container_id]).strip() == "true":
                    running[service] = container_id
        except OSError:
            continue
    return running


def _uses_installation_certificates(container_id: str, install_path: Path) -> bool:
    """True when the container has the certificate files of this installation mounted (an older brainframe CLI started it
    with the empty placeholder volumes of docker-compose.yml, or the files were made after it was started)"""
    try:
        mounts = json.loads(_docker(["inspect", "-f", "{{json .Mounts}}", container_id]) or "[]")
    except ValueError:
        return False
    wanted = certs.compose_variables(install_path)
    expected = {
        "/certs/bf_server.crt": wanted.get("BRAINFRAME_HTTPS_CERT"),
        "/certs/bf_server.key": wanted.get("BRAINFRAME_HTTPS_KEY"),
    }
    bound = {m.get("Destination"): m.get("Source") for m in mounts if m.get("Type") == "bind"}
    return all(source is not None and bound.get(target) == source for target, source in expected.items())


def recreate_https_services(install_path: Path, only_stale: bool = False) -> None:
    """Starts the https services that are running again, so that they serve the certificate of this installation (a
    container keeps the file it started with: a new file is another one).

    :param only_stale: only the services whose container does not have the certificate files of this installation mounted
    """
    assert_has_docker_permissions()
    running = _running_containers(install_path, HTTPS_SERVICES)
    services = [
        service
        for service, container_id in running.items()
        if not only_stale or not _uses_installation_certificates(container_id, install_path)
    ]
    if not services:
        return
    print_utils.translate("certs.restarting-services", services=", ".join(services))
    base = _base_command(install_path)
    env = compose_environment(install_path)
    # Removed and started, not `up --force-recreate`: docker-compose v1 cannot recreate a container with a newer docker engine
    # (KeyError: 'ContainerConfig'), and this works with both
    os_utils.run(base + ["rm", "-s", "-f"] + services, env=env)
    os_utils.run(base + ["up", "-d", "--no-deps"] + services, env=env)


def assert_certs_ready(install_path: Path) -> None:
    """Makes sure that the files that docker-compose.yml mounts exist (see certs.assert_ready)"""
    certs.assert_ready(install_path)


def download(target: Path, version: str = "latest") -> None:
    _assert_has_write_permissions(target.parent)

    if version == "latest":
        version = get_latest_version()

    credentials = config.staging_credentials()

    url = BRAINFRAME_DOCKER_COMPOSE_URL.format(
        subdomain="staging." if config.is_staging.value else "",
        version=version,
    )
    response = requests.get(
        url, auth=credentials, stream=True, timeout=HTTP_TIMEOUT
    )
    if response.status_code == 404:
        print_utils.fail_translate(
            "general.docker-compose-version-not-found", version=version
        )
    if not response.ok:
        print_utils.fail_translate(
            "general.error-downloading-docker-compose",
            status_code=response.status_code,
        )

    _replace_compose_file(target, response.text)

    if os_utils.is_root():
        # Fix the permissions of the docker-compose.yml so that the BrainFrame
        # group can edit it
        os_utils.give_brainframe_group_rw_access([target])


def _replace_compose_file(target: Path, contents: str) -> None:
    temporary_path = None
    try:
        with NamedTemporaryFile(
            "w",
            encoding="utf-8",
            prefix=".brainframe-compose-",
            dir=str(target.parent),
            delete=False,
        ) as temporary:
            temporary_path = Path(temporary.name)
            temporary.write(contents)
            temporary.flush()
            os.fsync(temporary.fileno())

        if target.exists():
            existing = target.stat()
            temporary_path.chmod(stat.S_IMODE(existing.st_mode))
            if temporary_path.stat().st_gid != existing.st_gid:
                os.chown(str(temporary_path), -1, existing.st_gid)
        os.replace(str(temporary_path), str(target))
    finally:
        if temporary_path is not None and temporary_path.exists():
            temporary_path.unlink()


def get_latest_version() -> str:
    """
    :return: The latest available version in the format "vX.Y.Z"
    """
    # Add the flags to authenticate with staging if the user wants to download
    # from there
    subdomain = "staging." if config.is_staging.value else ""
    credentials = config.staging_credentials()

    # Check what the latest version is
    url = BRAINFRAME_LATEST_TAG_URL.format(subdomain=subdomain)
    response = requests.get(url, auth=credentials, timeout=HTTP_TIMEOUT)
    if not response.ok:
        print_utils.fail_translate(
            "general.error-getting-latest-version",
            status_code=response.status_code,
        )
    latest_version = response.text.strip()
    try:
        Version(latest_version)
    except InvalidVersion:
        print_utils.fail_translate("general.invalid-latest-version")
    return latest_version


def check_existing_version(install_path: Path) -> str:
    compose_path = install_path / "docker-compose.yml"
    compose = yaml.load(compose_path.read_text(), Loader=yaml.SafeLoader)
    version = compose["services"]["core"]["image"].split(":")[-1]
    version = "v" + version
    return version


def assert_has_docker_permissions() -> None:
    """Fails if the user does not have permissions to interact with Docker"""
    if not (os_utils.is_root() or os_utils.currently_in_group("docker")):
        error_message = (
            i18n.t("general.docker-bad-permissions")
            + "\n"
            + _group_recommendation_message("docker")
        )

        print_utils.fail(error_message)


def _assert_has_write_permissions(path: Path) -> None:
    """Fails if the user does not have write access to the given path."""
    if os.access(path, os.W_OK):
        return

    error_message = i18n.t("general.file-bad-write-permissions", path=path)
    error_message += "\n"

    if path.stat().st_gid == os_utils.BRAINFRAME_GROUP_ID:
        error_message += " " + _group_recommendation_message("brainframe")
    else:
        error_message += " " + i18n.t(
            "general.unexpected-group-for-file", path=path, group="brainframe"
        )

    print_utils.fail(error_message)


def _group_recommendation_message(group: str) -> str:
    if os_utils.added_to_group(group):
        # The user is in the group, they just need to restart
        return i18n.t("general.restart-for-group-access", group=group)
    else:
        # The user is not in the group, so they need to either add
        # themselves or use sudo
        return i18n.t("general.retry-as-root-or-group", group=group)
