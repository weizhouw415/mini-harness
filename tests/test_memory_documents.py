import pytest

from harness.memory.documents import MemoryDocuments, TEMPLATES, generated_line
from harness.storage.sqlite import Conflict, NotFound, RunStore

OWNER = "installation"
USER = "USER.md"
DAY = "memory/2026-12-27.md"


@pytest.fixture
def docs(tmp_path):
    return MemoryDocuments(RunStore(tmp_path))


def test_files_seeded_once_with_owner_and_day_isolation(docs):
    assert docs.list(OWNER) == list(TEMPLATES)
    assert (docs.root / USER).read_text() == TEMPLATES[USER]
    docs.save(OWNER, USER, "A", 1)
    docs.save("../sender", USER, "B", 1)
    docs.save(OWNER, DAY, "# Today", 0)
    docs.save(OWNER, "memory/2026-12-26.md", "# Yesterday", 0)
    assert docs.list(OWNER)[-2:] == [DAY, "memory/2026-12-26.md"]
    with pytest.raises(NotFound):
        docs.read("../sender", DAY)
    with pytest.raises(NotFound):
        docs.read("other-owner", USER, version=2)
    reopened = MemoryDocuments(docs.runs)
    assert reopened.read(OWNER, USER)["content"] == "A"
    assert reopened.read("../sender", USER)["content"] == "B"
    assert reopened.read("new-owner", USER)["content"] == TEMPLATES[USER]


def test_external_edit_conflicts_and_history(docs):
    path = docs.root / USER
    path.write_text("Offline edit")
    with pytest.raises(Conflict):
        docs.save(OWNER, USER, "Stale", 1)
    assert path.read_text() == "Offline edit"
    docs.save(OWNER, USER, "New", 2)
    assert docs.restore(OWNER, USER, 2, 3)["content"] == "Offline edit"
    assert docs.reset(OWNER, USER, 4)["content"] == TEMPLATES[USER]
    history = docs.versions(OWNER, USER)
    assert [row["source"] for row in history] == ["reset", "restore", "edit", "external", "template"]
    assert all("content" not in row for row in history)
    assert docs.read(OWNER, USER, 3)["content"] == "New"
    with pytest.raises(Conflict):
        docs.reset(OWNER, USER, 1)
    with pytest.raises(NotFound):
        docs.restore(OWNER, USER, 99, 5)


def test_dream_maintains_lines_without_overwriting_edits(docs):
    entries = [{"id": "a", "content": "甲\n乙"}, {"id": "b", "content": "丙"}]
    result = docs.generate(OWNER, USER, entries)
    assert result["generated"] == {"a": generated_line("甲 乙"), "b": "- 丙"}
    assert docs.generate(OWNER, USER, entries) == result
    content = result["content"].replace("甲 乙", "手动修改")
    docs.save(OWNER, USER, content, result["version"])
    entries[1]["content"] = "updated"
    result = docs.generate(OWNER, USER, entries)
    assert result["suppressed"] == ["a"]
    assert result["content"] == content.replace("丙", "updated")
    assert docs.generate(OWNER, USER, [])["generated"] == {}
    refreshed = docs.generate(OWNER, USER, entries)
    assert refreshed["suppressed"] == ["a"]
    assert refreshed["generated"] == {"b": "- updated"}
    path = docs.root / USER
    path.write_text("外部编辑完全替换")
    refreshed = docs.generate(OWNER, USER, entries)
    assert refreshed["suppressed"] == ["a", "b"]
    assert refreshed["content"] == path.read_text() == "外部编辑完全替换"
    for name in ("SOUL.md", "IDENTITY.md", "AGENTS.md"):
        with pytest.raises(ValueError):
            docs.generate(OWNER, name, entries)


def test_forget_in_transaction_redacts_daily_history_and_owner_copies(docs):
    entries = [{"id": "a", "content": "早期偏好"}, {"id": "b", "content": "保留"}]
    docs.generate(OWNER, USER, entries)
    entries[0]["content"] = "最新偏好"
    docs.generate(OWNER, USER, entries)
    docs.generate(OWNER, DAY, entries)
    docs.save("someone-else", USER, "最新偏好", 1)
    (docs.root / "TOOLS.md").write_text("备注\n最新偏好\n")
    with docs.runs.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        docs.forget("a", owner=OWNER, content="最新偏好", db=db)
    assert docs.read("someone-else", USER)["content"] == "最新偏好"
    assert docs.read(OWNER, "TOOLS.md")["content"] == "备注\n"
    for name in (USER, DAY):
        assert docs.read(OWNER, name)["generated"] == {"b": "- 保留"}
        for row in docs.versions(OWNER, name):
            version = docs.read(OWNER, name, row["version"])
            assert "早期偏好" not in version["content"] and "最新偏好" not in version["content"]
            assert "a" not in version["generated"]
    assert "早期偏好" not in docs.restore(OWNER, USER, 2, 4)["content"]


@pytest.mark.parametrize("name", ["../USER.md", "memory/../USER.md", "memory/2025-02-29.md",
                                  "memory/2026-10-32.md", "/etc/passwd", "unknown.md", "memory\\USER.md"])
def test_reject_unsafe_paths(docs, name):
    with pytest.raises(ValueError):
        docs.save(OWNER, name, "x", 0)


def test_symlink_and_credential_handling(docs, tmp_path):
    path = docs.root / USER
    target = tmp_path / "private"
    target.write_text("private")
    path.unlink()
    path.symlink_to(target)
    (docs.root / "memory").symlink_to(tmp_path, target_is_directory=True)
    reopened = MemoryDocuments(docs.runs)
    with pytest.raises(ValueError):
        reopened.read(OWNER, USER)
    with pytest.raises(ValueError):
        reopened.save(OWNER, DAY, "overwritten", 0)
    assert target.read_text() == "private"
    assert not (tmp_path / "2026-12-27.md").exists()
    for value in ("api_key=example", "Authorization: Bearer abcdef", "中文" * 12000):
        with pytest.raises(ValueError):
            reopened.save(OWNER, "MEMORY.md", value, 1)
    (docs.root / "MEMORY.md").write_text("api_key=example")
    with pytest.raises(ValueError):
        reopened.read(OWNER, "MEMORY.md")
    with docs.runs.connect() as db:
        assert not db.execute("SELECT 1 FROM memory_documents WHERE content LIKE '%api_key%'").fetchone()


def test_pending_cleanup_cannot_reimport_private_data_or_edit_manual_only_docs(docs, monkeypatch):
    entries = [{"id": "private", "content": "私人事实"}]
    docs.generate(OWNER, USER, entries)
    docs.save(OWNER, "SOUL.md", "私人事实", 1)
    with monkeypatch.context() as patch:
        def deny(*args):
            raise PermissionError("locked")

        patch.setattr("harness.memory.documents._write_file", deny)
        docs.forget("private", OWNER, "私人事实")
        with pytest.raises(PermissionError):
            docs.read(OWNER, USER)
    assert "私人事实" not in docs.read(OWNER, USER)["content"]
    assert "私人事实" not in (docs.root / USER).read_text()
    assert docs.read(OWNER, "SOUL.md")["content"] == "私人事实"
    with pytest.raises(Conflict):
        docs.save(OWNER, USER, "旧编辑器缓存\n- 私人事实", 2)
