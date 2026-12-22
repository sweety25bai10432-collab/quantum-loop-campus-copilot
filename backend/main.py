"""
Swiggy Campus Copilot — Main FastAPI Server
Run: uvicorn main:app --reload
Docs: http://127.0.0.1:8000/docs
Demo login: aarav@vitbhopal.ac.in / campus1234
"""

from __future__ import annotations

import json
import secrets
import sqlite3
import string
import uuid
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta, timezone
from typing import Any, Literal

from fastapi import Depends, FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field, field_validator

from auth import create_token, current_student, verify_password
from database import get_db, hash_password, init_and_seed_db, now_iso

# ---------------- PILOT GUARDRAILS ----------------
CREDIT_SPEND_PERCENT = 0.10             # ~10% of last 30 days' food spend
CREDIT_PILOT_CAP_PAISE = 100_000        # ₹1,000 cap in pilot
MIN_CREDIT_AGE = 18                     # 18+ only
DUE_DAY_START, DUE_DAY_END = 1, 5       # Repaid next month, days 1–5
PILOT_MAX_CREDIT_USERS = 200
ON_TIME_POINTS = 50
PREORDER_POINTS = 10
PILOT_REWARDS_BUDGET_PAISE = 2_500_000  # ₹25,000 pilot pool
POINT_VALUE_PAISE = 100                 # 1 point = ₹1 illustrative value
BULK_MAX_PEOPLE = 50
DIET_DISCLAIMER = (
    "Informational suggestions based on price and menu tags only — "
    "not medical or dietary advice."
)


def p2i(paise: int) -> float:
    return round(paise / 100.0, 2)


def i2p(inr: float) -> int:
    return int(round(inr * 100))


# ---------------- APP STARTUP ----------------
@asynccontextmanager
async def lifespan(_app: FastAPI):
    init_and_seed_db()
    yield


app = FastAPI(title="Swiggy Campus Copilot API", version="0.1.0-pilot", lifespan=lifespan)
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"])


# ---------------- REQUEST SCHEMAS ----------------
class RegisterReq(BaseModel):
    name: str = Field(..., min_length=2)
    email: str
    password: str = Field(..., min_length=8)
    date_of_birth: date
    monthly_budget_inr: float = Field(default=3000, gt=0)
    food_preferences: list[str] = Field(default_factory=list)

    @field_validator("email")
    @classmethod
    def check_email(cls, v: str) -> str:
        if "@" not in v:
            raise ValueError("Invalid email")
        return v.strip().lower()


class LoginReq(BaseModel):
    email: str
    password: str


class ConsentReq(BaseModel):
    purpose: Literal["spend_analysis", "credit_terms", "food_preferences"]
    granted: bool


class OrderReq(BaseModel):
    restaurant_name: str
    total_inr: float = Field(..., gt=0)


class CreditAcceptReq(BaseModel):
    accept_terms: bool


class CreditDrawReq(BaseModel):
    amount_inr: float = Field(..., gt=0, le=1000)
    restaurant_name: str = "AB1 Block Canteen"


class CreditRepayReq(BaseModel):
    amount_inr: float = Field(..., gt=0, le=1000)
    repaid_day_of_month: int | None = Field(default=None, ge=1, le=31)


class SplitCreateReq(BaseModel):
    title: str
    vendor_id: int
    private_cap_inr: float = Field(..., gt=0)
    shared_fee_inr: float = Field(default=30, ge=0)


class SplitJoinReq(BaseModel):
    join_code: str
    private_cap_inr: float = Field(..., gt=0)


class SplitItemReq(BaseModel):
    menu_item_id: int
    quantity: int = Field(default=1, ge=1, le=20)


class SmartBillReq(BaseModel):
    item_ids: list[int] = Field(..., min_length=1)
    mode: Literal["cheaper", "better_value"] = "cheaper"
    target_budget_inr: float | None = Field(default=None, gt=0)
    veg_only: bool = False


