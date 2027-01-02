"""Hermetic unit tests for scripts/check_trusted_dependencies.py.

Verifies every trusted-dependency policy check (requirements hash pinning,
docker-compose image pinning, Dockerfile FROM digest pinning, installer and
orchestrator source token guards, and CLI exit codes) against isolated
TemporaryDirectory fixtures without touching live repo files.
"""

from __future__ import annotations

import contextlib
import importlib.util
import io
import tempfile
import unittest
from pathlib import Path
from unittest import mock

_SCRIPT_PATH = (
    Path(__file__).resolve().parents[1] / "scripts" / "check_trusted_dependencies.py"
)


def _load_module():
    spec = importlib.util.spec_from_file_location(
        "check_trusted_dependencies_under_test", _SCRIPT_PATH
    )
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


_MOD = _load_module()

_SHA_A = "a" * 64
_SHA_B = "b" * 64
_VALID_REQ = (
    "# Pinned runtime deps\n"
    "\n"
    f"PyYAML==6.0.2 \\\n"
    f"    --hash=sha256:{_SHA_A} \\\n"
    f"    --hash=sha256:{_SHA_B}\n"
    f"httpx[http2]==0.27.2 --hash=sha256:{_SHA_A}\n"
)
_VALID_COMPOSE = (
    "services:\n"
    "  ollama:\n"
    f"    image: ollama/ollama@sha256:{_SHA_A}\n"
    "  worker:\n"
    "    image: trusted-python-base:2026-12-01\n"
    "  browser:\n"
    "    image: freetalon-claw-browser:2026-12-01\n"
)
_VALID_DOCKERFILE = (
    f"FROM python:3.12-slim@sha256:{_SHA_A} AS builder\n"
    "RUN echo ok\n"
    f"FROM python:3.12-slim@sha256:{_SHA_B}\n"
)
_VALID_INSTALLER = (
    'BASE_IMAGE = "trusted-python-base:2026-12-01"\n'
    f'OLLAMA_IMAGE = "ollama/ollama@sha256:{_SHA_A}"\n'
)
_VALID_ORCHESTRATOR = (
    'TRUSTED_IMAGE = "trusted-python-base:2026-12-01"\n'
    'BROWSER_CLAW_IMAGE = "freetalon-claw-browser:2026-12-01"\n'
)


