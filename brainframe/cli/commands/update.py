from argparse import ArgumentParser

import i18n
from brainframe.cli import brainframe_compose
from brainframe.cli import config
from brainframe.cli import print_utils

from .utils import command
from .utils import parse_version
from .utils import subcommand_parse_args


@command("update")
def update():
    args = _parse_args()

    install_path = config.install_path.value

    brainframe_compose.assert_installed(install_path)

    if args.version == "latest":
        requested_version_str = brainframe_compose.get_latest_version()
    else:
        requested_version_str = args.version

    existing_version_str = brainframe_compose.check_existing_version(
        install_path
    )

    existing_version = parse_version(existing_version_str)
    requested_version = parse_version(requested_version_str)

    force = args.force
    if (
        not force
        and not args.noninteractive
        and existing_version > requested_version
    ):
        force = print_utils.ask_yes_no(
            "update.ask-force-downgrade",
            existing_version=existing_version_str,
            requested_version=requested_version_str,
        )

    if not force:
        # Fail if the requested version is not an upgrade
        if existing_version == requested_version:
            print_utils.fail_translate(
                "update.version-already-installed",
                existing_version=existing_version_str,
                requested_version=requested_version_str,
            )
        elif existing_version > requested_version:
            print_utils.fail_translate(
                "update.downgrade-not-allowed",
                existing_version=existing_version_str,
                requested_version=requested_version_str,
            )

    print_utils.translate(
        "update.upgrade-version",
        existing_version=existing_version_str,
        requested_version=requested_version_str,
    )

    print_utils.translate("general.downloading-docker-compose")
    docker_compose_path = install_path / "docker-compose.yml"
    previous_compose = docker_compose_path.read_text(encoding="utf-8")
    brainframe_compose.download(
        docker_compose_path, version=requested_version_str
    )

    try:
        brainframe_compose.run(install_path, ["pull"])
    except BaseException:
        brainframe_compose._replace_compose_file(
            docker_compose_path, previous_compose
        )
        raise

    if args.noninteractive:
        restart = args.restart
    else:
        restart = print_utils.ask_yes_no("update.ask-restart")
    if restart:
        # The new docker-compose.yml mounts the https certificates of the installation. They are made (or found) before
        # the server is stopped: if that fails, the server keeps running (with the previous compose file).
        try:
            brainframe_compose.assert_certs_ready(install_path)
        except BaseException:
            brainframe_compose._replace_compose_file(
                docker_compose_path, previous_compose
            )
            raise
        brainframe_compose.run(install_path, ["down"])
        brainframe_compose.run(install_path, ["up", "-d"])

    print()
    print_utils.translate("update.complete", color=print_utils.Color.GREEN)


def _parse_args():
    parser = ArgumentParser(
        description=i18n.t("update.description"), usage=i18n.t("update.usage")
    )

    parser.add_argument(
        "--noninteractive",
        action="store_true",
        help=i18n.t("general.noninteractive-help"),
    )

    parser.add_argument(
        "--version",
        type=str,
        default="latest",
        help=i18n.t("update.version-help"),
    )

    parser.add_argument(
        "--restart", action="store_true", help=i18n.t("update.restart-help")
    )

    parser.add_argument(
        "-f",
        "--force",
        action="store_true",
        help=i18n.t("update.force-help"),
    )

    return subcommand_parse_args(parser)
