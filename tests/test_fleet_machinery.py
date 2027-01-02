"""Tests for the migrated fleet machinery (intake #10).

Covers the switch driver credential rules (env/config only, never
embedded, no operator-specific default path), the provisioning
asset tree, and the OS-image renderer against the shipped assets.
"""
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from freetalon.fleet import switch_driver
from freetalon.provisioning import assets_root, render


class SwitchCredentialTests(unittest.TestCase):
    def test_env_vars_win(self):
        user, pw, en = switch_driver.resolve_credentials(
            env={"SW_USER": "alice", "SW_PASS": "pw1", "SW_ENABLE_PASS": "pw2"},
            env_file="/nonexistent/switch.env")
        self.assertEqual((user, pw, en), ("alice", "pw1", "pw2"))

    def test_env_file_fallback_and_enable_defaults_to_password(self):
        with tempfile.TemporaryDirectory() as d:
            f = Path(d) / "switch.env"
            f.write_text("SW_USER=bob\nSW_PASS=secret-from-file\n")
            user, pw, en = switch_driver.resolve_credentials(env={}, env_file=str(f))
        self.assertEqual((user, pw, en), ("bob", "secret-from-file", "secret-from-file"))

    def test_no_password_anywhere_returns_none(self):
        user, pw, en = switch_driver.resolve_credentials(
            env={}, env_file="/nonexistent/switch.env")
        self.assertIsNone(pw)

    def test_main_refuses_without_password(self):
        old = os.environ.pop("SW_PASS", None)
        try:
            with tempfile.TemporaryDirectory() as d:
                rc = switch_driver.main(["192.0.2.1", str(Path(d) / "o"), str(Path(d) / "c")])
        finally:
            if old is not None:
                os.environ["SW_PASS"] = old
        self.assertEqual(rc, 2)

    def test_no_operator_workspace_path_in_driver_source(self):
        src = Path(switch_driver.__file__).read_text()
        self.assertNotIn("freetalon-workspace", src)
        self.assertNotIn("192.168.1.131", src)

    def test_fake_session_run_flow(self):
        class Fake:
            def __init__(self):
                self.transcript = []
                self.sent = []
            def read_until(self, needles, timeout=20):
                for n in needles:
                    if n in ("User:", "Password:", ">"):
                        return n
                return needles[0]
            def send(self, line):
                self.sent.append(line)
        fake = Fake()
        switch_driver.run(fake, ["show version"], "u", "p", "p")
        self.assertEqual(fake.sent[0], "u")
        self.assertIn("show version", fake.sent)


