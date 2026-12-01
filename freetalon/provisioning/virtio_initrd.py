"""Build a netboot initrd that carries the virtio network driver.

The stock Ubuntu live-server initrd is extracted from the ISO at
refresh time (OS-IMAGE-MANIFEST.md) and served unchanged, so whether
a virtio-net VM can netboot-install depends entirely on how the
pinned kernel carries ``virtio_net``:

- loadable (``CONFIG_VIRTIO_NET=m``): the ``.ko`` and its dependency
  chain must be inside the initrd or the installer has no network;
- built-in (``=y``): the driver is in the kernel image itself and
  there is no ``.ko`` to add -- the initrd only has to *prove* it.

This builder handles both from the actual module tree of the pinned
kernel -- never from a hardcoded guess. It reads ``modules.dep`` /
``modules.builtin`` under ``usr/lib/modules/<kver>/`` (falling back
to ``lib/modules/<kver>/``), resolves the transitive dependency
closure of ``virtio_net``, and appends a newc cpio overlay to a copy
of the stock initrd. The overlay carries:

- every loadable ``.ko`` in the closure that is not already built
  in, at its canonical ``usr/lib/modules/<kver>/...`` path;
- ``etc/freetalon/virtio-initrd-manifest.json`` recording, per
  module, whether it was injected as a file or verified built-in.

The kernel unpacks concatenated cpio archives in order, so the
overlay lands alongside the stock modules without repacking (and
without recompressing) the stock initrd. A JSON manifest is also
written next to the output for operators and tests.

Dependency order in the manifest is load order (dependencies
first), resolved from ``modules.dep`` exactly as depmod wrote it.
A required module that is neither built-in nor present as a file
is a hard error: a silent miss would ship an initrd whose VM still
has no network.
"""
import argparse
import hashlib
import json
import os
import sys

ROOT_MODULE = "virtio_net"
MANIFEST_NAME = "virtio-initrd-manifest.json"
OVERLAY_MANIFEST_PATH = "etc/freetalon/" + MANIFEST_NAME


def module_name(path):
    """'kernel/drivers/net/virtio_net.ko.zst' -> 'virtio_net'."""
    base = os.path.basename(path)
    for suffix in (".ko.zst", ".ko.xz", ".ko.gz", ".ko"):
        if base.endswith(suffix):
            return base[: -len(suffix)]
    return base


def find_module_root(tree, kver):
    for rel in (os.path.join("usr/lib/modules", kver),
                os.path.join("lib/modules", kver)):
        root = os.path.join(tree, rel)
        if os.path.isdir(root):
            return root, rel
    raise SystemExit(f"no module tree for kernel {kver} under {tree}")


