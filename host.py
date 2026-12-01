"""Poker night tools for the host: a game wheel for dealer's choice and a buy-in/cash-out ledger."""
import os
from contextlib import closing

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse

import app as party

router = APIRouter()

# (name, rules, starts on the wheel, max players before a 52-card deck runs out). Blank rules = house rules.
SEED = [
    ("NLH bomb pot", "Everyone antes (e.g. 5 BB), no preflop betting. Deal the flop and play No Limit Hold'em from there.", 1, 22),
    ("PLO bomb pot", "Everyone antes, no preflop betting. 4 cards each, Pot Limit Omaha from the flop: use exactly 2 from your hand + 3 from the board.", 1, 11),
    ("Double board", "Two boards are dealt at once. Half the pot goes to the best hand on each board. Works with NLH or PLO, great as a bomb pot.", 1, 9),
    ("Crazy Pineapple", "Hold'em with 3 hole cards. Bet preflop, deal the flop, then everyone discards 1 card. Play the rest as Hold'em.", 1, 14),
    ("Tic Tac Tomaha", "4 cards each. 9 board cards in a 3x3 grid, revealed in steps. Use exactly 2 hole cards + any row, column or diagonal of 3.", 1, 10),
    ("5-card draw", "5 cards each, bet, then draw up to 3 (4 with an ace), bet again. Best 5-card hand wins.", 1, 6),
    ("Cucurucho", "", 1, None),
    ("Ticker Hold'em", "Everyone antes 1 yellow. Deal one 2-card hand per player on the table, one card face up. Everyone bids in a fist (all bids go in the pot); highest bid picks a hand first, then the next highest, and so on. Bet. Flop: deal 4, all-pay bid, high bid throws one out. Bet. Turn and river: deal 2, all-pay bid, high bid picks which stays. Bet. Ties: closest left of the button.", 1, 20),
    ("Red River", "Hold'em, but if the river is red, deal another card and bet again. Keep going until a black card comes.", 1, 20),
    ("PLO", "4 cards each, Pot Limit. Use exactly 2 hole cards + 3 board cards.", 0, 11),
    ("PLO5", "PLO with 5 hole cards. Still exactly 2 from your hand + 3 from the board.", 0, 8),
    ("Big O", "5-card Omaha hi-lo: best high and best qualifying low (8 or better) split the pot. 2 from hand + 3 from board for each.", 0, 8),
    ("Omaha 8", "4-card Omaha hi-lo, 8-or-better low splits the pot.", 0, 11),
    ("Courchevel", "5-card PLO, but the first flop card is dealt face up before preflop betting.", 0, 8),
    ("Irish", "4 cards each, bet preflop and on the flop like Omaha, then discard 2. Play the turn and river as Hold'em.", 0, 11),
    ("Super Crazy Pineapple", "Hold'em with 5 hole cards. Bet preflop, deal the flop, then everyone discards down to 2. Play the rest as Hold'em.", 1, 8),
    ("Short deck", "Hold'em with 2-5 removed (36 cards). Flush beats full house; A-6-7-8-9 is a straight.", 0, 14),
    ("Chowaha", "Hold'em/Omaha with 3 flops, 2 turns, 1 river. Make your hand along one path: a flop, the turn next to it, and the river.", 0, 18),
    ("Drawmaha", "5 cards each, Omaha-style board, plus one draw after the flop. Half the pot to the best Omaha hand, half to the best 5-card hand in your fist.", 0, 6),
    ("2-7 triple draw", "5 cards, three draws. Lowest hand wins; aces high, straights and flushes count against you. 7-5-4-3-2 is the nuts.", 0, 6),
    ("Badugi", "4 cards, three draws. Best low hand with 4 different suits and ranks. A-2-3-4 rainbow is the nuts.", 0, 6),
    ("Razz", "7-card stud for low. A-2-3-4-5 is the nuts; straights and flushes don't count.", 0, 7),
    ("7-card stud", "3 down/up to start, then 4 more up cards and a final down card, betting each street. Best 5 of 7.", 0, 7),
    ("Stud 8", "7-card stud hi-lo, 8-or-better low splits the pot.", 0, 7),
    ("NLH", "No Limit Hold'em, the baseline. 2 cards each, best 5 from your 2 + the 5 on the board.", 0, 22),
    ("PLO6", "PLO with 6 hole cards. Still exactly 2 from your hand + 3 from the board. Everyone has a draw.", 0, 7),
    ("A-5 triple draw", "5 cards, three draws. Lowest hand wins; straights and flushes don't count, aces are low. A-2-3-4-5 is the nuts.", 0, 6),
    ("Badacey", "Triple draw with 5 cards. Half the pot to the best badugi (4 of your cards), half to the best A-5 low (all 5).", 0, 6),
    ("Badeucy", "Like Badacey, but the low half is 2-7: aces high, straights and flushes count against you.", 0, 6),
    ("5-card stud", "One card down, one up, bet. Three more up cards with a bet after each. Best 5-card hand.", 0, 10),
    ("Lazy Pineapple", "Hold'em with 3 hole cards, kept until the river. Use at most 2 of them in your hand.", 0, 14),
    ("Anaconda", "7 cards each. Pass 3 to the left, then 2, then 1. Make your best 5, then roll cards up one at a time with a bet after each.", 0, 7),
    ("Baseball", "7-card stud: 3s and 9s are wild. A 4 dealt face up gets you an extra card.", 0, 6),
    ("Follow the Queen", "7-card stud: queens are wild, and so is whatever up card comes right after the last queen shown.", 0, 7),
]