class ProvisioningAssetTests(unittest.TestCase):
    def test_assets_present(self):
        root = assets_root()
        for rel in ["DESIGN.md", "OS-IMAGE-MANIFEST.md", "os-image.env",
                    "templates/http/boot.ipxe.tmpl",
                    "templates/http/autoinstall/user-data.tmpl",
                    "templates/tftp/grub/grub.cfg.tmpl",
                    "http/firstboot/firstboot.sh", "http/fleet/bootstrap.sh",
                    "http/console/update-rollback.sh",
                    "http/firstboot/nodes.example.yaml",
                    "switch/edgeswitch-provisioning-vlan.txt"]:
            self.assertTrue((root / rel).is_file(), rel)

    def test_no_real_node_macs_or_secrets_in_assets(self):
        root = assets_root()
        blob = ""
        for p in root.rglob("*"):
            if p.is_file():
                blob += p.read_text(errors="replace")
        for mac in ("1c:69:7a:d9:8a:bf", "88:ae:dd:61:77:fa", "1c:69:7a:d8:cc:b0"):
            self.assertNotIn(mac, blob)
        import re
        self.assertIsNone(re.search(r"SW_(?:PASS|ENABLE_PASS)=\S+", blob))

    def test_boot_ipxe_kernel_line_has_boot_casper(self):
        # Regression (2026-11-29 QEMU proof): production boot.ipxe
        # lacked boot=casper and the PXE full-install chain
        # kernel-panicked on root mount. The proven sandbox line
        # places boot=casper immediately after vmlinuz, before
        # ip=dhcp, in both the template and the rendered payload.
        root = assets_root()
        for rel in ["templates/http/boot.ipxe.tmpl", "http/boot.ipxe"]:
            text = (root / rel).read_text()
            kernel = [ln for ln in text.splitlines()
                      if ln.startswith("kernel ")]
            self.assertEqual(len(kernel), 1, rel)
            self.assertIn("vmlinuz boot=casper ip=dhcp", kernel[0], rel)

    def test_grub_kernel_line_has_boot_casper(self):
        # Regression (2026-11-29): the GRUB netboot path is the
        # UEFI counterpart of boot.ipxe; its linux line lacked
        # boot=casper, the same PXE-chain root-mount risk class
        # fixed for boot.ipxe in c8fee48. boot=casper goes
        # immediately after vmlinuz, before ip=dhcp, in both
        # the template and the rendered payload.
        root = assets_root()
        for rel in ["templates/tftp/grub/grub.cfg.tmpl", "tftp/grub/grub.cfg"]:
            text = (root / rel).read_text()
            linux = [ln.strip() for ln in text.splitlines()
                     if ln.strip().startswith("linux ")]
            self.assertEqual(len(linux), 1, rel)
            self.assertIn("vmlinuz boot=casper ip=dhcp", linux[0], rel)

    def test_render_check_on_shipped_assets(self):
        root = str(assets_root())
        env = render.load_env(os.path.join(root, "os-image.env"))
        self.assertEqual(env["OS_VERSION"], "24.04.5")
        # All three payloads match their templates exactly. The
        # autoinstall drift was resolved 2026-11-29: the shipped
        # payload is a fresh render of the template (lv-root -1,
        # no separate data LV; v4/bios variants agree on layout).
        import io
        from contextlib import redirect_stdout
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = render.do_check(root, env)
        out = buf.getvalue()
        self.assertIn('ok         http/boot.ipxe', out)
        self.assertIn('ok         tftp/grub/grub.cfg', out)
        self.assertIn('ok         http/autoinstall/user-data', out)
        self.assertEqual(rc, 0)

    def test_render_then_check_is_clean_in_temp_tree(self):
        import shutil
        root = assets_root()
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            for rel in ["os-image.env", "templates/http/boot.ipxe.tmpl",
                        "templates/http/autoinstall/user-data.tmpl",
                        "templates/tftp/grub/grub.cfg.tmpl",
                        "http/boot.ipxe", "http/autoinstall/user-data",
                        "tftp/grub/grub.cfg"]:
                dst = tmp / rel
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(root / rel, dst)
            env = render.load_env(str(tmp / "os-image.env"))
            self.assertEqual(render.do_render(str(tmp), env), 0)
            self.assertEqual(render.do_check(str(tmp), env), 0)

    def test_render_roundtrip_and_unknown_placeholder(self):
        env = {"OS_VERSION": "1.2.3"}
        self.assertEqual(render.render_text("v={{OS_VERSION}}", env), "v=1.2.3")
        with self.assertRaises(SystemExit):
            render.render_text("{{NOPE}}", env)


