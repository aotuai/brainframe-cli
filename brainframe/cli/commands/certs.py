from argparse import ArgumentParser
from pathlib import Path

import i18n
from brainframe.cli import brainframe_compose
from brainframe.cli import certs
from brainframe.cli import config
from brainframe.cli import os_utils
from brainframe.cli import print_utils

from .utils import command
from .utils import subcommand_parse_args


@command("certs")
def certs_command():
    args = _parse_args()
    install_path = args.install_path or config.install_path.value
    brainframe_compose.assert_installed(install_path)

    if args.trust:
        if not os_utils.is_root():
            print_utils.fail_translate("general.user-not-root")
        certs.trust_on_this_computer(install_path)
        return

    if certs.ensure(install_path, force=args.force):
        # the containers that run keep the old certificate until they are started again
        brainframe_compose.recreate_https_services(install_path)
    if args.path:
        print(certs.certs_path(install_path) / certs.CA_CERT)
    else:
        print_utils.translate("certs.up-to-date", path=certs.certs_path(install_path))


def _parse_args():
    parser = ArgumentParser(
        description=i18n.t("certs.description"), usage=i18n.t("certs.usage")
    )
    parser.add_argument(
        "--install-path",
        type=Path,
        default=None,
        help=i18n.t("certs.install-path-help"),
    )
    parser.add_argument("--path", action="store_true", help=i18n.t("certs.path-help"))
    parser.add_argument("--trust", action="store_true", help=i18n.t("certs.trust-help"))
    parser.add_argument("--force", action="store_true", help=i18n.t("certs.force-help"))
    return subcommand_parse_args(parser)
