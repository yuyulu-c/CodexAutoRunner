"""Build from a fresh allowlisted tree. Nothing is installed or run."""
import hashlib
import marshal
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
from zipfile import ZipFile, ZIP_DEFLATED

from PyInstaller.archive.readers import CArchiveReader

ROOT = Path(__file__).resolve().parent
NAME = "CodexAutoRunner"
ZIP = NAME + "-v2.0.10-Win64.zip"
SETUP = NAME + "-Setup-v2.0.10.exe"
BLOCKED = {"auth.json", "config.json", "accounts_store.json", "run.log", "runtime_instances.json",
           "config.toml", "_autostart_once", "codex_inspect_debug.png", ".env"}
PATTERN = re.compile(rb"(?:eyJ[\w-]{10,}\.eyJ[\w-]{10,}\.[\w-]{12,}|(?:rt|sk)-[a-zA-Z0-9_-]{30,})")
MODULES = ("codex_core", "codex_account_manager", "codex_multi_instance", "github_updater",
           "relayshift_bridge", "win_tray", "sakura_widgets")


def scan(label, data, app_code=False):
    needles = [str(Path.home()), str(ROOT)]
    if ROOT.parent.parent != Path(ROOT.anchor):
        needles.append(str(ROOT.parent.parent))
    # Compare to actual local identifiers without echoing or exporting any values.
    if any(n.encode(enc).lower() in data.lower() for n in needles for enc in ("utf-8", "utf-16-le")):
        raise ValueError("Local path: " + label)
    if PATTERN.search(data):
        raise ValueError("Credential-like content: " + label)
    if app_code and re.search(rb"[\w+.-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}", data):
        raise ValueError("Email in app code: " + label)


def verify(directory):
    tree = directory / NAME
    files = {f.relative_to(directory).as_posix(): f for f in tree.rglob("*") if f.is_file()}
    for arch in ["X64", "X86"]:
        if NAME + "/_internal/uiautomation/bin/UIAutomationClient_VC140_" + arch + ".dll" not in files:
            raise ValueError("Missing UIAutomationClient: " + arch)
    for n in files:
        if Path(n).name.lower() in BLOCKED or n.endswith((".log", ".bak", ".lock", ".sqlite", ".jsonl")):
            raise ValueError("Unexpected runtime file: " + n)
    with ZipFile(directory / ZIP) as archive:
        if archive.testzip() or len(archive.namelist()) != len(files) or set(archive.namelist()) != set(files):
            raise ValueError("CRC or manifest mismatch")
        for n, path in files.items():
            data = archive.read(n)
            if data != path.read_bytes():
                raise ValueError("File mismatch: " + n)
            scan(n, data, path.parent == tree and path.suffix != ".exe")
    exe = CArchiveReader(str(tree / (NAME + ".exe")))
    scan("client", exe.extract("codex_client"), True)
    pyz = exe.open_embedded_archive("PYZ.pyz")
    for mod in MODULES:
        scan(mod, marshal.dumps(pyz.extract(mod)), True)
    print("CRC, manifest, DLLs, privacy OK:", len(files), flush=True)


def main():
    os.chdir(ROOT)
    build = ROOT / "build"
    build.mkdir(exist_ok=True)
    stage = Path(tempfile.mkdtemp(prefix="release-", dir=build))
    tree = stage / NAME
    print("Stage:", stage, flush=True)
    subprocess.run([sys.executable, "-m", "PyInstaller", "--noconfirm", "--windowed", "--onedir",
                    "--log-level", "WARN", "--name", NAME, "--icon", "app_icon.ico",
                    "--collect-all", "uiautomation", "--add-data", "app_icon.ico;.",
                    "--add-data", "win_ocr.ps1;.", "--distpath", str(stage),
                    "--workpath", str(stage / "work"), "--specpath", str(ROOT),
                    "codex_client.pyw"], check=True)
    for name in ("app_icon.ico", "win_ocr.ps1"):
        shutil.copy2(ROOT / name, tree / name)
    shutil.copy2(ROOT / "RELEASE.txt", tree / "README.txt")
    with ZipFile(stage / ZIP, "w", compression=ZIP_DEFLATED, compresslevel=9) as archive:
        for f in sorted(tree.rglob("*")):
            if f.is_file():
                archive.write(f, f.relative_to(stage))
    verify(stage)
    compiler = Path.home() / "AppData/Local/Programs/Inno Setup 6/ISCC.exe"
    subprocess.run([str(compiler), "/Qp", f"/O{stage}", f"/DPayload={tree}", "release.iss"], check=True)
    scan(SETUP, (stage / SETUP).read_bytes())
    for name in [ZIP, SETUP]:
        data = (stage / name).read_bytes()
        print(name, len(data), hashlib.sha256(data).hexdigest())


if __name__ == "__main__":
    main()
