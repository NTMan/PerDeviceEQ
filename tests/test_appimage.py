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


def test_apprun_names_the_launcher(tmp_path, monkeypatch):
    # Stand in for the bundled Python, showing what AppRun passes on.
    runner = tmp_path / "usr/bin/python3"
    runner.parent.mkdir(parents=True)
    runner.symlink_to("/bin/sh")
    main = tmp_path / "usr/share/per-device-eq/per-device-eq.py"
    main.parent.mkdir(parents=True)
    main.write_text('printf %s "$PDEQ_APPIMAGE"\n')
    wrapper = tmp_path / "AppRun"
    shutil.copy(ROOT / "packaging/appimage/AppRun", wrapper)
    monkeypatch.delenv("APPIMAGE", raising=False)
    assert subprocess.check_output(["sh", wrapper], text=True) == str(wrapper)
    image = "/home/user/My EQ.AppImage"
    monkeypatch.setenv("APPIMAGE", image)
    assert subprocess.check_output(["sh", wrapper], text=True) == image


def test_desktop_entry_reopens_the_image(tmp_path, monkeypatch):
    from perdeviceeq import integration
    entry = tmp_path / "eq.desktop"
    monkeypatch.setattr(integration, "SYS_DESKTOP_FILE", str(tmp_path / "none"))
    monkeypatch.setattr(integration, "USER_DESKTOP_FILE", str(entry))
    monkeypatch.setattr(integration, "USER_ICON_FILE", str(tmp_path / "eq.svg"))
    monkeypatch.setattr(integration, "_run", lambda *args: None)
    monkeypatch.setattr(sys, "argv", ["/tmp/.mount_EQ/per-device-eq.py"])
    monkeypatch.setenv("PDEQ_APPIMAGE", '/home/user/My EQ "$1".AppImage')
    integration.install_desktop_integration()
    expected = r'Exec="/home/user/My EQ \\"\\$1\\".AppImage"'
    assert expected in entry.read_text().splitlines()


def test_percent_in_the_path_is_not_a_field_code(monkeypatch):
    from perdeviceeq import integration
    monkeypatch.setenv("PDEQ_APPIMAGE", "/home/user/x=%f.AppImage")
    command = integration._launcher_exec()
    assert command.endswith(' "/home/user/x=%%f.AppImage"')


def test_checkout_does_not_follow_an_unrelated_appimage(monkeypatch):
    from perdeviceeq import integration
    script = str(ROOT / "per-device-eq.py")
    monkeypatch.setattr(sys, "argv", [script])
    monkeypatch.delenv("PDEQ_APPIMAGE", raising=False)
    monkeypatch.setenv("APPIMAGE", "/tmp/Terminal.AppImage")
    assert integration._launcher_exec() == script
