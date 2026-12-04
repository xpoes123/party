"""Self-check for the host tools. Run: python test_host.py"""
import os, tempfile

os.environ["PARTY_ADMIN_KEY"] = "testkey"
import app
app.DB = os.path.join(tempfile.mkdtemp(), "t.db")
app.init()
from fastapi.testclient import TestClient
from host import settle
c = TestClient(app.app)
AK = {"X-Admin-Key": "testkey"}


def test():
    r = lambda n, b, co, e=0: {"name": n, "buyin": b, "cashout": co, "early": e}
    assert settle([r("A", 50, 120), r("B", 100, 30), r("C", 50, 50)]) == [("B", "A", 70)]
    # Early leaver lost $50 and paid David, so David now owes the winners that $50.
    assert sorted(settle([r("E", 50, 0, 1), r("A", 50, 100), r("David", 50, 50)])) == [("David", "A", 50)]
    # David is also a player: his own result and the bank merge into one payment.
    assert settle([r("E", 50, 0, 1), r("David", 50, 20), r("A", 50, 130)]) == [("David", "A", 80)]
    assert settle([r("A", 50, None)]) == []
    assert settle([r("E", 50, 0, 1), r("David Jiang", 50, 20), r("A", 50, 130)]) == [("David Jiang", "A", 80)]
    # B paid $100 cash to David and lost it all: B owes nothing, David pays A out of the cash.
    rc = lambda n, b, co, cash: {**r(n, b, co), "cash": cash}
    assert settle([rc("B", 100, 0, 100), rc("A", 100, 200, 0), rc("David", 100, 100, 0)]) == [("David", "A", 100)]
    # B paid $100 cash, rebought another $100 on credit, cashed out 50: cash covers $100, B still owes A $50.
    assert settle([rc("B", 200, 50, 100), rc("A", 100, 150, 0), rc("David", 100, 200, 0)]) == [("B", "A", 50)]

    assert c.get("/admin/games").status_code == 403
    g = c.get("/admin/games", headers=AK).json()
    assert any(x["name"] == "Crazy Pineapple" and x["on_wheel"] for x in g)
    c.post("/admin/games", headers=AK, json={"name": "Stud hi-lo", "rules": "split"})
    gid = next(x["id"] for x in c.get("/admin/games", headers=AK).json() if x["name"] == "Stud hi-lo")
    c.post(f"/admin/games/{gid}", headers=AK, json={"liked": 1, "played": 1})
    x = next(x for x in c.get("/admin/games", headers=AK).json() if x["id"] == gid)
    assert x["liked"] == 1 and x["played"] == 1 and x["on_wheel"] == 1
    c.post(f"/admin/games/{gid}", headers=AK, json={"max_players": 7})
    assert next(x for x in c.get("/admin/games", headers=AK).json() if x["id"] == gid)["max_players"] == 7
    c.post(f"/admin/games/{gid}", headers=AK, json={"max_players": None})
    assert next(x for x in c.get("/admin/games", headers=AK).json() if x["id"] == gid)["max_players"] is None
    assert next(x for x in g if x["name"] == "PLO5")["max_players"] == 8
    assert next(x for x in g if x["name"] == "Team PLO")["even"] == 1
    assert "\n" in next(x for x in g if x["name"] == "Razz")["rules"]

    c.post("/admin/ledger/poker", headers=AK, json={"names": ["A", "B", "A"], "buyin": 50})
    rows = c.get("/admin/ledger/poker", headers=AK).json()["rows"]
    assert [r["name"] for r in rows] == ["A", "B"]
    a, b = rows[0]["id"], rows[1]["id"]
    c.post(f"/admin/ledger/row/{b}", headers=AK, json={"add": 50})
    c.post(f"/admin/ledger/row/{a}", headers=AK, json={"cashout": 150, "venmo": "@a"})
    c.post(f"/admin/ledger/row/{b}", headers=AK, json={"cashout": 0})
    assert c.get("/admin/ledger/poker", headers=AK).json()["settle"] == [["B", "A", 100]]
    assert c.get("/admin/ledger/poker", headers=AK).json()["phones"] == {}
    print("ok")


if __name__ == "__main__":
    test()
