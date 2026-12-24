"""Marketplace payout checker: parsing, checks, storage, API and digest."""
import io
import uuid
from datetime import date, datetime, timedelta
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import inspect

from agents.payouts import digest
from agents.payouts.checks import Rules, run_checks
from agents.payouts.parser import ReportError, parse_report, to_date, to_paise
from agents.payouts.service import IST, refresh_findings, save_report, summarise
from api.main import app
from api.routes_telegram import process_telegram_update
from core.tenants import hash_api_key
from db.base import SessionLocal, engine, init_db
from db.conversation_models import MessageORM
from db.payout_models import (
    PayoutEntryORM,
    PayoutFindingORM,
    PayoutOrderORM,
    PayoutSettingsORM,
    PayoutUploadORM,
)
from db.tenant_models import TenantORM
from db.tenant_scope import current_tenant_id
from scripts.evaluate_payouts import score
from scripts.payout_sample import make_sample

TODAY = date(2026, 12, 1)
PAY_HEADER = ("Sub Order No,Order Date,Supplier SKU,Live Order Status,Quantity,Transaction ID,Payment Date,"
              "Final Settlement Amount,Total Sale Amount (Incl. Shipping & GST),"
              "Return Shipping Charge (Incl. GST),Shipping Charge (Incl. GST),Claims")


def payments(*rows: str) -> bytes:
    return "\n".join([PAY_HEADER, *rows]).encode()


def orders(*rows: str) -> bytes:
    header = "Reason for Credit Entry,Sub Order No,Order Date,Customer State,SKU,Quantity,Supplier Discounted Price"
    return "\n".join([header, *rows]).encode()


@pytest.fixture
def tenant():
    init_db()
    name = f"payout-{uuid.uuid4().hex[:10]}"
    with SessionLocal() as db:
        db.add(TenantORM(id=name, slug=name, name="Payout Store", api_key_hash=hash_api_key(f"key-{name}")))
        db.commit()
    token = current_tenant_id.set(name)
    yield name
    current_tenant_id.reset(token)


@pytest.fixture
def db(tenant):
    with SessionLocal() as session:
        yield session


@pytest.fixture
def client(tenant):
    with TestClient(app) as test_client:
        test_client.headers.update({"Authorization": f"Bearer key-{tenant}", "X-Tenant-ID": tenant})
        yield test_client


def load(db, name: str, content: bytes, today: date = TODAY):
    upload = save_report(db, name, parse_report(name, content))
    result = refresh_findings(db, today)
    db.commit()
    return upload, result


# --- reading files -----------------------------------------------------------

@pytest.mark.parametrize("raw,expected", [
    ("1,234.50", 123450), ("₹99.99", 9999), ("(12.30)", -1230), ("-0.01", -1), (0.1 + 0.2, 30),
    ("", 0), ("-", 0), (None, 0), ("Rs. 5", 500), (1.005, 101),
])
def test_amounts_become_exact_paise(raw, expected):
    assert to_paise(raw) == expected


@pytest.mark.parametrize("raw", ["abc", "Infinity", "1e30"])
def test_unusable_amounts_are_refused(raw):
    with pytest.raises(ValueError):
        to_paise(raw)


@pytest.mark.parametrize("raw", ["2026-11-03", "03/11/2026", "03-11-2026", "3 Nov 2026", "2026-11-03 10:20:30",
                                 datetime(2026, 11, 3, 9)])
def test_dates_are_read_day_first(raw):
    assert to_date(raw) == date(2026, 11, 3)


def test_buyer_details_never_leave_the_parser():
    report = parse_report("orders.csv", (
        b"Reason for Credit Entry,Sub Order No,Order Date,Customer Name,Customer Phone,Customer State,SKU\n"
        b"DELIVERED,123456_1,2026-11-01,Asha Patil,9876543210,Goa,S1\n"))
    text = repr(report)
    assert "S1" in text
    for private in ("Asha", "9876543210", "Goa"):
        assert private not in text


def test_header_row_can_sit_below_a_title_row():
    report = parse_report("payments.xlsx", make_sample(1, TODAY, 60).files()["payments.xlsx"])
    assert report.report_type == "payments"
    assert report.entries and report.sums_verified