class PostClaimProductDefaultsTests(unittest.TestCase):
    def test_defaults_point_into_repo(self):
        from freetalon.pairing.post_claim import Config
        cfg = Config()
        self.assertTrue(cfg.switch_driver.endswith("freetalon/fleet/switch_driver.py"))
        self.assertTrue(Path(cfg.switch_driver).is_file())
        self.assertTrue(cfg.console_source.endswith("freetalon/pairing/node_console.py"))
        self.assertTrue(Path(cfg.console_source).is_file())

    def test_operator_paths_derived_not_hardcoded(self):
        from freetalon.pairing import post_claim
        from freetalon.pairing.post_claim import Config
        cfg = Config()
        ws = Path.home() / "freetalon-workspace"
        self.assertEqual(cfg.store_path, str(ws / "pairing-store.json"))
        self.assertEqual(cfg.state_path, str(ws / "post-claim" / "state.json"))
        self.assertEqual(cfg.fleet_dir, str(ws / "fleet"))
        self.assertEqual(cfg.fleet_key, str(ws / "fleet-control-key"))
        self.assertEqual(cfg.staging_root, str(ws / "post-claim" / "staging"))
        self.assertEqual(
            cfg.nodes_yaml_path,
            str(ws / "provisioning" / "http" / "firstboot" / "nodes.yaml"),
        )
        self.assertEqual(cfg.switch_workdir, str(ws / "post-claim" / "switch-runs"))
        repo = Path(__file__).resolve().parent.parent
        self.assertEqual(cfg.repo_root, str(repo))
        self.assertEqual(cfg.switch_host, "")
        src = Path(post_claim.__file__).read_text()
        self.assertNotIn("/home/seeker", src)
        self.assertNotIn("192.168.1.131", src)

    def test_workspace_env_derives_unset_paths_explicit_wins(self):
        from freetalon.pairing.post_claim import Config
        cfg = Config.from_env(
            {
                "FREETALON_WORKSPACE": "/var/lib/freetalon/ws-x",
                "FREETALON_NODES_YAML": "/explicit/nodes.yaml",
            }
        )
        self.assertEqual(cfg.store_path, "/var/lib/freetalon/ws-x/pairing-store.json")
        self.assertEqual(cfg.fleet_dir, "/var/lib/freetalon/ws-x/fleet")
        self.assertEqual(cfg.fleet_key, "/var/lib/freetalon/ws-x/fleet-control-key")
        self.assertEqual(cfg.nodes_yaml_path, "/explicit/nodes.yaml")

    def test_explicit_env_overrides_byte_for_byte(self):
        from freetalon.pairing.post_claim import Config
        env = {
            "FREETALON_PAIRING_STORE_PATH": "/a/store.json",
            "FREETALON_POSTCLAIM_STATE_PATH": "/a/state.json",
            "FREETALON_FLEET_DIR": "/a/fleet",
            "FREETALON_FLEET_KEY_PATH": "/a/key",
            "FREETALON_REPO_ROOT": "/a/repo",
            "FREETALON_POSTCLAIM_STAGING": "/a/staging",
            "FREETALON_NODES_YAML": "/a/nodes.yaml",
            "FREETALON_SWITCH_HOST": "192.0.2.55",
            "FREETALON_SWITCH_WORKDIR": "/a/runs",
            "FREETALON_WORKSPACE": "/ignored-when-explicit",
        }
        cfg = Config.from_env(env)
        self.assertEqual(cfg.store_path, "/a/store.json")
        self.assertEqual(cfg.state_path, "/a/state.json")
        self.assertEqual(cfg.fleet_dir, "/a/fleet")
        self.assertEqual(cfg.fleet_key, "/a/key")
        self.assertEqual(cfg.repo_root, "/a/repo")
        self.assertEqual(cfg.staging_root, "/a/staging")
        self.assertEqual(cfg.nodes_yaml_path, "/a/nodes.yaml")
        self.assertEqual(cfg.switch_host, "192.0.2.55")
        self.assertEqual(cfg.switch_workdir, "/a/runs")

    def test_server_store_path_derived_and_explicit_wins(self):
        from freetalon.pairing.server import PairingServerConfig
        self.assertEqual(
            PairingServerConfig().store_path,
            str(Path.home() / "freetalon-workspace" / "pairing-store.json"),
        )
        self.assertEqual(
            PairingServerConfig.from_env(
                {"FREETALON_WORKSPACE": "/var/lib/freetalon/ws-x"}
            ).store_path,
            "/var/lib/freetalon/ws-x/pairing-store.json",
        )
        self.assertEqual(
            PairingServerConfig.from_env(
                {
                    "FREETALON_WORKSPACE": "/var/lib/freetalon/ws-x",
                    "FREETALON_PAIRING_STORE_PATH": "/explicit/store.json",
                }
            ).store_path,
            "/explicit/store.json",
        )

    def test_default_netplan_source_exists_in_repo(self):
        from freetalon.pairing.post_claim import Config
        cfg = Config()
        self.assertTrue(
            cfg.netplan_source.endswith(
                "freetalon/provisioning/assets/00-freetalon.yaml"
            )
        )
        self.assertTrue(Path(cfg.netplan_source).is_file())

    def test_pairing_contract_names_no_operator_absolute_path(self):
        # Remainder (b) closure: the pairing contract must state the
        # derived store default, never one operator's absolute path.
        repo = Path(__file__).resolve().parent.parent
        contract = (repo / "freetalon" / "pairing" / "CONTRACT.md").read_text()
        self.assertNotIn("/home/seeker", contract)
        self.assertIn("FREETALON_WORKSPACE", contract)
        self.assertIn("freetalon/provisioning/assets/DESIGN.md", contract)


class NodeKvmQemuTests(unittest.TestCase):
    """Node-product defects #2/#3 (2026-11-28): KVM + QEMU on nodes."""

    def _firstboot(self):
        return (assets_root() / "http/firstboot/firstboot.sh").read_text()

    def test_node_user_added_to_kvm_group(self):
        src = self._firstboot()
        self.assertIn("usermod -aG kvm node", src)
        self.assertIn("getent group kvm", src)

    def test_qemu_and_ovmf_in_firstboot_package_install(self):
        src = self._firstboot()
        install_lines = [ln for ln in src.splitlines() if "install -y" in ln]
        self.assertTrue(install_lines)
        joined = " ".join(install_lines)
        self.assertIn("qemu-system-x86", joined)
        self.assertIn("ovmf", joined)
        self.assertIn("docker.io", joined)
        # Installs go through the provisioning-interface apt proxy:
        # fleet-side apt has no path (defect #3 cause).
        self.assertIn("Acquire::http::Proxy", joined)


