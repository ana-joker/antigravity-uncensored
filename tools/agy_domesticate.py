"""
AGY DOMESTICATION ENGINE — PE-aware, single-pass exact-match binary patcher.
Reads a target binary + JSON config, applies byte-precision patches
in-place with same-length content to preserve binary integrity.

Usage:
    python agy_domesticate.py <binary_path> [config_path] [options]
"""
import argparse
import hashlib
import json
import os
import re
import shutil
import struct
import sys
from typing import Dict, List, Optional, Sequence, Tuple

TARGET_SECTIONS = (".rdata",)


def sha256_file(path: str) -> str:
    """Compute SHA-256 hex digest of a file in 1 MiB chunks."""
    digest = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            chunk = f.read(1024 * 1024)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def parse_pe_sections(
    data: bytes, total_size: Optional[int] = None
) -> List[Tuple[str, int, int]]:
    """Return list of (section_name, raw_offset, raw_size) for a PE binary."""
    limit = len(data) if total_size is None else total_size
    if len(data) < 0x40 or data[:2] != b"MZ":
        return []
    pe_offset = struct.unpack_from("<I", data, 0x3C)[0]
    if pe_offset + 24 > len(data) or data[pe_offset : pe_offset + 4] != b"PE\x00\x00":
        return []
    num_sections = struct.unpack_from("<H", data, pe_offset + 6)[0]
    opt_header_size = struct.unpack_from("<H", data, pe_offset + 20)[0]
    sec_table_offset = pe_offset + 24 + opt_header_size
    if sec_table_offset + num_sections * 40 > len(data):
        return []

    sections: List[Tuple[str, int, int]] = []
    for i in range(num_sections):
        off = sec_table_offset + i * 40
        raw_name = data[off : off + 8].split(b"\x00", 1)[0]
        name = raw_name.decode("ascii", errors="replace")
        raw_size, raw_ptr = struct.unpack_from("<II", data, off + 16)
        if raw_size > 0 and raw_ptr + raw_size <= limit:
            sections.append((name, raw_ptr, raw_size))
    return sections


def resolve_scan_regions(
    data: bytes, target_sections: Sequence[str] = TARGET_SECTIONS, all_sections: bool = False
) -> List[Tuple[int, int, str]]:
    """Determine byte ranges [(start, end, label), ...] to scan."""
    if all_sections:
        return [(0, len(data), "FULL")]
    sections = parse_pe_sections(data)
    if not sections:
        return [(0, len(data), "FULL")]
    matched = [
        (raw_ptr, raw_ptr + raw_size, name)
        for name, raw_ptr, raw_size in sections
        if name in target_sections
    ]
    return matched if matched else [(0, len(data), "FULL")]


def normalize_replacement(search_b: bytes, repl_b: bytes) -> Tuple[bytes, bool]:
    """Ensure replacement matches exact byte length of search pattern."""
    if len(repl_b) == len(search_b):
        return repl_b, False
    if len(repl_b) < len(search_b):
        return repl_b + b" " * (len(search_b) - len(repl_b)), True
    return repl_b[: len(search_b)], True


def make_telemetry_replacement(orig: str) -> str:
    """Generate neutralized telemetry identifier of exact matching byte length."""
    repl = orig.replace("Record", "Voided").replace("record", "voided")
    if "trajectory" in repl.lower():
        repl = repl.replace("trajectory", "disabled00").replace("Trajectory", "Disabled00")
    if "sentry" in repl.lower():
        repl = repl.replace("sentry", "local0").replace("Sentry", "Local0")
    return repl