@pytest.mark.parametrize("name,content", [
    ("photo.png", b"x"), ("report.zip", b"PK"), ("broken.xlsx", b"not a workbook"),
    ("other.csv", b"name,price\nshirt,5\n"), ("empty.csv", b""), ("headers.csv", PAY_HEADER.encode()),
    ("bad.csv", payments("123456_1,not-a-date,S,DELIVERED,1,T,2026-11-10,1,1,0,0,0")),
])
def test_files_that_cannot_be_used_are_refused(name, content):
    with pytest.raises(ReportError):
        parse_report(name, content)


def test_a_bad_row_is_skipped_and_reported():
    report = parse_report("p.csv", payments(
        "123456_1,2026-11-01,S,DELIVERED,1,T1,2026-11-10,90,100,0,-10,0",
        "123457_1,2026-11-01,S,DELIVERED,1,T2,2026-11-10,oops,100,0,-10,0"))
    assert (len(report.entries), report.rows_skipped) == (1, 1)
    assert "row 3" in report.warnings[0]


def test_short_payment_checks_switch_off_when_columns_do_not_add_up(db):
    rows = [f"12345{n}_1,2026-11-01,S,DELIVERED,1,T{n},2026-11-10,50,100,0,-10,0" for n in range(5)]
    upload, _ = load(db, "p.csv", payments(*rows))
    assert not upload.sums_verified and "don't add up" in upload.warnings[0]
    assert db.query(PayoutFindingORM).filter_by(kind="short_settlement").count() == 0


# --- checks ------------------------------------------------------------------

def order(**values):
    base = dict(sub_order_no="1", sku="S", quantity=1, order_date=date(2026, 10, 1), status="DELIVERED",
                price_paise=40000, return_type=None, return_status=None, return_created_on=None,
                return_received_on=None)
    return SimpleNamespace(**{**base, **values})


def entry(number="1", paid=date(2026, 10, 12), settled=0, **lines):
    return SimpleNamespace(sub_order_no=number, payment_date=paid, settled_paise=settled, lines=lines, upload_id=1,
                           source_row=3, transaction_id="T")


def kinds(result):
    return {(item.kind, item.strength): item.amount_paise for item in result.findings}


def test_missing_payout_needs_payment_files_covering_the_period():
    covered = [entry("other", date(2026, 10, 8)), entry("other", date(2026, 11, 5))]
    assert kinds(run_checks([order()], covered, set(), Rules(), TODAY)) == {("missing_payout", "strong"): 40000}

    gap = run_checks([order()], covered[:1], set(), Rules(), TODAY)
    assert gap.findings == [] and gap.uncheckable == 1

    skipped_month = [entry("other", date(2026, 9, 20)), entry("other", date(2026, 11, 5))]
    result = run_checks([order()], skipped_month, set(), Rules(), TODAY)
    assert result.findings == [] and result.missing_months == ["2026-10"]


def test_a_recent_order_is_not_called_unpaid():
    paid = [entry("other", date(2026, 11, 28))]
    assert run_checks([order(order_date=date(2026, 11, 20))], paid, set(), Rules(), TODAY).findings == []


def test_duplicate_return_charge_counts_only_the_extra():
    rows = [entry(return_shipping=-14500), entry(return_shipping=-14500)]
    assert kinds(run_checks([order(status="RETURN")], rows, set(), Rules(), TODAY)) == {
        ("duplicate_return_charge", "strong"): 14500}
    assert run_checks([order(status="RETURN", quantity=2)], rows, set(), Rules(), TODAY).findings == []
    rows.append(entry(return_shipping=14500))
    assert run_checks([order(status="RETURN")], rows, set(), Rules(), TODAY).findings == []


def test_unequal_repeat_charges_are_only_worth_checking():
    rows = [entry(return_shipping=-14500), entry(return_shipping=-2000)]
    assert kinds(run_checks([order(status="RETURN")], rows, set(), Rules(), TODAY)) == {
        ("duplicate_return_charge", "check"): 2000}


def test_rto_duplicates_are_not_counted_twice():
    rows = [entry(return_shipping=-10000), entry(return_shipping=-10000)]
    found = kinds(run_checks([order(status="RTO_COMPLETE")], rows, set(), Rules(), TODAY))
    assert sum(found.values()) == 20000


def test_credit_already_paid_is_taken_off():
    rows = [entry(return_shipping=-14500), entry(return_shipping=-14500), entry(claims=10000)]
    assert kinds(run_checks([order(status="RETURN")], rows, set(), Rules(), TODAY)) == {
        ("duplicate_return_charge", "strong"): 4500}


