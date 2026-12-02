import importlib
import json
import os
import shutil
import subprocess
import sys
import threading
from pathlib import Path
from unittest import mock

import pytest
from brainframe.cli import certs
from brainframe.cli.commands.utils import by_name

pytestmark = pytest.mark.skipif(
    shutil.which("openssl") is None, reason="openssl is needed"
)


def _names(cert):
    out = subprocess.check_output(
        ["openssl", "x509", "-in", str(cert), "-noout", "-ext", "subjectAltName"],
        universal_newlines=True,
    )
    return out


@pytest.fixture
def lan():
    with mock.patch.object(certs, "_lan_addresses", return_value=["192.168.1.200"]):
        yield


def test_makes_ca_and_server_certificate(tmp_path, lan):
    assert certs.ensure(tmp_path) is True
    directory = certs.certs_path(tmp_path)
    for name in (certs.CA_CERT, certs.CA_KEY, certs.SERVER_CERT, certs.SERVER_KEY):
        assert (directory / name).is_file()
    assert "IP Address:192.168.1.200" in _names(directory / certs.SERVER_CERT)
    # signed by the CA of the installation
    subprocess.check_call(
        ["openssl", "verify", "-CAfile", str(directory / certs.CA_CERT), str(directory / certs.SERVER_CERT)],
        stdout=subprocess.DEVNULL,
    )
    assert (directory / certs.CA_KEY).stat().st_mode & 0o007 == 0  # (no access for others)


def test_current_certificate_is_kept(tmp_path, lan):
    certs.ensure(tmp_path)
    before = (certs.certs_path(tmp_path) / certs.SERVER_CERT).read_bytes()
    assert certs.ensure(tmp_path) is False
    assert (certs.certs_path(tmp_path) / certs.SERVER_CERT).read_bytes() == before


def test_new_address_makes_the_server_certificate_again_but_keeps_the_ca(tmp_path):
    directory = certs.certs_path(tmp_path)
    with mock.patch.object(certs, "_lan_addresses", return_value=["192.168.1.200"]):
        certs.ensure(tmp_path)
    ca = (directory / certs.CA_CERT).read_bytes()
    with mock.patch.object(certs, "_lan_addresses", return_value=["10.0.0.7"]):
        assert certs.ensure(tmp_path) is True
    assert (directory / certs.CA_CERT).read_bytes() == ca
    assert "IP Address:10.0.0.7" in _names(directory / certs.SERVER_CERT)


def test_default_host_ip_of_the_env_file_and_extra_names(tmp_path, monkeypatch):
    (tmp_path / ".env").write_text("OTHER=1\nDEFAULT_HOST_IP=192.168.5.5\n")
    monkeypatch.setenv("BRAINFRAME_CERT_NAMES", "bf.example.com, 10.1.1.1")
    monkeypatch.delenv("DEFAULT_HOST_IP", raising=False)
    with mock.patch.object(certs, "_lan_addresses", return_value=[]):
        names = certs.subject_alt_names(tmp_path)
    assert "IP:192.168.5.5" in names
    assert "DNS:bf.example.com" in names
    assert "IP:10.1.1.1" in names
    assert "IP:127.0.0.1" in names


def test_force_makes_the_server_certificate_again(tmp_path, lan):
    certs.ensure(tmp_path)
    assert certs.ensure(tmp_path, force=True) is True


# --- docker compose ----------------------------------------------------------------------------------------------


def _compose(install_path, commands, *, ensure=False):
    """Runs brainframe_compose.run with everything outside mocked; returns what was run (command, env)"""
    from brainframe.cli import brainframe_compose

    calls = []
    with mock.patch.object(brainframe_compose, "assert_has_docker_permissions"), mock.patch.object(
        brainframe_compose, "get_docker_compose_command", return_value=(["docker", "compose"], b"")
    ), mock.patch.object(brainframe_compose.certs, "ensure", return_value=ensure) as made, mock.patch.object(
        brainframe_compose,
        "recreate_https_services",
        side_effect=lambda p, only_stale=False: calls.append(("recreate", only_stale)),
    ), mock.patch.object(
        brainframe_compose.os_utils, "run", side_effect=lambda c, **kw: calls.append(("run", c, kw.get("env")))
    ):
        brainframe_compose.run(install_path, commands)
    return calls, made


