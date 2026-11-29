import os
import math
import secrets
import json
import base64
import binascii
from datetime import datetime, timedelta, timezone
from typing import Annotated

import jwt
import psycopg
from argon2 import PasswordHasher
from argon2.exceptions import VerifyMismatchError
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from fastapi import Depends, FastAPI, Header, HTTPException, Query, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, EmailStr, Field
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool
from server.extended_casino import initialize_extended_games, register_extended_routes

DATABASE_URL = os.environ["DATABASE_URL"]
JWT_SECRET = os.environ["JWT_SECRET"]
JWT_ALGORITHM = "HS256"
TOKEN_TTL_HOURS = int(os.getenv("TOKEN_TTL_HOURS", "168"))
REGISTRATION_BONUS_KOPECKS = int(os.getenv("REGISTRATION_BONUS_KOPECKS", "500000"))
# Maximum exact integer amount supported by JavaScript Number, stored in kopecks.
MAX_AMOUNT_KOPECKS = 9_000_000_000_000_000
ADMIN_ACCOUNT_IDS = {value.strip() for value in os.getenv("ADMIN_ACCOUNT_IDS", "").split(",") if value.strip()}

app = FastAPI(title="NEON WALLET API", version="1.1.0")
app.add_middleware(
    CORSMiddleware,
    allow_origins=os.getenv("CORS_ORIGINS", "*").split(","),
    allow_credentials=False,
    allow_methods=["GET", "POST"],
    allow_headers=["Authorization", "Content-Type", "Idempotency-Key"],
)

pool = ConnectionPool(DATABASE_URL, min_size=1, max_size=8, kwargs={"row_factory": dict_row})
password_hasher = PasswordHasher()


def initialize_database() -> None:
    with pool.connection() as conn:
        conn.execute("""
        CREATE TABLE IF NOT EXISTS users (
            id BIGSERIAL PRIMARY KEY,
            account_id VARCHAR(12) UNIQUE NOT NULL,
            username VARCHAR(32) UNIQUE NOT NULL,
            email VARCHAR(254) UNIQUE NOT NULL,
            password_hash TEXT NOT NULL,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            banned_at TIMESTAMPTZ,
            ban_reason VARCHAR(240),
            banned_by BIGINT REFERENCES users(id)
        );
        ALTER TABLE users ADD COLUMN IF NOT EXISTS banned_at TIMESTAMPTZ;
        ALTER TABLE users ADD COLUMN IF NOT EXISTS ban_reason VARCHAR(240);
        ALTER TABLE users ADD COLUMN IF NOT EXISTS banned_by BIGINT REFERENCES users(id);
        CREATE TABLE IF NOT EXISTS admin_audit_logs (
            id BIGSERIAL PRIMARY KEY,
            admin_user_id BIGINT NOT NULL REFERENCES users(id),
            target_user_id BIGINT REFERENCES users(id),
            action VARCHAR(40) NOT NULL,
            details JSONB NOT NULL DEFAULT '{}'::jsonb,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        );
        CREATE INDEX IF NOT EXISTS admin_audit_created_idx ON admin_audit_logs(created_at DESC);
        CREATE TABLE IF NOT EXISTS wallets (
            user_id BIGINT PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
            balance_kopecks BIGINT NOT NULL DEFAULT 0 CHECK (balance_kopecks >= 0),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        );
        CREATE TABLE IF NOT EXISTS transactions (
            id UUID PRIMARY KEY,
            idempotency_key VARCHAR(100) UNIQUE NOT NULL,
            sender_user_id BIGINT REFERENCES users(id),
            recipient_user_id BIGINT REFERENCES users(id),
            amount_kopecks BIGINT NOT NULL CHECK (amount_kopecks > 0),
            kind VARCHAR(24) NOT NULL,
            description VARCHAR(140) NOT NULL,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        );
        CREATE INDEX IF NOT EXISTS transactions_sender_created_idx
            ON transactions(sender_user_id, created_at DESC);
        CREATE INDEX IF NOT EXISTS transactions_recipient_created_idx
            ON transactions(recipient_user_id, created_at DESC);
        ALTER TABLE transactions ADD COLUMN IF NOT EXISTS admin_user_id BIGINT REFERENCES users(id);
        CREATE TABLE IF NOT EXISTS wallet_settings (
            user_id BIGINT PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
            card_frozen BOOLEAN NOT NULL DEFAULT FALSE,
            card_limit_kopecks BIGINT NOT NULL DEFAULT 5000000 CHECK (card_limit_kopecks >= 0),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        );
        CREATE TABLE IF NOT EXISTS casino_wallets (
            user_id BIGINT PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
            balance_kopecks BIGINT NOT NULL DEFAULT 0 CHECK (balance_kopecks >= 0),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        );
        CREATE TABLE IF NOT EXISTS casino_daily_claims (
            id BIGSERIAL PRIMARY KEY,
            user_id BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            claim_date DATE NOT NULL,
            streak SMALLINT NOT NULL CHECK (streak BETWEEN 1 AND 7),
            reward_kopecks BIGINT NOT NULL CHECK (reward_kopecks > 0),
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            UNIQUE(user_id, claim_date)
        );
        CREATE INDEX IF NOT EXISTS casino_daily_claims_user_date_idx
            ON casino_daily_claims(user_id, claim_date DESC);
        CREATE TABLE IF NOT EXISTS casino_deposit_requests (
            id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
            user_id BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            amount_kopecks BIGINT NOT NULL CHECK (amount_kopecks > 0),
            approval_nonce VARCHAR(128) NOT NULL,
            status VARCHAR(16) NOT NULL DEFAULT 'pending'
                CHECK (status IN ('pending', 'approved', 'rejected', 'expired')),
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            expires_at TIMESTAMPTZ NOT NULL DEFAULT (NOW() + INTERVAL '15 minutes'),
            processed_at TIMESTAMPTZ,
            transaction_id UUID
        );
        CREATE TABLE IF NOT EXISTS wallet_devices (
            user_id BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            device_id VARCHAR(64) NOT NULL,
            public_key_der BYTEA NOT NULL,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            last_seen_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            PRIMARY KEY (user_id, device_id)
        );
        CREATE TABLE IF NOT EXISTS casino_crash_rounds (
            id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
            user_id BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            bet_kopecks BIGINT NOT NULL CHECK (bet_kopecks > 0),
            crash_multiplier NUMERIC(10,2) NOT NULL CHECK (crash_multiplier >= 1.00),
            status VARCHAR(16) NOT NULL DEFAULT 'active'
                CHECK (status IN ('active', 'crashed', 'cashed_out')),
            started_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            finished_at TIMESTAMPTZ,
            cashout_multiplier NUMERIC(10,2),
            payout_kopecks BIGINT NOT NULL DEFAULT 0 CHECK (payout_kopecks >= 0)
        );
        CREATE INDEX IF NOT EXISTS casino_crash_user_history_idx
            ON casino_crash_rounds(user_id, started_at DESC);
        CREATE TABLE IF NOT EXISTS casino_mines_rounds (
            id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
            user_id BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            bet_kopecks BIGINT NOT NULL CHECK (bet_kopecks > 0),
            mine_count SMALLINT NOT NULL CHECK (mine_count BETWEEN 1 AND 24),
            mine_cells SMALLINT[] NOT NULL,
            opened_cells SMALLINT[] NOT NULL DEFAULT '{}',
            status VARCHAR(16) NOT NULL DEFAULT 'active'
                CHECK (status IN ('active', 'lost', 'cashed_out', 'won')),
            payout_kopecks BIGINT NOT NULL DEFAULT 0 CHECK (payout_kopecks >= 0),
            started_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            finished_at TIMESTAMPTZ
        );
        CREATE INDEX IF NOT EXISTS casino_mines_user_history_idx
            ON casino_mines_rounds(user_id, started_at DESC);
        CREATE UNIQUE INDEX IF NOT EXISTS casino_mines_one_active_per_user_idx
            ON casino_mines_rounds(user_id) WHERE status = 'active';
        CREATE TABLE IF NOT EXISTS casino_ladder_rounds (
            id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
            user_id BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            bet_kopecks BIGINT NOT NULL CHECK (bet_kopecks > 0),
            safe_sides SMALLINT[] NOT NULL,
            reached_steps SMALLINT NOT NULL DEFAULT 0 CHECK (reached_steps BETWEEN 0 AND 8),
            status VARCHAR(16) NOT NULL DEFAULT 'active'
                CHECK (status IN ('active', 'lost', 'cashed_out', 'won')),
            payout_kopecks BIGINT NOT NULL DEFAULT 0 CHECK (payout_kopecks >= 0),
            started_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            finished_at TIMESTAMPTZ
        );
        CREATE INDEX IF NOT EXISTS casino_ladder_user_history_idx
            ON casino_ladder_rounds(user_id, started_at DESC);
        CREATE UNIQUE INDEX IF NOT EXISTS casino_ladder_one_active_per_user_idx
            ON casino_ladder_rounds(user_id) WHERE status = 'active';
        CREATE TABLE IF NOT EXISTS casino_blackjack_rounds (
            id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
            user_id BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            bet_kopecks BIGINT NOT NULL CHECK (bet_kopecks > 0),
            deck JSONB NOT NULL,
            deck_index SMALLINT NOT NULL DEFAULT 0,
            player_cards JSONB NOT NULL,
            dealer_cards JSONB NOT NULL,
            doubled BOOLEAN NOT NULL DEFAULT FALSE,
            status VARCHAR(16) NOT NULL DEFAULT 'active'
                CHECK (status IN ('active', 'won', 'lost', 'push', 'blackjack')),
            payout_kopecks BIGINT NOT NULL DEFAULT 0 CHECK (payout_kopecks >= 0),
            started_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            finished_at TIMESTAMPTZ
        );
        CREATE INDEX IF NOT EXISTS casino_blackjack_user_history_idx
            ON casino_blackjack_rounds(user_id, started_at DESC);
        CREATE UNIQUE INDEX IF NOT EXISTS casino_blackjack_one_active_per_user_idx
            ON casino_blackjack_rounds(user_id) WHERE status = 'active';
        CREATE TABLE IF NOT EXISTS casino_plinko_rounds (
            id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
            user_id BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            request_key VARCHAR(64) NOT NULL,
            bet_kopecks BIGINT NOT NULL CHECK (bet_kopecks > 0),
            path SMALLINT[] NOT NULL CHECK (array_length(path, 1) = 12),
            bucket SMALLINT NOT NULL CHECK (bucket BETWEEN 0 AND 12),
            multiplier NUMERIC(6,2) NOT NULL CHECK (multiplier > 0),
            payout_kopecks BIGINT NOT NULL DEFAULT 0 CHECK (payout_kopecks >= 0),
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        );
        CREATE UNIQUE INDEX IF NOT EXISTS casino_plinko_request_key_idx
            ON casino_plinko_rounds(user_id, request_key);
        CREATE INDEX IF NOT EXISTS casino_plinko_user_history_idx
            ON casino_plinko_rounds(user_id, created_at DESC);
        CREATE TABLE IF NOT EXISTS casino_instant_rounds (
            id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
            user_id BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            request_key VARCHAR(64) NOT NULL,
            game VARCHAR(16) NOT NULL CHECK (game IN ('dice','hilo','baccarat','tower')),
            choice VARCHAR(16) NOT NULL,
            bet_kopecks BIGINT NOT NULL CHECK (bet_kopecks > 0 AND bet_kopecks <= 9000000000000000),
            result JSONB NOT NULL,
            won BOOLEAN NOT NULL,
            multiplier NUMERIC(12,4) NOT NULL CHECK (multiplier >= 0),
            payout_kopecks BIGINT NOT NULL DEFAULT 0 CHECK (payout_kopecks >= 0),
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            UNIQUE(user_id, request_key)
        );
        ALTER TABLE casino_instant_rounds
            DROP CONSTRAINT IF EXISTS casino_instant_rounds_bet_kopecks_check;
        ALTER TABLE casino_instant_rounds
            ADD CONSTRAINT casino_instant_rounds_bet_kopecks_check
            CHECK (bet_kopecks > 0 AND bet_kopecks <= 9000000000000000);
        CREATE INDEX IF NOT EXISTS casino_instant_user_history_idx
            ON casino_instant_rounds(user_id, created_at DESC);
        CREATE TABLE IF NOT EXISTS casino_roulette_rounds (
            id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
            user_id BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            bets JSONB NOT NULL,
            request_key VARCHAR(64) NOT NULL,
            winning_number SMALLINT NOT NULL CHECK (winning_number BETWEEN 0 AND 36),
            total_bet_kopecks BIGINT NOT NULL CHECK (total_bet_kopecks > 0),
            payout_kopecks BIGINT NOT NULL DEFAULT 0 CHECK (payout_kopecks >= 0),
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        );
        ALTER TABLE casino_roulette_rounds
            ADD COLUMN IF NOT EXISTS request_key VARCHAR(64);
        UPDATE casino_roulette_rounds SET request_key = gen_random_uuid()::text
            WHERE request_key IS NULL;
        ALTER TABLE casino_roulette_rounds ALTER COLUMN request_key SET NOT NULL;
        CREATE UNIQUE INDEX IF NOT EXISTS casino_roulette_request_key_idx
            ON casino_roulette_rounds(user_id, request_key);
        CREATE INDEX IF NOT EXISTS casino_roulette_user_history_idx
            ON casino_roulette_rounds(user_id, created_at DESC);
        CREATE UNIQUE INDEX IF NOT EXISTS casino_crash_one_active_per_user_idx
            ON casino_crash_rounds(user_id) WHERE status = 'active';
        ALTER TABLE casino_deposit_requests
            ADD COLUMN IF NOT EXISTS approval_nonce VARCHAR(128);
        UPDATE casino_deposit_requests SET approval_nonce = gen_random_uuid()::text
            WHERE approval_nonce IS NULL;
        ALTER TABLE casino_deposit_requests
            ALTER COLUMN approval_nonce SET NOT NULL;
        CREATE INDEX IF NOT EXISTS casino_deposit_user_status_idx
            ON casino_deposit_requests(user_id, status, created_at DESC);
        """)
        conn.commit()


@app.on_event("startup")
def startup() -> None:
    initialize_database()
    initialize_extended_games(pool)


@app.on_event("shutdown")
def shutdown() -> None:
    pool.close()


class RegisterRequest(BaseModel):
    username: str = Field(min_length=3, max_length=32, pattern=r"^[a-zA-Z0-9_]+$")
    email: EmailStr
    password: str = Field(min_length=10, max_length=128)


class LoginRequest(BaseModel):
    email: EmailStr
    password: str = Field(min_length=1, max_length=128)


class TransferRequest(BaseModel):
    recipient_account_id: str = Field(min_length=6, max_length=12, pattern=r"^[0-9]+$")
    amount_kopecks: int = Field(gt=0, le=MAX_AMOUNT_KOPECKS)
    description: str = Field(default="Перевод", min_length=1, max_length=140)




class AdminWalletAdjustRequest(BaseModel):
    account_id: str = Field(min_length=6, max_length=12, pattern=r"^[0-9]+$")
    amount_kopecks: int = Field(ne=0, ge=-MAX_AMOUNT_KOPECKS, le=MAX_AMOUNT_KOPECKS)
    description: str = Field(min_length=1, max_length=140)
    request_key: str = Field(min_length=16, max_length=64, pattern=r"^[a-zA-Z0-9_-]+$")

class AdminCreditRequest(BaseModel):
    account_id: str = Field(min_length=6, max_length=12, pattern=r"^[0-9]+$")
    amount_kopecks: int = Field(gt=0, le=MAX_AMOUNT_KOPECKS)
    description: str = Field(default="Административное пополнение", min_length=1, max_length=140)
    request_key: str = Field(min_length=16, max_length=64, pattern=r"^[a-zA-Z0-9_-]+$")


def issue_token(user_id: int) -> str:
    now = datetime.now(timezone.utc)
    return jwt.encode(
        {"sub": str(user_id), "iat": now, "exp": now + timedelta(hours=TOKEN_TTL_HOURS)},
        JWT_SECRET,
        algorithm=JWT_ALGORITHM,
    )


def current_user(authorization: Annotated[str | None, Header()] = None) -> dict:
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Требуется авторизация")
    try:
        payload = jwt.decode(authorization[7:], JWT_SECRET, algorithms=[JWT_ALGORITHM])
        user_id = int(payload["sub"])
    except (jwt.PyJWTError, KeyError, ValueError):
        raise HTTPException(status_code=401, detail="Сессия недействительна или истекла")
    with pool.connection() as conn:
        user = conn.execute(
            "SELECT id, account_id, username, email, created_at, banned_at, ban_reason FROM users WHERE id = %s",
            (user_id,),
        ).fetchone()
    if not user:
        raise HTTPException(status_code=401, detail="Пользователь не найден")
    if user.get("banned_at") is not None:
        raise HTTPException(status_code=403, detail="Аккаунт заблокирован. Обратись в поддержку.")
    return user


User = Annotated[dict, Depends(current_user)]
register_extended_routes(app, pool, current_user)


def require_admin(user: User) -> dict:
    if not ADMIN_ACCOUNT_IDS or user["account_id"] not in ADMIN_ACCOUNT_IDS:
        raise HTTPException(status_code=403, detail="Нет доступа администратора")
    return user


AdminUser = Annotated[dict, Depends(require_admin)]


def public_user(user: dict) -> dict:
    return {
        "account_id": user["account_id"],
        "username": user["username"],
        "email": user["email"],
        "created_at": user["created_at"].isoformat(),
    }


@app.get("/v1/users")
def wallet_users(
    user: User,
    q: str = Query("", max_length=32),
    limit: int = Query(100, ge=1, le=100),
    offset: int = Query(0, ge=0, le=1000000),
):
    """Return a minimal public directory for authenticated NEON wallet users."""
    search = q.strip()
    pattern = f"%{search}%"
    with pool.connection() as conn:
        rows = conn.execute(
            """SELECT account_id, username
               FROM users
               WHERE id <> %s
                 AND banned_at IS NULL
                 AND (%s = '' OR username ILIKE %s OR account_id ILIKE %s)
               ORDER BY username ASC, account_id ASC
               LIMIT %s OFFSET %s""",
            (user["id"], search, pattern, pattern, limit + 1, offset),
        ).fetchall()
    has_more = len(rows) > limit
    return {
        "items": [
            {"account_id": row["account_id"], "username": row["username"]}
            for row in rows[:limit]
        ],
        "has_more": has_more,
        "next_offset": offset + limit if has_more else None,
    }


