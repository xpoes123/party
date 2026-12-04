"""Poker night tools for the host: a game wheel for dealer's choice and a buy-in/cash-out ledger."""
import os
from contextlib import closing

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse

import app as party

router = APIRouter()

# (name, rules, starts on the wheel, max players before a 52-card deck runs out, needs an even count).
SEED = [
    ('NLH bomb pot', "Everyone antes (e.g. 5 BB), no preflop betting. Deal the flop and play No Limit Hold'em from there.", 1, 22, 0),
    ('PLO bomb pot', '1. Everyone antes 1 yellow ($2.50). Deal 4 cards each.\n2. No preflop betting: deal the flop straight away.\n3. Normal PLO from here: bet the flop, turn and river.\n4. Exactly 2 cards from your hand + 3 from the board.', 1, 11, 0),
    ('Double board', '1. Play it as a PLO bomb pot unless the dealer says NLH: everyone antes 1 yellow, 4 cards each, no preflop betting.\n2. Deal two boards, one above the other: two flops, bet; two turns, bet; two rivers, bet. One betting round covers both boards.\n3. At showdown, half the pot goes to the best hand on the top board, half to the best hand on the bottom board.\n4. In PLO each board uses exactly 2 of your cards + 3 from that board. One hand can win both halves.', 1, 9, 0),
    ('Crazy Pineapple', "1. Deal 5 cards each. Bet preflop.\n2. Before the flop, everyone throws away 3 cards and keeps 2.\n3. From here it's normal Hold'em: flop, turn, river, best 5 from your 2 + the board.", 1, 8, 0),
    ('Tic Tac Tomaha', '1. Deal 4 cards each. Bet preflop (pot limit).\n2. Lay 9 cards face down in a 3x3 grid.\n3. Flip the 4 corners, bet. Flip the 4 edge cards, bet. Flip the center, bet.\n4. Your hand is exactly 2 of your cards + 3 grid cards in a straight line: any row, column or diagonal (8 lines).\n5. Best hand wins.', 1, 10, 0),
    ('Cucurucho', '', 1, None, 0),
    ("Ticker Hold'em", "1. Everyone antes 1 yellow.\n2. Deal one 2-card hand per player face down on the table, then flip one card of each face up.\n3. Draft: everyone hides chips in a fist and reveals at once. All bids go in the pot. Highest bid picks a hand first, then the next highest, and so on. Ties: closest left of the button.\n4. Bet, like preflop.\n5. Flop: deal 4 cards. Fist bid again, all bids go in the pot. The high bid throws one card out, leaving a 3-card flop. Bet.\n6. Turn: deal 2 cards. Fist bid, all bids in. The high bid picks which one stays. Bet.\n7. River: same as the turn. Bet. Showdown like Hold'em.\nIf everyone bids 0, the dealer picks at random.", 1, 20, 0),
    ('Red River', "1. Normal Hold'em up to the river.\n2. If the river is red (hearts or diamonds), deal another card face up and bet again.\n3. Keep doing that while the new card is red. Stop at the first black card.\n4. Best 5 cards out of your 2 + everything on the board.", 1, 20, 0),
    ('PLO', '1. Deal 4 cards each. Pot limit.\n2. Use exactly 2 of your cards + 3 from the board.', 0, 11, 0),
    ('PLO5', '1. Deal 5 cards each. Pot limit.\n2. Still exactly 2 of your cards + 3 from the board.', 0, 8, 0),
    ('Big O', "1. Deal 5 cards each. Pot limit, Omaha betting.\n2. Use exactly 2 of your cards + 3 from the board, for both the high and the low (they can be different cards).\n3. The pot splits: half to the best high hand, half to the best low.\n4. Low hand: 5 different ranks, all 8 or lower. Aces count as low, straights and flushes don't hurt. Compare from the top card down: 7-5-4-2-A beats 8-3-2-A-4. A-2-3-4-5 is the best low.\n5. If nobody has a qualifying low, the high hand wins the whole pot.", 0, 8, 0),
    ('Omaha 8', "1. PLO with 4 cards: exactly 2 from your hand + 3 from the board.\n2. The pot splits: half to the best high hand, half to the best low. You can use different cards for each.\n3. Low hand: 5 different ranks, all 8 or lower. Aces count as low, straights and flushes don't hurt. Compare from the top card down: 7-5-4-2-A beats 8-3-2-A-4. A-2-3-4-5 is the best low.\n4. If nobody has a qualifying low, the high hand wins the whole pot.", 0, 11, 0),
    ('Courchevel', '1. Deal 5 cards each. Before any betting, deal the first flop card face up.\n2. Bet preflop (pot limit).\n3. Deal the other 2 flop cards, bet. Turn, bet. River, bet.\n4. Omaha rules: exactly 2 of your cards + 3 from the board.', 0, 8, 0),
    ('Irish', "1. Deal 4 cards each. Bet preflop.\n2. Flop, bet.\n3. Everyone throws away 2 cards and keeps 2.\n4. Turn, bet. River, bet. It's Hold'em now: best 5 from your 2 + the board, any combination.", 0, 11, 0),
    ('Super Crazy Pineapple', "1. Deal 5 cards each. Bet preflop.\n2. Flop, bet.\n3. Everyone throws away 3 cards and keeps 2.\n4. Turn and river: normal Hold'em.\n(Same as Crazy Pineapple, but you see the flop before you throw away.)", 1, 8, 0),
    ('Short deck', "Hold'em with 2-5 removed (36 cards). Flush beats full house; A-6-7-8-9 is a straight.", 0, 14, 0),
    ('Chowaha', "1. Deal 2 cards each (Hold'em). Bet.\n2. Deal 3 flops side by side. Bet.\n3. Deal 2 turn cards: one between flops 1 and 2, one between flops 2 and 3. Bet.\n4. Deal 1 river below the middle. Bet.\n5. Your board is one path: a flop + a turn card touching it + the river. Make your best 5 from your 2 cards + the 5 cards on that path.", 0, 18, 0),
    ('Drawmaha', '1. Deal 5 cards each. Bet preflop (pot limit).\n2. Flop, bet.\n3. Everyone gets one draw: throw away 0 to 5 cards and get that many new ones. (A draw: throw away any number of your cards face down and the dealer gives you that many new ones.)\n4. Turn, bet. River, bet.\n5. The pot splits in half:\n   - Omaha half: exactly 2 of your 5 cards + 3 from the board.\n   - Draw half: the best 5-card hand in your hand alone, no board.\n6. One player can win both halves.', 0, 6, 0),
    ('2-7 triple draw', '5 cards, three draws. Lowest hand wins; aces high, straights and flushes count against you. 7-5-4-3-2 is the nuts.', 0, 6, 0),
    ('Razz', "How stud works: everyone gets 2 cards face down and 1 face up, then bet. Then 3 more cards face up, one at a time, with a bet after each. Then a last card face down and a final bet. You end with 7 cards (3 hidden, 4 showing) and play your best 5. No board.\nRazz changes: lowest hand wins.\n- Aces are low. Straights and flushes don't count. Pairs are bad.\n- A-2-3-4-5 is the best hand. Compare from the top card down: 7-5-4-3-2 beats 8-4-3-2-A.\n- On the first round the highest face-up card starts the betting; after that, the best (lowest) showing hand goes first.", 0, 7, 0),
    ('7-card stud', '3 down/up to start, then 4 more up cards and a final down card, betting each street. Best 5 of 7.', 0, 7, 0),
    ('Stud 8', "How stud works: everyone gets 2 cards face down and 1 face up, then bet. Then 3 more cards face up, one at a time, with a bet after each. Then a last card face down and a final bet. You end with 7 cards (3 hidden, 4 showing) and play your best 5. No board.\nStud 8 changes: the pot splits.\n- Half to the best high hand, half to the best low. You can use different cards for each.\n- Low hand: 5 different ranks, all 8 or lower. Aces count as low, straights and flushes don't hurt. Compare from the top card down: 7-5-4-2-A beats 8-3-2-A-4. A-2-3-4-5 is the best low.\n- If nobody has a qualifying low, the high hand wins the whole pot.", 0, 7, 0),
    ('NLH', "No Limit Hold'em, the baseline. 2 cards each, best 5 from your 2 + the 5 on the board.", 0, 22, 0),
    ('PLO6', '1. Deal 6 cards each. Pot limit.\n2. Still exactly 2 of your cards + 3 from the board. Everyone has a draw, so hands run big.', 0, 7, 0),
    ('A-5 triple draw', "5 cards, three draws. Lowest hand wins; straights and flushes don't count, aces are low. A-2-3-4-5 is the nuts.", 0, 6, 0),
    ('5-card stud', 'One card down, one up, bet. Three more up cards with a bet after each. Best 5-card hand.', 0, 10, 0),
    ('Lazy Pineapple', "1. Deal 3 cards each and keep all three to the end.\n2. Normal Hold'em betting and board.\n3. At showdown, use at most 2 of your 3 cards (0, 1 or 2) with the board.", 0, 14, 0),
    ('Anaconda', "1. Everyone antes 1 white. Deal 7 cards each, face down.\n2. Pass 3 cards to your left and pick up the 3 you're passed. Then pass 2. Then pass 1.\n3. Bet.\n4. Keep your best 5, throw away the other 2. Stack your 5 face down in the order you want to show them.\n5. Everyone flips one card at the same time, then bet. Repeat until 4 cards are showing, with a bet after each.\n6. Flip the last card. Best 5-card hand wins.", 0, 7, 0),
    ('Baseball', "How stud works: everyone gets 2 cards face down and 1 face up, then bet. Then 3 more cards face up, one at a time, with a bet after each. Then a last card face down and a final bet. You end with 7 cards (3 hidden, 4 showing) and play your best 5. No board.\nBaseball changes:\n- 3s and 9s are wild.\n- If you're dealt a 4 face up, the dealer gives you an extra face-down card right away.\nBest 5 cards wins.", 0, 6, 0),
    ('Follow the Queen', "How stud works: everyone gets 2 cards face down and 1 face up, then bet. Then 3 more cards face up, one at a time, with a bet after each. Then a last card face down and a final bet. You end with 7 cards (3 hidden, 4 showing) and play your best 5. No board.\nFollow the Queen changes:\n- Queens are always wild.\n- When a queen is dealt face up, the next face-up card's rank is also wild (e.g. Q then 7: all 7s are wild).\n- If another queen comes up later, the wild rank changes to the card after it. If the last face-up card dealt is a queen, only queens are wild.", 0, 7, 0),
    ("Blind Man's Bluff", "1. Everyone antes 1 white. Deal 1 card each, face down.\n2. Without looking at it, hold your card on your forehead facing out. You can see everyone's card but your own.\n3. One round of betting, starting left of the button.\n4. Showdown: highest card wins (aces high). Ties split.\nVariant: Hold'em with one hole card on your forehead and one private.", 1, 20, 0),
    ('Team PLO', 'Even number of players only.\n1. Draw teams: deal one card face up to each player; the two highest are a team, the next two are a team, and so on. Teams last one orbit.\n2. Normal PLO (4 cards, exactly 2 + 3).\n3. Whoever wins the pot splits it with their teammate, even if the teammate folded.\n4. No talking about your hand, no showing your teammate your cards, and no soft-playing them: bet against your teammate like anyone else.', 1, 10, 1),
    ("7-2 Hold'em", "Normal Hold'em for one orbit, plus the 7-2 rule:\n1. If you win a pot holding 7-2 (any suits), you must show it.\n2. Every other player pays you 1 yellow ($2.50) on top of the pot.\n3. Bluffing with 7-2 is the point. Losing a showdown with it pays nothing.", 0, 22, 0),
    ('Iron Cross Omaha', '1. Deal 4 cards each. Bet preflop (pot limit).\n2. Lay 5 cards face down in a cross: one in the center, one above, below, left and right of it.\n3. Flip the 4 arms two at a time with a bet after each pair (left + right, then top + bottom). Flip the center, bet.\n4. Your hand is exactly 2 of your cards + either the row (left, center, right) or the column (top, center, bottom).\n5. The center card is in every hand, so it decides a lot.', 0, 11, 0),
    ('Swap PLO', 'House game.\n1. Normal PLO.\n2. After the flop betting and again after the turn betting, one card swap is auctioned.\n3. Everyone still in hides chips in a fist and reveals at once. The minimum bid is 1/4 of the pot; bidding 0 means you pass.\n4. The high bid pays into the pot (losers pay nothing), throws away one card face down, and takes the top card of the deck. Ties: closest left of the button.', 0, 9, 0),
    ("Bounty jar Hold'em", "House game.\n1. Every hand, everyone puts 1 white into a bounty jar off to the side. It keeps growing until someone wins it.\n2. Normal Hold'em.\n3. After the river betting, before showdown, the dealer turns over one card from the deck. That rank is the bounty.\n4. If the pot winner has that rank as one of their 2 hole cards, they also win the jar.\n5. If not, the jar rolls over to the next hand. At the end of the orbit, whatever's left goes to the last pot winner.", 0, 20, 0),
]


