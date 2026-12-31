"""
SYMMETRY Lab 予約・決済サーバー（本番対応版）
FastAPI + Stripe Checkout + SQLite + Excel出力 + メール通知
"""

import json
import os
import html
import re
import csv
import hmac
import hashlib
import base64
import secrets
import smtplib
import sqlite3
import stat
import traceback
import urllib.request
import urllib.error
from datetime import datetime, timedelta, timezone
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from io import BytesIO, StringIO
from pathlib import Path
from typing import Any, Optional
from uuid import uuid4
from urllib.parse import parse_qs, urlparse, quote
from zoneinfo import ZoneInfo

from .article_seed_data import SEED_ARTICLES

ARTICLE_SLUG_REDIRECTS = {
    article["legacy_slug"]: article["slug"]
    for article in SEED_ARTICLES
    if article.get("legacy_slug")
}

import openpyxl
import stripe
from dotenv import load_dotenv
from fastapi import BackgroundTasks, FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from openpyxl.styles import Alignment, Font, PatternFill
from pydantic import BaseModel, Field

load_dotenv()

stripe.api_key = os.getenv("STRIPE_SECRET_KEY")
STRIPE_WEBHOOK_SECRET = os.getenv("STRIPE_WEBHOOK_SECRET", "")
STRIPE_WEBHOOK_SECRET_TEST = os.getenv("STRIPE_WEBHOOK_SECRET_TEST", "")
BASE_URL = os.getenv("BASE_URL", "http://localhost:8000")
ADMIN_KEY = os.getenv("ADMIN_KEY", "").strip()
DB_PATH = os.getenv("DB_PATH", "bookings.db")
JST = ZoneInfo("Asia/Tokyo")

# DBパスの親ディレクトリが書き込み不可ならローカル bookings.db にフォールバック
# （Render Freeプランで永続ディスク /var/data が使えないケース等）
_db_dir = os.path.dirname(DB_PATH)
if _db_dir:
    try:
        os.makedirs(_db_dir, exist_ok=True)
        _probe = os.path.join(_db_dir, ".write_probe")
        with open(_probe, "w") as _f:
            _f.write("")
        os.remove(_probe)
    except (PermissionError, OSError) as _e:
        print(f"[起動] DB_PATH={DB_PATH} の親ディレクトリが書き込み不可（{_e}）→ ./bookings.db にフォールバック")
        DB_PATH = "bookings.db"

DEFAULT_TRAINING_DATES = Path(__file__).parent / "training_dates.json"
TRAINING_DATES_PATH = Path(os.getenv("TRAINING_DATES_PATH", str(DEFAULT_TRAINING_DATES)))
DEFAULT_REFERRAL_CODES = Path(__file__).parent / "referral_codes.json"
REFERRAL_CODES_PATH = Path(os.getenv("REFERRAL_CODES_PATH", str(DEFAULT_REFERRAL_CODES)))
DEFAULT_RECRUITMENT_JOBS = Path(__file__).parent.parent / "recruitment" / "jobs.json"
RECRUITMENT_JOBS_PATH = Path(os.getenv("RECRUITMENT_JOBS_PATH", str(DEFAULT_RECRUITMENT_JOBS)))
RECRUITMENT_LP_PATH = Path(__file__).parent.parent / "recruitment" / "index.html"
DEFAULT_AD_CREATIVE_JOBS = Path(__file__).parent.parent / "ad_creative" / "jobs.json"
_ad_creative_jobs_env = os.getenv("AD_CREATIVE_JOBS_PATH", "").strip()
AD_CREATIVE_JOBS_PATH = Path(_ad_creative_jobs_env) if _ad_creative_jobs_env else DEFAULT_AD_CREATIVE_JOBS
AD_CREATIVE_LP_PATH = Path(__file__).parent.parent / "ad_creative" / "symmetrylab-career-quiz-lp.html"

# 起動毎にリポジトリ同梱のデフォルトを永続ディスクへ反映
# ただし管理画面で設定する available_slots / blocked_dates は永続ディスク側を維持
try:
    if DEFAULT_TRAINING_DATES.exists():
        with open(DEFAULT_TRAINING_DATES, "r", encoding="utf-8") as _f:
            _default_data = json.load(_f)

        _persistent_data = {}
        if TRAINING_DATES_PATH.exists():
            try:
                with open(TRAINING_DATES_PATH, "r", encoding="utf-8") as _f:
                    _persistent_data = json.load(_f)
            except Exception:
                _persistent_data = {}

        # マージ：価格・名前等はデフォルトを優先、available_slots/blocked_dates は永続側を維持
        for _t_type in _default_data:
            if _t_type in _persistent_data:
                for _preserve_key in ("available_slots", "blocked_dates"):
                    if _preserve_key in _persistent_data[_t_type]:
                        _default_data[_t_type][_preserve_key] = _persistent_data[_t_type][_preserve_key]

        TRAINING_DATES_PATH.parent.mkdir(parents=True, exist_ok=True)
        with open(TRAINING_DATES_PATH, "w", encoding="utf-8") as _f:
            json.dump(_default_data, _f, ensure_ascii=False, indent=2)
        print(f"[起動] training_dates.json をデフォルトとマージして反映")
except Exception as _e:
    print(f"[起動] training_dates.json のマージ失敗（デフォルトを使用）: {_e}")
    if not TRAINING_DATES_PATH.exists():
        TRAINING_DATES_PATH = DEFAULT_TRAINING_DATES

try:
    if not REFERRAL_CODES_PATH.exists() and DEFAULT_REFERRAL_CODES.exists():
        REFERRAL_CODES_PATH.parent.mkdir(parents=True, exist_ok=True)
        REFERRAL_CODES_PATH.write_text(DEFAULT_REFERRAL_CODES.read_text(encoding="utf-8"), encoding="utf-8")
except Exception as _e:
    print(f"[起動] referral_codes.json の永続化領域への初期化に失敗（デフォルトを使用）: {_e}")
    REFERRAL_CODES_PATH = DEFAULT_REFERRAL_CODES

# --- メール設定 ---
SMTP_EMAIL = os.getenv("SMTP_EMAIL", "")
SMTP_PASSWORD = os.getenv("SMTP_PASSWORD", "")
# ADMIN_EMAIL はカンマ区切りで複数指定可能（例: "admin1@example.com,admin2@example.com"）
ADMIN_EMAIL = os.getenv("ADMIN_EMAIL", SMTP_EMAIL)

# --- Resend（HTTPS API）設定 ---
# RESEND_API_KEY が設定されていれば Resend を優先使用、未設定なら SMTP にフォールバック
RESEND_API_KEY = os.getenv("RESEND_API_KEY", "")
# 送信元アドレスは Resend 認証済みドメインのみ使用可能。
# 未設定時は Resend のテスト用アドレス onboarding@resend.dev を使う
# （SMTP_EMAIL に Gmail 等を設定していても流用しない。Gmail は Resend で認証不可）
RESEND_FROM_EMAIL = os.getenv("RESEND_FROM_EMAIL", "onboarding@resend.dev")
RESEND_FROM_NAME = os.getenv("RESEND_FROM_NAME", "SYMMETRY Lab")
AD_CREATIVE_NOTIFICATION_EMAIL = os.getenv(
    "AD_CREATIVE_NOTIFICATION_EMAIL", "info@symmetrylab.jp"
).strip()
# HPのお問い合わせ（お問い合わせページ・サービスページ）の社内通知先。カンマ区切りで複数指定できる。
# 未設定時は会社の代表窓口に届ける（Instagram LP の通知先と同じ既定値）
CONTACT_NOTIFICATION_EMAIL = os.getenv(
    "CONTACT_NOTIFICATION_EMAIL", "info@symmetrylab.jp"
).strip()


def get_admin_emails() -> list:
    """ADMIN_EMAIL（カンマ区切り）をリストに分解して返す"""
    if not ADMIN_EMAIL:
        return []
    return [e.strip() for e in ADMIN_EMAIL.split(",") if e.strip()]

# --- LINE設定 ---
LINE_CHANNEL_ACCESS_TOKEN = os.getenv("LINE_CHANNEL_ACCESS_TOKEN", "")
# The career funnel uses separate credentials so an existing LINE integration
# is never silently redirected to another official account.
AD_CREATIVE_LINE_ENABLED = os.getenv("AD_CREATIVE_LINE_ENABLED", "false").strip().lower() in {"1", "true", "yes", "on"}
AD_CREATIVE_LINE_ID = os.getenv("AD_CREATIVE_LINE_ID", "@575jlvap").strip()
AD_CREATIVE_LINE_CHANNEL_SECRET = os.getenv("AD_CREATIVE_LINE_CHANNEL_SECRET", "").strip()
AD_CREATIVE_LINE_CHANNEL_ACCESS_TOKEN = os.getenv("AD_CREATIVE_LINE_CHANNEL_ACCESS_TOKEN", "").strip()

# APIの自動ドキュメント（/docs・/redoc・/openapi.json）は公開しない。
# 管理系APIの一覧と仕様が誰でも見られてしまうため（公開するのはサイトのページと画像のみという方針）
app = FastAPI(title="SYMMETRY Lab Booking API", docs_url=None, redoc_url=None, openapi_url=None)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)


# --- データモデル ---
class CheckoutRequest(BaseModel):
    training_type: str
    training_date: str
    customer_name: str
    customer_email: str
    customer_phone: str = ""
    customer_company: str = ""
    sessions: int = 1
    booking_notes: str = ""  # 第1〜第3希望など補足情報（Stripe metadataへ退避）
    referral_code: str = ""


class CareerApplicationRequest(BaseModel):
    client_submission_id: str
    website: str = ""
    name: str
    email: str
    phone: str
    industry: str
    job: str
    experience: str
    income: str
    area: str
    timing: str
    status: str
    # Instagram広告（career-check）と同じ質問項目。既存テーブルに列を足さず、相談内容（message）の末尾へ保存する
    age: str = ""
    education: str = ""
    priority: str = ""
    message: str = ""
    appointment: str = ""
    appointment_mode: str = ""
    consent: bool
    gclid: str = ""
    gbraid: str = ""
    wbraid: str = ""
    utm_source: str = ""
    utm_medium: str = ""
    utm_campaign: str = ""
    utm_term: str = ""
    utm_content: str = ""
    landing_page: str = "/consulting-career/"
    first_touch_at: str = ""
    last_touch_at: str = ""


class RecruitmentApplicationRequest(BaseModel):
    client_submission_id: str
    website: str = ""
    job_slug: str
    name: str
    email: str
    phone: str
    age: int
    current_job: str
    experience_years: str
    preferred_location: str
    timing: str
    privacy_consent: bool
    partner_consent: bool
    motivation: str = ""
    utm_source: str = ""
    utm_medium: str = ""
    utm_campaign: str = ""
    utm_term: str = ""
    utm_content: str = ""
    fbclid: str = ""
    meta_campaign_id: str = ""
    meta_adset_id: str = ""
    meta_ad_id: str = ""
    meta_placement: str = ""
    landing_page: str = "/recruitment/"
    first_touch_at: str = ""
    last_touch_at: str = ""


class AdCreativeApplicationRequest(BaseModel):
    client_submission_id: str
    website: str = ""
    job_public_id: str = ""
    intention: str = "not_collected"
    q2_timing: str = ""
    q3_income: str = ""
    q5_education: str = ""
    q8_priority: str = ""
    q10_age: str = ""
    name: str
    email: str
    phone: str
    privacy_consent: bool
    answers: dict[str, Any] = Field(default_factory=dict)
    line_consent: bool = False
    utm_source: str = ""
    utm_medium: str = ""
    utm_campaign: str = ""
    utm_term: str = ""
    utm_content: str = ""
    fbclid: str = ""
    meta_campaign_id: str = ""
    meta_adset_id: str = ""
    meta_ad_id: str = ""
    meta_placement: str = ""
    landing_page: str = "/career-check/"
    first_touch_at: str = ""
    last_touch_at: str = ""


class CareerApplicationStatusRequest(BaseModel):
    status: str
    admin_notes: str = ""


class RecruitmentApplicationStatusRequest(BaseModel):
    status: str
    admin_notes: str = ""


class ContactInquiryRequest(BaseModel):
    """HPのお問い合わせフォームから送られる内容。

    form_type で送信元フォームを区別する（general：お問い合わせページ、consulting：サービスページのコンサル相談）。
    """
    client_submission_id: str
    website: str = ""  # ボット対策の隠し項目。人が入力することはない
    form_type: str
    name: str
    email: str
    phone: str
    company: str = ""
    occupation: str = ""
    inquiry_type: str
    message: str
    privacy_consent: bool
    page_url: str = ""


class ContactInquiryStatusRequest(BaseModel):
    """管理画面からのお問い合わせ対応状況・メモの更新内容。"""
    status: str
    admin_notes: str = ""


# --- SQLite ---
def get_db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def editorial_content(article: dict) -> str:
    """Keep repository-seeded articles aligned with SymmetryLab's CTA policy."""
    content = article["content"].rstrip()
    if "内定率" in content:
        return content
    replacements = (
        (
            "大手外資コンサル出身者だけで構成されたチームが、経験の棚卸しからケース面接対策まで丁寧に伴走し、内定獲得に向けた準備を具体化します。",
            "大手外資コンサル出身者による丁寧なケース面接対策と高い内定率を強みに、経験の棚卸しから内定獲得までの準備を具体化します。",
        ),
        (
            "大手外資コンサル出身者が、受講者一人ひとりの思考の癖に合わせて丁寧にケース面接を指導し、転職に向けた準備を具体的に整えます。",
            "大手外資コンサル出身者が、受講者一人ひとりの思考の癖に合わせて丁寧にケース面接を指導し、高い内定率を支える準備を具体的に整えます。",
        ),
        (
            "戦略を描くチームと、システムや業務を実装するチームが別れているケース",
            "戦略を描くチームと、システムや業務を実装するチームが分かれているケース",
        ),
    )
    for before, after in replacements:
        if before in content:
            return content.replace(before, after)
    return content + "\n\nSymmetryLabは大手外資コンサル出身者による丁寧なケース面接対策と高い内定率を強みに、コンサル転職を支援しています。"


