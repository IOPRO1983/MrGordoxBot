# -- coding: utf-8 --

import os, sqlite3, hashlib, secrets, logging
from datetime import datetime, timedelta
from typing import Optional

from dotenv import load_dotenv
import telebot
from telebot import types

# ================== ENV / CONFIG ==================
load_dotenv()
BOT_TOKEN    = os.getenv("BOT_TOKEN", "").strip()
BOT_USERNAME = os.getenv("BOT_USERNAME", "MrGordoxBot").strip()
ADMIN_ID     = int(os.getenv("ADMIN_ID", "0") or "0")
DB_PATH      = os.getenv("DB_PATH", "mrgordox.db")

if ":" not in BOT_TOKEN:
    raise ValueError("BOT_TOKEN inválido (debe contener ':'). Revisa .env")

# ====== Parámetros económicos (pruebas) ======
TOKEN_SYMBOL = "MRGODX"
USDC_SYMBOL  = "USDC"

# Oráculo (placeholder listo para futuro)
PRICE_PER_TOKEN_USDC = 0.00005   # precio fijo por defecto
ORACLE_ENABLED_DEFAULT = "0"      # "0"=apagado, "1"=encendido (usará globals['oracle_price'])

# Ciclos y stock
CYCLES = 12
CYCLE_SUPPLY_PER_CYCLE = {"C": 640, "PC": 640, "R": 540}

# ROI por rareza (días)
ROI_DAYS = {"C": 20, "PC": 18, "R": 15}

# Precios de mineros (USDC)
PRICE_MINER = {"C": 5.0, "PC": 15.0, "R": 30.0}

# FREE
FREE_POOL_TOTAL = 1000
FREE_DAILY_USDC = round((PRICE_MINER["C"] / ROI_DAYS["C"]) * 0.5, 2)  # 50% del común
FREE_MAX_DAYS   = 60   # desde la compra (no desde el desbloqueo)
FREE_UNLOCK_REFS = 5
FREE_UNLOCK_BUYERS = 2

# Energía simplificada
ENERGY_C1_PCT = 0.40  # pago 100% USDC
ENERGY_C2_PCT = 0.40  # pago 100% MRG (equivalente en USDC)
GRACE_HOURS   = 48
MINE_COOLDOWN_H = 12.0

# Retiros
WITHDRAW_MIN_USDC = 2.50
WITHDRAW_FEE_PCT  = 0.00  # 0%

# Distribución (ventas + energía)
DISTRIB = [
    ("POOL_REWARDS", 0.55),
    ("LP",           0.20),
    ("TEAM_DEV",     0.20),
    ("MARKETING",    0.03),
    ("BURN",         0.02),
]

# Supply / Dev lock
TOTAL_SUPPLY = 100_000_000_000
DEV_LOCKED   = int(TOTAL_SUPPLY * 0.12)  # 12% bloqueado
DEV_LOCK_MONTHS = 12
DEV_VEST_MONTHS = 6

# ================== LOGGING / BOT ==================
logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s")
log = logging.getLogger("MRG_BOT")
bot = telebot.TeleBot(BOT_TOKEN, parse_mode="HTML")

