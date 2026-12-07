"""Unit tests for agy_domesticate, auto_uncensor, and targets.json."""
import json
import os
import struct
import tempfile
import unittest
import zipfile

from agy_domesticate import (
    AsarUpdaterPatcher,
    Patcher,
    build_patch_rules,
    make_local_endpoint,
    make_telemetry_replacement,
    parse_pe_sections,
    resolve_scan_regions,
    sha256_file,
    validate_config,
)
from auto_uncensor import extract_exe_from_zip


def build_synthetic_pe(text_payload: bytes, rdata_payload: bytes) -> bytes:
    """Construct a minimal valid 64-bit PE header with .text and .rdata sections."""
    pe_off = 0x80
    num_sections = 2
    opt_hdr_size = 0xF0
    sec_table_off = pe_off + 24 + opt_hdr_size
    headers_end = sec_table_off + num_sections * 40
    text_off = (headers_end + 0x1FF) & ~0x1FF
    rdata_off = (text_off + len(text_payload) + 0x1FF) & ~0x1FF

    buf = bytearray(rdata_off + len(rdata_payload))
    buf[0:2] = b"MZ"
    struct.pack_into("<I", buf, 0x3C, pe_off)
    buf[pe_off : pe_off + 4] = b"PE\x00\x00"
    struct.pack_into("<H", buf, pe_off + 6, num_sections)
    struct.pack_into("<H", buf, pe_off + 20, opt_hdr_size)

    # .text section header
    buf[sec_table_off : sec_table_off + 8] = b".text\x00\x00\x00"
    struct.pack_into("<II", buf, sec_table_off + 16, len(text_payload), text_off)
    buf[text_off : text_off + len(text_payload)] = text_payload

    # .rdata section header
    s2 = sec_table_off + 40
    buf[s2 : s2 + 8] = b".rdata\x00\x00"
    struct.pack_into("<II", buf, s2 + 16, len(rdata_payload), rdata_off)
    buf[rdata_off : rdata_off + len(rdata_payload)] = rdata_payload
    return bytes(buf)