class TestCheckTrustedDependencies(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.req = self.root / "requirements.txt"
        self.compose = self.root / "docker-compose.yml"
        self.installer = self.root / "installer.py"
        self.orchestrator = self.root / "orchestrator.py"
        self.df_base = self.root / "Dockerfile.trusted-base"
        self.df_browser = self.root / "Dockerfile.claw-browser"

        self.req.write_text(_VALID_REQ, encoding="utf-8")
        self.compose.write_text(_VALID_COMPOSE, encoding="utf-8")
        self.installer.write_text(_VALID_INSTALLER, encoding="utf-8")
        self.orchestrator.write_text(_VALID_ORCHESTRATOR, encoding="utf-8")
        self.df_base.write_text(_VALID_DOCKERFILE, encoding="utf-8")
        self.df_browser.write_text(_VALID_DOCKERFILE, encoding="utf-8")

    @contextlib.contextmanager
    def _patched_paths(self):
        with (
            mock.patch.object(_MOD, "REQUIREMENTS", self.req),
            mock.patch.object(_MOD, "COMPOSE", self.compose),
            mock.patch.object(_MOD, "INSTALLER", self.installer),
            mock.patch.object(_MOD, "ORCHESTRATOR", self.orchestrator),
            mock.patch.object(
                _MOD, "DOCKERFILES", [self.df_base, self.df_browser]
            ),
        ):
            yield

    # ------------------------------------------------------------------
    # _check_requirements
    # ------------------------------------------------------------------

    def test_requirements_valid_multiline_and_extras(self) -> None:
        errors: list[str] = []
        with self._patched_paths():
            _MOD._check_requirements(errors)
        self.assertEqual(errors, [])

    def test_requirements_empty_or_comments_only_fails(self) -> None:
        self.req.write_text("# comment only\n\n   \n", encoding="utf-8")
        errors: list[str] = []
        with self._patched_paths():
            _MOD._check_requirements(errors)
        self.assertEqual(errors, ["requirements.txt has no dependencies"])

    def test_requirements_unpinned_range_and_missing_hash_fail(self) -> None:
        self.req.write_text(
            "requests>=2.31.0\n"
            "pydantic==2.9.2\n"
            f"short-hash==1.0.0 --hash=sha256:{'a' * 63}\n",
            encoding="utf-8",
        )
        errors: list[str] = []
        with self._patched_paths():
            _MOD._check_requirements(errors)
        self.assertTrue(
            any("not strictly pinned" in e and "requests>=2.31.0" in e for e in errors)
        )
        self.assertTrue(
            any("missing exact format/hash" in e and "pydantic==2.9.2" in e for e in errors)
        )
        self.assertTrue(
            any("missing exact format/hash" in e and "short-hash==1.0.0" in e for e in errors)
        )

    def test_requirements_trailing_backslash_still_validated(self) -> None:
        self.req.write_text(
            f"click==8.1.7 --hash=sha256:{_SHA_A} \\\n",
            encoding="utf-8",
        )
        errors: list[str] = []
        with self._patched_paths():
            _MOD._check_requirements(errors)
        self.assertEqual(errors, [])

    # ------------------------------------------------------------------
    # _image_is_allowed & _check_compose
    # ------------------------------------------------------------------

    def test_image_is_allowed_rules(self) -> None:
        self.assertTrue(_MOD._image_is_allowed(f"python:3.12@sha256:{_SHA_A}"))
        self.assertTrue(_MOD._image_is_allowed("trusted-python-base:2026-12-01"))
        self.assertTrue(_MOD._image_is_allowed("freetalon-claw-browser:v1"))
        self.assertFalse(_MOD._image_is_allowed("trusted-python-base:latest"))
        self.assertFalse(_MOD._image_is_allowed("freetalon-claw-browser:latest"))
        self.assertFalse(_MOD._image_is_allowed("ollama/ollama:0.5.0"))
        self.assertFalse(_MOD._image_is_allowed("python:3.12-slim"))

    def test_compose_valid_services_pass(self) -> None:
        errors: list[str] = []
        with self._patched_paths():
            _MOD._check_compose(errors)
        self.assertEqual(errors, [])

    def test_compose_missing_floating_and_unpinned_images_fail(self) -> None:
        self.compose.write_text(
            "services:\n"
            "  no_img:\n"
            "    build: .\n"
            "  floating:\n"
            "    image: ollama/ollama:latest\n"
            "  unpinned:\n"
            "    image: redis:7.2-alpine\n"
            "  digest_latest:\n"
            f"    image: ollama/ollama:latest@sha256:{_SHA_A}\n",
            encoding="utf-8",
        )
        errors: list[str] = []
        with self._patched_paths():
            _MOD._check_compose(errors)
        self.assertTrue(any("no_img has no image field" in e for e in errors))
        self.assertTrue(any("floating uses floating latest tag" in e for e in errors))
        self.assertTrue(any("unpinned image is not digest/version pinned" in e for e in errors))
        self.assertFalse(any("digest_latest" in e for e in errors))

    # ------------------------------------------------------------------
    # _check_dockerfiles
    # ------------------------------------------------------------------

    def test_dockerfiles_detect_unpinned_from_in_multistage(self) -> None:
        self.df_browser.write_text(
            f"FROM python:3.12-slim@sha256:{_SHA_A} AS stage1\n"
            "FROM debian:bookworm-slim\n",
            encoding="utf-8",
        )
        errors: list[str] = []
        with self._patched_paths():
            _MOD._check_dockerfiles(errors)
        self.assertEqual(len(errors), 1)
        self.assertIn("Dockerfile.claw-browser", errors[0])
        self.assertIn("debian:bookworm-slim", errors[0])

    # ------------------------------------------------------------------
    # _check_source_files
    # ------------------------------------------------------------------

    def test_source_files_detect_all_banned_tokens_and_unversioned_constants(
        self,
    ) -> None:
        self.installer.write_text(
            'A = "ollama/ollama:latest"\n'
            'B = "ollama/ollama:rocm"\n'
            'C = "trusted-python-base"\n'
            'D = "freetalon-claw-browser"\n',
            encoding="utf-8",
        )
        self.orchestrator.write_text(
            'TRUSTED_IMAGE = "trusted-python-base"\n'
            'BROWSER_CLAW_IMAGE = "freetalon-claw-browser"\n',
            encoding="utf-8",
        )
        errors: list[str] = []
        with self._patched_paths():
            _MOD._check_source_files(errors)
        self.assertEqual(len(errors), 6)
        self.assertTrue(any("ollama/ollama:latest" in e for e in errors))
        self.assertTrue(any("ollama/ollama:rocm" in e for e in errors))
        self.assertTrue(any("installer.py" in e and "trusted-python-base" in e for e in errors))
        self.assertTrue(any("installer.py" in e and "freetalon-claw-browser" in e for e in errors))
        self.assertTrue(any("orchestrator.py" in e and "trusted-python-base" in e for e in errors))
        self.assertTrue(any("orchestrator.py" in e and "freetalon-claw-browser" in e for e in errors))

    # ------------------------------------------------------------------
    # main() exit code & output
    # ------------------------------------------------------------------

    def test_main_returns_zero_on_clean_fixtures(self) -> None:
        buf = io.StringIO()
        with self._patched_paths(), contextlib.redirect_stdout(buf):
            rc = _MOD.main()
        self.assertEqual(rc, 0)
        self.assertIn("Trusted dependency policy checks passed.", buf.getvalue())

    def test_main_returns_one_and_prints_errors_on_violation(self) -> None:
        self.df_base.write_text("FROM python:3.12\n", encoding="utf-8")
        buf = io.StringIO()
        with self._patched_paths(), contextlib.redirect_stdout(buf):
            rc = _MOD.main()
        self.assertEqual(rc, 1)
        out = buf.getvalue()
        self.assertIn("ERROR:", out)
        self.assertIn("Dockerfile.trusted-base", out)


if __name__ == "__main__":
    unittest.main()