class PreorderItem(BaseModel):
    menu_item_id: int
    quantity: int = Field(default=1, ge=1, le=10)


class PreorderReq(BaseModel):
    slot_id: int
    items: list[PreorderItem] = Field(..., min_length=1)


class BulkOrderItem(BaseModel):
    menu_item_id: int
    quantity: int = Field(default=1, ge=1, le=100)


class BulkOrderReq(BaseModel):
    vendor_id: int
    event_name: str
    headcount: int = Field(..., ge=5, le=BULK_MAX_PEOPLE)
    delivery_location: str
    requested_at: str
    items: list[BulkOrderItem] = Field(..., min_length=1)


class MCPInvokeReq(BaseModel):
    tool_name: str
    arguments: dict[str, Any] = Field(default_factory=dict)


# ---------------- BUSINESS LOGIC HELPERS ----------------
def award_points(db: sqlite3.Connection, student_id: int, pts: int, reason: str) -> int:
    used = db.execute("SELECT COALESCE(SUM(points), 0) FROM points_ledger WHERE points > 0").fetchone()[0]
    if (used + pts) * POINT_VALUE_PAISE > PILOT_REWARDS_BUDGET_PAISE:
        return 0
    db.execute("UPDATE students SET points_balance = points_balance + ? WHERE id = ?", (pts, student_id))
    db.execute(
        "INSERT INTO points_ledger (student_id, points, reason, created_at) VALUES (?,?,?,?)",
        (student_id, pts, reason, now_iso()),
    )
    return pts


def check_credit_eligibility(db: sqlite3.Connection, s: sqlite3.Row) -> dict[str, Any]:
    dob = date.fromisoformat(s["date_of_birth"])
    today = date.today()
    age = today.year - dob.year - ((today.month, today.day) < (dob.month, dob.day))
    c_row = db.execute(
        "SELECT granted FROM consents WHERE student_id = ? AND purpose = 'spend_analysis' ORDER BY id DESC LIMIT 1",
        (s["id"],),
    ).fetchone()
    consented = bool(c_row and c_row["granted"])
    reasons = []
    if age < MIN_CREDIT_AGE:
        reasons.append("Must be at least 18 years old.")
    if not consented:
        reasons.append("Explicit 'spend_analysis' consent is required.")
    cutoff = (datetime.now(timezone.utc) - timedelta(days=30)).isoformat()
    spend = (
        db.execute(
            "SELECT COALESCE(SUM(total_paise), 0) FROM orders WHERE student_id = ? AND ordered_at >= ? AND source != 'credit_week4'",
            (s["id"], cutoff),
        ).fetchone()[0]
        if consented
        else 0
    )
    limit_paise = min(int(round(spend * CREDIT_SPEND_PERCENT)), CREDIT_PILOT_CAP_PAISE)
    if consented and limit_paise <= 0:
        reasons.append("No eligible food spend in the last 30 days.")
    active_cnt = db.execute("SELECT COUNT(*) FROM credit_accounts WHERE status = 'active'").fetchone()[0]
    slots_left = max(0, PILOT_MAX_CREDIT_USERS - active_cnt)
    if slots_left <= 0:
        reasons.append("Pilot limit of 200 active credit users reached.")
    return {
        "eligible": len(reasons) == 0,
        "reasons_ineligible": reasons,
        "age_years": age,
        "spend_analysis_consent_granted": consented,
        "last_30d_spend_inr": p2i(spend),
        "calculated_limit_inr": p2i(limit_paise),
        "pilot_cap_inr": p2i(CREDIT_PILOT_CAP_PAISE),
        "auto_opt_in": False,
        "auto_limit_increase": False,
        "pilot_slots_remaining": slots_left,
        "lender_partner": "PilotMockNBFC",
    }


