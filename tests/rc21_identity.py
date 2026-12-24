"""Bind each disposable RC21 experiment to the installed runtime and fixture."""
from hashlib import sha256
from pathlib import Path
import zipfile

WHEEL = "mergerfs_quota-0.3.0rc21-py3-none-any.whl"
STOCK = "c7a2186a4bd1cb10002c362731942946a14e12b63b2d84b5406bdcb459b56d98"


def digest(paths):
    h = sha256()
    for name,data in sorted(paths):
        h.update(name.encode() + b"\x00" + sha256(data).digest())
    return h.hexdigest()


def expected(wheel, config, tests):
    with zipfile.ZipFile(wheel) as z:
        modules = digest((Path(n).name,z.read(n)) for n in z.namelist()
                         if n.startswith("mergerfs_quota/") and n.endswith(".py"))
    return dict(wheel=sha256(wheel.read_bytes()).hexdigest(), modules=modules,
                config=sha256(config.read_bytes()).hexdigest(), mergerfs=STOCK,
                tests=digest((p.name,p.read_bytes()) for p in tests.iterdir()
                             if p.suffix in (".py",".sh",".service")))


def installed():
    import os
    from mergerfs_quota import events
    root = Path(events.__file__).resolve().parent
    from importlib.metadata import version as installed_version
    tag = installed_version("mergerfs-quota")
    if tag not in ("0.3.0rc21", "0.3.0rc22", "0.3.0rc23","0.3.0rc23+fix1","0.3.0rc24","0.3.0rc24+fix1"):
        raise ValueError("unrecognized release")
    version = Path("/opt/mergerfs-quota") / tag
    if version not in root.parents or root.parent.name != "site-packages":
        raise ValueError("not the isolated installation")
    ident = expected(version/WHEEL.replace("0.3.0rc21", tag),Path("/tmp/config.json"),Path(__file__).parent)
    pid = int(os.getxattr("/tmp/whole/.mergerfs","user.mergerfs.pid"))
    if (digest((p.name,p.read_bytes()) for p in root.glob("*.py")) != ident["modules"]
            or sha256(Path(f"/proc/{pid}/exe").read_bytes()).hexdigest() != STOCK):
        raise ValueError("installed modules or mergerfs differ from approved build")
    return ident
