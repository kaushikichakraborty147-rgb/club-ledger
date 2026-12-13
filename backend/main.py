"""Local ClubLedger API. Use fictional receipts and identities for the demo."""
import base64
import binascii
import hashlib
import os
import sqlite3
from contextlib import closing, contextmanager
from pathlib import Path
from uuid import uuid4

from fastapi import FastAPI, HTTPException, Response
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field
from typing import Literal

app = FastAPI(title="ClubLedger local demo")
app.add_middleware(CORSMiddleware, allow_origins=["http://localhost:5173", "http://127.0.0.1:5173"],
                   allow_methods=["GET", "POST"], allow_headers=["Content-Type"])
DB = os.getenv("CLUBLEDGER_DB", str(Path(__file__).with_name("clubledger.db")))


@contextmanager
def database():
    with closing(sqlite3.connect(DB, timeout=10)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        with conn:
            yield conn


def init_db():
    with database() as db:
        db.executescript("""
            CREATE TABLE IF NOT EXISTS events(id TEXT PRIMARY KEY, name TEXT, budget INTEGER);
            CREATE TABLE IF NOT EXISTS claims(id TEXT PRIMARY KEY, event_id TEXT REFERENCES events(id),
                member TEXT, purpose TEXT, amount INTEGER, status TEXT, digest TEXT UNIQUE, receipt BLOB);
            CREATE TABLE IF NOT EXISTS history(id INTEGER PRIMARY KEY, claim_id TEXT REFERENCES claims(id),
                action TEXT, actor TEXT, comment TEXT, created_at TEXT DEFAULT CURRENT_TIMESTAMP);
        """)


init_db()


class Event(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    budget_paise: int = Field(gt=0, le=10**12)


class Claim(BaseModel):
    member: str = Field(min_length=1, max_length=80)
    purpose: str = Field(min_length=1, max_length=250)
    amount_paise: int = Field(gt=0, le=10**12)
    receipt_base64: str = Field(min_length=4, max_length=1_400_000)


class Decision(BaseModel):
    status: Literal["APPROVED", "REJECTED"]
    reviewer: str = Field(min_length=1, max_length=80)
    comment: str = Field(default="", max_length=250)


def budget(db, event_id):
    row = db.execute("""SELECT e.id,e.name,e.budget budget_paise,
        COALESCE(SUM(CASE WHEN c.status='APPROVED' THEN c.amount ELSE 0 END),0) approved_paise
        FROM events e LEFT JOIN claims c ON e.id=c.event_id WHERE e.id=? GROUP BY e.id""",
        (event_id,)).fetchone()
    if row is None:
        raise HTTPException(404, "Event not found")
    return dict(row, remaining_paise=row["budget_paise"] - row["approved_paise"])


@app.get("/health")
def health():
    return {"status": "healthy"}


@app.post("/events", status_code=201)
def create_event(event: Event):
    event_id = uuid4().hex
    with database() as db:
        db.execute("INSERT INTO events VALUES(?,?,?)", (event_id, event.name, event.budget_paise))
        return budget(db, event_id)


@app.get("/events")
def events():
    with database() as db:
        return [budget(db, row["id"]) for row in db.execute("SELECT id FROM events ORDER BY rowid DESC")]


@app.post("/events/{event_id}/claims", status_code=201)
def submit(event_id: str, claim: Claim):
    try:
        receipt = base64.b64decode(claim.receipt_base64, validate=True)
    except (ValueError, binascii.Error):
        raise HTTPException(422, "Invalid receipt encoding")
    claim_id = uuid4().hex
    with database() as db:
        budget(db, event_id)
        try:
            db.execute("INSERT INTO claims VALUES(?,?,?,?,?,'PENDING',?,?)",
                       (claim_id,event_id,claim.member,claim.purpose,claim.amount_paise,
                        hashlib.sha256(receipt).hexdigest(),receipt))
        except sqlite3.IntegrityError:
            raise HTTPException(409, "This exact receipt was already submitted")
        db.execute("INSERT INTO history(claim_id,action,actor,comment) VALUES(?,'SUBMITTED',?,'')",
                   (claim_id,claim.member))
    return {"id": claim_id, "status": "PENDING"}


@app.get("/events/{event_id}/claims")
def claims(event_id: str):
    with database() as db:
        budget(db,event_id)
        return [dict(r) for r in db.execute("SELECT id,member,purpose,amount amount_paise,status FROM claims WHERE event_id=? ORDER BY rowid DESC",(event_id,))]


@app.post("/claims/{claim_id}/decision")
def decide(claim_id: str, decision: Decision):
    with database() as db:
        db.execute("BEGIN IMMEDIATE")
        claim = db.execute("SELECT event_id,amount,status FROM claims WHERE id=?", (claim_id,)).fetchone()
        if claim is None:
            raise HTTPException(404, "Claim not found")
        if claim["status"] != "PENDING":
            raise HTTPException(409, "Claim already reviewed")
        event_id = claim["event_id"]
        if decision.status == "APPROVED" and claim["amount"] > budget(db,event_id)["remaining_paise"]:
            raise HTTPException(409, "Insufficient event budget")
        db.execute("UPDATE claims SET status=? WHERE id=?", (decision.status,claim_id))
        db.execute("INSERT INTO history(claim_id,action,actor,comment) VALUES(?,?,?,?)",
                   (claim_id,decision.status,decision.reviewer,decision.comment))
        return {"id":claim_id,"status":decision.status,"event":budget(db,event_id)}


@app.get("/claims/{claim_id}/timeline")
def timeline(claim_id: str):
    with database() as db:
        rows = list(db.execute("SELECT action,actor,comment,created_at FROM history WHERE claim_id=? ORDER BY id",(claim_id,)))
        if not rows:
            raise HTTPException(404,"Claim not found")
        return [dict(r) for r in rows]


@app.get("/claims/{claim_id}/receipt")
def download_receipt(claim_id: str):
    with database() as db:
        row = db.execute("SELECT receipt FROM claims WHERE id=?", (claim_id,)).fetchone()
        if row is None:
            raise HTTPException(404,"Claim not found")
        return Response(row["receipt"], media_type="application/octet-stream",
                        headers={"Content-Disposition": "attachment; filename=receipt.bin"})
