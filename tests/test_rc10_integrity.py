"""Verify release pins using the shipped inputs, separate from synthetic installer fixtures."""
import hashlib
import io
import json
from pathlib import Path
import runpy
import sys
import tempfile
from unittest import TestCase
from unittest.mock import patch
from zipfile import ZipFile

import test_stable_connector_setup as fixtures


setup = fixtures.setup
ROOT = Path(__file__).resolve().parents[1]
CONNECTOR = {"mcp_server.py": "__main__.py", "client.py": "client.py", "LICENSE": "LICENSE"}


def expected_hash(paths):
    rows = [path.name.encode("ascii") + b"\0" +
            hashlib.sha256(path.read_bytes().replace(b"\r\n", b"\n")).digest() for path in paths]
    return hashlib.sha256(b"".join(sorted(rows))).hexdigest()


class IntegrityTests(TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.mo2 = self.home / "Fixture MO2"
        (self.mo2 / "plugins/plugin_python").mkdir(parents=True)
        (self.mo2 / "ModOrganizer.exe").touch()
        self.config = self.home / "settings/config.json"
        self.source = self.home / "release"
        self.component = self.source / "mo2_codex_bridge"

    def copy_release(self, endings=None):
        self.component.mkdir(parents=True, exist_ok=True)
        for folder, names in ((self.component, setup.REQUIRED), (self.source, CONNECTOR)):
            for name in names:
                path = folder / name
                raw = (ROOT / path.relative_to(self.source)).read_bytes()
                if endings is not None:
                    raw = raw.replace(b"\r\n", b"\n").replace(b"\n", endings)
                path.write_bytes(raw)

    def test_setup_loads_without_importing_unchecked_runtime_and_pins_exact_release(self):
        with patch.dict(sys.modules, {"mo2_codex_bridge": None, "mo2_codex_bridge.common": None}):
            installer = runpy.run_path(str(ROOT / "setup.py"))
        self.assertEqual(installer["VERSION"], json.loads((ROOT / "RELEASE.json").read_bytes())["version"])
        component = ROOT / "mo2_codex_bridge"
        self.assertEqual(installer["COMPONENT_SHA256"], expected_hash(component.glob("*.py")))
        self.assertEqual(installer["CONNECTOR_SHA256"], expected_hash(ROOT / name for name in CONNECTOR))
        payload = setup.source_payload(ROOT)
        blob = setup.connector_payload(self.mo2, ROOT, payload)
        self.assertEqual(setup.connector_version(blob, self.mo2), setup.VERSION)

    def test_git_line_endings_allowed_but_receipts_keep_exact_bytes(self):
        for ending in (b"\n", b"\r\n"):
            with self.subTest(ending=ending):
                self.copy_release(ending)
                payload = setup.source_payload(self.source)
                blob = setup.connector_payload(self.mo2, self.source, payload)
                with ZipFile(io.BytesIO(blob)) as archive:
                    record = json.loads(archive.read(setup.CONNECTOR_RECORD))
                    for member, raw in payload.items():
                        expected = (self.component / member).read_bytes()
                        self.assertEqual(raw, expected)
                        name = "mo2_codex_bridge/" + member
                        if member in {"__init__.py", "common.py"}:
                            self.assertEqual(archive.read(name), expected)
                            self.assertEqual(record["files"][name], hashlib.sha256(expected).hexdigest())
                        else:
                            self.assertNotIn(name, archive.namelist())
                            self.assertNotIn(name, record["files"])
                    for name, member in CONNECTOR.items():
                        expected = (self.source / name).read_bytes()
                        self.assertEqual(archive.read(member), expected)
                        self.assertEqual(record["files"][member], hashlib.sha256(expected).hexdigest())
                self.assertEqual(setup.connector_version(blob, self.mo2), setup.VERSION)

    def test_same_version_mixed_files_stop_before_component_or_connector_changes(self):
        self.copy_release()
        with patch.object(setup, "ensure_mo2_closed"):
            setup.install_with_connector(self.mo2, self.source, self.config)
            roots = self.mo2, self.config.parent

            def state():
                return {p: p.read_bytes() if p.is_file() else None for root in roots for p in root.rglob("*")}

            before = state()
            for name in ("plugin.py", "common.py", *CONNECTOR):
                with self.subTest(name=name):
                    path = (self.source if name in CONNECTOR else self.component) / name
                    original = path.read_bytes()
                    other = (b"# earlier plugin with the expected name\n" if name == "plugin.py"
                             else original + b"\n# unrelated revision\n")
                    path.write_bytes(other)
                    with (patch.object(setup, "connector_install_lock", side_effect=AssertionError),
                          self.assertRaisesRegex(ValueError, "do not match this release")):
                        setup.install_with_connector(self.mo2, self.source, self.config)
                    if name not in CONNECTOR:
                        with self.assertRaisesRegex(ValueError, "do not match this release"):
                            setup.install(self.mo2, self.source)
                    self.assertEqual(state(), before)
                    path.write_bytes(original)

    def test_passing_replaced_payload_cannot_bypass_component_pin(self):
        payload = setup.source_payload(ROOT)
        payload["plugin.py"], payload["transport.py"] = payload["transport.py"], payload["plugin.py"]
        with self.assertRaisesRegex(ValueError, "do not match this release"):
            setup.connector_payload(self.mo2, ROOT, payload)
        with self.assertRaisesRegex(ValueError, "do not match this release"):
            setup.install(self.mo2, ROOT, check_closed=lambda: None, payload=payload)
        self.assertEqual({p.name for p in (self.mo2 / "plugins").iterdir()}, {"plugin_python"})
