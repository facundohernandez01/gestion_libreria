from pathlib import Path
import json
import pytest
from distribution.collect_suite import collect

def test_collect_requires_assisted_windows_setups(tmp_path):
    source = tmp_path / "incoming"
    for role, prefix in (("pos", "Kiosmico"), ("servidor", "IntraShopServer"), ("totem", "IntraShop")):
        for os_name, runner in (("windows", "windows-latest"), ("linux", "ubuntu-24.04")):
            folder = source / f"suite-{role}-{runner}"
            folder.mkdir(parents=True)
            name = f"{prefix}-{os_name}-portable.zip" if role != "totem" else ("IntraShop.msi" if os_name == "windows" else "IntraShop.deb")
            (folder / name).write_bytes(b"test build")
    with pytest.raises(RuntimeError, match="Missing assisted Windows setup"):
        collect(source, tmp_path / "incomplete")
    for role, prefix in (("pos", "Kiosmico"), ("servidor", "IntraShopServer")):
        (source / f"suite-{role}-windows-latest" / f"{prefix}-windows-setup.exe").write_bytes(b"test setup")
    with pytest.raises(RuntimeError, match="Missing assisted Linux setup"):
        collect(source, tmp_path / "incomplete-linux")
    for role, prefix in (("pos", "Kiosmico"), ("servidor", "IntraShopServer")):
        (source / f"suite-{role}-ubuntu-24.04" / f"{prefix}-linux-setup.tar.gz").write_bytes(b"test setup")
    output = tmp_path / "complete"
    collect(source, output)
    manifest = json.loads((output / "manifest.json").read_text())
    assert len(manifest["artifacts"]) == 10
    assert all(len(row["sha256"]) == 64 for row in manifest["artifacts"])
