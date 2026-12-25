import os
import stat
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def test_package_runtime_is_readable_under_restrictive_umask(tmp_path: Path) -> None:
    source = tmp_path / "src"
    runtime = source / "runtime" / "skynet_agent"
    runtime.mkdir(parents=True, mode=0o700)
    module = runtime / "__init__.py"
    module.write_text("# package regression fixture\n")
    module.chmod(0o600)
    (source / "runtime.txt").write_text(f"# generated in {source}\n")
    target = tmp_path / "target"
    release = target / "release"
    release.mkdir(parents=True)
    for binary in ("skynetd", "skynet-overlay", "skynet-probe", "skynet-stop"):
        (release / binary).touch()
    package = tmp_path / "pkg"
    subprocess.run(
        ["bash", "-ec", "umask 077; source PKGBUILD; package_skynet"],
        cwd=ROOT / "packaging",
        env={
            **os.environ,
            "startdir": str(ROOT / "packaging"),
            "srcdir": str(source),
            "pkgdir": str(package),
            "CARGO_TARGET_DIR": str(target),
        },
        capture_output=True,
        check=True,
    )
    installed = package / "usr/lib/skynet/agent/skynet_agent"
    assert stat.S_IMODE(installed.stat().st_mode) & 0o005 == 0o005
    assert (installed / module.name).stat().st_mode & stat.S_IROTH
    licenses = package / "usr/share/licenses/skynet"
    assert {p.name for p in licenses.iterdir()} >= {"LICENSE", "Cargo.lock", "uv.lock"}
    assert all(os.fsencode(source) not in p.read_bytes() for p in licenses.iterdir())