def split_summary(db: sqlite3.Connection, group_id: int, viewer_id: int) -> dict[str, Any]:
    g = db.execute("SELECT * FROM split_groups WHERE id = ?", (group_id,)).fetchone()
    if not g:
        raise HTTPException(status_code=404, detail="Split group not found.")
    members = db.execute("SELECT * FROM split_members WHERE group_id = ? ORDER BY id", (group_id,)).fetchall()
    if not any(m["student_id"] == viewer_id for m in members):
        raise HTTPException(status_code=403, detail="Join this group first.")
    base_fee, rem = divmod(g["shared_fee_paise"], len(members))
    total_items = 0
    all_ok = True
    my_view = None
    others = []
    for idx, m in enumerate(members):
        fee = base_fee + (1 if idx < rem else 0)
        items = db.execute(
            "SELECT si.quantity, si.unit_price_paise, mi.name FROM split_items si JOIN menu_items mi ON mi.id = si.menu_item_id WHERE si.member_id = ?",
            (m["id"],),
        ).fetchall()
        sub = sum(i["quantity"] * i["unit_price_paise"] for i in items)
        est = sub + fee
        ok = est <= m["private_cap_paise"]
        total_items += sub
        all_ok = all_ok and ok
        if m["student_id"] == viewer_id:
            my_view = {
                "private_cap_inr": p2i(m["private_cap_paise"]),
                "items": [{"name": i["name"], "qty": i["quantity"], "line_total_inr": p2i(i["quantity"] * i["unit_price_paise"])} for i in items],
                "subtotal_inr": p2i(sub),
                "shared_fee_inr": p2i(fee),
                "estimated_total_inr": p2i(est),
                "remaining_under_cap_inr": p2i(m["private_cap_paise"] - est),
                "within_private_cap": ok,
            }
        else:
            stu = db.execute("SELECT name FROM students WHERE id = ?", (m["student_id"],)).fetchone()
            # PRIVACY: private_cap_inr is NEVER exposed to other group members
            others.append({
                "student_id": m["student_id"],
                "name": stu["name"] if stu else "Student",
                "items_count": sum(i["quantity"] for i in items),
                "subtotal_inr": p2i(sub),
                "shared_fee_inr": p2i(fee),
                "within_private_cap": ok,
            })
    return {
        "group_id": g["id"],
        "join_code": g["join_code"],
        "title": g["title"],
        "group_grand_total_inr": p2i(total_items + g["shared_fee_paise"]),
        "all_members_within_cap": all_ok,
        "my_view": my_view,
        "other_members": others,
    }


def run_smart_bill(db: sqlite3.Connection, req: SmartBillReq) -> dict[str, Any]:
    orig_total = opt_total = 0
    swaps = []
    for item_id in req.item_ids:
        orig = db.execute("SELECT * FROM menu_items WHERE id = ?", (item_id,)).fetchone()
        if not orig:
            raise HTTPException(status_code=404, detail=f"Menu item {item_id} not found.")
        orig_total += orig["price_paise"]
        q = "SELECT * FROM menu_items WHERE category = ? AND id != ?" + (
            " AND is_veg = 1" if (req.veg_only or orig["is_veg"]) else ""
        )
        cands = db.execute(q, (orig["category"], orig["id"])).fetchall()
        best = None
        if req.mode == "cheaper":
            cheaper = [c for c in cands if c["price_paise"] < orig["price_paise"]]
            if cheaper:
                best = min(cheaper, key=lambda c: (c["price_paise"], -c["value_score"]))
        else:
            better = [c for c in cands if c["price_paise"] <= orig["price_paise"] and c["value_score"] > orig["value_score"]]
            if better:
                best = max(better, key=lambda c: (c["value_score"], -c["price_paise"]))
        if best:
            opt_total += best["price_paise"]
            swaps.append({
                "original": orig["name"],
                "original_price_inr": p2i(orig["price_paise"]),
                "suggested": best["name"],
                "suggested_price_inr": p2i(best["price_paise"]),
                "savings_inr": p2i(orig["price_paise"] - best["price_paise"]),
                "value_score_delta": best["value_score"] - orig["value_score"],
            })
        else:
            opt_total += orig["price_paise"]
    return {
        "mode": req.mode,
        "original_total_inr": p2i(orig_total),
        "optimized_total_inr": p2i(opt_total),
        "total_savings_inr": p2i(orig_total - opt_total),
        "within_target_budget": opt_total <= i2p(req.target_budget_inr) if req.target_budget_inr else None,
        "swaps": swaps,
        "disclaimer": DIET_DISCLAIMER,
    }


