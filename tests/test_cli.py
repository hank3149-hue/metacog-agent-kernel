"""CLI: run, inspect-memory, replay, benchmark, tools and dry-run behaviour."""

from __future__ import annotations

import json

from metacog_agent.cli import main


def _run_args(tmp_path, goal: str, *extra: str):
    return [
        "run",
        goal,
        "--workspace",
        str(tmp_path),
        "--memory",
        str(tmp_path / "memory.sqlite"),
        "--yes",
        *extra,
    ]


def test_run_prints_json_and_exits_zero(tmp_path, capsys):
    (tmp_path / "metrics.txt").write_text("3\n6\n9\n", encoding="utf-8")
    exit_code = main(_run_args(tmp_path, "Summarize the numbers in metrics.txt", "--json"))
    payload = json.loads(capsys.readouterr().out)
    assert exit_code == 0
    assert payload["outcome"] == "success"
    assert payload["plan"]["name"] == "direct"
    assert "trace_jsonl" in payload


def test_run_failure_exits_one(tmp_path, capsys):
    exit_code = main(_run_args(tmp_path, "Summarize the numbers in missing.txt", "--json"))
    payload = json.loads(capsys.readouterr().out)
    assert exit_code == 1
    assert payload["outcome"] == "failure"


def test_run_dry_run_writes_nothing(tmp_path, capsys):
    (tmp_path / "metrics.txt").write_text("3\n6\n9\n", encoding="utf-8")
    exit_code = main(_run_args(tmp_path, "Summarize the numbers in metrics.txt", "--dry-run", "--json"))
    payload = json.loads(capsys.readouterr().out)
    assert exit_code == 0
    assert payload["outcome"] == "success"
    assert not (tmp_path / "summary.md").exists()
    assert any(action["output"] and action["output"].get("dry_run") for action in payload["actions"])


def test_inspect_memory_reports_stats(tmp_path, capsys):
    (tmp_path / "metrics.txt").write_text("1\n2\n", encoding="utf-8")
    main(_run_args(tmp_path, "Summarize the numbers in metrics.txt"))
    capsys.readouterr()

    exit_code = main(["inspect-memory", "--memory", str(tmp_path / "memory.sqlite"), "--json"])
    payload = json.loads(capsys.readouterr().out)
    assert exit_code == 0
    assert payload["stats"]["episodes"] == 1
    assert payload["lessons"]


def test_inspect_memory_markdown_and_export(tmp_path, capsys):
    (tmp_path / "metrics.txt").write_text("1\n2\n", encoding="utf-8")
    main(_run_args(tmp_path, "Summarize the numbers in metrics.txt"))
    capsys.readouterr()
    export = tmp_path / "export.json"

    exit_code = main(
        [
            "inspect-memory",
            "--memory",
            str(tmp_path / "memory.sqlite"),
            "--decay",
            "--export",
            str(export),
        ]
    )
    output = capsys.readouterr().out
    assert exit_code == 0
    assert "Metacog memory report" in output
    assert json.loads(export.read_text(encoding="utf-8"))["episodes"]


def test_replay_unknown_episode_exits_two(tmp_path, capsys):
    exit_code = main(["replay", "does-not-exist", "--memory", str(tmp_path / "memory.sqlite")])
    assert exit_code == 2
    assert "No episode" in capsys.readouterr().err


def test_replay_reuses_stored_goal(tmp_path, capsys):
    (tmp_path / "metrics.txt").write_text("1\n2\n", encoding="utf-8")
    main(_run_args(tmp_path, "Summarize the numbers in metrics.txt", "--json"))
    first = json.loads(capsys.readouterr().out)

    exit_code = main(
        [
            "replay",
            first["episode_id"],
            "--workspace",
            str(tmp_path),
            "--memory",
            str(tmp_path / "memory.sqlite"),
            "--yes",
            "--json",
        ]
    )
    payload = json.loads(capsys.readouterr().out)
    assert exit_code == 0
    assert payload["goal"] == "Summarize the numbers in metrics.txt"
    assert "replay" in payload["episode_id"] or payload["episode_id"].startswith("run-")


def test_benchmark_runs_suite_and_reports(tmp_path, capsys):
    report_path = tmp_path / "benchmark.md"
    exit_code = main(
        [
            "benchmark",
            "--workspace-root",
            str(tmp_path / "bench"),
            "--json",
            "--report",
            str(report_path),
        ]
    )
    payload = json.loads(capsys.readouterr().out)
    assert exit_code == 0
    assert payload["summary"]["passes"] == 8
    assert payload["summary"]["blocked"] == 2
    assert payload["summary"]["avg_attempts_last"] <= payload["summary"]["avg_attempts_first"]
    assert "Metacog benchmark" in report_path.read_text(encoding="utf-8")


def test_tools_command_lists_risk(tmp_path, capsys):
    exit_code = main(["tools"])
    output = capsys.readouterr().out
    assert exit_code == 0
    assert "write_text" in output
    assert "CRITICAL" in output
