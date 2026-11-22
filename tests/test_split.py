"""Tests for splitting a combined ticket (拆单) into split tickets (分票)."""

import sqlite3

import pytest

from warehouse import service
from warehouse.errors import BatchRejected, ConflictError, ValidationError


def upload(db_path, rows, target=None):
    from tests.conftest import csv_bytes

    return service.upload_batch(
        db_path, "batch.csv", csv_bytes(*rows), target_month=target
    )


def split_csv(rows):
    from tests.conftest import csv_bytes

    return csv_bytes(*rows)


def preview(db_path, combined, rows, expected):
    return service.split_preview(
        db_path, combined, data=split_csv(rows), expected_revision=expected
    )


def confirm(db_path, combined, rows, expected):
    return service.split_confirm(
        db_path, combined, expected, split_csv(rows)
    )


def table(db_path, month):
    view = service.month_view(db_path, month)
    return {row["street"]: row for row in view["table"]["rows"]}


SPLIT_ROWS = [
    ("S1", "2026-10", "城东", "60", "1"),
    ("S2", "2026-10", "城西", "40", "1"),
]


def test_split_reverses_combined_and_books_split_tickets(initialized):
    db_path = initialized
    upload(db_path, [("C1", "2026-10", "城北", "100", "1")])
    result = confirm(db_path, "C1", SPLIT_ROWS, 1)

    assert result["target_month"] == "2026-10"
    assert result["summary"]["new"] == 2
    assert result["split"]["combined_ticket_no"] == "C1"
    table_rows = table(db_path, "2026-10")
    # The combined ticket's booking and its reversal fall in the same month,
    # so its street nets to zero; the split tickets carry the weight now.
    assert table_rows["城北"]["total_grams"] == 0
    assert table_rows["城东"]["total_grams"] == 60_000
    assert table_rows["城西"]["total_grams"] == 40_000
    assert sum(row["total_grams"] for row in table_rows.values()) == 100_000


def test_split_lookup_returns_split_ticket_numbers_and_month(initialized):
    db_path = initialized
    upload(db_path, [("C1", "2026-10", "城北", "100", "1")])
    confirm(db_path, "C1", SPLIT_ROWS, 1)

    found = service.split_lookup(db_path, "C1")
    assert found["found"] is True
    assert found["split"]["split_month"] == "2026-10"
    assert {item["ticket_no"] for item in found["split"]["tickets"]} == {"S1", "S2"}

    # A split ticket resolves to the same split record.
    by_member = service.split_lookup(db_path, "S1")
    assert by_member["split"]["combined_ticket_no"] == "C1"

    missing = service.split_lookup(db_path, "NOPE")
    assert missing["found"] is False


def test_split_requires_two_distinct_tickets(initialized):
    db_path = initialized
    upload(db_path, [("C1", "2026-10", "城北", "100", "1")])
    with pytest.raises(ValidationError):
        confirm(db_path, "C1", [("S1", "2026-10", "城东", "100", "1")], 1)
    with pytest.raises(ValidationError):
        confirm(
            db_path,
            "C1",
            [
                ("S1", "2026-10", "城东", "30", "1"),
                ("S1", "2026-10", "城西", "70", "1"),
            ],
            1,
        )


def test_split_collection_month_must_match_combined(initialized):
    db_path = initialized
    upload(db_path, [("C1", "2026-10", "城北", "100", "1")])
    with pytest.raises(ValidationError):
        confirm(
            db_path,
            "C1",
            [
                ("S1", "2026-09", "城东", "60", "1"),
                ("S2", "2026-10", "城西", "40", "1"),
            ],
            1,
        )


def test_split_weights_must_sum_to_combined(initialized):
    db_path = initialized
    upload(db_path, [("C1", "2026-10", "城北", "100", "1")])
    with pytest.raises(ValidationError):
        confirm(
            db_path,
            "C1",
            [
                ("S1", "2026-10", "城东", "60", "1"),
                ("S2", "2026-10", "城西", "39", "1"),
            ],
            1,
        )