# ---------------- API ROUTES ----------------
@app.get("/")
def home():
    return {"message": "Swiggy Campus Copilot API is running! Open /docs to test."}

@app.get("/health")
def health():
    return {"status": "ok", "credit_pilot_cap_inr": 1000, "auto_opt_in": False, "bulk_max_people": BULK_MAX_PEOPLE}


@app.post("/api/v1/students/register", status_code=201)
def register(req: RegisterReq, db: sqlite3.Connection = Depends(get_db)):
    try:
        sid = db.execute(
            "INSERT INTO students (name, email, password_hash, date_of_birth, monthly_budget_paise, food_preferences_json, created_at) VALUES (?,?,?,?,?,?,?)",
            (req.name, req.email, hash_password(req.password), req.date_of_birth.isoformat(), i2p(req.monthly_budget_inr), json.dumps(req.food_preferences), now_iso()),
        ).lastrowid
        db.commit()
    except sqlite3.IntegrityError:
        raise HTTPException(status_code=409, detail="Email already registered.")
    return {"access_token": create_token(sid), "token_type": "bearer", "student_id": sid}


@app.post("/api/v1/students/login")
def login(req: LoginReq, db: sqlite3.Connection = Depends(get_db)):
    s = db.execute("SELECT * FROM students WHERE email = ?", (req.email.strip().lower(),)).fetchone()
    if not s or not verify_password(req.password, s["password_hash"]):
        raise HTTPException(status_code=401, detail="Invalid email or password.")
    return {"access_token": create_token(s["id"]), "token_type": "bearer", "name": s["name"], "points_balance": s["points_balance"]}

@app.get("/api/v1/students/me")
def get_my_profile(
    s: sqlite3.Row = Depends(current_student)
):
    return {
        "student_id": s["id"],
        "name": s["name"],
        "email": s["email"],
        "campus": s["campus"],
        "monthly_budget_inr": p2i(s["monthly_budget_paise"]),
        "points_balance": s["points_balance"]
    }


@app.get("/api/v1/students/me/orders")
def get_my_orders(
    s: sqlite3.Row = Depends(current_student),
    db: sqlite3.Connection = Depends(get_db)
):
    current_month = datetime.now(timezone.utc).strftime("%Y-%m")

    orders = db.execute(
        """
        SELECT id, restaurant_name, total_paise, ordered_at
        FROM orders
        WHERE student_id = ?
        ORDER BY ordered_at DESC
        """,
        (s["id"],)
    ).fetchall()

    monthly_orders = [
        order for order in orders
        if order["ordered_at"].startswith(current_month)
    ]

    monthly_spent = sum(
        order["total_paise"] for order in monthly_orders
    )

    return {
        "monthly_spent_inr": p2i(monthly_spent),
        "monthly_order_count": len(monthly_orders),
        "total_orders": len(orders),
        "orders": [
            {
                "order_id": order["id"],
                "restaurant_name": order["restaurant_name"],
                "total_inr": p2i(order["total_paise"]),
                "ordered_at": order["ordered_at"]
            }
            for order in orders
        ]
    }