@app.get("/admin", response_class=HTMLResponse)
def admin_panel():
    return HTMLResponse(r"""
<!doctype html>
<html lang="ru">
<head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<meta name="theme-color" content="#09090f"><title>NEON CONTROL</title>
<style>
:root{color-scheme:dark;--bg:#09090f;--surface:#12121b;--surface2:#191925;--line:#29283a;--text:#f7f6ff;--muted:#9291a6;--purple:#9b83ff;--purple2:#694de0;--green:#51d6a0;--red:#ff718b}
*{box-sizing:border-box}body{margin:0;min-height:100vh;background:radial-gradient(ellipse at 50% -18%,#332454 0,transparent 45%),var(--bg);color:var(--text);font:14px Inter,ui-sans-serif,system-ui,-apple-system,sans-serif;padding:26px 18px 112px}
main{width:min(1120px,100%);margin:0 auto}.topbar{display:flex;align-items:center;justify-content:space-between;gap:14px;margin-bottom:26px}.brand{font-size:12px;letter-spacing:3px;font-weight:950;color:#fff}.brand span{color:var(--purple)}.live{font-size:11px;color:#a6a4b7;display:flex;align-items:center;gap:7px}.live:before{content:"";width:7px;height:7px;border-radius:50%;background:var(--green);box-shadow:0 0 12px #51d6a0}
h1{font-size:clamp(27px,4vw,36px);letter-spacing:-1.3px;margin:0 0 6px}h2{font-size:16px;margin:0}.sub{color:var(--muted);margin:0 0 23px}.muted{color:var(--muted);font-size:12px}
.panel{background:linear-gradient(145deg,#171722,#111119);border:1px solid var(--line);border-radius:22px;padding:20px;margin:14px 0;box-shadow:0 16px 45px #0003}.panelHead{display:flex;justify-content:space-between;align-items:center;gap:12px;margin-bottom:15px}
.grid{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:11px}.stat{background:linear-gradient(145deg,#201e2b,#171620);border:1px solid #302d40;border-radius:17px;padding:15px;min-height:92px}.stat small{color:#aaa7bb;font-size:11px}.stat strong{display:block;font-size:clamp(19px,3vw,25px);margin-top:11px;overflow-wrap:anywhere;letter-spacing:-.5px}
.field{display:grid;gap:7px;margin:12px 0}.field label{font-size:11px;color:#aaa7bb;font-weight:750}.field input,.field select{height:47px;border-radius:13px;border:1px solid #363448;background:#0d0d15;color:#fff;padding:0 13px;font-size:14px;width:100%;outline:none}.field input:focus,.field select:focus{border-color:var(--purple);box-shadow:0 0 0 3px #9b83ff20}
button{min-height:42px;border:0;border-radius:12px;padding:0 15px;background:linear-gradient(110deg,var(--purple2),#a45be8);color:#fff;font-weight:800;font-size:12px;cursor:pointer}button:disabled{opacity:.5;cursor:wait}button.secondary{background:#242331;border:1px solid #39374b;color:#e8e5f2}button.danger{background:linear-gradient(110deg,#8f2945,#d64d6c)}button.good{background:linear-gradient(110deg,#087e60,#20b987)}
.row{display:flex;align-items:center;justify-content:space-between;gap:12px;flex-wrap:wrap}.hidden{display:none!important}.status{padding:11px 13px;border-radius:12px;margin-top:10px;display:none;overflow-wrap:anywhere;font-size:12px}.status.error,.status.ok{display:block}.status.error{color:#ffb5c1;background:#351923;border:1px solid #642a3a}.status.ok{color:#b8ffd9;background:#123025;border:1px solid #20553f}
#loginPanel{max-width:440px;margin:8vh auto}.loginMark{font-size:12px;letter-spacing:2px;color:var(--purple);font-weight:900;margin-bottom:18px}
.searchbar{display:flex;gap:9px;align-items:center;margin-bottom:13px}.searchbar .field{flex:1;margin:0}.directory{display:grid;gap:8px}.userRow{display:grid;grid-template-columns:minmax(0,1.3fr) minmax(100px,.8fr) minmax(100px,.7fr) auto;align-items:center;gap:12px;padding:13px 14px;border:1px solid #2d2b3c;background:#11111a;border-radius:15px;cursor:pointer;transition:.18s}.userRow:hover,.userRow.selected{border-color:#8068df;background:#1a1728;transform:translateY(-1px)}.userMain{min-width:0}.userMain strong{display:block;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;font-size:13px}.userMain small{display:block;color:var(--muted);font-size:11px;margin-top:4px;overflow-wrap:anywhere}.userBalance{font-weight:800;font-variant-numeric:tabular-nums}.userId{font-size:11px;color:#aaa7bb}.pill{display:inline-flex;align-items:center;border-radius:30px;padding:6px 9px;background:#17382b;color:#8ef0bc;font-size:9px;font-weight:900;white-space:nowrap}.pill.banned{background:#421c2a;color:#ff9daf}.directoryHead{display:grid;grid-template-columns:minmax(0,1.3fr) minmax(100px,.8fr) minmax(100px,.7fr) auto;gap:12px;padding:0 14px 8px;color:#858397;font-size:10px;text-transform:uppercase;letter-spacing:.7px}
.detail{margin-top:14px;border:1px solid #39334e;background:linear-gradient(145deg,#211c31,#14131d);border-radius:19px;padding:17px}.detailTop{display:flex;justify-content:space-between;gap:12px;align-items:flex-start}.detail h2{font-size:19px}.detailStats{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:9px;margin:14px 0}.detailStats .stat{min-height:75px;padding:12px}.detailStats .stat strong{font-size:17px;margin-top:8px}.split{display:grid;grid-template-columns:1fr 1fr;gap:12px}.adjustBox{border:1px solid #39334e;border-radius:15px;padding:14px;background:#15131f}.adjustBox h3{margin:0 0 6px;font-size:14px}.adjustPreview{border:1px solid #393644;background:#101016;border-radius:12px;padding:11px;margin:10px 0;color:#aaa6b7;font-size:12px}.adjustPreview.credit{color:#8cf0bc;border-color:#245640}.adjustPreview.debit{color:#ff9aaa;border-color:#653044}
.tablewrap{overflow:auto;border:1px solid #302e3d;border-radius:13px}table{width:100%;border-collapse:collapse;min-width:600px}th,td{text-align:left;padding:12px 10px;border-bottom:1px solid #292735;font-size:11px;vertical-align:top}th{color:#aaa6b7;background:#191820;font-weight:750}td{color:#eeeaf4}tbody tr:last-child td{border-bottom:0}
.bottomNav{position:fixed;z-index:20;bottom:14px;left:50%;transform:translateX(-50%);width:min(520px,calc(100% - 24px));display:grid;grid-template-columns:repeat(3,1fr);gap:5px;padding:7px;background:#171620ed;border:1px solid #39364b;border-radius:19px;box-shadow:0 14px 50px #0009;backdrop-filter:blur(18px);padding-bottom:max(7px,env(safe-area-inset-bottom))}
.navBtn{min-height:48px;background:transparent;color:#aaa7bb;border-radius:13px;display:flex;align-items:center;justify-content:center;gap:7px;flex-direction:column;font-size:10px}.navBtn .navIcon{font-size:16px;line-height:1}.navBtn.active{background:linear-gradient(140deg,#7659e8,#5a42b8);color:#fff}
.tabsContent{padding-bottom:10px}.empty{padding:25px;text-align:center;color:var(--muted);border:1px dashed #39364a;border-radius:14px}.loadMore{width:100%;margin-top:10px}
@media(min-width:900px){.bottomNav{bottom:20px}.navBtn{flex-direction:row;font-size:12px;min-height:45px}.navBtn .navIcon{font-size:15px}}
@media(max-width:650px){body{padding:17px 11px 108px}.panel{padding:15px;border-radius:18px}.grid{grid-template-columns:repeat(2,minmax(0,1fr));gap:8px}.stat{padding:12px;min-height:82px}.stat strong{font-size:19px}.split{grid-template-columns:1fr}.userRow{grid-template-columns:minmax(0,1fr) auto;gap:8px}.userRow .userId{grid-column:1}.userRow .userBalance{grid-column:2;grid-row:1}.userRow .pill{grid-column:2;grid-row:2;justify-self:end}.directoryHead{display:none}.detailStats{grid-template-columns:repeat(2,minmax(0,1fr))}.searchbar{align-items:stretch}.searchbar button{padding:0 12px}.topbar{margin-bottom:20px}}

/* NEON CONTROL polish */
:root{--accent:#8b7bff;--accentGlow:#8b7bff33}
body{background:radial-gradient(ellipse at 12% -12%,#34245a 0,transparent 37%),radial-gradient(ellipse at 100% 5%,#123b3430 0,transparent 30%),var(--bg);letter-spacing:.01em}
main{width:min(1240px,100%)}
.topbar{position:relative;padding:13px 16px;border:1px solid #ffffff12;border-radius:18px;background:#11111bd9;backdrop-filter:blur(16px);box-shadow:0 12px 40px #0003}
.brand{font-size:13px}.brand span{color:#a89aff}
.live{padding:7px 10px;border:1px solid #51d6a033;border-radius:99px;background:#51d6a00c}
.panel{border-color:#ffffff12;background:linear-gradient(145deg,#191925f2,#11111af5);box-shadow:0 18px 55px #0004;transition:border-color .2s,transform .2s}
.panel:hover{border-color:#a89aff30}
.stat{position:relative;overflow:hidden;background:linear-gradient(145deg,#242137,#171620);border-color:#ffffff12}
.stat:after{content:"";position:absolute;right:-28px;top:-35px;width:90px;height:90px;border-radius:50%;background:var(--accentGlow);filter:blur(12px);pointer-events:none}
.stat strong{font-variant-numeric:tabular-nums;letter-spacing:-.7px}
button{transition:filter .18s,transform .18s,box-shadow .18s}
button:hover:not(:disabled){filter:brightness(1.12);transform:translateY(-1px);box-shadow:0 7px 20px #0003}
button:focus-visible,.userRow:focus-visible{outline:2px solid #a89aff;outline-offset:3px}
.field input,.field select{background:#0d0d16;border-color:#ffffff1a}
.userRow{border-color:#ffffff12;background:linear-gradient(110deg,#15151f,#111119)}
.userRow:hover,.userRow.selected{border-color:#8b7bff99;box-shadow:0 8px 25px #0003}
.detail{border-color:#8b7bff55;box-shadow:inset 0 1px #ffffff08,0 16px 38px #0003}
.adjustBox{border-color:#ffffff17}
.tablewrap{border-color:#ffffff17}
th{position:sticky;top:0;z-index:1;background:#1d1b29}
tbody tr:hover td{background:#ffffff06}
.bottomNav{border-color:#ffffff20;background:#11111beF}
.navBtn.active{background:linear-gradient(135deg,#8069f4,#5943b7);box-shadow:0 5px 18px #745be855}
.toolbar{display:flex;gap:8px;align-items:center;flex-wrap:wrap}
.toolbar button{min-height:38px}
.chartPanel{display:grid;grid-template-columns:1.5fr 1fr;gap:18px;align-items:center}
.chartBars{height:118px;display:flex;align-items:end;gap:7px;padding:8px 2px 0;border-bottom:1px solid #ffffff18}
.chartBar{flex:1;min-width:5px;border-radius:7px 7px 2px 2px;background:linear-gradient(180deg,#9b88ff,#5a48b6);position:relative;min-height:4px;opacity:.9;transition:height .3s}
.chartBar:hover{opacity:1;filter:brightness(1.25)}
.chartLegend{display:flex;justify-content:space-between;color:var(--muted);font-size:10px;margin-top:8px}
.metricLine{display:flex;justify-content:space-between;gap:8px;padding:9px 0;border-bottom:1px solid #ffffff0d;font-size:12px}
.metricLine:last-child{border:0}.metricLine b{font-variant-numeric:tabular-nums}
.commandShade{position:fixed;inset:0;z-index:50;background:#05050bd9;backdrop-filter:blur(10px);display:grid;place-items:start center;padding:13vh 14px 20px}
.commandBox{width:min(560px,100%);border:1px solid #8b7bff66;background:#171622;border-radius:20px;padding:15px;box-shadow:0 25px 100px #000b}
.commandBox input{width:100%;height:52px;border-radius:13px;border:1px solid #ffffff20;background:#0d0d15;color:white;padding:0 14px;font-size:16px;outline:none}
.commandItems{display:grid;gap:7px;margin-top:12px}.commandItems button{display:flex;justify-content:space-between;background:#ffffff08;border:1px solid #ffffff10;text-align:left;min-height:46px}
.commandItems small{color:#aaa7bb;font-weight:500}
@media(max-width:700px){.chartPanel{grid-template-columns:1fr}.topbar{padding:11px 12px}.toolbar{width:100%}.toolbar button{flex:1}.panelHead{align-items:flex-start}}
@media(prefers-reduced-motion:reduce){*,*:before,*:after{scroll-behavior:auto!important;transition:none!important;animation:none!important}}
</style></head>
<body><main>
<div class="topbar"><div class="brand">NEON <span>CONTROL</span><div class="muted" style="letter-spacing:1.3px;margin-top:5px">BACK OFFICE · FINANCIAL OPERATIONS</div></div><div class="toolbar"><button class="secondary" id="commandOpen" title="Быстрые команды · Ctrl+K">⌘ Быстрый поиск</button><div class="live">СИСТЕМА АКТИВНА</div></div></div>
<section id="loginPanel" class="panel"><div class="loginMark">NEON / ADMIN ACCESS</div><h1>Панель управления</h1><p class="sub">Войдите в административный аккаунт</p><div class="field"><label>Email</label><input id="email" type="email" autocomplete="username"></div><div class="field"><label>Пароль</label><input id="password" type="password" autocomplete="current-password"></div><button id="loginBtn" style="width:100%;margin-top:8px">Войти в систему</button><div class="status" id="loginStatus"></div></section>
<div id="adminPanel" class="hidden">
<div class="row"><div><h1>Центр управления</h1><p class="sub">Аккаунты, балансы и контроль операций</p></div><button class="secondary" id="logoutBtn">Выйти</button></div>
<section class="panel"><div class="panelHead"><h2>Обзор системы</h2><button class="secondary" id="refreshBtn">↻ Обновить</button></div><div class="grid">
<div class="stat"><small>Всего аккаунтов</small><strong id="usersCount">—</strong></div><div class="stat"><small>Заблокировано</small><strong id="bannedCount">—</strong></div><div class="stat"><small>Операций всего</small><strong id="txCount">—</strong></div><div class="stat"><small>Основные кошельки</small><strong id="walletTotal">—</strong></div><div class="stat"><small>Балансы казино</small><strong id="casinoTotal">—</strong></div><div class="stat"><small>За последние 24 часа</small><strong id="tx24">—</strong></div>
</div></section>
<section class="tabsContent" id="accountsTab">
<section class="panel"><div class="panelHead"><div><h2>Операционная активность</h2><div class="muted">Распределение последних 100 операций · данные журнала</div></div><span class="pill">LIVE DATA</span></div><div class="chartPanel"><div><div class="chartBars" id="activityChart"><div class="empty" style="width:100%">Загрузка активности…</div></div><div class="chartLegend"><span>Меньше операций</span><span>Больше операций</span></div></div><div id="activityBreakdown"><div class="metricLine"><span>Загрузка данных</span><b>—</b></div></div></div></section>
<section class="panel"><div class="panelHead"><div><h2>Пользователи</h2><div class="muted" id="directoryCount">Все аккаунты в одном списке</div></div><div class="toolbar"><button class="secondary" id="usersExport">↓ Экспорт</button><button class="secondary" id="usersRefresh">↻ Обновить</button></div></div>
<div class="searchbar"><div class="field"><input id="accountId" maxlength="254" placeholder="Поиск: имя, ник, email или ID"></div><button id="searchBtn">Найти</button></div><div class="status" id="searchStatus"></div>
<div class="directoryHead"><span>Пользователь</span><span>Основной баланс</span><span>Аккаунт</span><span>Статус</span></div><div class="directory" id="userDirectory"><div class="empty">Загрузка пользователей…</div></div><button id="loadMoreUsers" class="secondary loadMore hidden">Показать ещё</button>
<div class="detail hidden" id="userCard"><div class="detailTop"><div><h2 id="userName"></h2><div class="muted" id="userEmail"></div><div class="toolbar" style="margin-top:7px"><div class="muted" id="userId"></div><button class="secondary" id="copyUserId" style="min-height:30px;padding:0 9px">Копировать ID</button></div></div><span id="userStatus" class="pill">АКТИВЕН</span></div>
<div class="detailStats"><div class="stat"><small>Основной кошелёк</small><strong id="userBalance">—</strong></div><div class="stat"><small>NEON CASINO</small><strong id="casinoBalance">—</strong></div><div class="stat"><small>Регистрация</small><strong id="createdAt">—</strong></div></div><div id="banInfo" class="muted hidden"></div>
<div class="split"><div class="adjustBox"><h3>Изменение баланса</h3><p class="muted">Положительное число — пополнение. Отрицательное — списание.</p><div class="field"><label>Сумма, ₽</label><input id="amount" type="number" step=".01" inputmode="decimal" placeholder="-1777 или 500"></div><div class="field"><label>Комментарий к операции</label><input id="reason" maxlength="140" value="Корректировка администратором"></div><div class="adjustPreview" id="adjustPreview">Выбери сумму для расчёта</div><button id="creditBtn" style="width:100%">Применить изменение</button><div class="status" id="creditStatus"></div></div>
<div class="adjustBox"><h3>Безопасность аккаунта</h3><p class="muted">Управление доступом пользователя</p><div class="field"><label>Причина блокировки</label><input id="banReason" maxlength="240" placeholder="Причина"></div><button class="danger" id="banBtn">Заблокировать</button><button class="good hidden" id="unbanBtn">Разблокировать</button><div class="status" id="banStatus"></div></div></div>
<h3 style="font-size:13px;margin:18px 0 10px">Последние операции пользователя</h3><div class="tablewrap"><table><thead><tr><th>Дата</th><th>Тип</th><th>Сумма</th><th>Описание</th></tr></thead><tbody id="userTx"></tbody></table></div></div>
</section></section>
<section class="tabsContent hidden" id="transactionsTab"><section class="panel"><div class="panelHead"><div><h2>Журнал операций</h2><div class="muted">Поиск, фильтрация и выгрузка</div></div><div class="toolbar"><button class="secondary" id="txExport">↓ CSV</button><button class="secondary" id="txRefresh">↻ Обновить</button></div></div><div class="split"><div class="field"><label>Поиск по ID / email / описанию</label><input id="txQuery" placeholder="Поиск"></div><div class="field"><label>Тип операции</label><select id="txKind"><option value="">Все типы</option><option>transfer</option><option>admin_credit</option><option>admin_debit</option><option>casino_deposit</option><option>casino_withdrawal</option></select></div></div><button id="txSearch">Применить фильтр</button><div class="tablewrap" style="margin-top:14px"><table><thead><tr><th>Дата</th><th>Тип</th><th>Отправитель</th><th>Получатель</th><th>Сумма</th><th>Комментарий</th></tr></thead><tbody id="txRows"></tbody></table></div></section></section>
<section class="tabsContent hidden" id="auditTab"><section class="panel"><div class="panelHead"><div><h2>Журнал действий</h2><div class="muted">Последние административные события</div></div><div class="toolbar"><button class="secondary" id="auditExport">↓ CSV</button><button class="secondary" id="auditRefresh">↻ Обновить</button></div></div><div class="tablewrap"><table><thead><tr><th>Дата</th><th>Администратор</th><th>Действие</th><th>Аккаунт</th><th>Детали</th></tr></thead><tbody id="auditRows"></tbody></table></div></section></section>
</div></main>
<div id="commandShade" class="commandShade hidden" role="dialog" aria-modal="true" aria-label="Быстрый поиск"><div class="commandBox"><div class="row" style="margin-bottom:10px"><strong>Быстрые команды</strong><button class="secondary" id="commandClose">Закрыть ✕</button></div><input id="commandInput" placeholder="Найти пользователя или раздел…" autocomplete="off"><div class="commandItems" id="commandItems"><button data-go="accounts">Пользователи <small>Раздел</small></button><button data-go="transactions">Операции <small>Раздел</small></button><button data-go="audit">История действий <small>Раздел</small></button></div></div></div>
<nav class="bottomNav hidden" id="bottomNav"><button class="navBtn active" data-tab="accounts"><span class="navIcon">⌂</span><span>Пользователи</span></button><button class="navBtn" data-tab="transactions"><span class="navIcon">⇄</span><span>Операции</span></button><button class="navBtn" data-tab="audit"><span class="navIcon">◷</span><span>История</span></button></nav>
<script>
const $=id=>document.getElementById(id);let txCache=[],auditCache=[],token=sessionStorage.getItem("neon_admin_token")||"",selected=null,userOffset=0,userHasMore=false,userQuery="";
const money=n=>(Number(n||0)/100).toLocaleString("ru-RU",{minimumFractionDigits:2,maximumFractionDigits:2})+" ₽";
const date=s=>s?new Date(s).toLocaleString("ru-RU"):"—";
const esc=s=>String(s??"").replace(/[&<>"']/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
function status(id,msg,kind){const el=$(id);el.textContent=msg;el.className="status "+kind}
async function api(path,options={}){const res=await fetch(path,{...options,headers:{"Content-Type":"application/json","Authorization":"Bearer "+token,...(options.headers||{})}});const data=await res.json().catch(()=>({detail:"Ошибка ответа сервера"}));if(!res.ok)throw new Error(data.detail||"Ошибка запроса");return data}
function showAdmin(){$("loginPanel").classList.add("hidden");$("adminPanel").classList.remove("hidden");$("bottomNav").classList.remove("hidden");refreshAll()}
function showLogin(){$("adminPanel").classList.add("hidden");$("bottomNav").classList.add("hidden");$("loginPanel").classList.remove("hidden")}
async function refreshStats(){const d=await api("/v1/admin/stats");$("usersCount").textContent=Number(d.users_count).toLocaleString("ru-RU");$("bannedCount").textContent=Number(d.banned_count).toLocaleString("ru-RU");$("txCount").textContent=Number(d.transactions_count).toLocaleString("ru-RU");$("walletTotal").textContent=money(d.wallet_total);$("casinoTotal").textContent=money(d.casino_total);$("tx24").textContent=Number(d.transactions_24h).toLocaleString("ru-RU")}
async function loadTx(){const q=encodeURIComponent($("txQuery").value.trim()),k=encodeURIComponent($("txKind").value);const d=await api("/v1/admin/transactions?q="+q+"&kind="+k+"&limit=200");txCache=d.items||[];renderActivity(txCache);$("txRows").innerHTML=txCache.map(x=>"<tr><td>"+date(x.created_at)+"</td><td>"+esc(x.kind)+"</td><td>"+esc(x.sender_account_id||"—")+"</td><td>"+esc(x.recipient_account_id||"—")+"</td><td>"+(x.kind==="admin_debit"?"−":"")+money(x.amount_kopecks)+"</td><td>"+esc(x.description)+"</td></tr>").join("")||'<tr><td colspan="6">Операций нет</td></tr>'}
async function loadAudit(){const d=await api("/v1/admin/audit?limit=200");auditCache=d.items||[];$("auditRows").innerHTML=auditCache.map(x=>"<tr><td>"+date(x.created_at)+"</td><td>"+esc(x.admin_account_id)+"</td><td>"+esc(x.action)+"</td><td>"+esc(x.target_account_id||"—")+"</td><td>"+esc(JSON.stringify(x.details||{}))+"</td></tr>").join("")||'<tr><td colspan="5">Записей пока нет</td></tr>'}
async function refreshAll(){try{await Promise.all([refreshStats(),loadTx(),loadAudit(),loadUsers(true)])}catch(e){console.error(e)}}
function csvDownload(filename,rows){if(!rows.length){alert("Нет данных для экспорта");return}const cols=[...new Set(rows.flatMap(r=>Object.keys(r)))];const q=v=>'"'+String(v??"").replace(/"/g,'""')+'"';const csv="\\uFEFF"+[cols.map(q).join(";"),...rows.map(r=>cols.map(k=>q(typeof r[k]==="object"?JSON.stringify(r[k]):r[k])).join(";"))].join("\\r\\n");const url=URL.createObjectURL(new Blob([csv],{type:"text/csv;charset=utf-8"}));const a=document.createElement("a");a.href=url;a.download=filename;a.click();URL.revokeObjectURL(url)}
function renderActivity(rows){const counts={};rows.forEach(x=>counts[x.kind]=(counts[x.kind]||0)+1);const entries=Object.entries(counts).sort((a,b)=>b[1]-a[1]);const max=Math.max(1,...entries.map(x=>x[1]));$("activityChart").innerHTML=entries.length?entries.slice(0,12).map(([k,v])=>'<div class="chartBar" title="'+esc(k)+': '+v+'" style="height:'+Math.max(5,Math.round(v/max*100))+'%"></div>').join(""):'<div class="empty" style="width:100%">Нет операций</div>';$("activityBreakdown").innerHTML=entries.slice(0,6).map(([k,v])=>'<div class="metricLine"><span>'+esc(k)+'</span><b>'+v+'</b></div>').join("")||'<div class="muted">Нет данных</div>'}
async function exportAllUsers(){const rows=[];let offset=0,more=true;while(more){const d=await api("/v1/admin/users?limit=200&offset="+offset);rows.push(...(d.items||[]));more=!!d.has_more;offset=d.next_offset??(offset+(d.items||[]).length);if(!d.items?.length)break}csvDownload("neon-users.csv",rows)}
function openCommand(){if($("commandShade").classList.contains("hidden")){$("commandShade").classList.remove("hidden");$("commandInput").value="";renderCommands("");setTimeout(()=>$("commandInput").focus(),20)}}
function closeCommand(){$("commandShade").classList.add("hidden")}
function goTab(tab){const b=document.querySelector('[data-tab="'+tab+'"]');if(b)b.click()}
function renderCommands(q){const v=q.trim().toLowerCase();const items=[["accounts","Пользователи","Раздел"],["transactions","Операции","Раздел"],["audit","История действий","Раздел"]].filter(x=>!v||x[1].toLowerCase().includes(v));$("commandItems").innerHTML=items.map(x=>'<button data-go="'+x[0]+'">'+x[1]+' <small>'+x[2]+'</small></button>').join("")||'<div class="empty">Ничего не найдено</div>';if(v.length>=3){const userMatches=[...document.querySelectorAll(".userRow")].filter(x=>x.textContent.toLowerCase().includes(v)).slice(0,5);userMatches.forEach(el=>{const b=document.createElement("button");b.textContent=el.textContent.trim().replace(/\\s+/g," ");b.dataset.user=el.dataset.account;$("commandItems").appendChild(b)})}}

async function loadUsers(reset=false){if(reset){userOffset=0;userQuery=$("accountId").value.trim();$("userDirectory").innerHTML='<div class="empty">Загрузка пользователей…</div>'}const d=await api("/v1/admin/users?q="+encodeURIComponent(userQuery)+"&limit=100&offset="+userOffset);const rows=d.items||[];if(reset)$("userDirectory").innerHTML="";$("directoryCount").textContent=(userQuery?"Найдено: ":"Всего в списке: ")+rows.length+(d.has_more?"+":"");const html=rows.map(u=>'<div class="userRow '+(selected?.account_id===u.account_id?"selected":"")+'" data-account="'+esc(u.account_id)+'"><div class="userMain"><strong>'+esc(u.username)+'</strong><small>'+esc(u.email)+'</small></div><div class="userBalance">'+money(u.balance_kopecks)+'</div><div class="userId">ID '+esc(u.account_id)+'</div><span class="pill '+(u.banned?"banned":"")+'">'+(u.banned?"БАН":"АКТИВЕН")+'</span></div>').join("");$("userDirectory").insertAdjacentHTML("beforeend",html);userHasMore=!!d.has_more;userOffset=d.next_offset??(userOffset+rows.length);$("loadMoreUsers").classList.toggle("hidden",!userHasMore);if(!rows.length&&reset)$("userDirectory").innerHTML='<div class="empty">Пользователи не найдены</div>';$("userDirectory").querySelectorAll("[data-account]").forEach(el=>el.onclick=()=>openUser(el.dataset.account))}
async function loadUser(accountId){const full=await api("/v1/admin/users/"+encodeURIComponent(accountId));selected=full;$("userName").textContent=full.username;$("userEmail").textContent=full.email;$("userId").textContent="ID аккаунта: "+full.account_id;$("userBalance").textContent=money(full.balance_kopecks);$("casinoBalance").textContent=money(full.casino_balance_kopecks);$("createdAt").textContent=date(full.created_at);$("userStatus").textContent=full.banned?"ЗАБЛОКИРОВАН":"АКТИВЕН";$("userStatus").className="pill"+(full.banned?" banned":"");$("banBtn").classList.toggle("hidden",full.banned);$("unbanBtn").classList.toggle("hidden",!full.banned);$("banInfo").classList.toggle("hidden",!full.banned);$("banInfo").textContent=full.banned?"Причина блокировки: "+(full.ban_reason||"не указана")+" · "+date(full.banned_at):"";$("userTx").innerHTML=full.transactions.map(t=>"<tr><td>"+date(t.created_at)+"</td><td>"+esc(t.kind)+"</td><td>"+(t.kind==="admin_debit"?"−":"")+money(t.amount_kopecks)+"</td><td>"+esc(t.description)+"</td></tr>").join("")||'<tr><td colspan="4">Истории пока нет</td></tr>';$("userCard").classList.remove("hidden");$("creditStatus").className="status";$("banStatus").className="status";previewAdjustment();await loadUsers(true)}
async function openUser(id){try{await loadUser(id);$("userCard").scrollIntoView({behavior:"smooth",block:"start"})}catch(e){status("searchStatus",e.message,"error")}}
async function findUsers(){try{selected=null;$("userCard").classList.add("hidden");await loadUsers(true);status("searchStatus","Список обновлён","ok")}catch(e){status("searchStatus",e.message,"error")}}
$("loginBtn").onclick=async()=>{const b=$("loginBtn");b.disabled=true;try{const r=await fetch("/v1/auth/login",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({email:$("email").value,password:$("password").value})});const d=await r.json();if(!r.ok)throw new Error(d.detail||"Не удалось войти");token=d.access_token;sessionStorage.setItem("neon_admin_token",token);$("password").value="";await api("/v1/admin/me");showAdmin()}catch(e){token="";sessionStorage.removeItem("neon_admin_token");status("loginStatus",e.message,"error")}finally{b.disabled=false}};
$("commandOpen").onclick=openCommand;$("commandClose").onclick=closeCommand;$("commandShade").onclick=e=>{if(e.target===$("commandShade"))closeCommand()};$("commandInput").addEventListener("input",e=>renderCommands(e.target.value));$("commandItems").onclick=e=>{const b=e.target.closest("button");if(!b)return;if(b.dataset.go){closeCommand();goTab(b.dataset.go)}else if(b.dataset.user){closeCommand();goTab("accounts");openUser(b.dataset.user)}};document.addEventListener("keydown",e=>{if((e.ctrlKey||e.metaKey)&&e.key.toLowerCase()==="k"){e.preventDefault();openCommand()}if(e.key==="Escape")closeCommand();if(e.key==="/"&&!/INPUT|TEXTAREA|SELECT/.test(document.activeElement.tagName)){e.preventDefault();openCommand()}});$("usersExport").onclick=async()=>{const b=$("usersExport");b.disabled=true;try{await exportAllUsers()}catch(e){alert("Экспорт не выполнен: "+e.message)}finally{b.disabled=false}};$("txExport").onclick=()=>csvDownload("neon-transactions.csv",txCache);$("auditExport").onclick=()=>csvDownload("neon-admin-audit.csv",auditCache);$("copyUserId").onclick=async()=>{if(!selected)return;try{await navigator.clipboard.writeText(selected.account_id);$("copyUserId").textContent="Скопировано ✓";setTimeout(()=>$("copyUserId").textContent="Копировать ID",1500)}catch{alert("Не удалось скопировать ID")}};$("logoutBtn").onclick=()=>{token="";sessionStorage.removeItem("neon_admin_token");selected=null;showLogin()};
$("searchBtn").onclick=findUsers;$("usersRefresh").onclick=()=>loadUsers(true);$("loadMoreUsers").onclick=async()=>{try{await loadUsers(false)}catch(e){status("searchStatus",e.message,"error")}};
function previewAdjustment(){const v=Number($("amount").value),el=$("adjustPreview");if(!Number.isFinite(v)||v===0||!selected){el.textContent="Выбери пользователя и укажи сумму";el.className="adjustPreview";return}const delta=Math.round(v*100),next=Number(selected.balance_kopecks||0)+delta;el.textContent=(delta>0?"Пополнение +":"Списание −")+money(Math.abs(delta))+" · Новый баланс: "+money(next);el.className="adjustPreview "+(delta<0?"debit":"credit")}
$("amount").addEventListener("input",previewAdjustment);
$("creditBtn").onclick=async()=>{if(!selected)return;const amount=Number($("amount").value);if(!Number.isFinite(amount)||amount===0||Math.abs(amount)>90000000000000||Math.round(amount*100)===0)return status("creditStatus","Укажи сумму от 0,01 до 90 000 000 000 000 ₽. Минус — списание.","error");const delta=Math.round(amount*100);if(!confirm((delta<0?"Списать ":"Пополнить на ")+money(Math.abs(delta))+" аккаунт "+selected.account_id+"?"))return;const b=$("creditBtn");b.disabled=true;try{const r=await api("/v1/admin/wallet/adjust",{method:"POST",body:JSON.stringify({account_id:selected.account_id,amount_kopecks:delta,description:$("reason").value.trim()||"Корректировка администратором",request_key:crypto.randomUUID().replaceAll("-","")})});status("creditStatus",(delta<0?"Списано ":"Зачислено ")+money(r.amount_kopecks)+". Новый баланс: "+money(r.balance_kopecks),"ok");$("amount").value="";await loadUser(selected.account_id);await refreshStats();await loadTx();await loadAudit()}catch(e){status("creditStatus",e.message,"error")}finally{b.disabled=false}};
$("banBtn").onclick=async()=>{if(!selected)return;const reason=$("banReason").value.trim();if(!reason)return status("banStatus","Укажи причину блокировки","error");if(!confirm("Заблокировать аккаунт "+selected.account_id+"?"))return;try{await api("/v1/admin/users/ban",{method:"POST",body:JSON.stringify({account_id:selected.account_id,reason})});status("banStatus","Аккаунт заблокирован","ok");await loadUser(selected.account_id);await refreshStats()}catch(e){status("banStatus",e.message,"error")}};
$("unbanBtn").onclick=async()=>{if(!selected||!confirm("Разблокировать аккаунт "+selected.account_id+"?"))return;try{await api("/v1/admin/users/"+encodeURIComponent(selected.account_id)+"/unban",{method:"POST"});status("banStatus","Аккаунт разблокирован","ok");await loadUser(selected.account_id);await refreshStats()}catch(e){status("banStatus",e.message,"error")}};
$("refreshBtn").onclick=refreshAll;$("txRefresh").onclick=loadTx;$("txSearch").onclick=loadTx;$("auditRefresh").onclick=loadAudit;
document.querySelectorAll("[data-tab]").forEach(b=>b.onclick=()=>{document.querySelectorAll("[data-tab]").forEach(x=>x.classList.toggle("active",x===b));["accounts","transactions","audit"].forEach(t=>$(t+"Tab").classList.toggle("hidden",t!==b.dataset.tab));window.scrollTo({top:0,behavior:"smooth"});if(b.dataset.tab==="transactions")loadTx();if(b.dataset.tab==="audit")loadAudit()});
async function verify(){if(!token)return showLogin();try{await api("/v1/admin/me");showAdmin()}catch{token="";sessionStorage.removeItem("neon_admin_token");showLogin()}}verify();
</script></body></html>
""", headers={"Cache-Control": "no-store, no-cache, must-revalidate", "Pragma": "no-cache"})