# ================== DB ==================
def db():
    conn = sqlite3.connect(DB_PATH, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    return conn

def init_db():
    conn = db(); c = conn.cursor()
    c.execute("""
    CREATE TABLE IF NOT EXISTS users(
        uid INTEGER PRIMARY KEY,
        wallet_address TEXT,
        wallet_connected INTEGER DEFAULT 0,
        wallet_last_change TEXT,
        withdraw_block_until TEXT,
        usdc REAL DEFAULT 100.00,
        mrg  REAL DEFAULT 0.00,
        pin_hash TEXT,
        twofa_enabled INTEGER DEFAULT 1
    )""")
    c.execute("""
    CREATE TABLE IF NOT EXISTS miners(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        uid INTEGER NOT NULL,
        rarity TEXT NOT NULL,           -- C, PC, R, FREE
        buy_ts TEXT NOT NULL,
        last_mine_ts TEXT NOT NULL,
        c1_paid INTEGER DEFAULT 0,
        c2_paid INTEGER DEFAULT 0,
        dead INTEGER DEFAULT 0,
        free_unlocked INTEGER DEFAULT 0,
        mined_mrg REAL DEFAULT 0.0,
        FOREIGN KEY(uid) REFERENCES users(uid)
    )""")
    c.execute("""
    CREATE TABLE IF NOT EXISTS referrals(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        referrer_uid INTEGER NOT NULL,
        referred_uid INTEGER NOT NULL,
        referred_bought INTEGER DEFAULT 0
    )""")
    c.execute("""
    CREATE TABLE IF NOT EXISTS globals(
        key TEXT PRIMARY KEY,
        value TEXT
    )""")
    c.execute("""
    CREATE TABLE IF NOT EXISTS otps(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        uid INTEGER NOT NULL,
        purpose TEXT NOT NULL,
        code TEXT NOT NULL,
        expires_at TEXT NOT NULL,
        consumed INTEGER DEFAULT 0
    )""")
    c.execute("""
    CREATE TABLE IF NOT EXISTS audit_log(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        ts TEXT NOT NULL,
        uid INTEGER NOT NULL,
        action TEXT NOT NULL,
        details TEXT
    )""")
    conn.commit()

    # Defaults
    def set_if_missing(k, v):
        c.execute("SELECT value FROM globals WHERE key=?", (k,))
        if not c.fetchone():
            c.execute("INSERT INTO globals(key,value) VALUES(?,?)", (k, str(v)))
    set_if_missing("sim_offset_hours", "0")
    set_if_missing("current_cycle", "1")
    set_if_missing("stock_C", str(CYCLE_SUPPLY_PER_CYCLE["C"]))
    set_if_missing("stock_PC", str(CYCLE_SUPPLY_PER_CYCLE["PC"]))
    set_if_missing("stock_R", str(CYCLE_SUPPLY_PER_CYCLE["R"]))
    set_if_missing("free_pool_remaining", str(FREE_POOL_TOTAL))
    for k in ("MINER_SALES","ENERGY"):
        set_if_missing("dist_totals_"+k, "0.0")
    for name,_ in DISTRIB:
        set_if_missing("dist_b_"+name, "0.0")
    set_if_missing("total_miner_sold", "0")

    # Oráculo (placeholder)
    set_if_missing("oracle_enabled", ORACLE_ENABLED_DEFAULT)
    set_if_missing("oracle_price", str(PRICE_PER_TOKEN_USDC))

    conn.commit(); conn.close()

# ============== HELPERS ==============
def gget(k, default=None):
    conn = db(); c = conn.cursor()
    c.execute("SELECT value FROM globals WHERE key=?", (k,))
    row = c.fetchone(); conn.close()
    return row["value"] if row else default

def gset(k, v):
    conn = db(); c = conn.cursor()
    c.execute("INSERT OR REPLACE INTO globals(key,value) VALUES(?,?)", (k, str(v)))
    conn.commit(); conn.close()

def now_real(): return datetime.utcnow()
def now():
    off = float(gget("sim_offset_hours","0") or "0")
    return now_real() + timedelta(hours=off)

def get_price_usdc_per_token() -> float:
    # Si el oráculo está habilitado en globals, usamos ese precio; si no, el fijo de pruebas
    enabled = gget("oracle_enabled","0")
    if enabled == "1":
        try:
            return float(gget("oracle_price", str(PRICE_PER_TOKEN_USDC)))
        except:
            return PRICE_PER_TOKEN_USDC
    return PRICE_PER_TOKEN_USDC

def usd_to_mrg(usd: float) -> float:
    p = get_price_usdc_per_token()
    return round(usd / p, 2) if p > 0 else 0.0

def mrg_to_usd(mrg: float) -> float:
    p = get_price_usdc_per_token()
    return round(mrg * p, 2)

def fmt_usd(x: float) -> str:
    try: return f"{float(x):.2f}"
    except: return "0.00"

def fmt_mrg(x: float) -> str:
    try: return f"{float(x):.2f}"
    except: return "0.00"

def main_menu():
    kb = types.ReplyKeyboardMarkup(resize_keyboard=True, row_width=2)
    kb.add(
        types.KeyboardButton("🔗 Conectar Wallet"),
        types.KeyboardButton("🛒 Comprar Minero"),
        types.KeyboardButton("🎁 Mis Mineros"),
        types.KeyboardButton("⛏ Minar"),
        types.KeyboardButton("⚡ Energía"),
        types.KeyboardButton("💼 Balance"),
        types.KeyboardButton("👥 Referidos"),
        types.KeyboardButton("ℹ Info"),
    )
    return kb

def safe_handler(fn):
    def wrapper(obj, *a, **kw):
        try:
            return fn(obj, *a, **kw)
        except Exception as e:
            logging.exception(f"Error en {fn.__name__}: {e}")
            try:
                chat_id = getattr(obj, "chat", None) and obj.chat.id
                if not chat_id and hasattr(obj, "message"):
                    chat_id = obj.message.chat.id
                if not chat_id and hasattr(obj, "from_user"):
                    chat_id = obj.from_user.id
                if chat_id:
                    bot.send_message(chat_id, "⚠ Ocurrió un error inesperado.")
            except:
                pass
    return wrapper

def audit(uid: int, action: str, details: Optional[str]):
    try:
        conn = db(); c = conn.cursor()
        c.execute("INSERT INTO audit_log(ts,uid,action,details) VALUES(?,?,?,?)",
                  (now().isoformat(), uid, action, details))
        conn.commit(); conn.close()
    except:
        pass

# ============== USUARIOS / REFERIDOS ==============
def ensure_user(uid: int):
    conn = db(); c = conn.cursor()
    c.execute("SELECT uid FROM users WHERE uid=?", (uid,))
    if not c.fetchone():
        c.execute("INSERT INTO users(uid, wallet_connected, usdc, mrg) VALUES(?,?,?,?)",
                  (uid, 0, 100.00, 0.00))
        conn.commit()
    conn.close()

def get_user(uid: int):
    conn = db(); c = conn.cursor()
    c.execute("SELECT * FROM users WHERE uid=?", (uid,))
    row = c.fetchone(); conn.close()
    return row

def upd_user_wallet(uid: int, addr: str):
    t = now().isoformat()
    conn = db(); c = conn.cursor()
    c.execute("""UPDATE users SET wallet_address=?, wallet_connected=1, wallet_last_change=?, 
                 withdraw_block_until=? WHERE uid=?""",
              (addr, t, (now()+timedelta(hours=24)).isoformat(), uid))
    conn.commit(); conn.close()
    audit(uid, "wallet_change", addr)

def set_user_pin(uid: int, pin_hash: str):
    conn = db(); c = conn.cursor()
    c.execute("UPDATE users SET pin_hash=? WHERE uid=?", (pin_hash, uid))
    conn.commit(); conn.close()
    audit(uid, "pin_set", None)

def valid_pin(uid: int, pin: str) -> bool:
    if not pin or not pin.isdigit() or len(pin) != 4: return False
    h = hashlib.sha256(pin.encode()).hexdigest()
    conn = db(); c = conn.cursor()
    c.execute("SELECT pin_hash FROM users WHERE uid=?", (uid,))
    row = c.fetchone(); conn.close()
    return bool(row and row["pin_hash"] and h == row["pin_hash"])

def add_referral(referrer_uid: int, referred_uid: int):
    conn = db(); c = conn.cursor()
    c.execute("SELECT id FROM referrals WHERE referrer_uid=? AND referred_uid=?",
              (referrer_uid, referred_uid))
    if not c.fetchone():
        c.execute("INSERT INTO referrals(referrer_uid,referred_uid,referred_bought) VALUES(?,?,0)",
                  (referrer_uid, referred_uid))
        conn.commit()
    conn.close()

def mark_buyer(uid: int):
    conn = db(); c = conn.cursor()
    c.execute("SELECT referrer_uid FROM referrals WHERE referred_uid=?", (uid,))
    row = c.fetchone()
    if row:
        c.execute("""UPDATE referrals SET referred_bought=1 
                     WHERE referrer_uid=? AND referred_uid=?""",
                  (row["referrer_uid"], uid))
        conn.commit()
    conn.close()

def referral_stats(uid: int):
    conn = db(); c = conn.cursor()
    c.execute("SELECT COUNT(*) n FROM referrals WHERE referrer_uid=?", (uid,))
    refs = c.fetchone()["n"]
    c.execute("SELECT COUNT(*) n FROM referrals WHERE referrer_uid=? AND referred_bought=1", (uid,))
    buyers = c.fetchone()["n"]
    conn.close()
    return refs, buyers

def qualifies_for_free(uid: int) -> bool:
    conn = db(); c = conn.cursor()
    c.execute("SELECT COUNT(*) n FROM miners WHERE uid=? AND rarity IN ('C','PC','R')", (uid,))
    bought_any = c.fetchone()["n"] > 0
    refs, buyers = referral_stats(uid)
    return bought_any or (refs >= FREE_UNLOCK_REFS and buyers >= FREE_UNLOCK_BUYERS)

# ============== MINEROS ==============
def get_stock():
    return {
        "C":  int(gget("stock_C",  str(CYCLE_SUPPLY_PER_CYCLE["C"]))),
        "PC": int(gget("stock_PC", str(CYCLE_SUPPLY_PER_CYCLE["PC"]))),
        "R":  int(gget("stock_R",  str(CYCLE_SUPPLY_PER_CYCLE["R"]))),
    }

def dec_stock(rz: str) -> bool:
    k = "stock_"+rz
    cur = int(gget(k, "0"))
    if cur <= 0: return False
    gset(k, str(cur-1))
    total = int(gget("total_miner_sold","0"))
    gset("total_miner_sold", str(total+1))
    return True

def miner_daily_usdc(rarity: str) -> float:
    if rarity == "FREE":
        return FREE_DAILY_USDC
    return round(PRICE_MINER[rarity] / ROI_DAYS[rarity], 2)

def energy_costs(rarity: str):
    base = PRICE_MINER["C"] if rarity=="FREE" else PRICE_MINER[rarity]
    c1 = round(base * ENERGY_C1_PCT, 2)  # USDC
    c2 = round(base * ENERGY_C2_PCT, 2)  # USDC (equivalente); se paga en MRG
    return c1, c2

def energy_deadlines(m):
    buy = datetime.fromisoformat(m["buy_ts"])
    rarity = m["rarity"]
    roi = ROI_DAYS["C"] if rarity=="FREE" else ROI_DAYS[rarity]
    d1 = buy + timedelta(days=roi) + timedelta(hours=GRACE_HOURS)
    d2 = buy + timedelta(days=60) + timedelta(hours=GRACE_HOURS)
    return d1, d2

def miner_phase(m):
    rarity = m["rarity"]
    buy    = datetime.fromisoformat(m["buy_ts"])
    days_live = (now() - buy).days
    roi = ROI_DAYS["C"] if rarity=="FREE" else ROI_DAYS[rarity]
    if m["dead"]: return "Finalizado", days_live, roi

    if rarity == "FREE":
        if m["free_unlocked"] == 0:
            return "FREE locked", days_live, roi
        if days_live < FREE_MAX_DAYS:
            return "FREE Active", days_live, roi
        return "Finalizado", days_live, roi

    if days_live < roi:
        return "Pre-ROI", days_live, roi
    if roi <= days_live < 60:
        return ("C1 Active" if m["c1_paid"] else "Need C1"), days_live, roi
    if 60 <= days_live < 60 + roi:
        return ("C2 Active" if m["c2_paid"] else "Need C2"), days_live, roi
    return "Finalizado", days_live, roi

def list_miners(uid: int):
    conn = db(); c = conn.cursor()
    c.execute("SELECT * FROM miners WHERE uid=? ORDER BY id ASC", (uid,))
    rows = c.fetchall(); conn.close()
    return rows

def update_miner_row(m):
    conn = db(); c = conn.cursor()
    c.execute("""UPDATE miners SET last_mine_ts=?, c1_paid=?, c2_paid=?,
                 dead=?, free_unlocked=?, mined_mrg=? WHERE id=?""",
              (m["last_mine_ts"], m["c1_paid"], m["c2_paid"], m["dead"],
               m["free_unlocked"], m["mined_mrg"], m["id"]))
    conn.commit(); conn.close()

def add_miner(uid: int, rarity: str):
    conn = db(); c = conn.cursor()
    ts = now().isoformat()
    last_ts = (now() - timedelta(hours=MINE_COOLDOWN_H)).isoformat()  # listo para minar
    c.execute("""INSERT INTO miners(uid,rarity,buy_ts,last_mine_ts,c1_paid,c2_paid,dead,free_unlocked,mined_mrg)
                 VALUES(?,?,?,?,0,0,0,1,0.0)""", (uid, rarity, ts, last_ts))
    conn.commit(); conn.close()

def create_free_if_pool(uid: int):
    conn = db(); c = conn.cursor()
    c.execute("SELECT value FROM globals WHERE key='free_pool_remaining'")
    remaining = int(c.fetchone()["value"])
    c.execute("SELECT COUNT(*) n FROM miners WHERE uid=? AND rarity='FREE'", (uid,))
    has_free = c.fetchone()["n"] > 0
    if remaining > 0 and not has_free:
        ts = now().isoformat()
        c.execute("""INSERT INTO miners(uid, rarity, buy_ts, last_mine_ts, c1_paid, c2_paid, dead, free_unlocked, mined_mrg)
                     VALUES(?,?,?,?,0,0,0,0,0.0)""", (uid, "FREE", ts, ts))
        c.execute("UPDATE globals SET value=? WHERE key='free_pool_remaining'", (str(remaining-1),))
        conn.commit()
    conn.close()

def kill_if_expired(m):
    phase, days, _ = miner_phase(m)
    if m["rarity"] == "FREE":
        if phase != "Finalizado" and days >= FREE_MAX_DAYS:
            m["dead"] = 1; update_miner_row(m); return "dead_free"
        return None
    d1, d2 = energy_deadlines(m)
    n = now()
    if phase == "Need C1" and n > d1:
        m["dead"] = 1; update_miner_row(m); return "dead_c1"
    if phase == "Need C2" and n > d2:
        m["dead"] = 1; update_miner_row(m); return "dead_c2"
    return None

def can_mine(m):
    phase, _, _ = miner_phase(m)
    if phase in ("Need C1","Need C2","Finalizado","FREE locked"):
        return False, phase
    last = datetime.fromisoformat(m["last_mine_ts"])
    delta_h = (now() - last).total_seconds()/3600.0
    if delta_h < MINE_COOLDOWN_H:
        return False, f"Cooldown: ~{int(MINE_COOLDOWN_H - delta_h)}h"
    return True, "OK"

def mine_one(m, u_row):
    last = datetime.fromisoformat(m["last_mine_ts"])
    delta_h = (now() - last).total_seconds()/3600.0
    if delta_h <= 0:
        m["last_mine_ts"] = now().isoformat(); update_miner_row(m); return 0.0, 0.0

    phase, days, _ = miner_phase(m)
    if phase in ("Need C1","Need C2","Finalizado","FREE locked"):
        m["last_mine_ts"] = now().isoformat(); update_miner_row(m); return 0.0, 0.0
    if m["rarity"]=="FREE" and days >= FREE_MAX_DAYS:
        m["dead"] = 1; update_miner_row(m); return 0.0, 0.0

    daily = miner_daily_usdc(m["rarity"])
    earned_usdc = round(daily * (delta_h/24.0), 2)
    earned_mrg  = usd_to_mrg(earned_usdc)

    # acreditar
    new_mrg = round(float(u_row["mrg"]) + earned_mrg, 2)
    conn = db(); c = conn.cursor()
    c.execute("UPDATE users SET mrg=? WHERE uid=?", (new_mrg, u_row["uid"]))
    m["mined_mrg"]   = round(float(m["mined_mrg"]) + earned_mrg, 2)
    m["last_mine_ts"]= now().isoformat()
    c.execute("UPDATE miners SET mined_mrg=?, last_mine_ts=? WHERE id=?",
              (m["mined_mrg"], m["last_mine_ts"], m["id"]))
    conn.commit(); conn.close()
    return earned_usdc, earned_mrg

# ============== DISTRIBUCIÓN ==============
def apply_distribution(amount_usdc: float, reason_key: str):
    if amount_usdc <= 0: return
    v = float(gget("dist_totals_"+reason_key, "0.0") or "0")
    gset("dist_totals_"+reason_key, str(round(v + amount_usdc, 2)))
    for name, pct in DISTRIB:
        bk = float(gget("dist_b_"+name, "0.0") or "0")
        gset("dist_b_"+name, str(round(bk + amount_usdc*pct, 2)))

# ============== OTP (2FA) ==============
def gen_otp(uid: int, purpose: str, ttl_min=5) -> str:
    code = f"{secrets.randbelow(10**6):06d}"
    exp  = (now()+timedelta(minutes=ttl_min)).isoformat()
    conn = db(); c = conn.cursor()
    c.execute("""INSERT INTO otps(uid,purpose,code,expires_at,consumed)
                 VALUES(?,?,?,?,0)""", (uid, purpose, code, exp))
    conn.commit(); conn.close()
    return code

def verify_otp(uid: int, purpose: str, code: str) -> bool:
    conn = db(); c = conn.cursor()
    c.execute("""SELECT id,expires_at,consumed FROM otps 
                 WHERE uid=? AND purpose=? AND code=? ORDER BY id DESC LIMIT 1""",
              (uid, purpose, code))
    row = c.fetchone()
    if not row:
        conn.close(); return False
    if row["consumed"] == 1:
        conn.close(); return False
    if now() > datetime.fromisoformat(row["expires_at"]):
        conn.close(); return False
    c.execute("UPDATE otps SET consumed=1 WHERE id=?", (row["id"],))
    conn.commit(); conn.close()
    return True

# ================== HANDLERS ==================
@bot.message_handler(commands=["start"])
@safe_handler
def start(m):
    uid = m.from_user.id
    ensure_user(uid)

    # /start <ref_uid>
    parts = m.text.split()
    if len(parts) > 1:
        try:
            ref_uid = int(parts[1])
            if ref_uid != uid:
                add_referral(ref_uid, uid)
        except:
            pass

    # FREE por pool (una vez)
    create_free_if_pool(uid)

    bot.send_message(
        uid,
        f"👋 Bienvenido a <b>{TOKEN_SYMBOL}</b>\n\n"
        f"Precio (pruebas): <b>{fmt_usd(get_price_usdc_per_token())} {USDC_SYMBOL}</b> por {TOKEN_SYMBOL}\n"
        "Elige una opción:",
        reply_markup=main_menu()
    )

# ---------- Wallet ----------
@bot.message_handler(func=lambda m: m.text=="🔗 Conectar Wallet")
@safe_handler
def conectar_wallet(m):
    uid = m.from_user.id
    ensure_user(uid)
    u = get_user(uid)

    addr = u["wallet_address"] or "—"
    block_msg = ""
    if u["withdraw_block_until"]:
        until = datetime.fromisoformat(u["withdraw_block_until"])
        if now() < until:
            rem = until - now()
            horas = int(rem.total_seconds()//3600)
            block_msg = f"\n⛔ Retiros bloqueados por cambio de wallet ~{horas}h restantes."

    sec = "• PIN: " + ("✅ configurado" if u["pin_hash"] else "❌ no configurado (se pedirá al retirar/cambiar wallet)")
    msg = (f"<b>🔗 Wallet</b>\n"
           f"• Dirección (Solana): <code>{addr}</code>\n"
           f"{sec}{block_msg}\n\n"
           f"Saldo demo:\n"
           f"• {fmt_usd(u['usdc'])} {USDC_SYMBOL}\n"
           f"• {fmt_mrg(u['mrg'])} {TOKEN_SYMBOL}")

    kb = types.InlineKeyboardMarkup()
    kb.add(types.InlineKeyboardButton("Cambiar wallet", callback_data="chg_wallet"))
    kb.add(types.InlineKeyboardButton("Retirar a mi wallet", callback_data="wd_wallet"))
    kb.add(types.InlineKeyboardButton("Configurar/Resetear PIN", callback_data="set_pin"))
    bot.send_message(uid, msg, reply_markup=kb)

@bot.callback_query_handler(func=lambda c: c.data in ("set_pin","chg_wallet","wd_wallet"))
@safe_handler
def cb_wallet_actions(call):
    uid = call.from_user.id
    ensure_user(uid)
    if call.data == "set_pin":
        msg = bot.send_message(uid, "Ingresa un <b>PIN de 4 dígitos</b> (esto reemplaza el PIN anterior).")
        bot.register_next_step_handler(msg, save_pin)
    elif call.data == "chg_wallet":
        msg = bot.send_message(uid, "Ingresa tu <b>PIN (4 dígitos)</b> para continuar:")
        bot.register_next_step_handler(msg, flow_wallet_change_pin)
    elif call.data == "wd_wallet":
        u = get_user(uid)
        if not u["wallet_address"]:
            bot.send_message(uid, "Primero configura tu wallet en “Conectar Wallet”.")
            return
        if u["withdraw_block_until"] and now() < datetime.fromisoformat(u["withdraw_block_until"]):
            bot.send_message(uid, "⛔ Retiros bloqueados por cambio de wallet (<24h).")
            return
        msg = bot.send_message(uid, "Ingresa tu <b>PIN (4 dígitos)</b> para continuar:")
        bot.register_next_step_handler(msg, flow_withdraw_wallet_pin)

def save_pin(m):
    uid = m.from_user.id
    ensure_user(uid)
    pin = m.text.strip()
    if not pin.isdigit() or len(pin)!=4:
        bot.send_message(uid, "PIN inválido. Debe ser 4 dígitos.")
        return
    h = hashlib.sha256(pin.encode()).hexdigest()
    set_user_pin(uid, h)
    bot.send_message(uid, "✅ PIN actualizado.")

# --- Cambio de wallet (PIN -> OTP -> nueva dirección)
def flow_wallet_change_pin(m):
    uid = m.from_user.id
    ensure_user(uid)
    pin = m.text.strip()
    if not valid_pin(uid, pin):
        bot.send_message(uid, "PIN incorrecto.")
        return
    code = gen_otp(uid, "wallet_change", ttl_min=5)
    bot.send_message(uid, f"🔐 Código 2FA (OTP): <code>{code}</code> (válido 5 min). Ingresa el código:")
    bot.register_next_step_handler(m, flow_wallet_change_otp)

def flow_wallet_change_otp(m):
    uid = m.from_user.id
    code = m.text.strip()
    if not verify_otp(uid, "wallet_change", code):
        bot.send_message(uid, "OTP inválido o expirado.")
        return
    msg = bot.send_message(uid, "Envía la <b>nueva dirección Solana</b>:")
    bot.register_next_step_handler(msg, flow_wallet_change_save)

def flow_wallet_change_save(m):
    uid = m.from_user.id
    addr = m.text.strip()
    if len(addr) < 10:
        bot.send_message(uid, "Dirección inválida.")
        return
    upd_user_wallet(uid, addr)
    bot.send_message(uid, f"✅ Wallet actualizada: <code>{addr}</code>\n⛔ Retiros bloqueados por 24h.")

# --- Retiro a wallet (PIN -> OTP -> monto) (simulado)
def flow_withdraw_wallet_pin(m):
    uid = m.from_user.id
    pin = m.text.strip()
    if not valid_pin(uid, pin):
        bot.send_message(uid, "PIN incorrecto.")
        return
    code = gen_otp(uid, "withdraw_to_wallet", ttl_min=5)
    bot.send_message(uid, f"🔐 Código 2FA (OTP): <code>{code}</code> (válido 5 min). Ingresa el código:")
    bot.register_next_step_handler(m, flow_withdraw_wallet_otp)

def flow_withdraw_wallet_otp(m):
    uid = m.from_user.id
    code = m.text.strip()
    if not verify_otp(uid, "withdraw_to_wallet", code):
        bot.send_message(uid, "OTP inválido o expirado.")
        return
    msg = bot.send_message(uid, "¿Cuántos <b>MRGODX</b> deseas retirar a tu wallet? (parcial o total)")
    bot.register_next_step_handler(msg, flow_withdraw_wallet_amount)

def flow_withdraw_wallet_amount(m):
    uid = m.from_user.id
    u = get_user(uid)
    try:
        qty = float(m.text.strip())
        if qty <= 0: raise ValueError
    except:
        bot.send_message(uid, "Cantidad inválida.")
        return
    if qty > float(u["mrg"])+1e-9:
        bot.send_message(uid, "No tienes tantos MRGODX.")
        return
    if mrg_to_usd(qty) < WITHDRAW_MIN_USDC - 1e-9:
        bot.send_message(uid, f"El mínimo es {fmt_usd(WITHDRAW_MIN_USDC)} {USDC_SYMBOL} (≈ {fmt_mrg(usd_to_mrg(WITHDRAW_MIN_USDC))} {TOKEN_SYMBOL}).")
        return
    # fee 0%
    new_mrg = round(float(u["mrg"]) - qty, 2)
    conn = db(); c = conn.cursor()
    c.execute("UPDATE users SET mrg=? WHERE uid=?", (new_mrg, uid))
    conn.commit(); conn.close()
    audit(uid, "withdraw_wallet", f"{qty} {TOKEN_SYMBOL}")
    bot.send_message(uid, f"✅ (TEST) Enviaríamos {fmt_mrg(qty)} {TOKEN_SYMBOL} a <code>{u['wallet_address']}</code> "
                          f"(≈ {fmt_usd(mrg_to_usd(qty))} {USDC_SYMBOL}).")

# ---------- Comprar Minero ----------
@bot.message_handler(func=lambda m: m.text=="🛒 Comprar Minero")
@safe_handler
def comprar(m):
    uid = m.from_user.id
    ensure_user(uid)
    s = get_stock()
    cnum = int(gget("current_cycle","1"))

    def card(rz, nombre, emoji):
        price = PRICE_MINER[rz]; roi = ROI_DAYS[rz]
        daily = miner_daily_usdc(rz)
        rest = s[rz]
        return (f"{emoji} <b>{nombre}</b>\n"
                f"• Precio: {fmt_usd(price)} {USDC_SYMBOL}\n"
                f"• ROI: {roi} días (≈ {fmt_usd(daily)} {USDC_SYMBOL}/día)\n"
                f"• Stock ciclo {cnum}/{CYCLES}: <b>{rest}</b> restantes")

    txt = ("<b>🛒 Comprar Minero</b>\n\n"
           f"{card('C','Común','🟢')}\n\n"
           f"{card('PC','Poco Común','🟡')}\n\n"
           f"{card('R','Raro','🔵')}\n")
    kb = types.InlineKeyboardMarkup()
    if s["C"]  > 0: kb.add(types.InlineKeyboardButton("Comprar Común (5 USDC) 🟢", callback_data="buy_C"))
    if s["PC"] > 0: kb.add(types.InlineKeyboardButton("Comprar Poco Común (15 USDC) 🟡", callback_data="buy_PC"))
    if s["R"]  > 0: kb.add(types.InlineKeyboardButton("Comprar Raro (30 USDC) 🔵", callback_data="buy_R"))
    bot.send_message(uid, txt, reply_markup=kb)

@bot.callback_query_handler(func=lambda c: c.data.startswith("buy_"))
@safe_handler
def cb_buy(call):
    uid = call.from_user.id
    rz = call.data.split("_",1)[1]
    cost = PRICE_MINER[rz]
    u = get_user(uid)
    s = get_stock()

    if s.get(rz,0) <= 0:
        bot.answer_callback_query(call.id, "Sin stock."); return
    if float(u["usdc"]) < cost:
        bot.answer_callback_query(call.id, "Saldo USDC insuficiente."); return
    if not dec_stock(rz):
        bot.answer_callback_query(call.id, "Sin stock."); return

    # cobra
    conn = db(); c = conn.cursor()
    c.execute("UPDATE users SET usdc=? WHERE uid=?", (round(float(u["usdc"])-cost,2), uid))
    conn.commit(); conn.close()

    # agrega minero (listo para minar de inmediato)
    add_miner(uid, rz)

    # distribución
    apply_distribution(cost, "MINER_SALES")
    mark_buyer(uid)
    audit(uid, "buy_miner", rz)

    bot.answer_callback_query(call.id, "Compra realizada.")
    s2 = get_stock()
    bot.send_message(uid, f"✅ Compraste 1 { {'C':'🟢 Común','PC':'🟡 Poco Común','R':'🔵 Raro'}[rz] } por {fmt_usd(cost)} {USDC_SYMBOL}.\n"
                          f"Stock restante: C={s2['C']} / PC={s2['PC']} / R={s2['R']}")

    # si compra, FREE se desbloquea (si lo tiene), y forzamos cooldown 12h desde AHORA
    if qualifies_for_free(uid):
        conn = db(); c = conn.cursor()
        c.execute("""UPDATE miners SET free_unlocked=1, last_mine_ts=? 
                     WHERE uid=? AND rarity='FREE' AND free_unlocked=0""",
                  (now().isoformat(), uid))
        if c.rowcount > 0:
            conn.commit()
            bot.send_message(uid, "🎉 FREE desbloqueado. Listo después del cooldown habitual (12h).")
        conn.close()

# ---------- Mis Mineros ----------
@bot.message_handler(func=lambda m: m.text=="🎁 Mis Mineros")
@safe_handler
def mis_mineros(m):
    uid = m.from_user.id
    miners = list_miners(uid)
    if not miners:
        bot.send_message(uid, "Aún no tienes mineros."); return

    activos, recarga, dead = [], [], []
    for row in miners:
        n = dict(row)
        phase, days, _ = miner_phase(n)
        color = {"C":"🟢","PC":"🟡","R":"🔵","FREE":"🟣"}.get(n["rarity"],"▪")
        name  = {"C":"Común","PC":"Poco Común","R":"Raro","FREE":"Gratis"}[n["rarity"]]
        mined_usd = mrg_to_usd(n["mined_mrg"])
        line = f"{color} <b>{name}</b> · {days}d · {phase}\n    🪙 Minado: {fmt_mrg(n['mined_mrg'])} {TOKEN_SYMBOL} (~{fmt_usd(mined_usd)} {USDC_SYMBOL})"

        if n["rarity"]=="FREE":
            if phase=="FREE Active":
                activos.append(line)
            elif phase=="FREE locked":
                recarga.append(line + " · 🔓 Desbloquea comprando un minero o con 5 referidos (≥2 compradores)")
            else:
                dead.append(line)
        else:
            if phase in ("Pre-ROI","C1 Active","C2 Active"):
                activos.append(line)
            elif phase in ("Need C1","Need C2"):
                c1,c2 = energy_costs(n["rarity"])
                extra = " · ⚡ "
                if phase=="Need C1": extra += f"C1: {fmt_usd(c1)} {USDC_SYMBOL} (48h)"
                else: extra += f"C2: {fmt_mrg(usd_to_mrg(c2))} {TOKEN_SYMBOL} (~{fmt_usd(c2)} {USDC_SYMBOL}) (48h)"
                recarga.append(line + extra)
            else:
                dead.append(line)

    txt = ["<b>🎁 Mis Mineros</b>"]
    txt.append("\n<b>Activos</b>");                       txt.extend(activos or ["—"])
    txt.append("\n<b>Para recargar / Desbloquear</b>");    txt.extend(recarga or ["—"])
    txt.append("\n<b>Dead 💀</b>");                        txt.extend(dead or ["—"])
    bot.send_message(uid, "\n".join(txt))

# ---------- Minar ----------
@bot.message_handler(func=lambda m: m.text=="⛏ Minar")
@safe_handler
def minar(m):
    uid = m.from_user.id
    u  = get_user(uid)
    miners = list_miners(uid)
    if not miners:
        bot.send_message(uid, "No tienes mineros."); return

    lines = ["<b>⛏ Minado</b>"]
    mined_total_mrg = 0.0
    for row in miners:
        n = dict(row)
        kill_if_expired(n)
        ok, reason = can_mine(n)
        if not ok:
            lines.append(f"• {n['rarity']}: {reason}")
            continue
        usdc_e, mrg_e = mine_one(n, u)
        if mrg_e > 0:
            mined_total_mrg += mrg_e
            lines.append(f"• {n['rarity']}: +{fmt_mrg(mrg_e)} {TOKEN_SYMBOL} (~{fmt_usd(mrg_to_usd(mrg_e))} {USDC_SYMBOL})")
        else:
            lines.append(f"• {n['rarity']}: sin cambios")

    if mined_total_mrg > 0:
        lines.append(f"\n💰 Total a saldo: {fmt_mrg(mined_total_mrg)} {TOKEN_SYMBOL} (~{fmt_usd(mrg_to_usd(mined_total_mrg))} {USDC_SYMBOL})")
    bot.send_message(uid, "\n".join(lines))

# ---------- Energía ----------
@bot.message_handler(func=lambda m: m.text=="⚡ Energía")
@safe_handler
def energia(m):
    uid = m.from_user.id
    miners = list_miners(uid)

    kb = types.InlineKeyboardMarkup()
    lines = ["<b>⚡ Energía</b>\n"
             "• <b>Ciclo 1</b>: 40% del costo. Pago: 100% en USDC. Ventana: 48h tras ROI.\n"
             "• <b>Ciclo 2</b>: 40% del costo. Pago: 100% en MRGODX (≈USDC). Ventana: 48h tras día 60.\n"
             "• <b>FREE</b>: sin recargas; mina hasta 60 días tras compra (debe desbloquearse).\n"]

    any_needed = False
    for row in miners:
        n = dict(row)
        phase, _, _ = miner_phase(n)
        if n["rarity"]=="FREE":  # sin recarga
            continue
        if phase == "Need C1" and not n["dead"]:
            c1,_ = energy_costs(n["rarity"])
            lines.append(f"#{n['id']} {n['rarity']} · Pagar C1: {fmt_usd(c1)} {USDC_SYMBOL}")
            kb.add(types.InlineKeyboardButton(f"Pagar C1 #{n['id']}", callback_data=f"pay1_{n['id']}"))
            any_needed = True
        elif phase == "Need C2" and not n["dead"]:
            _,c2 = energy_costs(n["rarity"])
            lines.append(f"#{n['id']} {n['rarity']} · Pagar C2: {fmt_mrg(usd_to_mrg(c2))} {TOKEN_SYMBOL} (≈ {fmt_usd(c2)} {USDC_SYMBOL})")
            kb.add(types.InlineKeyboardButton(f"Pagar C2 #{n['id']}", callback_data=f"pay2_{n['id']}"))
            any_needed = True

    if not any_needed:
        lines.append("No tienes mineros pendientes de energía.")
        bot.send_message(uid, "\n".join(lines))
    else:
        bot.send_message(uid, "\n".join(lines), reply_markup=kb)

@bot.callback_query_handler(func=lambda c: c.data.startswith("pay1_") or c.data.startswith("pay2_"))
@safe_handler
def cb_pay_energy(call):
    uid = call.from_user.id
    action, mid_s = call.data.split("_",1)
    try:
        mid = int(mid_s)
    except:
        bot.answer_callback_query(call.id, "Índice inválido."); return

    conn = db(); c = conn.cursor()
    c.execute("SELECT * FROM miners WHERE id=? AND uid=?", (mid, uid))
    n = c.fetchone()
    if not n:
        conn.close(); bot.answer_callback_query(call.id, "Minero no encontrado."); return
    n = dict(n)
    u = get_user(uid)
    c1, c2 = energy_costs(n["rarity"])

    if action == "pay1":
        d1,_ = energy_deadlines(n)
        if now() > d1:
            c.execute("UPDATE miners SET dead=1 WHERE id=?", (mid,))
            conn.commit(); conn.close()
            bot.answer_callback_query(call.id, "Venció el plazo; minero muerto."); return
        if float(u["usdc"]) < c1:
            conn.close(); bot.answer_callback_query(call.id, "USDC insuficiente."); return
        # cobra
        new_usdc = round(float(u["usdc"]) - c1, 2)
        c.execute("UPDATE users SET usdc=? WHERE uid=?", (new_usdc, uid))
        c.execute("UPDATE miners SET c1_paid=1 WHERE id=?", (mid,))
        conn.commit(); conn.close()
        apply_distribution(c1, "ENERGY")
        bot.answer_callback_query(call.id, "C1 pagado.")
        bot.send_message(uid, f"✅ Ciclo 1 pagado: {fmt_usd(c1)} {USDC_SYMBOL}")

    else:
        _, d2 = energy_deadlines(n)
        need_mrg = usd_to_mrg(c2)
        if now() > d2:
            c.execute("UPDATE miners SET dead=1 WHERE id=?", (mid,))
            conn.commit(); conn.close()
            bot.answer_callback_query(call.id, "Venció el plazo; minero muerto."); return
        if float(u["mrg"]) < need_mrg:
            conn.close(); bot.answer_callback_query(call.id, "Saldo MRGODX insuficiente."); return
        new_mrg = round(float(u["mrg"]) - need_mrg, 2)
        c.execute("UPDATE users SET mrg=? WHERE uid=?", (new_mrg, uid))
        c.execute("UPDATE miners SET c2_paid=1 WHERE id=?", (mid,))
        conn.commit(); conn.close()
        apply_distribution(c2, "ENERGY")
        bot.answer_callback_query(call.id, "C2 pagado.")
        bot.send_message(uid, f"✅ Ciclo 2 pagado: {fmt_mrg(need_mrg)} {TOKEN_SYMBOL} (≈ {fmt_usd(c2)} {USDC_SYMBOL})")

# ---------- Balance (retiro interno) ----------
@bot.message_handler(func=lambda m: m.text=="💼 Balance")
@safe_handler
def balance(m):
    uid = m.from_user.id
    u = get_user(uid)
    msg = (f"<b>💼 Balance</b>\n\n"
           f"• {fmt_usd(u['usdc'])} {USDC_SYMBOL}\n"
           f"• {fmt_mrg(u['mrg'])} {TOKEN_SYMBOL} (≈ {fmt_usd(mrg_to_usd(u['mrg']))} {USDC_SYMBOL})\n"
           f"• Retiro mínimo: {fmt_usd(WITHDRAW_MIN_USDC)} {USDC_SYMBOL}\n")
    kb = types.InlineKeyboardMarkup()
    kb.add(types.InlineKeyboardButton("Retirar MRGODX (interno)", callback_data="wd_internal"))
    bot.send_message(uid, msg, reply_markup=kb)

@bot.callback_query_handler(func=lambda c: c.data=="wd_internal")
@safe_handler
def cb_wd_internal(call):
    uid = call.from_user.id
    msg = bot.send_message(uid, "¿Cuántos MRGODX quieres retirar? (interno, sin fee)")
    bot.register_next_step_handler(msg, do_withdraw_internal)

def do_withdraw_internal(m):
    uid = m.from_user.id
    u = get_user(uid)
    try:
        qty = float(m.text.strip())
        if qty <= 0: raise ValueError
    except:
        bot.send_message(uid, "Cantidad inválida."); return
    if qty > float(u["mrg"])+1e-9:
        bot.send_message(uid, "No tienes tantos MRGODX."); return
    if mrg_to_usd(qty) < WITHDRAW_MIN_USDC - 1e-9:
        bot.send_message(uid, f"El mínimo es {fmt_usd(WITHDRAW_MIN_USDC)} {USDC_SYMBOL} (≈ {fmt_mrg(usd_to_mrg(WITHDRAW_MIN_USDC))} {TOKEN_SYMBOL}).")
        return
    new_mrg = round(float(u["mrg"]) - qty, 2)
    conn = db(); c = conn.cursor()
    c.execute("UPDATE users SET mrg=? WHERE uid=?", (new_mrg, uid))
    conn.commit(); conn.close()
    audit(uid, "withdraw_internal", f"{qty} {TOKEN_SYMBOL}")
    bot.send_message(uid, f"✅ Retiro interno confirmado: {fmt_mrg(qty)} {TOKEN_SYMBOL} (≈ {fmt_usd(mrg_to_usd(qty))} {USDC_SYMBOL})")

# ---------- Referidos ----------
@bot.message_handler(func=lambda m: m.text=="👥 Referidos")
@safe_handler
def referidos(m):
    uid = m.from_user.id
    link = f"https://t.me/{BOT_USERNAME}?start={uid}"
    refs, buyers = referral_stats(uid)
    msg = (f"<b>👥 Programa de Referidos</b>\n\n"
           f"Tu enlace: <code>{link}</code>\n\n"
           "FREE por link: se desbloquea al comprar cualquier minero o con 5 referidos (≥2 compradores).\n\n"
           f"Progreso: Referidos={refs} · Compradores={buyers}")
    bot.send_message(uid, msg)

    # desbloquear FREE si cumple (con cooldown 12h tras desbloqueo)
    if qualifies_for_free(uid):
        conn = db(); c = conn.cursor()
        c.execute("""UPDATE miners SET free_unlocked=1, last_mine_ts=? 
                     WHERE uid=? AND rarity='FREE' AND free_unlocked=0""",
                  (now().isoformat(), uid))
        if c.rowcount > 0:
            conn.commit()
            bot.send_message(uid, "🎉 FREE desbloqueado. Listo después del cooldown habitual (12h).")
        conn.close()

# ---------- Info ----------
@bot.message_handler(func=lambda m: m.text=="ℹ Info")
@safe_handler
def info(m):
    uid = m.from_user.id
    s = get_stock()
    cnum = int(gget("current_cycle","1"))
    price = get_price_usdc_per_token()
    lines = [
        "<b>ℹ Información</b>",
        f"• Precio (pruebas): {fmt_usd(price)} {USDC_SYMBOL}/{TOKEN_SYMBOL}",
        "",
        f"<b>Ventas por ciclo</b> (ciclo {cnum}/{CYCLES}):",
        f"  · 🟢 Común restantes: <b>{s['C']}</b> / 640",
        f"  · 🟡 Poco Común restantes: <b>{s['PC']}</b> / 640",
        f"  · 🔵 Raro restantes: <b>{s['R']}</b> / 540",
        f"  · 🟣 FREE disponibles: <b>{gget('free_pool_remaining','0')}/{FREE_POOL_TOTAL}</b>",
        "",
        "<b>Energía</b>",
        "  · C1: 40% del costo · Pago 100% en USDC · Ventana 48h tras ROI",
        "  · C2: 40% del costo · Pago 100% en MRGODX · Ventana 48h tras día 60",
        "  · FREE: sin recargas; mina hasta 60 días tras compra (tras desbloqueo espera 12h para minar)",
        "",
        "<b>Distribución de ventas y energía</b>",
        "  · Pool Recompensas: 55%",
        "  · Liquidez (LP): 20%",
        "  · Equipo/Dev: 20%",
        "  · Marketing: 3%",
        "  · Quema: 2%",
        "",
        "<b>Bloqueo de Dev (Transparencia)</b>",
        f"  · Supply total: {TOTAL_SUPPLY:,}",
        f"  · Dev bloqueado: {DEV_LOCKED:,} ({int(100*DEV_LOCKED/TOTAL_SUPPLY)}%)",
        f"  · Período de bloqueo: {DEV_LOCK_MONTHS} meses · Vesting: {DEV_VEST_MONTHS} meses",
    ]
    bot.send_message(uid, "\n".join(lines))

    if uid == ADMIN_ID:
        d_ventas = float(gget('dist_totals_MINER_SALES','0') or "0")
        d_energy = float(gget('dist_totals_ENERGY','0') or "0")
        lines2 = [
            "🛠 <b>Admin</b>",
            f"• Ventas acumuladas: {fmt_usd(d_ventas)} {USDC_SYMBOL}",
            f"• Energía acumulada: {fmt_usd(d_energy)} {USDC_SYMBOL}",
            "",
            "<b>Buckets</b>",
            f"  · Pool Recompensas: {fmt_usd(float(gget('dist_b_POOL_REWARDS','0') or '0'))}",
            f"  · LP: {fmt_usd(float(gget('dist_b_LP','0') or '0'))}",
            f"  · Team/Dev: {fmt_usd(float(gget('dist_b_TEAM_DEV','0') or '0'))}",
            f"  · Marketing: {fmt_usd(float(gget('dist_b_MARKETING','0') or '0'))}",
            f"  · Burn: {fmt_usd(float(gget('dist_b_BURN','0') or '0'))}",
        ]
        kb = types.InlineKeyboardMarkup()
        kb.add(
            types.InlineKeyboardButton("⏩ +1 día",  callback_data="adm_fwd_1d"),
            types.InlineKeyboardButton("⏩ +7 días", callback_data="adm_fwd_7d"),
            types.InlineKeyboardButton("⏩ +14 días",callback_data="adm_fwd_14d"),
        )
        bot.send_message(uid, "\n".join(lines2), reply_markup=kb)

# ---------- Admin: simulación tiempo ----------
@bot.callback_query_handler(func=lambda c: c.data in ("adm_fwd_1d","adm_fwd_7d","adm_fwd_14d"))
@safe_handler
def cb_admin_forward(call):
    if call.from_user.id != ADMIN_ID:
        bot.answer_callback_query(call.id, "Solo admin."); return
    days = {"adm_fwd_1d":1, "adm_fwd_7d":7, "adm_fwd_14d":14}[call.data]
    off = float(gget("sim_offset_hours","0") or "0")
    gset("sim_offset_hours", str(off + days*24.0))

    # matar vencidos
    conn = db(); c = conn.cursor()
    c.execute("SELECT uid FROM users"); uids = [r["uid"] for r in c.fetchall()]
    conn.close()
    for u in uids:
        for row in list_miners(u):
            kill_if_expired(dict(row))

    bot.answer_callback_query(call.id, f"Tiempo simulado +{days}d. (Acredita desde ⛏ Minar)")
    try:
        bot.send_message(call.message.chat.id, f"⏩ Admin simuló +{days} día(s). Los días ya cuentan para ROI/energía.")
    except: pass

# ================== MAIN ==================
def main():
    init_db()
    log.info("MR.GORDOX bot iniciado (SQLite, PIN+OTP, FREE, Energía, Oráculo placeholder, Dev lock).")
    bot.infinity_polling(skip_pending=True, timeout=60, long_polling_timeout=60)

if __name__ == "__main__":
    main()