def load_depmap(root):
    """modules.dep -> {module name: (relpath, [dep relpaths])}."""
    depmap = {}
    dep_path = os.path.join(root, "modules.dep")
    if not os.path.exists(dep_path):
        raise SystemExit(f"missing {dep_path}")
    with open(dep_path, "r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            target, _, deps = line.partition(":")
            target = target.strip()
            depmap[module_name(target)] = (target, deps.split())
    return depmap


def load_builtin(root):
    """modules.builtin -> {module name: relpath} (may be absent)."""
    builtin = {}
    path = os.path.join(root, "modules.builtin")
    if os.path.exists(path):
        with open(path, "r", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if line:
                    builtin[module_name(line)] = line
    return builtin


def resolve_closure(depmap, builtin, root_module=ROOT_MODULE):
    """Transitive closure of root_module, dependencies first.

    Returns [(name, relpath, status)] where status is 'loadable'
    (present in modules.dep as a file) or 'builtin'. Raises
    SystemExit for a module that is in neither index.
    """
    order = []
    seen = set()

    def visit(name):
        if name in seen:
            return
        seen.add(name)
        if name in depmap:
            relpath, deps = depmap[name]
            for dep in deps:
                visit(module_name(dep))
            order.append((name, relpath, "loadable"))
        elif name in builtin:
            order.append((name, builtin[name], "builtin"))
        else:
            raise SystemExit(
                f"module {name!r} is neither in modules.dep nor "
                f"modules.builtin -- cannot prove virtio support")

    visit(root_module)
    return order


def newc_entry(name, data, mode=0o100644, ino=1):
    """One SVR4 'newc' cpio entry (header + name + data, 4-aligned)."""
    fields = [ino, mode, 0, 0, 1, 0, len(data), 0, 0, 0, 0,
              len(name) + 1, 0]
    header = "070701" + "".join(f"{f:08x}" for f in fields)
    out = header.encode("ascii") + name.encode("utf-8") + b"\0"
    out += b"\0" * ((4 - len(out) % 4) % 4)
    out += data
    out += b"\0" * ((4 - len(out) % 4) % 4)
    return out


def build_overlay(entries):
    """entries: [(arcname, bytes)] -> newc archive bytes."""
    blob = b"".join(
        newc_entry(name, data, ino=i + 1)
        for i, (name, data) in enumerate(entries))
    blob += newc_entry("TRAILER!!!", b"", ino=len(entries) + 1)
    blob += b"\0" * ((512 - len(blob) % 512) % 512)
    return blob


def list_newc_names(blob, offset=0):
    """Names of entries in the newc archive starting at offset.

    Stops at TRAILER!!! or at the first non-newc bytes (e.g. a
    compressed archive segment), so it can verify an overlay
    appended to a stock initrd without decompressing the stock
    segments.
    """
    names = []
    pos = offset
    while blob[pos:pos + 6] == b"070701":
        def field(i):
            return int(blob[pos + 6 + i * 8: pos + 14 + i * 8], 16)
        name_size = field(11)
        file_size = field(6)
        name_start = pos + 110
        name = blob[name_start:name_start + name_size - 1]
        name = name.decode("utf-8", "replace")
        data_start = name_start + name_size
        data_start += (4 - data_start % 4) % 4
        if name == "TRAILER!!!":
            break
        names.append(name)
        pos = data_start + file_size
        pos += (4 - pos % 4) % 4
    return names


def build(stock_initrd, module_tree, kver, out_path, manifest_path):
    root, root_rel = find_module_root(module_tree, kver)
    depmap = load_depmap(root)
    builtin = load_builtin(root)
    closure = resolve_closure(depmap, builtin)

    entries = []
    manifest_modules = []
    for name, relpath, status in closure:
        record = {"name": name, "path": relpath, "status": status}
        if status == "loadable":
            src = os.path.join(root, relpath)
            if not os.path.exists(src):
                raise SystemExit(f"modules.dep lists {relpath} "
                                 f"but {src} is missing")
            with open(src, "rb") as fh:
                data = fh.read()
            arcname = os.path.join(root_rel, relpath).replace(os.sep, "/")
            entries.append((arcname, data))
            record["sha256"] = hashlib.sha256(data).hexdigest()
            record["bytes"] = len(data)
        manifest_modules.append(record)

    with open(stock_initrd, "rb") as fh:
        stock = fh.read()
    manifest = {
        "kernel": kver,
        "root_module": ROOT_MODULE,
        "stock_initrd_sha256": hashlib.sha256(stock).hexdigest(),
        "stock_initrd_bytes": len(stock),
        "modules": manifest_modules,
        "virtio_net": next(
            m["status"] for m in manifest_modules
            if m["name"] == ROOT_MODULE),
    }
    entries.append((OVERLAY_MANIFEST_PATH,
                    (json.dumps(manifest, indent=2) + "\n").encode()))
    overlay = build_overlay(entries)

    with open(out_path, "wb") as fh:
        fh.write(stock)
        fh.write(overlay)
    manifest["overlay_offset"] = len(stock)
    manifest["built_initrd_bytes"] = len(stock) + len(overlay)
    with open(manifest_path, "w", encoding="utf-8") as fh:
        json.dump(manifest, fh, indent=2)
        fh.write("\n")
    return manifest


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Build a netboot initrd carrying virtio_net.")
    parser.add_argument("--stock-initrd", required=True)
    parser.add_argument("--module-tree", required=True,
                        help="tree holding usr/lib/modules/<kver>/")
    parser.add_argument("--kver", required=True)
    parser.add_argument("--out", required=True)
    parser.add_argument("--manifest", required=True)
    args = parser.parse_args(argv)
    manifest = build(args.stock_initrd, args.module_tree, args.kver,
                     args.out, args.manifest)
    for mod in manifest["modules"]:
        print(f"{mod['status']:8s}  {mod['name']}  ({mod['path']})")
    print(f"built    {args.out} ({manifest['built_initrd_bytes']} bytes)")
    print(f"manifest {args.manifest}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
