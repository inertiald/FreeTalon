"""Render OS-image-parameterised provisioning payloads.

Port of the workspace render-os-image.py. os-image.env (in the
assets tree) is the single source of truth for the OS image the
fleet is provisioned with; payloads are generated from templates/
by substituting {{PLACEHOLDER}} tokens. Functions take explicit
root/env paths so tests and operators are not tied to one workspace.
"""
import hashlib
import os
import re
import sys

TOKEN = re.compile(r"\{\{([A-Z0-9_]+)\}\}")

TARGETS = [
    ("templates/http/boot.ipxe.tmpl", "http/boot.ipxe"),
    ("templates/tftp/grub/grub.cfg.tmpl", "tftp/grub/grub.cfg"),
    ("templates/http/autoinstall/user-data.tmpl", "http/autoinstall/user-data"),
]


def load_env(path):
    env = {}
    with open(path, "r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            key, sep, value = line.partition("=")
            if not sep:
                raise SystemExit(f"os-image.env: malformed line: {line!r}")
            value = value.strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
                value = value[1:-1]
            env[key.strip()] = value
    return env


def render_text(template_text, env):
    def sub(match):
        key = match.group(1)
        if key not in env:
            raise SystemExit(f"template uses unknown placeholder {key!r}")
        return env[key]
    out = TOKEN.sub(sub, template_text)
    if "{{" in out:
        raise SystemExit("unresolved placeholder left after render")
    return out


def rendered_payloads(root, env):
    for tmpl_rel, out_rel in TARGETS:
        with open(os.path.join(root, tmpl_rel), "r", encoding="utf-8") as fh:
            text = fh.read()
        yield out_rel, render_text(text, env).encode("utf-8")


def iso_path(root, env):
    return os.path.join(root, "http", "iso", env["ISO_FILE"])


def do_render(root, env):
    for out_rel, data in rendered_payloads(root, env):
        path = os.path.join(root, out_rel)
        mode = None
        if os.path.exists(path):
            mode = os.stat(path).st_mode & 0o7777
            with open(path, "rb") as fh:
                if fh.read() == data:
                    print(f"unchanged  {out_rel}")
                    continue
        tmp = path + ".render-tmp"
        with open(tmp, "wb") as fh:
            fh.write(data)
        if mode is not None:
            os.chmod(tmp, mode)
        os.replace(tmp, path)
        print(f"rendered   {out_rel}")
    return 0


def do_check(root, env, require_iso=False):
    bad = 0
    for out_rel, data in rendered_payloads(root, env):
        path = os.path.join(root, out_rel)
        if not os.path.exists(path):
            print(f"MISSING    {out_rel}")
            bad = 1
            continue
        with open(path, "rb") as fh:
            actual = fh.read()
        if actual == data:
            print(f"ok         {out_rel}")
        else:
            print(f"DRIFT      {out_rel} (payload disagrees with os-image.env)")
            bad = 1
    if require_iso:
        if os.path.exists(iso_path(root, env)):
            print(f"ok         http/iso/{env['ISO_FILE']} present")
        else:
            print(f"MISSING    http/iso/{env['ISO_FILE']}")
            bad = 1
    return bad


def do_verify_iso(root, env):
    path = iso_path(root, env)
    if not os.path.exists(path):
        print(f"MISSING    {path}")
        return 1
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(chunk)
    actual = digest.hexdigest()
    if actual == env["ISO_SHA256"]:
        print(f"ok         sha256 matches ISO_SHA256 ({actual})")
        return 0
    print(f"MISMATCH   sha256 {actual} != ISO_SHA256 {env['ISO_SHA256']}")
    return 1


def main(argv=None):
    from freetalon.provisioning import assets_root
    root = str(assets_root())
    env = load_env(os.path.join(root, "os-image.env"))
    argv = list(sys.argv[1:] if argv is None else argv)
    if "--check" in argv:
        return do_check(root, env)
    if "--verify-iso" in argv:
        return do_verify_iso(root, env)
    return do_render(root, env)


if __name__ == "__main__":
    sys.exit(main())
