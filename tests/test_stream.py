"""Unit tests for real-time token streaming in OpenRouter, Google Gemini, Agent loop, and CLI."""

from unittest.mock import MagicMock, patch
import json
import pytest
from devmate.config import Config
from devmate.providers import OpenRouterProvider, GoogleProvider, ProviderError
from devmate.agent import Agent
from devmate.tools import ToolBox
from devmate.cli import main


class MockStreamResponse:
    """Mock requests.Response for Server-Sent Events (SSE) streaming."""

    def __init__(self, sse_lines, status_code=200):
        self._lines = sse_lines
        self.status_code = status_code
        self.ok = 200 <= status_code < 300
        self.text = "\n".join(sse_lines)

    def iter_lines(self, decode_unicode=True):
        for line in self._lines:
            yield line

    def json(self):
        return json.loads(self.text)


def test_openrouter_streaming_text():
    provider = OpenRouterProvider(api_key="test-key", model="test-model")
    sse_events = [
        'data: {"choices": [{"delta": {"content": "Hello"}}]}',
        'data: {"choices": [{"delta": {"content": " world"}}]}',
        'data: {"choices": [{"delta": {"content": "!"}}]}',
        'data: [DONE]'
    ]
    mock_resp = MockStreamResponse(sse_events)

    tokens = []
    with patch("requests.post", return_value=mock_resp) as mock_post:
        res = provider.chat(
            messages=[{"role": "user", "content": "hi"}],
            tools=[],
            on_token=tokens.append,
            stream=True
        )

    assert tokens == ["Hello", " world", "!"]
    assert res["type"] == "text"
    assert res["message"]["content"] == "Hello world!"
    # Verify stream flag was sent in payload and requests.post
    mock_post.assert_called_once()
    _, kwargs = mock_post.call_args
    assert kwargs.get("stream") is True
    assert kwargs["json"].get("stream") is True


def test_openrouter_streaming_tool_calls():
    provider = OpenRouterProvider(api_key="test-key", model="test-model")
    sse_events = [
        'data: {"choices": [{"delta": {"tool_calls": [{"index": 0, "id": "call_1", "type": "function", "function": {"name": "read_file", "arguments": ""}}]}}]}',
        'data: {"choices": [{"delta": {"tool_calls": [{"index": 0, "function": {"arguments": "{\\"path\\": "}}]}}]}',
        'data: {"choices": [{"delta": {"tool_calls": [{"index": 0, "function": {"arguments": "\\"app.py\\"}"}}]}}]}',
        'data: [DONE]'
    ]
    mock_resp = MockStreamResponse(sse_events)

    with patch("requests.post", return_value=mock_resp):
        res = provider.chat(
            messages=[{"role": "user", "content": "read app"}],
            tools=[],
            stream=True
        )

    assert res["type"] == "tool"
    calls = res["message"]["tool_calls"]
    assert len(calls) == 1
    assert calls[0]["id"] == "call_1"
    assert calls[0]["function"]["name"] == "read_file"
    assert calls[0]["function"]["arguments"] == '{"path": "app.py"}'


def test_google_streaming_text():
    provider = GoogleProvider(api_key="test-key", model="gemini-2.5-flash")
    sse_events = [
        'data: {"candidates": [{"content": {"parts": [{"text": "Gemini "}]}}]}',
        'data: {"candidates": [{"content": {"parts": [{"text": "stream"}]}}]}',
        'data: {"candidates": [{"content": {"parts": [{"text": "ing"}]}}]}'
    ]
    mock_resp = MockStreamResponse(sse_events)

    tokens = []
    with patch("requests.post", return_value=mock_resp) as mock_post:
        res = provider.chat(
            messages=[{"role": "user", "content": "hi"}],
            tools=[],
            on_token=tokens.append,
            stream=True
        )

    assert tokens == ["Gemini ", "stream", "ing"]
    assert res["type"] == "text"
    assert res["message"]["content"] == "Gemini streaming"
    # Verify streamGenerateContent?alt=sse endpoint was requested
    mock_post.assert_called_once()
    called_url = mock_post.call_args[0][0]
    assert "streamGenerateContent?alt=sse" in called_url


def test_google_streaming_tool_call():
    provider = GoogleProvider(api_key="test-key", model="gemini-2.5-flash")
    sse_events = [
        'data: {"candidates": [{"content": {"parts": [{"functionCall": {"name": "list_files", "args": {"path": "."}}}]}}]}'
    ]
    mock_resp = MockStreamResponse(sse_events)

    with patch("requests.post", return_value=mock_resp):
        res = provider.chat(
            messages=[{"role": "user", "content": "list"}],
            tools=[],
            stream=True
        )

    assert res["type"] == "tool"
    calls = res["message"]["tool_calls"]
    assert len(calls) == 1
    assert calls[0]["function"]["name"] == "list_files"
    assert json.loads(calls[0]["function"]["arguments"]) == {"path": "."}


def test_agent_run_with_token_stream(tmp_path):
    cfg = Config(root=tmp_path, openrouter_key="test-key", stream=True)
    box = ToolBox(cfg)
    agent = Agent(cfg, box)

    tokens = []
    def mock_chat(messages, tools, on_token=None, stream=False):
        if on_token:
            on_token("Token1 ")
            on_token("Token2")
        return {"type": "text", "message": {"role": "assistant", "content": "Token1 Token2"}}

    agent.provider.chat = MagicMock(side_effect=mock_chat)

    res = agent.run("Test streaming", on_token=tokens.append)
    assert res == "Token1 Token2"
    assert tokens == ["Token1 ", "Token2"]


def test_cli_stream_slash_command(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-key")
    monkeypatch.chdir(tmp_path)

    prompt_sequence = [
        "/stream off",
        "/stream on",
        "/stream",
        "/exit"
    ]

    with patch("devmate.cli.InputReader.read_prompt", side_effect=prompt_sequence), \
         patch("sys.argv", ["devmate", "--root", str(tmp_path)]):
        main()

    captured = capsys.readouterr()
    assert "Real-time response streaming is now DISABLED" in captured.out
    assert "Real-time response streaming is now ENABLED" in captured.out


def test_cli_no_stream_flag(tmp_path, capsys):
    with patch("sys.argv", ["devmate", "--root", str(tmp_path), "--no-stream", "--doctor"]):
        main()

    captured = capsys.readouterr()
    assert "Health Doctor" in captured.out


def test_streaming_provider_error_handling():
    provider = OpenRouterProvider(api_key="test-key", model="test-model")
    mock_resp = MockStreamResponse(["Error occurred"], status_code=500)

    with patch("requests.post", return_value=mock_resp):
        with pytest.raises(ProviderError, match="Provider HTTP 500"):
            provider.chat(
                messages=[{"role": "user", "content": "hi"}],
                tools=[],
                stream=True
            )
