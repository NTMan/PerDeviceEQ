"""Check the AppImage's own files without building its Fedora runtime."""
import os
from pathlib import Path
import shutil
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]


def test_appdir_installs_its_own_hook(tmp_path):
    # Stage the actual app in a throwaway tree. Only the dnf harvest
    # is skipped. Never build over a developer's AppDir.
    work = tmp_path / "packaging/appimage"
    work.mkdir(parents=True)
    for name in ("AppRun", "build-appdir.sh"):
        shutil.copy(ROOT / "packaging/appimage" / name, work)
    for name in ("perdeviceeq", "data", "wireplumber"):
        shutil.copytree(ROOT / name, tmp_path / name)
    shutil.copy(ROOT / "per-device-eq.py", tmp_path)
    subprocess.run(["sh", "-ec", "dnf() { :; }; . ./build-appdir.sh"],
                   cwd=work, check=True)

    # Read the staged package, without the checkout or a system RPM
    # as a fallback. install_hook alone never restarts WirePlumber.
    app = work / "AppDir/usr/share/per-device-eq"
    home = tmp_path / "home"
    subprocess.run([sys.executable, "-I", "-c", """
import os, sys
sys.path.insert(0, os.getcwd())
from perdeviceeq import integration
integration.HOOK_SRC_CANDIDATES = integration.HOOK_SRC_CANDIDATES[:1]
integration.install_hook()
"""], cwd=app, env=dict(os.environ, HOME=str(home)), check=True)
    hook = "90-per-device-eq.lua"
    installed = home / ".local/share/wireplumber/scripts" / hook
    assert installed.read_bytes() == (ROOT / "wireplumber" / hook).read_bytes()
