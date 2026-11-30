"""Build from a clean, allowlisted staging tree; never package live business data."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import tarfile
import zipfile

ROOT = Path(__file__).resolve().parents[1]
MODULE_DIRS = ("core", "services", "adapters", "utils", "components", "models", "repositories", "ui", "vendor")
ASSET_DIRS = ("assets", "img")
BLOCKED_SUFFIXES = {".db", ".sqlite", ".sqlite3", ".pem", ".key", ".p12", ".pfx", ".crt", ".cer", ".env", ".zip", ".bak"}
ASSET_SUFFIXES = {".png", ".jpg", ".jpeg", ".webp", ".ico", ".svg", ".gif", ".ttf", ".otf", ".wav", ".mp3"}
def run(*args, cwd):
    subprocess.run(args, cwd=cwd, check=True)
def copy_modules(stage):
    for path in ROOT.glob("*.py"):
        if not path.name.startswith(("test_", "build_", "conftest")):
            shutil.copy2(path, stage / path.name)
    for name in MODULE_DIRS:
        source = ROOT / name
        if not source.is_dir():
            continue
        for path in source.rglob("*.py"):
            if path.is_symlink() or any(x.startswith(".") or x in ("tests", "__pycache__") for x in path.relative_to(source).parts):
                continue
            target = stage / path.relative_to(ROOT)
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(path, target)
    for name in ASSET_DIRS:
        source = ROOT / name
        if not source.is_dir():
            continue
        for path in source.rglob("*"):
            if path.is_file() and not path.is_symlink() and path.suffix.lower() in ASSET_SUFFIXES:
                target = stage / path.relative_to(ROOT)
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(path, target)
    shutil.copy2(ROOT / "requirements.txt", stage / "requirements.txt")

def zip_tree(source, destination):
    files = [p for p in source.rglob("*") if p.is_file()]
    if not files:
        raise RuntimeError("Empty build")
    for path in files:
        if path.suffix.lower() in BLOCKED_SUFFIXES or path.name.lower() in {
            "licencia.json", "login_recordado.json", "sesiones_web.json", "device_id.txt", "client_api_key",
        }:
            # PyInstaller may include dependency public CA bundles; these are
            # not merchant certificates. Fail closed until explicitly reviewed.
            if (path.name == "cacert.pem" and "certifi" in path.parts) or (path.name == "base_library.zip" and path.relative_to(source).as_posix() == "_internal/base_library.zip"):
                continue
            raise RuntimeError(f"Unexpected sensitive file in distribution: {path.name}")
    with zipfile.ZipFile(destination, "w", zipfile.ZIP_DEFLATED) as out:
        for path in files:
            out.write(path, path.relative_to(source))

def windows_setup(role, source, output):
    """Use the exact same checked build tree as the portable artifact."""
    iscc = shutil.which("ISCC.exe")
    if not iscc:
        for folder in (os.environ.get("ProgramFiles(x86)"), os.environ.get("ProgramFiles")):
            if folder:
                candidate = Path(folder) / "Inno Setup 6" / "ISCC.exe"
                if candidate.is_file():
                    iscc = str(candidate)
                    break
    if not iscc:
        raise RuntimeError("Inno Setup 6 no instalado")
    expected = "kiosmico.exe" if role == "pos" else "intrashopserver.exe"
    executables = [p for p in source.iterdir() if p.is_file() and p.name.lower() == expected]
    if len(executables) != 1:
        raise RuntimeError(f"No se encontró el ejecutable principal: {expected}")
    run(iscc, f"/DBuildDir={source.resolve()}", f"/DOutputDir={output.resolve()}",
        f"/DRole={role}", f"/DAppExe={executables[0].name}",
        str(ROOT / "distribution" / "windows_setup.iss"), cwd=ROOT)

def linux_setup(role, source, output):
    """Make an assisted per-user bundle from the already validated build tree."""
    prefix = "Kiosmico" if role == "pos" else "IntraShopServer"
    executable = "kiosmico" if role == "pos" else "IntraShopServer"
    if not (source / executable).is_file():
        raise RuntimeError(f"Missing Linux executable: {executable}")
    with tempfile.TemporaryDirectory(prefix="intrashop-linux-setup-") as tmp:
        root = Path(tmp)
        script = root / "Instalar.sh"
        shutil.copy2(ROOT / "distribution" / "linux_install.sh", script)
        script.chmod(0o755)
        (root / "role.txt").write_text(role, encoding="ascii")
        with tarfile.open(output / f"{prefix}-linux-setup.tar.gz", "w:gz") as archive:
            archive.add(script, arcname="Instalar.sh")
            archive.add(root / "role.txt", arcname="role.txt")
            archive.add(source, arcname="payload")

def build(role, output, platform):
    with tempfile.TemporaryDirectory(prefix="intrashop-build-") as tmp:
        stage = Path(tmp)
        copy_modules(stage)
        if role == "pos":
            target = "windows" if platform == "windows" else "linux"
            cli = shutil.which("flet")
            if not cli:
                raise RuntimeError("Flet CLI no instalado")
            # Flet 1.x accepts project metadata from pyproject.toml; avoid legacy flags.
            (stage / "pyproject.toml").write_text(
                '[project]\nname = "kiosmico"\nversion = "0.1.0"\n'
                'requires-python = ">=3.12,<3.13"\n'
                + "dependencies = " + json.dumps([line.split("#", 1)[0].strip() for line in (stage / "requirements.txt").read_text(encoding="utf-8").splitlines() if line.split("#", 1)[0].strip()]) + "\n"
                +
                '[tool.flet]\norg = "com.facundohernandez"\nproduct = "Kiosmico"\n'
                '[tool.flet.app]\npath = "."\n', encoding="utf-8")
            run(cli, "build", target, "--org", "com.facundohernandez", "--module-name", "main", "--yes", "--no-rich-output", cwd=stage)
            source = stage / "build" / target
            zip_tree(source, output / f"Kiosmico-{platform}-portable.zip")
            if platform == "windows":
                windows_setup(role, source, output)
            else:
                linux_setup(role, source, output)
        else:
            storefront = ROOT / "intrashop" / "dist"
            if not (storefront / "index.html").is_file():
                raise RuntimeError("Build Astro first")
            shutil.copytree(storefront, stage / "intrashop" / "dist")
            # Bundle the static storefront, not the source repository.
            data = [("intrashop/dist", "intrashop/dist")]
            for name in ASSET_DIRS:
                if (stage / name).is_dir():
                    data.append((name, name))
            args = [sys.executable, "-m", "PyInstaller", "--noconfirm", "--clean",
                    "--onedir", "--name", "IntraShopServer",
                    "--collect-submodules", "uvicorn", "--collect-submodules", "services",
                    "--collect-submodules", "core", "--collect-submodules", "adapters"]
            if platform == "windows":
                args.append("--windowed")
            for source, dest in data:
                args += ["--add-data", f"{source}{os.pathsep}{dest}"]
            run(*args, "pos_server.py", cwd=stage)
            source = stage / "dist" / "IntraShopServer"
            zip_tree(source, output / f"IntraShopServer-{platform}-portable.zip")
            if platform == "windows":
                windows_setup(role, source, output)
            else:
                linux_setup(role, source, output)

def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("role", choices=["pos", "servidor"])
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--platform", required=True, choices=["windows", "linux"])
    args = parser.parse_args()
    output = args.output.resolve()
    output.mkdir(parents=True, exist_ok=True)
    build(args.role, output, args.platform)

if __name__ == "__main__":
    main()
