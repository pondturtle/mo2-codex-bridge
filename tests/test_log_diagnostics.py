"""Offline active-instance diagnostics and synthetic privacy cases."""
import json
import os
from pathlib import Path
import sys
import tempfile
import types
import unittest
from unittest.mock import patch

from mo2_codex_bridge import log_diagnostics, nexus_archive
from mo2_codex_bridge.operations import Operations


_PREFIX = "[2026-01-15 13:40:27.003 I] "


def record(message):
    return _PREFIX + message + "\n"


class LogDiagnosticsTests(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.root = Path(work.name)
        self.instance = self.root / "active-instance"
        self.log_dir = self.instance / "logs"
        self.log_dir.mkdir(parents=True)
        self.log = self.log_dir / "mo_interface.log"
        self.bridge = self.root / "bridge" / "plugins" / "data" / "mo2_codex_bridge"
        # This is the wrong root used by the previous implementation.
        old_log_dir = self.bridge.parents[2] / "logs"
        old_log_dir.mkdir(parents=True)
        (old_log_dir / "mo_interface.log").write_text(record("wrong instance"), encoding="utf-8")

    def write(self, *messages):
        self.log.write_bytes("".join(record(message) for message in messages).encode("utf-8"))

    def read(self, lines=50):
        with patch.object(log_diagnostics, "_instance_directory", return_value=str(self.instance)):
            return log_diagnostics.read_diagnostic_log(lines)

    def test_reads_the_current_qt_instance_property_at_request_time(self):
        self.write("active instance one")
        next_instance = self.root / "second-instance"
        next_log_dir = next_instance / "logs"
        next_log_dir.mkdir(parents=True)
        (next_log_dir / "mo_interface.log").write_text(record("active instance two"), encoding="utf-8")
        application = types.SimpleNamespace()
        application.property = lambda name: str(self.instance) if name == "dataPath" else None
        qtcore = types.ModuleType("PyQt6.QtCore")
        qtcore.QCoreApplication = types.SimpleNamespace(instance=lambda: application)
        qt = types.ModuleType("PyQt6")
        qt.QtCore = qtcore
        with patch.dict(sys.modules, {"PyQt6": qt, "PyQt6.QtCore": qtcore}):
            ops = Operations(object(), object(), self.bridge, lambda: None)
            result = ops.dispatch("logs", {"lines": 2})
            self.assertEqual(result, {"log": "mo_interface.log", "status": "ok",
                                      "lines": [record("active instance one").rstrip()]})
            application.property = lambda name: str(next_instance) if name == "dataPath" else None
            current = ops.dispatch("logs", {})
            self.assertEqual(current["lines"], [record("active instance two").rstrip()])

    def test_unknown_instance_does_not_fall_back_to_the_bridge_folder(self):
        for missing in (None, "", 1):
            with self.subTest(missing=missing), patch.object(log_diagnostics, "_instance_directory", return_value=missing):
                self.assertEqual(log_diagnostics.read_diagnostic_log(),
                                 {"log": None, "lines": [], "status": "instance_unavailable"})

    def test_exact_native_log_is_used_and_other_logs_are_not_enumerated(self):
        for name in ("mo_interface.secret.log", "mo_interface_2.log", "usvfs-2026.log"):
            (self.log_dir / name).write_text(record("wrong log"), encoding="utf-8")
        self.assertEqual(self.read(), {"log": None, "lines": [], "status": "no_log"})
        self.write("chosen")
        self.assertEqual(self.read()["lines"], [record("chosen").rstrip()])

    def test_linked_or_nonregular_leaf_is_refused(self):
        self.log.mkdir()
        self.assertEqual(self.read(), {"log": None, "lines": [], "status": "unavailable"})
        self.log.rmdir()
        secret = self.root / "other-file"
        secret.write_text(record("outside log body"), encoding="utf-8")
        os.link(secret, self.log)
        self.assertEqual(self.read(), {"log": None, "lines": [], "status": "unavailable"})

    def test_reparse_directory_cannot_supply_a_log(self):
        self.write("reparse destination")
        ordinary_lstat = Path.lstat

        def fake_lstat(path, *args, **kwargs):
            value = ordinary_lstat(path, *args, **kwargs)
            if path == self.log_dir:
                return types.SimpleNamespace(st_mode=value.st_mode, st_file_attributes=0x400)
            return value

        with patch.object(Path, "lstat", fake_lstat):
            self.assertEqual(self.read(), {"log": None, "lines": [], "status": "unavailable"})

    def test_relative_instance_path_is_refused(self):
        with patch.object(log_diagnostics, "_instance_directory", return_value="../unproved"):
            self.assertEqual(log_diagnostics.read_diagnostic_log(),
                             {"log": None, "lines": [], "status": "unavailable"})

    def test_replacement_after_lstat_is_refused_before_releasing_content(self):
        self.write("original content")
        replaced = self.log.with_suffix(".previous")
        original_open = log_diagnostics._read_handle

        def replace_before_open(path, *, share_write):
            path.replace(replaced)
            self.write("replacement must not be returned")
            return original_open(path, share_write=share_write)

        with patch.object(log_diagnostics, "_read_handle", replace_before_open):
            self.assertEqual(self.read(), {"log": None, "lines": [], "status": "unavailable"})

    def test_can_read_a_complete_record_while_the_logger_holds_the_file(self):
        with self.log.open("ab") as writer:
            writer.write(record("safe complete record").encode("utf-8"))
            writer.flush()
            self.assertEqual(self.read()["lines"], [record("safe complete record").rstrip()])
            if os.name == "nt":
                with self.assertRaises(OSError):
                    os.close(nexus_archive._read_handle(self.log))

    def test_signed_links_and_encoded_variants_are_omitted_completely(self):
        sentinel = "synthetic-sensitive"
        literals = [
            f"download requested: nxm://game/mods/5/files/9?key={sentinel}&expires=20&user_id=12",
            f"https://fixtures.invalid/archive?X-Amz-Signature={sentinel}",
            f"h Tt Ps:\\\\fixtures.invalid\\path?unknown={sentinel}",
            f"nXm%253a%252f%252ffixtures.invalid%252f{sentinel}",
            f"https&colon;&sol;&sol;fixtures.invalid/{sentinel}",
            f"nxm\\u003a\\/\\/fixtures.invalid\\x2f{sentinel}",
            f"fixtures.nexusmods.com/path?X-Goog-Credential={sentinel}",
            f"//fixtures.invalid/file?other={sentinel}",
            f"download refused with signature : {sentinel}",
            f"download refused with \"sig\": \"{sentinel}\"",
            f"author details fixtures+case@fixtures.invalid {sentinel}",
        ]
        self.write("previous ordinary record", *literals, "next ordinary record")
        result = self.read()
        self.assertNotIn(sentinel, json.dumps(result))
        self.assertEqual(result["lines"], [record("previous ordinary record").rstrip()]
                         + ["[private line omitted]"] * len(literals) + [record("next ordinary record").rstrip()])

    def test_credentials_with_mixed_separators_and_path_records_are_omitted(self):
        sentinel = "marker-fixture"
        messages = [
            f'A%50i-K_e y : "{sentinel}"',
            f"authorization : Bearer {sentinel}",
            f"Session%5FId {sentinel}",
            f"Set.Cookie={sentinel}",
            f"--token {sentinel}",
            f"password {sentinel}",
            f"secret= {sentinel}",
            f"command line: launcher --other {sentinel}",
            f"selected a profile from C:\\Users\\fixture\\{sentinel}",
            f"native status at \\\\fixture\\{sentinel}",
            f"native status at C:\\x64\\{sentinel}",
            f"native status at /instances/fixture/{sentinel}",
            f"native status at ./{sentinel}",
            f"native status at profiles\\{sentinel}",
        ]
        self.write(*messages)
        result = self.read()
        self.assertNotIn(sentinel, json.dumps(result))
        self.assertEqual(result["lines"], ["[private line omitted]"] * len(messages))

    def test_unframed_continuations_and_unterminated_records_are_withheld(self):
        payload = (record("Authorization: next line value") + "short split secret\n"
                   + "another continuation\n" + record("allowed after a private record")
                   + _PREFIX + "framed but still incomplete")
        self.log.write_bytes(payload.encode("utf-8"))
        self.assertEqual(self.read()["lines"], ["[private line omitted]",
                                                record("allowed after a private record").rstrip()])

    def test_tailed_partial_prefix_is_withheld_even_if_mimics_a_timestamp(self):
        suffix = (record("suffix of cut sensitive record") + record("last complete record")).encode("utf-8")
        self.log.write_bytes(b"leading bytes that must be skipped" + suffix)
        with patch.object(log_diagnostics, "_MAX_BYTES", len(suffix)):
            self.assertEqual(self.read()["lines"], [record("last complete record").rstrip()])

    def test_line_and_response_limits_do_not_return_private_fragments(self):
        self.write(*[f"event {row}" for row in range(210)], "x" * 2100, "last")
        result = self.read("10000000")
        self.assertEqual(len(result["lines"]), 200)
        self.assertEqual(result["lines"][:1], [record("event 12").rstrip()])
        self.assertEqual(result["lines"][-2:], ["[private line omitted]", record("last").rstrip()])
        self.assertEqual(self.read(0)["lines"], [record("last").rstrip()])

    def test_invalid_log_line_count_and_unreadable_paths_do_not_echo_inputs(self):
        with self.assertRaisesRegex(ValueError, "^Log line count must be an integer$"):
            self.read("synthetic credential that must not be echoed")
        self.write("record unavailable")
        with patch.object(log_diagnostics, "_read_handle", side_effect=OSError("private fixture path")):
            self.assertEqual(self.read(), {"log": None, "lines": [], "status": "unavailable"})

    def test_control_characters_and_opaque_values_are_omitted(self):
        self.write("raw \0 value", "marker%0Dencoded controls", "large " + ("a9Xz" * 10),
                   "break\u200bwithin a line", "healthy event")
        self.assertEqual(self.read()["lines"], ["[private line omitted]"] * 4 + [record("healthy event").rstrip()])