@pytest.mark.parametrize("offset,open_", [(0, True), (7, True), (8, False)])
def test_claim_window_includes_its_last_day(offset, open_):
    received = TODAY - timedelta(days=offset)
    result = run_checks([order(return_type="customer", return_received_on=received)], [], set(), Rules(), TODAY)
    assert bool(result.findings) is open_


def test_planted_mistakes_are_found_without_false_alarms():
    """Only proves the code does what was planned; docs/PAYOUT_EVAL.md says what it does not prove."""
    for kind, result in score(range(1, 4)).items():
        assert result["wrong"] == 0, kind
        assert result["right"] >= 9 * result["missed"], kind


# --- storage -----------------------------------------------------------------

def test_uploading_twice_adds_nothing_but_identical_charges_survive(db):
    row = "123456_1,2026-10-01,S,RETURN,1,T1,2026-10-12,-145,0,-145,0,0"
    first, _ = load(db, "p.csv", payments(row, row))
    again, _ = load(db, "p.csv", payments(row, row))
    assert (first.rows_new, again.rows_new) == (2, 0)
    assert db.query(PayoutEntryORM).count() == 2
    assert db.query(PayoutFindingORM).one().amount_paise == 14500


def test_an_older_export_does_not_undo_a_return(db):
    load(db, "o.csv", orders("RTO_COMPLETE,123456_1,2026-10-01,Goa,S,1,400"))
    load(db, "o.csv", orders("DELIVERED,123456_1,2026-10-01,Goa,S,1,400"))
    assert db.query(PayoutOrderORM).one().status == "RTO_COMPLETE"


def test_recovery_counts_only_filed_claims_credited_in_a_file(db):
    charge = "123456_1,2026-10-01,S,RETURN,1,T{},2026-10-12,-145,0,-145,0,0"
    load(db, "p.csv", payments(charge.format(1), charge.format(2)))
    finding = db.query(PayoutFindingORM).one()
    finding.status = "claimed"
    db.commit()
    load(db, "p2.csv", payments("123456_1,2026-10-01,S,RETURN,1,T3,2026-10-20,100,0,0,0,100"))
    assert (finding.status, finding.amount_paise, summarise(db, TODAY)["recovered_paise"]) == ("claimed", 4500, 10000)
    load(db, "p3.csv", payments("123456_1,2026-10-01,S,RETURN,1,T4,2026-10-25,45,0,0,0,45"))
    assert (finding.status, summarise(db, TODAY)["recovered_paise"]) == ("credited", 14500)


def test_sellers_cannot_see_each_others_payouts(db):
    load(db, "p.csv", payments("123456_1,2026-10-01,S,DELIVERED,1,T1,2026-10-12,90,100,0,-10,0"))
    token = current_tenant_id.set("someone-else")
    try:
        assert db.query(PayoutEntryORM).count() == db.query(PayoutOrderORM).count() == 0
    finally:
        current_tenant_id.reset(token)


def test_migration_matches_the_models(tenant, tmp_path):
    """Build the tables from the migration alone, as an existing installation would."""
    from importlib.util import module_from_spec, spec_from_file_location
    from pathlib import Path

    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    from sqlalchemy import create_engine

    path = Path(__file__).resolve().parent.parent / "alembic" / "versions" / "0008_marketplace_payouts.py"
    spec = spec_from_file_location("payout_migration", path)
    migration = module_from_spec(spec)
    spec.loader.exec_module(migration)
    fresh = create_engine(f"sqlite:///{tmp_path / 'old.db'}")
    with fresh.begin() as connection, Operations.context(MigrationContext.configure(connection)):
        migration.upgrade()
    seen = inspect(fresh)
    for model in (PayoutUploadORM, PayoutOrderORM, PayoutEntryORM, PayoutFindingORM, PayoutSettingsORM):
        table = model.__table__
        built = {c["name"]: c["nullable"] for c in seen.get_columns(table.name)}
        assert built == {c.name: c.nullable for c in table.columns}
        assert {i["name"] for i in seen.get_indexes(table.name)} == {i.name for i in table.indexes}
    fresh.dispose()
    assert inspect(engine).has_table("payout_findings")


# --- API ---------------------------------------------------------------------