def test_up_makes_the_certificates_first_and_only_for_up(tmp_path):
    calls, made = _compose(tmp_path, ["up", "-d"])
    made.assert_called_once_with(tmp_path)
    assert [c[0] for c in calls] == ["recreate", "run"]  # (the certificates, the services that need it, then up)
    calls, made = _compose(tmp_path, ["ps"])
    made.assert_not_called()
    assert [c[0] for c in calls] == ["run"]


def test_compose_uses_the_install_path_that_is_in_use(tmp_path, monkeypatch):
    """A custom install path (not the default one) is the one docker-compose.yml mounts the certificates from"""
    monkeypatch.setenv("BRAINFRAME_INSTALL_PATH", "/somewhere/else")
    custom = tmp_path / "custom"
    calls, _ = _compose(custom, ["up", "-d"])
    assert calls[-1][2]["BRAINFRAME_INSTALL_PATH"] == str(custom)
    calls, _ = _compose(custom, ["ps"])  # (every command, not only up)
    assert calls[-1][2]["BRAINFRAME_INSTALL_PATH"] == str(custom)


def test_new_certificate_starts_all_running_https_services_again_before_up(tmp_path):
    calls, _ = _compose(tmp_path, ["up", "-d"], ensure=True)
    assert calls[:2] == [("recreate", False), calls[1]] and calls[1][0] == "run"


def test_unchanged_certificate_only_starts_the_services_that_do_not_use_it_again(tmp_path):
    """Started by an older CLI (placeholder volumes), the files made later: ensure() has nothing to renew"""
    calls, _ = _compose(tmp_path, ["up", "-d"], ensure=False)
    assert calls[0] == ("recreate", True)


def _recreate(tmp_path, running, uses, only_stale):
    from brainframe.cli import brainframe_compose

    ran = []
    with mock.patch.object(brainframe_compose, "assert_has_docker_permissions"), mock.patch.object(
        brainframe_compose, "get_docker_compose_command", return_value=(["docker", "compose"], b"")
    ), mock.patch.object(brainframe_compose, "_running_containers", return_value=running), mock.patch.object(
        brainframe_compose, "_uses_installation_certificates", side_effect=lambda cid, p: uses[cid]
    ), mock.patch.object(brainframe_compose.os_utils, "run", side_effect=lambda c, **kw: ran.append(c)):
        brainframe_compose.recreate_https_services(tmp_path, only_stale=only_stale)
    return [c[c.index("rm") if "rm" in c else c.index("up"):] for c in ran]


def test_services_are_removed_and_started_not_recreated(tmp_path):
    """docker-compose v1 cannot recreate a container with a newer docker engine (KeyError: 'ContainerConfig')"""
    ran = _recreate(tmp_path, {"devices": "d1"}, {"d1": True}, only_stale=False)
    assert ran == [["rm", "-s", "-f", "devices"], ["up", "-d", "--no-deps", "devices"]]
    assert all("--force-recreate" not in c for c in ran)


def test_only_stale_services_are_started_again(tmp_path):
    running, uses = {"http-proxy": "p1", "devices": "d1"}, {"p1": False, "d1": True}
    assert _recreate(tmp_path, running, uses, only_stale=True) == [
        ["rm", "-s", "-f", "http-proxy"],
        ["up", "-d", "--no-deps", "http-proxy"],
    ]
    # (everything that runs when the certificate is new)
    assert _recreate(tmp_path, running, uses, only_stale=False)[0] == ["rm", "-s", "-f", "http-proxy", "devices"]


def test_nothing_runs_nothing_is_started(tmp_path):
    """A stopped server is not started by this"""
    assert _recreate(tmp_path, {}, {}, only_stale=False) == []
    assert _recreate(tmp_path, {"devices": "d1"}, {"d1": True}, only_stale=True) == []


