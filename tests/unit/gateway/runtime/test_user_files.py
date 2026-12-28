"""在真实文件系统上核验用户文件的原子发布、权限和路径身份。"""

import os
import subprocess

import pytest

from app.gateway.runtime.user_files import GatewayUserFiles, UserFileConflict
from app.schemas.gateway.user_data import GatewayUserDataFileSaveRequest


@pytest.fixture
def home(tmp_path):
    root = tmp_path / "consumer"
    root.mkdir()
    return root


@pytest.fixture
def files(home):
    return GatewayUserFiles(home, "gateway_" + "a" * 32)


@pytest.fixture
def candidate(files):
    return GatewayUserDataFileSaveRequest(
        kind="skills", name="demo", text="---\nname: demo\ndescription: demo\n---\n候选",
        revision=files.read("skills", "demo").revision, operation_id="new_skill",
    )


def test_invalid_user_file_is_a_preview_conflict(home, files):
    (home / "AGENTS.md").write_bytes(b"\xff")
    with pytest.raises(UserFileConflict, match="UTF-8"):
        files.read("instructions", "AGENTS.md")


def test_preview_does_not_create_and_original_absence_cannot_overwrite(home, files, candidate):
    assert not (home / "skills").exists()
    path = home / "skills/demo/SKILL.md"
    path.parent.mkdir(parents=True)
    path.write_text("并发创建", encoding="utf-8")
    with pytest.raises(UserFileConflict):
        files.write(candidate, lambda: None)
    before = files.read("skills", "demo")
    original = path.with_suffix(".original")
    path.rename(original)
    path.write_bytes(original.read_bytes())
    with pytest.raises(UserFileConflict):
        files.write(candidate.model_copy(update={"revision": before.revision}), lambda: None)
    assert path.read_text(encoding="utf-8") == "并发创建"


@pytest.mark.parametrize("link", ["skills", "skills/demo"])
@pytest.mark.parametrize("existing", [False, True])
def test_preview_followed_by_directory_substitution(home, tmp_path, files, candidate, link, existing):
    outside = tmp_path / "outside"
    directory = home / link
    directory.parent.mkdir(exist_ok=True)
    if existing:
        files.write(candidate, lambda: None)
        baseline = files.read("skills", "demo")
        assert baseline.text == candidate.text
        candidate = candidate.model_copy(update={"revision": baseline.revision, "text": candidate.text + "修改"})
        directory.rename(outside)
    else:
        outside.mkdir()
    if os.name == "nt":
        subprocess.run(["cmd.exe", "/d", "/c", "mklink", "/J", str(directory), str(outside)], check=True, timeout=5)
    else:
        directory.symlink_to(outside, target_is_directory=True)
    try:
        with pytest.raises(UserFileConflict, match="链接或重解析点"):
            files.read("skills", "demo")
        with pytest.raises(UserFileConflict, match="链接或重解析点"):
            files.write(candidate, lambda: None)
        if existing:
            original, = outside.rglob("SKILL.md")
            assert original.read_text(encoding="utf-8") == baseline.text
        else:
            assert not list(outside.iterdir())
    finally:
        if os.name == "nt":
            directory.rmdir()
        else:
            directory.unlink()


def test_authorization_must_survive_until_atomic_publication(home, files, candidate):
    checks = 0

    def authorize():
        nonlocal checks
        checks += 1
        if checks > 1:
            raise PermissionError("写入前撤权")

    with pytest.raises(PermissionError, match="写入前撤权"):
        files.write(candidate, authorize)
    assert checks == 2 and not list((home / "skills/demo").iterdir())


@pytest.mark.parametrize(("kind", "name"), [
    ("skills", "../outside"), ("skills", "plugin/skill"), ("instructions", "gateway.jsonc"),
])
def test_files_are_not_arbitrary_paths(files, kind, name):
    with pytest.raises(ValueError):
        files.read(kind, name)
