"""The TLS certificate of the BrainFrame web servers.

Every installation has its own certificate authority (CA), made the first time it is needed and kept in
<install_path>/certs, and a server certificate signed by it. The server certificate names the addresses of this
computer (its LAN IP addresses, localhost, and the names given in BRAINFRAME_CERT_NAMES), so that a browser that
trusts rootCA.crt shows no warning. The CA is never replaced (the browsers that trust it keep working); the server
certificate is made again when the addresses of the computer change or when it is about to expire.

docker-compose.yml mounts bf_server.crt and bf_server.key in the containers that serve https (and rootCA.crt in the
one that offers it for download), from the install path of the CLI. The containers that run already when the server
certificate is made again are started again (brainframe_compose.recreate_https_services), as they keep the file they
started with.
"""
import contextlib
import hashlib
import ipaddress
import os
import re
import shlex
import shutil
import subprocess
import tempfile
from datetime import timedelta
from pathlib import Path
from typing import Dict
from typing import Iterator
from typing import List
from typing import Optional

from . import config
from . import frozen_utils

from . import os_utils
from . import print_utils

CERTS_DIRECTORY = "certs"
CA_CERT = "rootCA.crt"
CA_KEY = "rootCA.key"
SERVER_CERT = "bf_server.crt"
SERVER_KEY = "bf_server.key"
# The names the server certificate was made for, to see when they change
SERVER_NAMES = "bf_server.names"
LOCK = ".lock"

CA_DAYS = 3650
SERVER_DAYS = 825
# A server certificate that expires within this time is made again
RENEW_BEFORE = timedelta(days=30)

# The names that are always in the certificate (brainframe.dev is the name of the older, shared certificate)
ALWAYS_NAMES = ["DNS:localhost", "DNS:brainframe.dev", "IP:127.0.0.1"]


def root_command(install_path: Path) -> str:
    """The command that makes the certificates of this installation as root. sudo does not pass the environment on (the
    BRAINFRAME_INSTALL_PATH of a custom install path would be lost), so the path of a custom installation is an argument."""
    default = config.install_path.default
    resolved = Path(install_path).resolve()
    if default is not None and resolved == Path(default).resolve():
        return "sudo brainframe certs"
    return "sudo brainframe certs --install-path {}".format(shlex.quote(str(resolved)))


# The variables of docker-compose.yml that turn the empty placeholder volumes of the certificate files into bind mounts of
# the files (each one to the file it names). The CA key is not among them: no container needs it.
COMPOSE_VARIABLES = {
    "BRAINFRAME_HTTPS_CERT": SERVER_CERT,
    "BRAINFRAME_HTTPS_KEY": SERVER_KEY,
    "BRAINFRAME_ROOT_CA": CA_CERT,
}


def compose_variables(install_path: Path) -> Dict[str, str]:
    """The variables for docker compose: the absolute path of each certificate file that exists (a relative path would be
    resolved from the compose file, not from here). Without a file there is no variable, and the compose file keeps its
    empty placeholder for it."""
    directory = certs_path(Path(install_path).resolve())
    return {name: str(directory / file) for name, file in COMPOSE_VARIABLES.items() if (directory / file).is_file()}


def certs_path(install_path: Path) -> Path:
    return install_path / CERTS_DIRECTORY


# The interfaces of containers and virtual machines: their addresses are not the ones the browsers use, and they come and
# go (a new docker network would make the certificate again for nothing)
_VIRTUAL_INTERFACES = re.compile(r"^(docker|br-|veth|virbr|cni|flannel|cali|kube|lxc|lxd|vmnet|vboxnet|podman)")


def _tool_environment() -> Dict[str, str]:
    """The environment for the tools of the system. A frozen (PyInstaller) program points LD_LIBRARY_PATH to its own
    libraries, which the openssl of the system must not load."""
    env = dict(os.environ)
    if frozen_utils.is_frozen():
        original = env.pop("LD_LIBRARY_PATH_ORIG", None)
        if original is None:
            env.pop("LD_LIBRARY_PATH", None)
        else:
            env["LD_LIBRARY_PATH"] = original
    return env


