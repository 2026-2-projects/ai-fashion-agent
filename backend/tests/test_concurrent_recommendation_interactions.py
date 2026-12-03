"""Concurrent feedback/save regression adapted from k-dev178, 0db2272327bb."""

import os
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

from app.agent.contracts import AgentRecommendationRequest, AgentRecommendationResult
from app.agent.inference import MockInferenceEngine
from app.api.v1.agent import save_recommendation
from app.services.recommendation_interactions import (
    delete_feedback,
    delete_saved_look,
    save_look,
    set_feedback,
)


def test_concurrent_likes_and_saves_count_once():
    # The workers commit independently. Only use a database chosen explicitly for tests.
    url = os.environ.get("TEST_DATABASE_URL")
    if not url:
        pytest.skip("Set TEST_DATABASE_URL to an initialized test PostgreSQL database")
    engine = create_engine(url)
    email = f"concurrent-{uuid4().hex}@example.com"
    user_id = None
    try:
        with Session(engine) as db:
            user_id = db.execute(
                text(
                    "INSERT INTO users (email, password_hash) VALUES (:email, 'test-only') "
                    "RETURNING id"
                ),
                {"email": email},
            ).scalar_one()
            draft = MockInferenceEngine().generate(AgentRecommendationRequest(message="추천"), {})
            result = AgentRecommendationResult(**draft.model_dump(), called_tools=[])
            recommendation_id = save_recommendation(db, user_id, result)

        look = result.looks[0]
        key = (user_id, recommendation_id, look.look_id)
        query = text("SELECT feedback_summary FROM user_preferences WHERE user_id = :user_id")

        def click():
            with Session(engine) as db:
                set_feedback(db, *key, "LIKE", None)
                db.commit()
                save_look(db, *key)
                db.commit()

        click()
        with Session(engine) as db:
            expected = db.execute(query, {"user_id": user_id}).scalar_one()
            assert expected["interaction_counts"] == {"likes": 1, "dislikes": 0, "saves": 1}
            assert [(row["style"], row["score"]) for row in expected["style_scores"]] == [
                (look.style, 3)
            ]
            delete_feedback(db, *key)
            delete_saved_look(db, *key)
            db.commit()
            assert db.execute(query, {"user_id": user_id}).scalar_one() == {}

        start = Barrier(6, timeout=15)

        def concurrent_click():
            start.wait()
            click()

        with ThreadPoolExecutor(max_workers=6) as workers:
            futures = [workers.submit(concurrent_click) for _ in range(6)]
            for future in futures:
                future.result(timeout=30)

        with Session(engine) as db:
            assert db.execute(query, {"user_id": user_id}).scalar_one() == expected
            feedback = db.execute(
                text(
                    "SELECT recommendation_id, look_id, feedback_type FROM feedback "
                    "WHERE user_id = :uid"
                ),
                {"uid": user_id},
            ).all()
            saved = db.execute(
                text(
                    "SELECT recommendation_id, look_id, outfit_data FROM saved_outfits "
                    "WHERE user_id = :uid"
                ),
                {"uid": user_id},
            ).all()
            assert feedback == [(recommendation_id, look.look_id, "LIKE")]
            assert saved == [(recommendation_id, look.look_id, look.model_dump(mode="json"))]
    finally:
        try:
            if user_id is not None:
                with engine.begin() as connection:
                    connection.execute(
                        text("DELETE FROM users WHERE id = :uid AND email = :email"),
                        {"uid": user_id, "email": email},
                    )
        finally:
            engine.dispose()
