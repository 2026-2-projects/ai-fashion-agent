import hmac
import json
from uuid import UUID, uuid4

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

import app.api.v1.agent as agent_api
from app.agent import factory
from app.agent.contracts import AgentDraft, AgentRecommendationRequest, AgentRecommendationResponse
from app.agent.inference import MockInferenceEngine
from app.agent.qwen import QwenInferenceEngine
from app.core import config
from app.core.database import engine, get_db
from app.main import app
from app.services import wardrobe_images


@pytest.fixture
def client_and_connection(tmp_path, monkeypatch):
    monkeypatch.setattr(wardrobe_images, "MEDIA_ROOT", tmp_path / "media")
    with engine.connect() as connection:
        transaction = connection.begin()

        def override_db():
            with Session(
                bind=connection,
                join_transaction_mode="create_savepoint",
            ) as session:
                yield session

        app.dependency_overrides[get_db] = override_db
        try:
            with TestClient(app) as test_client:
                yield test_client, connection
        finally:
            app.dependency_overrides.pop(get_db, None)
            app.dependency_overrides.pop(agent_api.get_agent_service, None)
            transaction.rollback()


def _signup_and_login(client: TestClient) -> dict[str, str | int]:
    email = f"history-{uuid4().hex}@example.com"
    password = "TestPassword123!"
    assert (
        client.post(
            "/api/v1/auth/signup",
            json={"email": email, "password": password},
        ).status_code
        == 201
    )

    login = client.post(
        "/api/v1/auth/login",
        json={"email": email, "password": password},
    )
    assert login.status_code == 200
    return {
        "id": login.json()["id"],
        "csrf": login.json()["csrf_token"],
    }


def _recommend(client: TestClient, csrf: str):
    return client.post(
        "/api/v1/agent/recommend",
        headers={"X-CSRF-Token": csrf},
        json={"message": "출근 코디를 추천해줘"},
    )


def test_recommend_returns_required_id_and_persists_five_looks(client_and_connection):
    client, connection = client_and_connection
    account = _signup_and_login(client)

    response = _recommend(client, str(account["csrf"]))

    assert response.status_code == 200
    body = response.json()
    validated = AgentRecommendationResponse.model_validate(body)
    recommendation_id = UUID(body["recommendation_id"])

    assert AgentRecommendationResponse.model_fields["recommendation_id"].is_required()
    assert validated.recommendation_id == recommendation_id
    assert [(look.look_id, look.role) for look in validated.looks] == [
        (1, "preference_best"),
        (2, "preference_alternative"),
        (3, "exploration"),
        (4, "wardrobe_best"),
        (5, "wardrobe_alternative"),
    ]

    row = (
        connection.execute(
            text("""
                SELECT id, user_id, looks
                FROM recommendation_runs
                WHERE id = :id
            """),
            {"id": recommendation_id},
        )
        .mappings()
        .one()
    )

    assert row["id"] == recommendation_id
    assert row["user_id"] == account["id"]
    assert isinstance(row["looks"], list)
    assert len(row["looks"]) == 5
    assert row["looks"] == body["looks"]


def test_recommendation_history_uses_authenticated_user_as_owner(client_and_connection):
    client, connection = client_and_connection
    first_account = _signup_and_login(client)
    first = _recommend(client, str(first_account["csrf"]))
    assert first.status_code == 200

    second_account = _signup_and_login(client)
    second = _recommend(client, str(second_account["csrf"]))
    assert second.status_code == 200

    first_id = UUID(first.json()["recommendation_id"])
    second_id = UUID(second.json()["recommendation_id"])
    rows = connection.execute(
        text("""
            SELECT id, user_id
            FROM recommendation_runs
            WHERE id = :first_id OR id = :second_id
        """),
        {"first_id": first_id, "second_id": second_id},
    ).mappings()
    owners = {row["id"]: row["user_id"] for row in rows}

    assert owners == {
        first_id: first_account["id"],
        second_id: second_account["id"],
    }


def test_recommendation_save_failure_rolls_back_and_returns_500(
    client_and_connection,
    monkeypatch,
):
    client, connection = client_and_connection
    account = _signup_and_login(client)
    failed_id = uuid4()
    rollback_calls = 0

    def fail_after_insert(db, user_id, result):
        nonlocal rollback_calls
        del result
        original_rollback = db.rollback

        def tracked_rollback():
            nonlocal rollback_calls
            rollback_calls += 1
            original_rollback()

        db.rollback = tracked_rollback
        db.execute(
            text("""
                INSERT INTO recommendation_runs (id, user_id, looks)
                VALUES (:id, :user_id, CAST(:looks AS JSONB))
            """),
            {
                "id": failed_id,
                "user_id": user_id,
                "looks": json.dumps([{} for _ in range(5)]),
            },
        )
        raise SQLAlchemyError("forced recommendation persistence failure")

    monkeypatch.setattr(agent_api, "save_recommendation", fail_after_insert)

    response = _recommend(client, str(account["csrf"]))

    assert response.status_code == 500
    assert response.json() == {"detail": "추천 결과 저장 중 오류가 발생했습니다."}
    assert rollback_calls == 1
    assert (
        connection.execute(
            text("SELECT COUNT(*) FROM recommendation_runs WHERE id = :id"),
            {"id": failed_id},
        ).scalar_one()
        == 0
    )


