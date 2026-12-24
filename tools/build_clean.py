"""Build from a fresh snapshot with pinned offline build tools. No source-tree imports."""
import hashlib
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import venv
import zipfile

ROOT=Path(__file__).resolve().parents[1]
TOOLS={"pip-25.1.1-py3-none-any.whl":"2913a38a2abf4ea6b64ab507bd9e967f3b53dc1ede74b01b0931e1ce548751af",
       "setuptools-84.2.1-py3-none-any.whl":"ca140b45d5325a9478f880e351484f62fef15f336462e449ca0c03c873d589c2"}


def build(tools, out):
    for name,digest in TOOLS.items():
        if hashlib.sha256((tools/name).read_bytes()).hexdigest()!=digest:
            raise SystemExit("wrong build tool: "+name)
    pip,backend=[tools/name for name in TOOLS]
    out.mkdir(exist_ok=False)
    with tempfile.TemporaryDirectory() as tmp:
        t=Path(tmp)
        modules=sorted((ROOT/"mergerfs_quota").glob("*.py"))
        files=[ROOT/"pyproject.toml",ROOT/"README.md",ROOT/"LICENSE",*modules]
        archive=out/"build-inputs.zip"
        with zipfile.ZipFile(archive,"x") as z:
            for p in files:
                if p.is_symlink():
                    raise ValueError("unexpected symlink")
                z.writestr(zipfile.ZipInfo(p.relative_to(ROOT).as_posix(),(2026,12,23,0,0,0)),
                           p.read_bytes(),compress_type=zipfile.ZIP_DEFLATED)
        with zipfile.ZipFile(archive) as z:
            z.extractall(t/"src")
        # PEP517 launches another Python process without the parent's -S.
        # Isolate the interpreter itself so the backend cannot load host
        # site-packages or their .pth hooks. Bootstrap only pinned tools.
        venv.EnvBuilder(with_pip=False, system_site_packages=False).create(t/"venv")
        python = t/"venv/bin/python"
        env=dict(HOME=tmp,PATH="/usr/bin:/bin",TZ="UTC",SOURCE_DATE_EPOCH="1797984000",
                 PYTHONPATH=str(pip), PIP_CONFIG_FILE=os.devnull,
                 PYTHONNOUSERSITE="1", PYTHONDONTWRITEBYTECODE="1")
        cmd=[str(python),"-B","-m","pip","--isolated","--disable-pip-version-check"]
        flags=["--no-index","--no-deps","--no-cache-dir"]
        subprocess.run(cmd+["install",*flags,"--target",str(t/"tools"),str(backend)],env=env,cwd=t,check=True)
        env["PYTHONPATH"]+=os.pathsep+str(t/"tools")
        subprocess.run(cmd+["wheel",*flags,"--no-build-isolation","--wheel-dir",str(out),"."],
                       env=env,cwd=t/"src",check=True)
    wheel,=out.glob("*.whl")
    with zipfile.ZipFile(wheel) as z:
        if {n for n in z.namelist() if n.endswith(".py")}!={p.relative_to(ROOT).as_posix() for p in modules}:
            raise ValueError("module list changed")
        for p in modules:
            if z.read(p.relative_to(ROOT).as_posix())!=p.read_bytes():
                raise ValueError("module differs: "+p.name)
        licenses=[n for n in z.namelist() if n.endswith(".dist-info/licenses/LICENSE")]
        if len(licenses)!=1 or z.read(licenses[0])!=(ROOT/"LICENSE").read_bytes():
            raise ValueError("wheel license missing or differs")
    print(hashlib.sha256(wheel.read_bytes()).hexdigest(),wheel.name)


if __name__=="__main__":
    build(*(Path(arg).resolve() for arg in sys.argv[1:]))