@app.post("/api/v1/students/me/consents", status_code=201)
def record_consent(req: ConsentReq, s: sqlite3.Row = Depends(current_student), db: sqlite3.Connection = Depends(get_db)):
    db.execute("INSERT INTO consents (student_id, purpose, granted, recorded_at) VALUES (?,?,?,?)", (s["id"], req.purpose, int(req.granted), now_iso()))
    db.commit()
    return {"purpose": req.purpose, "granted": req.granted}


@app.post("/api/v1/students/me/orders", status_code=201)
def add_order(req: OrderReq, s: sqlite3.Row = Depends(current_student), db: sqlite3.Connection = Depends(get_db)):
    oid = db.execute("INSERT INTO orders (student_id, restaurant_name, total_paise, ordered_at) VALUES (?,?,?,?)", (s["id"], req.restaurant_name, i2p(req.total_inr), now_iso())).lastrowid
    db.commit()
    return {"order_id": oid, "total_inr": req.total_inr}


# 1) Month-End Credit
@app.get("/api/v1/credit/eligibility")
def credit_eligibility(s: sqlite3.Row = Depends(current_student), db: sqlite3.Connection = Depends(get_db)):
    return check_credit_eligibility(db, s)


@app.post("/api/v1/credit/accept")
def credit_accept(req: CreditAcceptReq, s: sqlite3.Row = Depends(current_student), db: sqlite3.Connection = Depends(get_db)):
    if not req.accept_terms:
        raise HTTPException(status_code=400, detail="Explicit acceptance required (no auto-opt-in).")
    elig = check_credit_eligibility(db, s)
    if not elig["eligible"]:
        raise HTTPException(status_code=403, detail=elig["reasons_ineligible"])
    limit_p = i2p(elig["calculated_limit_inr"])
    lender_ref = f"NBFC-{s['id']}-{uuid.uuid4().hex[:6].upper()}"
    db.execute("INSERT INTO consents (student_id, purpose, granted, recorded_at) VALUES (?, 'credit_terms', 1, ?)", (s["id"], now_iso()))
    existing = db.execute("SELECT * FROM credit_accounts WHERE student_id = ?", (s["id"],)).fetchone()
    if existing:
        final_limit = existing["approved_limit_paise"] if existing["approved_limit_paise"] > 0 else limit_p
        db.execute("UPDATE credit_accounts SET status='active', approved_limit_paise=?, lender_ref=?, terms_accepted_at=? WHERE id=?", (final_limit, lender_ref, now_iso(), existing["id"]))
    else:
        db.execute("INSERT INTO credit_accounts (student_id, status, approved_limit_paise, lender_ref, terms_version, terms_accepted_at) VALUES (?,'active',?,?, 'pilot-v1', ?)", (s["id"], limit_p, lender_ref, now_iso()))
    db.commit()
    return {"status": "active", "approved_limit_inr": p2i(limit_p if not existing else (existing["approved_limit_paise"] or limit_p)), "lender_ref": lender_ref}


@app.post("/api/v1/credit/draw")
def credit_draw(req: CreditDrawReq, s: sqlite3.Row = Depends(current_student), db: sqlite3.Connection = Depends(get_db)):
    acc = db.execute("SELECT * FROM credit_accounts WHERE student_id = ? AND status = 'active'", (s["id"],)).fetchone()
    if not acc:
        raise HTTPException(status_code=403, detail="Accept credit terms first.")
    amt = i2p(req.amount_inr)
    avail = acc["approved_limit_paise"] - acc["used_paise"]
    if amt > avail:
        raise HTTPException(status_code=400, detail=f"Exceeds available limit (₹{p2i(avail)}).")
    today = date.today()
    due = date(today.year + (1 if today.month == 12 else 0), 1 if today.month == 12 else today.month + 1, DUE_DAY_END).isoformat()
    tx_id = f"DISB-{uuid.uuid4().hex[:8].upper()}"
    db.execute("UPDATE credit_accounts SET used_paise = used_paise + ? WHERE id = ?", (amt, acc["id"]))
    db.execute("INSERT INTO orders (student_id, restaurant_name, total_paise, source, ordered_at) VALUES (?,?,?, 'credit_week4', ?)", (s["id"], req.restaurant_name, amt, now_iso()))
    db.execute("INSERT INTO credit_txs (account_id, tx_type, amount_paise, due_date, lender_tx_id, note, created_at) VALUES (?,?,?,?,?,?,?)", (acc["id"], "draw", amt, due, tx_id, req.restaurant_name, now_iso()))
    db.commit()
    return {"used_inr": p2i(acc["used_paise"] + amt), "available_inr": p2i(avail - amt), "due_date": due, "lender_tx_id": tx_id}


