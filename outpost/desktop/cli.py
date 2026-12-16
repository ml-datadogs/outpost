"""Install and control the native macOS menu bar app."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
from pathlib import Path
from xml.sax.saxutils import escape

import typer

from .. import menubar
from ..config import REPO_ROOT
from ..files import write_atomic

menubar_app = typer.Typer(help="Install and test the macOS OutpostBar app.")

LAUNCH_AGENT_LABEL = "xyz.dirtyinfra.outpost-bar"
DEFAULT_APP_DEST = Path("/Applications/OutpostBar.app")


def _select_app_dest(app_dest: Path = DEFAULT_APP_DEST) -> Path:
    parent = app_dest.parent
    if os.access(parent, os.W_OK):
        return app_dest
    return Path.home() / "Applications" / app_dest.name


def build_outpost_bar_app(app_dest: Path = DEFAULT_APP_DEST) -> Path:
    """Compile the native SwiftUI OutpostBar.app bundle and ad-hoc sign it."""
    src_dir = REPO_ROOT / "macos" / "OutpostBar"
    swift_sources = sorted((src_dir / "Sources").glob("*.swift"))
    if not swift_sources:
        raise RuntimeError(f"No Swift sources found in {src_dir / 'Sources'}")
    plist_template = (src_dir / "Info.plist").read_text(encoding="utf-8")
    plist_xml = plist_template.replace("__OUTPOST_REPO_ROOT__", escape(str(REPO_ROOT)))

    dest = _select_app_dest(app_dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".OutpostBar-build-", dir=str(dest.parent)) as tmp_dir:
        staged = Path(tmp_dir) / dest.name
        macos_dir = staged / "Contents" / "MacOS"
        resources_dir = staged / "Contents" / "Resources"
        macos_dir.mkdir(parents=True, exist_ok=True)
        resources_dir.mkdir(parents=True, exist_ok=True)
        (staged / "Contents" / "Info.plist").write_text(plist_xml, encoding="utf-8")

        binary = macos_dir / "OutpostBar"
        subprocess.run(
            [
                "xcrun",
                "swiftc",
                "-O",
                "-parse-as-library",
                "-swift-version",
                "5",
                "-target",
                "arm64-apple-macosx14.0",
                *[str(p) for p in swift_sources],
                "-o",
                str(binary),
            ],
            check=True,
        )
        subprocess.run(["codesign", "--force", "--deep", "--sign", "-", str(staged)], check=True)
        if dest.exists():
            shutil.rmtree(dest)
        shutil.move(str(staged), str(dest))
    return dest


def _install_launch_agent(app_bundle: Path) -> Path:
    agent_path = Path.home() / "Library" / "LaunchAgents" / f"{LAUNCH_AGENT_LABEL}.plist"
    exe = app_bundle / "Contents" / "MacOS" / "OutpostBar"
    agent_path.parent.mkdir(parents=True, exist_ok=True)
    plist = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" '
        '"http://www.apple.com/DTDs/PropertyList-1.0.dtd">\n'
        '<plist version="1.0">\n<dict>\n'
        f"  <key>Label</key>\n  <string>{LAUNCH_AGENT_LABEL}</string>\n"
        f"  <key>ProgramArguments</key>\n  <array>\n    <string>{escape(str(exe))}</string>\n  </array>\n"
        "  <key>RunAtLoad</key>\n  <true/>\n"
        "  <key>KeepAlive</key>\n  <false/>\n"
        "</dict>\n</plist>\n"
    )
    write_atomic(agent_path, plist, mode=0o644)
    return agent_path


@menubar_app.command("install")
def install_menubar(
    launch: bool = typer.Option(True, "--launch/--no-launch", help="Launch OutpostBar after building."),
) -> None:
    """Compile and install the native macOS OutpostBar.app menu bar app."""
    client_cfg = menubar.load_json_file(menubar.DEFAULT_CLIENT_CONFIG)
    if isinstance(client_cfg, dict):
        client_cfg["repo_root"] = str(REPO_ROOT)
        write_atomic(menubar.DEFAULT_CLIENT_CONFIG, json.dumps(client_cfg, indent=2, ensure_ascii=False))

    app_bundle = build_outpost_bar_app()
    agent_path = _install_launch_agent(app_bundle)
    typer.echo(f"Installed OutpostBar: {app_bundle} (LaunchAgent: {agent_path})")

    if launch:
        subprocess.run(["pkill", "-x", "OutpostBar"], check=False)
        subprocess.run(["open", "-g", "-a", str(app_bundle)], check=True)


@menubar_app.command("render")
def render_menubar(
    force: bool = typer.Option(False, "--force", help="Force immediate refresh of probes and billing."),
    probe_surge: bool = typer.Option(False, "--probe-surge", help="Re-probe Surge policies now."),
    as_json: bool = typer.Option(False, "--json", help="Print normalized JSON payload for OutpostBar."),
) -> None:
    """Print the current menubar status to stdout."""
    status, cfg = menubar.fetch_status(force=force, probe_surge=probe_surge)
    if as_json:
        typer.echo(json.dumps(menubar.build_menubar_payload(status, cfg), ensure_ascii=False))
        return
    typer.echo(menubar.render_swiftbar(status, "outpost-menubar", telegram_url=cfg.get("telegram_url")))
