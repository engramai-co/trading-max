from fastapi.testclient import TestClient

from .test_assistant_runtime import answer_after_tool, events, make_app, user_turn

CHAT = "/v1/assistant/chat?format=references"
HISTORY = "/v1/assistant/conversations/loss"


def _reply(response):
    assert response.status_code == 200 and "[DONE]" in response.text
    return [
        e for e in events(response.text) if e["type"] in {"data-maxai-block", "data-turn-outcome"}
    ]


def _expect_completed(response):
    assert response.status_code == 409
    assert response.json() == {"detail": {"code": "assistant_request_completed"}}


def test_lost_answer_reloads_after_restart_without_replacing_later_turns(tmp_path):
    stream, seen = answer_after_tool("lookup_total")
    body = {**user_turn("loss", "u1", "How did ISA do?"), "requestId": "first"}
    with TestClient(make_app(tmp_path, stream)[0]) as client:
        saved = _reply(client.post(CHAT, json=body))
        assert saved[-1]["data"]["outcome"] == "answered"
        _expect_completed(client.post(CHAT, json={**body, "context": {"snapshotId": "pinned"}}))
        assert len(seen) == 2
        client.post(CHAT, json=user_turn("loss", "u2", "And now?"))
        assert "replay_key" not in client.get(HISTORY).text
        before = client.get(HISTORY).json()
        assert [m["id"] for m in before["messages"] if m["role"] == "user"] == ["u1", "u2"]
        assert len(before["messages"]) == 4

    with TestClient(make_app(tmp_path, stream)[0]) as client:
        _expect_completed(client.post(CHAT, json=body))
        assert len(seen) == 4
        assert client.get(HISTORY).json() == before
        assert _reply(client.post(CHAT, json={**body, "requestId": "regenerate"})) != saved
        assert len(seen) == 6
        _expect_completed(client.post(CHAT, json=body))
        assert len(seen) == 6
        assert client.delete(HISTORY).status_code == 204
        _reply(client.post(CHAT, json=body))
        assert len(seen) == 8


def test_request_id_does_not_suppress_other_prompts_or_deliberate_runs(tmp_path):
    stream, seen = answer_after_tool("lookup_total")
    original = user_turn("loss", "u1", "Question")
    body = {**original, "requestId": "first"}
    with TestClient(make_app(tmp_path, stream)[0]) as client:
        _reply(client.post(CHAT, json=body))
        reply = client.get(HISTORY).json()["messages"][-1]
        for index, request in enumerate(
            [
                {**body, "trigger": "regenerate-message", "messageId": reply["id"]},
                {**body, "id": "another"},
                {**body, **user_turn("loss", "u1", "Edited")},
                {**body, **user_turn("loss", "u2", "Question")},
                original,
                original,
            ],
            start=2,
        ):
            _reply(client.post(CHAT, json=request))
            assert len(seen) == 2 * index


def test_interrupted_submission_can_run_again(tmp_path):
    calls = 0

    async def stream(messages, info):
        nonlocal calls
        calls += 1
        yield "One sentence. More to follow. "
        if calls == 1:
            raise RuntimeError("synthetic interruption")
        yield "All done."

    body = {**user_turn("loss", "u1", "Question"), "requestId": "first"}
    with TestClient(make_app(tmp_path, stream)[0]) as client:
        failed = events(client.post(CHAT, json=body).text)
        assert any(chunk["type"] == "error" for chunk in failed)
        reply = _reply(client.post(CHAT, json=body))
        assert reply[-1]["data"]["outcome"] == "answered"
        _expect_completed(client.post(CHAT, json=body))
        assert calls == 2
