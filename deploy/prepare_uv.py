"""Prepare a pinned Linux build tool from its PyPI wheel, without installing it globally."""
import hashlib
import platform
from pathlib import Path
import re
import subprocess
import sys
from urllib.parse import urljoin
import zipfile

VERSION = "0.13.9"
BASE = "https://mirrors.aliyun.com/pypi/simple/uv/"

if sys.platform != "linux" or platform.machine().lower() not in {"x86_64", "amd64"}:
    raise SystemExit("This optional build helper targets Linux x86_64")
root = Path(__file__).resolve().parent
page = subprocess.check_output(["curl", "-fLsS", "--max-time", "30", BASE], text=True)
links = [url for url in re.findall(r'href="([^"]+)"', page)
         if f"uv-{VERSION}-" in url and "manylinux" in url and "x86_64" in url and ".whl" in url]
if not links:
    raise SystemExit("Pinned uv wheel was not found")
url, _, fragment = urljoin(BASE, links[0]).partition("#")
wheel = root / "uv-tool.whl"
subprocess.run(["curl", "-fLsS", "--max-time", "120", "-o", str(wheel), url], check=True)
if fragment.startswith("sha256="):
    assert hashlib.sha256(wheel.read_bytes()).hexdigest() == fragment.split("=", 1)[1]
with zipfile.ZipFile(wheel) as bundle:
    assert bundle.testzip() is None
    binaries = [name for name in bundle.namelist() if name.endswith("/uv")]
    assert len(binaries) == 1
    (root / "uv").write_bytes(bundle.read(binaries[0]))
(root / "uv").chmod(0o755)
subprocess.run([str(root / "uv"), "--version"], check=True)