class AdminBanRequest(BaseModel):
    account_id: str = Field(min_length=6, max_length=12, pattern=r"^[0-9]+$")
    reason: str = Field(default="Нарушение правил", min_length=1, max_length=240)


@app.get("/v1/admin/stats")
def admin_stats(admin: AdminUser):
    with pool.connection() as conn:
        row = conn.execute("""
            SELECT
              (SELECT COUNT(*) FROM users) AS users_count,
              (SELECT COUNT(*) FROM users WHERE banned_at IS NOT NULL) AS banned_count,
              (SELECT COALESCE(SUM(balance_kopecks),0) FROM wallets) AS wallet_total,
              (SELECT COALESCE(SUM(balance_kopecks),0) FROM casino_wallets) AS casino_total,
              (SELECT COUNT(*) FROM transactions) AS transactions_count,
              (SELECT COUNT(*) FROM transactions WHERE created_at >= NOW() - INTERVAL '24 hours') AS transactions_24h
        """).fetchone()
    return dict(row)


@app.get("/v1/admin/transactions")
def admin_transactions(admin: AdminUser, q: str = "", kind: str = "", limit: int = Query(50, ge=1, le=200)):
    with pool.connection() as conn:
        rows = conn.execute("""
            SELECT t.id, t.kind, t.description, t.amount_kopecks, t.created_at,
                   su.account_id AS sender_account_id, su.username AS sender_username,
                   ru.account_id AS recipient_account_id, ru.username AS recipient_username,
                   au.account_id AS admin_account_id
            FROM transactions t
            LEFT JOIN users su ON su.id=t.sender_user_id
            LEFT JOIN users ru ON ru.id=t.recipient_user_id
            LEFT JOIN users au ON au.id=t.admin_user_id
            WHERE (%s = '' OR t.kind = %s)
              AND (%s = '' OR su.account_id ILIKE %s OR ru.account_id ILIKE %s
                   OR su.email ILIKE %s OR ru.email ILIKE %s OR t.description ILIKE %s)
            ORDER BY t.created_at DESC LIMIT %s
        """, (kind, kind, q, f"%{q}%", f"%{q}%", f"%{q}%", f"%{q}%", f"%{q}%", limit)).fetchall()
    return {"items": [{
        "id": str(r["id"]), "kind": r["kind"], "description": r["description"],
        "amount_kopecks": r["amount_kopecks"], "created_at": r["created_at"].isoformat(),
        "sender_account_id": r["sender_account_id"], "sender_username": r["sender_username"],
        "recipient_account_id": r["recipient_account_id"], "recipient_username": r["recipient_username"],
        "admin_account_id": r["admin_account_id"]
    } for r in rows]}


@app.get("/v1/admin/audit")
def admin_audit(admin: AdminUser, limit: int = Query(50, ge=1, le=200)):
    with pool.connection() as conn:
        rows = conn.execute("""
            SELECT a.id, a.action, a.details, a.created_at,
                   au.account_id AS admin_account_id, tu.account_id AS target_account_id
            FROM admin_audit_logs a
            JOIN users au ON au.id=a.admin_user_id
            LEFT JOIN users tu ON tu.id=a.target_user_id
            ORDER BY a.created_at DESC LIMIT %s
        """, (limit,)).fetchall()
    return {"items": [{
        "id": r["id"], "action": r["action"], "details": r["details"],
        "created_at": r["created_at"].isoformat(),
        "admin_account_id": r["admin_account_id"], "target_account_id": r["target_account_id"]
    } for r in rows]}


@app.get("/v1/admin/users/{account_id}")
def admin_user_details(account_id: str, admin: AdminUser):
    with pool.connection() as conn:
        user = conn.execute("""
            SELECT u.id, u.account_id, u.username, u.email, u.created_at, u.banned_at, u.ban_reason,
                   COALESCE(w.balance_kopecks,0) AS balance_kopecks,
                   COALESCE(c.balance_kopecks,0) AS casino_balance_kopecks
            FROM users u LEFT JOIN wallets w ON w.user_id=u.id
            LEFT JOIN casino_wallets c ON c.user_id=u.id
            WHERE u.account_id=%s
        """, (account_id,)).fetchone()
        if not user:
            raise HTTPException(status_code=404, detail="Аккаунт не найден")
        txs = conn.execute("""
            SELECT id, kind, description, amount_kopecks, created_at
            FROM transactions
            WHERE sender_user_id=%s OR recipient_user_id=%s
            ORDER BY created_at DESC LIMIT 20
        """, (user["id"], user["id"])).fetchall()
    return {
        "account_id": user["account_id"], "username": user["username"], "email": user["email"],
        "created_at": user["created_at"].isoformat(),
        "balance_kopecks": user["balance_kopecks"], "casino_balance_kopecks": user["casino_balance_kopecks"],
        "banned": user["banned_at"] is not None,
        "banned_at": user["banned_at"].isoformat() if user["banned_at"] else None,
        "ban_reason": user["ban_reason"],
        "transactions": [{"id": str(t["id"]), "kind": t["kind"], "description": t["description"],
                          "amount_kopecks": t["amount_kopecks"], "created_at": t["created_at"].isoformat()}
                         for t in txs]
    }


