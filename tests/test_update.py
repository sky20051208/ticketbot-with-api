"""線上更新（update.py）：套用 zip 不動使用者的東西、補 config 新欄位、版本判斷（不連網）。"""
import io
import json
import zipfile

import pytest

import update


def _zip(path, files: dict):
    with zipfile.ZipFile(path, "w") as z:
        for name, data in files.items():
            z.writestr("TicketBot_朋友版/" + name, data)
    return path


def test_apply_keeps_user_files(tmp_path):
    root = tmp_path / "app"
    (root / "profiles").mkdir(parents=True)
    (root / "profiles" / "keep.json").write_text("mine", encoding="utf-8")
    (root / "config.py").write_text("SECRET = 'mine'", encoding="utf-8")
    (root / "config_local.py").write_text("X = 1", encoding="utf-8")
    (root / "run.py").write_text("old", encoding="utf-8")
    zp = _zip(tmp_path / "u.zip", {
        "run.py": "new", "config.py": "SECRET = 'public'", "config_local.py": "X = 2",
        "profiles/keep.json": "overwritten", "sub/new.py": "added", "VERSION": "v1\n"})
    written, skipped = update.apply_zip(zp, root)
    assert (root / "run.py").read_text() == "new"
    assert (root / "sub" / "new.py").read_text() == "added"
    assert (root / "config.py").read_text() == "SECRET = 'mine'"
    assert (root / "config_local.py").read_text() == "X = 1"
    assert (root / "profiles" / "keep.json").read_text() == "mine"
    assert update.local_version(root) == "v1"
    assert (written, skipped) == (3, 3)


def test_zip_cannot_escape_folder(tmp_path):
    root = tmp_path / "app"
    root.mkdir()
    zp = tmp_path / "evil.zip"
    with zipfile.ZipFile(zp, "w") as z:
        z.writestr("TicketBot_朋友版/../../escaped.txt", "x")
    with pytest.raises(RuntimeError):
        update.apply_zip(zp, root)
    assert not (tmp_path / "escaped.txt").exists()


def test_merge_config_adds_only_missing(tmp_path):
    (tmp_path / "config.py.example").write_text(
        "A = ''\n# 新欄位說明\nNEW_FIELD = 5   # 預設\nOTHER = [\n  1,\n]\n"
        "# --- 個人覆寫\ntry:\n    from config_local import *\nexcept ImportError:\n    pass\n", encoding="utf-8")
    (tmp_path / "config.py").write_text(
        "A = 'my-secret'\nOTHER = [9]\n# --- 個人覆寫\ntry:\n    from config_local import *\nexcept ImportError:\n    pass\n", encoding="utf-8")
    assert update.merge_config(tmp_path) == ["NEW_FIELD"]
    text = (tmp_path / "config.py").read_text(encoding="utf-8")
    assert "A = 'my-secret'" in text and "OTHER = [9]" in text
    assert "# 新欄位說明\nNEW_FIELD = 5" in text
    assert text.index("NEW_FIELD") < text.index("# --- 個人覆寫")     # config_local 仍然最後蓋
    ns = {}
    exec(compile(text, "config.py", "exec"), ns)
    assert ns["NEW_FIELD"] == 5 and ns["A"] == "my-secret"
    assert update.merge_config(tmp_path) == []                       # 再跑一次不重複補


def test_merge_config_creates_from_example(tmp_path):
    (tmp_path / "config.py.example").write_text("A = 1\n", encoding="utf-8")
    assert update.merge_config(tmp_path) == []
    assert (tmp_path / "config.py").read_text() == "A = 1\n"


def _fake_release(monkeypatch, tag):
    monkeypatch.setattr(update, "latest_release",
                        lambda: {"tag": tag, "notes": "n", "url": "u", "sha256": ""})


def test_check_versions(tmp_path, monkeypatch):
    _fake_release(monkeypatch, "v2")
    (tmp_path / "VERSION").write_text("v1\n", encoding="utf-8")
    assert update.check(tmp_path)["has_update"] is True
    (tmp_path / "VERSION").write_text("v2\n", encoding="utf-8")
    assert update.check(tmp_path)["has_update"] is False
    (tmp_path / "VERSION").unlink()                       # 還沒用過線上更新的舊版 → 該更新
    assert update.check(tmp_path)["has_update"] is True
    (tmp_path / ".git").mkdir()                           # 開發機不提示
    assert update.check(tmp_path)["has_update"] is False


def test_check_network_failure_is_quiet(tmp_path, monkeypatch):
    def boom():
        raise OSError("offline")
    monkeypatch.setattr(update, "latest_release", boom)
    info = update.check(tmp_path)
    assert info["has_update"] is False and "offline" in info["error"]
