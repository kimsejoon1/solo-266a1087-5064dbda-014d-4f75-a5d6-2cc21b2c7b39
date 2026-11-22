"""Gross / tare intake: pairing, revisions, waiting, sealing and lookup."""

import threading

import pytest

from warehouse import service
from warehouse.errors import BatchRejected


def csv_bytes(header, rows):
    text = header + "\n"
    text += "".join(",".join(str(part) for part in row) + "\n" for row in rows)
    return text.encode("utf-8")


GROSS = "单号,清运月,街道,毛重（千克）,复称号"
TARE = "单号,清运月,皮重（千克）,复称号"


def upload_gross(db_path, rows, target=None):
    return service.upload_batch(
        db_path, "gross.csv", csv_bytes(GROSS, rows), target_month=target, kind="gross"
    )


def upload_tare(db_path, rows, target=None):
    return service.upload_batch(
        db_path, "tare.csv", csv_bytes(TARE, rows), target_month=target, kind="tare"
    )


def table(db_path, month):
    view = service.month_view(db_path, month)
    return {row["street"]: row for row in view["table"]["rows"]}


def test_gross_then_tare_books_difference(initialized):
    db_path = initialized
    result = upload_gross(db_path, [("G1", "2026-10", "城东", "1500", "1")])
    assert result["summary"]["waiting"] == 1
    assert table(db_path, "2026-10") == {}

    result = upload_tare(db_path, [("G1", "2026-10", "300.5", "1")])
    assert result["summary"]["new"] == 1
    rows = table(db_path, "2026-10")
    assert rows["城东"]["current_grams"] == 1_199_500


def test_tare_first_then_gross_books_difference(initialized):
    db_path = initialized
    upload_tare(db_path, [("G1", "2026-10", "300", "1")])
    assert table(db_path, "2026-10") == {}
    upload_gross(db_path, [("G1", "2026-10", "城东", "1500", "1")])
    assert table(db_path, "2026-10")["城东"]["current_grams"] == 1_200_000


def test_gross_below_tare_keeps_existing_net(initialized):
    db_path = initialized
    upload_gross(db_path, [("G1", "2026-10", "城东", "1000", "1")])
    upload_tare(db_path, [("G1", "2026-10", "400", "1")])
    assert table(db_path, "2026-10")["城东"]["current_grams"] == 600_000
    assert table(db_path, "2026-10")["城东"]["total_grams"] == 600_000

    # Revision 2 arrives complete but invalid: gross is below tare.  The
    # booked net stays.
    upload_gross(db_path, [("G1", "2026-10", "城东", "500", "2")])
    result = upload_tare(db_path, [("G1", "2026-10", "600", "2")])
    assert result["summary"]["noop"] == 1
    assert result["summary"]["waiting"] == 1
    assert table(db_path, "2026-10")["城东"]["current_grams"] == 600_000

    # A later revision that is valid still corrects the ledger.
    upload_gross(db_path, [("G1", "2026-10", "城东", "900", "3")])
    upload_tare(db_path, [("G1", "2026-10", "300", "3")])
    assert table(db_path, "2026-10")["城东"]["current_grams"] == 600_000

    # The invalid revision 2 never became bookable even after rev 3.
    lookup = service.lookup_tickets(db_path, "G1")["tickets"][0]
    statuses = {v["revision"]: v["status"] for v in lookup["versions"]}
    assert statuses[2] == "gross_below_tare"
    assert statuses[3] == "booked"
    assert lookup["current_revision"] == 3


def test_missing_side_keeps_existing_net(initialized):
    db_path = initialized
    upload_gross(db_path, [("G1", "2026-10", "城东", "1000", "1")])
    upload_tare(db_path, [("G1", "2026-10", "400", "1")])
    upload_gross(db_path, [("G1", "2026-10", "城东", "900", "2")])
    assert table(db_path, "2026-10")["城东"]["current_grams"] == 600_000


def test_highest_revision_that_is_qualified_wins(initialized):
    db_path = initialized
    upload_gross(db_path, [("G1", "2026-10", "城东", "1000", "1")])
    upload_tare(db_path, [("G1", "2026-10", "400", "1")])
    # Revision 3 arrives incomplete while revision 2 is also incomplete.
    upload_gross(db_path, [("G1", "2026-10", "城东", "1200", "3")])
    upload_gross(db_path, [("G1", "2026-10", "城东", "1100", "2")])
    assert table(db_path, "2026-10")["城东"]["current_grams"] == 600_000

    # Rev 2 pairs after rev 3 was already waiting; it is higher than the
    # booked rev 1, so it books.
    upload_tare(db_path, [("G1", "2026-10", "500", "2")])
    assert table(db_path, "2026-10")["城东"]["current_grams"] == 600_000

    # Rev 3's tare now completes it and it beats rev 2.
    upload_tare(db_path, [("G1", "2026-10", "450", "3")])
    assert table(db_path, "2026-10")["城东"]["current_grams"] == 750_000