def test_invalid_model_response_contract_returns_502_without_persistence(
    client_and_connection,
):
    client, connection = client_and_connection
    account = _signup_and_login(client)

    class InvalidContractService:
        def recommend(self, request, runtime):
            del request, runtime
            return AgentDraft(
                context_summary="고정 5 LOOK 계약을 위반한 결과",
                looks=[],
            )

    app.dependency_overrides[agent_api.get_agent_service] = InvalidContractService

    response = _recommend(client, str(account["csrf"]))

    assert response.status_code == 502
    assert response.json() == {"detail": "Agent 결과가 고정 JSON 형식과 일치하지 않습니다."}
    assert (
        connection.execute(
            text("SELECT COUNT(*) FROM recommendation_runs WHERE user_id = :user_id"),
            {"user_id": account["id"]},
        ).scalar_one()
        == 0
    )


@pytest.fixture
def use_qwen(monkeypatch):
    def configure(handler):
        monkeypatch.setenv("AGENT_INFERENCE_PROVIDER", "qwen")
        monkeypatch.setenv("QWEN_BASE_URL", "http://127.0.0.1:8001/v1")
        monkeypatch.setenv("QWEN_MODEL", "trained-model-test")
        monkeypatch.setattr(
            factory,
            "QwenInferenceEngine",
            lambda settings: QwenInferenceEngine(settings, transport=httpx.MockTransport(handler)),
        )
        agent_api.get_agent_service.cache_clear()

    yield configure
    agent_api.get_agent_service.cache_clear()


def _five_look_envelope(message):
    draft = MockInferenceEngine().generate(
        AgentRecommendationRequest(message=message), {"get_wardrobe": [], "get_user_context": {}}
    )
    looks = [
        look.model_dump(exclude={"items": {"__all__": {"image_url"}}}, mode="json")
        for look in draft.looks
    ]
    return {
        "choices": [
            {
                "finish_reason": "stop",
                "message": {"role": "assistant", "content": json.dumps({"looks": looks})},
            }
        ]
    }


def test_qwen_uses_auth_csrf_and_the_existing_save_contract(client_and_connection, use_qwen):
    client, connection = client_and_connection
    calls = []

    def handler(http_request):
        calls.append(http_request)
        user_content = json.loads(http_request.content)["messages"][1]["content"]
        assert "\n사용자 요청: 출근 코디를 추천해줘\ncontext: " in user_content
        return httpx.Response(200, json=_five_look_envelope("출근 코디를 추천해줘"))

    use_qwen(handler)
    assert _recommend(client, "missing-session").status_code == 401
    account = _signup_and_login(client)
    assert _recommend(client, "invalid-csrf").status_code == 403
    assert not calls

    response = _recommend(client, str(account["csrf"]))
    assert response.status_code == 200
    assert len(calls) == 1
    result = AgentRecommendationResponse.model_validate(response.json())
    assert result.called_tools == ["get_user_context", "get_wardrobe"]
    assert [look.status for look in result.looks[3:]] == ["unavailable", "unavailable"]
    stored = connection.execute(
        text("SELECT user_id, looks FROM recommendation_runs WHERE id = :id"),
        {"id": result.recommendation_id},
    ).one()
    assert stored.user_id == account["id"]
    assert stored.looks == response.json()["looks"]


@pytest.mark.parametrize(
    ("upstream", "status"),
    [("invalid", 502), ("offline", 503), ("timeout", 504)],
)
def test_qwen_failure_does_not_save_a_recommendation(
    client_and_connection,
    use_qwen,
    upstream,
    status,
):
    client, connection = client_and_connection
    account = _signup_and_login(client)

    def handler(request):
        if upstream == "timeout":
            raise httpx.ReadTimeout("private-service-detail", request=request)
        if upstream == "offline":
            raise httpx.ConnectError("private-service-detail", request=request)
        return httpx.Response(200, text="private-service-detail")

    use_qwen(handler)
    response = _recommend(client, str(account["csrf"]))
    assert response.status_code == status
    assert "private-service-detail" not in response.text
    assert (
        connection.execute(
            text("SELECT COUNT(*) FROM recommendation_runs WHERE user_id = :user_id"),
            {"user_id": account["id"]},
        ).scalar_one()
        == 0
    )


