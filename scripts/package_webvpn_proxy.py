"""Cross-compile and package standalone WebVPN proxy binaries for supported platforms.

Targets:
  - windows/amd64 -> webvpn-proxy-<version>-windows-amd64.zip
  - linux/amd64   -> webvpn-proxy-<version>-linux-amd64.tar.gz
  - linux/arm64   -> webvpn-proxy-<version>-linux-arm64.tar.gz
  - darwin/amd64  -> webvpn-proxy-<version>-darwin-amd64.tar.gz
  - darwin/arm64  -> webvpn-proxy-<version>-darwin-arm64.tar.gz

Using Python's tarfile guarantees 0o755 executable permissions on Unix binaries
even when packaged on a Windows CI runner.
"""

from __future__ import annotations

import argparse
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile
import tempfile
import zipfile

REPO_ROOT = Path(__file__).resolve().parent.parent
GO_CORE_DIR = REPO_ROOT / "plugins" / "WebVPN代理" / "go_core"
README_SRC = GO_CORE_DIR / "README_STANDALONE.txt"

TARGETS: list[tuple[str, str]] = [
    ("windows", "amd64"),
    ("linux", "amd64"),
    ("linux", "arm64"),
    ("darwin", "amd64"),
    ("darwin", "arm64"),
]


def build_target(goos: str, goarch: str, version: str, out_bin: Path) -> None:
    env = os.environ.copy()
    env["GOOS"] = goos
    env["GOARCH"] = goarch
    env["CGO_ENABLED"] = "0"

    ldflags = f"-s -w -X main.version={version}"
    cmd = [
        "go",
        "build",
        "-buildvcs=false",
        "-ldflags",
        ldflags,
        "-o",
        str(out_bin),
        "./cmd/stu-webvpn",
    ]
    print(f"[build] {goos}/{goarch} -> {out_bin.name}", flush=True)
    subprocess.run(cmd, cwd=str(GO_CORE_DIR), env=env, check=True)


def pack_zip(archive_path: Path, bin_path: Path, bin_arcname: str, readme_path: Path) -> None:
    with zipfile.ZipFile(archive_path, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as zf:
        zf.write(bin_path, arcname=bin_arcname)
        if readme_path.exists():
            zf.write(readme_path, arcname="README.txt")


def pack_tar_gz(archive_path: Path, bin_path: Path, bin_arcname: str, readme_path: Path) -> None:
    with tarfile.open(archive_path, "w:gz") as tf:
        bin_info = tf.gettarinfo(str(bin_path), arcname=bin_arcname)
        bin_info.mode = 0o755
        bin_info.uid = 0
        bin_info.gid = 0
        bin_info.uname = ""
        bin_info.gname = ""
        with bin_path.open("rb") as f:
            tf.addfile(bin_info, f)

        if readme_path.exists():
            readme_info = tf.gettarinfo(str(readme_path), arcname="README.txt")
            readme_info.mode = 0o644
            readme_info.uid = 0
            readme_info.gid = 0
            readme_info.uname = ""
            readme_info.gname = ""
            with readme_path.open("rb") as f:
                tf.addfile(readme_info, f)


def _configure_stdio() -> None:
    """Force UTF-8 stdio so non-ASCII paths (e.g. WebVPN代理) work on cp1252 Windows CI runners."""
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except (OSError, ValueError):
                pass


def main() -> int:
    _configure_stdio()
    parser = argparse.ArgumentParser(description="Build & package standalone WebVPN proxy binaries.")
    parser.add_argument("--version", default="dev", help="Version tag embedded in binary and archive names")
    parser.add_argument("--out-dir", default="release-assets", help="Output directory for release archives")
    parser.add_argument(
        "--copy-plugin-bin",
        default="",
        help="Optional path to copy the windows/amd64 executable for the Touda WiFi plugin",
    )
    parser.add_argument(
        "--check-only",
        action="store_true",
        help="Only cross-compile all targets into a temp directory without creating archives",
    )
    args = parser.parse_args()

    out_dir = Path(args.out_dir)
    if not args.check_only:
        out_dir.mkdir(parents=True, exist_ok=True)
        for old in out_dir.glob("webvpn-proxy-*"):
            if old.is_file():
                old.unlink()

    with tempfile.TemporaryDirectory(prefix="webvpn_proxy_build_") as tmp:
        tmp_dir = Path(tmp)
        for goos, goarch in TARGETS:
            bin_name = "webvpn_proxy.exe" if goos == "windows" else "webvpn_proxy"
            stage_bin = tmp_dir / f"{goos}_{goarch}_{bin_name}"
            build_target(goos, goarch, args.version, stage_bin)

            if args.check_only:
                continue

            if goos == "windows" and goarch == "amd64" and args.copy_plugin_bin:
                dest = Path(args.copy_plugin_bin)
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(stage_bin, dest)
                print(f"[plugin] copied {dest}", flush=True)

            if goos == "windows":
                archive = out_dir / f"webvpn-proxy-{args.version}-{goos}-{goarch}.zip"
                pack_zip(archive, stage_bin, bin_name, README_SRC)
            else:
                archive = out_dir / f"webvpn-proxy-{args.version}-{goos}-{goarch}.tar.gz"
                pack_tar_gz(archive, stage_bin, bin_name, README_SRC)

            size_mb = archive.stat().st_size / (1024 * 1024)
            print(f"[pack]  {archive} ({size_mb:.2f} MB)", flush=True)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