@app.post("/api/v1/credit/repay")
def credit_repay(req: CreditRepayReq, s: sqlite3.Row = Depends(current_student), db: sqlite3.Connection = Depends(get_db)):
    acc = db.execute("SELECT * FROM credit_accounts WHERE student_id = ?", (s["id"],)).fetchone()
    if not acc or acc["used_paise"] <= 0:
        raise HTTPException(status_code=400, detail="No balance to repay.")
    pay = min(i2p(req.amount_inr), acc["used_paise"])
    day = req.repaid_day_of_month if req.repaid_day_of_month is not None else date.today().day
    on_time = DUE_DAY_START <= day <= DUE_DAY_END
    pts = award_points(db, s["id"], ON_TIME_POINTS, "On-time credit repayment") if on_time else 0
    tx_id = f"REPAY-{uuid.uuid4().hex[:8].upper()}"
    col = "on_time_repayments" if on_time else "late_repayments"
    db.execute(f"UPDATE credit_accounts SET used_paise = used_paise - ?, {col} = {col} + 1 WHERE id = ?", (pay, acc["id"]))
    db.execute("INSERT INTO credit_txs (account_id, tx_type, amount_paise, settled_on_time, lender_tx_id, created_at) VALUES (?,?,?,?,?,?)", (acc["id"], "repayment", pay, int(on_time), tx_id, now_iso()))
    db.commit()
    return {"repaid_inr": p2i(pay), "settled_on_time": on_time, "points_earned": pts, "remaining_used_inr": p2i(acc["used_paise"] - pay)}


# 2) Split Bite
@app.post("/api/v1/split-bite/groups", status_code=201)
def create_split(req: SplitCreateReq, s: sqlite3.Row = Depends(current_student), db: sqlite3.Connection = Depends(get_db)):
    code = "SB" + "".join(secrets.choice(string.ascii_uppercase + string.digits) for _ in range(5))
    gid = db.execute("INSERT INTO split_groups (join_code, title, host_student_id, vendor_id, shared_fee_paise) VALUES (?,?,?,?,?)", (code, req.title, s["id"], req.vendor_id, i2p(req.shared_fee_inr))).lastrowid
    db.execute("INSERT INTO split_members (group_id, student_id, private_cap_paise) VALUES (?,?,?)", (gid, s["id"], i2p(req.private_cap_inr)))
    db.commit()
    return split_summary(db, gid, s["id"])


@app.post("/api/v1/split-bite/groups/join")
def join_split(req: SplitJoinReq, s: sqlite3.Row = Depends(current_student), db: sqlite3.Connection = Depends(get_db)):
    g = db.execute("SELECT * FROM split_groups WHERE join_code = ?", (req.join_code.strip().upper(),)).fetchone()
    if not g:
        raise HTTPException(status_code=404, detail="Group not found.")
    db.execute("INSERT OR REPLACE INTO split_members (group_id, student_id, private_cap_paise) VALUES (?,?,?)", (g["id"], s["id"], i2p(req.private_cap_inr)))
    db.commit()
    return split_summary(db, g["id"], s["id"])


