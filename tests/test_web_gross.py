"""HTTP-level tests for gross / tare intake and the ticket lookup page."""

import io

from warehouse import service


def csrf(client):
    client.get("/")
    with client.session_transaction() as sess:
        return sess["csrf"]


GROSS = "单号,清运月,街道,毛重（千克）,复称号"
TARE = "单号,清运月,皮重（千克）,复称号"


def post_csv(client, header, rows, kind, target=None):
    text = header + "\n"
    text += "".join(",".join(str(part) for part in row) + "\n" for row in rows)
    body = {"file": (io.BytesIO(text.encode("utf-8")), "batch.csv"), "kind": kind}
    if target:
        body["target_month"] = target
    return client.post(
        "/api/upload",
        data=body,
        headers={"X-CSRF-Token": csrf(client)},
        content_type="multipart/form-data",
    )


def test_gross_then_tare_through_http(client, initialized):
    response = post_csv(
        client, GROSS, [("G1", "2026-10", "城东", "1500", "1")], "gross"
    )
    assert response.status_code == 200, response.get_data(as_text=True)
    assert response.get_json()["summary"]["waiting"] == 1

    response = post_csv(client, TARE, [("G1", "2026-10", "500.25", "1")], "tare")
    assert response.status_code == 200, response.get_data(as_text=True)
    payload = response.get_json()
    assert payload["kind"] == "tare"
    assert payload["summary"]["new"] == 1
    assert payload["table"]["rows"][0]["current_grams"] == 999_750


def test_tare_table_without_street_column(client, initialized):
    response = post_csv(client, TARE, [("G1", "2026-10", "500", "1")], "tare")
    assert response.status_code == 200, response.get_data(as_text=True)


def test_gross_table_requires_street(client, initialized):
    response = post_csv(
        client, "单号,清运月,毛重（千克）,复称号", [("G1", "2026-10", "500", "1")], "gross"
    )
    assert response.status_code == 422
    payload = response.get_json()
    assert "街道" in payload["error"]
    assert payload["columns"] == ["单号", "清运月", "街道", "毛重（千克）", "复称号"]


def test_unknown_kind_rejected(client, initialized):
    response = post_csv(client, GROSS, [("G1", "2026-10", "城东", "1", "1")], "weird")
    assert response.status_code == 422


def test_dashboard_has_all_three_intake_forms(client, initialized):
    page = client.get("/").get_data(as_text=True)
    assert 'name="kind" value="gross"' in page
    assert 'name="kind" value="tare"' in page
    assert 'name="kind" value="net"' in page
    assert "单号查询" in page


def test_templates_by_kind(client, initialized):
    for kind, word in (("gross", "毛重"), ("tare", "皮重"), ("net", "净重")):
        response = client.get(f"/template.csv?kind={kind}")
        assert response.status_code == 200
        assert word in response.get_data(as_text=True)


def test_lookup_page_reports_missing_and_below(client, initialized):
    post_csv(client, GROSS, [("G1", "2026-10", "城东", "1500", "1")], "gross")
    # revision 2 gross below its tare; revision 3 tare only
    post_csv(client, GROSS, [("G1", "2026-10", "城东", "400", "2")], "gross")
    post_csv(client, TARE, [("G1", "2026-10", "500", "2")], "tare")
    post_csv(client, TARE, [("G1", "2026-10", "300", "3")], "tare")

    page = client.get("/tickets?q=G1").get_data(as_text=True)
    assert "G1" in page
    assert "缺皮重单" in page
    assert "毛重低于皮重" in page
    assert "缺毛重单" in page
    assert "尚无入账版" in page


def test_lookup_page_shows_current_booked_version(client, initialized):
    post_csv(client, GROSS, [("G1", "2026-10", "城东", "1500", "1")], "gross")
    post_csv(client, TARE, [("G1", "2026-10", "500", "1")], "tare")
    post_csv(client, GROSS, [("G1", "2026-10", "城东", "1600", "2")], "gross")

    page = client.get("/tickets?q=G1").get_data(as_text=True)
    assert "当前入账版 复称号 1" in page
    assert "净重 1000" in page
    assert "当前入账" in page


def test_seal_with_pending_weight_and_correction_after(client, initialized):
    post_csv(client, GROSS, [("G1", "2026-10", "城东", "1000", "1")], "gross")
    post_csv(client, TARE, [("G1", "2026-10", "400", "1")], "tare")
    post_csv(client, GROSS, [("G1", "2026-10", "城东", "1200", "2")], "gross")

    response = client.post(
        "/seal", data={"csrf": csrf(client), "month": "2026-10"}, follow_redirects=False
    )
    assert response.status_code == 302

    # Late tare completes revision 2, booked into November.
    response = post_csv(client, TARE, [("G1", "2026-10", "500", "2")], "tare")
    assert response.status_code == 200
    assert response.get_json()["summary"]["corrected"] == 1

    november = service.month_view(initialized, "2026-11")["table"]
    assert november["totals"]["total_grams"] == 100_000
    assert service.get_snapshot(initialized, "2026-10")["totals"]["total_grams"] == 600_000
