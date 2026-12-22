"""SQLite database setup, tables, and sample VIT Bhopal seed data."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import secrets
import sqlite3
from datetime import date, datetime, timedelta, timezone

DB_PATH = os.getenv("DB_PATH", "campus_copilot.db")


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    dk = hashlib.scrypt(password.encode(), salt=salt, n=16384, r=8, p=1)
    return f"{base64.b64encode(salt).decode()}${base64.b64encode(dk).decode()}"


def get_db():
    """Yield a SQLite connection per request."""
    conn = sqlite3.connect(DB_PATH, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    try:
        yield conn
    finally:
        conn.close()


def init_and_seed_db() -> None:
    """Create tables and insert demo VIT Bhopal data (runs once)."""
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS students (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            email TEXT UNIQUE NOT NULL,
            password_hash TEXT NOT NULL,
            campus TEXT DEFAULT 'VIT Bhopal',
            date_of_birth TEXT NOT NULL,
            monthly_budget_paise INTEGER DEFAULT 300000,
            food_preferences_json TEXT DEFAULT '[]',
            points_balance INTEGER DEFAULT 0,
            created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS consents (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            student_id INTEGER NOT NULL,
            purpose TEXT NOT NULL,
            granted INTEGER NOT NULL,
            policy_version TEXT DEFAULT 'pilot-v1',
            recorded_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS orders (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            student_id INTEGER NOT NULL,
            restaurant_name TEXT NOT NULL,
            total_paise INTEGER NOT NULL,
            source TEXT DEFAULT 'regular',
            ordered_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS credit_accounts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            student_id INTEGER UNIQUE NOT NULL,
            status TEXT DEFAULT 'not_enrolled',
            approved_limit_paise INTEGER DEFAULT 0,
            used_paise INTEGER DEFAULT 0,
            lender_partner TEXT DEFAULT 'PilotMockNBFC',
            lender_ref TEXT,
            terms_version TEXT,
            terms_accepted_at TEXT,
            on_time_repayments INTEGER DEFAULT 0,
            late_repayments INTEGER DEFAULT 0,
            pending_review INTEGER DEFAULT 0
        );
        CREATE TABLE IF NOT EXISTS credit_txs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            account_id INTEGER NOT NULL,
            tx_type TEXT NOT NULL,
            amount_paise INTEGER NOT NULL,
            due_date TEXT,
            settled_on_time INTEGER,
            lender_tx_id TEXT NOT NULL,
            note TEXT DEFAULT '',
            created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS points_ledger (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            student_id INTEGER NOT NULL,
            points INTEGER NOT NULL,
            reason TEXT NOT NULL,
            created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS vendors (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT UNIQUE NOT NULL,
            campus TEXT DEFAULT 'VIT Bhopal',
            is_canteen INTEGER DEFAULT 0,
            cuisine TEXT NOT NULL,
            avg_rating REAL DEFAULT 4.2
        );
        CREATE TABLE IF NOT EXISTS menu_items (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            vendor_id INTEGER NOT NULL,
            name TEXT NOT NULL,
            category TEXT NOT NULL,
            price_paise INTEGER NOT NULL,
            is_veg INTEGER DEFAULT 1,
            protein_tag TEXT DEFAULT 'standard',
            value_score INTEGER DEFAULT 75
        );
        CREATE TABLE IF NOT EXISTS split_groups (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            join_code TEXT UNIQUE NOT NULL,
            title TEXT NOT NULL,
            host_student_id INTEGER NOT NULL,
            vendor_id INTEGER NOT NULL,
            shared_fee_paise INTEGER DEFAULT 3000,
            status TEXT DEFAULT 'open'
        );
        CREATE TABLE IF NOT EXISTS split_members (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            group_id INTEGER NOT NULL,
            student_id INTEGER NOT NULL,
            private_cap_paise INTEGER NOT NULL,
            UNIQUE(group_id, student_id)
        );
        CREATE TABLE IF NOT EXISTS split_items (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            member_id INTEGER NOT NULL,
            menu_item_id INTEGER NOT NULL,
            quantity INTEGER NOT NULL,
            unit_price_paise INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS blocks (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            code TEXT UNIQUE NOT NULL,
            name TEXT NOT NULL,
            pickup_point TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS preorder_slots (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            vendor_id INTEGER NOT NULL,
            block_id INTEGER NOT NULL,
            slot_date TEXT NOT NULL,
            start_time TEXT NOT NULL,
            end_time TEXT NOT NULL,
            max_orders INTEGER DEFAULT 25,
            reserved_orders INTEGER DEFAULT 0,
            batch_code TEXT UNIQUE NOT NULL
        );
        CREATE TABLE IF NOT EXISTS preorders (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            student_id INTEGER NOT NULL,
            slot_id INTEGER NOT NULL,
            items_json TEXT NOT NULL,
            total_paise INTEGER NOT NULL,
            status TEXT DEFAULT 'batched',
            pickup_pin TEXT NOT NULL,
            created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS deals (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            vendor_id INTEGER NOT NULL,
            title TEXT NOT NULL,
            promo_code TEXT UNIQUE NOT NULL,
            discount_percent INTEGER NOT NULL,
            max_discount_paise INTEGER NOT NULL,
            min_order_paise INTEGER DEFAULT 0
        );
        CREATE TABLE IF NOT EXISTS shortlists (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            title TEXT NOT NULL,
            description TEXT NOT NULL,
            item_ids_json TEXT NOT NULL,
            max_price_paise INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS bulk_orders (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            organizer_id INTEGER NOT NULL,
            vendor_id INTEGER NOT NULL,
            event_name TEXT NOT NULL,
            headcount INTEGER NOT NULL,
            delivery_location TEXT NOT NULL,
            requested_at TEXT NOT NULL,
            items_json TEXT NOT NULL,
            subtotal_paise INTEGER NOT NULL,
            discount_paise INTEGER NOT NULL,
            total_paise INTEGER NOT NULL,
            status TEXT DEFAULT 'pending_vendor_confirmation'
        );
        """
    )

    if conn.execute("SELECT COUNT(*) FROM vendors").fetchone()[0] == 0:
        cur = conn.cursor()
        c_id = cur.execute(
            "INSERT INTO vendors (name, is_canteen, cuisine, avg_rating) VALUES (?, 1, ?, 4.3)",
            ("AB1 Block Canteen", "Fast Food & South Indian"),
        ).lastrowid
        b_id = cur.execute(
            "INSERT INTO vendors (name, is_canteen, cuisine, avg_rating) VALUES (?, 0, ?, 4.5)",
            ("Campus Bowl Co.", "Rice Bowls & Rolls"),
        ).lastrowid
        menu = [
            (c_id, "Classic Masala Dosa", "meal", 7000, 1, "standard", 82),
            (c_id, "Paneer Bhurji Roll", "roll", 9500, 1, "high", 86),
            (c_id, "Cold Coffee", "beverage", 5000, 1, "standard", 74),
            (b_id, "Deluxe Paneer Bowl", "meal", 19900, 1, "high", 78),
            (b_id, "Rajma Chawal Smart Bowl", "meal", 11900, 1, "high", 91),
            (b_id, "Budget Soya Protein Roll", "roll", 8900, 1, "high", 88),
        ]
        cur.executemany(
            "INSERT INTO menu_items (vendor_id, name, category, price_paise, is_veg, protein_tag, value_score) VALUES (?,?,?,?,?,?,?)",
            menu,
        )
        ab1 = cur.execute(
            "INSERT INTO blocks (code, name, pickup_point) VALUES ('AB1','Academic Block 1','Ground Floor East Gate')"
        ).lastrowid
        today = date.today().isoformat()
        cur.execute(
            "INSERT INTO preorder_slots (vendor_id, block_id, slot_date, start_time, end_time, max_orders, batch_code) VALUES (?,?,?,?,?,?,?)",
            (c_id, ab1, today, "10:50", "11:05", 25, f"AB1-{today.replace('-', '')}-1050"),
        )
        cur.execute(
            "INSERT INTO deals (vendor_id, title, promo_code, discount_percent, max_discount_paise, min_order_paise) VALUES (?,?,?,?,?,?)",
            (c_id, "Exam Week ₹30 Off Combo", "CAMPUS30", 20, 3000, 10000),
        )
        cur.execute(
            "INSERT INTO shortlists (title, description, item_ids_json, max_price_paise) VALUES (?,?,?,?)",
            ("Under ₹120 Picks", "Filling campus meals under ₹120.", json.dumps([1, 2, 5, 6]), 12000),
        )
        # Demo student: ₹4,500 spend in last 30 days → eligible for ₹450 credit
        demo_id = cur.execute(
            "INSERT INTO students (name, email, password_hash, date_of_birth, monthly_budget_paise, food_preferences_json, created_at) VALUES (?,?,?,?,?,?,?)",
            ("Aarav Sharma", "aarav@vitbhopal.ac.in", hash_password("campus1234"), "2004-05-14", 450000, '["veg","budget"]', now_iso()),
        ).lastrowid
        cur.execute(
            "INSERT INTO consents (student_id, purpose, granted, recorded_at) VALUES (?, 'spend_analysis', 1, ?)",
            (demo_id, now_iso()),
        )
        now = datetime.now(timezone.utc)
        for i, amt in enumerate([450, 550, 700, 800, 900, 600, 500]):
            cur.execute(
                "INSERT INTO orders (student_id, restaurant_name, total_paise, source, ordered_at) VALUES (?,?,?, 'regular', ?)",
                (demo_id, "Campus Bowl Co.", amt * 100, (now - timedelta(days=i * 3 + 1)).isoformat()),
            )
    conn.commit()
    conn.close()