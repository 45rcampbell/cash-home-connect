from fastapi import FastAPI, Request, HTTPException
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, EmailStr, Field
from typing import List, Optional
from datetime import datetime, timedelta
from enum import Enum
import json
import os
import sqlite3
import smtplib
import logging
import base64
import hashlib
import hmac
import secrets
import time
from urllib.parse import parse_qs
from urllib.request import urlopen, Request as UrlRequest
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart
from fastapi.responses import RedirectResponse

# Load .env from the app folder (no extra dependency needed). Real environment
# variables always win over .env values, so host/platform env config still works.
def _load_env_file(path):
    if not os.path.isfile(path):
        return
    with open(path, "r", encoding="utf-8") as f:
        for raw_line in f:
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, value = line.partition("=")
            key = key.strip()
            value = value.strip().strip('"').strip("'")
            if key and os.getenv(key) is None:
                os.environ[key] = value

_load_env_file(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env"))

app = FastAPI(title="CashHome Connect", version="1.0")

# ========== Production configuration (all via env vars) ==========
# Public site URL — used in emails instead of hardcoded localhost links
SITE_URL = os.getenv("SITE_URL", "http://localhost:8000").rstrip("/")

# Admin panel credentials
ADMIN_PASSWORD = os.getenv("ADMIN_PASSWORD", "changeme123")
SECRET_KEY = os.getenv("SECRET_KEY", "") or None  # filled in by _init_secret_key()

# Email configuration (configure these for production)
SMTP_HOST = os.getenv("SMTP_HOST", "smtp.gmail.com")
SMTP_PORT = int(os.getenv("SMTP_PORT", 587))
SMTP_USERNAME = os.getenv("SMTP_USERNAME", "your-email@example.com")
SMTP_PASSWORD = os.getenv("SMTP_PASSWORD", "your-app-password")
_default_email_from_domain = SITE_URL.split("://", 1)[-1].split("/", 1)[0]
if _default_email_from_domain.startswith("www."):
    _default_email_from_domain = _default_email_from_domain[4:]
EMAIL_FROM = os.getenv("EMAIL_FROM", f"notifications@{_default_email_from_domain}")
RESEND_API_KEY = os.getenv("RESEND_API_KEY", "")  # preferred simple provider; set this OR SMTP creds

# Stripe payments — when STRIPE_SECRET_KEY is set, the app switches to live Checkout mode
STRIPE_SECRET_KEY = os.getenv("STRIPE_SECRET_KEY", "")
STRIPE_WEBHOOK_SECRET = os.getenv("STRIPE_WEBHOOK_SECRET", "")
STRIPE_LIVE_MODE = bool(STRIPE_SECRET_KEY)
try:
    import stripe as stripe_lib  # type: ignore
except ImportError:
    stripe_lib = None

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)


def _init_secret_key() -> str:
    """Return SECRET_KEY, generating + persisting one if not provided (sessions survive restarts)."""
    key = os.getenv("SECRET_KEY", "")
    if key:
        return key
    key_file = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".secret_key")
    if os.path.exists(key_file):
        with open(key_file, encoding="utf-8") as f:
            return f.read().strip()
    generated = secrets.token_hex(32)
    try:
        with open(key_file, "w", encoding="utf-8") as f:
            f.write(generated)
    except OSError:
        pass  # read-only filesystem: session cookies just won't survive restarts
    return generated


SECRET_KEY = _init_secret_key()

templates = Jinja2Templates(directory="templates")
app.mount("/static", StaticFiles(directory="static"), name="static")


# ========== Enums & Pydantic Models ==========
class SellerStatus(str, Enum):
    DRAFT = "draft"
    SUBMITTED = "submitted"
    OFFERS_RECEIVED = "offers_received"
    SOLD = "sold"


class BuyerStatus(str, Enum):
    PENDING = "pending"
    VERIFIED = "verified"
    DENIED = "denied"


class BuyerMembership(str, Enum):
    FREE = "free"
    PRO = "pro"


# Membership tiers for cash buyers (pricing model)
MEMBERSHIP_PRICE_PER_YEAR = 100.0   # USD per year (Pro plan)
DEAL_CLOSE_FEE = 1000.0             # flat platform fee — paid by the BUYER at closing, seller gets full price


class SellerHome(BaseModel):
    id: int
    address: str
    city: str
    state: str
    zip_code: str
    bedrooms: int
    bathrooms: float
    square_feet: int
    property_type: str  # single_family, condo, townhouse, multi_family, land
    condition: str  # move_in_ready, needs_repairs, significant_repairs
    asking_price: float
    timeline: str  # asap, 30_days, 60_days, flexible
    seller_name: str
    seller_email: EmailStr
    seller_phone: str
    status: SellerStatus = SellerStatus.DRAFT
    created_at: datetime = datetime.utcnow()


class CashBuyer(BaseModel):
    id: int
    company_name: str
    contact_name: str
    email: EmailStr
    phone: str
    proof_of_funds_url: Optional[str] = None  # bank statement, POC letter
    service_areas: List[str]
    min_offer_pct: float  # minimum % of market value they'll offer
    max_portfolio_size: int
    status: BuyerStatus = BuyerStatus.PENDING
    verified_at: Optional[datetime] = None
    created_at: datetime = datetime.utcnow()
    membership: BuyerMembership = BuyerMembership.FREE
    membership_expires_at: Optional[datetime] = None


class OfferRequest(BaseModel):
    home_id: int
    buyer_id: int
    offer_amount: float
    offer_notes: str
    close_timeline_days: int


class OfferStatus(str, Enum):
    PENDING = "pending"
    ACCEPTED = "accepted"
    REJECTED = "rejected"
    CLOSED = "closed"


