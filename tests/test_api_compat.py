import ast
import logging
import threading
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


def _load_api_helpers():
    tree = ast.parse((ROOT / "bot.py").read_text(encoding="utf-8"))
    names = {
        "_model_uses_max_completion_tokens",
        "_normalize_api_model_name",
        "_model_requires_default_temperature",
        "_is_unsupported_temperature_error",
        "_mark_temperature_unsupported",
        "_chat_completions_create",
    }
    selected = [
        node for node in tree.body
        if isinstance(node, ast.FunctionDef) and node.name in names
    ]
    namespace = {
        "logger": logging.getLogger("test_api_compat"),
        "threading": threading,
        "_temperature_capability_lock": threading.Lock(),
        "_temperature_unsupported_models": set(),
    }
    exec(compile(ast.Module(body=selected, type_ignores=[]), "bot.py", "exec"), namespace)
    return namespace


class _FakeCompletions:
    def __init__(self, reject_temperature=False):
        self.reject_temperature = reject_temperature
        self.calls = []

    def create(self, **params):
        self.calls.append(dict(params))
        if self.reject_temperature and "temperature" in params:
            raise RuntimeError(
                "Unsupported value: 'temperature' does not support 0.3 with this model. "
                "Only the default (1) value is supported."
            )
        return params


class _FakeClient:
    def __init__(self, reject_temperature=False):
        self.chat = type("Chat", (), {})()
        self.chat.completions = _FakeCompletions(reject_temperature=reject_temperature)


class ApiCompatibilityTests(unittest.TestCase):
    def setUp(self):
        self.helpers = _load_api_helpers()

    def test_gpt5_omits_temperature_on_first_request(self):
        client = _FakeClient(reject_temperature=True)
        result = self.helpers["_chat_completions_create"](
            client,
            model="gpt-5.6-terra",
            messages=[{"role": "user", "content": "hello"}],
            temperature=0.3,
            max_tokens=100,
        )

        self.assertEqual(len(client.chat.completions.calls), 1)
        self.assertNotIn("temperature", result)
        self.assertEqual(result["max_completion_tokens"], 100)

    def test_unknown_model_retries_once_without_temperature_and_caches(self):
        client = _FakeClient(reject_temperature=True)
        create = self.helpers["_chat_completions_create"]
        kwargs = {
            "model": "provider-new-model",
            "messages": [{"role": "user", "content": "hello"}],
            "temperature": 0.3,
            "max_tokens": 100,
        }

        result = create(client, **kwargs)
        self.assertEqual(len(client.chat.completions.calls), 2)
        self.assertIn("temperature", client.chat.completions.calls[0])
        self.assertNotIn("temperature", result)

        second_client = _FakeClient(reject_temperature=True)
        create(second_client, **kwargs)
        self.assertEqual(len(second_client.chat.completions.calls), 1)
        self.assertNotIn("temperature", second_client.chat.completions.calls[0])

    def test_compatible_model_keeps_configured_temperature(self):
        client = _FakeClient()
        result = self.helpers["_chat_completions_create"](
            client,
            model="gpt-4o",
            messages=[],
            temperature=0.3,
            max_tokens=100,
        )

        self.assertEqual(result["temperature"], 0.3)
        self.assertEqual(result["max_tokens"], 100)


if __name__ == "__main__":
    unittest.main()