def test_container_with_the_files_of_the_installation_is_not_stale(tmp_path, lan):
    from brainframe.cli import brainframe_compose

    certs.ensure(tmp_path)
    wanted = certs.compose_variables(tmp_path)

    def inspect(mounts):
        return mock.patch.object(brainframe_compose, "_docker", return_value=json.dumps(mounts))

    placeholders = [
        {"Type": "volume", "Destination": "/certs/bf_server.crt", "Source": "/var/lib/docker/volumes/a/_data"},
        {"Type": "volume", "Destination": "/certs/bf_server.key", "Source": "/var/lib/docker/volumes/b/_data"},
    ]
    files = [
        {"Type": "bind", "Destination": "/certs/bf_server.crt", "Source": wanted["BRAINFRAME_HTTPS_CERT"]},
        {"Type": "bind", "Destination": "/certs/bf_server.key", "Source": wanted["BRAINFRAME_HTTPS_KEY"]},
    ]
    with inspect(placeholders):
        assert brainframe_compose._uses_installation_certificates("c", tmp_path) is False
    with inspect(files):
        assert brainframe_compose._uses_installation_certificates("c", tmp_path) is True
    with inspect(files[:1]):  # (only the certificate)
        assert brainframe_compose._uses_installation_certificates("c", tmp_path) is False
    with inspect([dict(files[0], Source="/another/place.crt"), files[1]]):  # (the files of another installation)
        assert brainframe_compose._uses_installation_certificates("c", tmp_path) is False


def test_compose_variables_point_to_the_files_that_exist_only(tmp_path, lan, monkeypatch):
    monkeypatch.setenv("BRAINFRAME_HTTPS_CERT", "/from/the/user")  # (not passed on: only this installation's files)
    from brainframe.cli import brainframe_compose

    assert certs.compose_variables(tmp_path) == {}  # (the compose file keeps its placeholders)
    assert "BRAINFRAME_HTTPS_CERT" not in brainframe_compose.compose_environment(tmp_path)
    certs.ensure(tmp_path)
    variables = certs.compose_variables(tmp_path)
    directory = tmp_path.resolve() / "certs"
    assert variables == {
        "BRAINFRAME_HTTPS_CERT": str(directory / "bf_server.crt"),
        "BRAINFRAME_HTTPS_KEY": str(directory / "bf_server.key"),
        "BRAINFRAME_ROOT_CA": str(directory / "rootCA.crt"),
    }
    assert "rootCA.key" not in " ".join(variables.values())  # (no container gets the CA key)
    assert brainframe_compose.compose_environment(tmp_path)["BRAINFRAME_HTTPS_KEY"] == variables["BRAINFRAME_HTTPS_KEY"]


def test_certs_force_starts_the_services_again():
    import importlib

    certs_cmd = importlib.import_module("brainframe.cli.commands.certs")
    with mock.patch.object(sys, "argv", ["brainframe", "certs", "--force"]), mock.patch.object(
        certs_cmd, "config"
    ), mock.patch.object(certs_cmd, "brainframe_compose", mock.MagicMock(unsafe=True)) as compose, mock.patch.object(
        certs_cmd.certs, "ensure", return_value=True
    ) as made:
        by_name["certs"]()
    assert made.call_args.kwargs == {"force": True}
    compose.recreate_https_services.assert_called_once()


# --- update --restart --------------------------------------------------------------------------------------------


def _update(tmp_path, ready=None):
    import importlib

    update_mod = importlib.import_module("brainframe.cli.commands.update")
    compose_file = tmp_path / "docker-compose.yml"
    compose_file.write_text("previous")

    def download(path, version):
        path.write_text("new")

    calls = []

    def check(path):
        calls.append("certs")  # (to see that it happens before the server is stopped)
        if ready is not None:
            ready(path)

    with mock.patch.object(sys, "argv", ["brainframe", "update", "--restart"]), mock.patch.object(
        update_mod.config.install_path, "value", tmp_path
    ), mock.patch.object(update_mod.brainframe_compose, "assert_installed"), mock.patch.object(
        update_mod.brainframe_compose, "check_existing_version", return_value="v1.0.0"
    ), mock.patch.object(update_mod.brainframe_compose, "get_latest_version", return_value="v2.0.0"), mock.patch.object(
        update_mod.brainframe_compose, "download", side_effect=download
    ), mock.patch.object(
        update_mod.brainframe_compose, "assert_certs_ready", side_effect=check
    ), mock.patch.object(
        update_mod.brainframe_compose, "run", side_effect=lambda p, c: calls.append(c[0])
    ):
        try:
            by_name["update"]()
            failed = False
        except SystemExit:
            failed = True
    return calls, failed, compose_file.read_text()


