from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from liquidity_agent.importer import load_books

DATA = Path(__file__).parent.parent / "data"
KEY = {"Idempotency-Key": "k"}


def txn(amount: Any = 100, credit_amount: Any = None) -> dict[str, Any]:
    return {
        "occurred_on": "2026-11-02",
        "description": "Sale",
        "lines": [
            {"account": "1000", "side": "debit", "amount_paise": amount},
            {
                "account": "4000",
                "side": "credit",
                "amount_paise": amount if credit_amount is None else credit_amount,
            },
        ],
    }


def test_post_replay_and_conflict_over_http(client: TestClient) -> None:
    first = client.post("/transactions", headers=KEY, json=txn())
    again = client.post("/transactions", headers=KEY, json=txn())
    other = client.post("/transactions", headers=KEY, json=txn(200))
    assert (first.status_code, first.headers["Idempotency-Replayed"]) == (201, "false")
    assert (again.status_code, again.headers["Idempotency-Replayed"]) == (200, "true")
    assert again.json() == first.json()
    assert (other.status_code, other.json()["error"]) == (422, "KeyReused")
    assert client.get("/transactions/1").json() == first.json()


@pytest.mark.parametrize(
    "path",
    [
        "/accounts",
        "/transactions",
        "/transactions/1/reversal",
        "/invoices",
        "/invoices/1/settlement",
        "/imports",
        "/settings",
    ],
)
def test_every_write_needs_a_key(client: TestClient, path: str) -> None:
    detail = client.post(path, json={}).json()["detail"]
    assert ["header", "Idempotency-Key"] in [error["loc"] for error in detail]


def test_there_are_no_other_write_endpoints(client: TestClient) -> None:
    """Fails when a new write route is added, as a reminder to add it to the test above."""
    paths = client.get("/openapi.json").json()["paths"]
    writes = {(m, p) for p, methods in paths.items() for m in methods if m != "get"}
    assert len(writes) == 7
    assert {m for m, _ in writes} == {"post"}


@pytest.mark.parametrize("amount", [0, -5, 1.5, 100.0, "100", True, None, 10**13 + 1])
def test_amounts_must_be_positive_whole_paise(client: TestClient, amount: Any) -> None:
    assert client.post("/transactions", headers=KEY, json=txn(amount, 100)).status_code == 422
    assert client.get("/transactions").json() == []


def test_errors_have_the_right_status(client: TestClient) -> None:
    assert client.post("/transactions", headers=KEY, json=txn(100, 99)).status_code == 422
    assert client.get("/accounts/9999/balance").status_code == 404
    assert client.get("/transactions/7").status_code == 404
    assert client.get(f"/invoices/{10**30}").status_code == 404
    assert client.get(f"/transactions?after_id={10**30}").status_code == 422


def test_accounts_and_reversal_routes(client: TestClient) -> None:
    body = {"code": "5400", "name": "Transport", "type": "expense"}
    assert client.post("/accounts", headers=KEY, json=body).status_code == 201
    assert "5400" in [a["code"] for a in client.get("/accounts").json()]
    client.post("/transactions", headers={"Idempotency-Key": "t"}, json=txn())
    undo = {"occurred_on": "2026-11-02", "reason": "typo"}
    reply = client.post("/transactions/1/reversal", headers={"Idempotency-Key": "u"}, json=undo)
    assert (reply.status_code, reply.json()["reverses_id"]) == (201, 1)
    assert client.get("/accounts/1000/balance").json()["balance_paise"] == 0


def test_forecast_routes(client: TestClient) -> None:
    assert client.get("/forecast").status_code == 409
    books = load_books(DATA / "lakshmi.json", DATA / "lakshmi_invoices.csv")
    client.post("/imports", headers=KEY, json=books.model_dump(mode="json"))
    assert client.get("/forecast").json()["lowest_paise"] == 800_000
    assert client.get("/causes").json()[0]["reference"] == "RENT-NOV"
    assert [p["after_paise"] for p in client.get("/plans").json()] == [
        3_400_000,
        3_100_000,
        3_600_000,
    ]

    assert books.settings is not None
    relaxed = books.settings.model_copy(update={"reserve_paise": 0}).model_dump(mode="json")
    reply = client.post("/settings", headers={"Idempotency-Key": "s"}, json=relaxed)
    assert (reply.status_code, reply.json()) == (201, relaxed)
    assert client.get("/plans").json() == []


def test_import_the_sample_shop_then_pay_a_bill(client: TestClient) -> None:
    assert client.get("/health").json() == {"status": "ok"}
    books = load_books(DATA / "lakshmi.json", DATA / "lakshmi_invoices.csv")
    body = books.model_dump(mode="json")
    assert client.post("/imports", headers=KEY, json=body).status_code == 201
    assert client.post("/imports", headers=KEY, json=body).status_code == 200
    second = client.post("/imports", headers={"Idempotency-Key": "k2"}, json=body)
    assert second.status_code == 409

    trial = client.get("/trial-balance").json()
    balances = {a["account"]: a["balance_paise"] for a in trial["accounts"]}
    assert trial["balanced"]
    assert balances["1000"] == 8_800_000
    assert balances["2000"] == 13_600_000
    assert balances["1100"] == 5_400_000

    (po221,) = [i for i in client.get("/invoices").json() if i["reference"] == "PO-221"]
    settled = client.post(
        f"/invoices/{po221['id']}/settlement",
        headers={"Idempotency-Key": "pay"},
        json={"occurred_on": "2026-11-06"},
    )
    assert settled.json()["status"] == "settled"
    assert client.get(f"/invoices/{po221['id']}").json() == settled.json()
    assert client.get("/accounts/1000/balance").json()["balance_paise"] == 6_200_000