def _usable(word: str) -> Optional[str]:
    try:
        address = ipaddress.ip_address(word)
    except ValueError:
        return None
    if address.version == 4 and not (address.is_loopback or address.is_link_local):
        return str(address)
    return None


def parse_ip_addr(output: str) -> List[str]:
    """The IPv4 addresses of `ip -o -4 addr show` (one line per address: "2: eth0    inet 192.168.1.5/24 brd ..."),
    without the ones of virtual interfaces"""
    addresses = []
    for line in output.splitlines():
        fields = line.split()
        if len(fields) < 4 or fields[2] != "inet":
            continue
        interface = fields[1].split("@")[0]
        if _VIRTUAL_INTERFACES.match(interface):
            continue
        address = _usable(fields[3].split("/")[0])
        if address:
            addresses.append(address)
    return addresses


def _capture(command: List[str]) -> Optional[str]:
    try:
        return subprocess.run(
            command,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            universal_newlines=True,
            timeout=5,
            env=_tool_environment(),
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return None


def _lan_addresses() -> List[str]:
    """The IPv4 addresses of this computer (not loopback, link-local or of a virtual interface)"""
    output = _capture(["ip", "-o", "-4", "addr", "show"])
    if output:
        return parse_ip_addr(output)
    # (no ip command: the addresses of all interfaces)
    output = _capture(["hostname", "-I"]) or ""
    return [a for a in (_usable(word) for word in output.split()) if a]


def _env_file_value(install_path: Path, name: str) -> Optional[str]:
    env_path = install_path / ".env"
    if not env_path.is_file():
        return None
    value = None
    for line in env_path.read_text(encoding="utf-8", errors="replace").splitlines():
        match = re.match(r"\s*{}\s*=\s*(.*?)\s*$".format(re.escape(name)), line)
        if match:
            value = match.group(1).strip("'\"")
    return value or None


def _entry(name: str) -> str:
    try:
        ipaddress.ip_address(name)
        return "IP:" + name
    except ValueError:
        return "DNS:" + name


def subject_alt_names(install_path: Path) -> List[str]:
    """The addresses the server certificate must be valid for (sorted, without duplicates)"""
    names = list(ALWAYS_NAMES)
    names += ["IP:" + a for a in _lan_addresses()]
    host_ip = os.environ.get("DEFAULT_HOST_IP") or _env_file_value(install_path, "DEFAULT_HOST_IP")
    if host_ip:
        names.append(_entry(host_ip))
    extra = os.environ.get("BRAINFRAME_CERT_NAMES", "")
    names += [_entry(n.strip()) for n in extra.split(",") if n.strip()]
    return sorted(set(names))


def _openssl(arguments: List[str], **kwargs):
    if shutil.which("openssl") is None:
        print_utils.fail_translate("certs.openssl-missing")
    result = subprocess.run(
        ["openssl"] + arguments,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        universal_newlines=True,
        env=_tool_environment(),
        **kwargs,
    )
    if result.returncode != 0:
        print_utils.fail_translate("certs.openssl-failed", error=result.stderr.strip())
    return result


def _expires_soon(cert: Path) -> bool:
    """True when the certificate expires within RENEW_BEFORE (or cannot be read)"""
    result = subprocess.run(
        ["openssl", "x509", "-checkend", str(int(RENEW_BEFORE.total_seconds())), "-noout", "-in", str(cert)],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        env=_tool_environment(),
    )
    return result.returncode != 0


def _openssl_output(arguments: List[str]) -> Optional[str]:
    """The output of openssl, or None when it fails (an unreadable or broken file)"""
    try:
        result = subprocess.run(
            ["openssl"] + arguments,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            universal_newlines=True,
            env=_tool_environment(),
        )
    except OSError:
        return None
    return result.stdout if result.returncode == 0 and result.stdout.strip() else None


def _key_matches(cert: Path, key: Path) -> bool:
    """True when the private key is the one of the certificate. Making a certificate puts two files in place, one after the
    other: a process that stopped between the two leaves a key and a certificate that do not belong together."""
    from_cert = _openssl_output(["x509", "-in", str(cert), "-noout", "-pubkey"])
    from_key = _openssl_output(["pkey", "-in", str(key), "-pubout"])
    return from_cert is not None and from_cert == from_key


def _signed_by(cert: Path, ca: Path) -> bool:
    return _openssl_output(["verify", "-CAfile", str(ca), str(cert)]) is not None


def _write_private(path: Path, data: bytes) -> None:
    descriptor = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o660)
    with os.fdopen(descriptor, "wb") as file:
        file.write(data)


