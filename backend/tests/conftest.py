import json
import logging

import pytest


@pytest.fixture
def recommendation_events(caplog):
    caplog.set_level(logging.INFO)

    def read_events():
        return [
            json.loads(record.getMessage())
            for record in caplog.records
            if record.name == "uvicorn.error.clomori.recommendation"
        ]

    return read_events