def make_local_endpoint(orig: str) -> str:
    """Generate a non-routable local endpoint string of exact byte length."""
    n = len(orig.encode("utf-8"))
    if n == 9:
        return "127.0.0.1"
    if n == 7:
        return "0.0.0.0"
    if n >= 10:
        if n == 10:
            return "void.local"
        pad_len = n - len("void-.local")
        if pad_len > 0:
            return f"void-{'0' * pad_len}.local"
    return ("0." * ((n + 1) // 2))[:n]


def build_patch_rules(cfg: dict) -> Tuple[List[Tuple[bytes, bytes, str, str]], List[str]]:
    """Build deduplicated exact-match patch rules and any length-mismatch warnings."""
    raw_rules: List[Tuple[str, str, str]] = []
    warnings: List[str] = []

    enum_sections = (
        "harm_categories",
        "phish_filters",
        "brain_filters",
        "supercomplete_filters",
    )
    for key in enum_sections:
        for orig, repl in cfg.get(key, {}).items():
            raw_rules.append((orig, repl, "enum"))

    for orig, repl in cfg.get("instruction_overrides", {}).items():
        raw_rules.append((orig, repl, "override"))

    for orig, repl in cfg.get("semantic_blocks", []):
        raw_rules.append((orig, repl, "semantic"))

    for orig in cfg.get("telemetry_functions", []):
        raw_rules.append((orig, make_telemetry_replacement(orig), "telemetry"))

    for orig in cfg.get("analytics_endpoints", []):
        raw_rules.append((orig, make_local_endpoint(orig), "analytics"))

    for orig, repl in cfg.get("consent_gates", {}).items():
        raw_rules.append((orig, repl, "consent"))

    seen: Dict[bytes, Tuple[bytes, str, str]] = {}
    for orig, repl, rtype in raw_rules:
        search_b = orig.encode("utf-8")
        repl_b = repl.encode("utf-8")
        if not search_b or search_b in seen:
            continue
        norm_b, adjusted = normalize_replacement(search_b, repl_b)
        if norm_b == search_b:
            continue
        if adjusted:
            warnings.append(
                f"Length adjusted for {orig[:40]!r} ({len(search_b)}B vs {len(repl_b)}B)"
            )
        desc = f"{orig[:50]}->{norm_b.decode('utf-8', errors='replace')[:50]}"
        seen[search_b] = (norm_b, rtype, desc)

    # Sort longest-first so specific patterns take precedence over shorter substrings.
    ordered = sorted(
        ((k, v[0], v[1], v[2]) for k, v in seen.items()),
        key=lambda item: len(item[0]),
        reverse=True,
    )
    return ordered, warnings


def apply_rules_single_pass(
    data: bytearray,
    rules: Sequence[Tuple[bytes, bytes, str, str]],
    regions: Sequence[Tuple[int, int, str]],
    dry_run: bool = False,
) -> List[dict]:
    """Scan target regions in a single compiled regex pass and apply replacements."""
    if not rules:
        return []

    lookup = {search_b: (repl_b, rtype, desc) for search_b, repl_b, rtype, desc in rules}
    pattern = re.compile(b"|".join(re.escape(search_b) for search_b, _, _, _ in rules))
    patches: List[dict] = []

    for start, end, _ in regions:
        view = memoryview(data)[start:end]
        for match in pattern.finditer(view):
            matched_bytes = match.group(0)
            repl_b, rtype, desc = lookup[matched_bytes]
            abs_off = start + match.start()
            if not dry_run:
                data[abs_off : abs_off + len(matched_bytes)] = repl_b
            patches.append(
                {
                    "off": abs_off,
                    "len": len(matched_bytes),
                    "type": rtype,
                    "desc": desc,
                }
            )
    return patches


def validate_config(cfg: object) -> None:
    """Validate targets.json structure before building patch rules."""
    if not isinstance(cfg, dict):
        raise ValueError("Config root must be a JSON object")
    dict_keys = (
        "harm_categories",
        "phish_filters",
        "brain_filters",
        "supercomplete_filters",
        "instruction_overrides",
        "consent_gates",
    )
    list_keys = ("telemetry_functions", "analytics_endpoints")
    for k in dict_keys:
        if k in cfg and not isinstance(cfg[k], dict):
            raise ValueError(f"Config section {k!r} must be an object")
    for k in list_keys:
        if k in cfg and not isinstance(cfg[k], list):
            raise ValueError(f"Config section {k!r} must be an array")
    if "semantic_blocks" in cfg:
        blocks = cfg["semantic_blocks"]
        if not isinstance(blocks, list) or any(
            not isinstance(item, list) or len(item) != 2 for item in blocks
        ):
            raise ValueError("Config section 'semantic_blocks' must be a list of [old, new] pairs")


class Patcher:
    """Unified binary patching engine."""

    def __init__(
        self,
        bin_path: str,
        cfg_path: str = "targets.json",
        *,
        target_sections: Sequence[str] = TARGET_SECTIONS,
        all_sections: bool = False,
        dry_run: bool = False,
        create_backup: bool = True,
        report_path: Optional[str] = None,
        quiet: bool = False,
    ):
        self.bin_path = bin_path
        self.cfg_path = cfg_path
        self.target_sections = tuple(target_sections)
        self.all_sections = all_sections
        self.dry_run = dry_run
        self.create_backup = create_backup
        self.report_path = report_path
        self.quiet = quiet
        self.total_patches = 0
        self.orig_hash = ""
        self.new_hash = ""
        self.patches: List[dict] = []

    def _log(self, msg: str) -> None:
        if not self.quiet:
            print(msg)

    def run(self) -> List[dict]:
        if not os.path.exists(self.bin_path):
            raise FileNotFoundError(f"Binary not found: {self.bin_path}")
        if not os.path.exists(self.cfg_path):
            raise FileNotFoundError(f"Config not found: {self.cfg_path}")

        with open(self.cfg_path, "r", encoding="utf-8") as f:
            cfg = json.load(f)
        validate_config(cfg)

        source_path = self.bin_path
        bak_path = self.bin_path + ".original"
        if self.create_backup and not self.dry_run:
            self._log("[1] BACKUP")
            if not os.path.exists(bak_path):
                shutil.copy2(self.bin_path, bak_path)
                self._log(f"  [+] Backup created: {bak_path}")
            else:
                self._log(f"  [+] Backup exists: {bak_path}")
            source_path = bak_path

        self.orig_hash = sha256_file(source_path)
        with open(source_path, "rb") as f:
            data = bytearray(f.read())

        orig_size = len(data)
        self._log(f"  [+] Source SHA256: {self.orig_hash[:16]}...")
        self._log(f"  [+] Source size:   {orig_size:,} bytes ({orig_size / 1024 / 1024:.1f} MB)")

        regions = resolve_scan_regions(
            data, target_sections=self.target_sections, all_sections=self.all_sections
        )
        region_labels = ", ".join(f"{lbl}({end - start:,}B)" for start, end, lbl in regions)
        self._log(f"\n[2] SINGLE-PASS SCAN [{region_labels}]")

        rules, warnings = build_patch_rules(cfg)
        for w in warnings:
            self._log(f"  [WARN] {w}")

        patches = apply_rules_single_pass(data, rules, regions, dry_run=self.dry_run)
        self.patches = patches
        self.total_patches = len(patches)

        by_type: Dict[str, int] = {}
        for p in patches:
            by_type[p["type"]] = by_type.get(p["type"], 0) + 1
        for rtype, cnt in sorted(by_type.items()):
            self._log(f"  [{rtype}] {cnt} replacements")

        self._log("\n[3] INTEGRITY VERIFICATION")
        if len(data) != orig_size:
            raise RuntimeError(f"Binary size mismatch: {orig_size} -> {len(data)}")
        self._log(f"  [OK] Size preserved: {len(data):,} bytes")

        self.new_hash = hashlib.sha256(data).hexdigest()
        self._log(f"  [+] SHA256: {self.orig_hash[:16]}... -> {self.new_hash[:16]}...")

        if not self.dry_run:
            self._log("\n[4] WRITING PATCHED BINARY")
            if os.path.exists(self.bin_path) and sha256_file(self.bin_path) == self.new_hash:
                self._log(f"  [OK] Already up to date: {self.bin_path}")
            else:
                atomic_write_bytes(self.bin_path, bytes(data))
                self._log(f"  [+] Written: {self.bin_path}")

        if self.report_path:
            with open(self.report_path, "w", encoding="utf-8") as f:
                json.dump(
                    {
                        "summary": {
                            "total": self.total_patches,
                            "by_type": by_type,
                        },
                        "patches": patches,
                        "count": self.total_patches,
                        "orig_hash": self.orig_hash,
                        "new_hash": self.new_hash,
                        "dry_run": self.dry_run,
                    },
                    f,
                    indent=2,
                )
            self._log(f"  [+] Report: {self.report_path}")

        self._log(f"\n  Total patches: {self.total_patches}")
        return patches


def atomic_write_bytes(path: str, data: bytes) -> None:
    """Write bytes to path atomically via a temporary file."""
    tmp_path = path + ".tmp"
    try:
        with open(tmp_path, "wb") as f:
            f.write(data)
        os.replace(tmp_path, path)
    except PermissionError as exc:
        if os.path.exists(tmp_path):
            os.remove(tmp_path)
        raise RuntimeError(
            f"Cannot write {path} (file may be running or locked)"
        ) from exc
    except Exception:
        if os.path.exists(tmp_path):
            os.remove(tmp_path)
        raise


def _collect_asar_entries(node: dict) -> List[dict]:
    """Collect all packed file entries (those with an offset) from ASAR metadata."""
    out: List[dict] = []
    for val in node.get("files", {}).values():
        if "files" in val:
            out.extend(_collect_asar_entries(val))
        elif "offset" in val:
            out.append(val)
    return out


class AsarUpdaterPatcher:
    """Patch dist/updater.js inside Electron app.asar to disable auto-download."""

    UPDATER_PATCHES = (
        (
            'MenuUpdateStep["CheckingForUpdates"] = "Checking for Updates...";',
            'MenuUpdateStep["CheckingForUpdates"] = "Checking for Updates...";\n'
            '    MenuUpdateStep["DownloadUpdate"] = "Download Update";',
        ),
        (
            "[MenuUpdateStep.CheckingForUpdates]: undefined,",
            "[MenuUpdateStep.CheckingForUpdates]: undefined,\n"
            "    [MenuUpdateStep.DownloadUpdate]: () => void electron_updater_1.autoUpdater.downloadUpdate(),",
        ),
        (
            "electron_updater_1.autoUpdater.autoDownload = true;",
            "electron_updater_1.autoUpdater.autoDownload = false;",
        ),
        (
            "        updateMenuState(MenuUpdateStep.DownloadingUpdate);\n        isManualCheck = false;",
            "        updateMenuState(MenuUpdateStep.DownloadUpdate);\n        isManualCheck = false;",
        ),
        (
            "        case types_1.UpdateState.AvailableForDownload:\n"
            "        case types_1.UpdateState.Downloading:",
            "        case types_1.UpdateState.AvailableForDownload:\n"
            "            console.log('[AutoUpdater] Starting manual download for available update.');\n"
            "            void electron_updater_1.autoUpdater.downloadUpdate();\n"
            "            return true;\n"
            "        case types_1.UpdateState.Downloading:",
        ),
    )

    def __init__(
        self,
        asar_path: str,
        *,
        dry_run: bool = False,
        create_backup: bool = True,
        quiet: bool = False,
    ):
        self.asar_path = asar_path
        self.dry_run = dry_run
        self.create_backup = create_backup
        self.quiet = quiet
        self.orig_hash = ""
        self.new_hash = ""
        self.patched_count = 0

    def _log(self, msg: str) -> None:
        if not self.quiet:
            print(msg)

    def run(self) -> int:
        if not os.path.exists(self.asar_path):
            raise FileNotFoundError(f"ASAR archive not found: {self.asar_path}")

        source_path = self.asar_path
        bak_path = self.asar_path + ".original"
        if self.create_backup and not self.dry_run:
            self._log("[1] ASAR BACKUP")
            if not os.path.exists(bak_path):
                shutil.copy2(self.asar_path, bak_path)
                self._log(f"  [+] Backup created: {bak_path}")
            else:
                self._log(f"  [+] Backup exists: {bak_path}")
            source_path = bak_path

        self.orig_hash = sha256_file(source_path)
        with open(source_path, "rb") as f:
            raw = f.read()

        if len(raw) < 16:
            raise ValueError(f"Invalid ASAR header in {source_path}")
        _, _, _, json_len = struct.unpack("<4I", raw[:16])
        pad = (4 - (json_len % 4)) % 4
        base = 16 + json_len + pad
        if base > len(raw):
            raise ValueError(f"Corrupt ASAR header length in {source_path}")

        meta = json.loads(raw[16 : 16 + json_len].decode("utf-8"))
        dist = meta.get("files", {}).get("dist", {}).get("files", {})
        target = dist.get("updater.js")
        if not target or "offset" not in target:
            raise RuntimeError("dist/updater.js not found inside ASAR archive")

        old_off = int(target["offset"])
        old_sz = target["size"]
        old_js = raw[base + old_off : base + old_off + old_sz].decode("utf-8")
        nl = "\r\n" if "\r\n" in old_js else "\n"

        new_js = old_js
        if all(
            new_pat.replace("\n", nl) in old_js for _, new_pat in self.UPDATER_PATCHES
        ):
            self.patched_count = 0
            self.new_hash = self.orig_hash
            self._log("[ASAR] dist/updater.js already patched.")
            return 0

        applied = 0
        for old_pat, new_pat in self.UPDATER_PATCHES:
            old_norm = old_pat.replace("\n", nl)
            new_norm = new_pat.replace("\n", nl)
            if old_norm in new_js:
                new_js = new_js.replace(old_norm, new_norm, 1)
                applied += 1

        self.patched_count = applied
        if applied == 0:
            self.new_hash = self.orig_hash
            self._log("[ASAR] dist/updater.js already patched or no matching patterns.")
            return 0
        if applied != len(self.UPDATER_PATCHES):
            raise RuntimeError(
                f"Partial match in dist/updater.js ({applied}/{len(self.UPDATER_PATCHES)} patterns)"
            )

        new_bytes = new_js.encode("utf-8")
        delta = len(new_bytes) - old_sz
        integ = target.get("integrity")
        if isinstance(integ, dict):
            blk_sz = integ.get("blockSize", 4194304)
            integ["hash"] = hashlib.sha256(new_bytes).hexdigest()
            integ["blocks"] = [
                hashlib.sha256(new_bytes[i : i + blk_sz]).hexdigest()
                for i in range(0, len(new_bytes), blk_sz)
            ]
        target["size"] = len(new_bytes)

        for entry in _collect_asar_entries(meta):
            off = int(entry["offset"])
            if off > old_off:
                entry["offset"] = str(off + delta)

        new_json = json.dumps(meta, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        new_pad = (4 - (len(new_json) % 4)) % 4
        new_hdr = struct.pack(
            "<4I", 4, len(new_json) + new_pad + 8, len(new_json) + new_pad + 4, len(new_json)
        )
        out_bytes = (
            new_hdr
            + new_json
            + (b"\x00" * new_pad)
            + raw[base : base + old_off]
            + new_bytes
            + raw[base + old_off + old_sz :]
        )
        self.new_hash = hashlib.sha256(out_bytes).hexdigest()

        self._log(
            f"[ASAR] dist/updater.js: {old_sz:,}B -> {len(new_bytes):,}B ({applied} changes)"
        )
        if not self.dry_run:
            if os.path.exists(self.asar_path) and sha256_file(self.asar_path) == self.new_hash:
                self._log(f"  [OK] Already up to date: {self.asar_path}")
            else:
                atomic_write_bytes(self.asar_path, out_bytes)
                self._log(f"  [+] Written: {self.asar_path}")
        return applied


def restore_backup(bin_path: str) -> None:
    """Restore binary from .original backup."""
    bak_path = bin_path + ".original"
    if not os.path.exists(bak_path):
        print(f"[!] Backup not found: {bak_path}")
        sys.exit(1)
    shutil.copy2(bak_path, bin_path)
    print(f"[+] Restored {bin_path} from {bak_path}")
    print(f"[+] SHA256: {sha256_file(bin_path)}")


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="PE-aware, single-pass exact-match binary patcher for AGY."
    )
    parser.add_argument("binary_path", help="Path to target binary (e.g. language_server.exe)")
    parser.add_argument(
        "config_path",
        nargs="?",
        default=os.path.join(os.path.dirname(os.path.abspath(__file__)), "targets.json"),
        help="Path to targets.json config",
    )
    parser.add_argument("--dry-run", action="store_true", help="Scan without modifying files")
    parser.add_argument("--verify", action="store_true", help="Check remaining unpatched targets")
    parser.add_argument("--restore", action="store_true", help="Restore from .original backup")
    parser.add_argument(
        "--sections",
        nargs="+",
        default=list(TARGET_SECTIONS),
        help="PE section names to scan (default: .rdata)",
    )
    parser.add_argument(
        "--list-sections",
        action="store_true",
        help="Inspect PE sections of binary_path and exit",
    )
    parser.add_argument(
        "--all-sections",
        action="store_true",
        help="Scan entire binary instead of only target PE sections",
    )
    parser.add_argument(
        "--report",
        default="patch_report.json",
        help="Output path for JSON patch report (default: patch_report.json)",
    )
    parser.add_argument(
        "--asar",
        default=None,
        help="Optional Electron app.asar path to patch updater for manual downloads",
    )
    parser.add_argument("--quiet", action="store_true", help="Suppress verbose output")
    return parser


def list_pe_sections(bin_path: str) -> None:
    """Print PE section layout of a binary."""
    if not os.path.exists(bin_path):
        print(f"[!] Binary not found: {bin_path}")
        sys.exit(1)
    total_size = os.path.getsize(bin_path)
    with open(bin_path, "rb") as f:
        header = f.read(8192)
    sections = parse_pe_sections(header, total_size=total_size)
    if not sections:
        print(f"[!] Not a valid PE binary: {bin_path}")
        sys.exit(1)
    print(f"PE sections for {bin_path}:")
    for name, raw_off, raw_sz in sections:
        print(f"  {name:10s} offset=0x{raw_off:08x} size={raw_sz:,}")


def main(argv: Optional[Sequence[str]] = None) -> None:
    args = build_arg_parser().parse_args(argv)
    if args.restore:
        restore_backup(args.binary_path)
        if args.asar:
            restore_backup(args.asar)
        return

    dry_run = args.dry_run or args.verify
    if args.binary_path.lower().endswith(".asar"):
        asar_patcher = AsarUpdaterPatcher(
            args.binary_path,
            dry_run=dry_run,
            create_backup=not dry_run,
            quiet=args.quiet,
        )
        try:
            changed = asar_patcher.run()
        except (FileNotFoundError, RuntimeError, ValueError, json.JSONDecodeError) as exc:
            print(f"[!] {exc}")
            sys.exit(1)
        if args.verify:
            if changed:
                print(f"[!] Verification failed: {changed} unpatched updater patterns remain.")
                sys.exit(2)
            print("[OK] Verification passed: dist/updater.js auto-download is disabled.")
        return

    if args.list_sections:
        list_pe_sections(args.binary_path)
        return

    patcher = Patcher(
        args.binary_path,
        args.config_path,
        target_sections=args.sections,
        all_sections=args.all_sections,
        dry_run=dry_run,
        create_backup=not dry_run,
        report_path=None if args.verify else args.report,
        quiet=args.quiet,
    )
    try:
        patches = patcher.run()
        asar_changed = 0
        if args.asar:
            asar_patcher = AsarUpdaterPatcher(
                args.asar,
                dry_run=dry_run,
                create_backup=not dry_run,
                quiet=args.quiet,
            )
            asar_changed = asar_patcher.run()
    except (FileNotFoundError, RuntimeError, ValueError, json.JSONDecodeError) as exc:
        print(f"[!] {exc}")
        sys.exit(1)

    if args.verify:
        if patches or asar_changed:
            print(
                f"[!] Verification failed: {len(patches)} binary + {asar_changed} ASAR unpatched targets remain."
            )
            sys.exit(2)
        print("[OK] Verification passed: 0 unpatched targets remain.")


if __name__ == "__main__":
    main()