@app.post("/v1/admin/users/ban")
def admin_ban_user(body: AdminBanRequest, admin: AdminUser):
    if body.account_id in ADMIN_ACCOUNT_IDS:
        raise HTTPException(status_code=403, detail="Нельзя заблокировать администратора")
    with pool.connection() as conn:
        with conn.transaction():
            target = conn.execute("SELECT id, banned_at FROM users WHERE account_id=%s FOR UPDATE",
                                  (body.account_id,)).fetchone()
            if not target:
                raise HTTPException(status_code=404, detail="Аккаунт не найден")
            if target["banned_at"] is None:
                conn.execute("""UPDATE users SET banned_at=NOW(), ban_reason=%s, banned_by=%s
                                 WHERE id=%s""", (body.reason.strip(), admin["id"], target["id"]))
                conn.execute("""INSERT INTO admin_audit_logs(admin_user_id,target_user_id,action,details)
                                 VALUES (%s,%s,'user_banned',%s::jsonb)""",
                             (admin["id"], target["id"], json.dumps({"reason": body.reason.strip()})))
    return {"status": "banned", "account_id": body.account_id}


@app.post("/v1/admin/users/{account_id}/unban")
def admin_unban_user(account_id: str, admin: AdminUser):
    with pool.connection() as conn:
        with conn.transaction():
            target = conn.execute("SELECT id, banned_at FROM users WHERE account_id=%s FOR UPDATE",
                                  (account_id,)).fetchone()
            if not target:
                raise HTTPException(status_code=404, detail="Аккаунт не найден")
            if target["banned_at"] is not None:
                conn.execute("UPDATE users SET banned_at=NULL, ban_reason=NULL, banned_by=NULL WHERE id=%s",
                             (target["id"],))
                conn.execute("""INSERT INTO admin_audit_logs(admin_user_id,target_user_id,action,details)
                                 VALUES (%s,%s,'user_unbanned','{}'::jsonb)""",
                             (admin["id"], target["id"]))
    return {"status": "active", "account_id": account_id}


@app.get("/v1/admin/me")
def admin_me(user: AdminUser):
    return {"admin": True, "account_id": user["account_id"], "username": user["username"]}


@app.get("/v1/admin/users")
def admin_search_users(
    user: AdminUser,
    q: str = Query("", max_length=254),
    limit: int = Query(100, ge=1, le=200),
    offset: int = Query(0, ge=0, le=1000000),
):
    """List users for the admin directory; q optionally filters username, account ID or email."""
    query = q.strip()
    pattern = f"%{query}%"
    with pool.connection() as conn:
        rows = conn.execute(
            """SELECT u.account_id, u.username, u.email, u.created_at, u.banned_at, u.ban_reason,
                      COALESCE(w.balance_kopecks,0) AS balance_kopecks,
                      COALESCE(c.balance_kopecks,0) AS casino_balance_kopecks
               FROM users u LEFT JOIN wallets w ON w.user_id = u.id
               LEFT JOIN casino_wallets c ON c.user_id = u.id
               WHERE (%s = '' OR u.account_id ILIKE %s OR u.username ILIKE %s OR u.email ILIKE %s)
               ORDER BY u.created_at DESC, u.account_id ASC
               LIMIT %s OFFSET %s""",
            (query, pattern, pattern, pattern, limit + 1, offset),
        ).fetchall()
    has_more = len(rows) > limit
    return {
        "items": [{
            "account_id": row["account_id"], "username": row["username"],
            "email": row["email"], "balance_kopecks": row["balance_kopecks"],
            "casino_balance_kopecks": row["casino_balance_kopecks"],
            "created_at": row["created_at"].isoformat(), "banned": row["banned_at"] is not None,
            "ban_reason": row["ban_reason"],
        } for row in rows[:limit]],
        "has_more": has_more,
        "next_offset": offset + limit if has_more else None,
    }


@app.post("/v1/admin/wallet/credit", status_code=201)
def admin_credit_wallet(body: AdminCreditRequest, admin: AdminUser):
    idempotency_key = f"admin-credit:{admin['id']}:{body.request_key}"
    with pool.connection() as conn:
        with conn.transaction():
            existing = conn.execute(
                """SELECT id, recipient_user_id, amount_kopecks, created_at
                   FROM transactions WHERE idempotency_key = %s""",
                (idempotency_key,),
            ).fetchone()
            if existing:
                if existing["recipient_user_id"] is None or existing["amount_kopecks"] != body.amount_kopecks:
                    raise HTTPException(status_code=409, detail="Ключ операции уже использован с другими параметрами")
                target = conn.execute(
                    "SELECT account_id FROM users WHERE id = %s", (existing["recipient_user_id"],)
                ).fetchone()
                if not target or target["account_id"] != body.account_id:
                    raise HTTPException(status_code=409, detail="Ключ операции уже использован для другого аккаунта")
                balance = conn.execute(
                    "SELECT balance_kopecks FROM wallets WHERE user_id = %s",
                    (existing["recipient_user_id"],),
                ).fetchone()
                return {"transaction_id": str(existing["id"]), "status": "completed",
                        "amount_kopecks": existing["amount_kopecks"], "balance_kopecks": balance["balance_kopecks"],
                        "created_at": existing["created_at"].isoformat(), "replayed": True}
            target = conn.execute(
                "SELECT id, account_id FROM users WHERE account_id = %s", (body.account_id,)
            ).fetchone()
            if not target:
                raise HTTPException(status_code=404, detail="Аккаунт не найден")
            conn.execute(
                "INSERT INTO wallets(user_id, balance_kopecks) VALUES (%s, 0) ON CONFLICT (user_id) DO NOTHING",
                (target["id"],),
            )
            conn.execute("SELECT user_id FROM wallets WHERE user_id = %s FOR UPDATE", (target["id"],))
            wallet = conn.execute(
                """UPDATE wallets SET balance_kopecks = balance_kopecks + %s, updated_at = NOW()
                   WHERE user_id = %s RETURNING balance_kopecks""",
                (body.amount_kopecks, target["id"]),
            ).fetchone()
            tx = conn.execute(
                """INSERT INTO transactions(id, idempotency_key, recipient_user_id, admin_user_id,
                   amount_kopecks, kind, description)
                   VALUES (gen_random_uuid(), %s, %s, %s, %s, 'admin_credit', %s)
                   RETURNING id, created_at""",
                (idempotency_key, target["id"], admin["id"], body.amount_kopecks, body.description),
            ).fetchone()
    return {"transaction_id": str(tx["id"]), "status": "completed",
            "amount_kopecks": body.amount_kopecks, "balance_kopecks": wallet["balance_kopecks"],
            "created_at": tx["created_at"].isoformat(), "replayed": False}




@app.post("/v1/admin/wallet/adjust", status_code=201)
def admin_adjust_wallet(body: AdminWalletAdjustRequest, admin: AdminUser):
    """Atomically credit/debit a user's virtual wallet and record an audit trail."""
    key = f"admin-adjust:{admin['id']}:{body.request_key}"
    delta = body.amount_kopecks
    kind = "admin_credit" if delta > 0 else "admin_debit"
    with pool.connection() as conn:
        with conn.transaction():
            existing = conn.execute(
                """SELECT id, sender_user_id, recipient_user_id, amount_kopecks, kind, created_at
                   FROM transactions WHERE idempotency_key = %s""", (key,)
            ).fetchone()
            if existing:
                owner_id = existing["recipient_user_id"] if delta > 0 else existing["sender_user_id"]
                if owner_id is None or existing["amount_kopecks"] != abs(delta) or existing["kind"] != kind:
                    raise HTTPException(status_code=409, detail="Ключ операции уже использован с другими параметрами")
                target = conn.execute("SELECT account_id FROM users WHERE id = %s", (owner_id,)).fetchone()
                if not target or target["account_id"] != body.account_id:
                    raise HTTPException(status_code=409, detail="Ключ операции уже использован для другого аккаунта")
                balance = conn.execute("SELECT balance_kopecks FROM wallets WHERE user_id = %s", (owner_id,)).fetchone()
                return {"transaction_id": str(existing["id"]), "status": "completed", "delta_kopecks": delta,
                        "amount_kopecks": abs(delta), "balance_kopecks": balance["balance_kopecks"],
                        "created_at": existing["created_at"].isoformat(), "replayed": True}
            target = conn.execute("SELECT id FROM users WHERE account_id = %s FOR UPDATE", (body.account_id,)).fetchone()
            if not target:
                raise HTTPException(status_code=404, detail="Аккаунт не найден")
            conn.execute("INSERT INTO wallets(user_id, balance_kopecks) VALUES (%s, 0) ON CONFLICT (user_id) DO NOTHING", (target["id"],))
            before = conn.execute("SELECT balance_kopecks FROM wallets WHERE user_id = %s FOR UPDATE", (target["id"],)).fetchone()["balance_kopecks"]
            after = before + delta
            if after < 0:
                raise HTTPException(status_code=409, detail="Недостаточно средств для списания")
            if after > MAX_AMOUNT_KOPECKS:
                raise HTTPException(status_code=400, detail="Превышен максимально допустимый баланс")
            conn.execute("UPDATE wallets SET balance_kopecks = %s, updated_at = NOW() WHERE user_id = %s", (after, target["id"]))
            tx = conn.execute(
                """INSERT INTO transactions(id, idempotency_key, sender_user_id, recipient_user_id, admin_user_id,
                   amount_kopecks, kind, description)
                   VALUES (gen_random_uuid(), %s, %s, %s, %s, %s, %s, %s) RETURNING id, created_at""",
                (key, target["id"] if delta < 0 else None, target["id"] if delta > 0 else None,
                 admin["id"], abs(delta), kind, body.description.strip())
            ).fetchone()
            conn.execute(
                """INSERT INTO admin_audit_logs(admin_user_id, target_user_id, action, details)
                   VALUES (%s, %s, %s, %s::jsonb)""",
                (admin["id"], target["id"], "wallet_credited" if delta > 0 else "wallet_debited",
                 json.dumps({"delta_kopecks": delta, "amount_kopecks": abs(delta),
                             "balance_before_kopecks": before, "balance_after_kopecks": after,
                             "description": body.description.strip()}, ensure_ascii=False))
            )
    return {"transaction_id": str(tx["id"]), "status": "completed", "delta_kopecks": delta,
            "amount_kopecks": abs(delta), "balance_before_kopecks": before, "balance_kopecks": after,
            "created_at": tx["created_at"].isoformat(), "replayed": False}


@app.get("/health")
def health():
    with pool.connection() as conn:
        conn.execute("SELECT 1")
    return {"status": "ok", "service": "neon-wallet-api"}


@app.post("/v1/auth/register", status_code=201)
def register(body: RegisterRequest):
    password_hash = password_hasher.hash(body.password)
    with pool.connection() as conn:
        with conn.transaction():
            for _ in range(10):
                account_id = str(secrets.randbelow(900_000_000) + 100_000_000)
                exists = conn.execute("SELECT 1 FROM users WHERE account_id = %s", (account_id,)).fetchone()
                if not exists:
                    break
            else:
                raise HTTPException(status_code=503, detail="Не удалось создать ID аккаунта")
            try:
                user = conn.execute(
                    """INSERT INTO users(account_id, username, email, password_hash)
                       VALUES (%s, %s, %s, %s)
                       RETURNING id, account_id, username, email, created_at""",
                    (account_id, body.username, body.email.lower(), password_hash),
                ).fetchone()
                conn.execute(
                    "INSERT INTO wallets(user_id, balance_kopecks) VALUES (%s, %s)",
                    (user["id"], REGISTRATION_BONUS_KOPECKS),
                )
                conn.execute(
                    "INSERT INTO casino_wallets(user_id, balance_kopecks) VALUES (%s, 0)",
                    (user["id"],),
                )
                conn.execute(
                    """INSERT INTO transactions(id, idempotency_key, recipient_user_id,
                       amount_kopecks, kind, description)
                       VALUES (gen_random_uuid(), %s, %s, %s, 'signup_bonus', 'Бонус за регистрацию')""",
                    (f"signup:{user['id']}", user["id"], REGISTRATION_BONUS_KOPECKS),
                )
            except psycopg.errors.UniqueViolation:
                raise HTTPException(status_code=409, detail="Имя пользователя или email уже заняты")
    return {
        "access_token": issue_token(user["id"]),
        "token_type": "bearer",
        "user": public_user(user),
        "wallet": {"balance_kopecks": REGISTRATION_BONUS_KOPECKS},
    }


@app.post("/v1/auth/login")
def login(body: LoginRequest):
    with pool.connection() as conn:
        user = conn.execute(
            """SELECT id, account_id, username, email, password_hash, created_at
               FROM users WHERE email = %s""",
            (body.email.lower(),),
        ).fetchone()
    if not user:
        raise HTTPException(status_code=401, detail="Неверный email или пароль")
    try:
        password_hasher.verify(user["password_hash"], body.password)
    except VerifyMismatchError:
        raise HTTPException(status_code=401, detail="Неверный email или пароль")
    return {
        "access_token": issue_token(user["id"]),
        "token_type": "bearer",
        "user": public_user(user),
    }


@app.get("/v1/me")
def me(user: User):
    return {"user": public_user(user)}


@app.get("/v1/recipients/search")
def search_recipients(user: User, q: str = Query(min_length=3, max_length=32)):
    query = q.strip()
    if not query:
        return {"items": []}
    with pool.connection() as conn:
        rows = conn.execute(
            """SELECT account_id, username FROM users
               WHERE id <> %s AND (account_id = %s OR username ILIKE %s)
               ORDER BY CASE WHEN account_id = %s THEN 0 ELSE 1 END, username
               LIMIT 10""",
            (user["id"], query, query + "%", query),
        ).fetchall()
    return {"items": [{"account_id": row["account_id"], "username": row["username"]} for row in rows]}


@app.get("/v1/wallet")
def wallet(user: User):
    with pool.connection() as conn:
        row = conn.execute(
            "SELECT balance_kopecks, updated_at FROM wallets WHERE user_id = %s",
            (user["id"],),
        ).fetchone()
    return {
        "account_id": user["account_id"],
        "currency": "VIRTUAL_RUB",
        "balance_kopecks": row["balance_kopecks"],
        "updated_at": row["updated_at"].isoformat(),
    }

class CasinoWithdrawRequest(BaseModel):
    amount_kopecks: int = Field(gt=0, le=MAX_AMOUNT_KOPECKS)
    request_key: str = Field(min_length=16, max_length=100, pattern=r"^[a-zA-Z0-9_-]+$")


class CasinoDepositCreateRequest(BaseModel):
    amount_kopecks: int = Field(gt=0, le=MAX_AMOUNT_KOPECKS)


@app.get("/v1/casino/wallet")
def casino_wallet(user: User):
    with pool.connection() as conn:
        conn.execute(
            "INSERT INTO casino_wallets(user_id, balance_kopecks) VALUES (%s, 0) ON CONFLICT (user_id) DO NOTHING",
            (user["id"],),
        )
        row = conn.execute(
            "SELECT balance_kopecks, updated_at FROM casino_wallets WHERE user_id = %s",
            (user["id"],),
        ).fetchone()
    return {
        "currency": "VIRTUAL_RUB",
        "balance_kopecks": row["balance_kopecks"],
        "updated_at": row["updated_at"].isoformat(),
    }


@app.post("/v1/casino/deposit-requests", status_code=201)
def create_casino_deposit_request(body: CasinoDepositCreateRequest, user: User):
    with pool.connection() as conn:
        with conn.transaction():
            conn.execute(
                "INSERT INTO casino_wallets(user_id, balance_kopecks) VALUES (%s, 0) ON CONFLICT (user_id) DO NOTHING",
                (user["id"],),
            )
            # Lock the per-user casino wallet row so simultaneous requests cannot
            # both observe an empty pending-request set and create duplicates.
            conn.execute(
                "SELECT user_id FROM casino_wallets WHERE user_id = %s FOR UPDATE",
                (user["id"],),
            )
            existing = conn.execute(
                """SELECT id FROM casino_deposit_requests
                   WHERE user_id = %s AND status = 'pending' AND expires_at > NOW()
                   ORDER BY created_at DESC LIMIT 1 FOR UPDATE""",
                (user["id"],),
            ).fetchone()
            if existing:
                raise HTTPException(status_code=409, detail="У тебя уже есть ожидающий запрос. Подтверди или отклони его в NEON WALLET.")
            approval_nonce = secrets.token_urlsafe(32)
            row = conn.execute(
                """INSERT INTO casino_deposit_requests(user_id, amount_kopecks, approval_nonce)
                   VALUES (%s, %s, %s)
                   RETURNING id, amount_kopecks, status, created_at, expires_at""",
                (user["id"], body.amount_kopecks, approval_nonce),
            ).fetchone()
    return {
        "request_id": str(row["id"]),
        "amount_kopecks": row["amount_kopecks"],
        "status": row["status"],
        "created_at": row["created_at"].isoformat(),
        "expires_at": row["expires_at"].isoformat(),
        "message": "Открой NEON WALLET и подтверди запрос на перевод.",
    }


@app.get("/v1/casino/deposit-requests/pending")
def pending_casino_deposits(user: User):
    with pool.connection() as conn:
        conn.execute(
            """UPDATE casino_deposit_requests SET status = 'expired', processed_at = NOW()
               WHERE user_id = %s AND status = 'pending' AND expires_at <= NOW()""",
            (user["id"],),
        )
        rows = conn.execute(
            """SELECT id, amount_kopecks, status, created_at, expires_at, approval_nonce
               FROM casino_deposit_requests
               WHERE user_id = %s AND status = 'pending' AND expires_at > NOW()
               ORDER BY created_at ASC""",
            (user["id"],),
        ).fetchall()
    return {"items": [{
        "request_id": str(row["id"]),
        "amount_kopecks": row["amount_kopecks"],
        "status": row["status"],
        "created_at": row["created_at"].isoformat(),
        "expires_at": row["expires_at"].isoformat(),
        "approval_challenge": row["approval_nonce"],
        "sender": "NEON CASINO",
    } for row in rows]}


@app.get("/v1/casino/deposit-requests/{request_id}")
def get_casino_deposit_request(request_id: str, user: User):
    with pool.connection() as conn:
        row = conn.execute(
            """SELECT id, amount_kopecks, status, created_at, expires_at, processed_at
               FROM casino_deposit_requests WHERE id = %s::uuid AND user_id = %s""",
            (request_id, user["id"]),
        ).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="Запрос на пополнение не найден")
    return {
        "request_id": str(row["id"]),
        "amount_kopecks": row["amount_kopecks"],
        "status": row["status"],
        "created_at": row["created_at"].isoformat(),
        "expires_at": row["expires_at"].isoformat(),
        "processed_at": row["processed_at"].isoformat() if row["processed_at"] else None,
    }



class CrashStartRequest(BaseModel):
    bet_kopecks: int = Field(gt=0, le=MAX_AMOUNT_KOPECKS)


def crash_multiplier_for_elapsed(started_at: datetime) -> float:
    elapsed = max(0.0, (datetime.now(timezone.utc) - started_at).total_seconds())
    return min(100.0, math.exp((elapsed / 12.0) * math.log(2.0)))


def create_crash_point() -> float:
    # Server-only crash point with a 1% edge and a 100x cap.
    roll = secrets.randbelow(10_000_000)
    value = min(100.0, max(1.0, (0.99 * 10_000_000) / (10_000_000 - roll)))
    return math.floor(value * 100) / 100


def crash_round_payload(row: dict, now_multiplier: float | None = None) -> dict:
    multiplier = now_multiplier if now_multiplier is not None else float(row["crash_multiplier"])
    return {
        "round_id": str(row["id"]),
        "status": row["status"],
        "bet_kopecks": row["bet_kopecks"],
        "current_multiplier": round(multiplier, 2),
        "final_multiplier": float(row["cashout_multiplier"]) if row["cashout_multiplier"] is not None else (float(row["crash_multiplier"]) if row["status"] == "crashed" else None),
        "payout_kopecks": row["payout_kopecks"],
        "started_at": row["started_at"].isoformat(),
        "finished_at": row["finished_at"].isoformat() if row["finished_at"] else None,
    }


