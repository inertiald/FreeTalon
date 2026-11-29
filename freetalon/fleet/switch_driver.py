#!/usr/bin/env python3
"""EdgeSwitch telnet driver: credentials from env/config, never hardcoded.

Migrated from the operator workspace (switch_telnet.py v3) into the
repo as product source. Credential resolution order:

  1. Environment variables SW_USER / SW_PASS / SW_ENABLE_PASS
  2. $SW_ENV_FILE, a KEY=VALUE file (mode 0600) holding those keys
  3. ./switch.env in the working directory, if present

There is deliberately NO built-in password fallback and NO
operator-specific default path: if no password is found, the driver
exits with an error instead of guessing.

Usage: python -m freetalon.fleet.switch_driver <host> <output-file> <command-file>
Command files must start with `enable` (privileged mode) when the
commands need it. Save config (`write`) in a SEPARATE clean session,
after the change has been verified in a fresh login.
"""
import os
import socket
import sys
import time


def load_env_file(path):
    vals = {}
    try:
        with open(path) as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                vals[k.strip()] = v.strip()
    except FileNotFoundError:
        pass
    return vals


def default_env_file(env=None):
    env = os.environ if env is None else env
    if env.get("SW_ENV_FILE"):
        return env["SW_ENV_FILE"]
    candidate = os.path.join(os.getcwd(), "switch.env")
    return candidate if os.path.exists(candidate) else None


def resolve_credentials(env=None, env_file=None):
    """Return (user, password, enable_password); password may be None."""
    env = os.environ if env is None else env
    path = env_file or default_env_file(env)
    file_vals = load_env_file(path) if path else {}
    user = env.get("SW_USER") or file_vals.get("SW_USER", "ubnt")
    password = env.get("SW_PASS") or file_vals.get("SW_PASS")
    enable = env.get("SW_ENABLE_PASS") or file_vals.get("SW_ENABLE_PASS") or password
    return user, password, enable


class Session:
    def __init__(self, host, port=23):
        self.sock = socket.create_connection((host, port), timeout=15)
        self.sock.settimeout(2.0)
        self.buf = b""
        self.transcript = []

    def read_until(self, needles, timeout=20):
        end = time.time() + timeout
        while time.time() < end:
            try:
                data = self.sock.recv(4096)
                if not data:
                    break
                self.buf += data
            except socket.timeout:
                pass
            text = self.buf.decode("utf-8", "replace")
            for n in needles:
                if n in text:
                    self.transcript.append(text)
                    self.buf = b""
                    return n
        text = self.buf.decode("utf-8", "replace")
        self.transcript.append(text)
        self.buf = b""
        return None

    def send(self, line):
        self.sock.sendall(line.encode() + b"\r\n")
        time.sleep(0.4)


def run(session, commands, user, password, enable_pass):
    session.read_until(["User:", "user:", "login:"])
    session.send(user)
    session.read_until(["Password:", "password:"])
    session.send(password)
    session.read_until([">", "#"])
    for cmd in commands:
        if cmd.startswith("!sleep "):
            time.sleep(float(cmd.split()[1]))
            continue
        session.send(cmd)
        hit = session.read_until([">", "#", "--More--", "Password:", "(y/n)"], timeout=25)
        if hit == "Password:":
            session.send(enable_pass)
            session.read_until([">", "#"], timeout=15)
        elif hit == "(y/n)":
            session.send("y")
            session.read_until([">", "#"], timeout=30)
        for _ in range(40):
            text = "".join(session.transcript)
            if text.rstrip().endswith("--More--"):
                session.send(" ")
                session.read_until([">", "#", "--More--"], timeout=25)
            else:
                break


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if len(argv) != 3:
        print(__doc__, file=sys.stderr)
        return 2
    host, outfile, cmdfile = argv
    user, password, enable_pass = resolve_credentials()
    if not password:
        print("ERROR: no switch password available (set SW_PASS or "
              "SW_ENV_FILE). Refusing to guess.", file=sys.stderr)
        return 2
    with open(cmdfile) as f:
        cmds = [ln.rstrip("\n") for ln in f if ln.strip()]
    s = Session(host)
    try:
        run(s, cmds, user, password, enable_pass)
    finally:
        out = "".join(s.transcript)
        with open(outfile, "w") as f:
            f.write(out)
        print(out[-6000:])
    return 0


if __name__ == "__main__":
    sys.exit(main())
