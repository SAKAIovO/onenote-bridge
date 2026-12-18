"""Build and verify a workspace candidate in a previously nonexistent directory."""
import argparse
import hashlib
import json
import subprocess
import sys
import tarfile
import tempfile
import tomllib
import zipfile
from pathlib import Path, PurePosixPath

ROOT = Path(__file__).resolve().parents[1]


def build(kind, source, output):
    subprocess.run(["uv", "build", "--" + kind, "--python", sys.executable, "--no-create-gitignore",
                    "--out-dir", str(output), str(source)], cwd=ROOT, check=True)


def wheel_contents(path, expected, license_bytes):
    with zipfile.ZipFile(path) as archive:
        files = {i.filename: archive.read(i) for i in archive.infolist() if not i.is_dir()}
        if len(files) != len([i for i in archive.infolist() if not i.is_dir()]):
            raise ValueError("Duplicate wheel member")
    payload = {k: v for k, v in files.items() if k.startswith("onenote_bridge/")}
    if payload != expected:
        raise ValueError("Workspace and wheel package contents differ")
    dist_info = path.name.removesuffix("-py3-none-any.whl") + ".dist-info/"
    expected_meta = {dist_info + k for k in ("METADATA", "RECORD", "WHEEL", "entry_points.txt",
                                             "licenses/LICENSE")}
    if set(files) - set(payload) != expected_meta:
        raise ValueError("Unexpected wheel metadata or extra payload")
    if files[dist_info + "licenses/LICENSE"] != license_bytes:
        raise ValueError("Wheel LICENSE differs from workspace")
    return files


def candidate(output):
    output = output.resolve()
    if output == ROOT / "dist" or ROOT / "dist" in output.parents:
        raise ValueError("Choose a fresh candidate directory outside dist")
    output.mkdir(parents=True, exist_ok=False)
    expected = {p.relative_to(ROOT / "src").as_posix(): p.read_bytes()
                for p in (ROOT / "src/onenote_bridge").rglob("*.py")}
    license_bytes = (ROOT / "LICENSE").read_bytes()
    build("wheel", ROOT, output)
    build("sdist", ROOT, output)
    wheel, = output.glob("*.whl")
    sdist, = output.glob("*.tar.gz")
    direct = wheel_contents(wheel, expected, license_bytes)
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    version = project["version"]
    prefix = "onenote_bridge-" + version
    if sdist.name != prefix + ".tar.gz" or wheel.name != prefix + "-py3-none-any.whl":
        raise ValueError("Unexpected project name or candidate version")
    source_files = {"src/" + k: v for k, v in expected.items()}
    source_files.update({name: (ROOT / name).read_bytes()
                         for name in (".gitignore", "LICENSE", "README.md", "pyproject.toml")})
    with tarfile.open(sdist) as archive:
        entries = [m for m in archive if not m.isdir()]
        names = {m.name for m in entries}
        if (len(names) != len(entries) or names != {prefix + "/" + k for k in (*source_files, "PKG-INFO")}
                or not all(m.isfile() and PurePosixPath(m.name).parts[0] == prefix for m in entries)):
            raise ValueError("Unexpected source distribution member")
        for name, data in source_files.items():
            if archive.extractfile(prefix + "/" + name).read() != data:
                raise ValueError("Source distribution differs from workspace: " + name)
    with tempfile.TemporaryDirectory(prefix="onenote-rebuild-") as tmp:
        build("wheel", sdist, Path(tmp))
        rebuilt = wheel_contents(Path(tmp) / wheel.name, expected, license_bytes)
        if rebuilt != direct:
            raise ValueError("Independently built wheel contents differ")
    manifest = {"kind": "workspace_candidate", "version": version, "package_files": len(expected),
                "sha256": {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in (wheel, sdist)}}
    (output / "candidate.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    return manifest


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    print(json.dumps(candidate(parser.parse_args().output), indent=2))