@app.post("/v1/casino/crash/start", status_code=201)
def start_crash_round(body: CrashStartRequest, user: User):
    with pool.connection() as conn:
        with conn.transaction():
            conn.execute(
                "INSERT INTO casino_wallets(user_id, balance_kopecks) VALUES (%s, 0) ON CONFLICT (user_id) DO NOTHING",
                (user["id"],),
            )
            wallet = conn.execute(
                "SELECT balance_kopecks FROM casino_wallets WHERE user_id = %s FOR UPDATE",
                (user["id"],),
            ).fetchone()
            active = conn.execute(
                "SELECT id FROM casino_crash_rounds WHERE user_id = %s AND status = 'active'",
                (user["id"],),
            ).fetchone()
            if active:
                raise HTTPException(status_code=409, detail="У тебя уже идёт раунд CRASH")
            active_mines = conn.execute(
                "SELECT id FROM casino_mines_rounds WHERE user_id = %s AND status = 'active'",
                (user["id"],),
            ).fetchone()
            if active_mines:
                raise HTTPException(status_code=409, detail="Сначала заверши активный раунд MINES")
            active_ladder = conn.execute(
                "SELECT id FROM casino_ladder_rounds WHERE user_id = %s AND status = 'active'",
                (user["id"],),
            ).fetchone()
            if active_ladder:
                raise HTTPException(status_code=409, detail="Сначала заверши активную ЛЕСЕНКУ")
            active_blackjack = conn.execute(
                "SELECT id FROM casino_blackjack_rounds WHERE user_id = %s AND status = 'active'",
                (user["id"],),
            ).fetchone()
            if active_blackjack:
                raise HTTPException(status_code=409, detail="Сначала заверши активный BLACKJACK")
            active_extended = conn.execute(
                "SELECT id FROM casino_extended_rounds WHERE user_id = %s AND status = 'active' LIMIT 1",
                (user["id"],),
            ).fetchone()
            if active_extended:
                raise HTTPException(status_code=409, detail="Сначала заверши активную игру")
            if wallet["balance_kopecks"] < body.bet_kopecks:
                raise HTTPException(status_code=409, detail="Недостаточно средств на балансе казино")
            conn.execute(
                "UPDATE casino_wallets SET balance_kopecks = balance_kopecks - %s, updated_at = NOW() WHERE user_id = %s",
                (body.bet_kopecks, user["id"]),
            )
            row = conn.execute(
                """INSERT INTO casino_crash_rounds(user_id, bet_kopecks, crash_multiplier)
                   VALUES (%s, %s, %s)
                   RETURNING id, user_id, bet_kopecks, crash_multiplier, status,
                             started_at, finished_at, cashout_multiplier, payout_kopecks""",
                (user["id"], body.bet_kopecks, create_crash_point()),
            ).fetchone()
    return {
        "round_id": str(row["id"]),
        "status": "active",
        "bet_kopecks": row["bet_kopecks"],
        "current_multiplier": 1.00,
        "started_at": row["started_at"].isoformat(),
        "message": "Раунд начался",
    }



@app.get("/v1/casino/crash-active")
def get_active_crash_round(user: User):
    with pool.connection() as conn:
        with conn.transaction():
            row = conn.execute(
                """SELECT id, user_id, bet_kopecks, crash_multiplier, status, started_at,
                          finished_at, cashout_multiplier, payout_kopecks
                   FROM casino_crash_rounds WHERE user_id = %s AND status = 'active'
                   ORDER BY started_at DESC LIMIT 1 FOR UPDATE""",
                (user["id"],),
            ).fetchone()
            if not row:
                return {"round": None}
            current = crash_multiplier_for_elapsed(row["started_at"])
            if current >= float(row["crash_multiplier"]):
                row = conn.execute(
                    """UPDATE casino_crash_rounds SET status = 'crashed', finished_at = NOW()
                       WHERE id = %s RETURNING id, user_id, bet_kopecks, crash_multiplier, status,
                         started_at, finished_at, cashout_multiplier, payout_kopecks""",
                    (row["id"],),
                ).fetchone()
                return {"round": crash_round_payload(row)}
            return {"round": crash_round_payload(row, current)}


@app.get("/v1/casino/crash/{round_id}")
def get_crash_round(round_id: str, user: User):
    with pool.connection() as conn:
        with conn.transaction():
            row = conn.execute(
                """SELECT id, user_id, bet_kopecks, crash_multiplier, status, started_at,
                          finished_at, cashout_multiplier, payout_kopecks
                   FROM casino_crash_rounds WHERE id = %s::uuid AND user_id = %s FOR UPDATE""",
                (round_id, user["id"]),
            ).fetchone()
            if not row:
                raise HTTPException(status_code=404, detail="Раунд CRASH не найден")
            current = crash_multiplier_for_elapsed(row["started_at"])
            if row["status"] == "active" and current >= float(row["crash_multiplier"]):
                row = conn.execute(
                    """UPDATE casino_crash_rounds SET status = 'crashed', finished_at = NOW()
                       WHERE id = %s RETURNING id, user_id, bet_kopecks, crash_multiplier, status,
                         started_at, finished_at, cashout_multiplier, payout_kopecks""",
                    (row["id"],),
                ).fetchone()
            elif row["status"] == "active":
                return crash_round_payload(row, current)
    return crash_round_payload(row)


@app.post("/v1/casino/crash/{round_id}/cashout")
def cashout_crash_round(round_id: str, user: User):
    with pool.connection() as conn:
        with conn.transaction():
            row = conn.execute(
                """SELECT id, user_id, bet_kopecks, crash_multiplier, status, started_at,
                          finished_at, cashout_multiplier, payout_kopecks
                   FROM casino_crash_rounds WHERE id = %s::uuid AND user_id = %s FOR UPDATE""",
                (round_id, user["id"]),
            ).fetchone()
            if not row:
                raise HTTPException(status_code=404, detail="Раунд CRASH не найден")
            if row["status"] != "active":
                raise HTTPException(status_code=409, detail="Раунд уже завершён")
            current = crash_multiplier_for_elapsed(row["started_at"])
            if current >= float(row["crash_multiplier"]):
                row = conn.execute(
                    """UPDATE casino_crash_rounds SET status = 'crashed', finished_at = NOW()
                       WHERE id = %s RETURNING id, user_id, bet_kopecks, crash_multiplier, status,
                         started_at, finished_at, cashout_multiplier, payout_kopecks""",
                    (row["id"],),
                ).fetchone()
                result = crash_round_payload(row)
                result["message"] = "Не успел забрать — раунд завершился"
            else:
                multiplier = math.floor(current * 100) / 100
                payout = int(row["bet_kopecks"] * multiplier)
                conn.execute(
                    "UPDATE casino_wallets SET balance_kopecks = balance_kopecks + %s, updated_at = NOW() WHERE user_id = %s",
                    (payout, user["id"]),
                )
                row = conn.execute(
                    """UPDATE casino_crash_rounds SET status = 'cashed_out', finished_at = NOW(),
                         cashout_multiplier = %s, payout_kopecks = %s
                       WHERE id = %s RETURNING id, user_id, bet_kopecks, crash_multiplier, status,
                         started_at, finished_at, cashout_multiplier, payout_kopecks""",
                    (multiplier, payout, row["id"]),
                ).fetchone()
                result = crash_round_payload(row)
                result["message"] = "Выигрыш зачислен на баланс казино"
    return result


@app.get("/v1/casino/crash-history")
def crash_history(user: User, limit: int = 8):
    limit = max(1, min(limit, 30))
    with pool.connection() as conn:
        rows = conn.execute(
            """SELECT id, bet_kopecks, status, crash_multiplier, cashout_multiplier,
                      payout_kopecks, started_at
               FROM casino_crash_rounds WHERE user_id = %s
               ORDER BY started_at DESC LIMIT %s""",
            (user["id"], limit),
        ).fetchall()
    return {"items": [{
        "round_id": str(row["id"]),
        "status": row["status"],
        "bet_kopecks": row["bet_kopecks"],
        "final_multiplier": float(row["cashout_multiplier"]) if row["status"] == "cashed_out" else float(row["crash_multiplier"]),
        "payout_kopecks": row["payout_kopecks"],
        "started_at": row["started_at"].isoformat(),
    } for row in rows]}




class InstantGameRequest(BaseModel):
    game: str = Field(pattern=r"^(dice|hilo|baccarat|tower)$")
    bet_kopecks: int = Field(gt=0, le=MAX_AMOUNT_KOPECKS)
    choice: str = Field(min_length=1, max_length=16)
    request_key: str = Field(min_length=16, max_length=64, pattern=r"^[a-zA-Z0-9_-]+$")


class PlinkoDropRequest(BaseModel):
    bet_kopecks: int = Field(gt=0, le=MAX_AMOUNT_KOPECKS)
    request_key: str = Field(min_length=16, max_length=64, pattern=r"^[a-zA-Z0-9_-]+$")


PLINKO_MULTIPLIERS = [8.00, 4.00, 2.00, 1.40, 1.10, 0.80, 0.50, 0.80, 1.10, 1.40, 2.00, 4.00, 8.00]


class MinesStartRequest(BaseModel):
    bet_kopecks: int = Field(gt=0, le=MAX_AMOUNT_KOPECKS)
    mine_count: int = Field(ge=1, le=24)


class MinesPickRequest(BaseModel):
    cell: int = Field(ge=0, le=24)


def mines_multiplier(mine_count: int, opened_count: int) -> float:
    if opened_count <= 0:
        return 1.0
    survival = 1.0
    for index in range(opened_count):
        survival *= (25 - mine_count - index) / (25 - index)
    return math.floor((0.99 / survival) * 100) / 100


def mines_round_payload(row: dict, reveal: bool = False) -> dict:
    opened = [int(value) for value in (row["opened_cells"] or [])]
    payload = {
        "round_id": str(row["id"]),
        "status": row["status"],
        "bet_kopecks": row["bet_kopecks"],
        "mine_count": row["mine_count"],
        "opened_cells": opened,
        "safe_count": len(opened),
        "multiplier": mines_multiplier(row["mine_count"], len(opened)),
        "payout_kopecks": row["payout_kopecks"],
        "started_at": row["started_at"].isoformat(),
        "finished_at": row["finished_at"].isoformat() if row["finished_at"] else None,
    }
    if reveal:
        payload["mine_cells"] = [int(value) for value in row["mine_cells"]]
    return payload


@app.post("/v1/casino/mines/start", status_code=201)
def start_mines_round(body: MinesStartRequest, user: User):
    cells = list(range(25))
    mine_cells = secrets.SystemRandom().sample(cells, body.mine_count)
    with pool.connection() as conn:
        with conn.transaction():
            conn.execute(
                "INSERT INTO casino_wallets(user_id, balance_kopecks) VALUES (%s, 0) ON CONFLICT (user_id) DO NOTHING",
                (user["id"],),
            )
            wallet = conn.execute(
                "SELECT balance_kopecks FROM casino_wallets WHERE user_id = %s FOR UPDATE",
                (user["id"],),
            ).fetchone()
            active_crash = conn.execute(
                "SELECT id FROM casino_crash_rounds WHERE user_id = %s AND status = 'active'",
                (user["id"],),
            ).fetchone()
            active_mines = conn.execute(
                "SELECT id FROM casino_mines_rounds WHERE user_id = %s AND status = 'active'",
                (user["id"],),
            ).fetchone()
            active_ladder = conn.execute(
                "SELECT id FROM casino_ladder_rounds WHERE user_id = %s AND status = 'active'",
                (user["id"],),
            ).fetchone()
            active_blackjack = conn.execute(
                "SELECT id FROM casino_blackjack_rounds WHERE user_id = %s AND status = 'active'",
                (user["id"],),
            ).fetchone()
            active_extended = conn.execute(
                "SELECT id FROM casino_extended_rounds WHERE user_id = %s AND status = 'active' LIMIT 1",
                (user["id"],),
            ).fetchone()
            if active_crash or active_mines or active_ladder or active_blackjack or active_extended:
                raise HTTPException(status_code=409, detail="Сначала заверши активную игру")
            if wallet["balance_kopecks"] < body.bet_kopecks:
                raise HTTPException(status_code=409, detail="Недостаточно средств на балансе казино")
            conn.execute(
                "UPDATE casino_wallets SET balance_kopecks = balance_kopecks - %s, updated_at = NOW() WHERE user_id = %s",
                (body.bet_kopecks, user["id"]),
            )
            row = conn.execute(
                """INSERT INTO casino_mines_rounds(user_id, bet_kopecks, mine_count, mine_cells)
                   VALUES (%s, %s, %s, %s)
                   RETURNING id, user_id, bet_kopecks, mine_count, mine_cells, opened_cells,
                             status, payout_kopecks, started_at, finished_at""",
                (user["id"], body.bet_kopecks, body.mine_count, mine_cells),
            ).fetchone()
    return mines_round_payload(row)


@app.get("/v1/casino/mines-active")
def get_active_mines_round(user: User):
    with pool.connection() as conn:
        row = conn.execute(
            """SELECT id, user_id, bet_kopecks, mine_count, mine_cells, opened_cells,
                      status, payout_kopecks, started_at, finished_at
               FROM casino_mines_rounds WHERE user_id = %s AND status = 'active'
               ORDER BY started_at DESC LIMIT 1""",
            (user["id"],),
        ).fetchone()
    return {"round": mines_round_payload(row) if row else None}


@app.post("/v1/casino/mines/{round_id}/pick")
def pick_mines_cell(round_id: str, body: MinesPickRequest, user: User):
    with pool.connection() as conn:
        with conn.transaction():
            row = conn.execute(
                """SELECT id, user_id, bet_kopecks, mine_count, mine_cells, opened_cells,
                          status, payout_kopecks, started_at, finished_at
                   FROM casino_mines_rounds WHERE id = %s::uuid AND user_id = %s FOR UPDATE""",
                (round_id, user["id"]),
            ).fetchone()
            if not row:
                raise HTTPException(status_code=404, detail="Раунд MINES не найден")
            if row["status"] != "active":
                raise HTTPException(status_code=409, detail="Раунд уже завершён")
            opened = [int(value) for value in (row["opened_cells"] or [])]
            if body.cell in opened:
                raise HTTPException(status_code=409, detail="Эта клетка уже открыта")
            mines = [int(value) for value in row["mine_cells"]]
            if body.cell in mines:
                row = conn.execute(
                    """UPDATE casino_mines_rounds SET status = 'lost', finished_at = NOW()
                       WHERE id = %s
                       RETURNING id, user_id, bet_kopecks, mine_count, mine_cells, opened_cells,
                                 status, payout_kopecks, started_at, finished_at""",
                    (row["id"],),
                ).fetchone()
                return mines_round_payload(row, reveal=True)
            opened.append(body.cell)
            status_value = "active"
            payout = 0
            if len(opened) == 25 - row["mine_count"]:
                multiplier = mines_multiplier(row["mine_count"], len(opened))
                payout = int(row["bet_kopecks"] * multiplier)
                status_value = "won"
                conn.execute(
                    "UPDATE casino_wallets SET balance_kopecks = balance_kopecks + %s, updated_at = NOW() WHERE user_id = %s",
                    (payout, user["id"]),
                )
            row = conn.execute(
                """UPDATE casino_mines_rounds
                   SET opened_cells = %s, status = %s, payout_kopecks = %s,
                       finished_at = CASE WHEN %s <> 'active' THEN NOW() ELSE NULL END
                   WHERE id = %s
                   RETURNING id, user_id, bet_kopecks, mine_count, mine_cells, opened_cells,
                             status, payout_kopecks, started_at, finished_at""",
                (opened, status_value, payout, status_value, row["id"]),
            ).fetchone()
    return mines_round_payload(row, reveal=(row["status"] != "active"))


@app.post("/v1/casino/mines/{round_id}/cashout")
def cashout_mines_round(round_id: str, user: User):
    with pool.connection() as conn:
        with conn.transaction():
            row = conn.execute(
                """SELECT id, user_id, bet_kopecks, mine_count, mine_cells, opened_cells,
                          status, payout_kopecks, started_at, finished_at
                   FROM casino_mines_rounds WHERE id = %s::uuid AND user_id = %s FOR UPDATE""",
                (round_id, user["id"]),
            ).fetchone()
            if not row:
                raise HTTPException(status_code=404, detail="Раунд MINES не найден")
            if row["status"] != "active":
                raise HTTPException(status_code=409, detail="Раунд уже завершён")
            opened_count = len(row["opened_cells"] or [])
            if opened_count <= 0:
                raise HTTPException(status_code=409, detail="Открой хотя бы одну безопасную клетку")
            multiplier = mines_multiplier(row["mine_count"], opened_count)
            payout = int(row["bet_kopecks"] * multiplier)
            conn.execute(
                "UPDATE casino_wallets SET balance_kopecks = balance_kopecks + %s, updated_at = NOW() WHERE user_id = %s",
                (payout, user["id"]),
            )
            row = conn.execute(
                """UPDATE casino_mines_rounds
                   SET status = 'cashed_out', payout_kopecks = %s, finished_at = NOW()
                   WHERE id = %s
                   RETURNING id, user_id, bet_kopecks, mine_count, mine_cells, opened_cells,
                             status, payout_kopecks, started_at, finished_at""",
                (payout, row["id"]),
            ).fetchone()
    return mines_round_payload(row, reveal=True)


@app.get("/v1/casino/mines-history")
def mines_history(user: User, limit: int = 10):
    limit = max(1, min(limit, 30))
    with pool.connection() as conn:
        rows = conn.execute(
            """SELECT id, bet_kopecks, mine_count, opened_cells, mine_cells, status,
                      payout_kopecks, started_at
               FROM casino_mines_rounds WHERE user_id = %s
               ORDER BY started_at DESC LIMIT %s""",
            (user["id"], limit),
        ).fetchall()
    return {"items": [{
        "round_id": str(row["id"]),
        "status": row["status"],
        "bet_kopecks": row["bet_kopecks"],
        "mine_count": row["mine_count"],
        "safe_count": len(row["opened_cells"] or []),
        "payout_kopecks": row["payout_kopecks"],
        "started_at": row["started_at"].isoformat(),
    } for row in rows]}


class LadderStartRequest(BaseModel):
    bet_kopecks: int = Field(gt=0, le=MAX_AMOUNT_KOPECKS)


class LadderPickRequest(BaseModel):
    step: int = Field(ge=0, le=7)
    side: int = Field(ge=0, le=1)


def ladder_multiplier(steps: int) -> float:
    if steps <= 0:
        return 1.0
    return math.floor((1.98 ** steps) * 100) / 100


def ladder_round_payload(row: dict, reveal: bool = False) -> dict:
    payload = {
        "round_id": str(row["id"]),
        "status": row["status"],
        "bet_kopecks": row["bet_kopecks"],
        "reached_steps": row["reached_steps"],
        "total_steps": 8,
        "multiplier": ladder_multiplier(row["reached_steps"]),
        "payout_kopecks": row["payout_kopecks"],
        "started_at": row["started_at"].isoformat(),
        "finished_at": row["finished_at"].isoformat() if row["finished_at"] else None,
    }
    if reveal:
        payload["safe_sides"] = [int(value) for value in row["safe_sides"]]
    return payload


