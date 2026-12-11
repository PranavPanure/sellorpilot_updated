"""A 503 this codebase raises is written for the person reading it.

The HTTP error handler blanked every 5xx detail, so "Product image storage is
not configured" reached the browser as "The service could not complete the
request." That is the difference between a setting someone can fix and a dead
end. 500s stay opaque: their text comes from exceptions, not from us.
"""
import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from starlette.exceptions import HTTPException as StarletteHTTPException

from api.main import safe_http_error

KNOWN_503 = "Product image storage is not configured."


@pytest.fixture
def client():
    app = FastAPI()
    app.add_exception_handler(StarletteHTTPException, safe_http_error)

    @app.get("/unavailable")
    def unavailable():
        raise HTTPException(status_code=503, detail=KNOWN_503)

    @app.get("/broken")
    def broken():
        raise HTTPException(status_code=500, detail="Traceback leaked from psycopg at 0x7f")

    @app.get("/missing")
    def missing():
        raise HTTPException(status_code=404, detail="Product was not found in catalog.")

    return TestClient(app, raise_server_exceptions=False)


def test_a_503_explains_what_to_configure(client):
    response = client.get("/unavailable")
    assert response.status_code == 503
    assert response.json()["detail"] == KNOWN_503
    assert response.json()["error"]["message"] == KNOWN_503


def test_a_500_still_says_nothing(client):
    response = client.get("/broken")
    assert response.status_code == 500
    body = response.text
    assert "psycopg" not in body and "Traceback" not in body, "internal detail reached the client"
    assert "could not complete" in response.json()["detail"]


def test_client_errors_are_unaffected(client):
    response = client.get("/missing")
    assert response.status_code == 404
    assert response.json()["detail"] == "Product was not found in catalog."
