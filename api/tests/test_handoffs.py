"""The handoff endpoints: who may call them, and what they answer until handoffs are built."""

from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI
from nursing_core.demo import load_demo_cases

from .helpers import ADMIN, PH_STAFF, US_STAFF, client_for, sign_in

PH_CASE = next(case for case in load_demo_cases() if case.facility_key == "ph-demo")
ASK = f"/api/v1/patients/{PH_CASE.patient_id}/handoffs"
LATEST = f"{ASK}/latest"
ONE = f"/api/v1/handoffs/{uuid4()}"
KEY = {"Idempotency-Key": "k-1"}
ROUTES: list[tuple[str, str, dict[str, str]]] = [
    ("POST", ASK, KEY),
    ("GET", LATEST, {}),
    ("GET", ONE, {}),
]


@pytest.mark.asyncio
@pytest.mark.parametrize(("method", "path", "headers"), ROUTES)
async def test_a_nurse_of_the_facility_gets_501_until_handoffs_are_built(
    client: httpx.AsyncClient, method: str, path: str, headers: dict[str, str]
) -> None:
    await sign_in(client, PH_STAFF)
    response = await client.request(method, path, headers=headers)
    assert (response.status_code, response.json()["code"]) == (501, "not_implemented")


@pytest.mark.asyncio
@pytest.mark.parametrize(("method", "path", "headers"), ROUTES)
async def test_only_a_signed_in_nurse_may_ask(
    app: FastAPI, method: str, path: str, headers: dict[str, str]
) -> None:
    async with client_for(app) as visitor, client_for(app) as admin:
        signed_out = await visitor.request(method, path, headers=headers)
        assert (signed_out.status_code, signed_out.json()["code"]) == (401, "not_signed_in")
        await sign_in(admin, ADMIN)
        refused = await admin.request(method, path, headers=headers)
        assert (refused.status_code, refused.json()["code"]) == (403, "forbidden")


@pytest.mark.asyncio
@pytest.mark.parametrize(("method", "path", "headers"), ROUTES[:2])
async def test_another_facilitys_patient_is_404(
    client: httpx.AsyncClient, method: str, path: str, headers: dict[str, str]
) -> None:
    await sign_in(client, US_STAFF)
    response = await client.request(method, path, headers=headers)
    assert (response.status_code, response.json()["code"]) == (404, "not_found")


@pytest.mark.asyncio
async def test_asking_needs_an_idempotency_key_and_the_csrf_token(
    client: httpx.AsyncClient,
) -> None:
    await sign_in(client, PH_STAFF)
    without = await client.post(ASK)
    assert (without.status_code, without.json()["code"]) == (428, "precondition_required")
    long = await client.post(ASK, headers={"Idempotency-Key": "k" * 201})
    assert long.status_code == 422
    assert long.json()["errors"] == [{"field": "header.Idempotency-Key", "message": "too long"}]
    del client.headers["X-CSRF-Token"]
    forged = await client.post(ASK, headers=KEY)
    assert (forged.status_code, forged.json()["code"]) == (403, "csrf_failed")
