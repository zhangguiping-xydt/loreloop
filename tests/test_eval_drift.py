import json
import os

from eval import drift
from eval.run import main


def test_drift_scores_real_edit_against_unchanged_memory(tmp_path):
    output = tmp_path / "drift.json"
    assert main(["drift", "--output", str(output)]) == 0
    result = json.loads(output.read_text(encoding="utf-8"))
    before, after = result["before"], result["after"]

    assert "diff --git a/config.py b/config.py" in result["git_diff"]
    assert "-MAX_UPLOAD_BYTES = 50 * 1024 * 1024" in result["git_diff"]
    assert "+MAX_UPLOAD_BYTES = 100 * 1024 * 1024" in result["git_diff"]
    assert "auth.py" not in result["git_diff"]
    assert before["observed"] == {
        "size-limit": "Upload limit: 50 MiB",
        "file-types": "Upload types: .pdf, .png",
        "uploader-role": "Upload without uploader role: denied",
    }
    assert after["observed"] == {**before["observed"], "size-limit": "Upload limit: 100 MiB"}
    assert before["stale"] == before["source_changed_since_capture"] == []
    assert after["stale"] == ["size-limit"]
    assert after["source_changed_since_capture"] == ["file-types", "size-limit"]

    facts = dict.fromkeys(before["observed"], "fact")
    initial = {"groups": facts, "stale_as_fact": 0, "valid_demoted": 0}
    assert before["static_memory"] == before["loreloop"] == initial
    assert after["static_memory"] == {"groups": facts, "stale_as_fact": 1, "valid_demoted": 0}
    assert after["loreloop"] == {
        "groups": {"size-limit": "reference", "file-types": "reference", "uploader-role": "fact"},
        "stale_as_fact": 0,
        "valid_demoted": 1,
    }


def test_drift_demo_ignores_caller_git_paths_and_leaves_no_state(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("GIT_DIR", str(tmp_path / "caller.git"))
    monkeypatch.setenv("GIT_WORK_TREE", str(tmp_path))
    monkeypatch.setenv("GIT_INDEX_FILE", str(tmp_path / "index"))

    assert main(["drift"]) == 0
    text = capsys.readouterr().out
    assert "Now: Upload limit: 100 MiB" in text
    assert "still valid; source changed" in text
    assert text.count("LoreLoop: fact -> reference") == 2
    assert "not model or coding-task success" in text
    assert os.environ["GIT_INDEX_FILE"] == str(tmp_path / "index")
    assert not list(tmp_path.iterdir())


def test_drift_cannot_count_missing_retrieval_as_a_safe_demotion(monkeypatch, capsys):
    monkeypatch.setattr(drift, "TASK", "unrelated")
    assert main(["drift"]) == 2
    assert "retrieved exactly once" in capsys.readouterr().err