def test_clarify_still_works_with_invalid_qwen_settings(
    client_and_connection, use_qwen, monkeypatch
):
    client, _ = client_and_connection
    account = _signup_and_login(client)
    use_qwen(lambda _: pytest.fail("Invalid configuration must not contact a model"))
    monkeypatch.delenv("QWEN_MODEL")
    assert _recommend(client, str(account["csrf"])).status_code == 503

    response = client.post(
        "/api/v1/agent/clarify",
        json={"message": "출근 코디를 추천해줘"},
        headers={"X-CSRF-Token": str(account["csrf"])},
    )
    assert response.status_code == 200
    assert response.json()["decision"] == "ready"


@pytest.mark.parametrize(
    ("outcome", "expected_status", "terminal"),
    [
        ("success", 200, "recommendation_completed"),
        ("read_timeout", 504, "recommendation_timed_out"),
        ("upstream_timeout", 504, "recommendation_timed_out"),
        ("save_error", 500, "recommendation_failed"),
    ],
)
def test_request_trace_links_model_and_database_without_private_data(
    client_and_connection,
    use_qwen,
    recommendation_events,
    caplog,
    monkeypatch,
    outcome,
    expected_status,
    terminal,
):
    client, connection = client_and_connection
    account = _signup_and_login(client)
    csrf = str(account["csrf"])
    cookie = client.cookies.get("fashion_session")
    assert cookie
    message = "출근 코디 trace-person@example.invalid"
    key = "private-model-test-fixture"
    edge_id = "shared-edge-fixture"
    completion_id = "opaque-provider-fixture"
    sent_ids = []
    monkeypatch.setenv("QWEN_API_KEY", key)

    def handler(request):
        assert request.headers["authorization"] == f"Bearer {key}"
        assert message in json.loads(request.content)["messages"][1]["content"]
        app_id = request.headers["x-request-id"]
        sent_ids.append(app_id)
        if outcome == "read_timeout":
            raise httpx.ReadTimeout("private-timeout-fixture", request=request)
        headers = {"X-Request-ID": app_id, "Set-Cookie": "private-upstream-cookie"}
        if outcome == "upstream_timeout":
            return httpx.Response(504, headers=headers, text="private-upstream-detail")
        envelope = _five_look_envelope(message)
        envelope["id"] = completion_id
        return httpx.Response(200, headers=headers, json=envelope)

    if outcome == "save_error":

        def fail_commit(self):
            raise SQLAlchemyError("private-database-fixture")

        monkeypatch.setattr(Session, "commit", fail_commit)
    use_qwen(handler)
    response = client.post(
        "/api/v1/agent/recommend",
        json={"message": message},
        headers={
            "X-CSRF-Token": csrf,
            "X-Request-Id": "private-client-fixture",
            "X-Railway-Request-Id": edge_id,
        },
    )
    assert response.status_code == expected_status
    request_id = response.headers["x-recommendation-request-id"]
    assert UUID(hex=request_id).version == 4 and sent_ids == [request_id]
    events = recommendation_events()
    names = ["recommendation_started", "model_request_started"]
    if outcome != "read_timeout":
        names.append("model_headers_received")
    if outcome in {"success", "save_error"}:
        names.append("model_envelope_received")
    if outcome == "save_error":
        names.append("recommendation_save_failed")
    assert [e["event"] for e in events] == [*names, terminal]
    assert {e["request_id"] for e in events} == {request_id}
    assert events[1]["model_request_id"] == request_id
    assert events[-1]["status_code"] == expected_status
    assert events[-1]["commit_admitted"] is (outcome in {"success", "save_error"})

    def fingerprint(value):
        return (
            "hmac-sha256:"
            + hmac.digest(
                config.SESSION_SECRET_KEY.encode(),
                b"clomori/trace-id/v1\0" + value.encode(),
                "sha256",
            ).hex()
        )

    assert events[0]["railway_request_id"] == fingerprint(edge_id)
    if outcome != "read_timeout":
        assert events[2]["model_header_id"] == request_id
        assert events[2]["status_code"] == (504 if outcome == "upstream_timeout" else 200)
    if outcome in {"success", "save_error"}:
        assert events[3]["model_completion_id"] == fingerprint(completion_id)
    if outcome == "success":
        assert len(response.json()["looks"]) == 5
    assert connection.scalar(
        text("SELECT count(*) FROM recommendation_runs WHERE user_id=:uid"), {"uid": account["id"]}
    ) == int(outcome == "success")
    for private in (
        key,
        cookie,
        csrf,
        message,
        "trace-person@example.invalid",
        edge_id,
        completion_id,
        "private-client-fixture",
        "private-timeout-fixture",
        "private-database-fixture",
        "private-upstream-cookie",
        "private-upstream-detail",
    ):
        assert private not in caplog.text