@app.post("/v1/casino/ladder/start", status_code=201)
def start_ladder_round(body: LadderStartRequest, user: User):
    safe_sides = [secrets.randbelow(2) for _ in range(8)]
    with pool.connection() as conn:
        with conn.transaction():
            conn.execute(
                "INSERT INTO casino_wallets(user_id, balance_kopecks) VALUES (%s, 0) ON CONFLICT (user_id) DO NOTHING",
                (user["id"],),
            )
            wallet = conn.execute(
                "SELECT balance_kopecks FROM casino_wallets WHERE user_id = %s FOR UPDATE",
                (user["id"],),
            ).fetchone()
            active_crash = conn.execute(
                "SELECT id FROM casino_crash_rounds WHERE user_id = %s AND status = 'active'",
                (user["id"],),
            ).fetchone()
            active_mines = conn.execute(
                "SELECT id FROM casino_mines_rounds WHERE user_id = %s AND status = 'active'",
                (user["id"],),
            ).fetchone()
            active_ladder = conn.execute(
                "SELECT id FROM casino_ladder_rounds WHERE user_id = %s AND status = 'active'",
                (user["id"],),
            ).fetchone()
            active_blackjack = conn.execute(
                "SELECT id FROM casino_blackjack_rounds WHERE user_id = %s AND status = 'active'",
                (user["id"],),
            ).fetchone()
            if active_crash or active_mines or active_ladder or active_blackjack:
                raise HTTPException(status_code=409, detail="Сначала заверши активную игру")
            if wallet["balance_kopecks"] < body.bet_kopecks:
                raise HTTPException(status_code=409, detail="Недостаточно средств на балансе казино")
            conn.execute(
                "UPDATE casino_wallets SET balance_kopecks = balance_kopecks - %s, updated_at = NOW() WHERE user_id = %s",
                (body.bet_kopecks, user["id"]),
            )
            row = conn.execute(
                """INSERT INTO casino_ladder_rounds(user_id, bet_kopecks, safe_sides)
                   VALUES (%s, %s, %s)
                   RETURNING id, user_id, bet_kopecks, safe_sides, reached_steps, status,
                             payout_kopecks, started_at, finished_at""",
                (user["id"], body.bet_kopecks, safe_sides),
            ).fetchone()
    return ladder_round_payload(row)


@app.get("/v1/casino/ladder-active")
def get_active_ladder_round(user: User):
    with pool.connection() as conn:
        row = conn.execute(
            """SELECT id, user_id, bet_kopecks, safe_sides, reached_steps, status,
                      payout_kopecks, started_at, finished_at
               FROM casino_ladder_rounds WHERE user_id = %s AND status = 'active'
               ORDER BY started_at DESC LIMIT 1""",
            (user["id"],),
        ).fetchone()
    return {"round": ladder_round_payload(row) if row else None}


@app.post("/v1/casino/ladder/{round_id}/pick")
def pick_ladder_step(round_id: str, body: LadderPickRequest, user: User):
    with pool.connection() as conn:
        with conn.transaction():
            row = conn.execute(
                """SELECT id, user_id, bet_kopecks, safe_sides, reached_steps, status,
                          payout_kopecks, started_at, finished_at
                   FROM casino_ladder_rounds WHERE id = %s::uuid AND user_id = %s FOR UPDATE""",
                (round_id, user["id"]),
            ).fetchone()
            if not row:
                raise HTTPException(status_code=404, detail="Раунд ЛЕСЕНКА не найден")
            if row["status"] != "active":
                raise HTTPException(status_code=409, detail="Раунд уже завершён")
            if body.step != row["reached_steps"]:
                raise HTTPException(status_code=409, detail="Сначала выбери текущую ступень")
            if body.side != int(row["safe_sides"][body.step]):
                row = conn.execute(
                    """UPDATE casino_ladder_rounds SET status = 'lost', finished_at = NOW()
                       WHERE id = %s
                       RETURNING id, user_id, bet_kopecks, safe_sides, reached_steps, status,
                                 payout_kopecks, started_at, finished_at""",
                    (row["id"],),
                ).fetchone()
                return ladder_round_payload(row, reveal=True)
            reached = row["reached_steps"] + 1
            payout = 0
            status_value = "active"
            if reached == 8:
                payout = int(row["bet_kopecks"] * ladder_multiplier(reached))
                status_value = "won"
                conn.execute(
                    "UPDATE casino_wallets SET balance_kopecks = balance_kopecks + %s, updated_at = NOW() WHERE user_id = %s",
                    (payout, user["id"]),
                )
            row = conn.execute(
                """UPDATE casino_ladder_rounds
                   SET reached_steps = %s, status = %s, payout_kopecks = %s,
                       finished_at = CASE WHEN %s <> 'active' THEN NOW() ELSE NULL END
                   WHERE id = %s
                   RETURNING id, user_id, bet_kopecks, safe_sides, reached_steps, status,
                             payout_kopecks, started_at, finished_at""",
                (reached, status_value, payout, status_value, row["id"]),
            ).fetchone()
    return ladder_round_payload(row, reveal=(row["status"] != "active"))


@app.post("/v1/casino/ladder/{round_id}/cashout")
def cashout_ladder_round(round_id: str, user: User):
    with pool.connection() as conn:
        with conn.transaction():
            row = conn.execute(
                """SELECT id, user_id, bet_kopecks, safe_sides, reached_steps, status,
                          payout_kopecks, started_at, finished_at
                   FROM casino_ladder_rounds WHERE id = %s::uuid AND user_id = %s FOR UPDATE""",
                (round_id, user["id"]),
            ).fetchone()
            if not row:
                raise HTTPException(status_code=404, detail="Раунд ЛЕСЕНКА не найден")
            if row["status"] != "active":
                raise HTTPException(status_code=409, detail="Раунд уже завершён")
            if row["reached_steps"] <= 0:
                raise HTTPException(status_code=409, detail="Поднимись хотя бы на одну ступень")
            payout = int(row["bet_kopecks"] * ladder_multiplier(row["reached_steps"]))
            conn.execute(
                "UPDATE casino_wallets SET balance_kopecks = balance_kopecks + %s, updated_at = NOW() WHERE user_id = %s",
                (payout, user["id"]),
            )
            row = conn.execute(
                """UPDATE casino_ladder_rounds
                   SET status = 'cashed_out', payout_kopecks = %s, finished_at = NOW()
                   WHERE id = %s
                   RETURNING id, user_id, bet_kopecks, safe_sides, reached_steps, status,
                             payout_kopecks, started_at, finished_at""",
                (payout, row["id"]),
            ).fetchone()
    return ladder_round_payload(row, reveal=True)


@app.get("/v1/casino/ladder-history")
def ladder_history(user: User, limit: int = 10):
    limit = max(1, min(limit, 30))
    with pool.connection() as conn:
        rows = conn.execute(
            """SELECT id, bet_kopecks, reached_steps, status, payout_kopecks, started_at
               FROM casino_ladder_rounds WHERE user_id = %s
               ORDER BY started_at DESC LIMIT %s""",
            (user["id"], limit),
        ).fetchall()
    return {"items": [{
        "round_id": str(row["id"]), "status": row["status"],
        "bet_kopecks": row["bet_kopecks"], "reached_steps": row["reached_steps"],
        "multiplier": ladder_multiplier(row["reached_steps"]),
        "payout_kopecks": row["payout_kopecks"],
        "started_at": row["started_at"].isoformat(),
    } for row in rows]}





class BlackjackStartRequest(BaseModel):
    bet_kopecks: int = Field(gt=0, le=MAX_AMOUNT_KOPECKS)


class BlackjackActionRequest(BaseModel):
    action: str = Field(pattern=r"^(hit|stand|double)$")


def blackjack_deck() -> list[dict]:
    ranks = ["2", "3", "4", "5", "6", "7", "8", "9", "10", "J", "Q", "K", "A"]
    suits = ["♠", "♥", "♦", "♣"]
    deck = [{"rank": rank, "suit": suit} for _ in range(6) for suit in suits for rank in ranks]
    secrets.SystemRandom().shuffle(deck)
    return deck


def blackjack_score(cards: list[dict]) -> tuple[int, bool]:
    total, aces = 0, 0
    for card in cards:
        rank = card["rank"]
        if rank == "A":
            total += 11
            aces += 1
        elif rank in ("K", "Q", "J"):
            total += 10
        else:
            total += int(rank)
    while total > 21 and aces:
        total -= 10
        aces -= 1
    return total, aces > 0


def blackjack_natural(cards: list[dict]) -> bool:
    return len(cards) == 2 and blackjack_score(cards)[0] == 21


def blackjack_draw(deck: list[dict], index: int) -> tuple[dict, int]:
    if index >= len(deck):
        raise HTTPException(status_code=409, detail="Колода закончилась — начни новый раунд")
    return deck[index], index + 1


def blackjack_payload(row: dict, reveal: bool = False) -> dict:
    player = row["player_cards"] or []
    dealer = row["dealer_cards"] or []
    return {
        "round_id": str(row["id"]), "status": row["status"],
        "bet_kopecks": row["bet_kopecks"], "doubled": bool(row["doubled"]),
        "player_cards": player, "dealer_cards": dealer if reveal else dealer[:1],
        "dealer_hidden": not reveal, "player_value": blackjack_score(player)[0],
        "dealer_value": blackjack_score(dealer)[0] if reveal else None,
        "payout_kopecks": row["payout_kopecks"],
        "started_at": row["started_at"].isoformat(),
        "finished_at": row["finished_at"].isoformat() if row["finished_at"] else None,
    }


def blackjack_settle(conn, row: dict, result: str, payout: int) -> dict:
    if payout:
        conn.execute(
            "UPDATE casino_wallets SET balance_kopecks = balance_kopecks + %s, updated_at = NOW() WHERE user_id = %s",
            (payout, row["user_id"]),
        )
    return conn.execute(
        """UPDATE casino_blackjack_rounds SET status = %s, payout_kopecks = %s, finished_at = NOW()
           WHERE id = %s
           RETURNING id, user_id, bet_kopecks, doubled, player_cards, dealer_cards,
                     status, payout_kopecks, started_at, finished_at""",
        (result, payout, row["id"]),
    ).fetchone()


@app.post("/v1/casino/blackjack/start", status_code=201)
def start_blackjack_round(body: BlackjackStartRequest, user: User):
    deck = blackjack_deck()
    player, dealer, index = [], [], 0
    for target in (player, dealer, player, dealer):
        card, index = blackjack_draw(deck, index)
        target.append(card)
    player_nat, dealer_nat = blackjack_natural(player), blackjack_natural(dealer)
    result, payout = "active", 0
    if player_nat and dealer_nat:
        result, payout = "push", body.bet_kopecks * 2
    elif player_nat:
        result, payout = "blackjack", body.bet_kopecks * 5 // 2
    elif dealer_nat:
        result = "lost"

    with pool.connection() as conn:
        with conn.transaction():
            conn.execute(
                "INSERT INTO casino_wallets(user_id, balance_kopecks) VALUES (%s, 0) ON CONFLICT (user_id) DO NOTHING",
                (user["id"],),
            )
            wallet = conn.execute(
                "SELECT balance_kopecks FROM casino_wallets WHERE user_id = %s FOR UPDATE",
                (user["id"],),
            ).fetchone()
            for table, game in [
                ("casino_crash_rounds", "CRASH"), ("casino_mines_rounds", "MINES"),
                ("casino_ladder_rounds", "ЛЕСЕНКА"), ("casino_blackjack_rounds", "BLACKJACK")
            ]:
                active = conn.execute(
                    f"SELECT id FROM {table} WHERE user_id = %s AND status = 'active'",
                    (user["id"],),
                ).fetchone()
                if active:
                    raise HTTPException(status_code=409, detail=f"Сначала заверши активную игру: {game}")
            if wallet["balance_kopecks"] < body.bet_kopecks:
                raise HTTPException(status_code=409, detail="Недостаточно средств на балансе казино")
            conn.execute(
                "UPDATE casino_wallets SET balance_kopecks = balance_kopecks - %s, updated_at = NOW() WHERE user_id = %s",
                (body.bet_kopecks, user["id"]),
            )
            row = conn.execute(
                """INSERT INTO casino_blackjack_rounds(
                       user_id, bet_kopecks, deck, deck_index, player_cards, dealer_cards, status, payout_kopecks
                   ) VALUES (%s, %s, %s::jsonb, %s, %s::jsonb, %s::jsonb, %s, %s)
                   RETURNING id, user_id, bet_kopecks, doubled, player_cards, dealer_cards,
                             status, payout_kopecks, started_at, finished_at""",
                (user["id"], body.bet_kopecks, json.dumps(deck), index,
                 json.dumps(player), json.dumps(dealer), result, payout),
            ).fetchone()
            if payout:
                conn.execute(
                    "UPDATE casino_wallets SET balance_kopecks = balance_kopecks + %s, updated_at = NOW() WHERE user_id = %s",
                    (payout, user["id"]),
                )
    return blackjack_payload(row, reveal=(result != "active"))


@app.get("/v1/casino/blackjack-active")
def get_active_blackjack_round(user: User):
    with pool.connection() as conn:
        row = conn.execute(
            """SELECT id, user_id, bet_kopecks, deck, deck_index, player_cards, dealer_cards,
                      doubled, status, payout_kopecks, started_at, finished_at
               FROM casino_blackjack_rounds WHERE user_id = %s AND status = 'active'
               ORDER BY started_at DESC LIMIT 1""",
            (user["id"],),
        ).fetchone()
    return {"round": blackjack_payload(row) if row else None}


@app.post("/v1/casino/blackjack/{round_id}/action")
def blackjack_action(round_id: str, body: BlackjackActionRequest, user: User):
    with pool.connection() as conn:
        with conn.transaction():
            row = conn.execute(
                """SELECT id, user_id, bet_kopecks, deck, deck_index, player_cards, dealer_cards,
                          doubled, status, payout_kopecks, started_at, finished_at
                   FROM casino_blackjack_rounds WHERE id = %s::uuid AND user_id = %s FOR UPDATE""",
                (round_id, user["id"]),
            ).fetchone()
            if not row:
                raise HTTPException(status_code=404, detail="Раунд BLACKJACK не найден")
            if row["status"] != "active":
                raise HTTPException(status_code=409, detail="Раунд уже завершён")
            deck, index = row["deck"], row["deck_index"]
            player, dealer = row["player_cards"], row["dealer_cards"]
            bet, action = row["bet_kopecks"], body.action
            doubled = bool(row["doubled"])

            if action == "double":
                if len(player) != 2 or doubled:
                    raise HTTPException(status_code=409, detail="Удвоение доступно только на первых двух картах")
                wallet = conn.execute(
                    "SELECT balance_kopecks FROM casino_wallets WHERE user_id = %s FOR UPDATE",
                    (user["id"],),
                ).fetchone()
                if wallet["balance_kopecks"] < bet:
                    raise HTTPException(status_code=409, detail="Недостаточно средств для удвоения")
                conn.execute(
                    "UPDATE casino_wallets SET balance_kopecks = balance_kopecks - %s, updated_at = NOW() WHERE user_id = %s",
                    (bet, user["id"]),
                )
                bet *= 2
                doubled = True
                card, index = blackjack_draw(deck, index)
                player = player + [card]
                if blackjack_score(player)[0] > 21:
                    updated = conn.execute(
                        """UPDATE casino_blackjack_rounds SET bet_kopecks = %s, deck_index = %s,
                               player_cards = %s::jsonb, doubled = TRUE, status = 'lost', finished_at = NOW()
                           WHERE id = %s
                           RETURNING id, user_id, bet_kopecks, doubled, player_cards, dealer_cards,
                                     status, payout_kopecks, started_at, finished_at""",
                        (bet, index, json.dumps(player), row["id"]),
                    ).fetchone()
                    return blackjack_payload(updated, reveal=True)
                action = "stand"
            elif action == "hit":
                card, index = blackjack_draw(deck, index)
                player = player + [card]
                if blackjack_score(player)[0] > 21:
                    updated = conn.execute(
                        """UPDATE casino_blackjack_rounds SET deck_index = %s, player_cards = %s::jsonb,
                               status = 'lost', finished_at = NOW()
                           WHERE id = %s
                           RETURNING id, user_id, bet_kopecks, doubled, player_cards, dealer_cards,
                                     status, payout_kopecks, started_at, finished_at""",
                        (index, json.dumps(player), row["id"]),
                    ).fetchone()
                    return blackjack_payload(updated, reveal=True)
                updated = conn.execute(
                    """UPDATE casino_blackjack_rounds SET deck_index = %s, player_cards = %s::jsonb
                       WHERE id = %s
                       RETURNING id, user_id, bet_kopecks, doubled, player_cards, dealer_cards,
                                 status, payout_kopecks, started_at, finished_at""",
                    (index, json.dumps(player), row["id"]),
                ).fetchone()
                return blackjack_payload(updated)

            while blackjack_score(dealer)[0] < 17:
                card, index = blackjack_draw(deck, index)
                dealer = dealer + [card]
            pv, dv = blackjack_score(player)[0], blackjack_score(dealer)[0]
            if dv > 21 or pv > dv:
                result, payout = "won", bet * 2
            elif pv == dv:
                result, payout = "push", bet
            else:
                result, payout = "lost", 0
            updated = conn.execute(
                """UPDATE casino_blackjack_rounds SET bet_kopecks = %s, deck_index = %s,
                       player_cards = %s::jsonb, dealer_cards = %s::jsonb, doubled = %s
                   WHERE id = %s
                   RETURNING id, user_id, bet_kopecks, doubled, player_cards, dealer_cards,
                             status, payout_kopecks, started_at, finished_at""",
                (bet, index, json.dumps(player), json.dumps(dealer), doubled, row["id"]),
            ).fetchone()
            updated = blackjack_settle(conn, updated, result, payout)
    return blackjack_payload(updated, reveal=True)


@app.get("/v1/casino/blackjack-history")
def blackjack_history(user: User, limit: int = 10):
    limit = max(1, min(limit, 30))
    with pool.connection() as conn:
        rows = conn.execute(
            """SELECT id, bet_kopecks, status, payout_kopecks, started_at
               FROM casino_blackjack_rounds WHERE user_id = %s
               ORDER BY started_at DESC LIMIT %s""",
            (user["id"], limit),
        ).fetchall()
    return {"items": [{
        "round_id": str(row["id"]), "status": row["status"],
        "bet_kopecks": row["bet_kopecks"], "payout_kopecks": row["payout_kopecks"],
        "started_at": row["started_at"].isoformat(),
    } for row in rows]}



class RouletteBetRequest(BaseModel):
    selection: str = Field(pattern=r"^(number|color|parity|half|dozen|column)$")
    value: str = Field(min_length=1, max_length=8)
    amount_kopecks: int = Field(gt=0, le=MAX_AMOUNT_KOPECKS)


class RouletteSpinRequest(BaseModel):
    bets: list[RouletteBetRequest] = Field(min_length=1, max_length=36)
    request_key: str = Field(min_length=16, max_length=64, pattern=r"^[a-zA-Z0-9-]+$")


ROULETTE_RED_NUMBERS = {1, 3, 5, 7, 9, 12, 14, 16, 18, 19, 21, 23, 25, 27, 30, 32, 34, 36}