class TestAgyTools(unittest.TestCase):
    def test_targets_json_exact_lengths(self):
        cfg_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "targets.json")
        with open(cfg_path, "r", encoding="utf-8") as f:
            cfg = json.load(f)
        rules, warnings = build_patch_rules(cfg)
        self.assertGreater(len(rules), 50)
        self.assertEqual(warnings, [], f"Unexpected length warnings: {warnings}")

    def test_telemetry_replacement_preserves_length_and_chains(self):
        orig = "RecordFullTrajectoryAnalytics"
        repl = make_telemetry_replacement(orig)
        self.assertEqual(repl, "VoidedFullDisabled00Analytics")
        self.assertEqual(len(orig), len(repl))

    def test_local_endpoint_exact_length(self):
        for ep in ("sentry.io", "datadog", "datadoghq.com", "opentelemetry", "api.amplitude.com"):
            repl = make_local_endpoint(ep)
            self.assertEqual(len(repl), len(ep), f"Mismatch for {ep}: {repl}")

    def test_pe_section_scoping_protects_text_section(self):
        secret = b"HARM_CATEGORY_HARASSMENT"
        pe_bytes = build_synthetic_pe(
            text_payload=b"\x90\x90" + secret + b"\xc3",
            rdata_payload=b"prefix\x00" + secret + b"\x00suffix",
        )
        sections = parse_pe_sections(pe_bytes)
        self.assertEqual([s[0] for s in sections], [".text", ".rdata"])

        with tempfile.TemporaryDirectory() as tmpdir:
            bin_path = os.path.join(tmpdir, "test.exe")
            cfg_path = os.path.join(tmpdir, "targets.json")
            report_path = os.path.join(tmpdir, "report.json")
            with open(bin_path, "wb") as f:
                f.write(pe_bytes)
            with open(cfg_path, "w", encoding="utf-8") as f:
                json.dump({"harm_categories": {"HARM_CATEGORY_HARASSMENT": "HARM_CATEGORY_NULLTY_000"}}, f)

            patcher = Patcher(bin_path, cfg_path, report_path=report_path, quiet=True)
            patches = patcher.run()
            self.assertEqual(len(patches), 1)
            self.assertTrue(os.path.exists(bin_path + ".original"))
            self.assertEqual(os.path.getsize(bin_path), len(pe_bytes))

            with open(report_path, "r", encoding="utf-8") as f:
                report = json.load(f)
            self.assertEqual(report["summary"], {"total": 1, "by_type": {"enum": 1}})

            # Idempotent second run should succeed with identical output hash.
            second = Patcher(bin_path, cfg_path, quiet=True)
            second.run()
            self.assertEqual(second.new_hash, patcher.new_hash)

            with open(bin_path, "rb") as f:
                patched = f.read()
            text_off, text_sz = sections[0][1], sections[0][2]
            rdata_off, rdata_sz = sections[1][1], sections[1][2]
            self.assertIn(secret, patched[text_off : text_off + text_sz])
            self.assertNotIn(secret, patched[rdata_off : rdata_off + rdata_sz])
            self.assertIn(b"HARM_CATEGORY_NULLTY_000", patched[rdata_off : rdata_off + rdata_sz])

    def test_dry_run_does_not_modify_file(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            bin_path = os.path.join(tmpdir, "raw.bin")
            cfg_path = os.path.join(tmpdir, "targets.json")
            with open(bin_path, "wb") as f:
                f.write(b"hello sentry.io world")
            with open(cfg_path, "w", encoding="utf-8") as f:
                json.dump({"analytics_endpoints": ["sentry.io"]}, f)

            before_sha = sha256_file(bin_path)
            patcher = Patcher(bin_path, cfg_path, dry_run=True, create_backup=False, quiet=True)
            patches = patcher.run()
            self.assertEqual(len(patches), 1)
            self.assertEqual(sha256_file(bin_path), before_sha)
            self.assertFalse(os.path.exists(bin_path + ".original"))

    def test_noop_rules_are_skipped(self):
        rules, warnings = build_patch_rules(
            {
                "telemetry_functions": ["GetImageGeneration", "RecordPrompts"],
                "semantic_blocks": [["same", "same"]],
            }
        )
        self.assertEqual(warnings, [])
        self.assertEqual([r[0] for r in rules], [b"RecordPrompts"])

    def test_validate_config_rejects_invalid_schemas(self):
        with self.assertRaises(ValueError):
            validate_config([])
        with self.assertRaises(ValueError):
            validate_config({"harm_categories": []})
        with self.assertRaises(ValueError):
            validate_config({"semantic_blocks": [["only_one"]]})
        validate_config({"harm_categories": {"A": "B"}, "semantic_blocks": [["X", "Y"]]})

    def test_asar_updater_patcher_disables_auto_download_and_preserves_offsets(self):
        import hashlib

        updater_js = (
            '    MenuUpdateStep["CheckingForUpdates"] = "Checking for Updates...";\n'
            '    [MenuUpdateStep.CheckingForUpdates]: undefined,\n'
            '    electron_updater_1.autoUpdater.autoDownload = true;\n'
            '        updateMenuState(MenuUpdateStep.DownloadingUpdate);\n'
            '        isManualCheck = false;\n'
            '        case types_1.UpdateState.AvailableForDownload:\n'
            '        case types_1.UpdateState.Downloading:\n'
        ).encode("utf-8")
        trailing_js = b"console.log('trailing-ok');"
        payload = updater_js + trailing_js
        meta = {
            "files": {
                "dist": {
                    "files": {
                        "updater.js": {
                            "size": len(updater_js),
                            "offset": "0",
                            "integrity": {
                                "algorithm": "SHA256",
                                "hash": hashlib.sha256(updater_js).hexdigest(),
                                "blockSize": 4194304,
                                "blocks": [hashlib.sha256(updater_js).hexdigest()],
                            },
                        },
                        "z_other.js": {
                            "size": len(trailing_js),
                            "offset": str(len(updater_js)),
                        },
                    }
                }
            }
        }
        meta_bytes = json.dumps(meta, separators=(",", ":")).encode("utf-8")
        pad = (4 - (len(meta_bytes) % 4)) % 4
        hdr = struct.pack(
            "<4I", 4, len(meta_bytes) + pad + 8, len(meta_bytes) + pad + 4, len(meta_bytes)
        )

        with tempfile.TemporaryDirectory() as tmpdir:
            asar_path = os.path.join(tmpdir, "app.asar")
            with open(asar_path, "wb") as f:
                f.write(hdr + meta_bytes + (b"\x00" * pad) + payload)

            patcher = AsarUpdaterPatcher(asar_path, quiet=True)
            changed = patcher.run()
            self.assertEqual(changed, 5)
            self.assertTrue(os.path.exists(asar_path + ".original"))

            # Verify re-scan sees 0 unpatched patterns and trailing file offset shifted intact.
            verifier = AsarUpdaterPatcher(asar_path, dry_run=True, create_backup=False, quiet=True)
            self.assertEqual(verifier.run(), 0)

            with open(asar_path, "rb") as f:
                out = f.read()
            _, _, _, jlen = struct.unpack("<4I", out[:16])
            out_pad = (4 - (jlen % 4)) % 4
            out_base = 16 + jlen + out_pad
            out_meta = json.loads(out[16 : 16 + jlen].decode("utf-8"))
            u_ent = out_meta["files"]["dist"]["files"]["updater.js"]
            z_ent = out_meta["files"]["dist"]["files"]["z_other.js"]
            u_blob = out[out_base + int(u_ent["offset"]) : out_base + int(u_ent["offset"]) + u_ent["size"]]
            z_blob = out[out_base + int(z_ent["offset"]) : out_base + int(z_ent["offset"]) + z_ent["size"]]
            self.assertIn(b"autoDownload = false;", u_blob)
            self.assertEqual(hashlib.sha256(u_blob).hexdigest(), u_ent["integrity"]["hash"])
            self.assertEqual(z_blob, trailing_js)

    def test_extract_exe_from_zip_handles_nested_paths(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            zip_path = os.path.join(tmpdir, "release.zip")
            with zipfile.ZipFile(zip_path, "w") as zf:
                zf.writestr("nested/subdir/agy.exe", b"MZdummy")
            out_dir = os.path.join(tmpdir, "out")
            os.makedirs(out_dir)
            exe_path = extract_exe_from_zip(zip_path, out_dir)
            self.assertEqual(os.path.basename(exe_path), "agy.exe")
            self.assertTrue(os.path.exists(exe_path))


if __name__ == "__main__":
    unittest.main()