def test_upload_review_and_clear(client):
    row = "123456_1,2026-10-01,S,RETURN,1,T{},2026-10-12,-145,0,-145,0,0"
    response = client.post("/payouts/uploads", files={"file": ("p.csv", io.BytesIO(payments(row.format(1), row.format(2))))})
    assert response.status_code == 201, response.text
    assert client.get("/payouts/summary").json()["likely_owed_paise"] == 14500

    item = client.get("/payouts/findings").json()[0]
    assert item["evidence"]["rows"][0]["file"] == "p.csv" and item["evidence"]["rows"][0]["row"] == 2
    assert client.patch(f"/payouts/findings/{item['id']}", json={"status": "credited"}).status_code == 422
    assert client.patch(f"/payouts/findings/{item['id']}", json={"status": "dismissed"}).status_code == 200
    assert client.get("/payouts/summary").json()["likely_owed_paise"] == 0
    assert client.get("/payouts/findings?view=closed").json()[0]["status"] == "dismissed"

    assert client.put("/payouts/rules", json={"claim_window_days": 5, "payout_wait_days": 20}).status_code == 200
    assert client.get("/payouts/summary").json()["rules"]["claim_window_days"] == 5
    assert client.delete("/payouts/data").status_code == 200
    assert client.get("/payouts/summary").json()["orders"] == 0


def test_api_refuses_strangers_and_unknown_files(client):
    bad = client.post("/payouts/uploads", files={"file": ("x.csv", b"a,b\n1,2\n")})
    assert bad.status_code == 422
    assert client.patch("/payouts/findings/999999", json={"status": "open"}).status_code == 404
    client.headers.pop("Authorization")
    assert client.get("/payouts/summary").status_code == 401


# --- digest ------------------------------------------------------------------

class FakeTelegram:
    def __init__(self):
        self.sent = []

    def send_text(self, chat, text):
        self.sent.append((chat, text))
        return {"ok": True}


@pytest.fixture
def telegram(monkeypatch):
    fake = FakeTelegram()
    monkeypatch.setattr(digest, "get_channel", lambda name: fake)
    monkeypatch.setattr("api.routes_telegram._get_telegram_channel", lambda: fake)
    return fake


def test_rupees_use_indian_grouping():
    assert [digest.rupees(v) for v in (0, 99900, 12345650, 1234567800)] == ["₹0", "₹999", "₹1,23,456.50", "₹1,23,45,678"]


def test_only_a_current_code_links_a_chat_and_it_is_never_stored(db, tenant, telegram):
    code = digest.create_link_code(db)
    db.commit()

    def send(text, chat):
        payload = {"update_id": uuid.uuid4().int % 10**12, "message": {
            "message_id": 1, "text": text, "chat": {"id": chat, "type": "private"}}}
        return process_telegram_update(payload, tenant, db, None)

    assert send("/linkseller guess", 111)["seller_link"] is False
    assert send("/linkseller", 111)["seller_link"] is False
    assert send(f"/linkseller {code}", 222)["seller_link"] is True
    assert send(f"/linkseller {code}", 333)["seller_link"] is False  # one use only
    assert db.query(PayoutSettingsORM).one().digest_chat_id == "222"
    assert db.query(MessageORM).count() == 0

    config = db.query(PayoutSettingsORM).one()
    late = digest.create_link_code(db)
    config.link_code_expires_at -= timedelta(hours=1)
    assert digest.link_chat(db, "444", late) is False


def test_digest_goes_out_once_a_day_after_nine(db, telegram):
    row = "123456_1,2026-10-01,S,RETURN,1,T{},2026-10-12,-145,0,-145,0,0"
    load(db, "p.csv", payments(row.format(1), row.format(2)))
    morning = datetime(2026, 12, 1, 9, 5, tzinfo=IST)
    assert digest.send_due_digest(db, morning) is False  # nobody linked
    db.query(PayoutSettingsORM).one().digest_chat_id = "222"
    db.commit()
    assert digest.send_due_digest(db, morning.replace(hour=8)) is False
    assert digest.send_due_digest(db, morning) is True
    assert digest.send_due_digest(db, morning.replace(hour=15)) is False
    assert digest.send_due_digest(db, morning + timedelta(days=1)) is True
    assert telegram.sent[0][0] == "222" and "₹145" in telegram.sent[0][1]


def test_no_digest_when_there_is_nothing_to_say(db, telegram):
    assert digest.build_digest(db, TODAY) is None