def seed():
    with closing(party.db()) as conn, conn:
        if not conn.execute("SELECT 1 FROM games").fetchone():
            conn.executemany("INSERT INTO games (name, rules, on_wheel, max_players, even) VALUES (?, ?, ?, ?, ?)", SEED)


def settle(rows: list[dict], host: str = "David") -> list[tuple[str, str, float]]:
    """Who pays whom at the end. Players who left early already settled with the host, so the host
    carries their balance. Cash buy-ins were paid to the host, so that money is the host's to pay out.
    Greedy largest-debtor-to-largest-creditor: at most n-1 payments."""
    # the host's own row may carry a full name ("David Jiang"); early balances must land on that row
    host = next((r["name"] for r in rows if r["name"].split()[:1] == [host]), host)
    net: dict[str, float] = {}
    for r in rows:
        if r["cashout"] is None:
            continue
        who = host if r["early"] else r["name"]
        cash = r.get("cash") or 0
        net[who] = net.get(who, 0) + r["cashout"] - r["buyin"] + cash
        net[host] = net.get(host, 0) - cash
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
    """Any of: on_wheel, liked, even (0/1), played (+1 when the wheel lands on it), rules, max_players (null = no limit), delete."""
    party.require_admin(request)
    b = await request.json()
    with closing(party.db()) as conn, conn:
        if b.get("delete"):
            conn.execute("DELETE FROM games WHERE id=?", (gid,))
        for col in ("on_wheel", "liked", "even"):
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
        # ledger names come from the RSVP list, so name is the join key for the settle-up text
        phones = {r["name"]: r["phone"] for r in conn.execute("SELECT name, phone FROM contacts")}
        phones |= {r["name"]: r["phone"] for r in conn.execute("SELECT name, phone FROM invites WHERE slug=?", (night,))}
    return {"rows": rows, "going": going, "settle": settle(rows), "phones": {r["name"]: phones[r["name"]] for r in rows if r["name"] in phones}}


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
    """Any of: add (buy-in delta), cashout (number or null), early (0/1), cash (paid in cash), venmo, delete."""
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
        if "cash" in b:
            conn.execute("UPDATE ledger SET cash=max(?, 0) WHERE id=?", (float(b["cash"] or 0), rid))
        if "venmo" in b:
            conn.execute("UPDATE ledger SET venmo=? WHERE id=?", (str(b["venmo"]).strip()[:40], rid))
    return {"ok": True}