def test_later_middle_version_can_overtake_once_paired(initialized):
    db_path = initialized
    upload_gross(db_path, [("G1", "2026-10", "城东", "1000", "1")])
    upload_tare(db_path, [("G1", "2026-10", "400", "1")])
    # Rev 3 (higher) pairs and books.
    upload_gross(db_path, [("G1", "2026-10", "城东", "1500", "3")])
    upload_tare(db_path, [("G1", "2026-10", "500", "3")])
    assert table(db_path, "2026-10")["城东"]["current_grams"] == 1_000_000

    # Rev 2 was only half-delivered until now.  It is complete and valid
    # but lower than the booked rev 3, so it must not take over.
    upload_gross(db_path, [("G1", "2026-10", "城东", "2000", "2")])
    upload_tare(db_path, [("G1", "2026-10", "200", "2")])
    assert table(db_path, "2026-10")["城东"]["current_grams"] == 1_000_000


def test_revision_below_booked_is_ignored(initialized):
    db_path = initialized
    upload_gross(db_path, [("G1", "2026-10", "城东", "1500", "3")])
    upload_tare(db_path, [("G1", "2026-10", "500", "3")])
    assert table(db_path, "2026-10")["城东"]["current_grams"] == 1_000_000
    # A wholly new lower revision arrives complete: do not regress.
    upload_gross(db_path, [("G1", "2026-10", "城东", "1600", "2")])
    upload_tare(db_path, [("G1", "2026-10", "500", "2")])
    assert table(db_path, "2026-10")["城东"]["current_grams"] == 1_000_000


def test_reupload_same_side_never_books_twice(initialized):
    db_path = initialized
    upload_gross(db_path, [("G1", "2026-10", "城东", "1500", "1")])
    upload_tare(db_path, [("G1", "2026-10", "500", "1")])
    again = upload_tare(db_path, [("G1", "2026-10", "500", "1")])
    assert again["summary"]["noop"] == 1
    again = upload_gross(db_path, [("G1", "2026-10", "城东", "1500", "1")])
    assert again["summary"]["noop"] == 1
    assert table(db_path, "2026-10")["城东"]["current_grams"] == 1_000_000


def test_changed_content_same_side_same_revision_rejects_batch(initialized):
    db_path = initialized
    upload_gross(db_path, [("G1", "2026-10", "城东", "1500", "1")])
    with pytest.raises(BatchRejected) as excinfo:
        upload_gross(
            db_path,
            [
                ("B1", "2026-10", "城南", "800", "1"),
                ("G1", "2026-10", "城东", "1510", "1"),
            ],
        )
    assert excinfo.value.details
    assert table(db_path, "2026-10") == {}


def test_collection_month_and_mode_fixed_by_first_acceptance(initialized):
    db_path = initialized
    upload_gross(db_path, [("G1", "2026-09", "城东", "1500", "1")])
    with pytest.raises(BatchRejected) as excinfo:
        upload_tare(db_path, [("G1", "2026-10", "500", "1")])
    assert "清运月" in excinfo.value.details[0]["message"]

    # A ticket first accepted as net cannot later use gross/tare.
    service.upload_batch(
        db_path,
        "net.csv",
        csv_bytes(
            "单号,清运月,街道,净重（千克）,修订号",
            [("N1", "2026-10", "城东", "100", "1")],
        ),
    )
    with pytest.raises(BatchRejected) as excinfo:
        upload_gross(db_path, [("N1", "2026-10", "城东", "500", "1")])
    assert "首次受理" in excinfo.value.details[0]["message"]

    # And a gross ticket cannot be booked as net.
    with pytest.raises(BatchRejected) as excinfo:
        service.upload_batch(
            db_path,
            "net.csv",
            csv_bytes(
                "单号,清运月,街道,净重（千克）,修订号",
                [("G1", "2026-09", "城东", "100", "2")],
            ),
        )
    assert "首次受理" in excinfo.value.details[0]["message"]


def test_seal_proceeds_while_weight_is_waiting(initialized):
    db_path = initialized
    upload_gross(db_path, [("G1", "2026-10", "城东", "1000", "1")])
    upload_tare(db_path, [("G1", "2026-10", "400", "1")])
    upload_gross(db_path, [("G2", "2026-10", "城西", "900", "1")])
    upload_gross(db_path, [("G1", "2026-10", "城东", "1100", "2")])  # waiting
    payload, advanced = service.seal_month(db_path, "2026-10")
    assert advanced
    assert payload["totals"]["total_grams"] == 600_000

    # The pending side later completes in the new pending month; the sealed
    # table never moves.
    upload_tare(db_path, [("G1", "2026-10", "450", "2")])
    view = service.month_view(db_path, "2026-11")
    assert {row["street"]: row for row in view["table"]["rows"]}["城东"][
        "adjustment_grams"
    ] == 50_000
    assert service.get_snapshot(db_path, "2026-10")["totals"]["total_grams"] == 600_000