@app.post("/api/v1/split-bite/groups/{group_id}/items")
def add_split_item(group_id: int, req: SplitItemReq, s: sqlite3.Row = Depends(current_student), db: sqlite3.Connection = Depends(get_db)):
    m = db.execute("SELECT * FROM split_members WHERE group_id = ? AND student_id = ?", (group_id, s["id"])).fetchone()
    mi = db.execute("SELECT * FROM menu_items WHERE id = ?", (req.menu_item_id,)).fetchone()
    if not m or not mi:
        raise HTTPException(status_code=400, detail="Join group and choose a valid menu item.")
    db.execute("INSERT INTO split_items (member_id, menu_item_id, quantity, unit_price_paise) VALUES (?,?,?,?)", (m["id"], mi["id"], req.quantity, mi["price_paise"]))
    db.commit()
    return split_summary(db, group_id, s["id"])


@app.get("/api/v1/split-bite/groups/{group_id}/summary")
def get_split(group_id: int, s: sqlite3.Row = Depends(current_student), db: sqlite3.Connection = Depends(get_db)):
    return split_summary(db, group_id, s["id"])


# 3) Smart Bill
@app.post("/api/v1/smart-bill/optimize")
def smart_bill(req: SmartBillReq, db: sqlite3.Connection = Depends(get_db)):
    return run_smart_bill(db, req)


# 4) Class-Gap Pre-order
@app.get("/api/v1/preorders/slots")
def list_slots(db: sqlite3.Connection = Depends(get_db)):
    rows = db.execute(
        "SELECT ps.*, b.code AS block_code, b.pickup_point FROM preorder_slots ps JOIN blocks b ON b.id = ps.block_id"
    ).fetchall()
    return [dict(r) for r in rows]


@app.post("/api/v1/preorders", status_code=201)
def create_preorder(req: PreorderReq, s: sqlite3.Row = Depends(current_student), db: sqlite3.Connection = Depends(get_db)):
    slot = db.execute("SELECT * FROM preorder_slots WHERE id = ?", (req.slot_id,)).fetchone()
    if not slot:
        raise HTTPException(status_code=404, detail="Slot not found.")
    if slot["reserved_orders"] >= slot["max_orders"]:
        raise HTTPException(status_code=409, detail="Slot batch is full.")
    total = 0
    lines = []
    for sel in req.items:
        mi = db.execute("SELECT * FROM menu_items WHERE id = ? AND vendor_id = ?", (sel.menu_item_id, slot["vendor_id"])).fetchone()
        if not mi:
            raise HTTPException(status_code=400, detail="Item not offered by this canteen.")
        line_total = mi["price_paise"] * sel.quantity
        total += line_total
        lines.append({"name": mi["name"], "qty": sel.quantity, "line_total_inr": p2i(line_total)})
    pin = f"{secrets.randbelow(9000) + 1000}"
    db.execute("UPDATE preorder_slots SET reserved_orders = reserved_orders + 1 WHERE id = ?", (slot["id"],))
    pid = db.execute("INSERT INTO preorders (student_id, slot_id, items_json, total_paise, pickup_pin, created_at) VALUES (?,?,?,?,?,?)", (s["id"], slot["id"], json.dumps(lines), total, pin, now_iso())).lastrowid
    award_points(db, s["id"], PREORDER_POINTS, f"Pre-order {slot['batch_code']}")
    db.commit()
    return {"preorder_id": pid, "batch_code": slot["batch_code"], "pickup_pin": pin, "total_inr": p2i(total), "items": lines}


@app.get("/api/v1/preorders/batches/{batch_code}/manifest")
def batch_manifest(batch_code: str, db: sqlite3.Connection = Depends(get_db)):
    slot = db.execute("SELECT * FROM preorder_slots WHERE batch_code = ?", (batch_code,)).fetchone()
    if not slot:
        raise HTTPException(status_code=404, detail="Batch not found.")
    pos = db.execute("SELECT items_json FROM preorders WHERE slot_id = ?", (slot["id"],)).fetchall()
    agg: dict[str, int] = {}
    for po in pos:
        for line in json.loads(po["items_json"]):
            agg[line["name"]] = agg.get(line["name"], 0) + line["qty"]
    return {"batch_code": batch_code, "orders_count": len(pos), "aggregated_items": agg}


