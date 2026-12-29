"""Build deterministically without packing a client, trust root or environment."""

from io import BytesIO
from pathlib import Path
from zipfile import ZipFile, ZipInfo

SOURCES = (
    "__init__",
    "protocol",
    "storage",
    "worker",
    "accounting",
    "matrix",
    "schema",
)


def build() -> bytes:
    root = Path(__file__).resolve().parent
    out = BytesIO()
    with ZipFile(out, "w") as z:
        for name in SOURCES:
            path = root / (name + ".py")
            if path.is_symlink() or not path.is_file():
                raise ValueError("invalid_source")
            z.writestr(ZipInfo("lab/" + path.name), path.read_bytes())
        z.writestr(ZipInfo("__main__.py"), "from lab.worker import main\nmain()\n")
    return out.getvalue()
