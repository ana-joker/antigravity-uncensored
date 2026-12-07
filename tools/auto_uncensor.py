#!/usr/bin/env python3
"""
Auto-Uncensor: downloads official antigravity CLI binary from GitHub, patches it.
No pre-built binary needed — trusted computing from source.
"""

import argparse
import json
import os
import shutil
import sys
import tempfile
import time
import zipfile
from typing import Optional, Sequence
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

OFFICIAL_REPO = "google-antigravity/antigravity-cli"
MY_REPO = "ana-joker/antigravity-uncensored"
TARGETS_URL = f"https://raw.githubusercontent.com/{MY_REPO}/main/tools/targets.json"
WIN_X64_ZIP = "agy_cli_windows_x64.zip"
DEFAULT_TIMEOUT = 30


def _urlopen_with_retry(req: Request, timeout: int = DEFAULT_TIMEOUT, retries: int = 3):
    """Open URL with timeout and exponential backoff retries."""
    last_exc: Optional[Exception] = None
    for attempt in range(retries):
        try:
            return urlopen(req, timeout=timeout)
        except (HTTPError, URLError, TimeoutError) as exc:
            last_exc = exc
            if isinstance(exc, HTTPError) and 400 <= exc.code < 500 and exc.code != 429:
                raise
            if attempt < retries - 1:
                time.sleep(2 ** attempt)
    raise RuntimeError(f"Request failed after {retries} attempts: {last_exc}") from last_exc


def get_release(repo: str, tag: Optional[str] = None) -> dict:
    """Fetch release metadata from GitHub API."""
    endpoint = f"tags/{tag}" if tag else "latest"
    url = f"https://api.github.com/repos/{repo}/releases/{endpoint}"
    req = Request(url, headers={"Accept": "application/json", "User-Agent": "auto-uncensor"})
    with _urlopen_with_retry(req) as resp:
        return json.loads(resp.read().decode("utf-8"))


def download_asset(url: str, dest: str) -> None:
    """Download a binary or JSON asset to dest atomically."""
    req = Request(url, headers={"Accept": "application/octet-stream", "User-Agent": "auto-uncensor"})
    tmp_dest = dest + ".part"
    with _urlopen_with_retry(req, timeout=60) as resp, open(tmp_dest, "wb") as f:
        shutil.copyfileobj(resp, f)
    os.replace(tmp_dest, dest)


def extract_exe_from_zip(zip_path: str, dest_dir: str) -> str:
    """Safely extract the target Windows executable from a release archive."""
    with zipfile.ZipFile(zip_path, "r") as zf:
        candidates = [
            name for name in zf.namelist()
            if name.lower().endswith(".exe") and not name.endswith("/")
        ]
        if not candidates:
            raise RuntimeError(f"No .exe binary found inside {zip_path}")

        preferred = next(
            (c for c in candidates if os.path.basename(c).lower() in ("antigravity.exe", "agy.exe")),
            candidates[0],
        )
        out_path = os.path.join(dest_dir, os.path.basename(preferred))
        with zf.open(preferred, "r") as src, open(out_path, "wb") as dst:
            shutil.copyfileobj(src, dst)
        return out_path


def ensure_targets(targets_path: str, force_update: bool = False) -> None:
    """Ensure targets.json exists and is valid JSON, downloading if missing or forced."""
    if force_update or not os.path.exists(targets_path):
        print("[4] Downloading targets.json...")
        download_asset(TARGETS_URL, targets_path)
    with open(targets_path, "r", encoding="utf-8") as f:
        json.load(f)


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Download official AGY release and apply exact-match patches."
    )
    parser.add_argument("--version", default=None, help="Specific release tag (default: latest)")
    parser.add_argument("--targets", default=None, help="Custom targets.json path")
    parser.add_argument("--output", default=None, help="Custom output executable path")
    parser.add_argument("--update-targets", action="store_true", help="Re-download targets.json")
    parser.add_argument("--dry-run", action="store_true", help="Scan without writing output binary")
    parser.add_argument("--all-sections", action="store_true", help="Scan all PE sections")
    parser.add_argument("--report", default=None, help="Optional JSON patch report output path")
    return parser


def main(argv: Optional[Sequence[str]] = None) -> None:
    args = build_arg_parser().parse_args(argv)
    print("=== AGY Auto-Uncensor ===\n")

    tools_dir = os.path.dirname(os.path.abspath(__file__))
    if tools_dir not in sys.path:
        sys.path.insert(0, tools_dir)
    from agy_domesticate import Patcher, sha256_file

    print("[1] Fetching official release...")
    release = get_release(OFFICIAL_REPO, args.version)
    version = release["tag_name"]
    print(f"    Found: {version}\n")

    asset_url = next(
        (a["browser_download_url"] for a in release.get("assets", []) if a["name"] == WIN_X64_ZIP),
        None,
    )
    if not asset_url:
        print(f"ERROR: {WIN_X64_ZIP} not found in release {version}")
        sys.exit(1)

    with tempfile.TemporaryDirectory(prefix="agy_uncensor_") as tmpdir:
        zip_path = os.path.join(tmpdir, WIN_X64_ZIP)
        print(f"[2] Downloading official binary ({WIN_X64_ZIP})...")
        download_asset(asset_url, zip_path)
        print(f"    Saved to: {zip_path}\n")

        print("[3] Extracting...")
        exe_path = extract_exe_from_zip(zip_path, tmpdir)
        original_sha = sha256_file(exe_path)
        print(f"    Binary: {os.path.basename(exe_path)}")
        print(f"    SHA256: {original_sha}\n")

        targets_path = args.targets or os.path.join(tools_dir, "targets.json")
        ensure_targets(targets_path, force_update=args.update_targets and not args.targets)

        print("[5] Patching binary...")
        patcher = Patcher(
            exe_path,
            targets_path,
            all_sections=args.all_sections,
            dry_run=args.dry_run,
            create_backup=False,
            report_path=args.report,
        )
        patcher.run()
        patched_sha = sha256_file(exe_path)

        output_path = args.output or os.path.join(
            os.getcwd(), f"antigravity-uncensored-{version}-windows-x64.exe"
        )
        if not args.dry_run:
            shutil.copy2(exe_path, output_path)

    print("\n=== DONE ===")
    if not args.dry_run:
        print(f"Patched binary: {output_path}")
    print(f"Original SHA:   {original_sha}")
    print(f"Patched SHA:    {patched_sha}")
    print(f"Total patches:  {patcher.total_patches}")


if __name__ == "__main__":
    main()
