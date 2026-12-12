"""Build the offline sandbox archive from tracked sources and the pinned SQLGlot wheel."""
from base64 import urlsafe_b64encode
from hashlib import sha256
from importlib import metadata
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo
import argparse
import sys

ROOT = Path(__file__).resolve().parents[1]
PACKAGE = ROOT / "json-subfield-lineage"
sys.path.insert(0, str(PACKAGE / "scripts"))
from release_info import SQLGLOT_VERSION, VERSION


def sources():
    for name in ("SKILL.md", "README.md", "requirements.txt"):
        yield name, (PACKAGE / name).read_bytes()
    for directory, suffix in (("scripts", ".py"), ("tests", ".py"), ("references", ".md")):
        for path in (PACKAGE / directory).rglob("*" + suffix):
            if "vendor" not in path.relative_to(PACKAGE).parts:
                yield path.relative_to(PACKAGE).as_posix(), path.read_bytes()


def dependency():
    dist = metadata.distribution("sqlglot")
    if dist.version != SQLGLOT_VERSION:
        raise SystemExit(f"Expected sqlglot {SQLGLOT_VERSION}, found {dist.version}")
    # Only files listed by the installed wheel. Never copy an entire site-packages
    # directory, editable checkout, cache, or machine-specific installer records.
    info = f"sqlglot-{dist.version}.dist-info/"
    include = {info + part for part in ("licenses/LICENSE", "METADATA", "WHEEL")}
    for entry in dist.files or ():
        name = entry.as_posix()
        if name not in include and not (name.startswith("sqlglot/") and name.endswith((".py", ".typed"))):
            continue
        if ".." in entry.parts:
            raise ValueError(f"Unexpected wheel path {name}")
        data = entry.locate().read_bytes()
        digest = urlsafe_b64encode(sha256(data).digest()).decode().rstrip("=")
        if not entry.hash or entry.hash.mode != "sha256" or entry.hash.value != digest:
            raise ValueError(f"Distribution hash mismatch for {name}")
        yield "scripts/cli/vendor/" + name, data


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, default=ROOT / "review_packages" / f"DataAgent-JSON-Lineage-v{VERSION}.zip")
    out = parser.parse_args().out
    files = dict(sources())
    files.update(dependency())
    for name in ("sqlglot/__init__.py", "sqlglot/_version.py", f"sqlglot-{SQLGLOT_VERSION}.dist-info/licenses/LICENSE"):
        if "scripts/cli/vendor/" + name not in files:
            raise ValueError(f"Missing SQLGlot wheel file {name}")
    if f'engine_package: "{VERSION}"' not in files["SKILL.md"].decode():
        raise ValueError("Update the package version in SKILL.md")
    files["SHA256SUMS"] = "".join(f"{sha256(files[p]).hexdigest()}  {p}\n" for p in sorted(files)).encode()
    out.parent.mkdir(parents=True, exist_ok=True)
    with ZipFile(out, "w") as archive:
        for name, data in sorted(files.items()):
            info = ZipInfo(PACKAGE.name + "/" + name, date_time=(1980,1,1,0,0,0))
            info.create_system = 3
            info.external_attr = 0o100644 << 16
            archive.writestr(info, data, compress_type=ZIP_DEFLATED, compresslevel=9)
    print(f"{sha256(out.read_bytes()).hexdigest()}  {out}")


if __name__ == "__main__":
    main()