def test_update_checks_the_certificates_before_stopping_the_server(tmp_path):
    calls, failed, _ = _update(tmp_path)
    assert not failed and calls == ["pull", "certs", "down", "up"]


def test_failed_certificate_check_keeps_the_server_running_and_the_previous_compose_file(tmp_path):
    def broken(path):
        raise SystemExit(1)

    calls, failed, compose_text = _update(tmp_path, ready=broken)
    assert failed
    assert calls == ["pull", "certs"]  # no down: the server is still running
    assert compose_text == "previous"


# --- files ------------------------------------------------------------------------------------------------------------


def test_missing_file_after_making_the_certificates_fails(tmp_path):
    with mock.patch.object(certs, "ensure"), pytest.raises(SystemExit):
        certs.assert_ready(tmp_path)  # (nothing was made)


def test_ready_when_the_files_exist(tmp_path, lan):
    certs.assert_ready(tmp_path)
    assert certs.missing_files(tmp_path) == []


def test_empty_directory_made_by_docker_for_a_missing_file_is_replaced(tmp_path, lan):
    directory = certs.certs_path(tmp_path)
    (directory / certs.SERVER_CERT).mkdir(parents=True)
    certs.ensure(tmp_path)
    assert (directory / certs.SERVER_CERT).is_file()


# --- concurrent commands -------------------------------------------------------------------------------------------