class Offer(OfferRequest):
    id: int = 0
    status: OfferStatus = OfferStatus.PENDING
    closed_fee_amount: float = DEAL_CLOSE_FEE  # flat platform fee per closed deal
    closed_at: Optional[datetime] = None
    created_at: datetime = datetime.utcnow()


class ContactMessage(BaseModel):
    name: str
    email: EmailStr
    phone: Optional[str] = None
    message_type: str  # sell_home, buy_home, general
    message: str


class PaymentIntent(BaseModel):
    """Simulates a Stripe payment intent for the $100/yr membership."""
    card_number: str = Field(..., min_length=13, max_length=19)
    cardholder_name: str = Field(..., min_length=2)
    expiry_month: str = Field(..., pattern=r'^(0[1-9]|1[0-2])$')
    expiry_year: str = Field(..., pattern=r'^\d{4}$')
    cvv: str = Field(..., min_length=3, max_length=4)
    amount_usd: float


# ========== Email Notification Service ==========
def send_email_notification(to_email: str, subject: str, html_content: str) -> bool:
    """Send an email notification.
    Provider priority: RESEND_API_KEY (easiest setup) > real SMTP creds > demo log mode."""
    try:
        msg = MIMEMultipart()
        msg['From'] = EMAIL_FROM
        msg['To'] = to_email
        msg['Subject'] = subject

        html_part = MIMEText(html_content, 'html')
        msg.attach(html_part)

        # Production mode A: Resend (one API key, no SMTP fiddling)
        if RESEND_API_KEY:
            payload = json.dumps({
                "from": EMAIL_FROM,
                "to": [to_email],
                "subject": subject,
                "html": html_content,
            }).encode("utf-8")
            req = UrlRequest(
                "https://api.resend.com/emails",
                data=payload,
                headers={
                    "Authorization": f"Bearer {RESEND_API_KEY}",
                    "Content-Type": "application/json",
                    # Resend's bot filter (Cloudflare) blocks requests with no browser-like UA
                    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
                },
            )
            with urlopen(req, timeout=15) as resp:
                logger.info("Email sent via Resend to %s: %s", to_email, subject)
                return True

        # Check if SMTP is configured for production
        if SMTP_USERNAME == "your-email@example.com" or SMTP_PASSWORD == "your-app-password":
            # Demo mode: just log the email
            logger.info(f"[EMAIL DEMO] To: {to_email} | Subject: {subject}")
            logger.info(f"[EMAIL DEMO] Body preview: {html_content[:100]}...")
            return True
        
        # Production mode: send via SMTP
        with smtplib.SMTP(SMTP_HOST, SMTP_PORT) as server:
            server.starttls()
            server.login(SMTP_USERNAME, SMTP_PASSWORD)
            server.send_message(msg)
        
        logger.info(f"Email sent to {to_email}: {subject}")
        return True
    except Exception as e:
        logger.error(f"Failed to send email to {to_email}: {e}")
        return False


# ========== SQLite Database Layer ==========
DB_PATH = "cashhome.db"

def get_db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn

def init_db():
    with get_db() as conn:
        cur = conn.cursor()
        # Lightweight migrations: add new columns to existing tables
        for migration in [
            "ALTER TABLE cash_buyers ADD COLUMN membership TEXT DEFAULT 'free'",
            "ALTER TABLE cash_buyers ADD COLUMN membership_expires_at TEXT",
            "ALTER TABLE offers ADD COLUMN closed_fee_amount REAL DEFAULT 1000.0",
            "ALTER TABLE offers ADD COLUMN closed_at TEXT",
        ]:
            try:
                cur.execute(migration)
            except sqlite3.OperationalError:
                pass  # column already exists
        conn.commit()
        cur.executescript("""
            CREATE TABLE IF NOT EXISTS seller_homes (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                address TEXT NOT NULL,
                city TEXT NOT NULL,
                state TEXT NOT NULL,
                zip_code TEXT NOT NULL,
                bedrooms INTEGER NOT NULL,
                bathrooms REAL NOT NULL,
                square_feet INTEGER NOT NULL,
                property_type TEXT NOT NULL,
                condition TEXT NOT NULL,
                asking_price REAL NOT NULL,
                timeline TEXT NOT NULL,
                seller_name TEXT NOT NULL,
                seller_email TEXT NOT NULL,
                seller_phone TEXT NOT NULL,
                status TEXT DEFAULT 'draft',
                created_at TEXT DEFAULT (datetime('now'))
            );

            CREATE TABLE IF NOT EXISTS cash_buyers (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                company_name TEXT NOT NULL,
                contact_name TEXT NOT NULL,
                email TEXT UNIQUE NOT NULL,
                phone TEXT NOT NULL,
                proof_of_funds_url TEXT,
                service_areas TEXT,  -- JSON array
                min_offer_pct REAL DEFAULT 75.0,
                max_portfolio_size INTEGER DEFAULT 25,
                status TEXT DEFAULT 'pending',
                verified_at TEXT,
                membership TEXT DEFAULT 'free',
                membership_expires_at TEXT,
                created_at TEXT DEFAULT (datetime('now'))
            );

            CREATE TABLE IF NOT EXISTS offers (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                home_id INTEGER NOT NULL,
                buyer_id INTEGER NOT NULL,
                offer_amount REAL NOT NULL,
                offer_notes TEXT NOT NULL,
                close_timeline_days INTEGER NOT NULL,
                status TEXT DEFAULT 'pending',
                closed_fee_amount REAL DEFAULT 1000.0,
                closed_at TEXT,
                created_at TEXT DEFAULT (datetime('now')),
                FOREIGN KEY (home_id) REFERENCES seller_homes(id),
                FOREIGN KEY (buyer_id) REFERENCES cash_buyers(id)
            );

            CREATE TABLE IF NOT EXISTS contact_messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                email TEXT NOT NULL,
                phone TEXT,
                message_type TEXT NOT NULL,
                message TEXT NOT NULL,
                created_at TEXT DEFAULT (datetime('now'))
            );
        """)