def test_split_rejects_when_combined_revision_changed(initialized):
    db_path = initialized
    upload(db_path, [("C1", "2026-10", "城北", "100", "1")])
    # Preview against revision 1 succeeds.
    assert preview(db_path, "C1", SPLIT_ROWS, 1)["can_confirm"] is True
    # The combined ticket is corrected during the check window.
    upload(db_path, [("C1", "2026-10", "城北", "120", "2")])

    with pytest.raises(BatchRejected) as excinfo:
        confirm(db_path, "C1", SPLIT_ROWS, 1)
    assert "换版" in excinfo.value.details[0]["message"]

    # Nothing was written.
    rows = table(db_path, "2026-10")
    assert "城东" not in rows
    assert service.split_lookup(db_path, "C1")["found"] is False


def test_split_rejects_when_booked_split_ticket_differs(initialized):
    db_path = initialized
    upload(db_path, [("C1", "2026-10", "城北", "100", "1")])
    # S1 was booked by an ordinary upload with different content, after the
    # split was drafted.
    upload(db_path, [("S1", "2026-10", "城东", "55", "1")])

    with pytest.raises(BatchRejected):
        confirm(db_path, "C1", SPLIT_ROWS, 1)
    rows = table(db_path, "2026-10")
    assert rows["城北"]["total_grams"] == 100_000
    assert rows["城东"]["total_grams"] == 55_000
    assert "城西" not in rows


def test_split_keeps_matching_booked_split_ticket(initialized):
    db_path = initialized
    upload(db_path, [("C1", "2026-10", "城北", "100", "1")])
    # S2 was already booked intact, exactly as drafted.
    upload(db_path, [("S2", "2026-10", "城西", "40", "1")])

    result = confirm(db_path, "C1", SPLIT_ROWS, 1)
    assert result["summary"]["new"] == 1
    assert result["summary"]["kept"] == 1

    rows = table(db_path, "2026-10")
    # S2 keeps its single original booking: no second booking was added.
    assert rows["城西"]["total_grams"] == 40_000
    assert rows["城东"]["total_grams"] == 60_000
    # The combined booking and its reversal cancel within the same month.
    assert rows["城北"]["total_grams"] == 0

    conn = sqlite3.connect(db_path)
    try:
        count = conn.execute(
            "SELECT COUNT(*) FROM bookings WHERE ticket_no = 'S2'"
        ).fetchone()[0]
    finally:
        conn.close()
    assert count == 1


def test_combined_ticket_cannot_be_uploaded_after_split(initialized):
    db_path = initialized
    upload(db_path, [("C1", "2026-10", "城北", "100", "1")])
    confirm(db_path, "C1", SPLIT_ROWS, 1)

    # An ordinary batch carrying the deactivated combined ticket is rejected
    # whole, even when the row would otherwise be a no-op.
    with pytest.raises(BatchRejected):
        upload(
            db_path,
            [
                ("NEW1", "2026-10", "城南", "10", "1"),
                ("C1", "2026-10", "城北", "100", "1"),
            ],
        )
    rows = table(db_path, "2026-10")
    assert "城南" not in rows

    # A split ticket, however, remains an ordinary correctable ticket.
    result = upload(db_path, [("S1", "2026-10", "城东", "65", "2")])
    assert result["summary"]["corrected"] == 1


def test_each_ticket_participates_in_at_most_one_split(initialized):
    db_path = initialized
    upload(db_path, [("C1", "2026-10", "城北", "100", "1")])
    confirm(db_path, "C1", SPLIT_ROWS, 1)

    # A second split of the same combined ticket is refused.
    with pytest.raises(ConflictError):
        confirm(db_path, "C1", SPLIT_ROWS, 1)

    # A split ticket cannot be the combined ticket of another split.
    with pytest.raises(ConflictError):
        confirm(db_path, "S1", [("T1", "2026-10", "城东", "30", "1"),
                                ("T2", "2026-10", "城东", "30", "1")], 2)


def test_split_of_sealed_ticket_adjusts_pending_month_only(initialized):
    db_path = initialized
    upload(db_path, [("C1", "2026-10", "城北", "100", "1")])
    service.seal_month(db_path, "2026-10")
    # Split in November: the sealed snapshot must stay untouched.
    result = service.split_confirm(
        db_path, "C1", 1, split_csv(SPLIT_ROWS)
    )
    assert result["pending_month"] == "2026-11"

    sealed = service.get_snapshot(db_path, "2026-10")
    assert sealed["totals"]["total_grams"] == 100_000
    assert {row["street"] for row in sealed["rows"]} == {"城北"}

    nov = table(db_path, "2026-11")
    assert nov["城北"]["adjustment_grams"] == -100_000
    assert nov["城东"]["adjustment_grams"] == 60_000
    assert nov["城西"]["adjustment_grams"] == 40_000
    assert sum(row["total_grams"] for row in nov.values()) == 0

    # The sealed bottom table is still downloadable unchanged.
    csv_bytes_out = service.snapshot_csv(db_path, "2026-10")
    assert "城北" in csv_bytes_out.decode("utf-8-sig")