def roulette_bet_wins(bet: RouletteBetRequest, number: int) -> tuple[bool, int]:
    selection, value = bet.selection, bet.value
    if selection == "number":
        if not value.isdigit() or not 0 <= int(value) <= 36:
            raise HTTPException(status_code=422, detail="Некорректное число рулетки")
        return int(value) == number, 36
    if selection == "color":
        if value not in ("red", "black"):
            raise HTTPException(status_code=422, detail="Некорректный цвет")
        return number != 0 and ((number in ROULETTE_RED_NUMBERS) == (value == "red")), 2
    if selection == "parity":
        if value not in ("odd", "even"):
            raise HTTPException(status_code=422, detail="Некорректная чётность")
        return number != 0 and (("odd" if number % 2 else "even") == value), 2
    if selection == "half":
        if value not in ("low", "high"):
            raise HTTPException(status_code=422, detail="Некорректный диапазон")
        return (1 <= number <= 18 if value == "low" else 19 <= number <= 36), 2
    if selection in ("dozen", "column"):
        if value not in ("1", "2", "3"):
            raise HTTPException(status_code=422, detail="Некорректная дюжина или колонка")
        target = int(value)
        actual = ((number - 1) // 12 + 1) if selection == "dozen" and number else (((number - 1) % 3 + 1) if number else 0)
        return number != 0 and actual == target, 3
    raise HTTPException(status_code=422, detail="Неизвестный тип ставки")


@app.post("/v1/casino/roulette/spin", status_code=201)
def spin_roulette(body: RouletteSpinRequest, user: User):
    total_bet = sum(bet.amount_kopecks for bet in body.bets)
    if total_bet > MAX_AMOUNT_KOPECKS:
        raise HTTPException(status_code=422, detail="Общая сумма ставок не может превышать 1 000 000 000 ₽")
    stored_bets = [bet.model_dump() for bet in body.bets]
    with pool.connection() as conn:
        with conn.transaction():
            conn.execute(
                "INSERT INTO casino_wallets(user_id, balance_kopecks) VALUES (%s, 0) ON CONFLICT (user_id) DO NOTHING",
                (user["id"],),
            )
            wallet = conn.execute(
                "SELECT balance_kopecks FROM casino_wallets WHERE user_id = %s FOR UPDATE",
                (user["id"],),
            ).fetchone()
            # A retried HTTP request returns the original spin and never charges twice.
            previous = conn.execute(
                """SELECT id, bets, winning_number, total_bet_kopecks, payout_kopecks, created_at
                   FROM casino_roulette_rounds WHERE user_id = %s AND request_key = %s""",
                (user["id"], body.request_key),
            ).fetchone()
            if previous:
                previous_bets = previous["bets"]
                if isinstance(previous_bets, str):
                    previous_bets = json.loads(previous_bets)
                if previous_bets != stored_bets:
                    raise HTTPException(status_code=409, detail="Ключ рулетки уже использован с другими ставками")
                n = previous["winning_number"]
                color = "green" if n == 0 else ("red" if n in ROULETTE_RED_NUMBERS else "black")
                return {
                    "round_id": str(previous["id"]), "winning_number": n, "color": color,
                    "total_bet_kopecks": previous["total_bet_kopecks"],
                    "payout_kopecks": previous["payout_kopecks"],
                    "net_kopecks": previous["payout_kopecks"] - previous["total_bet_kopecks"],
                    "created_at": previous["created_at"].isoformat()
                }
            for table, game in [
                ("casino_crash_rounds", "CRASH"), ("casino_mines_rounds", "MINES"),
                ("casino_ladder_rounds", "ЛЕСЕНКА"), ("casino_blackjack_rounds", "BLACKJACK")
            ]:
                active = conn.execute(
                    f"SELECT id FROM {table} WHERE user_id = %s AND status = 'active'",
                    (user["id"],),
                ).fetchone()
                if active:
                    raise HTTPException(status_code=409, detail=f"Сначала заверши активную игру: {game}")
            if wallet["balance_kopecks"] < total_bet:
                raise HTTPException(status_code=409, detail="Недостаточно средств на балансе казино")
            winning_number = secrets.randbelow(37)
            payout = 0
            for bet in body.bets:
                won, odds = roulette_bet_wins(bet, winning_number)
                if won:
                    payout += bet.amount_kopecks * odds
            # Maximum theoretical return: 1,000,000,000 ₽ × 36 for a straight-up number.
            if payout > 3_600_000_000_000:
                raise HTTPException(status_code=422, detail="Потенциальная выплата превышает системный предел")
            conn.execute(
                "UPDATE casino_wallets SET balance_kopecks = balance_kopecks - %s + %s, updated_at = NOW() WHERE user_id = %s",
                (total_bet, payout, user["id"]),
            )
            row = conn.execute(
                """INSERT INTO casino_roulette_rounds(user_id, bets, request_key, winning_number, total_bet_kopecks, payout_kopecks)
                   VALUES (%s, %s::jsonb, %s, %s, %s, %s)
                   RETURNING id, created_at""",
                (user["id"], json.dumps(stored_bets), body.request_key, winning_number, total_bet, payout),
            ).fetchone()
    color = "green" if winning_number == 0 else ("red" if winning_number in ROULETTE_RED_NUMBERS else "black")
    return {
        "round_id": str(row["id"]), "winning_number": winning_number, "color": color,
        "total_bet_kopecks": total_bet, "payout_kopecks": payout,
        "net_kopecks": payout - total_bet, "created_at": row["created_at"].isoformat()
    }




def baccarat_card_value(rank: int) -> int:
    return 0 if rank >= 10 else rank


def draw_baccarat_hand() -> list[int]:
    return [secrets.randbelow(13) + 1 for _ in range(2)]


def baccarat_total(cards: list[int]) -> int:
    return sum(baccarat_card_value(card) for card in cards) % 10


def resolve_baccarat() -> dict:
    player = draw_baccarat_hand()
    banker = draw_baccarat_hand()
    player_total, banker_total = baccarat_total(player), baccarat_total(banker)
    if player_total not in (8, 9) and banker_total not in (8, 9):
        player_third = None
        if player_total <= 5:
            player_third = secrets.randbelow(13) + 1
            player.append(player_third)
            player_total = baccarat_total(player)
        if player_third is None:
            if banker_total <= 5:
                banker.append(secrets.randbelow(13) + 1)
        elif banker_total <= 2:
            banker.append(secrets.randbelow(13) + 1)
        elif banker_total == 3 and baccarat_card_value(player_third) != 8:
            banker.append(secrets.randbelow(13) + 1)
        elif banker_total == 4 and 2 <= baccarat_card_value(player_third) <= 7:
            banker.append(secrets.randbelow(13) + 1)
        elif banker_total == 5 and 4 <= baccarat_card_value(player_third) <= 7:
            banker.append(secrets.randbelow(13) + 1)
        elif banker_total == 6 and 6 <= baccarat_card_value(player_third) <= 7:
            banker.append(secrets.randbelow(13) + 1)
        banker_total = baccarat_total(banker)
    winner = "tie" if player_total == banker_total else ("player" if player_total > banker_total else "banker")
    return {"player_cards": player, "banker_cards": banker,
            "player_total": player_total, "banker_total": banker_total, "winner": winner}


@app.post("/v1/casino/instant/play", status_code=201)
def play_instant_game(body: InstantGameRequest, user: User):
    allowed = {
        "dice": {"over", "under"},
        "hilo": {"higher", "lower"},
        "baccarat": {"player", "banker", "tie"},
        "tower": {"1", "2", "3", "4", "5"},
    }
    if body.choice not in allowed[body.game]:
        raise HTTPException(status_code=422, detail="Некорректный выбор для этой игры")
    with pool.connection() as conn:
        with conn.transaction():
            conn.execute(
                "INSERT INTO casino_wallets(user_id, balance_kopecks) VALUES (%s, 0) ON CONFLICT (user_id) DO NOTHING",
                (user["id"],),
            )
            wallet = conn.execute(
                "SELECT balance_kopecks FROM casino_wallets WHERE user_id = %s FOR UPDATE",
                (user["id"],),
            ).fetchone()
            previous = conn.execute(
                """SELECT game, choice, bet_kopecks, result, won, multiplier, payout_kopecks, created_at
                   FROM casino_instant_rounds WHERE user_id = %s AND request_key = %s""",
                (user["id"], body.request_key),
            ).fetchone()
            if previous:
                if previous["game"] != body.game or previous["choice"] != body.choice or previous["bet_kopecks"] != body.bet_kopecks:
                    raise HTTPException(status_code=409, detail="Ключ раунда уже использован с другими параметрами")
                return {
                    "game": previous["game"], "choice": previous["choice"],
                    "bet_kopecks": previous["bet_kopecks"], "result": previous["result"],
                    "won": previous["won"], "multiplier": float(previous["multiplier"]),
                    "payout_kopecks": previous["payout_kopecks"],
                    "balance_kopecks": int(wallet["balance_kopecks"]),
                    "created_at": previous["created_at"].isoformat(), "replayed": True,
                }
            if int(wallet["balance_kopecks"]) < body.bet_kopecks:
                raise HTTPException(status_code=409, detail="Недостаточно средств на балансе казино")

            result: dict
            multiplier = 0.0
            won = False
            if body.game == "dice":
                roll = secrets.randbelow(100) + 1
                won = roll > 50 if body.choice == "over" else roll <= 50
                multiplier = 1.94
                result = {"roll": roll, "range": "1–100", "winning_side": "over" if roll > 50 else "under"}
            elif body.game == "hilo":
                ranks = [secrets.randbelow(13) + 2, secrets.randbelow(13) + 2]
                won = ranks[1] > ranks[0] if body.choice == "higher" else ranks[1] < ranks[0]
                multiplier = 1.94
                labels = {11:"J", 12:"Q", 13:"K", 14:"A"}
                result = {"first_card": labels.get(ranks[0], str(ranks[0])),
                          "second_card": labels.get(ranks[1], str(ranks[1])),
                          "first_value": ranks[0], "second_value": ranks[1], "tie": ranks[0] == ranks[1]}
            elif body.game == "baccarat":
                baccarat = resolve_baccarat()
                won = baccarat["winner"] == body.choice
                multiplier = {"player": 2.0, "banker": 1.95, "tie": 8.0}[body.choice]
                result = baccarat
            else:
                floors = int(body.choice)
                chance = 0.48 ** floors
                safe = secrets.randbelow(10_000) < int(chance * 10_000)
                won = safe
                multiplier = 0.96 / chance
                result = {"floors": floors, "safe_floors": floors if safe else secrets.randbelow(floors),
                          "fallen_on": None if safe else "trap", "success_chance_percent": round(chance * 100, 2)}

            payout = int(body.bet_kopecks * multiplier) if won else 0
            new_balance = int(wallet["balance_kopecks"]) - body.bet_kopecks + payout
            conn.execute(
                "UPDATE casino_wallets SET balance_kopecks = %s, updated_at = NOW() WHERE user_id = %s",
                (new_balance, user["id"]),
            )
            conn.execute(
                """INSERT INTO casino_instant_rounds
                   (user_id, request_key, game, choice, bet_kopecks, result, won, multiplier, payout_kopecks)
                   VALUES (%s, %s, %s, %s, %s, %s::jsonb, %s, %s, %s)""",
                (user["id"], body.request_key, body.game, body.choice, body.bet_kopecks,
                 json.dumps(result), won, multiplier if won else 0, payout),
            )
    return {
        "game": body.game, "choice": body.choice, "bet_kopecks": body.bet_kopecks,
        "result": result, "won": won, "multiplier": round(multiplier, 4) if won else 0,
        "payout_kopecks": payout, "net_kopecks": payout - body.bet_kopecks,
        "balance_kopecks": new_balance, "replayed": False,
    }


@app.post("/v1/casino/plinko/drop", status_code=201)
def drop_plinko_ball(body: PlinkoDropRequest, user: User):
    # The complete result and wallet movement are decided atomically on the server.
    with pool.connection() as conn:
        with conn.transaction():
            conn.execute(
                "INSERT INTO casino_wallets(user_id, balance_kopecks) VALUES (%s, 0) ON CONFLICT (user_id) DO NOTHING",
                (user["id"],),
            )
            wallet = conn.execute(
                "SELECT balance_kopecks FROM casino_wallets WHERE user_id = %s FOR UPDATE",
                (user["id"],),
            ).fetchone()

            # Idempotency protects against a repeated request after a dropped connection.
            previous = conn.execute(
                """SELECT id, path, bucket, multiplier, bet_kopecks, payout_kopecks, created_at
                   FROM casino_plinko_rounds WHERE user_id = %s AND request_key = %s""",
                (user["id"], body.request_key),
            ).fetchone()
            if previous:
                if previous["bet_kopecks"] != body.bet_kopecks:
                    raise HTTPException(status_code=409, detail="Ключ броска уже использован с другой ставкой")
                return {
                    "round_id": str(previous["id"]),
                    "path": [int(move) for move in previous["path"]],
                    "bucket": previous["bucket"],
                    "multiplier": float(previous["multiplier"]),
                    "bet_kopecks": previous["bet_kopecks"],
                    "payout_kopecks": previous["payout_kopecks"],
                    "created_at": previous["created_at"].isoformat(),
                }

            for table, game in [
                ("casino_crash_rounds", "CRASH"),
                ("casino_mines_rounds", "MINES"),
                ("casino_ladder_rounds", "ЛЕСЕНКА"),
                ("casino_blackjack_rounds", "BLACKJACK"),
            ]:
                active = conn.execute(
                    f"SELECT id FROM {table} WHERE user_id = %s AND status = 'active'",
                    (user["id"],),
                ).fetchone()
                if active:
                    raise HTTPException(status_code=409, detail=f"Сначала заверши активную игру: {game}")

            if wallet["balance_kopecks"] < body.bet_kopecks:
                raise HTTPException(status_code=409, detail="Недостаточно средств на балансе казино")

            path = [secrets.randbelow(2) for _ in range(12)]
            bucket = sum(path)
            multiplier = PLINKO_MULTIPLIERS[bucket]
            payout = int(body.bet_kopecks * multiplier)

            conn.execute(
                """UPDATE casino_wallets
                   SET balance_kopecks = balance_kopecks - %s + %s, updated_at = NOW()
                   WHERE user_id = %s""",
                (body.bet_kopecks, payout, user["id"]),
            )
            row = conn.execute(
                """INSERT INTO casino_plinko_rounds
                   (user_id, request_key, bet_kopecks, path, bucket, multiplier, payout_kopecks)
                   VALUES (%s, %s, %s, %s, %s, %s, %s)
                   RETURNING id, path, bucket, multiplier, bet_kopecks, payout_kopecks, created_at""",
                (user["id"], body.request_key, body.bet_kopecks, path, bucket, multiplier, payout),
            ).fetchone()

    return {
        "round_id": str(row["id"]),
        "path": [int(move) for move in row["path"]],
        "bucket": row["bucket"],
        "multiplier": float(row["multiplier"]),
        "bet_kopecks": row["bet_kopecks"],
        "payout_kopecks": row["payout_kopecks"],
        "created_at": row["created_at"].isoformat(),
    }


@app.get("/v1/casino/plinko-history")
def plinko_history(user: User, limit: int = 12):
    limit = max(1, min(limit, 30))
    with pool.connection() as conn:
        rows = conn.execute(
            """SELECT id, bet_kopecks, bucket, multiplier, payout_kopecks, created_at
               FROM casino_plinko_rounds
               WHERE user_id = %s ORDER BY created_at DESC LIMIT %s""",
            (user["id"], limit),
        ).fetchall()
    return {"items": [{
        "round_id": str(row["id"]),
        "bet_kopecks": row["bet_kopecks"],
        "bucket": row["bucket"],
        "multiplier": float(row["multiplier"]),
        "payout_kopecks": row["payout_kopecks"],
        "created_at": row["created_at"].isoformat(),
    } for row in rows]}


@app.get("/v1/casino/roulette-history")
def roulette_history(user: User, limit: int = 12):
    limit = max(1, min(limit, 30))
    with pool.connection() as conn:
        rows = conn.execute(
            """SELECT winning_number, total_bet_kopecks, payout_kopecks, created_at
               FROM casino_roulette_rounds
               WHERE user_id = %s ORDER BY created_at DESC LIMIT %s""",
            (user["id"], limit),
        ).fetchall()
    return {"items": [{
        "winning_number": row["winning_number"],
        "color": "green" if row["winning_number"] == 0 else ("red" if row["winning_number"] in ROULETTE_RED_NUMBERS else "black"),
        "bet_kopecks": row["total_bet_kopecks"],
        "payout_kopecks": row["payout_kopecks"],
        "created_at": row["created_at"].isoformat()
    } for row in rows]}



# NEON player progression. All balances and rewards are virtual credits only.
VIP_LEVELS = [
    {"name": "Bronze", "threshold_kopecks": 0, "next_threshold_kopecks": 10_000_000},
    {"name": "Silver", "threshold_kopecks": 10_000_000, "next_threshold_kopecks": 100_000_000},
    {"name": "Gold", "threshold_kopecks": 100_000_000, "next_threshold_kopecks": 1_000_000_000},
    {"name": "Diamond", "threshold_kopecks": 1_000_000_000, "next_threshold_kopecks": None},
]
DAILY_REWARD_BASE_KOPECKS = 10_000  # 100 virtual RUB; streak scales to 7x.


def casino_progress_totals(conn, user_id: int) -> dict:
    row = conn.execute(
        """SELECT
             COALESCE(SUM(bet_kopecks), 0)::BIGINT AS wagered,
             COALESCE(SUM(payout_kopecks), 0)::BIGINT AS paid,
             COUNT(*)::BIGINT AS rounds
           FROM (
             SELECT bet_kopecks, payout_kopecks FROM casino_crash_rounds WHERE user_id = %s AND status <> 'active'
             UNION ALL SELECT bet_kopecks, payout_kopecks FROM casino_mines_rounds WHERE user_id = %s AND status <> 'active'
             UNION ALL SELECT bet_kopecks, payout_kopecks FROM casino_ladder_rounds WHERE user_id = %s AND status <> 'active'
             UNION ALL SELECT bet_kopecks, payout_kopecks FROM casino_blackjack_rounds WHERE user_id = %s AND status <> 'active'
             UNION ALL SELECT bet_kopecks, payout_kopecks FROM casino_plinko_rounds WHERE user_id = %s
             UNION ALL SELECT total_bet_kopecks AS bet_kopecks, payout_kopecks FROM casino_roulette_rounds WHERE user_id = %s
             UNION ALL SELECT bet_kopecks, payout_kopecks FROM casino_instant_rounds WHERE user_id = %s
           ) rounds""",
        (user_id, user_id, user_id, user_id, user_id, user_id, user_id),
    ).fetchone()
    return {"wagered_kopecks": int(row["wagered"]), "payout_kopecks": int(row["paid"]), "rounds": int(row["rounds"])}


def vip_payload(wagered_kopecks: int) -> dict:
    level_index = 0
    for index, level in enumerate(VIP_LEVELS):
        if wagered_kopecks >= level["threshold_kopecks"]:
            level_index = index
    current = VIP_LEVELS[level_index]
    next_level = VIP_LEVELS[level_index + 1] if level_index + 1 < len(VIP_LEVELS) else None
    if next_level:
        progress = min(100, max(0, (wagered_kopecks - current["threshold_kopecks"]) * 100 // (next_level["threshold_kopecks"] - current["threshold_kopecks"])))
    else:
        progress = 100
    return {
        "level": current["name"],
        "level_index": level_index,
        "wagered_kopecks": wagered_kopecks,
        "next_level": next_level["name"] if next_level else None,
        "next_threshold_kopecks": next_level["threshold_kopecks"] if next_level else None,
        "progress_percent": progress,
        "virtual_only": True,
    }


def daily_bonus_payload(conn, user_id: int, vip_level_index: int = 0) -> dict:
    row = conn.execute(
        """SELECT claim_date, streak, reward_kopecks
           FROM casino_daily_claims WHERE user_id = %s
           ORDER BY claim_date DESC LIMIT 1""",
        (user_id,),
    ).fetchone()
    today = datetime.now(timezone.utc).date()
    if not row:
        streak = 0
        claimed_today = False
        next_reward = DAILY_REWARD_BASE_KOPECKS
    else:
        last_date = row["claim_date"]
        claimed_today = last_date == today
        streak = int(row["streak"]) if claimed_today or last_date == today - timedelta(days=1) else 0
        next_streak = min(7, streak + 1)
        next_reward = DAILY_REWARD_BASE_KOPECKS * next_streak
    vip_bonus_bps = [10_000, 11_000, 12_500, 15_000][max(0, min(3, vip_level_index))]
    next_reward = (next_reward * vip_bonus_bps) // 10_000
    return {
        "vip_bonus_percent": (vip_bonus_bps - 10_000) // 100,
        "claimed_today": claimed_today,
        "streak": streak,
        "next_reward_kopecks": next_reward,
        "next_reward_rubles": next_reward / 100,
        "next_claim_date": (today + timedelta(days=1)).isoformat() if claimed_today else today.isoformat(),
    }


@app.get("/v1/casino/player-center")
def casino_player_center(user: User):
    with pool.connection() as conn:
        totals = casino_progress_totals(conn, user["id"])
        vip = vip_payload(totals["wagered_kopecks"])
        daily = daily_bonus_payload(conn, user["id"], vip["level_index"])
    return {"vip": vip, "daily": daily, "totals": totals}


@app.post("/v1/casino/daily-bonus/claim", status_code=201)
def claim_casino_daily_bonus(user: User):
    today = datetime.now(timezone.utc).date()
    with pool.connection() as conn:
        with conn.transaction():
            conn.execute(
                "INSERT INTO casino_wallets(user_id, balance_kopecks) VALUES (%s, 0) ON CONFLICT (user_id) DO NOTHING",
                (user["id"],),
            )
            wallet = conn.execute(
                "SELECT balance_kopecks FROM casino_wallets WHERE user_id = %s FOR UPDATE",
                (user["id"],),
            ).fetchone()
            last = conn.execute(
                """SELECT claim_date, streak FROM casino_daily_claims
                   WHERE user_id = %s ORDER BY claim_date DESC LIMIT 1""",
                (user["id"],),
            ).fetchone()
            if last and last["claim_date"] == today:
                raise HTTPException(status_code=409, detail="Ежедневный бонус уже получен сегодня")
            streak = min(7, int(last["streak"]) + 1) if last and last["claim_date"] == today - timedelta(days=1) else 1
            totals = casino_progress_totals(conn, user["id"])
            vip = vip_payload(totals["wagered_kopecks"])
            vip_bonus_bps = [10_000, 11_000, 12_500, 15_000][vip["level_index"]]
            reward = (DAILY_REWARD_BASE_KOPECKS * streak * vip_bonus_bps) // 10_000
            conn.execute(
                """INSERT INTO casino_daily_claims(user_id, claim_date, streak, reward_kopecks)
                   VALUES (%s, %s, %s, %s)""",
                (user["id"], today, streak, reward),
            )
            conn.execute(
                """UPDATE casino_wallets SET balance_kopecks = balance_kopecks + %s, updated_at = NOW()
                   WHERE user_id = %s""",
                (reward, user["id"]),
            )
            new_balance = int(wallet["balance_kopecks"]) + reward
    return {
        "status": "claimed",
        "reward_kopecks": reward,
        "reward_rubles": reward / 100,
        "streak": streak,
        "vip_level": vip["level"],
        "vip_bonus_percent": (vip_bonus_bps - 10_000) // 100,
        "balance_kopecks": new_balance,
        "virtual_only": True,
    }


@app.get("/v1/casino/leaderboard")
def casino_leaderboard(user: User, period: str = Query("all", pattern=r"^(all|week|day)$"), limit: int = Query(10, ge=1, le=50)):
    interval = {"day": "1 day", "week": "7 days", "all": None}[period]
    started_filter = "TRUE" if interval is None else "started_at >= NOW() - INTERVAL '" + interval + "'"
    created_filter = "TRUE" if interval is None else "created_at >= NOW() - INTERVAL '" + interval + "'"
    with pool.connection() as conn:
        rows = conn.execute(
            f"""WITH rounds AS (
                SELECT user_id, bet_kopecks, payout_kopecks, started_at AS created_at FROM casino_crash_rounds WHERE status <> 'active' AND {started_filter}
                UNION ALL SELECT user_id, bet_kopecks, payout_kopecks, started_at AS created_at FROM casino_mines_rounds WHERE status <> 'active' AND {started_filter}
                UNION ALL SELECT user_id, bet_kopecks, payout_kopecks, started_at AS created_at FROM casino_ladder_rounds WHERE status <> 'active' AND {started_filter}
                UNION ALL SELECT user_id, bet_kopecks, payout_kopecks, started_at AS created_at FROM casino_blackjack_rounds WHERE status <> 'active' AND {started_filter}
                UNION ALL SELECT user_id, bet_kopecks, payout_kopecks, created_at FROM casino_plinko_rounds WHERE {created_filter}
                UNION ALL SELECT user_id, total_bet_kopecks AS bet_kopecks, payout_kopecks, created_at FROM casino_roulette_rounds WHERE {created_filter}
                UNION ALL SELECT user_id, bet_kopecks, payout_kopecks, created_at FROM casino_instant_rounds WHERE {created_filter}
            )
            SELECT u.account_id, u.username,
                   SUM(r.bet_kopecks)::BIGINT AS wagered_kopecks,
                   SUM(r.payout_kopecks - r.bet_kopecks)::BIGINT AS net_kopecks,
                   COUNT(*)::BIGINT AS rounds
            FROM rounds r JOIN users u ON u.id = r.user_id
            GROUP BY u.id, u.account_id, u.username
            ORDER BY net_kopecks DESC, wagered_kopecks DESC, u.username ASC
            LIMIT %s""",
            (limit,),
        ).fetchall()
    return {"period": period, "items": [
        {"rank": index + 1, "account_id": row["account_id"], "username": row["username"],
         "wagered_kopecks": int(row["wagered_kopecks"]), "net_kopecks": int(row["net_kopecks"]),
         "rounds": int(row["rounds"])}
        for index, row in enumerate(rows)
    ], "virtual_only": True}


class WalletDeviceRegisterRequest(BaseModel):
    device_id: str = Field(min_length=16, max_length=64, pattern=r"^[a-zA-Z0-9-]+$")
    public_key: str = Field(min_length=80, max_length=2000)


class CasinoDepositApprovalRequest(BaseModel):
    device_id: str = Field(min_length=16, max_length=64, pattern=r"^[a-zA-Z0-9-]+$")
    signature: str = Field(min_length=40, max_length=2000)


@app.post("/v1/wallet/devices/register")
def register_wallet_device(body: WalletDeviceRegisterRequest, user: User):
    try:
        public_key_der = base64.b64decode(body.public_key, validate=True)
        public_key = serialization.load_der_public_key(public_key_der)
        if not isinstance(public_key, ec.EllipticCurvePublicKey) or public_key.curve.name != "secp256r1":
            raise ValueError("Unsupported key type")
    except (ValueError, binascii.Error):
        raise HTTPException(status_code=400, detail="Некорректный ключ устройства")
    with pool.connection() as conn:
        with conn.transaction():
            conn.execute(
                """INSERT INTO wallet_devices(user_id, device_id, public_key_der)
                   VALUES (%s, %s, %s)
                   ON CONFLICT (user_id, device_id) DO UPDATE SET
                     public_key_der = EXCLUDED.public_key_der, last_seen_at = NOW()""",
                (user["id"], body.device_id, public_key_der),
            )
    return {"device_id": body.device_id, "registered": True}


@app.post("/v1/casino/deposit-requests/{request_id}/approve")
def approve_casino_deposit(request_id: str, body: CasinoDepositApprovalRequest, user: User):
    with pool.connection() as conn:
        with conn.transaction():
            # Use the same lock order as request creation: casino wallet, then request.
            # This serializes approval against a concurrent attempt to create another request.
            conn.execute(
                "INSERT INTO casino_wallets(user_id, balance_kopecks) VALUES (%s, 0) ON CONFLICT (user_id) DO NOTHING",
                (user["id"],),
            )
            conn.execute(
                "SELECT user_id FROM casino_wallets WHERE user_id = %s FOR UPDATE",
                (user["id"],),
            )
            request_row = conn.execute(
                """SELECT id, amount_kopecks, status, expires_at, approval_nonce
                   FROM casino_deposit_requests
                   WHERE id = %s::uuid AND user_id = %s FOR UPDATE""",
                (request_id, user["id"]),
            ).fetchone()
            if not request_row:
                raise HTTPException(status_code=404, detail="Запрос на пополнение не найден")
            if request_row["status"] != "pending":
                raise HTTPException(status_code=409, detail="Этот запрос уже обработан")
            device = conn.execute(
                """SELECT public_key_der FROM wallet_devices
                   WHERE user_id = %s AND device_id = %s""",
                (user["id"], body.device_id),
            ).fetchone()
            if not device:
                raise HTTPException(status_code=403, detail="Это устройство не зарегистрировано в NEON WALLET")
            signed_message = (
                f"NEON-CASINO-DEPOSIT\n{request_row['id']}\n"
                f"{request_row['amount_kopecks']}\n{request_row['approval_nonce']}"
            )
            try:
                public_key = serialization.load_der_public_key(bytes(device["public_key_der"]))
                signature = base64.b64decode(body.signature, validate=True)
                public_key.verify(signature, signed_message.encode("utf-8"), ec.ECDSA(hashes.SHA256()))
            except (ValueError, binascii.Error, InvalidSignature):
                raise HTTPException(status_code=403, detail="Не удалось проверить подтверждение устройства")
            if request_row["expires_at"] <= datetime.now(timezone.utc):
                conn.execute(
                    "UPDATE casino_deposit_requests SET status = 'expired', processed_at = NOW() WHERE id = %s::uuid",
                    (request_id,),
                )
                result = {"status": "expired"}
            else:
                settings = conn.execute(
                    "SELECT card_frozen FROM wallet_settings WHERE user_id = %s",
                    (user["id"],),
                ).fetchone()
                if settings and settings["card_frozen"]:
                    raise HTTPException(status_code=409, detail="Карта заморожена. Исходящие операции заблокированы.")
                amount = request_row["amount_kopecks"]
                debit = conn.execute(
                    """UPDATE wallets SET balance_kopecks = balance_kopecks - %s, updated_at = NOW()
                       WHERE user_id = %s AND balance_kopecks >= %s RETURNING balance_kopecks""",
                    (amount, user["id"], amount),
                ).fetchone()
                if not debit:
                    raise HTTPException(status_code=409, detail="Недостаточно средств в NEON WALLET")
                casino = conn.execute(
                    """UPDATE casino_wallets SET balance_kopecks = balance_kopecks + %s, updated_at = NOW()
                       WHERE user_id = %s RETURNING balance_kopecks""",
                    (amount, user["id"]),
                ).fetchone()
                tx = conn.execute(
                    """INSERT INTO transactions(id, idempotency_key, sender_user_id,
                       amount_kopecks, kind, description)
                       VALUES (gen_random_uuid(), %s, %s, %s, 'casino_deposit', 'Пополнение NEON CASINO')
                       RETURNING id, created_at""",
                    (f"casino-deposit:{request_id}", user["id"], amount),
                ).fetchone()
                conn.execute(
                    """UPDATE casino_deposit_requests SET status = 'approved',
                       processed_at = NOW(), transaction_id = %s WHERE id = %s::uuid""",
                    (tx["id"], request_id),
                )
                result = {
                    "status": "approved",
                    "transaction_id": str(tx["id"]),
                    "amount_kopecks": amount,
                    "wallet_balance_kopecks": debit["balance_kopecks"],
                    "casino_balance_kopecks": casino["balance_kopecks"],
                    "processed_at": tx["created_at"].isoformat(),
                }
    return result


@app.post("/v1/casino/deposit-requests/{request_id}/reject")
def reject_casino_deposit(request_id: str, user: User):
    with pool.connection() as conn:
        with conn.transaction():
            row = conn.execute(
                """UPDATE casino_deposit_requests SET status = 'rejected', processed_at = NOW()
                   WHERE id = %s::uuid AND user_id = %s AND status = 'pending'
                   RETURNING id""",
                (request_id, user["id"]),
            ).fetchone()
            if not row:
                raise HTTPException(status_code=404, detail="Ожидающий запрос не найден")
    return {"request_id": request_id, "status": "rejected"}



@app.get("/v1/transactions")
def transactions(user: User, limit: int = 50):
    limit = max(1, min(limit, 100))
    with pool.connection() as conn:
        rows = conn.execute(
            """SELECT t.id, t.kind, t.description, t.amount_kopecks, t.created_at,
                      s.account_id AS sender_account_id, s.username AS sender_username,
                      r.account_id AS recipient_account_id, r.username AS recipient_username
               FROM transactions t
               LEFT JOIN users s ON s.id = t.sender_user_id
               LEFT JOIN users r ON r.id = t.recipient_user_id
               WHERE t.sender_user_id = %s OR t.recipient_user_id = %s
               ORDER BY t.created_at DESC LIMIT %s""",
            (user["id"], user["id"], limit),
        ).fetchall()
    return {"items": [{
        "id": str(row["id"]), "kind": row["kind"], "description": row["description"],
        "amount_kopecks": row["amount_kopecks"], "created_at": row["created_at"].isoformat(),
        "sender_account_id": row["sender_account_id"],
        "sender_username": row["sender_username"],
        "recipient_account_id": row["recipient_account_id"],
        "recipient_username": row["recipient_username"],
    } for row in rows]}



@app.post("/v1/casino/withdraw", status_code=201)
def withdraw_casino_balance(
    body: CasinoWithdrawRequest,
    user: User,
):
    # This is an internal transfer of virtual credits between the same user's
    # casino and NEON WALLET balances. No external payment rails are involved.
    idempotency_key = f"casino-withdraw:{user['id']}:{body.request_key}"
    with pool.connection() as conn:
        with conn.transaction():
            existing = conn.execute(
                """SELECT id, amount_kopecks, created_at FROM transactions
                   WHERE idempotency_key = %s""",
                (idempotency_key,),
            ).fetchone()
            if existing:
                casino = conn.execute(
                    "SELECT balance_kopecks FROM casino_wallets WHERE user_id = %s",
                    (user["id"],),
                ).fetchone()
                wallet = conn.execute(
                    "SELECT balance_kopecks FROM wallets WHERE user_id = %s",
                    (user["id"],),
                ).fetchone()
                return {
                    "transaction_id": str(existing["id"]),
                    "status": "completed",
                    "amount_kopecks": existing["amount_kopecks"],
                    "casino_balance_kopecks": casino["balance_kopecks"],
                    "wallet_balance_kopecks": wallet["balance_kopecks"],
                    "created_at": existing["created_at"].isoformat(),
                    "replayed": True,
                }

            conn.execute(
                "INSERT INTO casino_wallets(user_id, balance_kopecks) VALUES (%s, 0) ON CONFLICT (user_id) DO NOTHING",
                (user["id"],),
            )
            # Lock both accounts in a stable order and settle in one transaction.
            casino = conn.execute(
                "SELECT balance_kopecks FROM casino_wallets WHERE user_id = %s FOR UPDATE",
                (user["id"],),
            ).fetchone()
            wallet = conn.execute(
                "SELECT balance_kopecks FROM wallets WHERE user_id = %s FOR UPDATE",
                (user["id"],),
            ).fetchone()
            if not wallet:
                raise HTTPException(status_code=404, detail="Счёт NEON WALLET не найден")
            if casino["balance_kopecks"] < body.amount_kopecks:
                raise HTTPException(status_code=409, detail="Недостаточно средств на балансе казино")

            debit = conn.execute(
                """UPDATE casino_wallets SET balance_kopecks = balance_kopecks - %s,
                   updated_at = NOW() WHERE user_id = %s AND balance_kopecks >= %s
                   RETURNING balance_kopecks""",
                (body.amount_kopecks, user["id"], body.amount_kopecks),
            ).fetchone()
            if not debit:
                raise HTTPException(status_code=409, detail="Недостаточно средств на балансе казино")
            credit = conn.execute(
                """UPDATE wallets SET balance_kopecks = balance_kopecks + %s,
                   updated_at = NOW() WHERE user_id = %s RETURNING balance_kopecks""",
                (body.amount_kopecks, user["id"]),
            ).fetchone()
            tx = conn.execute(
                """INSERT INTO transactions(id, idempotency_key, sender_user_id,
                   amount_kopecks, kind, description)
                   VALUES (gen_random_uuid(), %s, %s, %s, 'casino_withdrawal', 'Вывод из NEON CASINO')
                   RETURNING id, created_at""",
                (idempotency_key, user["id"], body.amount_kopecks),
            ).fetchone()

    return {
        "transaction_id": str(tx["id"]),
        "status": "completed",
        "amount_kopecks": body.amount_kopecks,
        "casino_balance_kopecks": debit["balance_kopecks"],
        "wallet_balance_kopecks": credit["balance_kopecks"],
        "created_at": tx["created_at"].isoformat(),
        "replayed": False,
    }


@app.post("/v1/transfers")
def transfer(
    body: TransferRequest,
    user: User,
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
):
    if not idempotency_key or len(idempotency_key) > 100:
        raise HTTPException(status_code=400, detail="Передайте уникальный Idempotency-Key")
    if body.recipient_account_id == user["account_id"]:
        raise HTTPException(status_code=400, detail="Нельзя перевести средства самому себе")

    with pool.connection() as conn:
        with conn.transaction():
            existing = conn.execute(
                "SELECT id FROM transactions WHERE idempotency_key = %s", (idempotency_key,)
            ).fetchone()
            if existing:
                raise HTTPException(status_code=409, detail="Этот запрос уже был обработан")
            recipient = conn.execute(
                "SELECT id FROM users WHERE account_id = %s", (body.recipient_account_id,)
            ).fetchone()
            if not recipient:
                raise HTTPException(status_code=404, detail="Получатель не найден")

            settings = conn.execute(
                "SELECT card_frozen FROM wallet_settings WHERE user_id = %s", (user["id"],)
            ).fetchone()
            if settings and settings["card_frozen"]:
                raise HTTPException(status_code=409, detail="Карта заморожена. Исходящие операции заблокированы.")

            debit = conn.execute(
                """UPDATE wallets SET balance_kopecks = balance_kopecks - %s, updated_at = NOW()
                   WHERE user_id = %s AND balance_kopecks >= %s RETURNING balance_kopecks""",
                (body.amount_kopecks, user["id"], body.amount_kopecks),
            ).fetchone()
            if not debit:
                raise HTTPException(status_code=409, detail="Недостаточно виртуальных средств")

            conn.execute(
                "UPDATE wallets SET balance_kopecks = balance_kopecks + %s, updated_at = NOW() WHERE user_id = %s",
                (body.amount_kopecks, recipient["id"]),
            )
            tx = conn.execute(
                """INSERT INTO transactions(id, idempotency_key, sender_user_id,
                   recipient_user_id, amount_kopecks, kind, description)
                   VALUES (gen_random_uuid(), %s, %s, %s, %s, 'transfer', %s)
                   RETURNING id, created_at""",
                (idempotency_key, user["id"], recipient["id"], body.amount_kopecks, body.description),
            ).fetchone()

    return {
        "transaction_id": str(tx["id"]),
        "status": "completed",
        "amount_kopecks": body.amount_kopecks,
        "balance_kopecks": debit["balance_kopecks"],
        "created_at": tx["created_at"].isoformat(),
    }


class WalletSettingsRequest(BaseModel):
    card_frozen: bool
    card_limit_kopecks: int = Field(ge=0, le=1_000_000_000)


@app.get("/v1/wallet/settings")
def get_wallet_settings(user: User):
    with pool.connection() as conn:
        conn.execute(
            "INSERT INTO wallet_settings(user_id) VALUES (%s) ON CONFLICT (user_id) DO NOTHING",
            (user["id"],),
        )
        row = conn.execute(
            "SELECT card_frozen, card_limit_kopecks, updated_at FROM wallet_settings WHERE user_id = %s",
            (user["id"],),
        ).fetchone()
    return {
        "card_frozen": row["card_frozen"],
        "card_limit_kopecks": row["card_limit_kopecks"],
        "updated_at": row["updated_at"].isoformat(),
    }


@app.put("/v1/wallet/settings")
def update_wallet_settings(body: WalletSettingsRequest, user: User):
    with pool.connection() as conn:
        row = conn.execute(
            """INSERT INTO wallet_settings(user_id, card_frozen, card_limit_kopecks)
               VALUES (%s, %s, %s)
               ON CONFLICT (user_id) DO UPDATE SET
                 card_frozen = EXCLUDED.card_frozen,
                 card_limit_kopecks = EXCLUDED.card_limit_kopecks,
                 updated_at = NOW()
               RETURNING card_frozen, card_limit_kopecks, updated_at""",
            (user["id"], body.card_frozen, body.card_limit_kopecks),
        ).fetchone()
        conn.commit()
    return {
        "card_frozen": row["card_frozen"],
        "card_limit_kopecks": row["card_limit_kopecks"],
        "updated_at": row["updated_at"].isoformat(),
    }