# 5) Campus Hub
@app.get("/api/v1/hub/menu")
def hub_menu(db: sqlite3.Connection = Depends(get_db)):
    rows = db.execute("SELECT mi.id, v.name AS vendor, mi.name, mi.category, mi.price_paise, mi.protein_tag, mi.value_score FROM menu_items mi JOIN vendors v ON v.id = mi.vendor_id").fetchall()
    return [{**dict(r), "price_inr": p2i(r["price_paise"])} for r in rows]


@app.get("/api/v1/hub/deals")
def hub_deals(db: sqlite3.Connection = Depends(get_db)):
    return [dict(r) for r in db.execute("SELECT * FROM deals").fetchall()]


@app.get("/api/v1/hub/shortlists")
def hub_shortlists(db: sqlite3.Connection = Depends(get_db)):
    return [dict(r) for r in db.execute("SELECT * FROM shortlists").fetchall()]


@app.post("/api/v1/hub/bulk-orders", status_code=201)
def hub_bulk(req: BulkOrderReq, s: sqlite3.Row = Depends(current_student), db: sqlite3.Connection = Depends(get_db)):
    subtotal = 0
    lines = []
    for sel in req.items:
        mi = db.execute("SELECT * FROM menu_items WHERE id = ? AND vendor_id = ?", (sel.menu_item_id, req.vendor_id)).fetchone()
        if not mi:
            raise HTTPException(status_code=400, detail="Item not from selected vendor.")
        lt = mi["price_paise"] * sel.quantity
        subtotal += lt
        lines.append({"name": mi["name"], "qty": sel.quantity, "line_total_inr": p2i(lt)})
    rate = 0.10 if req.headcount >= 30 else (0.05 if req.headcount >= 15 else 0.0)
    disc = int(round(subtotal * rate))
    oid = db.execute(
        "INSERT INTO bulk_orders (organizer_id, vendor_id, event_name, headcount, delivery_location, requested_at, items_json, subtotal_paise, discount_paise, total_paise) VALUES (?,?,?,?,?,?,?,?,?,?)",
        (s["id"], req.vendor_id, req.event_name, req.headcount, req.delivery_location, req.requested_at, json.dumps(lines), subtotal, disc, subtotal - disc),
    ).lastrowid
    db.commit()
    return {"bulk_order_id": oid, "subtotal_inr": p2i(subtotal), "bulk_discount_inr": p2i(disc), "total_inr": p2i(subtotal - disc), "status": "pending_vendor_confirmation"}


# Food MCP Bridge
@app.get("/api/v1/mcp/tools")
def mcp_tools():
    return {
        "tools": [
            {"name": "smart_bill_optimize", "description": "Cheaper or better-value swaps (no medical advice)."},
            {"name": "split_bite_summary", "description": "Privacy-safe Split Bite summary."},
            {"name": "month_end_credit_check", "description": "Check Month-End Credit eligibility."},
        ]
    }


@app.post("/api/v1/mcp/invoke")
def mcp_invoke(req: MCPInvokeReq, s: sqlite3.Row = Depends(current_student), db: sqlite3.Connection = Depends(get_db)):
    if req.tool_name == "smart_bill_optimize":
        return {"tool": req.tool_name, "result": run_smart_bill(db, SmartBillReq(**req.arguments))}
    if req.tool_name == "split_bite_summary":
        return {"tool": req.tool_name, "result": split_summary(db, int(req.arguments["group_id"]), s["id"])}
    if req.tool_name == "month_end_credit_check":
        return {"tool": req.tool_name, "result": check_credit_eligibility(db, s)}
    raise HTTPException(status_code=404, detail=f"Unknown MCP tool: {req.tool_name}")