def _share_with_group(paths: List[Path]) -> None:
    """The files belong to the brainframe group, like the rest of the installation (the group may not exist yet)"""
    try:
        import grp

        gid = grp.getgrnam("brainframe").gr_gid
    except (ImportError, KeyError):
        return
    for path in paths:
        try:
            os.chown(str(path), -1, gid)
        except OSError:
            pass
        try:
            if path.is_dir():
                path.chmod(0o775)
            else:
                # (the private keys are not readable by others; the public files are)
                private = path.suffix in (".key", ".names") or path.name == LOCK
                path.chmod(0o660 if private else 0o664)
        except OSError:
            pass  # (a file of another user: it was shared by whoever made it)


def _common_name(prefix: str) -> str:
    host = re.sub(r"[^A-Za-z0-9.-]", "-", os.uname().nodename)[:40]
    return "{} ({})".format(prefix, host)


def _make_ca(directory: Path) -> None:
    key = _openssl(["genrsa", "4096"]).stdout.encode()
    _write_private(directory / CA_KEY, key)
    # (a configuration file, not -addext: that needs OpenSSL 1.1.1, and Ubuntu 18.04 started with 1.1.0)
    with tempfile.TemporaryDirectory(dir=str(directory)) as work:
        config = Path(work) / "ca.cnf"
        config.write_text(
            "[req]\n"
            "distinguished_name=dn\n"
            "prompt=no\n"
            "x509_extensions=v3_ca\n"
            "[dn]\n"
            "O=BrainFrame\n"
            "OU=Root CA\n"
            "CN={}\n"
            "[v3_ca]\n"
            "basicConstraints=critical,CA:TRUE\n"
            "keyUsage=critical,keyCertSign,cRLSign\n"
            "subjectKeyIdentifier=hash\n".format(_common_name("BrainFrame Root CA"))
        )
        _openssl(
            [
                "req", "-x509", "-new", "-sha256", "-days", str(CA_DAYS),
                "-key", str(directory / CA_KEY), "-config", str(config),
                "-out", str(directory / CA_CERT),
            ]
        )


def _make_server_cert(directory: Path, names: List[str]) -> None:
    with tempfile.TemporaryDirectory(dir=str(directory)) as work:
        work_path = Path(work)
        key = _openssl(["genrsa", "2048"]).stdout.encode()
        _write_private(work_path / "server.key", key)
        (work_path / "server.cnf").write_text(
            "[req]\ndistinguished_name=dn\nprompt=no\n[dn]\nO=BrainFrame\nOU=End Entity Certificate\nCN=BrainFrame Server\n"
        )
        _openssl(
            [
                "req", "-new", "-sha256", "-key", str(work_path / "server.key"),
                "-config", str(work_path / "server.cnf"), "-out", str(work_path / "server.csr"),
            ]
        )
        (work_path / "server.ext").write_text(
            "basicConstraints=CA:FALSE\n"
            "subjectKeyIdentifier=hash\n"
            "authorityKeyIdentifier=keyid\n"
            "keyUsage=critical,digitalSignature,keyEncipherment\n"
            "extendedKeyUsage=serverAuth\n"
            "subjectAltName={}\n".format(",".join(names))
        )
        _openssl(
            [
                "x509", "-req", "-sha256", "-days", str(SERVER_DAYS),
                "-in", str(work_path / "server.csr"),
                "-CA", str(directory / CA_CERT), "-CAkey", str(directory / CA_KEY), "-CAcreateserial",
                "-extfile", str(work_path / "server.ext"),
                "-out", str(work_path / "server.crt"),
            ]
        )
        # The key and the certificate are put in place together, the certificate last
        os.replace(str(work_path / "server.key"), str(directory / SERVER_KEY))
        os.replace(str(work_path / "server.crt"), str(directory / SERVER_CERT))
    (directory / SERVER_NAMES).write_text("\n".join(names) + "\n")
    # (the serial file of the CA is not needed again: every certificate gets a random one)
    serial = directory / "rootCA.srl"
    if serial.exists():
        serial.unlink()


