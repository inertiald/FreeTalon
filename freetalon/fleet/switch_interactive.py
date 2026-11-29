#!/usr/bin/env python3
"""Interactive EdgeSwitch telnet session keeper (product source).

Keeps ONE telnet session open and relays stdin lines to the switch,
printing drained output after each line, terminated by <<EOT>>.
Special lines: !enable, !quit, !help <partial>, !bs, !ctrlc.
Credentials come from the environment (SW_USER / SW_PASS /
SW_ENABLE_PASS) or $SW_ENV_FILE / ./switch.env -- see
freetalon.fleet.switch_driver.resolve_credentials. The host comes
from argv[1] or $SW_HOST; there is no site-specific default.
Nothing is printed that contains a password.
"""
import os
import socket
import sys
import time

from freetalon.fleet.switch_driver import resolve_credentials


class Session:
    def __init__(self, host, port=23):
        self.sock = socket.create_connection((host, port), timeout=15)
        self.sock.settimeout(0.3)

    def drain(self, silence=1.2, overall=30):
        out = b""
        last = time.time()
        end = time.time() + overall
        while time.time() < end:
            try:
                data = self.sock.recv(4096)
                if not data:
                    break
                out += data
                last = time.time()
                if out.rstrip().endswith(b"--More--"):
                    self.sock.sendall(b" ")
                    out = out.rstrip()[:-8]
            except socket.timeout:
                if time.time() - last >= silence:
                    break
        return out.decode("utf-8", "replace")

    def wait_for(self, needles, timeout=20):
        out = b""
        end = time.time() + timeout
        while time.time() < end:
            try:
                data = self.sock.recv(4096)
                if not data:
                    break
                out += data
                text = out.decode("utf-8", "replace")
                if any(n in text for n in needles):
                    return text
            except socket.timeout:
                pass
        return out.decode("utf-8", "replace")

    def send(self, line):
        self.sock.sendall(line.encode() + b"\r\n")


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    host = argv[0] if argv else os.environ.get("SW_HOST")
    if not host:
        print("ERROR: no switch host (pass argv[1] or set SW_HOST).", file=sys.stderr)
        return 2
    user, password, enable_pass = resolve_credentials()
    if not password:
        print("NO PASSWORD AVAILABLE (env or env file)", flush=True)
        return 2
    s = Session(host)
    s.wait_for(["User:", "user:", "login:"])
    s.send(user)
    s.wait_for(["Password:", "password:"])
    s.send(password)
    s.drain()
    print("READY", flush=True)
    for line in sys.stdin:
        cmd = line.rstrip("\n").rstrip("\r")
        if cmd == "!quit":
            try:
                s.send("exit")
            except OSError:
                pass
            print("BYE", flush=True)
            return 0
        if cmd == "!enable":
            s.send("enable")
            hit = s.wait_for(["Password:", "#", ">"], timeout=15)
            if "Password:" in hit:
                s.send(enable_pass)
            print(s.drain(), flush=True)
            print("<<EOT>>", flush=True)
            continue
        if cmd.startswith("!help "):
            partial = cmd[len("!help "):]
            s.sock.sendall(partial.encode())
            time.sleep(0.3)
            s.sock.sendall(b"?")
            print(s.drain(silence=1.5), flush=True)
            s.sock.sendall(b"\x7f" * 48)
            time.sleep(0.3)
            print(s.drain(), flush=True)
            print("<<EOT>>", flush=True)
            continue
        if cmd == "!bs":
            s.sock.sendall(b"\x7f" * 48)
            print(s.drain(), flush=True)
            print("<<EOT>>", flush=True)
            continue
        if cmd == "!ctrlc":
            s.sock.sendall(b"\x03")
            print(s.drain(), flush=True)
            print("<<EOT>>", flush=True)
            continue
        s.send(cmd)
        print(s.drain(), flush=True)
        print("<<EOT>>", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