def test_two_first_time_commands_make_the_files_once(tmp_path, lan):
    made = []
    real = certs._make_ca

    def counting(directory):
        made.append(1)
        real(directory)

    results = []
    with mock.patch.object(certs, "_make_ca", side_effect=counting):
        threads = [threading.Thread(target=lambda: results.append(certs.ensure(tmp_path))) for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
    assert len(made) == 1
    assert sorted(results) == [False, False, False, True]  # (one made them; the others found them)
    directory = certs.certs_path(tmp_path)
    subprocess.check_call(
        ["openssl", "verify", "-CAfile", str(directory / certs.CA_CERT), str(directory / certs.SERVER_CERT)],
        stdout=subprocess.DEVNULL,
    )


# --- addresses ------------------------------------------------------------------------------------------------------

IP_ADDR = """\
1: lo    inet 127.0.0.1/8 scope host lo\\       valid_lft forever preferred_lft forever
2: enp3s0    inet 192.168.1.227/24 brd 192.168.1.255 scope global dynamic enp3s0\\       valid_lft 80000sec
3: docker0    inet 172.17.0.1/16 brd 172.17.255.255 scope global docker0\\       valid_lft forever
4: br-4f2a9c1d1e2b    inet 172.18.0.1/16 brd 172.18.255.255 scope global br-4f2a9c1d1e2b\\       valid_lft forever
5: virbr0    inet 192.168.122.1/24 brd 192.168.122.255 scope global virbr0\\       valid_lft forever
6: tailscale0    inet 100.125.31.59/32 scope global tailscale0\\       valid_lft forever
7: veth12ab@if2    inet 169.254.3.4/16 scope link veth12ab
"""


def test_docker_and_virtual_interfaces_are_not_in_the_certificate():
    assert certs.parse_ip_addr(IP_ADDR) == ["192.168.1.227", "100.125.31.59"]


def test_a_new_docker_network_does_not_make_the_certificate_again(tmp_path):
    before = IP_ADDR
    after = IP_ADDR + "8: br-aaaaaaaaaaaa    inet 172.19.0.1/16 brd 172.19.255.255 scope global br-aaaaaaaaaaaa\\ x\n"
    with mock.patch.object(certs, "_capture", return_value=before):
        assert certs.ensure(tmp_path) is True
    with mock.patch.object(certs, "_capture", return_value=after):
        assert certs.ensure(tmp_path) is False


def test_falls_back_to_hostname_when_there_is_no_ip_command():
    answers = {"ip": None, "hostname": "192.168.1.5 172.17.0.1 fe80::1\n"}
    with mock.patch.object(certs, "_capture", side_effect=lambda c: answers[c[0]]):
        assert certs._lan_addresses() == ["192.168.1.5", "172.17.0.1"]


# --- openssl ----------------------------------------------------------------------------------------------------------


def test_no_option_that_needs_openssl_1_1_1(tmp_path, lan):
    """-addext of `openssl req` came with OpenSSL 1.1.1 (Ubuntu 18.04 started with 1.1.0): the extensions are in files"""
    seen = []
    real = certs._openssl

    def spy(arguments, **kwargs):
        seen.append(arguments)
        return real(arguments, **kwargs)

    with mock.patch.object(certs, "_openssl", side_effect=spy):
        certs.ensure(tmp_path)
    assert seen and all("-addext" not in a for a in seen)
    ca = certs.certs_path(tmp_path) / certs.CA_CERT
    text = subprocess.check_output(["openssl", "x509", "-in", str(ca), "-noout", "-text"], universal_newlines=True)
    assert "CA:TRUE" in text and "Certificate Sign" in text


def test_the_frozen_program_does_not_hand_its_libraries_to_openssl():
    env = {"PATH": "/usr/bin", "LD_LIBRARY_PATH": "/tmp/_MEIxyz", "LD_LIBRARY_PATH_ORIG": "/opt/lib"}
    with mock.patch.dict("os.environ", env, clear=True), mock.patch.object(certs.frozen_utils, "is_frozen", return_value=True):
        assert certs._tool_environment()["LD_LIBRARY_PATH"] == "/opt/lib"
    env.pop("LD_LIBRARY_PATH_ORIG")
    with mock.patch.dict("os.environ", env, clear=True), mock.patch.object(certs.frozen_utils, "is_frozen", return_value=True):
        assert "LD_LIBRARY_PATH" not in certs._tool_environment()
    with mock.patch.dict("os.environ", env, clear=True), mock.patch.object(certs.frozen_utils, "is_frozen", return_value=False):
        assert certs._tool_environment()["LD_LIBRARY_PATH"] == "/tmp/_MEIxyz"


# --- an interrupted renewal ---------------------------------------------------------------------------------------


def test_key_that_is_not_the_one_of_the_certificate_is_not_current(tmp_path, lan):
    certs.ensure(tmp_path)
    directory = certs.certs_path(tmp_path)
    other = subprocess.check_output(["openssl", "genrsa", "2048"], stderr=subprocess.DEVNULL)
    (directory / certs.SERVER_KEY).write_bytes(other)
    assert not certs._key_matches(directory / certs.SERVER_CERT, directory / certs.SERVER_KEY)
    assert certs.ensure(tmp_path) is True  # (made again, not reused)
    assert certs._key_matches(directory / certs.SERVER_CERT, directory / certs.SERVER_KEY)


def test_renewal_that_stops_between_the_key_and_the_certificate_is_repaired(tmp_path):
    directory = certs.certs_path(tmp_path)
    with mock.patch.object(certs, "_lan_addresses", return_value=["192.168.1.200"]):
        certs.ensure(tmp_path)
    old_cert = (directory / certs.SERVER_CERT).read_bytes()

    real_replace = certs.os.replace

    def stops_before_the_certificate(source, target):
        if str(target).endswith(certs.SERVER_CERT):
            raise KeyboardInterrupt  # (the process is stopped after the key was put in place)
        return real_replace(source, target)

    with mock.patch.object(certs, "_lan_addresses", return_value=["10.9.9.9"]), mock.patch.object(
        certs.os, "replace", side_effect=stops_before_the_certificate
    ):
        with pytest.raises(KeyboardInterrupt):
            certs.ensure(tmp_path)
    # the state that was reproduced: the new key with the old certificate
    assert (directory / certs.SERVER_CERT).read_bytes() == old_cert
    assert not certs._key_matches(directory / certs.SERVER_CERT, directory / certs.SERVER_KEY)

    # even for the addresses of the old certificate (its names file is still current), the pair is not reused
    with mock.patch.object(certs, "_lan_addresses", return_value=["192.168.1.200"]):
        assert certs.ensure(tmp_path) is True
    assert certs._key_matches(directory / certs.SERVER_CERT, directory / certs.SERVER_KEY)
    subprocess.check_call(
        ["openssl", "verify", "-CAfile", str(directory / certs.CA_CERT), str(directory / certs.SERVER_CERT)],
        stdout=subprocess.DEVNULL,
    )


# --- a relative install path ------------------------------------------------------------------------------------------


def test_compose_gets_an_absolute_install_path(tmp_path, monkeypatch):
    from brainframe.cli import brainframe_compose

    monkeypatch.chdir(tmp_path)
    env = brainframe_compose.compose_environment(Path("custom/bf"))
    assert env["BRAINFRAME_INSTALL_PATH"] == str((tmp_path / "custom" / "bf").resolve())


@pytest.mark.skipif(shutil.which("docker") is None, reason="docker compose is needed")
def test_compose_mounts_the_certificates_of_a_relative_install_path(tmp_path, monkeypatch):
    """Compose resolves a relative bind source from the directory of the compose file, not from the working directory"""
    from brainframe.cli import brainframe_compose

    install = tmp_path / "custom"
    install.mkdir()
    (install / "docker-compose.yml").write_text(
        """services:
  web:
    image: x
    volumes:
      - type: bind
        source: "${BRAINFRAME_INSTALL_PATH:-.}/certs/bf_server.crt"
        target: /confs/bf_server.crt
"""
    )
    monkeypatch.chdir(tmp_path)
    env = brainframe_compose.compose_environment(Path("custom"))
    out = subprocess.check_output(
        ["docker", "compose", "--file", "custom/docker-compose.yml", "config"], env=env, universal_newlines=True
    )
    assert "source: {}".format(install.resolve() / "certs" / "bf_server.crt") in out


# --- a failed first generation -------------------------------------------------------------------------------------


def test_failed_generation_leaves_the_files_to_the_group(tmp_path, lan):
    old_umask = os.umask(0o077)  # (a restrictive umask of the user who ran it first)
    try:
        with mock.patch.object(certs, "_make_ca", side_effect=RuntimeError("openssl failed")), mock.patch.object(
            certs.os, "chown"
        ) as chown, mock.patch("grp.getgrnam", return_value=mock.Mock(gr_gid=4242)):
            with pytest.raises(RuntimeError):
                certs.ensure(tmp_path)
    finally:
        os.umask(old_umask)
    directory = certs.certs_path(tmp_path)
    assert (directory / certs.LOCK).stat().st_mode & 0o777 == 0o660
    assert directory.stat().st_mode & 0o777 == 0o775
    shared = {call.args[0] for call in chown.call_args_list if call.args[1:] == (-1, 4242)}
    assert str(directory / certs.LOCK) in shared and str(directory) in shared


# --- trusting on this computer ---------------------------------------------------------------------------------------


def _trust(tmp_path, install, system_directory):
    with mock.patch.object(certs, "SYSTEM_CA_DIRECTORY", system_directory), mock.patch.object(
        certs.shutil, "which", side_effect=lambda name: None if name == "certutil" else "/usr/sbin/" + name
    ), mock.patch.object(certs.os_utils, "run") as run:
        certs.trust_on_this_computer(install)
    return run


def test_two_installations_are_trusted_side_by_side(tmp_path, lan):
    system = tmp_path / "system"
    system.mkdir()
    first, second = tmp_path / "one", tmp_path / "two"
    certs.ensure(first)
    certs.ensure(second)
    _trust(tmp_path, first, system)
    _trust(tmp_path, second, system)
    files = sorted(system.glob("brainframe-root-ca-*.crt"))
    assert len(files) == 2
    assert {f.read_bytes() for f in files} == {
        (certs.certs_path(first) / certs.CA_CERT).read_bytes(),
        (certs.certs_path(second) / certs.CA_CERT).read_bytes(),
    }
    # trusting the same installation again replaces its own file
    _trust(tmp_path, first, system)
    assert len(list(system.glob("brainframe-root-ca-*.crt"))) == 2


# --- a damaged CA is never replaced -----------------------------------------------------------------------------------


def _snapshot(directory):
    return {f.name: f.read_bytes() for f in directory.iterdir() if f.is_file() and f.name != certs.LOCK}


def test_ca_whose_key_does_not_match_is_not_replaced(tmp_path, lan):
    certs.ensure(tmp_path)
    directory = certs.certs_path(tmp_path)
    (directory / certs.CA_KEY).write_bytes(subprocess.check_output(["openssl", "genrsa", "2048"], stderr=subprocess.DEVNULL))
    before = _snapshot(directory)
    with pytest.raises(SystemExit):
        certs.ensure(tmp_path)
    with pytest.raises(SystemExit):  # (also with --force)
        certs.ensure(tmp_path, force=True)
    assert _snapshot(directory) == before  # nothing was replaced: not the CA, not the server certificate


@pytest.mark.parametrize("missing", [certs.CA_CERT, certs.CA_KEY])
def test_ca_with_only_one_file_is_not_replaced(tmp_path, lan, missing):
    certs.ensure(tmp_path)
    directory = certs.certs_path(tmp_path)
    (directory / missing).unlink()
    before = _snapshot(directory)
    with pytest.raises(SystemExit):
        certs.ensure(tmp_path)
    assert _snapshot(directory) == before


def test_damaged_ca_stops_update_before_the_server_is_stopped(tmp_path, lan):
    certs.ensure(tmp_path)
    (certs.certs_path(tmp_path) / certs.CA_KEY).unlink()
    with pytest.raises(SystemExit):
        certs.assert_ready(tmp_path)  # (what update --restart runs before down)


def test_message_tells_how_to_recover(tmp_path, lan, capsys):
    import i18n
    from brainframe.cli import frozen_utils

    i18n.load_path.append(str(frozen_utils.TRANSLATIONS_PATH))
    certs.ensure(tmp_path)
    (certs.certs_path(tmp_path) / certs.CA_KEY).unlink()
    with pytest.raises(SystemExit):
        certs.ensure(tmp_path)
    error = capsys.readouterr().err
    assert "backup" in error and "rootCA.crt" in error and "mv " in error


# --- a directory that docker made as root ------------------------------------------------------------------------------


@pytest.mark.skipif(os.geteuid() == 0, reason="root can write to any directory")
def test_directory_of_root_stops_a_user_with_the_way_to_recover(tmp_path, lan, capsys):
    """An older brainframe CLI started the server: docker made certs/ and empty mount points in it, as root"""
    import i18n
    from brainframe.cli import frozen_utils

    i18n.load_path.append(str(frozen_utils.TRANSLATIONS_PATH))
    directory = certs.certs_path(tmp_path)
    (directory / certs.SERVER_CERT).mkdir(parents=True)
    (directory / certs.SERVER_KEY).mkdir()
    directory.chmod(0o555)  # (what a user sees of a directory of root)
    try:
        with pytest.raises(SystemExit):
            certs.ensure(tmp_path)  # (no PermissionError: a message, and nothing was changed)
        with pytest.raises(SystemExit):
            certs.assert_ready(tmp_path)  # (update --restart: stops before it stops the server)
    finally:
        directory.chmod(0o755)
    error = capsys.readouterr().err
    assert "sudo brainframe certs" in error and "root" in error
    assert (directory / certs.SERVER_CERT).is_dir() and (directory / certs.SERVER_KEY).is_dir()


def test_run_as_root_takes_the_directory_over_and_makes_the_files(tmp_path, lan):
    """What `sudo brainframe certs` does to the state docker left: the stray directories go, the files are made, and the
    directory is given to the group (here a pretend group, since the test is not root)"""
    directory = certs.certs_path(tmp_path)
    (directory / certs.SERVER_CERT).mkdir(parents=True)
    (directory / certs.SERVER_KEY).mkdir()
    directory.chmod(0o755)
    with mock.patch.object(certs.os, "chown") as chown, mock.patch("grp.getgrnam", return_value=mock.Mock(gr_gid=4242)):
        assert certs.ensure(tmp_path) is True
    assert (directory / certs.SERVER_CERT).is_file() and (directory / certs.SERVER_KEY).is_file()
    assert directory.stat().st_mode & 0o777 == 0o775  # (the group can write: a user of it can go on)
    assert any(c.args == (str(directory), -1, 4242) for c in chown.call_args_list)
    assert certs.ensure(tmp_path) is False  # (and the next run, by anyone of the group, finds everything current)


# --- sudo and a custom install path ----------------------------------------------------------------------------------


def test_root_command_names_the_path_of_a_custom_installation(tmp_path):
    default = tmp_path / "default"
    with mock.patch.object(certs.config.install_path, "default", default):
        assert certs.root_command(default) == "sudo brainframe certs"
        custom = tmp_path / "my bf"  # (quoted for the shell)
        assert certs.root_command(custom) == "sudo brainframe certs --install-path '{}'".format(custom.resolve())
    with mock.patch.object(certs.config.install_path, "default", None):  # (not known: the path is always given)
        assert "--install-path" in certs.root_command(default)


@pytest.mark.skipif(os.geteuid() == 0, reason="root can write to any directory")
def test_error_of_a_custom_installation_has_the_command_with_its_path(tmp_path, capsys):
    import i18n
    from brainframe.cli import frozen_utils

    i18n.load_path.append(str(frozen_utils.TRANSLATIONS_PATH))
    install = tmp_path / "custom"
    directory = certs.certs_path(install)
    directory.mkdir(parents=True)
    directory.chmod(0o555)
    try:
        with mock.patch.object(certs.config.install_path, "default", tmp_path / "other"):
            with pytest.raises(SystemExit):
                certs.ensure(install)
    finally:
        directory.chmod(0o755)
    assert "sudo brainframe certs --install-path {}".format(install.resolve()) in capsys.readouterr().err


def test_certs_command_makes_the_certificates_of_the_given_install_path(tmp_path):
    certs_cmd = importlib.import_module("brainframe.cli.commands.certs")
    other = tmp_path / "other"
    with mock.patch.object(sys, "argv", ["brainframe", "certs", "--install-path", str(other)]), mock.patch.object(
        certs_cmd, "config"
    ) as config, mock.patch.object(
        certs_cmd, "brainframe_compose", mock.MagicMock(unsafe=True)
    ) as compose, mock.patch.object(certs_cmd.certs, "ensure", return_value=False) as made:
        by_name["certs"]()
    made.assert_called_once_with(other, force=False)  # (not config.install_path.value)
    compose.assert_installed.assert_called_once_with(other)


def test_browser_databases_cover_chrome_and_every_firefox_profile(tmp_path):
    (tmp_path / ".pki" / "nssdb").mkdir(parents=True)
    for directory in (".mozilla/firefox/a.default", ".mozilla/firefox/b.work", "snap/firefox/common/.mozilla/firefox/c.default"):
        (tmp_path / directory).mkdir(parents=True)
        (tmp_path / directory / "cert9.db").write_bytes(b"")
    (tmp_path / ".mozilla/firefox/Crash Reports").mkdir()  # not a profile
    found = {str(p.relative_to(tmp_path)) for p in certs.browser_databases(tmp_path)}
    assert found == {
        ".pki/nssdb", ".mozilla/firefox/a.default", ".mozilla/firefox/b.work", "snap/firefox/common/.mozilla/firefox/c.default",
    }