# In-memory caches for fast access
SELLER_HOMES: List[SellerHome] = []
CASH_BUYERS: List[CashBuyer] = []
OFFERS: List[Offer] = []
CONTACT_MESSAGES: List[ContactMessage] = []

def load_data():
    """Load all data from SQLite into memory caches."""
    global SELLER_HOMES, CASH_BUYERS, OFFERS, CONTACT_MESSAGES
    
    with get_db() as conn:
        # Load homes
        rows = conn.execute("SELECT * FROM seller_homes ORDER BY id").fetchall()
        SELLER_HOMES = []
        for row in rows:
            SELLER_HOMES.append(SellerHome(
                id=row["id"], address=row["address"], city=row["city"], state=row["state"],
                zip_code=row["zip_code"], bedrooms=row["bedrooms"], bathrooms=row["bathrooms"],
                square_feet=row["square_feet"], property_type=row["property_type"],
                condition=row["condition"], asking_price=row["asking_price"], timeline=row["timeline"],
                seller_name=row["seller_name"], seller_email=row["seller_email"],
                seller_phone=row["seller_phone"], status=SellerStatus(row["status"]),
                created_at=datetime.fromisoformat(row["created_at"])
            ))
        
        # Load buyers (columns added later may be absent on old DBs — guard with defaults)
        rows = conn.execute("SELECT * FROM cash_buyers ORDER BY id").fetchall()
        CASH_BUYERS = []
        for row in rows:
            service_areas = json.loads(row["service_areas"]) if row["service_areas"] else []
            verified_at = datetime.fromisoformat(row["verified_at"]) if row["verified_at"] else None
            CASH_BUYERS.append(CashBuyer(
                id=row["id"], company_name=row["company_name"], contact_name=row["contact_name"],
                email=row["email"], phone=row["phone"], proof_of_funds_url=row["proof_of_funds_url"],
                service_areas=service_areas, min_offer_pct=row["min_offer_pct"],
                max_portfolio_size=row["max_portfolio_size"], status=BuyerStatus(row["status"]),
                verified_at=verified_at, created_at=datetime.fromisoformat(row["created_at"]),
                membership=BuyerMembership(row["membership"]) if row["membership"] else BuyerMembership.FREE,
                membership_expires_at=datetime.fromisoformat(row["membership_expires_at"]) if row["membership_expires_at"] else None
            ))
        
        # Load offers
        rows = conn.execute("SELECT * FROM offers ORDER BY id").fetchall()
        OFFERS = []
        for row in rows:
            OFFERS.append(Offer(
                id=row["id"], home_id=row["home_id"], buyer_id=row["buyer_id"],
                offer_amount=row["offer_amount"], offer_notes=row["offer_notes"],
                close_timeline_days=row["close_timeline_days"], status=OfferStatus(row["status"]),
                closed_fee_amount=row["closed_fee_amount"] if row["closed_fee_amount"] else DEAL_CLOSE_FEE,
                closed_at=datetime.fromisoformat(row["closed_at"]) if row["closed_at"] else None,
                created_at=datetime.fromisoformat(row["created_at"])
            ))
        
        # Load messages
        rows = conn.execute("SELECT * FROM contact_messages ORDER BY id").fetchall()
        CONTACT_MESSAGES = []
        for row in rows:
            CONTACT_MESSAGES.append(ContactMessage(
                name=row["name"], email=row["email"], phone=row["phone"],
                message_type=row["message_type"], message=row["message"]
            ))