def test_split_is_atomic_on_write_failure(initialized):
    db_path = initialized
    upload(db_path, [("C1", "2026-10", "城北", "100", "1")])

    before = table(db_path, "2026-10")
    batches_before = len(service.state_view(db_path)["batches"])

    class Boom(Exception):
        pass

    original = service._insert_booking
    calls = {"n": 0}

    def exploding(conn, **kwargs):
        calls["n"] += 1
        if calls["n"] == 2:  # after the reversal, before the first new booking
            raise Boom()
        return original(conn, **kwargs)

    service._insert_booking = exploding
    try:
        with pytest.raises(Boom):
            confirm(db_path, "C1", SPLIT_ROWS, 1)
    finally:
        service._insert_booking = original

    assert table(db_path, "2026-10") == before
    assert len(service.state_view(db_path)["batches"]) == batches_before
    assert service.split_lookup(db_path, "C1")["found"] is False

    # A retry applies the whole split.
    confirm(db_path, "C1", SPLIT_ROWS, 1)
    assert service.split_lookup(db_path, "C1")["found"] is True


def test_preview_does_not_write(initialized):
    db_path = initialized
    upload(db_path, [("C1", "2026-10", "城北", "100", "1")])
    before = table(db_path, "2026-10")
    result = preview(db_path, "C1", SPLIT_ROWS, 1)
    assert result["can_confirm"] is True
    assert table(db_path, "2026-10") == before
    assert service.split_lookup(db_path, "C1")["found"] is False


def test_preview_reports_conflicts_instead_of_raising(initialized):
    db_path = initialized
    upload(db_path, [("C1", "2026-10", "城北", "100", "1")])
    result = preview(
        db_path,
        "C1",
        [("S1", "2026-10", "城东", "60", "1"),
         ("S2", "2026-10", "城西", "30", "1")],  # wrong total
        1,
    )
    assert result["can_confirm"] is False
    assert result["conflicts"]


def test_seal_during_check_window_books_split_into_new_pending_month(initialized):
    db_path = initialized
    upload(db_path, [("C1", "2026-10", "城北", "100", "1")])
    # The clerk checks the draft against October.
    assert preview(db_path, "C1", SPLIT_ROWS, 1)["can_confirm"] is True
    # Meanwhile the month is sealed and the calendar advances.
    service.seal_month(db_path, "2026-10")
    assert service.state_view(db_path)["current_pending_month"] == "2026-11"

    result = confirm(db_path, "C1", SPLIT_ROWS, 1)
    assert result["pending_month"] == "2026-11"

    # October's sealed table is unchanged; the whole split lands in November
    # as an old-month adjustment.
    sealed = service.get_snapshot(db_path, "2026-10")
    assert sealed["totals"]["total_grams"] == 100_000
    nov = table(db_path, "2026-11")
    assert nov["城北"]["adjustment_grams"] == -100_000
    assert nov["城东"]["adjustment_grams"] == 60_000
    assert nov["城西"]["adjustment_grams"] == 40_000


def test_upload_during_check_window_that_matches_is_kept(initialized):
    db_path = initialized
    upload(db_path, [("C1", "2026-10", "城北", "100", "1")])
    # Draft checked, then both split tickets arrive by ordinary upload before
    # confirmation.  Matching entries are kept, and nothing is double-booked.
    assert preview(db_path, "C1", SPLIT_ROWS, 1)["can_confirm"] is True
    upload(db_path, [SPLIT_ROWS[0]])
    upload(db_path, [SPLIT_ROWS[1]])

    result = confirm(db_path, "C1", SPLIT_ROWS, 1)
    assert result["summary"]["new"] == 0
    assert result["summary"]["kept"] == 2

    rows = table(db_path, "2026-10")
    assert rows["城北"]["total_grams"] == 0
    assert rows["城东"]["total_grams"] == 60_000
    assert rows["城西"]["total_grams"] == 40_000