def seed():
    with closing(party.db()) as conn, conn:
        if not conn.execute("SELECT 1 FROM games").fetchone():
            conn.executemany("INSERT INTO games (name, rules, on_wheel, max_players) VALUES (?, ?, ?, ?)", SEED)


def settle(rows: list[dict], host: str = "David") -> list[tuple[str, str, float]]:
    """Who pays whom at the end. Players who left early already settled with the host, so the host
    carries their balance. Greedy largest-debtor-to-largest-creditor: at most n-1 payments."""
    net: dict[str, float] = {}
    for r in rows:
        if r["cashout"] is None:
            continue
        who = host if r["early"] else r["name"]
        net[who] = net.get(who, 0) + r["cashout"] - r["buyin"]
    debt = sorted([[n, -v] for n, v in net.items() if v < -0.005], key=lambda x: -x[1])
    cred = sorted([[n, v] for n, v in net.items() if v > 0.005], key=lambda x: -x[1])
    out = []
    while debt and cred:
        amt = round(min(debt[0][1], cred[0][1]), 2)
        if debt[0][0] != cred[0][0]:
            out.append((debt[0][0], cred[0][0], amt))
        debt[0][1] -= amt
        cred[0][1] -= amt
        if debt[0][1] < 0.005:
            debt.pop(0)
        if cred[0][1] < 0.005:
            cred.pop(0)
        debt.sort(key=lambda x: -x[1])
        cred.sort(key=lambda x: -x[1])
    return out


@router.get("/admin/host")
def host_page():
    return FileResponse(os.path.join(party.STATIC, "host.html"), headers={"Cache-Control": "no-store"})


@router.get("/admin/games")
def games(request: Request):
    party.require_admin(request)
    seed()
    with closing(party.db()) as conn:
        return [dict(r) for r in conn.execute("SELECT * FROM games ORDER BY on_wheel DESC, liked DESC, name")]


@router.post("/admin/games")
async def add_game(request: Request):
    party.require_admin(request)
    b = await request.json()
    name = (b.get("name") or "").strip()[:60]
    if not name:
        raise HTTPException(400, "name required")
    with closing(party.db()) as conn, conn:
        conn.execute("INSERT OR IGNORE INTO games (name, rules, on_wheel) VALUES (?, ?, 1)", (name, (b.get("rules") or "")[:600]))
    return {"ok": True}


@router.post("/admin/games/{gid}")
async def edit_game(gid: int, request: Request):
    """Any of: on_wheel, liked (0/1), played (+1 when the wheel lands on it), rules, max_players (null = no limit), delete."""
    party.require_admin(request)
    b = await request.json()
    with closing(party.db()) as conn, conn:
        if b.get("delete"):
            conn.execute("DELETE FROM games WHERE id=?", (gid,))
        for col in ("on_wheel", "liked"):
            if col in b:
                conn.execute(f"UPDATE games SET {col}=? WHERE id=?", (int(bool(b[col])), gid))
        if "max_players" in b:
            conn.execute("UPDATE games SET max_players=? WHERE id=?", (int(b["max_players"]) if b["max_players"] else None, gid))
        if "rules" in b:
            conn.execute("UPDATE games SET rules=? WHERE id=?", (str(b["rules"])[:600], gid))
        if b.get("played"):
            conn.execute("UPDATE games SET played=played+1 WHERE id=?", (gid,))
    return {"ok": True}


@router.get("/admin/ledger/{night}")
def ledger(night: str, request: Request):
    party.require_admin(request)
    with closing(party.db()) as conn:
        rows = [dict(r) for r in conn.execute("SELECT * FROM ledger WHERE night=? ORDER BY id", (night,))]
        going = [r["name"] for r in conn.execute("SELECT name FROM invites WHERE slug=? AND status='going' ORDER BY name", (night,))]
    return {"rows": rows, "going": going, "settle": settle(rows)}


@router.post("/admin/ledger/{night}")
async def ledger_add(night: str, request: Request):
    """Add players: {names: [...], buyin}. Existing names are skipped."""
    party.require_admin(request)
    b = await request.json()
    with closing(party.db()) as conn, conn:
        for n in b.get("names", []):
            if (n := str(n).strip()[:60]):
                conn.execute("INSERT OR IGNORE INTO ledger (night, name, buyin) VALUES (?, ?, ?)", (night, n, float(b.get("buyin", 0))))
    return {"ok": True}


@router.post("/admin/ledger/row/{rid}")
async def ledger_edit(rid: int, request: Request):
    """Any of: add (buy-in delta), cashout (number or null), early (0/1), venmo, delete."""
    party.require_admin(request)
    b = await request.json()
    with closing(party.db()) as conn, conn:
        if b.get("delete"):
            conn.execute("DELETE FROM ledger WHERE id=?", (rid,))
        if "add" in b:
            conn.execute("UPDATE ledger SET buyin=max(buyin+?, 0) WHERE id=?", (float(b["add"]), rid))
        if "cashout" in b:
            conn.execute("UPDATE ledger SET cashout=? WHERE id=?", (None if b["cashout"] is None else float(b["cashout"]), rid))
        if "early" in b:
            conn.execute("UPDATE ledger SET early=? WHERE id=?", (int(bool(b["early"])), rid))
        if "venmo" in b:
            conn.execute("UPDATE ledger SET venmo=? WHERE id=?", (str(b["venmo"]).strip()[:40], rid))
    return {"ok": True}