def test_correction_after_seal_reverses_and_rebooks(initialized):
    db_path = initialized
    upload_gross(db_path, [("G1", "2026-10", "城东", "1000", "1")])
    upload_tare(db_path, [("G1", "2026-10", "400", "1")])
    service.seal_month(db_path, "2026-10")
    upload_gross(db_path, [("G1", "2026-10", "城西", "1200", "2")])
    upload_tare(db_path, [("G1", "2026-10", "400", "2")])
    rows = table(db_path, "2026-11")
    assert rows["城东"]["adjustment_grams"] == -600_000
    assert rows["城西"]["adjustment_grams"] == 800_000
    assert view_total(db_path, "2026-11") == 200_000


def view_total(db_path, month):
    return service.month_view(db_path, month)["table"]["totals"]["total_grams"]


def test_atomic_failure_leaves_weighings_untouched(initialized):
    db_path = initialized
    upload_gross(db_path, [("G1", "2026-10", "城东", "1500", "1")])
    upload_tare(db_path, [("G1", "2026-10", "500", "1")])
    before = service.month_view(db_path, "2026-10")["table"]
    with pytest.raises(BatchRejected):
        upload_tare(
            db_path,
            [
                ("G1", "2026-10", "500", "2"),
                ("G2", "2026-10", "100", "1"),
                ("G1", "2026-10", "999", "1"),  # changed content
            ],
        )
    after = service.month_view(db_path, "2026-10")["table"]
    assert before == after
    # The rejected revision 2 was never stored.
    lookup = service.lookup_tickets(db_path, "G1")
    assert [v["revision"] for v in lookup["tickets"][0]["versions"]] == [1]


def test_lookup_reports_missing_and_below_tare(initialized):
    db_path = initialized
    upload_gross(db_path, [("G1", "2026-10", "城东", "1500", "1")])
    upload_gross(db_path, [("G1", "2026-10", "城东", "400", "2")])
    upload_tare(db_path, [("G1", "2026-10", "500", "2")])
    upload_tare(db_path, [("G1", "2026-10", "300", "3")])

    ticket = service.lookup_tickets(db_path, "G1")["tickets"][0]
    versions = {v["revision"]: v for v in ticket["versions"]}
    assert versions[1]["missing"] == "tare"
    assert versions[2]["gross_below_tare"] is True
    assert versions[3]["missing"] == "gross"
    assert ticket["current_revision"] is None
    assert ticket["booked_net_grams"] is None

    # Nothing valid paired yet: the ticket is not on the bottom table.
    assert table(db_path, "2026-10") == {}

    # Lookup by fragment as well.
    hits = service.lookup_tickets(db_path, "G")["tickets"]
    assert [item["ticket_no"] for item in hits] == ["G1"]


def test_lookup_shows_current_booked_version(initialized):
    db_path = initialized
    upload_gross(db_path, [("G1", "2026-10", "城东", "1500", "1")])
    upload_tare(db_path, [("G1", "2026-10", "500", "1")])
    upload_gross(db_path, [("G1", "2026-10", "城东", "1800", "2")])
    ticket = service.lookup_tickets(db_path, "G1")["tickets"][0]
    assert ticket["current_revision"] == 1
    assert ticket["booked_net_grams"] == 1_000_000
    by_rev = {v["revision"]: v for v in ticket["versions"]}
    assert by_rev[1]["status"] == "booked"
    assert by_rev[2]["status"] == "missing_tare"


def test_concurrent_gross_and_tare_complete_pair(initialized):
    db_path = initialized
    upload_gross(db_path, [("G1", "2026-10", "城东", "1500", "1")])

    barrier = threading.Barrier(2)
    errors = []

    def send_tare():
        try:
            barrier.wait(timeout=10)
            upload_tare(db_path, [("G1", "2026-10", "500", "1")])
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    def send_gross():
        try:
            barrier.wait(timeout=10)
            upload_gross(db_path, [("G1", "2026-10", "城东", "1600", "2")])
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=send_tare), threading.Thread(target=send_gross)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
    assert not errors, errors

    # Whichever order committed, the tallies are consistent and the pair
    # that completed was booked exactly once.
    assert table(db_path, "2026-10")["城东"]["current_grams"] == 1_000_000
    imports = service.lookup_tickets(db_path, "G1")["tickets"][0]
    assert imports["current_revision"] == 1
