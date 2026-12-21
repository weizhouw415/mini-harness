import json
from unittest.mock import Mock

import pytest

from harness import cli


@pytest.mark.parametrize(("arguments", "expected_method", "expected_path", "expected_body"), [
    (["create", "--name", "日报", "--task", "整理日报", "--cron", "0 9 * * *"], "POST", "/v1/schedules",
     {"name": "日报", "task": "整理日报", "cron": "0 9 * * *"}),
    (["create", "--name", "日报", "--task", "整理日报", "--every", "1h", "--delivery", "feishu", "--recipient", "ou_test"],
     "POST", "/v1/schedules", {"name": "日报", "task": "整理日报", "every": "1h",
                                "delivery_channel": "feishu", "delivery_recipient": "ou_test"}),
    (["update", "abc", "--clear-worker", "--clear-max-runs"], "PATCH", "/v1/schedules/abc",
     {"worker_id": None, "max_runs": None}),
    (["run", "abc"], "POST", "/v1/schedules/abc/run", None),
])
def test_schedule_cli_uses_matching_api(monkeypatch, capsys, arguments, expected_method, expected_path, expected_body):
    monkeypatch.setenv("HARNESS_API_TOKEN", "test-token")
    monkeypatch.setattr("sys.argv", ["mini-harness", "schedule", *arguments])
    response = Mock(is_error=False)
    response.json.return_value = {"ok": True}
    client = Mock()
    client.request.return_value = response
    manager = Mock()
    manager.__enter__ = Mock(return_value=client)
    manager.__exit__ = Mock(return_value=False)
    monkeypatch.setattr(cli.httpx, "Client", Mock(return_value=manager))
    cli.main()
    assert json.loads(capsys.readouterr().out) == {"ok": True}
    kwargs = {"json": expected_body} if expected_body is not None else {}
    client.request.assert_called_once_with(expected_method, expected_path, **kwargs)