@contextlib.contextmanager
def _locked(directory: Path) -> Iterator[None]:
    """One process at a time makes the files (two first-time `up` commands would write the same files)"""
    try:
        import fcntl
    except ImportError:  # (not Linux: there is nothing to lock with)
        yield
        return
    path = directory / LOCK
    descriptor = os.open(str(path), os.O_RDWR | os.O_CREAT, 0o660)
    try:
        # (shared at once, not when the work is done: a failure or an interruption must not leave the lock to its first user)
        _share_with_group([directory, path])
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        yield
    finally:
        os.close(descriptor)  # (also gives the lock back)


def _remove_stray_directories(directory: Path) -> None:
    """A file that docker compose started without (a bind mount of a file that does not exist) became an empty
    directory, owned by root: take it away, so that the file can be made"""
    for name in (CA_CERT, SERVER_CERT, SERVER_KEY):
        path = directory / name
        if path.is_dir() and not path.is_symlink():
            try:
                path.rmdir()
            except OSError:
                print_utils.fail_translate("certs.not-a-file", path=path)


def required_files(install_path: Path) -> List[Path]:
    """The files that docker-compose.yml mounts"""
    directory = certs_path(install_path)
    return [directory / name for name in (CA_CERT, SERVER_CERT, SERVER_KEY)]


def missing_files(install_path: Path) -> List[Path]:
    return [path for path in required_files(install_path) if not path.is_file()]


def ensure(install_path: Path, force: bool = False) -> bool:
    """Makes the CA and the server certificate of this installation when they are missing or out of date.

    An existing CA is never replaced: when its two files do not belong together, this stops with the way to recover.

    :param force: make the server certificate again, even if it is current
    :return: True if the server certificate was made (a container that runs with the old one has to be started again)
    """
    directory = certs_path(install_path)
    try:
        directory.mkdir(parents=True, exist_ok=True)
        with _locked(directory):
            try:
                # (everything is checked inside the lock: the process that waited finds the files of the one that made them)
                _remove_stray_directories(directory)
                return _ensure_locked(directory, install_path, force)
            finally:
                # also when it failed half way: what was made belongs to the group, so that another user can go on
                _share_with_group([directory] + [p for p in directory.iterdir() if p.is_file()])
    except PermissionError:
        # An older brainframe CLI started the server first: docker made the directory (and the mount points in it) as
        # root. Only root can take them over; after that the users of the group can go on.
        print_utils.fail_translate("certs.needs-root", path=directory, command=root_command(install_path))


