"""Build the Windows patch archive."""
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile

root = Path(__file__).resolve().parents[1]
paths = (root / "tools/patch-files.txt").read_text(encoding="utf-8").splitlines()
out = root / "dist/ok-nte-v1.6.3-optimized.1-windows-patch.zip"
out.parent.mkdir(exist_ok=True)
with ZipFile(out, "w", ZIP_DEFLATED, compresslevel=9) as archive:
    for filename in ("README.md", "LICENSE", "LICENSE-MaaNTE", "NOTICE.md"):
        archive.write(root / filename, filename)
    for filename in ("install.ps1", "patch-files.txt"):
        archive.write(root / "tools" / filename, filename)
    for path in paths:
        archive.write(root / path, "payload/" + path)

with ZipFile(out) as archive:
    if archive.testzip() is not None:
        raise RuntimeError(f"Archive verification failed for {out}")
print(out)