def save_homes():
    with get_db() as conn:
        for home in SELLER_HOMES:
            conn.execute("""
                INSERT OR REPLACE INTO seller_homes (id, address, city, state, zip_code, bedrooms,
                    bathrooms, square_feet, property_type, condition, asking_price, timeline,
                    seller_name, seller_email, seller_phone, status, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (home.id, home.address, home.city, home.state, home.zip_code, home.bedrooms,
                  home.bathrooms, home.square_feet, home.property_type, home.condition,
                  home.asking_price, home.timeline, home.seller_name, home.seller_email,
                  home.seller_phone, home.status.value, home.created_at.isoformat()))
        conn.commit()


def save_buyers():
    with get_db() as conn:
        for buyer in CASH_BUYERS:
            service_areas = json.dumps(buyer.service_areas)
            verified_at = buyer.verified_at.isoformat() if buyer.verified_at else None
            expires_at = buyer.membership_expires_at.isoformat() if buyer.membership_expires_at else None
            conn.execute("""
                INSERT OR REPLACE INTO cash_buyers (id, company_name, contact_name, email, phone,
                    proof_of_funds_url, service_areas, min_offer_pct, max_portfolio_size,
                    status, verified_at, created_at, membership, membership_expires_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (buyer.id, buyer.company_name, buyer.contact_name, buyer.email, buyer.phone,
                  buyer.proof_of_funds_url, service_areas, buyer.min_offer_pct,
                  buyer.max_portfolio_size, buyer.status.value, verified_at,
                  buyer.created_at.isoformat(), buyer.membership.value, expires_at))
        conn.commit()


def save_offers():
    with get_db() as conn:
        for offer in OFFERS:
            closed_at = offer.closed_at.isoformat() if offer.closed_at else None
            conn.execute("""
                INSERT OR REPLACE INTO offers (id, home_id, buyer_id, offer_amount,
                    offer_notes, close_timeline_days, status, closed_fee_amount, closed_at, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (offer.id, offer.home_id, offer.buyer_id, offer.offer_amount,
                  offer.offer_notes, offer.close_timeline_days, offer.status.value,
                  offer.closed_fee_amount, closed_at, offer.created_at.isoformat()))
        conn.commit()


def save_messages():
    with get_db() as conn:
        for msg in CONTACT_MESSAGES:
            conn.execute("""
                INSERT INTO contact_messages (name, email, phone, message_type, message)
                VALUES (?, ?, ?, ?, ?)
            """, (msg.name, msg.email, msg.phone, msg.message_type, msg.message))
        conn.commit()

# Initialize database and load persisted data at import time
init_db()
load_data()

def seed_demo_data():
    """Seed demo homes/buyers/offers only if the database is empty."""
    global SELLER_HOMES, CASH_BUYERS, OFFERS
    if SELLER_HOMES or CASH_BUYERS:
        return  # data already persisted — don't overwrite real listings

    now = datetime.utcnow()
    homes = [
        SellerHome(id=1, address="742 Evergreen Terrace", city="Springfield", state="IL", zip_code="62701",
                   bedrooms=3, bathrooms=2.5, square_feet=1850, property_type="single_family",
                   condition="needs_repairs", asking_price=275000.0, timeline="30_days",
                   seller_name="John Doe", seller_email="john@example.com", seller_phone="(555) 123-4567",
                   status=SellerStatus.SUBMITTED),
        SellerHome(id=2, address="198 Maple Drive", city="Champaign", state="IL", zip_code="61820",
                   bedrooms=4, bathrooms=3.0, square_feet=2400, property_type="single_family",
                   condition="move_in_ready", asking_price=385000.0, timeline="flexible",
                   seller_name="Maria Chen", seller_email="maria.chen@example.com", seller_phone="(217) 555-0192",
                   status=SellerStatus.SUBMITTED),
        SellerHome(id=3, address="56 Oakwood Lane, Unit 4B", city="Decatur", state="IL", zip_code="62526",
                   bedrooms=2, bathrooms=2.0, square_feet=1150, property_type="condo",
                   condition="move_in_ready", asking_price=165000.0, timeline="asap",
                   seller_name="James Wilson", seller_email="jwilson@example.com", seller_phone="(217) 555-0834",
                   status=SellerStatus.SUBMITTED),
        SellerHome(id=4, address="3100 Prairie View Road", city="Springfield", state="IL", zip_code="62711",
                   bedrooms=5, bathrooms=3.5, square_feet=3200, property_type="single_family",
                   condition="significant_repairs", asking_price=420000.0, timeline="60_days",
                   seller_name="Aisha Thompson", seller_email="aisha.t@example.com", seller_phone="(555) 876-1234",
                   status=SellerStatus.SUBMITTED),
    ]
    buyers = [
        CashBuyer(id=1, company_name="QuickClose Investments LLC", contact_name="Sarah Martinez",
                  email="sarah@quickclose.com", phone="(555) 987-6543",
                  proof_of_funds_url="/docs/poc_quickclose.pdf",
                  service_areas=["Springfield IL", "Champaign IL", "Decatur IL"],
                  min_offer_pct=85.0, max_portfolio_size=50, status=BuyerStatus.VERIFIED,
                  verified_at=now),
        CashBuyer(id=2, company_name="Midwest Home Flippers Inc.", contact_name="Mike Reynolds",
                  email="mike@mhflippers.com", phone="(217) 555-0448",
                  proof_of_funds_url="/docs/poc_mhflippers.pdf",
                  service_areas=["Champaign IL", "Urbana IL", "Decatur IL"],
                  min_offer_pct=78.0, max_portfolio_size=30, status=BuyerStatus.VERIFIED,
                  verified_at=now),
        CashBuyer(id=3, company_name="Illinois Property Pros", contact_name="Dana Park",
                  email="dana@ilproppros.com", phone="(217) 555-0921",
                  proof_of_funds_url=None,
                  service_areas=["Springfield IL", "Sangamon IL"],
                  min_offer_pct=80.0, max_portfolio_size=40, status=BuyerStatus.PENDING),
        CashBuyer(id=4, company_name="CashKey Property Group", contact_name="Tom Beller",
                  email="tom@cashkeygroup.com", phone="(555) 234-8890",
                  proof_of_funds_url="/docs/poc_cashkey.pdf",
                  service_areas=["Springfield IL", "Decatur IL", "Champaign IL"],
                  min_offer_pct=72.0, max_portfolio_size=60, status=BuyerStatus.PENDING),
    ]
    offers = [
        Offer(id=1, home_id=1, buyer_id=1, offer_amount=218000.0,
              offer_notes="Quick 7-day close. We handle all cleanup and repairs.",
              close_timeline_days=7),
        Offer(id=2, home_id=1, buyer_id=2, offer_amount=205500.0,
              offer_notes="Flexible timeline — we can work around your move-out schedule.",
              close_timeline_days=21),
        Offer(id=3, home_id=2, buyer_id=2, offer_amount=315750.0,
              offer_notes="Strong market area for us. As-is purchase, no inspections needed.",
              close_timeline_days=14),
    ]
    SELLER_HOMES.extend(homes)
    CASH_BUYERS.extend(buyers)
    OFFERS.extend(offers)
    save_homes()
    save_buyers()
    save_offers()

seed_demo_data()


# ========== Admin Authentication ==========
SESSION_COOKIE = "chc_admin"
SESSION_MAX_AGE_SECONDS = 7 * 24 * 3600  # 7 days


def _sign(value: str) -> str:
    return hmac.new(SECRET_KEY.encode("utf-8"), value.encode("utf-8"), hashlib.sha256).hexdigest()


def is_admin_session(request: Request) -> bool:
    token = request.cookies.get(SESSION_COOKIE, "")
    if not token or "." not in token:
        return False
    expires_str, signature = token.rsplit(".", 1)
    try:
        return hmac.compare_digest(signature, _sign(expires_str)) and int(expires_str) > int(time.time())
    except (ValueError, TypeError):
        return False


def require_admin(request: Request) -> None:
    """Dependency-style guard for sensitive endpoints. Raises 401 if not logged in."""
    if not is_admin_session(request):
        raise HTTPException(status_code=401, detail="Admin authentication required.")


# ========== Web Pages (Jinja2 Templates) ==========
@app.get("/", response_class=HTMLResponse)
async def home(request: Request):
    verified_buyers = [b for b in CASH_BUYERS if b.status == BuyerStatus.VERIFIED]
    return templates.TemplateResponse(request, "index.html", {
        "homes": SELLER_HOMES[:3],  # show some listings
        "buyers_count": len(verified_buyers),
    })


@app.get("/list-your-home", response_class=HTMLResponse)
async def list_home_page(request: Request):
    return templates.TemplateResponse(request, "list_home.html")


@app.get("/for-buyers", response_class=HTMLResponse)
async def for_buyers_page(request: Request):
    verified_buyers = [b for b in CASH_BUYERS if b.status == BuyerStatus.VERIFIED]
    return templates.TemplateResponse(request, "for_buyers.html", {
        "buyers": verified_buyers,
    })


@app.get("/admin/login", response_class=HTMLResponse)
async def admin_login_page(request: Request, error: str = ""):
    if is_admin_session(request):
        return RedirectResponse(url="/admin", status_code=302)
    return templates.TemplateResponse(request, "login.html", {"error": error})


@app.post("/admin/login")
async def admin_login(request: Request):
    data = parse_qs((await request.body()).decode("utf-8"))
    password = data.get("password", [""])[0]
    if not hmac.compare_digest(password, ADMIN_PASSWORD):
        return RedirectResponse(url="/admin/login?error=invalid", status_code=302)
    expires = int(time.time()) + SESSION_MAX_AGE_SECONDS
    response = RedirectResponse(url="/admin", status_code=302)
    response.set_cookie(SESSION_COOKIE, f"{expires}.{_sign(str(expires))}",
                        max_age=SESSION_MAX_AGE_SECONDS, httponly=True, samesite="lax")
    return response


@app.post("/admin/logout")
async def admin_logout(request: Request):
    response = RedirectResponse(url="/admin/login", status_code=302)
    response.delete_cookie(SESSION_COOKIE)
    return response


@app.get("/admin", response_class=HTMLResponse)
async def admin_page(request: Request):
    if not is_admin_session(request):
        return RedirectResponse(url="/admin/login", status_code=302)
    pending_buyers = [b for b in CASH_BUYERS if b.status == BuyerStatus.PENDING]
    verified_buyers = [b for b in CASH_BUYERS if b.status == BuyerStatus.VERIFIED]
    denied_buyers = [b for b in CASH_BUYERS if b.status == BuyerStatus.DENIED]
    return templates.TemplateResponse(request, "admin.html", {
        "pending_buyers": pending_buyers,
        "verified_buyers": verified_buyers,
        "denied_buyers": denied_buyers,
        "homes": SELLER_HOMES,
        "offers": OFFERS,
        "buyers_map": {b.id: b for b in CASH_BUYERS},
    })


@app.get("/dashboard", response_class=HTMLResponse)
async def dashboard(request: Request):
    verified_buyers_map = {b.id: b for b in CASH_BUYERS if b.status == BuyerStatus.VERIFIED}
    return templates.TemplateResponse(request, "dashboard.html", {
        "homes": SELLER_HOMES,
        "offers": OFFERS,
        "buyers_map": verified_buyers_map,
    })


# ========== API Endpoints ==========
@app.get("/api/homes")
async def get_homes(city: Optional[str] = None, state: Optional[str] = None):
    results = SELLER_HOMES
    if city:
        results = [h for h in results if city.lower() in h.city.lower()]
    if state:
        results = [h for h in results if state.upper() == h.state.upper()]
    return [h.model_dump(mode="json") for h in results]


@app.post("/api/homes", status_code=201)
async def create_home_listing(home: SellerHome):
    # Assign ID
    home.id = max([h.id for h in SELLER_HOMES], default=0) + 1
    SELLER_HOMES.append(home)
    save_homes()
    return {"status": "ok", "home_id": home.id}


@app.get("/api/homes/{home_id}")
async def get_home(home_id: int):
    for h in SELLER_HOMES:
        if h.id == home_id:
            return h.model_dump(mode="json")
    raise HTTPException(status_code=404, detail="Home not found")


@app.get("/api/buyers")
async def get_buyers():
    verified = [b for b in CASH_BUYERS if b.status == BuyerStatus.VERIFIED]
    return [b.model_dump(mode="json") for b in verified]


@app.post("/api/buyers", status_code=201)
async def register_buyer(buyer: CashBuyer):
    buyer.id = max([b.id for b in CASH_BUYERS], default=0) + 1
    CASH_BUYERS.append(buyer)
    return {"status": "pending_verification", "buyer_id": buyer.id}


@app.post("/api/buyers/{buyer_id}/verify")
async def verify_buyer(buyer_id: int, request: Request):
    require_admin(request)
    for b in CASH_BUYERS:
        if b.id == buyer_id:
            b.status = BuyerStatus.VERIFIED
            b.verified_at = datetime.utcnow()
            save_buyers()
            return {"status": "verified", "buyer_id": b.id}
    raise HTTPException(status_code=404, detail="Buyer not found")


@app.post("/api/buyers/{buyer_id}/deny")
async def deny_buyer(buyer_id: int, reason: str = "Proof of funds could not be verified.", request: Request = None):
    require_admin(request)
    for b in CASH_BUYERS:
        if b.id == buyer_id:
            b.status = BuyerStatus.DENIED
            save_buyers()
            return {"status": "denied", "buyer_id": b.id, "reason": reason}
    raise HTTPException(status_code=404, detail="Buyer not found")


@app.post("/api/offers/{offer_id}/accept")
async def accept_offer(offer_id: int):
    offer = next((o for o in OFFERS if o.id == offer_id), None)
    if not offer:
        raise HTTPException(status_code=404, detail="Offer not found")
    home = next((h for h in SELLER_HOMES if h.id == offer.home_id), None)
    if not home:
        raise HTTPException(status_code=404, detail="Home not found")

    # Reject all other offers on this home (first-accept wins)
    for o in OFFERS:
        if o.home_id == offer.home_id and o.id != offer_id:
            o.status = OfferStatus.REJECTED
    offer.status = OfferStatus.ACCEPTED
    home.status = SellerStatus.SOLD
    save_offers()
    save_homes()

    buyer = next((b for b in CASH_BUYERS if b.id == offer.buyer_id), None)
    return {
        "status": "accepted",
        "offer_id": offer.id,
        "home_id": home.id,
        "seller_email": home.seller_email,
        "buyer_company": buyer.company_name if buyer else "Unknown buyer",
        "message": f"Offer accepted. {buyer.company_name if buyer else 'The buyer'} will contact you at {home.seller_email}.",
    }


@app.post("/api/buyers/{buyer_id}/subscribe", status_code=201)
async def subscribe_buyer(buyer_id: int):
    """Activate the Pro membership ($100/year). Demo mode only."""
    if STRIPE_LIVE_MODE and stripe_lib is not None:
        raise HTTPException(status_code=402, detail="Live payment mode active: complete the secure Stripe Checkout instead.")
    buyer = next((b for b in CASH_BUYERS if b.id == buyer_id), None)
    if not buyer:
        raise HTTPException(status_code=404, detail="Buyer not found")
    if buyer.membership == BuyerMembership.PRO and buyer.membership_expires_at and buyer.membership_expires_at > datetime.utcnow():
        return {"status": "already_pro", "buyer_id": buyer.id, "expires_at": buyer.membership_expires_at}

    now = datetime.utcnow()
    buyer.membership = BuyerMembership.PRO
    buyer.membership_expires_at = now + timedelta(days=365)  # $100/year membership
    save_buyers()
    
    # Send welcome email for new Pro members
    send_email_notification(
        to_email=buyer.email,
        subject="🎉 Welcome to CashHome Connect Pro!",
        html_content=f"""
        <h2>Welcome to CashHome Connect Pro!</h2>
        <p>Hi {buyer.company_name},</p>
        <p>Your Pro membership is now active and valid until <strong>{buyer.membership_expires_at.date()}</strong>.</p>
        <ul>
            <li>✅ Priority access to verified seller listings</li>
            <li>⭐ Featured buyer status in the marketplace</li>
            <li>💬 Direct contact with sellers who meet your criteria</li>
        </ul>
        <p>Browse new listings at: <a href="{SITE_URL}/for-buyers">{SITE_URL}/for-buyers</a></p>
        <p>Questions? Reply to this email or contact us anytime.</p>
        <p><strong>The CashHome Connect Team</strong></p>
        """
    )
    
    return {
        "status": "subscribed",
        "buyer_id": buyer.id,
        "membership": BuyerMembership.PRO.value,
        "price_per_year": MEMBERSHIP_PRICE_PER_YEAR,
        "expires_at": buyer.membership_expires_at,
        "message": f"Pro membership activated for {buyer.company_name} — valid until {buyer.membership_expires_at.date()}.",
    }


@app.post("/api/buyers/{buyer_id}/subscribe/payment", status_code=201)
async def subscribe_buyer_with_payment(buyer_id: int, payment_intent: PaymentIntent):
    """Simulates Stripe-style card payment processing for the $100/yr membership. Demo mode only."""
    if STRIPE_LIVE_MODE and stripe_lib is not None:
        raise HTTPException(status_code=402, detail="Live payment mode active: complete the secure Stripe Checkout instead.")
    buyer = next((b for b in CASH_BUYERS if b.id == buyer_id), None)
    if not buyer:
        raise HTTPException(status_code=404, detail="Buyer not found")
    
    # Check if already a Pro member
    if buyer.membership == BuyerMembership.PRO and buyer.membership_expires_at and buyer.membership_expires_at > datetime.utcnow():
        return {"status": "already_pro", "buyer_id": buyer.id, "expires_at": buyer.membership_expires_at}
    
    # Validate payment amount
    if payment_intent.amount_usd != MEMBERSHIP_PRICE_PER_YEAR:
        raise HTTPException(status_code=400, detail=f"Invalid amount. Expected ${MEMBERSHIP_PRICE_PER_YEAR}, got ${payment_intent.amount_usd}")
    
    # Simulate card validation (Luhn check would go here in production)
    # For demo purposes, we just accept any card that passes Pydantic validation
    logger.info(f"Processing payment for buyer {buyer.id}: Card ending in {payment_intent.card_number[-4:]}")
    
    # Simulate Stripe-style payment intent creation
    payment_reference = f"pi_{os.urandom(8).hex()}"  # Fake payment intent ID
    
    now = datetime.utcnow()
    buyer.membership = BuyerMembership.PRO
    buyer.membership_expires_at = now + timedelta(days=365)
    save_buyers()
    
    # Send payment receipt email
    send_email_notification(
        to_email=buyer.email,
        subject="✅ Payment Successful — CashHome Connect Pro Membership",
        html_content=f"""
        <h2>Payment Confirmation</h2>
        <p>Hi {buyer.company_name},</p>
        <p>Your payment of <strong>${payment_intent.amount_usd:,.0f}</strong> has been processed successfully.</p>
        <ul>
            <li><strong>Transaction ID:</strong> {payment_reference}</li>
            <li><strong>Card Used:</strong> **** **** **** {payment_intent.card_number[-4:]}</li>
            <li><strong>Membership Status:</strong> Pro (Annual)</li>
            <li><strong>Valid Until:</strong> {buyer.membership_expires_at.date()}</li>
        </ul>
        <p>Your Pro membership is now active! You can now access priority listings and featured buyer status.</p>
        <p>Browse listings: <a href="{SITE_URL}/for-buyers">{SITE_URL}/for-buyers</a></p>
        <p><strong>The CashHome Connect Team</strong></p>
        """
    )
    
    return {
        "status": "payment_processed",
        "transaction_id": payment_reference,
        "buyer_id": buyer.id,
        "membership": BuyerMembership.PRO.value,
        "amount_paid": payment_intent.amount_usd,
        "card_last4": payment_intent.card_number[-4:],
        "expires_at": buyer.membership_expires_at,
        "message": f"Payment processed. Pro membership activated until {buyer.membership_expires_at.date()}.",
    }


# ========== Live Stripe Payments ==========
if STRIPE_SECRET_KEY:
    if stripe_lib is not None:
        stripe_lib.api_key = STRIPE_SECRET_KEY
    else:
        logger.error("STRIPE_SECRET_KEY is set but the 'stripe' package isn't installed — staying in demo mode.")


@app.get("/api/config")
async def public_config():
    """Tells the frontend whether to use live Stripe Checkout or the demo card form."""
    return {"mode": "live" if (STRIPE_SECRET_KEY and stripe_lib is not None) else "demo"}


@app.post("/api/buyers/{buyer_id}/checkout-session", status_code=201)
async def create_checkout_session(buyer_id: int):
    """Create a real Stripe Checkout session for the $100/year Pro membership."""
    if not (STRIPE_SECRET_KEY and stripe_lib is not None):
        raise HTTPException(status_code=503, detail="Stripe is not configured — demo mode active.")
    buyer = next((b for b in CASH_BUYERS if b.id == buyer_id), None)
    if not buyer:
        raise HTTPException(status_code=404, detail="Buyer not found")
    base_url = SITE_URL.rstrip("/")
    session = stripe_lib.checkout.Session.create(
        mode="payment",
        line_items=[{
            "price_data": {
                "currency": "usd",
                "unit_amount": int(MEMBERSHIP_PRICE_PER_YEAR * 100),
                "product_data": {"name": "CashHome Connect Pro — Annual Membership"},
            },
            "quantity": 1,
        }],
        metadata={"buyer_id": str(buyer_id)},
        success_url=f"{base_url}/for-buyers?payment=success",
        cancel_url=f"{base_url}/for-buyers?payment=cancelled",
    )
    return {"checkout_url": session.url, "session_id": session.id}


@app.post("/stripe/webhook")
async def stripe_webhook(request: Request):
    """Activate Pro membership when Stripe confirms payment."""
    if not (STRIPE_SECRET_KEY and STRIPE_WEBHOOK_SECRET and stripe_lib is not None):
        raise HTTPException(status_code=400, detail="Webhooks are not configured.")
    payload = await request.body()
    try:
        event = stripe_lib.Webhook.construct_event(
            payload, request.headers.get("stripe-signature", ""), STRIPE_WEBHOOK_SECRET)
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Invalid signature: {e}")

    if event["type"] == "checkout.session.completed":
        obj = event["data"]["object"]
        buyer_id = int(obj.get("metadata", {}).get("buyer_id") or 0)
        buyer = next((b for b in CASH_BUYERS if b.id == buyer_id), None)
        if buyer and not (buyer.membership == BuyerMembership.PRO
                          and buyer.membership_expires_at
                          and buyer.membership_expires_at > datetime.utcnow()):
            buyer.membership = BuyerMembership.PRO
            buyer.membership_expires_at = datetime.utcnow() + timedelta(days=365)
            save_buyers()
            send_email_notification(
                to_email=buyer.email,
                subject="Payment Successful — CashHome Connect Pro Membership",
                html_content=f"""
                <h2>Payment Confirmation</h2>
                <p>Hi {buyer.company_name},</p>
                <p>Your payment of <strong>${MEMBERSHIP_PRICE_PER_YEAR:,.0f}</strong> was processed successfully.</p>
                <p><strong>Membership Status:</strong> Pro (Annual)<br>
                <strong>Valid Until:</strong> {buyer.membership_expires_at.date()}</p>
                <p>Browse listings: <a href="{SITE_URL}/for-buyers">{SITE_URL}/for-buyers</a></p>
                """
            )
    return {"received": True}


@app.post("/api/offers/{offer_id}/close")
async def close_deal(offer_id: int, request: Request):
    """Mark a deal closed and record the flat $1,000 platform fee (admin only)."""
    require_admin(request)
    offer = next((o for o in OFFERS if o.id == offer_id), None)
    if not offer:
        raise HTTPException(status_code=404, detail="Offer not found")
    if offer.status != OfferStatus.ACCEPTED:
        raise HTTPException(status_code=400, detail=f"Offer must be accepted before closing. Current status: {offer.status}")

    buyer = next((b for b in CASH_BUYERS if b.id == offer.buyer_id), None)
    home = next((h for h in SELLER_HOMES if h.id == offer.home_id), None)
    if not buyer or not home:
        raise HTTPException(status_code=404, detail="Buyer or home not found")

    now = datetime.utcnow()
    offer.status = OfferStatus.CLOSED
    offer.closed_at = now
    offer.closed_fee_amount = DEAL_CLOSE_FEE  # flat $1,000 paid by the buyer (seller pays nothing)
    save_offers()
    
    # Send email notifications to both seller and buyer
    send_email_notification(
        to_email=home.seller_email,
        subject=f"🎉 Deal Closed — {home.address}",
        html_content=f"""
        <h2>Deal Closed Successfully!</h2>
        <p>Hi {home.seller_name},</p>
        <p>Congratulations! Your property at <strong>{home.address}</strong> has been sold.</p>
        <ul>
            <li><strong>Final Sale Price:</strong> ${offer.offer_amount:,.0f}</li>
            <li><strong>Buyer:</strong> {buyer.company_name}</li>
            <li><strong>Closing Date:</strong> {now.date()}</li>
            <li><strong>You received:</strong> ${offer.offer_amount:,.0f} — the full sale price, no fees deducted</li>
        </ul>
        <p>The funds have been transferred to you in full. If you have any questions about the transaction, please don't hesitate to reach out.</p>
        <p><strong>The CashHome Connect Team</strong></p>
        """
    )
    
    send_email_notification(
        to_email=buyer.email,
        subject=f"🎉 Deal Closed — {home.address}",
        html_content=f"""
        <h2>Deal Closed Successfully!</h2>
        <p>Hi {buyer.contact_name},</p>
        <p>Congratulations! You've successfully closed the deal on <strong>{home.address}</strong>.</p>
        <ul>
            <li><strong>Purchase Price:</strong> ${offer.offer_amount:,.0f}</li>
            <li><strong>Seller:</strong> {home.seller_name}</li>
            <li><strong>Closing Date:</strong> {now.date()}</li>
            <li><strong>Buyer closing fee:</strong> ${DEAL_CLOSE_FEE:,.0f} (one-time flat fee)</li>
        </ul>
        <p>You got the full purchase price — no fees taken from the seller. If you're interested in becoming a Pro member for even more access to verified sellers, let us know!</p>
        <p><strong>The CashHome Connect Team</strong></p>
        """
    )

    return {
        "status": "closed",
        "offer_id": offer.id,
        "home_address": home.address,
        "deal_amount": offer.offer_amount,
        "buyer_closing_fee": DEAL_CLOSE_FEE,
        "seller_receives": offer.offer_amount,
        "buyer_company": buyer.company_name,
        "closed_at": now,
        "message": f"Deal closed! Buyer paid the flat ${DEAL_CLOSE_FEE:,.0f} closing fee. Seller received the full ${offer.offer_amount:,.0f}.",
    }


@app.post("/api/offers/{offer_id}/reject")
async def reject_offer(offer_id: int, reason: str = "Not a good fit at this price."):
    offer = next((o for o in OFFERS if o.id == offer_id), None)
    if not offer:
        raise HTTPException(status_code=404, detail="Offer not found")
    offer.status = OfferStatus.REJECTED
    save_offers()
    return {"status": "rejected", "offer_id": offer.id, "reason": reason}


@app.post("/api/offers", status_code=201)
async def submit_offer(offer: OfferRequest):
    # Validate home and buyer exist
    if not any(h.id == offer.home_id for h in SELLER_HOMES):
        raise HTTPException(status_code=404, detail="Home not found")
    if not any(b.id == offer.buyer_id and b.status == BuyerStatus.VERIFIED for b in CASH_BUYERS):
        raise HTTPException(status_code=400, detail="Buyer must be verified")

    new_offer = Offer(id=max([o.id for o in OFFERS], default=0) + 1, **offer.model_dump())
    OFFERS.append(new_offer)
    save_offers()
    return {"status": "offer_submitted", "offer_id": new_offer.id, "offer_count": len(OFFERS)}


@app.get("/api/offers")
async def get_offers(home_id: Optional[int] = None):
    results = OFFERS if not home_id else [o for o in OFFERS if o.home_id == home_id]
    return [o.model_dump(mode="json") for o in results]


@app.post("/api/contact")
async def send_contact_message(msg: ContactMessage):
    CONTACT_MESSAGES.append(msg)
    save_messages()
    return {"status": "ok", "message": "Thank you! We'll get back to you within 24 hours."}


# ========== Admin Endpoints ==========
@app.get("/api/admin/stats")
async def admin_stats(request: Request):
    require_admin(request)
    return {
        "total_homes": len(SELLER_HOMES),
        "submitted_homes": sum(1 for h in SELLER_HOMES if h.status == SellerStatus.SUBMITTED),
        "verified_buyers": sum(1 for b in CASH_BUYERS if b.status == BuyerStatus.VERIFIED),
        "pending_buyers": sum(1 for b in CASH_BUYERS if b.status == BuyerStatus.PENDING),
        "offers_received": len(OFFERS),
        "closed_deals": sum(1 for o in OFFERS if o.status == OfferStatus.CLOSED),
        "platform_revenue": sum(o.closed_fee_amount for o in OFFERS if o.status == OfferStatus.CLOSED),
        "pro_members": sum(1 for b in CASH_BUYERS
                           if b.membership == BuyerMembership.PRO
                           and b.membership_expires_at and b.membership_expires_at > datetime.utcnow()),
        "messages": len(CONTACT_MESSAGES),
    }


# ========== Server Startup ==========
if ADMIN_PASSWORD == "changeme123":
    logger.warning("Using the DEFAULT admin password. Set the ADMIN_PASSWORD env var before going live!")
if not STRIPE_SECRET_KEY:
    logger.info("Payments run in DEMO mode. Set STRIPE_SECRET_KEY (+ webhook secret) for live checkout.")

if __name__ == "__main__":
    import uvicorn
    port = int(os.getenv("PORT", 8000))
    host = os.getenv("HOST", "127.0.0.1")
    logger.info("Starting CashHome Connect on http://%s:%s (admin at /admin)", host, port)
    uvicorn.run(app, host=host, port=port)