def _ensure_locked(directory: Path, install_path: Path, force: bool) -> bool:
    ca_cert_exists = (directory / CA_CERT).is_file()
    ca_key_exists = (directory / CA_KEY).is_file()
    if ca_cert_exists != ca_key_exists or (
        ca_cert_exists and not _key_matches(directory / CA_CERT, directory / CA_KEY)
    ):
        # The CA may be trusted by the browsers of other computers already: a new one would make them reject the server
        # certificate. It is never replaced without the decision of the user.
        print_utils.fail_translate("certs.ca-inconsistent", path=directory, cert_file=CA_CERT, key_file=CA_KEY)
    new_ca = not ca_cert_exists
    names = subject_alt_names(install_path)
    names_file = directory / SERVER_NAMES
    current = (
        not new_ca
        and not force
        and (directory / SERVER_CERT).is_file()
        and (directory / SERVER_KEY).is_file()
        and names_file.is_file()
        and names_file.read_text().split() == names
        and not _expires_soon(directory / SERVER_CERT)
        # (an interrupted renewal leaves a key that is not the one of the certificate)
        and _key_matches(directory / SERVER_CERT, directory / SERVER_KEY)
        and _signed_by(directory / SERVER_CERT, directory / CA_CERT)
    )
    if current:
        return False

    if new_ca:
        print_utils.translate("certs.making-ca", path=directory)
        _make_ca(directory)
    print_utils.translate("certs.making-server-cert", names=", ".join(names))
    _make_server_cert(directory, names)
    if new_ca:
        print_utils.translate(
            "certs.trust-hint", path=directory / CA_CERT, command=root_command(install_path) + " --trust"
        )
    return True


def assert_ready(install_path: Path) -> None:
    """Makes the files when needed and fails when one is still missing. This is called before the server is stopped (by
    update --restart), so that a failure leaves the server running."""
    ensure(install_path)
    missing = missing_files(install_path)
    if missing:
        print_utils.fail_translate("certs.files-missing", files=", ".join(str(p) for p in missing))


# Where update-ca-certificates reads the certificates added by hand
SYSTEM_CA_DIRECTORY = Path("/usr/local/share/ca-certificates")


def installation_id(install_path: Path) -> str:
    """A short name of this installation (of its install path), so that the CAs of several installations on one computer
    are trusted side by side"""
    return hashlib.sha256(str(Path(install_path).resolve()).encode()).hexdigest()[:10]


# Where Firefox keeps its profiles: a normal install, the snap of Ubuntu and the flatpak
FIREFOX_PROFILE_DIRECTORIES = (
    Path(".mozilla/firefox"),
    Path("snap/firefox/common/.mozilla/firefox"),
    Path(".var/app/org.mozilla.firefox/.mozilla/firefox"),
)


def browser_databases(home: Path) -> List[Path]:
    """The certificate databases of the browsers of a user: the one of Chrome, Chromium and Edge, and one for each
    Firefox profile."""
    databases = []
    nssdb = home / ".pki" / "nssdb"
    if nssdb.is_dir():
        databases.append(nssdb)
    for directory in FIREFOX_PROFILE_DIRECTORIES:
        databases += sorted(p.parent for p in (home / directory).glob("*/cert9.db"))
    return databases


def trust_on_this_computer(install_path: Path) -> None:
    """Adds the CA to the trust store of this computer (and to Chrome's, when the user has one), so that the browsers of
    this computer show no warning."""
    ca = certs_path(install_path) / CA_CERT
    if not ca.is_file():
        ensure(install_path)
    if shutil.which("update-ca-certificates") is None:
        print_utils.fail_translate("certs.no-update-ca-certificates")
    identifier = installation_id(install_path)
    target = SYSTEM_CA_DIRECTORY / "brainframe-root-ca-{}.crt".format(identifier)
    shutil.copyfile(str(ca), str(target))
    os_utils.run(["update-ca-certificates"])
    # Chrome, Chromium and Edge (on Linux) share a database in the home of the user, and Firefox has one in each profile
    user = os.environ.get("SUDO_USER")
    home = Path("~{}".format(user) if user else "~").expanduser()
    databases = browser_databases(home)
    nickname = "BrainFrame Root CA {}".format(identifier)
    if shutil.which("certutil") is not None and databases:
        for database in databases:
            # (an entry with this name is replaced: the same installation trusted again)
            os_utils.run(["certutil", "-d", "sql:{}".format(database), "-D", "-n", nickname], exit_on_failure=False)
            os_utils.run(["certutil", "-d", "sql:{}".format(database), "-A", "-t", "C,,", "-n", nickname, "-i", str(ca)])
    else:
        print_utils.warning_translate("certs.no-browser-database")