class VirtioInitrdTests(unittest.TestCase):
    """The virtio PXE initrd builder (queue #16).

    Fixture module trees mirror the real layout: modules.dep /
    modules.builtin under usr/lib/modules/<kver>/, .ko files at the
    depmap paths. The loadable fixture uses the dependency chain
    virtio_net actually carries on kernels where it is =m
    (net_failover + virtio_ring/virtio_pci via virtio), so the
    closure assertion is against real module names and paths.
    """

    KVER = "6.8.0-139-generic"
    DEPS = {
        "kernel/drivers/net/virtio_net.ko.zst": [
            "kernel/drivers/net/net_failover.ko.zst",
            "kernel/drivers/virtio/virtio.ko.zst",
            "kernel/drivers/virtio/virtio_ring.ko.zst",
        ],
        "kernel/drivers/net/net_failover.ko.zst": [
            "kernel/net/core/failover.ko.zst",
        ],
        "kernel/drivers/virtio/virtio.ko.zst": [],
        "kernel/drivers/virtio/virtio_ring.ko.zst": [],
        "kernel/net/core/failover.ko.zst": [],
    }

    def _tree(self, d, builtin=()):
        from freetalon.provisioning import virtio_initrd
        root = Path(d) / "usr" / "lib" / "modules" / self.KVER
        root.mkdir(parents=True)
        dep_lines = []
        for target, deps in self.DEPS.items():
            if virtio_initrd.module_name(target) in builtin:
                continue
            f = Path(d) / "usr" / "lib" / "modules" / self.KVER / target
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_bytes(b"fake-ko:" + target.encode())
            dep_lines.append(target + ": " + " ".join(deps))
        (root / "modules.dep").write_text("\n".join(dep_lines) + "\n")
        (root / "modules.builtin").write_text(
            "".join(self._builtin_path(n) + "\n" for n in builtin))
        return str(Path(d))

    def _builtin_path(self, name):
        for target in self.DEPS:
            from freetalon.provisioning import virtio_initrd
            if virtio_initrd.module_name(target) == name:
                return target
        raise AssertionError(name)

    def _stock(self, d):
        stock = Path(d) / "initrd"
        stock.write_bytes(b"070701-stock-padding-to-512".ljust(512, b"\0"))
        return str(stock)

    def test_loadable_closure_is_injected_into_built_initrd(self):
        from freetalon.provisioning import virtio_initrd
        with tempfile.TemporaryDirectory() as d:
            tree = self._tree(d)
            out = str(Path(d) / "initrd.virtio")
            man = str(Path(d) / "manifest.json")
            manifest = virtio_initrd.build(
                self._stock(d), tree, self.KVER, out, man)
            self.assertEqual(manifest["virtio_net"], "loadable")
            names = [m["name"] for m in manifest["modules"]]
            # Dependencies first, root last (load order).
            self.assertEqual(names[-1], "virtio_net")
            self.assertEqual(set(names), {
                "virtio_net", "net_failover", "failover",
                "virtio", "virtio_ring"})
            blob = Path(out).read_bytes()
            overlay_names = virtio_initrd.list_newc_names(
                blob, manifest["overlay_offset"])
            for target in self.DEPS:
                arc = f"usr/lib/modules/{self.KVER}/{target}"
                self.assertIn(arc, overlay_names)
            self.assertIn(virtio_initrd.OVERLAY_MANIFEST_PATH,
                          overlay_names)
            on_disk = __import__("json").loads(Path(man).read_text())
            self.assertEqual(on_disk["modules"], manifest["modules"])

    def test_builtin_kernel_is_proven_not_injected(self):
        from freetalon.provisioning import virtio_initrd
        with tempfile.TemporaryDirectory() as d:
            tree = self._tree(d, builtin=tuple(
                virtio_initrd.module_name(t) for t in self.DEPS))
            out = str(Path(d) / "initrd.virtio")
            man = str(Path(d) / "manifest.json")
            manifest = virtio_initrd.build(
                self._stock(d), tree, self.KVER, out, man)
            self.assertEqual(manifest["virtio_net"], "builtin")
            self.assertTrue(all(m["status"] == "builtin"
                                for m in manifest["modules"]))
            blob = Path(out).read_bytes()
            overlay_names = virtio_initrd.list_newc_names(
                blob, manifest["overlay_offset"])
            # No .ko payloads: the kernel image itself carries them.
            self.assertEqual(overlay_names,
                             [virtio_initrd.OVERLAY_MANIFEST_PATH])

    def test_missing_module_is_a_hard_error(self):
        from freetalon.provisioning import virtio_initrd
        with tempfile.TemporaryDirectory() as d:
            tree = self._tree(d)
            root = Path(tree) / "usr" / "lib" / "modules" / self.KVER
            (root / "modules.dep").write_text(
                "kernel/drivers/net/virtio_net.ko.zst: "
                "kernel/drivers/net/no_such_dep.ko.zst\n")
            with self.assertRaises(SystemExit):
                virtio_initrd.build(self._stock(d), tree, self.KVER,
                                    str(Path(d) / "o"),
                                    str(Path(d) / "m.json"))


if __name__ == "__main__":
    unittest.main()
