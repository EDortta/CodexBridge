#!/usr/bin/env python3
"""Verify or reset an existing CodexBridge administrator on frida."""

import argparse
import base64
import hashlib
import json
from pathlib import Path
import secrets
import shlex
import subprocess

REMOTE = """
import base64
import http.client
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile

request = json.load(sys.stdin)
if request["action"] == "verify":
    credentials = request["username"] + ":" + request["password"]
    basic = base64.b64encode(credentials.encode()).decode("ascii")
    connection = http.client.HTTPConnection("127.0.0.1", 18080, timeout=15)
    try:
        connection.request("GET", "/control", headers={"Authorization": "Basic " + basic})
        status = connection.getresponse().status
    except OSError as exc:
        raise SystemExit("CONTROL_LOCAL_ERROR=" + type(exc).__name__)
    finally:
        connection.close()
    print(f"CONTROL_LOCAL_HTTP={status}")
    sys.exit(0 if status == 200 else 1)

pid = int(subprocess.check_output(
    ["systemctl", "show", "-p", "MainPID", "--value", "codex-bridge-gateway"],
    text=True,
))
if pid <= 0:
    raise SystemExit("Gateway sem processo ativo")

key = b"CODEX_BRIDGE_USER_REGISTRY_FILE="
entries = Path(f"/proc/{pid}/environ").read_bytes().split(bytes(1))
configured = next((os.fsdecode(line[len(key):]) for line in entries if line.startswith(key)), None)
registry = Path(configured if configured is not None else "/etc/codex-bridge/users.json")
if not registry.is_absolute() or not stat.S_ISREG(registry.lstat().st_mode):
    raise SystemExit("O cadastro deve ser um arquivo regular com caminho absoluto")

metadata = registry.stat()
original = registry.read_bytes()
data = json.loads(original)
matches = [
    user for user in data["users"]
    if user["user_id"].casefold() == request["username"].casefold()
    and user["email"].casefold() == request["email"].casefold()
]
if len(matches) != 1:
    raise SystemExit("username e email devem identificar a mesma conta")
user = matches[0]
if (
    not user.get("enabled", True)
    or ("admin" not in user.get("roles", []) and "codexbridge.admin" not in user.get("scopes", []))
):
    raise SystemExit("A conta precisa estar habilitada e ter perfil administrativo")

with tempfile.NamedTemporaryFile(dir=registry.parent, prefix=".users-before-reset-", delete=False) as backup:
    backup.write(original)
    backup.flush()
    os.fsync(backup.fileno())

user["password_hash"] = request["password_hash"]
fd, temp_path = tempfile.mkstemp(dir=registry.parent, prefix=".users-reset-")
try:
    with os.fdopen(fd, "w", encoding="utf-8") as staged:
        json.dump(data, staged, ensure_ascii=False, indent=2)
        staged.write(chr(10))
        os.fchown(staged.fileno(), metadata.st_uid, metadata.st_gid)
        os.fchmod(staged.fileno(), stat.S_IMODE(metadata.st_mode))
        staged.flush()
        os.fsync(staged.fileno())
    if registry.read_bytes() != original:
        raise SystemExit("Cadastro mudou durante a operação. Redefinição abortada.")
    os.replace(temp_path, registry)
finally:
    Path(temp_path).unlink(missing_ok=True)

print("PASSWORD_RESET=applied")
print(f"BACKUP={backup.name}")
"""


def password_hash(password):
    iterations = 600_000
    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, iterations)
    encoded = [base64.urlsafe_b64encode(value).decode("ascii").rstrip("=") for value in (salt, digest)]
    return "$".join(("pbkdf2_sha256", str(iterations), *encoded))


def call_frida(request):
    prefix = "sudo -n " if request["action"] == "reset" else ""
    command = prefix + "/usr/bin/python3 -c " + shlex.quote(REMOTE)
    return subprocess.run(
        [
            "ssh", "-T", "-p", "2200", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8",
            "esteban@frida.inovacaosistemas.com.br", command,
        ],
        input=json.dumps(request), text=True, timeout=35,
    ).returncode


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="Reset the password, then verify it")
    parser.add_argument("--credentials", type=Path, default=Path(".credentials/admin-password.json"))
    args = parser.parse_args()
    try:
        data = json.loads(args.credentials.read_text(encoding="utf-8"))
        username, email, password = (data[key] for key in ("username", "email", "password"))
    except (OSError, ValueError, KeyError, TypeError):
        parser.error("Informe um JSON válido com username, email e password")
    if not all(isinstance(value, str) and value.strip() for value in (username, email, password)):
        parser.error("username, email e password devem ser textos não vazios")
    try:
        if args.apply:
            result = call_frida({
                "action": "reset", "username": username, "email": email,
                "password_hash": password_hash(password),
            })
            if result:
                return result
        return call_frida({"action": "verify", "username": username, "password": password})
    except (OSError, subprocess.TimeoutExpired) as exc:
        parser.exit(1, f"SSH_ERROR={type(exc).__name__}\n")


if __name__ == "__main__":
    raise SystemExit(main())