def seed_articles(conn):
    """Create repository-seeded articles once; never overwrite CMS edits."""
    conn.execute("""
        CREATE TABLE IF NOT EXISTS article_seed_history (
            slug TEXT PRIMARY KEY,
            seeded_at TEXT NOT NULL
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS article_seed_revision_history (
            slug TEXT NOT NULL,
            revision_id TEXT NOT NULL,
            applied_at TEXT NOT NULL,
            PRIMARY KEY (slug, revision_id)
        )
    """)
    now = datetime.now(JST).strftime("%Y-%m-%dT%H:%M:%S")
    for article in SEED_ARTICLES:
        slug = article["slug"]
        legacy_slug = article.get("legacy_slug")
        if legacy_slug:
            legacy = conn.execute("SELECT id FROM articles WHERE slug = ?", (legacy_slug,)).fetchone()
            current = conn.execute("SELECT id FROM articles WHERE slug = ?", (slug,)).fetchone()
            if legacy and not current:
                conn.execute("UPDATE articles SET slug = ? WHERE slug = ?", (slug, legacy_slug))
        existing = conn.execute("SELECT id FROM articles WHERE slug = ?", (slug,)).fetchone()
        if existing:
            # The admin CMS is the source of truth after the first insert. A
            # repository change must never replace a title, body, metadata,
            # status, or image that a person edited in the CMS.
            revision_id = article.get("revision_id")
            if revision_id:
                conn.execute(
                    "INSERT OR IGNORE INTO article_seed_revision_history (slug, revision_id, applied_at) VALUES (?, ?, ?)",
                    (slug, revision_id, now),
                )
            conn.execute(
                "INSERT OR IGNORE INTO article_seed_history (slug, seeded_at) VALUES (?, ?)",
                (slug, now),
            )
            continue
        seeded = conn.execute(
            "SELECT slug FROM article_seed_history WHERE slug = ?", (slug,)
        ).fetchone()
        if seeded:
            continue
        status = article.get("status", "published")
        if status not in ("draft", "published"):
            status = "draft"
        published_at = (article.get("published_at") or now) if status == "published" else None
        conn.execute("""
            INSERT INTO articles
            (slug, title, category, excerpt, content, cover_image_url, meta_title,
             meta_description, status, published_at, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (
            slug,
            article["title"],
            article.get("category", "コラム"),
            article.get("excerpt", ""),
            editorial_content(article),
            article.get("cover_image_url", ""),
            article.get("meta_title", article["title"]),
            article.get("meta_description", article.get("excerpt", "")),
            status,
            published_at,
            now,
            now,
        ))
        conn.execute(
            "INSERT INTO article_seed_history (slug, seeded_at) VALUES (?, ?)",
            (slug, now),
        )
        revision_id = article.get("revision_id")
        if revision_id:
            conn.execute(
                "INSERT OR IGNORE INTO article_seed_revision_history (slug, revision_id, applied_at) VALUES (?, ?, ?)",
                (slug, revision_id, now),
            )


def init_db():
    conn = get_db()
    conn.execute("""
        CREATE TABLE IF NOT EXISTS bookings (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            booking_id TEXT,
            created_at TEXT,
            training_type TEXT,
            training_name TEXT,
            training_date TEXT,
            customer_name TEXT,
            customer_email TEXT,
            customer_phone TEXT,
            customer_company TEXT,
            amount INTEGER,
            payment_status TEXT DEFAULT 'paid',
            stripe_session_id TEXT UNIQUE,
            notes TEXT DEFAULT ''
        )
    """)
    conn.execute("UPDATE bookings SET payment_status = 'paid' WHERE payment_status = '完了'")
    conn.execute("UPDATE bookings SET created_at = REPLACE(created_at, '/', '-') WHERE created_at LIKE '____/__/__%'")
    conn.execute("""
        CREATE TABLE IF NOT EXISTS articles (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            slug TEXT NOT NULL UNIQUE,
            title TEXT NOT NULL,
            category TEXT NOT NULL DEFAULT '',
            excerpt TEXT NOT NULL DEFAULT '',
            content TEXT NOT NULL DEFAULT '',
            cover_image_url TEXT NOT NULL DEFAULT '',
            meta_title TEXT NOT NULL DEFAULT '',
            meta_description TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL DEFAULT 'draft',
            published_at TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_articles_public ON articles(status, published_at DESC)")
    conn.execute("""
        CREATE TABLE IF NOT EXISTS career_applications (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            application_id TEXT NOT NULL UNIQUE,
            client_submission_id TEXT NOT NULL UNIQUE,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            application_status TEXT NOT NULL DEFAULT 'new',
            name TEXT NOT NULL,
            email TEXT NOT NULL,
            phone TEXT NOT NULL,
            industry TEXT NOT NULL,
            job TEXT NOT NULL,
            experience TEXT NOT NULL,
            income TEXT NOT NULL,
            area TEXT NOT NULL,
            timing TEXT NOT NULL,
            activity_status TEXT NOT NULL,
            message TEXT NOT NULL DEFAULT '',
            appointment TEXT NOT NULL DEFAULT '',
            appointment_mode TEXT NOT NULL DEFAULT '',
            consent_at TEXT NOT NULL,
            privacy_policy_version TEXT NOT NULL,
            gclid TEXT NOT NULL DEFAULT '',
            gbraid TEXT NOT NULL DEFAULT '',
            wbraid TEXT NOT NULL DEFAULT '',
            utm_source TEXT NOT NULL DEFAULT '',
            utm_medium TEXT NOT NULL DEFAULT '',
            utm_campaign TEXT NOT NULL DEFAULT '',
            utm_term TEXT NOT NULL DEFAULT '',
            utm_content TEXT NOT NULL DEFAULT '',
            landing_page TEXT NOT NULL DEFAULT '',
            first_touch_at TEXT NOT NULL DEFAULT '',
            last_touch_at TEXT NOT NULL DEFAULT '',
            source TEXT NOT NULL DEFAULT 'unknown',
            admin_notes TEXT NOT NULL DEFAULT ''
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_career_applications_created ON career_applications(created_at DESC)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_career_applications_status ON career_applications(application_status)")
    conn.execute("""
        CREATE TABLE IF NOT EXISTS career_application_status_history (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            application_id TEXT NOT NULL,
            status TEXT NOT NULL,
            changed_at TEXT NOT NULL,
            admin_notes TEXT NOT NULL DEFAULT '',
            FOREIGN KEY (application_id) REFERENCES career_applications(application_id)
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_career_status_history_application ON career_application_status_history(application_id, changed_at)")
    conn.execute("""
        CREATE TABLE IF NOT EXISTS recruitment_applications (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            application_id TEXT NOT NULL UNIQUE,
            client_submission_id TEXT NOT NULL UNIQUE,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            application_status TEXT NOT NULL DEFAULT 'new',
            job_slug TEXT NOT NULL,
            name TEXT NOT NULL,
            email TEXT NOT NULL,
            phone TEXT NOT NULL,
            age INTEGER NOT NULL,
            current_job TEXT NOT NULL,
            experience_years TEXT NOT NULL,
            preferred_location TEXT NOT NULL,
            timing TEXT NOT NULL,
            motivation TEXT NOT NULL DEFAULT '',
            privacy_consent_at TEXT NOT NULL,
            partner_consent_at TEXT NOT NULL,
            privacy_policy_version TEXT NOT NULL,
            utm_source TEXT NOT NULL DEFAULT '',
            utm_medium TEXT NOT NULL DEFAULT '',
            utm_campaign TEXT NOT NULL DEFAULT '',
            utm_term TEXT NOT NULL DEFAULT '',
            utm_content TEXT NOT NULL DEFAULT '',
            fbclid TEXT NOT NULL DEFAULT '',
            meta_campaign_id TEXT NOT NULL DEFAULT '',
            meta_adset_id TEXT NOT NULL DEFAULT '',
            meta_ad_id TEXT NOT NULL DEFAULT '',
            meta_placement TEXT NOT NULL DEFAULT '',
            landing_page TEXT NOT NULL DEFAULT '/recruitment/',
            first_touch_at TEXT NOT NULL DEFAULT '',
            last_touch_at TEXT NOT NULL DEFAULT '',
            source TEXT NOT NULL DEFAULT 'instagram_meta',
            admin_notes TEXT NOT NULL DEFAULT ''
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_recruitment_applications_created ON recruitment_applications(created_at DESC)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_recruitment_applications_job ON recruitment_applications(job_slug)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_recruitment_applications_status ON recruitment_applications(application_status)")
    conn.execute("""
        CREATE TABLE IF NOT EXISTS recruitment_application_status_history (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            application_id TEXT NOT NULL,
            status TEXT NOT NULL,
            changed_at TEXT NOT NULL,
            admin_notes TEXT NOT NULL DEFAULT '',
            FOREIGN KEY (application_id) REFERENCES recruitment_applications(application_id)
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_recruitment_status_history_application ON recruitment_application_status_history(application_id, changed_at)")
    conn.execute("""
        CREATE TABLE IF NOT EXISTS ad_creative_applications (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            application_id TEXT NOT NULL UNIQUE,
            client_submission_id TEXT NOT NULL UNIQUE,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            application_status TEXT NOT NULL DEFAULT 'new',
            job_public_id TEXT NOT NULL,
            job_version TEXT NOT NULL DEFAULT '',
            job_snapshot_json TEXT NOT NULL DEFAULT '{}',
            intention TEXT NOT NULL,
            answers_json TEXT NOT NULL DEFAULT '{}',
            name TEXT NOT NULL,
            email TEXT NOT NULL,
            phone TEXT NOT NULL DEFAULT '',
            age_band TEXT NOT NULL,
            privacy_consent_at TEXT NOT NULL,
            partner_consent_at TEXT NOT NULL,
            consent_version TEXT NOT NULL,
            utm_source TEXT NOT NULL DEFAULT '',
            utm_medium TEXT NOT NULL DEFAULT '',
            utm_campaign TEXT NOT NULL DEFAULT '',
            utm_term TEXT NOT NULL DEFAULT '',
            utm_content TEXT NOT NULL DEFAULT '',
            fbclid TEXT NOT NULL DEFAULT '',
            meta_campaign_id TEXT NOT NULL DEFAULT '',
            meta_adset_id TEXT NOT NULL DEFAULT '',
            meta_ad_id TEXT NOT NULL DEFAULT '',
            meta_placement TEXT NOT NULL DEFAULT '',
            landing_page TEXT NOT NULL DEFAULT '/career-check/',
            first_touch_at TEXT NOT NULL DEFAULT '',
            last_touch_at TEXT NOT NULL DEFAULT '',
            source TEXT NOT NULL DEFAULT 'instagram_meta',
            admin_notes TEXT NOT NULL DEFAULT ''
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_ad_creative_applications_created ON ad_creative_applications(created_at DESC)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_ad_creative_applications_status ON ad_creative_applications(application_status)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_ad_creative_applications_job ON ad_creative_applications(job_public_id)")
    existing_columns = {row[1] for row in conn.execute("PRAGMA table_info(ad_creative_applications)")}
    for name, definition in (
        ("line_link_status", "TEXT NOT NULL DEFAULT 'not_requested'"),
        ("line_user_id", "TEXT NOT NULL DEFAULT ''"),
        ("line_display_name", "TEXT NOT NULL DEFAULT ''"),
        ("line_linked_at", "TEXT NOT NULL DEFAULT ''"),
        ("line_reference", "TEXT NOT NULL DEFAULT ''"),
    ):
        if name not in existing_columns:
            conn.execute(f"ALTER TABLE ad_creative_applications ADD COLUMN {name} {definition}")
    conn.execute("""
        CREATE TABLE IF NOT EXISTS ad_creative_line_tokens (
            token_hash TEXT PRIMARY KEY,
            application_id TEXT NOT NULL,
            reference TEXT NOT NULL,
            expires_at TEXT NOT NULL,
            used_at TEXT NOT NULL DEFAULT '',
            FOREIGN KEY (application_id) REFERENCES ad_creative_applications(application_id)
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_ad_creative_line_tokens_application ON ad_creative_line_tokens(application_id)")
    conn.execute("""
        CREATE TABLE IF NOT EXISTS ad_creative_application_status_history (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            application_id TEXT NOT NULL,
            status TEXT NOT NULL,
            changed_at TEXT NOT NULL,
            admin_notes TEXT NOT NULL DEFAULT '',
            FOREIGN KEY (application_id) REFERENCES ad_creative_applications(application_id)
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_ad_creative_status_history_application ON ad_creative_application_status_history(application_id, changed_at)")
    # HPのお問い合わせ。既存の表には手を加えず、新しい表として追加する
    conn.execute("""
        CREATE TABLE IF NOT EXISTS contact_inquiries (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            inquiry_id TEXT NOT NULL UNIQUE,
            client_submission_id TEXT NOT NULL UNIQUE,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            inquiry_status TEXT NOT NULL DEFAULT 'new',
            form_type TEXT NOT NULL,
            name TEXT NOT NULL,
            email TEXT NOT NULL,
            phone TEXT NOT NULL,
            company TEXT NOT NULL DEFAULT '',
            occupation TEXT NOT NULL DEFAULT '',
            inquiry_type TEXT NOT NULL,
            message TEXT NOT NULL,
            privacy_consent_at TEXT NOT NULL,
            privacy_policy_version TEXT NOT NULL,
            page_url TEXT NOT NULL DEFAULT '',
            admin_notes TEXT NOT NULL DEFAULT ''
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_contact_inquiries_created ON contact_inquiries(created_at DESC)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_contact_inquiries_status ON contact_inquiries(inquiry_status)")
    conn.execute("""
        CREATE TABLE IF NOT EXISTS contact_inquiry_status_history (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            inquiry_id TEXT NOT NULL,
            status TEXT NOT NULL,
            changed_at TEXT NOT NULL,
            admin_notes TEXT NOT NULL DEFAULT '',
            FOREIGN KEY (inquiry_id) REFERENCES contact_inquiries(inquiry_id)
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_contact_inquiry_status_history_inquiry ON contact_inquiry_status_history(inquiry_id, changed_at)")
    seed_articles(conn)
    conn.commit()
    conn.close()


def save_booking(session_data: dict) -> bool:
    """予約をDBに保存。新規挿入時True、既存（重複）ならFalseを返す"""
    metadata = session_data.get("metadata", {})
    session_id = session_data.get("id", "")
    short_id = session_id[-8:] if session_id else ""
    amount = session_data.get("amount_total", 0)
    if amount and isinstance(amount, int) and amount > 1000:
        pass  # already in yen
    else:
        amount = int(metadata.get("price", 0))

    conn = get_db()
    try:
        conn.execute("""
            INSERT OR IGNORE INTO bookings
            (booking_id, created_at, training_type, training_name, training_date,
             customer_name, customer_email, customer_phone, customer_company,
             amount, payment_status, stripe_session_id)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'paid', ?)
        """, (
            short_id,
            datetime.now().strftime("%Y-%m-%d %H:%M"),
            metadata.get("training_type", ""),
            metadata.get("training_name", ""),
            metadata.get("training_date", ""),
            metadata.get("customer_name", ""),
            metadata.get("customer_email", ""),
            metadata.get("customer_phone", ""),
            metadata.get("customer_company", ""),
            amount,
            session_id,
        ))
        conn.commit()
        inserted = conn.total_changes > 0
        if inserted:
            print(f"[予約保存] {metadata.get('customer_name', '')} - {metadata.get('training_name', '')} ({metadata.get('training_date', '')})")
        else:
            print(f"[予約スキップ] session_id={session_id} は既に記録済み")
        return inserted
    finally:
        conn.close()


def resolve_training(training_type: str, data: Optional[dict] = None):
    """case_interview_new/mid → case_interview へのフォールバックを一元化"""
    if data is None:
        data = load_training_dates()
    training = data.get(training_type)
    if not training and training_type in ("case_interview_new", "case_interview_mid"):
        training = data.get("case_interview")
    return training


def _count_used_slots(conn: sqlite3.Connection, training_type: str, date: str) -> int:
    training = resolve_training(training_type)
    type_name = training.get("name", "") if training else ""
    booking_count = conn.execute(
        "SELECT COUNT(*) FROM bookings WHERE training_name = ? AND training_date = ?",
        (type_name, date)
    ).fetchone()[0]
    career_application_count = 0
    if training_type in ("case_interview", "case_interview_new", "case_interview_mid"):
        career_application_count = conn.execute(
            "SELECT COUNT(*) FROM career_applications WHERE appointment = ? AND appointment_mode = 'selected' AND application_status != 'closed'",
            (date,),
        ).fetchone()[0]
    return booking_count + career_application_count


def count_bookings_for_date(training_type: str, date: str) -> int:
    conn = get_db()
    count = _count_used_slots(conn, training_type, date)
    conn.close()
    return count


def load_training_dates():
    with open(TRAINING_DATES_PATH, "r", encoding="utf-8") as f:
        return json.load(f)


# --- 紹介コード ---
def load_referral_codes() -> dict:
    """紹介コード一覧を読み込む（無ければ空構造）"""
    try:
        with open(REFERRAL_CODES_PATH, "r", encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {"codes": []}


def save_referral_codes(data: dict):
    """紹介コード一覧を保存"""
    try:
        REFERRAL_CODES_PATH.parent.mkdir(parents=True, exist_ok=True)
        with open(REFERRAL_CODES_PATH, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
    except Exception as e:
        print(f"[紹介コード] 保存失敗: {e}")


def find_referral_code(code: str) -> Optional[dict]:
    """大文字小文字無視でコードを検索（戻り値は元データへの参照）"""
    if not code:
        return None
    code_norm = code.strip().upper()
    data = load_referral_codes()
    for entry in data.get("codes", []):
        if entry.get("code", "").strip().upper() == code_norm:
            return entry
    return None


def validate_referral_code(code: str, training_type: str = "") -> dict:
    """
    紹介コードを検証し、適用情報を返す。
    戻り値: {"valid": bool, "reason": str, "discount_type": "rate"|"amount", "discount_value": ..., "label": "..."}
    """
    entry = find_referral_code(code)
    if not entry:
        return {"valid": False, "reason": "コードが見つかりません"}
    if not entry.get("active", True):
        return {"valid": False, "reason": "現在停止中のコードです"}

    # 期限チェック
    expires = entry.get("expires", "")
    if expires:
        try:
            today = datetime.now().date()
            exp_date = datetime.strptime(expires, "%Y-%m-%d").date()
            if today > exp_date:
                return {"valid": False, "reason": f"有効期限切れ（{expires}まで）"}
        except ValueError:
            pass

    # 利用上限チェック
    max_uses = entry.get("max_uses")
    used_count = entry.get("used_count", 0)
    if max_uses is not None and used_count >= max_uses:
        return {"valid": False, "reason": "利用上限に達しています"}

    # 対象研修種別チェック
    applies_to = entry.get("applies_to", []) or []
    if applies_to and training_type:
        # case_interview_new/mid → case_interview の正規化を反映
        normalized = "case_interview" if training_type in ("case_interview_new", "case_interview_mid") else training_type
        if normalized not in applies_to and training_type not in applies_to:
            return {"valid": False, "reason": "対象外の研修種別です"}

    discount_type = entry.get("discount_type", "amount")
    discount_value = entry.get("discount_value", 0)

    if discount_type == "rate":
        label = f"{int(discount_value * 100)}% OFF"
    else:
        label = f"¥{int(discount_value):,} 割引"

    return {
        "valid": True,
        "reason": "適用可能",
        "code": entry.get("code", ""),
        "discount_type": discount_type,
        "discount_value": discount_value,
        "label": label,
        "note": entry.get("note", ""),
    }


def calc_discounted_total(original_total: int, validation: dict) -> int:
    """検証済みコード情報から割引後の合計金額を計算"""
    if not validation.get("valid"):
        return original_total
    dtype = validation.get("discount_type")
    dval = validation.get("discount_value", 0)
    if dtype == "rate":
        discounted = int(round(original_total * (1 - float(dval))))
    elif dtype == "amount":
        discounted = int(original_total - int(dval))
    else:
        discounted = original_total
    # 0円以下は0円に丸める（Stripeは50円未満決済不可なので、最低50円に）
    return max(50, discounted)


def increment_referral_use(code: str):
    """紹介コードの利用回数を+1"""
    if not code:
        return
    code_norm = code.strip().upper()
    data = load_referral_codes()
    changed = False
    for entry in data.get("codes", []):
        if entry.get("code", "").strip().upper() == code_norm:
            entry["used_count"] = entry.get("used_count", 0) + 1
            changed = True
            break
    if changed:
        save_referral_codes(data)
        print(f"[紹介コード] 利用カウント+1: {code_norm}")


# --- メール送信 ---
def _send_email_via_resend(to_email: str, subject: str, html_body: str) -> bool:
    """Resend HTTPS API でメール送信。失敗時 False を返す"""
    try:
        from_addr = f"{RESEND_FROM_NAME} <{RESEND_FROM_EMAIL}>"
        print(f"[Resend] 送信試行 FROM={from_addr} TO={to_email} subject={subject[:50]}")
        payload = {
            "from": from_addr,
            "to": [to_email],
            "subject": subject,
            "html": html_body,
        }
        data = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(
            "https://api.resend.com/emails",
            data=data,
            headers={
                "Authorization": f"Bearer {RESEND_API_KEY}",
                "Content-Type": "application/json",
                "User-Agent": "SYMMETRY-Lab-Booking/1.0",
                "Accept": "application/json",
            },
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=20) as resp:
            body = resp.read().decode("utf-8")
            if 200 <= resp.status < 300:
                print(f"[Resend送信成功] {subject} → {to_email} (status={resp.status})")
                return True
            print(f"[Resend送信失敗] status={resp.status} body={body[:300]}")
            return False
    except urllib.error.HTTPError as e:
        try:
            err_body = e.read().decode("utf-8")
        except Exception:
            err_body = str(e)
        print(f"[Resend送信失敗] HTTPError {e.code}: {err_body[:300]}")
        return False
    except Exception as e:
        print(f"[Resend送信失敗] {type(e).__name__}: {e}")
        traceback.print_exc()
        return False


def _send_email_via_smtp(to_email: str, subject: str, html_body: str) -> bool:
    """従来の SMTP 経由でメール送信。失敗時 False を返す"""
    if not SMTP_EMAIL or not SMTP_PASSWORD:
        print(f"[メール] SMTP未設定のためスキップ: {subject} → {to_email}")
        return False
    try:
        msg = MIMEMultipart("alternative")
        msg["From"] = f"SYMMETRY Lab <{SMTP_EMAIL}>"
        msg["To"] = to_email
        msg["Subject"] = subject
        msg.attach(MIMEText(html_body, "html", "utf-8"))

        smtp_host = os.getenv("SMTP_HOST", "smtp.office365.com")
        smtp_port = int(os.getenv("SMTP_PORT", "587"))

        # 465: SSL接続 / 587: STARTTLS / その他: STARTTLS（後方互換）
        if smtp_port == 465:
            with smtplib.SMTP_SSL(smtp_host, smtp_port, timeout=20) as server:
                server.login(SMTP_EMAIL, SMTP_PASSWORD)
                server.sendmail(SMTP_EMAIL, to_email, msg.as_string())
        else:
            with smtplib.SMTP(smtp_host, smtp_port, timeout=20) as server:
                server.starttls()
                server.login(SMTP_EMAIL, SMTP_PASSWORD)
                server.sendmail(SMTP_EMAIL, to_email, msg.as_string())

        print(f"[SMTP送信成功] {subject} → {to_email}")
        return True
    except Exception as e:
        print(f"[SMTP送信失敗] {subject} → {to_email}: {e}")
        traceback.print_exc()
        return False


def send_email(to_email: str, subject: str, html_body: str) -> bool:
    """
    メール送信（Resend優先、フォールバックでSMTP）。
    RESEND_API_KEY が設定されていれば Resend (HTTPS API) を使用。
    未設定または失敗時は SMTP を試行。
    """
    if not to_email:
        return False

    # 1) Resend を優先（HTTPS API。Render等のSMTPブロック環境でも確実に送れる）
    if RESEND_API_KEY:
        # Resend が設定されている場合、SMTPフォールバックは行わない。
        # Render Free プランは SMTP アウトバウンドをブロックするためタイムアウトで遅延するだけ。
        return _send_email_via_resend(to_email, subject, html_body)

    # 2) RESEND_API_KEY 未設定時のみ SMTP を試行（ローカル開発などで利用）
    return _send_email_via_smtp(to_email, subject, html_body)


def _career_application_email_html(application: dict, audience: str) -> str:
    name = html.escape(application.get("name", ""))
    appointment = html.escape(application.get("appointment") or "後日調整")
    appointment_note = "希望日時" if application.get("appointment_mode") == "selected" else "相談日時"
    message = html.escape(application.get("message", "")) or "（記載なし）"
    application_id = html.escape(application.get("application_id", ""))
    if audience == "admin":
        return f"""
        <div style="font-family:Arial,'Noto Sans JP',sans-serif;line-height:1.8;color:#1f2937;max-width:680px;">
          <h1 style="font-size:20px;border-bottom:3px solid #36c9e6;padding-bottom:12px;">コンサル転職相談の新規申込</h1>
          <p>管理画面で詳細を確認してください。</p>
          <table style="border-collapse:collapse;width:100%;">
            <tr><th style="text-align:left;padding:8px;background:#f3f4f6;">申込ID</th><td style="padding:8px;">{application_id}</td></tr>
            <tr><th style="text-align:left;padding:8px;background:#f3f4f6;">氏名</th><td style="padding:8px;">{name}</td></tr>
            <tr><th style="text-align:left;padding:8px;background:#f3f4f6;">メール</th><td style="padding:8px;">{html.escape(application.get("email", ""))}</td></tr>
            <tr><th style="text-align:left;padding:8px;background:#f3f4f6;">電話番号</th><td style="padding:8px;">{html.escape(application.get("phone", ""))}</td></tr>
            <tr><th style="text-align:left;padding:8px;background:#f3f4f6;">現在の業界・職種</th><td style="padding:8px;">{html.escape(application.get("industry", ""))} / {html.escape(application.get("job", ""))}</td></tr>
            <tr><th style="text-align:left;padding:8px;background:#f3f4f6;">希望領域</th><td style="padding:8px;">{html.escape(application.get("area", ""))}</td></tr>
            <tr><th style="text-align:left;padding:8px;background:#f3f4f6;">{appointment_note}</th><td style="padding:8px;">{appointment}</td></tr>
            <tr><th style="text-align:left;padding:8px;background:#f3f4f6;">流入元</th><td style="padding:8px;">{html.escape(application.get("source", "unknown"))}</td></tr>
            <tr><th style="text-align:left;padding:8px;background:#f3f4f6;">GCLID / キャンペーン</th><td style="padding:8px;">{html.escape(application.get("gclid", "") or "なし")} / {html.escape(application.get("utm_campaign", "") or "なし")}</td></tr>
          </table>
          <h2 style="font-size:16px;margin-top:24px;">相談内容</h2>
          <p style="white-space:pre-wrap;background:#f8fafc;padding:12px;">{message}</p>
        </div>
        """
    return f"""
    <div style="font-family:Arial,'Noto Sans JP',sans-serif;line-height:1.8;color:#1f2937;max-width:680px;">
      <h1 style="font-size:20px;border-bottom:3px solid #36c9e6;padding-bottom:12px;">無料相談のお申込みを受け付けました</h1>
      <p>{name} 様</p>
      <p>コンサル転職支援の無料相談へお申込みいただきありがとうございます。担当者が内容を確認のうえ、ご連絡します。</p>
      <p><strong>{appointment_note}：</strong>{appointment}</p>
      <p style="font-size:13px;color:#667085;">このメールは申込受付のお知らせです。日時を選択した場合も、担当者からの連絡をもって確定となります。</p>
      <p style="font-size:13px;color:#667085;">申込ID：{application_id}</p>
    </div>
    """


def send_career_application_notifications(application: dict) -> None:
    """保存済みの申込について、管理者と申込者へ通知する。通知失敗は申込結果を変更しない。"""
    admin_recipients = get_admin_emails()
    admin_subject = "【SYMMETRY Lab】コンサル転職相談の新規申込"
    admin_html = _career_application_email_html(application, "admin")
    if not admin_recipients:
        print("[コンサル転職相談] ADMIN_EMAIL未設定のため管理者通知をスキップ")
    for recipient in admin_recipients:
        try:
            send_email(recipient, admin_subject, admin_html)
        except Exception as exc:
            print(f"[コンサル転職相談] 管理者通知に失敗 ({recipient}): {exc}")

    applicant_email = application.get("email", "")
    if applicant_email:
        try:
            send_email(
                applicant_email,
                "【SYMMETRY Lab】無料相談のお申込みを受け付けました",
                _career_application_email_html(application, "applicant"),
            )
        except Exception as exc:
            print(f"[コンサル転職相談] 申込者通知に失敗 ({applicant_email}): {exc}")


# --- HPのお問い合わせ ---
# 対応状況：新規 → 対応中 → 対応済み。営業メールやいたずらは「対象外」にする
CONTACT_INQUIRY_STATUSES = {"new", "in_progress", "completed", "excluded"}
CONTACT_FORM_TYPES = {"general", "consulting"}
CONTACT_FORM_LABELS = {"general": "お問い合わせページ", "consulting": "コンサルティングのご相談（サービスページ）"}
# 選択肢はフォームの <option> と一致させる。一致しない値は改ざんとみなして受け付けない
CONTACT_OCCUPATION_CHOICES = {"法人", "社会人", "大学院生", "大学生", "高校生", "その他"}
CONTACT_INQUIRY_TYPE_CHOICES = {
    "general": {"対策講座について", "転職支援について", "コンサルティングについて（法人の方）", "無料相談のお申込み", "法人でのお申込み", "その他"},
    "consulting": {"戦略コンサルティング", "ITコンサルティング", "その他"},
}


def _jst_display(value: str) -> str:
    """保存済みのUTC日時（ISO形式）を、メール表示用の日本時間の文字列にする。"""
    try:
        moment = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return str(value or "")
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(JST).strftime("%Y年%m月%d日 %H:%M")


def _contact_inquiry_email_html(inquiry: dict, audience: str) -> str:
    """お問い合わせの通知メール本文を作る。audience は admin（社内）か inquirer（お問い合わせした方）。"""
    def esc(key: str) -> str:
        """値をHTMLに埋め込めるようにエスケープする（入力値をそのまま出さないため）。"""
        return html.escape(str(inquiry.get(key) or ""))

    message = esc("message") or "（記載なし）"
    form_label = html.escape(CONTACT_FORM_LABELS.get(inquiry.get("form_type", ""), ""))
    received = html.escape(_jst_display(inquiry.get("created_at", "")))
    if audience == "admin":
        rows = [
            ("受付日時", received), ("フォーム", form_label), ("お問い合わせ種別", esc("inquiry_type")),
            ("会社名", esc("company") or "—"), ("氏名", esc("name")), ("メール", esc("email")),
            ("電話番号", esc("phone")), ("ご職業・ご身分", esc("occupation") or "—"),
            ("送信ページ", esc("page_url") or "—"), ("受付ID", esc("inquiry_id")),
        ]
        table = "".join(
            f'<tr><th style="text-align:left;padding:8px;background:#f3f4f6;white-space:nowrap;">{label}</th><td style="padding:8px;">{value}</td></tr>'
            for label, value in rows
        )
        return f"""
        <div style="font-family:Arial,'Noto Sans JP',sans-serif;line-height:1.8;color:#1f2937;max-width:680px;">
          <h1 style="font-size:20px;border-bottom:3px solid #36c9e6;padding-bottom:12px;">HPから新しいお問い合わせが届きました</h1>
          <p>管理画面の「お問い合わせ」タブで対応状況を更新してください。</p>
          <table style="border-collapse:collapse;width:100%;">{table}</table>
          <h2 style="font-size:16px;margin-top:24px;">お問い合わせ内容</h2>
          <p style="white-space:pre-wrap;background:#f8fafc;padding:12px;">{message}</p>
        </div>
        """
    # 送信者向けの受付メールには、自由記述の本文を載せない。
    # メールアドレスの持ち主確認をしていないため、第三者のアドレスを入れて任意の文面を送らせる悪用を防ぐ
    # （既存のコンサル転職相談の受付メールと同じ方針）
    return f"""
    <div style="font-family:Arial,'Noto Sans JP',sans-serif;line-height:1.8;color:#1f2937;max-width:680px;">
      <h1 style="font-size:20px;border-bottom:3px solid #36c9e6;padding-bottom:12px;">お問い合わせを受け付けました</h1>
      <p>{esc("name")} 様</p>
      <p>SYMMETRY Labへお問い合わせいただきありがとうございます。担当者が内容を確認のうえ、ご連絡します。</p>
      <p><strong>お問い合わせ種別：</strong>{esc("inquiry_type")}</p>
      <p style="font-size:13px;color:#667085;">このメールは受付のお知らせです。お心当たりのない場合は破棄してください。</p>
      <p style="font-size:13px;color:#667085;">受付ID：{esc("inquiry_id")}</p>
    </div>
    """


def send_contact_inquiry_notifications(inquiry: dict) -> None:
    """保存済みのお問い合わせについて、社内と送信者へ通知する。

    お問い合わせ自体はDBに保存済みのため、通知に失敗しても受付結果は変えない。
    失敗はサーバーログに残し、内容は管理画面の「お問い合わせ」タブで確認できる。
    """
    inquiry_id = inquiry.get("inquiry_id", "")
    admin_recipients = [r.strip() for r in CONTACT_NOTIFICATION_EMAIL.split(",") if r.strip()]
    if not admin_recipients:
        print(f"[お問い合わせ] CONTACT_NOTIFICATION_EMAIL未設定のため社内通知をスキップ (ID={inquiry_id})")
    form_label = CONTACT_FORM_LABELS.get(inquiry.get("form_type", ""), "お問い合わせ")
    admin_subject = f"【SYMMETRY Lab】新しいお問い合わせ（{form_label}）"
    admin_html = _contact_inquiry_email_html(inquiry, "admin")
    for recipient in admin_recipients:
        try:
            if not send_email(recipient, admin_subject, admin_html):
                print(f"[お問い合わせ] 社内通知メールを送信できませんでした ({recipient}, ID={inquiry_id})")
        except Exception as exc:
            print(f"[お問い合わせ] 社内通知に失敗 ({recipient}, ID={inquiry_id}): {exc}")

    inquirer_email = inquiry.get("email", "")
    if inquirer_email:
        try:
            if not send_email(
                inquirer_email,
                "【SYMMETRY Lab】お問い合わせを受け付けました",
                _contact_inquiry_email_html(inquiry, "inquirer"),
            ):
                print(f"[お問い合わせ] 受付確認メールを送信できませんでした (ID={inquiry_id})")
        except Exception as exc:
            print(f"[お問い合わせ] 受付確認メールに失敗 (ID={inquiry_id}): {exc}")


def _ad_creative_application_email_html(application: dict, audience: str) -> str:
    """Instagram広告LPの登録通知メールを生成する。"""
    name = html.escape(application.get("name", ""))
    application_id = html.escape(application.get("application_id", ""))
    if audience == "admin":
        return f"""
        <div style="font-family:Arial,'Noto Sans JP',sans-serif;line-height:1.8;color:#1f2937;max-width:680px;">
          <h1 style="font-size:20px;border-bottom:3px solid #36c9e6;padding-bottom:12px;">Instagram LPから新しい登録がありました</h1>
          <table style="border-collapse:collapse;width:100%;">
            <tr><th style="text-align:left;padding:8px;background:#f3f4f6;">申込ID</th><td style="padding:8px;">{application_id}</td></tr>
            <tr><th style="text-align:left;padding:8px;background:#f3f4f6;">氏名</th><td style="padding:8px;">{name}</td></tr>
            <tr><th style="text-align:left;padding:8px;background:#f3f4f6;">メールアドレス</th><td style="padding:8px;">{html.escape(application.get("email", ""))}</td></tr>
            <tr><th style="text-align:left;padding:8px;background:#f3f4f6;">電話番号</th><td style="padding:8px;">{html.escape(application.get("phone", ""))}</td></tr>
            <tr><th style="text-align:left;padding:8px;background:#f3f4f6;">流入元</th><td style="padding:8px;">{html.escape(application.get("utm_source", "") or "instagram_meta")}</td></tr>
            <tr><th style="text-align:left;padding:8px;background:#f3f4f6;">広告キャンペーン</th><td style="padding:8px;">{html.escape(application.get("utm_campaign", "") or "未設定")}</td></tr>
          </table>
          <p>詳しい回答と流入情報は、申込IDを使って管理画面で確認してください。</p>
        </div>
        """

    line_instructions = (
        "<p>続けて、公式LINEに表示されるメッセージを送信してください。担当者から初回面談についてLINEでご案内します。</p>"
        if application.get("line_required") else ""
    )
    receipt_title = "入力内容を受け付けました" if application.get("line_required") else "キャリア情報の登録を受け付けました"
    receipt_body = "入力内容を受け付けました。" if application.get("line_required") else "登録を受け付けました。"
    return f"""
    <div style="font-family:Arial,'Noto Sans JP',sans-serif;line-height:1.8;color:#1f2937;max-width:680px;">
      <h1 style="font-size:20px;border-bottom:3px solid #36c9e6;padding-bottom:12px;">{receipt_title}</h1>
      <p>{name} 様</p>
      <p>SYMMETRY Labのキャリア情報ページをご利用いただきありがとうございます。{receipt_body}</p>
      <p>受付ID：{application_id}</p>
      {line_instructions}
      <p>このフォームは求人への応募ではありません。登録情報はSYMMETRY Lab内で確認し、キャリア・求人情報のご案内等に利用します。求人企業等への情報提供や応募の取次は行いません。</p>
      <p style="font-size:13px;color:#667085;">このメールに心当たりがない場合は、<a href="mailto:info@symmetrylab.jp">info@symmetrylab.jp</a>までご連絡ください。</p>
    </div>
    """


def send_ad_creative_application_notifications(application: dict) -> None:
    """保存済みのInstagram広告LP登録について、社内と申込者へ受付通知を送る。"""
    admin_recipients = [
        recipient.strip()
        for recipient in AD_CREATIVE_NOTIFICATION_EMAIL.split(",")
        if recipient.strip()
    ]
    admin_subject = "【SYMMETRY Lab】Instagram LPの新規登録"
    admin_html = _ad_creative_application_email_html(application, "admin")
    if not admin_recipients:
        print("[Instagram LP] AD_CREATIVE_NOTIFICATION_EMAIL未設定のため社内通知をスキップ")
    for recipient in admin_recipients:
        try:
            if not send_email(recipient, admin_subject, admin_html):
                print(f"[Instagram LP] 社内通知メールを送信できませんでした ({recipient})")
        except Exception as exc:
            print(f"[Instagram LP] 社内通知に失敗 ({recipient}): {exc}")

    applicant_email = application.get("email", "")
    if applicant_email:
        try:
            if not send_email(
                applicant_email,
                "【SYMMETRY Lab】入力内容を受け付けました" if application.get("line_required") else "【SYMMETRY Lab】キャリア情報の登録を受け付けました",
                _ad_creative_application_email_html(application, "applicant"),
            ):
                print(f"[Instagram LP] 申込者への受付メールを送信できませんでした (ID={application.get('application_id', '')})")
        except Exception as exc:
            print(f"[Instagram LP] 申込者への受付メールに失敗 (ID={application.get('application_id', '')}): {exc}")


def send_booking_confirmation(metadata: dict, amount: int):
    """予約確認メールを顧客に送信"""
    customer_name = metadata.get("customer_name", "")
    customer_email = metadata.get("customer_email", "")
    training_name = metadata.get("training_name", "")
    training_date = metadata.get("training_date", "")
    sessions = metadata.get("sessions", "1")

    if not customer_email:
        return

    subject = f"【SYMMETRY Lab】{training_name} お申込み確認"

    html = f"""
    <div style="max-width:600px;margin:0 auto;font-family:'Helvetica Neue',Arial,sans-serif;color:#1F2937;line-height:1.8;">
      <div style="border-top:3px solid #36C9E6;padding:40px 32px;">
        <h1 style="font-size:20px;font-weight:700;color:#1F2937;margin:0 0 8px;">
          お申込みありがとうございます
        </h1>
        <p style="font-size:13px;color:#6B7280;margin:0 0 32px;">
          SYMMETRY Lab株式会社
        </p>

        <p style="font-size:15px;">
          {customer_name} 様<br><br>
          この度は <strong>{training_name}</strong> にお申込みいただき、誠にありがとうございます。<br>
          以下の内容でご予約を承りました。
        </p>

        <div style="background:#F9FAFB;border-left:3px solid #36C9E6;padding:20px 24px;margin:28px 0;border-radius:2px;">
          <table style="width:100%;font-size:14px;border-collapse:collapse;">
            <tr>
              <td style="padding:8px 0;color:#6B7280;width:140px;">プログラム</td>
              <td style="padding:8px 0;font-weight:600;">{training_name}</td>
            </tr>
            <tr>
              <td style="padding:8px 0;color:#6B7280;">日程</td>
              <td style="padding:8px 0;font-weight:600;">{training_date}</td>
            </tr>
            <tr>
              <td style="padding:8px 0;color:#6B7280;">セッション数</td>
              <td style="padding:8px 0;font-weight:600;">{sessions}回</td>
            </tr>
            <tr style="border-top:1px solid #E5E7EB;">
              <td style="padding:12px 0 8px;color:#6B7280;">お支払い金額</td>
              <td style="padding:12px 0 8px;font-weight:700;font-size:18px;color:#36C9E6;">
                ¥{amount:,}
              </td>
            </tr>
          </table>
        </div>

        <h2 style="font-size:15px;font-weight:700;color:#1F2937;margin:32px 0 12px;">
          今後の流れ
        </h2>
        <ol style="font-size:14px;padding-left:20px;color:#4B5563;">
          <li style="margin-bottom:8px;">本メールで予約内容をご確認ください</li>
          <li style="margin-bottom:8px;">担当者よりTeamsリンクをメールでお送りします</li>
          <li style="margin-bottom:8px;">お時間になりましたらTeamsにてご参加ください</li>
        </ol>

        <p style="font-size:14px;color:#4B5563;margin-top:28px;">
          ご不明点がございましたら、お気軽にご連絡ください。<br>
          お会いできることを楽しみにしております。
        </p>

        <div style="border-top:1px solid #E5E7EB;margin-top:40px;padding-top:20px;">
          <p style="font-size:12px;color:#9CA3AF;margin:0;">
            SYMMETRY Lab株式会社<br>
            Email: {SMTP_EMAIL}<br>
            Web: https://symmetrylab.jp
          </p>
        </div>
      </div>
    </div>
    """

    send_email(customer_email, subject, html)

    # 管理者にも通知
    admin_subject = f"[新規予約] {customer_name}様 - {training_name} ({training_date})"
    admin_html = f"""
    <div style="font-family:sans-serif;font-size:14px;color:#333;line-height:1.8;">
      <h2 style="color:#36C9E6;">新規予約通知</h2>
      <table style="border-collapse:collapse;">
        <tr><td style="padding:4px 16px 4px 0;color:#888;">氏名</td><td><strong>{customer_name}</strong></td></tr>
        <tr><td style="padding:4px 16px 4px 0;color:#888;">メール</td><td>{customer_email}</td></tr>
        <tr><td style="padding:4px 16px 4px 0;color:#888;">電話</td><td>{metadata.get('customer_phone', '')}</td></tr>
        <tr><td style="padding:4px 16px 4px 0;color:#888;">プログラム</td><td>{training_name}</td></tr>
        <tr><td style="padding:4px 16px 4px 0;color:#888;">日程</td><td>{training_date}</td></tr>
        <tr><td style="padding:4px 16px 4px 0;color:#888;">セッション数</td><td>{sessions}回</td></tr>
        <tr><td style="padding:4px 16px 4px 0;color:#888;">金額</td><td><strong>¥{amount:,}</strong></td></tr>
      </table>
    </div>
    """
    for admin in get_admin_emails():
        send_email(admin, admin_subject, admin_html)


# --- LINE Messaging API ---
def send_line_push(user_id: str, messages: list) -> bool:
    """LINE Push API でメッセージ送信"""
    if not LINE_CHANNEL_ACCESS_TOKEN or not user_id:
        return False
    try:
        req = urllib.request.Request(
            "https://api.line.me/v2/bot/message/push",
            method="POST",
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {LINE_CHANNEL_ACCESS_TOKEN}",
            },
            data=json.dumps({"to": user_id, "messages": messages}).encode("utf-8"),
        )
        with urllib.request.urlopen(req, timeout=10) as res:
            res.read()
        print(f"[LINE送信成功] → {user_id}")
        return True
    except Exception as e:
        print(f"[LINE送信失敗] {e}")
        traceback.print_exc()
        return False


def send_line_booking_notification(metadata: dict, amount: int):
    """予約完了後、LINEトークに確認メッセージ送信"""
    company = metadata.get("customer_company", "")
    if not company.startswith("LINE:"):
        return
    user_id = company.replace("LINE:", "").strip()
    if not user_id:
        return

    customer_name = metadata.get("customer_name", "")
    training_name = metadata.get("training_name", "")
    training_date = metadata.get("training_date", "")
    sessions = metadata.get("sessions", "1")

    bubble = {
        "type": "bubble",
        "header": {
            "type": "box",
            "layout": "vertical",
            "backgroundColor": "#36C9E6",
            "paddingAll": "16px",
            "contents": [
                {"type": "text", "text": "予約完了", "color": "#FFFFFF", "weight": "bold", "size": "lg"},
                {"type": "text", "text": "SYMMETRY Lab", "color": "#EBF9FC", "size": "xs", "margin": "sm"},
            ],
        },
        "body": {
            "type": "box",
            "layout": "vertical",
            "paddingAll": "16px",
            "contents": [
                {"type": "text", "text": f"{customer_name} 様", "weight": "bold", "size": "md"},
                {"type": "text", "text": "お申込みありがとうございます。", "size": "sm", "color": "#6B7280", "margin": "sm", "wrap": True},
                {"type": "separator", "margin": "lg"},
                {
                    "type": "box", "layout": "vertical", "margin": "lg", "spacing": "sm",
                    "contents": [
                        {"type": "box", "layout": "baseline", "contents": [
                            {"type": "text", "text": "プログラム", "size": "xs", "color": "#6B7280", "flex": 3},
                            {"type": "text", "text": training_name, "size": "xs", "flex": 5, "wrap": True, "weight": "bold"},
                        ]},
                        {"type": "box", "layout": "baseline", "contents": [
                            {"type": "text", "text": "希望日時", "size": "xs", "color": "#6B7280", "flex": 3},
                            {"type": "text", "text": training_date, "size": "xs", "flex": 5, "wrap": True, "weight": "bold"},
                        ]},
                        {"type": "box", "layout": "baseline", "contents": [
                            {"type": "text", "text": "セッション数", "size": "xs", "color": "#6B7280", "flex": 3},
                            {"type": "text", "text": f"{sessions}回", "size": "xs", "flex": 5, "weight": "bold"},
                        ]},
                        {"type": "box", "layout": "baseline", "contents": [
                            {"type": "text", "text": "お支払い", "size": "xs", "color": "#6B7280", "flex": 3},
                            {"type": "text", "text": f"¥{amount:,}", "size": "sm", "flex": 5, "weight": "bold", "color": "#36C9E6"},
                        ]},
                    ],
                },
                {"type": "separator", "margin": "lg"},
                {"type": "text", "text": "担当者より24時間以内にご連絡いたします。", "size": "xs", "color": "#6B7280", "margin": "lg", "wrap": True},
            ],
        },
    }

    messages = [
        {"type": "flex", "altText": f"{training_name} お申込み完了", "contents": bubble},
    ]
    send_line_push(user_id, messages)


CAREER_APPLICATION_STATUSES = {
    "new", "contacted", "qualified_candidate", "agent_referral",
    "interview", "joined", "closed"
}

CAREER_APPLICATION_CHOICES = {
    "industry": {"金融・保険", "IT・インターネット", "メーカー", "商社・物流", "広告・メディア", "官公庁・非営利", "小売・サービス", "医療・ヘルスケア", "コンサルティング", "その他"},
    "job": {"営業・事業開発", "企画・マーケティング", "経営企画・管理", "IT・エンジニア", "金融専門職", "コンサルタント", "その他"},
    "experience": {"1~3年目", "4~6年目", "7~10年目", "11年目以上"},
    # 年収・転職時期は Instagram広告（career-check）の選択肢に合わせた。旧フォームの値も過去データ・キャッシュ済みページ向けに受け付ける
    "income": {
        "〜399万円", "400〜599万円", "600〜799万円", "800〜999万円", "1,000〜1,499万円", "1,500〜1,999万円", "2,000万円以上",
        "300万円未満", "300~600万円未満", "600~800万円未満", "800~1000万円未満", "1000万円以上",
    },
    "area": {"戦略", "総合", "IT", "その他", "未定"},
    "timing": {
        "1か月以内", "2〜3か月以内", "4〜6か月以内", "7か月以降", "時期未定・情報収集中",
        "3カ月以内", "3カ月～6カ月以内", "6ヶ月～1年以内", "1年以上先", "時期未定",
    },
    "status": {"情報収集中", "応募前・準備中", "応募・選考中", "内定・オファーあり"},
}

# Instagram広告（career-check）の質問項目のうち、旧フォームになかったもの
CAREER_APPLICATION_AD_CHOICES = {
    "education": ("最終学歴", {"大学院", "大学", "高専", "短大・専門学校", "高校", "その他"}),
    "priority": ("次の選択で最も大切にしたいこと", {
        "仕事内容・ポジション", "年収・待遇", "専門性・スキル", "成長機会・裁量",
        "勤務地・通勤条件", "働き方・ワークライフバランス", "まだ決めていない",
    }),
}


RECRUITMENT_APPLICATION_STATUSES = {
    "new", "contacted", "interview_scheduled", "interview_completed",
    "sent_to_wius", "applied", "in_selection", "placed", "rejected",
}

AD_CREATIVE_APPLICATION_STATUSES = {
    "new", "contacted", "closed", "rejected",
}

AD_CREATIVE_CONSENT_VERSION = os.getenv(
    "AD_CREATIVE_CONSENT_VERSION", "career-check-privacy-2026-11-26-v8"
).strip() or "career-check-privacy-2026-11-26-v8"
AD_CREATIVE_LINE_CONSENT_VERSION = "career-check-line-2026-11-05-v1"

AD_CREATIVE_CHOICES = {
    "intention": {"soon", "info", "not_collected"},
    "q2_timing": {"1か月以内", "2〜3か月以内", "4〜6か月以内", "7か月以降", "時期未定・情報収集中"},
    "q3_income": {"〜399万円", "400〜599万円", "600〜799万円", "800〜999万円", "1,000〜1,499万円", "1,500〜1,999万円", "2,000万円以上"},
    "q5_education": {"大学院", "大学", "高専", "短大・専門学校", "高校", "その他"},
    "q8_priority": {"仕事内容・ポジション", "年収・待遇", "専門性・スキル", "成長機会・裁量", "勤務地・通勤条件", "働き方・ワークライフバランス", "まだ決めていない"},
}

AD_CREATIVE_INDUSTRY_CHOICES = {
    "コンサルティング・専門サービス", "IT・通信・インターネット", "メーカー・製造",
    "金融・保険", "商社・卸売", "不動産・建設", "小売・消費財", "医療・ヘルスケア",
    "広告・メディア", "人材・教育", "物流・運輸", "エネルギー・インフラ・公共",
    "その他", "その他（具体的な希望はQ9へ）", "まだ決めていない",
}
AD_CREATIVE_ROLE_CHOICES = {
    "経営・事業企画", "戦略・経営コンサルタント", "業務・ITコンサルタント",
    "プロジェクト管理・PMO", "営業・営業企画", "マーケティング・広報",
    "商品・サービス企画", "ITエンジニア・データ・AI", "技術・研究開発",
    "財務・経理・金融専門職", "人事・組織・採用", "オペレーション・SCM・物流",
    "その他", "まだ決まっていない",
}
AD_CREATIVE_PRIORITY_CHOICES = {
    "仕事内容・ポジション", "年収・待遇", "専門性・スキル", "成長機会・裁量",
    "勤務地・通勤条件", "働き方・ワークライフバランス", "その他",
}


def _ad_creative_line_ready() -> bool:
    return bool(
        AD_CREATIVE_LINE_ENABLED
        and re.fullmatch(r"@[A-Za-z0-9._-]{1,100}", AD_CREATIVE_LINE_ID)
        and AD_CREATIVE_LINE_CHANNEL_SECRET
        and AD_CREATIVE_LINE_CHANNEL_ACCESS_TOKEN
    )


def _issue_ad_creative_line_link(conn, application_id: str, now: datetime) -> dict:
    """Create a short-lived, single-use message code for this saved application."""
    token = "SL-" + secrets.token_urlsafe(18)
    reference = token[-8:]
    conn.execute(
        "INSERT INTO ad_creative_line_tokens (token_hash, application_id, reference, expires_at) VALUES (?, ?, ?, ?)",
        (hashlib.sha256(token.encode("ascii")).hexdigest(), application_id, reference,
         (now + timedelta(days=7)).isoformat(timespec="seconds")),
    )
    conn.execute(
        "UPDATE ad_creative_applications SET line_link_status = 'pending', line_reference = ? "
        "WHERE application_id = ? AND line_link_status != 'linked'",
        (reference, application_id),
    )
    message = f"面談について相談を希望します。\n受付番号：{token}"
    return {"message_url": f"https://line.me/R/oaMessage/{quote(AD_CREATIVE_LINE_ID, safe='')}/?{quote(message, safe='')}"}


def _finish_ad_creative_line_link(application_id: str, user_id: str, reply_token: str) -> None:
    """Fetch the chat display name and acknowledge only a successfully linked message."""
    headers = {"Authorization": f"Bearer {AD_CREATIVE_LINE_CHANNEL_ACCESS_TOKEN}"}
    try:
        req = urllib.request.Request(f"https://api.line.me/v2/bot/profile/{quote(user_id, safe='')}", headers=headers)
        with urllib.request.urlopen(req, timeout=5) as response:
            profile = json.load(response)
        display_name = str(profile.get("displayName") or "")[:200]
        if display_name:
            conn = get_db()
            try:
                conn.execute("UPDATE ad_creative_applications SET line_display_name = ? WHERE application_id = ? AND line_user_id = ?", (display_name, application_id, user_id))
                conn.commit()
            finally:
                conn.close()
    except (OSError, ValueError, TypeError):
        print("[Instagram LP] LINE表示名を取得できませんでした")
    if not reply_token:
        return
    body = json.dumps({"replyToken": reply_token, "messages": [{"type": "text", "text": "ご連絡ありがとうございます。担当者が内容を確認し、初回面談についてこちらのLINEでご案内します。"}]}, ensure_ascii=False).encode("utf-8")
    try:
        req = urllib.request.Request("https://api.line.me/v2/bot/message/reply", data=body, headers={**headers, "Content-Type": "application/json"}, method="POST")
        with urllib.request.urlopen(req, timeout=5):
            pass
    except OSError:
        print("[Instagram LP] LINE受付メッセージを送信できませんでした")


@app.post("/api/ad-creative/line-webhook", include_in_schema=False)
async def ad_creative_line_webhook(request: Request, background_tasks: BackgroundTasks):
    # Allow LINE's signed webhook verification before enabling the LP funnel.
    if not AD_CREATIVE_LINE_CHANNEL_SECRET:
        raise HTTPException(status_code=503, detail="LINE連携の設定が完了していません")
    body = await request.body()
    signature = base64.b64encode(hmac.new(AD_CREATIVE_LINE_CHANNEL_SECRET.encode("utf-8"), body, hashlib.sha256).digest()).decode("ascii")
    if not hmac.compare_digest(signature, request.headers.get("x-line-signature", "")):
        raise HTTPException(status_code=403, detail="署名が正しくありません")
    try:
        payload = json.loads(body)
        events = payload.get("events", [])
        if not isinstance(events, list):
            raise ValueError("invalid events")
    except (ValueError, TypeError, AttributeError):
        raise HTTPException(status_code=400, detail="データが正しくありません")
    if not AD_CREATIVE_LINE_ENABLED:
        return {"ok": True}
    if not _ad_creative_line_ready():
        raise HTTPException(status_code=503, detail="LINE連携の設定が完了していません")
    for event in events:
        if not isinstance(event, dict) or event.get("type") != "message":
            continue
        source, message = event.get("source") or {}, event.get("message") or {}
        if not isinstance(source, dict) or not isinstance(message, dict) or source.get("type") != "user" or message.get("type") != "text":
            continue
        user_id = source.get("userId", "")
        match = re.search(r"受付番号[：:]\s*(SL-[A-Za-z0-9_-]{24})(?![A-Za-z0-9_-])", str(message.get("text", "")))
        if not isinstance(user_id, str) or not re.fullmatch(r"U[0-9a-fA-F]{32}", user_id) or not match:
            continue
        token_hash = hashlib.sha256(match.group(1).encode("ascii")).hexdigest()
        now = datetime.now(JST).isoformat(timespec="seconds")
        conn = get_db()
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT t.application_id, t.reference, t.expires_at, t.used_at, a.line_link_status, a.line_user_id FROM ad_creative_line_tokens t JOIN ad_creative_applications a ON a.application_id = t.application_id WHERE t.token_hash = ?", (token_hash,)).fetchone()
            if not row or row["used_at"] or row["expires_at"] <= now or row["line_link_status"] == "linked":
                conn.rollback()
                continue
            conn.execute("UPDATE ad_creative_line_tokens SET used_at = ? WHERE token_hash = ?", (now, token_hash))
            conn.execute("UPDATE ad_creative_applications SET line_link_status = 'linked', line_user_id = ?, line_linked_at = ?, line_reference = ? WHERE application_id = ?", (user_id, now, row["reference"], row["application_id"]))
            conn.commit()
            background_tasks.add_task(_finish_ad_creative_line_link, row["application_id"], user_id, str(event.get("replyToken") or ""))
        finally:
            conn.close()
    return {"ok": True}


def load_ad_creative_jobs() -> dict:
    """広告用の公開可否を分離した求人データを読み込む。"""
    try:
        with open(AD_CREATIVE_JOBS_PATH, "r", encoding="utf-8") as f:
            raw = json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {}
    if not isinstance(raw, list):
        return {}
    jobs = {}
    for item in raw:
        if not isinstance(item, dict):
            continue
        public_id = str(item.get("public_id", "")).strip()
        if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,39}", public_id):
            jobs[public_id] = item
    return jobs


def get_ad_creative_job(public_id: str, require_application: bool = False) -> Optional[dict]:
    job = load_ad_creative_jobs().get(public_id)
    if not job or job.get("status") not in {"published", "sample", "draft"}:
        return None
    if require_application and (
        job.get("status") != "published"
        or job.get("application_enabled") is not True
        or job.get("is_sample") is True
    ):
        return None
    return job


def _public_ad_creative_job(job: dict) -> dict:
    return {
        key: value
        for key, value in job.items()
        if not key.startswith("_") and key not in {"source_url", "source_checked_at", "internal_note"}
    }


def load_recruitment_jobs() -> dict:
    """求人LPで公開するfixtureを読み込む。公開データのみを対象にする。"""
    try:
        with open(RECRUITMENT_JOBS_PATH, "r", encoding="utf-8") as f:
            raw = json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {}

    if isinstance(raw, list):
        jobs = {
            item.get("slug"): item
            for item in raw
            if isinstance(item, dict) and item.get("slug")
        }
    elif isinstance(raw, dict):
        jobs = {
            slug: item
            for slug, item in raw.items()
            if isinstance(item, dict) and item.get("slug", slug)
        }
    else:
        return {}

    # A public ID is part of the ad URL contract.  Fail closed when a fixture
    # contains an invalid or duplicated ID instead of serving an ambiguous LP.
    public_id_owners = {}
    for slug, job in jobs.items():
        public_id = str(job.get("public_id") or job.get("job_id") or "").strip()
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,39}", public_id):
            job["_invalid_public_id"] = True
            continue
        previous_slug = public_id_owners.get(public_id)
        if previous_slug:
            jobs[previous_slug]["_invalid_public_id"] = True
            job["_invalid_public_id"] = True
        else:
            public_id_owners[public_id] = slug
    return jobs


def get_recruitment_job(job_slug: str, require_application: bool = False) -> Optional[dict]:
    job = load_recruitment_jobs().get(job_slug)
    if not job or job.get("_invalid_public_id") or job.get("status") not in {"published", "sample"}:
        return None
    if require_application and (
        job.get("status") != "published"
        or job.get("application_enabled") is not True
        or job.get("is_sample") is True
    ):
        return None
    return job


def get_recruitment_job_by_public_id(public_id: str) -> Optional[dict]:
    for job in load_recruitment_jobs().values():
        if not job.get("_invalid_public_id") and str(job.get("public_id") or job.get("job_id") or "") == public_id:
            return job if job.get("status") in {"published", "sample"} else None
    return None


def _career_trim(value: str, field_name: str, max_length: int, required: bool = False) -> str:
    value = (value or "").strip()
    if required and not value:
        raise HTTPException(status_code=422, detail=f"{field_name}は必須です")
    if len(value) > max_length:
        raise HTTPException(status_code=422, detail=f"{field_name}が長すぎます")
    return value


def _validate_recruitment_application(req: RecruitmentApplicationRequest) -> RecruitmentApplicationRequest:
    if req.website.strip():
        raise HTTPException(status_code=422, detail="申込を受け付けられませんでした")
    req.client_submission_id = _career_trim(req.client_submission_id, "申込識別子", 100, required=True)
    if not re.fullmatch(r"[A-Za-z0-9_-]{10,100}", req.client_submission_id):
        raise HTTPException(status_code=422, detail="申込識別子が正しくありません")
    req.job_slug = _career_trim(req.job_slug, "求人識別子", 80, required=True).lower()
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,79}", req.job_slug) or not get_recruitment_job(req.job_slug, require_application=True):
        raise HTTPException(status_code=422, detail="求人が見つからないか、現在受付していません")

    req.name = _career_trim(req.name, "氏名", 120, required=True)
    req.email = _career_trim(req.email, "メールアドレス", 254, required=True)
    if not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", req.email):
        raise HTTPException(status_code=422, detail="メールアドレスの形式が正しくありません")
    req.phone = _career_trim(req.phone, "電話番号", 40, required=True)
    if len(re.sub(r"[^0-9]", "", req.phone)) < 7:
        raise HTTPException(status_code=422, detail="電話番号の形式が正しくありません")
    if req.age < 18 or req.age > 80:
        raise HTTPException(status_code=422, detail="年齢の入力内容を確認してください")

    req.current_job = _career_trim(req.current_job, "現在の職種", 120, required=True)
    req.experience_years = _career_trim(req.experience_years, "社会人経験年数", 40, required=True)
    if req.experience_years not in {"1年未満", "1〜3年", "4〜6年", "7〜10年", "11年以上"}:
        raise HTTPException(status_code=422, detail="社会人経験年数の選択肢が正しくありません")
    req.preferred_location = _career_trim(req.preferred_location, "希望勤務地", 80, required=True)
    if req.preferred_location not in {"東京23区", "東京近郊", "大阪", "その他の地域", "全国可", "未定"}:
        raise HTTPException(status_code=422, detail="希望勤務地の選択肢が正しくありません")
    req.timing = _career_trim(req.timing, "転職希望時期", 80, required=True)
    if req.timing not in {"すぐに", "3カ月以内", "3〜6カ月以内", "6カ月〜1年以内", "1年以上先", "時期未定"}:
        raise HTTPException(status_code=422, detail="転職希望時期の選択肢が正しくありません")
    req.motivation = _career_trim(req.motivation, "相談内容", 2000)

    for field_name, label, max_length in (
        ("utm_source", "utm_source", 200),
        ("utm_medium", "utm_medium", 200),
        ("utm_campaign", "utm_campaign", 200),
        ("utm_term", "utm_term", 200),
        ("utm_content", "utm_content", 200),
        ("fbclid", "fbclid", 500),
        ("meta_campaign_id", "MetaキャンペーンID", 200),
        ("meta_adset_id", "Meta広告セットID", 200),
        ("meta_ad_id", "Meta広告ID", 200),
        ("meta_placement", "Meta掲載面", 120),
        ("landing_page", "ランディングページ", 500),
        ("first_touch_at", "初回流入日時", 80),
        ("last_touch_at", "最終流入日時", 80),
    ):
        setattr(req, field_name, _career_trim(getattr(req, field_name), label, max_length))
    application_job = get_recruitment_job(req.job_slug, require_application=True)
    landing_url = urlparse(req.landing_page)
    if landing_url.scheme or landing_url.netloc:
        raise HTTPException(status_code=422, detail="ランディングページが正しくありません")
    landing_path = landing_url.path.rstrip("/") + "/"
    public_id = str(application_job.get("public_id") or application_job.get("job_id") or "")
    is_current_public_lp = landing_path == f"/jobs/{public_id}/"
    legacy_query_slugs = [
        value
        for key in ("job", "job_slug")
        for value in parse_qs(landing_url.query).get(key, [])
        if value
    ]
    is_legacy_job_lp = landing_path == f"/recruitment/{req.job_slug}/"
    is_legacy_root_lp = (
        landing_path in {"/recruitment/", "/recruitment/index.html/"}
        and legacy_query_slugs
        and all(value == req.job_slug for value in legacy_query_slugs)
    )
    is_legacy_recruitment_lp = is_legacy_job_lp or is_legacy_root_lp
    if not (is_current_public_lp or is_legacy_recruitment_lp):
        raise HTTPException(status_code=422, detail="ランディングページが正しくありません")
    if not req.privacy_consent:
        raise HTTPException(status_code=422, detail="プライバシーポリシーへの同意が必要です")
    if not req.partner_consent:
        raise HTTPException(status_code=422, detail="提携事業者への情報共有に関する説明への同意が必要です")
    return req


def _validate_career_appointment(appointment: str, appointment_mode: str) -> tuple[str, str]:
    appointment = _career_trim(appointment, "相談希望日時", 40)
    appointment_mode = _career_trim(appointment_mode, "相談希望日時の選択方法", 20)
    if not appointment:
        return appointment, appointment_mode
    if appointment_mode not in ("selected", "later"):
        raise HTTPException(status_code=422, detail="相談希望日時の選択方法が正しくありません")
    if appointment_mode == "later":
        return appointment, appointment_mode
    try:
        appointment_dt = datetime.strptime(appointment, "%Y-%m-%d %H:%M").replace(tzinfo=JST)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="相談希望日時の形式が正しくありません") from exc
    if appointment_dt < datetime.now(JST):
        raise HTTPException(status_code=422, detail="過去の日時は選択できません")
    is_weekend = appointment_dt.weekday() >= 5
    allowed = (9 <= appointment_dt.hour <= 20) if is_weekend else (19 <= appointment_dt.hour <= 23)
    if allowed and appointment_dt.minute == 0:
        return appointment, appointment_mode
    raise HTTPException(status_code=422, detail="相談可能時間外の日時です")


def _ensure_career_appointment_available(conn: sqlite3.Connection, appointment: str) -> None:
    if not appointment:
        return
    training = resolve_training("case_interview")
    if not training:
        raise HTTPException(status_code=409, detail="相談可能な日時を確認できません")
    date, time = appointment.split(" ", 1)
    if date in training.get("blocked_dates", []):
        raise HTTPException(status_code=409, detail="選択した日は現在受付していません")
    available_slots = training.get("available_slots", {})
    configured_times = available_slots.get(date) if available_slots else None
    if available_slots and configured_times is None:
        raise HTTPException(status_code=409, detail="選択した日程は現在受付していません")
    if configured_times is not None and time not in configured_times:
        raise HTTPException(status_code=409, detail="選択した時間は現在受付していません")
    if configured_times is None and time not in training.get("time_slots", []):
        raise HTTPException(status_code=409, detail="選択した時間は現在受付していません")

    used_slots = _count_used_slots(conn, "case_interview", appointment)
    if used_slots >= int(training.get("max_capacity", 0)):
        raise HTTPException(status_code=409, detail="選択した時間は満席です。別の日時をお選びください")


def _validate_career_application(req: CareerApplicationRequest) -> CareerApplicationRequest:
    if req.website.strip():
        raise HTTPException(status_code=422, detail="申込を受け付けられませんでした")
    req.client_submission_id = _career_trim(req.client_submission_id, "申込識別子", 100, required=True)
    if not re.fullmatch(r"[A-Za-z0-9_-]{10,100}", req.client_submission_id):
        raise HTTPException(status_code=422, detail="申込識別子が正しくありません")
    req.name = _career_trim(req.name, "氏名", 120, required=True)
    req.email = _career_trim(req.email, "メールアドレス", 254, required=True)
    if not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", req.email):
        raise HTTPException(status_code=422, detail="メールアドレスの形式が正しくありません")
    req.phone = _career_trim(req.phone, "電話番号", 40, required=True)
    if len(re.sub(r"[^0-9]", "", req.phone)) < 7:
        raise HTTPException(status_code=422, detail="電話番号の形式が正しくありません")

    required_fields = (
        ("industry", "現在の業界"), ("job", "現在の職種"),
        ("experience", "社会人経験年数"), ("income", "現在の年収帯"),
        ("area", "希望するコンサル領域"), ("timing", "転職希望時期"),
        ("status", "現在の転職活動・選考状況"),
    )
    for field_name, label in required_fields:
        setattr(req, field_name, _career_trim(getattr(req, field_name), label, 120, required=True))
        value = getattr(req, field_name)
        if field_name == "area":
            selected_areas = [item.strip() for item in value.split("、") if item.strip()]
            if not selected_areas or len(selected_areas) != len(set(selected_areas)) or not all(
                item in CAREER_APPLICATION_CHOICES["area"] for item in selected_areas
            ):
                raise HTTPException(status_code=422, detail=f"{label}の選択肢が正しくありません")
        elif value not in CAREER_APPLICATION_CHOICES[field_name]:
            raise HTTPException(status_code=422, detail=f"{label}の選択肢が正しくありません")
    req.message = _career_trim(req.message, "相談内容", 5000)
    # 広告フォーム由来の項目（年齢・最終学歴・重視条件）。未送信（旧フォーム）は許容し、送られた値だけ検証して message 末尾へ追記する
    extra_lines = []
    req.age = _career_trim(req.age, "年齢", 3)
    if req.age:
        # isdigit() は「²」などもTrueになり int() で例外（500）になるため、半角数字だけを受け付ける
        if not re.fullmatch(r"[0-9]{1,3}", req.age) or not 18 <= int(req.age) <= 80:
            raise HTTPException(status_code=422, detail="年齢は18〜80の数字で入力してください")
        extra_lines.append(f"【年齢】{int(req.age)}歳")
    for field_name, (label, choices) in CAREER_APPLICATION_AD_CHOICES.items():
        value = _career_trim(getattr(req, field_name), label, 120)
        setattr(req, field_name, value)
        if value:
            if value not in choices:
                raise HTTPException(status_code=422, detail=f"{label}の選択肢が正しくありません")
            extra_lines.append(f"【{label}】{value}")
    if extra_lines:
        extra_block = "\n".join(extra_lines)
        req.message = f"{req.message}\n\n---\n{extra_block}" if req.message else extra_block
    req.gclid = _career_trim(req.gclid, "gclid", 500)
    req.gbraid = _career_trim(req.gbraid, "gbraid", 500)
    req.wbraid = _career_trim(req.wbraid, "wbraid", 500)
    req.utm_source = _career_trim(req.utm_source, "utm_source", 200)
    req.utm_medium = _career_trim(req.utm_medium, "utm_medium", 200)
    req.utm_campaign = _career_trim(req.utm_campaign, "utm_campaign", 200)
    req.utm_term = _career_trim(req.utm_term, "utm_term", 200)
    req.utm_content = _career_trim(req.utm_content, "utm_content", 200)
    req.landing_page = _career_trim(req.landing_page, "ランディングページ", 500)
    req.first_touch_at = _career_trim(req.first_touch_at, "初回流入日時", 80)
    req.last_touch_at = _career_trim(req.last_touch_at, "最終流入日時", 80)
    req.appointment, req.appointment_mode = _validate_career_appointment(req.appointment, req.appointment_mode)
    if not req.consent:
        raise HTTPException(status_code=422, detail="個人情報の取扱いへの同意が必要です")
    return req


def _career_origin_allowed(request: Request) -> bool:
    origin = request.headers.get("origin", "").rstrip("/")
    if not origin:
        return False
    origin_url = urlparse(origin)
    base_url = urlparse(BASE_URL)
    allowed = {
        BASE_URL.rstrip("/"),
        "http://127.0.0.1:8000",
        "http://localhost:8000",
    }
    if origin in allowed:
        return True
    return (
        base_url.hostname in {"127.0.0.1", "localhost"}
        and origin_url.scheme == "http"
        and origin_url.hostname in {"127.0.0.1", "localhost"}
    )


def _validate_contact_inquiry(req: ContactInquiryRequest) -> ContactInquiryRequest:
    """お問い合わせ内容を検証し、前後の空白を除いた値に整える。不正な場合は422を返す。"""
    if req.website.strip():
        raise HTTPException(status_code=422, detail="お問い合わせを受け付けられませんでした")
    req.client_submission_id = _career_trim(req.client_submission_id, "送信識別子", 100, required=True)
    if not re.fullmatch(r"[A-Za-z0-9_-]{10,100}", req.client_submission_id):
        raise HTTPException(status_code=422, detail="送信識別子が正しくありません")
    if req.form_type not in CONTACT_FORM_TYPES:
        raise HTTPException(status_code=422, detail="フォームの種類が正しくありません")
    # 文字数の上限は、既存の申込フォーム（コンサル転職相談）と同じ基準にそろえる
    req.name = _career_trim(req.name, "氏名", 120, required=True)
    req.email = _career_trim(req.email, "メールアドレス", 254, required=True)
    if not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", req.email):
        raise HTTPException(status_code=422, detail="メールアドレスの形式が正しくありません")
    req.phone = _career_trim(req.phone, "電話番号", 40, required=True)
    if len(re.sub(r"[^0-9]", "", req.phone)) < 7:
        raise HTTPException(status_code=422, detail="電話番号の形式が正しくありません")
    req.inquiry_type = _career_trim(req.inquiry_type, "お問い合わせ種別", 120, required=True)
    if req.inquiry_type not in CONTACT_INQUIRY_TYPE_CHOICES[req.form_type]:
        raise HTTPException(status_code=422, detail="お問い合わせ種別の選択肢が正しくありません")
    if req.form_type == "consulting":
        # 法人向けの相談なので会社名を必須にし、個人向けの「ご職業・ご身分」は持たない
        req.company = _career_trim(req.company, "会社名", 200, required=True)
        req.occupation = ""
    else:
        req.company = ""
        req.occupation = _career_trim(req.occupation, "ご職業・ご身分", 120, required=True)
        if req.occupation not in CONTACT_OCCUPATION_CHOICES:
            raise HTTPException(status_code=422, detail="ご職業・ご身分の選択肢が正しくありません")
    req.message = _career_trim(req.message, "お問い合わせ内容", 5000, required=True)
    req.page_url = _career_trim(req.page_url, "送信ページ", 500)
    if not req.privacy_consent:
        raise HTTPException(status_code=422, detail="プライバシーポリシーへの同意が必要です")
    return req


def _validate_ad_creative_answers(raw_answers: dict[str, Any]) -> dict[str, Any]:
    allowed_keys = {
        "form_version",
        "q2_industry", "q3_role", "q3_other", "q4_current_income", "q4_desired_income",
        "q4_minimum_income", "q5_location", "q6_work_style", "q7_timing", "q8_priority",
        "q8_other", "q9_management_experience", "q9_management_size", "q10_other",
    }
    unexpected_keys = set(raw_answers) - allowed_keys
    if unexpected_keys:
        raise HTTPException(status_code=422, detail="回答項目が正しくありません")

    answers: dict[str, Any] = {}
    form_version = raw_answers.get("form_version", "")
    if not isinstance(form_version, str) or form_version not in {"", "contact_last_v1", "contact_last_v2", "contact_last_v3", "contact_last_v4"}:
        raise HTTPException(status_code=422, detail="フォームの版が正しくありません")
    if form_version:
        answers["form_version"] = form_version
    compact_form = form_version in {"contact_last_v3", "contact_last_v4"}
    reduced_income_form = form_version == "contact_last_v4"
    if compact_form:
        removed_question_keys = {
            "q5_location", "q6_work_style", "q7_timing",
            "q9_management_experience", "q9_management_size", "q10_other",
        }
        if reduced_income_form:
            removed_question_keys.add("q4_minimum_income")
        raw_answers = {key: value for key, value in raw_answers.items() if key not in removed_question_keys}
    for key, label, choices, exclusive in (
        ("q2_industry", "希望業界", AD_CREATIVE_INDUSTRY_CHOICES, "まだ決めていない"),
        ("q3_role", "希望職種・仕事内容", AD_CREATIVE_ROLE_CHOICES, "まだ決めていない"),
        ("q8_priority", "重視する条件", AD_CREATIVE_PRIORITY_CHOICES, None),
    ):
        value = raw_answers.get(key)
        if not isinstance(value, list) or not value:
            raise HTTPException(status_code=422, detail=f"{label}を選択してください")
        selected = []
        for item in value:
            if not isinstance(item, str):
                raise HTTPException(status_code=422, detail=f"{label}の選択肢が正しくありません")
            cleaned = _career_trim(item, label, 120, required=True)
            if cleaned not in choices or cleaned in selected:
                raise HTTPException(status_code=422, detail=f"{label}の選択肢が正しくありません")
            selected.append(cleaned)
        if exclusive in selected and len(selected) > 1:
            raise HTTPException(status_code=422, detail=f"「{exclusive}」は他の選択肢と同時に選べません")
        if key == "q8_priority" and len(selected) > 3:
            raise HTTPException(status_code=422, detail="重視する条件は3つまで選択できます")
        answers[key] = selected

    text_fields = (
        ("q3_other", "希望職種・仕事内容（その他）", 500, "その他" in answers["q3_role"]),
        ("q4_current_income", "現在の年収", 120, True),
        ("q4_desired_income", "希望年収", 120, True),
        ("q4_minimum_income", "最低許容年収", 120, not reduced_income_form),
        ("q5_location", "希望勤務地", 500, not compact_form),
        ("q6_work_style", "働き方や制約", 1000, not compact_form),
        ("q8_other", "重視する条件（その他）", 500, "その他" in answers["q8_priority"]),
        ("q9_management_size", "マネジメントした組織の規模", 120, not compact_form and raw_answers.get("q9_management_experience") == "経験あり"),
        ("q10_other", "その他の希望", 1500, False),
    )
    for key, label, max_length, required in text_fields:
        value = raw_answers.get(key, "")
        if not isinstance(value, str):
            raise HTTPException(status_code=422, detail=f"{label}の入力が正しくありません")
        answers[key] = _career_trim(value, label, max_length, required=required)
    income_fields = [
        ("q4_current_income", "現在の年収"),
        ("q4_desired_income", "希望年収"),
    ]
    if not reduced_income_form:
        income_fields.append(("q4_minimum_income", "最低許容年収"))
    for key, label in income_fields:
        match = re.fullmatch(r"(0|[1-9]\d{0,3})万円", answers[key])
        amount = int(match.group(1)) if match else -1
        if amount < 0 or amount > 3000 or amount % 10:
            raise HTTPException(status_code=422, detail=f"{label}は0〜3,000万円の10万円刻みで選択してください")
    if "その他" not in answers["q3_role"] and answers["q3_other"]:
        raise HTTPException(status_code=422, detail="希望職種・仕事内容（その他）はその他を選択した場合だけ入力できます")
    if "その他" not in answers["q8_priority"] and answers["q8_other"]:
        raise HTTPException(status_code=422, detail="重視する条件（その他）はその他を選択した場合だけ入力できます")

    experience = raw_answers.get("q9_management_experience")
    if compact_form:
        experience = ""
    elif not isinstance(experience, str) or experience not in {"経験あり", "経験なし"}:
        raise HTTPException(status_code=422, detail="マネジメント経験を選択してください")
    answers["q9_management_experience"] = experience
    if not compact_form and experience == "経験なし" and answers["q9_management_size"]:
        raise HTTPException(status_code=422, detail="マネジメントした組織の規模は経験ありの場合だけ入力してください")

    timing = raw_answers.get("q7_timing")
    if compact_form:
        timing = ""
    elif not isinstance(timing, str):
        raise HTTPException(status_code=422, detail="転職希望時期を選択してください")
    if not compact_form:
        timing = _career_trim(timing, "転職希望時期", 20, required=True)
    if not compact_form and timing != "未定":
        match = re.fullmatch(r"(\d{4})-(\d{2})", timing)
        if not match:
            raise HTTPException(status_code=422, detail="転職希望時期の年月が正しくありません")
        year, month = (int(part) for part in match.groups())
        if not 1 <= month <= 12:
            raise HTTPException(status_code=422, detail="転職希望時期の年月が正しくありません")
        now = datetime.now(JST)
        if not (now.year, now.month) <= (year, month) <= (now.year + 5, now.month):
            raise HTTPException(status_code=422, detail="転職希望時期は今月から5年先まで選択してください")
    answers["q7_timing"] = timing
    if compact_form:
        for key in removed_question_keys:
            answers.pop(key, None)
    return answers


def _validate_ad_creative_application(req: AdCreativeApplicationRequest) -> AdCreativeApplicationRequest:
    if req.website.strip():
        raise HTTPException(status_code=422, detail="申込を受け付けられませんでした")
    req.client_submission_id = _career_trim(req.client_submission_id, "申込識別子", 100, required=True)
    if not re.fullmatch(r"[A-Za-z0-9_-]{10,100}", req.client_submission_id):
        raise HTTPException(status_code=422, detail="申込識別子が正しくありません")
    req.job_public_id = _career_trim(req.job_public_id, "求人識別子", 40)
    if req.job_public_id and (
        not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,39}", req.job_public_id)
        or not get_ad_creative_job(req.job_public_id, require_application=True)
    ):
        raise HTTPException(status_code=422, detail="求人が見つからないか、現在受付していません")

    req.intention = _career_trim(req.intention, "事前意向", 120, required=True)
    if req.intention not in AD_CREATIVE_CHOICES["intention"]:
        raise HTTPException(status_code=422, detail="事前意向が正しくありません")
    if req.answers:
        req.answers = _validate_ad_creative_answers(req.answers)
    else:
        for field_name, label in (
            ("q2_timing", "相談時期"),
            ("q3_income", "現在の年収帯"),
            ("q5_education", "最終学歴"),
            ("q8_priority", "重視条件"),
            ("q10_age", "年齢"),
        ):
            value = _career_trim(getattr(req, field_name), label, 120, required=True)
            setattr(req, field_name, value)
            allowed = AD_CREATIVE_CHOICES.get(field_name)
            if allowed is not None and value not in allowed:
                raise HTTPException(status_code=422, detail=f"{label}の選択肢が正しくありません")
        if not re.fullmatch(r"\d{1,2}", req.q10_age) or not 18 <= int(req.q10_age) <= 80:
            raise HTTPException(status_code=422, detail="年齢は18〜80の数字で入力してください")

    req.name = _career_trim(req.name, "氏名", 120, required=True)
    req.email = _career_trim(req.email, "メールアドレス", 254, required=True)
    if not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", req.email):
        raise HTTPException(status_code=422, detail="メールアドレスの形式が正しくありません")
    req.phone = _career_trim(req.phone, "電話番号", 40, required=True)
    if len(re.sub(r"[^0-9]", "", req.phone)) < 7:
        raise HTTPException(status_code=422, detail="電話番号の形式を確認してください")
    if not req.privacy_consent:
        raise HTTPException(status_code=422, detail="個人情報の取扱いへの同意が必要です")

    for field_name, label, max_length in (
        ("utm_source", "utm_source", 200),
        ("utm_medium", "utm_medium", 200),
        ("utm_campaign", "utm_campaign", 200),
        ("utm_term", "utm_term", 200),
        ("utm_content", "utm_content", 200),
        ("fbclid", "fbclid", 500),
        ("meta_campaign_id", "MetaキャンペーンID", 200),
        ("meta_adset_id", "Meta広告セットID", 200),
        ("meta_ad_id", "Meta広告ID", 200),
        ("meta_placement", "Meta掲載面", 120),
        ("landing_page", "ランディングページ", 500),
        ("first_touch_at", "初回流入日時", 80),
        ("last_touch_at", "最終流入日時", 80),
    ):
        setattr(req, field_name, _career_trim(getattr(req, field_name), label, max_length))

    landing_url = urlparse(req.landing_page)
    allowed_landing_paths = {"/career-check/", "/career-check", "/ad_creative/symmetrylab-career-quiz-lp.html"}
    if landing_url.scheme or landing_url.netloc or landing_url.path not in allowed_landing_paths:
        raise HTTPException(status_code=422, detail="ランディングページが正しくありません")
    return req


@app.post("/api/consulting-career/applications")
async def create_career_application(request: Request, background_tasks: BackgroundTasks, req: CareerApplicationRequest):
    if not _career_origin_allowed(request):
        raise HTTPException(status_code=403, detail="許可されていない送信元です")
    req = _validate_career_application(req)
    conn = get_db()
    try:
        conn.execute("BEGIN IMMEDIATE")
        existing = conn.execute(
            "SELECT application_id, created_at FROM career_applications WHERE client_submission_id = ?",
            (req.client_submission_id,),
        ).fetchone()
        if existing:
            conn.rollback()
            return {
                "ok": True,
                "duplicate": True,
                "application_id": existing["application_id"],
                "lead_id": existing["application_id"],
                "created_at": existing["created_at"],
            }

        _ensure_career_appointment_available(conn, req.appointment if req.appointment_mode == "selected" else "")
        application_id = str(uuid4())
        now = datetime.now().isoformat(timespec="seconds")
        source = "google_ads" if (req.gclid or req.gbraid or req.wbraid) else (req.utm_source or "unknown")
        conn.execute("""
            INSERT INTO career_applications (
                application_id, client_submission_id, created_at, updated_at,
                application_status, name, email, phone, industry, job,
                experience, income, area, timing, activity_status, message,
                appointment, appointment_mode, consent_at, privacy_policy_version,
                gclid, gbraid, wbraid, utm_source, utm_medium, utm_campaign,
                utm_term, utm_content, landing_page, first_touch_at, last_touch_at, source
            ) VALUES (?, ?, ?, ?, 'new', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (
            application_id, req.client_submission_id, now, now,
            req.name, req.email, req.phone, req.industry, req.job,
            req.experience, req.income, req.area, req.timing, req.status, req.message,
            req.appointment, req.appointment_mode, now,
            os.getenv("PRIVACY_POLICY_VERSION", "current"),
            req.gclid, req.gbraid, req.wbraid, req.utm_source, req.utm_medium,
            req.utm_campaign, req.utm_term, req.utm_content, req.landing_page,
            req.first_touch_at, req.last_touch_at, source,
        ))
        conn.execute(
            "INSERT INTO career_application_status_history (application_id, status, changed_at, admin_notes) VALUES (?, 'new', ?, '')",
            (application_id, now),
        )
        conn.commit()
        background_tasks.add_task(
            send_career_application_notifications,
            {
                "application_id": application_id,
                "created_at": now,
                "name": req.name,
                "email": req.email,
                "phone": req.phone,
                "industry": req.industry,
                "job": req.job,
                "area": req.area,
                "appointment": req.appointment,
                "appointment_mode": req.appointment_mode,
                "message": req.message,
                "source": source,
                "gclid": req.gclid,
                "utm_campaign": req.utm_campaign,
            },
        )
        return {"ok": True, "duplicate": False, "application_id": application_id, "lead_id": application_id, "created_at": now}
    except sqlite3.IntegrityError:
        conn.rollback()
        existing = conn.execute(
            "SELECT application_id, created_at FROM career_applications WHERE client_submission_id = ?",
            (req.client_submission_id,),
        ).fetchone()
        if existing:
            return {
                "ok": True,
                "duplicate": True,
                "application_id": existing["application_id"],
                "lead_id": existing["application_id"],
                "created_at": existing["created_at"],
            }
        raise HTTPException(status_code=500, detail="申込を保存できませんでした")
    finally:
        conn.close()


# --- APIエンドポイント ---
@app.get("/api/available-dates")
async def get_available_dates(training_type: str, date: str = ""):
    training = resolve_training(training_type)
    if not training:
        raise HTTPException(status_code=404, detail="研修種別が見つかりません")

    avail_slots = training.get("available_slots", {})
    time_slots = training.get("time_slots", [])

    if date:
        if date < datetime.now(JST).strftime("%Y-%m-%d"):
            return {"time_slots": []}
        if date in training.get("blocked_dates", []):
            return {"time_slots": []}
        # available_slotsが空なら全スロット許可、設定済みならその日のスロットのみ
        if avail_slots:
            allowed_times = avail_slots.get(date, [])
            if not allowed_times:
                return {"time_slots": []}
        else:
            allowed_times = time_slots

        available = []
        for slot in allowed_times:
            booked = count_bookings_for_date(training_type, f"{date} {slot}")
            remaining = training["max_capacity"] - booked
            if remaining > 0:
                available.append({"time": slot, "slots_remaining": remaining})
        return {"time_slots": available}

    # 日付一覧: available_slotsのキー
    available_dates = list(avail_slots.keys()) if avail_slots else []

    return {
        "training_name": training["name"],
        "price": training["price"],
        "price_label": training["price_label"],
        "time_slots": time_slots,
        "available_dates": available_dates,
        "available_slots": avail_slots,
        "blocked_dates": training.get("blocked_dates", []),
    }


@app.post("/api/create-checkout-session")
async def create_checkout_session(req: CheckoutRequest):
    # 入力の基本バリデーション（サーバ側でのリクエスト内容を必ずログに出す）
    print(f"[checkout] type={req.training_type} date={req.training_date!r} email={req.customer_email} sessions={req.sessions} notes_len={len(req.booking_notes)}")

    if not stripe.api_key:
        raise HTTPException(status_code=400, detail="サーバ設定エラー: 決済サービスが未設定です。管理者へお問い合わせください。")
    if not BASE_URL or not BASE_URL.startswith(("http://", "https://")):
        raise HTTPException(status_code=400, detail="サーバ設定エラー: BASE_URLが正しく設定されていません。")
    if not req.customer_email or "@" not in req.customer_email:
        raise HTTPException(status_code=400, detail="メールアドレスの形式が正しくありません。")
    if not req.customer_name.strip():
        raise HTTPException(status_code=400, detail="お名前が空です。")

    training = resolve_training(req.training_type)
    if not training:
        raise HTTPException(status_code=400, detail=f"無効な研修種別です: {req.training_type}")

    avail_slots = training.get("available_slots", {})
    # training_date は "2026-04-25 14:00" 形式を前提。先頭の日付のみ抽出
    date_part = req.training_date.split(" ")[0] if " " in req.training_date else req.training_date
    if avail_slots and date_part not in avail_slots:
        raise HTTPException(status_code=400, detail=f"この日程は予約可能日として設定されていません（{date_part}）")

    booked = count_bookings_for_date(req.training_type, req.training_date)
    if booked >= training["max_capacity"]:
        raise HTTPException(status_code=400, detail="この日程は定員に達しています")

    qty = max(1, int(req.sessions))

    # ケース面接対策はパッケージ価格（割引適用）。それ以外は単価×数量
    CASE_PACKAGE_PRICES = {1: 9000, 2: 17460, 3: 25650, 5: 41400, 10: 81000}
    if req.training_type in ("case_interview", "case_interview_new", "case_interview_mid") and qty in CASE_PACKAGE_PRICES:
        original_total = CASE_PACKAGE_PRICES[qty]
    else:
        original_total = training["price"] * qty

    # 紹介コード検証＆割引適用
    referral_validation = {"valid": False}
    discount_amount = 0
    if req.referral_code:
        referral_validation = validate_referral_code(req.referral_code, req.training_type)
        if referral_validation.get("valid"):
            discounted_total = calc_discounted_total(original_total, referral_validation)
            discount_amount = original_total - discounted_total
            total_price = discounted_total
        else:
            print(f"[checkout] 紹介コード無効: {req.referral_code} → {referral_validation.get('reason')}")
            raise HTTPException(
                status_code=400,
                detail=f"クーポンコードを適用できません: {referral_validation.get('reason', '無効なコードです')}"
            )
    else:
        total_price = original_total

    # Stripeのline_itemsは「単価×数量」モデルなので、合計額を unit_amount に入れて quantity=1 で渡す
    unit_amount = total_price
    stripe_quantity = 1

    # Stripe product name は250文字制限。日時部分だけを載せ、希望一覧は metadata へ
    name_with_qty = f"{training['name']} - {req.training_date}"
    if qty > 1:
        name_with_qty += f"（{qty}セッションパッケージ）"
    if len(name_with_qty) > 240:
        name_with_qty = name_with_qty[:237] + "..."

    # Stripe metadataは各value 500文字制限。booking_notesは念のため切り詰め
    notes = (req.booking_notes or "")[:490]

    try:
        session = stripe.checkout.Session.create(
            payment_method_types=["card"],
            line_items=[{
                "price_data": {
                    "currency": "jpy",
                    "product_data": {
                        "name": name_with_qty,
                        "description": f"SYMMETRY Lab {training['name']}"
                    },
                    "unit_amount": unit_amount,
                },
                "quantity": stripe_quantity,
            }],
            mode="payment",
            success_url=f"{BASE_URL}/booking.html?success=true&session_id={{CHECKOUT_SESSION_ID}}",
            cancel_url=f"{BASE_URL}/lp-case.html?canceled=true",
            customer_email=req.customer_email,
            metadata={
                "training_type": req.training_type,
                "training_name": training["name"],
                "training_date": req.training_date,
                "customer_name": req.customer_name,
                "customer_email": req.customer_email,
                "customer_phone": req.customer_phone,
                "customer_company": req.customer_company,
                "price": str(total_price),
                "original_price": str(original_total),
                "discount_amount": str(discount_amount),
                "referral_code": req.referral_code if referral_validation.get("valid") else "",
                "sessions": str(qty),
                "booking_notes": notes,
            }
        )
        print(f"[checkout] OK session={session.id}")
        return {"checkout_url": session.url}
    except stripe.error.StripeError as e:
        print(f"[checkout] StripeError: {type(e).__name__}: {e}")
        traceback.print_exc()
        # Stripeエラーは設定/入力起因が多いので400で返してUI側で文言を出せるように
        raise HTTPException(status_code=400, detail=f"決済セッションの作成に失敗しました: {str(e)}")
    except Exception as e:
        print(f"[checkout] Unexpected: {type(e).__name__}: {e}")
        traceback.print_exc()
        raise HTTPException(status_code=500, detail=f"予期しないエラーが発生しました: {str(e)}")


@app.get("/api/confirm-booking")
async def confirm_booking(session_id: str):
    try:
        session = stripe.checkout.Session.retrieve(session_id)
        if session.payment_status != "paid":
            raise HTTPException(status_code=400, detail="決済が完了していません")

        md = session.metadata
        session_data = {
            "id": session.id,
            "amount_total": session.amount_total,
            "metadata": {
                "training_type": md["training_type"] if "training_type" in md else "",
                "training_name": md["training_name"] if "training_name" in md else "",
                "training_date": md["training_date"] if "training_date" in md else "",
                "customer_name": md["customer_name"] if "customer_name" in md else "",
                "customer_email": md["customer_email"] if "customer_email" in md else "",
                "customer_phone": md["customer_phone"] if "customer_phone" in md else "",
                "customer_company": md["customer_company"] if "customer_company" in md else "",
                "price": md["price"] if "price" in md else "0",
            }
        }
        inserted = save_booking(session_data)
        print(f"[予約確認] session_id={session_id} inserted={inserted}")

        # 新規予約のときのみ通知送信＋紹介コード使用カウント（confirm-booking多重呼び出し対策）
        if inserted:
            amount = session_data.get("amount_total", 0)
            send_booking_confirmation(session_data["metadata"], amount)
            send_line_booking_notification(session_data["metadata"], amount)
            # 紹介コード使用回数を+1
            used_code = session_data["metadata"].get("referral_code", "")
            if used_code:
                increment_referral_use(used_code)
            return {"status": "ok", "message": "予約を記録しました"}
        else:
            return {"status": "ok", "message": "予約は既に記録済みです", "already_recorded": True}
    except stripe.error.StripeError as e:
        raise HTTPException(status_code=400, detail=f"セッション情報の取得に失敗: {str(e)}")


@app.post("/api/stripe-webhook")
async def stripe_webhook(request: Request):
    """
    Stripe Webhookエンドポイント。
    決済完了等のイベントを受信し、管理者にメール通知。
    また、フォールバックとして予約をDBに記録（confirm-bookingと多重実行されてもsave_bookingでスキップされる）。
    """
    payload = await request.body()
    sig_header = request.headers.get("Stripe-Signature", "")

    # 署名検証（本番・テスト両方のシークレットで試行）
    secrets_to_try = [s for s in [STRIPE_WEBHOOK_SECRET, STRIPE_WEBHOOK_SECRET_TEST] if s]

    if not secrets_to_try:
        print("[Webhook] STRIPE_WEBHOOK_SECRET / STRIPE_WEBHOOK_SECRET_TEST 未設定のため署名検証をスキップ（本番では必ず設定してください）")
        try:
            event = json.loads(payload.decode("utf-8"))
        except Exception as e:
            raise HTTPException(status_code=400, detail=f"Invalid payload: {e}")
    else:
        event = None
        last_err = None
        for secret in secrets_to_try:
            try:
                event = stripe.Webhook.construct_event(payload, sig_header, secret)
                break  # 検証成功
            except stripe.error.SignatureVerificationError as e:
                last_err = e
                continue
            except Exception as e:
                print(f"[Webhook] パース失敗: {e}")
                raise HTTPException(status_code=400, detail=f"Invalid payload: {e}")

        if event is None:
            print(f"[Webhook] 全シークレットで署名検証失敗: {last_err}")
            raise HTTPException(status_code=400, detail="Invalid signature")

    # event は stripe.Event オブジェクトまたは dict のどちらの可能性もある
    if isinstance(event, dict):
        event_type = event.get("type", "unknown")
        event_id = event.get("id", "")
    else:
        # stripe.Event オブジェクトは [] アクセス可、属性アクセスも可
        try:
            event_type = event["type"]
        except Exception:
            event_type = getattr(event, "type", "unknown")
        try:
            event_id = event["id"]
        except Exception:
            event_id = getattr(event, "id", "")
    print(f"[Webhook] 受信: type={event_type} id={event_id}")

    # checkout.session.completed のときに通知メール送信
    if event_type == "checkout.session.completed":
        # stripe.Event でも dict でも安全にアクセスできるようヘルパー
        def _safe_get(obj, key, default=None):
            if isinstance(obj, dict):
                return obj.get(key, default)
            try:
                v = obj[key]
                return v if v is not None else default
            except Exception:
                pass
            try:
                return getattr(obj, key, default)
            except Exception:
                return default

        data_obj = _safe_get(event, "data", {}) or {}
        session = _safe_get(data_obj, "object", {}) or {}
        session_id = _safe_get(session, "id", "") or ""
        amount_total = _safe_get(session, "amount_total", 0) or 0

        # Webhook payload の metadata は Python 3.14 環境で空に見える事がある
        # → session_id を使って Stripe API から確実に再取得
        md = {}
        if session_id and stripe.api_key:
            try:
                full_session = stripe.checkout.Session.retrieve(session_id)
                # full_session.metadata は dict ライクなオブジェクト
                raw_md = getattr(full_session, "metadata", None) or {}
                if hasattr(raw_md, "to_dict"):
                    md = raw_md.to_dict()
                else:
                    try:
                        md = dict(raw_md)
                    except Exception:
                        md = raw_md if isinstance(raw_md, dict) else {}
                # amount_total も再取得した方が確実
                amount_total = getattr(full_session, "amount_total", amount_total) or amount_total
                print(f"[Webhook] セッション再取得OK metadata_keys={list(md.keys())}")
            except Exception as e:
                print(f"[Webhook] セッション再取得失敗: {e} → payload の metadata で続行")
                md = _safe_get(session, "metadata", {}) or {}
                if not isinstance(md, dict):
                    try:
                        md = dict(md)
                    except Exception:
                        md = {}

        customer_name = md.get("customer_name", "") if isinstance(md, dict) else ""
        customer_email = md.get("customer_email", "") if isinstance(md, dict) else ""
        customer_phone = md.get("customer_phone", "") if isinstance(md, dict) else ""
        training_name = md.get("training_name", "") if isinstance(md, dict) else ""
        training_date = md.get("training_date", "") if isinstance(md, dict) else ""
        sessions_count = md.get("sessions", "1") if isinstance(md, dict) else "1"
        referral_code = md.get("referral_code", "") if isinstance(md, dict) else ""

        # 管理者宛にWebhook通知メール
        admins = get_admin_emails()
        if admins:
            subject = f"[Webhook通知] 決済完了 - {customer_name}様 / {training_name}"
            html = f"""
            <div style="font-family:'Helvetica Neue',Arial,sans-serif;font-size:14px;color:#1F2937;line-height:1.8;max-width:600px;">
              <div style="border-top:3px solid #36C9E6;padding:24px;background:#FFFFFF;">
                <h2 style="font-size:18px;color:#36C9E6;margin:0 0 8px;">Stripe Webhook通知 — 決済完了</h2>
                <p style="font-size:12px;color:#6B7280;margin:0 0 20px;">checkout.session.completed</p>

                <table style="border-collapse:collapse;width:100%;font-size:14px;">
                  <tr><td style="padding:6px 16px 6px 0;color:#6B7280;width:140px;">セッションID</td><td style="font-family:monospace;font-size:12px;">{session_id}</td></tr>
                  <tr><td style="padding:6px 16px 6px 0;color:#6B7280;">イベントID</td><td style="font-family:monospace;font-size:12px;">{event_id}</td></tr>
                  <tr><td style="padding:6px 16px 6px 0;color:#6B7280;">氏名</td><td><strong>{customer_name}</strong></td></tr>
                  <tr><td style="padding:6px 16px 6px 0;color:#6B7280;">メール</td><td>{customer_email}</td></tr>
                  <tr><td style="padding:6px 16px 6px 0;color:#6B7280;">電話</td><td>{customer_phone}</td></tr>
                  <tr><td style="padding:6px 16px 6px 0;color:#6B7280;">プログラム</td><td>{training_name}</td></tr>
                  <tr><td style="padding:6px 16px 6px 0;color:#6B7280;">日程</td><td>{training_date}</td></tr>
                  <tr><td style="padding:6px 16px 6px 0;color:#6B7280;">セッション数</td><td>{sessions_count}回</td></tr>
                  <tr><td style="padding:6px 16px 6px 0;color:#6B7280;">紹介コード</td><td>{referral_code or '—'}</td></tr>
                  <tr style="border-top:1px solid #E5E7EB;"><td style="padding:10px 16px 10px 0;color:#6B7280;">支払金額</td><td style="font-weight:700;font-size:18px;color:#36C9E6;">¥{amount_total:,}</td></tr>
                </table>

                <p style="font-size:12px;color:#9CA3AF;margin-top:24px;">
                  本メールは Stripe Webhook（決済完了通知）を受信した時点で自動送信されています。
                </p>
              </div>
            </div>
            """
            for admin in admins:
                send_email(admin, subject, html)

        # フォールバック：DB記録（confirm-bookingが既に走っている場合は inserted=False で何もしない）
        try:
            session_data = {
                "id": session_id,
                "amount_total": amount_total,
                "metadata": {
                    "training_type": md.get("training_type", ""),
                    "training_name": training_name,
                    "training_date": training_date,
                    "customer_name": customer_name,
                    "customer_email": customer_email,
                    "customer_phone": customer_phone,
                    "customer_company": md.get("customer_company", ""),
                    "price": md.get("price", "0"),
                },
            }
            inserted = save_booking(session_data)
            if inserted:
                # confirm-booking が呼ばれずにここで初記録されたら、顧客向けの確認メールも送る
                send_booking_confirmation(session_data["metadata"], amount_total)
                send_line_booking_notification(session_data["metadata"], amount_total)
                used_code = referral_code
                if used_code:
                    increment_referral_use(used_code)
                print(f"[Webhook] DB記録完了 session_id={session_id}")
            else:
                print(f"[Webhook] 既に記録済み session_id={session_id}（重複スキップ）")
        except Exception as e:
            print(f"[Webhook] DB記録エラー: {e}")
            traceback.print_exc()

    else:
        # 他のイベントも管理者に簡易通知（必要に応じて）
        admins = get_admin_emails()
        if admins:
            subject = f"[Webhook通知] {event_type}"
            html = f"""
            <div style="font-family:sans-serif;font-size:14px;color:#1F2937;line-height:1.8;">
              <h3 style="color:#36C9E6;">Stripe Webhook 受信</h3>
              <p><strong>イベント種別：</strong> {event_type}</p>
              <p><strong>イベントID：</strong> <span style="font-family:monospace;font-size:12px;">{event_id}</span></p>
            </div>
            """
            for admin in admins:
                send_email(admin, subject, html)

    return JSONResponse({"received": True})


@app.get("/api/bookings/export")
async def export_bookings(key: str = ""):
    """予約一覧をExcelでダウンロード"""
    if not _legacy_admin_key_is_valid(key):
        raise HTTPException(status_code=403, detail="認証が必要です")

    try:
        conn = get_db()
        rows = conn.execute("SELECT * FROM bookings ORDER BY id DESC").fetchall()
        conn.close()

        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = "bookings"

        headers = [
            "予約ID", "申込日時", "研修種別", "研修日",
            "氏名", "メールアドレス", "電話番号", "会社名",
            "金額", "決済ステータス", "Stripe Session ID", "備考"
        ]
        ws.append(headers)

        for row in rows:
            ws.append([
                row["booking_id"], row["created_at"], row["training_name"],
                row["training_date"], row["customer_name"], row["customer_email"],
                row["customer_phone"], row["customer_company"], row["amount"],
                row["payment_status"], row["stripe_session_id"], row["notes"]
            ])

        output = BytesIO()
        wb.save(output)
        output.seek(0)

        return StreamingResponse(
            output,
            media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            headers={"Content-Disposition": "attachment; filename=bookings.xlsx"}
        )
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/api/bookings")
async def list_bookings(key: str = ""):
    """予約一覧をJSON形式で取得"""
    if not _legacy_admin_key_is_valid(key):
        raise HTTPException(status_code=403, detail="認証が必要です")
    conn = get_db()
    rows = conn.execute("SELECT * FROM bookings ORDER BY id DESC").fetchall()
    conn.close()
    return [dict(row) for row in rows]


def _legacy_admin_key_is_valid(key: str = "") -> bool:
    return bool(ADMIN_KEY) and hmac.compare_digest(key, ADMIN_KEY)


def _admin_key_is_valid(request: Request) -> bool:
    supplied = request.headers.get("X-Admin-Key", "")
    return bool(ADMIN_KEY) and hmac.compare_digest(supplied, ADMIN_KEY)


@app.get("/api/admin/consulting-career/applications")
async def list_career_applications(request: Request, status: str = "", limit: int = 100, offset: int = 0):
    if not _admin_key_is_valid(request):
        raise HTTPException(status_code=403, detail="認証が必要です")
    limit = min(max(limit, 1), 500)
    offset = max(offset, 0)
    conn = get_db()
    try:
        if status:
            if status not in CAREER_APPLICATION_STATUSES:
                raise HTTPException(status_code=400, detail="無効なステータスです")
            rows = conn.execute(
                "SELECT * FROM career_applications WHERE application_status = ? ORDER BY id DESC LIMIT ? OFFSET ?",
                (status, limit, offset),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM career_applications ORDER BY id DESC LIMIT ? OFFSET ?",
                (limit, offset),
            ).fetchall()
    finally:
        conn.close()
    return [dict(row) for row in rows]


@app.patch("/api/admin/consulting-career/applications/{application_id}")
async def update_career_application(
    application_id: str,
    request: Request,
    payload: CareerApplicationStatusRequest,
):
    if not _admin_key_is_valid(request):
        raise HTTPException(status_code=403, detail="認証が必要です")
    if payload.status not in CAREER_APPLICATION_STATUSES:
        raise HTTPException(status_code=400, detail="無効なステータスです")
    if len(payload.admin_notes) > 5000:
        raise HTTPException(status_code=422, detail="管理メモが長すぎます")
    conn = get_db()
    try:
        conn.execute("BEGIN IMMEDIATE")
        current = conn.execute(
            "SELECT application_status FROM career_applications WHERE application_id = ?",
            (application_id,),
        ).fetchone()
        if not current:
            conn.rollback()
            raise HTTPException(status_code=404, detail="申込が見つかりません")
        now = datetime.now().isoformat(timespec="seconds")
        notes = payload.admin_notes.strip()
        conn.execute(
            "UPDATE career_applications SET application_status = ?, admin_notes = ?, updated_at = ? WHERE application_id = ?",
            (payload.status, notes, now, application_id),
        )
        if current["application_status"] != payload.status:
            conn.execute(
                "INSERT INTO career_application_status_history (application_id, status, changed_at, admin_notes) VALUES (?, ?, ?, ?)",
                (application_id, payload.status, now, notes),
            )
        conn.commit()
    finally:
        conn.close()
    return {"ok": True, "application_id": application_id, "status": payload.status}


def _render_recruitment_job_landing(job: dict) -> HTMLResponse:
    if not RECRUITMENT_LP_PATH.exists():
        raise HTTPException(status_code=404, detail="求人LPが見つかりません")
    markup = RECRUITMENT_LP_PATH.read_text(encoding="utf-8")
    title = html.escape(str(job.get("title") or "求人詳細"), quote=True)
    description = html.escape(
        str(job.get("catch_copy") or job.get("summary") or "SYMMETRY Labの求人情報。"),
        quote=True,
    )
    public_id = str(job.get("public_id") or job.get("job_id") or job.get("slug"))
    canonical = html.escape(f"{BASE_URL.rstrip('/')}/jobs/{public_id}/", quote=True)
    markup = re.sub(r"<title>.*?</title>", f"<title>{title} | SYMMETRY Lab</title>", markup, count=1)
    markup = re.sub(r'<meta name="description" content="[^"]*">', f'<meta name="description" content="{description}">', markup, count=1)
    markup = re.sub(r'<meta property="og:title" content="[^"]*">', f'<meta property="og:title" content="{title} | SYMMETRY Lab">', markup, count=1)
    markup = re.sub(r'<meta property="og:description" content="[^"]*">', f'<meta property="og:description" content="{description}">', markup, count=1)
    markup = markup.replace('<meta property="og:type" content="website">', f'<meta property="og:type" content="website">\n  <meta property="og:url" content="{canonical}">', 1)
    markup = re.sub(r'<link rel="canonical" href="[^"]*">', f'<link rel="canonical" href="{canonical}">', markup, count=1)
    return HTMLResponse(markup, media_type="text/html")


@app.get("/jobs/{public_id}/", include_in_schema=False)
@app.get("/jobs/{public_id}", include_in_schema=False)
async def public_recruitment_job_landing(public_id: str):
    """Serve a job-specific recruitment LP at the public ad URL."""
    job = get_recruitment_job_by_public_id(public_id)
    if not job:
        raise HTTPException(status_code=404, detail="求人が見つかりません")
    return _render_recruitment_job_landing(job)


@app.get("/recruitment/{job_slug}/", include_in_schema=False)
@app.get("/recruitment/{job_slug}", include_in_schema=False)
async def recruitment_job_landing(job_slug: str):
    """Serve the legacy reusable recruitment LP at a job-specific URL."""
    if job_slug == "index.html":
        return FileResponse(RECRUITMENT_LP_PATH, media_type="text/html")
    if job_slug == "jobs.json" and RECRUITMENT_JOBS_PATH.exists():
        return FileResponse(RECRUITMENT_JOBS_PATH, media_type="application/json")
    job = get_recruitment_job(job_slug)
    if not job:
        raise HTTPException(status_code=404, detail="求人が見つかりません")
    return _render_recruitment_job_landing(job)


@app.get("/api/admin/consulting-career/applications/{application_id}/history")
async def get_career_application_history(application_id: str, request: Request):
    if not _admin_key_is_valid(request):
        raise HTTPException(status_code=403, detail="認証が必要です")
    conn = get_db()
    try:
        rows = conn.execute(
            "SELECT status, changed_at, admin_notes FROM career_application_status_history WHERE application_id = ? ORDER BY id ASC",
            (application_id,),
        ).fetchall()
    finally:
        conn.close()
    return [dict(row) for row in rows]


@app.get("/api/admin/consulting-career/applications/export")
async def export_career_applications(request: Request):
    if not _admin_key_is_valid(request):
        raise HTTPException(status_code=403, detail="認証が必要です")
    conn = get_db()
    rows = conn.execute("SELECT * FROM career_applications ORDER BY id DESC").fetchall()
    conn.close()
    headers = [
        "申込ID", "クライアント申込ID", "申込日時", "更新日時", "対応ステータス",
        "氏名", "メールアドレス", "電話番号", "現在の業界", "現在の職種",
        "社会人経験年数", "現在の年収帯", "希望領域", "転職希望時期",
        "転職活動・選考状況", "相談内容", "相談希望日時", "日時選択方法",
        "同意日時", "プライバシーポリシーバージョン", "gclid", "gbraid", "wbraid",
        "utm_source", "utm_medium", "utm_campaign", "utm_term", "utm_content",
        "ランディングページ", "初回流入日時", "最終流入日時", "流入元", "管理メモ",
    ]
    fields = [
        "application_id", "client_submission_id", "created_at", "updated_at", "application_status",
        "name", "email", "phone", "industry", "job", "experience", "income", "area", "timing",
        "activity_status", "message", "appointment", "appointment_mode", "consent_at",
        "privacy_policy_version", "gclid", "gbraid", "wbraid", "utm_source", "utm_medium",
        "utm_campaign", "utm_term", "utm_content", "landing_page", "first_touch_at", "last_touch_at",
        "source", "admin_notes",
    ]
    output = StringIO(newline="")
    writer = csv.writer(output)
    writer.writerow(headers)
    for row in rows:
        writer.writerow([row[field] for field in fields])
    content = ("\ufeff" + output.getvalue()).encode("utf-8")
    return StreamingResponse(
        BytesIO(content),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": "attachment; filename=consulting-career-applications.csv"},
    )


# --- HPのお問い合わせ API ---
def _existing_contact_inquiry(conn: sqlite3.Connection, client_submission_id: str):
    """同じ送信識別子のお問い合わせが保存済みなら返す（二重送信の判定用）。"""
    return conn.execute(
        "SELECT inquiry_id, created_at FROM contact_inquiries WHERE client_submission_id = ?",
        (client_submission_id,),
    ).fetchone()


@app.post("/api/contact/inquiries")
async def create_contact_inquiry(request: Request, background_tasks: BackgroundTasks, req: ContactInquiryRequest):
    """HPのお問い合わせを保存し、社内通知と受付確認メールを送る。

    ボタンの連打や通信の再送で同じ内容が二重に保存されないよう、
    フォームを開くごとに発行する client_submission_id が同じ送信は、保存済みの結果を返す。
    """
    if not _career_origin_allowed(request):
        raise HTTPException(status_code=403, detail="許可されていない送信元です")
    req = _validate_contact_inquiry(req)
    conn = get_db()
    try:
        conn.execute("BEGIN IMMEDIATE")
        existing = _existing_contact_inquiry(conn, req.client_submission_id)
        if existing:
            conn.rollback()
            return {"ok": True, "duplicate": True, "inquiry_id": existing["inquiry_id"], "created_at": existing["created_at"]}
        inquiry_id = str(uuid4())
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        conn.execute("""
            INSERT INTO contact_inquiries (
                inquiry_id, client_submission_id, created_at, updated_at, inquiry_status,
                form_type, name, email, phone, company, occupation, inquiry_type, message,
                privacy_consent_at, privacy_policy_version, page_url
            ) VALUES (?, ?, ?, ?, 'new', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (
            inquiry_id, req.client_submission_id, now, now,
            req.form_type, req.name, req.email, req.phone, req.company, req.occupation,
            req.inquiry_type, req.message, now, os.getenv("PRIVACY_POLICY_VERSION", "current"), req.page_url,
        ))
        conn.execute(
            "INSERT INTO contact_inquiry_status_history (inquiry_id, status, changed_at, admin_notes) VALUES (?, 'new', ?, '')",
            (inquiry_id, now),
        )
        conn.commit()
    except sqlite3.IntegrityError:
        # 同じ送信がほぼ同時に届いた場合は、先に保存された方の結果を返す
        conn.rollback()
        existing = _existing_contact_inquiry(conn, req.client_submission_id)
        if existing:
            return {"ok": True, "duplicate": True, "inquiry_id": existing["inquiry_id"], "created_at": existing["created_at"]}
        print(f"[お問い合わせ] 保存に失敗 (client_submission_id={req.client_submission_id})")
        traceback.print_exc()
        raise HTTPException(status_code=500, detail="お問い合わせを保存できませんでした")
    finally:
        conn.close()
    background_tasks.add_task(send_contact_inquiry_notifications, {
        "inquiry_id": inquiry_id, "created_at": now, "form_type": req.form_type,
        "name": req.name, "email": req.email, "phone": req.phone, "company": req.company,
        "occupation": req.occupation, "inquiry_type": req.inquiry_type, "message": req.message,
        "page_url": req.page_url,
    })
    return {"ok": True, "duplicate": False, "inquiry_id": inquiry_id, "created_at": now}


def _csv_safe(value) -> str:
    """CSVをExcelで開いたときに、入力値が数式として実行されないようにする。

    「=」「+」「-」「@」やタブ・改行で始まる値は数式とみなされるため、先頭に「'」を付けて文字列として扱わせる。
    """
    text = "" if value is None else str(value)
    return "'" + text if text[:1] in ("=", "+", "-", "@", "\t", "\r") else text


@app.get("/api/admin/contact/inquiries/export")
async def export_contact_inquiries(request: Request):
    """管理画面用：お問い合わせ全件をCSV（Excelで開けるBOM付きUTF-8）で出力する。"""
    if not _admin_key_is_valid(request):
        raise HTTPException(status_code=403, detail="認証が必要です")
    conn = get_db()
    try:
        rows = conn.execute("SELECT * FROM contact_inquiries ORDER BY id DESC").fetchall()
    finally:
        conn.close()
    columns = [
        ("inquiry_id", "受付ID"), ("created_at", "受付日時(UTC)"), ("updated_at", "更新日時(UTC)"),
        ("inquiry_status", "対応状況"), ("form_type", "フォーム"), ("inquiry_type", "お問い合わせ種別"),
        ("company", "会社名"), ("name", "氏名"), ("email", "メールアドレス"), ("phone", "電話番号"),
        ("occupation", "ご職業・ご身分"), ("message", "お問い合わせ内容"),
        ("privacy_consent_at", "同意日時(UTC)"), ("privacy_policy_version", "プライバシーポリシーバージョン"),
        ("page_url", "送信ページ"), ("admin_notes", "管理メモ"),
    ]
    output = StringIO(newline="")
    writer = csv.writer(output)
    writer.writerow([label for _, label in columns])
    for row in rows:
        writer.writerow([_csv_safe(row[field]) for field, _ in columns])
    content = ("\ufeff" + output.getvalue()).encode("utf-8")
    return StreamingResponse(
        BytesIO(content),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": "attachment; filename=contact-inquiries.csv"},
    )


@app.get("/api/admin/contact/inquiries")
async def list_contact_inquiries(request: Request, status: str = "", limit: int = 100, offset: int = 0):
    """管理画面用：お問い合わせを新しい順に返す。1回の上限は既存の申込一覧APIと同じ500件。"""
    if not _admin_key_is_valid(request):
        raise HTTPException(status_code=403, detail="認証が必要です")
    limit = min(max(limit, 1), 500)
    offset = max(offset, 0)
    conn = get_db()
    try:
        if status:
            if status not in CONTACT_INQUIRY_STATUSES:
                raise HTTPException(status_code=400, detail="無効なステータスです")
            rows = conn.execute(
                "SELECT * FROM contact_inquiries WHERE inquiry_status = ? ORDER BY id DESC LIMIT ? OFFSET ?",
                (status, limit, offset),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM contact_inquiries ORDER BY id DESC LIMIT ? OFFSET ?",
                (limit, offset),
            ).fetchall()
    finally:
        conn.close()
    return [dict(row) for row in rows]


@app.patch("/api/admin/contact/inquiries/{inquiry_id}")
async def update_contact_inquiry(inquiry_id: str, request: Request, payload: ContactInquiryStatusRequest):
    """管理画面用：お問い合わせの対応状況と管理メモを更新する。対応状況が変わったときは履歴に残す。"""
    if not _admin_key_is_valid(request):
        raise HTTPException(status_code=403, detail="認証が必要です")
    if payload.status not in CONTACT_INQUIRY_STATUSES:
        raise HTTPException(status_code=400, detail="無効なステータスです")
    if len(payload.admin_notes) > 5000:
        raise HTTPException(status_code=422, detail="管理メモが長すぎます")
    conn = get_db()
    try:
        conn.execute("BEGIN IMMEDIATE")
        current = conn.execute(
            "SELECT inquiry_status FROM contact_inquiries WHERE inquiry_id = ?", (inquiry_id,)
        ).fetchone()
        if not current:
            conn.rollback()
            raise HTTPException(status_code=404, detail="お問い合わせが見つかりません")
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        notes = payload.admin_notes.strip()
        conn.execute(
            "UPDATE contact_inquiries SET inquiry_status = ?, admin_notes = ?, updated_at = ? WHERE inquiry_id = ?",
            (payload.status, notes, now, inquiry_id),
        )
        if current["inquiry_status"] != payload.status:
            conn.execute(
                "INSERT INTO contact_inquiry_status_history (inquiry_id, status, changed_at, admin_notes) VALUES (?, ?, ?, ?)",
                (inquiry_id, payload.status, now, notes),
            )
        conn.commit()
    finally:
        conn.close()
    return {"ok": True, "inquiry_id": inquiry_id, "status": payload.status}


@app.get("/api/admin/blocked-dates")
async def get_blocked_dates(key: str = ""):
    """予約可能日時一覧を取得"""
    if not _legacy_admin_key_is_valid(key):
        raise HTTPException(status_code=403, detail="認証が必要です")
    data = load_training_dates()
    result = {}
    for t_type, t_data in data.items():
        result[t_type] = {
            "name": t_data["name"],
            "time_slots": t_data.get("time_slots", []),
            "available_slots": t_data.get("available_slots", {}),
        }
    return result


@app.post("/api/admin/blocked-dates")
async def update_blocked_dates(request: Request, key: str = ""):
    """予約可能日時を更新"""
    if not _legacy_admin_key_is_valid(key):
        raise HTTPException(status_code=403, detail="認証が必要です")
    body = await request.json()
    training_type = body.get("training_type", "")
    available_slots = body.get("available_slots", None)

    data = load_training_dates()
    if training_type not in data:
        raise HTTPException(status_code=400, detail="無効な研修種別です")

    if available_slots is not None:
        data[training_type]["available_slots"] = available_slots
    with open(TRAINING_DATES_PATH, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)

    return {"status": "ok"}


@app.get("/api/admin/stats")
async def get_stats(key: str = ""):
    """ダッシュボード統計"""
    if not _legacy_admin_key_is_valid(key):
        raise HTTPException(status_code=403, detail="認証が必要です")
    conn = get_db()
    total = conn.execute("SELECT COUNT(*) FROM bookings").fetchone()[0]
    total_revenue = conn.execute("SELECT COALESCE(SUM(amount), 0) FROM bookings WHERE payment_status = 'paid'").fetchone()[0]
    this_month = datetime.now().strftime("%Y-%m")
    monthly = conn.execute("SELECT COUNT(*) FROM bookings WHERE created_at LIKE ?", (f"{this_month}%",)).fetchone()[0]
    monthly_revenue = conn.execute("SELECT COALESCE(SUM(amount), 0) FROM bookings WHERE payment_status = 'paid' AND created_at LIKE ?", (f"{this_month}%",)).fetchone()[0]
    conn.close()
    return {
        "total_bookings": total,
        "total_revenue": total_revenue,
        "monthly_bookings": monthly,
        "monthly_revenue": monthly_revenue,
    }


@app.get("/api/validate-referral")
async def api_validate_referral(code: str = "", training_type: str = ""):
    """紹介コードのリアルタイム検証エンドポイント"""
    return validate_referral_code(code, training_type)


@app.get("/api/admin/referral-codes")
async def admin_get_referral_codes(key: str = ""):
    """全紹介コード一覧（管理画面用）"""
    if not _legacy_admin_key_is_valid(key):
        raise HTTPException(status_code=403, detail="認証が必要です")
    return load_referral_codes()


@app.post("/api/admin/referral-codes")
async def admin_save_referral_codes(request: Request, key: str = ""):
    """紹介コード一覧を上書き保存（管理画面用）"""
    if not _legacy_admin_key_is_valid(key):
        raise HTTPException(status_code=403, detail="認証が必要です")
    body = await request.json()
    if "codes" not in body or not isinstance(body["codes"], list):
        raise HTTPException(status_code=400, detail="codesリストが必要です")
    save_referral_codes({"codes": body["codes"]})
    return {"status": "ok", "count": len(body["codes"])}


# --- Column CMS ---
ARTICLE_SLUG_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")


def article_timestamp() -> str:
    return datetime.now().strftime("%Y-%m-%dT%H:%M:%S")


def normalize_article_content(content: str) -> str:
    content = html.unescape(content or "")
    content = re.sub(r"<br\s*/?>", "\n", content, flags=re.IGNORECASE)
    content = re.sub(r"(https?://)\s+([A-Za-z0-9])", r"\1\2", content)
    content = re.sub(r"(?m)^\s*[•・]\s+", "- ", content)
    content = re.sub(r"(?m)^\s*(\d+)[、]\s+", r"\1. ", content)
    return "\n".join(line.strip() for line in content.splitlines())


def article_summary(content: str, limit: int = 160) -> str:
    plain = re.sub(r"[#>*_`\[\]()]", "", normalize_article_content(content))
    plain = re.sub(r"\s+", " ", plain).strip()
    return plain[:limit]


def inline_markdown(text: str) -> str:
    escaped = html.escape(text, quote=False)
    escaped = re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", escaped)
    link_placeholders = []

    def link_replacer(match):
        label = match.group(1)
        url = re.sub(r"\s+", "", html.unescape(match.group(2)))
        if not re.match(r"^(https?://|mailto:|/(?!/))", url, re.IGNORECASE):
            return label
        token = f"\u0000LINK{len(link_placeholders)}\u0000"
        link_placeholders.append((token, f'<a href="{html.escape(url, quote=True)}" rel="noopener noreferrer">{label}</a>'))
        return token

    escaped = re.sub(r"\[([^\]]+)\]\(\s*([^)]+?)\s*\)", link_replacer, escaped, flags=re.DOTALL)

    def bare_url_replacer(match):
        url = match.group(0)
        suffix = ""
        while url and url[-1] in ".,;:!?)]}、。":
            suffix = url[-1] + suffix
            url = url[:-1]
        if not url:
            return match.group(0)
        return f'<a href="{html.escape(url, quote=True)}" rel="noopener noreferrer">{html.escape(url)}</a>{suffix}'

    escaped = re.sub(r"(?<![\"'=])(https?://[^\s<]+)", bare_url_replacer, escaped)
    for token, link in link_placeholders:
        escaped = escaped.replace(token, link)
    return escaped


def markdown_to_html(content: str) -> str:
    """Render the limited article format accepted by the admin editor."""
    blocks, list_type, paragraph = [], None, []
    content = normalize_article_content(content)

    def table_cells(line: str) -> list[str]:
        value = line.strip()
        if value.startswith("|"):
            value = value[1:]
        if value.endswith("|"):
            value = value[:-1]
        return [cell.strip() for cell in value.split("|")]

    def is_table_separator(line: str) -> bool:
        cells = table_cells(line)
        return bool(cells) and all(re.fullmatch(r":?-{3,}:?", cell) for cell in cells)

    def render_table(header_line: str, row_lines: list[str]) -> str:
        headers = table_cells(header_line)
        column_count = len(headers)
        head_html = "".join(f"<th scope=\"col\">{inline_markdown(cell)}</th>" for cell in headers)
        body_rows = []
        for row_line in row_lines:
            cells = table_cells(row_line)
            cells = (cells + [""] * column_count)[:column_count]
            body_rows.append("<tr>" + "".join(f"<td>{inline_markdown(cell)}</td>" for cell in cells) + "</tr>")
        body_html = f"<tbody>{''.join(body_rows)}</tbody>" if body_rows else ""
        return f'<div class="table-wrap"><table><thead><tr>{head_html}</tr></thead>{body_html}</table></div>'

    def flush_paragraph():
        nonlocal paragraph
        if paragraph:
            blocks.append(f"<p>{inline_markdown(''.join(paragraph))}</p>")
            paragraph = []

    def close_list():
        nonlocal list_type
        if list_type:
            blocks.append(f"</{list_type}>")
            list_type = None

    lines = content.splitlines()
    line_index = 0
    while line_index < len(lines):
        raw_line = lines[line_index]
        line = raw_line.strip()
        if not line:
            flush_paragraph()
            close_list()
            line_index += 1
            continue
        if (
            "|" in line
            and line_index + 1 < len(lines)
            and is_table_separator(lines[line_index + 1])
        ):
            flush_paragraph()
            close_list()
            table_rows = []
            next_index = line_index + 2
            while next_index < len(lines) and lines[next_index].strip() and "|" in lines[next_index]:
                table_rows.append(lines[next_index])
                next_index += 1
            blocks.append(render_table(line, table_rows))
            line_index = next_index
            continue
        heading = re.match(r"^(#{2,3})\s+(.+)$", line)
        if heading:
            flush_paragraph()
            close_list()
            level = len(heading.group(1))
            blocks.append(f"<h{level}>{inline_markdown(heading.group(2))}</h{level}>")
            line_index += 1
            continue
        ordered = re.match(r"^\d+[.)]\s+(.+)$", line)
        bullet = re.match(r"^[-*]\s+(.+)$", line)
        if ordered or bullet:
            flush_paragraph()
            expected_type, item = ("ol", ordered.group(1)) if ordered else ("ul", bullet.group(1))
            if list_type and list_type != expected_type:
                close_list()
            if not list_type:
                blocks.append(f"<{expected_type}>")
                list_type = expected_type
            blocks.append(f"<li>{inline_markdown(item)}</li>")
            line_index += 1
            continue
        if line.startswith("> "):
            flush_paragraph()
            close_list()
            blocks.append(f"<blockquote>{inline_markdown(line[2:])}</blockquote>")
            line_index += 1
            continue
        close_list()
        paragraph.append(line)
        line_index += 1
    flush_paragraph()
    close_list()
    return "\n".join(blocks)


def get_article_by_slug(slug: str):
    conn = get_db()
    article = conn.execute(
        "SELECT * FROM articles WHERE slug = ? AND status = 'published'", (slug,)
    ).fetchone()
    conn.close()
    return article


# --- コラムのページ（サーバーで組み立てるHTML）の共通部品 ---
# HPの他のページ（company.html など）と同じ新デザインのヘッダー・メニュー・フッター。
# リンクを変えるときは、静的ページ側のヘッダー・フッターも合わせて変更する
PUBLIC_SITE_HEAD = (
    '<link rel="preconnect" href="https://fonts.googleapis.com"><link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>'
    '<link href="https://fonts.googleapis.com/css2?family=Inter:wght@300;400;500;600;700&family=Noto+Sans+JP:wght@300;400;500;600;700&display=swap" rel="stylesheet">'
    '<link rel="stylesheet" href="/css/style.css?v=20260714"><link rel="stylesheet" href="/theme.css?v=20261130-01">'
    '<link rel="icon" href="/favicon.ico" sizes="any"><link rel="icon" type="image/png" sizes="32x32" href="/images/favicon-mark.png">'
    '<link rel="apple-touch-icon" sizes="192x192" href="/images/favicon-192x192.png">'
)
PUBLIC_SITE_HEADER = (
    '<canvas id="gl" aria-hidden="true"></canvas>'
    '<header class="header"><a href="/" class="brand"><img src="/images/logo_full.png" alt="SYMMETRY Lab"></a>'
    '<button class="menu-btn" id="menuBtn" aria-label="メニュー" aria-expanded="false" aria-controls="nav"><svg viewBox="0 0 100 100" aria-hidden="true"><path class="line line1" d="M 20,29.000046 H 80.000231 C 80.000231,29.000046 94.498839,28.817352 94.532987,66.711331 94.543142,77.980673 90.966081,81.670246 85.259173,81.668997 79.552261,81.667751 75.000211,74.999942 75.000211,74.999942 L 25.000021,25.000058"/><path class="line line2" d="M 20,50 H 80"/><path class="line line3" d="M 20,70.999954 H 80.000231 C 80.000231,70.999954 94.498839,71.182648 94.532987,33.288669 94.543142,22.019327 90.966081,18.329754 85.259173,18.331003 79.552261,18.332249 75.000211,25.000058 75.000211,25.000058 L 25.000021,74.999942"/></svg></button></header>'
    '<nav class="nav" id="nav" aria-label="メニュー"><div class="nav-inner">'
    '<a href="/" class="nav-item">トップ</a>'
    '<a href="/services.html" class="nav-item">サービス</a>'
    '<a href="/company.html" class="nav-item">会社概要</a>'
    '<a href="/blog/" class="nav-item" aria-current="page">コラム</a>'
    '<a href="/contact.html" class="nav-item">お問い合わせ</a>'
    '</div></nav>'
)
PUBLIC_SITE_FOOTER = (
    '<footer class="footer site-footer"><div class="wrap footer-grid">'
    '<a href="/" class="footer-brand"><img src="/images/favicon-mark.png" alt="" class="brand-mark"><span class="brand-text">SYMMETRY <b>Lab</b></span></a>'
    '<div><h4>サービス</h4><a href="/services.html#career">キャリア形成支援事業</a><a href="/services.html#consulting">コンサルティング事業</a>'
    '<a href="/booking.html">ジョブ対策講座</a><a href="/lp-case.html">ケース面接対策講座</a><a href="/booking.html">お申し込み</a></div>'
    '<div><h4>会社情報</h4><a href="/company.html">会社概要</a><a href="/works.html">実績</a><a href="/blog/">コラム</a></div>'
    '<div><h4>サポート</h4><a href="/faq.html">よくある質問</a><a href="/contact.html">お問い合わせ</a>'
    '<a href="/privacy.html">プライバシーポリシー</a><a href="/tokushoho.html">特定商取引法に基づく表記</a></div>'
    '</div><p class="wrap copy">&copy; 2026 SYMMETRY Lab株式会社 All rights reserved.</p></footer>'
)
# 背景のガラスのロゴ（sub.js）は three.js をCDNから読み込む。HPの他のページと同じ版にそろえる
PUBLIC_SITE_SCRIPTS = (
    '<script src="/js/main.js"></script>'
    '<script type="importmap">{ "imports": { "three": "https://cdn.jsdelivr.net/npm/three@0.170.0/build/three.module.js", '
    '"three/addons/": "https://cdn.jsdelivr.net/npm/three@0.170.0/examples/jsm/" } }</script>'
    '<script type="module" src="/sub.js?v=20261126-01"></script>'
)


def public_layout(title: str, description: str, canonical: str, body: str, article=None, preview: bool = False) -> str:
    raw_image = article["cover_image_url"] if article and article["cover_image_url"] else "/images/hero-consulting.jpg"
    image = raw_image if raw_image.startswith(("http://", "https://")) else f"{BASE_URL.rstrip('/')}/{raw_image.lstrip('/')}"
    article_json = ""
    if article:
        data = {
            "@context": "https://schema.org",
            "@type": "Article",
            "headline": article["title"],
            "description": description,
            "datePublished": article["published_at"],
            "dateModified": article["updated_at"],
            "mainEntityOfPage": canonical,
            "image": image,
            "author": {"@type": "Organization", "name": "SYMMETRY Lab株式会社"},
            "publisher": {"@type": "Organization", "name": "SYMMETRY Lab株式会社"},
        }
        article_json = '<script type="application/ld+json">' + json.dumps(data, ensure_ascii=False).replace("</", "<\\/") + "</script>"
    return f"""<!DOCTYPE html>
<html lang="ja"><head>
  <meta charset="UTF-8"><meta name="viewport" content="width=device-width, initial-scale=1.0">
  <title>{html.escape(title)}</title><meta name="description" content="{html.escape(description, quote=True)}">
  <meta name="robots" content="{'noindex, nofollow' if preview else 'index, follow, max-image-preview:large'}">{' ' if preview else f'<link rel="canonical" href="{html.escape(canonical, quote=True)}">'}
  <meta property="og:type" content="article"><meta property="og:title" content="{html.escape(title, quote=True)}"><meta property="og:description" content="{html.escape(description, quote=True)}"><meta property="og:url" content="{html.escape(canonical, quote=True)}"><meta property="og:image" content="{html.escape(image, quote=True)}">
  <meta name="twitter:card" content="summary_large_image">{PUBLIC_SITE_HEAD}
  <style>.column-wrap{{max-width:820px;margin:0 auto}}.column-meta{{color:#5B6B78;font-size:.88rem;margin-bottom:1rem;letter-spacing:.02em}}.column-meta a{{color:#1FA8C4}}.column-content{{font-size:1rem;line-height:2;color:#374151}}.column-content h2{{font-size:1.6rem;margin:2.5rem 0 1rem;color:#1F2937;padding-left:.8rem;border-left:3px solid #36C9E6}}.column-content h3{{font-size:1.25rem;margin:2rem 0 .75rem;color:#1F2937}}.column-content p,.column-content ul,.column-content ol{{margin:0 0 1.25rem}}.column-content ul{{padding-left:1.5rem;list-style:disc}}.column-content ol{{padding-left:1.5rem;list-style:decimal}}.column-content li{{padding-left:.2rem;margin:.35rem 0}}.column-content blockquote{{margin:1.5rem 0;padding:.75rem 1rem;border-left:3px solid #36C9E6;background:rgba(54,201,230,.07);border-radius:0 12px 12px 0}}.column-content a{{color:#1FA8C4;text-decoration:underline}}.column-content .table-wrap{{overflow-x:auto;margin:1.5rem 0}}.column-content table{{width:100%;border-collapse:collapse;font-size:.95rem;line-height:1.7;background:rgba(255,255,255,.55)}}.column-content th,.column-content td{{border:1px solid rgba(31,41,55,.1);padding:.65rem .75rem;text-align:left;vertical-align:top}}.column-content th{{background:rgba(54,201,230,.08);font-weight:700;color:#1F2937}}.column-cover{{width:100%;max-height:420px;object-fit:cover;margin:1.5rem 0 2rem;border-radius:20px}}.column-card{{padding:1.6rem 0;border-bottom:1px solid rgba(31,41,55,.1)}}.column-card h2{{font-size:1.3rem;margin-bottom:.7rem;line-height:1.5}}.column-card h2 a{{color:#1F2937;text-decoration:none}}.column-card h2 a:hover{{color:#1FA8C4}}.column-card .column-more{{margin-top:1rem}}.column-card .column-more a{{color:#1FA8C4;font-weight:600}}.column-cta{{margin-top:2.5rem;padding:2rem;border-radius:24px;color:#fff;background:linear-gradient(135deg,rgba(54,201,230,.85),rgba(31,168,196,.75));box-shadow:0 24px 60px rgba(31,168,196,.22)}}.column-cta h2{{color:#1F2937;font-size:1.3rem}}.column-cta p{{color:#1F2937}}</style>
  {article_json}
</head><body>
{PUBLIC_SITE_HEADER}
{body}
{PUBLIC_SITE_FOOTER}
{PUBLIC_SITE_SCRIPTS}
</body></html>"""


@app.get("/api/admin/articles")
async def admin_list_articles(key: str = ""):
    if not _legacy_admin_key_is_valid(key):
        raise HTTPException(status_code=403, detail="Unauthorized")
    conn = get_db()
    rows = conn.execute("SELECT * FROM articles ORDER BY COALESCE(published_at, updated_at) DESC").fetchall()
    conn.close()
    return [dict(row) for row in rows]


@app.post("/api/admin/articles/preview", response_class=HTMLResponse)
async def admin_preview_article(request: Request, key: str = ""):
    if not _legacy_admin_key_is_valid(key):
        raise HTTPException(status_code=403, detail="Unauthorized")
    data = await request.json()
    now = article_timestamp()
    article = {
        "title": (data.get("title") or "無題のコラム").strip(),
        "category": (data.get("category") or "コラム").strip(),
        "content": (data.get("content") or "").strip(),
        "cover_image_url": (data.get("cover_image_url") or "").strip(),
        "meta_title": (data.get("meta_title") or data.get("title") or "プレビュー").strip(),
        "meta_description": (data.get("meta_description") or article_summary(data.get("content") or "")).strip(),
        "published_at": now,
        "updated_at": now,
    }
    image = f'<img class="column-cover" src="{html.escape(article["cover_image_url"], quote=True)}" alt="{html.escape(article["title"], quote=True)}">' if article["cover_image_url"] else ""
    body = f'<div style="background:#1a2332;color:#fff;padding:.6rem 1rem;text-align:center;font-size:.85rem">プレビュー</div><section class="section"><div class="container column-wrap"><p class="column-meta"><a href="/blog/">コラム</a> / {html.escape(article["category"])} / {now[:10].replace("-", ".")}</p><h1 style="font-size:clamp(1.6rem,3.2vw,2.2rem);line-height:1.5">{html.escape(article["title"])}</h1>{image}<div class="column-content">{markdown_to_html(article["content"])}</div></div></section>'
    return HTMLResponse(public_layout(article["meta_title"], article["meta_description"], f"{BASE_URL}/blog/preview/", body, article, preview=True))


def validate_article_payload(body: dict) -> dict:
    slug = (body.get("slug") or "").strip().lower()
    title = (body.get("title") or "").strip()
    status = body.get("status", "draft")
    if not title or len(title) > 120:
        raise HTTPException(status_code=400, detail="タイトルは1〜120文字で入力してください")
    if not ARTICLE_SLUG_RE.fullmatch(slug):
        raise HTTPException(status_code=400, detail="URLは半角小文字・数字・ハイフンのみで入力してください")
    if status not in ("draft", "published"):
        raise HTTPException(status_code=400, detail="公開状態が不正です")
    content = (body.get("content") or "").strip()
    if status == "published" and not content:
        raise HTTPException(status_code=400, detail="公開するには本文を入力してください")
    return {
        "slug": slug, "title": title, "category": (body.get("category") or "").strip()[:50],
        "excerpt": (body.get("excerpt") or article_summary(content))[:300], "content": content,
        "cover_image_url": (body.get("cover_image_url") or "").strip()[:1000],
        "meta_title": (body.get("meta_title") or title)[:120],
        "meta_description": (body.get("meta_description") or article_summary(content))[:200], "status": status,
    }


@app.post("/api/admin/articles")
async def admin_create_article(request: Request, key: str = ""):
    if not _legacy_admin_key_is_valid(key):
        raise HTTPException(status_code=403, detail="Unauthorized")
    data, now = validate_article_payload(await request.json()), article_timestamp()
    data["published_at"] = now if data["status"] == "published" else None
    conn = get_db()
    try:
        cursor = conn.execute("""INSERT INTO articles
            (slug,title,category,excerpt,content,cover_image_url,meta_title,meta_description,status,published_at,created_at,updated_at)
            VALUES (:slug,:title,:category,:excerpt,:content,:cover_image_url,:meta_title,:meta_description,:status,:published_at,:created_at,:updated_at)""", {**data, "created_at": now, "updated_at": now})
        conn.commit()
    except sqlite3.IntegrityError:
        raise HTTPException(status_code=409, detail="このURLはすでに使われています")
    finally:
        conn.close()
    return {"id": cursor.lastrowid, "slug": data["slug"]}


@app.put("/api/admin/articles/{article_id}")
async def admin_update_article(article_id: int, request: Request, key: str = ""):
    if not _legacy_admin_key_is_valid(key):
        raise HTTPException(status_code=403, detail="Unauthorized")
    data, now = validate_article_payload(await request.json()), article_timestamp()
    conn = get_db()
    current = conn.execute("SELECT published_at FROM articles WHERE id = ?", (article_id,)).fetchone()
    if not current:
        conn.close()
        raise HTTPException(status_code=404, detail="記事が見つかりません")
    data["published_at"] = current["published_at"] or now if data["status"] == "published" else None
    try:
        conn.execute("""UPDATE articles SET slug=:slug,title=:title,category=:category,excerpt=:excerpt,content=:content,
            cover_image_url=:cover_image_url,meta_title=:meta_title,meta_description=:meta_description,status=:status,
            published_at=:published_at,updated_at=:updated_at WHERE id=:id""", {**data, "updated_at": now, "id": article_id})
        conn.commit()
    except sqlite3.IntegrityError:
        raise HTTPException(status_code=409, detail="このURLはすでに使われています")
    finally:
        conn.close()
    return {"id": article_id, "slug": data["slug"]}


@app.delete("/api/admin/articles/{article_id}")
async def admin_delete_article(article_id: int, key: str = ""):
    if not _legacy_admin_key_is_valid(key):
        raise HTTPException(status_code=403, detail="Unauthorized")
    conn = get_db()
    cursor = conn.execute("DELETE FROM articles WHERE id = ?", (article_id,))
    conn.commit()
    conn.close()
    if not cursor.rowcount:
        raise HTTPException(status_code=404, detail="記事が見つかりません")
    return {"status": "deleted"}


@app.get("/blog", include_in_schema=False)
async def blog_without_trailing_slash():
    return RedirectResponse("/blog/", status_code=308)


@app.get("/blog/index.html", include_in_schema=False)
async def legacy_blog_index():
    return RedirectResponse("/blog/", status_code=308)


@app.get("/blog/", response_class=HTMLResponse, include_in_schema=False)
async def public_blog_index():
    conn = get_db()
    articles = conn.execute("SELECT * FROM articles WHERE status = 'published' ORDER BY published_at DESC").fetchall()
    conn.close()
    cards = []
    for article in articles:
        date = (article["published_at"] or "")[:10].replace("-", ".")
        category = html.escape(article["category"] or "コラム")
        cards.append(f'''<article class="column-card"><p class="column-meta">{date} / {category}</p><h2><a href="/blog/{article["slug"]}/">{html.escape(article["title"])}</a></h2><p>{html.escape(article["excerpt"] or article_summary(article["content"]))}</p><p class="column-more"><a href="/blog/{article["slug"]}/">続きを読む</a></p></article>''')
    listing = "".join(cards) or "<p>現在公開中のコラムはありません。</p>"
    body = f'<link rel="stylesheet" href="/css/sub-page.css?v=20261130-01"><section class="section"><div class="container"><div class="section-header"><p class="section-eyebrow">Column</p><h1>コラム</h1><p>コンサル転職、実務スキルに役立つ情報を発信しています。</p></div><div class="column-wrap" style="margin:0">{listing}</div></div></section>'
    return HTMLResponse(public_layout("コラム | SYMMETRY Lab株式会社", "戦略コンサル転職に役立つコラム。実務スキルやケース面接のノウハウを解説します。", "https://symmetrylab.jp/blog/", body))


@app.get("/blog/{slug}/", response_class=HTMLResponse, include_in_schema=False)
async def public_article(slug: str):
    redirected_slug = ARTICLE_SLUG_REDIRECTS.get(slug)
    if redirected_slug:
        return RedirectResponse(url=f"/blog/{redirected_slug}/", status_code=301)
    article = get_article_by_slug(slug)
    if not article:
        raise HTTPException(status_code=404, detail="Not found")
    canonical = f"https://symmetrylab.jp/blog/{article['slug']}/"
    date = (article["published_at"] or "")[:10].replace("-", ".")
    image = f'<img class="column-cover" src="{html.escape(article["cover_image_url"], quote=True)}" alt="{html.escape(article["title"], quote=True)}">' if article["cover_image_url"] else ""
    body = f'<section class="section"><div class="container column-wrap"><p class="column-meta"><a href="/blog/">コラム</a> / {html.escape(article["category"] or "コラム")} / {date}</p><h1 style="font-size:clamp(1.6rem,3.2vw,2.2rem);line-height:1.5">{html.escape(article["title"])}</h1>{image}<div class="column-content">{markdown_to_html(article["content"])}</div></div></section>'
    return HTMLResponse(public_layout(article["meta_title"] or article["title"], article["meta_description"] or article_summary(article["content"]), canonical, body, article))


@app.get("/sitemap.xml", response_class=HTMLResponse, include_in_schema=False)
async def dynamic_sitemap():
    static_urls = ["/", "/lp-case.html", "/lp-training.html", "/services.html", "/booking.html", "/blog/", "/faq.html", "/company.html", "/works.html", "/contact.html", "/privacy.html", "/tokushoho.html"]
    conn = get_db()
    articles = conn.execute("SELECT slug, updated_at FROM articles WHERE status = 'published' ORDER BY published_at DESC").fetchall()
    conn.close()
    urls = [(f"https://symmetrylab.jp{path}", "2026-07-14") for path in static_urls]
    urls.extend((f"https://symmetrylab.jp/blog/{row['slug']}/", (row["updated_at"] or "")[:10]) for row in articles)
    entries = "".join(f"<url><loc>{html.escape(loc)}</loc><lastmod>{lastmod}</lastmod></url>" for loc, lastmod in urls)
    return HTMLResponse(f'<?xml version="1.0" encoding="UTF-8"?><urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">{entries}</urlset>', media_type="application/xml")


@app.api_route("/api/health", methods=["GET", "HEAD"])
async def health():
    return {"status": "ok", "time": datetime.now().isoformat()}


@app.get("/api/tracking-config", include_in_schema=False)
async def tracking_config():
    """Expose public tag identifiers without hard-coding production IDs in the LP."""
    return {
        "gtm_container_id": os.getenv("SYMMETRY_GTM_CONTAINER_ID", "").strip(),
        "ga4_measurement_id": os.getenv("SYMMETRY_GA4_MEASUREMENT_ID", "").strip(),
        "google_ads_conversion_id": os.getenv("SYMMETRY_GOOGLE_ADS_CONVERSION_ID", "").strip(),
        "google_ads_conversion_label": os.getenv("SYMMETRY_GOOGLE_ADS_CONVERSION_LABEL", "").strip(),
    }


@app.get("/api/recruitment/tracking-config", include_in_schema=False)
async def recruitment_tracking_config():
    """Expose only the opt-in Meta config for the separate Instagram funnel."""
    pixel_id = os.getenv("SYMMETRY_META_PIXEL_ID", "").strip()
    enabled = os.getenv("SYMMETRY_META_TRACKING_ENABLED", "false").strip().lower() in {
        "1", "true", "yes", "on"
    }
    if not re.fullmatch(r"\d{5,20}", pixel_id):
        pixel_id = ""
    return {
        "meta_pixel_id": pixel_id,
        "enabled": bool(pixel_id and enabled),
        "privacy_policy_version": os.getenv("PRIVACY_POLICY_VERSION", "current").strip() or "current",
    }


@app.get("/api/ad-creative/tracking-config", include_in_schema=False)
async def ad_creative_tracking_config():
    """Expose Meta Pixel settings; the browser loads it only after explicit opt-in."""
    pixel_id = os.getenv("SYMMETRY_META_PIXEL_ID", "").strip()
    enabled = os.getenv("SYMMETRY_META_TRACKING_ENABLED", "false").strip().lower() in {
        "1", "true", "yes", "on"
    }
    if not re.fullmatch(r"\d{5,20}", pixel_id):
        pixel_id = ""
    line_enabled = _ad_creative_line_ready()
    return {
        "meta_pixel_id": pixel_id,
        "enabled": bool(pixel_id and enabled),
        "consent_version": AD_CREATIVE_LINE_CONSENT_VERSION if line_enabled else AD_CREATIVE_CONSENT_VERSION,
        "line_enabled": line_enabled,
    }


def _meta_unix_timestamp(value, fallback=None) -> int:
    """Convert an ISO timestamp to Unix seconds, using fallback if it is invalid."""
    try:
        if isinstance(value, datetime):
            parsed = value
        else:
            timestamp = str(value or "").strip()
            if not timestamp:
                raise ValueError("empty timestamp")
            parsed = datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return int(parsed.timestamp())
    except (TypeError, ValueError, OverflowError, OSError):
        if fallback is not None:
            return int(fallback)
        return int(datetime.now(timezone.utc).timestamp())


def _build_meta_capi_lead_payload(req, request: Request, saved_at) -> dict:
    """Build a Meta Lead payload from an already-saved career application."""
    event_time = _meta_unix_timestamp(saved_at)
    email = str(req.email or "").strip().lower()
    phone = re.sub(r"[^0-9]", "", str(req.phone or ""))
    if phone.startswith("0"):
        phone = "81" + phone[1:]

    user_data = {
        "em": [hashlib.sha256(email.encode("utf-8")).hexdigest()],
        "ph": [hashlib.sha256(phone.encode("utf-8")).hexdigest()],
        "client_user_agent": request.headers.get("user-agent", ""),
    }
    forwarded_for = request.headers.get("x-forwarded-for", "")
    client_ip = forwarded_for.split(",", 1)[0].strip() if forwarded_for else ""
    if not client_ip:
        client = getattr(request, "client", None)
        client_ip = getattr(client, "host", "") or ""
    user_data["client_ip_address"] = client_ip

    fbclid = str(req.fbclid or "").strip()
    if fbclid:
        first_touch = _meta_unix_timestamp(req.first_touch_at, fallback=event_time)
        user_data["fbc"] = f"fb.1.{first_touch}.{fbclid}"

    payload = {
        "data": [{
            "event_name": "Lead",
            "event_time": event_time,
            "event_id": req.client_submission_id,
            "event_source_url": "https://symmetrylab.jp/career-check/",
            "action_source": "website",
            "user_data": user_data,
        }],
    }
    test_event_code = os.getenv("SYMMETRY_META_CAPI_TEST_EVENT_CODE", "").strip()
    if test_event_code:
        payload["test_event_code"] = test_event_code
    return payload


def send_meta_capi_lead(req, request: Request, saved_at) -> None:
    """Send a saved career Lead to Meta; failures must not affect registration."""
    try:
        enabled = os.getenv("SYMMETRY_META_TRACKING_ENABLED", "false").strip().lower() in {
            "1", "true", "yes", "on"
        }
        pixel_id = os.getenv("SYMMETRY_META_PIXEL_ID", "").strip()
        access_token = os.getenv("SYMMETRY_META_CAPI_ACCESS_TOKEN", "").strip()
        if not enabled or not re.fullmatch(r"\d{5,20}", pixel_id) or not access_token:
            return

        payload = _build_meta_capi_lead_payload(req, request, saved_at)
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        url = (
            f"https://graph.facebook.com/v21.0/{pixel_id}/events"
            f"?access_token={quote(access_token, safe='')}"
        )
        capi_request = urllib.request.Request(
            url,
            data=body,
            headers={"Content-Type": "application/json", "Accept": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(capi_request, timeout=5) as response:
            print(f"[Meta CAPI送信成功] status={response.status}")
    except urllib.error.HTTPError as error:
        print(f"[Meta CAPI送信失敗] HTTPError status={error.code}")
    except Exception as error:
        print(f"[Meta CAPI送信失敗] {type(error).__name__}")


@app.get("/career-check", response_class=HTMLResponse, include_in_schema=False)
@app.get("/career-check/", response_class=HTMLResponse, include_in_schema=False)
async def ad_creative_career_check():
    """広告専用の汎用キャリア診断LP。既存HP/LPからはリンクしない。"""
    return FileResponse(
        AD_CREATIVE_LP_PATH,
        media_type="text/html",
        headers={"X-Robots-Tag": "noindex, nofollow"},
    )


@app.get("/api/ad-creative/jobs/{public_id}", include_in_schema=False)
async def ad_creative_job(public_id: str):
    job = get_ad_creative_job(public_id)
    if not job:
        raise HTTPException(status_code=404, detail="広告用求人が見つかりません")
    return _public_ad_creative_job(job)


@app.post("/api/ad-creative/applications")
async def create_ad_creative_application(
    request: Request,
    background_tasks: BackgroundTasks,
    req: AdCreativeApplicationRequest,
):
    """広告専用LPの登録を保存する。既存の採用APIとは分離する。"""
    if not _career_origin_allowed(request):
        raise HTTPException(status_code=403, detail="許可されていない送信元です")
    # LINE is an optional handoff. A missing credential or a slow config
    # request must never prevent the original career application from saving.
    line_ready = _ad_creative_line_ready()
    line_requested = line_ready and req.line_consent
    req = _validate_ad_creative_application(req)
    job = get_ad_creative_job(req.job_public_id, require_application=True) if req.job_public_id else None
    if req.job_public_id and not job:
        raise HTTPException(status_code=422, detail="広告用求人が現在受付していません")

    conn = get_db()
    try:
        conn.execute("BEGIN IMMEDIATE")
        existing = conn.execute(
            "SELECT application_id, created_at, line_link_status FROM ad_creative_applications WHERE client_submission_id = ?",
            (req.client_submission_id,),
        ).fetchone()
        if existing:
            result = {
                "ok": True,
                "duplicate": True,
                "application_id": existing["application_id"],
                "lead_id": existing["application_id"],
                "created_at": existing["created_at"],
            }
            if line_requested:
                result["line"] = ({"already_linked": True} if existing["line_link_status"] == "linked" else
                                  _issue_ad_creative_line_link(conn, existing["application_id"], datetime.now(JST)))
            conn.commit()
            return result

        application_id = str(uuid4())
        now = datetime.now(JST).isoformat(timespec="seconds")
        consent_version = AD_CREATIVE_LINE_CONSENT_VERSION if line_requested else AD_CREATIVE_CONSENT_VERSION
        job_snapshot = _public_ad_creative_job(job) if job else {}
        answers = req.answers or {
            "q2_timing": req.q2_timing,
            "q3_income": req.q3_income,
            "q5_education": req.q5_education,
            "q8_priority": req.q8_priority,
            "q10_age": req.q10_age,
        }
        age_band = req.q10_age if not req.answers else ""
        conn.execute("""
            INSERT INTO ad_creative_applications (
                application_id, client_submission_id, created_at, updated_at,
                application_status, job_public_id, job_version, job_snapshot_json,
                intention, answers_json, name, email, phone, age_band,
                privacy_consent_at, partner_consent_at, consent_version,
                utm_source, utm_medium, utm_campaign, utm_term, utm_content,
                fbclid, meta_campaign_id, meta_adset_id, meta_ad_id, meta_placement,
                landing_page, first_touch_at, last_touch_at, source
            ) VALUES (?, ?, ?, ?, 'new', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'instagram_meta')
        """, (
            application_id, req.client_submission_id, now, now,
            req.job_public_id, str(job.get("version", "")) if job else "", json.dumps(job_snapshot, ensure_ascii=False),
            req.intention, json.dumps(answers, ensure_ascii=False), req.name, req.email, req.phone, age_band,
            now, "", consent_version,
            req.utm_source, req.utm_medium, req.utm_campaign, req.utm_term, req.utm_content,
            req.fbclid, req.meta_campaign_id, req.meta_adset_id, req.meta_ad_id, req.meta_placement,
            req.landing_page, req.first_touch_at, req.last_touch_at,
        ))
        conn.execute(
            "INSERT INTO ad_creative_application_status_history (application_id, status, changed_at, admin_notes) VALUES (?, 'new', ?, '')",
            (application_id, now),
        )
        line = _issue_ad_creative_line_link(conn, application_id, datetime.now(JST)) if line_requested else None
        conn.commit()
        background_tasks.add_task(
            send_ad_creative_application_notifications,
            {
                "application_id": application_id,
                "name": req.name,
                "email": req.email,
                "phone": req.phone,
                "utm_source": req.utm_source,
                "utm_campaign": req.utm_campaign,
                "line_required": bool(line),
            },
        )
        background_tasks.add_task(send_meta_capi_lead, req, request, now)
        result = {"ok": True, "duplicate": False, "application_id": application_id, "lead_id": application_id, "created_at": now}
        if line:
            result["line"] = line
        return result
    except sqlite3.IntegrityError:
        conn.rollback()
        existing = conn.execute(
            "SELECT application_id, created_at, line_link_status FROM ad_creative_applications WHERE client_submission_id = ?",
            (req.client_submission_id,),
        ).fetchone()
        if existing:
            result = {
                "ok": True,
                "duplicate": True,
                "application_id": existing["application_id"],
                "lead_id": existing["application_id"],
                "created_at": existing["created_at"],
            }
            if line_requested:
                conn.execute("BEGIN IMMEDIATE")
                result["line"] = ({"already_linked": True} if existing["line_link_status"] == "linked" else
                                  _issue_ad_creative_line_link(conn, existing["application_id"], datetime.now(JST)))
                conn.commit()
            return result
        raise HTTPException(status_code=500, detail="登録情報を保存できませんでした")
    finally:
        conn.close()


def _serialize_ad_creative_application(row) -> dict:
    data = dict(row)
    for field_name in ("job_snapshot_json", "answers_json"):
        try:
            data[field_name[:-5]] = json.loads(data.pop(field_name) or "{}")
        except (TypeError, json.JSONDecodeError):
            data[field_name[:-5]] = {}
    return data


@app.get("/api/admin/ad-creative/applications")
async def list_ad_creative_applications(request: Request, status: str = "", limit: int = 100, offset: int = 0):
    if not _admin_key_is_valid(request):
        raise HTTPException(status_code=403, detail="認証が必要です")
    limit = min(max(limit, 1), 500)
    offset = max(offset, 0)
    if status and status not in AD_CREATIVE_APPLICATION_STATUSES:
        raise HTTPException(status_code=400, detail="無効なステータスです")
    conn = get_db()
    try:
        if status:
            rows = conn.execute(
                "SELECT * FROM ad_creative_applications WHERE application_status = ? ORDER BY id DESC LIMIT ? OFFSET ?",
                (status, limit, offset),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM ad_creative_applications ORDER BY id DESC LIMIT ? OFFSET ?",
                (limit, offset),
            ).fetchall()
        return [_serialize_ad_creative_application(row) for row in rows]
    finally:
        conn.close()


@app.patch("/api/admin/ad-creative/applications/{application_id}")
async def update_ad_creative_application(
    application_id: str,
    request: Request,
    payload: RecruitmentApplicationStatusRequest,
):
    if not _admin_key_is_valid(request):
        raise HTTPException(status_code=403, detail="認証が必要です")
    if payload.status not in AD_CREATIVE_APPLICATION_STATUSES:
        raise HTTPException(status_code=400, detail="無効なステータスです")
    if len(payload.admin_notes) > 5000:
        raise HTTPException(status_code=422, detail="管理メモが長すぎます")
    conn = get_db()
    try:
        conn.execute("BEGIN IMMEDIATE")
        current = conn.execute(
            "SELECT application_status FROM ad_creative_applications WHERE application_id = ?",
            (application_id,),
        ).fetchone()
        if not current:
            conn.rollback()
            raise HTTPException(status_code=404, detail="登録情報が見つかりません")
        now = datetime.now(JST).isoformat(timespec="seconds")
        notes = payload.admin_notes.strip()
        conn.execute(
            "UPDATE ad_creative_applications SET application_status = ?, admin_notes = ?, updated_at = ? WHERE application_id = ?",
            (payload.status, notes, now, application_id),
        )
        if current["application_status"] != payload.status:
            conn.execute(
                "INSERT INTO ad_creative_application_status_history (application_id, status, changed_at, admin_notes) VALUES (?, ?, ?, ?)",
                (application_id, payload.status, now, notes),
            )
        conn.commit()
        return {"ok": True, "application_id": application_id, "status": payload.status}
    finally:
        conn.close()


@app.get("/api/recruitment/jobs", include_in_schema=False)
async def list_recruitment_jobs():
    """Return public, published/sample job fixtures for the recruitment LP."""
    return [
        job for job in load_recruitment_jobs().values()
        if not job.get("_invalid_public_id")
        and job.get("status") in {"published", "sample"}
    ]


@app.get("/api/recruitment/jobs/{job_slug}", include_in_schema=False)
async def recruitment_job(job_slug: str):
    job = get_recruitment_job(job_slug)
    if not job:
        raise HTTPException(status_code=404, detail="求人が見つかりません")
    return job


@app.post("/api/recruitment/applications")
async def create_recruitment_application(request: Request, req: RecruitmentApplicationRequest):
    """Persist an Instagram/Meta recruitment lead independently from Google Ads leads."""
    if not _career_origin_allowed(request):
        raise HTTPException(status_code=403, detail="許可されていない送信元です")
    req = _validate_recruitment_application(req)
    conn = get_db()
    try:
        conn.execute("BEGIN IMMEDIATE")
        existing = conn.execute(
            "SELECT application_id, created_at FROM recruitment_applications WHERE client_submission_id = ?",
            (req.client_submission_id,),
        ).fetchone()
        if existing:
            conn.rollback()
            return {
                "ok": True,
                "duplicate": True,
                "application_id": existing["application_id"],
                "lead_id": existing["application_id"],
                "created_at": existing["created_at"],
            }

        application_id = str(uuid4())
        now = datetime.now().isoformat(timespec="seconds")
        privacy_policy_version = os.getenv("PRIVACY_POLICY_VERSION", "current").strip() or "current"
        conn.execute("""
            INSERT INTO recruitment_applications (
                application_id, client_submission_id, created_at, updated_at,
                application_status, job_slug, name, email, phone, age,
                current_job, experience_years, preferred_location, timing, motivation,
                privacy_consent_at, partner_consent_at, privacy_policy_version,
                utm_source, utm_medium, utm_campaign, utm_term, utm_content,
                fbclid, meta_campaign_id, meta_adset_id, meta_ad_id, meta_placement,
                landing_page, first_touch_at, last_touch_at, source
            ) VALUES (?, ?, ?, ?, 'new', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'instagram_meta')
        """, (
            application_id, req.client_submission_id, now, now,
            req.job_slug, req.name, req.email, req.phone, req.age,
            req.current_job, req.experience_years, req.preferred_location, req.timing, req.motivation,
            now, now, privacy_policy_version,
            req.utm_source, req.utm_medium, req.utm_campaign, req.utm_term, req.utm_content,
            req.fbclid, req.meta_campaign_id, req.meta_adset_id, req.meta_ad_id, req.meta_placement,
            req.landing_page, req.first_touch_at, req.last_touch_at,
        ))
        conn.execute(
            "INSERT INTO recruitment_application_status_history (application_id, status, changed_at, admin_notes) VALUES (?, 'new', ?, '')",
            (application_id, now),
        )
        conn.commit()
        return {
            "ok": True,
            "duplicate": False,
            "application_id": application_id,
            "lead_id": application_id,
            "created_at": now,
        }
    except sqlite3.IntegrityError:
        conn.rollback()
        existing = conn.execute(
            "SELECT application_id, created_at FROM recruitment_applications WHERE client_submission_id = ?",
            (req.client_submission_id,),
        ).fetchone()
        if existing:
            return {
                "ok": True,
                "duplicate": True,
                "application_id": existing["application_id"],
                "lead_id": existing["application_id"],
                "created_at": existing["created_at"],
            }
        raise HTTPException(status_code=500, detail="候補者情報を保存できませんでした")
    finally:
        conn.close()


@app.get("/api/admin/recruitment/applications")
async def list_recruitment_applications(request: Request, status: str = "", limit: int = 100):
    if not _admin_key_is_valid(request):
        raise HTTPException(status_code=403, detail="認証が必要です")
    limit = min(max(limit, 1), 500)
    conn = get_db()
    try:
        if status:
            if status not in RECRUITMENT_APPLICATION_STATUSES:
                raise HTTPException(status_code=400, detail="無効なステータスです")
            rows = conn.execute(
                "SELECT * FROM recruitment_applications WHERE application_status = ? ORDER BY id DESC LIMIT ?",
                (status, limit),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM recruitment_applications ORDER BY id DESC LIMIT ?",
                (limit,),
            ).fetchall()
    finally:
        conn.close()
    return [dict(row) for row in rows]


@app.patch("/api/admin/recruitment/applications/{application_id}")
async def update_recruitment_application(
    application_id: str,
    request: Request,
    payload: RecruitmentApplicationStatusRequest,
):
    if not _admin_key_is_valid(request):
        raise HTTPException(status_code=403, detail="認証が必要です")
    if payload.status not in RECRUITMENT_APPLICATION_STATUSES:
        raise HTTPException(status_code=400, detail="無効なステータスです")
    if len(payload.admin_notes) > 5000:
        raise HTTPException(status_code=422, detail="管理メモが長すぎます")
    conn = get_db()
    try:
        conn.execute("BEGIN IMMEDIATE")
        current = conn.execute(
            "SELECT application_status FROM recruitment_applications WHERE application_id = ?",
            (application_id,),
        ).fetchone()
        if not current:
            conn.rollback()
            raise HTTPException(status_code=404, detail="候補者情報が見つかりません")
        now = datetime.now().isoformat(timespec="seconds")
        notes = payload.admin_notes.strip()
        conn.execute(
            "UPDATE recruitment_applications SET application_status = ?, admin_notes = ?, updated_at = ? WHERE application_id = ?",
            (payload.status, notes, now, application_id),
        )
        if current["application_status"] != payload.status:
            conn.execute(
                "INSERT INTO recruitment_application_status_history (application_id, status, changed_at, admin_notes) VALUES (?, ?, ?, ?)",
                (application_id, payload.status, now, notes),
            )
        conn.commit()
    finally:
        conn.close()
    return {"ok": True, "application_id": application_id, "status": payload.status}


@app.on_event("startup")
async def startup():
    init_db()
    print(f"[起動] SYMMETRY Lab 予約サーバー - {BASE_URL}")


# --- 静的ファイル配信（最後にマウント） ---
# 配信元はリポジトリのルートなので、そのままだとサーバーのプログラム・設定・テスト・社内資料まで公開されてしまう。
# そのため「サイトのページ・画像と、ページの表示に必要なCSS/JS」だけを通す許可リスト方式にする。
# 新しい種類のファイルを公開したいときは、ここに追加する（追加しない限り404になる）。
PUBLIC_STATIC_EXTENSIONS = {
    ".html",                                                     # ページ
    ".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp", ".avif", ".ico",  # 画像
    ".css", ".js",                                               # ページの見た目と動きに必要なもの
}
# 拡張子に関係なく公開しないフォルダ（先頭のフォルダ名で判定）。
# server/tests/docs：プログラムと資料、downloads：PDF生成スクリプト等、ad_creative：広告の下書き・社内向けプレビュー
# （広告LP本体は /career-check/ のルートから個別に配信している）、work/drafts/_review_tmp：作業用の一時フォルダ
# 大文字・小文字を区別しないファイルシステム（macOS など）で /SERVER/ のように書き換えて回避されないよう、小文字で比較する
PRIVATE_STATIC_DIRS = {"server", "tests", "docs", "downloads", "ad_creative", "work", "drafts", "_review_tmp", "__pycache__"}
# 拡張子の許可リストにないが、検索エンジン向けに公開が必要なファイル（ルート直下のみ）
PUBLIC_STATIC_FILES = {"robots.txt"}


def is_public_static_path(relative_path: str, is_dir: bool) -> bool:
    """配信ルートからの相対パスが、一般公開してよいファイル・フォルダかを判定する。

    - 「.」で始まる名前（.git、.env、作業用の隠しフォルダなど）を含むものは公開しない
    - 先頭のフォルダが PRIVATE_STATIC_DIRS にあるものは公開しない
    - ファイルは PUBLIC_STATIC_EXTENSIONS の拡張子か、PUBLIC_STATIC_FILES に一致するものだけ公開する
    """
    parts = [p for p in relative_path.replace("\\", "/").split("/") if p not in ("", ".")]
    if any(p.startswith(".") for p in parts):
        return False
    if parts and parts[0].casefold() in PRIVATE_STATIC_DIRS:
        return False
    if is_dir:
        return True
    if relative_path.replace("\\", "/") in PUBLIC_STATIC_FILES:
        return True
    return os.path.splitext(parts[-1] if parts else "")[1].lower() in PUBLIC_STATIC_EXTENSIONS


# 廃止した静的ページの恒久転送先（配信フォルダからの相対パス → 転送先URL）。
# job.html は講座名が古いまま申込フォームを持っているため、検索や旧リンクから来た人が古い内容で
# 申し込まないよう、最新の申込ページへ転送する（ファイル自体は履歴として残している）。
LEGACY_STATIC_REDIRECTS = {
    "job.html": "/booking.html",
}


class PublicStaticFiles(StaticFiles):
    """公開してよいファイルだけを返す StaticFiles。それ以外は存在しないもの（404）として扱う。

    注意：Starlette の lookup_path（ファイル探索）を上書きしている。Starlette を更新したときは
    tests/test_public_static_files.py で非公開ファイルが404になることを必ず確認する。
    """

    def __init__(self, *args, **kwargs):
        """配信フォルダの実際の位置を起動時に一度だけ求めておく。

        follow_symlink は False 固定にする。True だとシンボリックリンクが解決されずに判定され、
        公開名のリンクから非公開ファイルを返せてしまうため。
        """
        kwargs["follow_symlink"] = False
        super().__init__(*args, **kwargs)
        self._real_directory = os.path.realpath(self.directory)

    async def get_response(self, path: str, scope):
        """廃止したページへのアクセスなら、ファイルを探す前に転送先へ 301 で返す。

        ここで判定するのは、Starlette が正規化した後のパスで比べられるため。個別ルートだと
        /job.html/ や //job.html などの別表記や HEAD リクエストが素通りして旧ページが返ってしまう。
        大文字小文字は区別しない（Windows など区別しない環境で旧ページが返らないようにするため）。
        広告などの計測パラメータを失わないよう、クエリ文字列はそのまま引き継ぐ。
        """
        target = LEGACY_STATIC_REDIRECTS.get(path.replace("\\", "/").lower())
        # GET/HEAD 以外は転送せず、通常の静的配信と同じく 405 を返させる（送信内容を転送先へ流さないため）
        if target is not None and scope["method"] in ("GET", "HEAD"):
            query = scope.get("query_string", b"").decode("latin-1")
            return RedirectResponse(f"{target}?{query}" if query else target, status_code=301)
        return await super().get_response(path, scope)

    def lookup_path(self, path: str):
        """通常の探索で見つかったファイルについて、公開可否を確認する。

        判定は実際に解決されたファイルの位置で行う（../ やシンボリックリンクでの回避を防ぐため。
        配信フォルダの外へのアクセスは Starlette 側の判定で既に除外されている）。
        """
        full_path, stat_result = super().lookup_path(path)
        if stat_result is None:
            return full_path, stat_result
        relative = os.path.relpath(full_path, self._real_directory)
        if not is_public_static_path(relative, stat.S_ISDIR(stat_result.st_mode)):
            return "", None
        return full_path, stat_result


static_dir = os.getenv("WEBSITE_DIR", os.path.join(os.path.dirname(__file__), ".."))
if os.path.exists(static_dir):
    app.mount("/", PublicStaticFiles(directory=static_dir, html=True), name="static")
