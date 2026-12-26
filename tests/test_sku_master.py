"""The preview loads the SKU master. Blanks stay blank."""

from web.db import connect, init_db
from web.sku_master import CATALOG, seed_sku_master


def test_the_catalog_loads_and_does_not_invent_a_blank(tmp_path):
    path = tmp_path / "master.sqlite3"
    init_db(str(path))
    added = seed_sku_master(str(path), CATALOG)
    assert added == 266
    assert seed_sku_master(str(path), CATALOG) == 0  # a second load does not overwrite
    conn = connect(str(path))
    cans = conn.execute(
        "SELECT sku, length_in, width_in, height_in, weight_lb, units_per_case, pallet_length_in "
        "FROM skus WHERE sku IN ('CN23SV-16OZ', 'CN23BK-16OZ') ORDER BY sku"
    ).fetchall()
    blank = conn.execute(
        "SELECT weight_lb, units_per_case, length_in FROM skus WHERE sku = 'CN23SV-12OZ'"
    ).fetchone()
    keg = conn.execute(
        "SELECT length_in, weight_lb, units_per_case FROM skus WHERE sku = 'KEG20L-Slimline-C02'"
    ).fetchone()
    ready = conn.execute(
        "SELECT COUNT(*) FROM skus WHERE length_in IS NOT NULL AND width_in IS NOT NULL "
        "AND height_in IS NOT NULL AND weight_lb IS NOT NULL"
    ).fetchone()[0]
    conn.close()
    assert [row["sku"] for row in cans] == ["CN23BK-16OZ", "CN23SV-16OZ"]
    assert all(row["weight_lb"] == 300 and row["pallet_length_in"] == 56 and row["units_per_case"] == 3112 for row in cans)
    assert blank["weight_lb"] is None and blank["units_per_case"] is None and blank["length_in"] is None
    assert keg["length_in"] == 9.57 and keg["weight_lb"] is None and keg["units_per_case"] is None
    assert ready == 2


def test_a_blank_row_still_shows_on_the_sku_page(tmp_path):
    from web.app import create_app
    from web.auth import create_user
    from web.config import load_settings

    path = tmp_path / "t.sqlite3"
    catalog = tmp_path / "few.csv"
    catalog.write_text(
        "sku,name,length_in,width_in,height_in,weight_lb,units_per_case,ship_mode,note\n"
        "CAN,Can,56,44,64,300,3112,pallet,Ready.\n"
        "OPEN,Open,,,,,,pallet,Left blank.\n"
    )
    settings = load_settings(env={}, secret_key="test-secret", database_path=str(path), origin={
        "address": {"line1": "1 Dock Rd", "city": "Ashland", "state": "VA", "postal_code": "23005"},
        "contact": {"company": "Wine and Beer Supply", "name": "Dock", "phone": "8045550100"},
        "emergency": {"name": "Greg", "phone": "8045550111"},
    }, p1_key="", confirm_delays=(15.0,), driving=False, secure_cookies=False, local_login=True)
    app = create_app(settings, client_factory=lambda _s: None)
    seed_sku_master(str(path), catalog)
    conn = connect(str(path))
    create_user(conn, "rep@example.com", "Rae", "correct horse battery")
    conn.close()
    client = app.test_client()
    page = client.get("/login").get_data(as_text=True)
    import re
    token = re.search(r'name="_csrf" value="([^"]+)"', page).group(1)
    assert client.post("/login", data={"_csrf": token, "email": "rep@example.com", "password": "correct horse battery"}).status_code == 302
    body = client.get("/skus").get_data(as_text=True)
    assert "CAN" in body and "56 x 44 x 64" in body and "300" in body
    assert "OPEN" in body and "Left blank." in body and "3112" in body
    assert ">1<" not in body.split("OPEN")[1].split("</tr>")[0]
