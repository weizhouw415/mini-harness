import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx

from harness.config import ModelConfig, Settings
from harness.core.agent import Agent
from harness.core.llm import OpenAICompatible
from harness.storage.sqlite import RunStore
from tests.test_approvals import ApprovalWorker


class SessionModelTest(unittest.IsolatedAsyncioTestCase):
    async def test_session_model_is_snapshotted_for_run(self):
        with tempfile.TemporaryDirectory() as directory:
            settings = Settings(data_dir=Path(directory))
            config = ModelConfig(settings)
            config.create("provider", "first", "https://provider.example/v1", "private-key-123", ["first", "second"])
            provider = config.providers[0]
            store = RunStore(settings.data_dir)
            session = store.create_session("feishu")
            store.set_session_provider(session, provider["id"], model_id="second")
            run = store.create("test", session, None, channel="feishu")
            store.set_session_provider(session, provider["id"], model_id="first")
            self.assertEqual(run["model_id"], "second")
            requests = []
            def handle(request):
                requests.append(json.loads(request.content))
                return httpx.Response(200, json={"choices": [{"message": {"role": "assistant", "content": "ok"}}]})
            agent = Agent(settings, store, ApprovalWorker(), OpenAICompatible(config))
            client = httpx.AsyncClient
            with patch("harness.core.llm.httpx.AsyncClient", side_effect=lambda **kwargs: client(
                **kwargs, transport=httpx.MockTransport(handle),
            )):
                agent.schedule(run["id"])
                await agent.tasks[run["id"]]
            self.assertEqual(requests[0]["model"], "second")
            system = requests[0]["messages"][0]["content"]
            self.assertIn('Current configured model: {"provider": "provider", "model": "second"}', system)
            self.assertNotIn("private-key-123", system)

    async def test_run_retains_session_provider_while_other_runs_follow_global_default(self):
        with tempfile.TemporaryDirectory() as directory:
            settings = Settings(data_dir=Path(directory))
            config = ModelConfig(settings)
            for name in ("default", "feishu", "replacement"):
                config.create(name, f"model-{name}", f"https://{name}.example.test/v1", f"key-{name}")
            default, selected, replacement = config.providers
            store = RunStore(settings.data_dir)
            session_id = store.create_session("feishu")
            store.set_session_provider(session_id, selected["id"])
            first = store.create("first", session_id, None, channel="feishu")
            store.set_session_provider(session_id, replacement["id"])

            # The queued run keeps its selection across a restart and a session model change.
            store = RunStore(settings.data_dir)
            self.assertEqual(store.session_provider(session_id), replacement["id"])
            agent = Agent(settings, store, ApprovalWorker(), OpenAICompatible(config))
            requests = []

            def handle(request):
                payload = json.loads(request.content)
                model = payload["model"]
                requests.append((str(request.url), request.headers["Authorization"], model,
                                 request.headers.get("x-harness-session-id"), payload["messages"][0]["content"]))
                return httpx.Response(200, json={"choices": [{"message": {"role": "assistant", "content": model}}]})

            async def execute(run, provider):
                agent.schedule(run["id"])
                await agent.tasks[run["id"]]
                self.assertEqual(store.get(run["id"])["output"], provider["model"])
                self.assertEqual(requests[-1][:4], (provider["base_url"] + "/chat/completions",
                                                    "Bearer " + provider["api_key"], provider["model"], run["session_id"]))
                self.assertIn(json.dumps({"provider": provider["name"], "model": provider["model"]}), requests[-1][4])
                self.assertNotIn(provider["api_key"], requests[-1][4])

            client = httpx.AsyncClient
            with patch("harness.core.llm.httpx.AsyncClient", side_effect=lambda **kwargs: client(
                **kwargs, transport=httpx.MockTransport(handle),
            )):
                await execute(first, selected)
                await execute(store.create("next", session_id, None, channel="feishu"), replacement)
                await execute(store.create("web", None, None), default)
                # A deleted provider falls back to the current global default.
                config.delete(replacement["id"])
                config.activate(selected["id"])
                await execute(store.create("fallback", session_id, None, channel="feishu"), selected)
